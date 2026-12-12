"""Straight insertion of an unprinted rectangular item in assembly coordinates."""

import json
import math
import shutil
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest
import trimesh

from printlint import check, load_brief, load_submission
from printlint.probes import run_probes
from printlint.rules import Context, load_meshes
from printlint.spec import Instance, Part, Probe, SpecError, Submission, validate_probe

FRAME = Path(__file__).resolve().parents[1] / "examples" / "insertion"
GLUED = load_brief(FRAME / "glued.toml")
PATH = GLUED.probes[0]


@pytest.fixture
def frame():
    sub = load_submission(FRAME)
    meshes, errors = load_meshes(sub)
    assert not errors
    return Context(GLUED, sub, meshes)


def _probe(ctx, **params):
    probe = replace(PATH, params={**PATH.params, **params})
    (finding,) = run_probes(replace(ctx, brief=replace(ctx.brief, probes=(probe,))))
    return finding


def test_seated_blank_fits_but_cannot_pass_the_corner():
    report = check(FRAME, FRAME / "glued.toml")
    assert report.metrics["pieces"] == 7
    assert report.by_check["A001"] and not report.by_check["insertion_path"]
    (hit,) = [f for f in report.errors if not f.ok]
    assert hit.part == "corner.obj" and "corner" in hit.plain and "6" in hit.plain
    assert hit.hint["instance"] == 6 and hit.hint["checked_instances"] == list(range(7))
    assert hit.hint["surface_interval_mm"] == [19, 29] and hit.hint["witness_travel_mm"] == 24
    assert hit.location == pytest.approx((7, 7, 12)) and hit.value == pytest.approx(288)
    assert "before" in hit.fix
    earlier = check(FRAME, FRAME / "insert-first.toml")
    assert earlier.passed_strict and earlier.metrics["pieces"] == 7
    assert next(f for f in earlier.findings if f.rule == "insertion_path").hint["checked_instances"] == list(range(6))


def test_corner_can_go_on_after_the_blank(frame):
    # Lower the actual corner envelope onto the six preassembled members.
    assert _probe(frame, size_mm=[19, 19, 2], seated_center_mm=[3.5, 3.5, 12], already_in_place=["rail", "jamb", "ledge"]).ok
    # In the corner's coordinates the seated blank rises from Z=-24 to Z=6.
    # Check that whole path plus the remaining 1 mm up to face contact.
    assert _probe(frame, seated_center_mm=[40, 25, 7], incoming_offset_mm=[0, 0, -31], already_in_place=["corner"]).ok


def test_checking_only_the_stop_needs_no_other_role_at_the_seat(frame):
    # The seat is 1 mm below this member. The incoming path still crosses its height.
    only = {"already_in_place": ["corner"]}
    hit = _probe(frame, **only)
    assert not hit.ok and hit.hint["checked_instances"] == [6]
    assert hit.location == pytest.approx((7, 7, 12)) and hit.value == pytest.approx(288)
    assert _probe(frame, size_mm=[66, 48, 8], seated_center_mm=[46, 25, 6], **only).ok
    assert _probe(frame, size_mm=[36, 48, 8], seated_center_mm=[30.5, 25, 6], incoming_offset_mm=[30, 0, 30], **only).ok


def test_obstruction_entirely_between_fifty_samples(frame):
    frame.meshes["corner.obj"] = trimesh.creation.box(bounds=[[0, 0, 0], [19, 19, 1.5]])
    assert not any(289.5 < d < 293 for d in range(0, 301, 6))
    hit = _probe(frame, size_mm=[78, 48, 2], seated_center_mm=[40, 25, 3], incoming_offset_mm=[0, 0, 300])
    assert not hit.ok and hit.value == pytest.approx(216)
    assert hit.hint["surface_interval_mm"] == [289.5, 293]
    assert hit.location == pytest.approx((7, 7, 11.75))


def test_volume_at_reported_pose_is_not_the_swept_intersection(frame):
    frame.meshes["corner.obj"] = trimesh.creation.box(bounds=[[0, 0, 0], [19, 19, 16]])
    hit = _probe(frame)
    assert hit.hint["surface_interval_mm"] == [5, 29]
    assert hit.hint["witness_travel_mm"] == 17
    assert hit.value == pytest.approx(12 * 12 * 8)  # Only half the stop height is covered at once.


