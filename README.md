# printlint

Universal, CAD-engine-agnostic linter for 3D-printable meshes (`.stl`, `.3mf`, `.obj`, plus optional `.step`/`.stp` B-rep CAD via `printlint[cad]`), parametric CAD submissions, and sliced G-code (`.gcode`, `.gcode.3mf`).

Rules live in code with explicit epistemic tiers — not brittle prose checklists. Works identically whether your model came from `build123d`, CadQuery, SolidCraft, OpenSCAD, Blender, Fusion, or an LLM coding agent.

## Install

```sh
# Install directly from GitHub (or pin a tag like @v0.2.0):
pip install git+https://github.com/saphid/printlint

# Or editable local install from a checkout:
pip install -e .
# with optional STEP/STP (.step/.stp) B-rep support (build123d):
pip install 'printlint[cad]'   # or: pip install -e ".[cad]"
# STEP files are linted when passed directly or declared in submission.json (never auto-discovered),
# tessellated at 0.05 mm chord deviation in an isolated child process (16 MiB file and 120 s limits,
# plus a 6 GiB address-space limit on Linux only),
# and are not passed to external slicers.
# with dev tests:
pip install -e ".[dev]"
```

### Releases

Publishing a tagged GitHub Release triggers [`.github/workflows/publish.yml`](.github/workflows/publish.yml), which builds the sdist and wheel, verifies metadata with `twine check`, smoke-tests the built wheel in a fresh venv, and publishes to PyPI via OIDC Trusted Publishing once registered on `pypi.org` (manual `workflow_dispatch` runs default to a safe build + verification dry-run).

## Quick Start

```sh
# 1. Zero-brief universal printability check on any STL/3MF or directory
printlint check part.stl
printlint check part.stl --printer a1mini --material pla_silk --nozzle 0.4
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

# 5b. Write the part in its best print orientation (.stl/.obj/.ply/.3mf; 4x4 transform, quaternion and Euler angles in --json)
printlint orient part.stl -o part_oriented.stl --json

# 6. List every enforced rule (with epistemic tier) and built-in profiles
printlint rules
printlint profiles

# 7. Run as a zero-dependency MCP stdio server for any MCP-compatible LLM agent
printlint mcp
```

## Epistemic Tiers

Every check declares *how* we know it is true so exact physical laws aren't mixed up with folk wisdom:

| Tier | Label | Meaning | Default Severity |
|---|---|---|---|
| **1** | `T1:math` | Mathematical / geometric identity (watertight 2-manifold, bed containment at any yaw, `Z=0` seating, zero mid-air slice islands, zero assembly overlap, static CoM/tip angle, exact probes) | `error` |
| **2** | `T2:slice` | Layer-stack or real slicer ground truth (two-sided bridge vs cantilever overhangs, opposing-wall thickness, sliced/estimated mass, G-code arc connectivity & start/end sequences) | `error` |
| **3** | `T3:empirical` | Printer/material/nozzle-dependent advisories (slender bed footprint needing brim, enclosed-chamber heat creep, fast layer cooling, assembly mating gap) | `warning` (use `--strict` to gate) |

### Enforced Rules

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
| `S002` | T2 | brief | Printed mass (real slicer mass with `--slicer`, else shell+infill model) `<= max_mass_g` |
| `S003` | T1 | brief | Fastener count `<= max_fasteners` (counts primary screws/bolts/pins by default; `fastener_mode = "all"` counts nuts/washers/inserts too) |
| `A001` | T1 | universal | Assembled `assembly_instances` overlap `<= 1 mm^3` pairwise and match declared part counts (static pose; use `sweep_clearance` for trajectories) |
| `A002` | T3 | universal | Assembled instances are physically engaged (`surface gap <= 3 mm`) |
| `C001` | T1/T3 | brief | Free-standing CoM inside footprint (supports `use_rotate_deg` and `load_point_mm`) + static tip-over angle check |
| `G001–G013` | T1–T3 | gcode | Sliced `.gcode` / multi-plate `.gcode.3mf` bounds & exclusion zones, start/end sequences, G2/G3 arc layer connectivity (layers follow slicer `; Z_HEIGHT:` / `;Z:` markers, so scarf-seam ramps stay in one layer), enclosed heat-creep (active chamber cooling aware), min layer time, AMS-aware tool changes (`--multicolor`), non-planar XYZ extrusion, slicer/profile drift (printer ID/nozzle/material), aux-fan proximity, and AMS/plate preflight: incompatible mixed materials (G010), flush + prime-tower waste (G011), bed plate type vs material and bed temperature (G012), and missing brims (G013) |

