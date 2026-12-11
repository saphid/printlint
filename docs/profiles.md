# Printer, nozzle and slicer profiles

printlint's checks depend on the printer, the nozzle and the filament. This page lists every threshold that depends on them, how printlint chooses each value, and which slicer exports `--profile` can read.

## Thresholds and where they come from

| Threshold | Used by | Default (0.4 mm nozzle, PLA) | Derived from | Override |
|---|---|---|---|---|
| Nozzle diameter | everything below; `G008` drift | 0.4 mm | printer / variant | `--nozzle`, `--variant`, `nozzle_mm` |
| Line width | mass estimate (`wall_mm`), minimum wall | 0.42 mm | 1.05 x nozzle | `--line-width`, `line_width_mm` |
| Minimum wall | `P006` thin walls | 1.2 mm | 3 x nozzle, at least 2 x line width | `--min-wall`, `min_wall_mm` |
| Minimum feature | `P006` floor (a wall limit never goes below it) and its message | 0.4 mm | 1 x nozzle | `--min-feature`, `min_feature_mm` |
| Layer height | first-layer zone for `P003`/`P005`/`P007`/orient, G-code layer window, `--slicer` | 0.2 mm | printer default (0.5 x nozzle for a named variant) | `--layer-height`, `layer_height_mm` |
| Layer height range | rejects an impossible layer height (exit `2`) | 0.06..0.32 mm | 15%..80% of nozzle | `layer_height_range_mm` (profile only) |
| Overhang angle | `P005`, `P003` re-orientation, `orient`, `inspect` | 50 deg from vertical | the material's limit, capped by the printer's `max_overhang_deg` | `--max-overhang`, `max_overhang_deg` |
| Bridge length | `P005` bridge exemption | 20 mm | material | `max_bridge_mm` |
| Clearance | `P009` body clearance | 0.20 mm | material | `min_clearance_mm` |
| Build volume | `P002` bed fit, `G001` bounds | 256 x 256 x 256 mm | printer | `--bed`, `bed_mm`, `bed_margin_mm` |

Thresholds that are fixed and do not depend on the profile: `P003` bed contact (50 mm² or 40% of the footprint), `P005` allowed unsupported area (`max_overhang_mm2`, 100 mm², brief only), `P006` thin-surface fraction (2%), `P007` island size (1 mm²), and the `P008` neck and clip sizes (3.5 mm necks, 0.8..2.65 mm clips, length/width 8). The `P008` sizes are tuned on real parts; they do not scale with the nozzle.

`printlint profiles --printer p1s --variant 0.6` (or `--profile FILE`) prints the resolved values. The JSON form, and every `check`/`inspect` report under `metrics.profile`, includes `threshold_sources` (`explicit`, `variant NAME`, `printer`, `material` or `derived`) and any `notes`.

### Changes from v0.6.1

- With a 0.4 mm nozzle, every default is unchanged.
- The minimum wall is now 3 x nozzle, not `max(1.2, 2 x line width)`. On a 0.6 mm nozzle it rises from 1.26 mm to 1.8 mm. On a 0.2 mm nozzle it falls from 1.2 mm to 0.6 mm.
- A brief without `min_wall_mm` now uses the nozzle-derived wall. Before, it always used 1.2 mm. A brief that sets `min_wall_mm` keeps its value.
- Nozzle, layer height, line width and the other thresholds are now checked. They must be finite numbers in range; anything else is a config error (exit `2`). A layer height you set that is outside the nozzle's range is also an error. The built-in default layer of 0.2 mm is instead clamped into the range, for example to 0.16 mm on a 0.2 mm nozzle, and the profile notes it.

## Precedence

Highest first:

1. Explicit flags and arguments (`--nozzle`, `--variant`, `--layer-height`, `--line-width`, `--min-wall`, `--min-feature`, `--max-overhang`, `--bed`; the same names in MCP and the Python API).
2. Brief keys (`nozzle_mm`, `variant`, `layer_height_mm`, `line_width_mm`, `min_wall_mm`, `min_feature_mm`, `max_overhang_deg`, ...).
3. The profile file's `[process]` section (`variant`, `nozzle_mm`, `layer_height_mm`, `layer_height_range_mm`, `line_width_mm`, `min_wall_mm`, `min_feature_mm`, `max_overhang_deg`, `max_bridge_mm`, `min_clearance_mm`, `wall_loops`, `infill`). Exception kept from earlier versions: `[process] wall_loops` wins over a brief's `wall_loops`.
4. The selected variant, then the printer: built-in, or the profile file's `[printer]` section.
5. Values derived from the nozzle, and material values.

Rules that follow from this:

- **Nozzle-tied values follow the nozzle.** A variant's or printer's line width, layer range, minimum wall and minimum feature apply only while the effective nozzle is the one they were set for. If an explicit `--nozzle` differs, they are derived again from the new nozzle, and a note says so. The printer's overhang capability is not tied to the nozzle.
- **The printer's overhang capability is a cap.** The overhang limit is the smaller of the material's limit and the printer's `max_overhang_deg`. A printer with strong part cooling never loosens a material's limit; use `--max-overhang` for that.
- **`[printer]` and `[material]` apply only when you do not name a printer or material.** If you give `--printer`, or use a brief (a brief always names a printer), the file's `[printer]` section is ignored. Its `[process]` section still applies, and the profile's `notes` say what was ignored. The same applies to `--material` and `[material]`.

