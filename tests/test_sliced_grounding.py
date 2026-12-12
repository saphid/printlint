from __future__ import annotations

import zipfile

import pytest

from printlint import check


def _square(height: float, left: int = 40) -> str:
    return f"G1 X{left} Y40 Z{height}\nG1 X{left + 20} E1\nG1 Y60 E1\nG1 X{left} E1\nG1 Y40 E1\n"


def _job(moves: str, *, start: str = "G28", end: str = "M104 S0") -> str:
    return f"{start}\nM109 S210\nG90\nM83\n{moves}{end}\n"


def _failure(path, *, plate=None):
    report = check(path, printer="a1", plate=plate)
    assert not report.passed
    failures = [finding for finding in report.findings if not finding.ok]
    assert len(failures) == 1, failures
    return failures[0]


@pytest.mark.parametrize("feature", ["Outer wall", "Support", "Raft"])
def test_first_deposition_needs_the_bed_even_for_one_layer(tmp_path, feature):
    path = tmp_path / "air.gcode"
    path.write_text(_job(f";TYPE:{feature}\n{_square(10.2)}"))
    failure = _failure(path)
    assert failure.rule == "G003" and failure.part == path.name
    assert failure.location == (40, 40, 10.2)
    assert failure.value == 1 and failure.limit == 0
    assert failure.plain and failure.fix


def test_first_deposition_in_print_order_not_minimum_z(tmp_path):
    path = tmp_path / "descending.gcode"
    path.write_text(_job(_square(10.2, 100) + _square(0.2)))
    assert _failure(path).location == (100, 40, 10.2)


def test_first_height_uses_plausible_nozzle_and_not_raft_settings_alone(tmp_path):
    path = tmp_path / "thick.gcode"
    path.write_text(_job(_square(0.6)))
    assert check(path, printer="a1", nozzle_mm=0.8).passed_strict
    path.write_text(_job("; raft_layers = 3\n; nozzle_diameter = 20\n" + _square(10.2)))
    assert not check(path, printer="a1").by_check["G003"]


def test_first_feature_label_does_not_erase_an_unlabelled_layer(tmp_path):
    path = tmp_path / "support.gcode"
    path.write_text(_job(_square(0.2) + ";TYPE:Support\nG1 X100 Y40 Z0.4\nG1 X101 E1\n"))
    assert not check(path, printer="a1").by_check["G003"]


@pytest.mark.parametrize("start_of_island", [1, 2, 3])
def test_every_layer_after_the_first_needs_support(tmp_path, start_of_island):
    path = tmp_path / "island.gcode"
    heights = [0.2, 0.4, 0.6, 0.8]
    path.write_text(_job("".join(_square(height, 40 if index < start_of_island else 100) for index, height in enumerate(heights))))
    failure = _failure(path)
    assert failure.rule == "G003"
    assert failure.location == (100, 40, heights[start_of_island])


def _two_paths(first_layer: int, feature: str, *, split: bool = False, small_first: bool = False) -> str:
    small = "G1 X110 Y40\nG1 X113 E1\nG1 Y43 E1\nG1 X110 E1\nG1 Y40 E1\n"
    if split:
        small = (
            "G1 X110 Y40\nG1 X111.5 E.5\nG1 X113 E.5\nG1 Y41.5 E.5\nG1 Y43 E.5\n"
            "G1 X111.5 E.5\nG1 X110 E.5\nG1 Y41.5 E.5\nG1 Y40 E.5\n"
        )
    layers = []
    for layer, height in enumerate((0.2, 0.4, 0.6, 0.8), start=1):
        base = ";TYPE:External perimeter\n" + _square(height)
        key = f";TYPE:{feature}\n{small}" if layer >= first_layer else ""
        layers.append(f"G1 Z{height}\n" + (key + base if small_first else base + key))
    return _job("".join(layers))


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("small_first", [False, True])
@pytest.mark.parametrize("first_layer", [1, 2, 3])
@pytest.mark.parametrize("feature", ["Overhang perimeter", "Support material", "Bridge infill"])
def test_small_path_needs_its_own_anchor(tmp_path, feature, first_layer, small_first, split):
    path = tmp_path / "pair.gcode"
    path.write_text(_two_paths(first_layer, feature, split=split, small_first=small_first))
    if first_layer == 1:
        assert check(path, printer="a1").passed_strict
    else:
        failure = _failure(path)
        assert failure.rule == "G003" and failure.location == (110, 40, first_layer / 5)


def test_small_island_is_not_diluted_by_exempt_infill_or_partial_gaps(tmp_path):
    path = tmp_path / "bridge.gcode"
    overhang = "G1 X60 Y45\nG1 X63 E1\nG1 Y48 E1\nG1 X60 E1\n"
    bridge = ";TYPE:Bridge infill\nG1 X40 Y50\nG1 X60 E1\n"
    moves = ";TYPE:External perimeter\n" + _square(0.2) + _square(0.4) + overhang + bridge
    path.write_text(_job(moves))
    assert check(path, printer="a1").passed_strict
    island = ";TYPE:Overhang perimeter\nG1 X110 Y40\nG1 X111 E1\nG1 Y41 E1\nG1 X110 E1\nG1 Y40 E1\n"
    path.write_text(_job(moves + island))
    failure = _failure(path)
    assert failure.rule == "G003" and failure.location == (110.5, 40, 0.4)


