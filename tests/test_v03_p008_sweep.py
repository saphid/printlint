"""Synthetic unit tests for Issue #3 (P008 slender necks & cantilevered clips)
and Issue #8 (sweep_clearance assembly insertion/removal trajectory probe).
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import trimesh

from printlint import Brief, check, load_brief
from printlint.cli import main as cli_main
from printlint.geometry import analyze_slender_features
from printlint.probes import PROBES
from printlint.rules import RULE_CATALOG
from printlint.spec import Probe


def _seat(m: trimesh.Trimesh) -> trimesh.Trimesh:
    m.apply_translation([0.0, 0.0, -float(m.bounds[0][2])])
    return m


def _brief(**kw) -> Brief:
    base = dict(title="t", request="r", archetype="structural")
    base.update(kw)
    return Brief(**base)


def _write_sub(
    tmp: Path,
    parts: dict[str, trimesh.Trimesh],
    *,
    roles: dict[str, str] | None = None,
    instances: list[dict] | None = None,
) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)
    for name, m in parts.items():
        m.export(tmp / name)
    manifest: dict = {
        "parts": [
            {"file": n, "quantity": 1, **({"role": roles[n]} if roles and n in roles else {})}
            for n in parts
        ],
        "fasteners": [],
    }
    if instances is not None:
        manifest["assembly_instances"] = instances
    (tmp / "submission.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp


# --- 1. Issue #3: P008 narrow Z-loaded necks & slender cantilevered clips ---


def test_P008_catalog_and_cli_rules(capsys):
    assert "P008" in RULE_CATALOG
    meta = RULE_CATALOG["P008"]
    assert meta.tier == 3
    assert meta.severity == "warning"
    assert meta.scope == "universal"

    assert "sweep_clearance" in PROBES
    assert "sweep_clearance" in RULE_CATALOG["A001"].doc

    assert cli_main(["rules"]) == 0
    out = capsys.readouterr().out
    assert "P008" in out
    assert "sweep_clearance" in out


def test_P008_flags_narrow_z_loaded_neck_with_location(tmp_path):
    # Base 20x20x6 + narrow 2.0x2.5x8 vertical neck (area 5 mm^2) + top head 20x20x8
    base = _seat(trimesh.creation.box(extents=[20.0, 20.0, 6.0]))
    neck = trimesh.creation.box(extents=[2.0, 2.5, 8.0]).apply_translation([0.0, 0.0, 10.0])
    head = trimesh.creation.box(extents=[20.0, 20.0, 8.0]).apply_translation([0.0, 0.0, 18.0])
    part = trimesh.boolean.union([base, neck, head], engine="manifold")

    stl = tmp_path / "neck_part.stl"
    part.export(stl)
    rep = check(stl, supports=True)

    assert rep.passed is True  # P008 is warning by default
    assert rep.passed_strict is False  # gates under --strict

    p008_warns = [w for w in rep.warnings if w.rule == "P008" and not w.ok]
    assert len(p008_warns) == 1
    w = p008_warns[0]
    assert w.severity == "warning"
    assert w.tier == 3
    assert w.location is not None
    lx, ly, lz = w.location
    assert -1.5 <= lx <= 1.5
    assert -1.5 <= ly <= 1.5
    assert 6.0 <= lz <= 14.0
    assert w.value is not None and w.value <= 6.0
    assert "neck" in w.message.lower()
    assert "XY perimeters" in w.message or "gussets" in w.message

    # Short 2.0 mm bottleneck supporting a >=2x head also triggers Check A
    short_neck = trimesh.creation.box(extents=[2.0, 2.5, 2.0]).apply_translation([0.0, 0.0, 7.0])
    head2 = trimesh.creation.box(extents=[20.0, 20.0, 6.0]).apply_translation([0.0, 0.0, 11.0])
    short_part = trimesh.boolean.union([base, short_neck, head2], engine="manifold")
    info = analyze_slender_features(short_part)
    assert len(info["necks"]) >= 1
    assert info["necks"][0]["carries_mass_above"] is True


def test_P008_flags_slender_cantilevered_clip_on_bracket(tmp_path):
    # L-bracket (40x30x4 base + 40x4x25 vertical wall) + 2.0 mm thick x 22 mm long x 2.5 mm tall clip on bed
    base = _seat(trimesh.creation.box(extents=[40.0, 30.0, 4.0]))
    wall = _seat(trimesh.creation.box(extents=[40.0, 4.0, 25.0])).apply_translation([0.0, -13.0, 0.0])
    clip = _seat(trimesh.creation.box(extents=[22.0, 2.0, 2.5])).apply_translation([31.0, 0.0, 0.0])
    bracket = trimesh.boolean.union([base, wall, clip], engine="manifold")

    stl = tmp_path / "clip_bracket.stl"
    bracket.export(stl)
    rep = check(stl)

    # Passes P001-P007 (including P005 overhang and P006 min_wall >= 1.2 mm!) yet warns on P008
    assert rep.passed is True, rep.to_dict()
    assert rep.by_check["P005"] is True
    assert rep.by_check["P006"] is True
    assert rep.passed_strict is False

    p008_warns = [w for w in rep.warnings if w.rule == "P008" and not w.ok]
    assert len(p008_warns) == 1
    w = p008_warns[0]
    assert w.severity == "warning"
    assert w.tier == 3
    assert w.location is not None
    lx, ly, lz = w.location
    assert 20.0 <= lx <= 42.0
    assert -2.0 <= ly <= 2.0
    assert 0.0 <= lz <= 3.0
    assert "cantilevered clip" in w.message.lower()
    assert "keeper" in w.message.lower() or "gusset" in w.message.lower()

    # Yaw-invariant check: 2.0 x 2.5 x 20 mm clip rotated 35 degrees on bed also caught
    clip20 = _seat(trimesh.creation.box(extents=[20.0, 2.0, 2.5])).apply_translation([30.0, 0.0, 0.0])
    rot_bracket = trimesh.boolean.union([base, wall, clip20], engine="manifold")
    rot_bracket.apply_transform(trimesh.transformations.rotation_matrix(math.radians(35.0), [0, 0, 1]))
    info_rot = analyze_slender_features(rot_bracket)
    assert len(info_rot["cantilevers"]) == 1
    assert info_rot["cantilevers"][0]["ratio"] >= 8.0


def test_P008_no_false_positives_on_normal_parts(tmp_path):
    # 1. Solid 20 mm cube
    cube = _seat(trimesh.creation.box(extents=[20.0, 20.0, 20.0]))
    cube_stl = tmp_path / "cube.stl"
    cube.export(cube_stl)
    rep_cube = check(cube_stl)
    assert rep_cube.passed and rep_cube.passed_strict
    assert not any(w.rule == "P008" and not w.ok for w in rep_cube.warnings)

    # 2. Tall 12x12x60 mm post (P003 brim may or may not warn, but P008 must NOT warn)
    post = _seat(trimesh.creation.box(extents=[12.0, 12.0, 60.0]))
    info_post = analyze_slender_features(post)
    assert info_post["necks"] == [] and info_post["cantilevers"] == []

    # 3. 2-part USB/SD travel case: hollow tray with 2 mm outer walls + 2 mm internal dividers + lid with rails
    outer = _seat(trimesh.creation.box(extents=[100.0, 60.0, 18.0]))
    cavity = trimesh.creation.box(extents=[96.0, 56.0, 16.5]).apply_translation([0.0, 0.0, 10.25])
    tray = trimesh.boolean.difference([outer, cavity], engine="manifold")
    div1 = _seat(trimesh.creation.box(extents=[2.0, 58.0, 16.0])).apply_translation([-16.0, 0.0, 2.0])
    div2 = _seat(trimesh.creation.box(extents=[2.0, 58.0, 16.0])).apply_translation([16.0, 0.0, 2.0])
    div3 = _seat(trimesh.creation.box(extents=[32.0, 2.0, 16.0])).apply_translation([0.0, 0.0, 2.0])
    tray = trimesh.boolean.union([tray, div1, div2, div3], engine="manifold")
    info_tray = analyze_slender_features(tray)
    assert info_tray["necks"] == [] and info_tray["cantilevers"] == [], info_tray

    lid_base = _seat(trimesh.creation.box(extents=[100.0, 60.0, 2.5]))
    rail_l = trimesh.creation.box(extents=[96.0, 2.0, 3.0]).apply_translation([0.0, -27.0, 4.0])
    rail_r = trimesh.creation.box(extents=[96.0, 2.0, 3.0]).apply_translation([0.0, 27.0, 4.0])
    lid = trimesh.boolean.union([lid_base, rail_l, rail_r], engine="manifold")
    info_lid = analyze_slender_features(lid)
    assert info_lid["necks"] == [] and info_lid["cantilevers"] == [], info_lid

    # 4. 4 mm outer-wall tray with 2 mm internal dividers (dividers supported at both ends)
    cavity4 = trimesh.creation.box(extents=[92.0, 52.0, 16.5]).apply_translation([0.0, 0.0, 10.25])
    tray4 = trimesh.boolean.difference([outer, cavity4], engine="manifold")
    tray4 = trimesh.boolean.union([tray4, div1, div2], engine="manifold")
    info_tray4 = analyze_slender_features(tray4)
    assert info_tray4["necks"] == [] and info_tray4["cantilevers"] == [], info_tray4

    # 5. VESA 75x75 plate with 4 M4 holes
    vesa = _seat(trimesh.creation.box(extents=[110.0, 110.0, 6.0]))
    holes = [
        trimesh.creation.cylinder(radius=2.25, height=12.0, sections=32).apply_translation([x, y, 3.0])
        for x in (-37.5, 37.5)
        for y in (-37.5, 37.5)
    ]
    vesa = trimesh.boolean.difference([vesa, *holes], engine="manifold")
    vesa_stl = tmp_path / "vesa.stl"
    vesa.export(vesa_stl)
    rep_vesa = check(vesa_stl)
    assert rep_vesa.passed and rep_vesa.passed_strict
    assert not any(w.rule == "P008" and not w.ok for w in rep_vesa.warnings)

    # 6. Ordinary L-brackets (4 mm and 3.2 mm wall thickness) and cylinder and 45-deg cone tip
    for t in (4.0, 3.2):
        lb = trimesh.boolean.union(
            [
                _seat(trimesh.creation.box(extents=[50.0, 40.0, t])),
                _seat(trimesh.creation.box(extents=[50.0, t, 40.0])).apply_translation([0.0, -20.0 + t / 2.0, 0.0]),
            ],
            engine="manifold",
        )
        info_lb = analyze_slender_features(lb)
        assert info_lb["necks"] == [] and info_lb["cantilevers"] == [], (t, info_lb)

    cyl = _seat(trimesh.creation.cylinder(radius=10.0, height=30.0, sections=48))
    assert analyze_slender_features(cyl)["necks"] == []
    assert analyze_slender_features(cyl)["cantilevers"] == []

    cone = _seat(trimesh.creation.cone(radius=12.0, height=12.0, sections=48))
    info_cone = analyze_slender_features(cone)
    assert info_cone["necks"] == [] and info_cone["cantilevers"] == [], info_cone


# --- 2. Issue #8: sweep_clearance trajectory probe -------------------------


def _make_cradle_and_payload() -> tuple[trimesh.Trimesh, trimesh.Trimesh, list[dict]]:
    """Build a cradle with a front retaining lip at y in [25.8, 30.0], z in [4, 14]
    and a seated payload (40x50x20 mm) clearing the lip by 0.8 mm and floor by 0.5 mm statically."""
    floor = _seat(trimesh.creation.box(extents=[60.0, 60.0, 4.0]))
    front_lip = trimesh.creation.box(extents=[60.0, 4.2, 10.0]).apply_translation([0.0, 27.9, 9.0])
    back_wall = trimesh.creation.box(extents=[60.0, 4.0, 10.0]).apply_translation([0.0, -28.0, 9.0])
    cradle = trimesh.boolean.union([floor, front_lip, back_wall], engine="manifold")

    payload = _seat(trimesh.creation.box(extents=[40.0, 50.0, 20.0]))
    instances = [
        {"file": "cradle.stl", "translate_mm": [0.0, 0.0, 0.0], "rotate_deg": [0.0, 0.0, 0.0]},
        {"file": "payload.stl", "translate_mm": [0.0, 0.0, 4.5], "rotate_deg": [0.0, 0.0, 0.0]},
    ]
    return cradle, payload, instances


def test_sweep_clearance_fails_on_10deg_tilt_collision_while_A001_passes(tmp_path):
    cradle, payload, instances = _make_cradle_and_payload()
    sub = _write_sub(
        tmp_path / "tilt_fail",
        {"cradle.stl": cradle, "payload.stl": payload},
        roles={"cradle.stl": "cradle", "payload.stl": "payload"},
        instances=instances,
    )

    # 10 deg forward tilt-out around the bottom-front edge [0, 25, 4.5] swings the front face into the front lip
    pr = Probe(
        "sweep_clearance",
        "payload",
        {
            "against_roles": ["cradle"],
            "rotate_deg": [-10.0, 0.0, 0.0],
            "pivot_mm": [0.0, 25.0, 4.5],
            "steps": 10,
            "max_overlap_mm3": 0.5,
        },
    )
    rep = check(sub, _brief(probes=(pr,)))
    assert rep.by_check["A001"] is True  # static pose has 0 overlap!
    assert rep.by_check["sweep_clearance"] is False

    sc = next(f for f in rep.findings if f.rule == "sweep_clearance")
    assert not sc.ok
    assert sc.tier == 1
    assert sc.value is not None and sc.value > 0.5
    assert sc.location is not None
    lx, ly, lz = sc.location
    assert -21.0 <= lx <= 21.0
    assert 25.5 <= ly <= 30.5
    assert 4.0 <= lz <= 14.5
    assert "cradle" in sc.message
    assert "t=" in sc.message


def test_sweep_clearance_passes_on_shallow_tilt_and_vertical_lift_and_respects_keeper_and_min_gap(tmp_path):
    cradle, payload, instances = _make_cradle_and_payload()
    sub = _write_sub(
        tmp_path / "tilt_ok",
        {"cradle.stl": cradle, "payload.stl": payload},
        roles={"cradle.stl": "cradle", "payload.stl": "payload"},
        instances=instances,
    )

    # 1. Shallow 3.5 deg tilt-out around bottom-front edge clears the front lip across every step (min gap ~0.22 mm)
    pr_shallow = Probe(
        "sweep_clearance",
        "payload",
        {
            "rotate_deg": [-3.5, 0.0, 0.0],
            "pivot_mm": [0.0, 25.0, 4.5],
            "steps": 12,
            "max_overlap_mm3": 0.5,
        },
    )
    rep_shallow = check(sub, _brief(probes=(pr_shallow,)))
    assert rep_shallow.by_check["A001"] is True
    assert rep_shallow.by_check["sweep_clearance"] is True

    # 2. Pure vertical lift (and combined lift + default centroid pivot rotation) clears cleanly
    pr_lift = Probe(
        "sweep_clearance",
        "payload",
        {"translate_mm": [0.0, 0.0, 25.0], "steps": 10},
    )
    assert check(sub, _brief(probes=(pr_lift,))).by_check["sweep_clearance"] is True

    pr_lift_rot = Probe(
        "sweep_clearance",
        "payload",
        {"translate_mm": [0.0, 0.0, 25.0], "rotate_deg": [-2.0, 0.0, 0.0], "steps": 10},
    )
    assert check(sub, _brief(probes=(pr_lift_rot,))).by_check["sweep_clearance"] is True

    # 3. min_clearance_mm enforcement along the 3.5 deg tilt: 0.1 mm passes, 0.5 mm fails
    pr_gap_ok = Probe(
        "sweep_clearance",
        "payload",
        {"rotate_deg": [-3.5, 0.0, 0.0], "pivot_mm": [0.0, 25.0, 4.5], "steps": 10, "min_clearance_mm": 0.1},
    )
    pr_gap_fail = Probe(
        "sweep_clearance",
        "payload",
        {"rotate_deg": [-3.5, 0.0, 0.0], "pivot_mm": [0.0, 25.0, 4.5], "steps": 10, "min_clearance_mm": 0.5},
    )
    assert check(sub, _brief(probes=(pr_gap_ok,))).by_check["sweep_clearance"] is True
    rep_gap_fail = check(sub, _brief(probes=(pr_gap_fail,)))
    assert rep_gap_fail.by_check["sweep_clearance"] is False
    gap_f = next(f for f in rep_gap_fail.findings if f.rule == "sweep_clearance")
    assert "min gap" in gap_f.message
    assert gap_f.value is not None and gap_f.value < 0.5

    # 4. Removable top keeper: default against_roles (all other roles) collides on vertical lift,
    #    while against_roles=["cradle"] (after removing keeper) passes!
    keeper = _seat(trimesh.creation.box(extents=[50.0, 20.0, 4.0]))
    sub_keep = _write_sub(
        tmp_path / "with_keeper",
        {"cradle.stl": cradle, "payload.stl": payload, "keeper.stl": keeper},
        roles={"cradle.stl": "cradle", "payload.stl": "payload", "keeper.stl": "keeper"},
        instances=instances + [{"file": "keeper.stl", "translate_mm": [0.0, 0.0, 25.5], "rotate_deg": [0.0, 0.0, 0.0]}],
    )
    b_toml = tmp_path / "brief.toml"
    b_toml.write_text(
        'title = "Retained payload"\n'
        'request = "Lift payload vertically"\n'
        'archetype = "structural"\n'
        "[budget]\nmax_pieces = 3\n"
        "[[probes]]\n"
        'type = "sweep_clearance"\n'
        'role = "payload"\n'
        "translate_mm = [0.0, 0.0, 20.0]\n"
        "steps = 10\n",
        encoding="utf-8",
    )
    rep_blocked = check(sub_keep, load_brief(b_toml))
    assert rep_blocked.by_check["A001"] is True
    assert rep_blocked.by_check["sweep_clearance"] is False
    sc_blk = next(f for f in rep_blocked.findings if f.rule == "sweep_clearance")
    assert "keeper" in sc_blk.message

    pr_no_keeper = Probe(
        "sweep_clearance",
        "payload",
        {"against_roles": ["cradle"], "translate_mm": [0.0, 0.0, 20.0], "steps": 10},
    )
    rep_clear = check(sub_keep, _brief(max_pieces=3, probes=(pr_no_keeper,)))
    assert rep_clear.by_check["sweep_clearance"] is True

    # 5. Python API accepts a brief file Path directly without requiring caller to pre-load Brief
    rep_from_path = check(sub_keep, brief=b_toml)
    assert rep_from_path.by_check["sweep_clearance"] is False


def test_P008_no_false_positive_on_flanged_bezel_wall_or_chamfered_edge(tmp_path):
    """Regressions from real-world audit: L-bezel walls (3.2 mm thick on a wide front flange)
    and chamfered outer edges must not trigger P008 cantilevered-clip warnings."""
    def _bx(dx: float, dy: float, dz: float, center: tuple[float, float, float]) -> trimesh.Trimesh:
        m = trimesh.creation.box(extents=[dx, dy, dz])
        m.apply_translation(center)
        return m

    # 1. L-shaped monitor surround quarter: 18 mm wide front bezel flange at Z=0..3 + 3.2 mm wall Z=0..26
    bezel = _seat(
        trimesh.boolean.union(
            [
                _bx(120.0, 18.0, 3.0, (60.0, 9.0, 1.5)),
                _bx(18.0, 90.0, 3.0, (9.0, 45.0, 1.5)),
                _bx(120.0, 3.2, 26.0, (60.0, 1.6, 13.0)),
                _bx(3.2, 90.0, 26.0, (1.6, 45.0, 13.0)),
                _bx(24.0, 24.0, 26.0, (12.0, 12.0, 13.0)),
            ],
            engine="manifold",
        )
    )

    # 2. Thick plate with bottom edge step/bevel
    beveled = _seat(
        trimesh.boolean.union(
            [
                _bx(78.0, 58.0, 1.0, (0.0, 0.0, 0.5)),
                _bx(80.0, 60.0, 10.0, (0.0, 0.0, 6.0)),
            ],
            engine="manifold",
        )
    )

    for name, mesh in (("flanged_bezel", bezel), ("beveled_plate", beveled)):
        sub = _write_sub(tmp_path / name, {f"{name}.stl": mesh})
        rep = check(sub, _brief(max_pieces=1))
        p008_warns = [f for f in rep.findings if f.rule == "P008" and not f.ok]
        assert not p008_warns, f"{name} false-positived P008: {p008_warns}"
