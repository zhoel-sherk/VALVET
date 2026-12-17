"""Map a scanned Custom code to its component and its T-OLP feeder slots."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from parsers.tolp_export import TolpExport, TolpFeeder, places_for_parts
from smt_processor import custom_cell_text

STATE_OK = "ok"
STATE_UNKNOWN_CODE = "unknown_code"
STATE_PART_MISSING = "part_missing"
STATE_AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class ScanEntry:
    """One BOM/Merge component carrying the scanned code."""

    code: str
    part: str
    refs: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScanResult:
    """Outcome of one scan."""

    code: str
    state: str
    entries: tuple[ScanEntry, ...] = ()
    feeders: tuple[TolpFeeder, ...] = ()

    @property
    def ok(self) -> bool:
        return self.state == STATE_OK


def normalize_code(code: object) -> str:
    """Barcode text to lookup key.

    Case-insensitive, whitespace-collapsed; ``IN:`` / ``IN-:`` / bare ``IN-``
    are one optional prefix and written as ``IN-``. Empty / NaN / numeric zero
    cells are not codes. Leading zeros are preserved.
    """
    text = " ".join(custom_cell_text(code).split())
    if not text:
        return ""
    up = text.upper()
    if up in ("0", "NAN", "NONE", "NULL"):
        return ""
    up = re.sub(r"^IN\s*(?:[:\-]\s*)+", "IN-", up)
    return up


def _normalize_part_text(value: object) -> str:
    return " ".join(custom_cell_text(value).split())


def _numeric_alias(code: str) -> str:
    """Digits-only alias so IN-00004594, 00004594 and numeric cell 4594 match."""
    m = re.fullmatch(r"(?:IN-)?(\d+)", code)
    if not m:
        return ""
    digits = m.group(1).lstrip("0")
    return digits or "0"


def build_code_index(
    rows: Iterable[Mapping[str, object]],
    code_key: str,
    part_keys: Sequence[str],
    *,
    ref_key: str = "Ref",
) -> dict[str, tuple[ScanEntry, ...]]:
    """``code -> entries`` from merge/BOM rows.

    ``part_keys`` is tried in order (merge ``Value`` first, then a cleaned
    comment); every distinct non-empty value is kept so a code whose BOM row was
    cleaned and one that was not both resolve.
    """
    grouped: dict[tuple[str, str], dict[str, None]] = {}
    for row in rows:
        code = normalize_code(row.get(code_key))
        if not code:
            continue
        parts: list[str] = []
        for key in part_keys:
            value = _normalize_part_text(row.get(key))
            if value and value not in parts:
                parts.append(value)
        if not parts:
            continue
        refs_raw = row.get(ref_key)
        refs = [_normalize_part_text(refs_raw)] if refs_raw is not None else []
        for part in parts:
            bucket = grouped.setdefault((code, part), {})
            for ref in refs:
                if ref:
                    bucket.setdefault(ref, None)

    out: dict[str, list[ScanEntry]] = {}
    for (code, part), refs in sorted(grouped.items()):
        out.setdefault(code, []).append(
            ScanEntry(code=code, part=part, refs=tuple(refs))
        )
    return {code: tuple(entries) for code, entries in out.items()}


def resolve_scan(
    code: str,
    index: Mapping[str, Sequence[ScanEntry]],
    export: TolpExport | None,
) -> ScanResult:
    """Look up ``code`` and the feeder slots of every part it maps to."""
    key = normalize_code(code)
    entries_list = list(index.get(key, ()))
    if not entries_list:
        # Fallback for a numeric Custom cell (4594) vs barcode IN-00004594.
        alias = _numeric_alias(key)
        if alias:
            for other_code, other_entries in index.items():
                if _numeric_alias(other_code) == alias:
                    entries_list.extend(other_entries)
    entries = tuple(entries_list)
    if not entries:
        return ScanResult(code=key, state=STATE_UNKNOWN_CODE)
    if export is None:
        return ScanResult(code=key, state=STATE_PART_MISSING, entries=entries)
    parts: list[str] = []
    for entry in entries:
        if entry.part and entry.part not in parts:
            parts.append(entry.part)
    feeders = tuple(places_for_parts(export, parts))
    if not feeders:
        return ScanResult(code=key, state=STATE_PART_MISSING, entries=entries)
    # Several distinct components, or the same component fed at more than one
    # machine/side/slot, is never a single safe answer for the operator.
    state = STATE_AMBIGUOUS if len(parts) > 1 or len(feeders) > 1 else STATE_OK
    return ScanResult(code=key, state=state, entries=entries, feeders=feeders)


def search_scan(
    query: str,
    index: Mapping[str, Sequence[ScanEntry]],
    export: TolpExport | None,
) -> ScanResult:
    """Manual search by part name or Ref substring (case/whitespace-insensitive)."""
    raw_q = " ".join(str(query or "").split())
    q = raw_q.casefold()
    if not q:
        return ScanResult(code="", state=STATE_UNKNOWN_CODE)
    matched: list[ScanEntry] = []
    seen: set[tuple[str, str, tuple[str, ...]]] = set()
    for code, entries in sorted(index.items()):
        for entry in entries:
            part_key = " ".join(str(entry.part or "").split()).casefold()
            refs_key = [str(r).casefold() for r in entry.refs]
            if q not in part_key and not any(q in r for r in refs_key):
                continue
            key = (entry.code, entry.part, entry.refs)
            if key in seen:
                continue
            seen.add(key)
            matched.append(entry)
    if not matched:
        return ScanResult(code=raw_q, state=STATE_UNKNOWN_CODE)
    entries = tuple(matched)
    parts: list[str] = []
    for entry in entries:
        if entry.part and entry.part not in parts:
            parts.append(entry.part)
    if export is None:
        return ScanResult(code=raw_q, state=STATE_PART_MISSING, entries=entries)
    feeders = tuple(places_for_parts(export, parts))
    if not feeders:
        return ScanResult(code=raw_q, state=STATE_PART_MISSING, entries=entries)
    codes = {e.code for e in entries}
    state = (
        STATE_AMBIGUOUS
        if len(parts) > 1 or len(feeders) > 1 or len(codes) > 1
        else STATE_OK
    )
    return ScanResult(code=raw_q, state=state, entries=entries, feeders=feeders)
