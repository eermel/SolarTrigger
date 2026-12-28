"""Sony phase adapter planning and one-shot qualification admission."""
from datetime import datetime, timedelta
from types import SimpleNamespace
import pytest

from backend.sony_sdk_client import SonyBridgeError
from backend.sony_wifi_execution import plan_groups, SonyQualificationExecutor
from backend.sony_wifi_profile import BRACKET_DRIVE, shutter_code
from services.camera_service import CaptureIntent


def capabilities():
    speeds = ['1/4000', '1/2000', '1/1000', '1/500', '1/250', '1/125',
              '1/60', '1/30', '1/15', '1/8', '1/4', '1/2', '1', '2', '4', '8']
    def choices(values):
        return {'readable': True, 'writable': True, 'choices': values}
    return {'ShutterSpeed': choices([shutter_code(s) for s in speeds]),
            'IsoSensitivity': choices([100, 200]),
            'DriveMode': choices([1, *BRACKET_DRIVE.values()]),
            'FNumber': choices([400, 800])}


MODEL = {'supported_bracket_frames': [3, 5, 7, 9], 'set_overhead_ms': 1000,
         'single_eclipse_overhead_ms': 2000, 'single_overhead_ms': 3000,
         'bracket_overhead_ms': 2000, 'bracket_inter_image_ms': 250}


def intent(speeds=None, exposure_plan=None):
    now = datetime.now()
    return CaptureIntent(None, None, None, speeds, 'totality', now,
                         now+timedelta(seconds=40), 'truncate', exposure_plan=exposure_plan)


def plan(request):
    return plan_groups(request, iso=100, aperture=0, model=MODEL, capabilities=capabilities())


def test_native_exact_brackets_and_budget_for_long_totality():
    assert [g.count for g in plan(intent(['1/1000', '1/500', '1/250']))] == [3]
    groups = plan(intent(['1/30', '1/15', '1/8', '1/4', '1/2', '1', '2', '4', '8']))
    assert [g.count for g in groups] == [9]
    assert groups[0].photo_ms >= 1000*sum(groups[0].views_s)
    assert groups[0].set_ms == 1000


def test_materialized_iso_and_group_boundaries_are_authoritative():
    rows = [dict(shutter=s, iso=i, sequence_group=g) for s, i, g in
            [('1/1000', 100, 'a'), ('1/500', 200, 'a'), ('1/250', 200, 'b')]]
    groups = plan(intent(exposure_plan=rows))
    assert [(g.count, g.iso) for g in groups] == [(1, 100), (1, 200), (1, 200)]
    with pytest.raises(ValueError, match='not advertised'):
        plan(intent(['1/8000']))
    assert [g.count for g in plan(intent(['1/250', '1/500', '1/1000']))] == [1, 1, 1]


def test_deadline_and_failure_consume_token_without_replay():
    calls = []
    def execute(group, identity, **kw):
        calls.append(group)
        return None
    executor = SonyQualificationExecutor(SimpleNamespace(execute_qualified_group=execute), 'mac', 'test')
    executor._active = (MODEL, capabilities(), {})
    executor._iso, executor._aperture = 100, 0
    prepared = executor.prepare_capture(intent(['1/500']))
    result = executor.trigger_prepared(prepared)
    assert (result.frames, result.planned, result.detail) == (0, 1, 'deadline')
    with pytest.raises(SonyBridgeError, match='STALE_PREPARATION'):
        executor.trigger_prepared(prepared)
    assert len(calls) == 1

    def fail(*args, **kwargs):
        raise SonyBridgeError('CAPTURE_NOT_CONFIRMED')
    executor.supervisor.execute_qualified_group = fail
    prepared = executor.prepare_capture(intent(['1/500']))
    with pytest.raises(SonyBridgeError, match='CAPTURE_NOT_CONFIRMED'):
        executor.trigger_prepared(prepared)
    with pytest.raises(SonyBridgeError, match='INITIALIZATION_REQUIRED'):
        executor.prepare_capture(intent(['1/500']))


def test_qualification_readiness_terminal_and_timeout_are_actionable():
    from tools.sony_wifi_qualify import _await_ready, QualificationError

    class Clock:
        value = 0.
        def now(self):
            return self.value
        def sleep(self, seconds):
            self.value += seconds

    clock = Clock()
    logs = []
    worker = SimpleNamespace(generation=1, sony_status=lambda: {
        'diagnostic_ready': False, 'sony': {'state': 'ATTENTION', 'error': 'CONNECTION_FAILED'}})
    with pytest.raises(QualificationError, match='CONNECTION_FAILED') as caught:
        _await_ready(worker, 1, log=logs.append, monotonic=clock.now, sleep=clock.sleep)
    assert caught.value.details == {'sony_state': 'ATTENTION'}
    assert clock.value == 0.
    assert 'CONNECTION_FAILED' in logs[0]

    worker.sony_status = lambda: {
        'diagnostic_ready': False, 'sony': {'state': 'OFFLINE', 'error': 'DEVICE_BUSY'}}
    with pytest.raises(QualificationError, match='CAMERA_READY_TIMEOUT') as caught:
        _await_ready(worker, 1, log=logs.append, timeout_s=6,
                     monotonic=clock.now, sleep=clock.sleep)
    assert caught.value.details == {'sony_state': 'OFFLINE', 'sony_reason': 'DEVICE_BUSY'}
    assert clock.value == 6.
    assert sum('state=OFFLINE' in line for line in logs) == 2


