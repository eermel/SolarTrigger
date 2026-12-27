"""Deterministic interleavings for equipment isolation; no physical devices."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from backend.camera_ipc_server import CameraIpcServer, IpcError
from backend.camera_worker_runtime import CameraWorkerRuntime
from backend.indi_device_manager import IndiDeviceManager
from backend.trigger_operator import TriggerOperator
from backend.trigger_service import TriggerValidationError


class InProcessServer(CameraIpcServer):
    """Exercise real lease validation and IPC dispatch without a Unix socket."""

    def start(self):
        self._stop_complete.clear()
        return self.socket_path


class FakeWorker:
    def __init__(self, *, rig_id, clock, log_fn):
        self.rig_id = rig_id
        self.arm_entered = Event()
        self.arm_release = Event()
        self.stop_entered = Event()
        self.stop_release = Event()
        self.stop_release.set()
        self.init_calls = 0

    def configure_camera(self, entry):
        self.entry = entry

    def start(self):
        pass

    def stop(self, timeout=2):
        self.stop_entered.set()
        if not self.stop_release.wait(5):
            raise RuntimeError("test stop timed out")
        return True

    def begin_sony_production(self, *args, **kwargs):
        self.arm_entered.set()
        if not self.arm_release.wait(5):
            raise RuntimeError("test arm timed out")
        return True

    def end_sony_dry_run(self):
        return True

    def clear_runtime_recovery_state(self):
        pass

    def init_settings(self, **kwargs):
        self.init_calls += 1
        return True


def config(model="A7V", *, third=False):
    rigs = [
        {"rig_id": 1, "devices": {"camera": {"backend": "gphoto2", "model": "D850"}}},
        {"rig_id": 2, "devices": {"camera": {
            "backend": "sony_sdk", "model": model, "transport": "wifi",
            "mac_address": "02:00:00:00:00:02", "device_id": "sony:02:00:00:00:00:02"}}},
    ]
    if third:
        rigs.append({"rig_id": 3, "devices": {"camera": {"backend": "gphoto2", "model": "USB"}}})
    return {"rigs": rigs}


class RigIsolationTests(TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.runtime = CameraWorkerRuntime(worker_factory=FakeWorker,
            ipc_server_factory=lambda runtime, **kw: InProcessServer(runtime,
                endpoint_dir=Path(self.directory.name) / "ipc", **kw), log_fn=lambda _: None)
        self.runtime.reconcile(config(third=True))
        self.first = self.runtime.open_ipc_session((1,))
        self.second = self.runtime.get_for_rig(2)
        self.addCleanup(self.runtime.shutdown)
        self.addCleanup(self.second.stop_release.set)
        self.addCleanup(self.second.arm_release.set)

    def call(self, operation, **params):
        return self.runtime._ipc_server.handle_request({
            "operation": operation, "session_id": self.first.session_id,
            "params": params,
        })

    def test_slow_sony_admission_does_not_block_another_rig_ipc_or_lease(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            opening = pool.submit(self.runtime.open_ipc_session, (2,), sony_production=True)
            try:
                self.assertTrue(self.second.arm_entered.wait(1))
                # Real IPC dispatch while the other rig is still arming.
                self.assertEqual(pool.submit(self.call, "list_active_camera_rigs").result(timeout=1), {"rig_ids": [1]})
                pool.submit(self.call, "camera.initialize", rig_id=1).result(timeout=1)
                self.assertEqual(self.runtime.get_for_rig(1).init_calls, 1)
                third = pool.submit(self.runtime.open_ipc_session, (3,)).result(timeout=1)
                self.runtime.close_ipc_session(third.session_id)
                self.assertFalse(opening.done())
                with self.assertRaises(RuntimeError):
                    self.runtime.open_ipc_session((2,), sony_production=True)
                with self.assertRaises(RuntimeError):
                    self.runtime.reconcile(config("OTHER", third=True))
            finally:
                self.second.arm_release.set()
            second = opening.result(timeout=2)
            self.runtime.close_ipc_session(second.session_id)

    def test_first_pending_lease_does_not_authorize_unscoped_or_old_requests(self):
        self.runtime.close_ipc_session(self.first.session_id)
        with ThreadPoolExecutor(max_workers=2) as pool:
            opening = pool.submit(self.runtime.open_ipc_session, (2,), sony_production=True)
            try:
                self.assertTrue(self.second.arm_entered.wait(1))
                for session_id in (None, self.first.session_id):
                    request = {"operation": "camera.initialize", "params": {"rig_id": 1}}
                    if session_id is not None:
                        request["session_id"] = session_id
                    with self.assertRaises(IpcError) as caught:
                        pool.submit(self.runtime._ipc_server.handle_request, request).result(timeout=1)
                    self.assertEqual(caught.exception.code, "INVALID_SESSION")
                self.assertEqual(self.runtime.get_for_rig(1).init_calls, 0)
            finally:
                self.second.arm_release.set()
            second = opening.result(timeout=2)
            self.runtime.close_ipc_session(second.session_id)

    def test_slow_reconfiguration_does_not_block_other_rig_ipc(self):
        self.second.stop_release.clear()
        with ThreadPoolExecutor(max_workers=2) as pool:
            change = pool.submit(self.runtime.reconcile, config("OTHER", third=True))
            try:
                self.assertTrue(self.second.stop_entered.wait(1))
                pool.submit(self.call, "camera.initialize", rig_id=1).result(timeout=1)
                self.assertIsNone(self.runtime.get_for_rig(2))
                self.assertFalse(change.done())
                third = pool.submit(self.runtime.open_ipc_session, (3,)).result(timeout=1)
                self.runtime.close_ipc_session(third.session_id)
            finally:
                self.second.stop_release.set()
            change.result(timeout=2)
        self.assertEqual(self.runtime.get_for_rig(2).entry["model"], "OTHER")

    def test_portal_preflight_pins_only_its_camera_owner(self):
        entered, release = Event(), Event()
        def preflight():
            entered.set()
            self.assertTrue(release.wait(5))
        with ThreadPoolExecutor(max_workers=2) as pool:
            future = pool.submit(self.runtime.run_portal_camera_mutation, preflight,
                                 rig_id=2, worker=self.second)
            try:
                self.assertTrue(entered.wait(1))
                pool.submit(self.call, "camera.initialize", rig_id=1).result(timeout=1)
                self.assertFalse(future.done())
            finally:
                release.set()
            future.result(timeout=1)

    def test_last_close_reserves_server_stop_before_releasing_registry(self):
        entered, release = Event(), Event()
        original = self.runtime._ipc_server.stop
        def stop(*args, **kwargs):
            entered.set()
            self.assertTrue(release.wait(5))
            return original(*args, **kwargs)
        with patch.object(self.runtime._ipc_server, "stop", stop):
            with ThreadPoolExecutor(max_workers=1) as pool:
                closing = pool.submit(self.runtime.close_ipc_session, self.first.session_id)
                try:
                    self.assertTrue(entered.wait(1))
                    with self.assertRaisesRegex(RuntimeError, "shutdown is still in progress"):
                        self.runtime.open_ipc_session((3,))
                finally:
                    release.set()
                closing.result(timeout=2)
        third = self.runtime.open_ipc_session((3,))
        self.runtime.close_ipc_session(third.session_id)


class IndiIsolationTests(TestCase):
    def test_unowned_provisioning_never_cycles_protected_driver_or_transport(self):
        from types import SimpleNamespace
        protected_path = "/dev/serial/by-id/owned"
        free_path = "/dev/serial/by-id/free"
        devices = {name: {"DRIVER_INFO": {"DRIVER_INTERFACE": "1"},
                          "CONNECTION": {"CONNECT": "Off"}}
                   for name in ("Owned", "Free")}
        with TemporaryDirectory() as td:
            manager = IndiDeviceManager(client=SimpleNamespace(get_all_devices=lambda: devices),
                                        bindings_file=Path(td) / "bindings.json")
            with patch.object(manager, "_load_mount_bindings", return_value={"Owned": protected_path}), \
                    patch.object(manager, "_load_reconnect_required", return_value={"Owned"}), \
                    patch.object(manager, "_serial_candidates", return_value=[protected_path, free_path]), \
                    patch.object(manager, "_probe_mount_transport", return_value=True) as probe, \
                    patch.object(manager, "_reconnect_mount_transport") as reconnect:
                manager.provision_unowned_mounts(protected_devices={"Owned"})
            self.assertEqual(probe.call_args.args, ("Free", free_path))
            self.assertEqual(probe.call_count, 1)
            reconnect.assert_not_called()


class OperatorIsolationTests(TestCase):
    def test_stop_other_rig_and_cancel_pending_admission(self):
        entered, release = Event(), Event()
        stopped = []

        class Trigger:
            def is_active_or_starting(self, rig_id):
                return False

            def stop(self, rig_id, force=False):
                stopped.append(rig_id)
                return {"status": "stopped", "rig_id": rig_id}

            def start_totality_only(self, *, rig_id, _admission_cancelled):
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test admission timed out")
                if _admission_cancelled():
                    raise TriggerValidationError("cancelled", "TRIGGER_START_CANCELLED")
                return "started"

        operator = TriggerOperator(Trigger(), lambda *args, **kwargs: None)
        import time
        operator._reservations[2] = {"token": "test", "override": True,
                                     "cancelled": False, "expires": time.monotonic() + 60}
        payload = {"rig_id": 2, "token": "test"}
        with ThreadPoolExecutor(max_workers=2) as pool:
            commit = pool.submit(operator.commit, payload)
            try:
                self.assertTrue(entered.wait(1))
                self.assertEqual(pool.submit(operator.stop, 1).result(timeout=1)["status"], "stopped")
                self.assertEqual(pool.submit(operator.stop, 2).result(timeout=1)["status"], "stopping")
                self.assertEqual(stopped, [1, 2])
                self.assertEqual(operator.release(payload)["status"], "busy")
            finally:
                release.set()
            with self.assertRaises(TriggerValidationError):
                commit.result(timeout=1)
        operator.release(payload)
        self.assertNotIn(2, operator._reservations)


class TriggerServiceIsolationTests(TestCase):
    def test_slow_start_validation_does_not_block_stop_or_idle_guard(self):
        from backend.runtime_interlock import TriggerActiveError
        from backend.state_store import StateStore
        from backend.trigger_service import TriggerService

        entered, release = Event(), Event()
        with TemporaryDirectory() as td:
            root = Path(td)
            service = TriggerService(StateStore(root / "state.json"),
                                     root / "scripts" / "trigger.py",
                                     root / "today.json", root / "configs",
                                     lambda *args, **kw: None, lambda *args: None)

            def validate(**kwargs):
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test validation timed out")
                raise TriggerValidationError("test rejected", "TEST_FAILURE")

            with patch.object(service, "validate_start", validate), \
                    ThreadPoolExecutor(max_workers=2) as pool:
                starting = pool.submit(service.start, rig_id=2, simulate=True)
                try:
                    self.assertTrue(entered.wait(1))
                    self.assertTrue(pool.submit(service.is_active_or_starting, 2).result(timeout=1))
                    self.assertEqual(pool.submit(service.stop, 1).result(timeout=1)["status"], "not_running")
                    self.assertEqual(pool.submit(service.stop, 2).result(timeout=1)["status"], "stopping")
                    self.assertTrue(service._cancel_start_requested_by_rig[2])
                    with self.assertRaises(TriggerActiveError):
                        service.run_camera_diagnostic(lambda: self.fail("diagnostic admitted during START"))
                    self.assertFalse(service.start(rig_id=2, simulate=True))
                finally:
                    release.set()
                with self.assertRaises(TriggerValidationError):
                    starting.result(timeout=1)
            self.assertFalse(service.is_active_or_starting(2))
            self.assertFalse(service._stopping_by_rig[2])
