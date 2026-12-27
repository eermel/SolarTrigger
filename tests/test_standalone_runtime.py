from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import json
import socket
import time
import threading
from types import SimpleNamespace

import pytest

import backend.runtime_daemon as runtime_daemon
import backend.runtime_rpc as runtime_rpc
from backend.camera_worker_runtime import CameraWorkerRuntime
from backend.runtime_daemon import (
    RuntimeController,
    RuntimeEventJournal,
    RuntimeLogJournal,
    RuntimeUnixServer,
)
from backend.runtime_rpc import (
    RemoteCameraWorkerRuntime,
    RemoteTriggerService,
    RuntimeClient,
    RuntimeOutcomeUnknownError,
    RuntimeUnavailableError,
    _from_wire,
    _to_wire,
)
from backend.state_store import StateStore


class _StaticController:
    def __init__(self):
        self.gps = {
            "connected": True,
            "synced": True,
            "lat": 48.0,
            "lon": 2.0,
            "sync_time": "2026-09-22T20:30:46+00:00",
            "timezone": "UTC+2.0",
        }
        self.trigger = {
            "running": True,
            "phase": "totality",
            "rigs": {
                "1": {
                    "running": True,
                    "phase": "totality",
                    "mode": "real",
                    "speed": 1.0,
                },
                "2": {
                    "running": False,
                    "phase": "idle",
                    "mode": None,
                    "speed": None,
                },
                "3": {
                    "running": False,
                    "phase": "idle",
                    "mode": None,
                    "speed": None,
                },
                "4": {
                    "running": False,
                    "phase": "idle",
                    "mode": None,
                    "speed": None,
                },
            },
        }

    def dispatch(self, operation, payload):
        if operation == "trigger.status":
            return {
                "pid": 4242,
                "trigger": self.trigger,
                "gps": self.gps,
            }
        if operation == "trigger.is_active_or_starting":
            rig = self.trigger["rigs"].get(str(payload["rig_id"]), {})
            return bool(rig.get("running"))
        if operation == "trigger.any_active_or_starting":
            return True
        if operation == "ping":
            return {"status": "ok", "pid": 4242}
        raise ValueError(operation)


@pytest.fixture
def runtime_server(tmp_path):
    socket_path = tmp_path / "runtime.sock"
    server = RuntimeUnixServer(str(socket_path), _StaticController())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield socket_path
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_runtime_wire_codec_preserves_datetime_and_namespace():
    value = SimpleNamespace(
        datetime_utc=datetime(2026, 9, 22, 19, 0, tzinfo=timezone.utc),
        nested={"items": [1, 2, 3]},
    )

    decoded = _from_wire(_to_wire(value))

    assert isinstance(decoded, SimpleNamespace)
    assert decoded.datetime_utc == value.datetime_utc
    assert decoded.nested == {"items": [1, 2, 3]}


def test_portal_restart_reattaches_to_live_trigger(runtime_server, tmp_path):
    first_state = StateStore(tmp_path / "portal-1.json")
    first = RemoteTriggerService(
        first_state,
        socket_path=str(runtime_server),
    )
    assert first.sync_state() is True
    assert first_state.snapshot("trigger")["rigs"]["1"]["phase"] == "totality"

    # Model a fresh Gunicorn process: its local StateStore starts idle, while
    # the autonomous runtime keeps the active sequence.
    second_state = StateStore(tmp_path / "portal-2.json")
    assert second_state.snapshot("trigger")["rigs"]["1"]["running"] is False

    second = RemoteTriggerService(
        second_state,
        socket_path=str(runtime_server),
    )
    assert second.sync_state() is True

    restored = second_state.snapshot("trigger")
    assert restored["running"] is True
    assert restored["rigs"]["1"] == {
        "running": True,
        "phase": "totality",
        "mode": "real",
        "speed": 1.0,
    }
    assert second.any_active_or_starting() is True
    assert second.is_active_or_starting(1) is True
    assert second_state.snapshot("gps") == first._client.call(
        "trigger.status"
    )["gps"]
    assert second_state.snapshot("gps")["synced"] is True


def test_runtime_client_ping(runtime_server):
    client = RuntimeClient(str(runtime_server))
    assert client.call("ping") == {"status": "ok", "pid": 4242}


def test_camera_runtime_getter_uses_rpc_facade_in_portal_mode(monkeypatch):
    import backend.runtime_rpc as rpc
    import backend.camera_worker_runtime as workers

    monkeypatch.setenv("SOLARTRIGGER_RUNTIME_CLIENT", "1")
    monkeypatch.setenv(
        "SOLARTRIGGER_RUNTIME_SOCKET",
        "/tmp/solartrigger-test-runtime.sock",
    )
    monkeypatch.setattr(rpc, "_remote_camera_runtime", None)

    runtime = workers.get_camera_worker_runtime()

    assert isinstance(runtime, RemoteCameraWorkerRuntime)
    assert runtime._client.socket_path == "/tmp/solartrigger-test-runtime.sock"


