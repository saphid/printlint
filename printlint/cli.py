"""printlint check | inspect | render | orient | rules | profiles | mcp"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from ._version import __version__
from .check import check, inspect_target
from .geometry import face_cap
from .profiles import MATERIAL_PROFILES, PRINTER_PROFILES, parse_bed_spec, resolve_profile
from .rules import TIER_LABELS, describe_detailed
from .spec import SpecError, load_brief


def _cmd_rules(as_json: bool) -> int:
    from .probes import PROBES

    rules = describe_detailed()
    probes = [
        {"id": name, "tier": 1, "tier_label": TIER_LABELS[1], "scope": "probe", "description": (fn.__doc__ or "").strip()}
        for name, fn in PROBES.items()
    ]
    extra = [
        {
            "id": "M002",
            "tier": 1,
            "tier_label": TIER_LABELS[1],
            "scope": "rebuild",
            "description": "CAD source (model.py / rebuild_cmd) reproduces every mesh within 1% volume and 0.5 mm extents (--rebuild)",
        },
    ]
    if as_json:
        print(json.dumps({"rules": rules, "probes": probes, "extra": extra}, indent=2))
        return 0

    for r in rules:
        print(f"{r['id']:<6} [{r['tier_label']:<12}] ({r['scope']:<9}) {r['description']}")
    for p in probes:
        print(f"{p['id']:<14} [{p['tier_label']:<12}] (probe)     {p['description']}")
    for e in extra:
        print(f"{e['id']:<10} [{e['tier_label']:<12}] ({e['scope']:<7})   {e['description']}")
    return 0


def _cmd_resolved_profile(a: argparse.Namespace) -> int:
    """``printlint profiles --profile F`` (or any profile flag): print the fully resolved profile."""
    bed = parse_bed_spec(a.bed) if a.bed else None
    prof = resolve_profile(
        printer=a.printer if a.printer is not None else (None if a.profile else "p1s"),
        material=a.material if a.material is not None else (None if a.profile else "pla"),
        nozzle_mm=a.nozzle,
        layer_height_mm=a.layer_height,
        bed_mm=bed,
        profile_file=a.profile,
        **_threshold_kwargs(a),
    )
    d = prof.to_dict()
    if a.json:
        print(json.dumps(d, indent=2))
        return 0
    lo, hi = d["layer_height_range_mm"]
    src = d["threshold_sources"]
    variant = f", variant {d['variant']}" if d["variant"] else ""
    print(f"printer   {d['printer']}{variant}  bed {'x'.join(f'{v:g}' for v in d['bed_mm'])} mm  (enclosed={d['enclosed']})")
    print(f"material  {d['material']}  {d['density_g_cm3']:g} g/cm^3")
    print(f"nozzle    {d['nozzle_mm']:g} mm  line width {d['line_width_mm']:g} mm ({src['line_width_mm']})")
    print(f"layers    {d['layer_height_mm']:g} mm  (range {lo:g}..{hi:g} mm, {src['layer_height_range_mm']})")
    print(f"min wall  {d['min_wall_mm']:g} mm ({src['min_wall_mm']})  min feature {d['min_feature_mm']:g} mm ({src['min_feature_mm']})")
    print(f"overhang  <= {d['max_overhang_deg']:g} deg from vertical ({src['max_overhang_deg']})  bridge <= {d['max_bridge_mm']:g} mm")
    for note in d.get("notes", []):
        print(f"note: {note}")
    return 0


def _cmd_profiles(as_json: bool) -> int:
    if as_json:
        print(
            json.dumps(
                {
                    "printers": {
                        k: {
                            "bed_mm": list(v.bed_mm),
                            "enclosed": v.enclosed,
                            "active_chamber_cooling": v.active_chamber_cooling,
                            "nozzle_mm": v.nozzle_mm,
                            "exclusion_zones_mm": [list(z) for z in v.exclusion_zones_mm],
                            "aux_fan_zones_mm": [list(z) for z in v.aux_fan_zones_mm],
                            "variants": [x.name for x in v.variants],
                        }
                        for k, v in PRINTER_PROFILES.items()
                    },
                    "materials": {
                        k: {
                            "density_g_cm3": v.density_g_cm3,
                            "default_infill": v.default_infill,
                            "max_overhang_deg": v.max_overhang_deg,
                            "max_bridge_mm": v.max_bridge_mm,
                            "min_clearance_mm": v.min_clearance_mm,
                            "softening_c": v.softening_c,
                        }
                        for k, v in MATERIAL_PROFILES.items()
                    },
                },
                indent=2,
            )
        )
        return 0
    print("Printers:")
    for k, v in PRINTER_PROFILES.items():
        if v.enclosed and v.active_chamber_cooling:
            enc = "enclosed, active chamber cooling"
        elif v.enclosed:
            enc = "enclosed"
        else:
            enc = "open"
        nozzles = "/".join(x.name for x in v.variants)
        print(
            f"  {k:<12} {v.bed_mm[0]:g}x{v.bed_mm[1]:g}x{v.bed_mm[2]:g} mm  ({enc}, default {v.nozzle_mm:g} mm nozzle"
            f"{f'; --variant {nozzles}' if nozzles else ''})"
        )
    print("\nMaterials:")
    for mk, mv in MATERIAL_PROFILES.items():
        print(
            f"  {mk:<10} {mv.density_g_cm3:.2f} g/cm^3  overhang<={mv.max_overhang_deg:g} deg  "
            f"bridge<={mv.max_bridge_mm:g} mm  clearance>={mv.min_clearance_mm:.2f} mm  soften={mv.softening_c:g} C"
        )
    return 0


def _add_threshold_args(sp: argparse.ArgumentParser) -> None:
    """Nozzle/toolhead variant and explicit threshold overrides (each wins over brief, profile file and derived values)."""
    sp.add_argument("--variant", default=None, help="named nozzle/toolhead variant of the printer (e.g. 0.6; see `printlint profiles`)")
    sp.add_argument("--line-width", type=float, default=None, help="extrusion line width in mm (default: 1.05 x nozzle)")
    sp.add_argument("--min-wall", type=float, default=None, help="minimum wall thickness in mm (default: 3 x nozzle, 1.2 mm at 0.4 mm)")
    sp.add_argument("--min-feature", type=float, default=None, help="smallest printable feature in mm (default: the nozzle diameter)")
    sp.add_argument("--max-overhang", type=float, default=None, help="steepest unsupported overhang, degrees from vertical (default: material/printer)")


def _threshold_kwargs(a: argparse.Namespace) -> dict[str, Any]:
    return {
        "variant": getattr(a, "variant", None),
        "line_width_mm": getattr(a, "line_width", None),
        "min_wall_mm": getattr(a, "min_wall", None),
        "min_feature_mm": getattr(a, "min_feature", None),
        "max_overhang_deg": getattr(a, "max_overhang", None),
    }


def _add_plate_and_faces(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--plate", type=int, default=None, help="only this plate of a multi-plate .gcode.3mf (plate_N)")
    sp.add_argument("--max-faces", type=int, default=None, help="raise the 500000 face safety cap for trusted high-poly files")


def build_parser() -> argparse.ArgumentParser:
    """Build the ``printlint`` argument parser (shared by :func:`main` and drift tests)."""
    ap = argparse.ArgumentParser(
        prog="printlint",
        description="Universal executable linter for 3D-printable STLs, 3MFs, OBJs, optional STEP/STP B-reps, CAD submissions, and sliced G-code.",
    )
    ap.add_argument("--version", action="version", version=f"printlint {__version__}")
    sp = ap.add_subparsers(dest="cmd", required=True)

    c = sp.add_parser("check", help="lint a mesh/STEP file, submission directory, or .gcode/.gcode.3mf")
    c.add_argument("target", help="path to .stl/.3mf/.obj (or .step/.stp with printlint[cad]), submission directory, or .gcode/.gcode.3mf")
    c.add_argument("--brief", default=None, help="optional typed brief.toml (omit for universal printability mode)")
    c.add_argument("--rebuild", action="store_true", help="re-run CAD source (model.py / rebuild_cmd) and compare (M002)")
    c.add_argument("--printer", default=None, help="printer profile override (default: brief printer or p1s)")
    c.add_argument("--material", default=None, help="material profile override (default: brief material or pla)")
    c.add_argument("--nozzle", type=float, default=None, help="nozzle diameter in mm (default: 0.4)")
    c.add_argument("--layer-height", type=float, default=None, help="layer height in mm (default: 0.2)")
    c.add_argument("--bed", default=None, help="custom bed size WxDxH in mm (e.g. 220x220x250)")
    c.add_argument(
        "--profile",
        default=None,
        help="custom profile: printlint .toml, or a PrusaSlicer .ini / OrcaSlicer-Bambu .json / project .3mf export (or a folder of presets)",
    )
    _add_threshold_args(c)
    c.add_argument("--slicer", default="off", choices=["off", "auto", "prusa", "orca", "bambu"], help="optional Tier-2 slicer backend")
    c.add_argument("--supports", action="store_true", help="model is intentionally printed with supports (downgrade overhang/island errors to warnings)")
    c.add_argument(
        "--mode",
        default=None,
        choices=["cad", "advisory"],
        help="check mode: 'cad' (strict default) or 'advisory' (downgrade P005/P006/P007 to warnings)",
    )
    c.add_argument(
        "--advisory",
        action="store_true",
        help="shorthand for --mode advisory (decorative/supported models)",
    )
    c.add_argument("--multicolor", action="store_true", default=None, help="allow intentional AMS/multicolor filament changes (G006)")
    _add_plate_and_faces(c)
    c.add_argument("--strict", action="store_true", help="treat warnings as failures (exit non-zero)")
    c.add_argument("--json", action="store_true", help="emit structured JSON report")

    i = sp.add_parser("inspect", help="measure extents, volume, mass, bed contact, overhangs, or G-code metadata")
    i.add_argument("target", help="path to .stl/.3mf/.obj (or .step/.stp with printlint[cad]), directory, or .gcode/.gcode.3mf")
    i.add_argument("--printer", default=None)
    i.add_argument("--material", default=None)
    i.add_argument("--nozzle", type=float, default=None)
    i.add_argument("--layer-height", type=float, default=None)
    i.add_argument("--bed", default=None)
    i.add_argument("--profile", default=None)
    _add_threshold_args(i)
    _add_plate_and_faces(i)
    i.add_argument("--json", action="store_true")

    r = sp.add_parser("render", help="render an 8-view Z-buffered PNG contact sheet (or 4-view G-code toolpath)")
    r.add_argument("target", help="path to .stl/.3mf/.obj (or .step/.stp with printlint[cad]), submission directory, or .gcode/.gcode.3mf")
    r.add_argument("-o", "--out", default="preview.png")
    r.add_argument("--blind", action="store_true", help="omit filenames from header for blind judging")
    r.add_argument("--explode", action="store_true", help="explode multi-part assembled views")
    ann = r.add_mutually_exclusive_group()
    ann.add_argument("--from-check", action="store_true", help="run check first and mark every failing finding's location")
    ann.add_argument("--annotate", default=None, metavar="REPORT_JSON", help="mark failing locations from a saved `check --json` report")
    r.add_argument("--printer", default=None, help="printer profile for --from-check")
    r.add_argument("--material", default=None, help="material profile for --from-check")
    r.add_argument("--profile", default=None, help="custom TOML profile for --from-check")
    r.add_argument("--nozzle", type=float, default=None, help="nozzle diameter in mm for --from-check")
    r.add_argument("--variant", default=None, help="nozzle/toolhead variant for --from-check")
    r.add_argument("--advisory", action="store_true", help="--from-check in advisory mode")
    r.add_argument("--supports", action="store_true", help="--from-check with intentional supports")
    _add_plate_and_faces(r)

    o = sp.add_parser("orient", help="rank print orientations and write the mesh re-oriented onto the bed")
    o.add_argument("target", help="path to .stl/.3mf/.obj (or .step/.stp with printlint[cad])")
    o.add_argument("-o", "--out", default=None, help="write the re-oriented mesh here (.stl/.obj/.ply/.3mf); omit to only report")
    o.add_argument("--index", type=int, default=0, help="which ranked suggestion to apply (0 = best)")
    o.add_argument("--printer", default=None)
    o.add_argument("--material", default=None)
    o.add_argument("--profile", default=None)
    o.add_argument("--nozzle", type=float, default=None)
    o.add_argument("--layer-height", type=float, default=None)
    o.add_argument("--variant", default=None)
    o.add_argument("--max-overhang", type=float, default=None, help="steepest unsupported overhang, degrees from vertical")
    o.add_argument("--max-faces", type=int, default=None, help="raise the 500000 face safety cap for trusted high-poly files")
    o.add_argument("--json", action="store_true")

    ru = sp.add_parser("rules", help="list every enforced rule with its epistemic tier")
    ru.add_argument("--json", action="store_true")

    pr = sp.add_parser("profiles", help="list built-in printer and material profiles, or show one resolved profile")
    pr.add_argument("--json", action="store_true")
    pr.add_argument("--printer", default=None, help="show this printer's resolved profile")
    pr.add_argument("--material", default=None)
    pr.add_argument("--nozzle", type=float, default=None)
    pr.add_argument("--layer-height", type=float, default=None)
    pr.add_argument("--bed", default=None)
    pr.add_argument("--profile", default=None, help="show the profile resolved from this .toml/.ini/.json/.3mf file or preset folder")
    _add_threshold_args(pr)

    sp.add_parser("mcp", help="start a zero-dependency MCP stdio server for LLM agents")
    return ap


def _tolerate_narrow_console() -> None:
    """Replace, rather than crash on, characters the console cannot encode.

    Redirected output on Windows uses the ANSI code page (e.g. cp1252), which has no ``≈`` or ``→``; without this a
    finding message containing one raises ``UnicodeEncodeError`` mid-report. UTF-8 streams are unaffected.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None and (getattr(stream, "encoding", None) or "").lower().replace("-", "") != "utf8":
            reconfigure(errors="replace")


