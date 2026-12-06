import datetime

import pytest

import race


def test_start_is_draw_circuit():
    assert race.START == (race.ACTION_DRAW_CIRCUIT, race.PHASE_DRAW_CIRCUIT)


def test_advance_on_draw_done_happy_path():
    assert race.advance_on_draw_done(race.PHASE_DRAW_CIRCUIT) == (
        race.ACTION_WAIT_FOR_LIVE,
        race.PHASE_WAIT_FOR_LIVE,
    )


def test_advance_on_draw_done_wrong_phase_raises():
    with pytest.raises(ValueError):
        race.advance_on_draw_done(race.PHASE_TRACKING)


def test_advance_on_live_detected_happy_path():
    assert race.advance_on_live_detected(race.PHASE_WAIT_FOR_LIVE) == (
        race.ACTION_START_TRACKING,
        race.PHASE_TRACKING,
    )


def test_advance_on_live_detected_wrong_phase_raises():
    with pytest.raises(ValueError):
        race.advance_on_live_detected(race.PHASE_IDLE)


def test_advance_on_race_ended_happy_path():
    assert race.advance_on_race_ended(race.PHASE_TRACKING) == (
        race.ACTION_POWER_OFF,
        race.PHASE_COMPLETE,
    )


def test_advance_on_race_ended_wrong_phase_raises():
    with pytest.raises(ValueError):
        race.advance_on_race_ended(race.PHASE_WAIT_FOR_LIVE)


def test_full_sequence_idle_through_complete():
    action, phase = race.START
    sequence = [(action, phase)]

    action, phase = race.advance_on_draw_done(phase)
    sequence.append((action, phase))

    action, phase = race.advance_on_live_detected(phase)
    sequence.append((action, phase))

    action, phase = race.advance_on_race_ended(phase)
    sequence.append((action, phase))

    assert sequence == [
        (race.ACTION_DRAW_CIRCUIT, race.PHASE_DRAW_CIRCUIT),
        (race.ACTION_WAIT_FOR_LIVE, race.PHASE_WAIT_FOR_LIVE),
        (race.ACTION_START_TRACKING, race.PHASE_TRACKING),
        (race.ACTION_POWER_OFF, race.PHASE_COMPLETE),
    ]


def test_compute_wake_time_subtracts_lead_minutes():
    race_start = datetime.datetime(2026, 6, 28, 13, 0, tzinfo=datetime.timezone.utc)
    wake = race.compute_wake_time(race_start, 60)
    assert wake == datetime.datetime(2026, 6, 28, 12, 0, tzinfo=datetime.timezone.utc)


def test_compute_wake_time_zero_lead_returns_start():
    race_start = datetime.datetime(2026, 6, 28, 13, 0, tzinfo=datetime.timezone.utc)
    assert race.compute_wake_time(race_start, 0) == race_start


# --- WAIT_FOR_LIVE give-up (added 2026-12-05) --------------------------------
def test_advance_on_wait_timeout_happy_path():
    assert race.advance_on_wait_timeout(race.PHASE_WAIT_FOR_LIVE) == (
        race.ACTION_POWER_OFF,
        race.PHASE_COMPLETE,
    )


def test_advance_on_wait_timeout_wrong_phase_raises():
    with pytest.raises(ValueError):
        race.advance_on_wait_timeout(race.PHASE_TRACKING)


UTC = datetime.timezone.utc


def test_wait_deadline_is_grace_after_race_start():
    start = datetime.datetime(2026, 12, 6, 13, 0, tzinfo=UTC)
    entered = datetime.datetime(2026, 12, 6, 12, 10, tzinfo=UTC)
    assert race.wait_for_live_deadline(start, entered, 150, 240) == start + datetime.timedelta(minutes=150)


def test_wait_deadline_falls_back_when_start_unknown():
    entered = datetime.datetime(2026, 12, 6, 12, 10, tzinfo=UTC)
    assert race.wait_for_live_deadline(None, entered, 150, 240) == entered + datetime.timedelta(minutes=240)


def test_wait_deadline_never_shorter_than_half_an_hour_after_entering():
    start = datetime.datetime(2026, 12, 6, 13, 0, tzinfo=UTC)
    late = datetime.datetime(2026, 12, 6, 15, 25, tzinfo=UTC)  # woke very late
    assert race.wait_for_live_deadline(start, late, 150, 240) == late + datetime.timedelta(minutes=30)


# ---- eraser before the circuit (race day, added 2026-12-06)
START = datetime.datetime(2026, 12, 6, 13, 0, tzinfo=datetime.timezone.utc)


def test_erase_round_trip_from_draw_circuit():
    assert race.enter_erase(race.PHASE_DRAW_CIRCUIT) == race.PHASE_ERASE
    assert race.advance_on_erase_done(race.PHASE_ERASE) == (race.ACTION_DRAW_CIRCUIT, race.PHASE_DRAW_CIRCUIT)


@pytest.mark.parametrize("phase", [race.PHASE_IDLE, race.PHASE_ERASE, race.PHASE_WAIT_FOR_LIVE, race.PHASE_TRACKING])
def test_enter_erase_only_from_draw_circuit(phase):
    with pytest.raises(ValueError):
        race.enter_erase(phase)


def test_advance_on_erase_done_wrong_phase_raises():
    with pytest.raises(ValueError):
        race.advance_on_erase_done(race.PHASE_DRAW_CIRCUIT)


@pytest.mark.parametrize("minutes_left, allowed", [(58, True), (35, True), (34, False), (5, False), (-10, False)])
def test_eraser_allowed_needs_time_before_the_start(minutes_left, allowed):
    now = START - datetime.timedelta(minutes=minutes_left)
    assert race.eraser_allowed(now, START, 35) is allowed


def test_eraser_allowed_when_the_start_is_unknown():
    assert race.eraser_allowed(START, None, 35) is True


def test_eraser_cutoff():
    assert race.eraser_cutoff(START, 10) == START - datetime.timedelta(minutes=10)
    assert race.eraser_cutoff(None, 10) is None
