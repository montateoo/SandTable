"""End-to-end check of the boot-safety glue in octoprint_sandtable/__init__.py.

OctoPrint isn't installed in the dev venv, so this stubs the few OctoPrint
names the plugin imports and drives the real plugin class against a tiny
simulated GRBL that knows where the carriage PHYSICALLY is (and whether it
ever left the table).
"""
import logging
import os
import re
import sys
import threading
import types

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _install_octoprint_stubs():
    try:
        import octoprint.plugin  # noqa: F401  (real OctoPrint available: use it)
        return
    except ImportError:
        pass
    octoprint = types.ModuleType("octoprint")
    plugin = types.ModuleType("octoprint.plugin")
    for name in ("StartupPlugin", "ShutdownPlugin", "SettingsPlugin", "TemplatePlugin",
                 "AssetPlugin", "EventHandlerPlugin", "SimpleApiPlugin", "BlueprintPlugin"):
        setattr(plugin, name, type(name, (object,), {}))
    plugin.SettingsPlugin.on_settings_save = lambda self, data: None
    events = types.ModuleType("octoprint.events")

    class Events(object):
        CONNECTED = "Connected"
        DISCONNECTED = "Disconnected"
        PRINT_STARTED = "PrintStarted"
        PRINT_DONE = "PrintDone"
        PRINT_FAILED = "PrintFailed"
        PRINT_CANCELLED = "PrintCancelled"
        ERROR = "Error"

    events.Events = Events
    util = types.ModuleType("octoprint.util")

    class RepeatedTimer(object):
        def __init__(self, interval, fn, *a, **k):
            self.fn = fn

        def start(self):
            pass

    util.RepeatedTimer = RepeatedTimer
    octoprint.plugin, octoprint.events, octoprint.util = plugin, events, util
    sys.modules.update({"octoprint": octoprint, "octoprint.plugin": plugin,
                        "octoprint.events": events, "octoprint.util": util})


_install_octoprint_stubs()
import octoprint_sandtable as st  # noqa: E402

W, H = 370.0, 400.0


class SimGrbl(object):
    """Minimal GRBL 1.1 like the table's: forgets its coordinates on reset
    (its origin becomes wherever the carriage happens to be), $H homes to the
    table origin (HOMING_FORCE_SET_ORIGIN), settings live in "EEPROM" across
    power cycles, and soft limits ($20=1) refuse any target outside
    [0, 380] x [0, 410] around that origin with ALARM:2. Moves are instant."""

    TRAVEL = (380.0, 410.0)  # $130 / $131

    def __init__(self, phys, settings=None, boot_locked=True):
        self.phys = list(phys)
        self.settings = dict(settings or {"20": "1", "21": "0", "22": "1"})
        self.boot_locked = boot_locked
        self.writes = []
        self.power_on()
        self.crashed = None
        self.homing_from = []

    def power_on(self):
        self.origin = list(self.phys)  # GRBL thinks it's at 0,0 wherever it is
        self.locked = self.boot_locked
        self.absolute = True
        self.homed = False

    def _move_to(self, x, y):
        if not (0 <= x <= W and 0 <= y <= H):
            self.crashed = (x, y)
        self.phys = [min(max(x, 0), W), min(max(y, 0), H)]

    def handle(self, cmd):
        c = cmd.strip().upper()
        if c == "":
            return []
        if c == "$$":
            return ["${}={}".format(k, v) for k, v in sorted(self.settings.items())] + ["ok"]
        if c == "$G":
            return ["[GC:G0 G54 G17 G21 G90 G94 M5 M9 T0 F0 S0]", "ok"]
        m = re.match(r"^\$(\d+)=(\S+)$", c)
        if m:
            self.settings[m.group(1)] = m.group(2)
            self.writes.append(c)
            return ["ok"]
        if c == "$X":
            self.locked = False
            return ["[MSG:Caution: Unlocked]", "ok"]
        if c.startswith("$H"):
            self.homing_from.append(tuple(self.phys))
            self.phys = [0.0, 0.0]
            self.origin = [0.0, 0.0]
            self.homed, self.locked = True, False
            return ["ok"]
        words = dict(re.findall(r"([A-Z])([-+]?[\d.]+)", c))
        gs = re.findall(r"G(\d+)", c)
        if "90" in gs:
            self.absolute = True
        if "91" in gs:
            self.absolute = False
        if "X" in words or "Y" in words:
            if self.locked:
                return ["error:9"]
            x, y = self.phys
            if self.absolute:
                if "X" in words:
                    x = self.origin[0] + float(words["X"])
                if "Y" in words:
                    y = self.origin[1] + float(words["Y"])
            else:
                x += float(words.get("X", 0))
                y += float(words.get("Y", 0))
            mx, my = x - self.origin[0], y - self.origin[1]
            if self.settings.get("20") == "1" and not (
                    0 <= mx <= self.TRAVEL[0] and 0 <= my <= self.TRAVEL[1]):
                self.locked = True
                return ["ALARM:2"]
            self._move_to(x, y)
        return ["ok"]


