"""Task-specific geometric probes, declared in the brief: [[probes]] type = "..."."""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
from decimal import Context as DecimalContext
from decimal import Decimal, localcontext
from fractions import Fraction
from functools import lru_cache, total_ordering, wraps
from itertools import chain
from pathlib import Path

import manifold3d as m3d
import numpy as np
import shapely
import trimesh
from shapely.geometry import MultiPoint, Point, Polygon

from .assembly_motion import MAX_MOTION_FACES, Motion, measure_motion
from .geometry import MAX_MESH_FACES, count_degenerate_faces, load_mesh_strict, min_surface_distance, trimesh_to_manifold
from .geometry._spatial import section_polygons
from .plain import plural
from .rules import BED_TOL_MM, Context, Finding, _gap_tolerance, placed_instances
from .spec import (
    DEFAULT_CAVITY_TOL_MM,
    DEFAULT_CLEARANCE_MAX_MM,
    MAX_MOTION_PROBES,
    MAX_SWEEP_STEPS,
    MESH_SUFFIXES,
    Probe,
    SpecError,
    validate_probe,
)

ProbeFn = Callable[[Context, Probe, trimesh.Trimesh, str], Iterator[Finding]]
PROBES: dict[str, Callable[[Context, Probe, str], Iterator[Finding]]] = {}


def probe(name: str) -> Callable[[ProbeFn], ProbeFn]:
    """Adapt a probe of one printed part to the shared brief dispatcher."""
    def deco(fn: ProbeFn) -> ProbeFn:
        @wraps(fn)
        def run(ctx: Context, pr: Probe, where: str) -> Iterator[Finding]:
            yield from _part_probe(ctx, pr, where, fn)

        PROBES[name] = run
        return fn

    return deco


# --- Slab-aware hole & recess detection ------------------------------------


def _slab_heights(mesh: trimesh.Trimesh, axis: int, n_unif: int = 12) -> list[float]:
    """Build slice heights along `axis` that hit BOTH full-thickness plates and local flanges/walls."""
    lo, hi = float(mesh.bounds[0][axis]), float(mesh.bounds[1][axis])
    span = hi - lo
    if span < 0.8:
        return []
    hs: set[float] = set()
    # Uniform slices across the span
    inset = min(0.3, span * 0.15)
    for h in np.linspace(inset, span - inset, n_unif):
        hs.add(round(float(h), 3))

    # Detect flat faces perpendicular to `axis` (flanges, bosses, mounting walls)
    n_abs = np.abs(mesh.face_normals[:, axis])
    flat = n_abs > 0.92
    if np.any(flat):
        coords = np.unique(np.round(mesh.triangles[flat, :, axis].mean(axis=1) - lo, 2))
        coords = coords[(coords >= 0.0) & (coords <= span)]
        # Deduplicate plateaus within 0.3 mm
        dedup: list[float] = []
        for c in coords:
            if not dedup or c - dedup[-1] > 0.3:
                dedup.append(float(c))
        for a, b in zip(dedup, dedup[1:], strict=False):
            if b - a >= 1.2:
                hs.add(round(a + (b - a) * 0.33, 3))
                hs.add(round(a + (b - a) * 0.67, 3))
    return sorted(h for h in hs if 0.08 <= h <= span - 0.08)


def _holes_along_axis(mesh: trimesh.Trimesh, axis: int) -> list[tuple[float, float, float, float, float]]:
    """Find clear through-holes along `axis` (including holes through local flanges/walls).

    Returns list of (u, v, min_clear_dia, z_start, z_end) in local section coordinates.
    """
    normal = np.zeros(3)
    normal[axis] = 1.0
    heights = _slab_heights(mesh, axis)
    if len(heights) < 2:
        return []
    origin = mesh.bounds[0].copy()
    sections = mesh.section_multiplane(plane_origin=origin, plane_normal=normal, heights=heights)
    slices = [section_polygons(section) if section is not None else [] for section in sections]

    # Track hole candidates per (u, v) cluster: [u, v, min_d, h_list]
    found: list[list] = []
    for h, polygons in zip(heights, slices, strict=True):
        for poly in polygons:
            for ring in poly.interiors:
                hole = Polygon(ring)
                if hole.area < 0.8:
                    continue
                d = 2.0 * float(shapely.maximum_inscribed_circle(hole).length)
                c = hole.centroid
                for item in found:
                    if abs(item[0] - c.x) < 0.6 and abs(item[1] - c.y) < 0.6:
                        item[2] = min(item[2], d)
                        item[3].append(h)
                        break
                else:
                    found.append([float(c.x), float(c.y), d, [h]])

    # Verify each candidate is a real clear bore (not blocked by solid at any level along its open axis)
    out: list[tuple[float, float, float, float, float]] = []
    for u, v, min_d, hs in found:
        if len(hs) < 2:
            continue
        # Must not be blocked by solid at any other slice along the axis (true line-of-sight through hole)
        pt = Point(u, v)
        blocked = False
        for polygons in slices:
            for poly in polygons:
                if Polygon(poly.exterior).contains(pt):
                    in_hole = any(Polygon(ring).contains(pt) for ring in poly.interiors)
                    if not in_hole:
                        blocked = True
                        break
            if blocked:
                break
        if not blocked:
            out.append((u, v, min_d, min(hs), max(hs)))
    return out


def _profile(mesh: trimesh.Trimesh, axis: int, u: float, v: float, step: float = 0.25) -> list[float]:
    """Clear diameter of the hole through (u, v) at each height along `axis` (0 = solid, inf = open)."""
    normal = np.zeros(3)
    normal[axis] = 1.0
    span = float(mesh.bounds[1][axis] - mesh.bounds[0][axis])
    heights = np.arange(0.1, span - 0.05, step)
    secs = mesh.section_multiplane(plane_origin=mesh.bounds[0].copy(), plane_normal=normal, heights=heights)
    pt, out = Point(u, v), []
    for sec in secs:
        d = float("inf")
        if sec is not None:
            for poly in section_polygons(sec):
                if Polygon(poly.exterior).contains(pt):
                    d = 0.0
                    for ring in poly.interiors:
                        hole = Polygon(ring)
                        if hole.contains(pt):
                            d = 2.0 * float(shapely.maximum_inscribed_circle(hole).length)
                            break
                    break
        out.append(d)
    return out


def _recess_depth_side(profile: list[float], dia: float, step: float = 0.25) -> tuple[float, float]:
    """Return (depth_from_low_face, depth_from_high_face) where the hole is at least `dia` wide, skipping exterior air only."""
    def run(xs: list[float]) -> float:
        i = 0
        while i < len(xs) and math.isinf(xs[i]):
            i += 1
        n = 0
        while i < len(xs) and not math.isinf(xs[i]) and xs[i] >= dia:
            n += 1
            i += 1
        return n * step

    return run(profile), run(profile[::-1])


def _match_rect_quad(
    holes: list[tuple[float, float, float, float, float]],
    px: float,
    py: float,
    tol: float,
) -> list[tuple[float, float, float, float, float]] | None:
    """Yaw-invariant O(N^2) spatial lookup for a 4-hole rectangular pattern (works at any rotation angle)."""
    n = len(holes)
    if n < 4:
        return None
    pts = np.array([(h[0], h[1]) for h in holes], dtype=np.float64)

    def find_near(tu: float, tv: float, used: set[int]) -> int | None:
        dists = np.hypot(pts[:, 0] - tu, pts[:, 1] - tv)
        best_i = int(np.argmin(dists))
        if best_i not in used and dists[best_i] <= tol * 1.42:
            return best_i
        return None

    for i in range(n):
        p0 = pts[i]
        for j in range(i + 1, n):
            vec = pts[j] - p0
            dist = float(np.hypot(vec[0], vec[1]))
            for a, b in ((px, py), (py, px)):
                if abs(dist - a) > tol:
                    continue
                ux, uy = vec[0] / max(dist, 1e-9), vec[1] / max(dist, 1e-9)
                for sign in (1.0, -1.0):
                    # Orthogonal edge vector of length b
                    ox, oy = -uy * b * sign, ux * b * sign
                    k = find_near(p0[0] + ox, p0[1] + oy, {i, j})
                    if k is None:
                        continue
                    m_idx = find_near(pts[j, 0] + ox, pts[j, 1] + oy, {i, j, k})
                    if m_idx is not None:
                        return [holes[i], holes[j], holes[k], holes[m_idx]]
    return None


@probe("hole_pattern")
def hole_pattern(ctx: Context, pr: Probe, mesh: trimesh.Trimesh, name: str) -> Iterator[Finding]:
    """Slab-aware yaw-invariant pattern of through holes: pitch_mm=[x, y] (or [x] for pair), dia_min..dia_max, tol_mm (0.35);
    optional recess_dia_min + recess_depth_min verified on the SAME face for every hole."""
    pitch = pr.params["pitch_mm"]
    dmin, dmax = float(pr.params["dia_min"]), float(pr.params["dia_max"])
    tol = float(pr.params.get("tol_mm", 0.35))
    best = "no matching pattern"
    fallback_match: tuple[int, list[tuple[float, float, float, float, float]], str] | None = None

    def _find_in(candidates: list[tuple[float, float, float, float, float]]) -> tuple[list | None, str]:
        if len(pitch) == 2:
            px, py = float(pitch[0]), float(pitch[1])
            return _match_rect_quad(candidates, px, py, tol), f"{px:g}x{py:g}"
        if len(pitch) == 1:
            px = float(pitch[0])
            for i in range(len(candidates)):
                for j in range(i + 1, len(candidates)):
                    if abs(math.hypot(candidates[j][0] - candidates[i][0], candidates[j][1] - candidates[i][1]) - px) <= tol:
                        return [candidates[i], candidates[j]], f"{px:g}"
            return None, f"{px:g}"
        return None, str(pitch)

    if len(pitch) not in (1, 2):
        yield Finding("hole_pattern", False, f"unsupported pitch_mm: {pitch}", name, tier=1)
        return

    for axis in (2, 0, 1):
        holes = _holes_along_axis(mesh, axis)
        # First pass: search diameter-valid holes so an invalid-diameter decoy never masks a valid pattern
        valid_holes = [h for h in holes if dmin <= h[2] <= dmax]
        matched, pat_label = _find_in(valid_holes)
        if matched is not None:
            ds = [h[2] for h in matched]
            msg = f"{pat_label} pattern found, clear dia {min(ds):.2f}-{max(ds):.2f} mm"
            yield Finding("hole_pattern", True, msg, name, round(min(ds), 2), dmin, tier=1)
            if "recess_dia_min" in pr.params:
                rd = float(pr.params["recess_dia_min"])
                need = float(pr.params["recess_depth_min"])
                sides = [_recess_depth_side(_profile(mesh, axis, h[0], h[1]), rd) for h in matched]
                depth = max(min(s[0] for s in sides), min(s[1] for s in sides))
                yield Finding(
                    "head_recess",
                    depth >= need,
                    f"shallowest same-face {rd:g} mm head recess {depth:.2f} mm deep",
                    name,
                    round(depth, 2),
                    need,
                    tier=1,
                )
            return
        if fallback_match is None:
            any_match, pat_label = _find_in(holes)
            if any_match is not None:
                fallback_match = (axis, any_match, pat_label)
        if holes:
            best = f"{len(holes)} holes, none in a {pitch} pattern"

    if fallback_match is not None:
        _, matched, pat_label = fallback_match
        ds = [h[2] for h in matched]
        msg = f"{pat_label} pattern found, clear dia {min(ds):.2f}-{max(ds):.2f} mm (want {dmin:g}-{dmax:g} mm)"
        yield Finding("hole_pattern", False, msg, name, round(min(ds), 2), dmin, tier=1)
        return

    yield Finding("hole_pattern", False, best, name, tier=1)