def test_short_infill_inside_a_perimeter_is_exempt_but_detached_support_is_not(tmp_path):
    path = tmp_path / "interior.gcode"
    walls = ";TYPE:External perimeter\n" + _square(0.2) + _square(0.4)
    stroke = "G1 X48 Y50\nG1 X51 E1\n"
    path.write_text(_job(walls + ";TYPE:Internal infill\n" + stroke))
    assert check(path, printer="a1").passed_strict
    path.write_text(_job(walls + ";TYPE:Support material interface\n" + stroke))
    failure = _failure(path)
    assert failure.rule == "G003" and failure.location == (48, 50, 0.4)


@pytest.mark.parametrize("feature", ["Overhang perimeter", "Support material"])
def test_small_island_cannot_borrow_support_from_another_plate(tmp_path, feature):
    path = tmp_path / "pair.gcode.3mf"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", _two_paths(1, feature))
        archive.writestr("Metadata/plate_2.gcode", _two_paths(3, feature))
    assert check(path, printer="a1", plate=1).passed_strict
    for plate in (None, 2):
        failure = _failure(path, plate=plate)
        assert failure.rule == "G003" and failure.part == "pair.gcode.3mf:plate_2"
        assert failure.location == (110, 40, 0.6)


def test_layer_after_a_vertical_gap_points_to_the_path_not_its_empty_center(tmp_path):
    path = tmp_path / "gap.gcode"
    path.write_text(_job(_square(0.2) + _square(1.2)))
    failure = _failure(path)
    assert failure.rule == "G003" and failure.location == (40, 40, 1.2)


def test_one_anchored_end_and_a_distant_crossing_are_not_an_infill_grid(tmp_path):
    path = tmp_path / "infill.gcode"
    base = ";TYPE:Infill\nG1 X20 Y40 Z0.2\nG1 X25 E1\nG1 X96 Y39\nG1 Y41 E1\n"
    path.write_text(_job(base + "G1 X20 Y40 Z0.4\nG1 X100 E1\n"))
    assert not check(path, printer="a1").by_check["G003"]


def test_purge_does_not_ground_a_model_or_displace_its_first_layer(tmp_path):
    path = tmp_path / "purge.gcode"
    moves = "; MACHINE_START_GCODE\n" + _square(0.2) + "; EXECUTABLE_BLOCK_START\n;TYPE:Outer wall\n"
    path.write_text(_job(moves + _square(0.65)))
    assert not check(path, printer="a1").by_check["G003"]
    path.write_text(_job(moves.replace("Z0.2", "Z5.0") + _square(0.35)))
    assert check(path, printer="a1").passed_strict


def test_raft_supports_higher_model_and_adaptive_layers(tmp_path):
    path = tmp_path / "raft.gcode"
    raft = ";TYPE:Raft\n" + _square(0.35) + ";TYPE:Support material interface\n" + _square(0.65)
    model = ";TYPE:Outer wall\n" + _square(1.05) + _square(1.13) + _square(1.21)
    path.write_text(_job(raft + model))
    assert check(path, printer="a1").passed_strict
    path.write_text(_job(raft + model + _square(1.29, 100)))
    assert not check(path, printer="a1").by_check["G003"]


def test_grounding_is_per_plate_also_when_selecting_one(tmp_path):
    path = tmp_path / "two.gcode.3mf"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", _job(_square(0.2)))
        archive.writestr("Metadata/plate_2.gcode", _job(_square(10.2)))
    assert check(path, printer="a1", plate=1).passed_strict
    for plate in (None, 2):
        failure = _failure(path, plate=plate)
        assert failure.rule == "G003" and failure.part == "two.gcode.3mf:plate_2"
        assert failure.location == (40, 40, 10.2)


def test_explicit_single_plate_keeps_original_part_name(tmp_path):
    path = tmp_path / "one.gcode.3mf"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", _job(_square(0.2)))
    assert all(finding.part == path.name for finding in check(path, printer="a1", plate=1).findings)


def test_preheat_is_not_shutdown(tmp_path):
    path = tmp_path / "cut.gcode"
    path.write_text(_job(_square(0.2), start="G28\nM104 S0", end=""))
    assert not check(path, printer="a1").by_check["G002"]


@pytest.mark.parametrize("end", ["M104 S0", "M140 S0", "M84", "; MACHINE_END_GCODE", "; EXECUTABLE_BLOCK_END"])
def test_shutdown_must_follow_last_deposition(tmp_path, end):
    path = tmp_path / "cut.gcode"
    path.write_text(_job(_square(0.2) + end + "\n" + _square(0.4), start="G28\nM104 S0", end=""))
    failure = _failure(path)
    assert failure.rule == "G002" and failure.message == "start_gcode=ok, end_gcode=missing"
    assert failure.plain and failure.fix
    path.write_text(_job(_square(0.2), end=end + "\nG1 E1"))
    assert check(path, printer="a1").passed_strict


def test_parking_and_slicer_settings_do_not_supply_missing_sequences(tmp_path):
    path = tmp_path / "cut.gcode"
    path.write_text(_job(_square(0.2), start="M104 S0", end="G28 X0\n; start_gcode = G28\n; end_gcode = M84"))
    failure = _failure(path)
    assert failure.rule == "G002" and failure.message == "start_gcode=missing, end_gcode=missing"
