"""Zero-dependency Model Context Protocol (MCP) stdio server for printlint.

Exposes printlint_check, printlint_inspect, printlint_render, printlint_rules, and
printlint_profiles over standard newline-delimited JSON-RPC 2.0 stdio transport.
Start with: `printlint mcp`
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

from .check import check, inspect_target
from .probes import PROBES
from .profiles import MATERIAL_PROFILES, PRINTER_PROFILES, parse_bed_spec
from .render import render
from .rules import TIER_LABELS, describe_detailed
from .spec import SpecError, load_brief

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "printlint", "version": "0.5.1"}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "printlint_check",
        "description": (
            "Lint a 3D-printable mesh (.stl/.3mf/.obj, or optional .step/.stp via printlint[cad]), "
            "CAD submission directory, or sliced G-code (.gcode/.gcode.3mf). Omit 'brief' for zero-brief universal printability mode."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Path to mesh/STEP file, submission directory, or .gcode/.gcode.3mf"},
                "brief": {"type": "string", "description": "Optional path to typed brief.toml"},
                "rebuild": {"type": "boolean", "default": False, "description": "Re-run CAD source and compare (M002)"},
                "printer": {"type": "string", "description": "Printer profile override (e.g. p2s, p1s, a1mini, mk4)"},
                "material": {"type": "string", "description": "Material profile override (e.g. pla, pla_silk, petg, asa, tpu)"},
                "nozzle_mm": {"type": "number", "description": "Nozzle diameter in mm (default 0.4)"},
                "layer_height_mm": {"type": "number", "description": "Layer height in mm (default 0.2)"},
                "bed": {"type": "string", "description": "Custom bed WxDxH in mm (e.g. 220x220x250)"},
                "profile": {"type": "string", "description": "Optional custom TOML profile path"},
                "slicer": {"type": "string", "enum": ["off", "auto", "prusa", "orca", "bambu"], "default": "off"},
                "supports": {"type": "boolean", "default": False, "description": "Downgrade overhang/island errors to warnings"},
                "mode": {
                    "type": "string",
                    "enum": ["cad", "advisory"],
                    "description": "Check mode: 'cad' (strict default) or 'advisory' (downgrade P005/P006/P007 to warnings)",
                },
                "advisory": {"type": "boolean", "default": False, "description": "Shorthand for mode='advisory'"},
                "multicolor": {"type": "boolean", "description": "Allow intentional AMS/multicolor filament changes (G006); auto-detected when omitted"},
                "strict": {"type": "boolean", "default": False, "description": "Treat warnings as failures"},
            },
            "required": ["target"],
        },
    },
    {
        "name": "printlint_inspect",
        "description": "Measure exact extents, volume, mass, bed contact, overhangs, floating islands, manifold status, or G-code stats.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Path to mesh/STEP file, submission directory, or .gcode/.gcode.3mf"},
                "printer": {"type": "string"},
                "material": {"type": "string"},
                "nozzle_mm": {"type": "number"},
                "layer_height_mm": {"type": "number"},
                "bed": {"type": "string"},
                "profile": {"type": "string"},
            },
            "required": ["target"],
        },
    },
    {
        "name": "printlint_render",
        "description": "Render an 8-view Z-buffered PNG contact sheet (plate, cutaways, assembled & exploded) or 4-view G-code toolpath.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Path to mesh/STEP file, submission directory, or .gcode/.gcode.3mf"},
                "out": {"type": "string", "default": "preview.png", "description": "Output PNG file path"},
                "blind": {"type": "boolean", "default": False},
                "explode": {"type": "boolean", "default": False},
            },
            "required": ["target"],
        },
    },
    {
        "name": "printlint_rules",
        "description": "List every enforced printlint rule, probe, and epistemic tier (T1:math, T2:slice, T3:empirical).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "printlint_profiles",
        "description": "List built-in printer and material profiles.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Execute one printlint MCP tool and return a JSON-serializable payload."""
    if name == "printlint_rules":
        return {
            "rules": describe_detailed(),
            "probes": [
                {"id": pn, "tier": 1, "tier_label": TIER_LABELS[1], "description": (fn.__doc__ or "").strip()}
                for pn, fn in PROBES.items()
            ],
        }
    if name == "printlint_profiles":
        return {
            "printers": {
                k: {
                    "bed_mm": list(v.bed_mm),
                    "enclosed": v.enclosed,
                    "active_chamber_cooling": v.active_chamber_cooling,
                    "nozzle_mm": v.nozzle_mm,
                    "exclusion_zones_mm": [list(z) for z in v.exclusion_zones_mm],
                    "aux_fan_zones_mm": [list(z) for z in v.aux_fan_zones_mm],
                }
                for k, v in PRINTER_PROFILES.items()
            },
            "materials": {
                k: {
                    "density_g_cm3": v.density_g_cm3,
                    "default_infill": v.default_infill,
                    "max_overhang_deg": v.max_overhang_deg,
                    "max_bridge_mm": v.max_bridge_mm,
                    "min_clearance_mm": v.min_clearance_mm,
                    "softening_c": v.softening_c,
                }
                for k, v in MATERIAL_PROFILES.items()
            },
        }
    if name == "printlint_render":
        out = render(
            args["target"],
            args.get("out", "preview.png"),
            blind=bool(args.get("blind", False)),
            explode=bool(args.get("explode", False)),
        )
        return {"path": str(Path(out).resolve())}
    if name == "printlint_inspect":
        bed_tuple = parse_bed_spec(args["bed"]) if args.get("bed") else None
        return inspect_target(
            args["target"],
            printer=args.get("printer"),
            material=args.get("material"),
            nozzle_mm=args.get("nozzle_mm"),
            layer_height_mm=args.get("layer_height_mm"),
            bed_mm=bed_tuple,
            profile_file=args.get("profile"),
        )
    if name == "printlint_check":
        bed_tuple = parse_bed_spec(args["bed"]) if args.get("bed") else None
        brief = load_brief(args["brief"]) if args.get("brief") else None
        req_mode = args.get("mode")
        if args.get("advisory"):
            if req_mode is not None and str(req_mode).lower() == "cad":
                raise ValueError("cannot combine advisory=True with mode='cad'")
            req_mode = "advisory"
        rep = check(
            args["target"],
            brief,
            do_rebuild=bool(args.get("rebuild", False)),
            printer=args.get("printer"),
            material=args.get("material"),
            nozzle_mm=args.get("nozzle_mm"),
            layer_height_mm=args.get("layer_height_mm"),
            bed_mm=bed_tuple,
            slicer=str(args.get("slicer", "off")),
            profile_file=args.get("profile"),
            supports=bool(args.get("supports", False)),
            mode=str(req_mode) if req_mode is not None else None,
            multicolor=args.get("multicolor"),
        )
        data = rep.to_dict()
        if args.get("strict"):
            data["passed"] = rep.passed_strict
        return data
    raise ValueError(f"unknown tool: {name}")


