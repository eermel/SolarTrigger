from datetime import datetime, timedelta

import pytest

from backend.phase_trigger import (
    PHASE_DIAMOND_C2,
    PHASE_DIAMOND_C3,
    PHASE_PARTIAL_AFTER,
    PHASE_PARTIAL_BEFORE,
    PHASE_TOTALITY,
    PhaseRuntime,
    aligned_partial_slot,
    build_phase_schedule,
)


BASE = datetime(2027, 8, 2, 10, 0, 0)


def _timeline():
    return {
        "C1": BASE,
        "C2": BASE + timedelta(hours=1),
        "TMAX": BASE + timedelta(hours=1, minutes=1),
        "C3": BASE + timedelta(hours=1, minutes=2),
        "C4": BASE + timedelta(hours=2),
    }


def _photo():
    return {
        "sequence_margin_min": 10,
        "phases": {
            "partial": {"interval_s": 60},
            "diamond_ring": {
                "interval_s": 1,
                "duration_s": 30,
                "totality_overlap_s": 5,
            },
            "totality": {"interval_s": 0},
        },
    }


def test_builds_five_symmetric_half_open_windows():
    schedule = build_phase_schedule(_timeline(), _photo())

    assert schedule.tmax == BASE + timedelta(hours=1, minutes=1)
    assert schedule.tstart == BASE - timedelta(minutes=10)
    assert schedule.tend == BASE + timedelta(hours=2, minutes=10)
    assert [window.name for window in schedule.windows] == [
        PHASE_PARTIAL_BEFORE,
        PHASE_DIAMOND_C2,
        PHASE_TOTALITY,
        PHASE_DIAMOND_C3,
        PHASE_PARTIAL_AFTER,
    ]
    assert schedule.windows[0].end == _timeline()["C2"] - timedelta(seconds=30)
    assert schedule.windows[1].end == _timeline()["C2"] + timedelta(seconds=5)
    assert schedule.windows[2].end == _timeline()["C3"] - timedelta(seconds=5)
    assert schedule.windows[3].end == _timeline()["C3"] + timedelta(seconds=30)


def test_new_phase_wins_at_every_exact_boundary():
    schedule = build_phase_schedule(_timeline(), _photo())

    for previous, following in zip(schedule.windows, schedule.windows[1:]):
        assert schedule.phase_at(previous.end) == following
    assert schedule.phase_at(schedule.tend) is None


def test_tmax_is_computed_from_c2_and_c3_not_read_from_file():
    timeline = _timeline()
    timeline["TMAX"] = BASE + timedelta(days=10)

    schedule = build_phase_schedule(timeline, _photo())

    assert schedule.tmax == timeline["C2"] + (timeline["C3"] - timeline["C2"]) / 2


def test_partial_first_slot_is_aligned_to_tmax():
    tmax = BASE + timedelta(minutes=10)

    assert aligned_partial_slot(tmax, 180, BASE) == BASE + timedelta(minutes=1)
    assert aligned_partial_slot(tmax, 180, BASE + timedelta(minutes=1)) == BASE + timedelta(minutes=1)
    assert aligned_partial_slot(tmax, 180, BASE + timedelta(minutes=1, seconds=1)) == BASE + timedelta(minutes=4)


def test_rejects_overlap_below_two_seconds():
    photo = _photo()
    photo["phases"]["diamond_ring"]["totality_overlap_s"] = 1.9

    with pytest.raises(ValueError, match="must be >= 2"):
        build_phase_schedule(_timeline(), photo)


class _Clock:
    def __init__(self, current):
        self.current = current

    def now(self):
        return self.current

    def wait_until(self, target):
        self.current = max(self.current, target)


def test_only_pre_c2_first_photo_is_aligned_to_tmax():
    schedule = build_phase_schedule(_timeline(), _photo())
    partial_after = schedule.windows[4]
    clock = _Clock(partial_after.start)
    captures = []

    def capture(_window, started):
        captures.append(started)
        clock.current += timedelta(seconds=2)

    PhaseRuntime(
        schedule,
        now=clock.now,
        wait_until=clock.wait_until,
        enter_phase=lambda _window: None,
        reconcile_phase=lambda _window: None,
        capture=capture,
        log_error=lambda _message: None,
        stopped=lambda: len(captures) == 2,
    ).run()

    assert captures == [
        partial_after.start,
        partial_after.start + timedelta(seconds=60),
    ]


