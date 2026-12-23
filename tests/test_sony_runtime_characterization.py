"""Autonomous Sony characterization: mock SDK and runtime ownership boundaries."""
from functools import partial
from pathlib import Path
from types import SimpleNamespace
import threading
import time

import pytest
from backend.camera_worker_runtime import CameraWorkerRuntime
from backend.sony_camera_registry import SonyCameraRegistry
from backend.sony_characterization_job import SonyCharacterizationJob
from backend.sony_sdk_client import SonySdkClient, SonyBridgeError
from backend.sony_session_supervisor import SonySessionSupervisor
from backend.sony_wifi_profile import advertised_characterization_plan, load_candidate, make_candidate, save_candidate

MAC = '02:00:00:00:00:01'
BINARY = Path(__file__).resolve().parents[1] / 'native/sony_sdk/build-mock/sony-sdk-bridge'


def test_plan_rejects_non_writable_iso():
    with pytest.raises(ValueError, match='ISO 100'):
        advertised_characterization_plan([{'name':'IsoSensitivity', 'readable':True, 'writable':False, 'choices':[100]}])


def test_native_plan_and_sample_no_replay_after_changed_identity(tmp_path, monkeypatch):
    if not BINARY.is_file():
        pytest.skip('Build mock bridge first')
    monkeypatch.setenv('HOME', str(tmp_path))
    registry = SonyCameraRegistry(tmp_path / 'registry', partial(SonySdkClient, BINARY, allow_mock=True))
    registry.register(MAC, 'test-camera', 'test-user', 'test-password')
    owner = SonySessionSupervisor(registry, MAC)
    try:
        owner.tick()
        plan = owner.characterization_plan()
        assert len(plan['cells']) > 0
        cell = plan['cells'][0]
        identity = plan['identity']
        measured = owner.characterization_sample(cell, identity)
        assert measured['sample']['iso'] == 100
        assert measured['identity']['captures'] == identity['captures'] + 1
        with pytest.raises(SonyBridgeError, match='STALE_PREPARATION'):
            owner.characterization_sample(cell, identity)
        assert owner.snapshot()['session']['captures'] == 1
    finally:
        owner.stop()


class FakeWorker:
    generation = 1
    def __init__(self):
        self.release = threading.Event()
        self.entered = threading.Event()
        self.info = {'model':'TEST', 'diagnostic_ready':True, 'sony':{'mac_address':MAC}}
    def sony_status(self):
        return self.info
    def sony_characterization_plan(self, focus_mode=None):
        assert focus_mode == 'manual'
        from tests.test_sony_shared_reference import fixture
        _, plan = fixture()
        return {**plan, 'identity': {'captures': 0}, 'initialization_settings': {'FocusMode': 1}}
    def sony_characterization_sample(self, cell, identity, *, generation):
        assert generation == self.generation
        self.entered.set()
        assert self.release.wait(5)
        from tests.test_sony_shared_reference import measurement
        from backend.sony_wifi_profile import cell_frames
        return {'identity': {'captures': identity['captures']+cell_frames(cell)}, 'sample': measurement(cell)}


class Registry:
    def __init__(self):
        self.records = [{
            'device_id':'sony:'+MAC, 'backend':'sony_sdk', 'transport':'wifi',
            'mac_address':MAC, 'model':'TEST', 'name':'Camera', 'auto_connect':True,
        }]

    def qualification_identity(self, mac):
        return 'pinned' if self.get(mac) else None

    def list(self):
        return list(self.records)

    def get(self, mac):
        return next((r for r in self.records if r['mac_address'] == mac), None)


def setup_job(tmp_path):
    registry = Registry()
    runtime = CameraWorkerRuntime(sony_registry_factory=lambda: registry,
                                  sony_profile_directory=tmp_path)
    worker = FakeWorker()
    runtime._registry[1] = worker
    runtime._camera_entries[1] = {'device_id':'sony:'+MAC, 'backend':'sony_sdk', 'transport':'wifi', 'mac_address':MAC, 'model':'TEST'}
    return runtime, worker, SonyCharacterizationJob(runtime, directory=tmp_path)


