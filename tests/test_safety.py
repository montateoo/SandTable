import json
import os
import random
import re

import pytest

import safety
from safety import Bounds, MotionTracker

B = Bounds(0.0, 370.0, 0.0, 400.0)


def region(box, grid=2):
    return safety.region_of(box, B, grid)


def pt(x, y):
    return ((x, x), (y, y))


# ------------------------------------------------------------ sectors/escape
@pytest.mark.parametrize("x,y,expected", [
    (10, 10, (92.5, 100.0)),     # low/low quadrant -> towards +X +Y
    (360, 10, (-92.5, 100.0)),
    (10, 390, (92.5, -100.0)),
    (360, 390, (-92.5, -100.0)),
    (184, 199, (92.5, 100.0)),   # near the centre lines it's still the quadrant's escape
])
def test_quadrant_escape_is_quarter_table_towards_centre(x, y, expected):
    assert safety.escape_vector(region(pt(x, y)), B) == expected


def test_unknown_position_does_not_move():
    r = region((None, None))
    assert safety.is_unknown(r)
    assert safety.escape_vector(r, B) == (0.0, 0.0)


def test_box_spanning_both_halves_of_an_axis_does_not_move_on_that_axis():
    r = region(((20, 300), (10, 20)))  # long X stroke near the low-Y edge
    dx, dy = safety.escape_vector(r, B)
    assert dx == 0.0
    assert dy == 100.0


def test_escape_lands_in_the_middle_half_from_anywhere_in_the_quadrant():
    for _ in range(2000):
        x = random.uniform(0, 370)
        y = random.uniform(0, 400)
        dx, dy = safety.escape_vector(region(pt(x, y)), B)
        assert 92.5 - 1e-9 <= x + dx <= 277.5 + 1e-9
        assert 100 - 1e-9 <= y + dy <= 300 + 1e-9


@pytest.mark.parametrize("grid", [2, 3, 4, 5])
def test_escape_never_leaves_the_table_for_any_box(grid):
    rnd = random.Random(grid)
    for _ in range(3000):
        x0, x1 = sorted(rnd.uniform(-20, 390) for _ in range(2))
        y0, y1 = sorted(rnd.uniform(-20, 420) for _ in range(2))
        r = region(((x0, x1), (y0, y1)), grid)
        dx, dy = safety.escape_vector(r, B)
        # every real position the box allows (clamped to the table) stays on it
        for x in (max(0, x0), min(370, x1)):
            assert -1e-9 <= min(max(x, 0), 370) + dx <= 370 + 1e-9
        for y in (max(0, y0), min(400, y1)):
            assert -1e-9 <= min(max(y, 0), 400) + dy <= 400 + 1e-9


def test_finer_grid_escapes_where_quadrants_cannot():
    stroke = ((100, 300), (10, 20))
    assert safety.escape_vector(region(stroke, 2), B)[0] == 0.0
    dx4 = safety.escape_vector(region(stroke, 4), B)[0]
    assert dx4 < 0  # box is [92.5, 370] -> move away from the right edge
    assert 92.5 + dx4 >= 0


def test_quantize_rounds_out_and_handles_lines_and_outside_points():
    assert region(pt(185, 200)).cells in ((1, 1, 1, 1), (0, 0, 0, 0))
    assert region(((0, 185), (0, 200))).cells == (0, 0, 0, 0)
    assert region(((0, 185.01), (0, 200))).cells == (0, 1, 0, 0)
    assert region(pt(500, -30)).cells == (1, 1, 0, 0)


def test_describe():
    assert "quadrant X low / Y high" in safety.describe_region(region(pt(10, 390)))
    assert safety.describe_region(region((None, None))).startswith("unknown")


def test_escape_gcode():
    assert safety.escape_gcode(0, 0, 1500) == []
    cmds = safety.escape_gcode(92.5, -100, 1500)
    assert cmds == ["G91", "G1 X92.50 Y-100.00 F1500", "G90", "G4 P0.5"]


@pytest.mark.parametrize("cmd,expected", [
    ("G1 X10 Y20", True), ("G0X5", True), ("X10", True), ("$J=G91 X10 F500", True),
    ("$H", True), ("G28", True), ("G30", True), ("G28.1", False),
    ("G90", False), ("G1 F2000", False), ("M3 S100", False), ("$X", False), ("$$", False),
    ("G4 P0.5", False), ("", False), ("; X10", False), ("?", False),
])
def test_is_motion_command(cmd, expected):
    assert safety.is_motion_command(cmd) is expected


