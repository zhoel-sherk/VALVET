"""Regression tests for the 2026-12-16 audit UI/app-shell findings."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pandas as pd
import pytest

pytest.importorskip("PySide6")

from PySide6 import QtCore, QtWidgets

from app.constants import PROFILE_LAST_ACTIVE_KEY
from app.window import MainWindow, _coerce_window_geometry
from app.workers import CrossCheckThread
from smt_processor import SMTDataProcessor
from valvetpack import save_valvetpack
from working_copy import find_snapshot


def _settings(tmp_path: Path) -> QtCore.QSettings:
    return QtCore.QSettings(
        str(tmp_path / "valvet.ini"), QtCore.QSettings.Format.IniFormat
    )


# ----------------------------------------------------------------- Clean Apply


def test_clean_apply_blocks_stale_preview_and_protects_lowercase_comment(
    main_window,
) -> None:
    win = main_window
    try:
        win._bom_df = pd.DataFrame({"Ref": ["R1"], "comment": ["RES 0402 10K 1%"]})
        win.bom_model.update_dataframe(win._bom_df)
        win._fill_bom_combos(preserved_roles=["REF", "Comment"])
        win._clean_source_column = "comment"
        win._clean_last_preview = [
            {"Cleaned": "0402_10K_1%", "Type": "RESISTOR", "Source": "regex"}
        ]
        win._clean_source_indices = [0]
        win._clean_preview_stale = True
        win._clean_applied = False
        win._clean_apply()
        assert win._clean_alert_key == "clean.err_convert_first"
        assert "clean_comment" not in win._bom_df.columns
        assert list(win._bom_df["comment"]) == ["RES 0402 10K 1%"]

        win._clean_preview_stale = False
        win._clean_apply()
        assert list(win._bom_df["comment"]) == ["RES 0402 10K 1%"]
        assert list(win._bom_df["clean_comment"]) == ["0402_10K_1%"]
    finally:
        win._clean_preview_stale = False
        win._clean_applied = False
        win._autosave_timer.stop()
        win._bom_dirty = False
        win._pnp_dirty = False
        win._merge_stale = False


# ----------------------------------------------------------------- merge/cross-check


def test_stale_merge_blocks_export(main_window, monkeypatch) -> None:
    win = main_window
    try:
        win._last_merge_df = pd.DataFrame({"Ref": ["R1"], "X": [1.0], "Y": [2.0]})
        win._merge_stale = True
        called: list[int] = []
        monkeypatch.setattr(
            "ui.dialog_paths.save_file_dialog",
            lambda *_a, **_k: called.append(1),
        )
        win._export_merge_layer_mmd("top")
        assert called == []
        assert win._refuse_stale_merge("Export TOP MMD") is True
    finally:
        win._merge_stale = False


def test_stale_cross_check_result_is_discarded(main_window) -> None:
    win = main_window
    win._cc_gen = 5
    win._last_report_html = "sentinel"
    sentinel = pd.DataFrame({"Designator": ["OLD"]})
    win._cc_full_df = sentinel
    thread = CrossCheckThread(SMTDataProcessor(), win)
    thread.cross_gen = 4
    thread.result_ready.connect(win._on_cross_check_finished)
    try:
        thread.result_ready.emit(pd.DataFrame({"Designator": ["NEW"]}), "")
        assert win._last_report_html == "sentinel"
        assert win._cc_full_df is sentinel
    finally:
        thread.result_ready.disconnect(win._on_cross_check_finished)
        thread.deleteLater()


# ----------------------------------------------------------------- .valvetpack


def test_valvetpack_restores_bom_and_pnp_identity(main_window, tmp_path: Path) -> None:
    win = main_window
    bom_path = str(tmp_path / "board_bom.csv")
    primary = str(tmp_path / "pnp_top.csv")
    secondary = str(tmp_path / "pnp_bot.csv")
    pack = tmp_path / "job.valvetpack"
    save_valvetpack(
        pack,
        bom_df=pd.DataFrame({"Ref": ["R1"], "Comment": ["10K"]}),
        pnp_df=pd.DataFrame({"Designator": ["R1"], "X": [1.0], "Y": [2.0]}),
        meta={
            "bom_path": bom_path,
            "pnp_identity": primary + "\n+pnp_merge:\n" + secondary,
            "pnp_secondary": secondary,
            "bom_mappings": ["REF", "Comment"],
            "pnp_mappings": ["REF", "X", "Y"],
        },
    )
    try:
        win._debug_load_boomerpack(str(pack))
        assert win._bom_source_path == bom_path
        assert win._pnp_source_path == primary
        assert win._pnp_secondary_path == secondary
        assert Path(bom_path).name in win.bom_path_label.text()
    finally:
        win._bom_source_path = ""
        win._pnp_source_path = ""
        win._pnp_secondary_path = ""
        win._bom_df = None
        win._pnp_df = None
        win.merge_model.update_dataframe(pd.DataFrame())
        win._last_merge_df = None


# ----------------------------------------------------------------- profiles / package tab


def test_profile_switch_saves_outgoing_and_applies_mappings(main_window) -> None:
    win = main_window
    settings = win._settings
    old_profile = win._current_profile_id()
    old_sep = win.bom_separator.currentText()
    target = "_audit_target_profile"
    bad = "_audit_bad_profile"
    for name in (target, bad):
        settings.remove(f"profiles/{name}")
    try:
        payload = {
            "v": 1,
            "ui": {"language": "en"},
            "bom": {"separator": ",", "mappings": ["Comment", "REF"]},
            "pnp": {"mappings": []},
            "merge": {},
            "report": {},
        }
        settings.setValue(f"profiles/{target}/state_json", json.dumps(payload))
        if win.profile_combo.findText(target) < 0:
            win.profile_combo.addItem(target)
        win._bom_df = pd.DataFrame({"Ref": ["R1"], "Comment": ["10K"]})
        win.bom_model.update_dataframe(win._bom_df)
        win._fill_bom_combos(preserved_roles=["REF", "Comment"])
        win.bom_separator.setCurrentText(";")
        win.profile_combo.blockSignals(True)
        win.profile_combo.setCurrentText(old_profile)
        win.profile_combo.blockSignals(False)
        settings.setValue(PROFILE_LAST_ACTIVE_KEY, old_profile)

        win.profile_combo.setCurrentText(target)
        stored = json.loads(
            str(settings.value(f"profiles/{old_profile}/state_json", "") or "{}")
        )
        assert stored["bom"]["separator"] == ";"
        assert win.bom_separator.currentText() == ","
        assert [win._mapping_combo_role(c) for c in win.bom_col_combos] == [
            "Comment",
            "REF",
        ]
        assert win._current_profile_id() == target
        assert win._package_tab._store_profile_id == target

        # Malformed stored state must not crash or leave restoring mode stuck.
        settings.setValue(f"profiles/{bad}/state_json", "not-json")
        if win.profile_combo.findText(bad) < 0:
            win.profile_combo.addItem(bad)
        win.profile_combo.setCurrentText(bad)
        assert win._current_profile_id() == bad
        assert win._restoring_settings is False
        settings.setValue(f"profiles/{bad}/state_json", "[]")
        win.profile_combo.setCurrentText(old_profile)
        win.profile_combo.setCurrentText(bad)
        assert win._restoring_settings is False
    finally:
        for name in (target, bad):
            settings.remove(f"profiles/{name}")
            idx = win.profile_combo.findText(name)
            if idx >= 0:
                win.profile_combo.removeItem(idx)
        win.profile_combo.blockSignals(True)
        win.profile_combo.setCurrentText(old_profile)
        win.profile_combo.blockSignals(False)
        settings.setValue(PROFILE_LAST_ACTIVE_KEY, old_profile)
        win.bom_separator.setCurrentText(old_sep)


def test_package_tab_follows_active_profile_store(tmp_path: Path, monkeypatch) -> None:
    import ui.package_tab as package_tab_mod

    monkeypatch.setattr(
        package_tab_mod, "package_vspd_dir", lambda pid: tmp_path / str(pid)
    )
    settings = _settings(tmp_path)
    settings.setValue(PROFILE_LAST_ACTIVE_KEY, "default")
    tab = package_tab_mod.PackageTab(settings=settings)
    try:
        assert tab._store._path == tmp_path / "default" / "vspd.sqlite"
        tab.set_profile_id("alt")
        assert tab._store_profile_id == "alt"
        assert tab._store._path == tmp_path / "alt" / "vspd.sqlite"
        assert (tmp_path / "alt" / "vspd.sqlite").is_file()
    finally:
        tab.close()


# ----------------------------------------------------------------- PnP dual identity / machine-lib race


def test_dual_pnp_load_uses_composite_snapshot_identity(
    main_window, tmp_path: Path, monkeypatch
) -> None:
    win = main_window
    primary = tmp_path / "pnp_top.csv"
    secondary = tmp_path / "pnp_bot.csv"
    primary.write_text("Designator,X,Y\nR1,1,2\n", encoding="utf-8")
    secondary.write_text("Designator,X,Y\nR2,3,4\n", encoding="utf-8")
    seen: list[tuple[str, str]] = []
    try:
        win._pnp_secondary_path = str(secondary)
        monkeypatch.setattr(
            win,
            "_recover_snapshot_choice",
            lambda path, kind: seen.append((path, kind)) or "cancel",
        )
        win._load_pnp(str(primary))
        assert seen == [(str(primary) + "\n+pnp_merge:\n" + str(secondary), "pnp")]
    finally:
        win._pnp_secondary_path = ""


class _FakeMdbLoad(QtCore.QObject):
    result_ready = QtCore.Signal(object, str)
    progress = QtCore.Signal(int, str)


def test_machine_lib_clear_and_stale_load_results_are_ignored(main_window) -> None:
    tab = main_window._machine_library_tab
    old_path = tab._mdb_path
    old_gen = tab._mdb_load_gen
    old_df = tab._hanwha_df
    try:
        tab._mdb_path = "B.mdb"
        tab._mdb_load_gen = 7
        sender = _FakeMdbLoad()
        sender.load_gen = 6
        sender.mdb_path = "B.mdb"
        sender.result_ready.connect(tab._on_mdb_load_finished)
        before = tab._tables_label.text()
        sender.result_ready.emit(pd.DataFrame({"PARTNAME": ["STALE"]}), "")
        assert tab._tables_label.text() == before
        assert "STALE" not in set(tab._hanwha_df.get("PARTNAME", []))
        sender.result_ready.disconnect(tab._on_mdb_load_finished)

        sender2 = _FakeMdbLoad()
        sender2.load_gen = 7
        sender2.mdb_path = "A.mdb"
        sender2.result_ready.connect(tab._on_mdb_load_finished)
        before2 = tab._tables_label.text()
        sender2.result_ready.emit(pd.DataFrame({"PARTNAME": ["WRONG_PATH"]}), "")
        assert tab._tables_label.text() == before2
        sender2.result_ready.disconnect(tab._on_mdb_load_finished)

        sender3 = _FakeMdbLoad()
        sender3.load_gen = 6
        sender3.progress.connect(tab._on_mdb_load_progress)
        before3 = tab._tables_label.text()
        sender3.progress.emit(50, "stale progress")
        assert tab._tables_label.text() == before3
        sender3.progress.disconnect(tab._on_mdb_load_progress)

        tab._pending_mdb_load = ("B.mdb", True)
        tab.clear_mdb()
        assert tab._mdb_load_gen == 8
        assert tab._pending_mdb_load is None
        assert tab._mdb_path == ""
    finally:
        tab._mdb_path = old_path
        tab._mdb_load_gen = old_gen
        tab._hanwha_df = old_df
        tab._pending_mdb_load = None


# ----------------------------------------------------------------- window lifecycle / merge-time export units


def test_mmd_export_uses_merge_time_units(
    main_window, tmp_path: Path, monkeypatch
) -> None:
    win = main_window
    out = tmp_path / "side.mmd"
    win._last_merge_df = pd.DataFrame(
        {
            "Ref": ["R1"],
            "X": [1.0],
            "Y": [2.0],
            "Rotation": ["0"],
            "Value": ["10K"],
            "Layer": ["Top"],
        }
    )
    win._merge_stale = False
    win._merge_xy_are_mm = True
    monkeypatch.setattr(
        "ui.dialog_paths.save_file_dialog",
        lambda *_a, **_k: (str(out), "MMD (*.mmd)"),
    )
    try:
        # Current UI state says mils; MMD must use merge-time mm coordinates.
        monkeypatch.setattr(win, "_pnp_xy_stored_in_mm", lambda: False)
        win.merge_top_layer_combo.clear()
        win.merge_top_layer_combo.addItem("Top", "Top")
        win._export_merge_layer_mmd("top")
        assert out.is_file()
        line = next(
            ln
            for ln in out.read_text(encoding="utf-8").splitlines()
            if ln.startswith("#")
        )
        coords = line.split("=", 1)[1].split("\t")
        assert float(coords[0]) == 25.4  # 1 mm * 25.4
        assert float(coords[1]) == 50.8
    finally:
        win._merge_stale = False
        win._last_merge_df = None


def test_corrupt_geometry_setting_is_ignored(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    settings.setValue("ui/main_window_geometry", "not-a-qt-bytearray")
    settings.setValue("ui/console_window_geometry", "also corrupt")
    win = MainWindow(settings=settings)
    try:
        assert (
            _coerce_window_geometry(settings.value("ui/main_window_geometry")) is None
        )
        assert _coerce_window_geometry(None) is None
        win.show()
        QtWidgets.QApplication.processEvents()
        assert win.isVisible()
    finally:
        win.close()


def test_close_flushes_autosave_and_waits_for_threads(
    tmp_path: Path, monkeypatch
) -> None:
    settings = _settings(tmp_path)
    win = MainWindow(settings=settings)
    autosave_dir = tmp_path / "autosave"
    win._autosave_dir = str(autosave_dir)
    src = tmp_path / "bom.csv"
    src.write_text("Ref,Comment\nR1,10K\n", encoding="utf-8")
    win._bom_source_path = str(src)
    win._bom_df = pd.DataFrame({"Ref": ["R1"], "Comment": ["10K"]})
    win.bom_model.update_dataframe(win._bom_df)
    win._bom_dirty = True
    win._autosave_timer.start(1500)

    class Sleeper(QtCore.QThread):
        def run(self) -> None:
            time.sleep(0.15)

    worker = Sleeper(win)
    worker.start()
    t0 = time.monotonic()
    try:
        win.close()
        snap = find_snapshot(str(src), "bom", str(autosave_dir))
        assert snap is not None
        assert list(snap.dataframe["Comment"]) == ["10K"]
        assert worker.isFinished()
        assert time.monotonic() - t0 >= 0.1
    finally:
        if not worker.isFinished():
            worker.wait(2000)
        if win.isVisible():
            win.hide()