def test_busy_bound_camera_candidate_is_not_disconnected_or_admitted(tmp_path):
    runtime, worker, _job = setup_job(tmp_path)
    worker.info = {'connected': None, 'diagnostic_ready': False,
                   'sony': {'mac_address': MAC, 'state': 'BUSY', 'error': 'CAMERA_BUSY'}}
    candidate, = runtime.sony_characterization_candidates()
    assert candidate['state'] == 'BUSY'
    assert candidate['unavailable_reason'] == 'CAMERA_BUSY'
    assert candidate['available'] is False
    assert candidate['present'] is None
    assert candidate['operational'] is False


def wait_question(job):
    end = time.monotonic()+3
    while time.monotonic()<end:
        question = job.snapshot()['question']
        if question:
            return question['id']
        time.sleep(.01)
    raise AssertionError(job.snapshot())


def test_runtime_reservation_cancel_keeps_old_candidate(tmp_path):
    runtime, worker, job = setup_job(tmp_path)
    sample = {'shutter':65536+125,'iso':100,'aperture':0,'prepare_ms':20,
              'photo_ms':30,'ready_ms':25,'first_ms':10,'last_ms':10,'command_ms':5,'events_ms':[10]}
    previous = make_candidate(MAC, 'TEST', [sample]*3)
    target = save_candidate(previous, tmp_path)
    previous_bytes = target.read_bytes()
    worker.info['sony']['characterization'] = {'qualification':'CANDIDATE'}
    job.start('sony:'+MAC, replace_existing=True)
    job.respond(wait_question(job), True)
    assert worker.entered.wait(3)
    assert runtime.sony_characterization_running()
    with pytest.raises(RuntimeError, match='SONY_CHARACTERIZATION_ACTIVE'):
        runtime.release_idle_workers()
    with pytest.raises(RuntimeError, match='SONY_CHARACTERIZATION_ACTIVE'):
        runtime.open_ipc_session()
    with pytest.raises(RuntimeError, match='SONY_CHARACTERIZATION_ACTIVE'):
        runtime.run_portal_camera_mutation(lambda: pytest.fail('must not execute'))
    job.cancel()
    assert runtime.sony_characterization_running()
    worker.release.set()
    job._thread.join(5)
    assert job.snapshot()['result']['status']=='CANCELLED'
    assert not runtime.sony_characterization_running()
    assert target.read_bytes() == previous_bytes


def test_confirmed_samples_publish_operational_after_timed_validation(tmp_path):
    from backend.sony_wifi_qualification import load_production
    from tests.test_sony_wifi_production import report
    runtime, worker, job = setup_job(tmp_path)
    worker.release.set()
    def timed(selected, focus, directory, generation):
        assert selected is worker and focus == 'manual' and generation == 1
        assert runtime.sony_characterization_running()
        assert load_production(MAC, 'TEST', 'pinned', tmp_path)['status'] != 'PASS'
        return report()
    job._timed_validation = timed
    job.start('sony:'+MAC)
    job.respond(wait_question(job), True)
    job._thread.join(5)
    result = job.snapshot()['result']
    assert result['status']=='OPERATIONAL', result
    assert (result['model_captures'], result['reference_captures'], result['timed_captures']) == (171, 42, 17)
    assert load_production(MAC, 'TEST', 'pinned', tmp_path)['status'] == 'PASS'
    assert not runtime.sony_characterization_running()


def test_failed_timed_validation_keeps_old_model_and_never_admits(tmp_path):
    from tests.test_sony_shared_reference import fixture
    from backend.sony_wifi_qualification import load_production
    runtime, worker, job = setup_job(tmp_path)
    previous, _ = fixture()
    previous = dict(previous, model='TEST')
    target = save_candidate(previous, tmp_path)
    original = target.read_bytes()
    worker.release.set()
    def fail(*args):
        raise SonyBridgeError('SONY_WIFI_TIMING_BUDGET_EXCEEDED')
    job._timed_validation = fail
    job.start('sony:'+MAC, replace_existing=True)
    job.respond(wait_question(job), True)
    job._thread.join(5)
    assert job.snapshot()['result']['status'] == 'FAILED'
    assert target.read_bytes() == original
    assert load_production(MAC, 'TEST', 'pinned', tmp_path)['status'] != 'PASS'
    assert not runtime.sony_characterization_running()


