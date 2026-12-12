"""Synthetic Studio records and outline paths. No vendor jobs or machine access."""

import hashlib
import json
import re
import shutil
from dataclasses import replace
from io import BytesIO, StringIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from PIL import Image
from shapely import LineString, get_parts

from printlint.cli import main
from printlint.gcode import parse_gcode
from printlint.geometry import load_mesh_strict, slice_xy_polygon
from printlint.mcp_server import serve_stdio
from printlint.project import _studio, project
from printlint.project.folio_return import _geometry
from printlint.project.handoff import handoff


def _outlines(mesh, layers, x, y):
    # Draw the boundaries of each actual section in machine coordinates.
    for n in range(1, layers + 1):
        yield f"; CHANGE_LAYER\n; Z_HEIGHT: {n / 5}\n; LAYER_HEIGHT: 0.2"
        if n == 2:
            yield "M104 M S245"
        yield f"; OBJECT_ID: 17\n; FEATURE: Outer wall\nG1 Z{n / 5}"
        solid = slice_xy_polygon(mesh, n / 5 - .1001).buffer(-.4 if n == 1 else -.21, join_style="mitre")
        for ring in get_parts(solid.boundary):
            for i, (u, v) in enumerate(ring.coords):
                yield f"G1 X{u+x:.4f} Y{v+y-2:.4f} " + ("E.1" if i else "F1800")
        if n == 8:  # Support the dividers where they start above the floor.
            yield "; FEATURE: Solid infill"
            for row in range(-34, 35):
                for line in get_parts(solid.intersection(LineString([(-2, row), (108, row)]))):
                    a, _, b, _ = line.bounds
                    yield f"G1 X{a+x:.4f} Y{row+y-2:.4f}\nG1 X{b+x:.4f} E.1"


