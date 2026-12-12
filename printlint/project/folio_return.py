"""Read-only comparison of two externally sliced plates to an issued Folio pair."""

from __future__ import annotations

import hashlib
import json
import zipfile
import zlib
from collections import defaultdict
from html import escape
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from xml.etree.ElementTree import ParseError

from PIL import Image, ImageDraw
from shapely import MultiLineString, get_num_coordinates, hausdorff_distance, line_merge
from shapely.affinity import translate
from shapely.errors import GEOSException

from ..check import Report
from ..gcode import GcodeAnalysis, check_gcode
from ..geometry import load_mesh_strict, slice_xy_polygon
from ..profiles import resolve_profile
from . import _studio
from ._page import STYLE, dimensions, estimates
from .handoff import ROLES, _directory, _plain, _publish, handoff

LIMITS = ("Best-effort comparison only. Labels can be changed and cannot prove origin or revision. "
          "The project stays a vendor handoff. The review records no local build and contacts no printer. "
          "It cannot confirm available filament, printing, assembly or fit.")

_WALL_TOLERANCE_MM = .05
_MAX_WALL_ELEMENTS = 1024
_MAX_WALL_LAYERS = 64


def _preview(analysis: GcodeAnalysis) -> bytes:
    """Plot the same model deposits we compared, shading by Z to expose the rails above the floor."""
    x0, y0, _ = analysis.bbox_min
    x1, y1, top = analysis.bbox_max
    scale = min(1720 / max(1, x1-x0), 1220 / max(1, y1-y0))
    image = Image.new("RGB", (1880, 1380), "#0e2735")
    draw = ImageDraw.Draw(image)
    for s in analysis.segments:
        if not s.in_model_block or s.feature == "brim":
            continue
        h = min(1., max(0., s.z / max(.01, top)))
        color = (38 + int(104*h*h), 85 + int(155*h), 115 + int(94*h))
        points = [(940 + (x - (x0+x1)/2)*scale, 690 - (y - (y0+y1)/2)*scale) for x, y in ((s.x0, s.y0), (s.x1, s.y1))]
        draw.line(points, width=4, fill="#f59028" if s.feature == "support" else color)
    png = BytesIO()
    image.resize((940, 690), Image.Resampling.LANCZOS).save(png, format="PNG")
    return png.getvalue()


def _geometry(path: Path, plate: dict[str, Any], analysis: GcodeAnalysis) -> dict[str, Any]:
    """Compare the bed footprint and the depositing outer walls at each layer separately."""
    mesh = load_mesh_strict(path)
    floor = slice_xy_polygon(mesh, .1)
    left, front, right, back = floor.bounds
    x0, y0, x1, y1 = plate["bbox_mm"]
    if not (abs((right-left) - (x1-x0)) <= .01 and abs((back-front) - (y1-y0)) <= .01
            and abs(floor.area - plate["area_mm2"]) <= .01):
        raise ValueError(f"Bed footprint mismatch. The STL section is {right-left:.2f} × {back-front:.2f} mm, {floor.area:.3f} mm². "
                         f"Studio reports {x1-x0:.2f} × {y1-y0:.2f} mm, {plate['area_mm2']:.3f} mm².")
    # Bound both sides of the per-layer buffer operations before building them.
    if analysis.layer_count > _MAX_WALL_LAYERS:
        raise ValueError("Too many layers for Folio outer wall comparison.")
    walls: dict[float, list[tuple[tuple[float, float], tuple[float, float]]]] = defaultdict(list)
    for segment in analysis.segments:
        if segment.feature == "model" and segment.in_model_block and segment.role == "outer_wall":
            lines = walls[segment.z]
            if len(walls) > analysis.layer_count or len(lines) >= _MAX_WALL_ELEMENTS:
                raise ValueError(f"Too many outer wall segments at Z {segment.z:g} mm for Folio comparison.")
            lines.append(((segment.x0, segment.y0), (segment.x1, segment.y1)))
    top = analysis.bbox_max[2]
    if (not walls or sorted(walls) != [n / 5 for n in range(1, analysis.layer_count+1)]
            or abs(top - mesh.extents[2]) > .10001 or top != max(walls)):
        raise ValueError("Missing outer walls or unexpected model layers or top Z. Keep the part flat at 0.20 mm.")
    # Studio reports bounds on the plate. The selected extruder is offset by
    # (0, 2) mm. Layer one also has 0.15 mm elephant-foot compensation per edge.
    dx, dy = x0 - left, y0 - front - 2
    worst = 0.
    for z, lines in walls.items():
        # Section through the middle, just below a coincident horizontal face.
        section = slice_xy_polygon(mesh, z - .1001)
        if get_num_coordinates(section) > _MAX_WALL_ELEMENTS:
            raise ValueError(f"Too many STL section coordinates at Z {z:g} mm for Folio comparison.")
        inset = .5 / 2 + .15 if z == .2 else .42 / 2
        expected = translate(section.buffer(-inset, join_style="mitre"), dx, dy).boundary
        actual = MultiLineString(lines)
        error = float(hausdorff_distance(expected, actual, densify=.25))
        # The sampled error can miss a gap on a long stroke. Require full
        # coverage in both directions, including across each short seam.
        if (not error <= _WALL_TOLERANCE_MM or abs(expected.length - actual.length) > 2
                or not expected.buffer(_WALL_TOLERANCE_MM).covers(actual)
                or not line_merge(actual).buffer(_WALL_TOLERANCE_MM).covers(expected)):
            raise ValueError(f"Outer walls disagree with the issued STL at Z {z:g} mm. Check openings, rails and orientation.")
        worst = max(worst, error)
    spans = [analysis.bbox_max[i] - analysis.bbox_min[i] for i in (0, 1)]
    if any(abs(span + .42 - dimension) > .05 for span, dimension in zip(spans, mesh.extents[:2], strict=True)):
        raise ValueError("Depositing paths extend beyond the expected model walls.")
    return {"stl_extents_mm": mesh.extents.tolist(), "bed_section_mm": [right-left, back-front], "bed_area_mm2": floor.area,
            "model_span_and_top_mm": [*spans, top], "wall_layers": len(walls), "max_wall_error_mm": round(worst, 5)}


