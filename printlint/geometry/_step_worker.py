"""Child-process STEP worker: import + tessellate a STEP file in isolation.

Run only by :func:`printlint.geometry.io_step.load_step_objects_strict`, which applies a wall-clock
timeout and an address-space limit so a hostile or pathological B-rep cannot hang or kill the parent
(CLI ``--json`` or MCP stdio). OCCT console output stays in this process and never reaches the parent's stdout.

Usage: ``python -P _step_worker.py <step> <out.npz> <err.txt> <linear_mm> <angular_rad> <max_faces> <max_memory_bytes>``
(``max_memory_bytes`` 0 = no RLIMIT_AS). Self-contained: imports nothing from printlint.

Exit codes: 0 = success (``out.npz`` written); 3 = clean failure (message in ``err.txt``); anything else = crash.
"""

from __future__ import annotations

import json
import sys
from typing import Any

EXIT_OK = 0
EXIT_CLEAN_FAILURE = 3

_GENERIC_STEP_LABELS = frozenset({"", "SOLID", "COMPOUND", "SHELL", "SHAPE", "NONE"})


class StepWorkerError(Exception):
    """A clean, user-facing STEP failure reported back to the parent."""


def _clean_step_label(obj: Any) -> str:
    raw = getattr(obj, "label", "")
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    return "" if cleaned.upper() in _GENERIC_STEP_LABELS else cleaned


def _extract_labeled_solids(loaded: Any) -> list[tuple[str, Any]]:
    """Return (label, solid) pairs in world coordinates, keeping XDE assembly labels."""
    labeled: list[tuple[str, Any]] = []
    for leaf in getattr(loaded, "leaves", None) or ():
        leaf_label = _clean_step_label(leaf)
        target_shape = leaf
        parent = getattr(leaf, "parent", None)
        if parent is not None:
            parent_gl = getattr(parent, "global_location", None)
            if parent_gl is not None and hasattr(leaf, "moved"):
                target_shape = leaf.moved(parent_gl)
        for sol in target_shape.solids():
            labeled.append((_clean_step_label(sol) or leaf_label, sol))

    if not labeled:
        root_label = _clean_step_label(loaded)
        raw_solids = list(loaded.solids())
        for sol in raw_solids:
            labeled.append((_clean_step_label(sol) or (root_label if len(raw_solids) == 1 else ""), sol))
    return labeled


def _tessellate_solids(
    labeled: list[tuple[str, Any]], linear_mm: float, angular_rad: float, max_faces: int
) -> tuple[list[str], list[Any], list[Any]]:
    """Mesh every solid with an absolute deflection, enforcing the face cap before building arrays."""
    import numpy as np
    from OCP.BRep import BRep_Tool
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS

    # OCP renamed static methods across releases (``Face_s`` → ``Face``, ``Triangulation_s`` → ``Triangulation``).
    to_face = getattr(TopoDS, "Face_s", None) or TopoDS.Face
    triangulation = getattr(BRep_Tool, "Triangulation_s", None) or BRep_Tool.Triangulation

    # Pass 1: mesh (isRelative=False → linear_mm is a true millimetre chord deviation) and count triangles.
    total_faces = 0
    for _label, solid in labeled:
        BRepMesh_IncrementalMesh(solid.wrapped, linear_mm, False, angular_rad, True)
        exp = TopExp_Explorer(solid.wrapped, TopAbs_FACE)
        while exp.More():
            poly = triangulation(to_face(exp.Current()), TopLoc_Location())
            if poly is not None:
                total_faces += poly.NbTriangles()
                if total_faces > max_faces:
                    raise StepWorkerError(f"exceeds {max_faces} face cap (>{total_faces} faces after tessellation)")
            exp.Next()

    # Pass 2: extract world-space vertices and outward-wound triangles.
    names: list[str] = []
    verts_out: list[Any] = []
    faces_out: list[Any] = []
    for label, solid in labeled:
        v_chunks: list[Any] = []
        f_chunks: list[Any] = []
        offset = 0
        exp = TopExp_Explorer(solid.wrapped, TopAbs_FACE)
        while exp.More():
            face = to_face(exp.Current())
            loc = TopLoc_Location()
            poly = triangulation(face, loc)
            exp.Next()
            if poly is None:
                continue
            trsf = loc.Transformation()
            n_nodes = poly.NbNodes()
            pts = np.empty((n_nodes, 3), dtype=np.float64)
            for i in range(1, n_nodes + 1):
                p = poly.Node(i).Transformed(trsf)
                pts[i - 1] = (p.X(), p.Y(), p.Z())
            n_tris = poly.NbTriangles()
            tris = np.empty((n_tris, 3), dtype=np.int64)
            for i in range(1, n_tris + 1):
                t = poly.Triangle(i)
                tris[i - 1] = (t.Value(1), t.Value(2), t.Value(3))
            tris -= 1
            if face.Orientation() == TopAbs_REVERSED:
                tris = tris[:, [0, 2, 1]]
            v_chunks.append(pts)
            f_chunks.append(tris + offset)
            offset += n_nodes
        if not f_chunks:
            continue
        names.append(label)
        verts_out.append(np.concatenate(v_chunks))
        faces_out.append(np.concatenate(f_chunks))
    return names, verts_out, faces_out


