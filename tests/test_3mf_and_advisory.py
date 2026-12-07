"""Tests for multi-object / multicolor .3mf scene handling, advisory mode, CLI, and MCP wiring."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import manifold3d as m3d
import numpy as np
import pytest
import trimesh

from printlint import Brief, check, inspect_target, load_brief
from printlint.cli import main as cli_main
from printlint.geometry import load_mesh_objects_strict, load_mesh_strict, manifold_to_trimesh
from printlint.mcp_server import TOOLS, call_tool
from printlint.render import render
from printlint.spec import SpecError


def _mesh_xml(mesh: trimesh.Trimesh) -> str:
    verts = "\n".join(
        f'          <vertex x="{v[0]:.6f}" y="{v[1]:.6f}" z="{v[2]:.6f}"/>'
        for v in mesh.vertices
    )
    tris = "\n".join(
        f'          <triangle v1="{int(f[0])}" v2="{int(f[1])}" v3="{int(f[2])}"/>'
        for f in mesh.faces
    )
    return (
        "        <mesh>\n"
        "          <vertices>\n"
        f"{verts}\n"
        "          </vertices>\n"
        "          <triangles>\n"
        f"{tris}\n"
        "          </triangles>\n"
        "        </mesh>"
    )


def _tf_str(matrix: np.ndarray) -> str:
    """Convert 4x4 column-vector homogeneous matrix to 3MF 12-float transform string."""
    vals = matrix[:3, :4].T.reshape(-1)
    return " ".join(f"{float(v):.6f}" for v in vals)


def write_3mf(
    path: Path,
    objects: list[tuple[str, trimesh.Trimesh] | tuple[str, trimesh.Trimesh, np.ndarray]],
    *,
    unit: str = "millimeter",
    external_production: bool = False,
) -> Path:
    """Write a spec-compliant .3mf archive without requiring lxml."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ns_core = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
    ns_prod = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"

    if not external_production:
        res_blocks = []
        build_items = []
        for idx, item in enumerate(objects, start=1):
            name, mesh = item[0], item[1]
            tf = item[2] if len(item) == 3 else None
            res_blocks.append(
                f'      <object id="{idx}" name="{name}" type="model">\n'
                f"{_mesh_xml(mesh)}\n"
                "      </object>"
            )
            tf_attr = f' transform="{_tf_str(tf)}"' if tf is not None else ""
            build_items.append(f'    <item objectid="{idx}"{tf_attr}/>')
        model_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<model unit="{unit}" xmlns="{ns_core}">\n'
            "  <resources>\n"
            + "\n".join(res_blocks)
            + "\n  </resources>\n"
            "  <build>\n"
            + "\n".join(build_items)
            + "\n  </build>\n"
            "</model>\n"
        )
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("3D/3dmodel.model", model_xml)
    else:
        # Bambu Studio / OrcaSlicer Production Extension: leaf objects in 3D/Objects/object_1.model
        ext_blocks = []
        comp_lines = []
        for idx, item in enumerate(objects, start=1):
            name, mesh = item[0], item[1]
            tf = item[2] if len(item) == 3 else None
            ext_blocks.append(
                f'      <object id="{idx}" name="{name}" type="model">\n'
                f"{_mesh_xml(mesh)}\n"
                "      </object>"
            )
            tf_attr = f' transform="{_tf_str(tf)}"' if tf is not None else ""
            comp_lines.append(
                f'        <component p:path="/3D/Objects/object_1.model" objectid="{idx}"{tf_attr}/>'
            )
        ext_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<model unit="{unit}" xmlns="{ns_core}">\n'
            "  <resources>\n"
            + "\n".join(ext_blocks)
            + "\n  </resources>\n"
            "  <build/>\n"
            "</model>\n"
        )
        root_xml = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<model unit="{unit}" xmlns="{ns_core}" xmlns:p="{ns_prod}">\n'
            "  <resources>\n"
            '      <object id="100" name="assembly" type="model">\n'
            "        <components>\n"
            + "\n".join(comp_lines)
            + "\n        </components>\n"
            "      </object>\n"
            "  </resources>\n"
            "  <build>\n"
            '    <item objectid="100"/>\n'
            "  </build>\n"
            "</model>\n"
        )
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("3D/3dmodel.model", root_xml)
            zf.writestr("3D/Objects/object_1.model", ext_xml)
    return path


