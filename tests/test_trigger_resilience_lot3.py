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
from backend.runtime_daemon import RuntimeController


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

    def _run_health(self, service, health, rig_id=1, stop=False, *, final=True, returncode=0, **run_kwargs):
        messages = []
        health.log = messages.append
        health.publish(final=final)
        proc = _Completed("\n".join(messages) + "\n", returncode=returncode)
        if stop:
            def wait(timeout=None):
                service._manual_stop_requested_by_rig[rig_id] = True
                return 0
            proc.wait = wait
        with patch("backend.trigger_service.subprocess.Popen", return_value=proc):
            service._run(rig_id=rig_id, **run_kwargs)
        return service.state.snapshot("trigger")["rigs"][str(rig_id)]

    def test_natural_zero_capture_cannot_be_reported_as_success(self):
        service = self._service()
        alerts = []
        service.failure_alert_fn = lambda *args: alerts.append(args)
        state = self._run_health(service, CaptureHealth(lambda _line: None))
        self.assertEqual(state["failure_code"], "CAPTURE_INCOMPLETE")
        self.assertEqual(len(alerts), 1)
        self.assertEqual(state["capture_health"]["capture_health"], "finished_with_errors")
        self.assertEqual(state["frames_reported"], 0)
        self.assertFalse(state["running"])

    def test_intentional_stop_before_first_photo_is_not_capture_failure(self):
        service = self._service()
        state = self._run_health(service, CaptureHealth(lambda _line: None), stop=True)
        self.assertEqual(state["phase"], "idle")
        self.assertEqual(state["capture_health"]["capture_health"], "stopped")
        self.assertNotIn("failure_code", state)

    def test_completed_with_warnings_when_later_captures_succeed(self):
        service = self._service()
        alerts, events, logs = [], [], []
        service.failure_alert_fn = lambda *args: alerts.append(args)
        service.emit = lambda *args: events.append(args)
        service.log = lambda *args, **kwargs: logs.append(args)
        service.run_journal = TriggerRunJournal(self.root / "journal.json")
        entry = service.run_journal.begin_run(rig_id=1, mode="real", selected={})
        health = CaptureHealth(lambda _line: None)
        health.error("camera disconnected", missed=1)
        health.capture(3, 3)
        state = self._run_health(service, health, run_id=entry["run_id"])
        self.assertEqual(state["frames_reported"], 3)
        self.assertEqual(state["phase"], "idle")
        self.assertFalse(state["running"])
        self.assertNotIn("failure_code", state)
        self.assertEqual(state["capture_health"]["capture_health"], "completed_with_warnings")
        self.assertEqual(state["capture_health"]["capture_errors"], 1)
        self.assertEqual(state["capture_health"]["missed_captures"], 1)
        self.assertEqual(alerts, [])
        self.assertFalse(any(event[0] == "trigger_failure" for event in events))
        self.assertTrue(any("Sequence completed with warnings" in args[0]
                            and args[1] == "warning" for args in logs))
        saved = service.run_journal.snapshot()["rigs"]["1"]
        self.assertEqual(saved["status"], "completed")
        self.assertIn("1 errors, 1 missed groups", saved["detail"])
        self.assertEqual(service.run_journal.active_entries(), ())
        self.assertEqual(service.run_journal.failed_entries(), ())

    def test_completed_with_warnings_after_scheduler_recovery(self):
        service = self._service()
        alerts = []
        service.failure_alert_fn = lambda *args: alerts.append(args)
        first = CaptureHealth(lambda _line: None)
        first.capture(14, 14)
        service.state.update_trigger_rig(1, {"capture_health": first.state})
        health = CaptureHealth(lambda _line: None)
        health.capture(14, 14)
        state = self._run_health(service, health, recovery_attempt=1)
        self.assertEqual(state["frames_reported"], 28)
        self.assertEqual(state["capture_health"]["scheduler_recoveries"], 1)
        self.assertEqual(state["capture_health"]["capture_health"], "completed_with_warnings")
        self.assertEqual(state["phase"], "idle")
        self.assertNotIn("failure_code", state)
        self.assertEqual(alerts, [])

    def test_clean_completion_has_no_warning_or_alarm(self):
        service = self._service()
        alerts = []
        service.failure_alert_fn = lambda *args: alerts.append(args)
        health = CaptureHealth(lambda _line: None)
        health.capture(3, 3)
        state = self._run_health(service, health)
        self.assertEqual(state["capture_health"]["capture_health"], "finished")
        self.assertNotIn("failure_code", state)
        self.assertEqual(alerts, [])

    def test_nonzero_exit_with_photos_still_fails_and_alarms(self):
        service = self._service()
        alerts = []
        service.failure_alert_fn = lambda *args: alerts.append(args)
        health = CaptureHealth(lambda _line: None)
        health.capture(3, 3)
        state = self._run_health(service, health, returncode=1)
        self.assertEqual(state["phase"], "failed")
        self.assertEqual(state["failure_code"], "CHILD_EXIT")
        self.assertEqual(len(alerts), 1)

    def test_missing_final_telemetry_with_photos_still_fails_and_alarms(self):
        service = self._service()
        service.audio_supervisor = EclipseAudioSupervisor(lambda *_args: None, lambda *_args: None)
        self.addCleanup(service.audio_supervisor.stop)
        alerts = []
        service.failure_alert_fn = lambda *args: alerts.append(args)
        health = CaptureHealth(lambda _line: None)
        health.capture(3, 3)
        state = self._run_health(service, health, final=False)
        self.assertEqual(state["failure_code"], "CAPTURE_TELEMETRY_INCOMPLETE")
        self.assertEqual(len(alerts), 1)

    def test_failure_alarm_coalesces_queued_and_playing_requests(self):
        controller = object.__new__(RuntimeController)
        controller._failure_audio_lock = threading.Lock()
        controller._failure_alarm_active = threading.Lock()
        controller._ensure_runtime_audio = lambda: None
        controller._runtime_audio_log = lambda *_args: None
        queued, played, concurrent = [], [], []

        class DeferredThread:
            def __init__(self, *, target, **_kwargs):
                self.target = target
            def start(self):
                queued.append(self.target)

        def play(filename):
            played.append(filename)
            concurrent.append(controller._trigger_failure_alert(4, "FAILED", "during playback"))

        with patch("backend.runtime_daemon.threading.Thread", DeferredThread), \
             patch("backend.runtime_daemon.audio_service.play", side_effect=play):
            self.assertTrue(controller._trigger_failure_alert(1, "FAILED", "first"))
            self.assertFalse(controller._trigger_failure_alert(2, "FAILED", "queued"))
            self.assertFalse(controller._trigger_failure_alert(3, "FAILED", "queued"))
            self.assertEqual(len(queued), 1)
            queued.pop()()
            self.assertEqual(played, ["contact.wav"] * 3)
            self.assertTrue(controller._trigger_failure_alert(2, "FAILED", "later"))
            queued.pop()()
            self.assertEqual(played, ["contact.wav"] * 6)
            self.assertEqual(concurrent, [False] * 6)

    def test_alarm_admission_released_if_thread_cannot_start(self):
        controller = object.__new__(RuntimeController)
        controller._failure_alarm_active = threading.Lock()
        with patch("backend.runtime_daemon.threading.Thread", side_effect=RuntimeError("thread unavailable")):
            with self.assertRaises(RuntimeError):
                controller._trigger_failure_alert(1, "FAILED", "first")
        self.assertFalse(controller._failure_alarm_active.locked())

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
