# coding=utf-8
"""OctoPrint-F1Sisyphus: race-day lifecycle for the Sisyphus table.

On race day the table wakes ~1 hour before the race (triggered externally by a
Shelly schedule that this plugin itself maintains), draws the circuit's outline
from a cached/auto-generated G-code pattern, waits for the session to actually
go live, then live-traces the chosen driver's on-track position for the race's
duration, then powers off and reschedules itself for the next race.

See the approved plan for the full design. In short: IDLE -> DRAW_CIRCUIT ->
WAIT_FOR_LIVE -> TRACKING -> COMPLETE (race.py owns the phase transitions).
"""

from __future__ import absolute_import

import datetime
import io
import os
import subprocess
import threading
import time

import flask
import requests

import octoprint.filemanager.util
import octoprint.plugin
from octoprint.events import Events
from octoprint.util import RepeatedTimer

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    from backports.zoneinfo import ZoneInfo

from . import circuit
from . import lettering
from . import race
from . import shelly
from .circuit import CircuitError
from .openf1 import OpenF1Client, OpenF1Error
from .shelly import ShellyError

# Standard race distance per circuit_key, used only for predictive "last lap" LED
# lighting (turn white during the actual final lap, not just once it's already
# over). Neither OpenF1 nor Jolpica/Ergast expose a *scheduled* lap count ahead
# of a race (verified live during planning -- Jolpica's races.json schedule
# endpoint has no laps field at all; results.json's "laps" is only populated
# after the race finishes). Standard distances are public knowledge and rarely
# change, so this small table is the practical choice. An unlisted circuit_key
# just means predictive last-lap is skipped -- the CHEQUERED-flag finish
# detection in _poll_position works regardless.
CIRCUIT_LAP_COUNTS = {
    19: 71,  # Austria (Red Bull Ring) -- used throughout this plugin's replay testing
    4: 70,   # Hungary (Hungaroring) -- next race as of 2026-07-19, confirmed via OpenF1
    70: 58,  # Abu Dhabi (Yas Marina) -- circuit_key confirmed via OpenF1 2026-12-05
}

PUBLIC_OPENF1 = "https://api.openf1.org/v1"

# The Pi has no RTC: after boot its clock is fake-hwclock's last save until NTP
# steps it ~1 min later. The schedule keeper waits this long before its first
# run, and also refuses to run while the Pi's clock disagrees with the Shelly's
# (always on, NTP-synced) by more than CLOCK_TOLERANCE_SECONDS.
SCHEDULE_FIRST_CHECK_SECONDS = 180
CLOCK_TOLERANCE_SECONDS = 300

# Race day, eraser -> circuit (added 2026-12-06): how often the eraser cut-off
# is checked, how long a cancelled eraser gets to report it stopped, and how
# long OctoPrint gets to go back to "Operational" before the circuit is loaded
# (select_file quietly does nothing while it is still finishing).
ERASER_WATCH_SECONDS = 5.0
ERASER_STOP_WAIT_SECONDS = 120.0
PRINTER_IDLE_WAIT_SECONDS = 60.0
PRINTER_IDLE_STABLE_SECONDS = 1.0

# OpenF1 race_control `flag` values (category="Flag") mapped to nanoled's
# SOLID:<name> colors. BLUE (let-a-leader-past) is informational, not a
# race-state flag, so it's deliberately absent here and ignored.
FLAG_TO_LED_COLOR = {
    "RED": "RED",
    "YELLOW": "YELLOW",
    "DOUBLE YELLOW": "YELLOW",
    "GREEN": "GREEN",
    "CLEAR": "GREEN",
}


