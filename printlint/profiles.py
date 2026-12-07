"""Printer, material, and process profiles.

Separates hardware/material limits from universal geometric identities so rules
reflect the actual printer, nozzle, layer height, and filament being used.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any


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
            "material": self.material.name,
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


def parse_bed_spec(spec: str) -> tuple[float, float, float]:
    """Parse '256x256x256' or '250,210,220' into (x, y, z) mm."""
    cleaned = spec.lower().replace(",", "x").replace(" ", "")
    parts = [p for p in cleaned.split("x") if p]
    if len(parts) != 3:
        raise ValueError(f"bed size must be WxDxH (e.g. 256x256x256), got {spec!r}")
    vals = tuple(float(p) for p in parts)
    if any(v <= 0 for v in vals):
        raise ValueError(f"bed dimensions must be positive, got {vals}")
    return vals  # type: ignore[return-value]


def _parse_zones(raw: Any, field_name: str = "exclusion_zones_mm") -> tuple[tuple[float, float, float, float], ...]:
    """Parse [[x_min, y_min, x_max, y_max], ...] bed zones."""
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{field_name} must be a list of [x0, y0, x1, y1] boxes, got {type(raw).__name__}")
    zones: list[tuple[float, float, float, float]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 4:
            raise ValueError(f"each {field_name} entry must be [x_min, y_min, x_max, y_max], got {item!r}")
        x0, y0, x1, y1 = (float(v) for v in item)
        zones.append((min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)))
    return tuple(zones)


def _parse_exclusion_zones(raw: Any) -> tuple[tuple[float, float, float, float], ...]:
    """Parse [[x_min, y_min, x_max, y_max], ...] bed exclusion zones."""
    return _parse_zones(raw, "exclusion_zones_mm")


def load_profile_file(path: str | Path) -> dict[str, Any]:
    """Load custom printer/material/process overrides from a TOML profile file."""
    p = Path(path)
    return tomllib.loads(p.read_text(encoding="utf-8"))


def resolve_profile(
    printer: str | None = "p1s",
    material: str | None = "petg",
    *,
    nozzle_mm: float | None = None,
    layer_height_mm: float | None = None,
    wall_loops: int = 4,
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
    p_sec = raw_file.get("printer", {})
    m_sec = raw_file.get("material", {})
    proc = raw_file.get("process", {})

    # Explicit non-None printer/material overrides profile_file's base
    p_name = str(printer if printer is not None else p_sec.get("base", "p1s")).lower()
    if p_name not in PRINTER_PROFILES:
        raise ValueError(f"unknown printer '{p_name}' (known: {sorted(PRINTER_PROFILES)})")
    p_prof = PRINTER_PROFILES[p_name]
    if p_sec and printer is None:
        p_prof = replace(
            p_prof,
            name=str(p_sec.get("name", p_prof.name)),
            bed_mm=tuple(float(v) for v in p_sec["bed_mm"]) if "bed_mm" in p_sec else p_prof.bed_mm,  # type: ignore[arg-type]
            bed_margin_mm=float(p_sec.get("bed_margin_mm", p_prof.bed_margin_mm)),
            enclosed=bool(p_sec.get("enclosed", p_prof.enclosed)),
            nozzle_mm=float(p_sec.get("nozzle_mm", p_prof.nozzle_mm)),
            layer_height_mm=float(p_sec.get("layer_height_mm", p_prof.layer_height_mm)),
            exclusion_zones_mm=(
                _parse_exclusion_zones(p_sec["exclusion_zones_mm"])
                if "exclusion_zones_mm" in p_sec
                else p_prof.exclusion_zones_mm
            ),
            active_chamber_cooling=bool(p_sec.get("active_chamber_cooling", p_prof.active_chamber_cooling)),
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
    if m_sec and material is None:
        m_prof = replace(
            m_prof,
            name=str(m_sec.get("name", m_prof.name)),
            density_g_cm3=float(m_sec.get("density_g_cm3", m_prof.density_g_cm3)),
            default_infill=float(m_sec.get("default_infill", m_prof.default_infill)),
            max_overhang_deg=float(m_sec.get("max_overhang_deg", m_prof.max_overhang_deg)),
            max_bridge_mm=float(m_sec.get("max_bridge_mm", m_prof.max_bridge_mm)),
            min_clearance_mm=float(m_sec.get("min_clearance_mm", m_prof.min_clearance_mm)),
            softening_c=float(m_sec.get("softening_c", m_prof.softening_c)),
            default_bed_c=float(m_sec.get("default_bed_c", m_prof.default_bed_c)),
            brittle_z_layers=bool(m_sec.get("brittle_z_layers", m_prof.brittle_z_layers)),
        )

    eff_nozzle = float(nozzle_mm if nozzle_mm is not None else proc.get("nozzle_mm", p_prof.nozzle_mm))
    eff_layer = float(
        layer_height_mm if layer_height_mm is not None else proc.get("layer_height_mm", p_prof.layer_height_mm)
    )
    eff_loops = int(proc.get("wall_loops", wall_loops))
    eff_infill = infill if infill is not None else (float(proc["infill"]) if "infill" in proc else None)

    return PrintProfile(
        printer=p_prof,
        material=m_prof,
        nozzle_mm=eff_nozzle,
        layer_height_mm=eff_layer,
        wall_loops=eff_loops,
        infill=eff_infill,
        bed_mm_override=bed_mm,
        bed_margin_mm_override=bed_margin_mm,
        max_overhang_deg_override=max_overhang_deg,
        max_bridge_mm_override=max_bridge_mm,
        min_wall_mm_override=min_wall_mm,
        min_clearance_mm_override=min_clearance_mm,
    )
