"""Run all rules and probes on a submission, mesh file, or G-code; produce a report and 0-10 score."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from .gcode import check_gcode, parse_gcode, validate_plate
from .geometry import (
    analyze_overhangs,
    count_degenerate_faces,
    find_floating_islands,
    min_footprint_rect,
    suggest_print_orientations,
)
from .probes import rebuild, run_probes
from .profiles import PrintProfile, resolve_profile
from .rules import _ORIENT_FACE_CAP, Context, Finding, estimate_mass_g, eval_targets, load_scene_meshes, run_rules, scene_manifold_status
from .slicer import find_slicer, slice_stl
from .spec import MODES, Brief, SpecError, is_cad_path, is_gcode_path, load_brief, load_submission


@dataclass
class Report:
    findings: list[Finding]
    metrics: dict[str, Any] = field(default_factory=dict)

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "warning"]

    @property
    def by_check(self) -> dict[str, bool]:
        """An error-level check passes only if every one of its error findings passes."""
        out: dict[str, bool] = {}
        for f in self.errors:
            out[f.rule] = out.get(f.rule, True) and f.ok
        return out

    @property
    def passed(self) -> bool:
        return all(self.by_check.values())

    @property
    def passed_strict(self) -> bool:
        return self.passed and all(w.ok for w in self.warnings)

    @property
    def score(self) -> float:
        """10 x fraction of error-level checks passed. Checks, not findings, so multi-part designs can't dilute failures."""
        checks = self.by_check
        return round(10.0 * sum(checks.values()) / len(checks), 2) if checks else 0.0

    def to_dict(self) -> dict[str, Any]:
        serialized_findings: list[dict[str, Any]] = []
        for f in self.findings:
            fd = asdict(f)
            if fd.get("hint") is None:
                fd.pop("hint", None)
            serialized_findings.append(fd)
        return {
            "passed": self.passed,
            "score": self.score,
            "checks": self.by_check,
            "warnings": sum(1 for w in self.warnings if not w.ok),
            "metrics": self.metrics,
            "findings": serialized_findings,
        }


def _resolve_effective_profile(
    brief: Brief | None,
    *,
    printer: str | None = None,
    material: str | None = None,
    nozzle_mm: float | None = None,
    layer_height_mm: float | None = None,
    bed_mm: tuple[float, float, float] | None = None,
    profile_file: str | Path | None = None,
    variant: str | None = None,
    line_width_mm: float | None = None,
    min_wall_mm: float | None = None,
    min_feature_mm: float | None = None,
    max_overhang_deg: float | None = None,
) -> PrintProfile:
    """Resolve the active PrintProfile, merging brief defaults, profile TOML, and explicit CLI overrides.

    Explicit arguments win over the brief's keys, which win over the profile file (see ``printlint.profiles``).
    """
    base_printer = printer if printer is not None else (brief.printer if brief is not None else (None if profile_file else "p1s"))
    base_material = material if material is not None else (brief.material if brief is not None else (None if profile_file else "pla"))
    eff_nozzle = nozzle_mm if nozzle_mm is not None else (brief.nozzle_mm if brief is not None else None)
    eff_layer = layer_height_mm if layer_height_mm is not None else (brief.layer_height_mm if brief is not None else None)
    eff_bed = bed_mm if bed_mm is not None else (brief.bed_mm_override if brief is not None else None)

    def pick(explicit: Any, brief_value: Any) -> Any:
        return explicit if explicit is not None else brief_value

    return resolve_profile(
        printer=base_printer,
        material=base_material,
        nozzle_mm=eff_nozzle,
        layer_height_mm=eff_layer,
        wall_loops=(brief.wall_loops if brief is not None else 4),
        infill=(brief.infill if brief is not None else None),
        bed_mm=eff_bed,
        bed_margin_mm=(brief.bed_margin_mm if brief is not None else None),
        max_overhang_deg=pick(max_overhang_deg, brief.max_overhang_deg if brief is not None else None),
        max_bridge_mm=(brief.max_bridge_mm if brief is not None else None),
        min_wall_mm=pick(min_wall_mm, brief.min_wall_mm if brief is not None else None),
        min_clearance_mm=(brief.min_clearance_mm if brief is not None else None),
        profile_file=profile_file,
        variant=pick(variant, brief.variant if brief is not None else None),
        line_width_mm=pick(line_width_mm, brief.line_width_mm if brief is not None else None),
        min_feature_mm=pick(min_feature_mm, brief.min_feature_mm if brief is not None else None),
    )


