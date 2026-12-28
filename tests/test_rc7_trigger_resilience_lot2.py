"""Atomic capture progress, cooperative interruption and lease isolation."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import threading
import time
from types import SimpleNamespace

import pytest

from backend.capture_control import (
    CaptureControl, CaptureFence, capture_control_scope, profile_group_timeout_s,
)
from backend.camera_process_worker import ProcessCameraWorker
from backend.generic_worker import WorkerTimeoutError
from backend.camera_ipc_server import IpcError
from plugins.camera.base import CaptureResult
from plugins.camera.profile import ProfilePlugin
from services.camera_service import PreparedCapture
from test_camera_ipc_server_protocol import FakeWorker, make_server, request
from test_sony_wifi_execution import MODEL, capabilities, intent
from backend.sony_wifi_execution import SonyQualificationExecutor


def _progress_child(conn, rig_id, camera_entry, clock_spec, call_timeout_s):
    from backend import camera_process_worker
    conn.send({"kind": "ready"})
    while True:
        job = conn.recv()
        if job["operation"] == "__stop__":
            return
        if job["operation"] == "read_info":
            conn.send({"kind": "result", "value": "alive"})
            continue
        conn.send({"kind": "capture_progress", "stage": "begin", "index": 1,
                   "timeout_s": .3 if camera_entry["model"] == "HANG" else 3})
        if camera_entry["model"] == "HANG":
            # Invalid duplicate messages must not keep this call alive.
            while True:
                time.sleep(.02)
                conn.send({"kind": "capture_progress", "stage": "begin", "index": 1,
                           "timeout_s": 30})
        while not camera_process_worker._child_capture_cancel.value:
            time.sleep(.005)
        # Simulate completion of the already admitted photo, not an abort.
        time.sleep(.05)
        conn.send({"kind": "capture_progress", "stage": "end", "index": 1,
                   "timeout_s": None})
        conn.send({"kind": "result", "value": CaptureResult(1, 4, "interrupted")})


@pytest.mark.parametrize("model", ["HANG", "STOP"])
def test_real_process_group_watchdog_and_fence(model):
    worker = ProcessCameraWorker(rig_id=1, call_timeout_s=8,
                                 process_target=_progress_child, log_fn=lambda _: None)
    worker.configure_camera({"backend": "gphoto2", "model": model})
    worker._transport_grace_s = .1
    worker.start()
    prepared = PreparedCapture("token", 20, [1] * 4, 4, "fake")
    fence = CaptureFence()
    generation = worker.generation
    try:
        start = time.monotonic()
        if model == "HANG":
            with pytest.raises(WorkerTimeoutError):
                worker.trigger_prepared(prepared, capture_fences=(fence,))
            assert time.monotonic() - start < 3
            assert not worker.running
            assert worker.generation == generation
            assert worker.read_info() == "alive"
            assert worker.generation == generation + 1
        else:
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(worker.trigger_prepared, prepared, capture_fences=(fence,))
                time.sleep(.15)
                fence.set()
                result = future.result(timeout=2)
            assert (result.frames, result.planned, result.detail) == (1, 4, "interrupted")
            assert worker.generation == generation and worker.running
            assert worker.read_info() == "alive"
    finally:
        worker.stop()


def test_usb_early_rearm_finishes_tail_before_preemption(monkeypatch):
    plugin = ProfilePlugin.__new__(ProfilePlugin)
    plugin._effective_capture_group = tuple
    plugin._rearm_release_allowed_before_group = lambda group: True
    events, calls = [], []
    fence = CaptureFence()
    plugin.set_parameter = lambda *args: calls.append(args)
    def photo(operation, *, release_after_rearm=False):
        calls.append(("photo", release_after_rearm))
        fence.set()
        return CaptureResult(1, 1)
    plugin.execute_photo = photo
    groups = [
        {"action": "set", "parameter": "shutterspeed", "value": "1/500", "duration_ms": 100},
        {"action": "trigger_capture", "duration_ms": 150},
        {"action": "set", "parameter": "shutterspeed", "value": "1/250", "duration_ms": 100},
        {"action": "trigger_capture", "duration_ms": 150},
    ]
    control = CaptureControl(fence.is_set, lambda *event: events.append(event))
    prepared = SimpleNamespace(token=("profile", groups), planned_count=2, target_time=None)
    start = time.monotonic()
    with capture_control_scope(control):
        result = plugin.trigger_prepared(prepared)
    assert time.monotonic() - start >= .14
    assert calls == [("shutterspeed", "1/500"), ("photo", True)]
    assert events == [("begin", 1, 5.), ("end", 1, None)]
    assert (result.frames, result.planned, result.detail) == (1, 2, "interrupted")
    assert profile_group_timeout_s(10) == 17


def test_sony_native_group_finishes_but_later_groups_not_admitted():
    fence, events, calls = CaptureFence(), [], []
    def execute(group, identity, **kwargs):
        calls.append(group)
        fence.set()
        return dict(identity=identity, prepare_ms=100, photo_ms=100,
                    over_budget=False)
    executor = SonyQualificationExecutor(SimpleNamespace(execute_qualified_group=execute),
                                         "mac", "test")
    executor._active = (MODEL, capabilities(), {})
    executor._iso, executor._aperture = 100, 0
    prepared = executor.prepare_capture(intent(["1/250", "1/500", "1/1000"]))
    control = CaptureControl(fence.is_set, lambda *event: events.append(event))
    with capture_control_scope(control):
        result = executor.trigger_prepared(prepared)
    assert len(calls) == 1
    assert (result.frames, result.planned, result.detail) == (1, 3, "interrupted")
    assert [event[:2] for event in events] == [("begin", 1), ("end", 1)]


def test_stop_and_override_are_scoped_to_exact_lease(tmp_path):
    class Worker(FakeWorker):
        supports_capture_fences = True
        def trigger_prepared(self, prepared, deadline=None, capture_fences=()):
            self.fences = capture_fences
            return CaptureResult(1, 1)
    worker = Worker()
    server = make_server(tmp_path, {1: worker, 2: Worker()})
    sid = server.activate_session("one", [1])
    other = server.activate_session("two", [2])
    stop = server.session_stop_event(sid)
    override = server.session_override_event(sid)
    def prepare(origin):
        return request(server, "prepare_capture", {"rig_id": 1, "intent": {
            "shutter_min": None, "shutter_max": None, "step_ev": None,
            "speeds": ["1/100"], "phase": "totality", "target_time": datetime.now(timezone.utc).isoformat(),
            "deadline": None, "overflow_policy": None, "origin": origin}}, sid)
    def trigger(prepared):
        return request(server, "trigger_prepared", {"rig_id": 1, "token_id": prepared["token_id"]}, sid)
    normal = prepare("scheduler")
    override.set()
    with pytest.raises(IpcError) as failure:
        trigger(normal)
    assert failure.value.code == "CAPTURE_PREEMPTED"
    with pytest.raises(IpcError) as failure:
        prepare("scheduler")
    assert failure.value.code == "CAPTURE_PREEMPTED"
    emergency = prepare("emergency_totality")
    assert trigger(emergency)["frames"] == 1
    assert worker.fences == (stop,)
    assert not server.session_override_event(other).is_set()
    emergency = prepare("emergency_totality")
    stop.set()
    with pytest.raises(IpcError) as failure:
        trigger(emergency)
    assert failure.value.code == "STOP_REQUESTED"
    assert not server.session_stop_event(other).is_set()


def test_override_service_sets_only_accepted_lease_fence(tmp_path):
    from test_rc7_trigger_resilience_lot1 import _service
    service = _service(tmp_path)
    fence, other = CaptureFence(), CaptureFence()
    proc = SimpleNamespace(poll=lambda: None)
    service._procs[1] = proc
    service._proc_sessions[1] = (proc, SimpleNamespace(override_event=fence))
    service._proc_sessions[2] = (object(), SimpleNamespace(override_event=other))
    assert service.override_totality(1)
    assert fence.is_set() and not other.is_set()


def test_emergency_stop_before_first_group_is_not_capture_failure():
    from backend.trigger_capture_health import CaptureHealth
    from scripts.eclipse_trigger import run_emergency_totality
    stopped = threading.Event()
    health = CaptureHealth(lambda _: None)
    class Camera:
        def initialize(self, **kwargs):
            return True
        def prepare_capture(self, intent):
            return SimpleNamespace(estimated_total_s=1)
        def trigger_prepared(self, prepared, deadline=None):
            stopped.set()
            return CaptureResult(0, 4, "interrupted")
    stats = run_emergency_totality(
        Camera(), {"phases": {"totality": {"speeds": ["1/100"], "interval_s": 0}}},
        {"rig_id": 1, "photo": {}}, stopped, log_fn=lambda _: None,
        capture_health=health)
    assert stats == {"errors": 0, "photos": 0}
    assert health.state["capture_errors"] == health.state["missed_captures"] == 0
