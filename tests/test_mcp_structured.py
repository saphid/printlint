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
    for key, prop in schema["properties"].items():
        if key in payload:
            assert _matches_schema_type(payload[key], prop["type"]), f"{tool['name']}: {key}={payload[key]!r} is not {prop['type']}"


def _call(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    resp = handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}})
    assert resp is not None and "result" in resp, resp
    return resp["result"]


@pytest.mark.parametrize(
    ("requested", "expected"),
    [("2025-06-18", "2025-06-18"), ("2024-11-05", "2024-11-05"), ("2023-01-01", "2025-06-18"), (None, "2025-06-18")],
)
def test_initialize_negotiates_protocol_version(requested: str | None, expected: str):
    params: dict[str, Any] = {} if requested is None else {"protocolVersion": requested}
    resp = handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params})
    assert resp is not None
    assert resp["result"]["protocolVersion"] == expected


def test_every_tool_declares_an_output_schema():
    assert {t["name"] for t in TOOLS} == {"printlint_check", "printlint_inspect", "printlint_render", "printlint_rules", "printlint_profiles"}
    for tool in TOOLS:
        assert tool["outputSchema"]["type"] == "object", tool["name"]
        assert tool["outputSchema"]["additionalProperties"] is True, tool["name"]
        assert tool["outputSchema"]["properties"], tool["name"]


@pytest.mark.parametrize(
    ("tool_name", "args"),
    [
        ("printlint_check", {"target": OWL}),
        ("printlint_inspect", {"target": OWL}),
        ("printlint_render", {"target": OWL}),
        ("printlint_rules", {}),
        ("printlint_profiles", {}),
    ],
)
def test_successful_calls_return_structured_content_matching_text(tool_name: str, args: dict[str, Any], tmp_path: Path):
    if tool_name == "printlint_render":
        args = {**args, "out": str(tmp_path / "owl.png")}
    result = _call(tool_name, args)
    assert result["isError"] is False
    text_payload = json.loads(result["content"][0]["text"])
    structured = result["structuredContent"]
    expected = text_payload if isinstance(text_payload, dict) else {"items": text_payload}
    assert structured == expected
    _validate_against_output_schema(structured, next(t for t in TOOLS if t["name"] == tool_name))


def test_list_payloads_are_wrapped_as_items_for_structured_content(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(mcp_server, "call_tool", lambda name, args: [{"rule": "P001"}])
    result = _call("printlint_rules")
    assert result["isError"] is False
    assert result["content"][0]["text"] == json.dumps([{"rule": "P001"}], indent=2)
    assert result["structuredContent"] == {"items": [{"rule": "P001"}]}


def test_render_returns_inline_png_image_block(tmp_path: Path):
    result = _call("printlint_render", {"target": OWL, "out": str(tmp_path / "owl.png")})
    assert result["isError"] is False
    assert result["content"][0]["type"] == "text"
    assert len(result["content"]) == 2
    image = result["content"][1]
    assert image["type"] == "image" and image["mimeType"] == "image/png"
    png = base64.b64decode(image["data"], validate=True)
    assert png.startswith(b"\x89PNG")
    assert png == Path(result["structuredContent"]["path"]).read_bytes()
    assert "data" not in result["structuredContent"]  # structuredContent carries the path, never the base64


def test_render_omits_image_over_the_size_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(mcp_server, "MAX_RENDER_IMAGE_BYTES", 16)
    result = _call("printlint_render", {"target": OWL, "out": str(tmp_path / "owl.png")})
    assert result["isError"] is False
    assert len(result["content"]) == 1 and result["content"][0]["type"] == "text"
    payload = json.loads(result["content"][0]["text"])
    assert payload["image_omitted"] == "too large"
    assert result["structuredContent"]["image_omitted"] == "too large"
    assert "data" not in result["structuredContent"]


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