# ------------------------------------------------------------------ tracker
def homed_tracker(window=32, at=(0.0, 0.0)):
    t = MotionTracker(window_moves=window)
    t.on_homed(at)
    return t


def test_absolute_moves_track_the_carriage():
    t = homed_tracker()
    t.feed_line("G90", 0)
    t.feed_line("G1 X300 Y350 F3000", 1)
    t.tick(10_000)  # long after: everything executed
    assert t.box() == pt(300, 350)
    assert safety.escape_vector(region(t.box()), B) == (-92.5, -100.0)


def test_long_line_in_flight_is_not_trusted_to_its_target():
    """The case that makes 'sector of the last sent line' unsafe: a full-width
    sweep has been SENT but the carriage may still be at its start."""
    t = homed_tracker()
    t.feed_line("G1 X5 Y10 F3000", 0)
    t.tick(10_000)
    t.feed_line("G1 X365 Y10", 1)  # sweep to the far right
    r = region(t.box())
    dx, dy = safety.escape_vector(r, B)
    assert dx == 0.0  # could be anywhere along the sweep: never push towards either X edge
    assert dy == 100.0


def test_window_forgets_moves_older_than_the_planner_depth():
    t = homed_tracker(window=20)
    t.feed_line("G1 X5 Y5 F3000", 0)
    for i in range(25):
        t.feed_line("G1 X{} Y{}".format(300 + (i % 2), 350), 1)
    assert t.box()[0][0] >= 300  # the X5 start has rolled out of the window


def test_before_homing_absolute_moves_are_unknown_but_relative_are_fine():
    t = MotionTracker()
    t.seed(((0.0, 185.0), (0.0, 200.0)))  # persisted low/low quadrant
    t.feed_line("G1 X300 Y300 F2000", 0)  # GRBL frame not established yet
    assert t.box() == (None, None)
    t2 = MotionTracker()
    t2.seed(((0.0, 185.0), (0.0, 200.0)))
    for cmd in safety.escape_gcode(92.5, 100.0, 1500):
        t2.feed_line(cmd, 0)
    # mid-escape: anywhere from the start box to the end box
    assert t2.box() == ((0.0, 277.5), (0.0, 300.0))
    t2.mark_idle()
    assert t2.box() == ((92.5, 277.5), (100.0, 300.0))


def test_power_cut_mid_escape_is_saved_conservatively():
    """If the blackout hits during the escape itself, the next boot must not
    escape a second full quarter in the same direction (could reach the edge)."""
    t = MotionTracker()
    t.seed(((0.0, 185.0), (0.0, 200.0)))
    t.feed_line("G91", 0)
    t.feed_line("G1 X92.5 Y100 F1500", 0)
    r = region(t.box())
    dx, dy = safety.escape_vector(r, B)
    assert dx == 0.0 and dy == 0.0  # 2x2: spans the centre -> no escape, just home
    r4 = region(t.box(), 4)
    dx4, dy4 = safety.escape_vector(r4, B)
    assert 0 < dx4 <= 92.5 and 0 < dy4 <= 100  # 4x4 still escapes partially, safely
    dxp, dyp = safety.escape_vector_for(t.box(), r, B)
    assert 0 < dxp <= 92.5 and 0 < dyp <= 100  # so does the precise (pinned) box


def test_precise_box_escapes_where_the_sectors_span_the_centre():
    """After the escape the carriage is mid-table, so homing's box (escape
    point .. home) spans both halves of each axis: the sectors say "anywhere"
    (the real table, 2026-12-05), the precise box still allows a safe move."""
    t = MotionTracker()
    t.seed(((185.0, 370.0), (200.0, 400.0)))
    t.feed_line("G91", 0)
    t.feed_line("G1 X-92.5 Y-100 F1500", 0)
    t.mark_idle()
    t.on_homing_started((0.0, 0.0), 1)
    box = t.box()
    assert box == ((0.0, 277.5), (0.0, 300.0))
    r = region(box)
    assert safety.is_unknown(r) and safety.escape_vector(r, B) == (0.0, 0.0)
    dx, dy = safety.escape_vector_for(box, r, B)
    assert (dx, dy) == pytest.approx((46.25, 50.0))
    assert 277.5 + dx <= 370 and 300 + dy <= 400  # from anywhere in the box: still on the table


