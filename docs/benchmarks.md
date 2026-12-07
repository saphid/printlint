# Empirical Evaluation Summary

`printlint` was designed using pre-registered controlled ablations rather than intuition. Every major decision — keeping agent instructions minimal, turning recurring failure modes into executable probes, and building a Z-buffered multi-view renderer — comes from measured data.

## 1. Instruction Text Ablation: Executable Checks Beat Long Prompts

**Question:** Once `printlint` enforces mechanical printability, budgets, and geometric probes, does a 14.8 KB CAD skill/prompt guide improve output quality over a 0.7 KB root contract?

**Setup:** Two tasks (`fridge_screen` structural mount, `headphone_stand` hybrid stand), 3 replicates per condition per task (18 runs per model), blinded multi-sample judging on known-control-calibrated rubrics (`60%` lint + `40%` blind judge), strict leak auditing (`0/36` leaks). Pre-registered prune threshold: larger text kept only if median beats smaller by `>= 2.0` points.

| Model | Condition A: Full Skill (14.8 KB) | Condition B: Domain Notes (0.7 KB) | Condition C: Root Only (0.7 KB) | Kept |
|---|---:|---:|---:|---|
| Claude Sonnet 5.5 (18 runs) | 8.20 (lint 10.0 / judge 5.50) | 8.30 (lint 10.0 / judge 5.75) | **8.40** (lint 10.0 / judge 6.00) | **C** |
| Gemini 4 Neon (18 runs, with `head_recess` + `top_rest` probes) | 8.90 (lint 10.0 / judge 7.25) | 8.80 (lint 10.0 / judge 7.00) | **8.85** (lint 10.0 / judge 7.13) | **C** |

**Takeaway:**
- Adding 14.8 KB of CAD prose moved medians by `-0.20` to `+0.05` (noise).
- Turning two recurring judge complaints (recessed screw heads, curved headband saddle) into executable probes (`head_recess`, `top_rest`) lifted blind judge medians by **~+1.5 points** across all conditions.

## 2. Tool Ablation: WITH vs WITHOUT `printlint`

**Question:** Does giving a frontier model `printlint` measurably improve 3D-printable designs on unseen tasks?

**Setup:** 12 isolated runs (Gemini 4 Neon, 3 new tasks × 2 arms × 2 replicates): `vesa_adapter_plate`, `speaker_pedestal`, and `usb_sd_travel_case`. Scored with `printlint check --rebuild` + blinded Opus 5.5 judging (retest mean SD `0.125`, `0/12` leaks).

| Metric | WITHOUT `printlint` (n=6) | WITH `printlint` (n=6) | Delta |
|---|---:|---:|---:|
| Lint pass rate | 1 / 6 (16.7%) | **6 / 6 (100%)** | **+83.3 pp** |
| Lint score median | 9.26 / 10 | **10.00 / 10** | **+0.74** |
| Blind visual judge median | 7.38 / 10 | **7.88 / 10** | **+0.50** |
| Combined score median | 8.52 / 10 | **9.15 / 10** | **+0.63** |
| Median wall time | 643 s | **557 s** | **-13% faster** |

**Concrete failures caught by `printlint`:**
- **Filament mass bloat (`S002`):** Without `printlint`, both `speaker_pedestal` builds came out solid at **463 g** and **633 g** (budget 220 g). With `printlint`, both hollowed cleanly to **196 g** and **205 g**.
- **Thin lid wall (`P006`):** Caught a sub-1.2 mm sliding lid on `usb_sd_travel_case`.
- **Tooling gaps surfaced & fixed in v0.2:**
  1. Closed-box multi-part renders hid interior bays (`usb_sd_travel_case`) -> fixed by replacing matplotlib with the Z-buffered 8-view Print-Plate + Assembled + Exploded + Cutaway renderer.
  2. `S003` counted nuts/washers alongside screws (`vesa_adapter_plate`) -> fixed with primary-fastener vs total-hardware accounting (`fastener_mode`).
  3. Curved door face sagitta (`fridge_screen` R3500) was invisible in small renders -> added the `curved_face` probe.
  4. Real-world Bambu P1S printing revealed that ~76% of organic tree-support paths use `G2`/`G3` arcs and enclosed PLA prints hit heat-creep warnings -> added `printlint.gcode` (`G001–G006`) with full arc interpolation and thermal/connectivity readback.

## 3. Tier-2 Slicer Calibration (Analytical Mass Heuristic vs PrusaSlicer 2.7.2)

Measured on PETG (`1.27 g/cm³`, `0.4 mm` nozzle, `0.2 mm` layers, 4 perimeters, `22%` infill) comparing `printlint`'s zero-dependency `estimate_mass_g` fallback against headless `prusa-slicer --export-gcode` (`--slicer auto`):

| Model | Heuristic (`estimate_mass_g`) | PrusaSlicer G-code (`--slicer prusa`) | Error |
|---|---:|---:|---:|
| Print-in-place knuckle hinge clip | 15.2 g | 15.8 g | -4.0% |
| VESA 75→100 adapter plate | 46.3 g | 44.0 g | +5.2% |
| Multi-bay SD/USB-C tray | 47.9 g | 52.2 g | -8.3% |
| Thin 2.4 mm sliding lid | 21.3 g | 18.0 g | +18.8% |
| Solid 130×120 mm pedestal | 512.8 g | 546.9 g | -6.2% |

Pass `--slicer auto` (or `--slicer prusa|orca|bambu`) whenever a slicer binary is installed for exact Tier-2 ground-truth filament mass; the analytical fallback stays within ~4–8% on typical functional parts without external dependencies.
