"""Persisted CLI session: paths and mappings only (DataFrames stay in memory)."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

DEFAULT_SESSION_PATH = ".valvet-cli-session.json"


@dataclass
class CliSession:
    bom_path: str = ""
    pnp_path: str = ""
    bom_sep: str = "auto"
    pnp_sep: str = "auto"
    coord_unit_mm: bool = True
    bom_mappings: dict[str, str] = field(default_factory=dict)
    pnp_mappings: dict[str, str] = field(default_factory=dict)
    bom_state_path: str = ""
    pnp_state_path: str = ""
    merge_state_path: str = ""
    report_state_path: str = ""
    bom_df: pd.DataFrame | None = field(default=None, repr=False, compare=False)
    pnp_df: pd.DataFrame | None = field(default=None, repr=False, compare=False)
    merge_df: pd.DataFrame | None = field(default=None, repr=False, compare=False)
    report_df: pd.DataFrame | None = field(default=None, repr=False, compare=False)
    last_clean_preview: list[dict] | None = field(
        default=None, repr=False, compare=False
    )

    def to_json_dict(self) -> dict[str, Any]:
        return {
            "bom_path": self.bom_path,
            "pnp_path": self.pnp_path,
            "bom_sep": self.bom_sep,
            "pnp_sep": self.pnp_sep,
            "coord_unit_mm": self.coord_unit_mm,
            "bom_mappings": dict(self.bom_mappings),
            "pnp_mappings": dict(self.pnp_mappings),
            "bom_state": self.bom_state_path,
            "pnp_state": self.pnp_state_path,
            "merge_state": self.merge_state_path,
            "report_state": self.report_state_path,
        }

    @classmethod
    def from_json_dict(cls, data: dict[str, Any]) -> CliSession:
        return cls(
            bom_path=str(data.get("bom_path", "") or ""),
            pnp_path=str(data.get("pnp_path", "") or ""),
            bom_sep=str(data.get("bom_sep", "auto") or "auto"),
            pnp_sep=str(data.get("pnp_sep", "auto") or "auto"),
            coord_unit_mm=bool(data.get("coord_unit_mm", True)),
            bom_mappings=dict(data.get("bom_mappings") or {}),
            pnp_mappings=dict(data.get("pnp_mappings") or {}),
            bom_state_path=str(data.get("bom_state", "") or ""),
            pnp_state_path=str(data.get("pnp_state", "") or ""),
            merge_state_path=str(data.get("merge_state", "") or ""),
            report_state_path=str(data.get("report_state", "") or ""),
        )


def load_session_file(path: str | Path) -> CliSession:
    p = Path(path)
    if not p.is_file():
        return CliSession()
    raw = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return CliSession()
    return CliSession.from_json_dict(raw)


def save_session_file(session: CliSession, path: str | Path) -> None:
    """Save paths/mappings plus CSV sidecars for modified working tables.

    CLI invocations are separate processes: without sidecars, ``clean --apply``
    was lost before the next ``merge`` command (and merge/report results were
    lost between commands). ``load_session_file`` stays data-free; the CLI
    entry point attaches the sidecars.
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = session.to_json_dict()
    for key, attr, df in (
        ("bom_state", "bom_state_path", session.bom_df),
        ("pnp_state", "pnp_state_path", session.pnp_df),
        ("merge_state", "merge_state_path", session.merge_df),
        ("report_state", "report_state_path", session.report_df),
    ):
        side = p.with_name(f"{p.name}.{key}.csv")
        if isinstance(df, pd.DataFrame):
            df.to_csv(side, index=False, encoding="utf-8")
            setattr(session, attr, str(side))
            data[key] = str(side)
        else:
            data[key] = ""
    p.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
