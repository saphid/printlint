"""Apply a suggested print orientation and write the re-oriented mesh (``printlint orient``)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import numpy as np
import trimesh

from .geometry import PrintOrientation, load_mesh_objects_strict, write_3mf_objects
from .geometry.overhangs import _rank_orientations
from .plain import _shell_arg, printer_label
from .profiles import resolve_profile
from .rules import measure_bodies
from .spec import CAD_SUFFIXES, MESH_SUFFIXES

ORIENT_OUT_SUFFIXES = (".stl", ".obj", ".ply", ".3mf")
_LOG = logging.getLogger(__name__)


def orient(
    target: str | Path,
    out: str | Path | None = None,
    *,
    index: int = 0,
    printer: str | None = None,
    material: str | None = None,
    profile_file: str | Path | None = None,
    seat: bool = False,
) -> dict[str, Any]:
    """Rank print orientations for a mesh/STEP file and optionally write it re-oriented onto the bed.

    ``index`` picks a suggestion by rank (0 = best). ``seat`` instead keeps the current orientation and only moves
    the part down (or up) so its lowest point sits on Z=0. Every object gets the same 4x4 ``transform``, so
    multi-object inputs keep their relative layout in the written mesh. Returns the chosen pose and all suggestions.
    """
    src = Path(target)
    if not src.is_file() or src.suffix.lower() not in MESH_SUFFIXES + CAD_SUFFIXES:
        raise ValueError(f"{src}: orient needs a single {'/'.join(MESH_SUFFIXES + CAD_SUFFIXES)} file")
    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
        raise ValueError(f"index must be a non-negative integer, got {index!r}")
    if seat and index != 0:
        raise ValueError("seat keeps the current orientation; it cannot be combined with an index")
    out_p = Path(out) if out is not None else None
    if out_p is not None and out_p.suffix.lower() not in ORIENT_OUT_SUFFIXES:
        raise ValueError(f"output must end in one of {', '.join(ORIENT_OUT_SUFFIXES)} (got {out_p.name})")
    if out_p is not None:
        destination = out_p.resolve()
        if destination.exists() and destination.samefile(src):
            raise ValueError("output would overwrite the source; choose a different file")

    prof = resolve_profile(
        printer=printer if printer is not None else (None if profile_file else "p1s"),
        material=material if material is not None else (None if profile_file else "pla"),
        profile_file=profile_file,
    )
    objects = load_mesh_objects_strict(src)
    combined = objects[0][1] if len(objects) == 1 else trimesh.util.concatenate([m for _, m in objects])
    assert isinstance(combined, trimesh.Trimesh)
    checks = measure_bodies(src.name, objects, prof.min_clearance_mm)
    if checks.incomplete and not seat:
        raise ValueError(f"{src.name}: cannot verify grounding (P003): {checks.incomplete}")
    current, ranked = _rank_orientations(
        combined,
        overhang_deg=prof.max_overhang_deg,
        first_layers_mm=prof.first_layers_mm,
        max_bridge_mm=prof.max_bridge_mm,
        usable_bed_mm=prof.usable_bed_mm,
        groups=checks.orientation_groups(),
    )
    if checks.incomplete:
        ranked = []
    suggestions = ranked[: max(3, index + 1)]
    warnings: list[str] = []
    if seat:
        chosen = current
        if checks.incomplete:
            warnings.append(f"Seating only changes Z. Grounding (P003) is unverified: {checks.incomplete}.")
        elif not checks.seats_together:
            warnings.append("Seating only changes Z. Disconnected pieces still float above the bed (P003/P004).")
        elif current not in ranked:
            warnings.append("Seating only changes Z. This pose still fails bed fit (P002) or bed contact (P003).")
    elif not suggestions:
        bed = " x ".join(f"{size:g}" for size in prof.usable_bed_mm)
        model = printer_label(prof.printer.base or prof.printer.name, prof.printer.name)
        raise ValueError(
            f"{src.name}: no sampled orientation fits the {model} usable bed ({bed} mm, P002) "
            "and has enough bed contact (P003). Try a wider base, split the model or use a larger printer."
        )
    elif index >= len(suggestions):
        raise ValueError(f"{src.name}: only {len(suggestions)} orientation suggestion(s); index {index} is out of range")
    else:
        chosen = suggestions[index]

    def _as_dict(o: PrintOrientation) -> dict[str, Any]:
        return {
            "normal": list(o.normal),
            "tilt_from_current_deg": o.tilt_from_current_deg,
            "bed_contact_mm2": o.bed_contact_mm2,
            "unsupported_overhang_mm2": o.unsupported_overhang_mm2,
            "improves_current": o.improves_current,
            **o.pose_dict(),
        }

    pose = _as_dict(chosen)
    if seat:
        transform = np.eye(4)
        transform[2, 3] = -combined.bounds[0, 2]
        pose["transform"] = transform.tolist()
        pose["translation_mm"] = transform[:3, 3].tolist()
        pose["rotation_matrix"] = np.eye(3).tolist()
        pose["quaternion_wxyz"] = [1.0, 0.0, 0.0, 0.0]
        pose["euler_xyz_deg"] = [0.0, 0.0, 0.0]

    result: dict[str, Any] = {
        "source": src.name,
        "out": None,
        "index": index,
        "seat": seat,
        "seat_viable": current in ranked,
        "chosen": pose,
        "suggestions": [_as_dict(o) for o in suggestions],
        "warnings": warnings,
        "recheck": None,
    }
    if out_p is not None:
        m4 = np.asarray(pose["transform"], dtype=np.float64)
        moved = []
        for name, mesh in objects:
            copy = mesh.copy()
            if seat:
                copy.vertices[:, 2] += m4[2, 3]
            else:
                copy.apply_transform(m4)
            moved.append((name, copy))
        out_p.parent.mkdir(parents=True, exist_ok=True)
        if out_p.suffix.lower() == ".3mf":
            write_3mf_objects(out_p, moved)  # keeps each object and its name; stdlib writer, no lxml
        else:
            merged = moved[0][1] if len(moved) == 1 else trimesh.util.concatenate([mc for _, mc in moved])
            merged.export(str(out_p))
        result["out"] = str(out_p.resolve())
        if src.suffix.lower() == ".3mf" or out_p.suffix.lower() == ".3mf":
            warnings.append("Geometry-only export: slicer project settings and metadata are not preserved. Keep the original file.")
        if out_p.suffix.lower() == ".ply":
            warnings.append("printlint check cannot read PLY. Export STL, OBJ or 3MF instead to recheck the result.")
        else:
            command = ["printlint", "check", _shell_arg(out_p)]
            for flag, value in (("--printer", printer), ("--material", material), ("--profile", profile_file)):
                if value is not None:
                    command.extend((flag, _shell_arg(Path(value))))
            result["recheck"] = " ".join(command)
    for warning in warnings:
        _LOG.warning("%s", warning)
    return result
