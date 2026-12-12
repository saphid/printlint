# Export a local MK4 job

`python -m printlint.slice` exports one STL to a **new** directory. It does not connect to a printer. A verified file has passed software checks, not a physical print or fit test. The optional `printlint check --slicer` estimate does not prepare or retain jobs and has not changed.

## Requirements

- Local Linux installation of `/usr/bin/prusa-slicer` 2.7.2 and `/usr/share/PrusaSlicer/profiles/PrusaResearch.ini` 1.11.12. The exporter checks the qualified bundle's SHA-256 before parsing it. It does not download profiles or use user presets.
- Original Prusa MK4 **without Input Shaper**, 0.4 mm nozzle, 0.20 mm QUALITY, and Prusament PLA @PG. Use the exact names below. No generic fallback is available.
- One closed, grounded STL solid in millimeters. Set its lowest point to Z=0. It must fit within 250 × 210 × 220 mm without rotation. The slicer arranges it on the bed. Run a separate job per part. Project files, including 3MF files with embedded settings, are not accepted.
- An existing, writable local parent directory that supports hard links. The destination must not exist, even as an empty directory or dangling symlink.

For other machines, nozzles, materials, or processes, use printlint's geometry checks and import the STL into the manufacturer's slicer. Select and review the exact vendor presets there. Matching bed dimensions do not establish compatibility. This exporter does not qualify Bambu, resin, or proprietary jobs.

## Command

```sh
python -m printlint.slice base.stl base-job \
  --printer mk4 \
  --machine 'Original Prusa MK4 0.4 nozzle' \
  --process '0.20mm QUALITY @MK4 0.4' \
  --filament 'Prusament PLA @PG'
```

The command prints the manifest as JSON for both retained outcomes. `--timeout-s` sets a positive, finite timeout per engine invocation (default: 120 seconds).

| Exit | Status | Action |
| --- | --- | --- |
| 0 | `verified` | Ordinary and strict readback passed. Review the preview and machine setup. |
| 3 | `review-required` | Ordinary readback passed, but strict readback failed. Inspect `readback.json`. Do not treat this job as verified. |
| 1 | Export failed | Read stderr. Correct the input, installation, or destination. No new completed job was published. |
| 2 | Invalid command | Check the required arguments. |

