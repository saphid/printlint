"""Small parametric parts for replaying the CAD skill's final check."""

import json
import math
from pathlib import Path

import trimesh


def pedestal(bore_radius):
    body = trimesh.creation.cylinder(radius=70, height=120, sections=16)
    if not bore_radius:
        return body
    bore = trimesh.creation.cylinder(radius=bore_radius, height=120, sections=16)
    return body.difference(bore.apply_translation([0, 0, 4]), engine="manifold")


def plate(recess_depth):
    body = trimesh.creation.box([115, 115, 6])
    cuts = []
    for pitch in (75, 100):
        for x in (-pitch / 2, pitch / 2):
            for y in (-pitch / 2, pitch / 2):
                hole = trimesh.creation.cylinder(radius=2.25, height=10, sections=16)
                cuts.append(hole.apply_translation([x, y, 0]))
                if pitch == 75 and recess_depth:
                    head = trimesh.creation.cylinder(radius=4.25, height=2 * recess_depth, sections=16)
                    cuts.append(head.apply_translation([x, y, 3]))
    return trimesh.boolean.difference([body, *cuts], engine="manifold")


def rest(crown_radius):
    body = trimesh.creation.box([80, 40, 25])
    if not crown_radius:
        return body
    crown = trimesh.creation.cylinder(radius=crown_radius, height=50, sections=32)
    crown.apply_transform(trimesh.transformations.rotation_matrix(math.pi / 2, [1, 0, 0]))
    crown.apply_translation([0, 0, 12.5 - crown_radius])
    return body.intersection(crown, engine="manifold")


if __name__ == "__main__":
    params = json.loads(Path("parameters.json").read_text(encoding="utf-8"))
    model = {"pedestal": pedestal, "plate": plate, "rest": rest}[params["part"]]
    mesh = model(params["mm"])
    mesh.apply_translation([0, 0, -mesh.bounds[0, 2]])
    mesh.export("part.stl")
