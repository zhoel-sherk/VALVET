"""One-shot Hanwha UPD dump: whitelist tables → SQLite + optional MDB copy.

ODBC / mdbtools only during import. Preview lookups are SQLite-only.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import pandas as pd

import logger
import machine_library.hanwha_mdbtools as mdbtools
import machine_library.upd_geometry_load as upd_geom
import pcb_preview.upd_footprint_builder as upd_fp
from machine_library.hanwha_preview import attach_part_group_type
from pcb_preview.types import FootprintOutlineMM

ProgressFn = Callable[[int, str], None]

SQLITE_NAME = "vision.sqlite"
MDB_COPY_NAME = "library.mdb"
META_NAME = "meta.json"


def sqlite_path(cache_dir: Path) -> Path:
    return Path(cache_dir) / SQLITE_NAME


def mdb_copy_path(cache_dir: Path) -> Path:
    return Path(cache_dir) / MDB_COPY_NAME


def meta_path(cache_dir: Path) -> Path:
    return Path(cache_dir) / META_NAME


def file_sha256(path: Path, *, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def cache_is_fresh(source_mdb: str | Path, cache_dir: str | Path) -> bool:
    """True when the SQLite cache matches the source path/size/mtime/sha256 and
    contains a readable non-empty PART_Det table."""
    dest = Path(cache_dir)
    src = Path(source_mdb)
    sql_p = sqlite_path(dest)
    if not src.is_file() or not sql_p.is_file() or not meta_path(dest).is_file():
        return False
    try:
        meta = json.loads(meta_path(dest).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return False
    if str(src.resolve()) != str(meta.get("source_path") or ""):
        return False
    st = src.stat()
    try:
        stored_size = int(meta.get("source_size", -1))
    except (TypeError, ValueError):
        stored_size = -1
    if stored_size >= 0 and stored_size != st.st_size:
        return False
    stored_ns = meta.get("source_mtime_ns")
    if stored_ns is not None:
        try:
            if int(stored_ns) != st.st_mtime_ns:
                return False
        except (TypeError, ValueError):
            return False
    else:
        try:
            stored = float(meta.get("source_mtime") or 0)
        except (TypeError, ValueError):
            return False
        if abs(st.st_mtime - stored) >= 0.001:
            return False
    # Stored SHA-256 protects against mtime-preserving copies/restores and
    # same-size edits within one filesystem timestamp tick.
    stored_sha = str(meta.get("source_sha256") or "").strip().lower()
    if not stored_sha:
        return False
    try:
        if stored_sha != file_sha256(src):
            return False
    except OSError:
        return False
    # A partial/empty SQLite file must never look fresh (failed import/forced
    # reload crash). Check the required table exists and has rows.
    try:
        con = sqlite3.connect(f"file:{sql_p}?mode=ro", uri=True, timeout=2)
        try:
            row = con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='PART_Det'"
            ).fetchone()
            if row is None:
                return False
            if con.execute("SELECT 1 FROM PART_Det LIMIT 1").fetchone() is None:
                return False
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return False
    return True


def _progress(cb: ProgressFn | None, pct: int, msg: str) -> None:
    if cb is not None:
        cb(pct, msg)


def _read_mdb_table_odbc(
    odbc_conn: Any,
    table: str,
    columns: tuple[str, ...],
) -> pd.DataFrame | None:
    """Return a frame on success, or ``None`` when ODBC cannot read the table."""
    from machine_library.access_odbc import AccessOdbcError, fetch_named_columns

    try:
        df = fetch_named_columns(odbc_conn, table, columns)
    except AccessOdbcError as e:
        if table == "PART_Det":
            try:
                df = fetch_named_columns(odbc_conn, table, columns[:-1])
                df["VENDORID"] = 0
            except AccessOdbcError as e2:
                logger.warning(
                    "ODBC read of %s failed (%s); using mdbtools export",
                    table,
                    e2,
                )
                return None
        else:
            logger.warning(
                "ODBC read of %s failed (%s); using mdbtools export",
                table,
                e,
            )
            return None
    keep = [c for c in columns if c in df.columns]
    return df[keep] if keep else pd.DataFrame(columns=list(columns))


def _read_mdb_table(
    mdb_path: Path,
    table: str,
    columns: tuple[str, ...],
    odbc_conn: Any | None,
) -> pd.DataFrame:
    if odbc_conn is not None:
        df = _read_mdb_table_odbc(odbc_conn, table, columns)
        if df is not None:
            return df
    try:
        raw = mdbtools.export_table_csv(mdb_path, table)
    except mdbtools.HanwhaMdbToolsError:
        logger.exception(
            "Reading %s from %s failed via ODBC and mdbtools; aborting import "
            "instead of caching an empty table",
            table,
            mdb_path.name,
        )
        raise
    df = pd.read_csv(io.StringIO(raw))
    keep = [c for c in columns if c in df.columns]
    return df[keep] if keep else pd.DataFrame(columns=list(columns))


def _write_df_sqlite(conn: sqlite3.Connection, table: str, df: pd.DataFrame) -> None:
    safe = table.replace('"', "")
    conn.execute(f'DROP TABLE IF EXISTS "{safe}"')
    out = df.copy()
    out.columns = [str(c) for c in out.columns]
    out.to_sql(safe, conn, if_exists="replace", index=False)
    if "PROFILENAME" in out.columns:
        conn.execute(
            f'CREATE INDEX IF NOT EXISTS "idx_{safe}_PROFILENAME" ON "{safe}" (PROFILENAME)'
        )
    if table == "PARTGROUP_Map" and "UPDPARTGROUPID" in out.columns:
        conn.execute(
            f'CREATE INDEX IF NOT EXISTS "idx_{safe}_GID" ON "{safe}" (UPDPARTGROUPID)'
        )


def import_mdb_to_cache(
    source_mdb: str | Path,
    cache_dir: str | Path,
    *,
    progress: ProgressFn | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """
    Copy ``source_mdb`` → ``library.mdb`` and dump whitelist tables to ``vision.sqlite``.

    Returns meta dict written to ``meta.json``. Skip ODBC when the cache is fresh
    unless ``force`` (Reload / editor save).
    """
    src = Path(source_mdb)
    dest = Path(cache_dir)
    dest.mkdir(parents=True, exist_ok=True)
    if not src.is_file():
        raise mdbtools.HanwhaMdbToolsError(f"Not a file: {src}")
    if not force and cache_is_fresh(src, dest):
        _progress(progress, 100, "SQLite cache unchanged")
        try:
            return json.loads(meta_path(dest).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError):
            pass

    _progress(progress, 5, "Copying library.mdb…")
    copy = mdb_copy_path(dest)
    if src.resolve() != copy.resolve():
        shutil.copy2(src, copy)

    _progress(progress, 8, "Hashing source…")
    digest = file_sha256(src)
    st = src.stat()
    mtime = st.st_mtime

    spec: list[tuple[str, tuple[str, ...]]] = [
        ("PART_Det", upd_geom.PART_DET_DUMP_COLS)
    ]
    spec.extend(upd_geom.VISION_DUMP_TABLES.items())
    n_tables = len(spec)

    sql_path = sqlite_path(dest)
    tmp_sql = sql_path.with_name(sql_path.name + ".tmp")
    if tmp_sql.exists():
        tmp_sql.unlink()

    odbc_conn = None
    if sys.platform == "win32":
        from machine_library.access_odbc import AccessOdbcError, connect_mdb

        try:
            odbc_conn = connect_mdb(src, read_only=True)
        except AccessOdbcError as e:
            logger.warning(
                "ODBC connect failed (%s); using mdbtools for SQLite import from %s",
                e,
                src,
            )
            odbc_conn = None

    part_rows = 0
    sconn = sqlite3.connect(str(tmp_sql))
    try:
        for i, (table, cols) in enumerate(spec):
            pct = 10 + int(80 * (i / max(n_tables, 1)))
            _progress(progress, pct, f"Import {table} ({i + 1}/{n_tables})…")
            df = _read_mdb_table(src, table, cols, odbc_conn)
            if table == "PART_Det":
                part_rows = len(df)
            _write_df_sqlite(sconn, table, df)
        if part_rows <= 0:
            raise mdbtools.HanwhaMdbToolsError(
                "PART_Det imported 0 rows; refusing to cache an empty library"
            )
        sconn.commit()
    except Exception:
        sconn.close()
        if odbc_conn is not None:
            odbc_conn.close()
        try:
            tmp_sql.unlink()
        except OSError:
            pass
        raise
    else:
        sconn.close()
        if odbc_conn is not None:
            odbc_conn.close()

    # Publish the complete SQLite file atomically, then the meta describing it;
    # a crash/failure before this keeps the previous good cache intact.
    tmp_sql.replace(sql_path)

    meta = {
        "source_path": str(src.resolve()),
        "source_mtime": mtime,
        "source_mtime_ns": st.st_mtime_ns,
        "source_size": st.st_size,
        "source_sha256": digest,
        "imported_at": datetime.now(timezone.utc).isoformat(),
        "tables": [t for t, _ in spec],
    }
    meta_tmp = meta_path(dest).with_name(meta_path(dest).name + ".tmp")
    meta_tmp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    meta_tmp.replace(meta_path(dest))
    _progress(progress, 100, "SQLite cache ready")
    return meta


def load_preview_dataframe_from_sqlite(cache_dir: str | Path) -> pd.DataFrame:
    """Preview frame for the machine-library list, or an empty frame when unavailable.

    An empty frame here is the caller's "no cache / nothing to show" signal, so the
    return type stays ``DataFrame``; the *reason* is logged so a broken ``vision.sqlite``
    is not mistaken for a legitimately empty library.
    """
    path = sqlite_path(Path(cache_dir))
    if not path.is_file():
        logger.warning("Hanwha sqlite cache: no cache file at %s", path)
        return pd.DataFrame()
    conn = sqlite3.connect(str(path))
    try:
        parts = pd.read_sql_query("SELECT * FROM PART_Det", conn)
        try:
            profile = pd.read_sql_query(
                "SELECT PROFILENAME, UPDPARTGROUPID FROM PROFILE_Det", conn
            )
        except Exception:
            logger.error(
                "Hanwha sqlite cache: read failed for PROFILE_Det", exc_info=True
            )
            profile = pd.DataFrame(columns=["PROFILENAME", "UPDPARTGROUPID"])
        try:
            gmap = pd.read_sql_query(
                "SELECT UPDPARTGROUPID, UPDPARTGROUPNAME FROM PARTGROUP_Map", conn
            )
        except Exception:
            logger.error(
                "Hanwha sqlite cache: read failed for PARTGROUP_Map", exc_info=True
            )
            gmap = pd.DataFrame(columns=["UPDPARTGROUPID", "UPDPARTGROUPNAME"])
    finally:
        conn.close()
    return attach_part_group_type(parts, profile, gmap)


def _sqlite_table(
    conn: sqlite3.Connection,
    table: str,
    name: str,
    *,
    all_rows: bool = False,
) -> pd.DataFrame | None:
    """Rows for one profile, or ``None`` when the read failed (never an empty frame)."""
    safe = table.replace('"', "")
    try:
        if all_rows:
            return pd.read_sql_query(f'SELECT * FROM "{safe}"', conn)
        return pd.read_sql_query(
            f'SELECT * FROM "{safe}" WHERE PROFILENAME = ?',
            conn,
            params=(name,),
        )
    except Exception as exc:
        if _is_missing_table(exc):
            # The cache was dumped without this table (common: only tables the MDB
            # actually had are written). "Not dumped" is a legitimate empty state.
            return pd.DataFrame()
        # A locked / corrupt / schema-mismatched database must not read as "table
        # legitimately empty": callers built snapshots from zero-geometry tables and
        # emitted degenerate (size 0.0) outlines. Return None instead.
        logger.error(
            "Hanwha sqlite cache: read failed for table %s (profile %s, all_rows=%s)",
            table,
            name,
            all_rows,
            exc_info=True,
        )
        return None


def _is_missing_table(exc: BaseException) -> bool:
    """True when SQLite says the *table* is absent, as opposed to the DB being bad.

    pandas wraps ``sqlite3.OperationalError`` in ``DatabaseError``, so the message is
    searched across the whole ``__cause__`` chain rather than only the outer type.
    """
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if "no such table" in str(cur).lower():
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def load_profile_snapshot_from_sqlite(cache_dir: str | Path, profilename: str) -> Any:
    dest = Path(cache_dir)
    name = (profilename or "").strip()
    if not name or not sqlite_path(dest).is_file():
        return upd_fp.UpdProfileSnapshot(profilename="")
    conn = sqlite3.connect(str(sqlite_path(dest)))
    try:
        tables: dict[str, pd.DataFrame] = {}
        read_failures: list[str] = []
        for table in upd_geom.VISION_DUMP_TABLES:
            frame = _sqlite_table(
                conn, table, name, all_rows=(table == "PARTGROUP_Map")
            )
            if frame is None:
                read_failures.append(table)
                continue
            tables[table] = frame
        if read_failures:
            # Building a snapshot from the surviving tables would yield zero-size
            # geometry that looks like a valid (degenerate) footprint.
            logger.error(
                "Hanwha sqlite cache: refusing to build outline for profile %s; "
                "%d table(s) unreadable: %s",
                name,
                len(read_failures),
                ", ".join(read_failures[:10]),
            )
            return upd_fp.UpdProfileSnapshot(profilename=name)
        snap = upd_geom.snapshot_from_table_map(tables, name)
        parent = snap.parentprofile
        vt = snap.vision_type
        missing_ll = vt == 1 and snap.ll_whole is None
        missing_chip = vt == 3 and snap.chip_whole is None
        if (missing_ll or missing_chip) and parent and parent != name:
            return load_profile_snapshot_from_sqlite(dest, parent)
        return snap
    finally:
        conn.close()


def build_outline_from_sqlite(
    cache_dir: str | Path, profilename: str, *, partdesc: str = ""
) -> upd_fp.FootprintBuildResult:
    name = (profilename or "").strip()
    if not name:
        return upd_fp.FootprintBuildResult(
            outline=FootprintOutlineMM(source="none"),
            vision_type=0,
            partgroup_name="",
            partdesc=partdesc,
            size_x_mm=0.0,
            size_y_mm=0.0,
            size_z_mm=0.0,
            pin1_x_mm=0.0,
            pin1_y_mm=0.0,
            warnings=(),
            error="empty profile name",
        )
    snap = load_profile_snapshot_from_sqlite(cache_dir, name)
    if partdesc:
        snap.partdesc = partdesc
    return upd_fp.build_from_snapshot(snap)
