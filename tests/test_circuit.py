import pytest

import circuit


# --- pick_reference_lap -----------------------------------------------------
def test_pick_reference_lap_picks_fastest_clean_lap():
    laps = [
        {"date_start": "2026-06-28T13:00:00Z", "lap_duration": 80.5, "is_pit_out_lap": False},
        {"date_start": "2026-06-28T13:02:00Z", "lap_duration": 70.0, "is_pit_out_lap": True},  # pit-out, excluded
        {"date_start": "2026-06-28T13:04:00Z", "lap_duration": 75.2, "is_pit_out_lap": False},  # fastest clean
    ]
    lap = circuit.pick_reference_lap(laps)
    assert lap["lap_duration"] == 75.2


def test_pick_reference_lap_excludes_laps_without_duration():
    laps = [
        {"date_start": "2026-06-28T13:00:00Z", "lap_duration": None, "is_pit_out_lap": False},
        {"date_start": "2026-06-28T13:02:00Z", "lap_duration": 80.0, "is_pit_out_lap": False},
    ]
    lap = circuit.pick_reference_lap(laps)
    assert lap["lap_duration"] == 80.0


def test_pick_reference_lap_raises_when_no_clean_lap():
    laps = [{"date_start": "2026-06-28T13:00:00Z", "lap_duration": 80.0, "is_pit_out_lap": True}]
    with pytest.raises(ValueError):
        circuit.pick_reference_lap(laps)


def test_pick_reference_lap_raises_on_empty_list():
    with pytest.raises(ValueError):
        circuit.pick_reference_lap([])


# --- filter_points_to_lap ----------------------------------------------------
def test_filter_points_to_lap_keeps_only_in_window_points_sorted():
    points = [
        {"date": "2026-06-28T13:01:30Z", "x": 2, "y": 2},  # inside
        {"date": "2026-06-28T12:59:00Z", "x": -1, "y": -1},  # before
        {"date": "2026-06-28T13:00:00Z", "x": 0, "y": 0},  # exactly at start
        {"date": "2026-06-28T13:05:00Z", "x": 9, "y": 9},  # after
    ]
    result = circuit.filter_points_to_lap(points, "2026-06-28T13:00:00Z", 90)
    assert [p["x"] for p in result] == [0, 2]


def test_filter_points_to_lap_returns_empty_for_no_overlap():
    points = [{"date": "2026-06-28T11:00:00Z", "x": 0, "y": 0}]
    result = circuit.filter_points_to_lap(points, "2026-06-28T13:00:00Z", 90)
    assert result == []


# --- points_to_gcode ----------------------------------------------------------
def _identity_transform(x, y):
    return (float(x), float(y))


def test_points_to_gcode_emits_g1_lines_and_closes_loop():
    points = [{"x": 0, "y": 0}, {"x": 10, "y": 0}, {"x": 10, "y": 10}]
    gcode = circuit.points_to_gcode(points, _identity_transform, feedrate=3000)
    lines = gcode.strip().split("\n")
    assert lines[0] == "G1 X0.00 Y0.00 F3000"
    assert lines[-1] == "G1 X0.00 Y0.00 F3000"  # closed loop returns to first point
    assert len(lines) == 4


def test_points_to_gcode_open_loop_does_not_close():
    points = [{"x": 0, "y": 0}, {"x": 10, "y": 0}]
    gcode = circuit.points_to_gcode(points, _identity_transform, feedrate=3000, closed_loop=False)
    assert len(gcode.strip().split("\n")) == 2


def test_points_to_gcode_skips_points_transform_rejects():
    def reject_second(x, y):
        return None if x == 10 else (float(x), float(y))

    points = [{"x": 0, "y": 0}, {"x": 10, "y": 0}, {"x": 20, "y": 0}]
    gcode = circuit.points_to_gcode(points, reject_second, feedrate=3000, closed_loop=False)
    lines = gcode.strip().split("\n")
    assert len(lines) == 2  # the x=10 point was dropped


def test_points_to_gcode_empty_points_returns_empty_string():
    assert circuit.points_to_gcode([], _identity_transform, feedrate=3000) == ""


# --- circuit_cache_path -------------------------------------------------------
def test_circuit_cache_path_builds_expected_path():
    assert circuit.circuit_cache_path("circuits", 19) == "circuits/19.gcode"


