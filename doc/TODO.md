# VALVET roadmap

Desktop-first SMT prep: BOM/PnP on disk, mapping, Clean, cross-check, merge/export, optional PCB Preview / Step 3D / machine libraries. No server required.

**Core vs GUI:** parsers, cleaning, merge, machine-library I/O stay Qt-free (`src/smt_processor.py`, `src/pcb_preview/`, `src/machine_library/`, `src/step_3d/occ_load.py`, `src/services/`). PySide6 orchestrates threads, `QSettings`, and dialogs (`src/app/window.py`, `src/ui/`).

BETA **0.5.5.3** — [TESTING.md](info/TESTING.md). This file is the live backlog only.

**Shipped (one line):** profiles + per-path mapping; Clean/Merge including `.mmd`; PCB Preview Gerber+PnP overlay (nudge, not 2-point auto-align); Step 3D optional (default off); Machine lib Hanwha + Wave 1 footprint preview from UPD vision tables (SQLite cache after Open); PyInstaller `valvet.spec`.

## Now

1. **Audit 2026-12-16 fixes + Scan sub-utility rework** - implemented on `fix/audit-2026-12-16` with regression tests (see status below); open item is operator line acceptance against the real T-OLP FeederBase screen on several jobs.
2. **Machine library matching + Wave 1 footprint preview** - validate on real Hanwha parts ([MACHINE_LIB_FOOTPRINT_PREVIEW.md](info/MACHINE_LIB_FOOTPRINT_PREVIEW.md), [UPD_MDB_Footprint_Geometry_Report.md](info/UPD_MDB_Footprint_Geometry_Report.md), [hanwha_UPD_mdb_schema.md](info/hanwha_UPD_mdb_schema.md), [hanwha_mdb_editor.md](info/hanwha_mdb_editor.md)). Yamaha `.Tou` / `DevLibEd*.Lib` uses the same matcher ([yedytor notes](info/machine_lib_yedytor_notes.md)).
3. **Real boards QA** - production BOM/PnP + T-OLP exports; not a code deliverable.
4. **Release / packaging smoke** - `valvet.spec` produces the unchanged portable onedir zip; `packaging/VALVET.iss` + `tools/build_installer.py` add the Inno Setup `.exe` installer, and **Release Windows** builds/smokes/attests both ([PACKAGING_WINDOWS.md](info/PACKAGING_WINDOWS.md)). Run the workflow as a draft, verify both artifacts on a clean PC, publish `v0.5.5.3`, then fill the Winget installer manifest (`winget/README.md`; SHA-256 only exists after publish).

## Audit 2026-12-16 — verified critical / high findings (before the next line release)

Status: all code items below were fixed on `fix/audit-2026-12-16`; regression coverage is in `tests/test_audit_2026_12_16_clean.py`, `tests/test_audit_2026_12_16_merge.py`, `tests/test_audit_2026_12_16_ui.py`, `tests/test_audit_2026_12_16_scan.py`, plus updated existing goldens (`test_tolp_export_real.py`, Hanwha snapshot, parser samples). The bullets are kept as the reproduced pre-fix findings for reference.

- **Clean BOM / PN codecs**
  - `yageo_resistor`: 3-digit R values decode 10x low (`RC0402FR-07100RL` -> `0402_10R_1%`, expected `100R`; `680R` -> `68R`).
  - `yageo_capacitor`: class-1 absolute tolerances, R-decimal NPO values and Y5V dielectrics are dropped (`CC0402CRNPO9BN1R0` -> `0402_C0G`; `CC0603ZRY5V7BB105` -> `0603_1uF_16V`).
  - `formatting.py`: sub-1 pF nominal is treated as tolerance (`0402N0R5J500CT` -> `0402_50V_C0G_0.5pF`, nominal lost).
  - `res_pars`: `10mOHM` becomes `10M`; values with `Ω` (`100Ω`, `4.7KΩ`) lose resistance.
  - `cap_pars`: a later tolerance token overwrites the nominal (`100pF 50V C0G 0.25pF` -> `0402_0.25pF_50V_C0G`), `µF/μF` is not parsed, plain signed `+0.25pF` became `5%` (standard `±` snapping stays as tested).
  - `ind_pars`: whitespace-separated specs corrupt output, `±30%` and DCR are dropped.
  - Arbiter: incomplete `vendor` result outranks complete regex; empty `output_separator` raises.
  - `_ferrite_bead_passthrough` returns the joined quantity (`FERRITE BEAD 600R | 1` -> `1`).
  - Clean Apply: a BOM column literally named `comment` is overwritten even with add-columns mode; stale preview is still applied after settings/mapping changes; disabling `hanwha` is ignored in regex-master mode and a fuzzy Hanwha hit still beats `regex_other`.
