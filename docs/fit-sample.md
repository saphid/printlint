# Try the slip fit before making the full box

Use one small body and one lid first. Add a lid only if you need a different gap. This trial checks a rectangular outside slip joint, not a sliding lid or a latch. The commands run locally. They never slice, send a job, or start a printer.

## Start with lid C

Use an existing fitted-box project that passed strict geometry checks, or make one with the first command. Run these commands in Bash from the parent directory. Use new names for `trial` and `revised`.

```bash
printlint project box 'box with lid inside 80x50x25 mm' --printer mk4
setup=(--printer mk4 --machine 'Original Prusa MK4 0.4 nozzle'
       --material 'Prusament PLA @PG' --nozzle 0.4 --process '0.20mm QUALITY @MK4 0.4')
python -m printlint.fit_sample create box trial "${setup[@]}"
python -m printlint.fit_sample inspect box trial
```

Use your exact machine variant, filament, nozzle, and process, including overrides. Spell out each setup option and supply it exactly once. Even identical repeats are errors. These names record what you intend to use. They do not verify your settings or qualify a machine. The generator uses the source printer's geometry profile, its standard nozzle, and PLA limits. It does not check other material properties. A generic bed has no machine identity.

Open `trial/README.md` for handling instructions. For this example, prepare just these two files:

- `body-common.stl`: 24 × 18 × 14 mm outside, 20 × 14 × 12 mm inside.
- `lid-C-0.30-per-side.stl`: 28.6 × 22.6 × 10 mm outside. Its opening is 0.60 mm wider and longer than the body.

The sample keeps the full perimeter, four corners, 2 mm walls, floor and roof, and 8 mm engagement. The roof stops on the rim. For other designs, the trial keeps the source wall, engagement, and nominal gap. It leaves at least 6 mm below the skirt and at least 18 mm across the short outside edge. These are handling targets, not ergonomic tests. If the source is too small, test the full box instead.

## Compare cooled parts

1. Check your slicer's machine, surface, material, and toolpath preview. Slice separately, **open side up at 100%**. For the exact non-IS MK4 example, see [local export requirements](slicing.md). Otherwise use your vendor slicer.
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

## Record the result once

Only record a lid you tested. If no lid worked, use `none` instead of a letter and skip `apply`. Recording ends the trial. Start a new trial to change the setup or repeat the test.

If you tested D and prefer it, run:

```bash
python -m printlint.fit_sample record box trial D "${setup[@]}"
python -m printlint.fit_sample apply box trial revised "${setup[@]}"
printlint project revised
```

Open `revised/index.html`. Check the **full-size** dimensions and geometry before preparing new jobs. Only the chosen gap changes. No jobs, counts, or fit confirmations transfer. Use the same setup again. Long walls can bow, and roof flatness, shrinkage, and friction can differ at full size. A sample preference does not confirm full-size fit.

Keep both original directories in place. `trial.json` binds the result to the source design files, directory locations, trial ID, joint, setup, and generated files. These checks detect accidental edits and swaps, not deliberate forgery. If evidence is missing or changed, recover the original or start a new trial. Never edit the record to make it pass.

The record is local, not a permanent history. Restoring a previous snapshot, even just an earlier `trial.json` with its matching files, can roll back a choice and reopen the trial. The tool cannot tell which copy is newest. If you are unsure which result you recorded, repeat the test in a new trial.

## Python equivalents

`printlint.fit_sample` exports `Setup(printer, machine, material, nozzle_mm, process)`, `create(source, trial, setup)`, `inspect(source, trial)`, `add(source, trial, setup, letter)`, `record(source, trial, setup, choice)`, and `apply(source, trial, setup, output)`. Use project directory paths, not individual STLs. The first four operations return the trial record. `apply` returns the new project summary. Check `geometry_strict` before proceeding. Invalid evidence raises `ValueError`; file errors raise `OSError`.
