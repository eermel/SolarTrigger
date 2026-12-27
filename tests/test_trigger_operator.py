"""The new console must never implement scheduling or browser batch admission."""
from datetime import datetime, timedelta, timezone
import json
import threading
from pathlib import Path
import uuid

import pytest

from backend.dryrun_circumstances import generate_debug_now
from backend.state_store import StateStore
from backend.trigger_operator import TriggerOperator, display_timeline
from backend.trigger_service import TriggerService, TriggerValidationError

UTC = timezone.utc
PHOTO = {
    "config_type": "photo_setup", "sequence_margin_min": 2,
    "phases": {
        "partial": {"interval_s": 180, "iso": 100, "aperture": "f/8"},
        "diamond_ring": {"interval_s": 0, "duration_s": 20, "totality_overlap_s": 3},
        "totality": {"interval_s": 0},
    },
}


@pytest.fixture
def console(tmp_path, monkeypatch):
    # Fixed morning times on the actual UTC day, and a consistent GPS timestamp.
    now = datetime.now(UTC)
    # Anchor DEBUG ahead of now, even near midnight: tests use a fixed date
    # authority for TriggerService's strict UTC test.
    now = now.replace(hour=10, minute=0, second=0, microsecond=0)
    monkeypatch.setattr("backend.trigger_service._utc_today", lambda: now.date())
    # Inject a fresh GPS sync relative to the real GPS validation clock.
    state = StateStore(tmp_path / "state.json")
    state.update_section("gps", {"synced": True, "sync_time": datetime.now(UTC).isoformat()})
    config = tmp_path / "generated"
    for folder in ("circumstances", "photo_cfg", "exposure_opt"):
        (config / folder).mkdir(parents=True)
    source = generate_debug_now(now)
    source.pop("_debug_scenario")
    source["_date"] = source["_date_utc"] = "2027-08-02"
    source["_comment"] = "Reference"
    paths = {
        "circumstances_file": config / "circumstances" / "eclipse.json",
        "photo_file": config / "photo_cfg" / "photo.json",
        "exposure_opt_file": config / "exposure_opt" / "exposure.json",
    }
    for key, data in zip(paths, (source, PHOTO, {
        "config_type": "exposure_optimization",
        "rigs": [{"rig_id": r} for r in range(1, 5)],
    })):
        paths[key].write_text(json.dumps(data))
    logs, starts, stops = [], [], []
    service = TriggerService(state, tmp_path / "scripts" / "trigger.py",
                             tmp_path / "today.json", config,
                             log_fn=lambda *args, **kw: logs.append((args, kw)),
                             emit_fn=lambda *args: None)
    active = set()

    def start(rig_id, selected, _admission_cancelled=None):
        starts.append((rig_id, selected))
        active.add(rig_id)
        return True

    def stop(rig_id, force=False):
        stops.append((rig_id, force))
        return {"status": "stopping" if rig_id in active else "not_running", "rig_id": rig_id}

    monkeypatch.setattr(service, "start", start)
    monkeypatch.setattr(service, "stop", stop)
    monkeypatch.setattr(service, "is_active_or_starting", lambda r: r in active)
    monkeypatch.setattr(service, "any_active_or_starting", lambda: bool(active))
    operator = TriggerOperator(service, service.log, now_fn=lambda: now)
    payload = {key: path.name for key, path in paths.items()}
    return operator, payload, paths, active, starts, stops, logs


def reserve(operator, applied, rig_id):
    return operator.reserve({"rig_id": rig_id, "applied_id": applied["id"], "token": uuid.uuid4().hex})


def test_apply_debug_only_once_and_independent_start(console):
    operator, payload, paths, active, starts, _, _ = console
    applied = operator.apply({**payload, "mode": "debug"})["prepared"]
    assert starts == []
    assert paths["circumstances_file"].exists()
    assert applied["selected"]["circumstances_file"] == ""
    assert len(applied["timeline"]["events"]) == 9
    one = reserve(operator, applied, 1)
    two = reserve(operator, applied, 2)
    assert one["selected"] == two["selected"] == applied["effective"]
    operator.release({"rig_id": 2, "token": two["token"], "error": "Nikon read-only dial"})
    assert operator.commit({"rig_id": 1, "token": one["token"]})["status"] == "started"
    three = reserve(operator, applied, 3)
    operator.commit({"rig_id": 3, "token": three["token"]})
    assert [r for r, _ in starts] == [1, 3]
    assert all({k: selected[k] for k in applied["effective"]} == applied["effective"] for _, selected in starts)
    assert all(selected["_expected_input_digests"] == operator._prepared["digests"] for _, selected in starts)
    assert operator.snapshot()["outcomes"]["2"]["phase"] == "failed"
    with pytest.raises(TriggerValidationError):
        operator.apply({**payload, "mode": "debug"})


