"""Resolve a plate's filament declarations after reading its depositing tools."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .metadata import (
    _FILAMENT_TYPE_RE,
    _FILAMENT_USAGE_RE,
    _filament_types,
    _filament_values,
    _has_filament_usage,
    _is_filament_used,
    _ProjectMeta,
    _try_float,
)

_STUDIO = re.compile(r"^;\s*BambuStudio\s+[0-9]+(?:\.[0-9]+){2,3}$", re.IGNORECASE)
_PLAN = re.compile(r"^;\s*filament\s*:\s*(.*)$", re.IGNORECASE)
_SEQUENCE = re.compile(r"^;\s*print_sequence\s*=\s*(.*)$", re.IGNORECASE)
_MIXED = re.compile(r"^;\s*filament_is_mixed\s*=\s*(.*)$", re.IGNORECASE)
_SLOT_SETTING = re.compile(r"^;\s*filament_(?:density|diameter)\s*[:=]\s*(.*)$", re.IGNORECASE)
_Amounts = tuple[float | None, ...]


def _plan_ids(raw: str) -> tuple[int, ...]:
    """Studio's by-layer plan is already in ascending project slot order."""
    if ";" in raw:
        return ()
    ids: list[int] = []
    for value in _filament_values(raw, 256):
        token = value.strip()
        if not re.fullmatch(r"[1-9][0-9]{0,2}", token):
            return ()
        slot = int(token)
        if slot > 255 or (ids and slot <= ids[-1]):
            return ()
        ids.append(slot)
    return tuple(ids)


def _usage_values(raw: str) -> _Amounts:
    fields = _filament_values(raw, 256)
    if len(fields) == 1:
        fields = raw.split(maxsplit=255)
    if len(fields) > 255:
        return ()
    return tuple(value if (value := _try_float(token)) is not None and value >= 0 else None for token in fields)


@dataclass
class _PlateUsage:
    filaments: tuple[dict[str, Any], ...]
    declared_types: tuple[str, ...]
    used_count: int
    used_slots: set[int]


