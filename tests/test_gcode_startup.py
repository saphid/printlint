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
DECLARE = "; printing object sample\n"
STOP = "; stop printing object sample\n"
MACHINE_DECLARATION = "; MACHINE_START_GCODE\n" + DECLARE + STOP


def _job(tmp_path, moves):
    path = tmp_path / "sample.gcode"
    path.write_text(moves + "M104 S0\nM140 S0\nM84\n")
    return path


def _prime(z):
    return f";TYPE:Custom\nG0 X2 Y10 Z{z}\nG1 Y140 E10 F1500\nG0 X2.3\nG1 Y10 E10 F1200\n"


@pytest.mark.parametrize("declaration", ["", DECLARE + STOP, DECLARE + "G0 Z5\nG1 E2\n" + STOP])
def test_startup_paths_survive_without_distorting_layer_height(tmp_path, declaration):
    path = _job(tmp_path, declaration + _prime(0.28) + LAYER + LINE + "G0 Z.4\nG1 X40 E1\nG0 Z.6\nG1 X50 E1\n")
    job = parse_gcode(path)
    assert job.object_names == (("sample",) if declaration else ())
    assert job.layer_height_mm == 0.2
    assert job.layer_count == 3
    assert job.linear_moves == len(job.segments) == 5
    assert [(s.z, s.x0, s.y0, s.x1, s.y1) for s in job.segments if not s.in_model_block] == [
        (0.28, 2, 10, 2, 140), (0.28, 2.3, 140, 2.3, 10),
    ]


@pytest.mark.parametrize("prime_z", [0.28, 0.6])
@pytest.mark.parametrize(
    ("layers", "fast_layer", "expected"),
    [(5, 2, []), (5, 3, []), (6, 2, [(True, 10)]), (6, 3, [(False, 1)])],
)
def test_cooling_window_uses_only_printed_layers_and_their_time(tmp_path, prime_z, layers, fast_layer, expected):
    moves = "G28\nM83\n" + DECLARE + STOP + _prime(prime_z)
    for i in range(1, layers + 1):
        # Ten seconds per layer, except for one second on the fast layer.
        z = i / 5
        moves += f";LAYER_CHANGE\n;Z:{z}\n;TYPE:Perimeter\nG0 X40 Y40 Z{z}\nG1 X50 E1 F{600 if i == fast_layer else 60}\n"
    report = check(_job(tmp_path, moves), printer="ender3")
    assert report.passed
    assert [(f.ok, f.value) for f in report.findings if f.rule == "G005"] == expected
    assert report.metrics["gcode"]["layer_count"] == layers


@pytest.mark.parametrize(
    ("opening", "closing"), [("", ""), (DECLARE, STOP), (_prime(0.28) + DECLARE, STOP), (MACHINE_DECLARATION, "")]
)
def test_first_deposit_before_a_delayed_layer_marker_keeps_its_heaters(tmp_path, opening, closing):
    moves = "G28\nM104 S210\nM140 S60\n" + opening + LINE + closing
    path = _job(tmp_path, moves + "M104 S205\nM140 S50\n;LAYER_CHANGE\n;Z:.4\nG0 Z.4\nG1 X40 E1\n")
    job = parse_gcode(path)
    assert job.layer_count == 2
    assert job.first_deposition.z == 0.2
    assert job.first_deposition.in_model_block == bool(opening)
    assert (job.nozzle_temp_c, job.bed_temp_c) == (210, 60)


@pytest.mark.parametrize("declaration", [DECLARE + STOP, MACHINE_DECLARATION])
def test_empty_declaration_cannot_hide_early_extrusion_in_an_exclusion_zone(tmp_path, declaration):
    moves = declaration + "G0 X4 Y6 Z.2\nG1 X14 E1\n" + LAYER + LINE
    assert not check(_job(tmp_path, moves), printer="p1s").by_check["G001"]


@pytest.mark.parametrize("declaration", [DECLARE + STOP, MACHINE_DECLARATION])
def test_startup_still_supplies_implicit_tool_usage_before_a_tool_change(tmp_path, declaration):
    settings = "; filament_density = 0,1.26\n; filament used [g] = 0.00,0.01\n"
    path = _job(tmp_path, settings + declaration + _prime(0.28) + "T1\n" + LAYER + LINE)
    job = parse_gcode(path)
    assert job.layer_count == 1
    assert job.invalid_density_slots == (1,)
    assert job.filament_g is None


def test_features_without_layer_markers_end_startup_and_keep_their_levels(tmp_path):
    moves = _prime(0.32) + ";TYPE:Skirt/Brim\n" + LINE
    moves += ";TYPE:Support material\nG0 Z.4\nG1 X40 E1\n;TYPE:Perimeter\nG0 Z.6\nG1 X50 E1\n"
    job = parse_gcode(_job(tmp_path, moves))
    assert job.layer_count == 3
    assert job.brim_present and job.support_length_mm == 10
    assert [(s.feature, s.z) for s in job.segments if s.in_model_block] == [
        ("brim", 0.2), ("support", 0.4), ("model", 0.6),
    ]


@pytest.mark.parametrize("prefix", ["", "; MACHINE_START_GCODE\n", ";TYPE:Custom\n"])
def test_no_startup_boundary_keeps_raw_layers(tmp_path, prefix):
    job = parse_gcode(_job(tmp_path, prefix + LINE + "G0 Z.4\nG1 X40 E1\n"))
    assert job.layer_count == 2


@pytest.mark.parametrize("prefix", ["; MACHINE_START_GCODE\n", "; EXECUTABLE_BLOCK_START\n; FEATURE: Custom\n"])
def test_machine_start_ends_before_first_layer(tmp_path, prefix):
    moves = prefix + "G0 X2 Y10 Z.32\nG1 Y140 E10\n; MACHINE_START_GCODE_END\n"
    job = parse_gcode(_job(tmp_path, moves + LAYER + LINE))
    assert job.layer_count == 1
    assert not job.segments[0].in_model_block
    assert job.first_deposition.z == 0.2


def test_markerless_scarf_folding_cannot_reclassify_a_startup_ramp(tmp_path):
    ramp = ";TYPE:Custom\nG0 X2 Y10 Z.35\nG1 Y140 Z.38 E10\n"
    seam = "G0 Z.36\nG1 X49 E.1\nG0 Z.38\nG1 X48 E.1\nG0 Z.4\nG1 X38 E1\nG0 Z.6\nG1 X48 E1\n"
    job = parse_gcode(_job(tmp_path, ramp + ";TYPE:Perimeter\n" + LINE + seam))
    assert job.layer_count == 3
    assert job.segments[0].z == 0.38
    assert job.first_non_planar_loc == (2, 140, 0.38)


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


@pytest.mark.parametrize("prefix", ["", ";TYPE:Perimeter\n", ";LAYER_CHANGE\n;TYPE:Custom\n", DECLARE + STOP + ";TYPE:Custom\n"])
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


@pytest.mark.parametrize("prefix", [START + LAYER, "G28\n", "G28\n" + MACHINE_DECLARATION])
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
