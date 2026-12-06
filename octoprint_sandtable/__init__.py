# coding=utf-8
"""OctoPrint-SandTable: autonomous ERASER/DRAW cycling + smart-plug power control.

See the README for the full picture. In short: while powered on the plugin runs
N rounds of ERASER -> DRAW (round-robin from two folders), then cuts power to the
whole machine via a local smart plug. An external schedule powers it back on and
this plugin auto-resumes on boot.
"""

from __future__ import absolute_import

import os
import re
import subprocess
import threading
import time

import octoprint.plugin
from octoprint.events import Events
from octoprint.util import RepeatedTimer

from . import cycle, safety
from .plug import PLUG_TYPES, PlugError, make_plug

# Boot safety (blackout recovery) -- see safety.py for the full rationale.
SAFETY_TAG_PREFIX = "plugin:sandtable:safety"
SAFETY_SETTLE_SECONDS = 3.0  # minimum settle after a connect (the configurable one defaults to 20 s)
SAFETY_TICK_SECONDS = 2.0
# Fallback only: OctoPrint replays a Connected that happened before startup,
# so on_event normally sees every connect. If none arrived this long after
# startup but the printer is operational, treat it as a fresh connect.
STARTUP_CONNECT_CHECK_SECONDS = 20.0
SAFETY_STATE_FILE = "carriage_sector.json"
GRBL_RESTORE_FILE = "grbl_restore.json"  # GRBL settings changed for the sequence, still to put back
# Sent after each of our commands: GRBL answers $G with a "[GC:...]" line only
# once every earlier line has run. A bare "ok" can't tell us that: BGS polls
# with "?\n", GRBL answers the empty line with "ok", and while GRBL is busy
# (homing, dwell) those oks pile up and arrive in a burst afterwards (seen on
# the real table, 2026-12-02: 9 stray oks right after $H).
SYNC_BARRIER = "$G"
# A print started before the escape + homing finished (f1sisyphus on race day,
# 2026-12-06): its file lines are held back, in order, and sent ahead of the
# rest of the file when it resumes. Before, they were dropped: 465 lines of the
# circuit (the GP name and 40% of the outline) were never drawn.
GUARD_REPLAY_TAG = "plugin:sandtable:guard-replay"
GUARD_HOLD_MAX_LINES = 50000  # beyond this the print is cancelled, never resumed with a hole
GUARD_PAUSE_WAIT_SECONDS = 15.0  # how long a "Pausing" print gets to become "Paused"
_SETTING_CMD_RE = re.compile(r"^\$(\d+)\s*=\s*(\S+)$")
_GRBL_SETTING_RE = re.compile(r"^\$(\d+)\s*=\s*([-+]?[\d.]+)")
_ALARM_CODE_RE = re.compile(r"alarm:\s*(\d+)", re.IGNORECASE)

# Most of our gcode files never set their own F, relying on whatever feedrate
# carried over from the previous job -- true for every job UNTIL the first one
# after a cold boot/reset, when GRBL's modal feedrate is genuinely undefined.
# Real incident: wiper_2.gcode (no F anywhere in the file) was the first file
# printed after an overnight power-off; every line was rejected with "error:22
# Undefined feed rate" and the machine sat Idle for 25+ minutes doing nothing.
DEFAULT_SAFE_FEEDRATE = 2000

# Every internal timeout uses the monotonic clock. The Pi has no RTC: it boots
# with fake-hwclock's last saved time and NTP then steps the wall clock by
# hours (2026-12-04 06:01: 22:17 -> 06:01 in the middle of the boot homing).
# Every time.time() deadline expired at once, and so did Event.wait(timeout),
# which on Python 3.7 also waits on the wall clock: the cycle gave up on a
# homing that finished fine 47 s later. time.sleep() is a relative wait, safe.
_now = time.monotonic


def _wait_for(event, timeout, poll=0.1):
    """event.wait(timeout) that a wall-clock step can't cut short."""
    deadline = _now() + timeout
    while not event.is_set():
        left = deadline - _now()
        if left <= 0:
            return False
        time.sleep(min(poll, left))
    return True


# Power-off robustness (2026-12-03 22:10): an under-voltage had hung the Pi's
# Wi-Fi chip, the single "off" request to the plug failed, and the table stayed
# on all night. Now: retry for poweroff_retry_minutes; if the plug is still
# unreachable, reboot once (that resets the Wi-Fi chip) and power off after.
POWEROFF_RETRY_SECONDS = 30.0
POWEROFF_PENDING_FILE = "poweroff_pending.json"
POWEROFF_PENDING_MAX_AGE = 30 * 60  # older = not from our own reboot: ignored


class CycleError(Exception):
    """A recoverable problem that should stop the cycle (e.g. empty pool)."""


