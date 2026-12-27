"""Optional STEP (.step/.stp) B-rep CAD loader via build123d, isolated in a resource-limited child process."""

from __future__ import annotations

import importlib.util
import json
import math
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import numpy as np
import trimesh

from .io_3mf import _get_cap, _unique_obj_name

# Chord error is bounded by the absolute linear deflection; the angular term only adds refinement on small arcs,
# and finer values multiply OCCT meshing memory on hole-dense plates (0.2 rad: 2.8 GB RSS vs 1.0 GB at 0.5 rad).
DEFAULT_ANGULAR_DEFLECTION_RAD = 0.5
_INSTALL_HINT = "STEP/STP support requires optional 'cad' dependencies — install with: pip install 'printlint[cad]'"


def _cad_extra_importable() -> bool:
    """True when build123d looks importable (respects ``sys.modules['build123d'] = None`` blocking)."""
    if "build123d" in sys.modules:
        return sys.modules["build123d"] is not None
    try:
        return importlib.util.find_spec("build123d") is not None
    except (ImportError, ValueError):
        return False


# RLIMIT_AS is applied only on Linux: macOS does not enforce it and Windows has no equivalent.
MEMORY_LIMIT_ENFORCED = sys.platform.startswith("linux")


def _worker_argv() -> list[str]:
    # Run by file path with -P (no script dir on sys.path) so the child never imports the printlint package
    # (trimesh/manifold) or anything planted next to the worker; it needs only numpy + build123d/OCP.
    return [sys.executable, "-P", str(Path(__file__).with_name("_step_worker.py"))]


def _worker_env() -> dict[str, str]:
    env = dict(os.environ)
    # Parallel BRepMesh threads otherwise each reserve glibc malloc arenas, and idle OpenBLAS/OpenMP pools scale
    # with core count (~83 MB each); both inflate the RLIMIT_AS footprint before any meshing happens.
    env.setdefault("MALLOC_ARENA_MAX", "2")
    env.setdefault("OPENBLAS_NUM_THREADS", "1")
    env.setdefault("OMP_NUM_THREADS", "1")
    return env


