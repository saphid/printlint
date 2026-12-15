"""Lint rules with explicit epistemic tiers.

Every rule carries a tier:
  1 = T1:math       (mathematical / geometric identity — always exact)
  2 = T2:slice      (layer-stack / slicer-verifiable toolpath ground truth)
  3 = T3:empirical  (printer/material/nozzle-dependent threshold — warns or gates by profile/brief)
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from itertools import combinations
from pathlib import Path
from typing import Any

import networkx as nx
import numpy as np
import trimesh
from scipy.spatial import cKDTree

from .geometry import (
    aabb_distance,
    analyze_overhangs,
    analyze_slender_features,
    analyze_wall_thickness,
    count_degenerate_faces,
    find_floating_islands,
    find_tilted_base_face,
    fits_rect_any_yaw,
    group_touching_objects,
    load_mesh_objects_strict,
    load_mesh_strict,
    min_footprint_rect,
    min_surface_distance,
    suggest_print_orientations,
    surface_points,
    trimesh_to_manifold,
    union_meshes,
)
from .geometry.overhangs import BED_TOL_MM as BED_TOL_MM
from .geometry.overhangs import _bed_contact, minimum_bed_contact
from .plain import area, mm, mm2, num, orient_cmd, plural, printer_label, where
from .profiles import PrintProfile
from .spec import Brief, Submission

FIRST_LAYERS_MM = 1.0  # legacy constant retained for backwards compatibility
BRIDGE_MM = 5.0
OVERHANG_DEG = 46.0
_ORIENT_FACE_CAP = 50_000  # orientation search re-runs overhang analysis per candidate; skip on dense meshes
_MAX_CLEARANCE_BODIES = 64
_MAX_CLEARANCE_PAIRS = 200
_MAX_GAP_TOLERANCE_MM = 1e-4

TIER_LABELS = {1: "T1:math", 2: "T2:slice", 3: "T3:empirical"}


@dataclass(frozen=True)
class Finding:
    rule: str
    ok: bool
    message: str
    part: str | None = None
    value: float | None = None
    limit: float | None = None
    severity: str = "error"  # "error" | "warning"
    tier: int = 1
    location: tuple[float, float, float] | None = None
    hint: dict[str, Any] | None = field(default=None, hash=False, compare=False)
    # Plain-language text for people: what is wrong and where (``plain``), and what to do about it (``fix``).
    plain: str | None = field(default=None, hash=False, compare=False)
    fix: str | None = field(default=None, hash=False, compare=False)


@dataclass(frozen=True)
class RuleMeta:
    rule_id: str
    tier: int
    severity: str
    scope: str  # "universal" | "profile" | "brief"
    doc: str


@dataclass
class SceneGroup:
    """A touching component of 1+ objects inside a multi-object scene file (.3mf/.obj)."""

    label: str
    objects: list[tuple[str, trimesh.Trimesh]]
    composite: trimesh.Trimesh
    z_min: float


@dataclass
class _Body:
    part: str
    name: str
    mesh: trimesh.Trimesh


@dataclass
class _BodyChecks:
    counts: dict[str, int] = field(default_factory=dict)
    components: list[_Body] = field(default_factory=list)
    floating: list[_Body] = field(default_factory=list)
    near: list[tuple[float, _Body, _Body]] = field(default_factory=list)
    min_gap: float | None = None
    incomplete: str | None = None
    unverified_support: bool = False

    @property
    def seats_together(self) -> bool:
        floors = [group.mesh.bounds[0, 2] for group in self.components]
        return not self.incomplete and (not floors or max(floors) - min(floors) <= BED_TOL_MM)

    def orientation_groups(self) -> list[trimesh.Trimesh]:
        return [group.mesh for group in self.components]


@dataclass
class Context:
    brief: Brief
    sub: Submission
    meshes: dict[str, trimesh.Trimesh]  # file -> mesh, as printed
    load_errors: dict[str, str] = field(default_factory=dict)
    slicer_mass_g: float | None = None
    slicer_engine: str | None = None
    _profile: PrintProfile | None = None
    scene_objects: dict[str, list[tuple[str, trimesh.Trimesh]]] = field(default_factory=dict)
    _scene_groups_cache: dict[str, list[SceneGroup]] = field(default_factory=dict, repr=False)
    _body_checks_cache: dict[str, _BodyChecks] = field(default_factory=dict, repr=False)

    @property
    def profile(self) -> PrintProfile:
        return self._profile if self._profile is not None else self.brief.profile


RuleFn = Callable[[Context], Iterator[Finding]]
RULES: dict[str, RuleFn] = {}
RULE_META: dict[str, RuleMeta] = {}


def rule(
    rule_id: str,
    *,
    tier: int = 1,
    severity: str = "error",
    scope: str = "universal",
) -> Callable[[RuleFn], RuleFn]:
    def deco(fn: RuleFn) -> RuleFn:
        RULES[rule_id] = fn
        RULE_META[rule_id] = RuleMeta(
            rule_id=rule_id,
            tier=tier,
            severity=severity,
            scope=scope,
            doc=(fn.__doc__ or "").strip(),
        )
        fn.rule_id = rule_id  # type: ignore[attr-defined]
        return fn

    return deco


def load_meshes(sub: Submission) -> tuple[dict[str, trimesh.Trimesh], dict[str, str]]:
    out: dict[str, trimesh.Trimesh] = {}
    errors: dict[str, str] = {}
    for p in sub.parts:
        path = sub.root / p.file
        if not path.exists():
            continue
        try:
            out[p.file] = load_mesh_strict(path)
        except Exception as e:
            errors[p.file] = str(e)
    return out, errors


def load_scene_meshes(
    sub: Submission,
) -> tuple[dict[str, trimesh.Trimesh], dict[str, list[tuple[str, trimesh.Trimesh]]], dict[str, str]]:
    """Load both flattened file meshes and per-object scene lists in one pass."""
    meshes: dict[str, trimesh.Trimesh] = {}
    scene_objects: dict[str, list[tuple[str, trimesh.Trimesh]]] = {}
    errors: dict[str, str] = {}
    for p in sub.parts:
        path = sub.root / p.file
        if not path.exists():
            continue
        try:
            objs = load_mesh_objects_strict(path)
            scene_objects[p.file] = objs
            if len(objs) == 1:
                meshes[p.file] = objs[0][1]
            else:
                cat = trimesh.util.concatenate([m for _, m in objs])
                assert isinstance(cat, trimesh.Trimesh)
                meshes[p.file] = cat
        except Exception as e:
            errors[p.file] = str(e)
    return meshes, scene_objects, errors


def _is_multi_object_file(ctx: Context, f: str) -> bool:
    objs = ctx.scene_objects.get(f)
    if not objs or len(objs) <= 1:
        return False
    part = next((p for p in ctx.sub.parts if p.file == f), None)
    if part is not None and (part.bodies_explicit or part.bodies != 1):
        return False
    return True


def _scene_groups(ctx: Context, f: str) -> list[SceneGroup]:
    cached = ctx._scene_groups_cache.get(f)
    if cached is not None:
        return cached
    objs = ctx.scene_objects[f]
    raw_groups = group_touching_objects(objs, touch_tol_mm=0.5)
    groups: list[SceneGroup] = []
    single_group = len(raw_groups) == 1
    for idxs in raw_groups:
        grp_objs = [objs[i] for i in idxs]
        if single_group:
            label = f
        elif len(grp_objs) == 1:
            label = f"{f}::{grp_objs[0][0]}"
        else:
            names = [n for n, _ in grp_objs]
            tag = "+".join(names[:3]) + (f"+{len(names) - 3}more" if len(names) > 3 else "")
            label = f"{f}::{tag}"
        comp = union_meshes([m for _, m in grp_objs])
        z_min = min(float(m.bounds[0][2]) for _, m in grp_objs)
        groups.append(SceneGroup(label=label, objects=grp_objs, composite=comp, z_min=z_min))
    ctx._scene_groups_cache[f] = groups
    return groups


def eval_targets(ctx: Context, f: str) -> list[tuple[str, trimesh.Trimesh]]:
    if _is_multi_object_file(ctx, f):
        return [(g.label, g.composite) for g in _scene_groups(ctx, f)]
    return [(f, ctx.meshes[f])]


def _gap_tolerance(first: trimesh.Trimesh, second: trimesh.Trimesh) -> float:
    """Allow float32 manifold coordinate roundoff, never a printable gap."""
    scale = max(float(np.abs(first.bounds).max()), float(np.abs(second.bounds).max()))
    return min(_MAX_GAP_TOLERANCE_MM, max(1e-6, scale * float(np.finfo(np.float32).eps)))


def _body_checks(ctx: Context, filename: str) -> _BodyChecks:
    if filename not in ctx._body_checks_cache:
        objects = ctx.scene_objects.get(filename) or [(filename, ctx.meshes[filename])]
        ctx._body_checks_cache[filename] = measure_bodies(filename, objects, ctx.profile.min_clearance_mm)
    return ctx._body_checks_cache[filename]


def measure_bodies(filename: str, objects: list[tuple[str, trimesh.Trimesh]], limit: float) -> _BodyChecks:
    """Measure each candidate once. Only contact, not scene proximity, propagates bed support."""
    result = _BodyChecks()
    bodies: list[_Body] = []
    for name, mesh in objects:
        shells = mesh.split(only_watertight=False)
        part = f"{filename}::{name}" if len(objects) > 1 else filename
        result.counts[part] = len(shells)
        if len(bodies) + len(shells) > _MAX_CLEARANCE_BODIES:
            result.incomplete = f"more than {_MAX_CLEARANCE_BODIES} bodies"
        if result.incomplete:
            result.unverified_support |= any(shell.bounds[0, 2] > BED_TOL_MM for shell in shells)
            continue
        label = name if len(objects) > 1 else filename
        if len(shells) == 1:
            bodies.append(_Body(part, label, mesh))
        else:
            for index, shell in enumerate(shells, 1):
                shell_part = part if len(objects) > 1 else f"{filename}::body {index}"
                bodies.append(_Body(shell_part, f"{label}#{index}", shell))
    if result.incomplete:
        result.unverified_support |= any(body.mesh.bounds[0, 2] > BED_TOL_MM for body in bodies)
        return result
    if len(bodies) < 2:
        return result

    contacts = nx.Graph()
    contacts.add_nodes_from(range(len(bodies)))
    solids = [trimesh_to_manifold(body.mesh)[0] for body in bodies]
    checked = 0
    for left, right in combinations(range(len(bodies)), 2):
        first, second = bodies[left], bodies[right]
        if aabb_distance(first.mesh, second.mesh) >= max(limit, _MAX_GAP_TOLERANCE_MM):
            continue
        if checked >= _MAX_CLEARANCE_PAIRS:
            result.incomplete = f"more than {_MAX_CLEARANCE_PAIRS} candidate pairs"
            break
        checked += 1
        solid_left, solid_right = solids[left], solids[right]
        gap = math.nan
        try:
            if solid_left is not None and solid_right is not None:
                gap = float(solid_left.min_gap(solid_right, limit + 1.0))
        except (AttributeError, RuntimeError, ValueError):
            pass
        tolerance = _gap_tolerance(first.mesh, second.mesh)
        if not math.isfinite(gap):
            result.incomplete = "could not measure an exact surface gap"
        elif gap <= tolerance:
            contacts.add_edge(left, right)
        else:
            result.min_gap = gap if result.min_gap is None else min(result.min_gap, gap)
            if gap + tolerance < limit:
                result.near.append((gap, first, second))

    grounded: set[int] = set()
    for component in nx.connected_components(contacts):
        members = [bodies[index] for index in sorted(component)]
        meshes = [member.mesh for member in members]
        if len(members) == 1:
            result.components.append(members[0])
        else:
            name = "+".join(member.name for member in members[:3])
            part = filename if len(members) == len(bodies) else f"{filename}::{name}"
            result.components.append(_Body(part, name, union_meshes(meshes)))
        if any(abs(mesh.bounds[0, 2]) <= BED_TOL_MM for mesh in meshes):
            grounded.update(component)
    if grounded:
        unresolved = [body for index, body in enumerate(bodies) if index not in grounded and body.mesh.bounds[0, 2] > BED_TOL_MM]
        if result.incomplete:
            result.unverified_support = bool(unresolved)
        else:
            result.floating = unresolved
    return result


def _unverified_support(rule_id: str, filename: str, checks: _BodyChecks) -> Finding:
    return Finding(
        rule_id, False, f"grounding check incomplete: {checks.incomplete}", filename,
        plain=f"Could not verify that every raised piece connects to the bed ({checks.incomplete}).",
        fix="Check the connections in CAD, or split the plate into smaller jobs and recheck.",
    )


def _seating_targets(ctx: Context, filename: str, checks: _BodyChecks) -> Iterator[tuple[str, trimesh.Trimesh]]:
    if not checks.components:
        yield filename, ctx.meshes[filename]
        return
    for body in checks.floating:
        yield body.part, body.mesh
    for group in checks.components:
        if not checks.floating or group.mesh.bounds[0, 2] <= BED_TOL_MM:
            yield group.part, group.mesh


def _find_object_overlaps(
    valid_mans: list[tuple[str, trimesh.Trimesh, object]],
) -> list[tuple[str, str, float]]:
    """Return pairwise inter-object overlaps (> 0.1 mm^3) for valid manifold objects."""
    overlaps: list[tuple[str, str, float]] = []
    for i in range(len(valid_mans)):
        name_i, om_i, man_i = valid_mans[i]
        for j in range(i + 1, len(valid_mans)):
            name_j, om_j, man_j = valid_mans[j]
            if aabb_distance(om_i, om_j) > 1e-5:
                continue
            ix = man_i ^ man_j  # type: ignore[operator]
            ix_vol = 0.0 if ix.is_empty() else max(0.0, float(ix.volume()))
            if ix_vol > 0.1:
                overlaps.append((name_i, name_j, ix_vol))
    return overlaps


def scene_manifold_status(ctx: Context, f: str) -> tuple[bool, bool]:
    """Return (watertight_ok, manifold_ok) consistent with P001 for single- or multi-object files."""
    if _is_multi_object_file(ctx, f):
        objs = ctx.scene_objects[f]
        wt_ok = all(bool(om.is_watertight) for _, om in objs)
        valid_mans: list[tuple[str, trimesh.Trimesh, object]] = []
        man_ok = True
        for obj_name, om in objs:
            man_i, ok_i, _ = trimesh_to_manifold(om)
            if not ok_i or man_i is None:
                man_ok = False
            else:
                valid_mans.append((obj_name, om, man_i))
        if man_ok and _find_object_overlaps(valid_mans):
            man_ok = False
        return wt_ok, man_ok
    m = ctx.meshes[f]
    _, man_ok, _ = trimesh_to_manifold(m)
    return bool(m.is_watertight), man_ok


def estimate_mass_g(mesh: trimesh.Trimesh, density: float, wall_mm: float = 1.6, infill: float = 0.2) -> float:
    """Shell (perimeters + top/bottom skin) at 100% plus interior core at `infill`."""
    vol = abs(float(mesh.volume))
    shell = min(vol, 0.55 * float(mesh.area) * wall_mm)
    return (shell + infill * (vol - shell)) / 1000.0 * density


# --- Files and manifest ----------------------------------------------------


@rule("M001", tier=1, severity="error", scope="universal")
def files_exist(ctx: Context) -> Iterator[Finding]:
    """Every declared part exists and loads within mesh safety limits (<= 50 MiB, <= 500k faces)."""
    for p in ctx.sub.parts:
        if p.file in ctx.load_errors:
            yield Finding(
                "M001", False, f"failed to load: {ctx.load_errors[p.file]}", p.file, tier=1,
                plain=f"printlint could not open this file: {ctx.load_errors[p.file]}.",
                fix="Re-export the file from your CAD program or slicer.",
            )
        elif p.file in ctx.meshes:
            yield Finding("M001", True, "present", p.file, tier=1)
        else:
            yield Finding(
                "M001", False, "listed but missing", p.file, tier=1,
                plain="This file is listed in submission.json but is not in the folder.", fix="Add the file, or remove it from submission.json.",
            )


@rule("M003", tier=1, severity="warning", scope="universal")
def no_undeclared_meshes(ctx: Context) -> Iterator[Finding]:
    """No extra printable STL/3MF files sit outside submission.json."""
    if not ctx.sub.manifest_present:
        return
    if ctx.sub.undeclared_files:
        listed = ", ".join(ctx.sub.undeclared_files[:5])
        yield Finding(
            "M003",
            False,
            f"{len(ctx.sub.undeclared_files)} undeclared mesh file(s): {listed}",
            severity="warning",
            tier=1,
            value=float(len(ctx.sub.undeclared_files)),
            limit=0.0,
            plain=f"{plural(len(ctx.sub.undeclared_files), 'model file')} in the folder {'is' if len(ctx.sub.undeclared_files) == 1 else 'are'} not listed in submission.json ({listed}).",
            fix="List them in submission.json, or move them out of the folder.",
        )


# --- Printability ----------------------------------------------------------


def _check_one_watertight(label: str, m: trimesh.Trimesh) -> tuple[list[Finding], object | None, bool]:
    wt = bool(m.is_watertight)
    wind = bool(m.is_winding_consistent)
    pos = bool(m.volume > 0)
    man, man_ok, man_msg = trimesh_to_manifold(m)
    n_deg = count_degenerate_faces(m)
    deg_note = (
        f"{n_deg} degenerate zero-area triangle{'s' if n_deg != 1 else ''} "
        f"(check coplanar boolean cuts or chamfer overlaps)"
    )
    ok = wt and wind and pos and man_ok
    if ok:
        msg = "watertight manifold"
    else:
        reasons = []
        if not wt:
            reasons.append("not watertight")
        if not wind:
            reasons.append("inconsistent winding")
        if not pos:
            reasons.append(f"non-positive volume ({m.volume:.2f})")
        if not man_ok:
            reasons.append(man_msg)
        if n_deg > 0:
            reasons.append(deg_note)
        msg = "; ".join(reasons)
    plain = fix = None
    if not ok:
        if not pos and wt and wind:
            plain = "The model's surface is inside out (faces point inward), so slicers may treat it as empty."
            fix = "Flip the normals or re-export it as a solid from your CAD program; most slicers' 'repair' also fixes this."
        else:
            plain = "The model's surface has holes or broken faces, so it is not one closed solid. The slicer may guess wrong and leave gaps."
            fix = "Use your slicer's 'repair model' option, or re-export it as a solid body from your CAD program."
    findings = [Finding("P001", ok, msg, label, tier=1, plain=plain, fix=fix)]
    if ok and n_deg > 0:
        findings.append(
            Finding(
                "P001",
                False,
                deg_note,
                label,
                float(n_deg),
                0.0,
                severity="warning",
                tier=1,
                plain=f"The model has {plural(n_deg, 'tiny zero-size triangle')}. Usually harmless, but often a sign of a bad cut or chamfer.",
                fix="If the print looks wrong there, re-export the model or use your slicer's 'repair model' option.",
            )
        )
    return findings, man, man_ok


@rule("P001", tier=1, severity="error", scope="universal")
def watertight(ctx: Context) -> Iterator[Finding]:
    """Each mesh is a closed, consistently wound topological 2-manifold solid with positive volume."""
    for f, m in ctx.meshes.items():
        if _is_multi_object_file(ctx, f):
            objs = ctx.scene_objects[f]
            valid_mans: list[tuple[str, trimesh.Trimesh, object]] = []
            for obj_name, om in objs:
                obj_findings, man, man_ok = _check_one_watertight(f"{f}::{obj_name}", om)
                yield from obj_findings
                if man_ok and man is not None:
                    valid_mans.append((obj_name, om, man))
            # Check pairwise inter-object intersection (> 0.1 mm^3) to catch overlapping multicolor objects
            for name_i, name_j, ix_vol in _find_object_overlaps(valid_mans):
                yield Finding(
                    "P001",
                    False,
                    f"overlapping objects: {name_i} x {name_j} ({ix_vol:.2f} mm^3)",
                    f,
                    round(ix_vol, 3),
                    0.1,
                    tier=1,
                    hint={"overlap_objects": [name_i, name_j], "overlap_mm3": round(ix_vol, 3)},
                    plain=f"Two objects in this file, {name_i} and {name_j}, overlap each other ({num(ix_vol)} mm³ shared).",
                    fix="Move them apart, or merge them into one object in your CAD program.",
                )
        else:
            obj_findings, _, _ = _check_one_watertight(f, m)
            yield from obj_findings


@rule("P002", tier=1, severity="error", scope="universal")
def fits_bed(ctx: Context) -> Iterator[Finding]:
    """Each mesh fits the printer's usable build volume at some XY bed yaw."""
    prof = ctx.profile
    ux, uy, uz = prof.usable_bed_mm
    printer = printer_label(prof.printer.base or prof.printer.name, prof.printer.name)
    for f, m in ctx.meshes.items():
        targets = eval_targets(ctx, f)
        for label, tm in targets:
            ex = tm.extents
            xy_ok, yaw = fits_rect_any_yaw(tm, ux, uy)
            z_ok = float(ex[2]) <= uz + 1e-6
            ok = xy_ok and z_ok
            yaw_note = f" (fits at {yaw:.0f} deg yaw)" if (ok and yaw > 0.5) else ""
            size = " x ".join(num(float(v)) for v in ex)
            bed = " x ".join(num(v) for v in (ux, uy, uz))
            too = "too tall" if xy_ok else "too big"
            yield Finding(
                "P002",
                ok,
                f"extents {ex.round(1).tolist()} vs bed {[round(ux, 1), round(uy, 1), round(uz, 1)]}{yaw_note}",
                label,
                tier=1,
                plain=None if ok else f"The part is {too} for the {printer} bed: it is {size} mm, the printer fits {bed} mm.",
                fix=None if ok else "Scale it down, split it into pieces, or check a larger printer with --printer.",
            )
        if _is_multi_object_file(ctx, f) and len(targets) > 1:
            ex = m.extents
            xy_ok, yaw = fits_rect_any_yaw(m, ux, uy)
            z_ok = float(ex[2]) <= uz + 1e-6
            ok = xy_ok and z_ok
            yaw_note = f" (fits at {yaw:.0f} deg yaw)" if (ok and yaw > 0.5) else ""
            extra = "" if ok else " — arrange on one plate or split across multiple plates"
            yield Finding(
                "P002",
                ok,
                f"combined multi-object extents {ex.round(1).tolist()} vs bed {[round(ux, 1), round(uy, 1), round(uz, 1)]}{yaw_note}{extra}",
                f,
                severity="warning",
                tier=3,
                plain=None if ok else "The objects in this file do not all fit on one bed together.",
                fix=None if ok else "Print them on separate plates, or arrange them closer together.",
            )


