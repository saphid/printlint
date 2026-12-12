from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
from io import BytesIO
from pathlib import Path

import pytest
import trimesh
from PIL import Image

import printlint.assembly as assembly
from printlint.assembly import ChangedInputs, build_sheet
from printlint.assembly.__main__ import main


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "source"
    root.mkdir()
    for name, height in (("body.stl", 20), ("lid.stl", 3)):
        trimesh.creation.box(extents=(40, 30, height)).export(root / name)
    manifest = {
        "parts": [{"file": "body.stl", "quantity": 2, "role": "body"}, {"file": "lid.stl", "role": "lid"}],
        "fasteners": [{"spec": "M3 <nut> & washer", "quantity": 3}],
        "assembly_instances": [
            {"file": "body.stl"},
            {"file": "lid.stl", "rotate_deg": [180, 0, 0], "translate_mm": [0, 0, 23]},
        ],
    }
    (root / "submission.json").write_text(json.dumps(manifest))
    return root, tmp_path / "build"


def test_printable_pending_sheet_and_private_inputs(project):
    root, work = project
    before = {path: path.read_bytes() for path in root.iterdir()}
    sheet = build_sheet(root, work)
    assert not sheet.printed and not sheet.hardware_ready and sheet.fit == "pending"
    assert sheet.counts == {"body.stl": (0, 0), "lid.stl": (0, 0)}
    html = sheet.path.read_text(encoding="utf-8")
    assert "0 / 2" in html and "3 × M3 &lt;nut&gt; &amp; washer" in html
    assert "Flip lid.stl 180° about X" in html and "translate (0, 0, 23) mm" in html
    assert "@media print" in html and str(root) not in html and "https:" not in html
    embedded = re.search(r'data:image/png;base64,([^"]+)', html)
    image = Image.open(BytesIO(base64.b64decode(embedded[1], validate=True)))
    assert image.format == "PNG" and len(image.getcolors(1_000_000)) > 10
    assert {path: path.read_bytes() for path in root.iterdir()} == before


def test_failed_print_reprint_physical_fit_retry_and_corrections(project):
    build_sheet(*project, counts=("body.stl", 1, 1))
    partial = build_sheet(*project, counts=("lid.stl", 1, 0))
    assert not partial.printed and partial.counts["body.stl"] == (1, 1)
    with pytest.raises(ValueError):
        build_sheet(*project, fit="assembled")
    assert build_sheet(*project, counts=("body.stl", 2, 1)).printed
    with pytest.raises(ValueError):
        build_sheet(*project, fit="assembled")
    assert build_sheet(*project, hardware=True).fit == "pending"
    assert build_sheet(*project, fit="failed").fit == "failed"
    assert build_sheet(*project).fit == "failed"
    assert build_sheet(*project, counts=("lid.stl", 0, 1)).fit == "pending"
    build_sheet(*project, counts=("lid.stl", 1, 1))
    assert build_sheet(*project, fit="assembled").fit == "assembled"
    assert build_sheet(*project, counts=("lid.stl", 1, 1)).fit == "assembled"
    assert build_sheet(*project, fit="pending").fit == "pending"
    build_sheet(*project, fit="assembled")
    assert build_sheet(*project, hardware=False).fit == "pending"
    build_sheet(*project, hardware=True)
    build_sheet(*project, fit="assembled")
    assert build_sheet(*project, counts=("body.stl", 1, 0)).fit == "pending"