def test_overrun_starts_next_cycle_immediately_without_skipping():
    schedule = build_phase_schedule(_timeline(), _photo())
    clock = _Clock(schedule.tstart)
    captures = []

    def capture(window, started):
        captures.append((window.name, started))
        clock.current += timedelta(seconds=75)
        if len(captures) == 3:
            clock.current = schedule.windows[0].end

    PhaseRuntime(
        schedule,
        now=clock.now,
        wait_until=clock.wait_until,
        enter_phase=lambda _window: None,
        reconcile_phase=lambda _window: None,
        capture=capture,
        log_error=lambda _message: None,
        stopped=lambda: len(captures) >= 3,
    ).run()

    assert [second - first for first, second in zip(
        [item[1] for item in captures],
        [item[1] for item in captures][1:],
    )] == [timedelta(seconds=75), timedelta(seconds=75)]


def test_restart_enters_current_phase_and_never_replays_past_phases():
    schedule = build_phase_schedule(_timeline(), _photo())
    totality = schedule.windows[2]
    clock = _Clock(totality.start + timedelta(seconds=1))
    entered = []
    captured = []

    PhaseRuntime(
        schedule,
        now=clock.now,
        wait_until=clock.wait_until,
        enter_phase=lambda window: entered.append(window.name),
        reconcile_phase=lambda _window: None,
        capture=lambda window, started: captured.append((window.name, started)),
        log_error=lambda _message: None,
        stopped=lambda: bool(captured),
    ).run()

    assert entered == [PHASE_TOTALITY]
    assert captured == [(PHASE_TOTALITY, totality.start + timedelta(seconds=1))]


def test_settings_failure_skips_current_photo_and_following_capture_continues():
    schedule = build_phase_schedule(_timeline(), _photo())
    diamond = schedule.windows[1]
    clock = _Clock(diamond.start)
    errors = []
    attempts = []
    reconciliations = []

    def enter(_window):
        raise RuntimeError("set failed")

    def capture(_window, _started):
        attempts.append(clock.now())
        clock.current += timedelta(seconds=1)
        if len(attempts) == 1:
            raise RuntimeError("photo failed")

    def reconcile(_window):
        reconciliations.append(clock.now())
        if len(reconciliations) == 1:
            raise RuntimeError("retry set")

    PhaseRuntime(
        schedule,
        now=clock.now,
        wait_until=clock.wait_until,
        enter_phase=enter,
        reconcile_phase=reconcile,
        capture=capture,
        log_error=errors.append,
        stopped=lambda: len(attempts) >= 2,
    ).run()

    # First reconcile fails: that PHOTO is deliberately skipped.
    # The following two successful reconciliations each precede a real
    # capture attempt.
    assert len(reconciliations) == 3

    assert len(attempts) == 2
    assert any("stage=settings" in message for message in errors)
    assert any("stage=photo" in message for message in errors)

def test_continuous_immediate_failure_retries_no_faster_than_one_second():
    schedule = build_phase_schedule(_timeline(), _photo())
    totality = schedule.windows[2]
    clock = _Clock(totality.start)
    attempts = []

    def capture(_window, started):
        attempts.append(started)
        raise RuntimeError("immediate camera failure")

    PhaseRuntime(
        schedule,
        now=clock.now,
        wait_until=clock.wait_until,
        enter_phase=lambda _window: None,
        reconcile_phase=lambda _window: None,
        capture=capture,
        log_error=lambda _message: None,
        stopped=lambda: len(attempts) >= 2,
    ).run()

    assert attempts == [
        totality.start,
        totality.start + timedelta(seconds=1),
    ]


def test_sony_future_targets_reserve_set_and_keep_partial_grid():
    schedule = build_phase_schedule(_timeline(), _photo())
    current = schedule.tstart
    captures = []

    def now():
        return current

    def wait_until(value):
        nonlocal current
        current = max(current, value)

    def capture(window, started, target):
        nonlocal current
        captures.append((started, target))
        current = target + timedelta(seconds=2)
        return True

    PhaseRuntime(schedule, now=now, wait_until=wait_until,
                 enter_phase=lambda _: None, reconcile_phase=lambda _: None,
                 capture=lambda *_: None, capture_with_target=capture,
                 capture_lead_s=lambda *_: 1.1, reserve_future_target=True,
                 log_error=lambda msg: (_ for _ in ()).throw(AssertionError(msg)),
                 stopped=lambda: len(captures) >= 3).run()
    assert len(captures) == 3
    assert all((target - started).total_seconds() >= 1.099 for started, target in captures)
    assert all((b[1] - a[1]).total_seconds() == 60 for a, b in zip(captures, captures[1:]))


