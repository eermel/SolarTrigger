"""Reusable supervised process boundary for non-camera hardware."""

from __future__ import annotations

import multiprocessing
import os
import signal
import sys
import threading
import time
from multiprocessing.connection import Connection
from typing import Any

from backend.generic_worker import (
    BusyDeviceError,
    ExpiredJobError,
    WorkerTimeoutError,
    WorkerUnavailableError,
)


READY_TIMEOUT_S = 10.0
KILL_GRACE_S = 0.5
IPC_EXIT_GRACE_S = 0.5
TRANSPORT_GRACE_S = 2.0
_PARENT_PROCESS_POLL_S = 0.25


def _watch_parent_process(expected_parent_pid: int) -> None:
    """Terminate this child when its supervising *process* disappears.

    Linux PR_SET_PDEATHSIG is intentionally not used here: its parent is the
    specific thread which created the process, so a short-lived Gunicorn
    background/request thread can kill an otherwise healthy hardware child
    when that thread exits.  getppid() instead follows the process parent.
    """

    expected = int(expected_parent_pid)

    while True:
        if os.getppid() != expected:
            try:
                os.kill(os.getpid(), signal.SIGTERM)
            except ProcessLookupError:
                pass
            return
        time.sleep(_PARENT_PROCESS_POLL_S)


def arm_parent_death_signal(expected_parent_pid: int | None) -> None:
    """Fail closed when the supervising process dies, not its creator thread.

    The historical function name is kept because mount/focuser child
    entrypoints already call it before constructing hardware services.
    """

    if expected_parent_pid is None or not sys.platform.startswith("linux"):
        return

    expected = int(expected_parent_pid)

    # Do not touch hardware if the spawning process already disappeared.
    if os.getppid() != expected:
        raise RuntimeError(
            "hardware worker supervisor disappeared before child admission"
        )

    watcher = threading.Thread(
        target=_watch_parent_process,
        args=(expected,),
        name="hardware-parent-process-guard",
        daemon=True,
    )
    watcher.start()

    # Close the small race between the admission check and watcher start.
    if os.getppid() != expected:
        raise RuntimeError(
            "hardware worker supervisor disappeared before child admission"
        )


class MotionStateUnknownError(RuntimeError):
    """Refuse new motion after an ambiguous timed-out motion command."""

    code = "MOTION_STATE_UNKNOWN"

    def __init__(
        self,
        device_kind: str,
        rig_id: int,
        attempted_operation: str,
        uncertain_operation: str | None,
    ) -> None:
        self.device_kind = str(device_kind)
        self.rig_id = int(rig_id)
        self.attempted_operation = str(attempted_operation)
        self.uncertain_operation = (
            None
            if uncertain_operation is None
            else str(uncertain_operation)
        )
        cause = (
            self.uncertain_operation
            or "a previous motion command"
        )
        super().__init__(
            f"{self.device_kind} motion state is unknown after "
            f"{cause}; refusing {self.attempted_operation} until "
            "an explicit STOP succeeds"
        )


def safe_send(conn: Connection, payload: dict[str, Any]) -> None:
    try:
        conn.send(payload)
    except (BrokenPipeError, EOFError, OSError):
        pass


def error_payload(exc: BaseException) -> dict[str, Any]:
    payload = {
        "kind": "error",
        "module": type(exc).__module__,
        "class": type(exc).__name__,
        "code": getattr(exc, "code", None),
        "message": str(exc),
    }

    # Preserve structured INDI information when present without importing
    # mount-specific code into this generic module.
    for name in ("command", "returncode", "stderr"):
        if hasattr(exc, name):
            payload[name] = getattr(exc, name)

    return payload


def serve_worker(
    conn: Connection,
    worker,
    *,
    allowed_operations: set[str] | frozenset[str],
) -> None:
    """Serve serialized calls for one already constructed device worker."""

    worker.start()
    safe_send(conn, {"kind": "ready"})

    try:
        while True:
            try:
                request = conn.recv()
            except (EOFError, OSError):
                break

            if not isinstance(request, dict):
                continue

            operation = request.get("operation")

            if operation == "__shutdown__":
                break

            if operation not in allowed_operations:
                safe_send(
                    conn,
                    error_payload(
                        RuntimeError(
                            f"unsupported device operation: {operation}"
                        )
                    ),
                )
                continue

            args = tuple(request.get("args", ()))
            kwargs = dict(request.get("kwargs", {}))

            try:
                method = getattr(worker, str(operation), None)

                if callable(method):
                    result = method(*args, **kwargs)
                else:
                    # Some service operations are intentionally not explicit
                    # worker methods (e.g. focuser active_step / set_mode).
                    result = worker._call(
                        str(operation),
                        *args,
                        **kwargs,
                    )

                safe_send(
                    conn,
                    {
                        "kind": "result",
                        "value": result,
                    },
                )

            except BaseException as exc:
                fatal = not isinstance(exc, Exception)
                payload = error_payload(exc)
                if fatal:
                    payload["fatal"] = True
                safe_send(conn, payload)
                if fatal:
                    break

    finally:
        try:
            worker.shutdown(timeout=0.25)
        except BaseException:
            pass
        try:
            conn.close()
        except OSError:
            pass


