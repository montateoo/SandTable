"""Glue checks for octoprint-f1sisyphus/__init__.py (added 2026-12-05).

Drives the real plugin class against stubbed OctoPrint, a fake Shelly, a fake
OpenF1 and a fake live bridge: the self-healing schedule keeper, the
WAIT_FOR_LIVE give-up, the dormant-bridge activate/sleep calls, the chequered
flag without LEDs, and the table clamp.
"""
import datetime
import logging
import os
import sys
import types

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
F1_ROOT = os.path.join(ROOT, "octoprint-f1sisyphus")
if F1_ROOT not in sys.path:
    sys.path.insert(0, F1_ROOT)


def _ensure_octoprint_stubs():
    try:
        import octoprint.plugin  # noqa: F401
    except ImportError:
        octoprint = types.ModuleType("octoprint")
        plugin = types.ModuleType("octoprint.plugin")
        for name in ("StartupPlugin", "ShutdownPlugin", "SettingsPlugin", "TemplatePlugin",
                     "AssetPlugin", "EventHandlerPlugin", "SimpleApiPlugin", "BlueprintPlugin"):
            setattr(plugin, name, type(name, (object,), {}))
        plugin.SettingsPlugin.on_settings_save = lambda self, data: None
        events = types.ModuleType("octoprint.events")
        events.Events = type("Events", (object,), dict(
            CONNECTED="Connected", DISCONNECTED="Disconnected", PRINT_STARTED="PrintStarted",
            PRINT_DONE="PrintDone", PRINT_FAILED="PrintFailed", PRINT_CANCELLED="PrintCancelled",
            ERROR="Error"))
        util = types.ModuleType("octoprint.util")

        class RepeatedTimer(object):
            def __init__(self, interval, fn, *a, **k):
                self.fn = fn
                self.cancelled = False

            def start(self):
                pass

            def cancel(self):
                self.cancelled = True

        util.RepeatedTimer = RepeatedTimer
        octoprint.plugin, octoprint.events, octoprint.util = plugin, events, util
        sys.modules.update({"octoprint": octoprint, "octoprint.plugin": plugin,
                            "octoprint.events": events, "octoprint.util": util})
    import octoprint
    if "octoprint.filemanager" not in sys.modules:
        fm = types.ModuleType("octoprint.filemanager")
        fmu = types.ModuleType("octoprint.filemanager.util")
        fmu.StreamWrapper = lambda name, stream: stream
        fm.util = fmu
        octoprint.filemanager = fm
        sys.modules.update({"octoprint.filemanager": fm, "octoprint.filemanager.util": fmu})
    if not hasattr(sys.modules["octoprint.util"].RepeatedTimer, "cancel"):
        sys.modules["octoprint.util"].RepeatedTimer.cancel = lambda self: None


_ensure_octoprint_stubs()
import octoprint_f1sisyphus as f1  # noqa: E402

UTC = datetime.timezone.utc
CET = datetime.timezone(datetime.timedelta(hours=1))
ABU_DHABI = {"session_key": 11436, "circuit_key": 70, "country_name": "United Arab Emirates",
             "date_start": "2026-12-06T13:00:00+00:00", "meeting_key": 1302}
# The plugin's clock is frozen here: the tests used to follow the real one and
# started failing once the Abu Dhabi race (their fixture) had started.
DAY_BEFORE = datetime.datetime(2026, 12, 5, 12, 0, tzinfo=UTC)


class FakeSettings(object):
    def __init__(self, values):
        self.values = dict(values)
        self.saved = 0

    def get(self, path):
        return self.values.get(path[0])

    def get_int(self, path):
        v = self.values.get(path[0])
        return int(v) if v not in (None, "") else None

    def get_float(self, path):
        v = self.values.get(path[0])
        return float(v) if v not in (None, "") else None

    def get_boolean(self, path):
        return bool(self.values.get(path[0]))

    def set(self, path, value):
        self.values[path[0]] = value

    def save(self):
        self.saved += 1

    def global_get(self, path):
        return None


