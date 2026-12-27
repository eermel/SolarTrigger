"""Fault injection for the persistent Sony run lease (no physical camera)."""
from pathlib import Path
import tempfile
import time
import unittest

from backend.camera_process_worker import ProcessCameraWorker
from backend.camera_timeout_policy import camera_operation_timeout_s, sony_group_watchdog_s
from backend.generic_worker import BusyDeviceError, WorkerUnavailableError
from services.camera_service import PreparedCapture


def _child(conn, rig_id, camera_entry, clock_spec, call_timeout_s):
    root = Path(camera_entry['test_root'])
    armed = initialized = False
    conn.send({'kind': 'ready'})
    while True:
        req = conn.recv()
        op = req['operation']
        if op == '__stop__':
            return
        with (root / 'calls').open('a') as f:
            f.write(op + '\n')
        if op == 'read_info':
            value = {'diagnostic_ready': (root / 'ready').exists(),
                     'sony': {'production_qualification': {'status': 'PASS', 'evidence_digest': 'test-proof'}}}
        elif op == 'begin_sony_production':
            if not (root / 'ready').exists():
                conn.send({'kind': 'error', 'class': 'SonyBridgeError', 'code': 'CAMERA_NOT_READY'})
                continue
            armed = True
            value = True
        elif op == 'init_settings':
            if not armed:
                raise AssertionError('initialization without lease')
            (root / 'initializing').touch()
            while (root / 'hold_init').exists():
                time.sleep(.025)
            initialized = True
            value = {'initialized': True}
        elif op == 'apply_phase_settings':
            if not initialized:
                raise AssertionError('settings without initialization')
            value = True
        elif op == 'prepare_capture':
            if not initialized:
                raise AssertionError('preparation without initialization')
            value = PreparedCapture('token', 1., [0.001], 1, 'sony_sdk')
        elif op == 'trigger_prepared':
            if not initialized:
                raise AssertionError('capture without initialization')
            value = 1
        elif op in ('end_sony_dry_run', 'clear_runtime_recovery_state'):
            armed = initialized = False
            value = True
        else:
            raise AssertionError(op)
        conn.send({'kind': 'result', 'value': value})


def _until(fn, timeout=12):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if fn():
                return
        except (BusyDeviceError, WorkerUnavailableError):
            pass
        time.sleep(.05)
    raise AssertionError('condition did not become true')


class SolarRunRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.worker = ProcessCameraWorker(1, process_target=_child, log_fn=lambda _: None)
        self.worker.configure_camera({'backend': 'sony_sdk', 'transport': 'wifi',
            'mac_address': '02:00:00:00:00:01', 'device_id': 'sony:02:00:00:00:00:01',
            'model': 'SIM', 'test_root': str(self.root)})
        self.worker.start()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.worker.stop)

    def calls(self):
        p = self.root / 'calls'
        return p.read_text().splitlines() if p.exists() else []

    def init(self):
        return self.worker.init_settings(aperture='f/8', iso='100')

    def test_worker_crash_restores_lease_and_never_replays_previous_photo(self):
        (self.root / 'ready').touch()
        self.assertTrue(self.worker.begin_sony_production('manual', 'profiles', background=True))
        with self.assertRaises(BusyDeviceError):
            self.init()
        _until(self.init)
        p = self.worker.prepare_capture(None)
        self.assertEqual(self.worker.trigger_prepared(p), 1)
        old = self.worker._process
        old.kill(); old.join(2)
        _until(lambda: self.worker._process is not old and self.init())
        self.assertEqual(self.calls().count('trigger_prepared'), 1)
        with self.assertRaises(WorkerUnavailableError):
            self.worker.trigger_prepared(p)
        self.assertEqual(self.worker.trigger_prepared(self.worker.prepare_capture(None)), 1)
        self.assertEqual(self.calls().count('trigger_prepared'), 2)
        self.assertEqual(self.calls().count('begin_sony_production'), 2)

    def test_deferred_recovery_waits_for_ready_and_does_not_poll_when_healthy(self):
        self.assertTrue(self.worker.begin_sony_production('manual', 'profiles', background=True, deferred=True))
        with self.assertRaises(BusyDeviceError):
            self.init()
        time.sleep(1.2)
        self.assertNotIn('begin_sony_production', self.calls())
        (self.root / 'ready').touch()
        _until(self.init)
        self.assertEqual(self.calls().count('begin_sony_production'), 1)
        before = self.calls()
        time.sleep(2.2)
        self.assertEqual(self.calls(), before)

    def test_slow_initialization_cannot_block_scheduler_and_stop_revokes_lease(self):
        (self.root / 'ready').touch()
        (self.root / 'hold_init').touch()
        self.worker.begin_sony_production('manual', 'profiles', background=True)
        with self.assertRaises(BusyDeviceError):
            self.init()
        _until(lambda: (self.root / 'initializing').exists())
        start = time.monotonic()
        with self.assertRaises(BusyDeviceError):
            self.worker.prepare_capture(None)
        with self.assertRaises(BusyDeviceError):
            self.worker.apply_phase_settings(aperture='f/8', iso='200')
        self.assertLess(time.monotonic()-start, .25)
        self.worker.clear_runtime_recovery_state()
        self.worker.end_sony_dry_run()
        (self.root / 'hold_init').unlink()
        time.sleep(1.5)
        self.assertEqual(self.calls().count('begin_sony_production'), 1)
        self.assertNotIn('trigger_prepared', self.calls())

    def test_recreated_owner_cannot_adopt_changed_qualification_evidence(self):
        (self.root / 'ready').touch()
        self.worker.begin_sony_production('manual', 'profiles', background=True)
        with self.assertRaises(BusyDeviceError):
            self.init()
        _until(self.init)
        self.worker._sony_run_evidence = 'previous-proof'
        old = self.worker._process
        old.kill(); old.join(2)
        _until(lambda: self.worker._process is not old)
        time.sleep(2.2)
        with self.assertRaises(BusyDeviceError):
            self.init()
        self.assertEqual(self.calls().count('begin_sony_production'), 1)

    def test_watchdog_bound_distinct_from_capture_estimate(self):
        bound = sony_group_watchdog_s([.001]*3, 3, 1.5)
        prepared = PreparedCapture(None, 2.0, [.001]*3, 3, 'sony_sdk', watchdog_timeout_s=bound)
        self.assertGreater(bound, 45)
        self.assertGreaterEqual(camera_operation_timeout_s('trigger_prepared', (prepared,), {}, 30), bound)
        self.assertEqual(prepared.estimated_total_s, 2.0)


if __name__ == '__main__':
    unittest.main()
