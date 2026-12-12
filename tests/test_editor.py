"""The editor's input, export and revision paths work without a window system."""

import hashlib
import json
import os
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from printlint.design import Box
from printlint.design.box import EXAMPLE
from printlint.editor import model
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
    first.verify()
    assert first.summary["page"] == str(first.root / "index.html")
    assert _hashes(first.root) == {Path(name): hashlib.sha256(data).digest() for name, data in preview.files.items()}
    before = _hashes(first.root)
    assert preview.summary["outside_mm"] == pytest.approx([88.6, 58.6, 29])
    assert preview.views["Inside"].width / preview.views["Inside"].height == pytest.approx(84 / 54, abs=0.01)
    source, opened = reopen(first.root)
    assert opened.summary == first.summary
    revised = build(replace(first.box, inside_mm=(90, 50, 25)))
    second = publish(revised, tmp_path, "Long kit", source)
    second.verify()
    assert second.summary["page"] == str(second.root / "index.html")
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


def test_failed_inspection_leaves_the_name_available_for_retry(preview, tmp_path):
    changed = replace(preview, files=preview.files | {"design/assembly.md": b"Incomplete guide"})
    with pytest.raises(ValueError, match="assembly.md changed"):
        publish(changed, tmp_path, "Field kit")
    assert not list(tmp_path.iterdir())
    publish(preview, tmp_path, "Field kit").verify()


@pytest.mark.parametrize("update", ["append", "replace"])
def test_failed_inspection_preserves_another_writers_guide(preview, tmp_path, monkeypatch, update):
    destination = tmp_path / "New"
    guide = destination / "design/assembly.md"
    note = b"Keep my measurements.\n"

    def reject(staged):
        assert not destination.exists()
        assert (staged / "design/assembly.md").read_bytes() == preview.files["design/assembly.md"]
        guide.parent.mkdir(parents=True)
        guide.write_bytes(b"Draft\n")
        if update == "append":
            with guide.open("ab") as stream:
                stream.write(note)
        else:
            newer = tmp_path / "Newer"
            newer.write_bytes(note)
            newer.replace(guide)
        raise ValueError("inspection failed")

    with monkeypatch.context() as patch:
        patch.setattr(model, "inspect_design", reject)
        with pytest.raises(ValueError, match="inspection failed"):
            publish(preview, tmp_path, destination.name)
    assert guide.read_bytes() == (b"Draft\n" + note if update == "append" else note)
    assert not (destination / "project.json").exists()


@pytest.mark.parametrize("occupied", ["empty", "jobs"])
def test_folder_created_during_inspection_wins_even_if_empty(preview, tmp_path, monkeypatch, occupied):
    destination = tmp_path / "New"
    inspect = model.inspect_design
    identities = []

    def reserve(staged):
        result = inspect(staged)
        assert not destination.exists()
        destination.mkdir()
        if occupied == "jobs":
            (destination / "project.json").write_bytes(b'{"jobs":"jobs-123456abcdef"}')
            job = destination / "jobs-123456abcdef"
            job.mkdir()
            (job / "notes").write_bytes(b"Keep this record")
        identities.append(destination.stat())
        return result

    monkeypatch.setattr(model, "inspect_design", reserve)
    with pytest.raises(FileExistsError, match="another name"):
        publish(preview, tmp_path, destination.name)
    assert os.path.samestat(identities[0], destination.stat())
    if occupied == "empty":
        assert not list(destination.iterdir())
    else:
        assert (destination / "project.json").read_bytes() == b'{"jobs":"jobs-123456abcdef"}'
        assert (destination / "jobs-123456abcdef/notes").read_bytes() == b"Keep this record"
    assert list(tmp_path.iterdir()) == [destination]


