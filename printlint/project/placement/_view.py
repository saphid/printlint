"""Plain text shared by the placement CLI and its portable snapshot."""

import json
from typing import Any


def next_step(status: str, mode: str, failed: bool) -> str:
    if failed:
        return "Resolve the original project's failed checks first. Check the revised parts before vendor handoff."
    if status == "fits":
        return ("Check the actual machine, keep-outs and process in your vendor slicer. "
                "Import the STLs separately at 100%, reproduce each pose and inspect the toolpaths.")
    if status == "inconclusive":
        return "A placement remains uncertain. Check a specific pose before vendor handoff."
    if mode != "yaw":
        return "Try yaw mode for XY placement or revise the design. Check the new combination in a separate folder."
    return "Revise the design or choose a larger usable volume. Check the new combination separately."


def _footprint(bed: dict[str, Any]) -> str:
    if "disk" in bed:
        disk = bed["disk"]
        return f"disk centered at {disk['center_mm']} mm, radius {disk['radius_mm']} mm"
    corners = bed["polygon_mm"]
    x, y = zip(*corners, strict=True)
    return f"{len(corners)}-corner polygon, X [{min(x)}, {max(x)}], Y [{min(y)}, {max(y)}] mm"


def describe(report: dict[str, Any]) -> str:
    """Render a fresh or successfully verified placement report."""
    volume = report["volume"]
    bed = json.loads(volume["resolved_json"])
    parts = report["parts"]
    fits = sum(part["status"] == "fits" for part in parts.values())
    rows = [
        f"Geometry only · {fits} of {len(parts)} individual placements verified · {report['mode']} mode",
        f"{volume['name'] or 'Custom'} · {_footprint(bed)} · XY inset {bed['xy_inset_mm']} mm · Z [0, {bed['height_mm']}] mm",
        "Original STL orientation, Z unchanged. Display sizes are rounded.", "",
    ]
    for role in sorted(parts, key=lambda key: key == "lid"):
        part = parts[role]
        size = " × ".join(f"{v:.6g}" for v in part["extents_mm"])
        rows.append(f"{part['file']} · {size} mm · {part['status']}")
        pose = part["transform"]
        if part["as_supplied"] != part["status"]:
            rows.append(f"  As supplied · {part['as_supplied']}. {part['as_supplied_reason']}")
        if pose and part["as_supplied"] != "fits":
            rows.append(f"  Possible pose only · rotate {pose['yaw_deg']}° counterclockwise about machine zero, "
                        f"then shift XY by {pose['translation_mm']} mm.")
        else:
            rows.append(f"  {part['reason']}")
    rows.extend([
        "", report["next"],
        "No packing or toolpath clearance check. Verify compatibility and machine qualification separately.",
        "This snapshot confirms no jobs, prints or physical fit. Recheck it before use.",
        "python -m printlint.project.placement verify .",
    ])
    return "\n".join(rows) + "\n"