def _box(sx: float, sy: float, sz: float, tx: float = 0.0, ty: float = 0.0, tz: float | None = None) -> trimesh.Trimesh:
    """Create a box of size (sx, sy, sz) centered in XY at (tx, ty) and seated at tz (default 0)."""
    m = trimesh.creation.box([sx, sy, sz])
    z0 = 0.0 if tz is None else tz
    m.apply_translation([tx, ty, z0 + sz / 2.0])
    return m


def _decorative_tricky_mesh() -> trimesh.Trimesh:
    """Watertight, bed-seated single-body decorative model with overhang (P005), thin fin (P006), and hanging chin (P007)."""
    # Solid base + vertical pillar
    base = m3d.Manifold.cube([30.0, 30.0, 4.0], center=False)
    pillar = m3d.Manifold.cube([10.0, 10.0, 26.0], center=False).translate([10.0, 10.0, 4.0])
    # Wide horizontal cantilever beam at Z=26..30 (triggers P005 overhang > 100 mm^2)
    arm = m3d.Manifold.cube([24.0, 12.0, 4.0], center=False).translate([20.0, 9.0, 26.0])
    # Downward-hanging chin/stalactite at the tip of the arm (triggers P007 floating mid-air island at Z=18)
    chin = m3d.Manifold.cube([8.0, 8.0, 8.0], center=False).translate([36.0, 11.0, 18.0])
    # Thin decorative fin 0.6 mm thick on side of base (triggers P006 thin wall < 1.2 mm)
    fin = m3d.Manifold.cube([0.6, 26.0, 20.0], center=False).translate([29.4, 2.0, 4.0])
    solid = base + pillar + arm + chin + fin
    return manifold_to_trimesh(solid)


# --- 1. Multi-object / multicolor .3mf loading & rules ---------------------


def test_load_mesh_objects_strict_preserves_names_and_transforms(tmp_path):
    base = trimesh.creation.box([20.0, 20.0, 4.0])
    logo = trimesh.creation.box([10.0, 10.0, 2.0])
    tf_base = np.eye(4)
    tf_base[:3, 3] = [0.0, 0.0, 2.0]
    tf_logo = np.eye(4)
    tf_logo[:3, 3] = [0.0, 0.0, 5.0]

    p = write_3mf(tmp_path / "transformed.3mf", [("base_plate", base, tf_base), ("logo_top", logo, tf_logo)])
    objs = load_mesh_objects_strict(p)
    assert [n for n, _ in objs] == ["base_plate", "logo_top"]
    assert pytest.approx(objs[0][1].bounds[0][2], abs=1e-4) == 0.0
    assert pytest.approx(objs[0][1].bounds[1][2], abs=1e-4) == 4.0
    assert pytest.approx(objs[1][1].bounds[0][2], abs=1e-4) == 4.0
    assert pytest.approx(objs[1][1].bounds[1][2], abs=1e-4) == 6.0

    # Backwards-compatible load_mesh_strict still returns a single concatenated Trimesh
    flat = load_mesh_strict(p)
    assert isinstance(flat, trimesh.Trimesh)
    assert len(flat.faces) == len(objs[0][1].faces) + len(objs[1][1].faces)


def test_load_3mf_production_extension_components(tmp_path):
    base = _box(30.0, 30.0, 4.0, tz=0.0)
    accent = _box(14.0, 14.0, 1.0, tz=4.0)
    p = write_3mf(tmp_path / "bambu_style.3mf", [("base", base), ("accent", accent)], external_production=True)

    objs = load_mesh_objects_strict(p)
    assert [n for n, _ in objs] == ["base", "accent"]
    rep = check(p)
    assert rep.passed, rep.to_dict()
    assert rep.metrics["object_count"] == 2
    assert rep.metrics["objects"] == ["base", "accent"]


