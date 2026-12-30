"""Read a design-only fitted box without resuming the project or trusting its paths."""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from ..assembly import ChangedInputs
from ..check import Report
from ..design import Box, generate
from . import DESIGN_FILES, _hashes, _read, _summary, _validated_design, next_step
from .handoff import _plain


def _matches(export: Path, digest: str) -> bool:
    """Match a freshly generated file, including supported text variants."""
    raw = export.read_bytes()
    if hashlib.sha256(raw).hexdigest() == digest:
        return True
    if export.suffix not in (".json", ".toml", ".md"):
        return False
    other = raw.replace(b"\r\n", b"\n") if b"\r\n" in raw else raw.replace(b"\n", b"\r\n")
    if hashlib.sha256(other).hexdigest() == digest:
        return True

    # Older boxes saved the A002 pass in the strict report. Reconstruct that
    # one message from the fresh export, never from the project's own report.
    if export.name != "check.json":
        return False
    for finding in json.loads(raw)["findings"]:
        if finding["rule"] == "A002" and finding["ok"]:
            current = json.dumps(finding["message"]).encode()
            legacy = f"all 2 instances engaged (closest gap {finding['value']:.2f} mm, 0:body.stl <-> 1:lid.stl)"
            previous = json.dumps(legacy).encode()
            return any(hashlib.sha256(data.replace(current, previous, 1)).hexdigest() == digest for data in (raw, other))
    return False


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


_Identity = tuple[tuple[int, ...], ...]


def _identity(root: Path) -> _Identity:
    """Detect a moved folder or a replacement even if its bytes are identical."""
    paths = [root, root / "design", root / "project.json", *(root / "design" / name for name in DESIGN_FILES)]
    paths.extend(root / name for name in ("index.html", ".assembly.lock") if (root / name).exists() or (root / name).is_symlink())
    identity = []
    for i, path in enumerate(paths):
        _plain(path, directory=i < 2)
        identity.append(_stamp(path.lstat()))
    return tuple(identity)


def _verify_unchanged(root: Path, identity: _Identity, record: dict[str, str], files: dict[str, str]) -> None:
    try:
        if (_identity(root) == identity and _hashes(root, ("project.json",)) == record
                and _hashes(root / "design", DESIGN_FILES) == files):
            return
    except (ValueError, OSError):
        pass
    raise ValueError("The source moved or changed. Reopen an intact project before saving a revision.")


@dataclass(frozen=True)
class SavedDesign:
    root: Path
    box: Box
    summary: dict[str, Any]
    _identity: _Identity
    _record: dict[str, str]
    _files: dict[str, str]

    def verify(self) -> None:
        """Check again before using an open project as a revision's source."""
        _verify_unchanged(self.root, self._identity, self._record, self._files)


@dataclass(frozen=True)
class _Comparison:
    """The recorded report is still untrusted until a reader applies its own policy."""

    root: Path
    box: Box
    identity: _Identity
    record: dict[str, str]
    state: dict[str, Any]
    historical: dict[str, Any]
    current: Report
    different_files: tuple[str, ...]


@contextmanager
def _compare_design(target: str | Path) -> Iterator[_Comparison]:
    """Guard the entire read, including construction of the caller's result."""
    if not isinstance(target, (str, Path)) or not target:
        raise ValueError("Choose a saved project folder.")
    root = Path(target).absolute()
    try:
        _plain(root, directory=True)
        _plain(root / "project.json")
        record = _hashes(root, ("project.json",))
        state = _read(root / "project.json")
        if state.get("jobs") is not None or any(root.glob("jobs-*")):
            raise ValueError("Projects with jobs cannot be edited here. Open a design-only project.")
        if set(state) != {"format", "jobs", "design"}:
            raise ValueError("Expected a design-only project record.")
        _plain(root / "design", directory=True)
        _plain(root / "design/design.json")
        if _read(root / "design/design.json").get("schema") == "printlint.folio":
            raise ValueError("Folio is supported in printlint project. This editor opens fitted boxes only.")
        identity = _identity(root)
        try:
            state, box, report = _validated_design(root)
        except ChangedInputs:
            raise
        except ValueError as error:
            # The loader can echo arbitrary JSON field names, including invalid Unicode.
            raise ValueError("Invalid project data. Open an intact fitted box with its original design.json and checks.") from error
        if not isinstance(box, Box) or state["jobs"] is not None:
            raise ValueError("Expected a fitted box without jobs.")

        # Hashes detect changed files, but cannot bind a rehashed report or foreign
        # mesh to the dimensions. Reproduce the evidence from parameters alone.
        with TemporaryDirectory() as temporary:
            fresh = Path(temporary) / "design"
            current = generate(box, fresh)
            different = tuple(name for name in DESIGN_FILES if not _matches(fresh / name, state["design"][name]))

        yield _Comparison(root, box, identity, record, state, report, current, different)
        _verify_unchanged(root, identity, record, state["design"])
    except ChangedInputs as error:
        detail = str(error).partition(" Use --from")[0]
        raise ValueError(f"{detail} Open an intact copy of the project.") from error
    except OSError as error:
        name = Path(error.filename).name if error.filename else "the saved files"
        raise ValueError(f"Cannot read {name}. Choose an intact project folder and check access.") from error
    except (json.JSONDecodeError, UnicodeError, KeyError, TypeError, IndexError, AttributeError, OverflowError, RecursionError) as error:
        raise ValueError("Invalid project evidence. Choose an intact fitted-box project.") from error


def inspect_design(target: str | Path) -> SavedDesign:
    """Return an intact, job-free box, including its failures. Never write in the source."""
    with _compare_design(target) as comparison:
        if comparison.different_files:
            name = comparison.different_files[0]
            raise ValueError(f"{name} does not match this build's fitted box. Open an intact project from the same build.")

        summary = _summary(comparison.root, comparison.state, comparison.box, comparison.historical, {}, None, None)
        summary["next"] = next_step(summary)
        return SavedDesign(comparison.root, comparison.box, summary, comparison.identity, comparison.record, comparison.state["design"])
