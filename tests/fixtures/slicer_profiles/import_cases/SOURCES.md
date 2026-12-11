# Slicer import regression fixtures

Minimal excerpts of real slicer files. Each keeps only the keys printlint reads. No personal
project data, account IDs, paths or G-code is included.

| Fixture | Source | What it checks |
|---|---|---|
| `prusa_pct_width.ini` | PrusaSlicer 2.7.2 *Export Config*, 0.4 mm nozzle, 0.2 mm layer, `perimeter_extrusion_width = 200%`. Slicing it gives 0.40 mm perimeters. | A Prusa `%` width is of the layer height, not of the nozzle. |
| `prusa_auto_perimeter_width.ini` | PrusaSlicer 2.7.2, `perimeter_extrusion_width = 0`, `extrusion_width = 0.5`. Slicing it gives 0.50 mm perimeters. | A width of 0 (auto) falls back to `extrusion_width`. |
| `prusa_layer_035.ini` | PrusaSlicer 2.7.2, 0.35 mm layer on a 0.4 mm nozzle, `max_layer_height = 0`. It slices with 0.45 mm automatic perimeters. | A fixed layer above printlint's default range is kept. Both widths 0 give 1.125 x nozzle. |
| `prusa_layer_above_max.ini` | PrusaSlicer 2.7.2, 0.3 mm layer with `max_layer_height = 0.25`. It slices. | `max_layer_height` limits adaptive layers only. |
| `prusa_bundle_system_selection.ini` | PrusaSlicer 2.8.1 *Export Config Bundle* layout. It holds user presets only, and `[presets]` selects system presets. | A selection that is not in the bundle is never replaced by another preset. |
| `bambu_p1s_layer_032_project_settings.config` | `Metadata/project_settings.config` from a Bambu Studio 02.07.01.62 P1S project. Its layer is 0.32 mm and `max_layer_height` is 0.28 mm. | A project layer above the adaptive max is not rejected. |
| `orca_kobra3_machine.json` | OrcaSlicer `resources/profiles/Anycubic/machine/Anycubic Kobra 3 0.4 nozzle.json` at upstream commit `fe7e561`. | A `bed_exclude_area` with an outer ring and an inner ring is a 2 mm border, not the whole bed. |
| `orca_qidi_q2_machine.json` | OrcaSlicer `resources/profiles/Qidi/machine/Qidi Q2 0.4 nozzle.json` at `fe7e561`. | `bed_exclude_area` entries can hold comma-joined point lists. |
| `orca_sparse_user/` | OrcaSlicer 2.2.0.4 `user/<id>/` presets with no `type` key. The filament preset stores no filament type. | The preset kind comes from `*_settings_id`. Sparse presets are not mixed up. |
| `voron_250_user/`, `ender3_s1plus_user/` | OrcaSlicer 2.2.0.4 user machine presets. They inherit `Voron 2.4 250 0.4 nozzle` and `Creality Ender-3 S1 Plus 0.4 nozzle`. | Partial hardware never takes the bed of a different built-in model. |
