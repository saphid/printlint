"""Opposing-wall thickness checks with separate area and local samples."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import trimesh

from ._wall_rays import WallRays

_INSET = 0.001  # mm, avoid hitting the origin triangle
_MAX_SEEDS = 4096
_MAX_PATCHES = 64
# In the worst case a box lookup scans every face. Allow at most 96M
# additional box tests (192 full scans at the default 500k face cap).
_SEED_BOX_TESTS = 64_000_000
_PATCH_BOX_TESTS = 32_000_000
_NORMAL_COS = 0.95  # within about 18 degrees of parallel
_Point = tuple[float, float, float]


@dataclass(frozen=True)
class WallPatch:
    """A short segment on the mesh and the range measured across its neighborhood."""

    location: _Point
    opposite_location: _Point
    min_thickness_mm: float
    max_thickness_mm: float
    radius_mm: float
    samples: int


@dataclass(frozen=True)
class WallReport:
    # These four fields refer only to the seeded area sample.
    thin_fraction: float
    min_thickness_mm: float | None
    thinnest_location: _Point | None
    samples: int
    local_patch: WallPatch | None = None
    local_faces: int = 0
    local_limited: bool = False


def _point(p: np.ndarray, decimals: int = 3) -> _Point:
    return round(float(p[0]), decimals), round(float(p[1]), decimals), round(float(p[2]), decimals)


def _dot(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return np.einsum("ij,ij->i", a, b)


def _seed_faces(mesh: trimesh.Trimesh) -> np.ndarray:
    count = len(mesh.faces)
    budget = min(_MAX_SEEDS, _SEED_BOX_TESTS // count)
    if count <= budget:
        return np.arange(count)
    # Spread probes across the file. Reserve some for both extremes of
    # triangle size so e.g. a simple rib beside a dense curve isn't skipped
    # just because its four side triangles fall between consecutive probes.
    tail = budget // 4
    areas = np.argsort(mesh.area_faces, kind="stable")
    middle = np.linspace(0, count - 1, budget - 2 * tail, dtype=np.int64)
    return np.unique(np.concatenate((areas[:tail], middle, areas[count - tail:])))


def _local_patch(
    mesh: trimesh.Trimesh, rays: WallRays, limit: float,
) -> tuple[WallPatch | None, int, bool]:
    count = len(mesh.faces)
    ids = _seed_faces(mesh)
    points = rays.triangles[ids].mean(axis=1)
    inward = -rays.normals[ids]
    hit, depth = rays.first(points + _INSET * inward, inward, limit)
    seeds = rays.local_queries
    depth += _INSET
    # A corner can produce a short ray without a second wall. Do not use a
    # face sharing a vertex with the origin, or a glancing first hit.
    adjacent = (mesh.faces[ids, :, None] == mesh.faces[hit, None, :]).any(axis=(1, 2))
    possible = (hit >= 0) & (depth < limit - _INSET) & ~adjacent & (_dot(inward, rays.normals[hit]) >= _NORMAL_COS)
    candidates = np.flatnonzero(possible)
    budget = min(_MAX_PATCHES, _PATCH_BOX_TESTS // (8 * count))
    limited = seeds < count or len(candidates) > budget or rays.limited
    if not budget or not len(candidates) or rays.limited:
        return None, seeds, limited
    chosen = candidates[np.argsort(depth[candidates], kind="stable")[:budget]]
    axis = inward[chosen]
    center = points[chosen] + axis * depth[chosen, None] / 2

    # Confirm material on both sides of four nearby points in the tangent
    # plane. This can cross tessellation edges, including curved boss facets.
    u = np.cross(axis, np.eye(3)[np.abs(axis).argmin(axis=1)])
    u /= np.linalg.norm(u, axis=1, keepdims=True)
    v = np.cross(axis, u)
    # Spread the support points over half the observed thickness. Using
    # the profile limit here can put them beyond the edge of a small rib.
    radius = np.maximum(depth[chosen] / 4, _INSET)
    offsets = np.stack((u, -u, v, -v), axis=1) * radius[:, None, None]
    origins = (center[:, None] + offsets).reshape(-1, 3)
    directions = np.repeat(axis, 4, axis=0)
    front, d1 = rays.first(origins, -directions, limit)
    back, d2 = rays.first(origins, directions, limit)
    paired = (
        (front >= 0) & (back >= 0) & (d1 > 0) & (d2 > 0) & (d1 + d2 < limit - _INSET)
        & (_dot(rays.normals[front], -directions) >= _NORMAL_COS)
        & (_dot(rays.normals[back], directions) >= _NORMAL_COS)
        & (_dot(rays.normals[front], rays.normals[back]) <= -_NORMAL_COS)
    )
    valid = np.flatnonzero(paired.reshape(-1, 4).all(axis=1))
    if not len(valid):
        return None, seeds, limited or rays.limited

    # Report the patch with the smallest *upper* reading so one anomalous
    # short ray cannot determine which area we recommend checking.
    widths = np.column_stack((depth[chosen], (d1 + d2).reshape(-1, 4)))
    best = valid[np.argmin(widths[valid].max(axis=1))]
    k = int(np.argmin(widths[best]))
    if k == 0:
        start = points[chosen[best]]
    else:
        i = 4 * best + k - 1
        start = origins[i] - d1[i] * axis[best]
    end = start + widths[best, k] * axis[best]
    patch = WallPatch(
        _point(start), _point(end), round(float(widths[best, k]), 3), round(float(widths[best].max()), 3),
        round(float(radius[best]), 3), widths.shape[1],
    )
    return patch, seeds, limited or rays.limited


def analyze_wall_thickness(
    mesh: trimesh.Trimesh,
    min_wall_mm: float,
    *,
    n_samples: int = 1200,
) -> WallReport:
    """Estimate a thin fraction by area, and independently search for a supported local shortfall."""
    if not mesh.is_watertight or len(mesh.faces) == 0:
        return WallReport(1.0, None, None, 0)
    if n_samples == 0:
        return WallReport(0.0, None, None, 0)

    pts, face_idx = trimesh.sample.sample_surface(mesh, n_samples, seed=0)
    rays = WallRays(mesh)
    directions = -rays.normals[face_idx]
    origins = pts + directions * _INSET
    hit, _ = rays.first(origins, directions)
    valid = np.flatnonzero(hit >= 0)
    if not len(valid):
        return WallReport(0.0, None, None, 0)

    # Keep the area estimator's distance calculation, opposition threshold
    # and fallback independent of the more selective local probes.
    hf = hit[valid]
    normals = rays.normals[hf]
    denom = _dot(directions[valid], normals)
    t_dist = _dot(rays.triangles[hf, 0] - origins[valid], normals) / denom + _INSET
    opposing = (t_dist > 1e-4) & (denom > 0.25)
    if not np.any(opposing):
        opposing = t_dist > 1e-4
    if not np.any(opposing):
        return WallReport(0.0, None, None, 0)

    thickness = t_dist[opposing]
    pts_opp = pts[valid[opposing]]
    k = int(np.argmin(thickness))
    patch, seeds, limited = _local_patch(mesh, rays, min_wall_mm)
    return WallReport(
        thin_fraction=float((thickness < min_wall_mm).mean()),
        min_thickness_mm=round(float(thickness[k]), 3),
        thinnest_location=_point(pts_opp[k], 1),
        samples=int(len(thickness)),
        local_patch=patch,
        local_faces=seeds,
        local_limited=limited,
    )
