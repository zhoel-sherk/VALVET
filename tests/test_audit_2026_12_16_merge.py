"""Regression tests for the 2026-12-16 audit (Merge/CSV/export/PCB/CLI)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pandas as pd
import pytest

import layer_side
import pcb_preview.upd_footprint_builder as upd_fp
import smt_processor as sp
from cli.argparse_app import _open_session, main as cli_main
from cli.pipeline import clean_comments, load_bom, load_pnp, merge_and_check
from cli.session import CliSession, load_session_file, save_session_file
from machine_library.yamaha_tou_geometry import package_size_mm
from mmd_export import merge_dataframe_to_mmd_mercury
from package_vspd.parse import parse_package
from services.file_loading import read_pnp_dataframe

# ----------------------------------------------------------------- Layer defaults


def test_layer_defaults_recognize_cu_and_front_back_without_swapping() -> None:
    assert layer_side.select_merge_layer_defaults(["F.Cu", "B.Cu"]) == (
        "F.Cu",
        "B.Cu",
    )
    assert layer_side.select_merge_layer_defaults(["Front", "Back"]) == (
        "Front",
        "Back",
    )
    assert layer_side.select_merge_layer_defaults(["None", "F.Cu", "B.Cu"]) == (
        "F.Cu",
        "B.Cu",
    )
    # Unknown names keep first-seen order instead of being reversed.
    assert layer_side.select_merge_layer_defaults(["SideA", "SideB"]) == (
        "SideA",
        "SideB",
    )
    assert layer_side.parse_board_side("F.Cu") == "top"
    assert layer_side.parse_board_side("B.Cu") == "bottom"
    assert layer_side.parse_board_side("Front") == "top"
    assert layer_side.parse_board_side("Back") == "bottom"


# ----------------------------------------------------------------- CSV / PnP parsing


def test_quoted_csv_with_double_spaces_is_not_fixed_width(tmp_path: Path) -> None:
    path = tmp_path / "pnp.csv"
    path.write_text(
        'Designator,Comment,X,Y\n"R1","CAP  X7R  10uF",1.0,2.0\n'
        '"R2","RES 10K 1%",3.0,4.0\n',
        encoding="utf-8",
    )
    assert sp._is_fixed_width(str(path), 0) is False
    df = sp.read_file(str(path), separator=",", first_row=0)
    assert list(df.columns) == ["Designator", "Comment", "X", "Y"]
    assert df.loc[0, "Comment"] == "CAP  X7R  10uF"


def test_fixed_width_detection_works_with_three_rows() -> None:
    top = "C6421                5615.87       2344.63      270    C0402               "
    bot = "MK7303               6856.87        201.63        0  m FIDUCIAL_40_PACKAGE "
    lines = [
        top,
        top.replace("C6421", "C6422"),
        bot,
        bot.replace("MK7303", "MK7304"),
    ]
    starts = sp.detect_fixed_width_columns(lines)
    assert starts == (0, 21, 35, 48, 53, 55)


def test_quoted_whitespace_cells_keep_single_and_spaced_tokens() -> None:
    assert sp._read_sp_quoted_row(['"0402"', '"R1"']) == ["0402", "R1"]
    assert sp._read_sp_quoted_row(['"CAP  X7R"', "0402"]) == [
        "CAP  X7R",
        "0402",
    ]
    assert sp._read_sp_quoted_row(['"10', 'K"', "0402"]) == ["10 K", "0402"]


def test_csv_reading_preserves_leading_zeros_and_na_like_text(
    tmp_path: Path,
) -> None:
    path = tmp_path / "bom.csv"
    path.write_text(
        'Ref,Value,Qty\n"R1",00123,10\n"R2",NA,5\n"R3",NULL,3\n\n',
        encoding="utf-8",
    )
    df = sp.read_file(str(path), separator=",", first_row=0)
    assert list(df.columns) == ["Ref", "Value", "Qty"]
    assert list(df["Value"]) == ["00123", "NA", "NULL"]
    assert len(df) == 3


def test_integer_column_labels_resolve_custom_columns() -> None:
    df = pd.DataFrame({0: ["A"], 1: ["R1"]})
    out = sp.custom_values_by_ref(df, 1, [("Code 1", "0"), ("Missing", "9")])
    assert out == {"R1": {"Code 1": "A"}}


def test_scientific_notation_coordinates_parse_in_merge() -> None:
    assert sp.coord_cell_float_for_math("1.5E-2") == pytest.approx(0.015)
    assert sp.coord_cell_float_for_math("2.5e+1") == pytest.approx(25.0)
    bom = pd.DataFrame({"Ref": ["R1"], "Comment": ["10K"]})
    pnp = pd.DataFrame(
        {
            "Designator": ["R1"],
            "Mid X": ["1.5E-2"],
            "Mid Y": ["2.5E-1"],
            "Rotation": ["0"],
            "Layer": ["Top"],
            "Footprint": ["0402"],
            "Comment": ["10K"],
        }
    )
    proc = sp.SMTDataProcessor().set_dataframes(
        bom,
        pnp,
        sp.ColumnConfig(designator="Ref", comment="Comment"),
        sp.ColumnConfig(
            designator="Designator",
            comment="Comment",
            coord_x="Mid X",
            coord_y="Mid Y",
            rotation="Rotation",
            layer="Layer",
            footprint="Footprint",
        ),
    )
    merged = proc.merge_bom_pnp(include_dnp=False)
    assert merged.iloc[0]["X"] == pytest.approx(0.015)
    assert merged.iloc[0]["Y"] == pytest.approx(0.25)


def test_designator_hyphen_ranges_expand_and_cross_check_cleanly() -> None:
    refs, warnings = sp.normalize_designators("C1-C3, R1-3")
    assert refs == ["C1", "C2", "C3", "R1", "R2", "R3"]
    assert len(warnings) == 2

    bom = pd.DataFrame({"Ref": ["C1-C3"], "Comment": ["100nF"]})
    pnp = pd.DataFrame(
        {
            "Designator": ["C1", "C2", "C3"],
            "X": [1.0, 2.0, 3.0],
            "Y": [1.0, 2.0, 3.0],
            "Rotation": [0, 0, 0],
            "Layer": ["Top"] * 3,
            "Footprint": ["0402"] * 3,
            "Comment": ["100nF"] * 3,
        }
    )
    proc = sp.SMTDataProcessor().set_dataframes(
        bom,
        pnp,
        sp.ColumnConfig(designator="Ref", comment="Comment"),
        sp.ColumnConfig(
            designator="Designator",
            comment="Comment",
            coord_x="X",
            coord_y="Y",
            rotation="Rotation",
            layer="Layer",
            footprint="Footprint",
        ),
    )
    assert proc.cross_check().empty


def test_duplicate_pnp_refs_are_a_critical_cross_check_issue() -> None:
    bom = pd.DataFrame({"Ref": ["R1", "R2"], "Comment": ["10K", "1uF"]})
    pnp = pd.DataFrame(
        {
            "Designator": ["R1", "R1"],
            "Mid X": [1.0, 2.0],
            "Mid Y": [1.0, 2.0],
            "Rotation": [0, 0],
            "Layer": ["Top", "Top"],
            "Footprint": ["0402", "0402"],
            "Comment": ["10K", "10K"],
        }
    )
    proc = sp.SMTDataProcessor().set_dataframes(
        bom,
        pnp,
        sp.ColumnConfig(designator="Ref", comment="Comment"),
        sp.ColumnConfig(
            designator="Designator",
            comment="Comment",
            coord_x="Mid X",
            coord_y="Mid Y",
            rotation="Rotation",
            layer="Layer",
            footprint="Footprint",
        ),
    )
    findings = proc.cross_check()
    dup = findings[findings["IssueType"] == "duplicate_ref"]
    assert len(dup) == 1
    assert dup.iloc[0]["Designator"] == "R1"
    assert dup.iloc[0]["Severity"] == "critical"


def test_duplicate_ref_report_label() -> None:
    from report_html import result_dataframe_to_html

    df = pd.DataFrame(
        [
            {
                "Designator": "R1",
                "IssueType": "duplicate_ref",
                "BOM_Value": "10K",
                "PnP_Value": "2 PnP rows",
                "Footprint": "0402",
                "Coord_X": "",
                "Coord_Y": "",
                "Severity": "critical",
            }
        ]
    )
    html = result_dataframe_to_html(df)
    assert "Duplicate designator" in html
    assert "critical" in html.lower()


def test_mmd_refuses_non_finite_coordinates() -> None:
    df = pd.DataFrame(
        {
            "Ref": ["R1", "R2"],
            "X": [1.0, float("nan")],
            "Y": [2.0, 3.0],
            "Rotation": ["0", "0"],
            "Value": ["10K", "1K"],
        }
    )
    with pytest.raises(ValueError, match="R2.*non-finite"):
        merge_dataframe_to_mmd_mercury(df)
    df2 = df.astype({"X": object, "Y": object})
    df2.loc[1, "X"] = 4.0
    df2.loc[1, "Y"] = "not-a-number"
    with pytest.raises(ValueError, match="R2.*non-finite"):
        merge_dataframe_to_mmd_mercury(df2)


# ----------------------------------------------------------------- PCB / package


def test_ll_gap_uses_lgindex_not_gap_sequence_index() -> None:
    gaps = [
        {
            "INDEX": 99,
            "LGINDEX": 0,
            "STARTNO": 2,
            "MISSLEADNUM": 1,
        }
    ]
    assert upd_fp._missing_lead_set(gaps, 0) == {2}
    assert upd_fp._missing_lead_set(gaps, 99) == set()


def test_bga_gap_uses_bgindex_not_gap_sequence_index() -> None:
    groups = [
        {"INDEX": 0, "PARAMINDEX": 1, "NUMBALLSR": 2, "NUMBALLST": 2},
    ]
    params = [
        {
            "INDEX": 1,
            "TYPBALLPITCHR": 500,
            "TYPBALLPITCHT": 500,
            "TYPBALLDIA": 300,
        }
    ]
    gaps = [
        {
            "INDEX": 99,
            "BGINDEX": 0,
            "MISSBLOCKR": 0,
            "MISSBLOCKT": 0,
            "NUMMISSINGR": 1,
            "NUMMISSINGT": 1,
        }
    ]
    warnings: list[str] = []
    circles = upd_fp._bga_circles(groups, params, gaps, warnings)
    assert len(circles) == 3
    assert warnings == []


def test_ll_90_degree_rotation_negates_tangent_coordinate() -> None:
    # ANGLE=0 is pos_x; when the row overflows the tangent body axis the
    # whole footprint is rotated CCW to pos_y: (rad, t) -> (-t, rad).
    groups = [
        {
            "INDEX": 0,
            "ANGLE": 1,
            "RADCENTER": 1000,
            "TANCENTER": 0,
            "LEADNUM": 4,
            "LEADPARAMNO": 1,
        }
    ]
    params = [
        {
            "INDEX": 1,
            "TYPPITCH": 500,
            "TYPWIDTH": 200,
            "TYPLENGTH": 600,
        }
    ]
    warnings: list[str] = []
    pads = upd_fp._ll_pads(
        groups,
        params,
        (),
        warnings,
        body_x_mm=2.0,
        body_y_mm=1.0,
    )
    by_num = {p.number: p for p in pads}
    assert list(by_num) == ["1", "2", "3", "4"]
    assert by_num["1"].cx == pytest.approx(0.75)
    assert by_num["2"].cx == pytest.approx(0.25)
    assert by_num["3"].cx == pytest.approx(-0.25)
    assert by_num["4"].cx == pytest.approx(-0.75)
    assert all(p.cy == pytest.approx(1.0) for p in pads)
    assert any("rotated 90" in w for w in warnings)


def test_vspd_sot23_5_6_and_metric_capc_codes_are_not_collapsed() -> None:
    assert parse_package("SOT-23-5").vspd_id == "SOT-23-5"
    assert parse_package("SOT-23-6").vspd_id == "SOT-23-6"
    assert parse_package("SOT-23-3").vspd_id == "SOT-23"
    assert parse_package("CAPC0402").vspd_id == "CHIP-01005"
    assert parse_package("CAPC0603").vspd_id == "CHIP-0201"
    assert parse_package("CAPC1005").vspd_id == "CHIP-0402"
    assert parse_package("RESC0402").vspd_id == "CHIP-01005"
    assert parse_package("CAPC9999").vspd_id == "OTHER"


def test_yamaha_metric_capc0402_is_01005_not_imperial_0402() -> None:
    assert package_size_mm("CAPC0402X56N_10nF") == pytest.approx((0.4, 0.2))
    assert package_size_mm("CAPC0603X56N_10nF") == pytest.approx((0.6, 0.3))
    assert package_size_mm("CAPC1005X56N_10nF") == pytest.approx((1.0, 0.5))


# ----------------------------------------------------------------- file loading / CLI


def test_spaces_separator_rejected_for_spreadsheet_files(tmp_path: Path) -> None:
    xlsx = tmp_path / "pnp.xlsx"
    xlsx.write_bytes(b"x")
    with pytest.raises(sp.SMTProcessorError, match="spreadsheet"):
        read_pnp_dataframe(str(xlsx), "spaces", 0, -1)


def test_cli_state_sidecars_persist_clean_apply_across_invocations(
    tmp_path: Path,
) -> None:
    bom_path = tmp_path / "bom.csv"
    bom_path.write_text(
        "Ref,Comment,Value\nR1,RES 10K 1% 0402,10k\nC1,CAP 0.1uF 16V 0402,0.1uF\n",
        encoding="utf-8",
    )
    pnp_path = tmp_path / "pnp.csv"
    pnp_path.write_text(
        "Designator,Mid X,Mid Y,Rotation,Layer,Footprint\n"
        "R1,1,2,0,Top,0402\nC1,3,4,90,Top,0402\n",
        encoding="utf-8",
    )
    state_path = tmp_path / "session.json"
    session = CliSession(
        bom_path=str(bom_path),
        pnp_path=str(pnp_path),
        bom_mappings={"REF": "Ref", "Comment": "Comment"},
        pnp_mappings={
            "REF": "Designator",
            "X": "Mid X",
            "Y": "Mid Y",
            "Rotation": "Rotation",
            "Layer": "Layer",
            "Footprint": "Footprint",
        },
    )
    load_bom(session, str(bom_path), separator=",")
    load_pnp(session, str(pnp_path), separator=",")
    clean_comments(session, apply=True)
    merge_and_check(session)
    save_session_file(session, state_path)

    # A fresh invocation loads original files first, then overlays the saved
    # cleaned BOM / merge tables.
    reopened = _open_session(str(state_path))
    assert reopened.bom_df is not None
    assert "comment" in reopened.bom_df.columns
    assert any("0402" in str(v) for v in reopened.bom_df["comment"])
    assert reopened.merge_df is not None and len(reopened.merge_df) == 2
    assert reopened.report_df is not None

    # load_session_file itself remains data-free.
    plain = load_session_file(state_path)
    assert plain.bom_df is None and plain.merge_df is None
    data = json.loads(state_path.read_text(encoding="utf-8"))
    assert data["bom_state"] and Path(data["bom_state"]).is_file()


def test_cli_main_survives_cp1252_console_with_unicode_path(
    tmp_path: Path, monkeypatch
) -> None:
    csv_path = tmp_path / "bom_тест.csv"
    csv_path.write_text("Ref,Comment\nR1,10k\n", encoding="utf-8")
    buf = io.BytesIO()
    stream = io.TextIOWrapper(buf, encoding="cp1252", errors="strict")
    monkeypatch.setattr("sys.stdout", stream)
    rc = cli_main(
        [
            "--session",
            str(tmp_path / "cli-session.json"),
            "load-bom",
            str(csv_path),
            "--sep",
            ",",
        ]
    )
    stream.flush()
    assert rc == 0
    assert "bom_" in buf.getvalue().decode("cp1252", errors="replace")