@pytest.mark.parametrize("shift", [0, 1_000_000])
def test_sliding_face_touch_and_positive_interference(frame, shift):
    frame.sub = replace(
        frame.sub, instances=tuple(replace(inst, translate_mm=tuple(v + shift for v in inst.translate_mm)) for inst in frame.sub.instances)
    )

    def move(x):
        return _probe(frame, size_mm=[66, 48, 8], seated_center_mm=[x, shift + 25, shift + 6])

    x = shift + 46
    assert move(x).ok and move(x + 1 / 64).ok
    hit = move(x - 1 / 64)
    assert not hit.ok and hit.value == pytest.approx(0.375) and hit.limit == 0
    assert hit.location == pytest.approx((shift + 12.9921875, shift + 7, shift + 12), abs=1e-8)
    tiny = move(math.nextafter(x, -math.inf))
    assert not tiny.ok and tiny.hint["instance"] == 6 and tiny.value != 0


def _slide_past_bar(root, corner, shift, angles, center, *, seat=-2, travel=10, drift=(0, 0)):
    bar = trimesh.creation.box(bounds=[corner, np.add(corner, (12, 12, 4))])
    obstacle = Instance("bar.obj", (shift, 0, 0), angles)
    sub = Submission(root, (Part("bar.obj", role="bar"),), 0, (obstacle,))
    return _probe(
        Context(GLUED, sub, {"bar.obj": bar}),
        size_mm=[2, 2, 2], seated_center_mm=[*center, seat], incoming_offset_mm=[*drift, travel], already_in_place=["bar"],
    )


@pytest.mark.parametrize("angles", [(0, 0, 45), (180, 180, -135)])
def test_rotated_face_contact_at_x_plus_y_ten(tmp_path, angles):
    def slide(center_x):
        return _slide_past_bar(tmp_path, (0, 0, 0), 10, angles, (center_x, 3))

    assert slide(5).ok and slide(5 - 1 / 64).ok
    bite = slide(5 + 1 / 64)
    assert not bite.ok and bite.value == pytest.approx(1 / 4096)
    assert bite.hint["surface_interval_mm"] == [3, 9] and bite.hint["witness_travel_mm"] == 6
    assert slide(math.nextafter(5, -math.inf)).ok
    tiny = slide(math.nextafter(5, math.inf))
    assert not tiny.ok and tiny.hint["instance"] == 0


@pytest.mark.parametrize("angles", [(0, 0, 30), (180, 180, -150)])
def test_rotated_edge_contact_at_y_five(tmp_path, angles):
    def slide(center_y):
        return _slide_past_bar(tmp_path, (10, 0, 0), 0, angles, (9, center_y))

    assert slide(4).ok and slide(4 - 1 / 64).ok
    remote = slide(1)
    assert not remote.ok and "misses" in remote.message and remote.location is None
    bite = slide(4 + 1 / 64)
    assert not bite.ok and bite.value == pytest.approx(4 / (math.sqrt(3) * 64**2))
    assert bite.hint["surface_interval_mm"] == [3, 9] and bite.hint["witness_travel_mm"] == 6
    assert slide(math.nextafter(4, -math.inf)).ok
    tiny = slide(math.nextafter(4, math.inf))
    assert not tiny.ok and tiny.hint["instance"] == 0


@pytest.mark.parametrize("angles", [(0, 0, 30), (180, 180, -150)])
def test_rotated_face_contact_at_local_x_four(tmp_path, angles):
    """At (0, 8) the cube reaches local X = (√3 X + Y)/2 = 4 inside the face."""

    def slide(y):
        return _slide_past_bar(tmp_path, (4, 0, 0), 0, angles, (-1, y))

    assert slide(7).ok and slide(7 - 1 / 64).ok and slide(math.nextafter(7, -math.inf)).ok
    tiny = slide(math.nextafter(7, math.inf))
    assert not tiny.ok and tiny.hint["surface_interval_mm"] == [3, 9]
    bite = slide(7 + 1 / 64)
    assert not bite.ok and bite.value == pytest.approx(1 / (math.sqrt(3) * 64**2))