def test_install_script_defines_separate_runtime_and_portal_services():
    root = Path(__file__).resolve().parents[1]
    script = (root / "install" / "install_solareclipse.sh").read_text(
        encoding="utf-8"
    )

    assert "solartrigger-runtime.service" in script
    assert "ExecStart=$VENV_DIR/bin/python -m backend.runtime_daemon" in script
    assert 'Environment="SOLARTRIGGER_RUNTIME_CLIENT=1"' in script
    assert 'Environment="SOLARTRIGGER_RUNTIME_SOCKET=/run/solartrigger/runtime.sock"' in script
    portal = script.split(
        "cat > /etc/systemd/system/solareclipse.service <<EOL", 1
    )[1].split("\nEOL", 1)[0]
    assert "Requires=solartrigger-runtime.service" not in portal
    assert "Wants=network.target solartrigger-indi.service solartrigger-runtime.service" in portal
    assert "After=network.target local-fs.target solartrigger-indi.service solartrigger-runtime.service" in portal


def test_installers_share_camera_ipc_with_portal_group():
    root = Path(__file__).resolve().parents[1]
    fresh = (root / "install" / "install_solareclipse.sh").read_text(
        encoding="utf-8"
    )
    migration = (
        root / "install" / "install_standalone_runtime_service.sh"
    ).read_text(encoding="utf-8")

    for script in (fresh, migration):
        assert (
            'Environment="SOLARTRIGGER_CAMERA_IPC_DIR='
            '/run/solartrigger/camera-ipc"'
        ) in script
        assert "-m 0750 /run/solartrigger/camera-ipc" in script


def test_offline_update_switches_release_then_reboots():
    root = Path(__file__).resolve().parents[1]
    script = (root / "install" / "solartrigger-release-update").read_text(
        encoding="utf-8"
    )

    switch = script.index('alink "$destination" "$ACTIVE"')
    reboot = script.index('/usr/bin/systemctl reboot')
    assert switch < reboot
    assert 'systemctl restart "$RUNTIME_SERVICE"' not in script
    assert 'systemctl restart "$PORTAL_SERVICE"' not in script


class _CameraWorkerStub:
    def __init__(self, *, rig_id, clock, log_fn):
        self.rig_id = rig_id
        self.started = False
        self.stopped = False
        self.config = None

    def configure_camera(self, config):
        self.config = config

    def start(self):
        self.started = True

    def stop(self, timeout=None):
        self.stopped = True


class _IpcServerStub:
    def __init__(self, runtime, *, clock, log_fn):
        self.socket_path = "/tmp/test-camera-ipc.sock"
        self.sessions = set()

    def start(self):
        return None

    def stop(self, timeout=None):
        return None

    def activate_session(self, session_id, rig_ids=None):
        self.sessions.add(session_id)

    def revoke_session(self, session_id):
        self.sessions.remove(session_id)


def _camera_config():
    return {
        "rigs": [
            {
                "rig_id": 1,
                "enabled": True,
                "devices": {
                    "camera": {
                        "backend": "profile",
                        "manufacturer": "Test",
                        "model": "Camera",
                    }
                },
            }
        ]
    }


def test_idle_camera_workers_can_be_released_for_characterization():
    runtime = CameraWorkerRuntime(
        worker_factory=_CameraWorkerStub,
        ipc_server_factory=_IpcServerStub,
    )
    runtime.reconcile(_camera_config())
    worker = runtime.get_for_rig(1)

    assert worker is not None
    assert worker.started is True

    runtime.release_idle_workers()

    assert worker.stopped is True
    assert runtime.get_for_rig(1) is None
    assert runtime.active_camera_rig_ids() == ()


def test_camera_workers_cannot_be_released_during_trigger_lease():
    runtime = CameraWorkerRuntime(
        worker_factory=_CameraWorkerStub,
        ipc_server_factory=_IpcServerStub,
    )
    runtime.reconcile(_camera_config())
    session = runtime.open_ipc_session([1])

    with pytest.raises(RuntimeError, match="trigger IPC session"):
        runtime.release_idle_workers()

    assert runtime.get_for_rig(1) is not None
    runtime.close_ipc_session(session.session_id)
    runtime.shutdown()


class _SessionClosingRuntime:
    def __init__(self):
        self.closed = []

    def close_ipc_session(self, session_id):
        self.closed.append(session_id)


def test_portal_session_cleanup_only_revokes_rpc_owned_leases():
    controller = RuntimeController.__new__(RuntimeController)
    controller.camera_runtime = _SessionClosingRuntime()
    controller._portal_camera_sessions = {"validation-a", "validation-b"}
    controller._portal_camera_sessions_lock = threading.RLock()

    revoked = controller.dispatch("camera.revoke_portal_sessions", {})

    assert revoked == 2
    assert set(controller.camera_runtime.closed) == {
        "validation-a",
        "validation-b",
    }
    assert controller._portal_camera_sessions == set()


def test_runtime_log_journal_is_sequenced_and_cursor_based():
    journal = RuntimeLogJournal(size=3)
    journal.append("one", "info", "trigger", rig_id=1)
    journal.append("two", "warning", "trigger", rig_id=1)
    journal.append("three", "info", "camera", rig_id=1)
    journal.append("four", "error", "trigger", rig_id=1)

    result = journal.read(after_seq=2, limit=10)

    assert [entry["seq"] for entry in result["entries"]] == [3, 4]
    assert [entry["text"] for entry in result["entries"]] == ["three", "four"]
    assert result["latest_seq"] == 4
    assert result["oldest_seq"] == 2