def test_multicolor_touching_3mf_passes_without_false_p004_p005_p006_p007(tmp_path):
    # Raised 0.6 mm thin wide color accent sitting flush on a 4 mm base:
    # - > 15 mm wide (would falsely fail P005 bridge/cantilever if concatenated with internal face)
    # - 0.6 mm thick (would falsely fail P006 min_wall=1.2 if evaluated separately)
    # - sits at z=4.0 (would falsely fail P003/P004 if treated as floating body)
    base = _box(40.0, 40.0, 4.0, tz=0.0)
    logo = _box(22.0, 22.0, 0.6, tz=4.0)
    p = write_3mf(tmp_path / "coaster.3mf", [("base", base), ("logo", logo)])

    rep = check(p)
    assert rep.passed, rep.to_dict()
    for rid in ("P001", "P002", "P003", "P004", "P005", "P006", "P007"):
        assert rep.by_check[rid] is True, (rid, rep.to_dict())

    assert rep.metrics["object_count"] == 2
    assert rep.metrics["objects"] == ["base", "logo"]
    assert rep.metrics["parts"][0]["object_count"] == 2
    assert rep.metrics["parts"][0]["objects"] == ["base", "logo"]
    assert rep.metrics["parts"][0]["manifold"] is True

    info = inspect_target(p)
    assert info["object_count"] == 2
    assert info["objects"] == ["base", "logo"]
    assert info["parts"][0]["unsupported_overhang_mm2"] == 0.0
    assert info["parts"][0]["floating_islands"] == 0


def test_multicolor_recessed_flush_inlay_passes(tmp_path):
    outer = m3d.Manifold.cube([30.0, 30.0, 4.0], center=False)
    pocket = m3d.Manifold.cube([12.0, 12.0, 0.8], center=False).translate([9.0, 9.0, 3.2])
    base = manifold_to_trimesh(outer - pocket)
    inlay = manifold_to_trimesh(pocket)
    p = write_3mf(tmp_path / "inlay.3mf", [("base", base), ("inlay", inlay)])

    rep = check(p)
    assert rep.passed, rep.to_dict()
    assert rep.by_check["P001"] is True
    assert rep.by_check["P004"] is True
    assert rep.by_check["P006"] is True


def test_overlapping_multicolor_3mf_fails_p001(tmp_path):
    base = _box(40.0, 40.0, 4.0, tz=0.0)
    # Penetrates 1 mm into base (15 * 15 * 1 = 225 mm^3 > 0.1 mm^3)
    inlay = _box(15.0, 15.0, 2.0, tz=3.0)
    p = write_3mf(tmp_path / "overlap.3mf", [("base", base), ("inlay", inlay)])

    rep = check(p)
    assert rep.passed is False
    assert rep.by_check["P001"] is False
    p001_fails = [f for f in rep.findings if f.rule == "P001" and not f.ok and f.severity == "error"]
    assert any("overlapping objects" in f.message and "base" in f.message and "inlay" in f.message for f in p001_fails)
    assert rep.metrics["parts"][0]["manifold"] is False


def test_disjoint_multipart_plate_3mf_lints_each_part_and_plate_bed_fit(tmp_path):
    left = _box(30.0, 20.0, 10.0, tx=0.0, ty=0.0, tz=0.0)
    right = _box(30.0, 20.0, 10.0, tx=45.0, ty=0.0, tz=0.0)
    p = write_3mf(tmp_path / "plate.3mf", [("left_bracket", left), ("right_bracket", right)])

    rep = check(p)
    assert rep.passed, rep.to_dict()
    parts_seen = {f.part for f in rep.findings if f.rule == "P003"}
    assert "plate.3mf::left_bracket" in parts_seen
    assert "plate.3mf::right_bracket" in parts_seen

    # Whole-plate combined P002 emits a Tier-3 warning (not hard error) when parts individually fit
    # an a1mini bed (180x180) but sit 210 mm apart (common in multi-plate project 3MFs)
    far_right = _box(30.0, 20.0, 10.0, tx=210.0, ty=0.0, tz=0.0)
    p_wide = write_3mf(tmp_path / "wide_plate.3mf", [("left_bracket", left), ("right_bracket", far_right)])
    rep_wide = check(p_wide, printer="a1mini")
    assert rep_wide.passed is True
    assert rep_wide.passed_strict is False
    p002_by_part = {f.part: (f.ok, f.severity) for f in rep_wide.findings if f.rule == "P002"}
    assert p002_by_part["wide_plate.3mf::left_bracket"] == (True, "error")
    assert p002_by_part["wide_plate.3mf::right_bracket"] == (True, "error")
    assert p002_by_part["wide_plate.3mf"] == (False, "warning")

    # An individual part exceeding the bed (even diagonally: 260 > 180*sqrt(2) ≈ 254.5) still fails P002 as a hard error
    huge_right = _box(260.0, 20.0, 10.0, tx=160.0, ty=0.0, tz=0.0)
    p_huge = write_3mf(tmp_path / "huge_part.3mf", [("left_bracket", left), ("huge_right", huge_right)])
    rep_huge = check(p_huge, printer="a1mini")
    assert rep_huge.passed is False
    assert rep_huge.by_check["P002"] is False


