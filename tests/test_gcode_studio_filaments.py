"""Plate-local filament declarations in Studio exports. All paths are synthetic."""

import zipfile

import pytest

from printlint import check, parse_gcode


def _studio(
    ids="1,3",
    weights="2.45,1.26",
    lengths="807.64,409.09",
    tools=(0, 2, 0),
    types="PLA;PLA;PETG",
    density="1.26,1.26,1.28",
    sequence="by layer",
):
    lines = ["; HEADER_BLOCK_START", "; BambuStudio 02.09.02.65"]
    if lengths is not None:
        lines.append(f"; total filament length [mm] : {lengths}")
    if weights is not None:
        lines.append(f"; total filament weight [g] : {weights}")
    if ids is not None:
        lines.append(f"; filament: {ids}")
    lines.extend(
        [
            "; HEADER_BLOCK_END",
            "; CONFIG_BLOCK_START",
            f"; filament_type = {types}",
            f"; filament_density = {density}",
            f"; print_sequence = {sequence}",
            "; CONFIG_BLOCK_END",
            "G90",
            "M83",
            "G28",
            "M140 S55",
            "M104 S220",
            ";Z:0.2",
            "G0 X100 Y100 Z0.2",
            "; FEATURE: Outer wall",
        ]
    )
    for i, tool in enumerate(tools):
        if tool is not None:
            lines.append(f"T{tool}")
        lines.append(f"G1 X{110 + 10 * i} E1 F300")
    lines.extend(["M104 S0", "M140 S0", "M84", "T65535"])
    return "\n".join(lines) + "\n"


def _job(tmp_path, code, xml=None):
    if xml is None:
        target = tmp_path / "job.gcode"
        target.write_text(code)
    else:
        target = tmp_path / "job.gcode.3mf"
        with zipfile.ZipFile(target, "w") as archive:
            archive.writestr("Metadata/plate_1.gcode", code)
            archive.writestr(
                "Metadata/slice_info.config", '<config><plate><metadata key="printer_model_id" value="N7"/>' + xml + "</plate></config>"
            )
    return target


def _slots(analysis):
    return [(f["id"], f["type"], f["used_g"]) for f in analysis.filaments]


def _findings(target, rule, material="pla"):
    return [f for f in check(target, printer="p2s", material=material).findings if f.rule == rule]


@pytest.mark.parametrize("tools", [(0, 2, 0), (2, 0, 2)])
def test_sparse_weights_follow_ids_even_when_first_use_is_reversed(tmp_path, tools):
    target = _job(tmp_path, _studio(tools=tools))
    analysis = parse_gcode(target)
    assert _slots(analysis) == [("1", "PLA", 2.45), ("3", "PETG", 1.26)]
    assert analysis.filament_g == 3.71
    assert analysis.used_filament_count == analysis.tool_changes == 2
    assert [f.ok for f in _findings(target, "G006")] == [True]
    for material in ("pla", "petg", "abs"):
        assert [f.ok for f in _findings(target, "G008", material)] == [material != "abs"]
    (advice,) = _findings(target, "G010")
    assert advice.ok and advice.hint["usage_unknown"]


def test_contiguous_colors_keep_both_weights_without_the_idle_family(tmp_path):
    target = _job(tmp_path, _studio("1,2", "1.81,1.31", "597.45,432.70", (0, 1, 0)))
    analysis = parse_gcode(target)
    assert _slots(analysis) == [("1", "PLA", 1.81), ("2", "PLA", 1.31)]
    assert analysis.filament_g == 3.12 and analysis.used_filament_count == 2
    assert not _findings(target, "G010")
    assert [f.ok for f in _findings(target, "G008", "petg")] == [False]


@pytest.mark.parametrize(("slot", "types"), [(1, "PETG;PLA"), (2, "PLA;PETG")])
@pytest.mark.parametrize("grams", ["16.55", "", None])
def test_one_active_slot_skips_configured_material_without_inventing_grams(tmp_path, slot, types, grams):
    tool = slot - 1
    code = _studio(str(slot), grams, "5374.79", (tool, tool), types, "1.28,1.28")
    target = _job(tmp_path, code)
    analysis = parse_gcode(target)
    assert _slots(analysis) == [(str(slot), "PETG", 16.55 if grams else None)]
    assert not _findings(target, "G010")
    assert check(target, printer="p2s", material="petg").passed_strict
    assert [f.ok for f in _findings(target, "G008", "pla")] == [False]
    assert not check(target, printer="p2s", material="pla").passed_strict


