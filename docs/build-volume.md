# Check one mesh against a build volume

The Python geometry API checks a mesh in its supplied print orientation.
Coordinates are in mm, relative to machine zero. Use a mesh already loaded
with `printlint.geometry.load_mesh_strict`.

```python
from printlint.geometry.build_volume import BuildVolume

bed = BuildVolume("""{
    "version": 1, "units": "mm", "height_mm": 200, "xy_inset_mm": 0,
    "disk": {"center_mm": [0, 0], "radius_mm": 100}
}""")
result = bed.place(mesh, mode="translate")
print(result.status, result.reason)
if result.transform is not None:
    placed_vertices = result.transform.apply(mesh.vertices)
```

Specify exactly one footprint. A disk is circular. Alternatively, use
`"rectangle_mm": [[3, 3], [228, 228]]` for lower and upper XY corners or
`"polygon_mm": [[-10, 0], [20, 0], [20, 15], [-10, 12]]` for a strictly
convex boundary in either direction. Omit the repeated closing vertex.
The nonnegative inset moves each edge inward perpendicularly or reduces the
disk radius. The footprint must retain a verifiable interior. The same
footprint applies from Z = 0 through `height_mm`, including both limits.

* `fixed` checks the original machine coordinates.
* `translate` allows XY translation.
* `yaw` also searches rotations about Z in 5° steps. A disk needs only translation.

`fits` includes a transform verified against every vertex, including intermediate
heights. Rotate counterclockwise by `yaw_deg` about (0, 0), then add the XY
pair `translation_mm`. The original mesh and all Z values stay unchanged.
`impossible` gives a reason for the requested mode. `inconclusive` means
the bounded search or numerical checks could not decide. Try a specific
placement with `fixed`. Each result covers only one part's containment.

Pass at most 16 KiB of UTF-8 JSON with all fields shown. Duplicate fields,
unknown fields, exclusions and invalid inputs raise `ValueError`. Measurements
must round-trip through binary64 JSON. Coordinate magnitudes and dimensions
are limited to 1,000,000 mm, including the vertices after placement. If the
search finds only out-of-range placements, it returns `inconclusive`.
Polygons take 3–128 corners. Save `bed.to_json()`
and its UTF-8 SHA-256 hex digest `bed.sha256`. Rectangles normalize to
counterclockwise polygons starting at the lexicographically smallest corner.
Reconstruct with `BuildVolume(saved_json)`.

The mesh limit is 500,000 triangles and three times that many vertices, or
the active face cap if lower. Search uses up to 256 projected hull points,
64 enclosing-circle updates or up to 72 angles with three full candidate
checks. Near contact, the solver checks exact binary64 values for up to
2,048 boundary pairs per placement. Uncertain oblique contacts do not pass.