The exporter uses the integrated [startup readback correction](https://github.com/saphid/printlint/pull/39). The reference base and lid return `verified` with 135 and 50 model layers respectively, and 215 °C nozzle and 60 °C bed targets. The exporter does not edit G-code or waive warnings. For example, a startup purge outside the qualified region can still trigger G007 and require review.

## Python API

```python
from printlint.slice import SliceError, export_stl

try:
    manifest = export_stl(
        "lid.stl", "lid-job",
        printer="mk4",
        machine="Original Prusa MK4 0.4 nozzle",
        process="0.20mm QUALITY @MK4 0.4",
        filament="Prusament PLA @PG",
        timeout_s=120,
    )
except SliceError as error:
    raise SystemExit(str(error)) from error
print(manifest["status"], manifest["estimates"])
```

`export_stl(source, destination, *, printer, machine, process, filament, timeout_s=120)` accepts strings or `Path` objects for both paths. It returns the JSON-compatible manifest dictionary. `SliceError` is a `ValueError`. It covers invalid geometry, missing or incompatible presets or engine, timeouts, invalid output, failed ordinary readback, rendering failures, and publication errors. Missing identity evidence is unknown; contradictory evidence is a mismatch. Both block publication.

Export also requires heater and geometry evidence, even if ordinary and strict readback pass. A failure raises `SliceError` (exit 1) and publishes **no job**.

- The exporter checks the active nozzle (215 °C) and bed (60 °C) commands at **every model deposition**, including arcs. It reads the commands in order, even when a `;TYPE:` label comes late. A missing, ambiguous, off or incorrect target blocks export. Restoring it immediately after a single wrong move is too late. Preheat, travel, priming in place, retracting wipes and shutdown may use other targets outside deposition.
- `evidence.first_model_targets` still records the first deposition's `nozzle_c` and `bed_c`, matching `readback.json` → `metrics.gcode.nozzle_temp_c` and `bed_temp_c`. These are commanded targets. The check cannot measure actual temperatures. Ordinary G-code inspection reports the first snapshot and does not certify the full sequence.
- `evidence.geometry` compares `input_extents_mm` to `model_span_and_top_mm`: bed-axis X/Y centerline spans and the highest deposited model Z. It excludes travel, purge, brim and support. Centering does not affect spans. Z may differ by one layer (0.2 mm).

For the lateral check, the exporter finds the STL's minimum-area footprint rectangle and projects both the STL and the model paths onto its axes (`footprint_angle_deg`, `input_uv_mm`, `model_uv_mm`). It allows one line width per edge (0.5 mm for this preset), including the first-layer centerline inset and elephant-foot compensation. The same allowance projected onto each bed axis is `1 mm × (|cos θ| + |sin θ|)`. Both comparisons must pass: a rotated corner can recede farther along a bed axis, and a missing shelf can shorten a model axis without changing the bed-axis bounds. Matching spans do not prove that internal features, clearances, or dimensions survived slicing.

## Fitted-box wall coverage

The [fitted-box project](project.md#prepare-two-separate-plates) adds a local
check for the generated body and lid with this exact preset. Standalone
`export_stl` and `python -m printlint.slice` make no box assumption, even for
a file called `body.stl` or `lid.stl`.

For each part, printlint measures the prepared STL in its open-side-up print
orientation. It registers the footprint once to the bounds of all model
deposition. It reads positive extrusion along actual planar moves before
preview sampling. Travel, startup purge, support, wipes and extrusion in place
cannot supply a missing wall. Center-offset arcs contribute their extrema to
registration. A straight chord across a curve gets no wall credit.

Every expected 0.20 mm layer must have model deposition at its commanded Z.
The check follows [PrusaSlicer 2.7.2's layer calculation](https://github.com/prusa3d/PrusaSlicer/blob/4f035bceb75661719b23d13fceddc62ccab6c54e/src/libslic3r/Slicing.cpp#L599-L651)
using the stored mesh planes and successive additions of the layer height.
It tests the next midpoint strictly below the top. A midpoint at the cavity
floor requires evidence of a solid floor or of the open walls, according to
the slicer's mesh and section rounding. For a solid floor at that boundary,
printlint checks the exterior faces and looks inside the middle half of the
opening for at least 0.45 mm of projected path along either axis, or that
axis's full central span if shorter. A layer comment alone supplies neither.

On each open layer, printlint clips tangential paths to separate 0.45 mm
strips extending into each wall from its exterior and cavity faces. It checks
the full opening span and trims 0.225 mm from each end of the exterior span
for bead centers. Overlapping projections count once. Each face needs positive
coverage and allows at most **0.10 mm total uncovered length** including seams,
with 0.00001 mm numerical slack. Two 0.075 mm gaps on one face fail together.
An isolated 0.10 mm gap can pass. The check stops if it cannot establish the
geometry or complete motion, including beyond 16,384 model moves on one layer
or 1,000,000 per job.

This checks commanded centerlines. It cannot establish continuous material
inside the wall, actual flow, layer bonding, physical fit or print quality.

## Job files and reuse

| File | Contents |
| --- | --- |
| `job.gcode` | Unmodified ASCII PrusaSlicer output. |
| `preset.ini` | Flattened, sorted machine, print, and filament settings with binary output disabled. |
| `readback.json` | Independent printlint `check` report, including ordinary `passed`, `passed_strict`, findings, and metrics. Its profile describes the lint thresholds, not the slicer settings. |
| `preview.png` | Four views rendered from the actual toolpath, with finding markers where available. |
| `manifest.json` | Completion marker, written last. Contains `status`, `printer`, `material`, `nozzle_mm`, `engine`, `preset`, fingerprints, and `estimates` (`filament_g` and `print_time_s`, nullable). |

Before reuse, compare `input_sha256` to the original STL bytes. Check the selected names, `preset.sha256` (vendor bundle), `engine.sha256` (executable), and `artifacts` (relative filenames mapped to SHA-256). Reject changes or missing files. If an interrupted export left a directory without a manifest, use a fresh destination.

The exporter re-encodes only the mesh into a temporary STL (`sliced_stl_sha256`) and uses the original input digest as its object name. It checks that name in `M486`, and checks the machine and nozzle declarations in `M862`. This catches accidental swaps, not malicious forgery. A fresh data directory isolates the slicer from user settings. Only the resolved configuration reaches `--load`; post-processing scripts and printer connections are not used.

The vendor emits blank settings IDs. `preset` retains the named selections, and `evidence.settings` records actual output fields separately. The exporter checks those fields and the entire qualified configuration block, including markers and line endings (`evidence.configuration_sha256`). Changes require requalification, not a version override. `evidence.toolpath_sha256` hashes nonempty command lines in order, without comments or surrounding whitespace, each followed by LF. Use `artifacts["job.gcode"]` for exact byte identity, including timestamps.
