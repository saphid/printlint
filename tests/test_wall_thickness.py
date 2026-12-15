"""P006 must see a local wall even when very little of the part is thin."""

import json
import math
from pathlib import Path

import manifold3d as md
import numpy as np
import pytest
import trimesh

from printlint import check
from printlint.cli import main
from printlint.geometry import _wall_rays, analyze_wall_thickness, load_mesh_strict, manifold_to_trimesh
from printlint.geometry._spatial import intersects_first
from printlint.spec import Brief


def _plate(size):
    return md.Manifold.cube((size, size, 3)).translate((-size / 2, -size / 2, 0))


def _rib(size, wall):
    rib = md.Manifold.cube((wall, 4, 4)).translate((-wall / 2, -2, 3))
    return manifold_to_trimesh(_plate(size) + rib)


def _boss(size, wall):
    outer = md.Manifold.cylinder(4, 2 + wall, -1, 64)
    hole = md.Manifold.cylinder(6, 2, -1, 64).translate((0, 0, -1))
    return manifold_to_trimesh(_plate(size) + (outer - hole).translate((0, 0, 3)))


@pytest.mark.parametrize("size", [12, 30, 60, 120, 200])
def test_same_rib_as_base_grows(tmp_path, size):
    path = tmp_path / "rib.stl"
    _rib(size, 0.6).export(path)
    report = check(path)
    problems = [f for f in report.findings if f.rule == "P006" and not f.ok]
    assert len(problems) == 1
    wall = problems[0]
    assert wall.hint["min_thickness_mm"] == pytest.approx(0.6, abs=0.001)
    assert wall.hint["required_mm"] == 1.2
    assert wall.location[2] > 3
    assert wall.severity == ("error" if size == 12 else "warning")
    assert report.by_check["P006"] is (size != 12)
    local = wall.hint["local_wall"]
    assert local["min_thickness_mm"] == local["max_thickness_mm"] == 0.6
    assert local["samples"] == 5
    assert sorted([local["location"][0], local["opposite_location"][0]]) == [-0.3, 0.3]
    assert local["location"][1:] == local["opposite_location"][1:]


@pytest.mark.parametrize("size", [12, 60, 180])
def test_boss_matches_polygon_apothems_even_without_an_area_hit(size):
    mesh = _boss(size, 0.6)
    report = analyze_wall_thickness(mesh, 1.2)
    patch = report.local_patch
    # A normal to a flat of the two regular 64-gons measures their apothem difference.
    expected = 0.6 * math.cos(math.pi / 64)
    assert patch.min_thickness_mm == pytest.approx(expected, abs=0.001)
    assert math.dist(patch.location, patch.opposite_location) == pytest.approx(expected, abs=0.002)
    assert 3 < patch.location[2] < 7
    assert patch.max_thickness_mm < 0.62
    if size == 180:
        sparse = analyze_wall_thickness(mesh, 1.2, n_samples=1)
        assert sparse.samples == 1 and sparse.thin_fraction == 0 and sparse.min_thickness_mm == 3
        assert sparse.local_patch == patch


def test_warning_preserves_area_verdict_and_has_a_locatable_segment(tmp_path, capsys):
    path = tmp_path / "boss.stl"
    _boss(180, 0.6).export(path)
    report = check(path)
    assert report.passed and not report.passed_strict and report.score == 10
    assert report.by_check["P006"]
    assert main(["check", str(path), "--strict", "--json"]) == 1
    saved = json.loads(capsys.readouterr().out)
    assert saved == json.loads(json.dumps(report.to_dict(strict=True)))
    area, warning = [f for f in saved["findings"] if f["rule"] == "P006"]
    assert area["ok"] and area["value"] <= area["limit"] == 0.02
    assert not warning["ok"] and warning["severity"] == "warning" and warning["part"] == path.name
    hint = warning["hint"]
    assert hint["location"] == warning["location"] == hint["local_wall"]["location"]
    assert hint["deficit_mm"] == pytest.approx(1.2 - hint["min_thickness_mm"])
    assert hint["local_wall"]["warning_below_mm"] == 0.84
    assert main(["check", str(path), "--advisory", "--details"]) == 0
    text = capsys.readouterr().out
    assert "WARN P006" in text and "local wall" in text and "CAD" in text
    assert str(hint["local_wall"]["opposite_location"]) in text


@pytest.mark.parametrize("shape,wall", [(_rib, 1.2), (_rib, 1.6), (_boss, 1.6)])
def test_good_rib_and_thick_boss(shape, wall):
    assert analyze_wall_thickness(shape(160, wall), 1.2).local_patch is None


def test_small_features_do_not_require_a_profile_sized_flat_surface():
    rib = md.Manifold.cube((0.6, 3, 0.8))
    boss = md.Manifold.cylinder(3, 1.4, -1, 48) - md.Manifold.cylinder(5, 0.8, -1, 48).translate((0, 0, -1))
    for feature in (rib, boss):
        mesh = manifold_to_trimesh(_plate(150) + feature.translate((0, 0, 3)))
        patch = analyze_wall_thickness(mesh, 1.2).local_patch
        assert patch is not None and patch.min_thickness_mm == pytest.approx(0.6, abs=0.002)
        assert patch.location[2] > 3