@dataclass
class _FilamentHeader:
    """Keep the inventory, plan and usage vectors separate until the end of the plate."""

    studio: bool = False
    by_layer: bool | None = None
    mixed: bool = False
    plan: tuple[int, ...] | None = None
    types: tuple[str, ...] = ()
    slot_count: int = 0
    vectors: dict[str, _Amounts] = field(default_factory=dict)
    inconsistent: bool = False

    def read(self, line: str) -> None:
        if ":" not in line and "=" not in line:
            if not self.studio and _STUDIO.match(line):
                self.studio = True
            return
        if match := _PLAN.match(line):
            self.plan = _plan_ids(match[1]) if self.plan is None else ()
        elif match := _FILAMENT_TYPE_RE.match(line):
            types = _filament_types(match[1])
            if self.types and self.types != types:
                self.inconsistent = True
            else:
                self.types = types
        elif match := _SEQUENCE.match(line):
            self.by_layer = self.by_layer is not False and match[1].lower() == "by layer"
        elif match := _MIXED.match(line):
            self.mixed |= any(v.strip() not in ("", "0") for v in _filament_values(match[1]))
        elif match := _SLOT_SETTING.match(line):
            self.slot_count = max(self.slot_count, len(_filament_values(match[1])))
        elif (match := _FILAMENT_USAGE_RE.match(line)) and match["values"]:
            unit = match["unit"].lower()
            key = "total_g" if unit == "g" and match["total"] else unit
            numbers = _usage_values(match["values"])
            if not numbers or None in numbers or (key in self.vectors and self.vectors[key] != numbers):
                self.inconsistent = True
            self.vectors.setdefault(key, numbers)

    @property
    def mass(self) -> float | None:
        for key, precision in (("total_g", 4), ("g", 2)):
            if (grams := self.vectors.get(key)) and None not in grams:
                total = sum(g for g in grams if g is not None)
                if math.isfinite(total):
                    return round(total, precision)
        return None

    def resolve(
        self,
        project: _ProjectMeta | None,
        xml: tuple[dict[str, Any], ...],
        depositing_tools: set[int | None],
    ) -> _PlateUsage:
        project_types = project.filament_types if project else ()
        inventory = self.types or project_types
        width = max(len(inventory), len(project_types), self.slot_count)
        studio_header = self.studio or self.plan is not None
        observed = {tool + 1 for tool in depositing_tools if tool is not None}
        if self.types and project_types and self.types != project_types:
            inventory = ()
        # A padded vector is indexed by project slot, even if some positions
        # rounded to zero. A compact vector has no such positional meaning.
        positional = {
            slot
            for unit, values in self.vectors.items()
            if unit != "cm^3" and len(values) > 1 and (not studio_header or len(values) == width)
            for slot, value in enumerate(values, 1)
            if value is not None and value > 0
        }
        if xml:
            # A plate may identify the used slot but leave its type in
            # project_settings. Never substitute a different configured slot.
            names = {str(i): name for i, name in enumerate(inventory, 1) if name}
            xml = tuple(f if f.get("type") else dict(f, type=names.get(f.get("id", ""))) for f in xml)
            if studio_header:
                # Type-only XML rows do not establish use. A corroborated
                # depositing slot can still have two rounded zero quantities.
                corroborated = {str(i) for i in observed} if self.plan and set(self.plan) == observed else set()
                xml = tuple(f for f in xml if _has_filament_usage(f) or f.get("id") in corroborated)
                used = xml
            else:
                used = tuple(f for f in xml if _is_filament_used(f))
            types = tuple(str(f["type"]) for f in used if f.get("type"))
            return _PlateUsage(xml, types, len(used), positional)

        total = self.vectors.get("total_g", ())
        weights = self.vectors.get("g", ()) or total
        if studio_header:
            return self._studio_usage(inventory, width, observed, positional, weights)

        # Other slicers' per-slot arrays retain their ordinary positional
        # meaning. A scalar total alone is a plate estimate.
        if len(weights) == 1 and "g" not in self.vectors:
            weights = ()
        grams = {i: g for i, g in enumerate(weights, 1) if g is not None and g > 0}
        slots = sorted(grams) if grams else list(range(1, len(inventory) + 1))
        if len(inventory) == 1 and len(weights) > 1:
            inventory *= len(weights)
        rows = _rows(inventory, slots, grams)
        return _PlateUsage(rows, tuple(f["type"] for f in rows if f["type"]), len(grams), positional)

    def _studio_usage(
        self, inventory: tuple[str, ...], width: int, observed: set[int], positional: set[int], weights: _Amounts
    ) -> _PlateUsage:
        plan = self.plan or ()
        active = observed | positional
        if width == 1 and not active:
            active = {1}
        padded = width > 1 and len(weights) == width
        if self.plan is None:
            identified = width == 1 or active == positional
        elif padded:
            identified = active.issubset(plan)
        else:
            identified = set(plan) == active
        confirmed = (
            identified
            and not self.inconsistent
            and not self.mixed
            and all(slot <= len(inventory) and inventory[slot - 1].casefold() not in ("", "unknown") for slot in active)
        )
        if not confirmed:
            # Retain the depositing IDs, without asserting a family or pairing
            # any compact quantity with a contradictory slot declaration.
            return _PlateUsage(_rows((), sorted(observed), {}), (), len(observed), positional)

        # By-layer Studio writes the plan and its accounted subset in ID
        # order. Equal widths and independent deposition evidence are both
        # required. First use and nozzle assignment say nothing about order.
        aligned = (
            self.studio
            and self.by_layer is True
            and bool(plan)
            and set(plan) == observed
            and all(len(v) == len(plan) for v in self.vectors.values())
        )
        grams: dict[int, float | None] = {}
        if weights and aligned:
            grams = dict(zip(plan, weights, strict=True))
        elif padded:
            grams = dict(enumerate(weights, 1))

        rows = _rows(inventory, sorted(active), grams)
        return _PlateUsage(rows, tuple(f["type"] for f in rows), len(rows), positional)


def _rows(inventory: tuple[str, ...], slots: list[int], grams: Mapping[int, float | None]) -> tuple[dict[str, Any], ...]:
    return tuple(
        {
            "id": str(slot),
            "type": (inventory[slot - 1] or None) if slot <= len(inventory) else None,
            "color": None,
            "used_g": round(weight, 2) if (weight := grams.get(slot)) is not None else None,
            "used_m": None,
            "tray_info_idx": None,
        }
        for slot in slots
    )
