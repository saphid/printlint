"""Self-contained rule, probe, manifest, and profile tests (zero external repo dependencies)."""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
import pytest
import trimesh

from printlint import Brief, check, inspect_target, load_brief, load_submission
from printlint.spec import Probe, SpecError

HERE = Path(__file__).parent
FIX = HERE / "fixtures"


def brief(**kw) -> Brief:
    base = dict(title="t", request="r", archetype="structural")
    base.update(kw)
    return Brief(**base)


def seat(m: trimesh.Trimesh) -> trimesh.Trimesh:
    m.apply_translation([0, 0, -m.bounds[0][2]])
    return m


def write(
    tmp: Path,
    parts: dict[str, trimesh.Trimesh],
    qty: dict[str, int] | None = None,
    fasteners: int | list[dict] = 0,
    instances: list | None = None,
    extra: dict | None = None,
) -> Path:
    tmp.mkdir(parents=True, exist_ok=True)
    for name, m in parts.items():
        m.export(tmp / name)
    if isinstance(fasteners, list):
        f_list = fasteners
    else:
        f_list = [{"spec": "M3x8", "quantity": fasteners}] if fasteners else []
    manifest: dict = {
        "parts": [{"file": n, "quantity": (qty or {}).get(n, 1), **((extra or {}).get(n, {}))} for n in parts],
        "fasteners": f_list,
    }
    if instances is not None:
        manifest["assembly_instances"] = instances
    (tmp / "submission.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp


def checks(root: Path, b: Brief | None, **kw) -> dict[str, bool]:
    return check(root, b, **kw).by_check


def plate(x=60.0, y=40.0, z=4.0) -> trimesh.Trimesh:
    return seat(trimesh.creation.box(extents=[x, y, z]))


# --- Baseline & zero-brief mode --------------------------------------------


def test_clean_plate_passes_everything(tmp_path):
    r = check(write(tmp_path, {"plate.stl": plate()}), brief())
    assert r.passed, r.to_dict()
    assert r.score == 10.0


def test_zero_brief_single_stl_and_inspect(tmp_path):
    stl = tmp_path / "part.stl"
    plate(80, 50, 6).export(stl)
    r = check(stl)
    assert r.passed, r.to_dict()
    assert r.score == 10.0
    info = inspect_target(stl, printer="a1mini", material="pla")
    assert info["kind"] == "mesh"
    assert info["parts"][0]["extents_mm"] == [80.0, 50.0, 6.0]
    assert info["parts"][0]["manifold"] is True


def test_zero_brief_dir_auto_discovers_meshes(tmp_path):
    plate(40, 40, 4).export(tmp_path / "a.stl")
    plate(30, 30, 4).export(tmp_path / "b.stl")
    r = check(tmp_path)
    assert r.passed, r.to_dict()
    assert r.metrics["pieces"] == 2


# --- Manifest & security rules ---------------------------------------------


def test_M000_missing_manifest(tmp_path):
    tmp_path.joinpath("x.stl").write_text("")
    assert checks(tmp_path, brief()) == {"M000": False}


def test_M001_listed_file_missing(tmp_path):
    root = write(tmp_path, {"plate.stl": plate()})
    (root / "plate.stl").unlink()
    assert checks(root, brief())["M001"] is False


def test_M003_undeclared_mesh_warns(tmp_path):
    root = write(tmp_path, {"plate.stl": plate()})
    plate(20, 20, 4).export(root / "sneaky_extra.stl")
    rep = check(root, brief())
    assert rep.passed  # warning only by default
    assert any(w.rule == "M003" and not w.ok for w in rep.warnings)
    assert not rep.passed_strict


def test_manifest_rejects_path_traversal_and_symlinks(tmp_path):
    outside = tmp_path / "outside.stl"
    plate().export(outside)
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "submission.json").write_text(json.dumps({"parts": [{"file": "../outside.stl", "quantity": 1}]}))
    with pytest.raises(SpecError):
        load_submission(sub)

    (sub / "link.stl").symlink_to(outside)
    (sub / "submission.json").write_text(json.dumps({"parts": [{"file": "link.stl", "quantity": 1}]}))
    with pytest.raises(SpecError):
        load_submission(sub)


# --- Printability rules (P001-P007) ----------------------------------------


