"""Local fit trials for fitted-box projects. No printer connection or job state."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ..assembly import _locked, _replace
from ..calibration import FitReport, Origin, _guidance
from ..design import Box, generate, load_design
from ..profiles import MATERIAL_PROFILES, resolve_profile
from ..project import DESIGN_FILES, _hashes, _read, _verify, project

__all__ = ["Setup", "add", "apply", "create", "inspect", "recommend", "record", "relocate", "report"]

_STEPS = {"A": -2, "B": -1, "C": 0, "D": 1, "E": 2}
_BODY = "body-common.stl"
_RECORD = "trial.json"


@dataclass(frozen=True)
class Setup:
    """Operator-supplied identities, not evidence of machine qualification."""

    printer: str
    machine: str
    material: str
    nozzle_mm: float
    process: str
    material_base: str | None = None

    def __post_init__(self) -> None:
        for name in (self.printer, self.machine, self.material, self.process):
            if not isinstance(name, str) or not 0 < len(name) <= 160 or not name.isprintable() or name.strip() != name:
                raise ValueError("Provide exact, nonblank printer, machine, material and process names.")
        if self.printer == "generic":
            raise ValueError("Use a named printer profile, not a generic bed.")
        if type(self.nozzle_mm) not in (int, float) or not 0 < self.nozzle_mm <= 10:
            raise ValueError("Provide a positive nozzle diameter in mm.")
        if self.material_base is not None:
            if not isinstance(self.material_base, str) or self.material_base not in MATERIAL_PROFILES:
                raise ValueError("Choose a known material base.")
            if self.material.lower() in MATERIAL_PROFILES and self.material.lower() != self.material_base:
                raise ValueError("Material name and base disagree.")

    def to_dict(self) -> dict[str, Any]:
        fields = asdict(self)
        if self.material_base is None:
            del fields["material_base"]  # Preserve existing trial bindings.
        return fields


def _source(source: Path, setup: Setup) -> Box:
    design = source / "design"
    state = _read(source / "project.json")
    if state.get("format") != "printlint-project-1":
        raise ValueError("Expected a fitted-box project.")
    _verify(design, DESIGN_FILES, state.get("design"))
    box = load_design(design / "design.json")
    if _read(design / "check.json").get("passed") is not True:
        raise ValueError("Resolve the source design checks first.")
    if not isinstance(setup, Setup) or setup.printer != box.printer:
        raise ValueError("Setup must match the source printer.")
    if setup.nozzle_mm != resolve_profile(printer=box.printer, material="pla").nozzle_mm:
        raise ValueError("Use the nozzle diameter checked by the source design.")
    return box


def _sample(box: Box, letter: str) -> Box:
    if not isinstance(letter, str) or letter not in _STEPS:
        raise ValueError("Choose a lid A through E.")
    length, width, height = box.inside_mm
    short = max(14.0, 18 - 2 * box.wall_mm)
    long = short + 6
    depth = max(resolve_profile(printer=box.printer, material="pla").nozzle_mm, box.engagement_mm + 6 - box.wall_mm)
    if min(length, width) < short or max(length, width) < long or height < depth:
        raise ValueError("Source is too small for the trial's rectangular grip and exposed band. Test the full box instead.")
    inside = (long, short, depth) if length >= width else (short, long, depth)
    gap = Decimal(str(box.clearance_mm)) + Decimal("0.05") * _STEPS[letter]
    return replace(box, inside_mm=inside, clearance_mm=float(gap))


def _mm(number: float) -> str:
    return str(number) if number != round(number, 2) else f"{number:.2f}"


def _lid(letter: str, box: Box) -> str:
    return f"lid-{letter}-{_mm(box.clearance_mm)}-per-side.stl"


def _guide(trial_id: str, sample: Box, setup: Setup) -> str:
    gap = sample.clearance_mm
    band = sample.inside_mm[2] + sample.wall_mm - sample.engagement_mm
    material = setup.material if setup.material_base is None else f"{setup.material} (base {setup.material_base})"
    return f"""# Slip-fit trial {trial_id}

Start with just **{_BODY}** and **{_lid('C', sample)}**.
C: {_mm(gap)} mm per side, {_mm(2 * gap)} mm total on each axis. Reuse the body.
{sample.describe()}

