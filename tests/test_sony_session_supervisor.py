"""Persistent diagnostic ownership and failure containment."""
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import os
from pathlib import Path
import signal
import time

import pytest

from backend.sony_camera_registry import SonyCameraRegistry
from backend.sony_sdk_client import SonyBridgeError, SonySdkClient
from backend.sony_session_supervisor import SonySessionSupervisor, _health_projection

MACS = [f'02:00:00:00:00:{i:02X}' for i in range(1, 5)]
BINARY = Path(__file__).resolve().parents[1] / 'native/sony_sdk/build-mock/sony-sdk-bridge'


def until(predicate, seconds=8):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(.02)
    assert predicate(), 'condition did not become true'


@pytest.fixture
def registry(tmp_path, monkeypatch):
    if not BINARY.exists():
        pytest.skip('Build mock bridge first')
    monkeypatch.setenv('HOME', str(tmp_path))
    return SonyCameraRegistry(tmp_path / 'state', partial(SonySdkClient, BINARY, allow_mock=True))


def test_four_supervisors_and_idle_process_restart(registry):
    owners = []
    try:
        for mac in MACS:
            registry.register(mac, mac, 'test-user', 'test-password')
            owners.append(SonySessionSupervisor(registry, mac, poll_s=.05, retry_s=.05, max_retry_s=.2).start())
        until(lambda: all(o.snapshot()['state'] == 'READY' for o in owners))
        assert all(o.snapshot()['power']['battery_percent'] == 90 for o in owners)
        assert [o.snapshot()['ip_address'] for o in owners] == [f'192.0.2.{i}' for i in range(1, 5)]
        pids = [o._client.pid for o in owners]
        os.kill(pids[0], signal.SIGKILL)
        until(lambda: owners[0].snapshot()['connection_epoch'] == 2 and owners[0].snapshot()['state'] == 'READY')
        assert owners[0]._client.pid != pids[0]
        assert owners[0].snapshot()['ip_address'] == '192.0.2.1'
        assert [o._client.pid for o in owners[1:]] == pids[1:]
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(o.capture, n, acquire_timeout_s=3) for o, n in zip(owners, (1, 3, 5, 9))]
            assert [f.result(timeout=10)['received'] for f in futures] == [1, 3, 5, 9]
        until(lambda: all(o.snapshot()['state'] == 'READY' for o in owners))
    finally:
        assert all([o.stop() for o in owners])


def test_crash_during_capture_remains_blocked_after_restart(registry, tmp_path):
    registry.register(MACS[0], 'A', 'test-user', 'test-password')
    with SonySessionSupervisor(registry, MACS[0], poll_s=.05, retry_s=.05, max_retry_s=.2) as owner:
        until(lambda: owner.snapshot()['state'] == 'READY')
        pid = owner._client.pid
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(owner.capture, 9, acquire_timeout_s=3)
            marker = tmp_path / '.sony-remote-lab' / ('pending-' + 'SIM/IP/020000000001'.encode().hex())
            until(marker.exists)
            os.kill(pid, signal.SIGKILL)
            with pytest.raises(SonyBridgeError, match='BRIDGE_OUTCOME_UNKNOWN'):
                job.result(timeout=5)
        until(lambda: owner.snapshot()['state'] == 'BLOCKED')
        view = owner.snapshot()
        assert view['session']['reconciliation_required']
        assert view['session']['captures'] == 0
        assert view['last_capture_outcome'] == 'UNCERTAIN'
        with pytest.raises(SonyBridgeError, match='CAMERA_NOT_READY'):
            owner.capture(9, acquire_timeout_s=3)
        assert marker.exists()


class FakeClient:
    def __init__(self):
        self.connected = True
        self.degraded = False
        self.blocked = False
        self.ready = True
        self.recovered = 0
        self.closed = False

    def call(self, operation, **kwargs):
        if operation == 'recover_auto':
            self.recovered += 1
            self.blocked = False
            return {}
        return {'session': dict(connected=self.connected, blocked=self.blocked, network_degraded=self.degraded,
                    pending_capture=False, reconciliation_required=False, generation=1, faults=0, captures=0),
                'properties_ready': self.ready, 'idle': self.ready, 'ip_address': '192.0.2.1',
                'power': dict(battery_percent=23, external_power='usb', charging=None)}

    def close(self):
        self.closed = True


