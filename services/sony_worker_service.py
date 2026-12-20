"""Sony Wi-Fi owner for the existing per-RIG worker process.

This adapter deliberately does not admit production SET/PHOTO until a
transport-specific characterized profile and timing contract are available.
No USB fallback, no automatic capture, no credential data in the worker view.
"""
from backend.sony_camera_registry import SonyCameraRegistry, SonyRegistryError
from services.camera_service import PreparedCapture
from backend.sony_session_supervisor import SonySessionSupervisor
from backend.sony_sdk_client import SonyBridgeError
from backend.sony_worker_binding import sony_binding_mac
from backend.sony_wifi_profile import load_candidate, load_reference_check, shutter_code, _confirmed_result
from plugins.camera.base import CaptureResult
import time


class _UnavailableRegistry:
    def __init__(self, code):
        self.code = code

    def get(self, mac):
        raise SonyRegistryError(self.code)


class SonyWorkerService:
    def __init__(self, camera_identity, *, registry=None, supervisor_factory=SonySessionSupervisor):
        self.mac = sony_binding_mac(camera_identity)
        try:
            self.registry = registry if registry is not None else SonyCameraRegistry()
        except (SonyRegistryError, OSError) as exc:
            # A registry failure is local to this owner. Do not prevent an
            # unrelated USB or Sony RIG from starting.
            self.registry = _UnavailableRegistry(getattr(exc, "code", "SUPERVISOR_IO_FAILED"))
        try:
            self.profile = self.registry.get(self.mac)
        except (SonyRegistryError, OSError):
            self.profile = None
        self.model = self.profile["model"] if self.profile else None
        self.plugin = None
        self.supervisor = supervisor_factory(self.registry, self.mac)
        self.supervisor.start()

    @property
    def connected(self):
        return self.supervisor.snapshot()["state"] == "READY"

    def read_info(self):
        return self._info_from_view(self.supervisor.snapshot())

    def _info_from_view(self, view):
        power = view.get("power") or {}
        candidate = None
        if self.model:
            try:
                profile = load_candidate(self.mac, self.model)
                candidate = {"qualification": profile["qualification"], "created_at_utc": profile["created_at_utc"],
                             "cells": len(profile["cells"]), "scope": "MODEL_WIFI",
                             "source_mac": profile["mac_address"],
                             "reference_check": (load_reference_check(profile, self.mac)
                                                 if profile.get("initialization_settings") else {"status": "RECHARACTERIZE_REQUIRED"})}
            except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
                pass
        return {
            "model": self.model,
            "plugin": "sony_sdk",
            "battery": power.get("battery_percent"),
            "connected": view["state"] == "READY",
            "observed_at_utc": view.get("observed_at_utc"),
            "diagnostic_ready": (view["state"] == "READY" and not view.get("information_stale", True)
                                 and view.get("mac_address") == self.mac),
            "production_ready": False,
            "production_block_reason": "SONY_WIFI_QUALIFICATION_REQUIRED" if candidate else "SONY_WIFI_PROFILE_REQUIRED",
            "sony": {"profile": self.profile, "characterization": candidate, **view},
        }

    def connect(self):
        # The monitor owns reconnect/backoff. A caller never opens a second
        # native session or resets a pending-capture quarantine.
        return self.read_info()

    recover_runtime_connection = connect

    def probe_info(self):
        return self._info_from_view(self.supervisor.refresh_info())

    def wake_state(self):
        return self.read_info()

    def get_battery_level(self):
        return self.read_info()["battery"]

    def invalidate_connection(self):
        # The supervisor interprets actual SDK state, not generic worker
        # exceptions (including rejected unqualified plan commands).
        pass

    def clear_runtime_recovery_state(self):
        # No plan settings are cached. Never clear native pending markers.
        pass

    def close(self):
        return self.supervisor.stop(timeout_s=0.15)

    def stop(self, timeout_s):
        return self.supervisor.stop(timeout_s=timeout_s)

    def prepare_sony_diagnostic(self, count, shutter_code):
        token = self.supervisor.prepare_diagnostic(count, shutter_code)
        return PreparedCapture(token=token, estimated_total_s=token.watchdog_budget_s,
                               exposures_s=None, planned_count=count,
                               plugin_name="sony_sdk_diagnostic")

    def fire_sony_diagnostic(self, prepared, *, deadline_ns):
        return self.supervisor.fire_diagnostic(prepared.token, deadline_ns=deadline_ns)

    def discard_sony_diagnostic(self, prepared):
        return self.supervisor.discard_diagnostic(prepared.token)

    def test_sony_photo(self, speed):
        """One operator-requested diagnostic; never enter production SET/PHOTO."""
        code = shutter_code(speed)
        view = self.supervisor.refresh_info()
        if view.get("mac_address") != self.mac:
            raise SonyBridgeError("CAMERA_IDENTITY_MISMATCH")
        prepared = self.supervisor.prepare_diagnostic(1, code)
        try:
            result = self.supervisor.fire_diagnostic(
                prepared, deadline_ns=time.monotonic_ns() + 5_000_000_000)
            _confirmed_result(result)
            return CaptureResult(frames=1, planned=1, detail="SDK callback and card idle confirmed")
        finally:
            self.supervisor.discard_diagnostic(prepared)

    def sony_characterization_plan(self, focus_mode=None):
        return self.supervisor.characterization_plan(focus_mode)

    def sony_characterization_sample(self, cell, identity):
        return self.supervisor.characterization_sample(cell, identity)

    def _unqualified(self, *args, **kwargs):
        raise SonyBridgeError("SONY_WIFI_PROFILE_REQUIRED")

    init_settings = _unqualified
    set_exposure_settings = _unqualified
    apply_phase_settings = _unqualified
    prepare_capture = _unqualified
    trigger_prepared = _unqualified
    preflight = _unqualified
    get_parameter = _unqualified
    set_parameter = _unqualified
    execute_photo = _unqualified
    shoot_speed_list = _unqualified
    sync_datetime = _unqualified