class FakePrinter(object):
    def __init__(self, grbl):
        self.grbl = grbl
        self.plugin = None
        self.sent = []
        self.dropped = []
        self.printing = False
        self.paused = False

    def commands(self, cmds, tags=None, force=False):
        if isinstance(cmds, str):
            cmds = [cmds]
        for cmd in cmds:
            res = self.plugin.on_gcode_sending(None, "sending", cmd, None, None, tags=tags)
            if res == (None,):
                self.dropped.append(cmd)
                continue
            self.sent.append(cmd)
            replies = self.grbl.handle(cmd)
            self.plugin.on_gcode_sent(None, "sent", cmd, None, None, tags=tags)
            for line in replies:
                self.plugin.on_gcode_received(None, line)

    def is_operational(self):
        return True

    def is_printing(self):
        return self.printing

    def is_paused(self):
        return self.paused

    def pause_print(self):
        self.paused = True

    def resume_print(self):
        self.paused = False
        self.resumed_after = len(self.sent)

    def cancel_print(self):
        self.cancelled = True
        self.printing = self.paused = False


class FakeSettings(object):
    def __init__(self, data):
        self.d = data

    def get(self, path):
        return self.d.get(path[0])

    def get_int(self, path):
        try:
            return int(self.d.get(path[0]))
        except (TypeError, ValueError):
            return None

    def get_float(self, path):
        try:
            return float(self.d.get(path[0]))
        except (TypeError, ValueError):
            return None

    def get_boolean(self, path):
        return bool(self.d.get(path[0]))

    def set(self, path, value):
        self.d[path[0]] = value

    set_int = set

    def save(self):
        pass

    def global_get(self, path):
        return self.d.get("__global__", {}).get(tuple(path))


class FakePluginManager(object):
    def send_plugin_message(self, ident, data):
        pass


def make_plugin(tmp_path, grbl, **overrides):
    p = st.SandTablePlugin()
    data = dict(p.get_settings_defaults())
    data.update({"safety_enabled": True, "safety_settle_seconds": 0})
    data.update(overrides)
    p._settings = FakeSettings(data)
    p._logger = logging.getLogger("sandtable-test")
    p._printer = FakePrinter(grbl)
    p._printer.plugin = p
    p._plugin_manager = FakePluginManager()
    p._identifier = "sandtable"
    p.get_plugin_data_folder = lambda: str(tmp_path)
    p.initialize()
    return p


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(st, "SAFETY_SETTLE_SECONDS", 0.0)


def connect_and_wait(p):
    p.on_event(st.Events.CONNECTED, {})
    assert p._safety_ready.wait(10), "boot safety never finished"


def ours(p):
    """What the plugin sent, without its $G sync barriers."""
    return [c for c in p._printer.sent if c != "$G"]


def draw(p, lines):
    p._printer.commands(lines)
    p._safety_tick()
    with p._tracker_lock:
        p._tracker.tick(1e12)  # long after: GRBL has executed everything
    p._persist_if_changed()
    assert p._persister.flush(5)


def test_blackout_near_corner_escapes_before_homing(tmp_path):
    # Session 1: fresh install, homes, draws, ends up near the far corner.
    grbl = SimGrbl(phys=(200, 200))
    p1 = make_plugin(tmp_path, grbl)
    connect_and_wait(p1)
    assert p1._safety_state == "done"
    draw(p1, ["G90", "G1 X100 Y100 F3000", "G1 X355 Y390"])
    assert grbl.phys == [355, 390]
    assert os.path.exists(os.path.join(str(tmp_path), st.SAFETY_STATE_FILE))

    # BLACKOUT: power gone, GRBL forgets everything. New boot, new plugin.
    grbl.power_on()
    p2 = make_plugin(tmp_path, grbl)
    assert p2._safety_status()["escape"] == [-92.5, -100.0]
    connect_and_wait(p2)

    assert p2._safety_state == "done", p2._safety_message
    assert grbl.crashed is None
    # The second homing started a quarter-table away from the near edges.
    hx, hy = grbl.homing_from[-1]
    assert hx == pytest.approx(355 - 92.5) and hy == pytest.approx(390 - 100)
    # Soft limits off for the escape (GRBL thinks it's at 0,0: -X/-Y would be
    # refused), hard limits on, both put back after homing.
    assert ours(p2)[-12:] == [
        "$$", "$20=0", "$X", "G91", "G1 X-92.50 Y-100.00 F1500", "G90", "G4 P0.5",
        "$21=1", "$H", "G90", "$20=1", "$21=0"]
    assert grbl.settings == {"20": "1", "21": "0", "22": "1"}
    assert p2._load_pending_restore() == {}


def test_foreign_motion_and_homing_script_are_held_back_until_done(tmp_path):
    grbl = SimGrbl(phys=(360, 10))
    p = make_plugin(tmp_path, grbl)
    # Before the sequence runs: an "after connect" $H script and another
    # plugin's absolute move must not reach GRBL.
    p._printer.commands(["$H", "G1 X10 Y10 F3000", "G90"])
    assert p._printer.dropped == ["$H", "G1 X10 Y10 F3000"]
    assert grbl.homing_from == []
    connect_and_wait(p)
    p._printer.commands(["G1 X10 Y10 F3000"])  # after homing: allowed
    assert grbl.phys == [10, 10]


