"""G-code & .gcode.3mf readback parser and linter (with full G2/G3 arc support).

Distilled from real Bambu P1S / OrcaSlicer / PrusaSlicer printing lessons:
- Bambu/Orca emit ~75%+ of curved paths (including organic tree supports) as G2/G3 arcs,
  so arc interpolation is mandatory for accurate toolpath checking and rendering.
- Layer-by-layer connectivity checks each layer against the immediate previous Z window
  (not cumulative earlier layers) to detect floating support/part islands.
- Readback catches placeholder start G-code, heat-creep bed/enclosure conflicts,
  unintended toolchanges, and over-fast tiny layers before hitting the printer.
"""

from __future__ import annotations

import math
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import shapely
from scipy.spatial import cKDTree
from shapely.geometry import Polygon
from shapely.ops import unary_union

from .profiles import PrintProfile
from .rules import Finding


@dataclass(frozen=True)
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

    def to_metrics(self) -> dict[str, Any]:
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
        }


_NUM_RE = re.compile(r"([XYZEIJRFSP])([+-]?(?:\d+(?:\.\d*)?|\.\d+))", re.IGNORECASE)
_FILAMENT_G_RE = re.compile(
    r"(?:total filament weight \[g\]|filament used \[g\])\s*[:=]\s*([\d.]+)", re.IGNORECASE
)
_TIME_RE = re.compile(
    r"(?:estimated printing time[^:=]*|model printing time|total estimated time)\s*[:=]\s*(.+)", re.IGNORECASE
)
_SPIRAL_VASE_RE = re.compile(r"^;\s*spiral_vase\s*[:=]\s*(1|true)\b", re.IGNORECASE)
_PRINTING_OBJ_RE = re.compile(r"^;\s*printing\s+object\s+(.+)$", re.IGNORECASE)
_EXCLUDE_OBJ_NAME_RE = re.compile(r"\bNAME=([^\s]+)", re.IGNORECASE)


def _parse_duration_s(raw: str) -> float | None:
    s = raw.strip()
    total = 0.0
    matched = False
    for unit, mult in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        m = re.search(rf"(\d+(?:\.\d+)?)\s*{unit}\b", s)
        if m:
            total += float(m.group(1)) * mult
            matched = True
    return total if matched else None


def _read_gcode_text(path: Path) -> str:
    if path.name.lower().endswith(".gcode.3mf"):
        try:
            with zipfile.ZipFile(path, "r") as zf:
                gcode_members = sorted(n for n in zf.namelist() if n.lower().endswith(".gcode"))
                if not gcode_members:
                    raise ValueError(f"{path.name}: no .gcode entry inside .gcode.3mf archive")
                return zf.read(gcode_members[0]).decode("utf-8", errors="replace")
        except zipfile.BadZipFile as e:
            raise ValueError(f"{path.name}: invalid .gcode.3mf archive: {e}") from e
    return path.read_text(encoding="utf-8", errors="replace")


def _classify_feature(type_label: str) -> str:
    low = type_label.lower()
    if "support" in low:
        return "support"
    if "skirt" in low or "brim" in low or "prime" in low or "purge" in low:
        return "brim"
    return "model"


def _classify_role(type_label: str) -> str:
    low = type_label.lower().strip()
    if "support" in low:
        return "support"
    if "skirt" in low or "brim" in low or "prime" in low or "purge" in low:
        return "brim"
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


