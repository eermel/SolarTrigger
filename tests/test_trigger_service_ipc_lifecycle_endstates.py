import io
import json
import os
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from backend.camera_worker_runtime import CameraWorkerRuntime
from backend.state_store import StateStore
from backend.trigger_service import TriggerService, TriggerValidationError
from backend.trigger_runtime import RuntimeClock, CLOCK_ANCHOR_ENV
from backend.trigger_run_journal import TriggerRunJournal


TRIGGER_SELECTION = {
    "circumstances_file": "test_circumstances.json",
    "photo_file": "photo.json",
    "exposure_opt_file": "exposure.json",
}


class FakeWorker:
    def __init__(self, *, rig_id, clock, log_fn):
        self.rig_id = rig_id
        self.clock = clock

    def start(self):
        pass

    def stop(self):
        pass


class ImmediateThread:
    def __init__(self, *, target, args=(), kwargs=None, name, daemon):
        self.target = target
        self.args = args
        self.kwargs = kwargs or {}

    def start(self):
        self.target(*self.args, **self.kwargs)


class CompletedProcess:
    returncode = 0

    def __init__(self):
        self.stdout = io.StringIO("")

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


class LifecycleServer:
    def __init__(
        self, runtime, *, clock=None, endpoint_dir=None, parent_pid=None, log_fn=None
    ):
        self._clock = clock
        self.socket_path = Path(endpoint_dir) / f"camera-ipc-{parent_pid}.sock"
        self._active_session = None
        self._active_rig_ids = None

    def start(self):
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        self.socket_path.touch()

    def stop(self):
        self.socket_path.unlink(missing_ok=True)

    def activate_session(self, session_id, rig_ids=None):
        self._active_session = session_id
        self._active_rig_ids = (
            None if rig_ids is None else tuple(sorted(set(rig_ids)))
        )
        return session_id

    def revoke_session(self, session_id):
        assert session_id == self._active_session
        self._active_session = None
        self._active_rig_ids = None


def _rig_config():
    return {
        "rigs": [
            {
                "rig_id": 1,
                "enabled": True,
                "devices": {"camera": {"backend": "gphoto2"}},
            }
        ]
    }


def _make_runtime(tmp_path, *, clock=None, server_type=LifecycleServer, events=None):
    servers = []

    def server_factory(runtime, **kwargs):
        server = server_type(
            runtime,
            endpoint_dir=tmp_path / "ipc",
            parent_pid=4321,
            **kwargs,
        )
        if events is not None:
            original_start = server.start

            def start():
                original_start()
                events.append("server-started")

            server.start = start
        servers.append(server)
        return server

    runtime = CameraWorkerRuntime(
        clock=clock,
        worker_factory=FakeWorker,
        ipc_server_factory=server_factory,
        log_fn=lambda _message: None,
    )
    return runtime, servers


