import zipfile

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
WALL_APPROACH = (
    START + "G0 X35 E4\nG0 X45 E4\nG0 X48 Z.05\nG0 X51 Z.2\nG92 E0\n"
    "G1 E-.8\nG0 Z.4\nG0 X90 Y80\nG0 Z.2\nG1 E.8\n"
)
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


@pytest.mark.parametrize("first_target", [215, 200])
@pytest.mark.parametrize(
    "markers",
    [
        LAYER, "", ";Z:.2\n", ";TYPE:Perimeter\n", "G0 X80 Y80\n" + LAYER, "G1 E-1\nG1 E1\n" + LAYER, "T1\n" + LAYER,
        ";Z:.4\n;TYPE:Perimeter\n", ";Z:.2\n;TYPE:Unknown\n", ";Z:.2\n;TYPE:Firewall\n",
    ],
)
def test_late_layer_evidence_applies_only_to_the_same_continuous_wall(tmp_path, first_target, markers):
    moves = WALL_APPROACH + f"M109 R{first_target}\nG1 X40 E2\nM104 S215\nG1 Y30 E2\n" + markers + "G1 X90 E2\n"
    path = _job(tmp_path, moves)
    expected = markers == LAYER
    for budget in (1, 100):
        job = parse_gcode(path, max_segments=budget)
        first = job.first_deposition
        assert (first.x0, first.y0, first.x1, first.y1, first.z) == (90, 80, 40, 80, 0.2)
        assert (job.nozzle_temp_c, job.bed_temp_c) == (first_target, 60)
        assert first.feature == "model" and first.in_model_block == job.has_model_markers == expected
    assert [s.in_model_block for s in job.segments[:6]] == [False] * 4 + [expected] * 2
    assert job.non_planar_moves == 0


@pytest.mark.parametrize("layer_first", [True, False])
@pytest.mark.parametrize("second", ["X20", "Y30"])
@pytest.mark.parametrize(("nozzle", "bed"), [(215, 60), (200, 45)])
def test_first_wall_accepts_staggered_labels_without_moving_its_onset(tmp_path, layer_first, second, nozzle, bed):
    layer = ";LAYER_CHANGE\n;Z:.2 ; first layer\n;HEIGHT:.2\n"
    wall = ";TYPE:Perimeter\n;WIDTH:.45\n"
    early, late = (layer, wall) if layer_first else (wall, layer)
    moves = WALL_APPROACH + f"M109 R{nozzle}\nM140 S{bed}\nG1 X40 E2\nM104 S215\nM140 S60\n"
    path = _job(tmp_path, moves + early + f"G1 {second} E1\n" + late + "G1 X60 E1\n")
    for budget in (1, 100):
        job = parse_gcode(path, max_segments=budget)
        first = job.first_deposition
        assert (first.x0, first.y0, first.x1, first.y1, first.z) == (90, 80, 40, 80, 0.2)
        assert (job.nozzle_temp_c, job.bed_temp_c) == (nozzle, bed)
        assert first.in_model_block and job.has_model_markers
    assert [s.in_model_block for s in job.segments] == [False] * 4 + [True] * 3


@pytest.mark.parametrize(
    "interruption",
    [
        "G0 X45\nG0 X40", "G2 I5 J0", "G1 E-1\nG1 E1", "G92 E0", "T1\nT0", "G0 Z.3\nG0 Z.2",
        "G10\nG11", "; FLUSH_START\n; FLUSH_END", "; MACHINE_START_GCODE\n; MACHINE_START_GCODE_END",
        ";Z:.4", ";Z:.4\n;Z:.2", ";TYPE:Infill", ";TYPE:Support material\n;TYPE:Perimeter",
    ],
)
def test_conflicting_or_interrupted_wall_cannot_be_confirmed_later(tmp_path, interruption):
    moves = WALL_APPROACH + "G1 X40 E2\n;TYPE:Perimeter\n" + interruption + "\nG1 Y30 E2\n" + LAYER + "G1 X90 E2\n"
    path = _job(tmp_path, moves)
    for budget in (1, 100):
        job = parse_gcode(path, max_segments=budget)
        assert job.first_deposition.x0 == 90
        assert not job.first_deposition.in_model_block and not job.has_model_markers


