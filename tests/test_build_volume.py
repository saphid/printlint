"""Single-mesh containment in explicit machine coordinates."""

import hashlib
import json
import math

import numpy as np
import pytest
import trimesh

from printlint.design import Box, generate
from printlint.geometry import face_cap, load_mesh_strict
from printlint.geometry.build_volume import BuildVolume

DISK = {"disk": {"center_mm": [0, 0], "radius_mm": 100}}
SQUARE = {"rectangle_mm": [[-100, -100], [100, 100]]}
HEADER = {"version": 1, "units": "mm", "xy_inset_mm": 0, "height_mm": 200}


def volume(shape=DISK, **overrides):
    return BuildVolume(json.dumps({**HEADER, **shape, **overrides}))


def box(x, y, z=4, *, corner=None):
    mesh = trimesh.creation.box(extents=(x, y, z))
    return mesh.apply_translation(np.array(corner if corner is not None else (-x / 2, -y / 2, 0)) - mesh.bounds[0])


def ring(count, radius):
    return [[radius * math.cos(a), radius * math.sin(a)] for a in np.arange(count) * (2 * math.pi / count)]


def witness(bed, mesh, mode="yaw"):
    before = mesh.vertices.copy()
    result = bed.place(mesh, mode=mode)
    assert result.status == "fits", result
    assert result == bed.place(mesh, mode=mode)
    t = result.transform
    assert t is not None
    placed = t.apply(mesh.vertices)
    np.testing.assert_array_equal(mesh.vertices, before)
    np.testing.assert_array_equal(placed[:, 2], before[:, 2])
    assert np.abs(placed).max() <= 1_000_000
    replay = mesh.copy()
    replay.vertices = placed
    assert bed.place(replay, mode="fixed").status == "fits"
    assert placed[:, 2].min() >= 0 and placed[:, 2].max() <= bed.height_mm
    if mode == "fixed":
        np.testing.assert_array_equal(placed, before)
    if mode != "yaw":
        assert t.yaw_deg == 0
    spec = json.loads(bed.to_json())
    xy = placed[:, :2]
    if "disk" in spec:
        disk = spec["disk"]
        assert np.linalg.norm(xy - disk["center_mm"], axis=1).max() <= disk["radius_mm"] - bed.xy_inset_mm
    else:
        polygon = np.asarray(spec["polygon_mm"])
        for p, q in zip(polygon, np.roll(polygon, -1, axis=0), strict=True):
            dx, dy = q - p
            assert ((xy - p) @ [-dy, dx]).min() >= bed.xy_inset_mm * math.hypot(dx, dy)
    return t


def impossible(bed, mesh, mode="yaw"):
    result = bed.place(mesh, mode=mode)
    assert result.status == "impossible", result
    assert result.reason and result.transform is None


def test_normalized_definition_is_self_contained_and_stable():
    corners = [[3, 228], [228, 228], [228, 3], [3, 3]]
    bed = volume({"rectangle_mm": [[3, 3], [228, 228]]})
    assert bed == volume({"polygon_mm": corners}, xy_inset_mm=-0.0)
    assert bed == volume({"polygon_mm": corners[1:] + corners[:1]}, height_mm=200.0)
    saved = bed.to_json().encode()
    assert BuildVolume(saved) == bed
    assert bed.sha256 == hashlib.sha256(saved).hexdigest()
    assert bed.sha256 != volume({"polygon_mm": corners}, xy_inset_mm=1).sha256
    assert volume() == BuildVolume(volume().to_json())
    assert volume().sha256 != volume({"disk": {"center_mm": [-1, 0], "radius_mm": 100}}).sha256


@pytest.mark.parametrize("raw", [
    b"\xff", "{}", "[]", "null", "[" * 5000 + "]" * 5000,
    " " * 16384 + json.dumps(HEADER | DISK),
    json.dumps(HEADER | DISK).replace('"mm"', '"mm","units":"mm"'),
    json.dumps(HEADER | DISK).replace('"radius_mm": 100', '"radius_mm": 100,"radius_mm": 101'),
    json.dumps(HEADER | DISK).replace('"radius_mm": 100', '"radius_mm": 99.99999999999999999999'),
    json.dumps(HEADER | DISK).replace('"xy_inset_mm": 0', '"xy_inset_mm": -1e-999'),
    *[json.dumps({k: v for k, v in (HEADER | DISK).items() if k != key}) for key in HEADER],
])
def test_rejects_missing_duplicate_malformed_or_oversize_json(raw):
    with pytest.raises(ValueError):
        BuildVolume(raw)


