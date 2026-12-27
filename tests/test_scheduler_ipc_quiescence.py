"""Scheduler progress is independent from a hardware command's hard timeout."""
import os
import threading
import time
import unittest
from unittest.mock import patch

from backend.camera_ipc_server import CameraIpcServer
from backend.camera_worker_runtime import CameraWorkerRuntime
from backend.trigger_heartbeat import HeartbeatEmitter, HeartbeatSupervisor


class _Runtime:
    def get_for_rig(self, _rig):
        return None


class _Proc:
    def __init__(self):
        self.returncode = None
        self.killed = threading.Event()

    def poll(self):
        return self.returncode

    def terminate(self):
        self.kill()

    def kill(self):
        self.returncode = -9
        self.killed.set()

    def wait(self, timeout=None):
        return self.returncode


def _until(predicate, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("condition not reached")


class SchedulerIpcQuiescenceTests(unittest.TestCase):
    def setUp(self):
        self.server = CameraIpcServer(_Runtime())
        self.server.require_active_session()
        self.server.activate_session("rig-one", {1})
        self.server.activate_session("rig-two", {2})

    def _hold_request(self, session, rig):
        entered = threading.Event()
        release = threading.Event()
        errors = []

        def dispatch(*args):
            entered.set()
            if not release.wait(5):
                raise AssertionError("test request did not release")
            return True

        # No sockets or real camera needed: same admission/finally path.
        patcher = patch.object(self.server, "_dispatch_validated", side_effect=dispatch)
        patcher.start()
        self.addCleanup(patcher.stop)

        def request():
            try:
                self.server.handle_request({
                    "session_id": session,
                    "operation": "camera.initialize",
                    "params": {"rig_id": rig},
                })
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=request, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(2))
        return release, thread, errors

    def _supervisor(self, observer, stage="capture.begin",
                    manual_stop_fn=lambda: False, budget=60.0):
        read_fd, write_fd = os.pipe()
        proc = _Proc()
        logs = []
        patcher = patch("backend.trigger_heartbeat.IPC_IDLE_GRACE_S", 0.12)
        patcher.start()
        self.addCleanup(patcher.stop)
        supervisor = HeartbeatSupervisor(
            read_fd=read_fd, proc=proc, timeout_s=60.0,
            ipc_idle_since_fn=observer, manual_stop_fn=manual_stop_fn,
            log_fn=logs.append,
        ).start()
        emitter = HeartbeatEmitter(write_fd)
        # Close writer before joining the blocking pipe reader.
        self.addCleanup(supervisor.stop)
        self.addCleanup(emitter.close)
        emitter.pulse(stage, timeout_s=budget)
        _until(lambda: supervisor.snapshot()[0] == stage)
        return supervisor, proc, emitter, logs

    def test_idle_lease_and_active_other_rig_are_independent(self):
        before = self.server.session_idle_since("rig-one")
        self.assertIsInstance(before, float)
        release, thread, errors = self._hold_request("rig-two", 2)
        self.assertIsNone(self.server.session_idle_since("rig-two"))
        self.assertEqual(self.server.session_idle_since("rig-one"), before)
        supervisor, proc, _, logs = self._supervisor(
            lambda: self.server.session_idle_since("rig-one"))
        self.assertTrue(proc.killed.wait(2.5))
        _until(lambda: bool(logs))
        self.assertTrue(supervisor.timed_out)
        self.assertIn("IPC idle for", logs[0])
        self.assertIsNone(self.server.session_idle_since("rig-two"))
        release.set()
        thread.join(2)
        self.assertEqual(errors, [])

    def test_slow_camera_call_not_interrupted_and_completion_starts_grace(self):
        release, thread, errors = self._hold_request("rig-one", 1)
        supervisor, proc, _, logs = self._supervisor(
            lambda: self.server.session_idle_since("rig-one"))
        self.assertFalse(proc.killed.wait(1.25))  # longer than idle grace
        release.set()
        thread.join(2)
        self.assertEqual(errors, [])
        idle_since = self.server.session_idle_since("rig-one")
        self.assertIsInstance(idle_since, float)
        self.assertTrue(proc.killed.wait(2.5))
        _until(lambda: bool(logs))
        self.assertGreaterEqual(time.monotonic() - idle_since, 0.12)
        self.assertTrue(supervisor.timed_out)
        self.assertIn("IPC idle for", logs[0])

    def test_healthy_heartbeat_not_killed_after_completed_request(self):
        supervisor, proc, emitter, _ = self._supervisor(
            lambda: self.server.session_idle_since("rig-one"))
        end = time.monotonic() + 0.5
        while time.monotonic() < end:
            emitter.pulse("capture.end")
            emitter.pulse("capture.begin", timeout_s=60.0)
            time.sleep(0.025)
        self.assertFalse(proc.killed.is_set())
        self.assertFalse(supervisor.timed_out)

    def test_unknown_lease_state_does_not_shorten_hard_budget(self):
        supervisor, proc, _, _ = self._supervisor(
            lambda: self.server.session_idle_since("missing"))
        self.assertFalse(proc.killed.wait(1.25))
        self.assertFalse(supervisor.timed_out)

    def test_manual_stop_does_not_use_shorter_idle_deadline(self):
        supervisor, proc, _, _ = self._supervisor(
            lambda: self.server.session_idle_since("rig-one"),
            manual_stop_fn=lambda: True)
        self.assertFalse(proc.killed.wait(1.25))
        self.assertFalse(supervisor.timed_out)
        self.assertFalse(supervisor.stop_escalated)

    def test_old_revoked_request_cannot_publish_into_reused_session(self):
        release, thread, errors = self._hold_request("rig-one", 1)
        self.assertFalse(self.server.revoke_session("rig-one"))
        self.assertIsNone(self.server.session_idle_since("rig-one"))
        self.server.activate_session("rig-one", {1})
        new_idle = self.server.session_idle_since("rig-one")
        release.set()
        thread.join(2)
        self.assertEqual(errors, [])
        self.assertEqual(self.server.session_idle_since("rig-one"), new_idle)

    def test_runtime_observation_is_scoped_and_fails_closed(self):
        runtime = CameraWorkerRuntime()
        runtime._ipc_server = self.server
        runtime._ipc_session_ids.add("rig-one")
        self.assertEqual(runtime.ipc_session_idle_since("rig-one"),
                         self.server.session_idle_since("rig-one"))
        self.assertIsNone(runtime.ipc_session_idle_since("rig-two"))
        runtime._ipc_closing_session_ids.add("rig-one")
        self.assertIsNone(runtime.ipc_session_idle_since("rig-one"))

    def test_hard_timeout_still_applies_with_busy_lease(self):
        release, thread, errors = self._hold_request("rig-one", 1)
        supervisor, proc, _, logs = self._supervisor(
            lambda: self.server.session_idle_since("rig-one"), budget=0.25)
        self.assertTrue(proc.killed.wait(2))
        _until(lambda: bool(logs))
        self.assertTrue(supervisor.timed_out)
        self.assertNotIn("IPC idle for", logs[0])
        release.set()
        thread.join(2)
        self.assertEqual(errors, [])