def _make_service(tmp_path, runtime):
    store = StateStore(tmp_path / "state.json")
    store.update_section(
        "gps",
        {"synced": True, "sync_time": datetime.now(timezone.utc).isoformat()},
    )
    store.update_section("circumstances", {"loaded": True})
    store.update_section("capture", {"loaded": True})
    store.set("camera_config_file", "camera.json")

    eclipse = tmp_path / "todayeclipse.json"
    eclipse.write_text(
        json.dumps(
            {
                "_date": datetime.now(timezone.utc).date().isoformat(),
                "TSTART": "10:00:00",
                "C1": "10:10:00",
                "C2": "10:20:00",
                "C3": "10:21:00",
                "C4": "10:30:00",
                "TEND": "10:40:00",
            }
        ),
        encoding="utf-8",
    )
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    trigger_script = scripts / "eclipse_trigger.py"
    trigger_script.write_text("", encoding="utf-8")
    configs = tmp_path / "configs"
    camera_configs = configs / "camera_cfg"
    camera_configs.mkdir(parents=True)
    (camera_configs / "camera.json").write_text("{}", encoding="utf-8")

    circumstances_dir = configs / "circumstances"
    circumstances_dir.mkdir(parents=True)
    circumstances_name = "test_circumstances.json"
    (circumstances_dir / circumstances_name).write_text(
        eclipse.read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    photo_dir = configs / "photo_cfg"
    photo_dir.mkdir(parents=True)
    (photo_dir / "photo.json").write_text(
        json.dumps({
            "config_type": "photo_setup",
            "sequence_margin_min": 10,
            "phases": {
                "partial": {"interval_s": 60},
                "diamond_ring": {
                    "interval_s": 1,
                    "duration_s": 30,
                    "totality_overlap_s": 5,
                },
                "totality": {"interval_s": 0},
            },
        }),
        encoding="utf-8",
    )
    emergency_dir = configs / "emergency"
    emergency_dir.mkdir()
    (emergency_dir / "photo_totality.json").write_text(
        json.dumps({
            "config_type": "emergency_totality_photo_setup",
            "phases": {"totality": {"interval_s": 0}},
        }),
        encoding="utf-8",
    )
    exposure_dir = configs / "exposure_opt"
    exposure_dir.mkdir(parents=True)
    (exposure_dir / "exposure.json").write_text(
        json.dumps({
            "config_type": "exposure_optimization",
            "rigs": [{"rig_id": 1, "photo": {}}],
        }),
        encoding="utf-8",
    )


    service = TriggerService(
        store,
        trigger_script,
        eclipse,
        configs,
        lambda *args: None,
        lambda *args: None,
        camera_runtime=runtime,
        rig_config_loader=_rig_config,
    )
    return service


def test_import_construction_and_reconcile_are_lazy(tmp_path):
    runtime, servers = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)

    runtime.reconcile(_rig_config())

    assert service.camera_runtime is runtime
    assert servers == []
    assert not (tmp_path / "ipc").exists()


def test_start_passes_session_after_server_start_and_restart_keeps_clock(
    tmp_path, monkeypatch
):
    events = []
    clock = object()
    runtime, servers = _make_runtime(tmp_path, clock=clock, events=events)
    service = _make_service(tmp_path, runtime)
    launches = []

    def popen(_cmd, **kwargs):
        events.append("popen")
        assert isinstance(kwargs["stdout"], int)
        assert os.get_blocking(kwargs["stdout"]) is False
        heartbeat_fd = kwargs["pass_fds"][0]
        assert os.get_blocking(heartbeat_fd) is False
        assert kwargs["env"]["SOLARTRIGGER_HEARTBEAT_FD"] == str(heartbeat_fd)
        socket_path = Path(kwargs["env"]["SET_CAMERA_IPC_SOCKET"])
        launches.append(
            (
                socket_path,
                kwargs["env"]["SET_CAMERA_IPC_SESSION"],
                socket_path.exists(),
                list(_cmd),
            )
        )
        return CompletedProcess()

    monkeypatch.setattr("backend.trigger_service.threading.Thread", ImmediateThread)
    monkeypatch.setattr("backend.trigger_service.subprocess.Popen", popen)

    assert service.start(selected=TRIGGER_SELECTION) is True
    assert events == ["server-started", "popen"]
    assert launches[0][1]
    assert launches[0][2] is True

    cmd = launches[0][3]
    assert "--execution-plan" not in cmd
    assert Path(cmd[cmd.index("--file") + 1]).name == "circumstances.json"
    assert Path(cmd[cmd.index("--camera") + 1]).name == "photo.json"
    assert Path(cmd[cmd.index("--exposure-opt") + 1]).name == "exposure_opt.json"
    assert Path(cmd[cmd.index("--rig-config") + 1]).name == "rig_config.json"

    assert not launches[0][0].exists()
    assert runtime._ipc_server is None

    events.clear()
    assert service.start(selected=TRIGGER_SELECTION) is True
    assert events == ["server-started", "popen"]
    assert len(servers) == 2
    assert servers[0]._clock is clock
    assert servers[1]._clock is clock
    assert runtime._clock is clock
    assert not launches[1][0].exists()


