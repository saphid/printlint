"""Synthetic unit tests for v0.3 rules & refinements:
1. Degenerate zero-area triangle reporting in P001 & mesh metrics.
2. Tilted-flat-face orientation hint in P003.
3. Bambu multi-object markers, extended G28, bed exclusion zones (G001), and non-planar G007.
4. curved_face probe max_residual_mm chordal/flat-spot deviation check.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import trimesh

from printlint import Brief, check, check_gcode, inspect_target, parse_gcode
from printlint.cli import main as cli_main
from printlint.geometry import count_degenerate_faces, find_tilted_base_face
from printlint.profiles import PRINTER_PROFILES, resolve_profile
from printlint.rules import RULE_CATALOG
from printlint.spec import Probe


def _seat(m: trimesh.Trimesh) -> trimesh.Trimesh:
    m.apply_translation([0.0, 0.0, -float(m.bounds[0][2])])
    return m


def _write_sub(tmp: Path, parts: dict[str, trimesh.Trimesh]) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)
    for name, m in parts.items():
        m.export(tmp / name)
    manifest = {"parts": [{"file": n, "quantity": 1} for n in parts], "fasteners": []}
    (tmp / "submission.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp


def _brief(**kw) -> Brief:
    base = dict(title="t", request="r", archetype="structural")
    base.update(kw)
    return Brief(**base)


# --- 1. Degenerate zero-area triangle reporting in P001 --------------------


def test_P001_degenerate_faces_non_manifold_and_metrics(tmp_path):
    cube = _seat(trimesh.creation.box(extents=[24, 24, 24]))
    # Inject 2 zero-area degenerate triangles: one collinear, one duplicate-vertex
    n = len(cube.vertices)
    verts = np.vstack([cube.vertices, [[0.0, 0.0, 12.0], [5.0, 0.0, 12.0], [10.0, 0.0, 12.0]]])
    faces = np.vstack([cube.faces, [[n, n + 1, n + 2], [0, 0, 1]]])
    bad_cube = trimesh.Trimesh(vertices=verts, faces=faces, process=False)

    stl = tmp_path / "deg_bad.stl"
    bad_cube.export(stl)

    info = inspect_target(stl)
    assert info["parts"][0]["degenerate_faces"] == 2

    rep = check(stl)
    assert rep.metrics["parts"][0]["degenerate_faces"] == 2
    assert rep.by_check["P001"] is False
    p001 = next(f for f in rep.findings if f.rule == "P001" and f.severity == "error")
    assert not p001.ok
    assert "2 degenerate zero-area triangles" in p001.message
    assert "coplanar boolean" in p001.message


def test_P001_degenerate_faces_watertight_manifold_emits_warning(tmp_path):
    # Split one edge of a closed cube with a collinear midpoint and close it with a zero-area
    # triangle (a, b, m): every half-edge remains paired 1-to-1 so manifold3d passes!
    cube = _seat(trimesh.creation.box(extents=[24, 24, 24]))
    verts = cube.vertices.copy()
    faces = cube.faces.copy()
    a, b, c = int(faces[0][0]), int(faces[0][1]), int(faces[0][2])
    m_pt = 0.5 * (verts[a] + verts[b])
    m_idx = len(verts)
    verts = np.vstack([verts, [m_pt]])
    new_faces = np.vstack([faces[1:], [[a, m_idx, c], [m_idx, b, c], [a, b, m_idx]]])
    sliver_cube = trimesh.Trimesh(vertices=verts, faces=new_faces, process=False)

    stl = tmp_path / "deg_manifold.stl"
    sliver_cube.export(stl)

    info = inspect_target(stl)
    assert info["parts"][0]["manifold"] is True
    assert info["parts"][0]["degenerate_faces"] == 1

    rep = check(stl)
    assert rep.by_check["P001"] is True
    assert rep.passed is True
    assert rep.passed_strict is False
    p001_warns = [w for w in rep.warnings if w.rule == "P001" and not w.ok]
    assert len(p001_warns) == 1
    assert p001_warns[0].tier == 1
    assert p001_warns[0].value == 1.0
    assert "1 degenerate zero-area triangle" in p001_warns[0].message

    # Clean cube has 0 degenerate faces and zero P001 warnings
    clean_stl = tmp_path / "clean.stl"
    cube.export(clean_stl)
    assert inspect_target(clean_stl)["parts"][0]["degenerate_faces"] == 0
    assert count_degenerate_faces(cube) == 0
    rep_clean = check(clean_stl)
    assert not any(w.rule == "P001" for w in rep_clean.warnings)


# --- 2. Tilted-flat-face orientation hint in P003 --------------------------


def test_P003_tilted_5deg_box_includes_orientation_hint(tmp_path):
    box = trimesh.creation.box(extents=[60, 40, 12])
    box.apply_transform(trimesh.transformations.rotation_matrix(math.radians(5.0), [1, 0, 0]))
    box = _seat(box)

    stl = tmp_path / "tilted5.stl"
    box.export(stl)
    rep = check(stl)

    assert rep.by_check["P003"] is False
    p003 = next(f for f in rep.findings if f.rule == "P003" and f.severity == "error")
    assert not p003.ok
    assert "nearby planar face tilted 5.0° off Z=0" in p003.message
    assert "2400.0 mm²" in p003.message
    assert "rotating onto that face improves bed contact" in p003.message


def test_find_tilted_base_face_bounds_and_plane_clustering():
    # Steep 25 deg tilt is outside [1, 15] deg -> returns None
    steep = trimesh.creation.box(extents=[60, 40, 12])
    steep.apply_transform(trimesh.transformations.rotation_matrix(math.radians(25.0), [1, 0, 0]))
    steep = _seat(steep)
    assert find_tilted_base_face(steep, 0.0) is None

    # Flat box (0 deg) -> returns None
    flat = _seat(trimesh.creation.box(extents=[60, 40, 12]))
    assert find_tilted_base_face(flat, 2400.0) is None

    # Disconnected parallel tilted faces at different heights are not blindly merged;
    # a small tilted ceiling near the top of a tall part (above bottom 25% & >5 mm) is ignored.
    base = _seat(trimesh.creation.box(extents=[20, 20, 40]))
    roof = trimesh.creation.box(extents=[60, 40, 6])
    roof.apply_transform(trimesh.transformations.rotation_matrix(math.radians(5.0), [1, 0, 0]))
    roof.apply_translation([0.0, 0.0, 38.0])
    combined = trimesh.boolean.union([base, roof], engine="manifold")
    assert find_tilted_base_face(combined, 0.0) is None


# --- 3. Multi-object Bambu G-code, extended G28, exclusion zones, G007 -----


def test_gcode_bambu_multi_object_and_extended_g28(tmp_path):
    lines = [
        "; filament used [g] = 18.5",
        "; estimated printing time (normal mode) = 42m 10s",
        "G90",
        "M83",
        "G28 X",
        "G28 Z P0 T300",
        "M140 S50",
        "M104 S215",
        "EXCLUDE_OBJECT_DEFINE NAME=bracket_left CENTER=80,100",
        "EXCLUDE_OBJECT_DEFINE NAME=bracket_right CENTER=150,100",
        "; EXECUTABLE_BLOCK_START",
    ]
    for i in range(4):
        z = round(0.2 + i * 0.2, 2)
        lines += [
            f";Z:{z}",
            ";TYPE:Outer wall",
            "; printing object bracket_left",
            "EXCLUDE_OBJECT_START NAME=bracket_left",
            "M624 YnJhY2tldF9sZWZ0",
            f"G0 X70.0 Y90.0 Z{z} F6000",
            "G1 X90.0 Y90.0 E0.8 F1200",
            "G1 X90.0 Y110.0 E0.8 F1200",
            "G1 X70.0 Y110.0 E0.8 F1200",
            "G1 X70.0 Y90.0 E0.8 F1200",
            "M625",
            "EXCLUDE_OBJECT_END NAME=bracket_left",
            "; printing object bracket_right",
            "EXCLUDE_OBJECT_START NAME=bracket_right",
            "M624 YnJhY2tldF9yaWdodA==",
            f"G0 X140.0 Y90.0 Z{z} F6000",
            "G1 X160.0 Y90.0 E0.8 F1200",
            "G1 X160.0 Y110.0 E0.8 F1200",
            "G1 X140.0 Y110.0 E0.8 F1200",
            "G1 X140.0 Y90.0 E0.8 F1200",
            "M625",
            "EXCLUDE_OBJECT_END NAME=bracket_right",
        ]
    lines += ["M104 S0", "M140 S0", "M84"]

    gc = tmp_path / "bambu_multi.gcode"
    gc.write_text("\n".join(lines) + "\n", encoding="utf-8")

    rep = check(gc, printer="p1s", material="petg")
    assert rep.passed, rep.to_dict()
    assert rep.metrics["gcode"]["multi_object"] is True
    assert rep.metrics["gcode"]["object_names"] == ["bracket_left", "bracket_right"]
    assert rep.metrics["gcode"]["tool_changes"] == 0

    analysis = parse_gcode(gc)
    assert analysis.multi_object is True
    assert analysis.has_start_gcode is True
    assert analysis.tool_changes == 0

    # Single-object Bambu file with both "; printing object" and M624 base64 does NOT double-count
    single_lines = [
        "G90",
        "M83",
        "G28 Z P0 T300",
        "; printing object solo.stl",
        "M624 c29sby5zdGw=",
        "G0 X100 Y100 Z0.2",
        "G1 X120 Y100 E1.0",
        "M625",
        "M84",
    ]
    solo = tmp_path / "solo.gcode"
    solo.write_text("\n".join(single_lines) + "\n", encoding="utf-8")
    solo_a = parse_gcode(solo)
    assert solo_a.object_names == ("solo.stl",)
    assert solo_a.multi_object is False


def test_gcode_exclusion_zone_p1s_vs_generic_and_purge_skip(tmp_path):
    assert PRINTER_PROFILES["p1s"].exclusion_zones_mm == ((0.0, 0.0, 18.0, 28.0),)
    assert PRINTER_PROFILES["x1c"].exclusion_zones_mm == ((0.0, 0.0, 18.0, 28.0),)
    assert PRINTER_PROFILES["generic"].exclusion_zones_mm == ()

    # Model printed inside Bambu front-left filament-cutter zone (0..18, 0..28)
    lines = ["G90", "M83", "G28", "M140 S50", "M104 S210", "; EXECUTABLE_BLOCK_START"]
    for i in range(4):
        z = round(0.2 + i * 0.2, 2)
        lines += [
            f";Z:{z}",
            ";TYPE:Outer wall",
            f"G0 X4.0 Y6.0 Z{z} F6000",
            "G1 X14.0 Y6.0 E0.5 F1200",
            "G1 X14.0 Y20.0 E0.5 F1200",
            "G1 X4.0 Y20.0 E0.5 F1200",
            "G1 X4.0 Y6.0 E0.5 F1200",
        ]
    lines += ["M104 S0", "M140 S0", "M84"]
    gc = tmp_path / "corner.gcode"
    gc.write_text("\n".join(lines) + "\n", encoding="utf-8")

    rep_p1s = check(gc, printer="p1s", material="petg")
    assert rep_p1s.by_check["G001"] is False
    g001 = next(f for f in rep_p1s.findings if f.rule == "G001")
    assert "exclusion zone" in g001.message
    assert g001.location is not None

    rep_x1c = check(gc, printer="x1c", material="petg")
    assert rep_x1c.by_check["G001"] is False

    rep_gen = check(gc, printer="generic", material="petg")
    assert rep_gen.by_check["G001"] is True

    # Start-gcode purge line in (2..16, 2..2, Z=0.2) BEFORE EXECUTABLE_BLOCK_START must NOT false-positive
    purge_lines = [
        "G90",
        "M83",
        "; MACHINE_START_GCODE",
        "G28",
        "M140 S50",
        "M104 S210",
        "G0 X2.0 Y2.0 Z0.2 F6000",
        "G1 X16.0 Y2.0 E2.0 F1000",
        "; EXECUTABLE_BLOCK_START",
    ]
    for i in range(4):
        z = round(0.2 + i * 0.2, 2)
        purge_lines += [
            f";Z:{z}",
            ";TYPE:Outer wall",
            f"G0 X100.0 Y100.0 Z{z} F6000",
            "G1 X130.0 Y100.0 E1.0 F1200",
            "G1 X130.0 Y130.0 E1.0 F1200",
            "G1 X100.0 Y130.0 E1.0 F1200",
            "G1 X100.0 Y100.0 E1.0 F1200",
        ]
    purge_lines += ["M104 S0", "M140 S0", "M84"]
    purge_gc = tmp_path / "purge_ok.gcode"
    purge_gc.write_text("\n".join(purge_lines) + "\n", encoding="utf-8")
    assert check(purge_gc, printer="p1s", material="petg").by_check["G001"] is True

    # Custom TOML [printer] exclusion_zones_mm override
    prof_toml = tmp_path / "custom_excl.toml"
    prof_toml.write_text(
        '[printer]\nbase = "generic"\nname = "zoned_custom"\n'
        "exclusion_zones_mm = [[95.0, 95.0, 140.0, 140.0]]\n",
        encoding="utf-8",
    )
    custom_prof = resolve_profile(printer=None, material="petg", profile_file=prof_toml)
    assert custom_prof.exclusion_zones_mm == ((95.0, 95.0, 140.0, 140.0),)
    assert check(purge_gc, profile_file=prof_toml).by_check["G001"] is False


def test_gcode_G007_non_planar_and_spiral_vase_and_catalog(tmp_path, capsys):
    assert "G007" in RULE_CATALOG
    assert RULE_CATALOG["G007"].tier == 2
    assert RULE_CATALOG["G007"].severity == "warning"

    assert cli_main(["rules"]) == 0
    assert "G007" in capsys.readouterr().out

    # 1. Normal planar layers -> no G007 warning
    planar_lines = ["G90", "M83", "G28", "M140 S50", "M104 S210", "; EXECUTABLE_BLOCK_START"]
    for i in range(4):
        z = round(0.2 + i * 0.2, 2)
        planar_lines += [
            f";Z:{z}",
            ";TYPE:Outer wall",
            f"G0 X100.0 Y100.0 Z{z} F6000",
            "G1 X130.0 Y100.0 E1.0 F1200",
            "G1 X130.0 Y130.0 E1.0 F1200",
            "G1 X100.0 Y130.0 E1.0 F1200",
            "G1 X100.0 Y100.0 E1.0 F1200",
        ]
    planar_lines += ["M104 S0", "M140 S0", "M84"]
    planar_gc = tmp_path / "planar.gcode"
    planar_gc.write_text("\n".join(planar_lines) + "\n", encoding="utf-8")
    rep_planar = check(planar_gc, printer="p1s", material="petg")
    assert rep_planar.passed and rep_planar.passed_strict
    assert not any(f.rule == "G007" for f in rep_planar.findings)

    # 2. Simultaneous XYZ non-planar extrusion moves on top of planar base -> G007 warning (fails --strict)
    np_lines = [
        "G90",
        "M83",
        "G28",
        "M140 S50",
        "M104 S210",
        "; EXECUTABLE_BLOCK_START",
        ";Z:0.2",
        ";TYPE:Outer wall",
        "G0 X100.0 Y100.0 Z0.2 F6000",
        "G1 X160.0 Y100.0 E2.0 F1200",
        ";Z:0.4",
        "G0 X100.0 Y100.0 Z0.4 F6000",
        "G1 X160.0 Y100.0 E2.0 F1200",
        ";Z:0.6",
        "G0 X100.0 Y100.0 Z0.6 F6000",
        "G1 X120.0 Y100.0 E0.8 F1200",
        "G1 X140.0 Y100.0 Z1.0 E1.0 F1200",  # +0.4 mm Z climb over 20 mm XY
        "G1 X160.0 Y100.0 Z0.6 E1.0 F1200",  # -0.4 mm Z drop over 20 mm XY
        "M104 S0",
        "M140 S0",
        "M84",
    ]
    np_gc = tmp_path / "nonplanar.gcode"
    np_gc.write_text("\n".join(np_lines) + "\n", encoding="utf-8")
    rep_np = check(np_gc, printer="p1s", material="petg")
    assert rep_np.passed is True
    assert rep_np.passed_strict is False
    g007 = next(w for w in rep_np.warnings if w.rule == "G007")
    assert not g007.ok
    assert g007.tier == 2
    assert g007.severity == "warning"
    assert g007.value == 2.0
    assert "nozzle/fan-shroud clearance" in g007.message
    assert "0.40 mm" in g007.message

    # 3. Spiral vase mode (comment in footer, as slicers emit) is exempt from G007
    vase_lines = np_lines + ["; spiral_vase = 1"]
    vase_gc = tmp_path / "vase.gcode"
    vase_gc.write_text("\n".join(vase_lines) + "\n", encoding="utf-8")
    findings_vase, analysis_vase = check_gcode(vase_gc, resolve_profile("p1s", "petg"))
    assert analysis_vase.spiral_vase is True
    assert not any(f.rule == "G007" for f in findings_vase)


# --- 4. curved_face probe max_residual_mm ----------------------------------


def _arc_topped_prism(radius: float, half_span: float, depth_y: float, base_h: float, segments: int) -> trimesh.Trimesh:
    """Build a watertight prism with a flat bottom at Z=0 and a circular-arc top of `segments` chords."""
    half_ang = math.asin(half_span / radius)
    thetas = np.linspace(-half_ang, half_ang, segments + 1)
    xs = radius * np.sin(thetas)
    zs = base_h + (radius * np.cos(thetas) - radius * math.cos(half_ang))
    # 2D profile in XZ (counter-clockwise): bottom-left -> bottom-right -> top arc right-to-left
    pts_2d = [(float(xs[0]), 0.0), (float(xs[-1]), 0.0)]
    for x, z in zip(xs[::-1], zs[::-1], strict=True):
        pts_2d.append((float(x), float(z)))
    from shapely.geometry import Polygon

    poly = Polygon(pts_2d)
    mesh = trimesh.creation.extrude_polygon(poly, height=depth_y)
    # extrude_polygon extrudes along +Z from XY; map (X, Y_profile, Z_extrude) -> (X, Z_extrude, Y_profile)
    mesh.apply_transform(trimesh.transformations.rotation_matrix(math.radians(90.0), [1, 0, 0]))
    return _seat(mesh)


def test_curved_face_max_residual_catches_coarse_and_passes_smooth(tmp_path):
    coarse = _arc_topped_prism(radius=80.0, half_span=40.0, depth_y=30.0, base_h=10.0, segments=4)
    smooth = _arc_topped_prism(radius=80.0, half_span=40.0, depth_y=30.0, base_h=10.0, segments=36)

    coarse_dir = _write_sub(tmp_path / "coarse", {"arc.stl": coarse})
    smooth_dir = _write_sub(tmp_path / "smooth", {"arc.stl": smooth})

    # Without max_residual_mm, both meshes match R=80 mm and sagitta
    pr_basic = Probe(
        "curved_face",
        None,
        {"face": "+z", "bend_axis": "x", "radius_mm": 80.0, "min_sagitta_mm": 5.0, "band_mm": 15.0},
    )
    assert check(coarse_dir, _brief(probes=(pr_basic,))).by_check["curved_face"] is True
    assert check(smooth_dir, _brief(probes=(pr_basic,))).by_check["curved_face"] is True

    # With max_residual_mm=0.1, coarse 4-segment mesh (~0.69 mm chordal flat spots) fails and smooth 36-segment passes
    pr_strict = Probe(
        "curved_face",
        None,
        {
            "face": "+z",
            "bend_axis": "x",
            "radius_mm": 80.0,
            "min_sagitta_mm": 5.0,
            "band_mm": 15.0,
            "max_residual_mm": 0.1,
        },
    )
    rep_coarse = check(coarse_dir, _brief(probes=(pr_strict,)))
    assert rep_coarse.by_check["curved_face"] is False
    cf_fail = next(f for f in rep_coarse.findings if f.rule == "curved_face")
    assert "max_residual" in cf_fail.message
    assert cf_fail.value is not None and cf_fail.value > 0.5

    rep_smooth = check(smooth_dir, _brief(probes=(pr_strict,)))
    assert rep_smooth.by_check["curved_face"] is True
    cf_pass = next(f for f in rep_smooth.findings if f.rule == "curved_face")
    assert "max_residual" in cf_pass.message
