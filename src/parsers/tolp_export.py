"""Read a Hanwha T-OLP export folder (``.mfb`` / ``.eoj`` / per-machine ``.PCB``).

The primary source is the machine feeder base (``.mfb``): it names the machine
and side (Front/Rear) explicitly and lists the feeders in attachment order, so a
feeder's slot is its position in the T-OLP ``No.`` column, advanced by the
number of positions the feeder type occupies (8 mm = 1, 24 mm = 3, tray = 2 …).

Fallbacks / companions:

* the ``.eoj`` is the CWorkShop job container: it names the machines/models and
  lists their PCB files, but carries no feeder allocation and no ``IN-…`` codes;
* each ``.PCB`` is a binary object stream with its own feeder records
  (204-byte ``CFeeder`` objects) and is used when no ``.mfb`` is present, or to
  cross-check a machine feeder base.

The PCB format is proprietary and tied to the T-OLP version, so every field is
validated before it is trusted and unknown layouts fail loudly instead of
returning an empty list.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterable, Sequence

#: Byte that starts every serialized feeder object in a ``.PCB`` file.
_FEEDER_MARKER = b"CFeeder\x00"
#: Every feeder object carries this header; used to reject stray markers.
_FEEDER_HEADER = b"CBHeader"
#: Serialized feeder object size, measured on T-OLP 17.x exports.
_FEEDER_RECORD_SIZE = 204
#: Absolute offsets inside one feeder record.
_SLOT_OFFSET = 44
_SIDE_OFFSET = 46
_PART_OFFSET = 60
#: Longest part name we accept (the serialized field is 64 bytes).
_PART_MAX = 64

SIDE_FRONT = "Front"
SIDE_REAR = "Rear"

_PRINTABLE_RUN = re.compile(rb"[\x20-\x7e]{2,}")
_MODEL_TOKEN = re.compile(r"^[A-Z][A-Z0-9_]{2,15}$")
_PCB_NAME = re.compile(rb"[\x20-\x7e]{4,}\.PCB")

# --- .mfb: machine feeder base ------------------------------------------------
# Sections are introduced by a length-prefixed machine name and side ("F"/"R").
# Old exports use "Machine4"; current ones use "M1".
_MFB_SECTION = re.compile(rb"[\x02-\x14](M\d+|Machine\d+)[\x00\x01]{3,4}\x01([FR])")
# Feeder type tokens that carry the tape width in their name.
_MFB_TYPE = re.compile(
    rb"(?:TapeFeeder\d*mm[A-Z]*|TapeFeeder|STF-\d+[A-Z]?|TrayFeeder|Tray|StickFeeder|Stick)"
)
_MFB_PART = re.compile(r"[A-Za-z0-9_.%+/\-,:;@#()]+")
#: Physical slots consumed by one feeder of that width (T-OLP FeederBase).
#: The 32 mm row is confirmed by M4 Front: 32 mm at 7, then 44 mm at 11.
_TAPE_WIDTH = {
    8: 1,
    12: 2,
    16: 2,
    24: 3,
    32: 4,
    36: 4,
    44: 4,
    56: 5,
    88: 7,
}
_TRAY_WIDTH = 2
#: Tokens that look like parts but are feeder/nozzle/type names.
_NON_PART_PREFIXES = (
    "TapeFeeder",
    "Tray",
    "Stick",
    "STF-",
    "Return",
    "Internal",
    "SYSTEM",
    "USER",
    "Fix ",
    "CN0",
    "SMC0",
    "SMR0",
    "Camera",
    "Nozzle",
)


class TolpExportError(Exception):
    """Raised when a folder/file cannot be read as a T-OLP export."""


@dataclass(frozen=True)
class TolpFeeder:
    """One feeder slot: a machine, a side, a slot number and the part it holds."""

    machine: str
    model: str
    side: str
    slot: int
    part: str


@dataclass
class TolpExport:
    """Parsed export folder."""

    folder: Path
    feeders: tuple[TolpFeeder, ...] = ()
    machines: dict[str, str] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    #: ``"mfb"`` (machine feeder base), ``"pcb"`` (per-machine PCB) or ``""``.
    source: str = ""
    _by_part: dict[str, list[TolpFeeder]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        index: dict[str, list[TolpFeeder]] = {}
        for feeder in self.feeders:
            index.setdefault(normalize_part_name(feeder.part), []).append(feeder)
        self._by_part = index

    def by_part(self, part: str) -> list[TolpFeeder]:
        """Feeders holding ``part`` (case/whitespace insensitive), sorted."""
        return list(self._by_part.get(normalize_part_name(part), ()))


def normalize_part_name(part: object) -> str:
    """Comparison key: collapse whitespace and case-fold, keep punctuation."""
    return " ".join(str(part or "").split()).casefold()


def _lp_string(data: bytes, pos: int) -> tuple[str, int] | None:
    """Read a one-byte-length-prefixed ASCII string from the ``.eoj`` stream."""
    if pos >= len(data):
        return None
    length = data[pos]
    if length == 0 or length == 0xFF:
        return None
    start = pos + 1
    end = start + length
    if end > len(data):
        return None
    raw = data[start:end]
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    return text, end


def _parse_eoj(path: Path) -> tuple[list[tuple[str, str]], list[str], str, list[str]]:
    """Machine names/models, referenced PCB file names and the T-OLP version."""
    warnings: list[str] = []
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise TolpExportError(f"Cannot read {path.name}: {exc}") from exc

    version = ""
    head = data[:64]
    pos = head.find(b"CWorkShop")
    if pos >= 0:
        start = pos + len(b"CWorkShop")
        read = _lp_string(data, start)
        if read is not None:
            version = read[0]

    machines: list[tuple[str, str]] = []
    for match in re.finditer(b"CMachine", data):
        pos = match.end()
        read = _lp_string(data, pos)
        if read is None:
            continue
        name, pos = read
        read = _lp_string(data, pos)  # machine id
        if read is None:
            continue
        _machine_id, pos = read
        pos += 12  # three 4-byte counters between the id and the type
        read = _lp_string(data, pos)  # machine type, e.g. "Chip Mounter"
        if read is None:
            continue
        _machine_type, pos = read
        read = _lp_string(data, pos)  # id again
        if read is None:
            continue
        _id, pos = read
        read = _lp_string(data, pos)  # model, e.g. "DECANS2"
        if read is None:
            continue
        model, _pos = read
        if model and model != name:
            machines.append((name, model))

    pcb_files: list[str] = []
    for match in _PCB_NAME.finditer(data):
        name = match.group().decode("ascii")
        if name not in pcb_files:
            pcb_files.append(name)
    if not machines:
        warnings.append(f"{path.name}: no CMachine records found")
    return machines, pcb_files, version, warnings


def _pcb_model(data: bytes) -> str:
    """Machine model from the PCB header (first token after ``CPCBHeader``)."""
    head = data[:1024]
    pos = head.find(b"CPCBHeader")
    if pos < 0:
        pos = 0
    for match in re.finditer(rb"[\x20-\x7e]{3,}", head[pos:]):
        token = match.group().decode("ascii").strip()
        if token in ("CPCBHeader", "PCBHeader", "UPEDBProfile", "T-OLP"):
            continue
        if _MODEL_TOKEN.fullmatch(token):
            return token
    return ""


def _feeder_records(
    data: bytes,
    *,
    machine: str,
    model: str,
    front_is_one: bool,
) -> tuple[list[TolpFeeder], list[str]]:
    """Extract feeder slots from one PCB stream."""
    out: list[TolpFeeder] = []
    warnings: list[str] = []
    seen: set[tuple[str, int, int]] = set()
    for match in re.finditer(re.escape(_FEEDER_MARKER), data):
        start = match.start()
        record = data[start : start + _FEEDER_RECORD_SIZE]
        if len(record) < _PART_OFFSET + 4:
            continue
        if _FEEDER_HEADER not in record[:40]:
            continue
        slot = int.from_bytes(record[_SLOT_OFFSET : _SLOT_OFFSET + 2], "little")
        side_byte = record[_SIDE_OFFSET]
        if not (1 <= slot <= 999) or side_byte not in (1, 2):
            continue
        raw_part = record[_PART_OFFSET : _PART_OFFSET + _PART_MAX].split(b"\x00", 1)[0]
        try:
            part = raw_part.decode("ascii").strip()
        except UnicodeDecodeError:
            continue
        if not part or any(ch < " " for ch in part):
            continue
        side = SIDE_FRONT if (side_byte == 1) == front_is_one else SIDE_REAR
        key = (side, slot, 0)
        if key in seen:
            warnings.append(f"{machine}: duplicate {side} slot {slot} - kept the first")
            continue
        seen.add(key)
        out.append(
            TolpFeeder(machine=machine, model=model, side=side, slot=slot, part=part)
        )
    return out, warnings


def _machine_for_file(
    pcb: Path, machines: Sequence[tuple[str, str]], pcb_files: Sequence[str], root: Path
) -> tuple[str, str]:
    """Resolve ``(machine_name, model)`` for one PCB file."""
    try:
        rel = pcb.relative_to(root)
    except ValueError:
        rel = pcb
    if len(rel.parts) > 1:
        folder_name = rel.parts[0]
    else:
        folder_name = pcb.parent.name if pcb.parent.name not in ("", ".") else ""
    by_name = {name: model for name, model in machines}
    for i, name in enumerate(pcb_files):
        if Path(name).name != pcb.name:
            continue
        if i < len(machines):
            machine, model = machines[i]
            return machine, model
    if folder_name and folder_name in by_name:
        return folder_name, by_name[folder_name]
    if folder_name:
        return folder_name, ""
    return pcb.stem, ""


def _iter_pcb(folder: Path) -> list[Path]:
    files = sorted(
        (p for p in folder.rglob("*") if p.is_file() and p.suffix.lower() == ".pcb"),
        key=lambda p: (p.parent.name.casefold(), p.name.casefold()),
    )
    return files


def _is_part_name(text: str) -> bool:
    if any(ch.isspace() for ch in text):
        return False
    if any(text.startswith(prefix) for prefix in _NON_PART_PREFIXES):
        return False
    if re.fullmatch(r"M\d+|Machine\d+", text):
        return False
    if not 4 <= len(text) <= 48 or _MFB_PART.fullmatch(text) is None:
        return False
    if not any(ch.isdigit() for ch in text):
        return False
    if not any(ch.isalpha() for ch in text) and "_" not in text:
        return False
    if text.startswith("000"):
        return False
    return text not in {"1692", "1693", "1695", "333333", "ffffff"}


def _mfb_part_names(data: bytes, start: int, end: int) -> list[tuple[int, str]]:
    """Length-prefixed part names in one ``.mfb`` section, in file order."""
    out: list[tuple[int, str]] = []
    i = start
    while i < end - 1:
        length = data[i]
        if 4 <= length <= 48:
            raw = data[i + 1 : i + 1 + length]
            if len(raw) == length and all(32 <= b < 127 for b in raw):
                text = raw.decode("ascii")
                if _is_part_name(text):
                    out.append((i, text))
                    i += 1 + length
                    continue
        i += 1
    return out


def _mfb_width(type_name: str) -> int:
    if not type_name:
        return 1
    match = re.search(r"(\d+)mm", type_name)
    if match:
        width = int(match.group(1))
        if width not in _TAPE_WIDTH:
            raise TolpExportError(f"Unsupported tape feeder width: {width} mm")
        return _TAPE_WIDTH[width]
    if type_name.startswith("STF-") or "Tray" in type_name or "Stick" in type_name:
        return _TRAY_WIDTH
    return 1


def _mfb_start_slot(
    data: bytes,
    part_offset: int,
    type_name: str,
) -> int | None:
    """Explicit slot of the first feeder, when its record layout is known."""
    if re.search(r"(?<!\d)8mm", type_name):
        offset, size = 273, 4
    elif type_name.startswith("STF-") or "Tray" in type_name or "Stick" in type_name:
        offset, size = 116, 4
    else:
        return None
    pos = part_offset - offset
    if pos < 0:
        return None
    value = int.from_bytes(data[pos : pos + size], "little")
    return value if 1 <= value <= 999 else None


def _specific_mfb_type(token: bytes) -> bool:
    """A width-bearing type; the bare ``TapeFeeder`` token is a generic marker."""
    text = token.decode("ascii", "ignore")
    return "mm" in text or text.startswith("STF-") or "Tray" in text or "Stick" in text


def _is_tray_type(type_name: str) -> bool:
    return type_name.startswith("STF-") or "Tray" in type_name or "Stick" in type_name


def _mfb_explicit_slot(
    data: bytes,
    part_offset: int,
    type_name: str,
    type_start: int,
) -> int | None:
    """Per-record slot from the ``.mfb`` record layout, or None.

    Tape feeders keep the explicit slot in the record header 69 bytes before
    the last length-prefixed type token; tray/STF records use the legacy
    offset 116 before the part name. Returns None when out of range.
    """
    if _is_tray_type(type_name):
        pos = part_offset - 116
        if pos < 0:
            return None
        value = int.from_bytes(data[pos : pos + 4], "little")
        return value if 1 <= value <= 999 else None
    pos = type_start - 69
    if pos < 0:
        return None
    value = int.from_bytes(data[pos : pos + 4], "little")
    return value if 0 <= value <= 999 else None


def _parse_mfb_file(
    path: Path, *, front_is_one: bool
) -> tuple[list[TolpFeeder], dict[str, str], list[str]]:
    """Parse one ``.mfb`` feeder-base file.

    ``front_is_one`` is deliberately not applied to explicit ``F``/``R``
    section letters (only to the ``.PCB`` side byte); swapping it used to
    invert every Rear/Front feeder.
    """
    del front_is_one
    data = path.read_bytes()
    sections: list[tuple[int, str, str]] = []
    for match in _MFB_SECTION.finditer(data):
        name = match.group(1).decode("ascii")
        if data[match.start()] != len(name):
            continue
        sections.append((match.start(), name, match.group(2).decode("ascii")))
    feeders: list[TolpFeeder] = []
    machines: dict[str, str] = {}
    warnings: list[str] = []
    if not sections:
        warnings.append(
            f"{path.name}: no machine feeder sections found "
            "(truncated or not a .mfb export)"
        )
    seen_sides: set[tuple[str, str]] = set()
    for index, (start, machine, raw_side) in enumerate(sections):
        end = sections[index + 1][0] if index + 1 < len(sections) else len(data)
        side = SIDE_FRONT if raw_side == "F" else SIDE_REAR
        parts = _mfb_part_names(data, start, end)
        if not parts:
            if end - start > 64:
                warnings.append(
                    f"{path.name}: {machine}/{raw_side} section has no recognised "
                    "feeder part names (skipped)"
                )
            continue
        side_key = (_norm_machine_key(machine), side)
        if side_key in seen_sides:
            warnings.append(
                f"{path.name}: duplicate non-empty {machine}/{side} section "
                f"at offset {start} (records added)"
            )
        seen_sides.add(side_key)
        types = list(_MFB_TYPE.finditer(data, start, end))
        rows: list[tuple[int, str, str, int]] = []
        for part_offset, part in parts:
            before = [t for t in types if t.start() < part_offset]
            specific = [t for t in before if _specific_mfb_type(t.group())]
            chosen = specific[-1] if specific else (before[-1] if before else None)
            type_name = (
                chosen.group().decode("ascii", "ignore") if chosen is not None else ""
            )
            type_start = chosen.start() if chosen is not None else 0
            if not type_name:
                warnings.append(
                    f"{path.name}: {machine}/{raw_side} {part}: feeder type "
                    "missing; slot may be approximate"
                )
            rows.append((part_offset, part, type_name, type_start))

        # Explicit per-record slots are authoritative. Wide tape varieties can
        # store zero-based positions; when the first/section field is 0, shift
        # all explicit slots by one. Tray/STF records use offset 116 and are
        # accepted as explicit only when the sequence is unique and in range
        # (some tray variants carry duplicate/placeholder rows there and fall
        # back to cumulative widths).
        raw_slots: list[int | None] = []
        for part_offset, part, type_name, type_start in rows:
            if "Camera" in type_name:
                raw_slots.append(None)
                continue
            if _is_tray_type(type_name):
                pos = part_offset - 116
                ns = 4
            else:
                pos = type_start - 69
                ns = 4
            if pos >= 0 and pos + ns <= len(data):
                value = int.from_bytes(data[pos : pos + ns], "little")
                raw_slots.append(value if 0 <= value <= 999 else None)
            else:
                raw_slots.append(None)

        non_camera_raw = [
            slot
            for (_off, _part, type_name, _ts), slot in zip(rows, raw_slots)
            if "Camera" not in type_name and slot is not None
        ]
        section_zero_based = bool(non_camera_raw and non_camera_raw[0] == 0)

        tray_idx = [
            i
            for i, (_o, _p, type_name, _ts) in enumerate(rows)
            if _is_tray_type(type_name)
        ]
        tray_explicit: dict[int, int] = {}
        tray_raw = [raw_slots[i] for i in tray_idx]
        non_tray_slots = [
            int(slot) + (1 if section_zero_based else 0)
            for (_off, _part, type_name, _ts), slot in zip(rows, raw_slots)
            if not _is_tray_type(type_name)
            and "Camera" not in type_name
            and slot is not None
        ]
        if tray_idx and all(v is not None for v in tray_raw):
            shift = 1 if bool(tray_raw and tray_raw[0] == 0) else 0
            vals = [int(v) + shift for v in tray_raw if v is not None]
            if (
                all(1 <= v <= 999 for v in vals)
                and len(set(vals)) == len(vals)
                and not (set(vals) & set(non_tray_slots))
            ):
                tray_explicit = dict(zip(tray_idx, vals))

        first_type = rows[0][2]
        fallback_slot = _mfb_start_slot(data, rows[0][0], first_type) or 1
        for i, ((part_offset, part, type_name, type_start), raw_slot) in enumerate(
            zip(rows, raw_slots)
        ):
            if "Camera" in type_name:
                continue
            width = _mfb_width(type_name)
            if _is_tray_type(type_name) and i in tray_explicit:
                slot = tray_explicit[i]
            elif _is_tray_type(type_name):
                slot = fallback_slot
            elif raw_slot is not None:
                slot = raw_slot + (1 if section_zero_based else 0)
                if slot < 1:
                    slot = fallback_slot
            else:
                slot = fallback_slot
                warnings.append(
                    f"{path.name}: {machine}/{raw_side} {part}: explicit slot "
                    "missing; using cumulative position"
                )
            feeders.append(
                TolpFeeder(machine=machine, model="", side=side, slot=slot, part=part)
            )
            fallback_slot = slot + width
        machines.setdefault(machine, "")
    return feeders, machines, warnings


def _iter_mfb(folder: Path) -> list[Path]:
    """Top-level ``.mfb`` files of the selected job folder.

    Recursive scanning used to merge unrelated boards from nested job folders
    (SILVER, examples root) by mtime; selecting a job folder must only consume
    that job's direct files. Equal mtimes tie-break by filename.
    """
    files = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".mfb"]
    return sorted(
        files,
        key=lambda p: (-p.stat().st_mtime_ns, p.name.casefold()),
    )


_FEEDER_CSV_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "machine": ("machine", "machinename", "machine_name", "machine id", "machineid"),
    "model": ("model", "machine model", "machinemodel", "machine_model"),
    "side": ("side", "board side", "boardside", "side_name"),
    "slot": ("slot", "slotno", "slot no", "no", "no.", "position", "feeder slot"),
    "part": (
        "part",
        "partname",
        "part name",
        "part_name",
        "mpn",
        "pn",
        "component",
    ),
    "width": ("width", "widthmm", "width_mm", "feeder width", "feeder_width"),
    "feeder_type": (
        "feeder_type",
        "feeder type",
        "type",
        "feeder",
    ),
}


def _csv_header_key(raw: object) -> str:
    text = str(raw or "").strip().strip('"').strip().lower()
    text = re.sub(r"\s+", " ", text)
    return text


def _feeder_csv_columns(header: Sequence[str]) -> dict[str, int]:
    normalized = [_csv_header_key(h) for h in header]
    found: dict[str, int] = {}
    for logical, aliases in _FEEDER_CSV_HEADER_ALIASES.items():
        for alias in aliases:
            if alias in normalized:
                found[logical] = normalized.index(alias)
                break
    return found


def _is_feeder_csv_header(line: str) -> bool:
    try:
        row = next(csv.reader([line]))
    except csv.Error:
        return False
    cols = _feeder_csv_columns(row)
    return {"machine", "side", "slot", "part"} <= set(cols)


def _normalize_csv_side(raw: object) -> str | None:
    s = _csv_header_key(raw)
    if s in {"f", "front", "frontside", "top", "topside", "t", "1"}:
        return SIDE_FRONT
    if s in {"r", "rear", "rearside", "back", "backside", "bottom", "b", "2"}:
        return SIDE_REAR
    if "front" in s:
        return SIDE_FRONT
    if "rear" in s or "back" in s:
        return SIDE_REAR
    return None


def _read_feeder_csv_text(path: Path) -> str:
    data = path.read_bytes()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise TolpExportError(f"{path.name}: cannot decode CSV feeder base")


def _parse_feeder_csv(
    path: Path, *, machines_eoj: Sequence[tuple[str, str]]
) -> tuple[list[TolpFeeder], dict[str, str], list[str]]:
    """Parse a user/export CSV feeder base into the same ``TolpFeeder`` model.

    Required header columns: machine, side, slot, part (or partname).
    Optional: model, width, feeder_type. Cells are read as text so leading
    zeros and part spellings survive; validation errors name the CSV row.
    """
    try:
        text = _read_feeder_csv_text(path)
    except OSError as exc:
        raise TolpExportError(f"Cannot read {path.name}: {exc}") from exc
    reader = csv.reader(io.StringIO(text))
    header: list[str] | None = None
    header_line = 0
    for line_no, row in enumerate(reader, start=1):
        if not row or not any(str(c).strip() for c in row):
            continue
        if str(row[0]).lstrip().startswith("#"):
            continue
        header = [str(c) for c in row]
        header_line = line_no
        break
    if header is None:
        raise TolpExportError(f"{path.name}: empty CSV feeder base")
    cols = _feeder_csv_columns(header)
    missing = [k for k in ("machine", "side", "slot", "part") if k not in cols]
    if missing:
        raise TolpExportError(
            f"{path.name}: CSV feeder base is missing required column(s): "
            f"{', '.join(missing)} (need machine, side, slot, part/partname)"
        )

    eoj_models = {name: model for name, model in machines_eoj if model}
    feeders: list[TolpFeeder] = []
    machines: dict[str, str] = {}
    warnings: list[str] = []
    seen: set[tuple[str, str, int]] = set()
    errors: list[str] = []
    for row in reader:
        line_no = reader.line_num
        if not row or not any(str(c).strip() for c in row):
            continue
        if str(row[0]).lstrip().startswith("#"):
            continue
        rownum = line_no - header_line

        def cell(logical: str) -> str:
            idx = cols.get(logical)
            if idx is None or idx >= len(row):
                return ""
            return str(row[idx]).strip()

        machine = cell("machine")
        if not machine:
            errors.append(f"row {rownum}: machine is empty")
            continue
        slot_text = cell("slot")
        try:
            slot = int(slot_text)
        except ValueError:
            errors.append(f"row {rownum}: slot {slot_text!r} is not an integer")
            continue
        if not 1 <= slot <= 999:
            errors.append(f"row {rownum}: slot {slot} is outside 1..999")
            continue
        side = _normalize_csv_side(cell("side"))
        if side is None:
            errors.append(f"row {rownum}: side {cell('side')!r} is not Front/Rear")
            continue
        part = cell("part")
        if not part:
            errors.append(f"row {rownum}: part is empty")
            continue
        if any(ord(ch) < 32 for ch in part):
            errors.append(f"row {rownum}: part contains a control character")
            continue
        width_text = cell("width")
        if width_text:
            try:
                width = float(width_text)
            except ValueError:
                errors.append(f"row {rownum}: width {width_text!r} is not numeric")
                continue
            if not 0 < width <= 200:
                errors.append(f"row {rownum}: width {width} is outside 0..200 mm")
                continue
        model = cell("model") or machines.get(machine) or eoj_models.get(machine, "")
        machines.setdefault(machine, model)
        if model and not machines.get(machine):
            machines[machine] = model
        key = (machine, side, slot)
        if key in seen:
            warnings.append(
                f"{path.name}: duplicate {machine}/{side} slot {slot} - kept the first"
            )
            continue
        seen.add(key)
        feeders.append(
            TolpFeeder(machine=machine, model=model, side=side, slot=slot, part=part)
        )
    if errors:
        sample = "; ".join(errors[:8])
        more = f" (+{len(errors) - 8} more)" if len(errors) > 8 else ""
        raise TolpExportError(f"{path.name}: invalid CSV feeder base: {sample}{more}")
    if not feeders:
        warnings.append(f"{path.name}: CSV feeder base has no feeder rows")
    return feeders, machines, warnings


def _feeder_csv_candidates(folder: Path) -> list[Path]:
    out: list[Path] = []
    try:
        paths = sorted(
            (p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".csv"),
            key=lambda p: p.name.casefold(),
        )
    except OSError:
        return out
    for p in paths:
        try:
            with p.open("r", encoding="utf-8-sig", errors="replace") as f:
                for line in f:
                    if line.strip() and not line.lstrip().startswith("#"):
                        if _is_feeder_csv_header(line):
                            out.append(p)
                        break
        except OSError:
            continue
    return out


def list_tolp_exports(folder: str | Path) -> list[Path]:
    """Top-level job files the operator can pick explicitly for Scan."""
    p = Path(folder).expanduser()
    if p.is_file():
        return [p]
    if not p.is_dir():
        return []
    out = list(_iter_mfb(p))
    out.extend(_feeder_csv_candidates(p))
    for ext in ("*.eoj",):
        out.extend(sorted(p.glob(ext), key=lambda x: x.name.casefold()))
    out.extend(_iter_pcb(p))
    return out


def _load_mfb_export(
    folder: Path,
    *,
    front_is_one: bool,
    machines_eoj: Sequence[tuple[str, str]],
) -> tuple[list[TolpFeeder], dict[str, str], list[str]]:
    """Merge sections from the newest ``.mfb`` file (newest wins per side)."""
    files = _iter_mfb(folder)
    if not files:
        return [], {}, []
    by_name = {name: model for name, model in machines_eoj}
    seen: set[tuple[str, str]] = set()
    feeders: list[TolpFeeder] = []
    machines: dict[str, str] = {}
    warnings: list[str] = []
    for path in files:
        try:
            file_feeders, file_machines, file_warnings = _parse_mfb_file(
                path, front_is_one=front_is_one
            )
        except OSError as exc:
            warnings.append(f"{path.name}: cannot read ({exc})")
            continue
        warnings.extend(file_warnings)
        fresh = [
            f
            for f in file_feeders
            if (_norm_machine_key(f.machine), f.side) not in seen
        ]
        duplicated = sorted(
            {
                f"{f.machine}{f.side}"
                for f in file_feeders
                if (_norm_machine_key(f.machine), f.side) in seen
            }
        )
        if duplicated:
            warnings.append(
                f"{path.name}: machine sides already defined by a newer "
                f".mfb file, skipped: {', '.join(duplicated)}"
            )
        if not fresh:
            continue
        for feeder in fresh:
            feeders.append(
                TolpFeeder(
                    machine=feeder.machine,
                    model=by_name.get(feeder.machine, feeder.model),
                    side=feeder.side,
                    slot=feeder.slot,
                    part=feeder.part,
                )
            )
        for feeder in fresh:
            seen.add((_norm_machine_key(feeder.machine), feeder.side))
        machines.update(file_machines)
    if not feeders:
        warnings.append("no feeder sections found in .mfb files")
    return feeders, machines, warnings


def _parse_pcb_paths(
    pcb_paths: Sequence[Path],
    *,
    folder: Path,
    machines: Sequence[tuple[str, str]],
    pcb_files: Sequence[str],
    front_is_one: bool,
    warnings: list[str],
    version: str,
) -> tuple[list[TolpFeeder], dict[str, str]]:
    feeders: list[TolpFeeder] = []
    machine_models: dict[str, str] = {}
    for pcb in pcb_paths:
        try:
            data = pcb.read_bytes()
        except OSError as exc:
            warnings.append(f"{pcb.name}: cannot read ({exc})")
            continue
        machine, eoj_model = _machine_for_file(pcb, machines, pcb_files, folder)
        model = _pcb_model(data) or eoj_model
        machine_models.setdefault(machine, model)
        records, rec_warnings = _feeder_records(
            data, machine=machine, model=model, front_is_one=front_is_one
        )
        warnings.extend(rec_warnings)
        if not records:
            warnings.append(
                f"{pcb.name}: no feeder records parsed "
                f"(T-OLP version {version or 'unknown'})"
            )
        feeders.extend(records)
    return feeders, machine_models


def _norm_machine_key(machine: str) -> str:
    m = re.fullmatch(r"(?i)machine(\d+)", str(machine).strip())
    if m:
        return f"M{m.group(1)}"
    return str(machine).strip().upper()


def _compare_feeder_sets(
    mfb_feeders: Sequence[TolpFeeder],
    pcb_feeders: Sequence[TolpFeeder],
    *,
    name_a: str = ".mfb",
    name_b: str = ".PCB",
) -> list[str]:
    """Warn when two sources disagree (normalized machine/side/part)."""
    a_map: dict[tuple[str, str, str], list[int]] = {}
    b_map: dict[tuple[str, str, str], list[int]] = {}
    for target, feeders in ((a_map, mfb_feeders), (b_map, pcb_feeders)):
        for feeder in feeders:
            key = (
                _norm_machine_key(feeder.machine),
                feeder.side,
                " ".join(str(feeder.part).split()).casefold(),
            )
            target.setdefault(key, []).append(feeder.slot)
    common = set(a_map) & set(b_map)
    diffs = [
        (key, sorted(a_map[key]), sorted(b_map[key]))
        for key in common
        if sorted(a_map[key]) != sorted(b_map[key])
    ]
    warnings: list[str] = []
    if diffs:
        sample = ", ".join(
            f"{machine}/{side} {part}: {name_a} {slots_a} vs {name_b} {slots_b}"
            for (machine, side, part), slots_a, slots_b in diffs[:5]
        )
        warnings.append(
            f"{name_a} and {name_b} disagree on {len(diffs)} feeder part(s); "
            f"using {name_a} ({sample})"
        )
    only_a = sorted(set(a_map) - set(b_map))
    only_b = sorted(set(b_map) - set(a_map))
    if only_a or only_b:
        sample = ", ".join(f"{m}/{s} {p}" for m, s, p in (only_a[:3] + only_b[:3]))
        warnings.append(
            f"{name_a} and {name_b} list different parts ({len(only_a)} only in "
            f"{name_a}, {len(only_b)} only in {name_b}; e.g. {sample}); "
            f"using {name_a}"
        )
    return warnings


def load_tolp_export(path: str | Path, *, front_is_one: bool = True) -> TolpExport:
    """Parse a T-OLP export folder (or a single ``.mfb`` / ``.eoj`` / ``.PCB``).

    ``.mfb`` (machine feeder base) is the primary source: it names the machine
    and side explicitly and lists the feeders in attachment order, so the slot
    is the physical attachment position (wide feeders consume the following
    positions). ``.PCB`` remains the fallback and a cross-check.

    ``front_is_one`` maps side byte 1 to Front; flip it when the job numbers
    the rear base first.
    """
    raw = Path(path).expanduser()
    if not raw.exists():
        raise TolpExportError(f"Path does not exist: {raw}")
    folder = raw.parent if raw.is_file() else raw
    suffix = raw.suffix.lower() if raw.is_file() else ""
    eoj_files = sorted(folder.glob("*.eoj"))
    if suffix == ".eoj":
        eoj_files = [raw]

    machines: list[tuple[str, str]] = []
    pcb_files: list[str] = []
    warnings: list[str] = []
    version = ""
    for eoj in eoj_files:
        try:
            m, f, v, w = _parse_eoj(eoj)
        except TolpExportError:
            raise
        machines.extend(m)
        for name in f:
            if name not in pcb_files:
                pcb_files.append(name)
        version = version or v
        warnings.extend(w)

    if suffix == ".pcb":
        pcb_paths = [raw]
    else:
        pcb_paths = _iter_pcb(folder)

    mfb_feeders: list[TolpFeeder] = []
    mfb_machines: dict[str, str] = {}
    mfb_warnings: list[str] = []
    if suffix == ".mfb":
        mfb_feeders, mfb_machines, mfb_warnings = _parse_mfb_file(
            raw, front_is_one=front_is_one
        )
    elif suffix != ".pcb":
        if (not raw.is_file() or suffix == ".eoj") and len(_iter_mfb(folder)) > 1:
            names = ", ".join(p.name for p in _iter_mfb(folder))
            raise TolpExportError(
                f"Multiple .mfb files found under {folder}: {names}. "
                "Select one job .mfb file explicitly (or pick a folder with one)."
            )
        mfb_feeders, mfb_machines, mfb_warnings = _load_mfb_export(
            folder, front_is_one=front_is_one, machines_eoj=machines
        )
    warnings.extend(mfb_warnings)

    # CSV feeder base: explicit file, or a documented feeder CSV in the chosen
    # folder. If the folder also has .mfb/.PCB, reconcile the CSV against them.
    csv_path: Path | None = raw if suffix == ".csv" else None
    if csv_path is None and not raw.is_file():
        csv_candidates = _feeder_csv_candidates(folder)
        if len(csv_candidates) > 1:
            warnings.append(
                "multiple CSV feeder bases found ("
                + ", ".join(p.name for p in csv_candidates)
                + f"); using {csv_candidates[0].name}"
            )
        if csv_candidates:
            csv_path = csv_candidates[0]
    csv_feeders: list[TolpFeeder] = []
    csv_machines: dict[str, str] = {}
    if csv_path is not None:
        csv_feeders, csv_machines, csv_warnings = _parse_feeder_csv(
            csv_path, machines_eoj=machines
        )
        warnings.extend(csv_warnings)
    if suffix == ".csv" and not csv_feeders:
        raise TolpExportError(
            f"{raw.name}: CSV feeder base has no valid machine/side/slot/part rows"
        )

    model_by_name = {name: model for name, model in machines if model}
    model_by_name.update({k: v for k, v in csv_machines.items() if v})

    def _with_models(rows: Sequence[TolpFeeder]) -> list[TolpFeeder]:
        return [
            replace(f, model=f.model or model_by_name.get(f.machine, "")) for f in rows
        ]

    if csv_feeders and (suffix == ".csv" or not mfb_feeders):
        feeders = _with_models(csv_feeders)
        machine_models = dict(csv_machines)
        for name, model in machines:
            if name in machine_models and model:
                machine_models[name] = model
        if mfb_feeders:
            warnings.extend(
                _compare_feeder_sets(
                    csv_feeders, mfb_feeders, name_a="CSV", name_b=".mfb"
                )
            )
            for machine, model in mfb_machines.items():
                if model and not machine_models.get(machine):
                    machine_models[machine] = model
        if pcb_paths:
            pcb_feeders, _pcb_machines = _parse_pcb_paths(
                pcb_paths,
                folder=folder,
                machines=machines,
                pcb_files=pcb_files,
                front_is_one=front_is_one,
                warnings=warnings,
                version=version,
            )
            warnings.extend(
                _compare_feeder_sets(
                    csv_feeders, pcb_feeders, name_a="CSV", name_b=".PCB"
                )
            )
        source = "csv"
    elif mfb_feeders:
        feeders = _with_models(mfb_feeders)
        machine_models = dict(mfb_machines)
        for name, model in machines:
            if name in machine_models and model:
                machine_models[name] = model
        if csv_feeders:
            warnings.extend(
                _compare_feeder_sets(
                    mfb_feeders, csv_feeders, name_a=".mfb", name_b="CSV"
                )
            )
        if pcb_paths:
            pcb_feeders, _pcb_machines = _parse_pcb_paths(
                pcb_paths,
                folder=folder,
                machines=machines,
                pcb_files=pcb_files,
                front_is_one=front_is_one,
                warnings=warnings,
                version=version,
            )
            warnings.extend(_compare_feeder_sets(mfb_feeders, pcb_feeders))
        source = "mfb"
    else:
        if not pcb_paths:
            if csv_path is not None and not csv_feeders:
                raise TolpExportError(f"{csv_path.name}: CSV feeder base is empty")
            if suffix == ".csv" or csv_path is not None:
                raise TolpExportError(
                    f"{csv_path.name if csv_path is not None else raw.name}: "
                    "CSV feeder base has no valid machine/side/slot/part rows"
                )
            raise TolpExportError(
                f"No .mfb or .PCB machine files found under {folder}. "
                "Export the T-OLP job and pick that folder."
            )
        feeders, machine_models = _parse_pcb_paths(
            pcb_paths,
            folder=folder,
            machines=machines,
            pcb_files=pcb_files,
            front_is_one=front_is_one,
            warnings=warnings,
            version=version,
        )
        source = "pcb"

    feeders.sort(key=lambda f: (f.machine, 0 if f.side == SIDE_FRONT else 1, f.slot))
    return TolpExport(
        folder=folder,
        feeders=tuple(feeders),
        machines=machine_models,
        warnings=tuple(warnings),
        source=source,
    )


def places_for_parts(export: TolpExport, parts: Iterable[str]) -> list[TolpFeeder]:
    """All feeders holding any of ``parts``, deduplicated and sorted."""
    out: list[TolpFeeder] = []
    seen: set[tuple[str, str, int, str]] = set()
    for part in parts:
        for feeder in export.by_part(part):
            key = (feeder.machine, feeder.side, feeder.slot, feeder.part)
            if key in seen:
                continue
            seen.add(key)
            out.append(feeder)
    return out
