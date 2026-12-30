"""Create or revise an open organizer without interpreting free-form text."""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path
from typing import Any

from ...profiles import PRINTER_PROFILES
from . import Organizer, generate, load_design, solve


class _Once(argparse.Action):
    def __call__(
        self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: Any, option_string: str | None = None
    ) -> None:
        if hasattr(namespace, self.dest):
            parser.error(f"Specify {option_string} only once.")
        setattr(namespace, self.dest, tuple(values) if isinstance(values, list) else values)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m printlint.design.organizer",
        description="Fit identical rectangular items in an open tray. All dimensions in mm. Geometry only.",
        epilog="Example: %(prog)s --item-mm 36 26 12 --quantity 6 --clearance-mm 0.5 --envelope-mm 120 90 16 -o first",
        allow_abbrev=False,
        argument_default=argparse.SUPPRESS,
    )
    parser.add_argument("--from", dest="source", type=Path, action=_Once, metavar="DESIGN.JSON", help="revise saved inputs")
    parser.add_argument("--item-mm", type=float, nargs=3, metavar=("X", "Y", "Z"), action=_Once, help="one measured item, Z stays upright")
    parser.add_argument("--quantity", type=int, action=_Once, help="number of items (1 to 32)")
    parser.add_argument("--clearance-mm", type=float, action=_Once, help="gap per side in X and Y")
    parser.add_argument("--envelope-mm", type=float, nargs=3, metavar=("X", "Y", "Z"), action=_Once, help="maximum loaded outer size")
    parser.add_argument("--wall-mm", type=float, action=_Once, help="outer walls, dividers and floor (default 2)")
    parser.add_argument("--push-mm", type=float, action=_Once, help="clear diameter of each push opening below (default 14)")
    parser.add_argument("--printer", choices=sorted(PRINTER_PROFILES), action=_Once, help="geometry profile for PLA (default p1s)")
    parser.add_argument("-o", "--output", type=Path, required=True, action=_Once, help="new revision directory")
    options = vars(parser.parse_args(argv))
    output = options.pop("output")
    source = options.pop("source", None)
    try:
        if source is not None:
            design = replace(load_design(source), **options)
        else:
            required = ("item_mm", "quantity", "clearance_mm", "envelope_mm")
            missing = ["--" + name.replace("_", "-") for name in required if name not in options]
            if missing:
                parser.error(f"Provide {', '.join(missing)} or start from --from DESIGN.JSON.")
            design = Organizer(**options)
        print(solve(design).describe(design))
        report = generate(design, output)
    except (OSError, ValueError) as error:
        parser.error(str(error))
    print(f"Measured every well and push opening in {output.resolve() / 'tray.stl'}. See check.json and preview.png.")
    if not report.passed_strict:
        print("Strict geometry checks failed. Review check.json before proceeding.")
        for finding in report.findings:
            if not finding.ok:
                print(f"  {finding.rule}: {finding.message}")
        return 1
    print("Strict geometry checks passed. Not sliced, printed or physically tested.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
