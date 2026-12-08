"""Blinded judging for what lints cannot check, and measurement of the judge itself.

A judge only scores the judgment calls. Everything mechanical is already in the lint report it is shown.
A judge is trusted only after `calibration()` passes on known controls.
"""

from __future__ import annotations

import json
import re
import secrets
import statistics
from dataclasses import dataclass
from pathlib import Path

from .check import Report
from .spec import Brief

RUBRIC = """You are judging a 3D-printed design from renders. You see the request, eight views (including
print-plate layout, cutaways, and assembled/exploded views for multi-part prints), and an automated
lint report (printability, budgets and fit are already measured there; do not re-judge them).
Score 0-10 on three things only:
1. Fit to request: is this unmistakably the object asked for, solving the stated problem?
2. Right-sized: nothing the request did not need (extra parts, enclosures, ornament on hidden parts).
   A plain design that does the job beats an elaborate one.
3. Form: for visible objects, intentional and clean shape; for hidden parts, only clean proportions count.
Reply with JSON only: {"score": <0-10 number>, "reasons": ["<short>", ...]}"""


_MESH_NAME_RE = re.compile(r"[\w./-]+\.(?:stl|3mf|obj|step|stp|gcode(?:\.3mf)?)", re.IGNORECASE)


def build_packet(root: str | Path, brief: Brief, report: Report, out_dir: str | Path) -> Path:
    """Write a blinded packet: request, 8-view blind renders and an anonymised lint summary."""
    from .render import render

    root_p = Path(root)
    pid = secrets.token_hex(4)
    pkt = Path(out_dir) / pid
    pkt.mkdir(parents=True)
    render(root_p, pkt / "views.png", blind=True)

    # Pre-register all part filenames (plus their basenames) and any mesh names found in messages
    part_map: dict[str, str] = {}
    replacements: dict[str, str] = {}

    def _register_part(raw_name: str) -> str:
        anon = part_map.setdefault(raw_name, f"part{len(part_map) + 1}")
        replacements[raw_name] = anon
        base = Path(raw_name).name
        if base and base not in replacements:
            replacements[base] = anon
        return anon

    for f in report.findings:
        if f.part:
            _register_part(f.part)
    for f in report.findings:
        for m in _MESH_NAME_RE.findall(f.message):
            if m not in replacements:
                _register_part(m)

    # Single-pass regex anonymization so replacements never cascade into already-anonymized text
    exact_map: dict[str, str] = {}
    for k, v in replacements.items():
        exact_map[k] = v
    for s in (str(root_p.resolve()), str(root_p)):
        if s and s != ".":
            exact_map[s] = "<submission>"
    root_name = root_p.resolve().name

    exact_keys = sorted(exact_map.keys(), key=len, reverse=True)
    exact_re = re.compile("|".join(re.escape(k) for k in exact_keys)) if exact_keys else None
    root_name_re = re.compile(rf"\b{re.escape(root_name)}\b") if (root_name and len(root_name) > 2) else None

    lint = []
    for f in report.findings:
        part = part_map.get(f.part) if f.part else None
        msg = f.message
        if exact_re is not None:
            msg = exact_re.sub(lambda m: exact_map[m.group(0)], msg)
        if root_name_re is not None:
            msg = root_name_re.sub("<submission>", msg)
        lint.append({"check": f.rule, "ok": f.ok, "severity": f.severity, "part": part, "detail": msg})

    (pkt / "packet.json").write_text(
        json.dumps(
            {
                "request": brief.request,
                "archetype": brief.archetype,
                "lint_score": report.score,
                "lint": lint,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return pkt


def parse_score(text: str) -> float:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError(f"no JSON in judge reply: {text[:200]!r}")
    score = float(json.loads(m.group(0))["score"])
    if not 0 <= score <= 10:
        raise ValueError(f"score out of range: {score}")
    return score


@dataclass(frozen=True)
class Calibration:
    good_median: float
    bad_median: float
    margin: float  # min(good) - max(bad): > 0 means perfect separation
    overbuilt_penalty: float  # median(good same task) - median(overbuilt): must be >= 1
    retest_sd: float  # mean SD over repeated judgments of the same packet
    passed: bool


def calibration(scores: dict[str, dict[str, list[float]]]) -> Calibration:
    """scores[label][control_id] = repeated judge scores. Labels: 'good', 'bad', 'overbuilt'.

    'overbuilt' control ids must match a 'good' id for the same task (same function, more stuff).
    Gate: margin > 0, overbuilt_penalty >= 1, retest_sd <= 1.
    """
    def med(xs: list[float]) -> float:
        return statistics.median(xs)

    good = {k: med(v) for k, v in scores.get("good", {}).items()}
    bad = {k: med(v) for k, v in scores.get("bad", {}).items()}
    over = {k: med(v) for k, v in scores.get("overbuilt", {}).items()}
    margin = min(good.values()) - max(bad.values()) if good and bad else float("nan")
    pens = [good[k] - v for k, v in over.items() if k in good]
    penalty = min(pens) if pens else float("nan")
    sds = [statistics.pstdev(v) for lab in scores.values() for v in lab.values() if len(v) > 1]
    sd = statistics.mean(sds) if sds else float("nan")
    ok = margin > 0 and penalty >= 1.0 and sd <= 1.0
    return Calibration(med(list(good.values())), med(list(bad.values())), margin, penalty, sd, ok)


def combined(lint_score: float, judge_score: float, *, lint_weight: float = 0.6) -> float:
    """Weighted task score (default 60% objective lint, 40% blind judge)."""
    if not 0.0 <= lint_weight <= 1.0:
        raise ValueError(f"lint_weight must be in [0, 1], got {lint_weight}")
    return round(lint_weight * lint_score + (1.0 - lint_weight) * judge_score, 2)
