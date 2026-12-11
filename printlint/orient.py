"""Apply a suggested print orientation and write the re-oriented mesh (``printlint orient``)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import trimesh

from .geometry import load_mesh_objects_strict, suggest_print_orientations, write_3mf_objects
from .profiles import resolve_profile
from .spec import CAD_SUFFIXES, MESH_SUFFIXES

ORIENT_OUT_SUFFIXES = (".stl", ".obj", ".ply", ".3mf")
_ALL_CANDIDATES = 64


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

    prof = resolve_profile(
        printer=printer if printer is not None else (None if profile_file else "p1s"),
        material=material if material is not None else (None if profile_file else "pla"),
        profile_file=profile_file,
    )
    objects = load_mesh_objects_strict(src)
    combined = objects[0][1] if len(objects) == 1 else trimesh.util.concatenate([m for _, m in objects])
    assert isinstance(combined, trimesh.Trimesh)
    top_k = max(3, index + 1)
    ranked = suggest_print_orientations(
        combined,
        overhang_deg=prof.max_overhang_deg,
        first_layers_mm=prof.first_layers_mm,
        max_bridge_mm=prof.max_bridge_mm,
        # Every candidate (at most 8, the current pose always among them) when seating, so the current pose is there.
        top_k=_ALL_CANDIDATES if seat else top_k,
    )
    suggestions = ranked[:top_k]
    if seat:
        chosen = next(o for o in ranked if o.tilt_from_current_deg == 0.0)
    elif index >= len(suggestions):
        raise ValueError(f"{src.name}: only {len(suggestions)} orientation suggestion(s); index {index} is out of range")
    else:
        chosen = suggestions[index]

    def _as_dict(o: Any) -> dict[str, Any]:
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

    result: dict[str, Any] = {
        "source": src.name,
        "out": None,
        "index": index,
        "seat": seat,
        "chosen": pose,
        "suggestions": [_as_dict(o) for o in suggestions],
    }
    if out_p is not None:
        m4 = np.asarray(pose["transform"], dtype=np.float64)
        moved = []
        for name, m in objects:
            mc = m.copy()
            mc.apply_transform(m4)
            moved.append((name, mc))
        out_p.parent.mkdir(parents=True, exist_ok=True)
        if out_p.suffix.lower() == ".3mf":
            write_3mf_objects(out_p, moved)  # keeps each object and its name; stdlib writer, no lxml
        else:
            merged = moved[0][1] if len(moved) == 1 else trimesh.util.concatenate([mc for _, mc in moved])
            merged.export(str(out_p))
        result["out"] = str(out_p.resolve())
    return result
