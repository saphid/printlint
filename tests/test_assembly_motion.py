"""Declared straight paths of a posed printed part, including assemblies with repeated files."""

import json
import math
import shutil
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest
import trimesh

from printlint import check, load_brief, load_submission
from printlint.cli import main
from printlint.design import folio, project
from printlint.design.box import Box
from printlint.mcp_server import handle_message
from printlint.probes import run_probes
from printlint.rules import Context, load_meshes
from printlint.spec import Instance, Part, Probe, SpecError, Submission, validate_probe

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "motion"
LAP = load_brief(EXAMPLE / "lap.toml")


def _context(root):
    sub = load_submission(root, require_assembly=True)
    meshes, errors = load_meshes(sub)
    assert not errors
    return Context(LAP, sub, meshes)


def _motion(ctx, delta=(0, 14, 0), intent="remove", **kwargs):
    params = {**LAP.probes[0].params, "translate_mm": delta, "intent": intent, **kwargs}
    brief = replace(ctx.brief, probes=(Probe("assembly_motion", None, params),))
    (finding,) = run_probes(replace(ctx, brief=brief))
    return finding


def _place(ctx, index, **changes):
    instances = list(ctx.sub.instances)
    instances[index] = replace(instances[index], **changes)
    return replace(ctx, sub=replace(ctx.sub, instances=tuple(instances)))


def test_half_lap_slides_out_until_the_stop_is_installed():
    lap = check(EXAMPLE, EXAMPLE / "lap.toml")
    (free,) = [f for f in lap.findings if not f.ok]
    assert free.rule == "assembly_motion" and free.hint["status"] == "clear_exit"
    assert free.hint["direction"] == "+Y" and free.hint["exit_margin_mm"] == 6
    assert free.hint["fixed_instances"] == [0] and free.hint["moving_instance"] == 1

    stopped = check(EXAMPLE, EXAMPLE / "stopped.toml")
    assert stopped.passed_strict
    hit, reverse = [f for f in stopped.findings if f.rule == "assembly_motion"]
    assert hit.hint["status"] == "blocked" and hit.value == 48 and hit.hint["clear_travel_mm"] == 1
    (stop,) = hit.hint["blockers"]
    assert stop["instance"] == 2 and stop["file"] == "stop.obj"
    assert stop["interval_mm"] == [1, 11] and stop["witness_travel_mm"] == 6
    assert not stop["include_start"] and not stop["include_end"]
    assert reverse.hint["status"] == "clear_exit" and reverse.hint["direction"] == "-Y"


@pytest.mark.parametrize("opening", [16, 16.0001])
def test_folio_hooks_block_lifting_but_allow_the_lid_to_slide_out(tmp_path, opening):
    manifest = folio.write_parts(folio.Folio(sd_push_mm=opening), tmp_path)
    (tmp_path / "submission.json").write_text(json.dumps(manifest))
    ctx = _context(tmp_path)
    assert _motion(ctx, (-110.5, 0, 0)).ok
    release = _motion(ctx, (-110.5, 0, 0), "retain")
    assert not release.ok and release.hint["exit_margin_mm"] == 3
    assert release.hint["instances"] == [
        {"index": 1, "file": "lid.stl", "role": "lid"}, {"index": 0, "file": "tray.stl", "role": "tray"},
    ]
    assert "-X" in release.plain and "110.5 mm" in release.plain
    assert _motion(ctx, (-100, 0, 0), "travel").ok
    short = _motion(ctx, (-100, 0, 0))
    assert not short.ok and short.hint["status"] == "clear_short" and short.hint["exit_margin_mm"] == -7.5
    assert not _motion(ctx, (-107.5, 0, 0), "retain").ok
    assert _motion(ctx, (-108.5, 0, 0)).hint["exit_margin_mm"] == 1

    lift = _motion(ctx, (0, 0, 1), "retain")
    assert lift.ok and lift.value == pytest.approx(143.256712)
    assert lift.hint["blockers"][0]["interval_mm"] == pytest.approx([0.560000697, 1])
    assert lift.hint["blockers"][0]["include_end"]
    partial = _place(ctx, 1, translate_mm=(-100, 0, 13.72))
    assert _motion(partial, (0, 0, 1)).value == pytest.approx(10.031983)
    through = _motion(ctx, (110.5, 0, 0))
    assert not through.ok and through.hint["exit_margin_mm"] > 0
    assert through.hint["blockers"][0]["interval_mm"] == pytest.approx([0.4, 109])