def test_diagonal_witness_on_the_rotated_face(tmp_path):
    # The cube clears the face when the remaining offset adds 1 to √3 X + Y.
    root = math.sqrt(3)
    hit = _slide_past_bar(tmp_path, (4, 0, 0), 0, (0, 0, 30), (-1, 6), drift=(1, root))
    length = math.hypot(1, root, 10)
    enter, leave = 0.3 * length, (1 - 1 / (2 * root)) * length
    assert not hit.ok and hit.hint["surface_interval_mm"] == pytest.approx([enter, leave])
    assert hit.hint["witness_travel_mm"] == pytest.approx((enter + leave) / 2)
    x, y, z = hit.location
    assert root * x + y == pytest.approx(8) and 0 < z < 4


@pytest.mark.parametrize("angles", [(0, 90, 0), (15, 90, 15), (17.25, -90, -17.25)])
@pytest.mark.parametrize("shift, contact, intrusion", [(0, 3, math.nextafter(3, math.inf)), (-16, 0, -(2**-124))])
def test_dependent_outer_turns_at_vertical_pitch(tmp_path, angles, shift, contact, intrusion):
    """The outer turns cancel. The bar occupies 4 ≤ Y ≤ 15 or, shifted, −12 ≤ Y ≤ −1."""
    bar = trimesh.creation.box(bounds=[[0, 4, 0], [13, 15, 5]])
    pose = Instance("bar.obj", (0, shift, 0), angles)
    sub = Submission(tmp_path, (Part("bar.obj", role="bar"),), 0, (pose,))
    ctx = Context(GLUED, sub, {"bar.obj": bar})
    sign = 1 if angles[1] == 90 else -1

    def slide(y):
        return _probe(
            ctx, size_mm=[2, 2, 2], seated_center_mm=[2 * sign, y, -16 * sign],
            incoming_offset_mm=[0, 0, 20 * sign], already_in_place=["bar"],
        )

    assert slide(contact).ok
    hit = slide(intrusion)
    assert not hit.ok and hit.hint["surface_interval_mm"] == [3, 18]
    bite = slide(contact + math.copysign(1 / 64, intrusion - contact))
    assert not bite.ok and bite.value == pytest.approx(1 / 16)


def test_vertical_pitch_keeps_a_one_step_difference_between_outer_turns(tmp_path):
    def slide(yaw):
        return _slide_past_bar(tmp_path, (0, 4, 0), 0, (15, 90, yaw), (2, 3), seat=-16, travel=20)

    assert slide(math.nextafter(15, math.inf)).ok
    hit = slide(math.nextafter(15, -math.inf))
    assert not hit.ok and hit.hint["instance"] == 0


@pytest.mark.parametrize(
    "yaw, left, shift, center, blocked_above",
    [(45, 0, 10, (5, 3), True), (30, 10, 0, (9, 4), False), (30, -8, 0, (-7, -5), True), (30, 4, 0, (-1, 7), True)],
)
def test_adjacent_angles_do_not_snap_to_contact(tmp_path, yaw, left, shift, center, blocked_above):
    for direction, blocked in [(math.inf, blocked_above), (-math.inf, not blocked_above)]:
        angle = math.nextafter(yaw, direction)
        result = _slide_past_bar(tmp_path, (left, 0, 0), shift, (0, 0, angle), center)
        assert result.ok == (not blocked)
        if blocked:
            assert result.hint["instance"] == 0


@pytest.mark.parametrize(
    "yaw, left, shift, edge, center_y",
    [(45, 20, 0, 4 * math.sqrt(2), 23), (30, -8, 6, -4 * math.sqrt(3), 6)],
)
def test_first_representable_position_inside_a_rotated_edge(tmp_path, yaw, left, shift, edge, center_y):
    """The minimum X is 4√2 or −4√3. Both round up, just inside the solid."""

    def slide(center_x):
        return _slide_past_bar(tmp_path, (left, 0, 0), shift, (0, 0, yaw), (center_x, center_y))

    assert slide(math.nextafter(edge - 1, -math.inf)).ok
    hit = slide(edge - 1)
    assert not hit.ok and hit.hint["instance"] == 0


