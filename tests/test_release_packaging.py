# SPDX-License-Identifier: MIT
"""Release packaging checks: portable zip + Inno Setup installer pipeline."""

from __future__ import annotations

import subprocess
import types
from pathlib import Path

import pytest
from tools import build_installer, version as version_tool

from __version__ import __version__

REPO_ROOT = Path(__file__).resolve().parents[1]
ISS_PATH = REPO_ROOT / "packaging" / "VALVET.iss"
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "release-windows.yml"


def test_inno_script_wraps_pyinstaller_onedir_with_expected_defaults() -> None:
    text = ISS_PATH.read_text(encoding="utf-8")
    for snippet in (
        "AppId={{8389B443-1C6D-4829-9D76-B0D6BB7A90B3}",
        "AppName={#MyAppName}",
        "AppVersion={#MyAppVersion}",
        "DefaultDirName={autopf}\\{#MyAppName}",
        "PrivilegesRequired=lowest",
        "ArchitecturesAllowed=x64compatible",
        "ArchitecturesInstallIn64BitMode=x64compatible",
        "MinVersion=10.0.17763",
        "OutputBaseFilename=VALVET-{#MyAppVersion}-windows-x64-setup",
        'Source: "{#MyAppSourceDir}\\*"; DestDir: "{app}"',
        "UninstallDisplayIcon={app}\\{#MyAppExeName}",
        "SetupIconFile=..\\img\\icon.ico",
        "LicenseFile=..\\LICENSE",
        'Filename: "{app}\\{#MyAppExeName}"',
    ):
        assert snippet in text, snippet
    assert '#define MyAppSourceDir "..\\dist\\VALVET"' in text
    assert '#define MyAppOutputDir ".."' in text


def test_installer_filename_matches_workflow_asset_name() -> None:
    assert (
        build_installer.installer_filename("0.5.5.3")
        == "VALVET-0.5.5.3-windows-x64-setup.exe"
    )
    workflow = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "VALVET-${VERSION}-windows-x64-setup.exe" in workflow
    assert "python tools/build_installer.py" in workflow
    assert "Smoke installed installer" in workflow
    assert "Attest installer provenance" in workflow
    assert (
        "VALVET-${{ steps.version.outputs.version }}-windows-x64-setup.exe" in workflow
    )
    assert 'gh release upload "${tag}" "${zip}" "${setup}" --clobber' in workflow
    assert 'gh release create "${tag}" "${zip}" "${setup}"' in workflow