def test_fitted_lid_can_start_in_contact_and_needs_more_than_eight_mm_to_exit(tmp_path):
    box = Box((80, 50, 25))
    project._write_parts(box, tmp_path)
    ctx = _context(tmp_path)
    assert _motion(ctx, (0, 0, 4), "travel").ok
    aligned = _motion(ctx, (0, 0, 8))
    assert not aligned.ok and aligned.hint["exit_margin_mm"] == 0
    assert _motion(ctx, (0, 0, math.nextafter(8, 9))).ok
    assert _motion(ctx, (0, 0, 10)).hint["exit_margin_mm"] == 2
    assert _motion(ctx, (1, 0, 0)).value == pytest.approx(302.40033)


def test_inventory_and_untested_joining_method_cannot_block_a_free_path(tmp_path):
    shutil.copytree(EXAMPLE, tmp_path, dirs_exist_ok=True)
    path = tmp_path / "submission.json"
    data = json.loads(path.read_text())
    data["fasteners"] = [
        {"kind": "adhesive", "spec": "Label on anchor"},
        {"kind": "screw", "spec": "M4", "joint": "accessory", "length_mm": 8},
    ]
    path.write_text(json.dumps(data))
    screw = Probe("fastener_stack", None, {
        "joint": "accessory", "datum": "under_head", "stack_mm": 3, "usable_depth_mm": 5, "depth_source": "measured_stop",
    })
    plain = check(tmp_path, replace(LAP, probes=(screw,)))
    assert plain.passed_strict and all(f.rule != "assembly_motion" for f in plain.findings)
    motion = replace(LAP.probes[0], params={**LAP.probes[0].params, "joining_method": "glue"})
    checked = check(tmp_path, replace(LAP, probes=(screw, motion)))
    assert checked.findings[:-1] == plain.findings and checked.metrics == plain.metrics
    (free,) = [f for f in checked.findings if not f.ok]
    assert free.hint["status"] == "clear_exit" and free.hint["joining_method"] == "glue" and "not tested" in free.plain


def test_rigid_quarter_turn_changes_the_assembly_axis_and_witness():
    ctx = _context(EXAMPLE)
    for index, inst in enumerate(ctx.sub.instances):
        x, y, z = inst.translate_mm
        ctx = _place(ctx, index, translate_mm=(41 - y, 23 + x, 5 + z), rotate_deg=(*inst.rotate_deg[:2], 90))
    assert _motion(ctx, (-14, 0, 0)).ok
    hit = _motion(ctx, (-14, 0, 0), fixed_instances=[0, 2])
    assert not hit.ok and hit.location == (31, 38, 11) and hit.value == 48
    assert _motion(ctx, (0, -1, 0)).value == 64


def test_copies_of_one_file_can_be_moving_or_fixed_and_block_independently():
    ctx = _context(EXAMPLE)
    anchor, runner, stop = ctx.sub.instances
    p, q, r = ctx.sub.parts
    pair = replace(ctx.sub, parts=(replace(p, quantity=2),), instances=(
        anchor, replace(runner, file=p.file, translate_mm=(32, 0, 8)),
    ))
    shared = replace(ctx, sub=pair)
    assert _motion(shared, (34, 0, 0)).ok
    collision = _motion(shared, (34, 0, 0), moving_instance=0, fixed_instances=[1])
    assert not collision.ok and collision.hint["blockers"][0]["instance"] == 1

    copies = replace(ctx.sub, parts=(p, q, replace(r, quantity=2)), instances=(
        anchor, runner, replace(stop, translate_mm=(10, -3, 0)), stop,
    ))
    ctx = replace(ctx, sub=copies)
    for y, blocker in [(14, 3), (-14, 2)]:
        hit = _motion(ctx, (0, y, 0), fixed_instances=[0, 2, 3])
        assert hit.value == 48 and hit.hint["blockers"][0]["instance"] == blocker

    later = _place(ctx, 2, translate_mm=(10, 21, 0))
    both = _motion(later, (0, 30, 0), fixed_instances=[0, 2, 3])
    assert [b["instance"] for b in both.hint["blockers"]] == [3, 2]
    assert [b["interval_mm"] for b in both.hint["blockers"]] == [[1, 11], [13, 23]]


