"""Tests for SolidCraft-oriented parametric CAD features: structured Finding hints, orientation advisor, and M002 .sc guidance."""

from __future__ import annotations

import json
import math
import zipfile
from pathlib import Path

import manifold3d as m3d
import trimesh

from printlint import check, inspect_target
from printlint.geometry import PrintOrientation, manifold_to_trimesh, suggest_print_orientations
from printlint.mcp_server import call_tool
from printlint.probes import rebuild
from printlint.rules import Context, Finding, load_scene_meshes
from printlint.spec import Brief, load_submission


def _box_on_bed(sx: float, sy: float, sz: float, cx: float = 0.0, cy: float = 0.0, z0: float = 0.0) -> trimesh.Trimesh:
    m = trimesh.creation.box(extents=[sx, sy, sz])
    m.apply_translation([cx, cy, z0 + sz / 2.0])
    return m


def _t_block_upside_down() -> trimesh.Trimesh:
    """Narrow vertical stem on the bed supporting a wide overhanging flat cap on top."""
    stem = m3d.Manifold.cube([10.0, 10.0, 20.0], center=False).translate([-5.0, -5.0, 0.0])
    cap = m3d.Manifold.cube([40.0, 40.0, 6.0], center=False).translate([-20.0, -20.0, 20.0])
    return manifold_to_trimesh(stem + cap)


def _l_bracket_overhanging() -> trimesh.Trimesh:
    """Vertical back wall with a top horizontal arm cantilevering outward at z=25..30."""
    upright = m3d.Manifold.cube([6.0, 30.0, 30.0], center=False)
    arm = m3d.Manifold.cube([26.0, 30.0, 6.0], center=False).translate([0.0, 0.0, 24.0])
    return manifold_to_trimesh(upright + arm)


def _write_simple_3mf(path: Path, objects: list[tuple[str, trimesh.Trimesh]]) -> Path:
    ns_core = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
    res_blocks = []
    build_items = []
    for idx, (name, mesh) in enumerate(objects, start=1):
        verts = "\n".join(
            f'          <vertex x="{v[0]:.6f}" y="{v[1]:.6f}" z="{v[2]:.6f}"/>'
            for v in mesh.vertices
        )
        tris = "\n".join(
            f'          <triangle v1="{int(f[0])}" v2="{int(f[1])}" v3="{int(f[2])}"/>'
            for f in mesh.faces
        )
        res_blocks.append(
            f'      <object id="{idx}" name="{name}" type="model">\n'
            f"        <mesh>\n          <vertices>\n{verts}\n          </vertices>\n"
            f"          <triangles>\n{tris}\n          </triangles>\n        </mesh>\n"
            "      </object>"
        )
        build_items.append(f'    <item objectid="{idx}"/>')
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<model unit="millimeter" xmlns="{ns_core}">\n'
        "  <resources>\n" + "\n".join(res_blocks) + "\n  </resources>\n"
        "  <build>\n" + "\n".join(build_items) + "\n  </build>\n"
        "</model>\n"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", xml)
    return path


# --- 1. Structured fix hints on Finding & Report.to_dict() -----------------


def test_finding_hint_omitted_when_none_on_passing_mesh(tmp_path):
    stl = tmp_path / "box.stl"
    _box_on_bed(40.0, 30.0, 15.0).export(stl)
    rep = check(stl)
    assert rep.passed
    data = rep.to_dict()
    assert data["findings"]
    for fd in data["findings"]:
        assert "hint" not in fd
    for f in rep.findings:
        assert f.hint is None


def test_finding_hint_p001_multi_object_overlap(tmp_path):
    a = _box_on_bed(20.0, 20.0, 10.0, cx=0.0, cy=0.0)
    b = _box_on_bed(20.0, 20.0, 10.0, cx=10.0, cy=0.0)  # overlaps by 10x20x10 = 2000 mm^3
    mf = _write_simple_3mf(tmp_path / "overlap.3mf", [("body_a", a), ("body_b", b)])

    rep = check(mf)
    assert not rep.by_check["P001"]
    overlap_findings = [f for f in rep.findings if f.rule == "P001" and not f.ok and f.hint is not None]
    assert len(overlap_findings) == 1
    hint = overlap_findings[0].hint
    assert hint is not None
    assert hint["overlap_objects"] == ["body_a", "body_b"]
    assert hint["overlap_mm3"] > 1000.0

    # Verify serialization preserves hint on failing finding and omits on passing ones
    data = rep.to_dict()
    ser_overlap = [fd for fd in data["findings"] if fd["rule"] == "P001" and not fd["ok"]]
    assert ser_overlap[0]["hint"] == hint
    ser_pass = [fd for fd in data["findings"] if fd["ok"]]
    assert ser_pass and all("hint" not in fd for fd in ser_pass)


