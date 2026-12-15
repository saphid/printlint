"""Offline replay through the installed command and the existing stdio smoke harness."""

import json
import os
import runpy
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest
from smoke_installed import mcp_result, mcp_session

from printlint import Report, __version__, feedback
from printlint.rules import Finding

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "replay.py"
CASES = ROOT / "tests" / "fixtures" / "replay"
EXE = Path(sysconfig.get_path("scripts")) / ("printlint.exe" if os.name == "nt" else "printlint")
replay = runpy.run_path(str(SCRIPT))["main"]


@pytest.mark.parametrize(("rule", "printer", "names", "edit", "replacement"), [
    ("G003", "a1", ("air", "bed"), "Z10.2", "Z0.2"),
    ("G008", "p2s", ("zero", "valid"), "density = 0", "density = 1.24"),
])
def test_replay_matches_real_stdio(tmp_path, monkeypatch, rule, printer, names, edit, replacement):
    targets = [CASES / f"{name}.gcode" for name in names]
    assert targets[0].read_bytes().replace(edit.encode(), replacement.encode(), 1) == targets[1].read_bytes()
    out = tmp_path / "my reports"
    cache = feedback.cache_dir() / feedback.LAST_CHECK_FILE
    cache.write_bytes(b"keep")
    args = [] if rule == "G003" else ["--pair", *targets, "--printer", printer, "--rule", rule, "--metric", "gcode.filament_g"]
    # An inherited source checkout must not shadow the installation selected for replay.
    (tmp_path / "printlint.py").write_text("raise RuntimeError('wrong import')\n")
    with monkeypatch.context() as patch:
        patch.setenv("PYTHONPATH", str(tmp_path))
        proc = subprocess.run([sys.executable, "-I", SCRIPT, EXE, *args, "--save", out], cwd=tmp_path, capture_output=True, timeout=180)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert cache.read_bytes() == b"keep"
    text = proc.stdout.decode()
    assert "exit=1" in text and "exit=0" in text and f"{rule} FAIL -> PASS" in text
    if rule == "G003":
        assert "value 1.0 -> 0.0" in text and "limit=0.0" in text and "10.2" in text
    else:
        assert "gcode.filament_g null -> 0.01" in text

    calls = [("printlint_check", {"target": str(target), "printer": printer, "strict": True}) for target in targets]
    _, results = mcp_session([str(EXE), "mcp"], tmp_path, __version__, calls)
    for label, call in zip(("before", "after"), results, strict=True):
        report = json.loads((out / f"{label}.json").read_bytes())
        assert report == mcp_result(call, label)
        assert report["passed"] is (label == "after")
        (finding,) = [row for row in report["findings"] if row["rule"] == rule]
        assert finding["ok"] is report["passed"]
        assert (finding.get("plain") or finding["message"]) in text


def _report(*rows):
    return Report(list(rows)).to_dict(strict=True)


def _respond(monkeypatch, *reports):
    """Supply wire results for branches that a healthy installed CLI cannot produce."""
    replies = iter(reports)

    def run(argv, **kwargs):
        if argv[1] == "--version":
            return subprocess.CompletedProcess(argv, 0, b"printlint 0.7.0")
        result = next(replies)
        if isinstance(result, tuple):
            code, payload = result
        else:
            code, payload = int(not result["passed"]), json.dumps(result).encode()
        return subprocess.CompletedProcess(argv, code, payload, b"bad settings")

    monkeypatch.setattr(subprocess, "run", run)


