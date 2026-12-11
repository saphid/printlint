"""Offline import of PrusaSlicer, OrcaSlicer and Bambu Studio settings into a printlint profile.

The importer reads files the slicer has already written; it never runs a slicer or fetches
presets. It maps the settings printlint uses (nozzle, bed size and height, bed exclusion area,
layer height, wall line width, wall loops, infill, support threshold angle, filament type and
density) into the same ``{"printer", "material", "process"}`` tables as a
printlint TOML profile, so they follow the same precedence and validation.

Supported sources:

* PrusaSlicer ``.ini``: *File > Export > Export Config* (one flat file), and config bundles
  (``[printer:..]``, ``[print:..]``, ``[filament:..]`` sections; the preset named in
  ``[presets]`` is used, or the only one of its kind; ``inherits`` between presets in the same
  bundle are followed; a selected preset the bundle does not hold is never swapped for another).
* OrcaSlicer / Bambu Studio preset ``.json`` files (machine, process, filament), or a directory
  holding up to one of each, for example copied from the slicer's ``user/<id>/`` folder.
* Project ``.3mf`` and sliced ``.gcode.3mf`` files: Bambu Studio / OrcaSlicer
  ``Metadata/project_settings.config`` and PrusaSlicer ``Metadata/Slic3r_PE.config``. These are
  fully flattened, so they are the most complete source.

Not supported: resolving ``inherits`` against the slicer's installed system presets (a user
preset ``.json`` only stores the settings changed from its parent, so missing settings fall
back to printlint defaults and a note says so); zipped preset bundles (``.orca_printer``,
``.bbscfg``, ``.bbsflmt``; unzip them and pass the folder); plain ``.gcode`` config blocks;
Cura profiles; and any live slicer or cloud API.
"""

from __future__ import annotations

import json
import lzma
import math
import re
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .gcode.metadata import _material_family, _normalize_printer_model
from .profiles import MAX_PROFILE_BYTES, PRINTER_PROFILES, read_profile_text

MAX_INI_LINES = 200_000
MAX_INI_SECTIONS = 5_000
MAX_INHERITS_DEPTH = 8
MAX_DIR_FILES = 32
MAX_3MF_ENTRIES = 10_000
MAX_BED_POINTS = 1_000
MAX_EXCLUSION_BOXES = 256
UNSUPPORTED_BUNDLE_SUFFIXES = (".orca_printer", ".orca_filament", ".bbscfg", ".bbsflmt", ".zip")

_KEY_RE = re.compile(r"[A-Za-z0-9_]{1,80}")
_NOZZLE_IN_NAME_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:mm\s*)?nozzle", re.IGNORECASE)
_KINDS = ("machine", "filament", "process")


@dataclass(frozen=True)
class SlicerLayer:
    """The slicer's fixed layer height and the nozzle it was set for.

    The slicer prints this layer height, so :func:`printlint.profiles.resolve_profile` widens the
    layer height range to include it, but only while the effective nozzle is this nozzle.
    """

    layer_height_mm: float
    nozzle_mm: float


@dataclass(frozen=True)
class ImportedProfile:
    """Normalized ``{"printer", "material", "process"}`` tables plus human-readable notes.

    ``slicer_layer`` is import provenance, not a profile setting, so it is kept out of ``data``.
    """

    data: dict[str, Any]
    notes: tuple[str, ...]
    source_format: str
    slicer_layer: SlicerLayer | None = None


@dataclass
class _Preset:
    kind: str  # machine | filament | process | project (all kinds flattened)
    values: dict[str, Any]
    label: str
    partial: bool = False  # OrcaSlicer/Bambu user presets store only the settings changed from their parent


# --- Readers -------------------------------------------------------------------


def _parse_ini(text: str, name: str, *, semicolon_keys: bool = False) -> dict[str, dict[str, str]]:
    """Parse PrusaSlicer ``key = value`` INI (optionally ``; key = value`` 3MF config) into sections."""
    sections: dict[str, dict[str, str]] = {"": {}}
    cur = ""
    for i, line in enumerate(text.splitlines()):
        if i >= MAX_INI_LINES:
            raise ValueError(f"{name}: more than {MAX_INI_LINES} lines")
        s = line.strip()
        if not s:
            continue
        if s[0] in "#;":
            if not semicolon_keys or s[0] != ";":
                continue
            s = s[1:].strip()
        if s.startswith("[") and s.endswith("]"):
            cur = s[1:-1].strip()
            if cur not in sections and len(sections) >= MAX_INI_SECTIONS:
                raise ValueError(f"{name}: more than {MAX_INI_SECTIONS} sections")
            sections.setdefault(cur, {})
            continue
        key, sep, val = s.partition("=")
        key = key.strip()
        if sep and _KEY_RE.fullmatch(key):
            sections[cur][key] = val.strip()
    return sections


