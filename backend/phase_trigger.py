"""Real-time phase model for eclipse capture.

The runtime deliberately schedules phases and capture cycles, never individual
camera SET operations.  A camera/plugin owns one complete capture cycle and a
phase transition is observed as soon as that indivisible operation returns.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil, isfinite
from typing import Any, Callable, Mapping


PHASE_PARTIAL_BEFORE = "partial_before"
PHASE_DIAMOND_C2 = "diamond_ring_c2"
PHASE_TOTALITY = "totality"
PHASE_DIAMOND_C3 = "diamond_ring_c3"
PHASE_PARTIAL_AFTER = "partial_after"


@dataclass(frozen=True)
class PhaseWindow:
    name: str
    photo_phase: str
    start: datetime
    end: datetime
    interval_s: float

    def contains(self, instant: datetime) -> bool:
        return self.start <= instant < self.end


@dataclass(frozen=True)
class PhaseSchedule:
    tstart: datetime
    tend: datetime
    tmax: datetime
    windows: tuple[PhaseWindow, ...]

    def phase_at(self, instant: datetime) -> PhaseWindow | None:
        for window in self.windows:
            if window.contains(instant):
                return window
        return None


def _number(value: Any, label: str, *, minimum: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    result = float(value)
    if not isfinite(result):
        raise ValueError(f"{label} must be finite")
    if result < minimum:
        raise ValueError(f"{label} must be >= {minimum:g}")
    return result


def build_phase_schedule(
    timeline: Mapping[str, datetime],
    photo_setup: Mapping[str, Any],
    *,
    honor_timeline_bounds: bool = False,
) -> PhaseSchedule:
    """Build the five half-open phase windows from the three input files."""

    phases = photo_setup.get("phases")
    if not isinstance(phases, Mapping):
        raise ValueError("photo_setup.phases must be an object")
    partial = phases.get("partial")
    diamond = phases.get("diamond_ring")
    if not isinstance(partial, Mapping) or not isinstance(diamond, Mapping):
        raise ValueError("partial and diamond_ring phases are required")

    try:
        c1 = timeline["C1"]
        c4 = timeline["C4"]
    except KeyError as exc:
        raise ValueError(f"missing eclipse contact: {exc.args[0]}") from exc

    margin_min = _number(
        photo_setup.get("sequence_margin_min", 60),
        "sequence_margin_min",
    )
    derived_tstart = c1 - timedelta(minutes=margin_min)
    derived_tend = c4 + timedelta(minutes=margin_min)
    if honor_timeline_bounds:
        tstart = timeline.get("TSTART", derived_tstart)
        tend = timeline.get("TEND", derived_tend)
    else:
        tstart = derived_tstart
        tend = derived_tend
    partial_interval_s = _number(
        partial.get("interval_s"),
        "phases.partial.interval_s",
        minimum=0.001,
    )

    c2 = timeline.get("C2")
    c3 = timeline.get("C3")
    if c2 is None and c3 is None:
        tmax = timeline.get("TMAX", c1 + (c4 - c1) / 2)
        return PhaseSchedule(
            tstart=tstart,
            tend=tend,
            tmax=tmax,
            windows=(PhaseWindow(
                PHASE_PARTIAL_BEFORE,
                "partial",
                tstart,
                tend,
                partial_interval_s,
            ),),
        )
    if c2 is None or c3 is None:
        raise ValueError("C2 and C3 must both be present or absent")

    diamond_duration_s = _number(
        diamond.get("duration_s"),
        "phases.diamond_ring.duration_s",
    )
    overlap_s = _number(
        diamond.get("totality_overlap_s", 5),
        "phases.diamond_ring.totality_overlap_s",
        minimum=2,
    )
    diamond_interval_s = _number(
        diamond.get("interval_s", 0),
        "phases.diamond_ring.interval_s",
    )

    if not c1 < c2 < c3 < c4:
        raise ValueError("contacts must satisfy C1 < C2 < C3 < C4")

    tmax = c2 + (c3 - c2) / 2
    d = timedelta(seconds=diamond_duration_s)
    x = timedelta(seconds=overlap_s)

    boundaries = (
        tstart,
        c2 - d,
        c2 + x,
        c3 - x,
        c3 + d,
        tend,
    )
    if any(left >= right for left, right in zip(boundaries, boundaries[1:])):
        raise ValueError("phase windows overlap or have no positive duration")

    windows = (
        PhaseWindow(
            PHASE_PARTIAL_BEFORE,
            "partial",
            boundaries[0],
            boundaries[1],
            partial_interval_s,
        ),
        PhaseWindow(
            PHASE_DIAMOND_C2,
            "diamond_ring",
            boundaries[1],
            boundaries[2],
            diamond_interval_s,
        ),
        PhaseWindow(
            PHASE_TOTALITY,
            "totality",
            boundaries[2],
            boundaries[3],
            0.0,
        ),
        PhaseWindow(
            PHASE_DIAMOND_C3,
            "diamond_ring",
            boundaries[3],
            boundaries[4],
            diamond_interval_s,
        ),
        PhaseWindow(
            PHASE_PARTIAL_AFTER,
            "partial",
            boundaries[4],
            boundaries[5],
            partial_interval_s,
        ),
    )
    return PhaseSchedule(tstart=tstart, tend=tend, tmax=tmax, windows=windows)


def aligned_partial_slot(
    tmax: datetime,
    interval_s: float,
    not_before: datetime,
) -> datetime:
    """First ``TMAX + n*interval`` slot at or after ``not_before``."""

    interval_s = _number(interval_s, "partial interval", minimum=0.001)
    offset_s = (not_before - tmax).total_seconds()
    steps = ceil(offset_s / interval_s)
    return tmax + timedelta(seconds=steps * interval_s)


class PhaseRuntime:
    """Run capture cycles from the current time until TEND.

    ``capture`` performs one complete plugin-owned exposure sequence. Returning
    ``False`` ends capture attempts for that phase; raised failures are logged
    before the following cycle continues. Only the first capture after TSTART
    is aligned to TMAX. Later cycles, including the first post-C3 partial
    capture, use their actual start time plus the configured interval, so an
    overrun never causes a capture to be skipped.
    """

    def __init__(
        self,
        schedule: PhaseSchedule,
        *,
        now: Callable[[], datetime],
        wait_until: Callable[[datetime], None],
        enter_phase: Callable[[PhaseWindow], None],
        reconcile_phase: Callable[[PhaseWindow], None],
        capture: Callable[[PhaseWindow, datetime], bool | None],
        log_error: Callable[[str], None],
        stopped: Callable[[], bool] = lambda: False,
        override_phase: Callable[[datetime], PhaseWindow | None] = lambda _now: None,
        capture_lead_s: Callable[[PhaseWindow, datetime], float] | None = None,
        capture_with_target: Callable[
            [PhaseWindow, datetime, datetime], bool | None
        ] | None = None,
        next_capture_log: Callable[[PhaseWindow, datetime], None] | None = None,
        reserve_future_target: bool = False,
        log_timing: Callable[[str], None] = lambda _message: None,
        maintain_phase: Callable[[PhaseWindow], None] | None = None,
    ) -> None:
        self.schedule = schedule
        self.now = now
        self.wait_until = wait_until
        self.enter_phase = enter_phase
        self.reconcile_phase = reconcile_phase
        self.capture = capture
        self.capture_with_target = capture_with_target
        self.log_error = log_error
        self.stopped = stopped
        self.override_phase = override_phase
        self.capture_lead_s = capture_lead_s or (lambda _window, _target: 0.0)
        self.next_capture_log = next_capture_log
        self.reserve_future_target = reserve_future_target
        self.log_timing = log_timing
        self.maintain_phase = maintain_phase

    def run(self) -> None:
        active: PhaseWindow | None = None
        next_capture: datetime | None = None
        announced_next_capture: datetime | None = None
        reserved_target = None
        first_partial_after_target = False
        retry_not_before = None
        maintenance_due = None
        maintenance_error = None

        def wait_with_maintenance(window, wake):
            nonlocal maintenance_due, maintenance_error, reserved_target
            # Poll only during spare time in the active phase, never while
            # a prepared token or PHOTO owns the camera. Include the idle
            # tail after the last periodic slot, before the next phase.
            current = self.now()
            if self.maintain_phase is not None:
                cutoff = wake - timedelta(seconds=5)
                if current < cutoff:
                    if maintenance_due is None or current >= maintenance_due:
                        try:
                            self.maintain_phase(window)
                            maintenance_error = None
                        except Exception as exc:
                            reason = f"{type(exc).__name__}: {exc}"
                            if maintenance_error != reason:
                                self.log_timing(f"SONY_IDLE_RECOVERY_WAIT phase={window.name} reason={reason}")
                            maintenance_error = reason
                        current = self.now()
                        maintenance_due = current + timedelta(seconds=2)
                        if current >= wake:
                            reserved_target = None
                        # Re-evaluate stop, phase boundary and target
                        # after each maintenance RPC, even if it overran.
                        return
                    wake = min(wake, maintenance_due)
            self.wait_until(wake)

        while not self.stopped():
            current = self.now()
            override = self.override_phase(current)
            if override is None and current >= self.schedule.tend:
                return
            window = override or self.schedule.phase_at(current)
            if window is None:
                self.wait_until(self.schedule.tstart)
                continue

            if active != window:
                active = window
                next_capture = self._first_capture(window, current)
                first_partial_after_target = window.name == PHASE_PARTIAL_AFTER
                announced_next_capture = None
                reserved_target = None
                retry_not_before = None
                maintenance_due = None
                maintenance_error = None
                try:
                    self.enter_phase(window)
                except Exception as exc:  # settings failure must not stop photos
                    if self.reserve_future_target:
                        retry_not_before = self.now() + timedelta(seconds=1)
                    self.log_error(
                        f"phase={window.name} stage=settings "
                        f"error={type(exc).__name__}: {exc}"
                    )

            if self.stopped():
                return
            assert next_capture is not None
            # A retry delay is an admission constraint, not a PHOTO target:
            # subtracting SET lead from it would otherwise erase the delay.
            if retry_not_before is not None:
                current = self.now()
                if current < retry_not_before:
                    self.wait_until(min(retry_not_before, window.end))
                    continue
                retry_not_before = None
            if self.reserve_future_target and reserved_target != next_capture:
                # The physical release is scheduled in the future, after SET.
                # Preserve the periodic grid, skipping unavailable slots rather
                # than deliberately firing late. Continuous phases have no grid.
                current = self.now()
                lead = max(0.0, float(self.capture_lead_s(window, next_capture)))
                earliest = current + timedelta(seconds=lead)
                if first_partial_after_target:
                    # Post-C3 partial has no TMAX-aligned first slot. Establish
                    # its grid only once SET can actually be admitted, rather
                    # than losing an entire interval at the phase boundary.
                    next_capture = max(next_capture, earliest)
                    first_partial_after_target = False
                    self.log_timing(f"SONY_PARTIAL_AFTER_FIRST_TARGET target={next_capture.isoformat()}")
                elif next_capture < earliest:
                    if window.interval_s > 0:
                        missed = ceil((earliest - next_capture).total_seconds() / window.interval_s)
                        next_capture += timedelta(seconds=missed * window.interval_s)
                        self.log_timing(f"SONY_SLOTS_SKIPPED phase={window.name} count={missed} next_target={next_capture.isoformat()}")
                    else:
                        next_capture = earliest
                reserved_target = next_capture
            if next_capture >= window.end:
                wait_with_maintenance(window, window.end)
                continue
            try:
                lead_s = float(self.capture_lead_s(window, next_capture))
            except (TypeError, ValueError):
                lead_s = 0.0
            if not isfinite(lead_s) or lead_s < 0:
                lead_s = 0.0

            # Never prepare a future phase while the previous phase still owns
            # the camera. Inside an active phase, start the SET preamble early.
            prepare_at = max(
                window.start,
                next_capture - timedelta(seconds=lead_s),
            )

            if current < prepare_at:
                if (
                    window.photo_phase == "partial"
                    and self.next_capture_log is not None
                    and announced_next_capture != next_capture
                ):
                    self.next_capture_log(window, next_capture)
                    announced_next_capture = next_capture
                wait_with_maintenance(window, min(prepare_at, window.end))
                continue

            # Re-evaluate the phase immediately before every capture.
            current = self.now()
            if not window.contains(current):
                continue
            # Preserve the historical meaning of `started`: the actual
            # runtime instant at which this capture cycle is admitted.
            # `next_capture` remains the distinct desired PHOTO target.
            started = current
            settings_ok = True
            try:
                self.reconcile_phase(window)
            except Exception as exc:
                # A failed required SET leaves the physical camera state
                # unknown.  Do not take a normal eclipse photo with potentially
                # stale ISO/aperture values.  Skip this slot and retry settings
                # on the next cycle.  Emergency Totality has a separate
                # best-effort path and is intentionally unaffected.
                settings_ok = False
                self.log_error(
                    f"phase={window.name} stage=settings "
                    f"error={type(exc).__name__}: {exc}"
                )
            # STOP may arrive while SET is in progress. Do not admit a fresh
            # PHOTO after it returns; only an already admitted PHOTO is atomic.
            if self.stopped():
                return
            # An emergency override may arrive while phase settings are being
            # reconciled. Re-check it immediately before admitting a new PHOTO
            # group. A group already in progress remains atomic, but once the
            # override is visible no further normal capture may start.
            current = self.now()
            override = self.override_phase(current)
            if override is not None and override != window:
                continue
            if override is None and not window.contains(current):
                continue
            started = current

            if not settings_ok:
                announced_next_capture = None
                if self.reserve_future_target or window.interval_s <= 0:
                    retry_not_before = current + timedelta(seconds=1)
                if window.interval_s > 0:
                    anchor = next_capture if self.reserve_future_target else started
                    next_capture = anchor + timedelta(seconds=window.interval_s)
                else:
                    next_capture = retry_not_before
                reserved_target = None
                continue

            # Recovery/initialization can consume the whole reserved SET lead.
            # Do not fire a late slot or re-anchor the periodic grid.
            if self.reserve_future_target and lead_s > 0 and current >= next_capture:
                self.log_timing(f"SONY_SLOT_MISSED_DURING_SETTINGS phase={window.name} target={next_capture.isoformat()}")
                next_capture = (next_capture + timedelta(seconds=window.interval_s)
                                if window.interval_s > 0 else current)
                reserved_target = None
                continue

            captured = None
            target_capture = next_capture
            try:
                if self.capture_with_target is not None:
                    captured = self.capture_with_target(
                        window,
                        started,
                        target_capture,
                    )
                else:
                    captured = self.capture(window, started)
            except Exception as exc:
                if self.reserve_future_target:
                    retry_not_before = self.now() + timedelta(seconds=1)
                self.log_error(
                    f"phase={window.name} stage=photo "
                    f"error={type(exc).__name__}: {exc}"
                )

            announced_next_capture = None
            if captured is False:
                next_capture = window.end
            elif window.interval_s > 0:
                # Normal case: cadence remains anchored to the requested PHOTO
                # target even though preparation began early.
                #
                # Sony always preserves its grid, even after an overrun.
                # Other cameras retain the historical admission-time fallback.
                cadence_anchor = (target_capture if self.reserve_future_target else max(
                    target_capture,
                    started,
                ))
                next_capture = cadence_anchor + timedelta(
                    seconds=window.interval_s
                )
            else:
                # Continuous means no deliberate delay after a real capture:
                # when camera work already consumed >= 1 s, self.now() wins.
                # An immediate failure/empty result, however, must not create
                # a millisecond retry storm against the camera IPC service.
                next_capture = max(
                    self.now(),
                    started + timedelta(seconds=1),
                )

    def _first_capture(
        self,
        window: PhaseWindow,
        current: datetime,
    ) -> datetime:
        if window.name != PHASE_PARTIAL_BEFORE:
            return current
        return aligned_partial_slot(
            self.schedule.tmax,
            window.interval_s,
            max(current, window.start),
        )


__all__ = [
    "PHASE_DIAMOND_C2",
    "PHASE_DIAMOND_C3",
    "PHASE_PARTIAL_AFTER",
    "PHASE_PARTIAL_BEFORE",
    "PHASE_TOTALITY",
    "PhaseRuntime",
    "PhaseSchedule",
    "PhaseWindow",
    "aligned_partial_slot",
    "build_phase_schedule",
]
