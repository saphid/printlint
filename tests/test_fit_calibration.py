"""Offline fixtures only. Even the operator input path is exercised with simulated answers."""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from pathlib import Path

import pytest

from printlint.calibration import FitReport
from printlint.fit_sample import Setup, add, apply, create, inspect, recommend, record, relocate, report
from printlint.fit_sample.__main__ import main
from printlint.profiles import resolve_profile
from printlint.project import project

SETUP = Setup("p1s", "P1S unit A", "PETG HF blue", 0.4, "Standard 0.20", material_base="petg")
FLAGS = [
    "--printer", SETUP.printer, "--machine", SETUP.machine, "--nozzle", "0.4",
    "--material", SETUP.material, "--material-base", "petg", "--process", SETUP.process,
]


@pytest.fixture(scope="module")
def box(tmp_path_factory):
    root = tmp_path_factory.mktemp("box") / "original"
    result = project(str(root), request="box with lid inside 80x50x25 mm", printer="p1s")
    assert result["geometry_strict"]
    return root


@pytest.fixture
def pair(tmp_path, box):
    source = shutil.copytree(box, tmp_path / "full box")
    trial = tmp_path / "fit trial"
    create(source, trial, SETUP)
    return source, trial


def snapshot(folder: Path) -> dict[Path, bytes]:
    return {file.relative_to(folder): file.read_bytes() for file in folder.rglob("*") if file.is_file()}


def test_profile_references_keep_defaults_and_saved_metrics(tmp_path):
    fallback, named = resolve_profile(), resolve_profile("p1s", "petg")
    assert fallback.clearance_source == "generic" and named.clearance_source == "preset"
    assert fallback.to_dict() == named.to_dict()
    assert "clearance_source" not in named.to_dict()
    assert named.min_clearance_mm == 0.25
    assert resolve_profile("generic", "pla").clearance_source == "generic"
    profile = tmp_path / "custom.toml"
    profile.write_text('[material]\nbase="petg"\nmin_clearance_mm=0.32\n')
    custom = resolve_profile(profile_file=profile)
    assert custom.clearance_source == "preset" and custom.min_clearance_mm == 0.32
    assert resolve_profile(min_clearance_mm=0.4).clearance_source == "preset"


def test_operator_flow_moves_folder_and_revises_only_the_gap(box, tmp_path, capsys):
    source = shutil.copytree(box, tmp_path / "original")
    before = snapshot(source)
    trial, moved, output = tmp_path / "trial", tmp_path / "moved trial", tmp_path / "revision"

    def command(action, folder, *args):
        return main([action, str(source), str(folder), *args, *FLAGS])

    assert command("create", trial) == 0
    initial = inspect(source, trial)
    assert set(initial["lids"]) == {"C"}
    assert "PLA limits" in capsys.readouterr().out
    assert command("recommend", trial, "--json") == 1
    pending = json.loads(capsys.readouterr().out)
    assert pending["evidence"] == "preset" and pending["recommendation"] is None
    assert pending["reference"] == {"source": "preset", "material": "petg", "min_clearance_mm": 0.25}
    assert pending["geometry_material"] == "pla"
    assert command("add", trial, "D") == 0
    assert command("add", trial, "E") == 0
    assert command("report", trial, "E=loose", "C=tight", "D=fits", "--origin", "operator") == 0
    reported = inspect(source, trial)
    assert reported["choice"] == "D"
    trial.rename(moved)
    with pytest.raises(ValueError, match="relocate"):
        recommend(source, moved, SETUP)
    assert command("relocate", moved, "--from", str(trial)) == 0
    restored = inspect(source, moved)
    assert {key for key in reported if reported[key] != restored[key]} == {"location", "binding"}
    assert command("recommend", moved) == 0
    text = capsys.readouterr().out
    assert "Evidence: operator-reported" in text and "Evidence: measured" not in text
    assert "operator's fit report" in text and "lid D's nominal design gap" in text
    assert "0.35 mm per side, 0.7 mm total" in text and "apply" in text
    assert "No physical dimensions or full-size fit verified" in text
    assert command("recommend", moved, "--json") == 0
    advice = json.loads(capsys.readouterr().out)
    assert advice == recommend(source, moved, SETUP)
    assert advice["setup"] == initial["setup"] and advice["trial_id"] == initial["trial_id"]
    assert advice["design_sha256"] == initial["design"]["design.json"]
    assert advice["report"] == {"origin": "operator", "outcomes": {"C": "tight", "D": "fits", "E": "loose"}}
    assert advice["recommendation"] == {"lid": "D", "per_side_mm": 0.35, "total_mm": 0.7}
    assert advice["synthetic_preview"] is None
    assert advice["nominal_per_side_mm"] == 0.3 and advice["evidence"] == "operator_reported"
    evidence = snapshot(moved)
    assert command("apply", moved, str(output)) == 0
    revised = project(str(output))
    assert revised["design"] == json.loads(before[Path("design/design.json")]) | {"clearance_mm": 0.35}
    assert revised["lateral_gap_mm"] == pytest.approx(0.35, abs=1e-5)
    assert revised["status"] == "vendor-handoff" and revised["geometry_strict"] and revised["jobs"] == {}
    assert revised["operator"] == {"printed": False, "fit": "pending", "counts": {"body": [0, 0], "lid": [0, 0]}}
    assert snapshot(source) == before and snapshot(moved) == evidence
    assert resolve_profile("p1s", "petg").min_clearance_mm == 0.25
    with pytest.raises(ValueError):
        recommend(output, moved, SETUP)


