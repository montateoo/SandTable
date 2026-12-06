"""The Grand Prix name written beside the circuit outline (added 2026-12-05)."""
import math

import pytest

import lettering
from lettering import CAP, GLYPHS

AREA = (10.0, 360.0, 10.0, 390.0)  # the real table (0-370 x 0-400) minus the 10 mm margin
GAP = 12.0


def _box(x0, x1, y0, y1, n=60):
    """A rectangular 'outline', its corners and points along its sides, closed lap without repeat."""
    pts = []
    for i in range(n):
        pts.append((x0 + (x1 - x0) * i / n, y0))
    for i in range(n):
        pts.append((x1, y0 + (y1 - y0) * i / n))
    for i in range(n):
        pts.append((x1 - (x1 - x0) * i / n, y1))
    for i in range(n):
        pts.append((x0, y1 - (y1 - y0) * i / n))
    return pts


def _extent(points):
    xs, ys = zip(*points)
    return min(xs), max(xs), min(ys), max(ys)


# --- gp_label -------------------------------------------------------------------
@pytest.mark.parametrize("meeting_name, label", [
    ("Abu Dhabi Grand Prix", "ABU DHABI GP"),
    ("São Paulo Grand Prix", "SAO PAULO GP"),
    ("Barcelona-Catalunya Grand Prix", "BARCELONA CATALUNYA GP"),
    ("Mexico City Grand Prix", "MEXICO CITY GP"),
    ("Grand  prix of 70", "GP OF 70"),
    ("British Grand Prix ", "BRITISH GP"),
    ("", None),
    (None, None),
    ("!?", None),
])
def test_gp_label(meeting_name, label):
    assert lettering.gp_label(meeting_name) == label


# --- the font --------------------------------------------------------------------
def test_every_glyph_starts_and_ends_on_the_baseline_inside_its_cell():
    for ch, (advance, path) in GLYPHS.items():
        assert path[0][1] == 0 and path[-1][1] == 0, ch
        for x, y in path:
            assert -0.5 <= y <= CAP, ch
            assert -0.5 <= x <= advance + 0.5, ch


def test_text_is_one_path_and_glyphs_join_along_the_baseline():
    a_adv, a_path = GLYPHS["A"]
    _, b_path = GLYPHS["B"]
    pts = lettering.text_polyline("AB")
    shift = a_adv + lettering.LETTER_GAP
    assert pts == [(float(x), float(y)) for x, y in a_path] + [(shift + x, float(y)) for x, y in b_path]
    # The only move between the letters is the baseline run from A's end to B's start.
    i = len(a_path) - 1
    assert pts[i][1] == pts[i + 1][1] == 0.0


def test_spaces_widen_the_baseline_run_and_unknown_characters_are_skipped():
    assert lettering.text_polyline(" A  B ") == lettering.text_polyline("A B")
    assert lettering.text_polyline("A#B") == lettering.text_polyline("AB")
    word_gap = lettering.text_polyline("A B")[len(GLYPHS["A"][1])][0] - 4
    letter_gap = lettering.text_polyline("AB")[len(GLYPHS["A"][1])][0] - 4
    assert word_gap == letter_gap + lettering.SPACE


def test_toes_keep_e_apart_from_f_and_l_apart_from_i():
    def above_baseline_on_the_right(ch):
        advance, path = GLYPHS[ch]
        return any(x == advance and 0 < y < 2 for x, y in path)
    assert above_baseline_on_the_right("E") and not above_baseline_on_the_right("F")
    assert above_baseline_on_the_right("L") and GLYPHS["I"][0] == 0


