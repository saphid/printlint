"""Continuous translation of closed, oriented meshes along one assembly axis.

Look along the path. Projected edges split the transverse plane into cells
where every solid is a stack of intervals with affine lower and upper faces.
For moving [a,b] and fixed [c,d], positive overlap means c-b < travel < d-a.
Over a convex cell these open intervals fill one interval whose extremes
occur at corners. Edges and isolated contact have no interior.

Coordinates stay on the insertion probe's integer grid until a division
requires a Fraction. Only the final measurements are rounded for display.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from fractions import Fraction
from itertools import groupby, pairwise, product
from time import process_time
from typing import NamedTuple

import numpy as np

MAX_MOTION_FACES = 20_000
MAX_EDGE_PAIRS = 2_000_000
MAX_CUTS = 16_384
MAX_WORK = 100_000
MAX_OVERLAPS = 8192
MAX_CPU_SECONDS = 10

_Point = tuple[Fraction, Fraction]
_Polygon = tuple[_Point, ...]
_Vertex = tuple[int, int, int]
_Frame = tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class ExactWitness:
    """Rational millimetres when the reported point or run would round onto its boundary."""

    interval_mm: tuple[str, str]
    travel_mm: str
    point_mm: tuple[str, str, str]


@dataclass(frozen=True)
class Blocker:
    instance: int
    interval_mm: tuple[float, float]
    include_start: bool
    include_end: bool
    witness_travel_mm: float
    point_mm: tuple[float, float, float] | None
    overlap_mm3: float | None
    exact_witness: ExactWitness | None


@dataclass(frozen=True)
class Motion:
    start_margin_mm: float
    exit_margin_mm: float
    blockers: list[Blocker]


class _Plane(NamedTuple):
    """Height (a*x + b*y + c)/d. The sign of d is the outward orientation."""

    a: int
    b: int
    c: int
    d: int

    def height(self, point: _Point) -> Fraction:
        if not (self.a or self.b):
            return Fraction(self.c, self.d)
        return (self.a * point[0] + self.b * point[1] + self.c) / self.d


class _Edge(NamedTuple):
    left: int
    right: int
    rise: int
    intercept: int

    def y(self, x: Fraction) -> Fraction:
        return (self.rise * x + self.intercept) / (self.right - self.left)


# Crossing a projected boundary adds or removes a face from the current stack.
_Boundaries = dict[_Edge, Counter[tuple[int, _Plane]]]


def _project(edges: _Boundaries, index: int, p: _Vertex, q: _Vertex, r: _Vertex) -> None:
    x, y, z = p
    u, v, w = q[0] - x, q[1] - y, q[2] - z
    i, j, k = r[0] - x, r[1] - y, r[2] - z
    d = u * j - v * i
    if not d:  # A wall parallel to travel projects to zero area.
        return
    a, b = w * j - v * k, u * k - w * i
    g = math.gcd(a, b, d)
    plane = _Plane(a // g, b // g, (d * z - a * x - b * y) // g, d // g)
    for (x0, y0, _), (x1, y1, _) in ((p, q), (q, r), (r, p)):
        if x0 == x1:
            continue
        enters = (x0 < x1) == (d > 0)
        if x0 > x1:
            x0, x1, y0, y1 = x1, x0, y1, y0
        edge = _Edge(x0, x1, y1 - y0, x1 * y0 - x0 * y1)
        edges[edge][index, plane] += 1 if enters else -1


@dataclass
class _Budget:
    deadline: float
    work: int = 0

    def charge(self, count: int) -> None:
        self.work += count
        if self.work > MAX_WORK:
            raise ValueError("the projected cells exceed the motion work limit")
        if process_time() > self.deadline:
            raise ValueError("the motion CPU time limit was reached")


def _cuts(edges: _Boundaries, budget: _Budget) -> list[Fraction]:
    """All abscissas where the order of the projected edges can change."""
    if len(edges) * (len(edges) - 1) // 2 > MAX_EDGE_PAIRS:
        raise ValueError("too many projected edge pairs for the motion limit")
    cuts = {Fraction(x) for edge in edges for x in (edge.left, edge.right)}
    if not cuts or len(cuts) > MAX_CUTS:
        raise ValueError("the projected boundaries are empty or exceed the motion limit")
    ordered = sorted(edges)
    for pos, first in enumerate(ordered):
        budget.charge(1)
        width = first.right - first.left
        for second in ordered[pos + 1:]:
            if second.left >= first.right:
                break
            other_width = second.right - second.left
            divisor = first.rise * other_width - second.rise * width
            if not divisor:
                continue
            numerator = second.intercept * width - first.intercept * other_width
            if divisor < 0:
                numerator, divisor = -numerator, -divisor
            if second.left * divisor < numerator < min(first.right, second.right) * divisor:
                cuts.add(Fraction(numerator, divisor))
                if len(cuts) > MAX_CUTS:
                    raise ValueError("too many projected intersections for the motion limit")
    return sorted(cuts)


_Heights = tuple[Fraction, ...]
_Layer = tuple[_Heights, _Heights]


def _layers(planes: set[_Plane], polygon: _Polygon) -> list[_Layer]:
    """Pair entries with exits. Crossing sheets or invalid winding invalidate the proof."""
    faces = sorted((tuple(face.height(p) for p in polygon), face.d > 0) for face in planes)
    if len(faces) % 2:
        raise ValueError("the projected mesh is open")
    for i, (heights, leaving) in enumerate(faces):
        if leaving != bool(i % 2):
            raise ValueError("the mesh has inconsistent or overlapping shells")
        if i:
            previous = faces[i - 1][0]
            if heights == previous or any(a > b for a, b in zip(previous, heights, strict=True)):
                raise ValueError("mesh surfaces cross or coincide")
    return [(faces[i][0], faces[i + 1][0]) for i in range(0, len(faces), 2)]


@dataclass(frozen=True, slots=True)
class _Overlap:
    enter: Fraction
    leave: Fraction
    polygon: _Polygon
    moving: _Layer
    fixed: _Layer


def _cells(edges: _Boundaries, budget: _Budget) -> Iterator[tuple[_Polygon, dict[int, list[_Layer]]]]:
    """Sweep slabs from left to right and trapezoids from bottom to top."""
    cuts = _cuts(edges, budget)
    starts: dict[int, list[_Edge]] = defaultdict(list)
    for edge in edges:
        starts[edge.left].append(edge)
    active: list[_Edge] = []
    for left, right in pairwise(cuts):
        active = [e for e in active if e.right > left]
        if left.denominator == 1:
            active.extend(starts.get(int(left), []))
        budget.charge(sum(len(edges[e]) for e in active))
        rows = sorted(((e.y(left), e.y(right)), e) for e in active)
        stacks: dict[int, set[_Plane]] = defaultdict(set)
        previous: tuple[Fraction, Fraction] | None = None
        for top, group in groupby(rows, key=lambda row: row[0]):
            if previous is not None and stacks:
                cell = ((left, previous[0]), (right, previous[1]), (right, top[1]), (left, top[0]))
                budget.charge(sum(map(len, stacks.values())))
                yield cell, {idx: _layers(planes, cell) for idx, planes in stacks.items()}
            previous = top
            # Coincident projected edges must change the stack together.
            changes: Counter[tuple[int, _Plane]] = Counter()
            for _, edge in group:
                changes.update(edges[edge])
            for (idx, plane), delta in changes.items():
                if delta == 0:
                    continue
                stack = stacks[idx]
                if delta == 1 and plane not in stack:
                    stack.add(plane)
                elif delta == -1 and plane in stack:
                    stack.remove(plane)
                    if not stack:
                        del stacks[idx]
                else:
                    raise ValueError(f"instance {idx} has inconsistent projected faces")
        if stacks:
            raise ValueError("the projected mesh does not close")


def _overlaps(edges: _Boundaries, moving: int, length: int, budget: _Budget) -> dict[int, list[_Overlap]]:
    hits: dict[int, list[_Overlap]] = defaultdict(list)
    count = 0
    for cell, layers in _cells(edges, budget):
        mobile = layers.pop(moving, [])
        for idx, fixed in layers.items():
            budget.charge(len(mobile) * len(fixed))
            for (a, b), (c, d) in product(mobile, fixed):
                enter = min(x - y for x, y in zip(c, b, strict=True))
                leave = max(x - y for x, y in zip(d, a, strict=True))
                if enter < length and leave > 0:
                    count += 1
                    if count > MAX_OVERLAPS:
                        raise ValueError("too many overlapping cells for the motion limit")
                    hits[idx].append(_Overlap(enter, leave, cell, (a, b), (c, d)))
    return hits


def _mean_positive(x: Fraction, y: Fraction, z: Fraction) -> Fraction:
    """Mean positive part of an affine height on a triangle, by similar triangles."""
    a, b, c = sorted((x, y, z))
    if c <= 0:
        return Fraction(0)
    if a >= 0:
        return (a + b + c) / 3
    if b <= 0:
        return c**3 / (3 * (c - a) * (c - b))
    return (a + b + c - a**3 / ((c - a) * (b - a))) / 3


def _volume(hit: _Overlap, travel: Fraction) -> Fraction:
    # The length shared by [a+t,b+t] and [c,d] is
    # (b+t-c)+ - (a+t-c)+ - (b+t-d)+ + (a+t-d)+, where + takes the positive part.
    result = Fraction(0)
    x0, y0 = hit.polygon[0]
    for i in (1, 2):
        x1, y1 = hit.polygon[i]
        x2, y2 = hit.polygon[i + 1]
        area = ((x1 - x0) * (y2 - y0) - (y1 - y0) * (x2 - x0)) / 2
        if area:
            for j, k in product(range(2), repeat=2):
                m, f = hit.moving[j], hit.fixed[k]
                h = _mean_positive(m[0] + travel - f[0], m[i] + travel - f[i], m[i + 1] + travel - f[i + 1])
                result += area * h if j != k else -area * h
    return result


def _point(hit: _Overlap, travel: Fraction) -> tuple[Fraction, Fraction, Fraction]:
    """Clip the cell by both strict travel bounds, then take an interior column."""
    a, b = hit.moving
    c, d = hit.fixed
    vertices: list[tuple[Fraction, ...]] = [
        (x, y, a[i] + travel, b[i] + travel, c[i], d[i]) for i, (x, y) in enumerate(hit.polygon)
    ]
    for upper, lower in ((3, 4), (5, 2)):
        clipped = []
        p = vertices[-1]
        for q in vertices:
            u, v = p[upper] - p[lower], q[upper] - q[lower]
            if u * v < 0:
                clipped.append(tuple((u * y - v * x) / (u - v) for x, y in zip(p, q, strict=True)))
            if v >= 0:
                clipped.append(q)
            p = q
        if not clipped:
            raise ValueError("could not locate the overlap")
        vertices = clipped
    x, y, lo, hi, bottom, top = (sum(values, Fraction(0)) / len(vertices) for values in zip(*vertices, strict=True))
    if max(lo, bottom) >= min(hi, top):
        raise ValueError("could not verify a common interior point")
    return x, y, (max(lo, bottom) + min(hi, top)) / 2


def _inside(hit: _Overlap, travel: Fraction, x: Fraction, y: Fraction, z: Fraction) -> bool:
    """Certify the rounded coordinates by interpolating on the same trapezoid."""
    (left, y0), (right, y1), (_, y2), (_, y3) = hit.polygon
    if not left < x < right:
        return False
    u = (x - left) / (right - left)
    lower, upper = y0 + u * (y1 - y0), y3 + u * (y2 - y3)
    if not lower < y < upper:
        return False
    v = (y - lower) / (upper - lower)

    def at(h: _Heights) -> Fraction:
        return (1 - v) * (h[0] + u * (h[1] - h[0])) + v * (h[3] + u * (h[2] - h[3]))

    return at(hit.moving[0]) < z - travel < at(hit.moving[1]) and at(hit.fixed[0]) < z < at(hit.fixed[1])


def _blocker(index: int, hits: list[_Overlap], frame: _Frame, length: int, scale: int, budget: _Budget) -> Blocker:
    hits.sort(key=lambda h: h.enter)
    first, last = hits[0].enter, hits[0].leave
    for hit in hits[1:]:
        if hit.enter >= last:  # A single pose of mere contact splits two positive runs.
            break
        last = max(last, hit.leave)
    start, end = max(Fraction(0), first), min(Fraction(length), last)
    travel = start if first < 0 else end if last > length else (start + end) / 2
    reported = Fraction(float(travel / scale)) * scale
    if first < reported < last:
        travel = reported
    volumes = []
    witness = None
    for hit in hits:
        if hit.enter < travel < hit.leave:
            budget.charge(1)
            volume = _volume(hit, travel)
            if volume <= 0:
                raise ValueError("could not verify positive intersection volume")
            volumes.append(float(volume / scale**3))
            if witness is None or volume > witness[0]:
                witness = (volume, hit)
    if witness is None:
        raise ValueError("could not verify the interference interval")
    point = _point(witness[1], travel)
    xyz = [Fraction(0)] * 3
    for (axis, sign), coordinate in zip(frame, point, strict=True):
        xyz[axis] = sign * coordinate / scale
    coords = (float(xyz[0]), float(xyz[1]), float(xyz[2]))
    rounded = [Fraction(float(value / scale)) * scale for value in point]
    interval = (float(start / scale), float(end / scale))
    exact = None
    if travel != reported or interval[0] == interval[1] or not _inside(witness[1], travel, *rounded):
        # A sub-ulp gap may contain no binary64 point at all. Never put a
        # marker on a boundary and present it as a common interior point.
        exact = ExactWitness(
            (str(start / scale), str(end / scale)), str(travel / scale),
            (str(xyz[0]), str(xyz[1]), str(xyz[2])),
        )
    return Blocker(
        index, interval, first < 0, last > length,
        float(travel / scale), coords if exact is None else None, math.fsum(volumes) or None, exact,
    )


def measure_motion(solids: dict[int, np.ndarray], moving: int, axis: int, displacement: int, scale: int) -> Motion:
    """Measure a signed axis translation. Posed triangles and displacement share a binary grid."""
    if moving not in solids or len(solids) < 2:
        raise ValueError("a moving mesh and at least one fixed mesh are required")
    budget = _Budget(process_time() + MAX_CPU_SECONDS)
    sign = 1 if displacement > 0 else -1

    # Use the transverse axis with fewer distinct coordinates for the slab
    # boundaries. Keep a right-handed frame with height along the path.
    def distinct(i: int) -> int:
        return len({x for mesh in solids.values() for x in mesh[:, :, i].flat})

    u, v = (axis + 1) % 3, (axis + 2) % 3
    frame = ((u, 1), (v, sign), (axis, sign)) if distinct(u) <= distinct(v) else ((v, 1), (u, -sign), (axis, sign))
    order, signs = zip(*frame, strict=True)
    edges: _Boundaries = defaultdict(Counter)
    farthest = []
    for index, triangles in solids.items():
        posed = triangles[:, :, order] * signs
        heights = (int(z) for z in posed[:, :, 2].flat)
        if index == moving:
            trailing = min(heights)
        else:
            farthest.append(max(heights))
        for p, q, r in posed.tolist():
            _project(edges, index, p, q, r)
    margin = trailing - max(farthest)
    # Cancel triangulation diagonals inside coplanar patches before counting pairs.
    boundaries = {edge: counts for edge, counts in edges.items() if any(counts.values())}
    hits = _overlaps(boundaries, moving, abs(displacement), budget)
    # Order blockers before rounding, including a possible overlap at the start.
    def onset(i: int) -> tuple[bool, Fraction, int]:
        first = min(h.enter for h in hits[i])
        return first >= 0, max(Fraction(0), first), i

    blockers = [_blocker(i, hits[i], frame, abs(displacement), scale, budget) for i in sorted(hits, key=onset)]
    budget.charge(0)
    return Motion(margin / scale, (margin + abs(displacement)) / scale, blockers)
