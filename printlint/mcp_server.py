"""Zero-dependency Model Context Protocol (MCP) stdio server for printlint.

Exposes printlint_check, printlint_inspect, printlint_render, printlint_orient, printlint_rules,
printlint_profiles and printlint_feedback (returns a pre-filled issue link; opens and posts nothing) over standard newline-delimited JSON-RPC 2.0 stdio transport.
Successful results of check/inspect/orient/rules/profiles/feedback carry the JSON payload as
`structuredContent` next to the text block (non-finite numbers become null).
`printlint_render` returns the written PNG as an inline image block instead and has no
outputSchema/structuredContent, because some clients (e.g. Codex) drop content blocks
whenever structuredContent is present.
Start with: `printlint mcp`
"""

from __future__ import annotations

import base64
import json
import re
import shlex
import sys
from pathlib import Path
from typing import Any, TextIO

from . import feedback
from ._version import __version__
from .check import check, inspect_target
from .geometry import face_cap
from .orient import orient
from .probes import PROBES
from .profiles import MATERIAL_PROFILES, PRINTER_PROFILES, parse_bed_spec
from .render import load_report_findings, render_with_markers
from .rules import TIER_LABELS, describe_detailed
from .spec import SpecError, load_brief

PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2024-11-05")
MAX_RENDER_IMAGE_BYTES = 4 * 1024 * 1024  # raw PNG bytes (base64 adds ~33%)
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
SERVER_INFO = {"name": "printlint", "version": __version__}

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
                "plate": {"type": "integer", "minimum": 1, "description": "Only this plate of a multi-plate .gcode.3mf (plate_N)"},
                "max_faces": {"type": "integer", "minimum": 1, "description": "Raise the 500000 face safety cap for trusted high-poly files"},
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
                "plate": {"type": "integer", "minimum": 1, "description": "Only this plate of a multi-plate .gcode.3mf (plate_N)"},
                "max_faces": {"type": "integer", "minimum": 1, "description": "Raise the 500000 face safety cap for trusted high-poly files"},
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
                "from_check": {"type": "boolean", "default": False, "description": "Run check first and mark every failing finding's location"},
                "annotate": {"type": "string", "description": "Path to a saved `check --json` report whose failing locations to mark"},
                "printer": {"type": "string", "description": "Printer profile for from_check"},
                "material": {"type": "string", "description": "Material profile for from_check"},
                "profile": {"type": "string", "description": "Custom TOML profile for from_check"},
                "advisory": {"type": "boolean", "default": False, "description": "from_check in advisory mode"},
                "supports": {"type": "boolean", "default": False, "description": "from_check with intentional supports"},
                "plate": {"type": "integer", "minimum": 1, "description": "Only this plate of a multi-plate .gcode.3mf (plate_N)"},
                "max_faces": {"type": "integer", "minimum": 1, "description": "Raise the 500000 face safety cap for trusted high-poly files"},
            },
            "required": ["target"],
        },
    },
    {
        "name": "printlint_orient",
        "description": (
            "Rank print orientations for a mesh/STEP file and optionally write it re-oriented onto the bed. "
            "Each suggestion carries a ready-to-apply 4x4 transform, rotation matrix, quaternion and Euler angles."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "Path to .stl/.3mf/.obj (or .step/.stp with printlint[cad])"},
                "out": {"type": "string", "description": "Write the re-oriented mesh here (.stl/.obj/.ply/.3mf); omit to only report"},
                "index": {"type": "integer", "minimum": 0, "default": 0, "description": "Ranked suggestion to apply (0 = best)"},
                "printer": {"type": "string"},
                "material": {"type": "string"},
                "profile": {"type": "string"},
                "max_faces": {"type": "integer", "minimum": 1, "description": "Raise the 500000 face safety cap for trusted high-poly files"},
            },
            "required": ["target"],
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "source": {"type": "string", "description": "Input file name"},
                "out": {"type": ["string", "null"], "description": "Absolute path of the written mesh, or null"},
                "index": {"type": "integer", "description": "Applied suggestion rank"},
                "chosen": {"type": "object", "description": "Applied orientation with transform, rotation_matrix, quaternion_wxyz, euler_xyz_deg, translation_mm"},
                "suggestions": {"type": "array", "description": "All ranked orientation suggestions"},
            },
            "required": ["source", "out", "index", "chosen", "suggestions"],
            "additionalProperties": True,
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
        "name": "printlint_feedback",
        "description": (
            "Build a pre-filled GitHub issue link so the user can report confusing output, a wrong result, an install "
            "problem or an idea. Returns the URL only: it opens nothing and posts nothing. Give the link to the user; "
            "they review and submit it on GitHub. Paths are cut to file names and user/computer names are removed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["confusing", "wrong", "install", "idea"], "default": "confusing"},
                "message": {"type": "string", "description": "One line, in the user's words, on what happened"},
                "command": {"type": "string", "description": "The printlint command that was run, if any"},
                "output": {"type": "string", "description": "The text report (or error) printlint gave, if any"},
            },
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Pre-filled github.com issue URL for the matching issue form"},
                "kind": {"type": "string"},
                "title": {"type": "string"},
                "fields": {"type": "object", "description": "Form field id -> pre-filled (scrubbed) text"},
                "trimmed_lines": {"type": "integer", "description": "Output lines cut to fit the URL; ask the user to paste the rest"},
                "privacy": {"type": "string", "description": "What was removed and what the user should know before submitting"},
            },
            "required": ["url", "kind", "title", "fields", "trimmed_lines", "privacy"],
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


