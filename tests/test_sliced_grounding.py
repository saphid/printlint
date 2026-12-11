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