def test_finding_hint_p003_tilted_base_face(tmp_path):
    box = trimesh.creation.box(extents=[40.0, 40.0, 12.0])
    box.apply_transform(trimesh.transformations.rotation_matrix(math.radians(6.0), [1.0, 0.0, 0.0]))
    box.apply_translation([0.0, 0.0, -float(box.bounds[0][2])])
    stl = tmp_path / "tilted.stl"
    box.export(stl)

    rep = check(stl)
    assert not rep.by_check["P003"]
    p003 = [f for f in rep.findings if f.rule == "P003" and f.severity == "error"]
    assert len(p003) == 1
    hint = p003[0].hint
    assert hint is not None
    assert isinstance(hint["rotate_to_face_normal"], list)
    assert len(hint["rotate_to_face_normal"]) == 3
    assert 5.5 <= hint["tilt_deg"] <= 6.5
    assert hint["contact_area_mm2"] > 1500.0

    ser_p003 = [fd for fd in rep.to_dict()["findings"] if fd["rule"] == "P003" and fd["severity"] == "error"][0]
    assert ser_p003["hint"] == hint


def test_finding_hint_p003_slender_warning_with_tilted_base(tmp_path):
    # Tall 40x40x40 block tilted 8 deg, clipped flat at the very bottom to create a valid (>= 50 mm^2)
    # narrow bed contact patch (< 12% footprint ratio) next to a much larger 8 deg tilted face.
    cube = m3d.Manifold.cube([40.0, 40.0, 40.0], center=True).rotate([8.0, 0.0, 0.0])
    bb = cube.bounding_box()
    cube = cube.translate([0.0, 0.0, -bb[2] - 0.6])
    clip = m3d.Manifold.cube([200.0, 200.0, 200.0], center=True).translate([0.0, 0.0, 100.0])
    mesh = manifold_to_trimesh(cube ^ clip)
    stl = tmp_path / "slender_tilted.stl"
    mesh.export(stl)

    rep = check(stl)
    assert rep.by_check["P003"]
    warns = [f for f in rep.findings if f.rule == "P003" and f.severity == "warning"]
    assert len(warns) == 1
    hint = warns[0].hint
    assert hint is not None
    assert 7.5 <= hint["tilt_deg"] <= 8.5
    assert hint["contact_area_mm2"] > 1000.0
    assert len(hint["rotate_to_face_normal"]) == 3


def test_finding_hint_p005_overhang(tmp_path):
    stl = tmp_path / "t_block.stl"
    _t_block_upside_down().export(stl)

    rep = check(stl)
    assert not rep.by_check["P005"]
    p005 = [f for f in rep.findings if f.rule == "P005" and not f.ok]
    assert len(p005) == 1
    hint = p005[0].hint
    assert hint is not None
    assert hint["worst_kind"] in {"cantilever", "overhang", "floating"}
    assert hint["worst_angle_deg"] > 45.0
    assert hint["max_overhang_deg"] == rep.metrics["profile"]["max_overhang_deg"]
    assert hint["unsupported_area_mm2"] > 1000.0
    assert isinstance(hint["location"], list) and len(hint["location"]) == 3

    ser_p005 = [fd for fd in rep.to_dict()["findings"] if fd["rule"] == "P005" and not fd["ok"]][0]
    assert ser_p005["hint"] == hint


def test_finding_hint_p006_thin_wall(tmp_path):
    # Tall thin sheet: 0.6 mm thick wall on a 30x20 slab -> well below default 1.2 mm min_wall_mm
    stl = tmp_path / "thin.stl"
    _box_on_bed(30.0, 20.0, 0.6).export(stl)

    rep = check(stl)
    assert not rep.by_check["P006"]
    p006 = [f for f in rep.findings if f.rule == "P006" and not f.ok]
    assert len(p006) == 1
    hint = p006[0].hint
    assert hint is not None
    assert hint["min_thickness_mm"] <= 0.65
    assert hint["required_mm"] == 1.2
    assert hint["deficit_mm"] == round(max(0.0, hint["required_mm"] - hint["min_thickness_mm"]), 3)
    assert hint["deficit_mm"] > 0.5
    assert isinstance(hint["location"], list) and len(hint["location"]) == 3

    ser_p006 = [fd for fd in rep.to_dict()["findings"] if fd["rule"] == "P006" and not fd["ok"]][0]
    assert ser_p006["hint"] == hint


