"""One persistent, supervised diagnostic SDK session per registered Sony.

This component is intended to be owned by a future per-rig CameraService, not
by Flask or the scheduler. The standalone watch tool is its current owner.
No capture is submitted by the monitor, and no failed capture is replayed.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import math
from ipaddress import IPv4Address
import threading
import time

from backend.sony_camera_registry import SonyRegistryError
from backend.sony_sdk_client import SonyBridgeError, normalize_mac


# A connect failure can mean rejected credentials. Until the native SDK maps
# authentication errors separately, never blindly retry an ambiguous login.
_RETRY_CONNECT = frozenset({"DEVICE_NOT_FOUND", "DEVICE_BUSY", "REGISTRATION_BUSY", "CAMERA_NOT_READY"})
_TRANSPORT = frozenset({"BRIDGE_CLOSED", "BRIDGE_OUTCOME_UNKNOWN"})
_SESSION_BOOLS = ("connected", "blocked", "network_degraded", "pending_capture", "reconciliation_required")
_SESSION_COUNTS = ("generation", "faults", "captures")


def _duration(value, *, minimum=0.01):
    value = float(value)
    if not math.isfinite(value) or value < minimum:
        raise ValueError("Invalid Sony supervisor duration")
    return value


def _health_projection(raw):
    """Strictly project the native response; do not expose arbitrary fields."""
    try:
        s = raw["session"]
        if any(type(s[k]) is not bool for k in _SESSION_BOOLS):
            raise ValueError
        if any(type(s[k]) is not int or s[k] < 0 for k in _SESSION_COUNTS):
            raise ValueError
        if type(raw["properties_ready"]) is not bool or type(raw["idle"]) is not bool:
            raise ValueError
        p = raw["power"]
        percent = p["battery_percent"]
        if percent is not None and (type(percent) is not int or not 0 <= percent <= 100):
            raise ValueError
        if p["external_power"] not in ("usb", "battery", "unknown") or p["charging"] is not None:
            raise ValueError
        ip = raw.get("ip_address")
        try:
            ip = str(IPv4Address(ip)) if isinstance(ip, str) else None
        except ValueError:
            ip = None
        if ip == "0.0.0.0" or not s["connected"] or s["network_degraded"]:
            ip = None
        return ({k: s[k] for k in _SESSION_BOOLS + _SESSION_COUNTS}, raw["properties_ready"], raw["idle"],
                {"battery_percent": percent, "external_power": p["external_power"], "charging": None}, ip)
    except (KeyError, TypeError, ValueError):
        raise SonyBridgeError("INVALID_HEALTH_RESPONSE") from None


class SonySessionSupervisor:
    """Monitor only while the camera is idle; one operation lock per camera.

    This is still a diagnostic owner: no prepared tokens, deadline scheduling or
    background settings restoration. An existing worker must own the eventual
    production instance. Start/stop are explicit, not global singletons.
    """

    def __init__(self, registry, mac_address, *, poll_s=2.0, retry_s=3.0,
                 max_retry_s=30.0, reconnect_grace_s=60.0, recovery_retry_s=5.0,
                 health_timeout_s=8.0, monotonic=time.monotonic):
        self.registry = registry
        self.mac = normalize_mac(mac_address)
        self.poll_s = _duration(poll_s)
        self.retry_s = _duration(retry_s)
        self.max_retry_s = _duration(max_retry_s, minimum=self.retry_s)
        self.reconnect_grace_s = _duration(reconnect_grace_s)
        self.recovery_retry_s = _duration(recovery_retry_s)
        self.health_timeout_s = _duration(health_timeout_s)
        self._clock = monotonic
        self._op_lock = threading.Lock()
        self._view_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._client = None
        self._next_connect = 0.0
        self._backoff = self.retry_s
        self._next_recovery = 0.0
        self._link_lost_at = None
        self._read_failures = 0
        self._attention = False
        self._epoch = 0
        self._view = {"mac_address": self.mac, "state": "STOPPED", "connection_epoch": 0,
                      "session": None, "properties_ready": False, "idle": False,
                      "power": None, "ip_address": None, "error": None, "last_capture_outcome": None,
                      "observed_at_utc": None}
        self._observed_mono = None

    def snapshot(self):
        """Fast cached public view. Never runs SDK calls or waits for a capture."""
        with self._view_lock:
            view = deepcopy(self._view)
            view["age_s"] = None if self._observed_mono is None else max(0.0, self._clock() - self._observed_mono)
            return view

    def _publish(self, state, *, error=None, clear=False, observed=False, **fields):
        with self._view_lock:
            if clear:
                self._view.update(session=None, properties_ready=False, idle=False, power=None, ip_address=None)
                self._observed_mono = None
                self._view["observed_at_utc"] = None
            self._view.update(state=state, error=error, connection_epoch=self._epoch, **fields)
            if observed:
                self._observed_mono = self._clock()
                self._view["observed_at_utc"] = datetime.now(timezone.utc).isoformat()

    def _drop(self):
        client, self._client = self._client, None
        if client is not None:
            client.close()
        self._link_lost_at = None
        self._read_failures = 0
        self._next_recovery = 0.0

    def _retry(self, code):
        self._next_connect = self._clock() + self._backoff
        self._backoff = min(self.max_retry_s, self._backoff * 2)
        self._publish("OFFLINE", error=code, clear=True)

    def _connect(self):
        if self._attention or self._clock() < self._next_connect:
            return
        self._publish("CONNECTING", clear=True)
        try:
            profile = self.registry.get(self.mac)
            if profile is None:
                raise SonyRegistryError("NOT_REGISTERED")
            if profile.get("auto_connect") is not True:
                self._attention = True
                self._publish("DISABLED", clear=True)
                return
            self._client = self.registry.open_registered(self.mac)
        except (SonyBridgeError, SonyRegistryError) as exc:
            if exc.code in _RETRY_CONNECT:
                self._retry(exc.code)
            else:
                self._attention = True
                self._publish("ATTENTION", error=exc.code, clear=True)
            return
        self._epoch += 1
        self._backoff = self.retry_s
        self._next_connect = 0.0
        self._publish("VERIFYING", clear=True)

    def _lost_transport(self, code):
        self._drop()
        self._retry(code)

    def _observe(self):
        try:
            raw = self._client.call("health", timeout_s=self.health_timeout_s)
            session, ready, idle, power, ip = _health_projection(raw)
        except SonyBridgeError as exc:
            if exc.code in _TRANSPORT or exc.code == "INVALID_HEALTH_RESPONSE":
                self._lost_transport(exc.code)
            else:
                self._read_failures += 1
                if self._read_failures >= 3:
                    self._lost_transport(exc.code)
                else:
                    self._publish("VERIFYING", error=exc.code, clear=True)
            return
        self._read_failures = 0
        fields = dict(session=session, properties_ready=ready, idle=idle, power=power, ip_address=ip)
        if not session["connected"] or session["network_degraded"]:
            now = self._clock()
            if self._link_lost_at is None:
                self._link_lost_at = now
            # Give the native reconnect facility a chance first. Once the
            # grace expires, a new process will still respect durable markers.
            if now - self._link_lost_at >= self.reconnect_grace_s:
                self._lost_transport("SDK_RECONNECT_TIMEOUT")
            else:
                self._publish("RECOVERING", error="NETWORK_UNAVAILABLE", observed=True, **fields)
            return
        self._link_lost_at = None
        if session["reconciliation_required"]:
            self._publish("BLOCKED", error="CAPTURE_RECONCILIATION_REQUIRED", observed=True, **fields)
            return
        if session["blocked"] or session["pending_capture"]:
            self._publish("RECOVERING", error="SESSION_BLOCKED", observed=True, **fields)
            if ready and self._clock() >= self._next_recovery and not self._stop.is_set():
                self._next_recovery = self._clock() + self.recovery_retry_s
                try:
                    self._client.call("recover_auto", timeout_s=10.0)
                except SonyBridgeError as exc:
                    if exc.code in _TRANSPORT:
                        self._lost_transport(exc.code)
                # A successful recovery still needs a fresh health observation.
            return
        if not ready or not idle:
            self._publish("VERIFYING", error="CAMERA_NOT_READY", observed=True, **fields)
            return
        self._publish("READY", observed=True, **fields)

    def tick(self):
        """One idle poll; returns False if another operation owns this camera."""
        if self._stop.is_set() or not self._op_lock.acquire(blocking=False):
            return False
        try:
            if self._stop.is_set():
                return False
            if self._client is None:
                self._connect()
            if self._client is not None and not self._stop.is_set():
                self._observe()
            return True
        except (OSError, ValueError):
            # Fixed message: registry/storage exceptions can include paths.
            self._drop()
            self._attention = True
            self._publish("ATTENTION", error="SUPERVISOR_IO_FAILED", clear=True)
            return True
        finally:
            self._op_lock.release()

    def capture(self, count, *, timeout_s=3650, acquire_timeout_s=0.0):
        """Explicit diagnostic capture only; never enqueued or repeated."""
        if type(count) is not int or count not in (1, 3, 5, 9):
            raise ValueError("Unsupported Sony capture count")
        timeout_s = _duration(timeout_s)
        acquire_timeout_s = _duration(acquire_timeout_s, minimum=0.0)
        if self._stop.is_set() or not self._op_lock.acquire(timeout=acquire_timeout_s):
            raise SonyBridgeError("SUPERVISOR_BUSY")
        try:
            if self._stop.is_set() or self._client is None or self.snapshot()["state"] != "READY":
                raise SonyBridgeError("CAMERA_NOT_READY")
            self._publish("CAPTURING", last_capture_outcome="IN_PROGRESS")
            try:
                result = self._client.capture(count, timeout_s=timeout_s)
            except SonyBridgeError as exc:
                self._publish("VERIFYING", error=exc.code, last_capture_outcome="UNCERTAIN")
                if exc.code in _TRANSPORT:
                    self._lost_transport(exc.code)
                raise
            self._publish("VERIFYING", last_capture_outcome="EVENTS_OK" if result.get("ok") is True else "UNCERTAIN")
            return result
        finally:
            self._op_lock.release()

    def start(self):
        """Start once; restart requires a new owner (e.g. after credential fix)."""
        with self._lifecycle_lock:
            if self._thread is not None or self._stop.is_set():
                raise RuntimeError("Sony supervisor cannot be restarted")
            self._thread = threading.Thread(target=self._run, name="sony-" + self.mac, daemon=True)
            self._thread.start()
        return self

    def _run(self):
        try:
            while not self._stop.is_set():
                self.tick()
                self._stop.wait(self.poll_s)
        finally:
            with self._op_lock:
                self._drop()
                self._publish("STOPPED", clear=True)

    def stop(self, timeout_s=10.0):
        """Stop accepting operations. False means owner still running; do not replace it."""
        timeout_s = _duration(timeout_s, minimum=0.0)
        with self._lifecycle_lock:
            self._stop.set()
            thread = self._thread
        if thread is not None:
            thread.join(timeout_s)
            return not thread.is_alive()
        if not self._op_lock.acquire(timeout=timeout_s):
            return False
        try:
            self._drop()
            self._publish("STOPPED", clear=True)
            return True
        finally:
            self._op_lock.release()

    def __enter__(self):
        return self.start()

    def __exit__(self, *_):
        self.stop()