def _needs_brim(contact: float, fp_area: float, fp_short: float, height: float) -> bool:
    """P003's brim advisory test: a tiny contact ratio or a tall, narrow footprint."""
    return contact / max(fp_area, 1e-6) < 0.12 or height / max(fp_short, 1e-6) > 6.0


def _tilted_hint(tilted: Any) -> dict[str, Any]:
    return {
        "rotate_to_face_normal": list(tilted.normal),
        "tilt_deg": tilted.tilt_deg,
        "contact_area_mm2": tilted.area_mm2,
    }


def _orient_command(ctx: Context, filename: str, *, seat: bool = False) -> str | None:
    profile = ctx.profile
    if profile.printer.base or profile.bed_mm_override is not None or profile.bed_margin_mm_override is not None:
        return None
    return orient_cmd(ctx.sub.root / filename, seat=seat, printer=profile.printer.name)


@rule("P003", tier=1, severity="error", scope="universal")
def seated(ctx: Context) -> Iterator[Finding]:
    """Each mesh sits flat on Z = 0 with adequate bed contact (advises brim on slender/narrow bases)."""
    for f in ctx.meshes:
        checks = _body_checks(ctx, f)
        if checks.incomplete:
            yield _unverified_support("P003", f, checks)
            continue
        for label, m in _seating_targets(ctx, f, checks):
            zmin = float(m.bounds[0][2])
            contact = _bed_contact(m)
            fp_area, fp_short, _ = min_footprint_rect(m)
            height = float(m.extents[2])
            min_req = minimum_bed_contact(fp_area)
            on_bed = abs(zmin) <= BED_TOL_MM
            contact_ok = contact >= min_req
            ok = on_bed and contact_ok
            msg = f"z_min={zmin:.3f} mm, bed contact {contact:.0f} mm^2"
            p003_hint: dict[str, Any] | None = None
            plain: str | None = None
            fix: str | None = None
            location = None
            if not ok:
                # `contact` is measured at the part's own lowest point, so for a raised part it is the contact it
                # would have once seated on the bed: report it so a good base is not mistaken for a poor one.
                p003_hint = {
                    "z_min_mm": round(zmin, 3),
                    "translate_z_mm": round(-zmin, 3) + 0.0,
                    "bed_contact_mm2": round(contact, 1),
                    "min_contact_mm2": round(min_req, 1),
                    "seated_contact_ok": contact_ok,
                }
                # `orient` moves the whole file as one, so only offer it when this finding is about the whole file.
                whole = label == f and not checks.floating
                if not on_bed:
                    if not whole:
                        location = (round(float(m.centroid[0]), 1), round(float(m.centroid[1]), 1), round(zmin, 3))
                    side = "above" if zmin > 0 else "below"
                    plain = (
                        f"{'The model' if whole else 'This object'} is saved {mm(abs(zmin))} {side} the print bed."
                        " Not every slicer corrects this."
                    )
                    if not checks.floating and not checks.seats_together:
                        p003_hint["seated_contact_ok"] = False
                        msg += "; a single Z translation cannot establish bed contact for all bodies"
                        plain += " Moving the lowest point to Z=0 would still leave separate pieces above the bed."
                        fix = "Place each disconnected piece on the bed or join it to a grounded piece in CAD, then recheck."
                    elif contact_ok:
                        plain += f" At Z=0, bed contact would be {mm2(contact)} (minimum {mm2(min_req)})."
                        if height > 25.0 and _needs_brim(contact, fp_area, fp_short, height):
                            plain += " The base is narrow for its height; consider a brim."
                        if not whole:
                            fix = "Move just this object's base to Z=0 in your CAD program, or join it to a grounded part."
                        elif command := _orient_command(ctx, f, seat=True):
                            fix = f"Set the base to Z=0 when exporting, or run: {command}"
                        else:
                            fix = "Set the base to Z=0 in a copy, then recheck with the same printer and bed settings."
                    else:
                        plain += f" Even at Z=0, only {mm2(contact)} would touch the bed (minimum {mm2(min_req)})."
                        fix = (
                            "Place a wider face on the bed at Z=0 and recheck with the same bed settings."
                            if whole
                            else "Move this object to Z=0 and stand it on a bigger flat face in your CAD program."
                        )
                else:
                    plain = f"Only {mm2(contact)} touches the print bed (minimum {mm2(min_req)})."
                    fix = "Give the part a wider flat base or place a larger face on the bed."
                tilted = find_tilted_base_face(m, contact)
                if tilted is not None:
                    msg += (
                        f"; nearby planar face tilted {tilted.tilt_deg:.1f}° off Z=0 "
                        f"({tilted.area_mm2:.1f} mm²) — rotating onto that face improves bed contact"
                    )
                    p003_hint.update(_tilted_hint(tilted))
                    plain += (
                        f" A flat face of {mm2(tilted.area_mm2)} on its underside is tilted {num(tilted.tilt_deg)}°"
                        " off the bed; turning the part onto it would give more contact."
                    )
                if whole and not checks.incomplete and contact < min_req and len(m.faces) <= _ORIENT_FACE_CAP:
                    best = next(
                        (
                            o
                            for o in suggest_print_orientations(
                                m,
                                overhang_deg=ctx.profile.max_overhang_deg,
                                first_layers_mm=ctx.profile.first_layers_mm,
                                max_bridge_mm=ctx.profile.max_bridge_mm,
                                usable_bed_mm=ctx.profile.usable_bed_mm,
                                groups=checks.orientation_groups(),
                            )
                            if o.tilt_from_current_deg > 0.0
                        ),
                        None,
                    )
                    if best is not None:
                        msg += f"; re-orienting onto normal {list(best.normal)} gives {best.bed_contact_mm2:.0f} mm^2 contact"
                        if command := _orient_command(ctx, f):
                            fix = f"Try a wider face on the bed. For a suggested orientation, run: {command}"
                        p003_hint["suggested_orientation"] = {
                            "normal": list(best.normal),
                            "bed_contact_mm2": best.bed_contact_mm2,
                            "unsupported_overhang_mm2": best.unsupported_overhang_mm2,
                            **best.pose_dict(),
                        }
            yield Finding(
                "P003",
                ok,
                msg,
                label,
                round(contact, 1),
                round(min_req, 1),
                tier=1,
                location=location,
                hint=p003_hint,
                plain=plain,
                fix=fix,
            )
            # Tier-3 print-time stability advisory (slender tall part or tiny contact ratio)
            if ok and height > 25.0:
                contact_ratio = contact / max(fp_area, 1e-6)
                slenderness = height / max(fp_short, 1e-6)
                if _needs_brim(contact, fp_area, fp_short, height):
                    warn_msg = (
                        f"slender bed footprint (height/width={slenderness:.1f}, contact={contact_ratio:.0%}) — use a brim"
                    )
                    warn_hint: dict[str, Any] | None = None
                    if slenderness > 6.0:
                        warn_plain = (
                            f"The part is tall and narrow on the bed ({num(slenderness)} times taller than its base is"
                            " wide), so it may wobble or get knocked loose while printing."
                        )
                    else:
                        warn_plain = f"Only {contact_ratio:.0%} of the footprint touches the bed. This {mm(height)} part may wobble."
                    tilted = find_tilted_base_face(m, contact)
                    if tilted is not None:
                        warn_msg += (
                            f"; nearby planar face tilted {tilted.tilt_deg:.1f}° off Z=0 "
                            f"({tilted.area_mm2:.1f} mm²) — rotating onto that face improves bed contact"
                        )
                        warn_hint = _tilted_hint(tilted)
                        warn_plain += (
                            f" A flat face of {mm2(tilted.area_mm2)} is tilted {num(tilted.tilt_deg)}° off the bed;"
                            " turning the part onto it would give more contact."
                        )
                    yield Finding(
                        "P003",
                        False,
                        warn_msg,
                        label,
                        round(slenderness, 1),
                        6.0,
                        severity="warning",
                        tier=3,
                        hint=warn_hint,
                        plain=warn_plain,
                        fix="Add a brim in your slicer to widen the first layer.",
                    )


