# Retest printlint v0.7.0 on a real P2S + build123d corpus

This prompt revisits the Bambu Studio P2S jobs and build123d STEP exports from the v0.5 report. It covers the v0.6.0 fixes, Windows and macOS support added in v0.6.2, and new checks for raised models and opt-in feedback.

Read this whole file before you run anything. Use a fresh working directory for copies, images and local drafts. Do not upload files, open feedback links or submit issues.

---

## Prompt

````markdown
You are retesting printlint v0.7.0 (https://github.com/saphid/printlint/releases/tag/v0.7.0). Work in a fresh virtual environment and an empty directory. Preserve all originals. Use the same files as the v0.5.0 report where available.

## 0. Install (pinned)

Use Python 3.11 or newer. Stop if the installed version is not exactly 0.7.0.

macOS or Linux:

```sh
python3 -m venv .printlint-v07 && . .printlint-v07/bin/activate
python3 -m pip install "printlint[cad]==0.7.0"
printlint --version   # must print: printlint 0.7.0
```

Windows (PowerShell):

```powershell
py -m venv .printlint-v07
.\.printlint-v07\Scripts\Activate.ps1
python -m pip install "printlint[cad]==0.7.0"
printlint --version   # must print: printlint 0.7.0 (if "not recognized", use: python -m printlint --version)
```

## 1. Re-run each item from the v0.5.0 report

Use the same files as before. For every item, record PASS, FAIL or N/A, and one line of evidence (numbers, not prose).

1. **Scarf seams (.gcode.3mf).** On the 4 P2S jobs with scarf seams, run `printlint inspect <job>.gcode.3mf --json` and `printlint check <job>.gcode.3mf --printer p2s --json`.
   - PASS when `layer_count` matches the slicer's layer count (Bambu's "total layer number" header or `; CHANGE_LAYER` count), `layer_height_mm` matches the job (for example 0.2), G005 does not report 0.0 s, G007 does not fire on scarf ramps, and G003 does not fail on prints that printed cleanly.
   - Report old vs new `layer_count` for the 100-layer job and the 2-plate ~1650-layer job.
2. **P003 hint.** On the STEP files that failed P003 (z_min=-18.7 mm, and 16 mm^2 bed contact), check that each failing P003 finding has a `hint` with `z_min_mm`, `translate_z_mm`, `bed_contact_mm2`, `min_contact_mm2`, and (for low contact) `suggested_orientation`.
3. **Face cap.** On the 565,442-face MakerWorld .3mf, run `printlint check <file>.3mf --max-faces 1000000 --advisory --json`. PASS when M001 passes. Note the wall-clock time.
4. **Object names.** On a multi-object .gcode.3mf, `inspect --json` → `gcode.object_names` must show real object names, not base64 strings such as `BAAAAAAAAAA=`.
5. **--version.** `printlint --version` prints `printlint 0.7.0`.

## 2. Check the v0.6 features

6. **P009 inter-body clearance (no brief).** On the 2-solid STEP assembly with the 0.10 mm gap: `printlint check <file>.step --printer p2s --json`. PASS when P009 fails with `hint.gap_mm` ≈ 0.10 and `hint.min_clearance_mm` 0.2. Also run it on one print-in-place model with correct clearance; PASS when P009 passes there (report any false positive with the gap it measured).
7. **G010-G013 AMS/plate preflight.** On all 6 P2S jobs, list every G010, G011, G012 and G013 finding (`ok`, `message`). Flag anything that looks wrong for a job that printed well (false positive) and anything you expected but did not get (missed).
8. **Orientation transform.** On the upside-down T-part and the flawed L-clip: `printlint orient <file> -o oriented.stl --json`. PASS when `chosen.transform` applied to the original mesh gives z_min = 0 and the overhang the report states. Say whether `euler_xyz_deg` (extrinsic X, then Y, then Z; build123d `Rotation(*e, ordering=Extrinsic.XYZ)`) drops straight into your build123d pipeline.
9. **Render markers.** `printlint render <flawed file> --from-check -o issues.png` on one file with P005/P006/P007 failures and one .gcode.3mf with a G003 or G013 finding. Look at the PNG: PASS when each marker sits on the problem area.
10. **--plate.** On the 2-plate job: `printlint check <job>.gcode.3mf --plate 2 --printer p2s --json`. PASS when only plate 2 is reported. `--plate 9` must exit 2 with the list of plates.
11. **Windows/macOS (new in v0.6.2).** If you are on Windows or macOS, say which OS and Python. PASS when step 0 installs, `printlint check <file> --printer p2s` prints a report without a crash or garbled characters, and `printlint mcp` works from your agent (on Windows, `py -m printlint mcp` if `printlint` is not on PATH). N/A on Linux.

## 3. Check v0.7.0 with synthetic data

12. **Raised model.** Create a 20 mm cube with its bottom 4 mm above the bed:

    ```sh
    python -c "import trimesh; trimesh.creation.box(extents=[20,20,20]).apply_translation([0,0,14]).export('raised.stl')"
    printlint check raised.stl --printer p2s --strict --json
    ```

    PASS when the check exits 1 and P003 fails even though the cube would have enough contact if seated. Repeat with MCP `printlint_check` (`target` set to the same file, `printer: p2s`, `strict: true`); require `passed: false` and the same failing rule.
13. **Seat a copy.** Record the SHA-256 of `raised.stl`. Run `printlint orient raised.stl --seat -o seated.stl` and `printlint check seated.stl --printer p2s --strict --json`. PASS when the copy moves only in Z by −4 mm and passes at Z=0, the original hash is unchanged, and rechecking the original still fails P003.
14. **Opt-in feedback.** Keep all drafts local. Never open or share the links: opening one sends its fields to GitHub. Do not submit an issue.
    - CLI: run `printlint check raised.stl --printer p2s` to save a text check. Run `printlint feedback --no-open` with empty stdin; the draft must omit the cached check. Repeat with `printlint feedback --last --no-open`; only this draft should include `raised.stl` and P003.
    - MCP: call `printlint_feedback` with `{}` and verify it does not include the cached check. Repeat with `{"command":"printlint check raised.stl --printer p2s","output":"P003 raised.stl"}`. Check the returned fields for the supplied example and the response for a privacy notice and link. PASS only if neither interface opens a browser or posts anything.

## 4. Prepare the report locally

Write the report in exactly this shape, at most 1,800 characters (one chat message):

```text
printlint v0.7.0 retest — <date>
env: <OS>, Python <x>, trimesh <x>, build123d <x>
1 scarf: PASS|FAIL — <old→new layer_count, G003/G005/G007 counts>
2 P003 hint: ...
3 max-faces: ... (<seconds> s)
4 object names: ...
5 version: ...
6 P009: ...
7 G010-G013: ... (false positives: <n>, missed: <n>)
8 orient: ...
9 render markers: ...
10 plate: ...
11 windows/macos: ...
12 raised P003 (CLI/MCP): ...
13 seated copy (Z, original unchanged): ...
14 feedback opt-in (CLI/MCP): ...
new bugs: <one line each, or none>
```

Do not include file contents, paths, drafts, links or anything private.

Print the report for your human to review. Do not send it anywhere.
````
