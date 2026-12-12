"""Sampled clearance for a binary STL cap resting on a tray rim."""

import json
import re

import pytest
import trimesh

from printlint import check, load_brief, load_submission
from printlint.cli import main
from printlint.mcp_server import handle_message
from printlint.probes import run_probes
from printlint.rules import Context
from printlint.spec import Brief, Instance, Part, Probe, Submission


def _tray(width, depth, height):
    outer = trimesh.creation.box([width, depth, height]).apply_translation([0, 0, height / 2])
    cavity = trimesh.creation.box([width - 4, depth - 4, height]).apply_translation([0, 0, height / 2 + 2])
    return outer.difference(cavity, engine="manifold")


def _assembly(root, gap, *, shift=0, yaw=0, extra=False, seated_min=0):
    _tray(84, 54, 27).export(root / "base.stl")
    _tray(88 + 2 * gap, 58 + 2 * max(gap, 0.3), 10).export(root / "lid.stl")
    instances = [
        {"file": "base.stl", "translate_mm": [shift, -shift, shift], "rotate_deg": [0, 0, yaw]},
        {"file": "lid.stl", "translate_mm": [shift, -shift, shift + 29], "rotate_deg": [180, 0, yaw]},
    ]
    if extra:
        trimesh.creation.box([10, 10, 10]).export(root / "remote.stl")
        instances.insert(0, {"file": "remote.stl", "translate_mm": [shift + 100_000, -shift, shift]})
    parts = [{"file": item["file"], "role": item["file"].removesuffix(".stl")} for item in instances]
    (root / "submission.json").write_text(json.dumps({"parts": parts, "assembly_instances": instances}))
    brief = root / "brief.toml"
    brief.write_text(f'''title = "Cap"
request = "Lift the cap off the tray"
archetype = "hybrid"
printer = "p1s"
material = "pla"
[[probes]]
type = "clearance"
role = "lid"
other_role = "base"
min_mm = {seated_min}
max_mm = {seated_min}
[[probes]]
type = "sweep_clearance"
role = "lid"
translate_mm = [0, 0, 10]
steps = 20
max_overlap_mm3 = 0
min_clearance_mm = 0.3
''')
    return brief


@pytest.mark.parametrize("gap", [0.2999, 0.3000, 0.3001])
@pytest.mark.parametrize("shift,yaw,extra", [(0, 0, False), (1_000_000, 0, True), (1_000_000, 31, True)])
def test_sampled_lift_uses_local_coordinates(tmp_path, gap, shift, yaw, extra):
    brief = _assembly(tmp_path, gap, shift=shift, yaw=yaw, extra=extra)
    sub = load_submission(tmp_path)
    meshes = {part.file: trimesh.load_mesh(tmp_path / part.file) for part in sub.parts}
    seated, lifted = run_probes(Context(load_brief(brief), sub, meshes))
    assert seated.ok and seated.value == pytest.approx(0, abs=1e-6)
    assert lifted.ok is (gap >= 0.3)
    assert lifted.limit == 0.3
    assert lifted.value == pytest.approx(gap, abs=5e-6)
    if gap == 0.3 and not yaw:
        assert lifted.value == 0.2999992370605469
        assert "roundoff" in lifted.message
    if not lifted.ok:
        assert "base" in lifted.message
        sample = re.search(r"t=([0-9.]+)", lifted.message)
        assert sample is not None
        lift = 10 * float(sample.group(1))
        assert 0.5 <= lift <= 8
        assert lifted.location == pytest.approx((shift, -shift, shift + (19 + lift + 27) / 2), abs=0.1)


def test_smaller_gap_within_roundoff_cannot_mask_a_failing_pair(tmp_path):
    meshes = {
        "slider.stl": trimesh.creation.box([10, 10, 10]),
        "tall.stl": trimesh.creation.box([10, 10, 400]),
        "short.stl": trimesh.creation.box([10, 10, 10]),
    }
    parts = tuple(Part(file, role=file.removesuffix(".stl")) for file in meshes)
    instances = (Instance("slider.stl"), Instance("tall.stl", (-10.299990, 0, 0)), Instance("short.stl", (10.299995, 0, 0)))
    sweep = Probe("sweep_clearance", "slider", {"translate_mm": [0, 0, 1], "min_clearance_mm": 0.3})
    brief = Brief("Slider", "Lift the slider", "hybrid", probes=(sweep,))
    finding, = run_probes(Context(brief, Submission(tmp_path, parts, 0, instances), meshes))
    assert not finding.ok and "short" in finding.message
    assert finding.value == pytest.approx(0.299995)


