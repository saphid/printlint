"""Local spatial queries for wall rays and planar sections, without rtree."""

from __future__ import annotations

from collections.abc import Iterable

import numpy as np
import shapely
import trimesh
from shapely.geometry import Polygon
from trimesh.path.polygons import repair_invalid


def section_polygons(section: trimesh.path.Path2D) -> list[Polygon]:
    """Build shells and holes from trimesh's closed loops without its global Index.

    As in Path2D.polygons_full, even nesting depths are solid. Only direct
    children cut holes: islands inside a hole form their own shells. Query
    one ring at a time so nested sections don't need a matrix of pairs.
    """
    rings = [ring for ring in section.polygons_closed if ring is not None and not ring.is_empty]
    if len(rings) < 2:
        return rings
    tree = shapely.STRtree(rings)
    depth = np.zeros(len(rings), dtype=np.int64)
    for parent, ring in enumerate(rings):
        children = tree.query(ring, predicate="contains")
        depth[children[children != parent]] += 1

    roots = np.flatnonzero(depth % 2 == 0)
    if np.any(depth > 1):
        roots = roots[np.argsort(depth[roots])]
    result = []
    for root in roots:
        children = tree.query(rings[root], predicate="contains")
        direct = np.sort(children[depth[children] == depth[root] + 1])
        holes = [np.asarray(rings[child].exterior.coords)[::-1] for child in direct]
        result.append(repair_invalid(Polygon(rings[root].exterior, holes)))
    return result


class BoxIndex:
    """Closed axis-aligned box overlap queries, matching ``rtree.index.Index.intersection``.

    ``lo``/``hi`` are (n, d) box corners. Queries take an interleaved
    ``[min_0..min_d, max_0..max_d]`` box and return matching ids in ascending order.
    """

    def __init__(self, lo: np.ndarray, hi: np.ndarray) -> None:
        self._lo = np.asarray(lo, dtype=np.float64)
        self._hi = np.asarray(hi, dtype=np.float64)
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
        return np.sort(cand[keep])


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
