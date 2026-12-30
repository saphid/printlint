"""Independent, replayable containment checks for the print STLs of a saved project."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import islice
from pathlib import Path
from typing import Any

from ...design.folio import Folio
from ...geometry.build_volume import SOLVER_REVISION, BuildVolume, Mode, Transform, load_print_stl
from .. import MAX_PROJECT_FILE_BYTES, PARTS, _files, _hashes, _read, _validated_design, _verify
from ..handoff import ROLES, _directory, _plain, _publish
from ._view import describe, next_step
from ._volumes import named_volume

__all__ = ["describe", "named_volume", "placement"]

_RECORD = "placement.json"
_VIEW = "README.txt"
_ROLES = {"box": PARTS, "folio": ROLES}


def _encode(data: object) -> bytes:
    return (json.dumps(data, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _meshes(directory: Path, roles: tuple[str, ...], expected: dict[str, str]) -> dict[str, bytes]:
    """Only open known filenames. Hash, evaluate and publish the same bounded bytes."""
    files = {}
    for role in roles:
        name = f"{role}.stl"
        path = directory / name
        _plain(path)
        with path.open("rb") as stream:
            data = stream.read(MAX_PROJECT_FILE_BYTES + 1)
        if len(data) > MAX_PROJECT_FILE_BYTES or _digest(data) != expected[name]:
            raise ValueError(f"{name} changed or exceeds the project size limit. Use an intact copy.")
        files[name] = data
    return files


@contextmanager
def _source(root: Path) -> Iterator[tuple[dict[str, Any], dict[str, bytes]]]:
    """Check the design binding without resuming, inspecting or promoting any jobs."""
    design = root / "design"
    _plain(root / "project.json")
    _plain(design, directory=True)
    _plain(design / "design.json")
    record = _hashes(root, ("project.json",))
    state, model, report = _validated_design(root)
    names = _files(model)
    for name in names:
        _plain(design / name)
    kind = "folio" if isinstance(model, Folio) else "box"
    roles = _ROLES[kind]
    parts = _read(design / "submission.json")["parts"]
    expected = [(f"{role}.stl", "base" if role == "body" else role) for role in roles]
    if [(part["file"], part["role"]) for part in parts] != expected:
        raise ValueError("Expected the original project part names and roles.")
    failed = not report["passed"]
    if kind == "folio":
        checks = _read(design / "parts.json")
        failed |= any(checks[role]["passed"] is not True for role in roles)
    hashes = state["design"]
    source = {"kind": kind, "design_sha256": hashes["design.json"], "recorded_check_failed": failed}
    yield source, _meshes(design, roles, hashes)
    _verify(root, ("project.json",), record)
    _verify(design, names, hashes)


def _decide(filename: str, data: bytes, bed: BuildVolume, mode: Mode, saved: dict[str, Any] | None) -> dict[str, Any]:
    mesh = load_print_stl(data)
    fixed = bed.place(mesh, mode="fixed")
    result = fixed if mode == "fixed" else bed.place(mesh, mode=mode)
    t = result.transform
    part = {
        "file": filename, "source": f"design/{filename}", "sha256": _digest(data),
        "print_orientation": "as-exported", "extents_mm": mesh.extents.tolist(),
        "as_supplied": fixed.status, "as_supplied_reason": fixed.reason,
        "status": result.status, "reason": result.reason,
        "transform": None if t is None else {"yaw_deg": t.yaw_deg, "translation_mm": list(t.translation_mm)},
    }
    # Compare the complete decision before using any values from the record.
    # JSON equality here distinguishes true, 1 and 1.0.
    if saved is not None:
        if _encode(part) != _encode(saved):
            raise ValueError(f"{filename} placement changed. Create a new decision in a separate folder.")
        part = saved
    if part["status"] == "fits":
        pose = part["transform"]
        transform = Transform(pose["yaw_deg"], tuple(pose["translation_mm"]))
        mesh.vertices = transform.apply(mesh.vertices)
        if bed.place(mesh, mode="fixed").status != "fits":
            raise ValueError(f"Cannot confirm {filename} by fixed replay. Do not use this placement.")
    return part


def _report(source: dict[str, Any], files: dict[str, bytes], bed: BuildVolume, name: str | None, mode: Mode,
            saved: dict[str, Any] | None = None) -> dict[str, Any]:
    parts = {}
    for role in _ROLES[source["kind"]]:
        filename = f"{role}.stl"
        previous = saved["parts"][role] if saved is not None else None
        parts[role] = _decide(filename, files[filename], bed, mode, previous)
    states = {part["status"] for part in parts.values()}
    status = next(value for value in ("impossible", "inconclusive", "fits") if value in states)
    report = {
        "schema": "printlint.placement", "version": 1, "solver_revision": SOLVER_REVISION,
        "source": source, "volume": {"name": name, "resolved_json": bed.to_json(), "sha256": bed.sha256},
        "mode": mode, "parts": parts, "status": status, "scope": "individual-part geometry",
        "compatibility": "not assessed", "machine_qualification": "not assessed",
        "next": next_step(status, mode, source["recorded_check_failed"]),
    }
    return {**report, "record_sha256": _digest(_encode(report))}


def _artifacts(report: dict[str, Any]) -> dict[str, bytes]:
    return {_RECORD: _encode(report), _VIEW: describe(report).encode()}


def _resume(folder: Path, root: Path | None) -> dict[str, Any]:
    _plain(folder / _RECORD)
    saved = _read(folder / _RECORD)
    if (saved.get("schema") != "printlint.placement" or type(saved.get("version")) is not int
            or saved["version"] != 1 or saved.get("solver_revision") != SOLVER_REVISION):
        raise ValueError("Unknown placement format or solver revision. Create a fresh decision in a new folder.")
    volume = saved["volume"]
    bed, name = BuildVolume(volume["resolved_json"]), volume["name"]
    if (bed.to_json() != volume["resolved_json"] or bed.sha256 != volume["sha256"]
            or (name is not None and named_volume(name) != bed)):
        raise ValueError("Saved volume or digest changed. Create a separate decision for a different bed.")
    source = saved["source"]
    if (set(source) != {"kind", "design_sha256", "recorded_check_failed"} or type(source["recorded_check_failed"]) is not bool
            or not re.fullmatch("[a-f0-9]{64}", source["design_sha256"])):
        raise ValueError("Invalid placement source.")
    roles = _ROLES[source["kind"]]
    expected = {f"{role}.stl": saved["parts"][role]["sha256"] for role in roles}
    names = (*expected, _RECORD, _VIEW)
    if {path.name for path in islice(folder.iterdir(), len(names) + 1)} != set(names):
        raise ValueError("Expected only the two original STLs, placement.json and README.txt.")
    _plain(folder / _VIEW)
    files = _meshes(folder, roles, expected)
    if root is not None:
        with _source(root) as original:
            if original != (source, files):
                raise ValueError("Different source project. Create a new placement for this revision.")
    report = _report(source, files, bed, name, saved["mode"], saved)
    artifacts = _artifacts(report)
    if _hashes(folder, names) != {**expected, **{key: _digest(value) for key, value in artifacts.items()}}:
        raise ValueError("Placement record, meshes or summary changed. Use an intact copy or make a new decision.")
    return report


def placement(
    directory: str | Path, *, source: str | Path | None = None, volume: str | None = None,
    definition: str | bytes | None = None, mode: Mode | None = None, verify: bool = False,
) -> dict[str, Any]:
    """Create a separate record or verify a moved one, optionally against a source project.

    For creation choose one named volume or bounded UTF-8 JSON definition. On
    verification the volume and mode must come exclusively from the record.
    """
    paths = (directory,) if source is None else (directory, source)
    if type(verify) is not bool or any(not isinstance(p, (str, Path)) or not str(p).strip() for p in paths):
        raise ValueError("Provide directory paths and a boolean verify option.")
    try:
        folder = Path(directory)
        root = _directory(Path(source)) if source is not None else None
        if verify:
            if volume is not None or definition is not None or mode is not None:
                raise ValueError("Use a new folder to change the saved volume or mode.")
            return _resume(_directory(folder), root)
        if root is None:
            raise ValueError("Provide the existing project as the source.")
        if volume is not None and definition is None:
            bed = named_volume(volume)
        elif definition is not None and volume is None:
            bed = BuildVolume(definition)
        else:
            raise ValueError("Provide exactly one named volume or custom definition.")
        parent = _directory(folder.parent)
        if not folder.name or folder.name == ".." or any(
            (path / "project.json").exists() or (path / _RECORD).exists() for path in (parent, *parent.parents)
        ):
            raise ValueError("Choose a new directory outside existing projects and placement records.")
        folder = parent / folder.name
        if folder.exists() or folder.is_symlink():
            raise FileExistsError("Use a new placement directory. Existing evidence will not be replaced.")
        with _source(root) as (info, files):
            report = _report(info, files, bed, volume, mode if mode is not None else "yaw")
        _publish(folder, {**files, **_artifacts(report)})
        return report
    except (KeyError, TypeError, AttributeError, IndexError, OverflowError, RecursionError, ZeroDivisionError) as error:
        raise ValueError("Invalid project or placement record. Use an intact copy.") from error
