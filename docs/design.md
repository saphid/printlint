# Design a box with a slip-on lid

For an offline project page, slicer handoff and operator records, start with
[the project command](project.md). The standalone design module runs locally with the
normal printlint dependencies. It does not execute requests, slice, connect to
a printer or establish physical fit.

```sh
python -m printlint.design --help
python -m printlint.design "a box with a lid, inside 80 x 50 x 25 mm" --printer mk4 -o first
```

Read the interpreted dimensions and check status in the terminal. Open
`first/preview.png` for the assembled views and cutaways. **Exit 0** means
strict geometry checks passed. **Exit 1** means the project was generated but
one or more checks failed, including warnings. Review `check.json` before
proceeding. **Exit 2** means invalid input or a file error. Choose a new output
directory for every run, even after a failed check.

The example requests a literal 0.3 mm gap per side. Binary STL can represent
the lid's inner wall at 42.299999237 mm rather than 42.3 mm. The sweep reports
the measured minimum and any coordinate roundoff used in the comparison.
The generator does not enlarge the lid or lower the requested minimum.

## Edit and regenerate

Copy `first/design.json` to `edited.json` outside the project. Change the first
number in `inside_mm` to 90, save, then run:

```sh
python -m printlint.design --from edited.json -o second
```

Both STLs change. The original project stays intact. You can also override
saved settings without editing: `--from first/design.json --wall 3 --clearance 0.5 -o third`.
Only the resolved inputs in `design.json` are read, never meshes, scripts or
check results from a previous run.

| Field | Meaning |
| --- | --- |
| `schema`, `version`, `units` | Keep `printlint.box`, `1`, `mm`. |
| `inside_mm` | Clear length, width, height **when closed**, in that order. |
| `wall_mm` | Common wall, floor and roof thickness (`--wall`, default 2). |
| `clearance_mm` | Lateral gap **per side** (`--clearance`, default 0.3). |
| `engagement_mm` | Depth the skirt slides over the body (`--engagement`, default 8). |
| `printer` | Built-in geometry profile (`--printer`, default `p1s`); checks use PLA. |

Requests must name a box with a lid and give one set of inside dimensions in
mm, separated by `x` or `×`. Outside dimensions, other units, extra features
and alternative sizes are not inferred. Use the flags for additional settings.
The generator limits measurements to 1000 mm and applies the profile's minimum
wall and PLA clearance. Inside dimensions and skirt depth must each be at least
one nozzle width. For a shallow box, shorten engagement so it exceeds the side
gap but does not exceed the body height. If either part is too big, reduce the
dimensions or choose another printer. Fit is per part, allowing XY rotation;
it does not guarantee placement on one plate or qualify a machine preset.

## Check and assemble

`submission.json` declares one `body.stl` (base) and one `lid.stl` (lid). Both
are centered in XY and print open side up on Z=0. For assembly the lid flips
180° about X and moves up by the inside height plus two wall thicknesses.
Follow `assembly.md` for orientation, seating and manual checks. There is no latch.

`inspect.json` records the printed parts. `check.json` includes the native
strict findings and `metrics.lateral_gap_mm`, measured between the exported
wall sections. `brief.toml` requests the full cavity, zero seated surface gap
(the roof rests on the rim), and a vertical removal sweep with zero permitted
overlap and the requested clearance. The sweep samples 20 positions after
seating, starting at a lift of at least the requested gap so the roof can clear
the rim. It is not a continuous-motion proof.

```sh
printlint inspect first --printer mk4 --json
printlint check first --brief first/brief.toml --strict
printlint render first --explode -o exploded.png
```

### Cavity measurement

For a straight tray, `cavity` measures the exported mesh from the inner floor
to the rim. It checks one rectangle in a fixed position and orientation through
the whole depth. A shelf between two openings can reduce the usable space even
if each opening is large enough on its own. The default `tol_mm = 0.15` applies
once to each requested dimension. The comparison uses the unrounded depth.

The probe checks pockets enclosed on the sides between consecutive mesh
vertex heights. It excludes sealed voids and material swept by sloping faces.
It tests both orientations along the edges of the common opening's minimum
rotated bounding rectangle. On irregular shapes it can miss a fit at another
angle or one that starts partway between vertex heights. The reported depth
describes a verified space, which may be smaller than the largest possible one.

The search covers up to 128 height intervals and 4,096 edges per section.
It also limits total work across intersections. If it reaches a limit or
cannot verify a rectangle, the check fails with no measured depth. Check
access, assembly motion and physical fit separately.

## Python API

```python
from dataclasses import replace
from printlint.design import generate, load_design, parse_request

box = parse_request("box with lid inside 80x50x25 mm", printer="mk4")
report = generate(box, "original")
print(report.passed_strict, report.metrics["lateral_gap_mm"])
saved = load_design("original/design.json")
updated = replace(saved, inside_mm=(90, 50, 25))
second_report = generate(updated, "updated")
```

`Box` is an immutable parameter set. Invalid parameters raise `ValueError`;
an existing destination raises `FileExistsError`. `generate` returns a native
`Report` even when a check fails. Use `passed_strict` for the module's exit policy.
