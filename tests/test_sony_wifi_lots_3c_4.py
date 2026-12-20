"""Read-only inventory and exclusive native production preparation regressions."""
from functools import partial
import json
from pathlib import Path
from types import SimpleNamespace
import time

import pytest

from backend.runtime_interlock import TriggerActiveError
from backend.sony_camera_registry import SonyCameraRegistry, SonyRegistryError
from backend.sony_registry_operations import binding_from_record, canonical_binding, registered_inventory, operate
from backend.sony_sdk_client import SonySdkClient, SonyBridgeError
from backend.sony_wifi_profile import characterize, load_candidate, save_candidate, shutter_code, validate_candidate

BINARY = Path(__file__).resolve().parents[1] / 'native/sony_sdk/build-mock/sony-sdk-bridge'
MAC = '02:00:00:00:00:01'
OTHER = '02:00:00:00:00:02'
USER = 'test-user'
PASSWORD = 'test-password'


@pytest.fixture
def registry(tmp_path, monkeypatch):
    if not BINARY.is_file():
        pytest.skip('Build mock bridge first')
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('SOLARTRIGGER_ADMISSION_LOCK', raising=False)
    return SonyCameraRegistry(tmp_path / 'registry', partial(SonySdkClient, BINARY, allow_mock=True))


def register(registry, mac=MAC):
    return registry.register(mac, 'Corona', USER, PASSWORD)


def test_inventory_does_not_replace_usb_or_publish_secrets(registry):
    record = register(registry)
    usb = {'backend': 'profile-usb', 'device_id': 'USB1', 'present': True}
    merged = registered_inventory({'camera': [usb], 'mount': []}, registry)
    assert merged['camera'][0] == usb
    sony = merged['camera'][1]
    assert sony['present'] is None and sony['pilotable'] is True
    assert sony['mac_address'] == MAC
    assert canonical_binding(dict(binding_from_record(record), model='wrong'), registry) == binding_from_record(record)
    with pytest.raises(ValueError):
        canonical_binding(dict(binding_from_record(record), password=PASSWORD), registry)
    assert PASSWORD not in json.dumps(merged) and USER not in json.dumps(merged)


def test_enrollment_rejected_during_trigger_and_for_bound_camera(registry):
    record = register(registry)
    config = {'rigs': [{'rig_id': 1, 'devices': {'camera': binding_from_record(record)}}]}
    payload = dict(mac_address=MAC, name='X', username=USER, password=PASSWORD)
    kw = dict(config_loader=lambda: config, runtime=None, registry_factory=lambda: registry)
    with pytest.raises(TriggerActiveError):
        operate('discover', {}, trigger_busy=lambda: True, **kw)
    with pytest.raises(TriggerActiveError):
        operate('register', payload, trigger_busy=lambda: True, **kw)
    with pytest.raises(SonyRegistryError, match='CAMERA_BOUND'):
        operate('register', payload, trigger_busy=lambda: False, **kw)
    with pytest.raises(ValueError):
        operate('register', dict(payload, fingerprint='x'), trigger_busy=lambda: False, **kw)
    assert registry.get(MAC) == record


def test_status_rejects_stale_worker_identity(registry):
    record = register(registry)
    config = {'rigs': [{'rig_id': 1, 'devices': {'camera': binding_from_record(record)}}]}
    runtime = SimpleNamespace(get_for_rig=lambda rig_id: SimpleNamespace(read_info=lambda: {'sony': {'mac_address': OTHER, 'state': 'READY'}}))
    view = operate('status', {}, config_loader=lambda: config, runtime=runtime,
                   trigger_busy=lambda: False, registry_factory=lambda: registry)
    item, = view['cameras']
    assert item['rig_id'] == 1 and item['mac_address'] == MAC and item['info'] is None
    assert item['optics']['status'] == 'stale' and item['optics']['lens'] is None


