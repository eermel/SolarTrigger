"""Explicit offline Sony Wi-Fi phase-adapter qualification (13 real RAW).

Uses the existing process worker, camera IPC and FanoutCameraAdapter.
With --publish-production, a full timed native test plus explicit operator
confirmation of the completed C1-C4 dry-run records physical-camera admission.
"""
import argparse
from functools import partial
import json
from pathlib import Path

from backend.camera_process_worker import ProcessCameraWorker, _camera_process_main
from backend.runtime_rpc import runtime_socket_path
from backend.sony_camera_registry import SonyCameraRegistry
from backend.sony_sdk_client import normalize_mac
from backend.sony_wifi_profile import load_candidate, load_reference_check
from backend.trigger_runtime import RuntimeClock


from backend.sony_wifi_qualification import STEPS, TIMED_STEPS, DEADLINE_STEP


# Re-export the shared runner for CLI callers and existing tests.
from backend.sony_phase_qualification import (
    run_qualification, QualificationError, _await_ready, _safe_code,
)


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
