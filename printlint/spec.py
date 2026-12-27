"""Typed task brief and submission manifest. Bad input fails here, not in prose."""

from __future__ import annotations

import json
import math
import re
import sys
import tomllib
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .profiles import (
    MATERIAL_PROFILES,
    MATERIALS,
    PRINTER_PROFILES,
    PRINTERS,
    PrintProfile,
    _bed_dimensions,
    _DefaultLoops,
    _DefaultName,
    _DefaultScale,
    _number,
    _wall_loops,
    resolve_profile,
)

ARCHETYPES = ("structural", "hybrid", "organic")
MODES = ("cad", "advisory")
MESH_SUFFIXES = (".stl", ".3mf", ".obj")
# B-rep CAD inputs (optional printlint[cad]). Only accepted as an explicit single-file target or a
# manifest-declared part: never auto-discovered, never reported as undeclared, never stripped from M002 rebuilds.
CAD_SUFFIXES = (".step", ".stp")
GCODE_SUFFIXES = (".gcode", ".gco", ".g")

# Hardware keywords treated as secondary/ancillary to primary fasteners (bolts/screws/pins)
_SECONDARY_KINDS = {"nut", "washer", "insert", "heat_set", "spacer", "shim", "magnet", "tape", "adhesive", "glue"}
_SECONDARY_WORDS = (
    "nut",
    "washer",
    "heat-set",
    "heat set",
    "threaded insert",
    "brass insert",
    "insert",
    "spacer",
    "shim",
    "magnet",
    "vhb",
    "tape",
    "adhesive",
    "glue",
)


class SpecError(ValueError):
    pass


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for name, value in pairs:
        if name in fields:
            raise SpecError(f"duplicate JSON field {name!r}")
        fields[name] = value
    return fields


def _need(d: dict[str, Any], key: str, kind: type, where: str) -> Any:
    if key not in d:
        raise SpecError(f"{where}: missing '{key}'")
    if kind is int and isinstance(d[key], bool):
        raise SpecError(f"{where}: '{key}' must be int")
    if not isinstance(d[key], kind):
        raise SpecError(f"{where}: '{key}' must be {kind.__name__}")
    return d[key]


def _parse_vec3(val: Any, where: str) -> tuple[float, float, float]:
    if not isinstance(val, (list, tuple)) or len(val) != 3:
        raise SpecError(f"{where}: must be a 3-element numeric list")
    out: list[float] = []
    for x in val:
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not -sys.float_info.max <= x <= sys.float_info.max:
            raise SpecError(f"{where}: non-numeric or non-finite value {x!r}")
        # Preserve the file reader's rounding marker for probes which need it.
        out.append(x if isinstance(x, float) else float(x))
    return (out[0], out[1], out[2])


def is_gcode_path(path: Path) -> bool:
    name = path.name.lower()
    return name.endswith(".gcode.3mf") or path.suffix.lower() in GCODE_SUFFIXES


def is_mesh_path(path: Path) -> bool:
    name = path.name.lower()
    if name.endswith(".gcode.3mf"):
        return False
    return path.suffix.lower() in MESH_SUFFIXES


def is_cad_path(path: Path) -> bool:
    return path.suffix.lower() in CAD_SUFFIXES


@dataclass(frozen=True)
class Probe:
    """A task-specific geometric requirement, checked by printlint.probes."""

    type: str
    role: str | None
    params: dict[str, Any]


DEFAULT_CAVITY_TOL_MM = 0.15
DEFAULT_CLEARANCE_MAX_MM = 2.0
MAX_SWEEP_STEPS = 50
MAX_INSERTION_INSTANCES = 256
MAX_MOTION_PROBES = 16

_PROBE_FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "dims": ((), ("min_dims_mm", "max_dims_mm", "min_x_mm", "max_x_mm", "min_y_mm", "max_y_mm", "min_z_mm", "max_z_mm")),
    "hole_pattern": (("pitch_mm", "dia_min", "dia_max"), ("tol_mm", "recess_dia_min", "recess_depth_min")),
    "top_rest": (("min_len_mm", "min_width_mm"), ("band_mm", "max_flat_frac")),
    "curved_face": (
        (),
        ("face", "bend_axis", "band_mm", "min_sagitta_mm", "max_sagitta_mm", "radius_mm", "tol_frac", "max_residual_mm"),
    ),
    "cavity": (("min_size_mm",), ("tol_mm",)),
    "clearance": ((), ("min_mm", "max_mm", "other_role")),
    "sweep_clearance": ((), ("translate_mm", "rotate_deg", "pivot_mm", "steps", "max_overlap_mm3", "min_clearance_mm", "against_roles")),
    "insertion_path": (("size_mm", "seated_center_mm", "incoming_offset_mm", "already_in_place"), ()),
    "assembly_motion": (("moving_instance", "fixed_instances", "translate_mm", "intent"), ("joining_method",)),
    "fastener_stack": (("joint", "datum", "stack_mm", "usable_depth_mm", "depth_source"), ("gap_mm", "min_engagement_mm")),
}


