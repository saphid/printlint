"""Offline project snapshot. Only local, generated artifacts are linked."""

from __future__ import annotations

import base64
from html import escape
from io import BytesIO
from pathlib import Path
from typing import Any

from PIL import Image

from ..design import folio

PAGE_START = '<!doctype html><html lang="en"><head><meta charset="utf-8"><!-- printlint-project-1 -->'

STYLE = """
*{box-sizing:border-box} body{margin:0;background:#f5f5ef;color:#182d37;font:16px/1.5 system-ui,sans-serif;overflow-wrap:anywhere}
main{max-width:1080px;padding:24px clamp(16px,4vw,44px) 50px;margin:auto} header,nav,.row{display:flex;align-items:center;
justify-content:space-between;flex-wrap:wrap;gap:10px}header{border-bottom:2px solid;padding-bottom:14px}
header strong{letter-spacing:-.05em;font-size:21px} a{color:#075c73;text-underline-offset:3px;font-weight:600}
a:focus-visible{outline:3px solid #b65416;outline-offset:4px}nav{gap:18px;font-size:14px}
h1,h2,h3,p,figure,dl{margin:0}h1{font-size:clamp(2rem,5vw,3.2rem);letter-spacing:-.055em;line-height:1.1}
h2{font-size:1.55rem;letter-spacing:-.035em}h3{font-size:1.1rem}h2,h3{line-height:1.3}
section{border-top:1px solid #b6c4c3;padding:24px 0}section>*+*,.stack>*+*{margin-top:14px}
.hero{padding:28px 0 22px}.badge,small,dt{font-weight:700;font-size:.8rem;letter-spacing:.06em;text-transform:uppercase}
.badge{display:inline-block;padding:6px 10px;background:#d4eae5;color:#11544f;border-radius:4px}
.note{border-left:5px solid #13776e;padding:14px 18px;background:#e2eee9;margin-bottom:22px}
.stop{border-color:#9d4010;background:#fff0d8;color:#74320f}small,dt,footer,.sub{color:#455d66}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:18px}.design{grid-template-columns:1.3fr 1fr;align-items:center}
img{display:block;width:100%;border-radius:6px}figure{min-width:0}figcaption{font-size:.9rem;margin-top:6px}
dl{display:grid;grid-template-columns:1fr 1fr;gap:14px}dd{margin:0;font-weight:650;font-variant-numeric:tabular-nums}
.card{background:#fff;border:1px solid #c6d2cf;border-radius:10px;padding:18px;min-width:0}
.links{display:flex;flex-wrap:wrap;gap:6px 20px}.links a{font-size:.92rem}code{font: .91em/1.5 ui-monospace,monospace}
.cmd{display:block;background:#152e3b;color:#fff;padding:9px 12px;border-radius:5px;margin-top:8px}
ol{margin-bottom:0;padding-left:1.4em}li+li{margin-top:.5em}li::marker{font-weight:700;color:#0d665c}
summary{cursor:pointer;color:#075c73;font-weight:650}summary+*{margin-top:10px}footer{font-size:.9rem}
@media(max-width:740px){.grid{grid-template-columns:1fr}main{padding-top:12px}.card{padding:14px}.row{align-items:start}}
@media(max-width:410px){dl{grid-template-columns:1fr;gap:8px}}
@media print{@page{margin:12mm}body{font-size:10pt;background:white}main{padding:0}nav{display:none}
.card,figure,li,.note{break-inside:avoid}h2,h3{break-after:avoid}section,.hero{padding:12px 0}
.grid{grid-template-columns:1fr 1fr}.cmd{background:white;color:black;padding:0}a{color:inherit}}
"""

LABELS = {"checked": "Both toolpaths checked", "review-required": "Toolpaths need review", "design-failed": "Design checks failed",
          "design-only": "Design only", "vendor-handoff": "Vendor handoff only"}


def dimensions(values: list[float]) -> str:
    return " × ".join(f"{value:g}" for value in values) + " mm"


