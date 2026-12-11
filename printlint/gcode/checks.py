"""G001–G009 G-code readback and layer connectivity checks."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import shapely
from scipy.spatial import cKDTree
from shapely.geometry import Polygon
from shapely.ops import unary_union

from ..profiles import PrintProfile
from ..rules import Finding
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


def _check_layer_connectivity(
    analysis: GcodeAnalysis,
    *,
    z_window_mm: float = 0.45,
    xy_tol_mm: float = 1.6,
) -> list[tuple[float, float, float]]:
    """Verify every support/model extrusion layer sits on the previous layer within `z_window_mm`.

    Internal infill and bridge infill segments spanning sparse infill cells are considered
    supported when both endpoints anchor on the previous layer OR their points lie strictly
    inside the enclosed perimeter footprint of the previous layer. Exterior walls, perimeters,
    supports, and unanchored segments outside the previous footprint are never exempted.
    """
    step_mm = min(1.2, xy_tol_mm * 0.75)
    by_z_segs: dict[float, list[ToolpathSegment]] = {}
    by_z_pts: dict[float, list[tuple[float, float]]] = {}
    by_z_seg_idx: dict[float, list[int]] = {}
    for seg in analysis.segments:
        if seg.feature == "brim" or seg.z <= 0.0:
            continue
        segs_list = by_z_segs.setdefault(seg.z, [])
        s_idx = len(segs_list)
        segs_list.append(seg)
        pts = _sample_seg_points(seg, step_mm=step_mm)
        by_z_pts.setdefault(seg.z, []).extend(pts)
        by_z_seg_idx.setdefault(seg.z, []).extend([s_idx] * len(pts))

    zs = sorted(by_z_pts)
    if len(zs) < 2:
        return []

    footprint_cache: dict[float, shapely.Geometry | None] = {}

    def _get_footprint(layer_z: float) -> shapely.Geometry | None:
        if layer_z not in footprint_cache:
            footprint_cache[layer_z] = _layer_footprint(by_z_segs[layer_z])
        return footprint_cache[layer_z]

    first_z = zs[0]
    floating: list[tuple[float, float, float]] = []
    for i in range(1, len(zs)):
        z = zs[i]
        if z <= first_z + 0.45:
            continue
        prev_zs: list[float] = []
        prev_pts: list[tuple[float, float]] = []
        for j in range(i - 1, -1, -1):
            if z - zs[j] > z_window_mm:
                break
            prev_zs.append(zs[j])
            prev_pts.extend(by_z_pts[zs[j]])
        if not prev_pts:
            c = np.mean(by_z_pts[z], axis=0)
            floating.append((round(float(c[0]), 1), round(float(c[1]), 1), round(z, 2)))
            continue
        tree = cKDTree(np.asarray(prev_pts, dtype=np.float64))
        curr = np.asarray(by_z_pts[z], dtype=np.float64)
        dists, _ = tree.query(curr, k=1)
        far = np.where(dists > xy_tol_mm)[0]
        if not (len(far) >= 5 and (len(far) / len(curr) >= 0.20 or len(far) >= 20)):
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
        if len(unsupported) >= 5 and (len(unsupported) / len(curr) >= 0.20 or len(unsupported) >= 20):
            pt = curr[unsupported[0]]
            floating.append((round(float(pt[0]), 1), round(float(pt[1]), 1), round(z, 2)))
            if len(floating) >= 5:
                break
    return floating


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
    findings.append(
        Finding(
            "G001",
            in_bounds,
            f"{analysis.layer_count} layers, extents {list(ex)} vs bed {[bx, by, bz]}{z_crash}{excl_note} "
            f"({analysis.arc_moves} arcs, {analysis.linear_moves} linear moves)",
            src,
            tier=1,
            location=excl_loc,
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
        )
    )

    # G003: Layer-by-layer support & extrusion connectivity (immediate prior Z window)
    z_win = max(0.45, (analysis.layer_height_mm or profile.layer_height_mm) * 2.5)
    floats = _check_layer_connectivity(analysis, z_window_mm=z_win)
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
                )
            )

    # G007: Non-planar simultaneous XYZ extrusion warning (exempts spiral vase mode)
    if analysis.non_planar_moves > 0 and not analysis.spiral_vase:
        findings.append(
            Finding(
                "G007",
                False,
                f"{analysis.non_planar_moves} non-planar simultaneous XYZ extrusion move(s) "
                f"(max |dZ|={analysis.max_non_planar_dz_mm:.2f} mm, max climb {analysis.max_non_planar_angle_deg:.1f} deg) "
                f"— explicitly verify nozzle/fan-shroud clearance",
                src,
                float(analysis.non_planar_moves),
                0.0,
                severity="warning",
                tier=2,
                location=analysis.first_non_planar_loc,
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
            analysis.slice_info_present,
        )
    )
    if has_drift_meta:
        g008_issues = 0
        active_printer = (profile.printer.base or profile.printer.name).lower()
        detected_printer = _normalize_printer_model(
            analysis.printer_model_id,
            analysis.printer_model,
            analysis.printer_settings_id,
        )
        if detected_printer is not None and detected_printer != active_printer and active_printer != "generic":
            id_norm = _normalize_printer_model(analysis.printer_model_id, None, None)
            if id_norm == detected_printer and analysis.printer_model_id:
                name_norm = _normalize_printer_model(None, analysis.printer_model, None)
                raw_label = analysis.printer_model if name_norm == detected_printer else analysis.printer_model_id
            else:
                raw_label = analysis.printer_model or analysis.printer_model_id or analysis.printer_settings_id
            sev = "error" if explicit_printer else "warning"
            findings.append(
                Finding(
                    "G008",
                    False,
                    f"sliced for printer '{raw_label}' ({detected_printer}) but checking against '{profile.printer.name}'",
                    src,
                    severity=sev,
                    tier=2,
                )
            )
            g008_issues += 1

        if analysis.slice_info_present and analysis.dropped_printer_model_id:
            findings.append(
                Finding(
                    "G008",
                    False,
                    "slice_info.config has empty/missing printer_model_id (dropped target printer model ID)",
                    src,
                    severity="warning",
                    tier=2,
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
                )
            )
            g008_issues += 1

        if analysis.declared_filament_types:
            profile_fam = _material_family(profile.material.name)
            detected_fams = {
                fam for raw_t in analysis.declared_filament_types if (fam := _material_family(raw_t)) is not None
            }
            if profile_fam is not None and detected_fams and profile_fam not in detected_fams:
                raw_types = ", ".join(dict.fromkeys(analysis.declared_filament_types))
                findings.append(
                    Finding(
                        "G008",
                        False,
                        f"sliced filament type(s) [{raw_types}] conflict with active material profile "
                        f"'{profile.material.name}'",
                        src,
                        severity="warning",
                        tier=2,
                    )
                )
                g008_issues += 1

        if g008_issues == 0:
            findings.append(
                Finding(
                    "G008",
                    True,
                    "slicer metadata matches active printer/nozzle/material profile",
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
                    f"{aux_count} model segment(s) sit in left-side auxiliary cooling fan zone "
                    f"{[round(v, 1) for v in aux_zone_hit]} on {profile.printer.name} "
                    f"(height {model_height_mm:.1f} mm) — risking warping/uneven cooling; "
                    f"reposition away from the aux fan or reduce aux fan speed",
                    src,
                    float(aux_count),
                    0.0,
                    severity="warning",
                    tier=3,
                    location=aux_loc,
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

    if len(analysis.plates) > 1:
        for idx, pl in enumerate(analysis.plates, start=1):
            label = pl.plate_label or f"plate_{idx}"
            findings.extend(
                _check_single_plate(
                    pl,
                    profile,
                    part_tag=f"{analysis.source}:{label}",
                    multicolor=multicolor,
                    explicit_printer=explicit_printer,
                    explicit_nozzle=explicit_nozzle,
                )
            )
    else:
        findings.extend(
            _check_single_plate(
                analysis,
                profile,
                part_tag=analysis.source,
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
            )
        )

    return findings, analysis