def test_P001_open_mesh(tmp_path):
    m = plate()
    m.update_faces(m.face_normals[:, 2] < 0.99)
    assert checks(write(tmp_path, {"open.stl": m}), brief())["P001"] is False


def test_P002_yaw_aware_bed_fit(tmp_path):
    # 300 x 40 mm bar fits a 256 x 256 bed diagonally at 45 deg ((300+40)/sqrt(2) = 240.4 mm <= 256)
    assert checks(write(tmp_path / "diag", {"bar.stl": plate(300, 40, 4)}), brief())["P002"] is True
    # 350 x 40 mm bar cannot fit at any yaw ((350+40)/sqrt(2) = 275.8 mm > 256)
    assert checks(write(tmp_path / "big", {"big.stl": plate(350, 40, 4)}), brief())["P002"] is False


def test_P003_floating_and_slender_warning(tmp_path):
    m = plate()
    m.apply_translation([0, 0, 2.0])
    assert checks(write(tmp_path / "float", {"float.stl": m}), brief())["P003"] is False

    # Tall slender tower (12x12x120 mm) passes hard P003 but triggers brim warning
    tower = plate(12, 12, 120)
    rep = check(write(tmp_path / "tower", {"t.stl": tower}), brief())
    assert rep.by_check["P003"] is True
    assert any(w.rule == "P003" and not w.ok for w in rep.warnings)


def test_P004_bodies_and_floating_component(tmp_path):
    two = trimesh.util.concatenate([plate(), plate().apply_translation([0, 60, 0])])
    assert checks(write(tmp_path / "a", {"two.stl": two}), brief())["P004"] is False
    ok = write(tmp_path / "b", {"two.stl": two}, extra={"two.stl": {"bodies": 2}})
    assert checks(ok, brief())["P004"] is True
    # Floating second component fails P004 even if bodies=2 is declared!
    floating = trimesh.util.concatenate([plate(), plate().apply_translation([0, 60, 10])])
    bad = write(tmp_path / "c", {"f.stl": floating}, extra={"f.stl": {"bodies": 2}})
    assert checks(bad, brief())["P004"] is False


def test_P005_cantilever_fails_even_when_narrow_and_rotated_bridge_passes(tmp_path):
    # Narrow 4.5 mm cantilevered shelf (length 30 mm -> 135 mm^2) has support on ONE side only -> MUST FAIL
    post = seat(trimesh.creation.box(extents=[10, 30, 30]))
    cant = trimesh.creation.box(extents=[4.5, 30, 3]).apply_translation([7.25, 0, 28.5])
    shelf = trimesh.boolean.union([post, cant], engine="manifold")
    rep_shelf = check(write(tmp_path / "cant", {"c.stl": shelf}), brief())
    assert rep_shelf.by_check["P005"] is False
    p005_f = next(f for f in rep_shelf.findings if f.rule == "P005")
    assert p005_f.location is not None

    # True two-sided bridge (8 mm clear span) rotated 45 deg on bed -> MUST PASS
    a = seat(trimesh.creation.box(extents=[10, 14, 20])).apply_translation([-9, 0, 0])
    b = seat(trimesh.creation.box(extents=[10, 14, 20])).apply_translation([9, 0, 0])
    bar = trimesh.creation.box(extents=[28, 14, 4]).apply_translation([0, 0, 22])
    bridge = trimesh.boolean.union([a, b, bar], engine="manifold")
    bridge.apply_transform(trimesh.transformations.rotation_matrix(math.radians(45), [0, 0, 1]))
    assert checks(write(tmp_path / "bridge", {"b.stl": bridge}), brief())["P005"] is True

    # With supports=True, cantilever downgrades from error to warning
    rep_sup = check(write(tmp_path / "sup", {"c.stl": shelf}), brief(supports=True))
    assert rep_sup.passed
    assert any(w.rule == "P005" and not w.ok for w in rep_sup.warnings)


def test_P006_thin_wall_with_location(tmp_path):
    rep = check(write(tmp_path, {"foil.stl": plate(60, 40, 0.8)}), brief())
    assert rep.by_check["P006"] is False
    p006 = next(f for f in rep.findings if f.rule == "P006")
    assert p006.location is not None


