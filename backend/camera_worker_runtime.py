"""Lifecycle owner for configured camera workers."""

from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
import inspect
import secrets
import threading

from backend.camera_ipc_server import CameraIpcServer
from backend.camera_process_worker import ProcessCameraWorker
from backend.camera_worker import CameraWorker
from backend.trigger_runtime import RuntimeClock
from backend.sony_worker_binding import has_reserved_sony_identity, is_sony_sdk, sony_binding_mac
from backend.sony_camera_registry import SonyCameraRegistry, SonyRegistryError
from backend.sony_wifi_profile import DIRECTORY as SONY_PROFILE_DIRECTORY, characterization_summary


@dataclass(frozen=True)
class CameraIpcSession:
    """Immutable lease granting access to the camera IPC server."""

    socket_path: str
    session_id: str
    sony_production: bool = False
    stop_event: threading.Event | None = field(default=None, compare=False, repr=False)
    override_event: threading.Event | None = field(default=None, compare=False, repr=False)


def _stop_ipc_server(server, timeout: float = 2.0):
    """Stop an IPC server while preserving injected legacy/test contracts."""

    stop = server.stop
    try:
        parameters = inspect.signature(stop).parameters.values()
    except (TypeError, ValueError):
        return stop(timeout=timeout)

    accepts_timeout = any(
        parameter.name == "timeout"
        or parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )

    if accepts_timeout:
        return stop(timeout=timeout)
    return stop()


def _stop_worker(worker, timeout: float = 2.0):
    """Stop a worker while preserving compatibility with legacy/test doubles.

    Production CameraWorker.stop() accepts ``timeout``. Some injected workers
    used by tests or integrations still expose the historical ``stop()``
    signature. Inspecting the signature avoids masking a TypeError raised from
    inside the worker itself.
    """

    stop = worker.stop
    try:
        parameters = inspect.signature(stop).parameters.values()
    except (TypeError, ValueError):
        return stop(timeout=timeout)

    accepts_timeout = any(
        parameter.name == "timeout"
        or parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters
    )

    if accepts_timeout:
        return stop(timeout=timeout)
    return stop()


