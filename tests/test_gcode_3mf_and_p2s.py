"""Tests for Bambu Lab P2S profile, multi-plate .gcode.3mf, AMS-aware G006, drift G008, and aux-fan G009."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from printlint import check, check_gcode, inspect_target, parse_gcode
from printlint.cli import main as cli_main
from printlint.gcode import gcode_plate_numbers
from printlint.mcp_server import call_tool
from printlint.profiles import PRINTER_PROFILES, resolve_profile


def _make_box_gcode(
    *,
    x0: float = 100.0,
    y0: float = 100.0,
    x1: float = 130.0,
    y1: float = 130.0,
    layers: int = 5,
    layer_h: float = 0.2,
    bed_temp: int = 55,
    nozzle_temp: int = 220,
    include_start: bool = True,
    include_end: bool = True,
    tool_cmds: list[str] | None = None,
    header_comments: list[str] | None = None,
    floating_layer: bool = False,
    start_purge_in_left: bool = False,
    brim_in_left: bool = False,
) -> str:
    lines: list[str] = []
    if header_comments:
        lines.extend(header_comments)
    lines += ["G90", "M83"]
    if include_start:
        lines += ["; MACHINE_START_GCODE", "G28", f"M140 S{bed_temp}", f"M104 S{nozzle_temp}"]
        if start_purge_in_left:
            lines += ["G0 X4.0 Y100.0 Z0.2 F6000", "G1 X4.0 Y180.0 E3.0 F1000"]
        lines.append("; EXECUTABLE_BLOCK_START")
    if tool_cmds:
        lines.extend(tool_cmds)
    if brim_in_left:
        lines += [";Z:0.2", ";TYPE:Brim"]
        for k in range(12):
            y = 100.0 + k * 2.0
            lines += [f"G0 X4.0 Y{y:.1f} Z0.2 F6000", f"G1 X16.0 Y{y:.1f} E0.5 F1200"]
    for i in range(layers):
        z = round((i + 1) * layer_h, 2)
        lines += [
            f";Z:{z:.2f}",
            ";TYPE:Outer wall",
            f"G0 X{x0:.2f} Y{y0:.2f} Z{z:.2f} F6000",
            f"G1 X{x1:.2f} Y{y0:.2f} E1.0 F1200",
            f"G1 X{x1:.2f} Y{y1:.2f} E1.0 F1200",
            f"G1 X{x0:.2f} Y{y1:.2f} E1.0 F1200",
            f"G1 X{x0:.2f} Y{y0:.2f} E1.0 F1200",
        ]
    if floating_layer:
        z_flt = round((layers + 1) * layer_h, 2)
        lines += [f";Z:{z_flt:.2f}", ";TYPE:Outer wall"]
        for k in range(10):
            fx = 200.0 + k * 0.8
            lines += [f"G0 X{fx:.1f} Y200.0 Z{z_flt:.2f} F6000", f"G1 X{fx + 0.6:.1f} Y200.0 E0.05 F1200"]
    if include_end:
        lines += ["M104 S0", "M140 S0", "M84"]
    return "\n".join(lines) + "\n"


def _write_3mf(
    path: Path,
    plates: dict[str, str],
    *,
    slice_info_xml: str | None = None,
    project_settings: dict | None = None,
) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for member, content in plates.items():
            zf.writestr(member, content)
        if slice_info_xml is not None:
            zf.writestr("Metadata/slice_info.config", slice_info_xml)
        if project_settings is not None:
            zf.writestr("Metadata/project_settings.config", json.dumps(project_settings))
    return path


# --- 1. Bambu Lab P2S profile, exclusion zone, active chamber cooling ------


def test_p2s_profile_attributes_cli_mcp_and_custom_toml(tmp_path, capsys):
    p2s = PRINTER_PROFILES["p2s"]
    assert p2s.bed_mm == (256.0, 256.0, 256.0)
    assert p2s.enclosed is True
    assert p2s.active_chamber_cooling is True
    assert p2s.exclusion_zones_mm == ()
    assert p2s.aux_fan_zones_mm == ((0.0, 0.0, 18.0, 256.0),)

    # P1S and X1C retain exclusion zone and gain left-side aux fan zone
    for name in ("p1s", "x1c"):
        p = PRINTER_PROFILES[name]
        assert p.active_chamber_cooling is False
        assert p.exclusion_zones_mm == ((0.0, 0.0, 18.0, 28.0),)
        assert p.aux_fan_zones_mm == ((0.0, 0.0, 18.0, 256.0),)

    # PrintProfile.to_dict exposes active_chamber_cooling & aux_fan_zones_mm
    prof = resolve_profile("p2s", "pla")
    d = prof.to_dict()
    assert d["printer"] == "p2s"
    assert d["active_chamber_cooling"] is True
    assert d["exclusion_zones_mm"] == []
    assert d["aux_fan_zones_mm"] == [[0.0, 0.0, 18.0, 256.0]]

    # CLI profiles (--json and text) and MCP printlint_profiles expose p2s & new fields
    assert cli_main(["profiles", "--json"]) == 0
    cli_json = json.loads(capsys.readouterr().out)
    assert cli_json["printers"]["p2s"]["active_chamber_cooling"] is True
    assert cli_json["printers"]["p2s"]["exclusion_zones_mm"] == []
    assert cli_json["printers"]["p2s"]["aux_fan_zones_mm"] == [[0.0, 0.0, 18.0, 256.0]]

    assert cli_main(["profiles"]) == 0
    cli_txt = capsys.readouterr().out
    assert "p2s" in cli_txt and "active chamber cooling" in cli_txt

    mcp_profs = call_tool("printlint_profiles", {})
    assert mcp_profs["printers"]["p2s"]["active_chamber_cooling"] is True
    assert mcp_profs["printers"]["p1s"]["aux_fan_zones_mm"] == [[0.0, 0.0, 18.0, 256.0]]

    # Custom TOML profile loading supports active_chamber_cooling & aux_fan_zones_mm
    toml_p = tmp_path / "custom_cooled.toml"
    toml_p.write_text(
        '[printer]\nbase = "generic"\nname = "custom_box"\nenclosed = true\n'
        "active_chamber_cooling = true\naux_fan_zones_mm = [[230.0, 0.0, 250.0, 250.0]]\n",
        encoding="utf-8",
    )
    custom = resolve_profile(printer=None, material="pla", profile_file=toml_p)
    assert custom.printer.active_chamber_cooling is True
    assert custom.aux_fan_zones_mm == ((230.0, 0.0, 250.0, 250.0),)


def test_p2s_no_front_left_exclusion_zone_and_g004_active_chamber_cooling(tmp_path):
    # Front-left print inside (0..18, 0..28): fails G001 on P1S, passes G001 on P2S
    corner_gc = tmp_path / "front_left.gcode"
    corner_gc.write_text(
        _make_box_gcode(x0=4.0, y0=6.0, x1=14.0, y1=20.0, layers=4, bed_temp=55),
        encoding="utf-8",
    )
    rep_p1s = check(corner_gc, printer="p1s", material="pla")
    assert rep_p1s.by_check["G001"] is False

    rep_p2s = check(corner_gc, printer="p2s", material="pla")
    assert rep_p2s.by_check["G001"] is True

    # G004: 55 C bed with PLA (softening 50 C) warns on P1S, passes with active chamber cooling on P2S
    centered_gc = tmp_path / "pla_55c.gcode"
    centered_gc.write_text(_make_box_gcode(layers=6, bed_temp=55), encoding="utf-8")

    findings_p1s, _ = check_gcode(centered_gc, resolve_profile("p1s", "pla"))
    g004_p1s = next(f for f in findings_p1s if f.rule == "G004")
    assert g004_p1s.ok is False
    assert "door open" in g004_p1s.message

    findings_p2s, _ = check_gcode(centered_gc, resolve_profile("p2s", "pla"))
    g004_p2s = next(f for f in findings_p2s if f.rule == "G004")
    assert g004_p2s.ok is True
    assert "active chamber cooling" in g004_p2s.message
    assert "door open" not in g004_p2s.message

    # Also passes for PETG at 75 C on P2S
    petg_gc = tmp_path / "petg_75c.gcode"
    petg_gc.write_text(_make_box_gcode(layers=6, bed_temp=75), encoding="utf-8")
    g004_petg = next(f for f in check_gcode(petg_gc, resolve_profile("p2s", "petg"))[0] if f.rule == "G004")
    assert g004_petg.ok is True
    assert "active chamber cooling" in g004_petg.message


# --- 2. Multi-plate .gcode.3mf parsing, numeric sorting, and checks --------


def test_multiplate_gcode_3mf_numeric_order_per_plate_checks_and_aggregation(tmp_path):
    slice_xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <plate>
    <metadata key="index" value="1"/>
    <metadata key="printer_model_id" value="N7"/>
    <metadata key="nozzle_diameters" value="0.4"/>
    <metadata key="prediction" value="1200"/>
    <metadata key="weight" value="15.5"/>
    <filament id="1" tray_info_idx="GFA00" type="PLA" color="#111111" used_m="5.1" used_g="15.5"/>
  </plate>
  <plate>
    <metadata key="index" value="2"/>
    <metadata key="printer_model_id" value="N7"/>
    <metadata key="nozzle_diameters" value="0.4"/>
    <metadata key="prediction" value="1800"/>
    <metadata key="weight" value="22.0"/>
    <filament id="1" tray_info_idx="GFA00" type="PLA" color="#111111" used_m="4.0" used_g="12.0"/>
    <filament id="2" tray_info_idx="GFA00" type="PLA" color="#FFFFFF" used_m="3.3" used_g="10.0"/>
  </plate>
  <plate>
    <metadata key="index" value="10"/>
    <metadata key="printer_model_id" value="N7"/>
    <metadata key="nozzle_diameters" value="0.4"/>
    <metadata key="prediction" value="600"/>
    <metadata key="weight" value="8.5"/>
    <filament id="2" tray_info_idx="GFA00" type="PLA" color="#FFFFFF" used_m="2.8" used_g="8.5"/>
  </plate>
</config>
"""
    # Insert out of order (plate_10 before plate_2) to verify numeric plate sorting
    archive = _write_3mf(
        tmp_path / "job.gcode.3mf",
        {
            "Metadata/plate_10.gcode": _make_box_gcode(layers=4, bed_temp=55),
            "Metadata/plate_1.gcode": _make_box_gcode(layers=5, bed_temp=55),
            "Metadata/plate_2.gcode": _make_box_gcode(layers=5, bed_temp=55, floating_layer=True),
        },
        slice_info_xml=slice_xml,
        project_settings={"printer_model": "Bambu Lab P2S", "nozzle_diameter": ["0.4"], "curr_bed_type": "Textured PEI Plate"},
    )

    rep = check(archive, printer="p2s", material="pla")
    assert rep.passed is False
    assert rep.by_check["G003"] is False

    # Plate labels sorted numerically: plate_1, plate_2, plate_10
    gm = rep.metrics["gcode"]
    assert gm["plate_count"] == 3
    assert [p["plate"] for p in gm["plates"]] == ["plate_1", "plate_2", "plate_10"]
    assert gm["filament_g"] == 46.0  # 15.5 + 22.0 + 8.5
    assert gm["print_time_s"] == 3600.0  # 1200 + 1800 + 600
    assert gm["layer_count"] == 15  # 5 + 6 (5+floating) + 4

    # Per-plate finding tagging catches floating island specifically on plate_2
    g003_by_part = {f.part: f for f in rep.findings if f.rule == "G003"}
    assert g003_by_part["job.gcode.3mf:plate_1"].ok is True
    assert g003_by_part["job.gcode.3mf:plate_2"].ok is False
    assert g003_by_part["job.gcode.3mf:plate_10"].ok is True

    # Aggregated filaments across plates sum slot 1 (27.5 g) and slot 2 (18.5 g)
    by_slot = {f["id"]: f for f in gm["filaments"]}
    assert by_slot["1"]["used_g"] == 27.5
    assert by_slot["2"]["used_g"] == 18.5
    assert gm["printer_model"] == "Bambu Lab P2S"
    assert gm["printer_model_id"] == "N7"
    assert gm["nozzle_diameter_mm"] == 0.4

    # Single-plate .gcode.3mf keeps backward-compatible part=p.name (no :plate_1 suffix)
    single = _write_3mf(
        tmp_path / "single.gcode.3mf",
        {"Metadata/plate_1.gcode": _make_box_gcode(layers=5, bed_temp=55)},
    )
    rep_single = check(single, printer="p2s", material="pla")
    assert rep_single.passed is True
    assert all(f.part == "single.gcode.3mf" for f in rep_single.findings)


