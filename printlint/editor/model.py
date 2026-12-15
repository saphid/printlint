"""Fitted-box inputs, fresh previews and exclusive project publication."""

from __future__ import annotations

import errno
import os
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from PIL import Image

from ..design import Box, parse_request
from ..design.project import _write_parts
from ..project import DESIGN_FILES, _create, project
from ..project.handoff import _plain
from ..project.inspection import SavedDesign, _stamp, inspect_design
from .preview import Scene, draft, views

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
    labels = ("Inside length", "Inside width", "Inside height", *FIELDS[3:])
    edits = [f"{name} {old} to {new} mm" for name, old, new in zip(labels, fields(original), fields(updated), strict=True) if old != new]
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
    scene: Scene
    files: dict[str, bytes]

    @property
    def views(self) -> dict[str, Image.Image]:
        return {name: panel.image for name, panel in self.scene.panels.items()}

    @property
    def passed(self) -> bool:
        return self.summary["geometry_strict"] is True


def sketch(box: Box, mode: str) -> Image.Image:
    with TemporaryDirectory() as temporary:
        directory = Path(temporary)
        _write_parts(box, directory)
        return draft(directory, mode)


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


def _rename_exclusive(stage: Path, destination: Path) -> None:
    """Publish a directory in one operation, even when another save takes the name."""
    if sys.platform == "win32":
        # On Windows os.rename refuses an existing target, including an empty folder.
        os.rename(stage, destination)
        return

    # POSIX rename can silently replace an empty directory. Never fall back to it.
    unsupported = "Cannot create a new folder safely here. Choose a local drive that supports exclusive folder moves."
    if sys.platform not in ("linux", "darwin"):
        raise OSError(unsupported)
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        old, new = os.fsencode(stage), os.fsencode(destination)
        if sys.platform == "linux":
            at_fdcwd, rename_noreplace = -100, 1
            libc.renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
            result = libc.renameat2(at_fdcwd, old, at_fdcwd, new, rename_noreplace)
        else:
            rename_excl = 4
            libc.renamex_np.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
            result = libc.renamex_np(old, new, rename_excl)
    except (ImportError, AttributeError) as error:
        raise OSError(unsupported) from error
    if result:
        code = ctypes.get_errno()
        if code in (errno.EINVAL, errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise OSError(unsupported)
        if code in (errno.EEXIST, errno.ENOTEMPTY):
            raise FileExistsError
        raise OSError(code, os.strerror(code), destination)


def _stage(preview: Preview, stage: Path) -> SavedDesign:
    stage.mkdir(mode=0o700)
    design = stage / "design"
    design.mkdir(mode=0o700)
    created: dict[str, os.stat_result] = {}
    for name in _FILES:
        with (stage / name).open("xb") as stream:
            stream.write(preview.files[name])
            created[name] = os.fstat(stream.fileno())

    saved = inspect_design(stage)
    if saved.box != preview.box or not saved.summary["geometry_strict"]:
        raise ValueError("The saved design does not match the checked box. Check the design again.")
    expected = {stage / name for name in created} | {design}
    if any(path not in expected for directory in (stage, design) for path in directory.iterdir()):
        raise OSError("Unexpected files appeared while saving. Try again.")
    # Compare closed files with the preview, including the page and lock outside
    # the design hashes. Windows can finalize write timestamps only on close.
    for name, info in created.items():
        path = stage / name
        _plain(path)
        if not os.path.samestat(info, path.lstat()):
            raise OSError(f"{path.name} was replaced while saving. Try again.")
        data = preview.files[name]
        with path.open("rb") as check:
            if check.read(len(data) + 1) != data:
                raise OSError(f"{path.name} changed while saving. Try again.")
    saved.verify()
    return saved


def publish(preview: Preview, parent: Path, name: str, source: SavedDesign | None = None) -> SavedDesign:
    """Validate in private. The requested name is never a cleanup target."""
    if not preview.passed or set(preview.files) != set(_FILES):
        raise ValueError("Check the edited design before saving.")
    root = _destination(parent, name, source)
    collision = f"'{name}' already exists. Choose another name."
    if os.path.lexists(root):
        raise FileExistsError(collision)

    with TemporaryDirectory(dir=root.parent, prefix=".printlint-", ignore_cleanup_errors=True) as private:
        stage = Path(private) / "project"
        saved = _stage(preview, stage)
        original = stage.lstat()
        if source:
            source.verify()
        try:
            _rename_exclusive(stage, root)
        except FileExistsError as error:
            raise FileExistsError(collision) from error

    # Moving the directory can change its own ctime. Retain the checked identities
    # of all its contents, and never undo the move if someone edits the result.
    try:
        current = root.lstat()
        if not os.path.samestat(original, current):
            raise OSError("The saved folder was replaced.")
        published = replace(
            saved, root=root, summary=saved.summary | {"page": str(root / "index.html")},
            _identity=(_stamp(current), *saved._identity[1:]),
        )
        published.verify()
    except (OSError, ValueError) as error:
        raise ValueError(f"'{name}' was created, but the editor could not verify it. Check the folder or save under a new name.") from error
    return published
