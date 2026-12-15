"""Read-only comparison of a saved fitted box with a fresh, strict evaluation."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .inspection import _compare_design

# Only derived outputs may drift. In particular both meshes, the assembly
# placement, the brief and the parameter file must all reproduce.
_OUTPUTS = {"check.json", "inspect.json", "preview.png", "assembly.md"}
_SIBLING = "From inside the original, run `printlint project ../Rechecked --from .` with an unused sibling name."


def _details(report: dict[str, Any], rules: set[str]) -> dict[str, Any]:
    """Read only bounded measurements and known rule names from historical findings."""
    findings = report.get("findings")
    if not isinstance(findings, list) or not findings:
        raise ValueError("Missing findings in check.json.")
    failed = set()
    depths = []
    for item in findings:
        if not isinstance(item, dict) or not isinstance(item.get("rule"), str) or type(item.get("ok")) is not bool:
            raise ValueError("Invalid finding in check.json.")
        rule = item["rule"]
        if not item["ok"]:
            failed.add(rule if rule in rules else "unknown")
        if rule == "cavity":
            value = item.get("value")
            if value is not None and (type(value) not in (int, float) or not 0 <= value <= 1000):
                raise ValueError("Invalid cavity measurement in check.json.")
            depths.append(value)
    if len(depths) != 1 or report["passed"] != (not failed):
        raise ValueError("Inconsistent strict findings in check.json.")
    return {"failed_rules": sorted(failed), "cavity_mm": depths[0]}


def inspect_history(target: str | Path) -> dict[str, Any]:
    """Compare a job-free box in place. Never make it an editable source or resume it."""
    with _compare_design(target) as comparison:
        for name in comparison.different_files:
            if name not in _OUTPUTS:
                raise ValueError(f"{name} does not match the regenerated design. Do not use the saved geometry. "
                                 f"Only recover parameters if you trust design.json. {_SIBLING}")

        current = comparison.current.to_dict(strict=True)
        rules = {finding.rule for finding in comparison.current.findings}
        return {
            "original": {
                "design": comparison.box.to_dict(),
                "project_sha256": comparison.record["project.json"],
                "design_sha256": comparison.state["design"],
                "different_files": list(comparison.different_files),
            },
            "historical": {
                "reproduced": not comparison.different_files,
                "reported_passed": comparison.historical["passed"],
                **_details(comparison.historical, rules),
            },
            "current": {**current, **_details(current, rules)},
        }


def _outcome(passed: bool, details: dict[str, Any]) -> str:
    verdict = "PASS" if passed else f"FAIL ({', '.join(details['failed_rules'])})"
    depth = details["cavity_mm"]
    if depth is None:
        return verdict
    millimetres = f"{depth:.6f}".rstrip("0").rstrip(".")
    return f"{verdict}, cavity {millimetres} mm"


def _display(history: dict[str, Any]) -> None:
    original, saved, current = history["original"], history["historical"], history["current"]
    box = original["design"]
    size = " x ".join(f"{value:g}" for value in box["inside_mm"])
    print(f"Fitted box ({box['printer']})   {size} mm inside")
    print(f"Wall {box['wall_mm']:g} mm, side gap {box['clearance_mm']:g} mm, lid overlap {box['engagement_mm']:g} mm")
    print("The saved parameters, brief, assembly placement and both STLs match the regenerated design.")
    label = "reproduced" if saved["reproduced"] else "unverified"
    print(f"Saved strict result ({label})   {_outcome(saved['reported_passed'], saved)}")
    print(f"Current strict result   {_outcome(current['passed'], current)}")
    if original["different_files"]:
        print("Could not reproduce " + ", ".join(original["different_files"]) + ". Treat the old result as a historical claim only.")
    for finding in current["findings"]:
        if not finding["ok"]:
            print(f"  {finding['rule']}  {finding['message']}")
    if not current["passed"]:
        print("Resolve the current failures before using this design.")
    print("Keep the original intact. " + _SIBLING)


def main(argv: list[str] | None = None) -> int:
    from ..cli import _tolerate_narrow_console

    _tolerate_narrow_console()
    parser = argparse.ArgumentParser(
        prog="python -m printlint.project.history",
        description=__doc__,
        epilog="Exit 0 for a fresh strict pass, 1 for a fresh failure, 2 if the project cannot be compared.",
    )
    parser.add_argument("project", help="saved design-only fitted-box directory")
    parser.add_argument("--json", action="store_true", help="include original SHA-256 hashes and the fresh strict report")
    args = parser.parse_args(argv)
    try:
        history = inspect_history(args.project)
    except ValueError as error:
        print(f"Cannot compare this project. {error}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(history, indent=2, allow_nan=False))
    else:
        _display(history)
    return 0 if history["current"]["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
