"""Nozzle/variant precedence tiers, explicit min-wall semantics and slicer-import fidelity.

The slicer fixtures under ``fixtures/slicer_profiles/import_cases`` are trimmed real exports; see SOURCES.md there.
"""

from __future__ import annotations

import json
import struct
import zipfile
from pathlib import Path

import pytest
import trimesh

from printlint import check, resolve_profile
from printlint.cli import main as cli_main
from printlint.mcp_server import call_tool, handle_message
from printlint.profiles import load_profile_file
from printlint.slicer_profiles import _import_model, import_slicer_profile

CASES = Path(__file__).parent / "fixtures" / "slicer_profiles" / "import_cases"


def _sheet(tmp_path: Path, thickness: float) -> Path:
    m = trimesh.creation.box(extents=[30.0, thickness, 20.0])
    m.apply_translation([0, 0, 10.0])
    p = tmp_path / "sheet.stl"
    m.export(p)
    return p


def _toml(tmp_path: Path, text: str, name: str = "job.toml") -> Path:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def _brief(tmp_path: Path, extra: str) -> Path:
    return _toml(tmp_path, f'title = "t"\nrequest = "r"\narchetype = "structural"\nprinter = "p1s"\nmaterial = "pla"\n{extra}', "brief.toml")


# --- 1. Nozzle / variant precedence --------------------------------------------------------------------


def test_explicit_variant_beats_profile_process_nozzle_and_layer(tmp_path):
    prof = _toml(tmp_path, "[process]\nnozzle_mm = 0.4\nlayer_height_mm = 0.2\n")
    p = resolve_profile(None, "pla", profile_file=prof, variant="0.6")
    assert (p.variant, p.nozzle_mm, p.layer_height_mm, p.min_wall_mm) == ("0.6", 0.6, 0.3, 1.8)
    assert any("nozzle_mm 0.4 mm ignored" in n for n in p.notes)
    assert any("layer_height_mm 0.2 mm ignored" in n for n in p.notes)
    # An explicit nozzle still beats the explicit variant (and re-derives from 0.4).
    q = resolve_profile(None, "pla", profile_file=prof, variant="0.6", nozzle_mm=0.4)
    assert (q.nozzle_mm, q.layer_height_mm, q.min_wall_mm) == (0.4, 0.2, 1.2)
    # Within one tier the nozzle wins over the variant (unchanged).
    same_tier = _toml(tmp_path, '[process]\nvariant = "0.6"\nnozzle_mm = 0.4\n', "same.toml")
    assert resolve_profile(None, "pla", profile_file=same_tier).nozzle_mm == 0.4


def test_brief_variant_beats_file_nozzle_but_not_explicit_nozzle(tmp_path):
    stl = _sheet(tmp_path, 2.0)
    prof = _toml(tmp_path, "[process]\nnozzle_mm = 0.4\n")
    brief = _brief(tmp_path, 'variant = "0.6"\n')
    d = check(stl, brief, profile_file=prof).metrics["profile"]
    assert (d["variant"], d["nozzle_mm"], d["layer_height_mm"], d["min_wall_mm"]) == ("0.6", 0.6, 0.3, 1.8)
    d = check(stl, brief, profile_file=prof, nozzle_mm=0.4).metrics["profile"]
    assert (d["nozzle_mm"], d["min_wall_mm"]) == (0.4, 1.2)


def test_explicit_variant_beats_brief_nozzle_and_layer(tmp_path):
    stl = _sheet(tmp_path, 2.0)
    brief = _brief(tmp_path, "nozzle_mm = 0.4\nlayer_height_mm = 0.2\n")
    d = check(stl, brief, variant="0.6").metrics["profile"]
    assert (d["nozzle_mm"], d["layer_height_mm"], d["min_wall_mm"]) == (0.6, 0.3, 1.8)
    # The brief alone keeps its own nozzle and layer.
    d = check(stl, brief).metrics["profile"]
    assert (d["nozzle_mm"], d["layer_height_mm"]) == (0.4, 0.2)


def test_variant_from_above_drops_the_files_layer_range(tmp_path):
    prof = _toml(tmp_path, "[process]\nnozzle_mm = 0.4\nlayer_height_range_mm = [0.06, 0.32]\n")
    p = resolve_profile(None, "pla", profile_file=prof, variant="0.2")  # 0.32 would exceed a 0.2 mm nozzle
    assert p.nozzle_mm == 0.2 and p.layer_height_range_mm == (0.03, 0.16)
    assert any("layer_height_range_mm ignored" in n for n in p.notes)


