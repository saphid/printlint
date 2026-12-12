"""Plain-language helpers for findings: where a spot is on the part, and fallback wording for findings without one.

Rules attach ``plain`` (what is wrong and where) and ``fix`` (what to do) to failing findings. The technical
``message`` stays unchanged for ``--details``, ``--json`` and MCP clients.
"""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

Vec3 = Sequence[float]


def num(v: float) -> str:
    """Short human number: 62.664 -> '62.7', 880.2 -> '880', 3.0 -> '3'."""
    a = abs(v)
    if a < 0.005:
        return "0"
    s = f"{v:.0f}" if a >= 100 else f"{v:.1f}" if a >= 1 else f"{v:.2f}"
    return s[:-2] if s.endswith(".0") else s


def mm(v: float) -> str:
    return f"{num(v)} mm"


def mm2(v: float) -> str:
    return f"{num(v)} mm²"


def area(v: float) -> str:
    """An area with a size a person can picture: '1412 mm² (about 38 x 38 mm)'."""
    side = v**0.5
    return f"{mm2(v)} (about {round(side)} x {round(side)} mm)" if side >= 2.0 else mm2(v)


def plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


def where(loc: Vec3 | None, lo: Vec3, hi: Vec3, *, thing: str = "the part", layer: bool = False, brief: bool = False) -> str:
    """Describe ``loc`` relative to the bounding box ``lo``..``hi`` in words, with coordinates as a short tail.

    Left/right/front/back are as seen from the front of the printer (front = low Y), as slicers show the bed.
    ``layer`` (G-code) gives the height above the bed instead, since a toolpath's Z is already a layer height.
    """
    if loc is None:
        return ""
    x, y, z = (float(v) for v in loc)

    def frac(i: int, v: float) -> float:
        span = float(hi[i]) - float(lo[i])
        return 0.5 if span < 1e-6 else (v - float(lo[i])) / span

    fz = frac(2, z)
    up = z - float(lo[2])
    above = "" if brief else f" ({mm(up)} above its base)"
    if layer:
        height = f"{mm(z)} above the bed"
    elif up < 1.0:
        height = f"at the bottom of {thing}"
    elif fz < 0.15:
        height = f"near the bottom of {thing}{above}"
    elif fz < 0.4:
        height = f"low on {thing}{above}"
    elif fz <= 0.6:
        height = f"about halfway up {thing}{above}"
    elif fz <= 0.85:
        height = f"high on {thing}{above}"
    else:
        height = f"at the top of {thing}{above}"
    fx, fy = frac(0, x), frac(1, y)
    side_y = "front" if fy < 0.3 else "back" if fy > 0.7 else ""
    side_x = "left" if fx < 0.3 else "right" if fx > 0.7 else ""
    side = f"{side_y}-{side_x}" if side_y and side_x else side_y or side_x
    side_s = f", toward the {side}" if side else ", in the middle"
    if brief:
        return height + side_s
    if side:
        side_s += " (seen from the front)"
    if layer:
        return f"{height}{side_s} [bed position X {round(x)}, Y {round(y)}]"
    return f"{height}{side_s} [file: X {round(x)}, Y {round(y)}, Z {round(z)}]"


_SAFE_ARG = re.compile(r"[A-Za-z0-9_./:+-]+")  # no "=": zsh expands a leading =word
_SAFE_ARG_WIN = re.compile(r"[A-Za-z0-9_./:\\+=-]+")


def _shell_arg(path: Path) -> str:
    """A path as one shell argument that pastes safely: POSIX quoting, or PowerShell/cmd quoting on Windows."""
    s = str(path)
    if s.startswith("-"):  # would read as an option
        s = os.path.join(os.curdir, s)
    if os.name != "nt":
        # Always single-quote (shlex.quote leaves "=" bare, which zsh would expand).
        return s if _SAFE_ARG.fullmatch(s) else "'" + s.replace("'", "'\"'\"'") + "'"
    if _SAFE_ARG_WIN.fullmatch(s):
        return s
    # PowerShell expands $ and ` inside double quotes; single quotes are literal there (cmd then fails safely).
    if any(c in s for c in "$`"):
        return "'" + s.replace("'", "''") + "'"
    return '"' + s + '"'


def profile_label(model: str, name: str) -> str:
    return model if model == name else f"{model} (profile nickname: '{name}')"


printer_label = profile_label


def orient_cmd(path: str | Path, *, seat: bool = False, printer: str = "p1s") -> str:
    """A ready-to-run ``printlint orient`` command for this mesh file (path as the user gave it), writing next to it."""
    p = Path(path)
    suffix = p.suffix.lower() if p.suffix.lower() in (".stl", ".obj", ".ply", ".3mf") else ".stl"
    out = p.with_name(f"{p.stem}_on_bed{suffix}" if seat else f"{p.stem}_oriented{suffix}")
    selection = "" if printer == "p1s" else f" --printer {_shell_arg(Path(printer))}"
    return f"printlint orient {_shell_arg(p)}{' --seat' if seat else ''}{selection} -o {_shell_arg(out)}"


# Fallback wording for failing findings without ``plain`` text of their own (load errors, rebuild, brief probes).
# The finding's own message follows the sentence, so the real cause is always shown.
_FALLBACK: dict[str, tuple[str, str]] = {
    "G000": ("printlint could not read this G-code file", "Check the path, or slice and export the G-code again."),
    "M000": ("printlint could not read this", "Check the file path. For a folder, also check its submission.json."),
    "S000": ("The slicer step could not run", "Run without --slicer, or install the slicer you asked for."),
    "M002": (
        "Rebuilding the model from its CAD source failed or gave a different model",
        "Provide model.py (or rebuild_cmd) that runs without errors and exports the exact mesh you submit.",
    ),
    "dims": ("The part's size does not match the brief", "Change the model so its size matches the brief."),
    "hole_pattern": ("The holes do not match the hole pattern in the brief", "Move or resize the holes to match the brief."),
    "head_recess": ("The screw-head recesses are not as deep as the brief asks", "Make the recesses for the screw heads deeper."),
    "top_rest": ("The top resting surface does not match the brief", "Make the top surface flatter or larger, as the brief asks."),
    "curved_face": ("The curved face does not match the brief", "Change the curve to match the brief."),
    "cavity": ("The inner cavity does not match the brief", "Make the cavity match the size the brief asks for."),
    "clearance": ("The gap between two parts is outside the range the brief asks for", "Change the gap to fit that range."),
    "sweep_clearance": ("A part hits another while it moves into place", "Add room along the path the part moves on."),
}
_GENERIC = ("A check failed", "Change the model so this check passes.")
_NOT_PROBES = frozenset({"G000", "M000", "S000", "M002"})


def words(finding: Any) -> tuple[str | None, str | None]:
    """(plain, fix) for a failing finding: its own wording, else a fallback sentence plus its technical message."""
    if finding.plain:
        return finding.plain, finding.fix
    sentence, fix = _FALLBACK.get(finding.rule, _GENERIC)
    if finding.rule not in _NOT_PROBES:
        fix += " If the message says the brief itself is invalid, correct the brief instead."
    message = " ".join(str(finding.message).split()).rstrip(".")  # one line, even for a rebuild traceback
    return f"{sentence}: {message}.", fix
