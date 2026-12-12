"""Local, operator-confirmed build records. No slicing or printer control."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Literal

from ..geometry import MAX_MESH_BYTES
from ..render import render
from ..spec import Submission, is_cad_path, is_mesh_path, load_submission
from ._html import page

Fit = Literal["pending", "failed", "assembled"]
_MAX_JSON = 1024 * 1024


class ChangedInputs(ValueError):
    """A previous build belongs to different inputs, or inputs changed mid-update."""


@dataclass(frozen=True)
class BuildSheet:
    path: Path
    submission: Submission
    fingerprint: str
    counts: dict[str, tuple[int, int]]
    hardware_ready: bool
    fit: Fit

    @property
    def printed(self) -> bool:
        return all(self.counts[part.file][0] == part.quantity for part in self.submission.parts)


def _digest(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError(f"Missing, linked or oversized input: {path.name}")
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def _inputs(root: Path) -> tuple[Submission, str]:
    manifest = root / "submission.json"
    digest = hashlib.sha256(_digest(manifest, _MAX_JSON))
    try:
        submission = load_submission(root)
    except (AttributeError, OverflowError, RecursionError) as error:
        raise ValueError("Invalid submission metadata") from error
    if len(submission.parts) + len(submission.instances) > 256:
        raise ValueError("Too many parts and assembly instances for one sheet (limit 256)")
    for part in submission.parts:
        if part.role is not None and not isinstance(part.role, str):
            raise ValueError("Part role must be text")
    names = {part.file for part in submission.parts} | {instance.file for instance in submission.instances}
    for name in sorted(names):
        path = root / name
        if not (is_mesh_path(path) or is_cad_path(path)):
            raise ValueError(f"Unsupported assembly file: {name}")
        digest.update(_digest(path, MAX_MESH_BYTES))
    return submission, digest.hexdigest()


@contextmanager
def _locked(work: Path) -> Iterator[None]:
    work.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = work / ".assembly.lock"
    if lock.is_symlink():
        raise ValueError("Refusing linked lock file")
    with lock.open("a+b") as stream:
        if sys.platform == "win32":
            import msvcrt

            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _replace(path: Path, text: str) -> None:
    temp = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(text)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def _validate(sheet: BuildSheet) -> None:
    submission = sheet.submission
    if set(sheet.counts) != {part.file for part in submission.parts}:
        raise ValueError("Counts must match the declared part files")
    for part in submission.parts:
        good, failed = sheet.counts[part.file]
        if type(good) is not int or not 0 <= good <= part.quantity or type(failed) is not int or failed < 0:
            raise ValueError(f"{part.file}: expected 0..{part.quantity} usable and nonnegative failed prints")
    if type(sheet.hardware_ready) is not bool or (sheet.hardware_ready and not submission.hardware_items):
        raise ValueError("Hardware confirmation requires listed hardware")
    if sheet.fit not in ("pending", "failed", "assembled"):
        raise ValueError("Expected pending, failed or assembled")
    if sheet.fit != "pending" and (not sheet.printed or (submission.hardware_items and not sheet.hardware_ready)):
        raise ValueError("Confirm all required pieces and hardware before recording fit")


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate key in assembly record")
    return fields


def _resume(path: Path, fingerprint: str, submission: Submission, restart: bool) -> BuildSheet | None:
    if path.stat().st_size > _MAX_JSON:
        raise ValueError("Oversized assembly record")
    try:
        saved = json.loads(path.read_bytes(), object_pairs_hook=_unique_fields)
    except RecursionError as error:
        raise ValueError("Malformed assembly record") from error
    if (
        not isinstance(saved, dict)
        or saved.keys() != {"format", "fingerprint", "counts", "hardware_ready", "fit"}
        or saved["format"] != "printlint-assembly-1"
        or not isinstance(saved["fingerprint"], str)
        or not re.fullmatch("[0-9a-f]{64}", saved["fingerprint"])
        or not isinstance(saved["counts"], dict)
        or not saved["counts"]
        or type(saved["hardware_ready"]) is not bool
        or saved["fit"] not in ("pending", "failed", "assembled")
    ):
        raise ValueError("Malformed assembly record")
    counts = {}
    for name, pair in saved["counts"].items():
        if not name or not isinstance(pair, list) or len(pair) != 2 or any(type(value) is not int or value < 0 for value in pair):
            raise ValueError("Malformed print counts in assembly record")
        if saved["fit"] != "pending" and pair[0] == 0:
            raise ValueError("Fit recorded without all required pieces")
        counts[name] = (pair[0], pair[1])
    if saved["fingerprint"] != fingerprint:
        if restart:
            return None
        raise ChangedInputs("Inputs changed. Use a new build directory or --restart to discard old confirmations.")
    sheet = BuildSheet(path.with_name("sheet.html"), submission, fingerprint, counts, saved["hardware_ready"], saved["fit"])
    _validate(sheet)
    return None if restart else sheet


def build_sheet(
    root: str | Path,
    work: str | Path,
    *,
    counts: tuple[str, int, int] | None = None,
    hardware: bool | None = None,
    fit: Fit | None = None,
    restart: bool = False,
) -> BuildSheet:
    """Resume a build, optionally setting one absolute operator observation, and refresh the HTML."""
    if type(restart) is not bool or sum((counts is not None, hardware is not None, fit is not None, restart)) > 1:
        raise ValueError("Record one change at a time")
    source, directory = Path(root).resolve(), Path(work).resolve()
    if directory.is_relative_to(source):
        raise ValueError("Choose a build directory outside the submission")
    record = directory / "progress.json"
    output = directory / "sheet.html"
    with _locked(directory):
        if record.is_symlink() or output.is_symlink() or (output.exists() and not record.exists()):
            raise ValueError("Choose a dedicated build directory without linked or unrelated outputs")
        submission, fingerprint = _inputs(source)
        previous = _resume(record, fingerprint, submission, restart) if record.exists() else None
        if previous is None:
            previous = BuildSheet(output, submission, fingerprint, {part.file: (0, 0) for part in submission.parts}, False, "pending")
        totals = previous.counts.copy()
        if counts is not None:
            name, good, failed = counts
            totals[name] = (good, failed)
        ready = previous.hardware_ready if hardware is None else hardware
        result = previous.fit if fit is None else fit
        if totals != previous.counts or ready != previous.hardware_ready:
            result = "pending"
        sheet = BuildSheet(output, submission, fingerprint, totals, ready, result)
        _validate(sheet)
        state = json.dumps(
            {"format": "printlint-assembly-1", "fingerprint": fingerprint, "counts": totals, "hardware_ready": ready, "fit": result},
            indent=2,
        )
        if len(state) + 1 > _MAX_JSON:
            raise ValueError("Oversized assembly record")
        with TemporaryDirectory(dir=directory) as scratch:
            try:
                image = render(source, Path(scratch) / "views.png", explode=True)
            except (KeyError, IndexError, ZeroDivisionError, OverflowError) as error:
                raise ValueError("Cannot render the submitted geometry") from error
            html = page(sheet, image.read_bytes())
        if _inputs(source)[1] != fingerprint:
            raise ChangedInputs("Inputs changed during rendering. Retry with stable files.")
        _replace(record, state + "\n")
        _replace(output, html)
        return sheet
