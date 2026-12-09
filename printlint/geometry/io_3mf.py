"""Strict STL/3MF/OBJ mesh loading and stdlib 3MF Core + Production Extension parser."""

from __future__ import annotations

import contextlib
import contextvars
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from pathlib import Path
from xml.sax.saxutils import quoteattr

import numpy as np
import trimesh

MAX_MESH_BYTES = 50 * 1024 * 1024  # 50 MiB safety cap
MAX_MESH_FACES = 500_000  # 500k triangle safety cap
MAX_3MF_XML_BYTES = 64 * 1024 * 1024  # 64 MiB decompressed XML safety cap
MAX_3MF_XML_ELEMENTS = 4_000_000  # pre-DOM XML tag cap (500k faces + vertices ~ 2M tags)
MAX_3MF_COMPONENT_DEPTH = 32  # guard against deeply nested component trees
MAX_3MF_COMPONENT_VISITS = 10_000  # guard against empty-node exponential fan-out
MAX_STEP_BYTES = 16 * 1024 * 1024  # STEP B-rep is far denser to mesh than STL bytes suggest
MAX_STEP_SECONDS = 120  # wall-clock limit for the isolated STEP import/tessellation child
MAX_STEP_MEMORY_BYTES = 6 * 1024 * 1024 * 1024  # RLIMIT_AS (virtual) for the STEP child process, Linux only

_DEFAULT_CAPS: dict[str, int] = {
    "MAX_MESH_BYTES": MAX_MESH_BYTES,
    "MAX_MESH_FACES": MAX_MESH_FACES,
    "MAX_3MF_XML_BYTES": MAX_3MF_XML_BYTES,
    "MAX_3MF_XML_ELEMENTS": MAX_3MF_XML_ELEMENTS,
    "MAX_3MF_COMPONENT_DEPTH": MAX_3MF_COMPONENT_DEPTH,
    "MAX_3MF_COMPONENT_VISITS": MAX_3MF_COMPONENT_VISITS,
    "MAX_STEP_BYTES": MAX_STEP_BYTES,
    "MAX_STEP_SECONDS": MAX_STEP_SECONDS,
    "MAX_STEP_MEMORY_BYTES": MAX_STEP_MEMORY_BYTES,
}

_3MF_UNIT_SCALE_MM: dict[str, float] = {
    "micron": 0.001,
    "millimeter": 1.0,
    "millimeters": 1.0,
    "centimeter": 10.0,
    "inch": 25.4,
    "foot": 304.8,
    "meter": 1000.0,
}


# Per-call cap overrides (e.g. ``--max-faces``); scoped so library callers and threads never leak raised caps.
_CAP_OVERRIDES: contextvars.ContextVar[dict[str, int] | None] = contextvars.ContextVar("printlint_cap_overrides", default=None)


@contextlib.contextmanager
def face_cap(max_faces: int | None) -> Iterator[None]:
    """Temporarily raise or lower ``MAX_MESH_FACES`` (and the XML caps that scale with it) for this call."""
    if max_faces is None:
        yield
        return
    if isinstance(max_faces, bool) or not isinstance(max_faces, int) or max_faces <= 0:
        raise ValueError(f"max_faces must be a positive integer, got {max_faces!r}")
    overrides = {
        "MAX_MESH_FACES": max_faces,
        # ~8 XML elements and ~160 bytes of XML per triangle (vertices included) in typical 3MF exports
        "MAX_3MF_XML_ELEMENTS": max(_DEFAULT_CAPS["MAX_3MF_XML_ELEMENTS"], 8 * max_faces),
        "MAX_3MF_XML_BYTES": max(_DEFAULT_CAPS["MAX_3MF_XML_BYTES"], 160 * max_faces),
        "MAX_MESH_BYTES": max(_DEFAULT_CAPS["MAX_MESH_BYTES"], 128 * max_faces),
    }
    token = _CAP_OVERRIDES.set(overrides)
    try:
        yield
    finally:
        _CAP_OVERRIDES.reset(token)