def test_edge_contact_clears_but_a_binary64_placement_can_make_a_real_sliver():
    ctx = _context(EXAMPLE)
    contact = _place(ctx, 2, translate_mm=(4, 9, 0))
    assert _motion(contact, fixed_instances=[0, 2]).ok
    tiny = _place(ctx, 2, translate_mm=(4 + 2**-24, 9, 0))
    hit = _motion(tiny, fixed_instances=[0, 2])
    assert not hit.ok and hit.value == 2**-21 and hit.location == (12 + 2**-25, 10, 6)
    assert hit.hint["blockers"][0]["interval_mm"] == [1, 11]


def test_witness_is_still_inside_when_no_float_fits_between_the_surfaces():
    ctx = _context(EXAMPLE)
    edge = math.nextafter(4, 5)
    sliver = _place(ctx, 2, translate_mm=(edge, 9, 0))
    hit = _motion(sliver, fixed_instances=[0, 2])
    assert not hit.ok and hit.location is None and hit.value == 8 * (edge - 4)
    x, y, z = map(Fraction, hit.hint["blockers"][0]["exact_witness"]["point_mm"])
    assert 12 < x < 8 + Fraction(edge) and 9 < y < 11 and 4 < z < 8
    length = math.nextafter(1, 2)
    endpoint = _motion(ctx, (0, length, 0), fixed_instances=[0, 2])
    witness = endpoint.hint["blockers"][0]["exact_witness"]
    assert Fraction(witness["travel_mm"]) == length and str(length) in endpoint.plain
    assert 9 < Fraction(witness["point_mm"][1]) < 8 + Fraction(length)


def test_initial_overlap_is_never_a_retaining_stop_even_when_a001_accepts_it(tmp_path):
    shutil.copytree(EXAMPLE, tmp_path, dirs_exist_ok=True)
    path = tmp_path / "submission.json"
    data = json.loads(path.read_text())
    data["assembly_instances"][1]["translate_mm"][0] -= 1 / 128
    path.write_text(json.dumps(data))
    report = check(tmp_path, LAP)
    assert report.by_check["A001"] and not report.by_check["assembly_motion"]
    hit = report.findings[-1]
    assert hit.hint["status"] == "initial_overlap" and hit.value == 0.5 and hit.hint["clear_travel_mm"] is None
    (blocker,) = hit.hint["blockers"]
    assert blocker["interval_mm"] == [0, 8] and blocker["include_start"] and blocker["witness_travel_mm"] == 0


def _boxes(root, fixed, moving):
    sub = Submission(root, (Part("s.obj", role="stop"), Part("m.obj", role="runner")), 0, (Instance("s.obj"), Instance("m.obj")))
    return Context(LAP, sub, {"s.obj": fixed, "m.obj": moving})


def test_continuous_motion_finds_a_stop_between_every_two_to_fifty_step_grid(tmp_path):
    ctx = _boxes(
        tmp_path, trimesh.creation.box(bounds=[[5, 10 + 17/128, 0], [13, 10 + 25/128, 8]]),
        trimesh.creation.box(bounds=[[5, 0, 0], [13, 1/8, 8]]),
    )
    assert all(not 10.0078125 < 20 * i / n < 10.1953125 for n in range(2, 51) for i in range(n + 1))
    sampled = Probe("sweep_clearance", "runner", {"translate_mm": [0, 20, 0], "steps": 50, "max_overlap_mm3": 0})
    (coarse,) = run_probes(replace(ctx, brief=replace(LAP, probes=(sampled,))))
    assert coarse.ok and coarse.value == 0
    hit = _motion(ctx, (0, 20, 0), "travel")
    assert not hit.ok and hit.value == 4 and hit.location == (9, 10.1640625, 4)
    (blocker,) = hit.hint["blockers"]
    assert blocker["interval_mm"] == [10.0078125, 10.1953125] and blocker["witness_travel_mm"] == 10.1015625


