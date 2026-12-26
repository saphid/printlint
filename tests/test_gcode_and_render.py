"""Tests for G-code/G2-G3 arc readback, Z-buffered 8-view rendering, judge blinding, and CLI."""

from __future__ import annotations

import json
import shutil
import subprocess
import zipfile

import numpy as np
import pytest
import trimesh
from PIL import Image

from printlint import Brief, check, check_gcode
from printlint.cli import main as cli_main
from printlint.judge import build_packet, calibration, combined, parse_score
from printlint.plain import where
from printlint.profiles import resolve_profile
from printlint.render import _rasterize_panel, render


def _sample_gcode_with_arcs(
    *,
    floating_layer: bool = False,
    bed_temp: int = 55,
    include_start_end: bool = True,
    tool_change: bool = False,
) -> str:
    lines = [
        "; filament used [g] = 37.4",
        "; estimated printing time (normal mode) = 4h 3m 12s",
        "G90",
        "M83",
    ]
    if include_start_end:
        lines += ["G28", f"M140 S{bed_temp}", "M104 S230"]
    if tool_change:
        lines += ["T0", "T1"]

    # Draw 6 layers of a circular model (using G2/G3 arcs!) + adjacent tree support arc ring
    for i in range(6):
        z = round(0.2 + i * 0.2, 2)
        lines.append(f";Z:{z}")
        lines.append(";TYPE:Outer wall")
        lines.append(f"G0 X120.0 Y100.0 Z{z} F6000")
        lines.append("G2 X120.0 Y100.0 I-20.0 J0.0 E1.2 F1200")
        lines.append(";TYPE:Support")
        lines.append(f"G0 X150.0 Y100.0 Z{z} F6000")
        lines.append("G3 X150.0 Y100.0 I-5.0 J0.0 E0.4 F1200")

    if floating_layer:
        # Teleport a disconnected island 60 mm away at z=1.4 mm with zero support beneath it
        lines.append(";Z:1.4")
        lines.append(";TYPE:Support")
        for k in range(10):
            x0 = 200.0 + k * 0.8
            lines.append(f"G0 X{x0:.1f} Y200.0 Z1.4 F6000")
            lines.append(f"G1 X{x0 + 0.6:.1f} Y200.0 E0.05 F1200")

    if include_start_end:
        lines += ["M104 S0", "M140 S0", "M84"]
    return "\n".join(lines) + "\n"


def test_gcode_arc_parsing_and_connectivity(tmp_path):
    good = tmp_path / "good.gcode"
    good.write_text(_sample_gcode_with_arcs(), encoding="utf-8")
    prof = resolve_profile("p1s", "pla_silk")
    findings, analysis = check_gcode(good, prof)

    assert analysis.arc_moves == 12
    assert analysis.filament_g == 37.4
    assert analysis.layer_count == 6
    by_id = {f.rule: f for f in findings if f.severity == "error"}
    assert by_id["G001"].ok and by_id["G002"].ok and by_id["G003"].ok

    # Enclosed P1S + 55 C bed with pla_silk (softening 45 C) emits G004 heat-creep warning!
    g004 = next(f for f in findings if f.rule == "G004")
    assert g004.severity == "warning" and g004.ok is False


def test_gcode_catches_floating_island_and_missing_start_end(tmp_path):
    bad = tmp_path / "bad.gcode"
    bad.write_text(
        _sample_gcode_with_arcs(floating_layer=True, include_start_end=False, tool_change=True),
        encoding="utf-8",
    )
    rep = check(bad, printer="p1s", material="pla")
    assert rep.by_check["G002"] is False
    assert rep.by_check["G003"] is False
    assert any(w.rule == "G006" and not w.ok for w in rep.warnings)


def test_gcode_3mf_archive_supported(tmp_path):
    archive = tmp_path / "model.gcode.3mf"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", _sample_gcode_with_arcs(bed_temp=40))
    rep = check(archive, printer="a1mini", material="pla")
    assert rep.passed, rep.to_dict()
    assert rep.metrics["gcode"]["filament_g"] == 37.4


