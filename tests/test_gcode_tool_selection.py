"""Filament and heater evidence across numeric tool commands."""

import zipfile

import pytest

from printlint import check, parse_gcode
from printlint.gcode import check_gcode
from printlint.profiles import resolve_profile

LINE = "G1 X120 E1 F300"
ARC = "G3 X120 I10 J0 E1 F300"
MASSES = ("filament_g", "flush_g", "prime_tower_g")


def _job(commands, density="1.26,0"):
    return f"""; printer_model_id = N7
; filament_type = PLA;PLA
; filament_density = {density}
; total filament weight [g] : 7.25
G28
M83
M140 S55
M104 T0 S220
M104 T1 S230
;Z:0.2
;TYPE:Outer wall
G0 X100 Y100 Z0.2
{commands}
M104 S0
M140 S0
M84
"""


@pytest.mark.parametrize("previous", ["", "T0", "T1"])
@pytest.mark.parametrize("move", [LINE, ARC])
@pytest.mark.parametrize("density", ["1.26,1.24", "1.26,0", "0,1.24"])
def test_unresolved_deposition_never_falls_back_to_a_slot_or_heater(tmp_path, previous, move, density):
    path = tmp_path / "unknown.gcode"
    path.write_text(_job(f"{previous}\nT65535\nT1000\n{move}", density))
    report = check(path, printer="p2s")
    assert report.passed and not report.passed_strict
    (review,) = [f for f in report.findings if f.rule == "G008"]
    assert not review.ok and "T65535" in review.message
    assert "tool" in review.plain and "mass" in review.plain and review.fix
    metrics = report.metrics["gcode"]
    assert metrics["nozzle_temp_c"] is None and metrics["bed_temp_c"] == 55
    assert metrics["tool_changes"] == 0
    assert all(metrics[key] is metrics["plates"][0][key] is None for key in MASSES)


@pytest.mark.parametrize("selector", ["T256", "T999", "T1001 O0", "T65279", "T65535", "t00065535"])
def test_end_comment_and_controls_cannot_resolve_an_unknown_tool(tmp_path, selector):
    path = tmp_path / "bare.gcode"
    path.write_text(
        f"G28\nG0 X100 Y100 Z.2\n; MACHINE_END_GCODE\n{selector}\n"
        f"T255\nT1100\nT1000\nM109 T0 S215\nM204 T4000\n; T0\n{ARC}\nM84\n"
    )
    report = check(path, printer="generic")
    assert report.passed and not report.passed_strict
    (review,) = [f for f in report.warnings if not f.ok]
    assert review.rule == "G008" and "line 11" in review.message
    job = parse_gcode(path)
    assert job.nozzle_temp_c is job.filament_g is None
    assert job.arc_moves == 1 and job.tool_changes == 0


@pytest.mark.parametrize("control", ["T255", "T1000", "T1100\nT1000", "T-1\nT+999\nTx\nTc\nT?\nT[initial_tool]"])
def test_controls_and_non_numeric_words_preserve_the_real_tool(tmp_path, control):
    path = tmp_path / "control.gcode"
    path.write_text(_job(f"T1\n{control}\n; change_filament_gcode = T65535\nM204 P500 T4000\n{LINE}", "0,1.24"))
    assert check(path, printer="p2s").passed_strict
    job = parse_gcode(path)
    assert (job.tool_changes, job.nozzle_temp_c, job.filament_g) == (0, 230, 7.25)


def test_no_selection_or_movement_is_inferred_from_idle_commands(tmp_path):
    path = tmp_path / "idle.gcode"
    path.write_text(_job("T1\nT65535\nG1 E-1\nG0 X110\nG2 X120 I5 J0\nG1 E1\nG92 E0"))
    report = check(path, printer="p2s")
    assert [f.rule for f in report.findings if not f.ok] == ["G001"]
    assert report.metrics["gcode"]["filament_g"] == 7.25


def test_long_unsigned_selector_cannot_overflow_or_expand_the_finding(tmp_path):
    path = tmp_path / "long.gcode"
    path.write_text(_job("T" + "9" * 5000 + "\n" + LINE))
    report = check(path, printer="p2s")
    (review,) = [f for f in report.findings if not f.ok]
    assert review.rule == "G008" and len(review.message) < 200
    assert report.metrics["gcode"]["filament_g"] is None


@pytest.mark.parametrize("move", [LINE, ARC])
@pytest.mark.parametrize(("before", "heater", "changes"), [
    ("T0\nT65535\nT1000\nT0", 220, 0),
    ("T1\nT65535\nT255\nT1", 230, 0),
    ("T1001 O0\nT1100\nT1", 230, 0),
    ("T1\nT65279\nT1100\nT1000\nT0", 220, 1),
    ("T256\nM109 T254 R235\nT254\nT255", 235, 0),
    ("T65535\nM109 R180\nM104 T0 S215\nT0", 215, 0),
])
def test_real_reselection_before_deposition_recovers(tmp_path, move, before, heater, changes):
    path = tmp_path / "reselected.gcode"
    path.write_text(_job(f"{before}\n{move}", "1.26,1.24"))
    assert check(path, printer="p2s", multicolor=True).passed_strict
    job = parse_gcode(path)
    assert (job.tool_changes, job.nozzle_temp_c, job.filament_g) == (changes, heater, 7.25)


