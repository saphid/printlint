"""Deterministic headless Z-buffered 8-view contact-sheet renderer for STLs, 3MFs, and G-code.

Pure-NumPy per-pixel software Z-buffer rasterizer with Pillow output (zero OpenGL, zero display server,
zero matplotlib). Includes exact half-space Mid-X / Mid-Y cutaways, Bottom Bed view, and side-by-side
Print-Plate + Assembled + Exploded views so closed multi-part boxes never hide their interiors.
"""

from __future__ import annotations

import json
import math
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import trimesh
from PIL import Image, ImageDraw, ImageFont

from .gcode import GcodeAnalysis, parse_gcode
from .geometry import load_mesh_objects_strict
from .spec import Instance, is_gcode_path, load_submission

_Font = ImageFont.ImageFont | ImageFont.FreeTypeFont

PALETTE: list[tuple[float, float, float]] = [
    (0.24, 0.72, 0.94),  # sky blue
    (0.95, 0.62, 0.14),  # amber
    (0.18, 0.78, 0.56),  # emerald
    (0.68, 0.54, 0.96),  # violet
    (0.94, 0.44, 0.68),  # rose
    (0.56, 0.82, 0.32),  # lime
]


_MARKER_RGB: dict[str, tuple[int, int, int]] = {"error": (239, 68, 68), "warning": (250, 204, 21)}
_MARKER_NAMES = {
    "P004": "floating body",
    "P005": "unsupported overhang",
    "P006": "thin wall",
    "P007": "floating layer",
    "P008": "fragile section",
    "P009": "narrow gap",
    "G001": "outside printable area",
    "G003": "unsupported path",
    "G007": "non-planar move",
    "G009": "fan exposure",
    "G013": "missing brim",
    "sweep_clearance": "movement clearance",
}
MAX_MARKERS = 24


@dataclass(frozen=True)
class Marker:
    """A failing finding's location to overlay on a render (coordinates in the checked file's frame)."""

    rule: str
    severity: str
    part: str | None
    location: tuple[float, float, float]


def markers_from_findings(findings: Iterable[Any], *, limit: int | None = MAX_MARKERS) -> list[Marker]:
    """Collect failing, located findings (``Finding`` objects or ``check --json`` finding dicts) as overlay markers.

    Errors sort first; ``limit`` caps the list (``None`` keeps all, so callers can filter before capping).
    """
    out: list[Marker] = []
    seen: set[tuple[str, str | None, tuple[float, float, float]]] = set()
    for f in findings:
        get = f.get if isinstance(f, Mapping) else (lambda k, _f=f: getattr(_f, k, None))
        loc = get("location")
        if get("ok") or loc is None:
            continue
        try:
            xyz = (float(loc[0]), float(loc[1]), float(loc[2]))
        except (TypeError, ValueError, IndexError):
            continue
        if not all(math.isfinite(v) for v in xyz):
            continue
        rule = str(get("rule") or "?")
        raw_part = get("part")
        part = str(raw_part) if raw_part is not None else None
        if (rule, part, xyz) in seen:
            continue
        seen.add((rule, part, xyz))
        sev = "error" if get("severity") == "error" else "warning"
        out.append(Marker(rule, sev, part, xyz))
    out.sort(key=lambda m: (m.severity != "error", m.rule))
    return out if limit is None else out[:limit]


