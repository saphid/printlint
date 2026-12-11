"""Offline import of PrusaSlicer, OrcaSlicer and Bambu Studio settings into a printlint profile.

The importer reads files the slicer has already written; it never runs a slicer or fetches
presets. It maps the settings printlint uses (nozzle, bed size and height, bed exclusion area,
layer height and layer range, wall line width, wall loops, infill, support threshold angle,
filament type and density) into the same ``{"printer", "material", "process"}`` tables as a
printlint TOML profile, so they follow the same precedence and validation.

Supported sources:

* PrusaSlicer ``.ini``: *File > Export > Export Config* (one flat file), and config bundles
  (``[printer:..]``, ``[print:..]``, ``[filament:..]`` sections; the preset named in
  ``[presets]`` is used, or the only one of its kind; ``inherits`` between presets in the same
  bundle are followed).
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
import math
import re
import zipfile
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
UNSUPPORTED_BUNDLE_SUFFIXES = (".orca_printer", ".orca_filament", ".bbscfg", ".bbsflmt", ".zip")

_KEY_RE = re.compile(r"[A-Za-z0-9_]{1,80}")
_NOZZLE_IN_NAME_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:mm\s*)?nozzle", re.IGNORECASE)
_MODEL_FALLBACK = {"x1": "x1c", "x1e": "x1c"}
_KINDS = ("machine", "filament", "process")


@dataclass(frozen=True)
class ImportedProfile:
    """Normalized ``{"printer", "material", "process"}`` tables plus human-readable notes."""

    data: dict[str, Any]
    notes: tuple[str, ...]
    source_format: str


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


def _bundle_preset(sections: dict[str, dict[str, str]], kind: str, name: str) -> tuple[dict[str, str], str] | None:
    """Pick one ``[kind:Name]`` preset from a PrusaSlicer bundle and merge its in-bundle ``inherits`` chain."""
    prefix = f"{kind}:"
    names = [s[len(prefix) :] for s in sections if s.startswith(prefix)]
    if not names:
        return None
    selected = _strip_quotes(sections.get("presets", {}).get(kind, ""))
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


def _read_prusa_ini(text: str, name: str, *, semicolon_keys: bool = False) -> list[_Preset]:
    sections = _parse_ini(text, name, semicolon_keys=semicolon_keys)
    presets: list[_Preset] = []
    for kind, ours in (("printer", "machine"), ("filament", "filament"), ("print", "process")):
        picked = _bundle_preset(sections, kind, name)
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


def _json_kind(data: dict[str, Any]) -> str:
    t = data.get("type")
    if isinstance(t, str) and t.lower() in ("machine", "printer"):
        return "machine"
    if isinstance(t, str) and t.lower() in _KINDS:
        return t.lower()
    if any(k in data for k in ("printable_area", "nozzle_diameter", "printer_model", "printable_height")):
        return "machine"
    if any(k in data for k in ("filament_type", "filament_density")):
        return "filament"
    return "process"


def _read_orca_json(text: str, name: str) -> list[_Preset]:
    data = _loads_json(text, name)
    label = data.get("name") if isinstance(data.get("name"), str) else name
    return [_Preset(_json_kind(data), data, str(label), partial=True)]


def _read_3mf(path: Path) -> tuple[list[_Preset], str]:
    try:
        zf = zipfile.ZipFile(path, "r")
    except (zipfile.BadZipFile, OSError) as e:
        raise ValueError(f"{path.name}: not a readable 3MF/ZIP archive ({e})") from None
    with zf:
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
                return _read_prusa_ini(text, f"{path.name}:{info.filename}", semicolon_keys=True), fmt
            data = _loads_json(text, f"{path.name}:{info.filename}")
            label = data.get("printer_settings_id") if isinstance(data.get("printer_settings_id"), str) else path.name
            return [_Preset("project", data, str(label))], fmt
    raise ValueError(
        f"{path.name}: no slicer settings inside (expected Metadata/project_settings.config or Metadata/Slic3r_PE.config); "
        "save it as a project from Bambu Studio, OrcaSlicer or PrusaSlicer"
    )


def _read_file(path: Path) -> tuple[list[_Preset], str]:
    suf = path.suffix.lower()
    if suf in UNSUPPORTED_BUNDLE_SUFFIXES:
        raise ValueError(f"{path.name}: zipped preset bundles are not read directly; unzip it and pass the folder")
    if suf == ".3mf":
        return _read_3mf(path)
    text = read_profile_text(path)
    if suf == ".config" and text.lstrip().startswith("{"):
        # A project_settings.config pulled out of a Bambu Studio / OrcaSlicer 3MF: complete, flattened settings.
        data = _loads_json(text, path.name)
        label = data.get("printer_settings_id") if isinstance(data.get("printer_settings_id"), str) else path.name
        return [_Preset("project", data, str(label))], "Bambu Studio/OrcaSlicer project"
    if suf == ".json":
        return _read_orca_json(text, path.name), "OrcaSlicer/Bambu Studio JSON"
    if suf in (".ini", ".config"):
        return _read_prusa_ini(text, path.name), "PrusaSlicer INI"
    raise ValueError(f"{path.name}: unsupported slicer profile type (use .ini, .json, .3mf or a folder of them)")


def _read_dir(path: Path) -> tuple[list[_Preset], str]:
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
        presets.extend(_read_file(f)[0])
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


def _points(raw: Any, key: str, label: str) -> list[tuple[float, float]]:
    items = raw if isinstance(raw, list) else str(raw).split(",")
    if len(items) > MAX_BED_POINTS:
        raise ValueError(f"{label}: {key} has more than {MAX_BED_POINTS} points")
    pts: list[tuple[float, float]] = []
    for item in items:
        a, sep, b = str(item).strip().lower().partition("x")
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


# --- Normalization -----------------------------------------------------------------


def _normalize(presets: list[_Preset], fmt: str, label: str) -> ImportedProfile:
    notes: list[str] = []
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
    for cand in (c for c in ident if c):
        model = _normalize_printer_model(None, cand, None)
        if model:
            break
    base = _MODEL_FALLBACK.get(model or "", model or "generic")
    if base not in PRINTER_PROFILES:
        notes.append(f"{label}: printer model '{model}' has no built-in profile; using 'generic' as the base")
        base = "generic"
    elif model is None and machine is not None:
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

    area_key, area = _pick(flat, "printable_area", "bed_shape")
    if area_key is not None:
        pts = _points(area, area_key, label)
        if len(pts) < 3:
            raise ValueError(f"{label}: {area_key} needs at least 3 points")
        x0, y0, x1, y1 = _bbox(pts)
        height = _float(_pick(flat, "printable_height", "max_print_height")[1], "printable_height", label)
        if height is None or height <= 0:
            height = PRINTER_PROFILES[base].bed_mm[2]
            notes.append(f"{label}: no print height in file; using {height:g} mm from '{base}'")
        printer["bed_mm"] = [round(x1 - x0, 3), round(y1 - y0, 3), round(height, 3)]
        excl = flat.get("bed_exclude_area")
        if excl and _first(excl) is not None:
            ex_pts = _points(excl, "bed_exclude_area", label)
            if len(ex_pts) >= 3:
                ex0, ey0, ex1, ey1 = _bbox(ex_pts)
                printer["exclusion_zones_mm"] = [[ex0 - x0, ey0 - y0, ex1 - x0, ey1 - y0]]

    lo = _float(flat.get("min_layer_height"), "min_layer_height", label)
    hi = _float(flat.get("max_layer_height"), "max_layer_height", label)
    if (lo or 0) > 0 or (hi or 0) > 0:
        if nozzle is None and not ((lo or 0) > 0 and (hi or 0) > 0):
            notes.append(f"{label}: layer height range needs the nozzle size; ignored")
        else:
            n = nozzle or 0.0
            printer["layer_height_range_mm"] = [
                lo if lo and lo > 0 else round(0.15 * n, 3),
                hi if hi and hi > 0 else round(0.8 * n, 3),
            ]

    lw_key, lw_raw = _pick(flat, "inner_wall_line_width", "perimeter_extrusion_width", "line_width", "extrusion_width")
    if lw_key is not None:
        s = _first_item(lw_raw) or ""
        lw = _float(lw_raw, lw_key, label)
        if lw is not None and lw > 0:
            if s.endswith("%"):
                if nozzle is None:
                    notes.append(f"{label}: {lw_key} = {s} is relative to the nozzle, which is unknown; ignored")
                    lw = None
                else:
                    lw = round(nozzle * lw / 100.0, 4)
            if lw is not None:
                printer["line_width_mm"] = lw

    thr_key, thr_raw = _pick(flat, "support_threshold_angle", "support_material_threshold")
    if thr_key is not None:
        thr = _float(thr_raw, thr_key, label)
        if thr is not None and 0 < thr < 90:
            # Slicers measure this from the horizontal; printlint measures overhangs from vertical.
            printer["max_overhang_deg"] = round(90.0 - thr, 3)

    layer = _float(flat.get("layer_height"), "layer_height", label)
    if layer is not None and layer > 0:
        process["layer_height_mm"] = layer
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
    return ImportedProfile(data=data, notes=tuple(notes), source_format=fmt)


def import_slicer_profile(path: str | Path) -> ImportedProfile:
    """Import a PrusaSlicer/OrcaSlicer/Bambu Studio export (file or folder) as printlint profile tables."""
    p = Path(path)
    if not p.exists():
        raise ValueError(f"{p}: profile not found")
    presets, fmt = _read_dir(p) if p.is_dir() else _read_file(p)
    return _normalize(presets, fmt, p.name)
