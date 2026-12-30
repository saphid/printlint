"""G010-G013 Bambu/Orca AMS and plate preflight checks (materials, flush waste, bed type, brim)."""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import shapely
from shapely.geometry import LineString, MultiLineString, Polygon
from shapely.ops import unary_union

from .._finding import Finding
from ..profiles import PrintProfile
from .metadata import _is_filament_used, _material_family
from .parser import GcodeAnalysis

# Different families that still bond well enough to share printed (model) regions on one plate.
_BONDING_PAIRS = frozenset(
    {
        frozenset({"pla", "tpu"}),
        frozenset({"petg", "tpu"}),
        frozenset({"abs_asa", "pc"}),
    }
)
_FAMILY_LABEL = {"pla": "PLA", "petg": "PETG", "abs_asa": "ABS/ASA", "tpu": "TPU", "pa": "PA", "pc": "PC"}

# Smooth plates where these families bond too hard and can tear the surface without a release agent.
_RELEASE_AGENT = {
    "petg": ("cool", "smooth", "engineering", "supertack"),
    "tpu": ("cool", "smooth", "supertack"),
}
_WARP_PRONE = frozenset({"abs_asa", "pa", "pc"})

# G013 region-join raster: 1 mm cells (8-connected, so parts under ~1.5 mm apart count as touching). Cells grow only
# on beds over 512 mm, where parts proportionally further apart can join.
_JOIN_MIN_CELL_MM = 1.0
_JOIN_GRID_MAX_CELLS = 512
WASTE_RATIO_LIMIT = 1.0  # flush + prime tower mass vs model mass
SLENDER_HEIGHT_MM = 25.0
SLENDER_RATIO = 6.0
AUX_FAN_SLENDER_RATIO = 4.0
WARP_LONG_SIDE_MM = 100.0
BED_TEMP_TOL_C = 5.0


def _bed_kind(bed_type: str) -> str | None:
    low = bed_type.lower()
    for key in ("supertack", "cool", "engineering", "textured", "smooth", "high temp"):
        if key in low:
            return "smooth" if key == "high temp" else key
    return None


_BED_TEMP_KEY = {
    "supertack": "supertack_plate_temp",
    "cool": "cool_plate_temp",
    "engineering": "eng_plate_temp",
    "textured": "textured_plate_temp",
    "smooth": "hot_plate_temp",
}


def _used_filaments(analysis: GcodeAnalysis) -> list[tuple[int | None, str, str | None, dict[str, Any]]]:
    """(0-based slot, type, family, raw) for every used filament on this plate."""
    out = []
    # Studio can confirm all the rows by deposition, including rounded
    # zeros. Other manifests may retain explicit idle slots.
    has_idle_rows = analysis.used_filament_count < len(analysis.filaments)
    for f in analysis.filaments:
        if not f.get("type") or (has_idle_rows and not _is_filament_used(f)):
            continue
        slot: int | None = None
        try:
            slot = int(str(f.get("id"))) - 1
        except (TypeError, ValueError):
            slot = None
        out.append((slot, str(f["type"]), _material_family(str(f["type"])), f))
    return out


def _cfg_values(analysis: GcodeAnalysis, key: str) -> list[float | None]:
    raw = analysis.slicer_config.get(key)
    if raw is None:
        return []
    vals: list[float | None] = []
    for part in raw.strip().strip('"').split(","):
        try:
            vals.append(float(part.strip()))
        except ValueError:
            vals.append(None)
    return vals


def _slot_value(vals: list[float | None], slot: int | None) -> float | None:
    if not vals:
        return None
    if slot is not None and 0 <= slot < len(vals):
        return vals[slot]
    return vals[0] if len(vals) == 1 else None


def _check_filament_identity(analysis: GcodeAnalysis, src: str) -> list[Finding]:
    """G008: configured slots alone cannot establish a material match."""
    if analysis.declared_filament_types or analysis.first_deposition is None or analysis.filament_g is None:
        return []
    untyped_deposit = not analysis.slice_info_present and any(f.get("used_g") is None for f in analysis.filaments)
    if "filament_type" not in analysis.slicer_config and not untyped_deposit:
        return []
    return [
        Finding(
            "G008", False, "cannot verify the active filament type from this plate's slot and usage metadata",
            src, severity="warning", tier=2,
            plain="The file lists filament settings, but the deposited paths do not confirm which material was used.",
            fix="Check the filament assignments in the slicer and export the sliced plate with its material details.",
        )
    ]


