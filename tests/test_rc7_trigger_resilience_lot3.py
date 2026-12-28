"""Loss-aware totality recovery. No failed group is replayed."""
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
import time

import pytest

from backend.camera_process_worker import ProcessCameraWorker
from backend.capture_control import CaptureControl, CaptureFence, capture_control_scope
from backend.sony_wifi_execution import SonyQualificationExecutor
from backend.trigger_capture_health import CaptureHealth
from plugins.camera.base import CaptureResult
from plugins.camera.profile import ProfilePlugin
from services.camera_service import CameraService, CaptureIntent, PreparedCapture
from test_sony_wifi_execution import MODEL, capabilities, intent


def _prepared():
    speeds = ["1/1000", "1/250", "1", "4"]
    operations = []
    for speed in speeds:
        operations.extend([
            {"action": "set", "parameter": "shutterspeed", "value": speed, "duration_ms": 10},
            {"action": "trigger_capture", "shutter": speed,
             "physical_views": [speed], "frames": 1, "duration_ms": 20},
        ])
    return PreparedCapture(("profile", operations), .12, [.001, .004, 1., 4.], 4, "fake",
                           [{"shutter": speed, "iso": "100"} for speed in speeds],
                           totality_recovery=True)


def _plugin(calls, *, fail_at=None, fail_stage=None, fence=None):
    plugin = ProfilePlugin.__new__(ProfilePlugin)
    plugin._effective_capture_group = tuple
    plugin._rearm_release_allowed_before_group = lambda group: False
    plugin._known_settings, plugin._writable_cache = {}, {}
    plugin._wake_state_valid = True
    plugin.log = lambda _: None
    def set_parameter(parameter, value):
        calls.append(("SET", value))
        if fail_stage == "SET" and value == fail_at:
            if fence is not None:
                fence.set()
            raise RuntimeError("USB SET failure")
    def photo(operation):
        speed = operation["shutter"]
        calls.append(("PHOTO", speed))
        if fail_stage == "PHOTO" and speed == fail_at:
            if fence is not None:
                fence.set()
            raise RuntimeError("uncertain PHOTO")
        return CaptureResult(1, 1)
    plugin.set_parameter = set_parameter
    plugin.execute_photo = photo
    return plugin


@pytest.mark.parametrize("stage", ["SET", "PHOTO"])
def test_failed_group_is_skipped_and_exact_suffix_survives(stage):
    calls, recovery, counts = [], [], []
    old = _plugin(calls, fail_at="1/250", fail_stage=stage)
    new = _plugin(calls)
    def recover(plugin, *, reconnect):
        recovery.append((plugin, reconnect))
        return new
    control = CaptureControl(lambda: False, lambda *_: None, report_frames=counts.append)
    with capture_control_scope(control):
        result = old.trigger_prepared(_prepared(), recover_group=recover)
    assert (result.frames, result.planned, result.detail) == (3, 4, "partial_failure")
    assert recovery == [(old, True)]
    assert result.recovery_required is False
    assert counts == [1, 2, 3]
    assert [value for action, value in calls if action == "PHOTO"] == (
        ["1/1000", "1/250", "1", "4"] if stage == "PHOTO" else ["1/1000", "1", "4"])
    assert calls.count(("SET", "1/250")) == 1


@pytest.mark.parametrize("stop", [False, True])
def test_second_failure_or_stop_does_not_reconnect_again(stop):
    calls, attempts = [], []
    fence = CaptureFence()
    old = _plugin(calls, fail_at="1/250", fail_stage="SET", fence=fence if stop else None)
    new = _plugin(calls, fail_at="1", fail_stage="SET")
    def recover(plugin, *, reconnect):
        attempts.append(reconnect)
        return new if reconnect else None
    with capture_control_scope(CaptureControl(fence.is_set, lambda *_: None)):
        result = old.trigger_prepared(_prepared(), recover_group=recover)
    assert result.detail == "partial_failure" and result.frames == 1
    assert result.recovery_required is True
    assert attempts == ([False] if stop else [True, False])
    assert ("PHOTO", "4") not in calls


def test_recovery_rechecks_original_phase_deadline(monkeypatch):
    calls, attempts = [], []
    old = _plugin(calls, fail_at="1/250", fail_stage="SET")
    new = _plugin(calls)
    clock = [0.]
    monkeypatch.setattr("plugins.camera.profile.seconds_until_deadline", lambda _: 20. - clock[0])
    def recover(plugin, *, reconnect):
        attempts.append(reconnect)
        clock[0] = 20.
        return new
    result = old.trigger_prepared(_prepared(), deadline=123., recover_group=recover)
    assert attempts == [True]
    assert result.detail == "partial_failure" and result.frames == 1
    assert ("SET", "1") not in calls