def test_qualification_readiness_never_accepts_restarted_worker():
    from tools.sony_wifi_qualify import _await_ready, QualificationError
    ready = {'diagnostic_ready': True, 'sony': {'state': 'READY'}}
    worker = SimpleNamespace(generation=2, sony_status=lambda: ready)
    with pytest.raises(QualificationError, match='WORKER_GENERATION_CHANGED'):
        _await_ready(worker, 1, log=lambda _: None)
    assert _await_ready(worker, 2, log=lambda _: None) is ready


def test_operational_dryrun_multiple_native_groups_only_first_is_timed():
    calls = []
    def execute(group, identity, **kwargs):
        calls.append(kwargs)
        return dict(identity=identity, prepare_ms=10, photo_ms=20,
                    release_error_ms=25, result={'command_ms': .02, 'first_ms': 100},
                    over_budget=False)
    executor = SonyQualificationExecutor(SimpleNamespace(execute_qualified_group=execute),
                                         'mac', 'test', timed=True, single_group_only=False)
    executor._active = (MODEL, capabilities(), {})
    executor._iso, executor._aperture = 100, 0
    prepared = executor.prepare_capture(intent(['1/250', '1/500']))
    assert executor.trigger_prepared(prepared).frames == 2
    assert calls[0]['timing_tolerance_ms'] == 500
    assert calls[0]['target_monotonic'] is not None
    assert 'timing_tolerance_ms' not in calls[1]
    assert calls[1]['target_monotonic'] is None


def test_photo_target_uses_scheduler_monotonic_anchor_not_persistent_worker_clock():
    calls = []
    def execute(group, identity, **kwargs):
        calls.append(kwargs)
        return None
    clock = SimpleNamespace(remaining=lambda _: -1500)
    executor = SonyQualificationExecutor(SimpleNamespace(execute_qualified_group=execute),
                                         'mac', 'test', timed=True, clock=clock)
    executor._active = (MODEL, capabilities(), {})
    executor._iso, executor._aperture = 100, 0
    request = intent(['1/500'])
    prepared = executor.prepare_capture(request)
    executor.trigger_prepared(prepared, deadline=request.deadline, monotonic_deadline=5000.0)
    assert calls[0]['target_monotonic'] == 4960.0


def test_autonomous_set_margin_and_known_skip_keep_next_slot_available():
    calls, logs = [], []
    def execute(group, identity, **kwargs):
        calls.append((group, kwargs))
        if len(calls) == 1:
            return dict(not_admitted='SONY_WIFI_TIMING_BUDGET_EXCEEDED', prepare_ms=1550)
        return dict(identity=identity, prepare_ms=1100, photo_ms=2300,
                    release_error_ms=25, result={'command_ms': .02, 'first_ms': 100},
                    over_budget=True)
    executor = SonyQualificationExecutor(SimpleNamespace(execute_qualified_group=execute),
                                         'mac', 'test', timed=True, operational_dry_run=True,
                                         single_group_only=False, log_fn=logs.append)
    executor._active = (MODEL, capabilities(), {})
    executor._iso, executor._aperture = 100, 0
    request = intent(['1/500'])
    prepared = executor.prepare_capture(request)
    assert prepared.prepare_lead_s == 1.5
    result = executor.trigger_prepared(prepared)
    assert (result.frames, result.planned, result.detail) == (0, 1, 'timing_skip')
    assert calls[0][0].set_ms == 1500 and calls[0][1]['allow_verified_skip']
    assert calls[0][0].photo_ms == plan(request)[0].photo_ms
    assert MODEL['set_overhead_ms'] == 1000
    with pytest.raises(SonyBridgeError, match='STALE_PREPARATION'):
        executor.trigger_prepared(prepared)
    assert executor.trigger_prepared(executor.prepare_capture(request)).frames == 1
    assert executor.prepare_capture(request) is not None
    assert any('SONY_TIMING_SKIP' in line and '1550.0/1500' in line for line in logs)
    assert any('SONY_PHOTO_BUDGET_OVERRUN' in line for line in logs)


