"""Exact mesh loading, manifold checks, yaw-invariant bed fit, and 2D slice-stack analysis."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import manifold3d as m3d
import numpy as np
import shapely
import trimesh
from scipy.optimize import minimize_scalar
from scipy.spatial import ConvexHull, cKDTree
from shapely.geometry import MultiPoint, MultiPolygon, Point, Polygon
from shapely.ops import unary_union

MAX_MESH_BYTES = 50 * 1024 * 1024  # 50 MiB safety cap
MAX_MESH_FACES = 500_000  # 500k triangle safety cap


def load_mesh_strict(path: Path) -> trimesh.Trimesh:
    """Load an STL/3MF/OBJ mesh without silent auto-repair, enforcing size and triangle caps."""
    st = path.stat()
    if st.st_size > MAX_MESH_BYTES:
        raise ValueError(f"{path.name} exceeds {MAX_MESH_BYTES // (1024 * 1024)} MiB cap ({st.st_size} bytes)")
    loaded = trimesh.load(str(path), process=False)
    if isinstance(loaded, trimesh.Scene):
        geoms = [g for g in loaded.dump() if isinstance(g, trimesh.Trimesh) and len(g.faces) > 0]
        if not geoms:
            raise ValueError(f"{path.name} contains no mesh geometry")
        mesh = trimesh.util.concatenate(geoms)
    elif isinstance(loaded, trimesh.Trimesh):
        mesh = loaded
    else:
        raise ValueError(f"{path.name} did not load as a mesh ({type(loaded).__name__})")
    if len(mesh.faces) == 0 or len(mesh.vertices) == 0:
        raise ValueError(f"{path.name} has zero faces or vertices")
    if len(mesh.faces) > MAX_MESH_FACES:
        raise ValueError(f"{path.name} exceeds {MAX_MESH_FACES} face cap ({len(mesh.faces)} faces)")
    if not np.all(np.isfinite(mesh.vertices)):
        raise ValueError(f"{path.name} contains non-finite (NaN/Inf) vertices")
    mesh.merge_vertices(merge_tex=False, merge_norm=False)
    return mesh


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
        planar, to_3d = sec.to_2D()
        for poly in planar.polygons_full:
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


@dataclass(frozen=True)
class OverhangRegion:
    kind: str  # "floating" | "cantilever" | "overhang"
    area_mm2: float
    angle_deg: float
    location: tuple[float, float, float]


@dataclass(frozen=True)
class OverhangReport:
    unsupported_area_mm2: float
    bridged_area_mm2: float
    regions: tuple[OverhangRegion, ...]

    @property
    def worst(self) -> OverhangRegion | None:
        return max(self.regions, key=lambda r: r.area_mm2) if self.regions else None


def _is_true_bridge(
    mesh: trimesh.Trimesh,
    comp_faces: np.ndarray,
    max_bridge_mm: float,
    slice_cache: dict[float, shapely.Geometry],
) -> tuple[bool, str]:
    """Verify whether a downward face component is a true two-sided horizontal bridge.

    Returns (is_bridge, classification) where classification is 'bridge', 'floating', 'cantilever', or 'overhang'.
    """
    normals = mesh.face_normals[comp_faces]
    areas = mesh.area_faces[comp_faces]
    total_a = float(areas.sum())
    if total_a <= 1e-9:
        return True, "bridge"

    mean_nz = float((normals[:, 2] * areas).sum() / total_a)
    pts3 = mesh.triangles[comp_faces].reshape(-1, 3)
    pts2 = pts3[:, :2]

    # Minimum rotated rectangle for yaw-invariant span width
    try:
        hull = MultiPoint(pts2.tolist()).convex_hull
        mrr = hull.minimum_rotated_rectangle
        if isinstance(mrr, Polygon) and mrr.area > 1e-9:
            xs, ys = mrr.exterior.coords.xy
            edges = sorted(float(math.hypot(xs[i + 1] - xs[i], ys[i + 1] - ys[i])) for i in range(4))
            short_span = edges[0]
        else:
            spans = pts2.max(axis=0) - pts2.min(axis=0)
            short_span = float(spans.min())
    except Exception:
        spans = pts2.max(axis=0) - pts2.min(axis=0)
        short_span = float(spans.min())
        hull = MultiPoint(pts2.tolist()).convex_hull

    # Non-horizontal slopes (steep overhangs < ~65 deg from vertical) are overhangs, not bridges
    if mean_nz > -0.90:
        return False, "overhang"

    # Build 2D footprint of the ceiling triangles
    tris2 = mesh.triangles[comp_faces][:, :, :2]
    tri_polys = [Polygon(t) for t in tris2]
    comp_xy = unary_union([p.buffer(0) if not p.is_valid else p for p in tri_polys if p.area > 1e-9])
    if comp_xy.is_empty:
        return True, "bridge"

    # Check material directly below this ceiling
    z_ceil = float(pts3[:, 2].min())
    z_below = round(z_ceil - 0.35, 2)
    if z_below not in slice_cache:
        slice_cache[z_below] = slice_xy_polygon(mesh, z_below)
    below = slice_cache[z_below]

    if below.is_empty:
        return False, "floating"

    # Anchor contact = solid just below the ceiling touching the perimeter of the overhang patch
    anchors = comp_xy.buffer(0.45).intersection(below)
    if anchors.is_empty or anchors.area < 1e-4:
        return False, "floating"

    if short_span > max_bridge_mm:
        return False, "cantilever"

    # True two-sided bridge test:
    # The convex hull of anchor support must cover the ceiling footprint itself (>= 85% of area),
    # not merely a single centroid point — this rejects outward mushroom-cap flanges overhanging a central post!
    anchor_hull = anchors.convex_hull.buffer(0.45)
    covered_frac = comp_xy.intersection(anchor_hull).area / max(comp_xy.area, 1e-9)
    if covered_frac >= 0.85:
        return True, "bridge"

    return False, "cantilever"


def analyze_overhangs(
    mesh: trimesh.Trimesh,
    *,
    overhang_deg: float = 46.0,
    first_layers_mm: float = 0.6,
    max_bridge_mm: float = 15.0,
) -> OverhangReport:
    """Measure unsupported overhangs, distinguishing true two-sided bridges from cantilevers and floating roofs."""
    zmin = float(mesh.bounds[0][2])
    z_cut = zmin + first_layers_mm
    # 0.5 deg tolerance so exact 45-deg chamfers pass a 45-deg threshold without false failures
    nz_cut = -math.sin(math.radians(min(89.5, overhang_deg + 0.5)))

    normals = np.asarray(mesh.face_normals, dtype=np.float64)
    areas = np.asarray(mesh.area_faces, dtype=np.float64)
    tri_z = mesh.triangles[:, :, 2]
    tri_z_min = tri_z.min(axis=1)
    tri_z_max = tri_z.max(axis=1)

    steep = (normals[:, 2] < nz_cut) & (tri_z_max > z_cut)
    bad = np.where(steep)[0]
    if len(bad) == 0:
        return OverhangReport(0.0, 0.0, ())

    span_z = np.maximum(tri_z_max - tri_z_min, 1e-6)
    above_frac = np.where(tri_z_min >= z_cut, 1.0, np.clip((tri_z_max - z_cut) / span_z, 0.0, 1.0))

    adj = mesh.face_adjacency
    keep = np.isin(adj, bad).all(axis=1)
    comps = trimesh.graph.connected_components(adj[keep], nodes=bad)

    slice_cache: dict[float, shapely.Geometry] = {}
    unsupported = 0.0
    bridged = 0.0
    regions: list[OverhangRegion] = []

    for comp in comps:
        comp_arr = np.asarray(list(comp), dtype=np.int64)
        w_areas = areas[comp_arr] * above_frac[comp_arr]
        comp_area = float(w_areas.sum())
        if comp_area < 0.05:
            continue
        is_br, kind = _is_true_bridge(mesh, comp_arr, max_bridge_mm, slice_cache)
        if is_br:
            bridged += comp_area
            continue
        unsupported += comp_area
        centers = mesh.triangles_center[comp_arr]
        loc = (centers * w_areas[:, None]).sum(axis=0) / max(comp_area, 1e-9)
        mean_nz = float((normals[comp_arr, 2] * w_areas).sum() / max(comp_area, 1e-9))
        ang = math.degrees(math.asin(min(1.0, max(0.0, -mean_nz))))
        regions.append(
            OverhangRegion(
                kind=kind,
                area_mm2=round(comp_area, 2),
                angle_deg=round(ang, 1),
                location=(round(float(loc[0]), 1), round(float(loc[1]), 1), round(float(loc[2]), 1)),
            )
        )

    return OverhangReport(round(unsupported, 2), round(bridged, 2), tuple(regions))


@dataclass(frozen=True)
class FloatingIsland:
    z_mm: float
    area_mm2: float
    location: tuple[float, float, float]


def find_floating_islands(
    mesh: trimesh.Trimesh,
    *,
    first_layers_mm: float = 0.6,
    max_slices: int = 80,
    min_island_area_mm2: float = 1.0,
) -> list[FloatingIsland]:
    """Detect mid-air local Z-minima via layer-by-layer slice connectivity (Tier-1 gravity check).

    Any slice polygon above the bed that has zero overlap with the slice directly below it
    represents a downward-facing start in mid-air that cannot print without supports.
    """
    zmin, zmax = float(mesh.bounds[0][2]), float(mesh.bounds[1][2])
    span = zmax - zmin
    if span <= first_layers_mm + 0.5:
        return []

    # Uniform slices plus slices just above any horizontal downward-facing surfaces
    n_unif = min(max_slices, max(12, int(math.ceil(span / 1.5))))
    zs_set = set(round(float(z), 2) for z in np.linspace(zmin + 0.08, zmax - 0.08, n_unif))

    down_flat = mesh.face_normals[:, 2] < -0.92
    if np.any(down_flat):
        flat_zs = np.unique(np.round(mesh.triangles[down_flat, :, 2].mean(axis=1), 1))
        for fz in flat_zs:
            if zmin + first_layers_mm < fz < zmax - 0.15:
                zs_set.add(round(float(fz) - 0.25, 2))
                zs_set.add(round(float(fz) + 0.25, 2))

    zs = sorted(z for z in zs_set if zmin + 0.05 <= z <= zmax - 0.05)
    if len(zs) < 2:
        return []

    islands: list[FloatingIsland] = []
    prev_poly = slice_xy_polygon(mesh, zs[0])
    prev_z = zs[0]
    for z in zs[1:]:
        curr_poly = slice_xy_polygon(mesh, z)
        dz = z - prev_z
        if z > zmin + first_layers_mm and not curr_poly.is_empty:
            # Allow generous horizontal growth for legitimate sloped faces (up to ~70 deg)
            # while still catching genuinely disconnected mid-air islands!
            reach = max(0.35, dz * 2.5)
            support_zone = prev_poly.buffer(reach) if not prev_poly.is_empty else Polygon()
            for poly in _extract_polygons(curr_poly):
                if poly.area < min_island_area_mm2:
                    continue
                if support_zone.is_empty or poly.intersection(support_zone).area < 1e-4:
                    c = poly.representative_point()
                    islands.append(
                        FloatingIsland(
                            z_mm=round(z, 2),
                            area_mm2=round(float(poly.area), 2),
                            location=(round(float(c.x), 1), round(float(c.y), 1), round(z, 1)),
                        )
                    )
        prev_poly = curr_poly
        prev_z = z

    # Deduplicate vertically adjacent detections of the same floating feature (report lowest Z start)
    dedup: list[FloatingIsland] = []
    for isl in islands:
        if any(
            math.hypot(isl.location[0] - d.location[0], isl.location[1] - d.location[1]) < 4.0
            and abs(isl.z_mm - d.z_mm) < 4.0
            for d in dedup
        ):
            continue
        dedup.append(isl)
    return dedup


def _poly_mrr_dims(poly: Polygon) -> tuple[float, float]:
    """Return (short_side, long_side) of a polygon's minimum rotated rectangle."""
    try:
        mrr = poly.minimum_rotated_rectangle
        if isinstance(mrr, Polygon) and mrr.area > 1e-9:
            xs, ys = mrr.exterior.coords.xy
            edges = sorted(float(math.hypot(xs[i + 1] - xs[i], ys[i + 1] - ys[i])) for i in range(4))
            return edges[0], edges[-1]
    except Exception:
        pass
    bx0, by0, bx1, by1 = poly.bounds
    dx, dy = float(bx1 - bx0), float(by1 - by0)
    return min(dx, dy), max(dx, dy)


