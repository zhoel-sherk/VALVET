from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import replace
from typing import TYPE_CHECKING, AbstractSet, List, Optional, Tuple

import logger
from clean_alerts import analyze_token_alert, append_missing_tokens_log
from clean_arbiter import ParserCandidate, pick_best, vendor_pn_slots_from_string
from clean_types import (
    CleanConfig,
    canonical_pipeline_order,
    default_clean_config,
)
from parsers.cap_pars import parse_capacitor, parse_capacitor_token_fields
from parsers.constants import has_strict_chip_case_size
from parsers.ferrite_beads import extract_ferrite_bead_mpn
from parsers.formatting import apply_prefix, reformat_cleaned_pn
from parsers.ind_pars import parse_inductor, parse_inductor_token_fields
from parsers.inferit_pars import (
    parse_inferit_capacitor,
    parse_inferit_capacitor_fields,
    parse_inferit_inductor,
    parse_inferit_inductor_fields,
    parse_inferit_resistor,
    parse_inferit_resistor_fields,
)
from parsers.other_pars import clean_other
from parsers.res_pars import parse_resistor, parse_resistor_token_fields
from parsers.thermistors import extract_thermistor_mpn
from parsers.vendor_context_merge import enrich_vendor_cleaned_from_bom
from smt_processor import custom_cell_text

if TYPE_CHECKING:
    pass


def _default_config(config: Optional[CleanConfig]) -> CleanConfig:
    return default_clean_config(config)


_UNICODE_DASHES = "\u2010\u2011\u2012\u2013\u2014\u2015\u2212\u00ad\u2043"


def _norm_hanwha(s: str) -> str:
    """
    Hanwha compare key: NFKC + casefold, remove spacer class (+ - # _ / and
    all Unicode dashes/whitespace), keep '.' only between digits so 4.7K and
    47K stay distinct while ``GC.TR`` / ``GC-TR`` compare equal.
    """
    t = unicodedata.normalize("NFKC", str(s)).strip().casefold()
    t = t.replace("\u00b5", "u").replace("\u03bc", "u")
    t = t.translate({ord(ch): "-" for ch in _UNICODE_DASHES})
    t = re.sub(r"[\s+\-#_/]+", "", t)
    # A dot not between digits is a separator (THL74AHC1G08GC.TR = ...GC-TR).
    t = re.sub(r"(?<!\d)\.|\.(?!\d)", "", t)
    return t


def _fold_raw_hanwha(s: str) -> str:
    return unicodedata.normalize("NFKC", str(s)).strip().casefold()


def _hanwha_norm_map(raw: str) -> tuple[str, list[int]]:
    """Normalized compare key plus the raw character index of each key char."""
    raw_s = str(raw)
    chars: list[str] = []
    idxs: list[int] = []
    for i, ch in enumerate(raw_s):
        u = unicodedata.normalize("NFKC", ch).casefold()
        if u in ("\u00b5", "\u03bc"):
            u = "u"
        if u in _UNICODE_DASHES:
            u = "-"
        for uc in u:
            if uc.isspace() or uc in "+-#_/":
                continue
            if uc == ".":
                prev_ch = raw_s[i - 1] if i > 0 else ""
                next_ch = raw_s[i + 1] if i + 1 < len(raw_s) else ""
                if not (prev_ch.isdigit() and next_ch.isdigit()):
                    continue
            chars.append(uc)
            idxs.append(i)
    return "".join(chars), idxs


def _hanwha_literal_flags(
    nc: str, idx: list[int], raw_comment: str, np: str
) -> tuple[bool, bool]:
    """``(matched, clean_boundary)`` for ``np`` inside normalized ``nc``.

    ``clean_boundary`` is False when the raw match is glued to another
    alphanumeric character (``LM393`` inside ``LM393DR``, ``...T2`` inside
    ``...T2X``) — a different part, not an exact match.
    """
    raw_s = str(raw_comment)
    found = False
    start = 0
    while True:
        pos = nc.find(np, start)
        if pos < 0:
            return found, False
        found = True
        rstart = idx[pos]
        rend = idx[pos + len(np) - 1]
        before = raw_s[rstart - 1] if rstart > 0 else ""
        after = raw_s[rend + 1] if rend + 1 < len(raw_s) else ""
        if not (before.isalnum() or after.isalnum()):
            return True, True
        start = pos + 1


def _hanwha_primary_match(
    comment: str,
    partnames: AbstractSet[str],
    *,
    partial_match: bool,
    footprint: str = "",
    part_groups: Optional[dict[str, str]] = None,
) -> Optional[Tuple[str, str]]:
    """Longest PARTNAME whose norm is a substring of norm(comment).

    A literal occurrence glued to another alphanumeric character (``LM393``
    inside ``LM393DR``) is a suffix/prefix extension of a different part and is
    reported as ``PARTIAL hanwha_mdb`` regardless of the flag, so strict export
    checking sees it. Distinct part names tying on every quality metric are
    ``AMBIGUOUS hanwha_mdb`` rather than an arbitrary pick.
    """
    s = str(comment).strip()
    if not s or not partnames:
        return None
    nc, nc_idx = _hanwha_norm_map(s)
    if len(nc) < 2:
        return None
    folded_raw = _fold_raw_hanwha(s)
    groups = part_groups or {}
    fp = _norm_hanwha(footprint) if footprint else ""
    scored: list[dict[str, object]] = []
    for pn in sorted(partnames, key=lambda x: str(x).casefold()):
        p = str(pn).strip()
        if len(p) < 2:
            continue
        np = _norm_hanwha(p)
        if len(np) < 2 or np not in nc:
            continue
        matched, literal_clean = _hanwha_literal_flags(nc, nc_idx, s, np)
        bad_boundary = matched and not literal_clean
        literal_raw = _fold_raw_hanwha(p) in folded_raw
        exact_raw = _fold_raw_hanwha(p) == folded_raw
        gnorm = _norm_hanwha(str(groups.get(p, "") or ""))
        bonus = 1 if fp and (fp in np or fp in gnorm) else 0
        metric = (
            int(not bad_boundary),
            int(exact_raw),
            bonus,
            len(np),
        )
        scored.append(
            {
                "metric": metric,
                "pn": p,
                "np": np,
                "literal_raw": literal_raw,
                "bad_boundary": bad_boundary,
                "exact_raw": exact_raw,
            }
        )
    if not scored:
        return None
    scored.sort(key=lambda c: c["metric"], reverse=True)  # type: ignore[arg-type,return-value]
    top = scored[0]
    ties = [c for c in scored if c["metric"] == top["metric"]]
    if len(ties) > 1:
        return (str(top["pn"]), "AMBIGUOUS hanwha_mdb")
    best_pn = str(top["pn"])
    nbest = str(top["np"])
    if bool(top["bad_boundary"]):
        # Different part: never claim an exact hanwha_mdb match.
        return (best_pn, "PARTIAL hanwha_mdb")
    if nbest == nc:
        if partial_match and best_pn.strip() != s.strip():
            return (best_pn, "PARTIAL hanwha_mdb")
        return (best_pn, "hanwha_mdb")
    if partial_match and not bool(top["literal_raw"]):
        return (best_pn, "PARTIAL hanwha_mdb")
    return (best_pn, "hanwha_mdb")


