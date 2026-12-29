"""G-code & .gcode.3mf toolpath parser (with full G2/G3 arc support and safety caps)."""

from __future__ import annotations

import base64
import binascii
import math
import re
import sys
import zipfile
from array import array
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from functools import lru_cache
from itertools import islice, tee
from pathlib import Path
from typing import Any

import numpy as np

from .metadata import (
    _EXCLUDE_OBJ_NAME_RE,
    _FILAMENT_DENSITY_RE,
    _FILAMENT_TYPE_RE,
    _FILAMENT_USAGE_RE,
    _FILAMENT_USED_G_RE,
    _NOZZLE_DIAM_RE,
    _PRINTER_MODEL_ID_RE,
    _PRINTER_MODEL_RE,
    _PRINTER_SETTINGS_ID_RE,
    _PRINTING_OBJ_RE,
    _SPIRAL_VASE_RE,
    _TIME_RE,
    _TOTAL_FILAMENT_G_RE,
    _aggregate_filaments,
    _clean_meta_str,
    _filament_values,
    _invalid_density_slots,
    _is_filament_used,
    _parse_duration_s,
    _parse_first_float,
    _parse_project_settings_json,
    _parse_slice_info_xml,
    _parse_str_list,
    _plate_index_from_name,
    _plate_sort_key,
    _ProjectMeta,
    _SlicePlateMeta,
    _try_float,
)

_NUM_RE = re.compile(r"([XYZEIJRFSPT])([+-]?(?:\d+(?:\.\d*)?|\.\d+))", re.IGNORECASE)
# Slicer layer markers: Prusa/Orca `;Z:0.4` + `;HEIGHT:0.2`, Bambu Studio `; Z_HEIGHT: 0.4` + `; LAYER_HEIGHT: 0.2`.
_MARKER_VALUE = r"\s*:\s*(\d+(?:\.\d*)?|\.\d+)\s*(?=;|$)"
_LAYER_Z_MARKER_RE = re.compile(r"^;\s*(?:Z|Z_HEIGHT)" + _MARKER_VALUE)
_LAYER_H_MARKER_RE = re.compile(r"^;\s*(?:HEIGHT|LAYER_HEIGHT)" + _MARKER_VALUE)
# Allow annotations after the event token, but reject setting names such as
# layer_change_gcode and assignments before the next semicolon.
_LAYER_CHANGE_RE = re.compile(r"(?:(?:LAYER_CHANGE|CHANGE_LAYER)(?:[\s:][^;=]*)?|LAYER:\s*-?\d+\s*)(?=;|$)")
# Bambu/Orca per-object label ids ("; start printing object, unique label id: 16") and CONFIG_BLOCK settings
_LABEL_ID_RE = re.compile(r"^;\s*start printing object, unique label id:\s*(\d+)", re.IGNORECASE)
_STOP_PRINTING_OBJ_RE = re.compile(r"^;\s*stop\s+printing\s+object\b", re.IGNORECASE)
_FLUSH_MARKER_RE = re.compile(r"^;\s*FLUSH_(START|END)\s*$", re.IGNORECASE)
_FEATURE_PREFIXES = (";TYPE:", "; FEATURE:", ";FEATURE:")
_STARTUP_LABELS = ("custom", "purge", "prime")
_PRINT_START = ("EXECUTABLE_BLOCK_START", "MACHINE_START_GCODE_END")
_MACHINE_START = ("START_GCODE", "MACHINE_START", "MACHINE_START_GCODE")
_MACHINE_END = ("END_GCODE", "MACHINE_END", "MACHINE_END_GCODE", "EXECUTABLE_BLOCK_END")
_CONFIG_KV_RE = re.compile(r"^;\s*([a-z_][a-z0-9_]*)\s*=\s*(.*?)\s*$")
SLICER_CONFIG_KEYS = frozenset(
    {
        "curr_bed_type",
        "brim_type",
        "cool_plate_temp",
        "eng_plate_temp",
        "hot_plate_temp",
        "textured_plate_temp",
        "supertack_plate_temp",
        "cool_plate_temp_initial_layer",
        "eng_plate_temp_initial_layer",
        "hot_plate_temp_initial_layer",
        "textured_plate_temp_initial_layer",
        "supertack_plate_temp_initial_layer",
        "filament_density",
        "filament_diameter",
    }
)
# Z slack above a marker layer (and below its bottom) that still counts as inside that layer.
_LAYER_BAND_TOL_MM = 0.025
_LEVEL_TOL_MM = 0.02  # Group close raw heights into one level.
# Repeating absolute coordinates after relative travel can leave roundoff.
_MOTION_EPS = 1e-9
# Limit speculative decoding separately from the file and preview budgets.
_RETURN_LOOKAHEAD_LINES = 64
_RETURN_LINE_CHARS = 4096

_DEFAULT_MAX_GCODE_META_BYTES = 16 * 1024 * 1024  # 16 MiB cap for XML/JSON metadata inside .gcode.3mf
_DEFAULT_MAX_GCODE_TOTAL_BYTES = 128 * 1024 * 1024  # 128 MiB total decompressed G-code cap
_DEFAULT_MAX_GCODE_LINES = 10_000_000  # 10M line cap to bound pathological comment-only archives

MAX_GCODE_META_BYTES = _DEFAULT_MAX_GCODE_META_BYTES
MAX_GCODE_TOTAL_BYTES = _DEFAULT_MAX_GCODE_TOTAL_BYTES
MAX_GCODE_LINES = _DEFAULT_MAX_GCODE_LINES


def _resolve_cap(name: str, local_val: int | float, default_val: int) -> int:
    """Resolve cap constant via the `printlint.gcode` package namespace for monkeypatch compatibility."""
    pkg = sys.modules.get("printlint.gcode")
    if pkg is not None:
        pkg_val = getattr(pkg, name, None)
        if isinstance(pkg_val, (int, float)) and not isinstance(pkg_val, bool):
            if not math.isfinite(pkg_val):
                raise ValueError(f"{name} must be a finite cap, got {pkg_val!r}")
            coerced = int(pkg_val)
            if coerced != default_val:
                return coerced
    if isinstance(local_val, float) and not math.isfinite(local_val):
        raise ValueError(f"{name} must be a finite cap, got {local_val!r}")
    return int(local_val)


@dataclass(slots=True)
class _ToolSelection:
    """Keep real selections for change counting even while the active tool is unknown."""

    last_explicit: int | None = None
    unresolved: str | None = None
    changes: int = 0

    @property
    def active(self) -> int | None:
        # Only the initial, implicit selection can default to the first heater.
        return None if self.unresolved is not None else self.last_explicit or 0

    def select(self, cmd: str) -> None:
        digits = cmd[1:].lstrip("0") or "0"
        if digits in ("255", "1000", "1100"):
            return  # Bambu controls neither select a filament nor resolve a missing selection.
        # Bound both integer conversion and the diagnostic for long command words.
        tool = int(digits) if len(digits) <= 3 else None
        if tool is None or tool > 254:
            self.unresolved = "T" + (digits if len(digits) <= 16 else digits[:16] + "…")
            return
        if self.last_explicit is not None and self.last_explicit != tool:
            self.changes += 1
        self.last_explicit = tool
        self.unresolved = None


@dataclass(frozen=True, slots=True)
class _StartupStroke:
    """A straight run, without merging or resampling the recorded toolpath."""

    x0: float
    y0: float
    x1: float
    y1: float
    z: float
    tool: int | None
    extrusion: float
    flat_line: bool
    uniform: bool = True

    @property
    def length(self) -> float:
        return math.hypot(self.x1 - self.x0, self.y1 - self.y0)

    def dot(self, other: _StartupStroke) -> float:
        return (self.x1 - self.x0) * (other.x1 - other.x0) + (self.y1 - self.y0) * (other.y1 - other.y0)

    def parallel(self, other: _StartupStroke) -> bool:
        cross = (self.x1 - self.x0) * (other.y1 - other.y0) - (self.y1 - self.y0) * (other.x1 - other.x0)
        return abs(cross) <= _MOTION_EPS * max(self.length, other.length)

    def same_flow(self, other: _StartupStroke) -> bool:
        return (
            self.flat_line and other.flat_line and self.uniform and other.uniform and self.tool == other.tool
            and math.isclose(other.extrusion, self.extrusion * (other.length / self.length), abs_tol=1e-6)
        )

    def extend(self, part: _StartupStroke) -> _StartupStroke | None:
        if not (self.flat_line and part.flat_line and self.tool == part.tool and self.parallel(part)):
            return None
        if self.dot(part) <= 0:
            return None
        # Never restart at a flow change and accidentally match just the last piece.
        return replace(self, x1=part.x1, y1=part.y1, extrusion=self.extrusion + part.extrusion, uniform=self.same_flow(part))

    def returns_along(self, previous: _StartupStroke, *, inset_start: float = 0, inset_end: float = 0) -> bool:
        if not (self.flat_line and previous.flat_line and self.uniform and previous.uniform and self.tool == previous.tool):
            return False
        if not self.parallel(previous) or self.dot(previous) >= 0:
            return False
        if abs(self.z - previous.z) > _MOTION_EPS or not math.isclose(self.extrusion, previous.extrusion, abs_tol=1e-6):
            return False
        px, py = previous.x1 - previous.x0, previous.y1 - previous.y0
        sx, sy = self.x0 - previous.x1, self.y0 - previous.y1
        gap = max(math.hypot(sx, sy), math.hypot(self.x1 - previous.x0, self.y1 - previous.y0))
        if gap > 1.0 or gap >= min(self.length, previous.length):
            return False
        # Check both longitudinal endpoints. A short parallel wall is not a return.
        start = -(sx * px + sy * py) / previous.length
        return abs(start - inset_start) <= _MOTION_EPS and abs(previous.length - self.length - start - inset_end) <= _MOTION_EPS