def _members(stl, plate):
    tray = stl.name.endswith("-tray.stl")
    layers, seconds, grams, length = (59, 4000, 30.79, 10000) if tray else (42, 2000, 15.39, 5000)
    mesh = load_mesh_strict(stl)
    floor = slice_xy_polygon(mesh, .1)
    left, front, right, back = floor.bounds
    x, y = 128 - (right + left) / 2, 128 - (front + back) / 2
    bounds = [left+x, front+y, right+x, back+y]
    cfg = {
        "version": "02.09.02.65", "wall_loops": "2", "sparse_infill_density": "15%",
        "print_compatible_printers": ["Bambu Lab X1 0.4 nozzle", "Bambu Lab P1S 0.4 nozzle"],
        "printer_extruder_variant": ["Direct Drive Standard", "Direct Drive High Flow"],
        "print_extruder_variant": ["Direct Drive Standard", "Direct Drive High Flow"],
        "filament_extruder_variant": ["Direct Drive Standard", "Direct Drive High Flow"],
        "printer_model": "Bambu Lab P1S", "printer_settings_id": "Bambu Lab P1S 0.4 nozzle", "printer_variant": "0.4",
        "print_settings_id": "0.20mm Standard @BBL X1C", "print_sequence": "by layer", "enable_support": "0",
        "curr_bed_type": "Textured PEI Plate", "bed_exclude_area": ["0x0", "18x0", "18x28", "0x28"],
        "printable_area": ["0x0", "256x0", "256x256", "0x256"], "printable_height": "250",
        "nozzle_diameter": ["0.4"], "extruder_nozzle_diameter": ["0.4"], "extruder_offset": ["0x2"],
        "nozzle_volume_type": ["Standard"], "layer_height": "0.2", "initial_layer_print_height": "0.2",
        "filament_settings_id": ["Bambu PETG HF @BBL P1S 0.4 nozzle"], "filament_ids": ["GFG02"], "filament_map": ["1"],
        "filament_vendor": ["Bambu Lab"], "wall_filament": "0", "sparse_infill_filament": "0", "solid_infill_filament": "0",
        "support_filament": "0", "support_interface_filament": "0",
        "filament_type": ["PETG"], "filament_colour": ["#123456"], "filament_density": ["1.28"], "filament_diameter": ["1.75"],
        "nozzle_temperature": ["245", "245"], "nozzle_temperature_initial_layer": ["230", "230"],
        "textured_plate_temp": ["70"], "textured_plate_temp_initial_layer": ["70"], "elefant_foot_compensation": "0.15",
        "initial_layer_line_width": "0.5", "outer_wall_line_width": "0.42", "xy_hole_compensation": "0", "xy_contour_compensation": "0",
        "extruder_nozzle_count": ["1"], "filament_nozzle_map": ["0"], "filament_is_support": ["0"], "filament_flow_ratio": ["0.95", "0.952"],
        "has_filament_switcher": "0", "enable_filament_dynamic_map": "0", "spiral_mode": "0", "raft_layers": "0",
        "use_relative_e_distances": "1", "print_flow_ratio": "1", "initial_layer_flow_ratio": "1", "multi_nozzle_diameter_mode": "0",
    }
    lines = ["; HEADER_BLOCK_START", "; BambuStudio 02.09.02.65", f"; model printing time: 30m; total estimated time: {seconds}s",
             f"; total layer number: {layers}", f"; max_z_height: {layers/5}", f"; total filament length [mm] : {length}",
             f"; total filament weight [g] : {grams}", "; filament_density: 1.28", "; filament_diameter: 1.75", "; filament: 1",
             "; HEADER_BLOCK_END", "; CONFIG_BLOCK_START"]
    for k, v in cfg.items():
        if k == "version":
            continue
        if k == "print_compatible_printers":
            v = ";".join(json.dumps(model) for model in v)
        elif isinstance(v, list):
            v = ",".join(v) if k in ("printable_area", "bed_exclude_area") else v[0]
        lines.append(f"; {k} = {v}")
    lines += ["; CONFIG_BLOCK_END", "; EXECUTABLE_BLOCK_START", ";===== machine: P1S-0.4 =====", "M190 S70", "M109 S230",
              "; MACHINE_START_GCODE_END", "G90", "G21", "M83", *_outlines(mesh, layers, x, y),
              "; MACHINE_END_GCODE_START", "M104 S0", "M140 S0", "; EXECUTABLE_BLOCK_END"]
    code = ("\n".join(lines) + "\n").encode()
    prefix = f"Metadata/plate_{plate}"
    links = {"plater_id": plate, "gcode_file": prefix + ".gcode", "pattern_bbox_file": prefix + ".json",
             "thumbnail_file": prefix + ".png", "thumbnail_no_light_file": f"Metadata/plate_no_light_{plate}.png",
             "pick_file": f"Metadata/pick_{plate}.png", "top_file": f"Metadata/top_{plate}.png", "filament_maps": "1"}
    info = {"index": plate, "prediction": seconds, "weight": grams, "first_layer_time": 100, "nozzle_diameters": "0.4",
            "support_used": "false", "outside": "false", "printer_model_id": "C12", "filament_maps": "1", "label_object_enabled": "false"}

    def config(fields, content=""):
        meta = "".join(f'<metadata key="{k}" value="{v}"/>' for k, v in fields.items())
        return f"<config><plate>{meta}{content}</plate></config>".encode()

    objects = f"""<object identify_id="17" name="{stl.name}" skipped="false"/>
        <filament id="1" type="PETG" tray_info_idx="GFG02" color="#123456" nozzle_diameter="0.40" volume_type="Standard"
         used_g="{grams}" used_m="{length/1000}" used_for_object="true" used_for_support="false" directly_used="true"/>
        <nozzle id="0" extruder_id="1" nozzle_diameter="0.4" volume_type="Standard"/>
        <layer_filament_lists><layer_filament_list filament_list="0" layer_ranges="0 {layers-1}"/></layer_filament_lists>"""
    box = {"bbox_all": bounds, "bbox_objects": [{"bbox": bounds, "name": stl.name, "id": 86, "area": floor.area,
           "layer_height": .20000000298023224}], "nozzle_diameter": .4000000059604645, "filament_ids": [0], "first_extruder": 0,
           "filament_colors": ["#123456"], "bed_type": "textured_plate", "is_seq_print": False, "first_layer_time": 100}
    mask = Image.new("RGBA", (512, 512))
    mask.paste((17, 0, 0, 255), (150, 180, 362, 332))
    png = BytesIO()
    mask.save(png, format="PNG")
    return {"Metadata/model_settings.config": config(links), "Metadata/slice_info.config": config(info, objects),
            "Metadata/project_settings.config": json.dumps(cfg).encode(), prefix + ".json": json.dumps(box).encode(),
            prefix + ".gcode": code, prefix + ".gcode.md5": hashlib.md5(code, usedforsecurity=False).hexdigest().encode(),
            **{v: png.getvalue() for k, v in links.items() if k.endswith("_file") and v.endswith(".png")}}


def _write(path, members):
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


@pytest.fixture(scope="module")
def issued(tmp_path_factory):
    root = tmp_path_factory.mktemp("return")
    source, pair = root / "case", root / "pair"
    project(str(source), design="folio")
    manifest = handoff(str(source), str(pair))["manifest"]
    jobs = [_write(root / f"unrelated {i}", _members(pair / manifest["parts"][role]["file"], i))
            for i, role in enumerate(("tray", "lid"), 2)]
    return source, pair, *jobs


def _cli(issued, out):
    source, pair, tray, lid = map(str, issued)
    return ["folio-return", source, pair, "--tray", tray, "--lid", lid, "--out", str(out)]


