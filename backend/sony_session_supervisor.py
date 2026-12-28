"""One persistent, supervised diagnostic SDK session per registered Sony.

This component is owned by the per-rig Sony worker service or an explicit
standalone diagnostic tool, never by Flask or the scheduler.
No capture is submitted by the monitor, and no failed capture is replayed.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from ipaddress import IPv4Address
import threading
import time

from backend.lens_discovery import project_sony_lens
from backend.sony_camera_maintenance import project_settings
from backend.sony_camera_registry import SonyRegistryError
from backend.sony_sdk_client import SonyBridgeError, normalize_mac
from backend.camera_timeout_policy import sony_native_fire_timeout_s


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


def project_memory_card(properties):
    """Report only explicit readable SDK media-slot status, never destination."""
    if not isinstance(properties, list) or not properties:
        return "unknown"
    states = [
        p.get("text") if isinstance(p, dict) and p.get("readable") is True
        else None
        for p in properties
    ]
    if "present" in states:
        return "present"
    if "error" in states:
        return "error"
    if all(state == "absent" for state in states):
        return "absent"
    return "unknown"


@dataclass(frozen=True)
class SonyPreparedDiagnostic:
    native_token: int
    connection_epoch: int
    generation: int
    faults: int
    captures: int
    count: int
    shutter: int

    @property
    def watchdog_budget_s(self):
        numerator, denominator = self.shutter >> 16, self.shutter & 0xffff
        total = sum(math.ldexp(numerator / denominator, ev)
                    for ev in range(-(self.count // 2), self.count // 2 + 1))
        return max(30.0, 2 * total + 10 + self.count) + 10.0


class SonySessionSupervisor:
    """Monitor only while the camera is idle; one operation lock per camera.

    Guarded diagnostic preparations are single-use and bound to the exact
    native session. No production timing profile or background SET restoration
    is implied. Start/stop are explicit, not global singletons.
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
        self._prepared = None
        self._next_connect = 0.0
        self._backoff = self.retry_s
        self._next_recovery = 0.0
        self._link_lost_at = None
        self._read_failures = 0
        self._attention = False
        self._epoch = 0
        self._view = {"mac_address": self.mac, "state": "STOPPED", "connection_epoch": 0,
                      "session": None, "properties_ready": False, "idle": False,
                      "power": None, "ip_address": None, "lens": None, "memory_card": "unknown", "error": None, "last_capture_outcome": None,
                      "observed_at_utc": None, "time_sync": None}
        self._observed_mono = None

    def snapshot(self):
        """Fast cached public view. Never runs SDK calls or waits for a capture."""
        with self._view_lock:
            view = deepcopy(self._view)
            view["age_s"] = None if self._observed_mono is None else max(0.0, self._clock() - self._observed_mono)
            view["information_stale"] = (view["state"] != "READY" or self._observed_mono is None
                                         or view["age_s"] > self.poll_s + self.health_timeout_s)
            return view

    def _publish(self, state, *, error=None, clear=False, observed=False, **fields):
        # All publishers own _op_lock (or run before the monitor starts).
        # Invalidate even when a reconnect occurs within one SDK process.
        if self._prepared is not None:
            session = fields.get("session")
            if (state != "READY" or clear or self._epoch != self._prepared.connection_epoch
                    or (session is not None and not self._matches_prepared(self._prepared, session))):
                self._prepared = None
        with self._view_lock:
            if clear:
                self._view.update(session=None, properties_ready=False, idle=False, power=None, ip_address=None, lens=None, camera_settings=None)
            if state != "READY":
                self._view["camera_settings"] = None
                self._view["memory_card"] = "unknown"
            self._view.update(state=state, error=error, connection_epoch=self._epoch, **fields)
            if observed and state == "READY":
                self._observed_mono = self._clock()
                self._view["observed_at_utc"] = datetime.now(timezone.utc).isoformat()

    def _drop(self):
        self._prepared = None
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
        self._publish("READY", observed=True, lens=project_sony_lens(raw.get("lens_properties")), camera_settings=project_settings(raw.get("camera_settings")), memory_card=project_memory_card(raw.get("media_properties")), **fields)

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

    def refresh_info(self):
        """Explicit health query, with no connect or capture side effects."""
        if self._stop.is_set() or not self._op_lock.acquire(blocking=False):
            raise SonyBridgeError("SUPERVISOR_BUSY")
        try:
            if self._client is None:
                raise SonyBridgeError("CAMERA_NOT_READY")
            self._observe()
            view = self.snapshot()
            if view["state"] != "READY" or view["information_stale"]:
                raise SonyBridgeError("CAMERA_NOT_READY")
            return view
        finally:
            self._op_lock.release()

    def _characterization_identity(self):
        view = self.snapshot()
        if (self._client is None or view['state'] != 'READY' or view['information_stale']
                or view['mac_address'] != self.mac):
            raise SonyBridgeError('CAMERA_NOT_READY')
        return {'connection_epoch': view['connection_epoch'],
                **{key: view['session'][key] for key in _SESSION_COUNTS}}

    def _initialize_eclipse_locked(self, focus_mode, *, resume=False):
        """Caller owns the exclusive SDK session. No release is issued here."""
        if focus_mode not in ('manual', 'eaf', 'autofocus', 'operator'):
            raise ValueError('Missing physical focus policy')
        identity = self._characterization_identity()
        if focus_mode == 'operator':
            # Characterization observes the physical mode, never the RIG's
            # focus selection. The native guard verifies it again before any
            # settings write; no automatic mode change or AF command.
            physical = self._client.call('get', 'FocusMode', timeout_s=10)
            if not physical.get('readable') or physical.get('value') not in (1, 2):
                raise SonyBridgeError('INITIALIZATION_FAILED_FocusMode')
            focus_mode = 'autofocus' if physical['value'] == 2 else 'manual'
        lens = self.snapshot().get('lens')
        if lens is None and focus_mode == 'autofocus':
            raise SonyBridgeError('LENS_STATUS_UNAVAILABLE')
        autofocus = focus_mode == 'autofocus'
        if autofocus and not (lens.get('detected') is True and lens.get('autofocus_capable') is True):
            raise SonyBridgeError('AUTOFOCUS_LENS_UNAVAILABLE')
        self._prepared = None
        settings = self._client.call('resume_eclipse' if resume else 'initialize_eclipse', int(autofocus), timeout_s=90)
        if (not isinstance(settings, dict) or settings.get('FocusMode') != (2 if autofocus else 1)
                or (autofocus and (settings.get('AFWithShutter') != 1 or 'PreAF' not in settings))
                or settings.get('ShutterType') != 3 or settings.get('FileType') != 2
                or settings.get('RAW_FileCompressionType') not in (0, 2, 5)
                or ('TimeShiftShooting' in settings and settings['TimeShiftShooting'] != 1)):
            raise SonyBridgeError('INVALID_INITIALIZATION_RESPONSE')
        self._observe()
        if self._characterization_identity() != identity:
            raise SonyBridgeError('STALE_PREPARATION')
        return settings

    def _record_time_sync(self, status, reference, *, timezone_verified=False):
        now = datetime.now(timezone.utc)
        local = now.astimezone(timezone(timedelta(minutes=reference["utc_offset_minutes"])))
        with self._view_lock:
            self._view["time_sync"] = {
                "status": status, "at_utc": now.isoformat(),
                "at_local": local.isoformat(),
                "timezone_verified": timezone_verified,
            }

    def maintenance(self, action, argument):
        """One exclusively owned settings/time command, never a capture."""
        if self._stop.is_set() or not self._op_lock.acquire(timeout=2):
            raise SonyBridgeError('SUPERVISOR_BUSY')
        try:
            if self._client is None or self._stop.is_set():
                raise SonyBridgeError('CAMERA_NOT_READY')
            self._observe()
            identity = self._characterization_identity()
            if self._prepared is not None:
                raise SonyBridgeError('CAMERA_NOT_READY')
            if action == 'apply':
                self._initialize_eclipse_locked(argument)
                return {'status': 'success', 'message': 'Eclipse settings verified',
                        'observation': self.snapshot()}
            if action != 'sync':
                raise ValueError('Invalid Sony maintenance action')
            self._record_time_sync("unverified", argument)
            before = datetime.now(timezone.utc)
            z = self._client.call('sync_camera_zone', argument['area'], int(argument['daylight']), timeout_s=45)
            after = datetime.now(timezone.utc)
            if isinstance(z, dict) and z.get('method') == 'clock_ack':
                self._observe()
                if self._characterization_identity() != identity:
                    raise SonyBridgeError('STALE_PREPARATION')
                self._record_time_sync('acknowledged', argument)
                return {'status': 'partial', 'datetime_synced': False, 'clock_acknowledged': True,
                        'timezone_synced': False, 'gps_synced': False, 'gps_status': 'NOT_IMPLEMENTED',
                        'message': 'Clock write acknowledged; time readback, timezone and GPS not verified',
                        'observation': self.snapshot()}
            try:
                if z['method'] != 'zone':
                    raise ValueError
                local = datetime.strptime(z['date'].split('.')[0], '%Y%m%dT%H%M%S').replace(
                    tzinfo=timezone(timedelta(minutes=argument['utc_offset_minutes'])))
                actual = local.astimezone(timezone.utc)
                if (z['area'] != argument['area'] or z['daylight'] is not argument['daylight']
                        or not before-timedelta(seconds=3) <= actual <= after+timedelta(seconds=3)):
                    raise ValueError
            except (AttributeError, TypeError, KeyError, ValueError):
                raise SonyBridgeError('CAMERA_CLOCK_READBACK_MISMATCH') from None
            self._observe()
            if self._characterization_identity() != identity:
                raise SonyBridgeError('STALE_PREPARATION')
            self._record_time_sync('verified', argument, timezone_verified=True)
            return {'status': 'partial', 'datetime_synced': True, 'timezone_synced': True,
                    'gps_synced': False, 'gps_status': 'NOT_IMPLEMENTED',
                    'datetime_applied': z['date'], 'camera_datetime_local': local.isoformat(),
                    'timezone_name': argument['timezone_name'],
                    'utc_offset_minutes': argument['utc_offset_minutes'],
                    'message': f'Camera local time verified: {local:%Y-%m-%d %H:%M:%S} ({argument["timezone_name"]}); GPS metadata not written',
                    'observation': self.snapshot()}
        except SonyBridgeError as exc:
            if exc.code in _TRANSPORT:
                self._lost_transport(exc.code)
            raise
        finally:
            self._op_lock.release()

    def characterization_plan(self, focus_mode=None, *, resume=False):
        from backend.sony_wifi_profile import advertised_characterization_plan
        if self._stop.is_set() or not self._op_lock.acquire(timeout=2):
            raise SonyBridgeError('SUPERVISOR_BUSY')
        try:
            if self._client is None or self._stop.is_set():
                raise SonyBridgeError('CAMERA_NOT_READY')
            self._observe()
            identity = self._characterization_identity()
            settings = self._initialize_eclipse_locked(focus_mode, resume=resume) if focus_mode is not None else None
            plan = advertised_characterization_plan(self._client.call('properties', timeout_s=10))
            self._observe()
            if self._characterization_identity() != identity:
                raise SonyBridgeError('STALE_PREPARATION')
            return {**plan, 'identity': identity, **({'initialization_settings': settings} if settings is not None else {})}
        except SonyBridgeError as exc:
            if exc.code in _TRANSPORT:
                self._lost_transport(exc.code)
            raise
        finally:
            self._op_lock.release()

    def characterization_sample(self, cell, identity):
        from backend.sony_wifi_profile import measure_cell, cell_frames
        if self._stop.is_set() or not self._op_lock.acquire(timeout=2):
            raise SonyBridgeError('SUPERVISOR_BUSY')
        try:
            if self._client is None or self._stop.is_set():
                raise SonyBridgeError('CAMERA_NOT_READY')
            self._observe()
            if self._characterization_identity() != identity:
                raise SonyBridgeError('STALE_PREPARATION')
            self._prepared = None
            self._publish('CAPTURING', last_capture_outcome='IN_PROGRESS')
            try:
                sample = measure_cell(self._client, *cell, expected_session=identity)
            except Exception as exc:
                self._publish('VERIFYING', last_capture_outcome='UNCERTAIN', error='CHARACTERIZATION_SAMPLE_FAILED')
                if isinstance(exc, SonyBridgeError) and exc.code in _TRANSPORT:
                    self._lost_transport(exc.code)
                raise
            self._publish('VERIFYING', last_capture_outcome='EVENTS_OK')
            self._observe()
            next_identity = {**identity, 'captures': identity['captures'] + cell_frames(cell)}
            if self._characterization_identity() != next_identity:
                raise SonyBridgeError('STALE_PREPARATION')
            return {'sample': sample, 'identity': next_identity}
        finally:
            self._op_lock.release()

    def execute_qualified_group(self, group, identity, *, target_monotonic=None,
                                deadline_monotonic=None, timing_tolerance_ms=None, allow_verified_skip=False,
                                asap=False, bounded_asap=False):
        """One scheduler SET/PHOTO group, with hardware admission deadline.

        This path is used by the explicitly authorized phase-qualification
        executor. It uses the unchanged native pending marker and release
        guard. Never retry a failed or uncertain release.
        """
        from backend.sony_wifi_profile import _confirmed_result
        if bounded_asap:
            if (not asap or target_monotonic is not None or timing_tolerance_ms is not None
                    or isinstance(deadline_monotonic, bool)
                    or not isinstance(deadline_monotonic, (int, float))
                    or not math.isfinite(deadline_monotonic)):
                raise SonyBridgeError("INVALID_EMERGENCY_INTENT")
        elif asap and any(value is not None for value in (target_monotonic, deadline_monotonic, timing_tolerance_ms)):
            raise SonyBridgeError("INVALID_EMERGENCY_INTENT")
        now = time.monotonic
        set_s, photo_s = group.set_ms/1000, group.photo_ms/1000
        def fits(set_remaining=0):
            if deadline_monotonic is None:
                return True
            return max(now()+set_remaining, target_monotonic or 0) + photo_s < deadline_monotonic

        if not fits(set_s):
            return None
        wait = 2.0 if deadline_monotonic is None else min(2.0, max(0., deadline_monotonic-now()))
        if self._stop.is_set() or not self._op_lock.acquire(timeout=wait):
            raise SonyBridgeError('SUPERVISOR_BUSY')
        native_token = None
        attempted = False
        try:
            if self._client is None or self._stop.is_set():
                raise SonyBridgeError('CAMERA_NOT_READY')
            self._observe()
            if self._characterization_identity() != identity:
                raise SonyBridgeError('STALE_PREPARATION')
            self._prepared = None
            if not fits(set_s):
                return None
            t0 = now()
            args = (group.shutter, group.iso, group.aperture)
            if group.count > 1:
                args += (group.count,)
            raw = self._client.call('prepare_production', *args, timeout_s=30)
            t1 = now()
            if (not isinstance(raw, dict) or type(raw.get('token')) is not int or raw['token'] <= 0
                    or any(type(raw.get(k)) is not int or raw[k] != identity[k] for k in _SESSION_COUNTS)):
                raise SonyBridgeError('STALE_PREPARATION')
            native_token = raw['token']
            def skip_before_release(code):
                nonlocal native_token
                if not allow_verified_skip:
                    raise SonyBridgeError(code)
                # No release request has been sent. A skip is recoverable
                # only after explicit token discard and fresh verification
                # of the same idle, unblocked physical session/capture count.
                token, native_token = native_token, None
                if self._client.call('discard_production', token, timeout_s=5) is not None:
                    raise SonyBridgeError('INVALID_DISCARD_RESPONSE')
                self._observe()
                if self._characterization_identity() != identity:
                    raise SonyBridgeError('STALE_PREPARATION')
                self._publish('READY', last_capture_outcome='NOT_ADMITTED')
                return {'not_admitted': code, 'prepare_ms': (t1-t0)*1000}

            if not asap and (t1-t0)*1000 > group.set_ms:
                return skip_before_release('SONY_WIFI_TIMING_BUDGET_EXCEEDED')
            # No PHOTO before the requested target. The SDK performs its own
            # generation/readback/deadline/marker verification before release.
            while target_monotonic is not None and now() < target_monotonic:
                if not fits():
                    return None
                if self._stop.wait(min(0.05, max(0., target_monotonic-now()))):
                    raise SonyBridgeError('CAMERA_NOT_READY')
            if not fits():
                return None
            latest = now()+5 if deadline_monotonic is None else deadline_monotonic-photo_s
            if timing_tolerance_ms is not None:
                if target_monotonic is None:
                    raise SonyBridgeError('MISSING_TIMING_TARGET')
                latest = min(latest, target_monotonic+timing_tolerance_ms/1000)
                if now() >= latest:
                    return skip_before_release('SONY_WIFI_TIMING_TARGET_MISSED')
            if now() >= latest:
                return None
            self._publish('CAPTURING', last_capture_outcome='IN_PROGRESS')
            attempted = True
            t2 = now()
            operation = 'fire_production_timed' if timing_tolerance_ms is not None else 'fire_production'
            result = self._client.call(operation, native_token, 30, int(latest*1e9),
                timeout_s=sony_native_fire_timeout_s(group.views_s, group.count))
            t3 = now()
            _confirmed_result(result, group.count)
            release_error_ms = None
            if timing_tolerance_ms is not None:
                release_ns = result.get('release_monotonic_ns')
                if type(release_ns) is not int or release_ns <= 0:
                    raise SonyBridgeError('SONY_WIFI_RELEASE_TIMESTAMP_MISSING')
                release_error_ms = (release_ns-int(target_monotonic*1e9))/1e6
                if not 0 <= release_error_ms <= timing_tolerance_ms:
                    raise SonyBridgeError('SONY_WIFI_TIMING_TARGET_MISSED')
            self._publish('VERIFYING', last_capture_outcome='EVENTS_OK')
            self._observe()
            next_identity = {**identity, 'captures': identity['captures']+group.count}
            if self._characterization_identity() != next_identity:
                raise SonyBridgeError('STALE_PREPARATION')
            return {'identity': next_identity, 'prepare_ms': (t1-t0)*1000,
                    'photo_ms': (t3-t2)*1000, 'over_budget': (t3-t2)*1000 > group.photo_ms,
                    'result': result, 'release_error_ms': release_error_ms}
        except SonyBridgeError as exc:
            self._publish('VERIFYING', error=exc.code,
                          last_capture_outcome='UNCERTAIN' if attempted else 'NOT_ADMITTED')
            if exc.code in _TRANSPORT:
                self._lost_transport(exc.code)
            raise
        finally:
            try:
                # A non-admitted SET token must not survive the operation.
                if native_token is not None and not attempted and self._client is not None:
                    self._client.call('discard_production', native_token, timeout_s=5)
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
            self._prepared = None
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

    @staticmethod
    def _matches_prepared(prepared, session):
        return (session is not None and session.get("connected") is True
                and session.get("blocked") is False
                and session.get("network_degraded") is False
                and session.get("pending_capture") is False
                and session.get("reconciliation_required") is False
                and all(session.get(key) == getattr(prepared, key) for key in _SESSION_COUNTS))

    def prepare_diagnostic(self, count, shutter, *, acquire_timeout_s=2.0):
        """Set verified RAW/card/MF/ISO100/drive/shutter without releasing."""
        if type(count) is not int or count not in (1, 3, 5, 9):
            raise ValueError("Unsupported Sony capture count")
        if type(shutter) is not int or not 0 < shutter <= 0xffffffff or not shutter >> 16 or not shutter & 0xffff:
            raise ValueError("Invalid Sony shutter encoding")
        if self._stop.is_set() or not self._op_lock.acquire(timeout=_duration(acquire_timeout_s, minimum=0.0)):
            raise SonyBridgeError("SUPERVISOR_BUSY")
        try:
            self._prepared = None
            view = self.snapshot()
            if self._stop.is_set() or self._client is None or view["state"] != "READY":
                raise SonyBridgeError("CAMERA_NOT_READY")
            try:
                raw = self._client.call("prepare_diagnostic", count, shutter, timeout_s=25.0)
                if (not isinstance(raw, dict)
                        or any(type(raw.get(key)) is not int or raw[key] < 0 for key in ("token", *_SESSION_COUNTS))
                        or raw["token"] == 0):
                    raise SonyBridgeError("INVALID_PREPARATION_RESPONSE")
                prepared = SonyPreparedDiagnostic(raw["token"], self._epoch,
                    raw["generation"], raw["faults"], raw["captures"], count, shutter)
                if not self._matches_prepared(prepared, view["session"]):
                    raise SonyBridgeError("STALE_PREPARATION")
                self._prepared = prepared
                return prepared
            except SonyBridgeError as exc:
                self._publish("VERIFYING", error=exc.code)
                if exc.code in _TRANSPORT or exc.code == "INVALID_PREPARATION_RESPONSE":
                    self._lost_transport(exc.code)
                raise
        finally:
            self._op_lock.release()

    def fire_diagnostic(self, prepared, *, deadline_ns, acquire_timeout_s=2.0):
        """Consume exactly one preparation; native checks again before release."""
        if type(deadline_ns) is not int or not 0 < deadline_ns < 2**64:
            raise ValueError("Invalid monotonic start deadline")
        remaining = max(0.0, (deadline_ns - time.monotonic_ns()) / 1e9)
        acquire = min(_duration(acquire_timeout_s, minimum=0.0), remaining)
        if self._stop.is_set() or not self._op_lock.acquire(timeout=acquire):
            raise SonyBridgeError("EXPIRED" if time.monotonic_ns() >= deadline_ns else "SUPERVISOR_BUSY")
        try:
            if prepared is None or self._prepared is not prepared:
                raise SonyBridgeError("STALE_PREPARATION")
            self._prepared = None  # consume before every admission attempt
            if time.monotonic_ns() >= deadline_ns:
                raise SonyBridgeError("EXPIRED")
            view = self.snapshot()
            if (self._stop.is_set() or self._client is None or view["state"] != "READY"
                    or prepared.connection_epoch != self._epoch
                    or not self._matches_prepared(prepared, view["session"])):
                raise SonyBridgeError("STALE_PREPARATION")
            self._publish("CAPTURING", last_capture_outcome="IN_PROGRESS")
            try:
                result = self._client.call("fire_diagnostic", prepared.native_token, 30, deadline_ns,
                                           timeout_s=prepared.watchdog_budget_s)
                if (not isinstance(result, dict) or type(result.get("ok")) is not bool
                        or type(result.get("release_attempted")) is not bool
                        or type(result.get("expected")) is not int or result["expected"] != prepared.count
                        or type(result.get("received")) is not int or result["received"] < 0
                        or (result["ok"] and (not result["release_attempted"] or result["received"] != prepared.count))):
                    raise SonyBridgeError("INVALID_CAPTURE_RESPONSE")
            except SonyBridgeError as exc:
                outcome = "NOT_ADMITTED" if exc.code in {"STALE_PREPARATION", "EXPIRED", "CAMERA_NOT_READY", "INVALID_REQUEST"} else "UNCERTAIN"
                self._publish("VERIFYING", error=exc.code, last_capture_outcome=outcome)
                if exc.code in _TRANSPORT or exc.code == "INVALID_CAPTURE_RESPONSE":
                    self._lost_transport(exc.code)
                raise
            outcome = "EVENTS_OK" if result["ok"] else ("UNCERTAIN" if result["release_attempted"] else "NOT_ADMITTED")
            self._publish("VERIFYING", last_capture_outcome=outcome)
            return result
        finally:
            self._op_lock.release()

    def discard_diagnostic(self, prepared):
        # Dropping the Python token is sufficient: only this owner can submit
        # the native token, and the next preparation supersedes it in C++.
        with self._op_lock:
            if prepared is None or self._prepared is not prepared:
                return False
            self._prepared = None
            return True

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