def _move_endpoint(
    params: dict[str, float], x: float, y: float, z: float, e: float, abs_xyz: bool, abs_e: bool
) -> tuple[float, float, float, float, float]:
    nx = (params["X"] if abs_xyz else x + params["X"]) if "X" in params else x
    ny = (params["Y"] if abs_xyz else y + params["Y"]) if "Y" in params else y
    nz = (params["Z"] if abs_xyz else z + params["Z"]) if "Z" in params else z
    if "E" not in params:
        return nx, ny, nz, e, 0.0
    amount = params["E"]
    return nx, ny, nz, amount if abs_e else e + amount, amount - e if abs_e else amount


def _mesh_start(marker: str) -> bool:
    return marker.startswith("MESH:") and marker.removeprefix("MESH:").strip() not in ("", "NONMESH")


def _return_boundary(line: str) -> bool:
    """Only comments that change the active path can end a return stroke."""
    up = line.upper()
    marker = up[1:].strip()
    return bool(
        up.startswith(_FEATURE_PREFIXES) or _LAYER_CHANGE_RE.match(marker) or _LAYER_Z_MARKER_RE.match(line)
        or _mesh_start(marker) or _LABEL_ID_RE.match(line) or _PRINTING_OBJ_RE.match(line) or _STOP_PRINTING_OBJ_RE.match(line)
        or _FLUSH_MARKER_RE.match(line) or marker in _PRINT_START or marker in _MACHINE_START or marker in _MACHINE_END
    )


def _complete_return(
    previous: _StartupStroke, corner: _StartupStroke | None, stroke: _StartupStroke,
    following: Iterator[str], e: float, abs_xyz: bool, abs_e: bool,
) -> bool:
    """Require the entire return before excluding even its first piece from the model."""
    if not (previous.flat_line and stroke.flat_line and previous.tool == stroke.tool and stroke.dot(previous) < 0):
        return False
    if abs(stroke.z - previous.z) > _MOTION_EPS or math.hypot(stroke.x0 - previous.x1, stroke.y0 - previous.y1) > 1.0:
        return False
    turn = None
    for line in following:
        if len(line) > _RETURN_LINE_CHARS:
            return False
        line = line.strip()
        if not line:
            continue
        if line.startswith(";"):
            if _return_boundary(line):
                break
            continue
        code = line.partition(";")[0].strip()
        if code[:2].upper() not in ("G0", "G1") or not code[2:3].isspace():
            break
        params = {k.upper(): float(v) for k, v in _NUM_RE.findall(code[2:])}
        nx, ny, nz, e, de = _move_endpoint(params, stroke.x1, stroke.y1, stroke.z, e, abs_xyz, abs_e)
        moved_xy = math.hypot(nx - stroke.x1, ny - stroke.y1) > _MOTION_EPS
        moved_z = abs(nz - stroke.z) > _MOTION_EPS
        if de == 0 and not moved_xy and not moved_z:
            continue  # Feed only, possibly repeating the current coordinates.
        if de <= 1e-6 or not moved_xy:
            break
        if moved_z:
            return False
        part = _StartupStroke(stroke.x1, stroke.y1, nx, ny, nz, stroke.tool, de, True)
        if combined := stroke.extend(part):
            stroke = combined
        elif corner is not None and turn is None:
            turn, stroke = stroke, part
        else:
            return False
    else:
        return False  # no end to the run within the lookahead budget
    if turn is None:
        return stroke.returns_along(previous)
    # An inset right-angle nozzle-load path shortens both legs by one line
    # spacing. Require both return legs and their respective extrusion amounts.
    spacing = math.hypot(turn.x0 - previous.x1, turn.y0 - previous.y1)
    return corner is not None and turn.returns_along(previous, inset_end=spacing) and stroke.returns_along(corner, inset_start=spacing)


@dataclass(frozen=True, slots=True)
class ToolpathSegment:
    z: float
    x0: float
    y0: float
    x1: float
    y1: float
    feature: str  # "model" | "support" | "brim"
    in_model_block: bool = True
    role: str = "perimeter"  # "outer_wall" | "perimeter" | "infill" | "support" | "brim"


@dataclass
class GcodeAnalysis:
    source: str
    filament_g: float | None
    print_time_s: float | None
    layer_count: int
    layer_height_mm: float | None
    nozzle_temp_c: float | None
    bed_temp_c: float | None
    tool_changes: int
    has_start_gcode: bool
    has_end_gcode: bool
    bbox_min: tuple[float, float, float]
    bbox_max: tuple[float, float, float]
    model_length_mm: float
    support_length_mm: float
    support_contact_zs: tuple[float, ...]
    min_layer_time_s: float | None
    arc_moves: int
    linear_moves: int
    segments: list[ToolpathSegment]
    object_names: tuple[str, ...] = ()
    has_model_markers: bool = False
    spiral_vase: bool = False
    non_planar_moves: int = 0
    max_non_planar_dz_mm: float = 0.0
    max_non_planar_angle_deg: float = 0.0
    first_non_planar_loc: tuple[float, float, float] | None = None
    printer_model: str | None = None
    printer_model_id: str | None = None
    printer_settings_id: str | None = None
    nozzle_diameter_mm: float | None = None
    bed_type: str | None = None
    filaments: tuple[dict[str, Any], ...] = ()
    declared_filament_types: tuple[str, ...] = ()
    used_filament_count: int = 0
    slice_info_present: bool = False
    dropped_printer_model_id: bool = False
    plate_label: str | None = None
    plate_count: int = 1
    plates: tuple[GcodeAnalysis, ...] = ()
    # Whitelisted slicer CONFIG_BLOCK settings (raw strings; per-filament values stay comma-separated)
    slicer_config: dict[str, str] = field(default_factory=dict)
    flush_mm: float = 0.0  # filament fed through AMS tool-change flushes (FLUSH_START..FLUSH_END) after layer 1 starts
    prime_tower_mm: float = 0.0  # filament fed into the prime/wipe tower
    brim_segments: tuple[tuple[float, float, float, float], ...] = ()  # first-layer brim moves (x0, y0, x1, y1)
    first_deposition: ToolpathSegment | None = None
    from_multi_plate: bool = False
    plate_number: int = 1
    invalid_density_slots: tuple[int, ...] = ()
    ambiguous_invalid_density: bool = False
    unresolved_deposition: tuple[str, int] | None = None  # selector and first affected line on this plate

    @property
    def has_invalid_density(self) -> bool:
        return bool(self.invalid_density_slots) or self.ambiguous_invalid_density

    @property
    def _mass_unavailable(self) -> bool:
        return any(pl.has_invalid_density or pl.unresolved_deposition is not None for pl in self.plates or (self,))

    def _filament_g_per_mm(self) -> float:
        dens = _first_cfg_float(self.slicer_config.get("filament_density")) or 1.24
        dia = _first_cfg_float(self.slicer_config.get("filament_diameter")) or 1.75
        return math.pi * (0.5 * dia) ** 2 * dens / 1000.0

    @property
    def flush_g(self) -> float | None:
        if self._mass_unavailable:
            return None
        return round(self.flush_mm * self._filament_g_per_mm(), 2)

    @property
    def prime_tower_g(self) -> float | None:
        if self._mass_unavailable:
            return None
        return round(self.prime_tower_mm * self._filament_g_per_mm(), 2)

    @property
    def brim_present(self) -> bool:
        return bool(self.brim_segments)

    @property
    def multi_object(self) -> bool:
        return len(self.object_names) > 1

    @property
    def extents_mm(self) -> tuple[float, float, float]:
        return (
            round(self.bbox_max[0] - self.bbox_min[0], 2),
            round(self.bbox_max[1] - self.bbox_min[1], 2),
            round(self.bbox_max[2] - self.bbox_min[2], 2),
        )

    @property
    def support_fraction(self) -> float:
        tot = self.model_length_mm + self.support_length_mm
        return (self.support_length_mm / tot) if tot > 1e-6 else 0.0

    def _plate_metrics(self) -> dict[str, Any]:
        return {
            "plate": self.plate_label or "plate_1",
            "plate_number": self.plate_number,
            "source": self.source,
            "filament_g": round(self.filament_g, 2) if self.filament_g is not None else None,
            "print_time_s": round(self.print_time_s, 1) if self.print_time_s is not None else None,
            "layer_count": self.layer_count,
            "layer_height_mm": self.layer_height_mm,
            "nozzle_temp_c": self.nozzle_temp_c,
            "bed_temp_c": self.bed_temp_c,
            "tool_changes": self.tool_changes,
            "extents_mm": list(self.extents_mm),
            "support_fraction": round(self.support_fraction, 3),
            "arc_moves": self.arc_moves,
            "linear_moves": self.linear_moves,
            "min_layer_time_s": round(self.min_layer_time_s, 1) if self.min_layer_time_s is not None else None,
            "object_names": list(self.object_names),
            "multi_object": self.multi_object,
            "non_planar_moves": self.non_planar_moves,
            "printer_model": self.printer_model,
            "printer_model_id": self.printer_model_id,
            "nozzle_diameter_mm": self.nozzle_diameter_mm,
            "bed_type": self.bed_type,
            "flush_g": self.flush_g,
            "prime_tower_g": self.prime_tower_g,
            "brim_present": self.brim_present,
            "filaments": [dict(f) for f in self.filaments],
        }

    def to_metrics(self) -> dict[str, Any]:
        plate_objs = self.plates if self.plates else (self,)
        return {
            "source": self.source,
            "filament_g": round(self.filament_g, 2) if self.filament_g is not None else None,
            "print_time_s": round(self.print_time_s, 1) if self.print_time_s is not None else None,
            "layer_count": self.layer_count,
            "layer_height_mm": self.layer_height_mm,
            "nozzle_temp_c": self.nozzle_temp_c,
            "bed_temp_c": self.bed_temp_c,
            "tool_changes": self.tool_changes,
            "extents_mm": list(self.extents_mm),
            "support_fraction": round(self.support_fraction, 3),
            "arc_moves": self.arc_moves,
            "linear_moves": self.linear_moves,
            "min_layer_time_s": round(self.min_layer_time_s, 1) if self.min_layer_time_s is not None else None,
            "object_names": list(self.object_names),
            "multi_object": self.multi_object,
            "non_planar_moves": self.non_planar_moves,
            "printer_model": self.printer_model,
            "printer_model_id": self.printer_model_id,
            "nozzle_diameter_mm": self.nozzle_diameter_mm,
            "bed_type": self.bed_type,
            "flush_g": self.flush_g,
            "prime_tower_g": self.prime_tower_g,
            "brim_present": self.brim_present,
            "filaments": [dict(f) for f in self.filaments],
            "plate_count": len(plate_objs),
            "plates": [pl._plate_metrics() for pl in plate_objs],
        }


