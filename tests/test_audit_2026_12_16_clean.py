"""Regression tests for the 2026-12-16 production-safety audit (Clean/MDB).

Every test pins one verified audit finding; expected values come from the
datasheet/format rules, not from the current codec output.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

import clean_arbiter
import clean_component
from clean_types import CleanConfig
from hanwha_mdb_edit.core.errors import HanwhaSaveError
from machine_library.hanwha_partnames import is_junk_hanwha_partname
from parsers.cap_pars import parse_capacitor_token_fields
from parsers.formatting import capacitor_fields_from_cleaned_segments
from parsers.ind_pars import parse_inductor_token_fields
from parsers.res_pars import parse_resistor_token_fields
from pn_original import yageo_capacitor, yageo_resistor
from services.clean_apply import apply_clean_preview_to_bom, resolve_clean_target_column

# ----------------------------------------------------------------- Clean/PnP codecs


def test_yageo_resistor_three_digit_r_values_are_literal_ohms() -> None:
    assert yageo_resistor.parse("RC0402FR-07100RL", "RES") == "0402_100R_1%"
    assert yageo_resistor.parse("RC0603FR-07680RL", "RES") == "0603_680R_1%"
    assert yageo_resistor.parse("RC0402FR-07499RL", "RES") == "0402_499R_1%"
    # R-decimal spelling keeps working.
    assert yageo_resistor.parse("RC0402FR-074R7L", "RES") == "0402_4.7R_1%"


def test_yageo_capacitor_absolute_pf_npo_r_decimal_and_y5v() -> None:
    assert (
        yageo_capacitor.parse("CC0402CRNPO9BN1R0", "CAP") == "0402_1pF_50V_C0G_0.25pF"
    )
    assert (
        yageo_capacitor.parse("CC0402BRNPO9BN100", "CAP") == "0402_10pF_50V_C0G_0.1pF"
    )
    assert (
        yageo_capacitor.parse("CC0603ZRY5V7BB105", "CAP")
        == "0603_1uF_16V_Y5V_+80%/-20%"
    )
    # Incomplete code must not yield a bare package/dielectric fragment.
    assert yageo_capacitor.parse("CC0402X7R", "CAP") is None


def test_sub_1pf_capacitor_nominal_is_not_parsed_as_tolerance() -> None:
    fields = capacitor_fields_from_cleaned_segments(["0.5pF", "C0G", "50V", "5%"])
    assert fields["nom"] == "0.5pF"
    assert fields["%"] == "5%"
    cfg = CleanConfig(
        use_pn_codecs=True,
        use_hanwha_mdb=False,
        use_component_library=False,
        regex_master_enabled=False,
    )
    row = clean_component.clean_one("0402N0R5J500CT", cfg)
    assert row[0] == "0402_0.5pF_50V_C0G_5%"


def test_resistor_milli_ohm_and_omega_tokens_keep_resistance() -> None:
    cfg = CleanConfig()
    fields, out = parse_resistor_token_fields("10mOHM 0402 1%", cfg)
    assert fields["nom"] == "0.01R"
    assert out == "0402_0.01R_1%"
    fields, out = parse_resistor_token_fields("100Ω 0402 1%", cfg)
    assert fields["nom"] == "100R"
    assert out == "0402_100R_1%"
    fields, out = parse_resistor_token_fields("4.7KΩ 0402 1%", cfg)
    assert fields["nom"] == "4.7K"
    assert out == "0402_4.7K_1%"


def test_capacitor_later_tolerance_does_not_overwrite_nominal() -> None:
    cfg = CleanConfig()
    fields, out = parse_capacitor_token_fields("100pF 50V C0G 0.25pF", cfg)
    assert fields["nom"] == "100PF"
    assert fields["%"] == "0.25pF"
    assert "100pF" in out and "0.25pF" in out
    assert "0.25pF_50V" not in out

    fields, out = parse_capacitor_token_fields("0.5pF/50V 0402 C0G 5%", cfg)
    assert fields["nom"] == "0.5pF"
    assert fields["%"] == "5%"
    assert out == "0402_0.5pF_50V_C0G_5%"


def test_capacitor_micro_sign_and_plus_absolute_tolerance() -> None:
    cfg = CleanConfig()
    for spec in ("0.1µF 16V 0402 X7R", "0.1μF 16V 0402 X7R"):
        fields, out = parse_capacitor_token_fields(spec, cfg)
        assert fields["nom"] == "0.1UF"
        assert out == "0402_0.1uF_16V_X7R"

    fields, _out = parse_capacitor_token_fields("100pF 50V C0G +0.25pF", cfg)
    assert fields["nom"] == "100PF"
    assert fields["%"] == "0.25pF"


def test_inductor_whitespace_spec_sign_and_dcr_preserved() -> None:
    cfg = CleanConfig()
    fields, out = parse_inductor_token_fields("2.2uH +30% 1A 0.5mΩ 0402", cfg)
    assert fields["pack"] == "0402"
    assert fields["nom"] == "2.2UH"
    assert fields["%"] == "30%"
    assert fields["Imax"] == "1A"
    assert fields["DCR"] == "0.5mΩ"
    assert out == "0402_2.2UH_30%_1A_0.5mΩ"


# ----------------------------------------------------------------- Arbiter / clean flow


def test_arbiter_complete_regex_overrides_incomplete_vendor() -> None:
    vendor = clean_arbiter.ParserCandidate(
        name="vendor",
        tier="vendor",
        cleaned="0402_10K",
        type_tag="RESISTOR",
        part_code="RES",
        source_note="pn",
        slots={"p0": "0402", "p1": "10K"},
    )
    regex = clean_arbiter.ParserCandidate(
        name="regex",
        tier="regex_rcl",
        cleaned="0402_10K_1%_1/16W",
        type_tag="RESISTOR",
        part_code="RES",
        source_note="regex",
        slots={"pack": "0402", "nom": "10K", "%": "1%", "watt": "1/16W"},
    )
    picked = clean_arbiter.pick_best([vendor, regex])
    assert picked is not None
    assert picked[0].tier == "regex_rcl"
    assert picked[0].cleaned == "0402_10K_1%_1/16W"


def test_empty_output_separator_does_not_crash_and_uses_underscore() -> None:
    cfg = CleanConfig(output_separator="")
    assert cfg.output_separator == "_"
    assert clean_arbiter.vendor_pn_slots_from_string("a_b", "") == {
        "p0": "a",
        "p1": "b",
    }
    row = clean_component.clean_one(
        "RES 0402 10K 1%",
        CleanConfig(output_separator="", use_pn_codecs=False, use_hanwha_mdb=False),
    )
    assert row[0] == "0402_10K_1%"


def test_ferrite_bead_passthrough_does_not_return_joined_quantity() -> None:
    cleaned, typ, code, source = clean_component._ferrite_bead_passthrough(
        "FERRITE BEAD 600R | 1", "|"
    )
    assert typ == "FERRITE_BEAD"
    assert code == "FB"
    assert cleaned == "FERRITE BEAD 600R"
    assert cleaned != "1"
    cfg = CleanConfig(
        use_pn_codecs=True,
        use_hanwha_mdb=False,
        use_component_library=False,
    )
    assert clean_component.clean_one("FERRITE BEAD 600R | 1", cfg)[0] == (
        "FERRITE BEAD 600R"
    )


def test_clean_apply_lowercase_comment_source_keeps_source_column() -> None:
    df = pd.DataFrame({"Ref": ["R1"], "comment": ["RES 0402 10K 1%"]})
    assert (
        resolve_clean_target_column(df, "comment", replace_source=False)
        == "clean_comment"
    )
    out = apply_clean_preview_to_bom(
        df,
        [{"Cleaned": "0402_10K_1%", "Type": "RESISTOR", "Source": "regex"}],
        [0],
        "comment",
        replace_source=False,
    )
    assert list(out["comment"]) == ["RES 0402 10K 1%"]
    assert list(out["clean_comment"]) == ["0402_10K_1%"]

    df2 = pd.DataFrame(
        {"Ref": ["R1"], "comment": ["old"], "clean_comment": ["existing"]}
    )
    assert (
        resolve_clean_target_column(df2, "comment", replace_source=False)
        == "clean_comment_2"
    )


def test_disabled_hanwha_step_does_not_match_or_beat_regex_other() -> None:
    names = {"LM393", "TP4056"}
    cfg = CleanConfig(
        use_hanwha_mdb=True,
        hanwha_partnames=names,
        hanwha_partial_match=True,
        use_pn_codecs=False,
        use_component_library=False,
        regex_master_enabled=True,
        clean_pipeline_disabled=("hanwha",),
    )
    for raw in ("LM393DR", "TP4O56 CHARGER"):
        row = clean_component.clean_one(raw, cfg)
        assert "hanwha_mdb" not in row[3]


def test_hanwha_partial_candidate_loses_to_regex_other_in_arbiter() -> None:
    hanwha = clean_arbiter.ParserCandidate(
        name="hanwha",
        tier="hanwha_partial",
        cleaned="TP4056",
        type_tag="OTHER",
        part_code="OTHER",
        source_note="PARTIAL hanwha_mdb",
        slots={"part": "TP4056", "fuzzy_score": "100"},
    )
    other = clean_arbiter.ParserCandidate(
        name="regex_other",
        tier="regex_other",
        cleaned="TP4O56",
        type_tag="OTHER",
        part_code="OTHER",
        source_note="other",
        slots={"mpn": "TP4O56", "extra": "CHARGER"},
    )
    picked = clean_arbiter.pick_best([hanwha, other])
    assert picked is not None
    assert picked[0].tier == "regex_other"


# ----------------------------------------------------------------- Hanwha matching


def test_hanwha_longer_bom_pn_is_not_an_exact_mdb_match() -> None:
    names = {"LM393", "STPI0412-1R0M-T2"}
    assert clean_component.match_hanwha_mdb_partname(
        "LM393DR", names, partial_match=False
    ) == ("LM393", "PARTIAL hanwha_mdb")
    assert clean_component.match_hanwha_mdb_partname(
        "STPI0412-1R0M-T2X", names, partial_match=False
    ) == ("STPI0412-1R0M-T2", "PARTIAL hanwha_mdb")


def test_hanwha_normalized_collision_is_ambiguous_and_not_bogus_suffix() -> None:
    names = {"ADDR0110_P055A", "ADDR0110-P055A"}
    hit = clean_component.match_hanwha_mdb_partname(
        "ADDR0110 P055A", names, partial_match=True
    )
    assert hit is not None
    assert hit[1] == "AMBIGUOUS hanwha_mdb"
    assert hit[0] in names
    assert not hit[0].endswith("_")


def test_hanwha_fuzzy_embedded_short_typo_and_variant_rules() -> None:
    assert clean_component.match_hanwha_mdb_partname(
        "TP4O56 CHARGER", {"TP4056"}, partial_match=True
    ) == ("TP4056", "PARTIAL hanwha_mdb")
    # A single longer variant is a partial match, never an exact library hit.
    assert clean_component.match_hanwha_mdb_partname(
        "W25Q128", {"W25Q128JVSIQ_F"}, partial_match=True
    ) == ("W25Q128JVSIQ_F", "PARTIAL hanwha_mdb")
    # Distinct variants tying at the best score are ambiguous.
    hit = clean_component.match_hanwha_mdb_partname(
        "W25Q128", {"W25Q128JVSIQ_F", "W25Q128JVSIQ"}, partial_match=True
    )
    assert hit is not None and hit[1] == "AMBIGUOUS hanwha_mdb"


def test_hanwha_unicode_dash_and_fullwidth_normalization() -> None:
    hit = clean_component.match_hanwha_mdb_partname(
        "LM393\u2011DR", {"LM393-DR"}, partial_match=True
    )
    assert hit is not None
    assert hit[0] == "LM393-DR"
    hit = clean_component.match_hanwha_mdb_partname(
        "ＴＨＬ７４ＡＨＣ１Ｇ０８ＧＣ．ＴＲ",
        {"THL74AHC1G08GC-TR"},
        partial_match=True,
    )
    assert hit is not None
    assert hit[0] == "THL74AHC1G08GC-TR"


def test_hanwha_short_mpns_are_kept_and_junk_is_filtered() -> None:
    for pn in ("SS34", "SS14", "M7", "SS24", "ABM8"):
        assert not is_junk_hanwha_partname(pn)
    for pn in ("Y01", "HDMI", "SO14", "TQFP", "TQFP44", "0603", "0402_", "Xyz_"):
        assert is_junk_hanwha_partname(pn)


def test_clean_config_builder_exposes_hanwha_fuzzy_controls() -> None:
    from services.clean_config import build_clean_config

    cfg = build_clean_config(
        res_template=("pack", "nom", "%"),
        cap_template=("pack", "nom", "V"),
        ind_template=("pack", "nom"),
        hanwha_partial_fuzzy_cutoff=91.0,
        hanwha_partial_fuzzy_min_query=6,
    )
    assert cfg.hanwha_partial_fuzzy_cutoff == 91.0
    assert cfg.hanwha_partial_fuzzy_min_query == 6


# ----------------------------------------------------------------- MDB save/cache


def test_mdb_library_save_uses_one_transaction(mocker, tmp_path: Path) -> None:
    from hanwha_mdb_edit.core.save import _save_library_pyodbc

    mdb = tmp_path / "lib.mdb"
    mdb.write_bytes(b"x")
    conn = mocker.Mock()
    cur = mocker.Mock()
    conn.cursor.return_value = cur
    mocker.patch("hanwha_mdb_edit.core.save.connect_mdb", return_value=conn)
    part_df = pd.DataFrame(
        {
            "PARTNAME": ["A"],
            "PROFILENAME": ["A"],
            "PARTDESC": [" "],
            "CONFIDENCE_LEVEL": [0],
            "USED_MACHINE_SET": [0],
            "VENDORID": [0],
        }
    )
    enriched = pd.DataFrame(
        {
            "PARTNAME": ["A"],
            "PROFILENAME": ["A"],
            "PARENTPROFILE": ["P0"],
            "FEEDINGSPEEDLEVEL": [5],
            "OVERALL_SPEED_LEVEL": [6],
        }
    )
    _save_library_pyodbc(mdb, part_df, enriched)
    assert conn.autocommit is False
    assert conn.cursor.call_count == 1
    assert conn.commit.call_count == 1
    assert not conn.rollback.called
    assert conn.close.call_count == 1
    sqls = " ".join(str(c.args[0]) for c in cur.execute.call_args_list)
    assert "DELETE FROM [PART_Det]" in sqls
    assert "INSERT INTO [PART_Det]" in sqls
    assert "UPDATE [PROFILE_Det]" in sqls
    assert "UPDATE [PROFILECOMDATA_Det]" in sqls
    assert "UPDATE [Q_HANDDATA_Det]" in sqls


def test_mdb_library_save_rolls_back_part_and_profiles_on_error(
    mocker, tmp_path: Path
) -> None:
    from hanwha_mdb_edit.core.save import _save_library_pyodbc

    mdb = tmp_path / "lib.mdb"
    mdb.write_bytes(b"x")
    conn = mocker.Mock()
    cur = mocker.Mock()
    conn.cursor.return_value = cur
    # DELETE + INSERT succeed, profile UPDATE fails.
    cur.execute.side_effect = [None, None, RuntimeError("profile update failed")]
    mocker.patch("hanwha_mdb_edit.core.save.connect_mdb", return_value=conn)
    part_df = pd.DataFrame(
        {
            "PARTNAME": ["A"],
            "PROFILENAME": ["A"],
            "PARTDESC": [" "],
            "CONFIDENCE_LEVEL": [0],
            "USED_MACHINE_SET": [0],
            "VENDORID": [0],
        }
    )
    enriched = pd.DataFrame(
        {
            "PARTNAME": ["A"],
            "PROFILENAME": ["A"],
            "PARENTPROFILE": ["P0"],
        }
    )
    with pytest.raises(HanwhaSaveError, match="profile update failed"):
        _save_library_pyodbc(mdb, part_df, enriched)
    assert conn.autocommit is False
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    conn.close.assert_called_once()


def _write_valid_cache(tmp_path: Path, src: Path) -> tuple[Path, dict]:
    import machine_library.hanwha_sqlite_cache as hanwha_cache

    src.write_bytes(b"source-v1")
    cache = tmp_path / "hanwha_lib"
    cache.mkdir(exist_ok=True)
    con = sqlite3.connect(str(hanwha_cache.sqlite_path(cache)))
    try:
        hanwha_cache._write_df_sqlite(
            con,
            "PART_Det",
            pd.DataFrame(
                [
                    {
                        "PARTNAME": "A",
                        "PROFILENAME": "A",
                        "PARTDESC": "0402",
                    }
                ]
            ),
        )
        con.commit()
    finally:
        con.close()
    st = src.stat()
    meta = {
        "source_path": str(src.resolve()),
        "source_mtime": st.st_mtime,
        "source_mtime_ns": st.st_mtime_ns,
        "source_size": st.st_size,
        "source_sha256": hanwha_cache.file_sha256(src),
    }
    hanwha_cache.meta_path(cache).write_text(json.dumps(meta), encoding="utf-8")
    return cache, meta


def test_cache_is_fresh_checks_sha256_and_nonempty_part_table(tmp_path: Path) -> None:
    import machine_library.hanwha_sqlite_cache as hanwha_cache

    src = tmp_path / "lib.mdb"
    cache, meta = _write_valid_cache(tmp_path, src)
    assert hanwha_cache.cache_is_fresh(src, cache)

    # Same size, same mtime, different bytes: only sha256 can catch this.
    st = src.stat()
    src.write_bytes(b"source-v2")
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert src.stat().st_size == st.st_size
    assert hanwha_cache.cache_is_fresh(src, cache) is False

    # Restore bytes and meta; then drop the sha requirement.
    src.write_bytes(b"source-v1")
    os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert hanwha_cache.cache_is_fresh(src, cache)
    meta.pop("source_sha256")
    hanwha_cache.meta_path(cache).write_text(json.dumps(meta), encoding="utf-8")
    assert hanwha_cache.cache_is_fresh(src, cache) is False

    # Empty PART_Det is not a fresh cache either.
    hanwha_cache.meta_path(cache).write_text(
        json.dumps({**meta, "source_sha256": hanwha_cache.file_sha256(src)}),
        encoding="utf-8",
    )
    con = sqlite3.connect(str(hanwha_cache.sqlite_path(cache)))
    try:
        con.execute("DELETE FROM PART_Det")
        con.commit()
    finally:
        con.close()
    assert hanwha_cache.cache_is_fresh(src, cache) is False


def test_failed_forced_cache_import_keeps_old_meta_and_sqlite(
    tmp_path: Path, monkeypatch
) -> None:
    import machine_library.hanwha_sqlite_cache as hanwha_cache

    src = tmp_path / "lib.mdb"
    cache, meta = _write_valid_cache(tmp_path, src)
    old_meta = hanwha_cache.meta_path(cache).read_text(encoding="utf-8")
    old_sql = hanwha_cache.sqlite_path(cache).read_bytes()

    def _boom(*_a, **_k):
        raise RuntimeError("table export failed")

    monkeypatch.setattr(hanwha_cache, "_read_mdb_table", _boom)
    with pytest.raises(RuntimeError, match="table export failed"):
        hanwha_cache.import_mdb_to_cache(src, cache, force=True)
    assert hanwha_cache.meta_path(cache).read_text(encoding="utf-8") == old_meta
    assert hanwha_cache.sqlite_path(cache).read_bytes() == old_sql
    assert (
        not hanwha_cache.sqlite_path(cache)
        .with_name(hanwha_cache.sqlite_path(cache).name + ".tmp")
        .exists()
    )
    assert hanwha_cache.cache_is_fresh(src, cache)


def test_import_mdb_to_cache_rejects_empty_part_det_and_leaves_no_meta(
    tmp_path: Path, monkeypatch
) -> None:
    import machine_library.hanwha_mdbtools as mdbtools
    import machine_library.hanwha_sqlite_cache as hanwha_cache
    import machine_library.upd_geometry_load as upd_geom

    src = tmp_path / "lib.mdb"
    src.write_bytes(b"fake-mdb")
    cache = tmp_path / "new_cache"
    monkeypatch.setattr(
        hanwha_cache,
        "_read_mdb_table",
        lambda *_a, **_k: pd.DataFrame(columns=upd_geom.PART_DET_DUMP_COLS),
    )
    with pytest.raises(mdbtools.HanwhaMdbToolsError, match="0 rows"):
        hanwha_cache.import_mdb_to_cache(src, cache, force=True)
    assert not hanwha_cache.meta_path(cache).exists()
    assert not hanwha_cache.sqlite_path(cache).exists()
