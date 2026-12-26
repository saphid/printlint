"""G001–G009 G-code readback and layer connectivity checks."""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right
from pathlib import Path

import numpy as np
import shapely
from scipy.sparse.csgraph import connected_components
from scipy.spatial import cKDTree
from scipy.spatial.distance import cdist
from shapely.geometry import Polygon
from shapely.ops import unary_union

from .._finding import Finding
from ..plain import mm, num, plural, printer_label, profile_label, where
from ..profiles import PRINTER_PROFILES, PrintProfile
from .metadata import _material_family, _normalize_printer_model
from .parser import GcodeAnalysis, ToolpathSegment, _segment_intersects_box, parse_gcode
from .preflight import run_preflight


def _sample_seg_points(seg: ToolpathSegment, step_mm: float = 1.2) -> list[tuple[float, float]]:
    """Sample points along a toolpath segment so long infill/perimeter lines match crossings accurately."""
    length = math.hypot(seg.x1 - seg.x0, seg.y1 - seg.y0)
    if length <= step_mm:
        return [(0.5 * (seg.x0 + seg.x1), 0.5 * (seg.y0 + seg.y1))]
    n = max(2, min(512, int(math.ceil(length / step_mm)) + 1))
    return [
        (seg.x0 + (seg.x1 - seg.x0) * (k / (n - 1)), seg.y0 + (seg.y1 - seg.y0) * (k / (n - 1)))
        for k in range(n)
    ]


def _extract_closed_polys(segs: list[ToolpathSegment], gap_tol_mm: float = 1.2) -> list[Polygon]:
    """Chain perimeter segments on a single layer into closed Shapely polygons."""
    if not segs:
        return []
    chains: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    for s in segs:
        if cur and math.hypot(s.x0 - cur[-1][0], s.y0 - cur[-1][1]) <= gap_tol_mm:
            cur.append((s.x1, s.y1))
        else:
            if cur:
                chains.append(cur)
            cur = [(s.x0, s.y0), (s.x1, s.y1)]
    if cur:
        chains.append(cur)

    closed: list[list[tuple[float, float]]] = []
    open_chains: list[list[tuple[float, float]]] = []
    for ch in chains:
        if len(ch) >= 3 and math.hypot(ch[0][0] - ch[-1][0], ch[0][1] - ch[-1][1]) <= gap_tol_mm:
            closed.append(ch)
        else:
            open_chains.append(ch)

    # Greedily stitch any split open chains whose endpoints meet within gap_tol_mm
    if 1 < len(open_chains) <= 256:
        while len(open_chains) > 1:
            a = open_chains[0]
            best_idx = -1
            best_dist = gap_tol_mm
            best_mode = 0  # 0: a+b, 1: a+rev(b), 2: b+a, 3: rev(b)+a
            for idx in range(1, len(open_chains)):
                b = open_chains[idx]
                cands = (
                    (math.hypot(a[-1][0] - b[0][0], a[-1][1] - b[0][1]), 0),
                    (math.hypot(a[-1][0] - b[-1][0], a[-1][1] - b[-1][1]), 1),
                    (math.hypot(a[0][0] - b[-1][0], a[0][1] - b[-1][1]), 2),
                    (math.hypot(a[0][0] - b[0][0], a[0][1] - b[0][1]), 3),
                )
                for d, mode in cands:
                    if d <= best_dist:
                        best_dist = d
                        best_idx = idx
                        best_mode = mode
            if best_idx != -1:
                b = open_chains.pop(best_idx)
                if best_mode == 0:
                    merged = a + b[1:]
                elif best_mode == 1:
                    merged = a + list(reversed(b))[1:]
                elif best_mode == 2:
                    merged = b + a[1:]
                else:
                    merged = list(reversed(b)) + a[1:]
                if len(merged) >= 3 and math.hypot(merged[0][0] - merged[-1][0], merged[0][1] - merged[-1][1]) <= gap_tol_mm:
                    closed.append(merged)
                    open_chains.pop(0)
                else:
                    open_chains[0] = merged
            else:
                # No match for open_chains[0]; drop it so remaining open chains can still stitch
                open_chains.pop(0)

    polys: list[Polygon] = []
    for ch in closed:
        try:
            poly = Polygon(ch)
            if not poly.is_valid:
                poly = poly.buffer(0)
        except Exception:
            continue
        if poly.is_empty:
            continue
        geoms = [poly] if isinstance(poly, Polygon) else list(getattr(poly, "geoms", ()))
        for g in geoms:
            if isinstance(g, Polygon) and g.area > 0.5:
                polys.append(g)
    return polys


