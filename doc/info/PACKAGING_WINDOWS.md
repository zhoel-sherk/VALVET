# Packaging VALVET on Windows

VALVET ships two Windows x64 artifacts from the same PyInstaller onedir build:

| Artifact | How it is built | Use |
| --- | --- | --- |
| `VALVET-<version>-windows-x64.zip` | PyInstaller onedir + zip `dist/VALVET` | portable/USB (as before): unzip and run `VALVET\VALVET.exe` |
| `VALVET-<version>-windows-x64-setup.exe` | Inno Setup 6 wrapping `dist/VALVET` (`packaging/VALVET.iss`) | normal Windows installer: per-user install, Start Menu shortcut, uninstaller |

Both share the same frozen layout (`VALVET.exe` plus `_internal` with Qt DLLs);
there is no separate single-file PyInstaller build. Repo `examples/` (BOM/PnP
fixtures, `UPD.MDB`, gerbers) is not bundled. Unused PySide6 modules (WebEngine,
Qt3D, Charts, QML/Quick, ...) are excluded.

## Local build

From the repo root with `.venv` and `requirements-dev.txt`:

```powershell
pyinstaller valvet.spec
$version = python tools/version.py show
# optional portable archive (same step CI uses):
python -c "import shutil, sys; shutil.make_archive(f'VALVET-{sys.argv[1]}-windows-x64', 'zip', 'dist', 'VALVET')" $version
# Inno Setup 6 (ISCC.exe) required:
winget install --id JRSoftware.InnoSetup -e
python tools/build_installer.py
```

`python tools/build_installer.py` locates `ISCC.exe` (PATH, `VALVET_ISCC`,
`Program Files (x86)\Inno Setup 6`, `Program Files\Inno Setup 6`, or `--iscc`),
checks `dist/VALVET/VALVET.exe`, compiles `packaging/VALVET.iss`, and writes
`VALVET-<version>-windows-x64-setup.exe` in the repo root. `--dry-run` prints
the compiler command and expected path without running ISCC.

Installer details (`packaging/VALVET.iss`): stable `AppId` for upgrades,
`PrivilegesRequired=lowest` (per-user default; UAC override dialog available),
x64-only, Windows 10 1809 (`10.0.17763`) minimum, optional desktop icon,
uninstaller removes `logs/` from the install folder but leaves user settings
under `%APPDATA%\VALVET`. Unsigned exe/SmartScreen warning applies to both
artifacts; WinGet trusts the published SHA-256.

Smoke-check on a clean PC:

1. Launch `VALVET.exe` (or `python src/main.py --smoke` in CI).
2. Confirm the window icon and **Help → About** shows the expected version.
3. Open a small BOM/PnP pair; Clean Convert; Merge export CSV.
4. For the installer: verify Start Menu shortcut/uninstaller and that
   reinstalling/upgrading keeps user settings.

## Bundled data files

Frozen modules resolve data from `__file__`, which lands under `_MEIPASS`, so every
`datas` destination must mirror the `src/`-relative path the module computes:

| Source | `_MEIPASS` | Read by |
| --- | --- | --- |
| `lang/` | `lang` | `ui_i18n.py` |
| `src/fonts/*.ttf` | `fonts` | `themes/fonts_loader.py` |
| `src/themes/design_tokens.json` | `themes/` | `themes/__init__.py` |
| `src/themes/assets/` | `themes/assets/` | `themes/tab_icons.py`, `themes/apple_switch.py` |
| `src/package_vspd/catalog/` | `package_vspd/catalog/` | `package_vspd/catalog.py` |

A missing entry is a **startup crash** when the reading module runs during
`MainWindow` construction (`tree.json`) or a silent UI regression (tab icons,
switch states). `tests/test_frozen_bundle_data.py` parses `datas` and fails when
one of these pairs goes missing - run it after touching `valvet.spec`. The
`--smoke` gate in *Release Windows* is the backstop, since it builds the real
bundle before zipping.

Note: `collect_all("pyvista")`/`("pyvistaqt")` in the spec bundle VTK **whenever
those packages are importable**, so a venv with `requirements-step3d.txt`
installed produces a far larger `dist/` than the CI runner (which installs only
`requirements.txt` + dev).

## GitHub Actions release

Manual workflow **Release Windows** (`.github/workflows/release-windows.yml`):
Actions → Run workflow. The version comes only from `src/__version__.py`;
the dispatch input is validation only.

- Installs PyInstaller, builds `dist/VALVET`, zips it **before** the smoke run
  (`VALVET-<version>-windows-x64.zip`), runs the zip hygiene gate, and smokes
  the unpacked zip.
- Ensures Inno Setup 6 (`ISCC.exe`) is present (Chocolatey fallback on the
  runner), runs `python tools/build_installer.py`, prints SHA256, and silently
  installs the resulting `VALVET-<version>-windows-x64-setup.exe` into a temp
  dir to smoke-test the installed `VALVET.exe --smoke`.
- Attests both artifacts with Sigstore build provenance and uploads both as
  workflow artifacts; optional GitHub Release (`v<version>`, **draft** by
  default) attaches both the portable zip and the installer.
- Does **not** run on every push. ACE ODBC and pythonocc are not bundled.

First run: keep **draft**, download the artifact, test portable + installer on a
real PC, then publish the Release and update WinGet.

## WinGet

See [`winget/README.md`](../../winget/README.md). Package id
**ZhoelSherk.VALVET**. The published `0.2.0` folder is the historical onedir-zip
portable manifest. New releases should target the Inno installer `.exe`
(`InstallerType: inno`, `Scope: user`) with the portable zip kept as an
alternative direct download; `InstallerSha256` cannot be filled until the
public GitHub Release asset exists.

**Data directories** (not next to the exe): Roaming `%APPDATA%\VALVET\VALVET\` for autosave, optional user parsers, PCB preview cache (`src/app_paths.py`).

Hanwha `.mdb` in-place save needs the Microsoft Access Database Engine (ACE) ODBC driver. Frozen builds do not ship ACE.

Step 3D tessellation via **pythonocc** is an optional extra (`requirements-step3d-occ.txt`, typically **conda-forge**). It is not compiled per machine and is **not** in the default freeze; frozen users can set an external STEP→mesh CLI instead.