class SandTablePlugin(
    octoprint.plugin.StartupPlugin,
    octoprint.plugin.ShutdownPlugin,
    octoprint.plugin.SettingsPlugin,
    octoprint.plugin.TemplatePlugin,
    octoprint.plugin.AssetPlugin,
    octoprint.plugin.EventHandlerPlugin,
    octoprint.plugin.SimpleApiPlugin,
):
    # ------------------------------------------------------------------ setup
    def initialize(self):
        self._lock = threading.RLock()
        self._running = False
        self._phase = None
        self._round = 0
        self._rounds = 1
        self._current_path = None
        self._skip = False
        self._stop_dedup_key = None
        self._last_error = None
        self._autostart_inflight = False
        self._pausing = False
        self._recover_attempts = 0
        self._stop_complete = threading.Event()
        self._stop_complete.set()  # nothing in-flight until a skip clears it

        # --- boot safety: persisted sector + escape-then-home after a reset ---
        self._tracker_lock = threading.RLock()
        self._tracker = safety.MotionTracker()
        self._persister = None
        self._persisted_key = None
        self._persisted_box = None  # precise box pinned at the last homing start (safety module doc)
        self._persisted_saved_at = None
        self._safety_cfg = None
        self._safety_ready = threading.Event()  # closed while the position is unknown
        self._safety_ready.set()
        self._guard_armed = False  # hold back everyone else's motion while set
        self._guard_dropped = 0
        self._guard_lock = threading.Lock()
        self._guard_held = []  # file lines of a print that started too early, in order
        self._guard_held_overflow = False
        self._safety_running = False
        self._safety_rerun = False
        self._safety_state = "disabled"
        self._safety_message = ""
        self._safety_blocking = None
        self._safety_gate_error = None
        self._safety_last = None
        self._last_homed_at = None
        self._homing_inflight = False
        self._ack_lock = threading.Lock()
        self._await = None
        self._ack_seq = 0
        self._conn_epoch = 0
        self._grbl_settings = {}
        self._foreign_paused = False
        self._tick_timer = None
        self._restore_path = None
        self._restore_pending = {}
        self._connected_seen = False
        self._park_last = None  # (timestamp, message) of the last park-before-power-off
        self._poweroff_status = None  # what the last power-off attempt is doing / did
        self._init_safety()
        self._poweroff_after_reboot = self._take_poweroff_request()

    # --------------------------------------------------------------- settings
    def get_settings_defaults(self):
        return {
            "enabled": False,            # opt-in master switch
            "autostart_on_boot": True,   # resume the cycle when OctoPrint starts
            "eraser_folder": "eraser",
            "draw_folder": "draw",
            "rounds": 2,
            "plug_type": "shelly1",      # one of plug.PLUG_TYPES
            "plug_host": "",
            "plug_user": "",
            "plug_password": "",
            "off_delay_seconds": 60,     # plug stays on this long so the Pi can halt
            "shutdown_pi": True,         # clean OS shutdown before power is cut
            "startup_delay_seconds": 30,
            "post_draw_pause_seconds": 300,  # wait this long after each draw before eraser/power-off
            "program_wake": False,       # future: program the plug's wake timer
            "wake_mode": "after_hours",
            "wake_value": "8",
            "auto_recover": True,        # reconnect + retry after a communication death
            "dry_run": True,             # SAFE DEFAULT: never actually power off/shut down
            "eraser_index": 0,           # persisted round-robin pointers
            "draw_index": 0,
            # Boot safety (blackout recovery): after every controller reset, move
            # away from the nearest edges first, then home. Opt-in.
            "safety_enabled": False,
            "safety_grid": 2,            # sectors per axis: 2 = the four quadrants
            "table_min_x": 0,            # real calibrated bed, same as manualdraw/sandtable-viewer
            "table_max_x": 370,
            "table_min_y": 0,
            "table_max_y": 400,
            "safety_escape_feedrate": 1500,
            "safety_homing_command": "$H",
            "safety_homing_timeout": 120,
            "safety_home_x": "0",        # G-code X/Y where homing leaves the carriage; blank = unknown
            "safety_home_y": "0",        # (this GRBL sets the origin at the home corner: 0, 0)
            "safety_window_moves": safety.DEFAULT_WINDOW_MOVES,  # restart needed after a change
            "safety_settle_seconds": 20,       # wait after a connect before $$ (was the Event Manager's G04P20.)
            "safety_soft_limits_off": True,    # $20=0 for the escape, back to $20=1 after homing
            "safety_hard_limits_on": True,     # $21=1 right before $H, back to $21=0 after
            # Park before a scheduled power-off: if the carriage is within
            # park_margin mm of an edge, move it inward just that much.
            "park_enabled": True,
            "park_margin": 50,
            # If the plug can't be reached at power-off: keep retrying this long,
            # then reboot the Pi once (resets a hung Wi-Fi chip) and try again.
            "poweroff_retry_minutes": 10,
            "poweroff_reboot_on_failure": True,
        }

    def get_settings_restricted_paths(self):
        # Keep plug credentials out of the unauthenticated settings payload.
        return {"admin": [["plug_user"], ["plug_password"]]}

    def on_settings_save(self, data):
        octoprint.plugin.SettingsPlugin.on_settings_save(self, data)
        self._refresh_safety_cfg()
        if not self._safety_enabled() and not self._safety_running:
            # Turned off: never leave the cycle waiting on a homing that won't come.
            self._guard_armed = False
            self._safety_blocking = None
            self._safety_ready.set()
            self._set_safety_state("disabled", "")
        elif self._safety_enabled() and self._safety_state == "disabled":
            self._set_safety_state("idle", "runs at the next controller connect (or press the button)")
        self._persist_if_changed()  # bounds/grid may have changed
        # If the master switch was just enabled, arm autostart (no-op if running).
        self._maybe_autostart(reason="settings")

    # -------------------------------------------------------------- templates
    def get_template_configs(self):
        return [
            # Settings panel: let OctoPrint bind it (so `settings.plugins.sandtable.X`
            # in the template resolves correctly). Do NOT attach our custom view model
            # to it, or the binding context changes and the fields won't populate.
            {"type": "settings", "name": "SandTable", "custom_bindings": False},
            {"type": "tab", "name": "SandTable", "custom_bindings": True},
        ]

    def get_assets(self):
        return {"js": ["js/sandtable.js"], "css": ["css/sandtable.css"]}

    # ----------------------------------------------------------------- events
    def on_after_startup(self):
        self._tick_timer = RepeatedTimer(SAFETY_TICK_SECONDS, self._safety_tick)
        self._tick_timer.start()
        # Not an immediate _on_controller_connected(): the replayed Connected
        # event does that, and handling the same connect twice re-ran the whole
        # escape + homing (seen on the real table, 2026-12-02).
        # (A sleeping thread, not threading.Timer: that waits on the wall clock.)
        self._run_bg(self._startup_connect_check, STARTUP_CONNECT_CHECK_SECONDS)
        if self._poweroff_after_reboot:
            self._run_bg(self._resume_power_off)
        self._maybe_autostart(reason="startup")

    def _startup_connect_check(self, delay=0.0):
        if delay:
            time.sleep(delay)
        if not self._connected_seen and self._printer.is_operational():
            self._logger.info("SandTable: connected without a Connected event: treating it as a fresh connect")
            self._on_controller_connected()

    def on_shutdown(self):
        if self._persister is not None:
            self._persister.flush(timeout=3.0)

    def on_event(self, event, payload):
        if event == Events.CONNECTED:
            self._connected_seen = True
            self._conn_epoch += 1
            self._on_controller_connected()
            self._maybe_autostart(reason="connected")
        elif event == Events.DISCONNECTED:
            self._conn_epoch += 1
            self._invalidate_position("controller disconnected")
        elif event == Events.PRINT_STARTED:
            if self._guard_armed:
                # Something (f1sisyphus, a manual print...) started before the
                # escape + homing finished. Its motion is already being held
                # back by the sending hook; pause it so it resumes intact after.
                self._logger.warning("SandTable: boot safety: pausing a print that started before homing finished")
                self._foreign_paused = True
                self._printer.pause_print()
        elif event == Events.PRINT_DONE:
            self._run_bg(self._handle_print_done, payload)
        elif event in (Events.PRINT_FAILED, Events.PRINT_CANCELLED, Events.ERROR):
            dropped, _ = self._take_held_lines()
            if dropped:
                self._logger.info("SandTable: boot safety: print stopped, forgetting its %d held line(s)",
                                  len(dropped))
            self._run_bg(self._handle_print_stop, event, payload)

    # ------------------------------------------------------------- public ops
    def start_cycle(self, rounds_override=None):
        with self._lock:
            if self._running:
                return False, "Cycle already running"
            if rounds_override is not None:
                try:
                    r = int(rounds_override)
                    self._rounds = 0 if r <= 0 else max(1, r)  # 0 = unlimited (until stopped)
                except (TypeError, ValueError):
                    self._rounds = max(1, self._settings.get_int(["rounds"]) or 1)
            else:
                self._rounds = max(1, self._settings.get_int(["rounds"]) or 1)
            self._round = 0
            self._phase = None
            self._current_path = None
            self._skip = False
            self._last_error = None
            self._recover_attempts = 0
            self._running = True
            if self._poweroff_after_reboot:
                self._logger.info("SandTable: a cycle was started: cancelling the pending power-off")
                self._poweroff_after_reboot = None

        action, phase, rnd = cycle.START
        self._round = rnd
        self._phase = phase
        if self._safety_enabled() and not self._safety_ready.is_set():
            # Escape + homing still running: don't hold the caller (the Shelly
            # waker's HTTP request) for a minute -- start once it's done.
            self._run_bg(self._first_action_bg, action)
            return True, "Cycle started (waiting for the boot-safety escape + homing)"
        try:
            self._do_action(action)
        except (CycleError, ValueError, PlugError) as exc:
            self._stop_with_error(str(exc))
            return False, str(exc)
        return True, "Cycle started"

    def _first_action_bg(self, action):
        try:
            self._do_action(action)
        except (CycleError, ValueError, PlugError) as exc:
            self._stop_with_error(str(exc))

    def stop_cycle(self):
        with self._lock:
            was_running = self._running
            self._running = False
            self._current_path = None
            self._skip = False
        if self._printer.is_printing():
            self._printer.commands("!", force=True)
            self._printer.cancel_print()
            self._wait_until_not_printing(timeout=10)
            self._immediate_stop()
        self._logger.info("SandTable: cycle stopped by request")
        return was_running

    def skip_current(self):
        with self._lock:
            if not self._running:
                return False, "Cycle is not running"
            if self._skip:
                return True, "Already skipping"
            if self._pausing:
                self._skip = True  # _pause_between() will see this and exit early
                return True, "Skipping pause"
            if not self._printer.is_printing():
                return False, "Nothing is printing to skip"
            self._skip = True
            self._stop_complete.clear()
        self._printer.commands("!", force=True)  # best-effort immediate feed-hold request
        self._printer.cancel_print()
        # OctoPrint's serial writer serializes ALL sends (including force=True
        # ones) through one lock shared with the active file-streamer -- so
        # our commands don't actually jump the queue, they just wait their
        # turn behind whatever the streamer is still pushing until
        # cancel_print() genuinely stops it. Confirmed empirically: our '!'
        # and '\x18' showed up in serial.log milliseconds apart despite a
        # 3s Python-level sleep between them, because both calls sat queued
        # behind the same backlog and only got serviced once that cleared --
        # the sleep elapsed while blocked, not while GRBL was decelerating.
        # Wait for is_printing() to actually go False before doing anything
        # timing-sensitive, so the channel is genuinely free and our sleep
        # in _immediate_stop() means what it says.
        self._wait_until_not_printing(timeout=10)
        self._immediate_stop()
        self._stop_complete.set()
        return True, "Skipping current pattern"

    def _wait_until_not_printing(self, timeout):
        deadline = _now() + timeout
        while _now() < deadline and self._printer.is_printing():
            time.sleep(0.1)

    def _immediate_stop(self):
        """Reset GRBL to a clean Idle state after skip_current() has already
        sent '!' (feed hold) and confirmed via is_printing()==False that
        OctoPrint's file-streamer has genuinely stopped competing for the
        serial channel (see the comment there for why that confirmation
        matters -- force=True does not give realtime commands priority over
        an active stream; they share the same send lock).

        With the channel now free, this sleep is real physical settle time,
        not queueing delay: the fastest feedrate anything in this codebase
        uses is 6000 mm/min (100 mm/s, manualdraw's jog_feedrate) and GRBL's
        configured acceleration is 50 mm/s^2 ($120/$121), so worst-case
        stop-from-full-speed takes 100/50 = 2.0s; 3.0s leaves a full second
        of margin. Soft-resetting GRBL while it's still physically
        decelerating trips Grbl ALARM:3 ("Reset while in motion ... lost
        steps are likely"), which then makes GRBL reject every G-code line
        the streamer sends with "error:9 G-code lock" until unlocked --
        that's the failure mode this wait exists to avoid.

        '\\x18' (soft reset) cleanly drops GRBL back to Idle. It also wipes
        GRBL's modal feedrate: most of our gcode files never set their own F
        (they've always relied on whatever F was left over from the previous
        job -- true for every job until this reset existed), so '$X'
        (unlock -- harmless no-op if no alarm was raised) is followed by an
        explicit 'G1 F2000' to re-arm a safe default. Without it, the next
        file printed would have every line rejected with "error:22 Undefined
        feed rate": nothing moves, which looks exactly like a crash but isn't
        one.
        """
        try:
            time.sleep(3.0)
            self._printer.commands("\x18", force=True)
            time.sleep(0.5)
            self._printer.commands("$X", force=True)
            time.sleep(0.2)
            self._printer.commands("G1 F{}".format(DEFAULT_SAFE_FEEDRATE), force=True)
        except Exception:
            self._logger.exception("SandTable: immediate stop failed")

    # --------------------------------------------------------- event handlers
    def _handle_print_done(self, payload, skip_pause=False):
        with self._lock:
            if not self._running:
                return
            if not self._is_our_print(payload):
                self._logger.debug("SandTable: ignoring PrintDone for a non-managed file")
                return
            self._recover_attempts = 0  # a completed print clears the recovery counter
            action, next_phase, next_round = cycle.advance(self._phase, self._round, self._rounds)
            self._round = next_round
            self._phase = next_phase

        if skip_pause:
            # This event is delivered on OctoPrint's event-worker thread,
            # concurrently with skip_current()'s own thread still running
            # cancel_print() + _immediate_stop() (feed-hold, wait for the
            # ball to physically stop, soft-reset, unlock, restore feedrate).
            # Without waiting here, we've on occasion gotten far enough to
            # select and start the *next* file while that reset was still
            # in-flight -- the new file's G1 lines arrive while GRBL is mid-
            # reset/alarm and every one bounces off with "error:9 G-code
            # lock". Block until the other thread signals it's genuinely
            # done before touching the printer again.
            _wait_for(self._stop_complete, 10)
        elif action in (cycle.ACTION_PRINT_ERASER, cycle.ACTION_COMPLETE):
            # After a draw, pause before the next eraser or the final power-
            # off -- but only for a *naturally finished* drawing. A manual
            # skip already means the user wants the table to move on now,
            # not sit idle for post_draw_pause_seconds.
            pause = self._settings.get_int(["post_draw_pause_seconds"]) or 0
            self._pause_between(pause)
            with self._lock:
                if not self._running:
                    return  # cycle was stopped during the pause

        if action == cycle.ACTION_COMPLETE:
            with self._lock:
                self._running = False
                self._current_path = None
            self._logger.info("SandTable: cycle complete after %d round(s); starting power-off", self._rounds)
            self._power_off_sequence()
        else:
            try:
                self._do_action(action)
            except (CycleError, ValueError, PlugError) as exc:
                self._stop_with_error(str(exc))

    def _handle_print_stop(self, event, payload):
        # A single cancel emits BOTH a PrintCancelled and a PrintFailed(reason=
        # "cancelled") event. Without de-duping, the first consumes the skip flag
        # and advances the cycle, then the twin event sees skip already cleared,
        # mis-reads it as a spontaneous failure, and kills the cycle (running=
        # False) -- the table draws one more pattern then silently stops. Key off
        # the stopped file so only the first of the pair is acted on; the key is
        # re-armed in _print_file when the next print actually starts.
        stop_key = (payload or {}).get("path") or (payload or {}).get("name") or self._current_path
        with self._lock:
            if stop_key is not None and stop_key == self._stop_dedup_key:
                return
            self._stop_dedup_key = stop_key
            running = self._running
            skipping = self._skip
            if skipping:
                self._skip = False
        if not running:
            return
        if skipping:
            # We cancelled on purpose to skip the current pattern -> advance
            # immediately, bypassing the post-draw pause (that pause is for
            # letting a *naturally finished* drawing sit before the eraser
            # wipes it -- a manual skip means the user wants to move on now).
            self._handle_print_done(payload, skip_pause=True)
            return
        reason = (payload or {}).get("reason", "")
        label = "print {} {}".format(event, reason).strip()
        if event == Events.PRINT_CANCELLED or reason == "cancelled":
            # Deliberate cancel from the UI (not a malfunction) -> respect it.
            self._stop_with_error(label)
            return
        if not self._settings.get_boolean(["auto_recover"]):
            self._stop_with_error(label)
            return
        self._attempt_recovery(label)

    def _attempt_recovery(self, reason):
        """Self-heal after a communication death (GRBL freeze -> 'Offline after
        error'). Reconnecting reopens the serial port, which auto-resets the
        controller and unfreezes it; then the failed file is restarted. Gives
        up after 3 consecutive failures of the same file so a persistent
        hardware fault still surfaces instead of retrying forever."""
        with self._lock:
            if not self._running:
                return
            self._recover_attempts += 1
            attempt = self._recover_attempts
            path = self._current_path
        if attempt > 3:
            self._stop_with_error("giving up after 3 recovery attempts: {}".format(reason))
            return
        self._logger.warning(
            "SandTable: %s -- recovery attempt %d/3, reconnecting to reset the controller",
            reason, attempt,
        )
        self._invalidate_position("recovery reconnect")
        try:
            self._printer.disconnect()
        except Exception:
            pass
        time.sleep(5)
        try:
            self._printer.connect()
        except Exception:
            self._logger.exception("SandTable: reconnect failed during recovery")
        if not self._wait_ready(timeout=120):
            self._stop_with_error(
                "printer did not come back after recovery reconnect ({})".format(reason)
            )
            return
        with self._lock:
            if not self._running:
                return
        if path is None:
            self._stop_with_error("recovery aborted: no file to restart")
            return
        try:
            self._logger.info("SandTable: recovered, restarting %s", path)
            self._print_file(path)
        except (CycleError, ValueError, PlugError) as exc:
            self._stop_with_error(str(exc))

    # ----------------------------------------------------------- cycle engine
    def _do_action(self, action):
        if action == cycle.ACTION_PRINT_ERASER:
            self._phase = cycle.PHASE_ERASER
            self._print_file(self._next_file("eraser"))
        elif action == cycle.ACTION_PRINT_DRAW:
            self._phase = cycle.PHASE_DRAW
            self._print_file(self._next_file("draw"))
        else:
            raise CycleError("Unknown action: {!r}".format(action))

    def _print_file(self, path):
        if not self._wait_ready():
            raise CycleError(self._safety_gate_error or "Printer was not ready to start the next print")
        with self._lock:
            self._current_path = path
            # Re-arm stop de-dup for this fresh print. Safe against the twin-event
            # race: the duplicate stop arrives within ms of the first, well before
            # _wait_ready (>=0.5s) lets us reach here for the next print.
            self._stop_dedup_key = None
        rounds_label = "unlimited" if self._rounds <= 0 else str(self._rounds)
        self._logger.info(
            "SandTable: printing %s (%s, round %d/%s)",
            path, self._phase, self._round + 1, rounds_label,
        )
        # Guarantee a valid modal feedrate before every file, not just the
        # first one after boot -- cheap (one line, harmless even when a
        # feedrate is already set) and removes any dependency on individual
        # gcode files remembering to set their own F. See DEFAULT_SAFE_FEEDRATE.
        self._printer.commands("G1 F{}".format(DEFAULT_SAFE_FEEDRATE), force=True)
        self._printer.select_file(path, False, printAfterSelect=True)

    def _next_file(self, kind):
        folder = self._settings.get(["eraser_folder" if kind == "eraser" else "draw_folder"])
        index_key = "eraser_index" if kind == "eraser" else "draw_index"
        pool = self._list_pool(folder)
        if not pool:
            raise CycleError("No G-code files found in the '{}' folder".format(folder))
        index = self._settings.get_int([index_key]) or 0
        name, new_index = cycle.pick_next(pool, index)
        self._settings.set_int([index_key], new_index)
        self._settings.save()  # persist so we resume correctly after the power cycle
        return name

    def _stop_with_error(self, message):
        with self._lock:
            self._running = False
            self._current_path = None
            self._last_error = message
        self._logger.error("SandTable: stopping cycle: %s", message)

    # --------------------------------------------------------------- power off
    def _power_off_sequence(self, after_reboot=False):
        try:
            self._logger.info("SandTable: park before power-off: %s", self.park_for_power_off())
        except Exception:
            self._logger.exception("SandTable: park before power-off failed; powering off anyway")
        dry = self._settings.get_boolean(["dry_run"])
        delay = self._settings.get_int(["off_delay_seconds"]) or 0
        shutdown = self._settings.get_boolean(["shutdown_pi"])
        plug_type = self._settings.get(["plug_type"])
        host = self._settings.get(["plug_host"])

        if dry:
            self._logger.info(
                "SandTable DRY RUN: would power off via %s@%s (delay %ss); shutdown_pi=%s",
                plug_type, host, delay, shutdown,
            )
            return

        try:
            plug = make_plug(
                plug_type, host,
                self._settings.get(["plug_user"]),
                self._settings.get(["plug_password"]),
            )
        except PlugError as exc:  # configuration problem: retrying won't help
            self._stop_with_error("power-off failed, leaving machine on: {}".format(exc))
            return
        error = self._plug_off_with_retries(plug, delay, host)
        if error is None:
            self._poweroff_status = "sent to {} (off in {}s)".format(host, delay)
            self._logger.info("SandTable: sent power-off (delay %ss) to %s", delay, host)
            if shutdown:
                self._shutdown_pi()
            return
        if error.startswith("cancelled"):
            self._poweroff_status = error
            self._logger.info("SandTable: power-off %s", error)
            return
        # Couldn't cut the table's power -> do NOT shut the Pi down, or we'd
        # leave the table running with no controller.
        if (not after_reboot and self._settings.get_boolean(["poweroff_reboot_on_failure"])
                and self._reboot_for_power_off(error)):
            return
        self._poweroff_status = "failed: {}".format(error)
        self._stop_with_error("power-off failed, leaving machine on: {}".format(error))

    def _plug_off_with_retries(self, plug, delay, host):
        """None once the plug took the command, else the last error. Network
        blips and a Shelly re-joining Wi-Fi last seconds; keep trying for
        poweroff_retry_minutes. Gives up early if a new cycle gets started."""
        minutes = self._settings.get_float(["poweroff_retry_minutes"])
        budget = 10.0 * 60 if minutes is None else max(0.0, minutes) * 60
        deadline = _now() + budget
        attempt = 0
        while True:
            with self._lock:
                if self._running:
                    return "cancelled: a new cycle was started"
            attempt += 1
            try:
                plug.off(delay)
                if attempt > 1:
                    self._logger.info("SandTable: power-off went through at attempt %d", attempt)
                return None
            except PlugError as exc:
                error = str(exc)
            left = deadline - _now()
            if left <= 0:
                return error
            if attempt == 1:
                self._logger.warning(
                    "SandTable: power-off failed (%s); retrying every %ds for up to %d min",
                    error, POWEROFF_RETRY_SECONDS, budget // 60,
                )
            self._poweroff_status = "retrying: {} unreachable ({}), attempt {}".format(host, error, attempt)
            time.sleep(min(POWEROFF_RETRY_SECONDS, left))

    def _reboot_for_power_off(self, error):
        """The plug stayed unreachable: most likely the Pi's own network is
        dead (2026-12-03: an under-voltage hung the Wi-Fi chip for good, while
        the drawing carried on over USB). A reboot resets the chip; the request
        file makes the next startup power off instead of drawing."""
        cmd = self._settings.global_get(["server", "commands", "systemRestartCommand"])
        if not cmd:
            self._logger.warning("SandTable: no systemRestartCommand configured: cannot reboot to retry the power-off")
            return False
        path = os.path.join(self.get_plugin_data_folder(), POWEROFF_PENDING_FILE)
        try:
            safety.save_state_atomic(path, {"version": 1, "created": time.time(), "error": error})
        except Exception:
            self._logger.exception("SandTable: could not save the power-off request; not rebooting")
            return False
        self._poweroff_status = "rebooting to reset the network, then powering off ({})".format(error)
        self._logger.error(
            "SandTable: power-off still failing (%s): the Pi's network looks dead. "
            "Rebooting with %r to reset it; the power-off runs again after the reboot.", error, cmd,
        )
        try:
            subprocess.Popen(cmd, shell=True)
        except Exception:
            self._logger.exception("SandTable: reboot command failed")
            try:
                os.remove(path)
            except OSError:
                pass
            return False
        return True

    def _take_poweroff_request(self):
        """Read-and-delete the request _reboot_for_power_off left. Honoured
        only if fresh: fake-hwclock saves the time at a clean shutdown, so after
        our own reboot the clock reads just past `created`; after a power cut
        it reads the last hourly save (earlier), and a later boot is too old."""
        path = os.path.join(self.get_plugin_data_folder(), POWEROFF_PENDING_FILE)
        data = safety.load_state(path)
        if data is None:
            return None
        try:
            os.remove(path)
        except OSError:
            pass
        try:
            age = time.time() - float(data.get("created"))
        except (TypeError, ValueError):
            age = None
        if age is None or not (-5 <= age <= POWEROFF_PENDING_MAX_AGE):
            self._logger.warning("SandTable: ignoring a stale power-off request (age %s s)", age)
            return None
        self._logger.warning("SandTable: rebooted to reset the network after a failed power-off: "
                             "powering off once the table is ready (no autostart)")
        return data

    def _resume_power_off(self):
        # Park needs a known position: let the boot-safety escape + homing finish.
        if not self._wait_ready(timeout=120):
            self._logger.warning("SandTable: table not ready after the reboot; powering off without parking")
        with self._lock:
            if self._running or not self._poweroff_after_reboot:
                return  # someone started a cycle meanwhile
            self._poweroff_after_reboot = None
        self._power_off_sequence(after_reboot=True)

    def park_for_power_off(self):
        """Before a scheduled power-off: if the carriage is within park_margin
        mm of an edge, move it inward just that much (perpendicular to the
        edge -- every move draws in the sand, so only as far as needed). The
        next power-on then never starts next to the frame. Needs a known
        position: homed since the last controller reset.

        Also exposed as a plugin helper, so f1sisyphus parks before its own
        power-off. Returns a short message saying what happened."""
        msg = self._park()
        self._park_last = (time.time(), msg)
        try:
            self._plugin_manager.send_plugin_message(self._identifier, {"type": "park", "message": msg})
        except Exception:
            pass
        return msg

    def _park(self):
        if not self._settings.get_boolean(["park_enabled"]):
            return "disabled"
        if not self._printer.is_operational():
            return "skipped: table not connected"
        if self._printer.is_printing():
            return "skipped: a print is running"
        if self._guard_armed or self._safety_running:
            return "skipped: boot-safety escape + homing has not finished"
        cfg = self._safety_cfg
        epoch = self._conn_epoch
        # G4 is answered only once GRBL has run everything queued before it:
        # after its 'ok' the carriage is exactly at the last commanded point.
        status, line = self._send_and_wait("G4 P0", 120, epoch)
        if status != "ok":
            return "skipped: GRBL did not answer G4 ({} {})".format(status, line or "")
        with self._tracker_lock:
            self._tracker.mark_idle()
            frame_valid = self._tracker.frame_valid
            pos = self._tracker.position
        if not frame_valid:
            return "skipped: position unknown (not homed since the last reset)"
        dx, dy = safety.park_vector(pos, cfg["bounds"], cfg["park_margin"])
        if not (dx or dy):
            return "not needed: already {:.0f} mm or more from every edge".format(cfg["park_margin"])
        cmds = safety.escape_gcode(dx, dy, cfg["escape_feedrate"])
        move_timeout = (abs(dx) + abs(dy)) / max(cfg["escape_feedrate"] / 60.0, 1.0) + 30.0
        for cmd in cmds:
            status, line = self._send_and_wait(cmd, move_timeout if cmd.startswith("G4") else 15, epoch)
            if status != "ok":
                return "failed at {!r}: {} {}".format(cmd, status, line or "")
        with self._tracker_lock:
            self._tracker.mark_idle()
        self._persist_if_changed()
        if self._persister is not None:
            self._persister.flush(timeout=5.0)  # the parked sector must be on the SD card before power goes
        return "parked: moved X{:+.0f} Y{:+.0f} mm away from the edge".format(dx, dy)

    def _shutdown_pi(self):
        cmd = self._settings.global_get(["server", "commands", "systemShutdownCommand"])
        if not cmd:
            self._logger.warning(
                "SandTable: no systemShutdownCommand configured in OctoPrint; cannot shut down the host."
            )
            return
        self._logger.info("SandTable: shutting down host with: %s", cmd)
        try:
            subprocess.Popen(cmd, shell=True)
        except Exception:
            self._logger.exception("SandTable: host shutdown command failed")

    # ----------------------------------------------------------- autostart
    def _maybe_autostart(self, reason=""):
        if not self._settings.get_boolean(["enabled"]):
            return
        if not self._settings.get_boolean(["autostart_on_boot"]):
            return
        if self._poweroff_after_reboot:
            return  # we rebooted only to power off
        with self._lock:
            if self._running or self._autostart_inflight:
                return
            self._autostart_inflight = True
        self._logger.info("SandTable: autostart armed (%s)", reason)
        self._run_bg(self._autostart_worker)

    def _autostart_worker(self):
        try:
            if not self._wait_ready(timeout=120):
                self._logger.warning("SandTable: printer not ready in time; autostart aborted")
                return
            delay = self._settings.get_int(["startup_delay_seconds"]) or 0
            if delay > 0:
                time.sleep(delay)
            with self._lock:
                if self._running:
                    return
            self._logger.info("SandTable: autostarting cycle")
            self.start_cycle()
        finally:
            with self._lock:
                self._autostart_inflight = False

    # ------------------------------------------------- boot safety (blackout)
    # Every line OctoPrint sends feeds safety.MotionTracker, which knows the
    # box the carriage can physically be in; whenever that box's sectors
    # change they are written (atomically, off-thread) to the data folder.
    # After every controller reset (power-on, blackout, reconnect) the
    # recovery sequence reads them, moves towards the centre, then homes --
    # and nothing else may move the carriage or start a print until it's done.

    def _init_safety(self):
        self._refresh_safety_cfg()
        window = self._settings.get_int(["safety_window_moves"]) or safety.DEFAULT_WINDOW_MOVES
        self._tracker = safety.MotionTracker(window_moves=window)
        path = os.path.join(self.get_plugin_data_folder(), SAFETY_STATE_FILE)
        data = safety.load_state(path)
        box = safety.box_from_state(data)
        self._tracker.seed(box if box is not None else (None, None))
        region = self._region()
        if data is not None:
            self._persisted_key = safety.region_key(region, self._safety_cfg["bounds"])
            self._persisted_box = safety.pinned_box_from_state(data)
            self._persisted_saved_at = data.get("saved_at")
        self._persister = safety.AsyncPersister(path, self._logger)
        self._restore_path = os.path.join(self.get_plugin_data_folder(), GRBL_RESTORE_FILE)
        self._restore_pending = self._load_pending_restore()
        if self._restore_pending:
            self._logger.warning(
                "SandTable: GRBL settings %s were changed by an interrupted boot-safety run; "
                "they are put back at the next connect",
                ", ".join("${}={}".format(k, v) for k, v in sorted(self._restore_pending.items())),
            )
        if self._safety_enabled():
            # Position unknown until we've escaped + homed after the first connect.
            self._safety_ready.clear()
            self._guard_armed = True
            self._safety_state = "pending"
            self._safety_message = "waiting for the controller to connect"
        self._logger.info(
            "SandTable: boot safety %s; last saved carriage sector: %s%s",
            "enabled" if self._safety_enabled() else "disabled",
            safety.describe_region(region),
            "" if self._persisted_box is None else
            " (homing was cut short; precisely {})".format(safety.describe_box(self._persisted_box)),
        )

    def _refresh_safety_cfg(self):
        def num(key, default):
            try:
                return float(self._settings.get([key]))
            except (TypeError, ValueError):
                return float(default)

        bounds = safety.Bounds(num("table_min_x", 0), num("table_max_x", 370),
                               num("table_min_y", 0), num("table_max_y", 400))
        if bounds.max_x <= bounds.min_x or bounds.max_y <= bounds.min_y:
            self._logger.warning("SandTable: invalid table bounds %s, using 0-370 x 0-400", bounds)
            bounds = safety.Bounds(0.0, 370.0, 0.0, 400.0)
        home = None
        hx = str(self._settings.get(["safety_home_x"]) or "").strip()
        hy = str(self._settings.get(["safety_home_y"]) or "").strip()
        if hx and hy:
            try:
                home = (float(hx), float(hy))
            except ValueError:
                self._logger.warning("SandTable: ignoring non-numeric home position %r, %r", hx, hy)
        temp, homing_temp = {}, {}
        if self._settings.get_boolean(["safety_soft_limits_off"]):
            temp[20] = "0"
        if self._settings.get_boolean(["safety_hard_limits_on"]):
            homing_temp[21] = "1"  # only around $H, like the old Event Manager sequence
        self._safety_cfg = {
            "bounds": bounds,
            "grid": max(1, min(8, int(num("safety_grid", safety.DEFAULT_GRID)))),
            "escape_feedrate": max(100.0, num("safety_escape_feedrate", 1500)),
            "homing_command": str(self._settings.get(["safety_homing_command"]) or "").strip(),
            "homing_timeout": max(10, int(num("safety_homing_timeout", 120))),
            "home": home,
            "settle": max(0.0, num("safety_settle_seconds", 20)),
            "temp_settings": temp,
            "homing_settings": homing_temp,
            "park_margin": max(0.0, num("park_margin", 50)),
        }

    def _safety_enabled(self):
        return bool(self._settings.get_boolean(["safety_enabled"]))

    def _region(self):
        cfg = self._safety_cfg
        with self._tracker_lock:
            box = self._tracker.box()
        return safety.region_of(box, cfg["bounds"], cfg["grid"])

    def _escape_plan(self):
        """(where, dx, dy): a description of where the carriage can be and the
        escape towards the centre (precise box where the sectors say "anywhere")."""
        cfg = self._safety_cfg
        with self._tracker_lock:
            box = self._tracker.box()
        region = safety.region_of(box, cfg["bounds"], cfg["grid"])
        dx, dy = safety.escape_vector_for(box, region, cfg["bounds"])
        where = safety.describe_region(region)
        if (dx, dy) != safety.escape_vector(region, cfg["bounds"]):
            where = "{} (precisely {})".format(where, safety.describe_box(box))
        return where, dx, dy

    def _persist_if_changed(self, pin=None):
        """Cheap; called from the serial hooks. Writes only on a sector change,
        or when the pinned precise box changes. pin: True = pin the current box
        (homing starts), False = drop the pin (homed), None = keep it while the
        carriage can't have left it."""
        cfg = self._safety_cfg
        with self._tracker_lock:
            box = self._tracker.box()
            region = safety.region_of(box, cfg["bounds"], cfg["grid"])
            key = safety.region_key(region, cfg["bounds"])
            pinned = self._persisted_box
            if pin:
                pinned = safety.known_box(box)
            elif pin is not None or (pinned is not None and not safety.box_within(box, pinned)):
                pinned = None
            if key == self._persisted_key and pinned == self._persisted_box:
                return
            self._persisted_key = key
            self._persisted_box = pinned
        if self._persister is not None:
            self._persister.submit(safety.state_payload(region, cfg["bounds"], box=pinned))

    def _safety_tick(self):
        with self._tracker_lock:
            changed = self._tracker.tick(_now())
        if changed:
            self._persist_if_changed()

    def _set_safety_state(self, state, message):
        self._safety_state = state
        self._safety_message = message
        try:
            self._plugin_manager.send_plugin_message(self._identifier, {"type": "safety", "state": state})
        except Exception:
            pass

    # ---- controller lifecycle
    def _invalidate_position(self, reason):
        """The controller is being (or has been) reset: GRBL's coordinates are gone."""
        with self._tracker_lock:
            self._tracker.on_controller_reset()
        self._homing_inflight = False
        if self._safety_enabled():
            self._safety_ready.clear()
            self._guard_armed = True
            if not self._safety_running:
                self._set_safety_state("pending", "{}: waiting to escape + home".format(reason))
        self._persist_if_changed()

    def _on_controller_connected(self):
        with self._tracker_lock:
            self._tracker.on_controller_reset()
        self._homing_inflight = False
        if self._safety_enabled():
            self._start_safety_sequence("controller connected")
        else:
            self._guard_armed = False
            self._safety_ready.set()
            if self._load_pending_restore():
                self._run_bg(self._restore_settings_worker, self._conn_epoch)

    def _start_safety_sequence(self, reason, settle=None):
        """settle: seconds to wait first (None = the configured post-connect settle)."""
        with self._lock:
            if self._safety_running:
                self._safety_rerun = True  # e.g. reconnected mid-run: go again afterwards
                return False
            self._safety_running = True
            self._safety_rerun = False
        self._safety_ready.clear()
        self._guard_armed = True
        if settle is None:
            settle = max(SAFETY_SETTLE_SECONDS, self._safety_cfg["settle"])
        self._run_bg(self._safety_worker, reason, settle)
        return True

    def _safety_worker(self, reason, settle=SAFETY_SETTLE_SECONDS):
        epoch = self._conn_epoch
        result = None
        try:
            self._set_safety_state("running", "{}: waiting {:.0f}s for the controller to settle".format(
                reason, settle))
            time.sleep(settle)
            deadline = _now() + 60
            while not self._printer.is_operational() and _now() < deadline:
                time.sleep(0.5)
            if not self._printer.is_operational():
                raise CycleError("controller not connected")
            if self._printer.is_printing() and not self._printer.is_paused():
                self._foreign_paused = True
                self._printer.pause_print()

            cfg = self._safety_cfg
            where, dx, dy = self._escape_plan()
            self._logger.info(
                "SandTable: boot safety (%s): carriage in %s -> escape X%+.1f Y%+.1f mm, then %r",
                reason, where, dx, dy, cfg["homing_command"],
            )
            self._set_safety_state(
                "running",
                "escape X{:+.0f} Y{:+.0f} mm, then homing".format(dx, dy) if (dx or dy) else "homing",
            )
            result = safety.run_recovery(
                _SafetyIO(self, epoch), dx, dy,
                cfg["escape_feedrate"], cfg["homing_command"], cfg["homing_timeout"],
                temp_settings=cfg["temp_settings"], pending_restore=self._load_pending_restore(),
                homing_settings=cfg["homing_settings"],
            )
        except Exception as exc:
            if not isinstance(exc, CycleError):
                self._logger.exception("SandTable: boot safety sequence crashed")
            result = {"escaped": False, "homed": False, "error": str(exc), "blocking": False, "notes": []}
        finally:
            self._finish_safety(result, epoch)

    def _load_pending_restore(self):
        if not self._restore_path:
            return {}
        return safety.restore_from_state(safety.load_state(self._restore_path))

    def _save_pending_restore(self, restore):
        try:
            safety.save_state_atomic(self._restore_path, safety.restore_payload(restore))
        except Exception:
            self._logger.exception("SandTable: could not persist the GRBL settings to put back")
        self._restore_pending = dict(restore)

    def _restore_settings_worker(self, epoch):
        """Boot safety is off now, but an interrupted run left GRBL settings
        changed (a blackout between "$20=0" and "$20=1"): put them back."""
        time.sleep(SAFETY_SETTLE_SECONDS)
        pending = self._load_pending_restore()
        if not pending:
            return
        io = _SafetyIO(self, epoch)
        failed = {}
        for num in sorted(pending):
            # Generous timeout: the Event Manager homing on connect may be ahead of us.
            status, line = io.send("${}={}".format(num, pending[num]), 150)
            if status != "ok":
                failed[num] = pending[num]
        self._save_pending_restore(failed)
        if failed:
            self._logger.error("SandTable: could not put back GRBL settings %s", failed)
        else:
            self._logger.info("SandTable: put back GRBL settings %s", pending)

    def _finish_safety(self, result, epoch):
        result = result or {}
        self._safety_last = result
        self._restore_pending = self._load_pending_restore()
        with self._lock:
            self._safety_running = False
            rerun = self._safety_rerun
            self._safety_rerun = False
        if rerun:
            self._start_safety_sequence("controller reconnected")
            return
        if epoch != self._conn_epoch and not self._printer.is_operational():
            # Disconnected mid-run: keep everything held until the next connect.
            self._set_safety_state("pending", "controller disconnected during the sequence")
            return

        error = result.get("error")
        self._safety_blocking = error if result.get("blocking") else None
        if error:
            self._logger.error("SandTable: boot safety: %s", error)
            self._set_safety_state("failed", error)
        else:
            parts = []
            if result.get("escaped"):
                parts.append("escaped X{:+.0f} Y{:+.0f} mm".format(result.get("dx", 0), result.get("dy", 0)))
            parts.append("homed" if result.get("homed") else "not homed")
            self._set_safety_state("done", ", ".join(parts))
        for note in result.get("notes") or []:
            self._logger.warning("SandTable: boot safety: %s", note)

        with self._guard_lock:
            self._guard_armed = False
        held, overflow = self._take_held_lines()
        if self._guard_dropped:
            self._logger.warning("SandTable: boot safety held back %d motion command(s) from others",
                                 self._guard_dropped)
            self._guard_dropped = 0
        self._safety_ready.set()
        foreign_paused, self._foreign_paused = self._foreign_paused, False
        if foreign_paused:
            self._resume_held_print(held, overflow)
        elif held or overflow:
            self._logger.warning("SandTable: boot safety: %d held print line(s) with no paused print to "
                                 "send them to: dropped", len(held))

    def _take_held_lines(self):
        """The held file lines (and whether some didn't fit), emptying the buffer."""
        with self._guard_lock:
            held, self._guard_held = self._guard_held, []
            overflow, self._guard_held_overflow = self._guard_held_overflow, False
        return held, overflow

    def _resume_held_print(self, held, overflow):
        """Resume the print that boot safety paused, its held-back lines first.

        OctoPrint drains its command queue before it reads the next file line,
        so lines sent with printer.commands() while the print is paused go out,
        in order, before the rest of the file."""
        if self._safety_blocking:
            self._logger.warning(
                "SandTable: leaving the paused print paused: homing failed%s",
                "" if not held else " (its first {} line(s) are held back: cancel it and start it "
                                    "again rather than resuming it)".format(len(held)))
            return
        if not self._wait_paused(GUARD_PAUSE_WAIT_SECONDS):
            if held or overflow:
                # Resuming now would draw the file with a hole in it.
                self._logger.error("SandTable: the print boot safety tried to pause kept going: cancelling "
                                   "it rather than drawing it with %d line(s) missing", len(held))
                self._printer.cancel_print()
            return
        if overflow:
            self._logger.error("SandTable: more than %d print lines arrived during boot safety: cancelling "
                               "the print rather than drawing it with lines missing", GUARD_HOLD_MAX_LINES)
            self._printer.cancel_print()
            return
        if held:
            self._logger.info("SandTable: boot safety done: sending the %d line(s) of the print it held back, "
                              "then resuming it", len(held))
            self._printer.commands(held, tags={GUARD_REPLAY_TAG})
        else:
            self._logger.info("SandTable: boot safety done, resuming the print it paused")
        self._printer.resume_print()

    def _wait_paused(self, timeout):
        deadline = _now() + timeout
        while True:
            if self._printer.is_paused():
                return True
            pausing = getattr(self._printer, "is_pausing", None)
            if not (pausing and pausing()) or _now() >= deadline:
                return False
            time.sleep(0.2)

    def _wait_for_safe_position(self):
        self._safety_gate_error = None
        if not self._safety_enabled():
            return True
        timeout = self._safety_cfg["homing_timeout"] + self._safety_cfg["settle"] + 180
        if not _wait_for(self._safety_ready, timeout):
            self._safety_gate_error = "boot-safety escape + homing did not finish within {}s".format(timeout)
            return False
        if self._safety_blocking:
            self._safety_gate_error = "boot-safety homing failed: {}".format(self._safety_blocking)
            return False
        return True

    def wait_until_safe(self, timeout=None):
        """Helper for other plugins (f1sisyphus): block until the boot-safety
        escape + homing is done, so nothing moves while the position is unknown.
        Returns (True, state) when the ball may move, (False, reason) when the
        sequence failed or did not finish within `timeout` seconds."""
        if not self._safety_enabled():
            return True, "boot safety disabled"
        if timeout is None:
            timeout = self._safety_cfg["homing_timeout"] + self._safety_cfg["settle"] + 180
        if not _wait_for(self._safety_ready, float(timeout)):
            return False, "escape + homing did not finish within {:.0f}s ({})".format(
                float(timeout), self._safety_state)
        if self._safety_blocking:
            return False, "homing failed: {}".format(self._safety_blocking)
        return True, self._safety_state

    def next_eraser(self):
        """Helper for f1sisyphus: the next file of the eraser rotation, moving
        the pointer on as a cycle would. None when the folder has no G-code."""
        try:
            return self._next_file("eraser")
        except CycleError:
            return None

    def commanded_position(self):
        """Helper: where the ball ends up once GRBL has drawn everything sent so
        far, as (x, y) in mm, or None when that isn't known exactly."""
        with self._tracker_lock:
            if not self._tracker.frame_valid:
                return None
            ix, iy = self._tracker.position
        if ix is None or iy is None or ix[1] - ix[0] > 0.5 or iy[1] - iy[0] > 0.5:
            return None
        return ((ix[0] + ix[1]) / 2.0, (iy[0] + iy[1]) / 2.0)

    def _send_and_wait(self, cmd, timeout, epoch):
        """Send one command and wait for GRBL's answer to *that* command.

        OctoPrint talks to GRBL ping-pong (next line only after the 'ok'), so
        the first ok/error/ALARM after our line goes out is the answer to it.
        The tag lets the sending hook recognise our line among everyone else's.
        """
        with self._ack_lock:
            self._ack_seq += 1
            tag = "{}:{}".format(SAFETY_TAG_PREFIX, self._ack_seq)
            waiter = {"tag": tag, "armed": False, "barrier": False, "status": None, "line": None,
                      "event": threading.Event()}
            self._await = waiter
        try:
            self._printer.commands([cmd, SYNC_BARRIER], tags={tag}, force=True)
            deadline = _now() + timeout
            while not _wait_for(waiter["event"], 0.5, poll=0.05):
                if epoch != self._conn_epoch:
                    return "disconnected", None
                if _now() >= deadline:
                    return "timeout", None
            return waiter["status"], waiter["line"]
        finally:
            with self._ack_lock:
                if self._await is waiter:
                    self._await = None

    # ---- serial hooks
    def on_gcode_sending(self, comm_instance, phase, cmd, cmd_type, gcode, subcode=None, tags=None, *args, **kwargs):
        if not cmd:
            return None
        ours = bool(tags) and any(str(t).startswith(SAFETY_TAG_PREFIX) for t in tags)
        if self._guard_armed and not ours:
            from_file = bool(tags) and "source:file" in tags
            if from_file or safety.is_guarded_command(cmd):
                with self._guard_lock:
                    if self._guard_armed:  # not disarmed meanwhile
                        return self._hold_back(cmd, from_file)
        waiter = self._await
        if waiter is not None and ours and waiter["tag"] in tags:
            if waiter["armed"] and cmd.strip().upper() == SYNC_BARRIER:
                waiter["barrier"] = True
            waiter["armed"] = True
        if cmd.strip().upper().startswith("$H"):
            # Ours is followed by the $G barrier: done = its [GC:...]. Anyone
            # else's: the first reply, as before.
            self._homing_inflight = "barrier" if ours else "ok"
            with self._tracker_lock:
                self._tracker.on_homing_started(self._safety_cfg["home"], _now())
            self._persist_if_changed(pin=True)  # a cut-short homing must still escape next boot
        return None

    def _hold_back(self, cmd, from_file):
        """Position unknown and/or our escape (relative mode!) in progress: an
        absolute move from someone else now could hit the frame. Also dwells and
        $20/$21/$22 writes (the Event Manager homing on connect). A print's
        lines are all kept, in order (a G90/G91 too: it must not reach GRBL in
        the middle of the escape or out of order), and sent before the rest of
        the file when it resumes; everything else is dropped. Caller holds
        _guard_lock."""
        if from_file:
            if not self._guard_held and not self._guard_held_overflow:
                self._logger.warning(
                    "SandTable: boot safety holding back a print from %r on until escape + homing is done; "
                    "its lines are sent when it resumes", cmd)
            if len(self._guard_held) < GUARD_HOLD_MAX_LINES:
                self._guard_held.append(cmd)
            else:
                self._guard_held_overflow = True
            return (None,)
        if self._guard_dropped == 0:
            self._logger.warning(
                "SandTable: boot safety holding back %r (and any further motion) until escape + homing is done",
                cmd,
            )
        self._guard_dropped += 1
        return (None,)

    def on_gcode_sent(self, comm_instance, phase, cmd, cmd_type, gcode, subcode=None, tags=None, *args, **kwargs):
        if not cmd:
            return
        ours = bool(tags) and any(str(t).startswith(SAFETY_TAG_PREFIX) for t in tags)
        with self._tracker_lock:
            changed = self._tracker.feed_line(cmd, _now())
        if changed:
            # Our escape/park moves are few and their box is exact: keep it
            # pinned, so a cut in the middle of the escape still escapes next boot.
            self._persist_if_changed(pin=True if ours else None)

    def on_gcode_received(self, comm_instance, line, *args, **kwargs):
        if not line:
            return line
        s = line.strip()
        if s.startswith("$"):
            m = _GRBL_SETTING_RE.match(s)
            if m:
                self._grbl_settings[int(m.group(1))] = m.group(2)
            return line
        if s.startswith("[GC:"):
            waiter = self._await
            if waiter is not None and waiter["barrier"] and waiter["status"] is None:
                waiter["status"], waiter["line"] = "ok", "ok"
                waiter["event"].set()
            if self._homing_inflight == "barrier":
                self._resolve_homing(True)
            return line
        low = s.lower()
        if low.startswith("ok"):
            kind = "ok"
        elif low.startswith("alarm") or "alarm:" in low:
            kind = "alarm"
        elif low.startswith("error") or "error:" in low:
            kind = "error"
        else:
            return line

        waiter = self._await
        if waiter is not None and waiter["armed"] and waiter["status"] is None and kind != "ok":
            # error/ALARM after our command went out: that's its answer (a stray
            # "ok" never is -- completion is the [GC:...] of the barrier).
            waiter["status"], waiter["line"] = kind, s
            waiter["event"].set()

        if self._homing_inflight == "ok" or (self._homing_inflight == "barrier" and kind != "ok"):
            self._resolve_homing(kind == "ok")
        elif kind == "alarm":
            m = _ALARM_CODE_RE.search(s)
            if not (m and m.group(1) == "2"):  # ALARM:2 (soft limit) keeps the position
                with self._tracker_lock:
                    self._tracker.on_position_lost()
                self._persist_if_changed()
        return line

    def _resolve_homing(self, ok):
        self._homing_inflight = False
        with self._tracker_lock:
            if ok:
                self._tracker.on_homed(self._safety_cfg["home"])
            else:
                self._tracker.on_homing_failed()
        if ok:
            self._last_homed_at = time.time()
        # Homed: back to plain sectors. Failed: the carriage only moved towards
        # home, so the pinned box still holds it -- keep it for the next boot.
        self._persist_if_changed(pin=False if ok else None)

    def _safety_status(self):
        cfg = self._safety_cfg
        where, dx, dy = self._escape_plan()
        persister = self._persister
        with self._tracker_lock:
            frame_valid = self._tracker.frame_valid
            box = self._tracker.box()
        region = safety.region_of(box, cfg["bounds"], cfg["grid"])
        saved_at = persister.last_saved_at if persister and persister.last_saved_at else self._persisted_saved_at
        return {
            "enabled": self._safety_enabled(),
            "state": self._safety_state,
            "message": self._safety_message,
            "region": where,
            "unknown": safety.is_unknown(region) and safety.known_box(box) is None,
            "escape": [round(dx, 1), round(dy, 1)],
            "frame_valid": frame_valid,
            "last_homed_at": self._last_homed_at,
            "saved_at": saved_at,
            "writes": persister.writes if persister else 0,
            "write_error": persister.last_error if persister else None,
            "soft_limits": self._grbl_settings.get(20),
            "hard_limits": self._grbl_settings.get(21),
            "homing_enabled": self._grbl_settings.get(22),
            "toggles_soft_limits": 20 in cfg["temp_settings"],
            "restore_pending": ["${}={}".format(k, v) for k, v in sorted((self._restore_pending or {}).items())],
            "event_homing": self._event_homing_subscriptions(),
            "park_enabled": bool(self._settings.get_boolean(["park_enabled"])),
            "park_margin": cfg["park_margin"],
            "park_last": self._park_last[1] if self._park_last else None,
            "park_last_at": self._park_last[0] if self._park_last else None,
            "notes": list((self._safety_last or {}).get("notes") or []),
        }

    def _event_homing_subscriptions(self):
        """Names of OctoPrint Event Manager subscriptions that send guarded
        commands on Connected -- on this table: homing1..4 = G04P20., $21=1,
        $H, $21=0. While boot safety runs they are held back; with boot safety
        off they still home the table as before."""
        try:
            if self._settings.global_get(["events", "enabled"]) is False:
                return []
            subs = self._settings.global_get(["events", "subscriptions"]) or []
        except Exception:
            return []
        names = []
        for i, sub in enumerate(subs):
            if not isinstance(sub, dict) or sub.get("enabled", True) is False:
                continue
            if sub.get("type") != "gcode":
                continue
            ev = sub.get("event")
            if "Connected" not in (ev if isinstance(ev, list) else [ev]):
                continue
            cmd = sub.get("command")
            cmds = cmd if isinstance(cmd, list) else str(cmd or "").split(",")
            if any(safety.is_guarded_command(c) for c in cmds):
                names.append(str(sub.get("name") or "subscription {}".format(i + 1)))
        return names

    # --------------------------------------------------------------- helpers
    def _pause_between(self, seconds):
        """Wait between the end of a draw and the next eraser / power-off.
        Exits early if stop_cycle() is called or skip_current() sets _skip."""
        if seconds <= 0:
            return
        with self._lock:
            self._pausing = True
        self._logger.info("SandTable: pausing %ds after draw", seconds)
        deadline = _now() + seconds
        while _now() < deadline:
            with self._lock:
                if not self._running or self._skip:
                    break
            time.sleep(1)
        with self._lock:
            self._skip = False  # consume skip so the next print starts clean
            self._pausing = False

    def _wait_ready(self, timeout=90, _idle_stable_secs=2.0):
        """Wait until the printer is operational and GRBL's planner is empty.

        OctoPrint reports 'Operational' (is_operational()==True) when GRBL
        sends an <Idle> status response -- but a single <Idle> can be a brief
        transient while the planner drains the last segment. We require the
        printer to hold the Operational state continuously for _idle_stable_secs
        before starting the next file, which in practice means GRBL's motion
        buffer is truly empty and the first G1 command won't time out.

        With boot safety on, first waits for the post-reset escape + homing:
        OctoPrint reports Operational while GRBL is homing, and the reconnect
        below would reset the controller mid-homing.
        """
        if not self._wait_for_safe_position():
            return False
        stuck_after = self._stuck_reconnect_after()
        start = _now()
        deadline = start + max(timeout, stuck_after + 30.0)
        reconnect_at = start + stuck_after
        reconnected = False
        idle_since = None
        if stuck_after > 25:
            self._logger.info(
                "SandTable: GRBL may still be drawing queued moves; waiting up to %ds before treating it as stuck",
                stuck_after,
            )

        while _now() < deadline:
            is_ready = (
                self._printer.is_operational()
                and not self._printer.is_printing()
                and not self._printer.is_paused()
            )
            if is_ready:
                if idle_since is None:
                    idle_since = _now()
                elif _now() - idle_since >= _idle_stable_secs:
                    return True  # GRBL held Idle for _idle_stable_secs → buffer empty
            else:
                idle_since = None  # dropped out of Idle — reset the stability timer

            # If the printer is stuck (e.g. OctoPrint in "Finishing" because
            # GRBL stopped responding at end-of-job), one reconnect resets it.
            if not reconnected and _now() >= reconnect_at:
                reconnected = True
                self._logger.warning(
                    "SandTable: printer not ready after %ds; reconnecting to clear stuck state", stuck_after
                )
                self._invalidate_position("stuck-state reconnect")
                try:
                    self._printer.disconnect()
                    time.sleep(2)
                    self._printer.connect()
                    time.sleep(8)
                except Exception:
                    self._logger.exception("SandTable: reconnect attempt failed")
                # The reconnect reset the controller: wait for its escape + homing
                # (settle + escape + $H is ~90 s), then give readiness a fresh timeout.
                if not self._wait_for_safe_position():
                    return False
                deadline = _now() + timeout
                idle_since = None
            time.sleep(0.5)
        return False

    def _stuck_reconnect_after(self):
        """Seconds of "not ready" before _wait_ready treats GRBL as frozen.

        A fixed 20 s was wrong: after the last line of a file GRBL can keep
        drawing its ~15 queued moves for minutes (OctoPrint shows "Finishing"),
        and the reconnect reset the Arduino mid-sweep (2026-12-03: ~2 min of
        eraser sweeps still queued). Now: 20 s + 1.5x the realistic time the
        queued moves take."""
        with self._tracker_lock:
            queued = self._tracker.queued_motion_seconds(_now())
        return 20.0 + 1.5 * queued

    def _is_our_print(self, payload):
        if not self._current_path:
            return True
        done = (payload or {}).get("path") or (payload or {}).get("file") or ""
        if not done:
            return True
        return os.path.basename(done) == os.path.basename(self._current_path)

    def _list_pool(self, folder):
        try:
            listing = self._file_manager.list_files(path=folder, recursive=True)
        except Exception:
            self._logger.exception("SandTable: could not list folder %r", folder)
            return []
        entries = (listing or {}).get("local", {})
        out = []
        _collect_gcode(entries, out)
        out.sort(key=lambda p: p.lower())
        return out

    def _peek(self, pool, index_key):
        if not pool:
            return None
        index = self._settings.get_int([index_key]) or 0
        return pool[index % len(pool)]

    def _run_bg(self, target, *args):
        def _safe():
            try:
                target(*args)
            except Exception:
                self._logger.exception("SandTable: background task failed")

        t = threading.Thread(target=_safe)
        t.daemon = True
        t.start()

    # -------------------------------------------------------------- simple api
    def get_api_commands(self):
        return {
            "start": [],
            "stop": [],
            "skip": [],
            "test_plug": ["state"],
            "simulate_complete": [],
            "power_off_now": [],
            "safety_run": [],
            "park_now": [],
        }

    def on_api_command(self, command, data):
        import flask

        if command == "start":
            rounds = data.get("rounds") if data else None
            ok, msg = self.start_cycle(rounds_override=rounds)
            return flask.jsonify(ok=ok, message=msg, status=self._status())
        if command == "stop":
            self.stop_cycle()
            return flask.jsonify(ok=True, message="Cycle stopped", status=self._status())
        if command == "skip":
            ok, msg = self.skip_current()
            return flask.jsonify(ok=ok, message=msg, status=self._status())
        if command == "test_plug":
            state = (data.get("state") or "off").lower()
            try:
                plug = make_plug(
                    self._settings.get(["plug_type"]),
                    self._settings.get(["plug_host"]),
                    self._settings.get(["plug_user"]),
                    self._settings.get(["plug_password"]),
                )
                if state == "on":
                    plug.on()
                else:
                    plug.off(0)  # immediate; this is a deliberate manual test
                return flask.jsonify(ok=True, message="Plug switched {}".format(state))
            except PlugError as exc:
                return flask.jsonify(ok=False, message=str(exc))
        if command in ("simulate_complete", "power_off_now"):
            self._run_bg(self._power_off_sequence)
            return flask.jsonify(ok=True, message="Power-off sequence triggered", status=self._status())
        if command == "safety_run":
            # Manual test of the boot-safety sequence; allowed even while the
            # automatic one is disabled, so it can be tried before turning it on.
            if self._running or self._printer.is_printing():
                return flask.jsonify(ok=False, message="Stop the cycle / print first", status=self._status())
            if not self._printer.is_operational():
                return flask.jsonify(ok=False, message="Table not connected", status=self._status())
            if not self._start_safety_sequence("manual", settle=0.0):
                return flask.jsonify(ok=False, message="Boot safety already running", status=self._status())
            return flask.jsonify(ok=True, message="Escape + homing started", status=self._status())
        if command == "park_now":
            if self._running or self._printer.is_printing():
                return flask.jsonify(ok=False, message="Stop the cycle / print first", status=self._status())
            self._run_bg(self.park_for_power_off)
            return flask.jsonify(ok=True, message="Parking (see the Boot safety section)", status=self._status())
        return flask.jsonify(ok=False, message="Unknown command")

    def on_api_get(self, request):
        import flask

        return flask.jsonify(self._status())

    def _status(self):
        eraser_pool = self._list_pool(self._settings.get(["eraser_folder"]))
        draw_pool = self._list_pool(self._settings.get(["draw_folder"]))
        with self._lock:
            running = self._running
            phase = self._phase
            rnd = self._round
            rounds = self._rounds
            current = self._current_path
            err = self._last_error
            pausing = self._pausing
        return {
            "running": running,
            "phase": phase,
            "pausing": pausing,
            "round": rnd,
            "rounds": rounds if running else (self._settings.get_int(["rounds"]) or 1),
            "current_file": current,
            "next_eraser": self._peek(eraser_pool, "eraser_index"),
            "next_draw": self._peek(draw_pool, "draw_index"),
            "eraser_count": len(eraser_pool),
            "draw_count": len(draw_pool),
            "dry_run": self._settings.get_boolean(["dry_run"]),
            "last_error": err,
            "poweroff": self._poweroff_status,
            "poweroff_after_reboot": bool(self._poweroff_after_reboot),
            "plug_types": list(PLUG_TYPES),
            "safety": self._safety_status(),
        }

    def get_status(self):
        """Exposed via __plugin_helpers__ so other plugins (octoprint-googlehome)
        can read cycle phase/running state in-process."""
        return self._status()

    # ------------------------------------------------------------ sw update
    def get_update_information(self):
        return {
            "sandtable": {
                "displayName": "OctoPrint-SandTable",
                "displayVersion": self._plugin_version,
                "type": "github_release",
                "user": "montateoo",
                "repo": "OctoPrint-SandTable",
                "current": self._plugin_version,
                "pip": "https://github.com/montateoo/OctoPrint-SandTable/archive/{target_version}.zip",
            }
        }