MIXED_XML = (
    '<filament id="1" type="PLA" used_g="2.45" used_for_object="true"/><filament id="3" type="PETG" used_g="1.26" used_for_object="true"/>'
)


@pytest.mark.parametrize("xml", [None, MIXED_XML])
@pytest.mark.parametrize("bad_slot", [2, 3])
def test_compact_usage_does_not_transfer_density_errors(tmp_path, xml, bad_slot):
    density = "1.26,0,1.28" if bad_slot == 2 else "1.26,1.26,0"
    target = _job(tmp_path, _studio(density=density), xml)
    analysis = parse_gcode(target)
    assert _slots(analysis) == [("1", "PLA", 2.45), ("3", "PETG", 1.26)]
    masses = analysis.filament_g, analysis.flush_g, analysis.prime_tower_g
    assert masses == ((3.71, 0, 0) if bad_slot == 2 else (None, None, None))
    assert analysis.invalid_density_slots == (() if bad_slot == 2 else (3,))
    (finding,) = _findings(target, "G008")
    assert finding.ok == (bad_slot == 2)
    if bad_slot == 3:
        assert finding.severity == "error" and "slot 3" in finding.message


@pytest.mark.parametrize(
    "ids",
    [
        None,
        "",
        "3,1",
        "1,1",
        "1,2",
        "1,2,3",
        "0,3",
        "1,4",
        "1,256",
        "1,,3",
        "1;3",
        "1,3,",
        "1,+3",
        "1,3.0",
        "1,3\n; filament: 1,2",
        pytest.param("1," + "3" * 5000, id="overlong-id"),
        pytest.param(",".join(map(str, range(1, 257))), id="too-many-ids"),
    ],
)
def test_missing_or_unreliable_plan_keeps_total_without_confirming_slot_weights(tmp_path, ids):
    target = _job(tmp_path, _studio(ids=ids, density="1.26,0,1.28"))
    analysis = parse_gcode(target)
    assert analysis.filament_g == 3.71
    assert not analysis.declared_filament_types
    assert not any(f["used_g"] is not None for f in analysis.filaments)
    assert not analysis.invalid_density_slots
    assert [f.ok for f in _findings(target, "G008")] == [False]
    assert not check(target, printer="p2s", material="pla").passed_strict


@pytest.mark.parametrize(
    "extra",
    [
        "; filament_map = 1,1,1\n",
        "; filament_map = 2,1,1\n",
        "; filament_map = 1,1,2\n",
    ],
)
def test_nozzle_mapping_does_not_reorder_weights(tmp_path, extra):
    analysis = parse_gcode(_job(tmp_path, extra + _studio(tools=(2, 0, 2))))
    assert _slots(analysis) == [("1", "PLA", 2.45), ("3", "PETG", 1.26)]


@pytest.mark.parametrize(
    "change",
    [
        {"lengths": "807.64"},
        {"lengths": "807.64,,409.09"},
        {"weights": "2.45,,1.26"},
        {"weights": "2.45,bad"},
        {"weights": "3.71"},
        {"sequence": "by object"},
    ],
)
def test_compact_grams_require_aligned_by_layer_evidence(tmp_path, change):
    analysis = parse_gcode(_job(tmp_path, _studio(**change)))
    assert not any(f["used_g"] is not None for f in analysis.filaments)


def test_implicit_only_cannot_corroborate_a_nonfirst_plan(tmp_path):
    target = _job(tmp_path, _studio("2", "1", "320", (None,)))
    analysis = parse_gcode(target)
    assert not analysis.declared_filament_types
    assert not any(f["used_g"] is not None for f in analysis.filaments)
    assert [f.ok for f in _findings(target, "G008")] == [False]


def test_idle_commands_do_not_corroborate_a_stale_slot(tmp_path):
    code = _studio(tools=(0,)).replace("M104 S0", "T2\nG0 X150\nG1 E0.1\nM104 S0")
    analysis = parse_gcode(_job(tmp_path, code))
    assert analysis.tool_changes == 1
    assert not analysis.declared_filament_types
    assert not any(f["used_g"] is not None for f in analysis.filaments)


