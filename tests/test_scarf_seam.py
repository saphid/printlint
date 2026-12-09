"""Scarf-joint seams (Bambu Studio / OrcaSlicer) ramp Z inside one planar layer.

Layer grouping must follow the slicer's layer-change markers (`; Z_HEIGHT:` / `;Z:`),
not every unique extrusion Z, or layer_count, layer_height_mm, G003, G005 and G007 all break.
G-code without those markers (stripped, post-processed, Cura's Z-less `;LAYER:n`) falls back to folding
finely spaced, lightly extruded ramp levels into the layer above them.
"""

from __future__ import annotations

import math

import pytest

from printlint import check, parse_gcode


def _scarf_box(
    *, layers: int = 12, layer_h: float = 0.2, bambu: bool = True, ramp_above: float = 0.0, markers: bool = True
) -> str:
    lines = [
        "; HEADER_BLOCK_START",
        f"; total layer number: {layers}",
        "; HEADER_BLOCK_END",
        "; EXECUTABLE_BLOCK_START",
        "G90",
        "M83",
        "; MACHINE_START_GCODE",
        "G28",
        "M140 S55",
        "M104 S220",
        # start-gcode purge line before the first layer marker keeps its own extrusion Z
        "G1 X18.0 Y1.0 Z0.2 F18000",
        "G1 X60.0 Y1.0 E5 F3000",
        "; MACHINE_START_GCODE_END",
    ]
    for i in range(layers):
        z = round((i + 1) * layer_h, 2)
        if not markers:
            lines += [f";LAYER:{i}"]  # Cura-style: a layer boundary without a Z
        elif bambu:
            lines += ["; CHANGE_LAYER", f"; Z_HEIGHT: {z:g}", f"; LAYER_HEIGHT: {layer_h:g}", "G1 E-.8 F1800"]
        else:
            lines += [";LAYER_CHANGE", f";Z:{z:g}", f";HEIGHT:{layer_h:g}"]
        lines += [
            "; FEATURE: Outer wall" if bambu else ";TYPE:External perimeter",
            f"G1 X100 Y100 Z{z:g} F6000",
            "G1 X130 Y100 E1.0 F1200",
            "G1 X130 Y130 E1.0 F1200",
            "G1 X100 Y130 E1.0 F1200",
            "G1 X100 Y100 E1.0 F1200",
        ]
        if i >= 1:
            # Scarf ramp on the inner wall: climbs from (z - h) to z in ~0.017 mm steps
            lines.append("; FEATURE: Inner wall" if bambu else ";TYPE:Perimeter")
            start = z - layer_h + 0.021
            lines.append(f"G1 X101 Y101 Z{start:.3f} F6000")
            steps = 10
            for k in range(1, steps + 1):
                zk = start + (z + ramp_above - start) * k / steps
                lines.append(f"G1 X{101 + k * 2.8:.3f} Y101 Z{zk:.3f} E.006 F1200")
            lines += [
                f"G1 Z{z:g}",
                "G1 X129 Y129 E1.0 F1200",
                "G1 X101 Y129 E1.0 F1200",
                "G1 X101 Y101 E1.0 F1200",
            ]
    lines += ["; MACHINE_END_GCODE", "M104 S0", "M140 S0", "M84", "; EXECUTABLE_BLOCK_END"]
    return "\n".join(lines) + "\n"


def test_bambu_scarf_seam_layers_follow_change_layer_markers(tmp_path):
    gc = tmp_path / "scarf.gcode"
    gc.write_text(_scarf_box(), encoding="utf-8")
    a = parse_gcode(gc)
    # 12 marker layers; ramp steps must not become extra layers
    model_zs = sorted({s.z for s in a.segments if s.in_model_block})
    assert model_zs == [round((i + 1) * 0.2, 2) for i in range(12)]
    assert a.layer_height_mm == 0.2
    assert a.non_planar_moves == 0

    rep = check(gc, printer="p2s", material="pla")
    assert rep.passed_strict, [(f.rule, f.message) for f in rep.findings if not f.ok]
    assert not any(f.rule in ("G003", "G005", "G007") and not f.ok for f in rep.findings)


def test_orca_prusa_scarf_seam_layers_follow_z_markers(tmp_path):
    gc = tmp_path / "scarf_orca.gcode"
    gc.write_text(_scarf_box(bambu=False), encoding="utf-8")
    a = parse_gcode(gc)
    assert sorted({s.z for s in a.segments if s.in_model_block}) == [round((i + 1) * 0.2, 2) for i in range(12)]
    assert a.layer_height_mm == 0.2
    assert a.non_planar_moves == 0


