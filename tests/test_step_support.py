"""Tests for optional STEP (.step/.stp) B-rep CAD support via build123d."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

import printlint.geometry.io_step as io_step
from printlint import check, inspect_target
from printlint.geometry import load_mesh_objects_strict, load_step_objects_strict, trimesh_to_manifold
from printlint.probes import _copy_sources
from printlint.render import render
from printlint.spec import is_cad_path, is_mesh_path, load_submission

REPO_ROOT = Path(__file__).resolve().parents[1]


def _box_stl(path: Path) -> None:
    import trimesh

    trimesh.creation.box(extents=[20.0, 20.0, 10.0]).export(path)


def test_step_is_cad_path_not_auto_discovered_mesh():
    for name in ("bracket.step", "bracket.STEP", "bracket.stp", "bracket.STP"):
        assert is_cad_path(Path(name))
        assert not is_mesh_path(Path(name))


def test_step_next_to_stl_does_not_change_discovery_or_undeclared(tmp_path):
    """A reference STEP kept beside its STL export must not double-count parts or trigger M003."""
    _box_stl(tmp_path / "part.stl")
    (tmp_path / "part.step").write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="utf-8")

    auto = load_submission(tmp_path, require_manifest=False)
    assert [p.file for p in auto.parts] == ["part.stl"]

    (tmp_path / "submission.json").write_text(json.dumps({"parts": [{"file": "part.stl"}]}), encoding="utf-8")
    declared = load_submission(tmp_path)
    assert declared.undeclared_files == ()

    # Explicit single-file STEP target is still accepted.
    single = load_submission(tmp_path / "part.step")
    assert [p.file for p in single.parts] == ["part.step"]


def test_m002_rebuild_sandbox_keeps_vendor_step_inputs(tmp_path):
    src = tmp_path / "src"
    (src / "vendor").mkdir(parents=True)
    (src / "vendor" / "motor_ref.step").write_text("x", encoding="utf-8")
    (src / "insert_ref.STEP").write_text("x", encoding="utf-8")
    (src / "model.py").write_text("print('hi')\n", encoding="utf-8")
    (src / "part.stl").write_text("solid x\nendsolid x\n", encoding="utf-8")
    (src / "vendor" / "old.3mf").write_text("x", encoding="utf-8")
    dst = tmp_path / "dst"
    dst.mkdir()

    _copy_sources(src, dst)

    assert (dst / "vendor" / "motor_ref.step").exists()
    assert (dst / "insert_ref.STEP").exists()
    assert (dst / "model.py").exists()
    assert not (dst / "part.stl").exists()
    assert not (dst / "vendor" / "old.3mf").exists()


def _fake_cad_worker(monkeypatch, code: str) -> None:
    monkeypatch.setattr(io_step, "_cad_extra_importable", lambda: True)
    monkeypatch.setattr(io_step, "_worker_argv", lambda: [sys.executable, "-c", code])


def test_render_tessellates_a_repeated_part_once_per_sheet(tmp_path, monkeypatch):
    import trimesh

    part = tmp_path / "block.step"
    part.touch()
    second_pose = {"file": part.name, "translate_mm": [40, 0, 0]}
    manifest = {
        "parts": [{"file": part.name, "quantity": 2}],
        "assembly_instances": [{"file": part.name}, second_pose],
    }
    submission = tmp_path / "submission.json"
    submission.write_text(json.dumps(manifest))
    imports = []

    def tessellate(path, *args):
        imports.append(path)
        box = trimesh.creation.box(extents=[30, 20, 10])
        return [("block", box.vertices, box.faces)]

    monkeypatch.setattr(io_step, "_cad_extra_importable", lambda: True)
    monkeypatch.setattr(io_step, "_run_step_worker", tessellate)
    first = render(tmp_path, tmp_path / "first.png")
    assert imports == [part]
    second_pose["translate_mm"] = [0, 0, 20]
    submission.write_text(json.dumps(manifest))
    second = render(tmp_path, tmp_path / "second.png")
    assert imports == [part, part]
    assert first.read_bytes() != second.read_bytes()


def test_step_worker_crash_maps_to_value_error(tmp_path, monkeypatch):
    """A segfaulting/aborting OCCT child must surface as ValueError, never kill the parent."""
    step_file = tmp_path / "boom.step"
    step_file.write_text("ISO-10303-21;\n", encoding="utf-8")
    _fake_cad_worker(monkeypatch, "import os; os.abort()")
    # The memory-limit hint is only true where RLIMIT_AS is applied (Linux); elsewhere it must not be claimed.
    expected = "crashed or exceeded" if io_step.MEMORY_LIMIT_ENFORCED else r"crashed \(exit"
    with pytest.raises(ValueError, match=expected):
        load_step_objects_strict(step_file)

    rep = check(step_file)
    assert any(f.rule == "M001" and not f.ok and "crashed" in f.message for f in rep.findings)


@pytest.mark.parametrize(
    ("stderr", "detail"),
    [(b"first\nlast\xff\n", "last\ufffd"), (b"x" * 512 + b"end", "x" * 397 + "end")],
    ids=["short-invalid-utf8", "long-line"],
)
def test_step_crash_reports_last_line_of_final_400_bytes(tmp_path, monkeypatch, stderr, detail):
    step_file = tmp_path / "failed.step"
    step_file.touch()
    _fake_cad_worker(monkeypatch, f"import sys; sys.stderr.buffer.write({stderr!r}); sys.exit(1)")
    with pytest.raises(ValueError) as error:
        load_step_objects_strict(step_file)
    assert str(error.value).endswith(f"(exit 1): {detail}")


def test_step_worker_timeout_maps_to_value_error(tmp_path, monkeypatch):
    step_file = tmp_path / "slow.step"
    step_file.write_text("ISO-10303-21;\n", encoding="utf-8")
    _fake_cad_worker(monkeypatch, "import time; time.sleep(30)")
    monkeypatch.setattr("printlint.geometry.MAX_STEP_SECONDS", 1)
    with pytest.raises(ValueError, match="time limit"):
        load_step_objects_strict(step_file)


def test_step_byte_cap_is_stricter_than_mesh_cap(tmp_path, monkeypatch):
    step_file = tmp_path / "dense.step"
    step_file.write_bytes(b"A" * 4096)
    monkeypatch.setattr("printlint.geometry.MAX_STEP_BYTES", 1024)
    monkeypatch.setattr(io_step, "_worker_argv", lambda: pytest.fail("worker must not start"))
    with pytest.raises(ValueError, match="STEP cap"):
        load_step_objects_strict(step_file)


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


def test_step_malformed_and_no_solids_fail_cleanly(tmp_path):
    build123d = pytest.importorskip("build123d")

    bad_step = tmp_path / "malformed.step"
    bad_step.write_text("not a valid step file\n", encoding="utf-8")

    with pytest.raises(ValueError, match="unreadable or contains no 3D solids"):
        load_mesh_objects_strict(bad_step)

    rep_bad = check(bad_step)
    assert not rep_bad.passed
    assert any(f.rule == "M001" and not f.ok for f in rep_bad.findings)

    # OCCT writes parse errors straight to fd 1 from C++, which capsys cannot see. Run the real CLI in a
    # subprocess and require its stdout to be pure JSON (protects --json and MCP stdio).
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPO_ROOT), env.get("PYTHONPATH")]))
    proc = subprocess.run(
        [sys.executable, "-m", "printlint.cli", "check", str(bad_step), "--json"],
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
        check=False,
    )
    payload = json.loads(proc.stdout)
    assert payload["passed"] is False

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


def test_step_tolerance_is_absolute_mm_on_curved_bottom(tmp_path):
    """A 1 mm-sag spherical bottom must keep sub-0.5% volume error and stay watertight (pole artifacts dropped)."""
    bd = pytest.importorskip("build123d")

    radius, sag = 50.0, 1.0
    sphere_r = (radius * radius + sag * sag) / (2.0 * sag)
    cyl = bd.Solid.make_cylinder(radius, 10.0)
    sphere = bd.Solid.make_sphere(sphere_r).move(bd.Location((0.0, 0.0, sphere_r - sag)))
    cap = sphere.intersect(bd.Solid.make_cylinder(radius, sag).move(bd.Location((0.0, 0.0, -sag))))
    cap = cap[0] if isinstance(cap, list) else cap
    puck = cyl.fuse(cap)
    step_file = tmp_path / "puck.step"
    bd.export_step(puck, str(step_file))

    (_, mesh), = load_step_objects_strict(step_file)
    assert mesh.is_watertight and mesh.is_winding_consistent
    assert float(mesh.volume) == pytest.approx(float(puck.volume), rel=5e-3)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="RLIMIT_AS is only enforced on Linux")
def test_step_memory_limit_fails_cleanly(tmp_path, monkeypatch):
    bd = pytest.importorskip("build123d")

    step_file = tmp_path / "box.step"
    bd.export_step(bd.Solid.make_box(10.0, 10.0, 10.0), str(step_file))
    monkeypatch.setattr("printlint.geometry.MAX_STEP_MEMORY_BYTES", 128 * 1024 * 1024)
    with pytest.raises(ValueError):
        load_step_objects_strict(step_file)


def test_m002_declared_step_part_must_be_regenerated(tmp_path):
    """A declared STEP output must not survive into the rebuild sandbox and be compared against itself."""
    bd = pytest.importorskip("build123d")

    bd.export_step(bd.Solid.make_box(20.0, 20.0, 10.0), str(tmp_path / "part.step"))
    (tmp_path / "model.py").write_text("print('does not export anything')\n", encoding="utf-8")
    (tmp_path / "submission.json").write_text(json.dumps({"parts": [{"file": "part.step"}]}), encoding="utf-8")

    rep = check(tmp_path, do_rebuild=True)
    m002 = [f for f in rep.findings if f.rule == "M002"]
    assert len(m002) == 1 and m002[0].ok is False, m002

    # A same-named copy in a subdirectory must not be picked up by the by-name fallback either.
    (tmp_path / "vendor").mkdir()
    bd.export_step(bd.Solid.make_box(20.0, 20.0, 10.0), str(tmp_path / "vendor" / "part.step"))
    rep_sub = check(tmp_path, do_rebuild=True)
    m002_sub = [f for f in rep_sub.findings if f.rule == "M002"]
    assert len(m002_sub) == 1 and m002_sub[0].ok is False, m002_sub


def test_step_numpy_tolerance_is_accepted(tmp_path):
    bd = pytest.importorskip("build123d")
    import numpy as np

    step_file = tmp_path / "box.step"
    bd.export_step(bd.Solid.make_box(10.0, 10.0, 10.0), str(step_file))
    (_, mesh), = load_step_objects_strict(step_file, tolerance_mm=np.float64(0.05))
    assert mesh.is_watertight