def test_empty_inventory_entry_keeps_its_index(tmp_path):
    analysis = parse_gcode(_job(tmp_path, _studio(types="PLA;;PETG")))
    assert _slots(analysis) == [("1", "PLA", 2.45), ("3", "PETG", 1.26)]


@pytest.mark.parametrize("middle_deposits", [True, False])
def test_full_width_rounded_zero_is_not_a_missing_position(tmp_path, middle_deposits):
    code = _studio(
        "1,2,3" if middle_deposits else "1,3",
        "2.45,0.00,1.26",
        "807.64,0,409.09",
        (0, 1, 2) if middle_deposits else (0, 2),
        "PLA;PETG;PLA",
        "1.26,0,1.26",
    )
    target = _job(tmp_path, code)
    analysis = parse_gcode(target)
    slots = [("1", "PLA", 2.45), ("3", "PLA", 1.26)]
    if middle_deposits:
        slots.insert(1, ("2", "PETG", 0.0))
        assert analysis.invalid_density_slots == (2,)
        assert analysis.filament_g is None
        (advice,) = _findings(target, "G010")
        assert advice.ok and advice.hint["usage_unknown"]
    else:
        assert analysis.filament_g == 3.71
        assert not _findings(target, "G010")
    assert _slots(analysis) == slots


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ('used_for_object="true"', False),
        ('used_for_object="false" used_for_support="true"', True),
        ('used_for_object="false" used_for_support="false"', None),
    ],
)
def test_xml_roles_override_stale_raw_plan_and_survive_rounded_mass(tmp_path, kind, expected):
    xml = (
        f'<filament id="1" type="PLA" used_g="2.45" used_for_object="true"/><filament id="3" type="PETG" used_g="0" used_m="0.01" {kind}/>'
    )
    target = _job(tmp_path, _studio(ids="1,2", density="1.26,0,1.28"), xml)
    analysis = parse_gcode(target)
    assert _slots(analysis) == [("1", "PLA", 2.45), ("3", "PETG", 0)]
    assert analysis.filament_g == 3.71 and not analysis.has_invalid_density
    assert [f.ok for f in _findings(target, "G010")] == ([] if expected is None else [expected])
    assert [f.ok for f in _findings(target, "G008", "petg")] == [True]


@pytest.mark.parametrize("types", ["", "PLA;PLA"])
def test_short_or_missing_types_do_not_promote_an_idle_density_over_xml(tmp_path, types):
    target = _job(tmp_path, _studio(ids=None, types=types, density="1.26,0,1.28"), MIXED_XML)
    analysis = parse_gcode(target)
    assert not analysis.has_invalid_density and analysis.filament_g == 3.71
    assert _slots(analysis) == [("1", "PLA", 2.45), ("3", "PETG", 1.26)]


@pytest.mark.parametrize(
    ("header", "expected", "bad"),
    [
        ("", [], ()),
        ("; filament used [g] = 1,2", [("1", None, 1), ("2", None, 2)], (2,)),
        ("; filament used [g] = 1,,2", [("1", None, 1), ("3", None, 2)], (3,)),
        ("; filament_type = PLA\n; filament used [g] = 2.4 4.4", [("1", "PLA", 2.4), ("2", "PLA", 4.4)], (2,)),
    ],
)
def test_ordinary_positional_usage_and_density_only_headers(tmp_path, header, expected, bad):
    target = _job(tmp_path, f"; filament_density = 1.26,0,0\n{header}\nM83\nG0 X70 Y80 Z0.2\nG1 X90 E1\n")
    analysis = parse_gcode(target)
    assert _slots(analysis) == expected
    assert analysis.invalid_density_slots == bad


def test_implicit_start_counts_for_density_without_proving_mass_order(tmp_path):
    target = _job(tmp_path, _studio(tools=(None, 2), density="0,1.26,1.28"))
    analysis = parse_gcode(target)
    assert analysis.invalid_density_slots == (1,)
    assert not any(f["used_g"] is not None for f in analysis.filaments)


def test_unnamed_active_slot_cannot_confirm_a_configured_family(tmp_path):
    target = _job(tmp_path, _studio("3", "2", "600", (2,), types="PLA;PETG;"))
    analysis = parse_gcode(target)
    assert not analysis.declared_filament_types
    assert [f.ok for f in _findings(target, "G008")] == [False]


