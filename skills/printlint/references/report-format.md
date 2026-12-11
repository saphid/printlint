# printlint JSON report reference

Shapes produced by printlint v0.6.2. Run `printlint rules --json` for the full rule catalog; do not hard-code rule lists. Over MCP, when `tools/list` shows an `outputSchema` for a tool, its successful results also include this JSON as `structuredContent` (check, inspect, rules, profiles). `printlint_render` returns the PNG as an inline image block. Prefer `printlint render part.stl --annotate report.json` (MCP `annotate`) to mark locations from a saved check. Red markers indicate errors and yellow markers indicate warnings. Findings without a `location` have no marker. Use the report, not the marker count, for the verdict.

## `printlint check <target> --json`

```json
{
  "passed": false,
  "score": 9.09,
  "checks": {"P001": true, "P005": false, "...": true},
  "warnings": 2,
  "metrics": {"profile": {"printer": "p1s", "material": "pla", "...": "..."}, "mode": "cad", "pieces": 1},
  "findings": [
    {
      "rule": "P005", "ok": false, "severity": "error", "tier": 2,
      "message": "unsupported overhang 1412 mm^2 (worst: cantilever 1412 mm^2 @ 90 deg, loc [0.0, 0.4, 12.0])",
      "part": "blocky_primitive_owl.stl", "value": 1412.0, "limit": 100.0,
      "location": [0.0, 0.4, 12.0],
      "hint": {"worst_kind": "cantilever", "worst_angle_deg": 90.0, "max_overhang_deg": 50.0,
               "unsupported_area_mm2": 1412.0, "location": [0.0, 0.4, 12.0]}
    }
  ]
}
```