def test_dry_run_changes_date_and_d_day_does_not(console):
    operator, payload, paths, _, starts, _, _ = console
    reference = json.loads(paths["circumstances_file"].read_text())
    dry = operator.apply({**payload, "mode": "dry-run"})["prepared"]
    effective = paths["circumstances_file"].parent / dry["effective"]["circumstances_file"]
    data = json.loads(effective.read_text())
    assert data["_date"] == operator.now().date().isoformat()
    assert all(data[key] == reference[key] for key in ("C1", "C2", "C3", "C4"))
    real = operator.apply({**payload, "mode": "d-day"})["prepared"]
    assert real["effective"] == payload
    assert real["date"] == "2027-08-02"
    assert starts == []
    assert json.loads(paths["circumstances_file"].read_text()) == reference


def test_stop_all_cancels_pending_start_and_reports_real_activity(console):
    operator, payload, _, active, starts, stops, logs = console
    applied = operator.apply({**payload, "mode": "debug"})["prepared"]
    two = reserve(operator, applied, 2)
    active.update((1, 3))
    result = operator.stop_all()
    assert result["status"] == "stopping"
    assert result["pending_rigs"] == [1, 2, 3]
    assert sorted(stops) == [(1, False), (2, False), (3, False), (4, False)]
    with pytest.raises(TriggerValidationError, match="cancelled"):
        operator.commit({"rig_id": 2, "token": two["token"]})
    assert starts == []
    operator.release({"rig_id": 2, "token": two["token"]})
    active.clear()
    assert not operator.any_active_or_starting()
    assert operator.stop_all()["status"] == "stopped"
    assert any(kwargs.get("rig_id") == 2 and "cancelled" in args[0]
               for args, kwargs in logs)


def test_apply_validation_and_changed_file_never_start(console):
    operator, payload, paths, _, starts, _, _ = console
    applied = operator.apply({**payload, "mode": "debug"})["prepared"]
    one = reserve(operator, applied, 1)
    paths["photo_file"].write_text(json.dumps({**PHOTO, "sequence_margin_min": 3}))
    with pytest.raises(TriggerValidationError, match="changed"):
        operator.commit({"rig_id": 1, "token": one["token"]})
    operator.release({"rig_id": 1, "token": one["token"]})
    assert operator.snapshot()["prepared"]["valid"] is False
    assert starts == []


def test_cleanup_never_removes_applied_config_or_originals(console):
    operator, payload, paths, _, _, _, _ = console
    first = operator.apply({**payload, "mode": "debug"})["prepared"]
    second = operator.apply({**payload, "mode": "debug"})["prepared"]
    directory = paths["circumstances_file"].parent
    unrelated = directory / "debug_rig_user.json"
    unrelated.write_text('{"title":"not ours"}')
    assert first["effective"]["circumstances_file"] in operator.clean()["files"]
    assert (directory / second["effective"]["circumstances_file"]).exists()
    assert paths["circumstances_file"].exists() and unrelated.exists()


def test_timeline_uses_scheduler_bounds_not_browser_clock():
    now = datetime(2026, 12, 22, 23, 50, tzinfo=UTC)
    eclipse = generate_debug_now(now)
    timeline = display_timeline(eclipse, PHOTO)
    event = {e["name"]: datetime.fromisoformat(e["utc"]) for e in timeline["events"]}
    assert (event["C2"] - event["DR BEFORE"]).total_seconds() == 20
    assert (event["DR AFTER"] - event["C3"]).total_seconds() == 20
    assert event["TEND"].date() > event["TSTART"].date()
    assert timeline["totality_s"] == 204
    assert timeline["windows"][1]["end"] == (event["C2"] + timedelta(seconds=3)).isoformat()
    assert sorted(event.values()) == list(event.values())


def test_partial_sequence_no_totality_milestones():
    eclipse = generate_debug_now(datetime(2026, 12, 23, 12, tzinfo=UTC))
    eclipse.pop("C2")
    eclipse.pop("C3")
    result = display_timeline(eclipse, PHOTO)
    assert [e["name"] for e in result["events"]] == ["TSTART", "C1", "MID", "C4", "TEND"]
    assert result["totality_s"] is None


