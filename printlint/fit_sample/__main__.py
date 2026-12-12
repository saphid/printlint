"""Standalone entry point for local box fit trials."""

import argparse
from pathlib import Path

from . import Setup, add, apply, create, inspect, record


class _SetupOption(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        if getattr(namespace, self.dest) is not None:
            raise argparse.ArgumentError(self, "specify each setup option only once")
        setattr(namespace, self.dest, values)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m printlint.fit_sample",
        allow_abbrev=False,
        description="Try a fitted-box slip joint with one small body and lid C. No slicing, sending or printing.",
        epilog="Start with create --help. Use the same named setup for every change. A preference is not full-size fit proof.",
    )
    commands = parser.add_subparsers(dest="action", required=True)
    for action, description in (
        ("create", "Make a new trial with only the common body and nominal lid C."),
        ("inspect", "Verify and resume a trial, showing files, clearances and any choice."),
        ("add", "Add one lid: B then A for a tighter fit, D then E for more room."),
        ("record", "Finish the trial with the tested preference, or none. Cannot be overwritten."),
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
        if action == "apply":
            command.add_argument("output", type=Path, help="new directory beside the original project")
        command.add_argument("--printer", action=_SetupOption, required=True, help="source printer profile key, e.g. mk4")
        command.add_argument("--machine", action=_SetupOption, required=True, help="exact machine and variant or preset name")
        command.add_argument("--material", action=_SetupOption, required=True, help="exact material or filament preset name")
        command.add_argument("--nozzle", action=_SetupOption, required=True, type=float, help="source nozzle diameter in mm")
        command.add_argument("--process", action=_SetupOption, required=True, help="exact process preset and any overrides")
    args = parser.parse_args(argv)
    source, trial = args.source, args.trial
    try:
        if args.action == "inspect":
            state = inspect(source, trial)
        else:
            setup = Setup(args.printer, args.machine, args.material, args.nozzle, args.process)
            if args.action == "create":
                state = create(source, trial, setup)
            elif args.action == "add":
                state = add(source, trial, setup, args.letter)
            elif args.action == "record":
                state = record(source, trial, setup, args.choice)
            else:
                result = apply(source, trial, setup, args.output)
                gap = result["design"]["clearance_mm"]
                print(f"{result['page']}: {result['status']}. {gap} mm per side, {2 * gap} mm total.")
                print("No jobs, print or fit confirmation. Check the full-size design and setup separately.")
                return 0 if result["geometry_strict"] else 1
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(f"Trial {state['trial_id']} · guide: {trial / 'README.md'}")
    print(f"Operator setup (not verified): {state['setup']}")
    print(f"One common body: {state['body']}")
    for letter, lid in sorted(state["lids"].items()):
        print(f"{letter}: {lid['file']} · {lid['per_side_mm']} mm per side, {lid['total_mm']} mm total")
    print(f"Sample preference: {state['choice'] or 'pending'}. Not proof of full-size fit.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
