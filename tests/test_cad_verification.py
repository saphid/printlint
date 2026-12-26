"""CAD brief validation, probe targeting, rebuild drift and submission accounting."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import trimesh

from printlint import check, load_brief, load_submission
from printlint.cli import main
from printlint.mcp_server import handle_message
from printlint.spec import SpecError

BRIEF = {"title": "Block", "request": "A test block", "archetype": "structural"}
HOLES = {"type": "hole_pattern", "pitch_mm": [12], "dia_min": 3, "dia_max": 4}
SWEEP = {"type": "sweep_clearance", "role": "lid", "translate_mm": [0, 0, -5]}


def _brief(root: Path, probes: object) -> Path:
    path = root / "brief.json"
    path.write_text(json.dumps({**BRIEF, "probes": probes}), encoding="utf-8")
    return path


def _block(path: Path, dims=(20, 20, 10)) -> None:
    trimesh.creation.box(dims).apply_translation([0, 0, dims[2] / 2]).export(path)


@pytest.mark.parametrize("probes", [None, {}, "dims", [None], [[]], [{}], [{"type": 42}]])
def test_malformed_probe_container_is_a_brief_error(tmp_path, probes):
    with pytest.raises(SpecError, match="probes"):
        load_brief(_brief(tmp_path, probes))


def test_singular_probe_table_does_not_disable_verification(tmp_path):
    brief = tmp_path / "brief.toml"
    brief.write_text('title="Test"\nrequest="Test"\narchetype="structural"\n[[probe]]\ntype="dims"\nmin_z_mm=80\n')
    with pytest.raises(SpecError, match=r"\[\[probes\]\]"):
        load_brief(brief)


@pytest.mark.parametrize(
    "probe, field",
    [
        ({"type": "dimension"}, "type"),
        ({"type": "dims"}, "min_z_mm"),
        ({"type": "dims", "min_height_mm": 80}, "min_height_mm"),
        ({"type": "dims", "role": " ", "min_z_mm": 3}, "role"),
        ({"type": "dims", "role": None, "min_z_mm": 3}, "role"),
        ({"type": "dims", "max_dims_mm": [10, 20]}, "max_dims_mm"),
        ({"type": "dims", "min_dims_mm": [1, 2, 3, 4]}, "min_dims_mm"),
        ({"type": "dims", "min_dims_mm": [1, 20, 8], "max_dims_mm": [10, 12, 9]}, "min_dims_mm"),
        ({"type": "dims", "min_x_mm": 5, "max_x_mm": 4}, "max_x_mm"),
        ({"type": "dims", "max_y_mm": "30"}, "max_y_mm"),
        ({"type": "dims", "min_z_mm": 10**400}, "min_z_mm"),
        ({"type": "dims", "max_dims_mm": [1, True, 3]}, "max_dims_mm"),
        ({"type": "hole_pattern", "pitch_mm": [12, 12]}, "dia_min"),
        ({**HOLES, "pitch_mm": []}, "pitch_mm"),
        ({**HOLES, "pitch_mm": [1, 2, 3]}, "pitch_mm"),
        ({**HOLES, "pitch_mm": [0]}, "pitch_mm"),
        ({**HOLES, "dia_min": 5}, "dia_min"),
        ({**HOLES, "tol_mm": -1}, "tol_mm"),
        ({**HOLES, "recess_dia_min": 6}, "recess_depth_min"),
        ({**HOLES, "recess_depth_min": 1}, "recess_dia_min"),
        ({**HOLES, "recess_dia_min": 4, "recess_depth_min": 1}, "recess_dia_min"),
        ({"type": "top_rest", "min_width_mm": 20}, "min_len_mm"),
        ({"type": "top_rest", "min_len_mm": 10, "min_width_mm": 5, "max_flat_frac": 1.1}, "max_flat_frac"),
        ({"type": "curved_face", "face": "+y"}, "radius_mm"),
        ({"type": "curved_face", "face": "top", "radius_mm": 5}, "face"),
        ({"type": "curved_face", "bend_axis": "z", "radius_mm": 5}, "bend_axis"),
        ({"type": "curved_face", "bend_axis": "u", "radius_mm": 5}, "bend_axis"),
        ({"type": "curved_face", "min_sagitta_mm": 2, "tol_frac": 0.1}, "radius_mm"),
        ({"type": "curved_face", "max_sagitta_mm": 1, "min_sagitta_mm": 2}, "min_sagitta_mm"),
        ({"type": "curved_face", "radius_mm": 10, "tol_frac": float("inf")}, "tol_frac"),
        ({"type": "cavity"}, "min_size_mm"),
        ({"type": "cavity", "min_size_mm": [2, 3, 0]}, "min_size_mm"),
        ({"type": "cavity", "min_size_mm": [3, 2, 1], "tol_mm": 1}, "tol_mm"),
        ({"type": "clearance", "min_mm": 0.4, "max_mm": 0.2}, "min_mm"),
        ({"type": "clearance", "min_mm": 3}, "max_mm"),
        ({"type": "clearance", "other_role": "tray"}, "role"),
        ({"type": "clearance", "role": "lid", "other_role": "lid"}, "other_role"),
        ({"type": "sweep_clearance", "role": "lid"}, "translate_mm"),
        ({**SWEEP, "translate_mm": [0, 0, 0]}, "translate_mm"),
        ({**SWEEP, "pivot_mm": [1, 2, 3]}, "rotate_deg"),
        ({**SWEEP, "rotate_deg": [0, 1]}, "rotate_deg"),
        ({**SWEEP, "translate_mm": [0, float("nan"), 5]}, "translate_mm"),
        ({**SWEEP, "steps": 1}, "steps"),
        ({**SWEEP, "steps": 51}, "steps"),
        ({**SWEEP, "steps": 3.5}, "steps"),
        ({**SWEEP, "min_clearance_mm": -0.1}, "min_clearance_mm"),
        ({**SWEEP, "against_roles": []}, "against_roles"),
        ({**SWEEP, "against_roles": ["lid"]}, "against_roles"),
        ({**SWEEP, "against_roles": [" "]}, "against_roles"),
    ],
)
def test_invalid_probe_identifies_index_and_field(tmp_path, probe, field):
    with pytest.raises(SpecError) as error:
        load_brief(_brief(tmp_path, [HOLES, probe]))
    assert "probes[1]" in str(error.value) and field in str(error.value)


def test_typo_is_a_config_error_not_a_lint_pass_or_traceback(tmp_path, capsys):
    block = tmp_path / "part.stl"
    _block(block)
    brief = tmp_path / "brief.toml"
    header = 'title="Test"\nrequest="Test"\narchetype="structural"\n[[probes]]\ntype="dims"\n'
    brief.write_text(header + "min_height_mm=80", encoding="utf-8")
    assert main(["check", str(block), "--brief", str(brief), "--strict", "--json"]) == 2
    error = capsys.readouterr().err
    assert "probes[0]" in error and "min_height_mm" in error and "min_z_mm" in error
    brief.write_text(header + "min_z_mm=80", encoding="utf-8")
    assert not check(block, brief).by_check["dims"]


def test_missing_diameter_is_an_actionable_mcp_error(tmp_path):
    brief = _brief(tmp_path, [{"type": "hole_pattern", "pitch_mm": [5]}])
    arguments = {"target": str(tmp_path / "part.stl"), "brief": str(brief)}
    params = {"name": "printlint_check", "arguments": arguments}
    response = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
    assert response["result"]["isError"]
    error = json.loads(response["result"]["content"][0]["text"])["error"]
    assert "probes[0]" in error and "hole_pattern" in error and "dia_min" in error


def test_valid_briefs_include_sorted_bounds_axis_limits_and_optional_defaults(tmp_path):
    for path in (Path(__file__).resolve().parents[1] / "examples" / "briefs").glob("*.toml"):
        load_brief(path)
    probes = [
        HOLES,
        {"type": "top_rest", "min_len_mm": 10, "min_width_mm": 2},
        {"type": "curved_face", "face": "+X", "bend_axis": "Y", "max_residual_mm": 0.1},
        {"type": "cavity", "min_size_mm": [5, 6, 7]},
        {"type": "clearance"},
        {**SWEEP, "rotate_deg": [0, -10, 0], "pivot_mm": [-2, 0, 0], "steps": 50, "against_roles": ["tray"]},
    ]
    assert len(load_brief(_brief(tmp_path, probes)).probes) == len(probes)
    _block(tmp_path / "block.stl", (20, 15, 10))
    dims = {"type": "dims", "min_dims_mm": [20, 10, 15], "max_dims_mm": [10, 15, 20], "min_x_mm": 20.04, "max_y_mm": 15}
    assert check(tmp_path / "block.stl", _brief(tmp_path, [dims])).by_check["dims"]
    assert not check(tmp_path / "block.stl", _brief(tmp_path, [{**dims, "min_x_mm": 20.06}])).by_check["dims"]


def test_probes_use_the_requested_part_and_assembled_roles(tmp_path):
    _block(tmp_path / "tray.stl")
    _block(tmp_path / "lid.stl", (20, 20, 3))
    parts = [{"file": "tray.stl", "role": "tray"}, {"file": "lid.stl", "role": "lid"}]
    instances = [{"file": "tray.stl"}, {"file": "lid.stl", "translate_mm": [0, 0, 10.4]}]
    (tmp_path / "submission.json").write_text(json.dumps({"parts": parts, "assembly_instances": instances}), encoding="utf-8")
    dims = {"type": "dims", "min_z_mm": 5}
    with pytest.raises(SpecError, match="role"):
        check(tmp_path, _brief(tmp_path, [dims]))
    assert check(tmp_path, _brief(tmp_path, [{**dims, "role": "tray"}])).by_check["dims"]
    assert not check(tmp_path, _brief(tmp_path, [{**dims, "role": "missing"}])).by_check["dims"]
    gap = {"type": "clearance", "role": "lid", "other_role": "tray", "max_mm": 0.5}
    report = check(tmp_path, _brief(tmp_path, [{**dims, "role": "lid"}, gap, SWEEP]))
    assert not report.by_check["dims"]
    assert report.by_check["clearance"]
    assert not report.by_check["sweep_clearance"]


def test_duplicate_roles_cannot_silently_select_the_first_part(tmp_path):
    _block(tmp_path / "tall.stl")
    _block(tmp_path / "short.stl", (20, 20, 3))
    parts = [{"file": "tall.stl", "role": "leg"}, {"file": "short.stl", "role": "leg"}]
    (tmp_path / "submission.json").write_text(json.dumps({"parts": parts}))
    with pytest.raises(SpecError, match="role.*leg"):
        check(tmp_path, _brief(tmp_path, [{"type": "dims", "role": "leg", "min_z_mm": 8}]))


def test_assembled_clearance_includes_every_instance(tmp_path):
    _block(tmp_path / "tray.stl")
    _block(tmp_path / "cap.stl", (20, 20, 3))
    parts = [{"file": "tray.stl", "role": "tray"}, {"file": "cap.stl", "role": "cap", "quantity": 2}]
    instances = [{"file": "tray.stl"}, {"file": "cap.stl", "translate_mm": [0, 0, 10.4]}]
    manifest = tmp_path / "submission.json"
    brief = _brief(tmp_path, [{"type": "clearance", "role": "tray", "other_role": "cap", "min_mm": 0.25}])
    manifest.write_text(json.dumps({"parts": parts, "assembly_instances": instances}))
    assert not check(tmp_path, brief).by_check["clearance"]
    instances.append({"file": "cap.stl", "translate_mm": [20.1, 0, 0]})
    manifest.write_text(json.dumps({"parts": parts, "assembly_instances": instances}))
    gap = next(finding for finding in check(tmp_path, brief).findings if finding.rule == "clearance")
    assert not gap.ok and gap.value == pytest.approx(0.1)


@pytest.mark.parametrize(
    "origin,gap",
    [(0, gap) for gap in (0.399, 0.401, 0.599, 0.601)]
    + [(origin, gap) for origin in (0, 100, 1000, 10000.1, 10000.9) for gap in (0.3999, 0.4, 0.6, 0.6001)],
)
def test_inclusive_clearance_across_copies(tmp_path, origin, gap):
    _block(tmp_path / "tray.stl")
    _block(tmp_path / "cap.stl")
    parts = [{"file": "tray.stl", "role": "tray"}, {"file": "cap.stl", "role": "cap", "quantity": 2}]
    instances = [
        {"file": "tray.stl", "translate_mm": [origin, 0, 0]},
        {"file": "cap.stl", "translate_mm": [origin + 21, 0, 0]},
        {"file": "cap.stl", "translate_mm": [origin - 20 - gap, 0, 0]},
    ]
    (tmp_path / "submission.json").write_text(json.dumps({"parts": parts, "assembly_instances": instances}))
    profile = tmp_path / "profile.toml"
    profile.write_text("[material]\nmin_clearance_mm=0.4\n")
    brief = _brief(tmp_path, [{"type": "clearance", "role": "tray", "other_role": "cap", "max_mm": 0.6}])
    report = check(tmp_path, brief, profile_file=profile)
    finding = next(row for row in report.findings if row.rule == "clearance")
    assert finding.ok is (0.4 <= gap <= 0.6)
    assert finding.value == gap and f"gap {gap:g} mm" in finding.message


@pytest.mark.parametrize("suffix", [".gcode", ".gcode.3mf"])
@pytest.mark.parametrize("probes, rebuild", [([HOLES], False), ([], True), ([HOLES], True)])
def test_gcode_rejects_cad_checks_before_readback(tmp_path, suffix, probes, rebuild):
    target = tmp_path / ("plate" + suffix)
    target.touch()
    with pytest.raises(SpecError, match="G-code"):
        check(target, _brief(tmp_path, probes) if probes else None, do_rebuild=rebuild)


def test_gcode_accepts_budget_only_brief(tmp_path):
    target = tmp_path / "plate.gcode"
    target.write_text("G28\nM109 S210\nG90\nM83\nG1 X30 Y30 Z0.2 F1200\nG1 X50 E1\nG1 Y50 E1\nG1 X30 E1\nG1 Y30 E1\nM104 S0\nM84\n")
    budget = tmp_path / "budget.json"
    budget.write_text(json.dumps({**BRIEF, "budget": {"max_mass_g": 10}}))
    assert check(target).passed
    assert check(target, budget).passed


@pytest.mark.parametrize("alias", ["part.stl", "./part.stl", "sub/../part.stl"])
def test_duplicate_resolved_paths_require_quantity(tmp_path, alias):
    (tmp_path / "sub").mkdir()
    _block(tmp_path / "part.stl")
    manifest = tmp_path / "submission.json"
    manifest.write_text(json.dumps({"parts": [{"file": "part.stl"}, {"file": alias}]}))
    with pytest.raises(SpecError, match="quantity"):
        load_submission(tmp_path)
    assert not check(tmp_path).by_check["M000"]


def test_quantity_counts_both_instances_for_mass_and_coverage(tmp_path):
    _block(tmp_path / "part.stl")
    brief = tmp_path / "weight.json"
    brief.write_text(json.dumps({**BRIEF, "budget": {"max_mass_g": 3.5}}))
    manifest = tmp_path / "submission.json"
    instances = [{"file": "part.stl"}, {"file": "part.stl", "translate_mm": [20.4, 0, 0]}]
    manifest.write_text(json.dumps({"parts": [{"file": "part.stl", "quantity": 2}], "assembly_instances": instances}))
    single = check(tmp_path / "part.stl", brief)
    pair = check(tmp_path, brief)
    assert single.by_check["S002"] and not pair.by_check["S002"]
    assert pair.metrics["pieces"] == 2 and pair.by_check["A001"]
    assert pair.metrics["est_total_mass_g"] == pytest.approx(2 * single.metrics["est_total_mass_g"], abs=0.1)


@pytest.mark.parametrize("outputs,passed", [
    ([], False),
    (["left/block.stl"], False),
    (["right/block.stl"], False),
    (["left/block.stl", "right/block.stl"], True),
    (["block.stl"], False),
    (["block.stl", "right/block.stl"], True),
    (["block.stl", "left/block.stl"], True),
    (["block.stl", "extra/block.stl", "right/block.stl"], False),
    (["block.stl", "extra/block.stl"], False),
])
@pytest.mark.parametrize("first", ["left/block.stl", "left/../left/block.stl"])
def test_rebuild_matches_each_distinct_output_once(tmp_path, outputs, passed, first):
    parts = [{"file": "left/block.stl"}, {"file": "right/block.stl", "quantity": 2}]
    for part in parts:
        original = tmp_path / part["file"]
        original.parent.mkdir()
        _block(original)
    parts[0]["file"] = first
    (tmp_path / "submission.json").write_text(json.dumps({"parts": parts}))
    # Exercise real filesystem matching without importing trimesh in every child.
    block = trimesh.creation.box((20, 20, 10)).apply_translation((0, 0, 5))
    (tmp_path / "model.py").write_text(
        "from pathlib import Path\n"
        f"block = {block.export(file_type='stl')!r}\n"
        f"for path in {outputs!r}:\n    Path(path).parent.mkdir(exist_ok=True)\n    Path(path).write_bytes(block)\n"
    )
    report = check(tmp_path, do_rebuild=True)
    assert report.metrics["pieces"] == 3
    result = next(row for row in report.findings if row.rule == "M002")
    assert result.ok is passed, result.message
    if not passed:
        if "block.stl" in outputs:
            assert "ambiguous rebuild outputs" in result.message
        else:
            missing = "right/block.stl" if "left/block.stl" in outputs else first
            assert f"rebuild did not produce {missing}" in result.message


@pytest.mark.parametrize("linked", ["right/block.stl", "block.stl"])
def test_rebuild_cannot_count_a_hard_link_as_another_export(tmp_path, linked):
    files = ["left/block.stl", "right/block.stl"]
    for name in files:
        (tmp_path / name).parent.mkdir()
        _block(tmp_path / name)
    (tmp_path / "submission.json").write_text(json.dumps({"parts": [{"file": name} for name in files]}))
    (tmp_path / "model.py").write_text(
        "import os, trimesh\n"
        "trimesh.creation.box((20, 20, 10)).apply_translation((0, 0, 5)).export('left/block.stl')\n"
        f"os.link('left/block.stl', {linked!r})\n"
    )
    result = next(row for row in check(tmp_path, do_rebuild=True).findings if row.rule == "M002")
    assert not result.ok and "right/block.stl" in result.message


@pytest.mark.parametrize(
    "dims, bottom, passed",
    [((20, 16, 10), 0, True), ((20, 16, 10), 0.04, True), ((20, 16, 10), 10, False), ((16, 20, 10), 0, False)],
)
def test_rebuild_compares_ordered_extents_and_z_datum(tmp_path, dims, bottom, passed):
    _block(tmp_path / "part.stl", (20, 16, 10))
    (tmp_path / "model.py").write_text(
        f"import trimesh\npart = trimesh.creation.box({dims!r})\n"
        f"part.apply_translation([0, 0, {bottom} - part.bounds[0, 2]])\npart.export('part.stl')\n",
        encoding="utf-8",
    )
    result = next(finding for finding in check(tmp_path, do_rebuild=True).findings if finding.rule == "M002")
    assert result.ok is passed
    assert "XYZ" in result.message and "Z minimum" in result.message and "not a full geometry comparison" in result.message
    if not passed:
        assert result.value > result.limit
