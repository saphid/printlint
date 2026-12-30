"""Printer, material, and process profiles.

Separates hardware/material limits from universal geometric identities so rules
reflect the actual printer, nozzle, layer height, and filament being used.
"""

from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal


class _DefaultName(str):
    """Implicit Brief defaults retain their public values through dataclasses.replace."""


class _DefaultScale(float):
    """Nozzle or layer height filled in by Brief.default()."""


class _DefaultLoops(int):
    """Implicit wall count, not an override of a process preset."""


@dataclass(frozen=True)
class PrinterProfile:
    name: str
    bed_mm: tuple[float, float, float]
    bed_margin_mm: float = 0.0
    enclosed: bool = False
    nozzle_mm: float = 0.4
    layer_height_mm: float = 0.2
    exclusion_zones_mm: tuple[tuple[float, float, float, float], ...] = ()
    active_chamber_cooling: bool = False
    aux_fan_zones_mm: tuple[tuple[float, float, float, float], ...] = ()
    base: str | None = None


@dataclass(frozen=True)
class MaterialProfile:
    name: str
    density_g_cm3: float
    default_infill: float
    max_overhang_deg: float
    max_bridge_mm: float
    min_clearance_mm: float
    softening_c: float
    default_bed_c: float
    brittle_z_layers: bool = False
    base: str | None = None


PRINTER_PROFILES: dict[str, PrinterProfile] = {
    "p2s": PrinterProfile(
        "p2s",
        (256.0, 256.0, 256.0),
        enclosed=True,
        active_chamber_cooling=True,
        exclusion_zones_mm=(),
        aux_fan_zones_mm=((0.0, 0.0, 18.0, 256.0),),
    ),
    "p1s": PrinterProfile(
        "p1s",
        (256.0, 256.0, 256.0),
        enclosed=True,
        exclusion_zones_mm=((0.0, 0.0, 18.0, 28.0),),
        aux_fan_zones_mm=((0.0, 0.0, 18.0, 256.0),),
    ),
    "x1c": PrinterProfile(
        "x1c",
        (256.0, 256.0, 256.0),
        enclosed=True,
        exclusion_zones_mm=((0.0, 0.0, 18.0, 28.0),),
        aux_fan_zones_mm=((0.0, 0.0, 18.0, 256.0),),
    ),
    "a1": PrinterProfile("a1", (256.0, 256.0, 256.0), enclosed=False),
    "a1mini": PrinterProfile("a1mini", (180.0, 180.0, 180.0), enclosed=False),
    "mk4": PrinterProfile("mk4", (250.0, 210.0, 220.0), enclosed=False),
    "ender3": PrinterProfile("ender3", (220.0, 220.0, 250.0), enclosed=False),
    "voron24_350": PrinterProfile("voron24_350", (350.0, 350.0, 350.0), enclosed=True),
    "generic": PrinterProfile("generic", (220.0, 220.0, 220.0), enclosed=False),
}

MATERIAL_PROFILES: dict[str, MaterialProfile] = {
    "pla": MaterialProfile(
        "pla",
        density_g_cm3=1.24,
        default_infill=0.18,
        max_overhang_deg=50.0,
        max_bridge_mm=20.0,
        min_clearance_mm=0.20,
        softening_c=50.0,
        default_bed_c=55.0,
    ),
    "pla_silk": MaterialProfile(
        "pla_silk",
        density_g_cm3=1.24,
        default_infill=0.18,
        max_overhang_deg=46.0,
        max_bridge_mm=15.0,
        min_clearance_mm=0.25,
        softening_c=45.0,
        default_bed_c=55.0,
        brittle_z_layers=True,
    ),
    "petg": MaterialProfile(
        "petg",
        density_g_cm3=1.27,
        default_infill=0.22,
        max_overhang_deg=46.0,
        max_bridge_mm=15.0,
        min_clearance_mm=0.25,
        softening_c=75.0,
        default_bed_c=70.0,
    ),
    "asa": MaterialProfile(
        "asa",
        density_g_cm3=1.07,
        default_infill=0.25,
        max_overhang_deg=46.0,
        max_bridge_mm=12.0,
        min_clearance_mm=0.25,
        softening_c=95.0,
        default_bed_c=100.0,
    ),
    "abs": MaterialProfile(
        "abs",
        density_g_cm3=1.04,
        default_infill=0.25,
        max_overhang_deg=46.0,
        max_bridge_mm=12.0,
        min_clearance_mm=0.25,
        softening_c=95.0,
        default_bed_c=100.0,
    ),
    "tpu": MaterialProfile(
        "tpu",
        density_g_cm3=1.21,
        default_infill=0.20,
        max_overhang_deg=45.0,
        max_bridge_mm=8.0,
        min_clearance_mm=0.30,
        softening_c=60.0,
        default_bed_c=40.0,
    ),
}