def test_trigger_start_emergency_and_diagnostic_refuse_reserved_camera(tmp_path):
    from backend.trigger_service import TriggerService, TriggerValidationError
    runtime, worker, job = setup_job(tmp_path)
    trigger = TriggerService.__new__(TriggerService)
    trigger.camera_runtime = runtime
    trigger._lock = threading.RLock()
    job.start('sony:'+MAC)
    try:
        for callback in (trigger.start, trigger.start_totality_only,
                         lambda: trigger.run_camera_diagnostic(lambda: pytest.fail('must not capture'))):
            with pytest.raises(TriggerValidationError, match='characterization is active'):
                callback()
    finally:
        job.shutdown(timeout=5)


def test_http_sony_characterization_uses_remote_not_usb(monkeypatch):
    from flask import Flask
    from backend import camera_characterization_routes as routes
    calls = []
    monkeypatch.setattr(routes, 'runtime_client_enabled', lambda: True)
    monkeypatch.setattr(routes, 'get_cached_inventory', lambda: {'camera': []})
    def rpc(action, payload=None):
        calls.append((action,payload))
        if action == 'status':
            return {'running':False, 'job_id':None, 'candidates':[
                {'transport_locator':'sony:'+MAC,'characterized':False}]}
        return {'status':'started'}
    monkeypatch.setattr(routes, 'sony_characterization_rpc', rpc)
    monkeypatch.setattr(routes, 'get_camera_worker_runtime', lambda: pytest.fail('USB runtime must not be used'))
    app = Flask(__name__)
    routes.register_characterization_routes(app, lambda: {})
    with app.test_client() as client:
        assert client.get('/api/camera-characterization').json['qualification_candidates'][0]['transport_locator']=='sony:'+MAC
        response = client.post('/api/camera-characterization/start', json={'locator':'sony:'+MAC})
        assert response.status_code == 202
        assert calls[-1] == ('start',{'locator':'sony:'+MAC,'replace_existing':False})


def test_eclipse_bracket_plan_uses_compact_advertised_grid():
    from backend.sony_exposure_planner import SONY_SPEEDS
    from backend.sony_wifi_profile import BRACKET_DRIVE, bracket_views, cell_frames, shutter_code
    raw = [
        {'name': 'IsoSensitivity', 'readable': True, 'writable': True, 'choices': [100]},
        {'name': 'ShutterSpeed', 'readable': True, 'writable': True,
         'choices': [shutter_code(speed) for speed, _ in SONY_SPEEDS if 1/8000 <= _ <= 30]},
        {'name': 'DriveMode', 'readable': True, 'writable': True, 'choices': [1, *BRACKET_DRIVE.values()]},
    ]
    plan = advertised_characterization_plan(raw)
    singles = [c[0] for c in plan['cells'] if cell_frames(c) == 1]
    assert singles == [shutter_code(s) for s in ('1/8000', '1/500', '1/30', '1/4', '1', '8')]
    assert sum(cell_frames(c) == 3 for c in plan['cells']) == 3
    for size in (5, 7, 9):
        assert sum(cell_frames(c) == size for c in plan['cells']) == 2
    assert {cell_frames(c) for c in plan['cells']} == {1, 3, 5, 7, 9}
    for size in BRACKET_DRIVE:
        assert max(max(bracket_views(c[0], size)) for c in plan['cells'] if cell_frames(c) == size) == 8
    assert sum(map(cell_frames, plan['cells'])) * plan['repeats'] == 171
    legacy = advertised_characterization_plan(raw, exhaustive=True)
    assert sum(map(cell_frames, legacy['cells'])) * legacy['repeats'] == 426
    raw[1]['choices'] = [shutter_code(speed) for speed, _ in SONY_SPEEDS]
    wider = advertised_characterization_plan(raw)
    assert sum(map(cell_frames, wider['cells'])) * wider['repeats'] == 171
    raw[-1]['choices'] = [1, BRACKET_DRIVE[3]]
    assert {cell_frames(c) for c in advertised_characterization_plan(raw)['cells']} == {1, 3}


