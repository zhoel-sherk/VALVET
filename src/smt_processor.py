"""
SMT Data Processor — GUI-free core for BOM / Pick-and-Place data.

No GUI dependencies; works with pandas DataFrame only.
Accepts file paths or DataFrames and returns result DataFrames.
"""

import datetime
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

import logger
from pnp_coord import strip_trailing_coord_units

# ==============================================================================
# Custom Exceptions
# ==============================================================================


class SMTProcessorError(Exception):
    """Base exception for the SMT processor."""

    pass


class SMTFileNotFoundError(SMTProcessorError):
    """File not found."""

    pass


class SMTSheetNotFoundError(SMTProcessorError):
    """Spreadsheet sheet not found."""

    pass


class SMTColumnNotFoundError(SMTProcessorError):
    """Required column not found."""

    pass


class SMTEmptyDataError(SMTProcessorError):
    """Data is empty or missing."""

    pass


# ==============================================================================
# Data Classes
# ==============================================================================


@dataclass
class ColumnConfig:
    """Column mapping configuration."""

    designator: str = "?"
    comment: str = "?"
    # Extra PnP columns
    footprint: str = "?"
    coord_x: str = "?"
    coord_y: str = "?"
    rotation: str = "?"
    layer: str = "?"
    #: Pass-through columns: ``(output_name, source_column)``. Never parsed;
    #: copied verbatim into Merge (CSV/Excel) so the operator keeps the
    #: inventory code next to the placement.
    custom: list[tuple[str, str]] = field(default_factory=list)
    first_row: int = 0  # 0-based
    last_row: int = -1  # -1 = all rows
    has_header: bool = True
    separator: str = ","


@dataclass
class CrossCheckResult:
    """Single cross-check finding."""

    designator: str
    issue_type: str  # "missing_in_bom", "missing_in_pnp", "mismatch", "duplicate_coord"
    bom_value: Optional[str] = None
    pnp_value: Optional[str] = None
    footprint: Optional[str] = None
    coord_x: Optional[float] = None
    coord_y: Optional[float] = None
    severity: str = "warning"  # critical, warning, info


@dataclass
class ProcessorConfig:
    """Global processor options."""

    # Overlap: centers closer than this (mm) on the same layer; O(n²) on PnP size — disable for dense boards.
    min_distance_mm: float = 3.0
    check_overlap: bool = False
    # When overlap check runs: True = PnP X/Y already in mm vs threshold; False = X/Y in mils (convert with ×0.0254 for distance only).
    overlap_xy_are_mm: bool = True
    normalize_comments: bool = False  # normalize BOM/PnP comment text before compare
    # Compare same-named Custom columns (Custom 1 vs Custom 1) in Cross-check.
    compare_custom: bool = False
    # Optional callback (message, level) e.g. GUI log; safe from worker thread if level uses Qt::QueuedConnection.
    progress_log: Optional[Callable[[str, str], None]] = field(default=None, repr=False)

    def emit_progress(self, message: str, level: str = "info") -> None:
        if self.progress_log is not None:
            self.progress_log(message, level)