def _hanwha_fuzzy_partial_best(
    comment: str,
    partnames: AbstractSet[str],
    *,
    score_cutoff: float,
    min_query_chars: int,
) -> Optional[Tuple[str, str, float]]:
    """Fuzzy fallback when primary substring match failed.

    Matches query tokens directionally against the normalized PARTNAME (so
    ``W25Q128`` inside a longer comment still finds ``W25Q128JVSIQ``), allows
    one edit for short part numbers, and reports AMBIGUOUS when distinct parts
    tie at the best score instead of picking the longest variant.
    """
    from rapidfuzz import fuzz

    if not comment or not partnames:
        return None
    s = str(comment).strip()
    if not s:
        return None
    nc = _norm_hanwha(s)
    if len(nc) < min_query_chars:
        return None
    raw_tokens = [t for t in re.split(r"[\s,;|]+", s) if t]
    queries: list[str] = []
    for t in raw_tokens:
        q = _norm_hanwha(t)
        if len(q) >= min_query_chars and q not in queries:
            queries.append(q)
    if len(nc) >= min_query_chars and nc not in queries:
        queries.append(nc)
    if not queries:
        return None
    best_rank: Optional[tuple[int, float]] = None
    top: list[tuple[str, str, float]] = []
    cutoff = float(score_cutoff)
    for pn in sorted(partnames, key=lambda x: str(x).casefold()):
        p = str(pn).strip()
        if len(p) < 2:
            continue
        np = _norm_hanwha(p)
        if len(np) < 2:
            continue
        # Allow one substitution/insertion on short MPNs: 6/7 chars at 88
        # would reject a single typo such as TP4O56 vs TP4056.
        adaptive = cutoff
        if len(np) <= 10:
            adaptive = min(cutoff, 100.0 * (len(np) - 1) / len(np))
        exact_token = np in queries
        best_sc = 0.0
        for q in queries:
            if len(q) < 8 and len(np) > max(32, len(q) * 8):
                continue
            sc = float(fuzz.partial_ratio(q, np))
            if sc > best_sc:
                best_sc = sc
        if not exact_token and best_sc + 1e-9 < adaptive:
            continue
        rank = (int(exact_token), round(best_sc, 6))
        if best_rank is None or rank > best_rank:
            best_rank = rank
            top = [(p, np, best_sc)]
        elif rank == best_rank:
            top.append((p, np, best_sc))
    if not top or best_rank is None:
        return None
    # Prefer a non-underscore spelling when only the raw spelling differs;
    # distinct normalized parts at the same rank stay AMBIGUOUS.
    distinct_norms = {np for _p, np, _sc in top}
    if len(distinct_norms) > 1:
        pn = sorted(top, key=lambda x: (x[0].endswith("_"), x[0].casefold()))[0][0]
        return (pn, "AMBIGUOUS hanwha_mdb", top[0][2])
    pn = sorted(top, key=lambda x: (x[0].endswith("_"), len(x[0]), x[0].casefold()))[0][
        0
    ]
    return (pn, "PARTIAL hanwha_mdb", top[0][2])


def match_hanwha_mdb_partname(
    comment: str,
    partnames: AbstractSet[str],
    *,
    partial_match: bool = False,
    fuzzy_cutoff: Optional[float] = None,
    fuzzy_min_query: Optional[int] = None,
    footprint: str = "",
    part_groups: Optional[dict[str, str]] = None,
) -> Optional[Tuple[str, str]]:
    """
    Match BOM comment to a Hanwha MDB PARTNAME.

    Normalization collapses ``+ - # _`` and whitespace only (case-insensitive), keeping
    ``.`` so e.g. 47K and 4.7K do not collide.

    Primary: longest ``norm(PARTNAME)`` contained in ``norm(comment)``. When that is
    a full-string norm match but the raw BOM and PARTNAME strings differ, the source is
    ``PARTIAL hanwha_mdb`` if ``partial_match`` is enabled.

    When ``partial_match`` is True and primary finds nothing: **fuzzy** fallback on
    normalized keys (``rapidfuzz`` ``partial_ratio``, cutoff from ``CleanConfig`` when
    passed from the pipeline).
    """
    primary = _hanwha_primary_match(
        comment,
        partnames,
        partial_match=partial_match,
        footprint=footprint,
        part_groups=part_groups,
    )
    if primary:
        return primary
    if partial_match:
        fc = 88.0 if fuzzy_cutoff is None else float(fuzzy_cutoff)
        fm = 5 if fuzzy_min_query is None else int(fuzzy_min_query)
        hit = _hanwha_fuzzy_partial_best(
            comment,
            partnames,
            score_cutoff=fc,
            min_query_chars=fm,
        )
        if hit:
            return hit[0], hit[1]
    return None


def clean_component(
    part_type: str,
    spec: str,
    config: Optional[CleanConfig] = None,
    *,
    skip_inferit_presets: bool = False,
) -> str:
    """Main cleaning function."""
    if not spec:
        return ""

    spec = str(spec).strip()

    cfg = _default_config(config)
    if not part_type:
        return clean_other(spec)

    part_type = part_type.upper()

    if "RES" in part_type and not cfg.parse_resistors:
        return spec
    if ("CAP" in part_type or "CAPACITOR" in part_type) and not cfg.parse_capacitors:
        return spec
    if ("IND" in part_type or "INDUCTOR" in part_type) and not cfg.parse_inductors:
        return spec

    if "RES" in part_type:
        return parse_resistor(spec, cfg, skip_inferit_presets=skip_inferit_presets)
    if "CAP" in part_type or "CAPACITOR" in part_type:
        return parse_capacitor(spec, cfg, skip_inferit_presets=skip_inferit_presets)
    if "IND" in part_type or "INDUCTOR" in part_type:
        return parse_inductor(spec, cfg, skip_inferit_presets=skip_inferit_presets)
    return clean_other(spec)