def _snapshot(path: Path) -> bytes:
    _directory(path.parent)
    _plain(path)
    with path.open("rb") as stream:
        data = stream.read(_studio.MAX_ARCHIVE + 1)
    if len(data) > _studio.MAX_ARCHIVE:
        raise ValueError("Studio return exceeds the 8 MiB archive limit.")
    return data


def _job(role: str, src: Path, stl: Path, stage: Path, files: dict[str, bytes]) -> dict[str, Any]:
    data = _snapshot(src)
    reasons: list[str] = []
    job: dict[str, Any] = {"file": src.name, "sha256": hashlib.sha256(data).hexdigest(), "reasons": reasons,
                           "preview": None, "readback": None, "plate_number": None, "estimates": {"filament_g": None, "print_time_s": None}}
    try:
        archive = _studio.read_archive(data)
        # Readback and rendering use the very bytes we hashed, even for an
        # arbitrary outer filename. Archive members never become local paths.
        path = stage / f"{role}.gcode.3mf"
        path.write_bytes(data)
        profile = resolve_profile(printer="p1s", material="petg", nozzle_mm=.4, layer_height_mm=.2)
        findings, analysis = check_gcode(path, profile, explicit_printer=True, explicit_nozzle=True, multicolor=False)
        readback = Report(findings, {"profile": profile.to_dict(), "mode": "cad", "gcode": analysis.to_metrics()}).to_dict(strict=True)
        json.dumps(readback, allow_nan=False)
        job.update(readback=readback, plate_number=analysis.plate_number,
                   estimates={"filament_g": analysis.filament_g, "print_time_s": analysis.print_time_s})
        reasons.extend(f"{f.rule} {f.message}" for f in findings if not f.ok)
        if analysis.model_length_mm:
            name = f"{role}.png"
            files[name] = _preview(analysis)
            job.update(preview=name, preview_sha256=hashlib.sha256(files[name]).hexdigest())
        job["plate"] = _studio.evidence(archive, analysis)
        if job["plate"]["name"] != stl.name:
            reasons.append(f"The internal object name does not match this pair’s {role}. "
                           f"Check the role and export the labeled {stl.name} again.")
        job["geometry"] = _geometry(stl, job["plate"], analysis)
    except KeyError as error:
        reasons.append(f"Missing Studio evidence for {error}.")
    except (ValueError, ParseError, zipfile.BadZipFile, zlib.error, GEOSException, OSError) as error:
        reasons.append(str(error))
    except (TypeError, AttributeError, IndexError, OverflowError, RecursionError, RuntimeError, EOFError, ZeroDivisionError):
        reasons.append("Invalid or unsupported Studio plate data. Export a new single-object plate.")
    return job


def describe(job: dict[str, Any]) -> str:
    if not job["readback"]:
        return "Readback unavailable"
    readback = job["readback"]
    data = readback["metrics"]["gcode"]
    material = ", ".join(f["type"] for f in data["filaments"] if f["type"]) or "unknown material"
    strict = "strict readback passed" if readback["passed"] else "strict readback failed"
    return (f"Plate {job['plate_number']} · {data['printer_model'] or 'unknown printer'} · {material} · "
            f"{data['layer_count']} layers · {estimates(job['estimates'])} · {strict} · {readback['warnings']} warnings")