def check_mixed_materials(analysis: GcodeAnalysis, src: str) -> list[Finding]:
    """G010: incompatible material families both printing model regions on one plate."""
    used = _used_filaments(analysis)
    if len(used) < 2:
        return []
    obj_fams: dict[str, list[str]] = {}
    support_only: list[str] = []
    usage_known = True
    for _, ftype, fam, raw in used:
        if fam is None:
            continue
        if raw.get("used_for_object") is False:
            if raw.get("used_for_support"):
                support_only.append(ftype)
            continue
        usage_known = usage_known and "used_for_object" in raw
        obj_fams.setdefault(fam, []).append(ftype)
    fams = sorted(obj_fams)
    if len(fams) < 2:
        if support_only and fams and usage_known:
            return [
                Finding(
                    "G010",
                    True,
                    f"{'/'.join(support_only)} used only for support with {_FAMILY_LABEL[fams[0]]} model",
                    src,
                    severity="warning",
                    tier=3,
                )
            ]
        return []
    bad = [
        (a, b)
        for i, a in enumerate(fams)
        for b in fams[i + 1 :]
        if frozenset({a, b}) not in _BONDING_PAIRS
    ]
    hint = {
        "object_materials": [t for fam in fams for t in obj_fams[fam]],
        "support_only_materials": support_only,
        "incompatible_pairs": [[_FAMILY_LABEL[a], _FAMILY_LABEL[b]] for a, b in bad],
    }
    if not bad:
        if not usage_known:
            hint["usage_unknown"] = True
        labels = " + ".join(_FAMILY_LABEL[f] for f in fams)
        return [
            Finding(
                "G010",
                True,
                f"model materials {labels} bond together" if usage_known else f"{labels} on this plate, model and support use unknown",
                src,
                severity="warning",
                tier=3,
                hint=hint,
            )
        ]
    pairs = ", ".join(f"{_FAMILY_LABEL[a]} + {_FAMILY_LABEL[b]}" for a, b in bad)
    if not usage_known:
        # Without slice_info `used_for_object` / `used_for_support` we cannot tell a model mix from the common
        # PLA + PETG support-interface trick, so advise instead of failing.
        hint["usage_unknown"] = True
        return [
            Finding(
                "G010",
                True,
                f"{pairs} on this plate; the slicer does not say if one is support-only — "
                f"they bond poorly if both print the part",
                src,
                severity="warning",
                tier=3,
                hint=hint,
            )
        ]
    return [
        Finding(
            "G010",
            False,
            f"{pairs} both print model regions on this plate and bond poorly between layers/regions — "
            f"use one material family for the part (a second material is fine as a support interface only)",
            src,
            float(len(fams)),
            1.0,
            severity="warning",
            tier=3,
            hint=hint,
            plain=f"The part is printed in materials that do not stick to each other well ({pairs}); it may split apart.",
            fix="Use one kind of material for the part. A second material is fine for supports only.",
        )
    ]


