# SPDX-License-Identifier: MIT
"""Build the VALVET Inno Setup installer from the PyInstaller onedir folder.

Prerequisite: ``pyinstaller valvet.spec`` (``dist/VALVET/VALVET.exe``) and
Inno Setup 6 (``ISCC.exe``; on Windows install with
``winget install --id JRSoftware.InnoSetup -e`` or ``choco install innosetup``).

From the repo root:

    python tools/build_installer.py
    python tools/build_installer.py --iscc "C:\\Program Files (x86)\\Inno Setup 6\\ISCC.exe"
    python tools/build_installer.py --dry-run

The portable ``VALVET-<version>-windows-x64.zip`` is still produced by the
release workflow; this script writes the separate
``VALVET-<version>-windows-x64-setup.exe`` in the repo root next to it.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SRC = _REPO_ROOT / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from tools import version as version_tool  # noqa: E402

from __version__ import VersionError, validate_version  # noqa: E402

ISS_PATH = _REPO_ROOT / "packaging" / "VALVET.iss"
DIST_DIR = _REPO_ROOT / "dist"
DEFAULT_SOURCE_DIR = DIST_DIR / "VALVET"
DEFAULT_OUTPUT_DIR = _REPO_ROOT


class InstallerBuildError(RuntimeError):
    """The installer cannot be built (missing input, ISCC, or compiler error)."""


def installer_filename(version: str) -> str:
    return f"VALVET-{validate_version(version)}-windows-x64-setup.exe"


def find_iscc(explicit: str | Path | None = None) -> Path:
    """Locate Inno Setup's command-line compiler (``ISCC.exe``)."""
    if explicit is not None:
        path = Path(explicit).expanduser()
        if path.is_file():
            return path
        raise InstallerBuildError(f"Inno Setup compiler not found: {path}")
    env_path = os.environ.get("VALVET_ISCC") or os.environ.get("INNO_SETUP_ISCC")
    if env_path:
        path = Path(env_path).expanduser()
        if path.is_file():
            return path
        raise InstallerBuildError(
            f"Inno Setup compiler from environment not found: {path}"
        )
    for name in ("ISCC.exe", "ISCC", "iscc"):
        found = shutil.which(name)
        if found:
            return Path(found)
    candidates: list[Path] = []
    for base_var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(base_var)
        if not base:
            continue
        root = Path(base)
        candidates.extend(
            [
                root / "Inno Setup 6" / "ISCC.exe",
                root / "Programs" / "Inno Setup 6" / "ISCC.exe",
                root / "Inno Setup 5" / "ISCC.exe",
            ]
        )
    for cand in candidates:
        if cand.is_file():
            return cand
    raise InstallerBuildError(
        "Inno Setup 6 (ISCC.exe) not found. Install it with "
        "'winget install --id JRSoftware.InnoSetup -e' (or choco install "
        "innosetup -y), or pass --iscc /path/to/ISCC.exe."
    )


def _relative_to_iss(path: Path) -> str:
    """Path for an Inno /D macro: relative to the .iss keeps spaces out of args."""
    target = Path(path).expanduser().resolve()
    try:
        rel = os.path.relpath(target, start=ISS_PATH.parent.resolve())
    except ValueError:
        return str(target)
    return rel


def _build_command(
    iscc: Path,
    version: str,
    *,
    source_dir: Path,
    output_dir: Path,
) -> list[str]:
    return [
        str(iscc),
        f"/DMyAppVersion={validate_version(version)}",
        f"/DMyAppSourceDir={_relative_to_iss(source_dir)}",
        f"/DMyAppOutputDir={_relative_to_iss(output_dir)}",
        str(ISS_PATH),
    ]


def build_installer(
    version: str | None = None,
    *,
    iscc_path: str | Path | None = None,
    source_dir: str | Path | None = None,
    output_dir: str | Path | None = None,
    dry_run: bool = False,
) -> Path:
    """Compile ``packaging/VALVET.iss`` and return the setup ``.exe`` path."""
    ver = validate_version(version or version_tool.current_version())
    source = Path(source_dir) if source_dir is not None else DEFAULT_SOURCE_DIR
    output = Path(output_dir) if output_dir is not None else DEFAULT_OUTPUT_DIR
    exe = source / "VALVET.exe"
    if not exe.is_file():
        raise InstallerBuildError(
            f"PyInstaller onedir build missing: {exe}. "
            "Run 'pyinstaller valvet.spec' first."
        )
    if not ISS_PATH.is_file():
        raise InstallerBuildError(f"Inno Setup script missing: {ISS_PATH}")
    iscc = find_iscc(iscc_path)
    setup_path = output.resolve() / installer_filename(ver)
    cmd = _build_command(iscc, ver, source_dir=source, output_dir=output)
    if dry_run:
        print(" ".join(cmd))
        print(setup_path)
        return setup_path
    output.mkdir(parents=True, exist_ok=True)
    try:
        result = subprocess.run(
            cmd,
            cwd=str(ISS_PATH.parent),
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise InstallerBuildError(f"Could not run ISCC: {exc}") from exc
    if result.returncode != 0:
        details = (result.stderr or result.stdout or "").strip()
        raise InstallerBuildError(
            f"Inno Setup failed (exit {result.returncode}): {details[-4000:]}"
        )
    if not setup_path.is_file() or setup_path.stat().st_size <= 0:
        raise InstallerBuildError(
            f"Inno Setup reported success but {setup_path} was not created"
        )
    print(setup_path)
    return setup_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iscc", help="Path to Inno Setup 6 ISCC.exe")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the ISCC command and expected installer path without building",
    )
    args = parser.parse_args(argv)
    try:
        build_installer(iscc_path=args.iscc, dry_run=args.dry_run)
    except (InstallerBuildError, VersionError) as exc:
        print(f"installer build error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
