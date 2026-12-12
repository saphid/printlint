import json
import shlex
import zipfile

import numpy as np
import pytest
import trimesh

from printlint.check import check, inspect_target
from printlint.cli import main
from printlint.geometry import load_mesh_objects_strict, suggest_print_orientations, write_3mf_objects
from printlint.orient import orient


def _box(path, size):
    trimesh.creation.box(size).apply_translation((73, -24, size[2] / 2)).export(path)
    return path


def test_panel_suggestions_all_recheck_on_the_selected_printer(tmp_path):
    source = _box(tmp_path / "panel.stl", (200, 10, 240))
    assert check(source, printer="ender3").passed
    result = orient(source, printer="ender3")
    assert result["suggestions"]
    inspected = inspect_target(source, printer="ender3")["parts"][0]["suggested_orientations"]
    assert inspected == result["suggestions"]
    for index, pose in enumerate(result["suggestions"]):
        output = tmp_path / f"panel {index}.stl"
        written = orient(source, output, printer="ender3", index=index)
        assert written["chosen"] == pose
        assert check(output, printer="ender3").passed
        assert pose["bed_contact_mm2"] != 48000
    assert orient(source, printer="p1s")["chosen"]["bed_contact_mm2"] == 48000


def test_p003_suggests_only_poses_that_fit_the_checked_bed(tmp_path):
    source = _box(tmp_path / "post.stl", (0.9, 4, 40))
    bed = (2, 44, 6)
    failure = next(row for row in check(source, bed_mm=bed).errors if row.rule == "P003" and not row.ok)
    assert "printlint orient" not in failure.fix
    pose = failure.hint["suggested_orientation"]
    assert pose["bed_contact_mm2"] == 36
    copy = tmp_path / "copy.stl"
    trimesh.load(source).apply_transform(np.array(pose["transform"])).export(copy)
    checked = check(copy, bed_mm=bed)
    assert checked.by_check["P002"] and checked.by_check["P003"]
    impossible = next(row for row in check(source, bed_mm=(2, 2, 45)).errors if row.rule == "P003" and not row.ok)
    assert "suggested_orientation" not in impossible.hint and "printlint orient" not in impossible.fix


@pytest.mark.parametrize("gap", [0, 0.35, 0.6])
@pytest.mark.parametrize("single_object", [False, True])
@pytest.mark.parametrize("elbow", [False, True])
def test_contact_is_measured_per_physical_component(tmp_path, gap, single_object, elbow):
    source = tmp_path / "parts.3mf"
    sizes = [(12, 2, 2), (2, 12, 2)] if elbow else [(8, 8, 2), (1.8, 1.8, 2)]
    first, second = [trimesh.creation.box(size) for size in sizes]
    first.apply_translation(-first.bounds[0])
    second.apply_translation([sizes[0][0] + gap, 0, 0] - second.bounds[0])
    objects = [("pair", trimesh.util.concatenate([first, second]))] if single_object else [("base", first), ("foot", second)]
    write_3mf_objects(source, objects)
    original = source.read_bytes()
    valid = elbow if gap else not elbow
    report = check(source)
    assert report.by_check["P003"] is valid
    contacts = [row for row in report.findings if row.rule == "P003"]
    assert len(contacts) == (2 if gap else 1)
    if gap and not elbow:
        failure, = [row for row in contacts if not row.ok]
        assert failure.hint["bed_contact_mm2"] == 3.2
        if not single_object:
            assert failure.part == "parts.3mf::foot"
    output = tmp_path / "seated.3mf"
    result = orient(source, output, seat=True)
    assert result["seat_viable"] is valid
    assert check(output).by_check["P003"] is valid
    inspected = inspect_target(source)["parts"][0]
    if "suggested_orientations" in inspected:
        assert inspected["suggested_orientations"] == result["suggestions"]
    for index, pose in enumerate(result["suggestions"]):
        copy = tmp_path / f"pose-{index}.3mf"
        assert orient(source, copy, index=index)["chosen"] == pose
        assert check(copy).by_check["P003"]
    assert source.read_bytes() == original


def test_incomplete_contact_graph_cannot_certify_a_pose(tmp_path, monkeypatch):
    monkeypatch.setattr("printlint.rules._MAX_CLEARANCE_PAIRS", 0)
    source = tmp_path / "pair.3mf"
    base = trimesh.creation.box((8, 8, 2)).apply_translation((0, 0, 1))
    write_3mf_objects(source, [("base", base), ("other", base.copy().apply_translation((8.1, 0, 0)))])
    report = check(source)
    assert not report.by_check["P003"] and not report.by_check["P009"]
    assert not inspect_target(source)["parts"][0]["suggested_orientations"]
    with pytest.raises(ValueError, match="cannot verify grounding"):
        orient(source)
    result = orient(source, seat=True)
    assert not result["seat_viable"] and "unverified" in result["warnings"][0]