def test_escape_vector_for_keeps_sector_moves_and_unknown_axes():
    box = ((10.0, 20.0), (150.0, 250.0))
    dx, dy = safety.escape_vector_for(box, region(box), B)
    assert dx == 92.5  # the sector already allows a move: unchanged
    assert dy == 0.0  # spans the centre; 150..250 is already centred
    box = ((0.0, 300.0), None)
    assert safety.escape_vector_for(box, region(box), B) == (pytest.approx(35.0), 0.0)
    assert safety.escape_vector_for((None, None), region((None, None)), B) == (0.0, 0.0)


def test_pinned_box_round_trips_and_wins_over_the_sector(tmp_path):
    box = ((0.0, 277.5), (0.0, 300.0))
    data = safety.state_payload(region(box), B, box=box)
    assert data["unknown"] is True  # what an older plugin version reads
    path = str(tmp_path / "sector.json")
    safety.save_state_atomic(path, data)
    loaded = safety.load_state(path)
    assert safety.pinned_box_from_state(loaded) == box
    assert safety.box_from_state(loaded) == box
    plain = safety.state_payload(region(pt(10, 10)), B)
    assert "box" not in plain and safety.pinned_box_from_state(plain) is None
    half = (None, (0.0, 5.0))
    assert "box" not in safety.state_payload(region(half), B, box=half)  # unknown axis: no pin
    assert safety.pinned_box_from_state(dict(data, box=[[5, 1], [0, 1]])) is None  # corrupt


def test_box_within():
    outer = ((0.0, 100.0), (0.0, 50.0))
    assert safety.box_within(((10.0, 20.0), (0.0, 50.0)), outer)
    assert not safety.box_within(((10.0, 120.0), (0.0, 50.0)), outer)
    assert not safety.box_within((None, (0.0, 1.0)), outer)


def test_idle_collapse_waits_for_the_drain_bound():
    t = homed_tracker()
    t.feed_line("G1 X5 Y5 F3000", 0)
    t.feed_line("G1 X360 Y5", 0.1)
    assert not t.tick(1.0)  # GRBL could still be sweeping
    assert t.box()[0] == (0.0, 360.0)
    assert t.tick(10_000)
    assert t.box() == pt(360, 5)


def test_feed_hold_blocks_collapse_and_reset_keeps_window_box():
    t = homed_tracker()
    t.feed_line("G1 X5 Y5 F3000", 0)
    t.feed_line("G1 X360 Y5", 0.1)
    t.feed_line("!", 0.2)
    assert not t.tick(10_000)  # held mid-sweep: target not reached
    t.feed_line("\x18", 0.3)
    assert t.box()[0] == (0.0, 360.0)
    assert not t.held


def test_homing_with_and_without_known_home():
    t = homed_tracker()
    t.feed_line("G1 X300 Y300 F3000", 0)
    t.tick(10_000)
    t.on_homing_started((0.0, 0.0), 1)
    assert t.box() == ((0.0, 300.0), (0.0, 300.0))
    t.on_homed((0.0, 0.0))
    assert t.box() == pt(0, 0) and t.frame_valid

    u = homed_tracker()
    u.on_homing_started(None, 0)
    u.on_homed(None)
    assert u.box() == (None, None)
    u.feed_line("G1 X100 Y100 F3000", 1)  # start unknown...
    assert u.box() == (None, None)
    u.tick(10_000)  # ...but once it has surely arrived, it's known
    assert u.box() == pt(100, 100)


def test_g92_and_work_offsets_invalidate_the_frame():
    for cmd in ("G92 X0 Y0", "G10 L20 P1 X0 Y0", "G55"):
        t = homed_tracker()
        t.feed_line(cmd, 0)
        assert not t.frame_valid
        t.feed_line("G1 X100 Y100 F2000", 1)
        assert t.box() == (None, None)


def test_controller_reset_keeps_the_physical_box_but_drops_the_frame():
    t = homed_tracker()
    t.feed_line("G1 X300 Y300 F3000", 0)
    t.feed_line("G1 X320 Y310", 0)
    t.on_controller_reset()
    assert t.box() == ((0.0, 320.0), (0.0, 310.0))
    assert not t.frame_valid