def _strip_quotes(s: str) -> str:
    s = s.strip()
    return s[1:-1] if len(s) >= 2 and s[0] == s[-1] == '"' else s


def _bundle_preset(
    sections: dict[str, dict[str, str]], kind: str, name: str, notes: list[str]
) -> tuple[dict[str, str], str] | None:
    """Pick one ``[kind:Name]`` preset from a PrusaSlicer bundle and merge its in-bundle ``inherits`` chain.

    A ``[presets]`` selection is never swapped for another preset: if it names a preset that is not in the
    bundle (a system preset), a printer or filament selection is an error and a print selection is noted.
    """
    prefix = f"{kind}:"
    names = [s[len(prefix) :] for s in sections if s.startswith(prefix)]
    selected = _strip_quotes(sections.get("presets", {}).get(kind, ""))
    if selected and selected not in names:
        if kind in ("printer", "filament"):
            raise ValueError(
                f"{name}: [presets] selects {kind} preset '{selected}', which is not stored in this bundle "
                "(a bundle only holds user presets, not system presets); export the active settings with "
                "File > Export > Export Config and pass that file instead"
            )
        notes.append(
            f"{name}: [presets] selects {kind} preset '{selected}', which is not stored in this bundle; "
            "layer height, walls and infill use printlint defaults (File > Export > Export Config has them)"
        )
        return None
    if not names:
        return None
    if selected not in names:
        if len(names) > 1:
            shown = ", ".join(sorted(names)[:8])
            raise ValueError(
                f"{name}: bundle has {len(names)} {kind} presets and no [presets] selection ({shown}); "
                "export a single config (File > Export > Export Config) instead"
            )
        selected = names[0]

    def merged(preset: str, depth: int, seen: frozenset[str]) -> dict[str, str]:
        if depth > MAX_INHERITS_DEPTH or preset in seen:
            raise ValueError(f"{name}: {kind} preset inherits chain is too deep or circular at '{preset}'")
        own = sections.get(prefix + preset)
        if own is None:
            return {}
        out: dict[str, str] = {}
        for parent in (p for p in (_strip_quotes(x) for x in own.get("inherits", "").split(";")) if p):
            out.update(merged(parent, depth + 1, seen | {preset}))
        out.update(own)
        return out

    return merged(selected, 0, frozenset()), selected


def _read_prusa_ini(text: str, name: str, notes: list[str], *, semicolon_keys: bool = False) -> list[_Preset]:
    sections = _parse_ini(text, name, semicolon_keys=semicolon_keys)
    presets: list[_Preset] = []
    for kind, ours in (("printer", "machine"), ("filament", "filament"), ("print", "process")):
        picked = _bundle_preset(sections, kind, name, notes)
        if picked is not None:
            presets.append(_Preset(ours, picked[0], picked[1]))
    if presets:
        return presets
    flat = sections.get("", {})
    if not flat:
        raise ValueError(f"{name}: no PrusaSlicer settings found (expected 'key = value' lines)")
    label = flat.get("printer_settings_id") or name
    return [_Preset("project", dict(flat), label)]


def _loads_json(raw: str | bytes, name: str) -> dict[str, Any]:
    try:
        data = json.loads(raw)
    except RecursionError:
        raise ValueError(f"{name}: JSON is nested too deeply") from None
    except ValueError as e:
        raise ValueError(f"{name}: invalid JSON: {e}") from None
    if not isinstance(data, dict):
        raise ValueError(f"{name}: expected a JSON object of slicer settings, got {type(data).__name__}")
    return data


