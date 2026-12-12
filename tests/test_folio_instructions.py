"""Exercise the instructions as read from a saved Folio, without a slicer."""

import re
import shlex
from html.parser import HTMLParser

from printlint.cli import main
from printlint.design import folio
from printlint.project import project
from printlint.project.handoff import handoff


class Page(HTMLParser):
    def __init__(self, root):
        super().__init__()
        self.body = False
        self.text = []
        self.downloads = []
        self.feed((root / "index.html").read_text(encoding="utf-8"))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            self.body = True
        if tag == "a":
            link = dict(attrs)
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
    assert "design/assembly.md" in guide and "standalone" in guide.lower()
    links = re.findall(r"\]\(([^)]+)\)", guide)
    assert {"tray.stl", "lid.stl", "loading.png", "preview.png", "fit.json"} <= set(links)
    for link in links:
        assert (root / "design" / link).is_file()

    commands = [line for line in page.text if line.startswith("printlint handoff")]
    assert commands == ["printlint handoff . ../studio-pair", "printlint handoff . ../studio-pair --verify"]
    assert [line for line in guide.splitlines() if line.startswith("printlint handoff")] == commands
    for text in (" ".join(page.text), guide):
        for phrase in ("project root", "project.json", "unused sibling", "manifest.json", "folio-<id>-tray.stl", "folio-<id>-lid.stl",
                       "If your build supports", "unlabeled", "returned jobs", "cannot prove origin", "print readiness",
                       "full object names", "separate plates", "fresh labeled pair", "re-slice both", "even if the lid",
                       "P1S", "nozzle", "PETG", "build plate", "supports off", "printing manually", "No latch"):
            assert phrase in text
        assert set(re.findall(r"\bprintlint (\w+)", text)) == {"project", "handoff"}
        assert "Import one tray.stl" not in text
        assert text.index("Try the empty slide") < text.index("load from above") < text.index("slide right (+X)") < text.index("Slide left")

    monkeypatch.chdir(root.resolve())
    for command in commands:
        assert main(shlex.split(command)[1:]) == 0
    assert (tmp_path / "studio-pair/manifest.json").is_file()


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
    for text in (result["next"], " ".join(page.text), (root / "design/assembly.md").read_text(encoding="utf-8")):
        assert "Stop." in text
        assert not any(term in text.lower() for term in ("handoff", "bambu studio", "piece per plate", "slicing", "printing manually"))
