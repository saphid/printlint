"""Create, revise and resume local design projects and qualified builds."""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from trimesh.exchange.stl import export_stl as encode_stl

from ..assembly import BuildSheet, ChangedInputs, Fit, _locked, _replace, build_sheet
from ..design import Box, generate, load_design, parse_request
from ..design.folio import Folio, is_folio_request
from ..gcode import MAX_GCODE_TOTAL_BYTES
from ..geometry import load_mesh_strict
from ..slice import _export_stl, _prusa
from ..slice._evidence import verify_output
from ._page import PAGE_START, next_step, page

PRESET = "mk4-quality-pla"
SELECTION = {"machine": _prusa.MACHINE, "process": _prusa.PROCESS, "filament": _prusa.FILAMENT}
DESCRIPTION = f"{_prusa.MACHINE} (non-IS) / {_prusa.PROCESS} / {_prusa.FILAMENT}"
PARTS = ("body", "lid")
MAX_PROJECT_FILE_BYTES = 16 * 1024 * 1024
COMMON_FILES = ("design.json", "brief.toml", "submission.json", "lid.stl", "check.json", "inspect.json", "preview.png", "assembly.md")
DESIGN_FILES = (*COMMON_FILES, "body.stl")
FOLIO_FILES = (*COMMON_FILES, "tray.stl", "parts.json", "fit.json", "loading.png")
JOB_FILES = ("manifest.json", "preset.ini", "job.gcode", "readback.json", "preview.png")
_SIBLING = ("Keep the original folder. From inside it, run `printlint project ../recovered --from .` with a new sibling name. "
            "In MCP, use this project as source and a new sibling as target.")
RECOVERY = "Cannot confirm this assembly record belongs to the prepared jobs. " + _SIBLING
STOP_PAGE = (PAGE_START + '<title>Check required</title></head><body><h1>Stop. Project not confirmed.</h1>'
             'Run printlint project . in this directory and resolve any errors before use.</body></html>')


def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return fields