_BODIES_FIX = (
    "Join the pieces into one body in your CAD program (union). If separate pieces are on purpose"
    " (print-in-place), set `bodies` for this file in submission.json."
)


def _bodies_plain(n: int, want: int) -> str:
    return f"The file holds {n} separate solid pieces where {want} {'was' if want == 1 else 'were'} expected."


@rule("P004", tier=1, severity="error", scope="universal")
def one_body(ctx: Context) -> Iterator[Finding]:
    """Each mesh has its declared connected body count (default 1; >1 for print-in-place) with zero floating bodies."""
    want = {part.file: part.bodies for part in ctx.sub.parts}
    for filename, mesh in ctx.meshes.items():
        checks = _body_checks(ctx, filename)
        if checks.unverified_support:
            yield _unverified_support("P004", filename, checks)
            continue
        multi = _is_multi_object_file(ctx, filename)
        total = sum(checks.counts.values())
        for body in checks.floating:
            bottom = float(body.mesh.bounds[0, 2])
            center = body.mesh.centroid
            location = (round(float(center[0]), 1), round(float(center[1]), 1), round(bottom, 3))
            count = checks.counts[body.part] if multi else total
            yield Finding(
                "P004", False, f"{plural(count, 'body', 'bodies')} (floating at z={bottom:.2f} mm)", body.part,
                float(count), 1.0 if multi else float(want[filename]), location=location,
                plain=(
                    f"This object floats in mid-air: it starts {mm(bottom)} above the bed without a connection to a"
                    f" grounded part, {where(location, *mesh.bounds, thing='the model')}."
                ),
                fix="Connect this object to a grounded part, or place it on a free area of the bed.",
            )
        if multi:
            floating_parts = {body.part for body in checks.floating}
            for group in _scene_groups(ctx, filename):
                group_ok = True
                for name, _ in group.objects:
                    label = f"{filename}::{name}"
                    count = checks.counts[label]
                    if label in floating_parts:
                        group_ok = False
                    elif count != 1:
                        group_ok = False
                        yield Finding(
                            "P004", False, f"{count} bodies", label, float(count), 1.0,
                            plain=_bodies_plain(count, 1), fix=_BODIES_FIX,
                        )
                if group_ok:
                    size = len(group.objects)
                    message = "1 body" if size == 1 else f"{size} objects (1 body each)"
                    yield Finding("P004", True, message, group.label, float(size), float(size))
        elif not checks.floating:
            ok = total == want[filename]
            yield Finding(
                "P004", ok, f"{total} bodies", filename, float(total), float(want[filename]),
                plain=None if ok else _bodies_plain(total, want[filename]), fix=None if ok else _BODIES_FIX,
            )