def classify_component_type(orig: str) -> str:
    """
    Heuristic part family: FERRITE_BEAD, INDUCTOR, RESISTOR, CAP, OTHER.
    """
    if not orig:
        return "OTHER"
    t = str(orig).strip()
    t = re.sub(r"\s*<[gG]>\s*$", "", t).strip()
    t = re.sub(r"/\s+", "/", t)
    if extract_thermistor_mpn(t):
        return "OTHER"
    if extract_ferrite_bead_mpn(t):
        return "FERRITE_BEAD"
    t_mix = t
    t = t.upper()
    if re.search(r"\bFERRITE(?:[\s_-]*BEAD)?\b|\bBEAD\b", t):
        return "FERRITE_BEAD"
    if re.search(
        r"\b(CRYSTAL|POWER-IC|TYPEC\s+IC|QUICK\s+SWITCH\s+IC|MOSFET|DIODE|CONNECTOR)\b",
        t,
    ):
        return "OTHER"
    # Standalone IC / ESD / XTAL lines must not become RES via embedded R-codes.
    if re.search(r"(?:^|[\s|])IC[\s,]", t) or re.match(r"^IC[\s,]", t):
        return "OTHER"
    if re.search(r"\b(?:ESD|XTAL|CRYSTAL)\b", t):
        return "OTHER"
    # Power-inductor join (PL_1uH_…) and vendor families — before R-tail false positives
    if re.match(r"^PL_[\d.]", t_mix, re.I) or re.search(
        r"\b(?:SCCT|SCCB|STPI|SWAI|MCW|CCCA)[-\w]*\d",
        t_mix,
        re.I,
    ):
        if re.search(r"[\d.]+\s*(?:uH|nH|mH|H)(?![A-Za-z0-9])", t_mix, re.I):
            return "INDUCTOR"
    if re.search(r"\bSMD-INDUCTORS?\b", t, re.I):
        return "INDUCTOR"
    if (
        re.search(r"\bWIRE-WOUND\b|\bINDUCTOR\b", t)
        or re.search(r"[\d.]+\s*(?:UH|NH|MH|H)(?![A-Z0-9])", t)
        or re.search(r"(?<![A-Z0-9])(?:UH|NH|MH)(?![A-Z0-9])", t)
    ):
        return "INDUCTOR"
    if re.search(r"\b(?:POSCAP|POS)\b", t) and re.search(
        r"[\d.]+\s*(?:UF|NF|PF)\b|[\d.]+\s*U\s*/\s*[\d.]+\s*V\b", t
    ):
        return "CAP"
    if re.search(r"(?:/|^)CL[0-9]{2}[A-Z0-9]", t, re.I) or re.match(
        r"^CL[0-9]{2}[A-Z0-9]", t, re.I
    ):
        return "CAP"
    if re.search(r"(?:/|^)C0[24]\d{2}[BC]0G", t, re.I) or re.match(
        r"^C0\d{3}[A-Z0-9]{6,}", t, re.I
    ):
        return "CAP"
    if re.search(r"(?:/|^)V\d{3}K\d{4}X[57]R", t, re.I) or re.match(
        r"^V\d{3}K\d{4}X[57]R", t, re.I
    ):
        return "CAP"
    if re.search(r"(?:/|^)C1005NP", t, re.I) or re.match(r"^C1005NP", t, re.I):
        return "CAP"
    # CG line: 0402CG100J500NT carries the 3-digit EIA value, 0402CG0R5C500NT the
    # decimal "0R5" one (R = decimal point); the letter before the 3 voltage digits
    # also covers C = ±0.25pF. The B branch is left byte-identical to before.
    if re.search(r"(?:/|^)\d{4}(?:CG(?:\d{3}|\dR\d)|B\d{3})[A-Z]\d{3}NT", t, re.I):
        return "CAP"
    if re.search(r"(?:/|^)GRM[0-9A-Z]+", t, re.I):
        return "CAP"
    if re.search(r"(?:/|^)(E|J|T|U)MK[0-9]", t, re.I):
        return "CAP"
    if re.search(
        r"(?:/|^)(0201|0402|0603|0805|1206|1210|2010|2512)(B|N|X).",
        t,
        re.I,
    ):
        return "CAP"
    if "MLCC" not in t and re.search(
        r"/(RC[0-9]{2,4}[A-Z0-9-]*|RT[0-9]{2,4}[A-Z0-9-]*|RM|WR|RB)(?=[A-Z0-9-]|<| |$)",
        t,
        re.I,
    ):
        return "RESISTOR"
    if "MLCC" not in t and re.match(r"^(WR|RM|RB)[0-9]{2}[A-Z0-9-]*", t, re.I):
        return "RESISTOR"
    if "MLCC" not in t and re.match(
        r"^R[CT](0201|0402|0603|0805|1206|1210|2010|2512)(?:[A-Z]{1,2})?-",
        t,
    ):
        return "RESISTOR"
    if (
        "MLCC" not in t
        and not re.search(r"[\d.]+\s*(?:uH|nH|mH|H)(?![A-Za-z0-9])", t_mix, re.I)
        and not re.search(r"\b(?:SCCT|SCCB|STPI|SWAI|MCW|CCCA)[-\w]*\d", t_mix, re.I)
        and re.search(r"[-/][0-9]+(?:\.[0-9]+)?R[0-9](?:<|[A-Z]|[LJ]|$)", t, re.I)
    ):
        return "RESISTOR"
    if re.search(r"\bTHERMISTOR\b", t):
        return "OTHER"
    if re.search(r"\bNTC\b", t) and re.search(
        r"\([^)]*\b(?:ERTJ|NCP|NTCG)[A-Z0-9]", t_mix, re.I
    ):
        return "OTHER"
    if re.match(r"^RES[_ ]", t) or re.search(r"\bCHIP\s+RES", t, re.I):
        if has_strict_chip_case_size(t) or re.search(r"\d+[RKM](?!\w)|OHM|1/\d+W", t):
            return "RESISTOR"
    has_wattage = bool(re.search(r"1/\d+W", t))
    has_resistor_value = (
        bool(re.search(r"\d+[RKM](?!\w)", t)) and "X5R" not in t and "X7R" not in t
    )
    has_ohm = "OHM" in t
    if has_wattage or has_resistor_value or has_ohm:
        if has_strict_chip_case_size(t) or re.search(r"\bCHIP\s+RES", t, re.I):
            return "RESISTOR"
        return "OTHER"
    if re.search(r"\bMLCC[\s_]", t, re.I) or any(
        x in t for x in ("X7R", "X5R", "COG", "NPO", "NP0", "C0G")
    ):
        return "CAP"
    if any(m in t for m in ("UF", "NF", "PF")):
        if has_strict_chip_case_size(t):
            return "CAP"
        return "OTHER"
    return "OTHER"


def _type_tag_for_classify(ctype: str) -> str:
    if ctype == "RESISTOR":
        return "RESISTOR"
    if ctype == "CAP":
        return "CAP"
    if ctype == "INDUCTOR":
        return "INDUCTOR"
    if ctype == "FERRITE_BEAD":
        return "FERRITE_BEAD"
    return "OTHER"


def _map_classify_to_part_code(ctype: str) -> str:
    if ctype == "INDUCTOR":
        return "IND"
    if ctype == "RESISTOR":
        return "RES"
    if ctype == "CAP":
        return "CAP"
    if ctype == "FERRITE_BEAD":
        return "FB"
    return "OTHER"


def _ensure_src_on_path() -> None:
    import os
    import sys

    d = os.path.dirname(os.path.abspath(__file__))
    if d not in sys.path:
        sys.path.insert(0, d)


def _try_parse_vendor_pn(
    orig: str, classify_type: str, config: CleanConfig
) -> Optional[str]:
    if not config.use_pn_codecs or classify_type not in ("RESISTOR", "CAP"):
        return None
    if classify_type == "RESISTOR" and not config.parse_resistors:
        return None
    if classify_type == "CAP" and not config.parse_capacitors:
        return None
    ct = "RES" if classify_type == "RESISTOR" else "CAP"
    try:
        _ensure_src_on_path()
        from parsers.bom_text_utils import joined_clean_comment_mpn
        from pn_original import parse_pn

        mpn = joined_clean_comment_mpn(orig, config.double_comment_separator)
        return parse_pn(mpn.strip(), ct, config)
    except Exception:
        logger.error(
            "parse_pn failed for %r (%s); falling back to the generic regex parser",
            orig,
            ct,
            exc_info=True,
        )
        return None


