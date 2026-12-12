"""A saved project is evidence, never a working directory for the editor."""

import hashlib
import json
import shutil

import pytest

from printlint.design.box import EXAMPLE
from printlint.project import project
from printlint.project.inspection import inspect_design


def snapshot(folder):
    return {
        path.relative_to(folder): (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
        for path in [folder, *folder.rglob("*")]
    }


@pytest.fixture(scope="module")
def original(tmp_path_factory):
    root = tmp_path_factory.mktemp("project") / "Box"
    project(str(root), request=EXAMPLE, printer="mk4")
    return root


@pytest.fixture
def saved(original, tmp_path):
    return shutil.copytree(original, tmp_path / "Field kit")


def test_read_only_open_without_a_lock_and_replacement_detection(saved, tmp_path):
    (saved / ".assembly.lock").unlink()
    (saved / "build.py").write_text("raise SystemExit('do not run')")
    before = snapshot(saved)
    source = inspect_design(saved)
    assert source.box.inside_mm == (80, 50, 25)
    assert source.summary["status"] == "design-only"
    assert source.summary["outside_mm"] == pytest.approx([88.6, 58.6, 29])
    source.verify()
    assert snapshot(saved) == before

    moved = saved.rename(tmp_path / "Moved")
    with pytest.raises(ValueError, match="moved"):
        source.verify()
    shutil.copytree(moved, saved, copy_function=shutil.copy2)
    with pytest.raises(ValueError, match="changed"):
        source.verify()
    assert inspect_design(moved).box == source.box


def test_intact_project_from_a_different_newline_platform(saved):
    record = saved / "project.json"
    state = json.loads(record.read_bytes())
    for name in state["design"]:
        if name.endswith((".json", ".toml", ".md")):
            path = saved / "design" / name
            data = path.read_bytes()
            data = data.replace(b"\r\n", b"\n") if b"\r\n" in data else data.replace(b"\n", b"\r\n")
            path.write_bytes(data)
            state["design"][name] = hashlib.sha256(data).hexdigest()
    record.write_text(json.dumps(state))
    before = snapshot(saved)
    assert inspect_design(saved).summary["geometry_strict"]
    assert snapshot(saved) == before


def test_malformed_field_name_does_not_reach_the_open_dialog(saved):
    path = saved / "design/design.json"
    data = json.loads(path.read_bytes())
    data["broken\ud83d"] = False  # JSON can contain an incomplete surrogate pair.
    path.write_text(json.dumps(data))
    before = snapshot(saved)
    with pytest.raises(ValueError, match="design.json") as error:
        inspect_design(saved)
    assert str(error.value).isprintable() and "broken" not in str(error.value)
    assert snapshot(saved) == before


@pytest.mark.parametrize("change", ["jobs", "missing", "wrong type", "duplicate", "extra", "bad mesh", "link"])
def test_rejects_bad_sources_without_recovery_writes(saved, change, tmp_path):
    record = saved / "project.json"
    state = json.loads(record.read_bytes())
    if change == "jobs":
        state["jobs"] = "jobs-123456abcdef"
    elif change == "missing":
        del state["jobs"]
    elif change == "wrong type":
        state["design"] = []
    elif change == "extra":
        state["build_id"] = "a" * 32
    elif change == "bad mesh":
        (saved / "design/body.stl").write_bytes(b"changed")
    elif change == "link":
        path = saved / "design/lid.stl"
        (tmp_path / "linked").hardlink_to(path)
    record.write_text(json.dumps(state) if change != "duplicate" else '{"jobs":null,"jobs":null}')
    before = snapshot(saved)
    with pytest.raises(ValueError, match="jobs" if change == "jobs" else None):
        inspect_design(saved)
    assert snapshot(saved) == before


@pytest.mark.parametrize(("name", "edit"), [
    ("check.json", lambda report: report.update(passed=False)),
    ("check.json", lambda report: report["findings"][0].update(ok=1)),
    ("check.json", lambda report: report["metrics"].update(lateral_gap_mm=float("nan"))),
    ("inspect.json", lambda report: report["profile"].update(printer="p1s")),
    ("submission.json", lambda sub: sub["parts"][0].update(file="../foreign.stl")),
    ("design.json", lambda design: design.update(inside_mm=[90, 50, 25])),
    ("body.stl", None),
])
def test_rehashed_evidence_must_still_match_the_design(saved, name, edit):
    path = saved / "design" / name
    if edit:
        data = json.loads(path.read_bytes())
        edit(data)
        path.write_text(json.dumps(data, indent=2) + "\n")
    else:
        shutil.copyfile(saved / "design/lid.stl", path)
    record = saved / "project.json"
    state = json.loads(record.read_bytes())
    state["design"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    record.write_text(json.dumps(state))
    before = snapshot(saved)
    with pytest.raises(ValueError):
        inspect_design(saved)
    assert snapshot(saved) == before
