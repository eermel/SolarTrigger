"""Regression tests: scoped production override, STOP fences and pending settings."""
import signal
import threading
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from backend.camera_ipc_server import CameraIpcServer, IpcError
from backend.camera_worker_runtime import CameraIpcSession
from backend.phase_trigger import CameraSettingsPending, PhaseRuntime, PhaseSchedule, PhaseWindow
from backend.trigger_operator import TriggerOperator
from backend.trigger_service import TriggerService
from scripts.camera_ipc_client import CameraIpcClient, CameraIpcError
from scripts.fanout_camera_adapter import CameraCaptureStopped, FanoutCameraAdapter


class _Proc:
    def __init__(self, fence=None):
        self.sent = []
        self.signalled = threading.Event()
        self.fence = fence

    def poll(self):
        return None

    def send_signal(self, sig):
        self.sent.append(sig)

    def terminate(self):
        if self.fence is not None:
            assert self.fence.is_set()
        self.sent.append(signal.SIGTERM)
        self.signalled.set()


def _service():
    svc = TriggerService.__new__(TriggerService)
    svc._lock = threading.RLock()
    svc._procs = dict.fromkeys(range(1, 5))
    svc._proc_sessions = {}
    svc._override_procs = {}
    svc._control_ready_procs = {}
    svc._override_requests = set()
    svc._admitted_sessions = {}
    svc._starting_by_rig = dict.fromkeys(range(1, 5), False)
    svc._stopping_by_rig = dict.fromkeys(range(1, 5), False)
    svc._manual_stop_requested_by_rig = dict.fromkeys(range(1, 5), False)
    svc._analysis_suppressed_by_rig = dict.fromkeys(range(1, 5), False)
    svc._cancel_start_requested_by_rig = dict.fromkeys(range(1, 5), False)
    svc._finalizing_by_rig = {}
    svc._run_ids_by_rig = {}
    svc.camera_runtime = SimpleNamespace(is_sony_wifi_rig=lambda rig: rig == 1)
    svc.state = SimpleNamespace(update_trigger_rig=lambda *a: None)
    svc.emit = lambda *a: None
    svc.log = lambda *a, **k: None
    return svc


