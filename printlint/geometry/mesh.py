"""Core mesh, manifold, bed-fit, base-face, distance, and 2D XY slicing utilities."""

from __future__ import annotations

import math
from dataclasses import dataclass

import manifold3d as m3d
import numpy as np
import shapely
import trimesh
from scipy.optimize import minimize_scalar
from scipy.spatial import ConvexHull, cKDTree
from shapely.geometry import MultiPoint, MultiPolygon, Polygon
from shapely.ops import unary_union

from ._spatial import section_polygons


def count_degenerate_faces(mesh: trimesh.Trimesh, area_tol: float = 1e-9) -> int:
    """Count triangles with non-finite or near-zero area (<= area_tol mm^2)."""
    if len(mesh.faces) == 0:
        return 0
    areas = np.asarray(mesh.area_faces, dtype=np.float64)
    return int(np.sum((~np.isfinite(areas)) | (areas <= area_tol)))


def trimesh_to_manifold(mesh: trimesh.Trimesh) -> tuple[m3d.Manifold | None, bool, str]:
    """Convert a Trimesh to a manifold3d.Manifold and verify topological 2-manifoldness (plus multi-shell overlap)."""
    if len(mesh.vertices) == 0 or len(mesh.faces) == 0:
        return None, False, "empty mesh"
    verts = np.asarray(mesh.vertices, dtype=np.float32)
    faces = np.asarray(mesh.faces, dtype=np.uint32)
    if not np.all(np.isfinite(verts)):
        return None, False, "non-finite vertices"
    try:
        man = m3d.Manifold(m3d.Mesh(vert_properties=verts, tri_verts=faces))
        status = man.status()
        if status != m3d.Error.NoError:
            return None, False, f"manifold error: {status.name}"
        if man.is_empty():
            return None, False, "empty manifold"
        # Detect overlapping disconnected positive shells inside a single STL (skip negative-volume internal voids)
        comps = man.decompose()
        if 1 < len(comps) <= 16 and all(float(c.volume()) > 0.0 for c in comps):
            for i in range(len(comps)):
                for j in range(i + 1, len(comps)):
                    ix = comps[i] ^ comps[j]
                    if not ix.is_empty() and float(ix.volume()) > 0.1:
                        return man, False, f"overlapping internal shells ({float(ix.volume()):.2f} mm^3)"
        return man, True, "ok"
    except Exception as e:
        return None, False, f"manifold error: {e}"


def fits_rect_any_yaw(mesh: trimesh.Trimesh, w_max: float, h_max: float) -> tuple[bool, float]:
    """True iff the part's XY footprint fits a w_max x h_max rectangle at some Z-axis yaw.

    Returns (fits, best_yaw_deg).
    """
    try:
        hv = np.asarray(mesh.convex_hull.vertices, dtype=np.float64)[:, :2]
    except Exception:
        hv = np.asarray(mesh.vertices, dtype=np.float64)[:, :2]
    if len(hv) == 0:
        return True, 0.0

    # Fast check at 0 deg first
    ex0 = float(hv[:, 0].max() - hv[:, 0].min())
    ey0 = float(hv[:, 1].max() - hv[:, 1].min())
    if (ex0 <= w_max and ey0 <= h_max) or (ey0 <= w_max and ex0 <= h_max):
        return True, 0.0

    angs = list(np.arange(0.0, 90.0, 0.25))
    try:
        hidx = ConvexHull(hv).vertices
        hp = hv[hidx]
        for k in range(len(hp)):
            ev = hp[(k + 1) % len(hp)] - hp[k]
            angs.append(math.degrees(math.atan2(float(ev[1]), float(ev[0]))) % 90.0)
    except Exception:
        pass
    a_arr = np.radians(-np.asarray(angs, dtype=np.float64))

    def _viol(a: np.ndarray) -> np.ndarray:
        ca, sa = np.cos(a)[:, None], np.sin(a)[:, None]
        xr = hv[None, :, 0] * ca - hv[None, :, 1] * sa
        yr = hv[None, :, 0] * sa + hv[None, :, 1] * ca
        ex = xr.max(axis=1) - xr.min(axis=1)
        ey = yr.max(axis=1) - yr.min(axis=1)
        return np.minimum(np.maximum(ex - w_max, ey - h_max), np.maximum(ey - w_max, ex - h_max))

    vv = _viol(a_arr)
    k = int(np.argmin(vv))
    if vv[k] <= 1e-6:
        return True, float(angs[k])
    try:
        res = minimize_scalar(
            lambda a: float(_viol(np.array([a]))[0]),
            bounds=(a_arr[k] - math.radians(0.3), a_arr[k] + math.radians(0.3)),
            method="bounded",
            options={"xatol": 1e-6},
        )
        return float(_viol(np.array([float(res.x)]))[0]) <= 1e-6, float(-math.degrees(float(res.x)) % 90.0)
    except Exception:
        return False, float(angs[k])