def test_only_one_complete_revision_wins_the_name(preview, tmp_path, monkeypatch):
    source = publish(build(replace(preview.box, inside_mm=(70, 50, 25))), tmp_path, "Original")
    other = build(replace(preview.box, inside_mm=(90, 50, 25)))
    move = model._rename_exclusive

    def publish_first(stage, destination):
        assert not destination.exists()
        monkeypatch.setattr(model, "_rename_exclusive", move)
        publish(other, tmp_path, destination.name, source).verify()
        move(stage, destination)

    monkeypatch.setattr(model, "_rename_exclusive", publish_first)
    with pytest.raises(FileExistsError, match="another name"):
        publish(preview, tmp_path, "Revision", source)
    assert {p.name for p in tmp_path.iterdir()} == {"Original", "Revision"}
    assert _hashes(tmp_path / "Revision") == {Path(name): hashlib.sha256(data).digest() for name, data in other.files.items()}
    source.verify()


def test_recheck_source_after_private_inspection(preview, tmp_path, monkeypatch):
    source = publish(preview, tmp_path, "Original")
    before = _hashes(source.root)
    inspect = model.inspect_design

    def move(staged):
        result = inspect(staged)
        source.root.rename(tmp_path / "Moved")
        return result

    monkeypatch.setattr(model, "inspect_design", move)
    with pytest.raises(ValueError, match="moved"):
        publish(preview, tmp_path, "Revision", source)
    assert list(tmp_path.iterdir()) == [tmp_path / "Moved"]
    assert _hashes(tmp_path / "Moved") == before