def test_floating_object_in_3mf_fails_p004_and_p003(tmp_path):
    base = _box(30.0, 30.0, 4.0, tz=0.0)
    floating_cap = _box(12.0, 12.0, 4.0, tz=10.0)  # 6 mm gap above base
    p = write_3mf(tmp_path / "floating.3mf", [("base", base), ("floating_cap", floating_cap)])

    rep = check(p)
    assert rep.passed is False
    assert rep.by_check["P004"] is False
    assert rep.by_check["P003"] is False
    p004_fails = [f for f in rep.findings if f.rule == "P004" and not f.ok]
    assert any(f.part == "floating.3mf::floating_cap" and "floating" in f.message for f in p004_fails)


def test_submission_json_explicit_bodies_preserves_legacy_behavior(tmp_path):
    # Two disjoint objects in a .3mf with explicit submission.json bodies=2
    a = _box(20.0, 20.0, 6.0, tx=0.0, tz=0.0)
    b = _box(20.0, 20.0, 6.0, tx=30.0, tz=0.0)
    sub_dir = tmp_path / "sub"
    write_3mf(sub_dir / "pip.3mf", [("part_a", a), ("part_b", b)])
    (sub_dir / "submission.json").write_text(
        json.dumps({"parts": [{"file": "pip.3mf", "quantity": 1, "bodies": 2}]}),
        encoding="utf-8",
    )

    rep = check(sub_dir)
    assert rep.passed, rep.to_dict()
    p004 = [f for f in rep.findings if f.rule == "P004"]
    assert len(p004) == 1
    assert p004[0].part == "pip.3mf"
    assert p004[0].value == 2.0
    assert p004[0].limit == 2.0


def test_render_multicolor_3mf_succeeds(tmp_path):
    base = _box(30.0, 30.0, 4.0, tz=0.0)
    logo = _box(14.0, 14.0, 2.0, tz=4.0)
    p = write_3mf(tmp_path / "multi.3mf", [("base", base), ("logo", logo)])
    out_png = tmp_path / "preview.png"
    res = render(p, out_png)
    assert res.exists()
    assert res.stat().st_size > 1000


# --- 2. Advisory mode vs strict CAD mode -----------------------------------


def test_advisory_mode_downgrades_p005_p006_p007_while_keeping_tier1_errors(tmp_path):
    mesh = _decorative_tricky_mesh()
    stl = tmp_path / "decorative.stl"
    mesh.export(str(stl))

    # Strict default ("cad") fails P005, P006, P007 as errors
    rep_cad = check(stl)
    assert rep_cad.metrics["mode"] == "cad"
    assert rep_cad.passed is False
    for rid in ("P005", "P006", "P007"):
        errs = [f for f in rep_cad.findings if f.rule == rid and f.severity == "error" and not f.ok]
        assert errs, f"expected {rid} error in cad mode: {rep_cad.to_dict()}"

    # Advisory mode downgrades P005, P006, P007 to warnings and passes overall
    rep_adv = check(stl, mode="advisory")
    assert rep_adv.metrics["mode"] == "advisory"
    assert rep_adv.passed is True, rep_adv.to_dict()
    assert rep_adv.passed_strict is False
    for rid in ("P005", "P006", "P007"):
        warns = [f for f in rep_adv.findings if f.rule == rid and f.severity == "warning" and not f.ok]
        assert warns, f"expected {rid} warning in advisory mode: {rep_adv.to_dict()}"
        assert not [f for f in rep_adv.findings if f.rule == rid and f.severity == "error"]


