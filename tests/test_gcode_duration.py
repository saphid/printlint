import zipfile

import pytest

from printlint import parse_gcode


@pytest.mark.parametrize("separator", ["; ", "\n; "])
@pytest.mark.parametrize("total_first", [False, True])
def test_job_total_wins_in_either_order(tmp_path, separator, total_first):
    fields = ["model printing time: 1h 7s", "total estimated time: 3m"]
    if total_first:
        fields.reverse()
    path = tmp_path / "part.gcode"
    path.write_text("; " + separator.join(fields))
    assert parse_gcode(path).print_time_s == 180


@pytest.mark.parametrize(("header", "seconds"), [
    ("; model printing time: 55m 31s; total estimated time: 1h 1m 46s", 3706),
    ("; model printing time: 24m 14s; total estimated time: 30m 29s", 1829),
    ("; model printing time: 55m 31s", 3331),
    ("; model printing time: 24m 14s; total estimated time: 0s", 1454),
    ("; model printing time: 27m 35s; total estimated time: 34m 37s", 2077),
    ("; model printing time: 19m 41s; total estimated time: 26m 43s", 1603),
    ("; estimated printing time (normal mode) = 1h 50m 54s", 6654),
    ("; estimated printing time (silent mode) = 2h\n; estimated printing time (normal mode) = 1h 7m 40s", 4060),
    ("; estimated printing time = 1d 5m 0.5s; note: 2h", 86700.5),
    ("; estimated printing time (normal mode) = 4m; estimated printing time (silent mode) = 1h", 240),
    ("; estimated printing time (normal mode) = 4m\n; total estimated time: 5m", 300),
    ("; total estimated time: 3m broken; model printing time: 7s", 7),
    ("; total estimated time: ; model printing time: 5m; total estimated time: 1h", 3600),
    ("; total estimated time: 10s; total estimated time: 2h", 10),
    ("; model printing time: 1m; unrelated: 2h 3s", 60),
    ("; estimated printing time (silent mode) = 5h", None),
    ("; note: total estimated time: 2h", None),
    ("; no estimate", None),
])
def test_plain_estimate(tmp_path, header, seconds):
    path = tmp_path / "part.gcode"
    path.write_text(header)
    assert parse_gcode(path).print_time_s == seconds


@pytest.mark.parametrize("invalid", [
    "", "-1h", "1h 10", "1m 2m", "1..5h", "1e2s", "broken 1m", pytest.param("9" * 10_000 + "s", id="oversized"),
])
def test_malformed_field_cannot_supply_partial_time(tmp_path, invalid):
    path = tmp_path / "part.gcode"
    path.write_text(f"; total estimated time: {invalid}; other time: 3h")
    assert parse_gcode(path).print_time_s is None


def test_numeric_plate_selection_and_total(tmp_path):
    path = tmp_path / "pair.gcode.3mf"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("Metadata/plate_10.gcode", "; model printing time: 24m 14s; total estimated time: 30m 29s")
        archive.writestr("Metadata/plate_2.gcode", "; model printing time: 55m 31s; total estimated time: 1h 1m 46s")
    metrics = parse_gcode(path).to_metrics()
    assert metrics["print_time_s"] == 5535
    assert [(plate["plate_number"], plate["print_time_s"]) for plate in metrics["plates"]] == [(2, 3706), (10, 1829)]
    assert parse_gcode(path, plate=10).print_time_s == 1829
    assert parse_gcode(path, plate=2).print_time_s == 3706


def test_mixed_plate_sources_sum_only_available_estimates(tmp_path):
    path = tmp_path / "mixed.gcode.3mf"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", "; total estimated time: 1m\n; model printing time: 10s")
        archive.writestr("Metadata/plate_2.gcode", "; model printing time: 3m; total estimated time: 4m ?")
        archive.writestr("Metadata/plate_3.gcode", "; model printing time: 7s")
        archive.writestr("Metadata/plate_4.gcode", "; estimated printing time (normal mode) = 2m")
        archive.writestr("Metadata/plate_5.gcode", "; total estimated time: invalid")
        archive.writestr("Metadata/slice_info.config", """<config>
          <plate><metadata key="index" value="2"/><metadata key="prediction" value="250"/></plate>
          <plate><metadata key="index" value="1"/><metadata key="prediction" value="99"/></plate>
        </config>""")
    job = parse_gcode(path)
    assert [plate.print_time_s for plate in job.plates] == [60, 250, 7, 120, None]
    assert job.print_time_s == 437
    assert parse_gcode(path, plate=2).print_time_s == 250
    assert parse_gcode(path, plate=5).print_time_s is None
