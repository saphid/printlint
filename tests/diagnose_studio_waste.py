"""Run with an installed printlint: python tests/diagnose_studio_waste.py.

Replay #76 independently of material attribution. These synthetic paths are
accounting inputs only. No printer or private Studio files are needed.
"""

import math
import tempfile
import zipfile
from pathlib import Path

from printlint import check


def _plate(second, weights, lengths, purge, tower, stationary):
    types = ["PLA", "PLA", "PETG"]
    densities = [1.26, 1.26, 1.28]
    tools = (0, second - 1)
    lines = [
        "; HEADER_BLOCK_START",
        "; BambuStudio 02.09.02.65",
        f"; total filament weight [g] : {weights[0]},{weights[1]}",
        f"; total filament length [mm] : {lengths[0]},{lengths[1]}",
        f"; filament: 1,{second}",
        "; HEADER_BLOCK_END",
        "; CONFIG_BLOCK_START",
        "; print_sequence = by layer",
        "; filament_type = PLA;PLA;PETG",
        "; filament_density = 1.26,1.26,1.28",
        "; filament_diameter = 1.75,1.75,1.75",
        "; nozzle_volume = 110",
        "; filament_map = 1,1,1",
        "; CONFIG_BLOCK_END",
        "G90",
        "M83",
        "G28",
        "M140 S55",
        "M104 S220",
        "T0",
    ]
    # Four changes return to the original filament. Each exceeds the nozzle
    # volume, so the incoming and outgoing residuals cancel per slot.
    area = math.pi * (1.75 / 2) ** 2
    g_per_mm = [area * densities[t] / 1000 for t in tools]
    model = [lengths[i] - 2 * purge[i] - tower / 2 for i in (0, 1)]
    for layer in range(6):
        lines += ["; CHANGE_LAYER", f"; Z_HEIGHT: {(layer + 1) / 5}", f"G0 Z{(layer + 1) / 5}"]
        if layer < 4:
            i = (layer + 1) % 2
            length, tool = purge[i], tools[i]
            lines += [
                f"M620 S{tool}A",
                f"M620.10 A0 L{length:.3f}",
                f"M620.10 A1 L{length:.3f}",
                f"T{tool}",
                ";VG1 E4",
                ";VG1 E4",
                "; VFLUSH_START",
                ";VG1 E41.5",
                f";VG1 E{length - 41.5:.4f}",
                "; VFLUSH_END",
                f"M621 S{tool}A",
                "; FEATURE: Prime tower",
                "G0 X80 Y80",
                f"G1 X100 E{tower / 4} F300",
                f"G1 E{stationary / 4}",
            ]
        else:
            i = 0
        lines += ["; FEATURE: Outer wall", "G0 X100 Y100", f"G1 X140 E{model[i] / (2 if i else 4)} F300"]
    lines += ["M104 S0", "M140 S0", "M84", "T65535"]
    xml = "".join(f'<filament id="{t + 1}" type="{types[t]}" used_g="{weights[i]}"/>' for i, t in enumerate(tools))
    expected = (
        round(sum(2 * purge[i] * g_per_mm[i] for i in (0, 1)), 2),
        round(tower / 2 * sum(g_per_mm), 2),
    )
    return "\n".join(lines) + "\n", f'<config><plate><metadata key="printer_model_id" value="N7"/>{xml}</plate></config>', expected


def main():
    cases = [
        (3, (2.45, 1.26), (807.64, 409.09), (196.235, 133.4563), 170.3916, 16.0, (2.01, 0.52, 2.14)),
        (2, (1.81, 1.31), (597.45, 432.70), (108.0954, 145.513), 132.6378, 17.6, (1.54, 0.40, 1.64)),
    ]
    with tempfile.TemporaryDirectory() as directory:
        for second, weights, lengths, purge, tower, stationary, expected in cases:
            code, xml, (flush_g, tower_g) = _plate(second, weights, lengths, purge, tower, stationary)
            waste = round(flush_g + tower_g, 2)
            assert (flush_g, tower_g, round(waste / round(sum(weights) - waste, 2), 2)) == expected
            raw = Path(directory) / "plate_1.gcode"
            raw.write_text(code)
            packed = raw.with_suffix(".gcode.3mf")
            with zipfile.ZipFile(packed, "w") as archive:
                archive.write(raw, "Metadata/plate_1.gcode")
                archive.writestr("Metadata/slice_info.config", xml)
            for target in (raw, packed):
                report = check(target, printer="p2s")
                g = report.metrics["gcode"]
                assert (g["tool_changes"], g["layer_count"], g["filament_g"]) == (4, 6, round(sum(weights), 2))
                (finding,) = [f for f in report.findings if f.rule == "G011"]
                actual = (g["flush_g"], g["prime_tower_g"], finding.hint["waste_ratio"])
                print(
                    f"Slots 1,{second} {target.name}  flush g / tower g / ratio {actual}  G011 "
                    f"{'pass' if finding.ok else 'warn'}  expected {expected} warn"
                )


if __name__ == "__main__":
    main()
