"""The qualified box check reads motion before any preview-path sampling."""

import math

import numpy as np
import pytest
import trimesh

from printlint.design.project import _tray
from printlint.slice import SliceError, _walls
from printlint.slice._evidence import _footprint_angle
from printlint.slice._targets import ModelTargets
from printlint.slice._walls import Tray, WallCoverage


def _mesh(wall=2., top=2.4, angle=0., base=0.):
    mesh = _tray(20, 14, top - wall, wall)
    mesh.apply_transform(trimesh.transformations.rotation_matrix(angle, [0, 0, 1]))
    mesh.apply_translation([18, -12, base])
    mesh.vertices = mesh.vertices.astype(np.float32)
    return mesh


@pytest.mark.parametrize(("top", "last"), [
    (2.5, 12), (8.5, 42), (9.5, 48), (37.5, 188), (150.5, 752), (14.1, 71), (26.7, 134), (9.7, 48),
])
def test_last_slot_uses_the_prepared_top_and_accumulated_midplane(top, last):
    tray = Tray.measure(_mesh(top=top), 1., 0.)
    assert max(dict(tray.layers())) == last


@pytest.mark.parametrize(("base", "last"), [(-2e-7, 48), (-3e-7, 49)])
def test_centering_before_bed_placement_changes_the_last_slot(base, last):
    mesh = _mesh(top=9.7, base=base)
    assert mesh.bounds[1, 2] == float(np.float32(9.7))
    assert max(dict(Tray.measure(mesh, 1., 0.).layers())) == last


@pytest.mark.parametrize(("wall", "top", "first", "last"), [
    (1.2, 26.2, 7, 131), (1.69, 26.69, 9, 133), (1.70, 26.7, 9, 134), (1.70, 9.7, 10, 48),
    (1.71, 9.71, 10, 49), (2., 14.1, 11, 71), (2., 2.5, 11, 12), (2.5, 2.91, 14, 15),
])
def test_open_wall_slots(wall, top, first, last):
    tray = Tray.measure(_mesh(wall, top), 1., 0.)
    assert [k for k, opened in tray.layers() if opened] == list(range(first, last + 1))


# Bead centers for an opening of 20 x 14, 2 mm wall. The cavity paths
# extend past the opening. Reversing a path does not change its projection.
def _outline():
    for face, x, y in (("exterior", 11.775, 8.775), ("cavity", 10.225, 7.225)):
        for sign, side in ((-1, "-"), (1, "+")):
            yield f"{side}X {face}", (sign * x, -y), (sign * x, y)
            yield f"{side}Y {face}", (-x, sign * y), (x, sign * y)


def _check(*, affected=None, cuts=(), angle=0., replace=None, skip=None, shift=0., last=12, z11=2.2):
    mesh = _mesh(angle=angle)
    walls = WallCoverage(mesh, _footprint_angle(mesh))
    reader = ModelTargets(walls=walls)

    def command(line):
        if line.startswith(";"):
            reader.marker(line)
        else:
            reader.command(line.split()[0], line, 1)

    def xy(point, offset=0.):
        x, y = point
        u = 63 + offset + x * math.cos(angle) - y * math.sin(angle)
        v = 81 + y * math.cos(angle) + x * math.sin(angle)
        return f"X{u:.6f} Y{v:.6f}"

    for line in ("G90", "M83", "M104 S215", "M140 S60", "M486 S0", ";TYPE:External perimeter"):
        command(line)
    for k in range(1, last + 1):
        command(f";Z:{k / 5}")
        command(f"G0 Z{z11 if k == 11 else k / 5}")
        if k == skip:
            continue
        for name, start, end in _outline():
            offset = shift if k == 11 else 0.
            command(f"G0 {xy(start, offset)}")
            if name == affected and k == 11:
                for pos, length in cuts:
                    a, b = ((pos, start[1]), (pos + length, start[1])) if "Y" in name else (
                        (start[0], pos), (start[0], pos + length))
                    command(f"G1 {xy(a)} E.1")
                    for line in (replace or "G1 {end}").format(end=xy(b)).splitlines():
                        command(line)
            command(f"G1 {xy(end, offset)} E.1")
    walls.finish()


@pytest.mark.parametrize("face", [name for name, _, _ in _outline()])
@pytest.mark.parametrize("cuts", [[(-3., .15)], [(2., .45)], [(-5., .90)], [(-4., .075), (4., .075)]])
def test_cumulative_loss_on_each_face_is_independent(face, cuts):
    with pytest.raises(SliceError) as caught:
        _check(affected=face, cuts=cuts)
    assert f"layer 11, {face}" in str(caught.value)
    _check(affected=face, cuts=cuts, replace="G1 {end} E.01")