def test_gate_blocks_cycle_until_done_and_on_homing_failure(tmp_path):
    grbl = SimGrbl(phys=(100, 100))
    p = make_plugin(tmp_path, grbl)
    assert not p._safety_ready.is_set()  # enabled: position unknown at boot

    def failing_home(cmd, _orig=grbl.handle):
        if cmd.strip().upper().startswith("$H"):
            return ["ALARM:9"]
        return _orig(cmd)

    grbl.handle = failing_home
    connect_and_wait(p)
    assert p._safety_state == "failed"
    assert not p._wait_for_safe_position()
    assert "ALARM:9" in p._safety_gate_error


def test_disabled_feature_never_gates_or_drops(tmp_path):
    grbl = SimGrbl(phys=(100, 100))
    grbl.locked = False
    p = make_plugin(tmp_path, grbl, safety_enabled=False)
    assert p._safety_ready.is_set()
    p.on_event(st.Events.CONNECTED, {})
    p._printer.commands(["G91", "G1 X5 Y5 F1000"])
    assert p._printer.dropped == []
    assert p._wait_for_safe_position()


def test_manual_run_works_while_disabled(tmp_path):
    grbl = SimGrbl(phys=(20, 380))
    p = make_plugin(tmp_path, grbl, safety_enabled=False)
    assert p._start_safety_sequence("manual")
    assert p._safety_ready.wait(10)
    assert p._safety_state == "done"
    assert grbl.homing_from == [(20.0, 380.0)]  # unknown position: no escape, straight to $H


# ------------------------------------------- GRBL limits during the sequence
def test_without_the_soft_limit_toggle_grbl_refuses_the_escape(tmp_path):
    # Why $20=0 is needed: before homing GRBL thinks it's at 0,0, so with
    # soft limits on an escape towards X/Y 0 is refused (ALARM:2).
    grbl = SimGrbl(phys=(200, 200))
    p1 = make_plugin(tmp_path, grbl)
    connect_and_wait(p1)
    draw(p1, ["G90", "G1 X355 Y390 F3000"])
    grbl.power_on()
    p2 = make_plugin(tmp_path, grbl, safety_soft_limits_off=False)
    homings = len(grbl.homing_from)
    connect_and_wait(p2)
    assert not p2._safety_last["escaped"] and "ALARM:2" in p2._safety_last["error"]
    # ...and it must NOT home from right next to the edge: stop and say so.
    assert p2._safety_state == "failed"
    assert len(grbl.homing_from) == homings
    assert not p2._wait_for_safe_position()
    assert grbl.settings["20"] == "1" and grbl.settings["21"] == "0"


def test_blackout_mid_sequence_is_put_back_at_the_next_connect(tmp_path):
    # A previous run set $20=0 / $21=1, then the power went before it could
    # put them back: GRBL's EEPROM still has the temporary values.
    grbl = SimGrbl(phys=(100, 100), settings={"20": "0", "21": "1", "22": "1"})
    p = make_plugin(tmp_path, grbl)
    p._save_pending_restore({20: "1", 21: "0"})
    connect_and_wait(p)
    assert p._safety_state == "done"
    assert grbl.settings == {"20": "1", "21": "0", "22": "1"}
    assert p._load_pending_restore() == {}
    assert p._safety_status()["restore_pending"] == []


def test_restore_that_cannot_be_written_stays_pending(tmp_path):
    grbl = SimGrbl(phys=(100, 100))
    orig = grbl.handle

    def refuse_restore(cmd):
        if cmd.strip() == "$20=1":
            return ["error:3"]
        return orig(cmd)

    grbl.handle = refuse_restore
    p = make_plugin(tmp_path, grbl)
    connect_and_wait(p)
    assert p._load_pending_restore() == {20: "1"}
    assert p._safety_status()["restore_pending"] == ["$20=1"]


def test_disabled_feature_still_puts_back_pending_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "SAFETY_SETTLE_SECONDS", 0.0)
    grbl = SimGrbl(phys=(100, 100), settings={"20": "0", "21": "0", "22": "1"})
    p = make_plugin(tmp_path, grbl, safety_enabled=False)
    p._save_pending_restore({20: "1"})
    p.on_event(st.Events.CONNECTED, {})
    for _ in range(100):
        if not p._load_pending_restore():
            break
        threading.Event().wait(0.05)
    assert grbl.settings["20"] == "1"
    assert p._load_pending_restore() == {}


def test_event_manager_homing_on_connect_is_held_back(tmp_path):
    # The table's real Event Manager subscriptions on "Connected".
    grbl = SimGrbl(phys=(355, 390))
    p = make_plugin(tmp_path, grbl)
    p._printer.commands(["G04P20.", "$21=1", "$H", "$21=0", "ENC O2 S1"])
    assert p._printer.dropped == ["G04P20.", "$21=1", "$H", "$21=0"]
    assert grbl.writes == [] and grbl.homing_from == []
    connect_and_wait(p)
    assert len(grbl.homing_from) == 1


