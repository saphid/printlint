"""A declared screw stack checks seating separately from gap and engagement."""

import json
import math
import sys
from dataclasses import replace
from decimal import localcontext
from itertools import product
from pathlib import Path

import pytest
import trimesh

from printlint import check, load_brief
from printlint.cli import main
from printlint.mcp_server import handle_message
from printlint.spec import Probe, SpecError

BRIEFS = Path(__file__).resolve().parents[1] / "examples" / "briefs"
SCREW = {"joint": "bumper", "kind": "screw", "spec": "M4x16", "length_mm": 16, "quantity": 4}
STACK = {
    "type": "fastener_stack", "joint": "bumper", "datum": "under_head",
    "stack_mm": 0, "usable_depth_mm": 5.5, "depth_source": "measured_stop",
}


def _case(root, fasteners, probes):
    trimesh.creation.box(bounds=[[0, 0, 0], [40, 40, 6]]).export(root / "plate.stl")
    manifest = {"parts": [{"file": "plate.stl"}], "fasteners": fasteners}
    (root / "submission.json").write_text(json.dumps(manifest))
    brief = {"title": "Plate", "request": "Check the joints", "archetype": "structural", "probes": probes}
    path = root / "brief.json"
    path.write_text(json.dumps(brief))
    return path


@pytest.mark.parametrize("gap, obstruction", [(0.4, 10.1), (10.5, 0), (20, 0), (None, None)])
def test_gap_cannot_rescue_an_unseated_screw(tmp_path, gap, obstruction):
    probe = STACK if gap is None else {**STACK, "gap_mm": gap}
    report = check(tmp_path, _case(tmp_path, [SCREW], [probe]))
    (finding,) = [f for f in report.findings if not f.ok]
    assert finding.rule == "fastener_stack" and not report.passed
    assert finding.hint["seating_shortfall_mm"] == 10.5
    assert finding.hint["obstruction_mm"] == obstruction
    assert finding.hint["engagement_mm"] == 5.5
    assert finding.hint["engagement_shortfall_mm"] is None
    assert "bumper" in finding.plain and "10.5 mm" in finding.plain
    if obstruction:
        assert "10.1 mm" in finding.plain


@pytest.mark.parametrize(
    "length, expected, proud, short",
    [
        (8.3, True, 0, 0),  # Decimal boundary. Binary 8.3 - 2.8 exceeds 5.5.
        (math.nextafter(8.3, math.inf), False, 2e-15, 0),
        (math.nextafter(8.3, 0), False, 0, 1e-15),
        (7, False, 0, 1.3),
        (2, False, 0, 5.5),  # Cannot reach the receiver.
    ],
)
def test_nonzero_stack_and_declared_engagement(tmp_path, length, expected, proud, short):
    screw = {**SCREW, "spec": "M4", "length_mm": length}
    probe = {**STACK, "stack_mm": 2.8, "min_engagement_mm": 5.5, "gap_mm": 0}
    report = check(tmp_path, _case(tmp_path, [screw], [probe]))
    (finding,) = [f for f in report.findings if f.rule == "fastener_stack"]
    assert finding.ok is report.passed_strict is expected
    assert finding.hint["seating_shortfall_mm"] == finding.hint["obstruction_mm"] == proud
    assert finding.hint["engagement_shortfall_mm"] == short
    if length == 7:
        assert "4.2 mm" in finding.plain and "1.3 mm" in finding.plain and "5.5 mm" in finding.plain


def test_rounding_cannot_hide_a_shortfall(tmp_path):
    screw = {**SCREW, "spec": "M4", "length_mm": 4.400001}
    path = _case(tmp_path, [screw], [{**STACK, "usable_depth_mm": 4.4}])
    with localcontext() as context:
        context.prec = 3
        finding = check(tmp_path, path).findings[-1]
    assert not finding.ok and finding.hint["seating_shortfall_mm"] == 0.000001


def test_minimum_and_limit_compare_as_declared_decimals(tmp_path):
    # This scientific literal rounds 28 mm above the exact integer in binary64.
    mm = 10**18 + 100
    screw = {**SCREW, "spec": "M4", "length_mm": mm}
    equal = {**STACK, "usable_depth_mm": mm, "min_engagement_mm": 1.0000000000000001e18}
    assert check(tmp_path, _case(tmp_path, [screw], [equal])).passed_strict
    conflict = {**STACK, "usable_depth_mm": 1.0000000000000001e18, "min_engagement_mm": mm + 1}
    with pytest.raises(SpecError, match="min_engagement_mm"):
        load_brief(_case(tmp_path, [screw], [conflict]))


def test_nonzero_shortfall_cannot_be_reported_as_zero(tmp_path):
    # The decimal inputs are normal floats, but their 2e-324 mm difference rounds to zero.
    mm = sys.float_info.min
    screw = {**SCREW, "spec": "M4", "length_mm": 2 * mm}
    probe = {**STACK, "stack_mm": mm, "usable_depth_mm": mm, "gap_mm": 0}
    with pytest.raises(SpecError, match="precision"):
        check(tmp_path, _case(tmp_path, [screw], [probe]))