def _vendor_pn_alternatives(s: str, config: CleanConfig) -> List[str]:
    """Vendor part numbers to try for one Clean BOM cell, best source first.

    A joined row (``10K/1% | RC0603FR-0710KL``) carries the part number in the
    trailing segment, and the leading description may itself contain slashes
    (``10K/1%``, ``0.1uF/50V``) that must never be mistaken for the PN list.
    A bare multi-PN cell (``PN1/PN2/PN3``) has no trailing segment, so the
    first segment is used instead. Both sources are offered in that order and
    the first one a codec accepts wins.
    """
    from parsers.bom_text_utils import split_joined_clean_comment

    sep = config.double_comment_separator
    bom, _label, mpn = split_joined_clean_comment(s, sep)
    sources: List[str] = []
    if (mpn or "").strip():
        sources.append(mpn.strip())
    if bom and "/" in bom and " " not in bom and "_" not in bom:
        sources.append(bom.strip())
    if not sources:
        sources.append(str(s).strip())

    alternatives: List[str] = []
    for source in sources:
        for part in source.split("/"):
            part = part.strip()
            if part and part not in alternatives:
                alternatives.append(part)
    return alternatives


def _try_parse_vendor_pn_res_cap_any(
    orig: str, config: CleanConfig, hint: str
) -> Optional[Tuple[str, str]]:
    """Try to parse vendor PN, handling multiple alternatives separated by '/'.

    When the MPN contains '/' (e.g., 'PN1/PN2/PN3'), try each alternative
    and return the first successful parse (legacy first-match-wins behavior).
    """
    if not config.use_pn_codecs:
        return None
    if extract_thermistor_mpn(str(orig).strip()):
        return None

    for alt in _vendor_pn_alternatives(orig, config):
        if hint in ("RESISTOR", "CAP"):
            order = [hint, "CAP" if hint == "RESISTOR" else "RESISTOR"]
        else:
            order = ["CAP", "RESISTOR"]

        for cls in order:
            out = _try_parse_single_vendor_pn(alt, cls, config)
            if out:
                return (out, cls)

    return None


def _clean_one_try_library(
    s: str, cfg: CleanConfig
) -> Optional[Tuple[str, str, str, str]]:
    if not cfg.use_component_library:
        return None
    try:
        from component_library import lookup_component

        lib_path = cfg.component_library_path or None
        lib_entry = lookup_component(s, lib_path)
    except Exception:
        logger.error(
            "component library lookup failed for %r; "
            "skipping the curated override (parts fall through to generic parsing)",
            s,
            exc_info=True,
        )
        return None
    if not lib_entry:
        return None
    eff = str(lib_entry.type or "OTHER").upper()
    c_eff = (
        "CAP"
        if eff in ("CAP", "CAPACITOR")
        else "RESISTOR"
        if eff in ("RES", "RESISTOR")
        else "INDUCTOR"
        if eff in ("IND", "INDUCTOR")
        else eff
    )
    if c_eff not in ("RESISTOR", "CAP", "INDUCTOR", "OTHER"):
        c_eff = "OTHER"
    cleaned = str(lib_entry.cleaned)
    if c_eff == "RESISTOR":
        cleaned = apply_prefix(cleaned, cfg.resistor_prefix, cfg)
    elif c_eff == "CAP":
        cleaned = apply_prefix(cleaned, cfg.cap_prefix, cfg)
    elif c_eff == "INDUCTOR":
        cleaned = apply_prefix(cleaned, cfg.inductor_prefix, cfg)
    return (
        cleaned,
        _type_tag_for_classify(c_eff),
        _map_classify_to_part_code(c_eff),
        "library",
    )


def _other_type_parse_target(s: str, sep: str) -> str:
    """Prose for an unknown type, unless the joined tail really is a part number.

    A BOM joined with a quantity column («… | 1») leaves a tail that is not an
    MPN. Taking it anyway made ``clean_other`` return the quantity, so the
    preview showed «1» / «30» instead of the part. ``looks_like_part_number``
    keeps the MPN-first behaviour for real part numbers (including MPN-first
    joins, which ``split_joined_clean_comment`` already reorders) and falls back
    to the description for everything else.
    """
    from parsers.bom_text_utils import (
        joined_clean_comment_bom_prose,
        joined_clean_comment_mpn,
        looks_like_part_number,
    )

    prose = joined_clean_comment_bom_prose(s, sep)
    tail = joined_clean_comment_mpn(s, sep)
    if tail and tail != s and looks_like_part_number(tail):
        return tail
    return prose or s


def _clean_one_regex_phase(
    s: str,
    ctype: str,
    cfg: CleanConfig,
    inferit_executed: bool,
) -> Tuple[str, str, str, str]:
    from parsers.bom_text_utils import joined_clean_comment_bom_prose

    bom = joined_clean_comment_bom_prose(s, cfg.double_comment_separator)
    parse_target = bom or s
    # A joined row carries a description and a part number. Where nothing can
    # decode the type the description only yields fragments (H3.2, AL6063-T5_PAD),
    # so the part number - the actual identity - wins instead. Single-segment input
    # makes both helpers return the same string, which keeps today's behaviour.
    if ctype == "OTHER":
        parse_target = _other_type_parse_target(s, cfg.double_comment_separator)
    if ctype == "RESISTOR" and not cfg.parse_resistors:
        return s, "RESISTOR", "RES", "off"
    if ctype == "CAP" and not cfg.parse_capacitors:
        return s, "CAP", "CAP", "off"
    if ctype == "INDUCTOR" and not cfg.parse_inductors:
        cleaned_o = clean_other(s)
        if cleaned_o:
            return cleaned_o, "INDUCTOR", "OTHER", "regex"
        return s, "INDUCTOR", "OTHER", "other"
    part_code = _map_classify_to_part_code(ctype)
    note = "regex" if ctype in ("RESISTOR", "CAP", "INDUCTOR") else "other"
    return (
        clean_component(
            part_code,
            parse_target,
            cfg,
            skip_inferit_presets=inferit_executed,
        ),
        _type_tag_for_classify(ctype),
        part_code,
        note,
    )


def _clean_one_skip_regex(
    s: str, ctype: str, cfg: CleanConfig
) -> Tuple[str, str, str, str]:
    if ctype == "RESISTOR" and not cfg.parse_resistors:
        return s, "RESISTOR", "RES", "off"
    if ctype == "CAP" and not cfg.parse_capacitors:
        return s, "CAP", "CAP", "off"
    if ctype == "INDUCTOR" and not cfg.parse_inductors:
        return s, "INDUCTOR", "OTHER", "other"
    part_code = _map_classify_to_part_code(ctype)
    return s, _type_tag_for_classify(ctype), part_code, "other"


