"""Check vendor evidence independently of the general-purpose G-code linter."""

import hashlib
import re
from pathlib import Path
from typing import Any

from ..gcode import _NUM_RE, MAX_GCODE_LINES, MAX_GCODE_TOTAL_BYTES, GcodeAnalysis, _classify_feature
from ._prusa import IDENTITY, VERSION, SliceError, require, verify_identity

CONFIG_SHA256 = "3a02cd8e1ac03b53f5f16f334dc538018d6840de04550279a1b9304262f49c26"
_BEGIN = "; prusaslicer_config = begin"
_END = "; prusaslicer_config = end"
_CLAIMS = {*IDENTITY, "printer_model_id", "printer_notes", "printer_settings_id", "filament_settings_id", "print_settings_id"}
_SETTING = re.compile(r";\s*(\w+)\s*[:=]\s*(.*)")
_LINE_CAP = 64 * 1024
_HEATER = re.compile(r"(M104|M109|M140|M190)\s+(?:T0\s+)?([SR])([+-]?(?:\d+(?:\.\d*)?|\.\d+))(?:\s+T0)?")


def _first_model_targets(path: Path, settings: dict[str, str]) -> dict[str, float]:
    """Only the qualified single-tool, relative-E Prusa dialect, not generic G-code."""
    targets: dict[str, float] = {}
    model = relative_e = False
    position = (0.0, 0.0)
    with path.open(encoding="ascii") as source:
        for raw in source:
            line = raw.strip().upper()
            if line.startswith(";TYPE:"):
                model = _classify_feature(line[6:]) == "model"
            command = line.partition(";")[0].strip()
            if not command:
                continue
            opcode = command.split()[0]
            if opcode == "M83":
                relative_e = True
            elif opcode in ("M82", "G91") or (opcode.startswith("T") and opcode != "T0"):
                raise SliceError("Unsupported tool or motion mode before model deposition")
            elif opcode.startswith(("M104", "M109", "M140", "M190")):
                match = _HEATER.fullmatch(command)
                if not match or (match[2] == "R" and opcode not in ("M109", "M190")):
                    raise SliceError(f"Unknown heater target: {command}")
                key = "nozzle_c" if opcode in ("M104", "M109") else "bed_c"
                targets[key] = float(match[3])
            elif opcode in ("G0", "G1", "G2", "G3"):
                params = {key: float(value) for key, value in _NUM_RE.findall(command)}
                previous = position
                position = (params.get("X", previous[0]), params.get("Y", previous[1]))
                if not model or params.get("E", 0) <= 0 or (position == previous and opcode in ("G0", "G1")):
                    continue
                if not relative_e:
                    raise SliceError("Unknown extrusion mode at first model deposition")
                require("first model nozzle target", targets.get("nozzle_c"), float(settings["first_layer_temperature"]))
                require("first model bed target", targets.get("bed_c"), float(settings["first_layer_bed_temperature"]))
                return targets
    raise SliceError("Unknown first model deposition: missing Prusa extrusion evidence")


def verify_model(analysis: GcodeAnalysis, extents: tuple[float, float, float]) -> dict[str, list[float]]:
    """Compare translated model centerlines, excluding purge, brim, support and travel."""
    xmin = ymin = float("inf")
    xmax = ymax = top = float("-inf")
    for segment in analysis.segments:
        if not segment.in_model_block or segment.feature != "model":
            continue
        xmin = min(xmin, segment.x0, segment.x1)
        xmax = max(xmax, segment.x0, segment.x1)
        ymin = min(ymin, segment.y0, segment.y1)
        ymax = max(ymax, segment.y0, segment.y1)
        top = max(top, segment.z)
    if top <= 0:
        raise SliceError("Unknown model geometry: no model deposition")
    observed = [xmax - xmin, ymax - ymin, top]
    width = max(float(IDENTITY[key]) for key in ("first_layer_extrusion_width", "external_perimeter_extrusion_width"))
    tolerances = (2 * width, 2 * width, float(IDENTITY["layer_height"]))
    for axis, actual, expected, tolerance in zip("XYZ", observed, extents, tolerances, strict=True):
        if abs(actual - expected) > tolerance + 1e-5:
            raise SliceError(f"Model {axis} mismatch: STL {expected:g} mm, deposition {actual:g} mm (tolerance {tolerance:g} mm)")
    return {"input_extents_mm": list(extents), "model_span_and_top_mm": observed}


def verify_output(path: Path, model: Path) -> dict[str, Any]:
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
    with path.open("rb") as source:
        for number, raw in enumerate(iter(lambda: source.readline(_LINE_CAP + 1), b""), 1):
            if number > MAX_GCODE_LINES or len(raw) > _LINE_CAP:
                raise SliceError("G-code exceeds line cap")
            if not raw.isascii() or re.search(rb"[^\t\r\n -~]", raw) or raw.startswith(b"GCDE"):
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
                continue
            commands.update(command.encode("ascii") + b"\n")
            if command.upper().startswith(("M486", "M862")) and command not in ("M486 S0", "M486 S-1"):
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
    return {
        "configuration_sha256": config.hexdigest(),
        "toolpath_sha256": commands.hexdigest(),
        "first_model_targets": _first_model_targets(path, settings),
        "settings": {key: settings[key] for key in sorted(_CLAIMS) if key in settings},
    }