- `passed`: every error-level check passed and, with CLI `--strict` or MCP `strict: true`, no warning failed. This matches the human verdict and CLI exit status. Strict mode does not change `score`, `checks` or finding severities.
- `score`: 10 × the fraction of `checks` that passed. Use it for progress, not as a gate.
- `checks`: one boolean per rule with error-severity findings (warning-only rules, such as `P005`–`P007` under `--advisory`, are left out).
- `warnings`: count of failing `warning` findings.
- `findings[]`: every check result, passing ones included. Filter on `ok == false`.
  - `severity`: `error` (blocks) or `warning` (advisory, gated only by `--strict`). Use the finding, not the catalog maximum: G008 errors on explicit printer/nozzle mismatches but warns on inferred mismatches, missing plate printer IDs and filament family drift.
  - `tier`: `1` T1:math, `2` T2:slice, `3` T3:empirical.
  - `part`: file, or `file::object` for multi-object 3MF. `null` for whole-submission rules (S001–S003).
  - `value` / `limit`: measured value and threshold. Units depend on the rule (mm, mm², degrees, or a fraction such as P006's thin-surface share), and may differ from how the message prints them (P006 `value` 0.0133 is shown as 1.3%).
  - `location`: `[x, y, z]` in mm (model coordinates) of the worst spot, or `null`.
  - `hint`: present only on some failures. Omitted otherwise.
  - `plain` / `fix`: present on every failing finding. `plain` says in plain words what is wrong and where; `fix` says what to do. They are the text a person sees in the human report; quote them to a user instead of rewriting `message`. Omitted on passing findings.
- Rule IDs ending in `000` (for example `M000`) are load/config errors: fix the input, not the model.

### `hint` keys by rule

| Rule | Keys | Use |
|---|---|---|
| P001 (object overlap in a 3MF) | `overlap_objects`, `overlap_mm3` | Separate or union the two named objects. |
| P003 (bed contact / slender footprint) | `z_min_mm`, `translate_z_mm`, `bed_contact_mm2` (measured at the part's lowest point, so for a raised part it is the contact once seated), `min_contact_mm2`, `seated_contact_ok`, and when found `rotate_to_face_normal`, `tilt_deg`, `contact_area_mm2`, `suggested_orientation` | Move the part by `translate_z_mm` so it sits on Z=0 (`printlint orient <target> --seat -o out.stl` does this and keeps the orientation). For low contact, apply `suggested_orientation.transform` (same pose keys as `suggested_orientations[]`) or re-orient onto `rotate_to_face_normal`. |
| P005 (overhang) | `worst_kind`, `worst_angle_deg`, `max_overhang_deg`, `unsupported_area_mm2`, `location` | Chamfer/fillet to at most `max_overhang_deg`, shorten the cantilever, or re-orient. |
| P006 (thin wall) | `min_thickness_mm`, `required_mm`, `deficit_mm`, `location` | Raise thin walls to `required_mm`, starting at `location` (may be `null`). `deficit_mm` is only the gap at the thinnest point; the rule passes when the thin share of the surface (`value`) is at most `0.02`. |
| P009 (bodies too close) | `bodies`, `gap_mm`, `min_clearance_mm`, `widen_by_mm` | Widen the gap between the two named bodies by `widen_by_mm`, or join them. |
| A001 (assembly overlap) | `overlap_instances`, `overlap_mm3` | Add clearance between the two named instances. |
| G010 (mixed materials) | `object_materials`, `support_only_materials`, `incompatible_pairs`, `usage_unknown` | Print the part in one material family; keep a second material for support interfaces only. `usage_unknown` means the slicer did not say which filament is support-only, so the finding passes as advice. |
| G011 (flush waste) | `flush_g`, `prime_tower_g`, `model_g`, `waste_ratio`, `tool_changes`, `tool_changes_per_layer` | Cut colour changes per layer (orient colour boundaries horizontally), flush into infill, or split colours into parts. |
| G012 (bed type) | `bed_type`, `bed_temp_c`, `expected_bed_temp_c`, `unrated_materials`, `release_agent` | Change plate or fix the bed temperature. `release_agent` alone is advice (the finding passes): apply it before printing. |
| G013 (brim missing) | `reasons`, `height_mm`, `base_min_width_mm`, `base_max_length_mm`, `brim_type` | Enable a brim for the object at `location`. |

## `printlint inspect <target> --json`

Mesh targets (`kind: "mesh"`): top-level `profile`, `mode`, `pieces`, `est_total_mass_g`, `mass_source`, `parts[]`, `kind`. Each `parts[]` entry includes `file`, `extents_mm`, `z_min_mm`, `volume_mm3`, `surface_area_mm2`, `est_mass_g`, `on_bed`, `bed_contact_mm2`, `bed_contact_ratio`, `seated_bed_contact_mm2`, `seated_bed_contact_ratio`, `triangles`, `watertight`, `manifold`, `unsupported_overhang_mm2`, `bridged_area_mm2`, `floating_islands`, and usually `suggested_orientations`.

`z_min_mm` is the file's lowest Z. Positive means above the bed. `on_bed` uses the same height tolerance as P003, not a minimum-area test. `bed_contact_mm2` and `bed_contact_ratio` describe the saved position. The `seated_` fields estimate contact after translating the whole file to Z=0 without rotating it. Inspection does not move the model.

`suggested_orientations[]` (single-body parts and touching multicolor composites up to 50k triangles):

```json
{"normal": [0.0, 0.0, 1.0], "tilt_from_current_deg": 180.0, "bed_contact_mm2": 400.0,
 "unsupported_overhang_mm2": 0.0, "improves_current": true,
 "transform": [[1.0, 0.0, 0.0, 0.0], [0.0, -1.0, 0.0, 0.0], [0.0, 0.0, -1.0, 25.0], [0.0, 0.0, 0.0, 1.0]],
 "rotation_matrix": [[1.0, 0.0, 0.0], [0.0, -1.0, 0.0], [0.0, 0.0, -1.0]],
 "quaternion_wxyz": [0.0, 1.0, 0.0, 0.0], "euler_xyz_deg": [180.0, 0.0, 0.0], "translation_mm": [0.0, 0.0, 25.0]}
```

`normal` is the current-model face normal to place down on the bed. Re-export in that orientation only when `improves_current` is `true`.

- `transform`: row-major 4x4 matrix for the current model's coordinates. It rotates `normal` onto -Z, then translates the part so it sits on Z=0 with its XY bounding-box centre unchanged (trimesh: `mesh.apply_transform(transform)`).
- `rotation_matrix`, `quaternion_wxyz`: the same rotation without the translation.
- `euler_xyz_deg`: static-frame (extrinsic) rotations about X, then Y, then Z, so R = Rz·Ry·Rx (trimesh `"sxyz"`, SciPy `"xyz"`; build123d `Rotation(*euler_xyz_deg, ordering=Extrinsic.XYZ)`). Apply the rotation first, then `translation_mm`.
- `printlint orient <file> -o out.stl` writes the re-oriented mesh for you (`.stl`, `.obj`, `.ply` or `.3mf`; `.3mf` keeps each object and its name; `--index N` picks a lower-ranked suggestion).
- `--seat` (MCP `seat: true`) translates the whole file only along Z and preserves XY and rotation. Without it, the top-ranked candidate may be the current pose. Recheck the output; neither command guarantees a pass.

G-code targets (`kind: "gcode"`): `gcode` includes `source`, `layer_count`, `plate_count`, `extents_mm`, `filament_g`, `print_time_s`, `support_fraction`, `min_layer_time_s`, `tool_changes`, `arc_moves`, `linear_moves`, `object_names`, `bed_type`, `flush_g`, `prime_tower_g`, `brim_present`, plus slicer metadata (`printer_model`, `nozzle_diameter_mm`, `bed_temp_c`, `filaments`). Each `filaments[]` entry from a Bambu `.gcode.3mf` includes `used_for_object` and `used_for_support`. `--plate N` (MCP `plate`) limits a multi-plate `.gcode.3mf` to plate N.

## Exit codes (CLI)

| Code | Meaning |
|---|---|
| `0` | Passed (with `--strict`: also no failing warnings) |
| `1` | Lint failure or incomplete inspection (see `load_errors` in inspection JSON) |
| `2` | Bad arguments, unreadable brief, bad `--bed`, or other config error |