def min_footprint_rect(mesh: trimesh.Trimesh) -> tuple[float, float, float]:
    """Yaw-invariant minimum bounding rectangle of the XY convex hull: (area, short_side, long_side)."""
    dims = mesh.extents
    dx, dy = float(dims[0]), float(dims[1])
    try:
        hv = np.asarray(mesh.convex_hull.vertices, dtype=np.float64)[:, :2]
        mrr = MultiPoint(hv.tolist()).convex_hull.minimum_rotated_rectangle
        if isinstance(mrr, Polygon) and mrr.area > 1e-9:
            xs, ys = mrr.exterior.coords.xy
            edges = sorted(float(math.hypot(xs[i + 1] - xs[i], ys[i + 1] - ys[i])) for i in range(4))
            short_s, long_s = edges[0], edges[-1]
            return float(mrr.area), short_s, long_s
    except Exception:
        pass
    return dx * dy, min(dx, dy), max(dx, dy)


@dataclass(frozen=True)
class TiltedBaseFace:
    tilt_deg: float
    area_mm2: float
    normal: tuple[float, float, float]


def find_tilted_base_face(
    mesh: trimesh.Trimesh,
    current_contact_mm2: float,
    min_deg: float = 1.0,
    max_deg: float = 15.0,
    *,
    normal_tol_deg: float = 1.5,
    plane_tol_mm: float = 0.25,
) -> TiltedBaseFace | None:
    """Find the largest near-bottom coplanar downward face tilted [min_deg, max_deg] off -Z.

    Clusters candidate triangles by both normal direction and plane offset so disconnected
    parallel faces at different heights are never merged, and requires the cluster to reach
    the lower portion of the part (lowest 5 mm or bottom 25% of part height) and have area
    >= max(10.0, 3.0 * current_contact_mm2).
    """
    if len(mesh.faces) == 0:
        return None
    normals = np.asarray(mesh.face_normals, dtype=np.float64)
    areas = np.asarray(mesh.area_faces, dtype=np.float64)
    valid = np.isfinite(areas) & (areas > 1e-9) & np.all(np.isfinite(normals), axis=1)
    if not np.any(valid):
        return None

    cos_max = math.cos(math.radians(max_deg))
    cos_min = math.cos(math.radians(min_deg))
    neg_nz = -normals[:, 2]
    cand = np.where(valid & (neg_nz >= cos_max - 1e-6) & (neg_nz <= cos_min + 1e-6))[0]
    if len(cand) == 0:
        return None

    zmin = float(mesh.bounds[0][2])
    height = float(mesh.bounds[1][2] - zmin)
    bottom_z_limit = zmin + max(5.0, 0.25 * height)
    origin = np.asarray(mesh.bounds[0], dtype=np.float64)

    c_norm = normals[cand]
    c_area = areas[cand]
    c_ctr = np.asarray(mesh.triangles_center[cand], dtype=np.float64)
    c_zmin = np.asarray(mesh.triangles[cand, :, 2], dtype=np.float64).min(axis=1)
    c_d = np.einsum("ij,ij->i", c_norm, c_ctr - origin)

    # Step 1: fast quantized pre-aggregation by (normal, local plane offset)
    q_n = np.round(c_norm / 0.015).astype(np.int64)
    q_d = np.round(c_d / max(plane_tol_mm, 1e-3)).astype(np.int64)
    bins: dict[tuple[int, int, int, int], list[int]] = {}
    for idx in range(len(cand)):
        key = (int(q_n[idx, 0]), int(q_n[idx, 1]), int(q_n[idx, 2]), int(q_d[idx]))
        bins.setdefault(key, []).append(idx)

    # Summarize each bin: [area, weighted_normal_sum, weighted_ctr_sum, min_z]
    raw_clusters: list[list] = []
    for idxs in bins.values():
        arr = np.asarray(idxs, dtype=np.int64)
        a_sum = float(c_area[arr].sum())
        n_sum = (c_norm[arr] * c_area[arr, None]).sum(axis=0)
        p_sum = (c_ctr[arr] * c_area[arr, None]).sum(axis=0)
        z_lo = float(c_zmin[arr].min())
        raw_clusters.append([a_sum, n_sum, p_sum, z_lo])

    # Sort descending by area and merge bins straddling quantization boundaries
    raw_clusters.sort(key=lambda item: item[0], reverse=True)
    cos_ntol = math.cos(math.radians(normal_tol_deg))
    merged: list[list] = []
    for item in raw_clusters:
        a_b, n_b, p_b, z_b = item
        nb_len = float(np.linalg.norm(n_b))
        if nb_len <= 1e-12:
            continue
        nb_u = n_b / nb_len
        pb_mean = p_b / a_b

        matched = None
        for cl in merged:
            na_u = cl[1] / float(np.linalg.norm(cl[1]))
            if float(np.dot(na_u, nb_u)) < cos_ntol:
                continue
            pa_mean = cl[2] / cl[0]
            # Symmetric perpendicular distance between cluster planes
            if (
                abs(float(np.dot(na_u, pb_mean - pa_mean))) <= plane_tol_mm
                and abs(float(np.dot(nb_u, pa_mean - pb_mean))) <= plane_tol_mm
            ):
                matched = cl
                break
        if matched is not None:
            matched[0] += a_b
            matched[1] = matched[1] + n_b
            matched[2] = matched[2] + p_b
            matched[3] = min(matched[3], z_b)
        else:
            merged.append([a_b, n_b.copy(), p_b.copy(), z_b])

    min_area = max(10.0, 3.0 * float(current_contact_mm2))
    best: TiltedBaseFace | None = None
    for a_tot, n_sum, _, z_lo in merged:
        if a_tot < min_area or z_lo > bottom_z_limit:
            continue
        n_len = float(np.linalg.norm(n_sum))
        if n_len <= 1e-12:
            continue
        nu = n_sum / n_len
        tilt = math.degrees(math.acos(max(-1.0, min(1.0, float(-nu[2])))))
        if not (min_deg <= tilt <= max_deg):
            continue
        if best is None or a_tot > best.area_mm2:
            best = TiltedBaseFace(
                tilt_deg=round(tilt, 2),
                area_mm2=round(a_tot, 1),
                normal=(round(float(nu[0]), 4), round(float(nu[1]), 4), round(float(nu[2]), 4)),
            )
    return best