@probe("dims")
def dims(ctx: Context, pr: Probe, mesh: trimesh.Trimesh, name: str) -> Iterator[Finding]:
    """Part extents within min_dims_mm..max_dims_mm (sorted) and/or axis-specific min_z_mm..max_z_mm."""
    raw_ex = [float(e) for e in mesh.extents]
    ex = sorted(raw_ex)
    ok = True
    notes: list[str] = []

    if "min_dims_mm" in pr.params or "max_dims_mm" in pr.params:
        hi = sorted(float(v) for v in pr.params.get("max_dims_mm", [float("inf")] * 3))
        lo = sorted(float(v) for v in pr.params.get("min_dims_mm", [0.0] * 3))
        ok_sorted = all(lo_v - 0.05 <= e <= hi_v + 0.05 for e, lo_v, hi_v in zip(ex, lo, hi, strict=True))
        ok = ok and ok_sorted
        notes.append(f"extents {[round(e, 1) for e in ex]} vs min {lo} max {hi}")

    for idx, ax in enumerate(("x", "y", "z")):
        lo_k, hi_k = f"min_{ax}_mm", f"max_{ax}_mm"
        if lo_k in pr.params or hi_k in pr.params:
            lo_v = float(pr.params.get(lo_k, 0.0))
            hi_v = float(pr.params.get(hi_k, float("inf")))
            ax_ok = lo_v - 0.05 <= raw_ex[idx] <= hi_v + 0.05
            ok = ok and ax_ok
            notes.append(f"{ax}={raw_ex[idx]:.1f} mm vs [{lo_v:g}, {hi_v:g}]")

    yield Finding("dims", ok, "; ".join(notes), name, tier=1)


@probe("top_rest")
def top_rest(ctx: Context, pr: Probe, mesh: trimesh.Trimesh, name: str) -> Iterator[Finding]:
    """Load rest at the top: within top band_mm (10), footprint >= min_len_mm x min_width_mm and <= max_flat_frac flat."""
    band = float(pr.params.get("band_mm", 10.0))
    sel = mesh.triangles_center[:, 2] > mesh.bounds[1][2] - band
    if not np.any(sel):
        yield Finding("top_rest", False, "no geometry in top band", name, tier=1)
        return
    pts2 = mesh.triangles[sel].reshape(-1, 3)[:, :2]
    rect = MultiPoint([tuple(p) for p in pts2]).minimum_rotated_rectangle
    if rect.geom_type != "Polygon":
        yield Finding("top_rest", False, "degenerate top rest footprint", name, tier=1)
        return
    xs, ys = rect.exterior.coords.xy
    sides = sorted(round(float(np.hypot(xs[i + 1] - xs[i], ys[i + 1] - ys[i])), 1) for i in range(4))
    short, long_ = sides[0], sides[-1]
    nz = mesh.face_normals[:, 2]
    up = sel & (nz > 0.2)
    flat = float(mesh.area_faces[up & (nz > 0.98)].sum() / max(float(mesh.area_faces[up].sum()), 1e-9))
    lo_len, lo_w = float(pr.params["min_len_mm"]), float(pr.params["min_width_mm"])
    mx = float(pr.params.get("max_flat_frac", 0.5))
    ok = long_ >= lo_len and short >= lo_w and flat <= mx
    yield Finding("top_rest", ok, f"rest {long_:.0f} x {short:.0f} mm, {flat:.0%} flat", name, round(flat, 3), mx, tier=1)


def _fit_circle_2d(u: np.ndarray, w: np.ndarray) -> tuple[float, float, float] | None:
    """Algebraic least-squares 2D circle fit returning (cu, cw, radius), or None if collinear/ill-conditioned."""
    if len(u) < 3:
        return None
    u0, w0 = float(u.mean()), float(w.mean())
    uc = u - u0
    wc = w - w0
    a_mat = np.column_stack([2.0 * uc, 2.0 * wc, np.ones_like(uc)])
    b_vec = uc * uc + wc * wc
    try:
        sol, _, rank, s = np.linalg.lstsq(a_mat, b_vec, rcond=None)
    except np.linalg.LinAlgError:
        return None
    if rank < 3 or len(s) < 3 or s[-1] / max(float(s[0]), 1e-12) < 1e-6:
        return None
    cu, cw, c0 = float(sol[0]), float(sol[1]), float(sol[2])
    r2 = c0 + cu * cu + cw * cw
    if r2 <= 0.0 or not math.isfinite(r2):
        return None
    radius = math.sqrt(r2)
    if radius <= 1e-6 or radius > 1e6:
        return None
    return (cu + u0, cw + w0, radius)


@probe("curved_face")
def curved_face(ctx: Context, pr: Probe, mesh: trimesh.Trimesh, name: str) -> Iterator[Finding]:
    """Curved mating face: measures cylindrical sagitta/radius and optional max_residual_mm chordal deviation."""
    face = str(pr.params.get("face", "-z")).lower()
    axis_map = {"x": 0, "y": 1, "z": 2}
    if len(face) != 2 or face[0] not in ("+", "-") or face[1] not in axis_map:
        yield Finding("curved_face", False, f"invalid face '{face}' (expected e.g. '-z', '+y')", name, tier=1)
        return
    sign = 1.0 if face[0] == "+" else -1.0
    n_ax = axis_map[face[1]]
    bend_ax = axis_map[str(pr.params.get("bend_axis", "x" if n_ax != 0 else "y")).lower()]
    band = float(pr.params.get("band_mm", 5.0))

    b_val = float(mesh.bounds[1 if sign > 0 else 0][n_ax])
    facing = (mesh.face_normals[:, n_ax] * sign) > 0.7
    near_face = np.abs(mesh.triangles_center[:, n_ax] - b_val) <= band
    sel = facing & near_face
    if not np.any(sel):
        yield Finding("curved_face", False, f"no faces found on {face} side", name, tier=1)
        return

    tris = np.asarray(mesh.triangles[sel], dtype=np.float64)
    tri_uw = tris[:, :, [bend_ax, n_ax]]
    verts_uw = tri_uw.reshape(-1, 2)
    centers_uw = tri_uw.mean(axis=1)
    span = float(verts_uw[:, 0].max() - verts_uw[:, 0].min())
    if span < 5.0:
        yield Finding("curved_face", False, f"curved face span too narrow ({span:.1f} mm)", name, tier=1)
        return

    # Deduplicate (u, w) profile vertices so uneven extrusion tessellation does not bias the circle fit
    uniq_uw = np.unique(np.round(verts_uw, 4), axis=0)
    fit = _fit_circle_2d(uniq_uw[:, 0], uniq_uw[:, 1])

    # Evaluate deviation across raw vertices, edge midpoints (chordal flat spots), and triangle centers
    m01 = 0.5 * (tri_uw[:, 0] + tri_uw[:, 1])
    m12 = 0.5 * (tri_uw[:, 1] + tri_uw[:, 2])
    m20 = 0.5 * (tri_uw[:, 2] + tri_uw[:, 0])
    eval_uw = np.vstack([verts_uw, m01, m12, m20, centers_uw])

    if fit is not None:
        cu, cw, radius = fit
        half_span = 0.5 * span
        if half_span <= radius:
            sagitta = radius - math.sqrt(max(0.0, radius * radius - half_span * half_span))
        else:
            sagitta = float(verts_uw[:, 1].max() - verts_uw[:, 1].min())
        radial_err = np.abs(np.hypot(eval_uw[:, 0] - cu, eval_uw[:, 1] - cw) - radius)
        max_residual = float(np.max(radial_err))
    else:
        u = centers_uw[:, 0]
        w = centers_uw[:, 1]
        if len(np.unique(np.round(u, 3))) < 3:
            a = 0.0
            u_mean = float(verts_uw[:, 0].mean())
            coeffs = np.polyfit(verts_uw[:, 0] - u_mean, verts_uw[:, 1], 1) if len(np.unique(np.round(verts_uw[:, 0], 4))) >= 2 else np.array([0.0, float(verts_uw[:, 1].mean())])
            max_residual = float(np.max(np.abs(eval_uw[:, 1] - np.polyval(coeffs, eval_uw[:, 0] - u_mean))))
        else:
            u_mean = float(u.mean())
            coeffs = np.polyfit(u - u_mean, w, 2)
            a = float(coeffs[0])
            max_residual = float(np.max(np.abs(eval_uw[:, 1] - np.polyval(coeffs, eval_uw[:, 0] - u_mean))))
        sagitta = abs(a) * (span * 0.5) ** 2
        radius = (1.0 / (2.0 * abs(a))) if abs(a) > 1e-9 else float("inf")

    ok = True
    checks_msg = [f"span {span:.1f} mm, sagitta {sagitta:.2f} mm, R≈{radius:.0f} mm"]
    if "min_sagitta_mm" in pr.params:
        lo_s = float(pr.params["min_sagitta_mm"])
        ok = ok and sagitta >= lo_s
        checks_msg.append(f"min_sagitta {lo_s}")
    if "max_sagitta_mm" in pr.params:
        hi_s = float(pr.params["max_sagitta_mm"])
        ok = ok and sagitta <= hi_s
        checks_msg.append(f"max_sagitta {hi_s}")
    if "radius_mm" in pr.params:
        target_r = float(pr.params["radius_mm"])
        tol_frac = float(pr.params.get("tol_frac", 0.35))
        ok = ok and (target_r * (1.0 - tol_frac) <= radius <= target_r * (1.0 + tol_frac))
        checks_msg.append(f"target R={target_r:g}±{tol_frac:.0%}")

    max_res_param = pr.params.get("max_residual_mm")
    res_failed = False
    if max_res_param is not None:
        hi_res = float(max_res_param)
        res_ok = max_residual <= hi_res
        res_failed = not res_ok
        ok = ok and res_ok
        checks_msg.append(f"max_residual {max_residual:.4f} mm (limit {hi_res:g} mm)")

    val = round(max_residual, 4) if res_failed else round(sagitta, 3)
    lim = float(max_res_param) if res_failed and max_res_param is not None else None
    yield Finding("curved_face", ok, "; ".join(checks_msg), name, val, lim, tier=1)