@pytest.mark.parametrize(
    "angle,corner,center_y,minimum_x",
    [(45, (0, -8, 0), -6, -4), (45, (0, 8, 0), 6, 4), (30, (-2, 0, 4), -2, 0), (30, (2, 0, -4), 2, 0), (15, (0, 0, 8), -2, 2)],
)
def test_contact_after_two_turns(tmp_path, angle, corner, center_y, minimum_x):
    """At 45° X = u/√2 + (v + w)/2. At 30° X = (√3 (2u + w) + v)/4. At 15° the corner has X = w/4."""

    def slide(center_x):
        return _slide_past_bar(tmp_path, corner, 0, (angle, angle, 0), (center_x, center_y), seat=-20, travel=40)

    touching = minimum_x - 1
    assert slide(touching).ok
    bite = slide(math.nextafter(touching, math.inf))
    assert not bite.ok and bite.hint["instance"] == 0


def test_tiny_rotation_is_resolved_or_reported(tmp_path):
    def slide(yaw):
        return _slide_past_bar(tmp_path, (0, 0, 0), 0, (0, 0, yaw), (0, -1))

    assert slide(0).ok and slide(1e-16).ok
    bite = slide(-1e-16)
    assert not bite.ok and bite.hint["instance"] == 0
    unresolved = slide(1e-20)
    assert not unresolved.ok and "rotation is too small" in unresolved.message and unresolved.location is None


def test_every_instance_and_file_with_the_selected_role_is_checked(frame):
    params = dict(size_mm=[65, 48, 8], seated_center_mm=[46.5, 25, 6])
    assert _probe(frame, **params).ok
    second = Instance("corner.obj", (86, -6, 11), (0, 0, 90))
    original = frame.sub
    frame.sub = replace(
        original, parts=(*original.parts[:-1], replace(original.parts[-1], quantity=2)), instances=(*original.instances, second)
    )
    hit = _probe(frame, **params)
    assert not hit.ok and hit.hint["instance"] == 7 and hit.hint["role"] == "corner"
    assert hit.location == pytest.approx((73, 7, 12))
    assert [f.hint["instance"] for f in run_probes(frame)] == [6, 7]
    frame.meshes["other.obj"] = frame.meshes["corner.obj"]
    frame.sub = replace(
        original,
        parts=(*original.parts, Part("other.obj", role="corner")),
        instances=(*original.instances, replace(second, file="other.obj")),
    )
    assert _probe(frame, **params).part == "other.obj"


def test_diagonal_is_not_its_bounding_box_and_grazing_is_clear(frame):
    def path(x, dx):
        return _probe(frame, size_mm=[36, 48, 8], seated_center_mm=[x, 25, 6], incoming_offset_mm=[dx, 0, 30])

    assert path(30.5, 0).value == pytest.approx(12)
    assert path(30.5, 30).ok
    # At 1 mm remaining, the lower X edge meets X=13 just as the top drops to Z=11.
    assert path(30, 30).ok
    assert not path(30 - 1e-8, 30).ok


def test_only_one_point_in_common_at_one_instant(frame):
    def approach(d):
        return _probe(frame, size_mm=[36, 22, 8], seated_center_mm=[30 - d, 23 - d, 6], incoming_offset_mm=[30, 30, 30])

    # At 1 mm remaining on each axis the upper corner touches (13, 13, 11).
    assert approach(0).ok and approach(-1e-6).ok
    hit = approach(1e-6)
    assert not hit.ok and hit.location == pytest.approx((13, 13, 11), abs=1e-6)


def test_whole_frame_turned_and_moved(frame):
    def turn(pose):
        x, y, z = pose.translate_mm
        rx, ry, rz = pose.rotate_deg
        return replace(pose, translate_mm=(100 - y, 50 + x, 40 + z), rotate_deg=(rx, ry, rz + 90))

    frame.sub = replace(frame.sub, instances=tuple(map(turn, frame.sub.instances)))
    params = dict(size_mm=[48, 78, 8], seated_center_mm=[75, 90, 46])
    hit = _probe(frame, **params)
    assert not hit.ok and hit.location == pytest.approx((93, 57, 52))
    assert _probe(frame, **params, already_in_place=["rail", "jamb", "ledge"]).ok