def test_ipc_startup_failure_prevents_child_process(tmp_path, monkeypatch):
    class FailingServer(LifecycleServer):
        def start(self):
            raise RuntimeError("IPC startup failed")

    runtime, _servers = _make_runtime(tmp_path, server_type=FailingServer)
    service = _make_service(tmp_path, runtime)
    popen_called = False

    def popen(*args, **kwargs):
        nonlocal popen_called
        popen_called = True

    monkeypatch.setattr("backend.trigger_service.subprocess.Popen", popen)

    with pytest.raises(RuntimeError, match="IPC startup failed"):
        service.start(selected=TRIGGER_SELECTION)

    assert popen_called is False
    assert service._starting is False
    assert service.state.snapshot("trigger")["rigs"]["1"]["running"] is False
    assert runtime._ipc_server is None
    assert not (tmp_path / "ipc" / "camera-ipc-4321.sock").exists()


def test_emergency_totality_opens_ipc_for_selected_rig_without_gps_or_inputs(
    tmp_path,
    monkeypatch,
):
    events = []
    runtime, _servers = _make_runtime(tmp_path, events=events)
    service = _make_service(tmp_path, runtime)
    service.state.update_section("gps", {"synced": False, "sync_time": None})
    launches = []

    def popen(command, **kwargs):
        events.append("popen")
        launches.append((list(command), dict(kwargs["env"])))
        return CompletedProcess()

    monkeypatch.setattr(
        "backend.trigger_service.threading.Thread",
        ImmediateThread,
    )
    monkeypatch.setattr(
        "backend.trigger_service.subprocess.Popen",
        popen,
    )

    assert service.start_totality_only(rig_id=1) == "started"

    command, env = launches[0]
    assert events == ["server-started", "popen"]
    assert "--totality-only" in command
    assert "--file" not in command
    assert "--exposure-opt" not in command
    assert Path(command[command.index("--camera") + 1]).name == "photo.json"
    assert Path(command[command.index("--rig-config") + 1]).name == "rig_config.json"
    assert env["SET_TRIGGER_RIG_ID"] == "1"


def test_popen_error_closes_session_and_removes_socket(tmp_path, monkeypatch):
    runtime, _servers = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)
    socket_seen = None

    def popen(_cmd, **kwargs):
        nonlocal socket_seen
        socket_seen = Path(kwargs["env"]["SET_CAMERA_IPC_SOCKET"])
        assert socket_seen.exists()
        raise OSError("cannot spawn trigger")

    monkeypatch.setattr("backend.trigger_service.threading.Thread", ImmediateThread)
    monkeypatch.setattr("backend.trigger_service.subprocess.Popen", popen)

    assert service.start(selected=TRIGGER_SELECTION) is True
    assert socket_seen is not None
    assert not socket_seen.exists()
    assert runtime._ipc_server is None
    assert runtime._ipc_session_ids == set()


def test_start_failure_after_ipc_open_rolls_back_starting_and_session(
    tmp_path, monkeypatch
):
    runtime, _servers = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)

    def fail_journal(*_args, **_kwargs):
        raise RuntimeError("journal setup exploded")

    def forbidden_thread(*_args, **_kwargs):
        raise AssertionError("thread must not be created after journal failure")

    monkeypatch.setattr(service, "_journal_begin", fail_journal)
    monkeypatch.setattr(
        "backend.trigger_service.threading.Thread",
        forbidden_thread,
    )

    with pytest.raises(RuntimeError, match="journal setup exploded"):
        service.start(selected=TRIGGER_SELECTION)

    assert service._starting_by_rig[1] is False
    assert service._run_ids_by_rig[1] is None
    assert runtime._ipc_session_ids == set()
    assert runtime._ipc_server is None
    assert service.state.snapshot("trigger")["rigs"]["1"] == {
        "running": False,
        "phase": "idle",
        "mode": None,
        "speed": None,
    }