@pytest.mark.parametrize("changes", [
    {"version": True}, {"version": 1.0}, {"units": "cm"}, {"height_mm": True},
    {"height_mm": "200"}, {"height_mm": 0}, {"height_mm": 10**300}, {"height_mm": math.inf},
    {"xy_inset_mm": -1}, {"xy_inset_mm": 100}, {"xy_inset_mm": math.nan},
    {"disk": None}, {"disk": {"radius_mm": 1}}, {"disk": {"center_mm": [0, False], "radius_mm": 1}},
    {"disk": {"center_mm": [0, 1, 2], "radius_mm": 1}}, {"disk": {"center_mm": [0, 0], "radius_mm": -1}},
    {"disk": {**DISK["disk"], "holes": []}}, {"printer": "generic"}, {"origin_mm": [0, 0]},
    {"bed_exclude_area": [[0, 0], [0, 1], [1, 1]]}, SQUARE,
])
def test_rejects_unsupported_or_ambiguous_data(changes):
    with pytest.raises(ValueError):
        volume(**changes)


@pytest.mark.parametrize("points", [
    [], [[0, 0], [1, 1]], [[0, 0], [1, 0], [2, 0]], [[0, 0], [1, 0], [1, 1], [0, 0]],
    [[0, 0], [2, 0], [1, 1], [2, 2], [0, 2]], [[0, 0], [1, 1], [1, 0], [0, 1]],
    [[0, 0], [0, math.nan], [2, 2]], [[0, 0], [0, 1], [2, 2, 3]],
    [ring(5, 1)[i] for i in (0, 2, 4, 1, 3)], ring(257, 1),
])
def test_requires_strictly_convex_boundary_order(points):
    with pytest.raises(ValueError):
        volume({"polygon_mm": points})


def test_rejects_bad_corners_and_collapsed_insets():
    with pytest.raises(ValueError):
        volume({"rectangle_mm": [[1, 1], [0, 2]]})
    with pytest.raises(ValueError):
        volume(SQUARE, xy_inset_mm=100)
    with pytest.raises(ValueError):
        volume({"polygon_mm": [[0, 0], [4, 0], [0, 3]]}, xy_inset_mm=1)


@pytest.mark.parametrize("shape", [DISK, {"polygon_mm": ring(72, 100)}])
def test_actual_projection_at_all_heights(shape):
    bed = volume(shape)
    witness(bed, box(140, 140), "fixed")
    impossible(bed, box(150, 150))
    diamond = trimesh.creation.cylinder(radius=95, height=4, sections=4).apply_translation([0, 0, 2])
    witness(bed, diamond, "fixed")
    flange = box(150, 150, 0.08, corner=(-75, -75, 10.11))
    impossible(bed, trimesh.util.concatenate([box(80, 80, 20), flange]))

    triangle = trimesh.creation.extrude_triangulation(
        np.array([[0, 0], [180, 0], [30, 100]]), np.array([[0, 1, 2]]), height=4
    )
    impossible(bed, triangle.copy().apply_translation([-90, -50, 0]), "fixed")
    witness(bed, triangle, "translate")


def test_disk_is_not_an_inscribed_polygon():
    part = trimesh.creation.cylinder(radius=99.96, sections=144, height=4).apply_translation([0, 0, 2])
    witness(volume(), part)
    polygon = volume({"polygon_mm": ring(72, 100)})
    impossible(polygon, part)
    assert "width" in polygon.place(part, mode="yaw").reason
    witness(volume(xy_inset_mm=1), box(140, 140))
    impossible(volume(xy_inset_mm=1.01), box(140, 140))


