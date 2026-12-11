# Retest printlint v0.6 (v0.6.2) on a real P2S + build123d corpus

This prompt is for an agent that already ran printlint v0.5 on real Bambu Studio P2S jobs and build123d STEP exports and reported bugs. v0.6.0 addresses every item from that report, and v0.6.2 adds Windows and macOS support. The prompt re-runs the same corpus, checks each fix with a pass/fail line, and sends a short report back to the maintainer.

Read this whole file before you run anything. It only installs printlint and runs read-only checks on your own files. It does not upload files anywhere.

---

## Prompt

````markdown
You are retesting printlint v0.6.2 (https://github.com/saphid/printlint/releases/tag/v0.6.2), which carries the v0.6.0 fixes, on the same files you used for the v0.5.0 report. Work in a fresh virtual environment.

## 0. Install (pinned)

Use v0.6.2 or later: it has every v0.6.0 fix and also installs and runs on Windows and macOS.

macOS or Linux:

```sh
python3 -m venv .printlint-v06 && . .printlint-v06/bin/activate
pip install -U "printlint[cad]==0.6.2"
printlint --version   # must print: printlint 0.6.2
```

Windows (PowerShell):

```powershell
py -m venv .printlint-v06; .printlint-v06\Scripts\Activate.ps1
py -m pip install -U "printlint[cad]==0.6.2"
printlint --version   # must print: printlint 0.6.2 (if "not recognized", use: py -m printlint --version)
```

## 1. Re-run each item from the v0.5.0 report

Use the same files as before. For every item, record PASS, FAIL or N/A, and one line of evidence (numbers, not prose).

1. **Scarf seams (.gcode.3mf).** On the 4 P2S jobs with scarf seams, run `printlint inspect <job>.gcode.3mf --json` and `printlint check <job>.gcode.3mf --printer p2s --json`.
   - PASS when `layer_count` matches the slicer's layer count (Bambu's "total layer number" header or `; CHANGE_LAYER` count), `layer_height_mm` matches the job (for example 0.2), G005 does not report 0.0 s, G007 does not fire on scarf ramps, and G003 does not fail on prints that printed cleanly.
   - Report old vs new `layer_count` for the 100-layer job and the 2-plate ~1650-layer job.
2. **P003 hint.** On the STEP files that failed P003 (z_min=-18.7 mm, and 16 mm^2 bed contact), check that each failing P003 finding has a `hint` with `z_min_mm`, `translate_z_mm`, `bed_contact_mm2`, `min_contact_mm2`, and (for low contact) `suggested_orientation`.
3. **Face cap.** On the 565,442-face MakerWorld .3mf, run `printlint check <file>.3mf --max-faces 1000000 --advisory --json`. PASS when M001 passes. Note the wall-clock time.
4. **Object names.** On a multi-object .gcode.3mf, `inspect --json` → `gcode.object_names` must show real object names, not base64 strings such as `BAAAAAAAAAA=`.
5. **--version.** `printlint --version` prints `printlint 0.6.2`.

## 2. Try each new feature

6. **P009 inter-body clearance (no brief).** On the 2-solid STEP assembly with the 0.10 mm gap: `printlint check <file>.step --printer p2s --json`. PASS when P009 fails with `hint.gap_mm` ≈ 0.10 and `hint.min_clearance_mm` 0.2. Also run it on one print-in-place model with correct clearance; PASS when P009 passes there (report any false positive with the gap it measured).
7. **G010-G013 AMS/plate preflight.** On all 6 P2S jobs, list every G010, G011, G012 and G013 finding (`ok`, `message`). Flag anything that looks wrong for a job that printed well (false positive) and anything you expected but did not get (missed).
8. **Orientation transform.** On the upside-down T-part and the flawed L-clip: `printlint orient <file> -o oriented.stl --json`. PASS when `chosen.transform` applied to the original mesh gives z_min = 0 and the overhang the report states. Say whether `euler_xyz_deg` (extrinsic X, then Y, then Z; build123d `Rotation(*e, ordering=Extrinsic.XYZ)`) drops straight into your build123d pipeline.
9. **Render markers.** `printlint render <flawed file> --from-check -o issues.png` on one file with P005/P006/P007 failures and one .gcode.3mf with a G003 or G013 finding. Look at the PNG: PASS when each marker sits on the problem area.
10. **--plate.** On the 2-plate job: `printlint check <job>.gcode.3mf --plate 2 --printer p2s --json`. PASS when only plate 2 is reported. `--plate 9` must exit 2 with the list of plates.
11. **Windows/macOS (new in v0.6.2).** If you are on Windows or macOS, say which OS and Python. PASS when step 0 installs, `printlint check <file> --printer p2s` prints a report without a crash or garbled characters, and `printlint mcp` works from your agent (on Windows, `py -m printlint mcp` if `printlint` is not on PATH). N/A on Linux.

## 3. Send the report

Write the report in exactly this shape, at most 1,800 characters (one chat message):

```text
printlint v0.6.2 retest — <date>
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
new bugs: <one line each, or none>
```

Do not include file contents, file paths outside the file names, or anything private.

Print the report so your human can send it to the maintainer the same way they received this prompt.

If a FAIL needs more detail than fits, send a second message with the smallest snippet that shows it, for example a few G-code lines or a JSON finding, never a whole file.
````
