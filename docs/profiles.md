# Printer, nozzle and slicer profiles

printlint's checks depend on the printer, the nozzle and the filament. This page lists every threshold that depends on them, how printlint chooses each value, and which slicer exports `--profile` can read.

## Thresholds and where they come from

| Threshold | Used by | Default (0.4 mm nozzle, PLA) | Derived from | Override |
|---|---|---|---|---|
| Nozzle diameter | everything below; `G008` drift | 0.4 mm | printer / variant | `--nozzle`, `--variant`, `nozzle_mm` |
| Line width | mass estimate (`wall_mm`), minimum wall | 0.42 mm | 1.05 x nozzle | `--line-width`, `line_width_mm` |
| Minimum wall | `P006` thin walls | 1.2 mm | 3 x nozzle, at least 2 x line width | `--min-wall`, `min_wall_mm` |
| Minimum feature | `P006` message. Also a floor under the wall limit, but only when you set it (flag, brief, profile or variant) | 0.4 mm | 1 x nozzle | `--min-feature`, `min_feature_mm` |
| Layer height | first-layer zone for `P003`/`P005`/`P007`/orient, G-code layer window, `--slicer` | 0.2 mm | printer default (0.5 x nozzle for a named variant) | `--layer-height`, `layer_height_mm` |
| Layer height range | rejects an impossible layer height (exit `2`) | 0.06..0.32 mm | 15%..80% of nozzle | `layer_height_range_mm` (profile only). A slicer import widens it to include the slicer's own layer height, for the slicer's nozzle only |
| Overhang angle | `P005`, `P003` re-orientation, `orient`, `inspect` | 50 deg from vertical | the material's limit, capped by the printer's `max_overhang_deg` | `--max-overhang`, `max_overhang_deg` |
| Bridge length | `P005` bridge exemption | 20 mm | material | `max_bridge_mm` |
| Clearance | `P009` body clearance | 0.20 mm | material | `min_clearance_mm` |
| Build volume | `P002` bed fit, `G001` bounds | 256 x 256 x 256 mm | printer | `--bed`, `bed_mm`, `bed_margin_mm` |

Thresholds that are fixed and do not depend on the profile: `P003` bed contact (50 mm² or 40% of the footprint), `P005` allowed unsupported area (`max_overhang_mm2`, 100 mm², brief only), `P006` thin-surface fraction (2%), `P007` island size (1 mm²), and the `P008` neck and clip sizes (3.5 mm necks, 0.8..2.65 mm clips, length/width 8). The `P008` sizes are tuned on real parts; they do not scale with the nozzle.

`printlint profiles --printer p1s --variant 0.6` (or `--profile FILE`) prints the resolved values. The JSON form, and every `check`/`inspect` report under `metrics.profile`, includes `threshold_sources` (`explicit`, `variant NAME`, `printer`, `material` or `derived`) and any `notes`. `effective_min_wall_mm` is the limit `P006` really uses: `min_wall_mm`, or `min_feature_mm` if that is larger and was set by you.

### Changes from v0.6.1

- With a 0.4 mm nozzle, every default is unchanged.
- The minimum wall is now 3 x nozzle, not `max(1.2, 2 x line width)`. On a 0.6 mm nozzle it rises from 1.26 mm to 1.8 mm. On a 0.2 mm nozzle it falls from 1.2 mm to 0.6 mm.
- A brief without `min_wall_mm` now uses the nozzle-derived wall. Before, it always used 1.2 mm. A brief, flag or profile that sets `min_wall_mm` keeps its value, even below the nozzle size (for example 0.3 mm on a 0.4 mm nozzle). Only a minimum feature that you set raises it.
- Nozzle, layer height, line width and the other thresholds are now checked. They must be finite numbers in range; anything else is a config error (exit `2`). A layer height you set that is outside the nozzle's range is also an error. The built-in default layer of 0.2 mm is instead clamped into the range, for example to 0.16 mm on a 0.2 mm nozzle, and the profile notes it.

## Precedence

Highest first:

1. Explicit flags and arguments (`--nozzle`, `--variant`, `--layer-height`, `--line-width`, `--min-wall`, `--min-feature`, `--max-overhang`, `--bed`; the same names in MCP and the Python API).
2. Brief keys (`nozzle_mm`, `variant`, `layer_height_mm`, `line_width_mm`, `min_wall_mm`, `min_feature_mm`, `max_overhang_deg`, ...).
3. The profile file's `[process]` section (`variant`, `nozzle_mm`, `layer_height_mm`, `layer_height_range_mm`, `line_width_mm`, `min_wall_mm`, `min_feature_mm`, `max_overhang_deg`, `max_bridge_mm`, `min_clearance_mm`, `wall_loops`, `infill`). Exception kept from earlier versions: `[process] wall_loops` wins over a brief's `wall_loops`.
4. The selected variant, then the printer: built-in, or the profile file's `[printer]` section.
5. Values derived from the nozzle, and material values.

Rules that follow from this:

- **The nozzle comes from the highest level that sets a nozzle or a variant.** A variant sets the nozzle. At the same level, a nozzle wins over a variant. A variant beats a nozzle from a lower level. Examples:
  - `--variant 0.6` with a brief or `[process]` that says `nozzle_mm = 0.4` gives a 0.6 mm nozzle.
  - `--nozzle 0.4` with any variant gives a 0.4 mm nozzle.
  - A brief's `variant = "0.6"` beats the profile file's `[process] nozzle_mm`, but not `--nozzle`.

  When a variant beats a lower-level nozzle like this, it also replaces that level's layer height and the file's `[process] layer_height_range_mm`. You never get a 0.6 mm nozzle with the layer height of a 0.4 mm profile. A note names each value that was replaced. A layer height set at the same level as the variant, or higher, still wins.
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
| PrusaSlicer config bundle `.ini` | *File > Export > Export Config Bundle* | Supported. Uses the presets named in `[presets]`, or the only preset of each kind. `inherits` between presets in the same bundle are followed. A bundle holds only user presets. If `[presets]` selects a printer or filament that is not in the bundle (a system preset), the import fails (exit `2`) and tells you to use *Export Config*. printlint never uses a different preset instead. A missing print preset gets a note, and printlint defaults are used for it. |
| PrusaSlicer project `.3mf` | *File > Save Project* | Supported (`Metadata/Slic3r_PE.config`). Complete settings. |
| Bambu Studio / OrcaSlicer project `.3mf` or sliced `.gcode.3mf` | *File > Save Project*, or the sliced export | Supported (`Metadata/project_settings.config`). Complete settings, so this is the best source for Bambu and Orca users. |
| An extracted `project_settings.config` | unzip the `.3mf` | Supported. |
| OrcaSlicer / Bambu Studio user preset `.json` | the slicer's `user/<id>/machine`, `process` and `filament` folders | Supported, but partial. Pass one file, or a folder with at most one preset of each kind. The kind comes from `type`, else from `printer_settings_id` / `filament_settings_id` / `print_settings_id`, else from the settings in the file. A file whose kind cannot be told is skipped, with a note. |
| Zipped preset bundles (`.orca_printer`, `.bbscfg`, `.bbsflmt`) | *Export preset bundle* | Not read directly. Unzip the bundle and pass the folder. |
| Slicer system presets (anything named in `inherits` that is not in the file) | installed with the slicer | Not supported. printlint cannot read them offline. |
| Config comments at the end of a plain `.gcode` | | Not supported as a profile. `check` still reads them for `G008` drift. |
| Cura, Simplify3D, IdeaMaker, slicer cloud or live APIs | | Not supported. |

**Why user preset `.json` files are partial:** Bambu Studio and OrcaSlicer save a user preset as only the settings you changed, plus `inherits` (the system preset it is based on). Settings that are not in the file fall back to printlint's defaults: those of the built-in printer that matches the model exactly, or `generic`. Each preset that inherits adds a note to the profile. For complete settings, save a project `.3mf` and pass that instead.

Settings that printlint reads (the first key found wins):

