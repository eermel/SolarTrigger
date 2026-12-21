"""Explicit offline Sony Wi-Fi phase-adapter qualification (13 real RAW).

Uses the existing process worker, camera IPC and FanoutCameraAdapter.
It does not qualify an entire eclipse timeline or authorize production.
"""
import argparse
from datetime import timedelta, timezone
from functools import partial
import json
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


STEPS = (
    ('partial-single', 'partial', ['1/500']),
    ('partial-bracket', 'partial', ['1/1000', '1/500', '1/250']),
    ('totality-bracket', 'totality', ['1/30', '1/15', '1/8', '1/4', '1/2', '1', '2', '4', '8']),
)


class _QualificationScope:
    """Private, one-camera lease. No real RIG is created or modified."""
    def __init__(self, worker):
        self.worker = worker

    def get_for_rig(self, rig_id):
        return self.worker if rig_id == 1 else None

    def active_camera_rig_ids(self):
        return (1,)


def run_qualification(worker, clock, *, aperture=None, steps=STEPS, log=print):
    """Run the same SET/PHOTO IPC interface used by the phase runtime."""
    worker.start()
    try:
        until = time.monotonic()+120
        while not worker.sony_status().get('diagnostic_ready'):
            if time.monotonic() >= until:
                raise RuntimeError('Sony qualification camera not ready')
            time.sleep(.25)
        before = worker.sony_status()['sony']['session']['captures']
        generation = worker.generation
        with tempfile.TemporaryDirectory(prefix='sony-phase-') as path:
            server = CameraIpcServer(_QualificationScope(worker), clock=clock,
                                     endpoint_dir=path, log_fn=log)
            server.start()
            session = None
            adapter = None
            try:
                session = server.activate_session(rig_ids=(1,))
                client = CameraIpcClient(server.socket_path, session, clock=clock, log_fn=log)
                # Same worker initialization RPC; allow the native bounded
                # initialization guard a longer watchdog for the first setup.
                client.initialize(1, aperture=aperture, iso='100', timeout_s=150)
                adapter = FanoutCameraAdapter(client, log_fn=log)
                adapter.apply_phase_settings(aperture=aperture, iso='100')
                report = []
                for label, phase, speeds in (*steps, ('deadline-no-release', 'totality', ['1/500'])):
                    if worker.generation != generation:
                        raise RuntimeError('Camera worker generation changed during qualification')
                    target = (clock.now()+timedelta(seconds=2)).replace(tzinfo=timezone.utc)
                    truncate = label == 'deadline-no-release'
                    deadline = target+timedelta(seconds=.1 if truncate else 40)
                    intent = CaptureIntent(None, None, None, list(speeds), phase, target, deadline,
                                           'truncate', origin='sony-qualification')
                    prepared = adapter.prepare_capture(intent)
                    if prepared.planned_count != len(speeds):
                        raise RuntimeError('Unexpected physical exposure count')
                    result = adapter.trigger_prepared(prepared, deadline=deadline)
                    expected = 0 if truncate else len(speeds)
                    if result.frames != expected or result.planned != len(speeds) or (truncate and result.detail != 'deadline'):
                        raise RuntimeError('Unexpected phase capture outcome')
                    report.append(dict(test=label, frames=result.frames, planned=result.planned,
                                       total_budget_s=prepared.estimated_total_s, detail=result.detail))
                    log(f"SONY_PHASE_CHECK {label}: {result.frames}/{result.planned} {result.detail}")
                after = worker.sony_status()['sony']['session']['captures']
                expected = sum(len(speeds) for _, _, speeds in steps)
                if worker.generation != generation or after-before != expected:
                    raise RuntimeError('Unexpected native confirmed capture count')
                return dict(status='PHASE_ADAPTER_PASS', captures=expected, checks=report,
                            production_ready=False)
            finally:
                try:
                    if adapter is not None:
                        adapter.close()
                    if session is not None:
                        server.revoke_session(session)
                finally:
                    if not server.stop(timeout=5):
                        raise RuntimeError('Qualification IPC failed to stop')
    finally:
        if not worker.stop(timeout=10):
            raise RuntimeError('Qualification worker failed to stop')


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('mac')
    p.add_argument('--focus-mode', choices=('manual', 'eaf', 'autofocus', 'operator'), default='operator')
    p.add_argument('--aperture', help='Explicit SDK aperture, e.g. f/8; omitted means fixed operator aperture')
    p.add_argument('--yes', action='store_true', help='Authorize 13 real RAW captures and camera setting changes')
    args = p.parse_args(argv)
    if not args.yes:
        p.error('13 real RAW captures require --yes')
    if Path(runtime_socket_path()).exists():
        p.error('Stop SolarTrigger portal and runtime before this offline qualification')
    try:
        mac = normalize_mac(args.mac)
        record = SonyCameraRegistry().get(mac)
        if record is None:
            raise ValueError('Camera not registered')
        ref = load_candidate(mac, record['model'])
        evidence = load_reference_check(ref, mac, include_evidence=True)
        if evidence.get('status') != 'PASS' or not evidence.get('initialization_settings'):
            raise RuntimeError('Current physical-camera reference validation required')
        clock = RuntimeClock()
        clock.configure()
        target = partial(_camera_process_main, sony_qualification=True, focus_mode=args.focus_mode)
        worker = ProcessCameraWorker(1, clock=clock, call_timeout_s=150, process_target=target)
        worker.configure_camera(dict(backend='sony_sdk', transport='wifi', device_id='sony:'+mac,
                                     mac_address=mac, model=record['model'], manufacturer='Sony'))
        result = run_qualification(worker, clock, aperture=args.aperture)
        print(json.dumps(result, indent=2))
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        # Keep raw third-party SDK/registry details private.
        print(json.dumps(dict(status='PHASE_ADAPTER_FAIL', error=getattr(exc, 'code', type(exc).__name__),
                              production_ready=False)))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