@pytest.mark.parametrize("focus_mode,no_lens,expected", [
    ("manual", False, 1),
    ("eaf", False, 1),
    ("autofocus", False, 2),
    ("manual", True, 1),
    ("autofocus", True, None),
])
def test_explicit_focus_policy_and_eclipse_initialization(tmp_path, monkeypatch, focus_mode, no_lens, expected):
    if not BINARY.is_file():
        pytest.skip("Build mock bridge first")
    monkeypatch.setenv("HOME", str(tmp_path))
    if no_lens:
        monkeypatch.setenv("SOLARTRIGGER_MOCK_NO_LENS", "1")
    registry = SonyCameraRegistry(tmp_path / "registry", partial(SonySdkClient, BINARY, allow_mock=True))
    entry = registry.register(MAC, "test-camera", "test-user", "test-password")
    owner = SonySessionSupervisor(registry, MAC)
    try:
        owner.tick()
        if expected is None:
            with pytest.raises(SonyBridgeError, match="AUTOFOCUS_LENS_UNAVAILABLE"):
                owner.characterization_plan(focus_mode)
            return
        # Simulate the human setting AF-S on the camera before initialization.
        if expected == 2:
            owner._client.call("set", "FocusMode", 2)
        plan = owner.characterization_plan(focus_mode)
        settings = plan["initialization_settings"]
        assert settings["FocusMode"] == expected
        assert settings["AFWithShutter"] == 1 and settings["PreAF"] == 1
        assert settings["ShutterType"] == 3 and settings["TimeShiftShooting"] == 1
        assert settings["RAW_FileCompressionType"] == 5
        assert plan["identity"]["captures"] == 0
        owner.characterization_sample(plan["cells"][0], plan["identity"])
        assert owner._client.call("get", "FocusMode")["value"] == expected
    finally:
        owner.stop()


@pytest.mark.parametrize("focus_mode,physical_mode", [("autofocus", 1), ("manual", 2), ("eaf", 2)])
def test_eclipse_initialization_does_not_change_operator_focus(tmp_path, monkeypatch, focus_mode, physical_mode):
    if not BINARY.is_file():
        pytest.skip("Build mock bridge first")
    monkeypatch.setenv("HOME", str(tmp_path))
    registry = SonyCameraRegistry(tmp_path / "registry", partial(SonySdkClient, BINARY, allow_mock=True))
    registry.register(MAC, "test-camera", "test-user", "test-password")
    owner = SonySessionSupervisor(registry, MAC)
    try:
        owner.tick()
        owner._client.call("set", "FocusMode", physical_mode)
        with pytest.raises(SonyBridgeError, match="INITIALIZATION_FAILED_FocusMode"):
            owner.characterization_plan(focus_mode)
        assert owner._client.call("get", "FocusMode")["value"] == physical_mode
    finally:
        owner.stop()

def test_registry_candidates_without_rig_and_ephemeral_owner(tmp_path):
    registry = Registry()
    created = []

    class TemporaryWorker(FakeWorker):
        def configure_camera(self, entry):
            assert entry['mac_address'] == MAC
        def start(self):
            self.started = True
        def stop(self, timeout=2):
            self.stopped = True
            return True

    def factory(**kwargs):
        assert kwargs['rig_id'] == 0
        worker = TemporaryWorker()
        created.append(worker)
        return worker

    runtime = CameraWorkerRuntime(worker_factory=factory,
                                  sony_registry_factory=lambda: registry,
                                  sony_profile_directory=tmp_path)
    job = SonyCharacterizationJob(runtime, directory=tmp_path)
    candidate, = runtime.sony_characterization_candidates()
    assert candidate['state'] == 'CONNECT_ON_START' and candidate['available']
    assert runtime.active_camera_rig_ids() == () and not created
    job.start('sony:'+MAC)
    try:
        wait_question(job)
        assert len(created) == 1 and created[0].started
        assert runtime.active_camera_rig_ids() == ()
        busy, = runtime.sony_characterization_candidates()
        assert not busy['available'] and busy['state'] == 'BUSY'
        with pytest.raises(RuntimeError, match='SONY_CHARACTERIZATION_ACTIVE'):
            runtime.reconcile({'rigs': []})
    finally:
        job.shutdown(timeout=5)
    assert created[0].stopped
    assert not runtime.sony_characterization_running()
    assert not runtime._registry and not runtime._camera_entries
    assert job.snapshot()['result']['status'] == 'CANCELLED'
    assert not list(tmp_path.glob('*.json'))