@pytest.mark.parametrize("change", ["bytes", "quantity", "pose", "hardware", "instance-only"])
def test_changed_inputs_never_reuse_completion(project, change):
    root, work = project
    path = root / "submission.json"
    manifest = json.loads(path.read_text())
    if change == "instance-only":
        (root / "guide.stl").write_bytes((root / "lid.stl").read_bytes())
        manifest["assembly_instances"].append({"file": "guide.stl"})
        path.write_text(json.dumps(manifest))
    build_sheet(*project, counts=("body.stl", 2, 0))
    build_sheet(*project, counts=("lid.stl", 1, 0))
    build_sheet(*project, hardware=True)
    old = build_sheet(*project, fit="assembled")
    record = work / "progress.json"
    original = record.read_bytes()
    if change in ("bytes", "instance-only"):
        target = root / ("guide.stl" if change == "instance-only" else "body.stl")
        timestamp = target.stat().st_mtime_ns
        target.write_bytes(b"X" + target.read_bytes()[1:])
        os.utime(target, ns=(timestamp, timestamp))
    else:
        if change == "quantity":
            manifest["parts"][0]["quantity"] = 1
        elif change == "pose":
            manifest["assembly_instances"][1]["translate_mm"][2] += 1
        else:
            manifest["fasteners"][0]["quantity"] = 1
        path.write_text(json.dumps(manifest))
    with pytest.raises(ChangedInputs):
        build_sheet(*project)
    with pytest.raises(ChangedInputs):
        build_sheet(*project, fit="assembled")
    assert record.read_bytes() == original
    fresh = build_sheet(*project, restart=True)
    assert fresh.fingerprint != old.fingerprint and fresh.fit == "pending" and not fresh.hardware_ready
    assert fresh.counts == {"body.stl": (0, 0), "lid.stl": (0, 0)}


def test_no_invented_instructions_or_active_markup(project):
    root, work = project
    (root / "body.stl").rename(root / "A&B.stl")
    (root / "submission.json").write_text(
        json.dumps(
            {
                "parts": [{"file": "A&B.stl", "role": "<script>alert(1)</script>"}, {"file": "lid.stl"}],
            }
        )
    )
    html = build_sheet(root, work).path.read_text(encoding="utf-8")
    assert "A&amp;B.stl" in html and "&lt;script&gt;" in html and "<script>" not in html
    assert "Check the design instructions" in html and "Flip" not in html and "rim" not in html
    assert "None listed" in html and "no exploded assembly" in html
    with pytest.raises(ValueError):
        build_sheet(*project, hardware=True)
    build_sheet(*project, counts=("A&B.stl", 1, 0))
    build_sheet(*project, counts=("lid.stl", 1, 0))
    assert build_sheet(*project, fit="assembled").fit == "assembled"


def _reject_cli(project, monkeypatch, capsys, *args):
    monkeypatch.setattr(sys, "argv", ["printlint.assembly", *map(str, project), *args])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2
    diagnostic = capsys.readouterr().err
    assert "error:" in diagnostic and "Traceback" not in diagnostic


def test_repeated_and_mixed_actions_preserve_assembled_build(project, monkeypatch, capsys):
    root, work = project
    manifest = root / "submission.json"
    inputs = json.loads(manifest.read_bytes())
    inputs["parts"][0]["quantity"] = 1
    manifest.write_text(json.dumps(inputs))
    build_sheet(*project, counts=("body.stl", 1, 0))
    build_sheet(*project, counts=("lid.stl", 1, 1))
    build_sheet(*project, hardware=True)
    sheet = build_sheet(*project, fit="assembled").path
    record = work / "progress.json"
    before = record.read_bytes()
    sheet.write_bytes(sheet.read_bytes() + b"operator notes")
    original = sheet.read_bytes()
    for args in [
        ("--counts", "lid.stl", "0", "2", "--counts", "body.stl", "1", "0"),
        ("--fit", "failed", "--fit", "assembled"),
        ("--hardware", "pending", "--hardware", "ready"),
        ("--restart", "--restart"),
        ("--restart", "--fit", "pending"),
        ("--counts", "lid.stl", "0", "2", "--hardware", "ready"),
    ]:
        _reject_cli(project, monkeypatch, capsys, *args)
        assert record.read_bytes() == before and sheet.read_bytes() == original
    ambiguous = before.replace(b'"lid.stl":', b'"lid.stl": [0, 2], "lid.stl":')
    record.write_bytes(ambiguous)
    _reject_cli(project, monkeypatch, capsys)
    assert record.read_bytes() == ambiguous and sheet.read_bytes() == original
    record.write_bytes(before)
    assert build_sheet(*project).fit == "assembled"
    build_sheet(*project, counts=("lid.stl", 0, 2))
    build_sheet(*project, counts=("body.stl", 1, 0))
    resumed = build_sheet(*project)
    assert resumed.fit == "pending" and resumed.counts["lid.stl"] == (0, 2)


