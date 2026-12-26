"""Persistent local export, separate from optional slicer estimates."""

import hashlib
import json
import math
import re
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

import trimesh

from ..check import Report
from ..gcode import check_gcode
from ..geometry import MAX_MESH_BYTES, MAX_MESH_FACES, load_mesh_strict, trimesh_to_manifold
from ..profiles import resolve_profile
from ..render import render
from . import _prusa
from ._evidence import verify_model, verify_output, verify_targets
from ._prusa import SliceError, require

__all__ = ["SliceError", "export_stl"]


def _digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _prepare_model(source: Path, work: Path) -> tuple[Path, trimesh.Trimesh]:
    if source.suffix.lower() != ".stl" or not source.is_file():
        raise SliceError("Provide one local geometry-only STL, not a project or settings file")
    with source.open("rb") as stream:
        data = stream.read(MAX_MESH_BYTES + 1)
    if not data or len(data) > MAX_MESH_BYTES:
        raise SliceError("Empty STL or mesh byte cap exceeded")
    faces = int.from_bytes(data[80:84], "little")
    if len(data) != 84 + 50 * faces:
        if not re.match(rb"\s*solid\b", data, re.I):
            raise SliceError("Expected binary or ASCII STL geometry")
        faces = sum(1 for _ in re.finditer(rb"\bfacet\b", data, re.I))
    if faces > MAX_MESH_FACES:
        raise SliceError("STL face cap exceeded")
    snapshot = work / "source.stl"
    snapshot.write_bytes(data)
    mesh = load_mesh_strict(snapshot)
    if abs(mesh.bounds[0, 2]) > 1e-5:
        raise SliceError("STL must be grounded at Z=0")
    if any(size > limit for size, limit in zip(mesh.extents, (250, 210, 220), strict=True)):
        raise SliceError("STL does not fit the MK4 build volume in the supplied orientation")
    manifold, valid, reason = trimesh_to_manifold(mesh)
    if not valid or manifold is None:
        raise SliceError(f"Invalid STL: {reason}")
    if not mesh.is_volume or mesh.body_count != 1:
        raise SliceError("Expected one closed solid STL")
    model = work / f"{hashlib.sha256(data).hexdigest()}.stl"
    mesh.export(model, file_type="stl")
    return model, mesh


def _publish(work: Path, destination: Path, names: list[str]) -> None:
    destination.mkdir(mode=0o700)
    published: list[Path] = []
    try:
        for name in names:
            target = destination / name
            target.hardlink_to(work / name)
            published.append(target)
    except OSError:
        for target in published:
            with suppress(OSError):
                target.unlink()
        with suppress(OSError):
            destination.rmdir()
        raise


def export_stl(
    source: str | Path,
    destination: str | Path,
    *,
    printer: str,
    machine: str,
    process: str,
    filament: str,
    timeout_s: float = 120,
) -> dict[str, Any]:
    """Create a new job directory and return its manifest, or raise SliceError.

    Only ``verified`` passed strict readback. Neither status asserts physical readiness.
    """
    return _export_stl(source, destination, printer=printer, machine=machine, process=process, filament=filament,
                       timeout_s=timeout_s, fitted_box=False)


def _export_stl(
    source: str | Path,
    destination: str | Path,
    *,
    printer: str,
    machine: str,
    process: str,
    filament: str,
    fitted_box: bool,
    timeout_s: float = 120,
) -> dict[str, Any]:
    try:
        output = Path(destination).absolute()
        if output.exists() or output.is_symlink():
            raise SliceError(f"Destination already exists: {output}")
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise SliceError("Timeout must be positive and finite")
        preset = _prusa.resolve_preset(printer, machine, process, filament)
        with tempfile.TemporaryDirectory(dir=output.parent, prefix=".printlint-") as temp:
            work = Path(temp)
            model, mesh = _prepare_model(Path(source), work)
            (work / "preset.ini").write_bytes(preset)
            version = _prusa.run_slicer(work, model, timeout_s)
            gcode = work / "job.gcode"
            try:
                evidence = verify_output(gcode, model, tray=load_mesh_strict(model) if fitted_box else None)
            except SliceError as exc:
                raise SliceError(f"{Path(source).name}: {exc}") from exc
            profile = resolve_profile(printer, "pla", nozzle_mm=0.4, layer_height_mm=0.2)
            findings, analysis = check_gcode(gcode, profile, explicit_printer=True, explicit_nozzle=True)
            metrics = analysis.to_metrics()
            report = Report(findings, metrics={"profile": profile.to_dict(), "mode": "cad", "gcode": metrics})
            if not report.passed:
                errors = "; ".join(f"{item.rule}: {item.message}" for item in report.errors if not item.ok)
                raise SliceError(f"G-code readback failed: {errors}")
            evidence["first_model_targets"] = verify_targets(analysis, evidence["settings"])
            evidence["geometry"] = verify_model(analysis, mesh)
            require("readback printer", metrics["printer_model"], "MK4")
            require("readback nozzle", metrics["nozzle_diameter_mm"], 0.4)
            require("readback layer height", metrics["layer_height_mm"], 0.2)
            require("readback material", [item["type"] for item in metrics["filaments"]], ["PLA"])
            readback = report.to_dict() | {"passed_strict": report.passed_strict}
            (work / "readback.json").write_text(json.dumps(readback, indent=2, allow_nan=False) + "\n", encoding="utf-8")
            render(gcode, work / "preview.png", findings=report.findings)
            files = ["preset.ini", "readback.json", "preview.png", "job.gcode"]
            manifest = {
                "status": "verified" if report.passed_strict else "review-required",
                "printer": printer, "material": "pla", "nozzle_mm": 0.4,
                "engine": {"name": "PrusaSlicer", "version": _prusa.VERSION, "build": version, "sha256": _digest(_prusa.ENGINE)},
                "preset": {
                    "machine": machine, "process": process, "filament": filament,
                    "bundle": _prusa.BUNDLE.name, "version": _prusa.BUNDLE_VERSION, "sha256": _prusa.BUNDLE_SHA256,
                },
                "input_sha256": model.stem,
                "sliced_stl_sha256": _digest(model),
                "evidence": evidence,
                "estimates": {key: metrics.get(key) for key in ("filament_g", "print_time_s")},
                "artifacts": {name: _digest(work / name) for name in files},
            }
            (work / "manifest.json").write_text(json.dumps(manifest, indent=2, allow_nan=False) + "\n", encoding="utf-8")
            _publish(work, output, [*files, "manifest.json"])
            return manifest
    except SliceError:
        raise
    except Exception as exc:
        raise SliceError(f"Export failed: {exc}") from exc
