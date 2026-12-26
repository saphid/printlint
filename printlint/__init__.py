from typing import TYPE_CHECKING

from ._version import __version__
from .check import Report, check, inspect_target
from .profiles import PrintProfile, resolve_profile
from .spec import Brief, load_brief, load_submission

if TYPE_CHECKING:
    from .gcode import GcodeAnalysis, check_gcode, parse_gcode
    from .geometry import face_cap


def __getattr__(name: str) -> object:
    if name in {"GcodeAnalysis", "check_gcode", "parse_gcode"}:
        from . import gcode

        return getattr(gcode, name)
    if name == "face_cap":
        from .geometry import face_cap

        return face_cap
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "__version__",
    "Brief",
    "GcodeAnalysis",
    "PrintProfile",
    "Report",
    "check",
    "check_gcode",
    "face_cap",
    "inspect_target",
    "load_brief",
    "load_submission",
    "parse_gcode",
    "resolve_profile",
]


def __dir__() -> list[str]:
    return sorted(set(globals()).union(__all__))