def _collect_inferit_arbiter_candidates(
    s: str, ctype: str, cfg: CleanConfig, disabled: frozenset[str]
) -> List[ParserCandidate]:
    if "inferit" in disabled:
        return []
    out: List[ParserCandidate] = []
    if ctype == "RESISTOR" and cfg.parse_resistors:
        detail = parse_inferit_resistor_fields(s, cfg)
        if detail:
            raw_f, formatted = detail
            if formatted:
                out.append(
                    ParserCandidate(
                        "inferit_res",
                        "inferit",
                        formatted,
                        "RESISTOR",
                        "RES",
                        "regex",
                        dict(raw_f),
                    )
                )
    elif ctype == "CAP" and cfg.parse_capacitors:
        detail = parse_inferit_capacitor_fields(s, cfg)
        if detail:
            raw_f, formatted = detail
            if formatted:
                out.append(
                    ParserCandidate(
                        "inferit_cap",
                        "inferit",
                        formatted,
                        "CAP",
                        "CAP",
                        "regex",
                        dict(raw_f),
                    )
                )
    elif ctype == "INDUCTOR" and cfg.parse_inductors:
        detail = parse_inferit_inductor_fields(s, cfg)
        if detail:
            raw_f, formatted = detail
            if formatted:
                out.append(
                    ParserCandidate(
                        "inferit_ind",
                        "inferit",
                        formatted,
                        "INDUCTOR",
                        "IND",
                        "regex",
                        dict(raw_f),
                    )
                )
    return out


def _try_thermistor_clean(s: str) -> Optional[Tuple[str, str, str, str]]:
    mpn = extract_thermistor_mpn(s.strip())
    if not mpn:
        return None
    return (mpn, "OTHER", "OTHER", "thermistor")


def _try_ferrite_bead_clean(s: str) -> Optional[Tuple[str, str, str, str]]:
    mpn = extract_ferrite_bead_mpn(s.strip())
    if not mpn:
        return None
    return (mpn, "FERRITE_BEAD", "FB", "ferrite_bead")


def _ferrite_bead_passthrough(s: str, sep: str = "") -> Tuple[str, str, str, str]:
    """Keep FERRITE_BEAD type even when series MPN is unknown (no RES/IND fallthrough).

    The joined tail is taken only when it looks like a real part number; a
    quantity tail (``FERRITE BEAD 600R | 1``) must not become the cleaned value.
    """
    hit = _try_ferrite_bead_clean(s)
    if hit:
        return hit
    cleaned = _other_type_parse_target(s, sep)
    return (cleaned, "FERRITE_BEAD", "FB", "other")


def _try_special_other_clean(s: str) -> Optional[Tuple[str, str, str, str]]:
    return _try_ferrite_bead_clean(s) or _try_thermistor_clean(s)


def _collect_thermistor_arbiter_candidates(s: str) -> List[ParserCandidate]:
    mpn = extract_thermistor_mpn(s.strip())
    if not mpn:
        return []
    return [
        ParserCandidate(
            name="thermistor",
            tier="thermistor",
            cleaned=mpn,
            type_tag="OTHER",
            part_code="OTHER",
            source_note="thermistor",
            slots={"mpn": mpn},
        )
    ]


def _collect_ferrite_bead_arbiter_candidates(s: str) -> List[ParserCandidate]:
    mpn = extract_ferrite_bead_mpn(s.strip())
    if not mpn:
        return []
    return [
        ParserCandidate(
            name="ferrite_bead",
            tier="ferrite_bead",
            cleaned=mpn,
            type_tag="FERRITE_BEAD",
            part_code="FB",
            source_note="ferrite_bead",
            slots={"mpn": mpn},
        )
    ]


def _collect_special_other_arbiter_candidates(s: str) -> List[ParserCandidate]:
    return _collect_ferrite_bead_arbiter_candidates(
        s
    ) + _collect_thermistor_arbiter_candidates(s)


def _collect_hanwha_partial_arbiter_candidate(
    s: str, cfg: CleanConfig
) -> Optional[ParserCandidate]:
    if not (cfg.hanwha_partial_match and cfg.use_hanwha_mdb and cfg.hanwha_partnames):
        return None
    if _hanwha_primary_match(
        s, cfg.hanwha_partnames, partial_match=cfg.hanwha_partial_match
    ):
        return None
    hit = _hanwha_fuzzy_partial_best(
        s,
        cfg.hanwha_partnames,
        score_cutoff=cfg.hanwha_partial_fuzzy_cutoff,
        min_query_chars=cfg.hanwha_partial_fuzzy_min_query,
    )
    if not hit:
        return None
    pn, src, sc = hit
    return ParserCandidate(
        name="hanwha_partial",
        tier="hanwha_partial",
        cleaned=pn,
        type_tag="OTHER",
        part_code="OTHER",
        source_note=src,
        slots={"mpn": pn, "fuzzy_score": f"{sc:.1f}"},
    )


def _collect_vendor_arbiter_candidates(
    s: str, eff_vendor: str, cfg: CleanConfig, disabled: frozenset[str]
) -> List[ParserCandidate]:
    """Collect vendor PN candidates, trying each "/" alternative separately.

    When a BOM row contains multiple alternative vendor PNs separated by "/"
    (e.g., "PN1/PN2/PN3"), we try each one and let the arbiter pick the best.
    """
    if "vendor" in disabled or not cfg.use_pn_codecs:
        return []
    if eff_vendor not in ("RESISTOR", "CAP", "OTHER"):
        return []
    # Thermistor PNs are owned by the thermistor pass-through, not by a chip
    # codec; keep that guard identical to the legacy vendor entry point.
    if extract_thermistor_mpn(str(s).strip()):
        return []

    candidates = []
    for idx, alt in enumerate(_vendor_pn_alternatives(s, cfg)):
        # Try to parse this alternative
        if eff_vendor in ("RESISTOR", "CAP"):
            order = [eff_vendor, "CAP" if eff_vendor == "RESISTOR" else "RESISTOR"]
        else:
            order = ["CAP", "RESISTOR"]

        for cls in order:
            parsed = _try_parse_single_vendor_pn(alt, cls, cfg)
            if parsed:
                pnv = enrich_vendor_cleaned_from_bom(s, parsed, cls, cfg)
                pnv = reformat_cleaned_pn(pnv, cls, cfg)
                src_note = "vendor" if cfg.use_vendor_pn else "pn"
                slots = vendor_pn_slots_from_string(pnv, cfg.output_separator)
                candidates.append(
                    ParserCandidate(
                        name=f"vendor_pn_{idx}",
                        tier="vendor",
                        cleaned=str(pnv).strip(),
                        type_tag=_type_tag_for_classify(cls),
                        part_code=_map_classify_to_part_code(cls),
                        source_note=src_note,
                        slots=slots,
                    )
                )
                break  # First successful type for this PN

    return candidates


def _try_parse_single_vendor_pn(
    bare_pn: str, classify_type: str, config: CleanConfig
) -> Optional[str]:
    """Parse a single bare PN (no "/" splitting, no double-comment extraction)."""
    if not config.use_pn_codecs or classify_type not in ("RESISTOR", "CAP"):
        return None
    if classify_type == "RESISTOR" and not config.parse_resistors:
        return None
    if classify_type == "CAP" and not config.parse_capacitors:
        return None
    ct = "RES" if classify_type == "RESISTOR" else "CAP"
    try:
        _ensure_src_on_path()
        from pn_original import parse_pn

        return parse_pn(bare_pn.strip(), ct, config)
    except Exception:
        logger.error("parse_pn failed for %r (%s)", bare_pn, ct, exc_info=True)
        return None