@pytest.mark.parametrize("end", ["T65535", "T65279\nT65535", "T65535\nT65279"])
def test_only_travel_retraction_and_heater_shutdown_after_unload(tmp_path, end):
    path = tmp_path / "terminal.gcode"
    path.write_text(f"G28\nT1\nM104 S230\nG0 X100 Y100 Z.2\n{LINE}\n{end}\nG1 E-1\nG0 X90\nG1 E1\nM104 S0\n")
    assert check(path, printer="generic").passed_strict
    job = parse_gcode(path)
    assert job.nozzle_temp_c == 230 and job.filament_g is not None and job.tool_changes == 0


@pytest.mark.parametrize(("target", "expected"), [(180, None), (220, 220)])
def test_unaddressed_heat_during_uncertainty_cannot_set_a_reselected_target(tmp_path, target, expected):
    path = tmp_path / "heater.gcode"
    path.write_text(_job(f"T0\nT65535\nM109 R{target}\nT0\n{LINE}"))
    job = parse_gcode(path)
    assert (job.nozzle_temp_c, job.bed_temp_c, job.filament_g) == (expected, 55, 7.25)


@pytest.mark.parametrize("model", ["", "; MACHINE_START_GCODE_END\nT0\nG1 Y120 E1\n"])
def test_startup_uncertainty_follows_the_printed_layer_fallback(tmp_path, model):
    path = tmp_path / "startup.gcode"
    path.write_text(f"G28\nM104 S215\n; MACHINE_START_GCODE\nT65535\nG0 X100 Y100 Z.2\n{LINE}\n{model}M84\n")
    report = check(path, printer="generic")
    assert report.passed_strict == bool(model)
    assert (report.metrics["gcode"]["filament_g"] is not None) == bool(model)
    assert report.metrics["gcode"]["nozzle_temp_c"] == (215 if model else None)


def test_unknown_deposition_suppresses_waste_and_budget_checks_only(tmp_path):
    path = tmp_path / "waste.gcode"
    path.write_text(_job(
        "T0\n; FLUSH_START\nG1 E100\n; FLUSH_END\nT1\n;TYPE:Prime tower\nG1 X105 E10\n"
        f";TYPE:Outer wall\nT65535\n{LINE}", "1.26,1.24"
    ))
    findings, job = check_gcode(path, resolve_profile("p2s", "pla"), max_mass_g=10, multicolor=True)
    assert (job.tool_changes, job.flush_mm, job.prime_tower_mm) == (1, 100, 10)
    assert job.filament_g is job.flush_g is job.prime_tower_g is None
    assert not any(f.rule in ("G011", "S002") for f in findings)
    assert [f.rule for f in findings if not f.ok] == ["G008"]


def test_reselection_preserves_the_first_unresolved_move_and_independent_errors(tmp_path):
    path = tmp_path / "later.gcode"
    path.write_text(_job(f"T0\nT65535\n{LINE}\nT1\nG1 Y120 E1\nT999\nG1 X300 E1"))
    report = check(path, printer="p2s", multicolor=True)
    assert not report.by_check["G001"] and not report.by_check["G008"]
    (density,) = [f for f in report.errors if f.rule == "G008"]
    assert "slot 2" in density.message
    (review,) = [f for f in report.warnings if f.rule == "G008"]
    assert "T65535" in review.message
    metrics = report.metrics["gcode"]
    assert metrics["tool_changes"] == 1 and metrics["nozzle_temp_c"] is None
    assert metrics["linear_moves"] == 3 and metrics["extents_mm"] == [200, 20, 0]


@pytest.mark.parametrize("evidence", ["header", "xml", "earlier"])
def test_unresolved_deposition_cannot_erase_positive_usage(tmp_path, evidence):
    path = tmp_path / "usage.gcode.3mf"
    before = {"header": "; filament used [g] = 0,1", "xml": "", "earlier": "T1\nG1 Y110 E1"}[evidence]
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", _job(f"{before}\nT65535\n{LINE}"))
        if evidence == "xml":
            archive.writestr("Metadata/slice_info.config", '<config><plate><metadata key="printer_model_id" value="N7"/>'
                             '<filament id="2" used_m="1"/></plate></config>')
    report = check(path, printer="p2s")
    (density,) = [f for f in report.errors if f.rule == "G008"]
    assert "slot 2" in density.message
    (review,) = [f for f in report.warnings if f.rule == "G008"]
    assert "T65535" in review.message
    assert report.metrics["gcode"]["nozzle_temp_c"] == (230 if evidence == "earlier" else None)


def test_unresolved_plate_withholds_all_mass_totals_but_keeps_sibling_and_cooling(tmp_path):
    path = tmp_path / "mixed.gcode.3mf"
    layers = "".join(f"G0 X100 Z{i / 5}\nG1 X120 E1 F1200\n" for i in range(2, 7))
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Metadata/plate_2.gcode", _job(f"T0\n{LINE}\nT65535"))
        archive.writestr("Metadata/plate_7.gcode", _job(f"T0\nT65279\n{LINE}\nT0\n{layers}"))
    report = check(path, printer="p2s")
    assert report.passed and not report.passed_strict
    assert {(f.rule, f.part) for f in report.warnings if not f.ok} == {
        ("G005", f"{path.name}:plate_7"), ("G008", f"{path.name}:plate_7"),
    }
    metrics = report.metrics["gcode"]
    good, bad = metrics["plates"]
    assert all(metrics[key] is bad[key] is None for key in MASSES)
    assert [good[key] for key in MASSES] == [7.25, 0, 0]
    assert bad["nozzle_temp_c"] is None and good["nozzle_temp_c"] == 220
    assert bad["min_layer_time_s"] == 1 and metrics["layer_count"] == 7
    assert check(path, printer="p2s", plate=2).passed_strict
    assert not check(path, printer="p2s", plate=7).passed_strict
