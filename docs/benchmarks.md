# Physical-design benchmarks and earlier CAD studies

**Physical status — untested.** The [public cases](../benchmarks/public/cases.json)
measure whether software flags five specific design or job defects. Each defect
has a matched control. All inputs are original synthetic examples in millimetres.
The G-code files are readback excerpts only. **Never send them to a printer.**
No part has been manufactured or measured for this corpus.

## Replay the public cases

Use Python 3.11+ and an installed `printlint` executable. The runner uses only
the standard library. It needs the [benchmarks directory](../benchmarks/)
alongside its `public/` inputs. From the checkout with a wheel installed in
`.venv`, run the following in a POSIX shell.

```sh
suite="$PWD/benchmarks"
lint="$PWD/.venv/bin/printlint"
work="$(mktemp -d)"
cd "$work"
python3 -I "$suite/run.py" --printlint "$lint"
python3 -I "$suite/run.py" --printlint "$lint" --json > results.json
```

You can also copy the entire directory elsewhere. Both executable options
accept absolute paths. Defaults are `printlint` and `prusa-slicer` on PATH.
Use `--prusa-slicer /path/to/executable` for another offline installation.
Each case runs in a temporary directory with neutral filenames and a private
Printlint cache. Only the part, assembly or toolpath and any required brief
reach the programs. The JSON includes the input SHA-256 hashes, profile,
tool versions, label reasoning, observations and counts by risk.
Record the wheel hash or source revision too. Several builds can report the same version.

## What counts as evidence

The manifest fixes each requirement and both labels before either tool runs.
[The tests](../tests/test_outcome_benchmark.py) independently check the solids,
placed boxes, extrusion loops and material declaration against those labels.
The runner invokes `printlint check --json` with A1, PLA, 0.4 mm nozzle,
0.2 mm layers and slicer estimates off. Only the specified finding decides
the case. The overall lint score and unrelated failures earn no credit.
A relevant warning counts, even when the command exits 0.

These are the observed results for the installed build from `f0d2c8b` and
offline PrusaSlicer 2.7.2. Each row covers one defect and one control.

| Risk and evidence | Defect | Control | Printlint result | PrusaSlicer comparison |
|---|---|---|---|---|
| Lid fit, `dims` | 6.4 mm stop under a 6 mm cover | 5.6 mm stop | Detected, control clear | Reported 6.4 and 5.6 mm |
| Assembly, `A001` | Slider overlaps the rail by 1 × 20 × 4 = 80 mm³ | 0.5 mm each side | Detected, control clear | Unsupported |
| Sliced layer loss, `G003` | Collar lacks loops at Z = 0.6 and 0.8 mm | All six loops present | Missed, control clear | Unsupported |
| Critical local wall, `P006` | 0.8 mm rib with a 1.2 mm minimum | 1.6 mm rib | Missed, control clear | Unsupported |
| Material declaration, `G008` | PETG declared for PLA job | PLA declared | Warning detected, control clear | Unsupported |

The comparator uses PrusaSlicer's `--info` on the same OBJ. The benchmark
applies the brief's 6 mm maximum to the reported `size_z`. The threshold is
external to PrusaSlicer. Both stops are well outside Printlint's 0.05 mm
boundary tolerance. This measurement covers overall height only. It cannot
settle a placed collision, a gap in an existing toolpath, a local minimum or a
filament request. No slicing success is used as a proxy for those outcomes.

Two misses illustrate why the requirements matter.

- The collar has four depositing heights. Readback inferred a 0.4 mm layer
  height and reported zero floating islands despite the missing loops.
  Connectivity alone does not establish that every intended layer survived.
- The rib is small relative to its 40 × 30 mm base. The wall check reported a
  0.80 mm minimum but the sampled fraction below threshold stayed within its
  2% allowance. A local minimum can matter even on a large, thick part.

## Interpret a run

For each risk and tool, `detected` and `missed` count flags and clears on
defects. `false_alarm` and `cleared` count flags and clears on controls.
`coverage` is the number of determinate decisions divided by **all** examples
for that risk. It includes misses and false alarms in the numerator. The
following remain in the denominator only.

- `unknown` means the check was attempted but timed out, returned malformed
  output, lacked an unambiguous target finding or could not measure the part.
- `unsupported` means the comparison has no equivalent test for this risk.
- `unavailable` means the required executable could not be found.

The default exit code is 1 for any Printlint false alarm, missing decision or
new miss. The two documented misses remain visible under `known_misses` as
long as they reproduce. A future detection is welcome. Use `--require-all`
to fail on **every** Printlint miss. The optional comparator never decides
the exit code. To verify the regression check, run this from the repository.

```sh
.venv/bin/pytest -q tests/test_outcome_benchmark.py -k replay_one_prediction
```

The test replays the low stop's real prediction for both heights and checks
for exit 1 and a miss on the high stop. The inverse must produce a false alarm.
The independent labels stay fixed in both runs.

## Extend without contaminating a held-out evaluation

Add a pair with a unique relative input path per example, one changed feature,
the requirement, origin and analytic derivation. Check the labels against the
actual inputs before running software. Register a new risk's evidence in
`RULES` and test the reader, including unavailable or unmeasured cases.
Version changes to the public fixtures. This set is for development. One pair
per risk cannot estimate failure rates in the field.

For a later held-out evaluation, separate entire design families and their
variants before tuning. Keep the hidden inputs and labels outside this tree.
Freeze the tool versions, risk mappings, comparator settings and acceptance
criteria before disclosing any results. Have an independent evaluator join
predictions to the sealed labels. Report each risk's counts and coverage,
including abstentions, without the public regression exceptions.

## Manual measurement protocol for a future trial