def parse_gcode(path: str | Path, *, max_segments: int = 250_000) -> GcodeAnalysis:
    """Parse .gcode or .gcode.3mf with full G0/G1/G2/G3 arc support and header metadata extraction."""
    p = Path(path)
    text = _read_gcode_text(p)

    filament_g: float | None = None
    print_time_s: float | None = None
    nozzle_temp: float | None = None
    bed_temp: float | None = None
    tool_changes = 0
    has_start = False
    has_end = False
    spiral_vase = False
    in_start_block = False
    saw_model_marker = False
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
    support_interface_zs: set[float] = set()
    segments: list[ToolpathSegment] = []
    seg_stride = 1
    seg_seen = 0

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(";"):
            m_g = _FILAMENT_G_RE.search(line)
            if m_g and filament_g is None:
                filament_g = float(m_g.group(1))
            m_t = _TIME_RE.search(line)
            if m_t and print_time_s is None:
                parsed_t = _parse_duration_s(m_t.group(1))
                if parsed_t is not None:
                    print_time_s = parsed_t
            if _SPIRAL_VASE_RE.match(line):
                spiral_vase = True
            m_obj = _PRINTING_OBJ_RE.match(line)
            if m_obj:
                obj_label = m_obj.group(1).strip()
                if obj_label and obj_label not in named_objects_seen:
                    named_objects_seen.add(obj_label)
                    named_objects.append(obj_label)
                in_start_block = False
                saw_model_marker = True
                continue
            up = line.upper()
            if up.startswith(";TYPE:") or up.startswith("; FEATURE:") or up.startswith(";FEATURE:"):
                label = line.split(":", 1)[1].strip()
                feature = _classify_feature(label)
                role = _classify_role(label)
                low_lbl = label.lower()
                if "custom" not in low_lbl and "prime" not in low_lbl and "purge" not in low_lbl:
                    in_start_block = False
                    saw_model_marker = True
                if "support interface" in low_lbl and z > 0:
                    support_interface_zs.add(round(z, 2))
            elif up.startswith(";Z:") or up.startswith("; LAYER_CHANGE") or up.startswith(";LAYER_CHANGE") or up.startswith("; CHANGE_LAYER") or up.startswith(";CHANGE_LAYER"):
                in_start_block = False
                saw_model_marker = True
            elif "EXECUTABLE_BLOCK_START" in up:
                has_start = True
                in_start_block = False
                saw_model_marker = True
            elif "START_GCODE" in up or "MACHINE_START" in up:
                has_start = True
                in_start_block = True
            elif "END_GCODE" in up or "MACHINE_END" in up or "EXECUTABLE_BLOCK_END" in up:
                has_end = True
                in_start_block = True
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
        if cmd == "G92":
            params = {k.upper(): float(v) for k, v in _NUM_RE.findall(code_part[3:])}
            if "X" in params:
                x = params["X"]
            if "Y" in params:
                y = params["Y"]
            if "Z" in params:
                z = params["Z"]
            if "E" in params:
                e = params["E"]
            continue
        if cmd in ("EXCLUDE_OBJECT_DEFINE", "EXCLUDE_OBJECT_START", "EXCLUDE_OBJECT_END"):
            m_name = _EXCLUDE_OBJ_NAME_RE.search(code_part)
            if m_name:
                obj_name = m_name.group(1).strip()
                if obj_name and obj_name not in named_objects_seen:
                    named_objects_seen.add(obj_name)
                    named_objects.append(obj_name)
            if cmd == "EXCLUDE_OBJECT_START":
                in_start_block = False
                saw_model_marker = True
            continue
        if cmd == "M624":
            payload = code_part[4:].strip()
            if payload and payload not in m624_objects_seen:
                m624_objects_seen.add(payload)
                m624_objects.append(payload)
            in_start_block = False
            saw_model_marker = True
            continue
        if cmd == "M625":
            continue
        if cmd == "G28":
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
        if cmd in ("M104", "M109"):
            params = {k.upper(): float(v) for k, v in _NUM_RE.findall(code_part[4:])}
            s_val = params.get("S")
            if s_val is not None and s_val >= 150.0 and nozzle_temp is None:
                nozzle_temp = s_val
            if s_val is not None and s_val == 0.0:
                has_end = True
            continue
        if cmd in ("M140", "M190"):
            params = {k.upper(): float(v) for k, v in _NUM_RE.findall(code_part[4:])}
            s_val = params.get("S")
            if s_val is not None and s_val >= 30.0 and bed_temp is None:
                bed_temp = s_val
            if s_val is not None and s_val == 0.0:
                has_end = True
            continue
        if cmd == "M84":
            has_end = True
            continue
        if cmd.startswith("T") and len(cmd) >= 2 and cmd[1:].isdigit():
            tool_changes += 1
            continue

        if cmd not in ("G0", "G1", "G2", "G3"):
            continue

        params = {k.upper(): float(v) for k, v in _NUM_RE.findall(code_part[len(cmd) :])}
        if "F" in params and params["F"] > 0:
            feed_mm_min = params["F"]

        nx = (params["X"] if abs_xyz else x + params["X"]) if "X" in params else x
        ny = (params["Y"] if abs_xyz else y + params["Y"]) if "Y" in params else y
        nz = (params["Z"] if abs_xyz else z + params["Z"]) if "Z" in params else z

        extruding = False
        de = 0.0
        if "E" in params:
            de = (params["E"] - e) if abs_e else params["E"]
            if abs_e:
                e = params["E"]
            else:
                e += params["E"]
            if de > 1e-6:
                extruding = True
                total_e += de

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

            if abs(dz) > 1e-4 and xy_dist > 1e-3 and (nz > 0.0 or z > 0.0):
                non_planar_moves += 1
                abs_dz = abs(dz)
                if abs_dz > max_non_planar_dz:
                    max_non_planar_dz = abs_dz
                ang_deg = math.degrees(math.atan2(abs_dz, xy_dist))
                if ang_deg > max_non_planar_angle:
                    max_non_planar_angle = ang_deg
                if first_non_planar_loc is None:
                    first_non_planar_loc = (round(nx, 1), round(ny, 1), round(nz, 2))

            if nz > 0.0 or nz < -0.5:
                if cmd in ("G2", "G3"):
                    arc_moves += 1
                else:
                    linear_moves += 1

                rz = round(nz, 2)
                if not layer_zs or abs(layer_zs[-1] - rz) > 0.02:
                    layer_zs.append(rz)

                seg_in_model = (not in_start_block) and saw_model_marker
                for sx0, sy0, sx1, sy1 in segs:
                    seg_len = math.hypot(sx1 - sx0, sy1 - sy0)
                    if seg_len < 1e-5:
                        continue
                    if feature != "brim":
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
                    seg_seen += 1
                    if seg_seen % seg_stride == 0:
                        segments.append(
                            ToolpathSegment(rz, sx0, sy0, sx1, sy1, feature, in_model_block=seg_in_model, role=role)
                        )
                        if len(segments) >= max_segments:
                            # Thin uniformly across all layers so upper layers are never dropped
                            segments = segments[::2]
                            seg_stride *= 2

        x, y, z = nx, ny, nz

    uniq_layers = sorted(set(layer_zs))
    layer_h: float | None = None
    if len(uniq_layers) >= 3:
        diffs = [round(b - a, 3) for a, b in zip(uniq_layers[1:], uniq_layers[2:]) if 0.03 <= b - a <= 1.0]
        if diffs:
            layer_h = float(np.median(diffs))

    # Estimate filament mass from accumulated positive extrusion if header omitted it (~2.4053 mm^3/mm for 1.75 mm filament)
    if filament_g is None and total_e > 0:
        filament_g = round((total_e * 2.4053 / 1000.0) * 1.24, 2)

    # Minimum layer time across upper layers (skip very top cap and first 2 layers)
    min_lt: float | None = None
    if len(uniq_layers) >= 6:
        mid_times = [layer_times[lz] for lz in uniq_layers[2:-1] if lz in layer_times]
        if mid_times:
            min_lt = min(mid_times)

    if not math.isfinite(min_x):
        min_x = min_y = min_z = max_x = max_y = max_z = 0.0

    # First tool select (T0) is normal initialization; count only changes > 1
    actual_changes = max(0, tool_changes - 1) if tool_changes > 0 else 0
    object_names = tuple(named_objects if named_objects else m624_objects)

    return GcodeAnalysis(
        source=p.name,
        filament_g=filament_g,
        print_time_s=print_time_s,
        layer_count=len(uniq_layers),
        layer_height_mm=layer_h,
        nozzle_temp_c=nozzle_temp,
        bed_temp_c=bed_temp,
        tool_changes=actual_changes,
        has_start_gcode=has_start,
        has_end_gcode=has_end,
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
        has_model_markers=saw_model_marker,
        spiral_vase=spiral_vase,
        non_planar_moves=non_planar_moves,
        max_non_planar_dz_mm=round(max_non_planar_dz, 3),
        max_non_planar_angle_deg=round(max_non_planar_angle, 1),
        first_non_planar_loc=first_non_planar_loc,
    )


