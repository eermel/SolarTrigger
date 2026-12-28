"""Sony Wi-Fi owner for the existing per-RIG worker process.

Production SET/PHOTO requires durable physical-camera qualification and
an internally granted Trigger lease.
No USB fallback, no automatic capture, no credential data in the worker view.
"""
from backend.sony_camera_registry import SonyCameraRegistry, SonyRegistryError
from services.camera_service import PreparedCapture
from backend.sony_session_supervisor import SonySessionSupervisor
from backend.sony_sdk_client import SonyBridgeError
from backend.sony_worker_binding import sony_binding_mac
from backend.sony_wifi_profile import characterization_summary, shutter_code, _confirmed_result
from plugins.camera.base import CaptureResult
import time


class _UnavailableRegistry:
    def __init__(self, code):
        self.code = code

    def get(self, mac):
        raise SonyRegistryError(self.code)


class SonyWorkerService:
    def __init__(self, camera_identity, *, registry=None, supervisor_factory=SonySessionSupervisor,
                 qualification=False, focus_mode="operator", clock=None, qualification_directory=None, log_fn=print, timed=False):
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
        self._qualification = None
        from backend.sony_wifi_profile import DIRECTORY
        self._qualification_directory = DIRECTORY if qualification_directory is None else qualification_directory
        self._clock, self._log = clock, log_fn
        if qualification:
            from backend.sony_wifi_execution import SonyQualificationExecutor
            from backend.sony_wifi_profile import DIRECTORY
            self._qualification = SonyQualificationExecutor(
                self.supervisor, self.mac, self.model, focus_mode=focus_mode, clock=clock,
                directory=DIRECTORY if qualification_directory is None else qualification_directory, log_fn=log_fn, timed=timed)

    @property
    def connected(self):
        return self.supervisor.snapshot()["state"] == "READY"

    def read_info(self):
        return self._info_from_view(self.supervisor.snapshot())

    def _info_from_view(self, view):
        power = view.get("power") or {}
        candidate = characterization_summary(self.mac, self.model, self._qualification_directory) if self.model else None
        proof = self._production_proof(self._qualification_directory)
        ready = (view["state"] == "READY" and not view.get("information_stale", True)
                 and view.get("mac_address") == self.mac)
        production_ready = ready and proof["status"] == "PASS"
        reason = (None if production_ready else "CAMERA_NOT_READY" if proof["status"] == "PASS"
                  else "SONY_WIFI_QUALIFICATION_REQUIRED" if candidate else "SONY_WIFI_PROFILE_REQUIRED")
        return {
            "model": self.model,
            "plugin": "sony_sdk",
            "battery": power.get("battery_percent"),
            "connected": view["state"] == "READY",
            "observed_at_utc": view.get("observed_at_utc"),
            "diagnostic_ready": ready,
            "production_ready": production_ready,
            "production_block_reason": reason,
            "sony": {"profile": self.profile, "characterization": candidate,
                     "production_qualification": proof, **view},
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

    def sony_maintenance(self, action, argument):
        if self._qualification is not None:
            raise SonyBridgeError('CAMERA_NOT_READY')
        result = self.supervisor.maintenance(action, argument)
        # Reuse the readback obtained under the supervisor's operation lock.
        # No additional SDK read can race a later operation.
        observation = result.pop('observation', None)
        if observation is not None:
            result['camera_info'] = self._info_from_view(observation)
        return result

    def sony_characterization_plan(self, focus_mode=None):
        return self.supervisor.characterization_plan(focus_mode)

    def sony_characterization_sample(self, cell, identity):
        return self.supervisor.characterization_sample(cell, identity)

    def _production_proof(self, directory):
        from backend.sony_wifi_qualification import load_production
        try:
            if self.model is None:
                return {"status": "REQUIRED"}
            identity = self.registry.qualification_identity(self.mac)
            return load_production(self.mac, self.model, identity, directory)
        except (SonyRegistryError, OSError, AttributeError):
            return {"status": "INVALID"}

    def begin_sony_characterization_validation(self, focus_mode, directory):
        """Private characterization reservation, strict timed executor; no production lease."""
        if self._qualification is not None or not self.read_info()["diagnostic_ready"]:
            raise SonyBridgeError('CAMERA_NOT_READY')
        from backend.sony_wifi_execution import SonyQualificationExecutor
        from backend.sony_wifi_qualification import reference_binding
        reference_binding(self.mac, self.model, directory)
        self._qualification = SonyQualificationExecutor(
            self.supervisor, self.mac, self.model, directory=directory,
            focus_mode=focus_mode, clock=self._clock, log_fn=self._log, timed=True)
        return True

    def sony_characterization_timings(self):
        return self._qualification_call('timing_evidence')

    def begin_sony_production(self, focus_mode, directory):
        """Internal Trigger lease only; verify evidence independently in owner."""
        self._qualification = None
        proof = self._production_proof(directory)
        if proof["status"] != "PASS":
            raise SonyBridgeError("SONY_WIFI_QUALIFICATION_REQUIRED")
        self._begin_sony_operational(focus_mode, directory)
        self._qualification.production_evidence = proof["evidence_digest"]
        self._qualification.production_check = lambda: self._production_proof(directory)
        return True

    def begin_sony_dry_run(self, focus_mode, directory):
        """Arm only an internally granted Trigger dry-run lease; no capture."""
        return self._begin_sony_operational(focus_mode, directory)

    def _begin_sony_operational(self, focus_mode, directory):
        from backend.sony_wifi_execution import SonyQualificationExecutor
        from backend.sony_wifi_profile import load_candidate, load_reference_check
        self._qualification = None
        if not self.read_info()["diagnostic_ready"]:
            raise SonyBridgeError("CAMERA_NOT_READY")
        profile = load_candidate(self.mac, self.model, directory)
        check = load_reference_check(profile, self.mac, directory, include_evidence=True)
        if check.get("status") != "PASS" or not check.get("initialization_settings"):
            raise SonyBridgeError("SONY_WIFI_REFERENCE_VALIDATION_REQUIRED")
        self._qualification = SonyQualificationExecutor(
            self.supervisor, self.mac, self.model, directory=directory,
            focus_mode=focus_mode, clock=self._clock, log_fn=self._log,
            timed=True, single_group_only=False, operational_dry_run=True)
        return True

    def end_sony_dry_run(self):
        self._qualification = None
        return True

    def _unqualified(self, *args, **kwargs):
        raise SonyBridgeError("SONY_WIFI_PROFILE_REQUIRED")

    def _qualification_call(self, method, *args, **kwargs):
        if self._qualification is None:
            return self._unqualified()
        return getattr(self._qualification, method)(*args, **kwargs)

    def init_settings(self, *args, **kwargs):
        return self._qualification_call('initialize', *args, **kwargs)

    def set_exposure_settings(self, *args, **kwargs):
        return self._qualification_call('apply_phase_settings', *args, **kwargs)

    apply_phase_settings = set_exposure_settings

    def prepare_capture(self, intent, *, prefer_long=False):
        return self._qualification_call('prepare_capture', intent, **({"prefer_long": True} if prefer_long else {}))

    def trigger_prepared(self, prepared, *args, **kwargs):
        return self._qualification_call('trigger_prepared', prepared, *args, **kwargs)

    def discard_prepared(self, prepared):
        return self._qualification_call('discard_prepared', prepared)

    def preflight(self, required_state=None):
        """Before portal START: check durable qualification and live capability.
        No settings change, no capture, no executable lease.
        """
        from backend.sony_wifi_execution import _iso, _aperture_code, _choices
        if self._production_proof(self._qualification_directory)["status"] != "PASS":
            reason = self.read_info()["production_block_reason"]
            raise SonyBridgeError(reason or "SONY_WIFI_QUALIFICATION_REQUIRED")
        plan = self.supervisor.characterization_plan()
        capabilities = plan["capabilities"]
        required = required_state or {}
        if _iso(required.get("iso", 100)) not in _choices(capabilities, "IsoSensitivity"):
            raise SonyBridgeError("SONY_WIFI_ISO_NOT_ADVERTISED")
        _aperture_code(required.get("f-number"), capabilities)
        return {"ok": True, "model": self.model, "changed": []}

    get_parameter = _unqualified
    set_parameter = _unqualified
    execute_photo = _unqualified
    shoot_speed_list = _unqualified
    sync_datetime = _unqualified
