"""Standalone entry point for local design projects."""

from __future__ import annotations

import argparse
from dataclasses import replace
from pathlib import Path

from ..profiles import PRINTER_PROFILES
from . import generate, load_design, parse_request
from .box import EXAMPLE


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m printlint.design",
        description="Design a two-piece box with an outside slip-on lid. Geometry only; no slicing or printing.",
        epilog=f'Example: %(prog)s "{EXAMPLE}" --printer mk4 -o first',
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("request", nargs="?", help="box with lid, inside length x width x height mm")
    source.add_argument("--from", dest="design", type=Path, metavar="DESIGN.JSON", help="regenerate from edited parameters")
    parser.add_argument("--printer", choices=sorted(PRINTER_PROFILES), help="geometry profile (default: p1s or saved printer)")
    parser.add_argument("--wall", type=float, help="wall, floor and roof thickness in mm (default: 2)")
    parser.add_argument("--clearance", type=float, help="lateral gap per side in mm (default: 0.3)")
    parser.add_argument("--engagement", type=float, help="lid skirt depth in mm (default: 8)")
    parser.add_argument("-o", "--output", type=Path, required=True, help="new project directory; never overwrites")
    args = parser.parse_args(argv)
    options = {"printer": args.printer, "wall_mm": args.wall, "clearance_mm": args.clearance, "engagement_mm": args.engagement}
    overrides = {key: value for key, value in options.items() if value is not None}
    try:
        box = replace(load_design(args.design), **overrides) if args.design else parse_request(args.request, **overrides)
        print(box.describe())
        report = generate(box, args.output)
    except (ValueError, OSError) as error:
        parser.error(str(error))

    print(f"Generated {args.output}: see preview.png, assembly.md and check.json. Not sliced or printed.")
    print(f"Measured lateral gap: {report.metrics['lateral_gap_mm']:.9g} mm. Roof-to-rim contact is intentional.")
    if not report.passed_strict:
        print("Strict checks FAILED. Review check.json before proceeding:")
        for finding in report.findings:
            if not finding.ok:
                print(f"  {finding.rule}: {finding.message}")
                if finding.rule == "sweep_clearance":
                    print("  The probe rounds its display. Compare the measured gap with the requested minimum; STL precision can matter.")
                elif finding.rule == "cavity":
                    print("  The cavity probe samples depth. Verify the exported interior against design.json.")
                elif finding.fix:
                    print(f"  {finding.fix}")
        return 1
    print("Strict geometry checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
