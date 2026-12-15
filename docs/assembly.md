# Keep a local assembly sheet

Use a directory with `submission.json` and its part files. Choose a separate,
private build directory that you control. Run the same command to start or resume:

```sh
python -m printlint.assembly box box-build
```

Open `box-build/sheet.html` locally and print it from your browser. It contains the
illustrations, filenames, hardware, design poses and recorded counts. No server,
account or printer is involved. Keep the directory private. The sheet is a
snapshot: rerun the command before using an old copy and reload the page.

The first sheet starts with zero usable parts and fit pending. A drawing, a
static check or a sliced file is not evidence of a print or a successful fit.
The views show geometry, not toolpaths. Quantities come from `parts`, not the
number of bodies or assembly instances. Use the design's own instructions for
joint details, hardware placement and any unspecified assembly order.

## Check a straight insertion before joining the frame

A 78 × 48 × 8 mm display blank fits in the [example frame](../examples/insertion).
Both end positions are clear. A corner projecting 13 mm into the opening
blocks the blank on the way down. From the repository root, compare the two
orders on the same seven printed pieces.

```sh
printlint check examples/insertion --brief examples/insertion/glued.toml --strict --details
printlint check examples/insertion --brief examples/insertion/insert-first.toml --strict
```

The first command exits 1. Corner instance 6 blocks travel between 19 and
29 mm. At 24 mm the overlap is 288 mm³ near (7, 7, 12) mm. The second exits
0 because the corner goes on later. Check that later operation separately.

```toml
[[probes]]
type = "insertion_path"
size_mm = [78, 48, 8]
seated_center_mm = [40, 25, 6]
incoming_offset_mm = [0, 0, 30]
already_in_place = ["rail", "jamb", "ledge", "corner"]
```

Use the full outside dimensions in assembly X, Y, Z order. The blank stays
axis-aligned and moves from the seated center plus the offset, here (40, 25, 36),
to the seated center. Omit `role` on this probe and keep the blank out of
`parts`. Name each printed part's role in `submission.json`. Each listed role
selects every matching file and all its `assembly_instances`, in manifest
order. Match each selected quantity exactly. Indices start at zero.

The whole blank must start beyond a face of the selected group's bounding
box. To catch misplaced coordinates, the path bounds must reach that box
in assembly axes or a selected member's box in its own axes. This allows
a gap beside an angled edge. A stop can block the path well above the seat.
The continuous check uses the placed solids, including both end poses.
Contact is allowed. Any positive overlap blocks insertion. The limits are
256 placements and 500,000 selected triangles counting copies.

The check uses the parsed binary coordinates without a clearance allowance.
At ±90° pitch it combines the outer turns first. Multiples of 15° use exact
arithmetic through the contact test. Other turns use 128 fractional bits
for sine and cosine. If a nonzero residual turn is too small to distinguish
its cosine from 1 at that precision, the check reports an error. An overlap
still blocks insertion when its volume is too small to measure.

Use `--json` or the MCP `printlint_check` tool with the same `target` and
`brief` paths. For each blocker, `hint.surface_interval_mm` gives the first
continuous run where its surface enters the blank. `value` is the overlap
in mm³ at `hint.witness_travel_mm` when measurable. It does not measure the
peak or the volume swept along the path.

A pass covers only this envelope, straight approach and assembly order.
It cannot establish other motions, retention, strength, manufacturing
tolerances or physical assembly. Use `sweep_clearance` for the existing
sampled motion check of a printed part.

## Check whether a printed part can slide out

The [half-lap example](../examples/motion) has a runner that lines up with
an anchor. It can still slide right off. Compare the same assembly before
and after fitting the stop at instance 2.

```sh
printlint check examples/motion --brief examples/motion/lap.toml --strict --details
printlint check examples/motion --brief examples/motion/stopped.toml --strict --json
```

The first command exits 1. Runner 1 slides 14 mm along +Y and clears
anchor 0 by 6 mm, contradicting the request to stop it. The second exits
0. With the stop installed, the runner hits it between 1 and 11 mm even
though both end positions are clear. At 6 mm of travel the solids share
48 mm³ around (15, 10, 6) mm. A separate check confirms removal along −Y.

```toml
[[probes]]
type = "assembly_motion"
moving_instance = 1
fixed_instances = [0, 2]
translate_mm = [0, 14, 0]
intent = "retain"
```