@pytest.mark.parametrize("stage", ["settings", "photo"])
def test_sony_continuous_retry_delay_is_not_consumed_by_set_lead(stage):
    schedule = build_phase_schedule(_timeline(), _photo())
    totality = schedule.windows[2]
    clock = _Clock(totality.start)
    attempts = []
    def fail(*_):
        attempts.append(clock.now())
        raise RuntimeError("offline")
    PhaseRuntime(
        schedule, now=clock.now, wait_until=clock.wait_until,
        enter_phase=lambda _: None,
        reconcile_phase=fail if stage == "settings" else lambda _: None,
        capture=fail, log_error=lambda _: None,
        capture_lead_s=lambda *_: 1.6, reserve_future_target=True,
        stopped=lambda: len(attempts) >= 3,
    ).run()
    assert len(attempts) == 3
    assert all((b-a).total_seconds() >= 1 for a,b in zip(attempts, attempts[1:]))


def test_sony_periodic_recovery_skips_expired_target_without_shifting_grid():
    schedule = build_phase_schedule(_timeline(), _photo())
    window = schedule.windows[0]
    clock = _Clock(window.start)
    attempts, captures, logs = [], [], []
    def reconcile(_):
        attempts.append(clock.now())
        if len(attempts) == 1:
            raise RuntimeError("offline")
        if len(attempts) == 2:
            clock.current += timedelta(seconds=4)
    def capture(window, started, target):
        captures.append((started, target))
    PhaseRuntime(
        schedule, now=clock.now, wait_until=clock.wait_until,
        enter_phase=lambda _: None, reconcile_phase=reconcile,
        capture=lambda *_: None, capture_with_target=capture,
        log_error=logs.append, log_timing=logs.append,
        capture_lead_s=lambda *_: 1.6, reserve_future_target=True,
        stopped=lambda: len(captures) >= 2,
    ).run()
    assert len(attempts) == 4
    assert all((target-schedule.tmax).total_seconds() % 60 == 0 for _, target in captures)
    assert all(started < target for started, target in captures)
    assert any("SONY_SLOT_MISSED_DURING_SETTINGS" in line for line in logs)


def test_sony_idle_maintenance_recovers_before_next_periodic_slot():
    schedule = build_phase_schedule(_timeline(), _photo())
    window = schedule.windows[0]
    clock = _Clock(window.start)
    captures, maintenance, errors = [], [], []
    disconnected = False
    restored = False
    def capture(window, started, target):
        nonlocal disconnected
        captures.append(target)
        clock.current = target + timedelta(seconds=2)
        if len(captures) == 1:
            disconnected = True
    def maintain(window):
        nonlocal restored
        maintenance.append(clock.now())
        if disconnected and not restored:
            if clock.now() < captures[0] + timedelta(seconds=20):
                raise RuntimeError("offline")
            clock.current += timedelta(seconds=2)
            restored = True
    def reconcile(window):
        if disconnected and not restored:
            raise RuntimeError("recovery required")
    PhaseRuntime(
        schedule, now=clock.now, wait_until=clock.wait_until,
        enter_phase=lambda _: None, reconcile_phase=reconcile,
        capture=lambda *_: None, capture_with_target=capture,
        log_error=errors.append, log_timing=errors.append,
        maintain_phase=maintain,
        capture_lead_s=lambda *_: 1.6, reserve_future_target=True,
        stopped=lambda: len(captures) >= 2,
    ).run()
    assert restored
    assert captures[1]-captures[0] == timedelta(seconds=60)
    assert sum('SONY_IDLE_RECOVERY_WAIT' in line for line in errors) == 1
    assert all(abs((target-tick).total_seconds()) >= 5
               for target in captures for tick in maintenance if tick < target)


