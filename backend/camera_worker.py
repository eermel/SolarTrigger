"""Persistent single-threaded owner for a camera service."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import TimeoutError as FutureTimeoutError
import time
from typing import Any

from backend.camera_timeout_policy import camera_operation_timeout_s
from backend.capture_control import capture_control_scope
from backend.generic_worker import (
    PRIORITY_DIAGNOSTIC,
    ExpiredJobError,
    PRIORITY_SEQUENCER,
    GenericWorker,
    WorkerTimeoutError,
)
from services.camera_service import CameraService
from backend.sony_worker_binding import is_sony_sdk
from services.sony_worker_service import SonyWorkerService


class CameraWorker:
    """Run all operations for one camera sequentially in its worker thread."""

    def __init__(
        self,
        rig_id: int,
        service_factory: Callable[[], CameraService] | None = None,
        log_fn=print,
        clock=None,
        shutdown_policy: str = "drain",
        max_queue_size: int | None = None,
        call_timeout_s: float = 30.0,
    ) -> None:
        self._clock = clock
        self._call_timeout_s = max(0.001, float(call_timeout_s))
        self._camera_entry: dict | None = None
        self._service_factory = service_factory or (
            lambda: SonyWorkerService(self._camera_entry, clock=clock, log_fn=log_fn)
            if is_sony_sdk(self._camera_entry)
            else CameraService(log_fn=log_fn, clock=clock, camera_identity=self._camera_entry)
        )
        self._service: CameraService | SonyWorkerService | None = None
        self._worker = GenericWorker(
            rig_id=rig_id,
            device_kind="camera",
            log_fn=log_fn,
            shutdown_policy=shutdown_policy,
            device_close=self._close_service,
            max_queue_size=max_queue_size,
        )

    @property
    def running(self) -> bool:
        return self._worker.running

    @property
    def healthy(self) -> bool:
        return self._worker.healthy

    def configure_camera(self, camera_entry: dict) -> None:
        """Bind this worker to one immutable camera configuration snapshot."""
        if self._service is not None:
            raise RuntimeError("camera worker is already initialized")
        self._camera_entry = dict(camera_entry)

    def start(self) -> None:
        # Eagerly start the persistent Sony monitor even before any operator
        # call. USB owners retain their historical lazy initialization.
        if not is_sony_sdk(self._camera_entry):
            self._worker.start()
            return
        self._ensure_service()
        try:
            self._worker.start()
        except BaseException:
            self._close_service()
            raise

    def stop(self, timeout: float | None = 2.0) -> bool:
        started = time.monotonic()
        stopped = self._worker.stop(timeout=timeout)
        if stopped and isinstance(self._service, SonyWorkerService):
            remaining = max(0.0, (2.0 if timeout is None else float(timeout)) - (time.monotonic() - started))
            return self._service.stop(remaining)
        return stopped

    def _ensure_service(self) -> CameraService | SonyWorkerService:
        if self._service is None:
            self._service = self._service_factory()
        return self._service

    def _close_service(self) -> None:
        if self._service is not None:
            self._service.close()

    def _wait_future(self, future, operation: str, timeout_s: float | None = None):
        timeout = (
            self._call_timeout_s
            if timeout_s is None
            else max(0.001, float(timeout_s))
        )
        try:
            return future.result(timeout=timeout)
        except FutureTimeoutError as exc:
            error = WorkerTimeoutError(
                "camera",
                self._worker.rig_id,
                operation,
                timeout,
            )
            self._worker.mark_unhealthy(str(error))
            raise error from exc

    def _call(
        self,
        method_name: str,
        *args,
        priority: int | None = None,
        worker_deadline: float | None = None,
        recover_connection: bool = False,
        reject_if_busy: bool = False,
        capture_control=None,
        **kwargs,
    ) -> Any:
        def invoke():
            service = self._ensure_service()

            try:
                if (
                    recover_connection
                    and not getattr(service, "connected", True)
                ):
                    recover = getattr(service, "recover_runtime_connection", None)
                    if callable(recover):
                        recover()
                    else:
                        service.connect()

                if worker_deadline is not None and time.monotonic() >= worker_deadline:
                    raise ExpiredJobError()
                method = getattr(service, method_name)
                with capture_control_scope(capture_control):
                    return method(*args, **kwargs)

            except ExpiredJobError:
                # A connection restored too late remains usable by future jobs.
                raise
            except Exception:
                if recover_connection:
                    invalidator = getattr(
                        service,
                        "invalidate_connection",
                        None,
                    )
                    if callable(invalidator):
                        try:
                            invalidator()
                        except Exception:
                            pass
                raise

        if priority is None:
            future = self._worker.submit(invoke)
        else:
            future = self._worker.submit_with_priority(
                priority,
                invoke,
                worker_deadline=worker_deadline,
                reject_if_busy=reject_if_busy,
            )
        timeout_s = camera_operation_timeout_s(
            method_name,
            args,
            kwargs,
            self._call_timeout_s,
        )
        if method_name == "init_settings" and is_sony_sdk(self._camera_entry):
            timeout_s = max(timeout_s, 125.0)
        return self._wait_future(
            future,
            method_name,
            timeout_s=timeout_s,
        )

    def _capture_deadline(self, deadline) -> float | None:
        """Convert an absolute UTC capture deadline once, before queueing."""
        if deadline is None:
            return None
        if self._clock is None:
            raise RuntimeError("execution clock is not configured")
        return time.monotonic() + self._clock.remaining(deadline)

    def connect(self):
        return self._call("connect")

    def clear_runtime_recovery_state(self):
        return self._call("clear_runtime_recovery_state")

    def begin_sony_characterization_validation(self, focus_mode, directory):
        return self._call("begin_sony_characterization_validation", focus_mode, directory)

    def sony_characterization_timings(self):
        return self._call("sony_characterization_timings")

    def begin_sony_production(self, focus_mode, directory):
        return self._call("begin_sony_production", focus_mode, directory)

    def begin_sony_dry_run(self, focus_mode, directory):
        return self._call("begin_sony_dry_run", focus_mode, directory)

    def end_sony_dry_run(self):
        return self._call("end_sony_dry_run")

    def init_settings(
        self,
        aperture=None,
        iso=None,
        image_format="RAW",
        white_balance="Daylight",
    ):
        return self._call(
            "init_settings",
            aperture=aperture,
            iso=iso,
            image_format=image_format,
            white_balance=white_balance,
            recover_connection=True,
        )

    def set_exposure_settings(self, aperture=None, iso=None):
        return self._call(
            "set_exposure_settings",
            aperture=aperture,
            iso=iso,
            recover_connection=True,
        )

    def apply_phase_settings(self, aperture=None, iso=None):
        return self._call(
            "apply_phase_settings",
            aperture=aperture,
            iso=iso,
            recover_connection=True,
        )

    def prepare_capture(self, intent, *, prefer_long=False):
        return self._call(
            "prepare_capture",
            intent,
            **({"prefer_long": True} if prefer_long else {}),
            priority=PRIORITY_SEQUENCER,
            recover_connection=True,
        )

    def trigger_prepared(
        self,
        prepared,
        deadline=None,
        *,
        monotonic_deadline=None,
        capture_control=None,
    ):
        if monotonic_deadline is None:
            monotonic_deadline = self._capture_deadline(deadline)
        return self._call(
            "trigger_prepared",
            prepared,
            capture_control=capture_control,
            deadline=deadline,
            monotonic_deadline=monotonic_deadline,
            priority=PRIORITY_SEQUENCER,
            worker_deadline=monotonic_deadline,
            recover_connection=True,
        )

    def shoot_speed_list(
        self,
        speeds,
        photo_num_start=0,
        deadline=None,
        monotonic_deadline=None,
        slowest_override_seconds=None,
    ):
        if monotonic_deadline is None:
            monotonic_deadline = self._capture_deadline(deadline)
        return self._call(
            "shoot_speed_list",
            speeds,
            photo_num_start=photo_num_start,
            deadline=deadline,
            monotonic_deadline=monotonic_deadline,
            slowest_override_seconds=slowest_override_seconds,
            priority=PRIORITY_SEQUENCER,
            worker_deadline=monotonic_deadline,
            recover_connection=True,
        )

    def preflight(self, required_state=None):
        return self._call(
            "preflight",
            required_state or {},
            priority=PRIORITY_SEQUENCER,
            recover_connection=True,
        )

    def get_parameter(self, parameter):
        return self._call(
            "get_parameter",
            parameter,
            priority=PRIORITY_SEQUENCER,
            recover_connection=True,
        )

    def set_parameter(self, parameter, value, fallback_parameter=None, *, worker_deadline=None, reject_if_busy=False):
        return self._call(
            "set_parameter",
            parameter,
            value,
            fallback_parameter=fallback_parameter,
            priority=PRIORITY_SEQUENCER,
            recover_connection=True,
            worker_deadline=worker_deadline,
            reject_if_busy=reject_if_busy,
        )

    def execute_photo(self, params, *, worker_deadline=None, reject_if_busy=False):
        return self._call(
            "execute_photo",
            params,
            priority=PRIORITY_SEQUENCER,
            recover_connection=True,
            worker_deadline=worker_deadline,
            reject_if_busy=reject_if_busy,
        )

    def get_battery_level(self):
        return self._call(
            "get_battery_level", priority=PRIORITY_DIAGNOSTIC
        )

    def apply_eclipse_settings(self):
        return self._call("apply_eclipse_settings", priority=PRIORITY_DIAGNOSTIC,
                          recover_connection=True, reject_if_busy=True)

    def read_lens_info(self):
        return self._call("read_lens_info", priority=PRIORITY_DIAGNOSTIC,
                          recover_connection=True, reject_if_busy=True)

    def read_info(self):
        # Diagnostic reads use the same recovery contract as Trigger SET/PHOTO
        # operations.  A failed libgphoto2 transaction invalidates the handle
        # before returning the error, so a later read can reconnect cleanly
        # instead of retaining a poisoned USB owner.
        return self._call(
            "read_info",
            priority=PRIORITY_DIAGNOSTIC,
            recover_connection=True,
            reject_if_busy=True,
        )

    def sync_datetime(self, ref):
        return self._call("sync_datetime", ref, recover_connection=True)

    def probe_info(self) -> dict[str, Any]:
        def probe():
            service = self._ensure_service()
            if is_sony_sdk(self._camera_entry):
                return service.probe_info()
            wake = getattr(service, "wake_state", None)
            if callable(wake):
                state = wake()
            else:
                if not service.connected:
                    service.connect()
                state = {}
            state = dict(state) if isinstance(state, dict) else {}
            battery = state.get("battery")
            if battery is not None:
                try:
                    battery = int(float(str(battery).rstrip("%")))
                except (TypeError, ValueError):
                    battery = None
            if battery is None:
                try:
                    battery = service.get_battery_level()
                except Exception:
                    battery = None
            return {
                "model": service.model or None,
                "plugin": getattr(service.plugin, "name", None),
                "battery": battery,
            }

        future = self._worker.submit_with_priority(
            PRIORITY_DIAGNOSTIC, probe, reject_if_busy=True
        )
        return self._wait_future(future, "probe_info")

    # Explicit dev-only operations. Not exposed to the runtime RPC or plan IPC.
    def prepare_sony_diagnostic(self, count, shutter_code):
        if not is_sony_sdk(self._camera_entry):
            raise ValueError("Sony SDK camera required")
        return self._call("prepare_sony_diagnostic", count, shutter_code,
                          priority=PRIORITY_DIAGNOSTIC, reject_if_busy=False)

    def fire_sony_diagnostic(self, prepared, *, deadline_ns):
        if not is_sony_sdk(self._camera_entry):
            raise ValueError("Sony SDK camera required")
        if type(deadline_ns) is not int or not 0 < deadline_ns < 2**64:
            raise ValueError("Invalid monotonic start deadline")
        return self._call("fire_sony_diagnostic", prepared, deadline_ns=deadline_ns,
                          worker_deadline=deadline_ns / 1e9,
                          priority=PRIORITY_DIAGNOSTIC, reject_if_busy=False)

    def discard_sony_diagnostic(self, prepared):
        if not is_sony_sdk(self._camera_entry):
            raise ValueError("Sony SDK camera required")
        return self._call("discard_sony_diagnostic", prepared,
                          priority=PRIORITY_DIAGNOSTIC, reject_if_busy=False)

    def test_photo(
        self,
        speeds,
        photo_num_start=0,
        deadline=None,
        slowest_override_seconds=None,
    ):
        return self._call(
            "shoot_speed_list",
            speeds,
            photo_num_start=photo_num_start,
            deadline=deadline,
            slowest_override_seconds=slowest_override_seconds,
        )

    def sony_maintenance(self, action, argument):
        if not is_sony_sdk(self._camera_entry):
            raise ValueError('Sony SDK camera required')
        return self._call('sony_maintenance', action, argument,
                          priority=PRIORITY_DIAGNOSTIC, reject_if_busy=True)

    def sony_characterization_plan(self, focus_mode=None):
        if not is_sony_sdk(self._camera_entry):
            raise ValueError('Sony SDK camera required')
        return self._call('sony_characterization_plan', focus_mode, priority=PRIORITY_DIAGNOSTIC,
                          reject_if_busy=True)

    def sony_characterization_sample(self, cell, identity):
        if not is_sony_sdk(self._camera_entry):
            raise ValueError('Sony SDK camera required')
        return self._call('sony_characterization_sample', cell, identity,
                          priority=PRIORITY_DIAGNOSTIC, reject_if_busy=True)

    def test_sony_photo(self, speed):
        if not is_sony_sdk(self._camera_entry):
            raise ValueError("Sony SDK camera required")
        return self._call("test_sony_photo", speed,
                          priority=PRIORITY_DIAGNOSTIC, reject_if_busy=True)

    def test_photo_fast(self, speed):
        """Fire one atomic PHOTO for the Camera-tab diagnostic button.

        This deliberately bypasses exposure/capture-mode SET operations.
        It is diagnostic work and must fail fast if the camera is already
        executing work or if higher-priority Trigger work is queued.  Never
        let a Camera-tab click sit in the worker queue and become a late
        exposure during an eclipse sequence.
        """
        return self._call(
            "execute_photo",
            {
                "shutter": str(speed),
                "expected_frames": 1,
            },
            priority=PRIORITY_DIAGNOSTIC,
            recover_connection=True,
            reject_if_busy=True,
        )

    def test_photo_diagnostic(
        self,
        speeds,
        photo_num_start=0,
        deadline=None,
        slowest_override_seconds=None,
    ):
        def shoot():
            service = self._ensure_service()
            if not service.connected:
                service.connect()
            return service.shoot_speed_list(
                speeds,
                photo_num_start=photo_num_start,
                deadline=deadline,
                slowest_override_seconds=slowest_override_seconds,
            )

        future = self._worker.submit_with_priority(
            PRIORITY_DIAGNOSTIC, shoot, reject_if_busy=True
        )
        return self._wait_future(future, "test_photo_diagnostic")
