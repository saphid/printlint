"""The editor's input, export and revision paths work without a window system."""

import hashlib
import json
import os
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from printlint.design import Box
from printlint.design.box import EXAMPLE
from printlint.editor.model import build, changes, dimensions, parse, publish, reopen
from printlint.project import project

MEASUREMENTS = ("80", "50", "25", "2", "8", "0.30")


def test_explicit_measurements_or_one_complete_description():
    box = parse(MEASUREMENTS, "mk4")
    assert box == Box((80, 50, 25), "mk4")
    edited = ("90", "60", "30", "2.5", "6", ".35")
    assert parse(edited, "p2s", EXAMPLE) == Box((80, 50, 25), "p2s", 2.5, 0.35, 6)
    assert "80 to 90 mm" in changes(box, replace(box, inside_mm=(90, 50, 25)))
    assert dimensions((88.6, 58.6, 29)) == "88.6 × 58.6 × 29 mm"
    for value in ("", "90.", "?", "nan", "1e2", "4 0", "-2", "80 mm"):
        with pytest.raises(ValueError):
            parse((value, *MEASUREMENTS[1:]), "mk4")
    for request in ("", "a box with a lid", EXAMPLE.replace("inside", "outside"), EXAMPLE + " or 90", EXAMPLE + " with a hinge"):
        with pytest.raises(ValueError, match="inside"):
            parse(MEASUREMENTS, "mk4", request)
    with pytest.raises(ValueError, match="overlap"):
        parse((*MEASUREMENTS[:4], "30", ".3"), "mk4", EXAMPLE)


def test_just_the_lid_exceeds_the_bed():
    with pytest.raises(ValueError, match="lid.stl.*251.6.*mk4"):
        build(Box((243, 100, 25), "mk4"))


def _hashes(folder):
    return {p.relative_to(folder): hashlib.sha256(p.read_bytes()).digest() for p in folder.rglob("*") if p.is_file()}


@pytest.fixture(scope="module")
def preview():
    return build(parse(MEASUREMENTS, "mk4"))


def test_create_and_revise_the_checked_pair(preview, tmp_path):
    first = publish(preview, tmp_path, "Field kit")
    before = _hashes(first.root)
    assert preview.summary["outside_mm"] == pytest.approx([88.6, 58.6, 29])
    assert preview.views["Inside"].width / preview.views["Inside"].height == pytest.approx(84 / 54, abs=0.01)
    source, opened = reopen(first.root)
    assert opened.summary == first.summary
    revised = build(replace(first.box, inside_mm=(90, 50, 25)))
    second = publish(revised, tmp_path, "Long kit", source)
    assert second.root.parent == first.root.parent
    assert second.summary["outside_mm"] == pytest.approx([98.6, 58.6, 29])
    assert second.summary["jobs"] == {}
    assert second.summary["operator"] == {"printed": False, "fit": "pending", "counts": {"body": [0, 0], "lid": [0, 0]}}
    after = _hashes(second.root)
    for part in ("body", "lid"):
        key = Path(f"design/{part}.stl")
        assert after[key] != before[key]
    assert _hashes(first.root) == before
    with pytest.raises(ValueError, match="sibling"):
        publish(revised, tmp_path.parent, "elsewhere", source)
    (first.root / "design/check.json").write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        publish(revised, tmp_path, "stale", source)
    assert not (tmp_path / "stale").exists()


def test_real_failure_remains_inspectable_and_correctable(preview, tmp_path):
    root = tmp_path / "Too tall"
    result = project(str(root), request="box with lid inside 5x5x60 mm", printer="mk4")
    assert result["status"] == "design-failed"
    before = _hashes(root)
    source, failed = reopen(root)
    assert any(not item["ok"] and item["rule"] == "P003" for item in failed.summary["checks"])
    assert failed.views and not failed.passed
    with pytest.raises(ValueError):
        publish(failed, tmp_path, "uncorrected", source)
    fixed = publish(preview, tmp_path, "Wider", source)
    assert fixed.summary["geometry_strict"] and _hashes(root) == before