def test_runtime_event_journal_preserves_audio_event_order():
    journal = RuntimeEventJournal(size=10)
    journal.append(
        "audio_play",
        {"filename": "human_wav/first_contact_minus_1m.wav", "rig_id": 1},
    )
    journal.append(
        "trigger_phase",
        {"phase": "partial", "rig_id": 1},
    )

    result = journal.read(after_seq=0, limit=10)

    assert [entry["seq"] for entry in result["entries"]] == [1, 2]
    assert result["entries"][0]["event"] == "audio_play"
    assert result["entries"][0]["payload"]["rig_id"] == 1
    assert result["entries"][1]["event"] == "trigger_phase"


def test_runtime_controller_exposes_logs_and_ui_events_without_portal():
    controller = RuntimeController.__new__(RuntimeController)
    controller.runtime_id = "runtime-test"
    controller.log_journal = RuntimeLogJournal()
    controller.event_journal = RuntimeEventJournal()

    controller._runtime_log("capture continues", "warning", "trigger", rig_id=1)
    controller._runtime_emit(
        "audio_play",
        {"filename": "human_wav/totality_minus_1m.wav", "source": "trigger", "rig_id": 1},
    )

    logs = controller.dispatch("logs.read", {"after_seq": 0, "limit": 10})
    events = controller.dispatch("events.read", {"after_seq": 0, "limit": 10})
    relay = controller.dispatch(
        "relay.read",
        {"log_after_seq": 0, "event_after_seq": 0, "limit": 10},
    )

    assert logs["runtime_id"] == "runtime-test"
    assert logs["entries"][0]["text"] == "capture continues"
    assert events["runtime_id"] == "runtime-test"
    assert events["entries"][0]["event"] == "audio_play"
    assert relay["runtime_id"] == "runtime-test"
    assert relay["logs"]["entries"][0]["seq"] == 1
    assert relay["events"]["entries"][0]["payload"]["source"] == "trigger"


def test_standalone_runtime_does_not_discard_trigger_ui_events():
    root = Path(__file__).resolve().parents[1]
    source = (root / "backend" / "runtime_daemon.py").read_text(encoding="utf-8")

    assert "emit_fn=self._runtime_emit" in source
    assert "emit_fn=lambda event, payload: None" not in source


def test_portal_runtime_relay_skips_stale_audio_on_first_attachment():
    root = Path(__file__).resolve().parents[1]
    source = (root / "flask_app" / "app.py").read_text(encoding="utf-8")

    assert "def _thread_runtime_relay():" in source
    assert "if initial or first_attachment or event_gap:" in source
    assert "socketio.emit(event, payload, namespace=\"/\")" in source


def test_runtime_migration_upgrades_legacy_wsgi_entrypoint():
    root = Path(__file__).resolve().parents[1]
    script = (
        root
        / "install"
        / "install_standalone_runtime_service.sh"
    ).read_text(encoding="utf-8")

    assert 'cat > "$APP_DIR/wsgi.py"' in script
    assert "from app import app, socketio, start_background_threads" in script
    assert "start_background_threads()" in script


def test_runtime_migration_installs_central_indi_service():
    root = Path(__file__).resolve().parents[1]
    script = (
        root
        / "install"
        / "install_standalone_runtime_service.sh"
    ).read_text(encoding="utf-8")

    assert "solartrigger-indi.service" in script
    assert "backend.indi_server_daemon" in script
    assert "configs/indi_default.json" in script
    assert "After=network.target local-fs.target solartrigger-indi.service" in script
    assert "systemctl restart solartrigger-indi.service" in script
    assert "systemctl disable --now indiserver-eqmod.service" in script


def test_runtime_status_refreshes_and_exposes_current_runtime_gps(tmp_path):
    controller = RuntimeController.__new__(RuntimeController)
    controller.state_file = tmp_path / "state.json"
    controller.started_utc = datetime(2026, 9, 22, 20, 0, tzinfo=timezone.utc)
    controller.state = StateStore(controller.state_file)

    controller.state.update_section(
        "gps",
        {
            "connected": False,
            "synced": False,
            "sync_time": None,
        },
        persist=True,
    )

    persisted = StateStore(controller.state_file)
    persisted.update_section(
        "gps",
        {
            "connected": True,
            "synced": True,
            "lat": 48.0,
            "lon": 2.0,
            "sync_time": "2026-09-22T20:30:46+00:00",
            "timezone": "UTC+2.0",
        },
        persist=True,
    )

    controller.trigger = SimpleNamespace(
        is_active_or_starting=lambda _rig_id: False,
    )

    result = controller.dispatch("trigger.status", {})

    assert result["gps"]["synced"] is True
    assert result["gps"]["sync_time"] == "2026-09-22T20:30:46+00:00"


