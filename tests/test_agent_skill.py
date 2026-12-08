"""Drift checks for the Agent Skills / Hermes skill in skills/printlint/."""

from __future__ import annotations

import re
import shlex
import tomllib
from pathlib import Path

import pytest

from printlint.cli import build_parser
from printlint.mcp_server import TOOLS

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "skills" / "printlint"
SKILL_MD = SKILL_DIR / "SKILL.md"
SKILL_DOCS = [SKILL_MD, *sorted((SKILL_DIR / "references").glob("*.md"))]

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

    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert metadata.get("version") == version, "bump skill metadata.version with each release"
    pins = set(re.findall(r"github\.com/saphid/printlint@(v[0-9][^\s\"'`]*)", body))
    assert pins == {f"v{version}"}, f"install pins {pins} must match v{version}"

    assert len(body.splitlines()) < 500, "keep SKILL.md under 500 lines (spec guidance)"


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
            parser.parse_args(argv)
        except SystemExit as e:  # argparse exits on unknown flags or bad choices
            pytest.fail(f"{doc.name}: `{cmd}` does not parse with the printlint CLI (exit {e.code})")


def test_skill_mcp_tool_names_and_options_match_server():
    text = SKILL_MD.read_text(encoding="utf-8")
    for tool in TOOLS:
        assert f"`{tool['name']}`" in text, tool["name"]

    m = re.search(r"takes the same options as JSON fields \(([^)]*)\)", text)
    assert m, "SKILL.md must list printlint_check MCP options"
    listed = set(re.findall(r"`([a-z_]+)`", m.group(1)))
    schema = next(t for t in TOOLS if t["name"] == "printlint_check")["inputSchema"]["properties"]
    assert listed == set(schema), f"skill-only: {listed - set(schema)}, server-only: {set(schema) - listed}"
