import json
from dataclasses import replace
from io import StringIO

import pytest
import trimesh

from printlint import Brief, check, load_brief, resolve_profile
from printlint.cli import main
from printlint.mcp_server import serve_stdio

TASK = dict(title="Part", request="Print a part", archetype="structural")


def task_file(tmp_path, **settings):
    path = tmp_path / "brief.json"
    path.write_text(json.dumps({**TASK, **settings}))
    return path


def sliced(tmp_path, printer="P1S", nozzle=0.4):
    path = tmp_path / "part.gcode"
    path.write_text(
        f"; printer_model = Bambu Lab {printer}\n; nozzle_diameter = {nozzle}\n"
        "G28\nM109 S210\nG90\nM83\nG1 X40 Y40 Z0.2 F1200\nG1 X60 E1\nG1 Y60 E1\nG1 X40 E1\nG1 Y40 E1\nM104 S0\nM84\n"
    )
    return path


def mcp_check(target, **settings):
    params = {"name": "printlint_check", "arguments": {"target": str(target), **settings}}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    output = StringIO()
    serve_stdio(StringIO(json.dumps(request) + "\n"), output)
    return json.loads(output.getvalue())["result"]


@pytest.fixture
def profile(tmp_path):
    path = tmp_path / "custom.toml"
    path.write_text(
        '[printer]\nbase="a1mini"\nbed_mm=[160,160,160]\nnozzle_mm=0.5\n'
        '[material]\nbase="pla"\ndensity_g_cm3=1.23\n'
        "[process]\nnozzle_mm=0.6\nlayer_height_mm=0.16\nwall_loops=3\ninfill=0.3\n"
    )
    return path


@pytest.mark.parametrize("width, fits", [(170, False), (150, True)])
def test_omitted_task_settings_keep_custom_bed(tmp_path, profile, width, fits):
    mesh = tmp_path / "part.stl"
    trimesh.creation.box([width, 110, 10]).apply_translation([0, 0, 5]).export(mesh)
    for brief in (None, task_file(tmp_path), Brief(**TASK), Brief.default()):
        report = check(mesh, brief, profile_file=profile)
        assert report.passed is fits
        assert report.by_check["P002"] is fits
        active = report.metrics["profile"]
        assert active["bed_mm"] == [160, 160, 160]
        assert (active["printer"], active["material"], active["density_g_cm3"]) == ("a1mini", "pla", 1.23)
        assert (active["nozzle_mm"], active["layer_height_mm"], active["wall_loops"], active["infill"]) == (0.6, 0.16, 3, 0.3)
    brief = tmp_path / "task.toml"
    brief.write_text('title="Part"\nrequest="Print a part"\narchetype="structural"\n')
    result = mcp_check(mesh, profile=str(profile), brief=str(brief))["structuredContent"]
    assert result["checks"]["P002"] is fits
    assert result["metrics"]["profile"]["bed_mm"] == [160, 160, 160]


def test_explicit_overrides_win_per_setting(tmp_path, profile):
    target = sliced(tmp_path)
    task = load_brief(task_file(tmp_path, material="petg", bed_mm=[190] * 3, nozzle_mm=0.4, wall_loops=4, infill=0))
    active = check(target, task, profile_file=profile).metrics["profile"]
    assert (active["printer"], active["material"], active["bed_mm"]) == ("a1mini", "petg", [190] * 3)
    assert (active["nozzle_mm"], active["layer_height_mm"], active["wall_loops"], active["infill"]) == (0.4, 0.16, 4, 0)
    active = check(
        target, task, profile_file=profile, printer="mk4", material="asa", bed_mm=(200, 210, 220), nozzle_mm=0.8, layer_height_mm=0.3
    ).metrics["profile"]
    assert (active["printer"], active["material"], active["bed_mm"]) == ("mk4", "asa", [200, 210, 220])
    assert (active["nozzle_mm"], active["layer_height_mm"]) == (0.8, 0.3)


def test_no_profile_keeps_existing_defaults(tmp_path):
    target = sliced(tmp_path)
    for brief, material in [(None, "pla"), (Brief.default(), "pla"), (Brief(**TASK), "petg"), (task_file(tmp_path), "petg")]:
        active = check(target, brief).metrics["profile"]
        assert (active["printer"], active["material"], active["bed_mm"]) == ("p1s", material, [256] * 3)
        assert (active["nozzle_mm"], active["layer_height_mm"], active["wall_loops"], active["min_wall_mm"]) == (0.4, 0.2, 4, 1.2)
    assert check(target, nozzle_mm=0.6).metrics["profile"]["min_wall_mm"] == 1.26
    assert check(target, Brief(**TASK), nozzle_mm=0.6).metrics["profile"]["min_wall_mm"] == 1.2


