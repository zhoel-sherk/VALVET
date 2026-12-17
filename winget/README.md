# WinGet manifests for ZhoelSherk.VALVET

Templates for the [Windows Package Manager community repo](https://github.com/microsoft/winget-pkgs).

## Current state

- The latest package published in `microsoft/winget-pkgs` is **0.5.3.0**
  (synced locally in `winget/0.5.3.0/`, portable zip, manifest schema 1.28.0;
  `winget show --id ZhoelSherk.VALVET --exact` shows it). The older `0.2.0`
  folder is kept as history; do not overwrite either real hash.
- This repo is at **0.5.5.3 BETA**. The GitHub Release
  [v0.5.5.3](https://github.com/zhoel-sherk/VALVET/releases/tag/v0.5.5.3) is
  published with:
  - `VALVET-0.5.5.3-windows-x64-setup.exe` (Inno Setup 6, preferred WinGet
    installer target);
  - `VALVET-0.5.5.3-windows-x64.zip` (unchanged portable onedir layout).
- The winget manifest for 0.5.5.3 is committed in `winget/0.5.5.3/` on schema
  **1.28.0**, targeting the installer `.exe` (`InstallerType: inno`,
  `Scope: user`). `InstallerSha256` is the published release asset hash
  `71291A5F6E8A1933D55F4538ADAB65C947BDF41EBD65CA5A863961FDADCFD8`.

## Local checks already run (2026-12-17)

```text
winget validate --manifest winget\0.5.5.3
# Manifest validation succeeded.

winget install --manifest winget\0.5.5.3 --accept-package-agreements --accept-source-agreements --disable-interactivity --silent
# Successfully verified installer hash ... Successfully installed
# winget list --id ZhoelSherk.VALVET --exact -> VALVET 0.5.5.3
# Start Menu VALVET.lnk created; installed VALVET.exe --smoke exit 0

winget uninstall --id ZhoelSherk.VALVET --exact --silent --disable-interactivity
# Successfully uninstalled
```

Local manifest testing requires an elevated PowerShell once for
`winget settings --enable LocalManifestFiles` (restored to `false` after
testing). `Microsoft.WingetCreate` is not installed on the build PC, so the
manifests were prepared by hand from the published 0.5.3.0 layout.

## Submission status

PR opened: https://github.com/microsoft/winget-pkgs/pull/509254
(`Update ZhoelSherk.VALVET to 0.5.5.3`). All validation checks passed
(`Azure-Pipeline-Passed`, `Validation-Completed`), Microsoft CLA check passed.
The PR is now awaiting volunteer moderator approval; `Manifest-Metadata-Consistency`
is expected because 0.5.5.3 intentionally switches from the portable zip to the
Inno Setup `.exe` installer (documented in a PR comment).

### Checklist checked before submission

- [x] Checked there are no other open PRs for `ZhoelSherk.VALVET` (none at
      submission time).
- [x] PR modifies only `manifests/z/ZhoelSherk/VALVET/0.5.5.3/` (version,
      installer, and `locale.en-US` manifests).
- [x] Validated locally with `winget validate --manifest winget\0.5.5.3`.
- [x] Tested locally with `winget install --manifest winget\0.5.5.3` and
      `winget uninstall`.
- [x] Manifest conforms to the 1.28 schema (`ManifestVersion: 1.28.0`).
- [x] Signed the Contributor License Agreement (CLA check passed).
- [x] Linked to an issue (not applicable for a routine version update).

### Manifest fields to preserve

- `PackageIdentifier: ZhoelSherk.VALVET`
- `PackageVersion: 0.5.5.3`
- `InstallerType: inno`, `Scope: user`, `Architecture: x64`
- `InstallerUrl: https://github.com/zhoel-sherk/VALVET/releases/download/v0.5.5.3/VALVET-0.5.5.3-windows-x64-setup.exe`
- `InstallerSha256: 71291A5F6E8A1933D55F4538ADAB65C947BDF41EBD65CA5A863961FDADCFD8`
- No zip-only keys (`NestedInstallerType`, `NestedInstallerFiles`,
  `ArchiveBinariesDependOnPath`).

Submit a PR adding the three files under
`manifests/z/ZhoelSherk/VALVET/0.5.5.3/` using `wingetcreate submit` with the
`validation-completed` label after the PR checks pass, or push the same branch
and open the PR manually.

## Signatures / provenance

WinGet trusts **InstallerSha256**, not Cosign/SmartScreen. Both release
artifacts carry Sigstore build provenance; optional check:

```text
gh attestation verify VALVET-0.5.5.3-windows-x64-setup.exe --repo zhoel-sherk/VALVET
gh attestation verify VALVET-0.5.5.3-windows-x64.zip --repo zhoel-sherk/VALVET
```