def test_long_priority_keeps_native_group_indivisible():
    plugin = _plugin([])
    prepared = _prepared()
    # Make the final two exposures one characterized native bracket.
    raw = prepared.token[1]
    raw[-3]["action"] = "bracket_press"
    raw[-3]["physical_views"] = ["1", "4"]
    raw[-3]["frames"] = 2
    del raw[-2:]
    original_groups = list(plugin._capture_groups(raw))
    plugin.prioritize_long_groups(prepared)
    assert list(plugin._capture_groups(prepared.token[1])) == [original_groups[2], original_groups[1], original_groups[0]]
    assert prepared.exposures_s == [1., 4., .004, .001]
    assert [row["shutter"] for row in prepared.materialized] == ["1", "4", "1/250", "1/1000"]
    assert prepared.long_first


def test_service_recovery_rejects_changed_profile_and_invalidates_again():
    service = CameraService(log_fn=lambda _: None)
    old = _plugin([])
    old.profile = {"model": "old"}
    new = _plugin([])
    new.profile = {"model": "new"}
    calls = []
    service._last_init_settings = {"iso": "100"}
    service.invalidate_connection = lambda: calls.append("invalidate")
    service.recover_runtime_connection = lambda: new
    with pytest.raises(RuntimeError, match="profile changed"):
        service._recover_totality_group(old, reconnect=True)
    assert calls == ["invalidate", "invalidate"]


def _hung_child(conn, rig_id, camera_entry, clock_spec, call_timeout_s):
    conn.send({"kind": "ready"})
    while True:
        job = conn.recv()
        if job["operation"] == "__stop__":
            return
        if job["operation"] == "prepare_capture":
            prepared = _prepared()
            prepared.long_first = job["kwargs"].get("prefer_long", False)
            conn.send({"kind": "result", "value": prepared})
            continue
        if job["operation"] == "trigger_prepared":
            conn.send({"kind": "capture_progress", "stage": "begin", "index": 1, "timeout_s": .3})
            conn.send({"kind": "capture_frames", "frames": 1})
            conn.send({"kind": "capture_progress", "stage": "end", "index": 1, "timeout_s": None})
            conn.send({"kind": "capture_progress", "stage": "begin", "index": 2, "timeout_s": .3})
            # An invalid count is not evidence of captured frames.
            conn.send({"kind": "capture_frames", "frames": 99})
            while True:
                time.sleep(1)


def test_hard_timeout_counts_only_reported_prefix_and_prioritizes_new_bracket():
    worker = ProcessCameraWorker(rig_id=1, call_timeout_s=8, process_target=_hung_child,
                                 log_fn=lambda _: None)
    worker.configure_camera({"backend": "gphoto2", "model": "FAKE"})
    worker._transport_grace_s = .1
    worker.start()
    request = CaptureIntent(None, None, None, ["1/1000", "1/250", "1", "4"], "totality",
                            datetime.now(timezone.utc), None, None)
    try:
        generation = worker.generation
        normal = worker.prepare_capture(request)
        assert not normal.long_first
        result = worker.trigger_prepared(normal)
        assert (result.frames, result.planned, result.detail) == (1, 4, "partial_failure")
        assert not worker.running and worker.generation == generation
        new = worker.prepare_capture(request)
        assert new.long_first and worker.generation == generation + 1
        assert worker.trigger_prepared(new).detail == "partial_failure"
        # Bounded alternation protects the short exposures too.
        assert not worker.prepare_capture(request).long_first
    finally:
        worker.stop()


def test_sony_only_operational_new_group_order_can_change():
    executor = SonyQualificationExecutor(SimpleNamespace(), "mac", "test",
                                         operational_dry_run=True)
    executor._active = (MODEL, capabilities(), {})
    executor._iso, executor._aperture = 100, 0
    request = intent(["1/250", "1/500", "1/1000", "4"])
    # The first order is whatever the validated normal planner produced.
    normal = executor.prepare_capture(request)
    prioritized = executor.prepare_capture(request, prefer_long=True)
    assert prioritized.long_first and prioritized.totality_recovery
    assert prioritized.planned_count == normal.planned_count
    assert sorted(prioritized.exposures_s) == sorted(normal.exposures_s)
    assert tuple(prioritized.token) == tuple(sorted(normal.token, key=lambda group: max(group.views_s), reverse=True))
    partial = executor.prepare_capture(replace(request, phase="partial"), prefer_long=True)
    assert not partial.long_first and not partial.totality_recovery