def test_sony_idle_maintenance_overrun_never_replays_past_slot():
    schedule = build_phase_schedule(_timeline(), _photo())
    window = schedule.windows[0]
    clock = _Clock(window.start)
    targets, logs = [], []
    def capture(window, started, target):
        targets.append(target)
        clock.current = target + timedelta(seconds=2)
    def maintain(_):
        if len(targets) == 1 and clock.now() < targets[0] + timedelta(seconds=10):
            clock.current += timedelta(seconds=65)
    PhaseRuntime(
        schedule, now=clock.now, wait_until=clock.wait_until,
        enter_phase=lambda _: None, reconcile_phase=lambda _: None,
        capture=lambda *_: None, capture_with_target=capture,
        log_error=logs.append, log_timing=logs.append,
        maintain_phase=maintain, capture_lead_s=lambda *_: 1.6,
        reserve_future_target=True, stopped=lambda: len(targets) >= 2,
    ).run()
    assert targets[1]-targets[0] == timedelta(seconds=120)
    assert any('SONY_SLOTS_SKIPPED' in line for line in logs)


def test_sony_maintains_idle_tail_before_next_phase():
    schedule = build_phase_schedule(_timeline(), _photo())
    window = schedule.windows[0]
    clock = _Clock(window.end-timedelta(seconds=25))
    maintenance = []
    def maintain(active):
        maintenance.append((active.name, clock.now()))
    PhaseRuntime(
        schedule, now=clock.now, wait_until=clock.wait_until,
        enter_phase=lambda _: None, reconcile_phase=lambda _: None,
        capture=lambda *_: None, log_error=lambda _: None,
        maintain_phase=maintain,
        capture_lead_s=lambda *_: 1.6, reserve_future_target=True,
        stopped=lambda: clock.now() >= window.end,
    ).run()
    assert maintenance
    assert all(name == window.name and tick < window.end-timedelta(seconds=5)
               for name, tick in maintenance)


def test_sony_first_partial_after_is_reserved_without_losing_interval():
    photo = _photo()
    photo["phases"]["partial"]["interval_s"] = 180
    schedule = build_phase_schedule(_timeline(), photo)
    window = schedule.windows[4]
    clock = _Clock(window.start)
    targets, logs = [], []

    def enter(_):
        clock.current += timedelta(seconds=0.25)

    def capture(_window, started, target):
        targets.append((started, target))
        clock.current = target + timedelta(seconds=2)

    PhaseRuntime(
        schedule, now=clock.now, wait_until=clock.wait_until,
        enter_phase=enter, reconcile_phase=lambda _: None,
        capture=lambda *_: None, capture_with_target=capture,
        capture_lead_s=lambda *_: 1.6, reserve_future_target=True,
        stopped=lambda: len(targets) >= 3, log_error=logs.append,
        log_timing=logs.append,
    ).run()
    first = window.start + timedelta(seconds=1.85)
    assert [target for _, target in targets] == [
        first, first + timedelta(seconds=180), first + timedelta(seconds=360)]
    assert all((target-started).total_seconds() >= 1.599 for started, target in targets)
    assert len(logs) == 1 and 'SONY_PARTIAL_AFTER_FIRST_TARGET' in logs[0]


def test_sony_partial_after_skips_expired_target_without_reanchoring():
    schedule = build_phase_schedule(_timeline(), _photo())
    window = schedule.windows[4]
    clock = _Clock(window.start)
    targets, logs, reconciliations = [], [], []

    def reconcile(_):
        reconciliations.append(clock.now())
        if len(reconciliations) == 1:
            clock.current += timedelta(seconds=3)

    def capture(_window, started, target):
        targets.append(target)
        clock.current = target + timedelta(seconds=2)

    PhaseRuntime(
        schedule, now=clock.now, wait_until=clock.wait_until,
        enter_phase=lambda _: None, reconcile_phase=reconcile,
        capture=lambda *_: None, capture_with_target=capture,
        capture_lead_s=lambda *_: 1.6, reserve_future_target=True,
        stopped=lambda: len(targets) >= 2, log_error=logs.append,
        log_timing=logs.append,
    ).run()
    first = window.start + timedelta(seconds=1.6)
    assert targets == [first + timedelta(seconds=60), first + timedelta(seconds=120)]
    assert any('SONY_SLOT_MISSED_DURING_SETTINGS' in line for line in logs)


def test_sony_partial_after_never_releases_past_end():
    schedule = build_phase_schedule(_timeline(), _photo())
    clock = _Clock(schedule.tend - timedelta(seconds=1))
    captured = []
    PhaseRuntime(
        schedule, now=clock.now, wait_until=clock.wait_until,
        enter_phase=lambda _: None, reconcile_phase=lambda _: None,
        capture=lambda *_: captured.append(True),
        capture_lead_s=lambda *_: 1.6, reserve_future_target=True,
        log_error=lambda _: None,
    ).run()
    assert not captured
    assert clock.now() == schedule.tend
