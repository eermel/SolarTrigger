"""Shared private timed camera IPC test, used by runtime characterization and CLI."""
from datetime import timedelta, timezone
import re
import sys
import tempfile
import time

from backend.camera_characterization import Cancelled
from backend.camera_ipc_server import CameraIpcServer
from backend.sony_wifi_qualification import STEPS, DEADLINE_STEP
from scripts.camera_ipc_client import CameraIpcClient
from scripts.fanout_camera_adapter import FanoutCameraAdapter
from services.camera_service import CaptureIntent


class _QualificationScope:
    """Private, one-camera lease. No real RIG is created or modified."""
    def __init__(self, worker):
        self.worker = worker

    def get_for_rig(self, rig_id):
        return self.worker if rig_id == 1 else None

    def active_camera_rig_ids(self):
        return (1,)


class QualificationError(RuntimeError):
    def __init__(self, code, **details):
        super().__init__(code)
        self.code = code
        self.details = details


def _safe_code(value, fallback):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,80}', value) else fallback


def _await_ready(worker, generation, *, log, timeout_s=45, monotonic=time.monotonic, sleep=time.sleep, check=lambda: None):
    """Report actual supervisor state; do not wait on a terminal error."""
    started = monotonic()
    previous = None
    last_log = started - 5
    while True:
        check()
        info = worker.sony_status()
        sony = info.get('sony') or {}
        state = _safe_code(sony.get('state'), 'UNKNOWN')
        reason = _safe_code(sony.get('error'), None)
        elapsed = monotonic() - started
        if (state, reason) != previous or monotonic()-last_log >= 5:
            log(f"SONY_PHASE_READY state={state} reason={reason or '-'} elapsed={elapsed:.1f}s")
            previous, last_log = (state, reason), monotonic()
        if worker.generation != generation:
            raise QualificationError('WORKER_GENERATION_CHANGED')
        if state in ('ATTENTION', 'BLOCKED', 'DISABLED'):
            raise QualificationError(reason or 'CAMERA_NOT_READY', sony_state=state)
        if info.get('diagnostic_ready') is True:
            return info
        if elapsed >= timeout_s:
            raise QualificationError('CAMERA_READY_TIMEOUT', sony_state=state, sony_reason=reason)
        sleep(min(.25, max(0, timeout_s-elapsed)))