def test_finding_hint_a001_assembly_overlap(tmp_path):
    _box_on_bed(20.0, 20.0, 10.0).export(tmp_path / "a.stl")
    _box_on_bed(20.0, 20.0, 10.0).export(tmp_path / "b.stl")
    manifest = {
        "parts": [
            {"file": "a.stl", "role": "base", "quantity": 1},
            {"file": "b.stl", "role": "top", "quantity": 1},
        ],
        "assembly_instances": [
            {"file": "a.stl", "translate_mm": [0.0, 0.0, 0.0], "rotate_deg": [0.0, 0.0, 0.0]},
            {"file": "b.stl", "translate_mm": [5.0, 0.0, 0.0], "rotate_deg": [0.0, 0.0, 0.0]},
        ],
    }
    (tmp_path / "submission.json").write_text(json.dumps(manifest), encoding="utf-8")

    rep = check(tmp_path)
    assert not rep.by_check["A001"]
    a001 = [f for f in rep.findings if f.rule == "A001" and f.severity == "error"]
    assert len(a001) == 1
    hint = a001[0].hint
    assert hint is not None
    assert hint["overlap_instances"] == ["0:a.stl", "1:b.stl"]
    assert hint["overlap_mm3"] > 1000.0

    # Non-overlapping assembly should omit hint on A001
    manifest["assembly_instances"][1]["translate_mm"] = [20.5, 0.0, 0.0]
    (tmp_path / "submission.json").write_text(json.dumps(manifest), encoding="utf-8")
    rep_ok = check(tmp_path)
    assert rep_ok.by_check["A001"]
    ser_a001 = [fd for fd in rep_ok.to_dict()["findings"] if fd["rule"] == "A001" and fd["severity"] == "error"][0]
    assert "hint" not in ser_a001


# --- 2. Print-face orientation advisor ------------------------------------


def test_suggest_print_orientations_upside_down_t_block():
    mesh = _t_block_upside_down()
    opts = suggest_print_orientations(mesh, top_k=3)
    assert len(opts) == 3
    assert all(isinstance(o, PrintOrientation) for o in opts)

    best = opts[0]
    assert best.improves_current is True
    assert best.unsupported_overhang_mm2 == 0.0
    assert best.bed_contact_mm2 >= 1590.0
    assert best.tilt_from_current_deg == 180.0
    assert best.normal == (0.0, 0.0, 1.0)


def test_suggest_print_orientations_overhanging_l_bracket():
    mesh = _l_bracket_overhanging()
    opts = suggest_print_orientations(mesh, top_k=3)
    assert opts
    best = opts[0]
    assert best.improves_current is True
    assert best.unsupported_overhang_mm2 == 0.0
    assert best.bed_contact_mm2 >= 750.0


def test_suggest_print_orientations_already_optimal_flat_box():
    mesh = _box_on_bed(60.0, 40.0, 10.0)
    opts = suggest_print_orientations(mesh, top_k=3)
    assert len(opts) == 3
    assert opts[0].normal == (0.0, 0.0, -1.0)
    assert opts[0].tilt_from_current_deg == 0.0
    assert opts[0].unsupported_overhang_mm2 == 0.0
    assert all(o.improves_current is False for o in opts)


def test_suggest_print_orientations_non_cardinal_slanted_face():
    box = trimesh.creation.box(extents=[50.0, 40.0, 10.0])
    box.apply_transform(trimesh.transformations.rotation_matrix(math.radians(30.0), [1.0, 0.0, 0.0]))
    box.apply_translation([0.0, 0.0, -float(box.bounds[0][2])])

    opts = suggest_print_orientations(box, top_k=3)
    assert opts
    best = opts[0]
    assert best.improves_current is True
    assert best.bed_contact_mm2 >= 1950.0
    assert best.unsupported_overhang_mm2 == 0.0


def test_suggest_print_orientations_tall_narrow_box_improves_bed_contact():
    # Standing on 10x10 end (100 mm^2 contact, 0 overhangs); laying on 10x50 side gives 500 mm^2 contact
    mesh = _box_on_bed(10.0, 10.0, 50.0)
    opts = suggest_print_orientations(mesh, top_k=3)
    assert opts
    best = opts[0]
    assert best.improves_current is True
    assert best.unsupported_overhang_mm2 == 0.0
    assert best.bed_contact_mm2 >= 499.0
    assert best.tilt_from_current_deg == 90.0


def test_inspect_target_includes_suggested_orientations(tmp_path):
    stl = tmp_path / "t_block.stl"
    _t_block_upside_down().export(stl)

    info = inspect_target(stl)
    assert info["kind"] == "mesh"
    assert len(info["parts"]) == 1
    sugg = info["parts"][0]["suggested_orientations"]
    assert isinstance(sugg, list) and len(sugg) == 3
    first = sugg[0]
    assert set(first.keys()) == {
        "normal",
        "tilt_from_current_deg",
        "bed_contact_mm2",
        "unsupported_overhang_mm2",
        "improves_current",
        "transform",
        "rotation_matrix",
        "quaternion_wxyz",
        "euler_xyz_deg",
        "translation_mm",
    }
    assert first["improves_current"] is True
    assert first["unsupported_overhang_mm2"] == 0.0
    assert first["normal"] == [0.0, 0.0, 1.0]

    # Also verify MCP printlint_inspect exposes suggested_orientations identically
    mcp_info = call_tool("printlint_inspect", {"target": str(stl)})
    assert mcp_info["parts"][0]["suggested_orientations"] == sugg


