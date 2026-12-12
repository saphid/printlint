# Design a fitted box offline

Use the editor to make a box with a slip-on lid, then save a longer version
beside it. Each project contains both STL files, the measurements, and the
geometry checks. The editor works offline and has no slicing or printer controls.

## Start the editor

Install this build of printlint in a Python environment with Tk support.
On a graphical desktop, run the following command in that environment.

```sh
python -m printlint.editor
```

If the window does not open, run `python -m tkinter` in the same environment.
If Python cannot import Tk, install the matching Tk package for your Python
distribution. On Debian and Ubuntu, the system package is `python3-tk`.
The [project command and MCP server](project.md) work without a display or Tk.

## Make the first box

1. Start with the **Editable example** or choose **Describe**. Try
   `a box with a lid, inside 80 x 50 x 25 mm`. Choose **Use dimensions**.
   A description replaces only the inside dimensions. Give one inside size in
   millimeters. Outside measurements, alternate sizes, and extra features need
   clarification.
2. Check the **Length**, **Width**, and **Height** with the lid on. Choose
   **Inside** to see the opening and the height from the floor to the rim.
3. Set **Wall** to 2 mm for the walls, floor, and roof. Set **Overlap** to
   8 mm for the depth the lid slides over the body. A **Side gap** of 0.30 mm
   leaves 0.60 mm across the opening. The lid has no latch.
4. Select your printer under **Printer limits**. The generic bed checks size
   only. Check the PLA, nozzle, and layer assumptions. Each part must fit on
   its own plate.
5. Compare **Lifted** and **Closed**. The editor fits each view to the window.
   The lid rises for visibility in **Lifted**. With the lid on, the example
   measures 88.6 × 58.6 × 29 mm outside.
6. Choose **Review** to read the measurements and findings. A change clears
   the previous result. Wait for **Geometry passed** before saving.
7. Choose **Save project**. Enter `Field kit` as the new folder name.
   Select an existing parent folder. Choose **Save in new folder** and check
   the path shown in **Project folder**.

Use Tab and Shift+Tab to move between controls. Press Enter or Space on a
button. Use the arrow keys to choose a printer. Escape closes a dialog.
Ctrl+D opens **Describe**, Ctrl+R opens **Review**, and Ctrl+S opens **Save**.
Ctrl+O opens a project, Ctrl+N starts a new example, and Ctrl+Q quits.
On macOS, you can also use Command for these shortcuts.

## Save a longer revision

1. Change **Length** to 90 mm. Leave the other fields unchanged.
2. Check for a length change of 80 to 90 mm. The new outside length is 98.6 mm.
3. Choose **Save revision** and name the new folder `Long kit`.
   The editor generates both parts again. It leaves `Field kit` intact.
4. Choose **Open** and select the original `Field kit` folder containing
   `project.json`. The inside length is still 80 mm.

Each revision starts without jobs, print counts, or a fit confirmation.
Choose **Revert** to discard unsaved measurements after confirmation.

## Recover a draft

- If a part exceeds the bed, reduce the size or choose the correct printer.
  The lid needs more room than the body. On an MK4, try 243 × 100 × 25 mm
  inside to see the lid limit.
- If strict checks fail, choose **Review**. You can inspect a failed model,
  change the dimensions, and save a passing revision. See
  [how the checks measure usable space](design.md) for their limits.
- If a save fails, keep the window open so you can retry with the same draft.
  The editor checks the files in a private temporary folder, then moves the
  complete project into place. If the name is taken, even by an empty folder,
  choose another name. If the drive cannot make this move safely, try a local
  drive. For a revision, reopen a copy of the original there first. An abrupt
  shutdown can leave a temporary folder with a name starting with `.printlint-`.
- If the editor creates a folder but cannot verify it, check the folder
  before retrying. The editor leaves it intact. You can still save the
  draft under another name.
- If the source moves or changes, reopen the intact folder at its current
  location. Choose **Keep as new** to check the measurements as a fresh design.
- Use a trusted local folder. Opening a fitted box checks the recorded file
  hashes and reproduces the design with this build. A different generator or
  renderer can produce different files. If the evidence differs, restore the
  intact project and use the matching build. The hashes cannot prove authorship.
- To run fresh checks on an older project whose measurements you trust,
  run `printlint project Rechecked --from Original` from its parent folder.
  Replace `Original` with the saved folder name and choose an unused name for
  `Rechecked`. Open the new folder and review the regenerated parts and checks.
  The [project command](project.md#revise-without-overwriting) leaves the
  original intact. Jobs and fit confirmations stay with the original.
- Use the [project workflow](project.md) for Folio or a project with jobs.
  The editor leaves those folders alone. The read-only Python entry point is
  `printlint.project.inspection.inspect_design(path)`. It returns the box and
  its summary without refreshing the source page or creating a lock there.

## Prepare the parts separately

Check the exact machine, material, and process in your slicer. Use one
`design/body.stl` and one `design/lid.stl`, each open side up on a separate plate.
Inspect the toolpaths before printing. For assembly, turn the lid over 180°
about X and lower it onto the upright body. Only a physical test can confirm
that the lid seats and lifts off freely.