def test_synthetic_results_cannot_promote_or_apply(pair, tmp_path, capsys):
    source, trial = pair
    args = [str(source), str(trial)]
    assert main(["report", *args, "C=fits", "--origin", "synthetic", *FLAGS]) == 0
    assert inspect(source, trial)["choice"] == "none"
    assert main(["recommend", *args, *FLAGS]) == 1
    assert "Synthetic preview only" in capsys.readouterr().out
    advice = recommend(source, trial, SETUP)
    assert advice["evidence"] == "synthetic" and advice["recommendation"] is None
    assert advice["synthetic_preview"] == {"lid": "C", "per_side_mm": 0.3, "total_mm": 0.6}
    before = snapshot(trial)
    with pytest.raises(ValueError, match="Synthetic"):
        apply(source, trial, SETUP, tmp_path / "no")
    with pytest.raises(ValueError, match="already recorded"):
        report(source, trial, SETUP, {"C": "fits"}, origin="operator")
    with pytest.raises(ValueError, match="already recorded"):
        record(source, trial, SETUP, "C")
    assert not (tmp_path / "no").exists() and snapshot(trial) == before


@pytest.mark.parametrize(("outcomes", "explanation"), [
    ({"C": "tight"}, "larger gap"),
    ({"D": "loose"}, "smaller gap"),
    ({"C": "tight", "D": "loose"}, "No lid"),
    ({"C": "mixed", "D": "fits"}, "Inconsistent"),
    ({"C": "fits", "D": "tight"}, "Inconsistent"),
    ({"C": "loose", "D": "fits"}, "Inconsistent"),
    ({"C": "fits", "D": "fits"}, "Several"),
])
def test_insufficient_or_inconsistent_results_never_guess(outcomes, explanation):
    lids = {"C": {"per_side_mm": 0.28}, "D": {"per_side_mm": 0.33}}
    selected, reason = FitReport("operator", outcomes).select(lids)
    assert selected is None and explanation in reason