def test_production_set_photo_separate_token_and_single_use(registry):
    register(registry)
    with registry.open_registered(MAC) as client:
        token = client.call('prepare_production', shutter_code('1/125'), 200, 560)['token']
        assert client.call('get', 'IsoSensitivity')['value'] == 200
        assert client.call('get', 'FNumber')['value'] == 560
        assert client.call('get', 'ExposureProgramMode')['value'] == 1
        assert client.call('get', 'WhiteBalance')['value'] == 2
        with pytest.raises(SonyBridgeError, match='STALE_PREPARATION'):
            client.call('fire_diagnostic', token, 30, time.monotonic_ns()+5_000_000_000)
        assert client.call('status')['captures'] == 0
        result = client.call('fire_production', token, 30, time.monotonic_ns()+5_000_000_000)
        assert result['ok'] and result['received'] == 1 and result['release_attempted']
        with pytest.raises(SonyBridgeError, match='STALE_PREPARATION'):
            client.call('fire_production', token, 30, time.monotonic_ns()+5_000_000_000)
        assert client.call('status')['captures'] == 1


def test_expired_production_and_setting_change_never_release(registry):
    register(registry)
    with registry.open_registered(MAC) as client:
        token = client.call('prepare_production', shutter_code('1/125'), 100, 560)['token']
        with pytest.raises(SonyBridgeError, match='EXPIRED'):
            client.call('fire_production', token, 30, time.monotonic_ns()-1)
        token = client.call('prepare_production', shutter_code('1/125'), 100, 560)['token']
        client.call('set', 'IsoSensitivity', 200)
        with pytest.raises(SonyBridgeError, match='STALE_PREPARATION'):
            client.call('fire_production', token, 30, time.monotonic_ns()+5_000_000_000)
        assert client.call('status')['captures'] == 0


def test_profile_is_per_mac_and_measurements_are_checked(registry, tmp_path):
    record = register(registry)
    with registry.open_registered(MAC) as client:
        profile = characterize(client, record, [(shutter_code('1/125'), 100, 560)], repeats=3)
        assert client.call('status')['captures'] == 3
    assert profile['qualification'] == 'CANDIDATE'
    assert profile['timing_contract']['supported_bracket_frames'] == []
    assert len(profile['observations']) == 3
    assert profile['cells'][0]['photo_budget_ms'] >= max(s['photo_ms'] for s in profile['observations'])
    directory = tmp_path / 'profiles'
    save_candidate(profile, directory)
    assert load_candidate(MAC, record['model'], directory) == profile
    with pytest.raises(ValueError):
        validate_candidate(profile, OTHER, record['model'])
    profile['cells'][0]['photo_budget_ms'] = 1
    with pytest.raises(ValueError):
        validate_candidate(profile, MAC, record['model'])


def test_unadvertised_exposure_never_shoots(registry):
    record = register(registry)
    with registry.open_registered(MAC) as client:
        with pytest.raises(ValueError, match='Shutter not uniquely advertised'):
            characterize(client, record, [(shutter_code('1/666'), 100, 560)])
        assert client.call('status')['captures'] == 0


def test_origin_guard_supports_installed_nginx_but_not_untrusted_proxy():
    from backend.sony_registry_operations import valid_browser_origin
    host = 'http://solartrigger.local/'
    assert valid_browser_origin('https://solartrigger.local', host, remote_addr='127.0.0.1', forwarded_proto='https')
    assert valid_browser_origin('http://solartrigger.local', host)
    assert not valid_browser_origin('https://solartrigger.local', host, remote_addr='192.0.2.1', forwarded_proto='https')
    assert not valid_browser_origin('https://evil.local', host, remote_addr='127.0.0.1', forwarded_proto='https')
    assert not valid_browser_origin(None, host, fetch_site='cross-site')
    assert not valid_browser_origin('http://solartrigger.local@evil.local', host)


def test_portal_rpc_registry_never_opens_private_storage(monkeypatch):
    from backend import sony_registry_operations as ops, runtime_rpc
    monkeypatch.setenv('SOLARTRIGGER_RUNTIME_CLIENT', '1')
    record = dict(device_id='sony:' + MAC, manufacturer='Sony', model='Camera',
                  backend='sony_sdk', transport='wifi', mac_address=MAC, name='Corona')
    calls = []

    def forbidden():
        pytest.fail('Portal attempted to open the private registry')

    class Client:
        def call(self, operation, payload, *, timeout):
            calls.append((operation, payload))
            return {'cameras': [record]}

    monkeypatch.setattr(ops, 'SonyCameraRegistry', forbidden)
    monkeypatch.setattr(runtime_rpc, 'RuntimeClient', Client)
    registry = ops.portal_registry()
    inventory = ops.registered_inventory({'camera': []}, registry)
    assert inventory['camera'][0]['mac_address'] == MAC
    assert ops.canonical_binding(dict(ops.binding_from_record(record), model='wrong'), registry) == ops.binding_from_record(record)
    assert registry.get(OTHER) is None
    assert calls == [('sony.list', {})] * 3