def test_event_manager_homing_subscriptions_are_reported(tmp_path):
    subs = [
        {"event": "Connected", "command": "G04P20.", "type": "gcode", "name": "homing1"},
        {"event": "Connected", "command": "$21=1", "type": "gcode", "name": "homing2"},
        {"event": "Connected", "command": "$H", "type": "gcode", "name": "homing3"},
        {"event": "Connected", "command": "$21=0", "type": "gcode", "name": "homing4"},
        {"event": "Connected", "command": "ENC O2 S1", "type": "gcode", "name": "enclosure"},
        {"event": "Connected", "command": "$H", "type": "gcode", "name": "off", "enabled": False},
        {"event": "PrintDone", "command": "$H", "type": "gcode", "name": "other event"},
    ]
    grbl = SimGrbl(phys=(100, 100))
    p = make_plugin(tmp_path, grbl, __global__={("events", "subscriptions"): subs})
    assert p._safety_status()["event_homing"] == ["homing1", "homing2", "homing3", "homing4"]


# ------------------------------------------------- park before power-off
def test_park_before_power_off_moves_only_the_axes_near_an_edge(tmp_path):
    grbl = SimGrbl(phys=(200, 200))
    p = make_plugin(tmp_path, grbl)  # dry_run stays on: no plug, no shutdown
    connect_and_wait(p)
    draw(p, ["G90", "G1 X360 Y20 F3000", "G1 X300 Y20"])
    assert grbl.phys == [300, 20]
    p._power_off_sequence()
    assert grbl.phys == [300, 50]  # X was 70 mm from its edge: untouched
    assert "parked" in p._park_last[1]
    assert grbl.crashed is None
    # The parked sector is on disk before power goes -- plus the exact box of
    # the park move (our own motion is pinned), which leaves the next boot's
    # escape unchanged: the sector already allows a move on both axes.
    saved = st.safety.load_state(os.path.join(str(tmp_path), st.SAFETY_STATE_FILE))
    assert (saved["x"], saved["y"], saved["unknown"]) == ([185.0, 370.0], [0.0, 200.0], False)
    assert st.safety.box_from_state(saved) == ((300.0, 300.0), (20.0, 50.0))
    grbl.power_on()
    assert make_plugin(tmp_path, grbl)._safety_status()["escape"] == [-92.5, 100.0]


def test_park_corner_and_already_clear(tmp_path):
    grbl = SimGrbl(phys=(200, 200))
    p = make_plugin(tmp_path, grbl, park_margin=40)
    connect_and_wait(p)
    draw(p, ["G90", "G1 X365 Y395 F3000"])
    assert "parked" in p.park_for_power_off()
    assert grbl.phys == [330, 360]
    sent = len(p._printer.sent)
    assert p.park_for_power_off().startswith("not needed")
    assert p._printer.sent[sent:] == ["G4 P0", "$G"]  # just the sync, no motion


def test_park_needs_a_known_position(tmp_path):
    grbl = SimGrbl(phys=(360, 390))
    p = make_plugin(tmp_path, grbl, safety_enabled=False)
    p.on_event(st.Events.CONNECTED, {})  # nobody homed since the reset
    assert "position unknown" in p.park_for_power_off()
    assert grbl.phys == [360, 390]
    p2 = make_plugin(tmp_path, grbl, park_enabled=False)
    assert p2.park_for_power_off() == "disabled"


def test_park_waits_for_boot_safety(tmp_path):
    grbl = SimGrbl(phys=(360, 390))
    p = make_plugin(tmp_path, grbl)  # enabled, controller not connected yet: guard armed
    assert "boot-safety" in p.park_for_power_off()


# ------------------------------------------ stray "ok"s (BGS "?\n" polls)
def test_stray_ok_does_not_count_as_homing_done(tmp_path):
    # Real table: BGS polls with "?\n"; GRBL answers the empty line with "ok",
    # and while it is homing those oks queue up and arrive in a burst. One of
    # them must never be taken as "$H finished" -- here homing actually fails.
    grbl = SimGrbl(phys=(100, 100))
    orig = grbl.handle

    def stray_ok_then_fail(cmd):
        if cmd.strip().upper().startswith("$H"):
            return ["ok", "ALARM:9"]  # stray ok from a status poll, then the real answer
        return orig(cmd)

    grbl.handle = stray_ok_then_fail
    p = make_plugin(tmp_path, grbl)
    connect_and_wait(p)
    assert p._safety_state == "failed" and "ALARM:9" in p._safety_message
    with p._tracker_lock:
        assert not p._tracker.frame_valid
    assert not p._wait_for_safe_position()


def test_stray_ok_does_not_end_the_escape_early(tmp_path):
    grbl = SimGrbl(phys=(200, 200))
    p1 = make_plugin(tmp_path, grbl)
    connect_and_wait(p1)
    draw(p1, ["G90", "G1 X355 Y390 F3000"])
    grbl.power_on()
    orig = grbl.handle

    def escape_alarms_after_stray_ok(cmd):
        if cmd.startswith("G1 X-92.50"):
            return ["ok", "ALARM:1"]  # stray ok, then a hard-limit alarm mid-escape
        return orig(cmd)

    grbl.handle = escape_alarms_after_stray_ok
    p2 = make_plugin(tmp_path, grbl)
    homings = len(grbl.homing_from)
    connect_and_wait(p2)
    assert p2._safety_state == "failed" and not p2._safety_last["escaped"]
    assert len(grbl.homing_from) == homings  # never homed next to the edge


