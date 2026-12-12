from zipfile import ZipFile

import pytest

from printlint import check

MOVES = "G28\nM109 S210\nG90\nM83\nG1 X40 Y40 Z0.2 F1200\nG1 X60 E1\nG1 Y60 E1\nG1 X40 E1\nG1 Y40 E1\nM104 S0\nM84\n"
STOCK = "Creality Ender-3 (0.4 mm nozzle)"


def sliced(tmp_path, **fields):
    path = tmp_path / "job.gcode"
    path.write_text("".join(f"; {key} = {value}\n" for key, value in fields.items()) + MOVES)
    return path


@pytest.mark.parametrize("variant", ["BLTouch", "Pro", "Neo", "V2", "V2 Neo", "S1", "S1 Pro", "S1 Plus", "Max", "Max Neo"])
def test_ender3_variants_are_not_stock(tmp_path, variant):
    compact = "ENDER3" + variant.upper().replace(" ", "")
    name = f"Creality Ender-3 {variant}"
    for label in (compact, name, f"{name} (0.4 mm nozzle)"):
        report = check(sliced(tmp_path, printer_model=label), printer="ender3")
        (error,) = [row for row in report.errors if row.rule == "G008" and not row.ok]
        assert label in error.plain
        assert "Slice again" in error.fix and "--printer" not in error.fix


@pytest.mark.parametrize(
    "field,variant",
    [
        ("printer_model", "ENDER3V2"),
        ("printer_model_id", "ENDER3S1PLUS"),
        ("printer_settings_id", "Creality Ender-3 V2 (0.4 mm nozzle)"),
    ],
)
def test_ender3_variant_outweighs_conflicting_stock_fields(tmp_path, field, variant):
    fields = dict(printer_model="Creality Ender-3", printer_model_id="ENDER3", printer_settings_id=STOCK)
    fields[field] = variant
    report = check(sliced(tmp_path, **fields), printer="ender3")
    assert report.by_check["G008"] is False
    assert any(variant in row.plain for row in report.errors if row.rule == "G008")


@pytest.mark.parametrize("label", ["ENDER3", "Creality Ender-3", STOCK])
def test_ender3_stock_is_recognized(tmp_path, label):
    job = sliced(tmp_path, printer_settings_id=label)
    assert check(job, printer="ender3").passed_strict
    assert check(job, printer="mk4").by_check["G008"] is False


@pytest.mark.parametrize("label", ["ENDER3V20", "Creality Ender-3 Experimental", "Not an Ender-3", "Unknown"])
def test_unknown_label_does_not_identify_a_printer(tmp_path, label):
    job = sliced(tmp_path, printer_model=label)
    for printer in ("ender3", "mk4"):
        report = check(job, printer=printer)
        assert report.passed_strict
        assert not any("matches" in row.message for row in report.findings if row.rule == "G008")


def test_ender3_drift_uses_profile_base(tmp_path):
    profile = tmp_path / "printer.toml"
    profile.write_text('[printer]\nbase="ender3"\nname="Workshop"\n')
    assert check(sliced(tmp_path, printer_model="ENDER3"), profile_file=profile).passed_strict
    variant = sliced(tmp_path, printer_model="ENDER3V2")
    assert check(variant, profile_file=profile).by_check["G008"] is False
    assert check(variant, printer="generic").passed_strict
    assert any(row.rule == "G008" and not row.ok for row in check(variant).warnings)


def test_ender3_variant_stays_on_its_numbered_plate(tmp_path):
    archive = tmp_path / "pair.gcode.3mf"
    with ZipFile(archive, "w") as bundle:
        for number in (2, 10):
            bundle.writestr(f"Metadata/plate_{number}.gcode", f"; printer_settings_id = {STOCK}\n{MOVES}")
        bundle.writestr(
            "Metadata/slice_info.config",
            '<config><plate><metadata key="index" value="10"/><metadata key="printer_model_id" value="ENDER3V2"/></plate>'
            '<plate><metadata key="index" value="2"/><metadata key="printer_model_id" value="ENDER3"/></plate></config>',
        )
    assert check(archive, printer="ender3", plate=2).passed_strict
    for selection in (None, 10):
        report = check(archive, printer="ender3", plate=selection)
        assert [row.part for row in report.errors if row.rule == "G008" and not row.ok] == ["pair.gcode.3mf:plate_10"]
