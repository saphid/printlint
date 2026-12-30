"""v0.6 field-feedback fixes: --version, --max-faces, P003 hints, real object names, --plate, orient transforms,
render failure markers, P009 inter-body clearance and the G010-G013 AMS/plate preflight rules."""

from __future__ import annotations

import json
import tomllib
import zipfile
from pathlib import Path

import numpy as np
import pytest
import trimesh
from PIL import Image

from printlint import __version__, check, face_cap, inspect_target, parse_gcode
from printlint.cli import main as cli_main
from printlint.geometry import load_mesh_objects_strict, suggest_print_orientations
from printlint.mcp_server import call_tool
from printlint.orient import orient
from printlint.render import markers_from_findings, render

ROOT = Path(__file__).resolve().parents[1]


# --- helpers ---------------------------------------------------------------


def _box(sx: float, sy: float, sz: float, at: tuple[float, float, float] = (0.0, 0.0, 0.0)) -> trimesh.Trimesh:
    m = trimesh.creation.box((sx, sy, sz))
    m.apply_translation((at[0], at[1], at[2] + sz / 2))
    return m


def _bambu_plate(
    *,
    layers: int = 5,
    layer_h: float = 0.2,
    box: tuple[float, float, float, float] = (100.0, 100.0, 130.0, 130.0),
    bed_temp: int = 55,
    config: dict[str, str] | None = None,
    label_ids: tuple[str, ...] = (),
    tool_flushes: int = 0,
    flush_e: float = 40.0,
    brim: bool = False,
) -> str:
    x0, y0, x1, y1 = box
    lines = ["; HEADER_BLOCK_START", "; HEADER_BLOCK_END", "; CONFIG_BLOCK_START"]
    for k, v in (config or {}).items():
        lines.append(f"; {k} = {v}")
    lines += ["; CONFIG_BLOCK_END", "; EXECUTABLE_BLOCK_START", "G90", "M83", "; MACHINE_START_GCODE", "G28"]
    lines += [f"M140 S{bed_temp}", "M104 S220", "T0", "; FLUSH_START", "G1 X-20 Y10 E30 F300", "; FLUSH_END"]
    lines.append("; MACHINE_START_GCODE_END")
    for i in range(layers):
        z = round((i + 1) * layer_h, 2)
        lines += ["; CHANGE_LAYER", f"; Z_HEIGHT: {z:g}", f"; LAYER_HEIGHT: {layer_h:g}"]
        if i == 0 and brim:
            lines.append("; FEATURE: Brim")
            for off in (0.5, 1.0, 1.5):  # brim loops start at the part edge
                a0, b0, a1, b1 = x0 - off, y0 - off, x1 + off, y1 + off
                lines += [f"G1 X{a0:g} Y{b0:g} Z{z:g} F6000", f"G1 X{a1:g} Y{b0:g} E.5", f"G1 X{a1:g} Y{b1:g} E.5",
                          f"G1 X{a0:g} Y{b1:g} E.5", f"G1 X{a0:g} Y{b0:g} E.5"]
        for lid in label_ids or ("",):
            if lid:
                lines += [f"; start printing object, unique label id: {lid}", "M624 AQAAAAAAAAA="]
            lines += [
                "; FEATURE: Outer wall",
                f"G1 X{x0} Y{y0} Z{z:g} F6000",
                f"G1 X{x1} Y{y0} E1.0 F1200",
                f"G1 X{x1} Y{y1} E1.0 F1200",
                f"G1 X{x0} Y{y1} E1.0 F1200",
                f"G1 X{x0} Y{y0} E1.0 F1200",
            ]
            if lid:
                lines.append("M625")
        if i < tool_flushes:
            # AMS tool change: flush happens off-part at the purge chute
            lines += [f"T{(i + 1) % 2}", "; FLUSH_START", f"G1 X-30 Y{200 + i} E{flush_e} F300", "; FLUSH_END"]
    lines += ["; MACHINE_END_GCODE", "M104 S0", "M140 S0", "M84", "; EXECUTABLE_BLOCK_END"]
    return "\n".join(lines) + "\n"


def _slice_info(plates: list[str]) -> str:
    return '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n' + "\n".join(plates) + "\n</config>\n"


def _plate_xml(index: int, filaments: str, objects: str = "", weight: float = 10.0) -> str:
    return (
        f'  <plate>\n    <metadata key="index" value="{index}"/>\n    <metadata key="printer_model_id" value="N7"/>\n'
        f'    <metadata key="nozzle_diameters" value="0.4"/>\n    <metadata key="weight" value="{weight}"/>\n'
        f"    {objects}\n    {filaments}\n  </plate>"
    )


def _write_3mf(path: Path, plates: dict[str, str], slice_info: str | None = None) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for member, text in plates.items():
            zf.writestr(member, text)
        if slice_info is not None:
            zf.writestr("Metadata/slice_info.config", slice_info)
    return path


def _findings(rep, rule):
    return [f for f in rep.findings if f.rule == rule]


# --- --version / __version__ -------------------------------------------------


def test_version_flag_and_module_version_match_pyproject(capsys):
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert __version__ == pyproject
    with pytest.raises(SystemExit) as ei:
        cli_main(["--version"])
    assert ei.value.code == 0
    assert capsys.readouterr().out.strip() == f"printlint {pyproject}"


