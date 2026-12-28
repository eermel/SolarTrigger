"""Reboot recovery must use a fresh UTC source, original inputs and run ID."""
from datetime import datetime, timedelta, timezone
import json
import time

import pytest

from backend.reboot_recovery_clock import FreshGpsSamples
from backend.trigger_run_journal import TriggerRunJournal, current_boot_id
from backend.trigger_service import TriggerValidationError
from test_trigger_service_ipc_lifecycle_endstates import (
    _make_runtime, _make_service, _rig_config, TRIGGER_SELECTION,
)
from test_runtime_trigger_recovery import (
    FakeCameraRuntime, FakeTriggerService, _prepare_project,
)


def _tpv(utc, mode=3, device="/dev/ttyUSB0"):
    return {"class": "TPV", "mode": mode, "device": device, "time": utc.isoformat()}


def test_gps_proof_requires_distinct_advancing_cadence():
    samples = FreshGpsSamples()
    utc = datetime(2027, 8, 2, 10, tzinfo=timezone.utc)
    assert samples.feed(_tpv(utc), 1) is None
    assert samples.feed(_tpv(utc), 1.1) is None
    assert samples.feed(_tpv(utc + timedelta(seconds=1)), 2) is None
    assert samples.feed(_tpv(utc + timedelta(seconds=2)), 3) == {
        "utc": (utc + timedelta(seconds=2)).isoformat(), "monotonic_s": 3,
    }


@pytest.mark.parametrize("reason", ["cached_burst", "stale", "bad_fix", "different_device", "jump"])
def test_gps_proof_rejects_bad_sequences(reason):
    samples = FreshGpsSamples()
    utc = datetime(2027, 8, 2, 10, tzinfo=timezone.utc)
    assert samples.feed(_tpv(utc), 1) is None
    assert samples.feed(_tpv(utc + timedelta(seconds=1)), 2) is None
    next_utc = utc + timedelta(seconds=2)
    mono = 3
    kw = {}
    if reason == "cached_burst":
        mono = 2.01
    elif reason == "stale":
        next_utc = utc
    elif reason == "bad_fix":
        kw["mode"] = 1
    elif reason == "different_device":
        kw["device"] = "/dev/ttyUSB1"
    else:
        next_utc += timedelta(hours=1)
    assert samples.feed(_tpv(next_utc, **kw), mono) is None


def _entry(root):
    runtime, _ = _make_runtime(root)
    service = _make_service(root, runtime)
    service.validate_start(1, selected=TRIGGER_SELECTION)
    emergency = service.product_configs_dir / "emergency" / "photo_totality.json"
    emergency.parent.mkdir(parents=True, exist_ok=True)
    emergency.write_text('{"config_type":"emergency_totality_photo_setup","phases":{"totality":{}}}')
    service._freeze_run_inputs(1, "snapshot", _rig_config())
    fingerprints = service._active_input_fingerprints(1)
    ecl = json.loads(service._active_circumstances_paths[1].read_text())
    day = datetime.fromisoformat(ecl["_date"]).replace(tzinfo=timezone.utc)
    service._clear_active_inputs(1)
    old_boot = "previous-boot"
    journal = TriggerRunJournal(root / "journal.json", boot_id_fn=lambda: old_boot)
    entry = journal.begin_run(
        rig_id=1, mode="real", selected=TRIGGER_SELECTION, snapshot_id="snapshot",
        input_fingerprints=fingerprints, clock_anchor={
            "boot_id": old_boot, "utc": (day + timedelta(hours=9)).isoformat(),
            "monotonic_s": 100.0,
        },
    )
    return service, journal, entry, day


def _proof(utc):
    return {"boot_id": current_boot_id(), "utc": utc.isoformat(), "monotonic_s": time.monotonic()}


def test_real_reboot_reanchors_frozen_run_and_keeps_identity(tmp_path, monkeypatch):
    service, old_journal, entry, day = _entry(tmp_path)
    anchor = service.prepare_reboot_recovery(entry, _proof(day + timedelta(hours=10, minutes=20)))
    journal = TriggerRunJournal(old_journal.path)
    claimed = journal.claim_reboot_recovery(
        rig_id=1, run_id=entry["run_id"], previous_boot=entry["boot_id"],
        previous_anchor=entry["clock_anchor"], new_anchor=anchor,
    )
    assert claimed["run_id"] == entry["run_id"]
    assert claimed["boot_id"] == current_boot_id()
    assert claimed["snapshot_id"] == entry["snapshot_id"]
    assert claimed["reboot_recovery_count"] == 1
    assert claimed["runtime_recovery_count"] == 1
    calls = []
    monkeypatch.setattr(service, "start", lambda **kw: calls.append(kw) or "started")
    assert service.recover_persisted_run(claimed) == "started"
    assert calls[0]["_recovery"] is True
    assert calls[0]["_recovery_clock_anchor"] == anchor
    assert calls[0]["_run_id"] == entry["run_id"]
    assert journal.claim_reboot_recovery(
        rig_id=1, run_id=entry["run_id"], previous_boot=entry["boot_id"],
        previous_anchor=entry["clock_anchor"], new_anchor=anchor,
    ) is None


