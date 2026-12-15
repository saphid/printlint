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


WALL = "; total filament weight [g] = 6.5\nG28\nM83\nT0\nM104 S215\nG0 X80 Y80 Z.2\n; FEATURE: Outer wall\nG1 X110 E1\n"
SHUTDOWN = "; FEATURE: Custom\n; MACHINE_END_GCODE_START\nT65535\n"
RESUME = "; CHANGE_LAYER\n; Z_HEIGHT: 0.4\n; start printing object, unique label id: 7\n"
RETURN = "T65535\nG1 E-.8\nG0 Z.6\nG0 X120\nG1 Z.2 E.8\n"
START = "G28\nM83\n; MACHINE_START_GCODE\nG0 X80 Y80 Z.32\nG1 X100 E1\n; MACHINE_END_GCODE\n"


@pytest.mark.parametrize("boundary", [
    RESUME,
    "; EXECUTABLE_BLOCK_END\n; EXECUTABLE_BLOCK_START\n; MACHINE_START_GCODE_END\n" + RESUME + "M624 AQAAAAAAAAA=\n",
    "; EXECUTABLE_BLOCK_END\n; EXECUTABLE_BLOCK_START\n",
    "; CHANGE_LAYER\n; Z_HEIGHT: 0.4\n",
    "M624 AQAAAAAAAAA=\n",
    "; start printing object, unique label id: 7\n",
])
@pytest.mark.parametrize("late", [False, True])
def test_resumed_object_retires_custom_shutdown_before_the_first_wall(tmp_path, boundary, late):
    path = tmp_path / "resumed.gcode"
    wall, label = "G1 X95 E.5\n", "; FEATURE: Outer wall\n"
    code = WALL + SHUTDOWN + boundary + "G0 Z.4\n" + (wall + label if late else label + wall) + "T0\nG1 X80 E.5\nM84\n"
    path.write_text(code)
    job = parse_gcode(path)
    assert job.model_length_mm == 60 and job.nozzle_temp_c == 215
    assert all(s.feature == "model" and s.in_model_block for s in job.segments)
    line = code.splitlines().index(wall.strip()) + 1
    report = check(path, printer="p2s")
    (review,) = [f for f in report.findings if not f.ok]
    assert review.rule == "G008" and f"line {line} " in review.message
    assert not report.passed_strict and all(report.metrics["gcode"][k] is None for k in MASSES)


def test_resumed_stroke_alone_sets_the_extreme_and_fails_bounds(tmp_path):
    path = tmp_path / "outside.gcode"
    path.write_text(WALL + SHUTDOWN + "M624 AQAAAAAAAAA=\nG1 X300 E1\nG0 X95\n;TYPE:Perimeter\nT0\nG1 X80 E1\nM84\n")
    report = check(path, printer="p2s")
    assert report.metrics["gcode"]["extents_mm"] == [220, 0, 0]
    assert not report.by_check["G001"]
    assert [f.rule for f in report.warnings if not f.ok] == ["G008"]


@pytest.mark.parametrize("feature", ["Brim", "Skirt", "Prime tower", "Purge"])
def test_real_non_model_moves_stay_excluded_across_object_markers(tmp_path, feature):
    path = tmp_path / "auxiliary.gcode"
    path.write_text(WALL + SHUTDOWN + f"; FEATURE: {feature}\n" + RESUME + "G0 Z.4\nG1 X95 E.5\nM84\n")
    job = parse_gcode(path)
    assert job.model_length_mm == 30 and job.filament_g == 6.5
    assert job.segments[-1].feature == "brim" and job.unresolved_deposition is None


@pytest.mark.parametrize("absolute", [False, True])
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("after", ["", "G1 Y110", "G2 I10 J0"])
def test_z_return_restores_retraction_without_depositing(tmp_path, absolute, split, after):
    path = tmp_path / "return.gcode"
    code = WALL + RETURN
    if absolute:
        code = code.replace("M83", "M82").replace("E-.8", "E.2").replace("E.8", "E1")
    if split:
        code = code.replace("Z.2 E", "Z.2\nG1 E")
    line = len(code.splitlines()) + 1
    if after:
        code += f"{after} E{2 if absolute else 1}\n"
    path.write_text(code + "M84\n")
    job = parse_gcode(path)
    assert job.nozzle_temp_c == 215 and job.layer_count == 1
    assert job.linear_moves == 1 + int(after.startswith("G1"))
    assert job.arc_moves == int(after.startswith("G2"))
    report = check(path, printer="p2s")
    if after:
        (review,) = [f for f in report.findings if not f.ok]
        assert review.rule == "G008" and f"line {line} " in review.message and not report.passed_strict
        assert all(report.metrics["gcode"][k] is None for k in MASSES)
    else:
        assert report.passed_strict and [report.metrics["gcode"][k] for k in MASSES] == [6.5, 0, 0]