def test_actual_concave_solid_and_seated_interference(tmp_path):
    outer = trimesh.creation.box([40, 40, 12])
    opening = trimesh.creation.box([30, 30, 20])
    ring = outer.difference(opening, engine="manifold")
    sub = Submission(tmp_path, (Part("ring.stl", role="rim"),), 0, (Instance("ring.stl", rotate_deg=(0, 0, 30)),))
    ctx = Context(GLUED, sub, {"ring.stl": ring})
    assert _probe(ctx, size_mm=[20, 20, 4], seated_center_mm=[0, 0, 0], already_in_place=["rim"]).ok
    hit = _probe(ctx, size_mm=[20, 20, 4], seated_center_mm=[4, 0, 0], already_in_place=["rim"])
    assert not hit.ok and hit.part == "ring.stl" and 0 < hit.hint["witness_travel_mm"] < 30
    # The center of the interference bounds is in the empty hole.
    hit = _probe(ctx, size_mm=[28, 28, 4], seated_center_mm=[0, 0, 0], already_in_place=["rim"])
    local = trimesh.transformations.rotation_matrix(-np.pi / 6, [0, 0, 1])[:3, :3] @ hit.location
    assert 15 - 1e-8 <= max(abs(local[:2])) <= 20 + 1e-8


@pytest.mark.parametrize("depth", [1, 1e-9])
def test_seated_overlap_at_both_ledges(frame, depth):
    assert _probe(frame, seated_center_mm=[40, 25, 6], already_in_place=["rail", "jamb", "ledge"]).ok
    params = {**PATH.params, "seated_center_mm": [40, 25, 6 - depth], "already_in_place": ["rail", "jamb", "ledge"]}
    frame.brief = replace(GLUED, probes=(replace(PATH, params=params),))
    hits = run_probes(frame)
    assert [hit.hint["instance"] for hit in hits] == [4, 5]
    assert all(not hit.ok and "seat" in hit.fix for hit in hits)
    if depth == 1:
        # At 29.5 mm of travel each ledge penetrates by 0.5 mm. The peak at the seat is twice as large.
        assert all(hit.hint["witness_travel_mm"] == 29.5 and hit.value == pytest.approx(156) for hit in hits)


def test_start_must_be_wholly_outside_and_seat_in_assembly_coordinates(frame):
    for dz in (0.5, 8):
        hit = _probe(frame, incoming_offset_mm=[0, 0, dz])
        assert not hit.ok and "outside" in hit.message and hit.fix
    wrong = _probe(frame, seated_center_mm=[1000, 25, 6])
    assert not wrong.ok and "seat" in wrong.message


@pytest.mark.parametrize(
    "field,value",
    [
        ("size_mm", [78, 48, 0]),
        ("size_mm", [-1, 48, 8]),
        ("size_mm", [78, 48, True]),
        ("seated_center_mm", [40, 25]),
        ("seated_center_mm", [40, 25, math.nan]),
        ("incoming_offset_mm", [0, 0, 0]),
        ("incoming_offset_mm", [0, "0", 30]),
        ("incoming_offset_mm", [0, 0, 10**400]),
        ("incoming_offset_mm", [0, 0, math.inf]),
        ("already_in_place", []),
        ("already_in_place", "corner"),
        ("already_in_place", [" "]),
        ("already_in_place", ["corner", "corner"]),
        ("already_in_place", ["corner", "rail "]),
        ("already_in_place", ["corner", []]),
        ("role", "rail"),
        ("steps", 50),
        ("rotate_deg", [0, 0, 90]),
        ("max_overlap_mm3", 0.5),
        ("min_clearance_mm", 1),
    ],
)
def test_invalid_probe_fields_are_brief_errors(tmp_path, field, value):
    params = {**PATH.params, field: value}
    probe = Probe("insertion_path", params.pop("role", None), params)
    with pytest.raises(SpecError, match=field):
        validate_probe(probe, "probes[0]")
    brief = {"title": "Frame", "request": "Lower", "archetype": "structural", "probes": [{"type": probe.type, **PATH.params, field: value}]}
    path = tmp_path / "brief.json"
    path.write_text(json.dumps(brief), encoding="utf-8")
    with pytest.raises(SpecError, match=field):
        load_brief(path)


@pytest.mark.parametrize("field", list(PATH.params))
def test_every_field_is_required(field):
    with pytest.raises(SpecError, match=field):
        validate_probe(replace(PATH, params={k: v for k, v in PATH.params.items() if k != field}), "probes[0]")


