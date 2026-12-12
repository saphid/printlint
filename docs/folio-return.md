# Review a tray and lid from Bambu Studio

Use this offline review to catch a wrong plate, an old lid or an unexpected
setup before you go near a printer. The project stays a vendor handoff.
The review never connects to a device, sends a job or records a print.

## Start with one labeled pair

If you already have a Folio project, skip the first command. Use the same
project and issued folder throughout.

```sh
printlint project media --design folio
printlint handoff media pair
printlint handoff media pair --verify
```

1. In Bambu Studio, import the **labeled tray STL from `pair`** alone.
   Keep its full object name including `.stl`. Keep the exported orientation,
   scale and flat base. Turn off auto-rotation and supports.
2. Select P1S (C12), 0.4 mm standard flow, 0.20 mm Standard, Bambu PETG HF
   in the first slot and Textured PEI Plate. The compatible process can say
   `0.20mm Standard @BBL X1C`. Check the machine selection separately.
3. Slice one plate and save the sliced `.gcode.3mf` outside both folders.
   Clear the plate and repeat for the **labeled lid from the same pair**.
   Studio may suggest an old output name. Save each job to its own file.

## Bring the two files back

Give the tray and lid explicitly. The outer filenames can be anything.
Choose a new report folder in an existing directory outside the inputs.

```sh
printlint folio-return media pair --tray first.gcode.3mf --lid second.gcode.3mf --out review
```

Open `review/index.html`. Each picture links to a larger view drawn from
that job's depositing paths. Lighter lines are higher. Look for the ten tray
openings, both flared rails, the lid hooks and its end stop. Compare the
settings and warnings with Studio. Times are slicer estimates including
preparation for each job, excluding manual changeover.

| Result | What to do |
| --- | --- |
| `consistent` (exit 0) | The two labels, setup, sampled geometry and strict readback agree. Inspect both jobs in Studio and confirm the real setup yourself. |
| `stop` (exit 1) | Read the reason under each affected part. Check the role arguments and pair. If necessary, re-export the original labeled files. Use a new review folder. |
| Input or output error (exit 2) | Check the paths, run `printlint handoff media pair --verify` and choose an unused destination. An earlier report describes only its original inputs. |

Renaming an archive cannot repair a missing internal label. After editing
the design, issue and slice both parts again, even if the lid is unchanged.
For an older or unsupported file you can still run
`printlint inspect first.gcode.3mf --json` or
`printlint check first.gcode.3mf --printer p1s --material petg --strict`.

## What the comparison covers

This route is deliberately narrow. It targets the single-object Studio
02.09.02.65 layout and setup above. The project settings and embedded G-code
must agree on the filament vendor and each wall, infill and support assignment.
With one filament, each assignment can be automatic (`0`) or use slot `1`.
Keep supports off.

The review compares the plate bounding box and area with a low STL section.
The tray is wider at the rails than at the bed.
For each 0.20 mm layer it compares the outer-wall paths with the corresponding
STL section, accounting for line width, first-layer compensation and nozzle
offset. It checks the top deposition height separately from the span between
the first and last layers. Each expected outer wall must stay within 0.05 mm
of a deposited outer wall and vice versa, including at seams. The total wall
lengths may differ by up to 2 mm per layer. The reported `max_wall_error_mm`
is a sampled distance. The coverage check also examines the paths between
samples. This review supports up to 64 layers, with at most 1,024 outer-wall
segments and 1,024 STL section coordinates per layer.

The report is a snapshot. Its SHA-256 values identify the supplied files.
Anyone can change a label. The comparison cannot authenticate the source
revision, catch every edit, qualify an export, confirm available filament or
establish physical print, assembly or fit. No project status or observation
changes. Rerun the review if any input changes.

## JSON and stdio MCP

Append `--json` or call `printlint_folio_return` on `printlint mcp` with
the same five paths and a fresh destination.

```json
{
  "target": "media",
  "pair": "pair",
  "tray": "first.gcode.3mf",
  "lid": "second.gcode.3mf",
  "out": "review-again"
}
```

Read `status` first. A completed review can say `stop` even when the tool
call succeeds. `page`, `report` and `previews` give absolute paths to the
HTML, JSON and available images.
`jobs.tray` and `jobs.lid` hold the individual hashes, preview filenames,
estimates, strict findings and reasons to stop. Preview filenames are relative
to the report. The saved `report.json` keeps the issued manifest and both
reviews together without depending on the original directory paths.