def _sample_seg_points(seg: ToolpathSegment, step_mm: float = 1.2) -> list[tuple[float, float]]:
    """Sample points along a toolpath segment so long infill/perimeter lines match crossings accurately."""
    length = math.hypot(seg.x1 - seg.x0, seg.y1 - seg.y0)
    if length <= step_mm:
        return [(0.5 * (seg.x0 + seg.x1), 0.5 * (seg.y0 + seg.y1))]
    n = max(2, min(512, int(math.ceil(length / step_mm)) + 1))
    return [
        (seg.x0 + (seg.x1 - seg.x0) * (k / (n - 1)), seg.y0 + (seg.y1 - seg.y0) * (k / (n - 1)))
        for k in range(n)
    ]


def _extract_closed_polys(segs: list[ToolpathSegment], gap_tol_mm: float = 1.2) -> list[Polygon]:
    """Chain perimeter segments on a single layer into closed Shapely polygons."""
    if not segs:
        return []
    chains: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    for s in segs:
        if cur and math.hypot(s.x0 - cur[-1][0], s.y0 - cur[-1][1]) <= gap_tol_mm:
            cur.append((s.x1, s.y1))
        else:
            if cur:
                chains.append(cur)
            cur = [(s.x0, s.y0), (s.x1, s.y1)]
    if cur:
        chains.append(cur)

    closed: list[list[tuple[float, float]]] = []
    open_chains: list[list[tuple[float, float]]] = []
    for ch in chains:
        if len(ch) >= 3 and math.hypot(ch[0][0] - ch[-1][0], ch[0][1] - ch[-1][1]) <= gap_tol_mm:
            closed.append(ch)
        else:
            open_chains.append(ch)

    # Greedily stitch any split open chains whose endpoints meet within gap_tol_mm
    if 1 < len(open_chains) <= 256:
        while len(open_chains) > 1:
            a = open_chains[0]
            best_idx = -1
            best_dist = gap_tol_mm
            best_mode = 0  # 0: a+b, 1: a+rev(b), 2: b+a, 3: rev(b)+a
            for idx in range(1, len(open_chains)):
                b = open_chains[idx]
                cands = (
                    (math.hypot(a[-1][0] - b[0][0], a[-1][1] - b[0][1]), 0),
                    (math.hypot(a[-1][0] - b[-1][0], a[-1][1] - b[-1][1]), 1),
                    (math.hypot(a[0][0] - b[-1][0], a[0][1] - b[-1][1]), 2),
                    (math.hypot(a[0][0] - b[0][0], a[0][1] - b[0][1]), 3),
                )
                for d, mode in cands:
                    if d <= best_dist:
                        best_dist = d
                        best_idx = idx
                        best_mode = mode
            if best_idx != -1:
                b = open_chains.pop(best_idx)
                if best_mode == 0:
                    merged = a + b[1:]
                elif best_mode == 1:
                    merged = a + list(reversed(b))[1:]
                elif best_mode == 2:
                    merged = b + a[1:]
                else:
                    merged = list(reversed(b)) + a[1:]
                if len(merged) >= 3 and math.hypot(merged[0][0] - merged[-1][0], merged[0][1] - merged[-1][1]) <= gap_tol_mm:
                    closed.append(merged)
                    open_chains.pop(0)
                else:
                    open_chains[0] = merged
            else:
                # No match for open_chains[0]; drop it so remaining open chains can still stitch
                open_chains.pop(0)

    polys: list[Polygon] = []
    for ch in closed:
        try:
            poly = Polygon(ch)
            if not poly.is_valid:
                poly = poly.buffer(0)
        except Exception:
            continue
        if poly.is_empty:
            continue
        geoms = [poly] if isinstance(poly, Polygon) else list(getattr(poly, "geoms", ()))
        for g in geoms:
            if isinstance(g, Polygon) and g.area > 0.5:
                polys.append(g)
    return polys


