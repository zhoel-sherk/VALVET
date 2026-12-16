"""Regression tests for the 2026-12-16 audit Scan / T-OLP fixes."""

from __future__ import annotations

import shutil
from pathlib import Path

import pandas as pd
import pytest

from parsers.tolp_export import (
    SIDE_FRONT,
    SIDE_REAR,
    TolpExport,
    TolpExportError,
    TolpFeeder,
    _compare_feeder_sets,
    _iter_mfb,
    _parse_mfb_file,
    load_tolp_export,
)
from services.scan_match import (
    STATE_AMBIGUOUS,
    STATE_OK,
    STATE_PART_MISSING,
    STATE_UNKNOWN_CODE,
    build_code_index,
    normalize_code,
    resolve_scan,
    search_scan,
)

_ROOT = Path(__file__).resolve().parents[1]
_TOLP = _ROOT / "examples" / "tolp_mfb"
_MB_TOP = _TOLP / "Techbook_C" / "mb_top.mfb"


def test_mfb_explicit_slots_for_all_committed_layout_variants() -> None:
    # M5/F: 12mm SM then 8mm SME / SMEAL records. SMEAL must use its own
    # record field (raw 37), not the 8mm-at-273 fallback (raw 0 -> slot 1).
    kas = load_tolp_export(_TOLP / "KASKI" / "batl2t.mfb")
    m5f = [
        (f.slot, f.part)
        for f in kas.feeders
        if f.machine == "M5" and f.side == SIDE_FRONT
    ]
    assert m5f == [
        (34, "TP4056"),
        (36, "0603_1.2K"),
        (37, "0603_4.7K"),
        (38, "0603_100"),
        (40, "0603_0.1uF_16V_X7R_10%"),
        (41, "0603_75K"),
        (42, "MF-MSMF150"),
        (44, "INA219AIDR"),
        (46, "LM75BD"),
    ]

    # SILVER M3/R: tray/STF headers at 1,2,3; 88mm feeders at 47 and 54
    # (distance 7 = 88mm width, never matched as an "8mm" record).
    silver = load_tolp_export(_TOLP / "SILVER" / "top.mfb")
    m3r = [
        (f.slot, f.part)
        for f in silver.feeders
        if f.machine == "M3" and f.side == SIDE_REAR
    ]
    assert m3r == [
        (1, "i5-1240P"),
        (2, "IT5570E-128/CX"),
        (3, "JHL8040R"),
        (45, "STPI0624-R10M-T4"),
        (47, "D4AR0-26001-1P40"),
        (54, "D4AS0-26001-1P40"),
    ]

    # Tray records keep their explicit non-contiguous positions, and the
    # Shpilka part name with commas is not dropped (no later slot shift).
    t610 = load_tolp_export(_TOLP / "Feederbases" / "test 610 fb.mfb")
    m3r = [
        (f.slot, f.part)
        for f in t610.feeders
        if f.machine == "M3" and f.side == SIDE_REAR
    ]
    assert [slot for slot, _part in m3r[:7]] == [1, 2, 3, 4, 5, 7, 9]
    assert m3r[7] == (44, "SS_0902")
    m3f = [
        (f.slot, f.part)
        for f in t610.feeders
        if f.machine == "M3" and f.side == SIDE_FRONT
    ]
    assert (13, "Shpilka_M2_4,5x2,9x2,7") in m3f


def test_mfb_explicit_slot_jumps_are_not_replaced_by_cumulative_width() -> None:
    export = load_tolp_export(_TOLP / "MERCURY" / "TB_V2.mfb")
    rows = [
        (f.slot, f.part)
        for f in export.feeders
        if f.machine == "M2" and f.side == SIDE_REAR
    ]
    slots = [s for s, _p in rows]
    # The real file jumps from slot 31 to 45; cumulative widths produced 32.
    assert 31 in slots and 45 in slots and 32 not in slots
    assert dict(rows)[45] == "0402_0.047uF_25V_X7R_10%"

    b760 = load_tolp_export(_TOLP / "2_B760_DDR5" / "B760_D5_V1.mfb")
    m2r = [f.slot for f in b760.feeders if f.machine == "M2" and f.side == SIDE_REAR]
    assert 31 in m2r and 45 in m2r and 32 not in m2r


