from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

import backend.camera_process_worker as camera_process_worker
from backend.camera_process_worker import ProcessCameraWorker
from backend.generic_worker import (
    BusyDeviceError,
    WorkerTimeoutError,
    WorkerUnavailableError,
)


def test_sony_status_distinguishes_short_contention_and_real_unavailability(monkeypatch):
    mac = '02:00:00:00:00:01'
    worker = ProcessCameraWorker(rig_id=1)
    worker.configure_camera({'backend': 'sony_sdk', 'transport': 'wifi', 'device_id': 'sony:'+mac,
                             'mac_address': mac, 'model': 'TEST'})
    ready = {'connected': True, 'diagnostic_ready': True, 'production_ready': True,
             'sony': {'mac_address': mac, 'state': 'READY', 'information_stale': False}}
    monkeypatch.setattr(worker, 'read_info', lambda: ready)
    entered = threading.Event()
    def read():
        entered.set()
        return worker.sony_status()
    with ThreadPoolExecutor(max_workers=1) as pool:
        with worker._sony_status_read_lock:
            future = pool.submit(read)
            assert entered.wait(1)
        assert future.result(timeout=2) == ready
        with worker._lock:
            status = pool.submit(worker.sony_status).result(timeout=2)
        assert status['connected'] is None
        assert status['sony']['state'] == 'BUSY'
        assert status['sony']['error'] == 'CAMERA_BUSY'
        assert status['sony']['busy_source'] == 'PARENT_IPC_LOCK'
        assert status['sony']['information_stale']
        assert not status['diagnostic_ready'] and not status['production_ready']
    def fail_busy():
        raise BusyDeviceError('child busy')
    monkeypatch.setattr(worker, 'read_info', fail_busy)
    status = worker.sony_status()
    assert status['sony']['state'] == 'BUSY'
    assert status['sony']['busy_source'] == 'CHILD_WORKER'
    def fail_unavailable():
        raise WorkerUnavailableError('child exited')
    monkeypatch.setattr(worker, 'read_info', fail_unavailable)
    status = worker.sony_status()
    assert status['connected'] is False
    assert status['sony']['state'] == 'UNAVAILABLE'
    assert status['sony']['error'] == 'CAMERA_STATUS_UNAVAILABLE'
    assert not status['diagnostic_ready'] and not status['production_ready']


def test_sony_busy_status_reports_actual_status_reader_and_ipc_operation(monkeypatch):
    mac = '02:00:00:00:00:01'
    worker = ProcessCameraWorker(rig_id=1)
    worker.configure_camera({'backend': 'sony_sdk', 'transport': 'wifi', 'device_id': 'sony:'+mac,
                             'mac_address': mac, 'model': 'TEST'})
    entered, release = threading.Event(), threading.Event()
    def slow_status():
        entered.set()
        assert release.wait(5)
        return {'diagnostic_ready': True}
    monkeypatch.setattr(worker, 'read_info', slow_status)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='lens-discovery-test') as pool:
        reading = pool.submit(worker.sony_status)
        try:
            assert entered.wait(1)
            sony = worker.sony_status()['sony']
            assert sony['busy_source'] == 'STATUS_READ_LOCK'
            assert sony['busy_owner_thread'].startswith('lens-discovery-test')
            assert sony['busy_owner_operation'] == 'sony_status'
            assert sony['busy_elapsed_ms'] >= 0
        finally:
            release.set()
        assert reading.result(timeout=2)['diagnostic_ready']
        with worker._lock, worker._trace_ipc_owner('prepare_capture'):
            sony = pool.submit(worker.sony_status).result(timeout=2)['sony']
            assert sony['busy_source'] == 'PARENT_IPC_LOCK'
            assert sony['busy_owner_operation'] == 'prepare_capture'
            assert sony['busy_owner_thread'] == threading.current_thread().name
    assert worker._active_ipc is None
    assert worker._sony_status_reader is None


def _fake_camera_child(
    conn,
    rig_id,
    camera_entry,
    clock_spec,
    call_timeout_s,
):
    conn.send({"kind": "ready"})

    while True:
        request = conn.recv()
        operation = request.get("operation")

        if operation == "__stop__":
            return

        if operation == "read_info":
            conn.send(
                {
                    "kind": "result",
                    "value": {
                        "rig_id": rig_id,
                        "model": camera_entry.get("model"),
                    },
                }
            )
            continue

        if operation == "test_photo_fast":
            # Deliberately never answer.
            while True:
                time.sleep(1)

        conn.send(
            {
                "kind": "error",
                "class": "RuntimeError",
                "code": None,
                "message": f"unsupported fake operation: {operation}",
            }
        )


