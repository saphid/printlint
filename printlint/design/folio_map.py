"""Draw the tray, underside openings and engaged rail from measured sections."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import trimesh
from PIL import Image, ImageDraw, ImageFont
from shapely import box, get_parts

from ..geometry import load_mesh_strict, slice_xy_polygon
from ..spec import load_submission


def loading_map(root: Path, fit: dict[str, Any]) -> None:
    tray, lid = (load_mesh_strict(root / name) for name in ("tray.stl", "lid.stl"))
    pose = load_submission(root).instances[1]
    lid.apply_transform(trimesh.transformations.euler_matrix(*np.radians(pose.rotate_deg)))
    lid.apply_translation(pose.translate_mm)
    paper, ink, blue, amber = "#fcfcf7", "#182d37", "#18617a", "#d08a26"
    image = Image.new("RGB", (1320, 780), paper)
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.load_default(size=24)
    except TypeError:
        font = ImageFont.load_default()

    def paint(shape: Any, color: str, *, detail: bool = False, outline: bool = False) -> None:
        for region in get_parts(shape):
            if region.geom_type != "Polygon" or region.is_empty:
                continue
            for index, ring in enumerate((region.exterior, *region.interiors)):
                points = [(1020 + (across-32)*37, 605-height*37) if detail else (32+across*8.5, 390-height*8.5)
                          for across, height in ring.coords]
                if outline:
                    draw.line(points, fill=ink, width=2)
                else:
                    draw.polygon(points, fill=paper if index else color)

    draw.text((32, 22), "LOAD FROM ABOVE", fill=blue, font=font)
    paint(slice_xy_polygon(tray, 11.15), blue)
    floor = slice_xy_polygon(tray, 0.75)
    for name, item in fit["items"].items():
        across, along = item["center_mm"]
        width, depth, _ = item["size_mm"]
        footprint = box(across-width/2, along-depth/2, across+width/2, along+depth/2)
        paint(footprint, "#b9d79f" if name.startswith("micro") else "#9dd6ce" if name.startswith("SD") else "#e7d7b5")
        paint(footprint-floor, ink, outline=True)
        label = name.replace("microSD", "micro\nSD ")
        draw.multiline_text((32+across*8.5, 390-along*8.5), label, fill=ink, font=font, anchor="mm", align="center")
    draw.text((1010, 22), "RAIL SECTION", fill=blue, font=font)
    for mesh, color in ((tray, blue), (lid, amber)):
        mesh.vertices = mesh.vertices[:, [1, 2, 0]]
        paint(slice_xy_polygon(mesh, 53.55).intersection(box(32, 0, 40, 15)), color, detail=True)
    draw.text((1010, 635), "Tray", fill=blue, font=font)
    draw.text((1090, 635), "Sliding cap", fill=amber, font=font)
    draw.text((32, 730), "Outlines: push from below with lid off", fill=ink, font=font)
    draw.text((650, 730), "<-- OPEN (-X)                   CLOSE (+X) -->", fill=ink, font=font)
    image.save(root / "loading.png")