1. Assign blind sample IDs and record the design and job hashes, printer,
   material lot, process settings, orientation and instrument resolution.
   Keep the physical record separate from the synthetic labels. Mark every
   unobserved outcome `untested`. Use only separately reviewed jobs.
2. Zero calibrated calipers and check them against a reference. On cooled
   specimens, take three readings at each location. Keep the raw readings,
   spread and uncertainty. Mark borderline results inconclusive if the
   uncertainty interval crosses the requirement.
3. Measure the stop from its seating face to the highest point and check
   closure against a 6 mm gauge. Measure the rail spacing and slider at both
   ends and the middle. Check the declared pose without forcing an interference.
   Record binding separately from dimensional clearance.
4. Measure the rib across its short axis at both ends and the middle using
   suitable jaws or calibrated optical magnification. Compare the smallest
   reading with 1.2 mm. Record any missing section.
5. For an approved collar specimen, compare the intended six heights, the
   archived deposition paths and a calibrated cross-section. Record any gap
   and its height. For material, compare the request, file declaration and
   independently recorded spool identity. Stop on a mismatch. A header alone
   cannot establish what was loaded.

## Replay the CAD skill's final check

The earlier studies below reported overweight pedestals, missing screw recesses
and flat headband rests. To replay those mistakes offline, run this from the
checkout with the development dependencies installed.

```sh
.venv/bin/pytest -v tests/test_agent_skill.py -k cad_verification
```

Each case exports a [synthetic part](../tests/fixtures/cad_skill/model.py) in
a temporary submission. The [test](../tests/test_agent_skill.py) runs the CLI
command in the [skill's Verification section](../skills/printlint/SKILL.md#verification).
The defect must fail only its named check. The control must pass. Both reports
must show the expected limit, honor the brief's profile and pass the clean
rebuild (`M002`).

| Check | Defect | Control | Requirement |
| --- | --- | --- | --- |
| `S002` | Solid pedestal | 67 mm radius bore | Estimated mass at most 220 g |
| `head_recess` | Through holes only | 3 mm counterbores on the same face | At least 2.5 mm deep |
| `top_rest` | Flat top | 72 mm radius crown | At most 50% flat in the top band |

The previous example, `printlint check part.stl --json`, passed all six meshes.
It had no mass limit and ran neither probe. The submission check caught all
three defects and cleared all three controls. This measures what the command
checks. It cannot establish which command an agent will choose, whether the
parts meet every design goal or how they print.

## Earlier CAD-agent and slicer studies

The historical ablations below measured agent output, lint scores and blind
judgments. The mass comparison measured agreement with a slicer's estimates.
These studies have separate tasks and denominators. They supply no labels or
manufacturing success rates for the public corpus.

### 1. Instruction Text Ablation: Executable Checks Beat Long Prompts

**Question:** Once `printlint` enforces mechanical printability, budgets, and geometric probes, does a 14.8 KB CAD skill/prompt guide improve output quality over a 0.7 KB root contract?

**Setup:** Two tasks (`fridge_screen` structural mount, `headphone_stand` hybrid stand), 3 replicates per condition per task (18 runs per model), blinded multi-sample judging on known-control-calibrated rubrics (`60%` lint + `40%` blind judge), strict leak auditing (`0/36` leaks). Pre-registered prune threshold: larger text kept only if median beats smaller by `>= 2.0` points.

| Model | Condition A: Full Skill (14.8 KB) | Condition B: Domain Notes (0.7 KB) | Condition C: Root Only (0.7 KB) | Kept |
|---|---:|---:|---:|---|
| Claude Sonnet 5.5 (18 runs) | 8.20 (lint 10.0 / judge 5.50) | 8.30 (lint 10.0 / judge 5.75) | **8.40** (lint 10.0 / judge 6.00) | **C** |
| Gemini 4 Neon (18 runs, with `head_recess` + `top_rest` probes) | 8.90 (lint 10.0 / judge 7.25) | 8.80 (lint 10.0 / judge 7.00) | **8.85** (lint 10.0 / judge 7.13) | **C** |

**Takeaway:**
- Adding 14.8 KB of CAD prose moved medians by `-0.20` to `+0.05` (noise).
- Turning two recurring judge complaints (recessed screw heads, curved headband saddle) into executable probes (`head_recess`, `top_rest`) lifted blind judge medians by **~+1.5 points** across all conditions.

### 2. Tool Ablation: WITH vs WITHOUT `printlint`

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

### 3. Tier-2 Slicer Calibration (Analytical Mass Heuristic vs PrusaSlicer 2.7.2)

Measured on PETG (`1.27 g/cm³`, `0.4 mm` nozzle, `0.2 mm` layers, 4 perimeters, `22%` infill) comparing `printlint`'s zero-dependency `estimate_mass_g` fallback against headless `prusa-slicer --export-gcode` (`--slicer auto`):

| Model | Heuristic (`estimate_mass_g`) | PrusaSlicer G-code (`--slicer prusa`) | Error |
|---|---:|---:|---:|
| Print-in-place knuckle hinge clip | 15.2 g | 15.8 g | -4.0% |
| VESA 75→100 adapter plate | 46.3 g | 44.0 g | +5.2% |
| Multi-bay SD/USB-C tray | 47.9 g | 52.2 g | -8.3% |
| Thin 2.4 mm sliding lid | 21.3 g | 18.0 g | +18.8% |
| Solid 130×120 mm pedestal | 512.8 g | 546.9 g | -6.2% |

Pass `--slicer auto` (or `--slicer prusa|orca|bambu`) with an installed slicer
for its Tier-2 mass estimate. Neither estimate measures actual consumption.
