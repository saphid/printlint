"""Task-specific geometric probes, declared in the brief: [[probes]] type = "..."."""

from __future__ import annotations

import math
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Iterator

import numpy as np
import shapely
import trimesh
from shapely.geometry import MultiPoint, Point, Polygon

from .geometry import load_mesh_strict, min_surface_distance, slice_xy_polygon
from .rules import Context, Finding, placed_instances
from .spec import MESH_SUFFIXES, Probe

ProbeFn = Callable[[Context, Probe, trimesh.Trimesh, str], Iterator[Finding]]
PROBES: dict[str, ProbeFn] = {}


def probe(name: str) -> Callable[[ProbeFn], ProbeFn]:
    def deco(fn: ProbeFn) -> ProbeFn:
        PROBES[name] = fn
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
        for a, b in zip(dedup, dedup[1:]):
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

    # Track hole candidates per (u, v) cluster: [u, v, min_d, h_list]
    found: list[list] = []
    for h, sec in zip(heights, sections):
        if sec is None:
            continue
        for poly in sec.polygons_full:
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
        for h, sec in zip(heights, sections):
            if sec is None:
                continue
            for poly in sec.polygons_full:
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
            for poly in sec.polygons_full:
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
                    l = find_near(pts[j, 0] + ox, pts[j, 1] + oy, {i, j, k})
                    if l is not None:
                        return [holes[i], holes[j], holes[k], holes[l]]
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
        ok_sorted = all(l - 0.05 <= e <= h + 0.05 for e, l, h in zip(ex, lo, hi))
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

    yield Finding("dims", ok, "; ".join(notes) if notes else f"extents {[round(e, 1) for e in raw_ex]}", name, tier=1)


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


@probe("cavity")
def cavity(ctx: Context, pr: Probe, mesh: trimesh.Trimesh, name: str) -> Iterator[Finding]:
    """Internal open pocket/bay: proves a contiguous clear rectangular volume [lx, ly, lz] fits inside the cavity."""
    need_dims = [float(v) for v in pr.params["min_size_mm"]]
    if len(need_dims) != 3:
        yield Finding("cavity", False, "min_size_mm must be [lx, ly, lz]", name, tier=1)
        return
    need_w, need_l = sorted((need_dims[0], need_dims[1]))
    need_h = need_dims[2]
    tol = float(pr.params.get("tol_mm", 0.15))

    zmin, zmax = float(mesh.bounds[0][2]), float(mesh.bounds[1][2])
    span_z = zmax - zmin
    if span_z < need_h - tol:
        yield Finding("cavity", False, f"part height {span_z:.1f} mm < required cavity height {need_h:.1f} mm", name, tier=1)
        return

    inset = min(0.25, span_z * 0.05)
    target_step = min(1.0, max(0.25, need_h / 6.0))
    n_levels = min(120, max(8, int(math.ceil((span_z - 2.0 * inset) / target_step)) + 1))
    zs = np.linspace(zmin + inset, zmax - inset, n_levels)
    dz = float(zs[1] - zs[0]) if len(zs) > 1 else span_z

    # Track contiguous XY-aligned eroded bay runs: list of (z_start, z_last, eroded_geom, eff_w, eff_l)
    active: list[tuple[float, float, shapely.Geometry, float, float]] = []
    max_depth = 0.0
    best_xy = (0.0, 0.0)
    r_erode = max(0.0, (need_w - tol) * 0.5 - 1e-4)

    for z in zs:
        solid = slice_xy_polygon(mesh, float(z))
        level_hits: list[tuple[shapely.Geometry, float, float]] = []
        if not solid.is_empty:
            cav = solid.convex_hull.difference(solid)
            for g in ([cav] if isinstance(cav, Polygon) else getattr(cav, "geoms", [])):
                if not isinstance(g, Polygon) or g.area < (need_w * need_l) * 0.5:
                    continue
                eroded = g.buffer(-r_erode) if r_erode > 0 else g
                if eroded.is_empty:
                    continue
                # Accept Polygon, LineString (exact width!), or Point (exact square!) eroded cores
                mrr = eroded.minimum_rotated_rectangle
                if isinstance(mrr, Polygon):
                    xs, ys = mrr.exterior.coords.xy
                    edges = sorted(float(math.hypot(xs[i + 1] - xs[i], ys[i + 1] - ys[i])) for i in range(4))
                    eff_wid = edges[0] + 2.0 * r_erode
                    eff_len = edges[-1] + 2.0 * r_erode
                else:
                    bx0, by0, bx1, by1 = eroded.bounds
                    span_e = math.hypot(bx1 - bx0, by1 - by0)
                    eff_wid = 2.0 * r_erode
                    eff_len = span_e + 2.0 * r_erode
                if eff_len >= need_l - tol and eff_wid >= need_w - tol:
                    level_hits.append((eroded, eff_wid, eff_len))

        next_active: list[tuple[float, float, shapely.Geometry, float, float]] = []
        for er, ew, el in level_hits:
            matched_start: float | None = None
            er_buf = er.buffer(0.05)
            for zs0, _, prev_er, _, _ in active:
                if not prev_er.buffer(0.05).intersection(er_buf).is_empty:
                    matched_start = zs0 if matched_start is None else min(matched_start, zs0)
            z_start = matched_start if matched_start is not None else float(z)
            span_run = float(z) - z_start + (0.5 * dz if matched_start is not None else 0.0)
            if span_run > max_depth:
                max_depth = span_run
                best_xy = (ew, el)
            next_active.append((z_start, float(z), er, ew, el))
        active = next_active

    ok = max_depth >= need_h - tol
    yield Finding(
        "cavity",
        ok,
        f"clear bay {best_xy[0]:.1f}x{best_xy[1]:.1f}x{max_depth:.1f} mm vs required {need_w:g}x{need_l:g}x{need_h:g} mm",
        name,
        round(max_depth, 2),
        need_h,
        tier=1,
    )