def _during_export(monkeypatch, folder, action, filename="design/lid.stl"):
    original = Path.open

    def intercept(path, mode="r", *args, **kwargs):
        if mode == "xb" and path.is_relative_to(folder.parent) and path.match(filename):
            assert not folder.exists()
            action()
        return original(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", intercept)


@pytest.mark.parametrize("filename", model._FILES)
def test_interrupted_write_does_not_publish_or_delete_foreign_files(preview, tmp_path, monkeypatch, filename):
    folder = tmp_path / "Interrupted"

    def interrupt():
        folder.mkdir()
        (folder / "keep.txt").write_text("unrelated")
        raise OSError("interrupted")

    _during_export(monkeypatch, folder, interrupt, filename)
    with pytest.raises(OSError, match="interrupted"):
        publish(preview, tmp_path, folder.name)
    assert (folder / "keep.txt").read_text() == "unrelated"
    assert list(folder.iterdir()) == [folder / "keep.txt"]
    assert list(tmp_path.iterdir()) == [folder]


def test_interruption_after_another_folder_takes_the_name(preview, tmp_path, monkeypatch):
    folder = tmp_path / "Interrupted"

    def interrupt():
        folder.mkdir()
        (folder / "notes").write_text("keep")
        folder.rename(tmp_path / "moved")
        folder.mkdir()
        raise OSError("folder replaced")

    _during_export(monkeypatch, folder, interrupt)
    with pytest.raises(OSError, match="folder replaced"):
        publish(preview, tmp_path, folder.name)
    assert folder.is_dir() and not list(folder.iterdir())
    assert (tmp_path / "moved/notes").read_text() == "keep"
    assert not (tmp_path / "moved/project.json").exists()


@pytest.mark.parametrize("edit", ["changed", "replaced"])
def test_interruption_preserves_an_edited_or_replaced_export(preview, tmp_path, monkeypatch, edit):
    folder = tmp_path / "Interrupted"
    first = folder / "design/design.json"
    data = preview.files["design/design.json"]
    identities = []

    def interrupt():
        first.parent.mkdir(parents=True)
        first.write_bytes(data)
        if edit == "changed":
            first.write_bytes(b"x" * len(data))
        else:
            first.rename(tmp_path / "Moved")
            first.write_bytes(data)
        identities.append(first.stat())
        raise OSError("interrupted")

    _during_export(monkeypatch, folder, interrupt)
    with pytest.raises(OSError, match="interrupted"):
        publish(preview, tmp_path, folder.name)
    assert os.path.samestat(first.stat(), identities[0])
    assert first.read_bytes() == (b"x" * len(data) if edit == "changed" else data)
    assert not (folder / "project.json").exists()


@pytest.mark.parametrize("on_close", ["timestamp", "interrupted", "changed", "replaced"])
def test_file_timestamps_settle_on_close(preview, tmp_path, monkeypatch, on_close):
    destination = tmp_path / "Box"
    original = Path.open
    data = preview.files["index.html"]

    @contextmanager
    def delayed_timestamp(path, mode="r", *args, **kwargs):
        export = mode == "xb" and path.is_relative_to(tmp_path)
        if export and path.name == "project.json" and on_close == "interrupted":
            raise OSError("interrupted")
        with original(path, mode, *args, **kwargs) as stream:
            yield stream
        if export:
            assert not destination.exists()
            if path.name == "index.html":
                if on_close == "changed":
                    path.write_bytes(b"x" * len(data))
                elif on_close == "replaced":
                    path.rename(tmp_path / "Moved")
                    path.write_bytes(data)
            # Windows can finalize the last-write time only when the writer closes.
            os.utime(path, (1_000_000_000, 1_000_000_000))

    monkeypatch.setattr(Path, "open", delayed_timestamp)
    if on_close == "timestamp":
        publish(preview, tmp_path, destination.name).verify()
        assert (destination / "index.html").read_bytes() == data
    else:
        with pytest.raises(OSError, match=on_close):
            publish(preview, tmp_path, destination.name)
        assert not destination.exists()
        if on_close == "replaced":
            assert (tmp_path / "Moved").read_bytes() == data
        else:
            assert not list(tmp_path.iterdir())


def test_no_unsafe_fallback_when_exclusive_moves_are_unavailable(preview, tmp_path, monkeypatch):
    monkeypatch.setattr(model, "sys", SimpleNamespace(platform="unsupported"))
    with pytest.raises(OSError, match="safely"):
        publish(preview, tmp_path, "Box")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("update", ["append", "replace"])
def test_changed_after_publication_is_never_rolled_back(preview, tmp_path, monkeypatch, update):
    move = model._rename_exclusive
    note = b"My assembly note"

    def edit(stage, destination):
        move(stage, destination)
        guide = destination / "design/assembly.md"
        if update == "append":
            with guide.open("ab") as stream:
                stream.write(note)
        else:
            newer = tmp_path / "Other guide"
            newer.write_bytes(note)
            newer.replace(guide)

    monkeypatch.setattr(model, "_rename_exclusive", edit)
    with pytest.raises(ValueError, match="created.*verify.*Check the folder.*new name"):
        publish(preview, tmp_path, "Box")
    expected = preview.files["design/assembly.md"] + note if update == "append" else note
    assert (tmp_path / "Box/design/assembly.md").read_bytes() == expected
    assert (tmp_path / "Box/project.json").is_file()


def test_temporary_read_error_after_publication_does_not_imply_a_change(preview, tmp_path, monkeypatch):
    destination = tmp_path / "Box"
    lstat = Path.lstat

    def fail_once(path):
        if path == destination and path.is_dir():
            monkeypatch.setattr(Path, "lstat", lstat)
            raise OSError("temporary read error")
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", fail_once)
    with pytest.raises(ValueError, match="created.*verify.*Check the folder.*new name") as error:
        publish(preview, tmp_path, destination.name)
    assert "changed" not in str(error.value)
    assert _hashes(destination) == {Path(k): hashlib.sha256(v).digest() for k, v in preview.files.items()}
    assert reopen(destination)[1].box == preview.box
    with pytest.raises(FileExistsError):
        publish(preview, tmp_path, destination.name)


def test_source_changes_mid_revision(preview, tmp_path, monkeypatch):
    source = publish(preview, tmp_path, "Original")
    before = _hashes(source.root)
    folder = tmp_path / "New"
    _during_export(monkeypatch, folder, lambda: source.root.rename(tmp_path / "Moved"))
    with pytest.raises(ValueError, match="moved"):
        publish(preview, tmp_path, folder.name, source)
    assert not folder.exists()
    assert _hashes(tmp_path / "Moved") == before