def estimates(values: dict[str, Any]) -> str:
    seconds, grams = values["print_time_s"], values["filament_g"]
    duration = "time unavailable"
    if seconds is not None:
        hours, remainder = divmod(round(seconds), 3600)
        duration = f"{hours} h {remainder // 60} min {remainder % 60} s"
    weight = "mass unavailable" if grams is None else f"{grams:.2f} g"
    return f"{weight} · {duration}"


def next_step(result: dict[str, Any]) -> str:
    status, operator = result["status"], result["operator"]
    if status == "design-failed":
        if result["design"]["schema"] == "printlint.folio":
            return folio.STOP
        return "Stop. Resolve the geometry findings in a new revision before slicing."
    if status == "review-required":
        return "Do not print. Review the job findings and correct the cause before preparing a new revision."
    if status == "vendor-handoff":
        if result["design"]["schema"] == "printlint.folio":
            return folio.HANDOFF
        return "No qualified local export. Import each STL separately in your vendor slicer and verify the exact machine, material and orientation."
    if status == "design-only":
        return "Check the dimensions. Only for the non-IS MK4 with the listed settings, prepare both jobs with the preset command."
    if operator["fit"] == "failed":
        return "Fit failed. Stop; do not force the lid. Check calibration and debris. Revise clearance or replace rejected parts before retrying."
    if operator["fit"] == "assembled":
        return "Assembly recorded by the operator. Keep these files and the confirmation record together."
    for part, (usable, failed) in operator["counts"].items():
        if not usable:
            action = "Replace the rejected" if failed else "Prepare the"
            return f"{action} {part}. Verify the machine, PLA, plate and toolpath before manually printing. Inspect the cooled part and record totals."
    return "Both pieces recorded. Test seating and removal by hand, then record the actual fit."