def load_report_findings(path: str | Path) -> list[Any]:
    """Findings list from a saved ``check --json`` report (for ``render --annotate``)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    findings = data.get("findings") if isinstance(data, dict) else data
    if not isinstance(findings, list):
        raise ValueError(f"{path}: expected a `check --json` report with a findings list")
    return [f for f in findings if isinstance(f, dict)]


def _draw_markers(
    draw: ImageDraw.ImageDraw,
    points: list[tuple[Marker, np.ndarray]],
    *,
    view_from: tuple[float, float, float],
    up_hint: tuple[float, float, float],
    center: np.ndarray,
    scale: float,
    origin: tuple[int, int],
    size: tuple[int, int],
) -> None:
    """Project world-space markers with the panel's orthographic camera and draw a ringed dot + rule id."""
    right, up, _ = _camera_basis(np.array(view_from), np.array(up_hint))
    pw, ph = size
    cx_px, cy_px = 0.5 * (pw - 1), 0.5 * (ph - 1)
    # Markers that land within a few pixels share one dot and one combined label.
    spots: dict[tuple[int, int], tuple[float, float, str, list[str]]] = {}
    for mk, world in points:
        rel = world - center
        u = float(rel @ right) * scale + cx_px
        v = float(-(rel @ up)) * scale + cy_px
        if not (0.0 <= u < pw and 0.0 <= v < ph):
            continue
        key = (int(u // 8), int(v // 8))
        if key in spots:
            su, sv, sev, rules = spots[key]
            if mk.rule not in rules:
                rules.append(mk.rule)
            spots[key] = (su, sv, "error" if "error" in (sev, mk.severity) else sev, rules)
        else:
            spots[key] = (u, v, mk.severity, [mk.rule])
    for u, v, sev, rules in spots.values():
        x, y = origin[0] + u, origin[1] + v
        col = _MARKER_RGB[sev]
        draw.ellipse([x - 7, y - 7, x + 7, y + 7], outline=(255, 255, 255), width=2)
        draw.ellipse([x - 4, y - 4, x + 4, y + 4], fill=col)
        text = ",".join(rules)
        tx, ty = x + 10, y - 6
        bbox = draw.textbbox((tx, ty), text)
        draw.rectangle([bbox[0] - 2, bbox[1] - 1, bbox[2] + 2, bbox[3] + 1], fill=(11, 15, 23))
        draw.text((tx, ty), text, fill=col)


def _draw_header(
    draw: ImageDraw.ImageDraw, header: str, markers: list[Marker], pad: int, blind: bool, *, top: int = 14, font: _Font | None = None
) -> None:
    color = (226, 232, 240)
    counts: dict[str, int] = {}
    for mk in markers:
        counts[mk.rule] = counts.get(mk.rule, 0) + 1
    labels = []
    for rule, count in counts.items():
        label = f"{rule} {_MARKER_NAMES[rule]}" if not blind and rule in _MARKER_NAMES else rule
        labels.append(f"{label} x{count}" if count > 1 else label)
    if labels:
        key = "Markers: " + ", ".join(labels)
        if blind:
            header += "  |  " + key
        else:
            draw.text((pad, 31), key, fill=color)
    draw.text((pad, top), header, fill=color, font=font)


def _front_views(*, blind: bool, gcode: bool) -> list[tuple[str, tuple[float, float, float], tuple[float, float, float]]]:
    """Look from low Y so low X is left. Preserve the original cameras for blinded comparisons."""
    front_y = 1.0 if blind else -1.0
    front, rear = ("+Y", "-Y") if blind else ("-Y", "+Y")
    height = 0.58 if gcode else 0.62
    up = (0.0, 0.0, 1.0)
    return [
        (f"Iso Front ({front} 3/4)", (0.65, front_y, height), up),
        (f"Iso Rear ({rear} 3/4)", (-0.65, -front_y, height), up),
        ("Front Elevation" if gcode and blind else f"Front Elevation ({front})", (0.0, front_y, 0.06), up),
    ]


def _camera_basis(view_from: np.ndarray, up_hint: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    fwd = np.asarray(view_from, dtype=np.float64)
    fwd /= max(float(np.linalg.norm(fwd)), 1e-9)
    up_h = np.asarray(up_hint, dtype=np.float64)
    right = np.cross(up_h, fwd)
    rn = float(np.linalg.norm(right))
    if rn < 1e-6:
        up_h = np.array([0.0, 1.0, 0.0], dtype=np.float64)
        right = np.cross(up_h, fwd)
        rn = float(np.linalg.norm(right))
    right /= max(rn, 1e-9)
    up = np.cross(fwd, right)
    up /= max(float(np.linalg.norm(up)), 1e-9)
    return right, up, fwd


def _clip_mesh_halfspace(
    V: np.ndarray,
    F: np.ndarray,
    N: np.ndarray,
    axis: int,
    cut_val: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Exact half-space triangle clip keeping `coord[axis] <= cut_val`."""
    tris = V[F]
    d = tris[:, :, axis] - cut_val
    inside = d <= 1e-5
    cnt = inside.sum(axis=1)

    keep_all = cnt == 3
    out_tris = [tris[keep_all]]
    out_norms = [N[keep_all]]

    m1 = cnt == 1
    if np.any(m1):
        t1, d1, in1, n1 = tris[m1], d[m1], inside[m1], N[m1]
        i0 = np.argmax(in1, axis=1)
        idx = np.arange(len(t1))
        p0, p1, p2 = t1[idx, i0], t1[idx, (i0 + 1) % 3], t1[idx, (i0 + 2) % 3]
        v0, v1, v2 = d1[idx, i0], d1[idx, (i0 + 1) % 3], d1[idx, (i0 + 2) % 3]
        a01 = (-v0 / np.where(np.abs(v1 - v0) > 1e-9, v1 - v0, 1.0))[:, None]
        a02 = (-v0 / np.where(np.abs(v2 - v0) > 1e-9, v2 - v0, 1.0))[:, None]
        out_tris.append(np.stack([p0, p0 + a01 * (p1 - p0), p0 + a02 * (p2 - p0)], axis=1))
        out_norms.append(n1)

    m2 = cnt == 2
    if np.any(m2):
        t2, d2, in2, n2 = tris[m2], d[m2], inside[m2], N[m2]
        o0 = np.argmin(in2, axis=1)
        idx = np.arange(len(t2))
        po, p1, p2 = t2[idx, o0], t2[idx, (o0 + 1) % 3], t2[idx, (o0 + 2) % 3]
        vo, v1, v2 = d2[idx, o0], d2[idx, (o0 + 1) % 3], d2[idx, (o0 + 2) % 3]
        a1 = (-vo / np.where(np.abs(v1 - vo) > 1e-9, v1 - vo, 1.0))[:, None]
        a2 = (-vo / np.where(np.abs(v2 - vo) > 1e-9, v2 - vo, 1.0))[:, None]
        q1 = po + a1 * (p1 - po)
        q2 = po + a2 * (p2 - po)
        out_tris.append(np.stack([q1, p1, p2], axis=1))
        out_norms.append(n2)
        out_tris.append(np.stack([q1, p2, q2], axis=1))
        out_norms.append(n2)

    all_t = np.concatenate(out_tris, axis=0) if out_tris else np.zeros((0, 3, 3), dtype=np.float32)
    all_n = np.concatenate(out_norms, axis=0) if out_norms else np.zeros((0, 3), dtype=np.float32)
    if len(all_t) == 0:
        return (
            np.zeros((0, 3), dtype=np.float32),
            np.zeros((0, 3), dtype=np.int32),
            np.zeros((0, 3), dtype=np.float32),
        )
    new_V = all_t.reshape(-1, 3).astype(np.float32)
    new_F = np.arange(len(new_V), dtype=np.int32).reshape(-1, 3)
    return new_V, new_F, all_n.astype(np.float32)


def _face_batches(faces: np.ndarray, widths: np.ndarray, heights: np.ndarray) -> Iterator[int | np.ndarray]:
    """Keep face order and bound the temporary pixel arrays, even for overlapping triangles."""
    sizes = widths[faces] * heights[faces]
    ends = np.cumsum(sizes, dtype=np.int64)
    start = 0
    while start < len(faces):
        offset = ends[start] - sizes[start]
        stop = max(start + 1, int(ends.searchsorted(offset + 32768, side="right")))
        batch = faces[start:stop]
        # Broad faces already amortize the cost of a NumPy call over many pixels.
        if ends[stop - 1] - offset > 256 * len(batch) or len(batch) == 1:
            yield from map(int, batch)
        else:
            yield batch
        start = stop


def _rasterize_panel(
    meshes: list[tuple[trimesh.Trimesh, tuple[float, float, float]]],
    view_from: tuple[float, float, float],
    up_hint: tuple[float, float, float],
    center: np.ndarray,
    half_extent: float,
    width: int = 320,
    height: int = 320,
    cutaway_axis: int | None = None,
) -> np.ndarray:
    """Exact per-pixel software Z-buffered orthographic rasterizer."""
    bg = np.array([15, 23, 42], dtype=np.uint8)
    img = np.broadcast_to(bg, (height, width, 3)).copy()
    zbuf = np.full((height, width), -1e30, dtype=np.float32)

    right, up, fwd = _camera_basis(np.array(view_from), np.array(up_hint))
    key_light = 0.45 * right + 0.55 * up + 0.70 * fwd
    key_light /= np.linalg.norm(key_light)
    fill_light = -0.55 * right + 0.25 * up + 0.40 * fwd
    fill_light /= np.linalg.norm(fill_light)

    scale = 0.45 * min(width, height) / max(half_extent, 1e-6)
    cx_px = 0.5 * (width - 1)
    cy_px = 0.5 * (height - 1)

    for mesh, base_rgb in meshes:
        if len(mesh.faces) == 0:
            continue
        V = np.asarray(mesh.vertices, dtype=np.float32)
        F = np.asarray(mesh.faces, dtype=np.int32)
        N = np.asarray(mesh.face_normals, dtype=np.float32)

        if cutaway_axis is not None:
            m_mid = 0.5 * float(mesh.bounds[0][cutaway_axis] + mesh.bounds[1][cutaway_axis])
            V, F, N = _clip_mesh_halfspace(V, F, N, cutaway_axis, m_mid)
            if len(F) == 0:
                continue

        rel = V - center.astype(np.float32)
        px = rel @ right.astype(np.float32) * scale + cx_px
        py = -rel @ up.astype(np.float32) * scale + cy_px
        pz = rel @ fwd.astype(np.float32)

        ndotv = N @ fwd.astype(np.float32)
        if cutaway_axis is None:
            vis = ndotv > -0.02
            if not np.any(vis):
                continue
            F, N, ndotv = F[vis], N[vis], ndotv[vis]
            is_inside = np.zeros(len(F), dtype=bool)
        else:
            is_inside = ndotv < 0.0
            N = np.where(is_inside[:, None], -N, N)

        diff_key = np.clip(N @ key_light.astype(np.float32), 0.0, 1.0)
        diff_fill = np.clip(N @ fill_light.astype(np.float32), 0.0, 1.0)
        # Subtle height/depth cue along camera forward axis so recessed pockets, counterbores, and
        # tray walls remain clearly distinguishable even on flat coplanar surfaces in Top Plan (+Z).
        tri_fwd = pz[F].mean(axis=1)
        f_lo, f_hi = float(np.min(tri_fwd)), float(np.max(tri_fwd))
        depth_cue = (
            0.84 + 0.16 * np.clip((tri_fwd - f_lo) / (f_hi - f_lo), 0.0, 1.0)
            if (f_hi - f_lo) > 1e-3
            else np.ones(len(F), dtype=np.float32)
        )
        shade = np.clip((0.24 + 0.62 * diff_key + 0.18 * diff_fill) * depth_cue, 0.0, 1.0)

        rgb_arr = np.empty((len(F), 3), dtype=np.float32)
        rgb_arr[:, 0] = base_rgb[0]
        rgb_arr[:, 1] = base_rgb[1]
        rgb_arr[:, 2] = base_rgb[2]
        if cutaway_axis is not None and np.any(is_inside):
            rgb_arr[is_inside] = np.array([0.85, 0.36, 0.34], dtype=np.float32)
        tri_colors = np.clip(rgb_arr * shade[:, None] * 255.0, 0.0, 255.0).astype(np.uint8)

        tx, ty, tz = px[F], py[F], pz[F]
        rx0 = np.floor(tx.min(axis=1)).astype(np.int32)
        rx1 = np.ceil(tx.max(axis=1)).astype(np.int32)
        ry0 = np.floor(ty.min(axis=1)).astype(np.int32)
        ry1 = np.ceil(ty.max(axis=1)).astype(np.int32)
        on_screen = (rx1 >= 0) & (rx0 < width) & (ry1 >= 0) & (ry0 < height)
        x0 = np.clip(rx0, 0, width - 1)
        x1 = np.clip(rx1, 0, width - 1)
        y0 = np.clip(ry0, 0, height - 1)
        y1 = np.clip(ry1, 0, height - 1)

        v0x, v1x, v2x = tx[:, 0], tx[:, 1], tx[:, 2]
        v0y, v1y, v2y = ty[:, 0], ty[:, 1], ty[:, 2]
        area = (v1x - v0x) * (v2y - v0y) - (v2x - v0x) * (v1y - v0y)
        valid = on_screen & (np.abs(area) > 1e-4)
        if not np.any(valid):
            continue

        bw_arr = x1 - x0 + 1
        bh_arr = y1 - y0 + 1
        small_mask = valid & (bw_arr <= 2) & (bh_arr <= 2)
        if np.any(small_mask):
            s_idx = np.nonzero(small_mask)[0]
            cz = tz[s_idx].mean(axis=1)
            order = np.argsort(cz)
            s_idx = s_idx[order]
            cz = cz[order]
            cx_i = np.clip(np.rint(tx[s_idx].mean(axis=1)).astype(np.int32), 0, width - 1)
            cy_i = np.clip(np.rint(ty[s_idx].mean(axis=1)).astype(np.int32), 0, height - 1)
            cols_s = tri_colors[s_idx]
            for ox, oy in ((0, 0), (1, 0), (0, 1)):
                px_i = np.minimum(cx_i + ox, width - 1)
                py_i = np.minimum(cy_i + oy, height - 1)
                if ox == 1:
                    m_sub = bw_arr[s_idx] > 1
                elif oy == 1:
                    m_sub = bh_arr[s_idx] > 1
                else:
                    m_sub = np.ones(len(s_idx), dtype=bool)
                if not np.any(m_sub):
                    continue
                px_s, py_s, cz_s, c_s = px_i[m_sub], py_i[m_sub], cz[m_sub], cols_s[m_sub]
                z_max_pass = zbuf.copy()
                np.maximum.at(z_max_pass, (py_s, px_s), cz_s)
                win = cz_s >= z_max_pass[py_s, px_s] - 1e-5
                if np.any(win):
                    zbuf[py_s[win], px_s[win]] = cz_s[win]
                    img[py_s[win], px_s[win]] = c_s[win]

        large_idxs = np.nonzero(valid & ~small_mask)[0]
        # Higher-precision projections round after each individual depth write.
        # Reducing those depths in the float32 buffer would lose the winning face.
        batches = _face_batches(large_idxs, bw_arr, bh_arr) if area.dtype == zbuf.dtype else map(int, large_idxs)
        for i in batches:
            if isinstance(i, int):
                ax0, ax1, ay0, ay1 = int(x0[i]), int(x1[i]), int(y0[i]), int(y1[i])
                inv_a = 1.0 / float(area[i])
                gx = np.arange(ax0, ax1 + 1, dtype=np.float32)[None, :] + 0.5
                gy = np.arange(ay0, ay1 + 1, dtype=np.float32)[:, None] + 0.5
            else:
                counts = bw_arr[i] * bh_arr[i]
                i = np.repeat(i, counts)
                starts = np.cumsum(counts, dtype=np.int32) - counts
                local = np.arange(len(i), dtype=np.int32) - np.repeat(starts, counts)
                dy, dx = np.divmod(local, bw_arr[i])
                x, y = x0[i] + dx, y0[i] + dy
                gx, gy = x.astype(np.float32) + 0.5, y.astype(np.float32) + 0.5
                inv_a = (1.0 / area[i].astype(np.float64)).astype(np.float32)
            w0 = ((v1x[i] - gx) * (v2y[i] - gy) - (v2x[i] - gx) * (v1y[i] - gy)) * inv_a
            w1 = ((v2x[i] - gx) * (v0y[i] - gy) - (v0x[i] - gx) * (v2y[i] - gy)) * inv_a
            w2 = 1.0 - w0 - w1
            inside = (w0 >= -1e-4) & (w1 >= -1e-4) & (w2 >= -1e-4)
            if not np.any(inside):
                continue
            zp = w0 * tz[i, 0] + w1 * tz[i, 1] + w2 * tz[i, 2]
            if isinstance(i, np.ndarray):
                # A strict depth test keeps earlier faces on ties, including across batches.
                closer = inside & (zp > zbuf[y, x])
                pixels = y[closer] * width + x[closer]
                depths = zp[closer]
                np.maximum.at(zbuf.ravel(), pixels, depths)
                winners = np.flatnonzero(depths == zbuf.ravel()[pixels])
                unique, first = np.unique(pixels[winners], return_index=True)
                faces = i[closer][winners[first]]
                img.reshape(-1, 3)[unique] = tri_colors[faces]
                continue
            sub_z = zbuf[ay0 : ay1 + 1, ax0 : ax1 + 1]
            closer = inside & (zp > sub_z)
            if np.any(closer):
                sub_z[closer] = zp[closer]
                img[ay0 : ay1 + 1, ax0 : ax1 + 1][closer] = tri_colors[i]

    return img


def _layout_plate_groups(
    part_groups: list[tuple[str, list[tuple[str, trimesh.Trimesh]]]],
    gap_mm: float = 14.0,
    shifts_out: dict[str, np.ndarray] | None = None,
) -> list[tuple[str, trimesh.Trimesh]]:
    """Lay out files on the print plate while keeping sub-objects of each .3mf in their relative positions.

    ``shifts_out`` receives each file's applied translation so overlay markers can follow their geometry.
    """
    raw = []
    for file_name, objs in part_groups:
        copied = [(oname, m.copy()) for oname, m in objs]
        all_b = np.vstack([m.bounds for _, m in copied])
        bb = np.array([all_b.min(axis=0), all_b.max(axis=0)])
        dims = bb[1] - bb[0]
        raw.append((file_name, copied, float(dims[0]), float(dims[1]), bb))

    if len(raw) == 1:
        file_name, copied, _, _, bb = raw[0]
        shift = [-0.5 * float(bb[0][0] + bb[1][0]), -0.5 * float(bb[0][1] + bb[1][1]), -float(bb[0][2])]
        out_single: list[tuple[str, trimesh.Trimesh]] = []
        for oname, m in copied:
            m.apply_translation(shift)
            lbl = file_name if len(copied) == 1 else f"{file_name}::{oname}"
            out_single.append((lbl, m))
        if shifts_out is not None:
            shifts_out[file_name] = np.asarray(shift, dtype=np.float64)
        return out_single

    cols = max(1, int(math.ceil(math.sqrt(len(raw)))))
    placed: list[tuple[str, trimesh.Trimesh]] = []
    y_cursor = 0.0
    idx = 0
    while idx < len(raw):
        row = raw[idx : idx + cols]
        row_h = max(r[3] for r in row)
        x_cursor = 0.0
        for file_name, copied, dx, dy, bb in row:
            shift = [x_cursor - float(bb[0][0]), y_cursor - float(bb[0][1]) + 0.5 * (row_h - dy), -float(bb[0][2])]
            if shifts_out is not None:
                shifts_out[file_name] = np.asarray(shift, dtype=np.float64)
            for oname, m in copied:
                m.apply_translation(shift)
                lbl = file_name if len(copied) == 1 else f"{file_name}::{oname}"
                placed.append((lbl, m))
            x_cursor += dx + gap_mm
        y_cursor += row_h + gap_mm
        idx += cols

    all_b = np.vstack([m.bounds for _, m in placed])
    cx = 0.5 * float(all_b[:, 0].min() + all_b[:, 0].max())
    cy = 0.5 * float(all_b[:, 1].min() + all_b[:, 1].max())
    for _, m in placed:
        m.apply_translation([-cx, -cy, 0.0])
    if shifts_out is not None:
        for k in shifts_out:
            shifts_out[k] = shifts_out[k] + np.array([-cx, -cy, 0.0])
    return placed


def _build_assembled(
    root: Path,
    instances: tuple[Instance, ...],
    color_map: dict[str, tuple[float, float, float]],
    explode_factor: float = 0.0,
    *,
    parts: Mapping[str, list[tuple[str, trimesh.Trimesh]]] | None = None,
) -> tuple[list[tuple[trimesh.Trimesh, tuple[float, float, float]]], np.ndarray, float] | None:
    if len(instances) < 2:
        return None
    inst_groups: list[list[tuple[trimesh.Trimesh, tuple[float, float, float]]]] = []
    for idx, inst in enumerate(instances):
        objs = parts.get(inst.file) if parts is not None else None
        if objs is None:
            p = root / inst.file
            if not p.is_file():
                continue
            objs = load_mesh_objects_strict(p)
        rx, ry, rz = (math.radians(a) for a in inst.rotate_deg)
        rot_m = trimesh.transformations.euler_matrix(rx, ry, rz, "sxyz")
        grp: list[tuple[trimesh.Trimesh, tuple[float, float, float]]] = []
        for oidx, (oname, om) in enumerate(objs):
            m = om.copy()
            m.apply_transform(rot_m)
            m.apply_translation(inst.translate_mm)
            lbl = inst.file if len(objs) == 1 else f"{inst.file}::{oname}"
            col = color_map.get(lbl, color_map.get(inst.file, PALETTE[(idx + oidx) % len(PALETTE)]))
            grp.append((m, col))
        if grp:
            inst_groups.append(grp)
    if len(inst_groups) < 2:
        return None

    all_b = np.vstack([m.bounds for grp in inst_groups for m, _ in grp])
    asm_center = 0.5 * (all_b.min(axis=0) + all_b.max(axis=0))
    span = float(np.max(all_b.max(axis=0) - all_b.min(axis=0)))

    meshes: list[tuple[trimesh.Trimesh, tuple[float, float, float]]] = []
    if explode_factor > 0.0:
        for idx, grp in enumerate(inst_groups):
            gb = np.vstack([m.bounds for m, _ in grp])
            grp_center = 0.5 * (gb.min(axis=0) + gb.max(axis=0))
            vec = grp_center - asm_center
            norm = float(np.linalg.norm(vec))
            if norm < 1.0:
                vec = np.array([0.0, 0.0, 1.0 if idx % 2 else -1.0])
            else:
                vec = vec / norm
            # Bias slightly upward on Z so lids lift cleanly off boxes
            vec = vec + np.array([0.0, 0.0, 0.35 if idx > 0 else -0.15])
            delta = vec * (span * explode_factor)
            for m, col in grp:
                mc = m.copy()
                mc.apply_translation(delta)
                meshes.append((mc, col))
    else:
        meshes = [item for grp in inst_groups for item in grp]

    all_b2 = np.vstack([m.bounds for m, _ in meshes])
    bmin, bmax = all_b2.min(axis=0), all_b2.max(axis=0)
    center = 0.5 * (bmin + bmax)
    half_extent = max(0.5 * float(np.linalg.norm(bmax - bmin)) * 1.05, 5.0)
    return meshes, center, half_extent


def _caption_field(value: str) -> str:
    """Bound untrusted metadata before normalization or font measurement."""
    text = "".join(c if c.isprintable() else " " for c in value[:160]).strip()
    return unicodedata.normalize("NFC", text) + ("..." if len(value) > 160 else "")


def _caption_font(text: str, size: int) -> _Font:
    # Pillow's bundled bitmap font includes Latin-1 accents absent from its scalable font.
    if any("\x80" <= char <= "\xff" for char in text):
        return getattr(ImageFont, "load_default_imagefont", ImageFont.load_default)()
    try:
        return ImageFont.load_default(size=size)
    except (TypeError, ImportError):  # Pillow 10.0 or a build without FreeType
        return ImageFont.load_default()


def _fit_label(font: _Font, text: str, width: float) -> str:
    """Fit a sanitized field without shrinking the other text on the sheet."""
    if isinstance(font, ImageFont.ImageFont):
        text = text.encode("latin-1", "replace").decode("latin-1")
    if font.getlength(text) <= width:
        return text
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if font.getlength(text[:mid] + "...") <= width:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + "..."


def _draw_plate_title(draw: ImageDraw.ImageDraw, plate: GcodeAnalysis, pad: int, width: int) -> None:
    names = [_caption_field(name) for name in plate.object_names[:4]]
    font = _caption_font("".join(names), 14)
    title = _fit_label(font, _caption_field(f"Plate {plate.plate_number}"), width / 3)
    if names:
        more = ", ..." if len(plate.object_names) > len(names) else ""
        prefix = title + "  |  "
        separators = ", " * (len(names) - 1) + more
        remaining = width - font.getlength(prefix + separators)
        # Fit short names first so longer ones can use spare room. Keep the original display order.
        labels = [""] * len(names)
        for count, index in enumerate(sorted(range(len(names)), key=lambda i: len(names[i]))):
            labels[index] = _fit_label(font, names[index], remaining / (len(names) - count))
            remaining -= font.getlength(labels[index])
        objects = ", ".join(filter(None, labels))
        if objects:
            title = prefix + objects + more
    draw.text((pad, 1), title, fill=(226, 232, 240), font=font)


def _render_gcode(
    gcode_path: Path,
    out: Path,
    *,
    blind: bool = False,
    plate: int | None = None,
    markers: list[Marker] | None = None,
) -> tuple[Path, int]:
    """Render a 4-panel orthographic toolpath sheet (model in blue, supports in amber, full G2/G3 arcs)."""
    analysis = parse_gcode(gcode_path, plate=plate)
    render_plate = analysis
    plate_idx = 1
    if len(analysis.plates) > 1:
        for i, pl in enumerate(analysis.plates, start=1):
            if pl.segments:
                render_plate = pl
                plate_idx = i
                break
    segs = render_plate.segments
    if not segs:
        raise ValueError(f"{gcode_path}: no extruding segments to render")
    if markers and render_plate.plate_label:
        # Multi-plate findings are tagged `<archive>:<plate_label>`; keep this plate's and untagged ones.
        tag = f"{analysis.source}:"
        mine = f"{tag}{render_plate.plate_label}"
        markers = [mk for mk in markers if mk.part is None or not mk.part.startswith(tag) or mk.part == mine]
    markers = (markers or [])[:MAX_MARKERS]

    bmin = np.array(render_plate.bbox_min, dtype=np.float64)
    bmax = np.array(render_plate.bbox_max, dtype=np.float64)
    center = 0.5 * (bmin + bmax)
    half_extent = max(0.5 * float(np.linalg.norm(bmax - bmin)) * 1.05, 5.0)

    views = [
        *_front_views(blind=blind, gcode=True),
        ("Top Plan (+Z)", (0.0, -0.01, 1.0), (0.0, 1.0, 0.0)),
    ]
    pw, ph = 360, 360
    pad, header_h, label_h = 14, 44, 22
    canvas = Image.new("RGB", (pad + 2 * (pw + pad), header_h + pad + 2 * (ph + label_h + pad)), (11, 15, 23))
    draw = ImageDraw.Draw(canvas)
    ex = render_plate.extents_mm
    wt = f"{render_plate.filament_g:.1f} g" if render_plate.filament_g is not None else "? g"
    metrics = f"  |  {ex[0]:.1f}x{ex[1]:.1f}x{ex[2]:.1f} mm  |  {render_plate.layer_count} layers  |  {wt}  |  Blue=Model  Amber=Support"
    title = "Blind G-code Toolpath"
    top = 14
    font = None
    if not blind:
        width = canvas.width - 2 * pad
        filename = _caption_field(gcode_path.name)
        label = _caption_field(render_plate.plate_label or "")
        font = _caption_font(filename + label, 10)
        available = width - font.getlength(metrics)
        if render_plate.plate_label is None:
            title = _fit_label(font, filename, available)
        else:
            _draw_plate_title(draw, render_plate, pad, width)
            top = 19  # Between the plate title and the existing marker key.
            label = _fit_label(font, label, available / 3)
            # Only an unfiltered analysis knows the position and total, independent of the plate ID.
            position = f"{plate_idx}/{analysis.plate_count}" if analysis.plate_count > 1 else ""
            detail = ", ".join(filter(None, (label, position)))
            member = f" ({detail})" if detail else ""
            filename = _fit_label(font, filename, available - font.getlength("File " + member))
            title = f"File {filename}{member}"
    _draw_header(draw, title + metrics, markers, pad, blind, top=top, font=font)

    # Subsample evenly if huge so rendering stays snappy
    stride = max(1, len(segs) // 60_000)
    sampled = segs[::stride]
    p0 = np.array([[s.x0, s.y0, s.z] for s in sampled], dtype=np.float64) - center
    p1 = np.array([[s.x1, s.y1, s.z] for s in sampled], dtype=np.float64) - center
    feats = [s.feature for s in sampled]

    for idx, (label, vfrom, uph) in enumerate(views):
        r_idx, c_idx = idx // 2, idx % 2
        x0 = pad + c_idx * (pw + pad)
        y0 = header_h + pad + r_idx * (ph + label_h + pad)
        draw.text((x0 + 4, y0 + 2), label, fill=(148, 163, 184))

        right, up, fwd = _camera_basis(np.array(vfrom), np.array(uph))
        scale = 0.44 * min(pw, ph) / half_extent
        cx_px, cy_px = 0.5 * (pw - 1), 0.5 * (ph - 1)

        sx0 = p0 @ right * scale + cx_px
        sy0 = -p0 @ up * scale + cy_px
        sx1 = p1 @ right * scale + cx_px
        sy1 = -p1 @ up * scale + cy_px
        depth = 0.5 * ((p0 @ fwd) + (p1 @ fwd))
        order = np.argsort(depth)  # painter's order back-to-front

        panel = Image.new("RGB", (pw, ph), (15, 23, 42))
        pdraw = ImageDraw.Draw(panel)
        for k in order:
            feat = feats[k]
            if feat == "support":
                col = (242, 162, 46)
            elif feat == "brim":
                col = (100, 116, 139)
            else:
                col = (68, 188, 242)
            pdraw.line([(float(sx0[k]), float(sy0[k])), (float(sx1[k]), float(sy1[k]))], fill=col, width=1)
        canvas.paste(panel, (x0, y0 + label_h))
        draw.rectangle([x0, y0 + label_h, x0 + pw - 1, y0 + label_h + ph - 1], outline=(30, 41, 59))
        if markers:
            # G-code findings are already in bed coordinates, the same frame as the toolpath.
            _draw_markers(
                draw,
                [(mk, np.asarray(mk.location, dtype=np.float64)) for mk in markers],
                view_from=vfrom,
                up_hint=uph,
                center=center,
                scale=scale,
                origin=(x0, y0 + label_h),
                size=(pw, ph),
            )

    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(str(out))
    return out, len(markers)


def _marker_shift(part: str | None, shifts: dict[str, np.ndarray]) -> np.ndarray | None:
    """Plate-layout translation for the file a finding's ``part`` label belongs to (``file``, ``file::obj``, ...)."""
    if len(shifts) == 1:
        return next(iter(shifts.values()))
    if part is None:
        return None
    best = max((f for f in shifts if part == f or part.startswith(f + "::") or part.startswith(f + " ")), key=len, default=None)
    return shifts[best] if best is not None else None


def render(
    root: str | Path,
    out: str | Path,
    *,
    blind: bool = False,
    explode: bool = False,
    plate: int | None = None,
    findings: Iterable[Any] | None = None,
) -> Path:
    """Render an 8-view Z-buffered PNG contact sheet (or 4-view toolpath preview for G-code).

    ``findings`` (``Finding`` objects or ``check --json`` finding dicts) overlays every failing finding that has a
    ``location`` as a red (error) or yellow (warning) marker labelled with its rule id. ``plate`` picks one plate of
    a multi-plate .gcode.3mf.
    """
    return render_with_markers(root, out, blind=blind, explode=explode, plate=plate, findings=findings)[0]


def render_with_markers(
    root: str | Path,
    out: str | Path,
    *,
    blind: bool = False,
    explode: bool = False,
    plate: int | None = None,
    findings: Iterable[Any] | None = None,
) -> tuple[Path, int]:
    """:func:`render`, also returning how many markers were drawn (after plate filtering and the marker cap)."""
    src = Path(root)
    out_p = Path(out)
    markers = markers_from_findings(findings, limit=None) if findings is not None else []
    if src.is_file() and is_gcode_path(src):
        return _render_gcode(src, out_p, blind=blind, plate=plate, markers=markers)
    if plate is not None:
        raise ValueError("plate applies only to .gcode / .gcode.3mf targets")

    sub = load_submission(src, require_manifest=False)
    part_groups = [
        (p.file, load_mesh_objects_strict(sub.root / p.file))
        for p in sub.parts
        if (sub.root / p.file).exists()
    ]
    if not part_groups:
        raise ValueError(f"{root}: no mesh files to render")

    shifts: dict[str, np.ndarray] = {}
    placed = _layout_plate_groups(part_groups, shifts_out=shifts)
    marker_pts: list[tuple[Marker, np.ndarray]] = []
    for mk in markers:
        shift = _marker_shift(mk.part, shifts)
        if shift is not None:
            marker_pts.append((mk, np.asarray(mk.location, dtype=np.float64) + shift))
    marker_pts = marker_pts[:MAX_MARKERS]
    color_map = {name: PALETTE[i % len(PALETTE)] for i, (name, _) in enumerate(placed)}
    colored = [(m, color_map[name]) for name, m in placed]

    all_b = np.vstack([m.bounds for _, m in placed])
    bmin, bmax = all_b.min(axis=0), all_b.max(axis=0)
    center = 0.5 * (bmin + bmax)
    dims = bmax - bmin
    half_extent = max(0.5 * float(np.linalg.norm(dims)) * 1.05, 5.0)

    parts = dict(part_groups)
    asm_pack = _build_assembled(sub.root, sub.instances, color_map, parts=parts)
    exp_pack = _build_assembled(sub.root, sub.instances, color_map, explode_factor=0.30, parts=parts) if asm_pack else None

    # Tuple: (label, view_from, up_hint, cutaway_axis, mode: "plate"|"asm"|"explode")
    elevations = _front_views(blind=blind, gcode=False)
    if asm_pack is not None:
        panel3 = (
            ("Exploded Iso Rear", (-0.65, -1.0 if blind else 1.0, 0.58), (0.0, 0.0, 1.0), None, "explode")
            if explode
            else ("Assembled Iso", (0.65, 1.0, 0.55), (0.0, 0.0, 1.0), None, "asm")
        )
        views = [
            ("Print Plate Iso (Parts Open)", elevations[0][1], (0.0, 0.0, 1.0), None, "plate"),
            ("Print Plate Top (+Z)", (0.0, -0.01, 1.0), (0.0, 1.0, 0.0), None, "plate"),
            panel3,
            ("Exploded Assembled Iso", (0.65, 1.0, 0.58), (0.0, 0.0, 1.0), None, "explode"),
            ("Assembled Side (+X)", (1.0, 0.08, 0.08), (0.0, 0.0, 1.0), None, "asm"),
            ("Bottom Bed Face (-Z)", (0.0, 0.01, -1.0), (0.0, 1.0, 0.0), None, "plate"),
            ("Local Mid-X Cutaway", (1.0, 0.45, 0.42), (0.0, 0.0, 1.0), 0, "plate"),
            ("Local Mid-Y Cutaway", (0.45, 1.0, 0.42), (0.0, 0.0, 1.0), 1, "plate"),
        ]
    else:
        views = [
            *((label, camera, up, None, "plate") for label, camera, up in elevations),
            ("Right Side (+X)", (1.0, 0.0, 0.06), (0.0, 0.0, 1.0), None, "plate"),
            ("Top Plan (+Z)", (0.0, -0.01, 1.0), (0.0, 1.0, 0.0), None, "plate"),
            ("Bottom Bed Face (-Z)", (0.0, 0.01, -1.0), (0.0, 1.0, 0.0), None, "plate"),
            ("Local Mid-X Cutaway", (1.0, 0.45, 0.42), (0.0, 0.0, 1.0), 0, "plate"),
            ("Local Mid-Y Cutaway", (0.45, 1.0, 0.42), (0.0, 0.0, 1.0), 1, "plate"),
        ]

    pw, ph = 320, 320
    pad, header_h, label_h = 14, 44, 22
    cols, rows = 4, 2
    canvas = Image.new(
        "RGB",
        (pad + cols * (pw + pad), header_h + pad + rows * (ph + label_h + pad)),
        (11, 15, 23),
    )
    draw = ImageDraw.Draw(canvas)

    pcs_label = f"{sub.pieces} printed pc(s) ({len(placed)} mesh(es))"
    asm_tag = "  |  +Assembled & Exploded Views" if asm_pack is not None else ""
    if blind:
        header = f"Blind Visual Audit  |  Plate BBox: {dims[0]:.1f} x {dims[1]:.1f} x {dims[2]:.1f} mm  |  {pcs_label}{asm_tag}"
    else:
        t_head = ", ".join(name for name, _ in placed[:4])
        header = f"{t_head}  |  BBox: {dims[0]:.1f} x {dims[1]:.1f} x {dims[2]:.1f} mm  |  {pcs_label}{asm_tag}"
    _draw_header(draw, header, [mk for mk, _ in marker_pts], pad, blind)

    for i, (label, vfrom, uph, cut_ax, mode) in enumerate(views):
        r_idx, c_idx = i // cols, i % cols
        x0 = pad + c_idx * (pw + pad)
        y0 = header_h + pad + r_idx * (ph + label_h + pad)
        draw.text((x0 + 4, y0 + 2), label, fill=(148, 163, 184))
        if mode == "asm" and asm_pack is not None:
            p_meshes, p_center, p_half = asm_pack
        elif mode == "explode" and exp_pack is not None:
            p_meshes, p_center, p_half = exp_pack
        else:
            p_meshes, p_center, p_half = colored, center, half_extent
        arr = _rasterize_panel(
            p_meshes,
            view_from=vfrom,
            up_hint=uph,
            center=p_center,
            half_extent=p_half,
            width=pw,
            height=ph,
            cutaway_axis=cut_ax,
        )
        canvas.paste(Image.fromarray(arr, mode="RGB"), (x0, y0 + label_h))
        draw.rectangle([x0, y0 + label_h, x0 + pw - 1, y0 + label_h + ph - 1], outline=(30, 41, 59))
        # Markers live in plate coordinates: skip assembled/exploded poses and half-space cutaways.
        if marker_pts and mode == "plate" and cut_ax is None:
            _draw_markers(
                draw,
                marker_pts,
                view_from=vfrom,
                up_hint=uph,
                center=p_center,
                scale=0.45 * min(pw, ph) / max(p_half, 1e-6),
                origin=(x0, y0 + label_h),
                size=(pw, ph),
            )

    out_p.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(str(out_p))
    return out_p, len(marker_pts)
