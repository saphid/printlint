"""Plain-language findings (#20) and the raised-part P003 message plus `orient --seat` (#21)."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
import trimesh

from printlint import check
from printlint.cli import main as cli_main
from printlint.mcp_server import call_tool
from printlint.orient import orient
from printlint.plain import area, mm, num, orient_cmd, where, words
from printlint.spec import SpecError

FIX = Path(__file__).parent / "fixtures"
OWL = FIX / "blocky_owl" / "blocky_primitive_owl.stl"


def _raised_owl(tmp_path: Path, dz: float = 60.0) -> Path:
    m = trimesh.load(OWL, force="mesh")
    m.apply_translation([0.0, 0.0, dz])
    out = tmp_path / "owl_raised.stl"
    m.export(out)
    return out


def test_plain_helpers():
    assert num(62.664) == "62.7" and num(880.4) == "880" and num(3.0) == "3" and num(0.45) == "0.45" and num(-0.001) == "0"
    assert mm(0.0) == "0 mm"
    lo, hi = (0.0, 0.0, 0.0), (100.0, 100.0, 100.0)
    assert where((95.0, 95.0, 95.0), lo, hi).startswith("at the top of the part (95 mm above its base), toward the back-right (seen from the front)")
    assert where((50.0, 5.0, 0.2), lo, hi).startswith("at the bottom of the part, toward the front")
    assert where((50.0, 50.0, 50.0), lo, hi).startswith("about halfway up the part (50 mm above its base), in the middle")
    assert where((50.0, 50.0, 50.0), lo, hi).endswith("[file: X 50, Y 50, Z 50]")
    assert where((200.0, 200.0, 1.4), (100.0, 100.0, 0.2), (210.0, 210.0, 1.4), layer=True).endswith(
        "1.4 mm above the bed, toward the back-right (seen from the front) [bed position X 200, Y 200]"
    )
    assert area(1412.0) == "1412 mm² (about 38 x 38 mm)" and area(1.0) == "1 mm²"
    assert where(None, lo, hi) == ""
    assert orient_cmd("models/part.3mf") == f"printlint orient {Path('models/part.3mf')} -o {Path('models/part_oriented.3mf')}"
    outside = Path(__file__).resolve().anchor + "elsewhere/x.stl"
    assert orient_cmd(outside).startswith(f"printlint orient {Path(outside)} ")  # paths stay as the user gave them
    if sys.platform != "win32":
        assert orient_cmd("=ls.stl") == "printlint orient '=ls.stl' -o '=ls_oriented.stl'"  # zsh `=cmd` expansion


def test_p003_raised_part_still_fails_names_offset_fix_and_seated_contact(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _raised_owl(tmp_path)
    rep = check("owl_raised.stl")  # the suggested command names the file as it was given
    assert rep.by_check["P003"] is False  # owner decision: a part saved above the bed stays a failure
    p003 = next(f for f in rep.findings if f.rule == "P003" and not f.ok)
    # Exact numbers stay in the technical message and hint
    assert p003.message.startswith("z_min=60.000 mm, bed contact 100 mm^2")
    assert p003.hint is not None and p003.hint["z_min_mm"] == 60.0 and p003.hint["translate_z_mm"] == -60.0
    assert p003.hint["bed_contact_mm2"] == 100.0 and p003.hint["seated_contact_ok"] is True
    # Plain words: the offset, that slicers may not fix it, the seated contact, and the fix command
    assert p003.plain is not None and p003.fix is not None
    assert "saved 60 mm above the print bed" in p003.plain
    assert "Not every slicer" in p003.plain
    assert "100 mm² (minimum 50 mm²)" in p003.plain and "enough to stick" not in p003.plain
    assert "brim" in p003.plain
    assert "Z=0" in p003.fix and "printlint orient owl_raised.stl --seat -o owl_raised_on_bed.stl" in p003.fix


def test_p003_raised_part_with_poor_base_says_so(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # A cone point-down, raised: seating it would still give almost no contact, so the fix must re-orient.
    cone = trimesh.creation.cone(radius=15.0, height=30.0, sections=48)
    cone.apply_transform(trimesh.transformations.rotation_matrix(np.pi, [1, 0, 0]))
    cone.apply_translation([0.0, 0.0, 40.0 - cone.bounds[0][2]])
    cone.export(tmp_path / "cone.stl")
    p003 = next(f for f in check("cone.stl").findings if f.rule == "P003" and not f.ok)
    assert p003.plain is not None and p003.fix is not None
    assert "saved 40 mm above the print bed" in p003.plain and "Even at Z=0" in p003.plain
    assert "--seat" not in p003.fix and "printlint orient cone.stl" in p003.fix
    assert p003.hint is not None and p003.hint["seated_contact_ok"] is False


def test_orient_seat_keeps_orientation_and_sits_on_bed(tmp_path):
    raised = _raised_owl(tmp_path)
    out = tmp_path / "owl_on_bed.stl"
    res = orient(raised, out, seat=True)
    assert res["seat"] is True and res["chosen"]["tilt_from_current_deg"] == 0.0
    assert res["chosen"]["translation_mm"] == [0.0, 0.0, -60.0]
    src = trimesh.load(raised, force="mesh")
    got = trimesh.load(out, force="mesh")
    assert abs(float(got.bounds[0][2])) < 1e-6
    np.testing.assert_allclose(got.bounds, src.bounds - np.array([0.0, 0.0, 60.0]), atol=1e-5)
    # Seated copy passes the hard P003 check (as the original on-bed owl does)
    assert check(out).by_check["P003"] is True
    with pytest.raises(ValueError, match="seat"):
        orient(raised, None, seat=True, index=1)


def test_orient_default_keeps_orientation_when_current_is_best(tmp_path):
    slab = trimesh.creation.box(extents=(40.0, 30.0, 6.0))
    slab.apply_translation([5.0, -3.0, 25.0 - slab.bounds[0][2]])
    src = tmp_path / "slab.stl"
    slab.export(src)
    out = tmp_path / "slab_on_bed.stl"
    res = orient(src, out)
    assert res["chosen"]["tilt_from_current_deg"] == 0.0
    got = trimesh.load(out, force="mesh")
    np.testing.assert_allclose(got.bounds, slab.bounds - np.array([0.0, 0.0, 25.0]), atol=1e-5)


def test_seat_translates_only_z_on_off_centre_mesh(tmp_path):
    mesh = trimesh.load(OWL, force="mesh")
    mesh.apply_translation([83.25, -34.5, 60.123457])
    source = tmp_path / "raised owl.stl"
    mesh.export(source)
    original = trimesh.load(source, force="mesh")
    output = tmp_path / "seated owl.stl"
    chosen = orient(source, output, seat=True)["chosen"]
    expected = np.eye(4)
    expected[2, 3] = -original.bounds[0, 2]
    np.testing.assert_array_equal(chosen["transform"], expected)
    np.testing.assert_array_equal(chosen["translation_mm"], expected[:3, 3])
    seated = trimesh.load(output, force="mesh")
    assert seated.bounds[0, 2] == 0.0
    np.testing.assert_array_equal(seated.triangles[:, :, :2], original.triangles[:, :, :2])
    np.testing.assert_allclose(seated.triangles[:, :, 2], original.triangles[:, :, 2] + expected[2, 3], atol=1e-5)


def test_p006_advice_meets_default_minimum_even_with_smaller_nozzle(tmp_path):
    path = tmp_path / "wall.stl"
    for thickness in (0.8, 1.2):
        wall = trimesh.creation.box(extents=(60, 40, thickness))
        wall.apply_translation([0, 0, thickness / 2])
        wall.export(path)
        for nozzle in (0.4, 0.2):
            finding = next(f for f in check(path, nozzle_mm=nozzle).findings if f.rule == "P006")
            assert finding.ok == (thickness == 1.2)
            if not finding.ok:
                assert finding.fix and "at least 1.2 mm" in finding.fix and "nozzle" not in finding.fix


def test_cli_orient_seat(tmp_path, capsys):
    raised = _raised_owl(tmp_path)
    out = tmp_path / "seated.stl"
    assert cli_main(["orient", str(raised), "--seat", "-o", str(out)]) == 0
    assert "current orientation, seated on the bed" in capsys.readouterr().out
    assert abs(float(trimesh.load(out, force="mesh").bounds[0][2])) < 1e-6
    assert cli_main(["orient", str(raised), "--seat", "--index", "1"]) == 2


def test_cli_human_report_is_plain_with_details_on_request(tmp_path, capsys):
    raised = _raised_owl(tmp_path)
    assert cli_main(["check", str(raised)]) == 1
    out = capsys.readouterr().out
    lines = out.splitlines()
    p003 = next(i for i, ln in enumerate(lines) if ln.startswith("FAIL P003 owl_raised.stl: "))
    assert "saved 60 mm above the print bed" in lines[p003]
    assert lines[p003 + 1].startswith("     Fix: ")
    assert "z_min=" not in out and "Details:" not in out  # technical lines only with --details
    assert lines[0] == "FAIL: 2 problems, 1 warning | Profile: p1s / pla / 0.4 mm nozzle"
    assert p003 == 1 and "Score" not in out and out.count("FAIL:") == 1

    assert cli_main(["check", str(raised), "--details"]) == 1
    detailed = capsys.readouterr().out.splitlines()
    p003 = next(i for i, ln in enumerate(detailed) if ln.startswith("FAIL P003 "))
    assert detailed[p003 + 2] == "     Details: z_min=60.000 mm, bed contact 100 mm^2 (limit 50.0)"


def test_verdict_first_with_resolved_profile_and_blockers_before_warnings(tmp_path, capsys):
    slab = trimesh.creation.box(extents=(40.0, 30.0, 6.0))
    slab.apply_translation([0.0, 0.0, -slab.bounds[0][2]])
    path = tmp_path / "slab.stl"
    slab.export(path)
    assert cli_main(["check", str(path), "--printer", "a1", "--material", "petg", "--nozzle", "0.6"]) == 0
    assert capsys.readouterr().out.splitlines() == ["PASS: no problems found | Profile: a1 / petg / 0.6 mm nozzle"]

    assert cli_main(["check", str(OWL)]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("FAIL: 1 problem, 2 warnings | ")
    assert [line.split()[1] for line in lines if line.startswith(("FAIL ", "WARN "))] == ["P005", "P003", "P008"]
    assert lines[2].startswith("     Fix: ")

    assert cli_main(["check", str(tmp_path / "missing.stl")]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "FAIL: 1 problem" and lines[1].startswith("FAIL M000")


@pytest.mark.parametrize("strict", [False, True])
def test_warnings_agree_across_text_exit_json_and_mcp(capsys, strict):
    args = ["check", str(OWL), "--advisory"] + (["--strict"] if strict else [])
    expected_exit = 1 if strict else 0
    assert cli_main(args) == expected_exit
    verdict = capsys.readouterr().out.splitlines()[0]
    assert verdict.startswith("FAIL: 3 warnings (--strict" if strict else "PASS: 3 warnings |")
    assert cli_main([*args, "--json"]) == expected_exit
    payload = json.loads(capsys.readouterr().out)
    mcp = call_tool("printlint_check", {"target": str(OWL), "advisory": True, "strict": strict})
    for result in (payload, mcp):
        assert result["passed"] is (not strict)
        assert result["warnings"] == 3 and result["score"] == 10.0 and all(result["checks"].values())


def test_json_keeps_old_fields_and_adds_plain_and_fix(tmp_path, capsys):
    raised = _raised_owl(tmp_path)
    assert cli_main(["check", str(raised), "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert set(data) == {"passed", "score", "checks", "warnings", "metrics", "findings"}
    for fd in data["findings"]:
        assert {"rule", "ok", "message", "part", "value", "limit", "severity", "tier", "location"} <= set(fd)
        if fd["ok"]:
            assert "plain" not in fd and "fix" not in fd
        else:
            assert fd["plain"] and fd["fix"]
    p003 = next(fd for fd in data["findings"] if fd["rule"] == "P003")
    assert p003["message"].startswith("z_min=60.000 mm") and p003["value"] == 100.0 and p003["limit"] == 50.0


def _gcode(tmp_path: Path) -> Path:
    lines = ["G90", "M83", "T0", "T1"]
    for i in range(6):
        z = round(0.2 + i * 0.2, 2)
        lines += [f";Z:{z}", ";TYPE:Outer wall", f"G0 X120.0 Y100.0 Z{z} F6000", "G2 X120.0 Y100.0 I-20.0 J0.0 E1.2 F1200"]
    lines += [";Z:1.4", ";TYPE:Support"]
    for k in range(10):
        lines += [f"G0 X{200.0 + k * 0.8:.1f} Y200.0 Z1.4 F6000", f"G1 X{200.6 + k * 0.8:.1f} Y200.0 E0.05 F1200"]
    gc = tmp_path / "bad.gcode"
    gc.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return gc


def _floating_body(tmp_path: Path) -> Path:
    base = trimesh.creation.box(extents=(30.0, 30.0, 4.0))
    base.apply_translation([0.0, 0.0, 2.0])
    island = trimesh.creation.box(extents=(6.0, 6.0, 6.0))
    island.apply_translation([0.0, 0.0, 20.0])
    path = tmp_path / "floating.stl"
    trimesh.util.concatenate([base, island]).export(path)
    return path


def test_every_failing_finding_has_plain_words(tmp_path):
    """Sweep fixtures that trip many mesh and G-code rules; every failing finding must say what, where and fix."""
    crash = tmp_path / "crash.gcode"
    crash.write_text("G90\nM83\nG28\nG0 X20 Y20 Z-2.0\nG1 X50 Y20 E1.0\nM104 S0\nM84\n", encoding="utf-8")
    hinge = tmp_path / "hinge"
    shutil.copytree(FIX / "pip_hinge_clip", hinge)
    reports = [
        check(OWL),
        check(_raised_owl(tmp_path)),
        check(_floating_body(tmp_path)),
        check(_gcode(tmp_path), printer="p1s", material="pla_silk"),
        check(crash, printer="p1s", material="pla"),
        check(hinge, FIX / "pip_hinge_clip" / "brief.toml"),
        check(OWL, FIX / "blocky_owl" / "brief.toml"),
    ]
    seen: set[str] = set()
    for rep in reports:
        for f in rep.findings:
            if f.ok:
                continue
            plain, fix = words(f)
            assert plain and fix, f"{f.rule} has no plain words: {f.message}"
            seen.add(f.rule)
    assert {"P003", "P004", "P005", "P008", "G001", "G002", "G003", "G006"} <= seen, seen


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell quoting; Windows uses PowerShell/cmd quoting")
@pytest.mark.parametrize("name", ["my part.stl", "part(1).stl", "it's.stl", "$(touch PWNED).stl", "a$HOME.stl", "a`id`.stl", "a\\b.stl", "-o.stl"])
def test_suggested_orient_command_runs_as_printed(tmp_path, monkeypatch, name):
    """Review findings: the P003 fix command must run as pasted into a shell, open the real file, and run nothing else."""
    box = trimesh.creation.box(extents=(30.0, 30.0, 10.0))
    box.apply_translation([0.0, 0.0, 8.0 - box.bounds[0][2]])
    (tmp_path / "sub dir").mkdir()
    box.export(tmp_path / "sub dir" / name)
    monkeypatch.chdir(tmp_path)
    fix = next(f for f in check(Path("sub dir") / name).findings if f.rule == "P003" and not f.ok).fix
    assert fix is not None
    cmd = fix.split("run: ", 1)[1]
    exe = shlex.quote(sys.executable)
    run = subprocess.run(["sh", "-c", cmd.replace("printlint ", f"{exe} -m printlint ", 1)], capture_output=True, text=True)
    assert run.returncode == 0, (cmd, run.stderr)
    assert not (tmp_path / "PWNED").exists()
    stem = name[:-4]
    assert check(tmp_path / "sub dir" / f"{stem}_on_bed.stl").by_check["P003"] is True


def test_raised_object_in_multi_object_3mf_does_not_offer_seat(tmp_path):
    """Review finding: `orient --seat` moves the whole file, so it cannot fix one raised object among several."""
    from printlint.geometry import write_3mf_objects

    a = trimesh.creation.box(extents=(30.0, 30.0, 10.0))
    a.apply_translation([0.0, 0.0, 5.0])
    b = trimesh.creation.box(extents=(30.0, 30.0, 10.0))
    b.apply_translation([50.0, 0.0, 15.0])
    path = tmp_path / "two.3mf"
    write_3mf_objects(path, [("A", a), ("B", b)])
    p003 = next(f for f in check(path).findings if f.rule == "P003" and not f.ok)
    assert p003.part == "two.3mf::B" and p003.plain is not None and p003.fix is not None
    assert p003.plain.startswith("This object is saved 10 mm above the print bed")
    assert "printlint orient" not in p003.fix and "CAD program" in p003.fix


def test_probe_and_load_failures_have_plain_words_with_the_cause(tmp_path):
    """Review findings: unknown probe types, missing roles, head_recess and load errors all get plain text and a fix."""
    import sys

    sys.path.insert(0, str(Path(__file__).parent))
    from test_rules import _vesa_plate, write

    vesa = write(tmp_path / "vesa", {"p.stl": _vesa_plate(0)})
    rep = check(vesa, Path(__file__).parents[1] / "examples" / "briefs" / "vesa_adapter_plate.toml")
    recess = next(f for f in rep.findings if f.rule == "head_recess" and not f.ok)
    assert words(recess)[0] is not None and "recesses" in str(words(recess)[0]) and words(recess)[1]

    brief = tmp_path / "b.toml"
    header = 'title="t"\nrequest="r"\narchetype="structural"\n[[probes]]\n'
    brief.write_text(header + 'type="wibble"\n', encoding="utf-8")
    with pytest.raises(SpecError, match=r"probes\[0\].type: unknown probe type 'wibble'; choose from .*dims"):
        check(vesa, brief)
    brief.write_text(header + 'type="dims"\nrole="lid"\nmin_z_mm=1\n', encoding="utf-8")
    rep = check(vesa, brief)
    plain, fix = next(words(f) for f in rep.findings if not f.ok and f.rule == "dims")
    assert "no part has that role" in str(plain) and fix

    missing = check(tmp_path / "nope.stl")
    plain, fix = words(missing.findings[0])
    assert "does not exist" in str(plain) and fix


def test_g008_and_g009_fixes_are_actionable(tmp_path):
    """Review findings: no `--printer` suggestion for unknown profiles; G009 names the fan zone, not 'left'."""
    gc = tmp_path / "p1p.gcode"
    gc.write_text(
        "; printer_model = Bambu Lab P1P\nG90\nM83\nG28\n;Z:0.2\nG0 X100 Y100 Z0.2\nG1 X120 Y100 E1\nM84\n", encoding="utf-8"
    )
    g008 = next(f for f in check(gc).findings if f.rule == "G008" and not f.ok)
    assert g008.fix is not None and "--printer" not in g008.fix

    prof = tmp_path / "rightfan.toml"
    prof.write_text(
        '[printer]\nname = "rightfan"\nbed_mm = [256, 256, 256]\nenclosed = true\n'
        "aux_fan_zones_mm = [[238.0, 0.0, 256.0, 256.0]]\n",
        encoding="utf-8",
    )
    lines = ["G90", "M83", "G28"]
    for i in range(60):
        z = round(0.2 + i * 0.2, 2)
        lines += [f";Z:{z}", ";TYPE:Outer wall", f"G0 X240 Y120 Z{z}", "G1 X252 Y120 E1", "G1 X252 Y132 E1", "G1 X240 Y132 E1"]
    right = tmp_path / "right.gcode"
    right.write_text("\n".join(lines + ["M84"]) + "\n", encoding="utf-8")
    g009 = next(f for f in check(right, profile_file=prof).findings if f.rule == "G009" and not f.ok)
    assert g009.plain is not None and "bed X 238 to 256 mm" in g009.plain
    assert g009.fix is not None and "left" not in g009.fix
    # A zone along the back of the bed is named by its Y range
    prof.write_text(prof.read_text(encoding="utf-8").replace("[238.0, 0.0, 256.0, 256.0]", "[0.0, 238.0, 256.0, 256.0]"), encoding="utf-8")
    back = tmp_path / "back.gcode"
    back.write_text(right.read_text(encoding="utf-8").replace("X240 Y120", "X120 Y240").replace("X252 Y120", "X132 Y240")
                    .replace("X252 Y132", "X132 Y252").replace("X240 Y132", "X120 Y252"), encoding="utf-8")
    g009 = next(f for f in check(back, profile_file=prof).findings if f.rule == "G009" and not f.ok)
    assert g009.plain is not None and "bed Y 238 to 256 mm" in g009.plain
