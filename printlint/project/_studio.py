"""Evidence specific to single-object Folio returns from Bambu Studio.

Read the original claims independently. Normal G-code inspection deliberately
allows missing plate numbers, fallback values and other slicers' conventions.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import stat
import zipfile
from io import BytesIO
from typing import Any
from xml.etree import ElementTree as ET

from PIL import Image

from ..gcode import GcodeAnalysis
from . import unique_fields

MAX_ARCHIVE = 8 * 1024 * 1024
_MAX_METADATA = 2 * 1024 * 1024
_PLATE = re.compile(r"Metadata/plate_([1-9][0-9]{0,3})\.gcode")
_VERSION = "02.09.02.65"
_SECONDARY = {"printer_model_id", "nozzle_diameters", "object_id", "plate_id", "plate_number", "plate_index", "plater_id", "skipped"}
_FILAMENT_SELECTORS = ("wall_filament", "sparse_infill_filament", "solid_infill_filament", "support_filament", "support_interface_filament")
_SETTINGS = {
    "printer_model": "Bambu Lab P1S", "printer_settings_id": "Bambu Lab P1S 0.4 nozzle", "printer_variant": "0.4",
    "print_settings_id": "0.20mm Standard @BBL X1C", "print_sequence": "by layer", "enable_support": "0",
    "wall_loops": "2", "sparse_infill_density": "15%",
    **{f"{kind}_extruder_variant": ["Direct Drive Standard", "Direct Drive High Flow"] for kind in ("printer", "print", "filament")},
    "nozzle_diameter": ["0.4"], "extruder_nozzle_diameter": ["0.4"], "nozzle_volume_type": ["Standard"],
    "layer_height": "0.2", "initial_layer_print_height": "0.2", "outer_wall_line_width": "0.42",
    "initial_layer_line_width": "0.5", "elefant_foot_compensation": "0.15", "extruder_offset": ["0x2"],
    "xy_hole_compensation": "0", "xy_contour_compensation": "0", "curr_bed_type": "Textured PEI Plate",
    "printable_area": ["0x0", "256x0", "256x256", "0x256"], "printable_height": "250",
    "bed_exclude_area": ["0x0", "18x0", "18x28", "0x28"], "filament_settings_id": ["Bambu PETG HF @BBL P1S 0.4 nozzle"],
    "filament_vendor": ["Bambu Lab"],
    "filament_ids": ["GFG02"], "filament_type": ["PETG"], "filament_map": ["1"], "filament_density": ["1.28"],
    "filament_diameter": ["1.75"], "nozzle_temperature_initial_layer": ["230", "230"], "nozzle_temperature": ["245", "245"],
    "textured_plate_temp_initial_layer": ["70"], "textured_plate_temp": ["70"],
    "extruder_nozzle_count": ["1"], "filament_nozzle_map": ["0"], "filament_is_support": ["0"], "filament_flow_ratio": ["0.95", "0.952"],
    "has_filament_switcher": "0", "enable_filament_dynamic_map": "0", "spiral_mode": "0", "raft_layers": "0",
    "use_relative_e_distances": "1", "print_flow_ratio": "1", "initial_layer_flow_ratio": "1", "multi_nozzle_diameter_mode": "0",
}


def _require(condition: object, reason: str) -> None:
    if not condition:
        raise ValueError(reason)


def _expect(fields: dict[str, Any], expected: dict[str, Any], source: str) -> None:
    for key, value in expected.items():
        if fields.get(key) != value:
            raise ValueError(f"Missing or conflicting {source} {key}. Expected {value}.")


def _number(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Expected a finite number in Studio plate JSON.")
    return float(value)


def read_archive(data: bytes) -> dict[str, bytes]:
    """Bound the central directory before opening it. Never extract archive paths."""
    _require(len(data) <= MAX_ARCHIVE and data.count(b"PK\x01\x02") <= 32, "Oversized Studio archive or too many members.")
    files: dict[str, bytes] = {}
    with zipfile.ZipFile(BytesIO(data)) as archive:
        names = archive.namelist()
        jobs = [name for name in names if name.lower().endswith(".gcode")]
        _require(len(jobs) == 1 and _PLATE.fullmatch(jobs[0]), "Expected one explicit Metadata/plate_N.gcode.")
        _require(len(names) == len(set(name.casefold() for name in names)), "Duplicate Studio archive member.")
        budget = _MAX_METADATA
        for info in archive.infolist():
            name = info.filename
            _require(info.orig_filename == name and not stat.S_ISLNK(info.external_attr >> 16)
                     and info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                     and not info.flag_bits & 1, "Invalid, linked or unsupported Studio member.")
            limit = MAX_ARCHIVE if name == jobs[0] else min(budget, 256 * 1024)
            _require(info.file_size <= limit, "Oversized G-code or Studio metadata.")
            with archive.open(info) as stream:
                raw = stream.read(limit + 1)
            _require(len(raw) == info.file_size, "Truncated Studio archive member.")
            if name == jobs[0]:
                _require(raw.count(b"\n") <= 250_000 and b"\r" not in raw.replace(b"\r\n", b"") and re.fullmatch(rb"[\t\n\r -~]+", raw)
                         and len(re.findall(rb"(?im)^[ \t]*G[23][ \t]", raw)) <= 5000
                         and all(len(line) <= 32768 for line in raw.splitlines()), "Expected bounded ASCII Studio G-code.")
            else:
                budget -= len(raw)
                if name.lower().endswith((".config", ".xml", ".rels", ".model")):
                    _require(b"\0" not in raw and b"<!" not in raw and raw.count(b"<") <= 4096,
                             "Invalid or oversized Studio XML.")
            files[name] = raw
    return files


def _json(raw: bytes) -> dict[str, Any]:
    data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    if not isinstance(data, dict):
        raise ValueError("Expected a Studio JSON object.")
    _require(len(data) == len({k.strip().casefold() for k in data}), "Duplicate Studio JSON field.")
    json.dumps(data, allow_nan=False)
    return data


def _one(parent: ET.Element, tag: str) -> ET.Element:
    elements = list(parent.iter(tag))
    if len(elements) != 1 or elements[0] not in parent:
        raise ValueError(f"Expected exactly one Studio {tag}.")
    return elements[0]


def _plate(raw: bytes, *, model: bool = False) -> tuple[ET.Element, dict[str, str]]:
    root = ET.fromstring(raw.decode("utf-8"))
    plate = _one(root, "plate")
    allowed = {"metadata"} if model else {"metadata", "object", "filament", "nozzle", "layer_filament_lists"}
    _require(root.tag == "config" and not plate.attrib and all(e.tag in ("header", "plate") for e in root)
             and all(e.tag in allowed and (not len(e) or e.tag == "layer_filament_lists") for e in plate)
             and len(list(root.iter("object"))) == int(not model),
             "Unexpected plate or object in Studio XML.")
    if root.find("header") is not None:
        header = _one(root, "header")
        _require(len(header) == 2 and all(e.tag == "header_item" and not len(e) for e in header)
                 and {e.get("key"): e.get("value") for e in header} == {"X-BBL-Client-Type": "slicer", "X-BBL-Client-Version": _VERSION},
                 "Inconsistent Studio XML header.")
    fields = [(e.attrib["key"], e.attrib["value"]) for e in plate.findall("metadata")]
    _require(len(fields) == len(list(root.iter("metadata"))) == len({key.casefold() for key, _ in fields}),
             "Duplicate or misplaced Studio plate metadata.")
    return plate, dict(fields)


def _references(files: dict[str, bytes], number: int) -> None:
    _, model = _plate(files["Metadata/model_settings.config"], model=True)
    prefix = f"Metadata/plate_{number}"
    links = {"gcode_file": prefix + ".gcode", "pattern_bbox_file": prefix + ".json", "thumbnail_file": prefix + ".png",
             "thumbnail_no_light_file": f"Metadata/plate_no_light_{number}.png", "top_file": f"Metadata/top_{number}.png",
             "pick_file": f"Metadata/pick_{number}.png"}
    _expect(model, {"plater_id": str(number), "filament_maps": "1", **links}, "model")
    _require(model.keys() <= {"plater_id", "plater_name", "filament_maps", "filament_map_mode", "filament_volume_maps", "locked", *links}
             and model.get("filament_volume_maps", "0") == "0", "Unexpected model plate metadata.")
    rels = "Metadata/_rels/model_settings.config.rels"
    sequence = "Metadata/filament_sequence.json"
    allowed = {"[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model", "Metadata/cut_information.xml", rels, sequence,
               "Metadata/model_settings.config", "Metadata/slice_info.config", "Metadata/project_settings.config",
               prefix + ".gcode.md5", prefix + "_small.png", *links.values()}
    _require(set(links.values()) <= files.keys() <= allowed, "Missing or ambiguous Studio plate files or previews.")
    if rels in files:
        root = ET.fromstring(files[rels].decode("utf-8"))
        _require(len(root) == 1 and root[0].tag.endswith("}Relationship") and root[0].get("Target") == "/" + links["gcode_file"]
                 and not root[0].get("TargetMode"), "Conflicting Studio G-code relationship.")
    if "_rels/.rels" in files:
        root = ET.fromstring(files["_rels/.rels"].decode("utf-8"))
        targets = {"/3D/3dmodel.model", "/" + links["thumbnail_file"], "/" + prefix + "_small.png"}
        _require(all(rel.get("Target") in targets and rel.attrib["Target"][1:] in files and not rel.get("TargetMode") for rel in root)
                 and len(root) == len({rel.get("Id") for rel in root}), "Inconsistent Studio preview references.")
    if "3D/3dmodel.model" in files:
        model_xml = ET.fromstring(files["3D/3dmodel.model"].decode("utf-8"))
        _require(not any(e.tag.rpartition("}")[2] in {"object", "item"} for e in model_xml.iter()),
                 "Unexpected additional model object in the sliced archive.")
    if sequence in files:
        assignment = {f"plate_{number}": {"nozzle_sequence": [0], "optimal_assignment": [0], "sequence": [1]}}
        _require(json.dumps(_json(files[sequence]), sort_keys=True) == json.dumps(assignment, sort_keys=True),
                 "Conflicting plate or filament sequence.")
    code = files[links["gcode_file"]]
    digest = hashlib.md5(code, usedforsecurity=False).hexdigest()
    _require(files[prefix + ".gcode.md5"].decode("ascii").lower() == digest, "Studio G-code MD5 mismatch.")


def _mask(raw: bytes, object_id: int) -> None:
    # The observed Studio export uses a single opaque pick colour. This mask
    # is only a consistency check. No vendor image is used in the report.
    _require(raw[16:24] == (512).to_bytes(4, "big") * 2, "Unsupported object pick mask dimensions.")
    try:
        with Image.open(BytesIO(raw), formats=["PNG"]) as image:
            _require(image.size == (512, 512) and image.mode == "RGBA" and not getattr(image, "is_animated", False),
                     "Unsupported object pick mask.")
            image.verify()
        with Image.open(BytesIO(raw), formats=["PNG"]) as image:
            colors = image.getcolors(2)
            _require(colors and {color for _, color in colors} == {(0, 0, 0, 0), (object_id, 0, 0, 255)},
                     "The object pick mask does not identify the single XML object.")
    except (OSError, SyntaxError) as error:
        raise ValueError("Damaged Studio object pick mask.") from error


def _motion_z(words: list[str], z: float, layer: int, labeled: bool, print_target_seen: bool) -> float:
    # The general inspector groups deposits near a layer marker. This fixed
    # process also needs the commanded Z, excluding travel hops and retraction.
    axes = {word[0]: word[1:] for word in words}
    _require(len(axes) == len(words) and all(re.fullmatch(r"[XYZIJPEF]-?\d*\.?\d+", word) for word in words),
             "Ambiguous Studio motion.")
    if "Z" in axes:
        z = float(axes["Z"])
    if float(axes.get("E", "0")) > 0 and ("X" in axes or "Y" in axes or "Z" in axes):
        _require(labeled, "Material deposited outside the layer's OBJECT_ID or in a skip block.")
        _require(layer == 1 or print_target_seen, "Expected the 245 °C heater target before layer 2 deposition.")
        _require(abs(z - layer / 5) < .0001 and "Z" not in axes, f"Unexpected deposited Z on layer {layer}.")
    return z


def _configuration(lines: list[str], settings: dict[str, Any]) -> None:
    effective = {}
    for line in lines:
        key, sep, value = line.removeprefix("; ").partition(" = ")
        _require(line.startswith("; ") and sep and re.fullmatch("[A-Za-z0-9_]+", key), "Malformed Studio configuration.")
        _require(key.lower() not in effective, f"Duplicate G-code setting {key}.")
        effective[key.lower()] = value[1:-1] if value.startswith('"') and value.endswith('"') else value
    for key, value in settings.items():
        if key == "print_compatible_printers":
            value = '";"'.join(value)
        elif isinstance(value, list):
            value = ",".join(value) if key in ("printable_area", "bed_exclude_area") else value[0]
        _expect(effective, {key: value}, "G-code")
    _require(not (effective.keys() & _SECONDARY),
             "Unexpected or conflicting G-code machine or object claims.")


def _gcode(code: bytes, settings: dict[str, Any], object_id: str, layers: int, seconds: float, grams: float, meters: float) -> str:
    lines = code.decode("ascii").rstrip().splitlines()
    markers = ["HEADER_BLOCK_START", "HEADER_BLOCK_END", "CONFIG_BLOCK_START", "CONFIG_BLOCK_END",
               "EXECUTABLE_BLOCK_START", "MACHINE_START_GCODE_END", "MACHINE_END_GCODE_START", "EXECUTABLE_BLOCK_END"]
    blocks = [f"; {key}" for key in markers]
    _require([line for line in lines if line in blocks] == blocks and lines[0] == blocks[0] and lines[-1] == blocks[-1],
             "Missing, repeated or misordered Studio G-code blocks.")
    start, end = lines.index(blocks[2]), lines.index(blocks[3])
    _configuration(lines[start+1:end], settings)
    del lines[start:end+1]
    claims = "\n".join(lines)

    def header(key: str) -> str:
        values = re.findall(rf"(?i); *{re.escape(key)} *[:=] *([^;\r\n]*)", claims)
        _require(len(values) == 1, f"Expected one G-code {key}.")
        return values[0].strip()

    _require(lines[1] == f"; BambuStudio {_VERSION}" and header("filament") == "1" and header("filament_density") == "1.28"
             and header("filament_diameter") == "1.75", "Missing or inconsistent Studio filament header.")
    duration = re.fullmatch(r"(?:(\d+)d *)?(?:(\d+)h *)?(?:(\d+)m *)?(?:(\d+)s)?", header("total estimated time"))
    _require(duration and sum(int(n or 0) * scale for n, scale in zip(duration.groups(), (86400, 3600, 60, 1), strict=True)) == seconds
             and float(header("total filament weight [g]")) == grams
             and abs(float(header("total filament length [mm]")) / 1000 - meters) <= .00501,
             "Conflicting plate and G-code time or material estimates.")
    _require(int(header("total layer number")) == layers and abs(float(header("max_z_height")) - layers / 5) < .0001,
             "Inconsistent layer count or top Z.")
    _require(not re.search(r"(?im)^[ \t]*(?:M62[45]|M486|EXCLUDE_OBJECT|;[ \t]*(?:(?:start |stop )?printing object|"
                           r"SKIPTYPE:(?! *timelapse *$)|filament (?:used|weight)|(?:printer_\w+|nozzle_\w+|filament_type) *[:=]))", claims),
             "Unsupported object mask, skip instruction or conflicting G-code metadata.")
    _layers(lines, settings, object_id, layers)
    return lines[1].removeprefix("; ")


def _layers(lines: list[str], settings: dict[str, Any], object_id: str, layers: int) -> None:
    layer, z = 0, 0.
    model = False
    skipping: list[str] | None = None
    modes: list[str] = []
    marks: list[tuple[int, str]] = []
    print_target_seen = False
    for raw in lines:
        line = raw.strip()
        if line.startswith(";"):
            claim = line[1:].strip()
            if claim == "MACHINE_START_GCODE_END":
                model = True
            elif model and claim == "SKIPPABLE_START":
                _require(skipping is None, "Nested Studio skip block.")
                skipping = []
            elif model and claim == "SKIPPABLE_END":
                _require(skipping == ["SKIPTYPE: timelapse", "M622.1", "M1002", "M622", "M971", "M1004", "M623"],
                         "Unexpected Studio skip block.")
                skipping = None
            elif skipping is not None and claim.startswith("SKIPTYPE:"):
                skipping.append(claim)
            elif claim == "CHANGE_LAYER":
                _require(model and skipping is None and modes == ["G90", "G21", "M83"], "Unsupported model motion mode or skip block.")
                layer += 1
            elif claim.upper().startswith("OBJECT_ID"):
                _require(model and skipping is None, "Unexpected object outside the model or in a skip block.")
                _require(claim == f"OBJECT_ID: {object_id}", "G-code OBJECT_ID disagrees with the XML object.")
                marks.append((layer, "object"))
            elif claim.startswith("Z_HEIGHT:"):
                _require(abs(float(claim[9:]) - layer / 5) < .0001, "Unexpected G-code Z_HEIGHT.")
                marks.append((layer, "z"))
            elif claim.startswith("LAYER_HEIGHT:"):
                _require(abs(float(claim[13:]) - .2) < .00001, "Unsupported G-code layer height.")
                marks.append((layer, "height"))
            elif claim.startswith("curr_bed_type"):
                _require(claim == "curr_bed_type=Textured PEI Plate", "Conflicting G-code bed type.")
            elif claim.startswith("===== machine:"):
                _require(claim.split()[2] == "P1S-0.4", "Conflicting G-code machine.")
            elif claim == "MACHINE_END_GCODE_START":
                _require(layer == layers and skipping is None, "Missing or extra Studio layers or incomplete skip block.")
                model = False
                layer = 0
            elif (match := re.match(r"(\w+)\s*[:=]", claim)) and match[1] not in ("filament_density", "filament_diameter"):
                _require(match[1].lower() not in settings and match[1].lower() not in _SECONDARY,
                         "Unexpected or conflicting G-code settings outside configuration.")
            continue
        command = line.partition(";")[0].strip().upper()
        if command.startswith("T"):
            _require(not layer and command in ("T0", "T1000", "T255"), "Unexpected material slot in G-code.")
        if command.startswith(("M620 ", "M621 ")):
            _require(not layer and command.split()[1:] in (["M"], ["S0A"], ["S255"]), "Conflicting material slot selection.")
        if model and command:
            op, *words = command.split()
            if skipping is not None:
                skipping.append(op)
            elif op in {"G90", "G21", "M83"} and not layer:
                modes.append(command)
            elif op in {"G0", "G1", "G2", "G3"}:
                z = _motion_z(words, z, layer, marks[-1:] == [(layer, "object")], print_target_seen)
            elif op in {"M104", "M109", "M140", "M190"}:
                _require(not print_target_seen and layer == 2 and command == "M104 M S245", "Unexpected model heater target.")
                print_target_seen = True
            else:
                _require(op in {"G17", "M106", "M981", "M73", "M991", "M204", "M1003"},
                         "Unsupported model motion mode, skip instruction or command.")
    _require(print_target_seen, "Missing model heater target.")
    _require(marks == [(n, tag) for n in range(1, layers+1) for tag in ("z", "height", "object")],
             "Expected one Z, height and OBJECT_ID on every layer.")


def evidence(files: dict[str, bytes], analysis: GcodeAnalysis) -> dict[str, Any]:
    """Bind a single explicit plate to its internal labels and actual readback."""
    number = analysis.plate_number
    _references(files, number)
    prefix = f"Metadata/plate_{number}"
    plate, meta = _plate(files["Metadata/slice_info.config"])
    _expect(meta, {"index": str(number), "printer_model_id": "C12", "nozzle_diameters": "0.4", "filament_maps": "1",
                   "support_used": "false", "outside": "false", "label_object_enabled": "false"}, "slice")
    optional = {"extruder_type": "0", "nozzle_volume_type": "0", "pause_count": "0", "support_material_on_wipe_tower": "false",
                "enable_filament_dynamic_map": "false", "has_filament_switcher": "false", "multi_nozzle_diameter_mode": "0",
                "limit_filament_maps": "0"}
    _expect(meta, {k: v for k, v in optional.items() if k in meta}, "slice")
    _require(meta.keys() <= {"index", "printer_model_id", "nozzle_diameters", "filament_maps", "support_used", "outside",
                             "label_object_enabled", "prediction", "weight", "first_layer_time", "timelapse_type", *optional},
             "Unexpected slice metadata.")
    obj = _one(plate, "object").attrib
    _expect(obj, {"skipped": "false"}, "slice object")
    name = obj["name"]
    _require(0 < len(name) <= 255 and name.isprintable() and obj.keys() == {"name", "identify_id", "skipped"},
             "Invalid object name or extra object claims.")
    oid = obj["identify_id"]
    _require(re.fullmatch("[1-9][0-9]{0,2}", oid), "Invalid Studio identify_id.")
    _mask(files[f"Metadata/pick_{number}.png"], int(oid))
    filament = _one(plate, "filament").attrib
    _expect(filament, {"id": "1", "type": "PETG", "tray_info_idx": "GFG02", "used_for_object": "true",
                       "used_for_support": "false", "directly_used": "true", "volume_type": "Standard"}, "filament")
    nozzle = _one(plate, "nozzle").attrib
    _expect(nozzle, {"id": "0", "extruder_id": "1", "volume_type": "Standard"}, "nozzle")
    _require(float(filament["nozzle_diameter"]) == float(nozzle["nozzle_diameter"]) == .4, "Conflicting nozzle diameters.")
    layers = analysis.layer_count
    slots = _one(_one(plate, "layer_filament_lists"), "layer_filament_list")
    _expect(slots.attrib, {"filament_list": "0", "layer_ranges": f"0 {layers-1}"}, "layer assignment")
    box = _json(files[prefix + ".json"])
    objects = box["bbox_objects"]
    _require(isinstance(objects, list) and len(objects) == 1 and isinstance(objects[0], dict), "Expected exactly one bbox object.")
    item = objects[0]
    _require(item.get("name") == name, "The object names in slice XML and plate JSON disagree.")
    _require(box.keys() <= {"bbox_all", "bbox_objects", "bed_type", "filament_colors", "filament_ids", "first_extruder",
                            "first_layer_time", "is_seq_print", "nozzle_diameter", "version"}
             and item.keys() <= {"id", "bbox", "area", "name", "layer_height"}, "Unexpected plate or object metadata.")
    _require(type(item["id"]) is int and item["id"] > 0 and "skipped" not in item, "Invalid bbox object ID or skip flag.")
    _require(isinstance(item["bbox"], list) and len(item["bbox"]) == 4 and item["bbox"] == box["bbox_all"],
             "Object and plate footprints disagree.")
    _require(abs(_number(item["layer_height"]) - .2) < 1e-6 and abs(_number(box["nozzle_diameter"]) - .4) < 1e-6,
             "Expected a 0.4 mm nozzle and 0.20 mm layers.")
    color = filament["color"]
    _expect(box, {"bed_type": "textured_plate", "filament_colors": [color]}, "plate JSON")
    _require(re.fullmatch("#[0-9a-fA-F]{6}", color) and box["is_seq_print"] is False and type(box["first_extruder"]) is int
             and box["first_extruder"] == 0 and json.dumps(box["filament_ids"]) == "[0]", "Inconsistent plate material or extruder.")
    settings: dict[str, Any] = {**_SETTINGS, "filament_colour": [color]}
    project = _json(files["Metadata/project_settings.config"])
    _expect(project, {**settings, "version": _VERSION}, "project")
    # These selectors are one-based. Keep the choice so the embedded config
    # must agree even when automatic and explicit selection use the same slot.
    for key in _FILAMENT_SELECTORS:
        slot = project.get(key)
        _require(slot in ("0", "1"), f"Missing or unsupported project {key}. Expected automatic (0) or the only filament (1).")
        settings[key] = slot
    compatible = project.get("print_compatible_printers")
    _require(isinstance(compatible, list) and all(isinstance(s, str) for s in compatible)
             and settings["printer_settings_id"] in compatible, "Missing or incompatible process printer list.")
    settings["print_compatible_printers"] = compatible
    _require(_SECONDARY.isdisjoint(k.strip().casefold() for k in project), "Unexpected secondary printer, plate or object settings.")
    seconds, grams, meters = float(meta["prediction"]), float(meta["weight"]), float(filament["used_m"])
    _require(0 < seconds == analysis.print_time_s and 0 < grams == float(filament["used_g"]) == analysis.filament_g
             and 0 < meters < 100 and 0 < _number(box["first_layer_time"]) < seconds
             and abs(float(meta["first_layer_time"]) - box["first_layer_time"]) < .001, "Missing or conflicting Studio estimates.")
    code = files[prefix + ".gcode"]
    version = _gcode(code, settings, oid, layers, seconds, grams, meters)
    _require(analysis.first_deposition and analysis.first_deposition.z == .2 and analysis.layer_height_mm == .2,
             "Missing or unexpected first deposit or layer height.")
    _require(analysis.object_names == (name,) and analysis.used_filament_count == 1 and not analysis.tool_changes
             and analysis.nozzle_temp_c == 230 and analysis.bed_temp_c == 70 and not analysis.support_length_mm,
             "Unexpected object, first-layer temperatures, material change or support deposition.")
    return {"studio": version, "settings": settings, "name": name, "identify_id": int(oid), "bbox_id": item["id"],
            "bbox_mm": [_number(x) for x in item["bbox"]], "area_mm2": _number(item["area"]),
            "gcode_sha256": hashlib.sha256(code).hexdigest(), "filament_m": meters}
