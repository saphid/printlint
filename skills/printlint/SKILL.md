---
name: printlint
description: Lint CAD models, STL/3MF/STEP and G-code for 3D printing.
license: MIT
compatibility: Needs Python 3.11+ and the printlint CLI (pip). STEP needs printlint[cad]. MCP server optional.
metadata:
  author: SAPHID (saphid)
  version: "0.8.0.dev0"
  hermes:
    category: 3d-printing
    tags: [3d-printing, cad, stl, 3mf, step, gcode, mcp, linting]
---

# printlint Skill

printlint checks 3D-printable meshes (`.stl`, `.3mf`, `.obj`, optional `.step`/`.stp`), CAD submission directories and sliced G-code (`.gcode`, `.gcode.3mf`). Each finding has an evidence tier. Common CAD failures include a structured `hint` for the model edit. Fix the source and re-check. printlint never sends a job to a printer.

## When to Use

- Before you export, hand off or print any CAD model, STL, 3MF, OBJ or STEP file.
- After every CAD edit, until `check` passes (exit code 0).
- After slicing, on the `.gcode` / `.gcode.3mf`, before it goes to the printer.
- When the user asks if a part will print, fit the bed, stand up, or needs supports.

## Prerequisites

Install the pinned release for file checks. Use the second command for STEP support.

```sh
pip install "git+https://github.com/saphid/printlint@v0.7.0"
pip install "printlint[cad] @ git+https://github.com/saphid/printlint@v0.7.0"  # adds .step/.stp
```

For MCP, run `printlint mcp` as a stdio server named `printlint`. The seven tools in the v0.7.0 release are `printlint_check`, `printlint_inspect`, `printlint_render`, `printlint_orient`, `printlint_rules`, `printlint_profiles` and `printlint_feedback`. Hermes registers them as `mcp_printlint_printlint_check` and so on. See "Agent Skill and MCP Setup" in the README.

Check the connected MCP server's `tools/list` or run `printlint --help` for the CLI. Older source copies also reported `0.7.0`. Use only what the active interface lists.

The release lacks `project`, `handoff` and `folio-return`. If a tool is missing, say so and offer to check an exported model or sliced file. Try `printlint check part.stl --json` or `printlint inspect tray.gcode.3mf --json`. Neither verifies a pair.

On either build, `printlint check part.stl --slicer auto --json` can run an installed slicer for a filament estimate. It discards the temporary job. If `metrics.mass_source` is `heuristic`, the estimate came from the model.

## Source-only projects

For development build `0.8.0.dev0`, activate a separate Python 3.11+ virtual environment. From the reviewed source folder run `python -m pip install .`. Move outside that folder and run `python -m printlint.doctor` to check the installation offline. If that module is missing, run `python -I printlint/doctor.py` in the source folder with the same environment active. Tk and a local display are only needed for the editor.

This build adds three MCP tools for ten total. Point the assistant at the source environment's executable, reconnect and compare `tools/list` with the check. If a required tool is missing, offer a file check instead.

- **Design.** Call `printlint_project` with a new `target` directory. For a box, pass a `request` like "box with lid inside 80x50x25 mm" and the maker's `printer` for geometry checks. For Folio, use `design: "folio"` instead. Return the local `page` path. Resume with `target` alone.
- **Slice a fitted box locally.** Set `preset: "mk4-quality-pla"` only with the maker's explicit agreement on the exact setup. It requires Linux, PrusaSlicer 2.7.2, PrusaResearch 1.11.12, Original Prusa MK4 (non-IS), 0.4 mm nozzle, `0.20mm QUALITY @MK4 0.4` and `Prusament PLA @PG`. Review both saved jobs' toolpath previews and readbacks. For other setups, use the vendor slicer manually.
- **Hand off Folio for manual slicing.** After a strict P1S/PETG pass, call `printlint_handoff` with the original `target` and a new `directory` outside it. Repeat with `verify: true` to check the labeled STLs against the project. Stop on failure. Return both filenames and import instructions.
- **Prepare files for review.** Have the maker slice each labeled STL separately in Bambu Studio 02.09.02.65, keeping its full object name. Use P1S (C12), 0.4 mm standard flow, 0.20 mm Standard, Bambu PETG HF in slot 1, Textured PEI Plate and no supports. Save two single-plate `.gcode.3mf` files outside both folders, one per part.
- **Review Folio offline.** Call `printlint_folio_return` with the original `target`, issued `pair` folder, separate `tray` and `lid` files and a new `out` folder outside the inputs. Check `status` even on MCP success. Return the page and any `stop` reasons. The project stays at `vendor-handoff`. A `consistent` result cannot prove origin or loaded filament.

The operator starts each print manually. For a `checked` box, record `counts` or `fit` separately and only when the operator reports them. Software checks cannot confirm printing, assembly or fit.