def test_advisory_mode_still_fails_p001_p002_p003_p004(tmp_path):
    # P001 failure: open (non-watertight) mesh
    broken = _box(20.0, 20.0, 10.0)
    broken = trimesh.Trimesh(vertices=broken.vertices, faces=broken.faces[:-2], process=False)
    p_open = tmp_path / "open.stl"
    broken.export(str(p_open))
    rep_open = check(p_open, mode="advisory")
    assert rep_open.passed is False
    assert rep_open.by_check["P001"] is False

    # P002 failure: exceeds bed
    huge = _box(320.0, 320.0, 10.0)
    p_huge = tmp_path / "huge.stl"
    huge.export(str(p_huge))
    rep_huge = check(p_huge, mode="advisory")
    assert rep_huge.passed is False
    assert rep_huge.by_check["P002"] is False

    # P003 failure: unseated off Z=0
    raised = _box(20.0, 20.0, 10.0, tz=5.0)
    p_raised = tmp_path / "raised.stl"
    raised.export(str(p_raised))
    rep_raised = check(p_raised, mode="advisory")
    assert rep_raised.passed is False
    assert rep_raised.by_check["P003"] is False

    # P004 failure: floating body
    two = trimesh.util.concatenate([_box(20.0, 20.0, 4.0, tz=0.0), _box(10.0, 10.0, 4.0, tz=10.0)])
    p_float = tmp_path / "float.stl"
    two.export(str(p_float))
    rep_float = check(p_float, mode="advisory")
    assert rep_float.passed is False
    assert rep_float.by_check["P004"] is False


def test_brief_mode_loading_and_validation(tmp_path):
    brief_toml = tmp_path / "brief.toml"
    brief_toml.write_text(
        'title = "Figurine"\nrequest = "Decorative model"\narchetype = "organic"\nmode = "advisory"\n',
        encoding="utf-8",
    )
    b = load_brief(brief_toml)
    assert b.mode == "advisory"

    bad_toml = tmp_path / "bad_brief.toml"
    bad_toml.write_text(
        'title = "Bad"\nrequest = "x"\narchetype = "organic"\nmode = "unknown"\n',
        encoding="utf-8",
    )
    with pytest.raises(SpecError, match="mode must be one of"):
        load_brief(bad_toml)

    with pytest.raises(SpecError, match="mode must be one of"):
        Brief.default(mode="invalid")


# --- 3. CLI & MCP wiring ---------------------------------------------------


def test_cli_advisory_and_mode_flags(tmp_path, capsys):
    stl = tmp_path / "decorative.stl"
    _decorative_tricky_mesh().export(str(stl))

    # Default cad mode fails (exit 1)
    rc_cad = cli_main(["check", str(stl), "--json"])
    assert rc_cad == 1
    out_cad = json.loads(capsys.readouterr().out)
    assert out_cad["passed"] is False
    assert out_cad["metrics"]["mode"] == "cad"

    # --advisory passes (exit 0)
    rc_adv = cli_main(["check", str(stl), "--advisory", "--json"])
    assert rc_adv == 0
    out_adv = json.loads(capsys.readouterr().out)
    assert out_adv["passed"] is True
    assert out_adv["metrics"]["mode"] == "advisory"
    assert out_adv["warnings"] >= 3

    # --mode advisory passes (exit 0)
    rc_mode = cli_main(["check", str(stl), "--mode", "advisory", "--json"])
    assert rc_mode == 0
    out_mode = json.loads(capsys.readouterr().out)
    assert out_mode["passed"] is True
    assert out_mode["metrics"]["mode"] == "advisory"

    # --advisory --strict fails on warnings (exit 1)
    rc_strict = cli_main(["check", str(stl), "--advisory", "--strict", "--json"])
    assert rc_strict == 1
    capsys.readouterr()

    # Conflicting --advisory --mode cad returns config error (exit 2)
    rc_conflict = cli_main(["check", str(stl), "--advisory", "--mode", "cad"])
    assert rc_conflict == 2
    capsys.readouterr()