# Bound the number of Z intervals, edges in any section and total edges
# processed, including repeated intersections of consecutive sections.
_MAX_CAVITY_SLABS = 128
_MAX_CAVITY_EDGES = 4096
_MAX_CAVITY_WORK = 100_000


def _slab_pockets(triangles: np.ndarray, shells: np.ndarray, low: float, high: float) -> shapely.Geometry:
    """XY area enclosed and empty throughout the open slab between two vertex heights."""
    if not len(triangles):
        return Polygon()
    # Each crossing triangle has two edges spanning the slab. Interpolate shared
    # edges in the same direction so adjacent segments close without snapping.
    other = np.roll(triangles, -1, axis=1)
    crossing = (triangles[:, :, 2] <= low) != (other[:, :, 2] <= low)
    a, b = triangles[crossing], other[crossing]
    asc = a[:, 2:] < b[:, 2:]
    bottom, top = np.where(asc, a, b), np.where(asc, b, a)

    def section(z: float) -> np.ndarray:
        t = (z - bottom[:, 2:]) / (top[:, 2:] - bottom[:, 2:])
        return ((1 - t) * bottom[:, :2] + t * top[:, :2]).reshape(-1, 2, 2)

    start, end = section(low), section(high)
    # Fill each connected surface separately. A sealed void has an independent
    # inner shell and must not cut a usable opening out of the outer solid.
    _, labels = np.unique(shells, return_inverse=True)
    order = np.argsort(labels)
    lines = shapely.multilinestrings((start + end)[order] / 2, indices=labels[order])
    if not shapely.is_simple(lines).all() or not shapely.is_empty(shapely.boundary(lines)).all():
        raise ValueError("a cavity section is invalid")
    sections = shapely.build_area(lines)
    if shapely.is_empty(sections).any():
        raise ValueError("a cavity section has no enclosed area")
    solid = shapely.union_all(sections)
    if solid.is_empty or not solid.is_valid:
        raise ValueError("the cavity walls are invalid")
    holes = [Polygon(ring) for part in shapely.get_parts(solid) for ring in part.interiors]
    if not holes:
        return Polygon()
    # Remove islands as well as everything swept by sloping walls. A triangle
    # clipped to this slab projects to the hull of its two end segments.
    pockets = shapely.union_all(holes).difference(solid)
    sloped = shapely.area(shapely.polygons(triangles[:, :, :2])) > 0
    if sloped.any():
        vertices = np.concatenate((start[sloped], end[sloped]), axis=1)
        swept = shapely.convex_hull(shapely.multipoints(vertices))
        pockets = pockets.difference(shapely.union_all(swept))
    return pockets


def _fits_pocket(pocket: Polygon, axes: np.ndarray, half: np.ndarray) -> bool:
    """Search in rectangle coordinates, then verify the whole rectangle against the original pocket."""
    points, rings = shapely.get_coordinates(shapely.get_rings(pocket), return_index=True)
    points = points @ axes.T
    low, high = points.min(axis=0) + half, points.max(axis=0) - half
    if np.any(low > high):
        return False
    corners = half * np.array([[-1, -1], [1, -1], [1, 1], [-1, 1]])
    if pocket.covers(Polygon((corners + (low + high) / 2) @ axes)):
        return True
    # Exclude centers where the rectangle would cross an edge, including
    # interior rings. Each exclusion is the rectangle swept along that edge.
    edges = np.stack((points[:-1], points[1:]), axis=1)[rings[:-1] == rings[1:]]
    sweeps = (edges[:, :, None, :] + corners).reshape(-1, 8, 2)
    blocked = shapely.union_all(shapely.convex_hull(shapely.multipoints(sweeps)))
    for region in shapely.get_parts(shapely.box(*low, *high).difference(blocked)):
        if not region.is_empty and pocket.covers(Polygon((corners + region.representative_point().coords[0]) @ axes)):
            return True
    return False


def _clear_rectangle(region: shapely.Geometry, width: float, length: float, xy_roundoff: float) -> tuple[float, float] | None:
    """Use a bounding rectangle to propose a yaw, never as evidence of clearance."""
    for pocket in shapely.get_parts(region):
        if not isinstance(pocket, Polygon) or pocket.is_empty:
            continue
        rect = pocket.minimum_rotated_rectangle
        if not isinstance(rect, Polygon):
            continue
        edges = np.diff(np.asarray(rect.exterior.coords), axis=0)
        dx, dy = edges[np.argmax(np.linalg.norm(edges, axis=1))]
        axes = np.array([[dx, dy], [-dy, dx]]) / math.hypot(dx, dy)
        span_x, span_y = np.ptp(np.asarray(pocket.exterior.coords) @ axes.T, axis=0)
        # Contact can pick up roundoff from both the original translation
        # and the change of basis. Bound it by the vertex merge precision.
        eps = min(1e-8, max(xy_roundoff, 32 * math.ulp(max(span_y, span_x))))
        if width <= 2 * eps:
            raise ValueError("the rectangle is below coordinate precision")
        if span_y + eps < width or span_x + eps < length:
            continue
        if _fits_pocket(pocket, axes, np.array([span_x, span_y]) / 2 - eps):
            return float(span_y), float(span_x)
        for x, y in ((length, width), (width, length)):
            if span_y + eps >= y and _fits_pocket(pocket, axes, np.array([x, y]) / 2 - eps):
                return width, length
    return None


def _cavity_span(mesh: trimesh.Trimesh, width: float, length: float) -> tuple[float, float, float, float] | None:
    """Find the deepest verified run, keeping one footprint across every intervening slab."""
    levels = np.unique(mesh.vertices[:, 2])
    if len(levels) > _MAX_CAVITY_SLABS + 1:
        raise ValueError("the mesh has too many distinct heights")
    if len(mesh.faces) > _MAX_CAVITY_WORK:
        raise ValueError("the mesh exceeds the cavity face limit")
    if not mesh.is_volume:
        raise ValueError("cavity measurement requires a closed solid")
    shells = trimesh.graph.connected_component_labels(mesh.face_adjacency, node_count=len(mesh.faces))
    xy_roundoff = 4 * math.ulp(float(np.abs(mesh.bounds[:, :2]).max()))
    triangles = np.array(mesh.triangles, dtype=np.float64)
    triangles[:, :, :2] -= mesh.bounds[:, :2].mean(axis=0)
    zmin, zmax = triangles[:, :, 2].min(axis=1), triangles[:, :, 2].max(axis=1)
    remaining = _MAX_CAVITY_WORK
    slabs = []
    best = None
    depth = 0.0
    for low, high in zip(levels[:-1], levels[1:], strict=True):
        crossing = (zmin <= low) & (zmax >= high)
        count = int(crossing.sum())
        remaining -= count
        if count > _MAX_CAVITY_EDGES or remaining < 0:
            raise ValueError("the section exceeds the cavity complexity limit")
        common = _slab_pockets(triangles[crossing], shells[crossing], float(low), float(high))
        slabs.append(common)
        for i in range(len(slabs) - 1, -1, -1):
            if i < len(slabs) - 1:
                common = common.intersection(slabs[i])
            if common.area == 0:
                break
            coordinates = int(shapely.get_num_coordinates(common))
            remaining -= coordinates
            if coordinates > _MAX_CAVITY_EDGES or remaining < 0:
                raise ValueError("the intersection exceeds the cavity complexity limit")
            # Openings can also meet at isolated points or edges. Only carry
            # area into the next intersection, which needs a polygonal input.
            if isinstance(common, shapely.GeometryCollection):
                common = shapely.union_all([part for part in common.geoms if part.area])
            span = float(high - levels[i])
            if span > depth:
                size = _clear_rectangle(common, width, length, xy_roundoff)
                if size is not None:
                    best = (*size, float(levels[i]), float(high))
                    depth = span
    return best


@probe("cavity")
def cavity(ctx: Context, pr: Probe, mesh: trimesh.Trimesh, name: str) -> Iterator[Finding]:
    """Check one clear rectangular volume [lx, ly, lz] within the mesh's cavity walls."""
    need_dims = [float(v) for v in pr.params["min_size_mm"]]
    if len(need_dims) != 3:
        yield Finding("cavity", False, "min_size_mm must be [lx, ly, lz]", name, tier=1)
        return
    need_w, need_l = sorted(need_dims[:2])
    need_h = need_dims[2]
    tol = float(pr.params.get("tol_mm", DEFAULT_CAVITY_TOL_MM))
    required = f"{need_w}x{need_l}x{need_h} mm (tolerance {tol} mm)"
    reason = "no common clear rectangle was found"
    try:
        result = _cavity_span(mesh, need_w - tol, need_l - tol)
    except (ValueError, shapely.errors.GEOSException) as exc:
        result, reason = None, str(exc)
    if result is None:
        message = f"could not verify a cavity of {required} because {reason}"
        yield Finding(
            "cavity", False, message, name, limit=need_h, tier=1,
            plain=f"Printlint {message}.",
            fix="Check the exported walls and any obstructions throughout the required depth.",
        )
        return
    width, length, low, high = result
    depth = high - low
    yield Finding(
        "cavity",
        depth >= need_h - tol,
        f"verified clear bay {width:.9g}x{length:.9g}x{depth} mm (Z {low} to {high} mm) vs required {required}",
        name,
        depth,
        need_h,
        tier=1,
    )


def _assembled_gap(left: trimesh.Trimesh, right: trimesh.Trimesh) -> tuple[float, float]:
    """Center both instances together before manifold conversion rounds vertices to float32."""
    low = np.minimum(left.bounds[0], right.bounds[0])
    high = np.maximum(left.bounds[1], right.bounds[1])
    origin = (low + high) * 0.5
    local_left = left.copy().apply_translation(-origin)
    local_right = right.copy().apply_translation(-origin)
    return min_surface_distance(local_left, local_right), _gap_tolerance(local_left, local_right)