def _layer_footprint(segs: list[ToolpathSegment], gap_tol_mm: float = 1.2) -> shapely.Geometry | None:
    """Reconstruct the enclosed XY solid footprint (with holes) from one layer's perimeter loops."""
    outer_segs = [s for s in segs if s.role == "outer_wall"]
    using_outer = bool(outer_segs)
    wall_segs = outer_segs if using_outer else [s for s in segs if s.role == "perimeter"]
    polys = _extract_closed_polys(wall_segs, gap_tol_mm=gap_tol_mm)
    if not polys:
        return None

    polys.sort(key=lambda p: p.area, reverse=True)
    footprint: shapely.Geometry | None = None
    seen_walls: list[Polygon] = []
    for p in polys:
        # Skip duplicate loops so symmetric_difference cannot self-cancel
        if any(
            abs(p.area - w.area) <= 0.05 * max(p.area, w.area)
            and p.symmetric_difference(w).area <= 0.05 * p.area
            for w in seen_walls
        ):
            continue
        if not using_outer:
            # When only generic perimeter labels exist, skip concentric inner walls (~0.4-0.8 mm inset)
            rep_pt = p.representative_point()
            if any(w.contains(rep_pt) and w.exterior.buffer(0.9).covers(p.exterior) for w in seen_walls):
                seen_walls.append(p)
                continue
        seen_walls.append(p)
        try:
            footprint = p if footprint is None else footprint.symmetric_difference(p)
        except Exception:
            continue
    return footprint if footprint is not None and not footprint.is_empty else None