def test_runtime_camera_ipc_uses_shared_runtime_directory(
    tmp_path,
    monkeypatch,
):
    runtime_socket = tmp_path / "runtime.sock"
    monkeypatch.delenv(
        "SOLARTRIGGER_RUNTIME_SOCKET",
        raising=False,
    )
    monkeypatch.delenv(
        "SOLARTRIGGER_CAMERA_IPC_DIR",
        raising=False,
    )

    controller = RuntimeController(
        tmp_path,
        restore_recovery=False,
        runtime_socket_path=runtime_socket,
    )

    factory = controller.camera_runtime._ipc_server_factory
    camera_ipc = factory(
        controller.camera_runtime,
        clock=None,
        log_fn=lambda _message: None,
    )
    assert camera_ipc.socket_path.parent == tmp_path / "camera-ipc"
    assert camera_ipc.socket_path.parent.is_dir()
    assert (
        camera_ipc.socket_path.parent.stat().st_mode & 0o777
    ) == 0o750

    camera_ipc.start()
    try:
        assert (camera_ipc.socket_path.stat().st_mode & 0o777) == 0o660
    finally:
        camera_ipc.stop()


def test_runtime_main_passes_socket_path_to_controller(
    tmp_path,
    monkeypatch,
):
    socket_path = tmp_path / "runtime.sock"
    captured = {}

    class ControllerProbe:
        def __init__(
            self,
            _root,
            *,
            restore_recovery=True,
            runtime_socket_path=None,
        ):
            captured["restore_recovery"] = restore_recovery
            captured["runtime_socket_path"] = runtime_socket_path

        def _restore_trigger_journal_state(self):
            raise RuntimeError("stop after construction")

        def shutdown(self):
            pass

    monkeypatch.setattr(runtime_daemon, "RuntimeController", ControllerProbe)

    with pytest.raises(RuntimeError, match="stop after construction"):
        runtime_daemon.main(
            [
                "--socket",
                str(socket_path),
                "--root",
                str(tmp_path),
            ]
        )

    assert captured == {
        "restore_recovery": False,
        "runtime_socket_path": str(socket_path),
    }


def test_runtime_captures_persisted_gps_marker_before_boot_reset(tmp_path):
    state_path = tmp_path / "var" / "state" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    persisted = StateStore(state_path)
    persisted.update_section(
        "gps",
        {
            "connected": True,
            "synced": True,
            "sync_time": "2026-09-20T12:34:56+00:00",
        },
        persist=True,
    )

    controller = RuntimeController(
        tmp_path,
        restore_recovery=False,
    )

    assert controller._boot_gps_sync_marker == "2026-09-20T12:34:56+00:00"
    gps = controller.state.snapshot("gps")
    assert gps["synced"] is False
    assert gps["sync_time"] is None


def _runtime_controller_for_gps_refresh(tmp_path, *, started_utc, boot_marker):
    controller = RuntimeController.__new__(RuntimeController)
    controller.state_file = tmp_path / "state.json"
    controller.started_utc = started_utc
    controller._boot_gps_sync_marker = boot_marker
    controller.state = StateStore(controller.state_file)
    controller.state.update_section(
        "gps",
        {
            "connected": False,
            "synced": False,
            "sync_time": None,
        },
        persist=True,
    )
    controller.trigger = SimpleNamespace(
        is_active_or_starting=lambda _rig_id: False,
    )
    return controller


def test_runtime_accepts_gps_sync_after_backward_clock_correction(tmp_path):
    controller = _runtime_controller_for_gps_refresh(
        tmp_path,
        started_utc=datetime(2030, 1, 1, tzinfo=timezone.utc),
        boot_marker="2026-01-01T00:00:00+00:00",
    )

    persisted = StateStore(controller.state_file)
    persisted.update_section(
        "gps",
        {
            "connected": True,
            "synced": True,
            "lat": 25.0,
            "lon": 32.0,
            "sync_time": "2027-08-02T09:00:00+00:00",
            "timezone": "UTC+2",
        },
        persist=True,
    )

    result = controller.dispatch("trigger.status", {})

    assert result["gps"]["synced"] is True
    assert result["gps"]["sync_time"] == "2027-08-02T09:00:00+00:00"


def test_runtime_rejects_boot_generation_gps_sync_even_if_wall_clock_is_future(
    tmp_path,
):
    old_sync = "2035-01-01T00:00:00+00:00"
    controller = _runtime_controller_for_gps_refresh(
        tmp_path,
        started_utc=datetime(2030, 1, 1, tzinfo=timezone.utc),
        boot_marker=old_sync,
    )

    persisted = StateStore(controller.state_file)
    persisted.update_section(
        "gps",
        {
            "connected": True,
            "synced": True,
            "lat": 48.0,
            "lon": 2.0,
            "sync_time": old_sync,
            "timezone": "UTC+1",
        },
        persist=True,
    )

    result = controller.dispatch("trigger.status", {})

    assert result["gps"]["synced"] is False
    assert result["gps"]["sync_time"] is None


def test_runtime_trigger_snapshot_exposes_active_input_filenames(tmp_path):
    controller = RuntimeController.__new__(RuntimeController)
    controller.state = StateStore(tmp_path / "runtime-state.json")
    controller.trigger = SimpleNamespace(
        active_inputs_snapshot=lambda: {
            "1": {
                "circumstances_file": "debug_rig_1.json",
                "photo_file": "photo_setup.json",
                "exposure_opt_file": "expo.json",
            }
        },
        is_active_or_starting=lambda rig_id: rig_id == 1,
    )

    snapshot = controller._trigger_snapshot()

    assert snapshot["rigs"]["1"]["running"] is True
    assert snapshot["rigs"]["1"]["inputs"] == {
        "circumstances_file": "debug_rig_1.json",
        "photo_file": "photo_setup.json",
        "exposure_opt_file": "expo.json",
    }
    assert snapshot["rigs"]["2"]["inputs"] == {}



