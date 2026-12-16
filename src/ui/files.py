"""File browse/load and PnP layer merge (MainWindow mixin)."""

from __future__ import annotations

import os

import pandas as pd
from PySide6 import QtCore, QtWidgets

import logger
from services.file_loading import read_pnp_dataframe as _service_read_pnp
from smt_processor import SMTProcessorError, read_file
from ui.project_tab import configure_path_label
from working_copy import save_snapshot


class FilesMixin:
    def _browse_bom(self):
        start = str(self._settings.value("ui/dialog_last_dir_bom", "") or "")
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Select BOM file",
            start,
            "Supported (*.xls *.xlsx *.csv *.ods *.txt *.tab);;All (*.*)",
        )
        if path:
            self._settings.setValue("ui/dialog_last_dir_bom", os.path.dirname(path))
            self._load_bom(path)

    def _browse_pnp(self):
        start = str(self._settings.value("ui/dialog_last_dir_pnp", "") or "")
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Select PnP file",
            start,
            "Supported (*.xls *.xlsx *.csv *.ods *.txt *.tab);;All (*.*)",
        )
        if path:
            self._settings.setValue("ui/dialog_last_dir_pnp", os.path.dirname(path))
            self._load_pnp(path)

    def _browse_pnp_secondary(self) -> None:
        start = str(self._settings.value("ui/dialog_last_dir_pnp", "") or "")
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            self.ui_tr("project.pnp_select_optional"),
            start,
            "Supported (*.xls *.xlsx *.csv *.ods *.txt *.tab);;All (*.*)",
        )
        if not path:
            return
        self._settings.setValue("ui/dialog_last_dir_pnp", os.path.dirname(path))
        self._pnp_secondary_path = path
        configure_path_label(
            self.pnp_path2_label,
            path,
            empty_text=self.ui_tr("project.no_file"),
        )
        primary = (self._pnp_source_path or "").strip()
        if not primary or not os.path.isfile(primary):
            self._log(self.ui_tr("msg.pnp_secondary_need_primary"), "warning")
            return
        self._load_pnp(primary)

    def _clear_pnp_secondary_only(self) -> None:
        primary = (self._pnp_source_path or "").strip()
        if primary and os.path.isfile(primary) and self._pnp_dirty:
            if not self._confirm_reload_original("pnp"):
                return
        self._pnp_secondary_path = ""
        configure_path_label(
            self.pnp_path2_label, "", empty_text=self.ui_tr("project.no_file")
        )
        if primary and os.path.isfile(primary):
            self._load_pnp(primary, force_original=True)

    def _show_pnp2_help(self) -> None:
        QtWidgets.QMessageBox.information(
            self,
            self.ui_tr("project.pnp2_help_title"),
            self.ui_tr("project.pnp2_help_body"),
        )

    def _machine_lib_tab(self):
        return getattr(self, "_machine_library_tab", None)

    def _browse_hanwha_mdb(self) -> None:
        tab = self._machine_lib_tab()
        if tab is not None:
            tab.browse_mdb()

    def _drop_hanwha_mdb(self, path: str) -> None:
        tab = self._machine_lib_tab()
        if tab is not None:
            tab.open_mdb(path)

    def _clear_hanwha_mdb(self) -> None:
        tab = self._machine_lib_tab()
        if tab is not None:
            tab.clear_mdb()

    def _show_access_odbc_help(self) -> None:
        tab = self._machine_lib_tab()
        if tab is not None:
            tab._show_access_odbc_driver_help()

    def _browse_yamaha_tou(self) -> None:
        tab = self._machine_lib_tab()
        if tab is not None:
            tab.browse_yamaha_tou()

    def _browse_yamaha_tou_folder(self) -> None:
        tab = self._machine_lib_tab()
        if tab is not None:
            tab.browse_yamaha_tou_folder()

    def _drop_yamaha_tou(self, path: str) -> None:
        tab = self._machine_lib_tab()
        if tab is None:
            return
        if os.path.isdir(path):
            tab.open_yamaha_tou_folder(path)
        else:
            tab.open_yamaha_tou(path)

    def _clear_yamaha_tou(self) -> None:
        tab = self._machine_lib_tab()
        if tab is not None:
            tab.clear_yamaha_tou()

    def _browse_yamaha_lib(self) -> None:
        tab = self._machine_lib_tab()
        if tab is not None:
            tab.browse_yamaha_lib()

    def _drop_yamaha_lib(self, path: str) -> None:
        tab = self._machine_lib_tab()
        if tab is not None:
            tab.open_yamaha_lib(path)

    def _clear_yamaha_lib(self) -> None:
        tab = self._machine_lib_tab()
        if tab is not None:
            tab.clear_yamaha_lib()

    def _sync_machine_lib_project_labels(self) -> None:
        tab = self._machine_lib_tab()
        empty = self.ui_tr("project.no_file")
        if tab is None:
            return
        if hasattr(self, "hanwha_mdb_path_label"):
            configure_path_label(
                self.hanwha_mdb_path_label, tab.loaded_mdb_path(), empty_text=empty
            )
        if hasattr(self, "yamaha_tou_path_label"):
            configure_path_label(
                self.yamaha_tou_path_label,
                tab.loaded_yamaha_tou_path(),
                empty_text=empty,
            )
        if hasattr(self, "yamaha_lib_path_label"):
            configure_path_label(
                self.yamaha_lib_path_label,
                tab.loaded_yamaha_lib_path(),
                empty_text=empty,
            )

    def _on_pnp_layer_override_toggled(self, on: bool) -> None:
        self.edit_pnp_layer_tokens.setEnabled(bool(on))

    def _schedule_pnp_layer_prefs_reload(self) -> None:
        if self._loading_working_copy or self._restoring_settings:
            return
        if not getattr(self, "_pnp_layer_reload_timer", None):
            return
        self._pnp_layer_reload_timer.start(450)

    def _on_pnp_layer_reload_timer(self) -> None:
        primary = (self._pnp_source_path or "").strip()
        if not primary or not os.path.isfile(primary):
            return
        if self._pnp_dirty and not self._confirm_reload_original("pnp"):
            return
        self._load_pnp(primary, force_original=True)

    def _pnp_snapshot_identity_path(self) -> str:
        """Stable path string for autosave / per-file UI settings when merging two PnP files."""
        p1 = (self._pnp_source_path or "").strip()
        p2 = (self._pnp_secondary_path or "").strip()
        if p2 and os.path.isfile(p2):
            return p1 + "\n+pnp_merge:\n" + p2
        return p1

    def _pnp_report_paths_display(self) -> str:
        p1 = (self._pnp_source_path or "").strip()
        p2 = (self._pnp_secondary_path or "").strip()
        if p2 and os.path.isfile(p2):
            return p1 + " + " + p2
        return p1

    def _read_pnp_dataframe_from_disk(
        self,
        path: str,
        sep: str,
        sheet_name: str | None = None,
    ) -> pd.DataFrame:
        return _service_read_pnp(path, sep, 0, -1, sheet_name=sheet_name)

    def _pnp_mapped_layer_column_index(self) -> int | None:
        if self._pnp_df is None or not getattr(self, "pnp_col_combos", None):
            return None
        cols = list(self._pnp_df.columns)
        for i, combo in enumerate(self.pnp_col_combos):
            if i < len(cols) and self._mapping_combo_role(combo) == "Layer":
                return i
        return None

    def _inject_pnp_layer_values(self) -> None:
        """Fill Layer column for merged rows (expects combos already built).

        The patch goes through the model and ``_mark_working_dirty``: writing
        straight into the DataFrame left the view, the dirty flag and autosave
        unaware of the edit, so the layer tokens were gone on the next reload.
        """
        if self._pnp_df is None or len(self._pnp_df) == 0:
            return
        if not self.chk_pnp_layer_override.isChecked():
            return
        n = len(self._pnp_df)
        n1 = max(0, min(int(self._pnp_primary_row_count), n))
        n2 = n - n1
        toks = self.edit_pnp_layer_tokens.text().split()
        if n2 <= 0:
            if len(toks) >= 1:
                fill = toks[0]
            else:
                fill = "T"
            v1, v2 = fill, None
        else:
            if len(toks) >= 2:
                v1, v2 = toks[0], toks[1]
            elif len(toks) == 1:
                v1, v2 = toks[0], "B"
            else:
                v1, v2 = "T", "B"
        j = self._pnp_mapped_layer_column_index()
        if j is None:
            return
        df = self._pnp_df.copy()
        if n1 > 0:
            df.iloc[:n1, j] = v1
        if n2 > 0 and v2 is not None:
            df.iloc[n1:, j] = v2
        self._pnp_df = df
        self.pnp_model.update_dataframe(df)
        self._mark_working_dirty("pnp")

    def _load_bom(self, path: str, *, force_original: bool = False):
        path = (path or "").strip()
        if not path:
            self._log("Empty BOM path", "error")
            return
        try:
            recovered = (
                None if force_original else self._recover_snapshot_choice(path, "bom")
            )
            if isinstance(recovered, str) and recovered == "cancel":
                return
            if not isinstance(recovered, pd.DataFrame):
                self._restore_bom_tab_load_params(path)
            sep = self.bom_separator.currentText()

            if isinstance(recovered, pd.DataFrame):
                self._bom_df = recovered
                self._bom_dirty = True
                recovered_note = "recovered working copy"
            else:
                self._populate_sheet_combo("bom", path)
                self._bom_df = read_file(
                    path,
                    first_row=0,
                    last_row=-1,
                    separator=sep,
                    sheet_name=self._selected_sheet("bom"),
                    column_headers_from_file=False,
                )
                self._bom_dirty = False
                recovered_note = "original file"
            self._set_sheet_hint("bom", self._selected_sheet("bom"), len(self._bom_df))
            self._bom_source_path = path
            configure_path_label(
                self.bom_path_label,
                path,
                empty_text=self.ui_tr("project.no_file"),
            )
            self._loading_working_copy = True
            self.bom_model.update_dataframe(self._bom_df)
            self._loading_working_copy = False
            self._fill_bom_combos()
            self._restore_bom_mappings_after_fill(path)
            # Model is populated now, so the restored Highlight tokens can match.
            self._apply_bom_highlight(log=False)
            QtCore.QTimer.singleShot(0, self._autoresize_bom_columns)

            if path not in self._recent_bom:
                self._recent_bom.insert(0, path)
                if len(self._recent_bom) > 10:
                    self._recent_bom.pop()

            sheet = self._selected_sheet("bom")
            # basename only: session logs ship inside the release zip, so an
            # absolute path would leak the user's folder layout.
            self._log(
                f"Loaded BOM ({recovered_note}): {len(self._bom_df)} rows, "
                f"{len(self._bom_df.columns)} cols from {os.path.basename(path)}"
                + (f" [sheet: {sheet}]" if sheet else " [sheet: auto]"),
                "info",
            )
            self._log(f"Columns: {list(self._bom_df.columns)}", "debug")
            if force_original:
                save_snapshot(
                    self._bom_df,
                    self._bom_source_path,
                    "bom",
                    self._autosave_dir,
                    dirty=False,
                )
            QtCore.QTimer.singleShot(0, self._save_bom_tab_settings_to_disk)
            self._merge_stale = True
            if hasattr(self, "_invalidate_cross_check"):
                self._invalidate_cross_check()
            self._hide_merge_cross_check_ok_banner()
            self._register_session_link()
            if hasattr(self, "_mark_clean_preview_stale"):
                self._mark_clean_preview_stale()
            scan = getattr(self, "_scan_tab", None)
            if scan is not None and hasattr(scan, "on_sources_changed"):
                scan.on_sources_changed()
        except SMTProcessorError as e:
            self._log(f"Error loading BOM: {e}", "error")
            QtWidgets.QMessageBox.critical(self, "Error", str(e))

        finally:
            self._loading_working_copy = False

    def _load_pnp(self, path: str, *, force_original: bool = False):
        path = (path or "").strip()
        if not path:
            self._log("Empty PnP path", "error")
            return
        self._pnp_layer_reload_timer.stop()
        try:
            p_secondary = (self._pnp_secondary_path or "").strip()
            dual = bool(p_secondary and os.path.isfile(p_secondary))
            primary = (path or "").strip()
            # The composite identity is what autosave uses for a merged two-file
            # PnP; dual reloads must restore it too instead of silently skipping.
            pnp_identity = (
                primary + "\n+pnp_merge:\n" + p_secondary if dual else primary
            )
            if force_original:
                recovered = None
            else:
                recovered = self._recover_snapshot_choice(pnp_identity, "pnp")
            if isinstance(recovered, str) and recovered == "cancel":
                return
            pnp_settings_key = pnp_identity
            if not isinstance(recovered, pd.DataFrame):
                self._restore_pnp_tab_load_params(pnp_settings_key)
            sep = self.pnp_separator.currentText()

            if isinstance(recovered, pd.DataFrame):
                self._pnp_df = recovered
                self._pnp_dirty = True
                recovered_note = "recovered working copy"
                self._pnp_primary_row_count = len(self._pnp_df)
            else:
                self._populate_sheet_combo("pnp", path)
                sheet = self._selected_sheet("pnp")
                df1 = self._read_pnp_dataframe_from_disk(path, sep, sheet)
                self._pnp_primary_row_count = len(df1)
                if dual:
                    df2 = self._read_pnp_dataframe_from_disk(p_secondary, sep, sheet)
                    self._pnp_df = pd.concat([df1, df2], axis=0, ignore_index=True)
                    recovered_note = "merged (2 files)"
                else:
                    self._pnp_df = df1
                    recovered_note = "original file"
                if (
                    self.chk_pnp_layer_override.isChecked()
                    and "Layer" not in self._pnp_df.columns
                ):
                    self._pnp_df["Layer"] = ""
                self._pnp_dirty = False
            self._set_sheet_hint(
                "pnp",
                self._selected_sheet("pnp"),
                self._pnp_primary_row_count,
            )
            self._pnp_source_path = path
            configure_path_label(
                self.pnp_path_label,
                path,
                empty_text=self.ui_tr("project.no_file"),
            )
            if dual:
                configure_path_label(
                    self.pnp_path2_label,
                    p_secondary,
                    empty_text=self.ui_tr("project.no_file"),
                )
            self._loading_working_copy = True
            self.pnp_model.update_dataframe(self._pnp_df)
            self._loading_working_copy = False
            self._fill_pnp_combos()
            self._restore_pnp_mappings_after_fill(pnp_settings_key)
            if self.chk_pnp_layer_override.isChecked():
                self._inject_pnp_layer_values()
                if self._pnp_mapped_layer_column_index() is None:
                    self._log(self.ui_tr("msg.pnp_layer_override_no_column"), "warning")
                self._loading_working_copy = True
                self.pnp_model.update_dataframe(self._pnp_df)
                self._loading_working_copy = False
            QtCore.QTimer.singleShot(0, self._autoresize_pnp_columns)

            if path not in self._recent_pnp:
                self._recent_pnp.insert(0, path)
                if len(self._recent_pnp) > 10:
                    self._recent_pnp.pop()
            if dual and p_secondary not in self._recent_pnp:
                self._recent_pnp.insert(0, p_secondary)
                if len(self._recent_pnp) > 10:
                    self._recent_pnp.pop()

            self._log(
                f"Loaded PnP ({recovered_note}): {len(self._pnp_df)} rows, "
                f"{len(self._pnp_df.columns)} cols from {os.path.basename(path)}",
                "info",
            )
            self._log(f"Columns: {list(self._pnp_df.columns)}", "debug")
            if force_original:
                extra = None
                if dual and not isinstance(recovered, pd.DataFrame):
                    extra = {"pnp_primary_row_count": int(self._pnp_primary_row_count)}
                save_snapshot(
                    self._pnp_df,
                    pnp_settings_key,
                    "pnp",
                    self._autosave_dir,
                    dirty=False,
                    extra=extra,
                )
            QtCore.QTimer.singleShot(0, self._save_pnp_tab_settings_to_disk)
            self._merge_stale = True
            if hasattr(self, "_invalidate_cross_check"):
                self._invalidate_cross_check()
            self._hide_merge_cross_check_ok_banner()
            self._register_session_link()
            scan = getattr(self, "_scan_tab", None)
            if scan is not None and hasattr(scan, "on_sources_changed"):
                scan.on_sources_changed()
        except SMTProcessorError as e:
            self._log(f"Error loading PnP: {e}", "error")
            QtWidgets.QMessageBox.critical(self, "Error", str(e))
        finally:
            self._loading_working_copy = False

    def _reload_bom(self):
        path = (self._bom_source_path or "").strip()
        if path and os.path.isfile(path) and self._confirm_reload_original("bom"):
            self._load_bom(path, force_original=True)

    def _reload_pnp(self):
        path = (self._pnp_source_path or "").strip()
        if path and os.path.isfile(path) and self._confirm_reload_original("pnp"):
            self._load_pnp(path, force_original=True)

    def _drop_pnp_secondary(self, path: str) -> None:
        self._pnp_secondary_path = path
        configure_path_label(
            self.pnp_path2_label,
            path,
            empty_text=self.ui_tr("project.no_file"),
        )
        primary = (self._pnp_source_path or "").strip()
        if not primary or not os.path.isfile(primary):
            self._log(self.ui_tr("msg.pnp_secondary_need_primary"), "warning")
            return
        self._load_pnp(primary)

    def _confirm_reload_original(self, kind: str) -> bool:
        dirty = self._bom_dirty if kind == "bom" else self._pnp_dirty
        if not dirty:
            return True
        res = QtWidgets.QMessageBox.question(
            self,
            "Reload original file?",
            f"Reload {kind.upper()} from original file?\n\n"
            "Unsaved working changes and new columns in this table will be replaced.",
            QtWidgets.QMessageBox.StandardButton.Yes
            | QtWidgets.QMessageBox.StandardButton.No,
            QtWidgets.QMessageBox.StandardButton.No,
        )
        return res == QtWidgets.QMessageBox.StandardButton.Yes

    def _mark_working_dirty(self, kind: str, *, autosave: bool = True) -> None:
        if self._loading_working_copy or self._restoring_settings:
            return
        if kind == "bom":
            self._sync_bom_df_from_model()
            self._bom_dirty = True
            if hasattr(self, "_mark_clean_preview_stale"):
                self._mark_clean_preview_stale()
        elif kind == "pnp":
            self._sync_pnp_df_from_model()
            self._pnp_dirty = True
        else:
            return
        self._merge_stale = True
        if hasattr(self, "_invalidate_cross_check"):
            self._invalidate_cross_check()
        if autosave:
            self._autosave_timer.start(1500)

    def _autosave_dirty_working_copies(self) -> None:
        try:
            if self._bom_dirty and self._bom_source_path and self._bom_df is not None:
                save_snapshot(
                    self._bom_df,
                    self._bom_source_path,
                    "bom",
                    self._autosave_dir,
                    dirty=True,
                )
                self._log("BOM working copy autosaved", "debug")
            if self._pnp_dirty and self._pnp_source_path and self._pnp_df is not None:
                snap_path = self._pnp_snapshot_identity_path()
                save_snapshot(
                    self._pnp_df,
                    snap_path,
                    "pnp",
                    self._autosave_dir,
                    dirty=True,
                )
                self._log("PnP working copy autosaved", "debug")
        except Exception as e:
            self._log(f"Working copy autosave failed: {e}", "warning")
            logger.warning("Working copy autosave failed: %s", e)