@probe("clearance")
def clearance_probe(ctx: Context, pr: Probe, mesh: trimesh.Trimesh, name: str) -> Iterator[Finding]:
    """Minimum surface gap between print-in-place bodies (same STL) or between two assembled roles."""
    lo = float(pr.params.get("min_mm", ctx.profile.min_clearance_mm))
    hi = float(pr.params.get("max_mm", DEFAULT_CLEARANCE_MAX_MM))
    other_role = pr.params.get("other_role")

    if other_role is not None:
        placed = placed_instances(ctx)
        p_a = ctx.sub.part_for_role(pr.role)
        p_b = ctx.sub.part_for_role(other_role)
        if not p_a or not p_b:
            yield Finding("clearance", False, f"roles '{pr.role}'/'{other_role}' not found", name, tier=1)
            return
        first = [instance for label, instance in placed if label.split(":", 1)[1] == p_a.file]
        second = [instance for label, instance in placed if label.split(":", 1)[1] == p_b.file]
        if len(first) != p_a.quantity or len(second) != p_b.quantity:
            yield Finding("clearance", False, "assembly_instances must match quantity for both clearance roles", name, tier=1)
            return
        gap, tolerance = min(_assembled_gap(left, right) for left in first for right in second)
        ok = lo - tolerance <= gap <= hi + tolerance
        value = round(gap, 6)
        message = f"{p_a.file} <-> {p_b.file} gap {value:g} mm (want {lo:g}..{hi:g})"
        yield Finding("clearance", ok, message, name, value, hi if gap > hi + tolerance else lo, tier=1)
        return

    bodies = mesh.split(only_watertight=False)
    if len(bodies) < 2:
        yield Finding("clearance", False, "need >= 2 bodies or other_role for clearance probe", name, tier=1)
        return
    gaps = [
        min_surface_distance(bodies[i], bodies[j], n_points=1000)
        for i in range(len(bodies))
        for j in range(i + 1, len(bodies))
    ]
    gap = min(gaps)
    ok = lo <= gap <= hi
    yield Finding("clearance", ok, f"inter-body gap {gap:.2f} mm (want {lo:g}..{hi:g})", name, round(gap, 3), lo, tier=1)


def _sweep_center(bounds: tuple[float, ...], origin: np.ndarray) -> tuple[float, float, float]:
    """Return a local bounding box midpoint in assembly coordinates."""
    center = origin + (np.asarray(bounds[:3]) + bounds[3:]) * 0.5
    return round(float(center[0]), 1), round(float(center[1]), 1), round(float(center[2]), 1)


@probe("sweep_clearance")
def sweep_clearance(ctx: Context, pr: Probe, mesh: trimesh.Trimesh, name: str) -> Iterator[Finding]:
    """Check overlap and optional clearance at sampled poses after leaving the assembled pose."""
    placed = placed_instances(ctx)
    if not placed:
        yield Finding("sweep_clearance", False, "no assembly_instances available for sweep_clearance", name, tier=1)
        return

    trans_vec = pr.params.get("translate_mm", (0.0, 0.0, 0.0))
    rot_vec = pr.params.get("rotate_deg", (0.0, 0.0, 0.0))
    pivot_override = pr.params.get("pivot_mm")
    steps = min(MAX_SWEEP_STEPS, pr.params.get("steps", 10))

    max_overlap = float(pr.params.get("max_overlap_mm3", 0.5))
    min_clr_raw = pr.params.get("min_clearance_mm")
    min_clearance = float(min_clr_raw) if min_clr_raw is not None else None

    against_list = pr.params.get("against_roles")

    parts_by_file = {p.file: p for p in ctx.sub.parts}
    entries: list[tuple[str, str, str, trimesh.Trimesh]] = []
    for lbl, inst_mesh in placed:
        idx_str, fname = lbl.split(":", 1)
        p_obj = parts_by_file.get(fname)
        inst_role = p_obj.role if (p_obj is not None and p_obj.role) else fname
        entries.append((idx_str, fname, inst_role, inst_mesh))

    moving_entries = [
        e for e in entries if ((e[2] == pr.role or e[1] == name) if pr.role is not None else (e[1] == name))
    ]
    if not moving_entries:
        yield Finding(
            "sweep_clearance",
            False,
            f"no assembly_instances found for moving role '{pr.role or name}'",
            name,
            tier=1,
        )
        return

    moving_idxs = {e[0] for e in moving_entries}
    if against_list is not None:
        missing = [
            r for r in against_list if not any((e[2] == r or e[1] == r) and e[0] not in moving_idxs for e in entries)
        ]
        if missing:
            yield Finding(
                "sweep_clearance",
                False,
                f"against_roles not found in assembly_instances: {', '.join(missing)}",
                name,
                tier=1,
            )
            return
        against_set = set(against_list)
        obstacle_entries = [
            e for e in entries if e[0] not in moving_idxs and (e[2] in against_set or e[1] in against_set)
        ]
    else:
        obstacle_entries = [e for e in entries if e[0] not in moving_idxs]

    if not obstacle_entries:
        yield Finding(
            "sweep_clearance",
            False,
            "no stationary obstacle instances found in assembly_instances",
            name,
            tier=1,
        )
        return

    moving_mans = []
    obs_mans = []
    for idx_str, fname, inst_role, inst_mesh in moving_entries + obstacle_entries:
        instance = ctx.sub.instances[int(idx_str)]
        man, ok_m, msg_m = trimesh_to_manifold(ctx.meshes[fname])
        if not ok_m or man is None:
            action = "sweep" if idx_str in moving_idxs else "check sweep against"
            yield Finding("sweep_clearance", False, f"cannot {action} non-manifold {idx_str}:{fname}: {msg_m}", name, tier=1)
            return
        origin = inst_mesh.bounds.mean(axis=0)
        inst_mesh.apply_translation(-origin)
        man = man.rotate(instance.rotate_deg).translate(np.asarray(instance.translate_mm) - origin)
        if idx_str not in moving_idxs:
            obs_mans.append((inst_role, man, inst_mesh, origin, man.bounding_box()))
            continue
        if pivot_override is not None:
            piv = np.asarray(pivot_override, dtype=np.float64) - origin
        else:
            cm = inst_mesh.center_mass if (inst_mesh.is_watertight and np.all(np.isfinite(inst_mesh.center_mass))) else inst_mesh.centroid
            piv = np.asarray(cm, dtype=np.float64)
        moving_mans.append((man, inst_mesh, origin, piv))

    dx, dy, dz = trans_vec
    rx_d, ry_d, rz_d = rot_vec
    search_limit = max(10.0, (min_clearance * 2.0 + 1.0)) if min_clearance is not None else 10.0

    worst_overlap = 0.0
    worst_overlap_info: tuple[float, list[float], list[float], str, tuple[float, float, float]] | None = None
    worst_gap = float("inf")
    worst_gap_tolerance = 0.0
    failed_gap = float("inf")
    failed_gap_info: tuple[float, list[float], list[float], str, tuple[float, float, float]] | None = None

    for step_i in range(1, steps + 1):
        t = step_i / float(steps)
        step_trans = np.array([t * dx, t * dy, t * dz], dtype=np.float64)
        step_rot = (t * rx_d, t * ry_d, t * rz_d)
        rmat = trimesh.transformations.euler_matrix(
            math.radians(step_rot[0]),
            math.radians(step_rot[1]),
            math.radians(step_rot[2]),
            "sxyz",
        )
        r33 = rmat[:3, :3]
        off_disp = [round(float(step_trans[0]), 2), round(float(step_trans[1]), 2), round(float(step_trans[2]), 2)]
        rot_disp = [round(step_rot[0], 2), round(step_rot[1], 2), round(step_rot[2], 2)]

        for mov_man, mov_mesh, mov_origin, piv in moving_mans:
            mat34 = np.zeros((3, 4), dtype=np.float64)
            mat34[:, :3] = r33
            offset = piv - r33 @ piv + step_trans

            for obs_role, obs_man, obs_mesh, obs_origin, ob in obs_mans:
                mat34[:, 3] = (mov_origin - obs_origin) + offset
                moving_t = mov_man.transform(mat34)
                mb = moving_t.bounding_box()
                aabb_overlap = (
                    mb[0] <= ob[3] + 1e-4
                    and mb[3] >= ob[0] - 1e-4
                    and mb[1] <= ob[4] + 1e-4
                    and mb[4] >= ob[1] - 1e-4
                    and mb[2] <= ob[5] + 1e-4
                    and mb[5] >= ob[2] - 1e-4
                )
                vol = 0.0
                if aabb_overlap:
                    ix = moving_t ^ obs_man
                    if not ix.is_empty():
                        vol = max(0.0, float(ix.volume()))
                        if vol > worst_overlap:
                            ib = tuple(float(v) for v in ix.bounding_box())
                            loc = _sweep_center(ib if all(math.isfinite(v) for v in ib) else mb, obs_origin)
                            worst_overlap = vol
                            worst_overlap_info = (t, off_disp, rot_disp, obs_role, loc)

                if min_clearance is not None:
                    gap = 0.0 if vol > 0 else float(moving_t.min_gap(obs_man, search_limit))
                    tolerance = _gap_tolerance(mov_mesh, obs_mesh) if gap > 0 else 0.0
                    if gap < worst_gap:
                        worst_gap = gap
                        worst_gap_tolerance = tolerance
                    if gap < min_clearance - tolerance and gap < failed_gap:
                        low = np.maximum(mb[:3], ob[:3])
                        high = np.minimum(mb[3:], ob[3:])
                        loc = _sweep_center((*low, *high), obs_origin)
                        failed_gap = gap
                        failed_gap_info = (t, off_disp, rot_disp, obs_role, loc)

    if worst_overlap > max_overlap and worst_overlap_info is not None:
        t_w, off_w, rot_w, obs_w, loc_w = worst_overlap_info
        yield Finding(
            "sweep_clearance",
            False,
            f"collision at sweep sample t={t_w:.2f} (offset {off_w} mm, rot {rot_w} deg) against '{obs_w}': "
            f"overlap {worst_overlap} mm^3 > {max_overlap} mm^3 at {list(loc_w)}",
            name,
            worst_overlap,
            max_overlap,
            tier=1,
            location=loc_w,
        )
        return

    if min_clearance is not None and failed_gap_info is not None:
        t_g, off_g, rot_g, obs_g, loc_g = failed_gap_info
        gap_text = f"{failed_gap:.9g}"
        if float(gap_text) >= min_clearance:
            gap_text = str(failed_gap)
        yield Finding(
            "sweep_clearance",
            False,
            f"insufficient clearance at sweep sample t={t_g:.2f} (offset {off_g} mm, rot {rot_g} deg) against '{obs_g}': "
            f"min gap {failed_gap} mm < {min_clearance} mm at {list(loc_g)}",
            name,
            failed_gap,
            min_clearance,
            tier=1,
            location=loc_g,
            plain=f"At sample {round(t_g * steps)} of {steps}, the gap to '{obs_g}' is {gap_text} mm. The brief requires {min_clearance} mm.",
            fix="Increase the clearance between the parts at this position.",
        )
        return

    n_obs = len(obs_mans)
    if min_clearance is not None:
        qualifier = "at least " if worst_gap == search_limit else ""
        comparison = f"min gap {qualifier}{worst_gap} mm, required {min_clearance} mm"
        if worst_gap < min_clearance:
            comparison += f", within coordinate roundoff ({worst_gap_tolerance:.3g} mm)"
        yield Finding(
            "sweep_clearance",
            True,
            f"{steps} sampled poses vs {n_obs} obstacle(s): max overlap {worst_overlap} mm^3, {comparison}",
            name,
            worst_gap,
            min_clearance,
            tier=1,
        )
    else:
        yield Finding(
            "sweep_clearance",
            True,
            f"{steps} sampled poses vs {n_obs} obstacle(s): max overlap {worst_overlap} mm^3 <= {max_overlap} mm^3",
            name,
            worst_overlap,
            max_overlap,
            tier=1,
        )


