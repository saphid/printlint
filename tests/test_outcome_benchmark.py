"""Verify the public labels from the supplied dimensions and moves, before running either CLI."""

import json
import re
import shutil
import subprocess
import sys
import sysconfig
import tomllib
from pathlib import Path

import pytest
import trimesh

BENCHMARK = Path(__file__).resolve().parents[1] / "benchmarks"
PUBLIC = BENCHMARK / "public"


def _mesh(path):
    mesh = trimesh.load_mesh(path)
    assert mesh.is_volume
    return mesh


def _has_defect(risk, path):
    if risk == "fit":
        brief = tomllib.loads((path.parent / "brief.toml").read_text())
        assert brief["probes"] == [{"type": "dims", "max_z_mm": 6}]
        height = _mesh(path).extents[2]
        assert height in (5.6, 6.4)
        return height > 6
    if risk == "assembly":
        manifest = json.loads((path / "submission.json").read_text())
        boxes = []
        for instance in manifest["assembly_instances"]:
            mesh = _mesh(path / instance["file"])
            assert mesh.volume == pytest.approx(mesh.bounding_box.volume)
            boxes.append(mesh.bounds + instance["translate_mm"])
        left, right, slider = boxes
        assert left[1, 0] == 0 and slider[0, 0] == 0.5
        assert slider[1, 0] == 12.5 and right[0, 0] in (11.5, 13)
        assert (slider[:, 1:] == [[5, 0], [25, 4]]).all()
        assert (right[:, 1:] == [[0, 0], [30, 4]]).all()
        return slider[1, 0] > right[0, 0]
    if risk == "local_wall":
        mesh = _mesh(path)
        rib = mesh.vertices[mesh.vertices[:, 2] == 5]
        assert {tuple(point) for point in rib - [0, 0, 2]} <= {tuple(point) for point in mesh.vertices}
        assert len(rib) == 4 and set(rib[:, 0]) == {17, 23}
        assert set(rib[:, 1]) in ({14.6, 15.4}, {14.2, 15.8})
        return max(rib[:, 1]) - min(rib[:, 1]) < 1.2
    text = path.read_text()
    if risk == "layer_loss":
        heights = re.findall(r"^G1 X40 Y40 Z([\d.]+) F600$", text, re.MULTILINE)
        assert text.count("G1 X60 E0.7\nG1 Y60 E0.7\nG1 X40 E0.7\nG1 Y40 E0.7\n") == len(heights)
        layers = list(map(float, heights))
        assert layers in ([0.2, 0.4, 1.0, 1.2], [0.2, 0.4, 0.6, 0.8, 1.0, 1.2])
        return len(layers) != 6
    assert risk == "material"
    (material,) = re.findall(r"^; filament_type = (\w+)$", text, re.MULTILINE)
    assert material in ("PLA", "PETG")
    return material != "PLA"


def test_public_pairs_have_independent_labels():
    corpus = json.loads((PUBLIC / "cases.json").read_text())
    assert corpus["physical_status"] == "untested"
    assert {pair["risk"] for pair in corpus["pairs"]} == {"fit", "assembly", "local_wall", "layer_loss", "material"}
    seen = set()
    for pair in corpus["pairs"]:
        for label in ("defect", "control"):
            path = PUBLIC / pair[label]["input"]
            assert path not in seen
            seen.add(path)
            assert bool(_has_defect(pair["risk"], path)) == (label == "defect"), path
    assert (PUBLIC / "shim/pla.gcode").read_text().replace("PLA", "PETG") == (PUBLIC / "shim/petg.gcode").read_text()


