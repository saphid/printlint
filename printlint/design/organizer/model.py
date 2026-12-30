"""Measured rectangular items in a bounded, open-top tray. All lengths are mm."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

import trimesh

from ...geometry import fits_rect_any_yaw
from ...profiles import PRINTER_PROFILES, resolve_profile
from ..box import _unique_fields

_HEADER = {"schema": "printlint.organizer", "version": 1, "units": "mm", "material": "pla"}
_MAX_ITEMS = 32
Size = tuple[float, float, float]


def _length(name: str, value: object, minimum: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not minimum <= value <= 1000 or round(value, 3) != value:
        raise ValueError(f"Set {name} between {minimum:g} and 1000 mm with at most three decimal places.")


@dataclass(frozen=True)
class Organizer:
    """The complete editable inputs. Clearance is lateral, per side. Items sit flush with the rim."""

    item_mm: Size
    quantity: int
    clearance_mm: float
    envelope_mm: Size
    wall_mm: float = 2.0
    push_mm: float = 14.0
    printer: str = "p1s"

    def __post_init__(self) -> None:
        if not isinstance(self.printer, str) or self.printer not in PRINTER_PROFILES:
            raise ValueError(f"Choose a printer from {', '.join(PRINTER_PROFILES)}.")
        if type(self.quantity) is not int or not 1 <= self.quantity <= _MAX_ITEMS:
            raise ValueError(f"Set quantity to a whole number from 1 to {_MAX_ITEMS}.")
        profile = resolve_profile(printer=self.printer, material="pla")
        for name, size in (("item_mm", self.item_mm), ("envelope_mm", self.envelope_mm)):
            if not isinstance(size, tuple) or len(size) != 3:
                raise ValueError(f"Provide {name} as three dimensions in mm (X, Y, Z).")
            for axis, value in zip("XYZ", size, strict=True):
                _length(f"{name} {axis}", value, profile.nozzle_mm)
        _length("wall_mm", self.wall_mm, profile.min_wall_mm)
        _length("clearance_mm per side", self.clearance_mm, profile.min_clearance_mm)
        _length("push_mm diameter", self.push_mm, profile.nozzle_mm)

    def to_dict(self) -> dict[str, Any]:
        return {**_HEADER, **asdict(self), "item_mm": list(self.item_mm), "envelope_mm": list(self.envelope_mm)}

    @classmethod
    def from_dict(cls, data: object) -> Organizer:
        if not isinstance(data, dict) or type(data.get("version")) is not int or not _HEADER.items() <= data.items():
            raise ValueError("Expected printlint.organizer version 1, units mm, material pla.")
        expected = _HEADER.keys() | {field.name for field in fields(cls)}
        if expected != data.keys():
            raise ValueError(f"Missing or unexpected design fields: {', '.join(sorted(map(str, expected ^ data.keys())))}.")
        values = {field.name: data[field.name] for field in fields(cls)}
        for key in ("item_mm", "envelope_mm"):
            if not isinstance(values[key], list) or len(values[key]) != 3:
                raise ValueError(f"Provide {key} as an array [X, Y, Z] in mm.")
            values[key] = tuple(values[key])
        return cls(**values)


def load_design(path: str | Path) -> Organizer:
    """Load only the versioned intent. No generated coordinates, paths or instructions are accepted."""
    with Path(path).open("rb") as stream:
        data = stream.read(16385)
    if len(data) > 16384:
        raise ValueError("Keep design.json within 16 KiB.")
    try:
        return Organizer.from_dict(json.loads(data.decode("utf-8"), object_pairs_hook=_unique_fields))
    except RecursionError as error:
        raise ValueError("Use a flat design.json object.") from error


@dataclass(frozen=True)
class Layout:
    columns: int
    rows: int
    rotation_deg: int
    pocket_mm: Size
    pitch_mm: tuple[float, float]
    outer_mm: Size
    centers_mm: tuple[tuple[float, float], ...]

    def describe(self, design: Organizer) -> str:
        x, y, z = design.item_mm
        px, py, _ = self.pocket_mm
        width, depth, height = self.outer_mm
        max_x, max_y, max_z = design.envelope_mm
        return (
            f"Quantity {design.quantity}. Each item {x:g} x {y:g} x {z:g} mm (X, Y, Z), rotated {self.rotation_deg} degrees in XY. "
            f"Grid {self.columns} x {self.rows} (columns x rows). Wells {px:g} x {py:g} x {z:g} mm, "
            f"{design.clearance_mm:g} mm per side, flush tops. Walls and floor {design.wall_mm:g} mm. "
            f"Push up through {design.push_mm:g} mm openings from below. "
            f"Loaded size {width:g} x {depth:g} x {height:g} mm within {max_x:g} x {max_y:g} x {max_z:g} mm. {design.printer}, PLA."
        )


def solve(design: Organizer) -> Layout:
    """Minimize the longer XY dimension, then bounding area, then prefer unrotated items and more columns."""
    profile = resolve_profile(printer=design.printer, material="pla")
    wall, gap = design.wall_mm, design.clearance_mm
    x, y, z = design.item_mm
    max_x, max_y, max_z = design.envelope_mm
    height = round(wall + z, 3)
    if height > max_z:
        raise ValueError(f"Item plus floor needs {height:g} mm in Z. Increase envelope Z from {max_z:g} mm or reduce wall_mm.")
    # Even an item shifted all the way to a wall needs a bearing strip around the push opening.
    max_push = round(min(x, y) - 2 * (gap + profile.min_wall_mm), 3)
    if design.push_mm > max_push:
        raise ValueError(
            f"Push opening leaves too little support. The item needs at least "
            f"{design.push_mm + 2 * (gap + profile.min_wall_mm):g} mm on both axes. Reduce push_mm or clearance_mm."
        )

    candidates = []
    capacity = 0
    for angle, across, along in ((0, x, y), (90, y, x)):
        px, py = round(across + 2 * gap, 3), round(along + 2 * gap, 3)
        dx, dy = round(px + wall, 3), round(py + wall, 3)
        # Compare in whole micrometres so exact decimal boundaries remain feasible.
        nx = max(0, round((max_x - wall) * 1000) // round(dx * 1000))
        ny = max(0, round((max_y - wall) * 1000) // round(dy * 1000))
        capacity = max(capacity, nx * ny)
        for columns in range(1, min(design.quantity, nx) + 1):
            rows = (design.quantity + columns - 1) // columns
            if rows > ny:
                continue
            width, depth = round(columns * dx + wall, 3), round(rows * dy + wall, 3)
            score = (max(width, depth), round(width * depth, 6), angle, -columns)
            candidates.append((score, columns, rows, angle, (px, py, z), (dx, dy), (width, depth, height)))
    if not candidates:
        raise ValueError(
            f"Requested {design.quantity} items. The {max_x:g} x {max_y:g} mm envelope fits at most {capacity} "
            "in a uniform grid. Increase the envelope or reduce quantity."
        )
    bx, by, bz = profile.usable_bed_mm
    for _, columns, rows, angle, pocket, pitch, outer in sorted(candidates):
        if height > bz or not fits_rect_any_yaw(trimesh.creation.box(extents=outer), bx, by)[0]:
            continue
        centers = tuple(
            (
                round(wall + pocket[0] / 2 + i % columns * pitch[0], 4),
                round(wall + pocket[1] / 2 + i // columns * pitch[1], 4),
            )
            for i in range(design.quantity)
        )
        return Layout(columns, rows, angle, pocket, pitch, outer, centers)
    raise ValueError(
        f"No grid inside the envelope fits the {design.printer} bed ({bx:g} x {by:g} x {bz:g} mm). "
        "Reduce quantity or use a larger printer."
    )
