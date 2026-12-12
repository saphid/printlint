"""Small, generated SL1 archives. No printer, slicer or vendor job required."""

import hashlib
import json
import zipfile
from dataclasses import asdict
from io import BytesIO

import pytest
from PIL import Image

from printlint.resin import read_resin_job


def ini(**values):
    return "".join(f"{key} = {value}\n" for key, value in values.items()).encode()


def png(size=(1620, 2560), *, flip=False):
    image = Image.new("L", size)
    for point, gray in [((2, 3), 255), ((3, 3), 128), ((4, 3), 127), ((2, 4), 1)]:
        image.putpixel(point, gray)
    if flip:
        image = image.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    data = BytesIO()
    image.save(data, "PNG")
    return data.getvalue()


def archive(files):
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as out:
        for name, data in files.items():
            out.writestr(name, data)
    return stream.getvalue()


@pytest.fixture(scope="module")
def mask():
    return png()


@pytest.fixture
def files(mask):
    return {
        "config.ini": ini(
            action="print", jobDir="Sample.27", prusaSlicerVersion="PrusaSlicer-2.7.2+test",
            printerModel="SL1S", printerVariant="default", printerProfile="Original Prusa SL1S SPEED",
            materialName="Example", printProfile="Medium", numFast=1, numSlow=0, numFade=10,
            layerHeight=0.05, expTime=2, expTimeFirst=25, expUserProfile=0, hollow=0,
            printTime=12.5, usedMaterial=0.125,
        ),
        "prusaslicer.ini": ini(
            printer_model="SL1S", printer_variant="default", printer_settings_id="Original Prusa SL1S SPEED",
            sla_material_settings_id="Example", sla_print_settings_id="Medium", printer_technology="SLA",
            sla_archive_format="SL1", display_width=128, display_height=81, display_pixels_x=2560,
            display_pixels_y=1620, display_orientation="portrait", display_mirror_x=1, display_mirror_y=0,
            bed_shape="0.5x0.5,127.5x0.5,127.5x80.5,0.5x80.5", max_print_height=150,
            layer_height=0.05, initial_layer_height=0.05, exposure_time=2, initial_exposure_time=25,
            min_exposure_time=1, max_exposure_time=120, min_initial_exposure_time=1, max_initial_exposure_time=300,
            material_print_speed="fast", faded_layers=10, hollowing_enable=0, supports_enable=1, pad_enable=1,
            support_head_front_diameter=0.5, support_head_penetration=0.5, support_head_width=3,
            support_object_elevation=5, elefant_foot_compensation=0.2, pad_wall_thickness=1,
            pad_wall_height=0, pad_around_object=0, support_tree_type="default", gamma_correction=1,
        ),
        "Sample.2700000.png": mask,
    }


def test_read_and_preview_actual_layer(tmp_path, files):
    files["thumbnail/thumbnail6x6.png"] = files["mask.png"] = png((6, 6))
    path = tmp_path / "renamed.sl1"
    data = archive(files)
    path.write_bytes(data)
    job = read_resin_job(path, preview_layer=0)
    assert path.read_bytes() == data
    report = job.report
    json.dumps(asdict(report), allow_nan=False)
    assert report.archive_sha256 == hashlib.sha256(data).hexdigest()
    assert not (report.conflicts or report.missing or report.unsupported)
    settings = report.settings
    assert (settings.model, settings.variant) == ("SL1S", "default")
    assert settings.display_mm == (128, 81)
    assert settings.display_px == (2560, 1620)
    assert settings.bed_bounds_mm == (0.5, 0.5, 127.5, 80.5)
    assert (settings.orientation, settings.mirror_x, settings.mirror_y) == ("portrait", True, False)
    assert (settings.layer_height_mm, settings.initial_layer_height_mm) == (0.05, 0.05)
    assert (settings.exposure_s, settings.initial_exposure_s) == (2, 25)
    assert settings.exposure_limits_s == (1, 120)
    assert settings.initial_exposure_limits_s == (1, 300)
    assert settings.gamma_correction == 1
    assert (settings.supports, settings.pad, settings.hollow, settings.pad_around_object) == (True, True, False, False)
    assert (settings.pad_wall_height_mm, settings.pad_wall_thickness_mm, settings.support_object_elevation_mm) == (0, 1, 5)
    declared, = report.declarations
    assert (declared.source, declared.layer_count, declared.estimated_time_s, declared.estimated_resin_ml) == (
        "config.ini", 1, 12.5, 0.125,
    )
    layer, = report.layers
    assert (layer.index, layer.size_px, layer.nonzero_box_px) == (0, (1620, 2560), (2, 3, 5, 5))
    assert (layer.gray_sum, layer.pixels_ge_128) == (511, 2)
    assert layer.weighted_area_mm2 == pytest.approx(511 / 255 * 0.05**2)
    assert layer.area_ge_128_mm2 == pytest.approx(2 * 0.05**2)
    preview = job.preview
    assert (preview.index, preview.axes, preview.image.size) == (0, "+X right, +Y up", (2560, 1620))
    assert preview.image.getpixel((2556, 1617)) == 255
    assert preview.image.getpixel((2556, 1616)) == 128
    assert preview.image.getpixel((2556, 1615)) == 127
    assert preview.image.getpixel((2555, 1617)) == 1


