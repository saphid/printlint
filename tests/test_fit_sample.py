from __future__ import annotations

import json
import os
import shutil
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
import trimesh

from printlint.design import load_design
from printlint.fit_sample import Setup, add, apply, create, inspect, record
from printlint.fit_sample.__main__ import main
from printlint.project import project

SETUP = Setup("mk4", "Original Prusa MK4 0.4 nozzle", "Prusament PLA @PG", 0.4, "0.20mm QUALITY @MK4 0.4")


@pytest.fixture(scope="module")
def original(tmp_path_factory):
    source = tmp_path_factory.mktemp("full") / "box"
    project(str(source), request="box with lid inside 80x50x25 mm", printer="mk4")
    return source


@pytest.fixture
def pair(original, tmp_path):
    source = shutil.copytree(original, tmp_path / "full box")
    trial = tmp_path / "fit trial"
    create(source, trial, SETUP)
    return source, trial


def _snapshot(directory):
    return {path.relative_to(directory): path.read_bytes() for path in directory.rglob("*") if path.is_file()}


def _rings(mesh, level):
    section = mesh.section(plane_origin=[0, 0, level], plane_normal=[0, 0, 1])
    assert len(section.discrete) == 2
    rings = []
    for loop in section.discrete:
        lower, upper = loop[:, :2].min(axis=0), loop[:, :2].max(axis=0)
        for corner in (lower, upper, [lower[0], upper[1]], [upper[0], lower[1]]):
            assert np.min(np.linalg.norm(loop[:, :2] - corner, axis=1)) < 1e-5
        rings.append(np.array([-lower, upper]))
    return sorted(rings, key=np.sum)


def _measure(body, lid, gap, wall, engagement):
    for mesh in (body, lid):
        assert mesh.is_volume and mesh.bounds[0, 2] == 0
        assert np.unique(mesh.vertices[:, 2]) == pytest.approx([0, wall, mesh.extents[2]])
    assert lid.extents[2] == pytest.approx(engagement + wall)
    assert body.extents[2] - engagement >= 6 and min(body.extents[:2]) >= 18
    lid.apply_transform(trimesh.transformations.rotation_matrix(np.pi, [1, 0, 0]))
    lid.apply_translation([0, 0, body.extents[2] + wall])
    rim = body.bounds[1, 2]
    assert lid.bounds[0, 2] == pytest.approx(rim - engagement)
    assert np.any(np.isclose(lid.vertices[:, 2], rim))
    for depth in (0.1, engagement / 2, engagement - 0.1):
        inside, outside = _rings(body, rim - depth)
        opening, skirt = _rings(lid, rim - depth)
        np.testing.assert_allclose(outside - inside, wall, atol=1e-5)
        np.testing.assert_allclose(skirt - opening, wall, atol=1e-5)
        np.testing.assert_allclose(opening - outside, gap, atol=1e-5)


def test_exported_joint_and_fresh_full_revision(original, tmp_path):
    source = shutil.copytree(original, tmp_path / "full")
    before = _snapshot(source)
    trial, output = tmp_path / "small", tmp_path / "revision"
    initial = create(source, trial, SETUP)
    assert initial == inspect(source, trial) and initial["choice"] is None
    assert {path.name for path in trial.glob("*.stl")} == {"body-common.stl", "lid-C-0.30-per-side.stl"}
    common = (trial / "body-common.stl").read_bytes()
    body = trimesh.load_mesh(trial / "body-common.stl")
    assert body.extents == pytest.approx([24, 18, 14])
    assert initial["sample"]["inside_mm"] == [20, 14, 12]
    for letter, gap in [("C", 0.30), ("B", 0.25), ("D", 0.35), ("A", 0.20), ("E", 0.40)]:
        state = initial if letter == "C" else add(source, trial, SETUP, letter)
        lid = state["lids"][letter]
        assert (lid["per_side_mm"], lid["total_mm"]) == (gap, 2 * gap)
        mesh = trimesh.load_mesh(trial / lid["file"])
        assert mesh.extents == pytest.approx([28 + 2 * gap, 22 + 2 * gap, 10])
        _measure(body, mesh, gap, 2, 8)
        assert (trial / "body-common.stl").read_bytes() == common
    assert len(list(trial.glob("*.stl"))) == 6
    chosen = record(source, trial, SETUP, "D")
    assert inspect(source, trial) == chosen and chosen["choice"] == "D"
    evidence = _snapshot(trial)
    result = apply(source, trial, SETUP, output)
    assert result == project(str(output))
    assert result["status"] == "design-only" and result["jobs"] == {} and result["preset"] is None
    assert result["operator"] == {"printed": False, "fit": "pending", "counts": {"body": [0, 0], "lid": [0, 0]}}
    assert result["design"] == load_design(source / "design/design.json").to_dict() | {"clearance_mm": 0.35}
    assert result["lateral_gap_mm"] == pytest.approx(0.35, abs=1e-5)
    assert _snapshot(source) == before and _snapshot(trial) == evidence


