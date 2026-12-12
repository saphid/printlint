from __future__ import annotations

import json
from itertools import combinations
from pathlib import Path

import numpy as np
import pytest
import trimesh

from printlint import check
from printlint.geometry import aabb_distance, write_3mf_objects


def _box(size=(20, 20, 10), *, center_x=0, bottom=0):
    return trimesh.creation.box(size).apply_translation([center_x, 0, bottom + size[2] / 2])


def _declared(folder: Path, meshes: list[trimesh.Trimesh]) -> Path:
    trimesh.util.concatenate(meshes).export(folder / "plate.stl")
    (folder / "submission.json").write_text(json.dumps({"parts": [{"file": "plate.stl", "bodies": len(meshes)}]}))
    return folder


@pytest.mark.parametrize("options", [{}, {"mode": "advisory"}, {"supports": True}])
@pytest.mark.parametrize("gap", [0.0, 0.35, 0.55])
def test_tab_needs_physical_contact(tmp_path, gap, options):
    path = tmp_path / "side.3mf"
    tab = _box((8, 8, 5), center_x=14 + gap, bottom=4)
    write_3mf_objects(path, [("main", _box()), ("tab", tab)])
    report = check(path, **options)
    if gap == 0:
        assert report.passed_strict, report.to_dict()
        return
    assert not report.passed
    for rule in ("P003", "P004"):
        failures = [finding for finding in report.errors if finding.rule == rule and not finding.ok]
        assert len(failures) == 1
        failure = failures[0]
        assert failure.part == "side.3mf::tab" and failure.location is not None
        assert failure.location[0] == pytest.approx(14 + gap, abs=0.06)
        assert "4 mm above" in failure.plain
        assert "--seat" not in failure.fix and "object" in failure.fix
        if rule == "P003":
            assert failure.hint["translate_z_mm"] == -4


@pytest.mark.parametrize("gap", [0.0, 0.005, 0.35])
def test_contact_must_reach_the_bed_through_the_entire_chain(tmp_path, gap):
    path = tmp_path / "stack.3mf"
    top = _box((6, 6, 3), bottom=13 + gap)
    middle = _box((8, 8, 3), bottom=10 + gap)
    write_3mf_objects(path, [("top", top), ("middle", middle), ("base", _box())])
    report = check(path, supports=True, mode="advisory")
    for rule in ("P003", "P004"):
        assert report.by_check[rule] is (gap == 0)
        if gap:
            assert {finding.part for finding in report.errors if finding.rule == rule and not finding.ok} == {
                "stack.3mf::top", "stack.3mf::middle",
            }


def test_a_disconnected_shell_cannot_transfer_grounding(tmp_path):
    path = tmp_path / "split.3mf"
    upper = _box((8, 8, 3), bottom=10.35)
    split = trimesh.util.concatenate([_box(), upper])
    write_3mf_objects(path, [("split", split), ("cap", _box((6, 6, 3), bottom=13.35))])
    report = check(path)
    for rule in ("P003", "P004"):
        assert {finding.part for finding in report.errors if finding.rule == rule and not finding.ok} == {
            "split.3mf::split", "split.3mf::cap",
        }


@pytest.mark.parametrize("format_name", ["stl", "3mf"])
def test_declared_bodies_and_overlapping_bounds_do_not_prove_contact(tmp_path, format_name):
    base = _box((40, 6, 10))
    tab = _box((8, 6, 5), bottom=4).apply_translation([0, 6.35, 0])
    for mesh in (base, tab):
        mesh.apply_transform(trimesh.transformations.rotation_matrix(np.pi / 4, [0, 0, 1]))
    assert aabb_distance(base, tab) == 0
    if format_name == "stl":
        _declared(tmp_path, [base, tab])
    else:
        write_3mf_objects(tmp_path / "plate.3mf", [("main", base), ("tab", tab)])
        (tmp_path / "submission.json").write_text(json.dumps({"parts": [{"file": "plate.3mf", "bodies": 2}]}))
    report = check(tmp_path, mode="advisory", supports=True)
    for rule in ("P003", "P004"):
        failure = next(finding for finding in report.errors if finding.rule == rule and not finding.ok)
        assert failure.location[2] == 4 and "--seat" not in failure.fix
        if format_name == "3mf":
            assert failure.part == "plate.3mf::tab"


@pytest.mark.parametrize("options", [{}, {"mode": "advisory"}, {"supports": True}])
def test_wholly_raised_model_still_needs_seating(tmp_path, options):
    path = tmp_path / "raised.stl"
    _box(bottom=10).export(path)
    report = check(path, **options)
    failure = next(finding for finding in report.errors if finding.rule == "P003" and not finding.ok)
    assert failure.hint["translate_z_mm"] == -10 and "--seat" in failure.fix