# --- 3. AMS-aware G006 -----------------------------------------------------


def test_ams_aware_g006_autodetect_and_flags(tmp_path):
    # 1. Auto-detected intentional multicolor via slice_info.config (>1 filament)
    ams_xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <plate>
    <metadata key="index" value="1"/>
    <metadata key="printer_model_id" value="N7"/>
    <metadata key="nozzle_diameters" value="0.4"/>
    <filament id="1" tray_info_idx="GFA00" type="PLA" color="#000000" used_m="5.0" used_g="15.0"/>
    <filament id="2" tray_info_idx="GFA00" type="PLA" color="#FF0000" used_m="2.5" used_g="7.5"/>
  </plate>
</config>
"""
    ams_3mf = _write_3mf(
        tmp_path / "ams_color.gcode.3mf",
        {"Metadata/plate_1.gcode": _make_box_gcode(layers=5, bed_temp=55, tool_cmds=["T0", "T1", "T0"])},
        slice_info_xml=ams_xml,
    )
    rep_ams = check(ams_3mf, printer="p2s", material="pla")
    assert rep_ams.passed and rep_ams.passed_strict
    g006_ams = next(f for f in rep_ams.findings if f.rule == "G006")
    assert g006_ams.ok is True
    assert "2 AMS filament change(s) across 2 declared filaments" in g006_ams.message

    # Explicit multicolor=False forces single-filament expectation -> warns on tool changes
    rep_forced_single = check(ams_3mf, printer="p2s", material="pla", multicolor=False)
    g006_forced = next(f for f in rep_forced_single.findings if f.rule == "G006")
    assert g006_forced.ok is False

    # 2. Single-filament slice_info (second slot has used_g=0) with unexpected T1 -> still warns
    single_xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <plate>
    <metadata key="index" value="1"/>
    <metadata key="printer_model_id" value="N7"/>
    <metadata key="nozzle_diameters" value="0.4"/>
    <filament id="1" tray_info_idx="GFA00" type="PLA" color="#000000" used_m="5.0" used_g="15.0"/>
    <filament id="2" tray_info_idx="GFA00" type="PLA" color="#FFFFFF" used_m="0.0" used_g="0.0"/>
  </plate>
</config>
"""
    unexpected_3mf = _write_3mf(
        tmp_path / "unexpected_swap.gcode.3mf",
        {"Metadata/plate_1.gcode": _make_box_gcode(layers=5, bed_temp=55, tool_cmds=["T0", "T1"])},
        slice_info_xml=single_xml,
    )
    rep_unexp = check(unexpected_3mf, printer="p2s", material="pla")
    assert any(w.rule == "G006" and not w.ok for w in rep_unexp.warnings)

    # 3. Plain .gcode with multiple non-zero header weights auto-detects multicolor
    multi_hdr = tmp_path / "header_multi.gcode"
    multi_hdr.write_text(
        _make_box_gcode(
            layers=5,
            bed_temp=55,
            tool_cmds=["T0", "T1"],
            header_comments=["; filament used [g] = 10.5, 4.2", "; filament_type = PLA;PLA"],
        ),
        encoding="utf-8",
    )
    rep_hdr = check(multi_hdr, printer="p2s", material="pla")
    g006_hdr = next(f for f in rep_hdr.findings if f.rule == "G006")
    assert g006_hdr.ok is True

    # 4. Plain .gcode without metadata: warns by default, passes with --multicolor (CLI) and MCP multicolor=True
    bare_swap = tmp_path / "bare_swap.gcode"
    bare_swap.write_text(_make_box_gcode(layers=5, bed_temp=55, tool_cmds=["T0", "T1"]), encoding="utf-8")
    assert any(w.rule == "G006" and not w.ok for w in check(bare_swap, printer="p2s", material="pla").warnings)

    assert cli_main(["check", str(bare_swap), "--printer", "p2s", "--material", "pla", "--strict"]) == 1
    assert cli_main(["check", str(bare_swap), "--printer", "p2s", "--material", "pla", "--multicolor", "--strict"]) == 0

    mcp_res = call_tool(
        "printlint_check",
        {"target": str(bare_swap), "printer": "p2s", "material": "pla", "multicolor": True, "strict": True},
    )
    assert mcp_res["passed"] is True


