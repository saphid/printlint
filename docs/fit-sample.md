# Try the slip fit before making the full box

Use one small body and one lid first. Compare cooled parts, report what happened, then carry the tested gap into a new revision of the same box. This trial covers a rectangular outside slip joint with the roof resting on the rim. Sliding lids, latches and other objects need separate tests. These commands work offline and never slice, send a job or start a printer.

## Start with lid C

Use an existing fitted-box project that passed strict geometry checks, or make one with the first command. Run these commands in Bash from the parent directory. Use new names for `trial` and `revised`. The P1S and PETG labels below are examples. Replace them with your own setup.

```bash
printlint project box 'box with lid inside 80x50x25 mm' --printer p1s
setup=(--printer p1s --machine 'P1S unit A' --nozzle 0.4
       --material 'PETG HF blue' --material-base petg --process 'Standard 0.20')
python -m printlint.fit_sample create box trial "${setup[@]}"
python -m printlint.fit_sample inspect box trial
```

Use your exact machine, filament, nozzle and process, including overrides. Include anything that could change the fit, such as the surface or compensation settings. Spell out each setup option once and reuse it unchanged. A generic bed has no machine identity.

**Both the sample and full box use the source printer's standard nozzle and PLA geometry limits.** Naming PETG records the intended setup and lets you see its reference clearance. It cannot qualify the filament, verify slicer settings or turn those checks into PETG checks. The P1S uses a vendor slicer. For a non-IS MK4 and Prusament PLA, see the [local export requirements](slicing.md).

Use `--material-base` from the start to identify the family behind a filament name. A material key such as `petg` stands on its own. The tool never guesses a family from part of a nickname. For an existing trial, keep the exact original flags.

Open `trial/README.md` for handling instructions. For this example, prepare just these two files:

- `body-common.stl`: 24 × 18 × 14 mm outside, 20 × 14 × 12 mm inside.
- `lid-C-0.30-per-side.stl`: 28.6 × 22.6 × 10 mm outside. Its opening is 0.60 mm wider and longer than the body.

The sample keeps the full perimeter, four corners, 2 mm walls, floor and roof, and 8 mm engagement. The roof stops on the rim. For other designs, the trial keeps the source wall, engagement, and nominal gap. It leaves at least 6 mm below the skirt and at least 18 mm across the short outside edge. These are handling targets, not ergonomic tests. If the source is too small, test the full box instead.

## Compare cooled parts

1. Check your slicer's machine, surface, material and toolpath preview. Slice separately, **open side up at 100%**.
2. Keep each lid with its filename. Mark the cooled outer roof with the trial ID, letter, and gap. Keep tape and ink off mating surfaces.
3. Hold the exposed band. Flip C over, align the long sides, and lower it straight. **Never force it.** Check seating, lift-off, side play, corners, and seam bumps.
4. If C binds, try D and then E. If C is loose, try B and then A. Reuse the same body. Each step changes the clearance by 0.05 mm per side, or 0.10 mm across each axis. The tool rejects gaps outside the design limits. Check debris, calibration, and warping if results vary.

For example, if C binds, generate D. The second command also works when you return later.

```bash
python -m printlint.fit_sample add box trial D "${setup[@]}"
python -m printlint.fit_sample inspect box trial
```

### Resume an interrupted lid addition

Run `inspect` first. If it lists the new lid, the update finished. Do not add it again. Otherwise, retry the same `add` command after correcting any storage problem. Use a local filesystem that supports hard links.

If the program catches an interruption or write error after linking the lid, it can keep a hidden `.retry` hard link to the generated file. Leave it in place. A retry checks file identity and regenerates the expected geometry. A matching filename or identical bytes alone are not enough.

A forced exit, power loss, or storage failure can prevent that recovery link from being saved. If the tool refuses an unrecognized file, **do not use the unlisted STL**. Keep the directory intact, create a trial in a new directory, and add the lid there. Do not move an old choice into the new trial.

## Report what happened

Finish adding and testing lids first. **Reporting closes the trial.** Include only lids you actually tested against this body. The following example asks for two observations. If you only tried C, omit the D prompt and argument.

```bash
read -rp 'C (tight, fits, loose or mixed)? ' c
read -rp 'D (tight, fits, loose or mixed)? ' d
python -m printlint.fit_sample report box trial C="$c" D="$d" --origin operator "${setup[@]}"
python -m printlint.fit_sample recommend box trial "${setup[@]}"
```