class _SafetyIO(object):
    """What safety.run_recovery needs from the plugin (kept tiny so the
    sequence logic itself is unit-tested against a fake)."""

    def __init__(self, plugin, epoch):
        self._p = plugin
        self._epoch = epoch

    def send(self, cmd, timeout):
        status, line = self._p._send_and_wait(cmd, timeout, self._epoch)
        self._p._logger.debug("SandTable: boot safety: %r -> %s %s", cmd, status, line or "")
        m = _SETTING_CMD_RE.match(cmd.strip())
        if m and status == "ok":  # keep the cached $$ in step with what we just wrote
            self._p._grbl_settings[int(m.group(1))] = m.group(2)
        return status, line

    def save_restore(self, restore):
        self._p._save_pending_restore(restore)

    def soft_reset(self):
        self._p._printer.commands("\x18", force=True)
        time.sleep(2.0)

    def grbl_setting(self, num):
        return self._p._grbl_settings.get(num)

    def motion_settled(self):
        with self._p._tracker_lock:
            self._p._tracker.mark_idle()
        self._p._persist_if_changed(pin=True)  # the escape has arrived: pin its (smaller) end box

    def log(self, level, msg):
        getattr(self._p._logger, level, self._p._logger.info)("SandTable: boot safety: %s", msg)


