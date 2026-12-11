"""Printer, material, and process profiles.

Separates hardware/material limits from universal geometric identities so rules
reflect the actual printer, nozzle, layer height, and filament being used.

Nozzle-dependent thresholds (line width, layer-height range, minimum wall, minimum
feature) are derived from the effective nozzle unless set explicitly. Precedence, highest
first:

1. explicit arguments (CLI flags, MCP arguments, API keyword arguments);
2. brief keys (``brief_values``);
3. the profile file's ``[process]`` section;
4. the selected nozzle/toolhead variant's hardware values, then the printer (built-in or the
   profile file's ``[printer]`` section). Values tied to a nozzle (line width, layer range,
   min wall, min feature) only apply while the effective nozzle matches that variant's or
   printer's nozzle; an explicit ``--nozzle`` that differs re-derives them;
5. values derived from the nozzle (see ``derived_*`` below) or the material.

The nozzle itself comes from the highest tier that sets a nozzle or a variant. Within one tier
a nozzle beats a variant; a variant beats a nozzle from a lower tier, and then its own layer
height also beats lower-tier layer heights (so a 0.6 mm variant never runs with a 0.4 mm
profile's nozzle or layer).

A slicer import's fixed layer height widens the layer range (from any of the tiers above) to
include it, only while the effective nozzle is the one the slicer set it for: the slicer prints
that layer height, but a different nozzle gets that nozzle's own range.
"""

from __future__ import annotations

import math
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .slicer_profiles import SlicerLayer

# Untrusted profile files are small text; refuse anything bigger before parsing.
MAX_PROFILE_BYTES = 4 * 1024 * 1024
MAX_PROFILE_VARIANTS = 64
NOZZLE_MM_RANGE = (0.05, 3.0)
_TIE_TOL_MM = 1e-6
# Routed to the slicer importer (zipped bundles only to explain that they must be unzipped first).
_IMPORT_SUFFIXES = (".ini", ".json", ".3mf", ".config", ".orca_printer", ".orca_filament", ".bbscfg", ".bbsflmt", ".zip")


def derived_line_width_mm(nozzle_mm: float) -> float:
    """Default extrusion line width: 105% of the nozzle (matches common slicer defaults)."""
    return round(nozzle_mm * 1.05, 3)


def derived_min_wall_mm(nozzle_mm: float, line_width_mm: float) -> float:
    """Default minimum wall: three nozzle widths (1.2 mm at 0.4 mm), never under two line widths."""
    return round(max(3.0 * nozzle_mm, 2.0 * line_width_mm), 3)


def derived_min_feature_mm(nozzle_mm: float) -> float:
    """Default minimum printable feature: one nozzle width (thinner walls often vanish when sliced)."""
    return round(nozzle_mm, 3)


def derived_layer_height_range_mm(nozzle_mm: float) -> tuple[float, float]:
    """Default printable layer heights: 15%..80% of the nozzle diameter."""
    return (round(0.15 * nozzle_mm, 3), round(0.8 * nozzle_mm, 3))


def derived_layer_height_mm(nozzle_mm: float) -> float:
    """Default layer height for a named nozzle variant: half the nozzle (0.2 mm at 0.4 mm)."""
    return round(0.5 * nozzle_mm, 3)


@dataclass(frozen=True)
class NozzleVariant:
    """A named nozzle/toolhead setup for a printer (stock 0.6 mm, a CHT 0.6, a 0.25 mm detail nozzle, ...).

    Fields left ``None`` are derived from ``nozzle_mm``. ``max_overhang_deg`` replaces the printer's
    overhang capability when set.
    """

    name: str
    nozzle_mm: float
    layer_height_mm: float | None = None
    line_width_mm: float | None = None
    layer_height_range_mm: tuple[float, float] | None = None
    min_wall_mm: float | None = None
    min_feature_mm: float | None = None
    max_overhang_deg: float | None = None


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
    # Nozzle-tied hardware values (None = derive from the nozzle). They apply only while the
    # effective nozzle equals ``nozzle_mm``.
    line_width_mm: float | None = None
    layer_height_range_mm: tuple[float, float] | None = None
    min_wall_mm: float | None = None
    min_feature_mm: float | None = None
    # Steepest overhang (degrees from vertical) this printer/toolhead prints cleanly. Caps the material's limit.
    max_overhang_deg: float | None = None
    variants: tuple[NozzleVariant, ...] = ()

    def variant(self, name: str) -> NozzleVariant:
        """Look up a named nozzle/toolhead variant (case-insensitive)."""
        key = str(name).strip().lower()
        for v in self.variants:
            if v.name.lower() == key:
                return v
        known = ", ".join(v.name for v in self.variants) or "none"
        raise ValueError(f"printer '{self.name}' has no nozzle variant '{name}' (known: {known})")

    def with_variant(self, name: str) -> PrinterProfile:
        """This printer fitted with the named nozzle/toolhead variant."""
        v = self.variant(name)
        return replace(
            self,
            nozzle_mm=v.nozzle_mm,
            layer_height_mm=v.layer_height_mm if v.layer_height_mm is not None else derived_layer_height_mm(v.nozzle_mm),
            line_width_mm=v.line_width_mm,
            layer_height_range_mm=v.layer_height_range_mm,
            min_wall_mm=v.min_wall_mm,
            min_feature_mm=v.min_feature_mm,
            max_overhang_deg=v.max_overhang_deg if v.max_overhang_deg is not None else self.max_overhang_deg,
        )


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