def _layer_footprint(segs: list[ToolpathSegment], gap_tol_mm: float = 1.2) -> shapely.Geometry | None:
    """Reconstruct the enclosed XY solid footprint (with holes) from one layer's perimeter loops."""
    outer_segs = [s for s in segs if s.role == "outer_wall"]
    using_outer = bool(outer_segs)
    wall_segs = outer_segs if using_outer else [s for s in segs if s.role == "perimeter"]
    polys = _extract_closed_polys(wall_segs, gap_tol_mm=gap_tol_mm)
    if not polys:
        return None

    polys.sort(key=lambda p: p.area, reverse=True)
    footprint: shapely.Geometry | None = None
    seen_walls: list[Polygon] = []
    for p in polys:
        # Skip duplicate loops so symmetric_difference cannot self-cancel
        if any(
            abs(p.area - w.area) <= 0.05 * max(p.area, w.area)
            and p.symmetric_difference(w).area <= 0.05 * p.area
            for w in seen_walls
        ):
            continue
        if not using_outer:
            # When only generic perimeter labels exist, skip concentric inner walls (~0.4-0.8 mm inset)
            rep_pt = p.representative_point()
            if any(w.contains(rep_pt) and w.exterior.buffer(0.9).covers(p.exterior) for w in seen_walls):
                seen_walls.append(p)
                continue
        seen_walls.append(p)
        try:
            footprint = p if footprint is None else footprint.symmetric_difference(p)
        except Exception:
            continue
    return footprint if footprint is not None and not footprint.is_empty else None


_MIN_GAP_SAMPLES = 5


def _significant_gap(unsupported: int, total: int) -> bool:
    return unsupported == total or (unsupported >= _MIN_GAP_SAMPLES and (unsupported / total >= 0.20 or unsupported >= 20))


def _gap_witness(points: np.ndarray, unsupported: list[int], xy_tol_mm: float) -> int | None:
    """Keep the noise floor for partial gaps, but never for an entirely unsupported component.

    Only sub-threshold gaps (at most 19 samples) need a component graph. Look for contact
    with the rest of this layer by nearest neighbor, not an all-pairs scan of the layer.
    """
    if not unsupported:
        return None
    if _significant_gap(len(unsupported), len(points)):
        return unsupported[0]
    gap = points[unsupported]
    _, components = connected_components(cdist(gap, gap) <= xy_tol_mm, directed=False)
    distances, _ = cKDTree(np.delete(points, unsupported, axis=0)).query(gap)
    anchored = set(components[distances <= xy_tol_mm])
    for sample, component in zip(unsupported, components, strict=True):
        if component not in anchored:
            return sample
    return None


def _crosses_sparse_infill(distances: np.ndarray, xy_tol_mm: float) -> bool:
    """Repeated crossings can support a line even if a few samples extend beyond the last grid line."""
    contacts = np.flatnonzero(distances <= xy_tol_mm)
    if len(contacts) < _MIN_GAP_SAMPLES:
        return False
    gaps = np.diff(contacts, prepend=-1, append=len(distances)) - 1
    return int(gaps.max(axis=0)) < _MIN_GAP_SAMPLES