def _collect_mesh_metrics(ctx: Context) -> dict[str, Any]:
    prof = ctx.profile
    parts_meta: list[dict[str, Any]] = []
    qty_map = {p.file: p.quantity for p in ctx.sub.parts}
    tot_mass = 0.0
    for f, m in ctx.meshes.items():
        qty = qty_map.get(f, 1)
        vol = abs(float(m.volume))
        area = float(m.area)
        mass_one = estimate_mass_g(m, prof.density, wall_mm=prof.wall_mm, infill=prof.effective_infill)
        tot_mass += mass_one * qty
        zmin = float(m.bounds[0][2])
        down = (m.face_normals[:, 2] < -0.99) & (m.triangles[:, :, 2].max(axis=1) < zmin + 0.15)
        contact = float(m.area_faces[down].sum())
        fp_area, _, _ = min_footprint_rect(m)
        objs = ctx.scene_objects.get(f)
        obj_names = [name for name, _ in objs] if objs else [Path(f).stem]
        wt_ok, man_ok = scene_manifold_status(ctx, f)
        parts_meta.append(
            {
                "file": f,
                "quantity": qty,
                "object_count": len(obj_names),
                "objects": obj_names,
                "extents_mm": [round(float(x), 2) for x in m.extents],
                "z_min_mm": round(zmin, 3),
                "volume_mm3": round(vol, 1),
                "surface_area_mm2": round(area, 1),
                "est_mass_g": round(mass_one, 1),
                "bed_contact_mm2": round(contact, 1),
                "bed_contact_ratio": round(contact / max(fp_area, 1e-6), 3),
                "triangles": int(len(m.faces)),
                "degenerate_faces": count_degenerate_faces(m),
                "watertight": wt_ok,
                "manifold": man_ok,
            }
        )
    all_objects = (
        parts_meta[0]["objects"]
        if len(parts_meta) == 1
        else [f"{p['file']}::{n}" for p in parts_meta for n in p["objects"]]
    )
    return {
        "profile": prof.to_dict(),
        "mode": ctx.brief.mode,
        "pieces": ctx.sub.pieces,
        "object_count": sum(p["object_count"] for p in parts_meta),
        "objects": all_objects,
        "fasteners": ctx.sub.fasteners,
        "hardware_items": ctx.sub.hardware_items,
        "est_total_mass_g": round(ctx.slicer_mass_g if ctx.slicer_mass_g is not None else tot_mass, 1),
        "mass_source": f"slicer:{ctx.slicer_engine}" if ctx.slicer_engine else "heuristic",
        "parts": parts_meta,
    }


def _check_plate_arg(target: Path, plate: int | None) -> None:
    """``plate`` only applies to G-code; reject it early (bad arguments, not a lint failure)."""
    if plate is None:
        return
    if not (target.is_file() and is_gcode_path(target)):
        raise SpecError("plate applies only to .gcode / .gcode.3mf targets")
    validate_plate(target, plate)