@rule("P005", tier=2, severity="error", scope="profile")
def overhangs(ctx: Context) -> Iterator[Finding]:
    """Unsupported overhangs/cantilevers past profile angle (excluding true two-sided bridges <= max_bridge_mm) <= max_overhang_mm2."""
    prof = ctx.profile
    lim = ctx.brief.max_overhang_mm2
    sev = "warning" if (ctx.brief.supports or ctx.brief.mode == "advisory") else "error"
    for f in ctx.meshes:
        for label, m in eval_targets(ctx, f):
            rep = analyze_overhangs(
                m,
                overhang_deg=prof.max_overhang_deg,
                first_layers_mm=prof.first_layers_mm,
                max_bridge_mm=prof.max_bridge_mm,
            )
            ok = rep.unsupported_area_mm2 <= lim
            worst = rep.worst
            p005_hint: dict[str, Any] | None = None
            p005_plain = p005_fix = None
            if not ok:
                p005_plain = f"{area(rep.unsupported_area_mm2)} of the underside may sag without support."
                if worst is not None:
                    biggest = (
                        "It is"
                        if worst.area_mm2 >= 0.9 * rep.unsupported_area_mm2
                        else f"The biggest area ({area(worst.area_mm2)}) is"
                    )
                    if worst.angle_deg >= 80.0:
                        shape = "a flat ledge sticking straight out" if worst.kind == "cantilever" else "a flat underside"
                    else:
                        shape = f"a slope {num(worst.angle_deg)}° from upright (profile limit {num(prof.max_overhang_deg)}°)"
                    p005_plain += f" {biggest} {shape}, {where(worst.location, *m.bounds)}."
                if ctx.brief.supports:
                    p005_fix = "Check that supports reach this area in your slicer's preview."
                elif label == f and (command := _orient_command(ctx, f)):
                    p005_fix = f"Enable supports in your slicer, or try a new orientation and recheck: {command}"
                else:
                    p005_fix = "Enable supports in your slicer or turn this object so the surface faces up."
            if not ok and worst is not None:
                msg = (
                    f"unsupported overhang {rep.unsupported_area_mm2:.0f} mm^2 "
                    f"(worst: {worst.kind} {worst.area_mm2:.0f} mm^2 @ {worst.angle_deg:.0f} deg, "
                    f"loc {list(worst.location)})"
                )
                loc = worst.location
                p005_hint = {
                    "worst_kind": worst.kind,
                    "worst_angle_deg": worst.angle_deg,
                    "max_overhang_deg": prof.max_overhang_deg,
                    "unsupported_area_mm2": rep.unsupported_area_mm2,
                    "location": list(worst.location),
                }
            else:
                br_note = f", {rep.bridged_area_mm2:.0f} mm^2 bridged" if rep.bridged_area_mm2 > 1.0 else ""
                msg = f"unsupported overhang {rep.unsupported_area_mm2:.0f} mm^2{br_note}"
                loc = None
            yield Finding(
                "P005",
                ok,
                msg,
                label,
                rep.unsupported_area_mm2,
                lim,
                severity=sev,
                tier=2,
                location=loc,
                hint=p005_hint,
                plain=p005_plain,
                fix=p005_fix,
            )