def check_flush_waste(analysis: GcodeAnalysis, src: str) -> list[Finding]:
    """G011: AMS flush + prime tower mass exceeds the printed model mass."""
    if analysis.tool_changes <= 0 or analysis.filament_g is None:
        return []
    flush_g, prime_tower_g = analysis.flush_g, analysis.prime_tower_g
    if flush_g is None or prime_tower_g is None:
        return []
    waste_g = round(flush_g + prime_tower_g, 2)
    if waste_g <= 0.0:
        return []
    model_g = max(round(analysis.filament_g - waste_g, 2), 0.0)
    ratio = waste_g / model_g if model_g > 0 else math.inf
    per_layer = analysis.tool_changes / max(analysis.layer_count, 1)
    hint = {
        "flush_g": flush_g,
        "prime_tower_g": prime_tower_g,
        "model_g": model_g,
        "waste_ratio": round(ratio, 2) if math.isfinite(ratio) else None,
        "tool_changes": analysis.tool_changes,
        "tool_changes_per_layer": round(per_layer, 2),
    }
    ok = ratio < WASTE_RATIO_LIMIT
    msg = (
        f"flush {flush_g:.1f} g + prime tower {prime_tower_g:.1f} g = {waste_g:.1f} g waste "
        f"vs {model_g:.1f} g model ({analysis.tool_changes} tool changes, {per_layer:.1f}/layer)"
    )
    if not ok:
        msg += (
            " — keep each colour to fewer layers (orient colour boundaries horizontally), flush into infill/objects, "
            "or print colours as separate parts"
        )
    return [
        Finding(
            "G011",
            ok,
            msg,
            src,
            round(ratio, 2) if math.isfinite(ratio) else None,
            WASTE_RATIO_LIMIT,
            severity="warning",
            tier=3,
            hint=hint,
            plain=None if ok else (
                f"Colour changes waste {waste_g:.0f} g of filament (flushing and the prime tower),"
                f" more than the {model_g:.0f} g the part itself uses."
            ),
            fix=None if ok else (
                "Keep each colour to fewer layers (turn the part so colour borders are flat), flush into infill,"
                " or print the colours as separate parts."
            ),
        )
    ]


def check_bed_type(analysis: GcodeAnalysis, src: str) -> list[Finding]:
    """G012: bed plate type vs filament (release agent, slicer-rated plate, bed temperature)."""
    if not analysis.bed_type:
        return []
    kind = _bed_kind(analysis.bed_type)
    used = _used_filaments(analysis)
    if kind is None or not used:
        return []
    problems: list[str] = []
    advice: list[str] = []  # release-agent advice: nothing in the G-code can clear it, so it never fails the check
    hint: dict[str, Any] = {"bed_type": analysis.bed_type, "bed_temp_c": analysis.bed_temp_c}
    temp_key = _BED_TEMP_KEY[kind]
    first_vals = _cfg_values(analysis, f"{temp_key}_initial_layer")
    other_vals = _cfg_values(analysis, temp_key)
    expected: list[float] = []
    for slot, ftype, fam, _ in used:
        rated = _slot_value(other_vals, slot)
        if rated is not None and rated <= 0.0:
            problems.append(f"{ftype} is not rated for {analysis.bed_type} in the slicer profile (plate temp 0)")
            hint.setdefault("unrated_materials", []).append(ftype)
        else:
            want = _slot_value(first_vals, slot)
            want = want if want is not None and want > 0 else rated
            if want is not None:
                expected.append(want)
        if fam is not None and kind in _RELEASE_AGENT.get(fam, ()):
            advice.append(f"{ftype} on {analysis.bed_type} bonds too strongly — apply glue stick as a release agent")
            hint["release_agent"] = "glue stick"
    if expected and analysis.bed_temp_c is not None:
        lo, hi = min(expected), max(expected)
        hint["expected_bed_temp_c"] = [lo, hi] if lo != hi else lo
        if not (lo - BED_TEMP_TOL_C <= analysis.bed_temp_c <= hi + BED_TEMP_TOL_C):
            exp_s = f"{lo:g}" if lo == hi else f"{lo:g}-{hi:g}"
            problems.append(f"bed set to {analysis.bed_temp_c:g} C but {analysis.bed_type} expects {exp_s} C for this filament")
    types = "/".join(dict.fromkeys(t for _, t, _, _ in used))
    if not problems:
        msg = "; ".join(advice) if advice else f"{analysis.bed_type} suits {types}"
        return [Finding("G012", True, msg, src, severity="warning", tier=3, hint=hint)]
    return [
        Finding(
            "G012", False, "; ".join(problems + advice), src, float(len(problems)), 0.0, severity="warning", tier=3, hint=hint,
            plain=f"The bed plate or bed temperature does not suit this filament: {'; '.join(problems)}.",
            fix=(
                "Pick a plate type and bed temperature your slicer rates for this filament, then slice again."
                + (" Also use glue stick as a release agent." if advice else "")
            ),
        )
    ]


