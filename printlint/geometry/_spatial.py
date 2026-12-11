"""Pure-NumPy stand-in for the two ``rtree`` indexes trimesh uses on printlint's paths.

rtree's native library needs the MSVC C++ runtime on Windows, which a clean
Windows install lacks (issue #23). trimesh only uses rtree as a broad phase
(closed axis-aligned box overlap) before exact tests, so answering the same
box queries exactly here keeps every result the same without rtree:

- ``mesh.ray`` -> ``mesh.triangles_tree`` (thin-wall ray casting, ``walls.py``)
- ``Path2D.polygons_full`` -> ``trimesh.path.polygons.enclosure_tree`` (section holes)
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

import numpy as np
import trimesh
import trimesh.path.polygons


class BoxIndex:
    """Closed axis-aligned box overlap queries, matching ``rtree.index.Index.intersection``.

    ``lo``/``hi`` are (n, d) box corners. Queries take an interleaved
    ``[min_0..min_d, max_0..max_d]`` box and return matching ids in ascending order.
    """

    def __init__(self, lo: np.ndarray, hi: np.ndarray, ids: np.ndarray | None = None) -> None:
        self._lo = np.asarray(lo, dtype=np.float64)
        self._hi = np.asarray(hi, dtype=np.float64)
        self._ids = np.arange(len(self._lo), dtype=np.int64) if ids is None else np.asarray(ids, dtype=np.int64)
        self._dim = self._lo.shape[1]
        self.bounds = np.concatenate((self._lo.min(axis=0), self._hi.max(axis=0))) if len(self._lo) else np.zeros(2 * self._dim)
        # Per axis: boxes sorted by their low edge, and the widest box on that axis,
        # so a query only scans boxes whose low edge is in [q_lo - widest, q_hi].
        self._order = np.argsort(self._lo, axis=0, kind="stable").T
        self._sorted_lo = np.take_along_axis(self._lo, self._order.T, axis=0).T
        self._widest = (self._hi - self._lo).max(axis=0) if len(self._lo) else np.zeros(self._dim)

    def intersection(self, box: Iterable[float]) -> np.ndarray:
        q = np.asarray(box, dtype=np.float64)
        q_lo, q_hi = q[: self._dim], q[self._dim :]
        if len(self._lo) == 0:
            return np.zeros(0, dtype=np.int64)
        best = None
        for axis in range(self._dim):
            # Pad by a hair so float rounding in lo + width can never drop a true candidate;
            # the exact test below removes anything extra.
            reach = self._widest[axis] + 1e-9 * (1.0 + abs(q_lo[axis]))
            start = int(np.searchsorted(self._sorted_lo[axis], q_lo[axis] - reach, side="left"))
            stop = int(np.searchsorted(self._sorted_lo[axis], q_hi[axis], side="right"))
            if best is None or stop - start < best[0]:
                best = (stop - start, axis, start, stop)
        assert best is not None
        _, axis, start, stop = best
        cand = self._order[axis, start:stop]
        keep = np.all((self._lo[cand] <= q_hi) & (self._hi[cand] >= q_lo), axis=1)
        return np.sort(self._ids[cand[keep]])


class _RtreeIndex(BoxIndex):
    """Drop-in for ``rtree.index.Index(stream)`` as trimesh's ``enclosure_tree`` builds it."""

    def __init__(self, stream: Iterable[tuple[Any, Any, Any]]) -> None:
        items = [(int(i), np.asarray(b, dtype=np.float64)) for i, b, _ in stream]
        ids = np.array([i for i, _ in items], dtype=np.int64)
        # trimesh only feeds 2D polygon bounds here: (minx, miny, maxx, maxy).
        boxes = np.array([b for _, b in items], dtype=np.float64).reshape(len(items), 4)
        half = boxes.shape[1] // 2
        super().__init__(boxes[:, :half], boxes[:, half:], ids)


def intersects_first(mesh: trimesh.Trimesh, origins: np.ndarray, directions: np.ndarray) -> np.ndarray:
    """``mesh.ray.intersects_first`` without rtree: trimesh's exact ray-triangle test on a ``BoxIndex``."""
    from trimesh.ray.ray_triangle import ray_triangle_id

    triangles = np.asarray(mesh.triangles, dtype=np.float64)
    index_tri, index_ray, _ = ray_triangle_id(
        triangles=triangles,
        ray_origins=origins,
        ray_directions=directions,
        triangles_normal=mesh.face_normals,
        tree=BoxIndex(triangles.min(axis=1), triangles.max(axis=1)),
        multiple_hits=False,
    )
    result = np.full(len(origins), -1, dtype=np.int64)
    result[index_ray] = index_tri
    return result


# trimesh binds rtree's Index at import (or an error placeholder when rtree is
# missing or its DLL fails to load). Always use the stand-in so every platform
# takes the same path, with or without rtree installed.
_polygons: Any = trimesh.path.polygons
_polygons.Index = _RtreeIndex