def test_portal_rpc_failure_never_falls_back_to_private_registry(monkeypatch):
    from backend import sony_registry_operations as ops, runtime_rpc
    monkeypatch.setenv('SOLARTRIGGER_RUNTIME_CLIENT', '1')

    def forbidden():
        pytest.fail('Portal attempted to open the private registry')

    class Client:
        def call(self, *args, **kwargs):
            raise runtime_rpc.RuntimeUnavailableError('offline')

    monkeypatch.setattr(ops, 'SonyCameraRegistry', forbidden)
    monkeypatch.setattr(runtime_rpc, 'RuntimeClient', Client)
    with pytest.raises(SonyRegistryError, match='SONY_REGISTRY_UNAVAILABLE'):
        ops.portal_registry().list()


@pytest.mark.parametrize('failure', [None, 'trigger', 'lease', 'stop', 'save'])
def test_forget_sony_is_runtime_owned_and_fail_closed(registry, tmp_path, failure):
    from backend.camera_worker_runtime import CameraWorkerRuntime
    from copy import deepcopy
    record = register(registry)
    other = register(registry, OTHER)
    profile = tmp_path / 'profile.json'
    profile.write_text('characterization evidence')
    config = {'rigs': [
        {'rig_id': 1, 'devices': {'camera': binding_from_record(record), 'mount': {'backend': 'indi'}}},
        {'rig_id': 2, 'devices': {'camera': binding_from_record(other)}},
    ]}
    events = []

    class Worker:
        def __init__(self, *, rig_id, **kwargs):
            self.rig_id = rig_id
        def start(self): pass
        def stop(self, timeout=None):
            events.append(('stop', self.rig_id))
            return failure != 'stop'

    runtime = CameraWorkerRuntime(worker_factory=Worker, log_fn=lambda *_: None)
    runtime.reconcile(config)
    other_worker = runtime.get_for_rig(2)
    if failure == 'lease':
        runtime._ipc_session_ids.add('diagnostic')

    saved = []
    def save(updated):
        events.append(('save', 1))
        assert registry.get(MAC) == record
        if failure == 'save':
            raise OSError('disk error')
        saved.append(deepcopy(updated))

    def delete():
        return operate('delete', {'mac_address': MAC}, trigger_busy=lambda: failure == 'trigger',
                       config_loader=lambda: config, runtime=runtime,
                       registry_factory=lambda: registry, config_saver=save)

    if failure:
        expected = TriggerActiveError if failure == 'trigger' else OSError if failure == 'save' else SonyRegistryError
        with pytest.raises(expected):
            delete()
        assert registry.get(MAC) == record
        assert not saved
        if failure in ('trigger', 'lease'):
            assert not events
        if failure == 'stop':
            assert runtime.get_for_rig(1) is not None
            assert events == [('stop', 1)]
    else:
        assert delete() == {'deleted': True, 'mac_address': MAC, 'detached_rigs': [1]}
        assert events == [('stop', 1), ('save', 1)]
        assert saved[0]['rigs'][0]['devices'] == {'camera': None, 'mount': {'backend': 'indi'}}
        assert saved[0]['rigs'][1] == config['rigs'][1]
        assert runtime.get_for_rig(1) is None
        assert registry.get(MAC) is None
        assert register(registry)['registered'] is True
    assert config['rigs'][0]['devices']['camera'] == binding_from_record(record)
    assert runtime.get_for_rig(2) is other_worker
    assert registry.get(OTHER) == other
    assert profile.read_text() == 'characterization evidence'


