"""Typed task brief and submission manifest. Bad input fails here, not in prose."""

from __future__ import annotations

import json
import math
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .profiles import (
    MATERIAL_PROFILES,
    MATERIALS,
    PRINTER_PROFILES,
    PRINTERS,
    PrintProfile,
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
        if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(float(x)):
            raise SpecError(f"{where}: non-numeric or non-finite value {x!r}")
        out.append(float(x))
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


@dataclass(frozen=True)
class Brief:
    title: str
    request: str
    archetype: str
    printer: str = "p1s"
    material: str = "petg"
    held_mass_kg: float | None = None
    max_pieces: int | None = 2
    max_mass_g: float | None = None
    max_fasteners: int | None = 8
    max_overhang_mm2: float = 100.0
    min_wall_mm: float | None = None  # None = derived from the nozzle (1.2 mm at 0.4 mm)
    free_standing: bool = False
    probes: tuple[Probe, ...] = ()
    # Extended v0.2 options (all optional with backward-compatible defaults)
    nozzle_mm: float | None = None
    layer_height_mm: float | None = None
    wall_loops: int = 4
    infill: float | None = None
    bed_mm_override: tuple[float, float, float] | None = None
    bed_margin_mm: float | None = None
    max_overhang_deg: float | None = None
    max_bridge_mm: float | None = None
    min_clearance_mm: float | None = None
    variant: str | None = None
    line_width_mm: float | None = None
    min_feature_mm: float | None = None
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
        printer: str = "p1s",
        material: str = "pla",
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
        profile: PrintProfile | None = None,
    ) -> "Brief":
        """Zero-brief universal printability mode (no task budgets enforced).

        Pass an already-resolved ``profile`` to reuse it instead of resolving the keyword overrides again.
        """
        mode_norm = str(mode).lower()
        if mode_norm not in MODES:
            raise SpecError(f"mode must be one of {MODES} (got {mode!r})")
        prof = profile if profile is not None else resolve_profile(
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
            printer=prof.printer.name,
            material=prof.material.name,
            held_mass_kg=None,
            max_pieces=None,
            max_mass_g=None,
            max_fasteners=None,
            max_overhang_mm2=max_overhang_mm2,
            min_wall_mm=prof.min_wall_mm,
            free_standing=False,
            nozzle_mm=prof.nozzle_mm,
            layer_height_mm=prof.layer_height_mm,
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
            line_width_mm=self.line_width_mm,
            min_feature_mm=self.min_feature_mm,
            variant=self.variant,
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


def _opt_float(raw: dict[str, Any], key: str, where: str) -> float | None:
    val = raw.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or float(val) <= 0:
        raise SpecError(f"{where}: {key} must be a positive number, got {val!r}")
    return float(val)


def load_brief(path: str | Path) -> Brief:
    p = Path(path)
    raw = tomllib.loads(p.read_text(encoding="utf-8")) if p.suffix == ".toml" else json.loads(p.read_text(encoding="utf-8"))
    w = str(p)
    archetype = _need(raw, "archetype", str, w)
    if archetype not in ARCHETYPES:
        raise SpecError(f"{w}: archetype must be one of {ARCHETYPES}")
    printer = str(raw.get("printer", "p1s")).lower()
    if printer not in PRINTER_PROFILES:
        raise SpecError(f"{w}: unknown printer '{printer}' (known: {sorted(PRINTER_PROFILES)})")
    material = str(raw.get("material", "petg")).lower()
    if material not in MATERIAL_PROFILES:
        raise SpecError(f"{w}: unknown material '{material}' (known: {sorted(MATERIAL_PROFILES)})")
    budget = raw.get("budget", {})
    probes = tuple(
        Probe(
            type=_need(pr, "type", str, f"{w} probe"),
            role=pr.get("role"),
            params={k: v for k, v in pr.items() if k not in ("type", "role")},
        )
        for pr in raw.get("probes", [])
    )
    bed_override = _parse_vec3(raw["bed_mm"], f"{w}: bed_mm") if "bed_mm" in raw else None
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
        max_overhang_mm2=float(raw.get("max_overhang_mm2", 100.0)),
        min_wall_mm=_opt_float(raw, "min_wall_mm", w),
        free_standing=bool(raw.get("free_standing", False)),
        probes=probes,
        nozzle_mm=float(raw["nozzle_mm"]) if raw.get("nozzle_mm") is not None else None,
        layer_height_mm=float(raw["layer_height_mm"]) if raw.get("layer_height_mm") is not None else None,
        wall_loops=int(raw.get("wall_loops", 4)),
        infill=float(raw["infill"]) if raw.get("infill") is not None else None,
        bed_mm_override=bed_override,
        bed_margin_mm=float(raw["bed_margin_mm"]) if raw.get("bed_margin_mm") is not None else None,
        max_overhang_deg=float(raw["max_overhang_deg"]) if raw.get("max_overhang_deg") is not None else None,
        max_bridge_mm=float(raw["max_bridge_mm"]) if raw.get("max_bridge_mm") is not None else None,
        min_clearance_mm=float(raw["min_clearance_mm"]) if raw.get("min_clearance_mm") is not None else None,
        variant=str(raw["variant"]) if raw.get("variant") is not None else None,
        line_width_mm=_opt_float(raw, "line_width_mm", w),
        min_feature_mm=_opt_float(raw, "min_feature_mm", w),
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
        raw = json.loads(mf.read_text(encoding="utf-8"))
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
        qty = p.get("quantity", 1)
        if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
            raise SpecError(f"{mf}: {fname} quantity must be an integer >= 1")
        bodies_explicit = "bodies" in p
        bodies = p.get("bodies", 1)
        if isinstance(bodies, bool) or not isinstance(bodies, int) or bodies < 1:
            raise SpecError(f"{mf}: {fname} bodies must be an integer >= 1")
        parts_list.append(
            Part(file=fname, quantity=qty, role=p.get("role"), bodies=bodies, bodies_explicit=bodies_explicit)
        )
        declared_resolved.add((target / fname).resolve())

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
        fastener_objs.append(Fastener(spec=str(f.get("spec", "")), quantity=fqty, kind=f.get("kind")))

    primary_fasteners = sum(f.quantity for f in fastener_objs if f.is_primary)
    hardware_items = sum(f.quantity for f in fastener_objs)

    raw_insts = raw.get("assembly_instances", [])
    if not isinstance(raw_insts, list):
        raise SpecError(f"{mf}: 'assembly_instances' must be a list")
    instances_list: list[Instance] = []
    for idx, inst in enumerate(raw_insts):
        if not isinstance(inst, dict):
            raise SpecError(f"{mf}: assembly_instances[{idx}] must be an object")
        iname = _validate_rel_path(
            target,
            _need(inst, "file", str, f"{mf} assembly_instances[{idx}]"),
            f"{mf} assembly_instances[{idx}]",
            allow_external,
        )
        t_vec = _parse_vec3(inst.get("translate_mm", (0.0, 0.0, 0.0)), f"{mf} assembly_instances[{idx}].translate_mm")
        r_vec = _parse_vec3(inst.get("rotate_deg", (0.0, 0.0, 0.0)), f"{mf} assembly_instances[{idx}].rotate_deg")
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
