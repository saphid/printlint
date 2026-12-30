# Design a fitted box offline

Select the body or lid to see its measurements, change the design and compare
the checked parts at the same scale. Each saved project contains both STL
files, the measurements and the geometry checks. The editor works offline
and has no slicing or printer controls.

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

## Fix a stability warning

Try this in a folder where you can create two projects. This example
intentionally fails the strict geometry check. The project command reports
the failure and leaves a folder you can inspect.

```sh
printlint project Tall "a box with a lid, inside 5 x 5 x 60 mm" --printer mk4
```

1. In the editor, choose **Open**, select `Tall` and choose **Open project**.
   The editor highlights the **Body**. Click either part in the drawing or
   choose **Body** or **Lid** to inspect it.
2. Read **P003** below the model. The 60 mm inside height plus the 2 mm floor
   makes the exported body 62 mm tall. Its short side is only 9 mm. The ratio
   is 6.9 times the base width, above the warning threshold of 6. **Review**
   shows the original finding. Warnings block a strict save.
3. Choose **Edit height** and enter `40`. You can keep typing while the draft
   appears. **Review**, **Compare** and saving wait for the current checks.
   Incomplete input clears the model and results.
4. When geometry passes, compare **Before** and **Now**. The body is now
   42 mm tall on the same base. The ratio fell to 4.7 and the warning cleared.
   Choose **Compare** to switch between the pair and the current design.
   The pair shows the last two different checked designs in this session.
5. Choose **Undo** to bring the warning back and **Redo** to restore the
   repair. **Save revision** creates a new sibling folder. Name it `Shorter`.
6. Choose **Open original**, then **Open project**. The original still shows
   60 mm inside. Reopen `Shorter` to return to 40 mm. After restarting the
   editor, use **Open** and select either folder directly.

The editor keeps up to 50 edits in memory, including printer choices and
changes made with **Describe**. Opening, saving, reverting or starting a new
box clears this history. Undo and redo never change saved files.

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
6. Choose **Review** to read the measurements and findings. Wait for
   **Geometry passed** before saving.
7. Choose **Save project**. Enter `Field kit` as the new folder name.
   Select an existing parent folder. Choose **Save in new folder** and check
   the path shown in **Project folder**.

## Inspect the lid fit

Select **Lid** and choose **Edit side gap**. The **Fit** view cuts through
the closed rim on the side with the smallest measured clearance. The amber
lid roof rests on the teal body, so the seated surface gap is zero. The
horizontal gap between the walls lets the lid slide on and off.

Try `0.45` mm per side. Compare the two sections to see the extra space.
Choose **Lifted** to compare the full parts. The overview rounds the measured
values. **Review** shows the more precise STL dimensions, the side gap,
the sampled removal check and any coordinate roundoff it allowed. A passing
check cannot confirm physical fit. Undo the change to keep the example size.

## Keyboard controls

Use Tab and Shift+Tab to move between controls. Enter or Space activates a
button. Use the arrow keys to choose a printer. Escape closes a dialog.
On macOS, you can also use Command for these shortcuts.

| Action | Shortcut |
| --- | --- |
| Select body or lid | Ctrl+B or Ctrl+L |
| Edit the highlighted measurement, including from Review | Ctrl+E |
| Compare with the previous checked model | Ctrl+K |
| Undo or redo | Ctrl+Z or Ctrl+Y (also Ctrl+Shift+Z) |
| Describe or review | Ctrl+D or Ctrl+R |
| New, open or save | Ctrl+N, Ctrl+O or Ctrl+S |
| Quit | Ctrl+Q |

## Save a longer revision

1. Change **Length** to 90 mm. Leave the other fields unchanged.
2. Choose **Compare** to see the change from 80 to 90 mm. The new outside
   length is 98.6 mm.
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
