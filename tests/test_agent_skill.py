"""Drift checks for the Agent Skills / Hermes skill in skills/printlint/."""

from __future__ import annotations

import json
import re
import runpy
import shlex
import shutil
import tomllib
from pathlib import Path

import pytest

from printlint import check, inspect_target
from printlint.cli import build_parser, main
from printlint.mcp_server import TOOLS
from printlint.profiles import MATERIAL_PROFILES, PRINTER_PROFILES
from printlint.rules import TIER_LABELS

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "skills" / "printlint"
SKILL_MD = SKILL_DIR / "SKILL.md"
SKILL_DOCS = [SKILL_MD, *sorted((SKILL_DIR / "references").glob("*.md"))]
REPORT_MD = SKILL_DIR / "references" / "report-format.md"
FIXTURES = ROOT / "tests" / "fixtures"

# https://agentskills.io/specification (frontmatter fields and limits)
SPEC_FIELDS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# Hermes skill authoring standard: description <= 60 chars, one sentence, ends with a period.
HERMES_DESCRIPTION_MAX = 60


def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    return v


def _frontmatter(text: str) -> tuple[dict[str, str], dict[str, str], str]:
    """Parse the small YAML subset the skill uses: top-level scalars plus one nested ``metadata`` map."""
    assert text.startswith("---\n"), "SKILL.md must start with a '---' frontmatter line"
    end = text.find("\n---\n", 4)
    assert end != -1, "unterminated frontmatter"
    top: dict[str, str] = {}
    metadata: dict[str, str] = {}
    current: str | None = None
    for line in text[4:end].splitlines():
        assert "\t" not in line, "tabs are not valid YAML indentation"
        if not line.strip():
            continue
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if m:
            current = m.group(1)
            assert current not in top, f"duplicate frontmatter key {current}"
            top[current] = _unquote(m.group(2))
            continue
        assert line.startswith("  ") and current == "metadata", f"unexpected frontmatter line: {line!r}"
        child = re.match(r"^  ([A-Za-z0-9_.-]+):\s*(.*)$", line)
        if child:
            metadata[child.group(1)] = _unquote(child.group(2))
    return top, metadata, text[end + 5 :]


def _printlint_commands(text: str) -> list[str]:
    """Every ``printlint ...`` command shown in inline code or fenced code blocks."""
    cmds: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            for part in line.split(";"):
                if part.strip().startswith("printlint "):
                    cmds.append(part.strip())
            continue
        cmds.extend(m.group(1) for m in re.finditer(r"`(printlint [^`]+)`", line))
    return cmds


def test_skill_frontmatter_follows_agent_skills_spec_and_hermes_standard():
    top, metadata, body = _frontmatter(SKILL_MD.read_text(encoding="utf-8"))

    assert {"name", "description"} <= set(top), "name and description are required"
    assert set(top) <= SPEC_FIELDS, f"non-spec frontmatter keys: {sorted(set(top) - SPEC_FIELDS)}"

    name = top["name"]
    assert 1 <= len(name) <= 64 and NAME_RE.match(name), name
    assert name == SKILL_DIR.name, "name must match the skill directory"

    desc = top["description"]
    assert 0 < len(desc) <= HERMES_DESCRIPTION_MAX, (len(desc), desc)
    assert desc.endswith("."), desc
    assert 0 < len(top.get("compatibility", "x")) <= 500

    version = _version()
    assert metadata.get("version") == version, "bump skill metadata.version with each release"

    fm_text = SKILL_MD.read_text(encoding="utf-8").split("\n---\n", 1)[0]
    hermes = re.search(r"^  hermes:\n((?:    .*\n)+)", fm_text + "\n", re.M)
    assert hermes, "metadata.hermes block missing"
    hermes_keys = set(re.findall(r"^    ([a-z_]+):", hermes.group(1), re.M))
    assert {"category", "tags"} <= hermes_keys, hermes_keys

    assert len(body.splitlines()) < 500, "keep SKILL.md under 500 lines (spec guidance)"


