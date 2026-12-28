"""Supervised process boundary for one physical camera.

The child process owns CameraWorker, CameraService and every camera/plugin
object.  If a low-level USB/PTP call hangs, the parent can terminate/kill the
entire child without blocking Flask or another RIG.

Timed-out commands are never retried automatically.  The following command
starts a fresh child process.
"""

from __future__ import annotations

import multiprocessing
import os
import secrets
import threading
import time
from contextlib import contextmanager, ExitStack
from datetime import datetime
from multiprocessing.connection import Connection
from typing import Any

from backend.camera_timeout_policy import camera_operation_timeout_s
from backend.capture_control import CaptureControl
from backend.camera_worker import CameraWorker
from backend.device_process_worker import arm_parent_death_signal
from backend.generic_worker import (
    BusyDeviceError,
    ExpiredJobError,
    WorkerTimeoutError,
    WorkerUnavailableError,
)
from backend.trigger_runtime import RuntimeClock
from plugins.camera.base import CaptureResult
from services.camera_service import PreparedCapture
from backend.sony_sdk_client import SonyBridgeError
from backend.sony_worker_binding import is_sony_sdk, sony_binding_mac


_READY_TIMEOUT_S = 10.0
_KILL_GRACE_S = 0.5
# Serialize only concurrent status snapshots, not hardware commands.
# The hardware/IPC lock itself always remains nonblocking for status.
_SONY_STATUS_LOCK_WAIT_S = 0.10


def _clock_snapshot(clock) -> dict[str, Any] | None:
    if clock is None:
        return None

    now = clock.now()
    return {
        "anchor_utc": now.isoformat(),
        "anchor_mono": time.monotonic(),
        "sim_mode": bool(getattr(clock, "sim_mode", False)),
        "speed": float(getattr(clock, "speed", 1.0)),
    }


def _restore_clock(spec: dict[str, Any] | None):
    if spec is None:
        return None

    clock = RuntimeClock()
    clock.sim_mode = bool(spec.get("sim_mode", False))
    clock.speed = float(spec.get("speed", 1.0))
    clock._anchor_mono = float(spec["anchor_mono"])
    clock._anchor_utc = datetime.fromisoformat(str(spec["anchor_utc"]))
    if clock.sim_mode:
        clock.virt_start = clock._anchor_utc
    return clock


def _safe_send(conn: Connection, payload: dict[str, Any]) -> None:
    try:
        conn.send(payload)
    except (BrokenPipeError, EOFError, OSError):
        pass


def _camera_process_bootstrap(
    process_target,
    conn: Connection,
    rig_id: int,
    camera_entry: dict[str, Any],
    clock_spec: dict[str, Any] | None,
    call_timeout_s: float,
    expected_parent_pid: int,
    capture_cancel=None,
) -> None:
    """Arm parent-death protection before any camera target touches hardware."""

    arm_parent_death_signal(expected_parent_pid)
    global _child_capture_cancel
    _child_capture_cancel = capture_cancel
    process_target(
        conn,
        rig_id,
        camera_entry,
        clock_spec,
        call_timeout_s,
    )


_child_capture_cancel = None