@pytest.mark.parametrize("format_name", ["stl", "3mf"])
@pytest.mark.parametrize("gap", [0.005, 0.1, 0.199, 0.1999, 0.2, 0.4])
def test_clearance_boundary_and_applying_the_fix(tmp_path, format_name, gap):
    def export(separation):
        main = _box()
        tab = _box((8, 8, 5), center_x=14 + separation)
        if format_name == "stl":
            return _declared(tmp_path, [main, tab])
        path = tmp_path / "pair.3mf"
        write_3mf_objects(path, [("main", main), ("tab", tab)])
        return path

    report = check(export(gap), material="pla", mode="advisory")
    assert report.by_check["P009"] is (gap >= 0.2)
    if gap >= 0.2:
        assert report.passed_strict, report.to_dict()
        return
    assert not report.passed
    failure = next(finding for finding in report.errors if finding.rule == "P009" and not finding.ok)
    assert failure.hint["gap_mm"] == pytest.approx(gap, abs=1e-5)
    delta = failure.hint["widen_by_mm"]
    assert delta > 0 and f"by {delta:g} mm" in failure.fix
    assert f"{gap:g} mm" in failure.plain
    assert check(export(gap + delta), material="pla").passed_strict


@pytest.mark.parametrize("gap", [0.199, 0.2])
def test_clearance_tolerates_float32_roundoff_away_from_the_origin(tmp_path, gap):
    path = tmp_path / "translated.3mf"
    write_3mf_objects(path, [("main", _box(center_x=-250)), ("tab", _box((8, 8, 5), center_x=-236 + gap))])
    assert check(path, material="pla").by_check["P009"] is (gap == 0.2)


@pytest.mark.parametrize("count", [64, 65])
def test_body_limit_never_hides_a_close_pair(tmp_path, count):
    parts = [
        _box((5, 5, 5), center_x=5.1 if index == 1 else 7 * (index % 8)).apply_translation([0, 7 * (index // 8), 0])
        for index in range(count)
    ]
    report = check(_declared(tmp_path, parts), mode="advisory")
    assert report.by_check["P004"]
    failure = next(finding for finding in report.errors if finding.rule == "P009" and not finding.ok)
    if count == 64:
        assert failure.hint["gap_mm"] == pytest.approx(0.1, abs=1e-5)
    else:
        assert "incomplete" in failure.message and "64" in failure.message
        parts[-1].apply_translation([0, 0, 4])
        raised = check(_declared(tmp_path, parts))
        for rule in ("P003", "P004", "P009"):
            assert any(finding.rule == rule and not finding.ok and "incomplete" in finding.message for finding in raised.errors)


@pytest.mark.parametrize("last_x,candidates", [(100.5, 200), (98, 201)])
def test_pair_limit_only_trips_when_a_candidate_is_left_unchecked(tmp_path, last_x, candidates):
    slat = _box((100, 1.5, 3)).apply_transform(trimesh.transformations.rotation_matrix(np.pi / 4, [0, 0, 1]))
    slats = [slat.copy().apply_translation([offset, 0, 0]) for offset in [*range(0, 60, 3), last_x]]
    assert sum(aabb_distance(first, second) < 0.2 for first, second in combinations(slats, 2)) == candidates
    report = check(_declared(tmp_path, slats))
    assert report.by_check["P009"] is (candidates == 200)
    if candidates > 200:
        failures = [finding for finding in report.errors if finding.rule == "P009"]
        assert all(not finding.ok for finding in failures)
        assert "incomplete" in failures[0].message and "200" in failures[0].message


@pytest.mark.parametrize("thickness", [0.0005, 0.8, 4.0])
@pytest.mark.parametrize("mode", ["cad", "advisory"])
def test_wall_pass_requires_valid_measurements(tmp_path, thickness, mode):
    path = tmp_path / "sheet.stl"
    _box((50, 50, thickness)).export(path)
    report = check(path, mode=mode)
    wall = next(finding for finding in report.findings if finding.rule == "P006")
    assert wall.ok is (thickness == 4.0)
    assert wall.severity == ("warning" if mode == "advisory" else "error")
    if thickness == 0.0005:
        assert wall.value is None and "unmeasured" in wall.message and "0 valid" in wall.message
        assert "thinner" not in wall.plain and "CAD" in wall.fix
        assert report.passed is (mode == "advisory") and not report.passed_strict
    elif thickness == 0.8:
        assert wall.hint["min_thickness_mm"] == pytest.approx(0.8)