def test_ramp_climbing_above_marker_layer_is_still_non_planar(tmp_path):
    gc = tmp_path / "ramp_up.gcode"
    gc.write_text(_scarf_box(ramp_above=0.4), encoding="utf-8")
    a = parse_gcode(gc)
    assert a.non_planar_moves > 0
    rep = check(gc, printer="p2s", material="pla")
    assert any(f.rule == "G007" and not f.ok for f in rep.findings)


def test_markerless_scarf_seam_ramps_fold_into_their_layer(tmp_path):
    gc = tmp_path / "scarf_nomarkers.gcode"
    gc.write_text(_scarf_box(markers=False), encoding="utf-8")
    a = parse_gcode(gc)
    assert sorted({s.z for s in a.segments if s.in_model_block}) == [round((i + 1) * 0.2, 2) for i in range(12)]
    assert a.layer_count == 12
    assert a.layer_height_mm == 0.2
    assert a.non_planar_moves == 0
    assert a.min_layer_time_s is not None and a.min_layer_time_s > 1.0

    rep = check(gc, printer="p2s", material="pla")
    assert not any(f.rule in ("G003", "G005", "G007") and not f.ok for f in rep.findings), [
        (f.rule, f.message) for f in rep.findings if not f.ok
    ]


def test_markerless_ramp_climbing_above_its_layer_is_still_non_planar(tmp_path):
    gc = tmp_path / "ramp_up_nomarkers.gcode"
    gc.write_text(_scarf_box(markers=False, ramp_above=0.4), encoding="utf-8")
    a = parse_gcode(gc)
    assert a.non_planar_moves > 0
    assert a.max_non_planar_dz_mm > 0.0


def test_markerless_small_layer_under_a_large_one_is_not_folded(tmp_path):
    """A peg's top layer sits one full layer below a much larger plate layer; it is a real layer, not a ramp."""
    lines = ["G90", "M83", "M140 S55", "M104 S220"]
    for i in range(12):
        z = round((i + 1) * 0.2, 2)
        half = 2.0 if i < 6 else 15.0  # 6 peg layers (4 mm square), then 6 plate layers (30 mm square)
        lo, hi = 100 - half, 100 + half
        lines += [
            f"G1 X{lo:g} Y{lo:g} Z{z:g} F6000",
            f"G1 X{hi:g} Y{lo:g} E1.0 F1200",
            f"G1 X{hi:g} Y{hi:g} E1.0 F1200",
            f"G1 X{lo:g} Y{hi:g} E1.0 F1200",
            f"G1 X{lo:g} Y{lo:g} E1.0 F1200",
        ]
        if i >= 1:  # a short scarf ramp on every layer, so real layers have finely spaced neighbours too
            start = z - 0.2 + 0.021
            lines.append(f"G1 X{lo + 0.5:g} Y{lo + 0.5:g} Z{start:.3f} F6000")
            for k in range(1, 11):
                lines.append(f"G1 X{lo + 0.5 + k * 0.3:.3f} Y{lo + 0.5:g} Z{start + (z - start) * k / 10:.3f} E.003 F1200")
            lines.append(f"G1 Z{z:g}")
    gc = tmp_path / "peg_plate.gcode"
    gc.write_text("\n".join(lines) + "\n", encoding="utf-8")
    a = parse_gcode(gc)
    assert a.layer_count == 12
    assert sorted({s.z for s in a.segments}) == [round((i + 1) * 0.2, 2) for i in range(12)]


def _ring_layer(lines: list[str], z: float, prev: float | None, r: float, cx: float = 100.0, cy: float = 100.0) -> None:
    """One marker-less circular layer; from the second layer on, a scarf ramp climbs from prev + 0.01 mm to z."""
    pts = [(cx + r * math.cos(2 * math.pi * k / 48), cy + r * math.sin(2 * math.pi * k / 48)) for k in range(48)]
    if prev is not None:
        start = prev + 0.01
        steps = max(2, int(round((z - start) / 0.01)))
        lines.append(f"G1 X{pts[0][0]:.3f} Y{pts[0][1]:.3f} Z{start:.3f} F6000")
        for k in range(1, steps + 1):
            x, y = pts[k % 48]
            lines.append(f"G1 X{x:.3f} Y{y:.3f} Z{start + (z - start) * k / steps:.3f} E.003")
    lines.append(f"G1 X{pts[0][0]:.3f} Y{pts[0][1]:.3f} Z{z:.3f} F6000")
    lines += [f"G1 X{x:.3f} Y{y:.3f} E.05" for x, y in pts[1:] + pts[:1]]