- **Hanwha matching / machine library**
  - A longer BOM PN is accepted as a shorter library part with source `hanwha_mdb` (`LM393DR` -> `LM393`; `STPI0412-1R0M-T2X` -> `...T2`), bypassing strict-export blocking.
  - Normalized collision returns the bogus variant `ADDR0110_P055A_`; equal-length distinct names resolve arbitrarily (`74LVC1G14GV or ...GW` -> `GW` as matched instead of `AMBIGUOUS`).
  - Fuzzy fallback misses short typos and embedded queries (`TP4O56 CHARGER`, `W25Q128` in prose) yet picks an arbitrary longer variant (`W25Q128` -> `W25Q128JVSIQ_F`); cutoff/min-query are not exposed in the `CleanConfig` builder.
  - `min_len=5` drops valid short MPNs (`SS34`, `SS14`, `M7`); Unicode hyphens/fullwidth/dot variants miss primary match.
  - Machine-library race: opening/clearing another `.mdb` while an import runs is ignored or accepted under the new path; stale partname set survives until import finishes.
- **MDB cache / save**
  - `connect_mdb` is `autocommit=True`: `DELETE FROM PART_Det` + inserts commit one by one, `rollback()` is a no-op — a failed save truncates/corrupts the library; PART and profile tables use separate connections.
  - A per-table read/export failure is imported as an empty table and written into a "fresh" cache (`meta.json` written, `cache_is_fresh` true); old `meta.json` survives a failed forced reload; `source_sha256` is stored but never checked.
- **Merge / CSV / export / working copy**
  - `select_merge_layer_defaults` swaps unknown layer names (`F.Cu`/`B.Cu`, `Front`/`Back`) — Export Top/Bot defaults reversed.
  - `_is_fixed_width` hijacks ordinary comma CSV containing double spaces inside quoted cells; fixed-width detection is disabled below 20 rows, shifting blank-Layer columns; `_read_sp_quoted_row` corrupts quoted whitespace PnP cells.
  - Scientific-notation coordinates (`1.5E-2`) become `NaN`; MMD writes `NaN` as `(0, 0)` while keeping Part Count.
  - Hyphen ranges (`C1-C3`) are not expanded: all members reported missing from BOM, dropped with Delete DNP.
  - Duplicate PnP Ref rows overwrite each other in `cross_check` (false "no issues") while Merge keeps both.
  - Export/Save CSV/Excel/MMD/Replace PnP/Find package ignore `_merge_stale`; MMD uses current UI units instead of merge-time units.
  - CSV type inference loses leading zeros / `NA`-like text; integer column labels drop Custom values (`Custom 1` becomes `""`).
  - Autosave timer is not flushed on close (edits inside 1.5 s lost); dual-PnP snapshots are never offered for recovery.
- **PCB preview / package**
  - LL/BGA gap rows are filtered by `INDEX` instead of `LGINDEX`/`BGINDEX` (3802/5036 and 218/240 rows mismatch) — missing leads/balls land in the wrong group.
  - 90° LL rotation only relabels the side without negating the tangent coordinate (mirror, not CCW rotation).
  - VSPD parser collapses `SOT-23-5/6` to `SOT-23` and metric `CAPC0402/0603` to imperial `CHIP-0402/0603` (8x size error).
