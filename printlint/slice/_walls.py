"""Local centerline evidence for generated, open-side-up fitted boxes only."""

from __future__ import annotations

import math
from array import array
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

import numpy as np
import trimesh

from ..gcode.parser import _MACHINE_END, _MACHINE_START
from ._prusa import IDENTITY, SliceError

_STEP = float(IDENTITY["layer_height"])
_WIDTH = float(IDENTITY["external_perimeter_extrusion_width"])
_MAX_LAYERS = int(float(IDENTITY["max_print_height"]) / _STEP)
_MAX_LAYER_MOVES = 16_384
_MAX_MOVES = 1_000_000
_ALLOWANCE = 0.10
_EPS = 1e-5
_PLANE_EPS = 5e-5  # Allow for binary STL vertices projected back from bed axes.

Point = tuple[float, float]
Line = tuple[Point, Point]


def _f32(value: float) -> float:
    return float(np.float32(value))


@dataclass(frozen=True)
class Face:
    name: str
    normal: int
    low: float
    high: float
    start: float
    end: float
    cavity: bool = False

    def uncovered(self, lines: Iterable[Line]) -> float | None:
        """Clip tangential moves to the strip, then union their projections."""
        n, t = self.normal, 1 - self.normal
        intervals = []
        for a, b in lines:
            if max(a[n], b[n]) < self.low or min(a[n], b[n]) > self.high:
                continue
            dx, dy = b[t] - a[t], b[n] - a[n]
            if not dx or abs(dx) < abs(dy):
                continue
            x, y = a[t], b[t]
            if dy:
                first, last = sorted(((self.low - a[n]) / dy, (self.high - a[n]) / dy))
                x, y = x + max(0., first) * dx, x + min(1., last) * dx
            left, right = max(self.start, min(x, y)), min(self.end, max(x, y))
            if left < right:
                intervals.append((left, right))
        if not intervals:
            return None
        end = self.start
        missing = 0.
        for left, right in sorted(intervals):
            missing += max(0., left - end)
            end = max(end, right)
        return missing + (self.end - end)