def _get_cap(name: str) -> int:
    """Resolve a safety cap via ``printlint.geometry`` so package-level monkeypatches take effect."""
    overrides = _CAP_OVERRIDES.get()
    if overrides is not None and name in overrides:
        return overrides[name]
    pkg = sys.modules.get("printlint.geometry")
    default = _DEFAULT_CAPS[name]
    if pkg is not None:
        pkg_val = getattr(pkg, name, default)
        if isinstance(pkg_val, (int, float)) and not isinstance(pkg_val, bool):
            if not math.isfinite(pkg_val):
                raise ValueError(f"{name} must be a finite cap, got {pkg_val!r}")
            coerced = int(pkg_val)
            if coerced != default:
                return coerced
    raw_local = globals()[name]
    if isinstance(raw_local, float) and not math.isfinite(raw_local):
        raise ValueError(f"{name} must be a finite cap, got {raw_local!r}")
    return int(raw_local)


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _unique_obj_name(raw_name: str, used: dict[str, int]) -> str:
    base = raw_name.strip() or "object"
    cnt = used.get(base, 0) + 1
    used[base] = cnt
    return base if cnt == 1 else f"{base}_{cnt}"


def _parse_3mf_transform(raw: str | None) -> np.ndarray:
    tf = np.eye(4, dtype=np.float64)
    if not raw:
        return tf
    parts = raw.split()
    if len(parts) != 12:
        raise ValueError(f"invalid 3MF transform (expected 12 values, got {len(parts)})")
    vals = np.array([float(x) for x in parts], dtype=np.float64)
    if not np.all(np.isfinite(vals)):
        raise ValueError("non-finite value in 3MF transform")
    tf[:3, :4] = vals.reshape((4, 3)).T
    return tf


def _attrib_path(attrib: dict[str, str]) -> str | None:
    for k, v in attrib.items():
        if _local_tag(k) == "path" and v:
            return v.lstrip("/").lower()
    return None


def _read_zip_limited(zf: zipfile.ZipFile, info: zipfile.ZipInfo, budget: int, archive_name: str, cap_bytes: int) -> bytes:
    """Read a ZIP member enforcing both header and actual decompressed byte caps."""
    if info.file_size > budget:
        raise ValueError(f"{archive_name}: decompressed 3MF XML exceeds {cap_bytes // (1024 * 1024)} MiB cap")
    with zf.open(info, "r") as fh:
        data = fh.read(budget + 1)
    if len(data) > budget:
        raise ValueError(f"{archive_name}: decompressed 3MF XML exceeds {cap_bytes // (1024 * 1024)} MiB cap")
    return data