@pytest.mark.parametrize("motion", ["G1 Z.2 E.81", "G1 X125 Z.2 E.8", "G3 I10 J0 Z.2 E.8", "G1 E.8\nG1 Z.2 E.8"])
def test_retraction_cannot_mask_extra_extrusion_or_a_printed_path(tmp_path, motion):
    path = tmp_path / "more.gcode"
    path.write_text(WALL + RETURN.replace("G1 Z.2 E.8", motion) + "M84\n")
    job = parse_gcode(path)
    assert job.unresolved_deposition is not None and job.filament_g is None


def test_recovery_before_first_wall_does_not_establish_use_of_an_invalid_slot(tmp_path):
    path = tmp_path / "before.gcode"
    start = "; filament_density = 1.26,0\nG28\nM83\nM104 T0 S215\nG0 X80 Y80 Z.2\n"
    path.write_text(start + RETURN.replace("T65535", "T1") + "T0\nG1 X110 E1\nM84\n")
    report = check(path, printer="p2s", multicolor=True)
    assert report.passed_strict and report.metrics["gcode"]["nozzle_temp_c"] == 215


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize(("selection", "expected"), [("T65535", None), ("T0\nM104 S215", 215)])
def test_first_wall_after_machine_block_anchors_both_targets(tmp_path, late, selection, expected):
    path = tmp_path / "targets.gcode"
    label = ";TYPE:Perimeter\n"
    moves = "G1 X95 E.5\nT1\nM104 S245\nM140 S42\n"
    code = START + selection + "\nM140 S74\nG0 X80 Y100 Z.2\n" + (moves + label if late else label + moves)
    path.write_text(code + "G1 X110 E.5\nM84\n")
    for limit in (1, 100):
        job = parse_gcode(path, max_segments=limit)
        first = job.first_deposition
        assert (first.x0, first.y0, first.x1, first.z) == (80, 100, 95, .2)
        assert first.in_model_block and (job.nozzle_temp_c, job.bed_temp_c) == (expected, 74)
    assert [s.in_model_block for s in job.segments] == [False, True, True]
    report = check(path, printer="p1s", multicolor=True)
    assert {f.rule for f in report.findings if not f.ok} == ({"G004", "G008"} if expected is None else {"G004"})


@pytest.mark.parametrize(("affected", "warnings", "nozzle"), [
    (WALL + SHUTDOWN + RESUME + "G0 Z.4\nG1 X95 E.5\n;TYPE:Perimeter\nT0\nG1 X80 E.5\n", {"G008"}, 215),
    (WALL + RETURN, set(), 215),
    (START + "T65535\nM140 S74\nG0 X80 Y100 Z.2\nG1 X95 E.5\nT1\nM104 S245\nM140 S42\n;TYPE:Perimeter\nG1 X110 E.5\n",
     {"G004", "G008"}, None),
])
def test_resumed_plate_is_independent_of_healthy_plate(tmp_path, affected, warnings, nozzle):
    path = tmp_path / "mixed.gcode.3mf"
    good = WALL.replace("6.5", "8.4").replace("S215", "S226")
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Metadata/plate_9.gcode", affected + "M84\n")
        archive.writestr("Metadata/plate_2.gcode", good + "T65535\nM84\n")
    report = check(path, printer="p1s")
    assert {(f.rule, f.part) for f in report.findings if not f.ok} == {(w, f"{path.name}:plate_9") for w in warnings}
    assert report.passed_strict == (not warnings)
    m = report.metrics["gcode"]
    sibling, plate = m["plates"]
    assert m["nozzle_temp_c"] == sibling["nozzle_temp_c"] == 226 and plate["nozzle_temp_c"] == nozzle
    assert [sibling[k] for k in MASSES] == [8.4, 0, 0]
    assert [plate[k] for k in MASSES] == ([None] * 3 if warnings else [6.5, 0, 0])
    assert [m[k] for k in MASSES] == ([None] * 3 if warnings else [14.9, 0, 0])
    assert check(path, printer="p1s", plate=2).passed_strict
    assert check(path, printer="p1s", plate=9).passed_strict == (not warnings)


CUSTOM_START = START.replace("G0 X80", ";TYPE:Custom\nG0 X80")