@pytest.mark.parametrize("name, location, expected", [
    ("Yas Marina Circuit", "Yas Marina", "yas-marina-circuit_yas-marina"),
    ("Singapore", "Marina Bay", "singapore_marina-bay"),
    ("Monza", "Monza", "monza"),                      # same words: once
    ("Montreal", "Montréal", "montreal"),             # accents dropped
    ("Interlagos", "São Paulo", "interlagos_sao-paulo"),
    ("Spa-Francorchamps", "Spa-Francorchamps", "spa-francorchamps"),
    (None, None, "70"),                               # no names: the key
    ("", "Yas Marina", "yas-marina"),
])
def test_circuit_files_are_named_after_circuit_and_location(name, location, expected):
    assert circuit.circuit_file_stem(70, name, location) == expected
    assert circuit.circuit_cache_path("circuits", 70, name, location) == "circuits/{}.gcode".format(expected)


# --- build_circuit_gcode orchestration (fixture-backed, not a live client) ---
class FakeOpenF1:
    def __init__(self, past_race=None, laps=None, points=None, past_quali=None):
        self._past_race = past_race
        self._past_quali = past_quali
        self._laps = laps or []
        self._points = points or []
        self.asked = []

    def get_latest_past_race_at_circuit(self, circuit_key, before_utc):
        self.asked.append("Race")
        return self._past_race

    def get_latest_past_session_at_circuit(self, circuit_key, before_utc, session_name):
        self.asked.append(session_name)
        return self._past_quali if session_name == "Qualifying" else self._past_race

    def get_laps(self, session_key, driver_number):
        self.laps_for = session_key
        return self._laps

    def get_location(self, session_key, driver_number):
        return self._points


TABLE_BOUNDS = (0, 5, 0, 5)


def test_build_circuit_gcode_raises_when_no_past_race():
    client = FakeOpenF1(past_race=None)
    with pytest.raises(circuit.CircuitError):
        circuit.build_circuit_gcode(client, 19, 1, None, TABLE_BOUNDS, 0, False, False, 3000)


def test_build_circuit_gcode_raises_when_no_clean_lap():
    client = FakeOpenF1(past_race={"session_key": 1}, laps=[])
    with pytest.raises(circuit.CircuitError):
        circuit.build_circuit_gcode(client, 19, 1, None, TABLE_BOUNDS, 0, False, False, 3000)


def test_build_circuit_gcode_raises_when_no_location_points_in_window():
    client = FakeOpenF1(
        past_race={"session_key": 1},
        laps=[{"date_start": "2026-06-28T13:00:00Z", "lap_duration": 80.0, "is_pit_out_lap": False}],
        points=[],
    )
    with pytest.raises(circuit.CircuitError):
        circuit.build_circuit_gcode(client, 19, 1, None, TABLE_BOUNDS, 0, False, False, 3000)


def test_build_circuit_gcode_happy_path_returns_gcode_text():
    client = FakeOpenF1(
        past_race={"session_key": 1},
        laps=[{"date_start": "2026-06-28T13:00:00Z", "lap_duration": 80.0, "is_pit_out_lap": False}],
        points=[
            {"date": "2026-06-28T13:00:10Z", "x": 0, "y": 0},
            {"date": "2026-06-28T13:00:20Z", "x": 5, "y": 5},
        ],
    )
    gcode = circuit.build_circuit_gcode(client, 19, 1, None, TABLE_BOUNDS, 0, False, False, 3000)
    assert "G1 X0.00 Y0.00 F3000" in gcode


# --- compute_bounds -----------------------------------------------------------
def test_compute_bounds_finds_min_max():
    points = [{"x": 3, "y": -1}, {"x": -2, "y": 5}, {"x": 0, "y": 0}]
    assert circuit.compute_bounds(points) == (-2, 3, -1, 5)


def test_compute_bounds_returns_none_when_no_xy():
    assert circuit.compute_bounds([{"date": "x"}]) is None


# --- make_transform ------------------------------------------------------------
def test_make_transform_maps_corners_into_table_area_with_margin():
    bounds = (0, 10, 0, 10)
    transform_fn = circuit.make_transform(bounds, 0, 100, 0, 100, margin=10, flip_x=False, flip_y=False)
    assert transform_fn(0, 0) == (10, 10)
    assert transform_fn(10, 10) == (90, 90)


