"""A measured item, a fixed drawer and an independently checked export."""

from __future__ import annotations

import json
import math
import os
from dataclasses import replace

import manifold3d as md
import numpy as np
import pytest
import trimesh

from printlint import load_brief, load_submission
from printlint.design import organizer
from printlint.design.organizer import Organizer, generate, load_design, measure, solve
from printlint.design.organizer.__main__ import main
from printlint.geometry import manifold_to_trimesh, trimesh_to_manifold

TRAY = Organizer(item_mm=(36, 26, 12), quantity=6, clearance_mm=0.5, envelope_mm=(120, 90, 16))
ARGS = "--item-mm 36 26 12 --quantity 6 --clearance-mm 0.5 --envelope-mm 120 90 16".split()


def test_reflow_in_a_fixed_drawer():
    first = solve(TRAY)
    assert (first.columns, first.rows, first.rotation_deg) == (2, 3, 0)
    assert first.pocket_mm == (37, 27, 12)
    assert first.outer_mm == (80, 89, 14)
    assert first.centers_mm == (
        (20.5, 15.5), (59.5, 15.5), (20.5, 44.5), (59.5, 44.5), (20.5, 73.5), (59.5, 73.5)
    )
    edited = solve(replace(TRAY, quantity=8))
    assert (edited.columns, edited.rows, edited.rotation_deg) == (4, 2, 90)
    assert edited.pocket_mm == (27, 37, 12)
    assert edited.outer_mm == (118, 80, 14)
    assert solve(TRAY) == first


@pytest.fixture(scope="module")
def original(tmp_path_factory):
    first = tmp_path_factory.mktemp("tray") / "six"
    assert main([*ARGS, "-o", str(first)]) == 0
    return first


def _solid(path):
    mesh = trimesh.load_mesh(path)
    assert mesh.is_volume and mesh.body_count == 1 and mesh.bounds[0, 2] == 0
    solid, ok, reason = trimesh_to_manifold(mesh)
    assert ok, reason
    return solid


def test_solid_gauges_through_every_exported_well(original):
    # Intersect independent solid gauges with the STL. No stored centers or section measurements.
    solid = _solid(original / "tray.stl")
    assert solid.bounding_box() == pytest.approx((0, 0, 0, 80, 89, 14))
    for x in (20.5, 59.5):
        for y in (15.5, 44.5, 73.5):
            passage = md.Manifold.cube((37, 27, 14)).translate((x - 18.5, y - 13.5, 2))
            assert (solid ^ passage).volume() == pytest.approx(0, abs=1e-6)
            for shift in ((0, 0, -0.05), (-0.05, 0, 0), (0.05, 0, 0), (0, -0.05, 0), (0, 0.05, 0)):
                assert (solid ^ passage.translate(shift)).volume() > 1
            push = md.Manifold.cylinder(4, 6.99, -1, 64).translate((x, y, -1))
            oversized = md.Manifold.cylinder(4, 7.1, -1, 64).translate((x, y, -1))
            assert (solid ^ push).volume() == pytest.approx(0, abs=1e-6)
            assert (solid ^ oversized).volume() > 1