def _mcp(issued, destination, **extra):
    args = dict(zip(("target", "pair", "tray", "lid"), map(str, issued), strict=True), out=str(destination))
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "printlint_folio_return", "arguments": args | extra}}
    response = StringIO()
    serve_stdio(StringIO(json.dumps(call) + "\n"), response)
    return json.loads(response.getvalue())["result"]


def _snapshot(root):
    return {p: (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest()) for p in root.rglob("*") if p.is_file()}


def test_return_cli_and_stdio(issued, tmp_path, capsys):
    before = _snapshot(issued[0].parent)
    out = tmp_path / "review"
    assert main([*_cli(issued, out), "--json"]) == 0
    cli = json.loads(capsys.readouterr().out)
    assert cli["status"] == "consistent"
    assert cli["estimates"] == {"print_time_s": 6000, "filament_g": 46.18}
    assert cli["manifest"] == json.loads((issued[1] / "manifest.json").read_bytes())
    assert cli["page"] == str(out / "index.html")
    page = (out / "index.html").read_text(encoding="utf-8")
    assert "origin" in page and "<script" not in page and str(issued[0]) not in page
    assert {"tray.png", "lid.png", "report.json"} <= set(re.findall('href="([^"]+)"', page))
    for i, role in enumerate(("tray", "lid"), 2):
        job = cli["jobs"][role]
        assert job["sha256"] == hashlib.sha256(issued[i].read_bytes()).hexdigest()
        assert job["plate_number"] == i and job["readback"]["passed"] and not job["reasons"]
        assert job["geometry"]["max_wall_error_mm"] < .05
        png = (out / job["preview"]).read_bytes()
        assert cli["previews"][role] == str(out / job["preview"])
        assert hashlib.sha256(png).hexdigest() == job["preview_sha256"]
        with ZipFile(issued[i]) as archive:
            assert png != archive.read(f"Metadata/plate_{i}.png")
    assert (out / "tray.png").read_bytes() != (out / "lid.png").read_bytes()
    second = tmp_path / "again"
    rpc = _mcp(issued, second)
    assert not rpc["isError"] and rpc["structuredContent"] == json.loads(rpc["content"][0]["text"])
    assert rpc["structuredContent"] == {**cli, "page": str(second / "index.html"), "report": str(second / "report.json"),
                                        "previews": {role: str(second / f"{role}.png") for role in ("tray", "lid")}}
    assert (out / "report.json").read_bytes() == (second / "report.json").read_bytes()
    assert _snapshot(issued[0].parent) == before


def _update_code(files, original, replacement):
    name = next(key for key in files if key.endswith(".gcode"))
    assert original in files[name]
    files[name] = files[name].replace(original, replacement, 1)
    files[name + ".md5"] = hashlib.md5(files[name], usedforsecurity=False).hexdigest().encode()


@pytest.mark.parametrize(("before", "status"), [
    (b"G1 Z0.4\n", "consistent"),
    (b"; CHANGE_LAYER\n; Z_HEIGHT: 0.6\n", "stop"),
])
def test_layer_two_heater_target_must_precede_deposition(issued, tmp_path, before, status):
    source, pair, tray, lid = issued
    files = _studio.read_archive(lid.read_bytes())
    target = b"M104 M S245\n"
    _update_code(files, target, b"")
    _update_code(files, before, target + before)
    changed = _write(tmp_path / "lid.gcode.3mf", files)
    report = _mcp((source, pair, tray, changed), tmp_path / "review")["structuredContent"]
    assert report["jobs"]["lid"]["readback"]["passed"]
    assert report["status"] == status
    if status == "stop":
        assert "heater" in report["jobs"]["lid"]["reasons"][0]


@pytest.fixture(scope="module")
def lid_plate(issued, tmp_path_factory):
    path = tmp_path_factory.mktemp("lid") / "anything.gcode.3mf"
    shutil.copyfile(issued[3], path)
    return _studio.read_archive(path.read_bytes()), parse_gcode(path)


@pytest.mark.parametrize("key", [
    "wall_filament", "sparse_infill_filament", "solid_infill_filament", "support_filament", "support_interface_filament",
])
@pytest.mark.parametrize(("project_slot", "embedded_slot"), [
    ("1", "1"), ("0", "1"), ("1", "0"), ("2", "2"), (None, "0"), ("0", None), (["1"], "1"),
])
def test_single_filament_assignments(lid_plate, key, project_slot, embedded_slot):
    files, readback = lid_plate
    changed = files.copy()
    name = "Metadata/project_settings.config"
    settings = json.loads(files[name])
    if project_slot is None:
        del settings[key]
    else:
        settings[key] = project_slot
    changed[name] = json.dumps(settings).encode()
    line = f"; {key} = {embedded_slot}\n".encode() if embedded_slot is not None else b""
    _update_code(changed, f"; {key} = 0\n".encode(), line)
    if project_slot == embedded_slot == "1":
        assert _studio.evidence(changed, readback)["settings"][key] == "1"
    else:
        with pytest.raises(ValueError, match=key):
            _studio.evidence(changed, readback)