def test_machine_space_inset_and_sloping_edge():
    bed = volume({"rectangle_mm": [[3, 3], [228, 228]]})
    mesh = box(20, 20, corner=(0, 0, 0))
    impossible(bed, mesh, "fixed")
    witness(bed, mesh, "translate")
    for offset in (3, 208):
        witness(bed, box(20, 20, corner=(offset, offset, 0)), "fixed")
    inset = volume({"rectangle_mm": [[3, 3], [228, 228]]}, xy_inset_mm=2)
    impossible(inset, box(20, 20, corner=(3, 3, 0)), "fixed")
    witness(inset, box(20, 20, corner=(5, 5, 0)), "fixed")
    witness(volume(SQUARE), box(20, 20, corner=(-90, -88, 0)), "fixed")
    trapezoid = volume({"polygon_mm": [[0, 0], [20, 0], [20, 25], [0, 21]]})
    corner = box(1, 1, corner=(1, 22, 0))
    impossible(trapezoid, corner, "fixed")
    witness(trapezoid, corner, "translate")


def test_perpendicular_inset_on_sloped_edge():
    # The hypotenuse is 3x + 4y = 120. A 1 mm inset moves it to 115.
    bed = volume({"polygon_mm": [[0, 0], [40, 0], [0, 30]]}, xy_inset_mm=1)
    touch = box(1, 1, corner=(24, 9, 0))
    witness(bed, touch, "fixed")
    touch.vertices[touch.vertices[:, 0] == 25, 0] = math.nextafter(25, math.inf)
    impossible(bed, touch, "fixed")


@pytest.mark.parametrize("side", [135, 128])
def test_fitted_box_parts_are_independent(tmp_path, side):
    path = tmp_path / "parts"
    generate(Box((side, side, 25), printer="generic", wall_mm=2, clearance_mm=0.30), path)
    body = load_mesh_strict(path / "body.stl")
    lid = load_mesh_strict(path / "lid.stl")
    assert body.extents == pytest.approx([side + 4, side + 4, 27])
    assert lid.extents == pytest.approx([side + 8.6, side + 8.6, 10])
    for bed in (volume(), volume({"polygon_mm": ring(72, 100)})):
        witness(bed, body)
        if side == 135:
            impossible(bed, lid)
        else:
            witness(bed, lid)


@pytest.mark.parametrize(("shape", "dims", "angle"), [
    (SQUARE, (240, 40), 45), ({"rectangle_mm": [[0, 0], [150, 220]]}, (210, 140), 90),
])
def test_yaw_includes_oblique_and_quarter_turns(shape, dims, angle):
    bed, mesh = volume(shape), box(*dims)
    impossible(bed, mesh, "translate")
    assert witness(bed, mesh).yaw_deg == angle


def test_missed_angle_is_not_a_proof():
    mesh = box(180, 80)
    mesh.apply_transform(trimesh.transformations.rotation_matrix(math.radians(2.5), [0, 0, 1]))
    bed = volume({"rectangle_mm": [[-90.01, -40.01], [90.01, 40.01]]})
    result = bed.place(mesh, mode="yaw")
    assert result.status == "inconclusive" and result.reason and result.transform is None


@pytest.mark.parametrize("mode", ["fixed", "translate", "yaw"])
def test_no_implicit_z_translation_or_z_inset(mode):
    bed = volume(xy_inset_mm=2)
    witness(bed, box(50, 50, 200), mode)
    for bottom, top in [(0, 200.25), (1, 201), (-1, 199), (0, math.nextafter(200, math.inf))]:
        impossible(bed, box(50, 50, top - bottom, corner=(0, 0, bottom)), mode)


def test_exact_contacts_and_single_float_overruns():
    for shape in [DISK, SQUARE]:
        bed = volume(shape)
        mesh = box(120, 160) if shape == DISK else box(200, 200)
        witness(bed, mesh, "fixed")
        impossible(volume(shape, xy_inset_mm=1e-30), mesh, "fixed")
        impossible(volume(shape, xy_inset_mm=1e-30), mesh)
        mesh.vertices[:, 0] = np.nextafter(mesh.vertices[:, 0], np.copysign(math.inf, mesh.vertices[:, 0]))
        impossible(bed, mesh, "fixed")
        impossible(bed, mesh)


