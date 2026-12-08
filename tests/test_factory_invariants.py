"""Factory invariants: rule-catalog parity and deterministic parser fuzzing."""

from __future__ import annotations

import ast
import random
import re
import zipfile
from pathlib import Path

import pytest

from printlint import check, parse_gcode
from printlint.geometry import load_mesh_objects_strict
from printlint.profiles import resolve_profile
from printlint.rules import RULE_CATALOG
from printlint.spec import SpecError

REPO_ROOT = Path(__file__).resolve().parent.parent
_RULE_ID_RE = re.compile(r"^[MPSACG]\d{3}$")


def _collect_emitted_rule_ids() -> set[str]:
    """Scan printlint/ AST for every literal rule ID passed as Finding('<ID>', ...)."""
    emitted: set[str] = set()
    for py_file in sorted((REPO_ROOT / "printlint").rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            fn_name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
            if fn_name != "Finding":
                continue
            first_arg = node.args[0] if node.args else None
            if first_arg is None:
                for kw in node.keywords:
                    if kw.arg == "rule":
                        first_arg = kw.value
                        break
            if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                rid = first_arg.value
                if _RULE_ID_RE.match(rid):
                    emitted.add(rid)
    return emitted


def test_rule_catalog_and_readme_cover_every_emitted_rule():
    """Every non-sentinel rule ID emitted in code must be registered in RULE_CATALOG and documented in README.md."""
    emitted = _collect_emitted_rule_ids()
    # Error sentinels (*000) and rebuild meta-rule (M002, listed in CLI extra) are excluded from RULE_CATALOG
    non_catalog = {rid for rid in emitted if rid.endswith("000") or rid == "M002"}
    expected_in_catalog = emitted - non_catalog

    missing_from_catalog = sorted(expected_in_catalog - set(RULE_CATALOG))
    assert not missing_from_catalog, f"Rule IDs emitted in code but missing from RULE_CATALOG: {missing_from_catalog}"

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    # Every non-G rule ID must appear explicitly in README; G-rules must be covered by range G001–G{max}
    non_g = sorted(r for r in RULE_CATALOG if not r.startswith("G"))
    missing_readme = [r for r in non_g if f"`{r}`" not in readme]
    assert not missing_readme, f"Rules missing from README.md: {missing_readme}"

    g_nums = sorted(int(r[1:]) for r in RULE_CATALOG if r.startswith("G"))
    if g_nums:
        max_g = f"G{g_nums[-1]:03d}"
        assert max_g in readme, f"README.md G-rule range does not mention latest rule {max_g}"


def test_fuzz_3mf_loader_rejects_malformed_archives_cleanly(tmp_path):
    """Deterministic fuzzing of 3MF loader: malformed/hostile inputs raise ValueError/SpecError, never crash."""
    rng = random.Random(20261207)
    bad_payloads: list[tuple[str, bytes | dict[str, bytes]]] = [
        ("not_a_zip.3mf", b"not a zip file at all \x00\xff"),
        ("empty_zip.3mf", {}),
        ("bad_xml.3mf", {"3D/3dmodel.model": b"<model><unclosed"}),
        ("unknown_unit.3mf", {"3D/3dmodel.model": b'<model unit="parsec"><resources/></model>'}),
        (
            "bad_tf.3mf",
            {
                "3D/3dmodel.model": (
                    b'<model unit="millimeter"><resources>'
                    b'<object id="1"><mesh><vertices><vertex x="0" y="0" z="0"/></vertices>'
                    b'<triangles><triangle v1="0" v2="0" v3="0"/></triangles></mesh></object>'
                    b'</resources><build><item objectid="1" transform="1 2 3"/></build></model>'
                )
            },
        ),
        (
            "nan_vertex.3mf",
            {
                "3D/3dmodel.model": (
                    b'<model unit="millimeter"><resources>'
                    b'<object id="1"><mesh><vertices>'
                    b'<vertex x="NaN" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/>'
                    b'</vertices><triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object>'
                    b'</resources><build><item objectid="1"/></build></model>'
                )
            },
        ),
        (
            "oob_tri.3mf",
            {
                "3D/3dmodel.model": (
                    b'<model unit="millimeter"><resources>'
                    b'<object id="1"><mesh><vertices><vertex x="0" y="0" z="0"/></vertices>'
                    b'<triangles><triangle v1="0" v2="1" v3="99"/></triangles></mesh></object>'
                    b'</resources><build><item objectid="1"/></build></model>'
                )
            },
        ),
        (
            "missing_ext_model.3mf",
            {
                "3D/3dmodel.model": (
                    b'<model unit="millimeter" xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">'
                    b'<resources><object id="1"><components><component p:path="/3D/Objects/nope.model" objectid="1"/></components></object></resources>'
                    b'<build><item objectid="1"/></build></model>'
                )
            },
        ),
        (
            "cycle_comp.3mf",
            {
                "3D/3dmodel.model": (
                    b'<model unit="millimeter"><resources>'
                    b'<object id="1"><components><component objectid="2"/></components></object>'
                    b'<object id="2"><components><component objectid="1"/></components></object>'
                    b'</resources><build><item objectid="1"/></build></model>'
                )
            },
        ),
    ]

    n_named = len(bad_payloads)

    # Add 20 randomized malformed XML/mesh mutations
    for i in range(20):
        n_v = rng.randint(0, 6)
        n_t = rng.randint(0, 6)
        v_xml = []
        for _ in range(n_v):
            attrs = [f'x="{rng.choice(["0", "1.5", "nan", "abc", ""])}"']
            if rng.random() > 0.25:
                attrs.append(f'y="{rng.choice(["0", "2.0", "inf"])}"')
            if rng.random() > 0.25:
                attrs.append(f'z="{rng.choice(["0", "-1.0"])}"')
            v_xml.append(f"<vertex {' '.join(attrs)}/>")
        t_xml = []
        for _ in range(n_t):
            v1 = rng.choice(["0", "1", "-1", "99", "bad"])
            v2 = rng.choice(["0", "1", "2"])
            v3 = rng.choice(["0", "2", "3"])
            t_xml.append(f'<triangle v1="{v1}" v2="{v2}" v3="{v3}"/>')
        unit = rng.choice(["millimeter", "inch", "meter", "bogus"])
        xml = (
            f'<model unit="{unit}"><resources><object id="1"><mesh>'
            f'<vertices>{"".join(v_xml)}</vertices><triangles>{"".join(t_xml)}</triangles>'
            f'</mesh></object></resources><build><item objectid="1"/></build></model>'
        ).encode()
        bad_payloads.append((f"fuzz_{i}.3mf", {"3D/3dmodel.model": xml}))

    for idx, (name, payload) in enumerate(bad_payloads):
        p = tmp_path / name
        if isinstance(payload, bytes):
            p.write_bytes(payload)
        else:
            with zipfile.ZipFile(p, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for member, data in payload.items():
                    zf.writestr(member, data)
        if idx < n_named:
            # All named hostile payloads must actively fail validation (never silently accepted)
            with pytest.raises((ValueError, SpecError)):
                load_mesh_objects_strict(p)
        else:
            try:
                load_mesh_objects_strict(p)
            except (ValueError, SpecError, OSError):
                pass


def test_fuzz_gcode_and_3mf_metadata_never_crash(tmp_path):
    """Deterministic fuzzing of G-code & .gcode.3mf parsers across line endings, headers, and metadata."""
    rng = random.Random(20261208)
    prof = resolve_profile("p2s", "pla")

    tokens = [
        "G0 X10 Y20 Z0.2 E1.0 F1200",
        "G1 X.5 Y-.25 E.1",
        "G2 X20 Y20 I5 J0 E1.2",
        "G3 X10 Y10 R-5 E0.8",
        "G28 X Y",
        "G90",
        "G91",
        "M82",
        "M83",
        "M104 S215",
        "M140 S60",
        "M84",
        "T0",
        "T1",
        "T255",
        "T1000",
        "; total filament weight [g] : 12.3, 4.5, bad",
        "; filament_type = PLA;PETG; ;ABS",
        "; nozzle_diameter = 0.4,0.6",
        "; printer_model = Bambu Lab P2S",
        "; FEATURE: Custom",
        "; FEATURE: Outer wall",
        ";TYPE:Support interface",
        ";Z:0.2",
        ";;;;",
        "GARBAGE X Y Z E",
        "G1 XNaN YInf",
    ]
    for i in range(25):
        sep = rng.choice(["\n", "\r\n", "\r"])
        body = sep.join(rng.choices(tokens, k=rng.randint(1, 35)))
        if i % 2 == 0:
            p = tmp_path / f"fuzz_{i}.gcode"
            p.write_text(body, encoding="utf-8")
        else:
            p = tmp_path / f"fuzz_{i}.gcode.3mf"
            slice_xml = rng.choice(
                [
                    b"<not-xml",
                    b'<config><plate><metadata key="printer_model_id" value=""/><filament id="1" used_g="bad"/></plate></config>',
                    b'<config><plate><metadata key="index" value="1"/><metadata key="printer_model_id" value="N7"/></plate></config>',
                ]
            )
            proj_json = rng.choice(
                [
                    b"{bad json",
                    b'{"printer_model": 123, "nozzle_diameter": ["abc"]}',
                    b'{"printer_model": "Bambu Lab P2S", "nozzle_diameter": ["0.4"]}',
                ]
            )
            with zipfile.ZipFile(p, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("Metadata/plate_1.gcode", body)
                zf.writestr("Metadata/slice_info.config", slice_xml)
                zf.writestr("Metadata/project_settings.config", proj_json)
        try:
            parse_gcode(p)
            rep = check(p, printer=prof.printer.name, material=prof.material.name)
            assert isinstance(rep.to_dict(), dict)
        except (ValueError, SpecError, OSError):
            pass


@pytest.mark.parametrize("bad_cap", [float("inf"), float("nan")])
@pytest.mark.parametrize(
    ("target_attr", "kind"),
    [
        ("printlint.gcode.MAX_GCODE_LINES", "gcode"),
        ("printlint.gcode.parser.MAX_GCODE_LINES", "gcode"),
        ("printlint.geometry.MAX_MESH_BYTES", "mesh"),
        ("printlint.geometry.io_3mf.MAX_MESH_BYTES", "mesh"),
    ],
)
def test_non_finite_safety_caps_raise_value_error(tmp_path, monkeypatch, bad_cap, kind, target_attr):
    """Monkeypatching package or submodule safety caps to inf/nan must fail fast with ValueError."""
    monkeypatch.setattr(target_attr, bad_cap)
    if kind == "gcode":
        g = tmp_path / "tiny.gcode"
        g.write_text("G90\nG1 X10 Y10 Z0.2 E1.0\n", encoding="utf-8")
        with pytest.raises(ValueError, match="finite cap"):
            parse_gcode(g)
    else:
        import trimesh

        stl = tmp_path / "tiny.stl"
        trimesh.creation.box(extents=[10.0, 10.0, 10.0]).export(stl)
        with pytest.raises(ValueError, match="finite cap"):
            load_mesh_objects_strict(stl)