# --- 3. SolidCraft .sc awareness in M002 rebuild --------------------------


def test_m002_rebuild_solidcraft_guidance_when_cli_missing(tmp_path, monkeypatch):
    _box_on_bed(30.0, 20.0, 10.0).export(tmp_path / "bracket.stl")
    (tmp_path / "bracket.sc").write_text("// solidcraft parametric design\n", encoding="utf-8")

    monkeypatch.setattr("printlint.probes.shutil.which", lambda _name: None)

    sub = load_submission(tmp_path, require_manifest=False)
    meshes, scene_objects, load_errors = load_scene_meshes(sub)
    ctx = Context(brief=Brief.default(), sub=sub, meshes=meshes, load_errors=load_errors, scene_objects=scene_objects)

    f = rebuild(ctx)
    assert isinstance(f, Finding)
    assert f.rule == "M002"
    assert not f.ok
    assert "bracket.sc" in f.message
    assert "solidcraft-cli" in f.message
    assert "rebuild_cmd" in f.message


def test_m002_rebuild_solidcraft_guidance_when_cli_present_but_no_rebuild_cmd(tmp_path, monkeypatch):
    _box_on_bed(30.0, 20.0, 10.0).export(tmp_path / "mount.stl")
    (tmp_path / "mount.solidcraft").write_text("// solidcraft design\n", encoding="utf-8")

    monkeypatch.setattr(
        "printlint.probes.shutil.which",
        lambda name: "/usr/local/bin/solidcraft-cli" if name == "solidcraft-cli" else None,
    )

    rep = check(tmp_path, do_rebuild=True)
    m002 = [f for f in rep.findings if f.rule == "M002"]
    assert len(m002) == 1
    assert not m002[0].ok
    assert "mount.solidcraft" in m002[0].message
    assert "rebuild_cmd" in m002[0].message
    assert "solidcraft-cli" in m002[0].message


def test_review_regressions_finding_hashable_dims_short_list_and_multiobject_orientations(tmp_path):
    """Regressions for R1 (short dims list), R2 (Finding with hint hashable), R3 (disjoint multi-object & 50k cap)."""
    from printlint.spec import Probe

    # R2: Finding with dict hint must remain hashable for set/dict consumers
    f_hint = Finding("P006", False, "thin wall", "part.stl", hint={"deficit_mm": 0.4, "location": [1.0, 2.0, 3.0]})
    assert isinstance(hash(f_hint), int)
    assert f_hint in {f_hint}

    # R1: dims probe with 2-element max_dims_mm preserves backward-compatible behavior (no ValueError from zip strict)
    stl = tmp_path / "box.stl"
    _box_on_bed(20.0, 20.0, 10.0).export(stl)
    b = Brief(
        title="short dims",
        request="test",
        archetype="structural",
        probes=(Probe(type="dims", role=None, params={"max_dims_mm": [30.0, 30.0]}),),
    )
    rep = check(stl, b)
    assert rep.passed is True

    # R3: Disjoint 2-object 3MF omits contradictory single-object suggested_orientations
    box = _box_on_bed(20.0, 20.0, 10.0)
    t_block = _t_block_upside_down().copy()
    t_block.apply_translation([60.0, 0.0, 0.0])
    multi_3mf = tmp_path / "disjoint.3mf"
    _write_simple_3mf(multi_3mf, [("box", box), ("t_block", t_block)])
    info_multi = inspect_target(multi_3mf)
    assert "suggested_orientations" not in info_multi["parts"][0]
    assert info_multi["parts"][0]["unsupported_overhang_mm2"] > 100.0

    # R3: Precomputed current_overhang_mm2 matches recomputed advisor output, and >50k-face mesh skips advisor
    from printlint.geometry import analyze_overhangs

    t_mesh = _t_block_upside_down()
    oh_base = analyze_overhangs(t_mesh).unsupported_area_mm2
    assert suggest_print_orientations(t_mesh, current_overhang_mm2=oh_base) == suggest_print_orientations(t_mesh)

    dense_sphere = trimesh.creation.icosphere(subdivisions=6)  # 81,920 faces (> 50k cap)
    dense_sphere.apply_translation([0.0, 0.0, -float(dense_sphere.bounds[0][2])])
    dense_stl = tmp_path / "dense_sphere.stl"
    dense_sphere.export(dense_stl)
    info_dense = inspect_target(dense_stl)
    assert "suggested_orientations" not in info_dense["parts"][0]