def main(argv: list[str] | None = None) -> int:
    _tolerate_narrow_console()
    a = build_parser().parse_args(argv)
    max_faces = getattr(a, "max_faces", None)
    if max_faces is not None and max_faces <= 0:
        print("config error: --max-faces must be a positive integer", file=sys.stderr)
        return 2
    with face_cap(max_faces):
        return _main(a)


def _main(a: argparse.Namespace) -> int:

    if a.cmd == "rules":
        return _cmd_rules(a.json)
    if a.cmd == "profiles":
        shown = (a.printer, a.material, a.nozzle, a.layer_height, a.bed, a.profile, *_threshold_kwargs(a).values())
        if all(v is None for v in shown):
            return _cmd_profiles(a.json)
        try:
            return _cmd_resolved_profile(a)
        except (SpecError, ValueError, OSError) as e:
            print(f"profile error: {e}", file=sys.stderr)
            return 2
    if a.cmd == "mcp":
        from .mcp_server import serve_stdio

        return serve_stdio()
    if a.cmd == "render":
        from .render import load_report_findings, render

        try:
            findings: list[Any] | None = None
            if a.annotate:
                findings = load_report_findings(a.annotate)
            elif a.from_check:
                findings = check(
                    a.target,
                    printer=a.printer,
                    material=a.material,
                    profile_file=a.profile,
                    mode="advisory" if a.advisory else None,
                    supports=a.supports,
                    plate=a.plate,
                    nozzle_mm=a.nozzle,
                    variant=a.variant,
                ).findings
            print(render(a.target, a.out, blind=a.blind, explode=a.explode, plate=a.plate, findings=findings))
        except (SpecError, ValueError, OSError) as e:
            print(f"render error: {e}", file=sys.stderr)
            return 2
        return 0
    if a.cmd == "orient":
        from .orient import orient

        try:
            res = orient(
                a.target,
                a.out,
                index=a.index,
                printer=a.printer,
                material=a.material,
                profile_file=a.profile,
                nozzle_mm=a.nozzle,
                layer_height_mm=a.layer_height,
                variant=a.variant,
                max_overhang_deg=a.max_overhang,
            )
        except (SpecError, ValueError, OSError) as e:
            print(f"orient error: {e}", file=sys.stderr)
            return 2
        if a.json:
            print(json.dumps(res, indent=2))
        else:
            ch = res["chosen"]
            print(
                f"{res['source']}: suggestion {res['index']} normal {ch['normal']} -> "
                f"bed contact {ch['bed_contact_mm2']} mm^2, overhang {ch['unsupported_overhang_mm2']} mm^2, "
                f"euler_xyz_deg {ch['euler_xyz_deg']}, translation_mm {ch['translation_mm']}"
            )
            if res["out"]:
                print(res["out"])
        return 0

    bed_tuple = None
    if getattr(a, "bed", None):
        try:
            bed_tuple = parse_bed_spec(a.bed)
        except ValueError as e:
            print(f"bed error: {e}", file=sys.stderr)
            return 2

    if a.cmd == "inspect":
        try:
            info = inspect_target(
                a.target,
                printer=a.printer,
                material=a.material,
                nozzle_mm=a.nozzle,
                layer_height_mm=a.layer_height,
                bed_mm=bed_tuple,
                profile_file=a.profile,
                plate=a.plate,
                **_threshold_kwargs(a),
            )
        except (SpecError, ValueError, OSError) as e:
            print(f"inspect error: {e}", file=sys.stderr)
            return 2
        if a.json:
            print(json.dumps(info, indent=2))
        elif info["kind"] == "gcode":
            g = info["gcode"]
            plate_s = f", {g['plate_count']} plates" if g.get("plate_count", 1) > 1 else ""
            print(
                f"{g['source']}: {g['layer_count']} layers{plate_s}, {g['extents_mm']} mm, "
                f"{g['filament_g']} g, support {g['support_fraction']:.0%}, "
                f"{g['arc_moves']} arcs / {g['linear_moves']} linear"
            )
        else:
            print(f"Total: {info['pieces']} piece(s), ~{info['est_total_mass_g']} g ({info['mass_source']})")
            for p in info["parts"]:
                print(
                    f"  {p['file']}: {p['extents_mm']} mm, ~{p['est_mass_g']} g, "
                    f"bed {p['bed_contact_mm2']} mm^2 ({p['bed_contact_ratio']:.0%}), "
                    f"overhang {p.get('unsupported_overhang_mm2', 0)} mm^2, "
                    f"islands {p.get('floating_islands', 0)}, manifold={p['manifold']}"
                )
        return 0

    brief = None
    if a.brief:
        try:
            brief = load_brief(a.brief)
        except (SpecError, ValueError, OSError) as e:
            print(f"brief error: {e}", file=sys.stderr)
            return 2

    if a.advisory and a.mode == "cad":
        print("config error: cannot combine --advisory with --mode cad", file=sys.stderr)
        return 2
    eff_mode = "advisory" if a.advisory else a.mode

    try:
        rep = check(
            a.target,
            brief,
            do_rebuild=a.rebuild,
            printer=a.printer,
            material=a.material,
            nozzle_mm=a.nozzle,
            layer_height_mm=a.layer_height,
            bed_mm=bed_tuple,
            slicer=a.slicer,
            profile_file=a.profile,
            supports=a.supports,
            mode=eff_mode,
            multicolor=a.multicolor,
            plate=a.plate,
            **_threshold_kwargs(a),
        )
    except (SpecError, ValueError, OSError) as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2

    passed = rep.passed_strict if a.strict else rep.passed
    if a.json:
        print(json.dumps(rep.to_dict(), indent=2))
    else:
        for f in rep.findings:
            if not f.ok:
                tag = "FAIL" if f.severity == "error" else "WARN"
                lim = f" (limit {f.limit})" if f.limit is not None else ""
                part_s = f" {f.part}" if f.part else ""
                print(f"{tag} {f.rule}{part_s}: {f.message}{lim}")
        n_warn = sum(1 for w in rep.warnings if not w.ok)
        warn_s = f"  [{n_warn} warning(s)]" if n_warn else ""
        print(
            f"{'PASS' if passed else 'FAIL'}  score {rep.score}/10  "
            f"({sum(rep.by_check.values())}/{len(rep.by_check)} checks){warn_s}"
        )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
