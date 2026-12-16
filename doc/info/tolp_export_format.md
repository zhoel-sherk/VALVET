# T-OLP export format (Scan tab input)

A Hanwha T-OLP job exported for the line is a folder (or a single selected
file) with a machine feeder base (`.mfb`), a CSV feeder base with the same
meaning, often together with the job container (`.eoj`) and per-machine
programs (`.PCB`):

```
C:\PCB\
  TechOne_top_182_Rev0001.eoj      # CWorkShop job container
  mb_top.mfb                       # machine feeder base (primary for Scan)
  feeders.csv                      # optional CSV feeder base (also primary)
  M1\TechOne_top_1.PCB             # machine 1 program (fallback)
  M2\TechOne_top_2.PCB
  ...
```

Measured on `T-OLP V17.201.0.2` and later exports.

## Selection rules

* An explicitly chosen `.mfb` or `.csv` file is loaded alone; a single
  `.mfb`/feeder CSV/`.PCB`/`.eoj` path is accepted.
* A folder is scanned only at its **top level** for `.mfb` files (nested job
  folders are never mixed in). If a folder contains several `.mfb` files the
  loader stops with an error listing them - pick the job's `.mfb` file (or a
  folder with one). The Scan tab has separate **Folder** and **File…** pickers.
* If no `.mfb` is present, a top-level feeder CSV with the documented header is
  used as the CSV source, otherwise `.PCB` files remain the fallback.
* When CSV and `.mfb`/`.PCB` are both present, the selected source wins and the
  other sources are reconciled with visible warnings (absent parts, different
  slots, duplicate records).

## `.mfb` - primary binary source (explicit slot)

`CFeederBase` container, serialized with length-prefixed strings. It is split
into sections, one per machine and side:

```
CFeederBase ... M1 ... F ... 60 ... M1 ... R ... M2 ... F ...
```

Each section lists feeder records; each record carries a type token
(`TapeFeeder8mmSME`, `TapeFeeder8mmSMEAL`, `TapeFeeder8mmSM`,
`TapeFeeder12mmSME`, `TapeFeeder88mmSME`, `STF-100D` for a pallet/tray feeder)
and a part name (`0201_10K_1%`, `Shpilka_M2_4,5x2,9x2,7`, `I3_1220P`).

**The per-record explicit slot field is authoritative - attachment order is not
assumed to be contiguous.** The record layout depends on its variant:

| record type | explicit slot field | notes |
| --- | --- | --- |
| tape (`8mmSME`, `8mmSMEAL`, `8mmSM`, 12/16/24/32/36/44/56/88 mm) | 4-byte little-endian at the last type-token start `- 69` | `88mmSME` is its own 88 mm width, not `8mm`; `SMEAL`/`SM` use the same explicit field |
| tray / pallet (`Tray`, `TrayFeeder`, `STF-`) | 4-byte little-endian at part-name offset `- 116` | accepted as explicit when the record sequence is unique and in `1..999`; some old tray variants carry placeholder rows there and fall back to the cumulative width |

Some exports store a section starting at zero (the first explicit field is `0`):
that section's explicit positions are shifted by `+1` to the 1-based T-OLP
`No.` display; sections whose first explicit field is already `1` are used as-is.
The parser validates every value (`1..999`) and never substitutes a previous
record's type. Skipped/rejected records, empty sections, duplicate non-empty
sections and files without recognised sections produce visible warnings.

Width is used only for fallback/next-position calculations when an explicit
slot is missing/invalid, and to validate known layouts:

| feeder type | positions consumed |
| --- | --- |
| 8 mm | 1 |
| 12 mm | 2 |
| 16 mm | 2 |
| 24 mm | 3 |
| 32 mm | 4 |
| 36 mm | 4 |
| 44 mm | 4 |
| 56 mm | 5 |
| 88 mm | 7 |
| Tray / pallet (`STF-:`) | 2 |

Verified examples (see `tests/test_audit_2026_12_16_scan.py` and
`tests/test_tolp_mfb.py`):

- Techbook_C M1 Front (8 mm): 1, 2, 3, ... (explicit field 1,2,3...).
- Techbook_C M3 Front: 44 mm at 1, 24 mm at 5, 16 mm at 8, 10, 12, ... (the
  explicit field is 0-based here, shifted by +1).
- Techbook_C M4 Rear tray (`I3_1220P`): 1, 3, 5, 7, 9, 11 (explicit field
  already 1,3,5...).
- B760_D5_V1 and MERCURY/TB_V2 retain their non-contiguous jumps (for example
  M2/R jumps from 31 to 45) instead of being rewritten to cumulative widths.