@rule("P006", tier=2, severity="error", scope="profile")
def min_wall(ctx: Context) -> Iterator[Finding]:
    """Limit thin area samples to 2%. Warn on local walls below both min_wall_mm and two nominal line widths."""
    lim = ctx.profile.min_wall_mm
    warn_below = min(lim, round(2 * ctx.profile.line_width_mm, 3))
    sev = "warning" if ctx.brief.mode == "advisory" else "error"
    for f in ctx.meshes:
        for label, m in eval_targets(ctx, f):
            if not m.is_watertight:
                yield Finding(
                    "P006", False, "skipped (mesh not watertight)", label, severity=sev, tier=2,
                    plain="Wall thickness could not be checked because the model is not a closed solid (see P001).",
                    fix="Repair the model first, then check again.",
                )
                continue
            rep = analyze_wall_thickness(m, lim)
            if rep.samples == 0 or rep.min_thickness_mm is None or rep.thinnest_location is None:
                yield Finding(
                    "P006", False, "wall thickness unmeasured (0 valid opposing-wall samples)", label, severity=sev, tier=2,
                    hint={"samples": 0, "required_mm": lim},
                    plain="Wall thickness could not be measured: no sample reached an opposing wall.",
                    fix=f"Check the model's units and measure its walls in CAD against the {lim:g} mm minimum, then re-export and recheck.",
                )
                continue

            ok = rep.thin_fraction <= 0.02
            patch = rep.local_patch
            local_warning = ok and patch is not None and patch.max_thickness_mm < warn_below
            loc = None if ok else rep.thinnest_location
            at = f" at {list(loc)}" if loc else ""
            # Unchanged checks must still match saved design reports byte for byte.
            msg = f"{rep.thin_fraction:.1%} of surface thinner than {lim} mm (min {rep.min_thickness_mm:.2f} mm{at})"
            p006_hint: dict[str, Any] = {}
            p006_plain = p006_fix = None
            if not ok:
                p006_plain = (
                    f"{rep.thin_fraction:.0%} of the surface is thinner than the profile minimum of {lim:g} mm"
                    f"; the thinnest is {mm(rep.min_thickness_mm)}, {where(loc, *m.bounds)}."
                )
                p006_fix = f"Thicken these walls to at least {lim:g} mm in the model, then export and check again."
                p006_hint.update(
                    min_thickness_mm=rep.min_thickness_mm, required_mm=lim,
                    deficit_mm=round(max(0.0, lim - rep.min_thickness_mm), 3), location=list(rep.thinnest_location),
                )

            # The targeted rays have no area weight. Keep them out of both
            # the fraction and its verdict, even when they find a thinner wall.
            evidence: dict[str, Any] = {}
            if patch is not None or rep.local_limited:
                msg = (
                    f"{rep.thin_fraction:.1%} of {rep.samples} area samples below {lim:g} mm "
                    f"(sample minimum {rep.min_thickness_mm:g} mm{at})"
                )
                evidence.update(
                    faces_sampled=rep.local_faces, total_faces=len(m.faces), budget_limited=rep.local_limited,
                    required_mm=lim, warning_below_mm=warn_below,
                )
                if patch is not None:
                    evidence.update(
                        location=list(patch.location), opposite_location=list(patch.opposite_location),
                        min_thickness_mm=patch.min_thickness_mm, max_thickness_mm=patch.max_thickness_mm,
                        radius_mm=patch.radius_mm, samples=patch.samples,
                    )
                    msg += f", local sample {patch.min_thickness_mm:g} mm at {list(patch.location)}"
                if rep.local_limited:
                    msg += ", local search limited by probe budget"
                if not local_warning:
                    p006_hint["local_wall"] = evidence
                if not ok:
                    p006_plain = (
                        f"{rep.thin_fraction:.0%} of the area samples are thinner than the profile minimum of {lim:g} mm. "
                        f"The shortest of these measures {mm(rep.min_thickness_mm)}, {where(loc, *m.bounds)}."
                    )
            yield Finding(
                "P006", ok, msg, label, round(rep.thin_fraction, 4), 0.02,
                severity=sev, tier=2, location=loc, hint=p006_hint or None, plain=p006_plain, fix=p006_fix,
            )
            if local_warning and patch is not None:
                yield Finding(
                    "P006", False,
                    f"{patch.samples} nearby measurements below {warn_below:g} mm. Shortest local sample "
                    f"{patch.min_thickness_mm:g} mm from {list(patch.location)} to {list(patch.opposite_location)}.",
                    label, severity="warning", tier=2, location=patch.location,
                    hint={
                        "min_thickness_mm": patch.min_thickness_mm,
                        "required_mm": lim,
                        "deficit_mm": round(lim - patch.min_thickness_mm, 3),
                        "location": list(patch.location),
                        "local_wall": evidence,
                    },
                    plain=(
                        f"A local wall measures about {mm(patch.min_thickness_mm)}, below the {lim:g} mm profile minimum, "
                        f"{where(patch.location, *m.bounds)}."
                    ),
                    fix=(
                        f"Check this spot in CAD and the sliced paths. If the wall is too thin, thicken it to at least {lim:g} mm "
                        "and check again."
                    ),
                )


