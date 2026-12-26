"""Project preset and JSON fields shared by the command line, MCP and project files."""

from typing import Any

MACHINE = "Original Prusa MK4 0.4 nozzle"
PROCESS = "0.20mm QUALITY @MK4 0.4"
FILAMENT = "Prusament PLA @PG"
PRESET = "mk4-quality-pla"
DESCRIPTION = f"{MACHINE} (non-IS) / {PROCESS} / {FILAMENT}"


def unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return fields