def test_sl1_geometry_is_not_sl1s_even_with_the_same_archive_format(files):
    for name in ("config.ini", "prusaslicer.ini"):
        files[name] = files[name].replace(b"SL1S SPEED", b"SL1").replace(b"SL1S", b"SL1")
    files["config.ini"] = files["config.ini"].replace(ini(expTime=2, expTimeFirst=25), ini(expTime=6, expTimeFirst=35))
    files["prusaslicer.ini"] = (
        files["prusaslicer.ini"]
        .replace(ini(display_width=128, display_height=81), ini(display_width=120.96, display_height=68.04))
        .replace(ini(display_pixels_y=1620), ini(display_pixels_y=1440))
        .replace(ini(exposure_time=2, initial_exposure_time=25), ini(exposure_time=6, initial_exposure_time=35))
        .replace(b"0.5x0.5,127.5x0.5,127.5x80.5,0.5x80.5", b"1.48x1.02,119.48x1.02,119.48x67.02,1.48x67.02")
    )
    files["Sample.2700000.png"] = png((1440, 2560))
    job = read_resin_job(archive(files), preview_layer=0)
    settings = job.report.settings
    assert settings.model == "SL1" and settings.display_mm == (120.96, 68.04)
    assert (settings.exposure_s, settings.initial_exposure_s) == (6, 35)
    assert job.preview.image.size == (2560, 1440)
    assert job.preview.pixel_size_mm == 0.04725
    assert job.report.layers[0].weighted_area_mm2 == pytest.approx(511 / 255 * 0.04725**2)


def test_numbered_prefix_shuffled_layers_and_mirror(files):
    files["config.ini"] = files["config.ini"].replace(b"numSlow = 0", b"numSlow = 1")
    files["Sample.2700001.png"] = png(flip=True)
    data = archive(dict(reversed(files.items())))
    job = read_resin_job(data, preview_layer=1)
    assert [layer.index for layer in job.report.layers] == [0, 1]
    assert job.report.declarations[0].layer_count == 2
    assert job.preview.index == 1
    assert job.preview.image.getpixel((3, 1617)) == 255
    assert job.preview.image.getpixel((2556, 1617)) == 0
    assert read_resin_job(data).preview is None


def test_json_and_ini_disagree_without_picking_a_winner(files):
    del files["prusaslicer.ini"]
    files["config.json"] = json.dumps({
        "jobDir": "Sample.27", "printerModel": "SL1S", "numFast": 1, "numSlow": 0,
        "layerHeight": 0.025, "expTime": 3, "printTime": 14, "usedMaterial": 0.25,
    })
    files["Sample.2700000.png"] = png((1440, 2560))
    job = read_resin_job(archive(files), preview_layer=0)
    report = job.report
    assert report.settings is None
    assert "prusaslicer.ini" in report.missing
    assert "config.json" in report.unsupported
    assert {"layerHeight", "printTime", "usedMaterial", "expTime", "mask dimensions"} <= set(report.conflicts)
    assert [(d.source, d.layer_height_mm, d.estimated_time_s, d.estimated_resin_ml) for d in report.declarations] == [
        ("config.ini", 0.05, 12.5, 0.125), ("config.json", 0.025, 14, 0.25),
    ]
    assert report.layers[0].weighted_area_mm2 is None
    assert job.preview.axes == "raw columns right, rows down"
    assert job.preview.image.getpixel((2, 3)) == 255