def test_rollback_does_not_downgrade_root_maintenance_helper():
    root = Path(__file__).resolve().parents[1]
    script = (root / "install" / "solartrigger-release-update").read_text(
        encoding="utf-8"
    )

    rollback = script.split("rollback_release() {", 1)[1].split(
        'case "${1:-}" in', 1
    )[0]
    assert 'alink "$rollback_destination" "$ACTIVE"' in rollback
    assert "refresh_root_helpers" not in rollback



def test_legacy_migration_restores_active_path_before_shared_moves():
    root = Path(__file__).resolve().parents[1]
    script = (root / "install" / "solartrigger-release-update").read_text(
        encoding="utf-8"
    )

    migration = script.split("migrate_legacy_layout() {", 1)[1].split(
        "validate_and_extract() {", 1
    )[0]

    move_active = migration.index('mv -- "$ACTIVE" "$destination"')
    relink_active = migration.index('alink "$destination" "$ACTIVE"')
    move_var = migration.index('mv -- "$destination/var" "$SHARED_VAR"')
    move_venv = migration.index('mv -- "$destination/venv" "$SHARED_VENV"')

    assert move_active < relink_active < move_var
    assert move_active < relink_active < move_venv



def test_web_release_install_does_not_replace_root_helpers():
    root = Path(__file__).resolve().parents[1]
    script = (root / "install" / "solartrigger-release-update").read_text(
        encoding="utf-8"
    )

    assert "refresh_root_helpers" not in script
    assert "/usr/local/sbin/solartrigger-release-update.next" not in script
    assert "/usr/local/sbin/solartrigger-system-update" not in script


def _serve_runtime_server(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


def test_runtime_rpc_stalled_client_times_out_and_releases_only_slot(tmp_path):
    socket_path = tmp_path / "bounded-runtime.sock"
    server = RuntimeUnixServer(
        str(socket_path),
        _StaticController(),
        max_connections=1,
        io_timeout_s=0.05,
    )
    thread = _serve_runtime_server(server)
    blocker = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        blocker.connect(str(socket_path))
        # connect() only queues the socket; it does not mean the handler has
        # started its read timeout. Wait for the actual server-side close,
        # then for the handler to return its connection slot.
        blocker.settimeout(2.0)
        assert blocker.recv(1) == b""
        assert server.wait_for_idle(2.0)

        client = RuntimeClient(str(socket_path), timeout=0.5)
        assert client.call("ping") == {"status": "ok", "pid": 4242}
    finally:
        blocker.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_runtime_rpc_rejects_excess_live_connections_without_spawning_more_threads(
    tmp_path,
):
    socket_path = tmp_path / "bounded-runtime.sock"
    server = RuntimeUnixServer(
        str(socket_path),
        _StaticController(),
        max_connections=1,
        io_timeout_s=2.0,
    )
    admitted = threading.Event()
    finish_request = server.finish_request

    def observed_finish_request(request, address):
        admitted.set()
        return finish_request(request, address)

    server.finish_request = observed_finish_request
    thread = _serve_runtime_server(server)
    blocker = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        blocker.connect(str(socket_path))
        assert admitted.wait(timeout=2.0)

        client = RuntimeClient(str(socket_path), timeout=0.2)
        with pytest.raises(RuntimeUnavailableError):
            client.call("ping")

        blocker.close()
        assert server.wait_for_idle(2.0)
        assert RuntimeClient(str(socket_path), timeout=0.5).call("ping") == {
            "status": "ok",
            "pid": 4242,
        }
    finally:
        blocker.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_second_runtime_cannot_replace_live_socket(tmp_path):
    socket_path = tmp_path / "owned-runtime.sock"
    first = RuntimeUnixServer(str(socket_path), _StaticController())
    thread = threading.Thread(target=first.serve_forever, daemon=True)
    thread.start()
    try:
        assert RuntimeClient(str(socket_path), timeout=0.5).call("ping") == {
            "status": "ok",
            "pid": 4242,
        }

        with pytest.raises(RuntimeError, match="already active"):
            RuntimeUnixServer(str(socket_path), _StaticController())

        # The first runtime remains reachable through the original pathname.
        assert RuntimeClient(str(socket_path), timeout=0.5).call("ping") == {
            "status": "ok",
            "pid": 4242,
        }
    finally:
        first.shutdown()
        first.server_close()
        thread.join(timeout=2)


def test_runtime_replaces_only_stale_owned_socket(tmp_path):
    socket_path = tmp_path / "stale-runtime.sock"
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(socket_path))
    stale.close()

    server = RuntimeUnixServer(str(socket_path), _StaticController())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert RuntimeClient(str(socket_path), timeout=0.5).call("ping") == {
            "status": "ok",
            "pid": 4242,
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_runtime_refuses_to_replace_non_socket_endpoint(tmp_path):
    socket_path = tmp_path / "runtime.sock"
    socket_path.write_text("do not delete", encoding="utf-8")

    with pytest.raises(RuntimeError, match="not a socket"):
        RuntimeUnixServer(str(socket_path), _StaticController())

    assert socket_path.read_text(encoding="utf-8") == "do not delete"


def test_runtime_refuses_to_follow_socket_symlink(tmp_path):
    target = tmp_path / "target.sock"
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(target))
    stale.close()

    socket_path = tmp_path / "runtime.sock"
    socket_path.symlink_to(target)

    with pytest.raises(RuntimeError, match="not a socket"):
        RuntimeUnixServer(str(socket_path), _StaticController())

    assert socket_path.is_symlink()
    assert target.exists()


