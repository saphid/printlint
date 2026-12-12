from __future__ import annotations

import hashlib
import json
import shutil
import sys
from html.parser import HTMLParser
from io import StringIO
from pathlib import Path

import pytest
import trimesh

import printlint.project as maker
from printlint.cli import main
from printlint.mcp_server import handle_message, serve_stdio
from printlint.slice import SliceError, _evidence, _prusa

REQUEST = "a box with a lid, inside 80 x 50 x 25 mm"


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.files = []
        self.images = []

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        assert tag not in ("script", "iframe")
        if tag == "img":
            assert fields["src"].startswith("data:image/png;base64,") and fields["alt"]
            self.images.append(fields["alt"])
        if tag == "a" and not fields["href"].startswith("#"):
            self.files.append(fields["href"])


def _page(root, images):
    html = (root / "index.html").read_text(encoding="utf-8")
    links = Links()
    links.feed(html)
    assert len(links.images) == images
    assert "design/body.stl" in links.files and "design/lid.stl" in links.files
    for link in links.files:
        assert (root / link).resolve().is_relative_to(root) and (root / link).is_file()
    assert str(root) not in html
    return html


def _call(root, **args):
    response = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "printlint_project", "arguments": {"target": str(root), **args},
    }})["result"]
    if not response["isError"]:
        assert response["structuredContent"] == json.loads(response["content"][0]["text"])
    return response


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot(root):
    return {path.relative_to(root): _digest(path) for path in root.rglob("*") if path.is_file()}


@pytest.fixture(scope="module")
def design(tmp_path_factory):
    root = tmp_path_factory.mktemp("maker") / "first"
    result = maker.project(str(root), request=REQUEST, printer="mk4")
    assert result["status"] == "design-only" and result["jobs"] == {}
    assert result["outside_mm"] == pytest.approx([88.6, 58.6, 29])
    assert result["lateral_gap_mm"] == pytest.approx(0.3, abs=1e-6)
    assert "88.6 × 58.6 × 29 mm" in _page(root, 1)
    return root


@pytest.fixture
def box(design, tmp_path):
    return shutil.copytree(design, tmp_path / "my box")


def test_edit_from_cli_and_resume_in_mcp(box, tmp_path, capsys):
    original = _snapshot(box)
    other = tmp_path / "revision"
    args = ["project", str(other), "--from", str(box), "--length", "90", "--json"]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["design"]["inside_mm"] == [90, 50, 25]
    assert _call(other)["structuredContent"] == result
    for filename, length in (("body.stl", 94), ("lid.stl", 98.6)):
        mesh = other / "design" / filename
        assert trimesh.load_mesh(mesh).extents[0] == pytest.approx(length)
        assert _digest(mesh) != original[Path("design") / filename]
    assert main(args) == 2
    assert _call(box, length=90)["isError"]
    assert _call(box / "nested", source=str(box))["isError"]
    assert _snapshot(box) == original


def test_vendor_handoff_and_bad_requests(tmp_path, capsys):
    root = tmp_path / "vendor"
    assert main(["project", str(root), "box with lid 80x50x25 mm"]) == 2
    assert "INSIDE" in capsys.readouterr().err and not root.exists()
    result = _call(root, request=REQUEST, printer="p2s")["structuredContent"]
    assert result["status"] == "vendor-handoff" and result["available_alias"] is None
    assert main(["handoff", str(root), str(tmp_path / "pair")]) == 2
    assert not (tmp_path / "pair").exists()
    assert _call(root, preset=maker.PRESET)["isError"]
    assert "vendor slicer" in _page(root, 1)
    assert _call(root, preset="unknown")["isError"]
    assert _call(root, counts=["body", 1, 0])["isError"]
    assert _call(root, config="run.ini")["isError"]


def test_resume_does_not_overwrite_unrelated_html(box):
    page = box / "index.html"
    page.write_text("unrelated")
    assert _call(box)["isError"]
    assert page.read_text() == "unrelated"


