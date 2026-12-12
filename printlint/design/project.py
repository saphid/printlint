"""Build both open-side-up solids, then check the exported assembly."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import manifold3d as m3d
import trimesh

from ..check import Report, check, inspect_target
from ..geometry import fits_rect_any_yaw, load_mesh_strict, manifold_to_trimesh, slice_xy_polygon
from ..profiles import resolve_profile
from ..render import render
from . import folio
from .box import Box
from .folio_fit import measure
from .folio_map import loading_map


def _tray(length: float, width: float, depth: float, wall: float) -> trimesh.Trimesh:
    outer = m3d.Manifold.cube((length + 2 * wall, width + 2 * wall, depth + wall))
    pocket = m3d.Manifold.cube((length, width, depth + wall)).translate((wall, wall, wall))
    return manifold_to_trimesh((outer - pocket).translate((-length / 2 - wall, -width / 2 - wall, 0)))


def _write_json(path: Path, data: object) -> None:
    path.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def _write_parts(box: Box, root: Path) -> None:
    length, width, height = box.inside_mm
    wall = box.wall_mm
    extra = 2 * (wall + box.clearance_mm)
    parts = {
        "body.stl": _tray(length, width, height, wall),
        "lid.stl": _tray(length + extra, width + extra, box.engagement_mm, wall),
    }
    bed = resolve_profile(printer=box.printer, material="pla").usable_bed_mm
    for name, mesh in parts.items():
        if mesh.extents[2] > bed[2] or not fits_rect_any_yaw(mesh, bed[0], bed[1])[0]:
            raise ValueError(
                f"{name} ({mesh.extents.round(3).tolist()} mm) does not fit {box.printer} ({list(bed)} mm). "
                "Reduce inside dimensions or choose a larger --printer."
            )
        mesh.export(root / name)
    _write_json(root / "submission.json", {
        "parts": [
            {"file": "body.stl", "role": "base", "quantity": 1, "bodies": 1},
            {"file": "lid.stl", "role": "lid", "quantity": 1, "bodies": 1},
        ],
        "assembly_instances": [
            {"file": "body.stl", "rotate_deg": [0, 0, 0], "translate_mm": [0, 0, 0]},
            {"file": "lid.stl", "rotate_deg": [180, 0, 0], "translate_mm": [0, 0, height + 2 * wall]},
        ],
    })


def _brief(box: Box) -> str:
    lift = max(1.25 * box.engagement_mm, 20 * box.clearance_mm)
    return f'''title = "Box with an outside slip-on lid"
archetype = "hybrid"
request = "{box.describe()}"
printer = "{box.printer}"
material = "pla"

[budget]
max_pieces = 2
max_fasteners = 0

[[probes]]
type = "cavity"
role = "base"
min_size_mm = {list(box.inside_mm)}

[[probes]]
type = "clearance"
role = "lid"
other_role = "base"
min_mm = 0
max_mm = 0

[[probes]]
type = "sweep_clearance"
role = "lid"
against_roles = ["base"]
translate_mm = [0, 0, {lift}]
steps = 20
max_overlap_mm3 = 0
min_clearance_mm = {box.clearance_mm}
'''


def _lateral_gap(box: Box, root: Path) -> float:
    """Measure the two concentric wall sections, excluding the seated roof."""
    base = load_mesh_strict(root / "body.stl")
    lid = load_mesh_strict(root / "lid.stl")
    section_z = box.wall_mm + box.engagement_mm / 2
    skirt = slice_xy_polygon(lid, section_z)
    body = slice_xy_polygon(base, box.wall_mm + box.inside_mm[2] / 2)
    if skirt.is_empty or body.is_empty:
        raise ValueError("Could not measure the mating walls. Check wall and engagement dimensions.")
    return float(skirt.distance(body.convex_hull))


def _guide(box: Box, report: Report) -> str:
    status = "Passed" if report.passed_strict else "FAILED — review check.json before proceeding"
    return f"""# Assemble the box

{box.describe()}

Strict geometry checks: **{status}**. Generated only; not sliced, printed or physically tested.

1. Review preview.png and check.json. Resolve any failed checks first.
2. In your slicer, verify machine and material settings. Prepare one body.stl and one lid.stl separately, both open side up.
3. After printing and cooling, remove debris and check that the rim and lid opening are clean.
4. Leave the body upright. Turn the lid over 180 degrees about X, center it and align the long sides.
5. Lower it straight down by {box.engagement_mm:g} mm until the roof rests on the rim. Do not force it.
6. Check that it lifts off freely. If tight, check calibration and increase clearance_mm in a copy of design.json, then regenerate.
"""


def generate(box: Box | folio.Folio, output: str | Path) -> Report:
    """Create a new project even if strict checks fail. Never replace an existing project."""
    design = box
    destination = Path(output)
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"{destination} already exists. Choose a new output directory.")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as temporary:
        root = Path(temporary) / "project"
        root.mkdir()
        _write_json(root / "design.json", design.to_dict())
        brief = root / "brief.toml"
        if isinstance(design, folio.Folio):
            _write_json(root / "submission.json", folio.write_parts(design, root))
            brief.write_text(folio.BRIEF, encoding="utf-8")
        else:
            _write_parts(design, root)
            brief.write_text(_brief(design), encoding="utf-8")
        report = check(root, brief)
        if isinstance(design, folio.Folio):
            checks = {name: check(root / f"{name}.stl", brief).to_dict(strict=True) for name in ("tray", "lid")}
            _write_json(root / "parts.json", checks)
            fit = measure(root)
            _write_json(root / "fit.json", fit)
            loading_map(root, fit)
            guide = folio.guide(report.passed_strict and all(part["passed"] for part in checks.values()))
            material = "petg"
        else:
            report.metrics["lateral_gap_mm"] = _lateral_gap(design, root)
            guide = _guide(design, report)
            material = "pla"
        _write_json(root / "check.json", report.to_dict(strict=True))
        _write_json(root / "inspect.json", inspect_target(root, printer=design.printer, material=material))
        render(root, root / "preview.png")
        (root / "assembly.md").write_text(guide, encoding="utf-8")
        root.rename(destination)
    return report