# --- placing it beside the outline ------------------------------------------------
def test_tall_centred_circuit_gets_the_name_on_the_left_reading_bottom_to_top():
    outline = _box(100, 270, 10, 390)  # Yas Marina-like: free strips left and right, equal
    pts, baseline, info = lettering.place_label("ABU DHABI GP", outline, AREA)
    assert info["strip"] == "left"
    assert 30 <= info["letter_height"] <= 40
    x0, x1, y0, y1 = _extent(pts)
    assert x0 >= AREA[0] - 1e-6 and y0 >= AREA[2] - 1e-6 and y1 <= AREA[3] + 1e-6
    assert x1 <= 100 - GAP + 1e-6          # clear of the circuit
    assert x1 == pytest.approx(100 - GAP)  # right against the gap
    # Baseline toward the circuit (largest x), first letter at the bottom.
    assert all(pts[i][0] == pytest.approx(x1) for i in baseline)
    assert pts[0][1] < pts[-1][1]


def test_circuit_hugging_the_left_edge_gets_the_name_on_the_right():
    pts, baseline, info = lettering.place_label("ITALIAN GP", _box(15, 250, 10, 390), AREA)
    assert info["strip"] == "right"
    x0, _, _, _ = _extent(pts)
    assert x0 == pytest.approx(250 + GAP)
    assert all(pts[i][0] == pytest.approx(x0) for i in baseline)  # baseline toward the circuit
    assert pts[0][1] > pts[-1][1]                                  # reads top to bottom


def test_wide_circuit_gets_the_name_above_it_reading_left_to_right():
    pts, baseline, info = lettering.place_label("BAHRAIN GP", _box(10, 360, 100, 300), AREA)
    assert info["strip"] == "above"
    x0, x1, y0, y1 = _extent(pts)
    assert y0 == pytest.approx(300 + GAP) and y1 <= AREA[3] + 1e-6
    assert all(pts[i][1] == pytest.approx(y0) for i in baseline)
    assert pts[0][0] < pts[-1][0]


def _serpentine(spacing=30.0):
    """An 'outline' snaking across the whole area: no strip, no pocket."""
    pts, y, left = [], AREA[2], True
    while y <= AREA[3]:
        xs = (AREA[0], AREA[1]) if left else (AREA[1], AREA[0])
        pts += [(xs[0] + (xs[1] - xs[0]) * k / 40.0, y) for k in range(41)]
        y, left = y + spacing, not left
    return pts


def test_no_room_means_no_name():
    pts, baseline, reason = lettering.place_label("ABU DHABI GP", _serpentine(), AREA)
    assert pts is None and baseline is None
    assert "no free strip" in reason


def _dist_to_outline(p, outline):
    best = float("inf")
    for (ax, ay), (bx, by) in zip(outline, outline[1:] + outline[:1]):
        dx, dy = bx - ax, by - ay
        t = 0.0 if dx == dy == 0 else max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / (dx * dx + dy * dy)))
        best = min(best, math.hypot(p[0] - ax - t * dx, p[1] - ay - t * dy))
    return best


# 2027: Australia, Monaco, Hungary, Qatar are as wide as tall: no strip beside
# them, but an empty pocket inside their box. An L-shaped circuit hugging two edges:
L_SHAPE = ([(10 + 3.5 * k, 10.0) for k in range(100)] + [(360.0, 10 + 3.8 * k) for k in range(100)]
           + [(360 - 0.6 * k, 390.0) for k in range(100)] + [(300.0, 390 - 3.2 * k) for k in range(100)]
           + [(300 - 2.9 * k, 70.0) for k in range(100)] + [(10.0, 70 - 0.6 * k) for k in range(100)])


def test_circuit_filling_the_table_gets_the_name_in_the_empty_pocket():
    pts, baseline, info = lettering.place_label("MONACO GP", L_SHAPE, AREA)
    assert info["strip"] == "inside" and 20 <= info["letter_height"] <= 40
    x0, x1, y0, y1 = _extent(pts)
    assert AREA[0] <= x0 and x1 <= AREA[1] and AREA[2] <= y0 and y1 <= AREA[3]
    assert min(_dist_to_outline(p, L_SHAPE) for p in pts) >= GAP - 1.0  # grid tolerance
    assert baseline and all(i < len(pts) for i in baseline)