def _worker(timeout=0.10):
    worker = ProcessCameraWorker(
        rig_id=1,
        call_timeout_s=timeout,
        process_target=_fake_camera_child,
        log_fn=lambda _message: None,
    )
    worker.configure_camera(
        {
            "backend": "gphoto2",
            "model": "FAKE",
        }
    )
    worker.start()
    return worker


def test_process_worker_returns_normal_result():
    worker = _worker()
    try:
        result = worker.read_info()
        assert result == {
            "rig_id": 1,
            "model": "FAKE",
        }
        assert worker.generation == 1
    finally:
        worker.stop()


def test_hung_camera_process_is_killed_and_command_is_not_retried():
    worker = _worker(timeout=0.05)
    try:
        generation = worker.generation

        before = time.monotonic()
        with pytest.raises(WorkerTimeoutError):
            worker.test_photo_fast("1/500")
        elapsed = time.monotonic() - before

        assert elapsed < 3.0
        assert not worker.running
        assert worker.generation == generation

        # Recovery happens only for the NEXT command.
        result = worker.read_info()
        assert result["model"] == "FAKE"
        assert worker.generation == generation + 1
    finally:
        worker.stop()


def test_stop_kills_a_child_that_cannot_reply():
    worker = _worker(timeout=5.0)

    # Replace the normal command path with a direct request that makes the fake
    # child hang, then verify stop itself remains bounded.
    conn = worker._conn
    assert conn is not None
    conn.send(
        {
            "operation": "test_photo_fast",
            "args": ("1/500",),
            "kwargs": {},
        }
    )

    time.sleep(0.05)

    before = time.monotonic()
    stopped = worker.stop(timeout=0.05)
    elapsed = time.monotonic() - before

    assert stopped is True
    assert elapsed < 2.0
    assert not worker.running


def test_stopped_process_worker_rejects_commands():
    worker = _worker()
    worker.stop()

    with pytest.raises(WorkerUnavailableError):
        worker.read_info()


def test_camera_bootstrap_arms_parent_death_before_target(monkeypatch):
    events = []

    monkeypatch.setattr(
        camera_process_worker,
        "arm_parent_death_signal",
        lambda parent_pid: events.append(("arm", parent_pid)),
    )

    def target(conn, rig_id, camera_entry, clock_spec, call_timeout_s):
        events.append(
            (
                "target",
                conn,
                rig_id,
                camera_entry,
                clock_spec,
                call_timeout_s,
            )
        )

    marker = object()
    camera_process_worker._camera_process_bootstrap(
        target,
        marker,
        3,
        {"backend": "fake"},
        {"clock": "spec"},
        12.5,
        4321,
    )

    assert events == [
        ("arm", 4321),
        (
            "target",
            marker,
            3,
            {"backend": "fake"},
            {"clock": "spec"},
            12.5,
        ),
    ]


def test_camera_bootstrap_never_touches_target_if_parent_admission_fails(
    monkeypatch,
):
    called = []

    def reject(_parent_pid):
        raise RuntimeError("parent disappeared")

    monkeypatch.setattr(
        camera_process_worker,
        "arm_parent_death_signal",
        reject,
    )

    with pytest.raises(RuntimeError, match="parent disappeared"):
        camera_process_worker._camera_process_bootstrap(
            lambda *_args: called.append(True),
            object(),
            1,
            {"backend": "fake"},
            None,
            1.0,
            4321,
        )

    assert called == []


class _CloseTrackingConn:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _StartFailProcess:
    def start(self):
        raise RuntimeError("synthetic camera process spawn failure")


class _StartFailContext:
    def __init__(self):
        self.parent = _CloseTrackingConn()
        self.child = _CloseTrackingConn()
        self.process = _StartFailProcess()

    def Pipe(self, duplex=True):
        assert duplex is True
        return self.parent, self.child

    def RawValue(self, _typecode, value):
        from types import SimpleNamespace
        return SimpleNamespace(value=value)

    def Process(self, **_kwargs):
        return self.process


def test_camera_process_spawn_failure_rolls_back_and_closes_pipe():
    worker = ProcessCameraWorker(
        rig_id=7,
        call_timeout_s=0.05,
        process_target=_fake_camera_child,
        log_fn=lambda _message: None,
    )
    worker.configure_camera(
        {
            "backend": "gphoto2",
            "model": "FAKE",
        }
    )
    context = _StartFailContext()
    worker._ctx = context

    with pytest.raises(
        RuntimeError,
        match="synthetic camera process spawn failure",
    ):
        worker.start()

    assert worker._started is False
    assert worker._process is None
    assert worker._conn is None
    assert worker.generation == 0
    assert context.parent.closed is True
    assert context.child.closed is True