def _check_layer_connectivity(
    analysis: GcodeAnalysis,
    *,
    z_window_mm: float = 0.45,
    xy_tol_mm: float = 1.6,
) -> list[tuple[float, float, float]]:
    """Verify every support/model extrusion layer sits on the previous layer within `z_window_mm`.

    Internal infill and bridge infill segments spanning sparse infill cells are considered
    supported when both endpoints anchor on the previous layer OR their points lie strictly
    inside the enclosed perimeter footprint of the previous layer. Exterior walls, perimeters,
    supports, and unanchored segments outside the previous footprint are never exempted.
    """
    step_mm = min(1.2, xy_tol_mm * 0.75)
    by_z_segs: dict[float, list[ToolpathSegment]] = {}
    by_z_pts: dict[float, list[tuple[float, float]]] = {}
    by_z_seg_idx: dict[float, list[int]] = {}
    for seg in analysis.segments:
        if seg.feature == "brim" or seg.z <= 0.0:
            continue
        segs_list = by_z_segs.setdefault(seg.z, [])
        s_idx = len(segs_list)
        segs_list.append(seg)
        pts = _sample_seg_points(seg, step_mm=step_mm)
        by_z_pts.setdefault(seg.z, []).extend(pts)
        by_z_seg_idx.setdefault(seg.z, []).extend([s_idx] * len(pts))

    zs = sorted(by_z_pts)
    if len(zs) < 2:
        return []

    footprint_cache: dict[float, shapely.Geometry | None] = {}

    def _get_footprint(layer_z: float) -> shapely.Geometry | None:
        if layer_z not in footprint_cache:
            footprint_cache[layer_z] = _layer_footprint(by_z_segs[layer_z])
        return footprint_cache[layer_z]

    first_z = zs[0]
    floating: list[tuple[float, float, float]] = []
    for i in range(1, len(zs)):
        z = zs[i]
        if z <= first_z + 0.45:
            continue
        prev_zs: list[float] = []
        prev_pts: list[tuple[float, float]] = []
        for j in range(i - 1, -1, -1):
            if z - zs[j] > z_window_mm:
                break
            prev_zs.append(zs[j])
            prev_pts.extend(by_z_pts[zs[j]])
        if not prev_pts:
            c = np.mean(by_z_pts[z], axis=0)
            floating.append((round(float(c[0]), 1), round(float(c[1]), 1), round(z, 2)))
            continue
        tree = cKDTree(np.asarray(prev_pts, dtype=np.float64))
        curr = np.asarray(by_z_pts[z], dtype=np.float64)
        dists, _ = tree.query(curr, k=1)
        far = np.where(dists > xy_tol_mm)[0]
        if not (len(far) >= 5 and (len(far) / len(curr) >= 0.20 or len(far) >= 20)):
            continue

        segs_z = by_z_segs[z]
        seg_idx_z = by_z_seg_idx[z]

        # Separate non-infill far points (always unsupported) from infill/bridge far points
        infill_seg_ids: set[int] = set()
        non_infill_far: list[int] = []
        infill_far: list[int] = []
        for pt_idx in far:
            s_idx = seg_idx_z[int(pt_idx)]
            if segs_z[s_idx].role == "infill":
                infill_seg_ids.add(s_idx)
                infill_far.append(int(pt_idx))
            else:
                non_infill_far.append(int(pt_idx))

        # 1. Endpoint-anchored infill/bridge segments (both endpoints sit on prev_pts) are supported
        anchored_infill_segs: set[int] = set()
        if infill_seg_ids:
            infill_list = sorted(infill_seg_ids)
            end_pts = np.empty((len(infill_list) * 2, 2), dtype=np.float64)
            for k, s_idx in enumerate(infill_list):
                seg = segs_z[s_idx]
                end_pts[2 * k] = (seg.x0, seg.y0)
                end_pts[2 * k + 1] = (seg.x1, seg.y1)
            end_dists, _ = tree.query(end_pts, k=1)
            for k, s_idx in enumerate(infill_list):
                if end_dists[2 * k] <= xy_tol_mm and end_dists[2 * k + 1] <= xy_tol_mm:
                    anchored_infill_segs.add(s_idx)

        unanchored_infill_far = [
            pt_idx for pt_idx in infill_far if seg_idx_z[pt_idx] not in anchored_infill_segs
        ]

        # 2. Unanchored infill points strictly inside the previous layer's enclosed perimeter footprint are supported
        unsupported_infill: list[int] = []
        if unanchored_infill_far:
            fps = [fp for pz in prev_zs if (fp := _get_footprint(pz)) is not None]
            if fps:
                prev_fp = fps[0] if len(fps) == 1 else unary_union(fps)
                cand_pts = curr[unanchored_infill_far]
                inside = shapely.intersects_xy(prev_fp, cand_pts[:, 0], cand_pts[:, 1])
                unsupported_infill = [
                    pt_idx for pt_idx, ok in zip(unanchored_infill_far, inside) if not ok
                ]
            else:
                unsupported_infill = unanchored_infill_far

        unsupported = sorted(non_infill_far + unsupported_infill)
        if len(unsupported) >= 5 and (len(unsupported) / len(curr) >= 0.20 or len(unsupported) >= 20):
            pt = curr[unsupported[0]]
            floating.append((round(float(pt[0]), 1), round(float(pt[1]), 1), round(z, 2)))
            if len(floating) >= 5:
                break
    return floating