def test_arcs_cover_the_whole_circle_conservatively():
    t = homed_tracker()
    t.feed_line("G1 X100 Y200 F2000", 0)
    t.tick(10_000)
    t.feed_line("G2 X300 Y200 I100 J0", 1)  # half circle of r=100 around (200,200)
    (x0, x1), (y0, y1) = t.box()
    assert x0 <= 100 and x1 >= 300 and y0 <= 100 and y1 >= 300
    t2 = homed_tracker()
    t2.feed_line("G1 X100 Y200 F2000", 0)
    t2.tick(10_000)
    t2.feed_line("G3 X300 Y200 R100", 1)
    (x0, x1), (y0, y1) = t2.box()
    assert x0 <= 100 and x1 >= 300 and y0 <= 100 and y1 >= 300


def test_inches_relative_modal_and_jog():
    t = homed_tracker()
    t.feed_line("G20 G90 G1 X1 Y2 F100", 0)
    t.tick(10_000)
    assert t.box() == pt(25.4, 50.8)
    t.feed_line("G21", 0)
    t.feed_line("X100", 1)  # modal G1 carries over
    t.tick(10_000)
    assert t.box() == pt(100, 50.8)
    t.feed_line("$J=G91 X10 F600", 2)  # jog's G91 applies to the jog only
    t.tick(10_000)
    assert t.box() == pt(110, 50.8)
    assert t.absolute
    t.feed_line("G1 X5 Y5", 3)
    t.tick(10_000)
    assert t.box() == pt(5, 5)


def test_tiny_and_repeated_moves_do_not_eat_window_slots():
    t = homed_tracker(window=20)
    t.feed_line("G1 X5 Y5 F3000", 0)
    t.feed_line("G1 X360 Y5", 0)
    for _ in range(100):
        t.feed_line("G1 X360 Y5", 1)  # duplicates, as in many .gcode exports
    assert t.box()[0][0] == 0.0  # the sweep (and its start) is still covered


def test_non_motion_lines_are_ignored():
    t = homed_tracker()
    before = t.box()
    for cmd in ("G90", "G1 F2000", "M3", "$X", "$$", "?", "; comment", "(note)", "G4 P1", "G28.1"):
        assert t.feed_line(cmd, 0) is False
    assert t.box() == before


def test_g28_makes_position_unknown():
    t = homed_tracker()
    t.feed_line("G28", 0)
    assert t.box() == (None, None)


# -------------------------------------------------------------- persistence
def test_persist_roundtrip(tmp_path):
    r = region(pt(10, 390))
    path = str(tmp_path / "sector.json")
    safety.save_state_atomic(path, safety.state_payload(r, B, now=123))
    data = safety.load_state(path)
    assert data["saved_at"] == 123
    assert safety.box_from_state(data) == ((0.0, 185.0), (200.0, 400.0))
    assert not os.path.exists(path + ".tmp")


def test_corrupt_missing_or_unknown_state_means_unknown(tmp_path):
    path = str(tmp_path / "sector.json")
    assert safety.load_state(path) is None
    with open(path, "w") as fh:
        fh.write("{not json")
    assert safety.load_state(path) is None
    assert safety.box_from_state({"version": 1, "x": [0, 1]}) is None
    assert safety.box_from_state(safety.state_payload(region((None, None)), B)) is None
    assert safety.box_from_state({"version": 99, "x": [0, 1], "y": [0, 1]}) is None


def test_async_persister_writes_latest(tmp_path):
    path = str(tmp_path / "sector.json")
    p = safety.AsyncPersister(path)
    for x in (10, 360, 10, 360):
        p.submit(safety.state_payload(region(pt(x, 10)), B))
    assert p.flush(5)
    assert safety.box_from_state(safety.load_state(path))[0] == (185.0, 370.0)
    assert 1 <= p.writes <= 4
    assert p.last_error is None


# --------------------------------------------------------- recovery sequence
class FakeGrbl(object):
    """Scripted stand-in for the plugin's serial IO."""

    def __init__(self, settings=None, replies=None):
        self.sent = []
        self.settings = settings or {"20": "0", "22": "1"}
        self.replies = replies or {}
        self.resets = 0
        self.settled = 0
        self.logs = []

    def send(self, cmd, timeout):
        self.sent.append(cmd)
        return self.replies.get(cmd, ("ok", "ok"))

    def soft_reset(self):
        self.resets += 1
        self.sent.append("^X")

    def grbl_setting(self, num):
        return self.settings.get(str(num))

    def motion_settled(self):
        self.settled += 1

    def log(self, level, msg):
        self.logs.append((level, msg))