Choose zero-based indices from `assembly_instances` in `submission.json`.
Select one moving copy and list each already installed obstacle once.
Omit `role` in the probe. Give the parts roles in the manifest and match
each selected file's quantity with distinct placements. Other copies of
the same file stay out of this check unless listed. The probe uses the
actual posed meshes, including openings and hooks. Give one nonzero X,
Y or Z displacement in assembly millimetres. Poses can use quarter turns
about X, Y and Z. Orientation stays fixed along the path.

| Intent | What passes |
|---|---|
| `travel` | The full stroke is clear. The part may still be inside the assembly. |
| `remove` | The stroke is clear and the entire moving part passes beyond every selected member along the specified direction. |
| `retain` | A selected member obstructs this path after a valid start. A clear exit contradicts this requirement. |

The check includes both ends and permits exact contact. Any positive
overlap between the moving part and a selected member at the start
fails all three intents. Check the installed members' fit with one
another separately. For an exit, the moving part's trailing coordinate
along the signed direction must go from at
or behind the furthest fixed coordinate to strictly beyond it. The final
difference is `exit_margin_mm`. A zero or negative margin after clear travel
leaves both removal and retention unresolved. Extend the path to test them.
A part already beyond the plane gives an inconclusive result.

For example, the Folio lid slides 100 mm along −X without interference.
It is still 7.5 mm short of passing the tray, and lifting it 1 mm there
hits the hooks. A 110.5 mm slide along −X clears the tray by 3 mm. That
same path passes `remove` and fails `retain`. No such requirement applies
unless you add the probe.

In `--json` or MCP `printlint_check`, read each `assembly_motion` finding's
`hint.status` (`clear_exit`, `clear_short`, `blocked`, `initial_overlap` or
`inconclusive`). Compare the requested `travel_mm` with `clear_travel_mm`,
the distance before the first obstruction from a valid start.
Each entry in `hint.blockers` identifies one copy and its
first positive `interval_mm`. The flags `include_start` and `include_end`
refer to those two bounds. `point_mm` lies inside both parts at
`witness_travel_mm`. If rounding would lose the witness, use the fraction
strings in `exact_witness`. The finding's `location` and `value`, when
available, describe the first blocker's point and instantaneous overlap
in mm³. Later blockers describe the requested path even if an earlier
stop prevents reaching them.

The optional `joining_method` records a short description such as
`"adhesive"`. It is untested and cannot change the result. Neither
hardware inventory nor A002 proximity establishes retention. A blocked
path establishes geometric interference only in that direction. Other
paths, simultaneous motions, friction, flex, loads, wear, manufacturing
variation and safe transport are outside this check.

Use closed, consistently oriented solids. The check works on parsed
binary coordinates with no clearance tolerance. Write displacement
and pose numbers that round-trip through a double without changing
their decimal value. Limits are 16 motion probes per brief,
256 placements per assembly, and 20,000 selected
triangles per path counting copies. A path also has limits of 2 million
projected edge pairs, 16,384 projection cuts, 100,000 combined edge,
surface and interval operations, 8,192 overlapping cells, 128 fractional
bits for inputs and 10 CPU seconds for the geometry sweep. Unsupported
or exhausted checks fail with an input error or inconclusive finding.
Use `sweep_clearance` for sampled motion with rotation and `insertion_path`
for the separate held box.

## Check screw seating at two joints

For the [VESA adapter](../examples/briefs/vesa_adapter_plate.toml), use one
`fasteners` row per joint in `submission.json`. Here each row represents four
identical screws. Match each `joint` name exactly once in the brief.

```json
[
  {"joint": "monitor-75", "kind": "screw", "spec": "M4", "length_mm": 10, "quantity": 4},
  {"joint": "arm-100", "kind": "screw", "spec": "M4", "length_mm": 10, "quantity": 4}
]
```

Append these example dimensions to a copy of the adapter brief. Measure
`length_mm` to the tip and `stack_mm` to the receiver entrance from the
same surface under the seated head. Include any washers. On this 6 mm
plate the inner heads seat 3 mm down, leaving 3 mm of intervening material.

```toml
[[probes]]
type = "fastener_stack"
joint = "monitor-75"
datum = "under_head"
stack_mm = 3
usable_depth_mm = 5
depth_source = "external_limit"
gap_mm = 0.4

[[probes]]
type = "fastener_stack"
joint = "arm-100"
datum = "under_head"
stack_mm = 6
usable_depth_mm = 4
depth_source = "measured_stop"
min_engagement_mm = 2
```