# --- --max-faces --------------------------------------------------------------


def test_max_faces_override_is_scoped_and_reaches_cli(tmp_path, monkeypatch, capsys):
    import printlint.geometry as geom_mod

    stl = tmp_path / "ball.stl"
    trimesh.creation.icosphere(subdivisions=2, radius=10).export(stl)  # 320 faces
    monkeypatch.setattr(geom_mod, "MAX_MESH_FACES", 100)
    with pytest.raises(ValueError, match="raise with --max-faces"):
        load_mesh_objects_strict(stl)
    with face_cap(1000):
        assert len(load_mesh_objects_strict(stl)[0][1].faces) == 320
    with pytest.raises(ValueError, match="face cap"):  # override does not leak past the block
        load_mesh_objects_strict(stl)

    assert cli_main(["check", str(stl), "--json"]) == 1
    rep = json.loads(capsys.readouterr().out)
    assert rep["checks"]["M001"] is False
    cli_main(["check", str(stl), "--max-faces", "1000", "--json"])
    assert json.loads(capsys.readouterr().out)["checks"]["M001"] is True
    assert cli_main(["check", str(stl), "--max-faces", "0"]) == 2
    with pytest.raises(ValueError):
        with face_cap(-5):
            pass


# --- P003 hint on every failure -----------------------------------------------


def test_p003_hint_present_for_sunk_and_low_contact_parts(tmp_path):
    sunk = tmp_path / "sunk.stl"
    _box(30, 30, 10, at=(0, 0, -18.7)).export(sunk)
    f = next(x for x in check(sunk).findings if x.rule == "P003" and not x.ok)
    assert f.hint is not None
    assert f.hint["z_min_mm"] == -18.7 and f.hint["translate_z_mm"] == 18.7

    # Upside-down T standing on a 4x4 mm stem: hint carries a ready-to-apply flip
    tee = trimesh.util.concatenate([_box(40, 10, 5, at=(0, 0, 20)), _box(4, 4, 20)])
    tee_p = tmp_path / "tee.stl"
    tee.export(tee_p)
    f = next(x for x in check(tee_p).findings if x.rule == "P003" and not x.ok)
    assert f.hint["bed_contact_mm2"] == 16.0 and f.hint["min_contact_mm2"] > 16.0
    sug = f.hint["suggested_orientation"]
    assert sug["normal"] == [0.0, 0.0, 1.0] and sug["bed_contact_mm2"] >= 399.0
    moved = tee.copy()
    moved.apply_transform(np.asarray(sug["transform"]))
    assert abs(float(moved.bounds[0][2])) < 1e-6


# --- orientation transform + orient ------------------------------------------


def test_orientation_pose_fields_are_consistent_and_place_part_on_bed():
    m = trimesh.util.concatenate([_box(40, 10, 5, at=(0, 0, 20)), _box(10, 10, 20)])
    m.apply_translation((50, 30, 0))
    xy0 = m.bounds.mean(axis=0)[:2]
    for o in suggest_print_orientations(m):
        t = np.asarray(o.transform)
        r = np.asarray(o.rotation_matrix)
        assert np.allclose(t[:3, :3], r) and np.allclose(t[:3, 3], o.translation_mm)
        eul = trimesh.transformations.euler_matrix(*np.radians(o.euler_xyz_deg), "sxyz")[:3, :3]
        quat = trimesh.transformations.quaternion_matrix(o.quaternion_wxyz)[:3, :3]
        assert np.allclose(eul, r, atol=1e-5) and np.allclose(quat, r, atol=1e-5)
        assert np.allclose(r @ np.asarray(o.normal), [0, 0, -1], atol=1e-5)
        mm = m.copy()
        mm.apply_transform(t)
        assert abs(float(mm.bounds[0][2])) < 1e-6
        assert np.allclose(mm.bounds.mean(axis=0)[:2], xy0, atol=1e-4)