def test_same_ids_do_not_hide_effective_overrides(files):
    original = read_resin_job(archive(files)).report.settings
    files["prusaslicer.ini"] = (
        files["prusaslicer.ini"].replace(b"diameter = 0.5", b"diameter = 0.4")
        .replace(b"penetration = 0.5", b"penetration = 0.2")
        .replace(b"head_width = 3", b"head_width = 1")
        .replace(b"compensation = 0.2", b"compensation = 0")
        + ini(material_ow_support_head_width=1, material_ow_elefant_foot_compensation=0)
    )
    changed = read_resin_job(archive(files)).report.settings
    assert original.material == changed.material
    assert original.support_head_width_mm == 3
    assert (changed.support_head_front_diameter_mm, changed.support_head_penetration_mm) == (0.4, 0.2)
    assert (changed.support_head_width_mm, changed.elephant_foot_compensation_mm) == (1, 0)


@pytest.mark.parametrize(("source", "before", "after", "field"), [
    ("config.ini", b"printerModel = SL1S", b"printerModel = SL1", "printerModel"),
    ("config.ini", b"printerVariant = default", b"printerVariant = custom", "printerVariant"),
    ("config.ini", b"SL1S SPEED", b"SL1", "printerProfile"),
    ("config.ini", b"Medium", b"Fine", "printProfile"),
    ("config.ini", b"Example", b"Another", "materialName"),
    ("config.ini", b"layerHeight = 0.05", b"layerHeight = 0.051", "layerHeight"),
    ("config.ini", b"expTime = 2", b"expTime = 3", "expTime"),
    ("config.ini", b"expTimeFirst = 25", b"expTimeFirst = 999", "expTimeFirst"),
    ("config.ini", b"expUserProfile = 0", b"expUserProfile = 1", "expUserProfile"),
    ("config.ini", b"numFade = 10", b"numFade = 9", "numFade"),
    ("config.ini", b"hollow = 0", b"hollow = 1", "hollow"),
    ("config.ini", b"numSlow = 0", b"numSlow = 1", "layer count"),
    ("prusaslicer.ini", b"technology = SLA", b"technology = other", "printer_technology"),
    ("prusaslicer.ini", b"archive_format = SL1", b"archive_format = other", "sla_archive_format"),
    ("prusaslicer.ini", b"pixels_y = 1620", b"pixels_y = 1440", "display_pixels_y"),
    ("prusaslicer.ini", b"display_width = 128", b"display_width = 127", "display_width"),
    ("prusaslicer.ini", b"display_height = 81", b"display_height = 80", "display_height"),
    ("prusaslicer.ini", b"127.5x80.5", b"128x81", "bed_shape"),
    ("prusaslicer.ini", b"portrait", b"landscape", "display_orientation"),
    ("prusaslicer.ini", b"mirror_x = 1", b"mirror_x = 0", "display_mirror_x"),
    ("prusaslicer.ini", b"mirror_y = 0", b"mirror_y = 1", "display_mirror_y"),
    ("prusaslicer.ini", b"height = 150", b"height = 180", "max_print_height"),
    ("prusaslicer.ini", b"min_exposure_time = 1", b"min_exposure_time = 3", "exposure_time"),
    ("prusaslicer.ini", b"max_initial_exposure_time = 300", b"max_initial_exposure_time = 20", "initial_exposure_time"),
    ("prusaslicer.ini", b"max_exposure_time = 120", b"max_exposure_time = 200", "max_exposure_time"),
    ("prusaslicer.ini", b"initial_layer_height = 0.05", b"initial_layer_height = 151", "stack height"),
    ("prusaslicer.ini", b"gamma_correction = 1", b"gamma_correction = 2", "gamma_correction"),
    ("prusaslicer.ini", b"support_head_width = 3", b"support_head_width = 21", "support_head_width"),
    ("prusaslicer.ini", b"support_object_elevation = 5", b"support_object_elevation = 151", "support_object_elevation"),
    ("prusaslicer.ini", b"pad_wall_thickness = 1", b"pad_wall_thickness = 31", "pad_wall_thickness"),
])
def test_cross_check_independent_fields(files, source, before, after, field):
    assert before in files[source]
    files[source] = files[source].replace(before, after)
    report = read_resin_job(archive(files)).report
    assert field in report.conflicts
    assert report.settings is None
    assert report.layers[0].area_ge_128_mm2 is None


def test_even_consistent_variant_must_match_the_reference(files):
    for name in ("config.ini", "prusaslicer.ini"):
        files[name] = files[name].replace(b"default", b"xyz")
    report = read_resin_job(archive(files)).report
    assert "printerVariant" in report.conflicts
    assert report.settings is None


