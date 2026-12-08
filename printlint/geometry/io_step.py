"""Optional STEP (.step/.stp) B-rep CAD loader via build123d (lazy-imported)."""

from __future__ import annotations

import math
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import numpy as np
import trimesh

from .io_3mf import _get_cap, _unique_obj_name

_GENERIC_STEP_LABELS = frozenset({"", "SOLID", "COMPOUND", "SHELL", "SHAPE", "NONE"})


@contextmanager
def _silence_occt_messenger() -> Iterator[None]:
    """Suppress OCCT C++ stdout error banners during import_step so JSON/MCP stdout stays clean."""
    messenger: Any = None
    saved_printers: list[Any] = []
    try:
        from OCP.Message import Message

        messenger = Message.DefaultMessenger_s()
        printers = messenger.Printers()
        saved_printers = [printers.Value(i) for i in range(1, printers.Length() + 1)]
        for pr in saved_printers:
            messenger.RemovePrinters(pr.DynamicType())
    except Exception:
        messenger = None
        saved_printers = []
    try:
        yield
    finally:
        if messenger is not None:
            for pr in saved_printers:
                try:
                    messenger.AddPrinter(pr)
                except Exception:
                    pass


def _clean_step_label(obj: Any) -> str:
    raw = getattr(obj, "label", "")
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    return "" if cleaned.upper() in _GENERIC_STEP_LABELS else cleaned


def _extract_labeled_solids(loaded: Any) -> list[tuple[str, Any]]:
    """Extract (label, solid) pairs in world coordinates while preserving XDE assembly labels."""
    labeled: list[tuple[str, Any]] = []
    leaves = getattr(loaded, "leaves", None)
    if leaves:
        for leaf in leaves:
            leaf_label = _clean_step_label(leaf)
            target_shape = leaf
            parent = getattr(leaf, "parent", None)
            if parent is not None:
                parent_gl = getattr(parent, "global_location", None)
                if parent_gl is not None and hasattr(leaf, "moved"):
                    target_shape = leaf.moved(parent_gl)
            for sol in target_shape.solids():
                sol_label = _clean_step_label(sol) or leaf_label
                labeled.append((sol_label, sol))

    if not labeled:
        root_label = _clean_step_label(loaded)
        raw_solids = list(loaded.solids())
        for sol in raw_solids:
            sol_label = _clean_step_label(sol) or (root_label if len(raw_solids) == 1 else "")
            labeled.append((sol_label, sol))

    return labeled


def load_step_objects_strict(path: Path, *, tolerance_mm: float = 0.05) -> list[tuple[str, trimesh.Trimesh]]:
    """Load a STEP (.step/.stp) B-rep CAD file into named, strictly validated Trimesh objects.

    Lazy-imports optional ``build123d`` (installed via ``pip install 'printlint[cad]'``).
    Enforces ``MAX_MESH_BYTES`` before reading and ``MAX_MESH_FACES`` before constructing each mesh.
    """
    if not math.isfinite(tolerance_mm) or tolerance_mm <= 0.0:
        raise ValueError(f"tolerance_mm must be a positive finite number, got {tolerance_mm!r}")

    max_mesh_bytes = _get_cap("MAX_MESH_BYTES")
    max_mesh_faces = _get_cap("MAX_MESH_FACES")

    st = path.stat()
    if st.st_size > max_mesh_bytes:
        raise ValueError(f"{path.name} exceeds {max_mesh_bytes // (1024 * 1024)} MiB cap ({st.st_size} bytes)")

    try:
        import build123d
    except ImportError as e:
        raise ValueError(
            f"{path.name}: STEP/STP support requires optional 'cad' dependencies — "
            "install with: pip install 'printlint[cad]'"
        ) from e

    try:
        with _silence_occt_messenger():
            loaded = build123d.import_step(str(path))
    except Exception as e:
        raise ValueError(f"{path.name}: failed to load STEP file: {e}") from e

    try:
        labeled_solids = _extract_labeled_solids(loaded)
    except Exception as e:
        raise ValueError(f"{path.name}: failed to extract STEP solids: {e}") from e

    if not labeled_solids:
        raise ValueError(f"{path.name}: STEP file contains no 3D solids")

    objects: list[tuple[str, trimesh.Trimesh]] = []
    used_names: dict[str, int] = {}
    total_faces = 0
    single_solid = len(labeled_solids) == 1

    for idx, (raw_label, solid) in enumerate(labeled_solids, start=1):
        try:
            verts_raw, tris_raw = solid.tessellate(tolerance_mm)
        except Exception as e:
            raise ValueError(f"{path.name}: failed to tessellate STEP solid {idx}: {e}") from e

        n_tris = len(tris_raw)
        if n_tris == 0 or len(verts_raw) == 0:
            continue

        total_faces += n_tris
        if total_faces > max_mesh_faces:
            raise ValueError(f"{path.name} exceeds {max_mesh_faces} face cap ({total_faces} faces)")

        verts = np.asarray([(float(v.X), float(v.Y), float(v.Z)) for v in verts_raw], dtype=np.float64)
        faces = np.asarray(tris_raw, dtype=np.int64)
        if verts.ndim != 2 or verts.shape[1] != 3 or faces.ndim != 2 or faces.shape[1] != 3:
            raise ValueError(f"{path.name}: malformed tessellation output for STEP solid {idx}")
        if not np.all(np.isfinite(verts)):
            raise ValueError(f"{path.name} contains non-finite (NaN/Inf) vertices")
        if int(np.min(faces)) < 0 or int(np.max(faces)) >= len(verts):
            raise ValueError(f"{path.name}: out-of-range triangle vertex index in STEP solid {idx}")

        mesh = trimesh.Trimesh(vertices=verts, faces=faces, process=False)
        if len(mesh.faces) == 0 or len(mesh.vertices) == 0:
            continue
        mesh.merge_vertices(merge_tex=False, merge_norm=False)

        if single_solid:
            name = raw_label or path.stem
        else:
            name = _unique_obj_name(raw_label or f"{path.stem}_{idx}", used_names)
        objects.append((name, mesh))

    if not objects:
        raise ValueError(f"{path.name} contains no mesh geometry")
    return objects
