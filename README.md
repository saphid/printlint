# printlint

printlint checks a 3D model before you print it and tells you what is likely to go wrong: overhangs that will sag without supports, walls too thin for your nozzle, a base with too little contact with the bed, pieces that start in mid-air, and parts too big for your printer. It shows where each problem is on the model, so you can fix it before you waste filament.

- **[Check a file](#try-it)** with the PyPI release (0.7.0). Check a model before slicing or G-code afterwards.
- **[Make a fitted box or a sliding media case](#create-a-design-from-source)** with the development build (`0.8.0.dev0`). The release has no project commands.

![printlint result for an example part: a red marker on an overhang that needs support, yellow markers on thin fins that may snap](docs/images/owl-check.png)

*An example part from this repo (`blocky_primitive_owl.stl`), checked for a Bambu A1. The red dot marks an unsupported overhang under the big block. The yellow dot marks a thin fin that may snap. The top row shows the part from four sides; the bottom row shows it from above, from below (the face on the bed), and cut through the middle twice. In the cut-through views, dark red is just the cut surface, not a problem.*

It works on the files you already have: STL, 3MF or OBJ from any design tool (Fusion, Onshape, Tinkercad, OpenSCAD, Blender) or from a download site. It is free and open source (MIT license), and it runs on your own computer without uploading anything.

## Create a design from source

On GitHub, choose **Code → Download ZIP** on the main branch. Unzip it and open a terminal in the folder containing `pyproject.toml`. With Python 3.11 or newer, create a fresh virtual environment to keep this install separate.

- **macOS or Linux** — run `python3 -m venv .venv`, then `source .venv/bin/activate`.
- **Windows PowerShell** — run `py -m venv .venv`, then `.\.venv\Scripts\Activate.ps1`.

Run `python -m pip install .` (include the dot). Keep this terminal open and move to an empty folder **outside the source tree** so Python uses your installation. Run the [offline installation check](#check-your-installation) before you start.

### Check your installation

```sh
python -m printlint.doctor
```

Look for `0.8.0.dev0` on the first line and `project`, `handoff` and `folio-return` under **CLI commands**. Earlier source copies also said `0.7.0`, so use the listed commands and tools to tell what you can do. If the shell finds a different copy, use `python -m printlint` in place of `printlint`, including `python -m printlint mcp`. For an already connected assistant, check its own `tools/list`.

The check runs locally. It tries Tk on a local desktop and looks for optional STEP packages and slicers for filament estimates. It sends nothing and runs no slicer. Detection alone cannot verify a particular slicing preset. Missing optional components are tips. An installation error gives a named error and exit code 1. Add `--json` for a machine-readable report including rule IDs.

**No doctor module, or trouble importing printlint?** PyPI 0.7.0 predates this check. In the source folder, keep the virtual environment you want to check active and run `python -I printlint/doctor.py`. This uses the check from the folder and inspects the environment's installation, even if it is the public release. Without a source copy, use `printlint --version` and `printlint --help` to see the installed commands.

### Make a box with a fitted lid

The [offline fitted-box editor](docs/editor.md) handles geometry and revisions only. On a graphical desktop with Tk, run `python -m printlint.editor` in the activated source environment. PyPI 0.7.0 does not include the editor.

The command-line example below uses the same source install and works without a display or Tk.

```sh
printlint project box "a box with a lid, inside 80 x 50 x 25 mm" --printer mk4
```

Open **`box/index.html`** locally to check the closed dimensions and get both STLs. No server, account or slicer is needed. The box uses PLA limits. `--printer mk4` selects a profile for geometry checks only. Change it for your printer or omit it for a generic bed.

With a named printer profile, [try the fit on a small sample](docs/fit-sample.md) first. The source-only `printlint.fit_sample` tool makes one small body and lid C. Reuse the body to try other lids. You still need to test the full-size fit.

**Prepare two jobs locally** only for an Original Prusa MK4 without Input Shaper (non-IS). The preset requires a 0.4 mm nozzle, `0.20mm QUALITY @MK4 0.4`, `Prusament PLA @PG` and [PrusaSlicer 2.7.2 with the PrusaResearch 1.11.12 bundle on Linux](docs/slicing.md).

```sh
printlint project box --preset mk4-quality-pla
```

printlint runs PrusaSlicer and independently checks the body and lid G-code. Reload `box/index.html`. Under **Parts and preparation**, open each part's toolpath preview and **Readback** report. Stop if either job needs review. For any other setup, slice the STLs separately, open side up, in your printer's slicer.

To resume, run `printlint project box` and reload the page. [Revise the box, record prints and test the fit](docs/project.md).

### Make a sliding media case

```sh
printlint project media "sliding case for 4 SD cards, 4 microSD cards and 2 USB-C drives"
printlint project wider-ports --from media --sd-push 17.5 --rail-gap 0.42
```

Open `media/index.html` for the original [Folio](docs/project.md#folio-sliding-media-case) or `wider-ports/index.html` for the revision. Both show the loading map, part checks, slide clearance and assembly steps. The hooks resist lifting, but there is no latch to prevent sliding open.

Folio is for **manual slicing in Bambu Studio with a P1S and PETG**. Copy the revised tray and lid to a new folder, then verify that same pair.

```sh
printlint handoff wider-ports studio-pair
printlint handoff wider-ports studio-pair --verify
```

`--verify` checks the labeled STLs against `wider-ports`. Stop if it fails. [Import the tray and lid from `studio-pair` separately](docs/project.md#prepare-a-folio-pair-for-bambu-studio). Keep the matching ID in both names. Check the printer, nozzle, plate and filament, then slice and inspect both previews in Studio. The handoff does not check the sliced jobs.

## Try it

To check a file with the released package, type commands in a terminal window (PowerShell on Windows, Terminal on macOS and Linux). You need Python 3.11 or newer. Follow the steps for your computer, then go on to step 2.

**1. Install printlint.**

<details open>
<summary><b>Windows</b></summary>

1. Get Python. In PowerShell, type:

   ```powershell
   winget install Python.Python.3.13
   ```

   Or download the installer from [python.org](https://www.python.org/downloads/windows/). Then close PowerShell and open it again so it finds the new Python.

2. Install printlint with the `py` launcher that comes with Python:

   ```powershell
   py -m pip install printlint
   ```

3. Type `printlint --version`. If PowerShell says **"printlint is not recognized"**, the folder pip put `printlint.exe` in is not on your PATH (pip prints a warning that names the folder). You can type `py -m printlint` for the file checks below, for example `py -m printlint check part.stl --printer a1`. Or install it with [pipx](https://pipx.pypa.io/), which sets up the PATH for you: `py -m pip install --user pipx`, then `py -m pipx ensurepath`, open a new PowerShell, and `pipx install printlint`.

</details>

<details>
<summary><b>macOS</b></summary>

1. Get Python. With [Homebrew](https://brew.sh/), type `brew install python`. Or download the installer from [python.org](https://www.python.org/downloads/macos/). Check it with `python3 --version`.
2. Install printlint. Homebrew's Python refuses a plain `pip install` with **"error: externally-managed-environment"**, so use [pipx](https://pipx.pypa.io/):

   ```sh
   brew install pipx
   pipx ensurepath
   pipx install printlint
   ```

   Open a new Terminal window afterwards. With the python.org installer, `python3 -m pip install printlint` also works.

</details>

<details>
<summary><b>Linux</b></summary>

1. Most distributions already have Python 3. Check with `python3 --version`; if it is older than 3.11 or missing, install your distribution's `python3` package (for example `sudo apt install python3` on Debian and Ubuntu).
2. Install printlint with [pipx](https://pipx.pypa.io/). A plain `pip install` on recent distributions such as Ubuntu 24.04 stops with **"error: externally-managed-environment"**; pipx avoids that. On Debian or Ubuntu:

   ```sh
   sudo apt install pipx
   pipx ensurepath
   pipx install printlint
   ```

   Open a new terminal afterwards.

</details>

Check it worked with `printlint --version`. To update the public release later, use `pipx upgrade printlint` (or `py -m pip install --upgrade printlint` on Windows). For project commands or the editor, use the [separate source install](#create-a-design-from-source).

**2. Check a model.** Type `printlint check`, then a space, then drag your STL file into the terminal window (this types its full path for you), then add your printer:

```sh
printlint check part.stl --printer a1
```

Printer names include `a1`, `a1mini`, `p1s`, `p2s`, `x1c`, `mk4` and `ender3`; `printlint profiles` lists them all (see also [Questions](#questions)). The defaults are `p1s`, PLA and a 0.4 mm nozzle. Check the profile on the first line and use `--printer`, `--material petg` or `--nozzle 0.6` to change it. In the commands below, replace `part.stl` with your file (drag it in again).

This is the real output for the example part in the picture:

```text
FAIL: 1 problem, 2 warnings | Profile: a1 / pla / 0.4 mm nozzle
FAIL P005 blocky_primitive_owl.stl: 1412 mm² (about 38 x 38 mm) of the underside may sag without support. It is a flat ledge sticking straight out, near the bottom of the part (12 mm above its base), in the middle [file: X 0, Y 0, Z 12].
     Fix: Enable supports in your slicer, or try a new orientation and recheck: printlint orient blocky_primitive_owl.stl --printer a1 -o blocky_primitive_owl_oriented.stl
WARN P003 blocky_primitive_owl.stl: Only 7% of the footprint touches the bed. This 92 mm part may wobble.
     Fix: Add a brim in your slicer to widen the first layer.
WARN P008 blocky_primitive_owl.stl: A thin section (1 mm thick, 8 mm wide) may snap along a layer line, at the top of the part (87.9 mm above its base), toward the left (seen from the front) [file: X -11, Y 2, Z 88]. Another one is at the top of the part, toward the right.
     Fix: Make it thicker or add a small brace where it joins the part.
Something unclear or wrong? Run: printlint feedback
```

**How to read it.** Start with the first `FAIL` and its `Fix:`. Here, the ledge needs support. `FAIL` means a check did not pass, not that the print is certain to fail. `WARN` marks something to review. Warnings come last and only block a pass with `--strict`. Look up a code such as `P005` with `printlint rules`.

Left and right match the picture's **Front Elevation**. From above, the front is at the bottom of the picture (low Y) and left is low X. The brackets give the spot in millimetres in the model file, or on the bed for G-code. A dot marks the reported location, not every similar spot. The brim advice concerns the whole base, so it has no dot.

Use `--details` for exact measurements and limits. For scripts, `--json` and MCP return `passed` for the selected mode, including `--strict` (MCP `strict: true`). The CLI exits `0` for a pass, `1` for a failed check and `2` for invalid arguments or configuration. The structured `score` tracks the fraction of error-level checks passed, not the chance of a good print. Warnings can fail a strict check even with a score of 10.

If the model is saved above the bed, `P003` reports the offset and how much of the base would touch the bed at Z=0. Not all slicers correct the offset, so it still fails. `printlint orient part.stl --seat -o part_on_bed.stl` moves the whole file along Z only, without rotating it or changing X or Y. It cannot lower one floating piece independently. Check the copy again with the same printer and bed settings: meeting the contact minimum does not guarantee adhesion.

If the output is unclear or seems wrong, the last line points to [Feedback](#feedback).

**3. Get the picture** with the problems marked. `--from-check` runs the check first; `-o` names the image file it writes in the current folder:

```sh
printlint render part.stl --from-check --printer a1 -o issues.png
```

If the model is a decorative download that you plan to print with tree supports, add `--advisory`, for example `printlint check part.stl --printer a1 --advisory`. Overhangs, thin walls and mid-air pieces then show as warnings, not failures.

## Use it with an AI assistant

If an AI assistant writes or edits your models for you (for example Claude making a part as code, or a CAD script), it can run printlint itself. MCP (Model Context Protocol) is a standard way to give an AI assistant extra tools. printlint includes an MCP server, so the assistant can check its own design, see where the problems are, fix them, and check again before you print.

For file checks, [install the release](#try-it) and add printlint to your assistant.

**Claude Code** (one command):

```sh
claude mcp add --scope user printlint -- printlint mcp
```

**Claude Desktop**: open Settings, then Developer, then Edit Config. This opens `claude_desktop_config.json`, which is at:

- Windows: `%APPDATA%\Claude\claude_desktop_config.json`
- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Linux: `~/.config/Claude/claude_desktop_config.json`

Add printlint and restart Claude Desktop:

```json
{
  "mcpServers": {
    "printlint": {
      "command": "printlint",
      "args": ["mcp"]
    }
  }
}
```

**Cursor**: add the same `mcpServers` block to `~/.cursor/mcp.json` (all projects) or `.cursor/mcp.json` (one project).

If the assistant says it cannot start printlint, replace `"printlint"` with the full path that `which printlint` (macOS, Linux) or `where printlint` (Windows) prints. On Windows, after `pipx install printlint`, `where printlint` prints a path like `C:\Users\you\.local\bin\printlint.exe`. In the JSON file, write every `\` twice:

```json
"command": "C:\\Users\\you\\.local\\bin\\printlint.exe",
```

If you installed with `py -m pip` and `where printlint` finds nothing (the "not recognized" case above), use `"command": "py"` and `"args": ["-m", "printlint", "mcp"]` instead.

Then ask, for example: "Check this part with printlint for my A1 before I print it." The assistant gets check, inspect (sizes, weight, bed contact), render (the picture), orient (suggest a print orientation or move the part to Z=0), rules, profiles and feedback (a pre-filled issue link that opens and posts nothing). For `project` and `handoff`, point the assistant to the executable in the [source environment](#create-a-design-from-source).

There is also an Agent Skill, a short instruction file that tells an assistant when to run printlint and how to read the results. Setup for Claude Code, Codex and Hermes Agent is in [Agent Skill and MCP Setup](#agent-skill-and-mcp-setup).

## Questions

**Which printers are built in?** File checks have profiles for Bambu Lab P2S (`p2s`), P1S (`p1s`), X1C (`x1c`), A1 (`a1`) and A1 mini (`a1mini`), Prusa MK4 (`mk4`), Creality Ender-3 (`ender3`), Voron 2.4 350 (`voron24_350`), and a `generic` 220 mm printer. `printlint check` defaults to `p1s`. For other printers, give your bed size with `--bed 220x220x250` or write a [custom profile](#custom-printer--material-profiles).

**Which materials?** For file checks, use `--material` to select `pla` (the default), `pla_silk`, `petg`, `asa`, `abs` or `tpu`. Each has its own limits for overhang angle, bridge length and the gap moving parts need.

**Which files can it read?** `.stl`, `.3mf` (including files with several objects or colours) and `.obj`. STEP files (`.step`, `.stp`, which Fusion and most CAD programs export) work after `pip install "printlint[cad]"`. It can also check sliced files: `.gcode`, and Bambu Studio's `.gcode.3mf`.

**Does it replace my slicer?** No. The PyPI release checks models for thin walls, weak spots, poor bed contact and moving parts that may fuse. It can check sliced files for mismatched settings, missing brims and wasted filament. With `--slicer auto`, it can run an installed slicer to estimate filament use without saving a print job.

The source build can run local PrusaSlicer to save and check two jobs for the [qualified non-IS MK4 setup](#make-a-box-with-a-fitted-lid). Inspect the body and lid previews in `box/index.html`. For other setups, slice and review each preview in your printer's slicer. Check the actual printer, plate, nozzle and filament. **You start each print.** printlint never sends a job to a printer.

**Does it check the part the way I placed it in the slicer?** No. It checks the model exactly as it is saved in the file: in that orientation, and with its lowest point expected at height zero (a model that floats above zero fails `P003`). If you will turn the part in the slicer, turn it in your design tool first, or let `printlint orient` write a turned copy, then check that copy. In a `.3mf` with several objects, each object keeps the position it has in the file.

**What does it not know?** A model check cannot see later edits in your slicer. A sliced file only reveals the settings and paths it contains. A `PASS` or a `checked` project cannot guarantee that every detail survived slicing, that the print will succeed or that the parts will fit.

**Can it fix the model for me?** `printlint orient part.stl --printer ender3 -o part_oriented.stl` looks for a pose that fits the selected bed and has enough contact. It may keep the original orientation or find no suitable pose. Keep the original: 3MF exports preserve geometry and object names, not slicer project settings. Use STL, OBJ or 3MF for a copy you can recheck, not PLY. Run `printlint check part_oriented.stl --printer ender3` to see what still needs attention.

## Feedback

Something in the output confusing, a result that looks wrong, or printlint will not install? Tell us, in plain words. After a check, type:

```sh
printlint feedback
```

Choose the kind of feedback, decide whether to include your last check, and describe the problem in one line. Review the preview in your terminal. It includes the printlint, OS and Python versions. Press Enter to cancel, or type `y` to open the form.

**Opening the link sends the previewed fields to GitHub**, even before you sign in. Only clicking **Create** on GitHub posts a public issue. You can edit the form first. Check the preview for private details, including file names. The link itself contains the fields, so treat it like the report. printlint never uploads your model. You can drag it into the issue yourself.

- `printlint check part.stl --printer a1 | printlint feedback` prints a preview and link. So do `--no-open` and noninteractive runs. No browser opens. If a browser fails to open after you say yes, you get the link instead.
- Long reports are shortened. Nothing goes to your clipboard. To keep the scrubbed text yourself, pipe the check into `printlint feedback --save-output report.txt`. Review the new file before attaching it. Existing files are never overwritten.
- `printlint feedback --last` uses the most recent text check from the past 24 hours. The user cache holds one shortened command, up to 6,000 characters of report text, a timestamp, version and a fingerprint to match recent pipes. printlint removes recognized folders and user and computer names **before** saving. A new check replaces the old entry; JSON checks do not save reports.
- After a check with problems, printlint prints one reminder line. Add `--no-feedback-hint`, or set `PRINTLINT_NO_FEEDBACK_HINT=1`, to turn it off.

Or open an issue form directly: [new issue](https://github.com/saphid/printlint/issues/new/choose) (confusing output, wrong result, install or run problem, or an idea).

## Reference

Contents: [Install](#install) · [All Commands](#all-commands) · [Epistemic Tiers](#epistemic-tiers) · [Enforced Rules](#enforced-rules) · [Typed Briefs, Probes & Profiles](#typed-briefs-probes--profiles) · [SolidCraft MCP + printlint MCP](#solidcraft-mcp--printlint-mcp) · [Agent Skill and MCP Setup](#agent-skill-and-mcp-setup) · [Blinded Judging & Benchmarks](#blinded-judging--benchmarks)

printlint is CAD-engine-agnostic: it checks the exported mesh, so it works the same whether the model came from `build123d`, CadQuery, SolidCraft, OpenSCAD, Blender, Fusion or an LLM coding agent. It also checks parametric CAD submissions against a typed task brief, and sliced G-code (`.gcode`, `.gcode.3mf`). Rules live in code with explicit epistemic tiers, not in prose checklists.

### Install

```sh
pip install printlint   # or: pipx install printlint
# with optional STEP/STP (.step/.stp) B-rep support (build123d):
pip install 'printlint[cad]'
```

STEP files are linted when passed directly or declared in `submission.json` (never auto-discovered). They are tessellated (turned into a triangle mesh) at 0.05 mm chord deviation in an isolated child process, with a 16 MiB file limit and a 120 s time limit, plus a 6 GiB address-space limit on Linux only. They are not passed to external slicers.

For projects, follow [Create a design from source](#create-a-design-from-source). For a pinned release or editable install, see [Contributing](#contributing).

### All Commands

```sh
# 1. Universal printability check on any STL/3MF or directory (no brief needed)
printlint check part.stl
printlint check part.stl --printer a1mini --material pla_silk --nozzle 0.4
printlint check part.stl --details   # also print each finding's exact measurements and limit
printlint check decorative_model.3mf --advisory   # or --mode advisory (P005/P006/P007 -> warnings)

# 2. Check a CAD submission against a typed task brief + clean rebuild verification
printlint check ./my_mount --brief examples/briefs/vesa_adapter_plate.toml --rebuild

# 3. Inspect exact geometry metrics (extents, volume, mass, bed contact, overhangs, islands)
printlint inspect part.stl --json

# 4. Render a deterministic Z-buffered 8-view contact sheet (plate, cutaways, assembled & exploded)
printlint render ./my_case -o preview.png --explode
printlint render part.stl --from-check -o issues.png   # mark every failing finding's location

# 5. Readback-lint sliced G-code or multi-plate .gcode.3mf (G2/G3 arcs, scarf seams, AMS, drift, aux-fan, heat-creep)
printlint check model.gcode.3mf --printer p2s --material pla_silk
printlint check model.gcode.3mf --printer p2s --plate 2   # one plate of a multi-plate job

# 5b. Try a suggested print orientation (.stl/.obj/.ply/.3mf; 4x4 transform, quaternion and Euler angles in --json)
printlint orient part.stl -o part_oriented.stl --json
printlint orient part.stl --seat -o part_on_bed.stl   # keep the orientation, only move it onto the bed (Z=0)

# 6. List every enforced rule (with epistemic tier) and built-in profiles
printlint rules
printlint profiles

# 7. Run as a zero-dependency MCP stdio server for any MCP-compatible LLM agent
printlint mcp

# 8. Report something confusing or wrong (opens a pre-filled GitHub issue; nothing is sent until you submit it)
printlint check part.stl --printer a1 | printlint feedback
printlint feedback --last --kind wrong -m "P003 flags a part that printed fine" --no-open
```

For each G-code plate, `print_time_s` uses the first valid source in this order: `total estimated time`, PrusaSlicer's normal-mode or unqualified `estimated printing time`, the plate's `slice_info.config` prediction, then `model printing time`. Multi-plate reports sum available estimates and return `null` if none are available.

The layer count, estimated layer height, and G005 cooling check exclude labelled startup primes once printing begins. The prime paths stay visible even when they share a height with a printed layer. Skirt, brim, and support moves count toward their layers.

An empty object declaration preserves the name and ends an earlier startup label. A fresh prime can still follow it. Outside a machine start block, printlint compares complete extrusion paths across travel, extruder resets and unretractions. A close parallel return at the same height can be a second prime pass when the tool, path and extrusion match. Straight passes may span multiple moves. If the return cannot be confirmed within 64 more lines, its first move counts toward the print.

Unlabelled deposition counts even before a late perimeter label. A matching Z marker and perimeter label on the same continuous wall confirm its earlier strokes and preserve the heater targets at the first stroke. Layer markers accept trailing comments, including `;LAYER_CHANGE ; first layer` and `;Z:0.2 ; first layer`. Cura’s numbered layers and named meshes also mark print boundaries. Settings such as `layer_change_gcode` and `LAYER_COUNT` do not start a layer.

### Epistemic Tiers

Every check declares *how* we know it is true so exact physical laws aren't mixed up with folk wisdom:

| Tier | Label | Meaning | Default Severity |
|---|---|---|---|
| **1** | `T1:math` | Mathematical / geometric identity (watertight 2-manifold, bed containment at any yaw, `Z=0` seating, zero mid-air slice islands, zero assembly overlap, static CoM/tip angle, exact probes) | `error` |
| **2** | `T2:slice` | Layer-stack or real slicer ground truth (two-sided bridge vs cantilever overhangs, opposing-wall thickness, sliced/estimated mass, G-code arc connectivity & start/end sequences) | `error` |
| **3** | `T3:empirical` | Printer/material/nozzle-dependent advisories (slender bed footprint needing brim, enclosed-chamber heat creep, fast layer cooling, assembly mating gap) | `warning` (use `--strict` to gate) |

#### Enforced Rules

| ID | Tier | Scope | What It Checks |
|---|---|---|---|
| `M001` | T1 | universal | Declared mesh files exist and load within safety caps (`<= 50 MiB`, `<= 500k` faces; raise the face cap for trusted files with `--max-faces`) |
| `M002` | T1 | `--rebuild` | Re-running `model.py`, `model.scad`, or `rebuild_cmd` reproduces every mesh (`<= 1%` volume, `<= 0.5 mm` extents) |
| `M003` | T1 | universal | Warns on undeclared printable mesh files sitting outside `submission.json` |
| `P001` | T1 | universal | Closed, consistently wound topological 2-manifold solid with positive volume (`manifold3d`); reports degenerate zero-area triangles |
| `P002` | T1 | universal | Fits usable printer bed volume at **any XY yaw** (diagonal placement supported) |
| `P003` | T1/T3 | universal | Seated flat on `Z = 0` with adequate bed contact; warns when slender footprint needs a brim and flags tilted nearby base faces |
| `P004` | T1 | universal | Connected body count equals declared `bodies` (default 1; `>1` for print-in-place) with zero floating bodies; multi-object `.3mf` scenes preserve per-object structure |
| `P005` | T2 | profile | Unsupported overhangs & cantilevers past profile angle (true two-sided bridges `<= max_bridge_mm` exempt; warning with `--supports` or `--advisory`) |
| `P006` | T2 | profile | Corner-filtered opposing-wall thickness meets `min_wall_mm`, reporting exact `[x, y, z]` of thinnest region (warning with `--advisory`) |
| `P007` | T1 | universal | Zero mid-air local Z-minima (layer-by-layer slice connectivity proof; warning with `--supports` or `--advisory`) |
| `P008` | T3 | universal | Advisory for narrow Z-loaded necks (`< 15 mm²`) and slender cantilevered clips/fingers prone to flexing or layer delamination |
| `P009` | T1 | universal | Separate bodies (print-in-place shells, multi-object 3MF/STEP solids) keep at least the material's `min_clearance_mm`, so hinges and gears do not fuse (no brief needed) |
| `S001` | T1 | brief | Printed piece count `<= max_pieces` |
| `S002` | T2 | brief | Estimated mass (slicer's estimate with `--slicer` when available, otherwise shell+infill model) `<= max_mass_g` |
| `S003` | T1 | brief | Fastener count `<= max_fasteners` (counts primary screws/bolts/pins by default; `fastener_mode = "all"` counts nuts/washers/inserts too) |
| `A001` | T1 | universal | Assembled `assembly_instances` overlap `<= 1 mm^3` pairwise and match declared part counts (static pose; use `sweep_clearance` for trajectories) |
| `A002` | T3 | universal | Assembly instances form one group through neighbors with surface gaps of at most 3 mm. The ends of a chain can be farther apart. Proximity does not prove contact, attachment or retention. |
| `C001` | T1/T3 | brief | Free-standing CoM inside footprint (supports `use_rotate_deg` and `load_point_mm`) + static tip-over angle check |
| `G001–G013` | T1–T3 | gcode | Sliced `.gcode` / multi-plate `.gcode.3mf` bounds & exclusion zones, start/end sequences, G2/G3 arc layer connectivity (layers follow slicer `; Z_HEIGHT:` / `;Z:` markers, so scarf-seam ramps stay in one layer), enclosed heat-creep (active chamber cooling aware), min layer time, AMS-aware tool changes (`--multicolor`), non-planar XYZ extrusion, slicer/profile drift (printer ID/nozzle/material), aux-fan proximity, and AMS/plate preflight: incompatible mixed materials (G010), flush + prime-tower waste (G011), bed plate type vs material and bed temperature (G012), and missing brims (G013) |

**G008 has two severities.** The catalog lists `error`, the highest severity. A printer or nozzle mismatch is an error when you explicitly selected that printer or nozzle, otherwise a warning. A custom printer's `base` identifies the hardware; `name` is only a nickname. A filament family mismatch is a warning. A missing `printer_model_id` in a plate's `slice_info.config` also warns: printlint cannot verify that ID, even if another field names the model. That alone is not a mismatch. Check the selected printer in the slicer and re-slice if it is wrong.

PyPI 0.7.0 can accept zero density for a used filament slot and report 0 g even with `--strict`. In the source build, an invalid `filament_density` for a used slot is a G008 error even if the printer ID matches. Reload the inherited printer and filament presets, verify a positive, finite density and slice again. The affected plate and archive report `null` for `filament_g`, `flush_g` and `prime_tower_g` rather than substituting a default or summing only good plates. Individual `filaments[].used_g` values are slicer declarations, not verified weights. Missing density, unused slots and a smaller printable area alone do not trigger this error.

### Typed Briefs, Probes & Profiles

See [`examples/briefs/`](examples/briefs/) for full task briefs. Available `[[probes]]` types:

- `hole_pattern` — slab-aware through-hole pattern (`pitch_mm = [x, y]` or `[x]`, `dia_min..dia_max`, plus optional same-face `recess_dia_min` / `recess_depth_min`)
- `fastener_stack` (source build) — checks screw seating, obstruction beyond a gap and any declared minimum engagement. See [two separate adapter joints](docs/assembly.md#check-screw-seating-at-two-joints).
- `dims` — orientation-agnostic `min_dims_mm` / `max_dims_mm` and/or axis-specific `min_z_mm` / `max_z_mm`
- `top_rest` — top load-rest footprint & curvature check (`min_len_mm`, `min_width_mm`, `max_flat_frac`)
- `curved_face` — cylindrical curvature / sagitta verification on a specified face (`face`, `bend_axis`, `radius_mm`, `min_sagitta_mm`, optional `max_residual_mm`)
- `cavity` — checks that one rectangle stays clear through the requested depth, `min_size_mm = [lx, ly, lz]`. The default `tol_mm = 0.15` applies once per dimension. See [what the probe can verify](docs/design.md#cavity-measurement).
- `clearance` — verifies minimum surface gap (`min_mm..max_mm`) between print-in-place bodies or two assembled roles
- `sweep_clearance` — verifies zero collision (and optional `min_clearance_mm`) along a discrete translation/rotation insertion or removal trajectory against stationary roles (including liners/keepers)

#### Custom Printer / Material Profiles

Pass `--printer`, `--material`, `--nozzle`, `--layer-height`, `--bed WxDxH`, or `--profile my_printer.toml`:

```toml
[printer]
base = "p1s"
bed_mm = [256, 256, 256]
bed_margin_mm = 5.0
enclosed = true

[material]
base = "pla_silk"
max_overhang_deg = 48.0
max_bridge_mm = 18.0

[process]
nozzle_mm = 0.4
layer_height_mm = 0.16
wall_loops = 4
```

#### Multi-Object `.3mf` & Advisory Mode

- **Multi-object & multicolor `.3mf` scenes**: `printlint` preserves named objects and scene transforms. It checks each object for `P001` and checks for pairwise overlaps (`> 0.1 mm^3`). Nearby objects within 0.5 mm can share a composite for seam analysis, but proximity does not prove support. For `P003` and `P004` a raised body needs a chain of physical contacts to the bed. Disjoint parts get individual labels (`model.3mf::part_name`), and `P002` also checks the whole plate.
- **CAD vs Advisory mode (`--mode cad|advisory` / `--advisory`)**: Default `--mode cad` enforces strict CAD printability. Pass `--advisory` (or `--mode advisory`) for decorative MakerWorld/Printables downloads intended to be sliced with tree supports: Tier-1 geometric identities (`M001`, `P001`–`P004`) remain hard errors, while `P005` (overhangs), `P006` (thin walls), and `P007` (floating islands) downgrade to warnings.

#### Optional Slicer Ground Truth (`--slicer`)

For a slicer's filament estimate, run `printlint check part.stl --slicer auto --json`. Look for `metrics.est_total_mass_g` and `metrics.mass_source`. Both builds discard the temporary job. If no slicer estimate is available, `auto` falls back to the model estimate. Selecting `prusa`, `orca` or `bambu` explicitly reports an error if that slicer is missing.

printlint looks for `prusa-slicer`, `orca-slicer` or `bambu-studio` on your PATH, in `/Applications` on macOS, and in PrusaSlicer's default `C:\Program Files\Prusa3D\PrusaSlicer` folder on Windows. For OrcaSlicer or Bambu Studio on Windows, add their install folder to PATH.

#### SolidCraft MCP + `printlint` MCP

Parametric CAD agents can pair **SolidCraft MCP** (authoring, parameter updates, and print-face export) with **`printlint` MCP** (`printlint mcp`) in a tight edit-verify loop:

1. **Author & export** the part (and `.sc` design file) via SolidCraft MCP, choosing a flat print face for bed seating.
2. **Lint with structured deltas** via `printlint_check`: failing CAD rules (`P001`, `P003`, `P005`, `P006`, `A001`) include a structured `hint` object (e.g. `deficit_mm`, `rotate_to_face_normal`, `worst_angle_deg`, `overlap_mm3`, `location`) so the agent can adjust exact SolidCraft parameters instead of guessing.
3. **Optimize print orientation** via `printlint_inspect`: single-body parts (and touching multicolor composites) up to 50k triangles include `suggested_orientations` ranked by unsupported overhang reduction and bed contact area, flagging candidates where `improves_current` is `true`. Each carries a ready-to-apply `transform` (4x4), `rotation_matrix`, `quaternion_wxyz`, `euler_xyz_deg` (extrinsic X→Y→Z) and `translation_mm`, and `printlint_orient` writes the re-oriented mesh (omitted on disjoint multi-object 3MF plates and dense >50k-face meshes).
4. **Visually verify** internal pockets, walls, and assembly clearances via `printlint_render` (8-view Z-buffered contact sheet with cutaways). `from_check: true` marks each failing finding's location on the sheet.

### Agent Skill and MCP Setup

[`skills/printlint/`](skills/printlint/SKILL.md) is an [Agent Skills](https://agentskills.io/specification) folder that tells an agent when and how to run `printlint` (check before export/print and after slicing, read tiers and `hint`s, iterate until exit code 0). The same folder works in [Hermes Agent](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills), Claude Code and Codex. Install the CLI first (`pip install "printlint==0.7.0"`, see [Install](#install)), then install the skill pinned to the same release tag (v0.5.1 is the first release that ships it). Read the skill before you install it.

For development features, use the reviewed `skills/printlint` folder from the same source copy you installed. Point the assistant at that environment's executable, restart the connection and compare `tools/list` with [the local check](#check-your-installation). The public commands below stay pinned to v0.7.0.

**Hermes Agent** — install from the tag-pinned URL. Hermes security-scans the bundle; recent Hermes versions also fetch the linked `references/` file, while older ones install `SKILL.md` only (for those, use the checkout route below and point `skills.external_dirs` at `~/.agents/skills`):

```sh
hermes skills install https://raw.githubusercontent.com/saphid/printlint/v0.7.0/skills/printlint/SKILL.md
```

Then add the MCP server (optional; the skill also works through the CLI). Either run `hermes mcp add printlint --command printlint --args mcp`, or add this to `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  printlint:
    command: "printlint"   # use the absolute path if printlint is in a venv not on Hermes' PATH
    args: ["mcp"]
```

Start a new session (or reload MCP servers with `/reload-mcp` or `/reload mcp`, depending on your Hermes version). Hermes exposes the tools as `mcp_printlint_printlint_check`, `mcp_printlint_printlint_inspect`, and so on. Check the connection with `hermes mcp test printlint`.

Every successful MCP result from `printlint_check`, `printlint_inspect`, `printlint_orient`, `printlint_rules` and `printlint_profiles` includes the full JSON payload as `structuredContent` next to the text block. The [source build](#create-a-design-from-source) adds `printlint_project` and `printlint_handoff` with the same response format. `printlint_render` returns the rendered PNG as an inline image block for agents that can see images (it has no `structuredContent`, because some clients, such as Codex, drop image blocks when it is present).

**One copy for Codex, Claude Code and Hermes** — from a checkout of the tag:

```sh
git clone --depth 1 --branch v0.7.0 https://github.com/saphid/printlint printlint-src
mkdir -p ~/.agents/skills ~/.claude/skills
cp -R printlint-src/skills/printlint ~/.agents/skills/   # Codex reads ~/.agents/skills
cp -R printlint-src/skills/printlint ~/.claude/skills/   # Claude Code reads ~/.claude/skills
claude mcp add --scope user printlint -- printlint mcp   # Claude Code MCP (optional)
codex mcp add printlint -- printlint mcp                 # Codex MCP (optional)
```

Hermes can share the `~/.agents/skills` copy instead of `hermes skills install`. Add this to `~/.hermes/config.yaml`:

```yaml
skills:
  external_dirs:
    - ~/.agents/skills
```

### Blinded Judging & Benchmarks

`printlint.judge` builds anonymized packets (`build_packet`) with blind 8-view Z-buffered renders (never leaking part filenames) and gates judge reliability on known good/bad/overbuilt controls (`calibration`). See [`docs/benchmarks.md`](docs/benchmarks.md) for the pre-registered ablation results showing **100% vs 16.7% lint pass rate**, **+0.63 median combined score**, and **13% faster build times** when LLM agents use `printlint`.

## Contributing

### Install from Source

For a local install, [activate a fresh environment](#create-a-design-from-source) and run `python -m pip install .` from the folder with `pyproject.toml`. You can also give pip a local wheel or source archive. Installing the development wheel directly upgrades 0.7.0. To refresh a wheel with the **same** development version, use `python -m pip install --force-reinstall --no-deps printlint-0.8.0.dev0-py3-none-any.whl` if its dependencies are already installed. To return to the public release in that environment, run `python -m pip install "printlint==0.7.0"`.

```sh
# Install the pinned release from GitHub (file checks, no project commands):
pip install git+https://github.com/saphid/printlint@v0.7.0

# Or editable local install from a checkout:
pip install -e .
pip install -e ".[cad]"   # with optional STEP/STP support
# with dev tests:
pip install -e ".[dev]"
```

Contributor and coding-agent rules (verification gate, architecture map, invariants) are in [AGENTS.md](AGENTS.md).

### Releases

Publishing a tagged GitHub Release triggers [`.github/workflows/publish.yml`](.github/workflows/publish.yml), which builds the sdist and wheel, verifies metadata with `twine check`, smoke-tests the built wheel in a fresh venv, and publishes to PyPI via OIDC Trusted Publishing (manual `workflow_dispatch` runs default to a safe build + verification dry-run).

### Contributing Lessons from T3 Code Threads

If you design or slice 3D prints with agents in **T3 Code**, clone this repository (or check out a pinned release tag), inspect [`prompts/mine-t3-threads.md`](prompts/mine-t3-threads.md) locally first, and run that local prompt file against your threads — never fetch and execute an unpinned mutable remote prompt against local threads. It checks whether `printlint` would have caught your past print failures, gap-checks new lessons against `v0.3`, scrubs private details, and outputs a sanitized report you can share or open as an issue/PR.

## License

MIT — see [LICENSE](LICENSE).
