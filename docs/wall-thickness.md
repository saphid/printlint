# Finding a small thin wall with P006

Run `printlint check part.stl --details` for the location of a warning and the
endpoints of a measured segment. Use `printlint check part.stl --json` for
numerical evidence. Coordinates are millimetres in the mesh as checked.
Find that segment in CAD and inspect the sliced paths there before changing
the design.

## Why there can be two P006 findings

The original check casts 1,200 seeded rays from points sampled by surface
area. More than 2% below the profile minimum fails the area check in CAD
mode. A small rib on a large plate can fall below 2% or receive no rays at
all. Adding more material elsewhere can therefore hide the rib.

P006 also probes individual triangles and checks nearby thicknesses. These
measurements carry no area weight. The original `value` and `limit` remain
the thin fraction and 0.02. The following cases use the default 0.4 mm
nozzle, 0.42 mm nominal line width and 1.2 mm profile minimum.

| Evidence | Result |
| --- | --- |
| More than 2% thin area samples | Existing P006 error, or a warning with `--advisory`. Local evidence goes on this finding. |
| Area passes and all five local measurements are below 0.84 mm | Additional P006 warning. The area result and score stay unchanged. |
| Area passes and a confirmed patch falls below 1.2 mm but reaches 0.84 mm | Measurement on the passing finding in JSON. |
| No valid area measurements | P006 reports the wall as unmeasured. |

The warning threshold is the smaller of the configured minimum and two
nominal line widths. This uses the two-line allowance in the profile's
wall calculation as a conservative reason to review a small feature.
Slicers can vary line widths. A warning does not predict whether a path
will print or how much load it will carry. As with other warnings,
`--strict` makes it count against the overall verdict.

## Reproduce the area effect

Use a 3 mm plate and keep the same 4 mm long, 4 mm tall rib at its centre.
Run this in a new directory with Printlint installed.

```python
import manifold3d as md
from printlint import check
from printlint.geometry import manifold_to_trimesh

for width in (0.6, 1.6):
    rib = md.Manifold.cube((width, 4, 4)).translate((-width / 2, -2, 3))
    for size in (12, 30, 60, 120, 200):
        plate = md.Manifold.cube((size, size, 3)).translate((-size / 2, -size / 2, 0))
        path = f"rib-{size}-{width}.stl"
        manifold_to_trimesh(plate + rib).export(path)
        walls = [f for f in check(path).findings if f.rule == "P006"]
        print(path, walls[0].value, [(f.severity, f.location) for f in walls if not f.ok])
```

In one run the 0.6 mm rib accounted for 92 thin rays on a 12 mm plate
and one on a 120 mm plate. Both had a local measurement of 0.6 mm.
The 1.6 mm control had no P006 problems. Counts can vary with triangulation.

## Reading the evidence

Look for `hint.local_wall` on P006 findings. If a patch was measured,
`min_thickness_mm` and `max_thickness_mm` span five measurements.
`location` and `opposite_location` are the ends of the shortest of those
segments. `radius_mm` is the offset of the four neighbors from the central
probe. The new warning also exposes the usual `required_mm`, `deficit_mm`
and `location` in its hint. A failing area check keeps its own minimum and
location, which may differ from the local ones.

In Python, `printlint.geometry.analyze_wall_thickness(mesh, min_wall_mm)`
keeps the original area fields, including `samples`. Read `local_patch`,
`local_faces` and `local_limited` separately. A missing patch cannot
establish a lower bound on the whole model.

## What the probes can miss

- A probe starts 0.001 mm inside a triangle at its centre. Its first hit must
  face it within about 18° of parallel and share no vertex with the start
  triangle. At four offsets of one quarter of the measured thickness
  (at least 0.001 mm), probes
  from the middle of the wall must find two opposing surfaces. All five
  widths must be more than 0.001 mm below the minimum. These tests reject
  many edge hits and gaps between separate solids. They can also miss
  short, sharply curved, tapered or very thin features.
- Up to 4,096 triangle centres are tested per target. For larger meshes
  the search spreads probes across face order and includes small and large
  triangles. It checks up to 64 candidate patches, starting with the
  shortest rays. It reports one patch, choosing the smallest upper reading
  across the five samples. Other features may need separate inspection.
- The local search allows 64 million potential face comparisons for centres,
  32 million for their neighbors and 262,144 ray/triangle candidate pairs.
  Both searches process at most 32,768 pairs in a batch. The spatial index
  grows with face count. `faces_sampled`, `total_faces` and `budget_limited`
  describe coverage. An exhausted budget can leave only coverage information.
- Distances follow mesh normals. Faceting and coordinate rounding affect
  them, particularly around holes and near a threshold. Reported decimals
  describe the mesh sample and provide no tolerance guarantee for a print.