def _first_cfg_float(raw: str | None) -> float | None:
    if not raw:
        return None
    for part in re.split(r"[,;\s]+", raw.strip().strip('"')):
        if (v := _try_float(part)) is not None and v > 0:
            return v
    return None


def _decode_m624_mask(payload: str) -> int | None:
    """Bambu M624 payloads are base64 little-endian object bitmasks (e.g. ``BAAAAAAAAAA=`` -> 4)."""
    try:
        raw = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not raw or len(raw) > 16:
        return None
    return int.from_bytes(raw, "little")


def _read_zip_member_limited(
    zf: zipfile.ZipFile,
    member_name: str,
    budget: int,
    archive_name: str,
    cap_bytes: int,
    label: str,
) -> bytes:
    """Read a ZIP member enforcing both ZipInfo.file_size and actual decompressed byte caps."""
    info = zf.getinfo(member_name)
    if info.file_size > budget:
        raise ValueError(f"{archive_name}: {label} exceeds {cap_bytes // (1024 * 1024)} MiB cap")
    with zf.open(info, "r") as fh:
        data = fh.read(budget + 1)
    if len(data) > budget:
        raise ValueError(f"{archive_name}: {label} exceeds {cap_bytes // (1024 * 1024)} MiB cap")
    return data


def _classify_feature(type_label: str) -> str:
    low = type_label.lower()
    if "support" in low or low.startswith("raft"):
        return "support"
    if "skirt" in low or "brim" in low or "prime" in low or "purge" in low or "custom" in low or "wipe tower" in low:
        return "brim"
    return "model"


def _classify_role(type_label: str) -> str:
    low = type_label.lower().strip()
    feature = _classify_feature(low)
    if feature != "model":
        return feature
    if "external perimeter" in low or "outer wall" in low or "wall-outer" in low:
        return "outer_wall"
    if "perimeter" in low or "wall" in low:
        return "perimeter"
    if (
        "infill" in low
        or "bridge" in low
        or "gap fill" in low
        or "top surface" in low
        or "bottom surface" in low
        or "ironing" in low
        or "skin" in low
        or "solid" in low
        or low == "fill"
    ):
        return "infill"
    return "perimeter"


def _segment_intersects_box(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    bx0: float,
    by0: float,
    bx1: float,
    by1: float,
) -> bool:
    """Exact Liang-Barsky 2D segment vs axis-aligned box intersection test."""
    dx = x1 - x0
    dy = y1 - y0
    t0, t1 = 0.0, 1.0
    for p, q in (
        (-dx, x0 - bx0),
        (dx, bx1 - x0),
        (-dy, y0 - by0),
        (dy, by1 - y0),
    ):
        if abs(p) < 1e-12:
            if q < 0.0:
                return False
        else:
            t = q / p
            if p < 0.0:
                if t > t1:
                    return False
                if t > t0:
                    t0 = t
            else:
                if t < t0:
                    return False
                if t < t1:
                    t1 = t
    return t0 <= t1


def _interpolate_arc(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    i_off: float | None,
    j_off: float | None,
    clockwise: bool,
    r_val: float | None = None,
    max_seg_mm: float = 0.8,
) -> list[tuple[float, float, float, float]]:
    """Discretize a G2 (CW) / G3 (CCW) arc (I/J center or R radius) into short XY line segments."""
    if i_off is not None or j_off is not None:
        cx = x0 + (i_off or 0.0)
        cy = y0 + (j_off or 0.0)
    elif r_val is not None and abs(r_val) > 1e-5:
        dx, dy = x1 - x0, y1 - y0
        chord = math.hypot(dx, dy)
        r_abs = abs(r_val)
        if chord < 1e-6 or chord > 2.0 * r_abs + 1e-4:
            return [(x0, y0, x1, y1)]
        h = math.sqrt(max(0.0, r_abs * r_abs - 0.25 * chord * chord))
        mx, my = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
        ux, uy = -dy / chord, dx / chord  # left normal of chord
        # Standard RS-274 R-format: positive R = minor arc (<=180 deg), negative R = major arc (>180 deg)
        # For CCW (G3), minor arc center is to the LEFT; for CW (G2), minor arc center is to the RIGHT.
        left = (not clockwise) if r_val > 0 else clockwise
        sign = 1.0 if left else -1.0
        cx, cy = mx + sign * h * ux, my + sign * h * uy
    else:
        return [(x0, y0, x1, y1)]

    r = math.hypot(x0 - cx, y0 - cy)
    if r < 1e-5:
        return [(x0, y0, x1, y1)]
    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    if clockwise:
        da = a1 - a0
        if da >= 0:
            da -= 2.0 * math.pi
        if abs(da) < 1e-6 and math.hypot(x1 - x0, y1 - y0) < 1e-3:
            da = -2.0 * math.pi
    else:
        da = a1 - a0
        if da <= 0:
            da += 2.0 * math.pi
        if abs(da) < 1e-6 and math.hypot(x1 - x0, y1 - y0) < 1e-3:
            da = 2.0 * math.pi
    arc_len = abs(da) * r
    steps = max(2, min(48, int(math.ceil(arc_len / max_seg_mm))))
    pts = [(x0, y0)]
    for k in range(1, steps):
        ang = a0 + da * (k / steps)
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    pts.append((x1, y1))
    return [(pts[k][0], pts[k][1], pts[k + 1][0], pts[k + 1][1]) for k in range(len(pts) - 1)]


# Marker-less scarf-seam fallback (G-code without `;Z:` / `; Z_HEIGHT:` layer markers).
_RAMP_STEP_MAX_MM = 0.03  # scarf ramps climb in ~0.01-0.02 mm steps; real layers (even adaptive) are >= 0.04 apart
_RAMP_LEN_RATIO = 0.5  # a ramp level extrudes well under half of its neighbouring real layer
_MAX_NON_PLANAR_CANDIDATES = 200_000


def _scarf_layer_map(level_len: dict[float, float]) -> tuple[dict[float, float], dict[float, float]]:
    """Map scarf-ramp Z levels onto the real layer they belong to, for G-code without layer Z markers.

    Real layers carry most of the extrusion at their Z; a scarf seam adds a run of finely spaced, lightly extruded
    Z levels just below the layer top. A level is a ramp step when a neighbour sits within ``_RAMP_STEP_MAX_MM`` and a
    level less than one layer height above it extrudes at least twice as much; it maps to the nearest real layer above.
    The layer height is local (the gap between the heavily extruded layers around a level), so mixed heights such as
    0.2 mm walls under a 0.08 mm adaptive dome each use their own. Returns ``(ramp_z -> layer_z, layer_z -> height)``;
    empty maps when no scarf ramps are found.
    """
    levels = sorted(z for z in level_len if z > 0.0)
    if len(levels) < 3:
        return {}, {}
    # Skip the first layer: a brim can make it far longer than any other and hide every real layer above it.
    peak = max(level_len[z] for z in levels[1:])
    majors = [z for z in levels if level_len[z] >= 0.2 * peak]
    gaps = [round(b - a, 3) for a, b in zip(majors, majors[1:], strict=False) if 0.04 <= b - a <= 1.0]
    if not gaps:
        return {}, {}
    default_h = float(np.median(gaps))
    zs = np.asarray(levels)
    major_zs = np.asarray(majors)

    @lru_cache(maxsize=1)
    def local_h(k: int) -> float:
        if 1 <= k < len(major_zs) and 0.04 <= major_zs[k] - major_zs[k - 1] <= 1.0:
            # Trust the gap only when everything between the two heavy layers looks alike (ramp steps). A short,
            # narrow neck of real layers between two plates stands out from its own ramp steps, so it keeps the
            # median height instead of being folded into the plate above.
            lo, hi = zs.searchsorted(major_zs[k - 1 : k + 1])
            mid = [level_len[w] for w in levels[int(lo) + 1 : int(hi)]]
            if not mid or max(mid) <= 4.0 * float(np.median(mid)):
                return float(round(major_zs[k] - major_zs[k - 1], 3))
        return default_h

    ramp: dict[float, float] = {}
    for i, z in enumerate(levels):
        near = min((levels[j] - z if j > i else z - levels[j]) for j in (i - 1, i + 1) if 0 <= j < len(levels))
        if near > _RAMP_STEP_MAX_MM + 1e-6:
            continue
        # Look strictly under one layer height up: a ramp step always has its real layer closer than that, while a
        # real layer one full layer below a bigger one (a peg's top under a wider plate) is never folded into it.
        k = int(major_zs.searchsorted(z, side="right"))  # first heavy layer strictly above z
        h = local_h(k)
        hi = int(np.searchsorted(zs, z + h - 0.005, side="right"))  # Zs are rounded to 0.01 mm
        if hi > i + 1 and level_len[z] < _RAMP_LEN_RATIO * max(level_len[w] for w in levels[i + 1 : hi]):
            ramp[z] = h

    real = np.asarray([z for z in levels if z not in ramp])
    mapping: dict[float, float] = {}
    bands: dict[float, float] = {}
    for z, h in ramp.items():
        k = int(np.searchsorted(real, z))
        if k < len(real) and real[k] - z <= h + _LAYER_BAND_TOL_MM:
            top = float(real[k])
            mapping[z] = top
            bands[top] = max(bands.get(top, 0.0), h)
    return mapping, bands


def _iter_lines(text: str) -> Iterator[str]:
    """Yield lines from `text` without copying the full buffer, handling LF, CRLF, and standalone CR."""
    n = len(text)
    if n == 0:
        return
    if "\r" not in text:
        pos = 0
        while pos < n:
            nl = text.find("\n", pos)
            if nl == -1:
                yield text[pos:]
                return
            yield text[pos:nl]
            pos = nl + 1
        return
    pos = 0
    while pos < n:
        nl = text.find("\n", pos)
        cr = text.find("\r", pos)
        if nl == -1 and cr == -1:
            yield text[pos:]
            return
        if cr != -1 and (nl == -1 or cr < nl):
            yield text[pos:cr]
            pos = cr + 2 if (cr + 1 < n and text[cr + 1] == "\n") else cr + 1
        else:
            yield text[pos:nl]
            pos = nl + 1


