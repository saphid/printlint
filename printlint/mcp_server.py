"""Zero-dependency Model Context Protocol (MCP) stdio server for printlint.

Exposes printlint_check, printlint_inspect, printlint_render, printlint_rules, and
printlint_profiles over standard newline-delimited JSON-RPC 2.0 stdio transport.
Successful results of check/inspect/rules/profiles carry the JSON payload as
`structuredContent` next to the text block (non-finite numbers become null).
`printlint_render` returns the written PNG as an inline image block instead and has no
outputSchema/structuredContent, because some clients (e.g. Codex) drop content blocks
whenever structuredContent is present.
Start with: `printlint mcp`
"""

from __future__ import annotations

import base64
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

PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2024-11-05")
MAX_RENDER_IMAGE_BYTES = 4 * 1024 * 1024  # raw PNG bytes (base64 adds ~33%)
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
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
        "outputSchema": {
            "type": "object",
            "properties": {
                "passed": {"type": "boolean", "description": "True when no error-level check failed (strict result when strict=true)"},
                "score": {"type": "number", "description": "0-10 score (10 x fraction of checks passed); progress only, not a gate"},
                "checks": {"type": "object", "description": "Rule id -> pass/fail boolean map"},
                "warnings": {"type": "integer", "description": "Count of failing warning-severity findings"},
                "metrics": {"type": "object", "description": "Resolved profile, mode and geometry/G-code metrics"},
                "findings": {"type": "array", "description": "Every check result with ok, severity, tier, message and optional hint"},
            },
            "required": ["passed", "score", "checks", "warnings", "metrics", "findings"],
            "additionalProperties": True,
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
        "outputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "description": "Target kind: 'mesh' or 'gcode'"},
                "profile": {"type": "object", "description": "Resolved printer/material profile"},
                "parts": {"type": "array", "description": "Per-body measurements: extents_mm, volume_mm3, bed contact, suggested_orientations"},
                "objects": {"type": "array", "description": "Named scene objects found in the target (e.g. 3MF object names)"},
                "est_total_mass_g": {"type": ["number", "null"], "description": "Estimated total mass in grams (null if not finite)"},
                "gcode": {"type": "object", "description": "G-code stats for kind='gcode' targets"},
            },
            "required": ["kind", "profile"],
            "additionalProperties": True,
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
        "outputSchema": {
            "type": "object",
            "properties": {
                "rules": {"type": "array", "description": "Every enforced rule with id, severity, tier, scope and description"},
                "probes": {"type": "array", "description": "Typed dimensional probes with id, tier and description"},
            },
            "required": ["rules", "probes"],
            "additionalProperties": True,
        },
    },
    {
        "name": "printlint_profiles",
        "description": "List built-in printer and material profiles.",
        "inputSchema": {"type": "object", "properties": {}},
        "outputSchema": {
            "type": "object",
            "properties": {
                "printers": {"type": "object", "description": "Printer profile name -> bed size, nozzle, cooling and exclusion-zone settings"},
                "materials": {"type": "object", "description": "Material profile name -> density, infill, temperature and limit settings"},
            },
            "required": ["printers", "materials"],
            "additionalProperties": True,
        },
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


def _render_image_block(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Return the rendered PNG as an MCP image block, or mark the payload when it exceeds the inline cap."""
    path = payload.get("path")
    if not isinstance(path, str):
        return None
    try:
        if Path(path).stat().st_size > MAX_RENDER_IMAGE_BYTES:
            payload["image_omitted"] = "too large"
            return None
        data = Path(path).read_bytes()
    except OSError:
        payload["image_omitted"] = "unreadable"
        return None
    if not data.startswith(_PNG_MAGIC):  # Pillow picks the format from `out`'s extension
        payload["image_omitted"] = "not a PNG"
        return None
    return {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": "image/png"}


def handle_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 MCP message. Returns response dict or None for notifications."""
    method = msg.get("method")
    req_id = msg.get("id")
    if method is None:
        return None
    if not isinstance(method, str):
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "invalid request: method must be a string"}}
    if method.startswith("notifications/"):
        return None

    def ok(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        params = msg.get("params") or {}
        if not isinstance(params, dict):
            return err(-32602, "invalid initialize params")
        requested = params.get("protocolVersion")
        # Answer with the newest version we support that is not newer than the client's (e.g. 2025-03-26 -> 2024-11-05);
        # otherwise our latest. Echoing a newer default to an older client makes strict SDKs refuse to connect.
        version = PROTOCOL_VERSION
        if isinstance(requested, str):
            version = max((v for v in SUPPORTED_PROTOCOL_VERSIONS if v <= requested), default=PROTOCOL_VERSION)
        return ok(
            {
                "protocolVersion": version,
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
        if not isinstance(params, dict):
            return err(-32602, "invalid tools/call params")
        tool_name = params.get("name")
        tool_args = params.get("arguments") or {}
        if not isinstance(tool_name, str) or not isinstance(tool_args, dict):
            return err(-32602, "invalid tools/call params")
        try:
            payload = call_tool(tool_name, tool_args)
        except (SpecError, ValueError, KeyError, OSError, TypeError) as e:
            return ok({"content": [{"type": "text", "text": json.dumps({"error": str(e)})}], "isError": True})
        # Normalise to strict JSON: tuples -> lists, NaN/Infinity -> null (bare tokens would break the JSON-RPC line).
        payload = json.loads(json.dumps(payload), parse_constant=lambda _c: None)
        if tool_name == "printlint_render":
            image_block = _render_image_block(payload) if isinstance(payload, dict) else None
            content: list[dict[str, Any]] = [{"type": "text", "text": json.dumps(payload, indent=2)}]
            if image_block is not None:
                content.append(image_block)
            return ok({"content": content, "isError": False})
        result: dict[str, Any] = {"content": [{"type": "text", "text": json.dumps(payload, indent=2)}], "isError": False}
        if isinstance(payload, dict):
            result["structuredContent"] = payload
        return ok(result)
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