@rule("P007", tier=1, severity="error", scope="universal")
def no_floating_islands(ctx: Context) -> Iterator[Finding]:
    """Zero mid-air local Z-minima (every slice island above the bed overlaps the layer below)."""
    prof = ctx.profile
    sev = "warning" if (ctx.brief.supports or ctx.brief.mode == "advisory") else "error"
    for f in ctx.meshes:
        for label, m in eval_targets(ctx, f):
            islands = find_floating_islands(m, first_layers_mm=prof.first_layers_mm)
            if islands:
                first = islands[0]
                yield Finding(
                    "P007",
                    False,
                    f"{len(islands)} floating mid-air island(s), lowest at z={first.z_mm:.1f} mm "
                    f"(area {first.area_mm2:.1f} mm^2, loc {list(first.location)})",
                    label,
                    float(len(islands)),
                    0.0,
                    severity=sev,
                    tier=1,
                    location=first.location,
                    plain=(
                        f"{'A section' if len(islands) == 1 else plural(len(islands), 'section')} of the model"
                        f" {'starts' if len(islands) == 1 else 'start'} in mid-air with nothing below to print onto."
                        f" {'It' if len(islands) == 1 else 'The lowest'} starts {where(first.location, *m.bounds)}"
                        f" and covers {mm2(first.area_mm2)}."
                    ),
                    fix="Turn on supports in your slicer, or change the design so this part grows up from something below it.",
                )
            else:
                yield Finding("P007", True, "0 floating islands", label, 0.0, 0.0, severity=sev, tier=1)


def _more_spots(spots: list[dict], m: trimesh.Trimesh) -> str:
    """' Another one is <where>.' / ' 2 more like it; the next is <where>.' for the 2nd+ hits of a P008 list."""
    if len(spots) < 2:
        return ""
    nxt = where(spots[1]["location"], *m.bounds, brief=True)
    if len(spots) == 2:
        return f" Another one is {nxt}."
    return f" There are {len(spots) - 1} more like it; the next is {nxt}."


@rule("P008", tier=3, severity="warning", scope="universal")
def slender_features(ctx: Context) -> Iterator[Finding]:
    """Flag fragile narrow Z-loaded necks (delamination risk) and slender cantilevered clips/fingers."""
    for f in ctx.meshes:
        for label, m in eval_targets(ctx, f):
            rep = analyze_slender_features(m)
            necks: list[dict] = rep["necks"]  # type: ignore[assignment]
            cants: list[dict] = rep["cantilevers"]  # type: ignore[assignment]
            if not necks and not cants:
                yield Finding(
                    "P008", True, "no fragile Z-loaded necks or slender cantilevered clips", label, severity="warning", tier=3
                )
                continue

            if necks:
                worst_n = necks[0]
                loc_n = worst_n["location"]
                extra_n = f" (+{len(necks) - 1} more)" if len(necks) > 1 else ""
                mass_note = (
                    f", supporting {worst_n['above_area_mm2']:.1f} mm^2 above"
                    if worst_n["carries_mass_above"]
                    else ""
                )
                msg = (
                    f"narrow Z-loaded neck ({worst_n['area_mm2']:.1f} mm^2, "
                    f"{worst_n['short_side_mm']:.1f}x{worst_n['long_side_mm']:.1f} mm over {worst_n['height_mm']:.1f} mm Z"
                    f"{mass_note}) at {list(loc_n)}{extra_n} — orient load along XY perimeters, widen neck, or add gussets/ribs"
                )
                holds = " that holds up the part above it" if worst_n["carries_mass_above"] else ""
                more_n = _more_spots(necks, m)
                yield Finding(
                    "P008",
                    False,
                    msg,
                    label,
                    float(worst_n["area_mm2"]),
                    15.0,
                    severity="warning",
                    tier=3,
                    location=loc_n,
                    plain=(
                        f"A thin section ({mm(worst_n['short_side_mm'])} thick, {mm(worst_n['long_side_mm'])} wide){holds}"
                        f" may snap along a layer line, {where(loc_n, *m.bounds)}.{more_n}"
                    ),
                    fix="Make it thicker or add a small brace where it joins the part.",
                )

            if cants:
                worst_c = cants[0]
                loc_c = worst_c["location"]
                extra_c = f" (+{len(cants) - 1} more)" if len(cants) > 1 else ""
                msg = (
                    f"slender cantilevered clip ({worst_c['length_mm']:.1f} mm long x {worst_c['width_mm']:.1f} mm wide, "
                    f"L/W={worst_c['ratio']:.1f}) at {list(loc_c)}{extra_c} — thicken clip/add gussets, orient load along "
                    f"XY perimeters, or replace thin plastic snap fingers with screw-secured keepers"
                )
                yield Finding(
                    "P008",
                    False,
                    msg,
                    label,
                    float(worst_c["ratio"]),
                    8.0,
                    severity="warning",
                    tier=3,
                    location=loc_c,
                    plain=(
                        f"A thin clip or finger ({num(worst_c['length_mm'])} mm long, {num(worst_c['width_mm'])} mm wide)"
                        f" sticks out and may snap when bent, {where(loc_c, *m.bounds)}.{_more_spots(cants, m)}"
                    ),
                    fix="Make it thicker or add a small brace where it joins the part, or hold the part with a screw instead of a snap fit.",
                )


@rule("P009", tier=1, severity="error", scope="universal")
def body_clearance(ctx: Context) -> Iterator[Finding]:
    """Separate bodies (print-in-place shells, multi-object 3MF/STEP solids) keep >= min_clearance_mm or they fuse."""
    limit = ctx.profile.min_clearance_mm
    for filename, mesh in ctx.meshes.items():
        checks = _body_checks(ctx, filename)
        count = sum(checks.counts.values())
        if count < 2 or not mesh.is_watertight:
            continue
        if checks.incomplete:
            yield Finding(
                "P009", False, f"clearance check incomplete: {checks.incomplete}", filename,
                plain=f"Not all gaps could be checked ({checks.incomplete}). Separate pieces may fuse when printed.",
                fix=f"Check every moving gap in CAD against the {limit:g} mm minimum, or split the plate into smaller jobs and recheck.",
            )
        elif not checks.near:
            note = f", closest gap {checks.min_gap:g} mm" if checks.min_gap is not None else ""
            yield Finding("P009", True, f"{count} separate bodies{note}", filename, checks.min_gap, limit)
        for gap, first, second in sorted(checks.near, key=lambda item: item[0])[:5]:
            points = surface_points(first.mesh, 600)
            other = surface_points(second.mesh, 600)
            distances, indices = cKDTree(other).query(points, k=1)
            closest = int(np.argmin(distances))
            mid = 0.5 * (points[closest] + other[int(indices[closest])])
            tolerance = _gap_tolerance(first.mesh, second.mesh)
            measured = round(gap, 3)
            if abs(measured - gap) > tolerance:
                measured = round(gap, 6)
            widen = max(1, math.ceil(round((limit - measured) * 1000, 6))) / 1000
            names = f"{first.name} and {second.name}"
            yield Finding(
                "P009", False,
                f"{names} are {measured:g} mm apart (< {limit:g} mm min clearance) — widen the gap by {widen:g} mm or join them",
                filename, measured, limit,
                location=(round(float(mid[0]), 1), round(float(mid[1]), 1), round(float(mid[2]), 1)),
                hint={
                    "bodies": [first.name, second.name],
                    "gap_mm": measured,
                    "min_clearance_mm": limit,
                    "widen_by_mm": widen,
                },
                plain=(
                    f"{names} are only {measured:g} mm apart and may fuse when printed"
                    f" (they need at least {limit:g} mm), {where(mid, *mesh.bounds)}."
                ),
                fix=f"Widen the gap by {widen:g} mm, or join the two pieces on purpose.",
            )


@rule("S001", tier=1, severity="error", scope="brief")
def piece_budget(ctx: Context) -> Iterator[Finding]:
    """Printed pieces (sum of quantities) <= max_pieces (when set in brief)."""
    n, lim = ctx.sub.pieces, ctx.brief.max_pieces
    if lim is None:
        yield Finding("S001", True, f"{n} printed pieces (no limit set)", None, float(n), tier=1)
    else:
        yield Finding(
            "S001", n <= lim, f"{n} printed pieces", None, float(n), float(lim), tier=1,
            plain=None if n <= lim else f"The design has {n} printed pieces; the brief allows {lim}.",
            fix=None if n <= lim else "Combine pieces so there are fewer to print.",
        )


@rule("S002", tier=2, severity="error", scope="brief")
def mass_budget(ctx: Context) -> Iterator[Finding]:
    """Printed mass (sliced if available, else shell+infill estimate) <= max_mass_g."""
    lim = ctx.brief.mass_limit_g
    prof = ctx.profile
    if ctx.slicer_mass_g is not None:
        mass = ctx.slicer_mass_g
        src_tag = f" ({ctx.slicer_engine} sliced)"
    else:
        qty = {p.file: p.quantity for p in ctx.sub.parts}
        mass = sum(
            estimate_mass_g(m, prof.density, wall_mm=prof.wall_mm, infill=prof.effective_infill) * qty[f]
            for f, m in ctx.meshes.items()
        )
        src_tag = " est."
    if lim is None:
        yield Finding("S002", True, f"{mass:.0f} g{src_tag} (no limit set)", None, round(mass, 1), tier=2)
    else:
        yield Finding(
            "S002", mass <= lim, f"{mass:.0f} g{src_tag} printed", None, round(mass, 1), lim, tier=2,
            plain=None if mass <= lim else f"The print would weigh about {num(mass)} g; the brief allows {num(lim)} g.",
            fix=None if mass <= lim else "Remove material, use thinner walls, or use less infill.",
        )