# Backward-compatible lookup maps
PRINTERS: dict[str, tuple[float, float, float]] = {k: v.bed_mm for k, v in PRINTER_PROFILES.items()}
MATERIALS: dict[str, float] = {k: v.density_g_cm3 for k, v in MATERIAL_PROFILES.items()}


@dataclass(frozen=True)
class PrintProfile:
    printer: PrinterProfile
    material: MaterialProfile
    nozzle_mm: float
    layer_height_mm: float
    wall_loops: int = 4
    infill: float | None = None
    bed_mm_override: tuple[float, float, float] | None = None
    bed_margin_mm_override: float | None = None
    max_overhang_deg_override: float | None = None
    max_bridge_mm_override: float | None = None
    min_wall_mm_override: float | None = None
    min_clearance_mm_override: float | None = None
    explicit_printer: bool = field(default=False, compare=False, repr=False)
    explicit_nozzle: bool = field(default=False, compare=False, repr=False)

    @property
    def bed_mm(self) -> tuple[float, float, float]:
        return self.bed_mm_override if self.bed_mm_override is not None else self.printer.bed_mm

    @property
    def bed_margin_mm(self) -> float:
        return (
            self.bed_margin_mm_override
            if self.bed_margin_mm_override is not None
            else self.printer.bed_margin_mm
        )

    @property
    def usable_bed_mm(self) -> tuple[float, float, float]:
        bx, by, bz = self.bed_mm
        m = self.bed_margin_mm
        return (max(1.0, bx - 2.0 * m), max(1.0, by - 2.0 * m), max(1.0, bz - m))

    @property
    def density(self) -> float:
        return self.material.density_g_cm3

    @property
    def effective_infill(self) -> float:
        return self.infill if self.infill is not None else self.material.default_infill

    @property
    def line_width_mm(self) -> float:
        return round(self.nozzle_mm * 1.05, 3)

    @property
    def wall_mm(self) -> float:
        return round(self.wall_loops * self.line_width_mm, 3)

    @property
    def min_wall_mm(self) -> float:
        if self.min_wall_mm_override is not None:
            return self.min_wall_mm_override
        return round(max(1.2, 2.0 * self.line_width_mm), 3)

    @property
    def hard_min_wall_mm(self) -> float:
        """Walls narrower than one nozzle width frequently disappear on Classic slicing."""
        return self.nozzle_mm

    @property
    def max_overhang_deg(self) -> float:
        return (
            self.max_overhang_deg_override
            if self.max_overhang_deg_override is not None
            else self.material.max_overhang_deg
        )

    @property
    def max_bridge_mm(self) -> float:
        return (
            self.max_bridge_mm_override
            if self.max_bridge_mm_override is not None
            else self.material.max_bridge_mm
        )

    @property
    def min_clearance_mm(self) -> float:
        return (
            self.min_clearance_mm_override
            if self.min_clearance_mm_override is not None
            else self.material.min_clearance_mm
        )

    @property
    def clearance_source(self) -> Literal["generic", "preset"]:
        """Describe the reference limit without changing saved profile metrics.

        A named machine uses the resolved material's preset limit. Neither
        a preset nor an explicit override is evidence of an actual test fit.
        """
        named = self.explicit_printer and (self.printer.base or self.printer.name) != "generic"
        if named or self.material.base is not None or self.min_clearance_mm_override is not None:
            return "preset"
        return "generic"

    @property
    def first_layers_mm(self) -> float:
        """First 2 layers (at least 0.4 mm) sit on the bed / elephant-foot chamfer zone."""
        return max(0.4, 2.0 * self.layer_height_mm)

    @property
    def exclusion_zones_mm(self) -> tuple[tuple[float, float, float, float], ...]:
        return self.printer.exclusion_zones_mm

    @property
    def active_chamber_cooling(self) -> bool:
        return self.printer.active_chamber_cooling

    @property
    def aux_fan_zones_mm(self) -> tuple[tuple[float, float, float, float], ...]:
        return self.printer.aux_fan_zones_mm

    def to_dict(self) -> dict[str, Any]:
        return {
            "printer": self.printer.name,
            "printer_base": self.printer.base or self.printer.name,
            "material": self.material.name,
            "material_base": self.material.base or self.material.name,
            "bed_mm": list(self.bed_mm),
            "bed_margin_mm": self.bed_margin_mm,
            "exclusion_zones_mm": [list(z) for z in self.exclusion_zones_mm],
            "aux_fan_zones_mm": [list(z) for z in self.aux_fan_zones_mm],
            "enclosed": self.printer.enclosed,
            "active_chamber_cooling": self.printer.active_chamber_cooling,
            "nozzle_mm": self.nozzle_mm,
            "layer_height_mm": self.layer_height_mm,
            "wall_loops": self.wall_loops,
            "wall_mm": self.wall_mm,
            "infill": self.effective_infill,
            "density_g_cm3": self.density,
            "min_wall_mm": self.min_wall_mm,
            "max_overhang_deg": self.max_overhang_deg,
            "max_bridge_mm": self.max_bridge_mm,
            "min_clearance_mm": self.min_clearance_mm,
        }