def run_qualification(worker, clock, *, aperture=None, steps=STEPS, log=print, check_only=False, timed=False, owned_worker=False, check=lambda: None):
    """Run the same SET/PHOTO IPC interface used by the phase runtime."""
    stage = 'worker-start'
    log('SONY_PHASE_STAGE worker-start')
    try:
        check()
        if not owned_worker:
            worker.start()
        generation = worker.generation
        stage = 'camera-ready'
        info = _await_ready(worker, generation, log=log, check=check)
        before = info['sony']['session']['captures']
        stage = 'ipc-start'
        log('SONY_PHASE_STAGE ipc-start')
        with tempfile.TemporaryDirectory(prefix='sony-phase-') as path:
            server = CameraIpcServer(_QualificationScope(worker), clock=clock,
                                     endpoint_dir=path, log_fn=log)
            server.start()
            session = None
            adapter = None
            try:
                session = server.activate_session(rig_ids=(1,))
                client = CameraIpcClient(server.socket_path, session, clock=clock, log_fn=log)
                check()
                stage = 'initialize'
                log('SONY_PHASE_STAGE initialize (verified camera settings; no capture)')
                initialized = client.initialize(1, aperture=aperture, iso='100', timeout_s=150)
                if timed and (initialized.get('details') or {}).get('timed_qualification') is not True:
                    raise QualificationError('TIMED_WORKER_REQUIRED')
                adapter = FanoutCameraAdapter(client, log_fn=log)
                stage = 'phase-settings'
                adapter.apply_phase_settings(aperture=aperture, iso='100')
                if check_only:
                    stage = 'check-only-confirm'
                    after = worker.sony_status()['sony']['session']['captures']
                    if worker.generation != generation or after != before:
                        raise QualificationError('UNEXPECTED_CAPTURE_OR_GENERATION_CHANGE')
                    return dict(status='PHASE_ADAPTER_CHECK_PASS', captures=0, production_ready=False)
                report = []
                next_target = clock.now()+timedelta(seconds=3)
                for label, phase, speeds in (*steps, DEADLINE_STEP):
                    check()
                    stage = label + ':prepare'
                    log(f'SONY_PHASE_STAGE {stage} expected={len(speeds)}')
                    if worker.generation != generation:
                        raise QualificationError('WORKER_GENERATION_CHANGED')
                    target = (next_target if timed else clock.now()+timedelta(seconds=2)).replace(tzinfo=timezone.utc)
                    if timed and clock.remaining(target.replace(tzinfo=None)) <= 0:
                        raise QualificationError('TIMELINE_TARGET_ALREADY_PASSED')
                    truncate = label == 'deadline-no-release'
                    deadline = target+timedelta(seconds=.1 if truncate else 40)
                    intent = CaptureIntent(None, None, None, list(speeds), phase, target, deadline,
                                           'truncate', origin='sony-qualification')
                    prepared = adapter.prepare_capture(intent)
                    if prepared.planned_count != len(speeds):
                        raise QualificationError('UNEXPECTED_PLANNED_COUNT',
                                                 expected=len(speeds), planned=prepared.planned_count)
                    if timed and not truncate:
                        # Keep a fixed timeline based on the previous target,
                        # never schedule from actual capture completion.
                        budget = prepared.estimated_total_s
                        if not isinstance(budget, (int, float)) or not 0 < budget <= 120:
                            raise QualificationError('INVALID_TIMELINE_BUDGET')
                        deadline = target+timedelta(seconds=budget+.75)
                        next_target = (target+timedelta(seconds=budget+2)).replace(tzinfo=None)
                    check()
                    stage = label + ':photo'
                    log(f'SONY_PHASE_STAGE {stage} budget_s={prepared.estimated_total_s} target={target.isoformat()}')
                    result = adapter.trigger_prepared(prepared, deadline=deadline)
                    expected = 0 if truncate else len(speeds)
                    if result.frames != expected or result.planned != len(speeds) or (truncate and result.detail != 'deadline'):
                        raise QualificationError('UNEXPECTED_CAPTURE_OUTCOME', expected=expected,
                                                 frames=result.frames, planned=result.planned)
                    report.append(dict(test=label, phase=phase, speeds=list(speeds), frames=result.frames, planned=result.planned,
                                       total_budget_s=prepared.estimated_total_s, detail=result.detail,
                                       target_utc=target.isoformat()))
                    log(f"SONY_PHASE_CHECK {label}: {result.frames}/{result.planned} {result.detail}")
                check()
                stage = 'capture-count'
                after = worker.sony_status()['sony']['session']['captures']
                expected = sum(len(speeds) for _, _, speeds in steps)
                if worker.generation != generation or after-before != expected:
                    raise QualificationError('UNEXPECTED_CAPTURE_OR_GENERATION_CHANGE', expected=expected,
                                             confirmed=after-before)
                return dict(status='PHASE_TIMING_PASS' if timed else 'PHASE_ADAPTER_PASS',
                            captures=expected, checks=report,
                            production_ready=False)
            finally:
                # Preserve the primary stage error when cleanup also fails.
                failed = sys.exc_info()[0] is not None
                try:
                    if adapter is not None:
                        adapter.close()
                    if session is not None:
                        server.revoke_session(session)
                finally:
                    if not server.stop(timeout=5):
                        log('SONY_PHASE_CLEANUP IPC_STOP_FAILED')
                        if not failed:
                            raise QualificationError('IPC_STOP_FAILED')
    except Exception as exc:
        # Fixed stage and code only; arbitrary SDK/registry details are private.
        if isinstance(exc, Cancelled):
            raise
        if isinstance(exc, QualificationError):
            exc.details.setdefault('stage', stage)
            raise
        raise QualificationError(_safe_code(getattr(exc, 'code', None), type(exc).__name__),
                                 stage=stage) from None
    finally:
        failed = sys.exc_info()[0] is not None
        if not owned_worker and not worker.stop(timeout=10):
            log('SONY_PHASE_CLEANUP WORKER_STOP_FAILED')
            if not failed:
                raise QualificationError('WORKER_STOP_FAILED', stage='cleanup')


