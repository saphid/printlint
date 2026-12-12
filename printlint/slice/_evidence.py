"""Check vendor evidence independently of the general-purpose G-code linter."""

import hashlib
import math
import re
from pathlib import Path
from typing import Any

import numpy as np
import trimesh
from shapely.geometry import MultiPoint

from ..gcode import MAX_GCODE_LINES, MAX_GCODE_TOTAL_BYTES, GcodeAnalysis
from ._prusa import IDENTITY, VERSION, SliceError, require, verify_identity
from ._targets import ModelTargets
from ._walls import WallCoverage

CONFIG_SHA256 = "3a02cd8e1ac03b53f5f16f334dc538018d6840de04550279a1b9304262f49c26"
_BEGIN = "; prusaslicer_config = begin"
_END = "; prusaslicer_config = end"
_CLAIMS = {*IDENTITY, "printer_model_id", "printer_notes", "printer_settings_id", "filament_settings_id", "print_settings_id"}
_SETTING = re.compile(r";\s*(\w+)\s*[:=]\s*(.*)")
_LINE_CAP = 64 * 1024


def verify_targets(analysis: GcodeAnalysis, settings: dict[str, str]) -> dict[str, float | None]:
    first = analysis.first_deposition
    if first is None or not first.in_model_block or first.feature != "model":
        raise SliceError("Unknown first model deposition: missing Prusa extrusion evidence")
    require("first model nozzle target", analysis.nozzle_temp_c, float(settings["first_layer_temperature"]))
    require("first model bed target", analysis.bed_temp_c, float(settings["first_layer_bed_temperature"]))
    return {"nozzle_c": analysis.nozzle_temp_c, "bed_c": analysis.bed_temp_c}


def _footprint_angle(mesh: trimesh.Trimesh) -> float:
    rectangle = MultiPoint(np.asarray(mesh.vertices[:, :2])).minimum_rotated_rectangle
    start, end = list(rectangle.exterior.coords)[:2]
    return math.remainder(math.atan2(end[1] - start[1], end[0] - start[0]), math.pi / 2)


def verify_model(analysis: GcodeAnalysis, mesh: trimesh.Trimesh) -> dict[str, Any]:
    """Compare centerlines in both bed axes and the STL's minimum-area footprint frame."""
    vertices = np.asarray(mesh.vertices[:, :2])
    angle = _footprint_angle(mesh)
    cosine, sine = math.cos(angle), math.sin(angle)
    footprint = np.ptp(vertices @ [[cosine, -sine], [sine, cosine]], axis=0).tolist()
    xmin = ymin = umin = vmin = float("inf")
    xmax = ymax = umax = vmax = top = float("-inf")
    for segment in analysis.segments:
        if not segment.in_model_block or segment.feature != "model":
            continue
        for xpos, ypos in ((segment.x0, segment.y0), (segment.x1, segment.y1)):
            along = xpos * cosine + ypos * sine
            across = ypos * cosine - xpos * sine
            xmin, xmax = min(xmin, xpos), max(xmax, xpos)
            ymin, ymax = min(ymin, ypos), max(ymax, ypos)
            umin, umax = min(umin, along), max(umax, along)
            vmin, vmax = min(vmin, across), max(vmax, across)
        top = max(top, segment.z)
    if top <= 0:
        raise SliceError("Unknown model geometry: no model deposition")
    extents = mesh.extents.tolist()
    observed = [xmax - xmin, ymax - ymin, top]
    projected = [umax - umin, vmax - vmin]
    width = max(float(IDENTITY[key]) for key in ("first_layer_extrusion_width", "external_perimeter_extrusion_width"))
    bed_allowance = 2 * width * (abs(cosine) + abs(sine))
    tolerances = (bed_allowance, bed_allowance, float(IDENTITY["layer_height"]), 2 * width, 2 * width)
    for axis, actual, expected, tolerance in zip("XYZUV", observed + projected, extents + footprint, tolerances, strict=True):
        if abs(actual - expected) > tolerance + 1e-5:
            raise SliceError(f"Model {axis} mismatch: STL {expected:g} mm, deposition {actual:g} mm (tolerance {tolerance:g} mm)")
    return {
        "input_extents_mm": extents, "model_span_and_top_mm": observed,
        "footprint_angle_deg": math.degrees(angle), "input_uv_mm": footprint, "model_uv_mm": projected,
    }