def handle_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 MCP message. Returns response dict or None for notifications."""
    method = msg.get("method")
    req_id = msg.get("id")
    if method is None:
        return None
    if method.startswith("notifications/"):
        return None

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        return ok(
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            }
        )
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        params = msg.get("params") or {}
        tool_name = params.get("name")
        tool_args = params.get("arguments") or {}
        if not isinstance(tool_name, str) or not isinstance(tool_args, dict):
            return err(-32602, "invalid tools/call params")
        try:
            payload = call_tool(tool_name, tool_args)
            return ok({"content": [{"type": "text", "text": json.dumps(payload, indent=2)}], "isError": False})
        except (SpecError, ValueError, KeyError, OSError) as e:
            return ok({"content": [{"type": "text", "text": json.dumps({"error": str(e)})}], "isError": True})
    return err(-32601, f"method not found: {method}")


def serve_stdio(stdin: TextIO = sys.stdin, stdout: TextIO = sys.stdout) -> int:
    """Run the MCP JSON-RPC 2.0 server loop over stdio until EOF."""
    for raw in stdin:
        line = raw.strip()
        if not line:
            continue
        resp: dict[str, Any] | None
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as e:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"parse error: {e}"}}
        else:
            if not isinstance(msg, dict):
                resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
            else:
                resp = handle_message(msg)
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()
    return 0