def _wall_after_custom_start(late, *, continuous=False):
    label = ";TYPE:Perimeter\n"
    stroke = "G1 X95 E.5\n"
    if continuous:
        label += ";LAYER_CHANGE\n;Z:.2\n;HEIGHT:.2\n"
    else:
        stroke += "T1\nM104 S245\nM140 S42\n"
    code = CUSTOM_START + "T65535\nM140 S74\nG0 X80 Y100 Z.2\n"
    code += stroke + label if late else label + stroke
    if continuous:
        code += "M140 S42\n"
    return code + "G1 X110 E.5\nM84\n"


@pytest.mark.parametrize(("late", "continuous", "line"), [
    (True, False, 11), (False, False, 12), (True, True, 11), (False, True, 15),
])
def test_custom_start_ends_before_the_first_wall(tmp_path, late, continuous, line):
    path = tmp_path / "first-wall.gcode"
    path.write_text(_wall_after_custom_start(late, continuous=continuous))
    for limit in (1, 100):
        job = parse_gcode(path, max_segments=limit)
        first = job.first_deposition
        assert (first.x0, first.y0, first.x1, first.z) == (80, 100, 95, .2)
        assert first.in_model_block and job.model_length_mm == 30 and job.layer_count == 1
        assert job.unresolved_deposition == ("T65535", line)
        assert job.nozzle_temp_c is None and job.bed_temp_c == 74
    assert [s.feature for s in job.segments] == ["brim", "model", "model"]
    report = check(path, printer="p1s")
    assert not report.passed_strict and {f.rule for f in report.findings if not f.ok} == {"G004", "G008"}
    metrics = report.metrics["gcode"]
    assert metrics["extents_mm"] == [30, 0, 0] and all(metrics[k] is None for k in MASSES)


@pytest.mark.parametrize(("start", "end", "label"), [
    ("START_GCODE", "END_GCODE", "; FEATURE: Custom"),
    ("MACHINE_START", "MACHINE_END", ";FEATURE:custom"),
    ("MACHINE_START_GCODE", "EXECUTABLE_BLOCK_END", ";TYPE:Custom ; load"),
    ("MACHINE_START_GCODE", "MACHINE_START_GCODE_END", ";TYPE:Custom"),
])
def test_custom_start_delimiters_allow_real_reselection_before_the_wall(tmp_path, start, end, label):
    path = tmp_path / "reselected.gcode"
    code = _wall_after_custom_start(True).replace("MACHINE_START_GCODE", start).replace("MACHINE_END_GCODE", end)
    path.write_text(code.replace(";TYPE:Custom", label).replace("T65535", "T65535\nT0\nM104 S215"))
    job = parse_gcode(path)
    assert job.model_length_mm == 30 and (job.nozzle_temp_c, job.bed_temp_c) == (215, 74)
    assert job.unresolved_deposition is None and job.filament_g is not None


@pytest.mark.parametrize("tail", ["", ";TYPE:Custom", "; FEATURE: Purge", ";TYPE:Prime", ";TYPE:Brim", ";TYPE:Prime tower"])
def test_custom_start_without_a_wall_does_not_supply_model_evidence(tmp_path, tail):
    path = tmp_path / "idle.gcode"
    moves = f"{tail}\nG1 X95 E.5\n" if tail else ""
    path.write_text(CUSTOM_START + "T65535\n" + moves + "G1 E-.8\nG0 Z1\nM84\n")
    job = parse_gcode(path)
    assert job.first_deposition is None and job.model_length_mm == 0
    assert job.unresolved_deposition is None and all(s.feature == "brim" for s in job.segments)


@pytest.mark.parametrize(("startup", "move"), [
    ("Custom", "G2 I7.5 J0 E.5"), ("Prime", "G3 I7.5 J0 E.5"), ("Purge", "G2 X95 R7.5 E.5"),
])
@pytest.mark.parametrize("late", [True, False])
def test_first_arc_after_startup_and_recovery_records_the_actual_move(tmp_path, startup, move, late):
    path = tmp_path / "arc.gcode"
    code = _wall_after_custom_start(late).replace(";TYPE:Custom", f";TYPE:{startup}")
    code = code.replace("G1 X95 E.5", "G1 E-.8\nG0 Z.6\nG1 Z.2 E.8\n" + move)
    path.write_text(code)
    job = parse_gcode(path, max_segments=1)
    assert job.unresolved_deposition == ("T65535", code.splitlines().index(move) + 1)
    assert job.arc_moves == 1 and job.model_length_mm > 30
    assert job.first_deposition.in_model_block and job.first_deposition.x0 == 80
    assert job.nozzle_temp_c is None and job.bed_temp_c == 74 and job.filament_g is None


