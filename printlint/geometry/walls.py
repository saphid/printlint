"""Opposing-wall thickness ray-casting analysis."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import trimesh


@dataclass(frozen=True)
class WallReport:
    thin_fraction: float
    min_thickness_mm: float | None
    thinnest_location: tuple[float, float, float] | None
    samples: int


def analyze_wall_thickness(
    mesh: trimesh.Trimesh,
    min_wall_mm: float,
    *,
    n_samples: int = 1200,
) -> WallReport:
    """Measure opposing-wall thickness via inward normal rays, filtering out non-opposing corner hits."""
    if not mesh.is_watertight or len(mesh.faces) == 0:
        return WallReport(1.0, None, None, 0)

    pts, face_idx = trimesh.sample.sample_surface(mesh, n_samples, seed=0)
    normals = np.asarray(mesh.face_normals[face_idx], dtype=np.float64)
    # Offset slightly inward to avoid self-intersection with origin triangle
    origins = pts - normals * 1e-3
    directions = -normals

    try:
        hit_faces = mesh.ray.intersects_first(ray_origins=origins, ray_directions=directions)
    except Exception:
        # Fallback to trimesh proximity if ray engine unavailable
        t = trimesh.proximity.thickness(mesh, pts, normals=normals, method="ray")
        valid = np.isfinite(t)
        if not np.any(valid):
            return WallReport(0.0, None, None, 0)
        t_v = t[valid]
        pts_v = pts[valid]
        k = int(np.argmin(t_v))
        return WallReport(
            thin_fraction=float((t_v < min_wall_mm).mean()),
            min_thickness_mm=round(float(t_v[k]), 3),
            thinnest_location=(round(float(pts_v[k, 0]), 1), round(float(pts_v[k, 1]), 1), round(float(pts_v[k, 2]), 1)),
            samples=int(len(t_v)),
        )

    valid_mask = hit_faces >= 0
    if not np.any(valid_mask):
        return WallReport(0.0, None, None, 0)

    # Compute exact ray-plane intersection distances for all hits
    v_idx = np.nonzero(valid_mask)[0]
    hf = hit_faces[v_idx]
    tri_v0 = mesh.vertices[mesh.faces[hf, 0]]
    tri_n = mesh.face_normals[hf]
    ray_o = origins[v_idx]
    ray_d = directions[v_idx]
    denom = np.einsum("ij,ij->i", ray_d, tri_n)
    good_d = np.abs(denom) > 1e-8
    v_idx = v_idx[good_d]
    hf = hf[good_d]
    tri_v0 = tri_v0[good_d]
    tri_n = tri_n[good_d]
    ray_o = ray_o[good_d]
    ray_d = ray_d[good_d]
    denom = denom[good_d]

    t_dist = np.einsum("ij,ij->i", tri_v0 - ray_o, tri_n) / denom + 1e-3
    # Keep positive hits on opposing surfaces (dot(origin_normal, hit_normal) < -0.25)
    # This filters out chamfer/fillet/bevel corner rays that hit adjacent non-opposing faces!
    opp_dot = np.einsum("ij,ij->i", normals[v_idx], tri_n)
    opposing = (t_dist > 1e-4) & (opp_dot < -0.25)
    if not np.any(opposing):
        # All hits were non-opposing (e.g., sharp pyramid/cone); keep positive hits
        opposing = t_dist > 1e-4
    if not np.any(opposing):
        return WallReport(0.0, None, None, 0)

    t_opp = t_dist[opposing]
    pts_opp = pts[v_idx[opposing]]
    thin_frac = float((t_opp < min_wall_mm).mean())
    k = int(np.argmin(t_opp))
    return WallReport(
        thin_fraction=thin_frac,
        min_thickness_mm=round(float(t_opp[k]), 3),
        thinnest_location=(
            round(float(pts_opp[k, 0]), 1),
            round(float(pts_opp[k, 1]), 1),
            round(float(pts_opp[k, 2]), 1),
        ),
        samples=int(len(t_opp)),
    )