@pytest.mark.parametrize(
    ("stdout", "expected_frames"),
    [
        ("", 0),
        (
            'TRIGGER_PHOTO warning phase="Partial" PHOTO frames=3 [1/2000][1/1000][1/500]\n'
            'TRIGGER_PHOTO totality phase="Totality" PHOTO frames=9\n'
            'TRIGGER_PHOTO warning phase="Partial" PHOTO frames=-1\n'
            'Unstructured PHOTO frames=99\n',
            12,
        ),
    ],
)
def test_clean_exit_revokes_session_stops_service_and_removes_socket(
    tmp_path, monkeypatch, stdout, expected_frames
):
    runtime, servers = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)
    socket_seen = None

    def popen(_cmd, **kwargs):
        nonlocal socket_seen
        socket_seen = Path(kwargs["env"]["SET_CAMERA_IPC_SOCKET"])
        assert socket_seen.exists()
        process = CompletedProcess()
        process.stdout = io.StringIO(stdout)
        return process

    monkeypatch.setattr("backend.trigger_service.threading.Thread", ImmediateThread)
    monkeypatch.setattr("backend.trigger_service.subprocess.Popen", popen)

    assert service.start(selected=TRIGGER_SELECTION) is True
    assert len(servers) == 1
    assert servers[0]._active_session is None
    assert runtime._ipc_session_ids == set()
    assert runtime._ipc_server is None
    assert socket_seen is not None
    assert not socket_seen.exists()
    assert service.state.snapshot("trigger")["rigs"]["1"] == {
        "running": False,
        "phase": "idle",
        "mode": None,
        "speed": None,
        "frames_reported": expected_frames,
        "frames_simulated": False,
    }


def test_graceful_then_explicit_force_stop_closes_session(tmp_path, monkeypatch):
    runtime, _servers = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)
    process_ready = threading.Event()
    killed = threading.Event()

    class BlockingStdout:
        def readline(self):
            killed.wait(timeout=2)
            return ""

    class ForcedKillProcess:
        def __init__(self):
            self.stdout = BlockingStdout()
            self.returncode = None
            self.terminated = False
            self.killed = False

        def poll(self):
            return self.returncode

        def terminate(self):
            self.terminated = True

        def kill(self):
            self.killed = True
            self.returncode = -9
            killed.set()

        def wait(self, timeout=None):
            if self.returncode is None:
                killed.wait(timeout=timeout)
            return self.returncode

    proc = ForcedKillProcess()

    def popen(_cmd, **kwargs):
        assert Path(kwargs["env"]["SET_CAMERA_IPC_SOCKET"]).exists()
        process_ready.set()
        return proc

    monkeypatch.setattr("backend.trigger_service.subprocess.Popen", popen)

    assert service.start(selected=TRIGGER_SELECTION) is True
    assert process_ready.wait(timeout=2)
    deadline = time.monotonic() + 2
    while service._proc is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert service._proc is proc
    socket_path = runtime._ipc_server.socket_path

    graceful = service.stop()

    assert graceful == {
        "status": "stopping",
        "rig_id": 1,
        "forced": False,
        "still_running": True,
    }
    assert proc.terminated is True
    assert proc.killed is False
    assert runtime._ipc_server is not None

    forced = service.stop(force=True)

    deadline = time.monotonic() + 2
    while runtime._ipc_server is not None and time.monotonic() < deadline:
        time.sleep(0.01)

    assert forced == {
        "status": "stopped",
        "rig_id": 1,
        "forced": True,
        "still_running": False,
    }
    assert proc.killed is True
    assert runtime._ipc_server is None
    assert runtime._ipc_session_ids == set()
    assert not socket_path.exists()

def test_simulation_bypasses_rig_camera_validation_and_runtime(tmp_path, monkeypatch):
    runtime, _servers = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)

    def forbidden_validation(_config):
        raise AssertionError(
            "validate_execution_rigs must not run in simulation"
        )

    def forbidden_reconcile(_config):
        raise AssertionError(
            "camera runtime reconcile must not run in simulation"
        )

    def forbidden_ipc(*_args, **_kwargs):
        raise AssertionError(
            "camera IPC must not open in simulation"
        )

    class NoRunThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(
        "backend.trigger_service.validate_execution_rigs",
        forbidden_validation,
    )
    monkeypatch.setattr(runtime, "reconcile", forbidden_reconcile)
    monkeypatch.setattr(runtime, "open_ipc_session", forbidden_ipc)
    monkeypatch.setattr(
        "backend.trigger_service.threading.Thread",
        NoRunThread,
    )

    assert service.start(simulate=True, selected=TRIGGER_SELECTION) is True