def _camera_process_main(
    conn: Connection,
    rig_id: int,
    camera_entry: dict[str, Any],
    clock_spec: dict[str, Any] | None,
    call_timeout_s: float,
    *, sony_qualification=False, focus_mode="operator", qualification_directory=None, timed_qualification=False,
) -> None:
    """Own the real CameraWorker and its hardware objects in the child."""

    prepared: dict[str, PreparedCapture] = {}
    diagnostic_prepared: tuple[str, PreparedCapture] | None = None

    send_lock = threading.Lock()

    def send(payload):
        with send_lock:
            _safe_send(conn, payload)

    def log(message) -> None:
        send(
            {
                "kind": "log",
                "message": str(message),
            },
        )

    clock = _restore_clock(clock_spec)
    service_factory = None
    if sony_qualification:
        # Only the explicit offline qualification tool supplies this process
        # target flag. It is not a camera binding field or runtime RPC option.
        if not is_sony_sdk(camera_entry):
            raise ValueError("Sony qualification requires a Sony SDK camera")
        from services.sony_worker_service import SonyWorkerService
        service_factory = lambda: SonyWorkerService(
            camera_entry, qualification=True, focus_mode=focus_mode, clock=clock,
            qualification_directory=qualification_directory, log_fn=log, timed=timed_qualification)
    worker = CameraWorker(
        rig_id=rig_id,
        clock=clock,
        service_factory=service_factory,
        log_fn=log,
        call_timeout_s=call_timeout_s,
    )
    worker.configure_camera(camera_entry)
    worker.start()

    send({"kind": "ready"})

    try:
        while True:
            try:
                request = conn.recv()
            except (EOFError, OSError):
                break

            if not isinstance(request, dict):
                continue

            operation = request.get("operation")
            if operation == "__stop__":
                break

            args = tuple(request.get("args", ()))
            kwargs = dict(request.get("kwargs", {}))

            try:
                if operation == "prepare_capture":
                    result = worker.prepare_capture(*args, **kwargs)

                    token_id = secrets.token_urlsafe(24)
                    prepared[token_id] = result

                    result = PreparedCapture(
                        token=token_id,
                        estimated_total_s=result.estimated_total_s,
                        exposures_s=result.exposures_s,
                        planned_count=result.planned_count,
                        plugin_name=result.plugin_name,
                        materialized=result.materialized,
                        prepare_lead_s=float(
                            getattr(result, "prepare_lead_s", 0.0) or 0.0
                        ),
                        target_time=getattr(result, "target_time", None),
                        watchdog_timeout_s=getattr(result, "watchdog_timeout_s", None),
                        totality_recovery=getattr(result, "totality_recovery", False),
                        long_first=getattr(result, "long_first", False),
                    )

                elif operation == "prepare_sony_diagnostic":
                    # At most one separate diagnostic token per child. A
                    # production token cannot be fired through this path.
                    diagnostic_prepared = None
                    real = worker.prepare_sony_diagnostic(*args, **kwargs)
                    token_id = secrets.token_urlsafe(24)
                    diagnostic_prepared = (token_id, real)
                    result = PreparedCapture(token=token_id,
                        estimated_total_s=real.estimated_total_s,
                        exposures_s=real.exposures_s, planned_count=real.planned_count,
                        plugin_name=real.plugin_name)

                elif operation in {"fire_sony_diagnostic", "discard_sony_diagnostic"}:
                    token_id = getattr(args[0], "token", None) if args else None
                    if diagnostic_prepared is None or token_id != diagnostic_prepared[0]:
                        if operation == "discard_sony_diagnostic":
                            result = False
                        else:
                            raise SonyBridgeError("STALE_PREPARATION")
                    else:
                        real = diagnostic_prepared[1]
                        diagnostic_prepared = None
                        if operation == "discard_sony_diagnostic":
                            result = worker.discard_sony_diagnostic(real)
                        else:
                            result = worker.fire_sony_diagnostic(real, *args[1:], **kwargs)

                elif operation == "trigger_prepared":
                    if not args:
                        raise WorkerUnavailableError(
                            "prepared capture token is missing"
                        )

                    proxy_prepared = args[0]
                    token_id = getattr(proxy_prepared, "token", None)

                    real_prepared = prepared.pop(str(token_id), None)
                    if real_prepared is None:
                        raise WorkerUnavailableError(
                            "prepared capture belongs to a previous "
                            "camera worker generation"
                        )

                    control = CaptureControl(
                        lambda: bool(_child_capture_cancel is not None and _child_capture_cancel.value),
                        lambda stage, index, budget: send({
                            "kind": "capture_progress", "stage": stage,
                            "index": index, "timeout_s": budget,
                        }),
                        # Unknown group timing must not shorten the historical
                        # whole-call allowance (e.g. legacy long exposures).
                        camera_operation_timeout_s("trigger_prepared",
                                                   (real_prepared,), kwargs, call_timeout_s),
                        report_frames=(lambda frames: send({
                            "kind": "capture_frames", "frames": frames,
                        })) if getattr(real_prepared, "totality_recovery", False) else None,
                    )
                    result = worker.trigger_prepared(
                        real_prepared,
                        *args[1:],
                        capture_control=control,
                        **kwargs,
                    )

                elif operation == "discard_prepared":
                    if not args:
                        raise WorkerUnavailableError(
                            "prepared capture token is missing"
                        )
                    proxy_prepared = args[0]
                    token_id = getattr(proxy_prepared, "token", None)
                    result = prepared.pop(str(token_id), None) is not None

                else:
                    method = getattr(worker, str(operation))
                    result = method(*args, **kwargs)

                send(
                    {
                        "kind": "result",
                        "value": result,
                    },
                )

            except BaseException as exc:
                fatal = not isinstance(exc, Exception)
                error_payload = {
                    "kind": "error",
                    "class": type(exc).__name__,
                    "code": getattr(exc, "code", None),
                    "message": str(exc),
                    "fatal": fatal,
                }

                observed_frames = getattr(exc, "observed_frames", None)
                expected_frames = getattr(exc, "expected_frames", None)

                if (
                    isinstance(observed_frames, int)
                    and not isinstance(observed_frames, bool)
                ):
                    error_payload["observed_frames"] = observed_frames

                if (
                    isinstance(expected_frames, int)
                    and not isinstance(expected_frames, bool)
                ):
                    error_payload["expected_frames"] = expected_frames

                send(error_payload)
                # Fatal/control-flow BaseException subclasses mean the child
                # generation is no longer trustworthy.  Do not keep serving
                # commands after reporting the failure to the parent.
                if fatal:
                    break

    finally:
        # Never allow graceful child cleanup to become another unbounded wait.
        try:
            worker.stop(timeout=0.25)
        except BaseException:
            pass
        try:
            conn.close()
        except OSError:
            pass