@pytest.mark.parametrize("start_x", [235, 220])
@pytest.mark.parametrize(
    "boundary",
    [
        DECLARE + STOP,
        DECLARE + STOP + "M486 S0\n",
        DECLARE + "G0 Z5\nG1 E1\n" + STOP,
        DECLARE + "G1 E1\n;TYPE:Custom\n",
        DECLARE + STOP + _prime(0.28) + ";LAYER_CHANGE\n",
    ],
)
def test_delayed_wall_label_keeps_the_whole_wall(tmp_path, boundary, start_x):
    moves = "G28\nM83\n" + _prime(0.28) + boundary
    moves += f"G0 X{start_x} Y80 Z.2\nG1 X210 E1\n;TYPE:External perimeter\nG1 X190 E1\n"
    path = _job(tmp_path, moves)
    job = parse_gcode(path)
    assert job.layer_count == 1
    assert (job.bbox_min[0], job.bbox_max[0]) == (190, start_x)
    assert [(seg.x0, seg.x1) for seg in job.segments if seg.in_model_block] == [(start_x, 210), (210, 190)]
    assert check(path, printer="ender3").by_check["G001"] == (start_x == 220)


@pytest.mark.parametrize(
    "marker", [";LAYER_CHANGE", "; CHANGE_LAYER", ";LAYER_CHANGE:0", ";LAYER:0", ";LAYER_CHANGE first", "; CHANGE_LAYER: 1/6"],
)
@pytest.mark.parametrize("start_x", [235, 220])
def test_layer_comment_placement_preserves_the_first_wall(tmp_path, marker, start_x):
    prime = "G28\nM83\nM104 S210\nM140 S60\n;TYPE:Custom\nG0 X2 Y10 Z.2\nG1 Y140 E10\nG92 E0\n"
    wall = f"G0 X{start_x} Y80\nG1 X210 E.93\nM104 S205\nM140 S50\n;TYPE:External perimeter\nG1 X190 E.75\n"
    for suffix in ("", " ; first layer", "\n; first layer"):
        path = _job(tmp_path, prime + marker + suffix + "\n" + wall)
        job = parse_gcode(path)
        assert job.first_deposition.in_model_block
        assert (job.bbox_min[0], job.bbox_max[0]) == (190, start_x)
        assert (job.nozzle_temp_c, job.bed_temp_c) == (210, 60)
        assert check(path, printer="ender3").by_check["G001"] == (start_x == 220)


@pytest.mark.parametrize("comment", ["", " ; after prime", "; after purge"])
def test_feature_comment_does_not_change_startup_or_hide_the_wall(tmp_path, comment):
    moves = _prime(0.28).replace(";TYPE:Custom", ";TYPE:Custom" + comment)
    moves += f";TYPE:External perimeter{comment}\nG0 X235 Y80 Z.2\nG1 X210 E1\n;TYPE:Perimeter\nG1 X190 E1\n"
    path = _job(tmp_path, moves)
    job = parse_gcode(path)
    assert job.layer_count == 1
    assert (job.first_deposition.x0, job.first_deposition.x1) == (235, 210)
    assert not check(path, printer="ender3").by_check["G001"]


@pytest.mark.parametrize(
    ("printer", "early", "rule", "location"),
    [
        ("ender3", "G0 X80 Y80 Z3\nG1 X90 E1\n", "G003", (80, 80, 3)),
        ("p1s", "G0 X4 Y6 Z.2\nG1 X14 E1\n", "G001", (9, 6, 0.2)),
    ],
)
@pytest.mark.parametrize("boundary", [DECLARE + STOP, "; CHANGE_LAYER ; layer 1/2\n"])
def test_early_deposition_after_a_prime_keeps_plate_hazards_and_targets(tmp_path, printer, early, rule, location, boundary):
    start = "G28\nM104 S210\nM140 S60\n" + _prime(0.28) + boundary
    later = "M104 S205\nM140 S50\n" + LAYER + LINE + "M104 S0\nM140 S0\nM84\n"
    path = tmp_path / "plates.gcode.3mf"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Metadata/plate_2.gcode", start + LINE + later)
        archive.writestr("Metadata/plate_12.gcode", start + early + later)
    job = parse_gcode(path, plate=12)
    assert (job.nozzle_temp_c, job.bed_temp_c) == (210, 60)
    assert check(path, printer=printer, plate=2).by_check[rule]
    for plate in (12, None):
        report = check(path, printer=printer, plate=plate)
        assert [item.location for item in report.findings if item.rule == rule and not item.ok] == [location]


