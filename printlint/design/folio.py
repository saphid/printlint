"""Folio v1: a fixed media layout with editable push ports and sliding rails."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, ClassVar

import manifold3d as md

from ..geometry import manifold_to_trimesh

REQUEST = (
    "A compact two-piece travel organizer case with a smooth sliding lid (no screws, no magnets, no glue) that holds "
    "4 standard SD cards (24 x 32 x 2.1 mm), 4 microSD cards (11 x 15 x 1.0 mm), and 2 compact USB-C flash drives "
    "(allow 18 x 45 x 10 mm per bay) in tidy separate compartments with finger access to pull cards out. "
    "Both the base tray and sliding lid must print flat without supports and slide together cleanly with clearance "
    "and zero interference. Printer: Bambu P1S, PETG."
)
EXAMPLE = "sliding case for 4 SD cards, 4 microSD cards and 2 USB-C drives"
_SHORT = re.compile(
    r"(?:(?:make|design) (?:me )?)?(?:a )?(?:compact )?(?:sliding(?:[- ]lid)? )?(?:travel )?(?:case|organizer) "
    r"for 4 (?:standard )?sd(?: cards)?, 4 microsd(?: cards)?,? and 2 (?:compact )?usb-c (?:flash )?drives"
    r"(?: (?:on|for) (?:bambu )?p1s (?:in |with )?petg)?\.?"
)
BRIEF = f'''title = "Folio sliding media case"
archetype = "hybrid"
request = "{REQUEST}"
printer = "p1s"
material = "petg"
min_wall_mm = 1.2

[budget]
max_pieces = 2
max_mass_g = 90
max_fasteners = 0
'''


def is_folio_request(text: str) -> bool:
    normalized = " ".join(text.lower().split())
    if normalized == REQUEST.lower() or _SHORT.fullmatch(normalized):
        return True
    if re.search(r"\b(?:folio|organizer|case|sd|microsd|usb)\b", normalized):
        raise ValueError(f"Unsupported organizer constraints. Try '{EXAMPLE}' (P1S/PETG only), or --design folio.")
    return False


@dataclass(frozen=True)
class Folio:
    printer: ClassVar[str] = "p1s"
    sd_push_mm: float = 16.0
    rail_gap_mm: float = 0.38

    def __post_init__(self) -> None:
        for name, value, low, high in (("sd_push_mm", self.sd_push_mm, 15, 18), ("rail_gap_mm", self.rail_gap_mm, 0.38, 0.55)):
            if type(value) not in (int, float) or not low <= value <= high or round(value, 4) != value:
                raise ValueError(f"Set {name} between {low:g} and {high:g} mm, at most four decimal places.")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": "printlint.folio", "version": 1, "units": "mm", "printer": self.printer, "material": "petg",
            "items": {
                "SD": {"count": 4, "size_mm": [24, 32, 2.1]},
                "microSD": {"count": 4, "size_mm": [11, 15, 1]},
                "USB-C": {"count": 2, "size_mm": [18, 45, 10]},
            }, **asdict(self),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Folio:
        if "sd_push_mm" not in data or "rail_gap_mm" not in data:
            raise ValueError("Missing Folio sd_push_mm or rail_gap_mm.")
        design = cls(data["sd_push_mm"], data["rail_gap_mm"])
        if json.dumps(data, sort_keys=True) != json.dumps(design.to_dict(), sort_keys=True):
            raise ValueError("Expected a complete printlint.folio v1 design. Only sd_push_mm and rail_gap_mm are editable.")
        return design


STOP = "Stop. Resolve the failed geometry checks in a new revision."
SUPPORT = ("Check printlint --help for project, handoff and folio-return. "
           "If an older installation lacks one, skip to file inspection.")
HANDOFF = ("For returned jobs, prepare a labeled pair under Parts and preparation in index.html. "
           "Direct downloads are unlabeled. " + SUPPORT)
PAIR_SETUP = ("Run these commands from the project root containing project.json. Choose an unused sibling folder. "
              "If you already have this revision's pair, skip the first command.")
PAIR_PATHS = ('Use your actual paths. Quote paths with spaces, like "../Studio pair". '
              "Keep the same pair path for handoff, verification and return.")
PAIR_FOLDER = "../studio-pair"
PAIR_COMMAND = f"printlint handoff . {PAIR_FOLDER}"
PAIR_CHECK = ("The project and both parts must pass strict checks. Keep only the two labeled STLs and manifest.json together. "
              "Run --verify before import to check all three against this revision. Stop on any error.")
PAIR_EDIT = ("After an edit, issue a fresh labeled pair from the new revision and re-slice both parts, "
             "even if the lid is byte-for-byte identical.")
STUDIO_SETUP = ("In Bambu Studio 02.09.02.65 select P1S (C12), a 0.4 mm standard flow nozzle and Textured PEI Plate. "
                "Use only Bambu PETG HF in slot 1. Select 0.20mm Standard @BBL X1C for the 0.20 mm Standard process. "
                "Check that the printer is still P1S.")
STUDIO_POSITION = ("Turn auto-rotation and supports off. Keep the original scale (100%) and orientation, "
                   "tray wells up and lid roof down with hooks up.")
STUDIO_EXPORT = ("Studio can save several plates in one archive named after a single part. It may suggest an old filename. "
                 "Export one sliced .gcode.3mf per part, with one plate and one labeled object. "
                 "Use fresh filenames outside both the project and the pair folder.")
STUDIO_IMPORT = ("Start with a single empty plate each time. Import from the verified pair. "
                 "Keep the full object names, including the same 32-character ID and .stl.")
TRAY_JOB = "../tray.gcode.3mf"
LID_JOB = "../lid.gcode.3mf"
EXPORTS = (("folio-<id>-tray.stl", TRAY_JOB), ("folio-<id>-lid.stl", LID_JOB))
RETURN_COMMAND = f"printlint folio-return . {PAIR_FOLDER} --tray {TRAY_JOB} --lid {LID_JOB} --out ../review"
RETURN_PATHS = ("Match --tray and --lid to your exports. Give --out a new report folder outside the project and pair every time. "
                "Only its parent should already exist.")
RETURN_ERROR = "On error (exit 2), there is no new report. Check the paths and verify the pair again."
RETURN_STOP = "Check the roles and pair. Resolve the findings before retrying. Renaming an archive cannot fix an internal label."
RETURN_CONSISTENT = "The labels, setup, sampled geometry and strict readback agree."
RETURN_LIMITS = ("This read-only comparison cannot prove origin, print readiness or physical fit. "
                 "It never slices, sends jobs or changes the project. Folio stays a vendor handoff.")
INSPECT = "For other setups, missing labels or older installations, inspect either file without comparing it to a pair."
INSPECT_COMMAND = f"printlint inspect {TRAY_JOB} --json"
DIRECT = ("These unlabeled STLs are for manual slicing only. They lack the ID needed for return review. "
          "Use separate plates with supports off and the orientation in step 2.")
MANUAL_CHECK = ("Before printing manually, confirm the actual printer, nozzle, build plate and filament. "
                "Check both Studio previews for warnings, first layers, ten openings, rails, hooks and the lid stop.")
STEPS = (
    "Inspect cooled parts and clear debris. Keep the tray upright, two drive wells nearest you. Try the empty slide first.",
    "With the cap off, load from above: four microSD cards across the far row, four SD cards in the middle and two USB-C drives near you. "
    "The narrow reliefs between posts are not bays. Stop if anything sits high.",
    "Flip the cap 180° around X. Bring its open end to the left end of the tray. Engage both hooks under the flared edges and slide "
    "right (+X), stop wall trailing on the left. The checked pose leaves 0.40 mm before the stop. Never force it.",
    "Slide left (−X) to remove. Do not pry up. With space below the tray, push through the underside openings and grasp the exposed edges.",
    "The hooks oppose lift and the end wall limits closing. No latch prevents sliding open. Travel retention is unknown.",
)


def guide(passed: bool) -> str:
    if not passed:
        return f"# Folio · Design checks failed\n\n{STOP}\n\n[Project checks](check.json) · [Part checks](parts.json)\n"
    exports = "\n".join(f"- Slice `{stl}` alone and export `{job}`." for stl, job in EXPORTS)
    instructions = "\n".join(f"{number}. {step}" for number, step in enumerate(STEPS, 1))
    return f"""# Folio · P1S / PETG · vendor handoff only