def test_publish_external_failure_alerts_only_for_live_audible_failure(tmp_path):
    runtime, _servers = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)
    alerts = []
    service.failure_alert_fn = (
        lambda rig_id, code, detail: alerts.append((rig_id, code, detail))
    )

    service.publish_external_failure(
        1,
        "RESTORED_FAILURE",
        "historical failure restored at startup",
    )
    assert alerts == []

    service.publish_external_failure(
        1,
        "HEARTBEAT_TIMEOUT",
        "scheduler heartbeat timed out",
        audible=True,
    )
    assert alerts == [
        (1, "HEARTBEAT_TIMEOUT", "scheduler heartbeat timed out")
    ]


def test_runtime_recovery_rejects_changed_frozen_snapshot_before_camera_ipc(
    tmp_path,
):
    runtime, servers = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)

    service.validate_start(
        rig_id=1,
        require_gps=False,
        selected=TRIGGER_SELECTION,
    )
    snapshot_id = "run-1"
    service._freeze_run_inputs(1, snapshot_id, _rig_config())
    fingerprints = service._active_input_fingerprints(1)
    service._clear_active_inputs(1)

    frozen_photo = service._snapshot_dir(snapshot_id) / "photo.json"
    photo = json.loads(frozen_photo.read_text(encoding="utf-8"))
    photo["sequence_margin_min"] = 11
    frozen_photo.write_text(json.dumps(photo), encoding="utf-8")

    with pytest.raises(TriggerValidationError) as caught:
        service.start(
            rig_id=1,
            selected=TRIGGER_SELECTION,
            _recovery=True,
            _run_id="run-1",
            _recovery_snapshot_id=snapshot_id,
            _recovery_input_fingerprints=fingerprints,
        )

    assert caught.value.code == "RECOVERY_INPUTS_CHANGED"
    assert servers == []
    assert service._starting_by_rig[1] is False


def test_totality_recovery_rejects_changed_frozen_snapshot_before_camera_ipc(
    tmp_path,
):
    runtime, servers = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)

    service._resolve_totality_input(1)
    snapshot_id = "run-totality"
    service._freeze_run_inputs(1, snapshot_id, _rig_config())
    fingerprints = service._active_input_fingerprints(1)
    service._clear_active_inputs(1)

    frozen_photo = service._snapshot_dir(snapshot_id) / "photo.json"
    frozen_photo.write_text(
        '{"config_type":"emergency_totality_photo_setup","phases":{"totality":{"changed":true}}}',
        encoding="utf-8",
    )

    with pytest.raises(TriggerValidationError) as caught:
        service.start_totality_only(
            rig_id=1,
            _recovery=True,
            _run_id="run-totality",
            _recovery_snapshot_id=snapshot_id,
            _recovery_input_fingerprints=fingerprints,
        )

    assert caught.value.code == "RECOVERY_INPUTS_CHANGED"
    assert servers == []
    assert service._starting_by_rig[1] is False


def test_runtime_recovery_requires_input_fingerprint_manifest(
    tmp_path,
):
    runtime, _servers = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)

    with pytest.raises(TriggerValidationError) as caught:
        service.recover_persisted_run(
            {
                "rig_id": 1,
                "run_id": "legacy-run",
                "mode": "real",
                "selected": dict(TRIGGER_SELECTION),
            }
        )

    assert caught.value.code == "RECOVERY_INPUTS_UNVERIFIED"