def test_P007_mid_air_stalactite_island_detected(tmp_path):
    # Connected arch with a downward-pointing stalactite hanging in mid-air (starts at z=10, hangs down from z=25)
    post = seat(trimesh.creation.box(extents=[12, 12, 30]))
    arm = trimesh.creation.box(extents=[40, 12, 5]).apply_translation([20, 0, 27.5])
    drop = trimesh.creation.box(extents=[8, 8, 18]).apply_translation([35, 0, 16])
    hook = trimesh.boolean.union([post, arm, drop], engine="manifold")
    rep = check(write(tmp_path, {"hook.stl": hook}), brief(max_overhang_mm2=5000.0))
    assert rep.by_check["P007"] is False
    p007 = next(f for f in rep.findings if f.rule == "P007")
    assert p007.location is not None


# --- Simplicity budgets (S001-S003) ----------------------------------------


def test_S001_piece_budget(tmp_path):
    root = write(tmp_path, {"plate.stl": plate()}, qty={"plate.stl": 5})
    assert checks(root, brief(max_pieces=4))["S001"] is False
    assert checks(root, brief(max_pieces=5))["S001"] is True


def test_S002_mass_budget_defaults_to_fraction_of_held_mass(tmp_path):
    root = write(tmp_path, {"slab.stl": plate(200, 200, 20)})
    assert checks(root, brief(held_mass_kg=1.0))["S002"] is False
    assert checks(root, brief(max_mass_g=2000))["S002"] is True


def test_S003_fastener_budget_primary_vs_all(tmp_path):
    root = write(tmp_path / "many", {"plate.stl": plate()}, fasteners=30)
    assert checks(root, brief(max_fasteners=8))["S003"] is False

    # 8 screws + 8 nuts + 8 washers: primary mode counts 8 (PASS), all mode counts 24 (FAIL)
    hw = [
        {"spec": "M4x10 socket head screw", "quantity": 8},
        {"spec": "M4 hex nut", "quantity": 8},
        {"spec": "M4 flat washer", "quantity": 8},
    ]
    root_hw = write(tmp_path / "hw", {"plate.stl": plate()}, fasteners=hw)
    assert checks(root_hw, brief(max_fasteners=8, fastener_mode="primary"))["S003"] is True
    assert checks(root_hw, brief(max_fasteners=8, fastener_mode="all"))["S003"] is False


# --- Assembly & stability (A001, A002, C001) -------------------------------


def test_A001_and_A002_assembly_collision_and_engagement(tmp_path):
    inst = [{"file": "p.stl", "translate_mm": [0, 0, 0]}, {"file": "p.stl", "translate_mm": [10, 0, 0]}]
    assert checks(write(tmp_path / "hit", {"p.stl": plate()}, qty={"p.stl": 2}, instances=inst), brief())["A001"] is False

    # Disconnected parts 20 mm apart pass A001 (no overlap) but warn on A002 (disconnected)
    inst_far = [{"file": "p.stl", "translate_mm": [0, 0, 0]}, {"file": "p.stl", "translate_mm": [80, 0, 0]}]
    rep_far = check(write(tmp_path / "far", {"p.stl": plate()}, qty={"p.stl": 2}, instances=inst_far), brief())
    assert rep_far.by_check["A001"] is True
    assert any(w.rule == "A002" and not w.ok for w in rep_far.warnings)


def test_C001_stability_held_mass_and_use_orientation(tmp_path):
    stem = seat(trimesh.creation.box(extents=[30, 30, 5]))
    arm = trimesh.creation.box(extents=[120, 10, 10]).apply_translation([60, 0, 10])
    t = trimesh.boolean.union([stem, arm], engine="manifold")
    assert checks(write(tmp_path / "tip", {"t.stl": t}), brief(free_standing=True))["C001"] is False

    # Offset hook stands upright empty, tips with 0.35 kg held mass
    base = seat(trimesh.creation.box(extents=[80, 80, 6]))
    post = trimesh.creation.box(extents=[10, 10, 240]).apply_translation([0, 0, 126])
    arm2 = trimesh.creation.box(extents=[90, 10, 10]).apply_translation([45, 0, 241])
    stand = trimesh.boolean.union([base, post, arm2], engine="manifold")
    root = write(tmp_path / "stand", {"s.stl": stand})
    assert checks(root, brief(free_standing=True))["C001"] is True
    assert checks(root, brief(free_standing=True, held_mass_kg=0.35))["C001"] is False

    # Part printed flat on its side (X-axis = height when upright), checked with use_rotate_deg=[0, -90, 0]
    sideways = seat(trimesh.creation.box(extents=[100, 80, 80]))
    root_sw = write(tmp_path / "sideways", {"s.stl": sideways})
    assert checks(root_sw, brief(free_standing=True, use_rotate_deg=(0.0, -90.0, 0.0)))["C001"] is True


