from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
import trimesh
from PIL import Image

from printlint import load_brief, load_submission
from printlint.design import generate, load_design, parse_request
from printlint.design.__main__ import main

REQUEST = "a box with a lid, inside 80 x 50 x 25 mm"


def test_box_from_request(tmp_path, capsys):
    project = tmp_path / "first"
    status = main([REQUEST, "--printer", "mk4", "-o", str(project)])
    output = capsys.readouterr().out
    assert "80 x 50 x 25" in output and "0.3" in output and "mk4" in output
    assert load_design(project / "design.json") == parse_request(REQUEST, printer="mk4")
    submission = load_submission(project)
    assert [(part.file, part.role, part.quantity, part.bodies) for part in submission.parts] == [
        ("body.stl", "base", 1, 1), ("lid.stl", "lid", 1, 1)
    ]
    base, lid = [trimesh.load_mesh(project / part.file) for part in submission.parts]
    assert all(mesh.is_volume and mesh.bounds[0, 2] == 0 for mesh in (base, lid))
    np.testing.assert_allclose(base.extents, [84, 54, 27])
    np.testing.assert_allclose(lid.extents, [88.6, 58.6, 10])
    assert base.volume == pytest.approx(84 * 54 * 27 - 80 * 50 * 25)
    assert lid.volume == pytest.approx(88.6 * 58.6 * 10 - 84.6 * 54.6 * 8)
    assert submission.instances[1].rotate_deg == (180, 0, 0)
    assert submission.instances[1].translate_mm == (0, 0, 29)
    brief = load_brief(project / "brief.toml")
    assert brief.probes[-1].params["min_clearance_mm"] == 0.3
    report = json.loads((project / "check.json").read_text())
    assert status == (0 if report["passed"] else 1)
    assert {item["rule"] for item in report["findings"] if not item["ok"]} <= {"sweep_clearance"}
    assert all(report["checks"][rule] for rule in ("cavity", "clearance", "A001", "P002"))
    if status:
        assert "sweep_clearance" in output
    assert report["metrics"]["lateral_gap_mm"] == pytest.approx(0.3, abs=1e-6)
    assert len(json.loads((project / "inspect.json").read_text())["parts"]) == 2
    with Image.open(project / "preview.png") as image:
        image.verify()
    assert "rim" in (project / "assembly.md").read_text()


def _snapshot(project: Path) -> dict[str, bytes]:
    return {item.name: item.read_bytes() for item in project.iterdir()}


def test_regenerate_preserves_original(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    design = parse_request("Box with lid, internal 70.5 × 40 × 15 mm")
    generate(design, first)
    original = _snapshot(first)
    edited = json.loads(original["design.json"])
    edited["inside_mm"][0] = 93.5
    edited.update(wall_mm=3, clearance_mm=0.5, engagement_mm=6)
    source = tmp_path / "edit.json"
    source.write_text(json.dumps(edited))
    assert main(["--from", str(source), "-o", str(second)]) == 0
    assert _snapshot(first) == original
    for name, size in [("body.stl", [99.5, 46, 18]), ("lid.stl", [106.5, 53, 9])]:
        assert original[name] != (second / name).read_bytes()
        np.testing.assert_allclose(trimesh.load_mesh(second / name).extents, size)
    assert load_submission(second).instances[1].translate_mm == (0, 0, 21)
    with pytest.raises(FileExistsError):
        generate(design, first)
    assert _snapshot(first) == original


@pytest.mark.parametrize("request_text", [
    "a box with a lid, 80 x 50 x 25 mm", "a box with a lid, outside 80 x 50 x 25 mm",
    "box with lid inside 80x50", "box with lid inside 80x50x25 cm", "a gear, inside 80 x 50 x 25 mm",
    REQUEST + " and hinges", REQUEST + " or 50 x 30 x 10 mm", REQUEST + "; touch BAD",
    "box with lid inside 80x0x25 mm", "box with lid inside 80x50x2 mm",
])
def test_rejects_ambiguous_or_impossible_requests(tmp_path, capsys, request_text):
    out = tmp_path / "out"
    with pytest.raises(SystemExit, match="2"):
        main([request_text, "-o", str(out)])
    assert "error:" in capsys.readouterr().err
    assert not out.exists()


@pytest.mark.parametrize("edit", [
    {"schema": "unknown"}, {"version": True}, {"units": "in"}, {"unknown": 1}, {"printer": "fake"},
    {"wall_mm": 0.1}, {"inside_mm": [1, 2]}, {"inside_mm": [True, 20, 30]}, {"clearance_mm": -1},
    {"wall_mm": "2"}, {"engagement_mm": float("nan")}, {"clearance_mm": float("inf")},
])
def test_rejects_invalid_edits(tmp_path, edit):
    source = tmp_path / "design.json"
    fields = dict(schema="printlint.box", version=1, units="mm", printer="p1s", inside_mm=[80, 50, 25],
                  wall_mm=2, clearance_mm=0.3, engagement_mm=8)
    source.write_text(json.dumps(fields | edit))
    with pytest.raises(ValueError):
        load_design(source)


def test_rejects_when_only_cap_exceeds_bed(tmp_path):
    design = parse_request("box with lid inside 174x174x20 mm", printer="mk4")
    with pytest.raises(ValueError, match="lid.stl.*a1mini"):
        generate(replace(design, printer="a1mini"), tmp_path / "large")
    assert not (tmp_path / "large").exists()


@pytest.mark.parametrize("data", [b"[]", b"{", b"[" * 2000 + b"]" * 2000, b" " * 16385, b'{"version":1,"version":1}'])
def test_malformed_design_is_a_user_error(tmp_path, data):
    source = tmp_path / "invalid.json"
    source.write_bytes(data)
    with pytest.raises(ValueError):
        load_design(source)


def test_shallow_box_needs_shorter_skirt(tmp_path, capsys):
    project = tmp_path / "shallow"
    args = ["box with lid inside 40x30x3 mm", "-o", str(project)]
    with pytest.raises(SystemExit, match="2"):
        main(args)
    assert "--engagement" in capsys.readouterr().err
    main([*args, "--engagement", "2", "--wall", "1.5", "--clearance", "0.4"])
    box = load_design(project / "design.json")
    assert (box.engagement_mm, box.wall_mm, box.clearance_mm) == (2, 1.5, 0.4)
    np.testing.assert_allclose(trimesh.load_mesh(project / "lid.stl").extents, [46.8, 36.8, 3.5])