class SupervisedDeviceProcess:
    """Parent-side bounded process supervisor.

    A timed-out command is never replayed.  The failing child is killed, and
    only a later command may start a fresh generation.
    """

    def __init__(
        self,
        *,
        rig_id: int,
        device_kind: str,
        process_spec: dict[str, Any],
        process_target,
        call_timeout_s: float,
        log_fn=print,
    ) -> None:
        self.rig_id = int(rig_id)
        self.device_kind = str(device_kind)
        self._process_spec = dict(process_spec)
        self._process_target = process_target
        self._call_timeout_s = max(0.001, float(call_timeout_s))
        self._log = log_fn

        self._ctx = multiprocessing.get_context("spawn")
        self._process = None
        self._conn: Connection | None = None
        self._started = False
        self._generation = 0
        self._last_error: dict[str, Any] | None = None
        self._motion_state_unknown = False
        self._motion_state_unknown_operation: str | None = None
        self._lock = threading.RLock()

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
            # A killed generation is recoverable: next command creates a new
            # process. "healthy" therefore means the supervisor can continue.
            return self._started

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def last_error(self) -> dict[str, Any] | None:
        with self._lock:
            return (
                None
                if self._last_error is None
                else dict(self._last_error)
            )

    @property
    def motion_state_unknown(self) -> bool:
        with self._lock:
            return bool(self._motion_state_unknown)

    @property
    def motion_state_unknown_operation(self) -> str | None:
        with self._lock:
            return self._motion_state_unknown_operation

    def _mark_motion_state_unknown(self, operation: str) -> None:
        with self._lock:
            self._motion_state_unknown = True
            self._motion_state_unknown_operation = str(operation)

    def _clear_motion_state_unknown(self) -> None:
        with self._lock:
            self._motion_state_unknown = False
            self._motion_state_unknown_operation = None

    def _require_motion_state_known(self, operation: str) -> None:
        with self._lock:
            if not self._motion_state_unknown:
                return
            uncertain = self._motion_state_unknown_operation

        raise MotionStateUnknownError(
            self.device_kind,
            self.rig_id,
            operation,
            uncertain,
        )

    def _motion_call(self, operation: str, *args, **kwargs):
        """Run a motion-starting command with fail-closed timeout semantics."""

        self._require_motion_state_known(operation)

        try:
            return self.call(operation, *args, **kwargs)
        except (WorkerTimeoutError, WorkerUnavailableError):
            # The command may already have reached the physical controller.
            # Killing the Python child does not prove that motion stopped.
            self._mark_motion_state_unknown(operation)
            raise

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

    def shutdown(self, timeout: float | None = 2.0) -> bool:
        effective_timeout = (
            2.0
            if timeout is None
            else max(0.0, float(timeout))
        )

        with self._lock:
            self._started = False
            process = self._process
            conn = self._conn

            if process is None:
                self._close_connection_locked()
                return True

            if process.is_alive() and conn is not None:
                try:
                    conn.send(
                        {
                            "operation": "__shutdown__",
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

            # Never forget a child which survived terminate()+kill().
            # Retaining the process handle and leaving _started=False prevents
            # a second generation from being spawned on the same hardware.
            if stopped:
                self._process = None
            else:
                self._process = process
                self._record_error(
                    "DEVICE_UNAVAILABLE",
                    f"{self.device_kind} child survived forced termination",
                    "shutdown",
                )
            self._close_connection_locked()
            return stopped

    def call(self, operation: str, *args, **kwargs):
        with self._lock:
            self._ensure_process_locked()

            process = self._process
            conn = self._conn
            assert process is not None
            assert conn is not None

            try:
                conn.send(
                    {
                        "operation": operation,
                        "args": args,
                        "kwargs": kwargs,
                    }
                )
            except (BrokenPipeError, EOFError, OSError) as exc:
                message = self._transport_failure_locked(
                    process, operation, "IPC send failed",
                )
                raise WorkerUnavailableError(message) from exc

            response_timeout = (
                self._call_timeout_s + TRANSPORT_GRACE_S
            )
            deadline = time.monotonic() + response_timeout

            while time.monotonic() < deadline:
                if not process.is_alive():
                    diagnostics = self._process_diagnostics_locked(
                        process,
                        settle_s=0.0,
                    )
                    message = (
                        f"{self.device_kind} child exited during "
                        f"{operation} ({diagnostics})"
                    )
                    self._record_error(
                        "DEVICE_UNAVAILABLE",
                        message,
                        operation,
                    )
                    self._discard_dead_process_locked()
                    raise WorkerUnavailableError(message)

                remaining = max(
                    0.0,
                    deadline - time.monotonic(),
                )

                if not conn.poll(min(0.1, remaining)):
                    continue

                try:
                    response = conn.recv()
                except (EOFError, OSError) as exc:
                    message = self._transport_failure_locked(
                        process, operation, "IPC closed",
                    )
                    raise WorkerUnavailableError(message) from exc

                if not isinstance(response, dict):
                    continue

                kind = response.get("kind")

                if kind == "log":
                    self._emit_log(response.get("message"))
                    continue

                if kind == "result":
                    self._last_error = None
                    return response.get("value")

                if kind == "error":
                    self._raise_remote_error_locked(
                        operation,
                        response,
                    )

            message = (
                f"{self.device_kind} process for rig {self.rig_id} "
                f"timed out during {operation}"
            )
            self._record_error(
                "WORKER_TIMEOUT",
                message,
                operation,
            )
            self._kill_current_locked()

            raise WorkerTimeoutError(
                self.device_kind,
                self.rig_id,
                operation,
                response_timeout,
            )

    def _ensure_process_locked(self) -> None:
        if not self._started:
            raise WorkerUnavailableError(
                f"{self.device_kind} process worker for "
                f"rig {self.rig_id} is stopped"
            )

        if (
            self._process is not None
            and self._process.is_alive()
        ):
            return

        self._discard_dead_process_locked()

        parent_conn, child_conn = self._ctx.Pipe(duplex=True)

        process_spec = dict(self._process_spec)
        process_spec["_supervisor_pid"] = os.getpid()

        process = self._ctx.Process(
            target=self._process_target,
            args=(
                child_conn,
                process_spec,
                self._call_timeout_s,
            ),
            name=f"{self.device_kind}-rig-{self.rig_id}",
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
        # before any parent-side cleanup can fail so its handle is never lost.
        self._process = process
        self._conn = parent_conn
        self._generation += 1
        self._emit_log(
            f"{self.device_kind} child started "
            f"rig={self.rig_id} pid={process.pid} "
            f"supervisor_pid={os.getpid()} "
            f"generation={self._generation}"
        )
        try:
            child_conn.close()
        except OSError:
            pass

        deadline = time.monotonic() + READY_TIMEOUT_S

        while time.monotonic() < deadline:
            if not process.is_alive():
                diagnostics = self._process_diagnostics_locked(
                    process,
                    settle_s=0.0,
                )
                message = (
                    f"{self.device_kind} child exited during startup "
                    f"({diagnostics})"
                )
                self._record_error(
                    "DEVICE_UNAVAILABLE",
                    message,
                    "startup",
                )
                self._discard_dead_process_locked()
                raise WorkerUnavailableError(message)

            remaining = max(
                0.0,
                deadline - time.monotonic(),
            )

            if not parent_conn.poll(min(0.1, remaining)):
                continue

            try:
                response = parent_conn.recv()
            except (EOFError, OSError) as exc:
                message = self._transport_failure_locked(
                    process, "startup", "IPC closed",
                )
                raise WorkerUnavailableError(message) from exc

            if not isinstance(response, dict):
                continue

            if response.get("kind") == "log":
                self._emit_log(response.get("message"))
                continue

            if response.get("kind") == "ready":
                self._last_error = None
                return

            if response.get("kind") == "error":
                self._raise_remote_error_locked(
                    "startup",
                    response,
                )

        message = (
            f"{self.device_kind} child startup timed out"
        )
        self._record_error(
            "DEVICE_UNAVAILABLE",
            message,
            "startup",
        )
        self._kill_current_locked()
        raise WorkerUnavailableError(message)

    def _raise_remote_error_locked(
        self,
        operation: str,
        response: dict[str, Any],
    ) -> None:
        class_name = str(response.get("class") or "")
        code = response.get("code")
        message = str(
            response.get("message")
            or f"{self.device_kind} child error"
        )

        self._record_error(
            code or class_name or "REMOTE_ERROR",
            message,
            operation,
        )

        if response.get("fatal") is True:
            self._kill_current_locked()
            raise WorkerUnavailableError(
                f"{self.device_kind} child terminated during {operation}"
            )

        if code == "WORKER_TIMEOUT":
            self._kill_current_locked()
            raise WorkerTimeoutError(
                self.device_kind,
                self.rig_id,
                operation,
                self._call_timeout_s,
            )

        if code == "WORKER_UNAVAILABLE":
            self._kill_current_locked()
            raise WorkerUnavailableError(message)

        if code == "EXPIRED" or class_name == "ExpiredJobError":
            raise ExpiredJobError(message)

        if class_name == "BusyDeviceError":
            raise BusyDeviceError(message)

        mapped = self.remote_exception(response)
        if mapped is not None:
            raise mapped

        if class_name == "ValueError":
            raise ValueError(message)

        raise RuntimeError(message)

    def remote_exception(
        self,
        response: dict[str, Any],
    ) -> BaseException | None:
        """Subclass hook for device-specific structured errors."""

        return None

    def _record_error(
        self,
        code: str,
        message: str,
        operation: str,
    ) -> None:
        self._last_error = {
            "code": str(code),
            "message": str(message),
            "operation": str(operation),
        }

    def _emit_log(self, message) -> None:
        try:
            self._log(str(message))
        except Exception:
            pass

    def _transport_failure_locked(self, process, operation, description) -> str:
        """Reap a closed IPC owner before sampling its final diagnostics.

        EOF is not proof of process death: a child can close its connection
        before the multiprocessing interpreter finishes, or continue running
        with no IPC at all. Give a clean exit a bounded opportunity, then
        terminate/kill if needed. Never discard an owner that survives.
        """
        self._close_connection_locked()
        deadline = time.monotonic() + IPC_EXIT_GRACE_S
        while process.is_alive():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                process.join(timeout=remaining)
            except Exception:
                break
            # A sentinel can become readable just before exit status is
            # available. Bound the wait and avoid spinning on that race.
            if process.is_alive():
                time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))
        stopped = self._kill_current_locked()
        diagnostics = self._process_diagnostics_locked(process, settle_s=0.0)
        message = (
            f"{self.device_kind} child {description} "
            f"during {operation} ({diagnostics})"
        )
        if not stopped:
            message += "; child survived forced termination; respawn disabled"
        self._record_error("DEVICE_UNAVAILABLE", message, operation)
        return message

    def _process_diagnostics_locked(
        self,
        process=None,
        *,
        settle_s: float = 0.05,
    ) -> str:
        """Return bounded child diagnostics before its handle is discarded."""

        current = self._process if process is None else process
        if current is None:
            return (
                f"pid=None generation={self._generation} "
                "alive=False exitcode=None"
            )

        try:
            current.join(timeout=max(0.0, float(settle_s)))
        except BaseException:
            pass

        try:
            alive = bool(current.is_alive())
        except BaseException:
            alive = None

        try:
            exitcode = current.exitcode
        except BaseException:
            exitcode = None

        return (
            f"pid={getattr(current, 'pid', None)} "
            f"supervisor_pid={os.getpid()} "
            f"generation={self._generation} "
            f"alive={alive} exitcode={exitcode}"
        )

    def _terminate_process_locked(self, process) -> bool:
        if process.is_alive():
            try:
                process.terminate()
            except BaseException:
                pass
            try:
                process.join(KILL_GRACE_S)
            except BaseException:
                pass

        if process.is_alive():
            try:
                process.kill()
            except BaseException:
                pass
            try:
                process.join(KILL_GRACE_S)
            except BaseException:
                pass

        return not process.is_alive()

    def _kill_current_locked(self) -> bool:
        process = self._process

        stopped = True
        if process is not None:
            stopped = self._terminate_process_locked(process)

        if stopped:
            self._process = None
        else:
            # Fail closed: keep the surviving child authoritative and disable
            # automatic respawn.  The caller may still hold an ambiguous
            # physical motion state, so spawning another controller would be
            # unsafe.
            self._process = process
            self._started = False
            self._record_error(
                "DEVICE_UNAVAILABLE",
                f"{self.device_kind} child survived forced termination",
                "termination",
            )

        self._close_connection_locked()
        return stopped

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