# --- Probes (hole_pattern, dims, top_rest, curved_face, cavity, clearance) -


def _vesa_plate(recess_depth: float, mixed_sides: bool = False) -> trimesh.Trimesh:
    p = plate(110, 110, 6)
    coords = [(-37.5, -37.5), (-37.5, 37.5), (37.5, -37.5), (37.5, 37.5)]
    for idx, (x, y) in enumerate(coords):
        cuts = [trimesh.creation.cylinder(radius=2.25, height=20, sections=48).apply_translation([x, y, 3.0])]
        if recess_depth:
            z_pos = 6.0 if (mixed_sides and idx >= 2) else 0.0
            cuts.append(trimesh.creation.cylinder(radius=4.25, height=2 * recess_depth, sections=48).apply_translation([x, y, z_pos]))
        p = trimesh.boolean.difference([p, *cuts], engine="manifold")
    return p


def test_hole_pattern_and_same_face_head_recess(tmp_path):
    pr = Probe("hole_pattern", None, {"pitch_mm": [75, 75], "dia_min": 4.2, "dia_max": 5.0,
                                      "recess_dia_min": 8.0, "recess_depth_min": 2.5})
    assert checks(write(tmp_path / "flat", {"p.stl": _vesa_plate(0)}), brief(probes=(pr,)))["head_recess"] is False
    assert checks(write(tmp_path / "rec", {"p.stl": _vesa_plate(3.0)}), brief(probes=(pr,)))["head_recess"] is True
    # 2 recesses on bottom + 2 on top MUST FAIL same-face check!
    assert checks(write(tmp_path / "mix", {"p.stl": _vesa_plate(3.0, mixed_sides=True)}), brief(probes=(pr,)))["head_recess"] is False


def test_hole_pattern_in_flange_of_tall_bracket(tmp_path):
    # Base flange 110x110x5 with VESA 75x75 holes PLUS a 35 mm tall side wall (total Z = 40 mm)
    base = _vesa_plate(0)
    wall = seat(trimesh.creation.box(extents=[110, 8, 40])).apply_translation([0, 51, 0])
    bracket = trimesh.boolean.union([base, wall], engine="manifold")
    pr = Probe("hole_pattern", None, {"pitch_mm": [75, 75], "dia_min": 4.2, "dia_max": 5.0})
    assert checks(write(tmp_path, {"b.stl": bracket}), brief(probes=(pr,)))["hole_pattern"] is True


def test_dims_probe_sorted_and_axis_specific(tmp_path):
    root = write(tmp_path, {"p.stl": plate(240, 80, 6)})
    ok_sorted = Probe("dims", None, {"min_dims_mm": [4, 60, 220], "max_dims_mm": [10, 100, 260]})
    fail_z = Probe("dims", None, {"min_z_mm": 220})
    assert checks(root, brief(probes=(ok_sorted,)))["dims"] is True
    assert checks(root, brief(probes=(fail_z,)))["dims"] is False


def test_top_rest_probe(tmp_path):
    pr = Probe("top_rest", None, {"min_len_mm": 70, "min_width_mm": 30})
    base = seat(trimesh.creation.box(extents=[100, 100, 6]))
    post = trimesh.creation.box(extents=[20, 20, 220]).apply_translation([0, 0, 116])
    bar = trimesh.creation.box(extents=[90, 15, 8]).apply_translation([0, 0, 230])
    flat = trimesh.boolean.union([base, post, bar], engine="manifold")
    assert checks(write(tmp_path / "bar", {"s.stl": flat}), brief(probes=(pr,)))["top_rest"] is False

    saddle = trimesh.creation.cylinder(radius=80, height=40, sections=96)
    saddle.apply_transform(trimesh.transformations.rotation_matrix(np.pi / 2, [1, 0, 0]))
    saddle.apply_translation([0, 0, 156])
    curved = trimesh.boolean.union([base, post, saddle], engine="manifold")
    assert checks(write(tmp_path / "saddle", {"s.stl": curved}), brief(probes=(pr,)))["top_rest"] is True