## How to run file checks

Run the CLI from a shell (in Hermes, the `terminal` tool). Always pass `--json` to `check` and `inspect` and parse stdout. Exit codes: `0` pass, `1` lint failure or incomplete inspection, `2` bad arguments, brief or config. Exit `2` prints no JSON: read the error on stderr and fix the command or input. If `inspect` reports `load_errors`, fix those files first. The measurements cover only the files that loaded.

```sh
printlint check part.stl --json
```

If the `printlint` MCP tools are available, prefer them: `printlint_check` takes the same options as JSON fields (`target`, `brief`, `printer`, `material`, `nozzle_mm`, `layer_height_mm`, `bed`, `profile`, `slicer`, `supports`, `advisory`, `mode`, `multicolor`, `strict`, `rebuild`, `plate`, `max_faces`) and returns the same report. With MCP there is no exit code: done means `passed: true` (set `strict: true` to gate warnings too). If `isError: true`, read the diagnostic and fix the input or settings. Successful `printlint_check`, `printlint_inspect`, `printlint_orient`, `printlint_rules` and `printlint_profiles` results also include the same JSON as `structuredContent`; `printlint_render` returns the PNG as an inline image block (no `structuredContent`). Pass absolute paths for `target`, `brief`, `profile`, `annotate` and `out`; relative paths resolve against the MCP server's working directory, not yours.

## Quick Reference

| Task | Command |
|---|---|
| Universal printability check | `printlint check part.stl --json` |
| Pick printer / material / nozzle | `printlint check part.3mf --printer a1mini --material petg --nozzle 0.4 --json` |
| Custom bed size | `printlint check part.stl --bed 220x220x250 --json` |
| Decorative model printed with supports | `printlint check model.3mf --advisory --json` |
| CAD submission vs brief | `printlint check ./my_part --brief brief.toml --json` |
| Warnings fail too | `printlint check part.stl --strict --json` |
| STEP B-rep (needs `[cad]`) | `printlint check bracket.step --json` |
| Sliced G-code readback | `printlint check plate.gcode.3mf --printer p2s --material pla_silk --json` |
| One plate of a multi-plate job | `printlint check job.gcode.3mf --plate 2 --printer p2s --json` |
| Trusted high-poly file over 500k faces | `printlint check cup.3mf --max-faces 1500000 --json` |
| Geometry metrics + orientation ideas | `printlint inspect part.stl --json` |
| Try a suggested orientation | `printlint orient part.stl -o part_oriented.stl --json` |
| Move the whole file to Z=0 without rotating or changing XY | `printlint orient part.stl --seat -o part_on_bed.stl --json` |
| Visual check (8-view PNG) | `printlint render ./my_part -o preview.png --explode` |
| Mark locations from the saved check | `printlint render part.stl --annotate report.json -o issues.png` |
| Rule catalog / profiles | `printlint rules --json` · `printlint profiles --json` |

Built-in printers: `p2s`, `p1s` (default), `x1c`, `a1`, `a1mini`, `mk4`, `ender3`, `voron24_350`, `generic`. Run `printlint profiles` for materials (default `pla`).

## Procedure

1. Export the model in its intended print orientation, seated on Z = 0.
2. Run `printlint check <target> --json` with the user's printer and material. Add `--brief` when a typed brief exists. For a CAD submission, target the directory containing `submission.json` so the check includes every declared part and quantity.
3. Lead with `passed`, the problem and warning counts, and the effective printer, material and nozzle from `metrics.profile` when present. For findings with `ok: false`, give the first blocking issue and its `fix` before warnings. Use `plain` for the location and explanation. For human-readable measurements use `printlint check part.stl --details`.
   - `severity: "error"` blocks a pass. `severity: "warning"` is advisory unless you used `--strict`. The `score` measures progress across error-level checks, not the probability of a successful print.
   - `tier` says how the rule knows: `1` = `T1:math` (geometric fact, fix it), `2` = `T2:slice` (layer/slicer evidence, fix it or justify supports), `3` = `T3:empirical` (printer/material advice, usually a warning).
   - `hint`, when present, gives exact numbers to change. For example `required_mm` (P006: raise thin walls to this thickness, starting at `location` when it is not `null`; `deficit_mm` is the gap at the thinnest point, and P006 passes once at most 2% of the surface is thin), `rotate_to_face_normal` (P003: put this face on the bed), `worst_angle_deg` vs `max_overhang_deg` (P005), `overlap_mm3` (A001, P001 object overlap).
   - Field-by-field details: [references/report-format.md](references/report-format.md).