def _extract_polygons(geom: shapely.Geometry | None) -> list[Polygon]:
    if geom is None or geom.is_empty:
        return []
    if isinstance(geom, Polygon):
        return [geom] if geom.area > 1e-6 else []
    if isinstance(geom, MultiPolygon):
        return [g for g in geom.geoms if g.area > 1e-6]
    if hasattr(geom, "geoms"):
        out: list[Polygon] = []
        for g in geom.geoms:
            out.extend(_extract_polygons(g))
        return out
    return []


def slice_xy_polygon(mesh: trimesh.Trimesh, z: float) -> shapely.Geometry:
    """Exact 2D XY solid cross-section of `mesh` at height `z` (world coordinates)."""
    try:
        sec = mesh.section(plane_origin=[0.0, 0.0, float(z)], plane_normal=[0.0, 0.0, 1.0])
    except Exception:
        return Polygon()
    if sec is None:
        return Polygon()
    try:
        # Project directly onto XY using world coordinates (avoid arbitrary section_to_planar basis flips!)
        polys: list[Polygon] = []
        planar, to_3d = sec.to_2D() if hasattr(sec, "to_2D") else sec.to_planar()
        for poly in section_polygons(planar):
            ext2 = np.asarray(poly.exterior.coords, dtype=np.float64)
            ext3 = trimesh.transformations.transform_points(
                np.c_[ext2, np.zeros(len(ext2))], to_3d
            )[:, :2]
            holes = []
            for ring in poly.interiors:
                r2 = np.asarray(ring.coords, dtype=np.float64)
                r3 = trimesh.transformations.transform_points(
                    np.c_[r2, np.zeros(len(r2))], to_3d
                )[:, :2]
                if len(r3) >= 4:
                    holes.append(r3)
            if len(ext3) >= 4:
                p = Polygon(ext3, holes)
                if not p.is_valid:
                    p = p.buffer(0)
                if not p.is_empty and p.area > 1e-6:
                    polys.append(p)
        return unary_union(polys) if polys else Polygon()
    except Exception:
        return Polygon()


def surface_points(mesh: trimesh.Trimesh, n_points: int = 1200, seed: int = 42) -> np.ndarray:
    """Deterministic area-weighted surface point sample."""
    if len(mesh.faces) == 0:
        return np.asarray(mesh.vertices, dtype=np.float64)
    pts, _ = trimesh.sample.sample_surface(mesh, n_points, seed=seed)
    return np.asarray(pts, dtype=np.float64)


def min_surface_distance(
    m1: trimesh.Trimesh,
    m2: trimesh.Trimesh,
    n_points: int = 1200,
    search_limit_mm: float = 10.0,
) -> float:
    """Exact minimum surface-to-surface gap via manifold3d.Manifold.min_gap (fallback to cKDTree)."""
    man1, ok1, _ = trimesh_to_manifold(m1)
    man2, ok2, _ = trimesh_to_manifold(m2)
    if ok1 and ok2 and man1 is not None and man2 is not None and hasattr(man1, "min_gap"):
        try:
            gap = float(man1.min_gap(man2, float(search_limit_mm)))
            if gap < search_limit_mm - 1e-5:
                return gap
        except Exception:
            pass
    p1 = surface_points(m1, n_points=n_points, seed=41)
    p2 = surface_points(m2, n_points=n_points, seed=42)
    if len(p1) == 0 or len(p2) == 0:
        return float("inf")
    d12, _ = cKDTree(p2).query(p1, k=1)
    d21, _ = cKDTree(p1).query(p2, k=1)
    return float(min(np.min(d12), np.min(d21)))