def test_forget_unbound_camera_does_not_rewrite_config(registry):
    from backend.camera_worker_runtime import CameraWorkerRuntime
    register(registry)
    runtime = CameraWorkerRuntime()
    result = operate('delete', {'mac_address': MAC}, trigger_busy=lambda: False,
        config_loader=lambda: {'rigs': []}, runtime=runtime,
        registry_factory=lambda: registry, config_saver=lambda *_: pytest.fail('unexpected save'))
    assert result['detached_rigs'] == []
    assert registry.list() == []
    with pytest.raises(SonyRegistryError, match='NOT_REGISTERED'):
        operate('delete', {'mac_address': MAC}, trigger_busy=lambda: False,
            config_loader=lambda: {'rigs': []}, runtime=runtime, registry_factory=lambda: registry)


def test_stale_rpc_binding_cannot_recreate_deleted_camera(registry, monkeypatch):
    from backend import sony_camera_registry, rig_runtime
    from backend.camera_worker_runtime import CameraWorkerRuntime
    record = register(registry)
    config = {'rigs': [{'rig_id': 1, 'devices': {'camera': binding_from_record(record)}}]}
    monkeypatch.setattr(sony_camera_registry, 'SonyCameraRegistry', lambda: registry)
    monkeypatch.setattr(rig_runtime, 'load_rig_configuration', lambda: {'rigs': []})
    runtime = CameraWorkerRuntime(worker_factory=lambda **kw: pytest.fail('worker created'))
    with pytest.raises(SonyRegistryError, match='STALE_CAMERA_BINDING'):
        runtime.reconcile_registered(config)
    registry.delete(MAC)
    with pytest.raises(SonyRegistryError, match='NOT_REGISTERED'):
        runtime.reconcile_registered(config)


def test_register_releases_orphaned_binding(registry):
    from backend.camera_worker_runtime import CameraWorkerRuntime
    record = register(registry)
    config = {'rigs': [{'rig_id': 1, 'devices': {'camera': binding_from_record(record)}}]}
    registry.delete(MAC)
    saved = []
    result = operate('register', dict(mac_address=MAC, name='New', username=USER, password=PASSWORD),
                     trigger_busy=lambda: False, config_loader=lambda: config,
                     runtime=CameraWorkerRuntime(), registry_factory=lambda: registry,
                     config_saver=saved.append)
    assert saved[0]['rigs'][0]['devices']['camera'] is None
    assert config['rigs'][0]['devices']['camera'] == binding_from_record(record)
    assert result['camera']['registered'] and registry.get(MAC)['name'] == 'New'


def test_mixed_characterization_bracket_evidence_and_native_counts(registry, tmp_path):
    from backend.sony_wifi_profile import make_candidate, measure_cell, bracket_views
    record = register(registry)
    observations = []
    with registry.open_registered(MAC) as client:
        for frames in (1, 3, 5, 7, 9):
            for _ in range(3):
                observations.append(measure_cell(client, shutter_code('1/250'), 100, 0, frames))
        assert client.call('status')['captures'] == 75
    profile = make_candidate(MAC, record['model'], observations)
    assert profile['schema_version'] == 2
    assert profile['timing_contract']['supported_bracket_frames'] == [3, 5, 7, 9]
    assert len(profile['cells']) == 5
    assert all(c['samples'] == 3 for c in profile['cells'])
    assert profile['cells'][-1]['predicted_views_s'] == bracket_views(shutter_code('1/250'), 9)
    save_candidate(profile, tmp_path)
    assert load_candidate(MAC, record['model'], tmp_path) == profile
    observations[-1]['events_ms'].pop()
    with pytest.raises(ValueError, match='Inconsistent observed durations'):
        make_candidate(MAC, record['model'], observations)


def test_native_bracket_token_cannot_be_replayed(registry):
    register(registry)
    with registry.open_registered(MAC) as client:
        token = client.call('prepare_production', shutter_code('1/250'), 100, 0, 7)['token']
        assert client.call('get', 'DriveMode')['value'] == 0x4031c
        result = client.call('fire_production', token, 30, time.monotonic_ns()+5_000_000_000)
        assert result['ok'] and result['received'] == result['expected'] == 7
        with pytest.raises(SonyBridgeError, match='STALE_PREPARATION'):
            client.call('fire_production', token, 30, time.monotonic_ns()+5_000_000_000)
        assert client.call('status')['captures'] == 7