def test_orient_cli_and_mcp_write_reoriented_mesh(tmp_path, capsys):
    src = tmp_path / "tee.stl"
    trimesh.util.concatenate([_box(40, 10, 5, at=(0, 0, 20)), _box(10, 10, 20)]).export(src)
    out = tmp_path / "tee_flat.stl"
    assert cli_main(["orient", str(src), "-o", str(out), "--json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert res["chosen"]["improves_current"] and res["chosen"]["unsupported_overhang_mm2"] == 0.0
    assert Path(res["out"]) == out.resolve()
    written = trimesh.load(out)
    assert abs(float(written.bounds[0][2])) < 1e-6
    assert float(written.area) == pytest.approx(float(trimesh.load(src).area))

    assert cli_main(["orient", str(src), "-o", str(tmp_path / "x.step")]) == 2
    assert cli_main(["orient", str(src), "--index", "99"]) == 2

    mcp = call_tool("printlint_orient", {"target": str(src), "index": 1})
    assert mcp["index"] == 1 and mcp["out"] is None and len(mcp["suggestions"]) >= 2
    assert orient(src)["chosen"] == res["chosen"]


# --- render failure markers ---------------------------------------------------


def test_render_from_check_and_annotate_mark_failing_locations(tmp_path, capsys):
    tee = tmp_path / "tee.stl"
    trimesh.util.concatenate([_box(40, 10, 5, at=(0, 0, 20)), _box(10, 10, 20)]).export(tee)
    rep = check(tee)
    marks = markers_from_findings(rep.findings)
    assert marks and all(m.location for m in marks)
    assert {m.rule for m in marks} <= {f.rule for f in rep.findings if not f.ok and f.location is not None}
    # dict findings from `check --json` work the same, passing/located-less ones are skipped
    assert markers_from_findings(rep.to_dict()["findings"]) == marks
    assert markers_from_findings([{"rule": "P005", "ok": True, "location": [0, 0, 0]}, {"rule": "X", "ok": False}]) == []

    plain = render(tee, tmp_path / "plain.png")
    marked = render(tee, tmp_path / "marked.png", findings=rep.findings)
    a = np.asarray(Image.open(plain).convert("RGB")).astype(int)
    b = np.asarray(Image.open(marked).convert("RGB")).astype(int)
    red = np.array([239, 68, 68])
    assert (np.abs(b - red).sum(axis=2) < 10).sum() > (np.abs(a - red).sum(axis=2) < 10).sum() + 50

    report = tmp_path / "rep.json"
    report.write_text(json.dumps(rep.to_dict()), encoding="utf-8")
    assert cli_main(["render", str(tee), "--annotate", str(report), "-o", str(tmp_path / "ann.png")]) == 0
    assert cli_main(["render", str(tee), "--from-check", "-o", str(tmp_path / "fc.png")]) == 0
    capsys.readouterr()
    payload = call_tool("printlint_render", {"target": str(tee), "out": str(tmp_path / "m.png"), "from_check": True})
    assert payload["markers"] == len(marks)


def test_markers_follow_plate_layout_for_multi_file_submissions(tmp_path):
    from printlint.render import _layout_plate_groups, _marker_shift

    a, b = _box(10, 10, 10), _box(10, 10, 10, at=(200, 0, 0))
    shifts: dict[str, np.ndarray] = {}
    placed = _layout_plate_groups([("a.stl", [("a", a)]), ("b.stl", [("b", b)])], shifts_out=shifts)
    for name, m in placed:
        src = a if name == "a.stl" else b
        assert np.allclose(src.bounds + _marker_shift(name, shifts), m.bounds)
    assert _marker_shift("b.stl::obj", shifts) is shifts["b.stl"]
    assert _marker_shift("c.stl", shifts) is None


# --- P009 inter-body clearance --------------------------------------------------


@pytest.mark.parametrize("gap,ok", [(0.10, False), (0.30, True)])
def test_p009_flags_bodies_closer_than_min_clearance(tmp_path, gap, ok):
    f = tmp_path / f"pair_{gap}.stl"
    trimesh.util.concatenate([_box(20, 20, 10), _box(20, 20, 10, at=(20 + gap, 0, 0))]).export(f)
    rep = check(f, printer="p2s")
    p009 = _findings(rep, "P009")
    assert p009 and all(x.ok is ok for x in p009)
    if not ok:
        bad = p009[0]
        assert bad.severity == "error" and bad.hint["gap_mm"] == pytest.approx(gap, abs=0.02)
        assert bad.hint["min_clearance_mm"] == 0.2 and bad.location is not None
        assert rep.by_check["P009"] is False
        adv = _findings(check(f, printer="p2s", mode="advisory"), "P009")
        assert adv[0].severity == "error"


def test_p009_ignores_single_bodies_and_touching_shells_and_covers_3mf_objects(tmp_path):
    single = tmp_path / "one.stl"
    _box(20, 20, 10).export(single)
    assert not _findings(check(single), "P009")
    touching = tmp_path / "touch.stl"
    trimesh.util.concatenate([_box(20, 20, 10), _box(20, 20, 10, at=(20, 0, 0))]).export(touching)
    assert all(x.ok for x in _findings(check(touching), "P009"))

    from test_3mf_and_advisory import write_3mf  # lxml-free 3MF writer

    mf = write_3mf(tmp_path / "hinge.3mf", [("hinge_leaf", _box(20, 20, 10)), ("hinge_pin", _box(20, 20, 10, at=(20.12, 0, 0)))])
    bad = [x for x in _findings(check(mf), "P009") if not x.ok]
    assert bad and set(bad[0].hint["bodies"]) == {"hinge_leaf", "hinge_pin"}


# --- G-code: object names, --plate, flush parsing ----------------------------------


def test_gcode_object_names_resolve_label_ids_not_base64(tmp_path):
    info = _plate_xml(
        1,
        '<filament id="1" type="PLA" color="#000000" used_g="10"/>',
        '<object identify_id="8" name="hinge_leaf.stl" skipped="false"/>'
        '<object identify_id="12" name="hinge_pin.stl" skipped="false"/>',
    )
    job = _write_3mf(
        tmp_path / "named.gcode.3mf",
        {"Metadata/plate_1.gcode": _bambu_plate(label_ids=("8", "12"))},
        _slice_info([info]),
    )
    a = parse_gcode(job)
    assert a.object_names == ("hinge_leaf.stl", "hinge_pin.stl")

    # No label ids / slice_info: decode single-object M624 bitmasks, drop multi-object masks, never show base64
    raw = "\n".join(
        ["G90", "M83", "; CHANGE_LAYER", "; Z_HEIGHT: 0.2", "M624 BwAAAAAAAAA=", "M624 AQAAAAAAAAA=", "G1 X1 Y1 Z0.2 E1",
         "M625", "M624 BAAAAAAAAAA=", "G1 X5 Y5 E1", "M625"]
    )
    plain = tmp_path / "masks.gcode"
    plain.write_text(raw + "\n", encoding="utf-8")
    assert parse_gcode(plain).object_names == ("object_0", "object_2")


def test_plate_flag_checks_one_plate_and_rejects_bad_targets(tmp_path, capsys):
    job = _write_3mf(
        tmp_path / "job.gcode.3mf",
        {"Metadata/plate_1.gcode": _bambu_plate(layers=5), "Metadata/plate_2.gcode": _bambu_plate(layers=7)},
    )
    full = check(job, printer="p2s")
    assert full.metrics["gcode"]["plate_count"] == 2
    only2 = check(job, printer="p2s", plate=2)
    assert only2.metrics["gcode"]["layer_count"] == 7 and only2.metrics["gcode"]["plate_count"] == 1
    assert inspect_target(job, plate=1)["gcode"]["layer_count"] == 5

    assert cli_main(["check", str(job), "--plate", "2", "--printer", "p2s", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["metrics"]["gcode"]["layer_count"] == 7
    assert cli_main(["check", str(job), "--plate", "3"]) == 2
    assert "plates: 1, 2" in capsys.readouterr().err
    stl = tmp_path / "b.stl"
    _box(10, 10, 10).export(stl)
    assert cli_main(["check", str(stl), "--plate", "1"]) == 2
    assert cli_main(["render", str(job), "--plate", "2", "-o", str(tmp_path / "p2.png")]) == 0
    assert call_tool("printlint_inspect", {"target": str(job), "plate": 2})["gcode"]["layer_count"] == 7
    with pytest.raises(ValueError):
        call_tool("printlint_check", {"target": str(job), "plate": "2"})


def test_flush_moves_are_measured_and_kept_out_of_layers(tmp_path):
    gc = tmp_path / "ams.gcode"
    gc.write_text(_bambu_plate(layers=6, tool_flushes=3, flush_e=50.0), encoding="utf-8")
    a = parse_gcode(gc)
    assert a.flush_mm == 150.0  # start-gcode flush before layer 1 is not tool-change waste
    assert a.flush_g == pytest.approx(150.0 * np.pi * 0.875**2 * 1.24 / 1000, abs=0.01)
    assert a.layer_count == 6
    assert all(s.x0 >= 0 and s.x1 >= 0 for s in a.segments if s.in_model_block)  # purge chute moves dropped
    rep = check(gc, printer="p2s", multicolor=True)
    assert all(f.ok for f in _findings(rep, "G003"))


# --- G010-G013 preflight ------------------------------------------------------------


def _job_with_filaments(tmp_path: Path, name: str, filaments: str) -> Path:
    return _write_3mf(tmp_path / name, {"Metadata/plate_1.gcode": _bambu_plate()}, _slice_info([_plate_xml(1, filaments)]))


def test_g010_mixed_materials_flags_model_mixes_but_not_support_interfaces(tmp_path):
    mix = _job_with_filaments(
        tmp_path,
        "mix.gcode.3mf",
        '<filament id="1" type="PLA" used_g="5" used_for_object="true" used_for_support="false"/>'
        '<filament id="2" type="PETG" used_g="5" used_for_object="true" used_for_support="false"/>',
    )
    g010 = _findings(check(mix, printer="p2s", multicolor=True), "G010")
    assert len(g010) == 1 and g010[0].ok is False and g010[0].severity == "warning"
    assert g010[0].hint["incompatible_pairs"] == [["PETG", "PLA"]]

    iface = _job_with_filaments(
        tmp_path,
        "iface.gcode.3mf",
        '<filament id="1" type="PLA" used_g="5" used_for_object="true" used_for_support="false"/>'
        '<filament id="2" type="PETG" used_g="1" used_for_object="false" used_for_support="true"/>',
    )
    g010 = _findings(check(iface, printer="p2s", multicolor=True), "G010")
    assert len(g010) == 1 and g010[0].ok is True

    tpu = _job_with_filaments(
        tmp_path,
        "tpu.gcode.3mf",
        '<filament id="1" type="PLA" used_g="5"/><filament id="2" type="TPU" used_g="5"/>',
    )
    assert all(f.ok for f in _findings(check(tpu, printer="p2s", multicolor=True), "G010"))
    single = _job_with_filaments(tmp_path, "single.gcode.3mf", '<filament id="1" type="PLA" used_g="5"/>')
    assert not _findings(check(single, printer="p2s"), "G010")


def test_g011_flush_waste_vs_model_mass(tmp_path):
    fils = '<filament id="1" type="PLA" used_g="6"/><filament id="2" type="PLA" used_g="6"/>'
    heavy = _write_3mf(
        tmp_path / "heavy.gcode.3mf",
        {"Metadata/plate_1.gcode": _bambu_plate(layers=6, tool_flushes=5, flush_e=600.0)},
        _slice_info([_plate_xml(1, fils, weight=12.0)]),
    )
    g011 = _findings(check(heavy, printer="p2s"), "G011")
    assert len(g011) == 1 and g011[0].ok is False
    assert g011[0].hint["flush_g"] > g011[0].hint["model_g"] and g011[0].hint["tool_changes"] == 5

    light = _write_3mf(
        tmp_path / "light.gcode.3mf",
        {"Metadata/plate_1.gcode": _bambu_plate(layers=6, tool_flushes=1, flush_e=20.0)},
        _slice_info([_plate_xml(1, fils, weight=12.0)]),
    )
    g011 = _findings(check(light, printer="p2s"), "G011")
    assert len(g011) == 1 and g011[0].ok is True


def test_g012_bed_type_release_agent_unrated_plate_and_temperature(tmp_path):
    petg = '<filament id="1" type="PETG" used_g="5"/>'
    cfg_cool = {"curr_bed_type": "Cool Plate", "cool_plate_temp": "0", "textured_plate_temp": "70"}
    cool = _write_3mf(
        tmp_path / "cool.gcode.3mf",
        {"Metadata/plate_1.gcode": _bambu_plate(config=cfg_cool, bed_temp=70)},
        _slice_info([_plate_xml(1, petg)]),
    )
    g012 = _findings(check(cool, printer="p2s", material="petg"), "G012")
    assert len(g012) == 1 and not g012[0].ok
    assert "not rated" in g012[0].message and "glue stick" in g012[0].message
    assert g012[0].hint["unrated_materials"] == ["PETG"]

    cfg_tex = {"curr_bed_type": "Textured PEI Plate", "textured_plate_temp": "70", "textured_plate_temp_initial_layer": "70"}
    good = _write_3mf(
        tmp_path / "tex.gcode.3mf",
        {"Metadata/plate_1.gcode": _bambu_plate(config=cfg_tex, bed_temp=70)},
        _slice_info([_plate_xml(1, petg)]),
    )
    assert [f.ok for f in _findings(check(good, printer="p2s", material="petg"), "G012")] == [True]
    hot = _write_3mf(
        tmp_path / "hot.gcode.3mf",
        {"Metadata/plate_1.gcode": _bambu_plate(config=cfg_tex, bed_temp=100)},
        _slice_info([_plate_xml(1, petg)]),
    )
    g012 = _findings(check(hot, printer="p2s", material="petg"), "G012")
    assert not g012[0].ok and "bed set to 100" in g012[0].message


def test_g013_brim_needed_for_slender_tower(tmp_path):
    tower = {"layers": 150, "box": (100.0, 100.0, 104.0, 104.0)}  # 4 x 4 mm base, 30 mm tall
    no_brim = tmp_path / "tower.gcode"
    no_brim.write_text(_bambu_plate(**tower), encoding="utf-8")
    g013 = _findings(check(no_brim, printer="p2s"), "G013")
    assert len(g013) == 1 and not g013[0].ok and g013[0].location is not None
    assert g013[0].hint["height_mm"] == pytest.approx(30.0) and g013[0].hint["base_min_width_mm"] < 6.0

    with_brim = tmp_path / "tower_brim.gcode"
    with_brim.write_text(_bambu_plate(brim=True, **tower), encoding="utf-8")
    assert [f.ok for f in _findings(check(with_brim, printer="p2s"), "G013")] == [True]
    assert parse_gcode(with_brim).brim_present

    squat = tmp_path / "squat.gcode"
    squat.write_text(_bambu_plate(layers=50), encoding="utf-8")
    assert not _findings(check(squat, printer="p2s"), "G013")


# --- review round 1 regressions ----------------------------------------------------


def test_orient_writes_3mf_keeping_objects_and_names(tmp_path, capsys):
    """`.3mf` output (stdlib writer, no lxml) keeps each object and its name, re-oriented onto the bed."""
    import xml.etree.ElementTree as ET

    from printlint.geometry import write_3mf_objects

    src = tmp_path / "pair.3mf"
    write_3mf_objects(src, [("bar & <hinge>", _box(40, 4, 10)), ("pin", _box(40, 4, 10, at=(0, 20, 0)))])
    out = tmp_path / "pair_oriented.3mf"
    res = orient(src, out)
    assert res["out"] == str(out.resolve())

    objs = load_mesh_objects_strict(out)
    assert sorted(n for n, _ in objs) == ["bar & <hinge>", "pin"]
    assert all(m.is_watertight for _, m in objs)
    assert min(float(m.bounds[0][2]) for _, m in objs) == pytest.approx(0.0, abs=1e-4)
    tf = np.asarray(res["chosen"]["transform"])
    want = {"bar & <hinge>": _box(40, 4, 10), "pin": _box(40, 4, 10, at=(0, 20, 0))}
    for name, m in objs:  # each object is the source object moved by the chosen transform
        assert np.allclose(m.bounds, want[name].apply_transform(tf).bounds, atol=1e-4)
    with zipfile.ZipFile(out) as zf:  # a 3MF Core package: content types, root relationship, model in mm
        assert {"[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model"} <= set(zf.namelist())
        assert "/3D/3dmodel.model" in zf.read("_rels/.rels").decode()
        model = ET.fromstring(zf.read("3D/3dmodel.model"))
    ns = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
    assert model.tag == f"{ns}model" and model.get("unit") == "millimeter"
    assert len(model.findall(f"{ns}resources/{ns}object")) == 2 and len(model.findall(f"{ns}build/{ns}item")) == 2

    # 9 significant digits: a 0.0004 mm step at x = 1234.5678 survives (6 digits lost it), control chars are dropped
    far = _box(0.0004, 5, 5, at=(1234.5678, 0, 0))
    write_3mf_objects(tmp_path / "far.3mf", [("a\x01b", far)])
    (name, back), = load_mesh_objects_strict(tmp_path / "far.3mf")
    assert name == "ab" and back.is_watertight and np.allclose(back.bounds, far.bounds, atol=1e-6, rtol=0)
    with pytest.raises(ValueError, match="no triangles"):
        write_3mf_objects(tmp_path / "empty.3mf", [("e", trimesh.Trimesh())])
    assert not (tmp_path / "empty.3mf").exists() and not list(tmp_path.glob("*.tmp"))

    assert cli_main(["orient", str(src), "-o", str(tmp_path / "cli.3mf")]) == 0
    assert call_tool("printlint_orient", {"target": str(src), "out": str(tmp_path / "mcp.3mf")})["out"]
    assert cli_main(["orient", str(src), "-o", str(tmp_path / "bad.amf")]) == 2
    assert "orient error" in capsys.readouterr().err


def test_multiplate_render_only_draws_markers_for_the_drawn_plate(tmp_path, monkeypatch):
    import printlint.render as render_mod

    tower = _bambu_plate(layers=150, box=(100.0, 100.0, 104.0, 104.0))
    job = _write_3mf(tmp_path / "two.gcode.3mf", {"Metadata/plate_1.gcode": _bambu_plate(), "Metadata/plate_2.gcode": tower})
    findings = check(job, printer="p2s").findings
    assert any(f.rule == "G013" and not f.ok and f.part == "two.gcode.3mf:plate_2" for f in findings)

    drawn: list[list[str]] = []
    real = render_mod._draw_markers
    monkeypatch.setattr(render_mod, "_draw_markers", lambda d, pts, **kw: drawn.append([m.rule for m, _ in pts]) or real(d, pts, **kw))
    render(job, tmp_path / "p1.png", findings=findings)  # draws plate_1: plate_2's G013 must not appear
    assert all("G013" not in rules for rules in drawn)
    drawn.clear()
    render(job, tmp_path / "p2.png", plate=2, findings=findings)
    assert drawn and all("G013" in rules for rules in drawn)


def test_flush_marker_in_config_echo_does_not_swallow_layers(tmp_path):
    lines = ["; CONFIG_BLOCK_START", "; change_filament_gcode = M620 S[next_extruder]A\\n; FLUSH_START\\nG1 E10\\n; FLUSH_END", "; CONFIG_BLOCK_END", "G90", "M83"]
    for i in range(5):
        z = round(0.2 * (i + 1), 2)
        lines += [f";Z:{z:g}", ";TYPE:Outer wall", f"G1 X10 Y10 Z{z:g} F6000", "G1 X40 Y10 E1", "G1 X40 Y40 E1", "G1 X10 Y40 E1", "G1 X10 Y10 E1"]
    gc = tmp_path / "echo.gcode"
    gc.write_text("\n".join(lines) + "\n", encoding="utf-8")
    a = parse_gcode(gc)
    assert a.layer_count == 5 and len(a.segments) == 20 and a.flush_mm == 0.0


def test_g010_without_usage_attributes_advises_instead_of_failing(tmp_path):
    job = _job_with_filaments(
        tmp_path, "nousage.gcode.3mf", '<filament id="1" type="PLA" used_g="5"/><filament id="2" type="PETG" used_g="1"/>'
    )
    g010 = _findings(check(job, printer="p2s", multicolor=True), "G010")
    assert len(g010) == 1 and g010[0].ok is True and g010[0].hint["usage_unknown"] is True


def test_g012_release_agent_advice_passes_with_hint(tmp_path):
    cfg = {"curr_bed_type": "Smooth PEI Plate", "hot_plate_temp": "70", "hot_plate_temp_initial_layer": "70"}
    job = _write_3mf(
        tmp_path / "smooth.gcode.3mf",
        {"Metadata/plate_1.gcode": _bambu_plate(config=cfg, bed_temp=70)},
        _slice_info([_plate_xml(1, '<filament id="1" type="PETG" used_g="5"/>')]),
    )
    g012 = _findings(check(job, printer="p2s", material="petg"), "G012")
    assert len(g012) == 1 and g012[0].ok is True
    assert g012[0].hint["release_agent"] == "glue stick" and "glue stick" in g012[0].message


def test_g013_table_on_legs_is_one_body_not_four_slender_towers(tmp_path):
    lines = ["G90", "M83", "; EXECUTABLE_BLOCK_START"]
    legs = [(0, 0), (56, 0), (0, 56), (56, 56)]
    for i in range(200):  # 40 mm tall: 4 x 4 mm legs to 35 mm, then a 60 x 60 mm top
        z = round(0.2 * (i + 1), 2)
        lines += ["; CHANGE_LAYER", f"; Z_HEIGHT: {z:g}", "; LAYER_HEIGHT: 0.2", "; FEATURE: Outer wall"]
        squares = [(100 + x, 100 + y, 104 + x, 104 + y) for x, y in legs] if z <= 35 else [(100, 100, 160, 160)]
        for x0, y0, x1, y1 in squares:
            lines += [f"G1 X{x0} Y{y0} Z{z:g} F6000", f"G1 X{x1} Y{y0} E1", f"G1 X{x1} Y{y1} E1", f"G1 X{x0} Y{y1} E1", f"G1 X{x0} Y{y0} E1"]
        if z > 35:
            lines.append("; FEATURE: Sparse infill")
            lines += [f"G1 X100 Y{100 + k * 4} F6000\nG1 X160 Y{100 + k * 4} E1" for k in range(15)]
    gc = tmp_path / "table.gcode"
    gc.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert all(f.ok for f in _findings(check(gc, printer="p2s"), "G013"))


def test_mcp_render_rejects_annotate_with_from_check(tmp_path):
    src = tmp_path / "b.stl"
    _box(10, 10, 10).export(src)
    report = tmp_path / "r.json"
    report.write_text(json.dumps(check(src).to_dict()), encoding="utf-8")
    with pytest.raises(ValueError, match="not both"):
        call_tool("printlint_render", {"target": str(src), "annotate": str(report), "from_check": True})


# --- review round 2 regressions ----------------------------------------------------


def _loops_gcode(height_mm: float, shapes_at) -> str:
    """Bambu-style G-code: at each 0.2 mm layer, `shapes_at(z)` returns closed polylines [(x, y), ...] to print."""
    lines = ["G90", "M83", "; EXECUTABLE_BLOCK_START"]
    for i in range(int(round(height_mm / 0.2))):
        z = round(0.2 * (i + 1), 2)
        lines += ["; CHANGE_LAYER", f"; Z_HEIGHT: {z:g}", "; LAYER_HEIGHT: 0.2", "; FEATURE: Outer wall"]
        for pts in shapes_at(z):
            lines.append(f"G1 X{pts[0][0]:g} Y{pts[0][1]:g} Z{z:g} F6000")
            lines += [f"G1 X{x:g} Y{y:g} E1" for x, y in pts[1:] + pts[:1]]
    return "\n".join(lines) + "\n"


def _sq(x0: float, y0: float, w: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x0 + w, y0), (x0 + w, y0 + w), (x0, y0 + w)]


def test_orient_rejects_non_mesh_targets_and_mcp_survives_tool_bugs(tmp_path, monkeypatch, capsys):
    from printlint import mcp_server

    gc = tmp_path / "job.gcode"
    gc.write_text("G1 X1 Y1 Z0.2 E1\n", encoding="utf-8")
    assert cli_main(["orient", str(gc)]) == 2
    assert "orient error" in capsys.readouterr().err
    resp = mcp_server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "printlint_orient", "arguments": {"target": str(gc)}}})
    assert resp["result"]["isError"] is True

    def boom(*_a, **_k):
        raise RuntimeError("tool bug")

    monkeypatch.setattr("printlint.orient.orient", boom)
    stl = tmp_path / "b.stl"
    _box(10, 10, 10).export(stl)
    resp = mcp_server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "printlint_orient", "arguments": {"target": str(stl)}}})
    assert resp["result"]["isError"] is True and "RuntimeError" in resp["result"]["content"][0]["text"]


