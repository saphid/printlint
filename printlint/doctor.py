"""Offline installation check. Also runnable as a file against an older or broken installation."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
from dataclasses import asdict, dataclass, field
from importlib import import_module, metadata, util
from pathlib import Path
from textwrap import fill

_EDITOR_LABELS = {
    "ready": "ready (python -m printlint.editor)",
    "needs_tk": "needs Tk",
    "needs_display": "needs a local display",
    "unverified": "could not verify Tk",
    "not_included": "not included",
}


@dataclass
class Installation:
    python: str = ".".join(map(str, sys.version_info[:3]))
    version: str | None = None
    distribution_version: str | None = None
    mcp_version: str | None = None
    commands: list[str] = field(default_factory=list)
    tools: list[str] = field(default_factory=list)
    rules: list[str] = field(default_factory=list)
    modules: list[str] = field(default_factory=list)
    tk: bool = False
    display: str = "not_checked"
    editor: str = "not_included"
    cad_detected: bool = False
    slicers: list[str] = field(default_factory=list)
    advice: dict[str, str] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)


def _version(value: str | None) -> str | None:
    """Allow only printlint's release and development formats, never local build labels or paths."""
    return value if value and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:\.dev[0-9]+)?", value) else None


def _display() -> str:
    """Only try a local desktop. Isolate native Tk failures and skip Tk startup profiles with -I."""
    keys = ("HOME", "PATH", "SYSTEMROOT", "TEMP", "TMPDIR", "XAUTHORITY", "TCL_LIBRARY", "TK_LIBRARY")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    if sys.platform not in ("win32", "darwin"):
        display = os.environ.get("DISPLAY")
        if not display:
            return "unavailable"
        if not re.fullmatch(r"(?:unix/?)?:[0-9]+(?:\.[0-9]+)?", display):
            return "remote_skipped"
        env["DISPLAY"] = "unix/:" + display.split(":")[1]
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", "import tkinter; root = tkinter.Tk(); root.withdraw(); root.destroy()"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "probe_failed"
    if result.returncode < 0:
        return "probe_failed"
    return "available" if result.returncode == 0 else "unavailable"


def _optional(info: Installation) -> None:
    from printlint.geometry.io_step import _cad_extra_importable
    from printlint.slicer import SLICER_CANDIDATES, find_slicer

    # Discovery only. Never import build123d/OCCT in this process or run a slicer.
    info.cad_detected = _cad_extra_importable() and util.find_spec("OCP") is not None
    if not info.cad_detected:
        extra = '".[cad]" in the source folder' if "project" in info.commands else '"printlint[cad]"'
        info.advice["cad"] = f"For STEP files run python -m pip install {extra}."
    for name in SLICER_CANDIDATES:
        found = find_slicer(name)
        if found and os.access(found[1], os.X_OK):
            info.slicers.append(name)
    if not info.slicers:
        info.advice["slicer"] = "For filament estimates put PrusaSlicer, OrcaSlicer or Bambu Studio on PATH."
    try:
        import_module("tkinter")
    except (ImportError, OSError):
        if "editor" in info.modules:
            info.editor = "needs_tk"
            info.advice["tk"] = "Install Tk for this Python (often python3-tk). CLI and MCP work without Tk."
    else:
        info.tk = True
        info.display = _display()
        if "editor" in info.modules:
            if info.display == "available":
                import_module("printlint.editor.app")
                info.editor = "ready"
            elif info.display == "probe_failed":
                info.editor = "unverified"
                info.advice["display"] = "The Tk check did not finish. Retry or run python -m tkinter on a local desktop."
            else:
                info.editor = "needs_display"
                info.advice["display"] = "Use a local graphical desktop for the editor. CLI and MCP work without a display."