def test_xml_usage_without_a_type_indexes_only_the_used_project_slot(tmp_path):
    code = _studio("1", "2", "600", (2,), types="")
    target = _job(tmp_path, code, '<filament id="3" used_g="2" used_for_object="true"/>')
    with zipfile.ZipFile(target, "a") as archive:
        archive.writestr("Metadata/project_settings.config", '{"filament_type": ["PLA", "", "PETG"]}')
    analysis = parse_gcode(target)
    assert _slots(analysis) == [("3", "PETG", 2)]
    assert [f.ok for f in _findings(target, "G008", "pla")] == [False]


def test_scalar_slot_without_usage_keeps_identity_separate_from_estimated_plate_mass(tmp_path):
    target = _job(tmp_path, _studio("3", None, None, (2,)))
    analysis = parse_gcode(target)
    assert _slots(analysis) == [("3", "PETG", None)]
    assert [f.ok for f in _findings(target, "G008", "pla")] == [False]


@pytest.mark.parametrize("feature", ["Support interface", "Prime tower"])
def test_raw_usage_does_not_assign_model_roles_from_depositing_tools(tmp_path, feature):
    code = _studio().replace("T2\n", f"T2\n; FEATURE: {feature}\n")
    target = _job(tmp_path, code)
    assert _slots(parse_gcode(target)) == [("1", "PLA", 2.45), ("3", "PETG", 1.26)]
    (advice,) = _findings(target, "G010")
    assert advice.ok and advice.hint["usage_unknown"]


@pytest.mark.parametrize(
    "change",
    [
        "; filament_type = PETG;PLA;PLA\n",
        "; filament_is_mixed = 0,0,1\n",
        "; total filament weight [g] : 3.00,0.71\n",
    ],
)
def test_conflicting_inventory_or_accounting_does_not_certify_a_mapping(tmp_path, change):
    target = _job(tmp_path, _studio() + change)
    analysis = parse_gcode(target)
    assert not any(f["used_g"] is not None for f in analysis.filaments)
    assert [f.ok for f in _findings(target, "G008")] == [False]


def test_known_printer_does_not_let_a_stale_scalar_plan_pass_strict(tmp_path):
    target = _job(tmp_path, "; printer_model_id = N7\n" + _studio("1", "1.00", None, (2,)))
    report = check(target, printer="p2s", material="pla")
    assert not report.passed_strict
    assert any(f.rule == "G008" and not f.ok and "filament" in f.message for f in report.warnings)
    assert not parse_gcode(target).declared_filament_types


def test_missing_roles_are_not_a_model_claim_for_other_families(tmp_path):
    target = _job(tmp_path, _studio(types="PLA;PLA;TPU"))
    (advice,) = _findings(target, "G010")
    assert advice.ok and advice.hint["usage_unknown"]
    assert "model materials" not in advice.message


def test_full_width_zero_keeps_later_weight_even_for_a_larger_plan(tmp_path):
    code = _studio("1,2,3", "2.45,0.00,1.26", "807.64,0,409.09", (0, 2), density="1.26,0,1.28")
    analysis = parse_gcode(_job(tmp_path, code))
    assert _slots(analysis) == [("1", "PLA", 2.45), ("3", "PETG", 1.26)]
    assert analysis.filament_g == 3.71


@pytest.mark.parametrize("types", ["PLA;Unknown", "PLA;"])
def test_unidentified_material_does_not_pass_strict(tmp_path, types):
    target = _job(tmp_path, _studio("2", "1", "300", (1,), types=types))
    assert not check(target, printer="p2s").passed_strict
    assert [f.ok for f in _findings(target, "G008")] == [False]


@pytest.mark.parametrize("quantity", ["", 'used_g="0.00"', 'used_g="1.00"'])
def test_xml_inventory_without_usage_cannot_override_identified_deposition(tmp_path, quantity):
    code = _studio("2", "1.00", "300", (1,), types="PLA;PETG", density="1.26,1.28")
    xml = f'<filament id="1" type="PLA"/><filament id="2" type="PETG" {quantity}/>'
    target = _job(tmp_path, code, xml)
    assert parse_gcode(target).declared_filament_types == ("PETG",)
    assert [f.ok for f in _findings(target, "G008", "pla")] == [False]
    assert not _findings(target, "G010")