class FakeShelly(object):
    """Shared device state across ShellyClient instances."""

    def __init__(self):
        self.jobs = [
            {"id": 1, "enable": True, "timespec": "0 0 20 * * *", "calls": [{"method": "x"}]},
            {"id": 2, "enable": True, "timespec": "0 0 6 * * *", "calls": [{"method": "y"}]},
            {"id": 3, "enable": True, "timespec": "0 0 14 26 7 *",
             "calls": f1.shelly.build_wake_schedule_calls(0, 2)},
        ]
        self.unixtime = None  # None -> follow the test's clock
        self.log = []

    def client(self, host, password=None):
        dev = self

        class Client(object):
            def rpc(self, method, params=None):
                dev.log.append((method, params))
                if method == "Sys.GetStatus":
                    import time
                    return {"unixtime": dev.unixtime if dev.unixtime is not None else int(time.time())}
                if method == "Schedule.Update":
                    job = next(j for j in dev.jobs if j["id"] == params["id"])
                    job.update({k: v for k, v in params.items() if k != "id"})
                return {}

            def get_timezone(self):
                return "Europe/Rome"

            def list_schedules(self):
                return [dict(j) for j in dev.jobs]

            def create_schedule(self, timespec, calls):
                new_id = max(j["id"] for j in dev.jobs) + 1
                dev.jobs.append({"id": new_id, "enable": True, "timespec": timespec, "calls": calls})
                dev.log.append(("create", timespec))
                return new_id

            def switch_set(self, on, switch_id=0, toggle_after=None):
                dev.log.append(("Switch.Set", {"on": on, "toggle_after": toggle_after}))

        return Client()

    def writes(self):
        return [entry for entry in self.log if entry[0] in ("Schedule.Update", "create", "Schedule.Delete")]


class FakeBridge(object):
    def __init__(self, token_valid=True):
        self.calls = []
        self.token_valid = token_valid

    def request(self, method, url, timeout=None, **kwargs):
        self.calls.append((method, url.split(":8081", 1)[-1]))
        bridge = self

        class Resp(object):
            def json(self):
                return {"state": "active", "token": {"present": True, "valid": bridge.token_valid,
                                                     "expires": "2026-12-09T15:00:00+00:00",
                                                     "hours_left": 90.0 if bridge.token_valid else -1}}
        return Resp()


@pytest.fixture
def plugin(monkeypatch):
    dev = FakeShelly()
    bridge = FakeBridge()
    upcoming = {"race": dict(ABU_DHABI)}
    monkeypatch.setattr(f1.shelly, "ShellyClient", dev.client)
    monkeypatch.setattr(f1, "ZoneInfo", lambda name: CET)  # no tzdata on Windows dev boxes
    monkeypatch.setattr(f1.requests, "request", bridge.request)

    class FakeOpenF1(object):
        def __init__(self, api_base=None, timeout=None):
            self.api_base = api_base

        def get_upcoming_race(self, after_utc):
            race = upcoming["race"]
            if race and f1._parse_iso_utc(race["date_start"]) > after_utc:
                return dict(race)
            return None

        def get_location(self, session_key, driver_number, date_gt=None):
            return []

        def get_race_control(self, session_key, date_gt=None):
            return upcoming.get("race_control", [])

        def get_meeting(self, meeting_key):
            upcoming.setdefault("meeting_lookups", []).append(meeting_key)
            return {"meeting_key": meeting_key, "meeting_name": "Abu Dhabi Grand Prix"}

    monkeypatch.setattr(f1, "OpenF1Client", FakeOpenF1)
    clock = {"now": DAY_BEFORE}
    monkeypatch.setattr(f1, "_utcnow", lambda: clock["now"])

    p = f1.F1SisyphusPlugin()
    p.initialize()
    p._settings = FakeSettings(dict(
        enabled=True, dry_run=False, lead_minutes=60, shelly_host="192.168.1.250",
        shelly_switch_id=0, shelly_script_id=2, shelly_schedule_id=3,
        bridge_host="192.168.1.38", bridge_http_port=8081, bridge_active_hours=5,
        live_location_api_base="http://192.168.1.38:8081/v1",
        wait_for_live_grace_minutes=150, wait_for_live_fallback_minutes=240,
        circuits_folder="circuits", draw_circuit_name=True, table_min_x=0, table_max_x=200, table_min_y=0, table_max_y=200,
        margin=10, feedrate=6000, min_move=0.4, off_delay_seconds=60, shutdown_pi=False,
        nano_f1_lights_enabled=False, flag_poll_every_ticks=1, driver_number=12,
        live_poll_interval=3, no_data_timeout_seconds=3600, race_duration_safety_cap_minutes=180,
        schedule_check_interval_hours=6))
    p._logger = logging.getLogger("test.f1sisyphus")
    p._file_manager = types.SimpleNamespace(file_exists=lambda storage, path: True)
    sent = []
    p._printer = types.SimpleNamespace(commands=sent.append, is_printing=lambda: False,
                                       cancel_print=lambda: None)
    p._plugin_manager = types.SimpleNamespace(get_helpers=lambda *a: None,
                                              send_plugin_message=lambda *a, **k: None)
    p._identifier = "f1sisyphus"
    p._run_bg = lambda target, *args: target(*args)  # synchronous for the tests
    p.dev, p.bridge, p.upcoming, p.sent, p.clock = dev, bridge, upcoming, sent, clock
    return p