def _collect_regex_arbiter_candidates(
    s: str, ctype: str, cfg: CleanConfig
) -> List[ParserCandidate]:
    from parsers.bom_text_utils import joined_clean_comment_bom_prose

    # Mirror _clean_one_regex_phase: the regex parsers read values out of the
    # description, so feed them the prose rather than the raw joined cell - and let
    # an unrecognised type fall back to the part number instead of the prose, where
    # it would only produce fragments.
    target = joined_clean_comment_bom_prose(s, cfg.double_comment_separator) or s
    if ctype == "OTHER":
        target = _other_type_parse_target(s, cfg.double_comment_separator)
    cands: List[ParserCandidate] = []
    if ctype == "RESISTOR" and cfg.parse_resistors:
        sl, cleaned = parse_resistor_token_fields(target, cfg)
        if str(cleaned).strip():
            cands.append(
                ParserCandidate(
                    "regex_res",
                    "regex_rcl",
                    cleaned,
                    "RESISTOR",
                    "RES",
                    "regex",
                    sl,
                )
            )
    elif ctype == "CAP" and cfg.parse_capacitors:
        sl, cleaned = parse_capacitor_token_fields(target, cfg)
        if str(cleaned).strip():
            cands.append(
                ParserCandidate(
                    "regex_cap",
                    "regex_rcl",
                    cleaned,
                    "CAP",
                    "CAP",
                    "regex",
                    sl,
                )
            )
    elif ctype == "INDUCTOR" and cfg.parse_inductors:
        sl, cleaned = parse_inductor_token_fields(target, cfg)
        if str(cleaned).strip():
            cands.append(
                ParserCandidate(
                    "regex_ind",
                    "regex_rcl",
                    cleaned,
                    "INDUCTOR",
                    "IND",
                    "regex",
                    sl,
                )
            )
    else:
        co = clean_other(target)
        if str(co).strip():
            cands.append(
                ParserCandidate(
                    "regex_other",
                    "regex_other",
                    co,
                    "OTHER",
                    "OTHER",
                    "other",
                    {"mpn": co},
                )
            )
    return cands


def _clean_one_regex_master(
    s: str,
    ctype: str,
    eff_vendor: str,
    cfg: CleanConfig,
) -> Tuple[str, str, str, str, str, Optional[float]]:
    """
    Like clean_one but inferit/vendor/regex compete via arbiter; library/hanwha strict.
    Returns (cleaned, type_tag, part_code, source, score_debug, arbiter_win_score or None).
    """
    order = canonical_pipeline_order(cfg.clean_pipeline_order)
    disabled = frozenset(x.strip().lower() for x in cfg.clean_pipeline_disabled if x)
    inferit_pipeline_on = "inferit" not in disabled
    master_candidates: List[ParserCandidate] = []

    for step in order:
        sid = str(step).strip().lower()
        if sid in disabled:
            continue
        if sid == "inferit":
            master_candidates.extend(
                _collect_inferit_arbiter_candidates(s, ctype, cfg, disabled)
            )
        elif sid == "vendor":
            master_candidates.extend(
                _collect_vendor_arbiter_candidates(s, eff_vendor, cfg, disabled)
            )
        elif sid == "library":
            lib_hit = _clean_one_try_library(s, cfg)
            if lib_hit:
                return (*lib_hit, "", None)
        elif sid == "hanwha":
            sp = _try_special_other_clean(s)
            if sp:
                return (sp[0], sp[1], sp[2], sp[3], "", None)
            if ctype != "OTHER":
                continue
            if cfg.use_hanwha_mdb and cfg.hanwha_partnames:
                hit = match_hanwha_mdb_partname(
                    s,
                    cfg.hanwha_partnames,
                    partial_match=cfg.hanwha_partial_match,
                    fuzzy_cutoff=cfg.hanwha_partial_fuzzy_cutoff,
                    fuzzy_min_query=cfg.hanwha_partial_fuzzy_min_query,
                )
                if hit:
                    return hit[0], "OTHER", "OTHER", hit[1], "", None
        elif sid == "regex":
            master_candidates.extend(_collect_special_other_arbiter_candidates(s))
            if "hanwha" not in disabled:
                hp = _collect_hanwha_partial_arbiter_candidate(s, cfg)
                if hp and ctype == "OTHER":
                    master_candidates.append(hp)
            master_candidates.extend(_collect_regex_arbiter_candidates(s, ctype, cfg))
            picked = pick_best(master_candidates)
            if picked:
                winner, score, dbg = picked
                return (
                    winner.cleaned,
                    winner.type_tag,
                    winner.part_code,
                    winner.source_note,
                    f"win={score:.0f} | {dbg}",
                    float(score),
                )
            if "regex" in disabled:
                sp = _try_special_other_clean(s)
                if sp:
                    return (*sp, "", None)
                z = _clean_one_skip_regex(s, ctype, cfg)
                return (*z, "", None)
            ph = _clean_one_regex_phase(
                s, ctype, cfg, inferit_executed=inferit_pipeline_on
            )
            return (*ph, "", None)

    if "regex" in disabled:
        sp = _try_special_other_clean(s)
        if sp:
            return (*sp, "", None)
        z = _clean_one_skip_regex(s, ctype, cfg)
        return (*z, "", None)
    ph = _clean_one_regex_phase(s, ctype, cfg, inferit_executed=inferit_pipeline_on)
    return (*ph, "", None)