def test_curved_face_probe(tmp_path):
    # Flat slab fails R=500 mm curved_face probe; cylindrical-top slab passes
    pr = Probe("curved_face", None, {"face": "+z", "bend_axis": "x", "radius_mm": 500.0, "min_sagitta_mm": 0.5})
    assert checks(write(tmp_path / "flat", {"p.stl": plate(100, 40, 10)}), brief(probes=(pr,)))["curved_face"] is False

    # Construct a convex curved top face of radius 500 mm across X in [-50, 50]
    slab = trimesh.creation.box(extents=[100, 40, 20])
    cyl = trimesh.creation.cylinder(radius=500.0, height=60.0, sections=256)
    cyl.apply_transform(trimesh.transformations.rotation_matrix(np.pi / 2, [1, 0, 0]))
    cyl.apply_translation([0, 0, -490.0])  # top apex at z=+10, drops ~2.5 mm at x=±50
    curved = seat(trimesh.boolean.intersection([slab, cyl], engine="manifold"))
    assert checks(write(tmp_path / "curv", {"p.stl": curved}), brief(probes=(pr,)))["curved_face"] is True


def test_cavity_probe(tmp_path):
    outer = seat(trimesh.creation.box(extents=[60, 40, 20]))
    cut = trimesh.creation.box(extents=[50, 30, 18]).apply_translation([0, 0, 12])
    box = trimesh.boolean.difference([outer, cut], engine="manifold")
    pr = Probe("cavity", None, {"min_size_mm": [28, 46, 14]})
    assert checks(write(tmp_path / "box", {"b.stl": box}), brief(probes=(pr,)))["cavity"] is True
    assert checks(write(tmp_path / "solid", {"s.stl": outer}), brief(probes=(pr,)))["cavity"] is False


def test_clearance_probe(tmp_path):
    # Two PIP bars with 0.35 mm gap pass; 0.05 mm gap fails
    a = plate(20, 10, 5)
    b_ok = plate(20, 10, 5).apply_translation([20.35, 0, 0])
    b_tight = plate(20, 10, 5).apply_translation([20.05, 0, 0])
    pr = Probe("clearance", None, {"min_mm": 0.2, "max_mm": 0.6})
    ok_dir = write(tmp_path / "ok", {"p.stl": trimesh.util.concatenate([a, b_ok])}, extra={"p.stl": {"bodies": 2}})
    bad_dir = write(tmp_path / "bad", {"p.stl": trimesh.util.concatenate([a, b_tight])}, extra={"p.stl": {"bodies": 2}})
    assert checks(ok_dir, brief(probes=(pr,)))["clearance"] is True
    assert checks(bad_dir, brief(probes=(pr,)))["clearance"] is False


# --- Rebuild & multi-file source support (M002) ----------------------------


def test_M002_rebuild_detects_stale_stl_and_supports_helper_modules(tmp_path):
    root = write(tmp_path / "stale", {"plate.stl": plate()})
    (root / "model.py").write_text(
        "import trimesh\nm=trimesh.creation.box(extents=[60,40,8]);m.apply_translation([0,0,4]);m.export('plate.stl')\n"
    )
    assert checks(root, brief(), do_rebuild=True)["M002"] is False

    # Multi-file CAD project (model.py imports helper.py) succeeds
    root_ok = write(tmp_path / "multi", {"plate.stl": plate(60, 40, 4)})
    (root_ok / "helper.py").write_text("DIMS = [60, 40, 4]\n")
    (root_ok / "model.py").write_text(
        "import trimesh, helper\nm=trimesh.creation.box(extents=helper.DIMS);m.apply_translation([0,0,2]);m.export('plate.stl')\n"
    )
    assert checks(root_ok, brief(), do_rebuild=True)["M002"] is True


def test_M002_declared_output_in_subdir_with_uppercase_suffix_must_be_regenerated(tmp_path):
    """Behaviour change vs v0.4.0: `out/Body.STL` survived the case-sensitive sandbox filter and was compared
    against itself; declared outputs are now always cleared, so a no-op model.py fails M002."""
    root = tmp_path / "proj"
    (root / "out").mkdir(parents=True)
    plate(60, 40, 4).export(root / "out" / "Body.STL", file_type="stl")
    (root / "submission.json").write_text(json.dumps({"parts": [{"file": "out/Body.STL"}]}))
    (root / "model.py").write_text("print('no-op')\n")
    assert checks(root, brief(), do_rebuild=True)["M002"] is False

    (root / "model.py").write_text(
        "import trimesh\nm=trimesh.creation.box(extents=[60,40,4]);m.apply_translation([0,0,2]);m.export('out/Body.STL')\n"
    )
    assert checks(root, brief(), do_rebuild=True)["M002"] is True