def test_make_transform_flip_x_and_flip_y():
    bounds = (0, 10, 0, 10)
    transform_fn = circuit.make_transform(bounds, 0, 100, 0, 100, margin=10, flip_x=True, flip_y=True)
    assert transform_fn(0, 0) == (90, 90)
    assert transform_fn(10, 10) == (10, 10)


def test_make_transform_none_bounds_returns_none_for_any_point():
    transform_fn = circuit.make_transform(None, 0, 100, 0, 100, margin=10, flip_x=False, flip_y=False)
    assert transform_fn(5, 5) is None


def test_make_transform_zero_span_returns_none():
    transform_fn = circuit.make_transform((5, 5, 0, 10), 0, 100, 0, 100, margin=10, flip_x=False, flip_y=False)
    assert transform_fn(5, 5) is None


# --- outline bounds header + clamp (added 2026-12-05) -------------------------
def test_bounds_header_round_trips():
    b = (-1234.5, 8000.0, -300.25, 4100.0)
    text = circuit.bounds_header(b) + "G1 X1.00 Y2.00 F3000\n"
    assert circuit.parse_bounds_header(text) == b


def test_parse_bounds_header_absent_or_bad():
    assert circuit.parse_bounds_header("G1 X1 Y2\n") is None
    assert circuit.parse_bounds_header(circuit.BOUNDS_TAG + "1,2,3\n") is None
    assert circuit.parse_bounds_header(circuit.BOUNDS_TAG + "5,1,0,1\n") is None  # max < min


def test_clamp_to_table():
    assert circuit.clamp_to_table(-5, 250, 0, 200, 0, 200) == (0, 200)
    assert circuit.clamp_to_table(50, 60, 0, 200, 0, 200) == (50, 60)


# --- Grand Prix name beside the outline (added 2026-12-05) ---------------------
import math  # noqa: E402

REAL_TABLE = (0, 370, 0, 400)


