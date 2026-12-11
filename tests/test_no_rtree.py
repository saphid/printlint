"""printlint must work where ``rtree`` cannot load (issue #23).

On a clean Windows, rtree's ``spatialindex_c-64.dll`` fails to load because the MSVC C++ runtime is missing.
CI runners have that runtime, so these tests make rtree fail the same way (``OSError`` on import) in a
subprocess and run every main command there.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import manifold3d as m3d
import numpy as np
import trimesh

from printlint.geometry import manifold_to_trimesh, slice_xy_polygon
from printlint.geometry._spatial import BoxIndex

REPO_ROOT = Path(__file__).resolve().parents[1]

# Any import of rtree (or rtree.index) raises the error a clean Windows gives.
_BREAK_RTREE = """
import sys
class _NoRtree:
    def find_spec(self, name, path=None, target=None):
        if name == "rtree" or name.startswith("rtree."):
            raise OSError("could not find or load spatialindex_c-64.dll")
sys.meta_path.insert(0, _NoRtree())
"""

_BRIEF = """\
title = "plate"
request = "plate with four M3 clearance holes"
archetype = "structural"
printer = "a1"
material = "pla"
[[probes]]
type = "hole_pattern"
pitch_mm = [40, 24]
dia_min = 3.0
dia_max = 3.4
"""


def _run(code: str, *, stdin: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUTF8"] = "1"
    return subprocess.run([sys.executable, "-c", _BREAK_RTREE + code], input=stdin, capture_output=True, env=env, timeout=600)


def _cli(*args: str) -> subprocess.CompletedProcess[bytes]:
    return _run(f"from printlint.cli import main; sys.exit(main({list(args)!r}))")


def _models(tmp_path: Path) -> tuple[Path, Path, Path]:
    plate = m3d.Manifold.cube((60, 40, 5))
    bore = m3d.Manifold.cylinder(20, 1.6, 1.6, 48)
    for center_x in (10, 50):
        for center_y in (8, 32):
            plate -= bore.translate((center_x, center_y, -1))
    plate_stl = tmp_path / "plate.stl"
    manifold_to_trimesh(plate).export(plate_stl)
    # A cup with 0.4 mm walls: the thin-wall ray cast (P006) must still run and flag it.
    cup = m3d.Manifold.cube((40, 40, 30)) - m3d.Manifold.cube((39.2, 39.2, 30)).translate((0.4, 0.4, 1))
    cup_stl = tmp_path / "cup.stl"
    manifold_to_trimesh(cup).export(cup_stl)
    brief = tmp_path / "brief.toml"
    brief.write_text(_BRIEF, encoding="utf-8")
    return plate_stl, cup_stl, brief


def test_printlint_leaves_trimesh_index_alone_even_during_slicing():
    proc = _run("""
import types
import trimesh
from trimesh.path import polygons
from shapely.geometry import box

class GuardedModule(types.ModuleType):
    def __setattr__(self, name, value):
        assert name != 'Index', 'printlint must not replace the shared trimesh index'
        super().__setattr__(name, value)

polygons.__class__ = GuardedModule
from printlint.geometry import slice_xy_polygon
from printlint.probes import _holes_along_axis
mesh = trimesh.creation.annulus(r_min=2, r_max=5, height=4)
assert len(slice_xy_polygon(mesh, 0).interiors) == 1
assert len(_holes_along_axis(mesh, 2)) == 1
try:
    polygons.enclosure_tree([box(0, 0, 4, 4), box(1, 1, 2, 2)])
except OSError as error:
    print('blocked:', error)
""")
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert b"blocked: could not find or load spatialindex_c-64.dll" in proc.stdout


def test_section_keeps_nested_islands_and_their_holes():
    mesh = trimesh.util.concatenate([trimesh.creation.box((size, size, 2)) for size in (4, 10, 2, 8)])
    section = slice_xy_polygon(mesh, 0)
    assert section.area == 10**2 - 8**2 + 4**2 - 2**2
    assert sorted(len(shell.interiors) for shell in section.geoms) == [1, 1]


def test_main_commands_run_without_rtree(tmp_path):
    plate, cup, brief = _models(tmp_path)

    proc = _cli("check", str(cup), "--printer", "a1", "--json")
    assert proc.returncode == 1, proc.stderr.decode("utf-8", "replace")
    p006 = [f for f in json.loads(proc.stdout)["findings"] if f["rule"] == "P006"]
    assert p006 and p006[0]["ok"] is False and abs(p006[0]["hint"]["min_thickness_mm"] - 0.4) < 0.01, p006

    # hole_pattern slices the part and needs each section's holes (trimesh's polygon enclosure tree).
    proc = _cli("check", str(plate), "--printer", "a1", "--brief", str(brief), "--json")
    assert proc.returncode in (0, 1), proc.stderr.decode("utf-8", "replace")
    holes = [f for f in json.loads(proc.stdout)["findings"] if f["rule"] == "hole_pattern"]
    assert holes and holes[0]["ok"] is True, holes

    png = tmp_path / "out.png"
    proc = _cli("render", str(cup), "--from-check", "--printer", "a1", "-o", str(png))
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"

    proc = _cli("inspect", str(plate), "--printer", "a1", "--json")
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")

    proc = _cli("orient", str(plate), "--printer", "a1", "--json", "-o", str(tmp_path / "oriented.stl"))
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert (tmp_path / "oriented.stl").is_file()


def test_mcp_initialize_and_tools_list_without_rtree():
    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    wire = "".join(json.dumps(r) + "\n" for r in reqs).encode("utf-8")
    proc = _run("from printlint.mcp_server import serve_stdio; sys.exit(serve_stdio())", stdin=wire)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    resps = {r["id"]: r for r in map(json.loads, proc.stdout.decode("utf-8").splitlines())}
    assert resps[1]["result"]["serverInfo"]["name"] == "printlint"
    assert "printlint_check" in {t["name"] for t in resps[2]["result"]["tools"]}


def test_box_index_matches_brute_force_closed_box_overlap():
    rng = np.random.default_rng(7)
    for dim in (2, 3):
        # Snap to a coarse grid so many boxes touch exactly on a face (closed intervals must count).
        lo = np.round(rng.uniform(-50, 50, (400, dim)))
        hi = lo + np.round(rng.uniform(0, 8, (400, dim)))
        hi[:5] = lo[:5] + 90  # a few very wide boxes
        index = BoxIndex(lo, hi)
        for _ in range(300):
            q_lo = np.round(rng.uniform(-60, 60, dim))
            q_hi = q_lo + np.round(rng.uniform(0, 20, dim))
            expect = np.nonzero(np.all((lo <= q_hi) & (hi >= q_lo), axis=1))[0]
            np.testing.assert_array_equal(index.intersection(np.concatenate((q_lo, q_hi))), expect)
    assert len(BoxIndex(np.zeros((0, 3)), np.zeros((0, 3))).intersection(np.zeros(6))) == 0