def aabb_distance(m1: trimesh.Trimesh, m2: trimesh.Trimesh) -> float:
    """Euclidean gap between axis-aligned bounding boxes of two meshes (0.0 if touching/overlapping)."""
    b1_min, b1_max = m1.bounds[0], m1.bounds[1]
    b2_min, b2_max = m2.bounds[0], m2.bounds[1]
    gap = np.maximum(0.0, np.maximum(b1_min - b2_max, b2_min - b1_max))
    return float(np.linalg.norm(gap))


def manifold_to_trimesh(man: m3d.Manifold) -> trimesh.Trimesh:
    """Convert a manifold3d.Manifold back to a trimesh.Trimesh without auto-repair."""
    mm = man.to_mesh()
    verts = np.asarray(mm.vert_properties[:, :3], dtype=np.float64)
    faces = np.asarray(mm.tri_verts, dtype=np.int64)
    return trimesh.Trimesh(vertices=verts, faces=faces, process=False)


def union_meshes(meshes: list[trimesh.Trimesh]) -> trimesh.Trimesh:
    """Boolean union via manifold3d when all meshes are valid manifolds, falling back to concatenate."""
    if len(meshes) == 1:
        return meshes[0]
    mans: list[m3d.Manifold] = []
    for m in meshes:
        man, ok, _ = trimesh_to_manifold(m)
        if not ok or man is None:
            cat = trimesh.util.concatenate(meshes)
            assert isinstance(cat, trimesh.Trimesh)
            return cat
        mans.append(man)
    try:
        combined = mans[0]
        for man in mans[1:]:
            combined = combined + man
        if combined.status() == m3d.Error.NoError and not combined.is_empty():
            tm = manifold_to_trimesh(combined)
            if len(tm.faces) > 0 and tm.is_watertight and tm.volume > 0:
                return tm
    except Exception:
        pass
    cat_fb = trimesh.util.concatenate(meshes)
    assert isinstance(cat_fb, trimesh.Trimesh)
    return cat_fb


def group_touching_objects(
    objects: list[tuple[str, trimesh.Trimesh]],
    *,
    touch_tol_mm: float = 0.5,
) -> list[list[int]]:
    """Partition scene objects into connected components whose pairwise surface distance <= touch_tol_mm."""
    n = len(objects)
    if n == 0:
        return []
    if n == 1:
        return [[0]]
    adj: list[list[int]] = [[] for _ in range(n)]
    search_lim = max(1.0, touch_tol_mm + 0.5)
    boxes = [mesh.bounds for _, mesh in objects]
    if any(box is None for box in boxes):
        raise ValueError("Cannot group objects with empty mesh bounds")
    bounds = np.asarray(boxes, dtype=np.float64)
    limit = touch_tol_mm + 1e-6
    # Squaring tiny gaps can underflow in the scalar norm. Leave those to it.
    axis_limit = max(limit, float(np.finfo(np.float64).tiny) ** 0.5)
    for i in range(n - 1):
        mi = objects[i][1]
        later = bounds[i + 1:]
        gaps = np.maximum(bounds[i, 0] - later[:, 1], later[:, 0] - bounds[i, 1])
        np.maximum(gaps, 0.0, out=gaps)
        # Reject obvious misses one row at a time. Keep the scalar norm for
        # diagonal gaps at the rounding boundary and the original NaN behavior.
        candidates = np.flatnonzero(~(gaps.max(axis=1) > axis_limit))
        for offset in candidates:
            if float(np.linalg.norm(gaps[offset])) > limit:
                continue
            j = i + 1 + int(offset)
            mj = objects[j][1]
            d = min_surface_distance(mi, mj, n_points=800, search_limit_mm=search_lim)
            if d <= touch_tol_mm + 1e-4:
                adj[i].append(j)
                adj[j].append(i)

    visited = [False] * n
    groups: list[list[int]] = []
    for start in range(n):
        if visited[start]:
            continue
        comp: list[int] = []
        stack = [start]
        visited[start] = True
        while stack:
            cur = stack.pop()
            comp.append(cur)
            for nxt in adj[cur]:
                if not visited[nxt]:
                    visited[nxt] = True
                    stack.append(nxt)
        comp.sort()
        groups.append(comp)
    return groups
