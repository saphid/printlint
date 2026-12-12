"""A cavity needs one clear rectangle all the way from floor to rim."""

from pathlib import Path

import numpy as np
import pytest
import trimesh

from printlint.geometry import load_mesh_strict
from printlint.probes import run_probes
from printlint.rules import Context
from printlint.spec import Brief, Part, Probe, Submission


def _probe(mesh, size=(80, 50, 25), **params):
    probe = Probe("cavity", None, {"min_size_mm": size, **params})
    brief = Brief("Tray", "Measure the inside", "hybrid", probes=(probe,))
    sub = Submission(Path("."), (Part("tray.stl"),), 0)
    finding, = run_probes(Context(brief, sub, {"tray.stl": mesh}))
    return finding


def _box(lo, hi):
    return trimesh.creation.box(bounds=[lo, hi])


def _tray(wall=2, *, raise_floor=0):
    rim = 25 + wall
    outside = _box([-40 - wall, -25 - wall, 0], [40 + wall, 25 + wall, rim])
    pocket = _box([-40, -25, wall + raise_floor], [40, 25, rim + 1])
    return outside.difference(pocket, engine="manifold")


@pytest.mark.parametrize("wall", [1.21, 1.51, 1.65, 1.7, 2.0])
def test_actual_stl_floor_to_rim(tmp_path, wall):
    path = tmp_path / "tray.stl"
    _tray(wall).export(path)
    mesh = load_mesh_strict(path)
    for yaw, shift in [(0, 0), (31, 1_000_000)]:
        mesh.apply_transform(trimesh.transformations.rotation_matrix(np.radians(yaw), [0, 0, 1]))
        mesh.apply_translation([shift, -shift, -shift])
        _, floor, rim = np.unique(mesh.vertices[:, 2])
        result = _probe(mesh)
        assert result.ok and result.limit == 25
        assert result.value == rim - floor
        assert f"Z {floor} to {rim} mm" in result.message
        stricter = _probe(mesh, (50, 80, 25.20))
        assert not stricter.ok and stricter.limit == 25.20
        assert stricter.value == result.value
        if wall == 1.21:
            # The binary STL is just short of 25, even if the display rounds up.
            assert not _probe(mesh, tol_mm=0).ok
            assert _probe(mesh, (80, 50, 25.20), tol_mm=0.21).ok
        if wall == 2:
            assert _probe(mesh, (80, 50, 25.15)).ok
            assert not _probe(mesh, (80, 50, 25.1501)).ok
            assert _probe(mesh, tol_mm=0).ok
            assert not _probe(mesh, (80, 50, 25.001), tol_mm=0).ok
            assert not _probe(mesh, (80.000001, 50, 25), tol_mm=0).ok


def test_cavity_contact_and_explicit_tolerance():
    tray = _tray()
    assert _probe(tray, tol_mm=0).ok
    for axis in range(3):
        size = [80, 50, 25]
        size[axis] += 0.125
        assert not _probe(tray, size, tol_mm=0).ok
        assert not _probe(tray, size, tol_mm=0.1249).ok
        assert _probe(tray, size, tol_mm=0.125).ok


def test_display_does_not_round_a_short_depth_up_to_the_limit():
    body = _tray()
    body.vertices[body.vertices[:, 2] == 2, 2] += 1e-9
    result = _probe(body, tol_mm=0)
    assert not result.ok and result.value == 27 - (2 + 1e-9)
    assert str(result.value) in result.message


@pytest.mark.parametrize("rise", [0.25, 23])
def test_raised_floor_and_shallow_dimple(rise):
    tray = _tray(raise_floor=rise)
    result = _probe(tray)
    assert not result.ok and result.value == 25 - rise
    assert _probe(tray, (80, 50, 25 - rise), tol_mm=0).ok


@pytest.mark.parametrize(("end", "low", "high"), [(42, 14.38, 14.40), (-30, 14.38, 14.40), (-30, 12.31, 12.36)])
def test_thin_divider_between_levels(end, low, high):
    # A shelf across the whole bay, or just 10 mm in from one wall.
    shelf = _box([-42, -25, low], [end, 25, high])
    tray = _tray().union(shelf, engine="manifold")
    assert not _probe(tray).ok
    assert _probe(tray, (70, 50, 25), tol_mm=0).ok is (end == -30)
    assert _probe(tray, (80, 50, 12), tol_mm=0).ok
    tray.apply_transform(trimesh.transformations.rotation_matrix(0.53, [0, 0, 1]))
    assert not _probe(tray).ok
    assert _probe(tray, (70, 50, 25)).ok is (end == -30)