| printlint | PrusaSlicer | OrcaSlicer / Bambu Studio |
|---|---|---|
| printer base (`p1s`, `mk4`, ...) | `printer_model`, `printer_settings_id`, printer preset name | `printer_model`, `printer_settings_id`, machine preset `name` / `inherits` |
| `nozzle_mm` | `nozzle_diameter` (first extruder) | `nozzle_diameter` (or `0.6 nozzle` in the preset name) |
| `bed_mm` | `bed_shape` extents + `max_print_height` | `printable_area` extents + `printable_height` |
| `exclusion_zones_mm` | | `bed_exclude_area`, converted exactly to boxes (see below) |
| `layer_height_range_mm` | not imported (see below) | not imported (see below) |
| `line_width_mm` | `perimeter_extrusion_width`; if 0, `extrusion_width`; if also 0, automatic 1.125 x nozzle. `%` = of the **layer height** | `inner_wall_line_width`; if 0, `line_width`; if also 0, derived. `%` = of the **nozzle** |
| printer `max_overhang_deg` | 90 - `support_material_threshold` | 90 - `support_threshold_angle` |
| `layer_height_mm` | `layer_height` | `layer_height` |
| `wall_loops` | `perimeters` | `wall_loops` |
| `infill` | `fill_density` | `sparse_infill_density` |
| material base | `filament_type` (`PLA`, `PETG`, `ASA`, `ABS`, `TPU`; silk from the preset name) | `filament_type` (first filament) |
| `density_g_cm3` | `filament_density` | `filament_density` |

Notes on the mapping:

- **Support angles.** Slicers measure the support threshold from the horizontal; printlint measures overhangs from the vertical, so it uses 90 minus the threshold. That value is a cap, so a lenient slicer threshold never loosens the material limit. A threshold of 0 (auto) is ignored.
- **Line widths.** PrusaSlicer computes a `%` width from the layer height. With a 0.2 mm layer, `200%` is 0.4 mm. OrcaSlicer and Bambu Studio compute it from the nozzle. A width of 0 means automatic, and printlint falls back the way the slicer does. A negative or non-numeric width is a config error.
- **Layer heights.** A slicer's `min_layer_height` and `max_layer_height` only limit variable (adaptive) layer heights and support layers. A `max_layer_height` of 0 means 75% of the nozzle. The fixed layer height can be outside them, and the slicer still prints it. So printlint does not use them as a hard range. It notes them and keeps its nozzle-derived range (15%..80%). If the slicer's fixed layer height is outside that range but not above the nozzle, printlint widens the range to include it, for example 0.06..0.35 mm for a 0.35 mm layer on a 0.4 mm nozzle. The widening applies only while the nozzle is the one in the slicer file: with `--nozzle 0.6`, a brief `nozzle_mm` or a variant that sets another nozzle, that nozzle's own range applies (0.09..0.48 mm for 0.6 mm). A `layer_height_range_mm` you write in a printlint TOML profile is still a hard limit, whatever the nozzle.
- **Bed exclusion areas.** The slicer stores `bed_exclude_area` as one outline. It can trace an outer ring and then an inner ring, joined by an edge that is walked once in each direction. The Anycubic Kobra 3 does this to keep a 2 mm border clear. printlint cancels the joining edge and fills the outline with the even-odd rule, so the inside of a ring stays printable. The result becomes exact axis-aligned boxes (four for the Kobra 3 border). Entries that hold a comma-joined point list (`"0x0,11x0,11x16,0x16"`, as on the Qidi Q2) are split. An outline with sloped edges is not imported, and a note says to add `exclusion_zones_mm` boxes to a TOML profile.
- **Printer models.** A built-in profile is used only for an exact model match: Bambu Lab P2S, P1S, X1/X1 Carbon/X1E, A1 and A1 mini; Prusa MK4/MK4S/MK4IS; Creality Ender-3, Ender-3 Pro, V2 and Neo; and Voron 2.4 350. Similar models with different hardware use `generic`. Examples are the Ender-3 S1 Plus and Voron 2.4 250. A note names the similar model. If the file does not store the bed size, which is the case for most user presets, a note says that the bed size is unknown. Then pass `--bed` or import a project `.3mf`.
- **Unknown printer models.** A model with no built-in profile uses `generic` as the base, with the bed from the file.
- **Unknown filaments.** Filament types with no built-in material (PA, PC and others) keep the default material, and a note says so.
- **Malformed files.** These are all config errors (exit `2`, and an MCP error result):
  - values that are not numbers, or are not finite;
  - negative widths or layer heights;
  - malformed bed shapes, or more than 1,000 points;
  - circular `inherits`;
  - bundles with several presets of one kind and no selection, or a selection the bundle does not hold;
  - `.3mf` archives that are corrupt, truncated, encrypted, or use an unsupported compression method.
