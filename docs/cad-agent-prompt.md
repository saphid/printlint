# CAD Submission Agent Prompt Template

Use this template as the project `AGENTS.md` inside a 3D-printable CAD submission directory evaluated by `printlint`.

---

Make the 3D-printable design described in the brief (request, budgets, required probes).

Deliver:
- Printable mesh file(s) (`.stl` or `.3mf`), seated flat on Z = 0 in print orientation
- Parametric source (`model.py`, `model.scad`, or `rebuild_cmd`) that regenerates them
- `submission.json` (`parts[{file, quantity, role, bodies}]`, `fasteners[{spec, quantity, kind}]`, `assembly_instances[{file, translate_mm, rotate_deg}]`)

Commands:
- `printlint check . --brief BRIEF.toml --rebuild` (done when exit code is 0)
- `printlint inspect . --json` (exact extents, volume, mass, bed contact, overhangs)
- `printlint render . -o preview.png` (8-view Z-buffered contact sheet with cutaways & exploded assembly)
- `printlint rules` (every enforced rule and its epistemic tier)
