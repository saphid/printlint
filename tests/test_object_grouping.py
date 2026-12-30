"""Check 3MF grouping against the scalar bounding-box predicate."""

import numpy as np
import pytest
import trimesh

from printlint.geometry import mesh


def test_group_order_and_transitive_contact():
    objects = [
        (str(i), trimesh.creation.box().apply_translation((x, 0, 0)))
        for i, x in enumerate([0, 20, 2, 1, 20, 50])
    ]
    assert mesh.group_touching_objects([]) == []
    assert mesh.group_touching_objects(objects[:1]) == [[0]]
    assert mesh.group_touching_objects(objects) == [[0, 2, 3], [1, 4], [5]]


@pytest.mark.parametrize("tol", [0.5, 0.0, -1e-6, -1.0, np.nan, np.inf])
def test_group_scalar_equivalence(monkeypatch, tol):
    rng = np.random.default_rng(329)
    centers = rng.uniform(-2, 2, size=(30, 3)).tolist()
    # Both axes individually clear the filter, but the diagonal straddles it.
    limit = 0.5 + 1e-6
    centers.append([0, 0, 0])
    for delta in (-1e-12, 0, 1e-12):
        centers.append([1 + 0.6 * limit, 1 + 0.8 * limit + delta, 0])
    objects = [
        (str(i), trimesh.creation.box().apply_translation(center))
        for i, center in enumerate(centers)
    ]
    indices = {id(m): i for i, (_, m) in enumerate(objects)}
    calls = []

    def distance(a, b, *, n_points, search_limit_mm):
        assert n_points == 800
        assert search_limit_mm == max(1.0, tol + 0.5)
        calls.append((indices[id(a)], indices[id(b)]))
        return mesh.aabb_distance(a, b)

    monkeypatch.setattr(mesh, "min_surface_distance", distance)
    expected_calls = []
    labels = list(range(len(objects)))
    for i, (_, a) in enumerate(objects):
        for j in range(i + 1, len(objects)):
            gap = mesh.aabb_distance(a, objects[j][1])
            if gap > tol + 1e-6:
                continue
            expected_calls.append((i, j))
            if gap <= tol + 1e-4:
                labels = [labels[i] if label == labels[j] else label for label in labels]
    expected = [[i for i, x in enumerate(labels) if x == label] for label in dict.fromkeys(labels)]
    assert mesh.group_touching_objects(objects, touch_tol_mm=tol) == expected
    assert calls == expected_calls


def test_zero_limit_norm_underflow(monkeypatch):
    a = trimesh.creation.box()
    b = trimesh.creation.box().apply_translation((2, 0, 0))
    for obj in (a, b):
        obj.vertices *= 1e-180
    assert b.bounds[0, 0] > a.bounds[1, 0]
    expected = [[0], [1]] if mesh.aabb_distance(a, b) > 0 else [[0, 1]]
    monkeypatch.setattr(mesh, "min_surface_distance", lambda *args, **kwargs: 0.0)
    assert mesh.group_touching_objects([("a", a), ("b", b)], touch_tol_mm=-1e-6) == expected


def test_empty_mesh_bounds():
    with pytest.raises(ValueError, match="empty mesh bounds"):
        mesh.group_touching_objects([("empty", trimesh.Trimesh()), ("box", trimesh.creation.box())])


@pytest.mark.parametrize("x", [0, np.nan])
def test_integer_and_nan_bounds(monkeypatch, x):
    from types import SimpleNamespace

    a = SimpleNamespace(bounds=np.array([[x, 0, 0], [1, 1, 1]]))
    b = SimpleNamespace(bounds=np.array([[10, 0, 0], [11, 1, 1]]))
    expected = [[0], [1]] if mesh.aabb_distance(a, b) > 0.500001 else [[0, 1]]
    monkeypatch.setattr(mesh, "min_surface_distance", lambda *args, **kwargs: 0.0)
    assert mesh.group_touching_objects([("a", a), ("b", b)]) == expected