def test_registered_bound_unavailable_is_visible_and_not_admitted(tmp_path):
    runtime, worker, _ = setup_job(tmp_path)
    worker.info['diagnostic_ready'] = False
    worker.info['sony'].update(state='RECOVERING', error='SESSION_BLOCKED')
    candidate, = runtime.sony_characterization_candidates()
    assert not candidate['available']
    assert candidate['state'] == 'RECOVERING'
    assert candidate['unavailable_reason'] == 'SESSION_BLOCKED'
    with pytest.raises(ValueError):
        runtime.reserve_sony_characterization('sony:'+MAC, replace_existing=False)
    worker.info['diagnostic_ready'] = True
    owner, entry, selected = runtime.reserve_sony_characterization('sony:'+MAC, replace_existing=False)
    assert selected is worker and 'focus_mode' not in entry
    assert not entry.get('standalone')
    runtime.release_sony_characterization(owner)


def test_failed_standalone_stop_keeps_runtime_reserved(tmp_path):
    class Worker(FakeWorker):
        def configure_camera(self, entry):
            pass
        def stop(self, timeout=2):
            return False
    registry = Registry()
    runtime = CameraWorkerRuntime(worker_factory=lambda **kw: Worker(),
                                  sony_registry_factory=lambda: registry,
                                  sony_profile_directory=tmp_path)
    owner, _, _ = runtime.reserve_sony_characterization('sony:'+MAC, replace_existing=False)
    with pytest.raises(RuntimeError, match='SONY_CHARACTERIZATION_RELEASE_FAILED'):
        runtime.release_sony_characterization(owner)
    assert runtime.sony_characterization_running()
    with pytest.raises(RuntimeError, match='SONY_CHARACTERIZATION_ACTIVE'):
        runtime.reconcile({'rigs': []})


@pytest.mark.parametrize('physical_mode', [1, 2])
def test_operator_characterization_uses_physical_mode(tmp_path, monkeypatch, physical_mode):
    if not BINARY.is_file():
        pytest.skip("Build mock bridge first")
    monkeypatch.setenv("HOME", str(tmp_path))
    registry = SonyCameraRegistry(tmp_path / "registry", partial(SonySdkClient, BINARY, allow_mock=True))
    registry.register(MAC, "test-camera", "test-user", "test-password")
    owner = SonySessionSupervisor(registry, MAC)
    try:
        owner.tick()
        owner._client.call("set", "FocusMode", physical_mode)
        plan = owner.characterization_plan('operator')
        assert plan['identity']['captures'] == 0
        assert plan['initialization_settings']['FocusMode'] == physical_mode
        assert owner._client.call("get", "FocusMode")["value"] == physical_mode
    finally:
        owner.stop()


def test_model_reference_available_without_rig_or_connection(tmp_path):
    registry = Registry()
    sample = {'shutter':65536+125,'iso':100,'aperture':0,'prepare_ms':20,
              'photo_ms':30,'ready_ms':25,'first_ms':10,'last_ms':10,'command_ms':5,'events_ms':[10]}
    save_candidate(make_candidate(MAC, 'TEST', [sample]*3), tmp_path)
    runtime = CameraWorkerRuntime(sony_registry_factory=lambda: registry,
                                  sony_profile_directory=tmp_path)
    candidate, = runtime.sony_characterization_candidates()
    assert candidate['characterized']
    assert candidate['reference_action'] == 'recharacterize'
    assert candidate['reference_check']['status'] == 'RECHARACTERIZE_REQUIRED'
    with pytest.raises(ValueError):
        runtime.reserve_sony_characterization('sony:'+MAC, replace_existing=False)