- KASKI/batl2t M5 Front: 12 mm `SM` at 34, 8 mm `SME` at 36, `8mmSMEAL` at 37
  (its own field at part-offset -275/type-start -69, never the 8 mm fallback).
- SILVER/top M3 Rear: 88 mm feeders at 47 and 54 (distance 7).

`.mfb` sides are explicit `F`/`R` section letters. The **Swap Front/Rear**
checkbox applies only to the `.PCB` side-byte mapping and never inverts `.mfb`
sides.

Machine names are normalised for cross-check/dedup (`Machine4` == `M4`); the
display spelling from the file is kept.

## CSV feeder base

A feeder CSV is accepted as an explicit file or as the only top-level feeder CSV
in a folder (UTF-8 with/without BOM, or ANSI/cp1252 fallback). Required header
columns (case-insensitive, common aliases accepted):

```
machine,model,side,slot,part
M1,DECANS2,Front,1,00123
M1,DECANS2,Rear,18,0201_10K_1%
```

* `part` / `partname` / `mpn` / `pn`; `machine`; `side` (`Front`/`Rear`,
  `F`/`R`, `Top`/`Bottom` also accepted); `slot` (`1..999`); optional `model`,
  `width`, `feeder_type`.
* Cells are read as text so leading zeros (`00123`) and part spelling survive.
* Validation errors are reported with the CSV row number (bad slot/side/empty
  part/width); duplicate machine+side+slot keeps the first with a warning.
* Output uses the same `TolpFeeder` model as `.mfb`; `export.source == "csv"`.

## `.eoj` - machine names/models

Header `27 02 00 00`, length-prefixed strings `CWorkShop`, version, `T-OLP`.
One `CMachine` record per machine (`M1`:`M7`) with its model (`DECANS2`,
`DECANF2FS`, `DECANL2`, `SM485P`). It has **no feeder table** and no `IN-:`
inventory codes; it only names machines and lists the `.PCB` files.

## `.PCB` - fallback and cross-check

Binary object stream (`CPcb`, `CPCBHeader`, machine model, `T-OLP`). Feeder
records are 204-byte objects anchored by `CFeeder\x00` + `CBHeader` within 40
bytes:

| offset | size | field |
| --- | --- | --- |
| 44 | 2 | slot, little-endian `uint16` |
| 46 | 1 | side byte: 1 or 2 (Front/Rear; flipped only by `front_is_one`) |
| 60 | 64 | part name, NUL-padded ASCII |

Two feeder bases per machine file (`CFeederBaseSlot` + `CDeviceTape` per side).
Parsing rules: require slot `1..999` and side `1|2`, reject control characters,
keep the first duplicate slot with a warning, and warn (not fail) when a file
yields no records - a new T-OLP version may have changed the layout.

When both `.mfb` (or CSV) and `.PCB` are present, the Scan parser uses the
primary source and logs full-set disagreement warnings (parts only in one side,
different slot sets, normalised machine names).

## Matching

T-OLP stores the library part name (`0201_10K_1%`, `FH82HM770`), never the 1C
code. The Scan tab chains:

```
scanned IN-:  ->  BOM/Merge row (Custom column)  ->  part name  ->  feeder slots
```

* Barcode normalisation trims/collapses whitespace, uppercases, collapses
  `IN:`, `IN-:` and `IN-` to `IN-`, preserves leading zeros, ignores
  empty/NaN/`0` cells, and accepts a numeric-Custom/leading-zero alias.
* One code mapping to several distinct parts, or one part fed at more than one
  machine/side/slot, reports `AMBIGUOUS` with every candidate instead of an
  arbitrary success. Distinct states are `CODE NOT FOUND IN BOM`,
  `PART NOT FOUND IN T-OLP`, `T-OLP export is not loaded` and `AMBIGUOUS`.
* Manual search by part name or Ref substring (case/whitespace-insensitive) is
  available in the Scan tab; history entries carry timestamps and can be
  exported to CSV, along with a full part -> machine/model/side/slot reference
  sheet.
* The Scan tab is a normal visible main-window tab (also reachable from Merge)
  and is offline/Qt-only; reloading BOM/PnP/mapping or Merge invalidates the old
  result.

Part comparison collapses whitespace and case, keeps punctuation.

## Probe

```
python tools/tolp_probe.py C:\PCB
python tools/tolp_probe.py examples\tolp_mfb\Techbook_C\mb_top.mfb --json
python tools/tolp_probe.py C:\jobs\feeders.csv
```

`Source: MFB`, `CSV` or `PCB` is printed; warnings (including empty/duplicate
sections and disagreement notes) are included in text and JSON output.