def test_keeper_moves_the_stale_july_job_to_the_next_race(plugin):
    race = plugin._ensure_next_race_schedule(reason="test")
    assert race["session_key"] == 11436
    job3 = next(j for j in plugin.dev.jobs if j["id"] == 3)
    assert job3["timespec"] == "0 0 13 6 12 *"  # 13:00 UTC race - 60 min, in CET
    assert job3["enable"] is True
    assert [j["timespec"] for j in plugin.dev.jobs[:2]] == ["0 0 20 * * *", "0 0 6 * * *"]
    assert plugin._settings.values["next_race_cache"]["circuit_key"] == 70
    assert plugin._settings.values["shelly_schedule_id"] == 3


def test_keeper_is_idempotent(plugin):
    plugin._ensure_next_race_schedule(reason="first")
    n = len(plugin.dev.writes())
    plugin._ensure_next_race_schedule(reason="second")
    assert len(plugin.dev.writes()) == n


def test_keeper_refuses_to_run_with_an_unsynced_pi_clock(plugin):
    import time
    plugin.dev.unixtime = int(time.time()) + 7 * 3600 + 43 * 60  # fake-hwclock before NTP
    assert plugin._ensure_next_race_schedule(reason="boot") is False
    assert plugin.dev.writes() == []


def test_keeper_disables_the_job_when_no_race_is_published(plugin):
    plugin.upcoming["race"] = None
    assert plugin._ensure_next_race_schedule(reason="test") is None
    job3 = next(j for j in plugin.dev.jobs if j["id"] == 3)
    assert job3["enable"] is False and job3["timespec"] == "0 0 14 26 7 *"


def test_wait_for_live_gives_up_and_still_reschedules_and_powers_off(plugin):
    plugin._phase = f1.race.PHASE_WAIT_FOR_LIVE
    plugin._upcoming_session = dict(ABU_DHABI)
    plugin._wait_deadline = f1._utcnow() - datetime.timedelta(seconds=1)
    plugin._poll_session_live()
    assert plugin._phase == f1.race.PHASE_IDLE
    assert ("POST", "/sleep") in plugin.bridge.calls
    assert ("Switch.Set", {"on": True, "toggle_after": 60}) in plugin.dev.log
    assert "never went live" in plugin._last_error


def test_wait_for_live_keeps_waiting_before_the_deadline(plugin):
    plugin._phase = f1.race.PHASE_WAIT_FOR_LIVE
    plugin._upcoming_session = dict(ABU_DHABI)
    plugin._wait_deadline = f1._utcnow() + datetime.timedelta(minutes=30)
    plugin._poll_session_live()
    assert plugin._phase == f1.race.PHASE_WAIT_FOR_LIVE
    assert plugin.bridge.calls == []


def test_activate_flags_an_expired_token(plugin):
    plugin.bridge.token_valid = False
    plugin._activate_bridge()
    assert plugin.bridge.calls == [("POST", "/activate")]
    assert "F1TV token expired" in plugin._last_error


