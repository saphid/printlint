# Compare a saved fitted box after an upgrade

If the [editor](editor.md) declines an older project at `check.json`, keep
the folder intact. With the current Printlint installed, run this from the
parent of the saved folder. Replace `Original` with its name.

```sh
python -m printlint.project.history Original
```

This is a read-only comparison for **design-only fitted boxes**. It does
not resume the project, refresh the page, create a lock in the folder, or
change any checks. It refuses Folio, a job record or a `jobs-*` folder. See
the [project guide](project.md#resume-or-recover) for those projects.

## Read the two results

The reader checks the file hashes in `project.json` and regenerates the
box from `design/design.json` in a temporary folder. The saved parameters,
brief, assembly placement and **both STL files** must match this export.
It checks the source again before returning.

| Result | What it means |
| --- | --- |
| Saved, reproduced | This build can reproduce every recorded design file. Text may use LF or CRLF. The exact former A002 pass wording is also recognized. |
| Saved, unverified | A report, preview or assembly guide differs. The saved outcome is only a claim. A changed report with recomputed hashes can look like an old report. |
| Current | The strict check of the freshly generated box. Its result and findings come entirely from the installed checker. |

For example, a 92 × 57.5 × 25 mm box with a 1.70 mm wall recorded a
24.74 mm cavity and failed under the earlier measurement. The same meshes
now measure about 25 mm and pass. The original failure stays in place.
An 8.5 × 5.25 × 70 mm box can still fail strict checks on the P003
footprint warning even when the cavity passes. A software version alone
cannot distinguish these reports. The reader does not rerun the old cavity
algorithm or certify who created the project.

Exit **0** means the current strict check passed. Exit **1** means the
current check failed. Review the fresh findings and revise the design.
Exit **2** means comparison stopped. A missing, linked, stale or inconsistent
record, or a mesh that differs even after rehashing, cannot establish a
result for the saved geometry. Do not use the old files for printing.

## Keep a new checked copy

If you trust the dimensions and settings, choose an unused sibling name
and run the existing [revision command](project.md#revise-without-overwriting)
from the parent folder.

```sh
printlint project Rechecked --from Original
```

This **recovers parameters only**. It builds both STLs, reports, preview
and guide again. Review `Rechecked` before using it. If the comparison
stopped, a pass in the new folder says nothing about the old meshes.
The original, its jobs and any observations stay where they are. The
editor still requires the complete set of matching design files.

## Inspect the evidence

```sh
python -m printlint.project.history Original --json
```

In Python, `from printlint.project.history import inspect_history` and
`inspect_history("Original")` return the same data. The function raises
`ValueError` if comparison stops.

* `original` includes the saved parameters, the SHA-256 of `project.json`,
  and the nine recorded design hashes. `different_files` lists files that
  did not match after the supported text variants were considered.
* `historical` keeps `reported_passed`, failed rule names and the reported
  cavity depth separate from the current report. Check `reproduced` before
  interpreting them. Unknown failed rules appear as `unknown`.
* `current` includes the new strict report, `failed_rules` and `cavity_mm`.
  Use `current.passed` for the current verdict. A pass does not confirm
  slicing, printing or physical fit.