Virtual gauges and cylindrical probes only. Not sliced, printed or physically tested.

**Standalone design export.** Without the original project, skip all commands and use the direct STLs only.

**Managed project.** {SUPPORT}
This guide is `design/assembly.md`. From the project root one level up, run `printlint project .`
and reload `index.html`. Stop on any error.

## 1. Issue and verify a labeled pair

{PAIR_SETUP}

{PAIR_PATHS}

```sh
{PAIR_COMMAND}
{PAIR_COMMAND} --verify
```

{PAIR_CHECK}

**{PAIR_EDIT}**

## 2. Export two sliced plates in Bambu Studio

{STUDIO_SETUP}

{STUDIO_POSITION}

{STUDIO_EXPORT}

{STUDIO_IMPORT}

{exports}

## 3. Compare the returned jobs

{RETURN_PATHS}

```sh
{RETURN_COMMAND}
```

{RETURN_ERROR} Otherwise, open `../review/index.html` in your report folder.

- `stop` (exit 1) · {RETURN_STOP}
- `consistent` (exit 0) · {RETURN_CONSISTENT}

{RETURN_LIMITS}

## File inspection only

{INSPECT}

```sh
{INSPECT_COMMAND}
```

## Direct STLs

{DIRECT}

[tray.stl](tray.stl) · [lid.stl](lid.stl)

