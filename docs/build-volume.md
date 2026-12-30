# Will each part fit my build volume?

Check the two print STLs of an existing fitted box or Folio offline. Each
part gets its own placement. **A fit establishes geometric containment
only.** It says nothing about packing both parts, toolpath clearance,
process compatibility or machine qualification. No printer, slicer preset,
material, keep-out zone or other hardware setting is inferred.

## Try the FLSun Q5 outline

Use a build containing `printlint.project.placement`. The standalone module
reads a project without resuming it or touching its page, jobs or operator
observations. Start with an existing project, or make these two examples.

```sh
printlint project box135 "a box with a lid, inside 135 x 135 x 25 mm" --printer generic
printlint project box128 --from box135 --length 128 --width 128
python -m printlint.project.placement create box135 check135 --volume flsun-q5
python -m printlint.project.placement create box128 check128 --volume flsun-q5
python -m printlint.project.placement verify check128
```

The first placement command intentionally returns **1**. With 2 mm walls
and 0.30 mm clearance per side the 139 mm body fits, but the 143.6 mm lid
has a diagonal over 203 mm. Reducing the interior to 128 mm leaves a 132 mm
body and 136.6 mm lid. Both fit separately. The generic project setting
only generates the example. It supplies no geometry for either decision.

| `--volume` | Machine-space XY footprint in mm | Z range in mm |
| --- | --- | --- |
| `flsun-q5` | Literal 72-corner FLSun Q5 polygon | 0–200 |
| `disk-200` | Ideal disk centered at (0, 0), radius 100 | 0–200 |
| `offset-225` | Rectangle from (3, 3) to (228, 228) | 0–250 |

All three use zero XY inset. The Q5 coordinates and height come from
[PrusaSlicer 2.7.2, FLSun.ini](https://github.com/prusa3d/PrusaSlicer/blob/version_2.7.2/resources/profiles/FLSun.ini).
The outline describes the preset. Your physical machine may differ.
A regular 144-sided part of radius 99.96 mm fits the ideal disk but is too
wide for that polygon at any rotation. Check the actual usable area,
origin, exclusions and process in your vendor slicer before handoff.

## Check your own dimensions

Save a UTF-8 file such as `bed.json` with one explicit shape, height and
XY inset. Coordinates are relative to machine zero and may be negative.

```json
{
  "version": 1, "units": "mm", "height_mm": 250, "xy_inset_mm": 0,
  "rectangle_mm": [[3, 3], [228, 228]]
}
```

```sh
python -m printlint.project.placement create box128 here --volume-file bed.json --mode fixed
python -m printlint.project.placement create box128 shifted --volume-file bed.json --mode translate
python -m printlint.project.placement verify shifted --source box128 --json
```

Both original STLs extend outside this rectangle. For each part the
translation (+115.5, +115.5) mm works. A possible pose does **not** move
the files. Use separate plates, keep the original print orientation and
scale, and check each final position in your slicer. The default mode
`yaw` also searches rotations about Z. All modes leave Z unchanged.
Unsupported shapes, including exclusions, are rejected. See the complete
definition limits below.

Both commands accept `--json`. Exit **0** means each part fits in the
requested mode. Exit **1** means at least one part is impossible or
inconclusive, even on successful verification of such a record. Exit
**2** indicates invalid input, changed evidence or an I/O error. Read each
part's reason. If the original project recorded a failed design check,
resolve it even when both meshes fit.

## Move and verify

Keep the new folder together. It contains `placement.json`, a concise
`README.txt`, and the two unmodified binary STLs. Move it independently
of the project and bed file. Run the verification command inside it.

```sh
python -m printlint.project.placement verify .
```

Add `--source PATH` to compare with a particular
project. The standalone check cannot detect changes to a project left
elsewhere. Hashes detect changes to the record and its files, but cannot
authenticate their origin.

Reopening checks the saved definition and digests, recomputes each decision
in the saved mode and compares the complete result. Every saved fit must
also pass `fixed` after applying its full-precision transform to the original
STL vertices. A changed input, pose, decision, summary or solver revision
cannot silently update the record. Keep the original folder and use
`create` with a new sibling for a different bed, mode or design revision.
No job, readback, count or physical fit confirmation is copied or validated.
Historical jobs retain their original evidence and require their own checks.

## Python handler for project integrations

The standalone CLI calls the same handler for both actions. Use the
returned JSON-compatible dictionary for downstream views and `describe`
for the corresponding human summary.

```python
from printlint.project.placement import describe, placement

report = placement("my-check", source="box128", volume="flsun-q5", mode="yaw")
print(describe(report))
assert placement("my-check", verify=True) == report
```

Supply either `volume` or `definition` (raw JSON text or bytes, up to
16 KiB). On verification, only `directory` and the optional `source` apply.
Invalid requests raise `ValueError` or `OSError`. The handler does not write
to an existing folder. Main project CLI, MCP and page output are unchanged.

The v1 `printlint.placement` record includes these fields.

* `volume.resolved_json` is the exact canonical text. `volume.sha256`
  hashes its UTF-8 bytes. `name` is null for a custom definition.
* `solver_revision` identifies the placement algorithm independently of
  the package version. `build-volume-1` uses the solver from `6e60b48`
  with every exported STL vertex occurrence. `mode` applies to both parts. Overall `status` is
  `impossible` if any part is impossible, otherwise `inconclusive` if any
  part is unresolved, otherwise `fits`.
* `parts` maps `body` or `tray` and `lid` to the project-relative `source`,
  record-relative `file`, byte `sha256`, measured `extents_mm` and
  `print_orientation`. The value `as-exported` uses the STL axes directly,
  without the assembly's lid flip. `as_supplied` and `as_supplied_reason`
  describe the original coordinates. `status`, `reason` and `transform`
  describe the requested mode. Only `fits` has a non-null transform.
* `scope`, `compatibility`, `machine_qualification` and `next` state the
  limits and next action. `source.recorded_check_failed` flags an existing
  failure. `record_sha256` hashes the record excluding that field, encoded
  as UTF-8 with Python's `json.dumps(..., sort_keys=True, indent=2)` and
  a final LF.

## Check one mesh against a build volume

The Python geometry API checks a mesh in its supplied print orientation.
Coordinates are in mm, relative to machine zero. Use a mesh already loaded
with `printlint.geometry.load_mesh_strict`. For a project's binary STL,
`printlint.geometry.build_volume.load_print_stl(data)` preserves all
triangle vertex occurrences, even near-coincident points.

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