Run `printlint check adapter --brief adapter.toml --strict --details`.
The inner screws would enter 7 mm when seated. At the 5 mm limit they
stand 2 mm proud of the seated envelope, obstructing the 0.4 mm gap by
1.6 mm. A larger gap still leaves them unseated. Changing only the arm
screws to 8 mm leaves this failure. Change the **monitor** screws to 8 mm
to meet the limit. The arm screws can stay at 10 mm.

Use a positive measured stop or a stated maximum insertion. For example,
the [fridge screen](../examples/briefs/fridge_screen.toml) needs an explicit
`external_limit` of 4 mm. The request text, clearance holes, plate thickness
and head recess supply no receiver depth. Only under-head metric screws
with a positive `length_mm` and quantity are supported. Use a bare metric
label such as `M4` or a matching `M4x10`. Countersunk heads and free-text
labels are unsupported.

The JSON and MCP reports give the dimensions and shortfalls in each
finding's `hint`. Omit `gap_mm` or `min_engagement_mm` to leave that
comparison unchecked. With both omitted, only seating affects the verdict.
Engagement here is axial reach into the receiver, capped at the limit.
This check cannot establish thread contact, holding strength or physical fit.

## Record what happened

Record **one action per invocation**. To correct two files, run `--counts`
separately for each one. Repeating an action or combining actions exits 2
without changing the record or sheet.

Use `--counts FILE USABLE FAILED` with the exact file name in the manifest.
Both numbers are **totals**, not increments. In this example the project needs
one body and one lid. The first lid failed and its replacement was usable:

```sh
python -m printlint.assembly box box-build --counts body.stl 1 0
python -m printlint.assembly box box-build --counts lid.stl 0 1
python -m printlint.assembly box box-build --counts lid.stl 1 1
```

If the manifest lists hardware, gather it all and use `--hardware ready`.
Use `--hardware pending` to undo that confirmation. Failed prints never count
toward the required quantity. Correct a mistaken entry by setting both totals
again. If you reject a previously usable part, reduce the usable count too.

Once all pieces and hardware are present, test the fit by hand:

- If the fit fails, use `--fit failed`. Stop rather than forcing the parts.
- After a correction or reprint, try again. Record `--fit assembled` **only**
  after physically assembling and checking the complete build.
- Use `--fit pending` to retract a fit entry. Changing counts or hardware also
  clears fit. Repeating identical totals does not.

For a body or base and lid, check the rim and closing path. The measured
open-tray reference prints both pieces open-side up. Its lid rotates 180°
about X and translates to Z = 29 mm in design coordinates. That is not a
travel distance or a general rule for lids. The sheet reads poses from
`assembly_instances` and gives a general checklist for other assemblies.

## Resume safely

Each run checks a SHA-256 fingerprint of the exact manifest bytes and every
part and instance file before applying saved counts. Even a manifest formatting
change makes the whole record stale. Keep the old directory and choose a new
one for revised files, or use `--restart` to discard all confirmations.
Do not edit inputs during a run. Missing files and malformed records fail
without silently starting over. Even `--restart` refuses a malformed record
or duplicate JSON keys at any level. Keep the original for recovery and
choose a new directory.

The tool locks the local build directory across processes. It atomically replaces
`progress.json` first, then `sheet.html`. If interrupted, rerun without an action
to read the last committed totals and regenerate the sheet. A printed page or
old HTML file is never the source of progress. Use only a trusted local record:
it is not signed and does not independently verify an operator's entries.

## Python API

```python
from printlint.assembly import build_sheet

sheet = build_sheet("box", "box-build")
print(sheet.path, sheet.counts, sheet.printed, sheet.hardware_ready, sheet.fit)
```

`build_sheet(root, work, *, counts=None, hardware=None, fit=None, restart=False)`
returns a `BuildSheet` with the parsed `submission`, input `fingerprint`, HTML
`path`, a file-to-`(usable, failed)` mapping, and operator status. `printed`
means all required usable counts are present, not that the parts fit.
Supply at most one action: `counts=(file, usable, failed)`, `hardware=True` or
`False`, `fit="pending"`, `"failed"` or `"assembled"`, or `restart=True`.

`ChangedInputs` is a `ValueError` for stale or changing inputs. Invalid counts,
transitions, manifests and records raise `ValueError`; filesystem errors may
raise `OSError`. The CLI prints a diagnostic and exits 2 for these errors.
The manifest and record each have a 1 MiB limit. A sheet accepts at most 256
part and instance entries combined. Normal mesh and CAD limits still apply.
