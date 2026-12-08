"""Scarf-joint seams (Bambu Studio / OrcaSlicer) ramp Z inside one planar layer.

Layer grouping must follow the slicer's layer-change markers (`; Z_HEIGHT:` / `;Z:`),
not every unique extrusion Z, or layer_count, layer_height_mm, G003, G005 and G007 all break.
"""

from __future__ import annotations

from printlint import check, parse_gcode


def _scarf_box(*, layers: int = 12, layer_h: float = 0.2, bambu: bool = True, ramp_above: float = 0.0) -> str:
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
        if bambu:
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
