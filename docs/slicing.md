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

On the standalone export branch, the reference base and lid return `review-required`: G007 flags the unmodified MK4 startup purge. The baseline parser also counts an extra lid layer and reports the 170 °C leveling preheat. With the [startup readback correction](https://github.com/saphid/printlint/pull/39), both jobs return `verified` with 135 and 50 model layers respectively, and 215 °C nozzle and 60 °C bed targets. The exporter preserves the installed parser's findings and metrics. It does not edit G-code or waive warnings.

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

Two export checks run even if ordinary and strict readback pass. A failure raises `SliceError` (exit 1) and publishes **no job**, not even a `review-required` job:

- `evidence.first_model_targets` records `nozzle_c` and `bed_c` at the first model extrusion. This single-tool MK4 check requires active commands for the preset's 215 °C nozzle and 60 °C bed. Configuration comments alone cannot supply a target. Leveling, priming, later changes, and shutdown are not the first model extrusion. These are commanded targets, not sensor readings.
- `evidence.geometry` compares `input_extents_mm` to `model_span_and_top_mm`: X and Y centerline spans and the highest deposited model Z, in millimeters. Translation to the bed center does not affect spans. The check excludes travel, purge, brim, and support paths. It allows one line width at each lateral edge (1 mm total per axis) and one layer (0.2 mm) in Z. It catches gross losses such as a missing upright or shelf. Matching bounds do not prove that internal features, clearances, or dimensions survived slicing.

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