def test_unknown_values_are_not_defaults(files):
    files["config.ini"] = files["config.ini"].replace(ini(usedMaterial=0.125), b"").replace(ini(printTime=12.5), b"")
    files["prusaslicer.ini"] = files["prusaslicer.ini"].replace(ini(pad_enable=1), b"")
    files["prusaslicer.ini"] += ini(material_ow_support_pillar_diameter=2)
    report = read_resin_job(archive(files)).report
    assert report.missing == ("prusaslicer.ini.pad_enable", "prusaslicer.ini.support_pillar_diameter")
    assert not report.conflicts and report.settings is None
    assert report.declarations[0].estimated_time_s is None
    assert report.declarations[0].estimated_resin_ml is None


def test_same_model_but_other_display_mask_and_override_disagreement(files):
    files["Sample.2700000.png"] = png((1440, 2560))
    files["prusaslicer.ini"] += ini(material_ow_support_head_width=1)
    job = read_resin_job(archive(files), preview_layer=0)
    assert {"material_ow_support_head_width", "mask dimensions"} <= set(job.report.conflicts)
    assert job.report.settings is None
    assert job.preview.pixel_size_mm is None
    assert job.preview.image.size == (1440, 2560)


@pytest.mark.parametrize("version", [b"2.1.0", b"2.7.20", b"2.9.8"])
def test_other_writers_are_review_only(files, version):
    files["config.ini"] = files["config.ini"].replace(b"2.7.2", version)
    report = read_resin_job(archive(files)).report
    assert "prusaSlicerVersion" in report.unsupported
    assert report.settings is None


def test_json_never_promoted_even_where_values_agree(files):
    files["config.json"] = '{"layerHeight": 0.0500, "printTime": 12.5}'
    report = read_resin_job(archive(files)).report
    assert not report.conflicts
    assert report.settings is None and "config.json" in report.unsupported
    assert "config.json.jobDir" in report.missing


@pytest.mark.parametrize("value", [
    b'{"jobDir":"Other"}', b'{"expTime":1,"expTime":2}', b'{"a":{"a":1,"A":2}}',
    b'{"layerHeight":NaN}', b'{"expTime":1e999}', b'{"printTime":true}', b'{"printerVariant":[]}',
    b'{"jobDir":"\\ud800"}', b"[" * 20 + b"]" * 20, b"[]", b"{", b"\xff",
])
def test_malformed_or_ambiguous_json(files, value):
    files["config.json"] = value
    with pytest.raises(ValueError):
        read_resin_job(archive(files))


@pytest.mark.parametrize(("source", "before", "after"), [
    ("config.ini", b"numFast = 1", b"numFast = 0"),
    ("config.ini", b"numFast = 1", b"numFast = 501"),
    ("config.ini", b"numSlow = 0", b"numSlow = -1"),
    ("config.ini", b"numSlow = 0", b"numSlow = 0.0"),
    ("config.ini", b"jobDir = Sample.27", b"jobDir = ../Sample.27"),
    ("config.ini", b"jobDir = Sample.27", b""),
    ("config.ini", b"usedMaterial = 0.125", b"usedMaterial = 1e500"),
    ("config.ini", b"printTime = 12.5", b"printTime = nan"),
    ("config.ini", b"expTime = 2", b"expTime = 0"),
    ("prusaslicer.ini", b"layer_height = 0.05", b"layer_height = inf"),
    ("prusaslicer.ini", b"mirror_y = 0", b"mirror_y = 2"),
    ("prusaslicer.ini", b"supports_enable = 1", b"supports_enable = yes"),
    ("prusaslicer.ini", b"pad_enable = 1", b"pad_enable = -1"),
    ("prusaslicer.ini", b"pad_wall_height = 0", b"pad_wall_height = NaN"),
    ("prusaslicer.ini", b"head_width = 3", b"head_width = NaN"),
])
def test_bad_declarations(files, source, before, after):
    assert before in files[source]
    files[source] = files[source].replace(before, after)
    with pytest.raises(ValueError):
        read_resin_job(archive(files))


def test_refuse_to_guess_prefix_when_config_is_missing(files):
    del files["config.ini"]
    with pytest.raises(ValueError, match="Missing jobDir"):
        read_resin_job(archive(files))


def test_job_prefix_must_be_literal_text_even_for_an_unreviewed_source(mask):
    with pytest.raises(ValueError):
        read_resin_job(archive({"config.json": '{"jobDir": 7}', "700000.png": mask}))