def test_nondefault_reversed_axes_and_minimum(tmp_path):
    source, trial = tmp_path / "source", tmp_path / "sample"
    setup = replace(SETUP, printer="p1s", machine="P1S 0.4", process="Standard 0.20", material="Basic PLA")
    project(str(source), request="box with lid inside 35x67x20 mm", printer="p1s", wall=3, engagement=7, clearance=0.25)
    state = create(source, trial, setup)
    assert state["sample"]["inside_mm"] == [14, 20, 10]
    assert state["lids"]["C"]["per_side_mm"] == 0.25
    with pytest.raises(ValueError):
        add(source, trial, setup, "A")
    assert inspect(source, trial) == state
    state = add(source, trial, setup, "B")
    body = trimesh.load_mesh(trial / state["body"])
    assert body.extents == pytest.approx([20, 26, 13])
    _measure(body, trimesh.load_mesh(trial / state["lids"]["B"]["file"]), 0.2, 3, 7)
    record(source, trial, setup, "B")
    result = apply(source, trial, setup, tmp_path / "new")
    assert result["status"] == "vendor-handoff" and result["jobs"] == {}
    assert result["design"] == load_design(source / "design/design.json").to_dict() | {"clearance_mm": 0.2}


def test_no_implicit_choice_or_overwrite(pair, tmp_path):
    source, trial = pair
    output = tmp_path / "new"
    for choice in ("D", "F", "c", "", None, True):
        with pytest.raises(ValueError):
            record(source, trial, SETUP, choice)
    with pytest.raises(ValueError):
        apply(source, trial, SETUP, output)
    add(source, trial, SETUP, "B")
    with pytest.raises(FileExistsError):
        add(source, trial, SETUP, "B")
    assert record(source, trial, SETUP, "none")["choice"] == "none"
    with pytest.raises(ValueError):
        apply(source, trial, SETUP, output)
    with pytest.raises(ValueError):
        record(source, trial, SETUP, "C")
    with pytest.raises(ValueError):
        add(source, trial, SETUP, "D")
    assert not output.exists() and inspect(source, trial)["choice"] == "none"


def test_setup_and_transplants(pair, tmp_path):
    source, trial = pair
    output = tmp_path / "new"
    foreign = tmp_path / "another"
    create(source, foreign, SETUP)
    wrong = [replace(SETUP, **edit) for edit in (
        {"printer": "p1s"}, {"machine": "MK4 IS"}, {"material": "PLA 2"}, {"process": "draft"}, {"nozzle_mm": 0.6},
    )]
    for setup in [*wrong, None]:
        with pytest.raises(ValueError):
            record(source, trial, setup, "C")
    record(source, trial, SETUP, "C")
    for setup in [*wrong, None]:
        with pytest.raises(ValueError):
            apply(source, trial, setup, output)
    shutil.copyfile(trial / "trial.json", foreign / "trial.json")
    duplicate = shutil.copytree(trial, tmp_path / "duplicate")
    other = shutil.copytree(source, tmp_path / "other")
    for full, small in [(source, foreign), (source, duplicate), (other, trial)]:
        with pytest.raises(ValueError):
            apply(full, small, SETUP, output)
    assert not output.exists()


def test_rejects_stale_missing_malformed_and_duplicate_evidence(pair, tmp_path):
    source, trial = pair
    output = tmp_path / "new"
    add(source, trial, SETUP, "D")
    state = record(source, trial, SETUP, "D")
    path = trial / "trial.json"
    raw = path.read_bytes()
    for damaged in (
        b"[]", b"{", b"[" * 2000, b" " * (1024 * 1024 + 1), b"{}", raw.replace(b'"choice":', b'"choice":"D","choice":'),
        raw.replace(b'"nozzle_mm":', b'"nozzle_mm":0.4,"nozzle_mm":'), raw.replace(b'"choice": "D"', b'"choice": "C"'),
        raw.replace(b'"per_side_mm": 0.35', b'"per_side_mm": 0.4'), raw.replace(b'"box/outside-slip/roof-on-rim"', b'"folio"'),
        *(json.dumps(state | edit).encode() for edit in ({"choice": []}, {"setup": None}, {"lids": []}, {"extra": 1}, {"trial_id": 1})),
    ):
        path.write_bytes(damaged)
        with pytest.raises(ValueError):
            apply(source, trial, SETUP, output)
    path.write_bytes(raw)
    assert inspect(source, trial) == state
    for artifact in (path, trial / state["body"], trial / state["lids"]["D"]["file"], source / "design/design.json", source / "design/body.stl"):
        data = artifact.read_bytes()
        artifact.unlink()
        with pytest.raises(ValueError):
            apply(source, trial, SETUP, output)
        artifact.write_bytes(data + b"! ")
        with pytest.raises(ValueError):
            apply(source, trial, SETUP, output)
        artifact.write_bytes(data)
    assert not output.exists() and inspect(source, trial) == state


