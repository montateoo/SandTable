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
    p.dev, p.bridge, p.upcoming, p.sent = dev, bridge, upcoming, sent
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
    plugin._wait_deadline = datetime.datetime.now(UTC) - datetime.timedelta(seconds=1)
    plugin._poll_session_live()
    assert plugin._phase == f1.race.PHASE_IDLE
    assert ("POST", "/sleep") in plugin.bridge.calls
    assert ("Switch.Set", {"on": True, "toggle_after": 60}) in plugin.dev.log
    assert "never went live" in plugin._last_error


def test_wait_for_live_keeps_waiting_before_the_deadline(plugin):
    plugin._phase = f1.race.PHASE_WAIT_FOR_LIVE
    plugin._upcoming_session = dict(ABU_DHABI)
    plugin._wait_deadline = datetime.datetime.now(UTC) + datetime.timedelta(minutes=30)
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
    plugin._begin_draw_circuit()
    assert files.added == ["circuits/19.gcode"]