def test_revise_only_quantity_and_preserve_first(original, tmp_path, capsys):
    snapshot = {p.name: p.read_bytes() for p in original.iterdir()}
    source = original / "design.json"
    assert load_design(source) == TRAY
    second = tmp_path / "eight"
    assert main(["--from", str(source), "--quantity", "8", "-o", str(second)]) == 0
    text = capsys.readouterr().out
    assert "90 degrees" in text and "0.5 mm per side" in text and "118 x 80 x 14 mm" in text
    updated = replace(TRAY, quantity=8)
    assert load_design(second / "design.json") == updated
    assert json.loads((second / "design.json").read_text()) == json.loads(snapshot["design.json"]) | {"quantity": 8}
    assert snapshot["tray.stl"] != (second / "tray.stl").read_bytes()
    assert _solid(second / "tray.stl").bounding_box() == pytest.approx((0, 0, 0, 118, 80, 14))
    assert [(p.file, p.role, p.bodies, p.quantity) for p in load_submission(second).parts] == [("tray.stl", "tray", 1, 1)]
    assert load_brief(second / "brief.toml").probes[1].params["min_size_mm"] == [27, 37, 12]
    assert (second / "preview.png").read_bytes().startswith(b"\x89PNG")
    report = json.loads((second / "check.json").read_text())
    assert report["passed"] and report["checks"]["cavity"] and report["checks"]["dims"]
    result = report["metrics"]["organizer"]
    assert result["layout"]["pitch_mm"] == [29, 39]
    assert result["measured"]["min_wall_mm"] == pytest.approx(2)
    assert len(result["measured"]["wells"]) == 8
    for well in result["measured"]["wells"]:
        assert well["usable_mm"] == pytest.approx([27, 37, 12])
        assert well["side_gaps_mm"] == pytest.approx([0.5] * 4)
        assert well["push_diameter_mm"] == pytest.approx(14, abs=1e-4)
        assert well["min_bearing_mm"] == pytest.approx(5.5)
        assert well["support_mm2"] > 780
    with pytest.raises(FileExistsError):
        generate(updated, original)
    with pytest.raises(ValueError, match="outside"):
        generate(updated, original / "nested")
    assert snapshot == {p.name: p.read_bytes() for p in original.iterdir()}


def test_partial_row_and_decimal_limits(tmp_path):
    data = TRAY.to_dict() | dict(item_mm=[36.125, 26.875, 12.625], quantity=5, clearance_mm=0.25,
                                envelope_mm=[78.05, 88.525, 14.225], wall_mm=1.6, push_mm=9)
    design = Organizer.from_dict(data)
    output = tmp_path / "five"
    report = generate(design, output)
    assert report.passed_strict
    mesh = trimesh.load_mesh(output / "tray.stl")
    np.testing.assert_allclose(mesh.extents, design.envelope_mm, atol=1e-5)
    missing_corner = 38.225 * 28.975 * 14.225
    opening_area = 24 * 4.5**2 * math.tan(math.pi / 24)
    cuts = 5 * (36.625 * 27.375 * 12.625 + opening_area * 1.6)
    assert mesh.volume == pytest.approx(math.prod(design.envelope_mm) - missing_corner - cuts, rel=2e-6)
    assert len(measure(design, output / "tray.stl")["wells"]) == 5
    with pytest.raises(ValueError, match="at most 4"):
        solve(replace(design, envelope_mm=(78.049, 88.525, 14.225)))


@pytest.mark.parametrize(("size", "start", "reason"), [
    ((16, 16, 2), (51.5, 65.5, 0), "push openings"),  # seal one underside port
    ((3, 3, 12), (40, 68, 2), "Well 6"),  # intrusion away from the centerline
    ((6, 6, 1), (40, 68, 10), "vertical access"),  # a shelf above the mid-plane
])
def test_obstructed_last_well_rejected_even_with_five_good_wells(original, tmp_path, size, start, reason):
    changed = _solid(original / "tray.stl") + md.Manifold.cube(size).translate(start)
    path = tmp_path / "obstructed.stl"
    manifold_to_trimesh(changed).export(path)
    assert _solid(path).bounding_box() == pytest.approx((0, 0, 0, 80, 89, 14))
    with pytest.raises(ValueError, match=reason):
        measure(TRAY, path)


@pytest.mark.parametrize(("size", "start", "reason"), [
    ((2, 3, 12), (-0.1, 10, 2), "wall"),
    ((2, 7, 3), (20, 21, -1), "support"),
])
def test_full_size_well_still_needs_wall_and_seat_material(original, tmp_path, size, start, reason):
    cut = _solid(original / "tray.stl") - md.Manifold.cube(size).translate(start)
    path = tmp_path / "cut.stl"
    manifold_to_trimesh(cut).export(path)
    with pytest.raises(ValueError, match=reason):
        measure(TRAY, path)