{MANUAL_CHECK}

## Manual assembly

![Loading map and rail section](loading.png)

{instructions}

[Assembly and print views](preview.png) · [Loaded measurements](fit.json)
"""


def _grid(value: float) -> int:
    """Join coplanar surfaces on one integer grid before converting to STL."""
    return round(10000 * value)


def _block(left: float, right: float, front: float, back: float, bottom: float = 0, top: float = 11.9) -> md.Manifold:
    return md.Manifold.cube((_grid(right-left), _grid(back-front), _grid(top-bottom))).translate((_grid(left), _grid(front), _grid(bottom)))


def _rail(start: float, end: float, profile: list[tuple[float, float]]) -> md.Manifold:
    section = md.CrossSection([[(_grid(side), _grid(height)) for side, height in profile]])
    rail = section.extrude(_grid(end-start)).transform([[0, 0, 1, _grid(start)], [1, 0, 0, 0], [0, 1, 0, 0]])
    return rail + rail.mirror((0, 1, 0))


def _port(across: float, along: float, diameter: float) -> md.Manifold:
    return md.Manifold.cylinder(_grid(3.5), _grid(diameter) / 2, -1, 64).translate((_grid(across), _grid(along), _grid(-1)))


def _tray(design: Folio) -> md.Manifold:
    walls = [_block(0, 107.1, -34.85, 34.85, top=1.5),
             _rail(0, 107.1, [(33.35, 7.1), (34.85, 7.1), (36.75, 9.5), (36.75, 11.9), (33.35, 11.9)])]
    walls.extend(_block(0, 107.1, front, front+1.5) for front in (-34.85, -14.45, 19.95, 33.35))
    walls.extend(_block(left, left+1.5, -34.85, 34.85) for left in (0, 105.6))
    walls.extend(_block(left, left+1.5, -12.95, 21.45) for left in (26.4, 52.8, 79.2))
    walls.extend(_block(left, left+1.5, -33.35, -14.45) for left in (47.4, 58.2))
    ports = [_port(center, -23.9, 14) for center in (24.45, 82.65)]
    for column in range(4):
        center = 13.95 + 26.4 * column
        ports.extend([_port(center, 3.5, design.sd_push_mm), _block(center-5.75, center+5.75, 21.45, 33.35, -1, 2.5)])
        for front in (-9.95, 14.55):
            walls.append(_block(center-11, center+11, front, front+2.4, top=9.4))
        for left in (center-7.95, center+5.75):
            walls.append(_block(left, left+2.2, 21.45, 33.35, top=10.5))
        for left in (center-9.45, center+7.95):
            walls.extend(_block(left, left+1.5, front, front+3.1) for front in (21.45, 30.25))
    return md.Manifold.batch_boolean(walls, md.OpType.Add) - md.Manifold.batch_boolean(ports, md.OpType.Add)


def _lid(design: Folio) -> md.Manifold:
    inside = 34.85 + design.rail_gap_mm
    edge = inside + 3.4
    hooks = _rail(-1.9, 107.5, [(inside, 5.3), (edge, 5.3), (edge, 12.22), (inside+1.9, 12.22),
                               (inside+1.9, 9.42), (inside, 7.02)])
    roof = _block(-1.9, 107.5, -edge, edge, 12.22, 13.72)
    stop = _block(-1.9, -0.4, -edge, edge, 5.3, 12.22)
    return (roof + stop + hooks).rotate((180, 0, 0)).translate((0, 0, _grid(13.72)))


def write_parts(design: Folio, root: Path) -> dict[str, Any]:
    for name, solid in (("tray", _tray(design)), ("lid", _lid(design))):
        mesh = manifold_to_trimesh(solid.scale((0.0001,)*3))
        if not mesh.is_volume or mesh.body_count != 1:
            raise ValueError(f"Folio {name} must be a single closed solid.")
        mesh.export(root / f"{name}.stl")
    return submission()


def submission() -> dict[str, Any]:
    return {
        "parts": [{"file": f"{name}.stl", "quantity": 1, "role": name, "bodies": 1} for name in ("tray", "lid")],
        "fasteners": [],
        "assembly_instances": [
            {"file": "tray.stl", "translate_mm": [0, 0, 0], "rotate_deg": [0, 0, 0]},
            {"file": "lid.stl", "translate_mm": [0, 0, 13.72], "rotate_deg": [180, 0, 0]},
        ],
    }