def test_near_limit_evidence_and_nozzle_or_brief_changes(tmp_path):
    path = tmp_path / "rib.stl"
    _rib(160, 1.0).export(path)
    measured = [f for f in check(path).findings if f.rule == "P006"]
    assert len(measured) == 1 and measured[0].ok
    assert measured[0].hint["local_wall"]["min_thickness_mm"] == 1
    wider = check(path, nozzle_mm=0.6)
    assert any(f.rule == "P006" and not f.ok for f in wider.warnings)
    narrower = check(path, Brief.default(min_wall_mm=0.9, nozzle_mm=0.6))
    assert all(f.ok and f.hint is None for f in narrower.findings if f.rule == "P006")


def test_real_material_beside_or_under_a_hole_but_not_the_air():
    plate = md.Manifold.cube((100, 100, 4))

    def drill(x, radius, bottom):
        cutter = md.Manifold.cylinder(8, radius, -1, 64).translate((x, 50, bottom))
        return analyze_wall_thickness(manifold_to_trimesh(plate - cutter), 1.2).local_patch

    assert drill(50, 0.35, -1) is None  # 0.7 mm diameter through hole
    assert drill(3.7, 2.5, -1) is None  # 1.2 mm of material
    side = drill(3.1, 2.5, -1)
    assert side.min_thickness_mm == pytest.approx(0.6, abs=0.01)
    assert min(side.location[0], side.opposite_location[0]) == 0
    floor = drill(50, 2.5, 0.6)
    assert sorted([floor.location[2], floor.opposite_location[2]]) == [0, 0.6]


def test_short_rays_at_chamfer_and_stock_hinge_are_not_local_walls():
    bevel = md.CrossSection([[(0, 0), (50, 0), (50, 4), (4, 4)]]).extrude(5)
    hinge = Path(__file__).parent / "fixtures/pip_hinge_clip/pip_hinge_clip.stl"
    for mesh in (manifold_to_trimesh(bevel), load_mesh_strict(hinge)):
        report = analyze_wall_thickness(mesh, 1.2)
        assert report.min_thickness_mm < 1.2 and report.thin_fraction <= 0.02
        assert report.local_patch is None


def test_disconnected_bodies_measure_the_wall_not_the_gap():
    base = trimesh.creation.box((100, 100, 6))
    for width in (0.6, 4):
        other = trimesh.creation.box((width, 4, 5)).apply_translation((50.2 + width / 2, 0, 0))
        mesh = trimesh.util.concatenate([base, other])
        patch = analyze_wall_thickness(mesh, 1.2).local_patch
        if width == 4:
            assert patch is None
        else:
            assert sorted([patch.location[0], patch.opposite_location[0]]) == [50.2, 50.8]


def test_dense_neighbor_does_not_starve_a_small_body_in_either_order():
    sphere = trimesh.creation.icosphere(subdivisions=5, radius=60)
    rib = trimesh.creation.box((0.6, 4, 4)).apply_translation((61, 0, 0))
    for bodies in ([sphere, rib], [rib, sphere]):
        mesh = trimesh.util.concatenate(bodies)
        report = analyze_wall_thickness(mesh, 1.2, n_samples=8)
        assert 0 < report.local_faces <= 4096 < len(mesh.faces) and report.local_limited
        assert report.local_patch.min_thickness_mm == 0.6
        assert report.local_patch.location[0] > 60


def test_rotated_rib_has_repeatable_file_coordinates():
    m = _rib(120, 0.8)
    pose = trimesh.transformations.rotation_matrix(0.32, (3, -2, 1))
    pose[:3, 3] = [14, -7, 2]
    m.apply_transform(pose)
    first = analyze_wall_thickness(m, 1.2)
    assert analyze_wall_thickness(m, 1.2) == first
    patch = first.local_patch
    assert patch.min_thickness_mm == patch.max_thickness_mm == 0.8
    a, b = trimesh.transform_points([patch.location, patch.opposite_location], np.linalg.inv(pose))
    assert sorted([a[0], b[0]]) == pytest.approx([-0.4, 0.4], abs=0.001)
    assert abs(a[1]) < 2 and 3 < a[2] < 7


def test_no_area_samples_and_local_budget_exhaustion_do_not_manufacture_measurements(monkeypatch):
    mesh = _rib(120, 0.6)
    unmeasured = analyze_wall_thickness(mesh, 1.2, n_samples=0)
    assert unmeasured.samples == unmeasured.local_faces == 0
    assert unmeasured.min_thickness_mm is unmeasured.local_patch is None
    measured = analyze_wall_thickness(mesh, 1.2)
    monkeypatch.setattr(_wall_rays, "_LOCAL_PAIRS", 0)
    limited = analyze_wall_thickness(mesh, 1.2)
    assert limited.local_limited and limited.local_patch is None
    assert limited.samples == measured.samples and limited.thin_fraction == measured.thin_fraction


def test_nearest_hit_matches_original_even_across_tiny_batches(monkeypatch):
    mesh = _boss(20, 0.6)
    origins, faces = trimesh.sample.sample_surface(mesh, 36, seed=3)
    directions = -mesh.face_normals[faces]
    origins += 0.001 * directions
    expected = intersects_first(mesh, origins, directions)
    monkeypatch.setattr(_wall_rays, "_BATCH_PAIRS", 3)
    actual, _ = _wall_rays.WallRays(mesh).first(origins, directions)
    np.testing.assert_array_equal(actual, expected)