# --- 4. Slicer / profile drift (G008) --------------------------------------


@pytest.mark.parametrize("indices", [(2, 1), (1, 2), (2,), ()])
@pytest.mark.parametrize("reverse", [False, True])
def test_named_member_uses_a_free_plate_number(tmp_path, indices, reverse):
    header = ["; printer_model = Bambu Lab P1S", "; nozzle_diameter = 0.6"]
    members = [("plate_2.gcode", _make_box_gcode()), ("custom.gcode", _make_box_gcode(header_comments=header))]
    records = []
    for number in indices:
        model, nozzle = ("C12", 0.6) if number == 1 else ("N1", 0.4)
        records.append(
            f'<plate><metadata key="index" value="{number}"/><metadata key="printer_model_id" value="{model}"/>'
            f'<metadata key="nozzle_diameters" value="{nozzle}"/></plate>'
        )
    xml = "<config>" + "".join(records) + "</config>" if records else None
    archive = _write_3mf(tmp_path / "mixed.gcode.3mf", dict(reversed(members) if reverse else members), slice_info_xml=xml)
    assert gcode_plate_numbers(archive) == [1, 2]
    for selection in (None, 1, 2):
        report = check(archive, printer="a1mini", nozzle_mm=0.4, plate=selection)
        expected = [(1, "custom"), (2, "plate_2")]
        plates = report.metrics["gcode"]["plates"]
        assert [(row["plate_number"], row["plate"]) for row in plates] == [pair for pair in expected if selection in (None, pair[0])]
        assert report.passed_strict is (selection == 2)
        errors = [row for row in report.errors if row.rule == "G008"]
        assert len(errors) == (0 if selection == 2 else 2)
        assert all(row.part.endswith(":custom") for row in errors)


