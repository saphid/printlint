"""printlint check | inspect | render | orient | rules | profiles | project | handoff | folio-return | mcp"""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import ExitStack
from typing import Any, TextIO, cast

from ._feedback_kinds import KINDS
from ._project_spec import DESCRIPTION, PRESET
from ._version import __version__
from .check import Report, check, inspect_target
from .plain import plural, printer_label, profile_label, words
from .profiles import MATERIAL_PROFILES, PRINTER_PROFILES, parse_bed_spec
from .spec import SpecError, load_brief


def _cmd_rules(as_json: bool) -> int:
    from .probes import PROBES
    from .rules import TIER_LABELS, describe_detailed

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
        print(f"  {k:<12} {v.bed_mm[0]:g}x{v.bed_mm[1]:g}x{v.bed_mm[2]:g} mm  ({enc}, default {v.nozzle_mm:g} mm nozzle)")
    print("\nMaterials:")
    for mk, mv in MATERIAL_PROFILES.items():
        print(
            f"  {mk:<10} {mv.density_g_cm3:.2f} g/cm^3  overhang<={mv.max_overhang_deg:g} deg  "
            f"bridge<={mv.max_bridge_mm:g} mm  clearance>={mv.min_clearance_mm:.2f} mm  soften={mv.softening_c:g} C"
        )
    return 0