def _number(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be numeric")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} is too large") from exc
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite")
    if name in {"nozzle_mm", "layer_height_mm", "bed_mm", "min_wall_mm", "density_g_cm3", "wall_loops"} and number <= 0:
        raise ValueError(f"{name} must be positive")
    if name in {"bed_margin_mm", "max_bridge_mm", "min_clearance_mm", "max_overhang_mm2"} and number < 0:
        raise ValueError(f"{name} must be nonnegative")
    if name in {"infill", "default_infill"} and not 0 <= number <= 1:
        raise ValueError(f"{name} must be between 0 and 1")
    if name == "max_overhang_deg" and not 0 <= number <= 90:
        raise ValueError("max_overhang_deg must be between 0 and 90")
    return number


def _wall_loops(value: Any) -> int:
    if not _number("wall_loops", value).is_integer():
        raise ValueError("wall_loops must be an integer")
    return int(value)


def _bed_dimensions(values: Any) -> tuple[float, float, float]:
    if not isinstance(values, (tuple, list)) or len(values) != 3:
        raise ValueError("bed_mm must contain three dimensions")
    width, depth, height = (_number("bed_mm", value) for value in values)
    return width, depth, height


def parse_bed_spec(spec: str) -> tuple[float, float, float]:
    """Parse '256x256x256' or '250,210,220' into (x, y, z) mm."""
    if not isinstance(spec, str):
        raise ValueError("bed size must be a WxDxH string")
    cleaned = spec.lower().replace(",", "x").replace(" ", "")
    parts = [p for p in cleaned.split("x") if p]
    if len(parts) != 3:
        raise ValueError(f"bed size must be WxDxH (e.g. 256x256x256), got {spec!r}")
    return _bed_dimensions([float(part) for part in parts])