@pytest.mark.parametrize("boundary", [DECLARE + STOP, ";LAYER:0\n", ";LAYER:-1\n", ";MESH:sample.stl\n", "G92 E0\n"])
def test_first_layer_before_a_late_feature_label_counts_for_cooling(tmp_path, boundary):
    moves = "G28\nM104 S210\nM140 S60\n" + _prime(0.2) + boundary + LINE
    moves += "M104 S205\nM140 S50\n;TYPE:WALL-OUTER\n"
    for layer in range(2, 7):
        moves += f"G0 X40 Z{layer / 5}\nG1 X50 E1 F{600 if layer == 3 else 60}\n"
    path = _job(tmp_path, moves)
    job = parse_gcode(path)
    assert (job.layer_count, job.min_layer_time_s) == (6, 1)
    assert (job.nozzle_temp_c, job.bed_temp_c) == (210, 60)
    report = check(path, printer="ender3")
    assert [item.value for item in report.warnings if item.rule == "G005" and not item.ok] == [1]


@pytest.mark.parametrize("first", ["", " ; prime the nozzle"])
@pytest.mark.parametrize(
    ("step", "mark"),
    [
        ("G0 X2.3\nG92 E0\n", ""),
        ("G92 E0\nG0 X2.3\n", ""),
        ("G0 X2.3 Z.28\nG92 E0\n", " ; prime the nozzle"),
        ("G0 X2.3 Z.28\nG92 E0\n", " ; second prime line"),
        ("G92 E0\nG0 X2.3 Z.28\n", ""),
        ("G92 E0\nG0 X2.3 Z.28\n", " ; prime the nozzle"),
        ("G0 Z.28\nG0 X2.3\nG92 E0\n", " ; prime the nozzle"),
        ("G91\nG0 Z.3\nG0 X.3 Z-.3\nG90\nG92 E0\n", ""),
    ],
)
def test_extruder_reset_between_prime_strokes_keeps_both_out_of_the_print(tmp_path, first, step, mark):
    moves = DECLARE + STOP + f";TYPE:Custom\nG0 X2 Y10 Z.28\nG1 Y140 E10{first}\n{step}G1 Y10 E10{mark}\n"
    job = parse_gcode(_job(tmp_path, moves + "G92 E0\n" + LAYER + LINE))
    assert job.layer_count == 1
    assert (job.bbox_min, job.bbox_max) == ((40, 40, 0.2), (50, 40, 0.2))
    assert [segment.in_model_block for segment in job.segments] == [False, False, True]


@pytest.mark.parametrize("mode", ["M82", "M83"])
@pytest.mark.parametrize(
    "approach",
    [
        "G92 E0\nG0 X80 Y80 Z.2",
        "G0 X80 Y80 Z.2\nG92 E0",
        "G0 Z.6\nG0 X80 Y80\nG92 E0\nG0 Z.2\nG0 Z.2",
        "G92 E0\nG1 E-1\nG0 X80 Y80\nG1 Z.2 E{recover}",
        "G92 E0\nG1 E-1\nG0 X80 Y80\nG1 Z.2\nG1 E{recover}",
        "G92 E0\n;LAYER_CHANGE ; first\nG1 E-1\nG0 X80 Y80\nG1 Z.7 E{recover}\nG0 Z.2",
        "G92 E0\n;TYPE:Perimeter\nG1 E-1\nG0 X80 Y80\nG1 Z.7 E{recover}\nG0 Z.2",
    ],
)
def test_prime_reset_and_unretraction_preserve_six_printed_layers(tmp_path, mode, approach):
    moves = f"G28\n{mode}\nM104 S210\nM140 S60\n;TYPE:Custom\nG0 X2 Y10 Z.4\nG1 Y140 E10\n"
    moves += approach.format(recover=0 if mode == "M82" else 1) + "\nG1 X90 E1 F60\nM104 S205\nM140 S50\n"
    for layer in range(2, 7):
        amount = layer if mode == "M82" else 1
        moves += f";LAYER_CHANGE\nG0 X80 Z{layer / 5}\nG1 X90 E{amount} F{600 if layer == 3 else 60}\n"
    path = _job(tmp_path, moves)
    job = parse_gcode(path)
    assert (job.first_deposition.x0, job.first_deposition.z) == (80, 0.2)
    assert (job.nozzle_temp_c, job.bed_temp_c) == (210, 60)
    assert (job.layer_count, job.min_layer_time_s) == (6, 1)
    report = check(path, printer="ender3")
    assert [item.value for item in report.warnings if item.rule == "G005" and not item.ok] == [1]