@dataclass(frozen=True)
class Tray:
    outer: Point
    opening: Point
    floor: float
    top: float

    @classmethod
    def measure(cls, mesh: trimesh.Trimesh, cosine: float, sine: float) -> Tray:
        """Measure the prepared STL, including the lid in its print orientation."""
        z = mesh.vertices[:, 2]
        levels = np.unique(z)
        if len(levels) != 3 or abs(levels[0]) > _EPS:
            raise SliceError("Cannot establish fitted-box floor and rim from the prepared STL")
        base, floor, top = levels.tolist()
        xy = np.asarray(mesh.vertices[:, :2]) @ [[cosine, -sine], [sine, cosine]]
        bottom = xy[z == base]
        outer = np.ptp(bottom, axis=0)
        opening = np.ptp(xy[z == floor], axis=0)
        center = (bottom.max(axis=0) + bottom.min(axis=0)) / 2
        distances = np.abs(xy - center)
        exterior = np.all(np.abs(distances - outer / 2) <= _PLANE_EPS, axis=1) & (z != floor)
        cavity = np.all(np.abs(distances - opening / 2) <= _PLANE_EPS, axis=1) & (z != base)
        spans = np.ptp(np.column_stack((xy, z))[mesh.faces], axis=1)
        if (floor - base <= 2 * _WIDTH or min(opening) <= 0 or not np.all(exterior | cavity)
                or not np.allclose(outer - opening, 2 * (floor - base), atol=_PLANE_EPS, rtol=0)
                or np.any(spans.min(axis=1) > _PLANE_EPS) or not mesh.is_volume):
            raise SliceError("Cannot establish the continuous rectangular walls of the prepared fitted box")

        # PrusaSlicer centers the binary32 vertices before placing the part
        # on the bed. Keep the height subtraction in binary64, even for tiny
        # bed offsets. At base == 0 the effective height is exactly top.
        middle = _f32((base + top) / 2)
        low = _f32(base - middle)
        height = _f32(top - middle) - low
        if not 1.5 < height <= _MAX_LAYERS * _STEP:
            raise SliceError("Prepared fitted-box height outside the qualified layer range")
        return cls(tuple(outer.tolist()), tuple(opening.tolist()), _f32(_f32(floor - middle) - low), height)

    def faces(self, center: Point) -> Iterator[Face]:
        for n, axis in enumerate("XY"):
            t = 1 - n
            for sign, side in ((-1, "-"), (1, "+")):
                for label, size, direction in (("exterior", self.outer, -sign), ("cavity", self.opening, sign)):
                    plane = center[n] + sign * size[n] / 2
                    low, high = sorted((plane, plane + direction * _WIDTH))
                    half = (size[t] - (_WIDTH if label == "exterior" else 0)) / 2
                    yield Face(f"{side}{axis} {label}", n, low, high, center[t] - half, center[t] + half, label == "cavity")

    def floor_crossing(self, center: Point, lines: list[Line]) -> bool:
        # Look for at least one bead width of projected path inside the middle
        # half of the opening. An outline or a tiny isolated dot is insufficient.
        u, v = center
        a, b = (span / 4 for span in self.opening)
        for band in (Face("floor", 0, u - a, u + a, v - b, v + b), Face("floor", 1, v - b, v + b, u - a, u + a)):
            gap = band.uncovered(lines)
            if gap is not None and gap <= max(0., band.end - band.start - _WIDTH) + _EPS:
                return True
        return False

    def layers(self) -> Iterator[tuple[int, bool]]:
        """Yield the boundary and wall slots, marking those with an open cavity."""
        # PrusaSlicer 2.7.2, Slicing.cpp generate_object_layers. The strict
        # top test needs repeated binary64 addition, not k * step or an epsilon.
        k, z = 1, _STEP
        while z + _STEP / 2 < self.top:
            next_z = z + _STEP
            mid = (z + next_z) / 2
            k += 1
            # Mesh sections use binary32 planes. At equality the floor is solid.
            if mid >= self.floor - _EPS:
                yield k, _f32(mid) > self.floor
            z = next_z


def _arc_extrema(a: Point, b: Point, center: Point, clockwise: bool, number: int) -> Iterator[Point]:
    """Include actual cardinal extrema in registration. A chord cannot certify a curved path."""
    radius = math.dist(a, center)
    if not 0 < radius < math.inf or abs(radius - math.dist(b, center)) > 0.01:
        raise SliceError(f"Cannot register fitted-box arc at line {number}: inconsistent center or radius")
    x, y = center
    start = math.atan2(a[1] - y, a[0] - x)
    end = math.atan2(b[1] - y, b[0] - x)
    direction = -1 if clockwise else 1
    sweep = (direction * (end - start)) % math.tau or math.tau
    for i, point in enumerate(((x + radius, y), (x, y + radius), (x - radius, y), (x, y - radius))):
        if (direction * (i * math.pi / 2 - start)) % math.tau <= sweep:
            yield point


