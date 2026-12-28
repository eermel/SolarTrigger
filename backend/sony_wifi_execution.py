"""Sony phase-capture adapter shared by qualification and admitted Trigger.

This implements the existing CaptureIntent/PreparedCapture contract, not a
new scheduler. The runtime alone grants a scoped executable lease.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction
import math
import time

from backend.sony_sdk_client import SonyBridgeError
from backend.camera_timeout_policy import sony_group_watchdog_s
from backend.capture_control import capture_group, capture_interrupted, report_capture_frames
from backend.sony_wifi_profile import (BRACKET_DRIVE, bracket_views, exposure_seconds,
    timing_budget, timing_model, load_candidate, load_reference_check, DIRECTORY)
from plugins.camera.base import CaptureResult
from services.camera_service import PreparedCapture


# Extra SET reservation for autonomous operational runs (dry-run and real). The model
# reference and the offline qualification budgets stay unchanged.
OPERATIONAL_SET_MARGIN_MS = 500

# These failures invalidate a prepared session, not the model reference.
# A later slot may use a freshly verified session, never the old token.
_RECOVERABLE_SESSION_ERRORS = frozenset({
    'CAMERA_NOT_READY', 'SUPERVISOR_BUSY', 'STALE_PREPARATION',
    'BRIDGE_CLOSED', 'BRIDGE_OUTCOME_UNKNOWN', 'SDK_OPERATION_FAILED',
    'NOT_CONNECTED', 'CAPTURE_NOT_CONFIRMED', 'EXPIRED',
    'SONY_WIFI_TIMING_TARGET_MISSED', 'SONY_WIFI_RELEASE_TIMESTAMP_MISSING',
})


@dataclass(frozen=True)
class SonyCaptureGroup:
    shutter: int
    iso: int
    aperture: int
    views_s: tuple
    set_ms: int
    photo_ms: int

    @property
    def count(self):
        return len(self.views_s)


def _choices(properties, name):
    prop = properties.get(name, {})
    if not prop.get('readable') or not prop.get('writable'):
        return ()
    return prop.get('choices', ())


def _iso(value):
    if isinstance(value, bool):
        raise ValueError('Invalid ISO')
    number = int(str(value))
    if number <= 0 or number > 1024000:
        raise ValueError('Invalid ISO')
    return number


def _aperture_code(value, properties):
    if value is None:
        return 0  # operator-owned fixed aperture
    text = str(value).strip().lower().removeprefix('f/').removeprefix('f')
    number = float(text)
    if not math.isfinite(number) or number <= 0:
        raise ValueError('Invalid aperture')
    code = round(number * 100)
    if code not in _choices(properties, 'FNumber'):
        raise ValueError('Requested aperture is not advertised as writable; use a fixed manual aperture explicitly')
    return code


def _shutters(properties):
    result = {}
    for code in _choices(properties, 'ShutterSpeed'):
        try:
            seconds = exposure_seconds(code)
        except ValueError:
            continue
        if seconds <= 30:
            fraction = Fraction(code >> 16, code & 0xffff)
            result[fraction] = min(code, result.get(fraction, code))
    if not result:
        raise ValueError('No writable Sony shutter speeds')
    return result


def _fraction(value):
    v = Fraction(str(value))
    if not 0 < v <= 30:
        raise ValueError('Invalid finite exposure')
    return v


def plan_groups(intent, *, iso, aperture, model, capabilities):
    """Minimize guarded duration without adding, removing or reordering views.

    Regular logical bounds are expanded on the advertised shutter grid.
    Materialized views (including ISO corrections and sequence_group boundaries)
    are authoritative. A native bracket is used only for the exact contiguous
    same-ISO 1-EV exposure set. Other views remain singles.
    """
    codes = _shutters(capabilities)
    advertised_iso = _choices(capabilities, 'IsoSensitivity')
    drive = _choices(capabilities, 'DriveMode')
    if 1 not in drive:
        raise ValueError('Single Shooting not advertised')
    if aperture and aperture not in _choices(capabilities, 'FNumber'):
        raise ValueError('Aperture not advertised')
    if intent.exposure_plan is not None:
        rows = [(_fraction(v['shutter']), _iso(v['iso']), v.get('sequence_group'))
                for v in intent.exposure_plan]
    elif intent.speeds is not None:
        rows = [(_fraction(v), iso, None) for v in intent.speeds]
    else:
        lo, hi = sorted((_fraction(intent.shutter_min), _fraction(intent.shutter_max)))
        if lo not in codes or hi not in codes:
            raise ValueError('Requested shutter bounds not advertised')
        step = float(intent.step_ev if intent.step_ev is not None else 1)
        if not math.isfinite(step) or step <= 0:
            raise ValueError('Invalid EV step')
        span = math.log2(float(hi/lo))
        count = round(span/step)+1
        if count > 500:
            raise ValueError('Too many exposures')
        grid = [s for s in codes if lo <= s <= hi]
        values = []
        for i in range(count):
            wanted = math.log2(float(lo)) + i*step
            value = min(grid, key=lambda x: (abs(math.log2(float(x))-wanted), x))
            if not values or value != values[-1]:
                values.append(value)
        rows = [(v, iso, None) for v in values]
    if not rows or len(rows) > 500:
        raise ValueError('Invalid Sony capture plan size')
    for s, i, _ in rows:
        if s not in codes or i not in advertised_iso:
            raise ValueError('Requested shutter/ISO not advertised')
    # Dynamic programming, with exact bracket views rather than approximated
    # centre alone. Never absorb Atmos/motion policy boundaries into a bracket.
    sizes = [n for n in model['supported_bracket_frames'] if BRACKET_DRIVE[n] in drive]
    costs = [math.inf] * (len(rows)+1)
    choices = [None] * len(rows)
    costs[-1] = 0
    for pos in range(len(rows)-1, -1, -1):
        for n in sorted([1, *sizes], reverse=True):
            group = rows[pos:pos+n]
            if len(group) != n or any(v[1:] != group[0][1:] for v in group):
                continue
            centre = codes[group[n//2][0]]
            try:
                views = bracket_views(centre, n, max_exposure_s=30)
            except ValueError:
                continue
            if views != [float(v[0]) for v in group]:
                continue
            budget = timing_budget(model, (centre, group[0][1], aperture, n))
            cost = budget['prepare_budget_ms'] + budget['photo_budget_ms'] + costs[pos+n]
            if cost < costs[pos]:
                costs[pos] = cost
                choices[pos] = SonyCaptureGroup(centre, group[0][1], aperture, tuple(views),
                    budget['prepare_budget_ms'], budget['photo_budget_ms'])
    groups = []
    pos = 0
    while pos < len(rows):
        group = choices[pos]
        if group is None:
            raise ValueError('Cannot materialize Sony capture plan')
        groups.append(group)
        pos += group.count
    return tuple(groups)


class SonyQualificationExecutor:
    """Same phase interface as a production camera, with explicit qualification.

    One immutable model reference and one supervised SDK session are pinned
    at initialization. No automatic replay, no fallback to USB.
    """
    def __init__(self, supervisor, mac, model, *, directory=DIRECTORY, focus_mode='operator', clock=None, log_fn=print, timed=False, single_group_only=True, operational_dry_run=False):
        self.supervisor, self.mac, self.model = supervisor, mac, model
        self.directory, self.focus_mode, self.clock = directory, focus_mode, clock
        self.log = log_fn
        self.timed = timed
        self.single_group_only = single_group_only
        self.operational_dry_run = operational_dry_run
        self._active = None
        self._prepared = None
        self._prepared_asap = False
        self._prepared_emergency_deadline = None
        self._failed = False
        self._reference = None
        self.production_evidence = None
        self.production_check = None
        self._timing_lines = []

    def timing_evidence(self):
        from backend.sony_wifi_qualification import timing_evidence_from_logs
        return timing_evidence_from_logs(self._timing_lines)

    def _timing_log(self, message):
        # Only the strict timed validation needs to collect a bounded report.
        if self.timed and not self.operational_dry_run:
            self._timing_lines.append(message)
        self.log(message)

    def _invalidate_session(self, exc):
        self._active = self._prepared = None
        if (self.operational_dry_run and isinstance(exc, SonyBridgeError)
                and (exc.code in _RECOVERABLE_SESSION_ERRORS
                     or exc.code.startswith('INITIALIZATION_FAILED_'))):
            # Any initialization stage can fail during a link interruption.
            # A persistent setting mismatch remains non-admitted on every retry.
            self.log(f"SONY_SESSION_RECOVERY_REQUIRED reason={exc.code}; no replay")
        else:
            self._failed = True  # strict qualification / unknown failure

    def initialize(self, aperture=None, iso=None, image_format='RAW', white_balance='Daylight'):
        if self._failed:
            raise SonyBridgeError('QUALIFICATION_ABORTED')
        self._active = self._prepared = None
        if self.production_evidence is not None:
            proof = self.production_check()
            if proof.get('status') != 'PASS' or proof.get('evidence_digest') != self.production_evidence:
                self._failed = True
                raise SonyBridgeError('SONY_WIFI_QUALIFICATION_REQUIRED')
        if image_format != 'RAW' or white_balance != 'Daylight':
            raise ValueError('Sony qualification requires RAW and Daylight')
        profile = load_candidate(self.mac, self.model, self.directory)
        check = load_reference_check(profile, self.mac, self.directory, include_evidence=True)
        if check.get('status') != 'PASS' or not check.get('initialization_settings'):
            raise SonyBridgeError('SONY_WIFI_REFERENCE_VALIDATION_REQUIRED')
        reference = (timing_model(profile), check['initialization_settings'])
        if self._reference is not None and reference != self._reference:
            self._failed = True
            raise SonyBridgeError('REFERENCE_INITIALIZATION_CHANGED')
        # The supervisor owns reconnect and uncertain-capture reconciliation.
        # characterization_plan requires fresh READY, idle, unblocked health
        # and verifies the native session before and after initialization.
        recovering = self._reference is not None
        try:
            if recovering and self.operational_dry_run:
                view = self.supervisor.snapshot()
                if view.get('state') != 'READY' or view.get('information_stale', True):
                    raise SonyBridgeError('CAMERA_NOT_READY')
                plan = self.supervisor.characterization_plan(self.focus_mode, resume=True)
            else:
                plan = self.supervisor.characterization_plan(self.focus_mode)
            if plan.get('initialization_settings') != reference[1]:
                raise SonyBridgeError('REFERENCE_INITIALIZATION_CHANGED')
            self._active = (reference[0], plan['capabilities'], plan['identity'])
            self._iso, self._aperture = 100, 0
            self._apply_settings(aperture, iso or '100')
        except Exception as exc:
            self._invalidate_session(exc)
            raise
        self._reference = reference
        if recovering and self.operational_dry_run:
            self.log("SONY_SESSION_RECOVERED verified settings; next slot only")
        return {'model': self.model, 'qualification': 'PRODUCTION_PASS' if self.production_evidence else 'REFERENCE_PASS',
                'production_ready': self.production_evidence is not None,
                'timed_qualification': self.timed}

    def apply_phase_settings(self, aperture=None, iso=None):
        if self._active is None or self._failed:
            raise SonyBridgeError('SONY_WIFI_INITIALIZATION_REQUIRED')
        if self.operational_dry_run:
            # Cached observation is non-blocking; execution still performs
            # authoritative SDK readback before any physical release.
            view = self.supervisor.snapshot()
            _, _, identity = self._active
            session = view.get('session') or {}
            if (view.get('state') != 'READY' or view.get('information_stale', True)
                    or view.get('mac_address') != self.mac
                    or view.get('connection_epoch') != identity['connection_epoch']
                    or any(session.get(k) != identity[k] for k in ('generation', 'faults', 'captures'))):
                exc = SonyBridgeError('STALE_PREPARATION')
                self._invalidate_session(exc)
                raise exc
        return self._apply_settings(aperture, iso)

    def _apply_settings(self, aperture, iso):
        _, capabilities, _ = self._active
        new_iso = _iso(iso) if iso is not None else getattr(self, '_iso', 100)
        new_aperture = _aperture_code(aperture, capabilities) if aperture is not None else getattr(self, '_aperture', 0)
        if new_iso not in _choices(capabilities, 'IsoSensitivity'):
            raise ValueError('ISO not advertised')
        changed = (new_iso, new_aperture) != (getattr(self, '_iso', None), getattr(self, '_aperture', None))
        self._iso, self._aperture = new_iso, new_aperture
        self._prepared = None
        return changed

    def prepare_capture(self, intent, *, prefer_long=False):
        if self._active is None or self._failed:
            raise SonyBridgeError('SONY_WIFI_INITIALIZATION_REQUIRED')
        # Manual emergency remains wall-clock independent. Automatic
        # post-reboot emergency may carry an explicit truncation deadline,
        # but still has no scheduled PHOTO target (ASAP).
        asap = intent.origin == "emergency_totality"
        bounded_asap = (asap and isinstance(intent.deadline, datetime)
                        and intent.deadline.tzinfo is not None
                        and intent.deadline.utcoffset() is not None
                        and intent.overflow_policy == "truncate")
        if asap and (not self.operational_dry_run or intent.phase != "totality"
                     or (not bounded_asap and
                         (intent.deadline is not None or intent.overflow_policy is not None))):
            raise SonyBridgeError('INVALID_EMERGENCY_INTENT')
        model, capabilities, _ = self._active
        if self.operational_dry_run:
            model = {**model, "set_overhead_ms": model["set_overhead_ms"] + OPERATIONAL_SET_MARGIN_MS}
        groups = plan_groups(intent, iso=self._iso, aperture=self._aperture,
                             model=model, capabilities=capabilities)
        recovery = self.operational_dry_run and intent.phase == "totality"
        long_first = recovery and prefer_long
        if long_first:
            groups = tuple(sorted(groups, key=lambda group: max(group.views_s), reverse=True))
        prepared = PreparedCapture(token=groups, estimated_total_s=sum(
            (g.set_ms+g.photo_ms)/1000 for g in groups),
            exposures_s=[v for g in groups for v in g.views_s],
            planned_count=sum(g.count for g in groups), plugin_name='sony_sdk',
            prepare_lead_s=groups[0].set_ms/1000, target_time=None if asap else intent.target_time,
            watchdog_timeout_s=sum(sony_group_watchdog_s(g.views_s, g.count, g.set_ms/1000) for g in groups) + 5.0,
            totality_recovery=recovery, long_first=long_first)
        if self.timed and self.single_group_only and len(groups) != 1:
            raise SonyBridgeError('TIMED_QUALIFICATION_REQUIRES_ONE_NATIVE_GROUP')
        self._prepared = prepared
        self._prepared_asap = asap
        self._prepared_emergency_deadline = intent.deadline if bounded_asap else None
        return prepared

    def discard_prepared(self, prepared):
        if self._prepared is not prepared:
            return False
        self._prepared = None
        return True

    def _remaining(self, timestamp):
        if timestamp.tzinfo is not None:
            timestamp = timestamp.astimezone(timezone.utc).replace(tzinfo=None)
        if self.clock is not None:
            return self.clock.remaining(timestamp)
        return (timestamp-datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds()

    def trigger_prepared(self, prepared, deadline=None, *, monotonic_deadline=None):
        if self._active is None or self._failed or self._prepared is not prepared:
            raise SonyBridgeError('STALE_PREPARATION')
        self._prepared = None  # consume before every attempt
        asap, self._prepared_asap = self._prepared_asap, False
        emergency_deadline, self._prepared_emergency_deadline = self._prepared_emergency_deadline, None
        bounded_asap = asap and emergency_deadline is not None
        if bounded_asap:
            # Require the exact frozen UTC cutoff and the scheduler's
            # monotonic conversion; never derive it from a stale worker clock.
            if (deadline != emergency_deadline or isinstance(monotonic_deadline, bool)
                    or not isinstance(monotonic_deadline, (float, int))
                    or not math.isfinite(monotonic_deadline)):
                raise SonyBridgeError('INVALID_EMERGENCY_INTENT')
        elif asap and (deadline is not None or monotonic_deadline is not None):
            raise SonyBridgeError('INVALID_EMERGENCY_INTENT')
        timed = self.timed and not asap
        if monotonic_deadline is None and deadline is not None:
            monotonic_deadline = time.monotonic() + self._remaining(deadline)
        target = None
        if prepared.target_time is not None:
            if deadline is not None and monotonic_deadline is not None:
                # The scheduler's existing IPC deadline is already anchored in
                # monotonic time. Derive PHOTO from that same anchor; the
                # persistent camera worker may predate a GPS clock correction.
                def utc_naive(value):
                    return (value.astimezone(timezone.utc).replace(tzinfo=None)
                            if value.tzinfo is not None else value)
                target = monotonic_deadline - (
                    utc_naive(deadline) - utc_naive(prepared.target_time)).total_seconds()
            else:
                target = time.monotonic() + self._remaining(prepared.target_time)
        if timed and target is None:
            self._failed = True
            raise SonyBridgeError('MISSING_TIMING_TARGET')
        model, capabilities, identity = self._active
        frames = 0
        try:
            for index, group in enumerate(prepared.token):
                if capture_interrupted():
                    return CaptureResult(frames, prepared.planned_count, "interrupted")
                # Exact phase boundary: never admit a group that cannot fit.
                with capture_group(watchdog_s=sony_group_watchdog_s(
                        group.views_s, group.count, group.set_ms / 1000),
                        wait_s=max(0.0, target - time.monotonic()) if index == 0 and target is not None else 0.0):
                    outcome = self.supervisor.execute_qualified_group(
                        group, identity, target_monotonic=target if index == 0 else None,
                        deadline_monotonic=monotonic_deadline,
                        **({"timing_tolerance_ms": 500} if timed and index == 0 else {}),
                        **({"asap": True} if asap else {}),
                        **({"bounded_asap": True} if bounded_asap else {}),
                        **({"allow_verified_skip": True} if self.operational_dry_run else {}))
                if outcome is None:
                    return CaptureResult(frames, prepared.planned_count, 'deadline')
                if outcome.get("not_admitted"):
                    # The supervisor discarded the unconsumed token and
                    # verified the unchanged physical session. Never replay
                    # this slot, but the next scheduled slot may proceed.
                    self.log(f"SONY_TIMING_SKIP reason={outcome['not_admitted']} "
                             f"frames={group.count} SET={outcome['prepare_ms']:.1f}/{group.set_ms}ms "
                             "release_attempted=false")
                    return CaptureResult(frames, prepared.planned_count, "timing_skip")
                identity = outcome['identity']
                self._active = (model, capabilities, identity)
                frames += group.count
                report_capture_frames(frames)
                self._timing_log(f"SONY_QUALIFICATION_GROUP frames={group.count} "
                         f"SET={outcome['prepare_ms']:.1f}/{group.set_ms}ms "
                         f"PHOTO={outcome['photo_ms']:.1f}/{group.photo_ms}ms")
                if timed and index == 0:
                    self._timing_log(f"SONY_TIMING frames={group.count} "
                             f"release_error_ms={outcome['release_error_ms']:+.3f} "
                             f"sdk_call_ms={outcome['result']['command_ms']:.3f} "
                             f"first_callback_ms={outcome['result']['first_ms']:.3f}")
                if outcome['over_budget']:
                    # The group has been confirmed and its session reconciled.
                    # Count it once; later groups still face the phase deadline.
                    if not self.operational_dry_run:
                        raise SonyBridgeError('SONY_WIFI_TIMING_BUDGET_EXCEEDED')
                    self.log(f"SONY_PHOTO_BUDGET_OVERRUN frames={group.count} "
                             f"PHOTO={outcome['photo_ms']:.1f}/{group.photo_ms}ms confirmed=true")
            return CaptureResult(frames, prepared.planned_count, 'SDK callbacks and card idle confirmed')
        except Exception as exc:
            self._invalidate_session(exc)
            raise