def _stock_variants(*sizes: float) -> tuple[NozzleVariant, ...]:
    return tuple(NozzleVariant(f"{s:g}", s) for s in sizes)


_BAMBU_NOZZLES = _stock_variants(0.2, 0.4, 0.6, 0.8)
_COMMON_NOZZLES = _stock_variants(0.2, 0.4, 0.6, 0.8)

PRINTER_PROFILES: dict[str, PrinterProfile] = {
    "p2s": PrinterProfile(
        "p2s",
        (256.0, 256.0, 256.0),
        enclosed=True,
        active_chamber_cooling=True,
        exclusion_zones_mm=(),
        aux_fan_zones_mm=((0.0, 0.0, 18.0, 256.0),),
        variants=_BAMBU_NOZZLES,
    ),
    "p1s": PrinterProfile(
        "p1s",
        (256.0, 256.0, 256.0),
        enclosed=True,
        exclusion_zones_mm=((0.0, 0.0, 18.0, 28.0),),
        aux_fan_zones_mm=((0.0, 0.0, 18.0, 256.0),),
        variants=_BAMBU_NOZZLES,
    ),
    "x1c": PrinterProfile(
        "x1c",
        (256.0, 256.0, 256.0),
        enclosed=True,
        exclusion_zones_mm=((0.0, 0.0, 18.0, 28.0),),
        aux_fan_zones_mm=((0.0, 0.0, 18.0, 256.0),),
        variants=_BAMBU_NOZZLES,
    ),
    "a1": PrinterProfile("a1", (256.0, 256.0, 256.0), enclosed=False, variants=_BAMBU_NOZZLES),
    "a1mini": PrinterProfile("a1mini", (180.0, 180.0, 180.0), enclosed=False, variants=_BAMBU_NOZZLES),
    "mk4": PrinterProfile(
        "mk4", (250.0, 210.0, 220.0), enclosed=False, variants=_stock_variants(0.25, 0.3, 0.4, 0.5, 0.6, 0.8)
    ),
    "ender3": PrinterProfile("ender3", (220.0, 220.0, 250.0), enclosed=False, variants=_COMMON_NOZZLES),
    "voron24_350": PrinterProfile("voron24_350", (350.0, 350.0, 350.0), enclosed=True, variants=_COMMON_NOZZLES),
    "generic": PrinterProfile("generic", (220.0, 220.0, 220.0), enclosed=False, variants=_COMMON_NOZZLES),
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
    line_width_mm_override: float | None = None
    min_feature_mm_override: float | None = None
    layer_height_range_mm_override: tuple[float, float] | None = None
    variant: str | None = None
    notes: tuple[str, ...] = ()

    @property
    def _nozzle_tied(self) -> bool:
        """True while the effective nozzle is the one the printer/variant hardware values were set for."""
        return abs(self.nozzle_mm - self.printer.nozzle_mm) <= _TIE_TOL_MM

    def _hw(self, value: Any) -> Any:
        return value if self._nozzle_tied else None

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
        if self.line_width_mm_override is not None:
            return self.line_width_mm_override
        hw = self._hw(self.printer.line_width_mm)
        return hw if hw is not None else derived_line_width_mm(self.nozzle_mm)

    @property
    def wall_mm(self) -> float:
        return round(self.wall_loops * self.line_width_mm, 3)

    @property
    def min_wall_mm(self) -> float:
        if self.min_wall_mm_override is not None:
            return self.min_wall_mm_override
        hw = self._hw(self.printer.min_wall_mm)
        return hw if hw is not None else derived_min_wall_mm(self.nozzle_mm, self.line_width_mm)

    @property
    def min_feature_mm(self) -> float:
        if self.min_feature_mm_override is not None:
            return self.min_feature_mm_override
        hw = self._hw(self.printer.min_feature_mm)
        return hw if hw is not None else derived_min_feature_mm(self.nozzle_mm)

    @property
    def hard_min_wall_mm(self) -> float:
        """Walls narrower than the minimum feature (one nozzle width by default) frequently disappear when sliced."""
        return self.min_feature_mm

    @property
    def min_feature_configured(self) -> bool:
        """True when the minimum feature was set (explicitly, in ``[process]``, or by the printer/variant), not derived."""
        return self.min_feature_mm_override is not None or self._hw(self.printer.min_feature_mm) is not None

    @property
    def effective_min_wall_mm(self) -> float:
        """The P006 thin-wall limit.

        ``min_wall_mm``, raised to ``min_feature_mm`` only when the minimum feature was configured. A derived
        minimum feature never raises a minimum wall you set (the derived wall is always above it anyway).
        """
        if self.min_feature_configured:
            return max(self.min_wall_mm, self.min_feature_mm)
        return self.min_wall_mm

    @property
    def layer_height_range_mm(self) -> tuple[float, float]:
        if self.layer_height_range_mm_override is not None:
            return self.layer_height_range_mm_override
        hw = self._hw(self.printer.layer_height_range_mm)
        return hw if hw is not None else derived_layer_height_range_mm(self.nozzle_mm)

    @property
    def printer_max_overhang_deg(self) -> float | None:
        """The printer/toolhead overhang capability, if set (degrees from vertical)."""
        return self.printer.max_overhang_deg

    @property
    def max_overhang_deg(self) -> float:
        if self.max_overhang_deg_override is not None:
            return self.max_overhang_deg_override
        cap = self.printer.max_overhang_deg
        mat = self.material.max_overhang_deg
        return min(mat, cap) if cap is not None else mat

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

    def threshold_sources(self) -> dict[str, str]:
        """Where each nozzle/printer-dependent threshold came from: explicit, variant, printer, material or derived."""
        hw = f"variant {self.variant}" if self.variant else "printer"

        def pick(override: Any, hw_value: Any, fallback: str) -> str:
            if override is not None:
                return "explicit"
            if self._hw(hw_value) is not None:
                return hw
            return fallback

        if self.max_overhang_deg_override is not None:
            overhang = "explicit"
        elif self.printer.max_overhang_deg is not None and self.printer.max_overhang_deg < self.material.max_overhang_deg:
            overhang = hw
        else:
            overhang = "material"
        return {
            "line_width_mm": pick(self.line_width_mm_override, self.printer.line_width_mm, "derived"),
            "layer_height_range_mm": pick(self.layer_height_range_mm_override, self.printer.layer_height_range_mm, "derived"),
            "min_wall_mm": pick(self.min_wall_mm_override, self.printer.min_wall_mm, "derived"),
            "min_feature_mm": pick(self.min_feature_mm_override, self.printer.min_feature_mm, "derived"),
            "max_overhang_deg": overhang,
        }

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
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
            "effective_min_wall_mm": self.effective_min_wall_mm,
            "max_overhang_deg": self.max_overhang_deg,
            "max_bridge_mm": self.max_bridge_mm,
            "min_clearance_mm": self.min_clearance_mm,
            "variant": self.variant,
            "line_width_mm": self.line_width_mm,
            "layer_height_range_mm": list(self.layer_height_range_mm),
            "min_feature_mm": self.min_feature_mm,
            "printer_max_overhang_deg": self.printer_max_overhang_deg,
            "threshold_sources": self.threshold_sources(),
        }
        if self.notes:
            out["notes"] = list(self.notes)
        return out