# --- Straight insertion of a held item ------------------------------------

_Rational = int | Fraction


def _sign_sqrt2(a: int, b: int) -> int:
    """Sign of a + b√2. Only compare squares when the terms oppose."""
    if a * b < 0:
        dominant = a if a * a > 2 * b * b else b
    else:
        dominant = a + b
    return (dominant > 0) - (dominant < 0)


def _norm_sqrt3(a: int, b: int, c: int, d: int) -> tuple[int, int]:
    """Coefficients of (a + b√2)² − 3(c + d√2)²."""
    return a * a + 2 * b * b - 3 * c * c - 6 * d * d, 2 * a * b - 6 * c * d


@lru_cache(maxsize=16)
def _scaled_roots(bits: int) -> tuple[int, ...]:
    return tuple(math.isqrt(n << (2 * bits)) for n in (2, 3, 6))


@total_ordering
@dataclass(slots=True, eq=False)
class _Surd:
    """Exact (a + b√2 + c√3 + d√6) / q, closed under projection and clipping.

    Approximating even one root before projection can turn face contact
    into penetration. Keep integer coefficients and a positive denominator.
    """

    a: int = 0
    b: int = 0
    c: int = 0
    d: int = 0
    q: int = 1

    def __post_init__(self) -> None:
        if self.q == 1:
            return
        if not self.q:
            raise ZeroDivisionError("zero projection denominator")
        # Reduce after division so clipping cannot repeatedly square common factors.
        g = math.gcd(self.a, self.b, self.c, self.d, self.q)
        if self.q < 0:
            g = -g
        if g != 1:
            self.a //= g
            self.b //= g
            self.c //= g
            self.d //= g
            self.q //= g

    def __bool__(self) -> bool:
        return bool(self.a or self.b or self.c or self.d)

    def _combine(self, other: _Scalar, sign: int) -> tuple[int, int, int, int, int]:
        """Add or subtract over a common denominator, without reducing for comparisons."""
        m = sign * self.q
        if isinstance(other, _Surd):
            n = other.q
            return (
                self.a * n + other.a * m, self.b * n + other.b * m,
                self.c * n + other.c * m, self.d * n + other.d * m, self.q * n,
            )
        n = other.denominator
        return self.a * n + other.numerator * m, self.b * n, self.c * n, self.d * n, self.q * n

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _Surd):
            return (self.a, self.b, self.c, self.d, self.q) == (other.a, other.b, other.c, other.d, other.q)
        return isinstance(other, (int, Fraction)) and not (self.b or self.c or self.d) and self.a == other * self.q

    def __lt__(self, other: _Scalar) -> bool:
        a, b, c, d, _ = self._combine(other, -1)
        # Compare r + s√3 by the signs of r, s and, if needed, r² − 3s².
        r, s = _sign_sqrt2(a, b), _sign_sqrt2(c, d)
        if not r or not s or r == s:
            return (r or s) < 0
        return r * _sign_sqrt2(*_norm_sqrt3(a, b, c, d)) < 0

    def __neg__(self) -> _Surd:
        return _Surd(-self.a, -self.b, -self.c, -self.d, self.q)

    def __abs__(self) -> _Surd:
        return -self if self < 0 else self

    def __add__(self, other: _Scalar) -> _Surd:
        return _Surd(*self._combine(other, 1))

    __radd__ = __add__

    def __sub__(self, other: _Scalar) -> _Surd:
        return _Surd(*self._combine(other, -1))

    def __rsub__(self, other: _Rational) -> _Surd:
        return -(self - other)

    def __mul__(self, other: _Scalar) -> _Surd:
        a, b, c, d = self.a, self.b, self.c, self.d
        if not isinstance(other, _Surd):
            k = other.numerator
            return _Surd(a * k, b * k, c * k, d * k, self.q * other.denominator)
        e, f, g, h = other.a, other.b, other.c, other.d
        return _Surd(
            a * e + 2 * b * f + 3 * c * g + 6 * d * h,
            a * f + b * e + 3 * (c * h + d * g),
            a * g + c * e + 2 * (b * h + d * f),
            a * h + d * e + b * g + c * f,
            self.q * other.q,
        )

    __rmul__ = __mul__

    def __truediv__(self, other: _Scalar) -> _Surd:
        if isinstance(other, _Surd):
            return self * other._inverse()
        return self * Fraction(1, other)

    def __rtruediv__(self, other: _Scalar) -> _Surd:
        return self._inverse() * other

    def _inverse(self) -> _Surd:
        # Rationalize the denominator with the √3 and then the √2 conjugate.
        p, r = _norm_sqrt3(self.a, self.b, self.c, self.d)
        conjugate = _Surd(self.a, self.b, -self.c, -self.d)
        return conjugate * _Surd(p * self.q, -r * self.q, q=p * p - 2 * r * r)

    def __float__(self) -> float:
        if not (self.b or self.c or self.d):
            return self.a / self.q
        # Only for reporting. A nonzero numerator times its three conjugates
        # is a nonzero integer. Each conjugate is < 7 times the largest
        # coefficient, so four times its bit length covers cancellation.
        bits = 4 * max(self.a.bit_length(), self.b.bit_length(), self.c.bit_length(), self.d.bit_length()) + 72
        x, y, z = _scaled_roots(bits)
        return ((self.a << bits) + self.b * x + self.c * y + self.d * z) / (self.q << bits)


_Scalar = _Rational | _Surd
_Time = Fraction | _Surd
_Vec = tuple[_Scalar, _Scalar, _Scalar]
_AXES = ((1, 0, 0), (0, 1, 0), (0, 0, 1))


def _cross(a: _Vec, b: _Vec) -> _Vec:
    x, y, z = a
    u, v, w = b
    return y * w - z * v, z * u - x * w, x * v - y * u


def _dot(a: _Vec, b: _Vec) -> _Scalar:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _triangle_interval(tri: list[_Vec], half: _Vec, offset: _Vec) -> tuple[_Time, _Time] | None:
    """Open interval when the triangle meets the interior of the translating box.

    Separating axes for a triangle and a box are their face normals and all
    edge cross products. Translation changes only the projected center, so
    each nonzero axis gives one linear inequality pair in time.
    """
    a, b, c = tri
    edges = [(u[0] - v[0], u[1] - v[1], u[2] - v[2]) for u, v in ((b, a), (c, b), (a, c))]
    normal = _cross(edges[0], edges[1])
    if not any(normal):
        raise ValueError("a triangle collapsed in assembly coordinates")
    low: _Time = Fraction(0)
    high: _Time = Fraction(1)
    for axis in chain(_AXES, (normal,), (_cross(e, n) for e in edges for n in _AXES)):
        if not any(axis):
            continue
        radius = sum(h * (v if v >= 0 else -v) for h, v in zip(half, axis, strict=True))
        projected = _dot(a, axis), _dot(b, axis), _dot(c, axis)
        lo, hi = min(projected) - radius, max(projected) + radius
        # lo < remaining_fraction * speed < hi. Equality is only contact.
        speed = _dot(offset, axis)
        if speed == 0:
            if not lo < 0 < hi:
                return None
            continue
        if speed < 0:
            lo, hi, speed = -hi, -lo, -speed
        inverse = Fraction(1) / speed
        low = max(low, lo * inverse)
        high = min(high, hi * inverse)
        if low >= high:
            return None
    return 1 - high, 1 - low


def _surface_point(triangle: np.ndarray, half: np.ndarray) -> np.ndarray:
    """Clip a known intersecting triangle to the box and take a point on that patch."""
    polygon = list(triangle)
    for axis in range(3):
        for sign in (-1, 1):
            clipped = []
            a = polygon[-1]
            da = half[axis] - sign * a[axis]
            for b in polygon:
                db = half[axis] - sign * b[axis]
                if (da < 0) != (db < 0):
                    clipped.append(a + (b - a) * (da / (da - db)))
                if db >= 0:
                    clipped.append(b)
                a, da = b, db
            if not clipped:
                raise ValueError("could not locate the interfering surface")
            polygon = clipped
    return np.mean(polygon, axis=0)


@dataclass(frozen=True)
class _Interference:
    enter: _Time
    leave: _Time
    point: np.ndarray

    @property
    def witness(self) -> _Time:
        return (self.enter + self.leave) / 2


def _integer_grid(values: np.ndarray) -> tuple[np.ndarray, int]:
    """Lift binary coordinates to a common power-of-two denominator before arithmetic."""
    scale = max(value.as_integer_ratio()[1] for value in values.flat)
    return np.frompyfunc(int, 1, 1)(values * scale), scale


def _insertion_turn(angle: Fraction, scale: int) -> tuple[int, int]:
    """Resolve nonstandard angles without losing a one-ULP turn near 30° or 45°.

    On [0, π/4] the first omitted cosine term is at most (π/4)^38 / 38!
    < 2e-49. This leaves guard digits for the 128 fractional bits.
    """
    with localcontext(DecimalContext(prec=50)):
        pi = Decimal("3.1415926535897932384626433832795028841971693993751")
        radians = Decimal(angle.numerator) * pi / (180 * angle.denominator)
        cosine, sine = Decimal(1), radians
        term = cosine
        for power in range(2, 37, 2):
            term *= -radians * radians / (power * (power - 1))
            cosine += term
            sine += term * radians / (power + 1)
        adjacent = round(cosine * scale)
        if adjacent == scale:
            raise ValueError(f"the {float(angle):g}° rotation is too small to resolve for insertion")
        return adjacent, round(sine * scale)