4. For overhang or bed-contact failures, run `printlint inspect <target> --json` and check `parts[].suggested_orientations`. A candidate with `improves_current: true` names a face `normal` to put down on the bed and carries a ready-to-apply `transform` (4x4), `quaternion_wxyz` and `euler_xyz_deg`. Apply that pose in your CAD source, or run `printlint orient <target> -o oriented.stl` for a re-oriented mesh.
5. Change the CAD source (parameters, wall thickness, fillets/chamfers, orientation), re-export, and re-run `check`. Repeat until the exit code is `0` (MCP: `passed: true`). Do not mute rules with `--advisory` or `--supports` unless the user really intends a supported or decorative print. If passing would need a design change the user may not want (a different shape, orientation or a split part), stop and ask, including whether supports are acceptable, before you use `--supports`.
6. For assemblies and internal features, run `printlint render <target> -o preview.png` and inspect the image before handoff. To mark problems, prefer `--annotate report.json` (MCP `annotate`): save the check's JSON stdout or `structuredContent` and use the same unchanged target and plate. Without a saved report, `--from-check` (MCP `from_check: true`) reruns the check. Repeat the original settings, including nozzle, bed, layer height and brief. Zero markers means no located findings were shown, not that the model passed. Read `passed` and the findings in the report.
7. After slicing, run `check` on the `.gcode` / `.gcode.3mf` with the same `--printer` and `--material` (G001–G013 readback rules, including AMS material mixes, flush waste, bed plate type and missing brims). Add `--multicolor` for intentional AMS/filament changes, and `--plate N` to check one plate.

For full CAD submissions (`submission.json`, parametric source, `--rebuild`), follow the [CAD agent prompt template](https://github.com/saphid/printlint/blob/v0.7.0/docs/cad-agent-prompt.md). For a SolidCraft MCP + printlint MCP edit loop, see the [README section](https://github.com/saphid/printlint/blob/v0.7.0/README.md#solidcraft-mcp--printlint-mcp).

## Pitfalls

- **Strict mode:** CLI text, exit status, JSON `passed` and MCP `passed` agree. Warnings alone fail with `--strict` (MCP `strict: true`), even at `score: 10`.
- **Bed contact:** a raised part fails P003 even if the seated contact meets the minimum. Use `--seat` for a Z offset only. Recheck the copy after any orientation change: it may still need supports or a wider base.
- **Thin walls:** change the model to meet P006 `required_mm`. A smaller nozzle alone does not lower the default 1.2 mm floor.
- **G008:** use each finding's severity. A missing plate `printer_model_id` warns even if the file names a model; it is not evidence of a mismatch. Check the slicer profile. A printer or nozzle mismatch fails for an explicitly selected printer or nozzle and warns otherwise. Filament family mismatches warn.
- **STEP without `[cad]`:** the check fails `M001` with "STEP/STP support requires optional 'cad' dependencies". Install the extra; do not convert by hand.
- **Directories:** a directory target uses its `submission.json`, else it auto-discovers mesh files. With `--brief`, `submission.json` is required. STEP files are never auto-discovered: pass them directly or declare them in `submission.json`.
- **Print-in-place and multi-body parts:** `P004` expects one body per file, so a single STL of a print-in-place hinge fails with "2 bodies". Do not fuse the parts to pass: declare the body count in `submission.json` (for example `{"parts": [{"file": "hinge.stl", "bodies": 2}]}`) and check the directory instead. `P009` then checks that separate bodies keep the material's `min_clearance_mm` gap so they do not fuse.
- **Wrong printer:** the default profile is `p1s` + `pla`. Bed fit (`P002`), overhang limits and G-code drift rules depend on `--printer`, `--material` and `--nozzle`, so set them.
- **Slow or large meshes:** inputs are capped (about 50 MiB, 500k faces). For a trusted high-poly file, raise the cap with `--max-faces` (MCP `max_faces`); otherwise decimate huge scans before you check them.
- **User confused, or a result looks wrong:** offer `printlint feedback --last` for a local preview, or call MCP `printlint_feedback` with `kind` (`confusing`, `wrong`, `install` or `idea`), `message`, `command` and `output`. Show the returned fields and privacy notice before giving the user the link. Do not open it for them. Opening sends the fields to GitHub; only Create posts a public issue.
- **Do not edit the mesh to pass:** fix the parametric source and re-export, or `--rebuild` (M002) will fail.

## Verification

Repeat the original check after each edit. Keep the target, brief, profile overrides and any `--strict` setting. A standalone mesh can pass while the submission exceeds its mass budget or fails a required probe.

For a CAD submission with a trusted rebuild command and source, run this from the submission directory. Adjust the brief path as needed.

```sh
printlint check . --brief brief.toml --rebuild --json
```

`--rebuild` executes project code. If you cannot trust it, omit that flag and report the rebuild as unverified. With MCP, use the same directory and brief in `printlint_check` and set `rebuild: true` only for trusted rebuilds.

Report a pass only when that check exits `0` or returns `passed: true` over MCP. Confirm the requested limits and probes appear in `findings` and a requested rebuild passed `M002`.