def _inventory(info: Installation) -> None:
    # Delay all package imports so the standalone file can diagnose a missing installation.
    import printlint
    from printlint.cli import build_parser
    from printlint.mcp_server import SERVER_INFO, TOOLS
    from printlint.rules import RULE_CATALOG

    info.version = _version(printlint.__version__)
    info.mcp_version = _version(SERVER_INFO["version"])
    parser = build_parser()
    info.commands = sorted(name for a in parser._actions if isinstance(a, argparse._SubParsersAction) for name in a.choices)
    info.tools = sorted(t["name"] for t in TOOLS)
    info.rules = sorted(RULE_CATALOG)
    for name in ("assembly", "design", "editor", "fit_sample", "slice"):
        if util.find_spec(f"printlint.{name}") and callable(import_module(f"printlint.{name}.__main__").main):
            info.modules.append(name)

    paired = {f"printlint_{cmd.replace('-', '_')}" for cmd in info.commands if cmd != "mcp"}
    missing = paired - set(info.tools)
    if missing:
        info.errors["missing_tools"] = f"Missing MCP tools ({', '.join(sorted(missing))}). Reinstall and check tools/list."
    if "project" not in info.commands:
        info.advice["projects"] = (
            "For the editor, project, handoff and folio-return install the source build in a separate environment. "
            "Use its printlint mcp command and check tools/list. You can still check exported files."
        )
    elif info.version == "0.7.0":
        info.advice["legacy_source"] = "This older source build shares the public version number. Install a current source build."

    launcher = shutil.which("printlint")
    try:
        matches = launcher and Path(launcher).samefile(Path(sysconfig.get_path("scripts")) / Path(launcher).name)
    except OSError:
        matches = False
    if not matches:
        info.advice["launcher"] = "The shell command is missing or from another environment. Use python -m printlint."
    _optional(info)


def diagnose() -> Installation:
    info = Installation()
    try:
        info.distribution_version = _version(metadata.version("printlint"))
    except (metadata.PackageNotFoundError, KeyError, OSError, ValueError):
        pass
    try:
        _inventory(info)
    except ModuleNotFoundError as exc:
        if exc.name == "printlint":
            info.errors["not_installed"] = "Activate the intended environment or run python -m pip install . from the source folder."
        else:
            info.errors["missing_dependency"] = "A required module is missing. Run python -m pip check and reinstall printlint."
        return info
    except Exception:
        # Dependency and OS exceptions can contain paths, display addresses and other private data.
        info.errors["import_failed"] = "Cannot load printlint. Run python -m pip check or reinstall in a fresh environment."
        return info
    if not info.distribution_version:
        info.errors["metadata"] = "Missing or invalid installation metadata. Run python -m pip install . from the source folder."
    elif info.version != info.distribution_version or info.version != info.mcp_version:
        info.errors["version_mismatch"] = "Versions disagree. Run outside the source folder and reinstall in the intended environment."
    return info


def _show(info: Installation) -> None:
    if info.commands:
        print(
            f"printlint {info.version or 'unknown'} (installed metadata {info.distribution_version or 'unknown'}, MCP {info.mcp_version or 'unknown'})"
        )
        print(f"Python {info.python} | {len(info.rules)} rules")
        for label, names in (("CLI commands", info.commands), ("MCP tools", info.tools)):
            heading = f"{label} ({len(names)})"
            print(fill(", ".join(names), width=90, initial_indent=f"{heading:<18}", subsequent_indent=" " * 18))
        print("Python modules   ", ", ".join(info.modules) or "none")
        print("Tk               ", "installed" if info.tk else "missing", "| display", info.display.replace("_", " "))
        print("Fitted-box editor", _EDITOR_LABELS[info.editor])
        print("STEP packages    ", "detected" if info.cad_detected else "missing")
        print("Estimate slicers ", ", ".join(info.slicers) or "none detected", "(no slicer run)")
    elif info.distribution_version:
        print(f"Installed printlint {info.distribution_version} | Python {info.python}")
    for key, hint in info.advice.items():
        print(f"Tip [{key}] {hint}")
    for key, message in info.errors.items():
        print(f"Error [{key}] {message}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m printlint.doctor", description="Check this Python's printlint installation offline.")
    parser.add_argument("--json", action="store_true", help="show the same check as JSON, including rule IDs")
    args = parser.parse_args(argv)
    info = diagnose()
    if args.json:
        print(json.dumps(asdict(info), indent=2))
    else:
        _show(info)
    return int(bool(info.errors))


if __name__ == "__main__":
    sys.exit(main())