@rule("S003", tier=1, severity="error", scope="brief")
def fastener_budget(ctx: Context) -> Iterator[Finding]:
    """Primary fasteners (screws/bolts/pins; or all hardware if fastener_mode='all') <= max_fasteners."""
    lim = ctx.brief.max_fasteners
    n = ctx.sub.hardware_items if ctx.brief.fastener_mode == "all" else ctx.sub.fasteners
    extra = (
        f" ({ctx.sub.hardware_items} total hardware items incl. nuts/washers/inserts)"
        if ctx.sub.hardware_items > n
        else ""
    )
    if lim is None:
        yield Finding("S003", True, f"{n} fasteners{extra} (no limit set)", None, float(n), tier=1)
    else:
        yield Finding(
            "S003", n <= lim, f"{n} fasteners{extra}", None, float(n), float(lim), tier=1,
            plain=None if n <= lim else f"The design uses {plural(n, 'screw or fastener', 'screws or fasteners')}; the brief allows {lim}.",
            fix=None if n <= lim else "Use fewer screws, for example with clips or interlocking parts.",
        )


# --- Assembly and stability --------------------------------------------------


def placed_instances(ctx: Context) -> list[tuple[str, trimesh.Trimesh]]:
    out = []
    for i, inst in enumerate(ctx.sub.instances):
        m = ctx.meshes.get(inst.file)
        if m is None:
            continue
        m = m.copy()
        rx, ry, rz = (math.radians(a) for a in inst.rotate_deg)
        m.apply_transform(trimesh.transformations.euler_matrix(rx, ry, rz, "sxyz"))
        m.apply_translation(inst.translate_mm)
        out.append((f"{i}:{inst.file}", m))
    return out


@rule("A001", tier=1, severity="error", scope="universal")
def no_collisions(ctx: Context) -> Iterator[Finding]:
    """Assembled instances overlap by <= 1 mm^3 pairwise in static assembled pose (use sweep_clearance probe for insertion/removal trajectories) and cover all declared printed parts."""
    placed = placed_instances(ctx)

    # Always validate multiset coverage whenever assembly_instances is provided
    if ctx.sub.manifest_present and ctx.sub.instances:
        declared = Counter({p.file: p.quantity for p in ctx.sub.parts})
        inst_counts = Counter(inst.file for inst in ctx.sub.instances)
        if inst_counts != declared:
            yield Finding(
                "A001",
                False,
                f"assembly_instances counts {dict(inst_counts)} do not match declared parts {dict(declared)}",
                severity="warning",
                tier=1,
                plain="The assembly list in submission.json does not use each printed part the number of times it is declared.",
                fix="Make assembly_instances list every part as many times as its quantity.",
            )

    if len(placed) < 2:
        if ctx.sub.pieces > 1 and ctx.sub.manifest_present and not ctx.sub.instances:
            yield Finding(
                "A001",
                False,
                f"multi-part submission ({ctx.sub.pieces} pieces) has no assembly_instances to verify fit",
                severity="warning",
                tier=1,
                plain=f"There are {ctx.sub.pieces} printed pieces, but nothing says how they fit together, so the fit was not checked.",
                fix="Add assembly_instances to submission.json to have the fit checked.",
            )
        return

    mans = []
    for name, m in placed:
        man, ok_m, msg_m = trimesh_to_manifold(m)
        if not ok_m or man is None:
            yield Finding(
                "A001", False, f"cannot check collisions on non-manifold {name}: {msg_m}", tier=1,
                plain=f"Could not check whether the parts collide, because {name} is not a closed solid (see P001).",
                fix="Repair that part first, then check again.",
            )
            return
        mans.append((name, man))

    worst, pair = 0.0, None
    worst_labels: tuple[str, str] | None = None
    for i in range(len(mans)):
        for j in range(i + 1, len(mans)):
            ix = mans[i][1] ^ mans[j][1]
            v = 0.0 if ix.is_empty() else max(0.0, float(ix.volume()))
            if v > worst:
                worst, pair = v, f"{mans[i][0]} x {mans[j][0]}"
                worst_labels = (mans[i][0], mans[j][0])
    ok = worst <= 1.0
    a001_hint = (
        {"overlap_instances": [worst_labels[0], worst_labels[1]], "overlap_mm3": round(worst, 3)}
        if (not ok and worst_labels is not None)
        else None
    )
    yield Finding(
        "A001",
        ok,
        f"max overlap {worst:.2f} mm^3 {pair or ''}".strip(),
        None,
        round(worst, 3),
        1.0,
        tier=1,
        hint=a001_hint,
        plain=None if ok else f"Two parts overlap by {num(worst)} mm³ when assembled ({pair}), so they will not fit together.",
        fix=None if ok else "Move them apart or add clearance between them.",
    )


@rule("A002", tier=3, severity="warning", scope="universal")
def assembly_engagement(ctx: Context) -> Iterator[Finding]:
    """Assembly instances form one group through neighbors with surface gaps of at most 3 mm. The ends of a chain can be farther apart. Proximity does not prove contact, attachment or retention."""
    placed = placed_instances(ctx)
    n = len(placed)
    if n < 2:
        return
    adj: dict[int, list[int]] = {i: [] for i in range(n)}
    dists: dict[tuple[int, int], float] = {}
    closest_overall = (float("inf"), "")

    for i in range(n):
        for j in range(i + 1, n):
            d = min_surface_distance(placed[i][1], placed[j][1], n_points=800)
            dists[(i, j)] = d
            pair_s = f"{placed[i][0]} <-> {placed[j][0]}"
            if d < closest_overall[0]:
                closest_overall = (d, pair_s)
            if d <= 3.0:
                adj[i].append(j)
                adj[j].append(i)

    # BFS from node 0 to verify every instance is connected to the assembly
    seen = {0}
    stack = [0]
    while stack:
        cur = stack.pop()
        for nxt in adj[cur]:
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)

    connected = len(seen) == n
    if connected:
        yield Finding(
            "A002",
            True,
            f"All {n} instances form one group through neighbors within 3 mm "
            f"(closest gap {closest_overall[0]:.2f} mm, {closest_overall[1]}). "
            "Proximity does not prove contact, attachment or retention.",
            None,
            round(closest_overall[0], 3),
            3.0,
            severity="warning",
            tier=3,
        )
    else:
        isolated = [placed[i][0] for i in range(n) if i not in seen]
        inter_gap = min(dists[(min(i, j), max(i, j))] for i in seen for j in range(n) if j not in seen)
        yield Finding(
            "A002",
            False,
            f"{plural(len(isolated), 'instance')} ({', '.join(isolated[:3])}) disconnected from the group containing {placed[0][0]} "
            f"(minimum gap {inter_gap:.2f} mm, neighbor limit 3 mm)",
            None,
            round(inter_gap, 3),
            3.0,
            severity="warning",
            tier=3,
            plain=(
                f"{plural(len(isolated), 'part')} ({', '.join(isolated[:3])}) {'is' if len(isolated) == 1 else 'are'} "
                f"outside the group containing {placed[0][0]}. The closest gap to that group is {inter_gap:.2f} mm. "
                "Neighbors must be within 3 mm."
            ),
            fix="Check the positions and rotations in assembly_instances and look for missing parts.",
        )


def _orient_for_use(mesh: trimesh.Trimesh, rot_deg: tuple[float, float, float] | None) -> trimesh.Trimesh:
    if rot_deg is None or all(abs(a) < 1e-6 for a in rot_deg):
        return mesh
    m = mesh.copy()
    rx, ry, rz = (math.radians(a) for a in rot_deg)
    m.apply_transform(trimesh.transformations.euler_matrix(rx, ry, rz, "sxyz"))
    return m


