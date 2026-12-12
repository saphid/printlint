"""Smoke-test an *installed* printlint command (not the source tree). Stdlib only; run on every CI OS.

Usage: python tests/smoke_installed.py <path-to-printlint-executable> <workdir>

Check the owl, a local feedback preview, rendering and both MCP launch paths. Exercise strict
CLI and stdio verdicts on generated mesh and multi-plate toolpath failures and their controls.
Create a fitted box, its nominal fit trial and a revision-bound Folio handoff without slicing.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

HERE = Path(__file__).resolve().parent
OWL = HERE / "fixtures" / "blocky_owl" / "blocky_primitive_owl.stl"


def run(exe: str, *args: str, cwd: Path, ok_codes: tuple[int, ...] = (0,), timeout: int = 600) -> str:
    proc = subprocess.run([exe, *args], cwd=cwd, capture_output=True, timeout=timeout)
    out = proc.stdout.decode("utf-8", errors="replace")
    if proc.returncode not in ok_codes:
        sys.stderr.write(proc.stderr.decode("utf-8", errors="replace") or out)
        raise SystemExit(f"{Path(exe).name} {' '.join(args)} exited {proc.returncode}")
    return out


def installed_version(exe: str, venv_python: Path, wd: Path) -> str:
    """Use the installed distribution as the reference, even when the checkout reports the same version."""
    probe = """
import sys
from importlib.metadata import distribution
from pathlib import Path
import printlint

dist = distribution('printlint')
origin = Path(printlint.__file__).resolve()
if not origin.is_relative_to(Path(sys.prefix).resolve()) or not origin.samefile(dist.locate_file('printlint/__init__.py')):
    raise SystemExit(f'printlint imported outside the installed distribution: {origin}')
print(dist.version)
"""
    version = run(str(venv_python), "-I", "-c", probe, cwd=wd, timeout=60).strip()
    cli = run(exe, "--version", cwd=wd, timeout=60).strip()
    module = run(str(venv_python), "-I", "-m", "printlint", "--version", cwd=wd, timeout=60).strip()
    if cli != f"printlint {version}" or module != cli:
        raise SystemExit(f"version mismatch: distribution={version}, CLI={cli}, module={module}")
    print("version:", cli)
    return version


@dataclass(frozen=True)
class Case:
    target: Path
    failures: tuple[str, ...] = ()
    plate: int | None = None

    def verify(self, report: dict, channel: str) -> None:
        failed = [row for row in report["findings"] if not row["ok"] and row["severity"] == "error"]
        required = {"G002", "G003"} if ".gcode" in self.target.name else {"P003", "P004"}
        expected_pass = not self.failures
        if (
            report["passed"] is not expected_pass
            or not required.issubset(report["checks"])
            or sorted(row["rule"] for row in failed) != sorted(self.failures)
            or {rule for rule, passed in report["checks"].items() if not passed} != set(self.failures)
        ):
            raise SystemExit(f"{channel} unexpected strict verdict for {self}: {report}")
        if self.target.name.endswith(".gcode.3mf"):
            plates = [self.plate] if self.plate else range(1, len(PLATES) + 1)
            expected = {(f"{self.target.name}:plate_{number}", rule) for number in plates for rule in PLATES[number - 1][1]}
            if {(row["part"], row["rule"]) for row in failed} != expected:
                raise SystemExit(f"{channel} wrong plate attribution for {self}: {failed}")


def mesh_cases(exe: str, venv_python: Path, folder: Path) -> list[Case]:
    """Use the wheel's interpreter, not the CI runner's Python, for mesh dependencies."""
    setup = """
from pathlib import Path
from trimesh.creation import box
from printlint.geometry import write_3mf_objects

base = box((20, 20, 10)).apply_translation((0, 0, 5))
for name, gap in [('touching', 0), ('floating', 0.35)]:
    tab = box((8, 8, 5)).apply_translation((14 + gap, 0, 6.5))
    write_3mf_objects(Path(name + '.3mf'), [('base', base), ('tab', tab)])