@pytest.mark.parametrize("layout", ["touching", "disconnected", "two-shells"])
def test_displaced_layout_advice_agrees_with_seated_copy(tmp_path, layout):
    source, output = tmp_path / "assembly.3mf", tmp_path / "seated.3mf"
    touching = layout == "touching"
    base = trimesh.creation.box((20, 20, 10)).apply_translation((0, 0, 15))
    tab = trimesh.creation.box((8, 8, 5)).apply_translation((14 if touching else 14.35, 0, 16.5))
    objects = [("assembly", trimesh.util.concatenate([base, tab]))] if layout == "two-shells" else [("base", base), ("tab", tab)]
    write_3mf_objects(source, objects)
    original = source.read_bytes()
    failure = next(row for row in check(source).errors if row.rule == "P003" and not row.ok)
    assert ("--seat" in failure.fix) is touching
    assert failure.hint["seated_contact_ok"] is touching
    assert bool(inspect_target(source)["parts"][0]["suggested_orientations"]) is touching
    if not touching:
        with pytest.raises(ValueError, match="P003"):
            orient(source, output)
        assert not output.exists()
    result = orient(source, output, seat=True)
    assert source.read_bytes() == original
    assert result["seat_viable"] is touching
    assert any("float" in warning for warning in result["warnings"]) is not touching
    rechecked = check(output)
    assert rechecked.passed_strict is touching
    for rule in ("P003", "P004"):
        assert rechecked.by_check[rule] is touching


def test_margin_height_and_explicit_override_survive_recheck(tmp_path):
    source = _box(tmp_path / "panel.stl", (200, 10, 240))
    profile = tmp_path / "my bed.toml"
    profile.write_text('[printer]\nbase="p1s"\nbed_mm=[250,250,255]\nbed_margin_mm=10\n')
    output = tmp_path / "turned panel.stl"
    result = orient(source, output, profile_file=profile, material="pla")
    assert result["chosen"]["bed_contact_mm2"] != 48000
    command = shlex.split(result["recheck"])
    assert command == ["printlint", "check", str(output), "--material", "pla", "--profile", str(profile)]
    assert main(command[1:]) == 0
    assert orient(source, printer="p1s", profile_file=profile)["chosen"]["bed_contact_mm2"] == 48000
    profile.write_text("[printer]\nbed_mm=[200,200,200]\nbed_margin_mm=5\n")
    with pytest.raises(ValueError, match="P002"):
        orient(source, profile_file=profile)


def test_diagonal_fit_and_height_rescue(tmp_path):
    source = _box(tmp_path / "tall.stl", (20, 15, 260))
    output = tmp_path / "diagonal.stl"
    assert not check(source, printer="ender3").by_check["P002"]
    result = orient(source, output, printer="ender3")
    assert result["chosen"]["improves_current"]
    assert all(pose["tilt_from_current_deg"] not in (0, 180) for pose in result["suggestions"])
    assert check(output, printer="ender3").by_check["P002"]
    assert max(trimesh.load(output).extents[:2]) <= 220


def test_only_viable_original_and_its_inverse_remain(tmp_path):
    source = _box(tmp_path / "post.stl", (100, 100, 240))
    result = orient(source, printer="ender3")
    assert result["chosen"]["tilt_from_current_deg"] == 0
    assert not any(pose["improves_current"] for pose in result["suggestions"])
    assert len(result["suggestions"]) == 2
    with pytest.raises(ValueError, match="out of range"):
        orient(source, printer="ender3", index=2)


def test_diagonal_transform_does_not_round_a_tight_fit_out_of_bounds():
    mesh = trimesh.creation.box((260, 15, 10))
    width = 275 / np.sqrt(2)
    pose = suggest_print_orientations(mesh, usable_bed_mm=(width, width, 12))[0]
    mesh.apply_transform(np.array(pose.transform))
    assert max(mesh.extents[:2]) <= width + 1e-6


@pytest.mark.parametrize("size", [(400, 400, 400), (1, 1, 1)])
def test_no_fit_does_not_write_or_claim_an_improvement(tmp_path, size):
    source = _box(tmp_path / "part.stl", size)
    output = tmp_path / "copy.stl"
    with pytest.raises(ValueError, match="P003"):
        orient(source, output)
    assert not output.exists()
    seated = orient(source, output, seat=True)
    assert not seated["suggestions"] and not seated["chosen"]["improves_current"]
    assert seated["warnings"] and output.exists()