def _load_xy_z(mesh: trimesh.Trimesh, load_point_mm: tuple[float, float, float] | None) -> tuple[np.ndarray, float]:
    if load_point_mm is not None:
        return np.array([load_point_mm[0], load_point_mm[1]], dtype=np.float64), float(load_point_mm[2])
    zmax = float(mesh.bounds[1][2])
    for band in (5.0, 15.0, 30.0):
        up = (mesh.face_normals[:, 2] > 0.5) & (mesh.triangles_center[:, 2] > zmax - band)
        w = mesh.area_faces[up]
        if len(w) and float(w.sum()) > 1e-9:
            ctr = (mesh.triangles_center[up] * w[:, None]).sum(axis=0) / float(w.sum())
            return ctr[:2], float(ctr[2])
    # Fallback: centroid of highest vertices
    top_v = mesh.vertices[mesh.vertices[:, 2] >= zmax - 2.0]
    if len(top_v):
        c = top_v.mean(axis=0)
        return c[:2], float(c[2])
    return np.asarray(mesh.center_mass[:2], dtype=np.float64), zmax


@rule("C001", tier=1, severity="error", scope="brief")
def stable(ctx: Context) -> Iterator[Finding]:
    """Free-standing designs: combined CoM inside footprint edge (>= min_com_margin_mm) with safe tip-over angle."""
    if not ctx.brief.free_standing:
        return
    from shapely.geometry import MultiPoint, Point

    prof = ctx.profile
    targets: list[tuple[str | None, trimesh.Trimesh]] = []
    placed = placed_instances(ctx)
    if len(placed) >= 2:
        combined_mesh = trimesh.util.concatenate([m for _, m in placed])
        assert isinstance(combined_mesh, trimesh.Trimesh)
        targets.append((None, _orient_for_use(combined_mesh, ctx.brief.use_rotate_deg)))
    else:
        for fname, m in ctx.meshes.items():
            targets.append((fname, _orient_for_use(m, ctx.brief.use_rotate_deg)))

    margin_lim = ctx.brief.min_com_margin_mm
    for target_name, m in targets:
        zmin = float(m.bounds[0][2])
        base = m.vertices[m.vertices[:, 2] < zmin + 0.25][:, :2]
        if len(base) < 3:
            yield Finding(
                "C001", False, "no footprint", target_name, tier=1,
                plain="The part has no flat base to stand on.", fix="Give it a flat base so it can stand on its own.",
            )
            continue
        hull = MultiPoint([tuple(p) for p in base]).convex_hull
        if hull.geom_type != "Polygon":
            yield Finding(
                "C001", False, "degenerate footprint", target_name, tier=1,
                plain="The part stands on a line or a point, not a flat base.", fix="Give it a wider flat base so it can stand on its own.",
            )
            continue
        com3 = np.asarray(m.center_mass, dtype=np.float64)
        xy = com3[:2]
        z_com = max(float(com3[2]) - zmin, 1.0)
        if ctx.brief.held_mass_kg:
            own = estimate_mass_g(m, prof.density, wall_mm=prof.wall_mm, infill=prof.effective_infill) / 1000.0
            load_xy, load_z = _load_xy_z(m, ctx.brief.load_point_mm)
            tot_m = own + ctx.brief.held_mass_kg
            xy = (xy * own + load_xy * ctx.brief.held_mass_kg) / tot_m
            z_com = max(((com3[2] - zmin) * own + max(load_z - zmin, 1.0) * ctx.brief.held_mass_kg) / tot_m, 1.0)
        com = Point(float(xy[0]), float(xy[1]))
        margin = hull.exterior.distance(com) if hull.contains(com) else -hull.exterior.distance(com)
        tip_deg = math.degrees(math.atan2(margin, z_com))
        ok = margin >= margin_lim
        yield Finding(
            "C001",
            ok,
            f"CoM {margin:.1f} mm inside footprint edge (tip angle {tip_deg:.1f} deg)",
            target_name,
            round(margin, 2),
            margin_lim,
            tier=1,
            plain=None if ok else (
                f"The part may tip over: its weight sits {mm(margin)} inside the edge of its base"
                f" (needs {mm(margin_lim)})." if margin >= 0 else
                f"The part will tip over: its weight sits {mm(-margin)} outside its base."
            ),
            fix=None if ok else "Widen the base, add weight low down, or move heavy parts closer over the base.",
        )
        if ok and tip_deg < ctx.brief.min_tip_angle_deg:
            yield Finding(
                "C001",
                False,
                f"low static tip-over angle {tip_deg:.1f} deg (recommended >= {ctx.brief.min_tip_angle_deg:.0f} deg)",
                target_name,
                round(tip_deg, 1),
                ctx.brief.min_tip_angle_deg,
                severity="warning",
                tier=3,
                plain=(
                    f"The part tips over if tilted more than {num(tip_deg)}° (aim for at least"
                    f" {num(ctx.brief.min_tip_angle_deg)}°), so a small knock could topple it."
                ),
                fix="Widen the base or lower its weight.",
            )


# --- G-code readback rules (registered in RULE_CATALOG / RULE_META) --------

_GCODE_RULES: tuple[RuleMeta, ...] = (
    RuleMeta(
        "G001",
        tier=1,
        severity="error",
        scope="gcode",
        doc="Sliced toolpath is non-empty, stays within printer bed bounds (Z >= -0.5 mm), and avoids bed exclusion zones.",
    ),
    RuleMeta(
        "G002",
        tier=2,
        severity="error",
        scope="gcode",
        doc="Real printer start and end G-code sequences are present.",
    ),
    RuleMeta(
        "G003",
        tier=2,
        severity="error",
        scope="gcode",
        doc="Layer-by-layer support and extrusion connectivity (no floating toolpath islands).",
    ),
    RuleMeta(
        "G004",
        tier=3,
        severity="warning",
        scope="gcode",
        doc="Enclosed-chamber heat-creep advisory when bed temp >= material softening temperature (exempts printers with active chamber cooling).",
    ),
    RuleMeta(
        "G005",
        tier=3,
        severity="warning",
        scope="gcode",
        doc="Minimum layer time cooling advisory (>= 6 s on upper layers).",
    ),
    RuleMeta(
        "G006",
        tier=2,
        severity="warning",
        scope="gcode",
        doc="Unexpected filament/tool changes in single-filament G-code (AMS/multicolor aware via metadata or --multicolor).",
    ),
    RuleMeta(
        "G007",
        tier=2,
        severity="warning",
        scope="gcode",
        doc="Simultaneous XYZ non-planar extrusion moves detected (exempts spiral vase); verify nozzle/fan-shroud clearance.",
    ),
    RuleMeta(
        "G008",
        tier=2,
        severity="error",
        scope="gcode",
        doc=(
            "Printer or nozzle mismatch: error for an explicitly selected printer or nozzle, warning for defaults. "
            "Missing plate printer ID and filament family mismatch are warnings."
        ),
    ),
    RuleMeta(
        "G009",
        tier=3,
        severity="warning",
        scope="gcode",
        doc="Side/auxiliary part-cooling fan proximity advisory when model extrusions enter the printer's aux-fan band.",
    ),
    RuleMeta(
        "G010",
        tier=3,
        severity="warning",
        scope="gcode",
        doc="Incompatible material families (e.g. PLA + PETG/ABS) both print model regions on one plate; support-only use is exempt.",
    ),
    RuleMeta(
        "G011",
        tier=3,
        severity="warning",
        scope="gcode",
        doc="AMS flush + prime-tower waste outweighs the printed model (suggests fewer colour changes per layer or a split).",
    ),
    RuleMeta(
        "G012",
        tier=3,
        severity="warning",
        scope="gcode",
        doc="Bed plate type vs filament: fails on a plate the slicer does not rate for the filament or a bed temp mismatch; release-agent advice (PETG/TPU on smooth plates) passes.",
    ),
    RuleMeta(
        "G013",
        tier=3,
        severity="warning",
        scope="gcode",
        doc="Brim missing where the first-layer footprint (slender base), warp-prone material or aux fan says one is needed.",
    ),
)

for _gm in _GCODE_RULES:
    RULE_META[_gm.rule_id] = _gm

RULE_CATALOG: dict[str, RuleMeta] = RULE_META


def run_rules(ctx: Context, only: set[str] | None = None) -> list[Finding]:
    out: list[Finding] = []
    for rid, fn in RULES.items():
        if only and rid not in only:
            continue
        out.extend(fn(ctx))
    return out


def describe() -> list[tuple[str, str]]:
    return [(rid, (fn.__doc__ or "").strip()) for rid, fn in RULES.items()]


def describe_detailed() -> list[dict[str, object]]:
    return [
        {
            "id": m.rule_id,
            "tier": m.tier,
            "tier_label": TIER_LABELS[m.tier],
            "severity": m.severity,
            "scope": m.scope,
            "description": m.doc,
        }
        for m in RULE_META.values()
    ]


def submission_root(path: str | Path) -> Path:
    return Path(path).resolve()
