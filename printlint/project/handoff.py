"""Read-only Folio project validation and portable pairs for manual slicing."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import stat
from contextlib import suppress
from itertools import islice
from pathlib import Path
from typing import Any

from ..design import folio
from ..design.folio_fit import GAUGES
from ..geometry import load_mesh_strict
from . import FOLIO_FILES, MAX_PROJECT_FILE_BYTES, _hashes, _read, _summary, _validated_design, _verify

ROLES = ("tray", "lid")
MANIFEST = "manifest.json"


def _plain(path: Path, *, directory: bool = False) -> None:
    info = path.lstat()
    linked = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if linked or not valid:
        raise ValueError(f"Expected an unlinked {'directory' if directory else 'file'}: {path.name}")


def _directory(path: Path) -> Path:
    for parent in reversed(path.absolute().parents):
        _plain(parent, directory=True)
    _plain(path, directory=True)
    return path.resolve(strict=True)


def _strict(report: dict[str, Any], roles: tuple[str, ...]) -> None:
    metrics = report["metrics"]
    profile = metrics["profile"]
    findings = report["findings"]
    if not (
        report["passed"] is True and type(report["warnings"]) is int and report["warnings"] == 0
        and report["checks"] and all(value is True for value in report["checks"].values())
        and isinstance(findings, list) and all(item["ok"] is True for item in findings)
        and {item["rule"] for item in findings if item["severity"] == "error"} == set(report["checks"])
        and metrics["mode"] == "cad" and profile["printer"] == "p1s" and profile["material"] == "petg"
        and [part["file"] for part in metrics["parts"]] == [f"{role}.stl" for role in roles]
    ):
        raise ValueError(f"Expected strict P1S/PETG checks for {' and '.join(roles)}.")


def _source(root: Path) -> dict[str, Any]:
    design = root / "design"
    _plain(design, directory=True)
    _plain(root / "project.json")
    for name in ("index.html", ".assembly.lock"):
        if (root / name).exists() or (root / name).is_symlink():
            _plain(root / name)
    record = _hashes(root, ("project.json",))
    state, model, report = _validated_design(root)
    if not isinstance(model, folio.Folio) or set(state) != {"format", "design", "jobs"} or state["jobs"] is not None:
        raise ValueError("Expected a Folio vendor-handoff project without jobs.")
    for name in FOLIO_FILES:
        _plain(design / name)
    summary = _summary(root, state, model, report, {}, None, None)
    if summary["status"] != "vendor-handoff" or not summary["geometry_strict"]:
        raise ValueError("Folio and both parts must pass strict checks before handoff.")
    if (design / "brief.toml").read_text(encoding="utf-8") != folio.BRIEF or _read(design / "submission.json") != folio.submission():
        raise ValueError("Expected the Folio brief, tray and lid assembly.")
    fit = summary["loaded_fit"]
    if set(fit["items"]) != {gauge.name for gauge in GAUGES} or not fit["slide"]["travel_mm"] > 0:
        raise ValueError("Invalid Folio fit evidence.")
    _strict(report, ROLES)
    inspection = _read(design / "inspect.json")
    if inspection["kind"] != "mesh" or inspection["profile"] != report["metrics"]["profile"]:
        raise ValueError("Inspection does not match the Folio profile.")
    checks = _read(design / "parts.json")
    if set(checks) != set(ROLES):
        raise ValueError("Expected exactly the tray and lid checks.")
    for role, measured in zip(ROLES, report["metrics"]["parts"], strict=True):
        _strict(checks[role], (role,))
        mesh = load_mesh_strict(design / f"{role}.stl")
        if (checks[role]["metrics"]["parts"] != [measured] or measured["triangles"] != len(mesh.faces)
                or not abs(measured["volume_mm3"] - abs(float(mesh.volume))) <= 0.050001):
            raise ValueError(f"The {role} does not match its Folio checks.")
    return {"format": state["format"], "status": summary["status"], "design": model.to_dict(),
            "project_sha256": record["project.json"], "design_sha256": state["design"]}


def _publish(directory: Path, files: dict[str, bytes]) -> None:
    directory.mkdir(mode=0o700)
    written = []
    try:
        for name, data in files.items():
            path = directory / name
            with path.open("xb") as stream:
                written.append(path)
                stream.write(data)
    except OSError:
        for path in written:
            with suppress(OSError):
                path.unlink()
        with suppress(OSError):
            directory.rmdir()
        raise


def handoff(target: str, directory: str, *, verify: bool = False) -> dict[str, Any]:
    """Prepare a new pair, or compare a relocated pair to the original project."""
    if type(verify) is not bool or not all(isinstance(value, str) and value.strip() for value in (target, directory)):
        raise ValueError("Provide project and handoff directories and a boolean verify option.")
    root = _directory(Path(target))
    folder = Path(directory)
    parent = _directory(folder.parent)
    if not folder.name or folder.name == ".." or any(root.samefile(path) for path in (parent, *parent.parents)):
        raise ValueError("Choose an independent handoff directory outside the project.")
    folder = parent / folder.name
    try:
        project = _source(root)
    except (KeyError, TypeError, IndexError, AttributeError, OverflowError, RecursionError) as error:
        raise ValueError("Invalid Folio project evidence. Use an intact project.") from error
    if verify:
        _plain(folder, directory=True)
        _plain(folder / MANIFEST)
        saved = _read(folder / MANIFEST)
        pair_id = saved.get("pair_id")
        if not isinstance(pair_id, str) or not re.fullmatch("[0-9a-f]{32}", pair_id):
            raise ValueError("Invalid Folio pair ID.")
    else:
        pair_id = secrets.token_hex(16)
    hashes = project["design_sha256"]
    parts = {role: {"file": f"folio-{pair_id}-{role}.stl", "sha256": hashes[f"{role}.stl"]} for role in ROLES}
    manifest = {"schema": "printlint.folio-handoff", "version": 1, "pair_id": pair_id, "project": project, "parts": parts}
    encoded = (json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()
    if verify:
        names = {part["file"]: part["sha256"] for part in parts.values()}
        if {path.name for path in islice(folder.iterdir(), len(names) + 2)} != {*names, MANIFEST}:
            raise ValueError("Expected only the manifest and both named files from the same pair.")
        for name in names:
            _plain(folder / name)
        if _hashes(folder, (*names, MANIFEST)) != {**names, MANIFEST: hashlib.sha256(encoded).hexdigest()}:
            raise ValueError("Pair or manifest does not match this revision. Prepare a fresh handoff.")
    else:
        files = {}
        for role, part in parts.items():
            with (root / "design" / f"{role}.stl").open("rb") as stream:
                data = stream.read(MAX_PROJECT_FILE_BYTES + 1)
            if hashlib.sha256(data).hexdigest() != part["sha256"]:
                raise ValueError(f"The {role} changed during export.")
            files[part["file"]] = data
        files[MANIFEST] = encoded
    _verify(root, ("project.json",), {"project.json": project["project_sha256"]})
    _verify(root / "design", FOLIO_FILES, hashes)
    if not verify:
        _publish(folder, files)
    instructions = (f"Import {parts['tray']['file']} and {parts['lid']['file']} separately in Bambu Studio. "
                    "Keep the object names and both parts flat, supports off. Verify P1S, nozzle, plate and PETG; "
                    "inspect both previews before printing manually. "
                    "The label helps prevent mixups but cannot prove origin. No jobs checked or sent.")
    return {"action": "verified" if verify else "prepared", "manifest": manifest, "next": instructions}