def test_activate_with_a_valid_token_leaves_no_error(plugin):
    plugin._activate_bridge()
    assert plugin._last_error is None
    assert plugin._status()["bridge"]["state"] == "active"


def test_chequered_flag_ends_the_race_without_leds(plugin):
    plugin._phase = f1.race.PHASE_TRACKING
    plugin.upcoming["race_control"] = [
        {"date": "2026-12-06T14:35:00.000000+00:00", "category": "Flag", "flag": "CHEQUERED",
         "message": "CHEQUERED FLAG"}]
    assert plugin._poll_race_control(11436, dict(ABU_DHABI)) is True
    assert plugin._phase == f1.race.PHASE_IDLE
    assert ("POST", "/sleep") in plugin.bridge.calls


def test_reschedule_failure_does_not_keep_the_table_on(plugin, monkeypatch):
    def boom(reason=""):
        raise f1.ShellyError("Schedule.List failed")
    monkeypatch.setattr(plugin, "_ensure_next_race_schedule", boom)
    plugin._phase = f1.race.PHASE_TRACKING
    plugin._enter_complete("test")
    assert ("Switch.Set", {"on": True, "toggle_after": 60}) in plugin.dev.log
    assert plugin._phase == f1.race.PHASE_IDLE


def test_live_points_are_clamped_to_the_table(plugin):
    plugin._bounds = (0.0, 100.0, 0.0, 100.0)
    plugin._handle_point({"x": 400.0, "y": -300.0})  # far outside the calibrated track
    assert plugin.sent == ["G1 X200.00 Y0.00 F6000"]


# --- circuit outline files are named after the circuit and its location ---

PLUGIN_OUTLINE = "G1 X159.69 Y55.70 F3000\nG1 X154.01 Y60.33 F3000\n"  # 0.1.x output, like 4.gcode
CUSTOM_DRAWING = ";\n; File name: '70'\n; File type: gcode\n;\nG1 X1 Y1\n"  # another tool, like 19.gcode


class FakeFiles(object):
    def __init__(self, *paths, **kwargs):
        import tempfile
        self.paths = set(paths)
        self.contents = kwargs.get("contents", {})
        self.dir = tempfile.mkdtemp()
        self.moves = []
        self.added = []
        self.removed = []

    def file_exists(self, storage, path):
        return path in self.paths

    def move_file(self, storage, source, destination):
        self.paths.remove(source)
        self.paths.add(destination)
        self.moves.append((source, destination))

    def add_file(self, storage, path, stream, allow_overwrite=False):
        self.paths.add(path)
        self.added.append(path)

    def path_on_disk(self, storage, path):
        disk = os.path.join(self.dir, path.replace("/", "_"))
        with open(disk, "w", encoding="utf-8") as fh:
            fh.write(self.contents.get(path, PLUGIN_OUTLINE))
        return disk

    def remove_file(self, storage, path):
        self.paths.remove(path)
        self.removed.append(path)


YAS = dict(ABU_DHABI, circuit_short_name="Yas Marina Circuit", location="Yas Marina")


YAS_FILE = "circuits/yas-marina-circuit_yas-marina.gcode"


def _capture_builds(monkeypatch, fail=None):
    labels = []

    def build(*args, **kwargs):
        if fail:
            raise fail
        labels.append(kwargs.get("label"))
        return "G1 X1 Y1\n"
    monkeypatch.setattr(f1.circuit, "build_circuit_gcode", build)
    return labels


def test_keeper_rebuilds_an_older_outline_with_the_grand_prix_name(plugin, monkeypatch):
    plugin._file_manager = files = FakeFiles("circuits/70.gcode")
    labels = _capture_builds(monkeypatch)
    plugin.upcoming["race"] = dict(YAS)
    plugin._ensure_next_race_schedule(reason="test")
    assert labels == ["ABU DHABI GP"]
    assert files.added == [YAS_FILE] and files.removed == ["circuits/70.gcode"] and files.moves == []