Operator setup (not verified):

    {setup.machine} / {material} / {setup.nozzle_mm:g} mm nozzle / {setup.process}

Geometry only. Check the actual machine, surface, profiles and preview. Slice separately,
open side up at 100%. Keep each lid with its filename. Mark the cooled outer roof
with the letter and gap; keep labels off all mating surfaces.

Hold the {band:g} mm exposed band. Flip the clean lid 180° about X, align the long sides
and lower straight until the roof rests on the rim. Stop at resistance; never force it.
Check lift-off, play, corners and seams. If tight try D then E; if loose try B then A.
Each step changes the gap by 0.05 mm per side (0.10 mm total). Add only what you need;
some gaps may fail design limits. If inconsistent, check debris, warping and calibration.

Record the tested preference or none. This does not test long-wall bow, roof flatness,
shrinkage or full-size friction. Recheck the full box separately on the same setup.
"""


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, indent=2, allow_nan=False) + "\n"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _manifest(
    source: Path, root: Path, box: Box, setup: Setup, trial_id: str, letters: list[str], choice: str | None,
    *, fit: FitReport | None = None, moved_from: Path | None = None,
) -> dict[str, Any]:
    nominal = _sample(box, "C")
    lids = {}
    for letter in letters:
        variant = _sample(box, letter)
        gap = variant.clearance_mm
        lids[letter] = {"file": _lid(letter, variant), "per_side_mm": gap, "total_mm": 2 * gap}
    names = (_BODY, "README.md", *(str(lid["file"]) for lid in lids.values()))
    hashes = _hashes(root, names)
    if hashes["README.md"] != _digest(_guide(trial_id, nominal, setup)):
        raise ValueError("Trial guide or setup changed.")
    if choice is not None and (not isinstance(choice, str) or (choice != "none" and choice not in lids)):
        raise ValueError("Record a generated, tested lid or 'none'.")
    state: dict[str, Any] = {
        "format": "printlint.fit-sample-1", "trial_id": trial_id, "location": _digest(str(moved_from or root)),
        "source": _digest(str(source)), "design": _hashes(source / "design", DESIGN_FILES),
        "joint": "box/outside-slip/roof-on-rim", "setup": setup.to_dict(), "sample": nominal.to_dict(),
        "body": _BODY, "lids": lids, "sha256": hashes, "choice": choice,
    }
    if setup.material_base is not None or fit is not None:
        state["format"] = "printlint.fit-sample-2"
    if fit is not None:
        selected, _ = fit.select(lids)
        state["report"] = asdict(fit)
        state["choice"] = selected if fit.origin == "operator" and selected else "none"
    return {**state, "binding": _digest(_json(state))}


def _directory(path: str | Path) -> Path:
    if not isinstance(path, (str, Path)) or not path or Path(path).is_symlink() or not Path(path).is_dir():
        raise ValueError("Expected an existing, unlinked directory.")
    return Path(path).resolve(strict=True)


def _new(path: str | Path) -> Path:
    if not isinstance(path, (str, Path)):
        raise ValueError("Provide a new output directory.")
    target = Path(path)
    if not target.name or target.name == ".." or target.exists() or target.is_symlink():
        raise FileExistsError("Choose a new directory, not an existing path or link.")
    target = _directory(target.parent) / target.name
    if any((parent / _RECORD).exists() or (parent / "project.json").exists() for parent in target.parents):
        raise ValueError("Choose a directory outside existing projects and trials.")
    return target


def _load(source: Path, root: Path, setup: Setup, *, moved_from: Path | None = None) -> tuple[Box, dict[str, Any]]:
    saved = _read(root / _RECORD)
    trial_id, lids = saved.get("trial_id"), saved.get("lids")
    if not isinstance(trial_id, str) or not re.fullmatch("[a-f0-9]{32}", trial_id) or not isinstance(lids, dict) or "C" not in lids:
        raise ValueError("Invalid fit trial. Use the original directory.")
    try:
        if not isinstance(setup, Setup) or setup != Setup(**saved["setup"]):
            raise ValueError("Setup changed. Start a separate trial.")
        box = _source(source, setup)
        fit = FitReport(**saved["report"]) if "report" in saved else None
        expected = _manifest(source, root, box, setup, trial_id, list(lids), saved.get("choice"), fit=fit, moved_from=moved_from)
        if _json(saved) != _json(expected):
            raise ValueError("Stale or foreign trial. Check the original source and artifacts. For a moved folder, use relocate.")
    except (KeyError, TypeError, RecursionError) as error:
        raise ValueError("Malformed fit trial.") from error
    return box, expected


def _generate(sample: Box, stage: Path) -> None:
    report = generate(sample, stage)
    if not report.passed_strict:
        failures = "; ".join(item.message for item in report.findings if not item.ok)
        raise ValueError(f"Sample failed strict geometry: {failures}")


def create(source: str | Path, trial: str | Path, setup: Setup) -> dict[str, Any]:
    """Create only the common body and nominal C in a new independent directory."""
    original, root = _directory(source), _new(trial)
    if root.is_relative_to(original):
        raise ValueError("Keep the trial outside the source project.")
    box = _source(original, setup)
    nominal = _sample(box, "C")
    trial_id = secrets.token_hex(16)
    with TemporaryDirectory(dir=root.parent) as temp:
        stage = Path(temp) / "design"
        _generate(nominal, stage)
        root.mkdir(mode=0o700)
        (stage / "body.stl").rename(root / _BODY)
        (stage / "lid.stl").rename(root / _lid("C", nominal))
        (root / "README.md").write_bytes(_guide(trial_id, nominal, setup).encode())
        state = _manifest(original, root, box, setup, trial_id, ["C"], None)
        _replace(root / _RECORD, _json(state))
    return state


def inspect(source: str | Path, trial: str | Path) -> dict[str, Any]:
    """Verify and resume without writing to either directory."""
    root = _directory(trial)
    try:
        setup = Setup(**_read(root / _RECORD)["setup"])
    except (KeyError, TypeError) as error:
        raise ValueError("Missing or invalid trial setup.") from error
    return _load(_directory(source), root, setup)[1]


def _same_lid(target: Path, witness: Path) -> bool:
    try:
        actual, expected = target.lstat(), witness.lstat()
    except FileNotFoundError:
        return False
    return (
        stat.S_ISREG(actual.st_mode) and stat.S_ISREG(expected.st_mode)
        and actual.st_ino != 0 and actual.st_nlink >= 2 and os.path.samestat(actual, expected)
    )


def _updated(
    source: Path, root: Path, box: Box, setup: Setup, saved: dict[str, Any], letters: list[str], choice: str | None,
    *, fit: FitReport | None = None,
) -> dict[str, Any]:
    state = _manifest(source, root, box, setup, saved["trial_id"], letters, choice, fit=fit)
    if state["design"] != saved["design"] or not saved["sha256"].items() <= state["sha256"].items():
        raise ValueError("Inputs changed during update. Start a separate trial.")
    return state


def _publish_lid(source: Path, root: Path, box: Box, setup: Setup, saved: dict[str, Any], letter: str) -> dict[str, Any]:
    variant = _sample(box, letter)
    target = root / _lid(letter, variant)
    witness = root / f".{saved['trial_id']}-{letter}.retry"
    retry = _same_lid(target, witness)
    if not retry and any(path.exists() or path.is_symlink() for path in (target, witness)):
        raise FileExistsError("Unrecognized lid or retry file. Keep this directory intact and start a new trial.")
    with TemporaryDirectory(dir=root) as temp:
        stage = Path(temp) / "design"
        _generate(variant, stage)
        if _load(source, root, setup)[1] != saved:
            raise ValueError("Trial changed during generation.")
        generated = _hashes(stage, ("body.stl", "lid.stl"))
        if generated["body.stl"] != saved["sha256"][_BODY]:
            raise ValueError("This variant does not share the trial body.")
        staged = stage / "lid.stl"
        if not retry:
            target.hardlink_to(staged)
        try:
            state = _updated(source, root, box, setup, saved, [*saved["lids"], letter], None)
            if state["sha256"][target.name] != generated["lid.stl"] or not _same_lid(target, witness if retry else staged):
                raise ValueError("Lid changed during publication. Keep this directory intact and start a new trial.")
            _replace(root / _RECORD, _json(state))
            return state
        except BaseException:
            if not retry and _same_lid(target, staged) and _read(root / _RECORD) == saved:
                witness.hardlink_to(staged)
            raise


def _update(
    source: str | Path, trial: str | Path, setup: Setup, *, letter: str | None = None, choice: str | None = None,
    fit: FitReport | None = None,
) -> dict[str, Any]:
    original, root = _directory(source), _directory(trial)
    _load(original, root, setup)
    with _locked(root):
        box, saved = _load(original, root, setup)
        if saved["choice"] is not None:
            raise ValueError("Trial already recorded. Keep this evidence and start a new trial.")
        if letter in saved["lids"]:
            raise FileExistsError("Lid already exists. Do not overwrite it.")
        if letter is not None:
            return _publish_lid(original, root, box, setup, saved, letter)
        state = _updated(original, root, box, setup, saved, list(saved["lids"]), choice, fit=fit)
        _replace(root / _RECORD, _json(state))
        return state


def add(source: str | Path, trial: str | Path, setup: Setup, letter: str) -> dict[str, Any]:
    """Generate one requested alternative, checking the common body again."""
    if letter not in ("A", "B", "D", "E"):
        raise ValueError("Request A, B, D or E; C is already supplied.")
    return _update(source, trial, setup, letter=letter)


def record(source: str | Path, trial: str | Path, setup: Setup, choice: str) -> dict[str, Any]:
    """Seal one operator preference, or explicitly record no suitable lid."""
    if not isinstance(choice, str):
        raise ValueError("Specify a tested lid or 'none'.")
    return _update(source, trial, setup, choice=choice)


def report(source: str | Path, trial: str | Path, setup: Setup, outcomes: dict[str, str], *, origin: Origin) -> dict[str, Any]:
    """Seal the trial with per-lid outcomes. Synthetic reports can never be applied."""
    return _update(source, trial, setup, fit=FitReport(origin, outcomes))


def recommend(source: str | Path, trial: str | Path, setup: Setup) -> dict[str, Any]:
    """Recheck the source, setup and trial files before interpreting a result."""
    _, state = _load(_directory(source), _directory(trial), setup)
    material = setup.material_base or setup.material.lower()
    if material in MATERIAL_PROFILES:
        reference = resolve_profile(setup.printer, material, nozzle_mm=setup.nozzle_mm)
    else:
        # A filament nickname alone cannot identify a material family.
        reference = resolve_profile("generic", "pla")
    return _guidance(state, reference)


def _vacated(path: Path) -> Path:
    try:
        path.lstat()
    except FileNotFoundError:
        return path.resolve()
    raise ValueError("Previous path still exists. Only relocate a moved trial, never a copy.")


def relocate(source: str | Path, trial: str | Path, setup: Setup, previous: str | Path) -> dict[str, Any]:
    """Rebind a moved, intact trial after checking the old location and all evidence."""
    original, root = _directory(source), _directory(trial)
    if not isinstance(previous, (str, Path)) or not previous:
        raise ValueError("Provide the previous trial directory.")
    old = Path(previous)
    if (root / "project.json").exists() or any((p / _RECORD).exists() or (p / "project.json").exists() for p in root.parents):
        raise ValueError("Keep the moved trial separate from projects and other trials.")
    _load(original, root, setup, moved_from=_vacated(old))
    with _locked(root):
        box, saved = _load(original, root, setup, moved_from=_vacated(old))
        fit = FitReport(**saved["report"]) if "report" in saved else None
        state = _updated(original, root, box, setup, saved, list(saved["lids"]), saved["choice"], fit=fit)
        _replace(root / _RECORD, _json(state))
        return state


def apply(source: str | Path, trial: str | Path, setup: Setup, output: str | Path) -> dict[str, Any]:
    """Use only the chosen clearance in a fresh full-size project revision."""
    original, root, target = _directory(source), _directory(trial), _new(output)
    if target.parent != original.parent:
        raise ValueError("Use a new sibling of the source project.")
    advice = recommend(original, root, setup)
    if advice["evidence"] == "synthetic":
        raise ValueError("Synthetic results are for preview only. Report an actual fit in a new trial.")
    if advice["recommendation"] is None:
        raise ValueError(f"No tested lid selected. {advice['reason']}")
    return project(str(target), source=str(original), clearance=advice["recommendation"]["per_side_mm"])
