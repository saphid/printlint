"""Rule and probe descriptions for discovery without loading analysis libraries."""

from __future__ import annotations

from dataclasses import dataclass

TIER_LABELS = {1: "T1:math", 2: "T2:slice", 3: "T3:empirical"}


@dataclass(frozen=True)
class RuleMeta:
    rule_id: str
    tier: int
    severity: str
    scope: str  # "universal" | "profile" | "brief" | "gcode"
    doc: str


_RULES: tuple[RuleMeta, ...] = (
    RuleMeta(
        "M001", tier=1, severity="error", scope="universal",
        doc="Every declared part exists and loads within mesh safety limits (<= 50 MiB, <= 500k faces).",
    ),
    RuleMeta(
        "M003", tier=1, severity="warning", scope="universal",
        doc="No extra printable STL/3MF files sit outside submission.json.",
    ),
    RuleMeta(
        "P001", tier=1, severity="error", scope="universal",
        doc="Each mesh is a closed, consistently wound topological 2-manifold solid with positive volume.",
    ),
    RuleMeta(
        "P002", tier=1, severity="error", scope="universal",
        doc="Each mesh fits the printer's usable build volume at some XY bed yaw.",
    ),
    RuleMeta(
        "P003", tier=1, severity="error", scope="universal",
        doc="Each mesh sits flat on Z = 0 with adequate bed contact (advises brim on slender/narrow bases).",
    ),
    RuleMeta(
        "P004", tier=1, severity="error", scope="universal",
        doc="Each mesh has its declared connected body count (default 1; >1 for print-in-place) with zero floating bodies.",
    ),
    RuleMeta(
        "P005", tier=2, severity="error", scope="profile",
        doc="Unsupported overhangs/cantilevers past profile angle (excluding true two-sided bridges <= max_bridge_mm) <= max_overhang_mm2.",
    ),
    RuleMeta(
        "P006", tier=2, severity="error", scope="profile",
        doc="Opposing-wall thickness meets min_wall_mm (< 2% thin surface, corner-filtered).",
    ),
    RuleMeta(
        "P007", tier=1, severity="error", scope="universal",
        doc="Zero mid-air local Z-minima (every slice island above the bed overlaps the layer below).",
    ),
    RuleMeta(
        "P008", tier=3, severity="warning", scope="universal",
        doc="Flag fragile narrow Z-loaded necks (delamination risk) and slender cantilevered clips/fingers.",
    ),
    RuleMeta(
        "P009", tier=1, severity="error", scope="universal",
        doc="Separate bodies (print-in-place shells, multi-object 3MF/STEP solids) keep >= min_clearance_mm or they fuse.",
    ),
    RuleMeta(
        "S001", tier=1, severity="error", scope="brief",
        doc="Printed pieces (sum of quantities) <= max_pieces (when set in brief).",
    ),
    RuleMeta(
        "S002", tier=2, severity="error", scope="brief",
        doc="Printed mass (sliced if available, else shell+infill estimate) <= max_mass_g.",
    ),
    RuleMeta(
        "S003", tier=1, severity="error", scope="brief",
        doc="Primary fasteners (screws/bolts/pins; or all hardware if fastener_mode='all') <= max_fasteners.",
    ),
    RuleMeta(
        "A001", tier=1, severity="error", scope="universal",
        doc="Assembled instances overlap by <= 1 mm^3 pairwise in static assembled pose (use sweep_clearance probe for insertion/removal trajectories) and cover all declared printed parts.",
    ),
    RuleMeta(
        "A002", tier=3, severity="warning", scope="universal",
        doc="Assembly instances form one group through neighbors with surface gaps of at most 3 mm. The ends of a chain can be farther apart. Proximity does not prove contact, attachment or retention.",
    ),
    RuleMeta(
        "C001", tier=1, severity="error", scope="brief",
        doc="Free-standing designs: combined CoM inside footprint edge (>= min_com_margin_mm) with safe tip-over angle.",
    ),
    RuleMeta(
        "G001",
        tier=1,
        severity="error",
        scope="gcode",
        doc="Sliced toolpath is non-empty, stays within printer bed bounds (Z >= -0.5 mm), and avoids bed exclusion zones.",
    ),
    RuleMeta(
        "G002",
        tier=2,
        severity="error",
        scope="gcode",
        doc="Real printer start and end G-code sequences are present.",
    ),
    RuleMeta(
        "G003",
        tier=2,
        severity="error",
        scope="gcode",
        doc="Layer-by-layer support and extrusion connectivity (no floating toolpath islands).",
    ),
    RuleMeta(
        "G004",
        tier=3,
        severity="warning",
        scope="gcode",
        doc="Enclosed-chamber heat-creep advisory when bed temp >= material softening temperature (exempts printers with active chamber cooling).",
    ),
    RuleMeta(
        "G005",
        tier=3,
        severity="warning",
        scope="gcode",
        doc="Minimum layer time cooling advisory (>= 6 s on upper layers).",
    ),
    RuleMeta(
        "G006",
        tier=2,
        severity="warning",
        scope="gcode",
        doc="Unexpected filament/tool changes in single-filament G-code (AMS/multicolor aware via metadata or --multicolor).",
    ),
    RuleMeta(
        "G007",
        tier=2,
        severity="warning",
        scope="gcode",
        doc="Simultaneous XYZ non-planar extrusion moves detected (exempts spiral vase); verify nozzle/fan-shroud clearance.",
    ),
    RuleMeta(
        "G008",
        tier=2,
        severity="error",
        scope="gcode",
        doc=(
            "Printer or nozzle mismatch: error for an explicitly selected printer or nozzle, warning for defaults. "
            "Missing plate printer ID and filament family mismatch are warnings."
        ),
    ),
    RuleMeta(
        "G009",
        tier=3,
        severity="warning",
        scope="gcode",
        doc="Side/auxiliary part-cooling fan proximity advisory when model extrusions enter the printer's aux-fan band.",
    ),
    RuleMeta(
        "G010",
        tier=3,
        severity="warning",
        scope="gcode",
        doc="Incompatible material families (e.g. PLA + PETG/ABS) both print model regions on one plate; support-only use is exempt.",
    ),
    RuleMeta(
        "G011",
        tier=3,
        severity="warning",
        scope="gcode",
        doc="AMS flush + prime-tower waste outweighs the printed model (suggests fewer colour changes per layer or a split).",
    ),
    RuleMeta(
        "G012",
        tier=3,
        severity="warning",
        scope="gcode",
        doc="Bed plate type vs filament: fails on a plate the slicer does not rate for the filament or a bed temp mismatch; release-agent advice (PETG/TPU on smooth plates) passes.",
    ),
    RuleMeta(
        "G013",
        tier=3,
        severity="warning",
        scope="gcode",
        doc="Brim missing where the first-layer footprint (slender base), warp-prone material or aux fan says one is needed.",
    ),
)