def _insertion_angles(angles: tuple[float, float, float]) -> tuple[Fraction, Fraction, Fraction]:
    """Canonical static XYZ turns. At vertical pitch only one outer angle remains."""
    # Use the exact binary inputs so a small difference survives a full turn.
    roll, pitch, yaw = (Fraction(angle) % 360 for angle in angles)
    if 90 < pitch < 270:
        roll, pitch, yaw = roll + 180, 180 - pitch, yaw + 180
    if pitch in (90, 270):
        yaw = yaw - roll if pitch == 90 else yaw + roll
        roll = Fraction(0)
    return roll % 360, pitch % 360, yaw % 360


def _insertion_rotation(angles: tuple[float, float, float]) -> tuple[np.ndarray, int]:
    """Compose rotations with a common power-of-two scale and exact standard turns."""
    unit = 1 << 128
    matrix = np.eye(3, dtype=int).astype(object)
    scale = 1
    for axis, degrees in enumerate(_insertion_angles(angles)):
        if not degrees:
            continue
        turns = round(degrees / 90)
        angle = degrees - 90 * turns
        first, second = (axis + 1) % 3, (axis + 2) % 3
        cosine: _Scalar
        sine: _Scalar
        if abs(angle) == 45:
            cosine, sine, denominator = _Surd(b=1), _Surd(b=1), 2
        elif abs(angle) == 30:
            cosine, sine, denominator = _Surd(c=1), 1, 2
        elif abs(angle) == 15:
            cosine, sine, denominator = _Surd(b=1, d=1), _Surd(b=-1, d=1), 4
        elif angle:
            cosine, sine = _insertion_turn(abs(angle), unit)
            denominator = unit
        else:
            cosine, sine, denominator = 1, 0, 1
        if angle < 0:
            sine = -sine
        x, y = matrix[:, first], matrix[:, second]
        left, right = x * cosine - y * sine, y * cosine + x * sine
        for _ in range(turns % 4):
            left, right = -right, left
        matrix[:, first], matrix[:, second] = left, right
        matrix[:, axis] *= denominator
        scale *= denominator
    return matrix, scale


@dataclass(frozen=True)
class _PlacedMember:
    """Rotated local vertices in units of 1/scale mm. Translation is still separate."""

    index: int
    role: str
    vertices: np.ndarray
    scale: int