def custom_cell_text(value: object) -> str:
    """Copy a ``Custom`` cell through Merge without changing its text.

    Strings are returned verbatim - no ``strip()``, no case folding - because
    the value is an external identifier (invoice code, warehouse code) that the
    operator types elsewhere. Numbers lose the ``.0`` pandas adds to integral
    columns; missing values become ``""`` so the merged column keeps one shape.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    if isinstance(value, (float, np.floating)):
        if pd.isna(value):
            return ""
        if float(value).is_integer():
            return str(int(value))
        return repr(float(value))
    try:
        if pd.isna(value):  # type: ignore[arg-type]
            return ""
    except (TypeError, ValueError):
        pass
    return str(value)


def coord_cell_float_for_math(value: object) -> Optional[float]:
    """Numeric magnitude from a cell: strip trailing mil/mm only, then parse digits (no mm↔mil scaling)."""
    if value is None or pd.isna(value):
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, np.integer)):
        return float(int(value))
    if isinstance(value, (float, np.floating)):
        return float(value)
    s = strip_trailing_coord_units(str(value).strip())
    if not s:
        return None
    compact = s.replace(" ", "")
    for cand in (compact, compact.replace(",", ".")):
        try:
            return float(cand)
        except ValueError:
            pass
    s = re.sub(r"[^\d.,\-]", "", compact)
    if not s or s == "-":
        return None
    last_dot = s.rfind(".")
    last_comma = s.rfind(",")
    dec_pos = max(last_dot, last_comma)
    if dec_pos != -1:
        int_part = s[:dec_pos].replace(".", "").replace(",", "")
        frac_part = s[dec_pos + 1 :].replace(".", "").replace(",", "")
        if frac_part:
            s = f"{int_part}.{frac_part}"
        else:
            s = int_part
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return None


def merge_coordinate_cell(value: object) -> float:
    """Merge output X/Y: same magnitude as source after trailing unit strip + numeric parse (no rounding)."""
    v = coord_cell_float_for_math(value)
    return np.nan if v is None else float(v)


def _parse_placement_xy(pnp_data: tuple) -> Optional[Tuple[float, float]]:
    """Raw ``(X, Y)`` of a PnP record, or None when it cannot be placed.

    Both axes have to be there. A missing Y used to be filled in as ``0.0``,
    which parked the part on the Y=0 line where it could collide with parts that
    really are there and produce a false *critical* ``duplicate_coord``. The
    origin ``(0.0, 0.0)`` is a legitimate coordinate and is kept.
    """
    if len(pnp_data) <= 3:
        return None
    x_cell, y_cell = pnp_data[2], pnp_data[3]
    if x_cell is None or y_cell is None:
        return None
    if pd.isna(x_cell) or pd.isna(y_cell):
        return None
    try:
        fx = float(x_cell)
        fy = float(y_cell)
    except (TypeError, ValueError):
        return None
    if fx != fx or fy != fy:  # NaN compares unequal to itself
        return None
    return (fx, fy)


# ==============================================================================
# File Readers
# ==============================================================================

# Candidate text encodings, tried in this order. BOM-bearing UTF-8 comes first and
# is indistinguishable from plain UTF-8 when there is no BOM; the single-byte
# never-failing codecs come last so that reaching one is a visible event rather
# than the automatic outcome. `latin-1` maps all 256 byte values, so a decode
# with it can never fail — it is the only candidate here that can silently turn
# unreadable bytes into mojibake that looks like data.
_TEXT_ENCODINGS: tuple[str, ...] = (
    "utf-8-sig",
    "utf-8",
    "cp932",  # Japanese (Shift-JIS / CP932) — the usual vendor export
    "gb18030",  # Simplified Chinese (GB2312 / GBK / GB18030)
    "big5",  # Traditional Chinese (Taiwan)
    "cp1251",  # Cyrillic Windows
    "latin-1",  # lossy catch-all, only when nothing else fits
)


def detect_text_encoding(raw: bytes) -> Optional[str]:
    """Pick the first candidate that decodes ``raw`` strictly, else None.

    Trial decoding is deliberately ordered rather than random: UTF-8 wins outright,
    then the CJK single/double-byte codecs in the order vendor exports appear,
    and only then a codec that cannot fail. Callers that fall back to ``latin-1``
    themselves must log it, because that is the branch that produces mojibake.
    """
    for enc in _TEXT_ENCODINGS:
        try:
            raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
        return enc
    return None


def read_text_lines_detected(path: str) -> list[str]:
    """Lines of a text file, decoded with a deliberately chosen encoding.

    Non-UTF8 input is handled by trial-decoding a fixed candidate list instead of
    the old ``except UnicodeDecodeError: latin-1`` branch. That branch could not
    fail, so a Shift-JIS or GBK file "succeeded" as mojibake and the garbage
    designators went on into the merge export. Here the encoding is named in a
    warning whenever the lossy catch-all is the only thing that fits.
    """
    raw = Path(path).read_bytes()
    enc = detect_text_encoding(raw)
    if enc is None:
        raise SMTProcessorError(
            f"Cannot decode {path!r} as text: it is not UTF-8, CP932/Shift-JIS, "
            "GB18030/GBK, Big5 or CP1251. Re-export the file as UTF-8 CSV."
        )
    if enc == "latin-1":
        logger.warning(
            "Placement file %s is not readable as UTF-8/CP932/GB18030/Big5/CP1251; "
            "decoded as latin-1, so non-ASCII designators and part numbers may be mojibake",
            Path(path).name,
        )
    return raw.decode(enc).splitlines()


def _require_readable_file(path: str) -> Path:
    """Reject empty or missing paths before format-specific loading."""
    if path is None or not str(path).strip():
        raise SMTFileNotFoundError("Empty file path")
    path_obj = Path(path)
    if not path_obj.is_file():
        raise SMTFileNotFoundError(f"File not found: {path}")
    return path_obj


def read_file(
    path: str,
    sheet_name: Optional[str] = None,
    first_row: int = 0,
    last_row: int = -1,
    separator: Optional[str] = None,
    *,
    column_headers_from_file: bool = True,
) -> pd.DataFrame:
    """
    Load BOM or PnP from a supported file format.

    Args:
        path: File path (.xlsx, .xls, .csv, .ods).
        sheet_name: Sheet name for Excel/ODS; None = first sheet.
        first_row: First data row index (0-based, inclusive). GUI "First row" line F is passed as F - 1.
        last_row: Last data row index (0-based, inclusive). GUI "Last row" line L is passed as L - 1; -1 = through end.
        separator: CSV delimiter; None = auto.
        column_headers_from_file: If False (GUI preview), the first row of the sheet/file is kept as
            data and columns are renamed to "0", "1", … after trimming. If True (default),
            CSV/Excel use the first row as column names as before.

    Returns:
        pandas.DataFrame

    Raises:
        SMTFileNotFoundError: Path does not exist.
        SMTSheetNotFoundError: Named sheet missing.
        SMTEmptyDataError: No usable rows.
    """
    path_obj = _require_readable_file(path)

    suffix = path_obj.suffix.lower()
    df: pd.DataFrame

    if suffix in [".xlsx", ".xls"]:
        df = _read_excel(
            path, sheet_name, column_headers_from_file=column_headers_from_file
        )
    elif suffix in [".csv", ".txt", ".tab"]:
        if separator == "spaces":
            raise SMTProcessorError(
                "Separator 'spaces' (classic SPACES/*sp) is applied in the GUI only: "
                "it uses read_text_whitespace_sp() then the same first/last row trimming as read_file(). "
                "Call read_text_whitespace_sp from code, or use read_file() with another separator."
            )
        sep_value = None
        if separator and separator != "auto":
            if separator == "2+sp":
                sep_value = "2+sp"  # Special: split on 2+ spaces
            elif separator == "fixed":
                sep_value = "fixed"
            elif separator == "space":
                sep_value = " "
            else:
                sep_value = separator
        df = _read_csv(
            path, separator=sep_value, column_headers_from_file=column_headers_from_file
        )
    elif suffix == ".ods":
        df = _read_ods(
            path, sheet_name, column_headers_from_file=column_headers_from_file
        )
    else:
        raise SMTProcessorError(f"Unsupported file format: {suffix}")

    # Drop blank rows
    df = _clean_empty_rows(df)

    if df.empty:
        raise SMTEmptyDataError(f"File is empty or has no valid rows: {path}")

    # Row range: inclusive 0-based indices (matches GUI First row / Last row as 1-based inclusive lines).
    if first_row < 0:
        first_row = 0
    if first_row >= len(df):
        df = df.iloc[0:0].copy()
    elif last_row < 0:
        df = df.iloc[first_row:].copy().reset_index(drop=True)
    elif last_row < first_row:
        df = df.iloc[0:0].copy()
    else:
        end = min(last_row + 1, len(df))
        df = df.iloc[first_row:end].copy().reset_index(drop=True)

    if not column_headers_from_file and len(df.columns) > 0:
        df = df.copy()
        df.columns = [str(i) for i in range(len(df.columns))]

    return df


def _drop_fully_empty_columns(df: pd.DataFrame) -> pd.DataFrame:
    """
    Remove columns that are 100% NaN only.

    Merged cells in Excel often yield 'Unnamed: N' headers; those columns can still
    hold data and must be kept. The old filter dropped all Unnamed columns and hid
    real BOM fields (e.g. 9 columns shown as 6).
    """
    if df.empty or len(df.columns) == 0:
        return df
    keep = [c for c in df.columns if not df[c].isna().all()]
    if not keep:
        return df
    return df[keep].copy()


def _excel_engine_candidates(suffix: str) -> tuple[str, ...]:
    if suffix == ".xls":
        return ("calamine", "xlrd")
    return ("calamine", "openpyxl")


def _ods_engine_candidates() -> tuple[str, ...]:
    return ("calamine", "odf")


@dataclass
class SheetInfo:
    """One worksheet in a spreadsheet: name plus visibility.

    ``visible`` is False for Excel hidden / very hidden sheets. Formats whose
    reader cannot report visibility are reported as visible so callers never
    silently lose a sheet.
    """

    name: str
    visible: bool = True

    @property
    def label(self) -> str:
        """Display label; hidden sheets are marked so the user can tell them apart."""
        return self.name if self.visible else f"{self.name} (hidden)"


def list_sheets(path: str) -> list[SheetInfo]:
    """List worksheets in order with visibility, best effort.

    Returns an empty list for non-spreadsheet files (CSV/TXT) or when no engine
    can enumerate sheets. Never raises for a readable file.
    """
    try:
        path_obj = _require_readable_file(path)
    except SMTFileNotFoundError:
        return []
    suffix = path_obj.suffix.lower()
    if suffix in (".xlsx", ".xls"):
        engines = _excel_engine_candidates(suffix)
    elif suffix == ".ods":
        engines = _ods_engine_candidates()
    else:
        return []

    for eng in engines:
        try:
            return _list_sheets_with_engine(str(path_obj), suffix, eng)
        except Exception as e:  # engine missing / file unreadable - try next
            logger.debug("Sheet listing failed (%s, %s): %s", eng, path_obj, e)
            continue
    return []


def _list_sheets_with_engine(path: str, suffix: str, engine: str) -> list[SheetInfo]:
    if engine == "calamine":
        import python_calamine as pc

        wb = pc.CalamineWorkbook.from_path(path)
        # SheetVisibleEnum is a plain enum without a `.name` attribute, so compare
        # the member itself; getattr(...,'name',...) would mark every sheet visible.
        visible_enum = pc.SheetVisibleEnum.Visible
        return [
            SheetInfo(name, meta.visible == visible_enum)
            for name, meta in zip(wb.sheet_names, wb.sheets_metadata, strict=False)
        ]
    if engine == "xlrd":
        import xlrd

        wb = xlrd.open_workbook(path)
        return [SheetInfo(s.name, s.visibility == 0) for s in wb.sheets()]
    if engine == "odf":
        wb = pd.ExcelFile(path, engine="odf")
        return [SheetInfo(str(n), True) for n in wb.sheet_names]
    raise ValueError(f"Unknown engine: {engine}")


def default_sheet_name(sheets: list[SheetInfo]) -> str | None:
    """First visible sheet, else the first sheet, else None.

    Excel hides auxiliary sheets (ECN logs, production notes) often enough that
    reading ``sheet_names[0]`` loads a sheet the user cannot even see. Prefer the
    first visible sheet; fall back to the first sheet when all are hidden.
    """
    for sheet in sheets:
        if sheet.visible:
            return sheet.name
    return sheets[0].name if sheets else None


def _header_looks_datetime(val: object) -> bool:
    if isinstance(val, datetime.datetime):
        return True
    if isinstance(val, pd.Timestamp):
        return True
    return isinstance(val, np.datetime64)


def _read_excel_with_engine(
    path: str,
    sheet_name: Optional[str],
    column_headers_from_file: bool,
    engine: str,
) -> pd.DataFrame:
    xls = pd.ExcelFile(path, engine=engine)
    if sheet_name:
        if sheet_name not in xls.sheet_names:
            raise SMTSheetNotFoundError(
                f"Worksheet '{sheet_name}' not found in {path}. "
                f"Available sheets: {list(xls.sheet_names)}"
            )
        sheet = sheet_name
    else:
        sheet = default_sheet_name(list_sheets(path)) or xls.sheet_names[0]
    if not column_headers_from_file:
        df = pd.read_excel(xls, sheet_name=sheet, header=None)
        return _drop_fully_empty_columns(df)
    df = pd.read_excel(xls, sheet_name=sheet)
    if len(df.columns) > 1 and _header_looks_datetime(df.columns[1]):
        df = pd.read_excel(xls, sheet_name=sheet, header=3)
        return _drop_fully_empty_columns(df)
    return df


def _validate_csv_fallback_frame(
    df: pd.DataFrame, path: str, last_err: Optional[Exception]
) -> pd.DataFrame:
    """Reject a CSV fallback that did not come from a real table.

    Reaching here means every Excel engine failed, so the file is being
    re-read as text. For a binary workbook that produces a one-column garbage
    table that looks like data; it used to be returned to the caller unchanged
    and logged at ``info`` level, where nobody sees it.
    """
    if df is None or df.empty:
        raise SMTEmptyDataError(
            f"Cannot read Excel file: {last_err}. The CSV fallback found no rows "
            f"in {path!r}."
        )
    if len(df.columns) < 2:
        raise SMTProcessorError(
            f"Cannot read Excel file: {last_err}. The CSV fallback produced a "
            f"single column with {len(df)} row(s) — the file is not a spreadsheet, "
            "or it is a binary workbook being decoded as text. If this is a text "
            "placement file, rename it to .txt/.csv or open it as a text file."
        )
    return df


def _read_excel(
    path: str,
    sheet_name: Optional[str] = None,
    *,
    column_headers_from_file: bool = True,
) -> pd.DataFrame:
    """Read Excel with extra handling for some Chinese BOM layouts."""
    suffix = Path(path).suffix.lower()
    last_err: Optional[Exception] = None
    for eng in _excel_engine_candidates(suffix):
        try:
            return _read_excel_with_engine(
                path, sheet_name, column_headers_from_file, eng
            )
        except SMTSheetNotFoundError:
            # Wrong/missing sheet is a caller error, not an engine failure:
            # retrying with another engine would only mask it as a CSV fallback.
            raise
        except Exception as e:
            last_err = e
            continue
    try:
        df = _read_csv(
            path, separator=None, column_headers_from_file=column_headers_from_file
        )
    except Exception:
        raise SMTProcessorError(
            f"Cannot read Excel file: {last_err}. "
            "If this is a text placement file, rename it to .txt/.csv or open it as a text file."
        )
    logger.warning("Excel read failed (%s); loaded as CSV: %s", last_err, path)
    return _validate_csv_fallback_frame(df, path, last_err)


EAGLE_CMP_9_COLS: list[str] = [
    "Designator",
    "Value",
    "Footprint",
    "Mid-X (mil)",
    "Mid-Y (mil)",
    "Pos-X (mm)",
    "Pos-Y (mm)",
    "Rotation",
    "Layer",
]


def _check_row_valid_whitespace_sp(row_cells: list[str]) -> bool:
    """Same rules as classic SPACES / *sp: enough columns, not a ___ separator row."""
    if len(row_cells) <= 3:
        return False
    if not (row_cells[0] or row_cells[1] or row_cells[2]):
        return False
    if row_cells[0].startswith("___"):
        return False
    return True


def _read_sp_quoted_row(row_cells: list[str]) -> list[str]:
    """Merge double-quoted runs for SPACES / *sp rows."""
    row_out: list[str] = []
    quoted_cell: Optional[str] = None
    for cell in row_cells:
        if quoted_cell is None:
            if cell.startswith('"'):
                inner = cell[1:]
                if len(cell) >= 2 and inner.endswith('"'):
                    row_out.append(inner[:-1])
                else:
                    quoted_cell = inner
            else:
                row_out.append(cell.strip())
        else:
            if cell.endswith('"'):
                quoted_cell = f"{quoted_cell} {cell[:-1]}"
                row_out.append(quoted_cell)
                quoted_cell = None
            else:
                quoted_cell = f"{quoted_cell} {cell}"
    if quoted_cell is not None:
        # Unterminated quote: keep the buffered tail so the cell is not lost.
        row_out.append(quoted_cell)
    return row_out


def _unique_dataframe_column_names(raw: list[str]) -> list[str]:
    used: set[str] = set()
    out: list[str] = []
    for i, n in enumerate(raw):
        base = str(n).strip() if n is not None and str(n).strip() else f"Unnamed_{i}"
        name = base
        j = 0
        while name in used:
            j += 1
            name = f"{base}__{j}"
        used.add(name)
        out.append(name)
    return out


def _token_spans(line: str) -> list[tuple[int, int, str]]:
    """``(start, end, token)`` for every whitespace-delimited run in ``line``."""
    spans: list[tuple[int, int, str]] = []
    for m in re.finditer(r"\S+", line):
        spans.append((m.start(), m.end(), m.group(0)))
    return spans


def _occupied_column_ranges(
    rows: Sequence[str],
) -> Optional[list[tuple[int, int]]]:
    """Character ranges covered by tokens, as ``[start, end)`` column ranges.

    Columns are separated by at least one blank column that no token ever
    touches, so the runs of occupied positions are exactly the columns. Unlike
    clustering token *starts*, this survives right-aligned numbers (one logical
    column reports a different start on every row) and does not depend on some
    row happening to land on an intermediate offset.
    """
    width = max((len(r) for r in rows), default=0)
    if width <= 0:
        return None
    occupied = bytearray(width)
    for row in rows:
        for start, end, _tok in _token_spans(row):
            for i in range(start, min(end, width)):
                occupied[i] = 1

    ranges: list[tuple[int, int]] = []
    i = 0
    while i < width:
        if not occupied[i]:
            i += 1
            continue
        start = i
        while i < width and occupied[i]:
            i += 1
        ranges.append((start, i))
    return ranges


def detect_fixed_width_columns(
    lines: Sequence[str],
) -> Optional[tuple[int, ...]]:
    """Column start offsets when ``lines`` are fixed-width, else ``None``.

    Real placement files are frequently emitted fixed-width rather than
    whitespace-delimited. When a column is empty on some rows (the ``Layer``
    column is blank for every Top-side part), ``str.split()`` collapses it and
    every later column shifts one place left on those rows, so a fixed-column
    mapping reads ``Footprint`` out of the ``Layer`` column. That is silent: the
    frame still has the right shape once padded.

    Only a strict, self-validating case is claimed as fixed-width:

    * one row width dominates the file (a genuinely variable file fails here);
    * the number of whitespace tokens differs between rows (the symptom - if
      every row splits into the same count there is nothing to misalign, so the
      caller keeps its existing behaviour);
    * the occupied character positions form contiguous ranges separated by at
      least one never-touched column, each backed by a real share of the rows,
      so the layout is positional rather than ragged;
    * slicing at those boundaries reproduces every row's tokens exactly, which
      keeps the guarantee that no value can be silently dropped or invented.

    When in doubt it returns ``None`` and the caller falls back to whitespace
    splitting, so a misdetection degrades to today's behaviour.
    """
    rows = [ln for ln in lines if _check_row_valid_whitespace_sp(ln.split())]
    if len(rows) < 3:
        return None

    widths = Counter(len(ln) for ln in rows)
    _dominant_width, dominant_count = widths.most_common(1)[0]
    if dominant_count / len(rows) < 0.9:
        return None

    if len({len(ln.split()) for ln in rows}) < 2:
        # Uniform token count: nothing can shift, so leave the file alone.
        return None

    ranges = _occupied_column_ranges(rows)
    if not ranges or len(ranges) < 2:
        return None

    # Every column must be anchored by a meaningful share of the rows, otherwise
    # one stray row could invent a phantom column.
    for start, end in ranges:
        support = sum(
            1 for r in rows if any(s < end and e > start for s, e, _ in _token_spans(r))
        )
        if support / len(rows) < 0.02:
            return None

    # Validate: positional slicing must reproduce the whitespace tokens exactly.
    # If it does not, we would be inventing or losing data, so decline.
    starts = [start for start, _end in ranges]
    for ln in rows:
        cells = _slice_fixed_width_row(ln, starts)
        if [c for c in cells if c] != ln.split():
            return None
    return tuple(starts)


def _slice_fixed_width_row(line: str, starts: Sequence[int]) -> list[str]:
    """Slice ``line`` at ``starts``; a column may legitimately come out empty."""
    cells: list[str] = []
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else len(line)
        cells.append(line[start:end].strip())
    return cells


def read_text_fixed_width(path: str, starts: Sequence[int]) -> pd.DataFrame:
    """Read a fixed-width placement file, preserving empty interior columns."""
    _require_readable_file(path)
    file_lines = _read_text_lines(path)
    out_rows: list[list[str]] = []
    for line in file_lines:
        if not line.strip():
            continue
        # Validate on the whitespace tokens, not on the sliced grid: a units
        # banner such as "UUNITS = MILS" lands in a single slice and would
        # otherwise slip through as a data row.
        if not _check_row_valid_whitespace_sp(line.split()):
            continue
        out_rows.append(_slice_fixed_width_row(line, starts))
    if not out_rows:
        return pd.DataFrame()
    return pd.DataFrame(out_rows, columns=[str(i) for i in range(len(starts))])


def _read_text_lines(path: str) -> list[str]:
    """Read a placement file as lines; encoding is chosen by read_text_lines_detected."""
    return read_text_lines_detected(path)


def read_text_whitespace_sp(path: str) -> pd.DataFrame:
    """
    Classic Boomer SPACES (Profile SPACES / *sp): use str.split() on each line.
    Same validation and quoting as classic '*sp'. Column names are numeric strings
    (0, 1, …). The GUI loads the full grid and trims with First/Last row like ``read_file``;
    it does not promote a row into headers (preview keeps every data row).
    """
    _require_readable_file(path)
    file_lines = _read_text_lines(path)
    max_cols = 0
    out_rows: list[list[str]] = []
    for row in file_lines:
        row_cells = row.split()
        if not _check_row_valid_whitespace_sp(row_cells):
            continue
        row_out = _read_sp_quoted_row(row_cells)
        max_cols = max(max_cols, len(row_out))
        out_rows.append(row_out)
    if not out_rows:
        return pd.DataFrame()
    for r in out_rows:
        if len(r) < max_cols:
            r.extend([""] * (max_cols - len(r)))
    return pd.DataFrame(out_rows, columns=[str(i) for i in range(max_cols)])


def apply_row_as_column_header(df: pd.DataFrame, row_index: int) -> pd.DataFrame:
    """
    Use df.iloc[row_index] as column names, drop that row. Matches classic Boomer
    when first_row points to the header line (same 1-based / 0-based convention as the GUI row range).
    """
    if row_index < 0 or row_index >= len(df):
        raise SMTProcessorError(
            f"Header row {row_index} out of range (0..{len(df) - 1})"
        )
    raw = [str(x) for x in df.iloc[row_index].tolist()]
    names = _unique_dataframe_column_names(raw)
    out = df.iloc[row_index + 1 :].copy()
    out.columns = names
    return out.reset_index(drop=True)


def _resolve_csv_encoding(path: str) -> tuple[str, bool]:
    """``(encoding, is_lossy)`` for a CSV read; lossless unless latin-1 is the last resort."""
    raw = Path(path).read_bytes()
    enc = detect_text_encoding(raw)
    if enc is None:
        raise SMTProcessorError(
            f"Cannot decode {path!r} as text: it is not UTF-8, CP932/Shift-JIS, "
            "GB18030/GBK, Big5 or CP1251. Re-export the file as UTF-8 CSV."
        )
    return enc, enc == "latin-1"


def _read_csv_frame(
    path: str,
    separator: str,
    encoding: str,
    start_row: int,
    header: Optional[int],
) -> pd.DataFrame:
    """One ``read_csv`` pass that counts the rows it throws away.

    ``on_bad_lines="skip"`` used to drop malformed rows with no counter and no log,
    so a short placement list read as good news while the cross-check simply saw
    fewer rows than the file has. A callable handler lets the skip be counted and
    reported; the row is still dropped, because one broken row must not fail the
    whole board.

    pandas only invokes the callable for rows with *more* fields than the header
    (rows with fewer are padded with NaN), so the count matches exactly what was
    lost. Returning ``None`` from the callable is the documented way to drop a
    row; returning a non-list is appended verbatim and breaks the read.

    The offending row is accepted and ignored (leading underscore) because pandas
    passes it positionally and the count is what matters here; naming it plainly
    tripped the blocking vulture gate.
    """
    skipped: list[int] = []

    def _count_and_drop(_bad_row: list) -> None:
        skipped.append(1)
        return None

    df = pd.read_csv(
        path,
        sep=separator,
        encoding=encoding,
        skiprows=start_row,
        header=header,
        on_bad_lines=_count_and_drop,
        # pandas only accepts a callable on_bad_lines on the python engine.
        engine="python",
        # Keep every cell verbatim: leading zeros in inventory codes and
        # literal "NA"/"NULL" text must survive; parsers convert numbers.
        dtype=str,
        keep_default_na=False,
    )
    if skipped:
        logger.warning(
            "%d malformed rows skipped in %s (more fields than the header)",
            len(skipped),
            Path(path).name,
        )
    return df


def _read_csv(
    path: str,
    separator: Optional[str] = None,
    skip_meta: bool = True,
    *,
    column_headers_from_file: bool = True,
) -> pd.DataFrame:
    """Read CSV with auto delimiter detection and metadata skip."""
    # Handle special separators
    if separator in ("2+sp", "fixed"):
        return _read_fixed_width(
            path, 0
        )  # Use read_file(..., first_row=) to skip Board/header lines

    # Try detecting file type first
    start_row = 0
    if skip_meta:
        start_row = _find_data_start(path)

    # Detect fixed-width (multiple spaces as columns) only for an automatic
    # separator guess: an explicit comma/tab choice must be honoured (a quoted
    # CSV field with two spaces is not a fixed-width file).
    is_fixed_width = _is_fixed_width(path, start_row) if separator is None else False

    if is_fixed_width:
        return _read_fixed_width(path, start_row)

    # Auto-detect separator
    if separator is None:
        separator = _detect_delimiter(path)

    hdr = 0 if column_headers_from_file else None
    encoding, lossy = _resolve_csv_encoding(path)
    try:
        df = _read_csv_frame(path, separator, encoding, start_row, hdr)
    except pd.errors.ParserError as e1:
        # A guess that does not fit the file at all: one deliberate retry with a
        # tab separator. The latin-1 "retry" that used to sit in between could
        # never fail, so it always absorbed the ParserError and the tab branch
        # below it was dead code.
        logger.debug(
            "CSV read failed with sep=%r (%s); retrying as tab: %s", separator, e1, path
        )
        df = _read_csv_frame(path, "\t", encoding, start_row, hdr)
    if lossy:
        logger.warning(
            "CSV %s is not readable as UTF-8/CP932/GB18030/Big5/CP1251; decoded as "
            "latin-1, so non-ASCII designators and part numbers may be mojibake",
            Path(path).name,
        )
    return df


def _is_fixed_width(path: str, start_row: int) -> bool:
    """Heuristic: fixed-width when multiple runs of spaces appear."""
    try:
        lines = _read_text_lines(path)
        head = "".join(lines[:24])
        hl = head.lower()
        if "board" in hl and "unit" in hl and ("mm" in hl or "mil" in hl):
            return True
        for i, line in enumerate(lines):
            if i < start_row:
                continue
            if i > start_row + 2:
                break
            line = line.rstrip("\n")
            if not line:
                continue
            if "," in line or ";" in line or "\t" in line:
                # Delimited CSV/TSV, not a fixed-width table.
                continue
            if "  " in line and "\t" not in line:
                if len(line) > 20 and " " in line:
                    return True
    except Exception:
        pass
    return False


def _read_fixed_width(path: str, start_row: int) -> pd.DataFrame:
    """Read fixed-width rows split on 2+ spaces."""
    import re

    lines = _read_text_lines(path)

    try:
        if len(lines) <= start_row:
            return pd.DataFrame()

        # Skip to actual data (after metadata rows)
        data_lines = []
        for i in range(start_row, len(lines)):
            line = lines[i].strip()
            if line.upper().startswith(("UUNITS", "UNITS")):
                continue
            if line and not line.startswith("#"):
                data_lines.append(line)

        if len(data_lines) < 2:
            return pd.DataFrame()

        # Split all data rows using 2+ spaces
        data_rows = []
        for line in data_lines:
            parts = re.split(r" {2,}", line.strip())
            parts = [p.strip() for p in parts if p.strip()]

            # Split last column if it has both rotation + angle
            if len(parts) > 0 and " " in parts[-1]:
                try_parts = parts[-1].split()
                if len(try_parts) >= 2:
                    if try_parts[0].replace(".", "").replace("-", "").isdigit():
                        parts = parts[:-1] + try_parts
                    elif (
                        len(try_parts) == 2
                        and len(try_parts[0]) <= 2
                        and re.fullmatch(r"[A-Za-z]+", try_parts[0])
                    ):
                        parts = parts[:-1] + try_parts

            data_rows.append(parts)

        if not data_rows:
            return pd.DataFrame()

        # Eagle/Board: some rows have 8 fields (value+package in one) vs 9 (split) — align to 9
        head_eagle = "".join(lines[:24]).lower()
        is_eagle_board = "board" in head_eagle and "unit" in head_eagle
        is_xy_list = "uunits" in head_eagle or (
            data_rows
            and max(len(row) for row in data_rows) <= 6
            and all(len(row) >= 5 for row in data_rows[: min(20, len(data_rows))])
        )
        if is_eagle_board:
            for i, row in enumerate(data_rows):
                if len(row) == 8:
                    data_rows[i] = row[:2] + [""] + row[2:]
        if is_xy_list and max(len(row) for row in data_rows) == 6:
            for i, row in enumerate(data_rows):
                if len(row) == 5:
                    data_rows[i] = row[:4] + [""] + row[4:]

        # Number of columns from data
        max_cols = max(len(row) for row in data_rows)

        xy_6 = ["Ref", "X", "Y", "Rotation", "Layer", "Footprint"]
        xy_5 = ["Ref", "X", "Y", "Rotation", "Footprint"]
        generic_11 = [
            "Designator",
            "Footprint",
            "Mid-X",
            "Mid-Y",
            "Ref-X",
            "Ref-Y",
            "Pad-X",
            "Pad-Y",
            "Layer",
            "Rotation",
            "Comment",
        ]
        if is_xy_list and max_cols <= 6:
            if max_cols == 6:
                cols = xy_6
            else:
                cols = xy_5[:max_cols]
            actual_cols = max_cols
        elif max_cols == 9:
            cols = list(EAGLE_CMP_9_COLS)
            actual_cols = 9
        elif max_cols <= len(generic_11):
            cols = generic_11[:max_cols]
            actual_cols = max_cols
        else:
            cols = generic_11 + [
                f"Col{i + 1}" for i in range(len(generic_11), max_cols)
            ]
            actual_cols = max_cols

        # Normalize rows to actual column count
        normalized = []
        for row in data_rows:
            row = row[:actual_cols]
            if len(row) < actual_cols:
                row = row + [""] * (actual_cols - len(row))
            normalized.append(row)

        df = pd.DataFrame(normalized, columns=cols)

        return df

    except Exception as e:
        logger.debug(
            "fixed-width parse failed (%s); falling back to tab CSV: %s", e, path
        )

    return pd.read_csv(path, sep="\t", skiprows=start_row, header=None)


def _detect_delimiter(path: str) -> str:
    """Guess the dominant CSV delimiter."""
    first_lines = _read_text_lines(path)[:15]

    # Count delimiter occurrences
    separators = {",": 0, ";": 0, "\t": 0, "|": 0}
    for line in first_lines:
        for sep in separators:
            separators[sep] += line.count(sep)

    # Return the most frequent
    if max(separators.values()) > 0:
        return max(separators, key=separators.get)
    return ","  # Default


def _find_data_start(path: str) -> int:
    """Find first row that looks like real table data (skip metadata)."""
    try:
        for i, line in enumerate(_read_text_lines(path)):
            line = line.strip()
            if not line:
                continue

            # Skip separator lines like ====
            if line.startswith("==="):
                continue

            line_lower = line.lower()

            # Skip pure metadata lines (key: value) - no comma, no quotes
            # But still check if line has column content
            has_columns = any(
                k in line_lower
                for k in [
                    "designator",
                    "comment",
                    "layer",
                    "footprint",
                    "center",
                    "pattern",
                    "refdes",
                    "valued",
                    "name",
                    "rotation",
                    "center-x",
                    "center-y",
                ]
            )

            # Header row in a delimited file: check normalized cell names
            # before the quoted-line heuristic below (which otherwise reads a
            # quoted data row such as ``"R1",00123,10`` as the header and
            # drops the real header line).
            if "," in line or "\t" in line:
                cells = [
                    c.strip().strip('"').strip().lower()
                    for c in re.split(r"[,\t]", line)
                ]
                header_cells = {
                    "ref",
                    "refdes",
                    "designator",
                    "value",
                    "comment",
                    "qty",
                    "quantity",
                    "part",
                    "partnumber",
                    "part number",
                    "footprint",
                    "package",
                    "layer",
                    "side",
                    "rotation",
                    "description",
                    "manufacturer",
                    "mpn",
                }
                if any(c in header_cells for c in cells):
                    return i

            # Has quoted CSV header (has both quotes and comma)
            if line.startswith('"') and '"' in line and "," in line:
                return i

            # Has tab-separated columns
            if "\t" in line and has_columns:
                return i

            # Has typical column names AND has separator (comma/tab)
            if has_columns and ("," in line or "\t" in line):
                return i

            # Has multiple spaces between words and has columns
            if "  " in line and not line.startswith(" "):
                parts = line.split()
                if len(parts) >= 3 and has_columns:
                    return i
    except (OSError, SMTProcessorError):
        pass
    return 0  # Default


def _read_ods(
    path: str,
    sheet_name: Optional[str] = None,
    *,
    column_headers_from_file: bool = True,
) -> pd.DataFrame:
    """Read OpenDocument Spreadsheet (.ods)."""
    hdr = 0 if column_headers_from_file else None
    last_err: Optional[Exception] = None
    for eng in _ods_engine_candidates():
        try:
            if sheet_name:
                return pd.read_excel(
                    path, sheet_name=sheet_name, engine=eng, header=hdr
                )
            return pd.read_excel(path, engine=eng, header=hdr)
        except SMTSheetNotFoundError:
            raise
        except Exception as e:
            last_err = e
            continue
    raise SMTProcessorError(f"Cannot read ODS file: {last_err}")


def _clean_empty_rows(df: pd.DataFrame) -> pd.DataFrame:
    """
    Drop rows where every cell is empty or NaN.
    Also drop rows starting with '___'.
    """
    if df.empty:
        return df

    # Drop all-NaN rows (and all-empty-string rows from CSV keep_default_na=False)
    df = df.dropna(how="all")
    if not df.empty:
        blank_mask = df.apply(
            lambda col: col.map(
                lambda v: pd.isna(v) if not isinstance(v, str) else not v.strip()
            )
        )
        df = df[~blank_mask.all(axis=1)]

    # Drop Excel separator rows starting with ___
    if not df.empty and len(df.columns) > 0:
        first_col = df.columns[0]
        df = df[~df[first_col].astype(str).str.startswith("___")]

    df = df.reset_index(drop=True)
    return df


def clean_empty_rows(df: pd.DataFrame) -> pd.DataFrame:
    """Public alias: drop all-empty rows and Excel ``___`` separator rows."""
    return _clean_empty_rows(df)


def read_pnp_whitespace(
    path: str,
    *,
    first_row: int = 0,
    last_row: int = -1,
) -> pd.DataFrame:
    """Load whitespace-separated PnP grid with optional first/last row trim.

    Fixed-width placement files are detected and read positionally, so an empty
    interior column (typically ``Layer`` blank for every Top-side part) keeps its
    place instead of shifting every later column one position left on those rows.
    """
    _require_readable_file(path)
    starts = detect_fixed_width_columns(_read_text_lines(path))
    if starts is not None:
        df = _clean_empty_rows(read_text_fixed_width(path, starts))
        logger.info(
            "Fixed-width PnP detected in %s: %d columns at offsets %s",
            Path(path).name,
            len(starts),
            list(starts),
        )
    else:
        df = _clean_empty_rows(read_text_whitespace_sp(path))
    if df.empty:
        raise SMTEmptyDataError(f"No data rows in {path!r} (spaces mode)")
    n = len(df)
    if first_row >= n:
        df = df.iloc[0:0].copy()
    elif last_row < 0:
        df = df.iloc[first_row:].copy().reset_index(drop=True)
    elif last_row < first_row:
        df = df.iloc[0:0].copy()
    else:
        end = min(last_row + 1, n)
        df = df.iloc[first_row:end].copy().reset_index(drop=True)
    if df.empty:
        raise SMTEmptyDataError(f"No data after trim in {path!r} (spaces mode)")
    return df


# ==============================================================================
# Main Processor
# ==============================================================================


class SMTDataProcessor:
    """
    Main BOM/PnP processor.

    GUI-free; uses pandas only.
    """

    def __init__(self, config: Optional[ProcessorConfig] = None):
        self.config = config or ProcessorConfig()
        self._bom_df: Optional[pd.DataFrame] = None
        self._pnp_df: Optional[pd.DataFrame] = None
        self._bom_config: Optional[ColumnConfig] = None
        self._pnp_config: Optional[ColumnConfig] = None
        # Populated by the last merge_bom_pnp() call so callers can report the
        # two exclusion reasons separately instead of losing placements quietly.
        self.last_merge_not_in_bom_refs: list[str] = []
        self.last_merge_dnp_refs: list[str] = []
        # Designator normalization warnings from BOM/PnP loading
        self.last_designator_warnings: list[str] = []

    # --------------------------------------------------------------------------
    # Loading Methods
    # --------------------------------------------------------------------------

    def load_bom(self, path: str, config: ColumnConfig) -> "SMTDataProcessor":
        """
        Load BOM from file.

        Args:
            path: BOM file path
            config: Column mapping

        Returns:
            Self for method chaining
        """
        self._bom_df = read_file(path, first_row=config.first_row)
        self._bom_config = config
        return self

    def load_pnp(self, path: str, config: ColumnConfig) -> "SMTDataProcessor":
        """
        Load PnP from file.

        Args:
            path: PnP file path
            config: Column mapping

        Returns:
            Self for method chaining
        """
        self._pnp_df = read_file(path, first_row=config.first_row)
        self._pnp_config = config
        return self

    def set_dataframes(
        self,
        bom_df: pd.DataFrame,
        pnp_df: pd.DataFrame,
        bom_config: ColumnConfig,
        pnp_config: ColumnConfig,
    ) -> "SMTDataProcessor":
        """
        Set BOM/PnP frames directly (skip file IO).

        Args:
            bom_df: BOM table
            pnp_df: PnP table
            bom_config: BOM column mapping
            pnp_config: PnP column mapping

        Returns:
            Self for method chaining
        """
        self._bom_df = bom_df
        self._pnp_df = pnp_df
        self._bom_config = bom_config
        self._pnp_config = pnp_config
        return self

    # --------------------------------------------------------------------------
    # Getters
    # --------------------------------------------------------------------------

    @property
    def bom_df(self) -> Optional[pd.DataFrame]:
        return self._bom_df

    @property
    def pnp_df(self) -> Optional[pd.DataFrame]:
        return self._pnp_df

    @property
    def bom_columns(self) -> list[str]:
        """Return BOM column names."""
        if self._bom_df is None:
            return []
        return list(self._bom_df.columns)

    @property
    def pnp_columns(self) -> list[str]:
        """Return PnP column names."""
        if self._pnp_df is None:
            return []
        return list(self._pnp_df.columns)

    def find_column_index(
        self, df: pd.DataFrame, col_identifier: str, has_header: bool = True
    ) -> int:
        """
        Resolve a column index by header name or numeric index.

        Args:
            df: Table to search
            col_identifier: Column name (str) or index (int)
            has_header: Whether the table has a header row

        Returns:
            Column index (0-based)

        Raises:
            SMTColumnNotFoundError: Column not found
        """
        # Allow "_skip_" to mean "optional - skip this check"
        if col_identifier == "_skip_" or col_identifier is None:
            return -1  # Return -1 to indicate "skip"

        if col_identifier == "?" or col_identifier == "":
            raise SMTColumnNotFoundError(f"Column not specified: {col_identifier}")

        # Numeric identifier: treat as column index
        if isinstance(col_identifier, int):
            return col_identifier

        if isinstance(col_identifier, str):
            cols = [str(c).strip() if c is not None else "" for c in df.columns]
            col_upper = str(col_identifier).strip().upper()
            for i, c in enumerate(cols):
                if c.upper() == col_upper:
                    return i
            # Positional only if no header has this name ("2" must not skip column "2").
            try:
                idx = int(col_identifier)
                if 0 <= idx < len(df.columns):
                    return idx
            except ValueError:
                pass

        raise SMTColumnNotFoundError(
            f"Column '{col_identifier}' not found in DataFrame"
        )

    # --------------------------------------------------------------------------
    # Cross-Check
    # --------------------------------------------------------------------------

    def cross_check(self) -> pd.DataFrame:
        """
        Cross-check BOM vs PnP.

        Returns:
            DataFrame of findings:
            - Designator, IssueType, BOM_Value, PnP_Value,
            - Footprint, Coord_X, Coord_Y, Severity
        """
        if self._bom_df is None:
            raise SMTEmptyDataError(
                "BOM not loaded. Call load_bom() or set_dataframes() first."
            )
        if self._pnp_df is None:
            raise SMTEmptyDataError(
                "PnP not loaded. Call load_pnp() or set_dataframes() first."
            )

        self.config.emit_progress("Cross-check: resolving column mapping...", "info")
        results: list[CrossCheckResult] = []

        # Resolve column indices
        bom_config = self._bom_config or ColumnConfig()
        pnp_config = self._pnp_config or ColumnConfig()

        try:
            bom_designator_idx = self.find_column_index(
                self._bom_df, bom_config.designator, bom_config.has_header
            )
            bom_comment_idx = self.find_column_index(
                self._bom_df, bom_config.comment, bom_config.has_header
            )
        except SMTColumnNotFoundError as e:
            raise SMTColumnNotFoundError(f"BOM configuration error: {e}")

        try:
            pnp_designator_idx = self.find_column_index(
                self._pnp_df, pnp_config.designator, pnp_config.has_header
            )
            pnp_comment_idx = self.find_column_index(
                self._pnp_df, pnp_config.comment, pnp_config.has_header
            )
        except SMTColumnNotFoundError as e:
            raise SMTColumnNotFoundError(f"PnP configuration error: {e}")

        # Extract series
        self.config.emit_progress("Cross-check: reading BOM and PnP parts...", "info")
        bom_parts = self._extract_bom_parts(bom_designator_idx, bom_comment_idx)
        pnp_parts = self._extract_pnp_parts(
            pnp_designator_idx, pnp_comment_idx, pnp_config
        )
        self.config.emit_progress(
            f"Cross-check: {len(bom_parts)} BOM designators, {len(pnp_parts)} PnP rows",
            "info",
        )
        # Duplicate designators in PnP used to be overwritten in the dict above,
        # so cross-check reported "PnP is good" while Merge kept both rows.
        for ref, count in sorted(Counter(self._last_pnp_duplicate_refs).items()):
            results.append(
                CrossCheckResult(
                    designator=ref,
                    issue_type="duplicate_ref",
                    pnp_value=f"{count + 1} PnP rows",
                    severity="critical",
                )
            )

        # 1. BOM refs absent from PnP (parts the line will not place)
        for designator, bom_comment in bom_parts.items():
            if designator and designator not in pnp_parts:
                results.append(
                    CrossCheckResult(
                        designator=designator,
                        issue_type="missing_in_pnp",
                        bom_value=bom_comment,
                        pnp_value=None,
                        severity="critical",
                    )
                )

        # 2. PnP refs missing from BOM (extra placements; often unused / DNP)
        for designator, pnp_data in pnp_parts.items():
            if designator and designator not in bom_parts:
                pnp_comment = pnp_data[0] if pnp_data else None
                results.append(
                    CrossCheckResult(
                        designator=designator,
                        issue_type="missing_in_bom",
                        bom_value=None,
                        pnp_value=pnp_comment,
                        severity="warning",
                    )
                )

        # 3. Comment / value mismatch
        for designator in bom_parts:
            if designator in pnp_parts:
                bom_val = bom_parts[designator]
                pnp_val = pnp_parts[designator][0] if pnp_parts[designator] else None

                if self.config.normalize_comments:
                    bom_val = _normalize_comment(bom_val)
                    pnp_val = _normalize_comment(pnp_val)

                if bom_val != pnp_val:
                    footprint = (
                        pnp_parts[designator][1]
                        if len(pnp_parts[designator]) > 1
                        else None
                    )
                    cx = (
                        pnp_parts[designator][2]
                        if len(pnp_parts[designator]) > 2
                        else None
                    )
                    cy = (
                        pnp_parts[designator][3]
                        if len(pnp_parts[designator]) > 3
                        else None
                    )
                    results.append(
                        CrossCheckResult(
                            designator=designator,
                            issue_type="mismatch",
                            bom_value=bom_val,
                            pnp_value=pnp_val,
                            footprint=footprint,
                            coord_x=cx,
                            coord_y=cy,
                            severity="warning",
                        )
                    )

        # 3b. Custom columns (opt-in): Custom 1 on the BOM vs Custom 1 on the PnP
        if self.config.compare_custom:
            bom_custom_cfg = list(bom_config.custom)
            pnp_custom_cfg = list(pnp_config.custom)
            pnp_custom_names = {name for name, _col in pnp_custom_cfg}
            shared_custom = [
                name for name, _col in bom_custom_cfg if name in pnp_custom_names
            ]
            if shared_custom and bom_designator_idx >= 0 and pnp_designator_idx >= 0:
                self.config.emit_progress(
                    "Cross-check: comparing Custom columns "
                    f"({', '.join(shared_custom)})...",
                    "info",
                )
                bom_custom = custom_values_by_ref(
                    self._bom_df,
                    self._bom_df.columns[bom_designator_idx],
                    bom_custom_cfg,
                    log_prefix="Cross-check custom (BOM)",
                )
                pnp_custom = custom_values_by_ref(
                    self._pnp_df,
                    self._pnp_df.columns[pnp_designator_idx],
                    pnp_custom_cfg,
                    log_prefix="Cross-check custom (PnP)",
                )
                for designator, bom_values in bom_custom.items():
                    pnp_values = pnp_custom.get(designator)
                    if pnp_values is None:
                        continue
                    for name in shared_custom:
                        bom_code = bom_values.get(name, "")
                        pnp_code = pnp_values.get(name, "")
                        if bom_code == pnp_code:
                            continue
                        results.append(
                            CrossCheckResult(
                                designator=designator,
                                issue_type="custom_mismatch",
                                bom_value=bom_code,
                                pnp_value=pnp_code,
                                severity="warning",
                            )
                        )

        # 4. Duplicate placements (same XY on the **same** layer when Layer is mapped)
        self.config.emit_progress(
            "Cross-check: duplicate exact coordinates (same X/Y, same layer)...", "info"
        )
        coord_map: dict[tuple, list[str]] = {}
        for designator, pnp_data in pnp_parts.items():
            coord = _parse_placement_xy(pnp_data)
            if coord is None:
                continue
            layer_key = ""
            if len(pnp_data) > 4 and pnp_data[4] is not None:
                layer_key = str(pnp_data[4]).strip().upper()
            loc_key = (layer_key, coord[0], coord[1])
            if loc_key not in coord_map:
                coord_map[loc_key] = []
            coord_map[loc_key].append(designator)

        dup_pairs = 0
        for loc_key, parts in coord_map.items():
            if len(parts) <= 1:
                continue
            layer_k, cx, cy = loc_key
            layer_disp = layer_k if layer_k else "(layer not mapped)"
            for i in range(len(parts)):
                for j in range(i + 1, len(parts)):
                    dup_pairs += 1
                    results.append(
                        CrossCheckResult(
                            designator=f"{parts[i]}<->{parts[j]}",
                            issue_type="duplicate_coord",
                            pnp_value=f"({cx}, {cy}) layer={layer_disp}",
                            severity="critical",
                        )
                    )
        if dup_pairs:
            self.config.emit_progress(
                f"Duplicate exact coordinates: {dup_pairs} pair(s)", "info"
            )

        # 5. Overlapping (close centers); optional O(n²) when check_overlap is enabled
        if self.config.check_overlap and self.config.min_distance_mm > 0:
            n = len(pnp_parts)
            self.config.emit_progress(
                f"Overlap check: same-layer pairs with center distance < {self.config.min_distance_mm} mm "
                f"({n} placements — O(n²), can be slow on dense boards)",
                "info",
            )
            conflicts = _check_overlapping(
                pnp_parts, self.config.min_distance_mm, self.config.overlap_xy_are_mm
            )
            self.config.emit_progress(
                f"Overlap: {len(conflicts)} pair(s) within threshold", "info"
            )
            for part1, part2, dist in conflicts:
                results.append(
                    CrossCheckResult(
                        designator=f"{part1} <--> {part2}",
                        issue_type="overlapping",
                        pnp_value=f"{dist}mm",
                        severity="info",
                    )
                )
        else:
            self.config.emit_progress(
                "Overlap check: off (faster; enable Overlap on Merge if needed)", "info"
            )

        self.config.emit_progress("Cross-check: building result table...", "info")
        # Build results DataFrame
        return self._results_to_dataframe(results)

    def _extract_bom_parts(
        self, designator_idx: int, comment_idx: int
    ) -> dict[str, str]:
        """Collect BOM rows for compare."""
        parts = {}

        # Skip if designator_idx is -1
        if designator_idx < 0:
            return parts

        cols = list(self._bom_df.columns)

        for _, row in self._bom_df.iterrows():
            designator_col = (
                cols[designator_idx] if designator_idx < len(cols) else None
            )
            comment_col = (
                cols[comment_idx]
                if comment_idx >= 0 and comment_idx < len(cols)
                else None
            )

            if designator_col is None or pd.isna(row[designator_col]):
                continue

            designators, warnings = normalize_designators(str(row[designator_col]))
            self.last_designator_warnings.extend(warnings)
            comment = (
                str(row[comment_col])
                if comment_col and not pd.isna(row[comment_col])
                else ""
            )

            for d in designators:
                key = designator_key(d)
                if key:
                    parts[key] = comment

        return parts

    def _extract_pnp_parts(
        self, designator_idx: int, comment_idx: int, config: ColumnConfig
    ) -> dict[str, tuple]:
        """Collect PnP rows for compare."""
        parts = {}
        self._last_pnp_duplicate_refs: list[str] = []

        # Skip if designator_idx is -1
        if designator_idx < 0:
            return parts

        cols = list(self._pnp_df.columns)

        # Optional extra columns
        coord_x_col = coord_y_col = footprint_col = layer_col = None
        for c in cols:
            c_upper = str(c).strip().upper()
            if (
                config.coord_x not in ("?", "_skip_", None)
                and c_upper == str(config.coord_x).strip().upper()
            ):
                coord_x_col = c
            if (
                config.coord_y not in ("?", "_skip_", None)
                and c_upper == str(config.coord_y).strip().upper()
            ):
                coord_y_col = c
            if (
                config.footprint not in ("?", "_skip_", None)
                and c_upper == str(config.footprint).strip().upper()
            ):
                footprint_col = c
            if (
                config.layer not in ("?", "_skip_", None)
                and c_upper == str(config.layer).strip().upper()
            ):
                layer_col = c

        for _, row in self._pnp_df.iterrows():
            designator_col = (
                cols[designator_idx] if designator_idx < len(cols) else None
            )
            comment_col = (
                cols[comment_idx]
                if comment_idx >= 0 and comment_idx < len(cols)
                else None
            )

            if designator_col is None or pd.isna(row[designator_col]):
                continue

            designators, warnings = normalize_designators(str(row[designator_col]))
            self.last_designator_warnings.extend(warnings)
            comment = (
                str(row[comment_col])
                if comment_col and not pd.isna(row[comment_col])
                else ""
            )

            # Coordinates
            coord_x = coord_y = None
            if coord_x_col and not pd.isna(row[coord_x_col]):
                coord_x = coord_cell_float_for_math(row[coord_x_col])
            if coord_y_col and not pd.isna(row[coord_y_col]):
                coord_y = coord_cell_float_for_math(row[coord_y_col])

            # Footprint
            footprint = None
            if footprint_col and not pd.isna(row[footprint_col]):
                footprint = str(row[footprint_col])

            layer = None
            if layer_col and not pd.isna(row[layer_col]):
                layer = str(row[layer_col])

            for d in designators:
                key = designator_key(d)
                if not key:
                    continue
                if key in parts:
                    self._last_pnp_duplicate_refs.append(key)
                    continue
                parts[key] = (comment, footprint, coord_x, coord_y, layer)

        return parts

    def _results_to_dataframe(self, results: list[CrossCheckResult]) -> pd.DataFrame:
        """Convert issue list to DataFrame."""
        if not results:
            return pd.DataFrame(
                columns=[
                    "Designator",
                    "IssueType",
                    "BOM_Value",
                    "PnP_Value",
                    "Footprint",
                    "Coord_X",
                    "Coord_Y",
                    "Severity",
                ]
            )

        data = []
        for r in results:
            data.append(
                {
                    "Designator": r.designator,
                    "IssueType": r.issue_type,
                    "BOM_Value": r.bom_value if r.bom_value else "",
                    "PnP_Value": r.pnp_value if r.pnp_value else "",
                    "Footprint": r.footprint if r.footprint else "",
                    "Coord_X": r.coord_x if r.coord_x is not None else "",
                    "Coord_Y": r.coord_y if r.coord_y is not None else "",
                    "Severity": r.severity,
                }
            )

        return pd.DataFrame(data)

    # --------------------------------------------------------------------------
    # Merge
    # --------------------------------------------------------------------------

    def merge_bom_pnp(self, include_dnp: bool = True) -> pd.DataFrame:
        """
        Merge BOM and PnP into one placement table.

        Args:
            include_dnp: Keep placements marked DNP

        Returns:
            DataFrame columns: Ref, Value, Footprint, X, Y, Rotation, Layer
        """
        if self._bom_df is None or self._pnp_df is None:
            raise SMTEmptyDataError("Both BOM and PnP must be loaded")

        bom_config = self._bom_config or ColumnConfig()
        pnp_config = self._pnp_config or ColumnConfig()

        # Resolved column names
        bom_cols = list(self._bom_df.columns)
        pnp_cols = list(self._pnp_df.columns)

        bom_designator_col = bom_comment_col = None
        for c in bom_cols:
            c_upper = str(c).strip().upper()
            if (
                bom_config.designator != "?"
                and c_upper == str(bom_config.designator).strip().upper()
            ):
                bom_designator_col = c
            if (
                bom_config.comment != "?"
                and c_upper == str(bom_config.comment).strip().upper()
            ):
                bom_comment_col = c

        pnp_designator_col = pnp_comment_col = None
        for c in pnp_cols:
            c_upper = str(c).strip().upper()
            if (
                pnp_config.designator != "?"
                and c_upper == str(pnp_config.designator).strip().upper()
            ):
                pnp_designator_col = c
            if (
                pnp_config.comment != "?"
                and c_upper == str(pnp_config.comment).strip().upper()
            ):
                pnp_comment_col = c

        # Extra PnP columns
        pnp_x_col = pnp_y_col = pnp_rot_col = pnp_layer_col = pnp_fp_col = None
        for c in pnp_cols:
            c_upper = str(c).strip().upper()
            if (
                pnp_config.coord_x != "?"
                and c_upper == str(pnp_config.coord_x).strip().upper()
            ):
                pnp_x_col = c
            if (
                pnp_config.coord_y != "?"
                and c_upper == str(pnp_config.coord_y).strip().upper()
            ):
                pnp_y_col = c
            if (
                pnp_config.rotation != "?"
                and c_upper == str(pnp_config.rotation).strip().upper()
            ):
                pnp_rot_col = c
            if (
                pnp_config.layer != "?"
                and c_upper == str(pnp_config.layer).strip().upper()
            ):
                pnp_layer_col = c
            if (
                pnp_config.footprint != "?"
                and c_upper == str(pnp_config.footprint).strip().upper()
            ):
                pnp_fp_col = c

        def _ref_key(value: object) -> str:
            return str(value).strip().upper()

        # Map BOM designator -> comment
        bom_map = {}
        for _, row in self._bom_df.iterrows():
            if bom_designator_col is None or pd.isna(row[bom_designator_col]):
                continue
            designators, warnings = normalize_designators(str(row[bom_designator_col]))
            self.last_designator_warnings.extend(warnings)
            comment = (
                str(row[bom_comment_col])
                if bom_comment_col and not pd.isna(row[bom_comment_col])
                else ""
            )
            for d in designators:
                bom_map[_ref_key(d)] = comment

        # Custom (pass-through) columns: BOM names first, then PnP-only names.
        # A name present on both sides is a single merged column and the BOM
        # value wins for designators the BOM knows; PnP is only the fallback for
        # placements the BOM does not list.
        bom_custom_columns = list(bom_config.custom)
        pnp_custom_columns = list(pnp_config.custom)
        bom_custom_names = [name for name, _col in bom_custom_columns]
        output_custom = list(bom_custom_names)
        output_custom.extend(
            name for name, _col in pnp_custom_columns if name not in bom_custom_names
        )
        bom_custom_by_ref = custom_values_by_ref(
            self._bom_df,
            bom_designator_col,
            bom_custom_columns,
            log_prefix="Merge custom",
        )
        pnp_cols_by_str = {str(c): c for c in pnp_cols}
        pnp_custom_present = []
        for name, col in pnp_custom_columns:
            actual = col if col in pnp_cols else pnp_cols_by_str.get(str(col))
            if actual is not None:
                pnp_custom_present.append((name, actual))

        # Build merged frame
        merged = []
        # "Not in BOM" and "marked DNP" are different facts: the first means
        # the source data has a gap, the second is an intentional exclusion.
        # They must not be lumped into one silent drop, so count them apart and
        # report both (see last_merge_not_in_bom_refs / last_merge_dnp_refs).
        not_in_bom: list[str] = []
        dnp_refs: list[str] = []

        for _, row in self._pnp_df.iterrows():
            if pnp_designator_col is None or pd.isna(row[pnp_designator_col]):
                continue

            ref = str(row[pnp_designator_col]).strip()
            if not ref:
                continue
            ref_key = _ref_key(ref)
            in_bom = ref_key in bom_map

            if not in_bom:
                not_in_bom.append(ref)
            # Delete DNP in merge means "only keep placements found in BOM".
            if not include_dnp and not in_bom:
                continue

            # Value from BOM or PnP
            value = bom_map.get(ref_key, "")
            if not value:
                value = (
                    str(row[pnp_comment_col])
                    if pnp_comment_col and not pd.isna(row[pnp_comment_col])
                    else ""
                )

            # Skip DNP
            if not include_dnp and str(value).strip().upper() in [
                "DNP",
                "DNP_FROM_BOM",
            ]:
                dnp_refs.append(ref)
                continue

            # Coordinates — same magnitude as source (only trailing mil/mm stripped during parse).
            x = (
                merge_coordinate_cell(row[pnp_x_col])
                if pnp_x_col and not pd.isna(row[pnp_x_col])
                else np.nan
            )
            y = (
                merge_coordinate_cell(row[pnp_y_col])
                if pnp_y_col and not pd.isna(row[pnp_y_col])
                else np.nan
            )

            # Rotation
            rotation = ""
            if pnp_rot_col and not pd.isna(row[pnp_rot_col]):
                rotation = str(row[pnp_rot_col])

            # Layer
            layer = "Top"
            if pnp_layer_col and not pd.isna(row[pnp_layer_col]):
                layer = str(row[pnp_layer_col])

            # Footprint
            footprint = ""
            if pnp_fp_col and not pd.isna(row[pnp_fp_col]):
                footprint = str(row[pnp_fp_col])

            merged.append(
                {
                    "Ref": ref,
                    "Value": value,
                    "Footprint": footprint,
                    "X": x,
                    "Y": y,
                    "Rotation": rotation,
                    "Layer": layer,
                    **_custom_row_values(
                        ref_key,
                        bom_custom_by_ref,
                        bom_custom_names,
                        pnp_custom_present,
                        row,
                        output_custom,
                    ),
                }
            )

        self.last_merge_not_in_bom_refs = not_in_bom
        self.last_merge_dnp_refs = dnp_refs

        if not_in_bom:
            logger.warning(
                "Merge dropped %d placement(s) that are not in the BOM "
                "(missing BOM rows, not DNP): %s",
                len(not_in_bom),
                ", ".join(not_in_bom[:10]) + ("..." if len(not_in_bom) > 10 else ""),
            )
        if dnp_refs:
            logger.info("Merge dropped %d DNP placement(s).", len(dnp_refs))

        return pd.DataFrame(merged)

    def export_csv(self, df: pd.DataFrame, path: str) -> None:
        """Export DataFrame to CSV text."""
        df.to_csv(path, index=False, encoding="utf-8")

    def export_excel(self, df: pd.DataFrame, path: str) -> None:
        """Export DataFrame to Excel."""
        df.to_excel(path, index=False, engine="openpyxl")


# ==============================================================================
# Helper Functions
# ==============================================================================


def normalize_designators(designator_string: str) -> tuple[list[str], list[str]]:
    """
    Normalize designator string by splitting and fixing common formatting errors.

    Handles common BOM/PnP file errors:
    - Missing commas (sticky designators): "C29C30" → ["C29", "C30"]
    - Spaces instead of commas: "C72 C83" → ["C72", "C83"]
    - Mixed separators: "C1,C2 C3" → ["C1", "C2", "C3"]

    Designators are NOT validated for format — any non-empty token is kept.

    Args:
        designator_string: Raw designator string from BOM/PnP file

    Returns:
        Tuple of (normalized_designators, warnings):
        - normalized_designators: List of designators in original order
        - warnings: List of warning messages for fixed issues

    Example:
        >>> normalize_designators("C25,C27,C29C30,C32")
        (["C25", "C27", "C29", "C30", "C32"], ["Split sticky designator: C29C30 → C29, C30"])
    """
    if not designator_string or not designator_string.strip():
        return [], []

    warnings = []
    result = []

    # Check if string uses spaces as separators (not just at boundaries).
    # Pattern: designator-like tokens separated by spaces (e.g., "C72 C83").
    space_separator_pattern = re.compile(r"([A-Z]+\d+)\s+([A-Z]+\d+)", re.IGNORECASE)
    if space_separator_pattern.search(designator_string):
        warnings.append(f"Spaces used as separators: {designator_string}")

    # Split by commas, semicolons, and whitespace
    tokens = re.split(r"[,;\s]+", designator_string.strip())
    tokens = [t.strip() for t in tokens if t.strip()]

    for token in tokens:
        # Designator range: C1-C3 / R10-R12 (optional repeated prefix on the
        # end: C1-3). Expand ascending; anything else stays a literal token.
        rm = re.fullmatch(
            r"([A-Za-z]+)(\d+)[-\u2010-\u2015\u2212](?:([A-Za-z]+))?(\d+)",
            token,
        )
        if rm:
            p1, n1, p2, n2 = rm.groups()
            if p2 is None or p2.upper() == p1.upper():
                lo, hi = int(n1), int(n2)
                if 0 <= hi - lo <= 1000 and hi >= lo:
                    width = len(n1) if n1.startswith("0") else 0
                    expanded = [
                        f"{p1.upper()}{str(i).zfill(width) if width else i}"
                        for i in range(lo, hi + 1)
                    ]
                    expanded = [e.upper() for e in expanded]
                    warnings.append(
                        f"Expanded designator range: {token} → {', '.join(expanded)}"
                    )
                    result.extend(expanded)
                    continue

        # Split sticky designators by detecting digit-to-letter boundaries only
        # when the letters start another designator (letters followed by a
        # digit). A trailing letter run is a multi-unit suffix, not a new
        # designator: "U1A"/"J1A" must stay intact while "C29C30" splits.
        # Lowercase input uses the same rule: "c29c30" → ["C29", "C30"].
        parts = re.split(r"(?<=\d)(?=[A-Z]{1,4}\d)", token, flags=re.IGNORECASE)

        if len(parts) == 1:
            # Single designator, no splitting needed
            result.append(parts[0].strip().upper())
        else:
            # Multiple designators stuck together
            normalized_parts = [p.strip().upper() for p in parts if p.strip()]
            if len(normalized_parts) > 1:
                warnings.append(
                    f"Split sticky designator: {token} → {', '.join(normalized_parts)}"
                )
            result.extend(normalized_parts)

    return result, warnings


def designator_key(value: object) -> str:
    """Normalize a refdes for BOM/PnP join (same as merge)."""
    if value is None:
        return ""
    try:
        if pd.isna(value):
            return ""
    except (TypeError, ValueError):
        pass
    return str(value).strip().upper()


def custom_values_by_ref(
    df: pd.DataFrame,
    designator_col: object,
    custom: Sequence[tuple[str, str]],
    *,
    log_prefix: str = "Custom columns",
) -> dict[str, dict[str, str]]:
    """``ref -> {output_name: exact cell text}`` for the mapped Custom columns.

    Values are copied with :func:`custom_cell_text`, so they keep their leading
    zeros, spaces and letter case. Rows sharing one designator are a data error
    when their codes differ; the later row wins (same as the BOM comment) and the
    conflict is logged instead of silently dropping either code.
    """
    out: dict[str, dict[str, str]] = {}
    if not custom or designator_col is None:
        return out
    columns = list(df.columns)
    by_str = {str(c): c for c in columns}
    present = []
    for name, col in custom:
        actual = col if col in columns else by_str.get(str(col))
        if actual is not None:
            present.append((name, actual))
    if not present:
        return out
    for _, row in df.iterrows():
        raw_ref = row[designator_col]
        if pd.isna(raw_ref):
            continue
        designators, _warnings = normalize_designators(str(raw_ref))
        values = {name: custom_cell_text(row[col]) for name, col in present}
        for d in designators:
            key = designator_key(d)
            if not key:
                continue
            previous = out.get(key)
            if previous is not None and previous != values:
                logger.warning(
                    "%s: designator %s repeats with different values "
                    "(%s -> %s); the last row wins",
                    log_prefix,
                    key,
                    previous,
                    values,
                )
            out[key] = values
    return out


def _custom_row_values(
    ref_key: str,
    bom_custom_by_ref: dict[str, dict[str, str]],
    bom_custom_names: Sequence[str],
    pnp_custom_present: Sequence[tuple[str, str]],
    pnp_row: pd.Series,
    output_names: Sequence[str],
) -> dict[str, str]:
    """Custom cells for one merged placement.

    Names mapped on the BOM take the BOM value whenever the BOM lists the
    designator (``BOM wins``); PnP is only the fallback for placements the BOM
    does not carry. PnP-only names always come from the PnP row.
    """
    bom_names = set(bom_custom_names)
    in_bom = ref_key in bom_custom_by_ref
    bom_values = bom_custom_by_ref.get(ref_key, {})
    values: dict[str, str] = {}
    for name in output_names:
        if name in bom_names and in_bom:
            values[name] = bom_values.get(name, "")
            continue
        values[name] = ""
        for pnp_name, pnp_col in pnp_custom_present:
            if pnp_name == name:
                values[name] = custom_cell_text(pnp_row[pnp_col])
                break
    return values


def _normalize_comment(comment: str) -> str:
    """
    Normalize comment text for comparison.
    Truncate after first comma or pipe.
    """
    if not comment:
        return ""
    comment = str(comment).strip()
    # Cut at first comma or vertical bar
    if "," in comment:
        comment = comment.split(",")[0]
    if "|" in comment:
        comment = comment.split("|")[0]
    return comment.strip()


def _check_overlapping(
    pnp_parts: dict, min_distance_mm: float, overlap_xy_are_mm: bool
) -> list[tuple]:
    """
    Pairwise center distances below ``min_distance_mm`` (always interpreted as millimeters).

    Each unordered pair yields at most one ``(first, second, distance)`` record.
    Pairs are visited in PnP insertion order — the outer part comes from the
    earlier position, the inner one from the later — and records keep that visit
    order, so a record reads the same way as it did before the de-duplication fix.

    ``overlap_xy_are_mm``: True when raw PnP X/Y are already mm; False when they are mils
    (converted with ×0.0254 **only** for this distance comparison — stored data unchanged).
    """
    import math

    def raw_xy_to_mm(xv: object, yv: object) -> Optional[Tuple[float, float]]:
        if xv is None or yv is None:
            return None
        try:
            fx = float(xv)
            fy = float(yv)
        except (TypeError, ValueError):
            return None
        if not overlap_xy_are_mm:
            fx *= 0.0254
            fy *= 0.0254
        return (fx, fy)

    conflicts = []
    decoded_coords: dict[str, Tuple[float, float]] = {}
    seen_pairs: set[tuple] = set()

    # Snapshot: the dict must not change under us, and ``.get()`` on every inner
    # step was the other half of the old O(n^3) cost.
    items = list(pnp_parts.items())
    for index_a, (key_a, pnp_data_a) in enumerate(items):
        for index_b in range(index_a + 1, len(items)):
            key_b, pnp_data_b = items[index_b]
            pair = (key_a, key_b)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)

            layer_a = pnp_data_a[4] if len(pnp_data_a) > 4 else None
            layer_b = pnp_data_b[4] if len(pnp_data_b) > 4 else None
            if layer_a is not None and layer_b is not None:
                if str(layer_a).strip().upper() != str(layer_b).strip().upper():
                    continue

            coord_a = decoded_coords.get(key_a)
            if not coord_a and len(pnp_data_a) > 3 and pnp_data_a[2] is not None:
                mm = raw_xy_to_mm(pnp_data_a[2], pnp_data_a[3])
                if mm:
                    coord_a = mm
                    decoded_coords[key_a] = coord_a
                else:
                    continue

            coord_b = decoded_coords.get(key_b)
            if not coord_b and len(pnp_data_b) > 3 and pnp_data_b[2] is not None:
                mm = raw_xy_to_mm(pnp_data_b[2], pnp_data_b[3])
                if mm:
                    coord_b = mm
                    decoded_coords[key_b] = coord_b
                else:
                    continue

            if coord_a and coord_b:
                dist = math.hypot(coord_a[0] - coord_b[0], coord_a[1] - coord_b[1])
                if 0 < dist < min_distance_mm:
                    conflicts.append((key_a, key_b, dist))

    return conflicts


# ==============================================================================
# Quick Functions (for direct usage)
# ==============================================================================


def load_bom(path: str, **kwargs) -> pd.DataFrame:
    """Convenience: load BOM via read_file."""
    config = ColumnConfig(
        designator=kwargs.get("designator", "?"),
        comment=kwargs.get("comment", "?"),
        first_row=kwargs.get("first_row", 0),
        has_header=kwargs.get("has_header", True),
    )
    return read_file(path, first_row=config.first_row)


def load_pnp(path: str, **kwargs) -> pd.DataFrame:
    """Convenience: load PnP via read_file."""
    config = ColumnConfig(
        designator=kwargs.get("designator", "?"),
        comment=kwargs.get("comment", "?"),
        first_row=kwargs.get("first_row", 0),
        has_header=kwargs.get("has_header", True),
    )
    return read_file(path, first_row=config.first_row)