@pytest.mark.parametrize("target", ["brief.json", "brief.toml", "submission.json"])
def test_file_numbers_cannot_round_onto_a_boundary(tmp_path, target):
    path = _case(tmp_path, [SCREW], [STACK])
    if target == "submission.json":
        manifest = tmp_path / target
        manifest.write_text(manifest.read_text().replace('"length_mm": 16', '"length_mm": 16.0000000000000001'))
    elif target == "brief.json":
        path.write_text(path.read_text().replace("5.5", "15.99999999999999999"))
    else:
        path = tmp_path / target
        fields = "".join(f"{k} = {json.dumps(v)}\n" for k, v in STACK.items())
        path.write_text('title="t"\nrequest="r"\narchetype="structural"\n[[probes]]\n' + fields.replace("stack_mm = 0", "stack_mm = -1e-405"))
    with pytest.raises(SpecError, match="precision"):
        check(tmp_path, path)


def test_no_default_minimum_or_gap_and_unchanged_budget(tmp_path):
    washer = {"spec": "M4 flat washer", "joint": "other", "quantity": 4, "notes": "spares"}
    hardware = [SCREW, washer, {"spec": "nut", "quantity": 0}]
    path = _case(tmp_path, hardware, [{**STACK, "stack_mm": 15.9}])
    brief = replace(load_brief(path), max_fasteners=4)
    for mode, allowed in (("primary", True), ("all", False)):
        opted = replace(brief, fastener_mode=mode)
        original = check(tmp_path, replace(opted, probes=()))
        report = check(tmp_path, opted)
        assert report.metrics == original.metrics
        assert report.metrics["fasteners"] == 4 and report.metrics["hardware_items"] == 8
        assert report.by_check["S003"] is allowed
        assert report.findings[:-1] == original.findings
        finding = report.findings[-1]
        assert finding.ok and finding.hint["quantity"] == 4 and finding.hint["engagement_mm"] == 0.1
        assert finding.hint["obstruction_mm"] is finding.hint["engagement_shortfall_mm"] is None


def test_two_vesa_patterns_bind_by_joint_and_use_only_declared_depth(tmp_path):
    plate = trimesh.creation.box(bounds=[[-58, -58, 0], [58, 58, 6]])
    cuts = []
    for pitch in (75, 100):
        for x, y in product((-pitch / 2, pitch / 2), repeat=2):
            cuts.append(trimesh.creation.cylinder(radius=2.25, height=10).apply_translation([x, y, 3]))
            if pitch == 75:
                cuts.append(trimesh.creation.cylinder(radius=4.25, height=6).apply_translation([x, y, 6]))
    trimesh.boolean.difference([plate, *cuts], engine="manifold").export(tmp_path / "plate.stl")
    vesa = load_brief(BRIEFS / "vesa_adapter_plate.toml")
    inner = Probe("fastener_stack", None, {
        "joint": "monitor-75", "datum": "under_head", "stack_mm": 3, "usable_depth_mm": 5, "depth_source": "external_limit", "gap_mm": 0.4,
    })
    outer = Probe("fastener_stack", None, {
        "joint": "arm-100", "datum": "under_head", "stack_mm": 6, "usable_depth_mm": 4, "depth_source": "measured_stop", "min_engagement_mm": 2,
    })
    both = replace(vesa, probes=(*vesa.probes, inner, outer))

    def screws(monitor, arm):
        # Reverse the probe order and use the same spec on the two rows.
        rows = [{**SCREW, "joint": joint, "spec": "M4", "length_mm": mm}
                for joint, mm in (("arm-100", arm), ("monitor-75", monitor))]
        manifest = {"parts": [{"file": "plate.stl", "role": "vesa_plate"}], "fasteners": rows}
        (tmp_path / "submission.json").write_text(json.dumps(manifest))

    for arm in (10, 8):
        screws(10, arm)
        report = check(tmp_path, both)
        assert report.by_check["hole_pattern"] and report.by_check["head_recess"] and report.by_check["S003"]
        assert report.metrics["fasteners"] == 8
        (bad,) = [f for f in report.findings if not f.ok]
        assert bad.hint["joint"] == "monitor-75" and bad.hint["obstruction_mm"] == 1.6
    screws(8, 10)
    assert check(tmp_path, both).passed_strict
    fridge = load_brief(BRIEFS / "fridge_screen.toml")
    assert check(tmp_path, fridge).passed_strict  # The prose alone cannot supply the 4 mm limit.
    limit = replace(inner, params={**inner.params, "usable_depth_mm": 4})
    (bad,) = [f for f in check(tmp_path, replace(fridge, probes=(*fridge.probes, limit))).findings if not f.ok]
    assert bad.hint["seating_shortfall_mm"] == 1 and "external" in bad.message