def test_mfb_swap_flag_does_not_invert_mfb_sides() -> None:
    normal = load_tolp_export(_MB_TOP)
    swapped = load_tolp_export(_MB_TOP, front_is_one=False)
    assert [(f.machine, f.side, f.slot, f.part) for f in normal.feeders] == [
        (f.machine, f.side, f.slot, f.part) for f in swapped.feeders
    ]


def test_machine_names_are_normalized_for_cross_check() -> None:
    m4 = [TolpFeeder("M4", "", SIDE_FRONT, 1, "0603_10K")]
    machine4 = [TolpFeeder("Machine4", "", SIDE_FRONT, 1, "0603_10K")]
    assert _compare_feeder_sets(machine4, m4) == []
    assert _compare_feeder_sets(
        machine4, [TolpFeeder("M4", "", SIDE_FRONT, 2, "0603_10K")]
    )
    # Full-set cross-check reports parts present in only one source too.
    warnings = _compare_feeder_sets(
        m4, [TolpFeeder("M2", "", SIDE_REAR, 9, "OTHER_PART")]
    )
    assert warnings and "list different parts" in warnings[0]
    assert "only in .mfb" in warnings[0] and "only in .PCB" in warnings[0]


def test_mfb_iter_does_not_recurse_into_nested_jobs(tmp_path: Path) -> None:
    (tmp_path / "job.mfb").write_bytes(b"x")
    nested = tmp_path / "other_job"
    nested.mkdir()
    (nested / "board.mfb").write_bytes(b"y")
    assert _iter_mfb(tmp_path) == [tmp_path / "job.mfb"]


def test_mfb_reports_empty_and_duplicate_sections(tmp_path: Path) -> None:
    folder = tmp_path / "mfb"
    folder.mkdir()
    # Two copies of a real file create duplicate non-empty sections.
    data = (_TOLP / "KASKI" / "batl2t.mfb").read_bytes()
    doubled = tmp_path / "doubled.mfb"
    doubled.write_bytes(data + data)
    _feeders, _machines, warnings = _parse_mfb_file(doubled, front_is_one=True)
    assert any("duplicate non-empty" in w for w in warnings)
    assert any("no recognised feeder part names" in w for w in warnings)

    empty = tmp_path / "empty.mfb"
    empty.write_bytes(b"not a feeder base")
    _feeders, _machines, warnings = _parse_mfb_file(empty, front_is_one=True)
    assert _feeders == []
    assert any("no machine feeder sections" in w for w in warnings)


def test_csv_feeder_base_parses_and_validates_rows(tmp_path: Path) -> None:
    path = tmp_path / "feeder_base.csv"
    path.write_text(
        "machine,model,side,slot,part,width,feeder_type\n"
        "M1,DECANS2,Front,1,00123,8,TapeFeeder\n"
        "M1,DECANS2,Rear,18,0201_10K_1%,8,TapeFeeder\n"
        "M2,DECANL2,Front,7,STPI0412-1R0M-T2,12,TapeFeeder\n",
        encoding="utf-8",
    )
    export = load_tolp_export(path)
    assert export.source == "csv"
    assert export.machines == {"M1": "DECANS2", "M2": "DECANL2"}
    assert [(f.machine, f.model, f.side, f.slot, f.part) for f in export.feeders] == [
        ("M1", "DECANS2", SIDE_FRONT, 1, "00123"),
        ("M1", "DECANS2", SIDE_REAR, 18, "0201_10K_1%"),
        ("M2", "DECANL2", SIDE_FRONT, 7, "STPI0412-1R0M-T2"),
    ]

    bad = tmp_path / "bad.csv"
    bad.write_text(
        "machine,side,slot,part\nM1,Front,oops,A\nM1,Sideways,2,B\nM1,Front,3,C\n",
        encoding="utf-8",
    )
    with pytest.raises(TolpExportError) as exc:
        load_tolp_export(bad)
    msg = str(exc.value)
    assert "row 1" in msg and "slot" in msg
    assert "row 2" in msg and "side" in msg


def test_folder_with_only_feeder_csv_uses_csv_and_reconciles_mfb(
    tmp_path: Path,
) -> None:
    csv_path = tmp_path / "feeders.csv"
    csv_path.write_text(
        "machine,side,slot,part\nM1,Front,1,0201_10K_1%\nM1,Rear,18,0201_10K_1%\n",
        encoding="utf-8",
    )
    export = load_tolp_export(tmp_path)
    assert export.source == "csv"
    assert len(export.feeders) == 2

    # Same folder with a real .mfb: the CSV is still the selected explicit
    # source, and its disagreement with the .mfb is reported.
    shutil.copy2(_TOLP / "Feederbases" / "2mbot.mfb", tmp_path / "job.mfb")
    export2 = load_tolp_export(csv_path)
    assert export2.source == "csv"
    assert any("CSV and .mfb" in w for w in export2.warnings)