def test_mcp_check_schema_and_advisory_wiring(tmp_path):
    check_tool = next(t for t in TOOLS if t["name"] == "printlint_check")
    props = check_tool["inputSchema"]["properties"]
    assert "mode" in props
    assert props["mode"]["enum"] == ["cad", "advisory"]
    assert "advisory" in props

    stl = tmp_path / "decorative.stl"
    _decorative_tricky_mesh().export(str(stl))

    res_cad = call_tool("printlint_check", {"target": str(stl)})
    assert res_cad["passed"] is False
    assert res_cad["metrics"]["mode"] == "cad"

    res_adv = call_tool("printlint_check", {"target": str(stl), "advisory": True})
    assert res_adv["passed"] is True
    assert res_adv["metrics"]["mode"] == "advisory"

    res_mode = call_tool("printlint_check", {"target": str(stl), "mode": "advisory"})
    assert res_mode["passed"] is True
    assert res_mode["metrics"]["mode"] == "advisory"

    with pytest.raises(ValueError, match="cannot combine advisory"):
        call_tool("printlint_check", {"target": str(stl), "advisory": True, "mode": "cad"})


def test_3mf_edge_cases_units_face_cap_internal_floating_and_scene_compat(tmp_path, monkeypatch):
    # 1. Non-millimeter 3MF unit scaling (centimeter -> mm)
    cm_box = _box(2.0, 2.0, 1.0, tz=0.0)  # 2x2x1 cm = 20x20x10 mm
    p_cm = write_3mf(tmp_path / "cm_part.3mf", [("block", cm_box)], unit="centimeter")
    objs_cm = load_mesh_objects_strict(p_cm)
    assert np.allclose(objs_cm[0][1].extents, [20.0, 20.0, 10.0], atol=1e-3)

    # 2. Internal disconnected floating shell inside one object of a touching multicolor 3MF
    base = _box(30.0, 30.0, 4.0, tz=0.0)
    logo_split = trimesh.util.concatenate([_box(12.0, 12.0, 2.0, tz=4.0), _box(4.0, 4.0, 4.0, tz=14.0)])
    p_split = write_3mf(tmp_path / "split_logo.3mf", [("base", base), ("logo", logo_split)])
    rep_split = check(p_split)
    assert rep_split.passed is False
    assert rep_split.by_check["P004"] is False
    p004_fails = [f for f in rep_split.findings if f.rule == "P004" and not f.ok]
    assert any(f.part == "split_logo.3mf::logo" and "floating" in f.message for f in p004_fails)

    # 3. Disjoint plate with one non-watertight part flags only the broken part in P001
    good = _box(20.0, 20.0, 8.0, tx=0.0, tz=0.0)
    bad = _box(20.0, 20.0, 8.0, tx=35.0, tz=0.0)
    bad = trimesh.Trimesh(vertices=bad.vertices, faces=bad.faces[:-2], process=False)
    p_mixed = write_3mf(tmp_path / "mixed.3mf", [("good_part", good), ("bad_part", bad)])
    rep_mixed = check(p_mixed)
    assert rep_mixed.passed is False
    p001_map = {f.part: f.ok for f in rep_mixed.findings if f.rule == "P001" and f.severity == "error"}
    assert p001_map["mixed.3mf::good_part"] is True
    assert p001_map["mixed.3mf::bad_part"] is False

    # 4. Total face cap enforced across all objects in a multi-object 3MF
    import printlint.geometry as geom_mod

    monkeypatch.setattr(geom_mod, "MAX_MESH_FACES", 20)
    with pytest.raises(ValueError, match="face cap"):
        load_mesh_objects_strict(p_mixed)
    monkeypatch.undo()

    # 5. trimesh.Scene extraction (trimesh 4 & 5 compatible, no deprecated dump(concatenate=True))
    scene = trimesh.Scene()
    scene.add_geometry(_box(10.0, 10.0, 4.0, tz=0.0), node_name="node_a", geom_name="geom_a")
    tf = np.eye(4)
    tf[:3, 3] = [25.0, 0.0, 0.0]
    scene.add_geometry(_box(10.0, 10.0, 4.0, tz=0.0), node_name="node_b", geom_name="geom_b", transform=tf)
    dummy_obj = tmp_path / "dummy.obj"
    dummy_obj.write_text("# placeholder\n", encoding="utf-8")
    monkeypatch.setattr(trimesh, "load", lambda *_a, **_kw: scene)
    scene_objs = load_mesh_objects_strict(dummy_obj)
    assert [n for n, _ in scene_objs] == ["node_a", "node_b"]
    assert pytest.approx(scene_objs[1][1].centroid[0], abs=1e-4) == 25.0