def test_duplicate_plate_numbers_are_ambiguous(tmp_path):
    members = {name: _make_box_gcode() for name in ("plate_2.gcode", "Metadata/plate_02.gcode")}
    archive = _write_3mf(tmp_path / "duplicate.gcode.3mf", members)
    with pytest.raises(ValueError, match="duplicate plate number 2"):
        gcode_plate_numbers(archive)
    for selection in (None, 2):
        with pytest.raises(ValueError, match="duplicate plate number 2"):
            parse_gcode(archive, plate=selection)
    record = '<plate><metadata key="index" value="2"/></plate>'
    archive = _write_3mf(archive, {"plate_2.gcode": _make_box_gcode()}, slice_info_xml=f"<config>{record}{record}</config>")
    with pytest.raises(ValueError, match="duplicate plate number 2"):
        parse_gcode(archive)


@pytest.mark.parametrize("missing", [1, 2])
def test_indexed_slice_metadata_cannot_override_another_plate(tmp_path, missing):
    present = 3 - missing
    header = ["; printer_model = Bambu Lab P1S", "; nozzle_diameter = 0.6"]
    plates = {
        f"Metadata/plate_{present}.gcode": _make_box_gcode(),
        f"Metadata/plate_{missing}.gcode": _make_box_gcode(header_comments=header),
    }
    xml = (
        f'<config><plate><metadata key="index" value="{present}"/>'
        '<metadata key="printer_model_id" value="N1"/><metadata key="nozzle_diameters" value="0.4"/></plate></config>'
    )
    archive = _write_3mf(tmp_path / "pair.gcode.3mf", plates, slice_info_xml=xml)
    assert not parse_gcode(archive, plate=missing).slice_info_present
    assert check(archive, printer="a1mini", nozzle_mm=0.4, plate=present).passed_strict
    for selection in (None, missing):
        report = check(archive, printer="a1mini", nozzle_mm=0.4, plate=selection)
        errors = [row for row in report.errors if row.rule == "G008"]
        assert len(errors) == 2 and all(row.part.endswith(f":plate_{missing}") for row in errors)
        assert any("P1S" in row.message for row in errors)
        assert any("0.6" in row.message for row in errors)


@pytest.mark.parametrize("metadata", [((2, "C12"), (1, "N1")), ((None, "N1"), (None, "C12")), ((2, "C12"), (None, "N1"))])
def test_slice_records_follow_indices_before_positional_fallback(tmp_path, metadata):
    records = []
    for index, model in metadata:
        key = f'<metadata key="index" value="{index}"/>' if index is not None else ""
        records.append(f'<plate>{key}<metadata key="printer_model_id" value="{model}"/></plate>')
    plates = {f"Metadata/plate_{number}.gcode": _make_box_gcode() for number in (2, 1)}
    archive = _write_3mf(tmp_path / "pair.gcode.3mf", plates, slice_info_xml="<config>" + "".join(records) + "</config>")
    assert [parse_gcode(archive, plate=number).printer_model_id for number in (1, 2)] == ["N1", "C12"]


@pytest.mark.parametrize("model_id", [None, "", "  ", "N1"])
def test_named_slice_record_requires_a_printer_id(tmp_path, model_id):
    header = _make_box_gcode(header_comments=["; printer_model = Bambu Lab A1 mini"])
    plain = tmp_path / "single.gcode"
    plain.write_text(header)
    assert check(plain, printer="a1mini").passed_strict
    record = '<metadata key="printer_model" value="Bambu Lab A1 mini"/>'
    if model_id is not None:
        record += f'<metadata key="printer_model_id" value="{model_id}"/>'
    archive = _write_3mf(
        tmp_path / "named.gcode.3mf", {"Metadata/plate_1.gcode": header}, slice_info_xml=f"<config><plate>{record}</plate></config>"
    )
    report = check(archive, printer="a1mini")
    assert report.passed and report.passed_strict is (model_id == "N1")
    warnings = [row for row in report.warnings if not row.ok]
    if model_id != "N1":
        warning, = warnings
        assert warning.rule == "G008" and "printer_model_id" in warning.message
        assert "A1 mini" in warning.plain
    else:
        assert not warnings


