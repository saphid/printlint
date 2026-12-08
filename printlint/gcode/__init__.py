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

from .checks import (
    _check_layer_connectivity as _check_layer_connectivity,
)
from .checks import (
    _check_single_plate as _check_single_plate,
)
from .checks import (
    _extract_closed_polys as _extract_closed_polys,
)
from .checks import (
    _layer_footprint as _layer_footprint,
)
from .checks import (
    _sample_seg_points as _sample_seg_points,
)
from .checks import (
    check_gcode,
)
from .metadata import (
    _EXCLUDE_OBJ_NAME_RE as _EXCLUDE_OBJ_NAME_RE,
)
from .metadata import (
    _FILAMENT_TYPE_RE as _FILAMENT_TYPE_RE,
)
from .metadata import (
    _FILAMENT_USED_G_RE as _FILAMENT_USED_G_RE,
)
from .metadata import (
    _NOZZLE_DIAM_RE as _NOZZLE_DIAM_RE,
)
from .metadata import (
    _PLATE_NUM_RE as _PLATE_NUM_RE,
)
from .metadata import (
    _PRINTER_MODEL_ID_MAP as _PRINTER_MODEL_ID_MAP,
)
from .metadata import (
    _PRINTER_MODEL_ID_RE as _PRINTER_MODEL_ID_RE,
)
from .metadata import (
    _PRINTER_MODEL_RE as _PRINTER_MODEL_RE,
)
from .metadata import (
    _PRINTER_SETTINGS_ID_RE as _PRINTER_SETTINGS_ID_RE,
)
from .metadata import (
    _PRINTING_OBJ_RE as _PRINTING_OBJ_RE,
)
from .metadata import (
    _SPIRAL_VASE_RE as _SPIRAL_VASE_RE,
)
from .metadata import (
    _TIME_RE as _TIME_RE,
)
from .metadata import (
    _TOTAL_FILAMENT_G_RE as _TOTAL_FILAMENT_G_RE,
)
from .metadata import (
    _aggregate_filaments as _aggregate_filaments,
)
from .metadata import (
    _clean_meta_str as _clean_meta_str,
)
from .metadata import (
    _is_filament_used as _is_filament_used,
)
from .metadata import (
    _material_family as _material_family,
)
from .metadata import (
    _normalize_printer_model as _normalize_printer_model,
)
from .metadata import (
    _parse_duration_s as _parse_duration_s,
)
from .metadata import (
    _parse_first_float as _parse_first_float,
)
from .metadata import (
    _parse_project_settings_json as _parse_project_settings_json,
)
from .metadata import (
    _parse_slice_info_xml as _parse_slice_info_xml,
)
from .metadata import (
    _parse_str_list as _parse_str_list,
)
from .metadata import (
    _plate_index_from_name as _plate_index_from_name,
)
from .metadata import (
    _plate_sort_key as _plate_sort_key,
)
from .metadata import (
    _ProjectMeta as _ProjectMeta,
)
from .metadata import (
    _SlicePlateMeta as _SlicePlateMeta,
)
from .metadata import (
    _try_float as _try_float,
)
from .parser import (
    _NUM_RE as _NUM_RE,
)
from .parser import (
    MAX_GCODE_LINES,
    MAX_GCODE_META_BYTES,
    MAX_GCODE_TOTAL_BYTES,
    GcodeAnalysis,
    ToolpathSegment,
    gcode_plate_numbers,
    parse_gcode,
    parse_gcode_plates,
    validate_plate,
)
from .parser import (
    _classify_feature as _classify_feature,
)
from .parser import (
    _classify_role as _classify_role,
)
from .parser import (
    _interpolate_arc as _interpolate_arc,
)
from .parser import (
    _iter_lines as _iter_lines,
)
from .parser import (
    _parse_gcode_text as _parse_gcode_text,
)
from .parser import (
    _read_zip_member_limited as _read_zip_member_limited,
)
from .parser import (
    _segment_intersects_box as _segment_intersects_box,
)

__all__ = [
    "GcodeAnalysis",
    "MAX_GCODE_LINES",
    "MAX_GCODE_META_BYTES",
    "MAX_GCODE_TOTAL_BYTES",
    "ToolpathSegment",
    "check_gcode",
    "gcode_plate_numbers",
    "parse_gcode",
    "parse_gcode_plates",
    "validate_plate",
]