def run(step_path: str, out_path: str, linear_mm: float, angular_rad: float, max_faces: int) -> None:
    try:
        import build123d
    except ModuleNotFoundError as e:
        raise StepWorkerError(
            "STEP/STP support requires optional 'cad' dependencies — install with: pip install 'printlint[cad]'"
        ) from e
    except ImportError as e:
        raise StepWorkerError(f"build123d is installed but failed to import: {e}") from e

    import numpy as np

    try:
        loaded = build123d.import_step(step_path)
    except Exception as e:
        raise StepWorkerError(f"failed to load STEP file: {e}") from e

    try:
        labeled = _extract_labeled_solids(loaded)
    except Exception as e:
        raise StepWorkerError(f"failed to extract STEP solids: {e}") from e
    if not labeled:
        raise StepWorkerError("STEP file is unreadable or contains no 3D solids")

    try:
        names, verts, faces = _tessellate_solids(labeled, linear_mm, angular_rad, max_faces)
    except StepWorkerError:
        raise
    except Exception as e:
        raise StepWorkerError(f"failed to tessellate STEP solids: {e}") from e

    arrays: dict[str, Any] = {"names": np.asarray(json.dumps(names))}
    for i, (v, f) in enumerate(zip(verts, faces, strict=True)):
        arrays[f"v{i}"] = v
        arrays[f"f{i}"] = f
    with open(out_path, "wb") as fh:
        np.savez(fh, **arrays)


def _apply_memory_limit(max_memory_bytes: int) -> None:
    """Cap address space (and disable core dumps) before numpy/OCP are imported.

    POSIX only: Windows has no ``resource`` module, so the parent passes 0 there and only the time limit applies.
    """
    if max_memory_bytes <= 0 or sys.platform == "win32":
        return
    import resource

    for rlim, value in ((resource.RLIMIT_AS, max_memory_bytes), (resource.RLIMIT_CORE, 0)):
        try:
            resource.setrlimit(rlim, (value, value))
        except (ValueError, OSError):
            pass


def main(argv: list[str]) -> int:
    if len(argv) != 7:
        print(
            "usage: _step_worker <step> <out.npz> <err.txt> <linear_mm> <angular_rad> <max_faces> <max_memory_bytes>",
            file=sys.stderr,
        )
        return 2
    step_path, out_path, err_path, linear_s, angular_s, max_faces_s, max_memory_s = argv
    _apply_memory_limit(int(max_memory_s))
    try:
        run(step_path, out_path, float(linear_s), float(angular_s), int(max_faces_s))
    except StepWorkerError as e:
        msg = str(e)
    except MemoryError:
        msg = "STEP import/tessellation exceeded the memory limit"
    else:
        return EXIT_OK
    with open(err_path, "w", encoding="utf-8") as fh:
        fh.write(msg)
    return EXIT_CLEAN_FAILURE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