# ------------------------------------------------ startup: one connect, one run
def test_startup_and_replayed_connected_event_run_the_sequence_once(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "STARTUP_CONNECT_CHECK_SECONDS", 0.2)
    grbl = SimGrbl(phys=(100, 100))
    p = make_plugin(tmp_path, grbl)
    p.on_after_startup()                 # printer already operational...
    connect_and_wait(p)                  # ...and OctoPrint replays the Connected event
    threading.Event().wait(0.5)          # past the fallback check
    assert p._safety_ready.wait(10)
    assert len(grbl.homing_from) == 1


def test_startup_fallback_when_no_connected_event_arrives(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "STARTUP_CONNECT_CHECK_SECONDS", 0.1)
    grbl = SimGrbl(phys=(100, 100))
    p = make_plugin(tmp_path, grbl)
    p.on_after_startup()
    for _ in range(100):
        if grbl.homing_from:
            break
        threading.Event().wait(0.05)
    assert p._safety_ready.wait(10)
    assert len(grbl.homing_from) == 1



# ------------------------- don't mistake "still drawing" for "frozen"
def test_stuck_threshold_waits_for_the_queued_eraser_sweeps(tmp_path):
    # 2026-12-03: the eraser's last ~15 queued moves needed ~2 min after the
    # last line was acked; a fixed 20 s made the plugin reset GRBL mid-sweep.
    grbl = SimGrbl(phys=(200, 200))
    p = make_plugin(tmp_path, grbl)
    connect_and_wait(p)
    assert p._stuck_reconnect_after() == pytest.approx(20.0)  # nothing queued
    lines, x, y = ["G1 F2000"], 0, 300
    for _ in range(8):
        x = 370 - x
        lines.append("G1 X{} Y{}".format(x, y))
        y += 4
        lines.append("G1 X{} Y{}".format(x, y))
    p._printer.commands(lines)
    assert p._stuck_reconnect_after() > 150  # 20 + 1.5 x ~106 s
    with p._tracker_lock:
        p._tracker.mark_idle()
    assert p._stuck_reconnect_after() == pytest.approx(20.0)


# ------------------------------- the Pi's wall clock jumps by hours at boot
def test_wall_clock_step_during_homing_does_not_abort_the_cycle(tmp_path, monkeypatch):
    # 2026-12-04 06:01: no RTC, so the Pi booted at fake-hwclock's "22:17" and
    # NTP stepped the clock +7h43m while $H ran. Every wall-clock timeout
    # expired at once: the cycle gave up on a homing that finished 47 s later.
    import time as _time
    grbl = SimGrbl(phys=(100, 100))
    orig = grbl.handle
    held = []

    def slow_homing(cmd):  # GRBL answers nothing while homing, $G included
        up = cmd.strip().upper()
        if up.startswith("$H") or (held and up == "$G"):
            held.extend(orig(cmd))
            return []
        return orig(cmd)

    grbl.handle = slow_homing
    p = make_plugin(tmp_path, grbl)
    real_time = _time.time

    def ntp_step_then_finish_homing():
        while not held:
            _time.sleep(0.02)
        _time.sleep(0.3)
        monkeypatch.setattr(_time, "time", lambda: real_time() + 7 * 3600 + 43 * 60)
        _time.sleep(0.6)
        for line in list(held):
            p.on_gcode_received(None, line)

    t = threading.Thread(target=ntp_step_then_finish_homing)
    t.start()
    p.on_event(st.Events.CONNECTED, {})
    assert p._wait_for_safe_position(), p._safety_gate_error
    t.join(5)
    assert p._safety_state == "done" and p._safety_blocking is None
    assert len(grbl.homing_from) == 1


def test_wait_for_uses_the_monotonic_clock(monkeypatch):
    import time as _time
    ev = threading.Event()
    monkeypatch.setattr(_time, "time", lambda: 1e10)  # wall clock way ahead: irrelevant
    threading.Timer(0.2, ev.set).start()
    assert st._wait_for(ev, 5)
    assert not st._wait_for(threading.Event(), 0.15)


# ------------------------------------------------- power-off when the plug is unreachable
class FlakyPlug(object):
    def __init__(self, failures):
        self.failures = failures
        self.calls = []

    def off(self, delay):
        self.calls.append(delay)
        if self.failures:
            self.failures -= 1
            raise st.PlugError("POST http://192.168.1.250/rpc failed: [Errno 113] No route to host")


RESTART = ("server", "commands", "systemRestartCommand")


