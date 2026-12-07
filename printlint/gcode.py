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

import json
import math
import re
import xml.etree.ElementTree as ET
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
            "filaments": [dict(f) for f in self.filaments],
            "plate_count": len(plate_objs),
            "plates": [pl._plate_metrics() for pl in plate_objs],
        }


_NUM_RE = re.compile(r"([XYZEIJRFSP])([+-]?(?:\d+(?:\.\d*)?|\.\d+))", re.IGNORECASE)
_TOTAL_FILAMENT_G_RE = re.compile(r"total filament weight \[g\]\s*[:=]\s*([\d.,;\s]+)", re.IGNORECASE)
_FILAMENT_USED_G_RE = re.compile(r"(?:filament used \[g\]|filament weight \[g\])\s*[:=]\s*([\d.,;\s]+)", re.IGNORECASE)
_TIME_RE = re.compile(
    r"(?:estimated printing time[^:=]*|model printing time|total estimated time)\s*[:=]\s*(.+)", re.IGNORECASE
)
_SPIRAL_VASE_RE = re.compile(r"^;\s*spiral_vase\s*[:=]\s*(1|true)\b", re.IGNORECASE)
_PRINTING_OBJ_RE = re.compile(r"^;\s*printing\s+object\s+(.+)$", re.IGNORECASE)
_EXCLUDE_OBJ_NAME_RE = re.compile(r"\bNAME=([^\s]+)", re.IGNORECASE)
_PRINTER_MODEL_RE = re.compile(r"^;\s*printer_model\s*[:=]\s*(.+)$", re.IGNORECASE)
_PRINTER_MODEL_ID_RE = re.compile(r"^;\s*printer_model_id\s*[:=]\s*(.+)$", re.IGNORECASE)
_PRINTER_SETTINGS_ID_RE = re.compile(r"^;\s*printer_settings_id\s*[:=]\s*(.+)$", re.IGNORECASE)
_NOZZLE_DIAM_RE = re.compile(r"^;\s*nozzle_diameter\s*[:=]\s*(.+)$", re.IGNORECASE)
_FILAMENT_TYPE_RE = re.compile(r"^;\s*filament_type\s*[:=]\s*(.+)$", re.IGNORECASE)
_PLATE_NUM_RE = re.compile(r"plate[_\-]?(\d+)", re.IGNORECASE)

_PRINTER_MODEL_ID_MAP: dict[str, str] = {
    "n7": "p2s",
    "c12": "p1s",
    "c11": "p1p",
    "bl-p001": "x1c",
    "bl-p002": "x1",
    "c13": "x1e",
    "n1": "a1mini",
    "n2s": "a1",
}


@dataclass
class _SlicePlateMeta:
    index: int | None = None
    printer_model_id: str | None = None
    printer_model: str | None = None
    nozzle_diameter_mm: float | None = None
    prediction_s: float | None = None
    weight_g: float | None = None
    filaments: tuple[dict[str, Any], ...] = ()
    dropped_printer_model_id: bool = False


@dataclass
class _ProjectMeta:
    printer_model: str | None = None
    printer_settings_id: str | None = None
    nozzle_diameter_mm: float | None = None
    filament_types: tuple[str, ...] = ()
    curr_bed_type: str | None = None


def _clean_meta_str(raw: str | None) -> str | None:
    if raw is None:
        return None
    val = raw.strip().strip('"').strip("'").strip()
    return val if val else None