@pytest.mark.parametrize("approach", ["G0 Z.2", "G1 E-1\nG0 Z.2\nG1 E1", "G92 E0\nG1 E-1\nG1 Z.2 E1"])
@pytest.mark.parametrize("direction", ["X90", "Y90", "Y70"])
@pytest.mark.parametrize(("prime_z", "marker"), [(0.4, ";TYPE:Perimeter\n"), (0.28, "")])
def test_new_print_height_at_the_prime_endpoint_keeps_the_first_wall(tmp_path, approach, direction, prime_z, marker):
    moves = f"G28\nM83\nM104 S210\nM140 S60\n;TYPE:Custom\nG0 X80 Y10 Z{prime_z}\nG1 Y80 E5\n"
    moves += approach + f"\nG1 {direction} E.4 F60\nM104 S205\nM140 S50\n" + marker
    for layer in range(2, 7):
        moves += f"G0 X80 Y80 Z{layer / 5}\nG1 {direction} E.4 F{600 if layer == 3 else 60}\n"
    path = _job(tmp_path, moves)
    job = parse_gcode(path)
    assert (job.first_deposition.x0, job.first_deposition.y0, job.first_deposition.z) == (80, 80, 0.2)
    assert (job.layer_count, job.nozzle_temp_c, job.bed_temp_c) == (6, 210, 60)
    assert [f.value for f in check(path, printer="ender3").warnings if f.rule == "G005"] == [1]


@pytest.mark.parametrize("reset", ["", "G92 E0\n"])
@pytest.mark.parametrize(("approach", "direction"), [("G1 E-1\nG0 Z3\nG1 E1", "X12"), ("G0 Z3", "Y150")])
@pytest.mark.parametrize("marker", [";TYPE:Perimeter\n", ""])
def test_vertical_travel_can_start_a_floating_wall(tmp_path, reset, approach, direction, marker):
    moves = "G28\nM83\nM104 S210\nM140 S60\n;TYPE:Custom\nG0 X2 Y10 Z.28\nG1 Y140 E10\n" + reset
    moves += f"{approach}\nG1 {direction} E.4\nM104 S205\nM140 S50\n{marker}G0 X2 Y140 Z.2\nG1 {direction} E.4\n"
    path = _job(tmp_path, moves)
    job = parse_gcode(path)
    assert (job.layer_count, job.nozzle_temp_c, job.bed_temp_c) == (2, 210, 60)
    report = check(path, printer="ender3")
    assert [f.location for f in report.findings if f.rule == "G003" and not f.ok] == [(2, 140, 3)]


@pytest.mark.parametrize("boundary", ["", "G92 E0\n", LAYER])
def test_wall_continuing_the_prime_direction_at_new_z_keeps_the_corner(tmp_path, boundary):
    moves = "G28\nM83\nM104 S230\nM140 S70\n;TYPE:Custom\nG0 X40 Y27.8 Z.28\nG1 X20 E1.6\n"
    moves += boundary + "G0 Z.2\nG1 X10 E.4\nM104 S225\nM140 S65\nG1 Y40 E.488\n"
    path = _job(tmp_path, moves + ("" if boundary == LAYER else LAYER) + "G1 X40 E1.2\n")
    job = parse_gcode(path)
    assert (job.first_deposition.x0, job.first_deposition.x1, job.first_deposition.z) == (20, 10, 0.2)
    assert (job.nozzle_temp_c, job.bed_temp_c) == (230, 70)
    report = check(path, printer="p1s", material="petg")
    assert [f.location for f in report.findings if f.rule == "G001" and not f.ok] == [(15, 27.8, 0.2)]


