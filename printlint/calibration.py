"""Interpret reported slip fits. All dimensions come from generated sample lids."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from .profiles import PrintProfile

Origin = Literal["operator", "synthetic"]
_ORDER = ("tight", "fits", "loose")


@dataclass(frozen=True)
class FitReport:
    """One operator's comparison on the same cooled body, or an explicit simulation."""

    origin: Origin
    outcomes: dict[str, str]

    def __post_init__(self) -> None:
        if self.origin not in ("operator", "synthetic"):
            raise ValueError("Specify operator-reported or synthetic results.")
        if not isinstance(self.outcomes, dict) or not 1 <= len(self.outcomes) <= 5:
            raise ValueError("Report at least one tested lid.")
        for lid, result in self.outcomes.items():
            if lid not in ("A", "B", "C", "D", "E") or result not in (*_ORDER, "mixed"):
                raise ValueError("Use a generated lid A through E and tight, fits, loose or mixed.")

    def select(self, lids: dict[str, Any]) -> tuple[str | None, str]:
        """Require a single observed fit consistent with all the other observations."""
        if not self.outcomes.keys() <= lids.keys():
            raise ValueError("Only report lids generated in this trial.")
        ordered = sorted(self.outcomes, key=lambda lid: lids[lid]["per_side_mm"])
        results = [self.outcomes[lid] for lid in ordered]
        if "mixed" in results or results != sorted(results, key=_ORDER.index):
            return None, "Inconsistent results. Check the setup, seams and warping, then repeat the trial."
        good = [lid for lid in ordered if self.outcomes[lid] == "fits"]
        if len(good) > 1:
            return None, "Several lids fit. Compare them again and record a single preference in a fresh trial."
        if not good:
            if all(result == "tight" for result in results):
                return None, "All reported lids bind. Test a larger gap in a new trial."
            if all(result == "loose" for result in results):
                return None, "All reported lids are loose. Test a smaller gap in a new trial."
            return None, "No lid was reported to fit. Test another gap. Do not interpolate between failures."
        return good[0], f"Only lid {good[0]} is marked 'fits' and the results agree."


def _guidance(state: dict[str, Any], reference: PrintProfile) -> dict[str, Any]:
    """Explain a verified trial. Keep the profile limit separate from the selected gap."""
    evidence: str = reference.clearance_source
    choice = state["choice"]
    selected = None
    if "report" in state:
        report = FitReport(**state["report"])
        evidence = "operator_reported" if report.origin == "operator" else "synthetic"
        selected, reason = report.select(state["lids"])
    elif choice is None:
        reason = "Pending. Compare the cooled samples and report the results first."
    elif choice == "none":
        reason = "No suitable lid was selected. Repeat the trial before revising the box."
    else:
        evidence, selected = "preference", choice
        reason = "Single recorded preference without a detailed fit report."

    gap = None
    if selected is not None:
        lid = state["lids"][selected]
        gap = {"lid": selected, "per_side_mm": lid["per_side_mm"], "total_mm": lid["total_mm"]}
        if lid["per_side_mm"] < reference.min_clearance_mm:
            reason += " This gap is below the material reference. Check the separately printed joint carefully."
    return {
        "trial_id": state["trial_id"],
        "design_sha256": state["design"]["design.json"],
        "joint": state["joint"],
        "setup": state["setup"],
        "geometry_material": "pla",
        "nominal_per_side_mm": state["sample"]["clearance_mm"],
        "lids": state["lids"],
        "reference": {
            "source": reference.clearance_source,
            "material": reference.material.name,
            "min_clearance_mm": reference.min_clearance_mm,
        },
        "evidence": evidence,
        "report": state.get("report"),
        "scope": "Nominal gaps for this sample and setup only. No physical dimensions or full-size fit verified.",
        "recommendation": gap if evidence != "synthetic" else None,
        "synthetic_preview": gap if evidence == "synthetic" else None,
        "reason": reason,
    }