def test_discarded_printer_nozzle_does_not_make_fallback_explicit(tmp_path):
    profile = tmp_path / "custom.toml"
    profile.write_text('[printer]\nbase="a1mini"\nnozzle_mm=0.6\n')
    target = sliced(tmp_path, "P1S", 0.6)
    report = check(target, profile_file=profile, printer="p1s")
    assert report.metrics["profile"]["nozzle_mm"] == 0.4
    assert [row.severity for row in report.findings if row.rule == "G008"] == ["warning"]


def test_explicit_brief_drift_matches_flags_and_stdio(tmp_path, capsys):
    target = sliced(tmp_path)
    brief = task_file(tmp_path, printer="a1mini", nozzle_mm=0.6)
    for args in (["--brief", str(brief)], ["--printer", "a1mini", "--nozzle", "0.6"]):
        assert main(["check", str(target), *args, "--json"]) == 1
        report = json.loads(capsys.readouterr().out)
        assert [row["severity"] for row in report["findings"] if row["rule"] == "G008"] == ["error", "error"]
    assert mcp_check(target, brief=str(brief))["structuredContent"]["checks"]["G008"] is False
    assert check(target, brief, printer="p1s", nozzle_mm=0.4).passed


@pytest.mark.parametrize(
    "settings,expected",
    [
        ({}, ["warning", "warning"]),
        ({"printer": "p1s"}, ["error", "warning"]),
        ({"nozzle_mm": 0.4}, ["warning", "error"]),
        ({"printer": "p1s", "nozzle_mm": 0.4}, ["error", "error"]),
    ],
)
def test_explicit_defaults_are_independent(tmp_path, settings, expected):
    target = sliced(tmp_path, "A1 mini", 0.6)
    for brief in (
        task_file(tmp_path, **settings),
        Brief(**TASK, **settings),
        Brief.default(**settings),
        replace(Brief(**TASK), **settings),
    ):
        report = check(target, brief)
        assert [row.severity for row in report.findings if row.rule == "G008"] == expected
        assert report.passed is ("error" not in expected)


@pytest.mark.parametrize(
    "source,expected",
    [
        ('[printer]\nbase="p1s"', ["error", "warning"]),
        ("[printer]\nnozzle_mm=0.4", ["warning", "error"]),
        ("[process]\nnozzle_mm=0.4", ["warning", "error"]),
        ('[material]\nbase="pla"', ["warning", "warning"]),
    ],
)
def test_profile_only_marks_selected_fields_explicit(tmp_path, source, expected):
    profile = tmp_path / "profile.toml"
    profile.write_text(source)
    report = check(sliced(tmp_path, "A1 mini", 0.6), profile_file=profile)
    assert [row.severity for row in report.findings if row.rule == "G008"] == expected


@pytest.mark.parametrize(
    "base,label,sliced_model,drift",
    [
        ("p1s", "Workshop", "P1S", []),
        ("a1mini", "p1s", "P1S", ["error"]),
        ("a1mini", "p1s", "A1 mini", []),
        (None, "Workshop", "P1S", []),
        (None, "a1mini", "A1 mini", ["warning"]),
        ("generic", "Workshop", "P1S", []),
        ("a1mini", "generic", "P1S", ["error"]),
    ],
)
def test_g008_compares_printer_base_not_display_name(tmp_path, base, label, sliced_model, drift):
    profile = tmp_path / "printer.toml"
    profile.write_text(f'[printer]\nname="{label}"\n' + (f'base="{base}"\n' if base else ""))
    report = check(sliced(tmp_path, sliced_model), profile_file=profile)
    assert report.metrics["profile"]["printer"] == label
    assert [row.severity for row in report.findings if row.rule == "G008" and not row.ok] == drift
    assert report.passed is ("error" not in drift)