def _collect_gcode(entries, out):
    """Recursively collect machinecode (G-code) file paths from a file-manager tree."""
    for entry in entries.values():
        etype = entry.get("type")
        if etype == "folder":
            _collect_gcode(entry.get("children") or {}, out)
        elif etype == "machinecode":
            path = entry.get("path") or entry.get("name")
            if path:
                out.append(path)


__plugin_name__ = "OctoPrint-SandTable"
__plugin_pythoncompat__ = ">=3.7,<4"


def __plugin_load__():
    global __plugin_implementation__
    __plugin_implementation__ = SandTablePlugin()

    global __plugin_hooks__
    __plugin_hooks__ = {
        "octoprint.plugin.softwareupdate.check_config": __plugin_implementation__.get_update_information,
        # Boot safety. Low order numbers run first: we want GRBL's raw replies
        # (before any other plugin rewrites them) and the last word on what
        # gets sent while the escape + homing owns the machine.
        "octoprint.comm.protocol.gcode.sending": (__plugin_implementation__.on_gcode_sending, 1),
        "octoprint.comm.protocol.gcode.sent": __plugin_implementation__.on_gcode_sent,
        "octoprint.comm.protocol.gcode.received": (__plugin_implementation__.on_gcode_received, 1),
    }

    # Exposed so octoprint-googlehome can read status / trigger skip in-process,
    # the same helpers pattern used between f1sisyphus and nanoled -- see
    # https://docs.octoprint.org/en/main/plugins/helpers.html
    global __plugin_helpers__
    __plugin_helpers__ = dict(
        get_status=__plugin_implementation__.get_status,
        skip_current=__plugin_implementation__.skip_current,
        park_for_power_off=__plugin_implementation__.park_for_power_off,
        wait_until_safe=__plugin_implementation__.wait_until_safe,
        next_eraser=__plugin_implementation__.next_eraser,
        commanded_position=__plugin_implementation__.commanded_position,
    )