# --- Typed specs & real fixture regressions --------------------------------


def test_brief_rejects_unknown_material(tmp_path):
    p = tmp_path / "b.toml"
    p.write_text('title="t"\nrequest="r"\narchetype="structural"\nmaterial="wood"\n')
    with pytest.raises(SpecError):
        load_brief(p)


def test_submission_rejects_zero_quantity(tmp_path):
    write(tmp_path, {"plate.stl": plate()}, qty={"plate.stl": 0})
    with pytest.raises(SpecError):
        load_submission(tmp_path)


def test_real_print_in_place_hinge_passes_when_declared():
    r = check(FIX / "pip_hinge_clip", load_brief(FIX / "pip_hinge_clip" / "brief.toml"))
    assert r.passed, [f for f in r.findings if not f.ok]


def test_real_blocky_owl_control_fails():
    r = check(FIX / "blocky_owl", load_brief(FIX / "blocky_owl" / "brief.toml"))
    assert not r.passed


def test_overbuilt_vs_slim_mount_budget_regression(tmp_path):
    """Self-contained regression mirroring the 33-piece overbuilt mount vs slim 2-piece mount."""
    b = Brief(
        title="Fridge mount",
        request="Mount a 1.07 kg screen",
        archetype="structural",
        held_mass_kg=1.07,
        max_pieces=3,
        max_mass_g=150.0,
        max_fasteners=8,
    )
    # Overbuilt: 33 heavy printed pieces -> fails S001 and S002
    over = write(tmp_path / "over", {"block.stl": plate(120, 80, 12)}, qty={"block.stl": 33}, fasteners=40)
    c_over = checks(over, b)
    assert c_over["S001"] is False and c_over["S002"] is False and c_over["S003"] is False

    # Slim: 2 light mated pieces -> passes everything
    p1 = plate(110, 110, 5)
    p2 = plate(110, 30, 5)
    inst = [
        {"file": "vesa.stl", "translate_mm": [0, 0, 0]},
        {"file": "rail.stl", "translate_mm": [0, 0, 5.2]},
    ]
    slim = write(tmp_path / "slim", {"vesa.stl": p1, "rail.stl": p2}, fasteners=4, instances=inst)
    r_slim = check(slim, b)
    assert r_slim.passed, [f for f in r_slim.findings if not f.ok]


# --- Adversarial review regression tests (R2, R3, R5, R7, R8, R9, R11, R17) -


def test_R3_mushroom_cap_overhang_not_exempted_as_bridge(tmp_path):
    post = seat(trimesh.creation.box(extents=[6, 6, 20]))
    cap = trimesh.creation.box(extents=[15, 15, 3]).apply_translation([0, 0, 21.5])
    mush = trimesh.boolean.union([post, cap], engine="manifold")
    assert checks(write(tmp_path, {"m.stl": mush}), brief())["P005"] is False


def test_R5_shallow_dimple_fails_deep_cavity_probe(tmp_path):
    block = seat(trimesh.creation.box(extents=[80, 80, 100]))
    dimple = trimesh.creation.box(extents=[50, 50, 4]).apply_translation([0, 0, 100])  # only 2 mm deep
    part = trimesh.boolean.difference([block, dimple], engine="manifold")
    pr = Probe("cavity", None, {"min_size_mm": [40, 40, 12]})
    assert checks(write(tmp_path, {"d.stl": part}), brief(probes=(pr,)))["cavity"] is False


def test_R7_nan_vertex_fails_M001_cleanly(tmp_path):
    m = plate()
    m.vertices[0] = [np.nan, 0.0, 0.0]
    root = write(tmp_path, {"bad.stl": m})
    rep = check(root, brief())
    assert rep.by_check["M001"] is False