def test_limit_partial_layer_count(files):
    files["config.ini"] = ini(jobDir="Sample.27", numSlow=999_999_999)
    with pytest.raises(ValueError):
        read_resin_job(archive(files))


@pytest.mark.parametrize("extra", [b"jobDir = Sample.27", b"NUMFAST = 1", b"malformed", b"[section]", b"\0", b"#\xff"])
def test_bad_ini(files, extra):
    files["config.ini"] += extra
    with pytest.raises(ValueError):
        read_resin_job(archive(files))


@pytest.mark.parametrize("name", [
    "Sample.2700001.png", "Sample.27000000.png", "Sample.270000.png", "SampleX2700000.png",
    "Sample.2700000.PNG", "other00000.png", "Sample.27\u0660\u0660\u0660\u0660\u0660.png",
    "mask.png", "thumbnail/thumbnail400x400.png",
])
def test_require_exact_zero_based_namespace(files, name):
    files[name] = files.pop("Sample.2700000.png")
    with pytest.raises(ValueError):
        read_resin_job(archive(files))


def test_reject_gap_and_extra_payload(files, mask):
    files["Sample.2700002.png"] = mask
    with pytest.raises(ValueError, match="contiguous"):
        read_resin_job(archive(files))
    del files["Sample.2700002.png"]
    files["unknown.bin"] = b"x"
    with pytest.raises(ValueError, match="Unexpected"):
        read_resin_job(archive(files))


@pytest.mark.parametrize("index", [True, 1.0, -1, 1])
def test_invalid_preview_index(files, index):
    with pytest.raises(ValueError, match="Preview layer"):
        read_resin_job(archive(files), preview_layer=index)


def test_display_vs_mask_check_survives_missing_model(files):
    files["config.ini"] = files["config.ini"].replace(ini(printerModel="SL1S"), b"")
    files["prusaslicer.ini"] = files["prusaslicer.ini"].replace(ini(printer_model="SL1S"), b"")
    files["Sample.2700000.png"] = png((1440, 2560))
    report = read_resin_job(archive(files)).report
    assert report.settings is None
    assert "config.ini.printerModel" in report.missing
    assert "mask dimensions" in report.conflicts


def test_same_display_claim_and_mask_can_still_disagree_with_model(files):
    files["prusaslicer.ini"] = files["prusaslicer.ini"].replace(b"pixels_y = 1620", b"pixels_y = 1440")
    files["Sample.2700000.png"] = png((1440, 2560))
    report = read_resin_job(archive(files)).report
    assert report.settings is None
    assert {"display_pixels_y", "mask dimensions"} <= set(report.conflicts)


def test_other_job_fields_in_slicer_source_are_not_silently_ignored(files):
    files["prusaslicer.ini"] += ini(expTime=10, printTime=7, printer_notes="unrelated")
    report = read_resin_job(archive(files)).report
    assert report.settings is None
    assert {"expTime", "printTime"} <= set(report.conflicts)
    assert "printer_notes" not in report.sources["prusaslicer.ini"]


def test_declarations_and_effective_settings_use_exact_numeric_comparison(files):
    files["config.ini"] = files["config.ini"].replace(ini(expTime=2), ini(expTime="2.000000000000000001"))
    report = read_resin_job(archive(files)).report
    assert report.settings is None and "expTime" in report.conflicts
    assert report.sources["config.ini"]["expTime"] == "2.000000000000000001"


def test_missing_optional_estimates_and_different_first_layer(files):
    files["config.ini"] = files["config.ini"].replace(ini(usedMaterial=0.125), b"")
    files["prusaslicer.ini"] = (
        files["prusaslicer.ini"].replace(b"0.5x0.5,", b"0.50x0.50,")
        .replace(b"initial_layer_height = 0.05", b"initial_layer_height = 0.08")
    )
    report = read_resin_job(archive(files)).report
    assert report.declarations[0].estimated_resin_ml is None
    assert report.settings.initial_layer_height_mm == 0.08
    assert report.settings.layer_height_mm == 0.05
    assert report.decoded_layer_count == 1
    assert report.mask_size_px == (1620, 2560)


def test_json_alone_is_review_only(files):
    files["config.json"] = '{"jobDir":"Sample.27","layerHeight":0.025,"numFast":1,"numSlow":0}'
    del files["config.ini"]
    report = read_resin_job(archive(files)).report
    assert "config.ini" in report.missing
    assert "config.json" in report.unsupported
    assert report.declarations[0].layer_height_mm == 0.025
    assert report.settings is None and "layerHeight" in report.conflicts