def _read(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Missing or linked {path.name}. Use an intact project or create a revision.")
    with path.open("rb") as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError(f"Oversized {path.name}")
    try:
        data = json.loads(raw, object_pairs_hook=unique_fields)
    except RecursionError as error:
        raise ValueError(f"Invalid {path.name}") from error
    if not isinstance(data, dict):
        raise ValueError(f"Expected an object in {path.name}")
    return data


def _hashes(directory: Path, names: tuple[str, ...]) -> dict[str, str]:
    result = {}
    for name in names:
        path = directory / name
        limit = MAX_GCODE_TOTAL_BYTES if name.endswith(".gcode") else MAX_PROJECT_FILE_BYTES
        if directory.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            raise ChangedInputs(f"Missing, linked or oversized {name}. Do not use old files; make a revision.")
        with path.open("rb") as stream:
            result[name] = hashlib.file_digest(stream, "sha256").hexdigest()
    return result


def _verify(directory: Path, names: tuple[str, ...], expected: object) -> None:
    actual = _hashes(directory, names)
    if actual != expected:
        changed = [name for name in names if not isinstance(expected, dict) or expected.get(name) != actual[name]]
        raise ChangedInputs(f"Stale project: {', '.join(changed) or 'file list'} changed. Do not print. Use --from with a new destination.")


def _save(root: Path, state: dict[str, Any]) -> None:
    _replace(root / "project.json", json.dumps(state, indent=2) + "\n")


def _owned_page(path: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as stream:
        return stream.read(len(PAGE_START)) == PAGE_START.encode()


def _load(path: Path) -> Box | Folio:
    data = _read(path)
    return Folio.from_dict(data) if data.get("schema") == "printlint.folio" else load_design(path)


def _files(model: Box | Folio) -> tuple[str, ...]:
    return FOLIO_FILES if isinstance(model, Folio) else DESIGN_FILES


def _validated_design(root: Path) -> tuple[dict[str, Any], Box | Folio, dict[str, Any]]:
    state = _read(root / "project.json")
    if state.get("format") != "printlint-project-1":
        raise ValueError("Unknown project format")
    directory = root / "design"
    model = _load(directory / "design.json")
    _verify(directory, _files(model), state["design"])
    report = _read(directory / "check.json")
    if type(report["passed"]) is not bool:
        raise ChangedInputs("Invalid design check result. Prepare a new revision.")
    if state["jobs"] is not None and (not report["passed"] or model.printer != "mk4"):
        raise ChangedInputs("Jobs do not match a passing MK4 design. Prepare a new revision.")
    return state, model, report


def _create(root: Path, model: Box | Folio) -> None:
    if root.exists() or root.is_symlink():
        raise FileExistsError(f"{root} already exists. Choose a new project directory.")
    root.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root.parent) as temporary:
        stage = Path(temporary) / "project"
        stage.mkdir(mode=0o700)
        generate(model, stage / "design")
        _save(stage, {"format": "printlint-project-1", "design": _hashes(stage / "design", _files(model)), "jobs": None})
        stage.rename(root)


def _require_evidence(part: str, job: dict[str, Any], report: dict[str, Any]) -> None:
    evidence = job.get("evidence")
    if not isinstance(evidence, dict) or "first_model_targets" not in evidence:
        raise ChangedInputs(f"{part}: Missing first model heater evidence for layer 1. {_SIBLING}")
    metrics = report["metrics"]["gcode"]
    targets = {"nozzle_c": metrics.get("nozzle_temp_c"), "bed_c": metrics.get("bed_temp_c")}
    expected = {"nozzle_c": float(_prusa.IDENTITY["first_layer_temperature"]), "bed_c": float(_prusa.IDENTITY["first_layer_bed_temperature"])}
    if evidence["first_model_targets"] != targets or targets != expected:
        raise ChangedInputs(f"{part}: Mismatched first model heater targets for layer 1. {_SIBLING}")
    geometry = evidence.get("geometry")
    if not isinstance(geometry, dict):
        raise ChangedInputs(f"{part}: Missing model geometry. {_SIBLING}")
    angle = geometry.get("footprint_angle_deg")
    if not isinstance(angle, (int, float)) or isinstance(angle, bool) or not -45 <= angle <= 45:
        raise ChangedInputs(f"{part}: Missing or invalid footprint angle. {_SIBLING}")
    for key, size in (("input_extents_mm", 3), ("model_span_and_top_mm", 3), ("input_uv_mm", 2), ("model_uv_mm", 2)):
        values = geometry.get(key)
        if not isinstance(values, list) or len(values) != size or not all(
            type(value) in (float, int) and 0 < value and math.isfinite(value) for value in values
        ):
            raise ChangedInputs(f"{part}: Missing or invalid model geometry ({key}). {_SIBLING}")


def _project_sheet(design: Path, pair: Path, state: dict[str, Any], *, initialize: bool = False,
                   checked: bool = False, counts: tuple[str, int, int] | None = None, fit: Fit | None = None) -> BuildSheet:
    """Validate the build envelope before passing its observations to standalone assembly."""
    build_id = state.get("build_id")
    if not isinstance(build_id, str) or not re.fullmatch("[0-9a-f]{32}", build_id):
        raise ValueError(RECOVERY)
    binding = {"build_id": build_id, "manifests": {part: state["hashes"][part]["manifest.json"] for part in PARTS}}
    work = pair / "assembly"
    record, output = work / "progress.json", work / "sheet.html"
    if work.is_symlink() or (not initialize and not work.is_dir()):
        raise ValueError(RECOVERY)
    with _locked(work), TemporaryDirectory(dir=work) as temporary:
        stage = Path(temporary)
        if record.is_symlink() or output.is_symlink() or (output.exists() and not output.is_file()):
            raise ValueError(RECOVERY)
        if not initialize:
            if not record.is_file():
                raise ValueError(RECOVERY)
            saved = _read(record)
            if saved.pop("prepared", None) != binding:
                raise ValueError(RECOVERY)
            if not checked and (saved.get("fit") != "pending" or saved.get("counts") != {f"{part}.stl": [0, 0] for part in PARTS}):
                raise ValueError(RECOVERY)
            _replace(stage / "progress.json", json.dumps(saved))
        try:
            sheet = build_sheet(design, stage, counts=counts, fit=fit)
        except ChangedInputs as error:
            raise ValueError(RECOVERY) from error
        _verify(design, DESIGN_FILES, state["design"])
        for part in PARTS:
            _verify(pair / part, JOB_FILES, state["hashes"][part])
        bound = _read(stage / "progress.json") | {"prepared": binding}
        _replace(record, json.dumps(bound, indent=2) + "\n")
        sheet.path.replace(output)
        return replace(sheet, path=output)


def _slice(root: Path, state: dict[str, Any], box: Box) -> None:
    design = root / "design"
    with TemporaryDirectory(dir=root, prefix=".slice-") as temporary:
        stage = Path(temporary)
        hashes = {}
        for part in PARTS:
            source = f"{part}.stl"
            manifest = _export_stl(design / source, stage / part, printer=box.printer, machine=_prusa.MACHINE,
                                   process=_prusa.PROCESS, filament=_prusa.FILAMENT, fitted_box=True)
            _require_evidence(part, manifest, _read(stage / part / "readback.json"))
            hashes[part] = _hashes(stage / part, JOB_FILES)
            if manifest["input_sha256"] != state["design"][source] or manifest["artifacts"] != {
                name: digest for name, digest in hashes[part].items() if name != "manifest.json"
            }:
                raise ChangedInputs(f"{part} changed during slicing. Do not print.")
        destination = root / f"jobs-{secrets.token_hex(6)}"
        state.update(jobs=destination.name, hashes=hashes, preset=PRESET, build_id=secrets.token_hex(16))
        _project_sheet(design, stage, state, initialize=True)
        stage.rename(destination)
        _save(root, state)


def _jobs(root: Path, state: dict[str, Any]) -> dict[str, Any]:
    folder = state["jobs"]
    if folder is None:
        return {}
    if not isinstance(folder, str) or not re.fullmatch(r"jobs-[a-f0-9]{12}", folder) or (root / folder).is_symlink():
        raise ValueError("Invalid job directory")
    if state["preset"] != PRESET:
        raise ChangedInputs("Preset changed. Create a new revision.")
    jobs = {}
    for part in PARTS:
        directory = root / folder / part
        try:
            _verify(directory, JOB_FILES, state["hashes"][part])
            job = _read(directory / "manifest.json")
            report = _read(directory / "readback.json")
        except (OSError, ValueError) as error:
            raise ChangedInputs(f"{part}: {error} {_SIBLING}") from error
        _require_evidence(part, job, report)
        if job["artifacts"] != {name: state["hashes"][part][name] for name in JOB_FILES if name != "manifest.json"}:
            raise ChangedInputs(f"{part} artifacts do not match their manifest. Prepare a new revision.")
        if job["input_sha256"] != state["design"][f"{part}.stl"] or not SELECTION.items() <= job["preset"].items():
            raise ChangedInputs(f"{part} does not match the design or selected preset")
        metrics = report["metrics"]["gcode"]
        failures = [item for item in report["findings"] if not item["ok"]]
        if report["passed"] is not True or job["status"] not in ("verified", "review-required"):
            raise ChangedInputs(f"{part}: failed or unknown job. Prepare a new revision.")
        if job["status"] == "verified" and (report["passed_strict"] is not True or failures):
            raise ChangedInputs(f"{part}: inconsistent job and readback. Prepare a new revision.")
        jobs[part] = {
            "directory": f"{folder}/{part}", "manifest": job, "strict": job["status"] == "verified", "failures": failures,
            **{key: metrics[key] for key in ("layer_count", "nozzle_temp_c", "bed_temp_c")},
        }
    return jobs


def _verify_saved_commands(root: Path, jobs: dict[str, Any]) -> None:
    """Older jobs can predate the all-moves check. A broken assembly record must not mask a bad job."""
    for part, job in jobs.items():
        manifest = job["manifest"]
        model = Path(manifest["input_sha256"] + ".stl")
        try:
            tray = load_mesh_strict(root / "design" / f"{part}.stl")
            prepared = manifest.get("sliced_stl_sha256")
            if prepared != manifest["input_sha256"] and prepared != hashlib.sha256(encode_stl(tray)).hexdigest():
                raise ValueError("Cannot confirm the prepared STL for the fitted-box wall check")
            verify_output(root / job["directory"] / "job.gcode", model, tray=tray)
        except (OSError, ValueError) as error:
            raise ChangedInputs(f"{part}: {error}. Do not print. {_SIBLING}") from error


def _summary(root: Path, state: dict[str, Any], model: Box | Folio, report: dict[str, Any], jobs: dict[str, Any],
             counts: tuple[str, int, int] | None, fit: Fit | None) -> dict[str, Any]:
    details: dict[str, Any]
    parts: list[dict[str, Any]] = []
    findings = list(report["findings"])
    passed = report["passed"]
    if isinstance(model, Folio):
        loaded = _read(root / "design/fit.json")
        checks = _read(root / "design/parts.json")
        for name in ("tray", "lid"):
            strict = checks[name]["passed"] is True
            passed = passed and strict
            findings.extend(checks[name]["findings"])
            parts.append({"file": f"design/{name}.stl", "quantity": 1, "strict": strict})
        details = {"outside_mm": loaded["closed_mm"], "loaded_fit": loaded, "mass_g": report["metrics"]["est_total_mass_g"]}
    else:
        length, width, height = model.inside_mm
        skirt = 4 * model.wall_mm + 2 * model.clearance_mm
        details = {"outside_mm": [length + skirt, width + skirt, height + 2 * model.wall_mm],
                   "lateral_gap_mm": report["metrics"]["lateral_gap_mm"]}
        parts = [{"file": f"design/{name}.stl", "quantity": 1} for name in PARTS]
    checked = bool(jobs) and all(job["strict"] for job in jobs.values())
    status = "design-only" if model.printer == "mk4" else "vendor-handoff"
    if not passed:
        status = "design-failed"
    elif jobs:
        status = "checked" if checked else "review-required"
    if (counts is not None or fit is not None) and status != "checked":
        raise ValueError("Record confirmations only after both jobs pass strict readback.")
    operator: dict[str, Any] = {"printed": False, "fit": "pending", "counts": {Path(part["file"]).stem: [0, 0] for part in parts}}
    if jobs:
        action = None if counts is None else (f"{counts[0]}.stl", counts[1], counts[2])
        sheet = _project_sheet(root / "design", root / state["jobs"], state, checked=checked, counts=action, fit=fit)
        operator = {"printed": sheet.printed, "fit": sheet.fit, "counts": {part: list(sheet.counts[f"{part}.stl"]) for part in PARTS},
                    "sheet": f"{state['jobs']}/assembly/sheet.html"}
    estimates = {}
    for key in ("filament_g", "print_time_s"):
        values = [job["manifest"]["estimates"][key] for job in jobs.values()]
        estimates[key] = round(sum(values), 2) if values and None not in values else None
    return {
        "page": str(root / "index.html"), "status": status, "design": model.to_dict(), "geometry_strict": passed, **details,
        "checks": [item for item in findings if not item["ok"] or item["rule"] in ("cavity", "clearance", "sweep_clearance")],
        "parts": parts,
        "available_alias": PRESET if model.printer == "mk4" else None, "available_preset": DESCRIPTION if model.printer == "mk4" else None,
        "preset": state.get("preset"), "jobs": jobs, "estimates": estimates, "operator": operator,
    }


def project(
    target: str, *, request: str | None = None, source: str | None = None, printer: str | None = None,
    design: str | None = None, sd_push: float | None = None, rail_gap: float | None = None,
    preset: str | None = None, length: float | None = None, width: float | None = None, height: float | None = None,
    wall: float | None = None, clearance: float | None = None, engagement: float | None = None,
    counts: tuple[str, int, int] | None = None, fit: Fit | None = None,
) -> dict[str, Any]:
    """Create, revise, prepare or resume a project. Never execute a project file."""
    if any(not isinstance(value, str) for value in (target, request, source, printer) if value is not None):
        raise ValueError("Project paths, request and printer must be text.")
    if not target or source == "":
        raise ValueError("Provide a project directory.")
    root = Path(target)
    if design is not None and design != "folio":
        raise ValueError("Use --design folio or describe a fitted box with inside dimensions.")
    if sum(value is not None for value in (request, source, design)) > 1:
        raise ValueError("Choose only one: a request, --design or --from.")
    if preset is not None and preset != PRESET:
        raise ValueError(f"Unknown preset. Only {PRESET} is qualified. Use a vendor slicer for other machines.")
    if counts is not None and (not isinstance(counts, (list, tuple)) or len(counts) != 3 or counts[0] not in PARTS):
        raise ValueError("Expected body or lid, usable total and failed total.")
    creating = request is not None or source is not None or design is not None
    if sum((counts is not None, fit is not None, creating or preset is not None)) > 1:
        raise ValueError("Record one observation at a time, separately from creating or slicing.")
    edits = {key: value for key, value in (("wall_mm", wall), ("clearance_mm", clearance), ("engagement_mm", engagement)) if value is not None}
    dimensions = (length, width, height)
    old = None
    if source is not None:
        original = Path(source).resolve()
        if root.resolve().is_relative_to(original):
            raise ValueError("Choose a new destination outside the original project.")
        old = _load(original / "design/design.json")
    if design == "folio" or isinstance(old, Folio) or (request is not None and is_folio_request(request)):
        if printer not in (None, "p1s") or preset is not None or edits or any(value is not None for value in dimensions):
            raise ValueError("Folio is P1S/PETG vendor handoff only. Use --sd-push and --rail-gap, not box dimensions or presets.")
        defaults = old if isinstance(old, Folio) else Folio()
        _create(root, Folio(defaults.sd_push_mm if sd_push is None else sd_push, defaults.rail_gap_mm if rail_gap is None else rail_gap))
    elif sd_push is not None or rail_gap is not None:
        raise ValueError("Use --design folio or --from an existing Folio with a new destination to edit push openings or rails.")
    elif request is not None:
        if any(value is not None for value in dimensions):
            raise ValueError("Give dimensions once in the request. Use --from for edits.")
        _create(root, parse_request(request, printer=printer if printer is not None else ("mk4" if preset else "generic"), **edits))
    elif isinstance(old, Box):
        inside = (old.inside_mm[0] if length is None else length, old.inside_mm[1] if width is None else width,
                  old.inside_mm[2] if height is None else height)
        _create(root, replace(old, inside_mm=inside, printer=old.printer if printer is None else printer, **edits))
    elif printer is not None or edits or any(value is not None for value in dimensions):
        raise ValueError("Use --from with a new destination to change the design or printer.")
    snapshot = root / "index.html"
    if not (root / "project.json").is_file():
        if _owned_page(snapshot):
            _replace(snapshot, STOP_PAGE)
        raise ValueError('Missing project record. To start: printlint project box "box with lid inside 80x50x25 mm" --printer mk4')
    with _locked(root):
        if snapshot.is_symlink() or (snapshot.exists() and not _owned_page(snapshot)):
            raise ValueError("Refusing to replace a linked or unrelated index.html")
        validating = True
        try:
            state, model, report = _validated_design(root)
            directory = root / "design"
            jobs = _jobs(root, state)
            _verify_saved_commands(root, jobs)
            validating = False
            if preset and report["passed"] and not jobs:
                unsliced = _summary(root, state, model, report, {}, None, None)
                unsliced["next"] = next_step(unsliced)
                _replace(snapshot, page(root, unsliced))
                if not isinstance(model, Box) or model.printer != "mk4":
                    raise ValueError(f"{model.printer} cannot use {PRESET}. Open the two STLs in your vendor slicer.")
                _slice(root, state, model)
                jobs = _jobs(root, state)
            result = _summary(root, state, model, report, jobs, counts, fit)
            result["next"] = next_step(result)
            _replace(snapshot, STOP_PAGE)
            html = page(root, result)
            _verify(directory, _files(model), state["design"])
            if jobs:
                _jobs(root, state)
            _replace(snapshot, html)
            return result
        except (OSError, ValueError) as error:
            if snapshot.exists() and (validating or isinstance(error, ChangedInputs)):
                _replace(snapshot, STOP_PAGE)
            raise
        except (KeyError, TypeError, IndexError, AttributeError, OverflowError) as error:
            if snapshot.exists():
                _replace(snapshot, STOP_PAGE)
            raise ValueError("Invalid project evidence. Recover an intact copy or create a revision.") from error