def _run_step_worker(path: Path, linear_mm: float, angular_rad: float, max_faces: int) -> list[tuple[str, np.ndarray, np.ndarray]]:
    timeout_s = _get_cap("MAX_STEP_SECONDS")
    max_memory = _get_cap("MAX_STEP_MEMORY_BYTES") if MEMORY_LIMIT_ENFORCED else 0

    with tempfile.TemporaryDirectory(prefix="printlint-step-") as td:
        out_npz = Path(td) / "mesh.npz"
        err_txt = Path(td) / "error.txt"
        log_txt = Path(td) / "stderr.txt"
        argv = [
            *_worker_argv(),
            str(path.resolve()),
            str(out_npz),
            str(err_txt),
            repr(float(linear_mm)),
            repr(float(angular_rad)),
            str(int(max_faces)),
            str(int(max_memory)),
        ]
        with open(log_txt, "wb") as log_fh:
            try:
                proc = subprocess.run(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=log_fh,
                    cwd=td,
                    env=_worker_env(),
                    timeout=timeout_s,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                raise ValueError(f"{path.name}: STEP import/tessellation exceeded {timeout_s} s time limit") from None

        if proc.returncode == 3 and err_txt.exists():
            raise ValueError(f"{path.name}: {err_txt.read_text(encoding='utf-8', errors='replace').strip()}")
        if proc.returncode != 0 or not out_npz.exists():
            tail_bytes = 400
            with log_txt.open("rb") as log:
                size = log.seek(0, os.SEEK_END)
                log.seek(max(0, size - tail_bytes))
                tail = log.read(tail_bytes).decode("utf-8", errors="replace").strip().splitlines()
            detail = f": {tail[-1]}" if tail else ""
            limit = f" or exceeded the {max_memory // (1024 * 1024)} MiB memory limit" if max_memory else ""
            raise ValueError(f"{path.name}: STEP loader crashed{limit} (exit {proc.returncode}){detail}")

        with np.load(out_npz, allow_pickle=False) as data:
            names = json.loads(str(data["names"]))
            if not isinstance(names, list):
                raise ValueError(f"{path.name}: malformed STEP worker output")
            return [(str(n), np.asarray(data[f"v{i}"]), np.asarray(data[f"f{i}"])) for i, n in enumerate(names)]


def load_step_objects_strict(path: Path, *, tolerance_mm: float = 0.05) -> list[tuple[str, trimesh.Trimesh]]:
    """Load a STEP (.step/.stp) B-rep CAD file into named, strictly validated Trimesh objects.

    ``tolerance_mm`` is an absolute chord deviation in millimetres. Import and tessellation run in a child
    process bounded by ``MAX_STEP_SECONDS`` and, on Linux, ``MAX_STEP_MEMORY_BYTES`` (``RLIMIT_AS``), after a
    ``MAX_STEP_BYTES`` size check; ``MAX_MESH_FACES`` is enforced on triangle counts before any arrays are built.
    Requires optional ``build123d`` (``pip install 'printlint[cad]'``).
    """
    if not math.isfinite(tolerance_mm) or tolerance_mm <= 0.0:
        raise ValueError(f"tolerance_mm must be a positive finite number, got {tolerance_mm!r}")

    max_bytes = min(_get_cap("MAX_MESH_BYTES"), _get_cap("MAX_STEP_BYTES"))
    max_mesh_faces = _get_cap("MAX_MESH_FACES")

    st = path.stat()
    if st.st_size > max_bytes:
        raise ValueError(f"{path.name} exceeds {max_bytes / (1024 * 1024):g} MiB STEP cap ({st.st_size} bytes)")

    if not _cad_extra_importable():
        raise ValueError(f"{path.name}: {_INSTALL_HINT}")

    raw = _run_step_worker(path, tolerance_mm, DEFAULT_ANGULAR_DEFLECTION_RAD, max_mesh_faces)

    objects: list[tuple[str, trimesh.Trimesh]] = []
    used_names: dict[str, int] = {}
    total_faces = 0
    single_solid = len(raw) == 1

    for idx, (raw_label, verts, faces) in enumerate(raw, start=1):
        if verts.ndim != 2 or verts.shape[1] != 3 or faces.ndim != 2 or faces.shape[1] != 3:
            raise ValueError(f"{path.name}: malformed tessellation output for STEP solid {idx}")
        if len(faces) == 0 or len(verts) == 0:
            continue
        total_faces += len(faces)
        if total_faces > max_mesh_faces:
            raise ValueError(f"{path.name} exceeds {max_mesh_faces} face cap ({total_faces} faces; raise with --max-faces)")
        if not np.all(np.isfinite(verts)):
            raise ValueError(f"{path.name} contains non-finite (NaN/Inf) vertices")
        if int(np.min(faces)) < 0 or int(np.max(faces)) >= len(verts):
            raise ValueError(f"{path.name}: out-of-range triangle vertex index in STEP solid {idx}")

        mesh = trimesh.Trimesh(vertices=verts.astype(np.float64), faces=faces.astype(np.int64), process=False)
        mesh.merge_vertices(merge_tex=False, merge_norm=False)
        # OCCT emits collapsed triangles at surface poles (e.g. a spherical cap's apex). They are our own
        # tessellation artifacts, not user geometry, and would otherwise leave a non-manifold fan at the pole.
        keep = mesh.nondegenerate_faces()
        if not bool(np.all(keep)):
            mesh.update_faces(keep)
            mesh.remove_unreferenced_vertices()
        if len(mesh.faces) == 0:
            continue

        name = (raw_label or path.stem) if single_solid else _unique_obj_name(raw_label or f"{path.stem}_{idx}", used_names)
        objects.append((name, mesh))

    if not objects:
        raise ValueError(f"{path.name} contains no mesh geometry")
    return objects