class CameraWorkerRuntime:
    """Own one persistent camera worker for each eligible rig."""

    def __init__(
        self,
        log_fn=print,
        clock=None,
        worker_factory=ProcessCameraWorker,
        ipc_server_factory=None,
        sony_registry_factory=SonyCameraRegistry,
        sony_profile_directory=SONY_PROFILE_DIRECTORY,
    ) -> None:
        self._log = log_fn
        self._clock = clock or RuntimeClock()
        self._worker_factory = worker_factory
        self._ipc_server_factory = ipc_server_factory or CameraIpcServer
        self._ipc_server = None
        self._ipc_session_ids: set[str] = set()
        self._ipc_session_rigs: dict[
            str, frozenset[int] | None
        ] = {}
        # A session being revoked must remain runtime-owned until the first
        # closer has finished server-side prepared-token cleanup.  Without a
        # separate closing marker, a concurrent duplicate close can observe
        # the still-active runtime lease, fail server-side after the first
        # revoke removed the session, then prematurely drop runtime ownership.
        self._ipc_closing_session_ids: set[str] = set()
        self._leased_policy_configs: dict[int, dict] = {}
        self._registry: dict[int, CameraWorker] = {}
        self._camera_entries: dict[int, dict] = {}
        self._config: dict | None = None
        # Registry/session metadata only. Never hold this lock while a RIG
        # performs hardware I/O: IPC lookups for the other RIGs must progress.
        self._lock = threading.RLock()
        self._configuration_lock = threading.RLock()
        self._rig_locks = {rig: threading.RLock() for rig in range(1, 5)}
        self._reconfiguring_rigs: set[int] = set()
        self._portal_mutation_rigs: set[int] = set()
        self._ipc_opening_session_ids: set[str] = set()
        self._ipc_stop_reserved = None
        self._shutdown_in_progress = False
        self._sony_characterization_owner = None
        self._sony_characterization_worker = None
        self._sony_characterization_cleanup_failed = False
        self._sony_registry_factory = sony_registry_factory
        self._sony_profile_directory = sony_profile_directory

    def _guard_characterization_locked(self):
        if self._sony_characterization_owner is not None:
            raise RuntimeError('SONY_CHARACTERIZATION_ACTIVE')

    def sony_characterization_running(self):
        with self._lock:
            return self._sony_characterization_owner is not None

    def _sony_bound_owner_locked(self, mac):
        """Find an existing physical-camera owner, not a RIG requirement."""
        for rig_id, entry in self._camera_entries.items():
            if is_sony_sdk(entry) and sony_binding_mac(entry) == mac:
                worker = self._registry.get(rig_id)
                if worker is not None:
                    return worker
        return None

    def sony_characterization_candidates(self):
        with self._lock:
            candidates = []
            busy = bool(self._sony_characterization_owner is not None or
                        self._ipc_session_ids or self._ipc_closing_session_ids or
                        self._refresh_stopped_ipc_server_locked() is not None)
            try:
                records = self._sony_registry_factory().list()
            except (SonyRegistryError, OSError):
                # Registry failure must not make unrelated USB qualification
                # unavailable. No Sony admission is possible in this state.
                return candidates
            for record in records:
                mac = sony_binding_mac(record)
                model = record['model']
                profile = characterization_summary(mac, model, self._sony_profile_directory)
                reference = (profile or {}).get('reference_check')
                from backend.sony_wifi_qualification import load_production
                try:
                    identity = self._sony_registry_factory().qualification_identity(mac)
                    operational = load_production(mac, model, identity, self._sony_profile_directory)['status'] == 'PASS'
                except (SonyRegistryError, OSError, AttributeError):
                    operational = False
                worker = self._sony_bound_owner_locked(mac)
                # Unbound cameras have no session until the operator explicitly
                # requests characterization. Unknown availability is not READY.
                available = record.get('auto_connect') is True
                state = 'CONNECT_ON_START' if available else 'DISABLED'
                reason = None
                if busy:
                    available, state = False, 'BUSY'
                elif worker is not None and available:
                    try:
                        info = worker.sony_status()
                        sony = info.get('sony') or {}
                        if sony.get('mac_address') == mac and info.get('model') == model:
                            available = info.get('diagnostic_ready') is True
                            state = sony.get('state') or ('READY' if available else 'UNAVAILABLE')
                            reason = sony.get('error')
                        elif sony.get('mac_address') == mac and sony.get('state') == 'BUSY':
                            # The proxy couldn't read the identity/model while busy.
                            # Remain fail-closed but do not misreport a disconnect.
                            available, state = False, 'BUSY'
                            reason = sony.get('error')
                        else:
                            available, state = False, 'UNAVAILABLE'
                    except Exception:
                        available, state = False, 'UNAVAILABLE'
                candidates.append({
                    'transport_locator': 'sony:' + mac, 'mac_address': mac,
                    'model': model, 'backend': 'sony_sdk', 'transport': 'wifi',
                    'display_label': record['name'] + ' · ' + model + ' · Wi-Fi',
                    'present': True if state == 'READY' else None,
                    'available': available, 'state': state, 'unavailable_reason': reason,
                    'characterized': profile is not None, 'pilotable': False,
                    'operational': operational,
                    'reference_check': reference,
                    'reference_action': ('recharacterize' if (reference or {}).get('status') == 'RECHARACTERIZE_REQUIRED'
                                         else 'validate-reference' if profile is not None else 'start'),
                })
            return candidates

    def reserve_sony_characterization(self, locator, *, replace_existing):
        """Reserve a registered physical camera under Trigger admission."""
        with self._configuration_lock, self._lock:
            self._guard_characterization_locked()
            self._guard_exclusive_mutation_locked()
            if (self._guard_ipc_shutdown_locked() is not None or self._ipc_session_ids
                    or self._ipc_closing_session_ids):
                raise RuntimeError('CAMERA_IPC_ACTIVE')
            matches = [c for c in self.sony_characterization_candidates()
                       if c['transport_locator'] == locator and c['available']
                       and c['characterized'] == replace_existing]
            if len(matches) != 1:
                raise ValueError('Sony Wi-Fi camera unavailable or wrong characterization mode')
            entry = matches[0]
            record = self._sony_registry_factory().get(entry['mac_address'])
            if record is None or record['model'] != entry['model'] or record.get('auto_connect') is not True:
                raise ValueError('Sony registration changed')
            worker = self._sony_bound_owner_locked(entry['mac_address'])
            if worker is None:
                # Slot zero is only a private diagnostic process label. It is
                # never put in the RIG registry or exposed through camera IPC.
                worker = self._worker_factory(rig_id=0, clock=self._clock, log_fn=self._log)
                worker.configure_camera(record)
                self._sony_characterization_worker = worker
                entry['standalone'] = True
            owner = object()
            self._sony_characterization_owner = owner
            return owner, entry, worker

    def sony_characterization_identity(self, owner, mac):
        with self._lock:
            if self._sony_characterization_owner is not owner:
                raise RuntimeError('Invalid characterization reservation')
            identity = self._sony_registry_factory().qualification_identity(mac)
            if not identity:
                raise RuntimeError('CAMERA_IDENTITY_MISMATCH')
            return identity

    def quiesce_sony_characterization(self, owner):
        """Stop a standalone worker without relinquishing the admission reservation."""
        with self._lock:
            if self._sony_characterization_owner is not owner:
                raise RuntimeError('Invalid characterization reservation')
            if self._sony_characterization_worker is not None:
                stopped, _ = self._stop_owned_worker(self._sony_characterization_worker, timeout=5.0)
                if not stopped:
                    # Keep ownership frozen if the child has not exited.
                    self._sony_characterization_cleanup_failed = True
                    raise RuntimeError('SONY_CHARACTERIZATION_RELEASE_FAILED')
                self._sony_characterization_worker = None

    def release_sony_characterization(self, owner):
        with self._lock:
            self.quiesce_sony_characterization(owner)
            self._sony_characterization_owner = None
            self._sony_characterization_cleanup_failed = False

    def _leased_rigs_locked(self):
        return {rig for scope in self._ipc_session_rigs.values()
                for rig in (self._registry if scope is None else scope)}

    def run_portal_camera_mutation(self, callback, *, rig_id=None, worker=None):
        """Pin the selected owner during a portal preflight/diagnostic."""
        if rig_id is None:
            with self._configuration_lock, self._lock:
                self._guard_characterization_locked()
                return callback()
        from backend.generic_worker import BusyDeviceError
        with self._rig_locks[rig_id]:
            with self._lock:
                self._guard_characterization_locked()
                if (self._shutdown_in_progress or rig_id in self._reconfiguring_rigs
                        or rig_id in self._leased_rigs_locked()
                        or self._registry.get(rig_id) is not worker):
                    raise BusyDeviceError(f"Camera RIG {rig_id} ownership is busy")
                self._portal_mutation_rigs.add(rig_id)
            try:
                return callback()
            finally:
                with self._lock:
                    self._portal_mutation_rigs.discard(rig_id)

    def _guard_exclusive_mutation_locked(self):
        if self._portal_mutation_rigs:
            raise RuntimeError("Camera portal operation is in progress")

    @staticmethod
    def _eligible_camera_entries(config: dict) -> dict[int, dict]:
        entries: dict[int, dict] = {}
        for rig in config.get("rigs", []):
            if not isinstance(rig, dict):
                continue
            devices = rig.get("devices")
            camera = devices.get("camera") if isinstance(devices, dict) else None
            if not isinstance(camera, dict):
                continue
            raw_backend = camera.get("backend")
            if not isinstance(raw_backend, str):
                continue
            backend = raw_backend.strip().lower()
            if not backend or backend in {"none", "external"}:
                continue
            rig_id = rig.get("rig_id")
            if isinstance(rig_id, int) and not isinstance(rig_id, bool):
                entries[rig_id] = deepcopy(camera)
        return entries

    @classmethod
    def _eligible_rig_ids(cls, config: dict) -> set[int]:
        return set(cls._eligible_camera_entries(config))

    @staticmethod
    def _stop_owned_worker(worker, timeout: float = 2.0) -> tuple[bool, str | None]:
        """Stop one owned worker without ever treating an explicit False as success."""

        try:
            result = _stop_worker(worker, timeout=timeout)
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"
        if result is False:
            return False, "worker reported that shutdown did not complete"
        return True, None


    def _refresh_stopped_ipc_server_locked(self):
        server = self._ipc_server
        if server is not None and bool(getattr(server, "stopped", False)):
            self._ipc_server = None
            return None
        return server

    def _guard_ipc_shutdown_locked(self):
        server = self._refresh_stopped_ipc_server_locked()
        if self._shutdown_in_progress or self._ipc_stop_reserved is not None or (server is not None and bool(getattr(server, "stopping", False))):
            raise RuntimeError(
                "camera IPC shutdown is still in progress; "
                "camera ownership remains frozen"
            )
        return server

    def reconcile(self, config: dict) -> None:
        """Reconcile persistent workers against the current rig configuration.

        Camera ownership is exclusive.  A replacement worker is never started
        until the previous owner for that RIG has confirmed shutdown.
        """

        desired_entries = self._eligible_camera_entries(config)
        # Validate before stopping any owner, including aliases of the same MAC.
        sony_macs = set()
        for entry in desired_entries.values():
            if has_reserved_sony_identity(entry) and not is_sony_sdk(entry):
                raise ValueError("Sony SDK identity requires sony_sdk backend")
            if is_sony_sdk(entry):
                mac = sony_binding_mac(entry)
                if mac in sony_macs:
                    raise ValueError("duplicate Sony SDK camera MAC")
                sony_macs.add(mac)
        desired = set(desired_entries)

        with self._configuration_lock:
            with self._lock:
                self._guard_characterization_locked()
                self._guard_ipc_shutdown_locked()
                leased_rigs = self._leased_rigs_locked()

                # A Trigger IPC lease owns the camera binding for its lifetime.
                # Reconciliation from Controls/UI must never replace or remove
                # that worker while the real-time child still holds the lease.
                for rig_id in leased_rigs:
                    if self._camera_entries.get(rig_id) != desired_entries.get(rig_id):
                        raise RuntimeError(
                            f"cannot reconfigure camera for RIG {rig_id} "
                            "while a trigger IPC session is active"
                        )

                previous = dict(self._registry)
                unchanged = {
                    rig_id
                    for rig_id in desired
                    if (
                        rig_id in previous
                        and self._camera_entries.get(rig_id) == desired_entries[rig_id]
                    )
                }
                obsolete = {
                    rig_id: worker
                    for rig_id, worker in previous.items()
                    if rig_id not in unchanged
                }

                changing = (desired - unchanged) | set(obsolete)
                if changing and None in self._ipc_session_rigs.values():
                    raise RuntimeError("cannot reconfigure camera runtime during an unscoped trigger IPC session")
                if not changing:
                    self._config = config
                    return
                # This marker prevents new leases and portal work on only
                # these RIGs until the ownership transaction completes.
                for rig_id in changing:
                    self._rig_locks.setdefault(rig_id, threading.RLock())
                self._reconfiguring_rigs.update(changing)

            try:
                with ExitStack() as locks:
                    for rig_id in sorted(changing):
                        locks.enter_context(self._rig_locks[rig_id])
                    self._replace_workers(desired_entries, previous, unchanged, obsolete, config)
            finally:
                with self._lock:
                    self._reconfiguring_rigs.difference_update(changing)

    def _replace_workers(self, desired_entries, previous, unchanged, obsolete, config):
        desired = set(desired_entries)
        # Stop old owners first.  Starting their replacements before this
        # point can create two gphoto2 processes competing for the same USB
        # camera.  Keep every failed owner registered so later code cannot
        # mistake the USB device for released.
        stop_failures: dict[int, str] = {}
        for rig_id, worker in obsolete.items():
            stopped, detail = self._stop_owned_worker(worker, timeout=2.0)
            if not stopped:
                stop_failures[rig_id] = detail or "shutdown failed"

        if stop_failures:
            detail = "; ".join(
                f"RIG {rig_id}: {stop_failures[rig_id]}"
                for rig_id in sorted(stop_failures)
            )
            raise RuntimeError(
                "cannot reconfigure camera runtime because existing "
                f"worker ownership was not released ({detail})"
            )

        # Every obsolete owner is now confirmed stopped.  Remove it before
        # constructing a replacement so a failed startup leaves the
        # runtime fail-closed rather than retaining a stale active binding.
        with self._lock:
            self._registry = {
                rig_id: previous[rig_id]
                for rig_id in unchanged
            }
            self._camera_entries = {
                rig_id: deepcopy(self._camera_entries[rig_id])
                for rig_id in unchanged
            }

        created: dict[int, CameraWorker] = {}
        try:
            for rig_id in sorted(desired - unchanged):
                worker = self._worker_factory(
                    rig_id=rig_id,
                    clock=self._clock,
                    log_fn=self._log,
                )
                configure_camera = getattr(worker, "configure_camera", None)
                if callable(configure_camera):
                    configure_camera(desired_entries[rig_id])
                created[rig_id] = worker
                worker.start()
        except BaseException as start_exc:
            cleanup_failures: dict[int, str] = {}
            for rig_id, worker in created.items():
                stopped, detail = self._stop_owned_worker(
                    worker,
                    timeout=2.0,
                )
                if not stopped:
                    cleanup_failures[rig_id] = detail or "shutdown failed"
                    # Never orphan a child which may still own the camera.
                    with self._lock:
                        self._registry[rig_id] = worker
                        self._camera_entries[rig_id] = deepcopy(desired_entries[rig_id])

            if cleanup_failures:
                detail = "; ".join(
                    f"RIG {rig_id}: {cleanup_failures[rig_id]}"
                    for rig_id in sorted(cleanup_failures)
                )
                raise RuntimeError(
                    "camera worker startup failed and cleanup could not "
                    f"release worker ownership ({detail})"
                ) from start_exc
            raise

        with self._lock:
            self._registry.update(created)
            self._camera_entries = deepcopy(desired_entries)
            self._config = config

    def forget_sony_camera(self, mac, config, *, persist, remove_record):
        """Release only the selected owner before unbinding and deleting its record.

        Caller holds trigger admission. No configuration is persisted if a
        worker refuses shutdown; no credentials are deleted before persistence.
        """
        from backend.sony_camera_registry import SonyRegistryError

        with self._configuration_lock, self._lock:
            self._guard_characterization_locked()
            self._guard_exclusive_mutation_locked()
            server = self._guard_ipc_shutdown_locked()
            if self._ipc_session_ids or self._ipc_closing_session_ids or server is not None:
                raise SonyRegistryError("CAMERA_BUSY")
            for rig_id, entry in tuple(self._camera_entries.items()):
                if not is_sony_sdk(entry) or sony_binding_mac(entry) != mac:
                    continue
                worker = self._registry.get(rig_id)
                if worker is not None:
                    stopped, _ = self._stop_owned_worker(worker)
                    if not stopped:
                        raise SonyRegistryError("CAMERA_RELEASE_FAILED")
                self._registry.pop(rig_id, None)
                self._camera_entries.pop(rig_id, None)
            persist()
            self._config = deepcopy(config)
            remove_record()

    def reconcile_registered(self, config: dict) -> None:
        """Prevent a stale portal request from recreating a forgotten Sony owner."""
        from backend.sony_camera_registry import SonyCameraRegistry, SonyRegistryError

        with self._configuration_lock:
            with self._lock:
                self._guard_characterization_locked()
            entries = [entry for entry in self._eligible_camera_entries(config).values()
                       if is_sony_sdk(entry)]
            if entries:
                from backend.rig_runtime import load_rig_configuration
                registry = SonyCameraRegistry()
                persisted = self._eligible_camera_entries(load_rig_configuration())
                for rig_id, entry in self._eligible_camera_entries(config).items():
                    if not is_sony_sdk(entry):
                        continue
                    if registry.get(sony_binding_mac(entry)) is None:
                        raise SonyRegistryError("NOT_REGISTERED")
                    if persisted.get(rig_id) != entry:
                        raise SonyRegistryError("STALE_CAMERA_BINDING")
            self.reconcile(config)

    def get_for_rig(self, rig_id: int) -> CameraWorker | None:
        """Return the persistent worker for *rig_id*, if configured."""

        with self._lock:
            if rig_id in self._reconfiguring_rigs:
                return None
            return self._registry.get(rig_id)

    def is_sony_wifi_rig(self, rig_id):
        with self._lock:
            return is_sony_sdk(self._camera_entries.get(rig_id))

    def sony_test_photo(self, rig_id, mac, speed, *, trigger_busy):
        """One exclusive diagnostic on the currently bound physical camera.

        Keep the runtime ownership lock for the entire call: neither a new IPC
        lease nor reconciliation may replace the owner mid-diagnostic.
        """
        from backend.sony_sdk_client import normalize_mac
        from backend.sony_wifi_profile import shutter_code
        if type(rig_id) is not int or not 1 <= rig_id <= 4:
            raise ValueError("Invalid RIG")
        mac = normalize_mac(mac)
        shutter_code(speed)
        return self._sony_bound_diagnostic(rig_id, mac, lambda worker: worker.test_sony_photo(speed),
                                           trigger_busy=trigger_busy)

    def usb_maintenance(self, rig_id, binding, *, config_loader, trigger_busy):
        from backend.device_identity import identity_key
        from backend.generic_worker import BusyDeviceError
        from backend.runtime_interlock import TriggerActiveError
        if type(rig_id) is not int or not 1 <= rig_id <= 4 or not isinstance(binding, dict):
            raise ValueError("Invalid camera binding")
        if trigger_busy():
            raise TriggerActiveError("Trigger is running or starting")
        def perform():
            rig = next((r for r in config_loader().get("rigs", []) if r.get("rig_id") == rig_id), None)
            entry = (rig or {}).get("devices", {}).get("camera")
            owned = self._camera_entries.get(rig_id)
            key = identity_key(binding)
            if (not key or not entry or not owned or is_sony_sdk(entry)
                    or (rig_id != 1 and rig.get("enabled") is not True)
                    or self._ipc_server is not None
                    or entry.get("backend") != binding.get("backend")
                    or owned.get("backend") != binding.get("backend")
                    or identity_key(entry) != key or identity_key(owned) != key):
                raise ValueError("Camera identity mismatch")
            worker = self._registry.get(rig_id)
            if worker is None:
                raise BusyDeviceError("Camera unavailable")
            return worker.apply_eclipse_settings()
        if not self._configuration_lock.acquire(blocking=False):
            raise BusyDeviceError("Camera runtime is busy")
        try:
            return self.run_usb_optics_read(perform)
        finally:
            self._configuration_lock.release()

    def sony_maintenance(self, rig_id, mac, action, *, gps, config_loader, trigger_busy):
        from backend.sony_camera_maintenance import clock_reference, decorate_info
        from backend.sony_sdk_client import SonyBridgeError, normalize_mac
        mac = normalize_mac(mac)
        def perform(worker):
            rig = next((r for r in config_loader().get('rigs', []) if r.get('rig_id') == rig_id), None)
            entry = (rig or {}).get('devices', {}).get('camera')
            if not is_sony_sdk(entry) or sony_binding_mac(entry) != mac:
                raise SonyBridgeError('CAMERA_IDENTITY_MISMATCH')
            if action == 'apply':
                argument = "manual"
            elif action == 'sync':
                argument = clock_reference(gps())
            else:
                raise ValueError('Invalid Sony maintenance action')
            result = worker.sony_maintenance(action, argument)
            if isinstance(result.get("camera_info"), dict):
                result["camera_info"] = decorate_info(result["camera_info"], rig)
            return result
        return self._sony_bound_diagnostic(rig_id, mac, perform, trigger_busy=trigger_busy)

    def _sony_bound_diagnostic(self, rig_id, mac, callback, *, trigger_busy):
        from backend.generic_worker import BusyDeviceError
        from backend.runtime_interlock import TriggerActiveError
        from backend.sony_sdk_client import normalize_mac, SonyBridgeError
        if type(rig_id) is not int or not 1 <= rig_id <= 4:
            raise ValueError("Invalid RIG")
        mac = normalize_mac(mac)
        # Caller holds the Trigger admission guard; evaluate its state before
        # acquiring the camera ownership lock (Trigger -> camera lock order).
        if trigger_busy():
            raise TriggerActiveError("Trigger is running or starting")
        if not self._configuration_lock.acquire(blocking=False):
            raise BusyDeviceError("Camera runtime is busy")
        if not self._lock.acquire(blocking=False):
            self._configuration_lock.release()
            raise BusyDeviceError("Camera runtime is busy")
        try:
            self._guard_characterization_locked()
            self._guard_exclusive_mutation_locked()
            if self._ipc_session_ids or self._ipc_closing_session_ids:
                raise TriggerActiveError("Trigger or validation owns the camera runtime")
            self._guard_ipc_shutdown_locked()
            if self._ipc_server is not None:
                raise BusyDeviceError("Camera IPC owns the runtime")
            entry = self._camera_entries.get(rig_id)
            if not is_sony_sdk(entry) or sony_binding_mac(entry) != mac:
                raise SonyBridgeError("CAMERA_IDENTITY_MISMATCH")
            worker = self._registry.get(rig_id)
            if worker is None:
                raise SonyBridgeError("CAMERA_NOT_READY")
            return callback(worker)
        finally:
            self._lock.release()
            self._configuration_lock.release()

    def run_sony_optics_read(self, rig_id, mac, callback, *, trigger_busy):
        """One explicit SDK read and canonical optics update under owner admission."""
        return self._sony_bound_diagnostic(rig_id, mac, callback, trigger_busy=trigger_busy)

    def run_usb_optics_read(self, callback):
        from backend.generic_worker import BusyDeviceError
        with self._configuration_lock, self._lock:
            self._guard_characterization_locked()
            self._guard_exclusive_mutation_locked()
            if self._ipc_session_ids or self._ipc_closing_session_ids:
                raise BusyDeviceError("Camera IPC is active")
            self._guard_ipc_shutdown_locked()
            return callback()

    def persist_optics_update(self, config, persist):
        """Publish canonical optics without replacing any worker or leased plan."""
        from backend.generic_worker import BusyDeviceError
        with self._configuration_lock, self._lock:
            self._guard_characterization_locked()
            if self._ipc_session_ids or self._ipc_closing_session_ids:
                raise BusyDeviceError("Camera IPC is active")
            persist()
            if self._config is not None:
                updated = {r["rig_id"]: r for r in config.get("rigs", [])}
                for rig in self._config.get("rigs", []):
                    new = updated.get(rig.get("rig_id"))
                    if new is not None and rig.get("devices") == new.get("devices"):
                        rig["optics"] = deepcopy(new.get("optics", {}))

    def get_policy_config_for_rig(self, rig_id: int) -> dict | None:
        """Return a policy-only configuration snapshot for an active rig."""

        with self._lock:
            frozen = self._leased_policy_configs.get(rig_id)
            if frozen is not None:
                return deepcopy(frozen)

            if rig_id not in self._registry or self._config is None:
                return None

            for rig in self._config.get("rigs", []):
                if not isinstance(rig, dict) or rig.get("rig_id") != rig_id:
                    continue

                devices = rig.get("devices")
                camera = devices.get("camera") if isinstance(devices, dict) else None
                mount = devices.get("mount") if isinstance(devices, dict) else None
                optics = rig.get("optics")
                photo = rig.get("photo")
                eclipse = self._config.get("eclipse")
                reference_site = (
                    eclipse.get("reference_site")
                    if isinstance(eclipse, dict)
                    else None
                )
                return {
                    "eclipse": {
                        "reference_site": {
                            key: (
                                reference_site.get(key)
                                if isinstance(reference_site, dict)
                                else None
                            )
                            for key in ("lat", "lon")
                        }
                    },
                    "devices": {
                        "camera": {
                            key: camera.get(key) if isinstance(camera, dict) else None
                            for key in ("backend", "manufacturer", "model", "alias")
                        },
                        "mount": {
                            key: mount.get(key) if isinstance(mount, dict) else None
                            for key in ("control", "geometry", "tracking")
                        },
                    },
                    "optics": {
                        "focal_length_mm": (
                            optics.get("focal_length_mm")
                            if isinstance(optics, dict)
                            else None
                        )
                    },
                    "photo": {
                        **{
                            key: photo.get(key) if isinstance(photo, dict) else None
                            for key in (
                                "atmos_enabled",
                                "anti_trailing_enabled",
                                "motion_tolerance_px",
                                "iso_max",
                            )
                        },
                        "iso_compensation_enabled": (
                            photo.get("iso_compensation_enabled", True)
                            if isinstance(photo, dict)
                            else True
                        ),
                    },
                }
            return None

    def active_camera_rig_ids(self) -> tuple[int, ...]:
        """Return an ascending snapshot of active camera rig identifiers."""

        with self._lock:
            return tuple(sorted(set(self._registry) - self._reconfiguring_rigs))

    def open_ipc_session(self, rig_ids=None, *, sony_dry_run=False, sony_production=False,
                         sony_background=False, sony_recovery=False) -> CameraIpcSession:
        """Start IPC for an explicit subset of configured camera workers.

        Without ``rig_ids`` the historical behaviour is preserved and every
        configured camera worker is exposed. Trigger execution passes an
        explicit allowlist so disabled secondary RIGs remain Controls-only.
        """

        with self._lock:
            self._guard_characterization_locked()
            server = self._guard_ipc_shutdown_locked()
            available = set(self._registry)
            if not available:
                raise RuntimeError("cannot open camera IPC without active camera rigs")

            if rig_ids is None:
                allowed = tuple(sorted(available))
            else:
                try:
                    requested = tuple(rig_ids)
                except TypeError as exc:
                    raise ValueError("rig_ids must be iterable") from exc
                if any(
                    not isinstance(rig_id, int)
                    or isinstance(rig_id, bool)
                    or not 1 <= rig_id <= 4
                    for rig_id in requested
                ):
                    raise ValueError("rig_ids must contain integers from 1 to 4")
                allowed = tuple(sorted(set(requested)))
                if not allowed:
                    raise ValueError("rig_ids must not be empty")
                missing = set(allowed) - available
                if missing:
                    raise RuntimeError(
                        "camera worker unavailable for RIG(s): "
                        + ", ".join(str(rig_id) for rig_id in sorted(missing))
                    )

            if self._reconfiguring_rigs.intersection(allowed) or (rig_ids is None and self._reconfiguring_rigs):
                raise RuntimeError("camera worker reconfiguration is in progress for requested RIG(s)")

            # Only internal Trigger admission can arm a Sony lease, and only
            # for an explicit RIG scope. Generic portal IPC remains closed.
            sony_ids = tuple(r for r in allowed if is_sony_sdk(self._camera_entries.get(r)))
            if sony_recovery and (not sony_production or not sony_background or not sony_ids):
                raise ValueError("Deferred Sony recovery requires production admission")
            if sony_dry_run and sony_production:
                raise ValueError("Conflicting Sony lease modes")
            if sony_ids and ((sony_dry_run is not True and sony_production is not True) or rig_ids is None):
                raise RuntimeError("SONY_WIFI_PROFILE_REQUIRED")

            # Keep runtime-side ownership authoritative as well as the IPC
            # server's ownership. During close_ipc_session(), revoke_session()
            # may spend time cleaning prepared state after it has already
            # removed the server-side session. A new overlapping lease must not
            # enter during that cleanup window.
            requested_scope = (
                None
                if rig_ids is None
                else frozenset(allowed)
            )
            for active_scope in self._ipc_session_rigs.values():
                if requested_scope is None or active_scope is None:
                    raise RuntimeError(
                        "another camera IPC session already owns this camera scope"
                    )
                if requested_scope & active_scope:
                    raise RuntimeError(
                        "another camera IPC session already owns one of these RIGs"
                    )

            has_inflight_scope = getattr(server, "has_inflight_scope", None)
            if callable(has_inflight_scope) and has_inflight_scope(allowed):
                raise RuntimeError("previous camera IPC operation still in flight for requested RIG(s)")

            # Freeze the policy snapshot before creating or mutating any
            # IPC lease.  Policy materialization is pure in-memory work; if it
            # fails, admission must fail without leaving a server-side session
            # that the runtime never records.
            leased_ids = set(available) if rig_ids is None else set(allowed)
            frozen_policies: dict[int, dict] = {}
            for rig_id in leased_ids:
                policy = self.get_policy_config_for_rig(rig_id)
                if policy is not None:
                    frozen_policies[rig_id] = deepcopy(policy)

            if server is None:
                server = self._ipc_server_factory(
                    self,
                    clock=self._clock,
                    log_fn=self._log,
                )
                require_session = getattr(server, "require_active_session", None)
                if callable(require_session):
                    require_session()
                server.start()
                self._ipc_server = server

            session_id = secrets.token_urlsafe(24)
            self._leased_policy_configs.update(frozen_policies)
            self._ipc_session_ids.add(session_id)
            self._ipc_session_rigs[session_id] = requested_scope
            self._ipc_opening_session_ids.add(session_id)
            workers = {rig_id: self._registry[rig_id] for rig_id in sony_ids}

        armed = []
        try:
            # Scope reservation pins these workers; the per-RIG lock serializes
            # admission with a preflight already using that physical owner.
            with ExitStack() as locks:
                for rig_id in allowed:
                    locks.enter_context(self._rig_locks[rig_id])
                for rig_id in sony_ids:
                    worker = workers[rig_id]
                    armed.append(worker)
                    begin = worker.begin_sony_production if sony_production else worker.begin_sony_dry_run
                    options = ({"background": True} if sony_background else {})
                    if sony_recovery:
                        options["deferred"] = True
                    if begin("manual", str(self._sony_profile_directory), **options) is not True:
                        raise RuntimeError("SONY_LEASE_ADMISSION_FAILED")
                if rig_ids is None:
                    server.activate_session(session_id)
                else:
                    server.activate_session(session_id, allowed)
                stop_event_getter = getattr(server, "session_stop_event", None)
                stop_event = stop_event_getter(session_id) if callable(stop_event_getter) else None
                override_getter = getattr(server, "session_override_event", None)
                override_event = override_getter(session_id) if callable(override_getter) else None
                with self._lock:
                    self._ipc_opening_session_ids.discard(session_id)
        except BaseException as activation_exc:
            for worker in armed:
                try:
                    worker.end_sony_dry_run()
                except Exception as exc:
                    self._log(f"Sony lease admission cleanup failed: {exc}")
            with self._lock:
                self._ipc_opening_session_ids.discard(session_id)
                self._drop_session_locked(session_id, requested_scope)
                stop_server = self._reserve_last_server_stop_locked(server)
            if stop_server:
                try:
                    self._finish_reserved_server_stop(server)
                except BaseException as exc:
                    raise RuntimeError(
                        "camera IPC session activation failed and server "
                        f"cleanup did not complete: {type(exc).__name__}: {exc}"
                    ) from activation_exc
            raise

        return CameraIpcSession(socket_path=str(Path(server.socket_path).absolute()),
                                session_id=session_id, sony_production=bool(sony_ids and sony_production),
                                stop_event=stop_event, override_event=override_event)

    def _drop_session_locked(self, session_id, scope):
        self._ipc_session_ids.discard(session_id)
        self._ipc_session_rigs.pop(session_id, None)
        self._ipc_closing_session_ids.discard(session_id)
        if scope is None:
            self._leased_policy_configs.clear()
        else:
            for rig_id in scope:
                self._leased_policy_configs.pop(rig_id, None)

    def _reserve_last_server_stop_locked(self, server):
        # Reserve the transition before releasing the registry lock. Otherwise
        # a new disjoint lease can open in the gap before server.stop().
        if (self._ipc_server is server and not self._ipc_session_ids
                and self._ipc_stop_reserved is None):
            self._ipc_stop_reserved = server
            return True
        return False

    def _finish_reserved_server_stop(self, server):
        stopped = False
        try:
            stopped = _stop_ipc_server(server, timeout=2.0) is not False
            if not stopped:
                raise RuntimeError("camera IPC server shutdown did not drain active handlers")
        finally:
            with self._lock:
                if stopped and self._ipc_server is server:
                    self._ipc_server = None
                if self._ipc_stop_reserved is server:
                    self._ipc_stop_reserved = None

    def ipc_session_idle_since(self, session_id: str) -> float | None:
        """Nonblocking observation of a single admitted scheduler's IPC lease."""
        if not self._lock.acquire(blocking=False):
            return None
        try:
            if (session_id not in self._ipc_session_ids
                    or session_id in self._ipc_opening_session_ids
                    or session_id in self._ipc_closing_session_ids
                    or self._shutdown_in_progress):
                return None
            server = self._ipc_server
        finally:
            self._lock.release()
        observe = getattr(server, "session_idle_since", None)
        return observe(session_id) if callable(observe) else None

    def close_ipc_session(self, session_id: str) -> bool:
        """Revoke an IPC lease and stop the server after its final session."""

        # Keep the runtime lease registered until revoke_session() has finished
        # its best-effort prepared-token cleanup. The server removes its own
        # session before that cleanup runs, so dropping runtime ownership early
        # would let reconcile() replace the worker while stale prepared state is
        # still being discarded.
        with self._lock:
            if session_id not in self._ipc_session_ids or self._ipc_server is None:
                raise ValueError("camera IPC session is not active")
            if self._shutdown_in_progress:
                raise RuntimeError("camera runtime shutdown is in progress")
            if session_id in self._ipc_opening_session_ids:
                raise RuntimeError("camera IPC session admission is still in progress")
            if session_id in self._ipc_closing_session_ids:
                raise RuntimeError(
                    "camera IPC session close is already in progress"
                )
            self._ipc_closing_session_ids.add(session_id)
            server = self._ipc_server
            scope = self._ipc_session_rigs.get(session_id)

        revoke_error = None
        drained = False
        try:
            drained = server.revoke_session(session_id) is not False
        except BaseException as exc:
            revoke_error = exc

        # Revoke the SDK authorization only after server-side token cleanup.
        # Keep the RIG leased until this completes.
        for rig_id in scope or ():
            if is_sony_sdk(self._camera_entries.get(rig_id)):
                try:
                    self._registry[rig_id].end_sony_dry_run()
                except BaseException as exc:
                    revoke_error = revoke_error or exc

        with self._lock:
            self._drop_session_locked(session_id, scope)
            stop_server = self._reserve_last_server_stop_locked(server)

        stop_error = None
        if stop_server:
            try:
                self._finish_reserved_server_stop(server)
            except BaseException as exc:
                stop_error = exc

        if stop_error is not None:
            if revoke_error is not None:
                raise RuntimeError(
                    f"{stop_error}; session revoke also failed: {revoke_error}"
                ) from revoke_error
            raise stop_error

        if revoke_error is not None:
            raise revoke_error
        return drained

    def release_idle_workers(self) -> None:
        """Release camera USB ownership when no Trigger IPC lease exists.

        Characterization deliberately opens gphoto2 directly. Before doing so,
        the authoritative runtime must relinquish every persistent camera
        process. An active Trigger lease makes that unsafe and is rejected.
        """

        with self._configuration_lock, self._lock:
            self._guard_characterization_locked()
            self._guard_exclusive_mutation_locked()
            server = self._guard_ipc_shutdown_locked()
            if self._ipc_session_ids or self._ipc_closing_session_ids:
                raise RuntimeError(
                    "camera runtime cannot be released while a trigger IPC session is active"
                )
            if server is not None:
                raise RuntimeError(
                    "camera runtime cannot be released while camera IPC "
                    "ownership has not fully shut down"
                )

            workers = dict(self._registry)
            failures: dict[int, str] = {}
            for rig_id, worker in workers.items():
                stopped, detail = self._stop_owned_worker(worker, timeout=2.0)
                if not stopped:
                    failures[rig_id] = detail or "shutdown failed"

            # Remove only workers whose shutdown was confirmed.  A failed
            # worker may still own the USB device and must remain referenced so
            # characterization cannot open a second gphoto2 owner.
            self._registry = {
                rig_id: workers[rig_id]
                for rig_id in failures
            }
            self._camera_entries = {
                rig_id: deepcopy(self._camera_entries[rig_id])
                for rig_id in failures
                if rig_id in self._camera_entries
            }
            self._leased_policy_configs.clear()

            if failures:
                detail = "; ".join(
                    f"RIG {rig_id}: {failures[rig_id]}"
                    for rig_id in sorted(failures)
                )
                raise RuntimeError(
                    "camera runtime could not release USB ownership; "
                    f"direct camera access refused ({detail})"
                )

            self._config = None

    def shutdown(self) -> None:
        """Stop IPC and workers without forgetting surviving camera owners.

        Shutdown is retryable.  Workers whose bounded stop does not complete
        remain registered so a caller can retry cleanup and so ownership is
        never reported as released while a child may still hold the USB
        device.
        """

        with self._configuration_lock:
            with self._lock:
                if self._ipc_opening_session_ids or self._ipc_closing_session_ids or self._ipc_stop_reserved is not None:
                    raise RuntimeError("camera IPC admission or revocation is in progress")
                self._guard_exclusive_mutation_locked()
                self._shutdown_in_progress = True
            try:
                self._shutdown_owned_workers()
            finally:
                with self._lock:
                    self._shutdown_in_progress = False

    def _shutdown_owned_workers(self):
        with self._lock:
            if self._sony_characterization_cleanup_failed:
                self.release_sony_characterization(self._sony_characterization_owner)
            self._guard_characterization_locked()
            server = self._refresh_stopped_ipc_server_locked()
            workers = dict(self._registry)

        if server is not None:
            try:
                result = _stop_ipc_server(server, timeout=2.0)
            except Exception as exc:
                raise RuntimeError(
                    "camera runtime shutdown could not release ownership "
                    f"(IPC server: {type(exc).__name__}: {exc})"
                ) from exc
            if result is False:
                raise RuntimeError(
                    "camera runtime shutdown could not release ownership "
                    "(IPC server: active handlers did not drain)"
                )

            with self._lock:
                if self._ipc_server is server:
                    self._ipc_server = None
                    self._ipc_session_ids.clear()
                    self._ipc_session_rigs.clear()
                    self._ipc_closing_session_ids.clear()
                    self._leased_policy_configs.clear()

        worker_failures: dict[int, str] = {}
        for rig_id, worker in workers.items():
            stopped, detail = self._stop_owned_worker(worker, timeout=2.0)
            if not stopped:
                worker_failures[rig_id] = detail or "shutdown failed"

        with self._lock:
            # Remove only workers whose shutdown was confirmed.  Failed owners
            # remain authoritative and keep their binding metadata for retry.
            for rig_id, worker in workers.items():
                if rig_id in worker_failures:
                    continue
                if self._registry.get(rig_id) is worker:
                    self._registry.pop(rig_id, None)
                    self._camera_entries.pop(rig_id, None)

            if not self._registry:
                self._config = None

        failures = [
            f"RIG {rig_id}: {worker_failures[rig_id]}"
            for rig_id in sorted(worker_failures)
        ]
        if failures:
            raise RuntimeError(
                "camera runtime shutdown could not release ownership ("
                + "; ".join(failures)
                + ")"
            )


_camera_worker_runtime: CameraWorkerRuntime | None = None
_camera_worker_runtime_lock = threading.Lock()


def get_camera_worker_runtime(log_fn=print):
    """Return the authoritative camera runtime for this process role.

    The systemd runtime service owns the real CameraWorkerRuntime.  Portal
    processes opt into the RPC facade with SOLARTRIGGER_RUNTIME_CLIENT=1, which
    prevents Gunicorn restarts from ever creating a second USB camera owner.
    """

    from backend.runtime_rpc import (
        get_remote_camera_worker_runtime,
        runtime_client_enabled,
    )

    if runtime_client_enabled():
        return get_remote_camera_worker_runtime()

    global _camera_worker_runtime

    with _camera_worker_runtime_lock:
        if _camera_worker_runtime is None:
            _camera_worker_runtime = CameraWorkerRuntime(log_fn=log_fn)
        return _camera_worker_runtime


__all__ = [
    "CameraIpcSession",
    "CameraWorkerRuntime",
    "get_camera_worker_runtime",
]