def test_3mf_security_and_validation_guards(tmp_path):
    """Regression tests for component fan-out bomb (R1), malformed attributes (R6), and unknown units (R12)."""
    import time

    # 1. Exponential component fan-out bomb (6 levels x 10 refs = 1,000,000 cubes) fails fast via face cap
    cube = _box(10.0, 10.0, 10.0)
    verts_xml = "".join(f'<vertex x="{v[0]}" y="{v[1]}" z="{v[2]}"/>' for v in cube.vertices)
    tris_xml = "".join(f'<triangle v1="{f[0]}" v2="{f[1]}" v3="{f[2]}"/>' for f in cube.faces)
    obj_blocks = [f'<object id="1" type="model"><mesh><vertices>{verts_xml}</vertices><triangles>{tris_xml}</triangles></mesh></object>']
    for lvl in range(2, 8):
        comps = "".join(f'<component objectid="{lvl - 1}"/>' for _ in range(10))
        obj_blocks.append(f'<object id="{lvl}" type="model"><components>{comps}</components></object>')
    bomb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        f'<resources>{"".join(obj_blocks)}</resources>'
        '<build><item objectid="7"/></build>'
        "</model>"
    )
    bomb_path = tmp_path / "fanout_bomb.3mf"
    with zipfile.ZipFile(bomb_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", bomb_xml)

    t0 = time.monotonic()
    with pytest.raises(ValueError, match="face cap|exceeds"):
        load_mesh_objects_strict(bomb_path)
    assert time.monotonic() - t0 < 10.0

    # 1b. Pre-DOM XML element-count cap rejects pathological non-mesh tag bombs before ET.fromstring
    import printlint.geometry as geom_mod

    tag_bomb_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        f'<resources>{"".join("<a/>" for _ in range(200))}</resources></model>'
    )
    tag_bomb_path = tmp_path / "tag_bomb.3mf"
    with zipfile.ZipFile(tag_bomb_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", tag_bomb_xml)
    old_cap = geom_mod.MAX_3MF_XML_ELEMENTS
    geom_mod.MAX_3MF_XML_ELEMENTS = 100
    try:
        with pytest.raises(ValueError, match="element cap"):
            load_mesh_objects_strict(tag_bomb_path)
    finally:
        geom_mod.MAX_3MF_XML_ELEMENTS = old_cap

    # 2. Missing vertex attribute raises ValueError (not KeyError) naming the object id
    bad_attr_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        '<resources><object id="42" type="model"><mesh>'
        '<vertices><vertex x="0" y="0"/></vertices>'
        '<triangles><triangle v1="0" v2="0" v3="0"/></triangles>'
        '</mesh></object></resources>'
        '<build><item objectid="42"/></build></model>'
    )
    bad_attr_path = tmp_path / "missing_z.3mf"
    with zipfile.ZipFile(bad_attr_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", bad_attr_xml)
    with pytest.raises(ValueError, match="object 42"):
        load_mesh_objects_strict(bad_attr_path)

    # 3. Unknown 3MF unit raises ValueError instead of silently treating as millimeter
    bad_unit_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model unit="furlong" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        f'<resources><object id="1" type="model"><mesh><vertices>{verts_xml}</vertices><triangles>{tris_xml}</triangles></mesh></object></resources>'
        '<build><item objectid="1"/></build></model>'
    )
    bad_unit_path = tmp_path / "bad_unit.3mf"
    with zipfile.ZipFile(bad_unit_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", bad_unit_xml)
    with pytest.raises(ValueError, match="unsupported 3MF unit"):
        load_mesh_objects_strict(bad_unit_path)
