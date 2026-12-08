"""Tests for optional STEP (.step/.stp) B-rep CAD support via build123d."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from PIL import Image

from printlint import check, inspect_target
from printlint.geometry import load_mesh_objects_strict, load_step_objects_strict, trimesh_to_manifold
from printlint.profiles import resolve_profile
from printlint.render import render
from printlint.slicer import slice_stl
from printlint.spec import is_mesh_path


def test_is_mesh_path_accepts_step_and_stp():
    assert is_mesh_path(Path("bracket.step"))
    assert is_mesh_path(Path("bracket.STEP"))
    assert is_mesh_path(Path("bracket.stp"))
    assert is_mesh_path(Path("bracket.STP"))


def test_step_missing_cad_extra_gives_clean_m001_and_value_error(tmp_path, monkeypatch):
    """Works even without build123d installed: missing [cad] extra fails cleanly with install guidance."""
    step_file = tmp_path / "part.step"
    step_file.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="utf-8")

    monkeypatch.setitem(sys.modules, "build123d", None)

    with pytest.raises(ValueError, match=r"printlint\[cad\]"):
        load_mesh_objects_strict(step_file)

    rep = check(step_file)
    assert not rep.passed
    m001 = [f for f in rep.findings if f.rule == "M001" and not f.ok]
    assert len(m001) == 1
    assert "printlint[cad]" in m001[0].message


def test_step_byte_cap_enforced_before_importing_build123d(tmp_path, monkeypatch):
    """MAX_MESH_BYTES cap must reject oversized STEP files before loading or importing build123d."""
    step_file = tmp_path / "huge.step"
    step_file.write_bytes(b"A" * 2048)

    monkeypatch.setattr("printlint.geometry.MAX_MESH_BYTES", 1024)
    monkeypatch.setitem(sys.modules, "build123d", None)

    with pytest.raises(ValueError, match="cap"):
        load_step_objects_strict(step_file)


def test_step_single_solid_box_cylinder_lbracket_and_pipeline(tmp_path):
    build123d = pytest.importorskip("build123d")

    # 1. Single-solid box seated on Z=0
    box = build123d.Solid.make_box(40.0, 30.0, 15.0)
    box.label = "mount_block"
    box_step = tmp_path / "box.step"
    build123d.export_step(box, str(box_step))

    objs = load_mesh_objects_strict(box_step)
    assert len(objs) == 1
    name, mesh = objs[0]
    assert name == "mount_block"
    assert mesh.is_watertight
    assert mesh.is_winding_consistent
    assert float(mesh.volume) == pytest.approx(40.0 * 30.0 * 15.0, rel=1e-3)
    m, wt, status = trimesh_to_manifold(mesh)
    assert m is not None and wt and status == "ok"

    # Full check() passes P001-P007
    rep = check(box_step)
    assert rep.passed
    for rid in ("P001", "P002", "P003", "P004", "P005", "P006", "P007"):
        assert rep.by_check[rid] is True, f"{rid} failed on valid STEP box: {rep.findings}"

    # inspect_target() returns exact dims and suggested_orientations
    info = inspect_target(box_step)
    assert info["kind"] == "mesh"
    assert len(info["parts"]) == 1
    part = info["parts"][0]
    assert part["extents_mm"] == [40.0, 30.0, 15.0]
    assert part["objects"] == ["mount_block"]
    assert isinstance(part["suggested_orientations"], list) and len(part["suggested_orientations"]) == 3

    # render() produces a valid PNG
    out_png = tmp_path / "box_preview.png"
    rendered = render(box_step, out_png)
    assert Path(rendered).is_file()
    with Image.open(rendered) as img:
        assert img.width > 100 and img.height > 100

    # 2. Verify .stp extension, cylinder, and L-bracket all tessellate with outward normals & valid manifold
    cyl = build123d.Solid.make_cylinder(10.0, 20.0)
    cyl_stp = tmp_path / "cyl.stp"
    build123d.export_step(cyl, str(cyl_stp))
    cyl_objs = load_mesh_objects_strict(cyl_stp)
    assert len(cyl_objs) == 1
    assert cyl_objs[0][0] == "cyl"  # generic OCCT 'SOLID' label falls back to stem
    cyl_mesh = cyl_objs[0][1]
    assert cyl_mesh.is_watertight and cyl_mesh.is_winding_consistent and float(cyl_mesh.volume) > 0.0
    assert check(cyl_stp).passed

    upright = build123d.Solid.make_box(6.0, 30.0, 30.0)
    base_arm = build123d.Solid.make_box(26.0, 30.0, 6.0)
    lbracket = upright.fuse(base_arm)
    lb_step = tmp_path / "lbracket.step"
    build123d.export_step(lbracket, str(lb_step))
    lb_objs = load_mesh_objects_strict(lb_step)
    assert len(lb_objs) == 1
    lb_mesh = lb_objs[0][1]
    assert lb_mesh.is_watertight and lb_mesh.is_winding_consistent and float(lb_mesh.volume) > 0.0
    assert check(lb_step).passed


def test_step_multi_solid_touching_and_overlapping_assemblies(tmp_path):
    build123d = pytest.importorskip("build123d")

    # Touching multi-solid STEP assembly (top seated flush on base at Z=10)
    base = build123d.Solid.make_box(24.0, 24.0, 10.0)
    base.label = "base_plate"
    top = build123d.Solid.make_box(12.0, 12.0, 10.0).move(build123d.Location((6.0, 6.0, 10.0)))
    top.label = "top_boss"
    touching = build123d.Compound(children=[base, top], label="touching_assy")
    touching_step = tmp_path / "touching.step"
    build123d.export_step(touching, str(touching_step))

    objs = load_mesh_objects_strict(touching_step)
    assert [n for n, _ in objs] == ["base_plate", "top_boss"]

    rep_ok = check(touching_step)
    assert rep_ok.by_check["P001"] is True
    assert rep_ok.by_check["P004"] is True
    assert rep_ok.passed

    # Nested transformed sub-assembly preserves world position
    sub_box = build123d.Solid.make_box(10.0, 10.0, 8.0)
    sub_box.label = "nested_boss"
    sub_assy = build123d.Compound(children=[sub_box], label="sub").move(build123d.Location((7.0, 7.0, 10.0)))
    nested = build123d.Compound(children=[base, sub_assy], label="root")
    nested_step = tmp_path / "nested.step"
    build123d.export_step(nested, str(nested_step))
    nested_objs = dict(load_mesh_objects_strict(nested_step))
    assert set(nested_objs) == {"base_plate", "nested_boss"}
    assert float(nested_objs["nested_boss"].bounds[0][2]) == pytest.approx(10.0, abs=1e-4)

    # Overlapping multi-solid STEP assembly must fail P001 with overlap hint
    overlap_a = build123d.Solid.make_box(20.0, 20.0, 10.0)
    overlap_a.label = "part_a"
    overlap_b = build123d.Solid.make_box(20.0, 20.0, 10.0).move(build123d.Location((10.0, 0.0, 0.0)))
    overlap_b.label = "part_b"
    overlapping = build123d.Compound(children=[overlap_a, overlap_b], label="overlap_assy")
    overlap_step = tmp_path / "overlap.step"
    build123d.export_step(overlapping, str(overlap_step))

    rep_bad = check(overlap_step)
    assert rep_bad.by_check["P001"] is False
    p001_fails = [f for f in rep_bad.findings if f.rule == "P001" and not f.ok and f.hint is not None]
    assert len(p001_fails) == 1
    assert p001_fails[0].hint is not None
    assert p001_fails[0].hint["overlap_objects"] == ["part_a", "part_b"]
    assert p001_fails[0].hint["overlap_mm3"] > 1000.0


def test_step_malformed_and_no_solids_fail_cleanly(tmp_path, capsys):
    build123d = pytest.importorskip("build123d")

    bad_step = tmp_path / "malformed.step"
    bad_step.write_text("not a valid step file\n", encoding="utf-8")

    with pytest.raises(ValueError, match="no 3D solids"):
        load_mesh_objects_strict(bad_step)

    rep_bad = check(bad_step)
    assert not rep_bad.passed
    assert any(f.rule == "M001" and not f.ok for f in rep_bad.findings)

    # Ensure OCCT stdout spam did not leak onto stdout (protects --json and MCP stdio)
    captured = capsys.readouterr()
    assert "ERR StepFile" not in captured.out

    # Face-only STEP (valid STEP syntax, zero 3D solids)
    face = build123d.Face.make_rect(20.0, 20.0)
    face_step = tmp_path / "face_only.step"
    build123d.export_step(face, str(face_step))
    with pytest.raises(ValueError, match="no 3D solids"):
        load_mesh_objects_strict(face_step)


def test_step_max_mesh_faces_cap_enforced(tmp_path, monkeypatch):
    build123d = pytest.importorskip("build123d")

    box = build123d.Solid.make_box(20.0, 20.0, 10.0)
    step_file = tmp_path / "capped.step"
    build123d.export_step(box, str(step_file))

    monkeypatch.setattr("printlint.geometry.MAX_MESH_FACES", 6)

    with pytest.raises(ValueError, match="face cap"):
        load_mesh_objects_strict(step_file)

    rep = check(step_file)
    assert not rep.passed
    m001 = [f for f in rep.findings if f.rule == "M001" and not f.ok]
    assert len(m001) == 1
    assert "face cap" in m001[0].message


def test_step_slicer_graceful_and_submission_manifest(tmp_path):
    build123d = pytest.importorskip("build123d")

    sub_dir = tmp_path / "sub"
    sub_dir.mkdir()
    box = build123d.Solid.make_box(30.0, 25.0, 12.0)
    step_file = sub_dir / "part.step"
    build123d.export_step(box, str(step_file))

    manifest = {"parts": [{"file": "part.step", "role": "body", "quantity": 1}]}
    (sub_dir / "submission.json").write_text(json.dumps(manifest), encoding="utf-8")

    # submission.json referencing .step passes cleanly
    rep_sub = check(sub_dir)
    assert rep_sub.passed

    # slicer="auto" skips slicing .step cleanly without crashing
    rep_auto = check(step_file, slicer="auto")
    assert rep_auto.passed
    assert rep_auto.metrics["mass_source"] == "heuristic"

    # explicit slicer engine fails cleanly with informative S000 message
    rep_explicit = check(step_file, slicer="prusa")
    assert not rep_explicit.passed
    assert any(f.rule == "S000" and not f.ok and ".step" in f.message for f in rep_explicit.findings)

    # slice_stl directly returns None for .step
    assert slice_stl(step_file, resolve_profile("p1s", "pla"), preferred="auto") is None