@pytest.mark.parametrize("repeats, extent", [(1, 18.0), (500, 18.0), (1, np.float64(18.125))])
def test_crossing_faces_keep_first_color_only_at_equal_depth(repeats, extent):
    # Opposing slopes meet at the center pixel. Both triangles have the same
    # projected outline and mean depth, but the lighting gives them distinct colors.
    vertices = [[-4, -3, -2], [4, -3, 2], [0, 5, 0], [-4, -3, 2], [4, -3, -2]]
    rising, falling = [0, 1, 2], [3, 4, 2]

    def panel(faces):
        mesh = trimesh.Trimesh(vertices=vertices, faces=faces, process=False)
        return _rasterize_panel([(mesh, (1.0, 1.0, 1.0))], (0, 0, 1), (0, 1, 0), np.zeros(3), extent, 40, 40)

    left, right = panel([falling]), panel([rising])
    assert not np.array_equal(left[19, 19], right[19, 19])
    for first, second, split in [(rising, falling, 19), (falling, rising, 20)]:
        actual = panel([first] * repeats + [second] * repeats)
        np.testing.assert_array_equal(actual[:, :split], left[:, :split])
        np.testing.assert_array_equal(actual[:, split:], right[:, split:])


def test_zbuffered_render_single_multipart_and_gcode(tmp_path):
    # 1. Single STL -> 8-view PNG
    box = trimesh.creation.box(extents=[60, 40, 20])
    box.apply_translation([0, 0, 10])
    stl = tmp_path / "box.stl"
    box.export(stl)
    out1 = render(stl, tmp_path / "single.png")
    im1 = Image.open(out1)
    assert im1.size[0] > 1000 and im1.size[1] > 600
    assert np.asarray(im1).std() > 10.0

    # 2. Multi-part closed box with assembly_instances -> shows plate + assembled + exploded + cutaways
    sub = tmp_path / "case"
    sub.mkdir()
    tray_outer = trimesh.creation.box(extents=[80, 50, 16]).apply_translation([0, 0, 8])
    tray_cut = trimesh.creation.box(extents=[72, 42, 14]).apply_translation([0, 0, 10])
    tray = trimesh.boolean.difference([tray_outer, tray_cut], engine="manifold")
    lid = trimesh.creation.box(extents=[80, 50, 3]).apply_translation([0, 0, 1.5])
    tray.export(sub / "tray.stl")
    lid.export(sub / "sliding_lid.stl")
    (sub / "submission.json").write_text(
        json.dumps(
            {
                "parts": [
                    {"file": "tray.stl", "quantity": 1, "role": "tray"},
                    {"file": "sliding_lid.stl", "quantity": 1, "role": "lid"},
                ],
                "fasteners": [],
                "assembly_instances": [
                    {"file": "tray.stl", "translate_mm": [0, 0, 0], "rotate_deg": [0, 0, 0]},
                    {"file": "sliding_lid.stl", "translate_mm": [0, 0, 16.2], "rotate_deg": [0, 0, 0]},
                ],
            }
        ),
        encoding="utf-8",
    )
    out2 = render(sub, tmp_path / "case.png", explode=True)
    assert out2.exists() and np.asarray(Image.open(out2)).std() > 10.0

    # 3. G-code toolpath render with G2/G3 arcs
    gc = tmp_path / "arc.gcode"
    gc.write_text(_sample_gcode_with_arcs(), encoding="utf-8")
    out3 = render(gc, tmp_path / "gcode.png")
    assert out3.exists() and np.asarray(Image.open(out3)).std() > 5.0


