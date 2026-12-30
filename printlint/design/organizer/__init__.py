"""Offline organizer design, export and verification for identical rectangular items."""

from __future__ import annotations

import math
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

import manifold3d as md

from ...check import Report, check
from ...geometry import manifold_to_trimesh
from ...render import render
from ..project import _write_json
from .fit import measure
from .model import Layout, Organizer, load_design, solve

__all__ = ["Layout", "Organizer", "generate", "load_design", "measure", "solve"]


def _tray(design: Organizer, plan: Layout) -> md.Manifold:
    wall = design.wall_mm
    width, depth, height = plan.outer_mm
    px, py, _ = plan.pocket_mm
    block = md.Manifold.cube(plan.outer_mm)
    # Trim the unused end of a partial row, retaining the last occupied well's outer wall.
    last = design.quantity % plan.columns
    if last:
        x = last * plan.pitch_mm[0] + wall
        y = (plan.rows - 1) * plan.pitch_mm[1] + wall
        block -= md.Manifold.cube((width - x + 1, depth - y + 1, height + 2)).translate((x, y, -1))

    pocket = md.Manifold.cube((px, py, height)).translate((-px / 2, -py / 2, wall))
    # Circumscribe a round gauge. Flats on X and Y keep the bearing width exact.
    sides = 24
    radius = design.push_mm / (2 * math.cos(math.pi / sides))
    port = md.Manifold.cylinder(wall + 2, radius, -1, sides).rotate((0, 0, 180 / sides)).translate((0, 0, -1))
    cutter = pocket + port
    cuts = [cutter.translate((x, y, 0)) for x, y in plan.centers_mm]
    return block - md.Manifold.batch_boolean(cuts, md.OpType.Add)


def _brief(design: Organizer, plan: Layout) -> str:
    ex, ey, ez = design.envelope_mm
    return f'''title = "Open organizer with push access"
archetype = "structural"
request = "{plan.describe(design)}"
printer = "{design.printer}"
material = "pla"

[budget]
max_pieces = 1
max_fasteners = 0

[[probes]]
type = "dims"
role = "tray"
max_x_mm = {ex}
max_y_mm = {ey}
max_z_mm = {ez}

[[probes]]
type = "cavity"
role = "tray"
min_size_mm = {list(plan.pocket_mm)}
tol_mm = 0.0001
'''


def generate(design: Organizer, output: str | Path) -> Report:
    """Publish a new revision after measuring the STL. Keep any strict lint failures for review."""
    # Use the editor's headless, no-replace move without coupling model imports in both directions.
    from ...editor.model import _rename_exclusive

    requested = Path(output)
    collision = f"{requested} already exists. Choose a new output directory."
    if requested.is_symlink() or requested.exists():
        raise FileExistsError(collision)
    # Resolve ".." before mkdir can create intermediate directories in an old revision.
    destination = requested.resolve()
    if any((parent / "design.json").is_file() and (parent / "submission.json").is_file() for parent in destination.parents):
        raise ValueError("Choose a new directory outside the existing design.")
    plan = solve(design)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as tmp:
        root = Path(tmp) / "revision"
        root.mkdir()
        _write_json(root / "design.json", design.to_dict())
        _write_json(root / "submission.json", {"parts": [{"file": "tray.stl", "role": "tray", "quantity": 1, "bodies": 1}]})
        brief = root / "brief.toml"
        brief.write_text(_brief(design, plan), encoding="utf-8")
        tray = root / "tray.stl"
        manifold_to_trimesh(_tray(design, plan)).export(tray)
        measured = measure(design, tray)
        report = check(root, brief)
        report.metrics["organizer"] = {"layout": asdict(plan), "measured": measured}
        _write_json(root / "check.json", report.to_dict(strict=True))
        render(root, root / "preview.png")
        try:
            _rename_exclusive(root, destination)
        except FileExistsError as error:
            raise FileExistsError(collision) from error
    return report