@pytest.mark.parametrize("angle", [0., .29, -.48, math.pi / 2])
def test_registration_preserves_seams_and_uneven_splits_at_yaw(angle):
    _check(angle=angle, affected="+X cavity", cuts=[(-3., .06), (2., .04)])
    with pytest.raises(SliceError, match="layer 11"):
        _check(angle=angle, affected="+X cavity", cuts=[(-3., .06), (2., .041)])
    # A local offset must not be realigned separately on the affected layer.
    with pytest.raises(SliceError, match="layer 11"):
        _check(angle=angle, shift=.35)


@pytest.mark.parametrize("motion", [
    "G1 {end}", "G0 {end}", "G1 {end} E0", "G1 {end} E.0000001", "G1 {end} E-.01", "G1 E.5\nG1 {end}", "; G1 {end} E.1\nG1 {end}",
    ";TYPE:Support material\nG1 {end} E.1\n;TYPE:Perimeter", ";TYPE:Skirt/Brim\nG1 {end} E.1\n;TYPE:Perimeter",
    ";TYPE:Custom\nG1 {end} E.1\n;TYPE:Perimeter", ";WIPE_START\nG1 {end} E.1\n;WIPE_END",
    ";MACHINE_START_GCODE\nG1 {end} E.1\n;MACHINE_START_GCODE_END\n;TYPE:Perimeter",
    ";END_GCODE\nG1 {end} E.1\n;TYPE:Perimeter",
    "M486 S-1\nG1 {end} E.1\nM486 S0", "G2 {end} I1 E.1", "G3 {end} I1 E.1",
])
def test_nonmodel_motion_and_arc_chords_cannot_fill_a_wall(motion):
    with pytest.raises(SliceError, match="layer 11"):
        _check(affected="+Y cavity", cuts=[(-1., 2.)], replace=motion)


@pytest.mark.parametrize("layer", [1, 6, 11, 12])
def test_markers_and_travel_do_not_supply_a_missing_slot(layer):
    with pytest.raises(SliceError, match=rf"layer {layer}\b"):
        _check(skip=layer)


def test_layer_markers_cannot_relocate_actual_deposition():
    with pytest.raises(SliceError, match="layer 11"):
        _check(z11=2.)
    with pytest.raises(SliceError, match="Off-grid"):
        _check(z11=2.22)
    with pytest.raises(SliceError, match="layer 13"):
        _check(last=13)


def test_drift_overlap_and_loss_of_shorter_fragment():
    face = _walls.Face("+Y exterior", 1, 8.55, 9., -11.775, 11.775)
    long = ((-11.715, 8.775), (11.5, 8.774))
    short = ((11.775, 8.775), (11.4, 8.775))
    assert face.uncovered([short, long, long]) == pytest.approx(.06)
    assert face.uncovered([long, long]) == pytest.approx(.335)
    assert face.uncovered([((-11.775, 8.55), (11.775, 9.45))]) == pytest.approx(11.775)
    # Neither a perpendicular crossing nor a touch at the endpoint is coverage.
    tiny = _walls.Face("-X cavity", 0, 0., .45, 0., .08)
    assert tiny.uncovered([((0., 0.), (.45, .08)), ((0., .08), (0., .2))]) is None


@pytest.mark.parametrize("fragment", [0., .001])
def test_tied_floor_needs_more_than_an_outline_or_tiny_fragment(fragment):
    mesh = _mesh(wall=1.7, top=9.7)
    coverage = WallCoverage(mesh, 0.)
    coverage.marker("TYPE:PERIMETER")
    for k in range(1, 49):
        for a, b in [((-11.475, -8.475), (11.475, -8.475)), ((11.475, -8.475), (11.475, 8.475)),
                     ((11.475, 8.475), (-11.475, 8.475)), ((-11.475, 8.475), (-11.475, -8.475))]:
            coverage.deposit((a[0] + 63, a[1] + 81, k / 5), (b[0] + 63, b[1] + 81, k / 5), "G1", {"E": .1}, 1)
        if k == 9 and fragment:
            coverage.deposit((63, 81, 1.8), (63 + fragment, 81, 1.8), "G1", {"E": .001}, 2)
    with pytest.raises(SliceError, match="floor.*layer 9"):
        coverage.finish()


@pytest.mark.parametrize("cap", ["_MAX_LAYER_MOVES", "_MAX_MOVES"])
def test_truncated_evidence_cannot_pass(monkeypatch, cap):
    monkeypatch.setattr(_walls, cap, 7)
    with pytest.raises(SliceError, match="move limit"):
        _check()