def test_containment_contact_and_disjoint_runs_use_the_first_positive_interval(tmp_path):
    moving = trimesh.creation.box(bounds=[[0, 0, 0], [1, 1, 1]])
    fixed = trimesh.util.concatenate([
        trimesh.creation.box(bounds=[[-1, start, -1], [2, start + 2, 2]]) for start in (2, 5)
    ])
    ctx = _boxes(tmp_path, fixed, moving)
    assert _motion(ctx, (0, 1, 0), "travel").ok  # Final face contact.
    hit = _motion(ctx)
    # At t=4 the unit box touches both stops. Their interiors are disjoint there.
    assert hit.hint["blockers"][0]["interval_mm"] == [1, 4]
    assert hit.value == 1 and hit.location == (0.5, 3, 0.5)
    inside = _place(ctx, 1, translate_mm=(0, 2.5, 0))
    assert _motion(inside, intent="retain").hint["status"] == "initial_overlap"


def test_sloped_faces_can_overlap_in_a_tetrahedron_at_the_last_pose(tmp_path):
    tetra = trimesh.convex.convex_hull([[0, 0, 0], [4, 0, 0], [0, 4, 0], [0, 0, 4]])
    ctx = _place(_boxes(tmp_path, tetra, tetra), 0, translate_mm=(6, 0, 0))
    hit = _motion(ctx, (3, 0, 0))
    assert not hit.ok and hit.value == pytest.approx(1 / 6)
    x, y, z = hit.location
    assert x > 6 and y > 0 and z > 0 and x + y + z < 7
    assert hit.hint["blockers"][0]["interval_mm"] == [2, 3] and hit.hint["blockers"][0]["include_end"]


@pytest.mark.parametrize("field,value", [
    ("role", "runner"), ("moving_instance", True), ("moving_instance", -1), ("moving_instance", 1.0),
    ("fixed_instances", [0, 0]), ("fixed_instances", [1]), ("fixed_instances", []), ("fixed_instances", ["anchor"]),
    ("fixed_instances", [False]), ("fixed_instances", [256]), ("fixed_instances", None),
    ("translate_mm", [0, 0, 0]), ("translate_mm", [1, 2, 0]), ("translate_mm", [0, math.inf, 0]),
    ("translate_mm", [0, False, 0]), ("translate_mm", [0, 1e-320, 0]), ("translate_mm", [0, 1e308, 0]),
    ("intent", "slide"), ("intent", 1), ("joining_method", " "), ("joining_method", []),
    ("steps", 50), ("rotate_deg", [0, 0, 90]), ("against_roles", ["anchor"]),
])
def test_ambiguous_or_unsupported_paths_are_input_errors(tmp_path, field, value):
    raw = {"type": "assembly_motion", **LAP.probes[0].params, field: value}
    path = tmp_path / "brief.json"
    path.write_text(json.dumps({"title": "Check", "request": "Move", "archetype": "structural", "probes": [raw]}))
    with pytest.raises(SpecError, match=field):
        load_brief(path)
    with pytest.raises(SpecError, match=field):
        validate_probe(Probe(raw.pop("type"), raw.pop("role", None), raw), "path")