@pytest.mark.parametrize("kind", ["stl", "gcode"])
def test_front_left_marker_matches_text_in_front_and_top_views(tmp_path, kind):
    source = tmp_path / f"corner.{kind}"
    if kind == "stl":
        base = trimesh.creation.box(extents=[40, 30, 2]).apply_translation([120, 115, 1])
        post = trimesh.creation.box(extents=[8, 10, 18]).apply_translation([104, 105, 11])
        trimesh.util.concatenate([base, post]).export(source)
        front, top = (682, 80, 320), (14, 436, 320)
    else:
        lines = ["G90", "M83", "G28"]
        for layer in range(1, 101):
            right, back = (140, 130) if layer <= 10 else (108, 110)
            lines.extend([
                f";Z:{layer / 5}", f"G0 X100 Y100 Z{layer / 5}", f"G1 X{right} E1", f"G1 Y{back} E1",
                "G1 X100 E1", "G1 Y100 E1",
            ])
        source.write_text("\n".join(lines) + "\nM84\n", encoding="utf-8")
        front, top = (14, 476, 360), (388, 476, 360)

    point = (104, 105, 20)
    assert "front-left" in where(point, (100, 100, 0), (140, 130, 20), layer=kind == "gcode")
    finding = {"rule": "P008" if kind == "stl" else "G003", "ok": False, "severity": "error", "location": point}
    output = render(source, tmp_path / f"{kind}.png", findings=[finding])
    pixels = np.asarray(Image.open(output))
    for left, upper, size in (front, top):
        panel = pixels[upper : upper + size, left : left + size]
        rows, cols = np.nonzero(np.all(panel == (239, 68, 68), axis=2))
        assert len(cols) and cols.mean() < size / 2
        assert rows.mean() < size / 2 if (left, upper, size) == front else rows.mean() > size / 2