RULE_META = {rule.rule_id: rule for rule in _RULES}

PROBE_DESCRIPTIONS = {
    "hole_pattern": (
        "Slab-aware yaw-invariant pattern of through holes: pitch_mm=[x, y] (or [x] for pair), dia_min..dia_max, tol_mm (0.35);\n"
        "    optional recess_dia_min + recess_depth_min verified on the SAME face for every hole."
    ),
    "dims": "Part extents within min_dims_mm..max_dims_mm (sorted) and/or axis-specific min_z_mm..max_z_mm.",
    "top_rest": "Load rest at the top: within top band_mm (10), footprint >= min_len_mm x min_width_mm and <= max_flat_frac flat.",
    "curved_face": "Curved mating face: measures cylindrical sagitta/radius and optional max_residual_mm chordal deviation.",
    "cavity": "Check one clear rectangular volume [lx, ly, lz] within the mesh's cavity walls.",
    "clearance": "Minimum surface gap between print-in-place bodies (same STL) or between two assembled roles.",
    "sweep_clearance": "Check overlap and optional clearance at sampled poses after leaving the assembled pose.",
    "insertion_path": "Check an axis-aligned held box (size_mm) from seated_center_mm + incoming_offset_mm to its seat against all roles already_in_place.",
    "fastener_stack": "Check one joint's declared under-head screw length against its stack, insertion limit, optional gap and minimum engagement.",
}


def describe_detailed() -> list[dict[str, object]]:
    return [
        {
            "id": m.rule_id,
            "tier": m.tier,
            "tier_label": TIER_LABELS[m.tier],
            "severity": m.severity,
            "scope": m.scope,
            "description": m.doc,
        }
        for m in RULE_META.values()
    ]