## Named nozzle/toolhead variants

Every built-in printer has stock variants named by nozzle size: `0.2`, `0.4`, `0.6` and `0.8`, plus `0.25`, `0.3` and `0.5` on the `mk4`. A variant sets the nozzle and a default layer height of half the nozzle. `--variant 0.4` is the same as the default. A TOML profile can add its own variants or replace a stock one:

```toml
[printer]
base = "voron24_350"

[printer.variants."revo-0.25"]
nozzle_mm = 0.25
layer_height_mm = 0.1
min_feature_mm = 0.2          # e.g. a slicer that prints sub-nozzle features (Arachne)

[printer.variants."cht-0.6"]
nozzle_mm = 0.6
line_width_mm = 0.68
layer_height_range_mm = [0.12, 0.42]
min_wall_mm = 1.6
max_overhang_deg = 44
```

Select one with `--variant revo-0.25` (CLI), `variant` (MCP, brief), or `[process] variant = "revo-0.25"`.

## Importing slicer settings

`--profile` (and MCP `profile`) accepts these files in addition to printlint `.toml`. printlint reads them offline with the standard library, with size limits: 4 MiB per file, 32 files per folder, and 10,000 entries per `.3mf`. It never runs a slicer and never fetches presets.

| Source | How to get it | Status |
|---|---|---|
| PrusaSlicer config `.ini` | *File > Export > Export Config* | Supported. Complete settings. |
| PrusaSlicer config bundle `.ini` | *File > Export > Export Config Bundle* | Supported. Uses the presets named in `[presets]`, or the only preset of each kind. `inherits` between presets in the same bundle are followed. |
| PrusaSlicer project `.3mf` | *File > Save Project* | Supported (`Metadata/Slic3r_PE.config`). Complete settings. |
| Bambu Studio / OrcaSlicer project `.3mf` or sliced `.gcode.3mf` | *File > Save Project*, or the sliced export | Supported (`Metadata/project_settings.config`). Complete settings, so this is the best source for Bambu and Orca users. |
| An extracted `project_settings.config` | unzip the `.3mf` | Supported. |
| OrcaSlicer / Bambu Studio user preset `.json` | the slicer's `user/<id>/machine`, `process` and `filament` folders | Supported, but partial. Pass one file, or a folder with at most one preset of each kind. |
| Zipped preset bundles (`.orca_printer`, `.bbscfg`, `.bbsflmt`) | *Export preset bundle* | Not read directly. Unzip the bundle and pass the folder. |
| Slicer system presets (anything named in `inherits` that is not in the file) | installed with the slicer | Not supported. printlint cannot read them offline. |
| Config comments at the end of a plain `.gcode` | | Not supported as a profile. `check` still reads them for `G008` drift. |
| Cura, Simplify3D, IdeaMaker, slicer cloud or live APIs | | Not supported. |

**Why user preset `.json` files are partial:** Bambu Studio and OrcaSlicer save a user preset as only the settings you changed, plus `inherits` (the system preset it is based on). Settings that are not in the file fall back to printlint's defaults for the matching built-in printer. Each preset that inherits adds a note to the profile. For complete settings, save a project `.3mf` and pass that instead.

Settings that printlint reads (the first key found wins):

| printlint | PrusaSlicer | OrcaSlicer / Bambu Studio |
|---|---|---|
| printer base (`p1s`, `mk4`, ...) | `printer_model`, `printer_settings_id`, printer preset name | `printer_model`, `printer_settings_id`, machine preset `name` / `inherits` |
| `nozzle_mm` | `nozzle_diameter` (first extruder) | `nozzle_diameter` (or `0.6 nozzle` in the preset name) |
| `bed_mm` | `bed_shape` extents + `max_print_height` | `printable_area` extents + `printable_height` |
| `exclusion_zones_mm` | | `bed_exclude_area` (bounding box) |
| `layer_height_range_mm` | `min_layer_height`, `max_layer_height` | `min_layer_height`, `max_layer_height` |
| `line_width_mm` | `perimeter_extrusion_width`, then `extrusion_width` (`%` = of nozzle) | `inner_wall_line_width`, then `line_width` (`%` = of nozzle) |
| printer `max_overhang_deg` | 90 - `support_material_threshold` | 90 - `support_threshold_angle` |
| `layer_height_mm` | `layer_height` | `layer_height` |
| `wall_loops` | `perimeters` | `wall_loops` |
| `infill` | `fill_density` | `sparse_infill_density` |
| material base | `filament_type` (`PLA`, `PETG`, `ASA`, `ABS`, `TPU`; silk from the preset name) | `filament_type` (first filament) |
| `density_g_cm3` | `filament_density` | `filament_density` |

Notes on the mapping:

- **Support angles.** Slicers measure the support threshold from the horizontal; printlint measures overhangs from the vertical, so it uses 90 minus the threshold. That value is a cap, so a lenient slicer threshold never loosens the material limit. A threshold of 0 (auto) is ignored.
- **Unknown printer models.** A model with no built-in profile uses `generic` as the base, with the bed from the file.
- **Unknown filaments.** Filament types with no built-in material (PA, PC and others) keep the default material, and a note says so.
- **Malformed files.** Values that are not numbers, non-finite numbers, malformed bed shapes, circular `inherits`, and bundles with several presets of one kind and no selection are all config errors (exit `2`).
