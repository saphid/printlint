"""Declarations in the PrusaSlicer 2.7.2 SL1 writer's two flat INIs."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import NamedTuple

from ._archive import Member

MAX_LAYERS = 500
CONFIG = "config.ini"
SLICER = "prusaslicer.ini"
JSON = "config.json"
_PAIRS = {
    "printerModel": "printer_model",
    "printerVariant": "printer_variant",
    "printerProfile": "printer_settings_id",
    "printProfile": "sla_print_settings_id",
    "materialName": "sla_material_settings_id",
    "layerHeight": "layer_height",
    "expTime": "exposure_time",
    "expTimeFirst": "initial_exposure_time",
    "numFade": "faded_layers",
    "hollow": "hollowing_enable",
    "expUserProfile": "material_print_speed",
}
_SPEED = {"fast": "0", "slow": "1", "high_viscosity": "2"}
_JOB = {*_PAIRS, "action", "jobDir", "prusaSlicerVersion", "numFast", "numSlow"}
_OPTIONAL = {"printTime", "usedMaterial", "fileCreationTimestamp"}
_SLICER = {
    *_PAIRS.values(), "printer_technology", "sla_archive_format", "bed_shape", "max_print_height",
    "display_width", "display_height", "display_pixels_x", "display_pixels_y", "display_orientation",
    "display_mirror_x", "display_mirror_y", "initial_layer_height", "gamma_correction",
    "min_exposure_time", "max_exposure_time", "min_initial_exposure_time", "max_initial_exposure_time",
    "supports_enable", "support_tree_type", "support_object_elevation", "pad_enable", "pad_around_object",
    "pad_wall_thickness", "pad_wall_height", "support_head_front_diameter", "support_head_penetration",
    "support_head_width", "elefant_foot_compensation",
}
_OVERRIDE_TARGETS = {
    "support_head_front_diameter", "support_head_penetration", "support_head_width", "support_pillar_diameter",
    "branchingsupport_head_front_diameter", "branchingsupport_head_penetration", "branchingsupport_head_width",
    "branchingsupport_pillar_diameter", "relative_correction_x", "relative_correction_y", "relative_correction_z",
    "support_points_density_relative", "elefant_foot_compensation",
}
_FLAGS = {"hollow", "hollowing_enable", "display_mirror_x", "display_mirror_y", "supports_enable", "pad_enable", "pad_around_object"}
_INTS = {
    "numFast", "numSlow", "numFade", "faded_layers", "display_pixels_x", "display_pixels_y", "expUserProfile",
    "support_points_density_relative",
}
_FLOATS = {
    *_OVERRIDE_TARGETS, "layerHeight", "expTime", "expTimeFirst", "usedMaterial", "printTime", "max_print_height",
    "display_width", "display_height", "layer_height", "initial_layer_height", "exposure_time", "initial_exposure_time",
    "min_exposure_time", "max_exposure_time", "min_initial_exposure_time", "max_initial_exposure_time",
    "gamma_correction", "support_object_elevation", "pad_wall_thickness", "pad_wall_height",
}
# PrusaSlicer 2.7.2 PrintConfig setting bounds, independent of the chosen material.
_MAXIMUMS = {
    "gamma_correction": 1, "support_object_elevation": 150, "pad_wall_thickness": 30, "pad_wall_height": 30,
    "support_head_width": 20, "branchingsupport_head_width": 20, "support_pillar_diameter": 15,
    "branchingsupport_pillar_diameter": 15,
}
_REPORTED = _SLICER | _OVERRIDE_TARGETS | _JOB | _OPTIONAL
_DECIMAL = re.compile(r"[0-9]{1,15}(?:\.[0-9]{1,18})?")


class _Machine(NamedTuple):
    printer: str
    display_px: tuple[int, int]
    display_mm: tuple[float, float]
    bed_bounds_mm: tuple[float, float, float, float]


# Prusa Research bundle 1.11.12. The active rectangle excludes the margins.
_MACHINES = {
    "SL1S": _Machine("Original Prusa SL1S SPEED", (2560, 1620), (128, 81), (0.5, 0.5, 127.5, 80.5)),
    "SL1": _Machine("Original Prusa SL1", (2560, 1440), (120.96, 68.04), (1.48, 1.02, 119.48, 67.02)),
}


@dataclass(frozen=True, slots=True)
class Declaration:
    """Per-source job values. Time and resin are estimates from the writer."""

    source: str
    layer_count: int | None
    layer_height_mm: float | None
    exposure_s: float | None
    initial_exposure_s: float | None
    estimated_time_s: float | None
    estimated_resin_ml: float | None


@dataclass(frozen=True, slots=True)
class ResinSettings:
    """Consistent, complete declarations for the reviewed writer and display."""

    model: str
    variant: str
    printer_profile: str
    print_profile: str
    material: str
    display_px: tuple[int, int]
    display_mm: tuple[float, float]
    bed_bounds_mm: tuple[float, float, float, float]
    max_print_height_mm: float
    orientation: str
    mirror_x: bool
    mirror_y: bool
    gamma_correction: float
    layer_height_mm: float
    initial_layer_height_mm: float
    exposure_s: float
    initial_exposure_s: float
    exposure_limits_s: tuple[float, float]
    initial_exposure_limits_s: tuple[float, float]
    fade_layers: int
    material_print_speed: str
    hollow: bool
    supports: bool
    pad: bool
    pad_around_object: bool
    pad_wall_height_mm: float
    pad_wall_thickness_mm: float
    support_object_elevation_mm: float
    support_head_front_diameter_mm: float
    support_head_penetration_mm: float
    support_head_width_mm: float
    elephant_foot_compensation_mm: float

    @property
    def pitch_mm(self) -> float:
        """Both reviewed displays have square pixels."""
        return self.display_mm[0] / self.display_px[0]


def _unique(pairs: list[tuple[str, str]]) -> dict[str, str]:
    if len(pairs) > 256 or len({key.casefold() for key, _ in pairs}) != len(pairs):
        raise ValueError("Duplicate or excessive metadata keys")
    return dict(pairs)


def _ini(text: str) -> dict[str, str]:
    pairs: list[tuple[str, str]] = []
    for line in text.split("\n"):
        if not line.strip() or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,95}", key) or len(value) > 2048 or len(pairs) >= 256:
            raise ValueError("Malformed flat INI")
        pairs.append((key, value.strip()))
    return _unique(pairs)


def _json(text: str) -> dict[str, str]:
    # A JSON job is always review-only. Cap nesting before parsing, including
    # unknown subobjects, and keep just the shared job declarations.
    depth = 0
    quoted = escaped = False
    for c in text:
        if escaped:
            escaped = False
        elif quoted and c == "\\":
            escaped = True
        elif c == '"':
            quoted = not quoted
        elif not quoted and c in "[{":
            depth += 1
            if depth > 12:
                raise ValueError("Excessive JSON depth")
        elif not quoted and c in "]}":
            depth -= 1

    def number(token: str) -> Decimal:
        if not _DECIMAL.fullmatch(token.removeprefix("-")):
            raise ValueError("Invalid JSON number")
        return Decimal(token)

    obj = json.loads(text, object_pairs_hook=_unique, parse_constant=number, parse_float=number, parse_int=number)
    if not isinstance(obj, dict):
        raise ValueError("Expected JSON object")
    fields = {}
    for key, value in obj.items():
        if key not in _JOB and key not in _OPTIONAL:
            continue
        if isinstance(value, Decimal) and key in _FLOATS | _INTS | _FLAGS:
            value = format(value, "f")
        if not isinstance(value, str) or len(value) > 2048:
            raise ValueError(f"Invalid JSON job field {key}")
        fields[key] = value
    return fields


def _values(name: str, member: Member) -> dict[str, str]:
    text = member.read().decode("utf-8")
    if "\0" in text:
        raise ValueError("Invalid metadata text")
    fields = _json(text) if name == JSON else _ini(text)
    for key, value in fields.items():
        if key not in _REPORTED and not key.startswith("material_ow_"):
            continue
        field = key.removeprefix("material_ow_")
        if not value or not value.isprintable():
            raise ValueError(f"Invalid {name} field {key}")
        if field in _FLAGS and value not in ("0", "1"):
            raise ValueError(f"Invalid flag {key}")
        if field in _INTS and not re.fullmatch(r"[0-9]{1,9}", value):
            raise ValueError(f"Invalid integer {key}")
        if field in _FLOATS and not _DECIMAL.fullmatch(value):
            raise ValueError(f"Invalid number {key}")
        if field == "bed_shape":
            points = [point.split("x") for point in value.split(",")]
            if len(points) != 4 or any(len(p) != 2 or not all(map(_DECIMAL.fullmatch, p)) for p in points):
                raise ValueError("Invalid rectangular bed_shape")
        if field in ("layerHeight", "layer_height", "initial_layer_height", "expTime", "expTimeFirst",
                     "exposure_time", "initial_exposure_time") and float(value) == 0:
            raise ValueError(f"Expected positive {key}")
    return fields


def _declaration(source: str, values: dict[str, str]) -> Declaration:
    counts = [int(values[key]) for key in ("numFast", "numSlow") if key in values]
    count = sum(counts) if len(counts) == 2 else None
    if sum(counts) > MAX_LAYERS or count == 0:
        raise ValueError("Invalid declared layer count")

    def optional(field: str) -> float | None:
        return float(values[field]) if field in values else None

    return Declaration(source, count, optional("layerHeight"), optional("expTime"), optional("expTimeFirst"),
                       optional("printTime"), optional("usedMaterial"))


def _equal(field: str, value: str, other: str) -> bool:
    if field in _FLOATS or field in _INTS:
        return Decimal(value) == Decimal(other)
    if field == "bed_shape":
        return list(map(Decimal, re.split("[x,]", value))) == list(map(Decimal, re.split("[x,]", other)))
    return value == other


class Metadata:
    def __init__(self, members: dict[str, Member]):
        self.missing: set[str] = set()
        self.conflicts: set[str] = set()
        self.unsupported: set[str] = set()
        self.sources: dict[str, dict[str, str]] = {}
        for name in (CONFIG, JSON, SLICER):
            if name not in members:
                if name != JSON:
                    self.missing.add(name)
                continue
            values = _values(name, members[name])
            required = _SLICER if name == SLICER else _JOB
            self.missing.update(f"{name}.{key}" for key in required - values.keys())
            if name == CONFIG and values.keys() - _JOB - _OPTIONAL:
                self.unsupported.add("extra config.ini fields")
            if name == SLICER and values.keys() & (_JOB | _OPTIONAL):
                self.unsupported.add("job fields in prusaslicer.ini")
            # Omit unrelated notes, expressions and other unreviewed data.
            self.sources[name] = {k: v for k, v in values.items() if k in _REPORTED or k.startswith("material_ow_")}
        self.declarations = tuple(_declaration(k, v) for k, v in self.sources.items() if k != SLICER)
        prefixes = {v["jobDir"] for k, v in self.sources.items() if k != SLICER and "jobDir" in v}
        if not prefixes:
            raise ValueError("Missing jobDir in job metadata")
        if len(prefixes) > 1:
            raise ValueError("Conflicting jobDir in config.ini and config.json")
        self.prefix = prefixes.pop()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,99}", self.prefix) or ".." in self.prefix:
            raise ValueError("Unsafe jobDir")

    def resolve(self, count: int, mask_px: tuple[int, int]) -> ResinSettings | None:
        ini = self.sources.get(CONFIG, {})
        profile = self.sources.get(SLICER, {})
        if JSON in self.sources:
            self.unsupported.add(JSON)
            other = self.sources[JSON]
            self.conflicts.update(k for k in ini.keys() & other.keys() if not _equal(k, ini[k], other[k]))
        if "prusaSlicerVersion" in ini and not re.fullmatch(r"PrusaSlicer-2\.7\.2(?:\+[A-Za-z0-9._-]+)?", ini["prusaSlicerVersion"]):
            self.unsupported.add("prusaSlicerVersion")
        if "action" in ini and ini["action"] != "print":
            self.unsupported.add("action")
        for declared in self.declarations:
            if declared.layer_count is not None and declared.layer_count != count:
                self.conflicts.add("layer count")
            values = self.sources[declared.source]
            self.conflicts.update(k for k in values.keys() & profile.keys() if not _equal(k, values[k], profile[k]))
            for key, field in _PAIRS.items():
                if key not in values or field not in profile:
                    continue
                value = profile[field]
                if field == "material_print_speed":
                    value = _SPEED.get(value, "-1")
                if not _equal(key, values[key], value):
                    self.conflicts.add(key)

        self._check_machine(profile, mask_px)
        self._check_process(profile, count)
        if self.missing or self.conflicts or self.unsupported:
            return None
        machine = _MACHINES[profile["printer_model"]]
        return ResinSettings(
            model=profile["printer_model"], variant=profile["printer_variant"],
            printer_profile=profile["printer_settings_id"], print_profile=profile["sla_print_settings_id"],
            material=profile["sla_material_settings_id"], display_px=machine.display_px, display_mm=machine.display_mm,
            bed_bounds_mm=machine.bed_bounds_mm, max_print_height_mm=float(profile["max_print_height"]),
            orientation=profile["display_orientation"], mirror_x=profile["display_mirror_x"] == "1",
            mirror_y=profile["display_mirror_y"] == "1", gamma_correction=float(profile["gamma_correction"]),
            layer_height_mm=float(profile["layer_height"]),
            initial_layer_height_mm=float(profile["initial_layer_height"]), exposure_s=float(profile["exposure_time"]),
            initial_exposure_s=float(profile["initial_exposure_time"]),
            exposure_limits_s=(float(profile["min_exposure_time"]), float(profile["max_exposure_time"])),
            initial_exposure_limits_s=(float(profile["min_initial_exposure_time"]), float(profile["max_initial_exposure_time"])),
            fade_layers=int(profile["faded_layers"]),
            material_print_speed=profile["material_print_speed"], hollow=profile["hollowing_enable"] == "1",
            supports=profile["supports_enable"] == "1", pad=profile["pad_enable"] == "1",
            pad_around_object=profile["pad_around_object"] == "1", pad_wall_height_mm=float(profile["pad_wall_height"]),
            pad_wall_thickness_mm=float(profile["pad_wall_thickness"]),
            support_object_elevation_mm=float(profile["support_object_elevation"]),
            support_head_front_diameter_mm=float(profile["support_head_front_diameter"]),
            support_head_penetration_mm=float(profile["support_head_penetration"]),
            support_head_width_mm=float(profile["support_head_width"]),
            elephant_foot_compensation_mm=float(profile["elefant_foot_compensation"]),
        )

    def _check_machine(self, profile: dict[str, str], mask_px: tuple[int, int]) -> None:
        if {"display_pixels_x", "display_pixels_y", "display_orientation"} <= profile.keys():
            display = (int(profile["display_pixels_x"]), int(profile["display_pixels_y"]))
            expected_px = display[::-1] if profile["display_orientation"] == "portrait" else display
            if mask_px != expected_px:
                self.conflicts.add("mask dimensions")
        models = {v["printerModel"] for v in self.sources.values() if "printerModel" in v}
        if "printer_model" in profile:
            models.add(profile["printer_model"])
        for model in models:
            machine = _MACHINES.get(model)
            if machine is None:
                self.unsupported.add("printerModel")
                continue
            if mask_px != machine.display_px[::-1]:
                self.conflicts.add("mask dimensions")
            x0, y0, x1, y1 = machine.bed_bounds_mm
            expected = {
                "printer_settings_id": machine.printer, "printer_variant": "default", "printer_technology": "SLA",
                "sla_archive_format": "SL1", "max_print_height": "150", "display_orientation": "portrait",
                "display_mirror_x": "1", "display_mirror_y": "0", "display_width": str(machine.display_mm[0]),
                "display_height": str(machine.display_mm[1]), "display_pixels_x": str(machine.display_px[0]),
                "display_pixels_y": str(machine.display_px[1]),
                "min_exposure_time": "1", "max_exposure_time": "120",
                "min_initial_exposure_time": "1", "max_initial_exposure_time": "300",
                "bed_shape": f"{x0}x{y0},{x1}x{y0},{x1}x{y1},{x0}x{y1}",
            }
            for key, value in expected.items():
                if key in profile and not _equal(key, profile[key], value):
                    self.conflicts.add(key)
            for values in self.sources.values():
                if "printerVariant" in values and values["printerVariant"] != "default":
                    self.conflicts.add("printerVariant")
                if "printerProfile" in values and values["printerProfile"] != machine.printer:
                    self.conflicts.add("printerProfile")

    def _check_process(self, profile: dict[str, str], count: int) -> None:
        for field in ("exposure_time", "initial_exposure_time"):
            low, high = "min_" + field, "max_" + field
            if {field, low, high} <= profile.keys() and not Decimal(profile[low]) <= Decimal(profile[field]) <= Decimal(profile[high]):
                self.conflicts.add(field)
        if {"initial_layer_height", "layer_height", "max_print_height"} <= profile.keys():
            height = Decimal(profile["initial_layer_height"]) + (count - 1) * Decimal(profile["layer_height"])
            if height > Decimal(profile["max_print_height"]):
                self.conflicts.add("stack height")
        if "faded_layers" in profile and not 3 <= int(profile["faded_layers"]) <= 20:
            self.conflicts.add("faded_layers")
        for name, maximum in _MAXIMUMS.items():
            if name in profile and Decimal(profile[name]) > maximum:
                self.conflicts.add(name)
        if "support_tree_type" in profile and profile["support_tree_type"] != "default":
            self.unsupported.add("support_tree_type")
        for key, value in profile.items():
            if key.startswith("material_ow_"):
                target = key.removeprefix("material_ow_")
                if target not in _OVERRIDE_TARGETS:
                    self.unsupported.add(key)
                elif target not in profile:
                    self.missing.add(f"{SLICER}.{target}")
                elif not _equal(target, profile[target], value):
                    self.conflicts.add(key)