def _version() -> str:
    return str(tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"])


@pytest.mark.parametrize("doc", SKILL_DOCS, ids=lambda p: p.name)
def test_skill_repo_refs_are_pinned_to_current_release(doc: Path):
    """AGENTS.md invariant: never send agents to `main`. Allowlist: every repo URL must carry this release's tag."""
    text = doc.read_text(encoding="utf-8")
    ver = re.escape(f"v{_version()}")
    pinned = re.compile(rf"^(?:\.git)?@{ver}(?![\w.])|^/(?:blob|tree)/{ver}/")
    raw_pinned = re.compile(rf"^/{ver}/")
    urls = re.findall(r"(github\.com|raw\.githubusercontent\.com)/saphid/printlint([^\s\"'`)>]*)", text)
    if doc == SKILL_MD:
        assert urls, "SKILL.md should pin its install commands"
    for host, rest in urls:
        ok = raw_pinned.match(rest) if host.startswith("raw.") else pinned.match(rest)
        assert ok, f"{doc.name}: unpinned printlint URL {host}/saphid/printlint{rest} (must use v{_version()})"
    shapes = re.search(r"Shapes produced by printlint v(\d+\.\d+\.\d+)", text)
    if shapes:
        assert shapes.group(1) == _version(), f"{doc.name}: report reference says v{shapes.group(1)}"


def _cli_option_strings() -> set[str]:
    parser = build_parser()
    sub = next(a for a in parser._actions if a.__class__.__name__ == "_SubParsersAction")
    return {opt for sp in sub.choices.values() for action in sp._actions for opt in action.option_strings}  # type: ignore[attr-defined]


@pytest.mark.parametrize("doc", SKILL_DOCS, ids=lambda p: p.name)
def test_skill_prose_flags_exist_on_check(doc: Path):
    """Flags mentioned in backticked `printlint ...` spans or bare `--flag` spans must be real CLI options."""
    known = _cli_option_strings()
    # Drop fenced blocks first (their commands are parsed by argparse above); ``` would break backtick pairing.
    text = re.sub(r"^```.*?^```", "", doc.read_text(encoding="utf-8"), flags=re.S | re.M)
    spans = [s for s in re.findall(r"`([^`]+)`", text) if s.startswith(("printlint ", "--"))]
    flags = {f for span in spans for f in re.findall(r"(?<![\w-])(--[a-z][a-z0-9-]*)", span)}
    unknown = sorted(flags - known)
    assert not unknown, f"{doc.name}: flags not accepted by the printlint CLI: {unknown}"


def test_skill_printer_list_and_profile_values_match_profiles():
    text = SKILL_MD.read_text(encoding="utf-8")
    m = re.search(r"Built-in printers: (.+?)\. Run", text)
    assert m, "SKILL.md must list built-in printers"
    listed = re.findall(r"`([a-z0-9_]+)`", m.group(1))
    assert listed == list(PRINTER_PROFILES), f"printer list drifted: {listed} vs {list(PRINTER_PROFILES)}"
    defaults = check(FIXTURES / "blocky_owl").metrics["profile"]
    assert f"`{defaults['printer']}` (default)" in m.group(1), "the '(default)' marker must sit on the real default printer"
    assert f"(default `{defaults['material']}`)" in text, "the documented default material must match a real run"


def test_report_reference_keys_match_real_output():
    text = REPORT_MD.read_text(encoding="utf-8")
    rep = check(FIXTURES / "blocky_owl").to_dict()
    for key in rep:
        assert f'"{key}"' in text, f"report key {key} undocumented"
    for key in rep["findings"][0]:
        assert f'"{key}"' in text, f"finding key {key} undocumented"
    p005 = next(f for f in rep["findings"] if f["rule"] == "P005" and f.get("hint"))
    for key in p005["hint"]:
        assert f'"{key}"' in text, f"P005 hint key {key} undocumented"

    info = inspect_target(FIXTURES / "blocky_owl")
    top_doc = re.search(r"Mesh targets \(`kind: \"mesh\"`\): top-level (.+?)\. Each", text)
    assert top_doc, "report-format.md must list inspect top-level keys"
    for key in re.findall(r"`([a-z0-9_]+)`", top_doc.group(1)):
        assert key in info, f"documented inspect key {key} missing from real output"
    part = info["parts"][0]
    documented_part_keys = re.search(r"Each `parts\[\]` entry includes (.+?), and usually", text)
    assert documented_part_keys
    for key in re.findall(r"`([a-z0-9_]+)`", documented_part_keys.group(1)):
        assert key in part, f"documented part key {key} missing from real inspect output"
    for orient in part.get("suggested_orientations", [])[:1]:
        for key in orient:
            assert f'"{key}"' in text, f"orientation key {key} undocumented"

    # Every hint key in the per-rule table must be a literal emitted by the rules or G-code rule modules.
    rule_files = [ROOT / "printlint" / "rules.py", *sorted((ROOT / "printlint" / "gcode").glob("*.py"))]
    rules_src = "\n".join(f.read_text(encoding="utf-8") for f in rule_files)
    table = text.split("### `hint` keys by rule", 1)[1].split("## ", 1)[0]
    for line in table.splitlines():
        if line.startswith("| ") and not line.startswith(("| Rule", "|---")):
            for key in re.findall(r"`([a-z0-9_]+)`", line.split("|")[2]):
                assert f'"{key}"' in rules_src, f"hint key {key} is not emitted by printlint/rules.py or printlint/gcode/"


def test_skill_tier_labels_match_code():
    valid = set(TIER_LABELS.values())
    for doc in SKILL_DOCS:
        text = doc.read_text(encoding="utf-8")
        for label in re.findall(r"\bT[0-9]:[a-z]+", text):
            assert label in valid, f"{doc.name}: unknown tier label {label} (valid: {sorted(valid)})"
        for n, label in re.findall(r"`([123])`(?: =)? `?(T[123]:[a-z]+)`?", text):
            assert TIER_LABELS[int(n)] == label, f"{doc.name}: tier {n} is {TIER_LABELS[int(n)]}, not {label}"


def test_documented_exit_codes_match_cli_behaviour(capsys):
    owl = str(FIXTURES / "blocky_owl")
    assert main(["check", owl, "--advisory", "--supports", "--json"]) == 0
    assert main(["check", owl, "--json"]) == 1
    assert main(["check", owl, "--bed", "nonsense", "--json"]) == 2
    capsys.readouterr()

    # SKILL.md prose: tolerate rewording ("`0` = pass"), but each code must keep its meaning.
    skill = SKILL_MD.read_text(encoding="utf-8")
    for code, meaning in (("0", "pass"), ("1", "lint failure"), ("2", "bad arguments")):
        assert re.search(rf"`{code}`\W{{0,4}}{meaning}", skill), f"SKILL.md must say exit `{code}` means {meaning}"

    table = REPORT_MD.read_text(encoding="utf-8").split("## Exit codes (CLI)", 1)[1]
    assert set(re.findall(r"^\| `(\d+)` \|", table, re.M)) == {"0", "1", "2"}, "exit-code table drifted"


def test_skill_relative_links_resolve():
    text = SKILL_MD.read_text(encoding="utf-8")
    links = re.findall(r"\]\(([^)\s]+)\)", text)
    local = [link for link in links if "://" not in link and not link.startswith("#")]
    assert local, "expected at least one bundled reference file"
    for link in local:
        assert not link.startswith(("/", "..")), f"{link}: Hermes drops links outside the skill dir"
        assert (SKILL_DIR / link).is_file(), link


@pytest.mark.parametrize("doc", SKILL_DOCS, ids=lambda p: p.name)
def test_skill_commands_parse_with_real_cli(doc: Path):
    cmds = _printlint_commands(doc.read_text(encoding="utf-8"))
    if doc == SKILL_MD:
        subcommands = {shlex.split(c)[1] for c in cmds}
        assert {"check", "inspect", "render", "rules", "profiles"} <= subcommands, subcommands
    parser = build_parser()
    for cmd in cmds:
        argv = shlex.split(cmd, comments=True)[1:]
        try:
            ns = parser.parse_args(argv)
        except SystemExit as e:  # Only the standalone help command should exit during parsing.
            if argv == ["--help"] and e.code == 0:
                continue
            pytest.fail(f"{doc.name}: `{cmd}` does not parse with the printlint CLI (exit {e.code})")
        if getattr(ns, "printer", None):
            assert ns.printer in PRINTER_PROFILES, f"{doc.name}: unknown printer in `{cmd}`"
        if getattr(ns, "material", None):
            assert ns.material in MATERIAL_PROFILES, f"{doc.name}: unknown material in `{cmd}`"


@pytest.mark.parametrize("corrected", [False, True], ids=["defect", "control"])
@pytest.mark.parametrize(
    "part, brief, correction_mm, rule, limit",
    [
        ("pedestal", ROOT / "examples/briefs/speaker_pedestal.toml", 67, "S002", 220),
        ("plate", ROOT / "examples/briefs/vesa_adapter_plate.toml", 3, "head_recess", 2.5),
        ("rest", FIXTURES / "cad_skill/rest.toml", 72, "top_rest", 0.5),
    ],
    ids=["pedestal", "plate", "rest"],
)
def test_skill_cad_verification(tmp_path, monkeypatch, capsys, part, brief, correction_mm, rule, limit, corrected):
    """Replay the skill's last check against the recurring failures in docs/benchmarks.md."""
    monkeypatch.chdir(tmp_path)
    shutil.copyfile(brief, "brief.toml")
    shutil.copyfile(FIXTURES / "cad_skill/model.py", "model.py")
    manifest = {"parts": [{"file": "part.stl", "role": part}]}
    Path("submission.json").write_text(json.dumps(manifest), encoding="utf-8")
    params = {"part": part, "mm": correction_mm if corrected else 0}
    Path("parameters.json").write_text(json.dumps(params), encoding="utf-8")
    runpy.run_path("model.py", run_name="__main__")

    verification = SKILL_MD.read_text(encoding="utf-8").partition("\n## Verification\n")[2].partition("\n## ")[0]
    (command,) = _printlint_commands(verification)
    argv = shlex.split(command)[1:]
    assert argv[0] == "check"
    status = main(argv)
    report = json.loads(capsys.readouterr().out)
    assert status == (0 if corrected else 1)
    assert report["passed"] is corrected
    assert {key for key, ok in report["checks"].items() if not ok} == (set() if corrected else {rule})
    assert [(f["ok"], f["limit"]) for f in report["findings"] if f["rule"] == rule] == [(corrected, limit)]
    assert report["checks"]["M002"]
    settings = tomllib.loads(brief.read_text(encoding="utf-8"))
    for key in ("printer", "material"):
        if key in settings:
            assert report["metrics"]["profile"][key] == settings[key]


def test_skill_separates_pinned_release_tools_from_source_projects():
    # The published 0.7.0 inventory is fixed even though the source server reports the same version.
    released = {
        "printlint_check", "printlint_inspect", "printlint_render", "printlint_orient",
        "printlint_rules", "printlint_profiles", "printlint_feedback",
    }
    setup, _, projects = SKILL_MD.read_text(encoding="utf-8").partition("\n## Source-only projects\n")
    tool_name = re.compile(r"\bprintlint_\w+\b")
    assert set(tool_name.findall(setup)) == released
    assert set(tool_name.findall(projects.split("\n## ", 1)[0])) == {t["name"] for t in TOOLS} - released
    assert "`mcp_printlint_printlint_check`" in setup
    assert "`tools/list`" in setup
    commands = _printlint_commands(setup)
    assert "printlint --help" in commands
    assert not {"project", "handoff", "folio-return"} & {shlex.split(cmd)[1] for cmd in commands}


def test_skill_mcp_tool_names_and_options_match_server():
    text = SKILL_MD.read_text(encoding="utf-8")
    for tool in TOOLS:
        assert f"`{tool['name']}`" in text, tool["name"]

    m = re.search(r"takes the same options as JSON fields \(([^)]*)\)", text)
    assert m, "SKILL.md must list printlint_check MCP options"
    listed = set(re.findall(r"`([a-z_]+)`", m.group(1)))
    schema = next(t for t in TOOLS if t["name"] == "printlint_check")["inputSchema"]["properties"]
    assert listed == set(schema), f"skill-only: {listed - set(schema)}, server-only: {set(schema) - listed}"
