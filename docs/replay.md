# Replay a failed rule offline

From the checkout root, point [the replay script](../tools/replay.py) at a trusted, installed Printlint executable.
The script uses Python 3.11+ and the standard library. The [tiny synthetic inputs](../tests/fixtures/replay/) are for readback only.

```sh
python3 tools/replay.py .venv/bin/printlint
```

On Windows use `py tools\replay.py .venv\Scripts\printlint.exe`. The script runs each check from a temporary directory with a private feedback cache and no inherited `PYTHONPATH`. It never requests a rebuild or a slicer.

## Diagnose G003

The first square starts at `Z10.2`. Only that coordinate changes in the second file, to `Z0.2`.

| A1 input | CLI exit | G003 | Unsupported islands | Limit |
| --- | --- | --- | --- | --- |
| [air.gcode](../tests/fixtures/replay/air.gcode) | 1 | FAIL | 1 at X40 Y40 Z10.2 | 0 |
| [bed.gcode](../tests/fixtures/replay/bed.gcode) | 0 | PASS | 0 | 0 |

Read the reason under the failed finding. The first layer has nothing underneath it. The comparison should show `G003 FAIL -> PASS` and `value 1.0 -> 0.0`. **Replay exits 0** because both results match the expectations.

To inspect either result directly, run the same check outside the helper.

```sh
.venv/bin/printlint check tests/fixtures/replay/air.gcode --strict --json --printer a1
.venv/bin/printlint check tests/fixtures/replay/bed.gcode --strict --json --printer a1
```

For your own regression, copy the failing input, change one feature and pass both paths with `--pair BEFORE AFTER`. Use ordinary check targets such as meshes, submission directories or sliced files. Choose the exact `--rule` ID. Both checks share `--printer`, `--material`, `--brief` and `--plate` when supplied. The default printer is A1 unless a brief supplies the settings. Use `--expect fail fail` if both inputs should expose the same failure.

## Compare installations on G008

The second pair changes only the used filament's density from 0 to 1.24. G008 has no numeric `value` here. Select the affected mass from `metrics` with `--metric`.

```sh
python3 tools/replay.py .venv/bin/printlint --printer p2s --rule G008 \
  --pair tests/fixtures/replay/zero.gcode tests/fixtures/replay/valid.gcode \
  --metric gcode.filament_g
```

The current source build fails the zero-density case and reports `null` for mass. The control passes with 0.01 g. The original 0.7.0 release can pass both and report 0.01 g for both. The builds share the same version number. Check the executable paths in the output.

Append `--compare /path/to/other/bin/printlint` to run both files again and see which input changed across installations. A false pass on either installation makes replay exit 1. For a negative control with just one installation, reverse the default expectations with `--expect pass fail`.

## Interpret the results

- **0** means the requested rule and the overall strict verdict matched each expectation on every installation. Measurement differences are shown for review.
- **1** means an unexpected pass, failure or absent rule. The script still compares the inputs. A failure on another rule cannot stand in for the requested one.
- **2** means the run could not be verified. Check stderr for an input or command error, missing metric, malformed report or disagreement between findings, strict verdict and CLI exit.

Replay reads all matching `findings`. Any failing occurrence fails the rule. An empty match is `ABSENT`. A warning such as A002 can fail strict mode while missing from the error-only `checks` map. The comparison keeps object and plate labels, severity, tier, measurements, limits and locations. It ignores input renames, finding order and changes to human wording. Repeat `--metric` to compare additional fields.

Add `--save NEW_DIRECTORY` to keep the original `before.json` and `after.json` reports. A second installation adds `compare-before.json` and `compare-after.json`. Choose a fresh directory outside the inputs. Replay refuses to overwrite it.

Run `.venv/bin/pytest -q tests/test_replay.py` to verify both fixture pairs against the source installation. The tests also send the same checks through an initialized `printlint mcp` session and compare the text and structured results with the saved CLI reports.