def _parse_zones(raw: Any, field_name: str = "exclusion_zones_mm") -> tuple[tuple[float, float, float, float], ...]:
    """Parse [[x_min, y_min, x_max, y_max], ...] bed zones."""
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{field_name} must be a list of [x0, y0, x1, y1] boxes, got {type(raw).__name__}")
    zones: list[tuple[float, float, float, float]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 4:
            raise ValueError(f"each {field_name} entry must be [x_min, y_min, x_max, y_max], got {item!r}")
        x0, y0, x1, y1 = (_number(field_name, value) for value in item)
        zones.append((min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)))
    return tuple(zones)


def load_profile_file(path: str | Path) -> dict[str, Any]:
    """Load custom printer/material/process overrides from a TOML profile file."""
    p = Path(path)
    raw = tomllib.loads(p.read_text(encoding="utf-8"))
    for section in ("printer", "material", "process"):
        settings = raw.get(section, {})
        if not isinstance(settings, dict):
            raise ValueError(f"[{section}] must be a table")
        for key in ("base", "name"):
            if key in settings and (not isinstance(settings[key], str) or not settings[key].strip()):
                raise ValueError(f"{section}.{key} must be a nonempty string")
        for key in ("enclosed", "active_chamber_cooling", "brittle_z_layers"):
            if key in settings and not isinstance(settings[key], bool):
                raise ValueError(f"{section}.{key} must be a boolean")
    return raw