middle = box((8, 8, 3)).apply_translation((0, 0, 11.5))
top = box((6, 6, 3)).apply_translation((0, 0, 14.5))
write_3mf_objects(Path('chain.3mf'), [('top', top), ('middle', middle), ('base', base)])
base.apply_translation((0, 0, 10)).export('raised.stl')
"""
    subprocess.run([str(venv_python), "-I", "-c", setup], cwd=folder, check=True, timeout=600)
    raised, seated = folder / "raised.stl", folder / "seated.stl"
    original = raised.read_bytes()
    seated.unlink(missing_ok=True)
    result = json.loads(run(exe, "orient", str(raised), "--seat", "--printer", "a1", "-o", str(seated), "--json", cwd=folder))
    if not result["seat"] or not seated.is_file() or raised.read_bytes() != original:
        raise SystemExit("seating must create a copy without changing the raised original")
    return [
        Case(folder / "floating.3mf", ("P003", "P004")),
        Case(folder / "touching.3mf"),
        Case(folder / "chain.3mf"),
        Case(raised, ("P003",)),
        Case(seated),
    ]


def job(*, start: float = 0.2, shift: int = 5, small_loop: int = 5, truncated: bool = False) -> str:
    lines = ["G28", "M104 S0", "M109 S210", "G90", "M83", ";TYPE:External perimeter"]
    for layer in range(1, 5):
        left = 20 if layer < shift else 100
        height = start + (layer - 1) * 0.2
        lines.extend([f"G1 X{left} Y20 Z{height:.1f}", f"G1 X{left + 20} E0.8", "G1 Y40 E0.8", f"G1 X{left} E0.8", "G1 Y20 E0.8"])
        if layer >= small_loop:
            lines.extend(["G1 X90 Y20", "G1 X93 E0.12", "G1 Y23 E0.12", "G1 X90 E0.12", "G1 Y20 E0.12"])
    if not truncated:
        lines.append("M104 S0")
    return "\n".join(lines) + "\n"


PLATES = [
    (job(), ()),
    (job(start=10.2), ("G003",)),
    (job(shift=2), ("G003",)),
    (job(shift=3), ("G003",)),
    (job(truncated=True), ("G002",)),
    (job(small_loop=2), ("G003",)),
    (job(small_loop=1), ()),
]


def sliced_cases(folder: Path) -> list[Case]:
    archive = folder / "plates.gcode.3mf"
    cases = []
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output:
        for number, (content, failures) in enumerate(PLATES, 1):
            output.writestr(f"Metadata/plate_{number}.gcode", content)
            cases.append(Case(archive, failures, number))
    cases.append(Case(archive, tuple(rule for _, failures in PLATES for rule in failures)))
    for name, number in (("good", 1), ("air", 2), ("mixed", 6)):
        path = folder / f"{name}.gcode"
        content, failures = PLATES[number - 1]
        path.write_text(content, encoding="ascii")
        cases.append(Case(path, failures))
    return cases


def check_cli(exe: str, wd: Path, case: Case) -> None:
    args = ["check", str(case.target), "--printer", "a1", "--strict"]
    if case.plate:
        args.extend(["--plate", str(case.plate)])
    expected = (1,) if case.failures else (0,)
    text = run(exe, *args, cwd=wd, ok_codes=expected)
    failures = [line.split()[1] for line in text.splitlines() if line.startswith("FAIL ")]
    if not text.startswith("FAIL:" if case.failures else "PASS:") or sorted(failures) != sorted(case.failures):
        raise SystemExit(f"unexpected summary or rule IDs for {case}: {text}")
    case.verify(json.loads(run(exe, *args, "--json", cwd=wd, ok_codes=expected)), "CLI JSON")


def mcp_session(cmd: list[str], wd: Path, version: str, calls: list[tuple[str, dict]], *, timeout: int = 600) -> tuple[list[str], list[dict]]:
    """Initialize, list tools and run a batch of calls over one stdio session."""
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "0"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    for request_id, (name, arguments) in enumerate(calls, 3):
        params = {"name": name, "arguments": arguments}
        reqs.append({"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": params})
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in reqs).encode("utf-8")
    proc = subprocess.run(cmd, cwd=wd, input=payload, capture_output=True, timeout=timeout)
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr.decode("utf-8", errors="replace"))
        raise SystemExit(f"{cmd} exited {proc.returncode}")
    if b"\r\n" in proc.stdout:
        raise SystemExit("MCP stdout contains CRLF line endings")
    lines = proc.stdout.decode("utf-8").splitlines()
    resps = {r["id"]: r for r in map(json.loads, lines)}
    server = resps[1]["result"]["serverInfo"]
    if server["name"] != "printlint" or server["version"] != version:
        raise SystemExit(f"expected printlint {version} from {cmd}, got {server}")
    names = [t["name"] for t in resps[2]["result"]["tools"]]
    missing = {"printlint_project", "printlint_handoff"} - set(names)
    if missing:
        raise SystemExit(f"installed printlint {version} missing MCP tools: {', '.join(sorted(missing))}")
    return names, [resps[i]["result"] for i in range(3, 3 + len(calls))]


def mcp_result(call: dict, context: str) -> dict:
    if call.get("isError") or call["structuredContent"] != json.loads(call["content"][0]["text"]):
        raise SystemExit(f"MCP error or inconsistent report for {context}: {call}")
    return call["structuredContent"]


def mcp_handshake(cmd: list[str], stl: Path, wd: Path, version: str, cases: tuple[Case, ...] = ()) -> list[str]:
    calls: list[tuple[str, dict]] = [("printlint_inspect", {"target": str(stl)})]
    for case in cases:
        arguments = {"target": str(case.target), "printer": "a1", "strict": True}
        if case.plate:
            arguments["plate"] = case.plate
        calls.append(("printlint_check", arguments))
    names, results = mcp_session(cmd, wd, version, calls)
    if results[0].get("isError"):
        raise SystemExit(f"MCP printlint_inspect on a non-ASCII path failed: {results[0]}")
    for case, call in zip(cases, results[1:], strict=True):
        case.verify(mcp_result(call, str(case)), "MCP")
        print("strict CLI + JSON + MCP:", case.target.name, case.plate or "all", *case.failures or ["PASS"])
    return names


def cli_json(exe: str, wd: Path, *args: str | Path, expected: int = 0) -> dict:
    return json.loads(run(exe, *map(str, args), "--json", cwd=wd, ok_codes=(expected,), timeout=120))


def check_design(result: dict, status: str) -> None:
    if result["status"] != status or result["geometry_strict"] is not True or result["jobs"] != {}:
        raise SystemExit(f"expected strict geometry and no jobs for {status}: {result}")


def check_box(exe: str, venv_python: Path, wd: Path) -> None:
    box, trial = wd / "full box", wd / "fit trial"
    result = cli_json(exe, wd, "project", box, "box with lid inside 80x50x25 mm", "--printer", "mk4")
    check_design(result, "design-only")
    parts = {p.name for p in (box / "design").glob("*.stl") if p.stat().st_size}
    if result["design"]["inside_mm"] != [80, 50, 25] or parts != {"body.stl", "lid.stl"}:
        raise SystemExit(f"expected an 80x50x25 mm fitted box with body and lid, got {result['design']} and {parts}")

    sample = [str(venv_python), "-I", "-X", "utf8", "-m", "printlint.fit_sample"]
    run(
        *sample, "create", str(box), str(trial), "--printer", "mk4", "--machine", "Original Prusa MK4 0.4 nozzle",
        "--material", "Prusament PLA @PG", "--nozzle", "0.4", "--process", "0.20mm QUALITY @MK4 0.4", cwd=wd, timeout=120,
    )
    inspected = run(*sample, "inspect", str(box), str(trial), cwd=wd, timeout=60)
    state = json.loads((trial / "trial.json").read_bytes())
    lid = "lid-C-0.30-per-side.stl"
    if (
        state["choice"] is not None or state["lids"] != {"C": {"file": lid, "per_side_mm": 0.3, "total_mm": 0.6}}
        or {p.name for p in trial.glob("*.stl")} != {"body-common.stl", lid} or f"C: {lid}" not in inspected
    ):
        raise SystemExit(f"expected only the common body and nominal C with no preference: {inspected}")
    print("fitted box and nominal C fit trial: ok")


def check_folio(exe: str, wd: Path, version: str) -> None:
    folio, pair, revision = wd / "media", wd / "studio pair", wd / "larger openings"
    result = cli_json(exe, wd, "project", folio, "--design", "folio")
    check_design(result, "vendor-handoff")
    if result["design"]["sd_push_mm"] != 16:
        raise SystemExit(f"expected a nominal Folio for manual handoff: {result}")
    issued = cli_json(exe, wd, "handoff", folio, pair)
    manifest = json.loads((pair / "manifest.json").read_bytes())
    if issued["action"] != "prepared" or issued["manifest"] != manifest:
        raise SystemExit("handoff did not issue the saved manifest")

    verified = cli_json(exe, wd, "handoff", folio, pair, "--verify")
    verify = {"directory": str(pair), "verify": True}
    _, (original, edited, rejected) = mcp_session([exe, "mcp"], wd, version, [
        ("printlint_handoff", {"target": str(folio), **verify}),
        ("printlint_project", {"target": str(revision), "source": str(folio), "sd_push": 17.5}),
        ("printlint_handoff", {"target": str(revision), **verify}),
    ], timeout=180)
    for response in (verified, mcp_result(original, "Folio verification")):
        if response["action"] != "verified" or response["manifest"] != manifest:
            raise SystemExit("CLI and MCP must verify the same newly issued Folio pair")
    changed = mcp_result(edited, "Folio revision")
    check_design(changed, "vendor-handoff")
    changed_parts = set()
    for role in ("tray", "lid"):
        source = (folio / "design" / f"{role}.stl").read_bytes()
        labeled = pair / f"folio-{manifest['pair_id']}-{role}.stl"
        if not source or manifest["parts"][role]["file"] != labeled.name or labeled.read_bytes() != source:
            raise SystemExit(f"expected the labeled {role} to match the original Folio")
        if (revision / "design" / f"{role}.stl").read_bytes() != source:
            changed_parts.add(role)
    if changed["design"]["sd_push_mm"] != 17.5 or changed_parts != {"tray"}:
        raise SystemExit(f"expected the 17.5 mm revision to change only the tray, got {changed_parts}")

    wrong = cli_json(exe, wd, "handoff", revision, pair, "--verify", expected=2)
    if (
        rejected["isError"] is not True or "does not match this revision" not in wrong["error"]
        or json.loads(rejected["content"][0]["text"]) != wrong
    ):
        raise SystemExit(f"expected the same wrong-revision error from CLI and MCP: {wrong}, {rejected}")
    print("Folio CLI + MCP: verified original pair, rejected changed tray with identical lid")


def main(exe: str, workdir: str) -> int:
    if os.name == "nt" and not Path(exe).suffix:
        exe += ".exe"  # The wheel job passes Scripts/printlint on Windows.
    exe = str(Path(exe).resolve())
    wd = Path(workdir)
    wd.mkdir(parents=True, exist_ok=True)
    wd = wd.resolve(strict=True)  # Handoff rejects linked ancestors, including aliases of the runner's temp directory.
    os.environ.pop("PYTHONPATH", None)
    os.environ["PYTHONSAFEPATH"] = "1"
    os.environ["PRINTLINT_CACHE_DIR"] = str(wd / "private-cache")
    # A path with a space and non-ASCII characters exercises quoting and filesystem encoding on every OS.
    model_dir = wd / "my models é"
    model_dir.mkdir(exist_ok=True)
    stl = model_dir / "owl.stl"
    shutil.copyfile(OWL, stl)

    venv_python = next(p for p in (Path(exe).with_name("python.exe"), Path(exe).with_name("python")) if p.exists())
    version = installed_version(exe, venv_python, wd)
    # The README's Windows fallback when printlint is not on PATH.
    module_names = mcp_handshake([str(venv_python), "-I", "-m", "printlint", "mcp"], stl, wd, version)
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

    # `printlint check ... | printlint feedback --no-open`: the installed command builds the issue link from the pipe.
    with subprocess.Popen([exe, "check", str(stl), "--printer", "a1"], cwd=wd, stdout=subprocess.PIPE) as check:
        proc = subprocess.run(
            [exe, "feedback", "--no-open", "--kind", "confusing", "-m", "smoke"],
            cwd=wd,
            stdin=check.stdout,
            capture_output=True,
            timeout=600,
        )
    if check.returncode != 1:
        raise SystemExit(f"piped printlint check exited {check.returncode}")
    if not proc.stdout.startswith(b"GitHub issue preview (local):"):
        raise SystemExit("feedback did not preview the local draft")
    link = proc.stdout.decode("utf-8", errors="replace").strip().splitlines()[-1] if proc.returncode == 0 else ""
    if not link.startswith("https://github.com/saphid/printlint/issues/new?template=confusing-output.yml") or "command=printlint%20check%20owl.stl" not in link:
        sys.stderr.write(proc.stdout.decode("utf-8", errors="replace") + proc.stderr.decode("utf-8", errors="replace"))
        raise SystemExit("printlint feedback did not print the expected issue link")
    if str(wd) in link or "my%20models" in link:
        raise SystemExit("printlint feedback leaked a folder path into the link")
    print("feedback link:", len(link), "chars")
    draft = subprocess.run([exe, "feedback", "--no-open"], cwd=wd, stdin=subprocess.DEVNULL, capture_output=True, timeout=600)
    if draft.returncode or b"owl.stl" in draft.stdout or b"P005" in draft.stdout:
        raise SystemExit("feedback must not include the cached check without consent")

    png = wd / "out.png"
    run(exe, "render", str(stl), "--from-check", "--printer", "a1", "-o", str(png), cwd=wd)
    if not png.is_file() or png.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
        raise SystemExit("render did not write a PNG")
    print("render:", png.name, png.stat().st_size, "bytes")

    cases = mesh_cases(exe, venv_python, model_dir) + sliced_cases(model_dir)
    for case in cases:
        check_cli(exe, wd, case)
    names = mcp_handshake([exe, "mcp"], stl, wd, version, tuple(cases))
    print("mcp tools/list:", ", ".join(names))
    print("mcp tools/call printlint_inspect: ok")
    if module_names != names:
        raise SystemExit("python -m printlint mcp lists different tools")
    print("python -m printlint mcp: ok")
    with TemporaryDirectory(dir=wd, prefix="projects ") as folder:
        check_box(exe, venv_python, Path(folder))
        check_folio(exe, Path(folder), version)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
