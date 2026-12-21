"""Run after `native/sony_sdk/build.sh mock`; no physical camera required."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from functools import partial
import json
import os
from pathlib import Path
import signal
import stat
import time

import pytest

from backend.sony_sdk_client import SonyBridgeError, SonySdkClient, normalize_mac
from backend.sony_camera_registry import SonyCameraRegistry, SonyRegistryError

BINARY = Path(__file__).resolve().parents[1] / "native/sony_sdk/build-mock/sony-sdk-bridge"
MACS = [f"02:00:00:00:00:{i:02X}" for i in range(1, 5)]
USER = "test-user"
PASSWORD = "test-password"
FP = "MOCK-FINGERPRINT"


@pytest.fixture
def mock_factory(tmp_path, monkeypatch):
    if not BINARY.is_file():
        pytest.skip("Build the Sony simulator first: native/sony_sdk/build.sh mock")
    monkeypatch.setenv("HOME", str(tmp_path))
    return partial(SonySdkClient, BINARY, allow_mock=True)


@pytest.fixture
def registry(tmp_path, mock_factory):
    return SonyCameraRegistry(tmp_path / "var/state/sony_cameras", mock_factory)


@pytest.mark.parametrize("value", ["020000000001", "02-00-00-00-00-01", "02:00:00:00:00:01"])
def test_normalize_mac(value):
    assert normalize_mac(value) == MACS[0]


@pytest.mark.parametrize("value", ["192.168.50.29", "../../etc/passwd", "02:00:00:00:01", "02-00:00-00-00-01", "gg0000000001", None])
def test_invalid_mac(value):
    with pytest.raises(ValueError):
        normalize_mac(value)


def test_mock_requires_explicit_opt_in(mock_factory):
    with pytest.raises(SonyBridgeError, match="INCOMPATIBLE_BRIDGE"):
        SonySdkClient(BINARY)


def test_discover_four_unique_wifi_cameras(mock_factory):
    with mock_factory() as client:
        devices = client.discover()
    assert {d["mac_address"] for d in devices} == set(MACS)
    assert all(d["transport"] == "wifi" and d["backend"] == "sony_sdk" for d in devices)
    assert {d["ip_address"] for d in devices} == {f"192.0.2.{i}" for i in range(1,5)}


def test_registration_persists_pinned_fingerprint_without_public_secrets(registry):
    profile = registry.register(MACS[0], "Totality", USER, PASSWORD)
    assert profile["name"] == "Totality"
    assert profile["fingerprint_registered"] is True
    assert profile["mac_address"] == MACS[0]
    assert profile["device_id"] == "sony:" + MACS[0]
    assert registry.get(MACS[0]) == profile
    for view in (profile, registry.list(), registry.discover()):
        public = json.dumps(view)
        assert USER not in public and PASSWORD not in public and FP not in public
        assert '"authentication"' not in public
    private_file = registry.directory / "020000000001.json"
    assert stat.S_IMODE(private_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(registry.directory.stat().st_mode) == 0o700
    assert json.loads(private_file.read_text())["authentication"] == {"username": USER, "password": PASSWORD, "fingerprint": FP}
    # New registry instance, no UI intervention.
    reopened = SonyCameraRegistry(registry.directory, registry.client_factory)
    with reopened.open_registered(MACS[0]) as client:
        assert client.call("status")["connected"] is True
        assert client.call("get", "BatteryRemain")["value"] == 90
        assert client.call("set", "IsoSensitivity", 200)["verified_ms"] >= 0
        assert client.call("get", "IsoSensitivity")["value"] == 200
    for path in (registry.directory.parents[2] / ".sony-remote-lab").glob("bridge-*"):
        if path.suffix in (".log", ".csv"):
            text = path.read_text()
            assert USER not in text and PASSWORD not in text


def test_bad_credentials_not_saved_and_no_secret_in_error(registry):
    secret = "bad-password-never-log-this"
    with pytest.raises(SonyBridgeError, match="CONNECTION_FAILED") as error:
        registry.register(MACS[0], "Totality", USER, secret)
    assert secret not in str(error.value)
    assert registry.get(MACS[0]) is None
    assert not list(registry.directory.glob("*.json"))


def test_fingerprint_mismatch_refused_without_replacing_pin(registry):
    registry.register(MACS[0], "Totality", USER, PASSWORD)
    path = registry.directory / "020000000001.json"
    record = json.loads(path.read_text())
    record["authentication"]["fingerprint"] = "WRONG-PIN"
    path.write_text(json.dumps(record))
    with pytest.raises(SonyBridgeError, match="FINGERPRINT_CHANGED"):
        registry.open_registered(MACS[0])
    with pytest.raises(SonyBridgeError, match="FINGERPRINT_CHANGED"):
        registry.update_credentials(MACS[0], USER, PASSWORD)
    assert json.loads(path.read_text())["authentication"]["fingerprint"] == "WRONG-PIN"


def test_duplicate_registration_and_rename_preserve_identity(registry):
    before = registry.register(MACS[0], "Wide Angle", USER, PASSWORD)
    with pytest.raises(SonyRegistryError, match="ALREADY_REGISTERED"):
        registry.register(MACS[0], "Another Camera", USER, PASSWORD)
    after = registry.rename(MACS[0], "Corona")
    assert after["name"] == "Corona"
    assert after["device_id"] == before["device_id"]
    with pytest.raises(SonyBridgeError, match="CONNECTION_FAILED"):
        registry.update_credentials(MACS[0], USER, "wrong")
    with registry.open_registered(MACS[0]) as client:
        assert client.call("status")["connected"]
    assert registry.update_credentials(MACS[0], USER, PASSWORD)["name"] == "Corona"


def test_private_directory_and_files_fail_closed(tmp_path, registry):
    registry.register(MACS[0], "A", USER, PASSWORD)
    private_file = registry.directory / "020000000001.json"
    private_file.chmod(0o644)
    with pytest.raises(SonyRegistryError, match="UNSAFE_REGISTRY_PERMISSIONS"):
        registry.get(MACS[0])
    private_file.unlink()
    target = tmp_path / "unrelated"
    target.write_text("never open this")
    private_file.symlink_to(target)
    with pytest.raises(SonyRegistryError, match="UNSAFE_REGISTRY_FILE"):
        registry.get(MACS[0])
    assert target.read_text() == "never open this"
    registry.directory.chmod(0o755)
    with pytest.raises(SonyRegistryError, match="UNSAFE_REGISTRY_PERMISSIONS"):
        SonyCameraRegistry(registry.directory, registry.client_factory)


def test_same_mac_cannot_be_opened_in_two_native_processes(registry):
    registry.register(MACS[0], "A", USER, PASSWORD)
    with registry.open_registered(MACS[0]) as owner:
        with pytest.raises(SonyBridgeError, match="DEVICE_BUSY"):
            registry.open_registered(MACS[0])
        assert owner.capture(1)["received"] == 1
    with registry.open_registered(MACS[0]) as replacement:
        assert replacement.call("status")["connected"]


def test_four_independent_sessions_settings_and_parallel_captures(registry):
    for i, mac in enumerate(MACS):
        registry.register(mac, f"Camera {i+1}", USER, PASSWORD)
    with ExitStack() as stack:
        cameras = [stack.enter_context(registry.open_registered(mac)) for mac in MACS]
        assert len({c.pid for c in cameras}) == 4
        cameras[0].call("set", "IsoSensitivity", 400)
        assert [c.call("get", "IsoSensitivity")["value"] for c in cameras] == [400, 100, 100, 100]
        with ThreadPoolExecutor(max_workers=4) as executor:
            jobs = [executor.submit(c.capture, n) for c, n in zip(cameras, (1, 3, 5, 9))]
            results = [j.result(timeout=10) for j in jobs]
        assert [r["received"] for r in results] == [1, 3, 5, 9]
        assert all(r["ok"] for r in results)
        assert [c.call("status")["captures"] for c in cameras] == [1, 3, 5, 9]


def test_killed_camera_during_capture_does_not_stop_others_or_replay(registry, tmp_path):
    for i, mac in enumerate(MACS):
        registry.register(mac, f"Camera {i+1}", USER, PASSWORD)
    with ExitStack() as stack:
        cameras = [stack.enter_context(registry.open_registered(mac)) for mac in MACS]
        with ThreadPoolExecutor(max_workers=4) as executor:
            failed = executor.submit(cameras[0].capture, 9)
            marker = tmp_path / ".sony-remote-lab" / ("pending-" + "SIM/IP/020000000001".encode().hex())
            deadline = time.monotonic() + 5
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.005)
            assert marker.exists()
            # Kill after the durable admission marker, before a response.
            pid = cameras[0].pid
            assert pid is not None
            os.kill(pid, signal.SIGKILL)
            other_jobs = [executor.submit(c.capture, 3) for c in cameras[1:]]
            with pytest.raises(SonyBridgeError, match="BRIDGE_OUTCOME_UNKNOWN"):
                failed.result(timeout=5)
            assert all(j.result(timeout=10)["received"] == 3 for j in other_jobs)
        assert marker.exists()
        with pytest.raises(SonyBridgeError, match="BRIDGE_CLOSED"):
            cameras[0].capture(9)
        with registry.open_registered(MACS[0]) as reopened:
            assert reopened.call("status")["blocked"] is True
            with pytest.raises(SonyBridgeError, match="SDK_OPERATION_FAILED"):
                reopened.call("recover_auto")
            with pytest.raises(SonyBridgeError, match="SDK_OPERATION_FAILED"):
                reopened.capture(9)
            assert reopened.call("status")["captures"] == 0
        assert marker.exists()


def test_registration_recovers_after_two_empty_discoveries(registry, monkeypatch):
    monkeypatch.setenv('SOLARTRIGGER_MOCK_DISCOVERY_MISSES', '2')
    record = registry.register(MACS[0], 'Recovered', USER, PASSWORD)
    assert record['registered'] and record['mac_address'] == MACS[0]
    assert registry.list() == [record]


def test_registration_stops_after_bounded_discovery_misses(registry, monkeypatch):
    monkeypatch.setenv('SOLARTRIGGER_MOCK_DISCOVERY_MISSES', '4')
    with pytest.raises(SonyBridgeError, match='DEVICE_NOT_FOUND'):
        registry.register(MACS[0], 'Absent', USER, PASSWORD)
    assert registry.list() == []


def test_registration_never_substitutes_another_camera(registry):
    with pytest.raises(SonyBridgeError, match='DEVICE_NOT_FOUND'):
        registry.register('02:00:00:00:00:99', 'Absent', USER, PASSWORD)
    assert registry.list() == []


def test_wrong_credentials_after_rediscovery_are_not_persisted(registry, monkeypatch):
    monkeypatch.setenv('SOLARTRIGGER_MOCK_DISCOVERY_MISSES', '1')
    with pytest.raises(SonyBridgeError, match='CONNECTION_FAILED'):
        registry.register(MACS[0], 'Wrong', USER, 'wrong-password')
    assert registry.list() == []


def test_idle_health_refreshes_missing_discovery_address(mock_factory, monkeypatch):
    monkeypatch.setenv('SOLARTRIGGER_MOCK_FIRST_IP_UNKNOWN', '1')
    with mock_factory() as client:
        result = client.register(MACS[0], USER, PASSWORD)
        assert result['device']['ip_address'] is None
        health = client.call('health')
        assert health['ip_address'] == '192.0.2.1'
        assert health['session']['connected'] and health['idle']


def test_health_invalidates_old_ip_and_rechecks_after_reconnect(mock_factory, monkeypatch):
    monkeypatch.setenv('SOLARTRIGGER_MOCK_RECONNECT_NEW_IP', '1')
    with mock_factory() as client:
        client.register(MACS[0], USER, PASSWORD)
        assert client.call('health')['ip_address'] == '192.0.2.1'
        changed = client.call('health')
        assert changed['ip_address'] is None
        assert changed['session']['blocked'] is True
        client.call('recover_auto')
        recovered = client.call('health')
        assert recovered['ip_address'] == '192.0.2.101'
        assert recovered['properties_ready'] and recovered['idle']


def test_lens_health_reports_optics_without_capture(mock_factory):
    from backend.lens_discovery import project_sony_lens
    with mock_factory() as client:
        client.call('connect', MACS[0], USER, PASSWORD, FP)
        health = client.call('health')
        lens = project_sony_lens(health['lens_properties'])
        assert lens['detected'] and lens['focal_length_mm'] == 400
        assert lens['aperture'] == 5.6 and lens['focus_mode'] == 'MF'
        assert health['session']['captures'] == 0


def test_lens_health_no_electronic_lens(mock_factory, monkeypatch):
    from backend.lens_discovery import project_sony_lens
    monkeypatch.setenv('SOLARTRIGGER_MOCK_NO_LENS', '1')
    with mock_factory() as client:
        client.call('connect', MACS[0], USER, PASSWORD, FP)
        lens = project_sony_lens(client.call('health')['lens_properties'])
        assert not lens['detected'] and lens['focal_length_mm'] is None


def test_resume_eclipse_preserves_bracket_and_only_corrects_changed_settings(registry):
    from backend.sony_wifi_profile import BRACKET_DRIVE, shutter_code
    registry.register(MACS[0], "Recovery", USER, PASSWORD)
    with registry.open_registered(MACS[0]) as client:
        expected = client.call('initialize_eclipse', 0)
        client.call('set', 'DriveMode', BRACKET_DRIVE[3])
        client.call('set', 'WhiteBalance', 1)
        client.call('set', 'IsoSensitivity', 200)
        # Discard earlier preparations on resume, without issuing a release.
        old = client.call('prepare_production', shutter_code('1/500'), 200, 800, 3)
        assert client.call('resume_eclipse', 0) == expected
        assert client.call('get', 'DriveMode')['value'] == BRACKET_DRIVE[3]
        assert client.call('get', 'IsoSensitivity')['value'] == 200
        assert client.call('get', 'FNumber')['value'] == 800
        assert client.call('get', 'FocusMode')['value'] == 1
        assert client.call('get', 'WhiteBalance')['value'] == expected['WhiteBalance']
        assert client.call('status')['captures'] == 0
        with pytest.raises(SonyBridgeError, match='STALE_PREPARATION'):
            client.call('fire_production', old['token'], 30, time.monotonic_ns()+5_000_000_000)
        client.call('set', 'WhiteBalance', 1)
        assert client.call('resume_eclipse', 0) == expected
        assert client.call('get', 'WhiteBalance')['value'] == expected['WhiteBalance']
        assert client.call('get', 'DriveMode')['value'] == BRACKET_DRIVE[3]
        new = client.call('prepare_production', shutter_code('1/500'), 200, 800, 3)
        result = client.call('fire_production', new['token'], 30, time.monotonic_ns()+5_000_000_000)
        assert result['ok'] and result['received'] == 3


def test_camera_maintenance_targets_match_init_and_clock_no_capture(registry):
    from backend.sony_session_supervisor import SonySessionSupervisor
    from backend.sony_camera_maintenance import decorate_info, clock_reference
    from datetime import datetime, timezone
    registry.register(MACS[0], "Maintenance", USER, PASSWORD)
    owner = SonySessionSupervisor(registry, MACS[0])
    try:
        owner.tick()
        assert owner.snapshot()['state'] == 'READY'
        view = owner.snapshot()
        rows = decorate_info({'sony': view}, {'focus_mode': 'manual'})['eclipse_settings']
        settings = {row['name']: row for row in rows}
        assert settings['ShutterType']['actual'] == 'Mechanical'
        assert settings['ShutterType']['target'] == 'Electronic'
        assert settings['TimeShiftShooting']['actual'] == 'On'
        assert settings['TimeShiftShooting']['target'] == 'Off'
        assert owner.maintenance('apply', 'manual')['status'] == 'success'
        view = owner.snapshot()
        assert view['session']['captures'] == 0
        for key in ('ShutterType', 'TimeShiftShooting', 'RAW_FileCompressionType', 'ExposureProgramMode'):
            assert view['camera_settings'][key]['value'] == view['camera_settings'][key]['target']
        from zoneinfo import ZoneInfo
        offset = int(datetime.now(ZoneInfo('Europe/Paris')).utcoffset().total_seconds() // 60)
        ref = clock_reference({'synced': True, 'timezone_name': 'Europe/Paris', 'utc_offset_minutes': offset})
        result = owner.maintenance('sync', ref)
        local = datetime.fromisoformat(result['camera_datetime_local'])
        assert local.utcoffset().total_seconds() == offset * 60
        assert abs((local - datetime.now(timezone.utc)).total_seconds()) < 5
        sync = result['observation']['time_sync']
        assert datetime.fromisoformat(sync['at_local']) == datetime.fromisoformat(sync['at_utc'])
        assert result['datetime_synced'] and result['timezone_synced']
        assert result['gps_synced'] is False
        assert result['observation']['time_sync']['status'] == 'verified'
        assert owner.snapshot()['time_sync']['timezone_verified'] is True
        assert owner.snapshot()['session']['captures'] == 0
    finally:
        owner.stop()


def test_camera_maintenance_clock_ack_not_verified(registry, monkeypatch):
    from backend.sony_session_supervisor import SonySessionSupervisor
    from backend.sony_camera_maintenance import clock_reference
    monkeypatch.setenv('SOLARTRIGGER_MOCK_NO_ZONE', '1')
    registry.register(MACS[0], "Clock fallback", USER, PASSWORD)
    owner = SonySessionSupervisor(registry, MACS[0])
    try:
        owner.tick()
        result = owner.maintenance('sync', clock_reference(
            {'synced': True, 'timezone_name': 'UTC', 'utc_offset_minutes': 0}))
        assert result['clock_acknowledged'] is True
        assert result['observation']['time_sync']['status'] == 'acknowledged'
        assert not owner.snapshot()['time_sync']['timezone_verified']
        assert result['datetime_synced'] is False and result['timezone_synced'] is False
        assert owner.snapshot()['session']['captures'] == 0
    finally:
        owner.stop()

@pytest.mark.parametrize("env,expected", [
    (None, "present"), ("SOLARTRIGGER_MOCK_NO_CARD", "absent"),
    ("SOLARTRIGGER_MOCK_NO_MEDIA_STATUS", "unknown"),
])
def test_memory_card_health_without_capture(mock_factory, monkeypatch, env, expected):
    from backend.sony_session_supervisor import project_memory_card
    if env:
        monkeypatch.setenv(env, "1")
    with mock_factory() as client:
        client.call("connect", MACS[0], USER, PASSWORD, FP)
        health = client.call("health")
        assert project_memory_card(health["media_properties"]) == expected
        assert health["session"]["captures"] == 0