def _check_layer_connectivity(
    analysis: GcodeAnalysis,
    *,
    z_window_mm: float = 0.45,
    xy_tol_mm: float = 1.6,
    max_first_z_mm: float = 0.45,
) -> list[tuple[float, float, float]]:
    """Verify deposition starts at the bed and subsequent layers have support within `z_window_mm`.

    Internal infill and bridge infill segments spanning sparse infill cells are considered
    supported when their endpoints or repeated crossings anchor on the previous layer, or their
    points lie inside the previous layer's enclosed perimeter footprint. Exterior walls, perimeters,
    supports, and unanchored segments outside the previous footprint are never exempted.
    """
    first = analysis.first_deposition
    floating: list[tuple[float, float, float]] = []
    if first and first.z > max_first_z_mm:
        floating.append((round(first.x0, 1), round(first.y0, 1), round(first.z, 2)))

    step_mm = min(1.2, xy_tol_mm * 0.75)
    by_z_segs: dict[float, list[ToolpathSegment]] = {}
    by_z_pts: dict[float, list[tuple[float, float]]] = {}
    by_z_seg_idx: dict[float, list[int]] = {}
    for seg in analysis.segments:
        if seg.feature == "brim" or seg.z <= 0.0:
            continue
        if first and first.in_model_block and not seg.in_model_block:
            continue
        segs_list = by_z_segs.setdefault(seg.z, [])
        s_idx = len(segs_list)
        segs_list.append(seg)
        pts = _sample_seg_points(seg, step_mm=step_mm)
        by_z_pts.setdefault(seg.z, []).extend(pts)
        by_z_seg_idx.setdefault(seg.z, []).extend([s_idx] * len(pts))

    zs = sorted(by_z_pts)

    footprint_cache: dict[float, shapely.Geometry | None] = {}

    def _get_footprint(layer_z: float) -> shapely.Geometry | None:
        if layer_z not in footprint_cache:
            footprint_cache[layer_z] = _layer_footprint(by_z_segs[layer_z])
        return footprint_cache[layer_z]

    for i in range(1, len(zs)):
        z = zs[i]
        if floating and floating[0][2] == z:
            continue
        prev_zs: list[float] = []
        prev_pts: list[tuple[float, float]] = []
        for j in range(i - 1, -1, -1):
            if z - zs[j] > z_window_mm:
                break
            prev_zs.append(zs[j])
            prev_pts.extend(by_z_pts[zs[j]])
        if not prev_pts:
            start_seg = by_z_segs[z][0]
            floating.append((round(start_seg.x0, 1), round(start_seg.y0, 1), round(z, 2)))
            continue
        tree = cKDTree(np.asarray(prev_pts, dtype=np.float64))
        curr = np.asarray(by_z_pts[z], dtype=np.float64)
        dists, _ = tree.query(curr, k=1)
        far = np.where(dists > xy_tol_mm)[0]
        if not len(far):
            continue

        segs_z = by_z_segs[z]
        seg_idx_z = by_z_seg_idx[z]

        # Separate non-infill far points (always unsupported) from infill/bridge far points
        infill_seg_ids: set[int] = set()
        non_infill_far: list[int] = []
        infill_far: list[int] = []
        for pt_idx in far:
            s_idx = seg_idx_z[int(pt_idx)]
            if segs_z[s_idx].role == "infill":
                infill_seg_ids.add(s_idx)
                infill_far.append(int(pt_idx))
            else:
                non_infill_far.append(int(pt_idx))

        # 1. Endpoint-anchored infill/bridge segments (both endpoints sit on prev_pts) are supported
        anchored_infill_segs: set[int] = set()
        if infill_seg_ids:
            infill_list = sorted(infill_seg_ids)
            end_pts = np.empty((len(infill_list) * 2, 2), dtype=np.float64)
            for k, s_idx in enumerate(infill_list):
                seg = segs_z[s_idx]
                end_pts[2 * k] = (seg.x0, seg.y0)
                end_pts[2 * k + 1] = (seg.x1, seg.y1)
            end_dists, _ = tree.query(end_pts, k=1)
            for k, s_idx in enumerate(infill_list):
                if end_dists[2 * k] <= xy_tol_mm and end_dists[2 * k + 1] <= xy_tol_mm:
                    anchored_infill_segs.add(s_idx)
                elif min(end_dists[2 * k], end_dists[2 * k + 1]) <= xy_tol_mm:
                    start = bisect_left(seg_idx_z, s_idx)
                    stop = bisect_right(seg_idx_z, s_idx)
                    if _crosses_sparse_infill(dists[start:stop], xy_tol_mm):
                        anchored_infill_segs.add(s_idx)

        unanchored_infill_far = [
            pt_idx for pt_idx in infill_far if seg_idx_z[pt_idx] not in anchored_infill_segs
        ]

        # 2. Unanchored infill points strictly inside the previous layer's enclosed perimeter footprint are supported
        unsupported_infill: list[int] = []
        if unanchored_infill_far:
            fps = [fp for pz in prev_zs if (fp := _get_footprint(pz)) is not None]
            if fps:
                prev_fp = fps[0] if len(fps) == 1 else unary_union(fps)
                cand_pts = curr[unanchored_infill_far]
                inside = shapely.intersects_xy(prev_fp, cand_pts[:, 0], cand_pts[:, 1])
                unsupported_infill = [
                    pt_idx for pt_idx, ok in zip(unanchored_infill_far, inside, strict=True) if not ok
                ]
            else:
                unsupported_infill = unanchored_infill_far

        unsupported = sorted(non_infill_far + unsupported_infill)
        witness = _gap_witness(curr, unsupported, xy_tol_mm)
        if witness is not None:
            pt = curr[witness]
            floating.append((round(float(pt[0]), 1), round(float(pt[1]), 1), round(z, 2)))
            if len(floating) >= 5:
                break
    return floating