def _parse_gcode_text(
    text: str,
    *,
    source: str,
    plate_label: str | None = None,
    plate_meta: _SlicePlateMeta | None = None,
    project_meta: _ProjectMeta | None = None,
    max_segments: int = 1_000_000,
) -> GcodeAnalysis:
    """Parse one plate's G-code text with full G0/G1/G2/G3 arc support and metadata extraction."""
    max_gcode_lines = _resolve_cap("MAX_GCODE_LINES", MAX_GCODE_LINES, _DEFAULT_MAX_GCODE_LINES)
    total_filament_g: float | None = None
    header_filament_weights: list[float] = []
    header_filament_types: list[str] = []
    invalid_density = set(project_meta.invalid_density_slots) if project_meta else set()
    used_slots: set[int] = set()
    depositing_tools: set[int | None] = set()
    header_printer_model: str | None = None
    header_printer_model_id: str | None = None
    header_printer_settings_id: str | None = None
    header_nozzle_mm: float | None = None

    total_time_s: float | None = None
    normal_time_s: float | None = None
    model_time_s: float | None = None
    nozzle_targets: dict[int, float | None] = {}
    bed_target: float | None = None
    nozzle_temp: float | None = None
    bed_temp: float | None = None
    targets_in_start_block: bool | None = None
    tools = _ToolSelection()
    unresolved_deposition: tuple[str, int] | None = None
    unresolved_startup: tuple[str, int] | None = None
    has_start = False
    has_end = False
    first_deposition: ToolpathSegment | None = None
    started_before_deposition = False
    first_in_start_block = False
    spiral_vase = False
    in_start_block = False
    executable_preamble = False
    saw_model_marker = False
    saw_preamble = False
    saw_layer_metadata = False
    pending_object = False
    named_objects: list[str] = []
    named_objects_seen: set[str] = set()
    m624_objects: list[str] = []
    m624_objects_seen: set[str] = set()
    non_planar_moves = 0
    max_non_planar_dz = 0.0
    max_non_planar_angle = 0.0
    first_non_planar_loc: tuple[float, float, float] | None = None

    abs_xyz = True
    abs_e = False
    x = y = z = e = 0.0
    retracted_mm = 0.0
    total_e = 0.0
    feed_mm_min = 1800.0
    feature = "model"
    role = "perimeter"

    min_x = min_y = min_z = float("inf")
    max_x = max_y = max_z = float("-inf")
    model_len = 0.0
    support_len = 0.0
    arc_moves = 0
    linear_moves = 0
    layer_zs: list[float] = []
    layer_times: dict[float, float] = {}
    level_len: dict[float, float] = {}  # extruded XY length per raw layer Z, for the marker-less scarf fallback
    startup_only = True
    had_startup = False
    pending_wall = False
    unmarked_level: tuple[float, float, float] | None = None
    startup_np_end = 0
    # Non-planar moves seen before any layer marker, re-judged after the fallback. Flat rows of
    # (z, nz, |dz|, angle_deg, x, y, run); a run is a back-to-back chain of such moves, np_run_lo/hi hold its Z span.
    np_candidates = array("d")
    np_run_lo = array("d")
    np_run_hi = array("d")
    np_run_open = False
    np_overflow = False
    # Current slicer layer marker. Extrusions inside (marker_z - layer height, marker_z] belong to that
    # layer even when their own Z varies (scarf-joint seams ramp Z within one planar layer).
    marker_z: float | None = None
    marker_h: float | None = None
    prev_marker_z: float | None = None
    layer_seen = False
    label_ids: list[str] = []
    label_ids_seen: set[str] = set()
    slicer_cfg: dict[str, str] = {}
    in_flush = False
    flush_e = 0.0
    prime_e = 0.0
    feature_label_low = ""
    startup_label = False
    feature_annotated = False
    last_startup: _StartupStroke | None = None
    corner_leg: _StartupStroke | None = None
    confirmed_return = False
    reset_or_retracted = False
    brim_segs: list[tuple[float, float, float, float]] = []

    def _reset_feature() -> None:
        nonlocal feature, role, feature_label_low, startup_label
        feature, role = "model", "perimeter"
        feature_label_low = ""
        startup_label = False

    def _begin_model_block() -> None:
        nonlocal in_start_block, saw_model_marker
        in_start_block = False
        saw_model_marker = True
        # The first move can precede its wall label. Retire startup labels
        # here, including a stale Custom label when a print resumes.
        if startup_label or feature_label_low == "custom":
            _reset_feature()

    def _in_marker_layer(zv: float) -> bool:
        if marker_z is None:
            return False
        band_h = marker_h
        if band_h is None and prev_marker_z is not None and marker_z - prev_marker_z > 0.01:
            band_h = marker_z - prev_marker_z
        band_h = min(band_h if band_h is not None else 0.3, 1.0)
        return marker_z - band_h - _LAYER_BAND_TOL_MM <= zv <= marker_z + _LAYER_BAND_TOL_MM
    support_interface_zs: set[float] = set()
    segments: list[ToolpathSegment] = []
    seg_stride = 1
    seg_seen = 0

    lines = _iter_lines(text)
    line_count = 0
    while (raw_line := next(lines, None)) is not None:
        line_count += 1
        if line_count > max_gcode_lines:
            raise ValueError(f"{source}: G-code exceeds {max_gcode_lines} line cap")
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(";"):
            # Fast-skip short or plain comments that carry no metadata/markers
            if len(line) < 4:
                continue
            has_kv = (":" in line) or ("=" in line)
            if has_kv:
                if density := _FILAMENT_DENSITY_RE.match(line):
                    invalid_density.update(_invalid_density_slots(density[1]))
                if usage := _FILAMENT_USAGE_RE.match(line):
                    values = _filament_values(usage[1])
                    if len(values) > 1:
                        used_slots.update(slot for slot, value in enumerate(values, 1) if (_try_float(value) or 0) > 0)
                m_tg = _TOTAL_FILAMENT_G_RE.search(line)
                if m_tg:
                    t_vals = [
                        v for part in re.split(r"[,;\s]+", m_tg.group(1).strip()) if (v := _try_float(part)) is not None
                    ]
                    if t_vals:
                        if total_filament_g is None:
                            total_filament_g = round(sum(t_vals), 4)
                        if len(t_vals) > 1 and not header_filament_weights:
                            header_filament_weights = t_vals
                elif not header_filament_weights:
                    m_ug = _FILAMENT_USED_G_RE.search(line)
                    if m_ug:
                        vals = [
                            v
                            for part in re.split(r"[,;\s]+", m_ug.group(1).strip())
                            if (v := _try_float(part)) is not None
                        ]
                        if vals:
                            header_filament_weights = vals
                if total_time_s is None:
                    for estimate in _TIME_RE.finditer(line):
                        duration = _parse_duration_s(estimate["duration"])
                        if duration is None:
                            continue
                        if estimate["total"]:
                            total_time_s = duration
                            break
                        if estimate["model"]:
                            model_time_s = model_time_s or duration
                        else:
                            normal_time_s = normal_time_s or duration
                if header_printer_model is None:
                    m_pm = _PRINTER_MODEL_RE.match(line)
                    if m_pm:
                        header_printer_model = _clean_meta_str(m_pm.group(1))
                if header_printer_model_id is None:
                    m_pmid = _PRINTER_MODEL_ID_RE.match(line)
                    if m_pmid:
                        header_printer_model_id = _clean_meta_str(m_pmid.group(1))
                if header_printer_settings_id is None:
                    m_psid = _PRINTER_SETTINGS_ID_RE.match(line)
                    if m_psid:
                        header_printer_settings_id = _clean_meta_str(m_psid.group(1))
                if header_nozzle_mm is None:
                    m_nz = _NOZZLE_DIAM_RE.match(line)
                    if m_nz:
                        header_nozzle_mm = _parse_first_float(m_nz.group(1))
                if not header_filament_types:
                    m_ft = _FILAMENT_TYPE_RE.match(line)
                    if m_ft:
                        header_filament_types = list(_parse_str_list(m_ft.group(1)))
                if not spiral_vase and _SPIRAL_VASE_RE.match(line):
                    spiral_vase = True
                if "=" in line:
                    m_kv = _CONFIG_KV_RE.match(line)
                    if m_kv and m_kv.group(1) in SLICER_CONFIG_KEYS and m_kv.group(1) not in slicer_cfg:
                        slicer_cfg[m_kv.group(1)] = m_kv.group(2)
            if "printing" in line.lower():
                m_lid = _LABEL_ID_RE.match(line)
                if m_lid:
                    if m_lid.group(1) not in label_ids_seen:
                        label_ids_seen.add(m_lid.group(1))
                        label_ids.append(m_lid.group(1))
                    _begin_model_block()
                    continue
                m_obj = _PRINTING_OBJ_RE.match(line)
                if m_obj:
                    obj_label = m_obj.group(1).strip()
                    if obj_label and obj_label not in named_objects_seen:
                        named_objects_seen.add(obj_label)
                        named_objects.append(obj_label)
                    # Keep the machine-block boundary for tool and hazard checks. PrusaSlicer's
                    # empty declarations name objects before startup, so wait for deposition.
                    in_start_block = False
                    saw_preamble = True
                    pending_object = True
                    continue
                if pending_object and _STOP_PRINTING_OBJ_RE.match(line):
                    pending_object = False
                    if startup_label:
                        _reset_feature()
                    continue
            up = line.upper()
            marker = up[1:].strip()
            if (m_fl := _FLUSH_MARKER_RE.match(line)) is not None:
                # Whole-line match only: Bambu echoes `; change_filament_gcode = ...FLUSH_START...` in its config.
                pending_wall = False
                in_flush = m_fl.group(1).upper() == "START"
                continue
            if up.startswith(_FEATURE_PREFIXES):
                label, separator, _ = line.split(":", 1)[1].partition(";")
                label = label.strip()
                feature_annotated = bool(separator)
                feature = _classify_feature(label)
                role = _classify_role(label)
                low_lbl = label.lower()
                feature_label_low = low_lbl
                if pending_wall and (feature != "model" or not re.search(r"\b(?:perimeter|wall)\b", low_lbl)):
                    pending_wall = False
                startup_label = not saw_model_marker and low_lbl in _STARTUP_LABELS
                last_startup = None
                corner_leg = None
                confirmed_return = False
                reset_or_retracted = False
                if "custom" not in low_lbl and "prime" not in low_lbl and "purge" not in low_lbl:
                    _begin_model_block()
                if "support interface" in low_lbl and z > 0:
                    support_interface_zs.add(round(z, 2))
            elif _LAYER_CHANGE_RE.match(marker):
                # The Z marker follows; until then fall back to raw extrusion Z.
                in_flush = False  # a flush never spans a layer change; guards against an unclosed FLUSH_START
                if marker_z is not None:
                    prev_marker_z = marker_z
                marker_z = None
                marker_h = None
                _begin_model_block()
            elif marker.startswith(("LAYER_CHANGE", "CHANGE_LAYER")):
                saw_layer_metadata = True
            elif _mesh_start(marker):
                _begin_model_block()
            elif m_lz := _LAYER_Z_MARKER_RE.match(line):
                if marker_z is not None:
                    prev_marker_z = marker_z
                marker_z = float(m_lz.group(1))
                if pending_wall and first_deposition is not None and abs(marker_z - first_deposition.z) > _MOTION_EPS:
                    pending_wall = False
                layer_seen = True
                in_flush = False
                marker_h = None
                _begin_model_block()
            elif m_lh := _LAYER_H_MARKER_RE.match(line):
                h_val = float(m_lh.group(1))
                marker_h = h_val if h_val > 0.0 else None
            elif marker in _PRINT_START:
                has_start = True
                if marker == "EXECUTABLE_BLOCK_START" and startup_only and not (in_start_block or startup_label or saw_model_marker):
                    # An unlabelled wall is enough to rule out an initial nozzle load.
                    executable_preamble = True
                    saw_preamble = True
                else:
                    _begin_model_block()
            elif marker in _MACHINE_START:
                pending_wall = False
                has_start = True
                in_start_block = True
            elif marker in _MACHINE_END:
                pending_wall = False
                has_end = True
                # End only the paired startup feature. An executable block may
                # also span the entire print and end with a real shutdown purge.
                closes_executable = executable_preamble and marker == "EXECUTABLE_BLOCK_END"
                ends_startup = in_start_block or (closes_executable and not saw_model_marker)
                if ends_startup and feature_label_low in _STARTUP_LABELS:
                    _reset_feature()
                    saw_preamble = True
                if closes_executable:
                    executable_preamble = False
                in_start_block = False
            continue

        code_part = line.split(";", 1)[0].strip()
        if not code_part:
            continue
        cmd = code_part.split()[0].upper()

        if cmd == "G90":
            abs_xyz = True
            continue
        if cmd == "G91":
            abs_xyz = False
            continue
        if cmd == "M82":
            abs_e = True
            continue
        if cmd == "M83":
            abs_e = False
            continue
        if cmd in ("G10", "G11"):  # A firmware retract or recover interrupts the wall.
            pending_wall = False
            continue
        if cmd == "G92":
            pending_wall = False
            params = {k.upper(): float(v) for k, v in _NUM_RE.findall(code_part[3:])}
            if "X" in params:
                x = params["X"]
            if "Y" in params:
                y = params["Y"]
            if "Z" in params:
                z = params["Z"]
            if "E" in params:
                e = params["E"]
                if startup_label and last_startup is not None and e == 0:
                    reset_or_retracted = True
            continue
        if cmd in ("EXCLUDE_OBJECT_DEFINE", "EXCLUDE_OBJECT_START", "EXCLUDE_OBJECT_END"):
            m_name = _EXCLUDE_OBJ_NAME_RE.search(code_part)
            if m_name:
                obj_name = m_name.group(1).strip()
                if obj_name and obj_name not in named_objects_seen:
                    named_objects_seen.add(obj_name)
                    named_objects.append(obj_name)
            if cmd == "EXCLUDE_OBJECT_START":
                _begin_model_block()
            continue
        if cmd == "M624":
            payload = code_part[4:].strip()
            if payload and payload not in m624_objects_seen:
                m624_objects_seen.add(payload)
                m624_objects.append(payload)
            _begin_model_block()
            continue
        if cmd == "M625":
            continue
        if cmd == "G28":
            pending_wall = False
            has_start = True
            tokens = [tok.upper() for tok in code_part.split()[1:]]
            axes = {tok[0] for tok in tokens if tok and tok[0] in ("X", "Y", "Z")}
            if not axes:
                x = y = z = 0.0
            else:
                if "X" in axes:
                    x = 0.0
                if "Y" in axes:
                    y = 0.0
                if "Z" in axes:
                    z = 0.0
            continue
        if cmd == "G29":
            has_start = True
            continue
        if cmd in ("M104", "M109", "M140", "M190"):
            params = {k.upper(): float(v) for k, v in _NUM_RE.findall(code_part[4:])}
            target = params.get("S")
            if target is None and cmd in ("M109", "M190"):
                target = params.get("R")
            if target is None or not math.isfinite(target):
                continue
            if cmd in ("M104", "M109"):
                tool = params.get("T", tools.active)
                if tool is None:
                    # Only matching targets are certain regardless of which heater
                    # received the command. S0 still supplies shutdown evidence below.
                    nozzle_targets = {idx: temp for idx, temp in nozzle_targets.items() if temp == target}
                elif not 0 <= tool < 255 or int(tool) != tool:
                    continue
                else:
                    nozzle_targets[int(tool)] = target if target >= 150.0 else None
            else:
                bed_target = target if target >= 30.0 else None
            if target == 0.0:
                has_end = True
            continue
        if cmd == "M84":
            has_end = True
            continue
        if cmd.startswith("T") and cmd.isascii() and cmd[1:].isdigit():
            prior = tools.active
            tools.select(cmd)
            if tools.active != prior:
                pending_wall = False
                retracted_mm = 0.0
            continue

        if cmd not in ("G0", "G1", "G2", "G3"):
            continue

        params = {k.upper(): float(v) for k, v in _NUM_RE.findall(code_part[len(cmd) :])}
        if "F" in params and params["F"] > 0:
            feed_mm_min = params["F"]

        nx, ny, nz, e, de = _move_endpoint(params, x, y, z, e, abs_xyz, abs_e)
        extruding = de > 1e-6
        # A Z hop can end on the same move that restores a retraction. Track
        # E deltas in either mode, independently of the extruder coordinate.
        recovering = extruding and de <= retracted_mm + 1e-6
        if de < -1e-6 or retracted_mm:
            retracted_mm = max(0.0, retracted_mm - de)
        if extruding:
            total_e += de
            if in_flush:
                if layer_seen:
                    flush_e += de
            elif "prime tower" in feature_label_low or "wipe tower" in feature_label_low:
                prime_e += de
        elif de < -1e-6 and startup_label and last_startup is not None:
            reset_or_retracted = True
        if pending_wall and (
            in_flush or in_start_block or abs(nz - z) > _MOTION_EPS
            or (not extruding and (de != 0 or cmd in ("G2", "G3") or math.hypot(nx - x, ny - y) > _MOTION_EPS))
        ):
            pending_wall = False

        if in_flush:
            # AMS flush/purge moves go to the purge chute; they are not part of any printed layer.
            np_run_open = False
            x, y, z = nx, ny, nz
            continue

        is_candidate = False
        if extruding:
            dz = nz - z
            if nz < 0.0:
                # Record negative-Z bed-crash extrusion bounds so G001 flags it
                min_z = min(min_z, nz)
                max_z = max(max_z, nz)
            if cmd in ("G2", "G3"):
                segs = _interpolate_arc(
                    x,
                    y,
                    nx,
                    ny,
                    params.get("I"),
                    params.get("J"),
                    clockwise=(cmd == "G2"),
                    r_val=params.get("R"),
                )
                xy_dist = sum(math.hypot(sx1 - sx0, sy1 - sy0) for sx0, sy0, sx1, sy1 in segs)
            else:
                segs = [(x, y, nx, ny)]
                xy_dist = math.hypot(nx - x, ny - y)

            has_xy = xy_dist > _MOTION_EPS
            if not has_xy:
                pending_wall = False
            if pending_object and has_xy:
                _begin_model_block()
                pending_object = False
            depositing = (nz > 0.0 or nz < -0.5) and (has_xy or (not recovering and abs(dz) > _MOTION_EPS))
            lateral = depositing and has_xy
            if lateral and startup_label and not in_start_block:
                # Compare actual lateral strokes. Resets, Z hops and stationary
                # unretractions between them can occur in either order.
                flat = abs(dz) <= _MOTION_EPS
                stroke = _StartupStroke(x, y, nx, ny, nz, tools.active, de, cmd in ("G0", "G1") and flat)
                if last_startup is not None:
                    moved_xy = math.hypot(x - last_startup.x1, y - last_startup.y1) > _MOTION_EPS
                    moved_z = abs(z - last_startup.z) > _MOTION_EPS
                    # Compare deposition heights regardless of direction. A hop
                    # back to the original height can still be a return stroke.
                    reverse = not moved_z and stroke.parallel(last_startup) and stroke.dot(last_startup) < 0
                    if reset_or_retracted or stroke.tool != last_startup.tool or (flat and (moved_xy or moved_z or reverse)):
                        # Inspect a bounded prefix only. The main iterator still records
                        # every piece with its own speed, coordinates and extrusion.
                        matched = False
                        if reverse:
                            lines, ahead = tee(lines)
                            limit = min(_RETURN_LOOKAHEAD_LINES, max_gcode_lines - line_count)
                            matched = _complete_return(last_startup, corner_leg, stroke, islice(ahead, limit), e, abs_xyz, abs_e)
                            del ahead
                        corner_leg = None
                        if matched:
                            confirmed_return = True
                        else:
                            # A Z-only approach starts the next wall. If flow also
                            # stayed constant, an unmarked Custom level could be
                            # part of the same stack. Keep just its raw totals.
                            if (
                                startup_only and moved_z and not moved_xy and feature_label_low == "custom"
                                and not confirmed_return and last_startup.same_flow(stroke)
                            ):
                                prior_z = round(last_startup.z, 2)
                                unmarked_level = prior_z, layer_times.get(prior_z, 0.0), level_len.get(prior_z, 0.0)
                            _reset_feature()
                            pending_wall = flat and startup_only and first_deposition is None and not saw_preamble
                    elif not moved_z and stroke.flat_line and last_startup.flat_line:
                        extended = last_startup.extend(stroke)
                        if extended is not None:
                            stroke = extended
                        else:
                            corner_leg = last_startup if abs(stroke.dot(last_startup)) <= _MOTION_EPS else None
                    else:
                        corner_leg = None
                last_startup = stroke
                reset_or_retracted = False
            if lateral and not (startup_label or in_start_block):
                # The first stroke outside a provisional machine block anchors
                # the print and its heater targets, even before a feature label.
                if saw_preamble or first_in_start_block:
                    saw_model_marker = True
                if startup_only:
                    # Only the initial run of explicit startup moves is provisional. If its
                    # end is missing, keep the raw layers. Never reset at a late marker.
                    startup_only = False
                    had_startup = bool(layer_zs)
                    startup_np_end = len(np_candidates)
                    np_run_open = False
                    layer_zs.clear()
                    layer_times.clear()
                    level_len.clear()

            # Ramps that stay inside the current marker layer (scarf seams) are planar-layer moves.
            in_layer_ramp = _in_marker_layer(z) and _in_marker_layer(nz)
            mk4_startup_purge = (
                not (saw_model_marker or saw_preamble or saw_layer_metadata)
                and seg_seen == 0
                # G007 still requires the exact startup label or a machine block.
                and (in_start_block or (startup_label and not feature_annotated))
                and cmd in ("G0", "G1")
                and (x, y, z) == (0.0, -4.0, 15.0)
                and (nx, ny, nz) == (15.0, -4.0, 0.2)
            )
            if abs(dz) > 1e-4 and xy_dist > 1e-3 and (nz > 0.0 or z > 0.0) and not in_layer_ramp and not mk4_startup_purge:
                non_planar_moves += 1
                abs_dz = abs(dz)
                if abs_dz > max_non_planar_dz:
                    max_non_planar_dz = abs_dz
                ang_deg = math.degrees(math.atan2(abs_dz, xy_dist))
                if ang_deg > max_non_planar_angle:
                    max_non_planar_angle = ang_deg
                if first_non_planar_loc is None:
                    first_non_planar_loc = (round(nx, 1), round(ny, 1), round(nz, 2))
                if not layer_seen:
                    if len(np_candidates) < _MAX_NON_PLANAR_CANDIDATES * 7:
                        if np_run_open:
                            np_run_lo[-1] = min(np_run_lo[-1], z, nz)
                            np_run_hi[-1] = max(np_run_hi[-1], z, nz)
                        else:
                            np_run_lo.append(min(z, nz))
                            np_run_hi.append(max(z, nz))
                        np_candidates.extend((z, nz, abs_dz, ang_deg, nx, ny, len(np_run_lo) - 1))
                        is_candidate = True
                    else:
                        np_overflow = True

            if depositing:
                # Capture at the physical move, including excess extrusion on a
                # Z return with no XY segment. Only startup targets are provisional.
                if (
                    nz > 0 and feature != "brim"
                    and (targets_in_start_block is None or (targets_in_start_block and not in_start_block))
                ):
                    active = tools.active
                    nozzle_temp = nozzle_targets.get(active) if active is not None else None
                    bed_temp = bed_target
                    targets_in_start_block = in_start_block
                if tools.unresolved is None:
                    if not in_start_block:
                        depositing_tools.add(tools.last_explicit)
                elif feature != "brim":
                    if in_start_block and startup_only:
                        unresolved_startup = unresolved_startup or (tools.unresolved, line_count)
                    elif unresolved_deposition is None:
                        unresolved_deposition = tools.unresolved, line_count
                if cmd in ("G2", "G3"):
                    arc_moves += 1
                else:
                    linear_moves += 1

                rz = round(marker_z, 2) if marker_z is not None and _in_marker_layer(nz) else round(nz, 2)
                level_len.setdefault(rz, 0.0)  # Z+E-only moves still make a layer the fallback may fold
                if not layer_zs or abs(layer_zs[-1] - rz) > _LEVEL_TOL_MM:
                    layer_zs.append(rz)

                seg_in_model = (not in_start_block) and saw_model_marker
                # Either label can arrive first. Incompatible labels cancel the
                # pending wall as soon as they appear, even between two strokes.
                if pending_wall and first_deposition is not None and seg_in_model and marker_z is not None and feature_label_low:
                    # Keep the actual onset and targets even if preview thinning dropped it.
                    first_deposition = replace(first_deposition, in_model_block=True)
                    for i in range(len(segments) - 1, -1, -1):
                        segment = segments[i]
                        if segment.feature != "model" or segment.z != round(first_deposition.z, 2):
                            break
                        segments[i] = replace(segment, in_model_block=True)
                    pending_wall = False
                if (
                    "brim" in feature_label_low
                    and "prime" not in feature_label_low
                    and "tower" not in feature_label_low
                    and nz <= 0.65
                    and len(brim_segs) < 20_000
                ):
                    brim_segs.extend(segs)
                for sx0, sy0, sx1, sy1 in segs:
                    seg_len = math.hypot(sx1 - sx0, sy1 - sy0)
                    if seg_len <= _MOTION_EPS:
                        continue
                    if feature != "brim":
                        if nz > 0:
                            if first_deposition is None or (seg_in_model and first_in_start_block):
                                first_deposition = ToolpathSegment(nz, sx0, sy0, sx1, sy1, feature, seg_in_model, role)
                                started_before_deposition = has_start
                                first_in_start_block = in_start_block
                            has_end = False
                        min_x = min(min_x, sx0, sx1)
                        max_x = max(max_x, sx0, sx1)
                        min_y = min(min_y, sy0, sy1)
                        max_y = max(max_y, sy0, sy1)
                        min_z = min(min_z, nz)
                        max_z = max(max_z, nz)
                    if feature == "support":
                        support_len += seg_len
                    elif feature == "model":
                        model_len += seg_len
                    layer_times[rz] = layer_times.get(rz, 0.0) + seg_len / max(feed_mm_min / 60.0, 1.0)
                    level_len[rz] = level_len.get(rz, 0.0) + seg_len
                    seg_seen += 1
                    if seg_seen % seg_stride == 0:
                        segments.append(
                            ToolpathSegment(rz, sx0, sy0, sx1, sy1, feature, in_model_block=seg_in_model, role=role)
                        )
                        if len(segments) >= max_segments:
                            # Prefer thinning infill segments first so closed outer-wall/perimeter loops
                            # stay intact for G003 footprint reconstruction on large multi-hundred-layer prints.
                            non_infill = [s for s in segments if s.role != "infill"]
                            if len(non_infill) < int(0.8 * max_segments):
                                infill_only = [s for s in segments if s.role == "infill"][::2]
                                segments = non_infill + infill_only
                            else:
                                segments = segments[::2]
                                seg_stride *= 2

        if extruding or (nx, ny, nz) != (x, y, z):
            np_run_open = is_candidate  # travel or a planar extrusion ends a run; feed-rate-only or retract lines don't
        x, y, z = nx, ny, nz

    if startup_only and unresolved_startup is not None:
        # Without a subsequent print, the provisional machine block supplies the raw layers.
        unresolved_deposition = unresolved_startup

    if unmarked_level is not None and not saw_model_marker:
        prior_z, seconds, length = unmarked_level
        # Preserve a distinct raw level, never add prime time to a printed one.
        if prior_z not in level_len and (not layer_zs or abs(layer_zs[0] - prior_z) > _LEVEL_TOL_MM):
            layer_zs.append(prior_z)
            layer_times[prior_z] = seconds
            level_len[prior_z] = length

    if not layer_seen:
        # No `;Z:` / `; Z_HEIGHT:` markers (stripped or marker-less G-code): fold scarf-seam ramp steps into
        # the layer above them, as the marker band does for marker-carrying files.
        zmap, ramp_bands = _scarf_layer_map(level_len)
        if zmap:
            layer_zs = [zmap.get(lz, lz) for lz in layer_zs]
            merged_times: dict[float, float] = {}
            for lz, t in layer_times.items():
                key = zmap.get(lz, lz)
                merged_times[key] = merged_times.get(key, 0.0) + t
            layer_times = merged_times
            # A startup stroke can share a Z with a scarf step. Keep its actual height and slope.
            segments = [
                replace(s, z=zmap[s.z]) if s.z in zmap and (not had_startup or s.in_model_block) else s
                for s in segments
            ]
            support_interface_zs = {zmap.get(sz, sz) for sz in support_interface_zs}
            if not np_overflow:
                non_planar_moves = 0
                max_non_planar_dz = max_non_planar_angle = 0.0
                first_non_planar_loc = None
                for k in range(0, len(np_candidates), 7):
                    cz, cnz, c_dz, c_ang, cx, cy, c_run = np_candidates[k : k + 7]
                    rz0, rz1 = round(cz, 2), round(cnz, 2)
                    run_lo, run_hi = np_run_lo[int(c_run)], np_run_hi[int(c_run)]
                    # A scarf ramp touches a folded level, and its whole run climbs under one layer and ends at the top.
                    top = zmap.get(rz1, rz1)
                    band = ramp_bands.get(top, 0.0)
                    if (
                        k >= startup_np_end
                        and (rz0 in zmap or rz1 in zmap)
                        and run_hi - run_lo <= band + _LAYER_BAND_TOL_MM
                        and abs(run_hi - top) <= _LAYER_BAND_TOL_MM
                    ):
                        lo_z = top - band - _LAYER_BAND_TOL_MM
                        hi_z = top + _LAYER_BAND_TOL_MM
                        if lo_z <= cz <= hi_z and lo_z <= cnz <= hi_z:
                            continue
                    non_planar_moves += 1
                    max_non_planar_dz = max(max_non_planar_dz, c_dz)
                    max_non_planar_angle = max(max_non_planar_angle, c_ang)
                    if first_non_planar_loc is None:
                        first_non_planar_loc = (round(cx, 1), round(cy, 1), round(cnz, 2))

    uniq_layers = sorted(set(layer_zs))
    layer_h: float | None = None
    if len(uniq_layers) >= 3:
        diffs = [round(b - a, 3) for a, b in zip(uniq_layers[1:], uniq_layers[2:], strict=False) if 0.03 <= b - a <= 1.0]
        if diffs:
            layer_h = float(np.median(diffs))

    # Resolve filament mass: header total > header per-slot sum > slice_info weight > slice_info filament sum > extrusion est.
    filament_g: float | None = total_filament_g
    if filament_g is None and header_filament_weights:
        filament_g = round(sum(header_filament_weights), 2)
    if filament_g is None and plate_meta is not None:
        if plate_meta.weight_g is not None:
            filament_g = round(plate_meta.weight_g, 2)
        elif plate_meta.filaments:
            fil_weights = [f["used_g"] for f in plate_meta.filaments if f.get("used_g") is not None]
            if fil_weights:
                filament_g = round(sum(fil_weights), 2)
    plate_filaments = plate_meta.filaments if plate_meta else ()
    declared_slots: set[int] = set()
    for filament in plate_filaments:
        slot_id = filament.get("id") or ""
        slot = int(slot_id) if re.fullmatch(r"[0-9]{1,3}", slot_id) else 0
        if not 1 <= slot <= 255:
            continue
        declared_slots.add(slot)
        if (
            (filament.get("used_m") or 0) > 0
            or (filament.get("used_g") or 0) > 0
            or filament.get("used_for_object")
            or filament.get("used_for_support")
        ):
            used_slots.add(slot)
    ambiguous_invalid_density = False
    if None in depositing_tools:
        if len(depositing_tools) > 1 or not (used_slots or declared_slots):
            used_slots.add(1)
        elif not used_slots:
            if len(declared_slots) == 1:
                used_slots.update(declared_slots)
            else:
                ambiguous_invalid_density = declared_slots <= invalid_density
    used_slots.update(tool + 1 for tool in depositing_tools if tool is not None)
    invalid_used = tuple(sorted(invalid_density & used_slots))
    if invalid_used or ambiguous_invalid_density or unresolved_deposition is not None:
        filament_g = None
    elif filament_g is None and total_e > 0:
        filament_g = round((total_e * 2.4053 / 1000.0) * 1.24, 2)

    prediction_s = plate_meta.prediction_s if plate_meta else None
    print_time_s = total_time_s or normal_time_s or prediction_s or model_time_s

    # Resolve structured slicer/AMS metadata
    eff_printer_model_id = (plate_meta.printer_model_id if plate_meta else None) or header_printer_model_id
    eff_printer_model = (
        (plate_meta.printer_model if plate_meta else None)
        or header_printer_model
        or (project_meta.printer_model if project_meta else None)
    )
    eff_printer_settings_id = header_printer_settings_id or (project_meta.printer_settings_id if project_meta else None)
    eff_nozzle_mm = (
        (plate_meta.nozzle_diameter_mm if plate_meta else None)
        or header_nozzle_mm
        or (project_meta.nozzle_diameter_mm if project_meta else None)
    )
    eff_bed_type = (project_meta.curr_bed_type if project_meta else None) or _clean_meta_str(slicer_cfg.get("curr_bed_type"))

    filaments: list[dict[str, Any]] = []
    used_filament_count = 0
    if plate_meta is not None and plate_meta.filaments:
        filaments = [dict(f) for f in plate_meta.filaments]
        used_filament_count = sum(1 for f in filaments if _is_filament_used(f))
    elif header_filament_weights:
        used_indices = [idx for idx, w in enumerate(header_filament_weights) if w > 0.0]
        used_filament_count = len(used_indices)
        for idx in used_indices:
            ftype: str | None = None
            if idx < len(header_filament_types):
                ftype = header_filament_types[idx]
            elif len(header_filament_types) == 1:
                ftype = header_filament_types[0]
            filaments.append(
                {
                    "id": str(idx + 1),
                    "type": ftype,
                    "color": None,
                    "used_g": round(header_filament_weights[idx], 2),
                    "used_m": None,
                    "tray_info_idx": None,
                }
            )
    elif header_filament_types:
        # Types-only headers list configured AMS/extruder slots, not necessarily used filaments.
        for idx, ftype in enumerate(header_filament_types):
            filaments.append(
                {
                    "id": str(idx + 1),
                    "type": ftype,
                    "color": None,
                    "used_g": None,
                    "used_m": None,
                    "tray_info_idx": None,
                }
            )

    declared_types: list[str] = [
        str(f["type"]) for f in filaments if _is_filament_used(f) and f.get("type")
    ]
    if not declared_types and header_filament_types:
        declared_types = list(header_filament_types)
    if not declared_types and project_meta is not None and project_meta.filament_types:
        declared_types = list(project_meta.filament_types)

    # Minimum layer time across upper layers (skip very top cap and first 2 layers)
    min_lt: float | None = None
    if len(uniq_layers) >= 6:
        mid_times = [layer_times[lz] for lz in uniq_layers[2:-1] if lz in layer_times]
        if mid_times:
            min_lt = min(mid_times)

    if not math.isfinite(min_x):
        min_x = min_y = min_z = max_x = max_y = max_z = 0.0

    id_to_name = dict(plate_meta.object_names_by_id) if plate_meta is not None else {}
    if named_objects:
        object_names = tuple(named_objects)
    elif label_ids:
        object_names = tuple(id_to_name.get(lid, f"label_id {lid}") for lid in label_ids)
    elif id_to_name:
        object_names = tuple(id_to_name.values())
    else:
        # Raw M624 payloads are bitmasks; keep single-object masks only (multi-bit masks select every object on a layer).
        bits: list[int] = []
        for payload in m624_objects:
            mask = _decode_m624_mask(payload)
            if mask and mask & (mask - 1) == 0 and mask.bit_length() - 1 not in bits:
                bits.append(mask.bit_length() - 1)
        object_names = tuple(f"object_{b}" for b in bits)

    return GcodeAnalysis(
        source=source,
        filament_g=filament_g,
        print_time_s=print_time_s,
        layer_count=len(uniq_layers),
        layer_height_mm=layer_h,
        nozzle_temp_c=nozzle_temp,
        bed_temp_c=bed_temp,
        tool_changes=tools.changes,
        has_start_gcode=started_before_deposition if first_deposition else has_start,
        has_end_gcode=has_end,
        first_deposition=first_deposition,
        bbox_min=(round(min_x, 2), round(min_y, 2), round(min_z, 2)),
        bbox_max=(round(max_x, 2), round(max_y, 2), round(max_z, 2)),
        model_length_mm=round(model_len, 1),
        support_length_mm=round(support_len, 1),
        support_contact_zs=tuple(sorted(support_interface_zs)),
        min_layer_time_s=min_lt,
        arc_moves=arc_moves,
        linear_moves=linear_moves,
        segments=segments,
        object_names=object_names,
        slicer_config=dict(slicer_cfg),
        invalid_density_slots=invalid_used,
        ambiguous_invalid_density=ambiguous_invalid_density,
        unresolved_deposition=unresolved_deposition,
        flush_mm=round(flush_e, 2),
        prime_tower_mm=round(prime_e, 2),
        brim_segments=tuple(brim_segs),
        has_model_markers=saw_model_marker and (first_deposition is None or first_deposition.in_model_block),
        spiral_vase=spiral_vase,
        non_planar_moves=non_planar_moves,
        max_non_planar_dz_mm=round(max_non_planar_dz, 3),
        max_non_planar_angle_deg=round(max_non_planar_angle, 1),
        first_non_planar_loc=first_non_planar_loc,
        printer_model=eff_printer_model,
        printer_model_id=eff_printer_model_id,
        printer_settings_id=eff_printer_settings_id,
        nozzle_diameter_mm=eff_nozzle_mm,
        bed_type=eff_bed_type,
        filaments=tuple(filaments),
        declared_filament_types=tuple(declared_types),
        used_filament_count=used_filament_count,
        slice_info_present=plate_meta is not None,
        dropped_printer_model_id=bool(plate_meta.dropped_printer_model_id) if plate_meta is not None else False,
        plate_label=plate_label,
        plate_count=1,
    )