Use `tight` for binding, `fits` for the seating and removal you want, `loose` for excess play and `mixed` for inconsistent repeats of one lid. The tool recommends a gap only when **one** lid fits and all other reported lids agree with it. Tighter alternatives must bind and wider ones must be loose. With no fit, multiple fits or contradictory results, it explains what to recheck. It never averages gaps or invents an untested one.

For a single preference you can still use `record box trial D` with the same setup flags **instead of** `report`. Use `none` if nothing worked. Earlier records remain single preferences without a per-lid report.

### Read the recommendation

| Evidence | What it tells you |
| --- | --- |
| `generic` | With no identifiable filament family, only the generic PLA geometry limit is available. |
| `preset` | The resolved material profile supplies a reference minimum. For P1S with PETG it is 0.25 mm. It cannot select a lid. |
| `operator_reported` | The operator described how the sample lids fit. When the results agree on one lid, Printlint recommends its **nominal design gap**. The report supplies no physical dimensions or confirmation of full-size fit. |
| `preference` | A single recorded lid can guide a revision without a detailed fit report. |
| `synthetic` | An example or software test can preview a decision. It cannot supply a recommendation or make a revision. |

The minimum shown for a material is a comparison point. A separately printed lid can have a reported fit below that value. The tool flags this and keeps the tested gap. Never transfer this result to a print-in-place joint.

Use `recommend ... --json` to get the exact setup, joint, trial ID, source design hash, generated lids, reference, report and recommendation. A pending or inconclusive trial has a null `recommendation`. The command exits with 0 for an applicable gap, 1 for no recommendation and 2 for invalid inputs or changed evidence. A valid `report` saves the observations even if they disagree.

### Make a new revision

Only proceed when `recommend` offers a gap. Pass the same source, trial and setup to `apply`.

```bash
python -m printlint.fit_sample apply box trial revised "${setup[@]}"
printlint project revised
```

Open `revised/index.html`. Check the **full-size** dimensions and geometry before preparing new jobs. Only the chosen gap changes. No profiles, jobs, counts or fit confirmations transfer. Use the same setup again. Long walls can bow, and roof flatness, shrinkage and friction can differ at full size. Recheck physical fit separately.

## Move a trial or diagnose stale evidence

Keep the source project in place. If you move the **whole** trial folder, including hidden files, tell the tool where it was. For example, after moving `trial` to a new folder called `shelf`, run the following from the same parent directory.

```bash
python -m printlint.fit_sample relocate box shelf --from trial "${setup[@]}"
python -m printlint.fit_sample recommend box shelf "${setup[@]}"
```

This works before or after reporting. It checks the original path, trial ID, source design files, setup, joint, guide, results and generated files before updating the path binding. The old path must be absent. A copy alongside the original is ambiguous. Keep using the original in that case. A changed object, printer, nozzle, machine, material or process requires its own trial. Never edit `trial.json` to make a mismatch pass.

The checks catch accidental edits and swaps. They cannot authenticate a report or detect a restored snapshot with matching files. Recover intact originals or repeat the trial if evidence is missing, if the machine changed since the test or if you are unsure which result is current.

## Rehearse offline with synthetic results

For a software-only example, use a separate directory. No physical measurements are involved.

```bash
python -m printlint.fit_sample create box demo "${setup[@]}"
python -m printlint.fit_sample add box demo D "${setup[@]}"
python -m printlint.fit_sample report box demo C=tight D=fits --origin synthetic "${setup[@]}"
python -m printlint.fit_sample recommend box demo --json "${setup[@]}"
```

For the 0.30 mm starting gap, this shows lid D in `synthetic_preview` at 0.35 mm per side, 0.70 mm total per axis. The exit code is 1 and `recommendation` stays null. Start a fresh trial for real observations.

## Python equivalents

Use `printlint.fit_sample.Setup(printer, machine, material, nozzle_mm, process, material_base=None)` and directory paths. The same module exports these operations.

- `create(source, trial, setup)`, `inspect(source, trial)`, `add(source, trial, setup, letter)` and `relocate(source, trial, setup, previous)` return the trial record.
- `report(source, trial, setup, outcomes, origin="operator")` takes a dictionary mapping letters to results. Specify `origin="synthetic"` for tests. Both this and `record(source, trial, setup, choice)` return a sealed record.
- `recommend(source, trial, setup)` returns the same dictionary as the JSON command. Check `advice["recommendation"]` before proceeding.
- `apply(source, trial, setup, output)` checks the evidence again and returns the new project summary. Check `geometry_strict` before proceeding.

Invalid evidence raises `ValueError`. File errors raise `OSError`.