def _try_float(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    s = str(raw).strip().strip('"').strip("'")
    if not s:
        return None
    try:
        val = float(s)
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def _parse_first_float(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        for item in raw:
            val = _parse_first_float(item)
            if val is not None:
                return val
        return None
    s = str(raw).strip()
    for part in re.split(r"[,;\s]+", s):
        val = _try_float(part)
        if val is not None and val > 0:
            return val
    return None


def _parse_str_list(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (list, tuple)):
        out = [c for item in raw if (c := _clean_meta_str(str(item))) is not None]
        return tuple(out)
    s = str(raw).strip()
    if not s:
        return ()
    parts = re.split(r"[;,]+", s)
    return tuple(c for p in parts if (c := _clean_meta_str(p)) is not None)


def _plate_sort_key(member_name: str) -> tuple[int, int, str]:
    m = _PLATE_NUM_RE.search(member_name)
    if m:
        return (0, int(m.group(1)), member_name.lower())
    return (1, 0, member_name.lower())


def _plate_index_from_name(member_name: str) -> int | None:
    m = _PLATE_NUM_RE.search(member_name)
    return int(m.group(1)) if m else None


def _normalize_printer_model(
    model_id: str | None,
    model_name: str | None,
    settings_id: str | None = None,
) -> str | None:
    """Normalize Bambu/Prusa/Creality/Voron printer model codes & names to printlint profile keys."""
    if model_id:
        low_id = model_id.strip().lower()
        if low_id in _PRINTER_MODEL_ID_MAP:
            return _PRINTER_MODEL_ID_MAP[low_id]
    for raw in (model_name, settings_id, model_id):
        if not raw:
            continue
        low = raw.strip().lower()
        if low in _PRINTER_MODEL_ID_MAP:
            return _PRINTER_MODEL_ID_MAP[low]
        if re.search(r"\ba1[\s_-]*mini\b", low):
            return "a1mini"
        if re.search(r"\bp2s\b", low):
            return "p2s"
        if re.search(r"\bp1s\b", low):
            return "p1s"
        if re.search(r"\bp1p\b", low):
            return "p1p"
        if re.search(r"\bx1[\s_-]*carbon\b|\bx1c\b", low):
            return "x1c"
        if re.search(r"\bx1e\b", low):
            return "x1e"
        if re.search(r"\bbambu\s+lab\s+a1\b|\ba1\b", low):
            return "a1"
        if re.search(r"\bmk4s?\b", low):
            return "mk4"
        if re.search(r"\bender[\s_-]*3\b", low):
            return "ender3"
        if re.search(r"\bvoron[\s_-]*2\.?4\b", low):
            return "voron24_350"
    return None


def _material_family(raw: str) -> str | None:
    """Map slicer filament type or printlint material name into a coarse thermal material family."""
    s = raw.strip().lower()
    if not s:
        return None
    if any(tok in s for tok in ("support", "pva", "bvoh", "hips")):
        return None
    if "petg" in s or "pctg" in s:
        return "petg"
    if "pla" in s:
        return "pla"
    if "asa" in s or "abs" in s:
        return "abs_asa"
    if "tpu" in s or "tpe" in s or "flex" in s:
        return "tpu"
    if re.search(r"\bpa\d*\b|\bpa-|\bnylon\b|\bpaht\b", s):
        return "pa"
    if re.search(r"\bpc\b|\bpc-|\bpolycarbonate\b", s):
        return "pc"
    return None


def _is_filament_used(fil: dict[str, Any]) -> bool:
    ug = fil.get("used_g")
    um = fil.get("used_m")
    if ug is None and um is None:
        return True
    return (ug is not None and ug > 0.0) or (um is not None and um > 0.0)


def _parse_slice_info_xml(raw_bytes: bytes) -> tuple[dict[int, _SlicePlateMeta], list[_SlicePlateMeta]]:
    by_index: dict[int, _SlicePlateMeta] = {}
    ordered: list[_SlicePlateMeta] = []
    try:
        root = ET.fromstring(raw_bytes.decode("utf-8", errors="replace"))
    except ET.ParseError:
        return by_index, ordered

    for plate_el in root.findall(".//plate"):
        meta_map: dict[str, str] = {}
        for m_el in plate_el.findall("metadata"):
            k = m_el.attrib.get("key")
            if k is not None:
                meta_map[k] = m_el.attrib.get("value", "")

        idx_raw = meta_map.get("index")
        plate_idx: int | None = None
        if idx_raw is not None:
            try:
                plate_idx = int(idx_raw.strip())
            except ValueError:
                plate_idx = None

        has_model_id_key = "printer_model_id" in meta_map
        model_id = _clean_meta_str(meta_map.get("printer_model_id"))
        model_name = _clean_meta_str(meta_map.get("printer_model"))
        dropped_id = (has_model_id_key and model_id is None) or (not has_model_id_key and model_name is None)

        nozzle = _parse_first_float(meta_map.get("nozzle_diameters") or meta_map.get("nozzle_diameter"))
        pred_s = _try_float(meta_map.get("prediction"))
        weight_g = _try_float(meta_map.get("weight"))

        fils: list[dict[str, Any]] = []
        for f_el in plate_el.findall("filament"):
            fils.append(
                {
                    "id": _clean_meta_str(f_el.attrib.get("id")),
                    "type": _clean_meta_str(f_el.attrib.get("type")),
                    "color": _clean_meta_str(f_el.attrib.get("color")),
                    "used_g": _try_float(f_el.attrib.get("used_g")),
                    "used_m": _try_float(f_el.attrib.get("used_m")),
                    "tray_info_idx": _clean_meta_str(f_el.attrib.get("tray_info_idx")),
                }
            )

        pm = _SlicePlateMeta(
            index=plate_idx,
            printer_model_id=model_id,
            printer_model=model_name,
            nozzle_diameter_mm=nozzle,
            prediction_s=pred_s if (pred_s is not None and pred_s > 0) else None,
            weight_g=weight_g if (weight_g is not None and weight_g >= 0) else None,
            filaments=tuple(fils),
            dropped_printer_model_id=dropped_id,
        )
        ordered.append(pm)
        if plate_idx is not None:
            by_index[plate_idx] = pm

    return by_index, ordered


def _parse_project_settings_json(raw_bytes: bytes) -> _ProjectMeta | None:
    try:
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    return _ProjectMeta(
        printer_model=_clean_meta_str(data.get("printer_model") if isinstance(data.get("printer_model"), str) else None),
        printer_settings_id=_clean_meta_str(
            data.get("printer_settings_id") if isinstance(data.get("printer_settings_id"), str) else None
        ),
        nozzle_diameter_mm=_parse_first_float(data.get("nozzle_diameter")),
        filament_types=_parse_str_list(data.get("filament_type")),
        curr_bed_type=_clean_meta_str(
            data.get("curr_bed_type") if isinstance(data.get("curr_bed_type"), str) else None
        ),
    )


def _aggregate_filaments(plates: list[GcodeAnalysis]) -> tuple[dict[str, Any], ...]:
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    order: list[tuple[Any, ...]] = []
    for pl in plates:
        for f in pl.filaments:
            key = (f.get("id"), f.get("type"), f.get("color"), f.get("tray_info_idx"))
            if key not in merged:
                merged[key] = dict(f)
                order.append(key)
            else:
                cur = merged[key]
                for field_name in ("used_g", "used_m"):
                    v_add = f.get(field_name)
                    if v_add is not None:
                        cur[field_name] = round((cur.get(field_name) or 0.0) + v_add, 3)
    return tuple(merged[k] for k in order)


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


MAX_GCODE_META_BYTES = 16 * 1024 * 1024  # 16 MiB cap for XML/JSON metadata inside .gcode.3mf
MAX_GCODE_TOTAL_BYTES = 128 * 1024 * 1024  # 128 MiB total decompressed G-code cap
MAX_GCODE_LINES = 10_000_000  # 10M line cap to bound pathological comment-only archives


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
    if "support" in low:
        return "support"
    if "skirt" in low or "brim" in low or "prime" in low or "purge" in low or "custom" in low:
        return "brim"
    return "model"


def _classify_role(type_label: str) -> str:
    low = type_label.lower().strip()
    if "support" in low:
        return "support"
    if "skirt" in low or "brim" in low or "prime" in low or "purge" in low or "custom" in low:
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


def _iter_lines(text: str):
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
    total_filament_g: float | None = None
    header_filament_weights: list[float] = []
    header_filament_types: list[str] = []
    header_printer_model: str | None = None
    header_printer_model_id: str | None = None
    header_printer_settings_id: str | None = None
    header_nozzle_mm: float | None = None

    print_time_s: float | None = None
    nozzle_temp: float | None = None
    bed_temp: float | None = None
    tool_changes = 0
    current_tool: int | None = None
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

    line_count = 0
    for raw_line in _iter_lines(text):
        line_count += 1
        if line_count > MAX_GCODE_LINES:
            raise ValueError(f"{source}: G-code exceeds {MAX_GCODE_LINES} line cap")
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(";"):
            # Fast-skip short or plain comments that carry no metadata/markers
            if len(line) < 4:
                continue
            has_kv = (":" in line) or ("=" in line)
            if has_kv:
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
                if print_time_s is None:
                    m_t = _TIME_RE.search(line)
                    if m_t:
                        parsed_t = _parse_duration_s(m_t.group(1))
                        if parsed_t is not None:
                            print_time_s = parsed_t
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
            if "printing" in line.lower():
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
            t_idx = int(cmd[1:])
            # Bambu Studio emits T255 (end filament unload) and T1000 (AMS ready / nozzle load sync)
            # on single-filament prints; count only transitions between real filament tools (T0..T254).
            if t_idx < 255:
                if current_tool is not None and t_idx != current_tool:
                    tool_changes += 1
                current_tool = t_idx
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
                            # Prefer thinning infill segments first so closed outer-wall/perimeter loops
                            # stay intact for G003 footprint reconstruction on large multi-hundred-layer prints.
                            non_infill = [s for s in segments if s.role != "infill"]
                            if len(non_infill) < int(0.8 * max_segments):
                                infill_only = [s for s in segments if s.role == "infill"][::2]
                                segments = non_infill + infill_only
                            else:
                                segments = segments[::2]
                                seg_stride *= 2

        x, y, z = nx, ny, nz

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
    if filament_g is None and total_e > 0:
        filament_g = round((total_e * 2.4053 / 1000.0) * 1.24, 2)

    if print_time_s is None and plate_meta is not None and plate_meta.prediction_s is not None:
        print_time_s = plate_meta.prediction_s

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
    eff_bed_type = project_meta.curr_bed_type if project_meta else None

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

    actual_changes = tool_changes
    object_names = tuple(named_objects if named_objects else m624_objects)

    return GcodeAnalysis(
        source=source,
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


def parse_gcode_plates(path: str | Path, *, max_segments: int = 1_000_000) -> list[GcodeAnalysis]:
    """Parse every plate in a .gcode.3mf archive (sorted numerically) or a single plain .gcode file."""
    p = Path(path)
    if not p.name.lower().endswith(".gcode.3mf"):
        st = p.stat()
        if st.st_size > MAX_GCODE_TOTAL_BYTES:
            raise ValueError(f"{p.name}: G-code file exceeds {MAX_GCODE_TOTAL_BYTES // (1024 * 1024)} MiB cap")
        text = p.read_text(encoding="utf-8", errors="replace")
        return [_parse_gcode_text(text, source=p.name, max_segments=max_segments)]

    try:
        with zipfile.ZipFile(p, "r") as zf:
            names = zf.namelist()
            gcode_members = sorted(
                (
                    n
                    for n in names
                    if n.lower().endswith(".gcode")
                    and "__macosx/" not in n.lower()
                    and not Path(n).name.startswith("._")
                ),
                key=_plate_sort_key,
            )
            if not gcode_members:
                raise ValueError(f"{p.name}: no .gcode entry inside .gcode.3mf archive")

            declared_total = sum(zf.getinfo(m).file_size for m in gcode_members)
            if declared_total > MAX_GCODE_TOTAL_BYTES:
                raise ValueError(
                    f"{p.name}: declared decompressed G-code ({declared_total} bytes) exceeds "
                    f"{MAX_GCODE_TOTAL_BYTES // (1024 * 1024)} MiB cap"
                )

            lower_map = {n.lower(): n for n in names}
            slice_by_idx: dict[int, _SlicePlateMeta] = {}
            slice_ordered: list[_SlicePlateMeta] = []
            slice_name = lower_map.get("metadata/slice_info.config")
            if slice_name is not None:
                raw_slice = _read_zip_member_limited(
                    zf, slice_name, MAX_GCODE_META_BYTES, p.name, MAX_GCODE_META_BYTES, "slice_info.config"
                )
                slice_by_idx, slice_ordered = _parse_slice_info_xml(raw_slice)

            proj_meta: _ProjectMeta | None = None
            proj_name = lower_map.get("metadata/project_settings.config")
            if proj_name is not None:
                raw_proj = _read_zip_member_limited(
                    zf, proj_name, MAX_GCODE_META_BYTES, p.name, MAX_GCODE_META_BYTES, "project_settings.config"
                )
                proj_meta = _parse_project_settings_json(raw_proj)

            gcode_budget = MAX_GCODE_TOTAL_BYTES
            plates: list[GcodeAnalysis] = []
            for pos, member in enumerate(gcode_members):
                plate_label = Path(member).stem
                p_idx = _plate_index_from_name(member)
                p_meta: _SlicePlateMeta | None = None
                if p_idx is not None and p_idx in slice_by_idx:
                    p_meta = slice_by_idx[p_idx]
                elif pos < len(slice_ordered):
                    p_meta = slice_ordered[pos]
                elif len(slice_ordered) == 1:
                    p_meta = slice_ordered[0]

                raw_gcode = _read_zip_member_limited(
                    zf, member, gcode_budget, p.name, MAX_GCODE_TOTAL_BYTES, f"decompressed G-code ({plate_label})"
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
            return plates
    except zipfile.BadZipFile as e:
        raise ValueError(f"{p.name}: invalid .gcode.3mf archive: {e}") from e


def parse_gcode(path: str | Path, *, max_segments: int = 1_000_000) -> GcodeAnalysis:
    """Parse .gcode or .gcode.3mf (including multi-plate archives) with full G0/G1/G2/G3 arc support."""
    p = Path(path)
    plates = parse_gcode_plates(p, max_segments=max_segments)
    if len(plates) == 1:
        return plates[0]

    fil_vals = [pl.filament_g for pl in plates if pl.filament_g is not None]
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
        filament_g=round(sum(fil_vals), 2) if fil_vals else None,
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
                    pt_idx for pt_idx, ok in zip(unanchored_infill_far, inside, strict=True) if not ok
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


def _check_single_plate(
    analysis: GcodeAnalysis,
    profile: PrintProfile,
    *,
    part_tag: str,
    multicolor: bool | None = None,
    explicit_printer: bool = False,
    explicit_nozzle: bool = False,
) -> list[Finding]:
    """Run G001-G009 readback checks on a single parsed plate."""
    src = part_tag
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

    # G004: Enclosed-chamber heat-creep advisory (active chamber cooling exempts door-open warning)
    if profile.printer.enclosed and analysis.bed_temp_c is not None:
        if profile.printer.active_chamber_cooling:
            findings.append(
                Finding(
                    "G004",
                    True,
                    f"bed {analysis.bed_temp_c:.0f} C in enclosed {profile.printer.name} "
                    f"(active chamber cooling prevents {profile.material.name} heat creep)",
                    src,
                    analysis.bed_temp_c,
                    profile.material.softening_c,
                    severity="warning",
                    tier=3,
                )
            )
        else:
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

    # G006: AMS-aware filament/tool change check
    if analysis.tool_changes > 0:
        is_multicolor = multicolor if multicolor is not None else (analysis.used_filament_count > 1)
        if is_multicolor:
            if analysis.used_filament_count > 1:
                g006_msg = (
                    f"{analysis.tool_changes} AMS filament change(s) across "
                    f"{analysis.used_filament_count} declared filaments"
                )
            else:
                g006_msg = f"{analysis.tool_changes} AMS filament change(s) (multicolor enabled)"
            findings.append(
                Finding(
                    "G006",
                    True,
                    g006_msg,
                    src,
                    float(analysis.tool_changes),
                    severity="warning",
                    tier=2,
                )
            )
        else:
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

    # G008: Slicer/profile drift checks (printer model, dropped printer_model_id, nozzle, material family)
    has_drift_meta = any(
        (
            analysis.printer_model,
            analysis.printer_model_id,
            analysis.printer_settings_id,
            analysis.nozzle_diameter_mm is not None,
            analysis.declared_filament_types,
            analysis.slice_info_present,
        )
    )
    if has_drift_meta:
        g008_issues = 0
        active_printer = profile.printer.name.lower()
        detected_printer = _normalize_printer_model(
            analysis.printer_model_id,
            analysis.printer_model,
            analysis.printer_settings_id,
        )
        if detected_printer is not None and detected_printer != active_printer and active_printer != "generic":
            id_norm = _normalize_printer_model(analysis.printer_model_id, None, None)
            if id_norm == detected_printer and analysis.printer_model_id:
                name_norm = _normalize_printer_model(None, analysis.printer_model, None)
                raw_label = analysis.printer_model if name_norm == detected_printer else analysis.printer_model_id
            else:
                raw_label = analysis.printer_model or analysis.printer_model_id or analysis.printer_settings_id
            sev = "error" if explicit_printer else "warning"
            findings.append(
                Finding(
                    "G008",
                    False,
                    f"sliced for printer '{raw_label}' ({detected_printer}) but checking against '{profile.printer.name}'",
                    src,
                    severity=sev,
                    tier=2,
                )
            )
            g008_issues += 1

        if analysis.slice_info_present and analysis.dropped_printer_model_id:
            findings.append(
                Finding(
                    "G008",
                    False,
                    "slice_info.config has empty/missing printer_model_id (dropped target printer model ID)",
                    src,
                    severity="warning",
                    tier=2,
                )
            )
            g008_issues += 1

        if analysis.nozzle_diameter_mm is not None and abs(analysis.nozzle_diameter_mm - profile.nozzle_mm) > 0.05:
            nz_sev = "error" if explicit_nozzle else "warning"
            findings.append(
                Finding(
                    "G008",
                    False,
                    f"sliced nozzle diameter {analysis.nozzle_diameter_mm:g} mm differs from active profile "
                    f"{profile.nozzle_mm:g} mm nozzle",
                    src,
                    round(analysis.nozzle_diameter_mm, 2),
                    round(profile.nozzle_mm, 2),
                    severity=nz_sev,
                    tier=2,
                )
            )
            g008_issues += 1

        if analysis.declared_filament_types:
            profile_fam = _material_family(profile.material.name)
            detected_fams = {
                fam for raw_t in analysis.declared_filament_types if (fam := _material_family(raw_t)) is not None
            }
            if profile_fam is not None and detected_fams and profile_fam not in detected_fams:
                raw_types = ", ".join(dict.fromkeys(analysis.declared_filament_types))
                findings.append(
                    Finding(
                        "G008",
                        False,
                        f"sliced filament type(s) [{raw_types}] conflict with active material profile "
                        f"'{profile.material.name}'",
                        src,
                        severity="warning",
                        tier=2,
                    )
                )
                g008_issues += 1

        if g008_issues == 0:
            findings.append(
                Finding(
                    "G008",
                    True,
                    "slicer metadata matches active printer/nozzle/material profile",
                    src,
                    severity="warning",
                    tier=2,
                )
            )

    # G009: Side/aux-fan proximity advisory (e.g. X <= 18 mm on P1S/X1C/P2S)
    if profile.aux_fan_zones_mm:
        aux_count = 0
        aux_zone_hit: tuple[float, float, float, float] | None = None
        aux_loc: tuple[float, float, float] | None = None
        for seg in analysis.segments:
            if seg.feature != "model" or seg.z <= 0.05:
                continue
            if analysis.has_model_markers and not seg.in_model_block:
                continue
            for zone in profile.aux_fan_zones_mm:
                if _segment_intersects_box(seg.x0, seg.y0, seg.x1, seg.y1, *zone):
                    aux_count += 1
                    if aux_zone_hit is None:
                        aux_zone_hit = zone
                        aux_loc = (
                            round(0.5 * (seg.x0 + seg.x1), 1),
                            round(0.5 * (seg.y0 + seg.y1), 1),
                            round(seg.z, 2),
                        )
                    break
        model_height_mm = max(analysis.extents_mm[2], analysis.bbox_max[2])
        if aux_count > 0 and aux_zone_hit is not None and (model_height_mm >= 10.0 or aux_count >= 10):
            findings.append(
                Finding(
                    "G009",
                    False,
                    f"{aux_count} model segment(s) sit in left-side auxiliary cooling fan zone "
                    f"{[round(v, 1) for v in aux_zone_hit]} on {profile.printer.name} "
                    f"(height {model_height_mm:.1f} mm) — risking warping/uneven cooling; "
                    f"reposition away from the aux fan or reduce aux fan speed",
                    src,
                    float(aux_count),
                    0.0,
                    severity="warning",
                    tier=3,
                    location=aux_loc,
                )
            )

    return findings


def check_gcode(
    path: str | Path,
    profile: PrintProfile,
    *,
    max_mass_g: float | None = None,
    multicolor: bool | None = None,
    explicit_printer: bool = False,
    explicit_nozzle: bool = False,
) -> tuple[list[Finding], GcodeAnalysis]:
    """Run G001-G009 readback checks on a sliced .gcode or .gcode.3mf file (every plate)."""
    analysis = parse_gcode(path)
    findings: list[Finding] = []

    if len(analysis.plates) > 1:
        for idx, pl in enumerate(analysis.plates, start=1):
            label = pl.plate_label or f"plate_{idx}"
            findings.extend(
                _check_single_plate(
                    pl,
                    profile,
                    part_tag=f"{analysis.source}:{label}",
                    multicolor=multicolor,
                    explicit_printer=explicit_printer,
                    explicit_nozzle=explicit_nozzle,
                )
            )
    else:
        findings.extend(
            _check_single_plate(
                analysis,
                profile,
                part_tag=analysis.source,
                multicolor=multicolor,
                explicit_printer=explicit_printer,
                explicit_nozzle=explicit_nozzle,
            )
        )

    # Optional mass budget against real sliced filament weight (total across all plates)
    if max_mass_g is not None and analysis.filament_g is not None:
        findings.append(
            Finding(
                "S002",
                analysis.filament_g <= max_mass_g,
                f"{analysis.filament_g:.1f} g sliced filament",
                analysis.source,
                round(analysis.filament_g, 1),
                max_mass_g,
                tier=2,
            )
        )

    return findings, analysis