@pytest.mark.parametrize("marker", [";Z:.2", "; Z_HEIGHT: 0.2"])
@pytest.mark.parametrize("suffix", ["", " ; first layer", ";first layer", "\n; first layer"])
def test_numeric_layer_boundary_overrides_a_parallel_return(tmp_path, marker, suffix):
    moves = "G28\nM83\nM104 S230\nM140 S70\n;TYPE:Custom\nG0 X20 Y28.2 Z.2\nG1 X10 E.4\nG92 E0\n"
    moves += marker + suffix + "\nG0 Y27.8\nG1 X20 E.4\nM104 S225\nM140 S65\n;TYPE:Perimeter\nG1 X40 E.8\n"
    path = _job(tmp_path, moves)
    job = parse_gcode(path)
    assert (job.bbox_min[0], job.bbox_max[0], job.nozzle_temp_c, job.bed_temp_c) == (10, 40, 230, 70)
    report = check(path, printer="p1s", material="petg")
    assert [f.location for f in report.findings if f.rule == "G001" and not f.ok] == [(15, 27.8, 0.2)]


@pytest.mark.parametrize("setting", [";Z:.2mm", ";Z:0.2.1 ; note", "; Z_HEIGHT: 0.2 = 3", "; Z_HEIGHT_GCODE: 0.2", ";Z:0.2e1"])
def test_partial_numeric_tokens_do_not_end_a_prime(tmp_path, setting):
    moves = _prime(0.28).replace("G0 X2.3", setting + "\nG0 X2.3")
    job = parse_gcode(_job(tmp_path, moves + LAYER + LINE))
    assert job.layer_count == 1 and job.first_deposition.x0 == 40


@pytest.mark.parametrize("markers", [";Z:.6 ; layer\n;HEIGHT:.4 ; thickness", "; Z_HEIGHT: .6;layer\n; LAYER_HEIGHT: .4;thickness"])
def test_annotated_height_preserves_the_full_scarf_band(tmp_path, markers):
    job = parse_gcode(_job(tmp_path, markers + "\nG0 X40 Y40 Z.22\nG1 X50 Z.6 E1\n"))
    assert job.non_planar_moves == 0 and job.layer_count == 1 and job.segments[0].z == 0.6


@pytest.mark.parametrize("outbound", ["G1 Y140 E10", "G1 Y62 E4\nG1 Y140 E6"])
@pytest.mark.parametrize(
    "inbound",
    [
        "G1 Y10 E10", "G1 Y75 E5 ; back\n\nG1 F1200\nG1 Y10 E5", "G91\nG1 Y-39 E3\nG1 Y-91 E7\nG90",
        "G1 Y75 E5\n; second pass\nG1 Y10 E5", "G1 Y75 E5\nG1 X2.3 Y75 Z.28 F1200\nG1 Y10 E5",
    ],
)
@pytest.mark.parametrize("coords", ["", " X2.3 Y140 Z.28"])
def test_whole_return_pass_survives_splits_hops_and_stationary_recovery(tmp_path, outbound, inbound, coords):
    moves = "G28\nM83\n;TYPE:Custom\nG0 X2 Y10 Z.28\n" + outbound
    moves += "\nG1 E-1\nG91\nG0 X.1 Z.3\nG0 X.2 Z-.3\nG90\nG92 E0\nG1" + coords + " E1\n"
    path = _job(tmp_path, moves + inbound + "\n" + LAYER + LINE)
    job = parse_gcode(path)
    assert job.linear_moves == len(job.segments) == outbound.count("G1 Y") + inbound.count("G1 Y") + 1
    assert all(s.feature == "brim" and not s.in_model_block for s in job.segments[:-1])
    assert sum(abs(s.y1 - s.y0) for s in job.segments[:-1]) == 260
    for analysis in (job, parse_gcode(path, max_segments=1)):
        assert analysis.layer_count == 1 and analysis.first_deposition.x0 == 40
        assert analysis.bbox_min == (40, 40, 0.2)


