"""Runtime-owned Sony characterization using the existing job/UI contract.

One reservation covers model measurements, physical validation and strict timed IPC validation.
"""
from pathlib import Path
import tempfile
import re
import threading
import time
import uuid

from backend.camera_characterization import CharacterizationJob, Cancelled
from backend.sony_sdk_client import SonyBridgeError
from backend.sony_wifi_profile import (make_candidate, save_candidate, DIRECTORY, cell_frames,
    load_candidate, validation_plan, reference_check, invalidate_reference_check, reference_digest,
    validation_path, _atomic_json, exposure_seconds, shutter_code, BRACKET_DRIVE)
from backend.sony_wifi_qualification import (
    TIMED_STEPS, invalidate_production, publish_characterization_admission, reference_binding,
)
from backend.sony_phase_qualification import run_qualification
from backend.trigger_runtime import RuntimeClock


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

    def _samples(self, worker, cells, repeats, identity, generation, *, label):
        count = sum(cell_frames(cell) for cell in cells) * repeats
        observations = []
        confirmed = 0
        for _ in range(repeats):
            for cell in cells:
                self.check()
                measured = worker.sony_characterization_sample(cell, identity, generation=generation)
                identity = measured['identity']
                observations.append(measured['sample'])
                confirmed += cell_frames(cell)
                self.log(f'{label}: confirmed {confirmed}/{count} RAW ({cell_frames(cell)} last operation)')
        return observations, identity

    def _timed_validation(self, worker, focus_mode, directory, generation):
        clock = RuntimeClock()
        clock.configure()
        try:
            if worker.begin_sony_characterization_validation(focus_mode, str(directory), generation=generation) is not True:
                raise RuntimeError('TIMED_VALIDATION_ADMISSION_FAILED')
            report = run_qualification(worker, clock, steps=TIMED_STEPS, timed=True,
                                       owned_worker=True, check=self.check, log=self.log)
            report['timings'] = worker.sony_characterization_timings(generation=generation)
            return report
        finally:
            # Even a failed or cancelled IPC test must disarm the private executor.
            if worker.end_sony_dry_run() is not True:
                raise RuntimeError('TIMED_VALIDATION_CLEANUP_FAILED')

    def _measure(self, owner, entry, worker, validate_reference=False):
        result = {'status': 'FAILED', 'files': [], 'schema_version': 1}
        mac, model = entry['mac_address'], entry['model']
        # Operational characterization uses the same fixed MF policy as capture.
        focus_mode = 'manual'
        published = False
        try:
            self.check()
            registration = self.runtime.sony_characterization_identity(owner, mac)
            if entry.get('standalone'):
                self._await_standalone_ready(entry, worker)
            self.check()
            generation = worker.generation
            plan = worker.sony_characterization_plan(focus_mode)
            settings = plan.get('initialization_settings')
            if not settings:
                raise RuntimeError('INITIALIZATION_EVIDENCE_REQUIRED')
            self.log('Verified eclipse settings: ' + ', '.join(f'{k}={v}' for k,v in sorted(settings.items())))
            if worker.generation != generation:
                raise RuntimeError('WORKER_GENERATION_CHANGED')
            # The existing strict validation exercises BRK3 and BRK9 up to 8 s.
            # Do not consume hundreds of RAW if the SDK cannot execute it.
            capabilities = plan['capabilities']
            shutter = capabilities.get('ShutterSpeed', {})
            drive = capabilities.get('DriveMode', {})
            live_speeds = set()
            for code in shutter.get('choices', []):
                try:
                    live_speeds.add(exposure_seconds(code))
                except ValueError:
                    pass
            required_speeds = {exposure_seconds(shutter_code(speed))
                               for _, _, speeds in TIMED_STEPS for speed in speeds}
            if (not required_speeds <= live_speeds or
                    not {BRACKET_DRIVE[3], BRACKET_DRIVE[9]} <= set(drive.get('choices', []))
                    or not drive.get('writable')):
                raise RuntimeError('TIMED_VALIDATION_CAPABILITIES_UNAVAILABLE')
            profile = None
            previous_digest = None
            if validate_reference:
                profile = load_candidate(mac, model, self.directory)
                previous_digest = reference_digest(profile)
                if profile.get('initialization_settings') is not None and profile['initialization_settings'] != settings:
                    raise RuntimeError('REFERENCE_INITIALIZATION_CHANGED')
                validation_cells = [cell for cell, _ in validation_plan(
                    profile, plan['cells'], live_capabilities=plan.get('capabilities'))]
                base_count = 0
                check_count = sum(map(cell_frames, validation_cells))
                self.log('Checking shared model timing law on this physical camera')
            else:
                cells, repeats = plan['cells'], plan['repeats']
                base_count = sum(map(cell_frames, cells)) * repeats
                sizes = {cell_frames(cell) for cell in cells}
                # Same sample selection as validation_plan; no additional measurement grid.
                check_count = 6 + sum(n * (2 if n in (3, 9) else 1) for n in sizes - {1})
            timed_count = sum(len(speeds) for _, _, speeds in TIMED_STEPS)
            count = base_count + check_count + timed_count
            self.log(f'{model} Wi-Fi: {base_count} model + {check_count} camera check + {timed_count} timed RAW = {count} captures')
            if not self.ask(f'{count} real RAW captures will be recorded on the card '
                            f'({base_count} model, {check_count} reference check, {timed_count} timed validation). '
                            'Set the desired fixed aperture; settings will change. Start?', kind='start'):
                raise Cancelled('Operator declined')
            self.check()
            # A failed new attempt cannot leave a previous admission active.
            invalidate_production(mac, self.directory)
            if validate_reference:
                invalidate_reference_check(profile, mac, self.directory)
            identity = plan['identity']
            if not validate_reference:
                observations, identity = self._samples(worker, cells, repeats, identity, generation, label='Model')
                profile = make_candidate(mac, model, observations)
                profile['advertised_capabilities'] = plan['capabilities']
                profile['initialization_settings'] = settings
                validation_cells = [cell for cell, _ in validation_plan(
                    profile, plan['cells'], live_capabilities=plan.get('capabilities'))]
                if sum(map(cell_frames, validation_cells)) != check_count:
                    raise RuntimeError('VALIDATION_CAPTURE_COUNT_CHANGED')
                if entry.get('characterized') is False:
                    # First model only: keep completed measurements even if a
                    # later hardware validation fails. No admission is granted.
                    with self.condition:
                        self.check()
                        if worker.generation != generation:
                            raise RuntimeError('WORKER_GENERATION_CHANGED')
                        save_candidate(profile, self.directory)
                        self.log('Model timing reference saved; camera validation pending')
            self.check()
            # Stage a full replacement outside the shared profile store. Other
            # cameras keep their existing reference until every test succeeds.
            Path(self.directory).mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.characterization-', dir=self.directory) as staged:
                saved = Path(staged)
                save_candidate(profile, saved)
                observations, identity = self._samples(worker, validation_cells, 1, identity, generation, label='Reference')
                check = reference_check(profile, mac, observations, saved, live_cells=plan['cells'],
                                        live_capabilities=plan.get('capabilities'), initialization_settings=settings)
                self.log('Physical camera reference check: ' + check['status'])
                if check['status'] != 'PASS':
                    for row in check['checks']:
                        if not row['passed']:
                            sample = row['sample']
                            self.log(f"Reference budget exceeded: frames={sample.get('frames', 1)} "
                                     f"SET={sample['prepare_ms']:.1f}/{row['prepare_budget_ms']}ms "
                                     f"PHOTO={sample['photo_ms']:.1f}/{row['photo_budget_ms']}ms")
                    if validate_reference or entry.get('characterized') is False:
                        _atomic_json(validation_path(mac, self.directory), check)
                    raise RuntimeError('REFERENCE_VALIDATION_FAILED')
                self.check()
                self.log('Timed end-to-end validation: 17 RAW; no automatic retry')
                report = self._timed_validation(worker, focus_mode, saved, generation)
                # Validate the exact report before replacing a shared reference.
                binding = reference_binding(mac, model, saved)
                publish_characterization_admission(mac, model, registration, binding, report, directory=saved)
                with self.condition:
                    self.check()
                    if worker.generation != generation:
                        raise RuntimeError('WORKER_GENERATION_CHANGED')
                    # Standalone owner must stop successfully before any durable
                    # admission; a bound worker is kept alive, with its lease revoked.
                    self.runtime.quiesce_sony_characterization(owner)
                    if self.runtime.sony_characterization_identity(owner, mac) != registration:
                        raise RuntimeError('CAMERA_IDENTITY_MISMATCH')
                    if validate_reference:
                        current = load_candidate(mac, model, self.directory)
                        if reference_digest(current) != previous_digest:
                            raise RuntimeError('REFERENCE_CHANGED')
                        files = []
                    else:
                        path = save_candidate(profile, self.directory)
                        files = [str(path.relative_to(self.directory))]
                    _atomic_json(validation_path(mac, self.directory), check)
                    proof = publish_characterization_admission(mac, model, registration, binding, report,
                                                               directory=self.directory)
                    published = True
                    result = {'status': 'OPERATIONAL', 'schema_version': 1, 'files': files,
                              'captures': count, 'model_captures': base_count,
                              'reference_captures': check_count, 'timed_captures': timed_count,
                              'validated_at_utc': proof['qualified_at_utc']}
                    self.log('Characterization and validation complete: camera operational')
        except Cancelled:
            result['status'] = 'CANCELLED'
            self.log('Characterization cancelled; shared model reference retained')
        except Exception as exc:
            code = getattr(exc, 'code', None) or str(exc)
            # Fixed codes only (no SDK credentials or arbitrary filesystem paths).
            result['error'] = code if re.fullmatch(r'[A-Z][A-Z0-9_]{0,80}', code) else type(exc).__name__
            from backend.sony_phase_qualification import QualificationError
            if isinstance(exc, QualificationError):
                result['error'] = exc.code
                result['stage'] = exc.details.get('stage')
            self.log('Characterization failed; no automatic retry: ' + result['error']
                     + (' (' + result['stage'] + ')' if result.get('stage') else ''))
        finally:
            try:
                self.runtime.release_sony_characterization(owner)
            except RuntimeError:
                if published:
                    try:
                        invalidate_production(mac, self.directory)
                    except OSError:
                        self.log('Could not invalidate admission on disk; runtime remains blocked')
                self.log('Camera release failed; runtime remains blocked')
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