# Keys that only ever appear in one kind of OrcaSlicer / Bambu Studio preset. A user preset stores only the
# settings changed from its parent and often omits "type", so the kind is read from these.
_KIND_ID_KEYS = {"printer_settings_id": "machine", "filament_settings_id": "filament", "print_settings_id": "process"}
_MACHINE_KEY_RE = re.compile(
    r"^(?:printer_|machine_|printable_|bed_|extruder_|retract|nozzle_(?:diameter|type|hrc|volume|height)$|z_hop|"
    r"gcode_flavor$|min_layer_height$|max_layer_height$|change_filament_gcode$|layer_change_gcode$|thumbnails)"
)
_FILAMENT_KEY_RE = re.compile(
    r"^(?:filament_|nozzle_temperature|(?:hot|cool|textured|eng|supertack)_plate_temp|fan_|slow_down_|"
    r"overhang_fan|close_fan|full_fan|additional_cooling|temperature_vitrification|required_nozzle_hrc)"
)
_PROCESS_KEY_RE = re.compile(
    r"^(?:layer_height$|initial_layer_|wall_|inner_wall_|outer_wall_|line_width$|sparse_infill|internal_solid_|"
    r"top_|bottom_|support_|infill_|seam_|brim_|skirt_|ironing_|bridge_|enable_support|raft_|print_sequence)"
)


def _json_kind(data: dict[str, Any], name: str, notes: list[str]) -> str | None:
    """machine | filament | process, from ``type``, the ``*_settings_id`` key, or the settings the preset holds."""
    t = data.get("type")
    if isinstance(t, str) and t.lower() in ("machine", "printer"):
        return "machine"
    if isinstance(t, str) and t.lower() in _KINDS:
        return t.lower()
    by_id = {kind for key, kind in _KIND_ID_KEYS.items() if key in data}
    if len(by_id) == 1:
        return by_id.pop()
    scores = {
        "machine": sum(1 for k in data if _MACHINE_KEY_RE.match(k)),
        "filament": sum(1 for k in data if _FILAMENT_KEY_RE.match(k)),
        "process": sum(1 for k in data if _PROCESS_KEY_RE.match(k)),
    }
    best = max(scores.values())
    winners = [k for k, v in scores.items() if v == best]
    if best > 0 and len(winners) == 1:
        return winners[0]
    notes.append(f"{name}: could not tell whether this is a machine, filament or process preset; skipped")
    return None


def _read_orca_json(text: str, name: str, notes: list[str]) -> list[_Preset]:
    data = _loads_json(text, name)
    label = data.get("name") if isinstance(data.get("name"), str) else name
    kind = _json_kind(data, name, notes)
    return [] if kind is None else [_Preset(kind, data, str(label), partial=True)]


def _read_3mf(path: Path, notes: list[str]) -> tuple[list[_Preset], str]:
    try:
        return _read_3mf_unchecked(path, notes)
    except ValueError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error, lzma.LZMAError, NotImplementedError, RuntimeError, OSError, EOFError) as e:
        # Corrupt, truncated, encrypted or unsupported-compression archives are bad input, not a crash.
        raise ValueError(f"{path.name}: not a readable 3MF/ZIP archive ({type(e).__name__}: {e})") from None


def _read_3mf_unchecked(path: Path, notes: list[str]) -> tuple[list[_Preset], str]:
    with zipfile.ZipFile(path, "r") as zf:
        infos = zf.infolist()
        if len(infos) > MAX_3MF_ENTRIES:
            raise ValueError(f"{path.name}: more than {MAX_3MF_ENTRIES} archive entries")
        by_name = {i.filename.lower(): i for i in infos}
        for member, fmt in (
            ("metadata/project_settings.config", "Bambu Studio/OrcaSlicer project"),
            ("metadata/slic3r_pe.config", "PrusaSlicer project"),
        ):
            info = by_name.get(member)
            if info is None:
                continue
            if info.file_size > MAX_PROFILE_BYTES:
                raise ValueError(f"{path.name}: {info.filename} exceeds the {MAX_PROFILE_BYTES // (1024 * 1024)} MiB cap")
            with zf.open(info, "r") as fh:
                raw = fh.read(MAX_PROFILE_BYTES + 1)
            if len(raw) > MAX_PROFILE_BYTES:
                raise ValueError(f"{path.name}: {info.filename} exceeds the {MAX_PROFILE_BYTES // (1024 * 1024)} MiB cap")
            text = raw.decode("utf-8-sig", errors="replace")
            if fmt.startswith("PrusaSlicer"):
                return _read_prusa_ini(text, f"{path.name}:{info.filename}", notes, semicolon_keys=True), fmt
            data = _loads_json(text, f"{path.name}:{info.filename}")
            label = data.get("printer_settings_id") if isinstance(data.get("printer_settings_id"), str) else path.name
            return [_Preset("project", data, str(label))], fmt
    raise ValueError(
        f"{path.name}: no slicer settings inside (expected Metadata/project_settings.config or Metadata/Slic3r_PE.config); "
        "save it as a project from Bambu Studio, OrcaSlicer or PrusaSlicer"
    )