def test_start_child_uses_frozen_inputs_and_rig_config(tmp_path, monkeypatch):
    runtime, _servers = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)
    service.run_journal = TriggerRunJournal(tmp_path / "run.json")
    shared_config = _rig_config()
    service.rig_config_loader = lambda: shared_config

    circumstances_path = (
        service.configs_dir / "circumstances" / "test_circumstances.json"
    )
    photo_path = service.configs_dir / "photo_cfg" / "photo.json"
    exposure_path = service.configs_dir / "exposure_opt" / "exposure.json"
    expected = {
        "circumstances": circumstances_path.read_bytes(),
        "photo": photo_path.read_bytes(),
        "exposure_opt": exposure_path.read_bytes(),
    }

    def popen(cmd, **_kwargs):
        anchor = json.loads(_kwargs["env"][CLOCK_ANCHOR_ENV])
        entry = service.run_journal.active_entries()[0]
        assert anchor == entry["clock_anchor"]
        assert RuntimeClock.from_anchor(anchor).now() >= datetime.fromisoformat(anchor["utc"]).replace(tzinfo=None)
        # Simulate another client replacing every mutable source after START
        # validation/freeze but before the child reads its command-line files.
        circumstances_path.write_text('{"changed": true}', encoding="utf-8")
        photo_path.write_text('{"changed": true}', encoding="utf-8")
        exposure_path.write_text('{"changed": true}', encoding="utf-8")
        shared_config["rigs"][0]["devices"]["camera"]["backend"] = "changed"

        frozen_circ = Path(cmd[cmd.index("--file") + 1])
        frozen_photo = Path(cmd[cmd.index("--camera") + 1])
        frozen_exposure = Path(cmd[cmd.index("--exposure-opt") + 1])
        frozen_rig = Path(cmd[cmd.index("--rig-config") + 1])

        assert frozen_circ.read_bytes() == expected["circumstances"]
        assert frozen_photo.read_bytes() == expected["photo"]
        assert frozen_exposure.read_bytes() == expected["exposure_opt"]
        assert json.loads(frozen_rig.read_text(encoding="utf-8"))[
            "rigs"
        ][0]["devices"]["camera"]["backend"] == "gphoto2"
        assert "trigger_inputs" in frozen_circ.parts
        return CompletedProcess()

    monkeypatch.setattr("backend.trigger_service.threading.Thread", ImmediateThread)
    monkeypatch.setattr("backend.trigger_service.subprocess.Popen", popen)

    assert service.start(selected=TRIGGER_SELECTION) is True


def test_recovery_uses_frozen_snapshot_after_sources_change(tmp_path, monkeypatch):
    runtime, _servers = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)

    service.validate_start(
        rig_id=1,
        require_gps=False,
        selected=TRIGGER_SELECTION,
        strict_circumstances_date=False,
    )
    snapshot_id = "run-frozen"
    service._freeze_run_inputs(1, snapshot_id, _rig_config())
    fingerprints = service._active_input_fingerprints(1)
    service._clear_active_inputs(1)

    (service.configs_dir / "circumstances" / "test_circumstances.json").write_text(
        '{"changed": true}',
        encoding="utf-8",
    )
    (service.configs_dir / "photo_cfg" / "photo.json").write_text(
        '{"changed": true}',
        encoding="utf-8",
    )
    (service.configs_dir / "exposure_opt" / "exposure.json").write_text(
        '{"changed": true}',
        encoding="utf-8",
    )

    monkeypatch.setattr(service, "_recovery_window_open", lambda _rig_id, _anchor: True)
    calls = []
    monkeypatch.setattr(
        service,
        "start",
        lambda **kwargs: calls.append(kwargs) or True,
    )

    clock = RuntimeClock()
    clock.configure()
    anchor = clock.export_anchor()
    result = service.recover_persisted_run({
        "rig_id": 1,
        "run_id": "run-frozen",
        "snapshot_id": snapshot_id,
        "clock_anchor": anchor,
        "input_fingerprints": fingerprints,
        "mode": "real",
        "selected": TRIGGER_SELECTION,
    })

    assert result is True
    assert calls[0]["_recovery_snapshot_id"] == snapshot_id
    assert calls[0]["_recovery_input_fingerprints"] == fingerprints
    assert calls[0]["_recovery_clock_anchor"] == anchor