def test_variant_precedence_matches_on_cli_and_mcp(tmp_path, capsys):
    stl = _sheet(tmp_path, 2.0)
    prof = _toml(tmp_path, "[process]\nnozzle_mm = 0.4\n")
    assert cli_main(["check", str(stl), "--profile", str(prof), "--variant", "0.6", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["metrics"]["profile"]["nozzle_mm"] == 0.6
    assert cli_main(["profiles", "--profile", str(prof), "--variant", "0.6", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["nozzle_mm"] == 0.6
    res = call_tool("printlint_check", {"target": str(stl), "profile": str(prof), "variant": "0.6"})
    assert res["metrics"]["profile"]["nozzle_mm"] == 0.6
    res = call_tool("printlint_profiles", {"profile": str(prof), "variant": "0.6"})
    assert res["resolved"]["nozzle_mm"] == 0.6


# --- 2. Explicit min wall ------------------------------------------------------------------------------


def test_explicit_min_wall_below_the_nozzle_is_kept(tmp_path, capsys):
    stl = _sheet(tmp_path, 0.35)
    rep = check(stl, printer="p1s", min_wall_mm=0.3)
    assert rep.by_check["P006"] is True
    prof = rep.metrics["profile"]
    assert prof["min_wall_mm"] == 0.3 and prof["effective_min_wall_mm"] == 0.3
    assert prof["threshold_sources"]["min_feature_mm"] == "derived"
    # Existing briefs that set min_wall_mm keep their value.
    brief = _brief(tmp_path, "min_wall_mm = 0.3\n")
    assert check(stl, brief).by_check["P006"] is True
    assert cli_main(["check", str(stl), "--printer", "p1s", "--min-wall", "0.3", "--json"]) == 0
    capsys.readouterr()
    assert call_tool("printlint_check", {"target": str(stl), "min_wall_mm": 0.3})["checks"]["P006"] is True
    # A configured min feature (explicit, [process], or a printer/variant value) is a floor.
    rep = check(stl, printer="p1s", min_wall_mm=0.3, min_feature_mm=0.4)
    assert rep.by_check["P006"] is False and rep.metrics["profile"]["effective_min_wall_mm"] == 0.4
    feat = _toml(tmp_path, '[printer]\nbase = "p1s"\nmin_feature_mm = 0.4\n', "feat.toml")
    p = resolve_profile(None, "pla", profile_file=feat, min_wall_mm=0.3)
    assert p.min_wall_mm == 0.3 and p.effective_min_wall_mm == 0.4


def test_default_effective_min_wall_matches_min_wall():
    d = resolve_profile("p1s", "pla").to_dict()
    assert d["effective_min_wall_mm"] == d["min_wall_mm"] == 1.2


# --- 3. Sparse OrcaSlicer user presets ------------------------------------------------------------------


def test_sparse_user_presets_are_classified_by_settings_id():
    imp = import_slicer_profile(CASES / "orca_sparse_user")
    assert imp.data["printer"]["base"] == "p1s" and imp.data["printer"]["nozzle_mm"] == 0.6
    assert imp.data["printer"]["line_width_mm"] == 0.68
    assert imp.data["process"]["layer_height_mm"] == 0.3
    assert "material" not in imp.data
    assert any("does not store its filament type" in n for n in imp.notes)


def test_untyped_presets_are_classified_by_their_keys(tmp_path):
    (tmp_path / "m.json").write_text(json.dumps({"name": "M", "inherits": "X", "nozzle_diameter": ["0.4"], "retraction_length": ["1"]}))
    (tmp_path / "f.json").write_text(json.dumps({"name": "F", "inherits": "Y", "nozzle_temperature": ["220"]}))
    (tmp_path / "p.json").write_text(json.dumps({"name": "P", "inherits": "Z", "layer_height": "0.16"}))
    (tmp_path / "x.json").write_text(json.dumps({"name": "X", "inherits": "W", "version": "1"}))
    imp = import_slicer_profile(tmp_path)
    assert imp.data["process"]["layer_height_mm"] == 0.16 and imp.data["printer"]["nozzle_mm"] == 0.4
    assert any("x.json: could not tell" in n for n in imp.notes)


# --- 4/5. Bed exclusion areas ---------------------------------------------------------------------------


def _square_gcode(path: Path, start_x: float = 117.0) -> Path:
    lines = ["G90", "M82", "G92 E0"]
    e = 0
    for z in (0.2, 0.4, 0.6):
        lines += [f"G1 Z{z} F600", f"G1 X{start_x} Y117 F3000"]
        for x, y in ((137, 117), (137, 137), (117, 137), (117, 117)):
            e += 1
            lines.append(f"G1 X{x} Y{y} E{e} F1800")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_ring_exclusion_area_is_a_border_not_the_whole_bed(tmp_path):
    p = resolve_profile(None, "pla", profile_file=CASES / "orca_kobra3_machine.json")
    assert sorted(p.exclusion_zones_mm) == [
        (0.0, 0.0, 255.0, 2.0),
        (0.0, 2.0, 2.0, 253.0),
        (0.0, 253.0, 255.0, 255.0),
        (253.0, 2.0, 255.0, 253.0),
    ]
    centre = check(_square_gcode(tmp_path / "centre.gcode"), profile_file=CASES / "orca_kobra3_machine.json")
    assert centre.by_check["G001"] is True
    edge = check(_square_gcode(tmp_path / "edge.gcode", start_x=1.0), profile_file=CASES / "orca_kobra3_machine.json")
    assert edge.by_check["G001"] is False


def test_comma_joined_exclusion_entries_are_split():
    p = resolve_profile(None, "pla", profile_file=CASES / "orca_qidi_q2_machine.json")
    assert p.exclusion_zones_mm == ((0.0, 0.0, 11.0, 16.0),) and p.bed_mm[:2] == (270.0, 270.0)


def test_l_shaped_and_non_rectilinear_exclusion_areas(tmp_path):
    base = {"printer_model": "Bambu Lab P1S", "nozzle_diameter": ["0.4"], "printable_area": ["0x0", "256x0", "256x256", "0x256"]}
    ell = tmp_path / "ell.config"
    ell.write_text(json.dumps({**base, "bed_exclude_area": ["0x0", "20x0", "20x10", "10x10", "10x30", "0x30"]}))
    zones = resolve_profile(None, None, profile_file=ell).exclusion_zones_mm
    assert sorted(zones) == [(0.0, 0.0, 20.0, 10.0), (0.0, 10.0, 10.0, 30.0)]
    tri = tmp_path / "tri.config"
    tri.write_text(json.dumps({**base, "bed_exclude_area": ["0x0", "20x0", "0x20"]}))
    p = resolve_profile(None, None, profile_file=tri)
    assert p.exclusion_zones_mm == ((0.0, 0.0, 18.0, 28.0),)  # the built-in p1s zone stays; nothing new imported
    assert any("not made of axis-aligned edges" in n for n in p.notes)
    many = tmp_path / "many.config"
    many.write_text(json.dumps({**base, "bed_exclude_area": [f"{i}x{i}" for i in range(1_001)]}))
    with pytest.raises(ValueError, match="more than 1000 points"):
        resolve_profile(None, None, profile_file=many)


# --- 6/7. Line widths -----------------------------------------------------------------------------------


def test_prusa_percent_width_is_of_layer_height():
    p = resolve_profile(None, "pla", profile_file=CASES / "prusa_pct_width.ini")
    assert p.line_width_mm == 0.4  # 200% of the 0.2 mm layer, as PrusaSlicer prints it


def test_orca_percent_width_is_of_nozzle(tmp_path):
    f = tmp_path / "proc.json"
    f.write_text(json.dumps({"type": "process", "name": "P", "nozzle_diameter": ["0.6"], "inner_wall_line_width": "110%"}))
    assert import_slicer_profile(f).data["printer"]["line_width_mm"] == 0.66


def test_zero_widths_fall_back_like_the_slicer(tmp_path):
    assert resolve_profile(None, "pla", profile_file=CASES / "prusa_auto_perimeter_width.ini").line_width_mm == 0.5
    imp = import_slicer_profile(CASES / "prusa_layer_035.ini")
    assert imp.data["printer"]["line_width_mm"] == 0.45  # both 0: PrusaSlicer's automatic 1.125 x nozzle
    orca = tmp_path / "orca.config"
    orca.write_text(json.dumps({"nozzle_diameter": ["0.4"], "inner_wall_line_width": "0", "line_width": "0.48"}))
    assert import_slicer_profile(orca).data["printer"]["line_width_mm"] == 0.48
    orca.write_text(json.dumps({"nozzle_diameter": ["0.4"], "inner_wall_line_width": "0", "line_width": "0", "layer_height": "0.2"}))
    imp = import_slicer_profile(orca)
    assert "line_width_mm" not in imp.data.get("printer", {}) and any("automatic" in n for n in imp.notes)


@pytest.mark.parametrize("value", ["-0.4", "wide", "nan"])
def test_malformed_widths_are_errors(tmp_path, value):
    f = tmp_path / "bad.config"
    f.write_text(json.dumps({"nozzle_diameter": ["0.4"], "inner_wall_line_width": value}))
    with pytest.raises(ValueError, match="inner_wall_line_width"):
        import_slicer_profile(f)


# --- 8. Layer heights -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fixture", "layer"),
    [("prusa_layer_035.ini", 0.35), ("prusa_layer_above_max.ini", 0.3), ("bambu_p1s_layer_032_project_settings.config", 0.32)],
)
def test_slicer_fixed_layer_is_never_rejected_by_adaptive_limits(fixture, layer):
    p = resolve_profile(None, None, profile_file=CASES / fixture)
    assert p.layer_height_mm == layer
    assert any("adaptive-layer limits" in n for n in p.notes)
    lo, hi = p.layer_height_range_mm
    assert lo <= layer <= hi <= p.nozzle_mm
    # Also with an explicit printer (a brief always names one), where [printer] is ignored.
    assert resolve_profile("generic", "pla", profile_file=CASES / fixture).layer_height_mm == layer


def test_imported_range_is_widened_only_to_the_selected_layer():
    p = resolve_profile(None, None, profile_file=CASES / "prusa_layer_035.ini")
    assert p.layer_height_range_mm == (0.06, 0.35)
    with pytest.raises(ValueError, match="outside"):
        resolve_profile(None, None, profile_file=CASES / "prusa_layer_035.ini", layer_height_mm=0.38)


def test_native_toml_hard_range_still_rejects(tmp_path):
    prof = _toml(tmp_path, '[printer]\nbase = "p1s"\nlayer_height_range_mm = [0.08, 0.28]\n[process]\nlayer_height_mm = 0.32\n')
    with pytest.raises(ValueError, match="outside the 0.08..0.28 mm range"):
        resolve_profile(None, None, profile_file=prof)


LH035 = CASES / "prusa_layer_035.ini"  # 0.35 mm layer on a 0.4 mm nozzle


def test_imported_widening_is_provenance_not_a_profile_key():
    imp = import_slicer_profile(LH035)
    assert (imp.slicer_layer.layer_height_mm, imp.slicer_layer.nozzle_mm) == (0.35, 0.4)
    assert "layer_height_range_mm" not in imp.data.get("process", {})
    assert "layer_height_range_mm" not in load_profile_file(LH035).get("process", {})
    p = resolve_profile(None, None, profile_file=LH035)
    assert not any("unknown key" in n for n in p.notes)
    assert any("range is widened to include it" in n for n in p.notes)


@pytest.mark.parametrize(("nozzle", "layer", "rng"), [(0.6, 0.4, (0.09, 0.48)), (0.8, 0.5, (0.12, 0.64))])
def test_imported_widening_does_not_follow_a_different_nozzle(nozzle, layer, rng):
    p = resolve_profile(None, None, profile_file=LH035, nozzle_mm=nozzle, layer_height_mm=layer)
    assert (p.nozzle_mm, p.layer_height_mm, p.layer_height_range_mm) == (nozzle, layer, rng)
    q = resolve_profile("generic", "pla", profile_file=LH035, nozzle_mm=nozzle, layer_height_mm=layer)
    assert q.layer_height_range_mm == rng
    # A smaller nozzle gets its own range, not one widened to the 0.4 mm nozzle's 0.35 mm layer.
    r = resolve_profile(None, None, profile_file=LH035, nozzle_mm=0.2, layer_height_mm=0.1)
    assert r.layer_height_range_mm == (0.03, 0.16)
    assert any("set for a 0.4 mm nozzle" in n for n in r.notes)


def test_imported_widening_with_brief_nozzle_and_same_nozzle(tmp_path):
    stl = _sheet(tmp_path, 2.0)
    d = check(stl, _brief(tmp_path, "nozzle_mm = 0.6\nlayer_height_mm = 0.4\n"), profile_file=LH035).metrics["profile"]
    assert (d["nozzle_mm"], d["layer_height_mm"], d["layer_height_range_mm"]) == (0.6, 0.4, [0.09, 0.48])
    # The same nozzle as the import (stated explicitly, by the brief, or by an explicit printer) keeps the widening.
    for prof in (
        resolve_profile(None, None, profile_file=LH035, nozzle_mm=0.4),
        resolve_profile("generic", "pla", profile_file=LH035),
        resolve_profile("p1s", "pla", profile_file=LH035, brief_values={"nozzle_mm": 0.4}),
    ):
        assert (prof.layer_height_mm, prof.layer_height_range_mm) == (0.35, (0.06, 0.35))
    d = check(stl, _brief(tmp_path, "nozzle_mm = 0.4\n"), profile_file=LH035).metrics["profile"]
    assert (d["layer_height_mm"], d["layer_height_range_mm"]) == (0.35, [0.06, 0.35])


def test_imported_widening_matches_on_cli_and_mcp(tmp_path, capsys):
    stl = _sheet(tmp_path, 2.0)
    args = ["--profile", str(LH035), "--nozzle", "0.6", "--layer-height", "0.4", "--json"]
    assert cli_main(["check", str(stl), *args]) == 0
    assert json.loads(capsys.readouterr().out)["metrics"]["profile"]["layer_height_range_mm"] == [0.09, 0.48]
    assert cli_main(["profiles", *args]) == 0
    assert json.loads(capsys.readouterr().out)["layer_height_range_mm"] == [0.09, 0.48]
    mcp = {"profile": str(LH035), "nozzle_mm": 0.6, "layer_height_mm": 0.4}
    res = call_tool("printlint_check", {"target": str(stl), **mcp})
    assert res["metrics"]["profile"]["layer_height_range_mm"] == [0.09, 0.48]
    assert call_tool("printlint_profiles", mcp)["resolved"]["layer_height_range_mm"] == [0.09, 0.48]


def test_native_toml_range_stays_hard_when_the_nozzle_changes(tmp_path):
    prof = _toml(tmp_path, '[printer]\nbase = "p1s"\n[process]\nlayer_height_range_mm = [0.08, 0.28]\nlayer_height_mm = 0.2\n')
    p = resolve_profile(None, None, profile_file=prof, nozzle_mm=0.6, layer_height_mm=0.25)
    assert p.layer_height_range_mm == (0.08, 0.28)
    assert p.threshold_sources()["layer_height_range_mm"] == "explicit"
    with pytest.raises(ValueError, match="outside the 0.08..0.28 mm range"):
        resolve_profile(None, None, profile_file=prof, nozzle_mm=0.6, layer_height_mm=0.4)


# --- 9. Bundle selections -------------------------------------------------------------------------------


def test_bundle_never_substitutes_an_unselected_preset(tmp_path, capsys):
    with pytest.raises(ValueError, match="selects printer preset 'Original Prusa MK4 0.6 nozzle'.*Export Config"):
        resolve_profile(None, None, profile_file=CASES / "prusa_bundle_system_selection.ini")
    stl = _sheet(tmp_path, 2.0)
    assert cli_main(["check", str(stl), "--profile", str(CASES / "prusa_bundle_system_selection.ini")]) == 2
    assert "not stored in this bundle" in capsys.readouterr().err


def test_bundle_with_a_system_print_selection_notes_defaults(tmp_path):
    f = tmp_path / "b.ini"
    f.write_text(
        "[printer:Mine]\nprinter_model = MK4\nnozzle_diameter = 0.4\n[print:Draft]\nlayer_height = 0.3\n"
        "[presets]\nprinter = Mine\nprint = 0.20mm SPEED @MK4\n",
        encoding="utf-8",
    )
    imp = import_slicer_profile(f)
    assert "process" not in imp.data and imp.data["printer"]["base"] == "mk4"
    assert any("print preset '0.20mm SPEED @MK4'" in n for n in imp.notes)


# --- 10. Corrupt archives -------------------------------------------------------------------------------


def _patched_zip(path: Path, *, method: int = zipfile.ZIP_STORED, flag: int = 0, method_id: int | None = None) -> Path:
    payload = b'{"nozzle_diameter": ["0.4"], "layer_height": "0.2", "pad": "' + b"x" * 64 + b'"}'
    with zipfile.ZipFile(path, "w", compression=method) as zf:
        zf.writestr("Metadata/project_settings.config", payload)
    raw = bytearray(path.read_bytes())
    for sig, flag_off in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        at = raw.index(sig)
        if flag:
            raw[at + flag_off : at + flag_off + 2] = struct.pack("<H", flag)
        if method_id is not None:
            raw[at + flag_off + 2 : at + flag_off + 4] = struct.pack("<H", method_id)
    path.write_bytes(bytes(raw))
    return path


def _corrupt(path: Path, kind: str) -> Path:
    if kind == "crc":
        p = _patched_zip(path)
        raw = bytearray(p.read_bytes())
        data_at = 30 + len("Metadata/project_settings.config")
        raw[data_at + 5] ^= 0x01
        p.write_bytes(bytes(raw))
        return p
    if kind == "deflate":
        p = _patched_zip(path, method=zipfile.ZIP_DEFLATED)
        raw = bytearray(p.read_bytes())
        data_at = 30 + len("Metadata/project_settings.config")
        raw[data_at] = 0xFF  # invalid deflate block type
        p.write_bytes(bytes(raw))
        return p
    if kind == "method":
        return _patched_zip(path, method_id=99)
    if kind == "lzma":
        p = _patched_zip(path, method=zipfile.ZIP_LZMA)
        raw = bytearray(p.read_bytes())
        data_at = 30 + len("Metadata/project_settings.config") + 12
        for i in range(data_at, data_at + 16):
            raw[i] ^= 0xFF
        p.write_bytes(bytes(raw))
        return p
    return _patched_zip(path, flag=0x1)  # "encrypted"


@pytest.mark.parametrize("kind", ["crc", "deflate", "method", "encrypted", "lzma"])
def test_corrupt_project_archives_are_config_errors(tmp_path, capsys, kind):
    bad = _corrupt(tmp_path / f"{kind}.3mf", kind)
    with pytest.raises(ValueError, match="not a readable 3MF/ZIP archive"):
        resolve_profile(None, None, profile_file=bad)
    stl = _sheet(tmp_path, 2.0)
    assert cli_main(["check", str(stl), "--profile", str(bad)]) == 2
    assert "not a readable" in capsys.readouterr().err
    resp = handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "printlint_check", "arguments": {"target": str(stl), "profile": str(bad)}},
        }
    )
    assert resp is not None and resp["result"]["isError"] is True
    assert "not a readable" in resp["result"]["content"][0]["text"]