class FakeRegistry:
    def __init__(self, client, errors=()):
        self.client = client
        self.errors = list(errors)
        self.opens = 0

    def get(self, mac):
        return {'auto_connect': True}

    def open_registered(self, mac):
        self.opens += 1
        if self.errors:
            raise SonyBridgeError(self.errors.pop(0))
        return self.client


def test_idle_network_recovery_and_readiness():
    c = FakeClient()
    r = FakeRegistry(c)
    o = SonySessionSupervisor(r, MACS[0])
    c.ready = False
    o.tick()
    assert o.snapshot()['state'] == 'VERIFYING'
    c.ready = True
    o.tick()
    assert o.snapshot()['state'] == 'READY'
    c.degraded = True
    o.tick()
    assert o.snapshot()['state'] == 'RECOVERING'
    assert o.snapshot()['ip_address'] is None
    c.degraded = False
    c.blocked = True
    o.tick()
    assert c.recovered == 1
    assert o.snapshot()['state'] == 'RECOVERING'
    o.tick()
    assert o.snapshot()['state'] == 'READY' and r.opens == 1
    assert o.stop()
    assert c.closed


def test_ambiguous_auth_error_no_retry():
    r = FakeRegistry(FakeClient(), ['CONNECTION_FAILED'])
    o = SonySessionSupervisor(r, MACS[0])
    for _ in range(3):
        o.tick()
    assert r.opens == 1
    assert o.snapshot()['state'] == 'ATTENTION'
    assert o.stop()


def test_discovery_retry_with_backoff():
    r = FakeRegistry(FakeClient(), ['DEVICE_NOT_FOUND'])
    clock = [0.0]
    o = SonySessionSupervisor(r, MACS[0], monotonic=lambda: clock[0])
    o.tick()
    assert o.snapshot()['state'] == 'OFFLINE'
    o.tick()
    assert r.opens == 1
    clock[0] = 4
    o.tick()
    assert o.snapshot()['state'] == 'READY' and r.opens == 2
    assert o.stop()


@pytest.mark.parametrize("address", [None, "", "0.0.0.0", "invalid", "2001:db8::1", 123])
def test_unavailable_ip_does_not_block_ready(address):
    raw = FakeClient().call("health")
    raw["ip_address"] = address
    session, ready, idle, power, ip = _health_projection(raw)
    assert session["connected"] and ready and idle and ip is None


def test_unavailable_ip_is_cleared_on_stop():
    owner = SonySessionSupervisor(FakeRegistry(FakeClient()), MACS[0])
    owner.tick()
    assert owner.snapshot()["ip_address"] == "192.0.2.1"
    assert owner.stop()
    assert owner.snapshot()["ip_address"] is None


def test_last_valid_observation_survives_recovery_and_explicit_read(monkeypatch):
    from datetime import datetime, timezone, timedelta
    import backend.sony_session_supervisor as module
    class Clock(datetime):
        current = datetime(2026, 12, 16, tzinfo=timezone.utc)
        @classmethod
        def now(cls, tz=None):
            return cls.current.astimezone(tz)
    monkeypatch.setattr(module, "datetime", Clock)
    client = FakeClient()
    owner = SonySessionSupervisor(FakeRegistry(client), MACS[0])
    try:
        owner.tick()
        first = owner.snapshot()["observed_at_utc"]
        assert first == Clock.current.isoformat()
        assert not owner.snapshot()["information_stale"]
        Clock.current += timedelta(seconds=2)
        client.degraded = True
        owner.tick()
        assert owner.snapshot()["state"] == "RECOVERING"
        assert owner.snapshot()["observed_at_utc"] == first
        assert owner.snapshot()["information_stale"]
        owner._publish("OFFLINE", clear=True)
        assert owner.snapshot()["observed_at_utc"] == first
        client.degraded = False
        owner.tick()
        assert owner.snapshot()["state"] == "READY"
        assert owner.snapshot()["observed_at_utc"] == Clock.current.isoformat()
        Clock.current += timedelta(seconds=2)
        view = owner.refresh_info()
        assert view["observed_at_utc"] == Clock.current.isoformat()
        assert not view["information_stale"]
    finally:
        owner.stop()