def check(
    root: str | Path,
    brief: Brief | str | Path | None = None,
    do_rebuild: bool = False,
    *,
    printer: str | None = None,
    material: str | None = None,
    nozzle_mm: float | None = None,
    layer_height_mm: float | None = None,
    bed_mm: tuple[float, float, float] | None = None,
    slicer: str = "off",
    profile_file: str | Path | None = None,
    supports: bool = False,
    mode: str | None = None,
    multicolor: bool | None = None,
    plate: int | None = None,
    variant: str | None = None,
    line_width_mm: float | None = None,
    min_wall_mm: float | None = None,
    min_feature_mm: float | None = None,
    max_overhang_deg: float | None = None,
) -> Report:
    """Check a submission directory, single mesh file (.stl/.3mf/.obj/.step/.stp), or sliced G-code (.gcode/.gcode.3mf).

    ``plate`` checks only that plate of a multi-plate .gcode.3mf. ``variant`` selects a named nozzle/toolhead
    variant of the printer; ``line_width_mm``, ``min_wall_mm``, ``min_feature_mm`` and ``max_overhang_deg``
    override the nozzle-derived or material thresholds.
    """
    target = Path(root)
    _check_plate_arg(target, plate)
    if isinstance(brief, (str, Path)):
        brief = load_brief(brief)
    eff_mode = str(mode if mode is not None else (brief.mode if brief is not None else "cad")).lower()
    if eff_mode not in MODES:
        raise SpecError(f"mode must be one of {MODES} (got {eff_mode!r})")
    prof = _resolve_effective_profile(
        brief,
        printer=printer,
        material=material,
        nozzle_mm=nozzle_mm,
        layer_height_mm=layer_height_mm,
        bed_mm=bed_mm,
        profile_file=profile_file,
        variant=variant,
        line_width_mm=line_width_mm,
        min_wall_mm=min_wall_mm,
        min_feature_mm=min_feature_mm,
        max_overhang_deg=max_overhang_deg,
    )

    # Direct G-code readback path
    if target.is_file() and is_gcode_path(target):
        try:
            findings, analysis = check_gcode(
                target,
                prof,
                max_mass_g=(brief.mass_limit_g if brief is not None else None),
                multicolor=multicolor,
                explicit_printer=(printer is not None),
                explicit_nozzle=(nozzle_mm is not None or variant is not None),
                plate=plate,
            )
        except Exception as e:
            return Report([Finding("G000", False, str(e), target.name, tier=1)])
        return Report(findings, metrics={"profile": prof.to_dict(), "mode": eff_mode, "gcode": analysis.to_metrics()})

    if brief is None:
        eff_brief = Brief.default(
            printer=printer or "p1s",
            material=material or "pla",
            nozzle_mm=prof.nozzle_mm,
            layer_height_mm=prof.layer_height_mm,
            bed_mm=prof.bed_mm,
            bed_margin_mm=prof.bed_margin_mm,
            min_wall_mm=prof.min_wall_mm,
            max_overhang_deg=prof.max_overhang_deg,
            max_bridge_mm=prof.max_bridge_mm,
            supports=supports,
            mode=eff_mode,
            profile=prof,
        )
    else:
        eff_brief = replace(brief, supports=bool(brief.supports or supports), mode=eff_mode)

    # Require submission.json when checking a directory against an explicit task brief;
    # allow zero-manifest auto-discovery for single mesh files or zero-brief ad-hoc checks.
    require_manifest = (brief is not None) and target.is_dir()
    try:
        sub = load_submission(target, require_manifest=require_manifest)
    except (SpecError, ValueError) as e:
        return Report([Finding("M000", False, str(e), tier=1)])

    meshes, scene_objects, load_errors = load_scene_meshes(sub)
    ctx = Context(
        brief=eff_brief,
        sub=sub,
        meshes=meshes,
        load_errors=load_errors,
        _profile=prof,
        scene_objects=scene_objects,
    )

    # Optional Tier-2 real slicer integration
    has_step_parts = any(is_cad_path(Path(p.file)) for p in sub.parts)
    if slicer not in ("off", "auto") and meshes and has_step_parts:
        msg = f"printlint does not pass .step/.stp files to external slicers (requested '{slicer}'); export .stl/.3mf or use --slicer off"
        return Report([Finding("S000", False, msg, tier=2)])
    elif slicer != "off" and meshes and not has_step_parts:
        found = find_slicer(slicer)
        if found is None and slicer != "auto":
            return Report([Finding("S000", False, f"requested slicer '{slicer}' is not installed", tier=2)])
        if found is not None:
            tot_sliced_g = 0.0
            sliced_ok = True
            for p in sub.parts:
                stl_p = sub.root / p.file
                if not stl_p.exists():
                    sliced_ok = False
                    break
                res = slice_stl(stl_p, ctx.profile, preferred=slicer)
                if res is None or res.analysis.filament_g is None:
                    sliced_ok = False
                    break
                tot_sliced_g += res.analysis.filament_g * p.quantity
            if sliced_ok:
                ctx.slicer_mass_g = round(tot_sliced_g, 2)
                ctx.slicer_engine = found[0]
            elif slicer != "auto":
                return Report([Finding("S000", False, f"requested slicer '{slicer}' failed to slice submission", tier=2)])

    findings = run_rules(ctx)
    if ctx.meshes:
        findings += run_probes(ctx)
    if do_rebuild:
        findings.append(rebuild(ctx))
    return Report(findings, metrics=_collect_mesh_metrics(ctx))


