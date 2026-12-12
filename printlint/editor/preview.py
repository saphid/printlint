"""Orthographic views of the generator's exports. No toolkit or project-supplied images."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import trimesh
from PIL import Image

from ..render import _build_assembled, _camera_basis, _rasterize_panel
from ..spec import load_submission

_COLORS = {"body.stl": (0.14, 0.79, 0.86), "lid.stl": (1.38, 0.83, 0.20)}
_UP = (0.0, 0.0, 1.0)
_ISO = (0.60, -1.0, 0.57)
Mesh = tuple[trimesh.Trimesh, tuple[float, float, float]]


def _view(meshes: list[Mesh], camera: tuple[float, float, float]) -> Image.Image:
    # Fit the projected vertices, including the display-only lid translation.
    basis = np.array(_camera_basis(np.array(camera), np.array(_UP)))
    vertices = np.vstack([mesh.vertices for mesh, _ in meshes]) @ basis.T
    center = (vertices.max(axis=0) + vertices.min(axis=0)) / 2 @ basis
    width, height, _ = np.ptp(vertices, axis=0)
    scale = 1024 / max(width, height)
    w, h = round(width * scale) + 4, round(height * scale) + 4
    pixels = _rasterize_panel(meshes, camera, _UP, center, 0.45 * min(w, h) / scale, w, h)
    image = Image.fromarray(pixels)
    mask = Image.fromarray(np.any(pixels != pixels[0, 0], axis=2))
    image.putalpha(mask)
    return image.crop(mask.getbbox())


def views(design: Path) -> dict[str, Image.Image]:
    """Use only a private, freshly generated directory and its assembly poses."""
    pair = _build_assembled(design, load_submission(design).instances, _COLORS)
    if pair is None:
        raise ValueError("The body and lid could not be assembled for the preview.")
    meshes, _, _ = pair
    body, lid = meshes
    closed = _view(meshes, _ISO)
    right, up, _ = _camera_basis(np.array(_ISO), np.array(_UP))
    gap = 0.06 * np.ptp(lid[0].vertices @ right)
    lift = ((body[0].vertices @ up).max() - (lid[0].vertices @ up).min() + gap) / up[2]
    lid[0].apply_translation((0, 0, lift))
    return {"Lifted": _view(meshes, _ISO), "Closed": closed, "Inside": _view([body], _UP)}