def _clean_one_pipeline_legacy(
    s: str,
    ctype: str,
    eff_vendor: str,
    cfg: CleanConfig,
) -> Tuple[str, str, str, str]:
    """First-match wins over pipeline steps (no regex_master)."""
    from parsers.bom_text_utils import joined_clean_comment_bom_prose

    bom = joined_clean_comment_bom_prose(s, cfg.double_comment_separator)
    order = canonical_pipeline_order(cfg.clean_pipeline_order)
    disabled = frozenset(x.strip().lower() for x in cfg.clean_pipeline_disabled if x)
    inferit_executed = False

    for step in order:
        sid = str(step).strip().lower()
        if sid in disabled:
            continue
        if sid == "inferit":
            inferit_executed = True
            preset_cleaned = None
            parse_bom = bom or s
            if ctype == "RESISTOR" and cfg.parse_resistors:
                preset_cleaned = parse_inferit_resistor(parse_bom, cfg)
            elif ctype == "CAP" and cfg.parse_capacitors:
                preset_cleaned = parse_inferit_capacitor(parse_bom, cfg)
            elif ctype == "INDUCTOR" and cfg.parse_inductors:
                preset_cleaned = parse_inferit_inductor(parse_bom, cfg)
            if preset_cleaned:
                return (
                    preset_cleaned,
                    _type_tag_for_classify(ctype),
                    _map_classify_to_part_code(ctype),
                    "regex",
                )
        elif sid == "vendor":
            pnr: Optional[Tuple[str, str]] = None
            if eff_vendor in ("RESISTOR", "CAP", "OTHER"):
                pnr = _try_parse_vendor_pn_res_cap_any(s, cfg, eff_vendor)
            if pnr:
                pnv, eff = pnr[0], pnr[1]
                pnv = enrich_vendor_cleaned_from_bom(s, pnv, eff, cfg)
                pnv = reformat_cleaned_pn(pnv, eff, cfg)
                src = "vendor" if cfg.use_vendor_pn else "pn"
                return (
                    pnv,
                    _type_tag_for_classify(eff),
                    _map_classify_to_part_code(eff),
                    src,
                )
        elif sid == "library":
            lib_hit = _clean_one_try_library(s, cfg)
            if lib_hit:
                return lib_hit
        elif sid == "hanwha":
            sp = _try_special_other_clean(s)
            if sp:
                return sp
            if ctype != "OTHER":
                continue
            if cfg.use_hanwha_mdb and cfg.hanwha_partnames:
                hit = match_hanwha_mdb_partname(
                    s,
                    cfg.hanwha_partnames,
                    partial_match=cfg.hanwha_partial_match,
                    fuzzy_cutoff=cfg.hanwha_partial_fuzzy_cutoff,
                    fuzzy_min_query=cfg.hanwha_partial_fuzzy_min_query,
                )
                if hit:
                    return hit[0], "OTHER", "OTHER", hit[1]
        elif sid == "regex":
            sp = _try_special_other_clean(s)
            if sp:
                return sp
            return _clean_one_regex_phase(s, ctype, cfg, inferit_executed)

    if "regex" in disabled:
        sp = _try_special_other_clean(s)
        if sp:
            return sp
        return _clean_one_skip_regex(s, ctype, cfg)

    sp = _try_special_other_clean(s)
    if sp:
        return sp
    return _clean_one_regex_phase(s, ctype, cfg, inferit_executed)


def clean_one(
    orig: str, config: Optional[CleanConfig] = None
) -> Tuple[str, str, str, str]:
    """
    One BOM comment → cleaned string, display type, part code, source note.

    Source: '' | 'vendor' | 'pn' | 'library' | 'regex' | 'other' | 'off' | 'hanwha_mdb'
      | 'PARTIAL hanwha_mdb' | 'thermistor' | 'ferrite_bead'
    """
    cfg = _default_config(config)
    if not str(orig).strip():
        return "", "OTHER", "OTHER", ""
    s = str(orig).strip()
    from parsers.bom_text_utils import joined_clean_comment_bom_prose

    bom_prose = joined_clean_comment_bom_prose(s, cfg.double_comment_separator)
    ctype = classify_component_type(bom_prose or s)
    if ctype == "FERRITE_BEAD":
        return _ferrite_bead_passthrough(s, cfg.double_comment_separator)
    eff_vendor = ctype
    if ctype == "INDUCTOR" and not cfg.parse_inductors:
        eff_vendor = "OTHER"

    if cfg.regex_master_enabled:
        quad = _clean_one_regex_master(s, ctype, eff_vendor, cfg)
        return quad[0], quad[1], quad[2], quad[3]

    return _clean_one_pipeline_legacy(s, ctype, eff_vendor, cfg)


#: Template token -> the role name clean_alerts reports it as. Roles the alert
#: does not check (``watt``, ``Imax``, ``DCR``) are simply absent here, so they
#: never inflate the "present" count.
_ALERT_ROLE_BY_TOKEN = {
    "pack": "package",
    "nom": "nominal",
    "%": "tolerance",
    "V": "voltage",
    "film": "film",
}
_RES_ALERT_TOKENS = ("pack", "nom", "%")
_CAP_ALERT_TOKENS = ("pack", "nom", "V", "film", "%")


def _alert_roles(template: tuple[str, ...], tokens: tuple[str, ...]) -> tuple[str, ...]:
    """Roles the configured template will actually emit, in alert order.

    ``clean_component`` owns the emitting side, so it also owns the expectation:
    a role the user removed from their template is not missing from the output,
    it was never asked for.
    """
    wanted = {str(t).strip() for t in tokens}
    roles: list[str] = []
    for raw in template:
        token = str(raw).strip()
        if token not in wanted:
            continue
        role = _ALERT_ROLE_BY_TOKEN.get(token)
        if role and role not in roles:
            roles.append(role)
    return tuple(roles)


def _alert_for(cleaned: str, type_tag: str, cfg: CleanConfig) -> str:
    """The alert text for one cleaned row, told what the config asked for."""
    return analyze_token_alert(
        cleaned,
        type_tag,
        separator=cfg.output_separator,
        resistor_ohm_r_suffix=cfg.resistor_include_ohm_r_suffix,
        resistor_roles=_alert_roles(cfg.resistor_template, _RES_ALERT_TOKENS),
        cap_roles=_alert_roles(cfg.cap_template, _CAP_ALERT_TOKENS),
    ).as_text()


