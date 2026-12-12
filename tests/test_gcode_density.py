import json
import zipfile

import pytest

from printlint import check, parse_gcode
from printlint.cli import main
from printlint.mcp_server import call_tool

PATH = """G90
M83
G28
M140 S55
M104 S220
;Z:0.2
G0 X100 Y100 Z0.2
G1 X130 E1 F300
G1 Y130 E1
G1 X100 E1
G1 Y100 E1
M104 S0
M140 S0
M84
"""


@pytest.mark.parametrize("strict", [False, True])
def test_matching_id_zero_mass_cli_and_mcp(tmp_path, capsys, strict):
    target = tmp_path / "plate.gcode"
    target.write_text(
        "; printer_model_id = N7\n; total filament weight [g] : 0.00\n; total filament length [mm] : 100\n"
        "; filament_density: 0\n; filament_type = PLA\n" + PATH
    )
    args = ["check", str(target), "--printer", "p2s"] + (["--strict"] if strict else [])
    assert main(args) == 1
    text = capsys.readouterr().out
    assert main([*args, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report == call_tool("printlint_check", {"target": str(target), "printer": "p2s", "strict": strict})
    assert not report["passed"] and not report["checks"]["G008"]
    (finding,) = [item for item in report["findings"] if item["rule"] == "G008"]
    assert "density" in finding["plain"] and "mass" in finding["plain"]
    assert "reload" in finding["fix"].lower() and "inherited" in finding["fix"] and "slice again" in finding["fix"]
    assert finding["plain"] in text and finding["fix"] in text
    assert report["metrics"]["gcode"]["filament_g"] is None
    assert report["metrics"]["gcode"]["layer_count"] == 1
    errors = [item.message for item in check(target, printer="p1s").errors if item.rule == "G008"]
    assert len(errors) == 2 and any("sliced for printer" in message for message in errors)


@pytest.mark.parametrize(("bad", "usage"), [
    ("0", "T0\nG0 X90 Y90 Z0.2\nG1 X91 E1\nT2"),
    ("-1", "; filament used [mm] = 20,0,10"),
    ("nan", "; filament used [g] = 2,0,1"),
    ("inf", "; total filament length [mm] : 20,0,10"),
    ("bad", "; total filament weight [g] : 2,0,1"),
])
def test_nonfirst_used_slot_invalid_even_without_printer_or_total(tmp_path, bad, usage):
    target = tmp_path / "multi.gcode"
    target.write_text(f"; filament_density = 1.24;;{bad}\n{usage}\n" + PATH)
    report = check(target, printer="generic")
    errors = [item for item in report.errors if item.rule == "G008"]
    assert len(errors) == 1 and "3" in errors[0].message
    assert all(report.metrics["gcode"][key] is None for key in ("filament_g", "flush_g", "prime_tower_g"))


def test_last_real_tool_and_implicit_first_tool_both_deposit(tmp_path):
    target = tmp_path / "tools.gcode"
    density = ",".join(["0", *(["1.26"] * 253), "0", "0"])
    target.write_text(f"; filament_density = {density}\n" + PATH.replace("G1 Y130", "T254\nT255\nG1 Y130"))
    report = check(target, printer="generic")
    (error,) = [item for item in report.errors if item.rule == "G008"]
    assert "slots 1, 255" in error.message and "256" not in error.message


@pytest.mark.parametrize("usage", ["filament used [g]", "total filament weight [g]", "xml"])
@pytest.mark.parametrize("mixed", [True, False])
def test_zero_grams_before_tool_change_does_not_hide_deposition(tmp_path, usage, mixed):
    code = "; filament_density = 0,1.26\n" + (PATH.replace("G1 Y130", "T1\nG1 Y130") if mixed else "T1\n" + PATH)
    if usage == "xml":
        target = tmp_path / "tools.gcode.3mf"
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("Metadata/plate_1.gcode", code)
            archive.writestr("Metadata/slice_info.config", '<config><plate><metadata key="printer_model_id" value="N7"/>'
                             '<filament id="1" used_g="0"/><filament id="2" used_g="0.01"/></plate></config>')
    else:
        target = tmp_path / "tools.gcode"
        target.write_text(f"; {usage} = 0.00,0.01\n" + code)
    report = check(target, printer="p2s", multicolor=True)
    errors = [item for item in report.errors if item.rule == "G008"]
    mass = [report.metrics["gcode"][key] for key in ("filament_g", "flush_g", "prime_tower_g")]
    if mixed:
        assert len(errors) == 1 and "slot 1;" in errors[0].message
        assert mass == [None, None, None]
    else:
        assert not errors and mass == [0.01, 0, 0]


@pytest.mark.parametrize("identity", ["", 'id="abc"', 'id="0"', 'id="256"', 'id="3"'])
def test_implicit_only_deposition_uses_usable_sparse_id_or_default(tmp_path, identity):
    target = tmp_path / "sparse.gcode.3mf"
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", "; filament_density = 0,0,1.26\n" + PATH)
        archive.writestr("Metadata/slice_info.config", f'<config><plate><filament {identity} used_m="1"/></plate></config>')
    report = check(target, printer="generic")
    errors = [item for item in report.errors if item.rule == "G008"]
    if identity == 'id="3"':
        assert not errors and report.metrics["gcode"]["filament_g"] is not None
    else:
        assert len(errors) == 1 and "slot 1;" in errors[0].message
        assert all(report.metrics["gcode"][key] is None for key in ("filament_g", "flush_g", "prime_tower_g"))


def test_single_plate_deposition_with_only_zero_weight(tmp_path):
    target = tmp_path / "single.gcode.3mf"
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", "; filament_density = 0\n" + PATH)
        archive.writestr("Metadata/slice_info.config", '<config><plate><filament id="1" used_g="0"/></plate></config>')
    report = check(target, printer="generic")
    assert not report.by_check["G008"] and report.metrics["gcode"]["filament_g"] is None


@pytest.mark.parametrize("slots", [(1, 3), (3, 1), (5, 3, 1, 3)])
def test_all_possible_slots_invalid_without_identifying_the_depositing_slot(tmp_path, slots):
    target = tmp_path / "candidate.gcode.3mf"
    rows = "".join(f'<filament id="{slot}" used_g="0"/>' for slot in slots)
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("Metadata/project_settings.config", json.dumps({"filament_density": [0, 1.26, -1, None, 0]}))
        archive.writestr("Metadata/slice_info.config", f"""<config>
            <plate><metadata key="index" value="1"/>{rows}</plate>
            <plate><metadata key="index" value="2"/><filament id="2" used_g="2"/></plate>
            </config>""")
        for plate in (1, 2):
            archive.writestr(f"Metadata/plate_{plate}.gcode", PATH)
    report = check(target, printer="generic")
    (error,) = [item for item in report.errors if item.rule == "G008"]
    assert error.part == "candidate.gcode.3mf:plate_1"
    assert "filament_density" in error.message and "unknown" in error.message
    assert "used filament slots" not in error.message
    metrics = report.metrics["gcode"]
    bad, good = metrics["plates"]
    for key in ("filament_g", "flush_g", "prime_tower_g"):
        assert metrics[key] is bad[key] is None
        assert good[key] is not None
    assert check(target, printer="generic", plate=2).metrics["gcode"]["filament_g"] == 2


@pytest.mark.parametrize(("density", "code"), [
    ("0,0,1.26", PATH),
    ("0,0", PATH),
    ("0,1.26,0", "T1\n" + PATH),
    ("0,1.26,0", "; filament used [g] = 0,1,0\n" + PATH),
    ("0,1.26,0", "G0 X100 Y100 Z0.2\n"),
])
def test_ambiguous_rows_alone_do_not_prove_invalid_density(tmp_path, density, code):
    target = tmp_path / "idle.gcode.3mf"
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", f"; filament_density = {density}\n{code}")
        archive.writestr("Metadata/slice_info.config", '<config><plate><filament id="3" used_g="0"/>'
                         '<filament id="1" used_g="0"/></plate></config>')
    report = check(target, printer="generic")
    assert not any(item.rule == "G008" for item in report.errors)
    assert report.metrics["gcode"]["filament_g"] is not None


@pytest.mark.parametrize("density", ["", "; filament_density = 0,1.26,0\n", "; filament_density = ,1.26,\n"])
def test_inactive_slots_and_smaller_bed_are_not_drift(tmp_path, density):
    target = tmp_path / "custom.gcode"
    target.write_text(
        "; printer_model_id = N7\n; printable_area = 0x0,200x0,200x200,0x200\n; filament_type = PLA;PLA;PLA\n"
        + density + "; total filament weight [g] : 2\nT0\nT1\n" + PATH + "T2\n"
    )
    custom = tmp_path / "profile.toml"
    custom.write_text('[printer]\nbase = "p2s"\nname = "my_box"\n')
    for options in ({"printer": "generic"}, {"profile_file": custom}):
        report = check(target, material="pla", **options)
        assert [item.ok for item in report.findings if item.rule == "G008"] == [True]
        assert report.metrics["gcode"]["filament_g"] == 2


@pytest.mark.parametrize("usage", ['used_m="1.2"', 'used_for_support="true"', 'used_for_object="true"'])
def test_project_density_uses_sparse_plate_ids_and_preserves_good_plate(tmp_path, usage):
    target = tmp_path / "mixed.gcode.3mf"
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("Metadata/project_settings.config", json.dumps({"filament_density": [1.26, None, 0]}))
        archive.writestr("Metadata/slice_info.config", f"""<config>
            <plate><metadata key="index" value="7"/><metadata key="printer_model_id" value="N7"/>
              <filament id="3" used_g="0" {usage}/><filament id="1" used_g="1"/></plate>
            <plate><metadata key="index" value="2"/><metadata key="printer_model_id" value="N7"/>
              <filament id="3" used_g="0" used_m="0"/><filament id="1" used_g="2"/></plate>
            </config>""")
        archive.writestr("Metadata/plate_7.gcode", "; filament_density = 1.26,1.26,1.26\n" + PATH)
        archive.writestr("Metadata/plate_2.gcode", PATH)
    report = check(target, printer="p2s")
    assert [(item.part, item.ok) for item in report.findings if item.rule == "G008"] == [
        ("mixed.gcode.3mf:plate_2", True), ("mixed.gcode.3mf:plate_7", False)
    ]
    metrics = report.metrics["gcode"]
    assert metrics["filament_g"] is None and [plate["filament_g"] for plate in metrics["plates"]] == [2, None]
    assert parse_gcode(target, plate=2).filament_g == 2
    assert parse_gcode(target, plate=7).filament_g is None