class F1SisyphusPlugin(
    octoprint.plugin.SettingsPlugin,
    octoprint.plugin.AssetPlugin,
    octoprint.plugin.TemplatePlugin,
    octoprint.plugin.StartupPlugin,
    octoprint.plugin.SimpleApiPlugin,
    octoprint.plugin.EventHandlerPlugin,
):
    # ------------------------------------------------------------------ setup
    def initialize(self):
        self._lock = threading.RLock()
        self._phase = race.PHASE_IDLE
        self._upcoming_session = None
        self._wait_timer = None
        self._tracking_timer = None
        self._bounds = None
        self._last_table_pos = None
        self._last_seen_date = None
        self._last_progress_time = None
        self._tracking_started_at = None
        self._points_drawn = 0
        self._current_circuit_path = None
        self._current_eraser_path = None
        self._last_error = None
        self._next_scheduled_race = None
        self._openf1 = None
        self._location_openf1 = None
        self._replay_running = False
        self._replay_path = None
        self._nano_helpers = None
        self._flag_poll_tick = 0
        self._last_seen_flag_date = None
        self._last_led_color = None
        self._last_lap_lit = False
        self._bridge_status = None
        self._wait_deadline = None
        self._keeper_lock = threading.Lock()
        self._keeper_started = False

    def _get_openf1(self):
        if self._openf1 is None:
            self._openf1 = OpenF1Client(api_base=self._settings.get(["api_base"]))
        return self._openf1

    def _get_location_client(self):
        """get_location() specifically needs to go through the local live
        bridge (f1sisyphus_location_bridge.py) instead of real OpenF1, since
        OpenF1's /location is paywalled during live 2026 sessions -- every
        other call (schedule lookups, race_control, etc.) stays on the
        normal client via _get_openf1(). Falls back to the normal client
        when live_location_api_base isn't configured, so this is a no-op
        until the bridge is actually set up."""
        base = (self._settings.get(["live_location_api_base"]) or "").strip()
        if not base:
            return self._get_openf1()
        if self._location_openf1 is None:
            self._location_openf1 = OpenF1Client(api_base=base)
        return self._location_openf1

    def _get_nano(self):
        """Returns the nanoled plugin's exposed helper methods (set_pattern,
        set_solid, flicker_rainbow, flash_white), or None if F1-mode lighting
        is off or the nanoled plugin isn't installed/enabled -- a soft
        dependency, never a hard failure for the race lifecycle itself."""
        if not self._settings.get_boolean(["nano_f1_lights_enabled"]):
            return None
        if self._nano_helpers is None:
            helpers = self._plugin_manager.get_helpers(
                "nanoled", "set_pattern", "set_solid", "flicker_rainbow", "flash_white"
            )
            if not helpers:
                self._logger.warning("F1Sisyphus: nano_f1_lights_enabled but the nanoled plugin isn't available")
                return None
            self._nano_helpers = helpers
        return self._nano_helpers

    # --------------------------------------------------------------- settings
    def get_settings_defaults(self):
        return dict(
            enabled=False,
            dry_run=True,
            api_base="https://api.openf1.org/v1",
            driver_number=1,
            session_key="latest",
            circuit_key_override=None,
            force_live_for_testing=False,
            lead_minutes=60,
            wait_for_live_poll_interval=30,
            live_poll_interval=3,
            no_data_timeout_seconds=300,
            race_duration_safety_cap_minutes=180,
            circuits_folder="circuits",
            circuit_feedrate=3000,
            # Write the Grand Prix name ("ABU DHABI GP") beside new outlines.
            draw_circuit_name=True,
            # Race day: wipe the table with SandTable's next eraser before the
            # circuit, unless the race starts in less than
            # eraser_min_minutes_before_race. An eraser still running
            # eraser_cutoff_minutes_before_race before the start is stopped.
            erase_before_circuit=True,
            eraser_feedrate=2000,  # SandTable's own (wiper_2 has no F of its own)
            eraser_min_minutes_before_race=35,
            eraser_cutoff_minutes_before_race=10,
            # Nothing moves until SandTable's boot-safety escape + homing is done.
            sandtable_safety_timeout_seconds=600,
            feedrate=6000,
            table_min_x=0,
            table_max_x=200,
            table_min_y=0,
            table_max_y=200,
            margin=10,
            flip_x=False,
            flip_y=False,
            min_move=0.4,
            off_delay_seconds=60,
            shutdown_pi=True,
            shelly_host="",
            shelly_password="",
            shelly_switch_id=0,
            shelly_script_id=None,
            shelly_schedule_id=None,
            nano_f1_lights_enabled=False,
            flag_poll_every_ticks=5,
            # Live bridge (f1sisyphus_location_bridge.py) on the always-on home
            # server: dormant until /activate at wake, back to dormant via /sleep.
            bridge_host="",
            bridge_http_port=8081,
            bridge_active_hours=5,
            live_location_api_base="",
            # WAIT_FOR_LIVE gives up this long after the scheduled race start
            # (or after the fallback when the start time is unknown).
            wait_for_live_grace_minutes=150,
            wait_for_live_fallback_minutes=240,
            schedule_check_interval_hours=6,
            next_race_cache={},
            replay_target_points=3000,
        )

    def get_settings_restricted_paths(self):
        return {"admin": [["shelly_password"]]}

    def on_settings_save(self, data):
        octoprint.plugin.SettingsPlugin.on_settings_save(self, data)
        with self._lock:
            self._openf1 = None  # force re-init with the new api_base on next use
            self._location_openf1 = None

    # -------------------------------------------------------------- templates
    def get_assets(self):
        return dict(js=["js/f1sisyphus.js"], css=["css/f1sisyphus.css"])

    def get_template_configs(self):
        return [
            dict(type="settings", custom_bindings=True),
            dict(type="tab", custom_bindings=True),
        ]

    # ----------------------------------------------------------------- events
    def on_after_startup(self):
        self._logger.info("F1 Sisyphus Tracker started")
        if not self._keeper_started:
            self._keeper_started = True
            t = threading.Thread(target=self._schedule_keeper_loop, name="f1sisyphus-schedule")
            t.daemon = True
            t.start()

    def _schedule_keeper_loop(self):
        """Self-healing schedule: on every boot (the Pi runs twice a day for
        SandTable) and every few hours while up, make sure the Shelly's F1 job
        points at the next race. Before this, the job was only moved at the end
        of a completed race, so one race that never completed (July 26: expired
        F1TV token -> stuck in WAIT_FOR_LIVE) froze the schedule for months.
        time.sleep, not a Timer: Python 3.7 timers follow wall-clock steps."""
        time.sleep(SCHEDULE_FIRST_CHECK_SECONDS)
        while True:
            retry = False
            if self._settings.get_boolean(["enabled"]):
                try:
                    retry = self._ensure_next_race_schedule(reason="periodic") is False
                except (OpenF1Error, ShellyError) as exc:
                    self._logger.warning("F1Sisyphus: schedule check failed, will retry: %s", exc)
                    retry = True
                except Exception:
                    self._logger.exception("F1Sisyphus: schedule check crashed")
                    retry = True
                self._refresh_bridge_status()
            hours = self._settings.get_float(["schedule_check_interval_hours"]) or 6.0
            time.sleep(600 if retry else max(0.5, hours) * 3600)

    def on_event(self, event, payload):
        if event == Events.PRINT_DONE:
            with self._lock:
                phase = self._phase
                replay_path = self._replay_path
                eraser = self._current_eraser_path
            if phase == race.PHASE_ERASE and _print_is(payload, eraser):
                self._run_bg(self._after_eraser, "finished")
            elif phase == race.PHASE_DRAW_CIRCUIT and self._is_our_print(payload):
                self._run_bg(self._enter_wait_for_live)
            elif replay_path and self._print_matches(payload, replay_path):
                with self._lock:
                    self._replay_running = False
                    self._replay_path = None
                self._logger.info("F1Sisyphus: replay finished")
        elif event in (Events.PRINT_CANCELLED, Events.PRINT_FAILED):
            with self._lock:
                phase = self._phase
                replay_path = self._replay_path
                eraser = self._current_eraser_path
                outline = self._current_circuit_path
            # One cancel sends both events: the phase check in the handlers
            # acts on the first only.
            if phase == race.PHASE_ERASE and _print_is(payload, eraser):
                self._run_bg(self._after_eraser, "stopped ({})".format(event))
            elif phase == race.PHASE_DRAW_CIRCUIT and _print_is(payload, outline):
                self._run_bg(self._circuit_print_stopped, event)
            elif replay_path and self._print_matches(payload, replay_path):
                with self._lock:
                    self._replay_running = False
                    self._replay_path = None
                self._logger.info("F1Sisyphus: replay stopped (%s)", event)
        elif event in (Events.DISCONNECTED, Events.ERROR):
            with self._lock:
                phase = self._phase
                self._phase = race.PHASE_IDLE
                replay_was_running = self._replay_running
                self._replay_running = False
                self._replay_path = None
                self._current_eraser_path = None
            if phase != race.PHASE_IDLE:
                self._cancel_timers()
                self._stop_with_error("printer event: {}".format(event))
            elif replay_was_running:
                self._logger.warning("F1Sisyphus: replay interrupted by printer event: %s", event)

    # ------------------------------------------------------------- public ops
    def start_race_cycle(self):
        with self._lock:
            if not self._settings.get_boolean(["enabled"]):
                return False, "F1 Sisyphus is disabled in settings"
            if self._phase != race.PHASE_IDLE:
                return False, "Already running (phase={})".format(self._phase)
            if not self._printer.is_operational():
                return False, "Printer/table is not connected"
            if self._printer.is_printing():
                return False, "Refusing to start: a real print job is active"
            self._last_error = None
            _, phase = race.START
            self._phase = phase
        self._run_bg(self._begin_draw_circuit)
        return True, "Race cycle started"

    def _stop_cycle(self):
        with self._lock:
            self._phase = race.PHASE_IDLE
            self._upcoming_session = None
            self._current_circuit_path = None
            self._current_eraser_path = None
        self._cancel_timers()
        if self._printer.is_printing():
            self._printer.cancel_print()
        self._run_bg(self._sleep_bridge)
        self._logger.info("F1Sisyphus: cycle stopped by request")

    def _cancel_timers(self):
        with self._lock:
            wait_timer = self._wait_timer
            tracking_timer = self._tracking_timer
            self._wait_timer = None
            self._tracking_timer = None
        if wait_timer:
            wait_timer.cancel()
        if tracking_timer:
            tracking_timer.cancel()

    def _stop_with_error(self, message):
        with self._lock:
            self._last_error = message
        self._logger.error("F1Sisyphus: %s", message)

    # ---------------------------------------------- phase 1: IDLE -> DRAW_CIRCUIT
    def _begin_draw_circuit(self):
        self._activate_bridge()
        now_utc = _utcnow()
        circuit_key_override = self._settings.get(["circuit_key_override"])
        session_key_override = self._settings.get(["session_key"])
        if session_key_override == "latest":
            session_key_override = None

        try:
            next_race = self._get_openf1().get_upcoming_race(now_utc)
        except OpenF1Error as exc:
            self._logger.warning("F1Sisyphus: could not look up the upcoming race: %s", exc)
            next_race = None
        if next_race is None:
            # OpenF1 may be locked/rate-limited on race day: fall back to the
            # race the schedule keeper looked up (and woke us for) beforehand.
            next_race = self._cached_race_for(now_utc)
            if next_race:
                self._logger.info("F1Sisyphus: using the cached race %s", next_race.get("country_name"))
        elif not next_race.get("meeting_name"):
            # The sessions endpoint has no Grand Prix name; the keeper cached it.
            cached = self._settings.get(["next_race_cache"]) or {}
            if cached.get("meeting_name") and cached.get("meeting_key") == next_race.get("meeting_key"):
                next_race["meeting_name"] = cached["meeting_name"]

        upcoming = dict(next_race) if next_race else {}
        if circuit_key_override:
            upcoming["circuit_key"] = circuit_key_override
        if session_key_override:
            upcoming["session_key"] = session_key_override

        with self._lock:
            self._upcoming_session = upcoming

        circuit_key = upcoming.get("circuit_key")
        path = None
        if not circuit_key:
            self._logger.warning(
                "F1Sisyphus: no circuit_key available (no upcoming race and no override); skipping circuit draw"
            )
        else:
            # Name the file after the race's circuit -- unless an override points
            # at another circuit than the race's own.
            names = next_race if next_race and str(next_race.get("circuit_key")) == str(circuit_key) else None
            try:
                path = self._get_or_build_circuit_path(circuit_key, names)
            except (CircuitError, OpenF1Error) as exc:
                self._logger.warning("F1Sisyphus: circuit draw skipped (%s); proceeding to wait-for-live", exc)

        # Nothing moves before SandTable's boot-safety escape + homing is done:
        # on 2026-12-06 the circuit started while it was still settling, and
        # its first 465 lines (the GP name, 40% of the outline) were lost.
        if not self._sandtable_safe_to_move():
            return
        if path is None:
            self._enter_wait_for_live()
            return
        with self._lock:
            if self._phase != race.PHASE_DRAW_CIRCUIT:
                return  # stopped meanwhile
            self._current_circuit_path = path
        if not self._start_eraser(upcoming):
            self._print_circuit()

    def _sandtable_helper(self, name):
        """One of octoprint_sandtable's helper functions, or None (older
        SandTable or not loaded: everything here is a soft dependency)."""
        try:
            helpers = self._plugin_manager.get_helpers("sandtable", name)
        except Exception:
            return None
        return helpers.get(name) if helpers else None

    def _sandtable_safe_to_move(self):
        """Wait for SandTable's boot safety. False when the race cycle should
        not move the ball: stopped meanwhile, or the escape + homing failed
        (position unknown: then race day ends here, nothing is drawn or traced,
        the table powers off and the next race is still scheduled)."""
        wait = self._sandtable_helper("wait_until_safe")
        if wait is None:
            self._logger.info("F1Sisyphus: SandTable has no boot-safety helper: not waiting for it")
            ok, why = True, None
        else:
            timeout = self._settings.get_int(["sandtable_safety_timeout_seconds"]) or 600
            self._logger.info("F1Sisyphus: waiting for SandTable's boot-safety escape + homing before drawing")
            try:
                ok, why = wait(timeout)
            except Exception as exc:
                self._logger.exception("F1Sisyphus: SandTable boot-safety check failed")
                ok, why = False, str(exc)
        with self._lock:
            if self._phase != race.PHASE_DRAW_CIRCUIT:
                self._logger.info("F1Sisyphus: race cycle stopped while waiting for SandTable")
                return False
        if ok:
            if why:
                self._logger.info("F1Sisyphus: SandTable boot safety: %s; drawing", why)
            return True
        self._stop_with_error("SandTable boot safety: {}: not moving the ball, race day ends here".format(why))
        self._enter_complete("SandTable boot safety failed")
        return False

    def _start_eraser(self, upcoming):
        """Wipe the table with SandTable's next eraser before the circuit.
        False when it is skipped (switched off, no time, no SandTable helper
        or eraser file): then the caller prints the circuit straight away."""
        if not self._settings.get_boolean(["erase_before_circuit"]):
            return False
        race_start = _race_start(upcoming)
        now_utc = _utcnow()
        min_minutes = self._settings.get_int(["eraser_min_minutes_before_race"])
        if not race.eraser_allowed(now_utc, race_start, 35 if min_minutes is None else min_minutes):
            self._logger.info("F1Sisyphus: the race starts at %s UTC: no time for the eraser, circuit first",
                              race_start.strftime("%H:%M"))
            return False
        pick = self._sandtable_helper("next_eraser")
        if pick is None:
            self._logger.info("F1Sisyphus: SandTable has no eraser helper: circuit without wiping first")
            return False
        try:
            eraser = pick()
        except Exception:
            self._logger.exception("F1Sisyphus: could not pick an eraser")
            return False
        if not eraser:
            self._logger.warning("F1Sisyphus: SandTable's eraser folder is empty: circuit without wiping first")
            return False
        with self._lock:
            if self._phase != race.PHASE_DRAW_CIRCUIT:
                return True  # stopped meanwhile: nothing more to do
            self._phase = race.enter_erase(self._phase)
            self._current_eraser_path = eraser
        cutoff_minutes = self._settings.get_int(["eraser_cutoff_minutes_before_race"])
        cutoff = race.eraser_cutoff(race_start, 10 if cutoff_minutes is None else cutoff_minutes)
        self._logger.info("F1Sisyphus: wiping the table first: %s%s", eraser,
                          " (stopped at {} UTC if still running)".format(cutoff.strftime("%H:%M")) if cutoff else "")
        try:
            # Most eraser files set no feedrate: GRBL's is undefined after a
            # reset (SandTable sends the same line before each of its files).
            self._printer.commands("G1 F{}".format(self._settings.get_int(["eraser_feedrate"]) or 2000))
            self._printer.select_file(eraser, False, printAfterSelect=True)
        except Exception:
            self._logger.exception("F1Sisyphus: could not start the eraser %s: circuit without it", eraser)
            with self._lock:
                self._current_eraser_path = None
                if self._phase == race.PHASE_ERASE:
                    _, self._phase = race.advance_on_erase_done(self._phase)
            return False
        if cutoff is not None:
            t = threading.Thread(target=self._eraser_watchdog, args=(eraser, cutoff), name="f1sisyphus-eraser")
            t.daemon = True
            t.start()
        return True

    def _eraser_watchdog(self, eraser, cutoff):
        """Stop an eraser that is still running at `cutoff` (UTC): the circuit
        and the race start matter more than a fully wiped table."""
        while True:
            with self._lock:
                if self._phase != race.PHASE_ERASE or self._current_eraser_path != eraser:
                    return
            if _utcnow() >= cutoff:
                break
            time.sleep(ERASER_WATCH_SECONDS)
        self._logger.warning("F1Sisyphus: eraser %s still running at %s UTC: stopping it to draw the circuit",
                             eraser, cutoff.strftime("%H:%M"))
        try:
            if self._printer.is_printing():
                self._printer.cancel_print()  # -> PrintCancelled -> _after_eraser
        except Exception:
            self._logger.exception("F1Sisyphus: could not stop the eraser")
        deadline = time.monotonic() + ERASER_STOP_WAIT_SECONDS
        while time.monotonic() < deadline:
            with self._lock:
                if self._phase != race.PHASE_ERASE or self._current_eraser_path != eraser:
                    return
            time.sleep(min(ERASER_WATCH_SECONDS, 1.0))
        self._after_eraser("cut off (no stop event)")

    def _after_eraser(self, how):
        with self._lock:
            if self._phase != race.PHASE_ERASE:
                return  # the twin event of a cancel, or stopped meanwhile
            _, self._phase = race.advance_on_erase_done(self._phase)
            eraser, self._current_eraser_path = self._current_eraser_path, None
        self._logger.info("F1Sisyphus: eraser %s %s: now the circuit", eraser, how)
        self._print_circuit(after_eraser=True)

    def _print_circuit(self, after_eraser=False):
        with self._lock:
            if self._phase != race.PHASE_DRAW_CIRCUIT:
                return
            path = self._current_circuit_path
        if after_eraser:
            if not self._wait_printer_idle(PRINTER_IDLE_WAIT_SECONDS):
                self._logger.warning("F1Sisyphus: printer still busy after the eraser: loading the circuit anyway")
            moves = self._edge_return_moves()
            if moves:
                self._logger.info("F1Sisyphus: back to the home corner along the table edge (%d moves)", len(moves))
                self._printer.commands(moves)
        self._logger.info("F1Sisyphus: printing circuit outline %s", path)
        try:
            self._printer.select_file(path, False, printAfterSelect=True)
        except Exception as exc:
            self._logger.warning("F1Sisyphus: could not print the circuit outline (%s): waiting for the race "
                                 "without it", exc)
            self._enter_wait_for_live()

    def _circuit_print_stopped(self, event):
        with self._lock:
            if self._phase != race.PHASE_DRAW_CIRCUIT:
                return
        self._logger.warning("F1Sisyphus: circuit outline print %s: waiting for the race without it", event)
        self._enter_wait_for_live()

    def _edge_return_moves(self):
        """Circuit files start from the home corner (where boot homing leaves
        the ball); after an eraser it is wherever the eraser stopped."""
        where = self._sandtable_helper("commanded_position")
        try:
            pos = where() if where else None
        except Exception:
            self._logger.exception("F1Sisyphus: could not ask SandTable where the ball is")
            pos = None
        if pos is None:
            self._logger.info("F1Sisyphus: ball position unknown after the eraser: the circuit starts from there")
            return []
        return circuit.edge_return_moves(pos, self._table_bounds(), self._settings.get_int(["circuit_feedrate"]) or 3000)

    def _wait_printer_idle(self, timeout):
        """OctoPrint back to plain "Operational" (not printing, finishing,
        cancelling or paused) for a second: select_file is a silent no-op before."""
        busy_checks = [getattr(self._printer, name, None)
                       for name in ("is_printing", "is_paused", "is_pausing", "is_cancelling", "is_finishing")]
        deadline = time.monotonic() + timeout
        idle_since = None
        while time.monotonic() < deadline:
            idle = self._printer.is_operational() and not any(check() for check in busy_checks if check)
            if not idle:
                idle_since = None
            elif idle_since is None:
                idle_since = time.monotonic()
            elif time.monotonic() - idle_since >= PRINTER_IDLE_STABLE_SECONDS:
                return True
            time.sleep(0.25)
        return False

    def _table_bounds(self):
        return (
            float(self._settings.get(["table_min_x"])),
            float(self._settings.get(["table_max_x"])),
            float(self._settings.get(["table_min_y"])),
            float(self._settings.get(["table_max_y"])),
        )

    # ------------------------------------------------------------- race replay
    def start_replay(self, session_key=None, driver_number=None, target_points=None):
        """Draws a completed session's full driven path (not the live-tracking
        state machine -- this is independent of race.py's phases entirely, a
        one-shot "trace this session's recorded position data" action, same
        spirit as circuit drawing but from the whole race instead of one lap).
        Downsamples before drawing: a full ~1.5-2h session at OpenF1's ~4Hz
        location sampling is 20-30k points, which would take unreasonably
        long to physically draw un-decimated."""
        with self._lock:
            if self._replay_running:
                return False, "Replay already running"
            if not self._printer.is_operational():
                return False, "Printer/table is not connected"
            if self._printer.is_printing():
                return False, "Refusing to start: a real print job is active"
            self._replay_running = True
        session_key = session_key if session_key is not None else self._settings.get(["session_key"])
        if driver_number is None:
            driver_number = self._settings.get_int(["driver_number"])
        if target_points is None:
            target_points = self._settings.get_int(["replay_target_points"]) or 3000
        self._run_bg(self._do_replay, session_key, driver_number, target_points)
        return True, "Replay started"

    def _do_replay(self, session_key, driver_number, target_points):
        try:
            path = self._build_replay_gcode(session_key, driver_number, target_points)
        except (CircuitError, OpenF1Error) as exc:
            with self._lock:
                self._replay_running = False
                self._last_error = "replay failed: {}".format(exc)
            self._logger.warning("F1Sisyphus: replay failed: %s", exc)
            return
        with self._lock:
            self._replay_path = path
        self._logger.info("F1Sisyphus: printing race replay %s", path)
        self._printer.select_file(path, False, printAfterSelect=True)

    def _build_replay_gcode(self, session_key, driver_number, target_points):
        points = self._get_openf1().get_location(session_key, driver_number) or []
        if not points:
            raise CircuitError(
                "No location points found for session_key={!r} driver_number={!r}".format(
                    session_key, driver_number
                )
            )
        points.sort(key=lambda p: p.get("date", ""))

        stride = max(1, len(points) // target_points)
        sampled = points[::stride]

        bounds = circuit.compute_bounds(sampled)
        if bounds is None:
            raise CircuitError("Replay points have no x/y data for session_key={!r}".format(session_key))

        table_bounds = (
            float(self._settings.get(["table_min_x"])),
            float(self._settings.get(["table_max_x"])),
            float(self._settings.get(["table_min_y"])),
            float(self._settings.get(["table_max_y"])),
        )
        transform_fn = circuit.make_transform(
            bounds, *table_bounds,
            float(self._settings.get(["margin"])),
            self._settings.get_boolean(["flip_x"]),
            self._settings.get_boolean(["flip_y"]),
        )
        feedrate = int(self._settings.get(["feedrate"]))
        gcode_text = circuit.points_to_gcode(sampled, transform_fn, feedrate, closed_loop=False)

        rel_path = "replays/{}_{}.gcode".format(session_key, driver_number)
        self._file_manager.add_file(
            "local",
            rel_path,
            octoprint.filemanager.util.StreamWrapper(
                os.path.basename(rel_path), io.BytesIO(gcode_text.encode("utf-8"))
            ),
            allow_overwrite=True,
        )
        return rel_path

    # ------------------------------------------------------------ live bridge
    # The home server is always on; the bridge process on it stays dormant
    # (no F1 TV connection) until /activate and goes back to dormant on /sleep.
    # All best-effort: the bridge is only needed for live tracking, so a
    # failure here is logged and surfaced, never fatal to the race day.
    def _bridge_url(self, path):
        host = (self._settings.get(["bridge_host"]) or "").strip()
        if not host:
            return None
        port = self._settings.get_int(["bridge_http_port"]) or 8081
        return "http://{}:{}{}".format(host, port, path)

    def _bridge_call(self, method, path, **kwargs):
        url = self._bridge_url(path)
        if not url:
            return None
        try:
            resp = requests.request(method, url, timeout=10, **kwargs)
            status = resp.json()
        except (requests.RequestException, ValueError) as exc:
            self._logger.warning("F1Sisyphus: live bridge %s %s failed: %s", method, url, exc)
            with self._lock:
                self._bridge_status = {"state": "unreachable", "last_error": str(exc)}
            return None
        with self._lock:
            self._bridge_status = status
        return status

    def _bridge_token_problem(self, status):
        token = (status or {}).get("token") or {}
        if token.get("valid"):
            return None
        return "live bridge: F1TV token {} (expires {}) -- log in again, or there is no live tracking".format(
            "expired" if token.get("present") else "missing", token.get("expires"))

    def _activate_bridge(self):
        hours = self._settings.get_float(["bridge_active_hours"]) or 5.0
        status = self._bridge_call("POST", "/activate", params={"hours": hours})
        if status is None:
            if self._bridge_url("/"):
                with self._lock:
                    self._last_error = "live bridge unreachable at {}".format(self._bridge_url("/"))
            return
        problem = self._bridge_token_problem(status)
        if problem:
            self._logger.error("F1Sisyphus: %s", problem)
            with self._lock:
                self._last_error = problem
        else:
            self._logger.info("F1Sisyphus: live bridge active (F1TV token valid for %s h more)",
                              (status.get("token") or {}).get("hours_left"))

    def _sleep_bridge(self):
        if self._bridge_call("POST", "/sleep") is not None:
            self._logger.info("F1Sisyphus: live bridge back to dormant")

    def _refresh_bridge_status(self):
        status = self._bridge_call("GET", "/status")
        problem = self._bridge_token_problem(status) if status else None
        if problem:
            with self._lock:
                nxt = self._next_scheduled_race
            self._logger.warning("F1Sisyphus: %s (next race: %s)", problem,
                                 (nxt or {}).get("date_start"))

    def _circuit_paths(self, circuit_key, race_info=None):
        """(named path, legacy key-only path) of a circuit's outline file."""
        folder = self._settings.get(["circuits_folder"])
        info = race_info or {}
        named = circuit.circuit_cache_path(folder, circuit_key, info.get("circuit_short_name"),
                                           info.get("location"))
        return named, circuit.circuit_cache_path(folder, circuit_key)

    def _get_or_build_circuit_path(self, circuit_key, race_info=None, fresh=False):
        """race_info: the race dict whose circuit this is (for the file name:
        circuit name + location, and the Grand Prix name written beside the
        outline); None -> named after the key, no name written.

        A '<key>.gcode' file (the pre-0.2.1 name) is renamed, not rebuilt
        (OpenF1 may be locked on race day). fresh=True (the keeper, days
        ahead) rebuilds it instead, so it gets the Grand Prix name, but only
        when the plugin wrote it: a drawing made with another tool is the
        user's own and is always kept as it is. A failed rebuild falls back
        to renaming."""
        rel_path, legacy = self._circuit_paths(circuit_key, race_info)
        if self._file_manager.file_exists("local", rel_path):
            return rel_path
        has_legacy = legacy != rel_path and self._file_manager.file_exists("local", legacy)
        if has_legacy and not (fresh and circuit.is_plugin_outline(self._read_head(legacy))):
            return self._adopt_legacy_circuit(legacy, rel_path)
        try:
            self._build_circuit_file(circuit_key, rel_path, race_info)
        except (CircuitError, OpenF1Error) as exc:
            if not has_legacy:
                raise
            self._logger.warning("F1Sisyphus: could not rebuild %s (%s); keeping the old outline", rel_path, exc)
            return self._adopt_legacy_circuit(legacy, rel_path)
        if has_legacy:
            try:
                self._file_manager.remove_file("local", legacy)
                self._logger.info("F1Sisyphus: removed the old outline %s (rebuilt as %s)", legacy, rel_path)
            except Exception as exc:  # noqa: BLE001 - a stale extra file is harmless
                self._logger.warning("F1Sisyphus: could not remove the old outline %s: %s", legacy, exc)
        return rel_path

    def _adopt_legacy_circuit(self, legacy, rel_path):
        try:
            self._file_manager.move_file("local", legacy, rel_path)
            self._logger.info("F1Sisyphus: renamed the circuit outline %s -> %s", legacy, rel_path)
            return rel_path
        except Exception as exc:  # noqa: BLE001 - the old file still draws fine
            self._logger.warning("F1Sisyphus: could not rename %s (%s); using it as is", legacy, exc)
            return legacy

    def _circuit_label(self, race_info):
        """'ABU DHABI GP' for a race whose meeting_name is known, else None."""
        if not race_info or not self._settings.get_boolean(["draw_circuit_name"]):
            return None
        return lettering.gp_label(race_info.get("meeting_name"))

    def _build_circuit_file(self, circuit_key, rel_path, race_info=None):
        now_utc = _utcnow()
        table_bounds = (
            float(self._settings.get(["table_min_x"])),
            float(self._settings.get(["table_max_x"])),
            float(self._settings.get(["table_min_y"])),
            float(self._settings.get(["table_max_y"])),
        )
        gcode_text = circuit.build_circuit_gcode(
            self._get_openf1(),
            circuit_key,
            self._settings.get_int(["driver_number"]),
            now_utc,
            table_bounds,
            float(self._settings.get(["margin"])),
            self._settings.get_boolean(["flip_x"]),
            self._settings.get_boolean(["flip_y"]),
            self._settings.get_int(["circuit_feedrate"]),
            label=self._circuit_label(race_info),
            report=lambda note: self._logger.info("F1Sisyphus: %s: %s", rel_path, note),
        )
        self._file_manager.add_file(
            "local",
            rel_path,
            octoprint.filemanager.util.StreamWrapper(
                os.path.basename(rel_path), io.BytesIO(gcode_text.encode("utf-8"))
            ),
            allow_overwrite=True,
        )

    # ----------------------------------------- phase 2: DRAW_CIRCUIT -> WAIT_FOR_LIVE
    def _enter_wait_for_live(self):
        now_utc = _utcnow()
        with self._lock:
            if self._phase != race.PHASE_DRAW_CIRCUIT:
                return  # stopped meanwhile, or already waiting
            _, phase = race.advance_on_draw_done(self._phase)
            self._phase = phase
            upcoming = self._upcoming_session or {}
        race_start = _race_start(upcoming)
        deadline = race.wait_for_live_deadline(
            race_start, now_utc,
            self._settings.get_int(["wait_for_live_grace_minutes"]) or 150,
            self._settings.get_int(["wait_for_live_fallback_minutes"]) or 240,
        )
        with self._lock:
            self._wait_deadline = deadline
        self._logger.info("F1Sisyphus: waiting for the session to go live (gives up at %s UTC)",
                          deadline.strftime("%Y-%m-%d %H:%M"))

        interval = float(self._settings.get(["wait_for_live_poll_interval"]))
        timer = RepeatedTimer(interval, self._poll_session_live, run_first=True)
        with self._lock:
            self._wait_timer = timer
        timer.start()

    def _poll_session_live(self):
        with self._lock:
            if self._phase != race.PHASE_WAIT_FOR_LIVE:
                return
            upcoming = self._upcoming_session
            deadline = self._wait_deadline

        if self._settings.get_boolean(["force_live_for_testing"]):
            live = True
        else:
            live = self._check_session_live(upcoming)

        if not live:
            if deadline and _utcnow() > deadline:
                with self._lock:
                    timer = self._wait_timer
                    self._wait_timer = None
                if timer:
                    timer.cancel()
                with self._lock:
                    self._last_error = "the session never went live (gave up at {} UTC)".format(
                        deadline.strftime("%H:%M"))
                self._run_bg(self._enter_complete, "no live data before the wait deadline")
            return

        with self._lock:
            timer = self._wait_timer
            self._wait_timer = None
        if timer:
            timer.cancel()
        self._run_bg(self._enter_tracking)

    def _live_session_key(self, upcoming):
        """The live bridge serves only the session being streamed and ignores
        session_key, so with a bridge configured a missing key is no reason
        to stall; real OpenF1 needs the key."""
        key = (upcoming or {}).get("session_key")
        if key:
            return key
        if (self._settings.get(["live_location_api_base"]) or "").strip():
            return "latest"
        return None

    def _check_session_live(self, upcoming):
        session_key = self._live_session_key(upcoming)
        if not session_key:
            return False
        now_utc = _utcnow()
        date_gt = (now_utc - datetime.timedelta(seconds=120)).isoformat(timespec="microseconds")
        try:
            points = self._get_location_client().get_location(
                session_key, self._settings.get_int(["driver_number"]), date_gt=date_gt
            )
        except OpenF1Error as exc:
            self._logger.warning("F1Sisyphus: live-check poll failed: %s", exc)
            return False
        return bool(points)

    # ----------------------------------------------- phase 3: WAIT_FOR_LIVE -> TRACKING
    def _enter_tracking(self):
        with self._lock:
            _, phase = race.advance_on_live_detected(self._phase)
            self._phase = phase
            self._last_seen_date = None
            self._last_table_pos = None
            self._points_drawn = 0
            self._last_progress_time = time.time()
            self._tracking_started_at = time.time()
            self._flag_poll_tick = 0
            self._last_seen_flag_date = None
            self._last_led_color = None
            self._last_lap_lit = False
            upcoming = self._upcoming_session

        bounds = self._outline_bounds()
        if bounds:
            self._logger.info("F1Sisyphus: tracking with the drawn outline's bounds %s", bounds)
        else:
            bounds = self._calibrate_bounds(upcoming)
            self._logger.info("F1Sisyphus: tracking with calibrated bounds %s", bounds)
        with self._lock:
            self._bounds = bounds

        # Best-effort approximation of "lights about to go out": OpenF1's
        # race_control feed doesn't reliably carry an explicit start-lights
        # message for every session, so this fires on the WAIT_FOR_LIVE ->
        # TRACKING transition instead, when the session is first detected live.
        nano = self._get_nano()
        if nano:
            nano["flicker_rainbow"]()

        interval = float(self._settings.get(["live_poll_interval"]))
        timer = RepeatedTimer(interval, self._poll_position, run_first=True)
        with self._lock:
            self._tracking_timer = timer
        timer.start()

    def _outline_bounds(self):
        """Track-unit bounds the current circuit outline was drawn with (its
        bounds header), so the live trace lands exactly on the drawn track.
        None for outlines cached before the header existed."""
        with self._lock:
            path = self._current_circuit_path
        if not path:
            return None
        try:
            with io.open(self._file_manager.path_on_disk("local", path), "r", encoding="utf-8") as fh:
                head = "".join(fh.readline() for _ in range(5))
        except Exception as exc:
            self._logger.warning("F1Sisyphus: could not read the outline bounds from %s: %s", path, exc)
            return None
        return circuit.parse_bounds_header(head)

    def _read_head(self, path, lines=5):
        """First lines of a local file, "" when it can't be read."""
        try:
            with io.open(self._file_manager.path_on_disk("local", path), "r", encoding="utf-8",
                         errors="replace") as fh:
                return "".join(fh.readline() for _ in range(lines))
        except Exception as exc:  # noqa: BLE001 - unreadable -> treated as not ours, kept
            self._logger.warning("F1Sisyphus: could not read %s: %s", path, exc)
            return ""

    def _calibrate_bounds(self, upcoming):
        session_key = self._live_session_key(upcoming)
        if not session_key:
            return None
        try:
            data = self._get_location_client().get_location(session_key, self._settings.get_int(["driver_number"]))
        except OpenF1Error as exc:
            self._logger.warning("F1Sisyphus: calibration request failed: %s", exc)
            return None
        if not data:
            return None
        xs = [p["x"] for p in data if "x" in p]
        ys = [p["y"] for p in data if "y" in p]
        if not xs or not ys:
            return None
        return (min(xs), max(xs), min(ys), max(ys))

    def _poll_position(self):
        with self._lock:
            if self._phase != race.PHASE_TRACKING:
                return
            upcoming = self._upcoming_session
            last_progress = self._last_progress_time
            started_at = self._tracking_started_at

        no_data_timeout = self._settings.get_int(["no_data_timeout_seconds"]) or 300
        safety_cap = (self._settings.get_int(["race_duration_safety_cap_minutes"]) or 180) * 60
        now = time.time()
        if (last_progress and now - last_progress > no_data_timeout) or (
            started_at and now - started_at > safety_cap
        ):
            with self._lock:
                timer = self._tracking_timer
                self._tracking_timer = None
            if timer:
                timer.cancel()
            self._run_bg(self._enter_complete)
            return

        session_key = self._live_session_key(upcoming)
        if not session_key:
            return

        if self._poll_race_control_due() and self._poll_race_control(session_key, upcoming):
            # CHEQUERED seen: _poll_race_control already cancelled the tracking
            # timer and dispatched _enter_complete. No point also fetching
            # more position data this tick.
            return

        with self._lock:
            last_seen = self._last_seen_date

        try:
            points = self._get_location_client().get_location(
                session_key, self._settings.get_int(["driver_number"]), date_gt=last_seen
            )
        except OpenF1Error as exc:
            self._logger.warning("F1Sisyphus: tracking poll failed: %s", exc)
            return

        if not points:
            return

        points.sort(key=lambda p: p.get("date", ""))

        with self._lock:
            self._last_progress_time = time.time()

        n = len(points)
        # Spread points over the poll interval so the ball moves at ~4 Hz
        # instead of zipping through the whole batch in <100 ms then freezing
        # for the rest of the interval.  pace=0 when only one point (no sleep).
        pace = self._settings.get_float(["live_poll_interval"]) / n if n > 1 else 0.0

        for p in points:
            with self._lock:
                if self._phase != race.PHASE_TRACKING:
                    break
            self._handle_point(p)
            if "date" in p:
                with self._lock:
                    self._last_seen_date = p["date"]
            if pace > 0:
                time.sleep(pace)

    # ------------------------------------------------- F1-mode LED reactions
    def _poll_race_control_due(self):
        with self._lock:
            self._flag_poll_tick += 1
            tick = self._flag_poll_tick
        every = self._settings.get_int(["flag_poll_every_ticks"]) or 5
        return tick % every == 0

    def _poll_race_control(self, session_key, upcoming):
        """Polls race_control for new flag/lap messages and reacts on the
        nanoled plugin (if F1-mode lighting is enabled and available).
        Returns True if a CHEQUERED flag was seen -- the caller short-circuits
        straight to _enter_complete rather than waiting on the no-data
        timeout, since CHEQUERED is a clean, unambiguous "race over" signal.
        Goes through the live bridge (which serves race_control from the F1
        live feed while active): real OpenF1 is paywalled during live
        sessions. The chequered flag ends the race with or without LEDs."""
        nano = self._get_nano()

        with self._lock:
            last_seen = self._last_seen_flag_date

        try:
            rows = self._get_location_client().get_race_control(session_key, date_gt=last_seen)
        except OpenF1Error as exc:
            self._logger.warning("F1Sisyphus: race_control poll failed: %s", exc)
            return False

        if not rows:
            return False

        rows.sort(key=lambda r: r.get("date", ""))
        with self._lock:
            self._last_seen_flag_date = rows[-1].get("date") or last_seen

        flag_rows = [r for r in rows if r.get("category") == "Flag"]
        chequered = any(r.get("flag") == "CHEQUERED" for r in flag_rows)

        if flag_rows and nano:
            color = FLAG_TO_LED_COLOR.get(flag_rows[-1].get("flag"))
            with self._lock:
                changed = bool(color) and color != self._last_led_color
            if changed:
                nano["set_solid"](color)
                with self._lock:
                    self._last_led_color = color

        if nano:
            self._maybe_light_last_lap(upcoming, rows, nano)

        if chequered:
            self._logger.info("F1Sisyphus: chequered flag")
            if nano:
                nano["flash_white"]()
            with self._lock:
                timer = self._tracking_timer
                self._tracking_timer = None
            if timer:
                timer.cancel()
            self._run_bg(self._enter_complete, "chequered flag")
            return True

        return False

    def _maybe_light_last_lap(self, upcoming, rows, nano):
        with self._lock:
            already_lit = self._last_lap_lit
        if already_lit:
            return
        try:
            circuit_key = int(upcoming.get("circuit_key"))
        except (TypeError, ValueError):
            return
        total_laps = CIRCUIT_LAP_COUNTS.get(circuit_key)
        if not total_laps:
            return
        lap_numbers = [r.get("lap_number") for r in rows if r.get("lap_number")]
        if not lap_numbers or max(lap_numbers) < total_laps:
            return
        nano["set_solid"]("WHITE")
        with self._lock:
            self._last_lap_lit = True
            self._last_led_color = "WHITE"

    def _handle_point(self, point):
        if "x" not in point or "y" not in point:
            return

        table_xy = self._transform(point["x"], point["y"])
        if table_xy is None:
            return
        tx, ty = table_xy

        with self._lock:
            last_pos = self._last_table_pos
        if last_pos is not None:
            dx = tx - last_pos[0]
            dy = ty - last_pos[1]
            min_move = float(self._settings.get(["min_move"]))
            if (dx * dx + dy * dy) ** 0.5 < min_move:
                return

        tx, ty = circuit.clamp_to_table(
            tx, ty,
            float(self._settings.get(["table_min_x"])), float(self._settings.get(["table_max_x"])),
            float(self._settings.get(["table_min_y"])), float(self._settings.get(["table_max_y"])),
        )
        feedrate = int(self._settings.get(["feedrate"]))
        self._printer.commands("G1 X{:.2f} Y{:.2f} F{}".format(tx, ty, feedrate))

        with self._lock:
            self._last_table_pos = (tx, ty)
            self._points_drawn += 1
            points_drawn = self._points_drawn

        self._plugin_manager.send_plugin_message(
            self._identifier,
            dict(
                type="position",
                track_x=point["x"],
                track_y=point["y"],
                table_x=tx,
                table_y=ty,
                points_drawn=points_drawn,
            ),
        )

    def _transform(self, x, y):
        if not self._bounds:
            return None

        transform_fn = circuit.make_transform(
            self._bounds,
            float(self._settings.get(["table_min_x"])),
            float(self._settings.get(["table_max_x"])),
            float(self._settings.get(["table_min_y"])),
            float(self._settings.get(["table_max_y"])),
            float(self._settings.get(["margin"])),
            self._settings.get_boolean(["flip_x"]),
            self._settings.get_boolean(["flip_y"]),
        )
        return transform_fn(x, y)

    # ------------------------------------ phase 4: TRACKING -> COMPLETE -> power off
    def _enter_complete(self, reason=None):
        with self._lock:
            if self._phase == race.PHASE_WAIT_FOR_LIVE:
                _, phase = race.advance_on_wait_timeout(self._phase)
            elif self._phase == race.PHASE_TRACKING:
                _, phase = race.advance_on_race_ended(self._phase)
            else:  # simulate_complete / manual: run the end-of-race sequence from anywhere
                phase = race.PHASE_COMPLETE
            self._phase = phase
            self._wait_deadline = None
        self._logger.info("F1Sisyphus: race over (%s)", reason or "requested")

        nano = self._get_nano()
        if nano:
            nano["set_pattern"](10)  # back to the Nano's own default ambient pattern

        self._sleep_bridge()

        try:
            self._ensure_next_race_schedule(reason="race complete")
        except (OpenF1Error, ShellyError) as exc:
            # Not a reason to leave the table on all night: the schedule keeper
            # retries on every boot, and SandTable boots the Pi twice a day.
            self._stop_with_error("reschedule failed (retried at the next boot): {}".format(exc))

        try:
            self._power_off()
        except ShellyError as exc:
            # Couldn't cut the table's power -> do NOT shut the Pi down, or we'd
            # leave the table running with no controller. Surface the error.
            self._stop_with_error("power-off failed, leaving machine on: {}".format(exc))
            return

        with self._lock:
            self._phase = race.PHASE_IDLE
            self._upcoming_session = None
            self._current_circuit_path = None
            self._current_eraser_path = None

    # ------------------------------------------------------ schedule keeper
    def _cached_race_for(self, now_utc):
        """The race the keeper cached, if it starts within the next 12 hours
        (or started less than 3 hours ago) -- i.e. the race we woke up for."""
        cached = self._settings.get(["next_race_cache"])
        if not isinstance(cached, dict) or not cached.get("date_start"):
            return None
        try:
            start = _parse_iso_utc(cached["date_start"])
        except ValueError:
            return None
        if now_utc - datetime.timedelta(hours=3) <= start <= now_utc + datetime.timedelta(hours=12):
            return dict(cached)
        return None

    def _add_meeting_name(self, next_race):
        """Adds meeting_name ('Abu Dhabi Grand Prix', written beside the
        outline) to a race from the sessions endpoint, which lacks it: from
        the cache when it is the same meeting, else from OpenF1's meetings."""
        meeting_key = next_race.get("meeting_key")
        if next_race.get("meeting_name") or not meeting_key:
            return
        cached = self._settings.get(["next_race_cache"]) or {}
        if cached.get("meeting_name") and cached.get("meeting_key") == meeting_key:
            next_race["meeting_name"] = cached["meeting_name"]
            return
        try:
            meeting = OpenF1Client(PUBLIC_OPENF1).get_meeting(meeting_key)
        except OpenF1Error as exc:
            self._logger.warning("F1Sisyphus: could not look up the Grand Prix name: %s", exc)
            return
        if meeting and meeting.get("meeting_name"):
            next_race["meeting_name"] = meeting["meeting_name"]

    def _remember_next_race(self, next_race):
        keep = ("session_key", "meeting_key", "meeting_name", "circuit_key", "circuit_short_name",
                "country_name", "location", "date_start", "date_end", "year")
        cached = {k: next_race.get(k) for k in keep if next_race.get(k) is not None}
        with self._lock:
            self._next_scheduled_race = cached
        if self._settings.get(["next_race_cache"]) != cached:
            self._settings.set(["next_race_cache"], cached)
            self._settings.save()

    def _ensure_next_race_schedule(self, reason=""):
        """Point the Shelly's F1 wake job at the next race whose wake time is
        still ahead; disable it when no future race is published (so last
        race's date can't fire again next year). Idempotent -- safe to run on
        every boot. Also caches that race and pre-builds its circuit outline,
        so race day doesn't depend on OpenF1 answering during the live window.
        Returns the race, None when there is none, or False when it could not
        run yet (Pi clock not synced)."""
        with self._keeper_lock:
            dry = self._settings.get_boolean(["dry_run"])
            lead = self._settings.get_int(["lead_minutes"]) or 60
            switch_id = self._settings.get_int(["shelly_switch_id"])
            script_id = self._settings.get(["shelly_script_id"])
            script_id = int(script_id) if script_id not in (None, "") else None
            prev_id = self._settings.get(["shelly_schedule_id"])
            prev_id = int(prev_id) if prev_id not in (None, "") else None

            client = shelly.ShellyClient(self._settings.get(["shelly_host"]), self._settings.get(["shelly_password"]))
            shelly_unix = client.rpc("Sys.GetStatus").get("unixtime")
            if shelly_unix and abs(shelly_unix - time.time()) > CLOCK_TOLERANCE_SECONDS:
                self._logger.warning("F1Sisyphus: Pi clock is %+.0fs off the Shelly's; not rescheduling yet",
                                     time.time() - shelly_unix)
                return False

            now_utc = _utcnow()
            # Scheduling always uses public OpenF1 (the bridge may be dormant).
            next_race = OpenF1Client(PUBLIC_OPENF1).get_upcoming_race(
                now_utc + datetime.timedelta(minutes=lead))

            if next_race is None:
                with self._lock:
                    self._next_scheduled_race = None
                if dry:
                    self._logger.info("F1Sisyphus DRY RUN: no upcoming race; would disable schedule %s", prev_id)
                    return None
                if prev_id is not None:
                    _, action = shelly.ensure_schedule(client, prev_id, None, None, enable=False)
                    self._logger.info("F1Sisyphus: no upcoming race published; schedule %s %s (%s)",
                                      prev_id, "disabled" if action == "updated" else action, reason)
                return None

            race_start_utc = _parse_iso_utc(next_race["date_start"])
            wake_utc = race.compute_wake_time(race_start_utc, lead)
            tz_name = client.get_timezone()
            wake_local = wake_utc.astimezone(ZoneInfo(tz_name)) if tz_name else wake_utc
            timespec = shelly.to_timespec(wake_local)
            calls = shelly.build_wake_schedule_calls(switch_id, script_id)
            race_name = "F1-{}".format(next_race.get("country_name", "Unknown"))
            self._add_meeting_name(next_race)
            self._remember_next_race(next_race)

            if dry:
                self._logger.info("F1Sisyphus DRY RUN: would schedule %s, wake=%s, timespec=%r",
                                  race_name, wake_local, timespec)
            else:
                if script_id is None:
                    raise ShellyError("shelly_script_id is not configured; deploy f1sisyphus_waker on the Shelly first")
                new_id, action = shelly.ensure_schedule(client, prev_id, timespec, calls)
                if new_id != prev_id:
                    self._settings.set(["shelly_schedule_id"], new_id)
                    self._settings.save()
                log = self._logger.debug if action == "unchanged" else self._logger.info
                log("F1Sisyphus: schedule %s %s: %s wake=%s (%s)", new_id, action, race_name, wake_local, reason)

        self._prebuild_circuit(next_race)
        return next_race

    def _prebuild_circuit(self, next_race):
        circuit_key = (next_race or {}).get("circuit_key")
        if not circuit_key or self._settings.get(["circuit_key_override"]):
            return
        named, _ = self._circuit_paths(circuit_key, next_race)
        if self._file_manager.file_exists("local", named):
            return
        try:
            path = self._get_or_build_circuit_path(circuit_key, next_race, fresh=True)
        except (CircuitError, OpenF1Error) as exc:
            self._logger.warning("F1Sisyphus: could not pre-build circuit %s yet: %s", circuit_key, exc)
        else:
            self._logger.info("F1Sisyphus: circuit outline ready: %s", path)

    def _park_sandtable(self):
        """Ask octoprint_sandtable to move the carriage away from the table
        edges before power goes, so the next power-on doesn't start next to
        the frame. Soft dependency: older SandTable versions lack the helper."""
        try:
            park = self._sandtable_helper("park_for_power_off")
            if park:
                self._logger.info("F1Sisyphus: park before power-off: %s", park())
        except Exception:
            self._logger.exception("F1Sisyphus: SandTable park failed; powering off anyway")

    def _power_off(self):
        self._park_sandtable()
        dry = self._settings.get_boolean(["dry_run"])
        delay = self._settings.get_int(["off_delay_seconds"]) or 0
        shutdown = self._settings.get_boolean(["shutdown_pi"])
        host = self._settings.get(["shelly_host"])
        switch_id = self._settings.get_int(["shelly_switch_id"])

        if dry:
            self._logger.info(
                "F1Sisyphus DRY RUN: would power off via %s (delay %ss); shutdown_pi=%s", host, delay, shutdown
            )
            return

        client = shelly.ShellyClient(host, self._settings.get(["shelly_password"]))
        if delay > 0:
            # Stay ON now, automatically toggle to OFF after delay seconds (mirrors
            # octoprint_sandtable's ShellyGen2Plug.off(): the delay must live on the
            # plug itself since the Pi is about to lose power).
            client.switch_set(True, switch_id=switch_id, toggle_after=delay)
        else:
            client.switch_set(False, switch_id=switch_id)
        self._logger.info("F1Sisyphus: sent power-off (delay %ss) to %s", delay, host)

        if shutdown:
            self._shutdown_pi()

    def _shutdown_pi(self):
        cmd = self._settings.global_get(["server", "commands", "systemShutdownCommand"])
        if not cmd:
            self._logger.warning(
                "F1Sisyphus: no systemShutdownCommand configured in OctoPrint; cannot shut down the host."
            )
            return
        self._logger.info("F1Sisyphus: shutting down host with: %s", cmd)
        try:
            subprocess.Popen(cmd, shell=True)
        except Exception:
            self._logger.exception("F1Sisyphus: host shutdown command failed")

    # --------------------------------------------------------------- helpers
    def _is_our_print(self, payload):
        with self._lock:
            current = self._current_circuit_path
        return self._print_matches(payload, current)

    def _print_matches(self, payload, path):
        if not path:
            return True
        done = (payload or {}).get("path") or (payload or {}).get("file") or ""
        if not done:
            return True
        return os.path.basename(done) == os.path.basename(path)

    def _run_bg(self, target, *args):
        def _safe():
            try:
                target(*args)
            except Exception:
                self._logger.exception("F1Sisyphus: background task failed")

        t = threading.Thread(target=_safe)
        t.daemon = True
        t.start()

    # -------------------------------------------------------------- simple api
    def get_api_commands(self):
        return dict(
            start=[],
            stop=[],
            test_plug=["state"],
            simulate_complete=[],
            power_off_now=[],
            reschedule_now=[],
            replay=[],
            test_led=["color"],
            bridge=[],
        )

    def on_api_command(self, command, data):
        if command == "start":
            ok, msg = self.start_race_cycle()
            return flask.jsonify(ok=ok, message=msg, status=self._status())
        if command == "stop":
            self._stop_cycle()
            return flask.jsonify(ok=True, message="Stopped", status=self._status())
        if command == "test_plug":
            state = ((data or {}).get("state") or "off").lower()
            try:
                client = shelly.ShellyClient(self._settings.get(["shelly_host"]), self._settings.get(["shelly_password"]))
                client.switch_set(state == "on", switch_id=self._settings.get_int(["shelly_switch_id"]))
                return flask.jsonify(ok=True, message="Plug switched {}".format(state))
            except ShellyError as exc:
                return flask.jsonify(ok=False, message=str(exc))
        if command == "simulate_complete":
            self._run_bg(self._enter_complete, "simulated from the UI")
            return flask.jsonify(ok=True, message="Simulating race-complete", status=self._status())
        if command == "power_off_now":
            self._run_bg(self._power_off)
            return flask.jsonify(ok=True, message="Power-off triggered", status=self._status())
        if command == "reschedule_now":
            self._run_bg(self._ensure_next_race_schedule, "manual")
            return flask.jsonify(ok=True, message="Reschedule triggered", status=self._status())
        if command == "bridge":
            action = ((data or {}).get("action") or "status").lower()
            if action == "activate":
                self._activate_bridge()
            elif action == "sleep":
                self._sleep_bridge()
            else:
                self._bridge_call("GET", "/status")
            with self._lock:
                bridge = self._bridge_status
            return flask.jsonify(ok=bridge is not None, message="bridge: {}".format((bridge or {}).get("state")),
                                 status=self._status())
        if command == "replay":
            data = data or {}
            ok, msg = self.start_replay(
                session_key=data.get("session_key"),
                driver_number=data.get("driver_number"),
                target_points=data.get("target_points"),
            )
            return flask.jsonify(ok=ok, message=msg, status=self._status())
        if command == "test_led":
            # Exercises the exact _get_nano()/helpers path _poll_race_control
            # uses during live TRACKING -- not just nanoled's own API, which
            # only proves the hardware works, not that this plugin can reach it.
            color = (data or {}).get("color") or "YELLOW"
            nano = self._get_nano()
            if nano is None:
                return flask.jsonify(
                    ok=False,
                    message="_get_nano() returned None -- nano_f1_lights_enabled is off, "
                            "or the nanoled plugin/helpers aren't available",
                )
            result = nano["set_solid"](color)
            return flask.jsonify(ok=bool(result), message="set_solid({!r}) -> {!r}".format(color, result))
        return flask.jsonify(ok=False, message="Unknown command")

    def on_api_get(self, request):
        return flask.jsonify(self._status())

    def _status(self):
        with self._lock:
            return dict(
                phase=self._phase,
                upcoming_session=self._upcoming_session,
                points_drawn=self._points_drawn,
                last_table_pos=self._last_table_pos,
                dry_run=self._settings.get_boolean(["dry_run"]),
                last_error=self._last_error,
                next_scheduled_race=self._next_scheduled_race,
                last_led_color=self._last_led_color,
                last_lap_lit=self._last_lap_lit,
                replay_running=self._replay_running,
                replay_path=self._replay_path,
                eraser_path=self._current_eraser_path,
                wait_deadline=self._wait_deadline.isoformat() if self._wait_deadline else None,
                bridge=self._bridge_status,
            )

    def get_status(self):
        """Exposed via __plugin_helpers__ so other plugins (octoprint-googlehome)
        can read race phase/circuit info in-process -- same pattern this plugin
        already consumes from nanoled."""
        return self._status()


def _utcnow():
    """The plugin's one clock (the tests freeze it)."""
    return datetime.datetime.now(datetime.timezone.utc)


def _race_start(upcoming):
    """The race's scheduled start (aware UTC datetime), or None if unknown."""
    try:
        return _parse_iso_utc(upcoming["date_start"]) if (upcoming or {}).get("date_start") else None
    except ValueError:
        return None


def _print_is(payload, path):
    """Strict: the event names a file and it is `path` (one cancel sends a
    PrintCancelled and a PrintFailed; the second must not end the next print)."""
    done = (payload or {}).get("path") or (payload or {}).get("file") or ""
    return bool(path and done) and os.path.basename(done) == os.path.basename(path)


def _parse_iso_utc(date_str):
    return datetime.datetime.fromisoformat(date_str.replace("Z", "+00:00"))


__plugin_name__ = "F1 Sisyphus Tracker"
__plugin_pythoncompat__ = ">=3.7,<4"


def __plugin_load__():
    plugin = F1SisyphusPlugin()

    global __plugin_implementation__
    __plugin_implementation__ = plugin

    # Exposed so octoprint-googlehome can read race phase/circuit info in-process,
    # the same way this plugin itself consumes nanoled's helpers -- see
    # https://docs.octoprint.org/en/main/plugins/helpers.html
    global __plugin_helpers__
    __plugin_helpers__ = dict(
        get_status=plugin.get_status,
    )
