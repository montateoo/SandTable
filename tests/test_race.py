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