def test_judge_packet_anonymizes_overlapping_filenames(tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    p1 = trimesh.creation.box(extents=[40, 40, 4]).apply_translation([0, 0, 2])
    p2 = trimesh.creation.box(extents=[40, 40, 4]).apply_translation([0, 0, 2])
    p1.export(sub / "lid.stl")
    p2.export(sub / "sliding_lid.stl")
    (sub / "submission.json").write_text(
        json.dumps(
            {
                "parts": [{"file": "lid.stl", "quantity": 1}, {"file": "sliding_lid.stl", "quantity": 1}],
                "fasteners": [],
                "assembly_instances": [
                    {"file": "lid.stl", "translate_mm": [0, 0, 0]},
                    {"file": "sliding_lid.stl", "translate_mm": [5, 0, 0]},
                ],
            }
        ),
        encoding="utf-8",
    )
    b = Brief(title="t", request="r", archetype="hybrid")
    rep = check(sub, b)
    pkt = build_packet(sub, b, rep, tmp_path / "packets")
    raw_pkt = (pkt / "packet.json").read_text(encoding="utf-8")
    assert "lid.stl" not in raw_pkt
    assert "sliding_lid.stl" not in raw_pkt
    assert (pkt / "views.png").exists()

    assert parse_score('{"score": 8.5, "reasons": ["clean"]}') == 8.5
    assert combined(10.0, 8.0) == 9.2
    assert combined(10.0, 8.0, lint_weight=0.5) == 9.0
    cal = calibration({"good": {"a": [8, 8]}, "bad": {"a": [2, 2]}, "overbuilt": {"a": [4, 4]}})
    assert cal.passed


def test_cli_subcommands(tmp_path, capsys):
    stl = tmp_path / "p.stl"
    trimesh.creation.box(extents=[40, 30, 5]).apply_translation([0, 0, 2.5]).export(stl)
    assert cli_main(["rules", "--json"]) == 0
    assert "P007" in capsys.readouterr().out
    assert cli_main(["profiles", "--json"]) == 0
    assert "pla_silk" in capsys.readouterr().out
    assert cli_main(["inspect", str(stl), "--json"]) == 0
    assert '"manifold": true' in capsys.readouterr().out
    assert cli_main(["check", str(stl), "--json"]) == 0
    assert '"passed": true' in capsys.readouterr().out
    assert cli_main(["render", str(stl), "-o", str(tmp_path / "r.png")]) == 0
    assert (tmp_path / "r.png").exists()


def test_R1_R4_R16_leading_decimal_r_arcs_infill_switch_and_neg_z(tmp_path):
    # Leading-decimal E.042 / Z.2, G92 E0 reset, R-format G2 arc, and 80x80 X->Y infill switch
    lines = ["G90", "M83", "G28", "M140 S50", "M104 S210"]
    for layer in range(5):
        z = round(0.2 + layer * 0.2, 2)
        z_str = f".{int(z * 10)}" if z < 1.0 else f"{z:.1f}"
        lines.append(f";Z:{z}")
        lines.append(";TYPE:Infill")
        if layer % 2 == 0:
            for y in range(20, 100, 4):
                lines.append(f"G0 X20 Y{y} Z{z_str} F6000")
                lines.append("G1 X100 E.85 F1800")
        else:
            for x in range(20, 100, 4):
                lines.append(f"G0 X{x} Y20 Z{z_str} F6000")
                lines.append("G1 Y100 E.85 F1800")
        lines.append("G0 X60 Y40 F6000")
        lines.append("G2 X60 Y80 R20 E.55 F1200")
        lines.append("G92 E0")
    lines += ["M104 S0", "M140 S0", "M84"]

    gc = tmp_path / "infill.gcode"
    gc.write_text("\n".join(lines) + "\n", encoding="utf-8")
    rep = check(gc, printer="a1mini", material="pla")
    assert rep.passed, rep.to_dict()
    assert rep.metrics["gcode"]["arc_moves"] == 5
    assert rep.metrics["gcode"]["filament_g"] > 0.2

    # Negative-Z bed crash fails G001
    crash = tmp_path / "crash.gcode"
    crash.write_text("G90\nM83\nG28\nG0 X20 Y20 Z-2.0\nG1 X50 Y20 E1.0\nM104 S0\nM84\n", encoding="utf-8")
    assert check(crash, printer="p1s", material="pla").by_check["G001"] is False

    # Corrupt .gcode.3mf archive returns clean CLI exit code 2 (no BadZipFile traceback)
    bad_zip = tmp_path / "corrupt.gcode.3mf"
    bad_zip.write_text("not a zip archive", encoding="utf-8")
    assert cli_main(["inspect", str(bad_zip)]) == 2
    assert cli_main(["render", str(bad_zip), "-o", str(tmp_path / "x.png")]) == 2


def test_mcp_stdio_server(tmp_path):
    import io

    from printlint.mcp_server import TOOLS, serve_stdio

    stl = tmp_path / "box.stl"
    trimesh.creation.box(extents=[50, 40, 6]).apply_translation([0, 0, 3]).export(stl)
    out_png = tmp_path / "mcp_render.png"

    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "printlint_rules", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "printlint_profiles", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "printlint_inspect", "arguments": {"target": str(stl)}}},
        {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "printlint_check", "arguments": {"target": str(stl)}}},
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "printlint_render", "arguments": {"target": str(stl), "out": str(out_png)}}},
        {"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": "printlint_check", "arguments": {"target": str(tmp_path / "missing.stl")}}},
    ]
    buf_in = io.StringIO("\n".join(json.dumps(r) for r in reqs) + "\n")
    buf_out = io.StringIO()
    assert serve_stdio(buf_in, buf_out) == 0

    def _reject(token: str) -> None:
        raise AssertionError(f"non-JSON token {token} on the MCP stdio wire")

    resps = {r["id"]: r["result"] for r in (json.loads(line, parse_constant=_reject) for line in buf_out.getvalue().splitlines())}
    assert resps[1]["serverInfo"]["name"] == "printlint"
    assert resps[2]["tools"] == TOOLS
    assert resps[3]["isError"] is False and "P007" in resps[3]["content"][0]["text"]
    assert resps[4]["isError"] is False and "pla_silk" in resps[4]["content"][0]["text"]
    assert resps[5]["isError"] is False and json.loads(resps[5]["content"][0]["text"])["parts"][0]["extents_mm"] == [50.0, 40.0, 6.0]
    assert resps[6]["isError"] is False and json.loads(resps[6]["content"][0]["text"])["passed"] is True
    assert resps[6]["structuredContent"] == json.loads(resps[6]["content"][0]["text"])
    assert resps[7]["isError"] is False and out_png.exists()
    assert [c["type"] for c in resps[7]["content"]] == ["text", "image"] and "structuredContent" not in resps[7]
    assert resps[8]["isError"] is False and json.loads(resps[8]["content"][0]["text"])["passed"] is False


