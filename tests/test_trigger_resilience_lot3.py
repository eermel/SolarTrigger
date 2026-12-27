"""Lot 3 regression tests without hardware, Flask, or AF_UNIX sockets."""
from pathlib import Path
import io
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from backend.camera_ipc_server import CameraIpcServer
from backend.eclipse_audio import EclipseAudioSupervisor
from backend.state_store import StateStore
from backend.trigger_capture_health import CaptureHealth, decode_health, incomplete, merge_health
from backend.trigger_heartbeat import HeartbeatSupervisor, HeartbeatEmitter
from backend.trigger_run_journal import TriggerRunJournal
from backend.trigger_service import TriggerService


class _Completed:
    def __init__(self, stdout, returncode=0):
        self.stdout = io.StringIO(stdout)
        self.returncode = returncode

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


class _Hung:
    def __init__(self):
        self.returncode = None
        self.killed = threading.Event()

    def poll(self):
        return self.returncode

    def kill(self):
        self.returncode = -9
        self.killed.set()

    def wait(self, timeout=None):
        return self.returncode


class TestTriggerResilienceLot3(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_capture_health_partial_error_and_deadline(self):
        messages = []
        health = CaptureHealth(messages.append)
        health.capture(3, 3)
        health.capture(1, 3)
        health.capture(0, 3, deadline=True)
        health.skipped(2)
        health.publish(final=True)
        last = decode_health(messages[-1])
        self.assertEqual(last["confirmed_frames"], 4)
        self.assertEqual(last["capture_errors"], 1)
        self.assertEqual(last["missed_captures"], 3)
        self.assertEqual(last["missed_frames"], 2)
        self.assertEqual(last["deadline_omitted_frames"], 3)
        self.assertEqual(last["deadline_truncations"], 1)
        self.assertTrue(last["final"])
        self.assertIsNotNone(last["last_capture_utc"])
        self.assertTrue(incomplete(last))

    def test_deadline_truncation_not_a_camera_error(self):
        health = CaptureHealth(lambda _line: None)
        health.capture(2, 3, deadline=True)
        self.assertFalse(incomplete(health.state))
        self.assertEqual(health.state["capture_errors"], 0)

    def test_camera_failures_can_recover_without_erasing_history(self):
        health = CaptureHealth(lambda _line: None)
        health.capture(0, 3)
        health.error("camera disconnected", missed=1)
        self.assertEqual(health.state["capture_health"], "camera_unavailable")
        health.capture(3, 3)
        self.assertEqual(health.state["capture_health"], "running")
        self.assertEqual(health.state["consecutive_failures"], 0)
        self.assertTrue(incomplete(health.state))
        new = CaptureHealth(lambda _line: None)
        new.capture(2, 2)
        merged = merge_health(health.state, new.state)
        self.assertEqual(merged["confirmed_frames"], 5)
        self.assertEqual(merged["capture_errors"], 2)

    def test_stop_deadline_does_not_extend_on_repeated_heartbeats(self):
        read_fd, write_fd = os.pipe()
        proc = _Hung()
        stopping = threading.Event()
        with patch("backend.trigger_heartbeat.STOP_SHUTDOWN_GRACE_S", 0.02):
            supervisor = HeartbeatSupervisor(
                read_fd=read_fd, proc=proc, timeout_s=0.15,
                manual_stop_fn=stopping.is_set,
            ).start()
            emitter = HeartbeatEmitter(write_fd)
            try:
                emitter.pulse("capture.begin", timeout_s=0.22)
                deadline = time.monotonic() + 1
                while supervisor.snapshot()[0] != "capture.begin" and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertEqual(supervisor.snapshot()[0], "capture.begin")
                stopping.set()
                started = time.monotonic()
                deadline = started + 0.18
                while supervisor._stop_deadline is None and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertIsNotNone(supervisor._stop_deadline)
                # More pulses cannot extend the already admitted budget forever.
                while not proc.killed.is_set() and time.monotonic() - started < 1:
                    time.sleep(0.025)
                    emitter.pulse("wait")
                self.assertTrue(proc.killed.is_set())
                self.assertGreaterEqual(time.monotonic() - started, 0.12)
                self.assertTrue(supervisor.stop_escalated)
                self.assertFalse(supervisor.timed_out)
            finally:
                emitter.close()
                supervisor.stop()

    def test_watchdog_recovery_requires_safe_stage_and_future_window(self):
        service = self._service()
        args = dict(rig_id=1, totality_only=False, recovery_attempt=0,
                    heartbeat_timed_out=True, recovery_window_open=True)
        self.assertTrue(service._child_recovery_safe(last_stage="wait", **args))
        self.assertFalse(service._child_recovery_safe(last_stage="capture.begin", **args))
        self.assertTrue(service._child_recovery_safe(last_stage="capture.begin", **dict(args, lease_verified=True)))
        self.assertFalse(service._child_recovery_safe(last_stage="capture.prepare.begin", **args))
        self.assertFalse(service._child_recovery_safe(last_stage="wait", **dict(args, recovery_window_open=False)))
        self.assertFalse(service._child_recovery_safe(last_stage="wait", **dict(args, recovery_attempt=1)))

    def _service(self):
        script = self.root / "scripts" / "eclipse_trigger.py"
        script.parent.mkdir(exist_ok=True)
        script.touch()
        service = TriggerService(StateStore(self.root / "state.json"), script,
                                 self.root / "today.json", self.root,
                                 lambda *_args, **_kw: None, lambda *_args: None)
        for rig_id in (1, 2):
            for name, mapping in (
                ("circ", service._active_circumstances_paths),
                ("photo", service._active_photo_paths),
                ("expo", service._active_exposure_opt_paths),
            ):
                path = self.root / f"{name}.json"
                path.write_text("{}")
                mapping[rig_id] = path
            service._starting_by_rig[rig_id] = True
        return service

    def _run_health(self, service, health, rig_id=1, stop=False):
        messages = []
        health.log = messages.append
        health.publish(final=True)
        proc = _Completed("\n".join(messages) + "\n")
        if stop:
            def wait(timeout=None):
                service._manual_stop_requested_by_rig[rig_id] = True
                return 0
            proc.wait = wait
        with patch("backend.trigger_service.subprocess.Popen", return_value=proc):
            service._run(rig_id=rig_id)
        return service.state.snapshot("trigger")["rigs"][str(rig_id)]

    def test_natural_zero_capture_cannot_be_reported_as_success(self):
        service = self._service()
        state = self._run_health(service, CaptureHealth(lambda _line: None))
        self.assertEqual(state["failure_code"], "CAPTURE_INCOMPLETE")
        self.assertEqual(state["capture_health"]["capture_health"], "finished_with_errors")
        self.assertEqual(state["frames_reported"], 0)
        self.assertFalse(state["running"])

    def test_intentional_stop_before_first_photo_is_not_capture_failure(self):
        service = self._service()
        state = self._run_health(service, CaptureHealth(lambda _line: None), stop=True)
        self.assertEqual(state["phase"], "idle")
        self.assertEqual(state["capture_health"]["capture_health"], "stopped")
        self.assertNotIn("failure_code", state)

    def test_finished_with_errors_even_when_later_captures_succeed(self):
        service = self._service()
        health = CaptureHealth(lambda _line: None)
        health.error("camera disconnected", missed=1)
        health.capture(3, 3)
        state = self._run_health(service, health)
        self.assertEqual(state["frames_reported"], 3)
        self.assertEqual(state["failure_code"], "CAPTURE_INCOMPLETE")

    def test_active_revoked_ipc_request_blocks_only_its_scope(self):
        class Runtime:
            def get_for_rig(self, rig_id):
                return None

        server = CameraIpcServer(Runtime(), endpoint_dir=self.root)
        session = server.activate_session("lease-one", rig_ids=[1])
        entered, release = threading.Event(), threading.Event()

        def dispatch(*args):
            entered.set()
            release.wait(2)
            return {}

        with patch.object(server, "_dispatch_validated", side_effect=dispatch):
            worker = threading.Thread(target=server.handle_request,
                                      args=({"operation": "ping", "session_id": session},))
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertFalse(server.revoke_session(session))
                self.assertTrue(server.has_inflight_scope([1]))
                self.assertFalse(server.has_inflight_scope([2]))
            finally:
                release.set()
                worker.join(2)
            self.assertFalse(server.has_inflight_scope([1]))

    def test_audio_announcer_has_one_timeline_owner_no_rig_dependency(self):
        audio = EclipseAudioSupervisor(lambda *_args: None, lambda *_args: None)
        circ, photo = self.root / "circ.json", self.root / "photo.json"
        circ.write_text("{}")
        photo.write_text("{}")
        started, stopped = threading.Event(), threading.Event()

        def run(*args):
            started.set()
            args[-1].wait(2)
            stopped.set()

        with patch.object(audio, "_run", side_effect=run):
            self.assertTrue(audio.arm(circ, photo))
            self.assertTrue(started.wait(1))
            self.assertFalse(audio.arm(circ, photo))
            self.assertFalse(stopped.is_set())
            audio.stop()
            self.assertTrue(stopped.wait(1))

    def test_rig2_arms_managed_audio_without_rig1(self):
        service = self._service()
        calls = []
        class Audio:
            def arm(self, *args, **kwargs):
                calls.append("arm")
            def stop(self):
                calls.append("stop")
        service.audio_supervisor = Audio()
        health = CaptureHealth(lambda _line: None)
        health.capture(1, 1)
        state = self._run_health(service, health, rig_id=2)
        self.assertEqual(state["frames_reported"], 1)
        self.assertEqual(calls, ["arm"])
        service.stop_global_audio()
        self.assertEqual(calls, ["arm", "stop"])

    def test_stop_intent_is_durable_and_cannot_be_recovered(self):
        journal = TriggerRunJournal(self.root / "journal.json", boot_id_fn=lambda: "test-boot")
        entry = journal.begin_run(rig_id=1, mode="real", selected={})
        self.assertIsNotNone(journal.note_stop_intent(rig_id=1, run_id=entry["run_id"]))
        restored = TriggerRunJournal(self.root / "journal.json", boot_id_fn=lambda: "test-boot")
        self.assertEqual(restored.active_entries(), ())
        self.assertIsNone(restored.note_child_recovery(rig_id=1, run_id=entry["run_id"]))