def test_timed_validation_cancellation_disarms_private_worker(tmp_path, monkeypatch):
    from backend.camera_characterization import Cancelled
    import backend.sony_characterization_job as mod
    runtime, worker, job = setup_job(tmp_path)
    events = []
    worker.begin_sony_characterization_validation = lambda *a, **k: events.append('arm') or True
    worker.end_sony_dry_run = lambda: events.append('disarm') or True
    def cancel(*args, **kwargs):
        assert kwargs['owned_worker'] is True and kwargs['timed'] is True
        events.append('timed')
        raise Cancelled('operator cancelled')
    monkeypatch.setattr(mod, 'run_qualification', cancel)
    with pytest.raises(Cancelled):
        job._timed_validation(worker, 'operator', tmp_path, 1)
    assert events == ['arm', 'timed', 'disarm']


def test_missing_timed_capability_never_asks_to_capture(tmp_path):
    runtime, worker, job = setup_job(tmp_path)
    original = worker.sony_characterization_plan
    def plan(mode):
        value = original(mode)
        value['capabilities']['DriveMode']['choices'] = [1]
        return value
    worker.sony_characterization_plan = plan
    job.start('sony:'+MAC)
    job._thread.join(5)
    assert job.snapshot()['result']['error'] == 'TIMED_VALIDATION_CAPABILITIES_UNAVAILABLE'
    assert not worker.entered.is_set()
    assert job.snapshot()['question'] is None
    assert not runtime.sony_characterization_running()


def test_new_model_measurements_remain_reusable_if_timed_validation_fails(tmp_path):
    from backend.sony_wifi_qualification import load_production
    runtime, worker, job = setup_job(tmp_path)
    worker.release.set()
    def fail(*args):
        raise SonyBridgeError('SONY_WIFI_TIMING_BUDGET_EXCEEDED')
    job._timed_validation = fail
    job.start('sony:'+MAC)
    job.respond(wait_question(job), True)
    job._thread.join(5)
    assert job.snapshot()['result']['status'] == 'FAILED'
    assert load_candidate(MAC, 'TEST', tmp_path)['model'] == 'TEST'
    assert load_production(MAC, 'TEST', 'pinned', tmp_path)['status'] != 'PASS'
    assert runtime.sony_characterization_candidates()[0]['reference_action'] == 'validate-reference'


@pytest.mark.parametrize("production", [False, True])
def test_operational_lease_uses_mf_regardless_of_legacy_focus_selector(tmp_path, production):
    calls = []
    worker = SimpleNamespace(
        begin_sony_production=lambda mode, directory: calls.append(("production", mode, directory)) or True,
        begin_sony_dry_run=lambda mode, directory: calls.append(("dryrun", mode, directory)) or True,
    )
    server = SimpleNamespace(
        socket_path=tmp_path / "fake.sock",
        start=lambda: None,
        activate_session=lambda session_id, allowed: calls.append(("scope", allowed)),
    )
    runtime = CameraWorkerRuntime(
        ipc_server_factory=lambda *a, **k: server,
        sony_profile_directory=tmp_path,
    )
    binding = {"backend": "sony_sdk", "transport": "wifi", "mac_address": MAC,
               "device_id": "sony:" + MAC, "model": "TEST"}
    runtime._registry[1] = worker
    runtime._camera_entries[1] = binding
    runtime._config = {"rigs": [{"rig_id": 1, "focus_mode": "autofocus",
                                 "devices": {"camera": binding}}]}
    runtime.open_ipc_session([1], sony_production=production, sony_dry_run=not production)
    assert calls == [
        ("production" if production else "dryrun", "manual", str(tmp_path)),
        ("scope", (1,)),
    ]


def test_camera_maintenance_ignores_legacy_autofocus_selector():
    calls = []
    runtime = CameraWorkerRuntime()
    binding = {"backend": "sony_sdk", "transport": "wifi", "mac_address": MAC,
               "device_id": "sony:" + MAC, "model": "TEST"}
    runtime._camera_entries[1] = binding
    runtime._registry[1] = SimpleNamespace(
        sony_maintenance=lambda action, mode: calls.append((action, mode)) or {"status": "success"}
    )
    config = {"rigs": [{"rig_id": 1, "focus_mode": "autofocus",
                         "devices": {"camera": binding}}]}
    assert runtime.sony_maintenance(1, MAC, "apply", gps=lambda: {},
        config_loader=lambda: config, trigger_busy=lambda: False)["status"] == "success"
    assert calls == [("apply", "manual")]
