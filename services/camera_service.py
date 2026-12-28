#!/usr/bin/env python3
"""Camera service used by the trigger process.

The trigger expresses capture intent only. Brand/model specific PTP details live
in plugins.camera.*.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, List, Optional

from backend.device_inventory import _usb_identity
from plugins.camera import load_plugin, get_camera_model
from plugins.camera.base import CaptureResult


@dataclass
class CaptureIntent:
    """Brand-agnostic description of a requested capture sequence."""

    shutter_min: Optional[str]
    shutter_max: Optional[str]
    step_ev: Optional[float]
    speeds: Optional[List[str]]
    phase: str
    target_time: datetime
    deadline: Optional[datetime]
    overflow_policy: Optional[str]
    origin: Optional[str] = None
    request_id: Optional[str] = None
    exposure_plan: Optional[List[dict[str, Any]]] = None


@dataclass
class PreparedCapture:
    """Opaque prepared capture and its brand-independent estimates."""

    token: Any
    estimated_total_s: Optional[float]
    exposures_s: Optional[List[float]]
    planned_count: Optional[int]
    plugin_name: str
    materialized: Optional[list] = None
    # Seconds reserved before target_time for camera SET preparation.
    prepare_lead_s: float = 0.0
    # Desired UTC instant at which the physical PHOTO command is admitted.
    target_time: Optional[datetime] = None
    # Maximum response wait for an atomic sequence, distinct from the
    # characterized expected duration and physical admission deadline.
    watchdog_timeout_s: Optional[float] = None
    # Internal, derived from the exact production plan; never from an IPC flag.
    totality_recovery: bool = False
    long_first: bool = False


def _parse_speed(value):
    s = str(value).strip()
    if "/" in s:
        a, b = s.split("/", 1)
        return float(a) / float(b)
    return float(s)


def _normalized_speed_plan(speeds, tolerance_il=0.12):
    """Return (fastest, slowest, step_il, regular).

    Duplicate values are removed and ordering is normalized from fastest to
    slowest. If the supplied list is not approximately regular in EV, callers
    should execute singles to preserve the exact requested values.
    """
    if not speeds:
        raise ValueError("shutter speed list is empty")
    unique = {}
    for value in speeds:
        unique[str(value)] = _parse_speed(value)
    ordered = sorted(unique.items(), key=lambda kv: kv[1])
    if len(ordered) == 1:
        return ordered[0][0], ordered[0][0], 1.0, True
    evs = [math.log2(sec) for _, sec in ordered]
    diffs = [evs[i + 1] - evs[i] for i in range(len(evs) - 1)]
    step = median(diffs)
    regular = all(abs(d - step) <= tolerance_il for d in diffs)
    return ordered[0][0], ordered[-1][0], float(step), regular


class CameraService:
    def __init__(
        self,
        log_fn=print,
        camera_factory=None,
        plugin_loader=load_plugin,
        clock=None,
        camera_identity=None,
    ):
        self.log = log_fn
        self.camera_factory = camera_factory
        self.plugin_loader = plugin_loader
        self.clock = clock
        self.camera_identity = (
            dict(camera_identity)
            if isinstance(camera_identity, dict)
            else None
        )
        self.camera = None
        self.plugin = None
        self.model = ""
        self._time_sync = None
        self._last_phase_settings = {}
        self._last_init_settings = None

    @staticmethod
    def _config_value(config, *names):
        for name in names:
            try:
                value = config.get_child_by_name(name).get_value()
            except Exception:
                continue
            text = str(value or "").strip()
            if text:
                return text
        return None

    def _open_camera_by_serial(self, gp, serial):
        """Open exactly the physical camera matching the configured identity.

        USB/sysfs serial is authoritative whenever available.

        Critical multi-camera rule:
        never initialize a camera carrying a *different* known USB serial merely
        to probe its legacy PTP/protocol serial. Doing so can steal/libusb-claim
        another RIG's body while both workers start concurrently.

        Legacy protocol-serial probing remains available:
        - for devices whose USB serial cannot be determined;
        - for a single-camera setup, where probing cannot interfere with another
          configured camera.
        """
        expected = str(serial).strip()
        if not expected:
            raise RuntimeError("camera serial is empty")

        try:
            detected = list(gp.Camera.autodetect())
        except Exception as exc:
            raise RuntimeError(
                f"unable to enumerate cameras for serial {expected}"
            ) from exc

        port_list = gp.PortInfoList()
        port_list.load()

        candidates = []

        # First pass is USB/sysfs-only. It must not camera.init() any body.
        for _model, port in detected:
            usb_serial = str(
                (_usb_identity(port).get("serial") or "")
            ).strip()

            candidates.append((port, usb_serial))

            if usb_serial != expected:
                continue

            camera = gp.Camera()
            try:
                camera.set_port_info(
                    port_list[port_list.lookup_path(port)]
                )
                camera.init()
                return camera
            except Exception:
                try:
                    camera.exit()
                except Exception:
                    pass
                raise

        # Compatibility fallback for configurations created before the USB
        # serial became canonical.
        #
        # In a multi-camera setup, NEVER open a camera which advertises a known
        # different USB serial. It belongs to another physical identity and
        # probing it here can race that RIG's worker.
        single_camera = len(candidates) == 1

        for port, usb_serial in candidates:
            if usb_serial and not single_camera:
                continue

            camera = gp.Camera()
            keep = False
            try:
                camera.set_port_info(
                    port_list[port_list.lookup_path(port)]
                )
                camera.init()

                config = camera.get_config()
                protocol_serial = self._config_value(
                    config,
                    "serialnumber",
                    "serial",
                    "serial_number",
                )

                if protocol_serial == expected:
                    keep = True
                    return camera
            except Exception:
                pass
            finally:
                if not keep:
                    try:
                        camera.exit()
                    except Exception:
                        pass

        raise RuntimeError(
            f"configured camera serial {expected} was not found"
        )

    @property
    def connected(self):
        return self.camera is not None and self.plugin is not None

    def connect(self):
        from backend.sony_worker_binding import has_reserved_sony_identity, is_sony_sdk
        if is_sony_sdk(self.camera_identity) or has_reserved_sony_identity(self.camera_identity):
            raise RuntimeError("Sony SDK camera must use its dedicated worker service")
        if self.connected:
            return self.plugin

        # A previous failed connection attempt may have left a transport
        # object without a usable plugin.  Never call init() again on that
        # stale handle; release it and build a fresh connection instead.
        if self.camera is not None:
            self.invalidate_connection()

        already_initialized = False
        try:
            if self.camera_factory is None:
                from backend.gphoto_runtime import import_gphoto2
                gp = import_gphoto2()

                serial = (
                    self.camera_identity.get("serial")
                    if isinstance(self.camera_identity, dict)
                    else None
                )
                if serial:
                    self.camera = self._open_camera_by_serial(gp, serial)
                    already_initialized = True
                else:
                    # Backward-compatible standalone/unbound service.
                    self.camera = gp.Camera()
            else:
                self.camera = self.camera_factory()

            if not already_initialized:
                self.camera.init()

            self.model = get_camera_model(self.camera)
            self.plugin = self.plugin_loader(self.camera, self.log)
            if self.plugin is None:
                raise RuntimeError(
                    f"No compatible camera plugin for '{self.model}'"
                )
        except Exception:
            self.invalidate_connection()
            raise

        self.log(f"Camera: {self.model} — plugin {self.plugin.name}")
        return self.plugin

    def reconnect(self):
        """Re-acquire the physical camera from a fresh transport handle."""
        self.invalidate_connection()
        return self.connect()

    def wake_state(self):
        """Prove connectivity and refresh the in-process camera state cache.

        This operation is read-only. Profile backends perform one authoritative
        full configuration read and remember the values used by Trigger/actions.
        """
        if not self.connected:
            self.connect()

        method = getattr(self.plugin, "wake_state", None)
        if callable(method):
            state = method()
            return dict(state) if isinstance(state, dict) else {}

        # Compatibility path for legacy non-profile plugins.
        state = {}
        for key, parameter in (
            ("iso", "iso"),
            ("aperture", "f-number"),
            ("shutter", "shutterspeed"),
            ("capture_mode", "capturemode"),
        ):
            try:
                state[key] = self.get_parameter(parameter)
            except Exception:
                continue
        return state

    def recover_runtime_connection(self):
        """Reconnect and restore the last successful Trigger initialization.

        A failed PHOTO may poison the libgphoto2/PTP handle without killing the
        camera worker process. Reconnecting alone is insufficient for profile
        backends because direct ``single_config`` writers are primed during
        initialization. Restore only configuration state; never replay a PHOTO.
        """
        if self.connected:
            return self.plugin

        self.connect()
        settings = (
            dict(self._last_init_settings)
            if isinstance(self._last_init_settings, dict)
            else None
        )
        if settings is not None:
            self.init_settings(**settings)
        return self.plugin

    def invalidate_connection(self):
        """Forget a stale camera transport after an I/O/device failure.

        Deliberately preserve _last_phase_settings: normal camera bodies keep
        their photographic settings across a battery swap.  The Trigger keeps
        its absolute timeline and reconciles only a SET whose result was
        ambiguous; it never replays past PHOTO commands.
        """
        camera = self.camera
        self.camera = None
        self.plugin = None
        self.model = ""

        if camera is not None:
            try:
                camera.exit()
            except Exception:
                pass

    def release(self):
        if self.camera is not None:
            try:
                self.camera.exit()
            except Exception:
                pass

    def clear_runtime_recovery_state(self):
        """Forget Trigger recovery state without touching the USB connection.

        A CameraService process is intentionally persistent across Trigger runs.
        Initialization snapshots are run-scoped: carrying them into a later run
        could resurrect stale ISO/aperture/direct-writer state after a USB
        reconnect.  Clearing the snapshots at IPC-session revocation preserves
        the warm camera connection while making the next run initialize from an
        explicitly unknown state.
        """
        self._last_phase_settings.clear()
        self._last_init_settings = None
        clear_plugin_state = getattr(
            self.plugin,
            "clear_runtime_state",
            None,
        )
        if callable(clear_plugin_state):
            clear_plugin_state()

    def close(self):
        self.release()
        self.camera = None
        self.plugin = None
        self.clear_runtime_recovery_state()

    def init_settings(self, aperture=None, iso=None, image_format="RAW",
                      white_balance="Daylight"):
        if not self.plugin:
            raise RuntimeError("camera is not connected")
        # Service-level phase state is run-scoped, but the profile plugin may
        # already own a fresh authoritative hardware-preflight snapshot. Keep
        # that plugin cache intact so TSTART does not repeat a full USB GET.
        self._last_phase_settings.clear()
        result = self.plugin.init_settings(
            aperture=aperture,
            iso=iso,
            image_format=image_format,
            white_balance=white_balance,
        )
        if aperture is not None:
            self._last_phase_settings["aperture"] = aperture
        if iso is not None:
            self._last_phase_settings["iso"] = iso
        self._last_init_settings = {
            "aperture": aperture,
            "iso": iso,
            "image_format": image_format,
            "white_balance": white_balance,
        }
        return result

    def set_exposure_settings(self, aperture=None, iso=None):
        if not self.plugin:
            raise RuntimeError("camera is not connected")
        return self.plugin.set_exposure_settings(aperture=aperture, iso=iso)

    def apply_phase_settings(self, aperture=None, iso=None):
        if not self.plugin:
            raise RuntimeError("camera is not connected")
        settings = {}
        if (aperture is not None
                and self._last_phase_settings.get("aperture") != aperture):
            settings["aperture"] = aperture
        if iso is not None and self._last_phase_settings.get("iso") != iso:
            settings["iso"] = iso
        if not settings:
            return None
        result = self.plugin.set_exposure_settings(**settings)
        self._last_phase_settings.update(settings)
        if isinstance(self._last_init_settings, dict):
            self._last_init_settings.update(settings)
        return result

    def prepare_capture(self, intent, *, prefer_long=False):
        if not self.plugin:
            raise RuntimeError("camera is not connected")

        # Materialized plans already specify the exact physical exposures.
        # Only the order of whole characterized groups may change, and only
        # on a NEW totality capture following a fault.
        if intent.exposure_plan is not None:
            return self._finish_prepared_capture(intent, prefer_long)

        if intent.speeds:
            speeds = [str(speed) for speed in intent.speeds]
            fastest, slowest, step_ev, regular = _normalized_speed_plan(speeds)
            if regular:
                intent = replace(
                    intent,
                    shutter_min=slowest,
                    shutter_max=fastest,
                    step_ev=step_ev,
                    speeds=None,
                )
            else:
                intent = replace(intent, speeds=speeds)
        else:
            bounds = [
                str(speed)
                for speed in (intent.shutter_min, intent.shutter_max)
                if speed is not None
            ]
            if not bounds:
                raise ValueError("capture intent contains no shutter speeds")
            fastest, slowest, _, _ = _normalized_speed_plan(bounds)
            intent = replace(
                intent,
                shutter_min=slowest,
                shutter_max=fastest,
                step_ev=(
                    float(intent.step_ev)
                    if intent.step_ev is not None
                    else 1.0
                ),
                speeds=None,
            )

        return self._finish_prepared_capture(intent, prefer_long)

    def _finish_prepared_capture(self, intent, prefer_long):
        from plugins.camera.profile import ProfilePlugin
        prepared = self.plugin.prepare_capture(intent)
        prepared.target_time = intent.target_time
        lead_fn = getattr(self.plugin, "preparation_lead_s", None)
        if callable(lead_fn):
            prepared.prepare_lead_s = max(0.0, float(lead_fn()))
        # Restrict recovery to the self-contained SET+PHOTO contract v3.
        # Legacy/uncharacterized plans may depend on settings from earlier groups.
        if (intent.phase == "totality" and isinstance(self.plugin, ProfilePlugin)
                and (self.plugin.profile.get("timing_contract") or {}).get("version") == 3):
            prepared.totality_recovery = True
            if prefer_long:
                self.plugin.prioritize_long_groups(prepared)
        return prepared

    def _recover_totality_group(self, old_plugin, *, reconnect):
        """Drop the failed handle; restore only previously verified settings."""
        self.invalidate_connection()
        if not reconnect or not isinstance(self._last_init_settings, dict):
            return None
        try:
            new_plugin = self.recover_runtime_connection()
            # A different profile cannot execute opaque operations prepared
            # under the previous characterization.
            if (type(new_plugin) is not type(old_plugin)
                    or new_plugin.profile != old_plugin.profile):
                raise RuntimeError("camera profile changed during totality recovery")
            return new_plugin
        except Exception:
            self.invalidate_connection()
            raise

    def trigger_prepared(
        self, prepared, deadline=None, *, monotonic_deadline=None
    ):
        if not self.plugin:
            raise RuntimeError("camera is not connected")

        plugin_deadline = monotonic_deadline
        if monotonic_deadline is None and deadline is not None:
            if self.clock is None:
                raise RuntimeError("execution clock is not configured")
            plugin_deadline = (
                time.monotonic()
                + max(0.0, self.clock.remaining(deadline))
            )
        try:
            kwargs = {"deadline": plugin_deadline}
            if getattr(prepared, "totality_recovery", False):
                kwargs["recover_group"] = self._recover_totality_group
            return self.plugin.trigger_prepared(prepared, **kwargs)
        finally:
            # A materialized per-view plan may leave the physical camera
            # at its final ISO. Forget only the cached ISO so the next
            # apply_phase_settings() is forced to restore the phase ISO.
            if getattr(prepared, "materialized", None) is not None:
                self._last_phase_settings.pop("iso", None)

    def preflight(self, required_state=None):
        if not self.plugin:
            raise RuntimeError("camera is not connected")
        method = getattr(self.plugin, "preflight", None)
        if callable(method):
            from plugins.camera.profile import CameraPhysicalPreflightError
            try:
                return method(required_state or {})
            except CameraPhysicalPreflightError as exc:
                if getattr(exc, "setting", None) != "capture_mode":
                    raise
                # A physical release dial can be stale on a persistent PTP
                # session. One fresh session, no capture and no dial SET.
                self.log("Read-only capture mode mismatch; rechecking on fresh USB session")
                self.reconnect()
                return self.plugin.preflight(required_state or {})

        # Compatibility path for legacy non-profile plugins.  Characterized
        # profile backends use the GET-first implementation above.  The
        # fallback converges only the effective current state, never command
        # history.
        changed = []
        for parameter, value in (required_state or {}).items():
            if parameter == "capture_setup":
                continue
            try:
                actual = self.get_parameter(parameter)
            except Exception:
                actual = object()
            if str(actual) == str(value):
                continue
            self.plugin.set_parameter(parameter, value)
            try:
                verified = self.get_parameter(parameter)
            except Exception:
                verified = value
            if str(verified) != str(value):
                raise RuntimeError(
                    f"camera preflight readback mismatch: "
                    f"{parameter}={verified!r}, expected={value!r}"
                )
            changed.append(parameter)
        return {"ok": True, "changed": changed}

    def get_parameter(self, parameter):
        if not self.plugin:
            raise RuntimeError("camera is not connected")
        method = getattr(self.plugin, "get_parameter", None)
        if callable(method):
            return method(parameter)

        # Minimal compatibility reader for legacy plugins.
        names = {
            "iso": ("iso", "iso2"),
            "capturemode": ("capturemode", "drivemode"),
            "shutterspeed": ("shutterspeed", "shutterspeed2", "exptime"),
            "shutterspeed2": ("shutterspeed2", "shutterspeed", "exptime"),
            "f-number": ("f-number", "aperture"),
        }.get(str(parameter))
        if not names:
            raise ValueError(f"unsupported readable camera parameter: {parameter}")
        config = self.camera.get_config()
        for name in names:
            try:
                return config.get_child_by_name(name).get_value()
            except Exception:
                continue
        raise ValueError(f"camera parameter is not readable: {parameter}")

    def set_parameter(self, parameter, value, fallback_parameter=None):
        if not self.plugin:
            raise RuntimeError("camera is not connected")

        return self.plugin.set_parameter(
            parameter,
            value,
            fallback_parameter=fallback_parameter,
        )

    def execute_photo(self, params):
        if not self.plugin:
            raise RuntimeError("camera is not connected")

        return self.plugin.execute_photo(params)

    def get_battery_level(self):
        if not self.plugin:
            return None
        return self.plugin.get_battery_level()

    def get_vibration_capabilities(self) -> dict | None:
        if not self.connected:
            return None
        return dict(getattr(self.plugin, "get_vibration_capabilities", lambda: {})())

    def read_lens_info(self):
        """Explicit read-only USB optics discovery (never part of timed SET/PHOTO)."""
        if not self.connected:
            self.connect()
        from backend.lens_discovery import project_gphoto_lens
        return project_gphoto_lens(self.camera)

    def apply_eclipse_settings(self):
        if not self.connected:
            self.connect()
        from backend.usb_camera_maintenance import apply_settings
        commands = getattr(self.plugin, "commands", {})
        self.clear_runtime_recovery_state()
        functional = (getattr(self.plugin, "profile", {}).get("capabilities") or {}).get("maintenance") or {}
        try:
            changes = apply_settings(self.camera, commands, functional)
        finally:
            self.clear_runtime_recovery_state()
        info = self.read_info()
        rows = info.get("eclipse_settings", [])
        unresolved = [r["label"] for r in rows if r["status"] != "compliant"]
        from backend.usb_camera_maintenance import SPECS
        baseline = functional.get("timing_defaults") or {}
        additional = [name for name, command, *_ in SPECS if name in changes
                      and name not in baseline and not commands.get(command)]
        message = ("Check manually or verify: " + ", ".join(unresolved)
                   if unresolved else "Settings verified" if rows else "Settings not reported")
        if additional:
            message += " · Newly changed capabilities: validate capture timing before eclipse use"
        return {"status": "partial" if unresolved or not rows or additional else "success",
                "message": message, "camera_info": info}

    def read_info(self):
        state = self.wake_state()

        from backend.camera_auxiliary_capabilities import read_camera_storage

        battery = state.get("battery")
        if battery is not None:
            try:
                battery = int(float(str(battery).rstrip("%")))
            except (TypeError, ValueError):
                battery = None
        if battery is None:
            try:
                battery = self.plugin.get_battery_level()
            except Exception:
                battery = None

        storage_info = read_camera_storage(self.camera)
        from backend.usb_camera_maintenance import read_settings
        try:
            settings = read_settings(self.camera, getattr(self.plugin, "commands", {}),
                                     (getattr(self.plugin, "profile", {}).get("capabilities") or {}).get("maintenance"))
        except Exception:
            settings = None
        return {
            **({"eclipse_settings": settings} if settings is not None else {}),
            "observed_at_utc": datetime.now(timezone.utc).isoformat(),
            "plugin": getattr(self.plugin, "name", None),
            "model": self.model or get_camera_model(self.camera),
            "battery": battery,
            "iso": state.get("iso"),
            "aperture": state.get("aperture"),
            "shutterspeed": state.get("shutter"),
            "mode": (
                state.get("manual_mode")
                if state.get("manual_mode") is not None
                else state.get("capture_mode")
            ),
            # Preserve the historical capture-target field while exposing
            # real media capacity/free-space as a separate structured snapshot.
            "storage": state.get("capture_target"),
            "storage_info": storage_info,
            **({"time_sync": self._time_sync} if self._time_sync is not None else {}),
        }

    def sync_datetime(self, ref):
        if not self.connected:
            self.connect()

        gps_synced = getattr(ref, "gps_synced", False) is True
        def sync_timestamp():
            now = datetime.now(timezone.utc)
            offset = getattr(ref, "utc_offset_minutes", None)
            fields = {"at_utc": now.isoformat()}
            if gps_synced and isinstance(offset, (int, float)) and not isinstance(offset, bool) and -1440 < offset < 1440:
                fields["at_local"] = now.astimezone(timezone(timedelta(minutes=offset))).isoformat()
            return fields

        self._time_sync = {
            "status": "unverified" if gps_synced else "source_unverified",
            **sync_timestamp(),
            "timezone_verified": False,
        }
        result = dict(self.plugin.sync_datetime(ref))
        result.setdefault("status", "partial")
        result["datetime_synced"] = result.get("datetime_synced") is True
        result["timezone_synced"] = result.get("timezone_synced") is True
        if gps_synced and result["datetime_synced"]:
            self._time_sync = {
                "status": "verified",
                **sync_timestamp(),
                "timezone_verified": result["timezone_synced"],
            }
        result.setdefault("datetime_applied", None)
        result.setdefault(
            "timezone_name", getattr(ref, "timezone_name", None) or None
        )
        result.setdefault(
            "utc_offset_minutes",
            getattr(ref, "utc_offset_minutes", None) or None,
        )
        result.setdefault("message", "")
        if not result.get("plugin"):
            result["plugin"] = getattr(self.plugin, "name", None)
        if not result.get("model"):
            result["model"] = self.model or None
        return result

    def shoot_speed_list(
        self,
        speeds,
        photo_num_start=0,
        deadline=None,
        slowest_override_seconds=None,
        *,
        monotonic_deadline=None,
    ):
        if not self.plugin:
            raise RuntimeError("camera is not connected")

        plugin_deadline = monotonic_deadline if monotonic_deadline is not None else deadline

        if monotonic_deadline is None and deadline is not None and self.clock is not None:
            # Convert absolute UTC phase deadline to a monotonic deadline once.
            # Camera plugins are then immune to system/NTP/GPS wall-clock jumps.
            plugin_deadline = (
                time.monotonic()
                + max(0.0, self.clock.remaining(deadline))
            )

        speeds = [str(s) for s in speeds]

        if len(speeds) == 1:
            shoot_single = getattr(self.plugin, "shoot_single", None)
            if shoot_single is not None:
                return shoot_single(
                    speeds[0],
                    photo_num=photo_num_start,
                    deadline=plugin_deadline,
                )

            return self.plugin.shoot_speeds(
                speeds[0],
                speeds[0],
                1.0,
                photo_num_start=photo_num_start,
                deadline=plugin_deadline,
            )

        fastest, slowest, step_il, regular = _normalized_speed_plan(speeds)

        if regular:
            if slowest_override_seconds is not None:
                try:
                    override = float(slowest_override_seconds)
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        "slowest_override_seconds must be numeric"
                    ) from exc

                if override <= 0.0:
                    raise ValueError(
                        "slowest_override_seconds must be > 0"
                    )

                current_slowest_seconds = _parse_speed(slowest)

                if override < current_slowest_seconds:
                    raise ValueError(
                        "slowest_override_seconds ne peut pas raccourcir "
                        "la borne lente existante"
                    )

                slowest = str(override)

            return self.plugin.shoot_speeds(
                fastest,
                slowest,
                step_il,
                photo_num_start=photo_num_start,
                deadline=plugin_deadline,
            )

        if slowest_override_seconds is not None:
            raise ValueError(
                "slowest_override_seconds is forbidden for an irregular list"
            )

        # Preserve an irregular explicit list exactly rather than inventing EVs.
        total = 0

        for speed in speeds:
            res = self.plugin.shoot_single(
                speed,
                photo_num=photo_num_start + total,
                deadline=plugin_deadline,
            )
            total += res.frames

        return CaptureResult(
            frames=total,
            planned=len(speeds),
            detail="liste explicite",
        )


__all__ = [
    "CameraService",
    "CaptureIntent",
    "PreparedCapture",
    "_normalized_speed_plan",
]