def test_runtime_main_claims_socket_before_constructing_controller(
    tmp_path,
    monkeypatch,
):
    socket_path = tmp_path / "runtime-main.sock"
    first = RuntimeUnixServer(str(socket_path), _StaticController())
    thread = threading.Thread(target=first.serve_forever, daemon=True)
    thread.start()
    constructed = []

    class ShouldNotConstruct:
        def __init__(self, *args, **kwargs):
            constructed.append((args, kwargs))
            raise AssertionError("controller must not be constructed")

    monkeypatch.setattr(runtime_daemon, "RuntimeController", ShouldNotConstruct)
    try:
        with pytest.raises(RuntimeError, match="already active"):
            runtime_daemon.main(
                [
                    "--socket",
                    str(socket_path),
                    "--root",
                    str(tmp_path),
                ]
            )
        assert constructed == []
    finally:
        first.shutdown()
        first.server_close()
        thread.join(timeout=2)


def test_runtime_main_binds_endpoint_before_trigger_recovery(
    tmp_path,
    monkeypatch,
):
    socket_path = tmp_path / "runtime-main.sock"
    events = []

    class RecoveryProbeController:
        def __init__(
            self,
            _root,
            *,
            restore_recovery=True,
            runtime_socket_path=None,
        ):
            events.append(
                ("construct", restore_recovery, runtime_socket_path)
            )

        def _restore_trigger_journal_state(self):
            events.append(("recover", socket_path.is_socket()))
            raise RuntimeError("synthetic recovery failure")

        def shutdown(self):
            events.append(("shutdown", True))

    monkeypatch.setattr(
        runtime_daemon,
        "RuntimeController",
        RecoveryProbeController,
    )

    with pytest.raises(RuntimeError, match="synthetic recovery failure"):
        runtime_daemon.main(
            [
                "--socket",
                str(socket_path),
                "--root",
                str(tmp_path),
            ]
        )

    assert events == [
        ("construct", False, str(socket_path)),
        ("recover", True),
        ("shutdown", True),
    ]
    assert not socket_path.exists()


def _shutdown_test_controller(trigger, camera_runtime):
    controller = RuntimeController.__new__(RuntimeController)
    controller.trigger = trigger
    controller.camera_runtime = camera_runtime
    controller._shutdown_lock = threading.Lock()
    controller._shutdown = False
    return controller


def test_runtime_shutdown_retries_camera_cleanup_after_failure():
    class IdleTrigger:
        def is_active_or_starting(self, _rig_id):
            return False

    class RetryCameraRuntime:
        def __init__(self):
            self.calls = 0

        def shutdown(self):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("camera owner still alive")

    camera = RetryCameraRuntime()
    controller = _shutdown_test_controller(IdleTrigger(), camera)

    with pytest.raises(RuntimeError, match="camera owner still alive"):
        controller.shutdown()

    assert controller._shutdown is False
    assert camera.calls == 1

    controller.shutdown()

    assert controller._shutdown is True
    assert camera.calls == 2

    controller.shutdown()
    assert camera.calls == 2


def test_runtime_shutdown_keeps_camera_ownership_while_trigger_survives_force_stop():
    class SurvivingTrigger:
        def __init__(self):
            self.active = True
            self.stop_calls = []

        def is_active_or_starting(self, rig_id):
            return rig_id == 1 and self.active

        def stop(self, rig_id, force=False):
            self.stop_calls.append((rig_id, force))
            return {
                "status": "stopping",
                "rig_id": rig_id,
                "forced": force,
                "still_running": True,
            }

    class CameraRuntime:
        def __init__(self):
            self.calls = 0

        def shutdown(self):
            self.calls += 1

    trigger = SurvivingTrigger()
    camera = CameraRuntime()
    controller = _shutdown_test_controller(trigger, camera)

    with pytest.raises(RuntimeError, match="Trigger still owns runtime state"):
        controller.shutdown()

    assert trigger.stop_calls == [(1, True)]
    assert camera.calls == 0
    assert controller._shutdown is False

    trigger.active = False
    controller.shutdown()

    assert camera.calls == 1
    assert controller._shutdown is True


def test_runtime_shutdown_does_not_release_camera_after_force_stop_exception():
    class FailingStopTrigger:
        def __init__(self):
            self.active = True

        def is_active_or_starting(self, rig_id):
            return rig_id == 1 and self.active

        def stop(self, rig_id, force=False):
            self.active = False
            raise RuntimeError("synthetic stop failure")

    class CameraRuntime:
        def __init__(self):
            self.calls = 0

        def shutdown(self):
            self.calls += 1

    trigger = FailingStopTrigger()
    camera = CameraRuntime()
    controller = _shutdown_test_controller(trigger, camera)

    with pytest.raises(RuntimeError, match="FORCE STOP failed"):
        controller.shutdown()

    assert camera.calls == 0
    assert controller._shutdown is False

    controller.shutdown()

    assert camera.calls == 1
    assert controller._shutdown is True


