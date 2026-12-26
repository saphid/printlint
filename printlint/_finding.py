"""Shared result of a mesh or G-code check."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class Finding:
    rule: str
    ok: bool
    message: str
    part: str | None = None
    value: float | None = None
    limit: float | None = None
    severity: str = "error"  # "error" | "warning"
    tier: int = 1
    location: tuple[float, float, float] | None = None
    hint: dict[str, Any] | None = field(default=None, hash=False, compare=False)
    # Plain-language text for people: what is wrong and where (``plain``), and what to do about it (``fix``).
    plain: str | None = field(default=None, hash=False, compare=False)
    fix: str | None = field(default=None, hash=False, compare=False)
