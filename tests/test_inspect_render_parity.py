from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import trimesh

from printlint.cli import main
from printlint.mcp_server import TOOLS, handle_message


def _mcp(name: str, target: Path, **options: Any) -> dict[str, Any]:
    params = {"name": f"printlint_{name}", "arguments": {"target": str(target), **options}}
    response = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
    assert response is not None
    return response["result"]


def _box(path: Path, *, bottom: float = 0, height: float = 10) -> None:
    trimesh.creation.box((20, 20, height)).apply_translation((0, 0, bottom + height / 2)).export(path)


def test_inspect_unreadable_mesh_is_not_a_zero_mass_success(tmp_path, capsys):
    bad = tmp_path / "bad.stl"
    bad.write_bytes(b"not a mesh")
    assert main(["inspect", str(bad)]) == 1
    output = capsys.readouterr()
    assert "Total:" not in output.out
    assert "could not load bad.stl" in output.err
    result = _mcp("inspect", bad)
    assert result["isError"] is True
    assert "bad.stl" in json.loads(result["content"][0]["text"])["error"]


def test_partial_inspection_keeps_readable_parts_and_reports_missing_files(tmp_path, capsys):
    _box(tmp_path / "valid.stl")
    manifest = {"parts": [{"file": "valid.stl"}, {"file": "missing.stl"}]}
    (tmp_path / "submission.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert main(["inspect", str(tmp_path), "--json"]) == 1
    output = capsys.readouterr()
    info = json.loads(output.out)
    assert [part["file"] for part in info["parts"]] == ["valid.stl"]
    assert "missing.stl" in info["load_errors"] and "missing.stl" in output.err
    assert _mcp("inspect", tmp_path)["isError"] is True


@pytest.mark.parametrize(("bottom", "position"), [(10, "10 mm above the bed"), (-2, "2 mm below the bed"), (0, "Z=0 mm")])
def test_inspect_reports_current_and_seated_contact(tmp_path, capsys, bottom, position):
    target = tmp_path / "box.stl"
    _box(target, bottom=bottom)
    assert main(["inspect", str(target)]) == 0
    text = capsys.readouterr().out
    assert position in text
    if bottom:
        assert "bed contact 0.0 mm^2 (0%), if seated 400.0 mm^2 (100%)" in text
    assert main(["inspect", str(target), "--json"]) == 0
    part = json.loads(capsys.readouterr().out)["parts"][0]
    result = _mcp("inspect", target)
    assert result["isError"] is False
    assert result["structuredContent"]["parts"][0] == part
    assert part["z_min_mm"] == bottom
    assert part["on_bed"] is (bottom == 0)
    assert part["bed_contact_mm2"] == (0 if bottom else 400)
    assert part["bed_contact_ratio"] == (0 if bottom else 1)
    assert part["seated_bed_contact_mm2"] == 400
    assert part["seated_bed_contact_ratio"] == 1


@pytest.mark.parametrize("custom,bed", [("", "180 x 180 x 180"), ("bed_mm=[170,165,155]\nbed_margin_mm=5", "160 x 155 x 150")])
def test_bed_errors_identify_the_model_not_its_nickname(tmp_path, capsys, custom, bed):
    target = tmp_path / "panel.stl"
    trimesh.creation.box((200, 200, 10)).apply_translation((0, 0, 5)).export(target)
    profile = tmp_path / "machine.toml"
    profile.write_text(f'[printer]\nbase="a1mini"\nname="p1s"\n{custom}\n')
    for tool, code in [("check", 1), ("orient", 2)]:
        assert main([tool, str(target), "--profile", str(profile)]) == code
        captured = capsys.readouterr()
        result = _mcp(tool, target, profile=str(profile))
        if tool == "check":
            message = next(line for line in captured.out.splitlines() if "P002" in line)
            finding = next(row for row in result["structuredContent"]["findings"] if row["rule"] == "P002")
            assert finding["plain"] in message
        else:
            message = captured.err
            assert result["isError"] and json.loads(result["content"][0]["text"])["error"] in message
        assert "a1mini (profile nickname: 'p1s')" in message and bed in message
        assert main([tool, str(target), "--printer", "p1s"]) == 0
        capsys.readouterr()
        assert not _mcp(tool, target, printer="p1s")["isError"]


def test_render_schema_offers_all_finding_settings():
    inputs = {tool["name"]: tool["inputSchema"]["properties"] for tool in TOOLS}
    assert inputs["printlint_check"].keys() - inputs["printlint_render"].keys() == {"strict"}


def test_thin_wall_live_and_saved_annotations_match_on_cli_and_mcp(tmp_path, capsys):
    target = tmp_path / "thin.stl"
    _box(target, height=1.2)
    saved = tmp_path / "report.json"
    assert main(["check", str(target), "--nozzle", "0.8", "--json"]) == 1
    saved.write_text(capsys.readouterr().out, encoding="utf-8")
    report = json.loads(saved.read_text(encoding="utf-8"))
    assert [finding["rule"] for finding in report["findings"] if not finding["ok"]] == ["P006"]
    assert _mcp("check", target)["structuredContent"]["passed"] is True
    images = []
    for label, cli_options, mcp_options in [
        ("saved", ["--annotate", str(saved)], {"annotate": str(saved)}),
        ("live", ["--from-check", "--nozzle", "0.8"], {"from_check": True, "nozzle_mm": 0.8}),
    ]:
        output = tmp_path / f"cli-{label}.png"
        assert main(["render", str(target), *cli_options, "-o", str(output)]) == 0
        captured = capsys.readouterr()
        assert captured.out.strip() == str(output) and "Markers: 1" in captured.err
        images.append(output.read_bytes())
        output = tmp_path / f"mcp-{label}.png"
        result = _mcp("render", target, out=str(output), **mcp_options)
        assert result["isError"] is False
        assert json.loads(result["content"][0]["text"])["markers"] == 1
        images.append(output.read_bytes())
    assert len(set(images)) == 1


def test_render_uses_brief_and_distinguishes_unlocated_failure_from_pass(tmp_path, capsys):
    target = tmp_path / "thin.stl"
    _box(target, height=1.2)
    brief = tmp_path / "brief.toml"
    brief.write_text('title="Panel"\narchetype="structural"\nrequest="Panel"\nmin_wall_mm=1.6\n', encoding="utf-8")
    output = tmp_path / "issues.png"
    render = ["render", str(target), "--from-check", "-o", str(output)]
    assert main([*render, "--brief", str(brief), "--layer-height", "0.25"]) == 0
    assert "Markers: 1" in capsys.readouterr().err
    result = _mcp("render", target, out=str(output), from_check=True, brief=str(brief), layer_height_mm=0.25)
    assert json.loads(result["content"][0]["text"])["markers"] == 1
    assert _mcp("check", target, bed="10x10x10")["structuredContent"]["passed"] is False
    assert main([*render, "--bed", "10x10x10"]) == 0
    assert "no located findings" in capsys.readouterr().err
    assert main([*render, "--bed", "invalid"]) == 2
    assert _mcp("render", target, out=str(output), from_check=True, bed="invalid")["isError"] is True
