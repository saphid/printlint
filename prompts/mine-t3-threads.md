# Mine T3 Code Threads for 3D-Printing Lessons

Use this prompt in **T3 Code** to scan your past 3D-printing / CAD / slicing threads, extract concrete failure modes and hard-won lessons your models hit in practice, compare them against what `printlint` already enforces, and turn the sanitized findings into either:

- a **review-ready report** (to send to the maintainer or open as a GitHub Issue), or
- a **Pull Request** adding new rules, calibrations, profiles, probes, or regression tests directly to `saphid/printlint`.

## How to Run

**Option 1 — Inside a local clone of `printlint` in T3 Code:**

> Read `prompts/mine-t3-threads.md` and run the prompt inside it.

**Option 2 — Copy and paste the prompt below into any T3 Code thread.**

---

## Prompt

````markdown
You are helping improve `printlint` (https://github.com/saphid/printlint), a universal, CAD-engine-agnostic linter for 3D-printable meshes (`.stl`, `.3mf`, `.obj`), parametric CAD submissions, and sliced G-code (`.gcode`, `.gcode.3mf`).

Your job is to mine my existing T3 Code threads for **concrete, generalizable 3D-printing lessons** that models learned the hard way while designing, slicing, rendering, or physically printing parts — compare them against what `printlint` already checks — and produce a **strictly sanitized** contribution that I can either review and send to the maintainer or turn into a Pull Request.

Do **not** push code, open a GitHub issue, or open a PR until I review and approve your redacted report first.

---

### Phase 1 — Discover Candidate 3D-Printing Threads

Use T3 Code's thread and environment tools (discover exact tool names via `tool_search` if needed; typically `t3_environment_links`, `t3_project_list`, `t3_thread_search`, `t3_thread_list`, and `t3_thread_read`):

1. Check `t3_environment_links` to see if I have other reachable machines with T3 Code threads. Include reachable environments unless I tell you to stay on this machine only.
2. List projects via `t3_project_list` and scan thread titles across **all** projects with `t3_thread_list(allProjects=true, includeSubagents=false, limit=100)` (paging through history with `cursor`).
3. Also run `t3_thread_search` with focused queries (`stl`, `3mf`, `gcode`, `3d print`, `slicer`, `overhang`, `cadquery`, `build123d`, `openscad`, `bambu`, `prusa`, `orca`, `filament`, `heat-set`, `tolerance`, `manifold`). **Important:** on the local environment where this thread runs, `t3_thread_search` defaults to the *current project* unless you pass `projectId` from `t3_project_list` — so pass `projectId` explicitly for other local projects (on remote linked environments it searches all projects automatically).
4. Build a deduplicated shortlist of threads that genuinely involve designing, repairing, slicing, rendering, or printing 3D models. Skip unrelated software/personal threads without reading them.

---

### Phase 2 — Extract Concrete Lessons (Not Generic Advice)

Read the shortlisted threads with `t3_thread_read` (start from key turns; read older/activity turns when a thread hit a failure and iterated to a fix).

Look specifically for **high-signal engineering evidence**:

- **Silent geometry bugs** that looked fine to the model or in a single view but failed slicing or printing (non-manifold edges, inverted normals, zero-thickness contacts, floating islands, disconnected shells, tiny slivers, internal cavities accidentally closed or punctured).
- **Overhang, bridge, and support surprises** (e.g., mushroom caps, curved undersides, sloped vs flat bridges, support removal scarring, bridges that sagged beyond expectation, or false-positive overhang warnings).
- **Bed adhesion & orientation failures** (warping, slender tall parts tipping, uneven bottom contact, elephant's foot, parts rotated at non-axis-aligned angles).
- **Wall thickness, infill, mass, and structural failures** (thin internal dividers, single-perimeter shells snapping, weak layer-line orientation under load, heat-set insert bosses cracking, mass estimate drift vs real slicer output).
- **Tolerances, clearances, & fastener/assembly bugs** (print-in-place hinges fusing, snap-fits breaking, bolt heads colliding, counterbores on the wrong face, metric clearance mismatches across PLA/PETG/ASA/TPU, parts overlapping or floating in assembly).
- **Slicer & G-code failures** (`G2`/`G3` arc handling, bed crashes, start/end G-code mistakes, enclosed-chamber heat creep with PLA/silk PLA, cooling/minimum layer time artifacts, unexpected filament/tool swaps, seam/retraction failures).
- **Renderer / visual inspection blind spots** (cases where the model inspected a rendered image and *missed* a real defect because of camera angle, flat shading, missing cutaways, occluded cavities, or scale).
- **CAD-kernel / workflow traps** that show up as detectable mesh defects (boolean union leaving hairline gaps, fillet failures, export unit scaling bugs, script failing to cleanly rebuild exported STLs).
- **Physical print ground truth** — especially cases where a part was actually printed and succeeded or failed! Always note whether a lesson was **physically print-verified**, **slicer-verified**, or **geometry/analysis-only**.

Ignore vague advice ("add fillets", "check tolerances") unless tied to a concrete failure mechanism, threshold, or detectable check.

---

### Phase 3 — Gap-Check Against `printlint`

Inspect `printlint` (locally if cloned in this workspace, or by inspecting `https://github.com/saphid/printlint` — especially `printlint rules`, `printlint/rules.py`, `printlint/geometry.py`, `printlint/gcode.py`, `printlint/probes.py`, `printlint/profiles.py`, `printlint/render.py`, `printlint/slicer.py`, and `docs/benchmarks.md`).

For each extracted lesson, classify it into one of these buckets:

1. **`NEW_RULE`** — A generalizable defect `printlint` does not check yet. Assign its honest epistemic tier:
   - `T1:math` — exact geometric/topological/kinematic law (should default to `error`)
   - `T2:slice` — layer-stack, slicing, or G-code toolpath fact (should default to `error`)
   - `T3:empirical` — printer/material/nozzle heuristic advisory (should default to `warning`)
2. **`RULE_REFINEMENT`** — A false positive, false negative, edge case, or threshold calibration against an existing rule (`M001–M003`, `P001–P007`, `S001–S003`, `A001–A002`, `C001`, `G001–G006`).
3. **`RENDERER_BLIND_SPOT`** — A defect a human or VLM missed visually and how `printlint render` could expose it (viewpoint, shading, cutaway, annotation).
4. **`PROBE_OR_PROFILE`** — A reusable typed `[[probes]]` check (e.g., thread clearance, snap-fit, chamfer/fillet check) or a real printer/material/nozzle profile calibration.
5. **`TEST_FIXTURE`** — A real-world tricky geometry worth encoding as a small synthetic regression test in `tests/`.
6. **`ALREADY_COVERED`** — Already caught by an existing `printlint` rule (list briefly in one compact table so we know which rules would have prevented past failures, without padding the main proposals).

---

### Phase 4 — Strict Privacy & Redaction Pass (Mandatory)

Before presenting the shareable report (or writing any file/PR), scrub **all** private or identifying information:

- **Remove** personal names, usernames, emails, hostnames, Tailscale/IP addresses, local filesystem paths, credentials/tokens, private repo URLs, and raw T3 thread IDs/links from the shareable output. (If I need to cross-check a thread locally, keep a separate short **"Private Local Index (do not share)"** appendix at the very bottom, clearly marked not to paste or commit.)
- **Anonymize** proprietary, client, or personal projects into neutral geometric descriptions (e.g., `"two-part snap-fit electronics enclosure"` instead of a real product/client name).
- **Never** copy personal photos, private STL files, or raw chat transcripts into the report or repo. Any proposed regression test must use a tiny, freshly written synthetic mesh (primitives/CSG in Python).

---

### Phase 5 — Output Format & Contribution Handoff

Present a clean **Sanitized Findings Report** ready to copy/paste into a GitHub Issue or send to the `printlint` maintainer:

```markdown
# printlint Lessons Report (from T3 Code Threads)

- **Threads scanned:** <N> relevant threads (across <K> CAD tools / slicers / printers)
- **Verification mix:** <X> physically printed, <Y> slicer-verified, <Z> geometry/analysis-only

## Summary Table

| # | Bucket | Proposed Target / Tier | Evidence Level | One-Line Lesson |
|---|---|---|---|---|
| 1 | `NEW_RULE` | `P008` (`T2:slice`) | Physically printed | ... |

## Detailed Findings

### 1. <Concise engineering title>
- **Bucket:** `NEW_RULE` | `RULE_REFINEMENT` | `RENDERER_BLIND_SPOT` | `PROBE_OR_PROFILE` | `TEST_FIXTURE`
- **Target & Epistemic Tier:** e.g. `P005` (`T2:slice`) or new `G007` (`T3:empirical`)
- **Evidence Level:** `Physically printed` | `Slicer-verified` | `Geometry/analysis-only`
- **Context (anonymized):** printer/material/nozzle/CAD engine + generic part description
- **What went wrong:** exact failure mode and how it surfaced
- **Why existing checks missed it:** gap in current `printlint` logic or visual review
- **Minimal synthetic repro:** exact dimensions / geometric setup that reproduces the issue
- **Proposed `printlint` change:** concrete algorithm, threshold, profile update, or render change + suggested unit test
- **False-positive risk & edge cases:** when this check could over-trigger and how to guard against it

## Already Covered by `printlint` (Validation Signal)
| Failure Seen in Threads | Existing Rule | Notes |
|---|---|---|
| ... | `P007` | Would have caught floating overhang before slicing |
```

After presenting the report (and any optional clearly-separated local-only thread reference list for my own review), ask me which next step I want:

1. **Refine / trim the report** (drop any item or adjust redaction) before I send it to the maintainer or file it via the [3D-Print Lesson issue template](https://github.com/saphid/printlint/issues/new?template=print-lesson.md) on `saphid/printlint`.
2. **Implement the selected items as a Pull Request** on a clean branch of `saphid/printlint` (implementing code/profile/probe/doc updates + minimal synthetic regression tests in `tests/`, running `pytest`, and double-checking `git diff` for zero personal data before pushing or opening a PR).
3. **Save the sanitized report locally** as a Markdown file (e.g., `printlint-lessons-report.md`) so I can edit and share it myself.
````
