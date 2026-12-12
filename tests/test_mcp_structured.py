"""Structured MCP results: protocol negotiation, structuredContent, outputSchema and the render image block."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import pytest

from printlint import mcp_server
from printlint.mcp_server import TOOLS, handle_message

FIXTURES = Path(__file__).resolve().parent / "fixtures"
OWL = str(FIXTURES / "blocky_owl")

_JSON_TYPES: dict[str, tuple[type, ...]] = {
    "object": (dict,),
    "array": (list,),
    "string": (str,),
    "boolean": (bool,),
    "number": (int, float),
    "integer": (int,),
}


def _matches_schema_type(value: Any, json_type: str) -> bool:
    if json_type == "boolean":
        return isinstance(value, bool)
    if json_type in ("integer", "number"):  # bool is a subclass of int
        return isinstance(value, _JSON_TYPES[json_type]) and not isinstance(value, bool)
    return isinstance(value, _JSON_TYPES[json_type])


def _validate_against_output_schema(payload: dict[str, Any], tool: dict[str, Any]) -> None:
    """Minimal JSON-Schema-subset check: object type plus declared property types (no jsonschema dependency)."""
    schema = tool["outputSchema"]
    assert schema["type"] == "object"
    assert schema["additionalProperties"] is True
    assert isinstance(payload, dict)
    for key in schema.get("required", []):
        assert key in payload, f"{tool['name']}: required key {key} missing"
    for key, prop in schema["properties"].items():
        if key in payload:
            types = prop["type"] if isinstance(prop["type"], list) else [prop["type"]]
            ok = any(payload[key] is None if t == "null" else _matches_schema_type(payload[key], t) for t in types)
            assert ok, f"{tool['name']}: {key}={payload[key]!r} is not {prop['type']}"


def _call(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    resp = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}})
    assert resp is not None and "result" in resp, resp
    return resp["result"]


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ("2025-06-18", "2025-06-18"),
        ("2024-11-05", "2024-11-05"),
        ("2025-03-26", "2024-11-05"),  # older than our newest: answer with the newest we have that it can speak
        ("2025-11-25", "2025-06-18"),
        ("2023-01-01", "2025-06-18"),
        (None, "2025-06-18"),
        (123, "2025-06-18"),
    ],
)
def test_initialize_negotiates_protocol_version(requested: Any, expected: str):
    params: dict[str, Any] = {} if requested is None else {"protocolVersion": requested}
    resp = handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params})
    assert resp is not None
    assert resp["result"]["protocolVersion"] == expected


def test_structured_tools_declare_output_schemas_and_render_does_not():
    assert {t["name"] for t in TOOLS} == {
        "printlint_check", "printlint_inspect", "printlint_render", "printlint_orient", "printlint_rules",
        "printlint_profiles", "printlint_feedback", "printlint_project", "printlint_handoff", "printlint_folio_return",
    }
    for tool in TOOLS:
        if tool["name"] == "printlint_render":
            assert "outputSchema" not in tool  # Codex drops image blocks when structuredContent is present
            continue
        assert tool["outputSchema"]["type"] == "object", tool["name"]
        assert tool["outputSchema"]["required"], tool["name"]
        assert tool["outputSchema"]["additionalProperties"] is True, tool["name"]
        assert tool["outputSchema"]["properties"], tool["name"]


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("printlint_check", {"target": OWL}),
        ("printlint_inspect", {"target": OWL}),
        ("printlint_rules", {}),
        ("printlint_profiles", {}),
    ],
)
def test_successful_calls_return_structured_content_matching_text(tool_name: str, args: dict[str, Any]):
    result = _call(tool_name, args)
    assert result["isError"] is False
    text_payload = json.loads(result["content"][0]["text"])
    structured = result["structuredContent"]
    assert structured == text_payload
    _validate_against_output_schema(structured, next(t for t in TOOLS if t["name"] == tool_name))


def test_non_finite_numbers_become_null_so_the_line_stays_valid_json(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(mcp_server, "call_tool", lambda name, args: {"passed": True, "score": float("nan"), "checks": {},
                                                                     "warnings": 0, "metrics": {"x": float("inf")}, "findings": []})
    resp = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "printlint_check", "arguments": {"target": "x"}}})
    line = json.dumps(resp)

    def _reject(token: str) -> None:
        raise AssertionError(f"non-JSON token {token} in MCP response")

    json.loads(line, parse_constant=_reject)
    assert resp is not None and resp["result"]["structuredContent"]["score"] is None


@pytest.mark.parametrize("params", [[1], "x", 5])
@pytest.mark.parametrize("method", ["initialize", "tools/call"])
def test_non_object_params_are_rejected_not_crashing(method: str, params: Any):
    resp = handle_message({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert resp is not None and resp["error"]["code"] == -32602


def test_render_returns_inline_png_image_block(tmp_path: Path):
    result = _call("printlint_render", {"target": OWL, "out": str(tmp_path / "owl.png")})
    assert result["isError"] is False
    assert result["content"][0]["type"] == "text"
    assert len(result["content"]) == 2
    image = result["content"][1]
    assert image["type"] == "image" and image["mimeType"] == "image/png"
    png = base64.b64decode(image["data"], validate=True)
    assert png.startswith(b"\x89PNG")
    assert png == Path(json.loads(result["content"][0]["text"])["path"]).read_bytes()
    assert "structuredContent" not in result  # keeps the image visible in clients that prefer structuredContent


def test_render_to_non_png_extension_omits_the_image(tmp_path: Path):
    result = _call("printlint_render", {"target": OWL, "out": str(tmp_path / "owl.jpg")})
    assert result["isError"] is False
    assert len(result["content"]) == 1
    assert json.loads(result["content"][0]["text"])["image_omitted"] == "not a PNG"


def test_render_omits_image_over_the_size_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(mcp_server, "MAX_RENDER_IMAGE_BYTES", 16)
    result = _call("printlint_render", {"target": OWL, "out": str(tmp_path / "owl.png")})
    assert result["isError"] is False
    assert len(result["content"]) == 1 and result["content"][0]["type"] == "text"
    payload = json.loads(result["content"][0]["text"])
    assert payload["image_omitted"] == "too large"


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [("not_a_tool", {}), ("printlint_check", {}), ("printlint_check", {"target": OWL, "brief": "/nonexistent/brief.toml"})],
)
def test_error_calls_have_no_structured_content(tool_name: str, args: dict[str, Any]):
    result = _call(tool_name, args)
    assert result["isError"] is True
    assert "structuredContent" not in result
    assert len(result["content"]) == 1
    assert "error" in json.loads(result["content"][0]["text"])

def test_render_unreadable_png_sets_image_omitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def _boom(self: Path) -> bytes:
        raise OSError("unreadable")

    monkeypatch.setattr(Path, "read_bytes", _boom)
    result = _call("printlint_render", {"target": OWL, "out": str(tmp_path / "owl.png")})
    assert result["isError"] is False and len(result["content"]) == 1
    assert json.loads(result["content"][0]["text"])["image_omitted"] == "unreadable"


def test_inspect_non_finite_mass_is_null_and_still_matches_schema(monkeypatch: pytest.MonkeyPatch):
    real = mcp_server.inspect_target

    def _nan_mass(*a: Any, **kw: Any) -> dict[str, Any]:
        out = real(*a, **kw)
        out["est_total_mass_g"] = float("nan")
        return out

    monkeypatch.setattr(mcp_server, "inspect_target", _nan_mass)
    result = _call("printlint_inspect", {"target": OWL})
    assert result["structuredContent"]["est_total_mass_g"] is None
    _validate_against_output_schema(result["structuredContent"], next(t for t in TOOLS if t["name"] == "printlint_inspect"))


@pytest.mark.parametrize("args", [{"target": 5}, {"target": OWL, "nozzle_mm": "wide"}])
def test_wrong_typed_arguments_are_tool_errors_not_crashes(args: dict[str, Any]):
    result = _call("printlint_check", args)
    assert result["isError"] is True


def test_non_string_method_is_invalid_request():
    resp = handle_message({"jsonrpc": "2.0", "id": 1, "method": 5})
    assert resp is not None and resp["error"]["code"] == -32600
