"""Single-part containment in a constant convex XY footprint, 0 <= Z <= height.

BuildVolume takes UTF-8 JSON. All coordinates are machine coordinates in mm.
Use the existing print orientation. Only XY translation and yaw may be requested.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from io import BytesIO
from itertools import chain, combinations
from typing import Any, Literal

import numpy as np
import shapely
import trimesh

from .io_3mf import MAX_MESH_FACES, _get_cap

# Bump when the placement algorithm or transform convention changes. Package
# versions alone do not identify a solver across development builds.
SOLVER_REVISION = "build-volume-1"
MAX_VOLUME_BYTES = 16 * 1024
_MAX_MM = 1_000_000
_MAX_CORNERS = 128
_MAX_HULL = 256
_ANGLES = tuple(dict.fromkeys([0, 90, 45, *range(0, 360, 5)]))

_Point = tuple[float, float]
_Polygon = tuple[_Point, ...]
_Pair = tuple[int, int]
_Grid = list[_Pair]
Mode = Literal["fixed", "translate", "yaw"]


@dataclass(frozen=True)
class _Disk:
    center_mm: _Point
    radius_mm: float


@dataclass(frozen=True)
class Transform:
    """Rotate counterclockwise about machine (0, 0), then add translation_mm."""

    yaw_deg: int
    translation_mm: _Point

    def apply(self, vertices: np.ndarray) -> np.ndarray:
        """Return new vertices. Quarter turns are exact and Z is unchanged."""
        _check_vertices(vertices)
        placed = np.array(vertices, dtype=float, copy=True)
        placed[:, :2] = _rotate(placed[:, :2], self.yaw_deg) + self.translation_mm
        return placed


@dataclass(frozen=True)
class Placement:
    status: Literal["fits", "impossible", "inconclusive"]
    reason: str
    transform: Transform | None = None


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate build-volume field.")
    return data


def _mm(value: Any) -> float:
    if type(value) not in (int, Decimal) or not -_MAX_MM <= value <= _MAX_MM:
        raise ValueError(f"Use a finite number in mm within ±{_MAX_MM}.")
    result = float(value) or 0.0
    if Decimal(str(result)) != value:
        raise ValueError("Use a measurement that round-trips through binary64 JSON.")
    return result


def _point(value: Any) -> _Point:
    if not isinstance(value, list) or len(value) != 2:
        raise ValueError("Use [x, y] machine coordinates.")
    return _mm(value[0]), _mm(value[1])


def _grid(points: list[_Point]) -> _Grid:
    """Put binary64 inputs on a common power-of-two grid with no rounding."""
    ratios = [(float(x).as_integer_ratio(), float(y).as_integer_ratio()) for x, y in points]
    scale = max(max(a, b) for (_, a), (_, b) in ratios)
    return [(x * (scale // a), y * (scale // b)) for (x, a), (y, b) in ratios]


def _strict_ccw(points: _Grid) -> bool:
    # Checking every vertex against every edge also excludes self-intersecting stars.
    if len(points) < 3 or len(set(points)) != len(points):
        return False
    return all(
        (b[0] - a[0]) * (y - a[1]) > (b[1] - a[1]) * (x - a[0])
        for a, b in zip(points, points[1:] + points[:1], strict=True)
        for x, y in points if (x, y) != a and (x, y) != b
    )


def _footprint(data: dict[str, Any], inset: float) -> _Disk | _Polygon:
    if data.keys() == {"disk"}:
        disk = data["disk"]
        if isinstance(disk, dict) and disk.keys() == {"center_mm", "radius_mm"}:
            radius = _mm(disk["radius_mm"])
            if radius > inset:
                return _Disk(_point(disk["center_mm"]), radius)
        raise ValueError("A disk takes only center_mm and radius_mm greater than xy_inset_mm. Keep-outs are unsupported.")
    if data.keys() == {"rectangle_mm"}:
        corners = data["rectangle_mm"]
        if not isinstance(corners, list) or len(corners) != 2:
            raise ValueError("Use rectangle_mm: [[xmin, ymin], [xmax, ymax]].")
        (x, y), (u, v) = map(_point, corners)
        if x >= u or y >= v:
            raise ValueError("Rectangle minima must be below maxima.")
        points = [(x, y), (u, y), (u, v), (x, v)]
    elif data.keys() == {"polygon_mm"}:
        polygon = data["polygon_mm"]
        if not isinstance(polygon, list) or not 3 <= len(polygon) <= _MAX_CORNERS:
            raise ValueError(f"Use 3 to {_MAX_CORNERS} polygon vertices.")
        points = list(map(_point, polygon))
    else:
        raise ValueError("Specify exactly one disk, polygon_mm or rectangle_mm. Extra fields and keep-outs are unsupported.")

    grid = _grid(points)
    if _strict_ccw(grid[::-1]):
        points.reverse()
    elif not _strict_ccw(grid):
        raise ValueError("Use a strictly convex polygon in boundary order without repeated vertices.")
    i = points.index(min(points))
    boundary = tuple(points[i:] + points[:i])
    if inset:
        interior = _translation(boundary, inset, np.zeros((1, 2)))
        if interior is None or not _inside(boundary, inset, np.array([interior]), Transform(0, (0, 0)), strict=True):
            raise ValueError("XY inset leaves no verifiable interior.")
    return boundary


@dataclass(frozen=True)
class BuildVolume:
    """A resolved v1 definition. Save to_json() and sha256 together."""

    height_mm: float
    xy_inset_mm: float
    footprint: _Disk | _Polygon

    def __init__(self, definition: str | bytes):
        if not isinstance(definition, (str, bytes)) or len(definition) > MAX_VOLUME_BYTES:
            raise ValueError("Supply at most 16 KiB of UTF-8 JSON.")
        raw = definition.encode() if isinstance(definition, str) else definition
        if len(raw) > MAX_VOLUME_BYTES:
            raise ValueError("Supply at most 16 KiB of UTF-8 JSON.")
        try:
            data = json.loads(raw.decode(), object_pairs_hook=_unique, parse_float=Decimal)
        except (RecursionError, InvalidOperation) as error:
            raise ValueError("Invalid build-volume JSON.") from error
        if not isinstance(data, dict) or type(data.get("version")) is not int or data.pop("version") != 1:
            raise ValueError("Use build volume version 1.")
        if data.pop("units", None) != "mm" or not {"height_mm", "xy_inset_mm"} <= data.keys():
            raise ValueError("Specify units mm, height_mm and xy_inset_mm explicitly.")
        height = _mm(data.pop("height_mm"))
        inset = _mm(data.pop("xy_inset_mm"))
        if height <= 0 or inset < 0:
            raise ValueError("Specify positive height_mm and nonnegative xy_inset_mm.")
        object.__setattr__(self, "height_mm", height)
        object.__setattr__(self, "xy_inset_mm", inset)
        object.__setattr__(self, "footprint", _footprint(data, inset))

    def to_json(self) -> str:
        shape = {"disk": asdict(self.footprint)} if isinstance(self.footprint, _Disk) else {"polygon_mm": self.footprint}
        data = {"version": 1, "units": "mm", "height_mm": self.height_mm, "xy_inset_mm": self.xy_inset_mm, **shape}
        return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.to_json().encode()).hexdigest()

    def place(self, mesh: trimesh.Trimesh, *, mode: Mode) -> Placement:
        """Check as supplied, allow XY translation, or also search yaw. Never reseat."""
        if not isinstance(mode, str) or mode not in ("fixed", "translate", "yaw"):
            raise ValueError("Choose fixed, translate or yaw.")
        vertices = _vertices(mesh)
        if vertices[:, 2].min() < 0 or vertices[:, 2].max() > self.height_mm:
            return Placement("impossible", f"Z is outside [0, {self.height_mm}] mm.")
        xy = vertices[:, :2]
        shape, inset = self.footprint, self.xy_inset_mm
        identity = Transform(0, (0.0, 0.0))
        fixed = _inside(shape, inset, xy, identity)
        if fixed:
            return Placement("fits", "Fits at the supplied coordinates.", identity)
        if mode == "fixed":
            if fixed is False:
                return Placement("impossible", "A vertex is outside the usable XY footprint.")
            return Placement("inconclusive", "Too many points require exact boundary checks.")

        # Convexity makes the whole projection sufficient. Use a bounded subset
        # only to propose witnesses and prove lower bounds, never to accept.
        try:
            hull = shapely.convex_hull(shapely.linestrings(xy))
        except shapely.errors.GEOSException:
            return Placement("inconclusive", "Could not construct the projected hull.")
        sample = shapely.get_coordinates(hull)
        if hull.geom_type == "Polygon":
            sample = sample[:-1]
        if not len(sample) or not np.isfinite(sample).all():
            return Placement("inconclusive", "No finite projected hull.")
        if len(sample) > _MAX_HULL:
            indices = np.linspace(0, len(sample), _MAX_HULL - 4, endpoint=False, dtype=int)
            sample = sample[np.unique(np.r_[indices, sample.argmin(axis=0), sample.argmax(axis=0)])]
        if isinstance(shape, _Disk):
            return _place_disk(shape, inset, sample, xy)
        reason = _obstruction(shape, inset, sample, mode)
        if reason:
            return Placement("impossible", reason)
        angles = _ANGLES if mode == "yaw" else (0,)
        attempts = 0
        for angle in angles:
            shift = _translation(shape, inset, _rotate(sample, angle))
            if shift is not None:
                candidate = Transform(angle, shift)
                if _inside(shape, inset, xy, candidate):
                    return Placement("fits", "Verified on all original vertices.", candidate)
                # Limit full-mesh retries after a missed extreme or uncertain contact.
                attempts += 1
                if attempts == 3:
                    break
        return Placement("inconclusive", "No verified placement within the bounded search.")


def _face_limit() -> int:
    return min(MAX_MESH_FACES, _get_cap("MAX_MESH_FACES"))


def load_print_stl(data: bytes) -> trimesh.Trimesh:
    """Read the binary STL emitted by a project, retaining every vertex occurrence.

    Merging even near-coincident vertices can erase an out-of-bounds point.
    Check the fixed-width triangle count before allocating any mesh arrays.
    """
    if not isinstance(data, bytes) or len(data) > _get_cap("MAX_MESH_BYTES"):
        raise ValueError("Expected binary STL bytes within the mesh size cap.")
    count = int.from_bytes(data[80:84], "little")
    if not 1 <= count <= _face_limit() or len(data) != 84 + 50 * count:
        raise ValueError("Invalid binary STL length or face count exceeds the limit.")
    mesh = trimesh.load_mesh(BytesIO(data), file_type="stl", process=False)
    if len(mesh.faces) != count or len(_vertices(mesh)) != 3 * count:
        raise ValueError("Cannot confirm all original STL vertices.")
    return mesh


def _check_vertices(vertices: np.ndarray) -> None:
    if not isinstance(vertices, np.ndarray) or vertices.ndim != 2 or vertices.shape[1] != 3:
        raise ValueError("Supply an N-by-3 vertex array.")
    if not 1 <= len(vertices) <= 3 * _face_limit():
        raise ValueError("Empty vertex array or vertex limit exceeded.")
    if vertices.dtype.kind not in "fiu" or not (-_MAX_MM <= np.min(vertices) and np.max(vertices) <= _MAX_MM):
        raise ValueError(f"Use finite vertex coordinates within ±{_MAX_MM} mm.")


def _vertices(mesh: trimesh.Trimesh) -> np.ndarray:
    if not isinstance(mesh, trimesh.Trimesh):
        raise ValueError("Supply an existing triangle mesh.")
    vertices, faces = np.asarray(mesh.vertices), np.asarray(mesh.faces)
    _check_vertices(vertices)
    if len(vertices) < 3 or faces.ndim != 2 or faces.shape[1] != 3 or not 1 <= len(faces) <= _face_limit():
        raise ValueError("Invalid triangle mesh or face limit exceeded.")
    if faces.dtype.kind not in "iu" or faces.min() < 0 or faces.max() >= len(vertices):
        raise ValueError("Invalid triangle indices.")
    return vertices


def _rotate(xy: np.ndarray, angle: int) -> np.ndarray:
    if angle == 0:
        return xy
    c: float
    s: float
    if angle % 90 == 0:
        c, s = ((1, 0), (0, 1), (-1, 0), (0, -1))[angle // 90 % 4]
    else:
        c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    return xy @ np.array([[c, s], [-s, c]])


def _normal(a: _Point, b: _Point) -> _Point:
    x, y = a[1] - b[1], b[0] - a[0]
    scale = max(abs(x), abs(y))
    x, y = x / scale, y / scale
    length = math.hypot(x, y)
    return x / length, y / length


def _circle(a: _Pair, b: _Pair, c: _Pair | None = None) -> tuple[int, int, int] | None:
    """Exact center (x/d, y/d) forced by a diameter or an acute triangle."""
    if c is None:
        return a[0] + b[0], a[1] + b[1], 2
    ux, uy = b[0] - a[0], b[1] - a[1]
    vx, vy = c[0] - a[0], c[1] - a[1]
    u2, v2 = ux * ux + uy * uy, vx * vx + vy * vy
    if not 0 < ux * vx + uy * vy < min(u2, v2):
        return None
    d = 2 * (ux * vy - uy * vx)
    return a[0] * d + u2 * vy - v2 * uy, a[1] * d + v2 * ux - u2 * vx, d


def _place_disk(disk: _Disk, inset: float, sample: np.ndarray, xy: np.ndarray) -> Placement:
    """Grow a minimum enclosing disk. Neither translation nor yaw changes its radius."""
    (unit, _), (u, v), (r, m), *points = _grid([(1, 0), disk.center_mm, (disk.radius_mm, inset), *sample.tolist()])
    support: tuple[_Pair, ...] = (points[0],)
    x, y = points[0]
    d, radius2 = 1, 0

    def distance2(p: _Pair) -> int:
        return (p[0] * d - x) ** 2 + (p[1] * d - y) ** 2

    for _ in range(64):
        farthest = max(points, key=distance2)
        if distance2(farthest) <= radius2:
            candidate = Transform(0, ((u * d - x) / (unit * d), (v * d - y) / (unit * d)))
            if _inside(disk, inset, xy, candidate):
                return Placement("fits", "Verified on all original vertices.", candidate)
            break
        # At most four points. The next disk is forced by two or three of them.
        active = (*support, farthest)
        for group in chain(combinations(active, 2), combinations(active, 3)):
            center = _circle(*group)
            if center is None:
                continue
            x, y, d = center
            radius2 = distance2(group[0])
            if radius2 > ((r - m) * d) ** 2:
                return Placement("impossible", f"{len(group)} vertices require a larger disk.")
            if all(distance2(p) <= radius2 for p in active):
                support = group
                break
    return Placement("inconclusive", "No verified disk placement within the bounded search.")


def _translation(shape: _Polygon, inset: float, xy: np.ndarray) -> _Point | None:
    # Solve for the final position of the first vertex. Each edge half-plane
    # moves inward by the inset plus the part's reach towards that edge.
    relative = xy - xy[0]
    region = list(shape)
    for a, b in zip(shape, shape[1:] + shape[:1], strict=True):
        nx, ny = _normal(a, b)
        shift = inset - float((relative @ [nx, ny]).min())
        clipped = []
        x, y = region[-1]
        d = nx * (x - a[0]) + ny * (y - a[1]) - shift
        for u, v in region:
            e = nx * (u - a[0]) + ny * (v - a[1]) - shift
            if (d < 0) != (e < 0):
                t = d / (d - e)
                clipped.append((x + t * (u - x), y + t * (v - y)))
            if e >= 0:
                clipped.append((u, v))
            x, y, d = u, v, e
        if not clipped or len(clipped) > 2 * len(shape):
            return None
        region = clipped
    tx, ty = np.mean(region, axis=0) - xy[0]
    return float(tx), float(ty)


def _inside(shape: _Disk | _Polygon, inset: float, xy: np.ndarray, transform: Transform, *, strict: bool = False) -> bool | None:
    """Fast distance filter. Near contact, decide exactly or decline the witness."""
    rotated = _rotate(xy, transform.yaw_deg)
    placed = rotated + transform.translation_mm
    max_coordinate = float(np.abs(placed).max())
    if not math.isfinite(max_coordinate) or max_coordinate > _MAX_MM:
        return None
    if isinstance(shape, _Disk):
        edges = [(shape.center_mm, shape.center_mm)]
        radius = shape.radius_mm
    else:
        edges = list(zip(shape, shape[1:] + shape[:1], strict=True))
        radius = 0.0
    # The band routes cancellation in rotation, translation and projection to
    # exact checks. It never enlarges the bed. Oblique contacts remain uncertain.
    scale = max(1.0, radius, inset, float(np.abs(xy).max()), max_coordinate, float(np.abs(edges).max()))
    band = 64 * math.ulp(scale)
    if isinstance(shape, _Disk):
        cx, cy = shape.center_mm
        radial_gap = radius - inset - np.hypot(placed[:, 0] - cx, placed[:, 1] - cy)
        gaps = np.array([np.min(radial_gap)])
    else:
        normals = np.array([_normal(a, b) for a, b in edges])
        limits = (normals * shape).sum(axis=1) + inset
        gaps = np.full(len(edges), np.inf)
        # Project every vertex, but keep the edge-by-vertex matrix at most 1 MiB.
        for start in range(0, len(placed), 1024):
            projections = normals @ placed[start:start + 1024].T
            gaps = np.minimum(gaps, projections.min(axis=1) - limits)
            if np.any(gaps < -band):
                return False
    if np.any(gaps < -band):
        return False
    remaining = 2048
    for j in np.flatnonzero(gaps <= band):
        if transform.yaw_deg % 90:
            return None
        a, b = edges[j]
        if isinstance(shape, _Disk):
            close = np.flatnonzero(radial_gap <= band)
        elif a[0] == b[0] or a[1] == b[1]:
            # An entire face may touch. Translation preserves coordinate order.
            axis = 0 if a[0] == b[0] else 1
            values = rotated[:, axis]
            close = np.array([np.argmin(values) if normals[j, axis] > 0 else np.argmax(values)])
        else:
            close = np.flatnonzero(placed @ normals[j] <= limits[j] + band)
        remaining -= len(close)
        if remaining < 0:
            return None
        for i in close:
            # Check both the mathematical translation and its binary64 replay.
            (x, y), (tx, ty), replay, (u, v), (w, z), (r, m) = _grid([
                tuple(rotated[i]), transform.translation_mm, tuple(placed[i]), a, b, (radius, inset)
            ])
            for px, py in ((x + tx, y + ty), replay):
                if isinstance(shape, _Disk):
                    slack = (r - m) ** 2 - (px - u) ** 2 - (py - v) ** 2
                else:
                    cross = (w - u) * (py - v) - (z - v) * (px - u)
                    slack = cross * abs(cross) - m * m * ((w - u) ** 2 + (z - v) ** 2)
                if slack < 0 or (strict and slack == 0):
                    return False
    return True


def _diameter2(points: _Grid) -> int:
    return max(((x - u) ** 2 + (y - v) ** 2 for (x, y), (u, v) in combinations(points, 2)), default=0)


def _width2(points: _Grid, a: _Pair, b: _Pair) -> Fraction:
    nx, ny = a[1] - b[1], b[0] - a[0]
    projection = [nx * x + ny * y for x, y in points]
    return Fraction((max(projection) - min(projection)) ** 2, nx * nx + ny * ny)


def _obstruction(shape: _Polygon, inset: float, xy: np.ndarray, mode: Mode) -> str | None:
    """Only exact, necessary conditions may rule out every allowed transform."""
    points = [(float(x), float(y)) for x, y in xy]
    grid = _grid([(inset, 0), *points, *shape])
    margin = grid[0][0]
    part, bed = grid[1:-len(shape)], grid[-len(shape):]
    if _diameter2(part) > _diameter2(bed):
        return "A vertex pair exceeds the footprint diameter."

    # A convex polygon's minimum width occurs normal to one of its edges.
    # A subset bounds the part from below. For translation alone we can
    # compare widths in the same direction instead.
    if mode == "yaw":
        if not (_strict_ccw(part) or _strict_ccw(part[::-1])):
            return None
        minimum = min(_width2(part, a, b) for a, b in zip(part, part[1:] + part[:1], strict=True))
    for a, b in zip(bed, bed[1:] + bed[:1], strict=True):
        required = minimum if mode == "yaw" else _width2(part, a, b)
        available = _width2(bed, a, b)
        # sqrt(required) + 2 * margin > sqrt(available), without rounding.
        delta = available - required - 4 * margin**2
        if delta < 0 or delta**2 < 16 * margin**2 * required:
            return "The part's width exceeds a usable footprint width."
    return None
