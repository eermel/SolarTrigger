"""Regression tests for the RC7 emergency control/recovery contract."""
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

from backend.state_store import StateStore
from backend.trigger_heartbeat import HeartbeatSupervisor
from backend.trigger_run_journal import TriggerRunJournal
from backend.trigger_service import TriggerService
from plugins.camera.base import CaptureResult
from scripts.eclipse_trigger import run_emergency_totality


def _service(root, *, journal=None):
    script = root / "scripts" / "eclipse_trigger.py"
    script.parent.mkdir(exist_ok=True)
    script.touch()
    configs = root / "configs"
    configs.mkdir(exist_ok=True)
    return TriggerService(
        StateStore(root / "state.json"), script, root / "today.json", configs,
        lambda *args, **kwargs: None, lambda *args: None,
        run_journal=journal,
    )


def _until(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    assert predicate(), "condition not reached before timeout"


@pytest.mark.parametrize("retry_fails", [False, True])
@pytest.mark.parametrize("setup_budget", [None, 150.0])
def test_emergency_retry_has_setup_heartbeat_and_correct_budget(retry_fails, setup_budget):
    pulses = []
    stopped = threading.Event()

    class Camera:
        initializations = 0
        captures = 0

        def initialize(self, **kwargs):
            self.initializations += 1
            assert pulses[-1] == ("phase.setup.begin", {} if setup_budget is None else {"timeout_s": setup_budget})
            if self.initializations == 2 and retry_fails:
                raise RuntimeError("USB/SDK unavailable")

        def prepare_capture(self, intent):
            return type("Prepared", (), {"estimated_total_s": 0.1})()

        def trigger_prepared(self, prepared, deadline=None):
            self.captures += 1
            if self.captures == 1:
                raise RuntimeError("capture failed")
            stopped.set()
            return CaptureResult(frames=1, planned=1)

    camera = Camera()
    stats = run_emergency_totality(
        camera,
        {"phases": {"totality": {"speeds": ["1/100"], "interval_s": 0}}},
        {"rig_id": 1, "photo": {}}, stopped, log_fn=lambda _: None,
        heartbeat_fn=lambda stage, **kw: pulses.append((stage, kw)),
        setup_timeout_s=setup_budget,
    )
    stages = [stage for stage, _ in pulses]
    error = stages.index("capture.error")
    assert stages[error + 1:error + 3] == [
        "phase.setup.begin", "phase.setup.error" if retry_fails else "phase.ready"
    ]
    assert camera.initializations == 2
    assert stats == {"errors": 1, "photos": 1}


def test_real_child_pending_override_is_delivered_after_handler(tmp_path):
    journal = TriggerRunJournal(tmp_path / "journal.json")
    service = _service(tmp_path, journal=journal)
    entry = journal.begin_run(rig_id=1, mode="real", selected={})
    service._run_ids_by_rig[1] = entry["run_id"]
    read_fd, write_fd = os.pipe()
    gate_read, gate_write = os.pipe()
    # This subprocess deliberately delays handler installation. Sending before
    # the explicit ready pulse would kill it with SIGUSR1's default action.
    proc = subprocess.Popen(
        [sys.executable, "-c", """
import os, signal, sys, time
fd = int(sys.argv[1])
os.read(int(sys.argv[2]), 1)
def override(*args):
    os.write(fd, b'emergency.begin\\n')
    sys.exit(0)
signal.signal(signal.SIGUSR1, override)
os.write(fd, b'control.ready\\n')
time.sleep(6)
sys.exit(3)
""", str(write_fd), str(gate_read)], pass_fds=(write_fd, gate_read)
    )
    os.close(write_fd)
    os.close(gate_read)
    service._procs[1] = proc
    supervisor = HeartbeatSupervisor(
        read_fd=read_fd, proc=proc, timeout_s=10,
        control_ready_fn=lambda: service._mark_control_ready(1, proc)
    ).start()
    try:
        assert service.override_totality(1)
        assert not service._override_procs
        assert proc.poll() is None
        persisted = journal.active_entries()[0]
        assert persisted["mode"] == "totality_override"
        assert persisted["totality_only"] is True
        os.write(gate_write, b"1")
        assert proc.wait(timeout=5) == 0
        _until(lambda: supervisor.emergency_entered)
        assert service._override_procs[1] is proc
    finally:
        os.close(gate_write)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
        supervisor.stop()


def test_override_queued_before_popen_and_stop_wins(tmp_path):
    journal = TriggerRunJournal(tmp_path / "journal.json")
    service = _service(tmp_path, journal=journal)
    entry = journal.begin_run(rig_id=1, mode="real", selected={})
    service._run_ids_by_rig[1] = entry["run_id"]
    service._starting_by_rig[1] = True
    service._admitted_sessions[1] = None
    assert service.start_totality_only(1) == "preempted"
    assert journal.active_entries()[0]["totality_only"] is True

    class Proc:
        signals = []
        def poll(self):
            return None
        def send_signal(self, sig):
            self.signals.append(sig)

    proc = Proc()
    service._procs[1] = proc
    service._manual_stop_requested_by_rig[1] = True
    journal.note_stop_intent(rig_id=1, run_id=entry["run_id"])
    service._mark_control_ready(1, proc)
    assert not proc.signals
    assert journal.active_entries() == ()
    assert not service.override_totality(1)


def test_persisted_override_restarts_in_emergency_not_schedule(tmp_path, monkeypatch):
    journal = TriggerRunJournal(tmp_path / "journal.json")
    service = _service(tmp_path, journal=journal)
    entry = journal.begin_run(
        rig_id=2, mode="real", selected={"photo_file": "original.json"},
        snapshot_id="snapshot", input_fingerprints={"photo": {"sha256": "abc"}},
    )
    assert journal.note_totality_override(rig_id=2, run_id=entry["run_id"])
    recovered = TriggerRunJournal(journal.path).active_entries()[0]
    calls = []
    monkeypatch.setattr(service, "start_totality_only",
                        lambda **kw: calls.append(kw) or "started")
    monkeypatch.setattr(service, "start", lambda **kw: pytest.fail("normal replay"))
    assert service.recover_persisted_run(recovered) == "started"
    assert calls[0]["_run_id"] == entry["run_id"]
    assert calls[0]["_recovery_snapshot_id"] == "snapshot"
    assert calls[0]["_recovery_input_fingerprints"] == entry["input_fingerprints"]


def test_repeated_real_scheduler_exits_keep_original_run(tmp_path, monkeypatch):
    journal = TriggerRunJournal(tmp_path / "journal.json")
    service = _service(tmp_path, journal=journal)
    config = service.configs_dir / "emergency" / "photo_totality.json"
    config.parent.mkdir()
    config.write_text('{"config_type":"emergency_totality_photo_setup","phases":{"totality":{}}}')
    count_path = tmp_path / "count"
    service.trigger_script.write_text(f"""
import os, sys, time
from pathlib import Path
fd = int(os.environ['SOLARTRIGGER_HEARTBEAT_FD'])
assert '--totality-only' in sys.argv
p = Path({str(count_path)!r})
n = int(p.read_text()) + 1 if p.exists() else 1
p.write_text(str(n))
if n > 1:
    assert os.environ['SOLARTRIGGER_RESUME_FUTURE'] == '1'
os.write(fd, b'control.ready\\nwait\\n')
if n < 4:
    time.sleep(0.1)
    sys.exit(2)
while True:
    os.write(fd, b'wait\\n')
    time.sleep(0.05)
""")
    monkeypatch.setattr(service, "_wait_recovery_backoff", lambda *args: True)
    try:
        assert service.start_totality_only(1) == "started"
        run_id = journal.active_entries()[0]["run_id"]
        _until(lambda: count_path.exists() and count_path.read_text() == "4")
        entry = journal.active_entries()[0]
        assert entry["run_id"] == run_id
        assert entry["child_recovery_count"] == 3
        assert entry["mode"] == "totality_override"
        _until(lambda: service._procs[1] is not None)
        service.stop(1)
        _until(lambda: not service.is_active_or_starting(1))
        assert journal.snapshot()["rigs"]["1"]["status"] == "stopped"
    finally:
        if service.is_active_or_starting(1):
            service.stop(1, force=True)


def test_ambiguous_stage_requires_verified_lease(tmp_path):
    service = _service(tmp_path)
    for emergency in (False, True):
        for stage in ("capture.error", "capture.begin", "phase.setup.begin", None):
            args = dict(rig_id=1, totality_only=emergency, recovery_attempt=3,
                        last_stage=stage, heartbeat_timed_out=True, recovery_window_open=True)
            assert not service._child_recovery_safe(**args)
            assert service._child_recovery_safe(**args, lease_verified=True)


def test_stop_interrupts_recovery_backoff(tmp_path):
    service = _service(tmp_path)
    result = []
    waiter = threading.Thread(target=lambda: result.append(service._wait_recovery_backoff(1, 10)))
    waiter.start()
    service._manual_stop_requested_by_rig[1] = True
    waiter.join(timeout=1)
    assert result == [False]


@pytest.mark.parametrize("lease_drained", [True, False])
def test_override_crash_recovers_only_emergency_after_verified_lease(
    tmp_path, monkeypatch, lease_drained
):
    from types import SimpleNamespace
    journal = TriggerRunJournal(tmp_path / "journal.json")
    service = _service(tmp_path, journal=journal)
    for name in ("circumstances", "photo", "exposure_opt"):
        path = tmp_path / (name + ".json")
        path.write_text("{}")
        getattr(service, "_active_" + name + "_paths")[1] = path
    fingerprints = service._active_input_fingerprints(1)
    entry = journal.begin_run(rig_id=1, mode="real", selected={},
                              snapshot_id="snapshot", input_fingerprints=fingerprints)
    service._run_ids_by_rig[1] = entry["run_id"]
    closed = []
    service.camera_runtime = SimpleNamespace(
        close_ipc_session=lambda sid: closed.append(sid) or lease_drained,
    )
    session = SimpleNamespace(socket_path="test", session_id="scope")
    service.trigger_script.write_text("""
import os, signal, sys, time
fd = int(os.environ['SOLARTRIGGER_HEARTBEAT_FD'])
def override(*args):
    os.write(fd, b'emergency.begin\\ncapture.error\\n')
    sys.exit(7)
signal.signal(signal.SIGUSR1, override)
os.write(fd, b'control.ready\\nwait\\n')
time.sleep(5)
sys.exit(2)
""")
    calls = []
    monkeypatch.setattr(service, "_wait_recovery_backoff", lambda *args: True)
    def recover(**kwargs):
        assert closed == ["scope"]
        calls.append(kwargs)
        return "started"
    monkeypatch.setattr(service, "start_totality_only", recover)
    monkeypatch.setattr(service, "start", lambda **kw: pytest.fail("resumed normal schedule"))
    thread = threading.Thread(target=service._run, kwargs={
        "ipc_session": session, "run_id": entry["run_id"],
        "snapshot_id": "snapshot", "input_fingerprints": fingerprints,
        "recovery_attempt": 2,
    })
    service._supervisor_threads[1] = thread
    thread.start()
    try:
        _until(lambda: service._procs[1] is not None)
        assert service.override_totality(1)
        thread.join(timeout=6)
        assert not thread.is_alive()
        if lease_drained:
            assert len(calls) == 1
            assert calls[0]["_child_recovery_attempt"] == 3
            assert calls[0]["_run_id"] == entry["run_id"]
            assert journal.active_entries()[0]["mode"] == "totality_override"
        else:
            assert not calls
            assert journal.snapshot()["rigs"]["1"]["failure_code"] == "CAMERA_IPC_NOT_DRAINED"
    finally:
        if thread.is_alive():
            service.stop(1, force=True)
            thread.join(timeout=2)


def test_late_handshake_from_previous_process_cannot_signal_new_child(tmp_path):
    service = _service(tmp_path)
    class Proc:
        def __init__(self):
            self.signals = []
        def poll(self):
            return None
        def send_signal(self, sig):
            self.signals.append(sig)
    old, new = Proc(), Proc()
    service._procs[1] = new
    assert service.override_totality(1)
    service._mark_control_ready(1, old)
    assert not old.signals
    assert not new.signals
    service._mark_control_ready(1, new)
    assert new.signals == [signal.SIGUSR1]



def test_runtime_restart_rate_configuration_is_installed_and_rollback_managed():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    for name in ("install_solareclipse.sh", "install_standalone_runtime_service.sh"):
        text = (root / "install" / name).read_text()
        assert "runtime-recovery.conf" in text
        assert "StartLimitIntervalSec=0" in text
        assert "RestartSec=2" in text
    helper = (root / "install" / "solartrigger-release-update").read_text()
    assert "def note_totality_override(" in helper
    assert "rm -f /etc/systemd/system/solartrigger-runtime.service.d/runtime-recovery.conf" in helper
