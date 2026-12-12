import base64
import binascii
import hashlib
import json
import re
import shutil
import tomllib
from dataclasses import replace
from io import BytesIO, StringIO
from pathlib import Path

import manifold3d as md
import numpy as np
import pytest
from PIL import Image, UnidentifiedImageError

from printlint.check import check
from printlint.cli import main
from printlint.design.folio import Folio, write_parts
from printlint.design.folio_fit import GAUGES, measure
from printlint.geometry import load_mesh_strict, manifold_to_trimesh, slice_xy_polygon, trimesh_to_manifold
from printlint.mcp_server import serve_stdio
from printlint.project import PRESET, project

BRIEF = Path(__file__).parents[1] / "examples/briefs/usb_sd_travel_case.toml"


def _hashes(root):
    return {path.relative_to(root): hashlib.sha256(path.read_bytes()).hexdigest() for path in root.rglob("*") if path.is_file()}


def _mcp(root, **options):
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "printlint_project", "arguments": {"target": str(root), **options},
    }}
    output = StringIO()
    serve_stdio(StringIO(json.dumps(message) + "\n"), output)
    return json.loads(output.getvalue())["result"]


@pytest.fixture(scope="module")
def folio(tmp_path_factory):
    root = tmp_path_factory.mktemp("folio") / "original"
    request = tomllib.loads(BRIEF.read_text())["request"]
    assert main(["project", str(root), request]) == 0
    return root


def _folio_markup(page, root):
    def validate_png(match):
        data = base64.b64decode(match[0], validate=True)
        with Image.open(BytesIO(data), formats=["PNG"]) as image:
            image.load()
        return ""

    markup, count = re.subn(r'(?<=<img src="data:image/png;base64,)[^"]+(?=")', validate_png, page)
    assert count == page.count("data:image/png;base64,") == page.count("<img") == 2
    forbidden = ("MK4", "PLA", "body.stl", "Lower it", str(root), "<script")
    found = [text for text in forbidden if text in markup]
    assert not found, found
    return markup


def test_folio_markup_checks_only_exempt_inline_png_data(tmp_path):
    png = "iVBORw0KGgoAAAANSUhEUgAAAAMAAAABCAIAAACUgoPjAAAAFUlEQVR4AQEKAPX/AAAAPLAxMK4xAAnvAi0dW9PBAAAAAElFTkSuQmCC"
    assert "PLA" in png and "MK4" in png
    images = f'<img src="data:image/png;base64,{png}" alt="Tray">' * 2
    assert _folio_markup(images, tmp_path) == images.replace(png, "")
    for extra in ("<p>Print in PLA</p>", '<a href="MK4.ini">Preset</a>', f"<p>{tmp_path}</p>", "<script></script>"):
        with pytest.raises(AssertionError):
            _folio_markup(images + extra, tmp_path)
    with pytest.raises(AssertionError):
        _folio_markup(images.replace('alt="Tray"', 'alt="Lower it"'), tmp_path)
    with pytest.raises(AssertionError):
        _folio_markup(images * 2, tmp_path)
    with pytest.raises(binascii.Error):
        _folio_markup(images.replace(png, png + "!", 1), tmp_path)
    with pytest.raises(UnidentifiedImageError):
        _folio_markup(images.replace(png, "bm90IFBORw==", 1), tmp_path)


def test_folio_project(folio, tmp_path):
    result = project(str(folio))
    assert result["status"] == "vendor-handoff" and result["geometry_strict"]
    assert result["outside_mm"] == pytest.approx([109.4, 77.26, 13.72])
    assert result["jobs"] == {} and result["available_alias"] is None
    assert result["operator"] == {"printed": False, "fit": "pending", "counts": {"tray": [0, 0], "lid": [0, 0]}}
    assert result["parts"] == [{"file": f"design/{name}.stl", "quantity": 1, "strict": True} for name in ("tray", "lid")]
    assert result["mass_g"] < 90
    assert result["design"]["items"] == {
        "SD": {"count": 4, "size_mm": [24, 32, 2.1]}, "microSD": {"count": 4, "size_mm": [11, 15, 1]},
        "USB-C": {"count": 2, "size_mm": [18, 45, 10]},
    }
    loaded = result["loaded_fit"]
    assert loaded["closed_overlap_mm3"] == 0 and len(loaded["items"]) == 10
    for name, item in loaded["items"].items():
        seat, probe = (10.5, 10) if name.startswith("micro") else (9.4, 14) if name.startswith("SD") else (1.5, 13)
        assert item["seat_mm"] == pytest.approx(seat) and item["support_mm2"] > 25
        assert item["side_gaps_mm"] == pytest.approx([0.45]*4, abs=1e-5)
        assert item["push_diameter_mm"] == probe and item["push_gap_mm"] > 0.3
        assert item["lid_gap_mm"] == pytest.approx(0.72, abs=1e-5)
        assert all(value < 1e-6 for key, value in item.items() if key.endswith("overlap_mm3"))
    slide = loaded["slide"]
    assert slide["travel_mm"] == 110.5 and slide["allowance_yz_mm"] == 0.01
    for name, gap in (("tray", 0.31), ("items", 0.71)):
        assert slide[name]["overlap_mm3"] == 0 and slide[name]["gap_mm"] == pytest.approx(gap, abs=1e-5)
    assert slide["lift_1_mm_overlap_mm3"] == pytest.approx(143.26, abs=0.01)
    assert slide["overrun_0_8_mm_overlap_mm3"] == pytest.approx(189.48, abs=0.01)
    assert not slide["opening_latch"]
    page = _folio_markup((folio / "index.html").read_text(encoding="utf-8"), folio)
    assert "microSD4 · seat 10.50 mm" in page and "USB2 · seat 1.50 mm" in page
    assert all(text in page for text in ("PETG", "Bambu Studio", "slide right (+X)", "Slide left (−X)", "No latch", "--sd-push"))
    links = re.findall(r'href="([^"#]+)"', page)
    assert {"design/tray.stl", "design/lid.stl", "design/assembly.md"} <= set(links)
    for link in links:
        assert (folio / link).resolve().is_relative_to(folio.resolve()) and (folio / link).is_file()
    alternate = _mcp(tmp_path / "alternate", design="folio")["structuredContent"]
    assert alternate == {**result, "page": alternate["page"]}


