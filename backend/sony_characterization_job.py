"""Runtime-owned Sony characterization using the existing job/UI contract.

This produces measured candidates only. It never grants production admission.
"""
import threading
import time
import uuid

from backend.camera_characterization import CharacterizationJob, Cancelled
from backend.sony_sdk_client import SonyBridgeError
from backend.sony_wifi_profile import (make_candidate, save_candidate, DIRECTORY, cell_frames,
    load_candidate, validation_plan, reference_check, invalidate_reference_check, reference_digest)


class SonyCharacterizationJob(CharacterizationJob):
    def __init__(self, runtime, *, directory=DIRECTORY):
        super().__init__()
        self.runtime = runtime
        self.directory = directory
        self._thread = None

    def start(self, locator, *, replace_existing=False, validate_reference=False):
        # The caller holds Trigger admission until this reservation is published.
        with self.condition:
            if self.running:
                raise RuntimeError('Characterization already running')
            owner, entry, worker = self.runtime.reserve_sony_characterization(
                locator, replace_existing=replace_existing or validate_reference)
            self.running, self.cancelled = True, False
            self.question = self.answer = self.result = None
            self.logs.clear()
            self.job_id = uuid.uuid4().hex
            self._thread = threading.Thread(target=self._measure,
                args=(owner, entry, worker, validate_reference), name='sony-characterization', daemon=True)
            try:
                self._thread.start()
            except BaseException:
                self.runtime.release_sony_characterization(owner)
                self.running = False
                self._thread = None
                raise
        self._notify()

    def _await_standalone_ready(self, entry, worker):
        self.log('Connecting registered Sony Wi-Fi camera (no RIG required)')
        worker.start()
        deadline = time.monotonic() + 120.0
        while time.monotonic() < deadline:
            self.check()
            info = worker.sony_status()
            sony = info.get('sony') or {}
            if (info.get('diagnostic_ready') is True and info.get('model') == entry['model']
                    and sony.get('mac_address') == entry['mac_address']):
                return
            if sony.get('state') in ('ATTENTION', 'BLOCKED', 'DISABLED'):
                raise SonyBridgeError(sony.get('error') or 'CAMERA_NOT_READY')
            time.sleep(.25)
        raise SonyBridgeError('CAMERA_NOT_READY')

    def _measure(self, owner, entry, worker, validate_reference=False):
        result = {'status': 'FAILED', 'files': [], 'schema_version': 1}
        try:
            self.check()
            if entry.get('standalone'):
                self._await_standalone_ready(entry, worker)
            self.check()
            generation = worker.generation
            plan = (worker.sony_characterization_plan(entry['focus_mode']) if 'focus_mode' in entry
                    else worker.sony_characterization_plan())
            settings = plan.get('initialization_settings')
            if settings is not None:
                self.log('Verified eclipse settings: ' + ', '.join(f'{k}={v}' for k,v in sorted(settings.items())))
            if worker.generation != generation:
                raise RuntimeError('WORKER_GENERATION_CHANGED')
            profile = None
            if validate_reference:
                profile = load_candidate(entry['mac_address'], entry['model'], self.directory)
                if profile.get('initialization_settings') is not None and profile['initialization_settings'] != settings:
                    raise RuntimeError('REFERENCE_INITIALIZATION_CHANGED')
                cells = [cell for cell, _ in validation_plan(profile, plan['cells'], live_capabilities=plan.get('capabilities'))]
                repeats = 1
                self.log('Checking model timing law on this physical camera')
                if profile.get('initialization_settings') is None:
                    self.log('Legacy reference: validating with current verified eclipse settings')
            else:
                cells, repeats = plan['cells'], plan['repeats']
            count = sum(cell_frames(cell) for cell in cells) * repeats
            singles = sum(cell_frames(cell) == 1 for cell in cells) * repeats
            bracket_count = len(cells)*repeats - singles
            self.log(f'Single photos: {singles}; native 1-EV bracket operations: {bracket_count} ({count-singles} photos)')
            self.log(f"{entry['model']} Wi-Fi: {count} RAW captures, ISO 100, fixed aperture")
            if not self.ask(f'{count} real RAW captures will be recorded on the card. '
                            'Set the desired fixed aperture; settings will change. Start?', kind='start'):
                raise Cancelled('Operator declined')
            if validate_reference:
                invalidate_reference_check(profile, entry['mac_address'], self.directory)
            identity = plan['identity']
            observations = []
            confirmed = 0
            for _ in range(repeats):
                for cell in cells:
                    self.check()
                    measured = worker.sony_characterization_sample(cell, identity, generation=generation)
                    identity = measured['identity']
                    observations.append(measured['sample'])
                    confirmed += cell_frames(cell)
                    self.log(f'Confirmed {confirmed}/{count} captures ({cell_frames(cell)} in last operation)')
            if not validate_reference:
                profile = make_candidate(entry['mac_address'], entry['model'], observations)
                profile['advertised_capabilities'] = plan['capabilities']
                if settings is not None:
                    profile['initialization_settings'] = settings
            with self.condition:
                self.check()  # cancellation and candidate publication are serialized
                if worker.generation != generation:
                    raise RuntimeError('WORKER_GENERATION_CHANGED')
                if validate_reference:
                    current = load_candidate(entry['mac_address'], entry['model'], self.directory)
                    if reference_digest(current) != reference_digest(profile):
                        raise RuntimeError('REFERENCE_CHANGED')
                    check = reference_check(profile, entry['mac_address'], observations, self.directory,
                                            live_cells=plan['cells'], live_capabilities=plan.get('capabilities'),
                                            initialization_settings=settings)
                    result = {**check, 'status': 'REFERENCE_' + check['status'],
                              'qualification': 'CANDIDATE', 'files': []}
                    self.log('Reference check: ' + check['status'] + '; production qualification is still required')
                else:
                    path = save_candidate(profile, self.directory)
                    result = {'status': 'CANDIDATE', 'qualification': 'CANDIDATE',
                              'schema_version': profile['schema_version'], 'captures': count,
                              'files': [str(path.relative_to(self.directory))], 'production_ready': False}
                    self.log('Shared model candidate published; production qualification is still required')
        except Cancelled:
            result['status'] = 'CANCELLED'
            self.log('Characterization cancelled; model reference retained')
        except Exception as exc:
            result['error'] = getattr(exc, 'code', None) or (str(exc) if str(exc) in ('REFERENCE_CAPABILITIES_CHANGED', 'FULL_ECLIPSE_REFERENCE_REQUIRED', 'REFERENCE_CHANGED', 'REFERENCE_INITIALIZATION_CHANGED') else type(exc).__name__)
            self.log('Characterization failed; no automatic retry: ' + result['error'])
        finally:
            # Never release the reservation while a sample is still running.
            try:
                self.runtime.release_sony_characterization(owner)
            except RuntimeError:
                # Do not advertise ownership as released on a failed stop.
                self.log('Standalone camera release failed; runtime remains blocked')
                result = {**result, 'status': 'FAILED', 'error': 'SONY_CHARACTERIZATION_RELEASE_FAILED'}
            with self.condition:
                self.result = result
                self.running = False
                self.question = None
                self.condition.notify_all()
            self._notify()

    def shutdown(self, timeout=160):
        self.cancel()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)
            if thread.is_alive():
                raise RuntimeError('Sony characterization still owns the camera')
