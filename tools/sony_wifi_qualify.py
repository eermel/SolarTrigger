"""Explicit offline Sony Wi-Fi phase-adapter qualification (13 real RAW).

Uses the existing process worker, camera IPC and FanoutCameraAdapter.
With --publish-production, a full timed native test plus explicit operator
confirmation of the completed C1-C4 dry-run records physical-camera admission.
"""
import argparse
from datetime import timedelta, timezone
from functools import partial
import json
import re
import sys
from pathlib import Path
import tempfile
import time

from backend.camera_ipc_server import CameraIpcServer
from backend.camera_process_worker import ProcessCameraWorker, _camera_process_main
from backend.runtime_rpc import runtime_socket_path
from backend.sony_camera_registry import SonyCameraRegistry
from backend.sony_sdk_client import normalize_mac
from backend.sony_wifi_profile import load_candidate, load_reference_check
from backend.trigger_runtime import RuntimeClock
from scripts.camera_ipc_client import CameraIpcClient
from scripts.fanout_camera_adapter import FanoutCameraAdapter
from services.camera_service import CaptureIntent


from backend.sony_wifi_qualification import STEPS, TIMED_STEPS, DEADLINE_STEP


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


def _await_ready(worker, generation, *, log, timeout_s=45, monotonic=time.monotonic, sleep=time.sleep):
    """Report actual supervisor state; do not wait on a terminal error."""
    started = monotonic()
    previous = None
    last_log = started - 5
    while True:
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


def run_qualification(worker, clock, *, aperture=None, steps=STEPS, log=print, check_only=False, timed=False):
    """Run the same SET/PHOTO IPC interface used by the phase runtime."""
    stage = 'worker-start'
    log('SONY_PHASE_STAGE worker-start')
    try:
        worker.start()
        generation = worker.generation
        stage = 'camera-ready'
        info = _await_ready(worker, generation, log=log)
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
        if isinstance(exc, QualificationError):
            exc.details.setdefault('stage', stage)
            raise
        raise QualificationError(_safe_code(getattr(exc, 'code', None), type(exc).__name__),
                                 stage=stage) from None
    finally:
        failed = sys.exc_info()[0] is not None
        if not worker.stop(timeout=10):
            log('SONY_PHASE_CLEANUP WORKER_STOP_FAILED')
            if not failed:
                raise QualificationError('WORKER_STOP_FAILED', stage='cleanup')


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('mac')
    p.add_argument('--focus-mode', choices=('manual', 'eaf', 'autofocus', 'operator'), default='operator')
    p.add_argument('--aperture', help='Explicit SDK aperture, e.g. f/8; omitted means fixed operator aperture')
    p.add_argument('--timed', action='store_true', help='Qualify SDK release timing on a fixed timeline (17 RAW)')
    p.add_argument('--publish-production', action='store_true',
                   help='Publish durable admission after a successful timed test')
    p.add_argument('--confirm-dry-run', action='store_true',
                   help='Attest a completed satisfactory full C1-C4 hardware dry-run, including recovery')
    p.add_argument('--check-only', action='store_true', help='Initialize and verify connection, without any RAW capture')
    p.add_argument('--yes', action='store_true', help='Authorize camera setting changes and, unless check-only, 13 or 17 real RAW captures')
    args = p.parse_args(argv)
    if not args.yes:
        p.error('Camera setting changes and optional captures require --yes')
    if args.publish_production and (not args.timed or args.check_only or not args.confirm_dry_run):
        p.error('--publish-production requires --timed and --confirm-dry-run, not --check-only')
    if args.confirm_dry_run and not args.publish_production:
        p.error('--confirm-dry-run is only used with --publish-production')
    if Path(runtime_socket_path()).exists():
        p.error('Stop SolarTrigger portal and runtime before this offline qualification')
    timing_lines = []
    def log(message):
        if message.startswith(('SONY_QUALIFICATION_GROUP ', 'SONY_TIMING ')):
            timing_lines.append(message)
        print(message, flush=True)

    try:
        log('SONY_PHASE_STAGE reference-check')
        mac = normalize_mac(args.mac)
        registry = SonyCameraRegistry()
        record = registry.get(mac)
        if record is None:
            raise QualificationError('NOT_REGISTERED', stage='reference-check')
        ref = load_candidate(mac, record['model'])
        evidence = load_reference_check(ref, mac, include_evidence=True)
        if evidence.get('status') != 'PASS' or not evidence.get('initialization_settings'):
            raise QualificationError('REFERENCE_VALIDATION_REQUIRED', stage='reference-check',
                                     reference_status=_safe_code(evidence.get('status'), 'UNKNOWN'),
                                     initialization_evidence=bool(evidence.get('initialization_settings')))
        log('SONY_PHASE_REFERENCE PASS with initialization evidence')
        if args.publish_production:
            from backend.sony_wifi_qualification import (
                invalidate_production, publish_production, reference_binding, timing_evidence_from_logs,
            )
            identity = registry.qualification_identity(mac)
            if not identity:
                raise QualificationError('NOT_REGISTERED', stage='reference-check')
            binding = reference_binding(mac, record['model'])
            invalidate_production(mac)
            log('SONY_PRODUCTION_QUALIFICATION_STARTED (17 RAW; previous admission invalidated)')
        clock = RuntimeClock()
        clock.configure()
        target = partial(_camera_process_main, sony_qualification=True, focus_mode=args.focus_mode,
                         timed_qualification=args.timed)
        worker = ProcessCameraWorker(1, clock=clock, call_timeout_s=150, process_target=target, log_fn=log)
        worker.configure_camera(dict(backend='sony_sdk', transport='wifi', device_id='sony:'+mac,
                                     mac_address=mac, model=record['model'], manufacturer='Sony'))
        result = run_qualification(worker, clock, aperture=args.aperture, log=log, check_only=args.check_only,
                                   timed=args.timed, steps=TIMED_STEPS if args.timed else STEPS)
        if args.publish_production:
            if registry.qualification_identity(mac) != identity:
                raise QualificationError('CAMERA_IDENTITY_MISMATCH', stage='publish-production')
            result['timings'] = timing_evidence_from_logs(timing_lines)
            proof = publish_production(mac, record['model'], identity, binding, result,
                                       dry_run_confirmed=args.confirm_dry_run)
            result = {**result, 'status': 'PRODUCTION_QUALIFICATION_PASS',
                      'production_qualified': True, 'production_ready': False,
                      'qualified_at_utc': proof['qualified_at_utc']}
        print(json.dumps(result, indent=2))
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        # Keep raw third-party SDK/registry details private.
        print(json.dumps(dict(status='PHASE_ADAPTER_FAIL',
                              error=_safe_code(getattr(exc, 'code', None), type(exc).__name__),
                              production_ready=False, **getattr(exc, 'details', {}))), flush=True)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