def test_keeper_keeps_a_drawing_made_with_another_tool(plugin, monkeypatch):
    plugin._file_manager = files = FakeFiles("circuits/70.gcode", contents={"circuits/70.gcode": CUSTOM_DRAWING})
    labels = _capture_builds(monkeypatch)
    plugin.upcoming["race"] = dict(YAS)
    plugin._ensure_next_race_schedule(reason="test")
    assert labels == [] and files.added == [] and files.removed == []
    assert files.moves == [("circuits/70.gcode", YAS_FILE)]  # renamed, content untouched


def test_keeper_renames_the_older_outline_when_openf1_cannot_rebuild_it(plugin, monkeypatch):
    plugin._file_manager = files = FakeFiles("circuits/70.gcode")
    _capture_builds(monkeypatch, fail=f1.CircuitError("OpenF1 locked"))
    plugin.upcoming["race"] = dict(YAS)
    plugin._ensure_next_race_schedule(reason="test")
    assert files.moves == [("circuits/70.gcode", YAS_FILE)] and files.added == []


def test_race_day_renames_an_older_outline_instead_of_rebuilding(plugin, monkeypatch):
    plugin._file_manager = files = FakeFiles("circuits/70.gcode")
    monkeypatch.setattr(f1.circuit, "build_circuit_gcode", lambda *a, **k: pytest.fail("rebuilt"))
    plugin.upcoming["race"] = dict(YAS)
    printed = []
    plugin._printer.select_file = lambda path, sd, printAfterSelect=False: printed.append(path)
    plugin._phase = f1.race.PHASE_DRAW_CIRCUIT  # as start_race_cycle sets it
    plugin._begin_draw_circuit()
    assert files.moves == [("circuits/70.gcode", YAS_FILE)]
    assert printed == [YAS_FILE] and files.added == []


def test_keeper_caches_the_grand_prix_name_and_looks_it_up_once(plugin):
    plugin._ensure_next_race_schedule(reason="first")
    plugin._ensure_next_race_schedule(reason="second")
    assert plugin._settings.values["next_race_cache"]["meeting_name"] == "Abu Dhabi Grand Prix"
    assert plugin.upcoming["meeting_lookups"] == [1302]


def test_race_day_build_still_gets_the_cached_name(plugin, monkeypatch):
    plugin._file_manager = FakeFiles()
    labels = _capture_builds(monkeypatch)
    plugin._settings.values["next_race_cache"] = dict(YAS, meeting_name="Abu Dhabi Grand Prix")
    plugin.upcoming["race"] = dict(YAS)  # fresh from OpenF1: no meeting_name
    plugin._printer.select_file = lambda path, sd, printAfterSelect=False: None
    plugin._phase = f1.race.PHASE_DRAW_CIRCUIT  # as start_race_cycle sets it
    plugin._begin_draw_circuit()
    assert labels == ["ABU DHABI GP"]


def test_no_name_when_switched_off(plugin, monkeypatch):
    plugin._file_manager = FakeFiles()
    labels = _capture_builds(monkeypatch)
    plugin._settings.values["draw_circuit_name"] = False
    plugin.upcoming["race"] = dict(YAS)
    plugin._ensure_next_race_schedule(reason="test")
    assert labels == [None]


def test_new_outline_is_built_under_the_circuit_name(plugin, monkeypatch):
    plugin._file_manager = files = FakeFiles()
    monkeypatch.setattr(f1.circuit, "build_circuit_gcode", lambda *a, **k: "G1 X1 Y1\n")
    plugin.upcoming["race"] = dict(YAS)
    plugin._ensure_next_race_schedule(reason="test")
    assert files.added == ["circuits/yas-marina-circuit_yas-marina.gcode"]
    assert files.moves == []


def test_override_to_another_circuit_is_named_after_its_key(plugin, monkeypatch):
    plugin._file_manager = files = FakeFiles()
    monkeypatch.setattr(f1.circuit, "build_circuit_gcode", lambda *a, **k: "G1 X1 Y1\n")
    plugin.upcoming["race"] = dict(YAS)
    plugin._settings.values["circuit_key_override"] = 19  # Austria: Yas Marina names would be wrong
    plugin._printer.select_file = lambda path, sd, printAfterSelect=False: None
    plugin._phase = f1.race.PHASE_DRAW_CIRCUIT  # as start_race_cycle sets it
    plugin._begin_draw_circuit()
    assert files.added == ["circuits/19.gcode"]