def inspect_target(
    root: str | Path,
    *,
    printer: str | None = None,
    material: str | None = None,
    nozzle_mm: float | None = None,
    layer_height_mm: float | None = None,
    bed_mm: tuple[float, float, float] | None = None,
    profile_file: str | Path | None = None,
    plate: int | None = None,
    variant: str | None = None,
    line_width_mm: float | None = None,
    min_wall_mm: float | None = None,
    min_feature_mm: float | None = None,
    max_overhang_deg: float | None = None,
) -> dict[str, Any]:
    """Return structured geometric or G-code measurements for any mesh, directory, or G-code."""
    target = Path(root)
    _check_plate_arg(target, plate)
    prof = resolve_profile(
        printer=printer if printer is not None else (None if profile_file else "p1s"),
        material=material if material is not None else (None if profile_file else "pla"),
        nozzle_mm=nozzle_mm,
        layer_height_mm=layer_height_mm,
        bed_mm=bed_mm,
        profile_file=profile_file,
        variant=variant,
        line_width_mm=line_width_mm,
        min_wall_mm=min_wall_mm,
        min_feature_mm=min_feature_mm,
        max_overhang_deg=max_overhang_deg,
    )
    if target.is_file() and is_gcode_path(target):
        return {"kind": "gcode", "profile": prof.to_dict(), "gcode": parse_gcode(target, plate=plate).to_metrics()}

    sub = load_submission(target, require_manifest=False)
    meshes, scene_objects, load_errors = load_scene_meshes(sub)
    brief = Brief.default(printer=printer or "p1s", material=material or "pla")
    ctx = Context(
        brief=brief,
        sub=sub,
        meshes=meshes,
        load_errors=load_errors,
        _profile=prof,
        scene_objects=scene_objects,
    )
    metrics = _collect_mesh_metrics(ctx)
    for part_m in metrics["parts"]:
        f_key = part_m["file"]
        if f_key in meshes:
            unsup_tot = 0.0
            bridge_tot = 0.0
            isl_tot = 0
            targets = eval_targets(ctx, f_key)
            for _, tm in targets:
                oh = analyze_overhangs(
                    tm,
                    overhang_deg=prof.max_overhang_deg,
                    first_layers_mm=prof.first_layers_mm,
                    max_bridge_mm=prof.max_bridge_mm,
                )
                islands = find_floating_islands(tm, first_layers_mm=prof.first_layers_mm)
                unsup_tot += oh.unsupported_area_mm2
                bridge_tot += oh.bridged_area_mm2
                isl_tot += len(islands)
            part_m["unsupported_overhang_mm2"] = round(unsup_tot, 2)
            part_m["bridged_area_mm2"] = round(bridge_tot, 2)
            part_m["floating_islands"] = isl_tot
            if len(targets) == 1 and len(targets[0][1].faces) <= _ORIENT_FACE_CAP:
                orientations = suggest_print_orientations(
                    targets[0][1],
                    overhang_deg=prof.max_overhang_deg,
                    first_layers_mm=prof.first_layers_mm,
                    max_bridge_mm=prof.max_bridge_mm,
                    current_overhang_mm2=unsup_tot,
                )
                part_m["suggested_orientations"] = [
                    {
                        "normal": list(o.normal),
                        "tilt_from_current_deg": o.tilt_from_current_deg,
                        "bed_contact_mm2": o.bed_contact_mm2,
                        "unsupported_overhang_mm2": o.unsupported_overhang_mm2,
                        "improves_current": o.improves_current,
                        **o.pose_dict(),
                    }
                    for o in orientations
                ]
    metrics["kind"] = "mesh"
    if load_errors:
        metrics["load_errors"] = load_errors
    return metrics