def poweroff_plugin(tmp_path, monkeypatch, plug, grbl=None, **overrides):
    monkeypatch.setattr(st, "POWEROFF_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(st, "make_plug", lambda *a, **k: plug)
    popen = []
    monkeypatch.setattr(st.subprocess, "Popen", lambda cmd, shell=False: popen.append(cmd))
    settings = {"dry_run": False, "shutdown_pi": True, "plug_type": "shelly2", "plug_host": "192.168.1.250",
                "poweroff_retry_minutes": 0.002,  # ~0.1 s of retries
                "__global__": {RESTART: "sudo shutdown -r now"}}
    settings.update(overrides)
    p = make_plugin(tmp_path, grbl or SimGrbl(phys=(200, 200)), **settings)
    shutdowns = []
    p._shutdown_pi = lambda: shutdowns.append(True)
    return p, popen, shutdowns


def test_power_off_retries_through_a_network_blip(tmp_path, monkeypatch):
    plug = FlakyPlug(failures=3)
    p, popen, shutdowns = poweroff_plugin(tmp_path, monkeypatch, plug, poweroff_retry_minutes=1)
    p._power_off_sequence()
    assert len(plug.calls) == 4
    assert shutdowns == [True] and popen == []
    assert p._last_error is None


def test_power_off_reboots_once_when_the_network_stays_dead(tmp_path, monkeypatch):
    # 2026-12-03 22:10: Wi-Fi hung since an under-voltage at 21:16 -> one
    # failed request and the table stayed on all night.
    plug = FlakyPlug(failures=10 ** 6)
    p, popen, shutdowns = poweroff_plugin(tmp_path, monkeypatch, plug)
    p._power_off_sequence()
    assert len(plug.calls) > 1
    assert popen == ["sudo shutdown -r now"] and shutdowns == []
    assert os.path.exists(os.path.join(str(tmp_path), st.POWEROFF_PENDING_FILE))

    # After the reboot: no autostart, home, then power off (Wi-Fi works again).
    plug2 = FlakyPlug(failures=0)
    grbl = SimGrbl(phys=(0, 0))
    p2, popen2, shutdowns2 = poweroff_plugin(tmp_path, monkeypatch, plug2, grbl=grbl,
                                             enabled=True, autostart_on_boot=True)
    assert p2._poweroff_after_reboot
    assert not os.path.exists(os.path.join(str(tmp_path), st.POWEROFF_PENDING_FILE))  # one boot only
    p2._maybe_autostart(reason="startup")
    assert not p2._autostart_inflight
    connect_and_wait(p2)
    p2._resume_power_off()
    assert plug2.calls == [60] and shutdowns2 == [True] and popen2 == []
    assert grbl.phys == [50, 50]  # parked away from the home corner first
    assert not p2._poweroff_after_reboot


def test_power_off_after_the_reboot_never_reboots_again(tmp_path, monkeypatch):
    plug = FlakyPlug(failures=10 ** 6)
    p, popen, _ = poweroff_plugin(tmp_path, monkeypatch, plug)
    p._power_off_sequence()
    p2, popen2, shutdowns2 = poweroff_plugin(tmp_path, monkeypatch, plug)
    connect_and_wait(p2)
    p2._resume_power_off()
    assert popen2 == [] and shutdowns2 == []
    assert "power-off failed" in p2._last_error


def test_stale_power_off_request_is_ignored(tmp_path, monkeypatch):
    import time as _time
    st.safety.save_state_atomic(os.path.join(str(tmp_path), st.POWEROFF_PENDING_FILE),
                                {"version": 1, "created": _time.time() - 3 * 3600, "error": "x"})
    p, _, _ = poweroff_plugin(tmp_path, monkeypatch, FlakyPlug(0))
    assert p._poweroff_after_reboot is None
    assert not os.path.exists(os.path.join(str(tmp_path), st.POWEROFF_PENDING_FILE))


def test_starting_a_cycle_cancels_the_power_off_retries(tmp_path, monkeypatch):
    plug = FlakyPlug(failures=10 ** 6)
    p, popen, shutdowns = poweroff_plugin(tmp_path, monkeypatch, plug, poweroff_retry_minutes=1)
    t = threading.Thread(target=p._power_off_sequence)
    t.start()
    while len(plug.calls) < 2:
        threading.Event().wait(0.01)
    with p._lock:
        p._running = True  # the user (or the Shelly waker) started a new cycle
    t.join(5)
    assert not t.is_alive()
    assert popen == [] and shutdowns == []
    assert p._poweroff_status.startswith("cancelled")


# --- a homing cut short must not turn into "home from anywhere" (2026-12-05) ---

def _far_corner_then_blackout(tmp_path):
    """Session 1 homes and draws into the far corner, then the power goes."""
    grbl = SimGrbl(phys=(200, 200))
    p1 = make_plugin(tmp_path, grbl)
    connect_and_wait(p1)
    draw(p1, ["G90", "G1 X100 Y100 F3000", "G1 X355 Y390"])
    grbl.power_on()
    return grbl, os.path.join(str(tmp_path), st.SAFETY_STATE_FILE)


# Boot 2 starts from the saved quadrant (X 185-370, Y 200-400) and escapes
# (-92.5, -100); homing's box is then escape box .. home:
AT_HOMING = ((0.0, 277.5), (0.0, 300.0))


def test_homing_cut_short_still_escapes_at_the_next_boot(tmp_path):
    # The real table: an OctoPrint restart landed in the middle of the boot-
    # safety homing; the next boot read "unknown", homed without escaping and
    # the carriage ground along the left edge (ALARM:9, twice).
    grbl, state_file = _far_corner_then_blackout(tmp_path)
    p2 = make_plugin(tmp_path, grbl)
    at_cut = {}
    orig = grbl.handle

    def restart_mid_homing(cmd):
        if cmd.strip().upper().startswith("$H"):
            assert p2._persister.flush(5)
            at_cut["state"] = st.safety.load_state(state_file)  # on the SD card when power goes
            grbl.phys = [0.0, grbl.phys[1]]  # X reached its edge, Y hadn't moved yet
            return ["ALARM:9"]
        return orig(cmd)

    grbl.handle = restart_mid_homing
    connect_and_wait(p2)
    assert at_cut["state"]["unknown"] is True  # the sectors alone: "anywhere"
    assert st.safety.box_from_state(at_cut["state"]) == AT_HOMING

    # The next boot, from what was on disk at the cut.
    st.safety.save_state_atomic(state_file, at_cut["state"])
    grbl.handle = orig
    grbl.power_on()
    p3 = make_plugin(tmp_path, grbl)
    dx, dy = p3._safety_status()["escape"]
    assert dx == pytest.approx(46.25, abs=0.06) and dy == pytest.approx(50.0)  # towards the middle
    start = tuple(grbl.phys)
    connect_and_wait(p3)
    assert p3._safety_state == "done", p3._safety_message
    assert grbl.crashed is None
    assert grbl.homing_from[-1] == pytest.approx((start[0] + 46.25, start[1] + 50.0))
    # Homed: the pin is dropped, plain sectors again.
    assert p3._persister.flush(5)
    saved = st.safety.load_state(state_file)
    assert "box" not in saved and saved["cells"] == [0, 0, 0, 0]


def test_failed_homing_keeps_the_box_until_motion_leaves_it(tmp_path):
    grbl, state_file = _far_corner_then_blackout(tmp_path)
    p2 = make_plugin(tmp_path, grbl)
    orig = grbl.handle

    def failing_home(cmd):
        if cmd.strip().upper().startswith("$H"):
            grbl.phys = [0.0, grbl.phys[1]]
            return ["ALARM:9"]
        return orig(cmd)

    grbl.handle = failing_home
    connect_and_wait(p2)
    assert p2._safety_state == "failed"
    assert p2._persister.flush(5)
    assert st.safety.box_from_state(st.safety.load_state(state_file)) == AT_HOMING
    # Someone moves the carriage outside that box: the pin no longer holds it.
    p2._printer.commands(["G91", "G1 X300 F1000", "G90"])
    assert p2._persister.flush(5)
    assert "box" not in st.safety.load_state(state_file)


def test_cut_during_the_escape_still_escapes_next_boot(tmp_path):
    grbl, state_file = _far_corner_then_blackout(tmp_path)
    bounds = st.safety.Bounds(0.0, W, 0.0, H)
    box = AT_HOMING  # what a cut-short homing leaves
    st.safety.save_state_atomic(state_file, st.safety.state_payload(
        st.safety.region_of(box, bounds), bounds, box=box))
    grbl.phys = [0.0, 290.0]
    grbl.power_on()
    p = make_plugin(tmp_path, grbl)
    at_cut = {}
    orig = grbl.handle

    def snapshot_after_escape_line(cmd):
        if cmd.strip().upper() == "G90" and "G1" in " ".join(ours(p)) and not at_cut:
            assert p._persister.flush(5)
            at_cut["state"] = st.safety.load_state(state_file)
        return orig(cmd)

    grbl.handle = snapshot_after_escape_line
    connect_and_wait(p)
    assert p._safety_state == "done", p._safety_message
    # Cut while the escape was moving: the box covers the whole escape path.
    st.safety.save_state_atomic(state_file, at_cut["state"])
    grbl.handle = orig
    grbl.phys = [23.0, 315.0]  # somewhere along that path
    grbl.power_on()
    p2 = make_plugin(tmp_path, grbl)
    dx, dy = p2._safety_status()["escape"]
    assert dx > 0 and dy > 0
    connect_and_wait(p2)
    assert p2._safety_state == "done", p2._safety_message
    assert grbl.crashed is None


# ---- a print that starts before homing is done (f1sisyphus, race day 2026-12-06)
FILE_TAGS = {"source:file", "filepos:0", "fileline:1"}
CIRCUIT = ["G1 X20 Y30 F3000", "G90", "G1 X40 Y30", "G1 X40 Y60", "G1 X20 Y60"]


def _until(cond, timeout=5.0):
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


def start_print_early(p, lines):
    """PrintStarted pauses the print, but OctoPrint pulls file lines until the
    pause takes effect (a held line doesn't wait for an ok)."""
    p._printer.printing = True
    p.on_event(st.Events.PRINT_STARTED, {"path": "circuits/x.gcode"})
    p._printer.commands(lines, tags=FILE_TAGS)


def test_early_print_lines_are_held_and_sent_first_when_it_resumes(tmp_path):
    grbl = SimGrbl(phys=(100, 100))
    p = make_plugin(tmp_path, grbl)
    start_print_early(p, CIRCUIT)
    assert p._printer.paused
    assert p._printer.dropped == CIRCUIT  # nothing reached GRBL, the G90 included
    assert p._guard_held == CIRCUIT
    connect_and_wait(p)
    assert _until(lambda: not p._printer.paused), "the print was never resumed"
    sent = p._printer.sent
    # Homing first, then every held line in file order, then the resume.
    assert sent.index("$H") < len(sent) - len(CIRCUIT)
    assert sent[-len(CIRCUIT):] == CIRCUIT
    assert p._printer.resumed_after == len(sent)
    assert grbl.crashed is None and grbl.phys == [20, 60]
    assert p._guard_held == [] and p._guard_dropped == 0


def test_other_motion_is_still_dropped_not_replayed(tmp_path):
    grbl = SimGrbl(phys=(100, 100))
    p = make_plugin(tmp_path, grbl)
    p._printer.commands(["G1 X10 Y10 F3000"])  # a plugin's command, not a print
    connect_and_wait(p)
    assert "G1 X10 Y10 F3000" not in p._printer.sent
    assert p._guard_held == []


def test_cancelled_early_print_forgets_its_held_lines(tmp_path):
    grbl = SimGrbl(phys=(100, 100))
    p = make_plugin(tmp_path, grbl)
    start_print_early(p, CIRCUIT)
    p._printer.printing = p._printer.paused = False
    p.on_event(st.Events.PRINT_CANCELLED, {"path": "circuits/x.gcode"})
    assert p._guard_held == []
    connect_and_wait(p)
    assert not any(c in p._printer.sent for c in CIRCUIT[2:])


def test_print_that_did_not_pause_is_cancelled_not_resumed_with_a_hole(tmp_path):
    grbl = SimGrbl(phys=(100, 100))
    p = make_plugin(tmp_path, grbl)
    p._printer.pause_print = lambda: None  # the pause never takes effect
    start_print_early(p, CIRCUIT)
    connect_and_wait(p)
    assert _until(lambda: getattr(p._printer, "cancelled", False))
    assert not any(c in p._printer.sent for c in CIRCUIT[2:])


def test_too_many_held_lines_cancel_the_print(tmp_path, monkeypatch):
    monkeypatch.setattr(st, "GUARD_HOLD_MAX_LINES", 3)
    grbl = SimGrbl(phys=(100, 100))
    p = make_plugin(tmp_path, grbl)
    start_print_early(p, CIRCUIT)
    assert len(p._guard_held) == 3 and p._guard_held_overflow
    connect_and_wait(p)
    assert _until(lambda: getattr(p._printer, "cancelled", False))
    assert not any(c in p._printer.sent for c in CIRCUIT[2:])


def test_failed_homing_leaves_the_early_print_paused(tmp_path):
    grbl = SimGrbl(phys=(100, 100))
    p = make_plugin(tmp_path, grbl)

    def failing_home(cmd, _orig=grbl.handle):
        if cmd.strip().upper().startswith("$H"):
            return ["ALARM:9"]
        return _orig(cmd)

    grbl.handle = failing_home
    start_print_early(p, CIRCUIT)
    connect_and_wait(p)
    assert p._safety_state == "failed"
    assert p._printer.paused and not getattr(p._printer, "cancelled", False)
    assert not any(c in p._printer.sent for c in CIRCUIT[2:])


# ---- helpers for f1sisyphus
def test_wait_until_safe(tmp_path):
    grbl = SimGrbl(phys=(100, 100))
    p = make_plugin(tmp_path, grbl)
    ok, why = p.wait_until_safe(timeout=0.05)
    assert not ok and "did not finish" in why
    waiter = {}
    t = threading.Thread(target=lambda: waiter.update(r=p.wait_until_safe(timeout=10)))
    t.start()
    connect_and_wait(p)
    t.join(10)
    assert waiter["r"] == (True, "done")


def test_wait_until_safe_reports_a_failed_homing(tmp_path):
    grbl = SimGrbl(phys=(100, 100))
    p = make_plugin(tmp_path, grbl)
    grbl.handle = (lambda cmd, _orig=grbl.handle:
                   ["ALARM:9"] if cmd.strip().upper().startswith("$H") else _orig(cmd))
    connect_and_wait(p)
    ok, why = p.wait_until_safe(timeout=1)
    assert not ok and "homing failed" in why


def test_wait_until_safe_when_the_feature_is_off(tmp_path):
    p = make_plugin(tmp_path, SimGrbl(phys=(100, 100)), safety_enabled=False)
    assert p.wait_until_safe(timeout=0.01) == (True, "boot safety disabled")


def test_commanded_position(tmp_path):
    grbl = SimGrbl(phys=(100, 100))
    p = make_plugin(tmp_path, grbl)
    assert p.commanded_position() is None  # not homed yet
    connect_and_wait(p)
    assert p.commanded_position() == (0.0, 0.0)
    p._printer.commands(["G1 X120.5 Y300 F3000"])
    assert p.commanded_position() == (120.5, 300.0)


class FakeFiles(object):
    def __init__(self, names):
        self.names = names

    def list_files(self, path=None, recursive=True):
        return {"local": {n: {"type": "machinecode", "path": "{}/{}".format(path, n)} for n in self.names}}


def test_next_eraser_rotates_like_the_cycle(tmp_path):
    p = make_plugin(tmp_path, SimGrbl(phys=(100, 100)), eraser_index=0)
    p._file_manager = FakeFiles(["wiper_2.gcode", "wiper_1.gcode"])
    assert p.next_eraser() == "eraser/wiper_1.gcode"
    assert p.next_eraser() == "eraser/wiper_2.gcode"
    assert p.next_eraser() == "eraser/wiper_1.gcode"
    p._file_manager = FakeFiles([])
    assert p.next_eraser() is None


def test_helpers_are_exported():
    st.__plugin_load__()
    for name in ("wait_until_safe", "next_eraser", "commanded_position", "park_for_power_off"):
        assert name in st.__plugin_helpers__