def clean_preview(
    comments: list[str], config: Optional[CleanConfig] = None
) -> list[tuple]:
    """
    One row =
      (#, original, cleaned, type_tag, source, alert)
      or (#, original, cleaned, type_tag, source, arbiter_detail, win_score_str, alert).

    Trailing Arbiter / Win%% columns appear when both regex_master_enabled and
    regex_master_preview_scores are True.
    """
    cfg = default_clean_config(config)
    want_extra = cfg.regex_master_enabled and cfg.regex_master_preview_scores
    results: list[tuple] = []
    echo_preview = (
        os.environ.get("VALVET_CLEAN_PREVIEW_LOG", "").strip().lower()
        or os.environ.get("BOOMER_CLEAN_PREVIEW_LOG", "").strip().lower()
    ) in (
        "1",
        "true",
        "yes",
        "on",
    )
    for i, comment in enumerate(comments):
        orig = str(comment) if comment is not None else ""
        if not (orig and str(orig).strip()):
            row = (
                (i + 1, orig, "", "OTHER", "", "", "", "")
                if want_extra
                else (i + 1, orig, "", "OTHER", "", "")
            )
            results.append(row)
            if echo_preview:
                logger.info(
                    "clean_preview row=%s type=%s source=%r cleaned=%r orig=%.120s",
                    row[0],
                    row[3],
                    row[4],
                    row[2],
                    row[1],
                )
            continue
        raw = str(orig).strip()
        from parsers.bom_text_utils import joined_clean_comment_bom_prose

        bom_prose = joined_clean_comment_bom_prose(raw, cfg.double_comment_separator)
        ctype = classify_component_type(bom_prose or raw)
        if ctype == "FERRITE_BEAD":
            a, b, _pc, d = _ferrite_bead_passthrough(raw, cfg.double_comment_separator)
            alert = _alert_for(a, b, cfg)
            if alert:
                append_missing_tokens_log(
                    {
                        "row": i + 1,
                        "type": b,
                        "source": d,
                        "original": raw,
                        "cleaned": a,
                        "alert": alert,
                    }
                )
            row = (
                (i + 1, raw, a, b, d, "", "", alert)
                if want_extra
                else (i + 1, raw, a, b, d, alert)
            )
            results.append(row)
            if echo_preview:
                logger.info(
                    "clean_preview row=%s type=%s source=%r cleaned=%r orig=%.120s",
                    row[0],
                    row[3],
                    row[4],
                    row[2],
                    row[1],
                )
            continue
        eff_vendor = (
            ctype if not (ctype == "INDUCTOR" and not cfg.parse_inductors) else "OTHER"
        )
        if cfg.regex_master_enabled:
            a, b, c, d, dbg, wsc = _clean_one_regex_master(raw, ctype, eff_vendor, cfg)
            alert = _alert_for(a, b, cfg)
            if alert:
                append_missing_tokens_log(
                    {
                        "row": i + 1,
                        "type": b,
                        "source": d,
                        "original": raw,
                        "cleaned": a,
                        "alert": alert,
                    }
                )
            if want_extra:
                w_s = "" if wsc is None else f"{wsc:.0f}"
                row = (i + 1, raw, a, b, d, dbg, w_s, alert)
            else:
                row = (i + 1, raw, a, b, d, alert)
            results.append(row)
            if echo_preview:
                logger.info(
                    "clean_preview row=%s type=%s source=%r cleaned=%r orig=%.120s",
                    row[0],
                    row[3],
                    row[4],
                    row[2],
                    row[1],
                )
        else:
            cleaned, typ, _pc, vnote = _clean_one_pipeline_legacy(
                raw, ctype, eff_vendor, cfg
            )
            alert = _alert_for(cleaned, typ, cfg)
            if alert:
                append_missing_tokens_log(
                    {
                        "row": i + 1,
                        "type": typ,
                        "source": vnote,
                        "original": raw,
                        "cleaned": cleaned,
                        "alert": alert,
                    }
                )
            row = (i + 1, raw, cleaned, typ, vnote, alert)
            results.append(row)
            if echo_preview:
                logger.info(
                    "clean_preview row=%s type=%s source=%r cleaned=%r orig=%.120s",
                    row[0],
                    row[3],
                    row[4],
                    row[2],
                    row[1],
                )
    return results


def _evaluate_clean_input(raw: str, index: int, cfg: CleanConfig) -> dict:
    """Evaluate one independent BOM cell without applying a legacy join split."""
    eval_cfg = replace(cfg, double_comment_separator=None)
    ctype = classify_component_type(raw)
    if ctype == "FERRITE_BEAD":
        cleaned, typ, part_code, source = _ferrite_bead_passthrough(raw, None)
        return {
            "Cleaned": cleaned,
            "Type": typ,
            "Source": source,
            "Arbiter": "",
            "_score": None,
            "_raw": raw,
            "input_index": index,
        }
    eff_vendor = (
        ctype if not (ctype == "INDUCTOR" and not cfg.parse_inductors) else "OTHER"
    )
    if cfg.regex_master_enabled:
        cleaned, typ, part_code, source, debug, score = _clean_one_regex_master(
            raw, ctype, eff_vendor, eval_cfg
        )
    else:
        cleaned, typ, part_code, source = _clean_one_pipeline_legacy(
            raw, ctype, eff_vendor, eval_cfg
        )
        debug, score = "", None
    return {
        "Cleaned": cleaned,
        "Type": typ,
        "Source": source,
        "Arbiter": debug,
        "_score": score,
        "_raw": raw,
        "input_index": index,
    }


def _clean_input_succeeded(result: dict, cfg: CleanConfig) -> bool:
    """A parsed field or a trusted match, not merely a non-empty fallback."""
    cleaned = str(result.get("Cleaned", "")).strip()
    if not cleaned:
        return False
    typ = str(result.get("Type", ""))
    if typ in ("RESISTOR", "CAP", "INDUCTOR"):
        alert = analyze_token_alert(
            cleaned,
            typ,
            separator=cfg.output_separator,
            resistor_ohm_r_suffix=cfg.resistor_include_ohm_r_suffix,
            resistor_roles=_alert_roles(cfg.resistor_template, _RES_ALERT_TOKENS),
            cap_roles=_alert_roles(cfg.cap_template, _CAP_ALERT_TOKENS),
        )
        return alert.present_count > 0
    source = str(result.get("Source", ""))
    if source in {
        "library",
        "hanwha_mdb",
        "PARTIAL hanwha_mdb",
        "thermistor",
        "ferrite_bead",
        "vendor",
        "pn",
    }:
        return True
    return cleaned != str(result.get("_raw", "")).strip()


def clean_preview_inputs(
    inputs: list[object], config: Optional[CleanConfig] = None
) -> list[dict]:
    """Clean independent BOM cells, preserving the winning Original position.

    Each item is either one string or a tuple of source-cell strings. With
    ``combine_input_columns`` the cells are fragments of one component and are
    joined once with token spaces; no separator is ever used to split them back.
    """
    cfg = default_clean_config(config)
    output: list[dict] = []
    for row_index, item in enumerate(inputs, start=1):
        if isinstance(item, str):
            cells = [item.strip()]
        elif item is None:
            cells = []
        else:
            cells = [custom_cell_text(cell).strip() for cell in item]
        candidates = [(i, cell) for i, cell in enumerate(cells) if cell]
        combined = bool(cfg.combine_input_columns and len(candidates) > 1)
        if combined:
            candidates = [(0, " ".join(cell for _i, cell in candidates))]
        results = [
            _evaluate_clean_input(cell, index, cfg) for index, cell in candidates
        ]
        if not results:
            output.append(
                {
                    "#": row_index,
                    "Original": "",
                    "Cleaned": "",
                    "Type": "OTHER",
                    "Source": "",
                    "Arbiter": "",
                    "Win%": "",
                    "Alert": "",
                    "input_index": None,
                    "combined": False,
                }
            )
            continue
        successful = [r for r in results if _clean_input_succeeded(r, cfg)]
        if not cfg.regex_master_enabled:
            winner = successful[0] if successful else results[0]
        elif successful:
            # Library/strict matches have no arbiter score and retain priority.
            winner = min(
                successful,
                key=lambda r: (
                    -(1000.0 if r["_score"] is None else float(r["_score"])),
                    int(r["input_index"]),
                ),
            )
        else:
            winner = results[0]
        alert = _alert_for(str(winner["Cleaned"]), str(winner["Type"]), cfg)
        if alert:
            append_missing_tokens_log(
                {
                    "row": row_index,
                    "type": winner["Type"],
                    "source": winner["Source"],
                    "original": winner["_raw"],
                    "cleaned": winner["Cleaned"],
                    "alert": alert,
                }
            )
        output.append(
            {
                "#": row_index,
                "Original": winner["_raw"],
                "Cleaned": winner["Cleaned"],
                "Type": winner["Type"],
                "Source": winner["Source"],
                "Arbiter": winner["Arbiter"],
                "Win%": (
                    "" if winner["_score"] is None else f"{float(winner['_score']):.0f}"
                ),
                "Alert": alert,
                "input_index": winner["input_index"],
                "combined": combined,
            }
        )
    return output