def _load_3mf_objects_stdlib(path: Path) -> list[tuple[str, trimesh.Trimesh]]:
    """Parse a 3MF archive (Core + Production Extension) into named, transformed Trimesh objects using stdlib XML."""
    max_xml_bytes = _get_cap("MAX_3MF_XML_BYTES")
    max_xml_elements = _get_cap("MAX_3MF_XML_ELEMENTS")
    max_mesh_faces = _get_cap("MAX_MESH_FACES")
    max_component_depth = _get_cap("MAX_3MF_COMPONENT_DEPTH")
    max_component_visits = _get_cap("MAX_3MF_COMPONENT_VISITS")

    try:
        zf = zipfile.ZipFile(path, "r")
    except zipfile.BadZipFile as e:
        raise ValueError(f"{path.name}: invalid 3MF archive: {e}") from e

    with zf:
        entries: dict[str, zipfile.ZipInfo] = {
            info.filename.lstrip("/").lower(): info for info in zf.infolist() if not info.is_dir()
        }
        root_key = next((k for k in entries if k.endswith("3d/3dmodel.model")), None)
        if root_key is None:
            root_key = next((k for k in entries if k.endswith(".model")), None)
        if root_key is None:
            raise ValueError(f"{path.name}: no .model entry found inside 3MF archive")

        uncompressed_budget = max_xml_bytes
        parsed_models: dict[str, tuple[float, dict[str, dict[str, object]], list[tuple[str, str, np.ndarray, str | None]]]] = {}

        def parse_model(model_key: str) -> tuple[float, dict[str, dict[str, object]], list[tuple[str, str, np.ndarray, str | None]]]:
            nonlocal uncompressed_budget
            if model_key in parsed_models:
                return parsed_models[model_key]
            info = entries.get(model_key)
            if info is None:
                raise ValueError(f"{path.name}: missing referenced 3MF model '{model_key}'")
            raw_xml = _read_zip_limited(zf, info, uncompressed_budget, path.name, max_xml_bytes)
            uncompressed_budget -= len(raw_xml)
            if raw_xml.count(b"<") > max_xml_elements:
                raise ValueError(f"{path.name}: 3MF XML exceeds {max_xml_elements} element cap in {info.filename}")
            try:
                root_el = ET.fromstring(raw_xml)
            except ET.ParseError as e:
                raise ValueError(f"{path.name}: malformed 3MF XML in {info.filename}: {e}") from e

            unit = str(root_el.attrib.get("unit", "millimeter")).strip().lower()
            if unit not in _3MF_UNIT_SCALE_MM:
                raise ValueError(f"{path.name}: unsupported 3MF unit {unit!r} in {info.filename}")
            unit_scale = _3MF_UNIT_SCALE_MM[unit]
            objs: dict[str, dict[str, object]] = {}
            build_items: list[tuple[str, str, np.ndarray, str | None]] = []

            for child in root_el:
                ctag = _local_tag(child.tag)
                if ctag == "resources":
                    for res in child:
                        if _local_tag(res.tag) != "object":
                            continue
                        oid = res.attrib.get("id")
                        if not oid:
                            continue
                        obj_type = str(res.attrib.get("type", "model")).strip().lower()
                        obj_name = res.attrib.get("name")
                        mesh_data: tuple[np.ndarray, np.ndarray] | None = None
                        comps: list[tuple[str, str, np.ndarray]] = []
                        for sub in res:
                            stag = _local_tag(sub.tag)
                            if stag == "mesh":
                                v_coords: list[float] = []
                                f_idx: list[int] = []
                                try:
                                    for mchild in sub:
                                        mtag = _local_tag(mchild.tag)
                                        if mtag == "vertices":
                                            for v in mchild:
                                                if _local_tag(v.tag) == "vertex":
                                                    v_coords.append(float(v.attrib["x"]))
                                                    v_coords.append(float(v.attrib["y"]))
                                                    v_coords.append(float(v.attrib["z"]))
                                        elif mtag == "triangles":
                                            tri_count = 0
                                            for t in mchild:
                                                if _local_tag(t.tag) == "triangle":
                                                    tri_count += 1
                                                    if tri_count > max_mesh_faces:
                                                        raise ValueError(
                                                            f"{path.name} exceeds {max_mesh_faces} face cap (raise with --max-faces)"
                                                        )
                                                    f_idx.append(int(t.attrib["v1"]))
                                                    f_idx.append(int(t.attrib["v2"]))
                                                    f_idx.append(int(t.attrib["v3"]))
                                except KeyError as e:
                                    raise ValueError(
                                        f"{path.name}: malformed mesh data in object {oid}: missing attribute {e}"
                                    ) from e
                                except ValueError as e:
                                    if "face cap" in str(e):
                                        raise
                                    raise ValueError(
                                        f"{path.name}: malformed mesh data in object {oid}: {e}"
                                    ) from e
                                if v_coords and f_idx:
                                    verts = np.asarray(v_coords, dtype=np.float64).reshape((-1, 3))
                                    faces = np.asarray(f_idx, dtype=np.int64).reshape((-1, 3))
                                    if int(np.min(faces)) < 0 or int(np.max(faces)) >= len(verts):
                                        raise ValueError(f"{path.name}: out-of-range triangle vertex index in object {oid}")
                                    mesh_data = (verts, faces)
                            elif stag == "components":
                                for comp in sub:
                                    if _local_tag(comp.tag) != "component":
                                        continue
                                    cid = comp.attrib.get("objectid")
                                    if not cid:
                                        continue
                                    cpath = _attrib_path(comp.attrib) or model_key
                                    ctf = _parse_3mf_transform(comp.attrib.get("transform"))
                                    comps.append((cpath, cid, ctf))
                        objs[oid] = {
                            "type": obj_type,
                            "name": obj_name,
                            "mesh": mesh_data,
                            "components": comps,
                        }
                elif ctag == "build":
                    for item in child:
                        if _local_tag(item.tag) != "item":
                            continue
                        oid = item.attrib.get("objectid")
                        if not oid:
                            continue
                        ipath = _attrib_path(item.attrib) or model_key
                        itf = _parse_3mf_transform(item.attrib.get("transform"))
                        partnum = item.attrib.get("partnumber")
                        build_items.append((ipath, oid, itf, partnum))

            parsed_models[model_key] = (unit_scale, objs, build_items)
            return parsed_models[model_key]

        root_scale, root_objs, build_items = parse_model(root_key)
        if not build_items:
            build_items = [
                (root_key, oid, np.eye(4, dtype=np.float64), None)
                for oid, odef in root_objs.items()
                if odef["mesh"] is not None and odef["type"] not in ("support", "solidsupport")
            ]

        out: list[tuple[str, trimesh.Trimesh]] = []
        used_names: dict[str, int] = {}
        emitted_faces = 0
        visit_count = 0

        def emit_object(
            mkey: str,
            oid: str,
            acc_tf: np.ndarray,
            parent_label: str | None,
            is_root_item: bool,
            visiting: set[tuple[str, str]],
            depth: int = 0,
        ) -> None:
            nonlocal emitted_faces, visit_count
            if depth > max_component_depth:
                raise ValueError(f"{path.name}: 3MF component nesting exceeds {max_component_depth} levels")
            visit_count += 1
            if visit_count > max_component_visits:
                raise ValueError(f"{path.name}: 3MF component expansion exceeds {max_component_visits} nodes")
            node_key = (mkey, oid)
            if node_key in visiting:
                return
            m_scale, m_objs, _ = parse_model(mkey)
            odef = m_objs.get(oid)
            if odef is None or odef["type"] in ("support", "solidsupport"):
                return
            visiting.add(node_key)
            try:
                own_name = odef["name"] if isinstance(odef["name"], str) and odef["name"].strip() else None
                mesh_data = odef["mesh"]
                comps: list[tuple[str, str, np.ndarray]] = odef["components"]  # type: ignore[assignment]
                if isinstance(mesh_data, tuple):
                    verts, faces = mesh_data
                    emitted_faces += len(faces)
                    if emitted_faces > max_mesh_faces:
                        raise ValueError(f"{path.name} exceeds {max_mesh_faces} face cap ({emitted_faces} faces; raise with --max-faces)")
                    v_arr = verts.copy()
                    if abs(m_scale - root_scale) > 1e-12:
                        v_arr *= m_scale / root_scale
                    tm = trimesh.Trimesh(vertices=v_arr, faces=faces.copy(), process=False)
                    if not np.allclose(acc_tf, np.eye(4)):
                        tm.apply_transform(acc_tf)
                    if abs(root_scale - 1.0) > 1e-12:
                        tm.apply_scale(root_scale)
                    if is_root_item:
                        raw_label = parent_label or own_name or f"object_{oid}"
                    else:
                        raw_label = own_name or (f"{parent_label}_{oid}" if parent_label else f"object_{oid}")
                    out.append((_unique_obj_name(raw_label, used_names), tm))
                next_parent = own_name or parent_label
                for cpath, cid, ctf in comps:
                    emit_object(cpath, cid, acc_tf @ ctf, next_parent, False, visiting, depth + 1)
            finally:
                visiting.remove(node_key)

        for ipath, oid, itf, partnum in build_items:
            emit_object(ipath, oid, itf, partnum, True, set(), 0)

        return out