class ProcessCameraWorker:
    """Parent-side CameraWorker-compatible supervised process proxy."""

    _REMOTE_METHODS = frozenset(
        {
            "connect",
            "clear_runtime_recovery_state",
            "init_settings",
            "set_exposure_settings",
            "apply_phase_settings",
            "prepare_capture",
            "trigger_prepared",
            "discard_prepared",
            "shoot_speed_list",
            "preflight",
            "get_parameter",
            "set_parameter",
            "execute_photo",
            "get_battery_level",
            "read_info",
            "read_lens_info",
            "apply_eclipse_settings",
            "sync_datetime",
            "probe_info",
            "test_photo",
            "test_photo_fast",
            "test_sony_photo",
            "test_photo_diagnostic",
        }
    )

    def __init__(
        self,
        rig_id: int,
        service_factory=None,
        log_fn=print,
        clock=None,
        shutdown_policy: str = "drain",
        max_queue_size: int | None = None,
        call_timeout_s: float = 30.0,
        process_target=None,
    ) -> None:
        if service_factory is not None:
            raise ValueError(
                "ProcessCameraWorker reconstructs CameraService in the child; "
                "service_factory injection is not supported"
            )

        self.rig_id = int(rig_id)
        self._log = log_fn
        self._clock = clock
        self._call_timeout_s = max(0.001, float(call_timeout_s))
        self._transport_grace_s = 2.0
        self._camera_entry: dict[str, Any] | None = None

        self._ctx = multiprocessing.get_context("spawn")
        self._process_target = process_target or _camera_process_main

        self._process = None
        self._capture_cancel = None
        self._conn: Connection | None = None
        self._started = False
        self._lock = threading.RLock()
        self._generation = 0
        self._sony_status_lock = threading.Lock()
        self._sony_status_read_lock = threading.Lock()
        # Observability only: these immutable tuples do not grant admission.
        self._sony_status_reader = None
        self._active_ipc = None
        self._sony_last_observation = None
        self._last_failure: str | None = None
        self._sony_watchdog_stop: threading.Event | None = None
        self._sony_watchdog: threading.Thread | None = None
        # Parent-owned state survives a killed camera child generation.
        # It contains configuration only; PHOTO commands are never replayed.
        self._runtime_init_settings: dict[str, Any] | None = None
        self._prefer_long_totality = False
        # Trigger admission belongs to the persistent parent, not a child
        # generation. Only a granted lease may be restored by the watchdog.
        self._sony_run_lease = None
        self._sony_run_evidence = None
        self._sony_lease_generation = None
        self._sony_run_settings = None
        self._sony_initialized_generation = None
        self._sony_init_result = None
        self._sony_background = False
        self._sony_recovery_cancel = threading.Event()
        self._sony_recovery_cancel.set()
        self._sony_recovery_error = None

    @property
    def running(self) -> bool:
        with self._lock:
            return bool(
                self._process is not None
                and self._process.is_alive()
            )

    @property
    def healthy(self) -> bool:
        with self._lock:
            if not self._started:
                # A stopped worker is normally quiescent/healthy, except when
                # shutdown failed and a child process is still alive.
                return not (
                    self._process is not None
                    and self._process.is_alive()
                )
            if self._process is None:
                # A killed generation is recoverable on the next command.
                return True
            return self._process.is_alive()

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def configure_camera(self, camera_entry: dict) -> None:
        with self._lock:
            if self._process is not None:
                raise RuntimeError(
                    "camera process worker is already initialized"
                )
            self._camera_entry = dict(camera_entry)
            with self._sony_status_lock:
                self._sony_last_observation = None

    def start(self) -> None:
        with self._lock:
            self._started = True
            try:
                self._ensure_process_locked()
            except BaseException:
                self._started = False
                if self._process is not None:
                    self._kill_current_locked()
                raise
            if is_sony_sdk(self._camera_entry) and (
                self._sony_watchdog is None or not self._sony_watchdog.is_alive()
                or self._sony_watchdog_stop.is_set()
            ):
                stop = threading.Event()
                self._sony_watchdog_stop = stop
                self._sony_watchdog = threading.Thread(target=self._watch_sony_child,
                    args=(stop,), name=f"sony-worker-watchdog-r{self.rig_id}", daemon=True)
                try:
                    self._sony_watchdog.start()
                except BaseException:
                    stop.set()
                    self._started = False
                    self._kill_current_locked()
                    raise

    def _watch_sony_child(self, stop):
        """Restore a dead Sony child and any granted run configuration.

        Never resubmit the capture command that was lost.
        The native bridge independently watches its parent and locks the MAC.
        """
        backoff = 1.0
        while not stop.wait(backoff):
            if not self._lock.acquire(blocking=False):
                continue
            try:
                if stop.is_set() or not self._started:
                    return
                try:
                    if self._process is None or not self._process.is_alive():
                        self._ensure_process_locked(cancel_event=stop)
                    self._restore_sony_run_locked()
                    backoff = 1.0
                except Exception as exc:
                    # Physical readiness and qualification failures are not
                    # grounds to repeatedly kill a healthy camera process.
                    reason = f"{type(exc).__name__}: {exc}"
                    if reason != self._sony_recovery_error:
                        self._emit_log(f"SONY_RUN_RECOVERY_WAIT RIG {self.rig_id}: {reason}")
                    self._sony_recovery_error = reason
                    backoff = min(5.0, backoff * 2)
            finally:
                self._lock.release()

    def _restore_sony_run_locked(self):
        """One event-driven recovery attempt; never rearm a revoked lease.

        The worker's separate watchdog thread owns this potentially slow
        operation. Trigger calls fail fast while this thread owns the lock.
        A healthy admitted session does not generate any polling/SET traffic.
        """
        lease = self._sony_run_lease
        cancel = self._sony_recovery_cancel
        if lease is None or cancel.is_set():
            return
        rearm = self._sony_lease_generation != self._generation
        initialize = (self._sony_run_settings is not None and
                      self._sony_initialized_generation != self._generation)
        if not (rearm or initialize):
            return
        info = self._remote_call("read_info", _expected_generation=self._generation,
                                 _cancel_event=cancel)
        if not info.get("diagnostic_ready"):
            return
        if rearm:
            operation, args = lease
            if operation == "begin_sony_production":
                proof = (info.get("sony") or {}).get("production_qualification") or {}
                evidence = proof.get("evidence_digest")
                if proof.get("status") != "PASS" or not evidence:
                    raise SonyBridgeError("SONY_WIFI_QUALIFICATION_REQUIRED")
                if self._sony_run_evidence is not None and evidence != self._sony_run_evidence:
                    raise SonyBridgeError("SONY_WIFI_QUALIFICATION_REQUIRED")
                self._sony_run_evidence = evidence
            if self._remote_call(operation, *args, _expected_generation=self._generation,
                                 _cancel_event=cancel) is not True:
                raise SonyBridgeError("SONY_LEASE_ADMISSION_FAILED")
            self._sony_lease_generation = self._generation
        if initialize and not cancel.is_set():
            self._sony_init_result = self._remote_call(
                "init_settings", **self._sony_run_settings, _timeout_s=130.0,
                _expected_generation=self._generation, _cancel_event=cancel)
            self._sony_initialized_generation = self._generation
            self._emit_log(
                f"SONY_RUN_RECOVERED RIG {self.rig_id}; "
                "Camera initialized — ready for capture; future slots only"
            )
        self._sony_recovery_error = None

    def _forget_sony_run_locked(self):
        self._sony_recovery_cancel.set()
        self._sony_run_lease = None
        self._sony_run_evidence = None
        self._sony_lease_generation = None
        self._sony_run_settings = None
        self._sony_initialized_generation = None
        self._sony_init_result = None
        self._sony_background = False
        self._sony_recovery_error = None

    @contextmanager
    def _trigger_operation_lock(self):
        """Never wait behind slow recovery on an operational Sony lease."""
        background = self._sony_background
        if not self._lock.acquire(blocking=not background):
            raise BusyDeviceError(f"Sony RIG {self.rig_id} recovery in progress")
        try:
            if background and (self._sony_run_lease is None or
                               self._sony_recovery_cancel.is_set()):
                raise SonyBridgeError("SONY_WIFI_PROFILE_REQUIRED")
            yield
        finally:
            self._lock.release()

    def _sony_run_ready_locked(self):
        return (self._sony_run_lease is not None and
                not self._sony_recovery_cancel.is_set() and
                self._sony_lease_generation == self._generation and
                self._sony_initialized_generation == self._generation and
                self._process is not None and self._process.is_alive())

    def stop(self, timeout: float | None = 2.0) -> bool:
        self._sony_recovery_cancel.set()
        if self._sony_watchdog_stop is not None:
            self._sony_watchdog_stop.set()
        effective_timeout = 2.0 if timeout is None else max(
            0.0, float(timeout)
        )

        with self._lock:
            self._started = False
            # Explicit worker shutdown is a lifecycle boundary.  Watchdog
            # respawns use _kill_current_locked() and deliberately retain this
            # snapshot, but stop()/start() must never resurrect a previous run.
            self._runtime_init_settings = None
            self._forget_sony_run_locked()
            process = self._process
            conn = self._conn

            if process is None:
                self._close_connection_locked()
                return True

            if process.is_alive() and conn is not None:
                try:
                    conn.send(
                        {
                            "operation": "__stop__",
                            "args": (),
                            "kwargs": {},
                        }
                    )
                except (BrokenPipeError, EOFError, OSError):
                    pass

            process.join(effective_timeout)

            if process.is_alive():
                stopped = self._terminate_process_locked(process)
            else:
                stopped = True

            if stopped:
                self._process = None
            else:
                # Never lose the only reference to a camera child which
                # survived terminate()+kill().  Close its IPC channel so it
                # cannot receive more work and keep the worker fail-closed.
                self._last_failure = (
                    f"camera process for rig {self.rig_id} "
                    "survived shutdown termination"
                )
            self._close_connection_locked()
            return stopped

    def _ensure_process_locked(self, cancel_event=None) -> None:
        if not self._started:
            raise WorkerUnavailableError(
                f"camera process worker for rig {self.rig_id} is stopped"
            )

        if self._camera_entry is None:
            raise RuntimeError("camera configuration is not set")

        if self._process is not None and self._process.is_alive():
            return

        self._discard_dead_process_locked()

        # A lockless shared byte cannot strand a semaphore if a wedged
        # camera child is killed. One parent writes, one child reads.
        capture_cancel = self._ctx.RawValue("b", 0)
        parent_conn, child_conn = self._ctx.Pipe(duplex=True)

        process = self._ctx.Process(
            target=_camera_process_bootstrap,
            args=(
                self._process_target,
                child_conn,
                self.rig_id,
                dict(self._camera_entry),
                _clock_snapshot(self._clock),
                self._call_timeout_s,
                os.getpid(),
                capture_cancel,
            ),
            name=f"camera-rig-{self.rig_id}",
            daemon=True,
        )

        try:
            process.start()
        except BaseException:
            try:
                child_conn.close()
            except OSError:
                pass
            try:
                parent_conn.close()
            except OSError:
                pass
            raise

        # Process.start() is the ownership boundary. Publish the live child
        # immediately so no later parent-side cleanup can lose its handle.
        self._process = process
        self._conn = parent_conn
        self._capture_cancel = capture_cancel
        self._generation += 1
        try:
            child_conn.close()
        except OSError:
            pass

        deadline = time.monotonic() + _READY_TIMEOUT_S

        while time.monotonic() < deadline:
            if cancel_event is not None and cancel_event.is_set():
                self._kill_current_locked()
                raise WorkerUnavailableError("camera child restart cancelled")
            if not process.is_alive():
                self._last_failure = (
                    f"camera child exited during startup "
                    f"(exitcode={process.exitcode})"
                )
                self._discard_dead_process_locked()
                raise WorkerUnavailableError(self._last_failure)

            remaining = max(0.0, deadline - time.monotonic())
            if not parent_conn.poll(min(0.1, remaining)):
                continue

            try:
                message = parent_conn.recv()
            except (EOFError, OSError) as exc:
                self._discard_dead_process_locked()
                raise WorkerUnavailableError(
                    "camera child IPC closed during startup"
                ) from exc

            if not isinstance(message, dict):
                continue

            if message.get("kind") == "log":
                self._emit_log(message.get("message"))
                continue

            if message.get("kind") == "ready":
                self._last_failure = None
                restore = (
                    dict(self._runtime_init_settings)
                    if isinstance(self._runtime_init_settings, dict)
                    else None
                )
                if restore is not None:
                    try:
                        # Recreate invariants and re-prime direct profile writers
                        # before exposing the new generation. No PHOTO is replayed.
                        self._remote_call("init_settings", **restore)
                    except Exception as exc:
                        self._last_failure = (
                            f"camera child runtime-state restore failed: "
                            f"{type(exc).__name__}: {exc}"
                        )
                        self._kill_current_locked()
                        raise WorkerUnavailableError(self._last_failure) from exc
                return

        self._last_failure = "camera child startup timed out"
        self._kill_current_locked()
        raise WorkerUnavailableError(self._last_failure)

    @contextmanager
    def _trace_ipc_owner(self, operation):
        previous = self._active_ipc
        self._active_ipc = (threading.current_thread().name, operation, time.monotonic())
        try:
            yield
        finally:
            self._active_ipc = previous

    def _remote_call(
        self,
        operation: str,
        *args,
        _expected_generation: int | None = None,
        _timeout_s: float | None = None,
        _cancel_event=None,
        _capture_fences=(),
        **kwargs,
    ):
        with self._lock, self._trace_ipc_owner(operation), ExitStack() as cleanup:
            if _cancel_event is not None and _cancel_event.is_set():
                raise WorkerUnavailableError("Sony recovery cancelled")
            if _expected_generation is None:
                self._ensure_process_locked()
            else:
                process = self._process
                if (
                    self._generation != _expected_generation
                    or process is None
                    or not process.is_alive()
                    or self._conn is None
                ):
                    raise WorkerUnavailableError(
                        "prepared capture belongs to a previous "
                        "camera worker generation"
                    )

            process = self._process
            conn = self._conn
            assert process is not None
            assert conn is not None
            capture_cancel = getattr(self, "_capture_cancel", None) if operation == "trigger_prepared" else None
            if capture_cancel is not None:
                capture_cancel.value = 0
                def cancel_capture():
                    capture_cancel.value = 1
                for fence in _capture_fences:
                    watch = getattr(fence, "watch", None)
                    if callable(watch):
                        cleanup.callback(watch(cancel_capture))
                    elif fence.is_set():
                        cancel_capture()

            try:
                conn.send(
                    {
                        "operation": operation,
                        "args": args,
                        "kwargs": kwargs,
                    }
                )
            except (BrokenPipeError, EOFError, OSError) as exc:
                self._last_failure = (
                    f"camera child IPC send failed during {operation}"
                )
                self._kill_current_locked()
                raise WorkerUnavailableError(self._last_failure) from exc

            operation_timeout_s = (
                camera_operation_timeout_s(
                    operation,
                    args,
                    kwargs,
                    self._call_timeout_s,
                )
                if _timeout_s is None
                else max(0.001, float(_timeout_s))
            )
            response_timeout_s = (
                operation_timeout_s + self._transport_grace_s
            )
            hard_deadline = time.monotonic() + response_timeout_s
            group_deadline = None
            group_index = 0
            group_timeout_s = None
            active_group = False
            reported_frames = 0
            recovery_plan = args[0] if operation == "trigger_prepared" and args else None
            planned = getattr(recovery_plan, "planned_count", None)
            recoverable = getattr(recovery_plan, "totality_recovery", False) is True and type(planned) is int and planned > 0

            while time.monotonic() < min(hard_deadline, group_deadline or hard_deadline):
                # Compatibility with plain Event test doubles; production
                # lease fences update the byte immediately via subscription.
                if capture_cancel is not None and any(f.is_set() for f in _capture_fences):
                    capture_cancel.value = 1
                if _cancel_event is not None and _cancel_event.is_set():
                    self._kill_current_locked()
                    raise WorkerUnavailableError("Sony recovery cancelled")
                if not process.is_alive():
                    self._last_failure = (
                        f"camera child exited during {operation} "
                        f"(exitcode={process.exitcode})"
                    )
                    self._discard_dead_process_locked()
                    if recoverable:
                        self._emit_log(self._last_failure)
                        return CaptureResult(reported_frames, planned, "partial_failure")
                    raise WorkerUnavailableError(self._last_failure)

                remaining = max(0.0, min(hard_deadline, group_deadline or hard_deadline) - time.monotonic())
                if not conn.poll(min(0.1, remaining)):
                    continue

                try:
                    message = conn.recv()
                except (EOFError, OSError) as exc:
                    self._last_failure = (
                        f"camera child IPC closed during {operation}"
                    )
                    self._kill_current_locked()
                    if recoverable:
                        self._emit_log(self._last_failure)
                        return CaptureResult(reported_frames, planned, "partial_failure")
                    raise WorkerUnavailableError(
                        self._last_failure
                    ) from exc

                if not isinstance(message, dict):
                    continue

                kind = message.get("kind")

                if kind == "log":
                    self._emit_log(message.get("message"))
                    continue

                if kind == "capture_frames" and recoverable:
                    count = message.get("frames")
                    if group_index > 0 and type(count) is int and reported_frames <= count <= planned:
                        reported_frames = count
                    continue

                if kind == "capture_progress" and operation == "trigger_prepared":
                    # Only ordered group boundaries from this exact child
                    # may shorten the wait. Logs/duplicates cannot extend it.
                    index, stage = message.get("index"), message.get("stage")
                    budget = message.get("timeout_s")
                    if (stage == "begin" and not active_group and type(index) is int
                            and index == group_index + 1 and type(budget) in (int, float)
                            and 0 < budget < float("inf")):
                        group_index, active_group = index, True
                        group_timeout_s = budget + self._transport_grace_s
                        group_deadline = min(hard_deadline, time.monotonic() + group_timeout_s)
                    elif stage == "end" and active_group and type(index) is int and index == group_index:
                        active_group, group_deadline, group_timeout_s = False, None, None
                    continue

                if kind == "result":
                    return message.get("value")

                if kind == "error":
                    try:
                        self._raise_remote_error_locked(operation, message)
                    except (WorkerTimeoutError, WorkerUnavailableError) as exc:
                        if recoverable:
                            self._emit_log(f"TOTALITY_CAMERA_PROCESS_FAILED: {type(exc).__name__}; no replay")
                            return CaptureResult(reported_frames, planned, "partial_failure")
                        raise
                    except SonyBridgeError as exc:
                        from backend.sony_wifi_execution import _RECOVERABLE_SESSION_ERRORS
                        if recoverable and exc.code in _RECOVERABLE_SESSION_ERRORS:
                            self._emit_log(f"TOTALITY_SONY_SESSION_FAILED code={exc.code}; no replay")
                            return CaptureResult(reported_frames, planned, "partial_failure")
                        raise

            # Parent watchdog: the child did not even return its own worker
            # timeout.  Kill it.  The command is NOT replayed.
            self._last_failure = (
                f"camera process for rig {self.rig_id} timed out during "
                f"{operation}" + (f" atomic group {group_index}" if active_group else "")
            )
            self._kill_current_locked()
            if recoverable:
                self._emit_log(self._last_failure)
                return CaptureResult(reported_frames, planned, "partial_failure")
            raise WorkerTimeoutError(
                "camera",
                self.rig_id,
                f"{operation} atomic group {group_index}" if active_group else operation,
                min(response_timeout_s, group_timeout_s) if active_group else response_timeout_s,
            )

    def _raise_remote_error_locked(
        self,
        operation: str,
        message: dict[str, Any],
    ) -> None:
        code = message.get("code")
        class_name = str(message.get("class") or "")
        text = str(message.get("message") or "camera child error")

        if message.get("fatal") is True:
            self._last_failure = (
                f"camera child fatal {class_name or 'BaseException'} "
                f"during {operation}: {text}"
            )
            self._kill_current_locked()
            raise WorkerUnavailableError(self._last_failure)

        if code == "WORKER_TIMEOUT":
            # The child GenericWorker timed out while its hardware thread may
            # still be blocked.  Kill the entire process immediately.
            self._last_failure = text
            self._kill_current_locked()
            raise WorkerTimeoutError(
                "camera",
                self.rig_id,
                operation,
                self._call_timeout_s,
            )

        if code == "WORKER_UNAVAILABLE":
            self._last_failure = text
            self._kill_current_locked()
            raise WorkerUnavailableError(text)

        if code == "EXPIRED" or class_name == "ExpiredJobError":
            raise ExpiredJobError(text)

        if class_name == "BusyDeviceError":
            raise BusyDeviceError(text)

        if class_name == "SonyBridgeError" and isinstance(code, str):
            raise SonyBridgeError(code)

        raise RuntimeError(
            f"camera child {class_name or 'error'}: {text}"
        )

    def _emit_log(self, message) -> None:
        try:
            self._log(str(message))
        except Exception:
            pass

    def _terminate_process_locked(self, process) -> bool:
        if process.is_alive():
            try:
                process.terminate()
                process.join(_KILL_GRACE_S)
            except Exception:
                pass

        if process.is_alive():
            try:
                process.kill()
                process.join(_KILL_GRACE_S)
            except Exception:
                pass

        return not process.is_alive()

    def _kill_current_locked(self) -> None:
        process = self._process
        stopped = True
        if process is not None:
            stopped = self._terminate_process_locked(process)

        if stopped:
            self._process = None
        else:
            # The generation is unusable but still exists. Retain the process
            # handle so shutdown can retry; prevent automatic reuse/restart.
            self._started = False
            self._last_failure = (
                f"camera process for rig {self.rig_id} "
                "survived forced termination"
            )
        self._close_connection_locked()

    def _discard_dead_process_locked(self) -> None:
        process = self._process
        if process is not None:
            try:
                process.join(timeout=0)
            except Exception:
                pass
        self._process = None
        self._close_connection_locked()

    def _close_connection_locked(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def clear_runtime_recovery_state(self) -> None:
        """Forget parent and child Trigger state without respawning a child.

        Session teardown must not carry the previous run's initialization into
        the next run.  Clear the parent snapshot first so even a hung/dead child
        cannot resurrect it.  If the current child is responsive, clear its
        CameraService cache as well; a timeout makes that generation
        disposable rather than blocking session teardown indefinitely.
        """
        self._sony_recovery_cancel.set()
        with self._lock:
            self._forget_sony_run_locked()
            self._runtime_init_settings = None
            self._prefer_long_totality = False
            process = self._process
            if (
                not self._started
                or process is None
                or not process.is_alive()
                or self._conn is None
            ):
                return
            self._remote_call(
                "clear_runtime_recovery_state",
                _timeout_s=0.5,
            )

    def begin_sony_characterization_validation(self, focus_mode, directory, *, generation):
        with self._lock:
            self._runtime_init_settings = None
            return self._remote_call("begin_sony_characterization_validation", focus_mode, directory,
                                     _expected_generation=generation)

    def sony_characterization_timings(self, *, generation):
        with self._lock:
            return self._remote_call("sony_characterization_timings", _expected_generation=generation)

    def _begin_sony_run(self, operation, focus_mode, directory, *, background=False,
                        deferred=False):
        with self._lock:
            self._runtime_init_settings = None
            self._forget_sony_run_locked()
            args = (focus_mode, directory)
            if not deferred:
                result = self._remote_call(operation, *args)
                if result is not True:
                    return result
                self._sony_lease_generation = self._generation
                if operation == "begin_sony_production":
                    info = self._remote_call("read_info", _expected_generation=self._generation)
                    proof = (info.get("sony") or {}).get("production_qualification") or {}
                    if proof.get("status") != "PASS" or not proof.get("evidence_digest"):
                        self._remote_call("end_sony_dry_run", _expected_generation=self._generation)
                        raise SonyBridgeError("SONY_WIFI_QUALIFICATION_REQUIRED")
                    self._sony_run_evidence = proof["evidence_digest"]
            self._sony_run_lease = (operation, args)
            self._sony_background = background or deferred
            self._sony_recovery_cancel = threading.Event()
            return True

    def begin_sony_production(self, focus_mode, directory, *, background=False, deferred=False):
        return self._begin_sony_run("begin_sony_production", focus_mode, directory,
                                    background=background, deferred=deferred)

    def begin_sony_dry_run(self, focus_mode, directory, *, background=False):
        return self._begin_sony_run("begin_sony_dry_run", focus_mode, directory, background=background)

    def end_sony_dry_run(self):
        self._sony_recovery_cancel.set()
        with self._lock:
            self._forget_sony_run_locked()
            self._runtime_init_settings = None
            if self._process is None or not self._process.is_alive() or self._conn is None:
                return True  # authorization died with the worker
            try:
                return self._remote_call("end_sony_dry_run", _expected_generation=self._generation)
            except Exception:
                self._kill_current_locked()
                raise

    def init_settings(
        self,
        aperture=None,
        iso=None,
        image_format="RAW",
        white_balance="Daylight",
    ):
        settings = {
            "aperture": aperture,
            "iso": iso,
            "image_format": image_format,
            "white_balance": white_balance,
        }
        with self._trigger_operation_lock():
            if self._sony_background:
                if image_format != "RAW" or white_balance != "Daylight":
                    raise ValueError("Sony qualification requires RAW and Daylight")
                if self._sony_run_ready_locked():
                    # A recovered session may have initialized using the last
                    # phase. Apply the current phase intent before allowing SET.
                    if self._sony_run_settings != settings:
                        self.apply_phase_settings(aperture=aperture, iso=iso)
                    return self._sony_init_result
                self._sony_run_settings = settings
                raise BusyDeviceError(f"Sony RIG {self.rig_id} initialization pending")
            # Explicit initialization begins a new authoritative state. Avoid
            # restoring an older run before applying the new settings.
            previous = self._runtime_init_settings
            self._runtime_init_settings = None
            try:
                result = self._remote_call("init_settings", **settings, **(
                    {"_timeout_s": 130.0} if is_sony_sdk(self._camera_entry) else {}))
            except Exception:
                self._runtime_init_settings = previous
                raise
            self._runtime_init_settings = None if is_sony_sdk(self._camera_entry) else dict(settings)
            if self._sony_run_lease is not None:
                self._sony_run_settings = dict(settings)
                self._sony_initialized_generation = self._generation
                self._sony_init_result = result
            return result

    def apply_phase_settings(self, aperture=None, iso=None):
        with self._trigger_operation_lock():
            if self._sony_background and not self._sony_run_ready_locked():
                raise BusyDeviceError(f"Sony RIG {self.rig_id} recovery pending")
            try:
                result = self._remote_call(
                    "apply_phase_settings", aperture=aperture, iso=iso,
                    **({"_expected_generation": self._generation} if self._sony_background else {}))
            except Exception:
                self._sony_initialized_generation = None
                raise
            for settings in (self._runtime_init_settings, self._sony_run_settings):
                if isinstance(settings, dict):
                    if aperture is not None:
                        settings["aperture"] = aperture
                    if iso is not None:
                        settings["iso"] = iso
            return result

    def prepare_capture(self, *args, **kwargs):
        # Bind the opaque child token to the exact process generation which
        # created it. Keep the lock across the RPC return and annotation so a
        # concurrent caller cannot respawn the child and make us stamp the
        # token with the wrong generation.
        with self._trigger_operation_lock():
            if self._sony_background and not self._sony_run_ready_locked():
                raise BusyDeviceError(f"Sony RIG {self.rig_id} recovery pending")
            intent = args[0] if args else kwargs.get("intent")
            if (getattr(self, "_prefer_long_totality", False)
                    and getattr(intent, "phase", None) == "totality"):
                kwargs["prefer_long"] = True
            try:
                prepared = self._remote_call("prepare_capture", *args, **kwargs,
                    **({"_expected_generation": self._generation} if self._sony_background else {}))
            except Exception:
                self._sony_initialized_generation = None
                raise
            if getattr(prepared, "long_first", False) is True:
                self._emit_log("TOTALITY_LONG_FIRST: fresh bracket after previous failure")
            try:
                setattr(prepared, "_process_worker_generation", self._generation)
            except Exception:
                pass
            return prepared

    def _diagnostic_remote_call(self, operation: str, *args, **kwargs):
        """Fail fast before crossing the process boundary when camera is busy.

        The parent proxy serializes complete IPC round trips with _lock.
        Child-side GenericWorker.reject_if_busy therefore cannot help a second
        caller while another parent request already owns that lock. Diagnostic
        UI work must never wait behind real-time camera work.
        """
        if not self._lock.acquire(blocking=False):
            raise BusyDeviceError(
                f"camera worker for rig {self.rig_id} is busy"
            )
        try:
            result = self._remote_call(operation, *args, **kwargs)
            if operation in {"read_info", "probe_info"} and is_sony_sdk(self._camera_entry):
                result = self._remember_sony_observation(result)
            return result
        finally:
            self._lock.release()

    def _remember_sony_observation(self, info):
        """Keep only the last runtime-issued timestamp across child restarts."""
        mac = sony_binding_mac(self._camera_entry)
        if not isinstance(info, dict) or not isinstance(info.get("sony"), dict):
            return info
        view = info["sony"]
        if view.get("mac_address") != mac:
            return info
        with self._sony_status_lock:
            if view.get("observed_at_utc") is not None:
                self._sony_last_observation = (mac, view["observed_at_utc"])
            elif self._sony_last_observation and self._sony_last_observation[0] == mac:
                view["observed_at_utc"] = self._sony_last_observation[1]
                view["information_stale"] = True
                info["observed_at_utc"] = view["observed_at_utc"]
                info["diagnostic_ready"] = False
                info["production_ready"] = False
        return info

    def sony_status(self):
        """Bounded lock admission for a read-only status snapshot.

        Lock contention is not evidence that the physical camera disconnected.
        Never return cached READY or authorize capture when the lock is busy.
        """
        if not is_sony_sdk(self._camera_entry):
            raise ValueError("Sony SDK camera required")
        if not self._sony_status_read_lock.acquire(timeout=_SONY_STATUS_LOCK_WAIT_S):
            return self._sony_status_unavailable(busy=True, source="STATUS_READ_LOCK",
                                                 owner=self._sony_status_reader)
        self._sony_status_reader = (threading.current_thread().name, "sony_status", time.monotonic())
        try:
            if not self._lock.acquire(blocking=False):
                return self._sony_status_unavailable(busy=True, source="PARENT_IPC_LOCK",
                                                     owner=self._active_ipc)
            try:
                return self.read_info()
            except BusyDeviceError:
                return self._sony_status_unavailable(busy=True, source="CHILD_WORKER")
            except Exception:
                return self._sony_status_unavailable(busy=False)
            finally:
                self._lock.release()
        finally:
            self._sony_status_reader = None
            self._sony_status_read_lock.release()

    def _sony_status_unavailable(self, *, busy, source=None, owner=None):
        mac = sony_binding_mac(self._camera_entry)
        with self._sony_status_lock:
            previous = self._sony_last_observation
        timestamp = previous[1] if previous and previous[0] == mac else None
        info = {"connected": None if busy else False,
                "diagnostic_ready": False, "production_ready": False,
                "observed_at_utc": timestamp,
                "sony": {"mac_address": mac, "state": "BUSY" if busy else "UNAVAILABLE",
                         "error": "CAMERA_BUSY" if busy else "CAMERA_STATUS_UNAVAILABLE",
                         "observed_at_utc": timestamp, "information_stale": True}}
        if busy:
            info["sony"]["busy_source"] = source
            if owner is not None:
                thread, operation, since = owner
                info["sony"].update(busy_owner_thread=thread, busy_owner_operation=operation,
                                    busy_elapsed_ms=round(max(0, time.monotonic()-since)*1000, 1))
        return info

    def apply_eclipse_settings(self):
        return self._diagnostic_remote_call("apply_eclipse_settings")

    def read_lens_info(self):
        return self._diagnostic_remote_call("read_lens_info")

    def read_info(self):
        return self._diagnostic_remote_call("read_info")

    def probe_info(self):
        return self._diagnostic_remote_call("probe_info")

    def sony_maintenance(self, action, argument):
        return self._diagnostic_remote_call('sony_maintenance', action, argument)

    def sony_characterization_plan(self, focus_mode=None):
        return self._diagnostic_remote_call('sony_characterization_plan', focus_mode)

    def sony_characterization_sample(self, cell, identity, *, generation):
        if not self._lock.acquire(blocking=False):
            raise BusyDeviceError('Camera worker busy')
        try:
            return self._remote_call('sony_characterization_sample', cell, identity,
                                     _expected_generation=generation)
        finally:
            self._lock.release()

    def test_sony_photo(self, speed):
        if not is_sony_sdk(self._camera_entry):
            raise ValueError("Sony SDK camera required")
        return self._diagnostic_remote_call("test_sony_photo", speed)

    def test_photo_fast(self, speed):
        return self._diagnostic_remote_call("test_photo_fast", speed)

    def test_photo_diagnostic(self, *args, **kwargs):
        return self._diagnostic_remote_call(
            "test_photo_diagnostic",
            *args,
            **kwargs,
        )

    # Internal development API only; not admitted by either public RPC.
    def prepare_sony_diagnostic(self, count, shutter_code):
        if not self._lock.acquire(blocking=False):
            raise BusyDeviceError(f"camera worker for rig {self.rig_id} is busy")
        try:
            prepared = self._remote_call("prepare_sony_diagnostic", count, shutter_code)
            prepared._process_worker_generation = self._generation
            return prepared
        finally:
            self._lock.release()

    def _sony_prepared_call(self, operation, prepared, **kwargs):
        generation = getattr(prepared, "_process_worker_generation", None)
        if type(generation) is not int:
            raise SonyBridgeError("STALE_PREPARATION")
        if not self._lock.acquire(blocking=False):
            raise BusyDeviceError(f"camera worker for rig {self.rig_id} is busy")
        try:
            return self._remote_call(operation, prepared, _expected_generation=generation, **kwargs)
        finally:
            self._lock.release()

    def fire_sony_diagnostic(self, prepared, *, deadline_ns):
        return self._sony_prepared_call("fire_sony_diagnostic", prepared, deadline_ns=deadline_ns)

    def discard_sony_diagnostic(self, prepared):
        return self._sony_prepared_call("discard_sony_diagnostic", prepared)

    supports_capture_fences = True

    def trigger_prepared(self, prepared, *args, capture_fences=(), **kwargs):
        with self._trigger_operation_lock():
            expected_generation = getattr(prepared, "_process_worker_generation", None)
            if self._sony_background and (not self._sony_run_ready_locked() or
                                         expected_generation != self._generation):
                raise WorkerUnavailableError("prepared capture belongs to an unavailable Sony generation")
            extra = ({"_expected_generation": expected_generation}
                     if isinstance(expected_generation, int) and not isinstance(expected_generation, bool) else {})
            # Keep the legacy call shape when no lease fence was supplied.
            # Real STOP/override fences must still reach the process owner.
            if capture_fences:
                extra["_capture_fences"] = capture_fences
            eligible = getattr(prepared, "totality_recovery", False) is True
            try:
                result = self._remote_call("trigger_prepared", prepared, *args, **kwargs, **extra)
            except Exception:
                if eligible:
                    self._prefer_long_totality = not prepared.long_first
                if expected_generation == self._generation:
                    self._sony_initialized_generation = None
                raise
            if eligible:
                failed = getattr(result, "detail", "") == "partial_failure"
                self._prefer_long_totality = failed and not prepared.long_first
                if failed and getattr(result, "recovery_required", True):
                    self._sony_initialized_generation = None
            return result

    def discard_prepared(self, prepared, *args, **kwargs):
        # Cleanup must never resurrect a camera child just to discard opaque
        # prepared state that belonged to an older generation.  Reusing the
        # normal dynamic proxy here could respawn a healthy child, send it the
        # stale token, then kill that new generation when it correctly reports
        # WORKER_UNAVAILABLE.
        try:
            with self._trigger_operation_lock():
                expected_generation = getattr(
                    prepared,
                    "_process_worker_generation",
                    None,
                )
                if (
                    isinstance(expected_generation, int)
                    and not isinstance(expected_generation, bool)
                ):
                    return self._remote_call(
                        "discard_prepared",
                        prepared,
                        *args,
                        _expected_generation=expected_generation,
                        **kwargs,
                    )
                return self._remote_call("discard_prepared", prepared, *args, **kwargs)

        except BusyDeviceError:
            return False

    def __getattr__(self, name: str):
        if name not in self._REMOTE_METHODS:
            raise AttributeError(name)

        def remote(*args, **kwargs):
            return self._remote_call(name, *args, **kwargs)

        return remote


__all__ = [
    "ProcessCameraWorker",
]