def test_paths_and_existing_files(pair, tmp_path):
    source, trial = pair
    before = _snapshot(source)
    for target in (source, trial, source / "design" / "nested", trial / "nested"):
        with pytest.raises((ValueError, FileExistsError)):
            create(source, target, SETUP)
    reserved = trial / "lid-B-0.25-per-side.stl"
    reserved.write_bytes(b"unrelated")
    with pytest.raises(FileExistsError):
        add(source, trial, SETUP, "B")
    assert reserved.read_bytes() == b"unrelated"
    record(source, trial, SETUP, "C")
    for target in (source, trial, source / "new", trial / "new", tmp_path.parent / "not-sibling"):
        with pytest.raises((ValueError, FileExistsError)):
            apply(source, trial, SETUP, target)
    assert _snapshot(source) == before


def test_refuse_linked_inputs_and_destinations(pair, tmp_path):
    source, trial = pair
    link = tmp_path / "alias"
    try:
        link.symlink_to(source, target_is_directory=True)
    except OSError:
        pytest.skip("Symlinks unavailable")
    with pytest.raises(ValueError):
        create(source, link / "nested", SETUP)
    link.unlink()
    link.symlink_to(tmp_path / "missing", target_is_directory=True)
    with pytest.raises(FileExistsError):
        create(source, link, SETUP)
    body = trial / "body-common.stl"
    moved = body.rename(tmp_path / "outside.stl")
    body.symlink_to(moved)
    with pytest.raises(ValueError):
        record(source, trial, SETUP, "C")


def test_incompatible_design_or_setup(tmp_path, original):
    target = tmp_path / "trial"
    for setup in (replace(SETUP, printer="p2s"), replace(SETUP, nozzle_mm=0.6)):
        with pytest.raises(ValueError):
            create(original, target, setup)
    for edit in ({"nozzle_mm": True}, {"nozzle_mm": float("nan")}, {"process": " "}, {"material": "PLA\n"}, {"printer": "generic"}):
        with pytest.raises(ValueError):
            replace(SETUP, **edit)
    small = tmp_path / "small"
    result = project(str(small), request="box with lid inside 20x14x11 mm", printer="mk4")
    assert result["geometry_strict"]
    with pytest.raises(ValueError):
        create(small, target, SETUP)
    (small / "project.json").write_text('{"format":"folio"}')
    with pytest.raises(ValueError):
        create(small, target, SETUP)
    assert not target.exists()


def test_failed_cavity_blocks_trial(tmp_path, raised_box_floor):
    source, target = tmp_path / "failed", tmp_path / "trial"
    result = project(str(source), request="box with lid inside 35x67x20 mm", printer="mk4", wall=1.5)
    assert not result["geometry_strict"]
    failure, = [item for item in result["checks"] if not item["ok"]]
    assert (failure["rule"], failure["value"], failure["limit"]) == ("cavity", 19, 20)
    with pytest.raises(ValueError, match="source design checks"):
        create(source, target, SETUP)
    assert not target.exists()


def test_module_commands(original, tmp_path, capsys):
    source = shutil.copytree(original, tmp_path / "source")
    paths = [str(source), str(tmp_path / "trial")]
    setup = ["--printer", "mk4", "--machine", SETUP.machine, "--material", SETUP.material, "--nozzle", "0.4", "--process", SETUP.process]
    assert main(["create", *paths, *setup]) == 0
    assert "0.3 mm per side, 0.6 mm total" in capsys.readouterr().out
    assert main(["add", *paths, "D", *setup]) == 0
    assert main(["record", *paths, "D", *setup]) == 0
    assert main(["inspect", *paths]) == 0
    assert "Sample preference: D" in capsys.readouterr().out
    assert main(["apply", *paths, str(tmp_path / "revised"), *setup]) == 0
    with pytest.raises(SystemExit, match="2"):
        main(["apply", *paths, str(source), *setup])