def test_g008_printer_mismatch_dropped_id_nozzle_and_material_drift(tmp_path):
    # 1. Printer mismatch: sliced for P1S (C12), checked against explicit --printer p2s -> error!
    p1s_xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <plate>
    <metadata key="index" value="1"/>
    <metadata key="printer_model_id" value="C12"/>
    <metadata key="nozzle_diameters" value="0.4"/>
    <filament id="1" type="PLA" color="#000000" used_m="4.0" used_g="12.0"/>
  </plate>
</config>
"""
    p1s_3mf = _write_3mf(
        tmp_path / "for_p1s.gcode.3mf",
        {"Metadata/plate_1.gcode": _make_box_gcode(layers=5, bed_temp=55)},
        slice_info_xml=p1s_xml,
    )
    rep_mismatch = check(p1s_3mf, printer="p2s", material="pla")
    assert rep_mismatch.passed is False
    assert rep_mismatch.by_check["G008"] is False
    g008_err = next(f for f in rep_mismatch.findings if f.rule == "G008" and not f.ok)
    assert g008_err.severity == "error" and g008_err.tier == 2

    # Same file checked WITHOUT explicit --printer (defaults to p1s) -> matches C12, no mismatch!
    rep_default_ok = check(p1s_3mf, material="pla")
    assert not any(f.rule == "G008" and not f.ok for f in rep_default_ok.findings)

    # Sliced for P2S (N7), checked without explicit --printer (defaults to p1s) -> warning (not error)
    p2s_xml = p1s_xml.replace('value="C12"', 'value="N7"')
    p2s_3mf = _write_3mf(
        tmp_path / "for_p2s.gcode.3mf",
        {"Metadata/plate_1.gcode": _make_box_gcode(layers=5, bed_temp=55)},
        slice_info_xml=p2s_xml,
    )
    rep_implicit = check(p2s_3mf, material="pla")
    g008_warn = next(f for f in rep_implicit.findings if f.rule == "G008" and not f.ok)
    assert g008_warn.severity == "warning" and g008_warn.tier == 2

    # Checked against generic -> no printer mismatch
    rep_generic = check(p2s_3mf, printer="generic", material="pla")
    assert not any(f.rule == "G008" and not f.ok for f in rep_generic.findings)

    # 2. Dropped printer_model_id (classic Bambu Studio adaptive re-slice bug!) -> G008 warning
    dropped_xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <plate>
    <metadata key="index" value="1"/>
    <metadata key="printer_model_id" value=""/>
    <metadata key="nozzle_diameters" value="0.4"/>
    <filament id="1" type="PLA" color="#000000" used_m="4.0" used_g="12.0"/>
  </plate>
</config>
"""
    dropped_3mf = _write_3mf(
        tmp_path / "dropped_id.gcode.3mf",
        {"Metadata/plate_1.gcode": _make_box_gcode(layers=5, bed_temp=55)},
        slice_info_xml=dropped_xml,
    )
    rep_drop = check(dropped_3mf, printer="p2s", material="pla")
    assert rep_drop.passed is True
    assert rep_drop.passed_strict is False
    g008_drop = next(f for f in rep_drop.warnings if f.rule == "G008" and not f.ok)
    assert g008_drop.tier == 2
    assert "printer_model_id" in g008_drop.message
    assert g008_drop.plain and "cannot verify the target by ID" in g008_drop.plain

    named = _write_3mf(
        tmp_path / "named.gcode.3mf",
        {"Metadata/plate_1.gcode": _make_box_gcode(header_comments=["; printer_model = Bambu Lab P1S"])},
        slice_info_xml=dropped_xml,
    )
    for printer in ("p1s", "p2s"):
        report = check(named, printer=printer)
        missing_id = next(f for f in report.warnings if f.rule == "G008" and not f.ok)
        assert missing_id.plain and "Bambu Lab P1S" in missing_id.plain and "printer_model_id" in missing_id.plain
        assert "refuse" not in missing_id.plain and "not a printer mismatch" in missing_id.plain
        assert report.passed == (printer == "p1s")
        if printer == "p2s":
            mismatch = next(f for f in report.errors if f.rule == "G008" and not f.ok)
            assert mismatch.plain and "Bambu Lab P1S" in mismatch.plain and "p2s" in mismatch.plain

    # 3. Nozzle mismatch: 0.6 mm sliced vs 0.4 mm profile -> G008 error
    nozzle_xml = p2s_xml.replace('value="0.4"', 'value="0.6"')
    nozzle_3mf = _write_3mf(
        tmp_path / "nozzle_06.gcode.3mf",
        {"Metadata/plate_1.gcode": _make_box_gcode(layers=5, bed_temp=55)},
        slice_info_xml=nozzle_xml,
    )
    rep_nz = check(nozzle_3mf, printer="p2s", material="pla", nozzle_mm=0.4)
    assert rep_nz.by_check["G008"] is False
    assert any(f.rule == "G008" and f.severity == "error" and "0.6" in f.message for f in rep_nz.findings)
    # Matching 0.6 mm profile passes
    assert check(nozzle_3mf, printer="p2s", material="pla", nozzle_mm=0.6).passed is True

    # 4. Material family mismatch: ABS sliced when --material pla requested -> G008 warning
    abs_xml = p2s_xml.replace('type="PLA"', 'type="ABS"')
    abs_3mf = _write_3mf(
        tmp_path / "abs_job.gcode.3mf",
        {"Metadata/plate_1.gcode": _make_box_gcode(layers=5, bed_temp=100)},
        slice_info_xml=abs_xml,
    )
    rep_mat = check(abs_3mf, printer="p2s", material="pla")
    g008_mat = next(w for w in rep_mat.warnings if w.rule == "G008" and not w.ok)
    assert g008_mat.tier == 2 and "ABS" in g008_mat.message

    # PLA sliced when --material asa requested -> G008 warning
    rep_pla_on_asa = check(p2s_3mf, printer="p2s", material="asa")
    assert any(w.rule == "G008" and not w.ok and "PLA" in w.message for w in rep_pla_on_asa.warnings)

    # Plain .gcode header model name matching (A1 mini vs A1, MK4, X1 Carbon) and model IDs (BL-P001, N1, N2S)
    a1mini_gc = tmp_path / "a1mini.gcode"
    a1mini_gc.write_text(
        _make_box_gcode(
            layers=5,
            bed_temp=55,
            header_comments=[
                "; printer_model = Bambu Lab A1 mini",
                "; nozzle_diameter = 0.4",
                "; filament_type = PLA",
            ],
        ),
        encoding="utf-8",
    )
    assert check(a1mini_gc, printer="a1mini", material="pla").passed is True
    assert check(a1mini_gc, printer="a1", material="pla").by_check["G008"] is False

    for code, expected_printer in (("BL-P001", "x1c"), ("N1", "a1mini"), ("N2S", "a1"), ("MK4", "mk4")):
        gc_m = tmp_path / f"model_{code}.gcode"
        gc_m.write_text(
            _make_box_gcode(
                layers=5,
                bed_temp=45,
                header_comments=[f"; printer_model = {code}", "; nozzle_diameter = 0.4", "; filament_type = PLA"],
            ),
            encoding="utf-8",
        )
        assert check(gc_m, printer=expected_printer, material="pla").passed is True
        wrong = "p2s" if expected_printer != "p2s" else "p1s"
        assert check(gc_m, printer=wrong, material="pla").by_check["G008"] is False