def test_large_offset_cannot_hide_an_overrun_in_rounded_translation():
    bed = volume({"rectangle_mm": [[999800, 0], [1000000, 200]]})
    mesh = box(200, 200)
    witness(bed, mesh, "translate")
    mesh.vertices[0, 0] = math.nextafter(-100, -math.inf)
    impossible(bed, mesh, "translate")


def test_disk_center_is_explicit_in_machine_coordinates():
    bed = volume({"disk": {"center_mm": [-300, 450], "radius_mm": 100}})
    mesh = box(120, 160)
    impossible(bed, mesh, "fixed")
    assert witness(bed, mesh, "translate").translation_mm == (-300, 450)
    witness(bed, mesh.copy().apply_translation([-300, 450, 0]), "fixed")


@pytest.mark.parametrize("mode", ["translate", "yaw"])
@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize("sign", [-1, 1])
def test_disk_placement_respects_coordinate_limit(mode, axis, sign):
    mesh = box(140, 140)
    boundary = 1_000_000 - 70
    control = mesh.copy()
    control.vertices[:, axis] += sign * boundary
    for offset in (math.nextafter(boundary, 0), boundary, math.nextafter(boundary, math.inf), boundary + 1):
        center = [0.0, 0.0]
        center[axis] = sign * offset
        bed = volume({"disk": {"center_mm": center, "radius_mm": 100}})
        witness(bed, control, "fixed")
        result = bed.place(mesh, mode=mode)
        if result.status == "inconclusive":
            assert offset > boundary and result.transform is None
        else:
            witness(bed, mesh, mode)


def test_tiny_offset_part_still_needs_a_finite_witness():
    mesh = trimesh.Trimesh(vertices=[[101, 0, 1], [101, 1e-30, 2], [101, 2e-30, 1]], faces=[[0, 1, 2]], process=False)
    transform = witness(volume(), mesh, "translate")
    assert np.isfinite(transform.translation_mm).all()


def test_large_hulls_keep_extremes_and_full_faces_can_touch():
    mesh = trimesh.creation.cylinder(radius=80, sections=1024, height=4).apply_translation([300, 0, 2])
    mesh.vertices[mesh.vertices[:, 0].argmax(), 0] = 1000
    impossible(volume(), mesh)
    boundary = box(200, 200)
    for _ in range(5):
        boundary = boundary.subdivide()
    witness(volume(SQUARE), boundary, "fixed")


def test_acute_triangle_requires_more_than_a_diameter_check():
    # Each pair fits within the diameter, but their circumradius exceeds 100.
    triangle = trimesh.creation.extrude_triangulation(
        np.array([[0, 0], [190, 0], [95, 164]]), np.array([[0, 1, 2]]), height=4
    )
    impossible(volume(), triangle)


def test_invalid_mesh_mode_and_work_cap():
    bed = volume()
    with pytest.raises(ValueError):
        bed.place(box(1, 1), mode="auto")
    with face_cap(11), pytest.raises(ValueError):
        bed.place(box(1, 1), mode="fixed")
    with pytest.raises(ValueError):
        bed.place(trimesh.Trimesh(), mode="fixed")
    with pytest.raises(ValueError):
        bed.place(trimesh.Trimesh(vertices=[[150, 0, 1]], faces=[[0, 0, 0]], process=False), mode="translate")
    mesh = box(20, 20)
    mesh.faces[0, 0] = len(mesh.vertices)
    with pytest.raises(ValueError):
        bed.place(mesh, mode="fixed")
    with face_cap(1), pytest.raises(ValueError):
        bed.place(trimesh.Trimesh(vertices=np.zeros((4, 3)), faces=[[0, 1, 2]], process=False), mode="fixed")
    mesh = box(20, 20)
    mesh.vertices[0, 2] = np.nan
    with pytest.raises(ValueError):
        bed.place(mesh, mode="yaw")


def test_witness_replay_checks_shape_finiteness_and_cap_before_copying():
    mesh = box(20, 20)
    transform = witness(volume(), mesh, "fixed")
    for values in (np.empty(0), np.zeros(3), np.zeros((3, 2)), np.array([[0, 0, math.inf]]), np.array([["0", "0", "0"]])):
        with pytest.raises(ValueError):
            transform.apply(values)
    with face_cap(1), pytest.raises(ValueError):
        transform.apply(mesh.vertices)