def test_docs_reference_current_installer_and_portable_names() -> None:
    setup_name = f"VALVET-{__version__}-windows-x64-setup.exe"
    zip_name = f"VALVET-{__version__}-windows-x64.zip"
    for rel in ("README.md", "README.ru.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert setup_name in text, rel
        assert zip_name in text, rel
    winget_readme = (REPO_ROOT / "winget" / "README.md").read_text(encoding="utf-8")
    assert "InstallerType: inno" in winget_readme
    assert "winget validate --manifest winget\\0.5.5.3" in winget_readme
    assert "0.5.5.3" in winget_readme
    # The release workflow still derives the version from the single source.
    assert version_tool.WORKFLOW == WORKFLOW_PATH
    assert "python tools/version.py show" in WORKFLOW_PATH.read_text(encoding="utf-8")


def test_winget_0_5_5_3_manifests_use_1_28_and_inno_installer() -> None:
    """The committed Winget update targets the installable setup .exe."""
    import re

    folder = REPO_ROOT / "winget" / __version__
    version_yaml = folder / "ZhoelSherk.VALVET.yaml"
    installer_yaml = folder / "ZhoelSherk.VALVET.installer.yaml"
    locale_yaml = folder / "ZhoelSherk.VALVET.locale.en-US.yaml"
    for path in (version_yaml, installer_yaml, locale_yaml):
        assert path.is_file(), path

    version_text = version_yaml.read_text(encoding="utf-8")
    installer_text = installer_yaml.read_text(encoding="utf-8")
    locale_text = locale_yaml.read_text(encoding="utf-8")
    for text in (version_text, installer_text, locale_text):
        assert "ManifestVersion: 1.28.0" in text
        assert f"PackageVersion: {__version__}" in text
        assert "1.28.0.schema.json" in text

    assert "InstallerType: inno" in installer_text
    assert "Scope: user" in installer_text
    assert "Architecture: x64" in installer_text
    assert f"VALVET-{__version__}-windows-x64-setup.exe" in installer_text
    assert "NestedInstaller" not in installer_text
    assert "ArchiveBinariesDependOnPath" not in installer_text
    match = re.search(r"InstallerSha256: ([0-9A-Fa-f]{64})", installer_text)
    assert match, "installer manifest needs the published 64-hex SHA-256"
    assert (
        match.group(1).upper()
        == "71291A5F6E8A1933D55F4538ADAB65C947BDF41EBD65CA5A863961FDAFADCFD8"
    )

    assert "ShortDescription:" in locale_text
    assert "BETA" in locale_text and "ALPHA" not in locale_text
    assert f"releases/tag/v{__version__}" in locale_text
    assert "Inno Setup installer" in locale_text


def test_installer_command_uses_version_and_paths(tmp_path: Path) -> None:
    iscc = tmp_path / "ISCC.exe"
    iscc.write_bytes(b"MZ")
    source = tmp_path / "dist" / "VALVET"
    source.mkdir(parents=True)
    (source / "VALVET.exe").write_bytes(b"MZ")
    out = tmp_path / "out"
    cmd = build_installer._build_command(
        iscc, "0.5.5.3", source_dir=source, output_dir=out
    )
    assert cmd[0] == str(iscc)
    assert cmd[1] == "/DMyAppVersion=0.5.5.3"
    assert cmd[2].startswith("/DMyAppSourceDir=")
    assert cmd[3].startswith("/DMyAppOutputDir=")
    assert cmd[4] == str(ISS_PATH)


def test_build_installer_dry_run_and_validation(tmp_path: Path) -> None:
    source = tmp_path / "dist" / "VALVET"
    source.mkdir(parents=True)
    (source / "VALVET.exe").write_bytes(b"MZ")
    iscc = tmp_path / "ISCC.exe"
    iscc.write_bytes(b"MZ")
    output = tmp_path / "out"
    path = build_installer.build_installer(
        "0.5.5.3",
        iscc_path=iscc,
        source_dir=source,
        output_dir=output,
        dry_run=True,
    )
    assert path == output.resolve() / "VALVET-0.5.5.3-windows-x64-setup.exe"

    with pytest.raises(
        build_installer.InstallerBuildError, match="onedir build missing"
    ):
        build_installer.build_installer(
            "0.5.5.3",
            iscc_path=iscc,
            source_dir=tmp_path / "missing",
            output_dir=output,
            dry_run=True,
        )
    with pytest.raises(build_installer.InstallerBuildError, match="compiler not found"):
        build_installer.find_iscc(tmp_path / "missing-ISCC.exe")


def test_build_installer_invokes_iscc_and_returns_setup_exe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "dist" / "VALVET"
    source.mkdir(parents=True)
    (source / "VALVET.exe").write_bytes(b"MZ")
    iscc = tmp_path / "ISCC.exe"
    iscc.write_bytes(b"MZ")
    output = tmp_path / "out"
    expected = output.resolve() / "VALVET-0.5.5.3-windows-x64-setup.exe"
    calls: list[tuple[list[str], dict[str, object]]] = []

    def _fake_run(cmd, **kwargs):
        calls.append((list(cmd), dict(kwargs)))
        expected.parent.mkdir(parents=True, exist_ok=True)
        expected.write_bytes(b"MZsetup")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(build_installer.subprocess, "run", _fake_run)
    result = build_installer.build_installer(
        "0.5.5.3",
        iscc_path=iscc,
        source_dir=source,
        output_dir=output,
    )
    assert result == expected
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd[0] == str(iscc)
    assert "/DMyAppVersion=0.5.5.3" in cmd
    assert cmd[-1] == str(ISS_PATH)
    assert kwargs["cwd"] == str(ISS_PATH.parent)


def test_build_installer_reports_iscc_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "dist" / "VALVET"
    source.mkdir(parents=True)
    (source / "VALVET.exe").write_bytes(b"MZ")
    iscc = tmp_path / "ISCC.exe"
    iscc.write_bytes(b"MZ")
    monkeypatch.setattr(
        build_installer.subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess(
            [], 2, stdout="", stderr="compiler exploded"
        ),
    )
    with pytest.raises(build_installer.InstallerBuildError, match="compiler exploded"):
        build_installer.build_installer(
            "0.5.5.3",
            iscc_path=iscc,
            source_dir=source,
            output_dir=tmp_path / "out",
        )