def _read_file(path: Path, notes: list[str]) -> tuple[list[_Preset], str]:
    suf = path.suffix.lower()
    if suf in UNSUPPORTED_BUNDLE_SUFFIXES:
        raise ValueError(f"{path.name}: zipped preset bundles are not read directly; unzip it and pass the folder")
    if suf == ".3mf":
        return _read_3mf(path, notes)
    text = read_profile_text(path)
    if suf == ".config" and text.lstrip().startswith("{"):
        # A project_settings.config pulled out of a Bambu Studio / OrcaSlicer 3MF: complete, flattened settings.
        data = _loads_json(text, path.name)
        label = data.get("printer_settings_id") if isinstance(data.get("printer_settings_id"), str) else path.name
        return [_Preset("project", data, str(label))], "Bambu Studio/OrcaSlicer project"
    if suf == ".json":
        return _read_orca_json(text, path.name, notes), "OrcaSlicer/Bambu Studio JSON"
    if suf in (".ini", ".config"):
        return _read_prusa_ini(text, path.name, notes), "PrusaSlicer INI"
    raise ValueError(f"{path.name}: unsupported slicer profile type (use .ini, .json, .3mf or a folder of them)")


def _read_dir(path: Path, notes: list[str]) -> tuple[list[_Preset], str]:
    files: list[Path] = []
    for depth_glob in ("*", "*/*"):
        for f in sorted(path.glob(depth_glob)):
            if f.is_file() and f.suffix.lower() in (".json", ".ini"):
                files.append(f)
                if len(files) > MAX_DIR_FILES:
                    raise ValueError(f"{path.name}: more than {MAX_DIR_FILES} .json/.ini files; point at a smaller folder")
    if not files:
        raise ValueError(f"{path.name}: folder has no slicer .json or .ini presets")
    presets: list[_Preset] = []
    for f in files:
        presets.extend(_read_file(f, notes)[0])
    return presets, "slicer preset folder"


# --- Value parsing ----------------------------------------------------------------


def _first(raw: Any) -> str | None:
    """First per-extruder value as a string (JSON arrays and comma/semicolon lists)."""
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if raw is None or isinstance(raw, (dict, list)):
        return None
    s = _strip_quotes(str(raw).strip())
    return s or None


def _first_item(raw: Any) -> str | None:
    """First entry of a per-extruder value, also splitting PrusaSlicer's ``0.4,0.4`` / ``PLA;PETG`` lists."""
    s = _first(raw)
    if s is None:
        return None
    s = _strip_quotes(re.split(r"[,;]", s, maxsplit=1)[0].strip())
    return s or None


def _float(raw: Any, key: str, label: str) -> float | None:
    s = _first_item(raw)
    if s is None or s.lower() in ("nil", "none"):
        return None
    try:
        v = float(s.rstrip("%"))
    except ValueError:
        raise ValueError(f"{label}: {key} = {s!r} is not a number") from None
    if not math.isfinite(v):
        raise ValueError(f"{label}: {key} = {s!r} is not finite")
    return v


def _point_tokens(raw: Any, key: str, label: str) -> list[str]:
    """``XxY`` tokens from a JSON list (whose entries may themselves be comma-joined) or a comma-joined string."""
    items = raw if isinstance(raw, list) else [raw]
    tokens: list[str] = []
    for item in items:
        if isinstance(item, (dict, list)):
            raise ValueError(f"{label}: {key} entry {item!r} is not 'XxY'")
        for tok in str(item).split(","):
            tok = tok.strip()
            if tok:
                tokens.append(tok)
        if len(tokens) > MAX_BED_POINTS:
            raise ValueError(f"{label}: {key} has more than {MAX_BED_POINTS} points")
    return tokens