def verify_output(path: Path, model: Path, *, tray: trimesh.Trimesh | None = None) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file() or not path.stat().st_size:
        raise SliceError("Missing or empty G-code output")
    if path.stat().st_size > MAX_GCODE_TOTAL_BYTES:
        raise SliceError("G-code exceeds byte cap")
    config = hashlib.sha256()
    commands = hashlib.sha256()
    settings: dict[str, str] = {}
    expected = {"M486 A": f"M486 A{model.name}", "M862.3": 'M862.3 P "MK4"', "M862.1": "M862.1 P0.4"}
    seen: set[str] = set()
    in_config = complete = False
    walls = WallCoverage(tray, _footprint_angle(tray)) if tray is not None else None
    targets = ModelTargets(walls=walls)
    with path.open("rb") as source:
        for number, raw in enumerate(iter(lambda: source.readline(_LINE_CAP + 1), b""), 1):
            if number > MAX_GCODE_LINES or len(raw) > _LINE_CAP:
                raise SliceError("G-code exceeds line cap")
            if not raw.isascii() or re.search(rb"[^\t\r\n -~]|\r(?!\n)", raw) or raw.startswith(b"GCDE"):
                raise SliceError("Expected ASCII text G-code, not binary data")
            line = raw.decode("ascii").strip()
            if number == 1 and not line.startswith(f"; generated by PrusaSlicer {VERSION} on "):
                raise SliceError("Missing or mismatched PrusaSlicer G-code header")
            if complete or (in_config and line == _BEGIN):
                raise SliceError("Conflicting or trailing G-code after configuration")
            if line == _BEGIN:
                in_config = True
            if in_config:
                config.update(raw)
                if line == _END:
                    complete = True
                elif line != _BEGIN:
                    match = _SETTING.fullmatch(line)
                    if not match or len(settings) >= 512 or match[1] in settings:
                        raise SliceError("Invalid or duplicate G-code configuration entry")
                    settings[match[1]] = match[2]
                continue
            claim = _SETTING.fullmatch(line)
            if claim and claim[1].lower() in _CLAIMS:
                raise SliceError(f"Conflicting {claim[1]} outside vendor configuration")
            command = line.partition(";")[0].strip()
            if not command:
                targets.marker(line)
                continue
            commands.update(command.encode("ascii") + b"\n")
            opcode = command.split(maxsplit=1)[0].upper()
            targets.command(opcode, command.upper(), number)
            if opcode.startswith(("M486", "M862")) and command not in ("M486 S0", "M486 S-1"):
                prefix = next((key for key in expected if command.startswith(key)), None)
                if not prefix or prefix in seen:
                    raise SliceError("Conflicting or duplicate machine or object check")
                require(prefix, command, expected[prefix])
                seen.add(prefix)
    if not complete:
        raise SliceError("Unknown configuration: missing or incomplete PrusaSlicer metadata")
    verify_identity(settings)
    for prefix in expected:
        if prefix not in seen:
            raise SliceError(f"Unknown job identity: missing {prefix}")
    require("effective PrusaSlicer configuration SHA-256", config.hexdigest(), CONFIG_SHA256)
    if not targets.deposited:
        raise SliceError("Unknown model heater targets: missing model deposition")
    if walls is not None:
        walls.finish()
    return {
        "configuration_sha256": config.hexdigest(),
        "toolpath_sha256": commands.hexdigest(),
        "settings": {key: settings[key] for key in sorted(_CLAIMS) if key in settings},
    }