# --- Validation --------------------------------------------------------------


def _num(raw: Any, what: str, lo: float | None = None, hi: float | None = None, *, lo_inclusive: bool = False) -> float:
    """A finite number within (lo, hi] (or [lo, hi] with ``lo_inclusive``); bools and strings are rejected."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{what} must be a number, got {raw!r}")
    v = float(raw)
    if not math.isfinite(v):
        raise ValueError(f"{what} must be finite, got {raw!r}")
    if lo is not None and (v < lo if lo_inclusive else v <= lo):
        raise ValueError(f"{what} must be {'>=' if lo_inclusive else '>'} {lo:g}, got {v:g}")
    if hi is not None and v > hi:
        raise ValueError(f"{what} must be <= {hi:g}, got {v:g}")
    return v


def _opt_num(raw: Any, what: str, lo: float | None = None, hi: float | None = None, *, lo_inclusive: bool = False) -> float | None:
    return None if raw is None else _num(raw, what, lo, hi, lo_inclusive=lo_inclusive)


def _int(raw: Any, what: str, lo: int, hi: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int):
        if isinstance(raw, float) and raw.is_integer():
            raw = int(raw)
        else:
            raise ValueError(f"{what} must be an integer, got {raw!r}")
    if not lo <= raw <= hi:
        raise ValueError(f"{what} must be between {lo} and {hi}, got {raw}")
    return int(raw)


def _bool(raw: Any, what: str) -> bool:
    if not isinstance(raw, bool):
        raise ValueError(f"{what} must be true or false, got {raw!r}")
    return raw


def _str(raw: Any, what: str, max_len: int = 80) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{what} must be a non-empty string, got {raw!r}")
    s = raw.strip()
    if len(s) > max_len:
        raise ValueError(f"{what} is longer than {max_len} characters")
    return s


def _nozzle(raw: Any, what: str) -> float:
    return _num(raw, what, NOZZLE_MM_RANGE[0], NOZZLE_MM_RANGE[1])


def _vec3(raw: Any, what: str) -> tuple[float, float, float]:
    if not isinstance(raw, (list, tuple)) or len(raw) != 3:
        raise ValueError(f"{what} must be [x, y, z], got {raw!r}")
    x, y, z = (_num(v, what, 0.0, 10_000.0) for v in raw)
    return (x, y, z)


def _layer_range(raw: Any, what: str) -> tuple[float, float]:
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise ValueError(f"{what} must be [min, max], got {raw!r}")
    lo = _num(raw[0], what, 0.0, NOZZLE_MM_RANGE[1])
    hi = _num(raw[1], what, 0.0, NOZZLE_MM_RANGE[1])
    if lo > hi:
        raise ValueError(f"{what} minimum {lo:g} exceeds maximum {hi:g}")
    return (lo, hi)


def _overhang(raw: Any, what: str) -> float:
    return _num(raw, what, 0.0, 90.0)


def parse_bed_spec(spec: str) -> tuple[float, float, float]:
    """Parse '256x256x256' or '250,210,220' into (x, y, z) mm."""
    cleaned = spec.lower().replace(",", "x").replace(" ", "")
    parts = [p for p in cleaned.split("x") if p]
    if len(parts) != 3:
        raise ValueError(f"bed size must be WxDxH (e.g. 256x256x256), got {spec!r}")
    try:
        vals = tuple(float(p) for p in parts)
    except ValueError:
        raise ValueError(f"bed size must be WxDxH numbers (e.g. 256x256x256), got {spec!r}") from None
    if any(not math.isfinite(v) for v in vals):
        raise ValueError(f"bed dimensions must be finite, got {spec!r}")
    if any(v <= 0 for v in vals):
        raise ValueError(f"bed dimensions must be positive, got {vals}")
    return vals  # type: ignore[return-value]


def _parse_zones(raw: Any, field_name: str = "exclusion_zones_mm") -> tuple[tuple[float, float, float, float], ...]:
    """Parse [[x_min, y_min, x_max, y_max], ...] bed zones."""
    if not isinstance(raw, (list, tuple)):
        raise ValueError(f"{field_name} must be a list of [x0, y0, x1, y1] boxes, got {type(raw).__name__}")
    if len(raw) > 256:
        raise ValueError(f"{field_name} has more than 256 zones")
    zones: list[tuple[float, float, float, float]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 4:
            raise ValueError(f"each {field_name} entry must be [x_min, y_min, x_max, y_max], got {item!r}")
        x0, y0, x1, y1 = (_num(v, field_name, -10_000.0, 10_000.0) for v in item)
        zones.append((min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)))
    return tuple(zones)


# --- Profile files ------------------------------------------------------------

_PRINTER_KEYS = frozenset(
    {
        "base", "name", "bed_mm", "bed_margin_mm", "enclosed", "nozzle_mm", "layer_height_mm", "exclusion_zones_mm",
        "active_chamber_cooling", "aux_fan_zones_mm", "line_width_mm", "layer_height_range_mm", "min_wall_mm",
        "min_feature_mm", "max_overhang_deg", "variants",
    }
)  # fmt: skip
_VARIANT_KEYS = frozenset(
    {"nozzle_mm", "layer_height_mm", "line_width_mm", "layer_height_range_mm", "min_wall_mm", "min_feature_mm", "max_overhang_deg"}
)
_MATERIAL_KEYS = frozenset(
    {
        "base", "name", "density_g_cm3", "default_infill", "max_overhang_deg", "max_bridge_mm", "min_clearance_mm",
        "softening_c", "default_bed_c", "brittle_z_layers",
    }
)  # fmt: skip
_PROCESS_KEYS = frozenset(
    {
        "variant", "nozzle_mm", "layer_height_mm", "layer_height_range_mm", "line_width_mm", "wall_loops", "infill",
        "min_wall_mm", "min_feature_mm", "max_overhang_deg", "max_bridge_mm", "min_clearance_mm",
    }
)  # fmt: skip
_SECTIONS = {"printer": _PRINTER_KEYS, "material": _MATERIAL_KEYS, "process": _PROCESS_KEYS}
# Brief keys that rank between explicit arguments and the profile file (see ``resolve_profile(brief_values=...)``).
_BRIEF_TIER_KEYS = frozenset(
    {"nozzle_mm", "variant", "layer_height_mm", "line_width_mm", "min_wall_mm", "min_feature_mm", "max_overhang_deg", "bed_mm"}
)


def read_profile_text(path: str | Path, max_bytes: int = MAX_PROFILE_BYTES) -> str:
    """Read a small UTF-8 profile file, refusing files over ``max_bytes`` before reading them."""
    p = Path(path)
    if not p.is_file():
        raise ValueError(f"{p}: profile file not found")
    size = p.stat().st_size
    if size > max_bytes:
        raise ValueError(f"{p.name}: profile file is {size} bytes (cap {max_bytes // (1024 * 1024)} MiB)")
    with p.open("rb") as fh:
        data = fh.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"{p.name}: profile file exceeds the {max_bytes // (1024 * 1024)} MiB cap")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise ValueError(f"{p.name}: profile file is not UTF-8 text ({e.reason})") from None


def _load_profile_data(path: str | Path) -> tuple[dict[str, Any], list[str], SlicerLayer | None]:
    """Load a profile as ``{"printer": {...}, "material": {...}, "process": {...}}``, import notes and,
    for a slicer import, the slicer's fixed layer height and its nozzle.

    ``.toml`` is printlint's own format; ``.ini``/``.json``/``.3mf`` files and directories are imported
    from PrusaSlicer / OrcaSlicer / Bambu Studio exports (see :mod:`printlint.slicer_profiles`).
    """
    p = Path(path)
    if p.is_dir() or p.suffix.lower() in _IMPORT_SUFFIXES:
        from .slicer_profiles import import_slicer_profile

        imported = import_slicer_profile(p)
        return imported.data, list(imported.notes), imported.slicer_layer
    text = read_profile_text(p)
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ValueError(f"{p.name}: invalid TOML profile: {e}") from None
    return data, [], None


def load_profile_file(path: str | Path) -> dict[str, Any]:
    """Load custom printer/material/process overrides from a TOML profile or an importable slicer export.

    For a slicer export this is the settings tables only; the nozzle-conditional widening of the layer
    range to the slicer's own layer height happens in :func:`resolve_profile`.
    """
    return _load_profile_data(path)[0]


def _section(raw: Mapping[str, Any], name: str, where: str, notes: list[str]) -> dict[str, Any]:
    sec = raw.get(name, {})
    if not isinstance(sec, Mapping):
        raise ValueError(f"{where}: [{name}] must be a table, got {type(sec).__name__}")
    allowed = _SECTIONS[name]
    for key in sec:
        if key not in allowed:
            notes.append(f"{where}: ignored unknown key [{name}] {key!r} (known: {', '.join(sorted(allowed))})")
    return dict(sec)


def _parse_variant(name: str, raw: Any, where: str, notes: list[str]) -> NozzleVariant:
    what = f"{where}: [printer.variants.{name}]"
    if not isinstance(raw, Mapping):
        raise ValueError(f"{what} must be a table")
    for key in raw:
        if key not in _VARIANT_KEYS:
            notes.append(f"{what}: ignored unknown key {key!r}")
    if "nozzle_mm" not in raw:
        raise ValueError(f"{what} needs nozzle_mm")
    return NozzleVariant(
        name=_str(name, f"{what} name", 40),
        nozzle_mm=_nozzle(raw["nozzle_mm"], f"{what} nozzle_mm"),
        layer_height_mm=_opt_num(raw.get("layer_height_mm"), f"{what} layer_height_mm", 0.0, NOZZLE_MM_RANGE[1]),
        line_width_mm=_opt_num(raw.get("line_width_mm"), f"{what} line_width_mm", 0.0, 10.0),
        layer_height_range_mm=(
            _layer_range(raw["layer_height_range_mm"], f"{what} layer_height_range_mm") if "layer_height_range_mm" in raw else None
        ),
        min_wall_mm=_opt_num(raw.get("min_wall_mm"), f"{what} min_wall_mm", 0.0, 100.0),
        min_feature_mm=_opt_num(raw.get("min_feature_mm"), f"{what} min_feature_mm", 0.0, 10.0),
        max_overhang_deg=_overhang(raw["max_overhang_deg"], f"{what} max_overhang_deg") if "max_overhang_deg" in raw else None,
    )


def _apply_printer_section(base: PrinterProfile, sec: dict[str, Any], where: str, notes: list[str]) -> PrinterProfile:
    w = f"{where}: [printer]"
    variants = list(base.variants)
    raw_variants = sec.get("variants")
    if raw_variants is not None:
        if not isinstance(raw_variants, Mapping):
            raise ValueError(f"{w} variants must be a table of named variants")
        if len(raw_variants) > MAX_PROFILE_VARIANTS:
            raise ValueError(f"{w} has more than {MAX_PROFILE_VARIANTS} variants")
        for vname, vraw in raw_variants.items():
            v = _parse_variant(str(vname), vraw, where, notes)
            variants = [old for old in variants if old.name.lower() != v.name.lower()] + [v]
    nozzle = _nozzle(sec["nozzle_mm"], f"{w} nozzle_mm") if "nozzle_mm" in sec else base.nozzle_mm
    # A [printer] section that changes the nozzle drops the base printer's nozzle-tied values.
    same_nozzle = abs(nozzle - base.nozzle_mm) <= _TIE_TOL_MM

    def tied(key: str, parse: Any, old: Any) -> Any:
        if key in sec:
            return parse(sec[key], f"{w} {key}")
        return old if same_nozzle else None

    return replace(
        base,
        name=_str(sec["name"], f"{w} name") if "name" in sec else base.name,
        bed_mm=_vec3(sec["bed_mm"], f"{w} bed_mm") if "bed_mm" in sec else base.bed_mm,
        bed_margin_mm=(
            _num(sec["bed_margin_mm"], f"{w} bed_margin_mm", 0.0, 1000.0, lo_inclusive=True)
            if "bed_margin_mm" in sec
            else base.bed_margin_mm
        ),
        enclosed=_bool(sec["enclosed"], f"{w} enclosed") if "enclosed" in sec else base.enclosed,
        nozzle_mm=nozzle,
        layer_height_mm=(
            _num(sec["layer_height_mm"], f"{w} layer_height_mm", 0.0, NOZZLE_MM_RANGE[1])
            if "layer_height_mm" in sec
            else base.layer_height_mm
        ),
        exclusion_zones_mm=(
            _parse_zones(sec["exclusion_zones_mm"], "exclusion_zones_mm") if "exclusion_zones_mm" in sec else base.exclusion_zones_mm
        ),
        active_chamber_cooling=(
            _bool(sec["active_chamber_cooling"], f"{w} active_chamber_cooling")
            if "active_chamber_cooling" in sec
            else base.active_chamber_cooling
        ),
        aux_fan_zones_mm=(
            _parse_zones(sec["aux_fan_zones_mm"], "aux_fan_zones_mm") if "aux_fan_zones_mm" in sec else base.aux_fan_zones_mm
        ),
        line_width_mm=tied("line_width_mm", lambda r, x: _num(r, x, 0.0, 10.0), base.line_width_mm),
        layer_height_range_mm=tied("layer_height_range_mm", _layer_range, base.layer_height_range_mm),
        min_wall_mm=tied("min_wall_mm", lambda r, x: _num(r, x, 0.0, 100.0), base.min_wall_mm),
        min_feature_mm=tied("min_feature_mm", lambda r, x: _num(r, x, 0.0, 10.0), base.min_feature_mm),
        max_overhang_deg=_overhang(sec["max_overhang_deg"], f"{w} max_overhang_deg") if "max_overhang_deg" in sec else base.max_overhang_deg,
        variants=tuple(variants),
    )


def _apply_material_section(base: MaterialProfile, sec: dict[str, Any], where: str) -> MaterialProfile:
    w = f"{where}: [material]"

    def num(key: str, lo: float, hi: float, old: float, lo_inclusive: bool = False) -> float:
        return _num(sec[key], f"{w} {key}", lo, hi, lo_inclusive=lo_inclusive) if key in sec else old

    return replace(
        base,
        name=_str(sec["name"], f"{w} name") if "name" in sec else base.name,
        density_g_cm3=num("density_g_cm3", 0.0, 25.0, base.density_g_cm3),
        default_infill=num("default_infill", 0.0, 1.0, base.default_infill, True),
        max_overhang_deg=_overhang(sec["max_overhang_deg"], f"{w} max_overhang_deg") if "max_overhang_deg" in sec else base.max_overhang_deg,
        max_bridge_mm=num("max_bridge_mm", 0.0, 1000.0, base.max_bridge_mm),
        min_clearance_mm=num("min_clearance_mm", 0.0, 50.0, base.min_clearance_mm, True),
        softening_c=num("softening_c", -50.0, 1000.0, base.softening_c),
        default_bed_c=num("default_bed_c", -50.0, 1000.0, base.default_bed_c),
        brittle_z_layers=_bool(sec["brittle_z_layers"], f"{w} brittle_z_layers") if "brittle_z_layers" in sec else base.brittle_z_layers,
    )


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
    line_width_mm: float | None = None,
    min_feature_mm: float | None = None,
    variant: str | None = None,
    brief_values: Mapping[str, Any] | None = None,
) -> PrintProfile:
    """Resolve printer + material + process settings into one validated :class:`PrintProfile`.

    See the module docstring for precedence. ``brief_values`` holds a brief's keys (``nozzle_mm``,
    ``variant``, ``layer_height_mm``, ``line_width_mm``, ``min_wall_mm``, ``min_feature_mm``,
    ``max_overhang_deg``, ``bed_mm``): they rank below the keyword arguments and above the profile file.
    Raises ``ValueError`` on unknown names, malformed files, non-finite or out-of-range values, and an
    explicit layer height outside the nozzle's range.
    """
    bv = {k: v for k, v in (brief_values or {}).items() if v is not None}
    unknown_brief = set(bv) - _BRIEF_TIER_KEYS
    if unknown_brief:
        raise TypeError(f"resolve_profile: unsupported brief_values keys {sorted(unknown_brief)}")

    def kw_or_brief(kwarg: Any, key: str) -> Any:
        return kwarg if kwarg is not None else bv.get(key)

    line_width_mm = kw_or_brief(line_width_mm, "line_width_mm")
    min_wall_mm = kw_or_brief(min_wall_mm, "min_wall_mm")
    min_feature_mm = kw_or_brief(min_feature_mm, "min_feature_mm")
    max_overhang_deg = kw_or_brief(max_overhang_deg, "max_overhang_deg")
    bed_mm = kw_or_brief(bed_mm, "bed_mm")
    notes: list[str] = []
    raw_file: dict[str, Any] = {}
    where = ""
    slicer_layer: SlicerLayer | None = None
    if profile_file:
        where = Path(profile_file).name
        raw_file, import_notes, slicer_layer = _load_profile_data(profile_file)
        notes.extend(import_notes)
    p_sec = _section(raw_file, "printer", where, notes)
    m_sec = _section(raw_file, "material", where, notes)
    proc = _section(raw_file, "process", where, notes)

    # Explicit non-None printer/material overrides profile_file's base
    p_name = str(printer if printer is not None else p_sec.get("base", "p1s")).lower()
    if p_name not in PRINTER_PROFILES:
        raise ValueError(f"unknown printer '{p_name}' (known: {sorted(PRINTER_PROFILES)})")
    p_prof = PRINTER_PROFILES[p_name]
    if p_sec and printer is None:
        p_prof = _apply_printer_section(p_prof, p_sec, where, notes)
    elif p_sec:
        notes.append(f"{where}: [printer] section ignored because printer '{p_name}' was given explicitly")

    m_name = str(material if material is not None else m_sec.get("base", "petg")).lower()
    if m_name not in MATERIAL_PROFILES:
        raise ValueError(f"unknown material '{m_name}' (known: {sorted(MATERIAL_PROFILES)})")
    m_prof = MATERIAL_PROFILES[m_name]
    if m_sec and material is None:
        m_prof = _apply_material_section(m_prof, m_sec, where)
    elif m_sec:
        notes.append(f"{where}: [material] section ignored because material '{m_name}' was given explicitly")

    pw = f"{where}: [process]"

    # Nozzle, variant and layer height each come from the highest tier that sets them:
    # 0 = explicit argument, 1 = brief, 2 = the file's [process] section.
    def tiered(kwarg: Any, key: str) -> tuple[Any, int | None, str]:
        if kwarg is not None:
            return kwarg, 0, key
        if key in bv:
            return bv[key], 1, f"brief {key}"
        if key in proc:
            return proc[key], 2, f"{pw} {key}"
        return None, None, key

    var_raw, var_tier, var_what = tiered(variant, "variant")
    noz_raw, noz_tier, noz_what = tiered(nozzle_mm, "nozzle_mm")
    layer_raw, layer_tier, layer_src = tiered(layer_height_mm, "layer_height_mm")
    tier_name = {0: "explicit", 1: "brief", 2: "profile [process]"}
    base_layer = p_prof.layer_height_mm
    layer_is_builtin_default = printer is not None or "layer_height_mm" not in p_sec
    var_name: str | None = None
    if var_raw is not None:
        var_name = p_prof.variant(_str(var_raw, var_what, 40)).name
        p_prof = p_prof.with_variant(var_name)

    parsed_nozzle = _nozzle(noz_raw, noz_what) if noz_raw is not None else None
    # A nozzle wins over a variant set at the same or a lower tier; a variant wins over a lower-tier nozzle.
    if parsed_nozzle is not None and (var_tier is None or (noz_tier is not None and noz_tier <= var_tier)):
        eff_nozzle = parsed_nozzle
    else:
        eff_nozzle = p_prof.nozzle_mm
        if parsed_nozzle is not None and abs(parsed_nozzle - eff_nozzle) > _TIE_TOL_MM:
            notes.append(
                f"{noz_what} {parsed_nozzle:g} mm ignored: the {tier_name[var_tier or 0]} variant '{var_name}' "
                f"sets the nozzle to {eff_nozzle:g} mm"
            )
    tied = abs(eff_nozzle - p_prof.nozzle_mm) <= _TIE_TOL_MM
    # A variant chosen above the profile file replaces the file's layer height and layer range with its own.
    variant_layer_applies = var_name is not None and tied
    variant_outranks_file = variant_layer_applies and var_tier is not None and var_tier < 2
    if variant_outranks_file and "layer_height_range_mm" in proc:
        notes.append(
            f"{pw} layer_height_range_mm ignored: the {tier_name[var_tier or 0]} variant '{var_name}' sets the nozzle"
        )
        proc = {k: v for k, v in proc.items() if k != "layer_height_range_mm"}
    if not tied and any(
        v is not None for v in (p_prof.line_width_mm, p_prof.layer_height_range_mm, p_prof.min_wall_mm, p_prof.min_feature_mm)
    ):
        src = f"variant '{var_name}'" if var_name else "printer"
        notes.append(
            f"nozzle {eff_nozzle:g} mm differs from the {src} nozzle {p_prof.nozzle_mm:g} mm: "
            "its line width, layer range, min wall and min feature are re-derived from the nozzle"
        )

    def explicit(kwarg: Any, key: str, parse: Any) -> Any:
        if kwarg is not None:
            return parse(kwarg, key)
        if key in proc:
            return parse(proc[key], f"{pw} {key}")
        return None

    max_nozzle_lw = 3.0 * eff_nozzle
    lw_override = explicit(line_width_mm, "line_width_mm", lambda r, w: _num(r, w, 0.5 * eff_nozzle, max_nozzle_lw, lo_inclusive=True))
    range_override = _layer_range(proc["layer_height_range_mm"], f"{pw} layer_height_range_mm") if "layer_height_range_mm" in proc else None

    profile = PrintProfile(
        printer=p_prof,
        material=m_prof,
        nozzle_mm=eff_nozzle,
        layer_height_mm=0.0,  # resolved below once the range is known
        wall_loops=_int(proc["wall_loops"], f"{pw} wall_loops", 1, 100) if "wall_loops" in proc else _int(wall_loops, "wall_loops", 1, 100),
        infill=explicit(infill, "infill", lambda r, w: _num(r, w, 0.0, 1.0, lo_inclusive=True)),
        bed_mm_override=_vec3(bed_mm, "bed_mm") if bed_mm is not None else None,
        bed_margin_mm_override=_opt_num(bed_margin_mm, "bed_margin_mm", 0.0, 1000.0, lo_inclusive=True),
        max_overhang_deg_override=explicit(max_overhang_deg, "max_overhang_deg", _overhang),
        max_bridge_mm_override=explicit(max_bridge_mm, "max_bridge_mm", lambda r, w: _num(r, w, 0.0, 1000.0)),
        min_wall_mm_override=explicit(min_wall_mm, "min_wall_mm", lambda r, w: _num(r, w, 0.0, 100.0)),
        min_clearance_mm_override=explicit(min_clearance_mm, "min_clearance_mm", lambda r, w: _num(r, w, 0.0, 50.0, lo_inclusive=True)),
        line_width_mm_override=lw_override,
        min_feature_mm_override=explicit(min_feature_mm, "min_feature_mm", lambda r, w: _num(r, w, 0.0, 10.0)),
        layer_height_range_mm_override=range_override,
        variant=var_name,
    )

    # Hardware line width (printer/variant) must also suit the nozzle it is tied to.
    lw = profile.line_width_mm
    if not 0.5 * eff_nozzle - 1e-9 <= lw <= max_nozzle_lw:
        raise ValueError(f"line width {lw:g} mm is outside 50%..300% of the {eff_nozzle:g} mm nozzle")
    lo, hi = profile.layer_height_range_mm
    # The slicer prints its own fixed layer height: widen (never narrow) the range to include it, but only
    # for the nozzle it was set for, and not when a higher-tier variant replaces the file's layer settings.
    if slicer_layer is not None and not variant_outranks_file and not lo - 1e-9 <= slicer_layer.layer_height_mm <= hi + 1e-9:
        s_layer, s_nozzle = slicer_layer.layer_height_mm, slicer_layer.nozzle_mm
        if abs(eff_nozzle - s_nozzle) > _TIE_TOL_MM:
            notes.append(
                f"{where}: the slicer's {s_layer:g} mm layer height was set for a {s_nozzle:g} mm nozzle; "
                f"the {eff_nozzle:g} mm nozzle keeps its {lo:g}..{hi:g} mm layer range"
            )
        elif s_layer <= eff_nozzle + 1e-9:
            notes.append(
                f"{where}: the slicer's {s_layer:g} mm layer height is outside the {lo:g}..{hi:g} mm range "
                f"for a {eff_nozzle:g} mm nozzle; the range is widened to include it"
            )
            lo, hi = min(lo, s_layer), max(hi, s_layer)
            profile = replace(profile, layer_height_range_mm_override=(lo, hi))
    if hi > eff_nozzle + 1e-9:
        raise ValueError(f"layer height range {lo:g}..{hi:g} mm exceeds the {eff_nozzle:g} mm nozzle diameter")

    parsed_layer = _num(layer_raw, layer_src, 0.0, NOZZLE_MM_RANGE[1]) if layer_raw is not None else None
    layer_wins = parsed_layer is not None and (
        not variant_layer_applies or (layer_tier is not None and var_tier is not None and layer_tier <= var_tier)
    )
    if parsed_layer is not None and layer_wins:
        eff_layer = parsed_layer
        layer_what = {0: "layer height", 1: "brief layer height", 2: "profile layer height"}[layer_tier or 0]
    elif variant_layer_applies:
        eff_layer = p_prof.layer_height_mm
        layer_what = f"variant '{var_name}' layer height"
        if parsed_layer is not None:
            notes.append(
                f"{layer_src} {parsed_layer:g} mm ignored: the {tier_name[var_tier or 0]} variant '{var_name}' "
                f"sets the nozzle and its {eff_layer:g} mm layer height"
            )
    elif layer_is_builtin_default:
        # The built-in 0.2 mm default follows the nozzle into its printable range (e.g. 0.16 mm on a 0.2 mm nozzle).
        eff_layer = min(max(base_layer, lo), hi)
        if eff_layer != base_layer:
            notes.append(f"default layer height {base_layer:g} mm clamped to {eff_layer:g} mm for the {eff_nozzle:g} mm nozzle")
        layer_what = ""
    else:
        eff_layer = base_layer
        layer_what = "printer layer height"
    if layer_what and not lo - 1e-9 <= eff_layer <= hi + 1e-9:
        raise ValueError(
            f"{layer_what} {eff_layer:g} mm is outside the {lo:g}..{hi:g} mm range for a {eff_nozzle:g} mm nozzle "
            "(set layer_height_range_mm in the profile if your setup really prints it)"
        )
    return replace(profile, layer_height_mm=eff_layer, notes=tuple(dict.fromkeys(notes)))
