"""Replay the public functional pairs against installed CLIs. Uses only the standard library."""

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import tomllib
from collections import Counter
from pathlib import Path

PUBLIC = Path(__file__).resolve().parent / "public"
PROFILE = ["--printer", "a1", "--material", "pla", "--nozzle", "0.4", "--layer-height", "0.2", "--slicer", "off"]
RULES = {"fit": "dims", "assembly": "A001", "layer_loss": "G003", "local_wall": "P006", "material": "G008"}
# Baseline exceptions affect the exit code only. Never change the labels or suppress a miss.
KNOWN_MISSES = {"collar/gap.gcode", "rib/narrow.obj"}
OUTCOMES = ("detected", "missed", "false_alarm", "cleared", "unknown", "unsupported", "unavailable")


def invoke(exe, args, work):
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env.update(PRINTLINT_CACHE_DIR=str(work / "cache"), PYTHONIOENCODING="utf-8", LC_ALL="C")
    return subprocess.run(
        [exe, *args],
        cwd=work,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )


def version(exe, flag, work):
    if not exe:
        return "unavailable"
    try:
        result = invoke(exe, [flag], work)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip().splitlines()[0]
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        pass
    return "unknown"


def read_finding(result, rule):
    """Require a measured finding for this risk, even when a different check fails."""
    if result.returncode not in (0, 1):
        raise ValueError(f"check exited {result.returncode}")
    report = json.loads(result.stdout)
    if type(report["passed"]) is not bool or result.returncode != int(not report["passed"]):
        raise ValueError("inconsistent check status")
    matches = [f for f in report["findings"] if f["rule"] == rule]
    if len(matches) != 1:
        raise ValueError(f"expected one {rule} finding, received {len(matches)}")
    finding = matches[0]
    ok, message = finding["ok"], finding["message"]
    if type(ok) is not bool or not isinstance(message, str) or finding["severity"] not in ("warning", "error"):
        raise ValueError(f"invalid {rule} finding")
    if report["passed"] and not ok and finding["severity"] == "error":
        raise ValueError(f"{rule} contradicts check status")
    value = finding.get("value")
    if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
        raise ValueError(f"invalid {rule} value")
    if rule in {"A001", "P006", "G003"} and (value is None or value < 0):
        raise ValueError(f"{rule} supplied no measurement")
    if rule == "P006" and value > 1:
        raise ValueError("invalid thin surface fraction")
    if rule == "dims" and not finding.get("part"):
        raise ValueError("no part measured")
    observation = {
        "decision": "clear" if ok else "flag",
        "rule": rule,
        "severity": finding["severity"],
        "value": value,
        "evidence": message,
    }
    if rule == "G008":
        # G008 also covers printer, nozzle and density. There is no material subcode.
        filaments = report["metrics"]["gcode"]["filaments"]
        if len(filaments) != 1 or not filaments[0]["type"] or (not ok and not message.startswith("sliced filament type(s)")):
            raise ValueError("no unambiguous material finding")
    if rule == "G003":
        gcode = report["metrics"]["gcode"]
        count, height = gcode["layer_count"], gcode["layer_height_mm"]
        if type(count) is not int or count <= 0 or (height is not None and (type(height) not in (int, float) or not math.isfinite(height))):
            raise ValueError("invalid layer measurements")
        observation.update(layer_count=count, layer_height_mm=height)
    return observation


def read_height(result, limit):
    """Apply the same maximum to PrusaSlicer's independent geometric measurement."""
    heights = re.findall(r"^size_z\s*=\s*(\S+)$", result.stdout, re.MULTILINE)
    if result.returncode or len(heights) != 1:
        raise ValueError("no unique PrusaSlicer size_z")
    height = float(heights[0])
    if not math.isfinite(height) or height <= 0:
        raise ValueError("invalid PrusaSlicer size_z")
    return {"decision": "flag" if height > limit else "clear", "value": height, "evidence": f"size_z {height:g} mm, max {limit:g} mm"}


def observe(exe, args, work, reader, criterion):
    if not exe:
        return {"decision": "unavailable", "evidence": "executable not found"}
    try:
        result = invoke(exe, args, work)
    except (OSError, subprocess.TimeoutExpired, UnicodeError) as exc:
        return {"decision": "unknown", "evidence": type(exc).__name__}
    try:
        observation = reader(result, criterion)
    except (ValueError, KeyError, TypeError, IndexError, OverflowError) as exc:
        observation = {"decision": "unknown", "evidence": str(exc)}
    return {**observation, "exit": result.returncode}


def outcome(label, decision):
    if decision == "flag":
        return "detected" if label == "defect" else "false_alarm"
    if decision == "clear":
        return "missed" if label == "defect" else "cleared"
    return decision


