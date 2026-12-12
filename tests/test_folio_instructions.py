"""Exercise the instructions as read from a saved Folio, without a slicer."""

import json
import re
import shlex
from html.parser import HTMLParser

from test_folio_return import _members, _write

from printlint.cli import main
from printlint.design import folio
from printlint.project import project
from printlint.project.handoff import handoff


class Page(HTMLParser):
    def __init__(self, root):
        super().__init__()
        self.body = False
        self.text = []
        self.links = []
        self.downloads = []
        self.feed((root / "index.html").read_text(encoding="utf-8"))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.body = True
        if tag == "a":
            link = dict(attrs)
            self.links.append(link["href"])
            if "download" in link:
                self.downloads.append(link["href"])

    def handle_data(self, data):
        if self.body:
            self.text.append(data.strip())


def test_folio_routes_and_displayed_commands(tmp_path, monkeypatch):
    root = tmp_path / "my folio"
    result = project(str(root), design="folio")
    page = Page(root)
    guide = (root / "design/assembly.md").read_text(encoding="utf-8")
    assert "labeled" in result["next"] and "Import one tray.stl" not in result["next"]
    assert page.downloads == ["design/tray.stl", "design/lid.stl"]
    assert "design/assembly.md" in page.links
    for link in page.links:
        if not link.startswith("#"):
            assert (root / link).is_file()
    assert "design/assembly.md" in guide and "Standalone" in guide and "skip all commands" in guide
    links = re.findall(r"\]\(([^)]+)\)", guide)
    assert {"tray.stl", "lid.stl", "loading.png", "preview.png", "fit.json"} <= set(links)
    for link in links:
        assert (root / "design" / link).is_file()

    commands = [line for line in guide.splitlines() if line.startswith("printlint ")]
    assert commands == [
        "printlint handoff . ../studio-pair",
        "printlint handoff . ../studio-pair --verify",
        "printlint folio-return . ../studio-pair --tray ../tray.gcode.3mf --lid ../lid.gcode.3mf --out ../review",
        "printlint inspect ../tray.gcode.3mf --json",
    ]
    assert [line for line in page.text if line.startswith(("printlint handoff ", "printlint folio-return ", "printlint inspect "))] == commands
    for text in (" ".join(page.text), guide.replace("`", "")):
        for role in ("tray", "lid"):
            assert f"Slice folio-<id>-{role}.stl alone and export ../{role}.gcode.3mf" in text
        for phrase in ("project root", "project.json", "unused sibling", "manifest.json", "same pair path", "paths with spaces",
                       "printlint --help", "older", "unlabeled", "full object names", "32-character ID",
                       "fresh labeled pair", "re-slice both", "even if the lid", "02.09.02.65", "P1S (C12)",
                       "0.4 mm standard flow nozzle", "0.20mm Standard @BBL X1C", "Bambu PETG HF in slot 1", "Textured PEI Plate",
                       "tray wells up", "lid roof down", "hooks up", "original scale", "auto-rotation and supports off",
                       "several plates in one archive", "old filename", "one plate and one labeled object",
                       "outside both the project and the pair", "new report folder", "stop (exit 1)", "consistent (exit 0)", "exit 2",
                       "read-only", "cannot prove origin", "print readiness", "printing manually", "No latch"):
            assert phrase in text
        assert set(re.findall(r"\bprintlint ([\w-]+)", text)) == {"--help", "project", "handoff", "folio-return", "inspect"}
        assert "Import one tray.stl" not in text
        assert text.index(commands[1]) < text.index("P1S (C12)") < text.index(commands[2]) < text.index("../review/index.html")
        assert text.index("Try the empty slide") < text.index("load from above") < text.index("slide right (+X)") < text.index("Slide left")

    monkeypatch.chdir(root.resolve())
    issue, verify, review, inspect = commands
    for command in (issue, verify):
        assert main(shlex.split(command)[1:]) == 0
    pair = tmp_path / "studio-pair"
    manifest = json.loads((pair / "manifest.json").read_bytes())
    for role in ("tray", "lid"):
        stl = pair / manifest["parts"][role]["file"]
        _write(tmp_path / f"{role}.gcode.3mf", _members(stl, 1))
    assert main(shlex.split(review)[1:]) == 0
    report = json.loads((tmp_path / "review/report.json").read_bytes())
    assert report["status"] == "consistent" and report["manifest"] == manifest
    assert (tmp_path / "review/index.html").is_file()
    assert main(shlex.split(inspect)[1:]) == 0


def test_resume_keeps_earlier_guide_and_issued_pair(tmp_path, monkeypatch):
    root = tmp_path / "original"
    with monkeypatch.context() as earlier:
        earlier.setattr(folio, "guide", lambda passed: "Import one tray.stl and one lid.stl separately in Bambu Studio.")
        project(str(root), design="folio")
    pair = tmp_path / "issued"
    issued = handoff(str(root), str(pair))
    root = root.rename(tmp_path / "moved")
    pair = pair.rename(tmp_path / "moved pair")
    (root / "index.html").unlink()
    before = {path: path.read_bytes() for path in tmp_path.rglob("*") if path.is_file()}
    project(str(root))
    page = Page(root)
    assert "printlint handoff . ../studio-pair --verify" in page.text
    assert any(line.startswith("printlint folio-return . ../studio-pair ") for line in page.text)
    assert "Import one tray.stl" not in " ".join(page.text)
    assert handoff(str(root), str(pair), verify=True)["manifest"] == issued["manifest"]
    assert all(path.read_bytes() == data for path, data in before.items())


def test_failed_folio_stops_before_either_route(tmp_path, monkeypatch):
    monkeypatch.setattr(folio, "BRIEF", folio.BRIEF.replace("max_pieces = 2", "max_pieces = 1"))
    root = tmp_path / "failed"
    result = project(str(root), design="folio")
    assert result["status"] == "design-failed"
    page = Page(root)
    assert not page.downloads
    assert not any(link.endswith(".stl") for link in page.links)
    guide = (root / "design/assembly.md").read_text(encoding="utf-8")
    assert ".stl" not in guide
    for text in (result["next"], " ".join(page.text), guide):
        assert "Stop." in text
        assert not any(term in text.lower() for term in (
            "handoff", "bambu studio", "piece per plate", "slicing", "slice ", "printing manually", "download",
            "folio-return", "printlint inspect", ".gcode", "--tray", "--lid", "--out", "review", "try the empty slide",
        ))
