"""Compare one rule on two ordinary inputs with an installed printlint command."""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

CASES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "replay"
LABELS = ("before", "after")


def _unique(pairs: list[tuple[str, Any]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field")
    return obj


def _finite(token: str) -> float:
    number = float(token)
    if not math.isfinite(number):
        raise ValueError("non-finite JSON number")
    return number


def _valid_finding(row: Any) -> bool:
    if not isinstance(row, dict) or not {"part", "location", "value", "limit"} <= row.keys():
        return False
    location = row["location"]
    return (
        isinstance(row.get("rule"), str) and bool(row["rule"].strip())
        and type(row.get("ok")) is bool and row.get("severity") in ("error", "warning")
        and type(row.get("tier")) is int and row["tier"] in (1, 2, 3)
        and isinstance(row.get("message"), str) and isinstance(row.get("plain", ""), str)
        and (row["part"] is None or isinstance(row["part"], str))
        and all(n is None or type(n) in (int, float) for n in (row["value"], row["limit"]))
        and (location is None or (
            isinstance(location, list) and len(location) == 3 and all(type(n) in (int, float) for n in location)
        ))
    )


def read_report(raw: bytes, code: int) -> dict:
    """Check the strict report and process exit independently of the requested rule."""
    report = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_finite, parse_float=_finite)
    if not (
        isinstance(report, dict) and isinstance(report.get("findings"), list)
        and isinstance(report.get("checks"), dict) and all(type(v) is bool for v in report["checks"].values())
        and isinstance(report.get("metrics"), dict) and type(report.get("score")) in (int, float) and 0 <= report["score"] <= 10
        and type(report.get("warnings")) is int and type(report.get("passed")) is bool
    ):
        raise ValueError("expected a check --json report")

    checks: dict[str, bool] = {}
    warnings = 0
    for index, row in enumerate(report["findings"]):
        if not _valid_finding(row):
            raise ValueError(f"invalid findings[{index}]")
        rule = row["rule"]
        if rule.endswith("000"):
            raise ValueError(f"{rule} input error: {row['message']}")
        if row["severity"] == "error":
            checks[rule] = checks.get(rule, True) and row["ok"]
        elif not row["ok"]:
            warnings += 1
    passed = all(checks.values()) and not warnings
    if report["checks"] != checks or report["warnings"] != warnings or report["passed"] != passed or code != int(not passed):
        raise ValueError(f"strict findings disagree with checks, warnings, passed or CLI exit={code}")
    return report


def _part(target: Path, row: dict) -> str | None:
    """Ignore a renamed input while preserving object and plate identity."""
    part = row["part"]
    if part and (part == target.name or part.startswith(target.name + ":")):
        return "<input>" + part[len(target.name):]
    return part


def _show(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True)


def _verdict(passed: bool) -> str:
    return "PASS" if passed else "FAIL"


def diagnose(report: dict, target: Path, rule: str, metrics: list[str]) -> dict:
    # Keep all occurrences, including mixed severity and warning-only rules absent from checks.
    rows = [row for row in report["findings"] if row["rule"] == rule]
    signal: dict[str, Any] = {"verdict": _verdict(all(row["ok"] for row in rows)) if rows else "ABSENT"}
    fields = ("ok", "severity", "tier", "value", "limit", "location")
    records = [dict(part=_part(target, row), **{k: row[k] for k in fields}) for row in rows]
    records.sort(key=lambda item: (item["part"] or "", _show(item)))
    for key in ("part", *fields):
        signal[key] = records[0][key] if len(records) == 1 else [record[key] for record in records]
    signal["other failures"] = sorted(
        f"{row['rule']} {_part(target, row) or ''}".strip()
        for row in report["findings"] if row["rule"] != rule and not row["ok"]
    )
    for path in metrics:
        value = report["metrics"]
        for key in path.split("."):
            if not isinstance(value, dict) or key not in value:
                raise ValueError(f"missing metrics.{path}")
            value = value[key]
        signal[f"metrics.{path}"] = value
    return signal


def compare(label: str, rule: str, before: dict, after: dict) -> None:
    edits = []
    for key, old in before.items():
        new = after[key]
        if old == new or (key == "ok" and type(old) is type(new) is bool):
            continue
        name = rule if key == "verdict" else key
        edits.append(f"{name} {_show(old)} -> {_show(new)}")
    print(f"{label}: " + (", ".join(edits) if edits else "no change"))


def replay(exe: Path, options: argparse.Namespace, folder: Path, prefix: str) -> tuple[list[dict], bool]:
    env = dict(os.environ, PYTHONSAFEPATH="1", PRINTLINT_CACHE_DIR=str(folder / "cache"))
    env.pop("PYTHONPATH", None)
    exe = exe.resolve(strict=True)

    def run(*args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run([str(exe), *args], cwd=folder, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=120)

    version = run("--version")
    if version.returncode:
        raise ValueError(f"{exe} --version exited {version.returncode}")
    settings = ["--strict", "--json"]
    if options.printer or not options.brief:
        settings.extend(["--printer", options.printer or "a1"])
    if options.material:
        settings.extend(["--material", options.material])
    if options.plate is not None:
        settings.extend(["--plate", str(options.plate)])
    if options.brief:
        settings.extend(["--brief", str(options.brief.resolve(strict=True))])
    print(f"{version.stdout.decode().strip()} ({exe}) | check {' '.join(settings)}")

    signals = []
    matched = True
    rule = options.rule
    for label, path, expected in zip(LABELS, options.pair, options.expect, strict=True):
        target = path.resolve(strict=True)
        proc = run("check", str(target), *settings)
        if proc.returncode not in (0, 1):
            raise ValueError(f"{target.name} CLI exit={proc.returncode}: {proc.stderr.decode(errors='replace').strip()}")
        try:
            report = read_report(proc.stdout, proc.returncode)
            signal = diagnose(report, target, rule, options.metric)
        except ValueError as exc:
            raise ValueError(f"{target.name}: {exc}") from exc
        if options.save:
            with (options.save / f"{prefix}{label}.json").open("xb") as out:
                out.write(proc.stdout)
        signals.append(signal)
        expected = expected.upper()
        actual = signal["verdict"]
        overall = _verdict(report["passed"])
        notice = ""
        if actual != expected:
            notice = " [UNEXPECTED]"
        elif overall != expected:
            notice = f" [UNEXPECTED strict {overall}]"
        matched &= actual == expected == overall
        print(f"{label} {target.name} | CLI exit={proc.returncode} {overall} | {rule} expected {expected}, actual {actual}{notice}")
        for row in report["findings"]:
            if row["rule"] == rule or not row["ok"]:
                print(f"  {row['rule']} {row['part'] or '-'} {row['severity']} {_verdict(row['ok'])}"
                      f" value={_show(row['value'])} limit={_show(row['limit'])} location={_show(row['location'])}")
                print(f"    {row.get('plain') or row['message']}")
        for path in options.metric:
            print(f"  metrics.{path}={_show(signal['metrics.' + path])}")
    compare("before -> after", rule, *signals)
    return signals, matched


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("exe", type=Path, help="path to the installed printlint executable")
    parser.add_argument("--pair", nargs=2, type=Path, metavar=("BEFORE", "AFTER"), default=(CASES / "air.gcode", CASES / "bed.gcode"),
                        help="two check targets (default air.gcode and bed.gcode)")
    parser.add_argument("--rule", default="G003", help="exact finding rule ID (default G003)")
    parser.add_argument("--expect", nargs=2, choices=("pass", "fail"), default=("fail", "pass"), help="rule and strict verdicts (default fail pass)")
    parser.add_argument("--printer", help="printer for both checks (default a1 unless a brief is supplied)")
    parser.add_argument("--material", help="material override for both checks")
    parser.add_argument("--plate", type=int, help="select the same plate number in both archives")
    parser.add_argument("--brief", type=Path, help="one existing brief for both checks")
    parser.add_argument("--metric", action="append", default=[], help="also compare a field under metrics, e.g. gcode.filament_g")
    parser.add_argument("--compare", type=Path, help="repeat on a second executable and compare each input across installations")
    parser.add_argument("--save", type=Path, help="new directory for the original check --json reports")
    options = parser.parse_args(argv)
    try:
        if options.save:
            options.save.mkdir(mode=0o700)
        with TemporaryDirectory(prefix="printlint-replay-") as tmp:
            first, matched = replay(options.exe, options, Path(tmp), "")
            if options.compare:
                second, also_matched = replay(options.compare, options, Path(tmp), "compare-")
                matched &= also_matched
                for label, old, new in zip(LABELS, first, second, strict=True):
                    compare(f"{label} across installs", options.rule, old, new)
        return 0 if matched else 1
    except (OSError, ValueError, subprocess.TimeoutExpired, RecursionError) as exc:
        print(f"replay error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
