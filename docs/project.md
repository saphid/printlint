# Local projects: fitted box and sliding media case

For the organizer, see [Folio](#folio-sliding-media-case). The fitted box is the design with a qualified local slicing route.

Install this source build in a virtual environment. In a directory where you
keep your designs, run:

```sh
printlint project box "a box with a lid, inside 80 x 50 x 25 mm" --printer mk4
```

Open `box/index.html` directly. Keep the folder together: images are embedded,
and links to files are relative. **The page is a snapshot.** Before using the
files or an old printout, run `printlint project box` and reload the page.
Stop on errors. Inside the folder the equivalent command is `printlint project .`.
Nothing here connects to hardware, starts a print or measures a physical part.

## Check the interpretation

The request describes **closed inside** length, width and height, in mm.
The example gives 100 cm³ inside, 88.6 × 58.6 × 29 mm overall, a 2 mm wall,
floor and roof, an 8 mm skirt and 0.3 mm lateral clearance **per side**.
The lid slips over the body without a latch. The roof touches the rim; that
zero gap is intentional. The lateral measurement and sampled lift check are
separate. Neither guarantees the fit of real prints.

Give one rectangular box with a lid and one inside size. For other dimensions
or features the parser asks for clarification rather than guessing. See
[design limits](design.md) for the grammar, minimum dimensions and bed fit.
The [cavity check](design.md#cavity-measurement) measures the exported mesh.
A failed check blocks slicing. Reopening a project shows its saved findings.
To check an older design again, create a new sibling with `--from`.

## Revise without overwriting

```sh
printlint project wider --from box --length 90
```

This reads the saved design parameters, regenerates both meshes and runs fresh
checks. `box` stays intact. Use `--width`, `--height`, `--wall`, `--engagement`,
`--clearance` or `--printer` to change other settings. Choose a new destination
outside the old project. Previous jobs and confirmations do not carry over.

## Prepare two separate plates

`--printer` selects geometry limits, not a slicer preset. Omit it for a generic
geometry check. For any unsupported combination, take `design/body.stl` and
`design/lid.stl` to the manufacturer's slicer. Use one plate per part, open side
up. Check your exact printer, bed, nozzle, process, material and paths there.
External jobs and their physical outcomes are not tracked by this project.
Bambu, resin, proprietary jobs and the MK4 input-shaping variant are not
qualified here. The existing `check --slicer` estimate is not an export.

For the exact combination below only, use:

```sh
printlint project box --preset mk4-quality-pla
```

The alias selects `Original Prusa MK4 0.4 nozzle` (non-IS), `0.20mm QUALITY @MK4 0.4`
and `Prusament PLA @PG`. It requires the [qualified Linux installation](slicing.md)
of PrusaSlicer 2.7.2 and the PrusaResearch 1.11.12 bundle. No other installation,
profile or config file is substituted. `printlint project --help` lists the alias.
With a new request, the same explicit `--preset` can select MK4 and slice in one
command. On resume, repeating it reuses the same intact pair, not a new slice.

| Project status | Meaning and next step |
| --- | --- |
| `design-only` | Geometry passed. Check the preview before preparing any job. |
| `vendor-handoff` | Geometry passed, but no matching local preset. Use the STLs externally. |
| `design-failed` | Strict geometry failed. Stop and revise. |
| `review-required` | At least one job needs review. Do not print the pair. Inspect the findings and job evidence. |
| `checked` | Both jobs passed strict readback, heater and fitted-box wall checks. Inspect both previews and the machine setup yourself. This is not print or fit confirmation. |

The page links to each job's toolpath image, readback, preset and manifest.
It shows commanded temperatures at first model deposition. The exporter checks
the nozzle and bed targets at every model deposition in both jobs. A mismatch
even for one move stops preparation and identifies the part and layer.
The exporter compares centerline spans and top Z with the input extents,
including the spans along the part's own axes.

For a fitted box the project also checks the outside and cavity face of each
of the four walls on **every expected open layer**. The body and lid are
checked separately, both open side up. A gap can leave the overall dimensions
unchanged. More than 0.10 mm total uncovered length on one face in one layer,
an empty face or a missing layer stops preparation. The error identifies the
part, layer and affected face when known. Neither job is offered for download.
Inspect the [wall check and its limits](slicing.md#fitted-box-wall-coverage)
before relying on the result. In particular, covered faces do not establish
that the wall core is filled or that layers will bond.

Only a checked pair gets G-code download links. The manifests retain input,
config and job hashes, engine identity and estimates. Total time excludes manual
changeover. A total is unavailable if either part lacks that estimate.
Exit 1 means `design-failed` or `review-required`; exit 2 means a command,
installation, file or export error. Exit 0 means the action succeeded, **not**
that the part is printable, printed or assembled. Read the status and operator fit.

## Record real observations only

After checking the setup, print manually. Inspect each cooled piece. Use
`--counts PART USABLE FAILED` with **absolute totals**, one part at a time.
For example, these commands describe a usable body, one rejected lid and a
usable replacement. Run each only if that outcome actually happened:

```sh
printlint project box --counts body 1 0
printlint project box --counts lid 0 1
printlint project box --counts lid 1 1
```

With both usable pieces, follow the illustrated sheet. Keep the body upright,
flip the lid 180° about X, align the long sides and lower it gently. Check
seating and removal. If it binds, stop and record `printlint project box --fit failed`.
Reject a part by reducing its usable count and increasing the failed count.
Changing totals clears fit. Check calibration, replace the piece or revise the
clearance. Only after hand-checking a successful assembly record
`printlint project box --fit assembled`. Retract with `--fit pending`.

## Resume or recover

Run `printlint project box` without an action. An interrupted export never
publishes half a pair: only the job folder referenced by `project.json` counts.
Ignore abandoned staging folders. If still design-only, retry the explicit
preset command. A saved observation survives interruption before the sheet or
page is refreshed. Check the totals before re-entering them.

Move the **whole folder** to keep working on the same build. A new export gets
its own build ID, even if both toolpaths are byte-for-byte identical. The
operator record must match that ID, both job manifests and the design. Do not
copy a progress file between projects. A review-only pair cannot accept print
or fit observations.

Each resume, preset reuse or observation rechecks the heater commands and
wall coverage in the actual saved jobs, including jobs prepared by earlier
builds. This needs no slicer installation and does not re-slice either part.
If either job fails or lacks the required evidence, the command replaces the project
page with a stop notice and removes both download links, even if the observation
record is also missing or stale. The original jobs, assembly sheet and saved
observations stay intact. Printed or previously opened pages are still snapshots.
Stop using them if the command reports an error.

Once both jobs pass these checks, the command checks the observation record.
If the record is missing, belongs to another build or predates the binding,
the command refuses to use it and leaves the sheet and page unchanged.

In either case, restore an intact, matching copy or create a new sibling.
Run the following command **inside the affected project** with an unused name.

```sh
printlint project ../recovered --from .
```

In MCP, set `source` to the affected project and `target` to a new sibling
directory. Inspect the new design and explicitly select the preset again.
The original evidence stays in place. Only record observations for the new build.

Use a trusted, private local directory. Do not edit files during a run. The
project checks exact bytes of design inputs, meshes, reports, presets, previews
and jobs before reusing them. Changed or missing files block reuse. Recover the
intact directory or use `--from` with a new destination; it reads only the
saved dimensions and settings, not jobs or confirmations. These records detect
accidental changes, not forgery. Do not mix standalone writes into this folder.

## Agents and automation

Append `--json` for a structured summary. In `printlint mcp`, call
`printlint_project` with an absolute `target` directory, `request` and `printer`.
Use `target` alone to resume, add `preset` to slice, or use a new `target` with
`source` and `length` to revise. `counts` is `[part, usable, failed]`; `fit` is
`pending`, `failed` or `assembled`. Never infer observations from software.
Check `isError` first, then `structuredContent.status`, `operator` and `next`.
The summary includes the page path, dimensions, selected preset, strict results,
per-job evidence and totals. A failed check returns its evidence, not a tool error.

## Folio sliding media case

```sh
printlint project media "sliding case for 4 SD cards, 4 microSD cards and 2 USB-C drives"
printlint project media
printlint project media-v2 --from media --sd-push 17.5 --rail-gap 0.42
```

Instead of the sentence, use `--design folio` or the complete `request` text in
[the travel case brief](../examples/briefs/usb_sd_travel_case.toml). In MCP, call
`printlint_project` with `{"target":"media","design":"folio"}`. To revise, use
`{"target":"media-v2","source":"media","sd_push":17.5,"rail_gap":0.42}`.
Use a new sibling for each revision. Pass just `target` to resume. Keep the
original folder intact. Do not combine `design`, `request` and `source`.

`printlint.folio` v1 fixes the layout, P1S and PETG. It accepts an SD push
diameter of 15–18 mm (default 16) and a horizontal gap of 0.38–0.55 mm per
rail (default 0.38), to four decimals. Measure your media, including protrusions:
the virtual items are four 24 × 32 × 2.1 mm SD cards, four 11 × 15 × 1 mm
microSD cards and two 18 × 45 × 10 mm drives. The last two types lie crosswise.
Other counts, sizes, attachments and printer presets are not supported.

Open `media/index.html` and keep `design/assembly.md` with the illustrations.
The default closed case measures 109.40 × 77.26 × 13.72 mm. `design/parts.json`
and `design/check.json` cover the two flat, support-free parts and assembly,
including a 90 g geometry budget and no fasteners. The budget alone cannot
verify a compartment. The project separately reads the exported meshes and
poses, checks each support and four side gaps, and tests straight loading with
0.30 mm extra on each side. Cylinders (14/10/13 mm for SD/microSD/USB) test
access from below, not real fingers. `design/fit.json` records these checks and
the full swept volume of the loaded slide, not just endpoints. Generation stops
if a gauge, port or slide is obstructed. Use a manifold3d build with Minkowski
sums. The standalone `check` command does not perform these Folio tests.

The nominal slide covers 110.50 mm, padded by ±0.01 mm in Y and Z, with minimum
gaps of 0.31 mm to the tray and 0.71 mm to the items. Engage the open cap end
from the left and slide right (+X); slide left (−X) to remove. A 1 mm lift
intersects the hooks and 0.8 mm extra closing travel hits the stop. **There is
no latch against opening.** Travel retention and physical fit are untested.

### Prepare a Folio pair for Bambu Studio

Choose the revision you want to slice. For `media-v2` above, run:

```sh
printlint handoff media-v2 studio-pair
printlint handoff media-v2 studio-pair --verify
```

The first command requires a strict pass for the project and both parts.
It creates a **new** folder outside the project. Keep the two unchanged STL
copies and `manifest.json` together, with no other files. The manifest records
the project and design file hashes, P1S/PETG settings, and both labeled SHA-256
digests. If you move the folder, use its new path with `--verify` and the
original project. Neither command updates the project. If verification fails,
stop and prepare a fresh pair from an intact revision.

Import the two filenames printed by the command **separately**. Keep the
`folio-<id>-tray.stl` and `folio-<id>-lid.stl` object names. Check that both
show the same 32-digit hexadecimal ID. Select your exact P1S, plate, nozzle,
and PETG. Keep both parts flat as exported, supports off. Inspect each preview,
including the first layer, rails, and openings, before printing manually.

Each export gets a fresh label to catch mixups. A slicer may drop the names.
The label cannot prove origin or distinguish identical bytes renamed in place:
changing only the SD opening can leave the lid unchanged. This workflow does
not slice, import jobs, send files, or confirm printing or assembly.

Add `--json` for the manifest and instructions. Over stdio MCP, call
`printlint_handoff` with `{"target":"media-v2","directory":"studio-pair"}`
to prepare, then add `"verify":true` to check the same pair without writing.