def test_R8_exact_localized_boss_clearance_via_manifold_min_gap(tmp_path):
    a = seat(trimesh.creation.box(extents=[150, 100, 20]))
    boss = seat(trimesh.creation.box(extents=[10, 10, 10])).apply_translation([75 + 5, 0, 0])
    part_a = trimesh.boolean.union([a, boss], engine="manifold")
    part_b = seat(trimesh.creation.box(extents=[150, 100, 20])).apply_translation([75 + 10 + 0.25 + 75, 0, 0])
    pr = Probe("clearance", None, {"min_mm": 0.2, "max_mm": 0.4})
    root = write(
        tmp_path,
        {"pair.stl": trimesh.util.concatenate([part_a, part_b])},
        extra={"pair.stl": {"bodies": 2}},
    )
    rep = check(root, brief(probes=(pr,)))
    assert rep.by_check["clearance"] is True


def test_R9_rotated_hole_pattern_passes(tmp_path):
    p = _vesa_plate(0)
    p.apply_transform(trimesh.transformations.rotation_matrix(math.radians(30), [0, 0, 1]))
    pr = Probe("hole_pattern", None, {"pitch_mm": [75, 75], "dia_min": 4.2, "dia_max": 5.0})
    assert checks(write(tmp_path, {"rot.stl": p}), brief(probes=(pr,)))["hole_pattern"] is True


def test_R11_three_part_assembly_detects_disconnected_third_part(tmp_path):
    p = plate(20, 20, 5)
    inst = [
        {"file": "p.stl", "translate_mm": [0, 0, 0]},
        {"file": "p.stl", "translate_mm": [20.2, 0, 0]},
        {"file": "p.stl", "translate_mm": [90, 0, 0]},
        {"file": "p.stl", "translate_mm": [110.2, 0, 0]},
    ]
    rep = check(write(tmp_path, {"p.stl": p}, qty={"p.stl": 4}, instances=inst), brief(max_pieces=4))
    a002 = next(w for w in rep.warnings if w.rule == "A002")
    assert not a002.ok and a002.value is not None and a002.value > 40.0


def test_R2_custom_profile_name_and_brief_overrides(tmp_path):
    prof_toml = tmp_path / "custom.toml"
    prof_toml.write_text(
        '[printer]\nbase = "p1s"\nname = "my_custom_corexy"\nbed_mm = [300, 300, 300]\n'
        '[material]\nbase = "pla"\nname = "my_matte_pla"\ndensity_g_cm3 = 1.20\n',
        encoding="utf-8",
    )
    stl = tmp_path / "big.stl"
    plate(270, 270, 5).export(stl)
    rep = check(stl, profile_file=prof_toml)
    assert rep.passed, rep.to_dict()
    assert rep.metrics["profile"]["printer"] == "my_custom_corexy"
    info = inspect_target(stl, profile_file=prof_toml)
    assert info["profile"]["material"] == "my_matte_pla"

    # --supports override merges cleanly with brief
    post = seat(trimesh.creation.box(extents=[10, 30, 30]))
    cant = trimesh.creation.box(extents=[4.5, 30, 3]).apply_translation([7.25, 0, 28.5])
    shelf = trimesh.boolean.union([post, cant], engine="manifold")
    rep_sup = check(write(tmp_path / "b", {"s.stl": shelf}), brief(supports=False), supports=True)
    assert rep_sup.passed


def test_R17_fastener_word_boundaries(tmp_path):
    hw = [
        {"spec": "M4x10 screw", "quantity": 4},
        {"spec": "M4 clamping nut", "quantity": 4},
        {"spec": "M4 clamping washer", "quantity": 4},
    ]
    root = write(tmp_path, {"p.stl": plate()}, fasteners=hw)
    assert checks(root, brief(max_fasteners=4, fastener_mode="primary"))["S003"] is True


@pytest.mark.skipif(not hasattr(__import__("os"), "geteuid") or __import__("os").geteuid() == 0, reason="needs non-root POSIX")
def test_M002_unremovable_declared_output_is_a_finding_not_a_crash(tmp_path):
    root = tmp_path / "proj"
    (root / "ro").mkdir(parents=True)
    plate().export(root / "ro" / "part.STL", file_type="stl")
    (root / "submission.json").write_text(json.dumps({"parts": [{"file": "ro/part.STL"}]}))
    (root / "model.py").write_text("print('no-op')\n")
    (root / "ro").chmod(0o555)
    try:
        rep = check(root, brief(), do_rebuild=True)
    finally:
        (root / "ro").chmod(0o755)
    m002 = [f for f in rep.findings if f.rule == "M002"]
    assert len(m002) == 1 and m002[0].ok is False and "cannot clear declared output" in m002[0].message
