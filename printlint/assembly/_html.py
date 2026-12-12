"""Offline print view. Assembly poses describe the design, not observed fit."""

from __future__ import annotations

import base64
from html import escape
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image

from ..spec import Submission

if TYPE_CHECKING:
    from . import BuildSheet

_STYLE = """
@page { margin: 12mm }
* { box-sizing: border-box }
body { color: #172838; font: 15px/1.38 system-ui, sans-serif; margin: 0 auto;
       max-width: 850px; padding: 28px 16px; overflow-wrap: anywhere }
header { border-top: 4px solid #14635c; padding-top: 12px }
header, h2 { break-after: avoid }
small, figcaption, footer { color: #485b6a; font-size: .87em }
small, h2 { font-weight: 700; text-transform: uppercase; letter-spacing: .07em }
h1 { font-size: 2em; margin: 0 0 .35em; line-height: 1.15 }
h2 { font-size: .95em; color: #135e59; margin: 1.25em 0 .4em }
strong { float: right; border: 1px solid currentColor; padding: .2em .6em; border-radius: 4px }
figure, p { margin: .45em 0 }
figure, li, tr { break-inside: avoid }
img { display: block; width: 100% }
table { width: 100%; border-collapse: collapse }
th, td { text-align: left; border-bottom: 1px solid #c3cdd2; padding: .3em .65em .3em 0 }
th { font-size: .87em }
td:first-child { width: 44%; font-weight: 600 }
ol, ul { margin: 0; padding-left: 1.6em }
li { margin: .26em 0 }
li::marker { color: #135e59; font-weight: 700 }
footer { margin-top: 1.1em; border-top: 1px solid #82959f; padding-top: .55em }
@media print {
    body { padding: 0; font-size: 9.5pt }
    img { max-height: 99mm; object-fit: contain; filter: invert(1) hue-rotate(180deg) }
}
"""


def _illustration(png: bytes) -> str:
    """Omit the renderer's 44px header: its 'printed pc(s)' are planned, not confirmed."""
    with Image.open(BytesIO(png)) as image:
        panels = image.crop((0, 44, image.width, image.height))
        buffer = BytesIO()
        panels.save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _steps(submission: Submission) -> list[str]:
    roles = {(part.role or Path(part.file).stem).strip().lower(): part.file for part in submission.parts}
    body = roles.get("body") or roles.get("base")
    lid = roles.get("lid")
    if len(submission.parts) != 2 or not body or not lid:
        return [
            "Count and inspect each cooled part. Set aside failed prints and gather the listed hardware.",
            "Check the design instructions for orientation, joining order and hardware placement. Stop if unclear.",
            "Test the intended fit without force. Record any failure; confirm only after checking the full assembly by hand.",
        ]
    instructions = ["Inspect the cooled edges and mating surfaces. Set aside warped or incomplete prints."]
    poses = {instance.file: instance for instance in submission.instances}
    if (
        len(submission.instances) == 2
        and body in poses
        and lid in poses
        and poses[body].rotate_deg == (0, 0, 0)
        and poses[lid].rotate_deg == (180, 0, 0)
    ):
        instructions.insert(0, "For an open tray and cap, print both open-side up. Verify the orientation in your slicer.")
        instructions.append(f"Keep {escape(body)} upright. Flip {escape(lid)} 180° about X so the openings face each other.")
    else:
        instructions.append(f"Set {escape(body)} on a stable surface. Orient {escape(lid)} to match the intended opening.")
    instructions.extend(
        [
            "Align the rim and test the fit gently along the intended closing path. Stop if it binds; do not force it.",
            "Check seating and removal by hand. Reprint any rejected pieces and retry before confirming the complete assembly.",
        ]
    )
    return instructions


def _vector(values: tuple[float, float, float]) -> str:
    return ", ".join(f"{value:g}" for value in values)


def page(sheet: BuildSheet, png: bytes) -> str:
    submission = sheet.submission
    rows = []
    for part in submission.parts:
        good, failed = sheet.counts[part.file]
        rows.append(
            f"<tr><td>{escape(part.file)}</td><td>{escape(part.role or '—')}</td>"
            f"<td>{good} / {part.quantity}</td><td>{failed}</td><td>{part.quantity - good}</td></tr>"
        )
    hardware = "None listed."
    if submission.hardware_items:
        hardware = "Ready" if sheet.hardware_ready else "Pending"
        hardware += " · " + "; ".join(
            f"{item.quantity} × {escape(item.spec or item.kind or 'unspecified')}" for item in submission.fastener_list
        )
    poses = ""
    if submission.instances:
        items = "".join(
            f"<li>{escape(item.file)}: rotate ({_vector(item.rotate_deg)})°, then translate ({_vector(item.translate_mm)}) mm</li>"
            for item in submission.instances
        )
        poses = f"<h2>Design poses · X, Y, Z</h2><ul>{items}</ul>"
    steps = "".join(f"<li>{step}</li>" for step in _steps(submission))
    caption = "Exploded views use the listed design poses." if len(submission.instances) >= 2 else "Part views only; no exploded assembly."
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'">
<title>Assembly sheet · {sheet.fingerprint[:12]}</title><style>{_STYLE}</style></head>
<body><header><strong>Fit: {sheet.fit}</strong><small>Printlint / Build {sheet.fingerprint[:12]}</small>
<h1>Assembly sheet</h1></header>
<figure><img alt="Part views and sections from the design" src="data:image/png;base64,{_illustration(png)}">
<figcaption>{caption} Illustrations do not confirm physical printing or fit.</figcaption></figure>
<h2>Print list · {submission.pieces} required</h2>
<table><thead><tr><th>File</th><th>Role</th><th>Usable / need</th><th>Failed</th><th>Left</th></tr></thead>
<tbody>{"".join(rows)}</tbody></table>
<h2>Hardware</h2><p>{hardware}</p>{poses}
<h2>Manual fit check</h2><ol>{steps}</ol>
<footer>Operator record only. No printer control. &nbsp; Checked by: __________________ &nbsp; Date: __________</footer>
</body></html>"""