def _gcode_members(names: list[str]) -> dict[str, int]:
    """Assign the lowest free numbers to named members, then return all plates in number order."""
    members = sorted(
        (
            n
            for n in names
            if n.lower().endswith(".gcode") and "__macosx/" not in n.lower() and not Path(n).name.startswith("._")
        ),
        key=lambda name: (_plate_sort_key(name), name),
    )
    if len(set(members)) != len(members):
        raise ValueError("duplicate G-code member name")
    numbers: dict[str, int] = {}
    reserved: set[int] = set()
    for member in members:
        number = _plate_index_from_name(member)
        if number is not None:
            if number < 1:
                raise ValueError("plate number must be positive")
            if number in reserved:
                raise ValueError(f"duplicate plate number {number} in G-code members")
            reserved.add(number)
            numbers[member] = number
    available = (number for number in range(1, len(members) + 1) if number not in reserved)
    for member in members:
        if member not in numbers:
            numbers[member] = next(available)
    return dict(sorted(numbers.items(), key=lambda item: item[1]))


def gcode_plate_numbers(path: str | Path) -> list[int]:
    """List the plate numbers in a .gcode.3mf archive (``[1]`` for a plain .gcode file)."""
    p = Path(path)
    if not p.name.lower().endswith(".gcode.3mf"):
        return [1]
    try:
        with zipfile.ZipFile(p, "r") as zf:
            return list(_gcode_members(zf.namelist()).values())
    except zipfile.BadZipFile as e:
        raise ValueError(f"{p.name}: invalid .gcode.3mf archive: {e}") from e