def test_runtime_server_close_does_not_unlink_replacement_socket(tmp_path):
    socket_path = tmp_path / "runtime-race.sock"
    server = RuntimeUnixServer(str(socket_path), _StaticController())

    # Simulate a replacement endpoint appearing in the close/unlink window.
    socket_path.unlink()
    replacement = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    replacement.bind(str(socket_path))
    try:
        replacement_stat = socket_path.lstat()

        server.server_close()

        current = socket_path.lstat()
        assert (current.st_dev, current.st_ino) == (
            replacement_stat.st_dev,
            replacement_stat.st_ino,
        )
    finally:
        replacement.close()
        socket_path.unlink(missing_ok=True)


def test_runtime_shutdown_waits_for_admitted_rpc_handler(tmp_path):
    class BlockingController:
        def __init__(self):
            self.entered = threading.Event()
            self.release = threading.Event()

        def dispatch(self, operation, payload):
            if operation != "block":
                return {"status": "ok"}
            self.entered.set()
            self.release.wait(2.0)
            return {"done": True}

    controller = BlockingController()
    socket_path = tmp_path / "drain-runtime.sock"
    server = RuntimeUnixServer(
        str(socket_path),
        controller,
        max_connections=2,
        io_timeout_s=1.0,
    )
    server_thread = _serve_runtime_server(server)
    client_errors = []

    def call_blocking_rpc():
        try:
            RuntimeClient(str(socket_path), timeout=1.0).call("block")
        except Exception as exc:
            client_errors.append(exc)

    client_thread = threading.Thread(target=call_blocking_rpc)
    client_thread.start()
    try:
        assert controller.entered.wait(0.5)

        server.begin_shutdown()

        assert server.wait_for_idle(0.05) is False

        with pytest.raises(RuntimeUnavailableError):
            RuntimeClient(str(socket_path), timeout=0.2).call("ping")

        controller.release.set()
        assert server.wait_for_idle(1.0) is True
    finally:
        controller.release.set()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)
        client_thread.join(timeout=2)

    assert not client_thread.is_alive()


def test_runtime_main_skips_controller_cleanup_if_rpc_handlers_do_not_drain(
    tmp_path,
    monkeypatch,
):
    events = []

    class FakeController:
        def __init__(
            self,
            _root,
            *,
            restore_recovery=True,
            runtime_socket_path=None,
        ):
            events.append(
                (
                    "controller.construct",
                    restore_recovery,
                    runtime_socket_path,
                )
            )

        def _restore_trigger_journal_state(self):
            events.append(("controller.restore", True))

        def shutdown(self):
            events.append(("controller.shutdown", True))

    class FakeServer:
        def __init__(self, _socket, controller):
            self.controller = controller
            events.append(("server.construct", controller))

        def begin_shutdown(self):
            events.append(("server.begin_shutdown", True))

        def shutdown(self):
            events.append(("server.shutdown", True))

        def serve_forever(self, poll_interval=0.2):
            events.append(("server.serve", poll_interval))

        def server_close(self):
            events.append(("server.close", True))

        def wait_for_idle(self, timeout):
            events.append(("server.drain", timeout))
            return False

    monkeypatch.setattr(runtime_daemon, "RuntimeController", FakeController)
    monkeypatch.setattr(runtime_daemon, "RuntimeUnixServer", FakeServer)

    with pytest.raises(
        RuntimeError,
        match="runtime RPC handlers did not drain before shutdown",
    ):
        runtime_daemon.main(
            [
                "--socket",
                str(tmp_path / "runtime.sock"),
                "--root",
                str(tmp_path),
            ]
        )

    assert ("controller.shutdown", True) not in events
    assert any(item[0] == "server.drain" for item in events)


def test_runtime_server_signal_exit_request_stops_serve_forever_without_helper_thread(
    tmp_path,
):
    socket_path = tmp_path / "signal-exit-runtime.sock"
    server = RuntimeUnixServer(str(socket_path), _StaticController())
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        assert RuntimeClient(str(socket_path), timeout=0.5).call("ping") == {
            "status": "ok",
            "pid": 4242,
        }

        server.request_serve_forever_exit()
        thread.join(timeout=1.0)

        assert not thread.is_alive()
        assert server._closing is True
    finally:
        server.server_close()
        thread.join(timeout=1.0)

    assert not socket_path.exists()


