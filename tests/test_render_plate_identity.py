"""Toolpath sheet captions for synthetic sliced archives."""

from __future__ import annotations

import zipfile
from xml.etree import ElementTree as ET

import pytest
from PIL import Image, ImageDraw, ImageFont

from printlint.render import MAX_MARKERS, render, render_with_markers

PATHS = """G90
M83
;Z:0.2
G0 X10 Y20 Z0.2
G1 X40 E1
G1 Y35 E1
;Z:0.4
G0 Z0.4
G1 X10 E1
M84
"""


def _job(path, members, objects=None):
    with zipfile.ZipFile(path, "w") as archive:
        for label, paths in members.items():
            archive.writestr(f"Metadata/{label}.gcode", paths)
        if objects:
            root = ET.Element("config")
            for number, names in objects.items():
                plate = ET.SubElement(root, "plate")
                ET.SubElement(plate, "metadata", key="index", value=str(number))
                for i, name in enumerate(names):
                    ET.SubElement(plate, "object", identify_id=str(i), name=name)
            archive.writestr("Metadata/slice_info.config", ET.tostring(root))
    return path


@pytest.fixture
def captions(monkeypatch):
    """Observe the text actually drawn and its bounds in the active Pillow font."""
    rows = []
    original = ImageDraw.ImageDraw.text

    def record(draw, xy, text, *args, **kwargs):
        if xy[1] < 58:  # Above the first pair of view labels.
            rows.append((text, draw.textbbox(xy, text, font=kwargs.get("font"))))
        return original(draw, xy, text, *args, **kwargs)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record)
    return rows


@pytest.mark.parametrize("selection, expected", [(None, 5), (5, 5), (31, 31)])
def test_sparse_plate_identity_follows_the_drawn_paths(tmp_path, captions, selection, expected):
    job = _job(
        tmp_path / "assembly.gcode.3mf",
        {"plate_31": "; filament used [g] = 8.5\n" + PATHS, "plate_5": "; filament used [g] = 4.2\n" + PATHS},
        {5: ["shaft.stl", "pin & clip.stl"], 31: ["wheel.stl"]},
    )
    render(job, tmp_path / "sheet.png", plate=selection)
    text = " ".join(row for row, _ in captions)
    assert f"Plate {expected}" in text and job.name in text
    assert ("1/2" in text) == (selection is None)
    assert "1/1" not in text and "5/2" not in text and "31/2" not in text
    for field in ("shaft.stl", "pin & clip.stl", "4.2 g"):
        assert (field in text) == (expected == 5)
    for field in ("wheel.stl", "8.5 g"):
        assert (field in text) == (expected == 31)


def test_default_skips_empty_member_and_uses_the_actual_id_even_for_equal_stems(tmp_path, captions):
    job = _job(
        tmp_path / "group.gcode.3mf",
        {"plate_4/paths": "G28\n", "plate_19/paths": "; printing object lever.stl\n" + PATHS},
        {4: ["ignored.stl"]},
    )
    render(job, tmp_path / "sheet.png")
    text = " ".join(row for row, _ in captions)
    assert "Plate 19" in text and "lever.stl" in text and "ignored.stl" not in text
    with pytest.raises(ValueError, match="no plate 1 "):
        render(job, tmp_path / "missing.png", plate=1)
    with pytest.raises(ValueError, match="no extruding segments"):
        render(job, tmp_path / "empty.png", plate=4)


@pytest.mark.parametrize("label, number", [("fixture-A", 1), ("plate_23", 23)])
def test_single_archive_member_without_names(tmp_path, captions, label, number):
    job = _job(tmp_path / "single.gcode.3mf", {label: PATHS})
    first = render(job, tmp_path / "default.png")
    text = " ".join(row for row, _ in captions)
    assert f"Plate {number}" in text and ("fixture-A" in text) == (number == 1)
    assert "1/1" not in text and "object_" not in text
    assert first.read_bytes() == render(job, tmp_path / "selected.png", plate=number).read_bytes()


def test_standalone_gcode_keeps_its_filename_only(tmp_path, captions):
    raw = tmp_path / "paths.gcode"
    raw.write_text("; printing object internal.stl\n" + PATHS, encoding="utf-8")
    render(raw, tmp_path / "sheet.png", plate=1)
    text = " ".join(row for row, _ in captions)
    assert raw.name in text and "internal" not in text and "plate" not in text.lower()


def test_unicode_and_controls_in_member_and_object_names(tmp_path, captions):
    job = _job(
        tmp_path / "batch.gcode.3mf",
        {"rack\nupper\u202e": PATHS},
        {1: ["Cafe\u0301 & pin.stl", "clip\tA\rB.stl", "台座.stl"]},
    )
    render(job, tmp_path / "sheet.png")
    text = " ".join(row for row, _ in captions)
    assert text.isprintable() and "rack upper" in text
    assert "Café & pin.stl" in text and "clip A B.stl" in text


def test_blind_sheet_does_not_identify_the_archive_member_or_object(tmp_path, captions):
    job = _job(tmp_path / "secret.gcode.3mf", {"private": PATHS, "plate_7": PATHS}, {1: ["hidden.stl"]})
    other = _job(tmp_path / "alternate.gcode.3mf", {"plate_29": PATHS}, {29: ["different.stl"]})
    a = render(job, tmp_path / "default.png", blind=True)
    b = render(job, tmp_path / "selected.png", blind=True, plate=1)
    c = render(other, tmp_path / "other.png", blind=True)
    assert a.read_bytes() == b.read_bytes() == c.read_bytes()
    assert captions and all("Blind G-code Toolpath" in text for text, _ in captions)
    with Image.open(a) as image:
        assert not image.text


def test_long_untrusted_titles_fit_above_annotated_views(tmp_path, captions, monkeypatch):
    monkeypatch.setattr(ImageFont, "MAX_STRING_LENGTH", 1024, raising=False)
    label = "frame-" + "W" * 3000
    names = ['Café <A> & "B"\tpart\nkey\r\u202e\u2028' + "W" * 5000, "gear.stl"] + [f"pin-{i}.stl" for i in range(1000)]
    paths = "; filament used [g] = 3.2\n" + PATHS
    job = _job(tmp_path / ("W" * 148 + ".gcode.3mf"), {label: paths, "plate_3": PATHS}, {1: names})
    findings = [
        {"rule": "G001", "severity": "error", "part": f"{job.name}:plate_3", "location": [i, 21, 0.2]}
        for i in range(MAX_MARKERS)
    ]
    findings.append({"rule": "G003", "part": f"{job.name}:{label}", "location": [22, 30, 0.2]})
    sheet, marked = render_with_markers(job, tmp_path / "sheet.png", findings=findings)
    assert marked == 1
    text = " ".join(row for row, _ in captions)
    assert text.isprintable() and "..." in text and "G001" not in text
    for field in ("Plate 1", 'Café <A> & "B"', "gear.stl", "30.0x15.0x0.2 mm", "2 layers", "3.2 g", "Blue=Model", "Amber=Support", "G003"):
        assert field in text
    with Image.open(sheet) as image:
        for _, (left, top, right, bottom) in captions:
            assert 0 <= left < right <= image.width and 0 <= top < bottom < 58
    for i, (_, (x0, y0, x1, y1)) in enumerate(captions):
        for _, (left, top, right, bottom) in captions[:i]:
            assert x1 <= left or right <= x0 or y1 <= top or bottom <= y0