@pytest.mark.parametrize("label", ["", ";TYPE:Perimeter\n"])
def test_empty_executable_start_cannot_hide_the_next_stroke(tmp_path, label):
    path = tmp_path / "empty-start.gcode"
    startup = "G28\nM83\n; EXECUTABLE_BLOCK_START\n;TYPE:Custom\n; EXECUTABLE_BLOCK_END\n"
    path.write_text(_wall_after_custom_start(True).replace(CUSTOM_START, startup).replace(";TYPE:Perimeter\n", label))
    job = parse_gcode(path)
    assert job.unresolved_deposition == ("T65535", 9) and job.model_length_mm == 30
    assert job.nozzle_temp_c is None and job.bed_temp_c == 74


@pytest.mark.parametrize(("startup", "end"), [("Custom", "MACHINE_END_GCODE"), ("Purge", "MACHINE_START_GCODE_END")])
@pytest.mark.parametrize("extra", [False, True])
def test_first_heaters_distinguish_a_z_return_from_excess_extrusion(tmp_path, startup, end, extra):
    path = tmp_path / "vertical.gcode"
    motion = "G1 E-.8\nG0 Z.6\nG1 Z.2 E" + (".81" if extra else ".8")
    code = _wall_after_custom_start(True).replace(";TYPE:Custom", f";TYPE:{startup}").replace("MACHINE_END_GCODE", end)
    path.write_text(code.replace("G1 X95 E.5", motion))
    job = parse_gcode(path)
    assert job.unresolved_deposition == (("T65535", 13) if extra else None)
    assert (job.nozzle_temp_c, job.bed_temp_c) == ((None, 74) if extra else (245, 42))
    report = check(path, printer="p1s")
    assert {f.rule for f in report.findings if not f.ok} == ({"G004", "G008"} if extra else set())


@pytest.mark.parametrize(("start", "end"), [
    ("", "END_GCODE"), ("", "MACHINE_END"), ("", "MACHINE_END_GCODE"), ("", "EXECUTABLE_BLOCK_END"),
    ("; EXECUTABLE_BLOCK_START\n", "EXECUTABLE_BLOCK_END"),
])
def test_shutdown_does_not_turn_a_custom_purge_into_another_wall(tmp_path, start, end):
    path = tmp_path / "purge.gcode"
    path.write_text(start + WALL + f";TYPE:Custom\n; {end}\nT65535\nG1 X95 E.5\nM84\n")
    job = parse_gcode(path)
    assert job.segments[-1].feature == "brim" and job.model_length_mm == 30
    assert job.filament_g == 6.5 and check(path, printer="p2s").passed_strict


@pytest.mark.parametrize("feature", ["Custom", "Prime", "Purge"])
def test_executable_shutdown_after_an_unlabelled_wall_is_not_startup(tmp_path, feature):
    path = tmp_path / "shutdown.gcode"
    wall = WALL.replace("; FEATURE: Outer wall\n", "")
    path.write_text(wall + f"; EXECUTABLE_BLOCK_START\n;TYPE:{feature}\n; EXECUTABLE_BLOCK_END\nT65535\nG1 X95 E.5\nM84\n")
    job = parse_gcode(path)
    assert job.model_length_mm == 30 and job.segments[-1].feature == "brim"
    assert job.unresolved_deposition is None and job.filament_g == 6.5


@pytest.mark.parametrize(("late", "line"), [(True, 11), (False, 12)])
def test_custom_start_only_withholds_mass_on_the_unresolved_plate_and_total(tmp_path, late, line):
    path = tmp_path / "two.gcode.3mf"
    good = (
        "; total filament weight [g] = 8.4\nG28\nM83\nT0\nM104 S226\nM140 S52\nG0 X80 Y80 Z.2\n;Z:.2\n"
        "; FLUSH_START\nG1 E80\n; FLUSH_END\n; FEATURE: Prime tower\nG1 X78 E20\nG0 X80\n"
        "; FEATURE: Outer wall\nG1 X110 E1\nT65535\nM84\n"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(zipfile.ZipInfo("Metadata/plate_9.gcode"), _wall_after_custom_start(late))
        archive.writestr(zipfile.ZipInfo("Metadata/plate_2.gcode"), good)
    report = check(path, printer="p2s", multicolor=True)
    (warning,) = [f for f in report.findings if not f.ok]
    assert not report.passed_strict and (warning.rule, warning.part) == ("G008", f"{path.name}:plate_9")
    assert f"line {line} " in warning.message
    metrics = report.metrics["gcode"]
    sibling, affected = metrics["plates"]
    assert [sibling[k] for k in MASSES] == [8.4, .24, .06] and sibling["nozzle_temp_c"] == metrics["nozzle_temp_c"] == 226
    assert all(affected[k] is metrics[k] is None for k in MASSES)
    assert affected["nozzle_temp_c"] is None and affected["bed_temp_c"] == 74
