"""Fitted-box inputs, fresh previews and exclusive project publication."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from PIL import Image

from ..design import Box, parse_request
from ..design.project import _write_parts
from ..project import DESIGN_FILES, _create, project
from ..project.handoff import _plain
from ..project.inspection import SavedDesign, _stamp, inspect_design
from .preview import views

FIELDS = ("Length", "Width", "Height", "Wall", "Overlap", "Side gap")
_FILES = (*(f"design/{name}" for name in DESIGN_FILES), "index.html", ".assembly.lock", "project.json")


def number(value: float) -> str:
    return str(value).removesuffix(".0")


def gap_mm(value: float) -> str:
    return (f"{value:.2f}" if round(value, 2) == value else number(value)) + " mm"


def dimensions(values: Iterable[float]) -> str:
    return " × ".join(f"{n:.12g}" for n in values) + " mm"


def fields(box: Box) -> tuple[str, ...]:
    return tuple(map(number, (*box.inside_mm, box.wall_mm, box.engagement_mm, box.clearance_mm)))


def changes(original: Box, updated: Box) -> str:
    edits = [f"{name} {old} to {new} mm" for name, old, new in zip(FIELDS, fields(original), fields(updated), strict=True) if old != new]
    if original.printer != updated.printer:
        edits.append(f"Printer {original.printer} to {updated.printer}")
    return "   ·   ".join(edits)


def parse(values: Sequence[str], printer: str, request: str | None = None) -> Box:
    """A description replaces only the inside sizes. Never fill in an incomplete edit."""
    def read(index: int) -> float:
        value = values[index].strip()
        if len(value) > 32 or not re.fullmatch(r"[0-9]+|[0-9]*\.[0-9]+", value):
            raise ValueError(f"Enter a complete {FIELDS[index].lower()} in mm. Use a decimal point for fractions.")
        return float(value)

    if len(values) != len(FIELDS):
        raise ValueError("Give all six measurements in mm.")
    wall, overlap, gap = read(3), read(4), read(5)
    try:
        if request is not None:
            return parse_request(request, printer=printer, wall_mm=wall, engagement_mm=overlap, clearance_mm=gap)
        return Box((read(0), read(1), read(2)), printer, wall, gap, overlap)
    except ValueError as error:
        message = str(error)
        if "INSIDE" in message:
            raise ValueError("Describe one rectangular box with a slip-on lid. Give one inside size in mm, without extra features.") from error
        message = message.replace("engagement_mm (--engagement)", "overlap").replace("engagement_mm", "overlap")
        raise ValueError(message.replace("wall_mm", "wall thickness").replace("clearance_mm per side", "side gap")) from error


@dataclass(frozen=True)
class Preview:
    box: Box
    summary: dict[str, Any]
    views: dict[str, Image.Image]
    files: dict[str, bytes]

    @property
    def passed(self) -> bool:
        return self.summary["geometry_strict"] is True


def build(box: Box) -> Preview:
    """Keep the exact checked files with their preview, never a path into an old project."""
    with TemporaryDirectory() as temporary:
        root = Path(temporary) / "draft"
        _create(root, box)
        summary = project(str(root))  # Only the new, private draft may refresh its page.
        files = {name: (root / name).read_bytes() for name in _FILES} if summary["geometry_strict"] else {}
        return Preview(box, summary, views(root / "design"), files)


def _folder(path: Path) -> Path:
    try:
        return path.expanduser()
    except RuntimeError as error:
        raise ValueError("Cannot find that home folder. Use a complete path or browse to a folder.") from error


def reopen(root: Path) -> tuple[SavedDesign, Preview]:
    saved = inspect_design(_folder(root))
    with TemporaryDirectory() as temporary:
        # Only the generator supplies paths and meshes to the renderer, even on Open.
        _write_parts(saved.box, Path(temporary))
        preview = Preview(saved.box, saved.summary, views(Path(temporary)), {})
    saved.verify()
    return saved, preview


def _destination(parent: Path, name: str, source: SavedDesign | None) -> Path:
    reserved = re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³])", name.split(".")[0].rstrip())
    if not name or not name.isprintable() or name.strip() != name or name.endswith(".") or re.search(r'[<>:"/\\|?*]', name) or reserved:
        raise ValueError("Use a new folder name without paths, reserved characters or trailing dots or spaces.")
    if len(name.encode("utf-8")) > 255:
        raise ValueError("Use a shorter folder name.")
    parent = _folder(parent)
    try:
        _plain(parent, directory=True)
        parent = parent.resolve(strict=True)
    except OSError as error:
        raise ValueError("Choose an existing parent folder where you can save projects.") from error
    if source:
        source.verify()
        if parent != source.root.parent.resolve(strict=True):
            raise ValueError("Choose a new sibling beside the original project.")
    if any((p / "project.json").exists() for p in (parent, *parent.parents)):
        raise ValueError("Choose a location outside existing projects.")
    return parent / name


def _write_export(path: Path, data: bytes, written: dict[Path, tuple[int, ...]]) -> None:
    with path.open("xb") as stream:
        try:
            stream.write(data)
            stream.flush()
        finally:
            created = os.fstat(stream.fileno())
            written[path] = _stamp(created)

    # Windows can report different timestamps on an open handle and a closed path.
    # Only adopt the final stamp for the same file with the exact bytes we wrote.
    closed = path.lstat()
    if _stamp(closed) == written[path]:
        return
    if not os.path.samestat(created, closed):
        raise OSError("The destination file was replaced while saving.")
    with path.open("rb") as check:
        if check.read(len(data) + 1) != data:
            raise OSError("The destination file changed while saving.")
    written[path] = _stamp(closed)


def publish(preview: Preview, parent: Path, name: str, source: SavedDesign | None = None) -> SavedDesign:
    """Reserve a new directory atomically on every OS. Publish project.json last."""
    if not preview.passed or not preview.files:
        raise ValueError("Check the edited design before saving.")
    root = _destination(parent, name, source)
    try:
        root.mkdir(mode=0o700)
    except FileExistsError as error:
        raise FileExistsError(f"'{name}' already exists. Choose another name.") from error
    directories = {root: root.lstat()}
    written: dict[Path, tuple[int, ...]] = {}
    try:
        design = root / "design"
        design.mkdir(mode=0o700)
        directories[design] = design.lstat()
        for filename in _FILES:
            if filename == "project.json" and source:
                source.verify()
            if any(not os.path.samestat(info, path.lstat()) for path, info in directories.items()):
                raise OSError("The destination changed while saving. Choose another name.")
            _write_export(root / filename, preview.files[filename], written)
        saved = inspect_design(root)
        if not os.path.samestat(directories[root], root.lstat()) or saved.box != preview.box:
            raise OSError("The saved project was replaced. Choose another name.")
        if source:
            source.verify()
        return saved
    except BaseException:
        # An inode can be reused immediately. Leave files alone if their metadata changed.
        for path, stamp in reversed(written.items()):
            with suppress(OSError):
                if stamp == _stamp(path.lstat()):
                    path.unlink()
        for directory, identity in reversed(directories.items()):
            with suppress(OSError):
                if os.path.samestat(identity, directory.lstat()):
                    directory.rmdir()
        raise