def test_sealed_void_is_not_an_open_pocket():
    outside = _box([-42, -27, 0], [42, 27, 28])
    for bottom, top in [(2, 27), (-1, 25), (3, 29)]:
        cut = _box([-40, -25, bottom], [40, 25, top])
        body = outside.difference(cut, engine="manifold")
        result = _probe(body, tol_mm=0)
        assert result.ok is (bottom < 0 or top > 28)
        assert result.value == (25 if result.ok else None)


def test_air_between_disconnected_openings_does_not_count():
    ring = _box([-42, -27, 0], [42, 27, 13]).difference(_box([-40, -25, -1], [40, 25, 14]), engine="manifold")
    mesh = trimesh.util.concatenate([ring, ring.copy().apply_translation([0, 0, 13.01])])
    assert not _probe(mesh).ok
    assert _probe(mesh, (80, 50, 13), tol_mm=0).ok


@pytest.mark.parametrize(("offset", "common"), [(4, 74), (1, 80)])
def test_two_82_mm_openings_only_count_their_overlap(offset, common):
    outside = _box([-47, -27, 0], [47, 27, 27])
    lower = _box([-41 - offset, -25, 2], [41 - offset, 25, 13])
    upper = _box([-41 + offset, -25, 13], [41 + offset, 25, 28])
    tray = outside.difference([lower, upper], engine="manifold")
    assert _probe(tray).ok is (common == 80)
    assert _probe(tray, (common, 50, 25), tol_mm=0).ok


def test_offset_openings_need_a_common_rectangle():
    outside = _box([-50, -27, 0], [50, 27, 27])
    # Each adjacent pair shares 76 mm but only 72 mm spans all three.
    cuts = [_box([x - 40, -25, lo], [x + 40, 25, hi]) for x, lo, hi in [(-4, 2, 10), (0, 10, 19), (4, 19, 28)]]
    tray = outside.difference(cuts, engine="manifold")
    assert not _probe(tray, (76, 50, 25)).ok
    assert _probe(tray, (72, 50, 25), tol_mm=0).ok


def test_edge_contact_in_another_opening_does_not_hide_a_clear_bay():
    outside = _box([-60, -27, 0], [60, 27, 27])
    # The left bay stays clear. On the right, the intersection of all three
    # openings is just the line x = 20.
    cuts = [_box([-55, -25, 2], [-25, 25, 28])]
    cuts.extend(_box([x, -25, lo], [x + 20, 25, hi]) for x, lo, hi in [(0, 2, 10), (10, 10, 19), (20, 19, 28)])
    tray = outside.difference(cuts, engine="manifold")
    assert _probe(tray, (30, 50, 25), tol_mm=0).ok
    assert not _probe(tray, (31, 50, 25)).ok


def test_exterior_gap_between_separate_walls_is_not_a_pocket():
    walls = [_box([x, -27, 0], [x + 2, 27, 27]) for x in [-42, 40]]
    assert not _probe(trimesh.util.concatenate(walls)).ok


def test_round_opening_must_clear_the_corners():
    bore = trimesh.creation.cylinder(radius=25, height=26, sections=64).apply_translation([0, 0, 15])
    tray = _box([-27, -27, 0], [27, 27, 27]).difference(bore, engine="manifold")
    assert not _probe(tray, (40, 40, 25)).ok
    assert _probe(tray, (30, 30, 25)).ok


def test_clear_rectangle_can_move_beside_a_post():
    post = _box([-2, -2, 0], [2, 2, 27])
    tray = _tray().union(post, engine="manifold")
    assert not _probe(tray, (50, 39, 25)).ok
    assert _probe(tray, (50, 38, 25), tol_mm=0).ok


def test_sloping_walls_limit_the_whole_slab():
    tray = _tray()
    # The opening stays 80 mm long at every Z, but moves by 1 mm.
    tray.vertices[tray.vertices[:, 2] == 2, 0] += 1
    assert not _probe(tray).ok
    assert _probe(tray, (79, 50, 25), tol_mm=0).ok
    tray.apply_transform(trimesh.transformations.rotation_matrix(0.53, [0, 0, 1]))
    assert not _probe(tray).ok
    assert _probe(tray, (79, 50, 25)).ok


def test_unverified_cavity_has_no_measured_depth():
    open_mesh = _tray()
    open_mesh.update_faces(np.arange(len(open_mesh.faces) - 1))
    for mesh in (
        _box([-42, -27, 0], [42, 27, 27]),
        open_mesh,
        trimesh.creation.icosphere(subdivisions=4, radius=50),
        trimesh.creation.cylinder(radius=50, height=27, sections=2049),
    ):
        result = _probe(mesh)
        assert not result.ok and result.value is None and result.limit == 25
        assert "could not verify" in result.message