def _insertion_hits(
    member: _PlacedMember, faces: np.ndarray, shift: np.ndarray, seat: np.ndarray, half: np.ndarray, offset: np.ndarray,
) -> _Interference | None:
    """Find a witness in the first continuous run of surface interference."""
    path, path_scale = _integer_grid(np.vstack((shift, seat, half, offset)))
    scale = max(path_scale, member.scale)
    delta, center, extent, motion = path * (scale // path_scale)
    points = member.vertices * (scale // member.scale) + (delta - center)
    minimum, maximum = np.minimum(0, motion) - extent, np.maximum(0, motion) + extent
    # Compare each vertex once per supporting plane. A triangle can only
    # enter the swept bounds if some vertex is strictly inside each plane.
    above, below = points > minimum, points < maximum
    intervals = []
    for start in range(0, len(faces), 4096):
        block = faces[start:start + 4096]
        possible = (above[block].any(axis=1) & below[block].any(axis=1)).all(axis=1)
        for i in np.flatnonzero(possible):
            interval = _triangle_interval(points[block[i]].tolist(), extent, motion)
            if interval is not None:
                intervals.append((*interval, start + int(i)))
    if not intervals:
        return None
    # A concavity can create disjoint intervals. Never put the witness
    # between two obstructions or exactly at an isolated contact.
    intervals.sort()
    first, last, _ = intervals[0]
    for enter, leave, _ in intervals:
        if enter >= last:
            break
        last = max(last, leave)
    witness = (first + last) / 2
    face = next(i for begin, end, i in intervals if begin < witness < end)
    displacement = motion * (1 - witness)
    local = _surface_point(points[faces[face]] - displacement, extent)
    point = np.asarray((local + displacement + center) / scale, dtype=float)
    return _Interference(first, last, point)


def _placed_members(ctx: Context, *, roles: set[str] | None = None, indices: set[int] | None = None) -> list[_PlacedMember]:
    """Insertion expands roles. Motion selects only the specified copies, with exact quarter turns."""
    if not ctx.sub.manifest_present or not ctx.sub.instances:
        raise ValueError("the probe needs a submission.json with assembly_instances")
    copies = Counter[str]()
    if indices is not None:
        for i in sorted(indices):
            if i >= len(ctx.sub.instances):
                raise ValueError(f"assembly instance {i} does not exist")
            ctx.sub.instances[i].validate_motion_pose(i)
            copies[ctx.sub.instances[i].file] += 1
    counts = Counter(inst.file for inst in ctx.sub.instances)
    unknown = counts.keys() - {part.file for part in ctx.sub.parts}
    if unknown:
        raise ValueError(f"assembly_instances contains undeclared files {sorted(unknown)}")
    selected = {}
    faces = 0
    for part in ctx.sub.parts:
        if not isinstance(part.role, str) or not part.role or part.role != part.role.strip():
            raise ValueError(f"{part.file} needs an unambiguous role in submission.json")
        if part.file not in copies and (roles is None or part.role not in roles):
            continue
        if not counts[part.file] or counts[part.file] != part.quantity:
            raise ValueError(f"{part.role!r} needs {part.quantity} placements of {part.file}, found {counts[part.file]}")
        mesh = ctx.meshes.get(part.file)
        if mesh is None or part.file in ctx.load_errors:
            raise ValueError(f"the check could not load {part.file} for role {part.role!r}")
        faces += len(mesh.faces) * (copies[part.file] if indices is not None else part.quantity)
        if indices is not None and faces > MAX_MOTION_FACES:
            raise ValueError(f"the selected instances exceed the motion limit of {MAX_MOTION_FACES} placed triangles")
        if faces > MAX_MESH_FACES:
            raise ValueError(f"the selected instances exceed the insertion limit of {MAX_MESH_FACES} placed triangles")
        if not mesh.is_volume or not math.isfinite(mesh.volume) or count_degenerate_faces(mesh) or not trimesh_to_manifold(mesh)[1]:
            raise ValueError(f"{part.file} ({part.role}) must be a closed manifold solid")
        selected[part.file] = part.role

    missing = (roles or set()) - set(selected.values())
    if missing:
        raise ValueError(f"submission.json is missing these assembled roles: {', '.join(sorted(missing))}")
    result = []
    seen = set()
    for index, instance in enumerate(ctx.sub.instances):
        if instance.file not in selected:
            continue
        pose = (instance.file, tuple(instance.translate_mm), _insertion_angles(instance.rotate_deg))
        if pose in seen:
            raise ValueError(f"instance {index} duplicates a placement of {instance.file}")
        seen.add(pose)
        if indices is not None:
            if index not in indices:
                continue
            if any(degrees % 90 for degrees in pose[2]):
                raise ValueError(f"instance {index} needs a quarter-turn pose for assembly motion")
        vertices, scale = _integer_grid(np.asarray(ctx.meshes[instance.file].vertices))
        if any(instance.rotate_deg):
            rotation, unit = _insertion_rotation(instance.rotate_deg)
            vertices = vertices @ rotation
            scale *= unit
        result.append(_PlacedMember(index, selected[instance.file], vertices, scale))
    return result


def _check_insertion_poses(
    ctx: Context, members: list[_PlacedMember], seat: np.ndarray, half: np.ndarray, offset: np.ndarray,
) -> None:
    """Verify an outside start and plausible coordinates, independently of collision.

    A real gap beside an angled edge can miss the entire group box. In that
    case check the path bounds in the local axes of each rotated member.
    """
    def reaches(ends: np.ndarray, extent: np.ndarray, lower: np.ndarray, upper: np.ndarray) -> bool:
        return bool(np.all((ends.max(axis=0) + extent >= lower) & (ends.min(axis=0) - extent <= upper)))

    exact = np.frompyfunc(Fraction, 1, 1)
    center, radius, travel = np.asarray(exact(np.vstack((seat, half, offset))))
    start = center + travel
    bounds = np.array([
        np.stack((member.vertices.min(axis=0), member.vertices.max(axis=0))) * Fraction(1, member.scale)
        + exact(ctx.sub.instances[member.index].translate_mm)
        for member in members
    ])
    lo, hi = bounds[:, 0].min(axis=0), bounds[:, 1].max(axis=0)
    if not np.any((start - radius >= hi) | (start + radius <= lo)):
        raise ValueError("the entire item must start outside the assembled bounds. Increase incoming_offset_mm")
    path = np.vstack((start, center))
    if reaches(path, radius, lo, hi):
        return
    for member in members:
        instance = ctx.sub.instances[member.index]
        if all(degrees % 90 == 0 for degrees in _insertion_angles(instance.rotate_deg)):
            continue
        axes, scale = _insertion_rotation(instance.rotate_deg)
        local = (path - exact(instance.translate_mm)) @ axes.T
        lower, upper = exact(ctx.meshes[instance.file].bounds) * scale
        if reaches(local, abs(axes) @ radius, lower, upper):
            return
    raise ValueError("the path misses the assembled bounds. Check seated_center_mm and incoming_offset_mm in assembly XYZ")


def _insertion_witness(
    vertices: np.ndarray, faces: np.ndarray, shift: np.ndarray, half: np.ndarray, center: np.ndarray, hit: _Interference,
) -> tuple[float | None, tuple[float, float, float]]:
    """Measure just the witness pose. A rounded-away Boolean cannot overrule the continuous test."""
    point = hit.point
    if hasattr(m3d, "Mesh64"):
        member = m3d.Manifold(m3d.Mesh64(vertices, np.ascontiguousarray(faces, dtype=np.uint64)))
    else:
        member = m3d.Manifold(m3d.Mesh(vertices.astype(np.float32), np.ascontiguousarray(faces, dtype=np.uint32)))
    overlap = member.translate(shift) ^ m3d.Manifold.cube(2 * half, center=True)
    measured = float(overlap.volume()) if overlap.status() == m3d.Error.NoError else math.nan
    volume = measured if math.isfinite(measured) and measured > 0 else None
    if volume is not None:
        bounds = np.asarray(overlap.bounding_box()).reshape(2, 3)
        # Use the center for rectangular overlaps. In a concave part the
        # same marker could land in a hole, so keep the surface point.
        if math.isclose(volume, float(np.prod(bounds[1] - bounds[0])), rel_tol=1e-12):
            point = center + bounds.mean(axis=0)
    return volume, (float(point[0]), float(point[1]), float(point[2]))


def insertion_path(ctx: Context, pr: Probe, where: str) -> Iterator[Finding]:
    """Check an axis-aligned held box (size_mm) from seated_center_mm + incoming_offset_mm to its seat against all roles already_in_place."""
    seat = np.array(pr.params["seated_center_mm"], dtype=float)
    half = np.array(pr.params["size_mm"], dtype=float) / 2
    offset = np.array(pr.params["incoming_offset_mm"], dtype=float)
    roles = set(pr.params["already_in_place"])
    try:
        with np.errstate(over="raise", invalid="raise"):
            members = _placed_members(ctx, roles=roles)
            _check_insertion_poses(ctx, members, seat, half, offset)
            # From outside, any positive solid overlap must cross a boundary
            # triangle through the box interior, even if the seat is enclosed.
            hits = []
            for member in members:
                inst = ctx.sub.instances[member.index]
                shift = np.asarray(inst.translate_mm, dtype=float)
                faces = ctx.meshes[inst.file].faces
                hit = _insertion_hits(member, faces, shift, seat, half, offset)
                if hit is not None:
                    delta = offset * float(1 - hit.witness)
                    vertices = np.asarray(member.vertices / member.scale, dtype=float, order="C")
                    volume, location = _insertion_witness(vertices, faces, shift - seat - delta, half, seat + delta, hit)
                    hits.append((member.index, member.role, hit, volume, location))
    except (ArithmeticError, ValueError, RuntimeError) as exc:
        message = f"Could not verify insertion because {exc}"
        yield Finding(
            pr.type,
            False,
            f"{where}: {message}",
            plain=message + ".",
            fix="Check the part meshes, roles and placements, then give the full size and both poses in assembly coordinates.",
        )
        return

    checked = [member.index for member in members]
    if not hits:
        yield Finding(
            pr.type,
            True,
            f"The declared envelope clears {plural(len(checked), 'selected instance')} along the straight path, including both endpoints.",
            hint={"checked_instances": checked},
        )
        return
    length = math.hypot(*offset)
    for i, role, hit, volume, location in hits:
        first, last = float(hit.enter) * length, float(hit.leave) * length
        travel = float(hit.witness) * length
        position = ", ".join(f"{x:.12g}" for x in location)
        message = f"Instance {i} ({role}) blocks the held item after {first:.15g} mm of travel"
        amount = f"by {volume:.12g} mm^3 " if volume is not None else ""
        details = f"At {travel:.15g} mm, the solids overlap {amount}near ({position}) mm"
        if volume is None:
            details += ". The overlap volume could not be measured reliably"
        yield Finding(
            pr.type,
            False,
            f"{message}. {details}.",
            ctx.sub.instances[i].file,
            volume,
            0.0,
            location=location,
            hint={
                "checked_instances": checked,
                "instance": i,
                "role": role,
                "surface_interval_mm": [first, last],
                "witness_travel_mm": travel,
            },
            plain=f"{message} near ({position}) mm.",
            fix=(
                f"Make room at the seat and along the path. If the seat clears, insert the item before fitting {role!r} "
                "and check that later step separately."
            ),
        )


PROBES["insertion_path"] = insertion_path


def _motion_measurements(ctx: Context, moving: int, fixed: list[int], delta: list[float], axis: int) -> Motion:
    members = _placed_members(ctx, indices={moving, *fixed})
    shifts = [ctx.sub.instances[m.index].translate_mm for m in members]
    path, unit = _integer_grid(np.asarray([delta, *shifts], dtype=float))
    scale = max(unit, *(m.scale for m in members))
    if scale > 1 << 128:
        raise ValueError("the path or mesh exceeds 128 fractional bits of coordinate precision")
    path *= scale // unit
    solids = {}
    for m, shift in zip(members, path[1:], strict=True):
        mesh = ctx.meshes[ctx.sub.instances[m.index].file]
        points = m.vertices * (scale // m.scale) + shift
        if np.max(np.abs(points)) > (1 << 26) * scale:
            raise ValueError(f"instance {m.index} exceeds the supported assembly coordinate range")
        solids[m.index] = points[mesh.faces]
    return measure_motion(solids, moving, axis, path[0, axis], scale)


def assembly_motion(ctx: Context, pr: Probe, where: str) -> Iterator[Finding]:
    """Check travel, removal or obstruction of one moving_instance along an assembly axis against explicit fixed_instances."""
    params = pr.params
    moving, fixed = params["moving_instance"], list(params["fixed_instances"])
    delta, intent = params["translate_mm"], params["intent"]
    axis = next(i for i, v in enumerate(delta) if v)
    direction = ("+" if delta[axis] > 0 else "-") + "XYZ"[axis]
    length = abs(delta[axis])
    method = params.get("joining_method")
    note = f" Declared joining method {method!r} was not tested." if method else ""
    roles = {p.file: p.role for p in ctx.sub.parts}
    names = {i: ctx.sub.instances[i].file for i in [moving, *fixed] if i < len(ctx.sub.instances)}
    hint = {
        "intent": intent, "moving_instance": moving, "fixed_instances": fixed,
        "direction": direction, "travel_mm": length, "joining_method": method,
        "instances": [{"index": i, "file": file, "role": roles.get(file)} for i, file in names.items()],
    }
    try:
        with np.errstate(over="raise", invalid="raise"):
            result = _motion_measurements(ctx, moving, fixed, delta, axis)
    except (ArithmeticError, ValueError, RuntimeError) as exc:
        message = f"Could not verify the {length} mm {direction} path of instance {moving} because {exc}.{note}"
        yield Finding(
            pr.type, False, f"{where}: {message}", hint={**hint, "status": "inconclusive"},
            plain=message, fix="Check the indices, quantities and poses. Use closed solids within the motion limits.",
        )
        return

    hint.update(
        start_margin_mm=result.start_margin_mm, exit_margin_mm=result.exit_margin_mm,
        blockers=[
            {**asdict(b), "file": names[b.instance], "role": roles[names[b.instance]], "interval_mm": list(b.interval_mm)}
            for b in result.blockers
        ],
    )
    subject = f"Instance {moving} ({roles[names[moving]]})"
    installed = "instance " + str(fixed[0]) if len(fixed) == 1 else "instances " + ", ".join(map(str, fixed))
    path = f"{length} mm along {direction} with {installed} installed"
    first = next(iter(result.blockers), None)
    if first is not None:
        obstacle = f"instance {first.instance} ({roles[names[first.instance]]})"
        if first.include_start:
            status, ok = "initial_overlap", False
            hint["clear_travel_mm"] = None
            message = f"{subject} already overlaps {obstacle} before moving {path}."
            fix = "Correct the assembled pose before checking motion."
        else:
            status, ok = "blocked", intent == "retain"
            hint["clear_travel_mm"] = first.interval_mm[0]
            message = f"{subject} cannot move {path}. It hits {obstacle} after {first.interval_mm[0]} mm."
            fix = "Make room along the path or check the operation before fitting the blocking part."
        amount = f" of {first.overlap_mm3:.12g} mm^3" if first.overlap_mm3 is not None else ""
        if first.point_mm is None:
            message += f" Overlap{amount}. See the exact witness in the JSON report."
        else:
            position = ", ".join(str(v) for v in first.point_mm)
            message += f" Overlap{amount} at {first.witness_travel_mm} mm of travel near ({position}) mm."
    else:
        hint["clear_travel_mm"] = length
        message = f"{subject} moves freely for {path}."
        if result.start_margin_mm > 0:
            status, ok = "inconclusive", False
            message += " It starts beyond the selected group, so this path cannot demonstrate release."
            fix = "Start from the assembled pose and select the installed members of the joint."
        elif result.exit_margin_mm > 0:
            status, ok = "clear_exit", intent != "retain"
            message += f" It fully exits with {result.exit_margin_mm:.15g} mm to spare along {direction}."
            fix = "Check the joint and model the geometry that should stop this motion."
        else:
            status, ok = "clear_short", intent == "travel"
            message += " This distance does not establish complete exit or retention."
            fix = "Extend the path until the whole moving part would pass the selected group."
    hint["status"] = status
    yield Finding(
        pr.type, ok, message + note, names[moving], first.overlap_mm3 if first else None,
        location=first.point_mm if first else None, hint=hint,
        plain=None if ok else message + note, fix=None if ok else fix,
    )


PROBES["assembly_motion"] = assembly_motion


def fastener_stack(ctx: Context, pr: Probe, where: str) -> Iterator[Finding]:
    """Check one joint's declared under-head screw length against its stack, insertion limit, optional gap and minimum engagement."""
    params = pr.params
    joint = params["joint"]
    where = f"{where} (fastener_stack) joint {joint!r}"
    matches = [f for f in ctx.sub.fastener_list if f.joint == joint]
    if len(matches) != 1:
        raise SpecError(f"{where}: expected exactly one fasteners entry in submission.json, found {len(matches)}")
    screw = matches[0]
    length = screw.under_head_length(where)
    # Work in decimal mm (8.3 - 2.8 seats at exactly 5.5). The allowed finite
    # inputs span at most 309 integer places and 324 fractional places.
    stack = Decimal(str(params["stack_mm"]))
    depth = Decimal(str(params["usable_depth_mm"]))
    gap = Decimal(str(params["gap_mm"])) if "gap_mm" in params else None
    minimum = Decimal(str(params["min_engagement_mm"])) if "min_engagement_mm" in params else None
    with localcontext(DecimalContext(prec=640)):
        reach = max(Decimal(0), length - stack)
        engagement = min(reach, depth)
        proud = reach - engagement
        obstruction = max(Decimal(0), proud - gap) if gap is not None else None
        short = max(Decimal(0), minimum - engagement) if minimum is not None else None
    # Keep a nonzero discrepancy from vanishing in the numeric JSON hints.
    if any(value and float(value) < sys.float_info.min for value in (proud, obstruction, engagement, short)):
        raise SpecError(f"{where}: calculated distance is outside the supported decimal precision")

    source = "measured stop" if params["depth_source"] == "measured_stop" else "external insertion limit"
    message = (
        f"{joint} ({screw.quantity} x {screw.spec}) needs {reach} mm of insertion "
        f"({length} mm under head, {stack} mm stack). At the {depth} mm {source}, "
        f"seating shortfall is {proud} mm and available engagement is {engagement} mm."
    )
    if gap is not None:
        message += f" Gap {gap} mm, obstruction {obstruction} mm."
    if minimum is not None:
        message += f" Minimum engagement {minimum} mm, shortfall {short} mm."

    plain = fix = None
    if proud:
        plain = (
            f"The {length} mm screw at {joint} cannot seat. With {stack} mm of stack and the {depth} mm {source}, "
            f"it stands {proud} mm proud."
        )
        if gap is not None:
            plain += f" The {gap} mm gap leaves {obstruction} mm of obstruction."
        fix = "Choose a shorter screw and recheck the available engagement."
    elif short:
        plain = (
            f"The {length} mm screw at {joint} can seat. After {stack} mm of stack it has "
            f"{engagement} mm of engagement, {short} mm short of the {minimum} mm minimum."
        )
        fix = f"Choose a longer screw and keep insertion at or below {depth} mm."
    yield Finding(
        pr.type, not proud and not short, message,
        hint={
            **params, "spec": screw.spec, "quantity": screw.quantity, "length_mm": screw.length_mm,
            "seating_shortfall_mm": float(proud), "obstruction_mm": float(obstruction) if obstruction is not None else None,
            "engagement_mm": float(engagement), "engagement_shortfall_mm": float(short) if short is not None else None,
        },
        plain=plain, fix=fix,
    )


PROBES["fastener_stack"] = fastener_stack


def _part_probe(ctx: Context, pr: Probe, where: str, fn: ProbeFn) -> Iterator[Finding]:
    roles = [part.role for part in ctx.sub.parts]
    if pr.role is None and len(ctx.sub.parts) > 1:
        raise SpecError(f"{where} ({pr.type}).role is required to select a part in a multi-part submission")
    if pr.type != "sweep_clearance":
        for key, role in (("role", pr.role), ("other_role", pr.params.get("other_role"))):
            if role is not None and roles.count(role) > 1:
                raise SpecError(f"{where} ({pr.type}).{key} '{role}' matches multiple parts; use a unique role")
    part = ctx.sub.part_for_role(pr.role)
    mesh = ctx.meshes.get(part.file) if part is not None else None
    if part is None or mesh is None:
        yield Finding(
            pr.type, False, f"{where}: no loaded part with role '{pr.role}'", tier=1,
            plain=(f"The brief's {pr.type} check is for the part with role '{pr.role}', but no part has that role."
                   if part is None else f"The brief's {pr.type} check could not load {part.file}."),
            fix=(f"Give a part role '{pr.role}' in submission.json, or change the role in the brief."
                 if part is None else "Fix the mesh load error and check again."),
        )
        return
    yield from fn(ctx, pr, mesh, part.file)


def run_probes(ctx: Context) -> list[Finding]:
    out: list[Finding] = []
    joints: set[str] = set()
    if sum(isinstance(p, Probe) and p.type == "assembly_motion" for p in ctx.brief.probes) > MAX_MOTION_PROBES:
        raise SpecError(f"a brief supports at most {MAX_MOTION_PROBES} assembly_motion probes")
    for index, pr in enumerate(ctx.brief.probes):
        where = f"probes[{index}]"
        validate_probe(pr, where, min_clearance_mm=ctx.profile.min_clearance_mm)
        if pr.type == "fastener_stack":
            joint = pr.params["joint"]
            if joint in joints:
                raise SpecError(f"{where}: duplicate fastener_stack joint {joint!r}")
            joints.add(joint)
        out.extend(PROBES[pr.type](ctx, pr, where))
    return out


# --- Reproducibility (M002) ------------------------------------------------


def _copy_sources(src_root: Path, dst_root: Path) -> None:
    """Copy project source files (excluding git/venv/caches and existing mesh outputs) for clean rebuild."""
    skip_dirs = {".git", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache"}
    for item in src_root.iterdir():
        if item.name in skip_dirs:
            continue
        if item.is_symlink():
            continue
        if item.is_dir():
            shutil.copytree(
                item,
                dst_root / item.name,
                ignore=shutil.ignore_patterns(".git", "__pycache__", *(f"*{ext}" for ext in MESH_SUFFIXES)),
            )
        elif item.is_file() and item.suffix.lower() not in MESH_SUFFIXES:
            shutil.copy2(item, dst_root / item.name)


def _detect_rebuild_cmd(work: Path, ctx: Context) -> list[str] | None:
    if ctx.brief.rebuild_cmd:
        return list(ctx.brief.rebuild_cmd)
    if (work / "model.py").exists():
        return [sys.executable, "model.py"]
    if (work / "model.scad").exists() and len(ctx.sub.parts) == 1:
        scad = shutil.which("openscad")
        if scad:
            return [scad, "-o", ctx.sub.parts[0].file, "model.scad"]
    return None


def rebuild(ctx: Context, timeout_s: int = 300) -> Finding:
    """M002 compares volume, ordered XYZ extents and minimum Z, not full geometry or feature placement."""
    if not ctx.meshes:
        return Finding("M002", False, "no valid meshes to compare against rebuild", tier=1)
    with tempfile.TemporaryDirectory() as td:
        work = Path(td).resolve()
        _copy_sources(ctx.sub.root, work)
        for part in ctx.sub.parts:
            # Declared outputs must be regenerated, never compared against a copied original
            # (_copy_sources keeps .step/.stp so model.py can read vendor CAD inputs).
            declared = (work / part.file).resolve()
            if declared.is_relative_to(work) and declared.is_file():
                try:
                    declared.unlink()
                except OSError as e:
                    return Finding("M002", False, f"cannot clear declared output {part.file} before rebuild: {e}", tier=1)
        # Snapshot what was copied in, so the by-name fallback below never mistakes an untouched copied file
        # (e.g. a same-named vendor/part.step) for a rebuilt output.
        copied_mtimes = set()
        for path in work.rglob("*"):
            if path.is_file() and not path.is_symlink():
                info = path.stat()
                copied_mtimes.add((info.st_dev, info.st_ino, info.st_mtime_ns))

        cmd = _detect_rebuild_cmd(work, ctx)
        if cmd is None:
            if not (work / "model.scad").exists() and ctx.sub.root.is_dir():
                sc_files = sorted(
                    p.name
                    for p in ctx.sub.root.iterdir()
                    if p.is_file() and p.suffix.lower() in {".sc", ".solidcraft"}
                )
                if sc_files:
                    sc_name = sc_files[0]
                    if shutil.which("solidcraft-cli") is None:
                        return Finding(
                            "M002",
                            False,
                            f"SolidCraft design file '{sc_name}' detected, but 'solidcraft-cli' is not installed "
                            f"and no rebuild_cmd is configured — set rebuild_cmd in the brief to your "
                            f"solidcraft-cli export command (and install solidcraft-cli if that command uses it)",
                            tier=1,
                        )
                    return Finding(
                        "M002",
                        False,
                        f"SolidCraft design file '{sc_name}' detected, but no rebuild_cmd is set in the brief — "
                        f"set rebuild_cmd in the brief to your solidcraft-cli export command",
                        tier=1,
                    )
            return Finding("M002", False, "no model.py (or rebuild_cmd / model.scad)", tier=1)
        try:
            r = subprocess.run(cmd, cwd=work, capture_output=True, text=True, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return Finding("M002", False, f"rebuild timed out after {timeout_s}s", tier=1)
        except OSError as e:
            return Finding("M002", False, f"rebuild command error: {e}", tier=1)
        if r.returncode != 0:
            err_tail = (r.stderr or r.stdout).strip()[-200:]
            return Finding("M002", False, f"rebuild failed: {err_tail}", tier=1)

        def output_identity(path: Path) -> tuple[int, int] | None:
            try:
                resolved = path.resolve(strict=True)
                if not resolved.is_relative_to(work) or resolved != Path(os.path.abspath(path)) or not resolved.is_file():
                    return None
                info = resolved.stat()
            except (OSError, RuntimeError):
                return None
            if (info.st_dev, info.st_ino, info.st_mtime_ns) in copied_mtimes:
                return None
            return info.st_dev, info.st_ino

        outputs: dict[str, Path] = {}
        reserved: set[tuple[int, int]] = set()
        missing: dict[str, list[str]] = {}
        for name in ctx.meshes:
            identity = output_identity(work / name)
            if identity is None or identity in reserved:
                missing.setdefault(Path(name).name, []).append(name)
            else:
                outputs[name] = work / name
                reserved.add(identity)
        if missing:
            candidates: dict[str, dict[tuple[int, int], Path]] = {}
            for path in work.rglob("*"):
                if path.name in missing:
                    identity = output_identity(path)
                    if identity is not None and identity not in reserved:
                        candidates.setdefault(path.name, {})[identity] = path
            for basename, names in missing.items():
                matches = candidates.get(basename, {})
                if not matches:
                    return Finding("M002", False, f"rebuild did not produce {names[0]}", tier=1)
                if len(names) != 1 or len(matches) != 1:
                    return Finding("M002", False, f"ambiguous rebuild outputs for {', '.join(names)}", tier=1)
                identity, output = next(iter(matches.items()))
                if identity in reserved:
                    return Finding("M002", False, f"rebuild did not produce {names[0]}", tier=1)
                reserved.add(identity)
                outputs[names[0]] = output

        worst_vol = 0.0
        worst_dim = 0.0
        worst_z = 0.0
        for f, m in ctx.meshes.items():
            try:
                rebuilt = load_mesh_strict(outputs[f])
            except Exception as e:
                return Finding("M002", False, f"rebuilt {f} invalid: {e}", f, tier=1)
            v = abs(float(rebuilt.volume))
            ref_v = max(abs(float(m.volume)), 1e-9)
            worst_vol = max(worst_vol, abs(v - ref_v) / ref_v)
            dim_diff = float(np.max(np.abs(rebuilt.extents - m.extents)))
            worst_dim = max(worst_dim, dim_diff)
            worst_z = max(worst_z, abs(float(rebuilt.bounds[0, 2] - m.bounds[0, 2])))
        ok = worst_vol <= 0.01 and worst_dim <= 0.5 and worst_z <= BED_TOL_MM
        value, limit = worst_vol, 0.01
        if worst_z > BED_TOL_MM:
            value, limit = worst_z, BED_TOL_MM
        elif worst_dim > 0.5:
            value, limit = worst_dim, 0.5
        return Finding(
            "M002",
            ok,
            f"rebuild volume drift {worst_vol:.2%} (limit 1%), ordered XYZ extent drift {worst_dim:.2f} mm (limit 0.5 mm), "
            f"Z minimum drift {worst_z:.3f} mm (limit {BED_TOL_MM:g} mm); not a full geometry comparison",
            None,
            round(value, 4),
            limit,
            tier=1,
        )