- **App shell / CLI / profiles**
  - Closing the window during a background QThread aborts the process (`0xC0000409`); Scan export wait is the only close wait.
  - A finished Cross-check populates the current UI/report after BOM/PnP were reloaded (no generation guard); HTML labels the new paths.
  - `.valvetpack` load ignores `meta.bom_path`/`pnp_identity`, attaching imported tables to the previous file identity (autosave can later overwrite the wrong snapshot).
  - PnP separator `spaces` on `.xlsx/.ods` decodes the binary zip as text (garbage DataFrame, no error).
  - Switching profiles does not apply stored mapping roles to the open table and closing overwrites the newly selected profile; malformed `state_json` can crash.
  - CLI `clean --apply` output is not persisted between CLI invocations (later `merge --out` exports raw comments); CLI crashes on `cp1252` console with `→`/Unicode paths; TUI puts Rotation/Layer into `bom_mappings`.
  - Corrupt `ui/main_window_geometry` string crashes startup in `showEvent`.
- **Scan** — see the P0/P1 items in the Scan plan below.

## Scan sub-utility (Hanwha without IQ-Feeder / IT-Full)

**Goal.** Offline operator utility: select the T-OLP feeder-base export for the
current Hanwha job (`.mfb` or CSV), scan the 1C barcode (BOM `Custom` column) -
or search by part / ref - and get one unambiguous answer: machine - model -
side - FeederBase slot where the feeder must be inserted. No writes to the
machine; no T-OLP license / IQ-Feeder / IT-Full dependency on the line PC.

**Implemented on `fix/audit-2026-12-16`.**
- `.mfb` explicit per-record slot is authoritative across tape (`SME`, `SMEAL`,
  `SM`, 12/16/24/32/36/44/56/88 mm), Tray/STF and legacy `MachineN` layouts;
  per-section zero-based detection (`+1` shift when first field is 0); tray
  explicit positions accepted when unique/in-range, cumulative widths only as
  fallback. Skipped/empty/duplicate/truncated sections produce visible warnings;
  part-name character set accepts commas (`Shpilka_M2_4,5x2,9x2,7`). `.mfb`
  sides ignore Swap (Swap only applies to the `.PCB` side byte); `MachineN` ==
  `Mn`; folder loading is top-level only and lists multiple `.mfb` files instead
  of mixing by mtime.
- CSV feeder base (`machine`, `model`, `side`, `slot`, `part`/`partname`,
  optional `width`/`feeder_type`; UTF-8/ANSI; text cells preserved; row-numbered
  validation errors) maps into `TolpFeeder` and reconciles against `.mfb`/`.PCB`.
- Barcode normalization (trim/case/`IN:`/`IN-:`/leading zeros/ignore empty & 0),
  ambiguity for several parts or several feeder slots, distinct unknown/missing/
  no-export states; manual search by part or Ref; export identity, timestamps,
  scan-history CSV export and full part -> slot reference sheet; visible normal
  Scan tab with Folder/File pickers, focus, large font, bounded background load
  and close wait; BOM/PnP/mapping/Merge changes invalidate old answers.
- Golden coverage refreshed: `C:\PCB` (20.11) is `.eoj` + `.PCB`, 228 feeders;
  parser format notes rewritten in `doc/info/tolp_export_format.md`.
- Still operational (not code): compare Scan answers against the T-OLP
  FeederBase screen on real jobs without IQ-Feeder/IT-Full and get operator
  sign-off.

## Parked (not this vector)

- **Wave 2 — Hanwha footprints in PCB Preview** — `FootprintStore` MDB import, overlay lookup, QGraphicsView instancing/LOD. Start only after Wave 1 visual OK.
- **Step 3D B/C** and a default STEP→OBJ CLI: later. Tab is **off by default** (`experimental/enable_step_3d=false`). Do not expand freeze for VTK/pythonocc. **On hold:** `tests/test_step_3d.py` carries a module-level `pytest.mark.skip` and is not part of the CI signal — remove that mark together with the freeze.
- **User Parts DB / SQLite / learn-all bulk:** far corner; txt + Learn selected is enough.
- **First/Last row in GUI:** removed; do not restore. `read_file(..., first_row, last_row)` remains for tests/API only.
- **CSV column presets / vendor export profiles:** not needed for current machine CSV/XLSX/MMD.
- **2-point Gerber align:** nudge is the shipped path.
- **Apply package table** — DATA · Package → mapped PnP/Merge Footprint column → PCB Preview overlay by `vspd_id` (catalog is isolated; Apply is a stub). See [VSPD.md](info/VSPD.md).