def test_bad_or_missing_assembly_is_inconclusive_even_for_retain(tmp_path):
    ctx = _context(EXAMPLE)
    anchor, runner, stop = ctx.sub.instances
    for bad in (
        replace(ctx, sub=replace(ctx.sub, instances=())),
        replace(ctx, sub=replace(ctx.sub, instances=(anchor, runner, stop, runner))),
        replace(ctx, sub=replace(ctx.sub, instances=(anchor, runner, Instance("other.obj")))),
        replace(ctx, meshes={}), _place(ctx, 1, rotate_deg=(0, 5, 90)),
        _place(ctx, 1, translate_mm=(0, 2**-140, 8)), _place(ctx, 1, translate_mm=(0, 20, 8)),
    ):
        result = _motion(bad, intent="retain")
        assert not result.ok and result.hint["status"] == "inconclusive" and result.fix and result.location is None
    assert "does not exist" in _motion(ctx, fixed_instances=[8]).message
    repeated = replace(ctx.sub, parts=(replace(ctx.sub.parts[0], quantity=2),), instances=(
        anchor, replace(anchor, rotate_deg=(180, 180, 180)),
    ))
    assert "duplicates" in _motion(replace(ctx, sub=repeated)).message
    ctx.meshes["runner.obj"].update_faces(range(3))
    assert "closed" in _motion(ctx).message
    shutil.copy(EXAMPLE / "submission.json", tmp_path)
    assert check(tmp_path, LAP).by_check["assembly_motion"] is False


def test_overprecise_file_coordinates_cannot_silently_change_the_motion(tmp_path):
    shutil.copytree(EXAMPLE, tmp_path, dirs_exist_ok=True)
    path = tmp_path / "submission.json"
    source = path.read_text()
    for raw in (source.replace("180", "179.9999999999999999"), source.replace("34,", "33.9999999999999999,")):
        path.write_text(raw)
        finding = check(tmp_path, LAP).findings[-1]
        assert not finding.ok and finding.hint["status"] == "inconclusive" and "precision" in finding.message
    brief = tmp_path / "lap.toml"
    brief.write_text(brief.read_text().replace("[0, 14, 0]", "[1e-400, 14, 0]"))
    with pytest.raises(SpecError, match="precision"):
        load_brief(brief)


def test_assembly_inventory_cannot_overflow_the_check_before_motion(tmp_path):
    data = json.loads((EXAMPLE / "submission.json").read_text())
    data["fasteners"] = [{"spec": "screw", "quantity": 10**400}]
    (tmp_path / "submission.json").write_text(json.dumps(data))
    with pytest.raises(SpecError, match="fastener quantity"):
        load_submission(tmp_path, require_assembly=True)


def test_work_limits_count_placed_triangles_pairs_cells_and_paths(monkeypatch):
    ctx = _context(EXAMPLE)
    part = replace(ctx.sub.parts[0], quantity=2)
    same = replace(ctx.sub, parts=(part,), instances=(Instance(part.file), Instance(part.file, (0, 9, 0))))
    with monkeypatch.context() as scoped:
        scoped.setattr("printlint.probes.MAX_MOTION_FACES", 2 * len(ctx.meshes[part.file].faces) - 1)
        assert "placed triangles" in _motion(replace(ctx, sub=same)).message
    for limit in ("MAX_EDGE_PAIRS", "MAX_CUTS", "MAX_WORK", "MAX_OVERLAPS", "MAX_CPU_SECONDS"):
        with monkeypatch.context() as scoped:
            scoped.setattr("printlint.assembly_motion." + limit, 0)
            finding = _motion(ctx, intent="retain", fixed_instances=[0, 2])
            assert not finding.ok and finding.hint["status"] == "inconclusive" and "limit" in finding.message
    with pytest.raises(SpecError, match="assembly_motion"):
        run_probes(replace(ctx, brief=replace(LAP, probes=LAP.probes * 17)))


@pytest.mark.parametrize("brief,code", [("lap.toml", 1), ("stopped.toml", 0)])
def test_cli_and_mcp_agree_on_removal_and_obstruction(brief, code, capsys):
    path = str(EXAMPLE / brief)
    assert main(["check", str(EXAMPLE), "--brief", path, "--strict", "--json"]) == code
    cli = json.loads(capsys.readouterr().out)
    args = {"target": str(EXAMPLE), "brief": path, "strict": True}
    params = {"name": "printlint_check", "arguments": args}
    result = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})["result"]
    assert not result["isError"] and cli == result["structuredContent"] == json.loads(result["content"][0]["text"])
