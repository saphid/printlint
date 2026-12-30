"""Compare older fitted boxes without changing the source or relaxing the editor."""

import hashlib
import json
import shutil
import subprocess
import sys

import pytest

from printlint.project import inspection, project
from printlint.project.history import inspect_history
from printlint.project.inspection import inspect_design


def _snapshot(root):
    return {
        path.relative_to(root): (path.stat().st_ino, path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
        for path in (root, *root.rglob("*"))
    }


def _rehash(root, newline="\n"):
    record = root / "project.json"
    state = json.loads(record.read_bytes())
    for name in state["design"]:
        path = root / "design" / name
        if path.suffix in (".json", ".md", ".toml"):
            path.write_text(path.read_text(encoding="utf-8"), encoding="utf-8", newline=newline)
        state["design"][name] = hashlib.sha256(path.read_bytes()).hexdigest()
    record.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8", newline=newline)


def _earlier_report(root, *, fractional):
    # The exact deltas recorded before the cavity measurement and A002 changes.
    path = root / "design/check.json"
    report = json.loads(path.read_bytes())
    gap = next(f for f in report["findings"] if f["rule"] == "A002")
    gap["message"] = "all 2 instances engaged (closest gap 0.00 mm, 0:body.stl <-> 1:lid.stl)"
    cavity = next(f for f in report["findings"] if f["rule"] == "cavity")
    if fractional:
        report.update(passed=False, score=9.33)
        report["checks"]["cavity"] = False
        message = "clear bay 57.5x92.0x24.7 mm vs required 57.5x92x25 mm"
        cavity.update(ok=False, message=message, value=24.74,
                      plain=f"The inner cavity does not match the brief: {message}.",
                      fix="Make the cavity match the size the brief asks for. If the message says the brief itself is invalid, correct the brief instead.")
        guide = root / "design/assembly.md"
        guide.write_text(guide.read_text(encoding="utf-8").replace("**Passed**", "**FAILED — review check.json before proceeding**"),
                         encoding="utf-8")
    else:
        cavity.update(message="clear bay 5.2x8.5x70.0 mm vs required 5.25x8.5x70 mm", value=70.01)
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def fractional(tmp_path_factory):
    root = tmp_path_factory.mktemp("boxes") / "Original"
    project(str(root), request="box with lid inside 92 x 57.5 x 25 mm", wall=1.7, printer="mk4")
    _earlier_report(root, fractional=True)
    _rehash(root)
    return root


def _run(root, *args):
    return subprocess.run([sys.executable, "-m", "printlint.project.history", str(root), *args],
                          text=True, capture_output=True, timeout=120)


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_compare_fractional_before_cavity_change_and_recover_sibling(fractional, tmp_path, newline):
    root = shutil.copytree(fractional, tmp_path / "Field kit")
    (root / ".assembly.lock").unlink()
    _rehash(root, newline)
    before = _snapshot(root)
    with pytest.raises(ValueError, match="check.json"):
        inspect_design(root)

    result = _run(root, "--json")
    assert result.returncode == 0, result.stderr
    history = json.loads(result.stdout)
    original = history["original"]
    assert original["project_sha256"] == hashlib.sha256((root / "project.json").read_bytes()).hexdigest()
    assert original["design_sha256"] == json.loads((root / "project.json").read_bytes())["design"]
    assert original["design"]["wall_mm"] == 1.7
    assert original["different_files"] == ["check.json", "assembly.md"]
    assert history["historical"] == {"reproduced": False, "reported_passed": False, "failed_rules": ["cavity"], "cavity_mm": 24.74}
    assert history["current"]["passed"] is True
    assert history["current"]["cavity_mm"] == pytest.approx(25.000000715255737)
    assert history["current"]["failed_rules"] == []

    sibling = tmp_path / "Rechecked"
    project(str(sibling), source=str(root))
    assert inspect_design(sibling).summary["geometry_strict"]
    for name in ("body.stl", "lid.stl"):
        assert (root / "design" / name).read_bytes() == (sibling / "design" / name).read_bytes()
    assert _snapshot(root) == before


def test_earlier_strict_warning_still_fails_today(tmp_path, monkeypatch):
    root = tmp_path / "Slender"
    project(str(root), request="box with lid inside 8.5 x 5.25 x 70 mm", printer="mk4")
    _earlier_report(root, fractional=False)
    _rehash(root)
    before = _snapshot(root)
    monkeypatch.setenv("PYTHONIOENCODING", "cp437")  # P003 contains an em dash.
    result = _run(root)
    assert result.returncode == 1, result.stderr
    assert not result.stderr
    assert "unverified" in result.stdout
    assert "70.01 mm" in result.stdout and "70 mm" in result.stdout
    assert result.stdout.count("P003") >= 2
    assert "--from" in result.stdout
    assert _snapshot(root) == before

    # A self-consistent but rehashed pass still cannot clear today's warning.
    path = root / "design/check.json"
    report = json.loads(path.read_bytes())
    report.update(passed=True, warnings=0)
    for item in report["findings"]:
        item["ok"] = True
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    _rehash(root)
    before = _snapshot(root)
    history = inspect_history(root)
    assert history["historical"]["reported_passed"] is True
    assert history["historical"]["reproduced"] is False
    assert history["current"]["passed"] is False
    assert history["current"]["failed_rules"] == ["P003"]
    assert _snapshot(root) == before


def test_old_a002_and_rehashed_changes_do_not_supply_the_current_result(tmp_path):
    root = tmp_path / "Box"
    project(str(root), request="box with lid inside 80 x 50 x 25 mm")
    expected = inspect_history(root)
    assert expected["historical"]["reproduced"] is True
    path = root / "design/check.json"
    report = json.loads(path.read_bytes())
    finding = next(f for f in report["findings"] if f["rule"] == "A002")
    finding["message"] = "all 2 instances engaged (closest gap 0.00 mm, 0:body.stl <-> 1:lid.stl)"
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    _rehash(root, "\r\n")
    assert inspect_design(root).summary["geometry_strict"]
    earlier = inspect_history(root)
    assert earlier["historical"]["reproduced"] is True
    assert earlier["current"] == expected["current"]

    finding.update(message="arbitrary text\x1b[0m")
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    _rehash(root)
    reworded = inspect_history(root)
    assert reworded["historical"]["reproduced"] is False
    assert reworded["current"] == expected["current"]
    assert "arbitrary text" not in json.dumps(reworded)

    finding.update(ok=False, value=99)
    report.update(passed=False, warnings=1)
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    _rehash(root)
    before = _snapshot(root)
    with pytest.raises(ValueError, match="check.json"):
        inspect_design(root)
    altered = inspect_history(root)
    assert altered["historical"]["reproduced"] is False
    assert altered["historical"]["reported_passed"] is False
    assert altered["current"] == expected["current"]
    assert _snapshot(root) == before


@pytest.mark.parametrize("filename", ["body.stl", "lid.stl", "brief.toml", "submission.json", "design.json"])
def test_rehashed_foreign_design_is_at_most_parameter_recovery(fractional, tmp_path, filename):
    root = shutil.copytree(fractional, tmp_path / "Box")
    path = root / "design" / filename
    if filename.endswith(".stl"):
        shutil.copyfile(root / "design" / ("lid.stl" if filename == "body.stl" else "body.stl"), path)
    elif filename == "design.json":
        path.write_bytes(path.read_bytes().replace(b"92.0", b"91.0"))
    else:
        path.write_bytes(path.read_bytes() + b" ")
    _rehash(root)
    before = _snapshot(root)
    with pytest.raises(ValueError, match="parameters.*--from"):
        inspect_history(root)
    assert _snapshot(root) == before


@pytest.mark.parametrize("change", ["job", "orphan jobs", "stale", "false pass", "duplicate", "nonfinite"])
def test_refuse_inconsistent_evidence_without_writes(fractional, tmp_path, change):
    root = shutil.copytree(fractional, tmp_path / "Box")
    (root / ".assembly.lock").unlink()
    if change == "job":
        path = root / "project.json"
        path.write_bytes(path.read_bytes().replace(b"null", b'"jobs-123456abcdef"'))
    elif change == "orphan jobs":
        assembly = root / "jobs-123456abcdef/assembly"
        assembly.mkdir(parents=True)
        (assembly / "progress.json").write_text("{}")
    else:
        path = root / "design/check.json"
        if change == "nonfinite":
            path.write_bytes(path.read_bytes().replace(b"24.74", b"NaN"))
        elif change == "duplicate":
            path.write_bytes(path.read_bytes().replace(b'"passed": false', b'"passed": true, "passed": false'))
        else:
            path.write_bytes(path.read_bytes().replace(b'"passed": false', b'"passed": true'))
        if change != "stale":
            _rehash(root)
    before = _snapshot(root)
    with pytest.raises(ValueError):
        inspect_history(root)
    assert _snapshot(root) == before


@pytest.mark.parametrize(("reader", "step"), [(inspect_history, "generate"), (inspect_design, "_summary")])
def test_replacement_during_comparison_is_detected(reader, step, tmp_path, monkeypatch):
    root = tmp_path / "Box"
    project(str(root), request="box with lid inside 80 x 50 x 25 mm")
    original = getattr(inspection, step)

    def replace_report(*args):
        result = original(*args)
        path = root / "design/check.json"
        replacement = tmp_path / "replacement.json"
        shutil.copy2(path, replacement)
        replacement.replace(path)
        return result

    monkeypatch.setattr(inspection, step, replace_report)
    with pytest.raises(ValueError, match="changed"):
        reader(root)
