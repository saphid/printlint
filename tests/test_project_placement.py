"""A portable containment decision must survive without a project, profile or job."""

import hashlib
import json
import math
import shutil
import struct
from pathlib import Path

import numpy as np
import pytest
import trimesh

from printlint.geometry import face_cap, load_mesh_strict
from printlint.geometry.build_volume import SOLVER_REVISION, BuildVolume, Placement, Transform
from printlint.project import project
from printlint.project.placement import describe, named_volume, placement
from printlint.project.placement.__main__ import main

HEADER = {"version": 1, "units": "mm", "height_mm": 200, "xy_inset_mm": 0}


def disk(x=0, y=0, **options):
    return json.dumps({**HEADER, "disk": {"center_mm": [x, y], "radius_mm": 100}, **options})


@pytest.fixture(scope="module")
def boxes(tmp_path_factory):
    root = tmp_path_factory.mktemp("boxes")
    large, small = root / "135", root / "128"
    project(str(large), request="a box with a lid, inside 135 x 135 x 25 mm", printer="generic")
    project(str(small), source=str(large), length=128, width=128)
    return large, small


def snapshot(root):
    return {p.relative_to(root): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize(("volume", "digest"), [
    ("flsun-q5", "f27756a415fd906e49e0ba09fa591ace55bf7e7713e17b5ee24b475b2109cd9e"),
    ("disk-200", "c14db5dee1a21925da1d9fabad5d7689cb8e16fccea307813b87370d0958c6b9"),
])
def test_two_revisions_on_the_literal_beds(boxes, tmp_path, volume, digest):
    for index, source in enumerate(boxes):
        before = snapshot(source)
        folder = tmp_path / source.name
        report = placement(folder, source=source, volume=volume)
        assert report["volume"]["sha256"] == digest
        assert report["solver_revision"] == SOLVER_REVISION
        assert json.loads((folder / "placement.json").read_bytes()) == report
        assert (folder / "README.txt").read_text(encoding="utf-8") == describe(report)
        assert str(tmp_path) not in json.dumps(report) and str(source) not in json.dumps(report)
        body, lid = report["parts"]["body"], report["parts"]["lid"]
        assert body["extents_mm"] == pytest.approx([139 - 7 * index, 139 - 7 * index, 27])
        assert lid["extents_mm"] == pytest.approx([143.6 - 7 * index, 143.6 - 7 * index, 10])
        assert body["status"] == "fits"
        assert report["status"] == lid["status"] == ("impossible" if index == 0 else "fits")
        assert (lid["transform"] is None) == (index == 0)
        for part in (body, lid):
            assert part["print_orientation"] == "as-exported"
            assert part["sha256"] == hashlib.sha256((source / part["source"]).read_bytes()).hexdigest()
            assert (folder / part["file"]).read_bytes() == (source / part["source"]).read_bytes()
        moved = folder.rename(tmp_path / f"moved {index}")
        saved = snapshot(moved)
        assert placement(moved, verify=True) == report
        assert snapshot(moved) == saved and snapshot(source) == before


def test_q5_is_the_literal_polygon_not_a_disk():
    q5, circle = named_volume("flsun-q5"), named_volume("disk-200")
    vertices = json.loads(q5.to_json())["polygon_mm"]
    assert len(vertices) == 72 and [100, -2.44929e-14] in vertices
    for side, status in ((140, "fits"), (150, "impossible")):
        square = trimesh.creation.box([side, side, 4]).apply_translation([0, 0, 2])
        assert q5.place(square, mode="yaw").status == circle.place(square, mode="yaw").status == status
    ring = trimesh.creation.cylinder(radius=99.96, sections=144, height=4).apply_translation([0, 0, 2])
    assert circle.place(ring, mode="yaw").status == "fits"
    decision = q5.place(ring, mode="yaw")
    assert decision.status == "impossible" and "width" in decision.reason and decision.transform is None


def test_cli_reopens_without_definition_and_distinguishes_current_from_possible(boxes, tmp_path, capsys):
    source = boxes[0]
    fixed, shifted = tmp_path / "fixed", tmp_path / "translated"
    args = ["create", str(source)]
    assert main([*args, str(fixed), "--volume", "offset-225", "--mode", "fixed"]) == 1
    text = capsys.readouterr().out
    assert "impossible" in text and "fixed" in text and "XY inset" in text
    previous = snapshot(fixed)
    raw = tmp_path / "bed.json"
    raw.write_text(json.dumps({**HEADER, "height_mm": 250, "rectangle_mm": [[3, 3], [228, 228]]}))
    assert main([*args, str(shifted), "--volume-file", str(raw), "--mode", "translate", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["volume"]["name"] is None and "bed.json" not in json.dumps(report)
    assert report["volume"]["sha256"] == named_volume("offset-225").sha256
    assert report["volume"]["sha256"] == "736b2d9d7a7d7959e06a93277c7370bad623cd492b9339cf1ea3881b5c345c21"
    assert "polygon_mm" in json.loads(report["volume"]["resolved_json"])
    assert "Possible pose" in describe(report) and "vendor slicer" in report["next"]
    for part in report["parts"].values():
        assert part["as_supplied"] == "impossible" and part["status"] == "fits"
        assert part["transform"] == {"yaw_deg": 0, "translation_mm": [115.5, 115.5]}
    raw.unlink()
    moved = shifted.rename(tmp_path / "portable")
    assert main(["verify", str(moved), "--source", str(source), "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == report
    assert placement(moved, verify=True) == report
    with pytest.raises(ValueError, match="Different source"):
        placement(moved, verify=True, source=boxes[1])
    assert snapshot(fixed) == previous


def test_negative_coordinates_full_precision_and_fixed_replay(boxes, tmp_path, monkeypatch):
    folder = tmp_path / "shift"
    center = [-200.12345678901235, 300.9876543210988]
    report = placement(folder, source=boxes[1], definition=disk(*center, xy_inset_mm=1.1), mode="translate")
    for part in report["parts"].values():
        assert part["transform"]["translation_mm"] == center
    assert placement(folder, verify=True) == report

    # Simulate a solver that still returns the same candidate, but can no
    # longer confirm its *applied* coordinates. Comparing records alone fails here.
    original = BuildVolume.place

    def no_replay(self, mesh, *, mode):
        if mode == "fixed" and mesh.bounds[1, 0] < 0:
            return Placement("inconclusive", "Could not verify")
        return original(self, mesh, mode=mode)

    monkeypatch.setattr(BuildVolume, "place", no_replay)
    with pytest.raises(ValueError, match="fixed replay"):
        placement(folder, verify=True)


def test_yaw_about_zero_then_translate_original_vertices(tmp_path):
    source = tmp_path / "long"
    project(str(source), request="box with lid inside 190x20x25 mm")
    definition = json.dumps({**HEADER, "rectangle_mm": [[3, 3], [170, 170]]})
    straight = placement(tmp_path / "straight", source=source, definition=definition, mode="translate")
    assert straight["status"] == "impossible"
    folder = tmp_path / "diagonal"
    report = placement(folder, source=source, definition=definition, mode="yaw")
    for part in report["parts"].values():
        mesh = load_mesh_strict(folder / part["file"])
        pose = part["transform"]
        assert pose["yaw_deg"] == 45
        rotated = Transform(45, tuple(pose["translation_mm"])).apply(mesh.vertices)
        assert rotated[:, :2].min() >= 3 and rotated[:, :2].max() <= 170
        np.testing.assert_array_equal(rotated[:, 2], mesh.vertices[:, 2])
    assert placement(folder, verify=True) == report


@pytest.mark.parametrize(("definition", "status"), [
    (disk(height_mm=27), "fits"),
    (disk(height_mm=math.nextafter(27.0, 0)), "impossible"),
    (disk(x=999931), "inconclusive"),
])
def test_z_boundary_and_unreplayable_search(boxes, tmp_path, definition, status):
    folder = tmp_path / "test"
    report = placement(folder, source=boxes[0], definition=definition)
    part = report["parts"]["body"]
    assert part["status"] == status and part["reason"]
    assert (part["transform"] is None) == (status != "fits")
    assert placement(folder, verify=True) == report


def test_folio_uses_the_two_print_poses_without_inheriting_the_profile(tmp_path):
    source, folder = tmp_path / "folio", tmp_path / "portable"
    project(str(source), design="folio")
    before = snapshot(source)
    report = placement(folder, source=source, volume="flsun-q5")
    assert snapshot(source) == before and report["status"] == "fits"
    assert set(report["parts"]) == {"tray", "lid"}
    assert report["parts"]["lid"]["extents_mm"][2] == pytest.approx(8.42)
    assert report["compatibility"] == report["machine_qualification"] == "not assessed"
    assert all(word not in json.dumps(report).lower() for word in ("p1s", "petg", "preset", "nozzle"))
    assert placement(folder, verify=True, source=source) == report


def test_past_job_evidence_does_not_change_or_travel_with_geometry(tmp_path):
    source = tmp_path / "mk4"
    project(str(source), request="box with lid inside 80x50x25 mm", printer="mk4")
    original = placement(tmp_path / "before", source=source, volume="disk-200")
    # A historical record can claim strict success and a physical fit even
    # when the job can no longer be confirmed. Never resume or endorse it.
    jobs = source / "jobs-0123456789ab"
    (jobs / "assembly").mkdir(parents=True)
    (jobs / "assembly/progress.json").write_text(json.dumps({"fit": "assembled", "counts": {"body.stl": [1, 0], "lid.stl": [1, 0]}}))
    (jobs / "readback.json").write_text('{"passed_strict":true}')
    state = source / "project.json"
    saved = json.loads(state.read_bytes())
    saved.update(jobs=jobs.name, preset="mk4-quality-pla", hashes={"body": {"manifest.json": "e" * 64}}, build_id="c" * 32)
    state.write_text(json.dumps(saved))
    before = snapshot(source)
    folder = tmp_path / "after"
    assert placement(folder, source=source, volume="disk-200") == original
    changed = placement(tmp_path / "changed", source=source, definition=disk(height_mm=10))
    assert changed["status"] == "impossible" and changed["record_sha256"] != original["record_sha256"]
    assert not {"operator", "jobs", "fit", "counts", "preset", "hashes", "build_id", "checked"} & changed.keys()
    assert set(snapshot(folder)) == {Path(name) for name in ("placement.json", "README.txt", "body.stl", "lid.stl")}
    assert snapshot(source) == before


def test_geometry_cannot_clear_a_failed_source_check(tmp_path, raised_box_floor):
    source = tmp_path / "failed"
    result = project(str(source), request="box with lid inside 80x50x25 mm")
    assert result["status"] == "design-failed"
    report = placement(tmp_path / "decision", source=source, volume="disk-200")
    assert report["status"] == "fits" and report["source"]["recorded_check_failed"]
    assert "failed checks first" in report["next"]


def test_all_stored_vertices_count_even_when_close_enough_to_merge(boxes, tmp_path):
    source = shutil.copytree(boxes[1], tmp_path / "source")
    path = source / "design/body.stl"
    data = bytearray(path.read_bytes())
    # A single slightly lower occurrence of an otherwise shared corner.
    offsets = [84 + 50 * face + 12 + 12 * i + 8 for face in range(int.from_bytes(data[80:84], "little")) for i in range(3)]
    z = next(pos for pos in reversed(offsets) if struct.unpack_from("<f", data, pos)[0] == 0)
    struct.pack_into("<f", data, z, -1e-9)
    path.write_bytes(data)
    state = source / "project.json"
    record = json.loads(state.read_bytes())
    record["design"]["body.stl"] = hashlib.sha256(data).hexdigest()
    state.write_text(json.dumps(record))
    folder = tmp_path / "evidence"
    report = placement(folder, source=source, volume="disk-200")
    assert report["parts"]["body"]["status"] == "impossible"
    assert report["parts"]["body"]["transform"] is None
    assert placement(folder, verify=True) == report
    with face_cap(1), pytest.raises(ValueError, match="face"):
        placement(folder, verify=True)


@pytest.fixture(scope="module")
def decision(boxes, tmp_path_factory):
    folder = tmp_path_factory.mktemp("decisions") / "saved"
    placement(folder, source=boxes[1], definition=disk(-300, 450), mode="translate")
    return folder


@pytest.mark.parametrize(("path", "replacement"), [
    ("volume.resolved_json", BuildVolume(disk(-300, 450, xy_inset_mm=0.3)).to_json()),
    ("volume.sha256", "0" * 64), ("volume.name", "disk-200"), ("solver_revision", "future"),
    ("version", True), ("source.jobs", "historical"), ("machine_qualification", "checked"),
    ("parts.lid.file", "../body.stl"), ("parts.body.source", "/unrelated/part.stl"),
    ("parts.lid.transform.translation_mm", [math.nextafter(-300.0, 0), 450.0]),
    ("parts.lid.transform.yaw_deg", False), ("parts.lid.print_orientation", "assembled"),
    ("parts.body.reason", "unchanged"), ("parts.lid.status", "impossible"), ("parts.tray", {}),
    ("mode", "yaw"),  # Same decisions and transforms must not hide a changed input mode.
])
def test_record_edits_fail_closed_without_rewriting(decision, tmp_path, path, replacement):
    folder = shutil.copytree(decision, tmp_path / "copy")
    record = folder / "placement.json"
    report = json.loads(record.read_bytes())
    parent = report
    *keys, field = path.split(".")
    for key in keys:
        parent = parent[key]
    parent[field] = replacement
    record.write_bytes((json.dumps(report, sort_keys=True, indent=2) + "\n").encode())
    before = snapshot(folder)
    with pytest.raises(ValueError):
        placement(folder, verify=True)
    assert snapshot(folder) == before


def test_altered_mesh_source_or_view_and_independent_record(boxes, tmp_path, decision):
    modified = shutil.copytree(boxes[1], tmp_path / "modified")
    stl = modified / "design/lid.stl"
    stl.write_bytes((modified / "design/body.stl").read_bytes())
    with pytest.raises(ValueError, match="lid.stl"):
        placement(decision, verify=True, source=modified)
    with pytest.raises(ValueError, match="lid.stl"):
        placement(tmp_path / "new", source=modified, volume="disk-200")
    assert not (tmp_path / "new").exists()
    assert placement(decision, verify=True)["status"] == "fits"
    for name in ("lid.stl", "README.txt", "jobs.gcode"):
        folder = shutil.copytree(decision, tmp_path / name)
        (folder / name).write_bytes((folder / "body.stl").read_bytes())
        with pytest.raises(ValueError):
            placement(folder, verify=True)


def test_changed_source_during_evaluation_leaves_no_record(boxes, tmp_path, monkeypatch):
    source = shutil.copytree(boxes[0], tmp_path / "source")
    output = tmp_path / "record"
    original = BuildVolume.place

    def changed(self, mesh, *, mode):
        (source / "design/lid.stl").write_bytes(b"changed")
        return original(self, mesh, mode=mode)

    monkeypatch.setattr(BuildVolume, "place", changed)
    with pytest.raises(ValueError, match="lid.stl"):
        placement(output, source=source, volume="flsun-q5")
    assert not output.exists()


def test_prevent_overwrite_and_mixed_inputs(boxes, decision):
    before = snapshot(decision)
    with pytest.raises(FileExistsError):
        placement(decision, source=boxes[0], volume="flsun-q5")
    for directory in (boxes[0], decision):
        with pytest.raises(ValueError, match="outside"):
            placement(directory / "bad", source=boxes[0], volume="flsun-q5")
    for args in ({"mode": "fixed"}, {"volume": "disk-200"}, {"definition": disk()}):
        with pytest.raises(ValueError, match="new folder"):
            placement(decision, verify=True, **args)
    assert snapshot(decision) == before


def test_linked_file_with_matching_bytes_is_refused(decision, tmp_path):
    folder = shutil.copytree(decision, tmp_path / "linked")
    lid = folder / "lid.stl"
    lid.unlink()
    try:
        lid.symlink_to(decision / "lid.stl")
    except OSError:
        pytest.skip("Symlinks unavailable")
    with pytest.raises(ValueError, match="unlinked"):
        placement(folder, verify=True)


def test_reject_ambiguous_or_unsupported_volumes(boxes, tmp_path, capsys):
    output = tmp_path / "invalid"
    for options in ({}, {"volume": "p1s"}, {"volume": "disk-200", "definition": disk()},
                    {"volume": "flsun-q5", "mode": ""}, {"definition": disk(exclusions=[[0, 0, 5, 5]])},
                    {"definition": disk(height_mm=math.inf)}, {"definition": disk().replace('"mm"', '"mm","units":"mm"')}):
        with pytest.raises(ValueError):
            placement(output, source=boxes[0], **options)
    raw = tmp_path / "oversized.json"
    raw.write_bytes(b" " * 16384 + disk().encode())
    for args in (["--volume-file", str(raw)], ["--volume", "flsun-q5", "--volume", "disk-200"],
                 ["--volume", "disk-200", "--mode", "fixed", "--mode", "yaw"]):
        with pytest.raises(SystemExit) as error:
            main(["create", str(boxes[0]), str(output), *args])
        assert error.value.code == 2 and "error" in capsys.readouterr().err
    assert not output.exists()