def test_infeasible_revision_stops_before_export(tmp_path, capsys):
    source = tmp_path / "saved.json"
    source.write_text(json.dumps(TRAY.to_dict()))
    with pytest.raises(SystemExit, match="2"):
        main(["--from", str(source), "--quantity", "10", "-o", str(tmp_path / "failed")])
    assert "at most 9" in capsys.readouterr().err
    assert list(tmp_path.iterdir()) == [source]


def test_strict_failure_keeps_report_outside_original(tmp_path, capsys):
    first = tmp_path / "first"
    first.mkdir()
    (first / "submission.json").write_text("{}")
    (first / "design.json").write_text(json.dumps(TRAY.to_dict()))
    output = first / "unused" / ".." / ".." / "tall"
    assert main([
        "--from", str(first / "design.json"), "--item-mm", "20", "20", "155", "--quantity", "1",
        "--envelope-mm", "40", "40", "160", "-o", str(output),
    ]) == 1
    assert "P003" in capsys.readouterr().out
    assert not json.loads((tmp_path / "tall/check.json").read_text())["passed"]
    assert not (first / "unused").exists()


def test_empty_directory_claimed_during_export_is_untouched(tmp_path, monkeypatch):
    destination = tmp_path / "new"
    reserved = []
    render = organizer.render

    def reserve_during_render(*args):
        render(*args)
        destination.mkdir()
        reserved.append(destination.stat())

    monkeypatch.setattr(organizer, "render", reserve_during_render)
    with pytest.raises(FileExistsError, match="already exists"):
        generate(TRAY, destination)
    assert os.path.samestat(reserved[0], destination.stat())
    assert not list(destination.iterdir())


@pytest.mark.parametrize(("edit", "reason"), [
    ({"envelope_mm": (120, 90, 13.9)}, "14 mm in Z"),
    ({"push_mm": 23}, "support"),
    ({"item_mm": (200, 200, 12), "quantity": 1, "envelope_mm": (210, 210, 16), "printer": "a1mini"}, "a1mini bed"),
])
def test_explain_which_constraint_fails(tmp_path, edit, reason):
    with pytest.raises(ValueError, match=reason):
        generate(replace(TRAY, **edit), tmp_path / "bad")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("edit", [
    {"version": True}, {"schema": "printlint.box"}, {"units": "in"}, {"material": "petg"},
    {"quantity": 6.5}, {"quantity": True}, {"quantity": 0}, {"quantity": 33}, {"printer": "unknown"},
    {"item_mm": [1, True, 2]}, {"item_mm": [1, 2]}, {"item_mm": "36 x 26 x 12 mm"},
    {"envelope_mm": [100, 80, float("inf")]}, {"clearance_mm": 0.19}, {"clearance_mm": float("nan")},
    {"push_mm": -1}, {"wall_mm": 0.8}, {"wall_mm": 2.0001}, {"wall_mm": "2"}, {"rebuild_cmd": ["ignored"]},
])
def test_invalid_inputs(edit):
    with pytest.raises(ValueError):
        Organizer.from_dict(TRAY.to_dict() | edit)


@pytest.mark.parametrize("raw", [b"[]", b"{", b"[" * 2000 + b"]" * 2000, b" " * 16385, b'{"quantity":6,"quantity":7}'])
def test_reject_malformed_or_oversize_design(tmp_path, raw):
    source = tmp_path / "bad.json"
    source.write_bytes(raw)
    with pytest.raises(ValueError):
        load_design(source)


@pytest.mark.parametrize("args", [ARGS[:-4], ARGS + ["--quantity", "4"], ARGS + ["cm"], ["--item", "36", "26", "12"]])
def test_no_guessed_or_conflicting_arguments(tmp_path, args):
    with pytest.raises(SystemExit, match="2"):
        main([*args, "-o", str(tmp_path / "out")])
    assert not list(tmp_path.iterdir())