def test_unsuitable_trial_keeps_evidence_and_cannot_be_applied(pair, tmp_path):
    source, trial = pair
    add(source, trial, SETUP, "D")
    state = report(source, trial, SETUP, {"C": "fits", "D": "tight"}, origin="operator")
    assert state["choice"] == "none"
    advice = recommend(source, trial, SETUP)
    assert advice["evidence"] == "operator_reported"
    assert advice["report"] == state["report"] and advice["recommendation"] is None
    with pytest.raises(ValueError, match="Inconsistent"):
        apply(source, trial, SETUP, tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_nondefault_nominal_gap_is_not_clamped_to_the_material_reference(box, tmp_path):
    source, trial = tmp_path / "narrower", tmp_path / "test"
    project(str(source), source=str(box), clearance=0.28)
    setup = replace(SETUP, material="PETG", material_base=None)
    create(source, trial, setup)
    add(source, trial, setup, "B")
    report(source, trial, setup, {"C": "loose", "B": "fits"}, origin="operator")
    advice = recommend(source, trial, setup)
    assert advice["nominal_per_side_mm"] == 0.28
    assert advice["reference"] == {"source": "preset", "material": "petg", "min_clearance_mm": 0.25}
    assert advice["recommendation"] == {"lid": "B", "per_side_mm": 0.23, "total_mm": 0.46}
    assert "below the material reference" in advice["reason"]
    assert "No physical dimensions" in advice["scope"]


def test_changed_setup_source_and_duplicate_move_refused(pair, tmp_path, capsys):
    source, trial = pair
    wrong = [replace(SETUP, **edit) for edit in (
        {"printer": "mk4"}, {"nozzle_mm": 0.6}, {"machine": "P1S unit B"}, {"material": "PETG HF red"},
        {"process": "Draft 0.28"}, {"material_base": "pla"}, {"material_base": None},
    )]
    for setup in wrong:
        with pytest.raises(ValueError, match="Setup changed"):
            report(source, trial, setup, {"C": "fits"}, origin="operator")
    report(source, trial, SETUP, {"C": "fits"}, origin="operator")
    before = snapshot(trial)
    output = tmp_path / "no"
    for setup in wrong:
        with pytest.raises(ValueError, match="Setup changed"):
            recommend(source, trial, setup)
        with pytest.raises(ValueError, match="Setup changed"):
            apply(source, trial, setup, output)
    with pytest.raises(SystemExit, match="2"):
        main(["recommend", str(source), str(trial), "--json", *["0.6" if v == "0.4" else v for v in FLAGS]])
    error = capsys.readouterr()
    assert "Setup changed" in error.err and not error.out
    other = tmp_path / "other box"
    project(str(other), source=str(source), width=55)
    for foreign in (other, shutil.copytree(source, tmp_path / "duplicate")):
        with pytest.raises(ValueError):
            recommend(foreign, trial, SETUP)
    copy = shutil.copytree(trial, tmp_path / "copy")
    with pytest.raises(ValueError, match="still exists"):
        relocate(source, copy, SETUP, trial)
    with pytest.raises(ValueError):
        relocate(source, copy, SETUP, tmp_path / "wrong old path")
    with pytest.raises(ValueError):
        relocate(source, copy, wrong[0], trial)
    assert snapshot(trial) == snapshot(copy) == before and not output.exists()


def test_bad_or_partial_reports_and_duplicate_flags_do_not_seal(pair):
    source, trial = pair
    for origin, outcomes in (
        ("operator", {}), ("unknown", {"C": "fits"}), ("operator", {"D": "fits"}), ("operator", {"C": "fit"}),
        ("operator", {"C": 0.32}), ("operator", {"C": True}), ("operator", {"C": []}), ("operator", None),
    ):
        with pytest.raises(ValueError):
            report(source, trial, SETUP, outcomes, origin=origin)
    for invalid in (
        ["C=fits"], ["C=fits", "--origin", "operator", "--origin", "synthetic"],
        ["C=fits", "C=tight", "--origin", "operator"], ["C", "--origin", "operator"],
        ["C=fits", "--origin", "operator", "--material-base", "petg"],
    ):
        with pytest.raises(SystemExit, match="2"):
            main(["report", str(source), str(trial), *invalid, *FLAGS])
    assert inspect(source, trial)["choice"] is None
    with pytest.raises(ValueError):
        replace(SETUP, material="PLA")


def test_rejected_move_leaves_pending_copy_untouched(pair, tmp_path):
    source, trial = pair
    copy = shutil.copytree(trial, tmp_path / "unreported")
    before = snapshot(copy)
    with pytest.raises(ValueError, match="still exists"):
        relocate(source, copy, SETUP, trial)
    assert snapshot(copy) == before
    loop = tmp_path / "loop"
    try:
        loop.symlink_to(loop, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks unavailable")
    with pytest.raises(ValueError, match="still exists"):
        relocate(source, copy, SETUP, loop)
    assert snapshot(copy) == before


def test_changed_outcome_origin_and_sample_files_block_recommendation_and_relocation(pair, tmp_path):
    source, trial = pair
    state = report(source, trial, SETUP, {"C": "fits"}, origin="synthetic")
    path = trial / "trial.json"
    raw = path.read_bytes()
    for damaged in (
        raw.replace(b'"synthetic"', b'"operator"'), raw.replace(b'"fits"', b'"tight"'),
        raw.replace(b'"outcomes":', b'"outcomes": {}, "outcomes":'),
        *(json.dumps(state | {"report": value}).encode() for value in (None, [], {}, {"origin": "operator", "outcomes": []})),
    ):
        path.write_bytes(damaged)
        with pytest.raises(ValueError):
            recommend(source, trial, SETUP)
    path.write_bytes(raw)
    moved = trial.rename(tmp_path / "moved")
    for artifact in (moved / state["body"], moved / state["lids"]["C"]["file"], source / "design/body.stl"):
        original = artifact.read_bytes()
        artifact.write_bytes(original + b"!")
        with pytest.raises(ValueError):
            relocate(source, moved, SETUP, trial)
        assert (moved / "trial.json").read_bytes() == raw
        artifact.write_bytes(original)
    relocate(source, moved, SETUP, trial)
    (moved / state["body"]).unlink()
    with pytest.raises(ValueError):
        recommend(source, moved, SETUP)


def test_legacy_label_is_not_guessed_or_reclassified_as_measured(box, tmp_path):
    trial = tmp_path / "old"
    setup = replace(SETUP, material_base=None)
    initial = create(box, trial, setup)
    assert initial["format"] == "printlint.fit-sample-1" and "material_base" not in initial["setup"]
    assert recommend(box, trial, setup)["evidence"] == "generic"
    moved = trial.rename(tmp_path / "moved")
    relocate(box, moved, setup, trial)
    add(box, moved, setup, "B")
    record(box, moved, setup, "B")
    advice = recommend(box, moved, setup)
    assert advice["reference"] == {"source": "generic", "material": "pla", "min_clearance_mm": 0.2}
    assert advice["evidence"] == "preference" and advice["report"] is None
    assert advice["recommendation"] == {"lid": "B", "per_side_mm": 0.25, "total_mm": 0.5}