@pytest.mark.parametrize("behavior", ["verified", "target_missed", "strict", "discard_failed", "identity_changed"])
def test_slow_production_set_never_releases_and_only_verified_skip_is_recoverable(monkeypatch, behavior):
    from backend.sony_wifi_execution import SonyCaptureGroup
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    class SlowClient(FakeClient):
        operations = []
        captures = 0

        def call(self, operation, *args, **kwargs):
            self.operations.append(operation)
            if operation == 'prepare_production':
                clock[0] += 1.4 if behavior == 'target_missed' else 1.55
                return dict(token=1, generation=1, faults=0, captures=0)
            if operation == 'discard_production':
                if behavior == 'discard_failed':
                    raise SonyBridgeError('SDK_OPERATION_FAILED')
                if behavior == 'identity_changed':
                    self.captures += 1
                return None
            assert operation == 'health'
            health = super().call(operation, **kwargs)
            health['session']['captures'] = self.captures
            return health

    client = SlowClient()
    owner = SonySessionSupervisor(FakeRegistry(client), MACS[0], monotonic=lambda: clock[0])
    owner.tick()
    identity = owner._characterization_identity()
    group = SonyCaptureGroup(65536+1000, 100, 800, (.0005, .001, .002), 1500, 2200)
    try:
        if behavior in ('verified', 'target_missed'):
            missed = behavior == 'target_missed'
            result = owner.execute_qualified_group(group, identity, deadline_monotonic=120,
                        target_monotonic=100.5 if missed else 102,
                        timing_tolerance_ms=500, allow_verified_skip=True)
            assert result['not_admitted'] == ('SONY_WIFI_TIMING_TARGET_MISSED' if missed
                                                else 'SONY_WIFI_TIMING_BUDGET_EXCEEDED')
            assert result['prepare_ms'] == pytest.approx(1400 if missed else 1550)
            assert owner._characterization_identity() == identity
            assert owner.snapshot()['last_capture_outcome'] == 'NOT_ADMITTED'
        else:
            code = {'strict': 'SONY_WIFI_TIMING_BUDGET_EXCEEDED',
                    'discard_failed': 'SDK_OPERATION_FAILED',
                    'identity_changed': 'STALE_PREPARATION'}[behavior]
            with pytest.raises(SonyBridgeError, match=code):
                owner.execute_qualified_group(group, identity, deadline_monotonic=120,
                        target_monotonic=102, timing_tolerance_ms=500,
                        allow_verified_skip=behavior != 'strict')
        assert 'fire_production' not in client.operations
        assert 'fire_production_timed' not in client.operations
        assert client.operations.count('discard_production') == 1
    finally:
        owner.stop()

def test_memory_card_projection_is_explicit_and_handles_multiple_slots():
    from backend.sony_session_supervisor import project_memory_card
    def slot(text, readable=True):
        return {"text": text, "readable": readable}
    assert project_memory_card([slot("absent"), slot("present")]) == "present"
    assert project_memory_card([slot("absent"), slot("absent")]) == "absent"
    assert project_memory_card([slot("absent"), slot("error")]) == "error"
    assert project_memory_card([slot("absent"), slot("present", False)]) == "unknown"
    assert project_memory_card([slot("unknown")]) == "unknown"
    assert project_memory_card([]) == "unknown"
    assert project_memory_card(None) == "unknown"


def test_reboot_bounded_asap_never_fires_after_slow_set(monkeypatch):
    from backend.sony_wifi_execution import SonyCaptureGroup
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    class SlowClient(FakeClient):
        operations = []
        def call(self, operation, *args, **kwargs):
            self.operations.append(operation)
            if operation == 'prepare_production':
                clock[0] += 5.0
                return dict(token=1, generation=1, faults=0, captures=0)
            if operation == 'discard_production':
                return None
            assert operation == 'health'
            return super().call(operation, **kwargs)

    client = SlowClient()
    owner = SonySessionSupervisor(FakeRegistry(client), MACS[0], monotonic=lambda: clock[0])
    owner.tick()
    identity = owner._characterization_identity()
    group = SonyCaptureGroup(65536+1000, 100, 800, (.0005, .001, .002), 1500, 2200)
    try:
        # Initially the group fits; the actual SET crosses the cutoff.
        assert owner.execute_qualified_group(group, identity, deadline_monotonic=104.0,
                            asap=True, bounded_asap=True, allow_verified_skip=True) is None
        assert 'prepare_production' in client.operations
        assert 'fire_production' not in client.operations
        assert client.operations.count('discard_production') == 1
        with pytest.raises(SonyBridgeError, match="INVALID_EMERGENCY_INTENT"):
            owner.execute_qualified_group(group, identity, deadline_monotonic=120, asap=True)
    finally:
        owner.stop()