def test_wrong_verdict_missing_rule_and_unrelated_failures(monkeypatch, capsys):
    # Neither the overall verdict nor a reason mentioning the rule establishes its result.
    passed = Finding("G003", True, "FAIL G003")
    failed = Finding("G003", False, "PASS G003")
    unrelated = Finding("G002", False, "G003")
    _respond(monkeypatch, _report(unrelated, passed), _report(failed), _report(unrelated), _report(passed, unrelated))
    assert replay([str(EXE), "--compare", str(EXE)]) == 1
    text = capsys.readouterr().out
    assert "expected FAIL, actual PASS [UNEXPECTED]" in text
    assert "expected PASS, actual FAIL [UNEXPECTED]" in text
    assert "actual ABSENT [UNEXPECTED]" in text
    assert "G003 expected PASS, actual PASS [UNEXPECTED strict FAIL]" in text


def test_unknown_rule_cannot_match_a_summary_field(monkeypatch, capsys):
    _respond(monkeypatch, _report(Finding("G003", False, "strict")), _report(Finding("G003", True, "strict")))
    assert replay([str(EXE), "--rule", "strict"]) == 1
    assert capsys.readouterr().out.count("actual ABSENT") == 2


def test_missing_metric_differs_from_a_null_measurement(monkeypatch, capsys):
    _respond(monkeypatch, _report(Finding("G008", False, "density")))
    assert replay([str(EXE), "--rule", "G008", "--metric", "gcode.filament_g"]) == 2
    assert "missing metrics.gcode.filament_g" in capsys.readouterr().err


def test_refuses_to_replace_saved_evidence(tmp_path):
    original = tmp_path / "before.json"
    original.write_bytes(b"previous run")
    assert replay([str(EXE), "--save", str(tmp_path)]) == 2
    assert original.read_bytes() == b"previous run"


def test_warning_is_a_finding_even_when_checks_is_empty(monkeypatch, capsys):
    def gap(n, words):
        return _report(Finding("A002", n <= 3, words, value=n, limit=3, severity="warning", tier=3))

    _respond(monkeypatch, gap(4, "far"), gap(3, "near"), gap(4, "rewritten"), gap(2, "rewritten"))
    assert replay([str(EXE), "--rule", "A002", "--compare", str(EXE)]) == 0
    text = capsys.readouterr().out
    assert "before across installs: no change" in text
    assert "after across installs: value 3 -> 2" in text


def test_repeated_findings_track_the_plate_even_if_rows_move(monkeypatch, capsys):
    def plate(number, ok):
        return Finding("G008", ok, "slot", f"job.gcode.3mf:plate_{number}")

    a, b = plate(1, True), plate(2, False)
    _respond(monkeypatch, _report(a, b), _report(b, a), _report(b, a), _report(plate(1, False), plate(2, True)))
    assert replay([str(EXE), "--rule", "G008", "--expect", "fail", "fail", "--compare", str(EXE)]) == 0
    text = capsys.readouterr().out
    assert "before across installs: no change" in text
    assert "after across installs: no change" not in text
    assert "plate_1" in text and "plate_2" in text


@pytest.mark.parametrize(("code", "payload"), [
    (0, b"{}"), (1, b"not JSON"), (2, b""), (1, b'{"passed":false, "passed":true}'),
])
def test_invalid_response_is_not_a_lint_failure(monkeypatch, capsys, code, payload):
    _respond(monkeypatch, (code, payload))
    assert replay([str(EXE)]) == 2
    assert "replay error" in capsys.readouterr().err


@pytest.mark.parametrize("fault", ["exit", "passed", "checks", "ok", "value", "location", "warning-count", "sentinel"])
def test_inconsistent_or_malformed_report(monkeypatch, fault):
    report = _report(Finding("G000" if fault == "sentinel" else "G003", False, "unavailable"))
    if fault == "passed":
        report["passed"] = True
    elif fault == "checks":
        report["checks"] = {}
    elif fault == "warning-count":
        report["warnings"] = 1
    elif fault in ("ok", "location", "value"):
        report["findings"][0][fault] = {"ok": 0, "location": [0], "value": float("nan")}[fault]
    _respond(monkeypatch, (0 if fault == "exit" else 1, json.dumps(report).encode()))
    assert replay([str(EXE)]) == 2