## Tests

Do not pin stale pass counts here. Daily/PR: [TESTING.md](info/TESTING.md).

### Samsung land-grid size codes have no repo vocabulary entry

`samsung_capacitor` registers `L6`=0610, `01`=0816, `19`=1209 and `L5`=0510
under the code `samsung_mlcc_catalog_commercial_2025.pdf` p.6 prints, so `clean` keeps returning a
value rather than refusing the part. The size is real but not yet a footprint:
`src/parsers/constants.py` knows 01005/0201/0402/0603/0805/1206/1210/1812/2010/2512
and nothing here. Decide whether these get proper names and land patterns, or
stay sheet-codes.

`samsung_cl10b104kb8wpnc_spec.pdf` is also unparsed — it is a third Samsung document
whose part-number tables have not been transcribed, so the two catalogues in
`datasheet/samsung_capacitor.md` are not yet confirmed to cover it.

### Resistors accept a two-digit `R` fraction; capacitors refuse it

`decode_ohms_suffix` collapses a trailing zero, so `4R7` and `4R70` both clean to
`4.7R` — a chip-resistor sheet prints those trailing zeros, so they are one part
and `1R00` → `1R`.

Every capacitor codec here uses `^(\d)R(\d)$`, so `1R00`, `0R50` and `1R05` are
refused. That is currently deliberate rather than accidental: no capacitor sheet
in `doc/info` prints a two-digit fraction, only the `dRd` form the datasheets
document (`1R5` = 1.5 pF). Pinned in
`tests/test_pn_vendor_kyocera_tdk.py::test_multi_digit_r_decimal_is_refused`.

If a real BOM part ever turns up in that form, the fix belongs in a shared
capacitance decoder (currently each codec open-codes the same two lines) rather
than in three separate regexes.

## Known parser gaps (confirmed on the current beta)

- **Eyang 008004 (`A8A4`).** `C8A4C0G100J500NTA` is refused: the land-grid size
  group is not four digits wide, so the four-digit size alternative cannot reach
  it. Needs the size table from `eyang_mlcc_ultra_small_spec_2017.pdf`.
- **Ralec `005` (01005) and K/M tolerances.** `RTT005000JTH` returns `None`;
  the catalogue's 01005 size code and the K/M tolerance letters are not decoded.
  Source: `ralec_resistor_catalog_2022.pdf`.
- **Taiyo `_RE_GENERAL` has no end anchor.** A malformed tail is accepted rather
  than refused. Real parts decode correctly, so this is a precision issue.
- **TCC is still UNVERIFIED.** `tcc_capacitor.py` assumes the V/10 voltage form;
  the manufacturer PDF is image-only, so the rule rests on the corpus, not on a
  readable table.
- **`walsin_chipr.pdf` is truncated** (21 KB, no `%%EOF`), so the WR chip
  resistor codec cannot be re-verified beyond its existing samples.

### Parser branches with no direct test

- `murata_capacitor` (67 %): the legacy `_RE_R71C` path (199–207), the GRM21
  heuristics (210–224) and the `J(\d{3})M` fallback (228–230).
- `yageo_capacitor` (85 %): the 4-digit `BB` value branch (136–140) and the
  tolerance fallback (145–146).

Each one needs either a datasheet row or a deletion, not a guess.

## Vocabulary

Component Library, User Parts DB, canonical name, Internal Part Number, Footprint/Package, Feeder Library, Machine Component Library / matching / name, Yamaha `.Tou` / `DevLibEd.Lib`, Hanwha `.mdb`, Part Group (`UPDPARTGROUPNAME`), parent profile (`PARENTPROFILE`), Pick-and-Place, Top/Bottom, mirror side.
