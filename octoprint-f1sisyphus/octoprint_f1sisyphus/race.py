# coding=utf-8
"""Pure race-day lifecycle state machine for OctoPrint-F1Sisyphus.

Kept free of any OctoPrint/requests imports so it can be unit-tested on its
own. The OctoPrint glue in __init__.py drives these helpers and performs the
actual circuit drawing / OpenF1 polling / Shelly rescheduling / power-off.

The lifecycle is: DRAW_CIRCUIT -> WAIT_FOR_LIVE -> TRACKING -> COMPLETE.
DRAW_CIRCUIT may first hand over to ERASE (wipe the table with SandTable's
next eraser) and get it back when the eraser is done.

Unlike octoprint_sandtable's cycle.py (one linear advance() driven entirely by
PrintDone events), this lifecycle has three distinct triggers coming from
three different places in __init__.py: a PrintDone event, a "session is now
live" poll result, and a "race has ended / gone quiet" poll result. Three
separate transition functions keep each call site unambiguous instead of
overloading one generic advance(event, phase).
"""

import datetime

PHASE_IDLE = "idle"
PHASE_DRAW_CIRCUIT = "draw_circuit"
PHASE_ERASE = "erase"
PHASE_WAIT_FOR_LIVE = "wait_for_live"
PHASE_TRACKING = "tracking"
PHASE_COMPLETE = "complete"

ACTION_DRAW_CIRCUIT = "draw_circuit"
ACTION_WAIT_FOR_LIVE = "wait_for_live"
ACTION_START_TRACKING = "start_tracking"
ACTION_POWER_OFF = "power_off"

# Starting state of a fresh race cycle: draw the known circuit outline.
START = (ACTION_DRAW_CIRCUIT, PHASE_DRAW_CIRCUIT)


def enter_erase(phase):
    """Wipe the table before the circuit is printed. Only from DRAW_CIRCUIT
    (before its print starts); raises ValueError otherwise."""
    if phase != PHASE_DRAW_CIRCUIT:
        raise ValueError("enter_erase called from phase {!r}".format(phase))
    return PHASE_ERASE


def advance_on_erase_done(phase):
    """The eraser finished (or was stopped) -> print the circuit outline.
    Raises ValueError if called from any phase other than ERASE."""
    if phase != PHASE_ERASE:
        raise ValueError("advance_on_erase_done called from phase {!r}".format(phase))
    return (ACTION_DRAW_CIRCUIT, PHASE_DRAW_CIRCUIT)


def eraser_allowed(now_utc, race_start_utc, min_minutes):
    """Is there time to wipe the table before the race? The erasers take
    20-30 min; with less than min_minutes left the circuit goes first. An
    unknown start time doesn't stop it (the cut-off can't apply either)."""
    if race_start_utc is None:
        return True
    return race_start_utc - now_utc >= datetime.timedelta(minutes=min_minutes)


def eraser_cutoff(race_start_utc, cutoff_minutes):
    """When an eraser still running is stopped, so the circuit is drawn
    before the start: cutoff_minutes before it, or None if it's unknown."""
    if race_start_utc is None:
        return None
    return race_start_utc - datetime.timedelta(minutes=cutoff_minutes)


def advance_on_draw_done(phase):
    """The circuit-outline print finished -> start waiting for the session to
    go live. Raises ValueError if called from any phase other than DRAW_CIRCUIT."""
    if phase != PHASE_DRAW_CIRCUIT:
        raise ValueError("advance_on_draw_done called from phase {!r}".format(phase))
    return (ACTION_WAIT_FOR_LIVE, PHASE_WAIT_FOR_LIVE)


def advance_on_live_detected(phase):
    """The WAIT_FOR_LIVE poll found a live session -> start tracking.
    Raises ValueError if called from any phase other than WAIT_FOR_LIVE."""
    if phase != PHASE_WAIT_FOR_LIVE:
        raise ValueError("advance_on_live_detected called from phase {!r}".format(phase))
    return (ACTION_START_TRACKING, PHASE_TRACKING)


def advance_on_race_ended(phase):
    """The TRACKING poll detected the race ended (no-data timeout or safety
    cap) -> power off. Raises ValueError if called from any phase other than
    TRACKING."""
    if phase != PHASE_TRACKING:
        raise ValueError("advance_on_race_ended called from phase {!r}".format(phase))
    return (ACTION_POWER_OFF, PHASE_COMPLETE)


def advance_on_wait_timeout(phase):
    """WAIT_FOR_LIVE never saw the session go live before its deadline (feed
    down, F1TV token expired, race cancelled) -> give up and power off, so the
    table is not left on forever and the next race still gets scheduled.
    Raises ValueError if called from any phase other than WAIT_FOR_LIVE."""
    if phase != PHASE_WAIT_FOR_LIVE:
        raise ValueError("advance_on_wait_timeout called from phase {!r}".format(phase))
    return (ACTION_POWER_OFF, PHASE_COMPLETE)


def wait_for_live_deadline(race_start_utc, entered_utc, grace_minutes, fallback_minutes):
    """When WAIT_FOR_LIVE gives up: grace_minutes after the scheduled race
    start when it is known, else fallback_minutes after entering the phase.
    Never earlier than entered_utc + 30 min, so a late wake still gets a
    chance to see the session go live."""
    floor = entered_utc + datetime.timedelta(minutes=30)
    if race_start_utc is not None:
        return max(race_start_utc + datetime.timedelta(minutes=grace_minutes), floor)
    return max(entered_utc + datetime.timedelta(minutes=fallback_minutes), floor)


def compute_wake_time(next_race_start_utc, lead_minutes):
    """next_race_start_utc - lead_minutes. Pure UTC-in/UTC-out datetime
    arithmetic; converting to the Shelly device's local tz for the cron
    timespec happens in shelly.py, not here."""
    return next_race_start_utc - datetime.timedelta(minutes=lead_minutes)