@pytest.mark.parametrize("note", ["", "; continue\n", "; layer_change_gcode = G1 Z.4\n", "G1 F600\n"])
def test_return_that_continues_past_the_start_of_the_prime_is_a_wall(tmp_path, note):
    moves = "G28\nM83\nM104 S230\nM140 S70\n;TYPE:Custom\nG0 X20 Y28.2 Z.2\nG1 X10 E.4\nG92 E0\n"
    moves += "G0 Y27.8\nG1 X20 E.4\n" + note + "G1 X30 E.4\nM104 S225\nM140 S65\n;TYPE:Perimeter\nG1 X40 E.4\n"
    path = _job(tmp_path, moves)
    job = parse_gcode(path)
    assert (job.bbox_min[0], job.bbox_max[0], job.nozzle_temp_c, job.bed_temp_c) == (10, 40, 230, 70)
    report = check(path, printer="p1s", material="petg")
    assert [f.location for f in report.findings if f.rule == "G001" and not f.ok] == [(15, 27.8, 0.2)]


@pytest.mark.parametrize(
    "wall",
    [
        "G1 X234.9999 E.00004",
        "G1 X234.999999 E.001",
        "G1 X222.5 E5",
        "G1 X210.2 E10",
        "G1 X210 E10\nG1 X209 E.4",
        "G1 X222.5 E4\nG1 X210 E6",
        "G1 X222.5 E5\nG1 X210 Y80.4 E5",
        "G1 X222.5 E5\nG1 E-1\nG1 E1\nG1 X210 E5",
        "G1 X222.5 E5\nG0 X221\nG1 X210 E5",
        "G1 X222.5 E5\nT1\nG1 X210 E5",
        "G1 X222.5 E5\n;Z:.2 ; wall\nG1 X210 E5",
        "G1 X222.5 E5\n;LAYER_CHANGE ; first layer\nG1 X210 E5",
        "G1 X222.5 E5\n;TYPE:External perimeter\nG1 X210 E5",
        "G1 X222.5 E5\n;MESH:sample.stl\nG1 X210 E5",
    ],
)
def test_a_partial_or_interrupted_return_keeps_its_first_segment(tmp_path, wall):
    moves = "G28\nM83\nM104 S210\n;TYPE:Custom\nG0 X210 Y80 Z.2\nG1 X222.5 E5\nG1 X235 E5\nG0 Y80.3\n"
    path = _job(tmp_path, moves + wall + "\nM104 S205\n;TYPE:Perimeter\nG1 X190 E1\n")
    for budget in (1, 100):
        job = parse_gcode(path, max_segments=budget)
        assert (job.first_deposition.x0, job.nozzle_temp_c) == (235, 210)
    assert not check(path, printer="ender3").by_check["G001"]


@pytest.mark.parametrize("travel", ["", "G0 Y80.3\n"])
def test_matching_only_the_last_piece_of_a_variable_flow_pass_is_not_a_prime(tmp_path, travel):
    moves = "G28\nM83\n;TYPE:Custom\nG0 X210 Y80 Z.2\nG1 X220 E2\nG1 X235 E8\n"
    path = _job(tmp_path, moves + travel + "G1 X220 E8\n;TYPE:Perimeter\nG1 X190 E1\n")
    assert parse_gcode(path).first_deposition.x0 == 235
    assert not check(path, printer="ender3").by_check["G001"]


@pytest.mark.parametrize("recovery", ["", "G0 Z.7\nG0 Z.28\n"])
def test_absolute_extrusion_and_split_diagonal_return(tmp_path, recovery):
    moves = "M82\n;TYPE:Custom\nG0 X10 Y10 Z.28\nG1 X22 Y26 E4\nG1 X40 Y50 E10\nG1 E9\n"
    moves += recovery + "G0 X40.4 Y49.7\nG1 E10\nG1 X25.4 Y29.7 E15\nG1 X10.4 Y9.7 E20\nM83\n"
    job = parse_gcode(_job(tmp_path, moves + LAYER + LINE))
    assert (job.layer_count, job.linear_moves, job.first_deposition.x0) == (1, 5, 40)


def test_unresolved_return_keeps_first_piece_and_line_cap(tmp_path, monkeypatch):
    import printlint.gcode

    moves = "G28\nM83\n;TYPE:Custom\nG0 X210 Y80 Z.28\nG1 X235 E10\nG0 Y80.3\nG1 X222.5 E5\n"
    path = _job(tmp_path, moves + "G1 F1200\n" * 100 + "G1 X210 E5\n" + LAYER + LINE)
    assert parse_gcode(path, max_segments=1).first_deposition.x0 == 235
    monkeypatch.setattr(printlint.gcode, "MAX_GCODE_LINES", 8)
    with pytest.raises(ValueError, match="8 line cap"):
        parse_gcode(path)