def test_setup_flags_must_be_unique_and_unabbreviated(pair, tmp_path, capsys):
    source, trial = pair
    options = {
        "--printer": ("mk4", "p1s"),
        "--machine": (SETUP.machine, "other machine"),
        "--material": (SETUP.material, "PETG"),
        "--nozzle": ("0.4", "0.6"),
        "--process": (SETUP.process, "draft"),
    }
    setup = [token for flag, (value, _) in options.items() for token in (flag, value)]
    for action, directory, extra in (
        ("create", tmp_path / "new", []),
        ("add", trial, ["D"]),
        ("record", trial, ["C"]),
        ("apply", trial, [str(tmp_path / "revised")]),
    ):
        if action == "apply":
            record(source, trial, SETUP, "C")
        before = _snapshot(tmp_path)
        for flag, (value, other) in options.items():
            abbreviated = setup.copy()
            abbreviated[setup.index(flag)] = flag[:-1]
            for args in ([flag, other, *setup], [*setup, f"{flag}={other}"], [f"{flag}={value}", *setup], abbreviated):
                with pytest.raises(SystemExit, match="2"):
                    main([action, str(source), str(directory), *extra, *args])
                assert flag in capsys.readouterr().err
                assert _snapshot(tmp_path) == before
                assert not (tmp_path / "new").exists() and not (tmp_path / "revised").exists()


@pytest.mark.parametrize("failure", [KeyboardInterrupt, OSError])
def test_add_retries_after_failed_publication(pair, monkeypatch, failure):
    source, trial = pair
    add(source, trial, SETUP, "B")
    before = _snapshot(trial)
    previous = inspect(source, trial)
    replace_file = os.replace

    def fail_manifest(temp, destination):
        if Path(destination) == trial / "trial.json":
            raise failure
        return replace_file(temp, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_manifest)
        with pytest.raises(failure):
            add(source, trial, SETUP, "D")
    assert inspect(source, trial) == previous
    assert before.items() <= _snapshot(trial).items()
    added = add(source, trial, SETUP, "D")
    assert set(added["lids"]) == {"B", "C", "D"} and inspect(source, trial) == added
    assert record(source, trial, SETUP, "D")["choice"] == "D"


def test_error_after_commit_keeps_published_lid(pair, monkeypatch):
    source, trial = pair
    replace_file = os.replace

    def late_interrupt(temp, destination):
        replace_file(temp, destination)
        if Path(destination) == trial / "trial.json":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", late_interrupt)
        with pytest.raises(KeyboardInterrupt):
            add(source, trial, SETUP, "D")
    assert set(inspect(source, trial)["lids"]) == {"C", "D"}
    with pytest.raises(FileExistsError):
        add(source, trial, SETUP, "D")
    assert record(source, trial, SETUP, "D")["choice"] == "D"


@pytest.mark.parametrize("collision", ["link", "before-replace", "before-retry"])
def test_unrelated_identical_lid_is_never_removed_or_adopted(pair, monkeypatch, collision):
    source, trial = pair
    target = trial / "lid-D-0.35-per-side.stl"
    foreign = trial.parent / "foreign.stl"
    previous = inspect(source, trial)
    link_file, replace_file = Path.hardlink_to, os.replace

    def swap(path):
        shutil.copyfile(path, foreign)
        replace_file(foreign, target)
        link_file(foreign, target)

    def link(destination, staged):
        if destination == target and collision == "link":
            swap(staged)
            raise FileExistsError
        return link_file(destination, staged)

    def publish(temp, destination):
        if Path(destination) == trial / "trial.json":
            if collision == "before-replace":
                swap(target)
            raise OSError
        return replace_file(temp, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "hardlink_to", link)
        patch.setattr(os, "replace", publish)
        with pytest.raises(OSError):
            add(source, trial, SETUP, "D")
    if collision == "before-retry":
        swap(target)
    assert foreign.samefile(target)
    with pytest.raises(FileExistsError):
        add(source, trial, SETUP, "D")
    assert foreign.samefile(target) and inspect(source, trial) == previous
    assert record(source, trial, SETUP, "C")["choice"] == "C"


def test_failed_link_can_be_retried(pair, monkeypatch):
    source, trial = pair
    previous = inspect(source, trial)

    def unavailable(*args):
        raise OSError("hard links unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "hardlink_to", unavailable)
        with pytest.raises(OSError):
            add(source, trial, SETUP, "D")
    assert len(list(trial.glob("*.stl"))) == 2 and inspect(source, trial) == previous
    assert "D" in add(source, trial, SETUP, "D")["lids"]
