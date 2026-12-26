"""Behaviour that differs by OS: console encodings, the MCP stdio wire format and the STEP memory limit.

The encoding tests force ``PYTHONIOENCODING=cp1252`` so the Windows default for redirected stdio is reproduced on
every OS, not only on Windows runners.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import trimesh

import printlint.geometry.io_step as io_step

REPO_ROOT = Path(__file__).resolve().parents[1]


def _cp1252_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "cp1252"
    env.pop("PYTHONUTF8", None)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def test_cli_output_survives_a_cp1252_console():
    """Finding text with characters outside cp1252 (e.g. ``R≈12 mm``) must not raise UnicodeEncodeError."""
    code = "from printlint.cli import _tolerate_narrow_console as t; t(); print('R\\u2248 12 mm \\u2014 ok')"
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, env=_cp1252_env(), timeout=120)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert proc.stdout.strip() == "R? 12 mm — ok".encode("cp1252")


def test_mcp_stdio_is_utf8_with_lf_line_endings_under_a_cp1252_locale(tmp_path):
    """MCP stdio is UTF-8 and ``\\n``-delimited whatever the locale: non-ASCII paths arrive intact, no CRLF."""
    model_dir = tmp_path / "José ≈ models"
    model_dir.mkdir()
    stl = model_dir / "box.stl"
    trimesh.creation.box(extents=[20, 20, 5]).apply_translation([0, 0, 2.5]).export(stl)

    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "printlint_inspect", "arguments": {"target": str(stl)}}},
    ]
    wire_in = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in reqs).encode("utf-8")
    code = "import sys; from printlint.mcp_server import serve_stdio; sys.exit(serve_stdio())"
    proc = subprocess.run([sys.executable, "-c", code], input=wire_in, capture_output=True, env=_cp1252_env(), timeout=300)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert b"\r\n" not in proc.stdout
    resps = {r["id"]: r for r in map(json.loads, proc.stdout.decode("utf-8").splitlines())}
    assert resps[2]["result"]["isError"] is False, resps[2]


@pytest.mark.parametrize("encoding_env", [{"PYTHONUTF8": "1"}, {"PYTHONIOENCODING": "cp1252"}])
def test_mcp_stdio_survives_a_non_utf8_byte_from_the_client(encoding_env):
    """One invalid UTF-8 byte must not end the server: that request is answered and the next one still is."""
    wire_in = (
        b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"x":"\xe9"}}\n'
        b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
    )
    env = _cp1252_env()
    env.pop("PYTHONIOENCODING")
    env.update(encoding_env)
    code = "import sys; from printlint.mcp_server import serve_stdio; sys.exit(serve_stdio())"
    proc = subprocess.run([sys.executable, "-c", code], input=wire_in, capture_output=True, env=env, timeout=120)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert [r["id"] for r in map(json.loads, proc.stdout.decode("utf-8").splitlines())] == [1, 2]


def test_step_memory_limit_is_skipped_cleanly_where_rlimit_as_is_unavailable(tmp_path, monkeypatch):
    """Outside Linux the worker gets ``max_memory=0`` (no ``import resource``); the time limit still applies."""
    step = tmp_path / "x.step"
    step.write_bytes(b"ISO-10303-21;\nEND-ISO-10303-21;\n")
    seen: dict[str, object] = {}

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["timeout"] = kwargs.get("timeout")
        return subprocess.CompletedProcess(argv, 1)

    monkeypatch.setattr(io_step, "MEMORY_LIMIT_ENFORCED", False)
    monkeypatch.setattr(io_step.subprocess, "run", fake_run)
    with pytest.raises(ValueError) as exc:
        io_step._run_step_worker(step, 0.05, 0.5, 1000)
    argv = seen["argv"]
    assert isinstance(argv, list) and argv[-1] == "0"
    assert seen["timeout"] and seen["timeout"] > 0
    # Without a memory limit the crash message must not claim one was exceeded.
    assert "STEP loader crashed (exit 1)" in str(exc.value) and "memory limit" not in str(exc.value)


def test_step_worker_without_memory_limit_never_imports_resource(monkeypatch):
    """``resource`` is POSIX-only; the worker must not touch it when no limit is requested (Windows)."""
    from printlint.geometry import _step_worker

    monkeypatch.setitem(sys.modules, "resource", None)  # any import now raises ImportError
    _step_worker._apply_memory_limit(0)
    # Even if a limit is passed on Windows, the worker skips it instead of crashing on the missing module.
    monkeypatch.setattr(_step_worker.sys, "platform", "win32")
    _step_worker._apply_memory_limit(128 * 1024 * 1024)


def test_python_dash_m_printlint_runs_the_cli():
    """``py -m printlint`` is the README fallback when the printlint command is not on PATH (Windows --user installs)."""
    proc = subprocess.run([sys.executable, "-m", "printlint", "--version"], capture_output=True, cwd=REPO_ROOT, timeout=120)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert proc.stdout.decode().startswith("printlint ")


def test_find_slicer_checks_the_default_windows_prusaslicer_install(monkeypatch):
    """PrusaSlicer's Windows installer does not touch PATH; its console exe in Program Files must still be found."""
    from printlint import slicer

    win_exe = r"C:\Program Files\Prusa3D\PrusaSlicer\prusa-slicer-console.exe"
    monkeypatch.setattr(slicer.shutil, "which", lambda _name: None)
    monkeypatch.setattr(slicer.Path, "is_file", lambda self: str(self) == win_exe)
    assert slicer.find_slicer("prusa") == ("prusa", win_exe)
    assert slicer.find_slicer("orca") is None


def test_slicer_output_in_utf8_does_not_crash_under_a_windows_code_page(tmp_path, monkeypatch, capfd):
    """Slicer stdout is never used; bytes cp1252 cannot decode (e.g. ``Ł`` in a Windows user path) must not abort."""
    from printlint import slicer
    from printlint.profiles import resolve_profile

    real_run = subprocess.run

    def windows_like_run(cmd, **kwargs):
        # Stand-in slicer that prints a UTF-8 path, decoded the way Windows does by default (ANSI code page).
        if kwargs.get("text") and "encoding" not in kwargs:
            kwargs["encoding"] = "cp1252"
        code = "import sys; sys.stdout.buffer.write('C:\\\\Users\\\\\\u0141ukasz\\\\out.gcode\\n'.encode()); sys.stderr.write('slicer diagnostic')"
        proc = real_run([sys.executable, "-c", code], **kwargs)
        assert proc.stdout is None and proc.stderr is None
        return proc

    monkeypatch.setattr(slicer, "find_slicer", lambda _preferred="auto": ("prusa", "prusa-slicer-console"))
    monkeypatch.setattr(slicer.subprocess, "run", windows_like_run)
    stl = tmp_path / "box.stl"
    trimesh.creation.box(extents=[20, 20, 5]).export(stl)
    assert slicer.slice_stl(stl, resolve_profile("a1")) is None  # no G-code written → no slicer result, no exception
    assert capfd.readouterr() == ("", "")