def _first_layer_islands(analysis: GcodeAnalysis) -> list[Polygon]:
    model = [s for s in analysis.segments if s.feature == "model" and s.z > 0.0]
    if analysis.has_model_markers:
        model = [s for s in model if s.in_model_block]
    if not model:
        return []
    z0 = min(s.z for s in model)
    first = [s for s in model if s.z <= z0 + 0.05 and s.role in ("outer_wall", "perimeter")] or [
        s for s in model if s.z <= z0 + 0.05
    ]
    segs = [[(s.x0, s.y0), (s.x1, s.y1)] for s in first if (s.x0, s.y0) != (s.x1, s.y1)]
    if not segs:
        return []
    # Merge wall moves into chains instead of subsampling them: dropped edges would split dense parts into strips.
    merged = shapely.line_merge(MultiLineString(segs)).simplify(0.05).buffer(0.5, cap_style="flat")
    geoms = list(getattr(merged, "geoms", [merged]))
    return [Polygon(g.exterior) for g in geoms if isinstance(g, Polygon) and g.area >= 4.0]


def _join_islands(islands: list[Polygon], segs_above: np.ndarray) -> list[list[int]]:
    """Group first-layer islands that one body joins higher up (legs under a table top, pads under a bridge).

    Two islands are joined when a single extrusion move above the first layers crosses both of their footprints
    (bounding boxes only prefilter; the island polygon itself must be hit), or when one connected patch of
    extrusion on a single layer above covers both (``_join_by_layer_regions``). ``segs_above`` rows are
    ``x0, y0, x1, y1, z``.
    """
    n = len(islands)
    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    if n > 1 and len(segs_above):
        boxes = np.array([poly.bounds for poly in islands], dtype=np.float64)  # minx, miny, maxx, maxy
        sx_lo = np.minimum(segs_above[:, 0], segs_above[:, 2])[:, None]
        sx_hi = np.maximum(segs_above[:, 0], segs_above[:, 2])[:, None]
        sy_lo = np.minimum(segs_above[:, 1], segs_above[:, 3])[:, None]
        sy_hi = np.maximum(segs_above[:, 1], segs_above[:, 3])[:, None]
        hit = (sx_hi >= boxes[:, 0]) & (sx_lo <= boxes[:, 2]) & (sy_hi >= boxes[:, 1]) & (sy_lo <= boxes[:, 3])
        island_arr = np.array(islands, dtype=object)
        for k in np.nonzero(hit.sum(axis=1) >= 2)[0]:
            cand = np.nonzero(hit[k])[0]
            x0, y0, x1, y1 = segs_above[k, :4]
            line = LineString([(x0, y0), (x1, y1)]) if (x0, y0) != (x1, y1) else shapely.Point(x0, y0)
            idx = cand[shapely.intersects(island_arr[cand], line)]
            for j in idx[1:]:
                parent[find(int(j))] = find(int(idx[0]))
    if n > 1 and len(segs_above) and len({find(i) for i in range(n)}) > 1:
        _join_by_layer_regions(islands, segs_above, find, parent)
    groups: dict[int, list[int]] = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def _join_by_layer_regions(islands: list[Polygon], segs_above: np.ndarray, find: Any, parent: list[int]) -> None:
    """Join islands that one connected patch of extrusion covers on a single layer above.

    Catches bodies no single move spans, such as legs inset under a table top whose skin runs at 45 degrees. Each
    layer is rasterised on a grid of at least 1 mm cells and labelled with 8-connectivity, so only extrusion that is
    physically continuous at that layer links two footprints; separate parts never share a region.
    """
    from scipy import ndimage

    xy = segs_above[:, :4]
    ib = np.array([poly.bounds for poly in islands], dtype=np.float64)
    all_x = np.concatenate([xy[:, 0], xy[:, 2], ib[:, 0], ib[:, 2]])
    all_y = np.concatenate([xy[:, 1], xy[:, 3], ib[:, 1], ib[:, 3]])
    minx, maxx = float(np.min(all_x)) - 1.0, float(np.max(all_x)) + 1.0
    miny, maxy = float(np.min(all_y)) - 1.0, float(np.max(all_y)) + 1.0
    cell = max(_JOIN_MIN_CELL_MM, (maxx - minx) / _JOIN_GRID_MAX_CELLS, (maxy - miny) / _JOIN_GRID_MAX_CELLS)
    nx = int(math.ceil((maxx - minx) / cell)) + 1
    ny = int(math.ceil((maxy - miny) / cell)) + 1

    def to_cell(px: np.ndarray, py: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        ix = np.clip(((px - minx) / cell).astype(np.int64), 0, nx - 1)
        iy = np.clip(((py - miny) / cell).astype(np.int64), 0, ny - 1)
        return iy, ix

    island_cells: list[tuple[np.ndarray, np.ndarray]] = []
    for poly in islands:
        x0, y0, x1, y1 = poly.bounds
        gx, gy = np.meshgrid(np.arange(x0 + cell / 2, x1, cell), np.arange(y0 + cell / 2, y1, cell))
        inside = shapely.contains_xy(poly, gx, gy) if gx.size else np.zeros(0, dtype=bool)
        if np.any(inside):
            island_cells.append(to_cell(gx[inside], gy[inside]))
        else:
            rp = poly.representative_point()
            island_cells.append(to_cell(np.array([rp.x]), np.array([rp.y])))

    order = np.argsort(segs_above[:, 4], kind="stable")
    layer_z = segs_above[order, 4]
    grid = np.zeros((ny, nx), dtype=bool)
    eight = np.ones((3, 3), dtype=bool)
    previous: np.ndarray | None = None
    for chunk in np.split(order, np.nonzero(np.diff(layer_z) > 1e-6)[0] + 1):
        seg = xy[chunk]
        # The grid is fixed across layers. Identical XY would repeat the same unions.
        if previous is not None and np.array_equal(seg, previous):
            continue
        previous = seg
        steps = np.maximum(1, np.ceil(np.hypot(seg[:, 2] - seg[:, 0], seg[:, 3] - seg[:, 1]) / (0.5 * cell))).astype(np.int64)
        rep = np.repeat(np.arange(len(seg)), steps + 1)
        starts = np.repeat(np.cumsum(steps + 1) - (steps + 1), steps + 1)
        t = (np.arange(len(rep)) - starts) / steps[rep]
        iy, ix = to_cell(seg[rep, 0] + (seg[rep, 2] - seg[rep, 0]) * t, seg[rep, 1] + (seg[rep, 3] - seg[rep, 1]) * t)
        grid[:] = False
        grid[iy, ix] = True
        labels, count = ndimage.label(grid, structure=eight)
        if count == 0:
            continue
        owner: dict[int, int] = {}
        for i, (cy, cx) in enumerate(island_cells):
            for comp in np.unique(labels[cy, cx]):
                if comp == 0:
                    continue
                if comp in owner:
                    parent[find(i)] = find(owner[comp])
                else:
                    owner[int(comp)] = i
        if len({find(i) for i in range(len(islands))}) == 1:
            return


def check_brim(analysis: GcodeAnalysis, profile: PrintProfile, src: str) -> list[Finding]:
    """G013: a brim is missing where the first-layer footprint, material or aux fan says it needs one."""
    islands = _first_layer_islands(analysis)
    if not islands:
        return []
    model = [s for s in analysis.segments if s.feature == "model" and s.z > 0.0]
    mids = np.array([[0.5 * (s.x0 + s.x1), 0.5 * (s.y0 + s.y1), s.z] for s in model], dtype=np.float64)
    fams = {fam for _, _, fam, _ in _used_filaments(analysis) if fam is not None}
    if not fams and (pf := _material_family(profile.material.name)) is not None:
        fams = {pf}
    brim_geom = (
        MultiLineString([[(x0, y0), (x1, y1)] for x0, y0, x1, y1 in analysis.brim_segments])
        if analysis.brim_segments
        else None
    )
    z_first = float(np.min(mids[:, 2])) if len(mids) else 0.0
    above = [s for s in model if s.z > z_first + 1.0]
    if len(above) > 40_000:
        above = above[:: math.ceil(len(above) / 40_000)]
    segs_above = np.array([[s.x0, s.y0, s.x1, s.y1, s.z] for s in above], dtype=np.float64).reshape(-1, 5)
    findings: list[Finding] = []
    for group in _join_islands(islands, segs_above):
        members = [islands[i] for i in group]
        poly = members[0] if len(members) == 1 else unary_union(members).convex_hull
        rect = poly.minimum_rotated_rectangle
        coords = np.asarray(rect.exterior.coords)[:4]
        sides = sorted(float(np.linalg.norm(coords[(i + 1) % 4] - coords[i])) for i in range(2))
        # Remove the 2 x 0.5 mm union buffer, add back ~0.4 mm for the outer wall's extrusion width.
        short_side, long_side = max(sides[0] - 0.6, 1e-6), sides[1] - 0.6
        minx, miny, maxx, maxy = poly.bounds  # group hull, so a top wider than its feet is still measured
        inside = (mids[:, 0] >= minx - 1) & (mids[:, 0] <= maxx + 1) & (mids[:, 1] >= miny - 1) & (mids[:, 1] <= maxy + 1)
        height = float(np.max(mids[inside, 2])) if np.any(inside) else 0.0
        ratio = height / short_side
        reasons: list[str] = []
        why: list[str] = []  # the same reasons in plain words
        if height > SLENDER_HEIGHT_MM and ratio > SLENDER_RATIO:
            reasons.append(f"slender base (height/width {ratio:.1f})")
            why.append(f"it is {ratio:.0f} times taller than its base is wide")
        if fams & _WARP_PRONE and long_side > WARP_LONG_SIDE_MM:
            warp = "/".join(sorted(_FAMILY_LABEL[f] for f in fams & _WARP_PRONE))
            reasons.append(f"warp-prone {warp} over {long_side:.0f} mm")
            why.append(f"{warp} tends to lift at the corners on a part {long_side:.0f} mm long")
        if ratio > AUX_FAN_SLENDER_RATIO and height > 10.0:
            for zone in profile.aux_fan_zones_mm:
                if any(m.intersects(shapely.box(*zone).buffer(10.0)) for m in members):
                    reasons.append("tall narrow part next to the aux fan")
                    why.append("it is tall and narrow and stands next to the side fan")
                    break
        if not reasons:
            continue
        has_brim = brim_geom is not None and any(brim_geom.intersects(m.buffer(3.0)) for m in members)
        c = poly.centroid
        loc = (round(float(c.x), 1), round(float(c.y), 1), 0.0)
        hint = {
            "reasons": reasons,
            "height_mm": round(height, 1),
            "base_min_width_mm": round(short_side, 1),
            "base_max_length_mm": round(long_side, 1),
            "brim_type": analysis.slicer_config.get("brim_type"),
        }
        findings.append(
            Finding(
                "G013",
                has_brim,
                ("brim present for " if has_brim else "no brim on ") + "; ".join(reasons)
                + ("" if has_brim else " — enable a brim (outer only, 5-8 mm) for this object"),
                src,
                round(ratio, 1),
                SLENDER_RATIO,
                severity="warning",
                tier=3,
                location=None if has_brim else loc,
                hint=None if has_brim else hint,
                plain=None if has_brim else (
                    f"The part on the bed at X {loc[0]:.0f}, Y {loc[1]:.0f} has no brim, but it needs one to stay"
                    f" stuck: {'; '.join(why)}."
                ),
                fix=None if has_brim else "Turn on a brim (outer only, 5-8 mm wide) for this part in your slicer.",
            )
        )
        if len(findings) >= 8:
            break
    return findings


def run_preflight(analysis: GcodeAnalysis, profile: PrintProfile, src: str) -> list[Finding]:
    return (
        _check_filament_identity(analysis, src)
        + check_mixed_materials(analysis, src)
        + check_flush_waste(analysis, src)
        + check_bed_type(analysis, src)
        + check_brim(analysis, profile, src)
    )
