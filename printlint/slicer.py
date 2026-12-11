"""Optional Tier-2 slicer backend adapter (OrcaSlicer / PrusaSlicer / Bambu Studio).

When a headless slicer CLI is installed, `printlint --slicer auto` delegates mass,
print-time, and toolpath verification directly to the real slicer rather than relying
solely on analytical mesh heuristics. Gracefully returns None when no slicer is present.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from .gcode import GcodeAnalysis, parse_gcode
from .profiles import PrintProfile

SLICER_CANDIDATES: dict[str, tuple[str, ...]] = {
    "prusa": (
        # Windows ships a console build for command-line use next to the GUI prusa-slicer.exe.
        "prusa-slicer-console",
        "prusa-slicer",
        "prusaslicer",
        "/Applications/Original Prusa Drivers/PrusaSlicer.app/Contents/MacOS/PrusaSlicer",
        r"C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer-console.exe",
    ),
    "orca": ("orca-slicer", "orcaslicer", "/Applications/OrcaSlicer.app/Contents/MacOS/OrcaSlicer"),
    "bambu": ("bambu-studio", "BambuStudio", "/Applications/BambuStudio.app/Contents/MacOS/BambuStudio"),
}


@dataclass(frozen=True)
class SliceResult:
    engine: str
    binary: str
    analysis: GcodeAnalysis


def find_slicer(preferred: str = "auto") -> tuple[str, str] | None:
    """Locate an installed headless slicer CLI. Returns (engine_name, binary_path) or None."""
    pref = preferred.lower()
    if pref == "off":
        return None
    order = [pref] if pref in SLICER_CANDIDATES else ["prusa", "orca", "bambu"]
    for engine in order:
        for cand in SLICER_CANDIDATES[engine]:
            found = shutil.which(cand)
            if found:
                return engine, found
            p = Path(cand)
            if p.is_file():
                return engine, str(p)
    return None


def slice_stl(
    stl_path: Path,
    profile: PrintProfile,
    *,
    preferred: str = "auto",
    timeout_s: int = 120,
) -> SliceResult | None:
    """Headlessly slice one STL/3MF/OBJ to temporary G-code and return parsed ground-truth metrics."""
    found = find_slicer(preferred)
    if found is None:
        return None
    engine, binary = found

    with tempfile.TemporaryDirectory() as td:
        out_gcode = Path(td) / "out.gcode"
        if engine == "prusa":
            cmd = [
                binary,
                "--export-gcode",
                "--nozzle-diameter",
                str(profile.nozzle_mm),
                "--layer-height",
                str(profile.layer_height_mm),
                "--perimeters",
                str(profile.wall_loops),
                "--fill-density",
                f"{int(round(profile.effective_infill * 100))}%",
                "--filament-density",
                str(profile.density),
                "--output",
                str(out_gcode),
                str(stl_path),
            ]
        else:
            # OrcaSlicer / Bambu Studio headless CLI (uses installed default printer/process presets)
            cmd = [
                binary,
                "--slice",
                "0",
                "--outputdir",
                td,
                str(stl_path),
            ]

        try:
            # Output is never read; decode as UTF-8 with replacement so a Windows code page cannot raise on it.
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout_s)
        except (subprocess.TimeoutExpired, OSError):
            return None
        if proc.returncode != 0:
            return None

        target = out_gcode if out_gcode.exists() else next(Path(td).glob("*.gcode"), None)
        if target is None:
            target = next(Path(td).glob("*.gcode.3mf"), None)
        if target is None:
            return None

        try:
            analysis = parse_gcode(target)
        except ValueError:
            return None
        return SliceResult(engine=engine, binary=binary, analysis=analysis)