def test_recovery_uses_frozen_rig_config_without_live_reload(
    tmp_path,
    monkeypatch,
):
    runtime, _servers = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)

    service.validate_start(
        rig_id=1,
        require_gps=False,
        selected=TRIGGER_SELECTION,
    )
    snapshot_id = "run-rig-frozen"
    service._freeze_run_inputs(1, snapshot_id, _rig_config())
    fingerprints = service._active_input_fingerprints(1)
    service._clear_active_inputs(1)

    service.rig_config_loader = lambda: pytest.fail(
        "recovery must not reload the live RIG configuration"
    )

    reconciled = []
    monkeypatch.setattr(
        runtime,
        "reconcile",
        lambda config: reconciled.append(json.loads(json.dumps(config))),
    )

    class Session:
        session_id = "frozen-session"

    monkeypatch.setattr(
        runtime,
        "open_ipc_session",
        lambda _rig_ids: Session(),
    )

    class NoRunThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            pass

    monkeypatch.setattr(
        "backend.trigger_service.threading.Thread",
        NoRunThread,
    )

    clock = RuntimeClock(wall_clock_fn=lambda: datetime.now(timezone.utc).replace(hour=10, minute=0, second=0, microsecond=0))
    clock.configure()
    assert service.start(
        rig_id=1,
        selected=TRIGGER_SELECTION,
        _recovery=True,
        _run_id=snapshot_id,
        _recovery_snapshot_id=snapshot_id,
        _recovery_clock_anchor=clock.export_anchor(),
        _recovery_input_fingerprints=fingerprints,
    ) is True

    assert reconciled
    assert reconciled[0]["rigs"][0]["devices"]["camera"]["backend"] == "gphoto2"


def test_audio_stdout_is_general_without_changing_capture_or_mirror(tmp_path, monkeypatch):
    runtime, _servers = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)
    logs, events = [], []
    service.log = lambda text, level, source, rig_id=None: logs.append(
        (text, level, source, rig_id)
    )
    service.emit = lambda event, payload: events.append((event, payload))

    def popen(_cmd, **kwargs):
        process = CompletedProcess()
        process.stdout = io.StringIO(
            "TRIGGER_AUDIO_LOG Audio Jack OK\n"
            "pygame 2.6.1 (SDL 2.28.4, Python 3.13.5)\n"
            "INFO global_audio announcements=49\n"
            "TRIGGER_AUDIO human_wav/sequence_started.wav\n"
            "TRIGGER_AUDIO_LOG WARNING audio file missing: contact.wav\n"
            "TRIGGER_AUDIO_LOG ERROR Audio error (contact.wav)\n"
            "TRIGGER_AUDIO_LOG WARNING audio playback failed: DIAMOND RING.wav\n"
            "TRIGGER_PHASE partial_before\n"
            'TRIGGER_PHOTO warning phase="Partial" PHOTO frames=3 [1/500][1/1000][1/2000]\n'
        )
        return process

    monkeypatch.setattr("backend.trigger_service.threading.Thread", ImmediateThread)
    monkeypatch.setattr("backend.trigger_service.subprocess.Popen", popen)

    assert service.start(selected=TRIGGER_SELECTION) is True
    assert [row for row in logs if row[3] is None] == [
        ("Audio Jack OK", "info", "trigger", None),
        ("pygame 2.6.1 (SDL 2.28.4, Python 3.13.5)", "info", "trigger", None),
        ("INFO global_audio announcements=49", "info", "trigger", None),
        ("🔊 Sound played: human_wav/sequence_started.wav", "audio", "trigger", None),
        ("WARNING audio file missing: contact.wav", "warning", "trigger", None),
        ("ERROR Audio error (contact.wav)", "error", "trigger", None),
        ("WARNING audio playback failed: DIAMOND RING.wav", "warning", "trigger", None),
    ]
    assert ("### Phase 1 — Partial", "phase", "trigger", 1) in logs
    assert ('phase="Partial" PHOTO frames=3 [1/500][1/1000][1/2000]', "warning", "trigger", 1) in logs
    assert [payload for event, payload in events if event == "audio_play"] == [
        {"filename": "human_wav/sequence_started.wav", "source": "trigger", "rig_id": 1}
    ]
    assert not any(event == "trigger_phase" and payload["phase"] == "diamond_ring"
                   for event, payload in events)
    assert service.state.snapshot("trigger")["rigs"]["1"]["frames_reported"] == 3
