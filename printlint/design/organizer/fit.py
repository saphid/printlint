"""Measure the two vertical extrusions in an exported organizer, independently of the cutters."""

from __future__ import annotations

from itertools import combinations
from pathlib import Path
from typing import Any

import numpy as np
from shapely import Point, Polygon, box

from ...geometry import load_mesh_strict, slice_xy_polygon
from ...profiles import resolve_profile
from .model import Organizer, solve

# STL stores float32 coordinates. This is less than one input increment (0.001 mm).
_TOL = 0.0001


def _opening(holes: list[Polygon], center: Point, name: str) -> Polygon:
    for i, hole in enumerate(holes):
        if hole.contains(center):
            return holes.pop(i)
    raise ValueError(f"Missing or blocked {name}.")


def measure(design: Organizer, stl: str | Path) -> dict[str, Any]:
    """Check every seat, straight insertion path and underside push path against the actual STL."""
    plan = solve(design)
    mesh = load_mesh_strict(Path(stl))
    if len(mesh.faces) > 10000 or not mesh.is_volume or mesh.body_count != 1:
        raise ValueError("Expected a single closed organizer solid with at most 10000 faces.")
    levels = np.unique(mesh.vertices[:, 2])
    # With just three planes and vertical sides, a single section describes each entire slab.
    # A shelf, bevel or obstructing lip invalidates this proof.
    sides = np.ptp(mesh.triangles[:, :, 2], axis=1) > 0
    if len(levels) != 3 or np.any(np.abs(mesh.face_normals[sides, 2]) > 1e-9):
        raise ValueError("Expected straight vertical access with only a base, seat and rim level.")
    bottom, seat, rim = map(float, levels)
    if abs(bottom) > _TOL or abs(seat - design.wall_mm) > _TOL or abs(rim - seat - design.item_mm[2]) > _TOL:
        raise ValueError("Measured floor thickness or usable depth differs from the design.")
    if not np.allclose(mesh.extents, plan.outer_mm, rtol=0, atol=_TOL) or np.any(mesh.extents > np.array(design.envelope_mm) + _TOL):
        raise ValueError("Measured outer dimensions differ from the layout or exceed the envelope.")

    walls = slice_xy_polygon(mesh, (seat + rim) / 2)
    floor = slice_xy_polygon(mesh, seat / 2)
    if not isinstance(walls, Polygon) or not isinstance(floor, Polygon):
        raise ValueError("Could not measure continuous walls and floor.")
    pockets = [Polygon(hole) for hole in walls.interiors]
    ports = [Polygon(hole) for hole in floor.interiors]
    if len(pockets) != design.quantity or len(ports) != design.quantity:
        raise ValueError(f"Expected {design.quantity} separate wells and push openings. Found {len(pockets)} and {len(ports)}.")
    thicknesses = [hole.distance(walls.exterior) for hole in pockets]
    thicknesses.extend(a.distance(b) for a, b in combinations(pockets, 2))
    thinnest = min(thicknesses)
    if thinnest < design.wall_mm - _TOL:
        raise ValueError(f"Thinnest wall or divider measures {thinnest:g} mm, expected {design.wall_mm:g} mm.")
    x, y, _ = design.item_mm
    if plan.rotation_deg == 90:
        x, y = y, x
    gap = design.clearance_mm
    min_wall = resolve_profile(printer=design.printer, material="pla").min_wall_mm
    wells = []
    for i, (cx, cy) in enumerate(plan.centers_mm, 1):
        center = Point(cx, cy)
        pocket = _opening(pockets, center, f"well {i}")
        port = _opening(ports, center, f"push opening {i}")
        item = box(cx - x / 2, cy - y / 2, cx + x / 2, cy + y / 2)
        left, front, right, back = item.bounds
        x0, y0, x1, y1 = pocket.bounds
        gaps = [left - x0, front - y0, x1 - right, y1 - back]
        if max(abs(g - gap) for g in gaps) > _TOL or not pocket.covers(item.buffer(gap - _TOL, join_style="mitre")):
            raise ValueError(f"Well {i} lacks the requested rectangular insertion path or side gaps.")
        diameter = 2 * center.distance(port.exterior)
        if abs(diameter - design.push_mm) > _TOL:
            raise ValueError(f"Well {i} push opening measures {diameter:g} mm, expected {design.push_mm:g} mm.")
        # Keep a continuous bearing strip on all four sides even if the item shifts by its full gap.
        bearing = item.exterior.distance(port) - gap
        if not item.covers(port) or bearing < min_wall - _TOL or not Polygon(floor.exterior).covers(pocket):
            raise ValueError(f"Well {i} has insufficient floor support around its push opening.")
        wells.append({
            "center_mm": list(pocket.centroid.coords[0]),
            "usable_mm": [x1 - x0, y1 - y0, rim - seat],
            "side_gaps_mm": gaps,
            "push_diameter_mm": diameter,
            "support_mm2": floor.intersection(item).area,
            "min_bearing_mm": bearing,
        })
    return {"outer_mm": mesh.extents.tolist(), "floor_mm": seat - bottom, "min_wall_mm": thinnest, "wells": wells}