def test_runtime_shutdown_does_not_release_camera_if_force_stop_thread_cannot_start(
    monkeypatch,
):
    class ActiveTrigger:
        def __init__(self):
            self.active = True
            self.stop_calls = []

        def is_active_or_starting(self, rig_id):
            return rig_id == 1 and self.active

        def stop(self, rig_id, force=False):
            self.stop_calls.append((rig_id, force))
            self.active = False

    class CameraRuntime:
        def __init__(self):
            self.calls = 0

        def shutdown(self):
            self.calls += 1

    class FailingThread:
        def __init__(self, **kwargs):
            self.name = kwargs.get("name")

        def start(self):
            raise RuntimeError("synthetic shutdown thread start failure")

    trigger = ActiveTrigger()
    camera = CameraRuntime()
    controller = _shutdown_test_controller(trigger, camera)

    with monkeypatch.context() as scoped:
        scoped.setattr(runtime_daemon.threading, "Thread", FailingThread)
        with pytest.raises(
            RuntimeError,
            match="FORCE STOP worker failed to start",
        ):
            controller.shutdown()

    assert trigger.stop_calls == []
    assert camera.calls == 0
    assert controller._shutdown is False

    trigger.active = False
    controller.shutdown()

    assert camera.calls == 1
    assert controller._shutdown is True


def test_runtime_rpc_request_id_deduplicates_lost_response(tmp_path):
    class CountingController:
        def __init__(self):
            self.calls = 0

        def dispatch(self, operation, payload):
            assert operation == "mutate"
            assert payload == {"value": 7}
            self.calls += 1
            time.sleep(0.05)
            return {"calls": self.calls}

    controller = CountingController()
    socket_path = tmp_path / "dedup-runtime.sock"
    server = RuntimeUnixServer(str(socket_path), controller)
    thread = _serve_runtime_server(server)
    request_id = "dedup-request-1"

    raw = (
        json.dumps({
            "request_id": request_id,
            "operation": "mutate",
            "payload": {"value": 7},
        })
        + "\n"
    ).encode("utf-8")

    abandoned = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        abandoned.connect(str(socket_path))
        abandoned.sendall(raw)
    finally:
        abandoned.close()

    try:
        result = RuntimeClient(str(socket_path), timeout=1.0).call(
            "mutate",
            {"value": 7},
            request_id=request_id,
        )
        assert result == {"calls": 1}
        assert controller.calls == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_runtime_client_retries_same_request_id_then_reports_unknown(monkeypatch):
    sent_request_ids = []

    class SilentSocket:
        def settimeout(self, _timeout):
            pass

        def connect(self, _path):
            pass

        def sendall(self, raw):
            sent_request_ids.append(
                json.loads(raw.decode("utf-8"))["request_id"]
            )

        def recv(self, _size):
            return b""

        def close(self):
            pass

    monkeypatch.setattr(
        runtime_rpc.socket,
        "socket",
        lambda *_args, **_kwargs: SilentSocket(),
    )

    client = RuntimeClient("/tmp/runtime-never-replies.sock", timeout=0.1)
    with pytest.raises(RuntimeOutcomeUnknownError) as caught:
        client.call("trigger.start", {"rig_id": 1})

    assert caught.value.code == "RPC_OUTCOME_UNKNOWN"
    assert caught.value.operation == "trigger.start"
    assert len(sent_request_ids) == 2
    assert sent_request_ids[0] == sent_request_ids[1]
    assert caught.value.request_id == sent_request_ids[0]

def test_frontend_warns_when_runtime_acknowledgement_is_ambiguous():
    root = Path(__file__).resolve().parents[1]
    js = (
        root / "flask_app" / "static" / "js" / "solartrigger.js"
    ).read_text(encoding="utf-8")

    assert "RPC_OUTCOME_UNKNOWN" in js
    assert "acknowledgement lost" in js


def test_sony_photo_rpc_never_retransmits_on_lost_response(monkeypatch):
    calls = []
    class LostResponse:
        def settimeout(self, value): pass
        def connect(self, address): pass
        def sendall(self, value): calls.append(value)
        def recv(self, size): return b""
        def close(self): pass
    monkeypatch.setattr(runtime_rpc.socket, "socket", lambda *args: LostResponse())
    with pytest.raises(RuntimeOutcomeUnknownError):
        RuntimeClient("/irrelevant").call("camera.sony_test_photo", {
            "rig_id": 1, "mac_address": "02:00:00:00:00:01", "speed": "1/125"})
    assert len(calls) == 1


def test_runtime_diagnostic_holds_trigger_admission_lock():
    from backend.trigger_service import TriggerService
    from backend.runtime_interlock import TriggerActiveError
    from backend.generic_worker import BusyDeviceError
    trigger = TriggerService.__new__(TriggerService)
    trigger._lock = threading.RLock()
    trigger._procs = dict.fromkeys(range(1, 5))
    trigger._starting_by_rig = dict.fromkeys(range(1, 5), False)
    def work():
        result = []
        def competing_start():
            acquired = trigger._lock.acquire(blocking=False)
            result.append(acquired)
            if acquired:
                trigger._lock.release()
        other = threading.Thread(target=competing_start)
        other.start(); other.join(1)
        assert result == [False]
        return 42
    assert trigger.run_camera_diagnostic(work) == 42
    trigger._starting_by_rig[2] = True
    with pytest.raises(TriggerActiveError):
        trigger.run_camera_diagnostic(lambda: pytest.fail('must not capture'))
    trigger._starting_by_rig[2] = False
    errors = []
    def competing_diagnostic():
        try:
            trigger.run_camera_diagnostic(lambda: pytest.fail('must not capture'))
        except BusyDeviceError:
            errors.append('busy')
    with trigger._lock:
        other = threading.Thread(target=competing_diagnostic)
        other.start(); other.join(1)
    assert errors == ['busy']
