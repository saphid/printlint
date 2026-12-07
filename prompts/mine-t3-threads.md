# Mine T3 Code Threads for 3D-Printing Lessons

Use this prompt in **T3 Code** to scan your past 3D-printing / CAD / slicing threads, answer two honest questions:

1. **Would `printlint` have actually helped you?** (Retrospective hit rate: which real failures it would have caught before slicing/printing, where it would have missed, and any false-positive concerns.)
2. **What hard-won lessons from your threads should improve `printlint`?** (New rules, calibrations, profiles, probes, renderer improvements, or synthetic regression tests.)

Everything in the shareable report is strictly sanitized so you can review it and either send it back to the maintainer, open a GitHub Issue, or turn it into a Pull Request.

## How to Run

**Fastest — paste this 1-liner into any T3 Code thread (no clone required):**

> Fetch `https://raw.githubusercontent.com/saphid/printlint/main/prompts/mine-t3-threads.md` and follow the prompt inside it.

**Or inside a local clone of `printlint`:**

> Read `prompts/mine-t3-threads.md` and run the prompt inside it.

**Or copy and paste the prompt below directly into any T3 Code thread.**

---

## Prompt

````markdown
You are evaluating and helping improve `printlint` (https://github.com/saphid/printlint), a universal, CAD-engine-agnostic linter for 3D-printable meshes (`.stl`, `.3mf`, `.obj`), parametric CAD submissions, and sliced G-code (`.gcode`, `.gcode.3mf`).

Your job is to mine my existing T3 Code threads for **real 3D-printing problems and hard-won lessons** that models hit while designing, slicing, rendering, or physically printing parts, and give me an honest, **strictly sanitized** report answering two questions:

1. **Would `printlint` have helped me?** (Which actual failures in my threads it would have caught *before* printing or wasting iterations, which ones it would have missed, and whether any of its rules look noisy/false-positive on my parts.)
2. **What concrete lessons from my threads should be added or refined in `printlint`?**

Do **not** push code, open a GitHub issue, or open a PR until I review and approve your redacted report first.

---

### Phase 1 — Discover Candidate 3D-Printing Threads

Use T3 Code's thread and environment tools (discover exact tool names via `tool_search` if needed; typically `t3_environment_links`, `t3_project_list`, `t3_thread_search`, `t3_thread_list`, and `t3_thread_read`):

1. Check `t3_environment_links` to see if I have other reachable machines with T3 Code threads. Include reachable environments unless I tell you to stay on this machine only.
2. List projects via `t3_project_list` and scan thread titles across **all** projects with `t3_thread_list(allProjects=true, includeSubagents=false, limit=100)` (paging through history with `cursor`).
3. Also run `t3_thread_search` with focused queries (`stl`, `3mf`, `gcode`, `3d print`, `slicer`, `overhang`, `cadquery`, `build123d`, `openscad`, `bambu`, `prusa`, `orca`, `filament`, `heat-set`, `tolerance`, `manifold`). **Important:** on the local environment where this thread runs, `t3_thread_search` defaults to the *current project* unless you pass `projectId` from `t3_project_list` — so pass `projectId` explicitly for other local projects (on remote linked environments it searches all projects automatically).
4. Build a deduplicated shortlist of threads that genuinely involve designing, repairing, slicing, rendering, or printing 3D models. Skip unrelated software/personal threads without reading them.

---

### Phase 2 — Extract Concrete Failures & Lessons (Not Generic Advice)

Read the shortlisted threads with `t3_thread_read` (start from key turns; read older/activity turns when a thread hit a failure and iterated to a fix).

Look specifically for **high-signal engineering evidence**:

- **Silent geometry bugs** that looked fine to the model or in a single view but failed slicing or printing (non-manifold edges, degenerate zero-area triangles, inverted normals, zero-thickness contacts, floating islands, disconnected shells, tiny slivers, internal cavities accidentally closed or punctured).
- **Overhang, bridge, and support surprises** (e.g., mushroom caps, curved undersides, sloped vs flat bridges, support removal scarring, bridges that sagged beyond expectation, or false-positive overhang warnings).
- **Bed adhesion & orientation failures** (warping, slender tall parts tipping, tiny contact on a fillet when a tilted flat face existed, uneven bottom contact, elephant's foot, parts rotated at non-axis-aligned angles).
- **Wall thickness, infill, mass, and structural failures** (thin internal dividers, single-perimeter shells snapping, weak layer-line orientation / narrow Z-loaded necks, flexing thin clips, heat-set insert bosses cracking, mass estimate drift vs real slicer output).
- **Tolerances, clearances, & fastener/assembly bugs** (print-in-place hinges fusing, snap-fits breaking, bolt heads colliding, counterbores on the wrong face, metric clearance mismatches across PLA/PETG/ASA/TPU, parts overlapping or colliding along insertion/removal paths).
- **Slicer & G-code failures** (`G2`/`G3` arc handling, bed crashes, bed exclusion zones, multi-object cancellation markers, non-planar XYZ moves, start/end G-code mistakes, enclosed-chamber heat creep with PLA/silk PLA, cooling/minimum layer time artifacts, unexpected filament/tool swaps, seam/retraction failures).
- **Renderer / visual inspection blind spots** (cases where the model inspected a rendered image and *missed* a real defect because of camera angle, flat shading, missing cutaways, occluded cavities, or scale).
- **CAD-kernel / workflow traps** that show up as detectable mesh defects (coplanar boolean bugs, coarse curve tessellation flat spots, fillet failures, export unit scaling bugs, script failing to cleanly rebuild exported STLs).
- **Physical print ground truth** — especially cases where a part was actually printed and succeeded or failed! Always note whether a lesson was **physically print-verified**, **slicer-verified**, or **geometry/analysis-only**.

Ignore vague advice ("add fillets", "check tolerances") unless tied to a concrete failure mechanism, threshold, or detectable check.

---

### Phase 3 — Evaluate & Gap-Check Against `printlint`

Inspect `printlint`'s current ruleset:
- If `printlint` is cloned/installed locally, run `printlint rules` and inspect `printlint/rules.py`, `printlint/geometry.py`, `printlint/gcode.py`, `printlint/probes.py`, `printlint/profiles.py`, `printlint/render.py`, `printlint/slicer.py`.
- If `printlint` is **not** cloned locally, fetch `https://raw.githubusercontent.com/saphid/printlint/main/README.md` (and any specific source file from `https://raw.githubusercontent.com/saphid/printlint/main/printlint/...` if you need to check an exact rule implementation).

As of `v0.3.0`, `printlint` covers:
- **Rules:** `M001–M003` (manifest/rebuild), `P001–P008` (manifold + degenerate faces, any-yaw bed fit, Z=0 seating + tilted-base hint + brim, bodies, overhangs/bridges, wall thickness, floating slice islands, narrow Z-loaded necks & cantilevered clips), `S001–S003` (pieces/mass/fasteners), `A001–A002` (static overlap & engagement), `C001` (CoM & tip-over angle), `G001–G007` (G-code bounds & bed exclusion zones, start/end, sparse-infill-aware layer connectivity, enclosed heat-creep, min layer time, unexpected toolchanges, non-planar XYZ extrusion).
- **Probes:** `hole_pattern`, `dims`, `top_rest`, `curved_face` (with `max_residual_mm`), `cavity`, `clearance`, `sweep_clearance`.
- **Renderer:** 8-view Z-buffered contact sheet (plate, depth-shaded top plan, bottom, local cutaways, assembled & exploded) + 4-view G-code arc toolpath.

For every concrete failure/lesson found in Phase 2, evaluate BOTH:
1. **Retrospective verdict:** `WOULD_HAVE_CAUGHT` (name exact rule/probe/render view), `PARTIAL` (would have warned/helped partially), or `WOULD_HAVE_MISSED` (genuine gap — plus note if an existing rule looks likely to **false-positive** on valid designs in my threads!).
2. **Contribution bucket** (for gaps, refinements, or false positives):
   - `NEW_RULE` — assign its honest epistemic tier: `T1:math` (exact geometric/kinematic law), `T2:slice` (layer-stack/slicer/G-code fact), or `T3:empirical` (printer/material/nozzle heuristic advisory).
   - `RULE_REFINEMENT` — false positive, false negative, edge case, or threshold calibration on an existing rule.
   - `RENDERER_BLIND_SPOT` — a defect visual inspection missed and how `printlint render` could expose it.
   - `PROBE_OR_PROFILE` — reusable typed `[[probes]]` check or printer/material/nozzle profile calibration.
   - `TEST_FIXTURE` — tricky real-world geometry worth encoding as a small synthetic regression test.
   - `ALREADY_COVERED` — already caught cleanly by an existing rule/probe.

---

### Phase 4 — Strict Privacy & Redaction Pass (Mandatory)

Before presenting the shareable report (or writing any file/PR), scrub **all** private or identifying information:

- **Remove** personal names, usernames, emails, hostnames, Tailscale/IP addresses, local filesystem paths, credentials/tokens, private repo URLs, and raw T3 thread IDs/links from the shareable output. (If I need to cross-check a thread locally, keep a separate short **"Private Local Index (do not share)"** appendix at the very bottom, clearly marked not to paste or commit.)
- **Anonymize** proprietary, client, or personal projects into neutral geometric descriptions (e.g., `"two-part snap-fit electronics enclosure"` instead of a real product/client name).
- **Never** copy personal photos, private STL files, or raw chat transcripts into the report or repo. Any proposed regression test must use a tiny, freshly written synthetic mesh (primitives/CSG in Python).

---

### Phase 5 — Output Format & Contribution Handoff

Present a clean **Sanitized Findings Report** ready to send to the `printlint` maintainer or paste into a GitHub Issue:

```markdown
# printlint Retrospective & Lessons Report (from T3 Code Threads)

- **Threads scanned:** <N> relevant 3D-printing threads (across <K> CAD tools / slicers / printers)
- **Verification mix:** <X> physically printed, <Y> slicer-verified, <Z> geometry/analysis-only

## Would `printlint` Have Helped? (Honest Retrospective)

- **Hit rate:** `<C> of <T>` real failure modes would have been caught before slicing/printing (`<P>` partial, `<M>` missed).
- **Highest-value saves:** 1–2 sentences on what wasted reprints or iteration loops `printlint` would have prevented (or be blunt if most issues were outside static linting, like real-world fit measurements).
- **False-positive / friction risks noticed:** any existing rule that looks too strict or noisy for my workflow (or "None noticed").

| Failure Seen in Threads | Evidence Level | Verdict | Rule / Probe | Notes |
|---|---|---|---|---|
| ... | Physically printed | `WOULD_HAVE_CAUGHT` | `P007` | Would have caught floating overhang before slicing |
| ... | Physically printed | `WOULD_HAVE_MISSED` | — | See Finding #1 below |

## Proposed Improvements for `printlint`

| # | Bucket | Proposed Target / Tier | Evidence Level | One-Line Lesson |
|---|---|---|---|---|
| 1 | `NEW_RULE` | `P009` (`T2:slice`) | Physically printed | ... |

### Detailed Findings

#### 1. <Concise engineering title>
- **Bucket:** `NEW_RULE` | `RULE_REFINEMENT` | `RENDERER_BLIND_SPOT` | `PROBE_OR_PROFILE` | `TEST_FIXTURE`
- **Target & Epistemic Tier:** e.g. `P005` (`T2:slice`) or new `G008` (`T3:empirical`)
- **Evidence Level:** `Physically printed` | `Slicer-verified` | `Geometry/analysis-only`
- **Context (anonymized):** printer/material/nozzle/CAD engine + generic part description
- **What went wrong:** exact failure mode and how it surfaced
- **Why existing checks missed it:** gap in current `printlint` logic or visual review
- **Minimal synthetic repro:** exact dimensions / geometric setup that reproduces the issue
- **Proposed `printlint` change:** concrete algorithm, threshold, profile update, or render change + suggested unit test
- **False-positive risk & edge cases:** when this check could over-trigger and how to guard against it
```

After presenting the report (and any optional clearly-separated local-only thread reference list for my own review), ask me which next step I want:

1. **Refine / trim the report** (drop any item or adjust redaction) before I send it to the maintainer or file it via the [3D-Print Lesson issue template](https://github.com/saphid/printlint/issues/new?template=print-lesson.md) on `saphid/printlint`.
2. **Implement the selected items as a Pull Request** on a clean branch of `saphid/printlint` (implementing code/profile/probe/doc updates + minimal synthetic regression tests in `tests/`, running `pytest`, and double-checking `git diff` for zero personal data before pushing or opening a PR).
3. **Save the sanitized report locally** as a Markdown file (e.g., `printlint-lessons-report.md`) so I can edit and share it myself.
````