def evaluate(work, pair, sample, printlint, prusa):
    # Give the programs neutral filenames and no labels, manifest of answers or prior cache.
    source = PUBLIC / sample["input"]
    if source.is_dir():
        target = "parts"
        shutil.copytree(source, work / target)
    else:
        target = "part" + source.suffix
        shutil.copyfile(source, work / target)
    args = ["check", target, "--json", *PROFILE]
    if "brief" in pair:
        shutil.copyfile(PUBLIC / pair["brief"], work / "brief.toml")
        args += ["--brief", "brief.toml"]
    hashes = {
        path.relative_to(work).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(work.rglob("*"))
        if path.is_file()
    }
    risk = pair["risk"]
    if risk == "fit":
        limit = tomllib.loads((work / "brief.toml").read_text())["probes"][0]["max_z_mm"]
        comparison = observe(prusa, ["--datadir", "settings", "--info", target], work, read_height, limit)
    else:
        comparison = {"decision": "unsupported", "evidence": "no comparable PrusaSlicer height check for this risk"}
    return {
        "sha256": hashes,
        "printlint": observe(printlint, args, work, read_finding, RULES[risk]),
        "prusa_slicer": comparison,
    }


def summarize(cases, tool):
    counts = Counter(row[tool]["outcome"] for row in cases)
    covered = sum(counts[key] for key in ("detected", "missed", "false_alarm", "cleared"))
    return {
        "defects": sum(row["label"] == "defect" for row in cases),
        "controls": sum(row["label"] == "control" for row in cases),
        **{key: counts[key] for key in OUTCOMES},
        "coverage": f"{covered}/{len(cases)}",
    }


def benchmark(printlint, prusa):
    corpus = json.loads((PUBLIC / "cases.json").read_text(encoding="utf-8"))
    pairs = corpus.pop("pairs")
    if {pair["risk"] for pair in pairs} != RULES.keys():
        raise ValueError("public corpus must cover all registered risks")
    cases = []
    with tempfile.TemporaryDirectory() as scratch:
        versions = {"printlint": version(printlint, "--version", Path(scratch)), "prusa_slicer": version(prusa, "--help", Path(scratch))}
        for pair in pairs:
            for label in ("defect", "control"):
                sample = pair[label]
                with tempfile.TemporaryDirectory(dir=scratch) as work:
                    result = evaluate(Path(work), pair, sample, printlint, prusa)
                for tool in versions:
                    result[tool]["outcome"] = outcome(label, result[tool]["decision"])
                cases.append({**sample, "label": label, "risk": pair["risk"], "requirement": pair["requirement"], **result})

    by_risk = {}
    for risk in sorted({row["risk"] for row in cases}):
        group = [row for row in cases if row["risk"] == risk]
        by_risk[risk] = {name: summarize(group, name) for name in versions}
    known, regressions = [], []
    for row in cases:
        observed = row["printlint"]["outcome"]
        if observed == "missed" and row["input"] in KNOWN_MISSES:
            known.append(row["input"])
        elif observed not in ("detected", "cleared"):
            regressions.append(row["input"])
    return {
        **corpus,
        "versions": versions,
        "profile": PROFILE,
        "cases": cases,
        "by_risk": by_risk,
        "known_misses": known,
        "regressions": regressions,
    }


def show(report):
    print(f"{report['id']} | physical status {report['physical_status']}")
    for name, version_text in report["versions"].items():
        print(f"\n{name}  {version_text}")
        print(f"{'risk':<12}", *(f"{key:>11}" for key in (*OUTCOMES, "coverage")))
        for risk, tools in report["by_risk"].items():
            print(f"{risk:<12}", *(f"{tools[name][key]:>11}" for key in (*OUTCOMES, "coverage")))
        for case in report["cases"]:
            result = case[name]
            if result["outcome"] in {"missed", "false_alarm", "unknown", "unavailable"}:
                print(f"  {case['input']}  {result['outcome']}  {result['evidence']}")
    print("\nPrintlint regressions", ", ".join(report["regressions"]) or "none")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--printlint", default="printlint", help="installed Printlint executable")
    parser.add_argument("--prusa-slicer", default="prusa-slicer", help="optional offline PrusaSlicer executable")
    parser.add_argument("--json", action="store_true", help="include per-case evidence and hashes")
    parser.add_argument("--require-all", action="store_true", help="also fail on known Printlint misses")
    args = parser.parse_args()

    def executable(command):
        path = shutil.which(command)
        return str(Path(path).absolute()) if path else None

    try:
        report = benchmark(executable(args.printlint), executable(args.prusa_slicer))
    except (KeyError, OSError, ValueError) as exc:
        parser.error(f"cannot replay corpus ({exc})")
    if args.json:
        print(json.dumps(report, indent=2, allow_nan=False))
    else:
        show(report)
    return int(bool(report["regressions"] or (args.require_all and report["known_misses"])))


if __name__ == "__main__":
    raise SystemExit(main())
