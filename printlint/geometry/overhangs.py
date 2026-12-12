"""Overhang, bridge, floating-island, and slender-feature slice-stack analysis."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
import shapely
import trimesh
from shapely.geometry import MultiPoint, Point, Polygon
from shapely.ops import unary_union

from .mesh import _extract_polygons, fits_rect_any_yaw, min_footprint_rect, slice_xy_polygon

BED_TOL_MM = 0.05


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
            ((zb - za, 0.5 * (za + zb)) for za, zb in zip(dedup_z, dedup_z[1:], strict=False) if zb - za >= 0.8),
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
        cand_loc = cand["location"]
        assert isinstance(cand_loc, tuple)
        cx, cy = float(cand_loc[0]), float(cand_loc[1])
        xy_merge = max(6.0, 0.5 * float(cand["length_mm"]))  # type: ignore[arg-type]
        placed = False
        for cl in clusters:
            ref = cl[0]
            ref_loc = ref["location"]
            assert isinstance(ref_loc, tuple)
            rx, ry = float(ref_loc[0]), float(ref_loc[1])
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
class PrintOrientation:
    normal: tuple[float, float, float]
    tilt_from_current_deg: float
    bed_contact_mm2: float
    unsupported_overhang_mm2: float
    improves_current: bool
    # Ready-to-apply pose: `transform` (4x4, row-major) = rotate `normal` onto -Z, then translate so the part
    # sits on Z=0 with its XY bounding-box centre unchanged. `rotation_matrix` is the 3x3 rotation alone.
    transform: tuple[tuple[float, ...], ...] = ()
    rotation_matrix: tuple[tuple[float, ...], ...] = ()
    quaternion_wxyz: tuple[float, float, float, float] = (1.0, 0.0, 0.0, 0.0)
    # Static-frame (extrinsic) X, then Y, then Z degrees: R = Rz @ Ry @ Rx (trimesh "sxyz", scipy "xyz").
    euler_xyz_deg: tuple[float, float, float] = (0.0, 0.0, 0.0)
    translation_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)

    def pose_dict(self) -> dict[str, object]:
        """JSON-friendly pose fields shared by `inspect` and `orient`."""
        return {
            "transform": [list(r) for r in self.transform],
            "rotation_matrix": [list(r) for r in self.rotation_matrix],
            "quaternion_wxyz": list(self.quaternion_wxyz),
            "euler_xyz_deg": list(self.euler_xyz_deg),
            "translation_mm": list(self.translation_mm),
        }


def _clean(v: float, nd: int) -> float:
    return round(float(v), nd) + 0.0  # +0.0 folds -0.0


def _pose_fields(rmat: np.ndarray, base_verts: np.ndarray, *, exact: bool = False) -> dict[str, object]:
    """4x4 bed-placement transform, quaternion and extrinsic XYZ Euler angles for rotation `rmat`."""
    rot_verts = base_verts @ rmat.T
    lo0, hi0 = base_verts.min(axis=0), base_verts.max(axis=0)
    lo1, hi1 = rot_verts.min(axis=0), rot_verts.max(axis=0)
    t = np.array(
        [0.5 * (lo0[0] + hi0[0]) - 0.5 * (lo1[0] + hi1[0]), 0.5 * (lo0[1] + hi0[1]) - 0.5 * (lo1[1] + hi1[1]), -lo1[2]]
    )
    m4 = np.eye(4)
    m4[:3, :3] = rmat
    m4[:3, 3] = t
    q = trimesh.transformations.quaternion_from_matrix(m4)
    if q[0] < 0.0:
        q = -q
    eul = trimesh.transformations.euler_from_matrix(m4, "sxyz")
    transform = tuple(tuple(float(v) if exact else _clean(v, 6) for v in row) for row in m4)
    return {
        "transform": transform,
        "rotation_matrix": tuple(row[:3] for row in transform[:3]),
        "quaternion_wxyz": tuple(_clean(v, 6) for v in q),
        "euler_xyz_deg": tuple(_clean(math.degrees(a), 3) for a in eul),
        "translation_mm": tuple(float(v) if exact else _clean(v, 4) for v in t),
    }


def _rotation_to_neg_z(normal: np.ndarray) -> np.ndarray:
    """Return a 3x3 proper rotation matrix aligning unit `normal` to (0, 0, -1)."""
    target = np.array([0.0, 0.0, -1.0], dtype=np.float64)
    dot = float(np.clip(np.dot(normal, target), -1.0, 1.0))
    if dot > 1.0 - 1e-8:
        return np.eye(3, dtype=np.float64)
    if dot < -1.0 + 1e-8:
        return np.diag([1.0, -1.0, -1.0]).astype(np.float64)
    v = np.cross(normal, target)
    vx, vy, vz = float(v[0]), float(v[1]), float(v[2])
    k_mat = np.array(
        [
            [0.0, -vz, vy],
            [vz, 0.0, -vx],
            [-vy, vx, 0.0],
        ],
        dtype=np.float64,
    )
    return np.eye(3, dtype=np.float64) + k_mat + (k_mat @ k_mat) / (1.0 + dot)


def _candidate_downward_normals(mesh: trimesh.Trimesh, max_candidates: int = 8) -> list[np.ndarray]:
    """Extract up to `max_candidates` deduplicated downward face normals (current -Z, 6 cardinals, top planar clusters)."""
    cos_dedup = math.cos(math.radians(5.0))
    candidates: list[np.ndarray] = []

    def _try_add(vec: np.ndarray) -> bool:
        if len(candidates) >= max_candidates:
            return False
        norm = float(np.linalg.norm(vec))
        if not math.isfinite(norm) or norm <= 1e-12:
            return False
        u = vec / norm
        if any(float(np.dot(u, c)) >= cos_dedup for c in candidates):
            return False
        candidates.append(u)
        return True

    for card in (
        (0.0, 0.0, -1.0),
        (0.0, 0.0, 1.0),
        (1.0, 0.0, 0.0),
        (-1.0, 0.0, 0.0),
        (0.0, 1.0, 0.0),
        (0.0, -1.0, 0.0),
    ):
        _try_add(np.array(card, dtype=np.float64))

    if len(candidates) >= max_candidates or len(mesh.faces) == 0:
        return candidates

    normals = np.asarray(mesh.face_normals, dtype=np.float64)
    areas = np.asarray(mesh.area_faces, dtype=np.float64)
    valid = np.isfinite(areas) & (areas > 1e-9) & np.all(np.isfinite(normals), axis=1)
    if not np.any(valid):
        return candidates

    v_norm = normals[valid]
    v_area = areas[valid]
    q_n = np.round(v_norm / 0.03).astype(np.int64)
    uniq_q, inv = np.unique(q_n, axis=0, return_inverse=True)
    n_bins = len(uniq_q)
    bin_areas = np.bincount(inv, weights=v_area, minlength=n_bins)
    bin_nx = np.bincount(inv, weights=v_norm[:, 0] * v_area, minlength=n_bins)
    bin_ny = np.bincount(inv, weights=v_norm[:, 1] * v_area, minlength=n_bins)
    bin_nz = np.bincount(inv, weights=v_norm[:, 2] * v_area, minlength=n_bins)

    order = np.argsort(bin_areas)[::-1][:64]
    clusters: list[list[object]] = []
    for bi in order:
        a_b = float(bin_areas[bi])
        if a_b <= 1e-9:
            continue
        n_b = np.array([float(bin_nx[bi]), float(bin_ny[bi]), float(bin_nz[bi])], dtype=np.float64)
        n_len = float(np.linalg.norm(n_b))
        if n_len <= 1e-12:
            continue
        nb_u = n_b / n_len
        merged_hit = False
        for cl in clusters:
            cl_n = cl[1]
            assert isinstance(cl_n, np.ndarray)
            na_u = cl_n / float(np.linalg.norm(cl_n))
            if float(np.dot(na_u, nb_u)) >= cos_dedup:
                cl[0] = float(cl[0]) + a_b  # type: ignore[arg-type]
                cl[1] = cl_n + n_b
                merged_hit = True
                break
        if not merged_hit:
            clusters.append([a_b, n_b])

    clusters.sort(key=lambda item: float(item[0]), reverse=True)  # type: ignore[arg-type]
    for _, n_sum in clusters:
        assert isinstance(n_sum, np.ndarray)
        _try_add(n_sum)
        if len(candidates) >= max_candidates:
            break
    return candidates


def _bed_yaw(mesh: trimesh.Trimesh, usable_bed_mm: tuple[float, float, float]) -> float | None:
    """Return the signed yaw in radians, including the axis swap allowed by P002."""
    width, depth, height = usable_bed_mm
    if mesh.extents[2] > height + 1e-6 or max(mesh.extents[:2]) > math.hypot(width + 1e-6, depth + 1e-6):
        return None
    if mesh.extents[0] <= width and mesh.extents[1] <= depth:
        return 0.0
    fits, degrees = fits_rect_any_yaw(mesh, width, depth)
    if not fits:
        return None
    yaw = -math.radians(degrees)
    cosine, sine = math.cos(yaw), math.sin(yaw)
    rotated = mesh.vertices[:, :2] @ np.array([[cosine, sine], [-sine, cosine]])
    span = np.ptp(rotated, axis=0)
    return yaw if span[0] <= width + 1e-6 and span[1] <= depth + 1e-6 else yaw + math.pi / 2


def _bed_contact(mesh: trimesh.Trimesh) -> float:
    down = (mesh.face_normals[:, 2] < -0.99) & (mesh.triangles[:, :, 2].max(axis=1) < mesh.bounds[0, 2] + 0.15)
    return float(mesh.area_faces[down].sum())


def minimum_bed_contact(footprint_mm2: float) -> float:
    return 50.0 if footprint_mm2 >= 100.0 else max(4.0, 0.4 * footprint_mm2)


def _adequate_contact(mesh: trimesh.Trimesh, contact: float) -> bool:
    """P003's hard contact requirement, using this pose's footprint, not the original's."""
    if contact >= 50.0:
        return True
    area, _, _ = min_footprint_rect(mesh)
    return contact >= minimum_bed_contact(area)