class WallCoverage:
    """Collect unsampled motion in the footprint frame and register once per job."""

    def __init__(self, mesh: trimesh.Trimesh, angle: float) -> None:
        self._cos, self._sin = math.cos(angle), math.sin(angle)
        self._tray = Tray.measure(mesh, self._cos, self._sin)
        self._layers = dict(self._tray.layers())
        if not any(self._layers.values()):
            raise SliceError("Cannot establish a fitted-box wall layer from the prepared STL")
        self._low = [math.inf, math.inf]
        self._high = [-math.inf, -math.inf]
        self._paths: dict[int, array[float]] = {}
        self._last = self._count = self._layer_count = 0
        self._model = False
        self._selected = True
        self._wiping = False

    def marker(self, marker: str) -> None:
        if marker in _MACHINE_START or marker in _MACHINE_END:
            # A machine block cannot inherit the previous perimeter label.
            self._model = False
        elif marker.startswith(("TYPE:", "FEATURE:")):
            self._model = marker.partition(":")[2].strip() in {
                "PERIMETER", "EXTERNAL PERIMETER", "OVERHANG PERIMETER", "OUTER WALL", "INNER WALL",
                "BRIDGE INFILL", "INTERNAL INFILL", "SOLID INFILL", "TOP SOLID INFILL", "GAP FILL",
            }
        elif marker in ("WIPE_START", "FLUSH_START"):
            self._wiping = True
        elif marker in ("WIPE_END", "FLUSH_END"):
            self._wiping = False

    def command(self, opcode: str, command: str, number: int) -> None:
        if command in ("M486 S0", "M486 S-1"):
            self._selected = command == "M486 S0"
        if (opcode in ("G20", "G18", "G19") or (opcode == "G28" and self._last)
                or (opcode == "G92" and any(axis in command for axis in "XYZ"))):
            raise SliceError(f"Cannot register fitted-box coordinates after {opcode} at line {number}")

    def _project(self, x: float, y: float) -> Point:
        return x * self._cos + y * self._sin, y * self._cos - x * self._sin

    def _include(self, point: Point) -> None:
        for i, value in enumerate(point):
            self._low[i] = min(self._low[i], value)
            self._high[i] = max(self._high[i], value)

    def deposit(self, start: tuple[float, float, float], end: tuple[float, float, float],
                opcode: str, params: dict[str, float], number: int) -> None:
        if not self._model or not self._selected or self._wiping:
            return
        z = end[2]
        if not 0 < z <= _MAX_LAYERS * _STEP + _EPS or abs(z - start[2]) > _EPS:
            raise SliceError(f"Cannot verify planar fitted-box deposition at line {number}, Z={z:g}")
        k = round(z * 5)
        if not k or abs(z - k / 5) > _EPS or k < self._last:
            raise SliceError(f"Off-grid or out-of-order fitted-box deposition at layer {k}, line {number}")
        if k > self._last + 1:
            raise SliceError(f"Missing fitted-box model deposition at layer {self._last + 1}")
        if k != self._last:
            self._last, self._layer_count = k, 0
        self._count += 1
        self._layer_count += 1
        if self._layer_count > _MAX_LAYER_MOVES or self._count > _MAX_MOVES:
            raise SliceError(f"Cannot verify fitted-box wall coverage at layer {k}: model move limit exceeded")
        a, b = self._project(*start[:2]), self._project(*end[:2])
        self._include(a)
        self._include(b)
        if opcode in ("G2", "G3"):
            if "R" in params or not ("I" in params or "J" in params):
                raise SliceError(f"Expected a center-offset arc at layer {k}, line {number}")
            center = self._project(start[0] + params.get("I", 0.), start[1] + params.get("J", 0.))
            for point in _arc_extrema(a, b, center, opcode == "G2", number):
                self._include(point)
        elif k in self._layers:
            # Four packed doubles per move. Only one layer is expanded for clipping.
            if k not in self._paths:
                self._paths[k] = array("d")
            self._paths[k].extend((*a, *b))

    def finish(self) -> None:
        last = max(self._layers)
        if self._last < last:
            raise SliceError(f"Missing fitted-box wall deposition at layer {self._last + 1} (expected through layer {last})")
        if self._last > last:
            raise SliceError(f"Unexpected fitted-box deposition above the rim at layer {last + 1}")
        u, v = ((low + high) / 2 for low, high in zip(self._low, self._high, strict=True))
        faces = list(self._tray.faces((u, v)))
        for k, wall in self._layers.items():
            points = iter(self._paths.get(k, array("d")))
            lines = [((x, y), (s, t)) for x, y, s, t in zip(points, points, points, points, strict=True)]
            if not wall and not self._tray.floor_crossing((u, v), lines):
                raise SliceError(f"Missing solid floor evidence inside the cavity at layer {k}")
            for face in faces:
                if face.cavity and not wall:
                    continue
                gap = face.uncovered(lines)
                if gap is None or gap > _ALLOWANCE + _EPS:
                    reason = "no projected deposition" if gap is None else f"{gap:.5f} mm uncovered (limit {_ALLOWANCE:.2f} mm)"
                    raise SliceError(f"Incomplete wall at layer {k}, {face.name} face: {reason}")
