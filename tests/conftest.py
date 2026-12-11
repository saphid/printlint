"""Shared fixtures: keep every test's `check` cache out of the real user cache folder."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _private_cache_dir(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path_factory.mktemp("printlint-cache")
    monkeypatch.setenv("PRINTLINT_CACHE_DIR", str(d))
    return d