def _page(result: dict[str, Any]) -> bytes:
    cards = []
    for role, job in result["jobs"].items():
        preview = job["preview"]
        image = (f'<a href="{preview}"><img src="{preview}" alt="{role.title()} depositing paths">Open {role} toolpaths</a>'
                 if preview else "<p>No usable toolpath preview.</p>")
        problems = "".join(f'<p class="note stop">{escape(reason)}</p>' for reason in job["reasons"])
        details = ""
        if plate := job.get("plate"):
            setup = plate["settings"]
            details += (f'<p>{escape(plate["studio"])} · {escape(setup["printer_settings_id"])} · {escape(setup["print_settings_id"])}'
                        f' · {escape(setup["filament_settings_id"][0])} · {escape(setup["curr_bed_type"])}</p>'
                        f'<p>Returned <code>{escape(plate["name"])}</code></p>')
        if measured := job.get("geometry"):
            details += (f'<p>STL {dimensions(measured["stl_extents_mm"])}<br>Bed section {dimensions(measured["bed_section_mm"])}'
                        f' · {measured["bed_area_mm2"]:.2f} mm²<br>{measured["wall_layers"]} wall layers compared'
                        f' · top Z {measured["model_span_and_top_mm"][2]:g} mm</p>')
        if job["readback"]:
            rows = "".join(f'<li>{"Pass" if f["ok"] else "Check"} · {escape(f["rule"])} · {escape(f["message"])}</li>'
                           for f in job["readback"]["findings"])
            details += f"<details><summary>Readback findings</summary><ul>{rows}</ul></details>"
        cards.append(f"""<article class="card stack"><h2>{role.title()} · {escape(job['file'])}</h2>
<p>{escape(describe(job))}</p>{problems}{image}{details}
<p>Expected <code>{result['manifest']['parts'][role]['file']}</code></p>
<p>Archive SHA-256 <code>{job['sha256']}</code></p></article>""")
    stop = result["status"] == "stop"
    heading = "Stop and review the returns" if stop else "Both returns look consistent"
    total = "" if stop else f'<p>Studio estimate for both jobs, including preparation · {estimates(result["estimates"])}</p>'
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Folio · {heading}</title><style>{STYLE}</style></head><body><main>
<header><strong>Folio · Returned plates</strong><a href="report.json">Open detailed report</a></header>
<div class="hero stack"><h1>{heading}</h1>{total}<p>{LIMITS}</p></div>
<div class="note {'stop' if stop else ''}">{escape(result['next'])}</div>
<section class="stack"><h2>Toolpaths from the returned files</h2>
<p>View from above. Higher paths are lighter. Orange marks supports. Startup and brim lines are hidden.</p>
<div class="grid">{''.join(cards)}</div></section>
<footer><p>Estimates exclude manual changeover.</p>
<p>Snapshot for project SHA-256 <code>{result['manifest']['project']['project_sha256']}</code>. Review again if any file changes.</p></footer>
</main></body></html>""".encode()


def folio_return(target: str, pair: str, *, tray: str, lid: str, out: str) -> dict[str, Any]:
    """Publish an independent snapshot. Never resume the project or change its state."""
    if not all(isinstance(value, str) and value.strip() for value in (target, pair, tray, lid, out)):
        raise ValueError("Supply a project, issued pair, tray and lid archives, and a new review directory.")
    manifest = handoff(target, pair, verify=True)["manifest"]
    output = Path(out)
    parent = _directory(output.parent)
    if not output.name or output.name == ".." or any(
        Path(root).samefile(path) for root in (target, pair) for path in (parent, *parent.parents)
    ):
        raise ValueError("Choose a separate review directory outside the project and issued pair.")
    directory = parent / output.name
    if directory.exists() or directory.is_symlink():
        raise FileExistsError("Choose a new review directory. Existing reports are never replaced.")
    inputs = {"tray": Path(tray), "lid": Path(lid)}
    files: dict[str, bytes] = {}
    with TemporaryDirectory(dir=parent) as temp:
        jobs = {role: _job(role, inputs[role], Path(pair) / manifest["parts"][role]["file"], Path(temp), files) for role in ROLES}
    consistent = not any(job["reasons"] for job in jobs.values())
    totals = {key: round(sum(job["estimates"][key] for job in jobs.values()), 2) if consistent else None
              for key in ("filament_g", "print_time_s")}
    if totals["filament_g"] is not None and totals["filament_g"] > 90:
        consistent = False
        message = f"Stop. The two jobs need an estimated {totals['filament_g']:.2f} g, above Folio’s 90 g budget."
    elif consistent:
        message = "Inspect both toolpaths, openings, rails and lid stop in Studio. Confirm the actual printer, nozzle, plate and PETG manually."
    else:
        message = "Stop. Resolve the findings below and export each labeled STL separately. Use printlint inspect for general file analysis."
    result = {"schema": "printlint.folio-return", "version": 1, "status": "consistent" if consistent else "stop",
              "manifest": manifest, "jobs": jobs, "estimates": totals, "next": message, "limits": LIMITS}
    files["report.json"] = (json.dumps(result, indent=2, allow_nan=False) + "\n").encode()
    files["index.html"] = _page(result)
    if handoff(target, pair, verify=True)["manifest"] != manifest or any(
        hashlib.sha256(_snapshot(inputs[role])).hexdigest() != jobs[role]["sha256"] for role in ROLES
    ):
        raise ValueError("Inputs changed during review. Run it again with unchanged files.")
    _publish(directory, files)
    previews = {role: str(directory / job["preview"]) for role, job in jobs.items() if job["preview"]}
    return {**result, "page": str(directory / "index.html"), "report": str(directory / "report.json"), "previews": previews}