def _add_plate_and_faces(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--plate", type=int, default=None, help="only this plate of a multi-plate .gcode.3mf (plate_N)")
    sp.add_argument("--max-faces", type=int, default=None, help="raise the 500000 face safety cap for trusted high-poly files")


def _add_check_options(parser: argparse.ArgumentParser | argparse._ArgumentGroup) -> None:
    parser.add_argument("--brief", default=None, help="optional typed brief.toml (omit for universal printability mode)")
    parser.add_argument("--rebuild", action="store_true", help="re-run CAD source (model.py / rebuild_cmd) and compare (M002)")
    parser.add_argument("--printer", default=None, help="printer profile override (default: brief printer or p1s)")
    parser.add_argument("--material", default=None, help="material profile override (default: brief material or pla)")
    parser.add_argument("--nozzle", type=float, default=None, help="nozzle diameter in mm (default: 0.4)")
    parser.add_argument("--layer-height", type=float, default=None, help="layer height in mm (default: 0.2)")
    parser.add_argument("--bed", default=None, help="custom bed size WxDxH in mm (e.g. 220x220x250)")
    parser.add_argument("--profile", default=None, help="custom TOML printer/material profile file")
    parser.add_argument("--slicer", default="off", choices=["off", "auto", "prusa", "orca", "bambu"], help="optional Tier-2 slicer backend")
    parser.add_argument("--supports", action="store_true", help="model is intentionally printed with supports (downgrade overhang/island errors to warnings)")
    parser.add_argument(
        "--mode",
        default=None,
        choices=["cad", "advisory"],
        help="check mode: 'cad' (strict default) or 'advisory' (downgrade P005/P006/P007 to warnings)",
    )
    parser.add_argument(
        "--advisory",
        action="store_true",
        help="shorthand for --mode advisory (decorative/supported models)",
    )
    parser.add_argument("--multicolor", action="store_true", default=None, help="allow intentional AMS/multicolor filament changes (G006)")


class _ProjectOption(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            raise argparse.ArgumentError(self, "do not repeat this project option")
        setattr(namespace, self.dest, values)


def build_parser() -> argparse.ArgumentParser:
    """Build the ``printlint`` argument parser (shared by :func:`main` and drift tests)."""
    ap = argparse.ArgumentParser(
        prog="printlint",
        description="Universal executable linter for 3D-printable STLs, 3MFs, OBJs, optional STEP/STP B-reps, CAD submissions, and sliced G-code.",
    )
    ap.add_argument("--version", action="version", version=f"printlint {__version__}")
    sp = ap.add_subparsers(dest="cmd", required=True)

    maker = sp.add_parser("project", help="create, revise or resume a fitted box or Folio media case",
                          epilog='Start: printlint project box "box with lid inside 80x50x25 mm" --printer mk4, or printlint project media --design folio. '
                                 'For labeled Folio STLs: printlint handoff media pair')
    maker.add_argument("target", help="new project folder, or existing folder to resume")
    maker.add_argument("request", nargs="?", help="box with lid inside LENGTH x WIDTH x HEIGHT mm, or sliding case for 4 SD cards, 4 microSD cards and 2 USB-C drives")
    maker.add_argument("--design", choices=["folio"], action=_ProjectOption, help="Folio: fixed 4 SD / 4 microSD / 2 USB-C, P1S/PETG vendor handoff")
    maker.add_argument("--sd-push", type=float, action=_ProjectOption, help="Folio SD push opening diameter in mm (15–18)")
    maker.add_argument("--rail-gap", type=float, action=_ProjectOption, help="Folio horizontal gap per rail in mm (0.38–0.55)")
    maker.add_argument("--from", action=_ProjectOption, dest="source", help="revise another project's parameters into a new folder")
    maker.add_argument("--printer", action=_ProjectOption, choices=sorted(PRINTER_PROFILES), help="geometry profile (default generic; saved profile on revision)")
    maker.add_argument("--preset", action=_ProjectOption, choices=[PRESET], help=f"slice locally: {DESCRIPTION}")
    for option in ("length", "width", "height"):
        maker.add_argument(f"--{option}", action=_ProjectOption, type=float, help=f"revise inside {option} in mm with --from")
    maker.add_argument("--wall", action=_ProjectOption, type=float, help="wall, floor and roof in mm (default 2)")
    maker.add_argument("--clearance", action=_ProjectOption, type=float, help="gap per side in mm (default 0.3)")
    maker.add_argument("--engagement", action=_ProjectOption, type=float, help="skirt depth in mm (default 8)")
    maker.add_argument("--counts", action=_ProjectOption, nargs=3, metavar=("PART", "USABLE", "FAILED"), help="observed body or lid totals, not increments")
    maker.add_argument("--fit", action=_ProjectOption, choices=["pending", "failed", "assembled"], help="actual operator observation only")
    maker.add_argument("--json", action="store_true", help="return the project summary as JSON")

    pair = sp.add_parser("handoff", help="prepare or verify a labeled Folio STL pair for manual slicing",
                         description="Copy a strict Folio tray and lid for P1S/PETG vendor handoff. Never slices or sends jobs.")
    pair.add_argument("target", help="original Folio project directory (read only)")
    pair.add_argument("directory", help="new folder outside the project, or the existing pair with --verify")
    pair.add_argument("--verify", action="store_true", help="check both copies and manifest against the original without writing")
    pair.add_argument("--json", action="store_true", help="return the manifest and import instructions as JSON")

    review = sp.add_parser("folio-return", help="compare two returned Studio plates to an issued Folio pair offline",
                           allow_abbrev=False, description="Review separately sliced P1S/PETG Folio files. Labels cannot prove origin.")
    review.add_argument("target", help="original Folio project folder")
    review.add_argument("pair", help="issued handoff folder with manifest and labeled STLs")
    review.add_argument("--tray", required=True, action=_ProjectOption, help="Studio single-plate tray archive (.gcode.3mf)")
    review.add_argument("--lid", required=True, action=_ProjectOption, help="Studio single-plate lid archive (.gcode.3mf)")
    review.add_argument("--out", required=True, action=_ProjectOption, help="new independent folder for the report and toolpaths")
    review.add_argument("--json", action="store_true", help="emit the structured review")

    c = sp.add_parser("check", help="lint a mesh/STEP file, submission directory, or .gcode/.gcode.3mf")
    c.add_argument("target", help="path to .stl/.3mf/.obj (or .step/.stp with printlint[cad]), submission directory, or .gcode/.gcode.3mf")
    _add_check_options(c)
    _add_plate_and_faces(c)
    c.add_argument("--strict", action="store_true", help="treat warnings as failures (exit non-zero)")
    c.add_argument("--json", action="store_true", help="emit structured JSON report")
    c.add_argument("--details", action="store_true", help="also print each finding's exact measurements and limit")
    c.add_argument(
        "--no-feedback-hint",
        action="store_true",
        help="do not print the 'printlint feedback' hint after problems (or set PRINTLINT_NO_FEEDBACK_HINT=1)",
    )

    i = sp.add_parser("inspect", help="measure extents, volume, mass, bed contact, overhangs, or G-code metadata")
    i.add_argument("target", help="path to .stl/.3mf/.obj (or .step/.stp with printlint[cad]), directory, or .gcode/.gcode.3mf")
    i.add_argument("--printer", default=None)
    i.add_argument("--material", default=None)
    i.add_argument("--nozzle", type=float, default=None)
    i.add_argument("--layer-height", type=float, default=None)
    i.add_argument("--bed", default=None)
    i.add_argument("--profile", default=None)
    _add_plate_and_faces(i)
    i.add_argument("--json", action="store_true")

    r = sp.add_parser("render", help="render an 8-view Z-buffered PNG contact sheet (or 4-view G-code toolpath)")
    r.add_argument("target", help="path to .stl/.3mf/.obj (or .step/.stp with printlint[cad]), submission directory, or .gcode/.gcode.3mf")
    r.add_argument("-o", "--out", default="preview.png")
    r.add_argument("--blind", action="store_true", help="omit filenames from header for blind judging")
    r.add_argument("--explode", action="store_true", help="explode multi-part assembled views")
    ann = r.add_mutually_exclusive_group()
    ann.add_argument("--from-check", action="store_true", help="run check with the supplied settings and mark located failures")
    ann.add_argument("--annotate", default=None, metavar="REPORT_JSON", help="mark failing locations from a saved `check --json` report")
    _add_check_options(r.add_argument_group("Settings for --from-check"))
    _add_plate_and_faces(r)

    o = sp.add_parser("orient", help="rank print orientations and write the mesh re-oriented onto the bed")
    o.add_argument("target", help="path to .stl/.3mf/.obj (or .step/.stp with printlint[cad])")
    o.add_argument("-o", "--out", default=None, help="write the re-oriented mesh here (.stl/.obj/.ply/.3mf); omit to only report")
    o.add_argument("--index", type=int, default=0, help="which ranked suggestion to apply (0 = best)")
    o.add_argument(
        "--seat",
        action="store_true",
        help="keep the current orientation and only move the part so it sits on the bed (Z=0)",
    )
    o.add_argument("--printer", default=None)
    o.add_argument("--material", default=None)
    o.add_argument("--profile", default=None)
    o.add_argument("--max-faces", type=int, default=None, help="raise the 500000 face safety cap for trusted high-poly files")
    o.add_argument("--json", action="store_true")

    ru = sp.add_parser("rules", help="list every enforced rule with its epistemic tier")
    ru.add_argument("--json", action="store_true")

    pr = sp.add_parser("profiles", help="list built-in printer and material profiles")
    pr.add_argument("--json", action="store_true")

    sp.add_parser("mcp", help="start a zero-dependency MCP stdio server for LLM agents")

    fb = sp.add_parser(
        "feedback",
        help="preview a link to report something confusing or wrong on GitHub",
        description=(
            "Preview a GitHub issue locally. Opening the link sends the fields to GitHub. Only Create posts a public issue. "
            "Pipe a check into it (printlint check part.stl | printlint feedback) or use --last. "
            "With a pipe or no interactive terminal, printlint only prints the link. Your model file is never uploaded."
        ),
    )
    fb.add_argument("--kind", choices=list(KINDS), default=None, help="confusing, wrong, install or idea (asked if omitted)")
    fb.add_argument("-m", "--message", default=None, help="one line on what happened (asked if omitted)")
    fb.add_argument("--last", action="store_true", help="include the last scrubbed text check from the past 24 hours")
    fb.add_argument("--no-open", action="store_true", help="print the preview and link without prompts or a browser")
    fb.add_argument("--save-output", metavar="FILE", help="write the scrubbed report to a new file for you to review and attach yourself")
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
    if a.cmd == "check":
        from . import feedback

        feedback.clear_last_check()
    max_faces = getattr(a, "max_faces", None)
    if max_faces is not None and max_faces <= 0:
        print("config error: --max-faces must be a positive integer", file=sys.stderr)
        return 2
    with ExitStack() as stack:
        if max_faces is not None:
            from .geometry import face_cap

            stack.enter_context(face_cap(max_faces))
        if a.cmd == "check" and not a.json:
            return _check_with_record(a, list(sys.argv[1:] if argv is None else argv))
        return _main(a)


class _Recorder:
    """Pass-through text stream that also keeps a copy of what was written."""

    def __init__(self, stream: TextIO, sink: list[str]) -> None:
        self._stream = stream
        self._sink = sink

    def write(self, text: str) -> int:
        self._sink.append(text)
        return self._stream.write(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


def _check_with_record(a: argparse.Namespace, argv: list[str]) -> int:
    """Run a human-readable check, save its text for `printlint feedback --last`, and add the feedback hint."""
    from . import feedback

    written: list[str] = []
    real_out = sys.stdout
    sys.stdout = cast(TextIO, _Recorder(real_out, written))
    try:
        code = _main(a)
    finally:
        sys.stdout = real_out
    text = "".join(written)
    if code in (0, 1) and text:
        feedback.save_last_check(argv, text)
    problems = any(ln.startswith(("FAIL ", "WARN ")) for ln in text.splitlines())
    if problems and feedback.hint_enabled(sys.stdout, a.no_feedback_hint):
        print(feedback.format_hint())
    return code


def _cmd_render(args: argparse.Namespace, report: Report | None = None) -> int:
    from .render import load_report_findings, render_with_markers

    try:
        findings: list[Any] | None = report.findings if report is not None else None
        if args.annotate:
            findings = load_report_findings(args.annotate)
        out, drawn = render_with_markers(
            args.target, args.out, blind=args.blind, explode=args.explode, plate=args.plate, findings=findings
        )
    except (SpecError, ValueError, OSError) as error:
        print(f"render error: {error}", file=sys.stderr)
        return 2
    print(out)
    if findings is not None:
        note = "" if drawn else " (no located findings shown; see the check report for the verdict)"
        print(f"Markers: {drawn}{note}", file=sys.stderr)
    return 0


def _cmd_project(args: argparse.Namespace) -> int:
    from .project import project
    from .project._page import dimensions, estimates

    options = vars(args).copy()
    options.pop("cmd")
    options.pop("json")
    try:
        if args.counts:
            name, usable, failed = args.counts
            options["counts"] = (name, int(usable), int(failed))
        result = project(**options)
    except (ValueError, OSError) as error:
        if args.json:
            print(json.dumps({"error": str(error)}))
        else:
            print(f"project error: {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2, allow_nan=False))
    else:
        design, operator = result["design"], result["operator"]
        print(f"{result['status']} · {design['printer']} / {design.get('material', 'pla').upper()} · open {result['page']}")
        if design["schema"] == "printlint.folio":
            slide = result["loaded_fit"]["slide"]
            print(f"Folio · closed {dimensions(result['outside_mm'])} · 1 tray and 1 sliding lid · {result['mass_g']:g} g geometry estimate / 90 g")
            print(" · ".join(f"{item['count']} {name} {dimensions(item['size_mm'])}" for name, item in design["items"].items()))
            print(f"SD push Ø{design['sd_push_mm']:g} mm · rail gap {design['rail_gap_mm']:g} mm per side · no latch")
            print(f"Virtual slide {slide['travel_mm']:g} mm · tray gap {slide['tray']['gap_mm']:.2f} mm · item gap {slide['items']['gap_mm']:.2f} mm")
        else:
            print(f"Closed inside {dimensions(design['inside_mm'])} · outside {dimensions(result['outside_mm'])}")
            print(f"Wall {design['wall_mm']:g} mm · gap {design['clearance_mm']:g} mm per side · engagement {design['engagement_mm']:g} mm · no latch")
        for item in result["checks"]:
            if not item["ok"]:
                print(f"{item['rule']}: {item['message']}")
        if result["jobs"]:
            print(f"{DESCRIPTION} · total estimate {estimates(result['estimates'])}")
            for name, job in result["jobs"].items():
                outcome = "strict pass" if job["strict"] else "review required"
                print(f"{name}: {job['layer_count']} layers · {job['nozzle_temp_c']}/{job['bed_temp_c']} °C · {outcome}")
                for item in job["failures"]:
                    print(f"{item['rule']}: {item['message']}")
        print(" · ".join(f"{name}: {good}/1 usable, {bad} failed" for name, (good, bad) in operator["counts"].items()))
        print(f"Operator fit: {operator['fit']}. {result['next']}")
        if result["status"] == "design-only":
            print(f"{DESCRIPTION} — in the project folder: printlint project . --preset {PRESET}")
    return int(result["status"] in ("design-failed", "review-required"))


def _main(a: argparse.Namespace) -> int:

    if a.cmd == "folio-return":
        from .project._page import estimates
        from .project.folio_return import describe as describe_plate
        from .project.folio_return import folio_return

        try:
            review = folio_return(a.target, a.pair, tray=a.tray, lid=a.lid, out=a.out)
        except (ValueError, OSError) as error:
            if a.json:
                print(json.dumps({"error": str(error)}))
            else:
                print(f"Folio return error: {error}", file=sys.stderr)
            return 2
        if a.json:
            print(json.dumps(review, indent=2, allow_nan=False))
        else:
            print(f"Folio returns · {review['status']} · open {review['page']}")
            for role, job in review["jobs"].items():
                print(f"{role.title()} · {describe_plate(job)}")
                if job["preview"]:
                    print(f"  Toolpaths · {review['previews'][role]}")
                for reason in job["reasons"]:
                    print(f"  Stop. {reason}")
            if review["status"] == "consistent":
                print(f"Total estimate · {estimates(review['estimates'])}")
            print(f"Detailed report · {review['report']}")
            print(review["next"], review["limits"])
        return int(review["status"] == "stop")
    if a.cmd == "handoff":
        from .project.handoff import handoff

        try:
            pair = handoff(a.target, a.directory, verify=a.verify)
        except (ValueError, OSError) as error:
            if a.json:
                print(json.dumps({"error": str(error)}))
            else:
                print(f"handoff error: {error}", file=sys.stderr)
            return 2
        print(json.dumps(pair, indent=2) if a.json else f"Folio pair {pair['action']} in {a.directory}\n{pair['next']}")
        return 0
    if a.cmd == "project":
        return _cmd_project(a)
    if a.cmd == "rules":
        return _cmd_rules(a.json)
    if a.cmd == "profiles":
        return _cmd_profiles(a.json)
    if a.cmd == "mcp":
        from .mcp_server import serve_stdio

        return serve_stdio()
    if a.cmd == "feedback":
        from . import feedback

        return feedback.run(a.kind, a.message, a.last, a.no_open, sys.stdout, a.save_output)
    if a.cmd == "render" and not a.from_check:
        return _cmd_render(a)
    if a.cmd == "orient":
        from .orient import orient

        try:
            res = orient(
                a.target, a.out, index=a.index, printer=a.printer, material=a.material, profile_file=a.profile, seat=a.seat
            )
        except (SpecError, ValueError, OSError) as e:
            print(f"orient error: {e}", file=sys.stderr)
            return 2
        if a.json:
            print(json.dumps(res, indent=2))
        else:
            ch = res["chosen"]
            pose = "current orientation, seated on the bed" if res["seat"] else f"suggestion {res['index']}"
            if res["seat"] and not res["seat_viable"]:
                pose = "lowest point moved to Z=0; check bed fit and grounding before printing"
            print(
                f"{res['source']}: {pose} normal {ch['normal']} -> "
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
            )
        except (SpecError, ValueError, OSError) as e:
            print(f"inspect error: {e}", file=sys.stderr)
            return 2
        load_errors = info.get("load_errors", {})
        for filename, reason in load_errors.items():
            print(f"inspect error: could not load {filename}: {reason}", file=sys.stderr)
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
            if not load_errors:
                print(f"Total: {info['pieces']} piece(s), ~{info['est_total_mass_g']} g ({info['mass_source']})")
            for p in info["parts"]:
                position = f"bottom Z={p['z_min_mm']:g} mm"
                contact = f"bed contact {p['bed_contact_mm2']} mm^2 ({p['bed_contact_ratio']:.0%})"
                if not p["on_bed"]:
                    side = "above" if p["z_min_mm"] > 0 else "below"
                    position = f"bottom {abs(p['z_min_mm']):g} mm {side} the bed"
                    contact += f", if seated {p['seated_bed_contact_mm2']} mm^2 ({p['seated_bed_contact_ratio']:.0%})"
                print(
                    f"  {p['file']}: {p['extents_mm']} mm, ~{p['est_mass_g']} g, "
                    f"{position}, {contact}, "
                    f"overhang {p.get('unsupported_overhang_mm2', 0)} mm^2, "
                    f"islands {p.get('floating_islands', 0)}, manifold={p['manifold']}"
                )
        return 1 if load_errors else 0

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
        )
    except (SpecError, ValueError, OSError) as e:
        print(f"config error: {e}", file=sys.stderr)
        return 2

    if a.cmd == "render":
        return _cmd_render(a, rep)
    if a.json:
        data = rep.to_dict(strict=a.strict)
        print(json.dumps(data, indent=2))
        passed = data["passed"]
    else:
        passed = rep.passed_strict if a.strict else rep.passed
        _print_report(rep, passed, details=a.details)
    return 0 if passed else 1


def _print_report(rep: Report, passed: bool, *, details: bool) -> None:
    """Give the verdict once, then show blocking findings before advice."""
    errors = [finding for finding in rep.errors if not finding.ok]
    warnings = [finding for finding in rep.warnings if not finding.ok]
    counts = []
    if errors:
        counts.append(plural(len(errors), "problem"))
    if warnings:
        counts.append(plural(len(warnings), "warning"))
    summary = ", ".join(counts) or "no problems found"
    if not passed and not errors:
        summary += " (--strict treats warnings as failures)"
    profile = rep.metrics.get("profile")
    if profile:
        printer = printer_label(profile["printer_base"], profile["printer"])
        material = profile_label(profile["material_base"], profile["material"])
        summary += f" | Profile: {printer} / {material} / {profile['nozzle_mm']:g} mm nozzle"
    print(f"{'PASS' if passed else 'FAIL'}: {summary}")

    for f in errors + warnings:
        tag = "FAIL" if f.severity == "error" else "WARN"
        part_s = f" {f.part}" if f.part else ""
        technical = f"{f.message}{f' (limit {f.limit})' if f.limit is not None else ''}"
        plain, fix = words(f)
        if plain is None:
            print(f"{tag} {f.rule}{part_s}: {technical}")
            continue
        print(f"{tag} {f.rule}{part_s}: {plain}")
        if fix:
            print(f"     Fix: {fix}")
        if details:
            print(f"     Details: {technical}")


if __name__ == "__main__":
    sys.exit(main())
