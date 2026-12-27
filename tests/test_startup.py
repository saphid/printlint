"""Agent discovery should work before loading any numerical libraries."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _stdlib_cli(*args: str, stdin: str = "") -> str:
    return subprocess.run(
        [sys.executable, "-S", "-m", "printlint", *args],
        cwd=ROOT, input=stdin, capture_output=True, check=True, encoding="utf-8", timeout=30,
    ).stdout


def test_cli_discovery_without_site_packages():
    assert _stdlib_cli("--version").startswith("printlint ")
    assert "p1s" in json.loads(_stdlib_cli("profiles", "--json"))["printers"]


def test_mcp_discovery_without_site_packages():
    messages = [
        {"id": 1, "method": "initialize"},
        {"id": 2, "method": "tools/list"},
        {"id": 3, "method": "tools/call", "params": {"name": "printlint_profiles", "arguments": {}}},
    ]
    stdin = "".join(json.dumps({"jsonrpc": "2.0", **msg}) + "\n" for msg in messages)
    lines = _stdlib_cli("mcp", stdin=stdin).splitlines()
    init, tools, profiles = map(json.loads, lines)
    assert init["result"]["serverInfo"]["name"] == "printlint"
    assert "printlint_check" in {tool["name"] for tool in tools["result"]["tools"]}
    payload = profiles["result"]["structuredContent"]
    assert "p1s" in payload["printers"]
    assert profiles["result"]["content"][0]["text"] == json.dumps(payload, separators=(",", ":"))
    assert lines[2] == json.dumps(profiles, separators=(",", ":"))


def test_rules_discovery_without_site_packages_matches_registered_checks():
    from printlint.probes import PROBES
    from printlint.rules import RULES, TIER_LABELS, describe_detailed

    cli = json.loads(_stdlib_cli("rules", "--json"))
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "printlint_rules", "arguments": {}}}
    result = json.loads(_stdlib_cli("mcp", stdin=json.dumps(request) + "\n"))["result"]
    mcp = result["structuredContent"]
    assert json.loads(result["content"][0]["text"]) == mcp
    assert cli["rules"] == mcp["rules"] == describe_detailed()
    assert [(r["id"], r["description"]) for r in cli["rules"] if r["scope"] != "gcode"] == [
        (name, fn.__doc__) for name, fn in RULES.items()
    ]
    assert mcp["probes"] == [
        {"id": name, "tier": 1, "tier_label": TIER_LABELS[1], "description": fn.__doc__} for name, fn in PROBES.items()
    ]
    assert cli["probes"] == [dict(probe, scope="probe") for probe in mcp["probes"]]
    assert [entry["id"] for entry in cli["extra"]] == ["M002"]


def test_public_exports_remain_discoverable():
    import printlint
    from printlint.check import check
    from printlint.gcode import GcodeAnalysis, check_gcode, parse_gcode
    from printlint.geometry import face_cap

    assert set(printlint.__all__) <= set(dir(printlint))
    assert printlint.check is check
    assert printlint.GcodeAnalysis is GcodeAnalysis
    assert printlint.check_gcode is check_gcode
    assert printlint.parse_gcode is parse_gcode
    assert printlint.face_cap is face_cap


def test_mcp_face_limit_applies_only_to_the_request_that_sets_it():
    from printlint.mcp_server import call_tool

    target = str(ROOT / "tests" / "fixtures" / "blocky_owl" / "blocky_primitive_owl.stl")
    limited = call_tool("printlint_check", {"target": target, "max_faces": 1})
    assert limited["checks"]["M001"] is False
    normal = call_tool("printlint_check", {"target": target})
    assert normal["checks"]["M001"] is True