@pytest.mark.parametrize(("key", "value"), [("wall_filament", "2"), ("filament_vendor", ["Generic"])])
def test_conflicting_lid_filament_stops_only_that_role(issued, tmp_path, capsys, key, value):
    root, pair, tray, lid = issued
    files = _studio.read_archive(lid.read_bytes())
    name = "Metadata/project_settings.config"
    files[name] = json.dumps({**json.loads(files[name]), key: value}).encode()
    changed = _write(tmp_path / "lid.gcode.3mf", files)
    args = (root, pair, tray, changed)
    assert main([*_cli(args, tmp_path / "cli"), "--json"]) == 1
    cli = json.loads(capsys.readouterr().out)
    rpc = _mcp(args, tmp_path / "rpc")["structuredContent"]
    assert cli["status"] == rpc["status"] == "stop"
    assert cli["estimates"] == rpc["estimates"] == {"print_time_s": None, "filament_g": None}
    assert cli["jobs"] == rpc["jobs"]
    good, bad = cli["jobs"]["tray"], cli["jobs"]["lid"]
    assert not good["reasons"] and good["geometry"]["wall_layers"] == 59 and good["preview"]
    assert key in bad["reasons"][0] and bad["readback"]["passed"] and bad["preview"]
    assert main(["inspect", str(changed), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["gcode"]["plate_count"] == 1


def test_matching_wrong_vendor_is_incompatible_with_preset(lid_plate):
    files, readback = lid_plate
    changed = files.copy()
    name = "Metadata/project_settings.config"
    changed[name] = files[name].replace(b'["Bambu Lab"]', b'["Generic"]')
    _update_code(changed, b"; filament_vendor = Bambu Lab", b'; filament_vendor = "Generic"')
    with pytest.raises(ValueError, match="filament_vendor"):
        _studio.evidence(changed, readback)


@pytest.mark.parametrize(("member", "original", "replacement", "reason"), [
    ("model_settings.config", b'key="plater_id"', b'key="absent"', "plater_id"),
    ("model_settings.config", b'plate_3.json', b'plate_4.json', "pattern_bbox_file"),
    ("model_settings.config", b'plate_3.png', b'plate_2.png', "thumbnail_file"),
    ("model_settings.config", b'plate_3.gcode', b'plate_1.gcode', "gcode_file"),
    ("model_settings.config", b'<plate>', b'<plate><metadata key="index" value="1"/>', "model"),
    ("slice_info.config", b'key="index"', b'key="absent"', "index"),
    ("slice_info.config", b'<plate>', b'<plate/><plate>', "plate"),
    ("slice_info.config", b'<plate>', b'<plate index="2">', "plate"),
    ("slice_info.config", b'<plate>', b'<header><header_item key="X-BBL-Client-Version" value="old"/></header><plate>', "header"),
    ("slice_info.config", b'<plate>', b'<plate><metadata key="index" value="1"/>', "Duplicate"),
    ("slice_info.config", b'<plate>', b'<plate><metadata key="plater_id" value="2"/>', "slice"),
    ("slice_info.config", b'<plate>', b'<plate><metadata key="enable_filament_dynamic_map" value="true"/>', "slice"),
    ("slice_info.config", b'skipped="false"', b'skipped="true"', "skipped"),
    ("slice_info.config", b'skipped="false"', b'', "skipped"),
    ("slice_info.config", b'skipped="false"', b'skipped="false" skip="true"', "object"),
    ("slice_info.config", b'<object ', b'<object skipped="true"/><object ', "object"),
    ("slice_info.config", b'folio-', b'wrong-', "name"),
    ("slice_info.config", b'C12', b'N7', "printer_model_id"),
    ("slice_info.config", b'PETG', b'PLA', "type"),
    ("slice_info.config", b'used_for_support="false"', b'used_for_support="true"', "used_for_support"),
    ("slice_info.config", b'nozzle_diameter="0.40"', b'nozzle_diameter="0.60"', "nozzle"),
    ("slice_info.config", b'used_g="15.39"', b'used_g="0"', "estimates"),
    ("slice_info.config", b'filament_list="0"', b'filament_list="1"', "filament_list"),
    ("plate_3.json", b'folio-', b'other-', "name"),
    ("plate_3.json", b'{', b'{"plate_id": 2,', "plate"),
    ("plate_3.json", b'{', b'{"printer_model_id": "N7",', "plate"),
    ("plate_3.json", b'"bbox_objects": [', b'"bbox_objects": [{}, ', "one bbox"),
    ("plate_3.json", b'"id": 86', b'"id": true', "ID"),
    ("plate_3.json", b'"id": 86', b'"id": 2, "id": 86', "Duplicate JSON"),
    ("plate_3.json", b'0.4000000059604645', b'0.6', "nozzle"),
    ("plate_3.json", b'"filament_ids": [0]', b'"filament_ids": [1]', "material"),
    ("project_settings.config", b'"printer_model":', b'"other":', "printer_model"),
    ("project_settings.config", b'{', b'{"PRINTER_MODEL":"Other",', "Duplicate"),
    ("project_settings.config", b'{', b'{"plate_id":7,', "secondary"),
    ("project_settings.config", b'"printer_model": "Bambu Lab P1S"', b'"printer_model": "Bambu Lab P2S"', "printer_model"),
    ("project_settings.config", b'"PETG"', b'"ABS"', "filament_type"),
    ("project_settings.config", b'"filament_vendor"', b'"other"', "filament_vendor"),
    ("project_settings.config", b'["Bambu Lab"]', b'["Bambu Lab", "Generic"]', "filament_vendor"),
    ("project_settings.config", b'"layer_height": "0.2"', b'"layer_height": "0.16"', "layer_height"),
    ("project_settings.config", b'"print_settings_id"', b'"missing_process"', "print_settings_id"),
    ("project_settings.config", b'0.20mm Standard', b'0.28mm Extra Draft', "print_settings_id"),
    ("project_settings.config", b'"wall_loops": "2"', b'"wall_loops": "1"', "wall_loops"),
    ("project_settings.config", b'"15%"', b'"0%"', "sparse_infill_density"),
    ("project_settings.config", b'Direct Drive Standard', b'Direct Drive High Flow', "extruder_variant"),
    ("project_settings.config", b'X1 0.4 nozzle", "Bambu Lab P1S', b'X1 0.4 nozzle", "Bambu Lab P2S', "compatible"),
    ("project_settings.config", b'"enable_support": "0"', b'"enable_support": "1"', "enable_support"),
    ("project_settings.config", b'"printable_height": "250"', b'"printable_height": "256"', "printable_height"),
    ("project_settings.config", b'"0x2"', b'"0x0"', "extruder_offset"),
    ("project_settings.config", b'"extruder_nozzle_count": ["1"]', b'"extruder_nozzle_count": ["2"]', "extruder_nozzle_count"),
    ("project_settings.config", b'"filament_is_support": ["0"]', b'"filament_is_support": ["1"]', "filament_is_support"),
    ("project_settings.config", b'"0.95"', b'"1.1"', "filament_flow_ratio"),
    ("plate_3.gcode", b'; OBJECT_ID: 17', b'; OBJECT_ID: 18', "OBJECT_ID"),
    ("plate_3.gcode", b'; OBJECT_ID: 17', b'', "OBJECT_ID"),
    ("plate_3.gcode", b'G90', b'G90\nM624 AAAAAA==', "mask"),
    ("plate_3.gcode", b'G90', b'G90\nT1', "slot"),
    ("plate_3.gcode", b'G90', b'G90\nM620 S1A', "slot"),
    ("plate_3.gcode", b'G90', b'G90\n; layer_height = 0.4', "conflicting"),
    ("plate_3.gcode", b'G90', b'G90\n; filament used [g] = 1', "conflicting"),
    ("plate_3.gcode", b'; layer_height = 0.2', b'; layer_height = 0.2\n; OBJECT_ID = 22', "conflicting"),
    ("plate_3.gcode", b'; LAYER_HEIGHT: 0.2', b'', "layer"),
    ("plate_3.gcode", b'; Z_HEIGHT: 0.2', b'', "layer"),
    ("plate_3.gcode", b'; LAYER_HEIGHT: 0.2', b'; LAYER_HEIGHT: 0.28', "height"),
    ("plate_3.gcode", b'G1 Z0.4\n', b'G1 Z0.35\n', "deposited"),
    ("plate_3.gcode", b'G1 Z0.4\n', b'G1 Z0.4 Z0.28\n', "motion"),
    ("plate_3.gcode", b'G1 Z0.4\n', b'G92 Z0.4\nG1 Z0.4\n', "mode"),
    ("plate_3.gcode", b'M83', b'M82', "mode"),
    ("plate_3.gcode", b'; OBJECT_ID: 17', b'; SKIPPABLE_START\n; OBJECT_ID: 17', "skip"),
    ("plate_3.gcode", b'; OBJECT_ID: 17', b'M622 J1\n; OBJECT_ID: 17', "skip"),
    ("plate_3.gcode", b'; OBJECT_ID: 17', b'; SKIPPABLE_START\nM622 J1\n; SKIPPABLE_END\n; OBJECT_ID: 17', "skip"),
    ("plate_3.gcode", b'; HEADER_BLOCK_END', b'; layer_height = 0.28\n; HEADER_BLOCK_END', "conflicting"),
    ("plate_3.gcode", b'; HEADER_BLOCK_END', b'; print_settings_id = wrong\n; HEADER_BLOCK_END', "conflicting"),
    ("plate_3.gcode", b'; HEADER_BLOCK_END', b'; OBJECT_ID: 17\n; HEADER_BLOCK_END', "object"),
    ("plate_3.gcode", b'; HEADER_BLOCK_END', b'; plate_number = 8\n; HEADER_BLOCK_END', "conflicting"),
    ("plate_3.gcode", b'; layer_height = 0.2', b'; missing_height = 0.2', "layer_height"),
    ("plate_3.gcode", b'; layer_height = 0.2', b'; layer_height = 0.28', "layer_height"),
    ("plate_3.gcode", b'; print_settings_id =', b'; missing_process =', "print_settings_id"),
    ("plate_3.gcode", b'0.20mm Standard', b'0.28mm Extra Draft', "print_settings_id"),
    ("plate_3.gcode", b'Direct Drive Standard', b'Direct Drive High Flow', "extruder_variant"),
    ("plate_3.gcode", b'; wall_loops = 2', b'; wall_loops = 1', "wall_loops"),
    ("plate_3.gcode", b'X1 0.4 nozzle";"Bambu Lab P1S', b'X1 0.4 nozzle";"Bambu Lab P2S', "compatible"),
    ("plate_3.gcode", b'M104 M S245', b'M104 M S200', "heater"),
    ("plate_3.gcode", b'; filament_type = PETG', b'; filament_type = PLA', "filament_type"),
    ("plate_3.gcode", b'; filament_vendor = Bambu Lab', b'; filament_vendor = Generic', "filament_vendor"),
    ("plate_3.gcode", b'; filament_vendor = Bambu Lab\n', b'', "filament_vendor"),
    ("plate_3.gcode", b'; printer_model =', b'; printer_model = P2S\n; printer_model =', "Duplicate"),
    ("plate_3.gcode", b'; nozzle_diameter = 0.4', b'; nozzle_diameter = 0.6', "nozzle_diameter"),
    ("plate_3.gcode", b'; total estimated time: 2000s', b'; total estimated time: 4000s', "estimates"),
    ("plate_3.gcode", b'; EXECUTABLE_BLOCK_END', b'; printer_model_id = N7\n; EXECUTABLE_BLOCK_END', "conflicting"),
])
def test_ambiguous_or_contradictory_evidence(lid_plate, member, original, replacement, reason):
    files, readback = lid_plate
    changed = files.copy()
    key = "Metadata/" + member
    if member.endswith(".gcode"):
        _update_code(changed, original, replacement)
    else:
        assert original in changed[key]
        changed[key] = changed[key].replace(original, replacement, 1)
    with pytest.raises(ValueError, match=reason):
        _studio.evidence(changed, readback)


def test_untrusted_members_and_caps(lid_plate, tmp_path):
    files, readback = lid_plate
    for key in ("Metadata/slice_info.config", "Metadata/model_settings.config", "Metadata/plate_3.json",
                "Metadata/project_settings.config", "Metadata/pick_3.png"):
        with pytest.raises((KeyError, ValueError)):
            _studio.evidence({k: v for k, v in files.items() if k != key}, readback)
    for name, content in (("Metadata/plate_4.gcode", b""), ("METADATA/SLICE_INFO.CONFIG", b""),
                          ("Metadata/extra.json", b" " * 262145), ("Metadata/extra.xml", b"<x/>" * 4097),
                          ("Metadata/slice_info.config", b"<!DOCTYPE a>"), ("Metadata/plate_3.gcode", b";" * 32769)):
        data = _write(tmp_path / "bad", files | {name: content}).read_bytes()
        with pytest.raises(ValueError):
            _studio.read_archive(data)
    for name, content in (("Metadata/plate_4.json", b"{}"), ("../outside", b"bad"), ("Metadata/plate_3.gcode.md5", b"0" * 32),
                          ("Metadata/pick_3.png", b"corrupt"), ("Metadata/filament_sequence.json", b'{"plate_1": {}}')):
        with pytest.raises((OSError, ValueError)):
            _studio.evidence(files | {name: content}, readback)
    key = "Metadata/pick_3.png"
    damaged = bytearray(files[key])
    damaged[damaged.index(b"IDAT") + 5] ^= 1
    with pytest.raises(ValueError, match="mask"):
        _studio.evidence(files | {key: bytes(damaged)}, readback)
    assert not (tmp_path / "outside").exists()


def test_ambiguous_plate_links_and_object_mask(lid_plate):
    files, readback = lid_plate
    links = b'<Relationships xmlns="urn:links"><Relationship Id="r1" Target="/Metadata/plate_3.gcode"/></Relationships>'
    rels = "Metadata/_rels/model_settings.config.rels"
    for bad in (links.replace(b"plate_3", b"plate_1"), links.replace(b'Id="r1"', b'TargetMode="External"')):
        with pytest.raises(ValueError, match="relationship"):
            _studio.evidence(files | {rels: bad}, readback)
    with Image.open(BytesIO(files["Metadata/pick_3.png"])) as mask:
        mask.putpixel((256, 256), (18, 0, 0, 255))
        png = BytesIO()
        mask.save(png, format="PNG")
    with pytest.raises(ValueError, match="mask"):
        _studio.evidence(files | {"Metadata/pick_3.png": png.getvalue()}, readback)


def test_explicit_number_and_unique_members(issued, tmp_path):
    files = _studio.read_archive(issued[3].read_bytes())
    unindexed = files.copy()
    unindexed["Metadata/plate.gcode"] = unindexed.pop("Metadata/plate_3.gcode")
    with pytest.raises(ValueError, match="explicit"):
        _studio.read_archive(_write(tmp_path / "no-index", unindexed).read_bytes())
    path = _write(tmp_path / "duplicate", files)
    with ZipFile(path, "a") as archive, pytest.warns(UserWarning):
        archive.writestr("Metadata/plate_3.json", b"{}")
    with pytest.raises(ValueError, match="Duplicate"):
        _studio.read_archive(path.read_bytes())


def test_reversed_jobs_and_stale_labels(issued, tmp_path, capsys):
    root, pair, tray, lid = issued
    assert main(_cli((root, pair, lid, tray), tmp_path / "swap")) == 1
    output = capsys.readouterr().out
    assert "Stop" in output and "name" in output and "Tray" in output and "Lid" in output
    assert all(str(tmp_path / "swap" / name) in output for name in ("tray.png", "lid.png", "report.json", "index.html"))
    fresh = tmp_path / "fresh"
    handoff(str(root), str(fresh))
    # Reusing the identical lid, even under the newly issued name, cannot update its two internal labels.
    renamed = tmp_path / (next(fresh.glob("*-lid.stl")).name + ".gcode.3mf")
    shutil.copyfile(lid, renamed)
    untagged = {k: re.sub(rb"folio-[a-f0-9]{32}-tray", b"tray", v) if k.endswith((".json", ".config")) else v
                for k, v in _studio.read_archive(tray.read_bytes()).items()}
    old = _write(tmp_path / (next(fresh.glob("*-tray.stl")).name + ".gcode.3mf"), untagged)
    rpc = _mcp((root, fresh, old, renamed), tmp_path / "stale")
    report = rpc["structuredContent"]
    assert report["status"] == "stop" and report["estimates"]["filament_g"] is None
    for job in report["jobs"].values():
        assert job["readback"]["passed"] and job["preview"] and "name" in job["reasons"][0]
        assert job["plate"]["name"] in (tmp_path / "stale/index.html").read_text(encoding="utf-8")
        assert job["geometry"]["wall_layers"] > 0


def test_warning_and_broken_archive_are_independent(issued, tmp_path):
    root, pair, _, lid = issued
    bad = tmp_path / "broken"
    bad.write_bytes(b"no archive")
    files = _studio.read_archive(lid.read_bytes())
    key = "Metadata/plate_3.gcode"
    files[key] = files[key].replace(b"F1800", b"F18000")
    files[key + ".md5"] = hashlib.md5(files[key], usedforsecurity=False).hexdigest().encode()
    fast = _write(tmp_path / "fast", files)
    report = _mcp((root, pair, bad, fast), tmp_path / "stop")["structuredContent"]
    tray, lid = report["jobs"].values()
    assert report["status"] == "stop" and tray["reasons"] and not tray["preview"]
    assert set(report["previews"]) == {"lid"}
    assert lid["preview"] and not lid["readback"]["passed"] and lid["readback"]["warnings"]
    assert "G005" in lid["reasons"][0] and "G005" in (tmp_path / "stop/index.html").read_text(encoding="utf-8")


def test_stale_thumbnail_is_never_shown(issued, tmp_path):
    root, pair, _, lid = issued
    bad = tmp_path / "broken"
    bad.write_bytes(b"not a job")
    files = _studio.read_archive(lid.read_bytes())
    jobs = []
    for i in range(2):
        png = BytesIO()
        Image.new("RGBA", (512, 512), ("red", "blue")[i]).save(png, format="PNG")
        path = _write(tmp_path / f"job{i}.gcode.3mf", files | {"Metadata/plate_3.png": png.getvalue()})
        report = _mcp((root, pair, bad, path), tmp_path / f"out{i}")["structuredContent"]
        jobs.append(report["jobs"]["lid"])
    assert jobs[0]["sha256"] != jobs[1]["sha256"]
    assert jobs[0]["preview_sha256"] == jobs[1]["preview_sha256"]
    assert not any(job["reasons"] for job in jobs)


def test_reject_wrong_revision_and_output_collisions(issued, tmp_path, capsys):
    root, pair, tray, lid = issued
    before = _snapshot(root.parent)
    edited = tmp_path / "edited"
    project(str(edited), source=str(root), sd_push=17.5)
    assert (edited / "design/lid.stl").read_bytes() == (root / "design/lid.stl").read_bytes()
    out = tmp_path / "new"
    assert main([*_cli((edited, pair, tray, lid), out), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"] and not out.exists()
    changed = shutil.copytree(pair, tmp_path / "changed")
    next(changed.glob("*-tray.stl")).write_bytes(b"incomplete")
    assert _mcp((root, changed, tray, lid), out)["isError"] and not out.exists()
    old = tmp_path / "report"
    old.mkdir()
    (old / "index.html").write_bytes(b"keep")
    for destination in (old, pair / "report", root / "design/../report", lid, tray / "report"):
        assert _mcp(issued, destination)["isError"]
    for extra in ({"tray": None}, {"lid": 4}, {"out": ""}, {"fit": "assembled"}):
        assert _mcp(issued, out, **extra)["isError"]
    for option in ("--out", "--lid", "--tray", "--tr"):
        with pytest.raises(SystemExit):
            main([*_cli(issued, out), option, "other"])
    assert not out.exists() and (old / "index.html").read_bytes() == b"keep"
    assert _snapshot(root.parent) == before


def test_linked_files_and_directories_are_refused(issued, tmp_path):
    root, pair, tray, lid = issued
    alias, out = tmp_path / "link", tmp_path / "report"
    try:
        alias.symlink_to(root, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")
    assert _mcp(issued, alias / "escape")["isError"] and not (root / "escape").exists()
    alias.unlink()
    alias.symlink_to(tray)
    assert _mcp((root, pair, alias, lid), out)["isError"] and not out.exists()


def test_compare_bed_openings_and_upper_rails(issued, tmp_path):
    _, pair, tray, _ = issued
    stl = next(pair.glob("*-tray.stl"))
    path = tmp_path / "tray.gcode.3mf"
    shutil.copyfile(tray, path)
    analysis = parse_gcode(path)
    plate = _studio.evidence(_studio.read_archive(path.read_bytes()), analysis)
    from printlint.design.folio import Folio, write_parts

    write_parts(Folio(sd_push_mm=17.5), tmp_path)
    edited = tmp_path / "tray.stl"
    with pytest.raises(ValueError, match="footprint"):
        _geometry(edited, plate, analysis)
    area = slice_xy_polygon(load_mesh_strict(edited), .1).area
    with pytest.raises(ValueError, match="walls"):
        _geometry(edited, {**plate, "area_mm2": area}, analysis)
    analysis.segments = [s for s in analysis.segments if not (s.z == 10 and s.y0 < 90 and s.y1 < 90)]
    with pytest.raises(ValueError, match="walls"):
        _geometry(stl, plate, analysis)


@pytest.mark.parametrize(("position", "pieces"), [(.04, 1), (.5, 1), (.96, 1), (.04, 9)])
@pytest.mark.parametrize("gap", [.06, .9, 1.5])
def test_wall_coverage_is_local_even_at_equal_total_length(issued, lid_plate, position, pieces, gap):
    files, analysis = lid_plate
    stl = next(issued[1].glob("*-lid.stl"))
    plate = _studio.evidence(files, analysis)
    segments = analysis.segments.copy()
    wall = next(s for s in segments if s.z == .2 and s.role == "outer_wall" and s.x1 - s.x0 > 90)
    start = wall.x0 + position * (wall.x1 - wall.x0) - gap / 2
    # Move a short stroke elsewhere on the same wall. The layer's total length stays fixed.
    segments.remove(wall)
    step = (start - wall.x0) / pieces
    segments.extend(replace(wall, x0=wall.x0+i*step, x1=wall.x0+(i+1)*step) for i in range(pieces))
    segments.extend([replace(wall, x0=start+gap), replace(wall, x1=wall.x0+gap)])
    changed = replace(analysis, segments=segments)
    if gap == .06:  # A normal seam leaves each point within 0.05 mm of a deposit.
        assert _geometry(stl, plate, changed)["wall_layers"] == 42
    else:
        with pytest.raises(ValueError, match="walls.*Z 0.2"):
            _geometry(stl, plate, changed)


def test_wall_comparison_limits(issued, lid_plate):
    files, analysis = lid_plate
    stl = next(issued[1].glob("*-lid.stl"))
    plate = _studio.evidence(files, analysis)
    wall = next(s for s in analysis.segments if s.role == "outer_wall")
    with pytest.raises(ValueError, match="Too many outer wall segments"):
        _geometry(stl, plate, replace(analysis, segments=[wall] * 1025))
    with pytest.raises(ValueError, match="Too many layers"):
        _geometry(stl, plate, replace(analysis, layer_count=65))
