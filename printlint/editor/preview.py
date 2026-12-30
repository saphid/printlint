"""Measured orthographic views of freshly exported parts, in assembly coordinates."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import trimesh
from PIL import Image, ImageChops, ImageDraw

from ..render import _build_assembled, _camera_basis, _rasterize_panel
from ..spec import load_submission

BODY, LID = "Body", "Lid"
_COLORS = {"body.stl": (0.14, 0.79, 0.86), "lid.stl": (1.38, 0.83, 0.20)}
_UP = (0.0, 0.0, 1.0)
_ISO = (0.60, -1.0, 0.57)
Mesh = tuple[trimesh.Trimesh, tuple[float, float, float]]


@dataclass(frozen=True, eq=False)
class Panel:
    """A distinct render. Reuse screen pixels only for this exact panel."""

    image: Image.Image
    pixels_per_mm: float
    # The top and bottom of the rightmost vertical edge of each solid, in image pixels.
    edges: dict[str, tuple[float, float, float]]
    gap: tuple[float, float] | None = None

    def mask(self, part: str) -> Image.Image:
        # The rasterizer shades all channels by the same factor. The teal body
        # always has B > R, the amber lid R > B, even where one hides the other.
        red, _, blue, alpha = self.image.split()
        difference = ImageChops.subtract(blue, red) if part == BODY else ImageChops.subtract(red, blue)
        return ImageChops.darker(alpha, difference.point([0] + [255] * 255))


@dataclass(frozen=True)
class Scene:
    panels: dict[str, Panel]
    sizes: dict[str, tuple[float, float, float]]


def _view(meshes: list[Mesh], camera: tuple[float, float, float], resolution: int) -> Panel:
    basis = np.array(_camera_basis(np.array(camera), np.array(_UP)))
    vertices = np.vstack([mesh.vertices for mesh, _ in meshes]) @ basis.T
    center = (vertices.max(axis=0) + vertices.min(axis=0)) / 2 @ basis
    width, height, _ = np.ptp(vertices, axis=0)
    scale = resolution / max(width, height)
    w, h = round(width * scale) + 4, round(height * scale) + 4
    pixels = _rasterize_panel(meshes, camera, _UP, center, 0.45 * min(w, h) / scale, w, h)
    image = Image.fromarray(pixels)
    mask = Image.fromarray(np.any(pixels != pixels[0, 0], axis=2))
    image.putalpha(mask)
    bounds = mask.getbbox()
    if bounds is None:
        raise ValueError("The box is too thin to display at this scale.")
    edges = {}
    if camera != _UP:
        for part, (mesh, _) in zip((BODY, LID), meshes, strict=True):
            points = (mesh.vertices - center) @ basis.T * scale
            right = points[:, 0].max()
            edge = points[np.isclose(points[:, 0], right), 1]
            x, y = (w - 1) / 2 - bounds[0], (h - 1) / 2 - bounds[1]
            edges[part] = (x + right, y - edge.max(), y - edge.min())
    return Panel(image.crop(bounds), scale, edges)


def _pair(design: Path) -> list[Mesh]:
    pair = _build_assembled(design, load_submission(design).instances, _COLORS)
    if pair is None or len(pair[0]) != 2:
        raise ValueError("The body and lid could not be assembled for the preview.")
    return pair[0]


def _fit(meshes: list[Mesh], resolution: int) -> Panel:
    """Cut the seated pair through the middle of the tighter pair of walls."""
    body, lid = (mesh for mesh, _ in meshes)
    # Both rectangular trays are centered in XY with straight vertical sides.
    # Use the exported coordinates, including float32 rounding of the inner lid.
    inner = np.min(np.abs(lid.vertices[:, :2]), axis=0)
    axis = int(np.argmin(inner - body.bounds[1, :2]))
    rim = body.bounds[1, axis]
    wall = lid.bounds[1, axis] - inner[axis]
    left = max(0.0, rim - 1.8 * wall)
    top = lid.bounds[1, 2]
    width = lid.bounds[1, axis] - left
    height = min(top - lid.bounds[0, 2], 3 * wall)
    scale = resolution / max(width, height)
    image = Image.new("RGBA", (max(1, round(width * scale)), max(1, round(height * scale))))
    pen = ImageDraw.Draw(image)
    for mesh, color in ((body, "#0e727c"), (lid, "#f7a323")):
        section = mesh.section(plane_origin=(0, 0, 0), plane_normal=np.eye(3)[1 - axis])
        if section is None:
            raise ValueError("Could not measure the lid section.")
        for path in section.discrete:
            pen.polygon([((v[axis] - left) * scale, (top - v[2]) * scale) for v in path], fill=color)
    return Panel(image, scale, {}, ((rim - left) * scale, (inner[axis] - left) * scale))


def _lift(meshes: list[Mesh]) -> None:
    body, lid = meshes
    right, up, _ = _camera_basis(np.array(_ISO), np.array(_UP))
    gap = 0.06 * np.ptp(lid[0].vertices @ right)
    lift = ((body[0].vertices @ up).max() - (lid[0].vertices @ up).min() + gap) / up[2]
    lid[0].apply_translation((0, 0, lift))


def draft(design: Path, mode: str) -> Image.Image:
    """One quick view with no findings, selectable regions or saveable files."""
    meshes = _pair(design)
    if mode == "Fit":
        return _fit(meshes, 384).image
    if mode == "Lifted":
        _lift(meshes)
    if mode == "Inside":
        return _view(meshes[:1], _UP, 384).image
    return _view(meshes, _ISO, 384).image


def views(design: Path) -> Scene:
    """Measure only a freshly generated pair, before the display-only lift."""
    meshes = _pair(design)
    sizes = {}
    for part, (mesh, _) in zip((BODY, LID), meshes, strict=True):
        length, width, height = mesh.extents
        sizes[part] = (float(length), float(width), float(height))
    panels = {"Closed": _view(meshes, _ISO, 1024), "Inside": _view(meshes[:1], _UP, 1024), "Fit": _fit(meshes, 768)}
    _lift(meshes)
    panels["Lifted"] = _view(meshes, _ISO, 1024)
    return Scene(panels, sizes)