def test_a_strip_still_wins_when_one_fits():
    _, _, info = lettering.place_label("ABU DHABI GP", _box(100, 270, 10, 390), AREA)
    assert info["strip"] == "left"


def test_inside_route_rides_the_track_and_crosses_only_on_the_short_leader():
    pts, baseline, _ = lettering.place_label("MONACO GP", L_SHAPE, AREA)
    route, info = lettering.label_route("MONACO GP", L_SHAPE, AREA, start_near=(0.0, 0.0))
    assert info["strip"] == "inside"
    track, label = set(L_SHAPE), set(pts)
    assert route[0] == L_SHAPE[lettering._nearest(L_SHAPE, (0.0, 0.0))]  # home -> track first
    assert label <= set(route)
    crossings = [(a, b) for a, b in zip(route, route[1:])
                 if not ({a, b} <= track or {a, b} <= label)]
    assert len(crossings) == 2                      # over to the name and back, same line
    (a, b), (c, d) = crossings
    assert (a, b) == (d, c) and b in [pts[i] for i in baseline]
    assert math.hypot(b[0] - a[0], b[1] - a[1]) <= GAP + 2 * lettering.INSIDE_GRID + 1
    # ends next to start/finish: the outline's own first move closes it
    assert route[-1] in (L_SHAPE[1], L_SHAPE[-1]) or route[-1] == L_SHAPE[0]


def test_a_long_name_gets_smaller_letters_or_none():
    outline = _box(100, 270, 10, 390)
    _, _, short = lettering.place_label("ABU DHABI GP", outline, AREA)
    _, _, longer = lettering.place_label("SAUDI ARABIAN GP", outline, AREA)
    assert longer["letter_height"] < short["letter_height"]
    pts, _, reason = lettering.place_label("BARCELONA CATALUNYA GP", outline, AREA)
    assert pts is None and "needs 20" in reason


# --- getting onto the outline --------------------------------------------------------
def test_path_to_start_rides_the_shorter_way_to_the_first_point():
    lap = [(0, 0), (10, 0), (20, 0), (20, 10), (10, 10), (0, 10)]
    assert lettering.path_to_start(lap, (11, -3)) == [(10, 0)]           # back the short way
    assert lettering.path_to_start(lap, (1, 12)) == [(0, 10)]            # forward the short way
    assert lettering.path_to_start(lap, (-2, -2)) == []                  # already at the start
    assert lettering.path_to_start(lap, (20, 11)) == [(20, 10), (20, 0), (10, 0)]


def test_route_draws_the_name_then_joins_the_outline_by_a_short_line():
    outline = _box(100, 270, 10, 390)
    pts, baseline, _ = lettering.place_label("ABU DHABI GP", outline, AREA)
    route, info = lettering.label_route("ABU DHABI GP", outline, AREA, start_near=(0.0, 0.0))
    assert info["strip"] == "left"
    assert route[:len(pts)] == pts             # drawn from the bottom end, nearest home
    assert set(pts) <= set(route)
    # The ball leaves the name from a baseline point and reaches the outline within ~the gap.
    leave = next(i for i in range(len(route)) if route[i] not in set(pts))
    assert route[leave - 1] in [pts[i] for i in baseline]
    assert math.hypot(route[leave][0] - route[leave - 1][0], route[leave][1] - route[leave - 1][1]) <= GAP + 1
    assert route[leave:] == lettering.path_to_start(outline, route[leave - 1])


def test_route_starts_from_the_end_nearest_home():
    outline = _box(15, 250, 10, 390)  # right strip, text reads top to bottom
    pts, _, _ = lettering.place_label("ITALIAN GP", outline, AREA)
    route, _ = lettering.label_route("ITALIAN GP", outline, AREA, start_near=(0.0, 0.0))
    assert route[0] == pts[-1]   # the bottom end is the last letter here