def _max_boundary_dist(frag: Polygon, target: shapely.Geometry) -> float:
    """Maximum Euclidean distance from any exterior vertex of `frag` to `target`."""
    coords = list(frag.exterior.coords)
    if not coords or target.is_empty:
        return 0.0
    return max(float(target.distance(Point(float(x), float(y)))) for x, y in coords)


def analyze_slender_features(
    mesh: trimesh.Trimesh,
    *,
    step_mm: float = 1.0,
    min_neck_area_mm2: float = 15.0,
    max_cantilever_ratio: float = 8.0,
) -> dict[str, object]:
    """Detect fragile narrow Z-loaded necks and slender horizontal cantilevered clips/fingers.

    Check A (narrow Z-loaded neck):
        Tracks isolated 2D cross-sections with area < min_neck_area_mm2 and short_side < 3.5 mm
        across adjacent Z slices, flagging runs that either persist vertically >= 3.0 mm or
        carry a >= 2.0x larger cross-section directly above them.

    Check B (slender horizontal cantilever / snap finger):
        Uses morphological opening on each horizontal slice to isolate open-ended thin
        protrusions (anchored to a substantially larger core at ONE end only, never closed
        frame loops or two-ended internal dividers) with effective width W < 3.5 mm, free
        cantilever reach >= 12.0 mm, and reach / W >= max_cantilever_ratio.
    """
    if len(mesh.faces) == 0 or len(mesh.vertices) == 0:
        return {"necks": [], "cantilevers": [], "slice_count": 0}

    zmin, zmax = float(mesh.bounds[0][2]), float(mesh.bounds[1][2])
    span = zmax - zmin
    if span <= 0.2:
        return {"necks": [], "cantilevers": [], "slice_count": 0}

    # Build <= 60 horizontal slice Z levels: uniform grid + midpoints of thin horizontal slabs
    inset = min(0.15, span * 0.05)
    eff_step = max(float(step_mm), (span - 2.0 * inset) / 48.0)
    n_unif = min(48, max(3, int(math.ceil((span - 2.0 * inset) / max(eff_step, 1e-6))) + 1))
    zs_set: set[float] = {round(float(z), 3) for z in np.linspace(zmin + inset, zmax - inset, n_unif)}

    flat_mask = np.abs(mesh.face_normals[:, 2]) > 0.92
    if np.any(flat_mask):
        flat_zs = np.unique(np.round(mesh.triangles[flat_mask, :, 2].mean(axis=1), 1))
        flat_zs = flat_zs[(flat_zs >= zmin - 0.05) & (flat_zs <= zmax + 0.05)]
        dedup_z: list[float] = []
        for fz in flat_zs:
            if not dedup_z or float(fz) - dedup_z[-1] > 0.3:
                dedup_z.append(float(fz))
        slabs = sorted(
            ((zb - za, 0.5 * (za + zb)) for za, zb in zip(dedup_z, dedup_z[1:]) if zb - za >= 0.8),
            key=lambda item: item[0],
        )
        for slab_h, z_mid in slabs:
            if len(zs_set) >= 60:
                break
            if all(abs(z_mid - ez) > 0.35 * slab_h for ez in zs_set):
                zs_set.add(round(z_mid, 3))

    zs = sorted(z for z in zs_set if zmin + 0.03 <= z <= zmax - 0.03)
    if not zs:
        return {"necks": [], "cantilevers": [], "slice_count": 0}

    slices: list[tuple[float, list[Polygon]]] = [(z, _extract_polygons(slice_xy_polygon(mesh, z))) for z in zs]

    # --- Check A: Narrow Z-loaded necks (delamination risk) -----------------
    active_runs: list[dict] = []
    completed_runs: list[dict] = []

    for idx, (z, polys) in enumerate(slices):
        dz_prev = z - zs[idx - 1] if idx > 0 else 0.0
        small_polys: list[tuple[Polygon, float, float]] = []
        for p in polys:
            area = float(p.area)
            if 0.25 <= area < min_neck_area_mm2:
                short_s, long_s = _poly_mrr_dims(p)
                if short_s < 3.5:
                    small_polys.append((p, short_s, long_s))

        matched_small: set[int] = set()
        next_active: list[dict] = []
        tol_match = max(0.35, dz_prev * 0.6)

        for run in active_runs:
            prev_buf = run["prev_poly"].buffer(tol_match)
            best_j: int | None = None
            best_ov = 0.0
            for j, (sp, _, _) in enumerate(small_polys):
                if j in matched_small:
                    continue
                ov = float(sp.intersection(prev_buf).area)
                if ov > best_ov:
                    best_ov = ov
                    best_j = j

            if best_j is not None and best_ov > 1e-4:
                matched_small.add(best_j)
                sp, short_s, long_s = small_polys[best_j]
                area = float(sp.area)
                c = sp.representative_point()
                run["idx_last"] = idx
                run["z_last"] = z
                run["prev_poly"] = sp
                run["n_slices"] += 1
                if area < run["min_area"] - 1e-3:
                    run["min_area"] = area
                    run["min_short"] = short_s
                    run["min_long"] = long_s
                    run["min_locs"] = [(float(c.x), float(c.y), z)]
                elif abs(area - run["min_area"]) <= 0.05 * max(run["min_area"], 1.0):
                    run["min_locs"].append((float(c.x), float(c.y), z))
                next_active.append(run)
            else:
                # Run ended at previous slice; check if it supports a >= 2.0x larger cross-section directly above
                above_buf = run["prev_poly"].buffer(max(0.35, dz_prev * 0.8))
                above_area = sum(float(ap.area) for ap in polys if ap.intersection(above_buf).area > 1e-4)
                if above_area >= 2.0 * run["min_area"] and above_area >= min_neck_area_mm2:
                    run["carried_above"] = True
                    run["above_area"] = above_area
                completed_runs.append(run)

        for j, (sp, short_s, long_s) in enumerate(small_polys):
            if j in matched_small:
                continue
            area = float(sp.area)
            c = sp.representative_point()
            next_active.append(
                {
                    "idx_first": idx,
                    "idx_last": idx,
                    "z_first": z,
                    "z_last": z,
                    "prev_poly": sp,
                    "n_slices": 1,
                    "min_area": area,
                    "min_short": short_s,
                    "min_long": long_s,
                    "min_locs": [(float(c.x), float(c.y), z)],
                    "carried_above": False,
                    "above_area": 0.0,
                }
            )
        active_runs = next_active

    completed_runs.extend(active_runs)

    necks: list[dict[str, object]] = []
    for run in completed_runs:
        i0, i1 = int(run["idx_first"]), int(run["idx_last"])
        dz_lo = min(eff_step, zs[i0] - zs[i0 - 1]) if i0 > 0 else min(eff_step, 2.0 * (zs[i0] - zmin))
        dz_hi = min(eff_step, zs[i1 + 1] - zs[i1]) if i1 < len(zs) - 1 else min(eff_step, 2.0 * (zmax - zs[i1]))
        height_mm = float(run["z_last"] - run["z_first"]) + 0.5 * (dz_lo + dz_hi)
        # On tall parts (> 145 mm) where eff_step > 3.0 mm, refine a single-slice hit locally
        # so a short chamfer/cone apex never inflates to >= 3.0 mm from coarse uniform spacing.
        if int(run["n_slices"]) == 1 and height_mm >= 3.0 and eff_step > 2.5:
            z0 = float(run["z_first"])
            ref_buf = run["prev_poly"].buffer(1.0)
            z_lo_hit = z0
            z_hi_hit = z0
            for direction in (-1.0, 1.0):
                for step_k in (1.3, 2.6):
                    zt = z0 + direction * step_k
                    if not (zmin + 0.03 <= zt <= zmax - 0.03):
                        break
                    hit_local = False
                    for p in _extract_polygons(slice_xy_polygon(mesh, zt)):
                        if 0.25 <= float(p.area) < min_neck_area_mm2 and _poly_mrr_dims(p)[0] < 3.5:
                            if p.intersection(ref_buf).area > 1e-4:
                                hit_local = True
                                break
                    if not hit_local:
                        break
                    if direction < 0:
                        z_lo_hit = zt
                    else:
                        z_hi_hit = zt
            height_mm = (z_hi_hit - z_lo_hit) + 1.3
        # Guard against single grazing slice on a small bottom chamfer
        carries = bool(run["carried_above"]) and (height_mm >= 1.0 or float(run["z_first"]) > zmin + 0.35)
        if height_mm >= 3.0 or carries:
            locs = run["min_locs"]
            loc = locs[len(locs) // 2]
            necks.append(
                {
                    "kind": "neck",
                    "area_mm2": round(float(run["min_area"]), 2),
                    "short_side_mm": round(float(run["min_short"]), 2),
                    "long_side_mm": round(float(run["min_long"]), 2),
                    "height_mm": round(height_mm, 2),
                    "carries_mass_above": carries,
                    "above_area_mm2": round(float(run["above_area"]), 2) if carries else None,
                    "location": (round(loc[0], 1), round(loc[1], 1), round(loc[2], 1)),
                }
            )

    necks.sort(key=lambda item: float(item["area_mm2"]))  # type: ignore[arg-type]

    # --- Check B: Slender horizontal cantilevers / snap fingers -------------
    raw_cants: list[dict[str, object]] = []
    prev_union: shapely.Geometry = Polygon()
    # Precompute a wide-base support envelope (regions backed by thick >= 6 mm structural flanges
    # on another slice, e.g. L-bezel walls welded along their full bottom edge to a wide front flange).
    wide_flange_polys: list[shapely.Geometry] = []
    for _, s_polys in slices:
        for sp in s_polys:
            w_eroded = sp.buffer(-3.0)
            if not w_eroded.is_empty:
                wide_flange_polys.append(w_eroded.buffer(3.0))
    wide_flange_union: shapely.Geometry = unary_union(wide_flange_polys) if wide_flange_polys else Polygon()

    for idx, (z, polys) in enumerate(slices):
        for poly in polys:
            found_in_poly = False
            # Path B1: open-ended thin protrusion anchored to a larger core in the same slice.
            # Restrict to genuine flexible clip widths (0.8..2.6 mm) to avoid flagging chamfer/bevel
            # opening slivers (< 0.8 mm) or thick structural enclosure/bezel walls (>= 2.8 mm).
            r_open, max_w = 1.35, 2.65
            eroded = poly.buffer(-r_open)
            if not eroded.is_empty:
                core = eroded.buffer(r_open)
                if not core.is_empty:
                    core_polys = _extract_polygons(core)
                    diff = poly.difference(core.buffer(1e-3))
                    for frag in _extract_polygons(diff):
                        if len(frag.interiors) > 0:
                            continue
                        _, long_s = _poly_mrr_dims(frag)
                        if long_s < 12.0:
                            continue
                        eff_w = float(frag.area) / max(long_s, 1e-6)
                        if eff_w < 0.8 or eff_w >= max_w:
                            continue
                        frag_buf = frag.buffer(0.35)
                        contact = frag_buf.intersection(core)
                        if contact.is_empty:
                            continue
                        # Merge sub-0.5 mm root speckles while keeping two-ended dividers distinct
                        c_polys = _extract_polygons(contact.buffer(0.25))
                        if len(c_polys) != 1:
                            continue
                        # Reject chamfer/bevel skin slivers that hug the side of `core` rather than
                        # projecting outward from a narrow root.
                        _, contact_long = _poly_mrr_dims(c_polys[0])
                        if contact_long > max(4.5, 2.5 * eff_w):
                            continue
                        # Reject tiny corner-junction disks (e.g. uniform L-bracket corner)
                        anchor_area = sum(float(cp.area) for cp in core_polys if cp.intersects(frag_buf))
                        if anchor_area < max(20.0, float(frag.area)):
                            continue
                        # Reject flanged vertical frame/bezel walls welded along their length to a wide flange
                        if not wide_flange_union.is_empty:
                            backed = float(frag.intersection(wide_flange_union).area) / max(float(frag.area), 1e-6)
                            if backed > 0.65:
                                continue
                        # Measure true perpendicular reach away from `core` (not chord along a bevel skin)
                        reach = _max_boundary_dist(frag, core)
                        ratio = reach / max(eff_w, 1e-6)
                        if reach >= 12.0 and ratio >= max_cantilever_ratio:
                            c = frag.representative_point()
                            raw_cants.append(
                                {
                                    "kind": "cantilever",
                                    "length_mm": round(reach, 2),
                                    "width_mm": round(eff_w, 2),
                                    "ratio": round(ratio, 2),
                                    "location": (round(float(c.x), 1), round(float(c.y), 1), round(z, 1)),
                                }
                            )
                            found_in_poly = True

            # Path B2: isolated thin strip overhanging previous slice on one end (diving-board clip)
            if not found_in_poly and idx > 0 and z > zmin + 0.5 and len(poly.interiors) == 0 and not prev_union.is_empty:
                _, long_s = _poly_mrr_dims(poly)
                if long_s >= 12.0 and 0.8 <= (float(poly.area) / max(long_s, 1e-6)) < 2.65:
                    overhang = poly.difference(prev_union.buffer(0.1))
                    for frag in _extract_polygons(overhang):
                        if len(frag.interiors) > 0:
                            continue
                        _, fl = _poly_mrr_dims(frag)
                        if fl < 12.0:
                            continue
                        eff_w = float(frag.area) / max(fl, 1e-6)
                        if eff_w < 0.8 or eff_w >= 2.65:
                            continue
                        contact = frag.buffer(0.35).intersection(prev_union)
                        if contact.is_empty:
                            continue
                        c_polys = _extract_polygons(contact.buffer(0.25))
                        if len(c_polys) != 1:
                            continue
                        _, contact_long = _poly_mrr_dims(c_polys[0])
                        if contact_long > max(4.5, 2.5 * eff_w):
                            continue
                        reach = _max_boundary_dist(frag, prev_union)
                        ratio = reach / max(eff_w, 1e-6)
                        if reach >= 12.0 and ratio >= max_cantilever_ratio:
                            c = frag.representative_point()
                            raw_cants.append(
                                {
                                    "kind": "cantilever",
                                    "length_mm": round(reach, 2),
                                    "width_mm": round(eff_w, 2),
                                    "ratio": round(ratio, 2),
                                    "location": (round(float(c.x), 1), round(float(c.y), 1), round(z, 1)),
                                }
                            )

        prev_union = unary_union(polys) if polys else Polygon()

    # Group vertically stacked detections of the same cantilevered clip (same XY footprint)
    # and report each clip's representative median slice so a single bottom-chamfer grazing slice
    # never skews width/ratio or creates spurious duplicates along a tall tab.
    clusters: list[list[dict[str, object]]] = []
    for cand in raw_cants:
        cx, cy, _ = cand["location"]  # type: ignore[misc]
        xy_merge = max(6.0, 0.5 * float(cand["length_mm"]))  # type: ignore[arg-type]
        placed = False
        for cl in clusters:
            ref = cl[0]
            rx, ry, _ = ref["location"]  # type: ignore[misc]
            if math.hypot(cx - rx, cy - ry) < xy_merge:
                cl.append(cand)
                placed = True
                break
        if not placed:
            clusters.append([cand])

    cantilevers: list[dict[str, object]] = []
    for cl in clusters:
        # Ignore isolated single-slice bottom/top chamfer grazing slivers within 0.35 mm of Z bounds
        if len(cl) == 1:
            cz = float(cl[0]["location"][2])  # type: ignore[index]
            if cz < zmin + 0.35 or cz > zmax - 0.35:
                continue
        cl_sorted = sorted(cl, key=lambda item: float(item["ratio"]))  # type: ignore[arg-type]
        cantilevers.append(cl_sorted[len(cl_sorted) // 2])
    cantilevers.sort(key=lambda item: float(item["ratio"]), reverse=True)  # type: ignore[arg-type]

    return {
        "necks": necks,
        "cantilevers": cantilevers,
        "slice_count": len(zs),
    }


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