def _slide(tmp_path, shift, slider_end, rail_start, **params):
    meshes = {}
    for filename, left, right in [("slider.stl", -200, slider_end), ("rail.stl", rail_start, 100)]:
        path = tmp_path / filename
        trimesh.creation.box(bounds=[[left, 0, 0], [right, 100, 100]]).export(path)
        meshes[filename] = trimesh.load_mesh(path)
    parts = (Part("slider.stl", role="slider"), Part("rail.stl", role="rail"))
    instances = tuple(Instance(part.file, (shift, -shift, shift)) for part in parts)
    sweep = Probe("sweep_clearance", "slider", {"steps": 2, **params})
    brief = Brief("Slide", "Slide past a rail", "hybrid", probes=(sweep,))
    finding, = run_probes(Context(brief, Submission(tmp_path, parts, 0, instances), meshes))
    return finding, meshes


@pytest.mark.parametrize("shift", [0, 1_000_000])
@pytest.mark.parametrize("minimum", [0, 0.00001])
def test_parallel_slide_preserves_exact_face_contact(tmp_path, shift, minimum):
    finding, _ = _slide(tmp_path, shift, 0.4, 0.4, translate_mm=[0, 1, 0], min_clearance_mm=minimum, max_overlap_mm3=0)
    assert finding.ok is (minimum == 0)
    assert finding.value == 0 and finding.limit == minimum


@pytest.mark.parametrize("shift", [0, 1_000_000])
def test_slide_preserves_overlap_above_default_limit(tmp_path, shift):
    finding, meshes = _slide(tmp_path, shift, -0.6, 0.399949, translate_mm=[1, 0, 0])
    penetration = meshes["slider.stl"].bounds[1, 0] + 1 - meshes["rail.stl"].bounds[0, 0]
    assert not finding.ok and "collision" in finding.message
    assert finding.limit == 0.5
    assert finding.value == pytest.approx(penetration * 100 * 100, abs=1e-9)


def test_rest_contact_is_not_lateral_clearance(tmp_path):
    report = check(tmp_path, _assembly(tmp_path, 0.3, seated_min=0.3))
    assert report.by_check["A001"] and report.by_check["sweep_clearance"]
    assert not report.by_check["clearance"]


def test_interfering_cap_reports_overlap_not_a_gap(tmp_path):
    report = check(tmp_path, _assembly(tmp_path, -0.2))
    assert not report.by_check["A001"]
    lifted = next(item for item in report.findings if item.rule == "sweep_clearance")
    assert not lifted.ok and "collision" in lifted.message
    assert lifted.value == pytest.approx(2 * 0.2 * 54 * 7.5, abs=0.002)
    assert lifted.limit == 0


def test_short_gap_is_not_a_collision_in_cli_json_or_mcp(tmp_path, capsys):
    brief = _assembly(tmp_path, 0.2999)
    args = ["check", str(tmp_path), "--brief", str(brief), "--strict"]
    assert main([*args, "--details"]) == 1
    output = capsys.readouterr().out
    assert "collision" not in output and "hits" not in output
    assert output.count("0.2999") == 2
    assert main([*args, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    lifted = next(item for item in report["findings"] if item["rule"] == "sweep_clearance")
    assert 0.29989 < lifted["value"] < 0.29991 and lifted["limit"] == 0.3
    assert "0.2999" in lifted["plain"] and "0.2999" in lifted["message"]
    params = {"name": "printlint_check", "arguments": {"target": str(tmp_path), "brief": str(brief), "strict": True}}
    result = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})["result"]
    assert lifted in result["structuredContent"]["findings"]
    assert lifted in json.loads(result["content"][0]["text"])["findings"]