_XML_INVALID_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_3MF_CONTENT_TYPES = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
    "</Types>\n"
)
_3MF_RELS = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    '<Relationship Target="/3D/3dmodel.model" Id="rel0" '
    'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
    "</Relationships>\n"
)


def write_3mf_objects(path: Path, objects: list[tuple[str, trimesh.Trimesh]]) -> None:
    """Write named meshes as one 3MF Core package (millimetres, one build item per object), stdlib only.

    Slicers such as Bambu Studio and PrusaSlicer keep each object and its name; coordinates are written as-is with
    9 significant digits (float32 round-trips exactly). The package is written to a temporary file, then moved into place.
    """
    if not objects:
        raise ValueError("no objects to write")
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        '<metadata name="Application">printlint</metadata><resources>'
    ]
    for oid, (name, mesh) in enumerate(objects, start=1):
        verts = np.asarray(mesh.vertices, dtype=np.float64)
        faces = np.asarray(mesh.faces, dtype=np.int64)
        if len(faces) == 0 or len(verts) == 0:
            raise ValueError(f"object {name!r} has no triangles")
        if not np.all(np.isfinite(verts)):
            raise ValueError(f"object {name!r} has non-finite vertices")
        safe_name = _XML_INVALID_RE.sub("", name)  # XML 1.0 forbids most control characters, even escaped
        parts.append(f'<object id="{oid}" type="model" name={quoteattr(safe_name)}><mesh><vertices>')
        parts.extend(f'<vertex x="{x:.9g}" y="{y:.9g}" z="{z:.9g}"/>' for x, y, z in verts.tolist())
        parts.append("</vertices><triangles>")
        parts.extend(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in faces.tolist())
        parts.append("</triangles></mesh></object>")
    parts.append("</resources><build>")
    parts.extend(f'<item objectid="{oid}"/>' for oid in range(1, len(objects) + 1))
    parts.append("</build></model>\n")
    tmp = path.with_name(path.name + ".tmp")
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", _3MF_CONTENT_TYPES)
            zf.writestr("_rels/.rels", _3MF_RELS)
            zf.writestr("3D/3dmodel.model", "".join(parts))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def load_mesh_objects_strict(path: Path) -> list[tuple[str, trimesh.Trimesh]]:
    """Load an STL/3MF/OBJ (or optional STEP/STP) file preserving named scene objects with transforms applied.

    Enforces the 50 MiB file cap, 500k total face cap across all objects, finite vertices,
    and per-object merge_vertices(merge_tex=False, merge_norm=False) without silent repair.
    """
    if path.suffix.lower() in (".step", ".stp"):  # spec.CAD_SUFFIXES (not imported: geometry must not depend on spec)
        from .io_step import load_step_objects_strict

        return load_step_objects_strict(path)

    max_mesh_bytes = _get_cap("MAX_MESH_BYTES")
    max_mesh_faces = _get_cap("MAX_MESH_FACES")

    st = path.stat()
    if st.st_size > max_mesh_bytes:
        raise ValueError(f"{path.name} exceeds {max_mesh_bytes // (1024 * 1024)} MiB cap ({st.st_size} bytes)")

    raw_objects: list[tuple[str, trimesh.Trimesh]] = []
    if path.suffix.lower() == ".3mf":
        raw_objects = _load_3mf_objects_stdlib(path)
    else:
        loaded = trimesh.load(str(path), process=False)
        if isinstance(loaded, trimesh.Scene):
            used_names: dict[str, int] = {}
            for node_name in loaded.graph.nodes_geometry:
                transform, geom_name = loaded.graph[node_name]
                geom = loaded.geometry.get(geom_name)
                if not isinstance(geom, trimesh.Trimesh) or len(geom.faces) == 0:
                    continue
                m = geom.copy()
                m.apply_transform(transform)
                label = str(node_name or geom_name or path.stem)
                raw_objects.append((_unique_obj_name(label, used_names), m))
            if not raw_objects:
                dumped = loaded.dump()
                if isinstance(dumped, trimesh.Trimesh):
                    dumped = [dumped]
                for idx, g in enumerate(dumped):
                    if isinstance(g, trimesh.Trimesh) and len(g.faces) > 0:
                        label = str(g.metadata.get("node") or g.metadata.get("name") or f"{path.stem}_{idx + 1}")
                        raw_objects.append((_unique_obj_name(label, used_names), g))
        elif isinstance(loaded, trimesh.Trimesh):
            raw_objects = [(path.stem, loaded)]
        else:
            raise ValueError(f"{path.name} did not load as a mesh ({type(loaded).__name__})")

    objects: list[tuple[str, trimesh.Trimesh]] = []
    total_faces = 0
    for name, mesh in raw_objects:
        if len(mesh.faces) == 0 or len(mesh.vertices) == 0:
            continue
        total_faces += len(mesh.faces)
        if total_faces > max_mesh_faces:
            raise ValueError(f"{path.name} exceeds {max_mesh_faces} face cap ({total_faces} faces; raise with --max-faces)")
        if not np.all(np.isfinite(mesh.vertices)):
            raise ValueError(f"{path.name} contains non-finite (NaN/Inf) vertices")
        mesh.merge_vertices(merge_tex=False, merge_norm=False)
        objects.append((name, mesh))

    if not objects:
        raise ValueError(f"{path.name} contains no mesh geometry")
    return objects


def load_mesh_strict(path: Path) -> trimesh.Trimesh:
    """Load an STL/3MF/OBJ/STEP mesh without silent auto-repair, enforcing size and triangle caps."""
    objects = load_mesh_objects_strict(path)
    if len(objects) == 1:
        return objects[0][1]
    combined = trimesh.util.concatenate([m for _, m in objects])
    assert isinstance(combined, trimesh.Trimesh)
    return combined
