"""First surface hit along each wall probe, using bounded batches of ray/triangle pairs."""

from __future__ import annotations

import numpy as np
import trimesh
from trimesh.constants import tol
from trimesh.ray.ray_triangle import ray_bounds

# Bound the arrays used for the plane and barycentric tests even when every
# triangle overlaps the same ray. The bounding boxes themselves are linear in faces.
_BATCH_BOXES = 262_144
_BATCH_PAIRS = 32_768
_LOCAL_PAIRS = 262_144


class WallRays:
    def __init__(self, mesh: trimesh.Trimesh) -> None:
        self.triangles = np.asarray(mesh.triangles)
        self.normals = np.asarray(mesh.face_normals)
        self.lo = self.triangles.min(axis=1).T.copy()
        self.hi = self.triangles.max(axis=1).T.copy()
        self.bounds = np.r_[self.lo.min(axis=1), self.hi.max(axis=1)]
        self.remaining = _LOCAL_PAIRS
        self.local_queries = 0
        self.limited = False

    def first(
        self, origins: np.ndarray, directions: np.ndarray, reach: float | None = None,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Stop at the nearest surface, including a non-opposing or glancing one."""
        if reach is None:
            boxes = ray_bounds(origins, directions, self.bounds)
        else:
            ends = origins + reach * directions
            boxes = np.column_stack((np.minimum(origins, ends) - 1e-5, np.maximum(origins, ends) + 1e-5))
        nearest = np.full(len(origins), np.inf)
        faces = np.full(len(origins), -1, dtype=np.int64)
        # Test a bounded block of rays against the triangle boxes. For very
        # large meshes the block is a single row.
        step = max(1, _BATCH_BOXES // len(self.triangles))
        for start in range(0, len(boxes), step):
            block = boxes[start:start + step]
            overlap = np.ones((len(block), len(self.triangles)), dtype=bool)
            for i in range(3):
                overlap &= self.lo[i] <= block[:, i + 3, None]
                overlap &= self.hi[i] >= block[:, i, None]
            rays, triangles = np.nonzero(overlap)
            if reach is not None:
                # Never infer a nearest surface from an incomplete candidate list.
                done = len(block)
                if len(rays) > self.remaining:
                    done = int(rays[self.remaining])
                    keep = np.searchsorted(rays, done)
                    rays, triangles = rays[:keep], triangles[:keep]
                    self.limited = True
                self.remaining -= len(rays)
                self.local_queries += done
            rays += start
            for j in range(0, len(rays), _BATCH_PAIRS):
                batch = slice(j, j + _BATCH_PAIRS)
                self._update(origins, directions, rays[batch], triangles[batch], nearest, faces)
            if self.limited:
                break
        if reach is not None:
            faces[nearest > reach] = -1
        return faces, nearest

    def _update(
        self, origins: np.ndarray, directions: np.ndarray, rays: np.ndarray, triangles: np.ndarray,
        nearest: np.ndarray, faces: np.ndarray,
    ) -> None:
        # Same plane, triangle and forward tolerances as trimesh.ray.ray_triangle_id.
        points, valid, distances = trimesh.intersections.planes_lines(
            self.triangles[triangles, 0], self.normals[triangles], origins[rays], directions[rays], return_distance=True,
        )
        if not len(points):
            return
        rays, triangles = rays[valid], triangles[valid]
        # Long diagonal rays can overlap thousands of triangle boxes whose
        # plane crossing falls far outside the box. Cull before gathering
        # full triangles for the barycentric test.
        possible = (distances > -1e-6) & (distances < nearest[rays])
        for i in range(3):
            possible &= points[:, i] >= self.lo[i, triangles] - 1e-5
            possible &= points[:, i] <= self.hi[i, triangles] + 1e-5
        if not possible.any():
            return
        rays, triangles, distances = rays[possible], triangles[possible], distances[possible]
        with np.errstate(divide="ignore", invalid="ignore"):
            bary = trimesh.triangles.points_to_barycentric(self.triangles[triangles], points[possible])
        hits = (bary > -tol.zero).all(axis=1) & (bary < 1 + tol.zero).all(axis=1)
        if not hits.any():
            return
        rays, triangles, distances = rays[hits], triangles[hits], distances[hits]
        # Candidate ids arrive in ascending order. Keep the first on an edge tie,
        # including ties across batches.
        np.minimum.at(nearest, rays, distances)
        indices = np.flatnonzero(distances == nearest[rays])
        first = indices[np.r_[True, np.diff(rays[indices]) != 0]]
        faces[rays[first]] = triangles[first]
