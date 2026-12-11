"""Nozzle-aware profiles: derived thresholds, named variants, precedence, slicer imports and malformed input."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
import trimesh
from shapely.geometry import Polygon

from printlint import Brief, check, inspect_target, resolve_profile
from printlint.cli import main as cli_main
from printlint.mcp_server import call_tool, handle_message
from printlint.orient import orient
from printlint.profiles import MAX_PROFILE_BYTES, PRINTER_PROFILES, PrintProfile
from printlint.slicer_profiles import import_slicer_profile

SP = Path(__file__).parent / "fixtures" / "slicer_profiles"

# Every value the default profile reported before nozzle-aware profiles existed. These must never drift.
LEGACY_DEFAULT_P1S_PLA = {
    "printer": "p1s",
    "material": "pla",
    "bed_mm": [256.0, 256.0, 256.0],
    "bed_margin_mm": 0.0,
    "exclusion_zones_mm": [[0.0, 0.0, 18.0, 28.0]],
    "aux_fan_zones_mm": [[0.0, 0.0, 18.0, 256.0]],
    "enclosed": True,
    "active_chamber_cooling": False,
    "nozzle_mm": 0.4,
    "layer_height_mm": 0.2,
    "wall_loops": 4,
    "wall_mm": 1.68,
    "infill": 0.18,
    "density_g_cm3": 1.24,
    "min_wall_mm": 1.2,
    "max_overhang_deg": 50.0,
    "max_bridge_mm": 20.0,
    "min_clearance_mm": 0.2,
}


def _sheet(tmp_path: Path, thickness: float, name: str = "sheet.stl") -> Path:
    """A 30 x 20 mm upright wall of the given thickness, flat on the bed."""
    m = trimesh.creation.box(extents=[30.0, thickness, 20.0])
    m.apply_translation([0, 0, 10.0])
    p = tmp_path / name
    m.export(p)
    return p


def _sloped_shelf(tmp_path: Path, deg_from_vertical: float) -> Path:
    """A prism whose underside overhangs at ``deg_from_vertical`` over ~600 mm^2 (no bridge, no island)."""
    import math

    h = 20.0
    d = h * math.tan(math.radians(deg_from_vertical))
    poly = Polygon([(0, 0), (10, 0), (10 + d, h), (10 + d, h + 5), (0, h + 5)])
    m = trimesh.creation.extrude_polygon(poly, 20.0)
    m.apply_transform(trimesh.transformations.rotation_matrix(math.pi / 2, [1, 0, 0]))
    m.apply_translation([0, 0, -m.bounds[0][2]])
    p = tmp_path / "shelf.stl"
    m.export(p)
    return p


def _p006(rep) -> list:
    return [f for f in rep.findings if f.rule == "P006"]


# --- Defaults preserved -------------------------------------------------------------------------------


def test_default_profile_values_are_unchanged():
    d = resolve_profile("p1s", "pla").to_dict()
    for key, val in LEGACY_DEFAULT_P1S_PLA.items():
        assert d[key] == val, key
    # New keys are additive and match the derived 0.4 mm defaults.
    assert d["line_width_mm"] == 0.42
    assert d["min_feature_mm"] == 0.4
    assert d["layer_height_range_mm"] == [0.06, 0.32]
    assert d["variant"] is None
    assert set(d["threshold_sources"].values()) <= {"derived", "material"}
    assert "notes" not in d


def test_default_check_metrics_profile_unchanged(tmp_path):
    rep = check(_sheet(tmp_path, 2.0))
    prof = rep.metrics["profile"]
    for key, val in LEGACY_DEFAULT_P1S_PLA.items():
        assert prof[key] == val, key


def test_variant_0_4_is_the_default():
    base = resolve_profile("p1s", "pla").to_dict()
    v04 = resolve_profile("p1s", "pla", variant="0.4").to_dict()
    for key in LEGACY_DEFAULT_P1S_PLA:
        assert v04[key] == base[key], key
    assert v04["variant"] == "0.4"


def test_directly_constructed_print_profile_still_derives():
    prof = PrintProfile(PRINTER_PROFILES["p1s"], resolve_profile("p1s", "pla").material, 0.4, 0.2)
    assert prof.min_wall_mm == 1.2 and prof.line_width_mm == 0.42 and prof.hard_min_wall_mm == 0.4


# --- Same geometry, different nozzle ------------------------------------------------------------------


def test_same_wall_passes_on_0_4_and_fails_on_0_6(tmp_path):
    stl = _sheet(tmp_path, 1.5)
    rep04 = check(stl, printer="p1s")
    rep06 = check(stl, printer="p1s", variant="0.6")
    assert rep04.by_check["P006"] is True
    assert rep06.by_check["P006"] is False
    bad = [f for f in _p006(rep06) if not f.ok][0]
    assert bad.hint is not None and bad.hint["required_mm"] == 1.8 and bad.hint["nozzle_mm"] == 0.6
    assert rep06.metrics["profile"]["min_wall_mm"] == 1.8
    assert rep06.metrics["profile"]["layer_height_mm"] == 0.3
    # --nozzle 0.6 without a variant derives the same wall limit.
    assert check(stl, printer="p1s", nozzle_mm=0.6).by_check["P006"] is False


def test_thin_wall_passes_on_0_2_nozzle_but_not_0_4(tmp_path):
    stl = _sheet(tmp_path, 0.8)
    assert check(stl, printer="p1s").by_check["P006"] is False
    assert check(stl, printer="p1s", variant="0.2").by_check["P006"] is True


def test_explicit_min_wall_is_kept_unless_min_feature_is_configured(tmp_path):
    stl = _sheet(tmp_path, 0.5)
    # An explicit min wall is the P006 limit; the derived min feature (the nozzle) never raises it.
    rep = check(stl, printer="p1s", variant="0.6", min_wall_mm=0.3)
    assert rep.by_check["P006"] is True
    assert rep.metrics["profile"]["min_wall_mm"] == 0.3 and rep.metrics["profile"]["effective_min_wall_mm"] == 0.3
    # A configured min feature is a floor under the wall limit.
    rep = check(stl, printer="p1s", variant="0.6", min_wall_mm=0.3, min_feature_mm=0.6)
    assert rep.by_check["P006"] is False
    bad = [f for f in _p006(rep) if not f.ok][0]
    assert bad.hint["required_mm"] == 0.6 and bad.hint["min_feature_mm"] == 0.6
    assert "min feature" in bad.message
    assert rep.metrics["profile"]["effective_min_wall_mm"] == 0.6
    # Lowering min feature explicitly (e.g. an Arachne setup) is honoured.
    assert check(stl, printer="p1s", variant="0.6", min_wall_mm=0.3, min_feature_mm=0.3).by_check["P006"] is True


def test_mass_estimate_uses_line_width(tmp_path):
    stl = _sheet(tmp_path, 8.0)
    thin = inspect_target(stl, printer="p1s")
    wide = inspect_target(stl, printer="p1s", line_width_mm=0.8)
    assert wide["profile"]["wall_mm"] == 3.2
    assert wide["est_total_mass_g"] > thin["est_total_mass_g"]


# --- Overhang capability --------------------------------------------------------------------------------


def test_printer_overhang_capability_caps_material(tmp_path):
    stl = _sloped_shelf(tmp_path, 48.0)
    assert check(stl, printer="p1s").by_check["P005"] is True  # PLA allows 50 deg
    prof = tmp_path / "weak_fan.toml"
    prof.write_text('[printer]\nbase = "p1s"\nmax_overhang_deg = 45\n[material]\nbase = "pla"\n', encoding="utf-8")
    rep = check(stl, profile_file=prof)
    assert rep.metrics["profile"]["max_overhang_deg"] == 45.0
    assert rep.metrics["profile"]["threshold_sources"]["max_overhang_deg"] == "printer"
    assert rep.by_check["P005"] is False
    # A printer that can do more than the material does not loosen the material's limit.
    prof.write_text('[printer]\nbase = "p1s"\nmax_overhang_deg = 70\n[material]\nbase = "pla"\n', encoding="utf-8")
    assert resolve_profile(None, None, profile_file=prof).max_overhang_deg == 50.0
    # An explicit override wins over both.
    assert check(stl, printer="p1s", max_overhang_deg=45.0).by_check["P005"] is False


def test_orient_consumes_variant_and_overhang(tmp_path):
    stl = _sloped_shelf(tmp_path, 48.0)
    loose = orient(stl, printer="p1s")
    strict = orient(stl, printer="p1s", max_overhang_deg=30.0)
    assert strict["suggestions"][0]["unsupported_overhang_mm2"] >= loose["suggestions"][0]["unsupported_overhang_mm2"]
    with pytest.raises(ValueError, match="no nozzle variant"):
        orient(stl, printer="p1s", variant="0.33")


# --- Precedence -----------------------------------------------------------------------------------------


def test_explicit_nozzle_overrides_variant_and_rederives_tied_values(tmp_path):
    prof = tmp_path / "cht.toml"
    prof.write_text(
        '[printer]\nbase = "p1s"\n'
        '[printer.variants."cht-0.6"]\nnozzle_mm = 0.6\nline_width_mm = 0.7\nmin_wall_mm = 2.0\nlayer_height_range_mm = [0.12, 0.42]\n'
        "max_overhang_deg = 44\n",
        encoding="utf-8",
    )
    p = resolve_profile(None, "pla", profile_file=prof, variant="cht-0.6")
    assert (p.nozzle_mm, p.line_width_mm, p.min_wall_mm, p.layer_height_mm) == (0.6, 0.7, 2.0, 0.3)
    assert p.layer_height_range_mm == (0.12, 0.42)
    assert p.max_overhang_deg == 44.0
    assert p.threshold_sources()["min_wall_mm"] == "variant cht-0.6"
    # An explicit nozzle that differs drops the variant's nozzle-tied values and re-derives them.
    q = resolve_profile(None, "pla", profile_file=prof, variant="cht-0.6", nozzle_mm=0.4, layer_height_mm=0.2)
    assert (q.nozzle_mm, q.line_width_mm, q.min_wall_mm) == (0.4, 0.42, 1.2)
    assert q.max_overhang_deg == 44.0  # capability is not nozzle-tied
    assert any("re-derived" in n for n in q.notes)
    # Built-in variants are still there next to the custom one.
    assert resolve_profile(None, "pla", profile_file=prof, variant="0.8").nozzle_mm == 0.8


def test_process_section_and_variant_selection_from_file(tmp_path):
    prof = tmp_path / "job.toml"
    prof.write_text(
        '[printer]\nbase = "a1"\n[process]\nvariant = "0.6"\nlayer_height_mm = 0.24\nmin_wall_mm = 1.5\nline_width_mm = 0.62\n',
        encoding="utf-8",
    )
    p = resolve_profile(None, "pla", profile_file=prof)
    assert (p.variant, p.nozzle_mm, p.layer_height_mm, p.min_wall_mm, p.line_width_mm) == ("0.6", 0.6, 0.24, 1.5, 0.62)
    # Explicit arguments beat the file.
    p2 = resolve_profile(None, "pla", profile_file=prof, variant="0.4", layer_height_mm=0.16, min_wall_mm=1.3, line_width_mm=0.45)
    assert (p2.nozzle_mm, p2.layer_height_mm, p2.min_wall_mm, p2.line_width_mm) == (0.4, 0.16, 1.3, 0.45)


def test_brief_min_wall_now_follows_nozzle_unless_set(tmp_path):
    b = Brief(title="t", request="r", archetype="structural", printer="p1s", material="pla", variant="0.6")
    assert b.min_wall_mm is None
    assert b.profile.min_wall_mm == 1.8
    b_explicit = Brief(title="t", request="r", archetype="structural", variant="0.6", min_wall_mm=1.0)
    assert b_explicit.profile.min_wall_mm == 1.0
    brief_toml = tmp_path / "brief.toml"
    brief_toml.write_text('title = "t"\nrequest = "r"\narchetype = "structural"\nnozzle_mm = 0.6\n', encoding="utf-8")
    stl = _sheet(tmp_path, 1.5)
    rep = check(stl, brief_toml)
    assert rep.metrics["profile"]["min_wall_mm"] == 1.8
    # An explicit argument beats the brief.
    assert check(stl, brief_toml, min_wall_mm=1.2).metrics["profile"]["min_wall_mm"] == 1.2


def test_default_layer_clamps_but_explicit_layer_is_validated():
    p = resolve_profile("p1s", "pla", nozzle_mm=0.2)
    assert p.layer_height_mm == 0.16 and p.notes
    with pytest.raises(ValueError, match="outside the 0.03..0.16 mm range"):
        resolve_profile("p1s", "pla", nozzle_mm=0.2, layer_height_mm=0.2)
    with pytest.raises(ValueError, match="outside"):
        resolve_profile("p1s", "pla", layer_height_mm=0.36)


# --- CLI / MCP ------------------------------------------------------------------------------------------


def test_cli_variant_and_threshold_flags(tmp_path, capsys):
    stl = _sheet(tmp_path, 1.5)
    assert cli_main(["check", str(stl), "--printer", "p1s", "--json"]) == 0
    capsys.readouterr()
    assert cli_main(["check", str(stl), "--printer", "p1s", "--variant", "0.6", "--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["metrics"]["profile"]["variant"] == "0.6" and out["checks"]["P006"] is False
    assert cli_main(["check", str(stl), "--variant", "0.6", "--min-wall", "1.4", "--json"]) == 0
    capsys.readouterr()
    assert cli_main(["check", str(stl), "--variant", "9.9"]) == 2
    assert "no nozzle variant" in capsys.readouterr().err
    assert cli_main(["check", str(stl), "--nozzle", "nan"]) == 2
    assert cli_main(["check", str(stl), "--line-width", "5"]) == 2


def test_cli_profiles_shows_resolved_profile(capsys):
    assert cli_main(["profiles", "--printer", "mk4", "--variant", "0.25", "--json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["printer"] == "mk4" and d["nozzle_mm"] == 0.25 and d["min_wall_mm"] == 0.75
    assert cli_main(["profiles", "--profile", str(SP / "prusa_mk4_0.6_config.ini")]) == 0
    text = capsys.readouterr().out
    assert "nozzle    0.6 mm" in text and "note: imported PrusaSlicer INI" in text
    assert cli_main(["profiles", "--json"]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing["printers"]["p1s"]["variants"] == ["0.2", "0.4", "0.6", "0.8"]


def test_mcp_profile_args_and_validation(tmp_path):
    stl = _sheet(tmp_path, 1.5)
    res = call_tool("printlint_check", {"target": str(stl), "variant": "0.6"})
    assert res["checks"]["P006"] is False
    res = call_tool("printlint_profiles", {"profile": str(SP / "orca_p1s_user")})
    assert res["resolved"]["nozzle_mm"] == 0.6 and "printers" in res
    assert "resolved" not in call_tool("printlint_profiles", {})
    info = call_tool("printlint_inspect", {"target": str(stl), "variant": "0.8"})
    assert info["profile"]["nozzle_mm"] == 0.8
    for bad in ({"nozzle_mm": True}, {"variant": 6}, {"min_wall_mm": "thick"}, {"profile": 3}):
        msg = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "printlint_check", "arguments": {"target": str(stl), **bad}},
        }
        resp = handle_message(msg)
        assert resp is not None and resp["result"]["isError"] is True, bad


# --- Slicer imports -------------------------------------------------------------------------------------


def test_import_prusa_flat_config():
    imp = import_slicer_profile(SP / "prusa_mk4_0.6_config.ini")
    assert imp.data["printer"] == {
        "base": "mk4",
        "nozzle_mm": 0.6,
        "bed_mm": [250.0, 210.0, 220.0],
        "line_width_mm": 0.68,
        "max_overhang_deg": 40.0,
    }
    assert imp.data["material"] == {"base": "petg", "density_g_cm3": 1.27}
    assert imp.data["process"] == {"layer_height_mm": 0.3, "wall_loops": 3, "infill": 0.2}
    # min/max_layer_height are adaptive-layer limits: noted, not imported as a hard layer range.
    assert any("adaptive-layer limits" in n for n in imp.notes)
    p = resolve_profile(None, None, profile_file=SP / "prusa_mk4_0.6_config.ini")
    assert (p.printer.name, p.nozzle_mm, p.min_wall_mm, p.max_overhang_deg, p.wall_loops) == ("mk4", 0.6, 1.8, 40.0, 3)


def test_import_prusa_bundle_follows_presets_and_inherits():
    p = resolve_profile(None, None, profile_file=SP / "prusa_bundle.ini")
    assert p.layer_height_mm == 0.25  # "My draft" overrides its parent's 0.2
    assert p.wall_loops == 2 and p.effective_infill == 0.15 and p.line_width_mm == 0.45  # inherited
    assert p.material.name == "pla" and p.max_overhang_deg == 35.0


def test_import_orca_user_preset_folder_notes_inheritance():
    imp = import_slicer_profile(SP / "orca_p1s_user")
    assert imp.data["printer"]["base"] == "p1s" and imp.data["printer"]["nozzle_mm"] == 0.6
    assert imp.data["material"]["base"] == "petg"
    assert imp.data["process"] == {"layer_height_mm": 0.3, "wall_loops": 4, "infill": 0.25}
    assert sum("cannot read offline" in n for n in imp.notes) == 3
    p = resolve_profile(None, None, profile_file=SP / "orca_p1s_user")
    assert p.printer.name == "p1s" and p.printer.enclosed and p.line_width_mm == 0.68
    assert any("cannot read offline" in n for n in p.to_dict()["notes"])


def test_import_bambu_project_3mf_and_extracted_config(tmp_path):
    settings = json.loads((SP / "bambu_p2s_project_settings.config").read_text(encoding="utf-8"))
    settings["bed_exclude_area"] = ["0x0", "18x0", "18x28", "0x28"]
    settings["printer_model"] = "Bambu Lab P1S"
    proj = tmp_path / "plate.3mf"
    with zipfile.ZipFile(proj, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        zf.writestr("Metadata/project_settings.config", json.dumps(settings))
    p = resolve_profile(None, None, profile_file=proj)
    assert p.printer.name == "p1s" and p.exclusion_zones_mm == ((0.0, 0.0, 18.0, 28.0),)
    assert (p.nozzle_mm, p.line_width_mm, p.wall_loops, p.layer_height_range_mm) == (0.4, 0.45, 2, (0.06, 0.32))
    q = resolve_profile(None, None, profile_file=SP / "bambu_p2s_project_settings.config")
    assert q.printer.name == "p2s" and q.material.name == "pla" and q.density == 1.26
    assert q.max_overhang_deg == 50.0  # Bambu's 30 deg support threshold (60 from vertical) does not loosen PLA


def test_import_prusa_project_3mf(tmp_path):
    cfg = "".join(f"; {line}\n" for line in (SP / "prusa_mk4_0.6_config.ini").read_text(encoding="utf-8").splitlines()[1:])
    proj = tmp_path / "prusa.3mf"
    with zipfile.ZipFile(proj, "w") as zf:
        zf.writestr("Metadata/Slic3r_PE.config", "; generated by PrusaSlicer 2.8.1\n" + cfg)
    p = resolve_profile(None, None, profile_file=proj)
    assert (p.printer.name, p.nozzle_mm, p.layer_height_mm) == ("mk4", 0.6, 0.3)


def test_imported_profile_drives_check(tmp_path):
    stl = _sheet(tmp_path, 1.5)
    rep = check(stl, profile_file=SP / "prusa_mk4_0.6_config.ini")
    assert rep.metrics["profile"]["nozzle_mm"] == 0.6 and rep.by_check["P006"] is False
    # Explicit --nozzle beats the imported nozzle and re-derives the imported line width.
    rep04 = check(stl, profile_file=SP / "prusa_mk4_0.6_config.ini", nozzle_mm=0.4, layer_height_mm=0.2)
    assert rep04.metrics["profile"]["line_width_mm"] == 0.42 and rep04.by_check["P006"] is True


def test_explicit_printer_ignores_profile_printer_section_with_a_note():
    p = resolve_profile("p1s", "pla", profile_file=SP / "prusa_mk4_0.6_config.ini")
    assert p.printer.name == "p1s" and p.nozzle_mm == 0.4
    assert any("[printer] section ignored" in n for n in p.notes)


# --- Malformed / hostile input --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("toml", "match"),
    [
        ('[printer]\nbase = "p1s"\nnozzle_mm = nan\n', "finite"),
        ('[printer]\nbase = "p1s"\nnozzle_mm = -0.4\n', "nozzle_mm"),
        ('[printer]\nbase = "p1s"\nnozzle_mm = "0.4"\n', "must be a number"),
        ('[printer]\nbase = "p1s"\nenclosed = "false"\n', "true or false"),
        ('[printer]\nbase = "p1s"\nbed_mm = [256, 256]\n', r"\[x, y, z\]"),
        ('[printer]\nbase = "p1s"\nbed_mm = [256, inf, 256]\n', "finite"),
        ('[printer]\nbase = "p1s"\nlayer_height_range_mm = [0.3, 0.1]\n', "exceeds maximum"),
        ('[printer]\nbase = "p1s"\nlayer_height_range_mm = [0.1, 0.6]\n', "exceeds the 0.4 mm nozzle"),
        ('[printer]\nbase = "p1s"\nline_width_mm = 0.1\n', "outside 50%..300%"),
        ('[printer]\nbase = "p1s"\nmax_overhang_deg = 120\n', "<= 90"),
        ('[printer.variants.big]\nline_width_mm = 0.5\n', "needs nozzle_mm"),
        ('[process]\nvariant = "0.33"\n', "no nozzle variant"),
        ('[process]\nwall_loops = 2.5\n', "integer"),
        ('[process]\ninfill = 1.5\n', "<= 1"),
        ("printer = 3\n", "must be a table"),
        ("[printer\n", "invalid TOML"),
        ('[material]\nbase = "pla"\ndensity_g_cm3 = 0\n', "density_g_cm3"),
    ],
)
def test_malformed_toml_profiles_raise_value_error(tmp_path, toml, match):
    prof = tmp_path / "bad.toml"
    prof.write_text(toml, encoding="utf-8")
    with pytest.raises(ValueError, match=match):
        resolve_profile(None, None, profile_file=prof)


def test_unknown_toml_keys_are_reported_not_fatal(tmp_path):
    prof = tmp_path / "typo.toml"
    prof.write_text('[printer]\nbase = "p1s"\nnozzle = 0.6\n', encoding="utf-8")
    p = resolve_profile(None, None, profile_file=prof)
    assert p.nozzle_mm == 0.4 and any("'nozzle'" in n for n in p.notes)


@pytest.mark.parametrize(
    ("name", "content", "match"),
    [
        ("bad.json", "{not json", "invalid JSON"),
        ("list.json", "[1, 2]", "JSON object"),
        ("deep.json", "[" * 100_000 + "]" * 100_000, "nested too deeply|JSON object|invalid JSON"),
        ("nan.json", '{"nozzle_diameter": ["NaN"], "printer_model": "Bambu Lab P1S"}', "not finite"),
        ("word.json", '{"nozzle_diameter": ["wide"], "printer_model": "Bambu Lab P1S"}', "not a number"),
        ("bed.json", '{"printable_area": ["0x0", "banana"], "nozzle_diameter": ["0.4"]}', "XxY"),
        ("loops.json", '{"wall_loops": "2.5"}', "whole number"),
        ("empty.json", '{"version": "1"}', "no settings printlint uses"),
        ("ambiguous.ini", "[printer:A]\nnozzle_diameter = 0.4\n[printer:B]\nnozzle_diameter = 0.6\n", "2 printer presets"),
        ("loop.ini", "[print:A]\ninherits = B\nlayer_height = 0.2\n[print:B]\ninherits = A\n[presets]\nprint = A\n", "circular"),
        ("blank.ini", "# nothing here\n", "no PrusaSlicer settings"),
        ("bundle.orca_printer", "PK", "unzip it"),
    ],
)
def test_malformed_slicer_imports_raise_value_error(tmp_path, name, content, match):
    f = tmp_path / name
    f.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=match):
        resolve_profile(None, None, profile_file=f)


def test_oversized_and_binary_profiles_are_refused_before_parsing(tmp_path):
    big = tmp_path / "big.toml"
    big.write_bytes(b"#" * (MAX_PROFILE_BYTES + 1))
    with pytest.raises(ValueError, match="cap"):
        resolve_profile(None, None, profile_file=big)
    binary = tmp_path / "bin.ini"
    binary.write_bytes(b"\xff\xfe\x00junk")
    with pytest.raises(ValueError, match="UTF-8"):
        resolve_profile(None, None, profile_file=binary)


def test_3mf_without_settings_and_bad_zip(tmp_path):
    plain = tmp_path / "plain.3mf"
    with zipfile.ZipFile(plain, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
    with pytest.raises(ValueError, match="no slicer settings"):
        resolve_profile(None, None, profile_file=plain)
    junk = tmp_path / "junk.3mf"
    junk.write_bytes(b"not a zip")
    with pytest.raises(ValueError, match="not a readable"):
        resolve_profile(None, None, profile_file=junk)


def test_folder_with_two_machine_presets_is_ambiguous(tmp_path):
    for n in ("a", "b"):
        (tmp_path / f"{n}.json").write_text(json.dumps({"type": "machine", "name": n, "nozzle_diameter": ["0.4"]}), encoding="utf-8")
    with pytest.raises(ValueError, match="more than one machine preset"):
        import_slicer_profile(tmp_path)


def test_missing_profile_file_is_a_config_error(tmp_path, capsys):
    stl = _sheet(tmp_path, 2.0)
    assert cli_main(["check", str(stl), "--profile", str(tmp_path / "nope.toml")]) == 2
    assert "not found" in capsys.readouterr().err


@pytest.mark.parametrize("bad", [{"nozzle_mm": 0.0}, {"nozzle_mm": float("inf")}, {"layer_height_mm": -0.1}, {"min_wall_mm": 0.0}])
def test_bad_explicit_values_raise(bad):
    with pytest.raises(ValueError):
        resolve_profile("p1s", "pla", **bad)


def test_every_builtin_printer_variant_resolves():
    for name, printer in PRINTER_PROFILES.items():
        assert printer.variants, name
        for v in printer.variants:
            p = resolve_profile(name, "pla", variant=v.name)
            lo, hi = p.layer_height_range_mm
            assert lo <= p.layer_height_mm <= hi
            assert p.min_wall_mm == round(3 * v.nozzle_mm, 3)