def test_fresh_usb_preflight_only_retries_physical_capturemode_mismatch():
    from plugins.camera.profile import CameraPhysicalPreflightError
    from services.camera_service import CameraService
    from types import SimpleNamespace
    service = object.__new__(CameraService)
    calls = []

    def mismatch(_):
        error = CameraPhysicalPreflightError("Physical dial")
        error.setting = "capture_mode"
        calls.append("stale")
        raise error

    service.plugin = SimpleNamespace(preflight=mismatch)
    service.log = lambda _: None

    def reconnect():
        calls.append("reconnect")
        service.plugin = SimpleNamespace(preflight=lambda _: {"ok": True})

    service.reconnect = reconnect
    assert service.preflight({"iso": 100}) == {"ok": True}
    assert calls == ["stale", "reconnect"]


def test_physical_capturemode_mismatch_after_reconnect_is_still_refused():
    from plugins.camera.profile import CameraPhysicalPreflightError
    from services.camera_service import CameraService
    from types import SimpleNamespace
    service = object.__new__(CameraService)
    calls = []

    def mismatch(_):
        error = CameraPhysicalPreflightError("Set dial manually")
        error.setting = "capture_mode"
        calls.append("read")
        raise error

    service.plugin = SimpleNamespace(preflight=mismatch)
    service.log = lambda _: None
    service.reconnect = lambda: calls.append("reconnect")
    with pytest.raises(CameraPhysicalPreflightError, match="Set dial manually"):
        service.preflight({})
    assert calls == ["read", "reconnect", "read"]


def test_engine_rejects_configuration_changed_before_snapshot(console):
    operator, payload, paths, _, starts, _, _ = console
    applied = operator.apply({**payload, "mode": "debug"})["prepared"]
    selected = {**applied["effective"], "_expected_input_digests": operator._prepared["digests"]}
    paths["photo_file"].write_text(json.dumps({**PHOTO, "sequence_margin_min": 7}))
    with pytest.raises(TriggerValidationError, match="changed before START"):
        operator.trigger.validate_start(rig_id=1, selected=selected)
    assert starts == []


def test_http_stop_all_cancels_preflight_while_start_request_is_pending(console, monkeypatch):
    from flask_app import app as portal
    operator, payload, _, _, starts, _, _ = console
    applied = operator.apply({**payload, "mode": "debug"})["prepared"]
    entered, finish = threading.Event(), threading.Event()

    def command(action, payload=None):
        if action in ("stop_all", "clean"):
            return getattr(operator, action)()
        return getattr(operator, action)(payload or {})

    def preflight(rig_id, selected, *, reserved=False):
        assert rig_id == 2 and reserved
        entered.set()
        assert finish.wait(5)

    monkeypatch.setattr(portal, "_operator_command", command)
    monkeypatch.setattr(portal, "_run_trigger_hardware_preflight", preflight)
    monkeypatch.setattr(portal, "_trigger_start_guarded", lambda callback: callback())
    monkeypatch.setattr(portal, "_append_log", lambda *args, **kwargs: None)
    response = []

    def start_request():
        with portal.app.test_client() as client:
            response.append(client.post("/api/trigger/operator/start", json={
                "rig_id": 2, "applied_id": applied["id"]}))

    thread = threading.Thread(target=start_request)
    thread.start()
    try:
        assert entered.wait(5)
        with portal.app.test_client() as client:
            stopped = client.post("/api/trigger/operator/stop_all", json={})
            assert stopped.status_code == 200
            assert stopped.json["pending_rigs"] == [2]
    finally:
        finish.set()
        thread.join(5)
    assert not thread.is_alive()
    assert response[0].status_code == 409
    assert response[0].json["code"] == "TRIGGER_START_CANCELLED"
    assert starts == []
    assert not operator.any_active_or_starting()


def test_override_bypasses_inputs_and_gps_but_stop_all_cancels_pending_handoff(console, monkeypatch):
    operator, _, _, active, starts, stops, logs = console
    calls = []
    monkeypatch.setattr(operator.trigger, "start_totality_only", lambda rig_id, _admission_cancelled=None: calls.append(rig_id) or "started")
    operator.trigger.state.update_section("gps", {"synced": False})
    token = uuid.uuid4().hex
    operator.reserve_override({"rig_id": 1, "token": token})
    assert operator.commit({"rig_id": 1, "token": token})["action"] == "started"
    assert calls == [1]
    active.add(2)
    token = uuid.uuid4().hex
    operator.reserve_override({"rig_id": 2, "token": token})
    operator.stop_all()
    with pytest.raises(TriggerValidationError, match="cancelled"):
        operator.commit({"rig_id": 2, "token": token})
    operator.release({"rig_id": 2, "token": token})
    assert calls == [1]