def _zone_span(zone: tuple[float, float, float, float]) -> str:
    """A bed zone (x0, y0, x1, y1) as the strip a person can find: its narrow side's range."""
    x0, y0, x1, y1 = zone
    if x1 - x0 <= y1 - y0:
        return f"bed X {num(x0)} to {num(x1)} mm"
    return f"bed Y {num(y0)} to {num(y1)} mm"


def _check_single_plate(
    analysis: GcodeAnalysis,
    profile: PrintProfile,
    *,
    part_tag: str,
    multicolor: bool | None = None,
    explicit_printer: bool = False,
    explicit_nozzle: bool = False,
) -> list[Finding]:
    """Run G001-G013 readback checks on a single parsed plate."""
    src = part_tag
    findings: list[Finding] = []

    # G001: Valid non-empty toolpath within printer build volume (including Z >= -0.5 mm and bed exclusion zones)
    ex = analysis.extents_mm
    bx, by, bz = profile.bed_mm
    has_ext = analysis.layer_count > 0 and (analysis.model_length_mm + analysis.support_length_mm) > 0
    in_bounds = (
        has_ext
        and analysis.bbox_min[0] >= -1.0
        and analysis.bbox_min[1] >= -1.0
        and analysis.bbox_min[2] >= -0.5
        and analysis.bbox_max[0] <= bx + 1.0
        and analysis.bbox_max[1] <= by + 1.0
        and analysis.bbox_max[2] <= bz + 1.0
    )
    excl_count = 0
    excl_zone_hit: tuple[float, float, float, float] | None = None
    excl_loc: tuple[float, float, float] | None = None
    if profile.exclusion_zones_mm:
        for seg in analysis.segments:
            if seg.feature == "brim" or seg.z <= 0.05:
                continue
            if analysis.has_model_markers and not seg.in_model_block:
                continue
            for zone in profile.exclusion_zones_mm:
                if _segment_intersects_box(seg.x0, seg.y0, seg.x1, seg.y1, *zone):
                    excl_count += 1
                    if excl_zone_hit is None:
                        excl_zone_hit = zone
                        excl_loc = (
                            round(0.5 * (seg.x0 + seg.x1), 1),
                            round(0.5 * (seg.y0 + seg.y1), 1),
                            round(seg.z, 2),
                        )
                    break
    if excl_count > 0:
        in_bounds = False
    z_crash = " [negative-Z bed crash]" if analysis.bbox_min[2] < -0.5 else ""
    excl_note = (
        f" [exclusion zone {[round(v, 1) for v in excl_zone_hit]} violated by {excl_count} segment(s)]"
        if excl_zone_hit is not None
        else ""
    )
    lo, hi = analysis.bbox_min, analysis.bbox_max
    g001_plain: list[str] = []
    g001_fix = None
    if not has_ext:
        g001_plain.append("The G-code has no printing moves in it.")
        g001_fix = "Slice the model again and export the G-code."
    else:
        if analysis.bbox_min[2] < -0.5:
            g001_plain.append(f"The toolpath goes {mm(-analysis.bbox_min[2])} below the bed, so the nozzle would crash into it.")
        if any(
            (lo[0] < -1.0, lo[1] < -1.0, hi[0] > bx + 1.0, hi[1] > by + 1.0, hi[2] > bz + 1.0)
        ):
            g001_plain.append(
                f"The print goes outside the {profile.printer.name} build area"
                f" (it spans X {num(lo[0])} to {num(hi[0])}, Y {num(lo[1])} to {num(hi[1])}, up to Z {num(hi[2])};"
                f" the printer fits {num(bx)} x {num(by)} x {num(bz)} mm)."
            )
        if excl_count:
            g001_plain.append(
                f"{plural(excl_count, 'printing move')} {'runs' if excl_count == 1 else 'run'} into an area of the"
                f" {profile.printer.name} bed that must stay clear, {where(excl_loc, lo, hi, thing='the print', layer=True)}."
            )
        g001_fix = "Move or scale the part in your slicer so it stays inside the printable area, then slice again."
    findings.append(
        Finding(
            "G001",
            in_bounds,
            f"{analysis.layer_count} layers, extents {list(ex)} vs bed {[bx, by, bz]}{z_crash}{excl_note} "
            f"({analysis.arc_moves} arcs, {analysis.linear_moves} linear moves)",
            src,
            tier=1,
            location=excl_loc,
            plain=None if in_bounds else " ".join(g001_plain) or None,
            fix=None if in_bounds else g001_fix,
        )
    )

    # G002: Real printer start and end sequences present
    seq_ok = analysis.has_start_gcode and analysis.has_end_gcode
    findings.append(
        Finding(
            "G002",
            seq_ok,
            f"start_gcode={'ok' if analysis.has_start_gcode else 'missing'}, "
            f"end_gcode={'ok' if analysis.has_end_gcode else 'missing'}",
            src,
            tier=2,
            plain=None if seq_ok else (
                "The G-code is missing the printer's "
                + " and ".join(w for w, have in (("start", analysis.has_start_gcode), ("end", analysis.has_end_gcode)) if not have)
                + " steps (heating, homing, and parking the nozzle when done)."
            ),
            fix=None if seq_ok else (
                "Slice again with your printer selected in the slicer, which adds these steps. If you edited"
                " the printer's start or end G-code, put it back."
            ),
        )
    )

    # G003: Layer-by-layer support & extrusion connectivity (immediate prior Z window)
    z_win = max(0.45, (analysis.layer_height_mm or profile.layer_height_mm) * 2.5)
    max_first_z = max(0.45, profile.layer_height_mm, profile.nozzle_mm)
    if analysis.nozzle_diameter_mm and analysis.nozzle_diameter_mm <= 1.0:
        max_first_z = max(max_first_z, analysis.nozzle_diameter_mm)
    floats = _check_layer_connectivity(analysis, z_window_mm=z_win, max_first_z_mm=max_first_z)
    if floats:
        findings.append(
            Finding(
                "G003",
                False,
                f"{len(floats)} unsupported floating toolpath island(s), first at {list(floats[0])}",
                src,
                float(len(floats)),
                0.0,
                tier=2,
                location=floats[0],
                plain=(
                    f"Part of a layer prints onto nothing (thin air), {where(floats[0], lo, hi, thing='the print', layer=True)}."
                    if len(floats) == 1
                    else f"Parts of {len(floats)} layers print onto nothing (thin air); the first is"
                    f" {where(floats[0], lo, hi, thing='the print', layer=True)}."
                ),
                fix="Look at that height in your slicer's preview to see what floats, then turn on supports or fix the model, and slice again.",
            )
        )
    else:
        findings.append(Finding("G003", True, "0 floating toolpath islands", src, 0.0, 0.0, tier=2))

    # G004: Enclosed-chamber heat-creep advisory (active chamber cooling exempts door-open warning)
    if profile.printer.enclosed and analysis.bed_temp_c is not None:
        if profile.printer.active_chamber_cooling:
            findings.append(
                Finding(
                    "G004",
                    True,
                    f"bed {analysis.bed_temp_c:.0f} C in enclosed {profile.printer.name} "
                    f"(active chamber cooling prevents {profile.material.name} heat creep)",
                    src,
                    analysis.bed_temp_c,
                    profile.material.softening_c,
                    severity="warning",
                    tier=3,
                )
            )
        else:
            heat_creep = analysis.bed_temp_c >= profile.material.softening_c
            findings.append(
                Finding(
                    "G004",
                    not heat_creep,
                    f"bed {analysis.bed_temp_c:.0f} C >= {profile.material.name} softening {profile.material.softening_c:.0f} C "
                    f"in enclosed {profile.printer.name} — print with door open or top glass off"
                    if heat_creep
                    else f"bed {analysis.bed_temp_c:.0f} C safe for {profile.material.name}",
                    src,
                    analysis.bed_temp_c,
                    profile.material.softening_c,
                    severity="warning",
                    tier=3,
                    plain=(
                        f"The bed is set to {num(analysis.bed_temp_c)} °C in a closed {profile.printer.name}; that is hot"
                        f" enough to soften {profile.material.name} ({num(profile.material.softening_c)} °C), so the"
                        " filament may jam or the part may sag."
                    ) if heat_creep else None,
                    fix="Print with the door open or the top glass off." if heat_creep else None,
                )
            )

    # G005: Minimum layer time cooling advisory
    if analysis.min_layer_time_s is not None:
        min_ok = analysis.min_layer_time_s >= 6.0
        findings.append(
            Finding(
                "G005",
                min_ok,
                f"min layer time {analysis.min_layer_time_s:.1f} s"
                + ("" if min_ok else " (< 6 s risks tip curling/blobs; raise min layer time)"),
                src,
                round(analysis.min_layer_time_s, 1),
                6.0,
                severity="warning",
                tier=3,
                plain=None if min_ok else (
                    f"Some layers print in only {num(analysis.min_layer_time_s)} seconds, too fast to cool;"
                    " small tops and tips may curl or blob."
                ),
                fix=None if min_ok else "Raise the minimum layer time in your slicer (6 s or more), or print two copies at once.",
            )
        )

    # G006: AMS-aware filament/tool change check
    if analysis.tool_changes > 0:
        is_multicolor = multicolor if multicolor is not None else (analysis.used_filament_count > 1)
        if is_multicolor:
            if analysis.used_filament_count > 1:
                g006_msg = (
                    f"{analysis.tool_changes} AMS filament change(s) across "
                    f"{analysis.used_filament_count} declared filaments"
                )
            else:
                g006_msg = f"{analysis.tool_changes} AMS filament change(s) (multicolor enabled)"
            findings.append(
                Finding(
                    "G006",
                    True,
                    g006_msg,
                    src,
                    float(analysis.tool_changes),
                    severity="warning",
                    tier=2,
                )
            )
        else:
            findings.append(
                Finding(
                    "G006",
                    False,
                    f"{analysis.tool_changes} filament/tool change(s) detected in G-code",
                    src,
                    float(analysis.tool_changes),
                    0.0,
                    severity="warning",
                    tier=2,
                    plain=f"The G-code changes filament {plural(analysis.tool_changes, 'time')}, but it looks like a one-colour print.",
                    fix=(
                        "If the colour change is on purpose, nothing is wrong (add --multicolor so printlint stops"
                        " flagging it). If not, slice again with one filament."
                    ),
                )
            )

    # G007: Non-planar simultaneous XYZ extrusion warning (exempts spiral vase mode)
    if analysis.non_planar_moves > 0 and not analysis.spiral_vase:
        findings.append(
            Finding(
                "G007",
                False,
                f"{analysis.non_planar_moves} non-planar simultaneous XYZ extrusion move(s) "
                f"(max |dZ|={analysis.max_non_planar_dz_mm:.2f} mm, max slope {analysis.max_non_planar_angle_deg:.1f} deg) "
                f"— explicitly verify nozzle/fan-shroud clearance",
                src,
                float(analysis.non_planar_moves),
                0.0,
                severity="warning",
                tier=2,
                location=analysis.first_non_planar_loc,
                plain=(
                    f"{plural(analysis.non_planar_moves, 'printing move')} {'changes' if analysis.non_planar_moves == 1 else 'change'}"
                    f" height by up to {mm(analysis.max_non_planar_dz_mm)} while moving sideways; the nozzle or fan"
                    " duct could hit the part"
                    + (f", first {where(analysis.first_non_planar_loc, lo, hi, thing='the print', layer=True)}" if analysis.first_non_planar_loc else "")
                    + "."
                ),
                fix="If this is on purpose (non-planar printing), check the nozzle and fan duct clear the part. If not, slice again.",
            )
        )

    # G008: Slicer/profile drift checks (printer model, dropped printer_model_id, nozzle, material family)
    has_drift_meta = any(
        (
            analysis.printer_model,
            analysis.printer_model_id,
            analysis.printer_settings_id,
            analysis.nozzle_diameter_mm is not None,
            analysis.declared_filament_types,
            analysis.unresolved_deposition,
            analysis.has_invalid_density,
            analysis.slice_info_present,
        )
    )
    if has_drift_meta:
        g008_issues = 0
        if analysis.unresolved_deposition is not None:
            selector, line = analysis.unresolved_deposition
            findings.append(
                Finding(
                    "G008",
                    False,
                    f"unresolved tool selection after {selector}. Filament deposition on line {line} has no reliable mass estimate.",
                    src,
                    severity="warning",
                    tier=2,
                    plain=(
                        f"After {selector}, the active tool is unknown when this plate deposits filament on line {line}. "
                        "Filament and waste mass are unavailable."
                    ),
                    fix="Check the filament selection in your slicer. Slice again with a supported tool selected before that move.",
                )
            )
            g008_issues += 1
        if analysis.has_invalid_density:
            if analysis.ambiguous_invalid_density:
                subject = "every possible filament slot (active slot unknown)"
                reason = "This plate deposits filament, but every possible slot has an invalid density."
            else:
                slots = ", ".join(map(str, analysis.invalid_density_slots))
                label = "slot" if len(analysis.invalid_density_slots) == 1 else "slots"
                subject = f"used filament {label} {slots}"
                reason = f"The slice reports an invalid density for filament {label} {slots} used on this plate."
            findings.append(
                Finding(
                    "G008",
                    False,
                    f"invalid filament_density for {subject}; mass unavailable",
                    src,
                    severity="error",
                    tier=2,
                    plain=f"{reason} Density must be a positive, finite number. Filament and waste mass are unavailable.",
                    fix="Reload the inherited printer and filament presets, check the filament density, and slice again.",
                )
            )
            g008_issues += 1
        active_printer = (profile.printer.base or profile.printer.name).lower()
        detected_printer = _normalize_printer_model(
            analysis.printer_model_id,
            analysis.printer_model,
            analysis.printer_settings_id,
        )
        if detected_printer is not None and detected_printer != active_printer and active_printer != "generic":
            raw_label = next(
                label for label in (analysis.printer_model, analysis.printer_model_id, analysis.printer_settings_id)
                if label and _normalize_printer_model(None, label) == detected_printer
            )
            sev = "error" if explicit_printer else "warning"
            configured = printer_label(active_printer, profile.printer.name)
            findings.append(
                Finding(
                    "G008",
                    False,
                    f"sliced for printer '{raw_label}' ({detected_printer}) but checking against {configured}",
                    src,
                    severity=sev,
                    tier=2,
                    plain=f"This file was sliced for {raw_label}, but the selected printer is {configured}.",
                    fix="Slice again for the printer you will use"
                    + (
                        f", or check with --printer {detected_printer} if that is your printer."
                        if detected_printer in PRINTER_PROFILES
                        else "."
                    ),
                )
            )
            g008_issues += 1

        if analysis.slice_info_present and analysis.dropped_printer_model_id:
            model = analysis.printer_model or detected_printer
            model_note = f" The file names {model}, but" if model else " Without it,"
            findings.append(
                Finding(
                    "G008",
                    False,
                    "slice_info.config has empty/missing printer_model_id",
                    src,
                    severity="warning",
                    tier=2,
                    plain=(
                        f"The plate is missing its printer ID (printer_model_id).{model_note} printlint cannot"
                        " verify the target by ID. This alone is not a printer mismatch."
                    ),
                    fix="Check the printer in your slicer. If it is wrong, select your printer's profile and slice again.",
                )
            )
            g008_issues += 1

        if analysis.nozzle_diameter_mm is not None and abs(analysis.nozzle_diameter_mm - profile.nozzle_mm) > 0.05:
            nz_sev = "error" if explicit_nozzle else "warning"
            findings.append(
                Finding(
                    "G008",
                    False,
                    f"sliced nozzle diameter {analysis.nozzle_diameter_mm:g} mm differs from active profile "
                    f"{profile.nozzle_mm:g} mm nozzle",
                    src,
                    round(analysis.nozzle_diameter_mm, 2),
                    round(profile.nozzle_mm, 2),
                    severity=nz_sev,
                    tier=2,
                    plain=(
                        f"This file was sliced for a {mm(analysis.nozzle_diameter_mm)} nozzle,"
                        f" but you are checking for a {mm(profile.nozzle_mm)} nozzle."
                    ),
                    fix=f"Slice again for the nozzle you have fitted, or check with --nozzle {analysis.nozzle_diameter_mm:g}.",
                )
            )
            g008_issues += 1

        if analysis.declared_filament_types:
            active_material = profile.material.base or profile.material.name
            profile_fam = _material_family(active_material)
            detected_fams = {
                fam for raw_t in analysis.declared_filament_types if (fam := _material_family(raw_t)) is not None
            }
            if profile_fam is not None and detected_fams and profile_fam not in detected_fams:
                raw_types = ", ".join(dict.fromkeys(analysis.declared_filament_types))
                material = profile_label(active_material, profile.material.name)
                findings.append(
                    Finding(
                        "G008",
                        False,
                        f"sliced filament type(s) [{raw_types}] conflict with active material profile {material}",
                        src,
                        severity="warning",
                        tier=2,
                        plain=f"This file was sliced for {raw_types} filament, but you are checking for {material}.",
                        fix="Slice again with the filament you will load, or check with --material to match the file.",
                    )
                )
                g008_issues += 1

        if g008_issues == 0:
            findings.append(
                Finding(
                    "G008",
                    True,
                    "slicer metadata matches active printer/nozzle/material profile"
                    if detected_printer is not None
                    else "no slicer metadata conflict detected; printer model not identified",
                    src,
                    severity="warning",
                    tier=2,
                )
            )

    # G009: Side/aux-fan proximity advisory (e.g. X <= 18 mm on P1S/X1C/P2S)
    if profile.aux_fan_zones_mm:
        aux_count = 0
        aux_zone_hit: tuple[float, float, float, float] | None = None
        aux_loc: tuple[float, float, float] | None = None
        for seg in analysis.segments:
            if seg.feature != "model" or seg.z <= 0.05:
                continue
            if analysis.has_model_markers and not seg.in_model_block:
                continue
            for zone in profile.aux_fan_zones_mm:
                if _segment_intersects_box(seg.x0, seg.y0, seg.x1, seg.y1, *zone):
                    aux_count += 1
                    if aux_zone_hit is None:
                        aux_zone_hit = zone
                        aux_loc = (
                            round(0.5 * (seg.x0 + seg.x1), 1),
                            round(0.5 * (seg.y0 + seg.y1), 1),
                            round(seg.z, 2),
                        )
                    break
        model_height_mm = max(analysis.extents_mm[2], analysis.bbox_max[2])
        if aux_count > 0 and aux_zone_hit is not None and (model_height_mm >= 10.0 or aux_count >= 10):
            findings.append(
                Finding(
                    "G009",
                    False,
                    f"{aux_count} model segment(s) sit in auxiliary cooling fan zone "
                    f"{[round(v, 1) for v in aux_zone_hit]} on {profile.printer.name} "
                    f"(height {model_height_mm:.1f} mm) — risking warping/uneven cooling; "
                    f"reposition away from the aux fan or reduce aux fan speed",
                    src,
                    float(aux_count),
                    0.0,
                    severity="warning",
                    tier=3,
                    location=aux_loc,
                    plain=(
                        f"Part of the print reaches into the area next to the {profile.printer.name}'s side cooling"
                        f" fan ({_zone_span(aux_zone_hit)}), so one side may cool faster and warp."
                    ),
                    fix="Move the part away from that edge of the bed in your slicer, or turn the side fan down.",
                )
            )

    # G010-G013: AMS materials, flush waste, bed type and brim preflight (only when the slicer data exists)
    findings.extend(run_preflight(analysis, profile, src))
    return findings