# --- race day: wait for SandTable's boot safety, wipe the table, then the circuit (2026-12-06) ---

ERASER = "eraser/wiper_2.gcode"
WAKE = datetime.datetime(2026, 12, 6, 12, 1, tzinfo=UTC)  # Abu Dhabi: 13:00 UTC start, woken 60 min before


def _until(cond, timeout=5.0):
    import time
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return cond()


class TablePrinter(object):
    """Printer + SandTable helpers, all writing to one timeline."""

    def __init__(self, safe=(True, "done"), position=(0.0, 396.0)):
        self.timeline = []
        self.printing = False
        self.safe = safe
        self.position = position
        self.erasers = []

    # printer
    def commands(self, cmds, tags=None, force=False):
        for cmd in [cmds] if isinstance(cmds, str) else cmds:
            self.timeline.append(("cmd", cmd))

    def select_file(self, path, sd, printAfterSelect=False):
        self.timeline.append(("print", path))
        self.printing = True

    def is_operational(self):
        return True

    def is_printing(self):
        return self.printing

    def cancel_print(self):
        self.timeline.append(("cancel",))
        self.printing = False

    # SandTable helpers
    def wait_until_safe(self, timeout):
        self.timeline.append(("wait_until_safe", timeout))
        return self.safe

    def next_eraser(self):
        self.erasers.append(ERASER)
        return ERASER

    def commanded_position(self):
        return self.position

    def helpers(self, plugin_id, *names):
        if plugin_id != "sandtable":
            return None
        return {n: getattr(self, n) for n in names if n in ("wait_until_safe", "next_eraser", "commanded_position")}

    def prints(self):
        return [e[1] for e in self.timeline if e[0] == "print"]