def test_autonomous_uncertain_release_requires_fresh_initialization():
    def execute(*args, **kwargs):
        raise SonyBridgeError('BRIDGE_OUTCOME_UNKNOWN')
    executor = SonyQualificationExecutor(SimpleNamespace(execute_qualified_group=execute),
                                         'mac', 'test', timed=True, operational_dry_run=True)
    executor._active = (MODEL, capabilities(), {})
    executor._iso, executor._aperture = 100, 0
    with pytest.raises(SonyBridgeError, match='BRIDGE_OUTCOME_UNKNOWN'):
        executor.trigger_prepared(executor.prepare_capture(intent(['1/500'])))
    with pytest.raises(SonyBridgeError, match='INITIALIZATION_REQUIRED'):
        executor.prepare_capture(intent(['1/500']))


def test_operational_recovery_requires_verified_new_session_and_never_replays(monkeypatch):
    from backend import sony_wifi_execution as execution

    initial = {'FocusMode': 1, 'ShutterType': 3}
    monkeypatch.setattr(execution, 'load_candidate', lambda *_: {})
    monkeypatch.setattr(execution, 'load_reference_check',
                        lambda *_, **kw: {'status': 'PASS', 'initialization_settings': initial})
    monkeypatch.setattr(execution, 'timing_model', lambda _: MODEL)
    calls, logs, resume_flags = [], [], []

    class Supervisor:
        state = 'READY'
        epoch = 1
        captures = 0
        def snapshot(self):
            return {'state': self.state, 'information_stale': self.state != 'READY',
                    'mac_address': 'mac', 'connection_epoch': self.epoch,
                    'session': {'generation': 1, 'faults': 0, 'captures': self.captures}}
        def characterization_plan(self, focus, *, resume=False):
            assert focus == 'manual'
            resume_flags.append(resume)
            if self.state != 'READY':
                raise SonyBridgeError('CAMERA_NOT_READY')
            return {'initialization_settings': initial, 'capabilities': capabilities(),
                    'identity': {'connection_epoch': self.epoch, **self.snapshot()['session']}}
        def execute_qualified_group(self, group, identity, **kw):
            calls.append((group, identity.copy()))
            if len(calls) == 1:
                self.state = 'RECOVERING'
                raise SonyBridgeError('CAPTURE_NOT_CONFIRMED')
            self.captures += group.count
            return dict(identity={**identity, 'captures': self.captures},
                        prepare_ms=10, photo_ms=20, over_budget=False)

    supervisor = Supervisor()
    executor = SonyQualificationExecutor(supervisor, 'mac', 'test', focus_mode='manual',
                                         operational_dry_run=True, log_fn=logs.append)
    supervisor.state = 'OFFLINE'
    with pytest.raises(SonyBridgeError, match='CAMERA_NOT_READY'):
        executor.initialize(aperture='f/8', iso='100')
    supervisor.state = 'READY'
    executor.initialize(aperture='f/8', iso='100')
    old = executor.prepare_capture(intent(['1/1000', '1/500', '1/250']))
    with pytest.raises(SonyBridgeError, match='CAPTURE_NOT_CONFIRMED'):
        executor.trigger_prepared(old)
    # Native pending/blocked state has not been reconciled.
    for state in ('RECOVERING', 'BLOCKED', 'OFFLINE'):
        supervisor.state = state
        with pytest.raises(SonyBridgeError, match='CAMERA_NOT_READY'):
            executor.initialize(aperture='f/8', iso='100')
        with pytest.raises(SonyBridgeError, match='INITIALIZATION_REQUIRED'):
            executor.prepare_capture(intent(['1/500']))
    assert len(calls) == 1

    # A newly verified idle session is admitted with fresh settings and identity.
    supervisor.state, supervisor.epoch = 'READY', 2
    executor.initialize(aperture='f/4', iso='200')
    with pytest.raises(SonyBridgeError, match='STALE_PREPARATION'):
        executor.trigger_prepared(old)
    new = executor.prepare_capture(intent(['1/250']))
    assert executor.trigger_prepared(new).frames == 1
    assert len(calls) == 2 and calls[1][1]['connection_epoch'] == 2
    assert calls[1][0].iso == 200 and calls[1][0].aperture == 400
    assert any('SONY_SESSION_RECOVERED' in line for line in logs)
    assert resume_flags[-1] is True and resume_flags[0] is False

    # Reconnect between captures also requires a fresh initialization.
    supervisor.epoch = 3
    with pytest.raises(SonyBridgeError, match='STALE_PREPARATION'):
        executor.apply_phase_settings(aperture='f/8')
    with pytest.raises(SonyBridgeError, match='INITIALIZATION_REQUIRED'):
        executor.prepare_capture(intent(['1/500']))
    executor.initialize(aperture='f/8')
    assert executor.prepare_capture(intent(['1/500'])) is not None

    # Changed characterization evidence is not silently accepted mid-run.
    monkeypatch.setattr(execution, 'timing_model', lambda _: {**MODEL, 'set_overhead_ms': 9999})
    with pytest.raises(SonyBridgeError, match='REFERENCE_INITIALIZATION_CHANGED'):
        executor.initialize()
    with pytest.raises(SonyBridgeError, match='QUALIFICATION_ABORTED'):
        executor.initialize()