@pytest.mark.parametrize(("notes", "start"), [(62, 40), (63, 2.3)])
def test_skipped_comments_still_consume_the_return_lookahead(tmp_path, notes, start):
    moves = _prime(0.28).replace("G1 Y10 E10", "G1 Y75 E5\n" + "; note\n" * notes + "G1 Y10 E5")
    job = parse_gcode(_job(tmp_path, moves + LAYER + LINE), max_segments=1)
    assert job.first_deposition.x0 == start


@pytest.mark.parametrize("return_arm", ["G0 X18 E15\n", "G0 X120 E7\n", ""])
def test_inset_corner_of_a_nozzle_load_needs_the_whole_return(tmp_path, return_arm):
    moves = "; EXECUTABLE_BLOCK_START\n; FEATURE: Custom\nG0 X18 Y1 Z.28\nG0 X240 E15\nG0 Y11 E.7\n"
    moves += "G0 X239.5\nG0 E.2\nG0 Y1.5 E.7\n" + return_arm + "; MACHINE_START_GCODE_END\n"
    job = parse_gcode(_job(tmp_path, moves + LAYER + LINE))
    assert job.first_deposition.x0 == (40 if return_arm == "G0 X18 E15\n" else 239.5)


@pytest.mark.parametrize("comment", ["", " ; prime the nozzle", " ; second prime line", " ; purge"])
def test_inline_comment_cannot_hide_a_new_wall_after_repositioning(tmp_path, comment):
    moves = "G28\nM83\n;TYPE:Custom\nG0 X2 Y10 Z.28\nG1 Y140 E10\nG92 E0\n"
    moves += f"G0 X235 Y80 Z.2\nG1 X210 E1{comment}\n;TYPE:Perimeter\nG1 X190 E1\n"
    path = _job(tmp_path, moves)
    assert parse_gcode(path).first_deposition.x0 == 235
    assert not check(path, printer="ender3").by_check["G001"]


@pytest.mark.parametrize(
    ("wall", "target"),
    [
        ("T1\nG0 Y80.3\nG1 X210 E10", 215),
        ("G0 Y80.3\nG1 X210 E.93", 210),
        ("G1 X210 E.93", 210),
        ("G0 Y140\nG1 X210 E10", 210),
        ("G0 Y80.3\n;LAYER_CHANGE ; first\nG1 X210 E10", 210),
    ],
)
def test_reverse_wall_still_counts_after_a_tool_flow_or_location_change(tmp_path, wall, target):
    moves = "G28\nM83\nM104 S210\nM104 T1 S215\n;TYPE:Custom\nG0 X210 Y80 Z.2\nG1 X235 E10\nG92 E0\n"
    path = _job(tmp_path, moves + wall + " ; prime\nM104 S205\n;TYPE:Perimeter\nG1 X190 E1\n")
    job = parse_gcode(path)
    assert (job.first_deposition.x0, job.nozzle_temp_c) == (235, target)
    assert not check(path, printer="ender3").by_check["G001"]


@pytest.mark.parametrize("end", [" ; prime the nozzle\n", "\nG92 E0\nG1 E-1\nG1 E1\n"])
def test_new_z_approach_after_a_completed_prime_keeps_early_model_evidence(tmp_path, end):
    moves = "G28\nM83\nM104 S230\nM140 S70\n;TYPE:Custom\nG0 X2 Y10 Z.28\nG1 Y140 E10" + end
    moves += "G0 Z.2\nG0 X4 Y6\nG1 X14 E1\nM104 S225\nM140 S65\n" + LAYER + LINE
    path = _job(tmp_path, moves)
    job = parse_gcode(path)
    assert (job.nozzle_temp_c, job.bed_temp_c) == (230, 70)
    assert not check(path, printer="p1s", material="petg").by_check["G001"]