# --- 11. Printer model recognition ----------------------------------------------------------------------


@pytest.mark.parametrize("folder", ["voron_250_user", "ender3_s1plus_user"])
def test_partial_presets_never_borrow_another_models_bed(folder):
    p = resolve_profile(None, None, profile_file=CASES / folder)
    assert p.printer.name == "generic"
    notes = " ".join(p.notes)
    assert "not an exact match" in notes and "bed size unknown" in notes


@pytest.mark.parametrize(
    ("name", "base"),
    [
        ("Voron 2.4 350 0.4 nozzle", "voron24_350"),
        ("Voron 2.4 250 0.4 nozzle", None),
        ("Voron 2.4 300", None),
        ("Creality Ender-3 0.4 nozzle", "ender3"),
        ("Creality Ender-3 V2 0.4 nozzle", "ender3"),
        ("Creality Ender-3 Pro", "ender3"),
        ("Creality Ender-3 S1 Plus 0.4 nozzle", None),
        ("Creality Ender-3 V3 SE 0.4 nozzle", None),
        ("Creality Ender-3 Max", None),
        ("Original Prusa MK4S 0.4 nozzle", "mk4"),
        ("Original Prusa MK4IS 0.6 nozzle", "mk4"),
        ("Bambu Lab A1 mini 0.4 nozzle", "a1mini"),
        ("Bambu Lab A1 0.4 nozzle", "a1"),
        ("Bambu Lab X1 Carbon 0.4 nozzle", "x1c"),
        ("Bambu Lab P1S 0.6 nozzle", "p1s"),
        ("Anycubic Kobra 3 0.4 nozzle", None),
    ],
)
def test_import_model_recognition_is_exact(name, base):
    assert _import_model(name) == base
