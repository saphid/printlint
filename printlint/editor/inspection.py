"""Explain a selected box part from the strict report and the exported solids."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .model import Preview, gap_mm, number
from .preview import BODY, LID


@dataclass(frozen=True)
class Evidence:
    text: str
    field: str | None


def failed_part(result: Preview) -> str | None:
    for item in result.summary["checks"]:
        if not item["ok"] and item["part"] in ("body.stl", "lid.stl"):
            return BODY if item["part"] == "body.stl" else LID
    return None


def _warning(result: Preview, part: str) -> dict[str, Any] | None:
    for item in result.summary["checks"]:
        if item["part"] == part.lower() + ".stl" and item["rule"] == "P003" and not item["ok"] and item["severity"] == "warning":
            return item
    return None


def _ratio(result: Preview, part: str, limit: float) -> str:
    length, width, height = result.scene.sizes[part]
    ratio = height / min(length, width)
    # The report rounds to tenths. Don't present a failure as equal to its limit.
    for places in (1, 3, 6, 9):
        value = round(ratio, places)
        if value != limit:
            break
    return f"{number(value)}×"


def _gap(result: Preview) -> str:
    return gap_mm(round(result.summary["lateral_gap_mm"], 4))


def evidence(result: Preview, part: str, before: Preview | None = None) -> Evidence:
    """Don't treat P003 contact area, seated contact and lateral gap as interchangeable."""
    checks = [item for item in result.summary["checks"] if item["part"] == part.lower() + ".stl"]
    failure = next((item for item in checks if not item["ok"]), None)
    if not result.passed and not failure and not failed_part(result):
        return Evidence("Review the assembly findings before saving.", None)
    depth = "Height" if part == BODY else "Overlap"
    if failure:
        rule = failure["rule"]
        if rule == "P003" and failure["severity"] == "warning":
            length, width, height = result.scene.sizes[part]
            return Evidence(
                f"P003 · {height:.7g} mm tall on a {min(length, width):.7g} mm base "
                f"({_ratio(result, part, failure['limit'])}, limit {failure['limit']:g}×). Reduce {depth.lower()} or widen the base.", depth)
        field = {"P006": "Wall", "cavity": "Height", "sweep_clearance": "Side gap"}.get(rule)
        return Evidence(f"{rule} · {failure.get('plain') or failure['message']}", field)
    if before and (previous := _warning(before, part)):
        limit = previous["limit"]
        return Evidence(f"P003 · Height / short side changed from {_ratio(before, part, limit)} "
                        f"to {_ratio(result, part, limit)}. Stability warning cleared.", depth)
    if part == LID:
        measured = _gap(result)
        if before and _gap(before) != measured:
            return Evidence(f"Measured side gap · {_gap(before)} to {measured}. Physical fit untested.", "Side gap")
        return Evidence(f"Side gap · About {measured} measured, {gap_mm(result.box.clearance_mm)} requested. Physical fit untested.",
                        "Side gap")
    cavity = next((item for item in checks if item["rule"] == "cavity"), None)
    if cavity and cavity["value"] is not None:
        return Evidence(f"Clear depth · {round(cavity['value'], 4):g} mm measured, {number(cavity['limit'])} mm requested. Floor to rim.",
                        "Height")
    return Evidence("Review the measurements for this part.", None)
