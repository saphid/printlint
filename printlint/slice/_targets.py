"""Check the qualified MK4's heater commands in file order, before path sampling."""

import math
import re
from dataclasses import dataclass
from typing import Literal

from ..gcode import _NUM_RE, _PRINTING_OBJ_RE, _classify_feature
from ..gcode.parser import _LABEL_ID_RE, _LAYER_Z_MARKER_RE
from ._prusa import IDENTITY, SliceError
from ._walls import WallCoverage

_HEATER = re.compile(r"(M104|M109|M140|M190)\s+(?:T0\s+)?([SR])([+-]?(?:\d+(?:\.\d*)?|\.\d+))(?:\s+T0)?")
_OPCODE = re.compile(r"[GMT](?:0|[1-9]\d*)|M862\.[13]")
_SECOND_COMMAND = re.compile(r"[GM]\d")
# Layer events can carry a number or description. Setting names and assignments
# such as layer_change_gcode and LAYER_CHANGE = ... are not events.
_LAYER_CHANGE = re.compile(r"(?:LAYER_CHANGE|CHANGE_LAYER)(?:[\s:][^=]*)?|LAYER:\s*-?\d+")
_LAYER_HEIGHT = float(IDENTITY["layer_height"])
_NOZZLE = float(IDENTITY["temperature"])
_BED = float(IDENTITY["bed_temperature"])


@dataclass
class ModelTargets:
    """Only absolute XYZ, relative E, one tool and fixed-height layers are qualified."""

    nozzle: float | None = None
    bed: float | None = None
    x: float = 0
    y: float = 0
    z: float = 0
    relative_e: bool = False
    in_model: bool = False
    deposited: bool = False
    _declaration: Literal["selected", "named"] | None = None
    _label_z: float | None = None
    walls: WallCoverage | None = None

    def marker(self, line: str) -> None:
        # A second semicolon starts a note. It cannot change a layer height
        # or turn a perimeter into a purge.
        field, separator, _ = line[1:].partition(";")
        marker = field.strip().upper()
        if self.walls is not None:
            self.walls.marker(marker)
        if match := _LAYER_Z_MARKER_RE.fullmatch(";" + field):
            # Labels locate heater diagnostics but never move the nozzle.
            self._label_z = float(match[1])
            self.in_model = True
        # Once a layer or object starts, a late startup label cannot hide a move.
        if self.in_model:
            return
        if (_LAYER_CHANGE.fullmatch(marker)
                or (not separator and marker in ("EXECUTABLE_BLOCK_START", "MACHINE_START_GCODE_END"))
                or _PRINTING_OBJ_RE.match(line) or _LABEL_ID_RE.match(line)):
            self.in_model = True
        elif marker.startswith(("TYPE:", "FEATURE:")):
            self.in_model = _classify_feature(marker.partition(":")[2].strip()) == "model"

    def _location(self, number: int) -> str:
        layer = (self.z if self._label_z is None else self._label_z) / _LAYER_HEIGHT
        where = f"layer {max(1, round(layer))}" if self.in_model and math.isfinite(layer) else "layer 1 startup"
        return f"{where}, line {number}"

    def command(self, opcode: str, command: str, number: int) -> None:
        if self.walls is not None:
            self.walls.command(opcode, command, number)
        if not self.in_model:
            # A closed S0 / A<file> / S-1 just names the object, even after M83.
            # Any other command inside the selection starts the model immediately.
            if self._declaration == "selected" and command.startswith("M486 A"):
                self._declaration = "named"
            elif self._declaration == "named" and command == "M486 S-1":
                self._declaration = None
            elif self._declaration is not None:
                self.in_model = True
            elif command == "M486 S0":
                self._declaration = "selected"
        if opcode.startswith(("M104", "M109", "M140", "M190")):
            self._heater(command, number)
        elif not _OPCODE.fullmatch(opcode) or _SECOND_COMMAND.search(command, len(opcode)):
            raise SliceError(f"Ambiguous G-code command at {self._location(number)}: {command[:100]}")
        elif opcode == "M83":
            self.relative_e = True
        elif opcode in ("M82", "G91") or (opcode.startswith("T") and opcode != "T0"):
            raise SliceError(f"Unsupported tool or motion mode at {self._location(number)}")
        elif opcode == "M624":
            self.in_model = True
        elif opcode in ("G0", "G1", "G2", "G3", "G28", "G92"):
            self._motion(opcode, command[len(opcode):], number)

    def _heater(self, command: str, number: int) -> None:
        match = _HEATER.fullmatch(command)
        if (not match or command.count("T") > 1 or (match[2] == "R" and match[1] not in ("M109", "M190"))
                or not math.isfinite(float(match[3]))):
            raise SliceError(f"Unknown heater target at {self._location(number)}: invalid or ambiguous command {command[:100]}")
        if match[1] in ("M104", "M109"):
            self.nozzle = float(match[3])
        else:
            self.bed = float(match[3])

    def _motion(self, opcode: str, args: str, number: int) -> None:
        if opcode == "G28":
            axes = {word[0] for word in args.split() if word[0] in "XYZ"} or {"X", "Y", "Z"}
            if "X" in axes:
                self.x = 0
            if "Y" in axes:
                self.y = 0
            if "Z" in axes:
                self.z = 0
                self._label_z = None
            return
        params: dict[str, float] = {}
        end = 0
        for match in _NUM_RE.finditer(args):
            key, value = match[1], float(match[2])
            if args[end:match.start()].strip() or key in params or not math.isfinite(value):
                raise SliceError(f"Ambiguous {opcode} motion at {self._location(number)}")
            params[key] = value
            end = match.end()
        if args[end:].strip():
            raise SliceError(f"Ambiguous {opcode} motion at {self._location(number)}")
        previous = self.x, self.y, self.z
        self.x, self.y = params.get("X", self.x), params.get("Y", self.y)
        if "Z" in params:
            self.z, self._label_z = params["Z"], None
        if opcode == "G92" or "E" not in params:
            return
        if not self.relative_e:
            raise SliceError(f"Unknown extrusion mode before extrusion at {self._location(number)}")
        if params["E"] <= 0:
            return
        # A full circle with a center offset deposits despite coincident endpoints.
        arc = opcode in ("G2", "G3") and (params.get("I") or params.get("J"))
        if previous[:2] == (self.x, self.y) and not arc:
            return
        # This preset purges along X in front of the bed. On the bed, even
        # the first layer and object markers can arrive after deposition.
        if not self.in_model and opcode == "G0" and previous[1] == self.y < 0:
            return
        self.in_model = True
        for heater, target, expected in (("nozzle", self.nozzle, _NOZZLE), ("bed", self.bed, _BED)):
            if target == expected:
                continue
            field = f"{'first ' if not self.deposited else ''}model {heater} target"
            if target is None or target == 0:
                reason = "missing command" if target is None else "off (0 °C)"
                raise SliceError(f"Unknown {field} at {self._location(number)}: {reason}, expected {expected:g} °C")
            raise SliceError(f"{field} mismatch at {self._location(number)}: expected {expected:g} °C, got {target} °C")
        self.deposited = True
        # Match the general reader's extrusion threshold for path evidence.
        # Heater checks above still apply to every positive E.
        if self.walls is not None and params["E"] > 1e-6:
            self.walls.deposit(previous, (self.x, self.y, self.z), opcode, params, number)