def _points(raw: Any, key: str, label: str) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for item in _point_tokens(raw, key, label):
        a, sep, b = item.lower().partition("x")
        try:
            x, y = float(a), float(b)
        except ValueError:
            raise ValueError(f"{label}: {key} point {item!r} is not 'XxY'") from None
        if not sep or not (math.isfinite(x) and math.isfinite(y)):
            raise ValueError(f"{label}: {key} point {item!r} is not 'XxY'")
        pts.append((x, y))
    return pts


def _bbox(pts: list[tuple[float, float]]) -> tuple[float, float, float, float]:
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _exclusion_boxes(pts: list[tuple[float, float]], label: str, notes: list[str]) -> list[tuple[float, float, float, float]] | None:
    """Exact axis-aligned boxes covering a slicer ``bed_exclude_area`` polygon, or ``None`` (with a note).

    The slicer stores one polygon. It may trace an outer ring and then an inner ring joined by a bridge edge
    that is walked once in each direction (Anycubic Kobra 3: a 2 mm keep-out border around the whole bed).
    Bridge edges cancel; what is left is filled with the even-odd rule, so holes stay printable. Only
    rectilinear polygons are converted; printlint's exclusion zones are axis-aligned boxes.
    """
    if len(pts) < 3:
        notes.append(f"{label}: bed_exclude_area has fewer than 3 points; ignored")
        return None
    edges: dict[tuple[tuple[float, float], tuple[float, float]], int] = {}
    for a, b in zip(pts, pts[1:] + pts[:1], strict=True):
        if a == b:
            continue
        if edges.get((b, a), 0) > 0:
            edges[(b, a)] -= 1
        else:
            edges[(a, b)] = edges.get((a, b), 0) + 1
    live = [e for e, n in edges.items() for _ in range(n)]
    if not live:
        notes.append(f"{label}: bed_exclude_area encloses no area; ignored")
        return None
    if any(a[0] != b[0] and a[1] != b[1] for a, b in live):
        notes.append(
            f"{label}: bed_exclude_area is not made of axis-aligned edges, so it was not imported "
            "(add exclusion_zones_mm boxes to a printlint TOML profile instead)"
        )
        return None
    vertical = [(a[0], min(a[1], b[1]), max(a[1], b[1])) for a, b in live if a[0] == b[0]]
    ys = sorted({y for _, y0, y1 in vertical for y in (y0, y1)})
    boxes: list[tuple[float, float, float, float]] = []
    open_boxes: dict[tuple[float, float], float] = {}  # (x0, x1) -> y0 of a box still growing upwards
    for y_lo, y_hi in zip(ys[:-1], ys[1:], strict=True):
        cy = 0.5 * (y_lo + y_hi)
        xs = sorted(x for x, y0, y1 in vertical if y0 < cy < y1)
        if len(xs) % 2:
            notes.append(f"{label}: bed_exclude_area is not a closed outline; not imported")
            return None
        spans = {(x0, x1) for x0, x1 in zip(xs[0::2], xs[1::2], strict=True) if x1 > x0}
        for span in list(open_boxes):
            if span not in spans:
                boxes.append((span[0], open_boxes.pop(span), span[1], y_lo))
        for span in spans:
            open_boxes.setdefault(span, y_lo)
        if len(boxes) + len(open_boxes) > MAX_EXCLUSION_BOXES:
            notes.append(f"{label}: bed_exclude_area needs more than {MAX_EXCLUSION_BOXES} boxes; not imported")
            return None
    if ys:
        boxes.extend((span[0], y0, span[1], ys[-1]) for span, y0 in open_boxes.items())
    if not boxes:
        notes.append(f"{label}: bed_exclude_area encloses no area; ignored")
        return None
    return sorted(boxes)


def _pick(values: dict[str, Any], *keys: str) -> tuple[str, Any] | tuple[None, None]:
    for k in keys:
        if k in values and _first(values[k]) is not None:
            return k, values[k]
    return None, None


def _material_base(ftype: str, names: str) -> str | None:
    fam = _material_family(ftype)
    if fam == "pla":
        return "pla_silk" if "silk" in f"{ftype} {names}".lower() else "pla"
    if fam == "abs_asa":
        return "asa" if "asa" in ftype.lower() else "abs"
    return fam if fam in ("petg", "tpu") else None