def _rect_loop(x0: float, y0: float, x1: float, y1: float, z: float) -> list[str]:
    return [
        f"G0 X{x0:.2f} Y{y0:.2f} Z{z:.2f} F6000",
        f"G1 X{x1:.2f} Y{y0:.2f} E1.0 F1800",
        f"G1 X{x1:.2f} Y{y1:.2f} E1.0 F1800",
        f"G1 X{x0:.2f} Y{y1:.2f} E1.0 F1800",
        f"G1 X{x0:.2f} Y{y0:.2f} E1.0 F1800",
    ]


def test_gcode_G003_allows_top_bridge_and_solid_infill_over_sparse_cells(tmp_path):
    """Top bridge/solid infill spanning 10 mm sparse-infill cells inside a 30x30 perimeter must pass G003."""
    lines = ["G90", "M83", "G28", "M140 S70", "M104 S240", "; EXECUTABLE_BLOCK_START"]
    # 5 layers of 30x30 perimeter (100..130) with 10 mm sparse grid cells (lines at 110 and 120)
    for layer in range(5):
        z = round(0.2 + layer * 0.2, 2)
        lines.append(f";Z:{z:.2f}")
        lines.append(";TYPE:External perimeter")
        lines.extend(_rect_loop(100.0, 100.0, 130.0, 130.0, z))
        lines.append(";TYPE:Internal infill")
        for pos in (110.0, 120.0):
            lines.append(f"G0 X{pos:.2f} Y100.50 Z{z:.2f} F6000")
            lines.append(f"G1 X{pos:.2f} Y129.50 E0.8 F1800")
            lines.append(f"G0 X100.50 Y{pos:.2f} Z{z:.2f} F6000")
            lines.append(f"G1 X129.50 Y{pos:.2f} E0.8 F1800")

    # Layer 6 (Z=1.20): bridge infill spanning full width + segmented solid infill turning inside the 10 mm hollow cell
    z_top = 1.20
    lines.append(f";Z:{z_top:.2f}")
    lines.append(";TYPE:External perimeter")
    lines.extend(_rect_loop(100.0, 100.0, 130.0, 130.0, z_top))
    lines.append(";TYPE:Bridge infill")
    for k in range(29):
        y = 100.8 + k * 1.0
        lines.append(f"G0 X100.40 Y{y:.2f} Z{z_top:.2f} F6000")
        lines.append(f"G1 X129.60 Y{y:.2f} E0.9 F1500")
    lines.append(";TYPE:Top solid infill")
    # Segmented lines whose endpoints sit inside the 10 mm hollow cell (110..120, 110..120)
    for k in range(10):
        y = 111.0 + k * 0.8
        lines.append(f"G0 X112.00 Y{y:.2f} Z{z_top:.2f} F6000")
        lines.append(f"G1 X118.00 Y{y:.2f} E0.3 F1500")
    lines += ["M104 S0", "M140 S0", "M84"]

    gc = tmp_path / "sparse_top_bridge.gcode"
    gc.write_text("\n".join(lines) + "\n", encoding="utf-8")
    findings, _ = check_gcode(gc, resolve_profile(printer="p1s", material="petg"))
    by_id = {f.rule: f for f in findings if f.severity == "error"}
    assert by_id["G001"].ok and by_id["G002"].ok and by_id["G003"].ok, [f.message for f in findings]


