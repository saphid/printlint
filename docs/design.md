# Design a box or an open organizer

For identical measured items, see [the organizer](#fit-an-organizer-to-a-drawer).

## Design a box with a slip-on lid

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

### Edit and regenerate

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

### Check and assemble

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

#### Cavity measurement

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

### Python API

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

## Fit an organizer to a drawer

Suppose you have six flat-bottomed game tiles, each 36 × 26 × 12 mm. You have
120 × 90 × 16 mm available in a drawer and want 0.5 mm of play on each side.
Run the installed module in a directory where `six` and `eight` do not exist.

```sh
python -m printlint.design.organizer --item-mm 36 26 12 --quantity 6 --clearance-mm 0.5 --envelope-mm 120 90 16 -o six
python -m printlint.design.organizer --from six/design.json --quantity 8 -o eight
```

The first tray is 80 × 89 × 14 mm with two columns and three rows. Changing
only the count to eight rotates the tiles 90° in the plane and creates four
columns and two rows in 118 × 80 × 14 mm. The drawer limits, side gaps,
walls and push openings stay the same. Both revisions remain available.

Open `preview.png` to see the tray from above and below. The single solid in
`tray.stl` sits on Z = 0, wells up. Lower each tile straight down until it
rests flush with the rim. **Lift the tray to unload it.** Push a tile up
through its opening from below, then grasp it from above. Allow space for
this outside the drawer. The tray is open, with no lid or retention.

### Editable inputs and layout

`design.json` holds the complete inputs for `printlint.organizer` version 1.
Keep the header, units (`mm`) and material (`pla`). Copy the file to edit
it, or override any input with its flag on `--from`. Regenerate into a new
directory. Choose a filesystem that supports exclusive directory moves
so another save can never take over an existing folder. The generator
reads no meshes, commands or check results from the previous revision.

| Saved field | Flag | Interpretation |
| --- | --- | --- |
| `item_mm` | `--item-mm X Y Z` | Bounding dimensions of one rigid rectangular item. Z stays upright. |
| `quantity` | `--quantity N` | 1–32 identical items, one per well. |
| `clearance_mm` | `--clearance-mm C` | Gap on **each** of the four sides. No extra depth. |
| `envelope_mm` | `--envelope-mm X Y Z` | Maximum loaded dimensions along the drawer axes. Reserve any drawer clearance yourself. |
| `wall_mm` | `--wall-mm W` | Outer wall, shared divider and floor thickness, default 2. |
| `push_mm` | `--push-mm D` | Clear diameter for a round pusher under each item, default 14. |
| `printer` | `--printer NAME` | Built-in geometry profile, default `p1s`. |

The first four rows are required when starting a tray. Lengths can be up
to 1000 mm with at most three decimal places. The printer profile sets
the minimum wall thickness. Item dimensions, envelope dimensions and push
diameter must each be at least one nozzle width. PLA sets the minimum
gap. A push opening must leave at least the profile's
minimum wall width of support on every side even if the tile slides to a wall.

Each well adds twice the gap to the item's X and Y. Adjacent centers are one
well plus one divider apart. One more wall completes each outer dimension.
The loaded height is the item height plus the floor. The solver tries
uniform grids in both XY orientations and checks each bounding rectangle
against the printer bed with XY rotation. It minimizes the longest side,
then footprint area, then prefers unrotated items and more columns. A
partial last row ends at the last well. Mixed orientations and stacking
are outside this search.

For example, the following request exits with code 2 and creates no tray.
At most nine tiles fit this envelope with those gaps and walls.

```sh
python -m printlint.design.organizer --from six/design.json --quantity 10 -o ten
```

### Read back the STL

Exit 0 means the export passed the organizer measurements and strict
Printlint checks. Exit 1 keeps a revision with strict findings for review.
Exit 2 means invalid input, failed measurement or a file error. Resolve the
problem before using the tray. Geometry checks cannot establish physical
fit, finger reach or print quality.

`check.json` includes the native checks from `submission.json` and
`brief.toml`. The standard `dims` and `cavity` probes check the outer limits
and one cavity. During generation, `metrics.organizer.layout` records the
chosen grid and `metrics.organizer.measured` reports **every** well from
the exported mesh. Side gaps are ordered −X, −Y, +X, +Y. The measurement
requires vertical sides and exactly three heights so sections through
the floor and walls cover the full travel. It checks wall and divider
thickness, the rectangular insertion path, remaining support and the clear
circle inside each 24-sided push opening. Comparisons allow 0.0001 mm for
binary STL coordinates.

### Organizer Python API

```python
from dataclasses import replace
from printlint.design.organizer import Organizer, generate, load_design, measure, solve

saved = load_design("six/design.json")
draft = replace(saved, quantity=8)
layout = solve(draft)  # no file writes
print(layout.outer_mm, layout.centers_mm)
report = generate(draft, "eight-from-python")
print(report.passed_strict)
print(measure(draft, "eight-from-python/tray.stl")["wells"][0])
```

Editors can round-trip an immutable `Organizer` through `to_dict()` and
`Organizer.from_dict(data)`. Call `solve` to validate feasibility before
export. Invalid inputs, impossible layouts and measurement failures raise
`ValueError`. Existing destinations raise `FileExistsError`. This standalone
module uses the installed Printlint dependencies and works offline.