# Exact model names only. Broader matching (any "Ender-3", any "Voron 2.4") would import the wrong bed for
# an Ender-3 S1 Plus or a Voron 2.4 250 whose user preset does not store the bed size.
_IMPORT_MODELS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\ba1[\s_-]*mini\b"), "a1mini"),
    (re.compile(r"\bp2s\b"), "p2s"),
    (re.compile(r"\bp1s\b"), "p1s"),
    (re.compile(r"\bx1[\s_-]*carbon\b|\bx1c\b|\bx1e\b|\bbambu[\s_-]*lab[\s_-]*x1\b"), "x1c"),
    (re.compile(r"\bbambu[\s_-]*lab[\s_-]*a1\b"), "a1"),
    (re.compile(r"\bmk4(?:s|is)?\b"), "mk4"),
    (re.compile(r"\bvoron[\s_-]*2\.?4(?:[\s_-]*r2)?[\s_-]*350\b"), "voron24_350"),
)
_ENDER3_RE = re.compile(r"\bender[\s_-]*3(?:[\s_-]*(?:pro|v2[\s_-]*neo|v2|neo))?")
# What may follow an exact Ender-3 / Pro / V2 / Neo name: nothing, a nozzle size, or a "(...)"/"@..." suffix.
_ENDER3_TAIL_RE = re.compile(r"\s*(?:$|\d+(?:\.\d+)?\s*(?:mm\s*)?nozzle\b|[(@])")


def _import_model(name: str) -> str | None:
    """The built-in printer whose hardware exactly matches this slicer printer name, else ``None``."""
    low = name.strip().lower()
    for pattern, base in _IMPORT_MODELS:
        if pattern.search(low):
            return base
    m = _ENDER3_RE.search(low)
    if m and _ENDER3_TAIL_RE.match(low, m.end()):
        return "ender3"
    return None


def _line_width(
    flat: dict[str, Any], nozzle: float | None, layer: float | None, label: str, notes: list[str]
) -> float | None:
    """Wall line width the slicer prints, following its 0 (auto) fallbacks and percent bases.

    OrcaSlicer / Bambu Studio: ``inner_wall_line_width``, 0 falls back to ``line_width``; ``%`` is of the nozzle.
    PrusaSlicer: ``perimeter_extrusion_width``, 0 falls back to ``extrusion_width``, 0 again is automatic
    (1.125 x nozzle); ``%`` is of the layer height.
    """
    chain = (
        ("inner_wall_line_width", "nozzle"),
        ("line_width", "nozzle"),
        ("perimeter_extrusion_width", "layer"),
        ("extrusion_width", "layer"),
    )
    auto: list[str] = []
    for key, pct_base in chain:
        s = _first_item(flat.get(key))
        if s is None or s.lower() in ("nil", "none"):
            continue
        v = _float(s, key, label)
        if v is None:
            continue
        if v < 0:
            raise ValueError(f"{label}: {key} = {s!r} must not be negative")
        if v == 0:
            auto.append(key)
            continue
        if s.endswith("%"):
            base = nozzle if pct_base == "nozzle" else layer
            if base is None:
                notes.append(f"{label}: {key} = {s} is a percentage of the {pct_base} height/diameter, which is unknown; ignored")
                return None
            return round(base * v / 100.0, 4)
        return v
    if auto and auto[-1] in ("perimeter_extrusion_width", "extrusion_width") and nozzle is not None:
        lw = round(1.125 * nozzle, 4)
        notes.append(f"{label}: {', '.join(auto)} = 0 (automatic); using PrusaSlicer's automatic width {lw:g} mm (1.125 x nozzle)")
        return lw
    if auto:
        notes.append(f"{label}: {', '.join(auto)} = 0 (automatic); line width derived from the nozzle")
    return None


# --- Normalization -----------------------------------------------------------------


