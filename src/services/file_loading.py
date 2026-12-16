"""Read PnP and BOM files from disk (no Qt).

Replaces ``MainWindow._read_pnp_dataframe_from_disk()`` and core
load/orchestration helpers for ``_load_bom()`` / ``_load_pnp()``.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from smt_processor import SMTProcessorError, read_file, read_pnp_whitespace


def read_pnp_dataframe(
    path: str,
    separator: str,
    first_row: int,
    last_row: int,
    sheet_name: str | None = None,
) -> pd.DataFrame:
    if separator == "spaces":
        suffix = Path(path).suffix.lower()
        if suffix in (".xlsx", ".xls", ".ods"):
            raise SMTProcessorError(
                f"Separator 'spaces' is only for text placement files; "
                f"{Path(path).name} is a spreadsheet ({suffix}). "
                "Choose auto/comma or load it as a delimited file."
            )
        return read_pnp_whitespace(path, first_row=first_row, last_row=last_row)
    return read_file(
        path,
        first_row=first_row,
        last_row=last_row,
        separator=separator,
        sheet_name=sheet_name,
        column_headers_from_file=False,
    )