## Typed Briefs, Probes & Profiles

See [`examples/briefs/`](examples/briefs/) for full task briefs. Available `[[probes]]` types:

- `hole_pattern` — slab-aware through-hole pattern (`pitch_mm = [x, y]` or `[x]`, `dia_min..dia_max`, plus optional same-face `recess_dia_min` / `recess_depth_min`)
- `dims` — orientation-agnostic `min_dims_mm` / `max_dims_mm` and/or axis-specific `min_z_mm` / `max_z_mm`
- `top_rest` — top load-rest footprint & curvature check (`min_len_mm`, `min_width_mm`, `max_flat_frac`)
- `curved_face` — cylindrical curvature / sagitta verification on a specified face (`face`, `bend_axis`, `radius_mm`, `min_sagitta_mm`, optional `max_residual_mm`)
- `cavity` — verifies an unobstructed internal pocket/bay of `min_size_mm = [lx, ly, lz]`
- `clearance` — verifies minimum surface gap (`min_mm..max_mm`) between print-in-place bodies or two assembled roles
- `sweep_clearance` — verifies zero collision (and optional `min_clearance_mm`) along a discrete translation/rotation insertion or removal trajectory against stationary roles (including liners/keepers)

### Custom Printer / Material Profiles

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

### Multi-Object `.3mf` & Advisory Mode

- **Multi-object & multicolor `.3mf` scenes**: `printlint` preserves named objects and scene transforms inside `.3mf` files instead of flattening them into one mesh. Every object is checked individually for `P001` (watertight/manifold) plus pairwise inter-object overlaps (`> 0.1 mm^3`). Touching multicolor assemblies (pairwise surface distance `<= 0.5 mm`, such as a colored inlay sitting on a base) are evaluated on their composite manifold union for `P002`/`P003`/`P005`–`P008` without false floating-body or color-seam thin-wall failures, while disjoint multi-part plates lint each part independently (`model.3mf::part_name`) and verify that the full plate fits the bed (`P002`).
- **CAD vs Advisory mode (`--mode cad|advisory` / `--advisory`)**: Default `--mode cad` enforces strict CAD printability. Pass `--advisory` (or `--mode advisory`) for decorative MakerWorld/Printables downloads intended to be sliced with tree supports: Tier-1 geometric identities (`M001`, `P001`–`P004`) remain hard errors, while `P005` (overhangs), `P006` (thin walls), and `P007` (floating islands) downgrade to warnings.

### Optional Slicer Ground Truth (`--slicer`)

If `prusa-slicer`, `orca-slicer`, or `bambu-studio` is installed, pass `--slicer auto` (or `--slicer prusa|orca|bambu`) to get real sliced filament mass instead of the analytical heuristic. When no slicer binary is installed, `printlint` runs cleanly in pure Python.

### SolidCraft MCP + `printlint` MCP

Parametric CAD agents can pair **SolidCraft MCP** (authoring, parameter updates, and print-face export) with **`printlint` MCP** (`printlint mcp`) in a tight edit-verify loop:

1. **Author & export** the part (and `.sc` design file) via SolidCraft MCP, choosing a flat print face for bed seating.
2. **Lint with structured deltas** via `printlint_check`: failing CAD rules (`P001`, `P003`, `P005`, `P006`, `A001`) include a structured `hint` object (e.g. `deficit_mm`, `rotate_to_face_normal`, `worst_angle_deg`, `overlap_mm3`, `location`) so the agent can adjust exact SolidCraft parameters instead of guessing.
3. **Optimize print orientation** via `printlint_inspect`: single-body parts (and touching multicolor composites) up to 50k triangles include `suggested_orientations` ranked by unsupported overhang reduction and bed contact area, flagging candidates where `improves_current` is `true`. Each carries a ready-to-apply `transform` (4x4), `rotation_matrix`, `quaternion_wxyz`, `euler_xyz_deg` (extrinsic X→Y→Z) and `translation_mm`, and `printlint_orient` writes the re-oriented mesh (omitted on disjoint multi-object 3MF plates and dense >50k-face meshes).
4. **Visually verify** internal pockets, walls, and assembly clearances via `printlint_render` (8-view Z-buffered contact sheet with cutaways). `from_check: true` marks each failing finding's location on the sheet.

## Agent Skill and MCP Setup

[`skills/printlint/`](skills/printlint/SKILL.md) is an [Agent Skills](https://agentskills.io/specification) folder that tells an agent when and how to run `printlint` (check before export/print and after slicing, read tiers and `hint`s, iterate until exit code 0). The same folder works in [Hermes Agent](https://hermes-agent.nousresearch.com/docs/user-guide/features/skills), Claude Code and Codex. Install the CLI first (`pip install "git+https://github.com/saphid/printlint@v0.6.1"`, see [Install](#install)), then install the skill pinned to the same release tag (v0.5.1 is the first release that ships it). Read the skill before you install it.

**Hermes Agent** — install from the tag-pinned URL. Hermes security-scans the bundle; recent Hermes versions also fetch the linked `references/` file, while older ones install `SKILL.md` only (for those, use the checkout route below and point `skills.external_dirs` at `~/.agents/skills`):

```sh
hermes skills install https://raw.githubusercontent.com/saphid/printlint/v0.6.1/skills/printlint/SKILL.md
```

Then add the MCP server (optional; the skill also works through the CLI). Either run `hermes mcp add printlint --command printlint --args mcp`, or add this to `~/.hermes/config.yaml`:

```yaml
mcp_servers:
  printlint:
    command: "printlint"   # use the absolute path if printlint is in a venv not on Hermes' PATH
    args: ["mcp"]
```

Start a new session (or reload MCP servers with `/reload-mcp` or `/reload mcp`, depending on your Hermes version). Hermes exposes the tools as `mcp_printlint_printlint_check`, `mcp_printlint_printlint_inspect`, and so on. Check the connection with `hermes mcp test printlint`.

Every successful MCP result from `printlint_check`, `printlint_inspect`, `printlint_orient`, `printlint_rules` and `printlint_profiles` includes the full JSON payload as `structuredContent` next to the text block. `printlint_render` returns the rendered PNG as an inline image block for agents that can see images (it has no `structuredContent`, because some clients, such as Codex, drop image blocks when it is present).

**One copy for Codex, Claude Code and Hermes** — from a checkout of the tag:

```sh
git clone --depth 1 --branch v0.6.1 https://github.com/saphid/printlint printlint-src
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

## Blinded Judging & Benchmarks

`printlint.judge` builds anonymized packets (`build_packet`) with blind 8-view Z-buffered renders (never leaking part filenames) and gates judge reliability on known good/bad/overbuilt controls (`calibration`). See [`docs/benchmarks.md`](docs/benchmarks.md) for the pre-registered ablation results showing **100% vs 16.7% lint pass rate**, **+0.63 median combined score**, and **13% faster build times** when LLM agents use `printlint`.

## Contributing Lessons from T3 Code Threads

If you design or slice 3D prints with agents in **T3 Code**, clone this repository (or check out a pinned release tag), inspect [`prompts/mine-t3-threads.md`](prompts/mine-t3-threads.md) locally first, and run that local prompt file against your threads — never fetch and execute an unpinned mutable remote prompt against local threads. It checks whether `printlint` would have caught your past print failures, gap-checks new lessons against `v0.3`, scrubs private details, and outputs a sanitized report you can share or open as an issue/PR.

## License

MIT — see [LICENSE](LICENSE).