class OverrideStopRecoveryTests(unittest.TestCase):
    def test_sony_override_requires_exact_production_process(self):
        svc = _service()
        proc = svc._procs[1] = _Proc()
        svc._mark_control_ready(1, proc)
        self.assertFalse(svc.override_totality(1))
        svc._proc_sessions[1] = (proc, CameraIpcSession("socket", "experimental"))
        self.assertFalse(svc.override_totality(1))
        qualified = CameraIpcSession("socket", "production", sony_production=True)
        svc._proc_sessions[1] = (_Proc(), qualified)
        self.assertFalse(svc.override_totality(1))
        svc._proc_sessions[1] = (proc, qualified)
        self.assertTrue(svc.override_totality(1))
        self.assertEqual(proc.sent, [signal.SIGUSR1])
        self.assertIs(svc._override_procs[1], proc)
        svc._stopping_by_rig[1] = True
        self.assertFalse(svc.override_totality(1))

    def test_stop_all_signals_both_before_blocked_publication(self):
        svc = _service()
        for rig in (1, 2):
            fence = threading.Event()
            proc = svc._procs[rig] = _Proc(fence)
            svc._proc_sessions[rig] = (proc, CameraIpcSession("socket", str(rig), stop_event=fence))
        blocked, release = threading.Event(), threading.Event()

        def publish(rig, values):
            if rig == 1:
                blocked.set()
                if not release.wait(5):
                    raise AssertionError("publication did not unblock")

        svc.state.update_trigger_rig = publish
        operator = TriggerOperator(svc, lambda *a, **k: None)
        results = []
        thread = threading.Thread(target=lambda: results.append(operator.stop_all()), daemon=True)
        thread.start()
        try:
            self.assertTrue(blocked.wait(2))
            self.assertTrue(svc._procs[1].signalled.is_set())
            self.assertTrue(svc._procs[2].signalled.wait(2))
        finally:
            release.set()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results[0]["status"], "stopping")

    def test_fence_preserves_inflight_request_and_other_rig(self):
        server = CameraIpcServer(SimpleNamespace(get_for_rig=lambda _rig: None))
        server.require_active_session()
        server.activate_session("a", {1})
        server.activate_session("b", {2})
        event = server.session_stop_event("a")
        entered, release = threading.Event(), threading.Event()
        results = []

        def dispatch(operation, params, session, *_):
            if session == "a":
                entered.set()
                if not release.wait(5):
                    raise AssertionError("request not released")
            return session

        def request(session, rig):
            return server.handle_request({"session_id": session, "operation": "trigger_prepared",
                                          "params": {"rig_id": rig, "token_id": "token"}})

        with patch.object(server, "_dispatch_validated", side_effect=dispatch):
            thread = threading.Thread(target=lambda: results.append(request("a", 1)), daemon=True)
            thread.start()
            try:
                self.assertTrue(entered.wait(2))
                event.set()
                with self.assertRaises(IpcError) as err:
                    request("a", 1)
                self.assertEqual(err.exception.code, "STOP_REQUESTED")
                self.assertEqual(request("b", 2), "b")
                self.assertTrue(thread.is_alive())
            finally:
                release.set()
                thread.join(2)
            self.assertEqual(results, ["a"])
        self.assertTrue(server.revoke_session("a"))
        server.activate_session("a", {1})
        self.assertFalse(server.session_stop_event("a").is_set())

    def test_pending_initialization_keeps_type_and_deduplicates_log(self):
        logs = []
        client = CameraIpcClient("unused", "session", log_fn=logs.append)
        class _Client:
            def list_active_camera_rigs(self):
                return {"rig_ids": [1]}
            def initialize(self, rig_id, **kwargs):
                client._fail("BUSY", "camera.initialize", "busy", rig_id=rig_id,
                             initialization_pending=kwargs.get("allow_initialization_pending", False))
        adapter = FanoutCameraAdapter(_Client(), log_fn=logs.append)
        self.addCleanup(adapter.close)
        for _ in range(3):
            with self.assertRaises(CameraSettingsPending):
                adapter.initialize(allow_initialization_pending=True)
        self.assertEqual(len(logs), 1)
        self.assertIn("initialization in progress", logs[0])
        with self.assertRaises(RuntimeError) as error:
            adapter.initialize()
        self.assertNotIsInstance(error.exception, CameraSettingsPending)
        self.assertIn("CAMERA_IPC_ERROR", logs[-1])

    def test_pending_settings_never_admit_photo_or_count_continuous_poll_as_error(self):
        start = datetime(2026, 12, 27, tzinfo=timezone.utc)
        now = [start]
        window = PhaseWindow("totality", "totality", start, start + timedelta(seconds=8), 0)
        schedule = PhaseSchedule(start, window.end, start, (window,))
        captures, errors, missed = [], [], []
        def reconcile(_):
            if now[0] < start + timedelta(seconds=3):
                raise CameraSettingsPending("BUSY")
        def capture(_, when):
            captures.append(when)
            now[0] = window.end
        PhaseRuntime(schedule, now=lambda: now[0], wait_until=lambda t: now.__setitem__(0, t),
                     enter_phase=reconcile, reconcile_phase=reconcile, capture=capture,
                     log_error=errors.append, reserve_future_target=True,
                     missed_settings=lambda: missed.append(1)).run()
        self.assertEqual(errors, [])
        self.assertEqual(missed, [])
        self.assertEqual(captures, [start + timedelta(seconds=3)])

    def test_stop_rejection_is_not_a_camera_failure(self):
        logs = []
        client = CameraIpcClient("unused", "session", log_fn=logs.append)
        with self.assertRaises(CameraIpcError) as error:
            client._fail("STOP_REQUESTED", "trigger_prepared", "stopped", rig_id=1)
        from concurrent.futures import Future
        future = Future()
        future.set_exception(error.exception)
        adapter = FanoutCameraAdapter(client, log_fn=logs.append)
        self.addCleanup(adapter.close)
        with self.assertRaises(CameraCaptureStopped):
            adapter._collect("trigger_prepared", {1: future})
        self.assertEqual(len(logs), 1)
        self.assertIn("admission stopped", logs[0])


if __name__ == "__main__":
    unittest.main()