@pytest.mark.parametrize("marker", [";LAYER:1\n", ";MESH:sample.stl\n", ";LAYER_CHANGE\n"])
def test_a_late_marker_cannot_hide_an_unlabelled_first_move_in_a_keepout(tmp_path, marker):
    moves = "G28\nG0 X4 Y6 Z.2\nG1 X14 E1\n" + marker + LINE
    path = _job(tmp_path, moves)
    assert not parse_gcode(path).first_deposition.in_model_block
    assert not check(path, printer="p1s").by_check["G001"]


@pytest.mark.parametrize(
    "setting",
    [
        "; layer_change_gcode = ; layer num/total_layer_count: 1/6",
        "; change_layer_gcode = M73 L1",
        "; LAYER_CHANGE = M73 L1",
        ";LAYER_COUNT:6",
    ],
)
def test_settings_cannot_add_nozzle_load_time_to_a_printed_layer(tmp_path, setting):
    moves = f"{setting}\n; EXECUTABLE_BLOCK_START\n; FEATURE: Custom\nG28\nM83\n"
    moves += "G0 X18 Y1 Z.28\nG1 X218 E15 F2000\n; MACHINE_START_GCODE_END\n"
    for layer, height in enumerate((0.12, 0.2, 0.28, 0.36, 0.44, 0.52), 1):
        moves += f"; CHANGE_LAYER\n; Z_HEIGHT: {height}\nG0 X40 Y40 Z{height}\nG1 X50 E1 F{600 if layer == 3 else 60}\n"
    job = parse_gcode(_job(tmp_path, moves))
    assert not job.segments[0].in_model_block
    assert (job.layer_count, job.min_layer_time_s) == (6, 1)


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
@pytest.mark.parametrize(("next_z", "count"), [(0.4, 2), (0.21, 1)])
def test_no_startup_boundary_keeps_raw_layers(tmp_path, prefix, next_z, count):
    job = parse_gcode(_job(tmp_path, prefix + LINE + f"G0 Z{next_z}\nG1 X40 E1\n"))
    assert job.layer_count == count


@pytest.mark.parametrize("next_z", [0.2, 0.4])
def test_confirmed_prime_return_stays_out_of_markerless_layers(tmp_path, next_z):
    # Same extrusion per mm as the return. It is still a separate wall.
    job = parse_gcode(_job(tmp_path, _prime(0.28) + f"G0 Z{next_z}\nG1 X15.3 E1\n"))
    assert job.layer_count == 1
    assert job.first_deposition.z == next_z and not job.has_model_markers


@pytest.mark.parametrize(("label", "layers", "minimum"), [("Custom", 6, 1), ("Prime", 5, None)])
def test_markerless_vertical_stack_retains_ambiguous_custom_level(tmp_path, label, layers, minimum):
    moves = f"G28\nM83\n;TYPE:{label}\nG0 X40 Y40 Z.6\nG1 X50 E1 F600\n"
    for i, z in enumerate((0.2, 0.4, 0.8, 1, 1.2)):
        moves += f"G0 Z{z}\nG1 X{40 if i % 2 == 0 else 50} E1 F60\n"
    job = parse_gcode(_job(tmp_path, moves), max_segments=1)
    assert (job.layer_count, job.min_layer_time_s) == (layers, minimum)
    assert job.first_deposition.z == 0.2 and not job.has_model_markers


def test_markerless_prime_time_cannot_mask_a_fast_layer_at_the_same_height(tmp_path):
    moves = "G28\nM83\n;TYPE:Custom\nG0 X40 Y40 Z.6\nG1 X50 E1 F60\n"
    for i in range(1, 7):
        moves += f"G0 Z{i / 5}\nG1 X{40 if i % 2 else 50} E1 F{600 if i == 3 else 60}\n"
    job = parse_gcode(_job(tmp_path, moves))
    assert (job.layer_count, job.min_layer_time_s) == (6, 1)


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


@pytest.mark.parametrize(
    "prefix",
    [
        "",
        ";TYPE:Perimeter\n",
        ";LAYER_CHANGE\n;TYPE:Custom\n",
        ";LAYER_CHANGE ; first layer\n;TYPE:Custom\n",
        ";TYPE:Custom ; annotated\n",
        "; layer_change_gcode = M73 L1\n;TYPE:Custom\n",
        DECLARE + STOP + ";TYPE:Custom\n",
    ],
)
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