class _RoundedFloat(float):
    """A literal whose decimal value would change when read back from a float."""


def _file_float(literal: str) -> float:
    value = float(literal)
    try:
        if not math.isfinite(value) or Decimal(literal) == Decimal(str(value)):
            return value
    except InvalidOperation:  # An exponent outside Decimal's range can underflow to zero.
        pass
    return _RoundedFloat(value)


def _probe_number(value: object, where: str, *, exact: bool = False) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not -sys.float_info.max <= value <= sys.float_info.max:
        raise SpecError(f"{where} must be a finite number")
    if exact and (isinstance(value, _RoundedFloat) or 0 < abs(value) < sys.float_info.min):
        raise SpecError(f"{where} is outside the supported decimal precision")


def _role_name(value: object, where: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise SpecError(f"{where} must be a non-empty role name")


def _joint_name(value: object, where: str) -> None:
    if not isinstance(value, str) or not value or not value.isprintable() or value != value.strip():
        raise SpecError(f"{where} must be a non-empty joint name without surrounding whitespace")


def _check_path_precision(value: float, where: str) -> None:
    # Coordinates must resolve the mesh loader's vertex merge precision.
    if math.ulp(value) > 1e-8 or 0 < abs(value) < sys.float_info.min:
        raise SpecError(f"{where} is outside the supported coordinate precision")


def _instance_index(value: object, where: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < MAX_INSERTION_INSTANCES:
        raise SpecError(f"{where} must be an assembly instance index from 0 to {MAX_INSERTION_INSTANCES - 1}")


def validate_probe(probe: Probe, where: str, *, min_clearance_mm: float | None = None) -> None:
    """Validate both file-backed probes and probes passed directly to check()."""
    if not isinstance(probe, Probe):
        raise SpecError(f"{where} must be a Probe")
    kind, params = probe.type, probe.params
    if not isinstance(kind, str) or kind not in _PROBE_FIELDS:
        raise SpecError(f"{where}.type: unknown probe type {kind!r}; choose from {', '.join(_PROBE_FIELDS)}")
    where = f"{where} ({kind})"
    if probe.role is not None:
        _role_name(probe.role, f"{where}.role")
    if not isinstance(params, dict):
        raise SpecError(f"{where}.params must be an object")
    required, optional = _PROBE_FIELDS[kind]
    allowed = required + optional
    for field_name in params:
        if field_name not in allowed:
            raise SpecError(f"{where}: unknown field {field_name!r}; expected {', '.join(allowed)}")
    for field_name in required:
        if field_name not in params:
            raise SpecError(f"{where}: missing required field '{field_name}'")

    for key, value in params.items():
        label = f"{where}.{key}"
        if key in (
            "min_dims_mm", "max_dims_mm", "min_size_mm", "pitch_mm", "translate_mm", "rotate_deg", "pivot_mm",
            "size_mm", "seated_center_mm", "incoming_offset_mm",
        ):
            lengths = (1, 2) if key == "pitch_mm" else (3,)
            if not isinstance(value, (list, tuple)) or len(value) not in lengths:
                raise SpecError(f"{label} must be a list of {'1 or 2' if key == 'pitch_mm' else '3'} numbers")
            for index, item in enumerate(value):
                _probe_number(item, f"{label}[{index}]", exact=kind == "assembly_motion")
                if kind in ("insertion_path", "assembly_motion"):
                    _check_path_precision(item, f"{label}[{index}]")
                if key == "min_dims_mm" and item < 0:
                    raise SpecError(f"{label}[{index}] must be non-negative")
                if key in ("max_dims_mm", "min_size_mm", "pitch_mm", "size_mm") and item <= 0:
                    raise SpecError(f"{label}[{index}] must be positive")
        elif key == "moving_instance":
            _instance_index(value, label)
        elif key == "fixed_instances":
            if not isinstance(value, (list, tuple)) or not 0 < len(value) < MAX_INSERTION_INSTANCES:
                raise SpecError(f"{label} must list 1 to {MAX_INSERTION_INSTANCES - 1} installed instance indices")
            for index, item in enumerate(value):
                _instance_index(item, f"{label}[{index}]")
            if len(set(value)) != len(value):
                raise SpecError(f"{label} must contain distinct indices")
        elif key == "intent":
            if value not in ("travel", "remove", "retain"):
                raise SpecError(f"{label} must be 'travel', 'remove' or 'retain'")
        elif key == "joining_method":
            if not isinstance(value, str) or not 1 <= len(value) <= 120 or value != value.strip() or not value.isprintable():
                raise SpecError(f"{label} must be 1 to 120 printable characters without surrounding whitespace")
        elif key == "joint":
            _joint_name(value, label)
        elif key == "datum":
            if value != "under_head":
                raise SpecError(f"{label} must be 'under_head' for both screw length and intervening stack")
        elif key == "depth_source":
            if value not in ("measured_stop", "external_limit"):
                raise SpecError(f"{label} must be 'measured_stop' or 'external_limit'")
        elif key == "steps":
            if isinstance(value, bool) or not isinstance(value, int) or not 2 <= value <= MAX_SWEEP_STEPS:
                raise SpecError(f"{label} must be an integer from 2 to {MAX_SWEEP_STEPS}")
        elif key == "face":
            if not isinstance(value, str) or value.lower() not in ("+x", "-x", "+y", "-y", "+z", "-z"):
                raise SpecError(f"{label} must be +x, -x, +y, -y, +z or -z")
        elif key == "bend_axis":
            if not isinstance(value, str) or value.lower() not in ("x", "y", "z"):
                raise SpecError(f"{label} must be x, y or z")
        elif key == "other_role":
            _role_name(value, label)
            if probe.role is None or probe.role == value:
                raise SpecError(f"{label} requires a distinct 'role' for the first part")
        elif key in ("against_roles", "already_in_place"):
            if not isinstance(value, (list, tuple)) or not value:
                raise SpecError(f"{label} must be a non-empty list of role names")
            for index, role in enumerate(value):
                _role_name(role, f"{label}[{index}]")
            if key == "already_in_place":
                if any(role != role.strip() for role in value) or len(set(value)) != len(value):
                    raise SpecError(f"{label} requires distinct role names without surrounding whitespace")
            elif probe.role in value:
                raise SpecError(f"{label} must not include the moving role")
        else:
            _probe_number(value, label, exact=kind == "fastener_stack")
            if key in ("max_flat_frac", "tol_frac") and not 0 <= value <= 1:
                raise SpecError(f"{label} must be between 0 and 1")
            if key in (
                "dia_min", "dia_max", "recess_dia_min", "recess_depth_min", "band_mm", "min_len_mm", "min_width_mm",
                "radius_mm", "max_x_mm", "max_y_mm", "max_z_mm", "usable_depth_mm",
            ) and value <= 0:
                raise SpecError(f"{label} must be positive")
            if value < 0:
                raise SpecError(f"{label} must be non-negative")

    for low, high in (
        ("min_x_mm", "max_x_mm"), ("min_y_mm", "max_y_mm"), ("min_z_mm", "max_z_mm"),
        ("dia_min", "dia_max"), ("min_sagitta_mm", "max_sagitta_mm"),
    ):
        if low in params and high in params and params[low] > params[high]:
            raise SpecError(f"{where}.{low} must not exceed {high}")
    if kind == "dims":
        if not params:
            raise SpecError(f"{where}: specify at least one dimension bound, e.g. min_z_mm or max_dims_mm")
        if "min_dims_mm" in params and "max_dims_mm" in params:
            bounds = zip(sorted(params["min_dims_mm"]), sorted(params["max_dims_mm"]), strict=True)
            if any(lower > upper for lower, upper in bounds):
                raise SpecError(f"{where}.min_dims_mm must not exceed max_dims_mm after sorting")
    elif kind == "hole_pattern":
        if ("recess_dia_min" in params) != ("recess_depth_min" in params):
            raise SpecError(f"{where}: specify recess_dia_min and recess_depth_min together")
        if "recess_dia_min" in params and params["recess_dia_min"] <= params["dia_max"]:
            raise SpecError(f"{where}.recess_dia_min must exceed dia_max to distinguish a recess from the through-hole")
    elif kind == "curved_face":
        if "bend_axis" in params and params["bend_axis"].lower() == params.get("face", "-z")[1].lower():
            raise SpecError(f"{where}.bend_axis must differ from the face normal")
        if "tol_frac" in params and "radius_mm" not in params:
            raise SpecError(f"{where}.tol_frac requires radius_mm")
        if not params.keys() & {"min_sagitta_mm", "max_sagitta_mm", "radius_mm", "max_residual_mm"}:
            raise SpecError(f"{where}: specify min_sagitta_mm, max_sagitta_mm, radius_mm or max_residual_mm")
    elif kind == "cavity":
        if params.get("tol_mm", DEFAULT_CAVITY_TOL_MM) >= min(params["min_size_mm"]):
            raise SpecError(f"{where}.tol_mm must be smaller than every min_size_mm dimension")
    elif kind == "clearance":
        minimum = params.get("min_mm", min_clearance_mm)
        maximum = params.get("max_mm", DEFAULT_CLEARANCE_MAX_MM)
        if minimum is not None and minimum > maximum:
            raise SpecError(f"{where}.min_mm ({minimum:g}) must not exceed max_mm ({maximum:g})")
    elif kind == "fastener_stack":
        if probe.role is not None:
            raise SpecError(f"{where}: select the screw by 'joint' and omit the printed part 'role'")
        if "min_engagement_mm" in params and Decimal(str(params["min_engagement_mm"])) > Decimal(str(params["usable_depth_mm"])):
            raise SpecError(f"{where}.min_engagement_mm must not exceed usable_depth_mm")
    elif kind == "assembly_motion":
        if probe.role is not None:
            raise SpecError(f"{where}: omit 'role' and select assembly instances by index")
        if params["moving_instance"] in params["fixed_instances"]:
            raise SpecError(f"{where}.fixed_instances must exclude the moving_instance")
        if sum(value != 0 for value in params["translate_mm"]) != 1:
            raise SpecError(f"{where}.translate_mm must be a non-zero translation along one assembly axis")
    elif kind == "insertion_path":
        if probe.role is not None:
            raise SpecError(f"{where}: omit 'role' for a held item. Select the assembled roles with already_in_place")
        if not any(params["incoming_offset_mm"]):
            raise SpecError(f"{where}.incoming_offset_mm must be a non-zero offset from the seat to the start")
        for size, center, offset in zip(params["size_mm"], params["seated_center_mm"], params["incoming_offset_mm"], strict=True):
            if any(p - size / 2 == p + size / 2 for p in (center, center + offset)):
                raise SpecError(f"{where}.size_mm collapses at the requested coordinates")
    elif kind == "sweep_clearance":
        rotating = any(params.get("rotate_deg", ()))
        if "pivot_mm" in params and not rotating:
            raise SpecError(f"{where}.pivot_mm requires non-zero rotate_deg")
        if not rotating and not any(params.get("translate_mm", ())):
            raise SpecError(f"{where}: specify a non-zero translate_mm or rotate_deg")


def _parse_probes(raw: object, where: str) -> tuple[Probe, ...]:
    if not isinstance(raw, list):
        raise SpecError(f"{where}: probes must be a list of objects (use [[probes]] in TOML)")
    probes = []
    for index, item in enumerate(raw):
        label = f"{where}: probes[{index}]"
        if not isinstance(item, dict):
            raise SpecError(f"{label} must be an object")
        kind = _need(item, "type", str, label)
        role = _need(item, "role", str, label) if "role" in item else None
        probe = Probe(kind, role, {key: value for key, value in item.items() if key not in ("type", "role")})
        validate_probe(probe, label)
        probes.append(probe)
    return tuple(probes)


@dataclass(frozen=True)
class Brief:
    title: str
    request: str
    archetype: str
    printer: str = _DefaultName("p1s")
    material: str = _DefaultName("petg")
    held_mass_kg: float | None = None
    max_pieces: int | None = 2
    max_mass_g: float | None = None
    max_fasteners: int | None = 8
    max_overhang_mm2: float = 100.0
    min_wall_mm: float = 1.2
    free_standing: bool = False
    probes: tuple[Probe, ...] = ()
    # Extended v0.2 options (all optional with backward-compatible defaults)
    nozzle_mm: float | None = None
    layer_height_mm: float | None = None
    wall_loops: int = _DefaultLoops(4)
    infill: float | None = None
    bed_mm_override: tuple[float, float, float] | None = None
    bed_margin_mm: float | None = None
    max_overhang_deg: float | None = None
    max_bridge_mm: float | None = None
    min_clearance_mm: float | None = None
    min_com_margin_mm: float = 3.0
    min_tip_angle_deg: float = 10.0
    use_rotate_deg: tuple[float, float, float] | None = None
    load_point_mm: tuple[float, float, float] | None = None
    supports: bool = False
    mode: str = "cad"  # "cad" (strict default) | "advisory" (decorative/supported downloads)
    fastener_mode: str = "primary"  # "primary" (bolts/screws) or "all" (every listed hardware item)
    rebuild_cmd: tuple[str, ...] | None = None
    zero_brief: bool = False

    @classmethod
    def default(
        cls,
        *,
        printer: str = _DefaultName("p1s"),
        material: str = _DefaultName("pla"),
        nozzle_mm: float | None = None,
        layer_height_mm: float | None = None,
        bed_mm: tuple[float, float, float] | None = None,
        bed_margin_mm: float | None = None,
        min_wall_mm: float | None = None,
        max_overhang_deg: float | None = None,
        max_overhang_mm2: float = 100.0,
        max_bridge_mm: float | None = None,
        supports: bool = False,
        mode: str = "cad",
    ) -> "Brief":
        """Zero-brief universal printability mode (no task budgets enforced)."""
        mode_norm = str(mode).lower()
        if mode_norm not in MODES:
            raise SpecError(f"mode must be one of {MODES} (got {mode!r})")
        prof = resolve_profile(
            printer=printer,
            material=material,
            nozzle_mm=nozzle_mm,
            layer_height_mm=layer_height_mm,
            bed_mm=bed_mm,
            bed_margin_mm=bed_margin_mm,
            max_overhang_deg=max_overhang_deg,
            max_bridge_mm=max_bridge_mm,
            min_wall_mm=min_wall_mm,
        )
        return cls(
            title="Ad-hoc printability check",
            request="",
            archetype="structural",
            printer=printer if isinstance(printer, _DefaultName) else prof.printer.name,
            material=material if isinstance(material, _DefaultName) else prof.material.name,
            held_mass_kg=None,
            max_pieces=None,
            max_mass_g=None,
            max_fasteners=None,
            max_overhang_mm2=max_overhang_mm2,
            min_wall_mm=prof.min_wall_mm,
            free_standing=False,
            nozzle_mm=_DefaultScale(prof.nozzle_mm) if nozzle_mm is None else prof.nozzle_mm,
            layer_height_mm=_DefaultScale(prof.layer_height_mm) if layer_height_mm is None else prof.layer_height_mm,
            bed_mm_override=bed_mm,
            bed_margin_mm=bed_margin_mm,
            max_overhang_deg=max_overhang_deg,
            max_bridge_mm=max_bridge_mm,
            supports=supports,
            mode=mode_norm,
            zero_brief=True,
        )

    @property
    def profile(self) -> PrintProfile:
        return resolve_profile(
            printer=self.printer,
            material=self.material,
            nozzle_mm=self.nozzle_mm,
            layer_height_mm=self.layer_height_mm,
            wall_loops=self.wall_loops,
            infill=self.infill,
            bed_mm=self.bed_mm_override,
            bed_margin_mm=self.bed_margin_mm,
            max_overhang_deg=self.max_overhang_deg,
            max_bridge_mm=self.max_bridge_mm,
            min_wall_mm=self.min_wall_mm,
            min_clearance_mm=self.min_clearance_mm,
        )

    @property
    def mass_limit_g(self) -> float | None:
        """Explicit limit, else 20% of the held mass (floor 30 g)."""
        if self.max_mass_g is not None:
            return self.max_mass_g
        if self.held_mass_kg is not None:
            return max(30.0, 200.0 * self.held_mass_kg)
        return None

    @property
    def bed_mm(self) -> tuple[float, float, float]:
        return self.bed_mm_override if self.bed_mm_override is not None else PRINTERS[self.printer]

    @property
    def density(self) -> float:
        return MATERIALS[self.material]

    @property
    def requires_assembly(self) -> bool:
        return any(isinstance(probe, Probe) and probe.type in ("insertion_path", "assembly_motion") for probe in self.probes)

    @property
    def fastener_joints(self) -> frozenset[str]:
        """Only the hardware rows selected by a stack probe need screw dimensions."""
        joints: set[str] = set()
        for index, probe in enumerate(self.probes):
            if isinstance(probe, Probe) and probe.type == "fastener_stack":
                validate_probe(probe, f"probes[{index}]")
                joints.add(probe.params["joint"])
        return frozenset(joints)


def load_brief(path: str | Path) -> Brief:
    p = Path(path)
    content = p.read_text(encoding="utf-8")
    if p.suffix == ".toml":
        raw = tomllib.loads(content, parse_float=_file_float)
    else:
        raw = json.loads(content, object_pairs_hook=_unique_fields, parse_float=_file_float)
    w = str(p)
    if not isinstance(raw, dict):
        raise SpecError(f"{w}: brief must be an object")
    archetype = _need(raw, "archetype", str, w)
    if archetype not in ARCHETYPES:
        raise SpecError(f"{w}: archetype must be one of {ARCHETYPES}")
    printer = str(raw["printer"]).lower() if "printer" in raw else Brief.printer
    if printer not in PRINTER_PROFILES:
        raise SpecError(f"{w}: unknown printer '{printer}' (known: {sorted(PRINTER_PROFILES)})")
    material = str(raw["material"]).lower() if "material" in raw else Brief.material
    if material not in MATERIAL_PROFILES:
        raise SpecError(f"{w}: unknown material '{material}' (known: {sorted(MATERIAL_PROFILES)})")
    budget = raw.get("budget", {})
    if not isinstance(budget, dict):
        raise SpecError(f"{w}: budget must be an object")
    if "probe" in raw:
        raise SpecError(f"{w}: unknown 'probe' field; use 'probes' ([[probes]] in TOML)")
    probes = _parse_probes(raw.get("probes", []), w)
    try:
        bed_override = _bed_dimensions(raw["bed_mm"]) if "bed_mm" in raw else None
    except ValueError as exc:
        raise SpecError(f"{w}: {exc}") from exc
    use_rot = _parse_vec3(raw["use_rotate_deg"], f"{w}: use_rotate_deg") if "use_rotate_deg" in raw else None
    load_pt = _parse_vec3(raw["load_point_mm"], f"{w}: load_point_mm") if "load_point_mm" in raw else None
    rebuild_raw = raw.get("rebuild_cmd")
    rebuild_cmd: tuple[str, ...] | None = None
    if rebuild_raw is not None:
        if isinstance(rebuild_raw, list) and all(isinstance(x, str) for x in rebuild_raw) and rebuild_raw:
            rebuild_cmd = tuple(rebuild_raw)
        else:
            raise SpecError(f"{w}: rebuild_cmd must be a non-empty list of strings")

    fastener_mode = str(raw.get("fastener_mode", budget.get("fastener_mode", "primary"))).lower()
    if fastener_mode not in ("primary", "all"):
        raise SpecError(f"{w}: fastener_mode must be 'primary' or 'all'")

    mode = str(raw.get("mode", "cad")).lower()
    if mode not in MODES:
        raise SpecError(f"{w}: mode must be one of {MODES}")

    def optional_number(name: str) -> float | None:
        return _number(name, raw[name]) if raw.get(name) is not None else None

    return Brief(
        title=_need(raw, "title", str, w),
        request=_need(raw, "request", str, w),
        archetype=archetype,
        printer=printer,
        material=material,
        held_mass_kg=float(raw["held_mass_kg"]) if raw.get("held_mass_kg") is not None else None,
        max_pieces=int(budget.get("max_pieces", 2)) if budget.get("max_pieces", 2) is not None else None,
        max_mass_g=float(budget["max_mass_g"]) if budget.get("max_mass_g") is not None else None,
        max_fasteners=int(budget.get("max_fasteners", 8)) if budget.get("max_fasteners", 8) is not None else None,
        max_overhang_mm2=_number("max_overhang_mm2", raw.get("max_overhang_mm2", 100.0)),
        min_wall_mm=_number("min_wall_mm", raw.get("min_wall_mm", 1.2)),
        free_standing=bool(raw.get("free_standing", False)),
        probes=probes,
        nozzle_mm=optional_number("nozzle_mm"),
        layer_height_mm=optional_number("layer_height_mm"),
        wall_loops=_wall_loops(raw["wall_loops"]) if "wall_loops" in raw else Brief.wall_loops,
        infill=optional_number("infill"),
        bed_mm_override=bed_override,
        bed_margin_mm=optional_number("bed_margin_mm"),
        max_overhang_deg=optional_number("max_overhang_deg"),
        max_bridge_mm=optional_number("max_bridge_mm"),
        min_clearance_mm=optional_number("min_clearance_mm"),
        min_com_margin_mm=float(raw.get("min_com_margin_mm", 3.0)),
        min_tip_angle_deg=float(raw.get("min_tip_angle_deg", 10.0)),
        use_rotate_deg=use_rot,
        load_point_mm=load_pt,
        supports=bool(raw.get("supports", False)),
        mode=mode,
        fastener_mode=fastener_mode,
        rebuild_cmd=rebuild_cmd,
    )


@dataclass(frozen=True)
class Part:
    file: str
    quantity: int = 1
    role: str | None = None
    bodies: int = 1  # >1 only for print-in-place assemblies
    bodies_explicit: bool = False  # True when `bodies` was explicitly declared in submission.json


_METRIC_SCREW = re.compile(r"M([0-9]+(?:\.[0-9]+)?)(?:x([0-9]+(?:\.[0-9]+)?))?")
_PRIMARY_RE = re.compile(r"\b(?:screw|screws|bolt|bolts|shcs|bhcs|fhcs|pin|pins|rivet|rivets)\b", re.IGNORECASE)
_SECONDARY_RE = re.compile(
    r"\b(?:nut|nuts|washer|washers|heat[- ]set|threaded insert|brass insert|insert|inserts|"
    r"spacer|spacers|shim|shims|magnet|magnets|vhb|tape|adhesive|glue)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Fastener:
    spec: str
    quantity: int = 1
    kind: str | None = None
    joint: str | None = None
    length_mm: float | None = None

    def under_head_length(self, where: str) -> Decimal:
        """Use the explicit length. A metric label can corroborate it, never override it."""
        if self.kind != "screw":
            raise SpecError(f"{where}: kind must be 'screw' for an under-head length")
        if isinstance(self.quantity, bool) or not isinstance(self.quantity, int) or self.quantity < 1:
            raise SpecError(f"{where}: screw quantity must be a positive integer")
        _probe_number(self.length_mm, f"{where}.length_mm", exact=True)
        length = Decimal(str(self.length_mm))
        if length <= 0:
            raise SpecError(f"{where}.length_mm must be positive")
        match = _METRIC_SCREW.fullmatch(self.spec) if isinstance(self.spec, str) else None
        if not match or Decimal(match[1]) <= 0:
            raise SpecError(f"{where}: use a metric screw spec such as M4 or M4x16 without free text")
        if match[2] is not None and Decimal(match[2]) != length:
            raise SpecError(f"{where}: spec {self.spec!r} conflicts with length_mm of {length} mm")
        return length

    @property
    def is_primary(self) -> bool:
        """True for primary joining fasteners (screws, bolts, pins, rivets), False for nuts/washers/inserts/tape."""
        if self.kind is not None:
            return self.kind.strip().lower() not in _SECONDARY_KINDS
        if _PRIMARY_RE.search(self.spec):
            return True
        if _SECONDARY_RE.search(self.spec):
            return False
        return True


@dataclass(frozen=True)
class Instance:
    file: str
    translate_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)
    rotate_deg: tuple[float, float, float] = (0.0, 0.0, 0.0)

    def validate_motion_pose(self, index: int) -> None:
        """A literal must not silently round onto a contact or quarter-turn boundary."""
        for field_name, values in (("translate_mm", self.translate_mm), ("rotate_deg", self.rotate_deg)):
            label = f"assembly_instances[{index}].{field_name}"
            for value in values:
                _probe_number(value, label, exact=True)
                _check_path_precision(value, label)


@dataclass(frozen=True)
class Submission:
    root: Path
    parts: tuple[Part, ...]
    fasteners: int
    instances: tuple[Instance, ...] = field(default_factory=tuple)
    fastener_list: tuple[Fastener, ...] = field(default_factory=tuple)
    hardware_items: int = 0
    undeclared_files: tuple[str, ...] = field(default_factory=tuple)
    manifest_present: bool = True

    @property
    def pieces(self) -> int:
        return sum(p.quantity for p in self.parts)

    def part_for_role(self, role: str | None) -> Part | None:
        if role is None:
            return self.parts[0] if self.parts else None
        return next((p for p in self.parts if p.role == role), None)


def _validate_rel_path(root: Path, raw_file: str, where: str, allow_external: bool) -> str:
    p = Path(raw_file)
    if p.is_absolute():
        if not allow_external:
            raise SpecError(f"{where}: absolute path disallowed: {raw_file}")
        return raw_file
    target = root / p
    resolved = target.resolve()
    root_res = root.resolve()
    if not allow_external:
        if target.is_symlink():
            raise SpecError(f"{where}: symlink disallowed: {raw_file}")
        try:
            resolved.relative_to(root_res)
        except ValueError:
            raise SpecError(f"{where}: path traversal outside submission dir disallowed: {raw_file}") from None
    return raw_file


def load_submission(
    root: str | Path,
    *,
    require_manifest: bool = True,
    allow_external: bool = False,
    require_assembly: bool = False,
    fastener_joints: frozenset[str] = frozenset(),
) -> Submission:
    """Read a submission directory (`submission.json` or auto-discovered meshes) or a single mesh file."""
    target = Path(root)
    if target.is_file():
        if not (is_mesh_path(target) or is_cad_path(target)):
            raise SpecError(f"{target}: unsupported mesh file (expected {MESH_SUFFIXES + CAD_SUFFIXES})")
        return Submission(
            root=target.parent,
            parts=(Part(file=target.name, quantity=1),),
            fasteners=0,
            instances=(),
            fastener_list=(),
            hardware_items=0,
            undeclared_files=(),
            manifest_present=False,
        )

    if not target.exists():
        raise SpecError(f"{target}: path does not exist")

    mf = target / "submission.json"
    if not mf.exists():
        if require_manifest:
            raise SpecError(f"{target}: no submission.json")
        discovered = [
            p.relative_to(target).as_posix()
            for p in sorted(target.iterdir())
            if p.is_file()
            and not p.is_symlink()
            and is_mesh_path(p)
            and "preview" not in p.name.lower()
            and "_asm" not in p.name.lower()
        ]
        if not discovered:
            raise SpecError(f"{target}: no submission.json and no printable mesh files found")
        return Submission(
            root=target,
            parts=tuple(Part(file=f, quantity=1) for f in discovered),
            fasteners=0,
            instances=(),
            fastener_list=(),
            hardware_items=0,
            undeclared_files=(),
            manifest_present=False,
        )

    try:
        raw = json.loads(
            mf.read_text(encoding="utf-8"),
            object_pairs_hook=_unique_fields if require_assembly or fastener_joints else None,
            parse_float=_file_float if require_assembly or fastener_joints else float,
        )
    except json.JSONDecodeError as e:
        raise SpecError(f"{mf}: malformed JSON: {e}") from e
    if not isinstance(raw, dict):
        raise SpecError(f"{mf}: root must be a JSON object")

    parts_raw = _need(raw, "parts", list, str(mf))
    if not parts_raw:
        raise SpecError(f"{mf}: 'parts' is empty")

    parts_list: list[Part] = []
    declared_resolved: set[Path] = set()
    for idx, p in enumerate(parts_raw):
        if not isinstance(p, dict):
            raise SpecError(f"{mf}: parts[{idx}] must be an object")
        fname = _validate_rel_path(target, _need(p, "file", str, f"{mf} parts[{idx}]"), f"{mf} parts[{idx}]", allow_external)
        if require_assembly:
            unknown = p.keys() - {"file", "role", "quantity", "bodies"}
            if unknown:
                raise SpecError(f"{mf}: parts[{idx}] has unknown fields {sorted(unknown)}. Put placements in assembly_instances")
            if not (is_mesh_path(Path(fname)) or is_cad_path(Path(fname))):
                raise SpecError(f"{mf}: unsupported assembly file {fname!r}")
            _role_name(p.get("role"), f"{mf}: parts[{idx}].role")
        resolved = (target / fname).resolve()
        if resolved in declared_resolved:
            raise SpecError(f"{mf}: parts[{idx}].file '{fname}' duplicates a declared path; list it once and use quantity")
        declared_resolved.add(resolved)
        qty = p.get("quantity", 1)
        if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
            raise SpecError(f"{mf}: {fname} quantity must be an integer >= 1")
        if require_assembly and qty > MAX_INSERTION_INSTANCES:
            raise SpecError(f"{mf}: {fname} quantity exceeds the assembly limit of {MAX_INSERTION_INSTANCES}")
        bodies_explicit = "bodies" in p
        bodies = p.get("bodies", 1)
        if isinstance(bodies, bool) or not isinstance(bodies, int) or bodies < 1:
            raise SpecError(f"{mf}: {fname} bodies must be an integer >= 1")
        if require_assembly and bodies > sys.maxsize:
            raise SpecError(f"{mf}: {fname} bodies exceeds the supported count")
        parts_list.append(
            Part(file=fname, quantity=qty, role=p.get("role"), bodies=bodies, bodies_explicit=bodies_explicit)
        )

    raw_fasteners = raw.get("fasteners", [])
    if not isinstance(raw_fasteners, list):
        raise SpecError(f"{mf}: 'fasteners' must be a list")
    fastener_objs: list[Fastener] = []
    for idx, f in enumerate(raw_fasteners):
        if not isinstance(f, dict):
            raise SpecError(f"{mf}: fasteners[{idx}] must be an object")
        fqty = f.get("quantity", 1)
        if isinstance(fqty, bool) or not isinstance(fqty, int) or fqty < 0:
            raise SpecError(f"{mf}: fasteners[{idx}] quantity must be an integer >= 0")
        if f.get("kind") is not None and not isinstance(f["kind"], str):
            raise SpecError(f"{mf}: fasteners[{idx}].kind must be a string")
        if fastener_joints and "joint" in f:
            _joint_name(f["joint"], f"{mf}: fasteners[{idx}].joint")
        if fastener_joints and f.get("joint") in fastener_joints:
            where = f"{mf}: fasteners[{idx}]"
            unknown = f.keys() - {"joint", "spec", "quantity", "kind", "length_mm"}
            if unknown:
                raise SpecError(f"{where}: unsupported fastener fields {sorted(unknown)}")
            fastener_objs.append(Fastener(_need(f, "spec", str, where), fqty, f.get("kind"), joint=f["joint"], length_mm=f.get("length_mm")))
        else:
            fastener_objs.append(Fastener(spec=str(f.get("spec", "")), quantity=fqty, kind=f.get("kind")))

    primary_fasteners = sum(f.quantity for f in fastener_objs if f.is_primary)
    hardware_items = sum(f.quantity for f in fastener_objs)
    if (require_assembly or fastener_joints) and hardware_items > sys.maxsize:
        raise SpecError(f"{mf}: total fastener quantity exceeds the supported count")

    raw_insts = raw.get("assembly_instances", [])
    if not isinstance(raw_insts, list):
        raise SpecError(f"{mf}: 'assembly_instances' must be a list")
    if require_assembly and len(raw_insts) > MAX_INSERTION_INSTANCES:
        raise SpecError(f"{mf}: at most {MAX_INSERTION_INSTANCES} assembly_instances are supported")
    instances_list: list[Instance] = []
    for idx, inst in enumerate(raw_insts):
        if not isinstance(inst, dict):
            raise SpecError(f"{mf}: assembly_instances[{idx}] must be an object")
        if require_assembly:
            unknown = inst.keys() - {"file", "translate_mm", "rotate_deg"}
            if unknown:
                raise SpecError(f"{mf}: assembly_instances[{idx}] has unknown placement fields {sorted(unknown)}")
        iname = _validate_rel_path(
            target,
            _need(inst, "file", str, f"{mf} assembly_instances[{idx}]"),
            f"{mf} assembly_instances[{idx}]",
            allow_external,
        )
        t_vec = _parse_vec3(inst.get("translate_mm", (0.0, 0.0, 0.0)), f"{mf} assembly_instances[{idx}].translate_mm")
        r_vec = _parse_vec3(inst.get("rotate_deg", (0.0, 0.0, 0.0)), f"{mf} assembly_instances[{idx}].rotate_deg")
        if require_assembly:
            for value in (*t_vec, *r_vec):
                _check_path_precision(value, f"{mf} assembly_instances[{idx}]")
        instances_list.append(Instance(file=iname, translate_mm=t_vec, rotate_deg=r_vec))

    root_res = target.resolve()
    undeclared = tuple(
        p.resolve().relative_to(root_res).as_posix()
        for p in sorted(target.rglob("*"))
        if p.is_file()
        and not p.is_symlink()
        and is_mesh_path(p)
        and p.resolve() not in declared_resolved
        and "preview" not in p.name.lower()
        and "_asm" not in p.name.lower()
        and ".git" not in p.parts
    )

    return Submission(
        root=target,
        parts=tuple(parts_list),
        fasteners=primary_fasteners,
        instances=tuple(instances_list),
        fastener_list=tuple(fastener_objs),
        hardware_items=hardware_items,
        undeclared_files=undeclared,
        manifest_present=True,
    )