@pytest.mark.parametrize("missing", [key for key in STACK if key != "type"])
def test_required_evidence_cannot_come_from_prose_or_a_recess(tmp_path, missing):
    brief = tmp_path / "brief.toml"
    probe = {k: v for k, v in STACK.items() if k != missing}
    fields = "".join(f"{k} = {json.dumps(v)}\n" for k, v in probe.items())
    brief.write_text((BRIEFS / "fridge_screen.toml").read_text() + "\n[[probes]]\n" + fields)
    with pytest.raises(SpecError, match=missing):
        load_brief(brief)


@pytest.mark.parametrize("key, value", [
    ("joint", " "), ("joint", "bumper "), ("joint", 0), ("role", "plate"),
    ("datum", "countersunk"), ("datum", "overall"), ("depth_source", "head_recess"),
    ("depth_source", "through_hole"), ("depth_source", "plate_thickness"), ("depth_source", "model name"),
    ("usable_depth_mm", 0), ("usable_depth_mm", math.inf), ("stack_mm", -1), ("stack_mm", True),
    ("stack_mm", 10**400), ("min_engagement_mm", 6), ("min_engagement_mm", math.nan),
    ("gap_mm", -1), ("gap_mm", "0.4"), ("gap_mm", None), ("length_mm", 16),
])
def test_invalid_brief_fields_fail_for_files_and_python(tmp_path, key, value):
    probe = {**STACK, key: value}
    path = _case(tmp_path, [SCREW], [probe])
    with pytest.raises(SpecError, match=key):
        load_brief(path)
    direct = Probe(probe.pop("type"), probe.pop("role", None), probe)
    with pytest.raises(SpecError, match=key):
        check(tmp_path, replace(load_brief(BRIEFS / "fridge_screen.toml"), probes=(direct,)))


@pytest.mark.parametrize("change, error", [
    ({"joint": "other"}, "bumper"), ({"joint": " bumper"}, "joint"),
    ({"quantity": 0}, "quantity"), ({"quantity": 1.5}, "quantity"), ({"quantity": True}, "quantity"),
    ({"quantity": 10**400}, "quantity"), ({"kind": "nut"}, "kind"), ({"kind": "pin"}, "kind"),
    ({"kind": None}, "kind"), ({"kind": []}, "kind"), ({"head": "flat"}, "head"),
    ({"spec": "M4x12"}, "conflicts"), ({"spec": "M4x16 countersunk screw"}, "spec"),
    ({"spec": "M4x16x2"}, "spec"), ({"spec": "M4x0.7x16"}, "spec"), ({"spec": "M0"}, "spec"),
    ({"spec": "washer"}, "spec"), ({"spec": "1/4-20"}, "spec"), ({"spec": 16}, "spec"),
    ({"length_mm": math.inf}, "length_mm"), ({"length_mm": "16"}, "length_mm"),
    ({"length_mm": 0}, "length_mm"), ({"length_mm": True}, "length_mm"), ({"length_mm": math.nan}, "length_mm"),
])
def test_unusable_hardware_is_an_input_error(tmp_path, change, error):
    path = _case(tmp_path, [{**SCREW, **change}], [STACK])
    with pytest.raises(SpecError, match=error):
        check(tmp_path, path)


def test_unique_joint_and_no_silent_length_override(tmp_path):
    for fasteners in ([], [SCREW, SCREW]):
        with pytest.raises(SpecError, match="exactly one"):
            check(tmp_path, _case(tmp_path, fasteners, [STACK]))
    with pytest.raises(SpecError, match="duplicate.*bumper"):
        check(tmp_path, _case(tmp_path, [SCREW], [STACK, {**STACK, "stack_mm": 12}]))
    with pytest.raises(SpecError, match="length_mm"):
        check(tmp_path, _case(tmp_path, [{k: v for k, v in SCREW.items() if k != "length_mm"}], [STACK]))
    path = _case(tmp_path, [SCREW], [STACK])
    mf = tmp_path / "submission.json"
    mf.write_text(mf.read_text().replace('"length_mm": 16', '"length_mm": 8, "length_mm": 16'))
    with pytest.raises(SpecError, match="duplicate.*length_mm"):
        check(tmp_path, path)
    with pytest.raises(SpecError, match="submission.json"):
        check(tmp_path / "plate.stl", path)


def test_cli_and_mcp_distinguish_bad_evidence_from_a_failed_stack(tmp_path, capsys):
    for length, status in [(16, 1), (12, 2)]:
        path = _case(tmp_path, [{**SCREW, "length_mm": length}], [{**STACK, "gap_mm": 0.4}])
        assert main(["check", str(tmp_path), "--brief", str(path), "--strict"]) == status
        cli = capsys.readouterr()
        args = {"target": str(tmp_path), "brief": str(path), "strict": True}
        params = {"name": "printlint_check", "arguments": args}
        result = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})["result"]
        if status == 2:
            assert result["isError"] and "conflicts" in result["content"][0]["text"] and "conflicts" in cli.err
        else:
            assert not result["isError"] and not result["structuredContent"]["passed"]
            for term in ("bumper", "16 mm", "0 mm", "5.5 mm", "10.5 mm", "0.4 mm", "10.1 mm"):
                assert term in cli.out and term in result["content"][0]["text"]
