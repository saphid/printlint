"""One local box project, from a dimensioned request to an operator's fit record."""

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

from ..assembly import BuildSheet, ChangedInputs, Fit, _locked, _replace, build_sheet
from ..design import Box, generate, load_design, parse_request
from ..gcode import MAX_GCODE_TOTAL_BYTES
from ..slice import _prusa, export_stl
from ._page import PAGE_START, next_step, page

PRESET = "mk4-quality-pla"
SELECTION = {"machine": _prusa.MACHINE, "process": _prusa.PROCESS, "filament": _prusa.FILAMENT}
DESCRIPTION = f"{_prusa.MACHINE} (non-IS) / {_prusa.PROCESS} / {_prusa.FILAMENT}"
PARTS = ("body", "lid")
DESIGN_FILES = ("design.json", "brief.toml", "submission.json", "body.stl", "lid.stl", "check.json", "inspect.json", "preview.png", "assembly.md")
JOB_FILES = ("manifest.json", "preset.ini", "job.gcode", "readback.json", "preview.png")
RECOVERY = ("Cannot confirm this assembly record belongs to the prepared jobs. Keep the original folder. "
            "From inside it, run `printlint project ../recovered --from .` with a new sibling name. "
            "In MCP, use this project as source and a new sibling as target.")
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
        limit = MAX_GCODE_TOTAL_BYTES if name.endswith(".gcode") else 16 * 1024 * 1024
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


def _create(root: Path, box: Box) -> None:
    if root.exists() or root.is_symlink():
        raise FileExistsError(f"{root} already exists. Choose a new project directory.")
    root.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root.parent) as temporary:
        stage = Path(temporary) / "project"
        stage.mkdir(mode=0o700)
        generate(box, stage / "design")
        _save(stage, {"format": "printlint-project-1", "design": _hashes(stage / "design", DESIGN_FILES), "jobs": None})
        stage.rename(root)


def _require_evidence(job: dict[str, Any], report: dict[str, Any]) -> None:
    evidence = job.get("evidence")
    if not isinstance(evidence, dict) or "first_model_targets" not in evidence:
        raise ChangedInputs("Missing first model heater evidence. Prepare a new revision with the current exporter.")
    metrics = report["metrics"]["gcode"]
    targets = {"nozzle_c": metrics["nozzle_temp_c"], "bed_c": metrics["bed_temp_c"]}
    if evidence["first_model_targets"] != targets or not all(
        type(value) in (int, float) and 0 < value and math.isfinite(value) for value in targets.values()
    ):
        raise ChangedInputs("Mismatched first model heater targets. Prepare a new revision.")
    geometry = evidence.get("geometry")
    if not isinstance(geometry, dict):
        raise ChangedInputs("Missing model geometry. Prepare a new revision.")
    angle = geometry.get("footprint_angle_deg")
    if not isinstance(angle, (int, float)) or isinstance(angle, bool) or not -45 <= angle <= 45:
        raise ChangedInputs("Missing or invalid footprint angle. Prepare a new revision.")
    for key, size in (("input_extents_mm", 3), ("model_span_and_top_mm", 3), ("input_uv_mm", 2), ("model_uv_mm", 2)):
        values = geometry.get(key)
        if not isinstance(values, list) or len(values) != size or not all(
            type(value) in (float, int) and 0 < value and math.isfinite(value) for value in values
        ):
            raise ChangedInputs(f"Missing or invalid model geometry ({key}). Prepare a new revision.")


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
            manifest = export_stl(design / source, stage / part, printer=box.printer, machine=_prusa.MACHINE,
                                  process=_prusa.PROCESS, filament=_prusa.FILAMENT)
            _require_evidence(manifest, _read(stage / part / "readback.json"))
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
        _verify(directory, JOB_FILES, state["hashes"][part])
        job = _read(directory / "manifest.json")
        report = _read(directory / "readback.json")
        _require_evidence(job, report)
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


