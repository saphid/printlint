"""Standalone entry point for local box fit trials."""

import argparse
import json
from pathlib import Path
from typing import Any

from ..profiles import MATERIAL_PROFILES
from . import Setup, add, apply, create, inspect, recommend, record, relocate, report


class _Once(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            raise argparse.ArgumentError(self, "specify this option only once")
        setattr(namespace, self.dest, values)


def _outcomes(values: list[str]) -> dict[str, str]:
    results: dict[str, str] = {}
    for value in values:
        lid, separator, outcome = value.partition("=")
        if not separator or lid in results:
            raise ValueError("Use one LID=result per tested lid. For inconsistent repeats use mixed.")
        results[lid] = outcome
    return results


def _setup_text(setup: dict[str, Any]) -> str:
    base = f" ({setup['material_base']})" if "material_base" in setup else ""
    return (f"{setup['machine']} ({setup['printer']}) · {setup['nozzle_mm']:g} mm nozzle · "
            f"{setup['material']}{base} · {setup['process']}")


def _show_advice(advice: dict[str, Any]) -> None:
    print(f"Trial {advice['trial_id']} · {advice['joint']}")
    print(_setup_text(advice["setup"]))
    reference = advice["reference"]
    print(f"Geometry checked with PLA limits. Lid C starts at {advice['nominal_per_side_mm']} mm per side.")
    print(f"Reference only ({reference['source']}): {reference['material']} minimum clearance {reference['min_clearance_mm']} mm.")
    if reference["source"] == "generic":
        print("Unknown filament family. This is only the PLA geometry limit.")
    if fit := advice["report"]:
        print("Synthetic results" if fit["origin"] == "synthetic" else "Operator-reported fit")
        for letter, outcome in sorted(fit["outcomes"].items()):
            print(f"  {letter} · {advice['lids'][letter]['per_side_mm']} mm per side · {outcome}")
    reported = advice["evidence"] == "operator_reported"
    evidence = "operator-reported" if reported else advice["evidence"]
    print(f"Evidence: {evidence}. {advice['reason']}")
    if advice["recommendation"]:
        gap = advice["recommendation"]
        if reported:
            label = f"Based on the operator's fit report, use lid {gap['lid']}'s nominal design gap"
        else:
            label = f"Use lid {gap['lid']}'s nominal gap"
        print(f"{label}: {gap['per_side_mm']} mm per side, {gap['total_mm']} mm total per axis.")
        print("Run apply with this source, trial and setup to make a new sibling. Recheck the full-size fit.")
    else:
        if preview := advice["synthetic_preview"]:
            print(f"Synthetic preview only: lid {preview['lid']}, {preview['per_side_mm']} mm per side.")
        print("No applicable recommendation.")
    print(advice["scope"])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m printlint.fit_sample",
        allow_abbrev=False,
        description="Try a fitted-box slip joint with one small body and lid C. No slicing, sending or printing.",
        epilog="Use the same named setup throughout. Geometry uses PLA limits. A sample cannot confirm full-size fit.",
    )
    commands = parser.add_subparsers(dest="action", required=True)
    for action, description in (
        ("create", "Make a new trial with only the common body and nominal lid C."),
        ("inspect", "Verify and resume a trial, showing files, clearances and any choice."),
        ("add", "Add one lid: B then A for a tighter fit, D then E for more room."),
        ("record", "Finish the trial with the tested preference, or none. Cannot be overwritten."),
        ("report", "Finish the trial with per-lid results instead of a single preference. Cannot be overwritten."),
        ("recommend", "Check this setup and explain the tested clearance, if any. Synthetic results are preview only."),
        ("relocate", "Verify a moved trial at its new path against the now absent previous path."),
        ("apply", "Apply only the selected gap to a new full-size sibling, without jobs or confirmations."),
    ):
        command = commands.add_parser(action, help=description, description=description, allow_abbrev=False)
        command.add_argument("source", type=Path, help="original printlint project directory containing design/design.json")
        command.add_argument("trial", type=Path, help="independent trial directory (new for create)")
        if action == "inspect":
            continue
        if action == "add":
            command.add_argument("letter", choices=list("ABDE"))
        if action == "record":
            command.add_argument("choice", choices=[*"ABCDE", "none"])
        if action == "report":
            command.add_argument("results", nargs="+", metavar="LID=result", help="one per tested lid: tight, fits, loose or mixed")
            command.add_argument("--origin", choices=("operator", "synthetic"), required=True, action=_Once,
                                 help="operator for observed fits only, synthetic for examples and tests")
        if action == "recommend":
            command.add_argument("--json", action="store_true", help="print structured advice. Exit 1 without an applicable gap")
        if action == "relocate":
            command.add_argument("--from", dest="previous", type=Path, action=_Once, required=True, help="previous trial path")
        if action == "apply":
            command.add_argument("output", type=Path, help="new directory beside the original project")
        command.add_argument("--printer", action=_Once, required=True, help="source printer profile key, e.g. mk4")
        command.add_argument("--machine", action=_Once, required=True, help="exact machine and variant or preset name")
        command.add_argument("--material", action=_Once, required=True, help="exact material or filament preset name")
        command.add_argument("--material-base", action=_Once, choices=sorted(MATERIAL_PROFILES),
                             help="material family for a named filament, e.g. petg. Include from create onward")
        command.add_argument("--nozzle", action=_Once, required=True, type=float, help="source nozzle diameter in mm")
        command.add_argument("--process", action=_Once, required=True, help="exact process preset and any overrides")
    args = parser.parse_args(argv)
    source, trial = args.source, args.trial
    try:
        if args.action == "inspect":
            state = inspect(source, trial)
        else:
            setup = Setup(args.printer, args.machine, args.material, args.nozzle, args.process, args.material_base)
            if args.action == "create":
                state = create(source, trial, setup)
            elif args.action == "add":
                state = add(source, trial, setup, args.letter)
            elif args.action == "record":
                state = record(source, trial, setup, args.choice)
            elif args.action == "report":
                state = report(source, trial, setup, _outcomes(args.results), origin=args.origin)
            elif args.action == "relocate":
                state = relocate(source, trial, setup, args.previous)
            elif args.action == "recommend":
                advice = recommend(source, trial, setup)
                if args.json:
                    print(json.dumps(advice, indent=2, allow_nan=False))
                else:
                    _show_advice(advice)
                return int(advice["recommendation"] is None)
            else:
                result = apply(source, trial, setup, args.output)
                gap = result["design"]["clearance_mm"]
                print(f"{result['page']}: {result['status']}. {gap} mm per side, {2 * gap} mm total.")
                print("PLA geometry limits only. No jobs, print or fit confirmation. Check the full-size design and setup separately.")
                return 0 if result["geometry_strict"] else 1
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(f"Trial {state['trial_id']} · guide: {trial / 'README.md'}")
    print(f"Operator setup (not verified): {_setup_text(state['setup'])}")
    print("Geometry uses PLA limits. Check the actual material and process separately.")
    print(f"One common body: {state['body']}")
    if "report" in state:
        print("Synthetic results" if state["report"]["origin"] == "synthetic" else "Operator-reported fit")
    for letter, lid in sorted(state["lids"].items()):
        result = state.get("report", {}).get("outcomes", {}).get(letter)
        label = f" · {result}" if result else ""
        print(f"{letter}: {lid['file']} · {lid['per_side_mm']} mm per side, {lid['total_mm']} mm total{label}")
    print(f"Sample preference: {state['choice'] or 'pending'}. Not proof of full-size fit.")
    if "report" in state:
        print("Run recommend with the same setup for guidance.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
