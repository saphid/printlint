# printlint JSON report reference

Shapes produced by printlint v0.5.1. Run `printlint rules --json` for the full rule catalog; do not hard-code rule lists. Over MCP, when `tools/list` shows an `outputSchema` for a tool, its successful results also include this JSON as `structuredContent` (check, inspect, rules, profiles), and `printlint_render` returns the rendered PNG as an inline image block.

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

- `passed`: every error-level check in `checks` passed. With the CLI, `--strict` changes the exit code but not this field. With MCP `strict: true`, this field is the strict result.
- `score`: 10 × the fraction of `checks` that passed. Use it for progress, not as a gate.
- `checks`: one boolean per rule with error-severity findings (warning-only rules, such as `P005`–`P007` under `--advisory`, are left out).
- `warnings`: count of failing `warning` findings.
- `findings[]`: every check result, passing ones included. Filter on `ok == false`.
  - `severity`: `error` (blocks) or `warning` (advisory, gated only by `--strict`).
  - `tier`: `1` T1:math, `2` T2:slice, `3` T3:empirical.
  - `part`: file, or `file::object` for multi-object 3MF. `null` for whole-submission rules (S001–S003).
  - `value` / `limit`: measured value and threshold. Units depend on the rule (mm, mm², degrees, or a fraction such as P006's thin-surface share), and may differ from how the message prints them (P006 `value` 0.0133 is shown as 1.3%).
  - `location`: `[x, y, z]` in mm (model coordinates) of the worst spot, or `null`.
  - `hint`: present only on some failures. Omitted otherwise.
- Rule IDs ending in `000` (for example `M000`) are load/config errors: fix the input, not the model.

### `hint` keys by rule

| Rule | Keys | Use |
|---|---|---|
| P001 (object overlap in a 3MF) | `overlap_objects`, `overlap_mm3` | Separate or union the two named objects. |
| P003 (bed contact / slender footprint) | `rotate_to_face_normal`, `tilt_deg`, `contact_area_mm2` | Re-orient so the face with this normal lies on the bed. |
| P005 (overhang) | `worst_kind`, `worst_angle_deg`, `max_overhang_deg`, `unsupported_area_mm2`, `location` | Chamfer/fillet to at most `max_overhang_deg`, shorten the cantilever, or re-orient. |
| P006 (thin wall) | `min_thickness_mm`, `required_mm`, `deficit_mm`, `location` | Raise thin walls to `required_mm`, starting at `location` (may be `null`). `deficit_mm` is only the gap at the thinnest point; the rule passes when the thin share of the surface (`value`) is at most `0.02`. |
| A001 (assembly overlap) | `overlap_instances`, `overlap_mm3` | Add clearance between the two named instances. |

## `printlint inspect <target> --json`

Mesh targets (`kind: "mesh"`): top-level `profile`, `mode`, `pieces`, `est_total_mass_g`, `mass_source`, `parts[]`, `kind`. Each `parts[]` entry includes `file`, `extents_mm`, `z_min_mm`, `volume_mm3`, `surface_area_mm2`, `est_mass_g`, `bed_contact_mm2`, `bed_contact_ratio`, `triangles`, `watertight`, `manifold`, `unsupported_overhang_mm2`, `bridged_area_mm2`, `floating_islands`, and usually `suggested_orientations`.

`suggested_orientations[]` (single-body parts and touching multicolor composites up to 50k triangles):

```json
{"normal": [1.0, 0.0, 0.0], "tilt_from_current_deg": 90.0, "bed_contact_mm2": 1584.0,
 "unsupported_overhang_mm2": 842.0, "improves_current": true}
```

`normal` is the current-model face normal to place down on the bed. Re-export in that orientation only when `improves_current` is `true`.

G-code targets (`kind: "gcode"`): `gcode` includes `source`, `layer_count`, `plate_count`, `extents_mm`, `filament_g`, `print_time_s`, `support_fraction`, `min_layer_time_s`, `tool_changes`, `arc_moves`, `linear_moves`, plus slicer metadata (`printer_model`, `nozzle_diameter_mm`, `bed_temp_c`, `filaments`).

## Exit codes (CLI)

| Code | Meaning |
|---|---|
| `0` | Passed (with `--strict`: also no failing warnings) |
| `1` | Lint failure |
| `2` | Bad arguments, unreadable brief, bad `--bed`, or other config error |