def test_safe_names_and_no_replacement(preview, tmp_path):
    for name in ("", ".", "..", "../escape", "/absolute", "a/b", "a\\b", "x:y", "NUL.txt", "a.", "X\n", " ", "a" * 256):
        with pytest.raises(ValueError):
            publish(preview, tmp_path, name)
    with pytest.raises(ValueError, match="existing parent"):
        publish(preview, tmp_path / "Missing", "New")
    empty = tmp_path / "Existing"
    empty.mkdir()
    identity = empty.stat()
    with pytest.raises(FileExistsError):
        publish(preview, tmp_path, empty.name)
    assert empty.stat().st_ino == identity.st_ino and not list(empty.iterdir())
    sentinel = empty / "project.json"
    sentinel.write_text("{}")
    with pytest.raises(ValueError):
        publish(preview, empty, "Nested")
    assert json.loads(sentinel.read_bytes()) == {}


def _during_export(monkeypatch, folder, action):
    original = Path.open

    def intercept(path, mode="r", *args, **kwargs):
        if path == folder / "design/lid.stl" and "x" in mode:
            action()
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", intercept)


def test_interrupted_write_does_not_publish_or_delete_foreign_files(preview, tmp_path, monkeypatch):
    folder = tmp_path / "Interrupted"

    def interrupt():
        (folder / "keep.txt").write_text("unrelated")
        raise OSError("interrupted")

    _during_export(monkeypatch, folder, interrupt)
    with pytest.raises(OSError, match="interrupted"):
        publish(preview, tmp_path, folder.name)
    assert (folder / "keep.txt").read_text() == "unrelated"
    assert not (folder / "project.json").exists()
    assert not (folder / "design").exists()


def test_interruption_after_another_folder_takes_the_name(preview, tmp_path, monkeypatch):
    folder = tmp_path / "Interrupted"

    def interrupt():
        folder.rename(tmp_path / "moved")
        folder.mkdir()
        raise OSError("folder replaced")

    _during_export(monkeypatch, folder, interrupt)
    with pytest.raises(OSError, match="folder replaced"):
        publish(preview, tmp_path, folder.name)
    assert folder.is_dir() and not list(folder.iterdir())
    assert not (tmp_path / "moved/project.json").exists()


def test_interruption_preserves_a_replaced_export(preview, tmp_path, monkeypatch):
    folder = tmp_path / "Interrupted"
    replaced = folder / "design/design.json"

    def interrupt():
        replaced.unlink()
        replaced.write_text("another writer's data")
        raise OSError("file replaced")

    _during_export(monkeypatch, folder, interrupt)
    with pytest.raises(OSError, match="file replaced"):
        publish(preview, tmp_path, folder.name)
    assert replaced.read_text() == "another writer's data"
    assert not (folder / "project.json").exists()


@pytest.mark.parametrize("on_close", ["timestamp", "changed", "replaced"])
def test_rollback_after_file_timestamps_settle_on_close(preview, tmp_path, monkeypatch, on_close):
    folder = tmp_path / "Interrupted"
    first = folder / "design/design.json"
    foreign = b"x" * len(preview.files["design/design.json"])
    original = Path.open

    @contextmanager
    def delayed_timestamp(path, mode="r", *args, **kwargs):
        if path == folder / "design/lid.stl" and mode == "xb":
            raise OSError("interrupted")
        with original(path, mode, *args, **kwargs) as stream:
            yield stream
        if path == first and mode == "xb":
            if on_close == "changed":
                path.write_bytes(foreign)
            elif on_close == "replaced":
                path.rename(tmp_path / "Moved")
                path.write_bytes(preview.files["design/design.json"])
            # Windows can finalize the last-write time only when the writer closes.
            os.utime(path, (1_000_000_000, 1_000_000_000))

    monkeypatch.setattr(Path, "open", delayed_timestamp)
    with pytest.raises(OSError, match="interrupted" if on_close == "timestamp" else on_close):
        publish(preview, tmp_path, folder.name)
    if on_close == "timestamp":
        assert not folder.exists()
    else:
        assert first.read_bytes() == (foreign if on_close == "changed" else preview.files["design/design.json"])


def test_source_changes_mid_revision(preview, tmp_path, monkeypatch):
    source = publish(preview, tmp_path, "Original")
    before = _hashes(source.root)
    folder = tmp_path / "New"
    _during_export(monkeypatch, folder, lambda: source.root.rename(tmp_path / "Moved"))
    with pytest.raises(ValueError, match="moved"):
        publish(preview, tmp_path, folder.name, source)
    assert not folder.exists()
    assert _hashes(tmp_path / "Moved") == before
