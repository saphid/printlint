"""Smoke-test an *installed* printlint command (not the source tree). Stdlib only; run on every CI OS.

Usage: python tests/smoke_installed.py <path-to-printlint-executable> <workdir>

Runs ``--version``, ``rules``, ``check`` on the bundled owl STL with ``--printer a1``, ``render --from-check``
and an MCP stdio handshake (initialize + tools/list), printing the check summary line and the MCP tool names.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OWL = HERE / "fixtures" / "blocky_owl" / "blocky_primitive_owl.stl"


def run(exe: str, *args: str, cwd: Path, ok_codes: tuple[int, ...] = (0,)) -> str:
    proc = subprocess.run([exe, *args], cwd=cwd, capture_output=True, timeout=600)
    out = proc.stdout.decode("utf-8", errors="replace")
    if proc.returncode not in ok_codes:
        sys.stderr.write(proc.stderr.decode("utf-8", errors="replace"))
        raise SystemExit(f"printlint {' '.join(args)} exited {proc.returncode}")
    return out


def mcp_handshake(cmd: list[str], stl: Path, wd: Path) -> list[str]:
    """initialize + tools/list + one tools/call on a non-ASCII path; returns the tool names."""
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "printlint_inspect", "arguments": {"target": str(stl)}}},
    ]
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in reqs).encode("utf-8")
    proc = subprocess.run(cmd, cwd=wd, input=payload, capture_output=True, timeout=600)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr.decode("utf-8", errors="replace"))
        raise SystemExit(f"{cmd} exited {proc.returncode}")
    if b"\r\n" in proc.stdout:
        raise SystemExit("MCP stdout contains CRLF line endings")
    lines = proc.stdout.decode("utf-8").splitlines()
    resps = {r["id"]: r for r in map(json.loads, lines)}
    if resps[1]["result"]["serverInfo"]["name"] != "printlint":
        raise SystemExit(f"bad initialize response: {resps[1]}")
    names = [t["name"] for t in resps[2]["result"]["tools"]]
    call = resps[3]["result"]
    if call.get("isError"):
        raise SystemExit(f"MCP printlint_inspect on a non-ASCII path failed: {call}")
    return names


def main(exe: str, workdir: str) -> int:
    exe = str(Path(exe).resolve())
    wd = Path(workdir)
    wd.mkdir(parents=True, exist_ok=True)
    # A path with a space and non-ASCII characters exercises quoting and filesystem encoding on every OS.
    model_dir = wd / "my models é"
    model_dir.mkdir(exist_ok=True)
    stl = model_dir / "owl.stl"
    shutil.copyfile(OWL, stl)

    print("version:", run(exe, "--version", cwd=wd).strip())
    rules = json.loads(run(exe, "rules", "--json", cwd=wd))
    print("rules:", ", ".join(sorted(rules)) if isinstance(rules, dict) else len(rules))

    out = run(exe, "check", str(stl), "--printer", "a1", cwd=wd, ok_codes=(1,))
    lines = out.splitlines()
    if len(lines) < 3 or lines[0] != "FAIL: 1 problem, 2 warnings | Profile: a1 / pla / 0.4 mm nozzle":
        raise SystemExit(f"unexpected check verdict:\n{out}")
    if not lines[1].startswith("FAIL P005 ") or not lines[2].startswith("     Fix: ") or "Score" in out:
        raise SystemExit(f"expected the blocking overhang and its fix first:\n{out}")
    print("check summary:", lines[0])
    strict = json.loads(run(exe, "check", str(stl), "--advisory", "--strict", "--json", cwd=wd, ok_codes=(1,)))
    if strict["passed"] is not False or strict["warnings"] != 3 or strict["score"] != 10.0:
        raise SystemExit(f"inconsistent strict report: {strict}")

    png = wd / "out.png"
    run(exe, "render", str(stl), "--from-check", "--printer", "a1", "-o", str(png), cwd=wd)
    if not png.is_file() or png.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
        raise SystemExit("render did not write a PNG")
    print("render:", png.name, png.stat().st_size, "bytes")

    names = mcp_handshake([exe, "mcp"], stl, wd)
    print("mcp tools/list:", ", ".join(names))
    print("mcp tools/call printlint_inspect: ok")
    # The same server via `python -m printlint mcp` (the README's Windows fallback when printlint is not on PATH).
    venv_python = next(p for p in (Path(exe).with_name("python.exe"), Path(exe).with_name("python")) if p.exists())
    if mcp_handshake([str(venv_python), "-m", "printlint", "mcp"], stl, wd) != names:
        raise SystemExit("python -m printlint mcp lists different tools")
    print("python -m printlint mcp: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