@probe("clearance")
def clearance_probe(ctx: Context, pr: Probe, mesh: trimesh.Trimesh, name: str) -> Iterator[Finding]:
    """Minimum surface gap between print-in-place bodies (same STL) or between two assembled roles."""
    lo = float(pr.params.get("min_mm", ctx.profile.min_clearance_mm))
    hi = float(pr.params.get("max_mm", 2.0))
    other_role = pr.params.get("other_role")

    if other_role is not None:
        placed = placed_instances(ctx)
        p_a = ctx.sub.part_for_role(pr.role)
        p_b = ctx.sub.part_for_role(other_role)
        if not p_a or not p_b:
            yield Finding("clearance", False, f"roles '{pr.role}'/'{other_role}' not found", name, tier=1)
            return
        m_a = next((m for lbl, m in placed if lbl.endswith(f":{p_a.file}")), None)
        m_b = next((m for lbl, m in placed if lbl.endswith(f":{p_b.file}")), None)
        if m_a is None or m_b is None:
            yield Finding("clearance", False, "assembly_instances missing for clearance roles", name, tier=1)
            return
        gap = min_surface_distance(m_a, m_b, n_points=1200)
        ok = lo <= gap <= hi
        yield Finding("clearance", ok, f"{p_a.file} <-> {p_b.file} gap {gap:.2f} mm (want {lo:g}..{hi:g})", name, round(gap, 3), lo, tier=1)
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


def run_probes(ctx: Context) -> list[Finding]:
    out: list[Finding] = []
    for pr in ctx.brief.probes:
        fn = PROBES.get(pr.type)
        if fn is None:
            out.append(Finding(pr.type, False, f"unknown probe type '{pr.type}'", tier=1))
            continue
        part = ctx.sub.part_for_role(pr.role)
        mesh = ctx.meshes.get(part.file) if part else None
        if mesh is None:
            out.append(Finding(pr.type, False, f"no part with role '{pr.role}'", tier=1))
            continue
        out.extend(fn(ctx, pr, mesh, part.file))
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
                ignore=shutil.ignore_patterns(".git", "__pycache__", "*.stl", "*.3mf", "*.obj"),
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
    """M002: re-running the CAD source (model.py / rebuild_cmd) reproduces every mesh's volume (<= 1%) and extents (<= 0.5 mm)."""
    if not ctx.meshes:
        return Finding("M002", False, "no valid meshes to compare against rebuild", tier=1)
    with tempfile.TemporaryDirectory() as td:
        work = Path(td)
        _copy_sources(ctx.sub.root, work)
        cmd = _detect_rebuild_cmd(work, ctx)
        if cmd is None:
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

        worst_vol = 0.0
        worst_dim = 0.0
        for f, m in ctx.meshes.items():
            out = work / f
            if not out.exists():
                out = next(work.rglob(Path(f).name), None)  # type: ignore[assignment]
            if out is None or not out.exists():
                return Finding("M002", False, f"rebuild did not produce {f}", tier=1)
            try:
                rebuilt = load_mesh_strict(out)
            except Exception as e:
                return Finding("M002", False, f"rebuilt {f} invalid: {e}", f, tier=1)
            v = abs(float(rebuilt.volume))
            ref_v = max(abs(float(m.volume)), 1e-9)
            worst_vol = max(worst_vol, abs(v - ref_v) / ref_v)
            dim_diff = float(np.max(np.abs(np.sort(rebuilt.extents) - np.sort(m.extents))))
            worst_dim = max(worst_dim, dim_diff)
        ok = worst_vol <= 0.01 and worst_dim <= 0.5
        return Finding(
            "M002",
            ok,
            f"rebuild volume drift {worst_vol:.2%}, extent drift {worst_dim:.2f} mm",
            None,
            round(worst_vol, 4),
            0.01,
            tier=1,
        )