@pytest.mark.parametrize("diameter", [15, 15.0001, 15.9999, 16, 16.0001, 16.0002, 16.0003, 17.9999, 18])
def test_exported_sd_push_diameters(tmp_path, diameter):
    write_parts(Folio(sd_push_mm=diameter), tmp_path)
    tray = load_mesh_strict(tmp_path / "tray.stl")
    floor = slice_xy_polygon(tray, 0.75)
    ports = [ring.bounds for ring in floor.interiors if ring.bounds[1] < 3.5 < ring.bounds[3]]
    assert len(ports) == 4
    stl_precision = float(np.spacing(np.float32(tray.bounds[1, 0])))
    for left, front, right, back in ports:
        assert (right - left, back - front) == pytest.approx((diameter, diameter), abs=stl_precision)


def test_edit_and_resume(folio, tmp_path):
    original = _hashes(folio)
    copy = tmp_path / "edit"
    edited = _mcp(copy, source=str(folio), sd_push=17.5, rail_gap=0.42)["structuredContent"]
    assert edited["geometry_strict"] and edited["outside_mm"] == pytest.approx([109.4, 77.34, 13.72])
    assert edited["loaded_fit"]["items"]["SD1"]["push_gap_mm"] == pytest.approx(1.74, abs=0.01)
    assert _hashes(folio) == original
    updated = _hashes(copy)
    for name in ("tray.stl", "lid.stl", "loading.png", "preview.png"):
        assert updated[Path("design", name)] != original[Path("design", name)]
    assert project(str(copy)) == edited
    for action in ({"preset": PRESET}, {"fit": "assembled"}, {"counts": ["lid", 1, 0]}, {"sd_push": 16}):
        assert _mcp(copy, **action)["isError"]
    assert _hashes(copy) == updated
    (copy / "design/fit.json").write_text("{}")
    assert _mcp(copy)["isError"] and "Stop." in (copy / "index.html").read_text()


@pytest.mark.parametrize("options", [
    {"request": "case for 3 SD cards, 4 microSD cards and 2 USB-C drives"},
    {"request": "sliding case for 4 SD cards, 4 microSD cards and 2 USB-C drives with a latch"},
    {"design": "folio", "wall": 1.5}, {"design": "folio", "printer": "mk4"}, {"design": "folio", "preset": PRESET},
    {"design": "folio", "sd_push": 10}, {"design": "folio", "rail_gap": True}, {"design": "folio", "rail_gap": 0.38001},
    {"design": "folio", "request": "box with lid inside 80x50x25 mm"}, {"design": "folio", "source": "."},
    {"request": "box with lid inside 80x50x25 mm", "sd_push": 17}, {"design": "folio", "fit": "pending"},
])
def test_unsupported_requests_leave_no_project(tmp_path, options):
    target = tmp_path / "rejected"
    assert _mcp(target, **options)["isError"]
    assert not target.exists()


@pytest.mark.parametrize("index,size,reason", [(0, (25.6, 32, 2.1), "SD1 seat"), (8, (45, 18, 11), "USB1 lid")])
def test_wrong_gauge(folio, index, size, reason):
    gauges = list(GAUGES)
    gauges[index] = replace(gauges[index], size=size)
    with pytest.raises(ValueError, match=reason):
        measure(folio / "design", tuple(gauges))


@pytest.mark.parametrize("part,size,origin,reason", [
    ("tray", (20, 20, 1.5), (4, -6, 0), "SD1 push access"),
    ("tray", (8, 2, 0.25), (0, 1.5, 11.6), "SD1 insertion"),
    ("lid", (3, 4, 2.8), (10, -3, 0), "SD1 lid"),
    ("lid", (2, 2, 3.3), (52, 22, 0), "slide past tray"),
])
def test_real_obstructions_under_budget(folio, tmp_path, part, size, origin, reason):
    root = shutil.copytree(folio / "design", tmp_path / "obstructed")
    path = root / f"{part}.stl"
    solid, valid, _ = trimesh_to_manifold(load_mesh_strict(path))
    assert valid
    manifold_to_trimesh(solid + md.Manifold.cube(size).translate(origin)).export(path)
    metrics = check(root, BRIEF).metrics
    assert metrics["pieces"] == 2 and metrics["est_total_mass_g"] < 90 and not metrics["fasteners"]
    with pytest.raises(ValueError, match=reason):
        measure(root)