def _groups_seated(groups: list[trimesh.Trimesh], rotation: np.ndarray, floor: float) -> bool:
    for group in groups:
        moved = trimesh.Trimesh(vertices=group.vertices @ rotation.T, faces=group.faces, process=False)
        if abs(moved.bounds[0, 2] - floor) > BED_TOL_MM or not _adequate_contact(moved, _bed_contact(moved)):
            return False
    return True


def suggest_print_orientations(
    mesh: trimesh.Trimesh,
    *,
    overhang_deg: float = 46.0,
    first_layers_mm: float = 0.6,
    max_bridge_mm: float = 15.0,
    top_k: int = 3,
    current_overhang_mm2: float | None = None,
    usable_bed_mm: tuple[float, float, float] | None = None,
    groups: list[trimesh.Trimesh] | None = None,
) -> list[PrintOrientation]:
    """Rank by overhang and contact. With a usable bed, omit poses failing P002 or hard P003, even from top_k."""
    if len(mesh.faces) == 0 or len(mesh.vertices) == 0 or top_k <= 0:
        return []
    _, ranked = _rank_orientations(
        mesh,
        overhang_deg=overhang_deg,
        first_layers_mm=first_layers_mm,
        max_bridge_mm=max_bridge_mm,
        current_overhang_mm2=current_overhang_mm2,
        usable_bed_mm=usable_bed_mm,
        groups=groups or [],
    )
    return ranked[:top_k]


