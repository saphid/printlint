"""A002 reports proximity. Earlier fitted boxes retain their original strict report."""

import hashlib
import json

import pytest
import trimesh

from printlint import check
from printlint.design.box import EXAMPLE
from printlint.project import project
from printlint.project.inspection import inspect_design
from printlint.rules import RULE_CATALOG


def _tiles(root, last_x):
    trimesh.creation.box([10, 10, 10]).apply_translation([0, 0, 5]).export(root / "tile.stl")
    (root / "submission.json").write_text(json.dumps({
        "parts": [{"file": "tile.stl", "quantity": 3}],
        "assembly_instances": [{"file": "tile.stl", "translate_mm": [x, 0, 0]} for x in (0, 12, last_x)],
    }))
    report = check(root)
    return report, next(f for f in report.warnings if f.rule == "A002")


def test_chain_passes_with_end_tiles_15_mm_apart(tmp_path):
    report, finding = _tiles(tmp_path, 25)  # Neighbor gaps of 2 and exactly 3 mm.
    assert report.passed_strict and finding.ok
    assert (finding.value, finding.limit, finding.tier) == (2, 3, 3)
    assert "closest gap 2.00 mm, 0:tile.stl <-> 1:tile.stl" in finding.message
    for text in (finding.message, RULE_CATALOG["A002"].doc):
        assert "one group" in text and "neighbors" in text and "3 mm" in text
        assert "does not prove contact, attachment or retention" in text
        assert "engaged" not in text


def test_disconnected_tile_warns_and_fails_strict(tmp_path):
    report, finding = _tiles(tmp_path, 26)
    assert report.passed and not report.passed_strict and not finding.ok
    assert (finding.value, finding.limit, finding.tier) == (4, 3, 3)
    assert "2:tile.stl" in finding.message and "4.00 mm" in finding.message
    assert "3 mm" in finding.plain and "touch" not in finding.plain
    assert "assembly_instances" in finding.fix


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_editor_recognizes_the_exact_previous_a002_report(tmp_path, newline):
    root = tmp_path / "Box"
    project(str(root), request=EXAMPLE, printer="mk4")
    record = root / "project.json"
    state = json.loads(record.read_bytes())
    path = root / "design/check.json"
    report = json.loads(path.read_bytes())
    finding = next(f for f in report["findings"] if f["rule"] == "A002")

    def save_report():
        path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8", newline=newline)
        state["design"]["check.json"] = hashlib.sha256(path.read_bytes()).hexdigest()
        record.write_text(json.dumps(state))

    legacy = "all 2 instances engaged (closest gap 0.00 mm, 0:body.stl <-> 1:lid.stl)"
    finding["message"] = legacy
    save_report()
    original = path.read_bytes()
    assert inspect_design(root).summary["geometry_strict"]
    assert path.read_bytes() == original

    for field, value in (("message", legacy.replace("1:lid.stl", "1:body.stl")), ("value", 0.01)):
        finding["message"] = legacy
        finding[field] = value
        save_report()
        with pytest.raises(ValueError, match="check.json"):
            inspect_design(root)
