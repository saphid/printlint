"""Shared fixtures: keep every test's `check` cache out of the real user cache folder."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _private_cache_dir(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path_factory.mktemp("printlint-cache")
    monkeypatch.setenv("PRINTLINT_CACHE_DIR", str(d))
    return d


@pytest.fixture
def raised_box_floor(monkeypatch):
    """Make the exported cavity 1 mm too shallow, leaving the brief and checks intact."""
    import numpy as np
    import trimesh

    from printlint.design import project as design_project

    write_parts = design_project._write_parts

    def raised_floor(box, directory):
        write_parts(box, directory)
        path = directory / "body.stl"
        body = trimesh.load_mesh(path)
        _, floor, _ = np.unique(body.vertices[:, 2])
        body.vertices[body.vertices[:, 2] == floor, 2] += 1
        body.export(path)

    monkeypatch.setattr(design_project, "_write_parts", raised_floor)
