import pytest

from printlint import check, parse_gcode

START = """G28
M83
;TYPE:Custom
M104 T0 S170
M109 T0 R170
M140 S60
G0 X0 Y-4 Z15
M104 S215
G1 E2
G0 X15 Z0.2 E7 ; purge
G0 X25 E4
"""
LAYER = ";LAYER_CHANGE\n;Z:0.2\n;HEIGHT:0.2\n;TYPE:Perimeter\n"
LINE = "G0 X40 Y40 Z.2\nG1 X50 E1\n"


def _job(tmp_path, moves):
    path = tmp_path / "sample.gcode"
    path.write_text(moves + "M104 S0\nM140 S0\nM84\n")
    return path


@pytest.mark.parametrize("start", [START, START.replace("G0 X15 Z0.2", "G0 Z0.2\nG0 X15")])
def test_startup_and_equivalent_split_purge(tmp_path, start):
    path = _job(tmp_path, start + LAYER + LINE)
    analysis = parse_gcode(path)
    assert analysis.layer_count == 1
    assert analysis.non_planar_moves == 0
    assert analysis.first_non_planar_loc is None
    assert analysis.nozzle_temp_c == 215 and analysis.bed_temp_c == 60
    assert analysis.bbox_min == (40, 40, 0.2)
    assert check(path, printer="mk4").passed_strict


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ((0, -4, 15), (315, -4, 0.2)),
        ((0, -100, 15), (15, -100, 0.2)),
        ((-300, -4, 15), (15, -4, 0.2)),
        ((1, -4, 15), (15, -4, 0.2)),
        ((0, -5, 15), (15, -4, 0.2)),
        ((0, -4, 14), (15, -4, 0.2)),
        ((0, -4, 15), (16, -4, 0.2)),
        ((0, -4, 15), (15, -5, 0.2)),
        ((0, -4, 15), (15, -4, 0.3)),
        ((15, -4, 15), (0, -4, 0.2)),
        ((0, -4, 0.2), (15, -4, 15)),
    ],
)
def test_custom_first_ramp_outside_mk4_purge_stroke_still_warns(tmp_path, start, end):
    approach = "G0 X{} Y{} Z{}\n".format(*start)
    ramp = "G0 X{} Y{} Z{} E7 ; purge\n".format(*end)
    path = _job(tmp_path, "G28\nM83\n;TYPE:Custom\n" + approach + ramp + LAYER + LINE)
    report = check(path, printer="mk4")
    assert not report.passed_strict
    assert [warning.location for warning in report.warnings if warning.rule == "G007"] == [end]


@pytest.mark.parametrize(("start_z", "end_z"), [(0.2, 0.4), (0.4, 0.2)])
def test_first_real_ramp_after_startup(tmp_path, start_z, end_z):
    path = _job(tmp_path, START + LAYER + f"G0 X40 Y40 Z{start_z}\nG1 X50 Z{end_z} E1 ; purge\n")
    analysis = parse_gcode(path)
    assert analysis.non_planar_moves == 1
    assert analysis.max_non_planar_dz_mm == 0.2
    assert analysis.max_non_planar_angle_deg == 1.1
    report = check(path, printer="mk4")
    assert report.passed and not report.passed_strict
    (warning,) = report.warnings
    assert warning.rule == "G007" and warning.location == (50, 40, end_z)
    assert "climb" not in warning.message and "up and sideways" not in warning.plain


@pytest.mark.parametrize("prefix", ["", ";TYPE:Custom\n", ";TYPE:Perimeter\n"])
@pytest.mark.parametrize("tail", ["", LAYER + LINE])
def test_in_bed_ramp_before_any_layer_or_without_markers(tmp_path, prefix, tail):
    path = _job(tmp_path, "G28\n" + prefix + "G0 X30 Y40 Z15\nG1 X40 Z.2 E7 ; purge\n" + tail)
    analysis = parse_gcode(path)
    assert analysis.first_non_planar_loc == (40, 40, 0.2)
    assert analysis.non_planar_moves == 1


@pytest.mark.parametrize("prefix", ["", ";TYPE:Perimeter\n", ";LAYER_CHANGE\n;TYPE:Custom\n"])
def test_front_edge_geometry_alone_is_not_a_startup_block(tmp_path, prefix):
    path = _job(tmp_path, "G28\n" + prefix + "G0 X0 Y-4 Z15\nG0 X15 Z.2 E7 ; purge\n" + LAYER + LINE)
    assert parse_gcode(path).first_non_planar_loc == (15, -4, 0.2)


def test_first_layer_ends_custom_startup_even_without_a_perimeter_label(tmp_path):
    path = _job(tmp_path, START + "M109 R205\n;LAYER_CHANGE\n;Z:3\nG0 X40 Y40 Z3\nG1 X50 E1\n")
    analysis = parse_gcode(path)
    assert analysis.nozzle_temp_c == 205
    assert analysis.first_deposition.z == 3
    report = check(path, printer="mk4")
    assert report.by_check["G001"] and not report.by_check["G003"]


def test_markerless_stationary_prime_and_full_circle(tmp_path):
    path = _job(tmp_path, "G28\nM82\nG0 Z15\nG1 E5\nG1 X0 Y0 Z15 E6\nG0 X40 Y40 Z.2\nG2 I5 J0 E7\n")
    analysis = parse_gcode(path)
    assert analysis.layer_count == analysis.arc_moves == 1
    assert analysis.first_deposition.z == 0.2
    assert analysis.filament_g == 0.02


@pytest.mark.parametrize("prefix", [START + LAYER, "G28\n"])
def test_later_marker_cannot_erase_floating_first_deposit(tmp_path, prefix):
    path = _job(tmp_path, prefix + "G0 X80 Y80 Z3\nG1 X90 E1\n" + LAYER + LINE)
    report = check(path, printer="mk4")
    failure = next(item for item in report.findings if item.rule == "G003")
    assert not failure.ok and failure.location == (80, 80, 3)


@pytest.mark.parametrize("move", ["G1 X15 Z-1 E7", "G1 X300 Z.2 E7"])
def test_purge_comment_does_not_disable_bounds(tmp_path, move):
    path = _job(tmp_path, "G28\nG0 X5 Y10 Z15\n" + move + " ; purge\n" + LAYER + LINE)
    assert not check(path, printer="mk4").by_check["G001"]


@pytest.mark.parametrize(
    ("commands", "expected"),
    [
        ("M104 T0 S210\nM104 T1 S245", 210),
        ("M104 T1 S245\nM109 T0 R210\nT1", 245),
        ("T1\nM104 S225\nM104 T0 S200\nT255", 225),
        ("M104 S230\nM109 R205", 205),
        ("M104 S230\nM104 S0", None),
        ("M104 T0 S230\nT1", None),
        ("M104 T1 S230", None),
        ("", None),
    ],
)
def test_temperature_is_active_tool_target_at_first_deposition(tmp_path, commands, expected):
    path = _job(tmp_path, f"G28\n{commands}\nM190 R60\n" + LINE + "M104 S250\nM140 S85\nG1 X60 E1\n")
    analysis = parse_gcode(path)
    assert analysis.nozzle_temp_c == expected
    assert analysis.bed_temp_c == 60


def test_no_deposition_has_no_print_target(tmp_path):
    path = _job(tmp_path, "G28\nM104 S170\nG0 Z15\nG1 E2\n")
    analysis = parse_gcode(path)
    assert analysis.nozzle_temp_c is None and analysis.layer_count == 0
