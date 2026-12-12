"""Independent Folio acceptance fixture. All contact surfaces come from the exported STLs."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
from typing import Any

import manifold3d as md
import numpy as np
import trimesh
from shapely import LineString, Point, Polygon, box, union_all

from ..geometry import load_mesh_strict, trimesh_to_manifold
from ..spec import load_submission


@dataclass(frozen=True)
class Gauge:
    name: str
    center: tuple[float, float]
    seat: float
    size: tuple[float, float, float]
    push: float

    def block(self, bottom: float, *, insertion: bool = False) -> md.Manifold:
        width, depth, height = self.size
        if insertion:
            width += 0.6
            depth += 0.6
            height += 16
        return md.Manifold.cube((width, depth, height)).translate((self.center[0]-width/2, self.center[1]-depth/2, bottom))


GAUGES = (
    *(Gauge(f"SD{index}", (center, 3.5), 9.4, (24, 32, 2.1), 14) for index, center in enumerate((13.95, 40.35, 66.75, 93.15), 1)),
    *(Gauge(f"microSD{index}", (center, 27.4), 10.5, (15, 11, 1), 10) for index, center in enumerate((13.95, 40.35, 66.75, 93.15), 1)),
    *(Gauge(f"USB{index}", (center, -23.9), 1.5, (45, 18, 10), 13) for index, center in enumerate((24.45, 82.65), 1)),
)


def _volume(solid: md.Manifold) -> float:
    volume = abs(solid.volume())
    if solid.status() != md.Error.NoError or not np.isfinite(volume):
        raise ValueError("Could not resolve Folio solid intersection.")
    return volume


def _clear(label: str, moving: md.Manifold, fixed: md.Manifold) -> float:
    volume = _volume(moving ^ fixed)
    if volume > 1e-6:
        raise ValueError(f"Folio {label} blocked: {volume:.6g} mm³ overlap.")
    return volume


def _seat(tray: trimesh.Trimesh, gauge: Gauge) -> tuple[float, float]:
    across, along = gauge.center
    width, depth, _ = gauge.size
    footprint = box(across-width/2, along-depth/2, across+width/2, along+depth/2)
    horizontal = np.all(np.abs(tray.triangles[:, :, 2] - gauge.seat) < 1e-5, axis=1)
    faces = tray.triangles[horizontal & (tray.face_normals[:, 2] > 0.999)]
    contact = union_all([Polygon(face[:, :2]) for face in faces]).intersection(footprint)
    if contact.area < 25 or not contact.convex_hull.contains(Point(gauge.center)):
        raise ValueError(f"Folio {gauge.name} missing support at {gauge.seat:g} mm.")
    return float(faces[0, 0, 2]), float(contact.area)


def _gaps(section: Any, gauge: Gauge) -> list[float]:
    gaps = []
    for axis in (0, 1):
        for direction in (-1, 1):
            origin = list(gauge.center)
            if axis == 0 and gauge.name.startswith("microSD"):
                origin[1] += 4.5
            end = origin.copy()
            end[axis] += direction * 100
            hit = section.intersection(LineString([origin, end]))
            gap = Point(origin).distance(hit) - gauge.size[axis]/2
            if not 0.4499 <= gap <= 0.4501:
                raise ValueError(f"Folio {gauge.name} must have 0.45 mm on each side; measured {gap:g} mm.")
            gaps.append(float(gap))
    return gaps


def _slide(base: md.Manifold, cap: md.Manifold, cargo: md.Manifold) -> dict[str, Any]:
    travel = cap.bounding_box()[3] - base.bounding_box()[0] + 3
    path = md.Manifold.cube((travel, 0.02, 0.02)).translate((-travel, -0.01, -0.01))
    if not hasattr(cap, "minkowski_sum"):
        raise ValueError("Folio needs manifold3d with Minkowski sums for continuous slide checks.")
    swept = cap.minkowski_sum(path)
    expected = np.array(cap.bounding_box()) + [-travel, -0.01, -0.01, 0, 0.01, 0.01]
    if _volume(swept) <= cap.volume() or not np.allclose(swept.bounding_box(), expected, rtol=0, atol=1e-5):
        raise ValueError("Incomplete Folio slide envelope.")
    motion = {}
    for name, fixed in (("tray", base), ("items", cargo)):
        overlap = _clear(f"slide past {name}", swept, fixed)
        gap = swept.min_gap(fixed, 4)
        if not gap >= 0.30:
            raise ValueError(f"Folio slide past {name} leaves only {gap:g} mm.")
        motion[name] = {"overlap_mm3": overlap, "gap_mm": gap}
    lift = _volume(cap.translate((0, 0, 1)) ^ base)
    overrun = _volume(cap.translate((0.8, 0, 0)) ^ base)
    if min(lift, overrun) < 1:
        raise ValueError("Folio missing vertical rail capture or closing stop.")
    return {"travel_mm": travel, "allowance_yz_mm": 0.01, **motion, "lift_1_mm_overlap_mm3": lift,
            "overrun_0_8_mm_overlap_mm3": overrun, "opening_latch": False}


def measure(root: Path, gauges: tuple[Gauge, ...] = GAUGES) -> dict[str, Any]:
    instances = load_submission(root).instances
    if [pose.file for pose in instances] != ["tray.stl", "lid.stl"] or len(gauges) != 10:
        raise ValueError("Expected Folio tray, lid and ten gauges.")
    solids = []
    meshes = []
    for pose in instances:
        mesh = load_mesh_strict(root / pose.file)
        if abs(mesh.bounds[0, 2]) > 1e-5 or mesh.body_count != 1 or not mesh.is_volume:
            raise ValueError(f"Expected one grounded Folio solid: {pose.file}.")
        mesh.apply_transform(trimesh.transformations.euler_matrix(*np.radians(pose.rotate_deg)))
        mesh.apply_translation(pose.translate_mm)
        solid, valid, reason = trimesh_to_manifold(mesh)
        if not valid or solid is None:
            raise ValueError(f"Invalid Folio mesh: {reason}")
        solids.append(solid)
        meshes.append(mesh)
    base, cap = solids
    section = union_all([LineString(np.vstack((loop, loop[0]))) for loop in base.slice(11.15).to_polygons()])
    items = {}
    cargo = {}
    paths = {}
    for gauge in gauges:
        name = gauge.name
        bottom, area = _seat(meshes[0], gauge)
        item = cargo[name] = gauge.block(bottom)
        passage = paths[name] = gauge.block(bottom, insertion=True)
        probe = md.Manifold.cylinder(bottom+2, gauge.push/2, -1, 96).translate((*gauge.center, -2))
        items[name] = {
            "center_mm": list(gauge.center), "size_mm": list(gauge.size), "seat_mm": bottom, "support_mm2": area,
            "tray_overlap_mm3": _clear(f"{name} seat", item, base), "lid_overlap_mm3": _clear(f"{name} lid", item, cap),
            "insertion_overlap_mm3": _clear(f"{name} insertion", passage, base),
            "push_overlap_mm3": _clear(f"{name} push access", probe, base), "push_diameter_mm": gauge.push,
            "push_gap_mm": probe.min_gap(base, 5), "lid_gap_mm": item.min_gap(cap, 5), "side_gaps_mm": _gaps(section, gauge),
        }
        if not items[name]["push_gap_mm"] > 0.3 or not items[name]["lid_gap_mm"] > 0.65:
            raise ValueError(f"Folio {name} lacks push access or headroom.")
    for first, second in combinations(cargo, 2):
        _clear(f"{first} insertion past {second}", paths[first], cargo[second])
        _clear(f"{second} insertion past {first}", paths[second], cargo[first])
    loaded = md.Manifold.batch_boolean(list(cargo.values()), md.OpType.Add)
    if len(loaded.decompose()) != 10:
        raise ValueError("Folio needs ten separate seats.")
    return {"items": items, "closed_mm": np.ptp(np.vstack([mesh.vertices for mesh in meshes]), axis=0).tolist(),
            "closed_overlap_mm3": _clear("closed lid", cap, base), "slide": _slide(base, cap, loaded)}
