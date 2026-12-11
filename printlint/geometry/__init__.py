"""Exact mesh loading, manifold checks, yaw-invariant bed fit, and 2D slice-stack analysis."""

from __future__ import annotations

from . import _spatial as _spatial  # noqa: F401  (replaces trimesh's rtree broad phase; issue #23)
from .io_3mf import _3MF_UNIT_SCALE_MM as _3MF_UNIT_SCALE_MM
from .io_3mf import (
    MAX_3MF_COMPONENT_DEPTH,
    MAX_3MF_COMPONENT_VISITS,
    MAX_3MF_XML_BYTES,
    MAX_3MF_XML_ELEMENTS,
    MAX_MESH_BYTES,
    MAX_MESH_FACES,
    MAX_STEP_BYTES,
    MAX_STEP_MEMORY_BYTES,
    MAX_STEP_SECONDS,
    face_cap,
    load_mesh_objects_strict,
    load_mesh_strict,
)
from .io_3mf import _attrib_path as _attrib_path
from .io_3mf import _load_3mf_objects_stdlib as _load_3mf_objects_stdlib
from .io_3mf import _local_tag as _local_tag
from .io_3mf import _parse_3mf_transform as _parse_3mf_transform
from .io_3mf import _read_zip_limited as _read_zip_limited
from .io_3mf import _unique_obj_name as _unique_obj_name
from .io_3mf import write_3mf_objects as write_3mf_objects
from .io_step import load_step_objects_strict
from .mesh import (
    TiltedBaseFace,
    aabb_distance,
    count_degenerate_faces,
    find_tilted_base_face,
    fits_rect_any_yaw,
    group_touching_objects,
    manifold_to_trimesh,
    min_footprint_rect,
    min_surface_distance,
    slice_xy_polygon,
    surface_points,
    trimesh_to_manifold,
    union_meshes,
)
from .mesh import _extract_polygons as _extract_polygons
from .overhangs import (
    FloatingIsland,
    OverhangRegion,
    OverhangReport,
    PrintOrientation,
    analyze_overhangs,
    analyze_slender_features,
    find_floating_islands,
    suggest_print_orientations,
)
from .overhangs import _is_true_bridge as _is_true_bridge
from .overhangs import _max_boundary_dist as _max_boundary_dist
from .overhangs import _poly_mrr_dims as _poly_mrr_dims
from .walls import WallReport, analyze_wall_thickness

__all__ = [
    "FloatingIsland",
    "MAX_3MF_COMPONENT_DEPTH",
    "MAX_3MF_COMPONENT_VISITS",
    "MAX_3MF_XML_BYTES",
    "MAX_3MF_XML_ELEMENTS",
    "MAX_MESH_BYTES",
    "MAX_MESH_FACES",
    "MAX_STEP_BYTES",
    "MAX_STEP_MEMORY_BYTES",
    "MAX_STEP_SECONDS",
    "OverhangRegion",
    "OverhangReport",
    "PrintOrientation",
    "TiltedBaseFace",
    "WallReport",
    "aabb_distance",
    "analyze_overhangs",
    "analyze_slender_features",
    "analyze_wall_thickness",
    "count_degenerate_faces",
    "face_cap",
    "find_floating_islands",
    "find_tilted_base_face",
    "fits_rect_any_yaw",
    "group_touching_objects",
    "load_mesh_objects_strict",
    "load_mesh_strict",
    "load_step_objects_strict",
    "manifold_to_trimesh",
    "min_footprint_rect",
    "min_surface_distance",
    "slice_xy_polygon",
    "suggest_print_orientations",
    "surface_points",
    "trimesh_to_manifold",
    "union_meshes",
]
