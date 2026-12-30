"""Bambu Studio / OrcaSlicer / PrusaSlicer metadata parsing and normalization."""

from __future__ import annotations

import json
import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from itertools import islice
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .parser import GcodeAnalysis

_TOTAL_FILAMENT_G_RE = re.compile(r"total filament weight \[g\]\s*[:=]\s*([\d.,;\s]+)", re.IGNORECASE)
_FILAMENT_USED_G_RE = re.compile(r"(?:filament used \[g\]|filament weight \[g\])\s*[:=]\s*([\d.,;\s]+)", re.IGNORECASE)
_TIME_RE = re.compile(
    r";\s*(?:(?P<total>total estimated time)|(?P<model>model printing time)|estimated printing time(?:\s*\(normal mode\))?)"
    r"\s*[:=](?P<duration>[^;]{1,128})(?=;|$)",
    re.IGNORECASE,
)
_DURATION_RE = re.compile(
    "".join(rf"(?:([0-9]+(?:\.[0-9]+)?)\s*{unit}\s*)?" for unit in "dhms"), re.IGNORECASE | re.ASCII
)
_SPIRAL_VASE_RE = re.compile(r"^;\s*spiral_vase\s*[:=]\s*(1|true)\b", re.IGNORECASE)
_PRINTING_OBJ_RE = re.compile(r"^;\s*printing\s+object\s+(.+)$", re.IGNORECASE)
_EXCLUDE_OBJ_NAME_RE = re.compile(r"\bNAME=([^\s]+)", re.IGNORECASE)
_PRINTER_MODEL_RE = re.compile(r"^;\s*printer_model\s*[:=]\s*(.+)$", re.IGNORECASE)
_PRINTER_MODEL_ID_RE = re.compile(r"^;\s*printer_model_id\s*[:=]\s*(.+)$", re.IGNORECASE)
_PRINTER_SETTINGS_ID_RE = re.compile(r"^;\s*printer_settings_id\s*[:=]\s*(.+)$", re.IGNORECASE)
_ENDER3_RE = re.compile(
    r"(?:creality )?ender[ _-]?3(?:[ _-]?(bltouch|pro|neo|v2|v2 ?neo|s1|s1 ?pro|s1 ?plus|max|max ?neo))?"
    r"(?: \(\d+(?:\.\d+)? mm nozzle\))?"
)
_NOZZLE_DIAM_RE = re.compile(r"^;\s*nozzle_diameter\s*[:=]\s*(.+)$", re.IGNORECASE)
_FILAMENT_TYPE_RE = re.compile(r"^;\s*filament_type\s*[:=]\s*(.+)$", re.IGNORECASE)
_FILAMENT_DENSITY_RE = re.compile(r"^;\s*filament_density\s*[:=]\s*(.+)$", re.IGNORECASE)
_FILAMENT_USAGE_RE = re.compile(
    r"^;\s*(?P<total>total )?filament (?:used|weight|length|volume) \[(?P<unit>g|mm|m|cm\^3)\]\s*[:=]\s*(?P<values>.*)$",
    re.IGNORECASE,
)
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
    # Bambu `<object identify_id=".." name="..">`: label id -> object name for M624/label-id G-code markers
    object_names_by_id: tuple[tuple[str, str], ...] = ()


@dataclass
class _ProjectMeta:
    printer_model: str | None = None
    printer_settings_id: str | None = None
    nozzle_diameter_mm: float | None = None
    filament_types: tuple[str, ...] = ()
    curr_bed_type: str | None = None
    invalid_density_slots: frozenset[int] = frozenset()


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


def _filament_values(raw: Any, limit: int = 255) -> list[Any]:
    """Keep empty positions aligned with T0..T254 without splitting unbounded lists."""
    if isinstance(raw, list):
        return raw[:limit]
    if isinstance(raw, str):
        fields = re.finditer(r"(?:^|[,;])([^,;]*)", raw)
        return [match[1] for match in islice(fields, limit)]
    return [raw]


def _filament_types(raw: Any) -> tuple[str, ...]:
    """An unnamed slot still occupies a position in the project inventory."""
    if not isinstance(raw, (str, list)):
        return ()
    return tuple((_clean_meta_str(v) or "") if isinstance(v, str) else "" for v in _filament_values(raw))


def _invalid_density_slots(raw: Any) -> frozenset[int]:
    invalid = set()
    for slot, value in enumerate(_filament_values(raw), 1):
        if value is None or (isinstance(value, str) and not _clean_meta_str(value)):
            continue
        density = _try_float(str(value)) if isinstance(value, (str, int, float)) else None
        if density is None or density <= 0:
            invalid.add(slot)
    return frozenset(invalid)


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
    """Identify known printer models, including variants without a printlint profile."""
    if model_id:
        low_id = model_id.strip().lower()
        if low_id in _PRINTER_MODEL_ID_MAP:
            return _PRINTER_MODEL_ID_MAP[low_id]
    labels = [raw.strip().lower() for raw in (model_name, settings_id, model_id) if raw]
    for low in labels:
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
        if _ENDER3_RE.fullmatch(low):
            for label in labels:
                match = _ENDER3_RE.fullmatch(label)
                if match and match[1]:
                    return "ender3" + match[1].replace(" ", "")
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


def _has_filament_usage(fil: dict[str, Any]) -> bool:
    return bool(
        (fil.get("used_g") or 0) > 0
        or (fil.get("used_m") or 0) > 0
        or fil.get("used_for_object")
        or fil.get("used_for_support")
    )


def _is_filament_used(fil: dict[str, Any]) -> bool:
    return _has_filament_usage(fil) or (fil.get("used_g") is None and fil.get("used_m") is None)


def _parse_bool_attr(raw: str | None) -> bool | None:
    if raw is None:
        return None
    low = raw.strip().lower()
    if low in ("true", "1", "yes"):
        return True
    if low in ("false", "0", "no"):
        return False
    return None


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

        model_id = _clean_meta_str(meta_map.get("printer_model_id"))
        model_name = _clean_meta_str(meta_map.get("printer_model"))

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
            for usage_key in ("used_for_object", "used_for_support"):
                usage = _parse_bool_attr(f_el.attrib.get(usage_key))
                if usage is not None:
                    fils[-1][usage_key] = usage
        objs: list[tuple[str, str]] = []
        for o_el in plate_el.findall("object"):
            oid = _clean_meta_str(o_el.attrib.get("identify_id"))
            oname = _clean_meta_str(o_el.attrib.get("name"))
            if oid is not None and oname is not None:
                objs.append((oid, oname))

        pm = _SlicePlateMeta(
            index=plate_idx,
            printer_model_id=model_id,
            printer_model=model_name,
            nozzle_diameter_mm=nozzle,
            prediction_s=pred_s if (pred_s is not None and pred_s > 0) else None,
            weight_g=weight_g if (weight_g is not None and weight_g >= 0) else None,
            filaments=tuple(fils),
            dropped_printer_model_id=model_id is None,
            object_names_by_id=tuple(objs),
        )
        ordered.append(pm)
        if plate_idx is not None:
            if plate_idx in by_index:
                raise ValueError(f"duplicate plate number {plate_idx} in slice metadata")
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
        filament_types=_filament_types(data.get("filament_type")),
        invalid_density_slots=_invalid_density_slots(data.get("filament_density")),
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
    match = _DURATION_RE.fullmatch(raw.strip())
    if not match:
        return None
    days, hours, minutes, seconds = (float(value or 0) for value in match.groups())
    total = days * 86400 + hours * 3600 + minutes * 60 + seconds
    return total if total > 0 else None