def test_g013_tower_in_l_notch_is_not_joined_to_the_l(tmp_path):
    ell = [(100, 100), (160, 100), (160, 110), (110, 110), (110, 160), (100, 160)]
    tower = _sq(130, 130, 4)  # inside the L's bounding box, 20 mm clear of the L itself
    gc = tmp_path / "notch.gcode"
    gc.write_text(_loops_gcode(40, lambda z: [ell, tower] if z <= 5 else [tower]), encoding="utf-8")
    bad = [f for f in _findings(check(gc, printer="p2s"), "G013") if not f.ok]
    assert len(bad) == 1 and bad[0].location[0] == pytest.approx(132.0, abs=1.0)


def test_g013_table_stays_grouped_among_many_small_parts(tmp_path):
    legs = [_sq(100 + x, 100 + y, 4) for x, y in [(0, 0), (56, 0), (0, 56), (56, 56)]]
    top = [(100, 100), (160, 100), (160, 160), (100, 160)]
    infill = [[(100, 100 + k * 4), (160, 100 + k * 4)] for k in range(16)]
    smalls = [_sq(10 + (k % 6) * 12, 10 + (k // 6) * 12, 6) for k in range(30)]
    gc = tmp_path / "busy.gcode"
    gc.write_text(_loops_gcode(40, lambda z: (legs if z <= 35 else [top, *infill]) + (smalls if z <= 2 else [])), encoding="utf-8")
    assert all(f.ok for f in _findings(check(gc, printer="p2s"), "G013"))


def test_plate_markers_survive_dedupe_and_cap_across_plates(tmp_path):
    from printlint.render import render_with_markers

    tower = _bambu_plate(layers=150, box=(100.0, 100.0, 104.0, 104.0))
    plates = {f"Metadata/plate_{i}.gcode": tower for i in range(1, 6)}
    job = _write_3mf(tmp_path / "five.gcode.3mf", plates)
    findings = check(job, printer="p2s").findings
    assert sum(1 for f in findings if f.rule == "G013" and not f.ok) == 5  # same spot on every plate
    _, drawn = render_with_markers(job, tmp_path / "p5.png", plate=5, findings=findings)
    assert drawn == 1

    many = [{"rule": "G013", "ok": False, "severity": "warning", "part": f"x.gcode.3mf:plate_{p}", "location": [float(k), 0.0, 0.0]}
            for p in range(1, 5) for k in range(8)]
    assert len(markers_from_findings(many)) == 24 and len(markers_from_findings(many, limit=None)) == 32


def test_mcp_render_marker_count_is_what_was_drawn(tmp_path):
    tower = _bambu_plate(layers=150, box=(100.0, 100.0, 104.0, 104.0))
    job = _write_3mf(tmp_path / "two.gcode.3mf", {"Metadata/plate_1.gcode": _bambu_plate(), "Metadata/plate_2.gcode": tower})
    p1 = call_tool("printlint_render", {"target": str(job), "out": str(tmp_path / "a.png"), "from_check": True, "printer": "p2s"})
    assert p1["markers"] == 0
    p2 = call_tool("printlint_render", {"target": str(job), "out": str(tmp_path / "b.png"), "from_check": True, "printer": "p2s", "plate": 2})
    assert p2["markers"] == 1


def test_g013_dense_first_layer_keeps_part_footprints_whole(tmp_path):
    import math

    def ngon(cx: float, cy: float, r: float, n: int) -> list[tuple[float, float]]:
        return [(round(cx + r * math.cos(2 * math.pi * k / n), 4), round(cy + r * math.sin(2 * math.pi * k / n), 4)) for k in range(n)]

    boxes = [_sq(40 + 45 * k, 40, 36) for k in range(3)]  # 36 mm wide, 40 mm tall: never slender
    gc = tmp_path / "dense.gcode"
    # 25k-segment first layer on a 30 mm disc (a high-poly part), coarse above
    gc.write_text(_loops_gcode(40, lambda z: [ngon(200, 200, 30, 25_000 if z <= 0.2 else 64), *boxes]), encoding="utf-8")
    from printlint.gcode.preflight import _first_layer_islands

    assert len(_first_layer_islands(parse_gcode(gc))) == 4
    assert not [f for f in _findings(check(gc, printer="p2s"), "G013") if not f.ok]


# --- v0.6.1: inset legs under a non-square top -----------------------------------


def test_g013_inset_legs_under_non_square_top_are_one_body(tmp_path):
    """Wout's open v0.6.0 gap: legs inset under a 120 x 60 mm top with 45-degree skin; no single move spans two legs."""
    legs = [_sq(x, y, 5) for x in (115, 200) for y in (115, 140)]
    top = [(100, 100), (220, 100), (220, 160), (100, 160)]

    def skin(z: float) -> list[list[tuple[float, float]]]:
        # 45/135-degree lines 1.5 mm apart, clipped to the top; each "loop" is a there-and-back single line
        from shapely.geometry import LineString, box

        rising = int(round(z / 0.2)) % 2 == 1
        lines = []
        for k in range(-160, 160):
            c = k * 1.5
            ln = LineString([(c, 0), (c + 400, 400)] if rising else [(c, 400), (c + 400, 0)])
            g = box(100, 100, 220, 160).intersection(ln)
            if g.geom_type == "LineString" and g.length > 0.5:
                lines.append([tuple(round(v, 3) for v in g.coords[0]), tuple(round(v, 3) for v in g.coords[-1])])
        return lines

    gc = tmp_path / "inset_table.gcode"
    gc.write_text(_loops_gcode(40, lambda z: legs if z <= 35 else [top, *skin(z)]), encoding="utf-8")
    assert not [f for f in _findings(check(gc, printer="p2s"), "G013") if not f.ok]

    # The same legs with no top are four slender towers and still warn.
    bare = tmp_path / "bare_legs.gcode"
    bare.write_text(_loops_gcode(40, lambda z: legs), encoding="utf-8")
    assert len([f for f in _findings(check(bare, printer="p2s"), "G013") if not f.ok]) == 4


def test_brim_repeated_layers_then_changed_bridge() -> None:
    from shapely import box

    from printlint.gcode.preflight import _join_islands

    islands = [box(x, 0, x + 4, 4) for x in (0, 20, 40)]

    def layer(z: float, end: float) -> list[list[float]]:
        # No single move spans two islands. Crossing a grid boundary closes the gap.
        return [[2, 2, end, 2, z], [11, 2, 22, 2, z], [41, 2, 43, 2, z]]

    repeated = layer(2, 9.99999) + layer(3, 9.99999)
    assert _join_islands(islands, np.array(repeated)) == [[0], [1], [2]]
    changed = layer(4, 10.0)
    assert _join_islands(islands, np.array(repeated + changed)) == [[0, 1], [2]]
