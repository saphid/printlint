"""The resolved inputs are the only source of geometry on regeneration."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

from ..profiles import PRINTER_PROFILES, resolve_profile

EXAMPLE = "a box with a lid, inside 80 x 50 x 25 mm"
_HEADER = {"schema": "printlint.box", "version": 1, "units": "mm"}
_NUMBER = r"(-?[0-9]+(?:\.[0-9]+)?)"
_REQUEST = re.compile(
    r"(?:(?:make|design) (?:me )?)?(?:a )?(?:rectangular )?box with (?:a )?(?:slip-on )?lid,? "
    r"(?:inside|internal|interior)(?: dimensions)?\s*:?\s*"
    rf"{_NUMBER}\s*[x×]\s*{_NUMBER}\s*[x×]\s*{_NUMBER}\s*mm\.?",
    re.IGNORECASE,
)


def _dimension(name: str, value: object, minimum: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not minimum <= value <= 1000:
        raise ValueError(f"Set {name} to a number between {minimum:g} and 1000 mm.")


@dataclass(frozen=True)
class Box:
    inside_mm: tuple[float, float, float]
    printer: str = "p1s"
    wall_mm: float = 2.0
    clearance_mm: float = 0.3
    engagement_mm: float = 8.0

    def __post_init__(self) -> None:
        if not isinstance(self.printer, str) or self.printer not in PRINTER_PROFILES:
            raise ValueError(f"Choose a printer from: {', '.join(PRINTER_PROFILES)}.")
        profile = resolve_profile(printer=self.printer, material="pla")
        if not isinstance(self.inside_mm, tuple) or len(self.inside_mm) != 3:
            raise ValueError("Provide inside_mm as [length, width, height] in mm.")
        for name, value in zip(("length", "width", "height"), self.inside_mm, strict=True):
            _dimension(f"inside {name}", value, profile.nozzle_mm)
        _dimension("wall_mm", self.wall_mm, profile.min_wall_mm)
        _dimension("clearance_mm per side", self.clearance_mm, profile.min_clearance_mm)
        _dimension("engagement_mm", self.engagement_mm, profile.nozzle_mm)
        if not self.clearance_mm < self.engagement_mm <= self.inside_mm[2] + self.wall_mm:
            raise ValueError(
                f"Set engagement_mm (--engagement) above the side gap ({self.clearance_mm:g} mm) "
                f"and at most the body height ({self.inside_mm[2] + self.wall_mm:g} mm)."
            )

    def to_dict(self) -> dict[str, Any]:
        return {**_HEADER, **asdict(self), "inside_mm": list(self.inside_mm)}

    def describe(self) -> str:
        size = " x ".join(f"{value:g}" for value in self.inside_mm)
        return (
            f"Closed inside: {size} mm (length x width x height). "
            f"Walls, floor and roof: {self.wall_mm:g} mm. Outside slip-on lid, no latch; "
            f"{self.clearance_mm:g} mm lateral clearance per side, {self.engagement_mm:g} mm engagement. "
            f"Geometry checks: {self.printer}, PLA, one part per plate."
        )


def parse_request(
    request: str, *, printer: str = "p1s", wall_mm: float = 2.0, clearance_mm: float = 0.3, engagement_mm: float = 8.0
) -> Box:
    """Accept only the complete, unambiguous inside-dimensions grammar."""
    match = _REQUEST.fullmatch(" ".join(request.split())) if len(request) <= 512 else None
    if not match:
        raise ValueError(
            "Only a rectangular box with a slip-on lid is supported. Specify one set of INSIDE "
            f"length x width x height in mm, e.g. '{EXAMPLE}'. Use --wall, --clearance or --engagement for adjustments."
        )
    length, width, height = map(float, match.groups())
    return Box((length, width, height), printer, wall_mm, clearance_mm, engagement_mm)


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Remove duplicate fields from design.json.")
    return result


def load_design(path: str | Path) -> Box:
    """Read a bounded, complete v1 design; never silently default a missing edit."""
    with Path(path).open("rb") as stream:
        data = stream.read(16385)
    if len(data) > 16384:
        raise ValueError("Keep design.json under 16 KiB.")
    try:
        values = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields)
    except RecursionError as error:
        raise ValueError("Use a flat design.json object.") from error
    if not isinstance(values, dict) or type(values.get("version")) is not int or not _HEADER.items() <= values.items():
        raise ValueError("Expected a printlint.box design.json, version 1, units mm.")
    expected = _HEADER.keys() | {field.name for field in fields(Box)}
    if values.keys() != expected:
        raise ValueError(f"Missing or unexpected design.json fields: {', '.join(sorted(values.keys() ^ expected))}.")
    if not isinstance(values["inside_mm"], list):
        raise ValueError("Use an inside_mm array: [length, width, height].")
    return Box(tuple(values["inside_mm"]), values["printer"], values["wall_mm"], values["clearance_mm"], values["engagement_mm"])