def validate_plate(path: str | Path, plate: int | None) -> None:
    """Raise ValueError when `plate` is not a plate in the G-code target (no-op for ``None``)."""
    if plate is None:
        return
    if isinstance(plate, bool) or not isinstance(plate, int) or plate < 1:
        raise ValueError(f"plate must be a positive integer, got {plate!r}")
    available = gcode_plate_numbers(path)
    if plate not in available:
        raise ValueError(f"{Path(path).name}: no plate {plate} (plates: {', '.join(map(str, available)) or 'none'})")


def parse_gcode_plates(
    path: str | Path, *, max_segments: int = 1_000_000, plate: int | None = None
) -> list[GcodeAnalysis]:
    """Parse every plate in a .gcode.3mf archive (sorted numerically) or a single plain .gcode file.

    ``plate`` keeps only that plate number (``plate_N`` in the archive member name).
    """
    validate_plate(path, plate)
    max_total_bytes = _resolve_cap("MAX_GCODE_TOTAL_BYTES", MAX_GCODE_TOTAL_BYTES, _DEFAULT_MAX_GCODE_TOTAL_BYTES)
    max_meta_bytes = _resolve_cap("MAX_GCODE_META_BYTES", MAX_GCODE_META_BYTES, _DEFAULT_MAX_GCODE_META_BYTES)
    p = Path(path)
    if not p.name.lower().endswith(".gcode.3mf"):
        st = p.stat()
        if st.st_size > max_total_bytes:
            raise ValueError(f"{p.name}: G-code file exceeds {max_total_bytes // (1024 * 1024)} MiB cap")
        text = p.read_text(encoding="utf-8", errors="replace")
        return [_parse_gcode_text(text, source=p.name, max_segments=max_segments)]

    try:
        with zipfile.ZipFile(p, "r") as zf:
            names = zf.namelist()
            numbers = _gcode_members(names)
            if not numbers:
                raise ValueError(f"{p.name}: no .gcode entry inside .gcode.3mf archive")
            gcode_members = [member for member, number in numbers.items() if plate is None or number == plate]

            declared_total = sum(zf.getinfo(m).file_size for m in gcode_members)
            if declared_total > max_total_bytes:
                raise ValueError(
                    f"{p.name}: declared decompressed G-code ({declared_total} bytes) exceeds "
                    f"{max_total_bytes // (1024 * 1024)} MiB cap"
                )

            lower_map = {n.lower(): n for n in names}
            slice_by_idx: dict[int, _SlicePlateMeta] = {}
            slice_name = lower_map.get("metadata/slice_info.config")
            if slice_name is not None:
                raw_slice = _read_zip_member_limited(
                    zf, slice_name, max_meta_bytes, p.name, max_meta_bytes, "slice_info.config"
                )
                slice_by_idx, slice_ordered = _parse_slice_info_xml(raw_slice)
                unmatched = [number for number in numbers.values() if number not in slice_by_idx]
                unindexed = [record for record in slice_ordered if record.index is None]
                if len(unmatched) == len(unindexed):
                    slice_by_idx.update(zip(unmatched, unindexed, strict=True))

            proj_meta: _ProjectMeta | None = None
            proj_name = lower_map.get("metadata/project_settings.config")
            if proj_name is not None:
                raw_proj = _read_zip_member_limited(
                    zf, proj_name, max_meta_bytes, p.name, max_meta_bytes, "project_settings.config"
                )
                proj_meta = _parse_project_settings_json(raw_proj)

            gcode_budget = max_total_bytes
            plates: list[GcodeAnalysis] = []
            for member in gcode_members:
                plate_label = Path(member).stem
                p_meta = slice_by_idx.get(numbers[member])

                raw_gcode = _read_zip_member_limited(
                    zf, member, gcode_budget, p.name, max_total_bytes, f"decompressed G-code ({plate_label})"
                )
                gcode_budget -= len(raw_gcode)
                text = raw_gcode.decode("utf-8", errors="replace")
                plates.append(
                    _parse_gcode_text(
                        text,
                        source=p.name,
                        plate_label=plate_label,
                        plate_meta=p_meta,
                        project_meta=proj_meta,
                        max_segments=max_segments,
                    )
                )
                plates[-1].from_multi_plate = len(numbers) > 1
                plates[-1].plate_number = numbers[member]
            return plates
    except zipfile.BadZipFile as e:
        raise ValueError(f"{p.name}: invalid .gcode.3mf archive: {e}") from e