def _summary(root: Path, state: dict[str, Any], box: Box, report: dict[str, Any], jobs: dict[str, Any],
             counts: tuple[str, int, int] | None, fit: Fit | None) -> dict[str, Any]:
    checked = bool(jobs) and all(job["strict"] for job in jobs.values())
    status = "design-only" if box.printer == "mk4" else "vendor-handoff"
    if not report["passed"]:
        status = "design-failed"
    elif jobs:
        status = "checked" if checked else "review-required"
    if (counts is not None or fit is not None) and status != "checked":
        raise ValueError("Record confirmations only after both jobs pass strict readback.")
    operator: dict[str, Any] = {"printed": False, "fit": "pending", "counts": {part: [0, 0] for part in PARTS}}
    if jobs:
        action = None if counts is None else (f"{counts[0]}.stl", counts[1], counts[2])
        sheet = _project_sheet(root / "design", root / state["jobs"], state, checked=checked, counts=action, fit=fit)
        operator = {"printed": sheet.printed, "fit": sheet.fit, "counts": {part: list(sheet.counts[f"{part}.stl"]) for part in PARTS},
                    "sheet": f"{state['jobs']}/assembly/sheet.html"}
    estimates = {}
    for key in ("filament_g", "print_time_s"):
        values = [job["manifest"]["estimates"][key] for job in jobs.values()]
        estimates[key] = round(sum(values), 2) if values and None not in values else None
    length, width, height = box.inside_mm
    skirt = 4 * box.wall_mm + 2 * box.clearance_mm
    outside = [length + skirt, width + skirt, height + 2 * box.wall_mm]
    return {
        "page": str(root / "index.html"), "status": status, "design": box.to_dict(), "outside_mm": outside,
        "geometry_strict": report["passed"], "lateral_gap_mm": report["metrics"]["lateral_gap_mm"],
        "checks": [item for item in report["findings"] if not item["ok"] or item["rule"] in ("cavity", "clearance", "sweep_clearance")],
        "parts": [{"file": f"design/{part}.stl", "quantity": 1} for part in PARTS],
        "available_alias": PRESET if box.printer == "mk4" else None, "available_preset": DESCRIPTION if box.printer == "mk4" else None,
        "preset": state.get("preset"), "jobs": jobs, "estimates": estimates, "operator": operator,
    }


def project(
    target: str, *, request: str | None = None, source: str | None = None, printer: str | None = None,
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
    if request is not None and source is not None:
        raise ValueError("Choose a project directory and either a request or --from, not both.")
    if preset is not None and preset != PRESET:
        raise ValueError(f"Unknown preset. Only {PRESET} is qualified. Use a vendor slicer for other machines.")
    if counts is not None and (not isinstance(counts, (list, tuple)) or len(counts) != 3 or counts[0] not in PARTS):
        raise ValueError("Expected body or lid, usable total and failed total.")
    creating = request is not None or source is not None
    if sum((counts is not None, fit is not None, creating or preset is not None)) > 1:
        raise ValueError("Record one observation at a time, separately from creating or slicing.")
    edits = {key: value for key, value in (("wall_mm", wall), ("clearance_mm", clearance), ("engagement_mm", engagement)) if value is not None}
    dimensions = (length, width, height)
    if request is not None:
        if any(value is not None for value in dimensions):
            raise ValueError("Give dimensions once in the request. Use --from for edits.")
        box = parse_request(request, printer=printer if printer is not None else ("mk4" if preset else "generic"), **edits)
    elif source is not None:
        original = Path(source).resolve()
        if root.resolve().is_relative_to(original):
            raise ValueError("Choose a new destination outside the original project.")
        old = load_design(original / "design/design.json")
        inside = (old.inside_mm[0] if length is None else length, old.inside_mm[1] if width is None else width,
                  old.inside_mm[2] if height is None else height)
        box = replace(old, inside_mm=inside, printer=old.printer if printer is None else printer, **edits)
    elif printer is not None or edits or any(value is not None for value in dimensions):
        raise ValueError("Use --from with a new destination to change the design or printer.")
    if creating:
        _create(root, box)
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
            state = _read(root / "project.json")
            if state.get("format") != "printlint-project-1":
                raise ValueError("Unknown project format")
            design = root / "design"
            _verify(design, DESIGN_FILES, state["design"])
            box = load_design(design / "design.json")
            report = _read(design / "check.json")
            if type(report["passed"]) is not bool:
                raise ChangedInputs("Invalid design check result. Prepare a new revision.")
            jobs = _jobs(root, state)
            if jobs and (not report["passed"] or box.printer != "mk4"):
                raise ChangedInputs("Jobs do not match a passing MK4 design. Prepare a new revision.")
            validating = False
            if preset and report["passed"] and not jobs:
                unsliced = _summary(root, state, box, report, {}, None, None)
                unsliced["next"] = next_step(unsliced)
                _replace(snapshot, page(root, unsliced))
                if box.printer != "mk4":
                    raise ValueError(f"{box.printer} cannot use {PRESET}. Open the two STLs in your vendor slicer.")
                _slice(root, state, box)
                jobs = _jobs(root, state)
            result = _summary(root, state, box, report, jobs, counts, fit)
            result["next"] = next_step(result)
            _replace(snapshot, STOP_PAGE)
            html = page(root, result)
            _verify(design, DESIGN_FILES, state["design"])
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