@pytest.mark.parametrize("case,code", [
    ("expired", "RECOVERY_WINDOW_ENDED"),
    ("backwards", "RECOVERY_CLOCK_UNVERIFIED"),
    ("tampered", "RECOVERY_INPUTS_CHANGED"),
    ("override_expired", "RECOVERY_WINDOW_ENDED"),
    ("wrong_boot", "RECOVERY_CLOCK_UNVERIFIED"),
])
def test_reboot_rejects_unsafe_recovery(tmp_path, case, code):
    service, _, entry, day = _entry(tmp_path)
    utc = day + timedelta(hours=10, minutes=20)
    if case == "expired":
        utc += timedelta(days=1)
    elif case == "backwards":
        utc = day
    elif case == "tampered":
        (service._snapshot_dir("snapshot") / "photo.json").write_text("{}")
    elif case == "override_expired":
        entry.update(mode="totality_override", totality_only=True)
        utc += timedelta(minutes=2)
    proof = _proof(utc)
    if case == "wrong_boot":
        proof["boot_id"] = "previous-boot"
    with pytest.raises(TriggerValidationError) as caught:
        service.prepare_reboot_recovery(entry, proof)
    assert caught.value.code == code


def test_reboot_claim_never_revives_stopped_run(tmp_path):
    _, old_journal, entry, day = _entry(tmp_path)
    old_journal.note_stop_intent(rig_id=1, run_id=entry["run_id"])
    journal = TriggerRunJournal(old_journal.path)
    assert journal.claim_reboot_recovery(
        rig_id=1, run_id=entry["run_id"], previous_boot=entry["boot_id"],
        previous_anchor=entry["clock_anchor"], new_anchor=_proof(day),
    ) is None
    assert journal.finish(rig_id=1, run_id=entry["run_id"], status="failed", active_only=True) is None
    assert journal.snapshot()["rigs"]["1"]["status"] == "stopped"


@pytest.mark.parametrize("has_proof", [True, False])
def test_daemon_cross_boot_path(tmp_path, monkeypatch, has_proof):
    from backend import runtime_daemon

    root = _prepare_project(tmp_path)
    path = root / "var" / "state" / "trigger_state.json"
    old = TriggerRunJournal(path, boot_id_fn=lambda: "old-boot")
    entry = old.begin_run(rig_id=1, mode="real", selected={},
                          snapshot_id="snapshot", input_fingerprints={"photo": {}},
                          clock_anchor={"boot_id": "old-boot"})
    proof = _proof(datetime.now(timezone.utc))
    class Trigger(FakeTriggerService):
        recovered = []
        failures = []
        def prepare_reboot_recovery(self, entry, gps_proof):
            assert gps_proof == proof
            return proof
    monkeypatch.setattr(runtime_daemon, "CameraWorkerRuntime", FakeCameraRuntime)
    monkeypatch.setattr(runtime_daemon, "TriggerService", Trigger)
    monkeypatch.setattr(runtime_daemon, "acquire_reboot_clock", lambda: proof if has_proof else None)
    runtime_daemon.RuntimeController(root)
    if has_proof:
        assert Trigger.recovered[0]["run_id"] == entry["run_id"]
        assert Trigger.recovered[0]["boot_id"] == current_boot_id()
        assert Trigger.failures == []
    else:
        assert Trigger.recovered == []
        assert Trigger.failures[0][1] == "RECOVERY_CLOCK_UNVERIFIED"

def test_scheduled_override_before_c3_restores_frozen_emergency(tmp_path, monkeypatch):
    service, old_journal, entry, day = _entry(tmp_path)
    old_journal.note_totality_override(rig_id=1, run_id=entry["run_id"])
    entry = old_journal.active_entries()[0]
    # The release's current emergency config must not affect the frozen run.
    (service.product_configs_dir / "emergency" / "photo_totality.json").write_text("{}")
    anchor = service.prepare_reboot_recovery(entry, _proof(day + timedelta(hours=10, minutes=20)))
    journal = TriggerRunJournal(old_journal.path)
    claimed = journal.claim_reboot_recovery(
        rig_id=1, run_id=entry["run_id"], previous_boot=entry["boot_id"],
        previous_anchor=entry["clock_anchor"], new_anchor=anchor,
    )
    calls = []
    monkeypatch.setattr(service, "start_totality_only", lambda **kw: calls.append(kw) or "started")
    monkeypatch.setattr(service, "start", lambda **kw: pytest.fail("scheduled replay"))
    assert service.recover_persisted_run(claimed) == "started"
    assert calls[0]["_recovery_input_fingerprints"]["emergency_photo"] == entry["input_fingerprints"]["emergency_photo"]

def test_snapshot_directory_entries_synced_before_journal(tmp_path, monkeypatch):
    runtime, _ = _make_runtime(tmp_path)
    service = _make_service(tmp_path, runtime)
    service.validate_start(1, selected=TRIGGER_SELECTION)
    synced = []
    monkeypatch.setattr(service, "_sync_snapshot_directory", synced.append)
    service._freeze_run_inputs(1, "snapshot", _rig_config())
    assert synced == [service._snapshot_dir("snapshot"), service.snapshot_root,
                      service.snapshot_root.parent, service.snapshot_root.parent.parent,
                      service.project_dir]