# --- 5. Aux-fan proximity advisory (G009) ----------------------------------


def test_g009_aux_fan_zone_advisory_and_exemptions(tmp_path):
    # Tall/dense part inside X <= 18 mm (but Y=100..120, outside P1S front-left exclusion zone!)
    left_gc = tmp_path / "near_aux_fan.gcode"
    left_gc.write_text(
        _make_box_gcode(x0=6.0, y0=100.0, x1=16.0, y1=120.0, layers=55, layer_h=0.2, bed_temp=55),
        encoding="utf-8",
    )
    rep_p2s = check(left_gc, printer="p2s", material="pla")
    assert rep_p2s.passed is True  # Tier-3 warning, not an error
    assert rep_p2s.passed_strict is False
    g009 = next(w for w in rep_p2s.warnings if w.rule == "G009" and not w.ok)
    assert g009.tier == 3
    assert g009.location is not None and g009.location[0] <= 18.0
    assert "auxiliary cooling fan" in g009.message

    # Same file on P1S also emits G009 (and passes G001 since Y=100..120 is outside Y<=28 exclusion zone)
    rep_p1s = check(left_gc, printer="p1s", material="petg")
    assert rep_p1s.by_check["G001"] is True
    assert any(w.rule == "G009" and not w.ok for w in rep_p1s.warnings)

    # Open-frame printer without aux_fan_zones_mm (a1mini) does NOT emit G009
    rep_a1m = check(left_gc, printer="a1mini", material="pla")
    assert not any(f.rule == "G009" for f in rep_a1m.findings)

    # Centered part with start-gcode purge line & brim in X <= 18 mm does NOT trigger G009
    centered_with_purge = tmp_path / "centered_purge.gcode"
    centered_with_purge.write_text(
        _make_box_gcode(
            x0=100.0,
            y0=100.0,
            x1=140.0,
            y1=140.0,
            layers=55,
            layer_h=0.2,
            bed_temp=55,
            start_purge_in_left=True,
            brim_in_left=True,
        ),
        encoding="utf-8",
    )
    rep_ok = check(centered_with_purge, printer="p2s", material="pla")
    assert rep_ok.passed and rep_ok.passed_strict
    assert not any(f.rule == "G009" for f in rep_ok.findings)


# --- 6. Structured AMS/filament metadata in inspect_target & MCP -----------


def test_inspect_target_exposes_structured_ams_and_multiplate_metadata(tmp_path, capsys):
    slice_xml = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <plate>
    <metadata key="index" value="1"/>
    <metadata key="printer_model_id" value="N7"/>
    <metadata key="nozzle_diameters" value="0.4"/>
    <metadata key="prediction" value="2400"/>
    <metadata key="weight" value="30.0"/>
    <filament id="1" tray_info_idx="GFA00" type="PLA" color="#00AE42" used_m="6.5" used_g="20.0"/>
    <filament id="3" tray_info_idx="GFA01" type="PLA" color="#FFFFFF" used_m="3.2" used_g="10.0"/>
  </plate>
  <plate>
    <metadata key="index" value="2"/>
    <metadata key="printer_model_id" value="N7"/>
    <metadata key="nozzle_diameters" value="0.4"/>
    <metadata key="prediction" value="1200"/>
    <metadata key="weight" value="15.0"/>
    <filament id="3" tray_info_idx="GFA01" type="PLA" color="#FFFFFF" used_m="4.8" used_g="15.0"/>
  </plate>