def test_recovery_escapes_then_homes():
    io = FakeGrbl()
    res = safety.run_recovery(io, 92.5, 100.0, 1500, "$H", 120)
    assert io.sent == ["$$", "$X", "G91", "G1 X92.50 Y100.00 F1500", "G90", "G4 P0.5", "$H", "G90"]
    assert res["escaped"] and res["homed"] and res["error"] is None
    assert io.settled == 1


def test_recovery_without_escape_just_homes():
    io = FakeGrbl()
    res = safety.run_recovery(io, 0.0, 0.0, 1500, "$H", 120)
    assert io.sent == ["$$", "$X", "$H", "G90"]
    assert res["homed"] and not res["escaped"]


def test_failed_escape_never_homes_next_to_the_frame():
    # Homing from right next to the frame is what pulled the carriage into
    # the edge on the real table: after a failed escape, stop instead.
    io = FakeGrbl(settings={"20": "1", "22": "1"},
                  replies={"G1 X92.50 Y100.00 F1500": ("alarm", "ALARM:2")})
    res = safety.run_recovery(io, 92.5, 100.0, 1500, "$H", 120)
    assert io.resets == 1
    assert "$H" not in io.sent
    assert io.sent[-2:] == ["$X", "G90"]
    assert not res["homed"] and not res["escaped"] and res["blocking"]
    assert "Not homing" in res["error"] and "ALARM:2" in res["error"]
    assert any("$20=1" in n for n in res["notes"])


def test_failed_escape_without_alarm_does_not_reset_or_home():
    io = FakeGrbl(replies={"G4 P0.5": ("timeout", None)})
    res = safety.run_recovery(io, 10.0, 0.0, 1500, "$H", 120)
    assert io.resets == 0 and "$H" not in io.sent and res["blocking"]


def test_homing_disabled_means_no_motion_at_all():
    io = FakeGrbl(settings={"22": "0"})
    res = safety.run_recovery(io, 92.5, 100.0, 1500, "$H", 120)
    assert io.sent == ["$$"]
    assert "$22=0" in res["error"] and not res["blocking"]


def test_homing_failure_blocks_and_explains_error_5():
    io = FakeGrbl(settings={}, replies={"$H": ("error", "error:5")})
    res = safety.run_recovery(io, 0.0, 0.0, 1500, "$H", 120)
    assert res["blocking"] and "$22=0" in res["error"]
    io = FakeGrbl(replies={"$H": ("alarm", "ALARM:9")})
    res = safety.run_recovery(io, 0.0, 0.0, 1500, "$H", 120)
    assert res["blocking"] and "ALARM:9" in res["error"]


def test_homing_timeout_is_reported_but_not_blocking():
    io = FakeGrbl(replies={"$H": ("timeout", None)})
    res = safety.run_recovery(io, 0.0, 0.0, 1500, "$H", 120)
    assert not res["blocking"] and "no answer" in res["error"]


def test_escape_only_when_no_homing_command():
    io = FakeGrbl()
    res = safety.run_recovery(io, 10.0, 0.0, 1500, "", 120)
    assert "$H" not in io.sent and res["escaped"] and not res["homed"]


# ------------------------------------------------------ guarded commands
@pytest.mark.parametrize("cmd,expected", [
    ("G04P20.", True), ("G4 P0.5", True), ("g4 p1", True), ("G40", False),
    ("$21=1", True), ("$21=0", True), ("$20=0", True), ("$22=1", True),
    ("$110=5000", False), ("$$", False), ("$X", False),
    ("$H", True), ("G1 X10", True), ("M3 S100", False), ("ENC O2 S1", False),
    ("G0 X4", True), ("(G4 P1) M5", False),
])
def test_is_guarded_command(cmd, expected):
    assert safety.is_guarded_command(cmd) is expected


# ------------------------------------------------------------- parking
B = safety.Bounds(0.0, 370.0, 0.0, 400.0)


def P(x, y):
    return ((x, x) if x is not None else None, (y, y) if y is not None else None)