@pytest.fixture
def race_day(plugin, monkeypatch):
    monkeypatch.setattr(f1, "ERASER_WATCH_SECONDS", 0.01)
    monkeypatch.setattr(f1, "ERASER_STOP_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(f1, "PRINTER_IDLE_STABLE_SECONDS", 0.0)
    plugin.clock["now"] = WAKE
    plugin._file_manager = FakeFiles(YAS_FILE)
    plugin.upcoming["race"] = dict(YAS)
    plugin._settings.values.update(table_max_x=370, table_max_y=400, erase_before_circuit=True,
                                   eraser_min_minutes_before_race=35, eraser_cutoff_minutes_before_race=10,
                                   sandtable_safety_timeout_seconds=600, eraser_feedrate=2000,
                                   wait_for_live_poll_interval=30)
    table = TablePrinter()
    plugin._printer = table
    plugin._plugin_manager = types.SimpleNamespace(get_helpers=table.helpers,
                                                   send_plugin_message=lambda *a, **k: None)
    plugin.table = table
    yield plugin
    with plugin._lock:  # let a watchdog thread still polling see the end
        plugin._phase = f1.race.PHASE_IDLE


def test_race_day_waits_for_boot_safety_then_wipes_then_draws(race_day):
    p, table = race_day, race_day.table
    ok, _ = p.start_race_cycle()
    assert ok
    assert table.timeline[0] == ("wait_until_safe", 600)  # before anything moves
    assert table.timeline[1:] == [("cmd", "G1 F2000"), ("print", ERASER)]
    assert p._phase == f1.race.PHASE_ERASE and p._status()["eraser_path"] == ERASER

    table.printing = False
    p.on_event(f1.Events.PRINT_DONE, {"path": ERASER, "name": "wiper_2.gcode"})
    # wiper_2 ends top-left (0, 396): down the left edge, then the circuit from home.
    assert table.timeline[3:] == [("cmd", "G1 X0.00 Y0.00 F3000"), ("print", YAS_FILE)]
    assert p._phase == f1.race.PHASE_DRAW_CIRCUIT

    table.printing = False
    p.on_event(f1.Events.PRINT_DONE, {"path": YAS_FILE})
    assert p._phase == f1.race.PHASE_WAIT_FOR_LIVE
    assert table.erasers == [ERASER]


def test_a_cancelled_eraser_still_gets_the_circuit_once(race_day):
    p, table = race_day, race_day.table
    p.start_race_cycle()
    table.position = (365.0, 100.0)
    table.printing = False
    p.on_event(f1.Events.PRINT_CANCELLED, {"path": ERASER})
    p.on_event(f1.Events.PRINT_FAILED, {"path": ERASER, "reason": "cancelled"})  # its twin
    assert table.prints() == [ERASER, YAS_FILE]
    assert ("cmd", "G1 X370.00 Y0.00 F3000") in table.timeline  # round the bottom-right corner
    assert p._phase == f1.race.PHASE_DRAW_CIRCUIT


def test_no_eraser_when_the_race_is_too_close(race_day):
    p, table = race_day, race_day.table
    p.clock["now"] = datetime.datetime(2026, 12, 6, 12, 40, tzinfo=UTC)  # late wake: 20 min to go
    p.start_race_cycle()
    assert table.prints() == [YAS_FILE] and table.erasers == []
    assert p._phase == f1.race.PHASE_DRAW_CIRCUIT


def test_no_eraser_when_switched_off(race_day):
    p, table = race_day, race_day.table
    p._settings.values["erase_before_circuit"] = False
    p.start_race_cycle()
    assert table.prints() == [YAS_FILE] and table.erasers == []


def test_failed_boot_safety_moves_nothing_and_ends_race_day(race_day):
    p, table = race_day, race_day.table
    table.safe = (False, "homing failed: ALARM:9")
    p.start_race_cycle()
    assert table.prints() == [] and not any(e[0] == "cmd" for e in table.timeline)
    assert "boot safety" in p._last_error and "ALARM:9" in p._last_error
    assert p._phase == f1.race.PHASE_IDLE
    assert ("Switch.Set", {"on": True, "toggle_after": 60}) in p.dev.log  # powered off
    assert ("POST", "/sleep") in p.bridge.calls


def test_stopped_while_waiting_for_boot_safety_prints_nothing(race_day):
    p, table = race_day, race_day.table

    def stop_meanwhile(timeout):
        p._stop_cycle()
        return True, "done"
    table.wait_until_safe = stop_meanwhile
    p.start_race_cycle()
    assert table.prints() == [] and p._phase == f1.race.PHASE_IDLE


def test_older_sandtable_without_helpers_draws_the_circuit_as_before(race_day):
    p, table = race_day, race_day.table
    p._plugin_manager.get_helpers = lambda *a: None
    p.start_race_cycle()
    assert table.prints() == [YAS_FILE]
    assert table.timeline == [("print", YAS_FILE)]


def test_eraser_still_running_at_the_cutoff_is_stopped_for_the_circuit(race_day):
    p, table = race_day, race_day.table
    p.start_race_cycle()
    assert table.prints() == [ERASER]
    p.clock["now"] = datetime.datetime(2026, 12, 6, 12, 50, 5, tzinfo=UTC)  # 10 min before the start
    assert _until(lambda: ("cancel",) in table.timeline)
    p.on_event(f1.Events.PRINT_CANCELLED, {"path": ERASER})
    assert table.prints() == [ERASER, YAS_FILE]
    assert table.timeline.count(("cancel",)) == 1


def test_cutoff_without_a_stop_event_still_draws_the_circuit(race_day):
    p, table = race_day, race_day.table
    p.start_race_cycle()
    p.clock["now"] = datetime.datetime(2026, 12, 6, 12, 55, tzinfo=UTC)
    assert _until(lambda: table.prints() == [ERASER, YAS_FILE])
    assert p._phase == f1.race.PHASE_DRAW_CIRCUIT


def test_failed_circuit_print_still_waits_for_the_race(race_day):
    p, table = race_day, race_day.table
    p._settings.values["erase_before_circuit"] = False
    p.start_race_cycle()
    p.on_event(f1.Events.PRINT_FAILED, {"path": "eraser/other.gcode"})  # not ours: ignored
    assert p._phase == f1.race.PHASE_DRAW_CIRCUIT
    p.on_event(f1.Events.PRINT_FAILED, {"path": YAS_FILE, "reason": "error"})
    assert p._phase == f1.race.PHASE_WAIT_FOR_LIVE
