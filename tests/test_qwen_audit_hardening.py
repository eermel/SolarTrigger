from datetime import datetime
import json
import threading
from types import SimpleNamespace

import pytest

from backend.camera_timing import load_camera_timing_document
from backend.trigger_runtime import RuntimeClock, TriggerWatchdog
from backend.camera_ipc_server import CameraIpcServer, IpcError
from backend.device_process_worker import SupervisedDeviceProcess


@pytest.mark.parametrize("speed", [0, -1, float("nan"), float("inf")])
def test_invalid_simulation_speed(speed):
    with pytest.raises(ValueError):
        RuntimeClock().configure(True, speed)


def test_watchdog_failed_replace_preserves_previous_document(tmp_path, monkeypatch):
    path = tmp_path / "watchdog.json"
    watchdog = TriggerWatchdog(path, RuntimeClock())
    watchdog.write("waiting")
    before = path.read_bytes()

    def fail(*args):
        raise OSError("simulated replace failure")

    monkeypatch.setattr("backend.trigger_runtime.os.replace", fail)
    watchdog.write("totality")
    assert path.read_bytes() == before
    assert list(tmp_path.iterdir()) == [path]


def test_timing_document_reads_once(tmp_path, monkeypatch):
    path = tmp_path / "timing.json"
    data = {"config_type": "camera_timing", "backend": "test", "timing": {}}
    path.write_text(json.dumps(data))
    original = type(path).open
    calls = []

    def counted(self, *args, **kwargs):
        if self == path:
            calls.append(self)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "open", counted)
    assert load_camera_timing_document(path) == data
    assert len(calls) == 1


@pytest.mark.parametrize("result", [{}, {"frames": True, "planned": 1},
                                    {"frames": 1, "planned": "1"}])
def test_invalid_capture_mapping(result):
    with pytest.raises(IpcError):
        CameraIpcServer._capture_response(result)


def test_valid_capture_mapping():
    assert CameraIpcServer._capture_response({"frames": 1, "planned": 1}) == {
        "frames": 1, "planned": 1, "detail": ""
    }


def test_motion_guard_and_rpc_hold_same_lock():
    lock = threading.RLock()
    calls = []

    def check(operation):
        assert lock._is_owned()
        calls.append(("check", operation))

    def call(operation):
        assert lock._is_owned()
        calls.append(("call", operation))
        return 42

    proxy = SimpleNamespace(_lock=lock, _require_motion_state_known=check, call=call)
    assert SupervisedDeviceProcess._motion_call(proxy, "home") == 42
    assert calls == [("check", "home"), ("call", "home")]