@pytest.mark.parametrize("pos,expected", [
    (P(200, 200), (0.0, 0.0)),        # middle: nothing
    (P(10, 200), (40.0, 0.0)),        # near X 0
    (P(360, 390), (-40.0, -40.0)),    # far corner
    (P(-5, 405), (55.0, -55.0)),      # a drawing that went past the bounds
    (P(49.8, 200), (0.0, 0.0)),       # under half a mm: not worth a line in the sand
    (P(None, 5), (0.0, 45.0)),        # unknown axis stays put
])
def test_park_vector(pos, expected):
    dx, dy = safety.park_vector(pos, B, 50)
    assert (dx, dy) == pytest.approx(expected)


def test_park_vector_margin_is_capped_at_half_the_table():
    dx, dy = safety.park_vector(P(0, 0), B, 1000)
    assert 0 < 0 + dx < 370 and 0 < 0 + dy < 400


# ------------------------------------------------- temporary GRBL settings
def test_plan_overrides_normal_run():
    apply, restore = safety.plan_setting_overrides(
        {20: "1", 21: "0", 22: "1"}, {20: "0", 21: "1"}, {})
    assert apply == {20: "0", 21: "1"} and restore == {20: "1", 21: "0"}


def test_plan_overrides_nothing_to_change():
    apply, restore = safety.plan_setting_overrides({20: "0", 21: "1"}, {20: "0", 21: "1"}, {})
    assert apply == {} and restore == {}


def test_plan_overrides_after_a_blackout_mid_sequence():
    # EEPROM still holds the temporary values; the persisted originals win.
    apply, restore = safety.plan_setting_overrides(
        {20: "0", 21: "1"}, {20: "0", 21: "1"}, {20: "1", 21: "0"})
    assert apply == {} and restore == {20: "1", 21: "0"}


def test_plan_overrides_feature_turned_off_since():
    apply, restore = safety.plan_setting_overrides({20: "0", 21: "0"}, {}, {20: "1", 21: "0"})
    assert apply == {} and restore == {20: "1"}  # $21 is already back


def test_plan_overrides_unknown_setting_is_left_alone():
    apply, restore = safety.plan_setting_overrides({20: None, 21: "0.000"}, {20: "0", 21: "1"}, {})
    assert apply == {21: "1"} and restore == {21: "0"}


def test_restore_roundtrip_and_corrupt(tmp_path):
    path = str(tmp_path / "r.json")
    safety.save_state_atomic(path, safety.restore_payload({20: "1", 21: 0}))
    assert safety.restore_from_state(safety.load_state(path)) == {20: "1", 21: "0"}
    assert safety.restore_from_state({"version": 99, "restore": {"20": "1"}}) == {}
    assert safety.restore_from_state(None) == {}
    assert safety.restore_from_state({"version": 1, "restore": "junk"}) == {}


class RecordingGrbl(FakeGrbl):
    """FakeGrbl whose settings follow $n=v writes, recording persist calls in order."""

    def __init__(self, **kw):
        FakeGrbl.__init__(self, **kw)
        self.saves = []

    def send(self, cmd, timeout):
        reply = FakeGrbl.send(self, cmd, timeout)
        m = re.match(r"^\$(\d+)=(\S+)$", cmd)
        if m and reply[0] == "ok":
            self.settings[m.group(1)] = m.group(2)
        return reply

    def save_restore(self, d):
        self.saves.append(dict(d))
        self.sent.append("<save {}>".format(sorted(d.items())))


TEMP = {20: "0", 21: "1"}


def test_recovery_changes_settings_only_after_saving_and_puts_them_back():
    io = RecordingGrbl(settings={"20": "1", "21": "0", "22": "1"})
    res = safety.run_recovery(io, -92.5, 0.0, 1500, "$H", 120,
                              temp_settings={20: "0"}, homing_settings={21: "1"})
    # $21=1 (hard limits) only right before $H: GRBL alarms on a switch
    # RELEASE too, so it must not be on while escaping off a switch.
    assert io.sent == [
        "$$", "<save [(20, '1'), (21, '0')]>", "$20=0", "$X",
        "G91", "G1 X-92.50 F1500", "G90", "G4 P0.5", "$21=1", "$H", "G90",
        "$20=1", "$21=0", "<save []>"]
    assert res["homed"] and res["escaped"] and res["restore_pending"] == {}
    assert not any("$20=1" in n for n in res["notes"])  # soft limits were off for the escape
    assert io.settings == {"20": "1", "21": "0", "22": "1"}