def test_scan_code_normalization_preserves_leading_zeros_and_prefix() -> None:
    assert normalize_code("  in:00004594 \r\n") == "IN-00004594"
    assert normalize_code("In-:00004594") == "IN-00004594"
    assert normalize_code("in-00004594") == "IN-00004594"
    assert normalize_code("  AbC-001  ") == "ABC-001"
    assert normalize_code("000123") == "000123"
    for empty in ("", "   ", None, float("nan"), pd.NA, 0, "0", "nan"):
        assert normalize_code(empty) == ""


def test_scan_ambiguity_for_multiple_parts_or_feeders() -> None:
    rows = [
        {"Custom 1": "IN-1", "Value": "PART_A", "Ref": "R1"},
        {"Custom 1": "IN-1", "Value": "PART_B", "Ref": "R2"},
    ]
    index = build_code_index(rows, "Custom 1", ["Value"])
    export = TolpExport(
        folder=Path("."),
        feeders=(TolpFeeder("M1", "", SIDE_FRONT, 1, "PART_A"),),
    )
    result = resolve_scan("IN-1", index, export)
    assert result.state == STATE_AMBIGUOUS
    assert {e.part for e in result.entries} == {"PART_A", "PART_B"}

    one = build_code_index(
        [{"Custom 1": "IN-2", "Value": "PART_A", "Ref": "R1"}],
        "Custom 1",
        ["Value"],
    )
    two_feeders = TolpExport(
        folder=Path("."),
        feeders=(
            TolpFeeder("M1", "", SIDE_FRONT, 1, "PART_A"),
            TolpFeeder("M2", "", SIDE_REAR, 4, "PART_A"),
        ),
    )
    result = resolve_scan("IN-2", one, two_feeders)
    assert result.state == STATE_AMBIGUOUS
    assert len(result.feeders) == 2

    missing = resolve_scan("IN-2", one, None)
    assert missing.state == STATE_PART_MISSING
    assert resolve_scan("IN-404", one, two_feeders).state == STATE_UNKNOWN_CODE


def test_scan_single_match_is_ok_after_ambiguity_rule() -> None:
    rows = [{"Custom 1": "IN-3", "Value": "PART_A", "Ref": "R1"}]
    index = build_code_index(rows, "Custom 1", ["Value"])
    export = TolpExport(
        folder=Path("."),
        feeders=(TolpFeeder("M1", "", SIDE_REAR, 9, "PART_A"),),
    )
    result = resolve_scan("IN-3", index, export)
    assert result.state == STATE_OK
    assert [(f.machine, f.side, f.slot) for f in result.feeders] == [
        ("M1", SIDE_REAR, 9)
    ]


def test_manual_search_by_part_or_ref() -> None:
    rows = [
        {"Custom 1": "IN-3", "Value": "0201_10K_1%", "Ref": "R1,R2"},
        {"Custom 1": "IN-4", "Value": "DSS36", "Ref": "D7"},
    ]
    index = build_code_index(rows, "Custom 1", ["Value"])
    export = TolpExport(
        folder=Path("."),
        feeders=(
            TolpFeeder("M1", "DECANS2", SIDE_REAR, 18, "0201_10K_1%"),
            TolpFeeder("M2", "DECANF2", SIDE_FRONT, 3, "DSS36"),
        ),
        machines={"M1": "DECANS2", "M2": "DECANF2"},
    )
    by_part = search_scan("10k", index, export)
    assert by_part.state == STATE_OK
    assert [(f.machine, f.side, f.slot) for f in by_part.feeders] == [
        ("M1", SIDE_REAR, 18)
    ]
    assert by_part.entries[0].refs == ("R1,R2",)
    by_ref = search_scan("r2", index, export)
    assert by_ref.state == STATE_OK
    assert by_ref.entries[0].part == "0201_10K_1%"
    assert search_scan("no-such-part", index, export).state == STATE_UNKNOWN_CODE
    assert search_scan("10k", index, None).state == STATE_PART_MISSING
