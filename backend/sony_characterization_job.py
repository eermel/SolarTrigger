"""Runtime-owned Sony characterization using the existing job/UI contract.

This produces measured candidates only. It never grants production admission.
"""
import threading
import uuid

from backend.camera_characterization import CharacterizationJob, Cancelled
from backend.sony_wifi_profile import make_candidate, save_candidate, DIRECTORY, cell_frames


class SonyCharacterizationJob(CharacterizationJob):
    def __init__(self, runtime, *, directory=DIRECTORY):
        super().__init__()
        self.runtime = runtime
        self.directory = directory
        self._thread = None

    def start(self, locator, *, replace_existing=False):
        # The caller holds Trigger admission until this reservation is published.
        with self.condition:
            if self.running:
                raise RuntimeError('Characterization already running')
            owner, entry, worker = self.runtime.reserve_sony_characterization(
                locator, replace_existing=replace_existing)
            self.running, self.cancelled = True, False
            self.question = self.answer = self.result = None
            self.logs.clear()
            self.job_id = uuid.uuid4().hex
            self._thread = threading.Thread(target=self._measure,
                args=(owner, entry, worker), name='sony-characterization', daemon=True)
            try:
                self._thread.start()
            except BaseException:
                self.runtime.release_sony_characterization(owner)
                self.running = False
                self._thread = None
                raise
        self._notify()

    def _measure(self, owner, entry, worker):
        result = {'status': 'FAILED', 'files': [], 'schema_version': 1}
        try:
            self.check()
            generation = worker.generation
            plan = worker.sony_characterization_plan()
            if worker.generation != generation:
                raise RuntimeError('WORKER_GENERATION_CHANGED')
            cells, repeats = plan['cells'], plan['repeats']
            count = sum(cell_frames(cell) for cell in cells) * repeats
            singles = sum(cell_frames(cell) == 1 for cell in cells) * repeats
            self.log(f'Singles: {singles}; native 1-EV brackets: {len(cells)*repeats - singles}')
            self.log(f"{entry['model']} Wi-Fi: {count} RAW captures, ISO 100, fixed aperture")
            if not self.ask(f'{count} real RAW captures will be recorded on the card. '
                            'Set the desired fixed aperture; settings will change. Start?', kind='start'):
                raise Cancelled('Operator declined')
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
            profile = make_candidate(entry['mac_address'], entry['model'], observations)
            profile['advertised_capabilities'] = plan['capabilities']
            with self.condition:
                self.check()  # cancellation and candidate publication are serialized
                if worker.generation != generation:
                    raise RuntimeError('WORKER_GENERATION_CHANGED')
                path = save_candidate(profile, self.directory)
                result = {'status': 'CANDIDATE', 'qualification': 'CANDIDATE',
                          'schema_version': profile['schema_version'], 'captures': count, 'files': [path.name],
                          'production_ready': False}
            self.log('Candidate published; production qualification is still required')
        except Cancelled:
            result['status'] = 'CANCELLED'
            self.log('Characterization cancelled; previous candidate retained')
        except Exception as exc:
            result['error'] = getattr(exc, 'code', type(exc).__name__)
            self.log('Characterization failed; no automatic retry: ' + result['error'])
        finally:
            # Never release the reservation while a sample is still running.
            self.runtime.release_sony_characterization(owner)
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