def test_recovery_puts_settings_back_even_when_homing_fails():
    io = RecordingGrbl(settings={"20": "1", "21": "0", "22": "1"},
                       replies={"$H": ("alarm", "ALARM:9")})
    res = safety.run_recovery(io, 0.0, 0.0, 1500, "$H", 120, temp_settings=TEMP)
    assert res["blocking"]
    assert io.sent[-3:] == ["$20=1", "$21=0", "<save []>"]


def test_recovery_with_homing_disabled_still_restores_pending_but_changes_nothing():
    io = RecordingGrbl(settings={"20": "0", "22": "0"})
    res = safety.run_recovery(io, 50.0, 0.0, 1500, "$H", 120, temp_settings=TEMP,
                              pending_restore={20: "1"})
    assert "$22=0" in res["error"]
    assert io.sent == ["$$", "<save [(20, '1')]>", "$20=1", "<save []>"]


def test_recovery_restore_failure_stays_pending():
    io = RecordingGrbl(settings={"20": "1", "21": "0", "22": "1"},
                       replies={"$20=1": ("timeout", None)})
    res = safety.run_recovery(io, 0.0, 0.0, 1500, "$H", 120, temp_settings=TEMP)
    assert res["restore_pending"] == {20: "1"}
    assert io.saves[-1] == {20: "1"}
    assert any("could not put back $20=1" in n for n in res["notes"])


def test_recovery_failed_setting_write_is_noted_and_escape_still_tried():
    io = RecordingGrbl(settings={"20": "1", "21": "0", "22": "1"},
                       replies={"$20=0": ("error", "error:3")})
    res = safety.run_recovery(io, -92.5, 0.0, 1500, "$H", 120, temp_settings=TEMP)
    assert any("could not set $20=0" in n for n in res["notes"])
    assert any("soft limits are on" in n for n in res["notes"])
    assert "G1 X-92.50 F1500" in io.sent



# ------------------------------------------- motion still queued in GRBL
def wiper_tail(t, now, sweeps=8):
    """The end of wiper_2.gcode: 370 mm sweeps joined by 4 mm steps."""
    x, y = 0, 300
    t.feed_line("G1 X0 Y300", now)  # get to the band first (drops out of the 16-move window)
    for _ in range(sweeps):
        x = 370 - x
        t.feed_line("G1 X{} Y{}".format(x, y), now)
        y += 4
        t.feed_line("G1 X{} Y{}".format(x, y), now)


def test_queued_motion_covers_the_eraser_tail_and_decays():
    t = MotionTracker()
    t.on_homed((0.0, 0.0))
    t.feed_line("G1 F2000", 0.0)  # 33.3 mm/s, what the plugin sends before each file
    wiper_tail(t, 100.0)
    q = t.queued_motion_seconds(100.0)
    # 8 x (370/33.3 + 1) + 8 x (4/33.3 + 1) = ~106 s; measured on the table: ~120 s left
    assert q == pytest.approx(105.8, abs=1.0)
    assert t.queued_motion_seconds(160.0) == pytest.approx(q - 60.0)
    assert t.queued_motion_seconds(400.0) == 0.0
    t.mark_idle()
    assert t.queued_motion_seconds(100.0) == 0.0


def test_queued_motion_only_counts_the_planner_depth_and_rapids_are_fast():
    t = MotionTracker()
    t.on_homed((0.0, 0.0))
    t.feed_line("G1 F6000", 0.0)  # 100 mm/s
    for i in range(40):
        t.feed_line("G1 X{} Y0".format(100 * (i % 2)), 0.0)
    assert t.queued_motion_seconds(0.0) == pytest.approx(safety.PLANNER_BLOCKS * 2.0)
    t2 = MotionTracker()
    t2.on_homed((0.0, 0.0))
    t2.feed_line("G0 X100", 0.0)
    assert t2.queued_motion_seconds(0.0) == pytest.approx(100 / 50.0 + 1.0)


def test_queued_motion_with_unknown_feed_is_conservative():
    t = MotionTracker()
    t.on_homed((0.0, 0.0))
    t.feed_line("G1 X50", 0.0)  # no F seen yet
    assert t.queued_motion_seconds(0.0) == pytest.approx(50 / 5.0 + 1.0)


def test_reset_flushes_the_queue_estimate():
    t = MotionTracker()
    t.on_homed((0.0, 0.0))
    t.feed_line("G1 F2000", 0.0)
    wiper_tail(t, 0.0)
    t.on_controller_reset()
    assert t.queued_motion_seconds(0.0) == 0.0
