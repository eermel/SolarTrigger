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
from backend.sony_session_supervisor import SonySessionSupervisor
from backend.sony_wifi_network import probe_hotspot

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
        pids = [o._client.pid for o in owners]
        os.kill(pids[0], signal.SIGKILL)
        until(lambda: owners[0].snapshot()['connection_epoch'] == 2 and owners[0].snapshot()['state'] == 'READY')
        assert owners[0]._client.pid != pids[0]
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
                'properties_ready': self.ready, 'idle': self.ready,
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


def test_hotspot_requires_association_and_distinguishes_stale_ip():
    def runner(args):
        if args[-1] == 'status':
            return 'state=ENABLED\nbss[0]=wlan0\nssid[0]=trigger1\n'
        if args[-1] == MACS[0].lower():
            return MACS[0].lower() + '\nflags=[ASSOC][AUTHORIZED]\n'
        if args[-1] == MACS[1].lower():
            return 'FAIL\n'
        if args[0] == 'ip':
            return '[{"dst":"192.168.50.29","dev":"wlan0","lladdr":"02:00:00:00:00:01","state":["STALE"]}]'
    views = probe_hotspot(MACS[:2], runner=runner)
    assert views[MACS[0]]['ssid'] == 'trigger1'
    assert views[MACS[0]]['ip_address'] is None
    assert views[MACS[0]]['last_known_ip'] == '192.168.50.29'
    assert views[MACS[1]]['ssid'] is None
    assert views[MACS[1]]['local_association'] == 'not_associated'
    assert probe_hotspot(MACS[:1], runner=lambda _: None)[MACS[0]]['local_association'] == 'unknown'