def _normalize(presets: list[_Preset], fmt: str, label: str, notes: list[str]) -> ImportedProfile:
    by_kind: dict[str, _Preset] = {}
    for pr in presets:
        if pr.kind in by_kind:
            raise ValueError(
                f"{label}: more than one {pr.kind} preset ('{by_kind[pr.kind].label}', '{pr.label}'); keep one of each kind"
            )
        by_kind[pr.kind] = pr
    if "project" in by_kind and len(by_kind) > 1:
        raise ValueError(f"{label}: mix of a complete config and separate presets; pass one or the other")
    flat: dict[str, Any] = {}
    for kind in ("project", *_KINDS):
        if kind in by_kind:
            flat.update(by_kind[kind].values)

    machine = by_kind.get("machine") or by_kind.get("project")
    for kind in _KINDS:
        part = by_kind.get(kind)
        inherits = _first(part.values.get("inherits")) if part is not None else None
        if part is not None and part.partial and inherits:
            notes.append(
                f"{label}: {kind} preset '{part.label}' inherits '{inherits}', which printlint cannot read offline; "
                "settings not saved in this file use printlint defaults (a project .3mf has the complete settings)"
            )

    printer: dict[str, Any] = {}
    material: dict[str, Any] = {}
    process: dict[str, Any] = {}

    # Printer identity: only machine-level names (process presets embed "@BBL X1C" style names too).
    ident = [
        _first(flat.get("printer_model")),
        _first(flat.get("printer_settings_id")),
        *(
            [_first(machine.values.get("name")), _first(machine.values.get("inherits")), machine.label]
            if machine is not None and machine.kind == "machine"
            else []
        ),
    ]
    model = None
    family = None
    for cand in (c for c in ident if c):
        model = _import_model(cand)
        if model:
            break
        family = family or _normalize_printer_model(None, cand, None)
    base = model or "generic"
    if model is None and machine is not None:
        if family:
            notes.append(
                f"{label}: printer '{next(c for c in ident if c)}' is not an exact match for a built-in profile "
                f"(it resembles '{family}' but its hardware may differ); using 'generic' as the base"
            )
        else:
            notes.append(f"{label}: printer model not recognised; using 'generic' as the base")
    if machine is not None:
        printer["base"] = base

    nozzle = _float(flat.get("nozzle_diameter"), "nozzle_diameter", label)
    if nozzle is None:
        for cand in (c for c in ident if c):
            m = _NOZZLE_IN_NAME_RE.search(cand)
            if m:
                nozzle = float(m.group(1))
                notes.append(f"{label}: nozzle {nozzle:g} mm taken from preset name '{cand}'")
                break
    if nozzle is not None and nozzle > 0:
        printer["nozzle_mm"] = nozzle
    else:
        nozzle = None

    origin = (0.0, 0.0)
    area_key, area = _pick(flat, "printable_area", "bed_shape")
    if area_key is not None:
        pts = _points(area, area_key, label)
        if len(pts) < 3:
            raise ValueError(f"{label}: {area_key} needs at least 3 points")
        x0, y0, x1, y1 = _bbox(pts)
        origin = (x0, y0)
        height = _float(_pick(flat, "printable_height", "max_print_height")[1], "printable_height", label)
        if height is None or height <= 0:
            height = PRINTER_PROFILES[base].bed_mm[2]
            notes.append(f"{label}: no print height in file; using {height:g} mm from '{base}'")
        printer["bed_mm"] = [round(x1 - x0, 3), round(y1 - y0, 3), round(height, 3)]
    elif machine is not None and model is None:
        bed = "x".join(f"{v:g}" for v in PRINTER_PROFILES[base].bed_mm)
        notes.append(
            f"{label}: bed size unknown (not stored in this file); using the generic {bed} mm bed. "
            "Pass --bed WxDxH, or import a project .3mf, which stores it"
        )
    excl = flat.get("bed_exclude_area")
    if excl and _first(excl) is not None:
        if area_key is None:
            notes.append(f"{label}: bed_exclude_area read relative to (0, 0) because the file has no printable_area")
        boxes = _exclusion_boxes(_points(excl, "bed_exclude_area", label), label, notes)
        if boxes is not None:
            ox, oy = origin
            printer["exclusion_zones_mm"] = [[round(v, 3) for v in (bx0 - ox, by0 - oy, bx1 - ox, by1 - oy)] for bx0, by0, bx1, by1 in boxes]

    layer = _float(flat.get("layer_height"), "layer_height", label)
    if layer is not None and layer < 0:
        raise ValueError(f"{label}: layer_height = {layer:g} must not be negative")
    if layer is not None and layer > 0:
        process["layer_height_mm"] = layer
    else:
        layer = None

    # Slicer min/max_layer_height only bound variable (adaptive) layer heights and support layers; the fixed
    # layer height may lie outside them, so they are not a hard range.
    lo = _float(flat.get("min_layer_height"), "min_layer_height", label)
    hi = _float(flat.get("max_layer_height"), "max_layer_height", label)
    for key, v in (("min_layer_height", lo), ("max_layer_height", hi)):
        if v is not None and v < 0:
            raise ValueError(f"{label}: {key} = {v:g} must not be negative")
    if (lo or 0) > 0 or hi is not None:
        hi_txt = f"{hi:g} mm" if hi else "automatic (75% of the nozzle)"
        notes.append(
            f"{label}: slicer variable-layer limits (min {lo or 0:g} mm, max {hi_txt}) are adaptive-layer limits, "
            "not a hard layer range; printlint keeps its nozzle-derived range"
        )
    # The fixed layer height widens the layer range at resolve time, only while the nozzle is unchanged.
    slicer_layer = None
    if layer is not None:
        slicer_layer = SlicerLayer(layer, nozzle if nozzle is not None else PRINTER_PROFILES[base].nozzle_mm)

    lw = _line_width(flat, nozzle, layer, label, notes)
    if lw is not None:
        printer["line_width_mm"] = lw

    thr_key, thr_raw = _pick(flat, "support_threshold_angle", "support_material_threshold")
    if thr_key is not None:
        thr = _float(thr_raw, thr_key, label)
        if thr is not None and 0 < thr < 90:
            # Slicers measure this from the horizontal; printlint measures overhangs from vertical.
            printer["max_overhang_deg"] = round(90.0 - thr, 3)

    loops_key, loops_raw = _pick(flat, "wall_loops", "perimeters")
    if loops_key is not None:
        loops = _float(loops_raw, loops_key, label)
        if loops is not None and loops > 0:
            if not loops.is_integer():
                raise ValueError(f"{label}: {loops_key} = {loops:g} is not a whole number")
            process["wall_loops"] = int(loops)
    inf_key, inf_raw = _pick(flat, "sparse_infill_density", "fill_density")
    if inf_key is not None:
        s = _first_item(inf_raw) or ""
        inf = _float(inf_raw, inf_key, label)
        if inf is not None:
            process["infill"] = round(inf / 100.0 if (s.endswith("%") or inf > 1.0) else inf, 4)

    ftypes = flat.get("filament_type")
    ftype = _first_item(ftypes)
    if ftype:
        if isinstance(ftypes, list) and len({str(t).strip().upper() for t in ftypes if t}) > 1:
            notes.append(f"{label}: {len(ftypes)} filaments of different types; using the first ({ftype})")
        fnames = " ".join(
            str(_first(flat.get(k)) or "") for k in ("filament_settings_id", "filament_name")
        ) + (" " + by_kind["filament"].label if "filament" in by_kind else "")
        mbase = _material_base(ftype, fnames)
        if mbase is None:
            notes.append(f"{label}: filament type '{ftype}' has no built-in material; using the default material")
        else:
            material["base"] = mbase
            density = _float(flat.get("filament_density"), "filament_density", label)
            if density is not None and density > 0:
                material["density_g_cm3"] = density
    elif "filament" in by_kind:
        notes.append(
            f"{label}: filament preset '{by_kind['filament'].label}' does not store its filament type; using the default material"
        )

    data: dict[str, Any] = {}
    if printer:
        data["printer"] = printer
    if material:
        data["material"] = material
    if process:
        data["process"] = process
    if not data:
        raise ValueError(f"{label}: no settings printlint uses were found in this {fmt} file")
    src = machine.label if machine is not None else label
    notes.insert(0, f"imported {fmt} settings from {label} (printer preset '{src}' -> base '{printer.get('base', '-')}')")
    return ImportedProfile(data=data, notes=tuple(dict.fromkeys(notes)), source_format=fmt, slicer_layer=slicer_layer)


def import_slicer_profile(path: str | Path) -> ImportedProfile:
    """Import a PrusaSlicer/OrcaSlicer/Bambu Studio export (file or folder) as printlint profile tables."""
    p = Path(path)
    if not p.exists():
        raise ValueError(f"{p}: profile not found")
    notes: list[str] = []
    presets, fmt = _read_dir(p, notes) if p.is_dir() else _read_file(p, notes)
    return _normalize(presets, fmt, p.name, notes)