</config>
"""
    archive = _write_3mf(
        tmp_path / "queue_job.gcode.3mf",
        {
            "Metadata/plate_1.gcode": _make_box_gcode(layers=5, bed_temp=55, tool_cmds=["T0", "T2"]),
            "Metadata/plate_2.gcode": _make_box_gcode(layers=5, bed_temp=55),
        },
        slice_info_xml=slice_xml,
        project_settings={
            "printer_model": "Bambu Lab P2S",
            "printer_settings_id": "Bambu Lab P2S 0.4 nozzle",
            "nozzle_diameter": ["0.4"],
            "filament_type": ["PLA", "PLA", "PLA"],
            "curr_bed_type": "Textured PEI Plate",
        },
    )

    info = inspect_target(archive, printer="p2s", material="pla")
    assert info["kind"] == "gcode"
    g = info["gcode"]
    assert g["printer_model"] == "Bambu Lab P2S"
    assert g["printer_model_id"] == "N7"
    assert g["nozzle_diameter_mm"] == 0.4
    assert g["plate_count"] == 2
    assert g["filament_g"] == 45.0
    assert g["print_time_s"] == 3600.0
    assert len(g["plates"]) == 2
    assert len(g["plates"][0]["filaments"]) == 2
    assert len(g["plates"][1]["filaments"]) == 1
    assert g["filaments"] == [
        {
            "id": "1",
            "type": "PLA",
            "color": "#00AE42",
            "used_g": 20.0,
            "used_m": 6.5,
            "tray_info_idx": "GFA00",
        },
        {
            "id": "3",
            "type": "PLA",
            "color": "#FFFFFF",
            "used_g": 25.0,
            "used_m": 8.0,
            "tray_info_idx": "GFA01",
        },
    ]

    # CLI inspect shows plate count cleanly
    assert cli_main(["inspect", str(archive)]) == 0
    out = capsys.readouterr().out
    assert "2 plates" in out

    # parse_gcode directly exposes the same metadata
    parsed = parse_gcode(archive)
    assert parsed.plate_count == 2
    assert parsed.printer_model_id == "N7"


def test_gcode_review_regressions_nozzle_implicit_ams_types_only_and_zip_cap(tmp_path, monkeypatch):
    """Regression tests for R3 (zip cap), R4 (implicit nozzle warning), and R5 (types-only AMS slots)."""
    import pytest

    import printlint.gcode as gcode_mod

    # R4: Plain .gcode with ; nozzle_diameter = 0.6 and NO explicit nozzle flag warns (exit 0) instead of failing
    gc_06 = tmp_path / "plain_06.gcode"
    gc_06.write_text(
        _make_box_gcode(layers=5, bed_temp=45, header_comments=["; nozzle_diameter = 0.6"]),
        encoding="utf-8",
    )
    rep_implicit = check(gc_06)
    assert rep_implicit.passed is True
    g008_w = next(w for w in rep_implicit.warnings if w.rule == "G008" and not w.ok)
    assert "0.6" in g008_w.message
    # Explicit nozzle_mm=0.4 still fails as hard error
    rep_explicit = check(gc_06, nozzle_mm=0.4)
    assert rep_explicit.passed is False
    assert rep_explicit.by_check["G008"] is False

    # R5: Types-only header listing 4 configured AMS slots without per-filament weights still warns G006 on stray T1
    gc_slots = tmp_path / "four_slots_stray_t1.gcode"
    gc_slots.write_text(
        _make_box_gcode(
            layers=5,
            bed_temp=45,
            tool_cmds=["T0", "T1"],
            header_comments=["; filament_type = PLA;PLA;PLA;PLA"],
        ),
        encoding="utf-8",
    )
    rep_slots = check(gc_slots, printer="p2s", material="pla")
    g006 = next(f for f in rep_slots.findings if f.rule == "G006")
    assert g006.ok is False

    # R3: Oversized decompressed .gcode.3mf member raises ValueError cleanly via cap
    big_3mf = _write_3mf(
        tmp_path / "capped.gcode.3mf",
        {"Metadata/plate_1.gcode": _make_box_gcode(layers=5, bed_temp=55)},
    )
    monkeypatch.setattr(gcode_mod, "MAX_GCODE_TOTAL_BYTES", 64)
    with pytest.raises(ValueError, match="cap"):
        parse_gcode(big_3mf)
    monkeypatch.undo()

    # R1 (Round 2): Bambu Studio multi-filament comma-separated `; total filament weight [g] : 16.41,3.71`
    bambu_multi = tmp_path / "bambu_multi_total.gcode"
    bambu_multi.write_text(
        _make_box_gcode(
            layers=5,
            bed_temp=55,
            tool_cmds=["T0", "T1"],
            header_comments=[
                "; total filament weight [g] : 16.41,3.71",
                "; filament_type = PLA;PLA",
            ],
        ),
        encoding="utf-8",
    )
    rep_bm = check(bambu_multi, printer="p2s", material="pla")
    assert rep_bm.metrics["gcode"]["filament_g"] == 20.12
    assert len(rep_bm.metrics["gcode"]["filaments"]) == 2
    g006_bm = next(f for f in rep_bm.findings if f.rule == "G006")
    assert g006_bm.ok is True

    # R7 (Round 2): Finder __MACOSX/._plate_1.gcode resource forks are ignored in .gcode.3mf archives
    macos_3mf = _write_3mf(
        tmp_path / "finder_rezip.gcode.3mf",
        {
            "Metadata/plate_1.gcode": _make_box_gcode(layers=5, bed_temp=55),
            "__MACOSX/Metadata/._plate_1.gcode": "\x00\x05\x16\x07Mac OS X resource fork",
        },
    )
    rep_mac = check(macos_3mf, printer="p2s", material="pla")
    assert rep_mac.passed is True
    assert rep_mac.metrics["gcode"]["plate_count"] == 1


def test_gcode_round3_nits_line_cap_cr_endings_render_empty_plate1_and_slicer_fallback(tmp_path, monkeypatch):
    """Regression tests for Round 3 nits: MAX_GCODE_LINES, CR-only .gcode.3mf, empty-plate-1 render, slice_stl fallback."""
    import subprocess

    import pytest

    import printlint.gcode as gcode_mod
    import printlint.slicer as slicer_mod
    from printlint.profiles import resolve_profile
    from printlint.render import render

    # 1. MAX_GCODE_LINES cap (3 lines pass, 4 lines raise "line cap")
    monkeypatch.setattr(gcode_mod, "MAX_GCODE_LINES", 3)
    gc_3 = tmp_path / "three_lines.gcode"
    gc_3.write_text("; header\nG28\nM84\n", encoding="utf-8")
    assert parse_gcode(gc_3).has_start_gcode is True
    gc_4 = tmp_path / "four_lines.gcode"
    gc_4.write_text("; header\nG28\nG1 X10\nM84\n", encoding="utf-8")
    with pytest.raises(ValueError, match="line cap"):
        parse_gcode(gc_4)
    monkeypatch.undo()

    # 2. CR-only line endings inside a .gcode.3mf member parse cleanly (all 5 layers, not 0)
    cr_gcode = _make_box_gcode(layers=5, bed_temp=55).replace("\n", "\r")
    cr_3mf = _write_3mf(tmp_path / "cr_only.gcode.3mf", {"Metadata/plate_1.gcode": cr_gcode})
    parsed_cr = parse_gcode(cr_3mf)
    assert parsed_cr.layer_count == 5
    assert len(parsed_cr.segments) > 0

    # 3. Multi-plate render with empty plate 1 renders plate 2 with plate 2's own stats & label
    from PIL import ImageDraw

    drawn_texts: list[str] = []
    orig_text = ImageDraw.ImageDraw.text

    def _spy_text(self, xy, text, *args, **kwargs):
        drawn_texts.append(str(text))
        return orig_text(self, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", _spy_text)
    empty_p1_3mf = _write_3mf(
        tmp_path / "empty_p1.gcode.3mf",
        {
            "Metadata/plate_1.gcode": "; empty plate\nG28\nM84\n",
            "Metadata/plate_2.gcode": _make_box_gcode(layers=7, bed_temp=55, x0=50.0, y0=50.0, x1=90.0, y1=90.0),
        },
    )
    out_png = render(empty_p1_3mf, tmp_path / "plate2.png")
    assert out_png.exists()
    assert any("(plate_2, 2/2)" in t and "7 layers" in t and "40.0x40.0x" in t for t in drawn_texts)
    monkeypatch.undo()

    # 4. slice_stl degrades gracefully (returns None) when parse_gcode raises ValueError (e.g., over-cap output)
    dummy_stl = tmp_path / "box.stl"
    dummy_stl.write_bytes(b"solid box\nendsolid box\n")
    monkeypatch.setattr(slicer_mod, "find_slicer", lambda _pref="auto": ("prusa", "/usr/bin/prusa-slicer"))

    def _fake_run(cmd, **_kw):
        out_idx = cmd.index("--output") + 1
        Path(cmd[out_idx]).write_text("; ok\n", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(slicer_mod.subprocess, "run", _fake_run)
    monkeypatch.setattr(slicer_mod, "parse_gcode", lambda _p: (_ for _ in ()).throw(ValueError("exceeds cap")))
    assert slicer_mod.slice_stl(dummy_stl, resolve_profile("p2s", "pla"), preferred="auto") is None
    monkeypatch.undo()

    # 5. Real Bambu Studio idioms: T0 + T1000 (AMS ready) + T255 (end unload) = 0 filament changes,
    #    and `; FEATURE: Custom` nozzle load line at X18..240 Y1 does not trigger G001/G009 or inflate extents.
    bambu_real = tmp_path / "bambu_single_real.gcode"
    bambu_real.write_text(
        "\n".join(
            [
                "; EXECUTABLE_BLOCK_START",
                "; FEATURE: Custom",
                "G90",
                "M83",
                "G28",
                "M140 S55",
                "M104 S220",
                "T0",
                "T1000",
                "G1 X18.0 Y1.0 Z0.2 F18000",
                "G0 X240.0 Y1.0 E15 F3000",
                "G0 X18.0 Y1.5 E15 F3000",
                "; MACHINE_START_GCODE_END",
                "; CHANGE_LAYER",
                ";Z:0.20",
                "; FEATURE: Outer wall",
                "G0 X100.0 Y100.0 Z0.20 F6000",
                "G1 X130.0 Y100.0 E1.0 F1200",
                "G1 X130.0 Y130.0 E1.0 F1200",
                "G1 X100.0 Y130.0 E1.0 F1200",
                "G1 X100.0 Y100.0 E1.0 F1200",
                "T255",
                "M104 S0",
                "M140 S0",
                "M84",
            ]
        ),
        encoding="utf-8",
    )
    rep_bambu = check(bambu_real, printer="p1s", material="petg")
    assert rep_bambu.passed is True
    assert rep_bambu.metrics["gcode"]["tool_changes"] == 0
    assert rep_bambu.metrics["gcode"]["extents_mm"][:2] == [30.0, 30.0]
    assert not any(f.rule in ("G006", "G009") and not f.ok for f in rep_bambu.findings)