@pytest.fixture(scope="module")
def installed_report(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("benchmark")
    exe = shutil.which("printlint", path=sysconfig.get_path("scripts")) or shutil.which("printlint")
    assert exe
    result = subprocess.run(
        [sys.executable, "-I", str(BENCHMARK / "run.py"), "--printlint", exe, "--prusa-slicer", str(tmp_path / "absent"), "--json"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stderr or result.stdout
    return json.loads(result.stdout)


def test_benchmark_from_outside_the_checkout(installed_report):
    report = installed_report
    assert report["physical_status"] == "untested"
    assert not report["regressions"]
    by_risk = report["by_risk"]
    assert by_risk["fit"]["prusa_slicer"]["unavailable"] == 2
    assert by_risk["assembly"]["prusa_slicer"]["unsupported"] == 2
    for risk, tools in by_risk.items():
        assert tools["printlint"]["coverage"] == "2/2"
        assert tools["printlint"]["cleared"] == 1
        if risk in {"fit", "assembly", "material"}:
            assert tools["printlint"]["detected"] == 1
    cases = {row["input"]: row for row in report["cases"]}
    assert set(report["known_misses"]) == {name for name, row in cases.items() if row["printlint"]["outcome"] == "missed"}
    assert cases["shim/petg.gcode"]["printlint"]["severity"] == "warning"
    assert cases["guide/tight"]["printlint"]["value"] == 80
    assert cases["collar/gap.gcode"]["printlint"]["layer_count"] == 4


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(BENCHMARK.parent))
    from benchmarks import run

    return run


def test_partial_corpus_cannot_pass(runner, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "PUBLIC", tmp_path)
    (tmp_path / "cases.json").write_text('{"pairs":[]}')
    with pytest.raises(ValueError, match="risk"):
        runner.benchmark(None, None)


def test_unavailable_printlint_fails_including_known_misses(runner, tmp_path, monkeypatch, capsys):
    missing = str(tmp_path / "absent")
    monkeypatch.setattr(sys, "argv", ["run.py", "--json", "--printlint", missing, "--prusa-slicer", missing])
    assert runner.main() == 1
    report = json.loads(capsys.readouterr().out)
    assert not report["known_misses"]
    assert len(report["regressions"]) == len(report["cases"]) == 10
    for tools in report["by_risk"].values():
        assert tools["printlint"]["coverage"] == "0/2"
        assert tools["printlint"]["unavailable"] == 2


@pytest.mark.parametrize(
    ("replay", "unexpected", "outcome"),
    [
        ("stop/low.obj", "stop/high.obj", "missed"),
        ("stop/high.obj", "stop/low.obj", "false_alarm"),
    ],
)
def test_replay_one_prediction_for_both_stops_fails(
    runner,
    installed_report,
    monkeypatch,
    capsys,
    replay,
    unexpected,
    outcome,
):
    observations = {row["input"]: row for row in installed_report["cases"]}

    def replay_predictions(work, pair, sample, printlint, prusa):
        row = observations[replay if pair["risk"] == "fit" else sample["input"]]
        return {name: {"decision": row[name]["decision"]} for name in ("printlint", "prusa_slicer")}

    monkeypatch.setattr(runner, "evaluate", replay_predictions)
    monkeypatch.setattr(runner, "version", lambda *args: "replay")
    monkeypatch.setattr(sys, "argv", ["run.py", "--json"])
    assert runner.main() == 1
    broken = json.loads(capsys.readouterr().out)
    assert broken["regressions"] == [unexpected]
    assert broken["by_risk"]["fit"]["printlint"][outcome] == 1


@pytest.mark.parametrize(
    ("rule", "findings"),
    [
        ("dims", [{"rule": "P003", "ok": False}]),
        ("P006", [{"rule": "P006", "ok": False, "message": "wall unmeasured", "severity": "error", "value": None}]),
        ("G008", [{"rule": "G008", "ok": False, "message": "printer mismatch", "severity": "warning"}]),
    ],
)
def test_unrelated_and_unmeasured_failures_are_unknown(runner, monkeypatch, rule, findings):
    report = {"passed": False, "findings": findings, "metrics": {"gcode": {"filaments": [{"type": "PLA"}]}}}
    monkeypatch.setattr(runner, "invoke", lambda *args: subprocess.CompletedProcess([], 1, json.dumps(report)))
    result = runner.observe("printlint", [], None, runner.read_finding, rule)
    assert result["decision"] == "unknown"
    counts = runner.summarize([{"label": "defect", "tool": {"outcome": runner.outcome("defect", result["decision"])}}], "tool")
    assert counts["unknown"] == 1 and counts["coverage"] == "0/1"
    assert counts["missed"] == counts["detected"] == 0


@pytest.mark.parametrize(
    "output",
    [
        "not JSON",
        '{"passed":true,"findings":[{"rule":"dims","part":"part.obj","ok":true,"message":"x","severity":"error","value":NaN}]}',
        '{"passed":true,"findings":[{"rule":"dims","part":"part.obj","ok":false,"message":"x","severity":"error"}]}',
    ],
)
def test_malformed_and_inconsistent_output_is_unknown(runner, monkeypatch, output):
    monkeypatch.setattr(runner, "invoke", lambda *args: subprocess.CompletedProcess([], 0, output))
    assert runner.observe("printlint", [], None, runner.read_finding, "dims")["decision"] == "unknown"


@pytest.mark.parametrize(
    ("output", "decision"),
    [
        ("size_z = 6.400000\n", "flag"),
        ("size_z = 5.600000\n", "clear"),
        ("size_z = nan\n", "unknown"),
        ("size_z = 6.4\nsize_z = 5.6\n", "unknown"),
        ("", "unknown"),
    ],
)
def test_prusa_info_needs_one_measured_height(runner, monkeypatch, output, decision):
    monkeypatch.setattr(runner, "invoke", lambda *args: subprocess.CompletedProcess([], 0, output))
    result = runner.observe("prusa-slicer", [], None, runner.read_height, 6)
    assert result["decision"] == decision