def parse_gcode(path: str | Path, *, max_segments: int = 1_000_000, plate: int | None = None) -> GcodeAnalysis:
    """Parse .gcode or .gcode.3mf (including multi-plate archives) with full G0/G1/G2/G3 arc support.

    ``plate`` analyses only that plate of a multi-plate .gcode.3mf.
    """
    p = Path(path)
    plates = parse_gcode_plates(p, max_segments=max_segments, plate=plate)
    if len(plates) == 1:
        return plates[0]

    fil_vals = [pl.filament_g for pl in plates if pl.filament_g is not None]
    invalid_used = tuple(sorted({slot for pl in plates for slot in pl.invalid_density_slots}))
    ambiguous_invalid_density = any(pl.ambiguous_invalid_density for pl in plates)
    time_vals = [pl.print_time_s for pl in plates if pl.print_time_s is not None]
    nozzle_temps = [pl.nozzle_temp_c for pl in plates if pl.nozzle_temp_c is not None]
    bed_temps = [pl.bed_temp_c for pl in plates if pl.bed_temp_c is not None]
    min_lts = [pl.min_layer_time_s for pl in plates if pl.min_layer_time_s is not None]
    non_empty = [pl for pl in plates if pl.layer_count > 0 or pl.segments]
    if non_empty:
        bbox_min = (
            round(min(pl.bbox_min[0] for pl in non_empty), 2),
            round(min(pl.bbox_min[1] for pl in non_empty), 2),
            round(min(pl.bbox_min[2] for pl in non_empty), 2),
        )
        bbox_max = (
            round(max(pl.bbox_max[0] for pl in non_empty), 2),
            round(max(pl.bbox_max[1] for pl in non_empty), 2),
            round(max(pl.bbox_max[2] for pl in non_empty), 2),
        )
        render_segs = next((pl.segments for pl in non_empty if pl.segments), [])
    else:
        bbox_min = (0.0, 0.0, 0.0)
        bbox_max = (0.0, 0.0, 0.0)
        render_segs = []

    all_objects: list[str] = []
    seen_objs: set[str] = set()
    for pl in plates:
        for name in pl.object_names:
            if name not in seen_objs:
                seen_objs.add(name)
                all_objects.append(name)

    all_contact_zs = sorted({z for pl in plates for z in pl.support_contact_zs})
    agg_filaments = _aggregate_filaments(plates)
    agg_types: list[str] = []
    seen_types: set[str] = set()
    for pl in plates:
        for t in pl.declared_filament_types:
            if t not in seen_types:
                seen_types.add(t)
                agg_types.append(t)

    return GcodeAnalysis(
        source=p.name,
        filament_g=round(sum(fil_vals), 2) if fil_vals and not any(pl._mass_unavailable for pl in plates) else None,
        invalid_density_slots=invalid_used,
        ambiguous_invalid_density=ambiguous_invalid_density,
        print_time_s=round(sum(time_vals), 1) if time_vals else None,
        layer_count=sum(pl.layer_count for pl in plates),
        layer_height_mm=next((pl.layer_height_mm for pl in plates if pl.layer_height_mm is not None), None),
        nozzle_temp_c=max(nozzle_temps) if nozzle_temps else None,
        bed_temp_c=max(bed_temps) if bed_temps else None,
        tool_changes=sum(pl.tool_changes for pl in plates),
        has_start_gcode=all(pl.has_start_gcode for pl in plates),
        has_end_gcode=all(pl.has_end_gcode for pl in plates),
        bbox_min=bbox_min,
        bbox_max=bbox_max,
        model_length_mm=round(sum(pl.model_length_mm for pl in plates), 1),
        support_length_mm=round(sum(pl.support_length_mm for pl in plates), 1),
        support_contact_zs=tuple(all_contact_zs),
        min_layer_time_s=min(min_lts) if min_lts else None,
        arc_moves=sum(pl.arc_moves for pl in plates),
        linear_moves=sum(pl.linear_moves for pl in plates),
        segments=render_segs,
        object_names=tuple(all_objects),
        has_model_markers=any(pl.has_model_markers for pl in plates),
        spiral_vase=all(pl.spiral_vase for pl in plates),
        non_planar_moves=sum(pl.non_planar_moves for pl in plates),
        max_non_planar_dz_mm=max(pl.max_non_planar_dz_mm for pl in plates),
        max_non_planar_angle_deg=max(pl.max_non_planar_angle_deg for pl in plates),
        first_non_planar_loc=next((pl.first_non_planar_loc for pl in plates if pl.first_non_planar_loc is not None), None),
        printer_model=next((pl.printer_model for pl in plates if pl.printer_model is not None), None),
        printer_model_id=next((pl.printer_model_id for pl in plates if pl.printer_model_id is not None), None),
        printer_settings_id=next((pl.printer_settings_id for pl in plates if pl.printer_settings_id is not None), None),
        nozzle_diameter_mm=next((pl.nozzle_diameter_mm for pl in plates if pl.nozzle_diameter_mm is not None), None),
        bed_type=next((pl.bed_type for pl in plates if pl.bed_type is not None), None),
        filaments=agg_filaments,
        declared_filament_types=tuple(agg_types),
        used_filament_count=sum(1 for f in agg_filaments if _is_filament_used(f)),
        slice_info_present=any(pl.slice_info_present for pl in plates),
        dropped_printer_model_id=any(pl.dropped_printer_model_id for pl in plates),
        plate_label=None,
        plate_count=len(plates),
        plates=tuple(plates),
        slicer_config=next((dict(pl.slicer_config) for pl in plates if pl.slicer_config), {}),
        flush_mm=round(sum(pl.flush_mm for pl in plates), 2),
        prime_tower_mm=round(sum(pl.prime_tower_mm for pl in plates), 2),
        brim_segments=tuple(seg for pl in plates for seg in pl.brim_segments),
    )