def resolve_profile(
    printer: str | None = None,
    material: str | None = None,
    *,
    nozzle_mm: float | None = None,
    layer_height_mm: float | None = None,
    wall_loops: int | None = None,
    infill: float | None = None,
    bed_mm: tuple[float, float, float] | None = None,
    bed_margin_mm: float | None = None,
    max_overhang_deg: float | None = None,
    max_bridge_mm: float | None = None,
    min_wall_mm: float | None = None,
    min_clearance_mm: float | None = None,
    profile_file: str | Path | None = None,
) -> PrintProfile:
    raw_file: dict[str, Any] = load_profile_file(profile_file) if profile_file else {}
    if isinstance(printer, _DefaultName):
        printer = None
    if isinstance(material, _DefaultName) and profile_file:
        material = None
    if isinstance(nozzle_mm, _DefaultScale):
        nozzle_mm = None
    if isinstance(layer_height_mm, _DefaultScale):
        layer_height_mm = None
    if isinstance(wall_loops, _DefaultLoops):
        wall_loops = None

    p_sec = raw_file.get("printer", {}) if printer is None else {}
    m_sec = raw_file.get("material", {}) if material is None else {}
    proc = raw_file.get("process", {})

    # Explicit non-None printer/material overrides profile_file's base
    p_name = str(printer if printer is not None else p_sec.get("base", "p1s")).lower()
    if p_name not in PRINTER_PROFILES:
        raise ValueError(f"unknown printer '{p_name}' (known: {sorted(PRINTER_PROFILES)})")
    p_prof = PRINTER_PROFILES[p_name]
    if p_sec:
        p_prof = replace(
            p_prof,
            base=p_name,
            name=p_sec.get("name", p_prof.name),
            bed_mm=_bed_dimensions(p_sec["bed_mm"]) if "bed_mm" in p_sec else p_prof.bed_mm,
            bed_margin_mm=_number("bed_margin_mm", p_sec.get("bed_margin_mm", p_prof.bed_margin_mm)),
            enclosed=p_sec.get("enclosed", p_prof.enclosed),
            nozzle_mm=_number("nozzle_mm", p_sec.get("nozzle_mm", p_prof.nozzle_mm)),
            layer_height_mm=_number("layer_height_mm", p_sec.get("layer_height_mm", p_prof.layer_height_mm)),
            exclusion_zones_mm=(
                _parse_zones(p_sec["exclusion_zones_mm"], "exclusion_zones_mm")
                if "exclusion_zones_mm" in p_sec
                else p_prof.exclusion_zones_mm
            ),
            active_chamber_cooling=p_sec.get("active_chamber_cooling", p_prof.active_chamber_cooling),
            aux_fan_zones_mm=(
                _parse_zones(p_sec["aux_fan_zones_mm"], "aux_fan_zones_mm")
                if "aux_fan_zones_mm" in p_sec
                else p_prof.aux_fan_zones_mm
            ),
        )

    m_name = str(material if material is not None else m_sec.get("base", "petg")).lower()
    if m_name not in MATERIAL_PROFILES:
        raise ValueError(f"unknown material '{m_name}' (known: {sorted(MATERIAL_PROFILES)})")
    m_prof = MATERIAL_PROFILES[m_name]
    if m_sec:
        m_prof = replace(
            m_prof,
            base=m_name,
            name=m_sec.get("name", m_prof.name),
            density_g_cm3=_number("density_g_cm3", m_sec.get("density_g_cm3", m_prof.density_g_cm3)),
            default_infill=_number("default_infill", m_sec.get("default_infill", m_prof.default_infill)),
            max_overhang_deg=_number("max_overhang_deg", m_sec.get("max_overhang_deg", m_prof.max_overhang_deg)),
            max_bridge_mm=_number("max_bridge_mm", m_sec.get("max_bridge_mm", m_prof.max_bridge_mm)),
            min_clearance_mm=_number("min_clearance_mm", m_sec.get("min_clearance_mm", m_prof.min_clearance_mm)),
            softening_c=_number("softening_c", m_sec.get("softening_c", m_prof.softening_c)),
            default_bed_c=_number("default_bed_c", m_sec.get("default_bed_c", m_prof.default_bed_c)),
            brittle_z_layers=m_sec.get("brittle_z_layers", m_prof.brittle_z_layers),
        )

    eff_nozzle = _number("nozzle_mm", nozzle_mm if nozzle_mm is not None else proc.get("nozzle_mm", p_prof.nozzle_mm))
    eff_layer = _number(
        "layer_height_mm", layer_height_mm if layer_height_mm is not None else proc.get("layer_height_mm", p_prof.layer_height_mm)
    )
    eff_loops = _wall_loops(wall_loops if wall_loops is not None else proc.get("wall_loops", 4))
    eff_infill = infill if infill is not None else proc.get("infill")

    profile = PrintProfile(
        printer=p_prof,
        material=m_prof,
        nozzle_mm=eff_nozzle,
        layer_height_mm=eff_layer,
        wall_loops=eff_loops,
        infill=_number("infill", eff_infill) if eff_infill is not None else None,
        bed_mm_override=_bed_dimensions(bed_mm) if bed_mm is not None else None,
        bed_margin_mm_override=_number("bed_margin_mm", bed_margin_mm) if bed_margin_mm is not None else None,
        max_overhang_deg_override=_number("max_overhang_deg", max_overhang_deg) if max_overhang_deg is not None else None,
        max_bridge_mm_override=_number("max_bridge_mm", max_bridge_mm) if max_bridge_mm is not None else None,
        min_wall_mm_override=_number("min_wall_mm", min_wall_mm) if min_wall_mm is not None else None,
        min_clearance_mm_override=_number("min_clearance_mm", min_clearance_mm) if min_clearance_mm is not None else None,
        explicit_printer=printer is not None or "base" in p_sec,
        explicit_nozzle=nozzle_mm is not None or "nozzle_mm" in proc or "nozzle_mm" in p_sec,
    )
    derived_scales = (profile.wall_mm, profile.min_wall_mm, profile.first_layers_mm)
    if profile.line_width_mm <= 0 or not all(math.isfinite(value) for value in derived_scales):
        raise ValueError("nozzle, wall count or layer height is outside the representable range")
    if not math.isfinite(math.prod(profile.bed_mm) / 1000 * profile.density):
        raise ValueError("bed dimensions or material density are too large to estimate mass")
    return profile