def test_bad_updates_and_corrupt_records_do_not_overwrite_progress(project, monkeypatch, capsys):
    root, work = project
    build_sheet(*project, counts=("body.stl", 1, 0))
    record = work / "progress.json"
    before = record.read_bytes()
    for counts in [("body.stl", -1, 0), ("lid.stl", 2, 0), ("lid.stl", True, 0), ("lid.stl", 0, -1), ("other", 1, 0)]:
        with pytest.raises(ValueError):
            build_sheet(*project, counts=counts)
    with pytest.raises(ValueError):
        build_sheet(*project, fit="failed")
    with pytest.raises(ValueError):
        build_sheet(*project, fit="assembled", restart=True)
    with pytest.raises(ValueError):
        build_sheet(root, root / "build")
    assert record.read_bytes() == before
    sheet = work / "sheet.html"
    sheet.write_bytes(b"operator notes")
    for damage in [
        b"{",
        b"[]",
        b'{"format":"printlint-assembly-1"}',
        before.replace(b'"lid.stl":', b'"lid.stl": [0, 2], "lid.stl":'),
        before.replace(b'"fit":', b'"fit": "assembled", "fit":'),
        before.replace(b'"body.stl":', rb'"body\u002estl": [0, 1], "body.stl":'),
        json.dumps(dict(json.loads(before), fingerprint="bad")).encode(),
        json.dumps(dict(json.loads(before), fit="assembled")).encode(),
        json.dumps(dict(json.loads(before), counts={"body.stl": None})).encode(),
    ]:
        record.write_bytes(damage)
        for restart in (False, True):
            with pytest.raises(ValueError):
                build_sheet(*project, restart=restart)
            assert record.read_bytes() == damage and sheet.read_bytes() == b"operator notes"
            _reject_cli(project, monkeypatch, capsys, *(["--restart"] if restart else []))
            assert record.read_bytes() == damage and sheet.read_bytes() == b"operator notes"


@pytest.mark.parametrize("interrupted", ["progress.json", "sheet.html"])
def test_interrupted_replace_resumes_from_last_committed_totals(project, monkeypatch, interrupted):
    build_sheet(*project, counts=("body.stl", 1, 0))
    replace = os.replace

    def interrupt(source, destination):
        if Path(destination).name == interrupted:
            raise OSError("interrupted")
        replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt)
        with pytest.raises(OSError):
            build_sheet(*project, counts=("body.stl", 2, 1))
    resumed = build_sheet(*project)
    expected = (1, 0) if interrupted == "progress.json" else (2, 1)
    assert resumed.counts["body.stl"] == expected
    assert f"{expected[0]} / 2" in resumed.path.read_text(encoding="utf-8")


def test_concurrent_cli_updates_resume_in_new_process(project):
    command = [sys.executable, "-m", "printlint.assembly", *map(str, project)]
    processes = [
        subprocess.Popen([*command, "--counts", name, "1", "0"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for name in ("body.stl", "lid.stl")
    ]
    for process in processes:
        _, errors = process.communicate(timeout=60)
        assert process.returncode == 0, errors
    resumed = subprocess.run(command, check=True, capture_output=True, text=True).stdout
    assert "1/2 usable" in resumed and "1/1 usable" in resumed and "Fit: pending" in resumed
    error = subprocess.run([*command, "--fit", "assembled"], capture_output=True, text=True)
    assert error.returncode == 2 and "Traceback" not in error.stderr


def test_missing_or_changing_input_does_not_commit_observation(project, monkeypatch):
    root, work = project
    build_sheet(*project)
    original = (work / "progress.json").read_bytes()
    lid = root / "lid.stl"
    mesh = lid.read_bytes()
    lid.unlink()
    with pytest.raises(ValueError):
        build_sheet(*project, counts=("body.stl", 2, 0))
    lid.write_bytes(mesh)
    render = assembly.render

    def edit_during_render(*args, **kwargs):
        image = render(*args, **kwargs)
        lid.write_bytes(mesh + b"changed")
        return image

    monkeypatch.setattr(assembly, "render", edit_during_render)
    with pytest.raises(ChangedInputs):
        build_sheet(*project, counts=("body.stl", 2, 0))
    assert (work / "progress.json").read_bytes() == original


def test_unrelated_output_is_not_replaced_even_on_restart(project):
    _, work = project
    work.mkdir()
    unrelated = work / "sheet.html"
    unrelated.write_text("unrelated")
    with pytest.raises(ValueError):
        build_sheet(*project, restart=True)
    assert unrelated.read_text() == "unrelated"