@pytest.mark.parametrize("base,label,filament,drift", [
    ("petg", "Ocean Blue", "PLA", True),
    ("petg", "Ocean Blue", "PETG", False),
    ("pla", "PETG", "PLA", False),
    ("pla", "PETG", "PETG", True),
])
def test_g008_compares_material_base_not_display_name(tmp_path, capsys, base, label, filament, drift):
    profile = tmp_path / "material.toml"
    profile.write_text(f'[material]\nbase="{base}"\nname="{label}"\n')
    target = sliced(tmp_path)
    target.write_text(f"; filament_type = {filament}\n" + target.read_text())
    report = check(target, profile_file=profile)
    assert report.passed and report.passed_strict is not drift
    assert [row.rule for row in report.warnings if not row.ok] == (["G008"] if drift else [])
    assert main(["check", str(target), "--profile", str(profile), "--strict", "--details"]) == int(drift)
    lines = capsys.readouterr().out.splitlines()
    identity = f"{base} (profile nickname: '{label}')"
    assert identity in lines[0]
    if drift:
        for prefix in ("WARN G008", "     Details:"):
            assert identity in next(line for line in lines if line.startswith(prefix))
    result = mcp_check(target, profile=str(profile), strict=True)["structuredContent"]
    assert result["passed"] is not drift
    assert result["metrics"]["profile"]["material"] == label
    assert result["metrics"]["profile"]["material_base"] == base


@pytest.mark.parametrize("model,exit_code", [("P1S", 1), ("A1 mini", 0)])
def test_g008_identifies_hardware_and_conflicting_nickname(tmp_path, capsys, model, exit_code):
    profile = tmp_path / "printer.toml"
    profile.write_text('[printer]\nbase="a1mini"\nname="p1s"\n')
    target = sliced(tmp_path, model)
    assert main(["check", str(target), "--profile", str(profile), "--details", "--strict"]) == exit_code
    lines = capsys.readouterr().out.splitlines()
    identity = "a1mini (profile nickname: 'p1s')"
    assert identity in lines[0]
    report = mcp_check(target, profile=str(profile), strict=True)["structuredContent"]
    assert report["passed"] is (exit_code == 0)
    assert report["metrics"]["profile"]["printer_base"] == "a1mini"
    if exit_code:
        for prefix in ("FAIL G008", "     Details:"):
            line = next(line for line in lines if line.startswith(prefix))
            assert "Bambu Lab P1S" in line and identity in line
    else:
        assert not any("G008" in line for line in lines)


@pytest.mark.parametrize("flag,key,value", [("--nozzle", "nozzle_mm", float("nan")), ("--layer-height", "layer_height_mm", 0)])
def test_invalid_scale_is_config_error(tmp_path, capsys, flag, key, value):
    target = sliced(tmp_path)
    assert main(["check", str(target), flag, str(value), "--json"]) == 2
    output = capsys.readouterr()
    assert not output.out and "config error" in output.err
    result = mcp_check(target, **{key: value})
    assert result["isError"] and "internal error" not in result["content"][0]["text"]


@pytest.mark.parametrize(
    "source",
    [
        "[printer]\nbed_mm=[160,160]",
        "[printer]\nbed_mm=[1,2,inf]",
        "[printer]\nbed_margin_mm=-1",
        "[printer]\nexclusion_zones_mm=[[0,0,nan,1]]",
        "[material]\ndensity_g_cm3=nan",
        "[material]\ndefault_infill=1.1",
        "[process]\nwall_loops=inf",
        "[process]\nwall_loops=1.5",
        "[process]\nnozzle_mm=true",
        "[process]\nlayer_height_mm=0",
        "[process]\ninfill=-0.1",
        "printer=[]",
        "[printer]\nenclosed=nan",
        "[printer]\nname=inf",
        "[material]\ndensity_g_cm3=1.7e308",
        "[process]\nnozzle_mm=1e-323",
        "[process]\nlayer_height_mm=1.6e308",
    ],
)
def test_bad_profile_settings_raise_value_error(tmp_path, source):
    profile = tmp_path / "bad.toml"
    profile.write_text(source)
    with pytest.raises(ValueError):
        resolve_profile(profile_file=profile)


@pytest.mark.parametrize(
    "settings",
    [
        {"nozzle_mm": False},
        {"nozzle_mm": []},
        {"layer_height_mm": -0.1},
        {"wall_loops": float("inf")},
        {"bed_mm": [100, 0, 100]},
        {"bed_mm": [10**400, 20, 30]},
        {"infill": float("nan")},
        {"max_bridge_mm": -1},
    ],
)
def test_invalid_brief_and_api_settings(tmp_path, settings):
    with pytest.raises(ValueError):
        load_brief(task_file(tmp_path, **settings))
    with pytest.raises(ValueError):
        resolve_profile(**settings)
