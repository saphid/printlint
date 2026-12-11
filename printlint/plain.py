"""Plain-language helpers for findings: where a spot is on the part, and fallback wording for findings without one.

Rules attach ``plain`` (what is wrong and where) and ``fix`` (what to do) to failing findings. The technical
``message`` stays unchanged for ``--details``, ``--json`` and MCP clients.
"""

from __future__ import annotations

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


def where(loc: Vec3 | None, lo: Vec3, hi: Vec3, *, thing: str = "the part", layer: bool = False) -> str:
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
    above = f" ({mm(up)} above its base)"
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
    side_s = f", toward the {side} (seen from the front)" if side else ", in the middle"
    if layer:
        return f"{height}{side_s} [bed position X {round(x)}, Y {round(y)}]"
    return f"{height}{side_s} [position in the model file: X {round(x)}, Y {round(y)}, Z {round(z)}]"


def file_name(label: str | None) -> str:
    """The file a finding's part label points at (``a.3mf::Body`` -> ``a.3mf``; ``plate.gcode.3mf:plate_2`` kept)."""
    if not label:
        return "part.stl"
    return Path(label.split("::", 1)[0]).name


def orient_cmd(label: str | None, *, seat: bool = False) -> str:
    """A ready-to-run ``printlint orient`` command for this part's file."""
    src = file_name(label)
    p = Path(src)
    suffix = p.suffix.lower() if p.suffix.lower() in (".stl", ".obj", ".ply", ".3mf") else ".stl"
    out = f"{p.stem}_on_bed{suffix}" if seat else f"{p.stem}_oriented{suffix}"
    q = f'"{src}"' if " " in src else src
    return f"printlint orient {q}{' --seat' if seat else ''} -o {out}"


# Fallback wording for findings that carry no ``plain`` text of their own (probes, load errors, rebuild).
_FALLBACK: dict[str, tuple[str, str]] = {
    "G000": ("printlint could not read this G-code file.", "Re-slice and export the G-code again; the details say what failed."),
    "M000": ("printlint could not read the submission.", "Check the file path and submission.json; the details say what failed."),
    "S000": ("The slicer step could not run.", "Run without --slicer, or install the slicer named in the details."),
    "M002": ("Re-running the CAD source did not rebuild the same model.", "Make model.py (or rebuild_cmd) export the exact mesh you submit."),
    "dims": ("The part's size does not match the brief.", "Change the model so its size matches the brief (numbers in the details)."),
    "hole_pattern": ("The holes do not match the hole pattern in the brief.", "Move or resize the holes to match the brief (numbers in the details)."),
    "top_rest": ("The top resting surface does not match the brief.", "Make the top surface flatter or larger, as the brief asks."),
    "curved_face": ("The curved face does not match the brief.", "Change the curve to match the brief (numbers in the details)."),
    "cavity": ("The inner cavity is smaller than the brief asks.", "Make the cavity larger (numbers in the details)."),
    "clearance": ("The gap between two parts is outside the range the brief asks for.", "Change the gap to fit the range in the details."),
    "sweep_clearance": ("A part hits another while it moves into place.", "Add room along the insertion path (details show where)."),
}


def words(finding: Any) -> tuple[str | None, str | None]:
    """(plain, fix) for a finding: its own wording, else the rule/probe fallback, else ``(None, None)``."""
    if finding.plain:
        return finding.plain, finding.fix
    return _FALLBACK.get(finding.rule, (None, None))