def test_duplicate_json_cannot_remove_a_selected_role(tmp_path):
    brief = tmp_path / "brief.json"
    probe = json.dumps({"type": PATH.type, **PATH.params})
    brief.write_text('{"title":"Frame","request":"Lower","archetype":"structural","probes":[' + probe + '],"probes":[]}')
    with pytest.raises(SpecError, match="duplicate.*probes"):
        load_brief(brief)


def test_unknown_roles_and_incomplete_or_bad_members_fail_closed(frame):
    for missing in ("missing", "corner.obj"):
        hit = _probe(frame, already_in_place=["rail", "jamb", "ledge", missing])
        assert not hit.ok and missing in hit.message
    original = frame.sub
    for instances in (
        (),
        original.instances[1:],
        (*original.instances, original.instances[0]),
        (*original.instances, Instance("absent.obj")),
        (original.instances[1], *original.instances[1:]),
        (replace(original.instances[1], rotate_deg=(180, 180, 180)), *original.instances[1:]),
    ):
        hit = _probe(replace(frame, sub=replace(original, instances=instances)), already_in_place=["rail", "jamb", "ledge"])
        assert not hit.ok and hit.fix and hit.location is None
    # The in-path corner belongs to a later step. Every selected member still has to be usable.
    frame.meshes["rail.obj"].invert()
    hit = _probe(frame, already_in_place=["rail", "jamb", "ledge"])
    assert not hit.ok and "rail" in hit.message and "solid" in hit.message
    del frame.meshes["rail.obj"]
    hit = _probe(frame, already_in_place=["rail", "jamb", "ledge"])
    assert not hit.ok and "rail" in hit.message and "load" in hit.message


def test_work_limit_counts_copies_before_placing_them(frame, monkeypatch):
    monkeypatch.setattr("printlint.probes.MAX_MESH_FACES", 6 * 12 - 1)
    finding = _probe(frame, already_in_place=["rail", "jamb", "ledge"])
    assert not finding.ok and "limit" in finding.message


@pytest.mark.parametrize("bad", [None, "", 5, ["corner"]])
def test_member_roles_must_be_named(tmp_path, bad):
    manifest = json.loads((FRAME / "submission.json").read_text())
    if bad is None:
        del manifest["parts"][-1]["role"]
    else:
        manifest["parts"][-1]["role"] = bad
    (tmp_path / "submission.json").write_text(json.dumps(manifest))
    with pytest.raises(SpecError, match="role"):
        load_submission(tmp_path, require_assembly=True)


def test_missing_all_meshes_still_reports_failed_insertion(tmp_path):
    shutil.copy(FRAME / "submission.json", tmp_path)
    assert check(tmp_path, GLUED).by_check["insertion_path"] is False


@pytest.mark.parametrize("field", ["quantity", "bodies"])
def test_unrepresentable_member_counts_are_rejected_before_geometry(tmp_path, field):
    manifest = json.loads((FRAME / "submission.json").read_text())
    manifest["parts"][-1][field] = 10**400
    (tmp_path / "submission.json").write_text(json.dumps(manifest))
    with pytest.raises(SpecError, match=field):
        load_submission(tmp_path, require_assembly=True)


@pytest.mark.parametrize(
    "bad",
    [
        '"translate_mm": [9, 0, 0], "translate_mm": [0, 0, 0]',
        '"translation_mm": [0, 0, 0]',
        '"role": "corner"',
        '"rotate_deg": [0, 0, true]',
        '"translate_mm": [0, 0, ' + str(10**400) + "]",
    ],
)
def test_ambiguous_or_invalid_pose_is_not_silently_ignored(tmp_path, bad):
    shutil.copytree(FRAME, tmp_path, dirs_exist_ok=True)
    p = tmp_path / "submission.json"
    p.write_text(p.read_text().replace('"translate_mm": [-6, -6, 11]', bad))
    report = check(tmp_path, GLUED)
    assert not report.passed and "M000" in report.by_check


@pytest.mark.parametrize(
    "field,value",
    [
        ("size_mm", [1e-320, 48, 8]),
        ("size_mm", [1e308, 48, 8]),
        ("seated_center_mm", [1e308, 25, 6]),
        ("incoming_offset_mm", [1e308, 0, 1e308]),
    ],
)
def test_numerically_unusable_paths_are_not_clear(frame, field, value):
    with pytest.raises(SpecError, match=field):
        _probe(frame, **{field: value})