@pytest.mark.parametrize("delay_stage", ["initialize", "prepare", "none"])
def test_bounded_emergency_does_not_admit_photo_after_cutoff(monkeypatch, delay_stage):
    import threading
    from scripts import eclipse_trigger
    from plugins.camera.base import CaptureResult

    now = [100.0]
    monkeypatch.setattr(eclipse_trigger.time, "monotonic", lambda: now[0])
    cutoff = datetime(2027, 8, 2, 10, 21, tzinfo=timezone.utc)
    stopped = threading.Event()

    class Clock:
        def remaining(self, target):
            assert target == cutoff.replace(tzinfo=None)
            return 1.0

    class Camera:
        captures = 0
        discarded = 0
        def initialize(self, **kw):
            if delay_stage == "initialize":
                now[0] += 2
        def prepare_capture(self, intent):
            assert intent.deadline == cutoff
            assert intent.overflow_policy == "truncate"
            if delay_stage == "prepare":
                now[0] += 2
            return object()
        def discard_prepared(self, prepared):
            self.discarded += 1
        def trigger_prepared(self, prepared, deadline=None):
            assert deadline == cutoff
            self.captures += 1
            stopped.set()
            return CaptureResult(frames=1, planned=1)

    camera = Camera()
    stats = eclipse_trigger.run_emergency_totality(
        camera, {"phases": {"totality": {"speeds": ["1/100"], "interval_s": 0}}},
        {"rig_id": 1, "photo": {}}, stopped, log_fn=lambda _: None,
        recovery_clock=Clock(), recovery_deadline=cutoff,
    )
    assert camera.captures == (1 if delay_stage == "none" else 0)
    assert camera.discarded == (1 if delay_stage == "prepare" else 0)
    assert stats["photos"] == camera.captures


def test_reboot_clock_cancelled_before_connect(monkeypatch):
    from backend import reboot_recovery_clock
    monkeypatch.setattr(reboot_recovery_clock.socket, "create_connection",
                        lambda *a, **kw: pytest.fail("cancelled GPS must not connect"))
    assert reboot_recovery_clock.acquire_reboot_clock(cancelled=lambda: True) is None


def test_shutdown_during_gps_wait_preserves_stop(tmp_path, monkeypatch):
    from backend import runtime_daemon
    root = _prepare_project(tmp_path)
    path = root / "var" / "state" / "trigger_state.json"
    old = TriggerRunJournal(path, boot_id_fn=lambda: "old-boot")
    entry = old.begin_run(rig_id=1, mode="real", selected={},
                          snapshot_id="snapshot", input_fingerprints={"photo": {}},
                          clock_anchor={"boot_id": "old-boot"})
    class Trigger(FakeTriggerService):
        recovered = []
        failures = []
    monkeypatch.setattr(runtime_daemon, "CameraWorkerRuntime", FakeCameraRuntime)
    monkeypatch.setattr(runtime_daemon, "TriggerService", Trigger)
    controller = runtime_daemon.RuntimeController(root, restore_recovery=False)
    stopped = [False]
    controller._startup_recovery_cancelled = lambda: stopped[0]
    def wait_gps(*, cancelled):
        stopped[0] = True
        assert cancelled()
        return None
    monkeypatch.setattr(runtime_daemon, "acquire_reboot_clock", wait_gps)
    controller._restore_trigger_journal_state()
    assert Trigger.recovered == []
    assert Trigger.failures == []
    final = TriggerRunJournal(path).snapshot()["rigs"]["1"]
    assert final["status"] == "stopped"
    assert final["run_id"] == entry["run_id"]


def test_acquire_clock_reads_local_gpsd_and_uses_absolute_budget(monkeypatch):
    from backend import reboot_recovery_clock as gps
    utc = datetime(2027, 8, 2, 10, tzinfo=timezone.utc)
    instant = [0.0]
    monkeypatch.setattr(gps.time, "monotonic", lambda: instant[0])
    monkeypatch.setattr(gps.time, "sleep", lambda delay: instant.__setitem__(0, instant[0] + delay))

    class Connection:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def settimeout(self, timeout):
            assert 0 < timeout <= 1
        def sendall(self, data):
            assert b'WATCH' in data
        def recv(self, size):
            instant[0] += 1
            return json.dumps(_tpv(utc + timedelta(seconds=instant[0]))).encode() + b"\n"

    def connect(address, timeout):
        assert address == ("127.0.0.1", 2947)
        assert 0 < timeout <= 1
        return Connection()

    monkeypatch.setattr(gps.socket, "create_connection", connect)
    assert gps.acquire_reboot_clock(5) == {
        "utc": (utc + timedelta(seconds=3)).isoformat(), "monotonic_s": 3,
        "boot_id": current_boot_id(), "source": "gpsd",
    }
    instant[0] = 0
    assert gps.acquire_reboot_clock(2) is None
    assert instant[0] == 2
