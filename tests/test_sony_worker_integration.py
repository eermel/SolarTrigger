"""Mock SDK through the real per-RIG process, thread, service and native bridge."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import os
from pathlib import Path
import signal
import time

import pytest

from backend.camera_process_worker import ProcessCameraWorker, _camera_process_main
from backend.camera_worker_runtime import CameraWorkerRuntime
from backend.generic_worker import WorkerUnavailableError, BusyDeviceError, ExpiredJobError
from backend.sony_camera_registry import SonyCameraRegistry
from backend.sony_sdk_client import SonySdkClient, SonyBridgeError
from backend.sony_session_supervisor import SonySessionSupervisor
from services.camera_service import CameraService
from tools.sony_worker_probe import shutter_code

BINARY = Path(__file__).resolve().parents[1] / "native/sony_sdk/build-mock/sony-sdk-bridge"
MACS = [f"02:00:00:00:00:{i:02X}" for i in range(1, 5)]
SHUTTER = shutter_code("1/125")


def until(fn, timeout=16):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if fn():
                return
        except BusyDeviceError:
            pass
        time.sleep(.05)
    assert fn(), "condition did not become true"


def _mock_factory():
    return SonyCameraRegistry(Path(os.environ["TEST_SONY_REGISTRY"]),
                              partial(SonySdkClient, BINARY, allow_mock=True))


def _mock_process_main(conn, rig_id, camera_entry, clock_spec, call_timeout_s):
    # Spawn-safe, test-only injection. No production config/environment switch
    # can select the simulator in the normal worker.
    if camera_entry.get("backend") == "sony_sdk":
        import services.sony_worker_service as svc
        svc.SonyCameraRegistry = _mock_factory
        if os.environ.get('TEST_SONY_PROFILES'):
            import backend.sony_wifi_profile as profiles
            profiles.DIRECTORY = Path(os.environ['TEST_SONY_PROFILES'])
        _camera_process_main(conn, rig_id, camera_entry, clock_spec, call_timeout_s)
        return
    # The USB path remains the existing process contract. This test double
    # does not pretend to exercise real libgphoto hardware.
    conn.send({"kind": "ready"})
    while True:
        request = conn.recv()
        if request["operation"] == "__stop__":
            return
        if request["operation"] == "read_info":
            conn.send({"kind": "result", "value": {"model": "USB TEST", "battery": 50}})
        else:
            conn.send({"kind": "result", "value": {"ok": True}})


def _worker_factory(**kwargs):
    return ProcessCameraWorker(**kwargs, process_target=_mock_process_main)


def config(profiles):
    return {"rigs": [{"rig_id": n, "enabled": False, "devices": {"camera": profile}}
                     for n, profile in enumerate(profiles, 1)]}


@pytest.fixture
def registry(tmp_path, monkeypatch):
    if not BINARY.exists():
        pytest.skip("Build the mock bridge first")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TEST_SONY_REGISTRY", str(tmp_path / "state"))
    return _mock_factory()


def register(registry, mac):
    return registry.register(mac, mac, "test-user", "test-password")


def ready(worker):
    return worker.read_info().get("connected") is True


def test_native_guarded_prepare_single_use_and_exact_settings(registry):
    register(registry, MACS[0])
    with registry.open_registered(MACS[0]) as client:
        client.call("set", "IsoSensitivity", 200)
        token = client.call("prepare_diagnostic", 1, SHUTTER)
        assert client.call("status")["captures"] == 0
        assert client.call("get", "IsoSensitivity")["value"] == 100
        assert client.call("get", "ShutterSpeed")["value"] == SHUTTER
        result = client.call("fire_diagnostic", token["token"], 30,
                             time.monotonic_ns() + 5_000_000_000)
        assert result["ok"] and result["received"] == 1 and result["release_attempted"]
        with pytest.raises(SonyBridgeError, match="STALE_PREPARATION"):
            client.call("fire_diagnostic", token["token"], 30, time.monotonic_ns() + 5_000_000_000)
        assert client.call("status")["captures"] == 1


def test_native_stale_after_setting_and_expired_during_admission(registry):
    register(registry, MACS[0])
    with registry.open_registered(MACS[0]) as client:
        token = client.call("prepare_diagnostic", 1, SHUTTER)
        client.call("set", "IsoSensitivity", 200)
        with pytest.raises(SonyBridgeError, match="STALE_PREPARATION"):
            client.call("fire_diagnostic", token["token"], 30, time.monotonic_ns() + 5_000_000_000)
        token = client.call("prepare_diagnostic", 1, SHUTTER)
        with pytest.raises(SonyBridgeError, match="EXPIRED"):
            client.call("fire_diagnostic", token["token"], 30, time.monotonic_ns() - 1)
        token = client.call("prepare_diagnostic", 1, SHUTTER)
        # Expires within the existing native pre-release quiet period.
        try:
            result = client.call("fire_diagnostic", token["token"], 30, time.monotonic_ns() + 100_000_000)
        except SonyBridgeError as exc:
            assert exc.code == "EXPIRED"
        else:
            assert not result["ok"] and not result["release_attempted"]
        state = client.call("status")
        assert state["captures"] == 0 and not state["pending_capture"]


def test_supervisor_token_invalidated_on_generation_change(registry):
    register(registry, MACS[0])
    owner = SonySessionSupervisor(registry, MACS[0], poll_s=.05)
    owner.tick()
    assert owner.snapshot()["state"] == "READY"
    try:
        token = owner.prepare_diagnostic(1, SHUTTER)
        # Simulate the health observation of an internal SDK reconnect (same
        # process/epoch, different generation), then a later READY observation.
        view = owner.snapshot()
        session = view["session"]
        session["generation"] += 1
        owner._publish("READY", observed=True, session=session)
        with pytest.raises(SonyBridgeError, match="STALE_PREPARATION"):
            owner.fire_diagnostic(token, deadline_ns=time.monotonic_ns() + 5_000_000_000)
        assert owner._client.call("status")["captures"] == 0
    finally:
        assert owner.stop()


def test_four_real_worker_processes_and_native_crash_isolation(registry):
    profiles = [register(registry, mac) for mac in MACS]
    runtime = CameraWorkerRuntime(worker_factory=_worker_factory, log_fn=lambda _: None)
    try:
        runtime.reconcile(config(profiles))
        workers = [runtime.get_for_rig(i) for i in range(1, 5)]
        until(lambda: all(ready(w) for w in workers))
        assert [w.read_info()["sony"]["ip_address"] for w in workers] == [f"192.0.2.{i}" for i in range(1, 5)]
        with pytest.raises(RuntimeError, match="SONY_WIFI_PROFILE_REQUIRED"):
            runtime.open_ipc_session()
        with pytest.raises(RuntimeError, match="SONY_WIFI_PROFILE_REQUIRED"):
            workers[0].preflight({})
        with pytest.raises(RuntimeError, match="SONY_WIFI_PROFILE_REQUIRED"):
            workers[0].execute_photo({"shutter": "1/125"})
        # Prepare before killing the process; no stale request may cause a
        # replacement process to fire, even though its native counters reset.
        token = workers[0].prepare_sony_diagnostic(1, SHUTTER)
        previous = workers[0].generation
        pids = [w._process.pid for w in workers]
        os.kill(pids[0], signal.SIGKILL)
        until(lambda: workers[0].generation > previous)  # no read_info to cause respawn
        until(lambda: ready(workers[0]))
        assert [w._process.pid for w in workers[1:]] == pids[1:]
        with pytest.raises(WorkerUnavailableError, match="previous"):
            workers[0].fire_sony_diagnostic(token, deadline_ns=time.monotonic_ns() + 5_000_000_000)
        assert workers[0].read_info()["sony"]["session"]["captures"] == 0
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = [pool.submit(w.prepare_sony_diagnostic, n, SHUTTER)
                    for w, n in zip(workers, (1, 3, 5, 9))]
            tokens = [j.result(timeout=30) for j in jobs]
            deadline = time.monotonic_ns() + 10_000_000_000
            jobs = [pool.submit(w.fire_sony_diagnostic, t, deadline_ns=deadline) for w, t in zip(workers, tokens)]
            results = [j.result(timeout=30) for j in jobs]
        assert [r["received"] for r in results] == [1, 3, 5, 9]
        assert all(r["ok"] and r["release_attempted"] for r in results)
        with pytest.raises(RuntimeError, match="STALE_PREPARATION"):
            workers[0].fire_sony_diagnostic(tokens[0], deadline_ns=time.monotonic_ns() + 5_000_000_000)
        # Explicit shutdown should disable the watchdog, not respawn children.
        runtime.shutdown()
        time.sleep(1.2)
        assert all(not w.running for w in workers)
    finally:
        runtime.shutdown()


def test_mixed_usb_and_sony_scope_and_duplicate_rejection(registry):
    sony = register(registry, MACS[0])
    usb = {"backend": "gphoto2", "serial": "USB-TEST", "model": "USB TEST"}
    runtime = CameraWorkerRuntime(worker_factory=_worker_factory, log_fn=lambda _: None)
    try:
        runtime.reconcile(config([sony, usb]))
        worker = runtime.get_for_rig(1)
        until(lambda: ready(worker))
        assert runtime.get_for_rig(2).read_info()["model"] == "USB TEST"
        with pytest.raises(ValueError, match="duplicate Sony"):
            runtime.reconcile(config([sony, dict(sony, mac_address=MACS[0].lower())]))
        assert runtime.get_for_rig(1) is worker
        with pytest.raises(ValueError, match="requires sony_sdk backend"):
            runtime.reconcile(config([dict(sony, backend="profile-sony-a7v"), usb]))
        with pytest.raises(RuntimeError, match="SONY_WIFI_PROFILE_REQUIRED"):
            runtime.open_ipc_session([1, 2])
        lease = runtime.open_ipc_session([2])
        runtime.close_ipc_session(lease.session_id)
        # A USB-only lease must not disrupt an independent Sony owner.
        assert runtime.get_for_rig(1) is worker and ready(worker)
    finally:
        runtime.shutdown()


def test_direct_usb_service_refuses_sony_binding(registry):
    profile = register(registry, MACS[0])
    def forbidden():
        pytest.fail("USB fallback opened")
    for entry in (profile, dict(profile, backend="profile-sony-a7v")):
        service = CameraService(camera_identity=entry, camera_factory=forbidden)
        with pytest.raises(RuntimeError, match="dedicated worker"):
            service.connect()


def test_missing_registration_does_not_prevent_other_worker(registry):
    profile = register(registry, MACS[0])
    missing = dict(profile, mac_address=MACS[1], device_id="sony:" + MACS[1])
    runtime = CameraWorkerRuntime(worker_factory=_worker_factory, log_fn=lambda _: None)
    try:
        runtime.reconcile(config([missing, profile]))
        worker = runtime.get_for_rig(1)
        until(lambda: worker.read_info()["sony"]["state"] == "ATTENTION")
        assert worker.read_info()["sony"]["error"] == "NOT_REGISTERED"
        until(lambda: ready(runtime.get_for_rig(2)))
        with pytest.raises(RuntimeError, match="CAMERA_NOT_READY"):
            worker.probe_info()
    finally:
        runtime.shutdown()


def test_guarded_capture_bridge_death_retains_pending_marker(registry, tmp_path):
    register(registry, MACS[0])
    owner = SonySessionSupervisor(registry, MACS[0], poll_s=.05, retry_s=.05, max_retry_s=.2).start()
    try:
        until(lambda: owner.snapshot()["state"] == "READY")
        token = owner.prepare_diagnostic(9, SHUTTER)
        pid = owner._client.pid
        marker = tmp_path / ".sony-remote-lab" / ("pending-" + "SIM/IP/020000000001".encode().hex())
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(owner.fire_diagnostic, token, deadline_ns=time.monotonic_ns() + 5_000_000_000)
            until(marker.exists)
            os.kill(pid, signal.SIGKILL)
            with pytest.raises(SonyBridgeError, match="BRIDGE_OUTCOME_UNKNOWN"):
                job.result(timeout=10)
        until(lambda: owner.snapshot()["state"] == "BLOCKED")
        view = owner.snapshot()
        assert view["session"]["reconciliation_required"] and marker.exists()
        assert view["session"]["captures"] == 0
        assert view["last_capture_outcome"] == "UNCERTAIN"
        with pytest.raises(SonyBridgeError, match="STALE_PREPARATION"):
            owner.fire_diagnostic(token, deadline_ns=time.monotonic_ns() + 5_000_000_000)
    finally:
        assert owner.stop()


def test_process_token_expired_and_discarded_no_release(registry):
    profile = register(registry, MACS[0])
    runtime = CameraWorkerRuntime(worker_factory=_worker_factory, log_fn=lambda _: None)
    try:
        runtime.reconcile(config([profile]))
        worker = runtime.get_for_rig(1)
        until(lambda: ready(worker))
        expired = worker.prepare_sony_diagnostic(1, SHUTTER)
        with pytest.raises(ExpiredJobError):
            worker.fire_sony_diagnostic(expired, deadline_ns=time.monotonic_ns() - 1)
        with pytest.raises(RuntimeError, match="STALE_PREPARATION"):
            worker.fire_sony_diagnostic(expired, deadline_ns=time.monotonic_ns() + 5_000_000_000)
        discarded = worker.prepare_sony_diagnostic(1, SHUTTER)
        assert worker.discard_sony_diagnostic(discarded)
        with pytest.raises(RuntimeError, match="STALE_PREPARATION"):
            worker.fire_sony_diagnostic(discarded, deadline_ns=time.monotonic_ns() + 5_000_000_000)
        assert worker.read_info()["sony"]["session"]["captures"] == 0
    finally:
        runtime.shutdown()


def test_operator_photo_without_profile_is_identity_bound_and_confirmed(registry):
    from backend.runtime_interlock import TriggerActiveError
    sony = register(registry, MACS[0])
    usb = {"backend": "gphoto2", "serial": "USB-TEST", "model": "USB TEST"}
    runtime = CameraWorkerRuntime(worker_factory=_worker_factory, log_fn=lambda _: None)
    try:
        runtime.reconcile(config([sony, usb]))
        worker = runtime.get_for_rig(1)
        until(lambda: ready(worker))
        assert worker.read_info()["diagnostic_ready"]
        assert not worker.read_info()["production_ready"]
        with pytest.raises(TriggerActiveError):
            runtime.sony_test_photo(1, MACS[0], "1/125", trigger_busy=lambda: True)
        with pytest.raises(SonyBridgeError, match="CAMERA_IDENTITY_MISMATCH"):
            runtime.sony_test_photo(1, MACS[1], "1/125", trigger_busy=lambda: False)
        lease = runtime.open_ipc_session([2])
        try:
            with pytest.raises(TriggerActiveError):
                runtime.sony_test_photo(1, MACS[0], "1/125", trigger_busy=lambda: False)
        finally:
            runtime.close_ipc_session(lease.session_id)
        assert worker.read_info()["sony"]["session"]["captures"] == 0
        result = runtime.sony_test_photo(1, MACS[0], "1/125", trigger_busy=lambda: False)
        assert result.frames == result.planned == 1
        until(lambda: ready(worker))
        assert worker.read_info()["sony"]["session"]["captures"] == 1
        with pytest.raises(RuntimeError, match="SONY_WIFI_PROFILE_REQUIRED"):
            runtime.open_ipc_session([1])
        with pytest.raises(RuntimeError, match="SONY_WIFI_PROFILE_REQUIRED"):
            worker.test_photo_fast("1/125")
        assert worker.read_info()["sony"]["session"]["captures"] == 1
    finally:
        runtime.shutdown()


def test_runtime_timestamp_survives_worker_busy(registry):
    sony = register(registry, MACS[0])
    runtime = CameraWorkerRuntime(worker_factory=_worker_factory, log_fn=lambda _: None)
    try:
        runtime.reconcile(config([sony]))
        worker = runtime.get_for_rig(1)
        until(lambda: ready(worker))
        first = worker.read_info()["sony"]["observed_at_utc"]
        assert first
        with ThreadPoolExecutor(max_workers=1) as pool:
            with worker._lock:
                stale = pool.submit(worker.sony_status).result(timeout=2)
        assert stale["sony"]["observed_at_utc"] == first
        assert stale["sony"]["information_stale"]
        assert stale["sony"]["state"] == "BUSY"
        assert stale["sony"]["error"] == "CAMERA_BUSY"
        assert stale["connected"] is None
        assert not stale["diagnostic_ready"] and not stale["connected"]
    finally:
        runtime.shutdown()


def test_autonomous_characterization_real_process_and_mock_bridge(registry, tmp_path, monkeypatch):
    from backend.sony_characterization_job import SonyCharacterizationJob
    from backend.sony_wifi_profile import load_candidate
    monkeypatch.setenv('SOLARTRIGGER_MOCK_ECLIPSE_GRID', '1')
    monkeypatch.setenv('TEST_SONY_PROFILES', str(tmp_path / 'profiles'))
    profile = register(registry, MACS[0])
    runtime = CameraWorkerRuntime(worker_factory=_worker_factory, log_fn=lambda _: None,
                                  sony_registry_factory=lambda: registry,
                                  sony_profile_directory=tmp_path / 'profiles')
    job = SonyCharacterizationJob(runtime, directory=tmp_path / 'profiles')
    try:
        runtime.reconcile(config([profile]))
        worker = runtime.get_for_rig(1)
        until(lambda: ready(worker))
        locator = 'sony:' + MACS[0]
        job.start(locator)
        until(lambda: job.snapshot()['question'] is not None)
        job.respond(job.snapshot()['question']['id'], True)
        until(lambda: not job.running, timeout=150)
        assert job.snapshot()['result']['status'] == 'OPERATIONAL', job.snapshot()
        candidate = load_candidate(MACS[0], profile['model'], tmp_path / 'profiles')
        assert len(candidate['observations']) >= 3
        assert worker.read_info()['production_ready'] is True
        assert worker.read_info()['sony']['session']['captures'] == job.snapshot()['result']['captures']
        with pytest.raises(SonyBridgeError, match='PROFILE_REQUIRED'):
            worker.init_settings()  # no lease leaked after the integrated job
        assert candidate['timing_contract']['supported_bracket_frames'] == [3, 5, 7, 9]
        # A second physical camera of the same model can become operational
        # without a RIG and without repeating the 171 model measurements.
        from backend.sony_wifi_qualification import load_production
        second = register(registry, MACS[1])
        assert second['model'] == profile['model']
        job.start('sony:' + MACS[1], validate_reference=True)
        until(lambda: job.snapshot()['question'] is not None, timeout=20)
        job.respond(job.snapshot()['question']['id'], True)
        until(lambda: not job.running, timeout=120)
        result = job.snapshot()['result']
        assert result['status'] == 'OPERATIONAL', job.snapshot()
        assert result['captures'] == 59 and result['model_captures'] == 0
        assert load_candidate(MACS[1], second['model'], tmp_path / 'profiles') == candidate
        assert load_production(MACS[1], second['model'], registry.qualification_identity(MACS[1]),
                               tmp_path / 'profiles')['status'] == 'PASS'
        assert worker.read_info()['production_ready'] is True
        assert runtime.get_for_rig(2) is None
        assert not runtime.sony_characterization_running()
    finally:
        job.shutdown()
        runtime.shutdown()


def test_explicit_worker_optics_refresh_persists_reference(registry):
    from backend.lens_discovery import refresh_auto_sony_optics
    sony = register(registry, MACS[0])
    cfg = config([sony])
    cfg['rigs'][0]['optics'] = {'focal_length_mm': None}
    runtime = CameraWorkerRuntime(worker_factory=_worker_factory, log_fn=lambda _: None)
    saved = []
    try:
        runtime.reconcile(cfg)
        worker = runtime.get_for_rig(1)
        until(lambda: ready(worker))
        assert not saved and cfg['rigs'][0]['optics']['focal_length_mm'] is None

        def refresh():
            return refresh_auto_sony_optics(
                runtime, load_config=lambda: cfg,
                save_config=lambda updated: saved.append(updated['rigs'][0]['optics'].copy()),
                trigger_busy=lambda: False)

        until(lambda: bool(refresh()['results']))
        assert saved == [{'focal_length_mm': 400, 'focal_length_source': 'auto'}]
        assert runtime.get_policy_config_for_rig(1)['optics']['focal_length_mm'] == 400
        assert worker.read_info()['sony']['session']['captures'] == 0
    finally:
        runtime.shutdown()


def test_unbound_registry_camera_uses_real_temporary_worker(registry, tmp_path, monkeypatch):
    from backend.sony_characterization_job import SonyCharacterizationJob
    monkeypatch.setenv('SOLARTRIGGER_MOCK_ECLIPSE_GRID', '1')
    register(registry, MACS[0])
    runtime = CameraWorkerRuntime(worker_factory=_worker_factory, log_fn=lambda _: None,
                                  sony_registry_factory=lambda: registry,
                                  sony_profile_directory=tmp_path / 'profiles')
    job = SonyCharacterizationJob(runtime, directory=tmp_path / 'profiles')
    try:
        assert runtime.active_camera_rig_ids() == ()
        assert runtime.sony_characterization_candidates()[0]['state'] == 'CONNECT_ON_START'
        job.start('sony:' + MACS[0])
        until(lambda: job.snapshot()['question'] or not job.running, timeout=20)
        assert job.snapshot()['question'], job.snapshot()
        assert runtime.active_camera_rig_ids() == ()
        job.shutdown(timeout=20)
        assert job.snapshot()['result']['status'] == 'CANCELLED'
        assert not runtime.sony_characterization_running()
        # A fresh connection must be possible after the temporary owner exits.
        with registry.open_registered(MACS[0]) as client:
            assert client.call('status')['captures'] == 0
    finally:
        job.shutdown(timeout=20)
        runtime.shutdown()


def _mock_qualification_main(*args):
    import services.sony_worker_service as svc
    svc.SonyCameraRegistry = _mock_factory
    _camera_process_main(*args, sony_qualification=True,
                         qualification_directory=os.environ['TEST_SONY_PROFILES'],
                         timed_qualification=os.environ.get('TEST_SONY_TIMED') == '1')


@pytest.mark.parametrize("timed", [False, True, "dryrun"])
def test_phase_adapter_through_ipc_and_native_mock(registry, tmp_path, monkeypatch, timed):
    from backend.sony_wifi_profile import (make_candidate, save_candidate, reference_check,
        validation_plan, bracket_views, shutter_code)
    from backend.trigger_runtime import RuntimeClock
    from tools.sony_wifi_qualify import run_qualification

    mac = MACS[0]
    record = register(registry, mac)
    owner = SonySessionSupervisor(registry, mac, poll_s=.05)
    owner.tick()
    try:
        live = owner.characterization_plan('operator')
    finally:
        assert owner.stop()

    # Synthetic timing evidence is exclusively for this mock test.
    def sample(cell):
        shutter, iso, aperture = cell[:3]
        count = cell[3] if len(cell) > 3 else 1
        views = bracket_views(shutter, count)
        photo = sum(views)*1000+3500
        data = dict(shutter=shutter, iso=iso, aperture=aperture, prepare_ms=1500,
                    photo_ms=photo, ready_ms=photo-10, first_ms=100,
                    last_ms=100+count-1, command_ms=50, events_ms=list(range(100, 100+count)))
        if count > 1:
            data.update(frames=count, step_ev=1, predicted_views_s=views)
        return data

    directory = tmp_path / 'profiles'
    monkeypatch.setenv('TEST_SONY_PROFILES', str(directory))
    monkeypatch.setenv('TEST_SONY_TIMED', '1' if timed else '0')
    cells = [(shutter_code('1/500'), 100, 0, n) for n in (1, 3, 5, 7, 9)]
    reference = make_candidate(mac, record['model'], [sample(c) for c in cells for _ in range(3)])
    save_candidate(reference, directory)
    expected = validation_plan(reference, live['cells'], live_capabilities=live['capabilities'])
    check = reference_check(reference, mac, [sample(c) for c, _ in expected], directory,
                            live_cells=live['cells'], live_capabilities=live['capabilities'],
                            initialization_settings=live['initialization_settings'])
    assert check['status'] == 'PASS'
    clock = RuntimeClock()
    clock.configure()
    logs = []
    if timed == "dryrun":
        from datetime import datetime, timedelta, timezone
        from contextlib import closing
        from scripts.camera_ipc_client import CameraIpcClient
        from scripts.fanout_camera_adapter import FanoutCameraAdapter
        from services.camera_service import CaptureIntent
        runtime = CameraWorkerRuntime(clock=clock, worker_factory=_worker_factory,
                                      sony_registry_factory=lambda: registry,
                                      sony_profile_directory=directory, log_fn=logs.append)
        cfg = config([record])
        try:
            runtime.reconcile(cfg)
            worker = runtime.get_for_rig(1)
            until(lambda: ready(worker))
            with pytest.raises(RuntimeError, match="SONY_WIFI_PROFILE_REQUIRED"):
                runtime.open_ipc_session((1,))
            with pytest.raises(SonyBridgeError, match="SONY_WIFI_QUALIFICATION_REQUIRED"):
                runtime.open_ipc_session((1,), sony_production=True)
            lease = runtime.open_ipc_session((1,), sony_dry_run=True)
            try:
                client = CameraIpcClient(lease.socket_path, lease.session_id, clock=clock)
                with closing(FanoutCameraAdapter(client)) as adapter:
                    adapter.initialize(aperture="f/8", iso="100")
                    target = (clock.now() + timedelta(seconds=3)).replace(tzinfo=timezone.utc)
                    deadline = target + timedelta(seconds=30)
                    prepared = adapter.prepare_capture(CaptureIntent(
                        None, None, None, ["1/1000", "1/500", "1/250"], "partial",
                        target, deadline, "truncate", origin="sony-dryrun"))
                    assert adapter.trigger_prepared(prepared, deadline=deadline).frames == 3
                assert worker.sony_status()["sony"]["session"]["captures"] == 3
            finally:
                runtime.close_ipc_session(lease.session_id)
            with pytest.raises(SonyBridgeError, match="SONY_WIFI_PROFILE_REQUIRED"):
                worker.init_settings()
            with pytest.raises(RuntimeError, match="SONY_WIFI_PROFILE_REQUIRED"):
                runtime.open_ipc_session((1,))
            # Test-only synthetic evidence; native tool is the real publisher.
            from backend.sony_wifi_qualification import (
                publish_production, reference_binding, invalidate_production,
            )
            from tests.test_sony_wifi_production import report
            publish_production(mac, record['model'], registry.qualification_identity(mac),
                               reference_binding(mac, record['model'], directory), report(),
                               dry_run_confirmed=True, directory=directory)
            assert worker.read_info()['production_ready']
            assert worker.preflight({'iso': '100', 'f-number': 'f/8'})['ok']
            with pytest.raises(RuntimeError, match="SONY_WIFI_PROFILE_REQUIRED"):
                runtime.open_ipc_session((1,))
            lease = runtime.open_ipc_session((1,), sony_production=True)
            try:
                client = CameraIpcClient(lease.socket_path, lease.session_id, clock=clock)
                with closing(FanoutCameraAdapter(client)) as adapter:
                    adapter.initialize(aperture="f/8", iso="100")
                    target = (clock.now() + timedelta(seconds=3)).replace(tzinfo=timezone.utc)
                    deadline = target + timedelta(seconds=30)
                    prepared = adapter.prepare_capture(CaptureIntent(
                        None, None, None, ["1/500"], "partial", target, deadline, "truncate"))
                    assert adapter.trigger_prepared(prepared, deadline=deadline).frames == 1
                    # Actual emergency intent, through real IPC and native mock.
                    emergency = CaptureIntent(None, None, None,
                        ["1/1000", "1/500", "1/250"], "totality",
                        datetime(1970, 1, 1, tzinfo=timezone.utc), None, None,
                        origin="emergency_totality")
                    result = adapter.trigger_prepared(adapter.prepare_capture(emergency), deadline=None)
                    assert result.frames == result.planned == 3
            finally:
                runtime.close_ipc_session(lease.session_id)
            # Journal recovery admits a scoped deferred lease, with no PHOTO
            # until the owner has revalidated and initialized the camera.
            lease = runtime.open_ipc_session((1,), sony_production=True,
                                             sony_background=True, sony_recovery=True)
            try:
                client = CameraIpcClient(lease.socket_path, lease.session_id, clock=clock)
                with closing(FanoutCameraAdapter(client)) as adapter:
                    def initialize_when_ready():
                        try:
                            adapter.initialize(aperture="f/8", iso="100")
                            return True
                        except RuntimeError:
                            return False
                    until(initialize_when_ready, timeout=30)
                    prepared = adapter.prepare_capture(emergency)
                    assert prepared.watchdog_timeout_s > prepared.estimated_total_s
                    assert adapter.trigger_prepared(prepared).frames == 3
                    stale = adapter.prepare_capture(emergency)
                    old_process = worker._process
                    old_process.kill(); old_process.join(2)
                    until(lambda: worker._process is not old_process and initialize_when_ready(), timeout=30)
                    with pytest.raises(RuntimeError):
                        adapter.trigger_prepared(stale)
                    assert adapter.trigger_prepared(adapter.prepare_capture(emergency)).frames == 3
            finally:
                runtime.close_ipc_session(lease.session_id)
            runtime.shutdown()
            runtime.reconcile(cfg)
            worker = runtime.get_for_rig(1)
            until(lambda: ready(worker))
            assert worker.read_info()['production_ready']
            invalidate_production(mac, directory)
            assert not worker.read_info()['production_ready']
            with pytest.raises(SonyBridgeError, match="SONY_WIFI_QUALIFICATION_REQUIRED"):
                runtime.open_ipc_session((1,), sony_production=True)
        finally:
            runtime.shutdown()
        return
    worker = ProcessCameraWorker(1, clock=clock, call_timeout_s=150,
                                 process_target=_mock_qualification_main, log_fn=logs.append)
    worker.configure_camera(record)
    # The mock lacks the long shutter grid offered by the real A7 V.
    steps = (
        ('partial-single', 'partial', ['1/500']),
        ('partial-bracket', 'partial', ['1/1000', '1/500', '1/250']),
        ('totality-bracket', 'totality', ['1/4000', '1/2000', '1/1000', '1/500',
                                        '1/250', '1/125', '1/60', '1/30', '1/15']),
    )
    report = run_qualification(worker, clock, steps=steps, log=logs.append, timed=timed)
    assert report['status'] == ('PHASE_TIMING_PASS' if timed else 'PHASE_ADAPTER_PASS')
    assert report['captures'] == 13 and report['production_ready'] is False
    assert [row['frames'] for row in report['checks']] == [1, 3, 9, 0]
    assert [int(line.split('frames=')[1].split()[0]) for line in logs
            if 'SONY_QUALIFICATION_GROUP frames=' in line] == [1, 3, 9]

    if timed:
        timing = [float(line.split('release_error_ms=')[1].split()[0])
                  for line in logs if 'SONY_TIMING frames=' in line]
        assert len(timing) == 3 and all(0 <= error <= 500 for error in timing)


def test_sony_maintenance_uses_runtime_owner_and_never_arms_production(registry):
    from backend.runtime_interlock import TriggerActiveError
    sony = register(registry, MACS[0])
    usb = {"backend": "gphoto2", "serial": "USB-TEST", "model": "USB TEST"}
    cfg = config([sony, usb])
    # A stale pre-migration RIG selector cannot change operational MF.
    cfg['rigs'][0]['focus_mode'] = 'autofocus'
    runtime = CameraWorkerRuntime(worker_factory=_worker_factory, log_fn=lambda _: None)
    opts = dict(gps=lambda: {'synced': True, 'timezone_name': 'UTC', 'utc_offset_minutes': 0},
                config_loader=lambda: cfg, trigger_busy=lambda: False)
    try:
        runtime.reconcile(cfg)
        worker = runtime.get_for_rig(1)
        until(lambda: ready(worker))
        with pytest.raises(TriggerActiveError):
            runtime.sony_maintenance(1, MACS[0], 'apply', **{**opts, 'trigger_busy': lambda: True})
        with pytest.raises(SonyBridgeError, match='CAMERA_IDENTITY_MISMATCH'):
            runtime.sony_maintenance(1, MACS[1], 'apply', **opts)
        lease = runtime.open_ipc_session([2])
        try:
            with pytest.raises(TriggerActiveError):
                runtime.sony_maintenance(1, MACS[0], 'apply', **opts)
        finally:
            runtime.close_ipc_session(lease.session_id)
        with pytest.raises(SonyBridgeError, match='GPS_SYNC_REQUIRED'):
            runtime.sony_maintenance(1, MACS[0], 'sync', **{**opts, 'gps': lambda: {}})
        applied = runtime.sony_maintenance(1, MACS[0], 'apply', **opts)
        assert applied['status'] == 'success'
        observed = applied['camera_info']
        assert observed['sony']['mac_address'] == MACS[0]
        assert observed['sony']['information_stale'] is False
        assert observed['diagnostic_ready'] is True
        rows = {r['name']: r for r in observed['eclipse_settings']}
        assert rows['FocusMode']['target'] == 'MF'
        assert rows['FocusMode']['status'] == 'compliant'
        assert rows['ShutterType']['actual'] == 'Electronic'
        assert rows['ShutterType']['status'] == 'compliant'
        assert rows['FileType']['status'] == 'compliant'
        result = runtime.sony_maintenance(1, MACS[0], 'sync', **opts)
        assert result['datetime_synced'] and result['timezone_synced'] and not result['gps_synced']
        sync = result['camera_info']['sony']['time_sync']
        assert sync['status'] == 'verified' and sync['timezone_verified']
        assert sync['at_utc']
        assert worker.read_info()['sony']['time_sync'] == sync
        assert runtime.sony_maintenance(1, MACS[0], 'apply', **opts)['camera_info']['sony']['time_sync'] == sync
        assert worker.read_info()['sony']['session']['captures'] == 0
        assert worker.read_info()['production_ready'] is False
    finally:
        runtime.shutdown()