def check_gcode(path: str | Path, profile: PrintProfile, *, max_mass_g: float | None = None) -> tuple[list[Finding], GcodeAnalysis]:
    """Run G001-G007 readback checks on a sliced .gcode or .gcode.3mf file."""
    analysis = parse_gcode(path)
    src = analysis.source
    findings: list[Finding] = []

    # G001: Valid non-empty toolpath within printer build volume (including Z >= -0.5 mm and bed exclusion zones)
    ex = analysis.extents_mm
    bx, by, bz = profile.bed_mm
    has_ext = analysis.layer_count > 0 and (analysis.model_length_mm + analysis.support_length_mm) > 0
    in_bounds = (
        has_ext
        and analysis.bbox_min[0] >= -1.0
        and analysis.bbox_min[1] >= -1.0
        and analysis.bbox_min[2] >= -0.5
        and analysis.bbox_max[0] <= bx + 1.0
        and analysis.bbox_max[1] <= by + 1.0
        and analysis.bbox_max[2] <= bz + 1.0
    )
    excl_count = 0
    excl_zone_hit: tuple[float, float, float, float] | None = None
    excl_loc: tuple[float, float, float] | None = None
    if profile.exclusion_zones_mm:
        for seg in analysis.segments:
            if seg.feature == "brim" or seg.z <= 0.05:
                continue
            if analysis.has_model_markers and not seg.in_model_block:
                continue
            for zone in profile.exclusion_zones_mm:
                if _segment_intersects_box(seg.x0, seg.y0, seg.x1, seg.y1, *zone):
                    excl_count += 1
                    if excl_zone_hit is None:
                        excl_zone_hit = zone
                        excl_loc = (
                            round(0.5 * (seg.x0 + seg.x1), 1),
                            round(0.5 * (seg.y0 + seg.y1), 1),
                            round(seg.z, 2),
                        )
                    break
    if excl_count > 0:
        in_bounds = False
    z_crash = " [negative-Z bed crash]" if analysis.bbox_min[2] < -0.5 else ""
    excl_note = (
        f" [exclusion zone {[round(v, 1) for v in excl_zone_hit]} violated by {excl_count} segment(s)]"
        if excl_zone_hit is not None
        else ""
    )
    findings.append(
        Finding(
            "G001",
            in_bounds,
            f"{analysis.layer_count} layers, extents {list(ex)} vs bed {[bx, by, bz]}{z_crash}{excl_note} "
            f"({analysis.arc_moves} arcs, {analysis.linear_moves} linear moves)",
            src,
            tier=1,
            location=excl_loc,
        )
    )

    # G002: Real printer start and end sequences present
    seq_ok = analysis.has_start_gcode and analysis.has_end_gcode
    findings.append(
        Finding(
            "G002",
            seq_ok,
            f"start_gcode={'ok' if analysis.has_start_gcode else 'missing'}, "
            f"end_gcode={'ok' if analysis.has_end_gcode else 'missing'}",
            src,
            tier=2,
        )
    )

    # G003: Layer-by-layer support & extrusion connectivity (immediate prior Z window)
    z_win = max(0.45, (analysis.layer_height_mm or profile.layer_height_mm) * 2.5)
    floats = _check_layer_connectivity(analysis, z_window_mm=z_win)
    if floats:
        findings.append(
            Finding(
                "G003",
                False,
                f"{len(floats)} unsupported floating toolpath island(s), first at {list(floats[0])}",
                src,
                float(len(floats)),
                0.0,
                tier=2,
                location=floats[0],
            )
        )
    else:
        findings.append(Finding("G003", True, "0 floating toolpath islands", src, 0.0, 0.0, tier=2))

    # G004: Enclosed-chamber heat-creep advisory (e.g. PLA/Silk+ with bed >= softening_c on enclosed P1S/X1C)
    if profile.printer.enclosed and analysis.bed_temp_c is not None:
        heat_creep = analysis.bed_temp_c >= profile.material.softening_c
        findings.append(
            Finding(
                "G004",
                not heat_creep,
                f"bed {analysis.bed_temp_c:.0f} C >= {profile.material.name} softening {profile.material.softening_c:.0f} C "
                f"in enclosed {profile.printer.name} — print with door open or top glass off"
                if heat_creep
                else f"bed {analysis.bed_temp_c:.0f} C safe for {profile.material.name}",
                src,
                analysis.bed_temp_c,
                profile.material.softening_c,
                severity="warning",
                tier=3,
            )
        )

    # G005: Minimum layer time cooling advisory
    if analysis.min_layer_time_s is not None:
        min_ok = analysis.min_layer_time_s >= 6.0
        findings.append(
            Finding(
                "G005",
                min_ok,
                f"min layer time {analysis.min_layer_time_s:.1f} s"
                + ("" if min_ok else " (< 6 s risks tip curling/blobs; raise min layer time)"),
                src,
                round(analysis.min_layer_time_s, 1),
                6.0,
                severity="warning",
                tier=3,
            )
        )

    # G006: Unexpected tool changes (single-filament print check)
    if analysis.tool_changes > 0:
        findings.append(
            Finding(
                "G006",
                False,
                f"{analysis.tool_changes} filament/tool change(s) detected in G-code",
                src,
                float(analysis.tool_changes),
                0.0,
                severity="warning",
                tier=2,
            )
        )

    # G007: Non-planar simultaneous XYZ extrusion warning (exempts spiral vase mode)
    if analysis.non_planar_moves > 0 and not analysis.spiral_vase:
        findings.append(
            Finding(
                "G007",
                False,
                f"{analysis.non_planar_moves} non-planar simultaneous XYZ extrusion move(s) "
                f"(max |dZ|={analysis.max_non_planar_dz_mm:.2f} mm, max climb {analysis.max_non_planar_angle_deg:.1f} deg) "
                f"— explicitly verify nozzle/fan-shroud clearance",
                src,
                float(analysis.non_planar_moves),
                0.0,
                severity="warning",
                tier=2,
                location=analysis.first_non_planar_loc,
            )
        )

    # Optional mass budget against real sliced filament weight
    if max_mass_g is not None and analysis.filament_g is not None:
        findings.append(
            Finding(
                "S002",
                analysis.filament_g <= max_mass_g,
                f"{analysis.filament_g:.1f} g sliced filament",
                src,
                round(analysis.filament_g, 1),
                max_mass_g,
                tier=2,
            )
        )

    return findings, analysis