def _opt_int(args: dict[str, Any], key: str) -> int | None:
    val = args.get(key)
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"{key} must be an integer, got {val!r}")
    return val


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Execute one printlint MCP tool and return a JSON-serializable payload."""
    with face_cap(_opt_int(args, "max_faces")):
        return _call_tool(name, args)


def _call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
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
    if name == "printlint_feedback":
        return _feedback(args)
    if name == "printlint_render":
        findings: list[Any] | None = None
        if args.get("annotate") and args.get("from_check"):
            raise ValueError("use either annotate or from_check, not both")
        if args.get("annotate"):
            findings = load_report_findings(str(args["annotate"]))
        elif args.get("from_check"):
            findings = check(
                args["target"],
                printer=args.get("printer"),
                material=args.get("material"),
                profile_file=args.get("profile"),
                mode="advisory" if args.get("advisory") else None,
                supports=bool(args.get("supports", False)),
                plate=_opt_int(args, "plate"),
            ).findings
        out, drawn = render_with_markers(
            args["target"],
            args.get("out", "preview.png"),
            blind=bool(args.get("blind", False)),
            explode=bool(args.get("explode", False)),
            plate=_opt_int(args, "plate"),
            findings=findings,
        )
        payload: dict[str, Any] = {"path": str(Path(out).resolve())}
        if findings is not None:
            payload["markers"] = drawn
        return payload
    if name == "printlint_orient":
        idx = _opt_int(args, "index")
        return orient(
            args["target"],
            args.get("out"),
            index=0 if idx is None else idx,
            printer=args.get("printer"),
            material=args.get("material"),
            profile_file=args.get("profile"),
        )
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
            plate=_opt_int(args, "plate"),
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
            plate=_opt_int(args, "plate"),
        )
        data = rep.to_dict()
        if args.get("strict"):
            data["passed"] = rep.passed_strict
        return data
    raise ValueError(f"unknown tool: {name}")


def _unquote(tok: str) -> str:
    return tok[1:-1] if len(tok) > 1 and tok[0] == tok[-1] and tok[0] in "'\"" else tok


def _feedback(args: dict[str, Any]) -> dict[str, Any]:
    kind = args.get("kind") or "confusing"
    if kind not in feedback.KINDS:
        raise ValueError(f"kind must be one of {', '.join(feedback.KINDS)}, got {kind!r}")
    texts = {}
    for key in ("message", "command", "output"):
        val = args.get(key)
        if val is not None and not isinstance(val, str):
            raise ValueError(f"{key} must be a string")
        texts[key] = val or ""
    # Paths in the command are known exactly (quotes and spaces included), so cut them in the output and message too.
    # Windows paths use ``\`` as a separator, which POSIX shlex would read as an escape (``C:\a\b.stl`` -> ``C:ab.stl``).
    # For those, the path rule first cuts absolute paths (unquoted ones may hold spaces), then a Windows-style split cuts
    # relative ones (``.\Acme\x.stl``). ``Acme\ Secret/x.stl`` (an escaped space) stays POSIX.
    raw = texts["command"]
    known: list[str] = []
    try:
        if re.search(r"\\[\w.]", raw):
            quoted_abs = [_unquote(t) for t in shlex.split(raw, posix=False) if _unquote(t) != t]
            argv = [_unquote(t) for t in shlex.split(feedback.scrub_text(raw, quoted_abs), posix=False)]
            known = quoted_abs + [a.split("=", 1)[-1] if a.startswith("--") else a for a in argv]
        else:
            argv = shlex.split(raw, posix=True)
            known = [a.split("=", 1)[-1] if a.startswith("--") else a for a in argv]
    except ValueError:  # unbalanced quotes: fall back to the free-text scrubber
        argv, known = [], []
    command = feedback.scrub_command(argv) if argv else feedback.scrub_text(" ".join(raw.split()))
    output = feedback.scrub_text(feedback.strip_hint(texts["output"]), known)
    link = feedback.build_link(kind, feedback.scrub_text(texts["message"], known), command, output)
    return {
        "url": link.url,
        "kind": link.kind,
        "title": link.title,
        "fields": link.fields,
        "trimmed_lines": link.trimmed_lines,
        "privacy": feedback.PRIVACY_NOTE,
    }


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
        except Exception as e:  # a tool bug must fail this call, never the stdio server
            detail = f"internal error: {type(e).__name__}: {e}"
            return ok({"content": [{"type": "text", "text": json.dumps({"error": detail})}], "isError": True})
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


def _utf8_stdio() -> tuple[TextIO, TextIO]:
    """The process's stdin/stdout as UTF-8 with LF line endings, as the MCP stdio transport requires.

    On Windows, Python otherwise decodes piped stdin with the ANSI code page (e.g. cp1252, so a UTF-8 path such as
    ``José/part.stl`` arrives garbled) and text-mode stdout writes CRLF line endings.
    """
    for stream, kwargs in ((sys.stdin, {"encoding": "utf-8"}), (sys.stdout, {"encoding": "utf-8", "newline": "\n"})):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(**kwargs)
    return sys.stdin, sys.stdout


def serve_stdio(stdin: TextIO | None = None, stdout: TextIO | None = None) -> int:
    """Run the MCP JSON-RPC 2.0 server loop over stdio until EOF (UTF-8, one JSON message per LF-terminated line)."""
    if stdin is None or stdout is None:
        real_in, real_out = _utf8_stdio()
        stdin = real_in if stdin is None else stdin
        stdout = real_out if stdout is None else stdout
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