def _tall_lap_client():
    """A lap shaped like a tall ellipse (Yas Marina-ish): free strips left and right."""
    points = []
    for i in range(120):
        a = 2 * math.pi * i / 120
        points.append({"date": "2026-06-28T13:00:{:02d}.{:03d}Z".format(10 + i // 4, (i % 4) * 250),
                       "x": 1000 * math.cos(a), "y": 3000 * math.sin(a)})
    return FakeOpenF1(
        past_race={"session_key": 1},
        laps=[{"date_start": "2026-06-28T13:00:00Z", "lap_duration": 80.0, "is_pit_out_lap": False}],
        points=points,
    )


def _g1(gcode):
    out = []
    for line in gcode.splitlines():
        if line.startswith("G1 "):
            x, y = line.split()[1:3]
            out.append((float(x[1:]), float(y[1:])))
    return out


def test_label_is_written_before_an_unchanged_outline():
    plain = circuit.build_circuit_gcode(_tall_lap_client(), 70, 1, None, REAL_TABLE, 10, False, False, 3000)
    notes = []
    labelled = circuit.build_circuit_gcode(_tall_lap_client(), 70, 1, None, REAL_TABLE, 10, False, False, 3000,
                                           label="ABU DHABI GP", report=notes.append)
    header, _, outline = plain.partition("\n")
    lines = labelled.splitlines()
    assert lines[0] == header                                  # live tracking reads the same bounds
    assert circuit.parse_bounds_header(labelled) == circuit.parse_bounds_header(plain)
    assert lines[1] == circuit.LABEL_TAG + "ABU DHABI GP"
    assert labelled.endswith(outline)                           # the outline's moves are untouched
    assert len(_g1(labelled)) > len(_g1(plain)) + 50            # ... after the name
    for x, y in _g1(labelled):
        assert 10 - 1e-6 <= x <= 360 + 1e-6 and 10 - 1e-6 <= y <= 390 + 1e-6
    assert notes and "left strip" in notes[0]


def test_label_that_does_not_fit_is_left_out():
    plain = circuit.build_circuit_gcode(_tall_lap_client(), 70, 1, None, REAL_TABLE, 10, False, False, 3000)
    notes = []
    labelled = circuit.build_circuit_gcode(_tall_lap_client(), 70, 1, None, REAL_TABLE, 10, False, False, 3000,
                                           label="BARCELONA CATALUNYA GRAND PRIX OF SPAIN", report=notes.append)
    assert labelled == plain
    assert "left out" in notes[0]


@pytest.mark.parametrize("head, ours", [
    (circuit.bounds_header((0, 1, 0, 1)) + "G1 X1.00 Y2.00 F3000\n", True),
    ("G1 X159.69 Y55.70 F3000\nG1 X154.01 Y60.33 F3000\n", True),          # 0.1.x outline (4.gcode)
    (";\n; File name: '19'\n; File type: gcode\n;\n", False),             # another tool (19/2.gcode)
    ("G1 F2000\nG1 X191.000 Y200.000\nG1 X191.073 Y200.300\n", False),   # another tool (7.gcode)
    ("", False),
])
def test_is_plugin_outline(head, ours):
    assert circuit.is_plugin_outline(head) is ours


# ---- back home along the edges after an eraser (race day, added 2026-12-06)
TABLE = (0, 370, 0, 400)


@pytest.mark.parametrize("start, moves", [
    ((0.0, 396.0), ["G1 X0.00 Y0.00 F3000"]),                             # wiper_2 ends top-left
    ((367.035, 400.0), ["G1 X0.00 Y400.00 F3000", "G1 X0.00 Y0.00 F3000"]),  # wiper_1 ends top-right
    ((365.0, 100.0), ["G1 X370.00 Y100.00 F3000", "G1 X370.00 Y0.00 F3000", "G1 X0.00 Y0.00 F3000"]),
    ((150.0, 30.0), ["G1 X150.00 Y0.00 F3000", "G1 X0.00 Y0.00 F3000"]),
    ((20.0, 200.0), ["G1 X0.00 Y200.00 F3000", "G1 X0.00 Y0.00 F3000"]),
    ((0.0, 0.0), []),
    ((400.0, -5.0), ["G1 X370.00 Y0.00 F3000", "G1 X0.00 Y0.00 F3000"]),  # outside: clamped first
])
def test_edge_return_moves(start, moves):
    assert circuit.edge_return_moves(start, TABLE, 3000) == moves


def test_edge_return_never_leaves_the_border():
    for start in [(0, 396), (367, 400), (365, 100), (150, 30), (185, 200)]:
        pts = [start] + [tuple(float(w[1:]) for w in m.split()[1:3])
                         for m in circuit.edge_return_moves(start, TABLE, 3000)]
        for (x0, y0), (x1, y1) in zip(pts[1:], pts[2:]):
            assert (x0 == x1 and x0 in (0, 370)) or (y0 == y1 and y0 in (0, 400))


# ---- a circuit back after years: no past race in OpenF1, its qualifying instead
LAP = [{"date_start": "2026-06-28T13:00:00Z", "lap_duration": 80.0, "is_pit_out_lap": False}]
PTS = [{"date": "2026-06-28T13:00:10Z", "x": 0, "y": 0}, {"date": "2026-06-28T13:00:20Z", "x": 5, "y": 5}]


def test_build_falls_back_to_the_latest_qualifying_without_a_past_race():
    client = FakeOpenF1(past_race=None, past_quali={"session_key": 77}, laps=LAP, points=PTS)
    gcode = circuit.build_circuit_gcode(client, 149, 1, None, TABLE_BOUNDS, 0, False, False, 3000)
    assert client.asked == ["Race", "Qualifying"] and client.laps_for == 77
    assert "G1 X0.00 Y0.00 F3000" in gcode


def test_a_past_race_is_preferred_to_qualifying():
    client = FakeOpenF1(past_race={"session_key": 5}, past_quali={"session_key": 77}, laps=LAP, points=PTS)
    circuit.build_circuit_gcode(client, 19, 1, None, TABLE_BOUNDS, 0, False, False, 3000)
    assert client.asked == ["Race"] and client.laps_for == 5


def test_no_race_and_no_qualifying_yet_is_an_error():
    client = FakeOpenF1(past_race=None, past_quali=None)
    with pytest.raises(circuit.CircuitError, match="race or qualifying"):
        circuit.build_circuit_gcode(client, 149, 1, None, TABLE_BOUNDS, 0, False, False, 3000)