def test_contact_threshold_is_for_the_new_footprint(tmp_path):
    source = _box(tmp_path / "pin.stl", (1, 1, 40))
    output = tmp_path / "turned.stl"
    assert not check(source).by_check["P003"]
    result = orient(source, output)
    assert result["chosen"]["improves_current"]
    assert all(pose["bed_contact_mm2"] == 40 for pose in result["suggestions"])
    assert check(output).by_check["P003"]


def test_candidate_uses_its_own_minimum_before_top_k():
    mesh = trimesh.creation.box((40, 4, 1))
    assert suggest_print_orientations(mesh, top_k=1)[0].bed_contact_mm2 == 160
    best = suggest_print_orientations(mesh, usable_bed_mm=(2, 44, 6), top_k=1)
    assert len(best) == 1 and best[0].bed_contact_mm2 == 40 and best[0].improves_current
    mesh.apply_transform(np.array(best[0].transform))
    np.testing.assert_allclose(mesh.extents, [1, 40, 4])
    assert suggest_print_orientations(mesh, usable_bed_mm=(2, 2, 2)) == []


@pytest.mark.parametrize("alias", ["source", "symlink", "hardlink"])
def test_source_is_never_an_output(tmp_path, alias):
    source = _box(tmp_path / "source.stl", (40, 10, 60))
    original = source.read_bytes()
    output = tmp_path / f"{alias}.stl"
    if alias == "symlink":
        output.symlink_to(source)
    elif alias == "hardlink":
        output.hardlink_to(source)
    with pytest.raises(ValueError, match="overwrite"):
        orient(source, output, seat=True)
    assert source.read_bytes() == original


def test_seat_does_not_apply_diagonal_yaw_or_move_objects_individually(tmp_path):
    source, output = tmp_path / "project.3mf", tmp_path / "copy.3mf"
    pieces = [
        ("rail & base", trimesh.creation.box((260, 10, 8)).apply_translation((82.25, -47, 7.1234567))),
        ("tab", trimesh.creation.box((10, 10, 8)).apply_translation((54, -25, 9.1234567))),
    ]
    write_3mf_objects(source, pieces)
    with zipfile.ZipFile(source, "a") as archive:
        archive.writestr("Metadata/project_settings.config", "{}")
    before = dict(load_mesh_objects_strict(source))
    result = orient(source, output, seat=True, printer="ender3")
    warning = " ".join(result["warnings"])
    assert "Geometry-only" in warning and "project settings" in warning and "P003" in warning
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(output) as exported:
        assert "Metadata/project_settings.config" in original.namelist()
        assert "Metadata/project_settings.config" not in exported.namelist()
    expected = np.eye(4)
    expected[2, 3] = -before["rail & base"].bounds[0, 2]
    np.testing.assert_array_equal(result["chosen"]["transform"], expected)
    np.testing.assert_array_equal(result["chosen"]["rotation_matrix"], np.eye(3))
    assert result["chosen"]["euler_xyz_deg"] == [0, 0, 0]
    after = dict(load_mesh_objects_strict(output))
    assert before.keys() == after.keys()
    for name, mesh in after.items():
        np.testing.assert_allclose(mesh.bounds, before[name].bounds + expected[:3, 3], atol=1e-7)


def test_project_layout_must_stay_grounded_after_rotation(tmp_path):
    source, output = tmp_path / "pair.3mf", tmp_path / "pair-copy.3mf"
    write_3mf_objects(
        source,
        [
            ("one", trimesh.creation.box((40, 4, 10))),
            ("two", trimesh.creation.box((40, 4, 10)).apply_translation((0, 20, 0))),
        ],
    )
    result = orient(source, output)
    assert result["chosen"]["tilt_from_current_deg"] == 0
    assert all(mesh.bounds[0, 2] == 0 for _, mesh in load_mesh_objects_strict(output))


def test_seat_writes_even_a_submicron_translation(tmp_path):
    source, output = tmp_path / "raised.3mf", tmp_path / "seated.3mf"
    write_3mf_objects(source, [("part", trimesh.creation.box((20, 10, 10)).apply_translation((3, 4, 5 + 1e-9)))])
    assert load_mesh_objects_strict(source)[0][1].bounds[0, 2] > 0
    orient(source, output, seat=True)
    assert load_mesh_objects_strict(output)[0][1].bounds[0, 2] == 0


def test_ply_warning_does_not_pollute_json(tmp_path, capsys, caplog):
    source = _box(tmp_path / "source.stl", (15, 10, 8))
    output = tmp_path / "copy.ply"
    assert main(["orient", str(source), "-o", str(output), "--seat", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert output.exists() and result["recheck"] is None
    assert "cannot read PLY" in caplog.text and "cannot read PLY" in result["warnings"][0]