@pytest.mark.parametrize(
    ("climb_mm", "feed_lines"),
    [(3.0, False), (3.0, True), (0.15, False), (0.15, True)],
    ids=["steep", "steep-feed-split", "gentle", "gentle-feed-split"],
)
def test_markerless_fine_step_non_planar_surface_still_warns(tmp_path, climb_mm, feed_lines):
    """Real non-planar lines climbing in fine steps beside scarfed layers are not scarf ramps.

    Covers a steep 3 mm climb, and a surface tilted across X whose lines each climb only 0.15 mm (under one layer
    height, but not ending at a layer top), both also with a feed-rate-only `G1 F` line between steps.
    """
    lines = ["G90", "M83"]
    prev = None
    for i in range(60):
        z = round(0.2 * (i + 1), 2)
        if z <= 6.0:
            _ring_layer(lines, z, prev, 15)
        _ring_layer(lines, z, prev, 4, cx=150, cy=150)
        prev = z
        if z == 6.0:
            steps = 60 if climb_mm > 1.0 else 15
            for line in range(30):
                x = 90 + line * 0.6
                base = 6.2 if climb_mm > 1.0 else 6.2 + line * 0.1
                lines.append(f"G1 X{x:.3f} Y85 Z{base:.3f} F6000")
                for k in range(1, steps + 1):
                    if feed_lines:
                        lines.append("G1 F1200")
                    lines.append(f"G1 X{x:.3f} Y{85 + 30 * k / steps:.3f} Z{base + climb_mm * k / steps:.3f} E.02")
                lines.append("G1 Z6 F3000")
    gc = tmp_path / "np_surface.gcode"
    gc.write_text("\n".join(lines) + "\n", encoding="utf-8")
    a = parse_gcode(gc)
    assert a.layer_count == 60
    if climb_mm > 1.0:
        assert a.non_planar_moves == 30 * 60  # every step counts, including ones that land on a real layer's Z
    assert a.non_planar_moves >= 300
    assert any(f.rule == "G007" and not f.ok for f in check(gc, printer="p2s", material="pla").findings)


def test_markerless_scarf_fallback_survives_a_brim_and_mixed_layer_heights(tmp_path):
    """A brim makes the first layer the longest by far; a 0.08 mm adaptive dome sits on 0.2 mm walls."""
    lines = ["G90", "M83", "G1 X103.5 Y100 Z0.2 F6000"]
    r = 3.5
    while r < 15:  # brim rings around the first layer
        lines += [f"G1 X{100 + r * math.cos(a / 64 * 2 * math.pi):.3f} Y{100 + r * math.sin(a / 64 * 2 * math.pi):.3f} E.03" for a in range(65)]
        r += 0.45
    zs = [round(0.2 * (i + 1), 2) for i in range(50)]
    z = 10.0
    while z < 19.9:
        z = round(z + 0.08, 2)
        zs.append(z)
    prev = None
    for z in zs:
        _ring_layer(lines, z, prev, 10.0 if z <= 10 else max(0.5, math.sqrt(max(0.0, 100 - (z - 10) ** 2))))
        prev = z
    gc = tmp_path / "brim_dome.gcode"
    gc.write_text("\n".join(lines) + "\n", encoding="utf-8")
    a = parse_gcode(gc)
    assert a.layer_count == len(zs)
    assert sorted({s.z for s in a.segments}) == zs
    assert a.non_planar_moves == 0


@pytest.mark.parametrize("neck_layers", [1, 2, 4])
def test_markerless_short_narrow_neck_keeps_its_layers(tmp_path, neck_layers):
    """A few slow, narrow neck layers between two wide plates are real layers, not ramps folded into the plate above."""
    lines = ["G90", "M83"]
    zs: list[float] = []
    prev = None
    for n, r in ((3, 30.0), (neck_layers, 3.0), (20, 30.0)):
        for _ in range(n):
            z = round((len(zs) + 1) * 0.2, 2)
            _ring_layer(lines, z, prev, r)
            zs.append(z)
            prev = z
    gc = tmp_path / "neck.gcode"
    gc.write_text("\n".join(lines).replace("F6000", "F1200") + "\n", encoding="utf-8")
    a = parse_gcode(gc)
    assert a.layer_count == len(zs)
    assert sorted({s.z for s in a.segments}) == zs
    assert a.non_planar_moves == 0