def test_strict_qualification_cannot_reinitialize_after_uncertain_capture():
    def fail(*args, **kwargs):
        raise SonyBridgeError('CAPTURE_NOT_CONFIRMED')
    executor = SonyQualificationExecutor(SimpleNamespace(execute_qualified_group=fail), 'mac', 'test')
    executor._active = (MODEL, capabilities(), {})
    executor._iso, executor._aperture = 100, 0
    with pytest.raises(SonyBridgeError, match='CAPTURE_NOT_CONFIRMED'):
        executor.trigger_prepared(executor.prepare_capture(intent(['1/500'])))
    with pytest.raises(SonyBridgeError, match='QUALIFICATION_ABORTED'):
        executor.initialize()


def test_emergency_asap_ignores_epoch_but_next_normal_slot_remains_timed():
    from dataclasses import replace
    from datetime import timezone
    calls = []
    def execute(group, identity, **kw):
        calls.append((group.count, kw))
        return dict(identity=identity, prepare_ms=10, photo_ms=20,
                    release_error_ms=25, result={'command_ms': .02, 'first_ms': 100},
                    over_budget=False)
    clock = SimpleNamespace(remaining=lambda _: (_ for _ in ()).throw(
        AssertionError('emergency accessed wall clock')))
    executor = SonyQualificationExecutor(SimpleNamespace(execute_qualified_group=execute),
        'mac', 'test', timed=True, single_group_only=False,
        operational_dry_run=True, clock=clock)
    executor._active = (MODEL, capabilities(), {})
    executor._iso, executor._aperture = 100, 0
    emergency = replace(intent(['1/4000', '1/2000', '1/1000', '1/500', '1/250',
                                '1/125', '1/60', '1/30', '1/15', '1/8',
                                '1/4', '1/2', '1', '2']),
        origin='emergency_totality', target_time=datetime(1970, 1, 1, tzinfo=timezone.utc),
        deadline=None, overflow_policy=None)
    prepared = executor.prepare_capture(emergency)
    result = executor.trigger_prepared(prepared)
    assert result.frames == result.planned == 14
    assert len(calls) > 1
    assert all(kw['asap'] and kw['target_monotonic'] is None
               and kw['deadline_monotonic'] is None and 'timing_tolerance_ms' not in kw
               for _, kw in calls)
    prepared = executor.prepare_capture(emergency)
    with pytest.raises(SonyBridgeError, match='INVALID_EMERGENCY_INTENT'):
        executor.trigger_prepared(prepared, monotonic_deadline=1)
    normal = intent(['1/500'])
    executor.clock = SimpleNamespace(remaining=lambda _: 3)
    result = executor.trigger_prepared(executor.prepare_capture(normal))
    assert result.frames == 1
    assert calls[-1][1]['timing_tolerance_ms'] == 500
    assert 'asap' not in calls[-1][1]
    executor.operational_dry_run = False
    with pytest.raises(SonyBridgeError, match='INVALID_EMERGENCY_INTENT'):
        executor.prepare_capture(emergency)


def test_reboot_emergency_asap_requires_exact_monotonic_cutoff():
    from dataclasses import replace
    from datetime import timezone
    calls = []
    def execute(group, identity, **kw):
        calls.append(kw)
        return None  # The native supervisor refuses groups outside the cutoff.
    executor = SonyQualificationExecutor(SimpleNamespace(execute_qualified_group=execute),
        'mac', 'test', timed=True, single_group_only=False,
        operational_dry_run=True, clock=SimpleNamespace(remaining=lambda _: pytest.fail("worker wall clock used")))
    executor._active = (MODEL, capabilities(), {})
    executor._iso, executor._aperture = 100, 0
    deadline = datetime(2027, 8, 2, 10, 21, tzinfo=timezone.utc)
    emergency = replace(intent(['1/500']), origin='emergency_totality',
                        target_time=datetime(1970, 1, 1, tzinfo=timezone.utc),
                        deadline=deadline, overflow_policy='truncate')
    with pytest.raises(SonyBridgeError, match='INVALID_EMERGENCY_INTENT'):
        executor.trigger_prepared(executor.prepare_capture(emergency), deadline=deadline)
    result = executor.trigger_prepared(executor.prepare_capture(emergency), deadline=deadline, monotonic_deadline=120)
    assert result.frames == 0 and result.detail == 'deadline'
    assert calls == [dict(target_monotonic=None, deadline_monotonic=120,
                          asap=True, bounded_asap=True, allow_verified_skip=True)]
