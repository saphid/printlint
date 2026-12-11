# printlint Contributor & Coding Agent Guide

> Looking for the CAD-design agent prompt template? See [`docs/cad-agent-prompt.md`](docs/cad-agent-prompt.md).

## Verification Gate (run before every commit)

```sh
ruff check printlint tests
mypy printlint
pytest -v
```

Every commit must keep all three green. CI runs these plus CLI smoke checks across Python 3.11–3.14.

Locally, use the repo venv: `.venv/bin/pytest -q` (likewise `.venv/bin/ruff`, `.venv/bin/mypy`).

## Review & Release

- Every code change gets an adversarial review loop before it is released.
- Releases: publish a tagged GitHub Release → [`.github/workflows/publish.yml`](.github/workflows/publish.yml) → PyPI via OIDC Trusted Publishing. Never upload to PyPI by hand.
- Outside testers retest a release with [`prompts/retest-v0.6.md`](prompts/retest-v0.6.md); update it when a release changes what they should retest.

## Architecture Map

- `printlint/spec.py` — Typed `Brief`, `Part`, `Fastener`, `Instance`, `Submission` dataclasses and strict manifest/brief validation.
- `printlint/profiles.py` — Built-in printer (`p2s`, `p1s`, `x1c`, `a1`, `a1mini`, `mk4`, `ender3`, `voron24_350`, `generic`) & material profiles, named nozzle variants, nozzle-derived thresholds (line width, min wall/feature, layer range), validated custom TOML resolution and precedence (see `docs/profiles.md`).
- `printlint/slicer_profiles.py` — Offline, size-capped import of PrusaSlicer `.ini`, OrcaSlicer/Bambu Studio preset `.json` (file or folder) and project `.3mf` settings into profile tables.
- `printlint/geometry/` — Exact mesh loading, stdlib Core + Production Extension 3MF parser, `manifold3d` topological checks, yaw-invariant bed fit, overhangs/bridges, floating islands, thin-wall ray-casting, slender features, and print-orientation suggestions.
- `printlint/gcode/` — Multi-plate `.gcode.3mf` & `.gcode` parser (full G2/G3 arcs, Bambu metadata/AMS manifest), layer connectivity, and `G001–G009` readback checks.
- `printlint/rules.py` — Tiered mesh/assembly/stability rules (`M001–M003`, `P001–P008`, `S001–S003`, `A001–A002`, `C001`) and the canonical `RULE_CATALOG` (`RULE_META`).
- `printlint/probes.py` — Typed dimensional probes (`hole_pattern`, `dims`, `top_rest`, `curved_face`, `cavity`, `clearance`, `sweep_clearance`) and `M002` clean rebuild check.
- `printlint/check.py` — Top-level `check()`, `inspect_target()`, and `Report` scoring/serialization.
- `printlint/render.py` — Pure-NumPy + Pillow Z-buffered 8-view mesh & 4-view G-code contact-sheet renderer.
- `printlint/cli.py` & `printlint/mcp_server.py` — CLI entrypoints and zero-dependency JSON-RPC 2.0 MCP stdio server.
- `printlint/slicer.py` — Optional headless PrusaSlicer / OrcaSlicer / Bambu Studio backend adapter.
- `printlint/judge.py` — Blinded judging packet builder and calibration checks.
- `skills/printlint/` — Agent Skills / Hermes skill (`SKILL.md` + `references/`). On release, bump its `metadata.version` and `@vX.Y.Z` install pins with `pyproject.toml`, and also the README pins/`<tag>` placeholders in "Agent Skill and MCP Setup" and `SERVER_INFO["version"]` in `mcp_server.py` (not covered by tests); `tests/test_agent_skill.py` checks frontmatter, pins and that every shown command parses with `cli.build_parser()`.

## Non-Negotiable Invariants

1. **Zero new runtime dependencies:** Keep XML/JSON/ZIP/MCP parsing strictly stdlib (no `lxml`, no web frameworks).
2. **Hard safety caps on untrusted inputs:** Enforce compressed & decompressed byte caps, XML element caps, 3MF component depth/visit caps, mesh face caps (`MAX_MESH_FACES`), and G-code line/total-byte caps before allocating large structures. STEP import/tessellation runs only in the resource-limited child (`geometry/_step_worker.py`; `MAX_STEP_BYTES`/`MAX_STEP_SECONDS`, plus `MAX_STEP_MEMORY_BYTES` as `RLIMIT_AS` on Linux only) — never import OCCT in the parent process. Never let malformed input crash with `KeyError`/`IndexError`/`ZeroDivisionError` — raise `ValueError` or `SpecError`.
3. **Rule catalog parity:** Every rule ID emitted in `Finding(...)` (except `*000` error sentinels and `M002`) must be registered in `RULE_CATALOG` (`printlint/rules.py`) and documented in `README.md`. Enforced by `tests/test_factory_invariants.py`.
4. **Backward compatibility:** Preserve existing CLI flags, JSON metric keys, `printlint/__init__.py` exports, explicit `submission.json` `bodies` semantics, and single-plate `.gcode` behavior.
5. **Security:** Never instruct users to fetch and execute unpinned remote prompts from `main`.