def _rank_orientations(
    mesh: trimesh.Trimesh,
    *,
    overhang_deg: float,
    first_layers_mm: float,
    max_bridge_mm: float,
    usable_bed_mm: tuple[float, float, float] | None,
    groups: list[trimesh.Trimesh],
    current_overhang_mm2: float | None = None,
) -> tuple[PrintOrientation, list[PrintOrientation]]:
    """Keep the original for explicit seating, separate from the viable suggestions."""
    candidates = _candidate_downward_normals(mesh, max_candidates=8)

    base_verts = np.asarray(mesh.vertices, dtype=np.float64)
    faces = mesh.faces
    target_down = np.array([0.0, 0.0, -1.0], dtype=np.float64)

    evaluated: list[tuple[np.ndarray, float, float, float, np.ndarray]] = []
    base_viable = True
    for n in candidates:
        dot = float(np.clip(np.dot(n, target_down), -1.0, 1.0))
        tilt_deg = math.degrees(math.acos(dot))
        is_current = dot > 1.0 - 1e-8
        if is_current:
            rmat = np.eye(3, dtype=np.float64)
            rot_mesh = mesh
        else:
            rmat = _rotation_to_neg_z(n)
            rot_verts = base_verts @ rmat.T
            rot_mesh = trimesh.Trimesh(vertices=rot_verts, faces=faces, process=False)

        contact = _bed_contact(rot_mesh)
        if usable_bed_mm is not None:
            yaw = _bed_yaw(rot_mesh, usable_bed_mm)
            viable = yaw is not None and (
                _groups_seated(groups, rmat, rot_mesh.bounds[0, 2]) if groups else _adequate_contact(rot_mesh, contact)
            )
            if is_current:
                base_viable = viable
            elif not viable:
                continue
            if yaw:
                rmat = trimesh.transformations.rotation_matrix(yaw, [0, 0, 1])[:3, :3] @ rmat

        if is_current and current_overhang_mm2 is not None:
            oh_area = float(current_overhang_mm2)
        else:
            oh_rep = analyze_overhangs(
                rot_mesh,
                overhang_deg=overhang_deg,
                first_layers_mm=first_layers_mm,
                max_bridge_mm=max_bridge_mm,
            )
            oh_area = float(oh_rep.unsupported_area_mm2)
        evaluated.append((n, tilt_deg, contact, oh_area, rmat))

    _, _, base_contact, base_oh, _ = evaluated[0]
    viable_poses = evaluated if base_viable else evaluated[1:]
    min_oh = min((item[3] for item in viable_poses), default=0.0)

    results: list[PrintOrientation] = []
    for n, tilt_deg, contact, oh, rmat in evaluated:
        if tilt_deg < 1e-6:
            improves = False
        else:
            improves_oh = (base_oh - oh) >= 10.0 - 1e-6
            improves_contact = (
                oh <= base_oh + 2.0 + 1e-6
                and (contact - base_contact) >= 20.0 - 1e-6
                and contact >= base_contact * 1.2 - 1e-6
            )
            improves = not base_viable or improves_oh or improves_contact

        nu_tuple = (
            round(float(n[0]), 4) + 0.0,
            round(float(n[1]), 4) + 0.0,
            round(float(n[2]), 4) + 0.0,
        )
        results.append(
            PrintOrientation(
                normal=nu_tuple,
                tilt_from_current_deg=round(tilt_deg, 1),
                bed_contact_mm2=round(contact, 1),
                unsupported_overhang_mm2=round(oh, 2),
                improves_current=improves,
                **_pose_fields(rmat, base_verts, exact=usable_bed_mm is not None),  # type: ignore[arg-type]
            )
        )

    def _rank_key(po: PrintOrientation) -> tuple[int, float, float, float]:
        delta = max(0.0, po.unsupported_overhang_mm2 - min_oh)
        band = 0 if delta <= 2.0 else int(math.ceil((delta - 2.0) / 2.0))
        return (band, -po.bed_contact_mm2, po.unsupported_overhang_mm2, po.tilt_from_current_deg)

    current = results[0]
    if not base_viable:
        results.pop(0)
    results.sort(key=_rank_key)
    return current, results