def test_fault_with_all_reported_frames_is_not_success():
    health = CaptureHealth(lambda _: None)
    health.capture(4, 4, fault=True)
    assert health.state["confirmed_frames"] == 4
    assert health.state["capture_errors"] == 1
    assert health.state["missed_frames"] == 0


def test_fanout_preserves_partial_fault_even_with_other_success():
    from scripts.fanout_camera_adapter import FanoutCameraAdapter
    adapter = FanoutCameraAdapter.__new__(FanoutCameraAdapter)
    result = adapter._capture_result("trigger_prepared", [
        (1, {"frames": 2, "planned": 4, "detail": "partial_failure"}),
        (2, {"frames": 4, "planned": 4, "detail": "deadline"}),
    ])
    assert result.detail == "partial_failure"


def test_emergency_partial_failure_not_logged_as_short_prefix():
    from scripts.eclipse_trigger import run_emergency_totality
    import threading
    stopped = threading.Event()
    lines = []
    health = CaptureHealth(lines.append)
    class Camera:
        def initialize(self, **kwargs):
            return True
        def prepare_capture(self, intent):
            return SimpleNamespace(estimated_total_s=1., long_first=True)
        def trigger_prepared(self, prepared, deadline=None):
            stopped.set()
            return CaptureResult(1, 4, "partial_failure")
    stats = run_emergency_totality(
        Camera(), {"phases": {"totality": {"speeds": ["1/1000", "1/250", "1", "4"],
                                          "interval_s": 0}}},
        {"rig_id": 1, "photo": {}}, stopped, log_fn=lines.append, capture_health=health)
    assert stats == {"errors": 1, "photos": 1}
    assert health.state["confirmed_frames"] == 1
    assert health.state["missed_frames"] == 3
    assert all("[" not in line for line in lines if line.startswith("TRIGGER_PHOTO"))


def test_recovery_restores_settings_before_returning_matching_plugin():
    service = CameraService(log_fn=lambda _: None)
    old = _plugin([])
    old.profile = {"model": "same"}
    new = _plugin([])
    new.profile = dict(old.profile)
    service._last_init_settings = {"aperture": "f/8", "iso": "200",
                                   "image_format": "RAW", "white_balance": "Daylight"}
    events = []
    service.invalidate_connection = lambda: events.append("invalidate")
    service.connect = lambda: events.append("connect") or setattr(service, "plugin", new)
    service.init_settings = lambda **kwargs: events.append(("init", kwargs))
    assert service._recover_totality_group(old, reconnect=True) is new
    assert events == ["invalidate", "connect", ("init", service._last_init_settings)]


def test_real_d850_profile_new_totality_plan_preserves_exact_budget_and_views():
    import json
    from pathlib import Path
    profile_path = (Path(__file__).resolve().parents[1] / "configs" / "camera_profiles"
                    / "nikon_nikon_dsc_d850_8769b3e7.json")
    plugin = ProfilePlugin(SimpleNamespace(), log_fn=lambda _: None,
                           profile=json.loads(profile_path.read_text()))
    service = CameraService(log_fn=lambda _: None)
    service.plugin = plugin
    plan = [{"shutter": speed, "iso": 100} for speed in ("1/1000", "1/250", "1", "4")]
    request = CaptureIntent(None, None, None, None, "totality", datetime.now(timezone.utc),
                            None, None, exposure_plan=plan)
    normal = service.prepare_capture(request)
    prioritized = service.prepare_capture(request, prefer_long=True)
    assert normal.totality_recovery and prioritized.long_first
    assert normal.exposures_s == [.001, .004, 1., 4.]
    assert prioritized.exposures_s == [4., 1., .004, .001]
    assert prioritized.estimated_total_s == normal.estimated_total_s
    assert prioritized.prepare_lead_s == normal.prepare_lead_s
    assert list(plugin._capture_groups(prioritized.token[1])) == list(
        reversed(list(plugin._capture_groups(normal.token[1]))))
    partial = service.prepare_capture(replace(request, phase="partial"), prefer_long=True)
    assert not partial.totality_recovery and not partial.long_first
    assert partial.token == normal.token