def _image(path: Path, *, design: bool = False) -> str:
    data = path.read_bytes()
    if design:
        with Image.open(BytesIO(data)) as image:
            panels = image.crop((image.width // 2, 44, image.width, image.height // 2 + 22))
            buffer = BytesIO()
            panels.save(buffer, format="PNG")
            data = buffer.getvalue()
    return "data:image/png;base64," + base64.b64encode(data).decode("ascii")


def _findings(items: list[dict[str, Any]]) -> str:
    return "".join(f'<p><b>{"Pass" if item["ok"] else "Check"} · {escape(item["rule"])}</b> — {escape(item["message"])}</p>' for item in items)


def _part(root: Path, result: dict[str, Any], part: dict[str, Any]) -> str:
    name = Path(part["file"]).stem
    job = result["jobs"].get(name)
    usable, failed = result["operator"]["counts"][name]
    content = f'''<article class="card stack"><div class="row"><h3>{name.title()} × {part['quantity']}</h3>
    <a href="design/{name}.stl" download>{name}.stl</a></div>'''
    if "strict" in part:
        orientation = "Wells up" if name == "tray" else "Roof on bed, hooks up"
        content += f'''<p>{orientation} · <a href="design/parts.json">{'Strict pass' if part['strict'] else 'Geometry failed'}</a></p>'''
    if job:
        folder = job["directory"]
        image = _image(root / folder / "preview.png")
        evidence = job["manifest"]["evidence"]
        targets = evidence["first_model_targets"]
        spans = evidence["geometry"]
        status = "Strict pass" if job["strict"] else "Review required"
        content += f'''<a href="{folder}/preview.png"><img src="{image}" alt="{name.title()} toolpaths, four views. Open full size."></a>
        <p><b>{status}</b> · {job['layer_count']} layers · nozzle {targets['nozzle_c']:g} °C / bed {targets['bed_c']:g} °C</p>
        <p>{estimates(job['manifest']['estimates'])}</p>{_findings(job['failures'])}
        <details><summary>Model and first-layer evidence</summary><p>STL: {dimensions(spans['input_extents_mm'])}.<br>
        Model centerline spans and top Z: {dimensions(spans['model_span_and_top_mm'])}.<br>
        Footprint at {spans['footprint_angle_deg']:g}°: {dimensions(spans['input_uv_mm'])} in the STL,
        {dimensions(spans['model_uv_mm'])} between toolpath centerlines.<br>
        Temperatures are commanded targets at first model deposition, not sensor readings.</p></details><div class="links">'''
        if result["status"] == "checked":
            content += f'<a download href="{folder}/job.gcode">{name.title()} G-code</a>'
        content += f'''<a href="{folder}/readback.json">Readback</a><a href="{folder}/manifest.json">Job evidence</a>
        <a href="{folder}/preset.ini">Preset file</a></div>'''
    return content + f'<p><b>{usable} / 1 usable</b> · {failed} failed prints recorded</p></article>'


def _folio_views(root: Path, result: dict[str, Any], preview: str) -> str:
    design = result["design"]
    slide = result["loaded_fit"]["slide"]
    items = "".join(f'<div><dt>{item["count"]} × {escape(name)}</dt><dd>{dimensions(item["size_mm"])}</dd></div>'
                    for name, item in design["items"].items())
    seats = "".join(f'<div><dt>{escape(name)} · seat {item["seat_mm"]:.2f} mm</dt>'
                    f'<dd>Ø {item["push_diameter_mm"]:g} mm probe · {item["push_gap_mm"]:.2f} mm free</dd></div>'
                    for name, item in result["loaded_fit"]["items"].items())
    return f'''<div class="grid design"><figure><a href="design/preview.png"><img src="{preview}" alt="Assembled Folio and exploded view."></a>
    <figcaption>Blue tray · amber cap · <a href="design/preview.png">All views and sections</a>. Exploded view is not the slide path.</figcaption></figure>
    <div class="stack"><div><small>Overall outside</small><h3>{dimensions(result['outside_mm'])}</h3></div>
    <dl>{items}<div><dt>Mass estimate</dt><dd>{result['mass_g']:g} g / 90 g</dd></div>
    <div><dt>SD push opening</dt><dd>Ø {design['sd_push_mm']:g} mm</dd></div>
    <div><dt>Rail gap per side</dt><dd>{design['rail_gap_mm']:g} mm</dd></div></dl></div></div>
    <figure><a href="design/loading.png"><img src="{_image(root / 'design/loading.png')}" alt="Top view: four microSD far, four SD middle, two USB-C near. Hook section at right."></a>
    <figcaption>Ten virtual gauges · outlines show push openings. Cylindrical probes check access, not finger comfort.</figcaption></figure>
    <p><b>Loaded slide: {slide['travel_mm']:g} mm, no interference.</b> With ±{slide['allowance_yz_mm']:g} mm in Y and Z,
    minimum gaps are {slide['tray']['gap_mm']:.2f} mm to the tray and {slide['items']['gap_mm']:.2f} mm to the items.
    Hooks oppose lift. The stop limits closing. <b>No latch prevents opening.</b></p>
    <details><summary>Seat heights and push access</summary><dl>{seats}</dl></details>
    <div class="links"><a href="design/fit.json">Seats, access and slide</a><a href="design/parts.json">Individual checks</a>
    <a href="design/assembly.md">Portable guide</a></div>'''


def _folio_handoff(cards: str) -> str:
    exports = "".join(f"<li>Slice <code>{escape(stl)}</code> alone and export <code>{escape(job)}</code>.</li>"
                      for stl, job in folio.EXPORTS)
    return f'''<div class="card stack"><h3>1. Issue and verify a labeled pair</h3>
    <p>{escape(folio.PAIR_SETUP)}</p><p>{escape(folio.PAIR_PATHS)}</p>
    <div><code class="cmd">{escape(folio.PAIR_COMMAND)}</code>
    <code class="cmd">{escape(folio.PAIR_COMMAND)} --verify</code></div>
    <p>{escape(folio.PAIR_CHECK)}</p>
    <p><strong>{escape(folio.PAIR_EDIT)}</strong></p>
    <h3>2. Export two sliced plates in Bambu Studio</h3>
    <p>{escape(folio.STUDIO_SETUP)}</p><p>{escape(folio.STUDIO_POSITION)}</p>
    <p>{escape(folio.STUDIO_EXPORT)}</p><p>{escape(folio.STUDIO_IMPORT)}</p>
    <ul>{exports}</ul>
    <h3>3. Compare the returned jobs</h3>
    <p>{escape(folio.RETURN_PATHS)}</p>
    <code class="cmd">{escape(folio.RETURN_COMMAND)}</code>
    <p>{escape(folio.RETURN_ERROR)} Otherwise, open <code>../review/index.html</code> in your report folder.</p>
    <ul><li><code>stop</code> (exit 1) · {escape(folio.RETURN_STOP)}</li>
    <li><code>consistent</code> (exit 0) · {escape(folio.RETURN_CONSISTENT)}</li></ul>
    <p class="sub">{escape(folio.RETURN_LIMITS)}</p></div>
    <h3>File inspection only</h3><p>{escape(folio.INSPECT)}</p>
    <code class="cmd">{escape(folio.INSPECT_COMMAND)}</code>
    <h3>Direct STL downloads</h3><p>{escape(folio.DIRECT)} Older guides may show only this option.</p>
    {cards}
    <p>{escape(folio.MANUAL_CHECK)}</p>'''


def _box_views(result: dict[str, Any], preview: str) -> str:
    design = result["design"]
    return f'''<div class="grid design"><figure><a href="design/preview.png"><img src="{preview}" alt="Closed and exploded box with lid above body. Open all eight views."></a>
    <figcaption>Blue body · amber lid · <a href="design/preview.png">All views and sections</a></figcaption></figure>
    <div class="stack"><div><small>Clear inside</small><h3>{dimensions(design['inside_mm'])}</h3></div>
    <div><small>Overall outside</small><h3>{dimensions(result['outside_mm'])}</h3></div>
    <dl><div><dt>Wall / floor / roof</dt><dd>{design['wall_mm']:g} mm</dd></div><div><dt>Engagement</dt><dd>{design['engagement_mm']:g} mm</dd></div>
    <div><dt>Gap per side</dt><dd>{design['clearance_mm']:g} mm</dd></div><div><dt>Latch</dt><dd>None</dd></div></dl></div></div>
    <p>Measured side gap: <b>{result['lateral_gap_mm']:.9g} mm</b>. The roof should touch the rim. Sampled motion is not proof of physical fit.</p>'''


def page(root: Path, result: dict[str, Any]) -> str:
    design, jobs, status = result["design"], result["jobs"], result["status"]
    operator = result["operator"]
    findings = ""
    if result["checks"]:
        expanded = "" if result["geometry_strict"] else "open"
        findings = f'<details {expanded}><summary>Fit measurements and findings</summary>{_findings(result["checks"])}</details>'
    stop = status in ("review-required", "design-failed") or operator["fit"] == "failed"
    preview = _image(root / "design/preview.png", design=True)
    is_folio = design["schema"] == "printlint.folio"
    if is_folio:
        title, material = "Folio · sliding media case", "PETG"
        views = _folio_views(root, result, preview)
        revision = "Change the SD push diameter (15–18 mm) or rail gap per side (0.38–0.55 mm)."
        command = "printlint project ../folio-v2 --from . --sd-push 17.5 --rail-gap 0.42"
        steps = (folio.STOP,) if stop else folio.STEPS
        assembly = "".join(f"<li>{escape(step)}</li>" for step in steps)
    else:
        title, material = "Slip-on box", "PLA"
        views = _box_views(result, preview)
        revision = "To change the inside length, replace LENGTH with millimeters."
        command = "printlint project ../box-v2 --from . --length LENGTH"
        assembly = f'''<li>Inspect cooled parts. Set aside warped or incomplete prints. Clean the rim and lid opening.</li>
        <li>Keep the body upright. Turn the lid over 180° about X and align the long sides.</li>
        <li>Lower it straight down {design['engagement_mm']:g} mm until the roof rests on the rim. Stop if it binds. Never force it.</li>
        <li>Check seating and free removal by hand. If tight, check calibration or revise the side gap.</li>'''
    prep = ""
    if jobs:
        manifest = jobs["body"]["manifest"]
        preset = manifest["preset"]
        prep = f'''<p><b>{escape(preset['machine'])} (non-IS)</b> · {escape(preset['process'])} · {escape(preset['filament'])}<br>
        PrusaSlicer {escape(manifest['engine']['version'])} · {escape(preset['bundle'])} {escape(preset['version'])} · {escape(result['preset'])}</p>
        <p><b>Total estimate: {estimates(result['estimates'])}</b> · excludes manual changeover. Open each image for detail.</p>'''
    elif status == "design-only":
        prep = f'''<p>No jobs yet. Preset: {escape(result['available_preset'])}.
        Requires local PrusaSlicer 2.7.2 and PrusaResearch 1.11.12 on Linux. Run from this project folder:</p>
        <code class="cmd">printlint project . --preset {result['available_alias']}</code>'''
    if is_folio and stop:
        prep = '<p>See the <a href="design/check.json">project checks</a> and <a href="design/parts.json">part checks</a>.</p>'
    else:
        cards = f'''<div class="grid">{''.join(_part(root, result, part) for part in result['parts'])}</div>'''
        if is_folio:
            prep = _folio_handoff(cards)
        else:
            prep += f"<p>One piece per plate, both open side up. Nothing is sent to a printer.</p>\n    {cards}"
    confirmations = "<p>Operator recording is available only for two strictly checked local jobs.</p>"
    if status == "checked":
        confirmations = f'''<p><a href="{operator['sheet']}">Printable assembly sheet</a> · Report actual observations only.
        From this folder, replace PART with body or lid and enter absolute totals. A changed count clears fit.</p>
        <code class="cmd">printlint project . --counts PART USABLE FAILED</code>
        <p>After both parts are usable, choose <code>failed</code> or <code>assembled</code>. Use <code>pending</code> to retract.</p>
        <code class="cmd">printlint project . --fit RESULT</code>'''
    return f'''{PAGE_START}<meta name="viewport" content="width=device-width, initial-scale=1">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'">
    <title>{title} · printlint project</title><style>{STYLE}</style></head><body><main>
    <header><strong>printlint / project</strong><nav><a href="#design">Design</a><a href="#parts">Parts</a><a href="#assembly">Assembly</a></nav></header>
    <div class="hero stack"><div class="row"><h1>{title}</h1><span class="badge {'stop' if stop else ''}">{LABELS[status]}</span></div>
    <p>Geometry: <b>{escape(design['printer'])} · {material} · {'strict pass' if result['geometry_strict'] else 'failed'}</b> &nbsp; / &nbsp;
    Print counts: <b>{'complete' if operator['printed'] else 'incomplete'}</b> &nbsp; / &nbsp; Operator fit: <b>{escape(operator['fit'])}</b></p></div>
    <aside class="note {'stop' if stop else ''}"><strong>Next · </strong>{escape(result['next'])}<br>
    <span class="sub">Snapshot only. Before using files, run <code>printlint project .</code> in this folder and reload. Stop on any error.</span></aside>
    <section id="design"><div class="row"><h2>01 &nbsp; Closed dimensions</h2><small>Length × width × height</small></div>
    {views}
    {findings}
    <div class="links"><a href="design/design.json">Parameters</a><a href="design/brief.toml">Requirements</a><a href="design/check.json">All checks</a>
    <a href="design/inspect.json">Measurements</a><a href="design/submission.json">Parts and poses</a></div>
    <p>{revision} Use a new sibling folder for each revision.</p>
    <code class="cmd">{command}</code></section>
    <section id="parts"><h2>02 &nbsp; Parts and preparation</h2>{prep}</section>
    <section id="assembly"><div class="row"><h2>03 &nbsp; Manual assembly</h2><b>Operator fit: {escape(operator['fit'])}</b></div>
    <ol>{assembly}</ol>{confirmations}</section>
    <footer>Local snapshot · Software checks do not confirm a print or physical fit. Keep the whole folder together.</footer></main></body></html>'''