def test_missing_project_record_invalidates_the_snapshot(box):
    (box / "project.json").unlink()
    assert _call(box)["isError"]
    assert "Stop." in (box / "index.html").read_text()


def test_failed_geometry_blocks_slice(tmp_path, monkeypatch, capsys, raised_box_floor):
    monkeypatch.setattr(maker, "export_stl", lambda *args, **kwargs: pytest.fail("must not slice"))
    root = tmp_path / "failed"
    assert main(["project", str(root), REQUEST, "--preset", maker.PRESET, "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "design-failed" and not result["geometry_strict"] and not result["jobs"]
    failure, = [item for item in result["checks"] if not item["ok"]]
    assert (failure["rule"], failure["value"], failure["limit"]) == ("cavity", 24, 25)
    assert "cavity" in _page(root, 1)
    assert _call(root, preset=maker.PRESET)["structuredContent"]["status"] == "design-failed"


def test_fractional_floor_reaches_slicer(tmp_path, slicer, capsys):
    root = tmp_path / "thin"
    assert main(["project", str(root), REQUEST, "--wall", "1.7", "--preset", maker.PRESET, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["geometry_strict"] and result["status"] == "checked"
    assert set(result["jobs"]) == {"body", "lid"}
    assert _call(root)["structuredContent"] == result


_CONFIG = ("; prusaslicer_config = begin\n" + "".join(f"; {key} = {value}\n" for key, value in _prusa.IDENTITY.items())
           + "; prusaslicer_config = end\n").encode()


@pytest.fixture(scope="module")
def synthetic_config():
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(_evidence, "CONFIG_SHA256", hashlib.sha256(_CONFIG).hexdigest())
        yield


def _test_job(source):
    # Synthetic outlines for project binding and command checks only.
    x, y, height = trimesh.load_mesh(source).extents
    lines = ["; generated by PrusaSlicer 2.7.2 on test", f"M486 A{_digest(source)}.stl", 'M862.3 P "MK4"', "M862.1 P0.4",
             "G90", "M83", "G28", "M140 S60", "M104 S215"]
    for index in range(1, round(height / 0.2) + 1):
        z = f"{index / 5:g}"
        lines.extend([f";Z:{z}", f"G0 X30 Y30 Z{z} F6000", ";TYPE:Perimeter", f"G1 X{30+x:g} E1 F300",
                      f"G1 Y{30+y:g} E1", "G1 X30 E1", "G1 Y30 E1"])
    return "\n".join([*lines, "M104 S0", "M140 S0", "M84", ""]).encode() + _CONFIG


@pytest.fixture
def slicer(monkeypatch, synthetic_config):
    return _install_slicer(monkeypatch)


def _install_slicer(monkeypatch):
    outcomes = {"body": "verified", "lid": "verified"}

    def export(source, destination, *, printer, machine, process, filament):
        assert printer == "mk4" and (machine, process, filament) == (
            "Original Prusa MK4 0.4 nozzle", "0.20mm QUALITY @MK4 0.4", "Prusament PLA @PG")
        status = outcomes[source.stem]
        if isinstance(status, Exception):
            raise status
        strict = status == "verified"
        destination.mkdir()
        (destination / "job.gcode").write_bytes(_test_job(source))
        (destination / "preset.ini").write_text("test")
        shutil.copyfile(source.parent / "preview.png", destination / "preview.png")
        report = {"passed": True, "passed_strict": strict, "metrics": {"gcode": {"layer_count": 13, "nozzle_temp_c": 215, "bed_temp_c": 60}},
                  "findings": [] if strict else [{"rule": "G007", "ok": False, "message": "review this path"}]}
        (destination / "readback.json").write_text(json.dumps(report))
        job = {"input_sha256": _digest(source), "status": status, "engine": {"version": "test"},
               "evidence": {"first_model_targets": {"nozzle_c": 215, "bed_c": 60},
                            "geometry": {"input_extents_mm": [30, 20, 10], "model_span_and_top_mm": [29.5, 19.5, 9.8],
                                         "footprint_angle_deg": 0, "input_uv_mm": [30, 20], "model_uv_mm": [29.5, 19.5]}},
               "preset": {"machine": machine, "process": process, "filament": filament, "bundle": "test", "version": "1"},
               "artifacts": {path.name: _digest(path) for path in destination.iterdir()},
               "estimates": {"print_time_s": 1234, "filament_g": 8.32}}
        (destination / "manifest.json").write_text(json.dumps(job))
        return job

    monkeypatch.setattr(maker, "export_stl", export)
    return outcomes


def test_failed_or_interrupted_slicing_stays_unsliced(box, slicer):
    for part in ("body", "lid"):
        slicer[part] = SliceError("engine missing")
        result = _call(box, preset=maker.PRESET)
        assert result["isError"] and "engine missing" in result["content"][0]["text"]
        assert "Design only" in _page(box, 1)
        assert not list(box.rglob("job.gcode"))
        assert _call(box)["structuredContent"]["jobs"] == {}
        slicer[part] = "verified"


@pytest.mark.parametrize("part", ["body", "lid"])
def test_one_bad_heater_command_blocks_the_pair(box, synthetic_config, monkeypatch, part):
    sources = {_digest(path): path for path in (box / "design").glob("*.stl")}

    def run_slicer(work, model, timeout_s):
        source = sources[model.stem]
        data = _test_job(source)
        if source.stem == part:
            data = data.replace(b"G0 X30 Y30 Z0.4 F6000", b"G0 X30 Y30 Z0.4 F6000\nM104 S200\nG1 X30.2 E.01\nM104 S215")
        (work / "job.gcode").write_bytes(data)
        return "test"

    monkeypatch.setattr(_prusa, "resolve_preset", lambda *args: b"test")
    monkeypatch.setattr(_prusa, "ENGINE", Path(sys.executable))
    monkeypatch.setattr(_prusa, "run_slicer", run_slicer)
    response = _call(box, preset=maker.PRESET)
    assert response["isError"]
    message = response["content"][0]["text"]
    assert part in message and "layer 2" in message and "nozzle target mismatch" in message
    assert "job.gcode" not in _page(box, 1)
    assert not list(box.glob("jobs-*")) and not list(box.glob(".slice-*"))
    resumed = _call(box)["structuredContent"]
    assert resumed["status"] == "design-only" and not resumed["jobs"]
    assert resumed["operator"]["counts"] == {"body": [0, 0], "lid": [0, 0]}


def test_review_required_is_not_a_checked_pair(box, slicer, capsys):
    slicer["lid"] = "review-required"
    assert main(["project", str(box), "--preset", maker.PRESET]) == 1
    assert "review this path" in capsys.readouterr().out
    assert _call(box)["structuredContent"]["status"] == "review-required"
    html = _page(box, 3)
    assert "Do not print" in html and "review this path" in html and "job.gcode" not in html
    assert _call(box, counts=["body", 1, 0])["isError"]


@pytest.fixture(scope="module")
def prepared(design, tmp_path_factory, synthetic_config):
    with pytest.MonkeyPatch.context() as patch:
        _install_slicer(patch)
        root = shutil.copytree(design, tmp_path_factory.mktemp("jobs") / "box")
        result = maker.project(str(root), preset=maker.PRESET)
        assert result["status"] == "checked" and not result["operator"]["printed"]
        assert result["estimates"] == {"filament_g": 16.64, "print_time_s": 2468}
        assert "16.64 g" in _page(root, 3)
        return root


def test_resume_after_interruption_and_manual_observations(prepared, tmp_path, monkeypatch):
    root = shutil.copytree(prepared, tmp_path / "simulated")
    assert _call(root, fit="assembled")["isError"]
    assert _call(root, counts=["body", True, 0])["isError"]
    assert _call(root, counts=["lid", 0, 1])["structuredContent"]["operator"]["counts"]["lid"] == [0, 1]
    with monkeypatch.context() as patch:
        def interrupted(*args):
            raise OSError("interrupted page write")

        patch.setattr(maker, "page", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            maker.project(str(root), counts=("body", 1, 0))
    assert "Stop." in (root / "index.html").read_text()
    assert _call(root)["structuredContent"]["operator"]["counts"]["body"] == [1, 0]
    assert main(["project", str(root), "--counts", "lid", "1", "1"]) == 0
    assert _call(root, fit="failed")["structuredContent"]["operator"]["fit"] == "failed"
    assert "Fit failed" in _page(root, 3)
    assert _call(root, counts=["lid", 0, 2])["structuredContent"]["operator"]["fit"] == "pending"
    assert main(["project", str(root), "--counts", "lid", "1", "2"]) == 0
    assert _call(root, fit="assembled")["structuredContent"]["operator"]["fit"] == "assembled"
    assert _call(root, preset=maker.PRESET)["structuredContent"]["operator"]["fit"] == "assembled"
    assert "Assembly recorded" in _page(root, 3)


def _progress(root):
    return next(root.glob("jobs-*/assembly/progress.json"))


def test_interrupted_sheet_publication_keeps_bound_observation(prepared, tmp_path, monkeypatch):
    root = shutil.copytree(prepared, tmp_path / "interrupted")
    record = _progress(root)
    previous = json.loads(record.read_bytes())
    replace = Path.replace

    def interrupt(path, target):
        if target == record.with_name("sheet.html"):
            raise OSError("sheet interrupted")
        return replace(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", interrupt)
        with pytest.raises(OSError, match="sheet interrupted"):
            maker.project(str(root), counts=("body", 1, 0))
    assert json.loads(record.read_bytes())["prepared"] == previous["prepared"]
    assert _call(root)["structuredContent"]["operator"]["counts"]["body"] == [1, 0]


def _reject_progress(root):
    before = _snapshot(root)
    for action in ({}, {"counts": ["body", 1, 0]}, {"fit": "pending"}, {"preset": maker.PRESET}):
        assert _call(root, **action)["isError"]
    assert _snapshot(root) == before


def test_same_jobs_in_a_new_build_cannot_inherit_confirmations(prepared, tmp_path, slicer, capsys, monkeypatch):
    original = shutil.copytree(prepared, tmp_path / "original")
    for part in ("body", "lid"):
        assert not _call(original, counts=[part, 1, 0])["isError"]
    assert not _call(original, fit="assembled")["isError"]
    moved = original.rename(tmp_path / "moved")
    monkeypatch.setattr(_prusa, "ENGINE", tmp_path / "missing")
    monkeypatch.setattr(_prusa, "BUNDLE", tmp_path / "missing")
    assert _call(moved)["structuredContent"]["operator"]["fit"] == "assembled"
    previous = _snapshot(moved)
    other = tmp_path / "other"
    result = _call(other, source=str(moved), preset=maker.PRESET)["structuredContent"]
    assert not result["operator"]["printed"]
    assert json.loads((moved / "project.json").read_bytes())["hashes"] == json.loads((other / "project.json").read_bytes())["hashes"]
    shutil.copyfile(_progress(moved), _progress(other))
    swapped = _snapshot(other)
    _reject_progress(other)
    monkeypatch.chdir(other)
    assert main(["project", ".", "--json"]) == 2
    message = json.loads(capsys.readouterr().out)["error"]
    assert "printlint project ../recovered --from ." in message and "--restart" not in message
    assert main(["project", "../recovered", "--from", ".", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "design-only"
    assert _snapshot(moved) == previous and _snapshot(other) == swapped


@pytest.fixture(scope="module")
def recorded(prepared, tmp_path_factory):
    root = shutil.copytree(prepared, tmp_path_factory.mktemp("recorded") / "box")
    for role in ("body", "lid"):
        maker.project(str(root), counts=(role, 1, 0))
    assert maker.project(str(root), fit="assembled")["operator"]["fit"] == "assembled"
    return root


def _saved_command_change(root, part, old, new, record="bound"):
    # Simulate an older checked job with matching file hashes and a 215/60 snapshot.
    state = json.loads((root / "project.json").read_bytes())
    directory = root / state["jobs"] / part
    gcode = directory / "job.gcode"
    data = gcode.read_bytes()
    assert data.count(old) == 1
    gcode.write_bytes(data.replace(old, new))
    manifest = directory / "manifest.json"
    saved = json.loads(manifest.read_bytes())
    saved["artifacts"]["job.gcode"] = state["hashes"][part]["job.gcode"] = _digest(gcode)
    manifest.write_text(json.dumps(saved))
    state["hashes"][part]["manifest.json"] = _digest(manifest)
    if record == "bound":
        progress = json.loads(_progress(root).read_bytes())
        progress["prepared"]["manifests"][part] = state["hashes"][part]["manifest.json"]
        _progress(root).write_text(json.dumps(progress, indent=2) + "\n")
    elif record == "missing":
        _progress(root).unlink()
    (root / "project.json").write_text(json.dumps(state))
    return gcode


@pytest.mark.parametrize("part", ["body", "lid"])
@pytest.mark.parametrize(("comment", "boundary"), [
    (b";Z:0.2 ; first layer", True), (b"; Z_HEIGHT: .2;first", True), (b";TYPE:Perimeter ; after purge", True),
    (b"; FEATURE: Outer wall ; after purge", True), (b";LAYER_CHANGE ; first layer", True),
    (b"; layer_change_gcode = ; layer num/total_layer_count: 1/6", False), (b"; LAYER_CHANGE = M73 L1", False),
    (b"; change_layer_gcode = M73 L1", False), (b";LAYER_COUNT:6", False),
])
def test_saved_purge_boundary_on_resume_and_reuse(recorded, tmp_path, part, comment, boundary):
    root = shutil.copytree(recorded, tmp_path / "old")
    purge = b"G0 X0 Y-4 Z0.2\nG0 X15 E7\n" + comment + b"\nM104 S170\nG0 X25 E4\nM109 S215\n"
    job = _saved_command_change(root, part, b";Z:0.2\n", purge + b";Z:0.2\n")
    line = job.read_bytes().splitlines().index(b"G0 X25 E4") + 1
    before = _snapshot(root)
    for action in ({}, {"preset": maker.PRESET}):
        result = _call(root, **action)
        if boundary:
            assert result["isError"] and "structuredContent" not in result
            assert f"{part}: first model nozzle target mismatch at layer 1, line {line}:" in result["content"][0]["text"]
            page = (root / "index.html").read_text()
            assert "Stop." in page and "job.gcode" not in page
        else:
            assert not result["isError"], result["content"][0]["text"]
            assert result["structuredContent"]["status"] == "checked"
            assert result["structuredContent"]["operator"]["fit"] == "assembled"
            assert _page(root, 3).count("job.gcode") == 2
    after = _snapshot(root)
    assert (before.pop(Path("index.html")) != after.pop(Path("index.html"))) == boundary
    assert before == after


@pytest.mark.parametrize("record", ["bound", "missing", "stale"])
@pytest.mark.parametrize(("part", "command", "layer", "reason"), [
    ("body", b"M109 R200", 2, "nozzle target mismatch"),
    ("lid", b"M140 S0", 2, "bed target"),
    ("lid", b"M190 S60 R45", 2, "Unknown heater target"),
    ("body", None, 1, "missing command"),
])
def test_saved_targets_rechecked_before_resume_or_observations(recorded, tmp_path, part, command, layer, reason, record):
    root = shutil.copytree(recorded, tmp_path / "old")
    # Even a broken assembly record must not hide a contradiction between the
    # saved snapshot and the actual commands.
    if command is None:
        _saved_command_change(root, part, b"M104 S215\n", b"", record)
    else:
        travel = b"G0 X30 Y30 Z0.4 F6000"
        affected = b"\n".join([travel, command, b"G2 I.1 E.01", b"M104 S215", b"M140 S60"])
        _saved_command_change(root, part, travel, affected, record)
    before = _snapshot(root)
    for action in ({}, {"preset": maker.PRESET}, {"counts": [part, 0, 1]}, {"fit": "failed"}):
        result = _call(root, **action)
        assert result["isError"] and "structuredContent" not in result
        message = result["content"][0]["text"]
        assert part in message and f"layer {layer}" in message and reason in message
        assert "printlint project ../recovered --from ." in message and "source" in message and "target" in message
        html = (root / "index.html").read_text()
        assert "Stop." in html and "job.gcode" not in html
    recovered = _call(tmp_path / "recovered", source=str(root))["structuredContent"]
    assert recovered["status"] == "design-only" and not recovered["jobs"]
    assert recovered["operator"] == {"printed": False, "fit": "pending", "counts": {"body": [0, 0], "lid": [0, 0]}}
    after = _snapshot(root)
    assert before.pop(Path("index.html")) != after.pop(Path("index.html"))
    assert before == after


def test_missing_job_offers_preserving_recovery(recorded, tmp_path):
    root = shutil.copytree(recorded, tmp_path / "missing")
    next(root.glob("jobs-*/lid/job.gcode")).unlink()
    before = _digest(_progress(root))
    result = _call(root, counts=["lid", 0, 1])
    assert result["isError"]
    message = result["content"][0]["text"]
    assert "lid" in message and "job.gcode" in message and "printlint project ../recovered --from ." in message
    assert "Stop." in (root / "index.html").read_text()
    assert _digest(_progress(root)) == before


@pytest.mark.parametrize("part", ["body", "lid"])
def test_confirmations_require_each_job_even_with_the_same_build_id(prepared, tmp_path, part):
    root = shutil.copytree(prepared, tmp_path / "changed-job")
    state = json.loads((root / "project.json").read_bytes())
    manifest = root / state["jobs"] / part / "manifest.json"
    job = json.loads(manifest.read_bytes())
    gcode = manifest.with_name("job.gcode")
    # A different, still valid job isolates the stale assembly binding.
    gcode.write_bytes(gcode.read_bytes().replace(b"on test", b"on another day"))
    job["artifacts"]["job.gcode"] = state["hashes"][part]["job.gcode"] = _digest(gcode)
    manifest.write_text(json.dumps(job))
    state["hashes"][part]["manifest.json"] = _digest(manifest)
    (root / "project.json").write_text(json.dumps(state))
    _reject_progress(root)


def test_missing_record_alone_preserves_checked_page_and_sheet(recorded, tmp_path):
    root = shutil.copytree(recorded, tmp_path / "missing")
    path = _progress(root)
    saved = path.read_bytes()
    path.unlink()
    _reject_progress(root)
    assert maker.RECOVERY in _call(root)["content"][0]["text"]
    path.write_bytes(saved)
    assert _call(root)["structuredContent"]["operator"]["fit"] == "assembled"


@pytest.mark.parametrize("change", ["legacy-project", "standalone", "geometry"])
def test_unbound_or_wrong_geometry_requires_a_preserving_revision(prepared, tmp_path, change):
    root = shutil.copytree(prepared, tmp_path / "old")
    path = root / "project.json" if change == "legacy-project" else _progress(root)
    saved = json.loads(path.read_bytes())
    if change == "geometry":
        saved["fingerprint"] = "0" * 64
    else:
        del saved["build_id" if change == "legacy-project" else "prepared"]
    path.write_text(json.dumps(saved))
    before = _snapshot(root)
    _reject_progress(root)
    error = _call(root)["content"][0]["text"]
    assert "source" in error and "target" in error and "--restart" not in error
    new = _call(tmp_path / "recovered", source=str(root))["structuredContent"]
    assert not new["jobs"] and new["operator"]["fit"] == "pending" and _snapshot(root) == before


def test_review_only_pair_never_imports_observations(box, prepared, slicer):
    slicer["body"] = "review-required"
    assert _call(box, preset=maker.PRESET)["structuredContent"]["status"] == "review-required"
    record = _progress(box)
    saved = json.loads(record.read_bytes())
    shutil.copyfile(_progress(prepared), record)
    _reject_progress(box)
    saved["counts"]["body.stl"] = [1, 0]
    record.write_text(json.dumps(saved))
    _reject_progress(box)


@pytest.mark.parametrize("pattern", ["design/design.json", "design/body.stl", "design/brief.toml", "design/submission.json",
                                     "design/check.json", "jobs-*/body/job.gcode", "jobs-*/lid/readback.json", "jobs-*/lid/preset.ini",
                                     "jobs-*/body/manifest.json", "jobs-*/lid/preview.png"])
def test_stale_artifact_blocks_resume_and_recording(prepared, tmp_path, pattern):
    root = shutil.copytree(prepared, tmp_path / "stale")
    path = next(root.glob(pattern))
    progress = next(root.glob("jobs-*/assembly/progress.json"))
    before = _digest(progress)
    path.write_bytes(path.read_bytes() + b" ")
    for args in ({}, {"counts": ["body", 1, 0]}, {"preset": maker.PRESET}):
        result = _call(root, **args)
        assert result["isError"] and path.name in result["content"][0]["text"]
        assert "Both toolpaths checked" not in (root / "index.html").read_text()
    assert _digest(progress) == before


def test_rejected_updates_preserve_pages_and_records(prepared, tmp_path):
    root = shutil.copytree(prepared, tmp_path / "rejected")
    before = _snapshot(root)
    for repeated in (["--counts", "body", "1", "0", "--counts", "lid", "1", "0"], ["--fit", "failed", "--fit", "pending"]):
        with pytest.raises(SystemExit, match="2"):
            main(["project", str(root), *repeated])
    assert _call(root, counts=["body", 1, 0], fit="pending")["isError"]
    assert _call(root, counts=["body", 1, 0], fit=None)["isError"]
    assert _call(root, counts=["body", -1, 1])["isError"]
    msg = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "printlint_project", "arguments": {"target": str(root), "counts": ["body", 1, 0]},
    }})
    output = StringIO()
    serve_stdio(StringIO(msg.replace('"counts":', '"counts":["lid",0,1],"counts":')), output)
    assert "Duplicate" in json.loads(output.getvalue())["error"]["message"]
    assert _snapshot(root) == before
    progress = next(root.glob("jobs-*/assembly/progress.json"))
    progress.write_text(progress.read_text().replace('"fit":', '"fit": "failed", "fit":'))
    malformed = _snapshot(root)
    assert _call(root, counts=["body", 1, 0])["isError"]
    assert _snapshot(root) == malformed


@pytest.mark.parametrize("invalid", ["first_model_targets", "geometry", "input_extents_mm", "model_span_and_top_mm",
                                     "footprint_angle_deg", "input_uv_mm", "model_uv_mm", "nozzle_c", "bed_c", "wrong_preset_target"])
def test_prequalification_manifests_do_not_resume(prepared, tmp_path, invalid):
    root = shutil.copytree(prepared, tmp_path / "outdated")
    state = json.loads((root / "project.json").read_bytes())
    manifest = root / state["jobs"] / "lid/manifest.json"
    old = json.loads(manifest.read_bytes())
    evidence = old["evidence"]
    if invalid in ("nozzle_c", "bed_c"):
        evidence["first_model_targets"][invalid] += 10
    elif invalid == "wrong_preset_target":
        readback = manifest.with_name("readback.json")
        report = json.loads(readback.read_bytes())
        report["metrics"]["gcode"]["bed_temp_c"] = evidence["first_model_targets"]["bed_c"] = 45
        readback.write_text(json.dumps(report))
        old["artifacts"]["readback.json"] = state["hashes"]["lid"]["readback.json"] = _digest(readback)
    else:
        del (evidence if invalid in evidence else evidence["geometry"])[invalid]
    manifest.write_text(json.dumps(old))
    state["hashes"]["lid"]["manifest.json"] = _digest(manifest)
    (root / "project.json").write_text(json.dumps(state))
    refused = _call(root)
    assert refused["isError"]
    if invalid == "wrong_preset_target":
        assert "Mismatched first model heater targets" in refused["content"][0]["text"]
    assert _call(root, counts=["lid", 1, 0])["isError"]
    assert "Stop." in (root / "index.html").read_text()