def check_gcode(
    path: str | Path,
    profile: PrintProfile,
    *,
    max_mass_g: float | None = None,
    multicolor: bool | None = None,
    explicit_printer: bool = False,
    explicit_nozzle: bool = False,
    plate: int | None = None,
) -> tuple[list[Finding], GcodeAnalysis]:
    """Run G-code readback checks on a sliced .gcode or .gcode.3mf file (every plate, or only ``plate``)."""
    analysis = parse_gcode(path, plate=plate)
    findings: list[Finding] = []

    for pl in analysis.plates or (analysis,):
        part_tag = f"{pl.source}:{pl.plate_label}" if pl.from_multi_plate else pl.source
        findings.extend(
            _check_single_plate(
                pl,
                profile,
                part_tag=part_tag,
                multicolor=multicolor,
                explicit_printer=explicit_printer,
                explicit_nozzle=explicit_nozzle,
            )
        )

    # Optional mass budget against real sliced filament weight (total across all plates)
    if max_mass_g is not None and analysis.filament_g is not None:
        findings.append(
            Finding(
                "S002",
                analysis.filament_g <= max_mass_g,
                f"{analysis.filament_g:.1f} g sliced filament",
                analysis.source,
                round(analysis.filament_g, 1),
                max_mass_g,
                tier=2,
                plain=None if analysis.filament_g <= max_mass_g else (
                    f"The print uses {num(analysis.filament_g)} g of filament; the brief allows {num(max_mass_g)} g."
                ),
                fix=None if analysis.filament_g <= max_mass_g else "Remove material, use thinner walls, or use less infill.",
            )
        )

    return findings, analysis