def test_gcode_G003_still_catches_midair_floating_island_at_z10(tmp_path):
    """A genuine mid-air floating island at Z=10 mm outside the prior footprint must still fail G003."""
    lines = ["G90", "M83", "G28", "M140 S70", "M104 S240", "; EXECUTABLE_BLOCK_START"]
    # Supported 30x30 cube from Z=0.20 to Z=9.80 in 0.20 mm layers
    for i in range(49):
        z = round(0.2 + i * 0.2, 2)
        lines.append(f";Z:{z:.2f}")
        lines.append(";TYPE:External perimeter")
        lines.extend(_rect_loop(100.0, 100.0, 130.0, 130.0, z))

    # At Z=10.00 mm, add a disconnected 10x10 floating island 50 mm away in mid-air
    z_flt = 10.00
    lines.append(f";Z:{z_flt:.2f}")
    lines.append(";TYPE:External perimeter")
    lines.extend(_rect_loop(100.0, 100.0, 130.0, 130.0, z_flt))
    lines.append(";TYPE:Overhang perimeter")
    lines.extend(_rect_loop(180.0, 180.0, 190.0, 190.0, z_flt))
    lines.append(";TYPE:Bridge infill")
    for k in range(10):
        y = 180.5 + k * 0.9
        lines.append(f"G0 X180.40 Y{y:.2f} Z{z_flt:.2f} F6000")
        lines.append(f"G1 X189.60 Y{y:.2f} E0.3 F1500")
    lines += ["M104 S0", "M140 S0", "M84"]

    gc = tmp_path / "floating_z10.gcode"
    gc.write_text("\n".join(lines) + "\n", encoding="utf-8")
    findings, _ = check_gcode(gc, resolve_profile(printer="p1s", material="petg"))
    g003 = next(f for f in findings if f.rule == "G003")
    assert g003.ok is False
    assert g003.location is not None and abs(g003.location[2] - 10.0) < 0.05

    # Even if mislabeled purely as Bridge infill, an unanchored island outside the prior footprint still fails G003
    infill_only_lines = [
        ";TYPE:Bridge infill" if ln == ";TYPE:Overhang perimeter" else ln for ln in lines
    ]
    gc_infill_flt = tmp_path / "floating_z10_infill_only.gcode"
    gc_infill_flt.write_text("\n".join(infill_only_lines) + "\n", encoding="utf-8")
    findings2, _ = check_gcode(gc_infill_flt, resolve_profile(printer="p1s", material="petg"))
    g003_2 = next(f for f in findings2 if f.rule == "G003")
    assert g003_2.ok is False


@pytest.mark.skipif(shutil.which("prusa-slicer") is None, reason="prusa-slicer not installed")
def test_gcode_prusaslicer_cube_passes_G001_G002_G003(tmp_path):
    """Live PrusaSlicer 30x30x20 cube with sparse infill + top bridge skin must pass G001-G003 with zero errors."""
    stl = tmp_path / "cube.stl"
    gc = tmp_path / "cube.gcode"
    box = trimesh.creation.box(extents=[30, 30, 20])
    box.apply_translation([0, 0, 10])
    box.export(stl)

    subprocess.run(
        [
            "prusa-slicer", "--export-gcode", "--center", "128,128",
            "--filament-type", "PETG", "--filament-density", "1.27",
            "-o", str(gc), str(stl),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    findings, _ = check_gcode(gc, resolve_profile(printer="p1s", material="petg"))
    errors = [f for f in findings if f.severity == "error"]
    by_id = {f.rule: f for f in errors}
    assert by_id["G001"].ok, by_id["G001"].message
    assert by_id["G002"].ok, by_id["G002"].message
    assert by_id["G003"].ok, by_id["G003"].message
    assert all(f.ok for f in errors), [f.message for f in errors if not f.ok]
