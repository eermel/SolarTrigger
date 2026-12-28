"""Local JSON-lines IPC server for persistent camera workers."""

from __future__ import annotations

import dataclasses
import json
import math
import os
import re
import secrets
import socket
import stat
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.generic_worker import (
    BusyDeviceError,
    WorkerTimeoutError,
    WorkerUnavailableError,
)
from backend import rig_trace
from backend.capture_control import CaptureFence
from backend.camera_model_resolution import resolve_sensor_entry
from backend.exposure_selection import (
    DEFAULT_SUPPORTED_ISOS,
    DEFAULT_SUPPORTED_SHUTTERS,
    safe_shutter_and_iso,
    select_supported_shutter_at_or_below,
)
from backend.field_rotation import (
    FieldRotationSingularityError,
    field_rotation_rate_deg_s,
)
from backend.executable_exposure_plan import expand_executable_shutters
from backend.generic_worker import ExpiredJobError
from backend.motion_constraint_resolver import resolve_motion_constraint
from backend.motion_exposure_policy import (
    DEFAULT_SENSOR_DB_PATH,
    compute_motion_exposure_ceiling,
    materialize_exposure_plan,
)
from backend.plan_cache import RigPlanCache, rig_plan_version
from backend.sensor_db import load_sensor_db
from backend.solar_position import (
    greenwich_sidereal_deg_utc,
    local_hour_angle_deg,
    solar_apparent_ra_dec_deg_utc,
    solar_declination_deg_utc,
)
from backend.solar_trailing import max_exposure_time_fixed_mount
from backend.trigger_runtime import RuntimeClock
from services import camera_service
from services.camera_service import CaptureIntent


MAX_MESSAGE_BYTES = 65536
MAX_WORKERS = 8
CONNECTION_IO_TIMEOUT_S = 5.0
MAX_PREPARED_TOKENS_PER_RIG = 8
_SENSOR_DB_PATH = DEFAULT_SENSOR_DB_PATH
_ISO_PATTERN = re.compile(r"[0-9]+")
_CORRECTION_ORDER = ("shutter_limited", "iso_compensated", "iso_rounded")
_WARNING_ORDER = ("iso_capped",)

_ENVELOPE_KEYS = {"operation", "params", "session_id"}
_REQUIRED_ENVELOPE_KEYS = {"operation"}
_REQUIRED_INTENT_KEYS = {
    "shutter_min",
    "shutter_max",
    "step_ev",
    "speeds",
    "phase",
    "target_time",
    "deadline",
    "overflow_policy",
}
_ALLOWED_INTENT_KEYS = _REQUIRED_INTENT_KEYS | {
    "origin",
    "request_id",
    "exposure_plan",
}
_REQUIRED_EXPOSURE_KEYS = {"shutter", "iso"}
_ALLOWED_EXPOSURE_KEYS = _REQUIRED_EXPOSURE_KEYS | {"sequence_group"}
_PARAM_KEYS = {
    "ping": set(),
    "list_active_camera_rigs": set(),
    "camera.capabilities": {"rig_id"},
    "camera.initialize": {
        "rig_id",
        "aperture",
        "iso",
        "image_format",
        "white_balance",
    },
    "apply_phase_settings": {"rig_id", "aperture", "iso"},
    "camera.preflight": {"rig_id", "required_state"},
    "camera.get_parameter": {"rig_id", "parameter"},
    "camera.set_parameter": {
        "rig_id",
        "parameter",
        "value",
        "fallback_parameter", "start_before_monotonic",
    },
    "camera.execute_photo": {"rig_id", "params", "start_before_monotonic"},
    "prepare_capture": {"rig_id", "intent"},
    "discard_prepared": {"rig_id", "token_id"},
    "trigger_prepared": {
        "rig_id",
        "token_id",
        "deadline",
        "deadline_monotonic",
    },
    "shoot_speed_list": {
        "rig_id",
        "speeds",
        "photo_num_start",
        "deadline",
        "deadline_monotonic",
        "slowest_override_seconds",
    },
}
_REQUIRED_PARAMS = {
    "camera.capabilities": {"rig_id"},
    "camera.initialize": {"rig_id"},
    "apply_phase_settings": {"rig_id"},
    "camera.preflight": {"rig_id"},
    "camera.get_parameter": {"rig_id", "parameter"},
    "camera.set_parameter": {"rig_id", "parameter", "value"},
    "camera.execute_photo": {"rig_id", "params"},
    "prepare_capture": {"rig_id", "intent"},
    "discard_prepared": {"rig_id", "token_id"},
    "trigger_prepared": {"rig_id", "token_id"},
    "shoot_speed_list": {"rig_id", "speeds"},
}


class IpcError(Exception):
    """An error which is safe to return across the IPC boundary."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class CameraIpcServer:
    """Serve one JSON request and one JSON response per AF_UNIX connection."""

    MAX_MESSAGE_BYTES = MAX_MESSAGE_BYTES
    MAX_WORKERS = MAX_WORKERS

    def __init__(
        self,
        runtime,
        *,
        clock=None,
        endpoint_dir: str | os.PathLike[str] | None = None,
        parent_pid: int | None = None,
        socket_mode: int = 0o600,
        log_fn=print,
    ) -> None:
        self._runtime = runtime
        self._clock = clock or RuntimeClock()
        self._log = log_fn
        self._parent_pid = os.getppid() if parent_pid is None else int(parent_pid)
        if (
            not isinstance(socket_mode, int)
            or isinstance(socket_mode, bool)
            or socket_mode < 0
            or socket_mode > 0o777
        ):
            raise ValueError("socket_mode must be an integer permission mode")
        self._socket_mode = socket_mode
        self._endpoint_dir = self._select_endpoint_dir(endpoint_dir)
        self._socket_path = self._endpoint_dir / (
            f"camera-ipc-{self._parent_pid}.sock"
        )
        self._socket: socket.socket | None = None
        self._socket_identity: tuple[int, int, int] | None = None
        self._accept_thread: threading.Thread | None = None
        self._pool: ThreadPoolExecutor | None = None
        self._connection_slots: threading.BoundedSemaphore | None = None
        self._stopping = threading.Event()
        self._stop_complete = threading.Event()
        self._stop_complete.set()
        self._handler_state = threading.Condition()
        self._active_connections: set[socket.socket] = set()
        self._state_lock = threading.RLock()
        self._active_sessions: dict[str, frozenset[int] | None] = {}
        self._requires_active_session = False
        # Identity token for each active lease incarnation.  A session_id may
        # be revoked and later reused; in-flight work from the old incarnation
        # must never publish state into the new one (ABA protection).
        self._session_leases: dict[str, object] = {}
        self._inflight_leases = {}
        self._lease_idle_since: dict[object, float] = {}
        self._lease_stop_events: dict[object, threading.Event] = {}
        self._lease_override_events: dict[object, threading.Event] = {}
        self._tokens: dict[
            str,
            tuple[str | None, int, Any]
            | tuple[str | None, int, Any, dict[str, Any]],
        ] = {}
        # In-flight prepare_capture calls reserve capacity before releasing the
        # state lock for hardware work.  Without this, concurrent requests can
        # all observe the same token count and oversubscribe the per-RIG cap.
        self._prepare_reservations: dict[tuple[str | None, int], int] = {}
        self._rig_iso_targets: dict[int, int] = {}
        self._rig_plan_cache = RigPlanCache()

    @property
    def socket_path(self) -> Path:
        return self._socket_path

    @property
    def endpoint(self) -> Path:
        """Compatibility name for callers which treat the path as an endpoint."""

        return self._socket_path

    @property
    def stopping(self) -> bool:
        return self._stopping.is_set() and not self._stop_complete.is_set()

    @property
    def stopped(self) -> bool:
        return self._stop_complete.is_set()

    @property
    def _active_session(self):
        """Compatibility view for legacy diagnostics/tests."""
        with self._state_lock:
            if len(self._active_sessions) != 1:
                return None
            return next(iter(self._active_sessions))

    @property
    def _active_rig_ids(self):
        """Compatibility allowlist view for a sole active session."""
        with self._state_lock:
            if len(self._active_sessions) != 1:
                return None
            return next(iter(self._active_sessions.values()))

    @staticmethod
    def _select_endpoint_dir(value) -> Path:
        if value is not None:
            path = Path(value)
        else:
            runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
            path = Path(runtime_dir) if runtime_dir else Path(tempfile.gettempdir()) / (
                f"solar-eclipse-trigger-{os.getuid()}"
            )
        if path.exists():
            info = path.stat()
            if not stat.S_ISDIR(info.st_mode):
                raise IpcError("UNSAFE_ENDPOINT", "IPC endpoint is not a directory")
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise IpcError(
                    "UNSAFE_ENDPOINT",
                    "IPC endpoint directory has unsafe ownership or permissions",
                )
        else:
            path.mkdir(mode=0o700, parents=True)
        return path

    def require_active_session(self) -> None:
        """Runtime-owned servers never admit work without a live lease."""
        with self._state_lock:
            self._requires_active_session = True

    def activate_session(
        self,
        session_id: str | None = None,
        rig_ids=None,
    ) -> str:
        """Activate one independent client session with a RIG allowlist."""

        candidate = session_id or secrets.token_urlsafe(24)
        if not isinstance(candidate, str) or not candidate:
            raise IpcError("INVALID_SESSION", "session_id must be a non-empty string")

        allowed = None
        if rig_ids is not None:
            try:
                requested = tuple(rig_ids)
            except TypeError as exc:
                raise IpcError(
                    "INVALID_SESSION",
                    "rig_ids must be iterable",
                ) from exc
            if any(
                not isinstance(rig_id, int)
                or isinstance(rig_id, bool)
                or not 1 <= rig_id <= 4
                for rig_id in requested
            ):
                raise IpcError(
                    "INVALID_SESSION",
                    "rig_ids must contain integers from 1 to 4",
                )
            allowed = frozenset(requested)

        with self._state_lock:
            existing = self._active_sessions.get(candidate, ...)
            if existing is not ...:
                if existing != allowed:
                    raise IpcError(
                        "INVALID_SESSION",
                        "camera IPC session already has a different RIG allowlist",
                    )
                return candidate

            # An unscoped compatibility lease owns every RIG. Scoped Trigger
            # leases may coexist only when their RIG sets are disjoint.
            for other_allowed in self._active_sessions.values():
                if allowed is None or other_allowed is None:
                    raise IpcError(
                        "SESSION_ACTIVE",
                        "another camera IPC session already owns this camera scope",
                    )
                if allowed & other_allowed:
                    raise IpcError(
                        "SESSION_ACTIVE",
                        "another camera IPC session already owns one of these RIGs",
                    )

            self._active_sessions[candidate] = allowed
            lease = self._session_leases[candidate] = object()
            self._lease_idle_since[lease] = time.monotonic()
            self._lease_stop_events[lease] = CaptureFence()
            self._lease_override_events[lease] = CaptureFence()
        return candidate

    def session_stop_event(self, session_id: str) -> threading.Event:
        """Return the capture-admission fence of this exact lease incarnation."""
        with self._state_lock:
            lease = self._session_leases.get(session_id)
            if lease is None:
                raise IpcError("INVALID_SESSION", "camera IPC session is not active")
            return self._lease_stop_events[lease]

    def session_override_event(self, session_id: str) -> threading.Event:
        with self._state_lock:
            lease = self._session_leases.get(session_id)
            if lease is None:
                raise IpcError("INVALID_SESSION", "camera IPC session is not active")
            return self._lease_override_events[lease]

    def revoke_session(self, session_id: str | None = None) -> bool:
        """Revoke one session without disturbing other running RIGs."""

        with self._state_lock:
            if session_id is None:
                if len(self._active_sessions) != 1:
                    raise IpcError(
                        "INVALID_SESSION",
                        "session_id is required when multiple IPC sessions are active",
                    )
                target = next(iter(self._active_sessions))
            else:
                target = session_id
            if target not in self._active_sessions:
                raise IpcError("INVALID_SESSION", "camera IPC session is not active")
            allowed = self._active_sessions.pop(target)
            revoked_lease = self._session_leases.pop(target, None)
            self._lease_idle_since.pop(revoked_lease, None)
            stop_fence = self._lease_stop_events.pop(revoked_lease, None)
            if stop_fence is not None:
                stop_fence.set()
            self._lease_override_events.pop(revoked_lease, None)
            abandoned = [
                value
                for value in self._tokens.values()
                if value[0] == target
            ]
            self._tokens = {
                key: value for key, value in self._tokens.items() if value[0] != target
            }
            if allowed is None:
                self._rig_iso_targets.clear()
            else:
                for rig_id in allowed:
                    self._rig_iso_targets.pop(rig_id, None)

        # Initialization/recovery snapshots are scoped to exactly this lease.
        # Clear them before prepared-token cleanup so a dead child is never
        # respawned merely to restore state from the run that just ended.
        # An unrestricted session may belong to any of the four supported
        # RIGs. Do not require injected/runtime test doubles to implement an
        # auxiliary active_camera_rig_ids() API: get_for_rig() is the actual
        # worker lookup contract used below.
        affected_rig_ids = (
            tuple(range(1, 5))
            if allowed is None
            else tuple(sorted(allowed))
        )
        cleanup_ok = True
        for rig_id in affected_rig_ids:
            try:
                worker = self._runtime.get_for_rig(rig_id)
                clear_recovery = getattr(
                    worker,
                    "clear_runtime_recovery_state",
                    None,
                )
                if callable(clear_recovery):
                    clear_recovery()
            except Exception as exc:
                cleanup_ok = False
                # Revocation remains authoritative.  Parent-side recovery state
                # is cleared before any child RPC, and an unresponsive child is
                # expendable at a run boundary.
                self._safe_log(
                    f"camera IPC recovery-state cleanup failed for RIG {rig_id}",
                    exc,
                )

        # ProcessCameraWorker keeps a second, child-local prepared-token table.
        # Releasing only the IPC-server token would otherwise retain opaque
        # PreparedCapture/plugin state until that camera process is restarted.
        for token in abandoned:
            rig_id = token[1]
            prepared = token[2]
            try:
                worker = self._runtime.get_for_rig(rig_id)
                discard = getattr(worker, "discard_prepared", None)
                if callable(discard):
                    discard(prepared)
            except Exception as exc:
                cleanup_ok = False
                # Session revocation is authoritative even when best-effort
                # cleanup cannot contact a failed camera process.
                self._safe_log(
                    f"camera IPC prepared-token cleanup failed for RIG {rig_id}",
                    exc,
                )

        with self._state_lock:
            return cleanup_ok and revoked_lease not in self._inflight_leases

    def session_idle_since(self, session_id: str) -> float | None:
        """Observe completed IPC work for one live lease, without touching hardware.

        None means busy, unknown, revoked, or unavailable; never interpret
        metadata contention as evidence of quiescence. The timestamp is local
        monotonic time and is reset even by requests shorter than a poll cycle.
        """
        if not self._state_lock.acquire(blocking=False):
            return None
        try:
            if self._stopping.is_set():
                return None
            lease = self._session_leases.get(session_id)
            if lease is None or lease in self._inflight_leases:
                return None
            return self._lease_idle_since.get(lease)
        finally:
            self._state_lock.release()

    def has_inflight_scope(self, rig_ids):
        """Detect revoked requests still executing against this physical scope."""
        requested = set(rig_ids)
        with self._state_lock:
            active = set(self._session_leases.values())
            return any(lease not in active and (scope is None or requested & scope)
                       for lease, (scope, _count) in self._inflight_leases.items())

    def start(self) -> Path:
        with self._state_lock:
            if self._socket is not None:
                return self._socket_path
            if self.stopping:
                raise IpcError(
                    "SHUTDOWN_IN_PROGRESS",
                    "camera IPC shutdown is still in progress",
                )
            self._remove_stale_socket()
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                listener.bind(str(self._socket_path))
                bound = self._socket_path.lstat()
                self._socket_identity = (
                    bound.st_dev,
                    bound.st_ino,
                    bound.st_uid,
                )
                os.chmod(self._socket_path, self._socket_mode)
                listener.listen(MAX_WORKERS)
                listener.settimeout(0.25)
            except BaseException:
                listener.close()
                self._unlink_own_socket()
                raise
            pool = None
            accept_thread = None
            self._stopping.clear()
            self._stop_complete.clear()
            self._socket = listener
            try:
                pool = ThreadPoolExecutor(
                    max_workers=MAX_WORKERS, thread_name_prefix="camera-ipc"
                )
                self._pool = pool
                # ThreadPoolExecutor has an unbounded pending-work queue.  Limit
                # accepted live connections to the number of handlers so slow or
                # broken local clients cannot accumulate sockets/file descriptors
                # faster than their per-connection timeout can drain them.
                self._connection_slots = threading.BoundedSemaphore(MAX_WORKERS)
                accept_thread = threading.Thread(
                    target=self._accept_loop,
                    name="camera-ipc-accept",
                    daemon=True,
                )
                self._accept_thread = accept_thread
                accept_thread.start()
            except BaseException:
                # Startup is transactional.  The runtime does not publish this
                # server until start() returns, so release every local resource
                # here or a failed accept-thread launch can leave a stale socket
                # pathname and executor behind.
                self._stopping.set()
                self._socket = None
                self._accept_thread = None
                self._pool = None
                self._connection_slots = None
                try:
                    listener.close()
                except OSError:
                    pass
                if pool is not None:
                    try:
                        pool.shutdown(wait=False, cancel_futures=True)
                    except BaseException:
                        pass
                self._unlink_own_socket()
                if accept_thread is not None:
                    try:
                        if accept_thread.is_alive():
                            accept_thread.join(0.5)
                    except BaseException:
                        pass
                self._stopping.clear()
                self._stop_complete.set()
                raise
        return self._socket_path

    def stop(self, timeout: float | None = 5.0) -> bool:
        """Stop admission and drain already admitted handlers boundedly.

        A handler may already be inside a camera worker call when shutdown
        starts.  Never clear server state or let the runtime release workers
        while such a handler can still use them.
        """

        effective_timeout = 5.0 if timeout is None else max(0.0, float(timeout))
        self._stopping.set()

        with self._state_lock:
            listener, self._socket = self._socket, None
            thread, self._accept_thread = self._accept_thread, None
            pool, self._pool = self._pool, None
            self._connection_slots = None

        if listener is not None:
            listener.close()
        if thread is not None and thread is not threading.current_thread():
            thread.join(effective_timeout)

        with self._handler_state:
            active = tuple(self._active_connections)
        for connection in active:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        if pool is not None:
            # Accepted connections are already bounded to MAX_WORKERS, so
            # there is no unbounded queue to abandon.  Let admitted handlers
            # leave normally after their sockets are interrupted.
            pool.shutdown(wait=False, cancel_futures=False)

        self._unlink_own_socket()

        deadline = time.monotonic() + effective_timeout
        with self._handler_state:
            while self._active_connections:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return False
                self._handler_state.wait(remaining)

        self._finalize_stop()
        return True

    def _finalize_stop(self) -> bool:
        with self._handler_state:
            if self._active_connections:
                return False

        with self._state_lock:
            self._active_sessions.clear()
            self._session_leases.clear()
            self._lease_idle_since.clear()
            for fence in self._lease_stop_events.values():
                fence.set()
            self._lease_stop_events.clear()
            self._lease_override_events.clear()
            self._tokens.clear()
            self._prepare_reservations.clear()
            self._rig_iso_targets.clear()
        self._stop_complete.set()
        return True

    def _remove_stale_socket(self) -> None:
        try:
            original = self._socket_path.lstat()
        except FileNotFoundError:
            return
        if stat.S_ISLNK(original.st_mode) or not stat.S_ISSOCK(original.st_mode):
            raise IpcError("UNSAFE_ENDPOINT", "refusing to replace non-socket endpoint")
        if original.st_uid != os.getuid():
            raise IpcError("UNSAFE_ENDPOINT", "refusing to replace foreign socket")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(0.1)
            probe.connect(str(self._socket_path))
        except (ConnectionRefusedError, FileNotFoundError):
            try:
                current = self._socket_path.lstat()
            except FileNotFoundError:
                return
            if (
                current.st_dev != original.st_dev
                or current.st_ino != original.st_ino
                or stat.S_ISLNK(current.st_mode)
                or not stat.S_ISSOCK(current.st_mode)
                or current.st_uid != os.getuid()
            ):
                raise IpcError(
                    "UNSAFE_ENDPOINT",
                    "camera IPC endpoint changed while checking staleness",
                )
            self._socket_path.unlink()
        else:
            raise IpcError("ENDPOINT_IN_USE", "camera IPC endpoint is already active")
        finally:
            probe.close()

    def _unlink_own_socket(self) -> None:
        identity = self._socket_identity
        self._socket_identity = None
        if identity is None:
            return
        try:
            info = self._socket_path.lstat()
        except FileNotFoundError:
            return
        if (
            stat.S_ISSOCK(info.st_mode)
            and (
                info.st_dev,
                info.st_ino,
                info.st_uid,
            ) == identity
        ):
            self._socket_path.unlink()

    def _fail_accept_loop(self, listener, exc: BaseException) -> None:
        """Freeze IPC ownership after an unexpected listener failure.

        Do not clear sessions/tokens or release camera workers here.  A live
        Trigger/validation lease still owns them.  Mark the server as stopping
        and remove only our public socket endpoint; the normal session close
        path will later call stop(), drain handlers, and finalize ownership.
        """

        self._safe_log("camera IPC accept loop failed", exc)
        self._stopping.set()
        with self._state_lock:
            if self._socket is listener:
                self._socket = None
        try:
            listener.close()
        except OSError:
            pass
        self._unlink_own_socket()

    def _accept_loop(self) -> None:
        while not self._stopping.is_set():
            listener = self._socket
            if listener is None:
                break
            try:
                connection, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError as exc:
                if self._stopping.is_set():
                    break
                self._fail_accept_loop(listener, exc)
                break

            try:
                connection.settimeout(CONNECTION_IO_TIMEOUT_S)

                pool = self._pool
                slots = self._connection_slots
                if pool is None or slots is None:
                    connection.close()
                    continue
                if not slots.acquire(blocking=False):
                    # Backpressure is safer than the executor's unbounded queue.
                    # A client receives EOF/reset and may retry; the real-time
                    # camera handlers already in progress remain unaffected.
                    connection.close()
                    continue

                with self._handler_state:
                    if self._stopping.is_set():
                        connection.close()
                        slots.release()
                        continue
                    self._active_connections.add(connection)

                try:
                    pool.submit(
                        self._serve_connection_bounded,
                        connection,
                        slots,
                    )
                except BaseException:
                    # Pool shutdown or an unexpected executor failure must not
                    # leak either the socket or its capacity slot.
                    with self._handler_state:
                        self._active_connections.discard(connection)
                        self._handler_state.notify_all()
                    connection.close()
                    slots.release()
                    raise
            except BaseException as exc:
                # Per-connection setup failing unexpectedly means admission is
                # no longer trustworthy.  Freeze the whole IPC server instead
                # of silently killing the accept thread or spinning.
                try:
                    connection.close()
                except OSError:
                    pass
                if not self._stopping.is_set():
                    self._fail_accept_loop(listener, exc)
                break

    def _serve_connection_bounded(
        self,
        connection: socket.socket,
        slots: threading.BoundedSemaphore,
    ) -> None:
        finalize = False
        try:
            self._serve_connection(connection)
        finally:
            with self._handler_state:
                self._active_connections.discard(connection)
                finalize = (
                    self._stopping.is_set()
                    and not self._active_connections
                )
                self._handler_state.notify_all()
            slots.release()
            if finalize:
                self._finalize_stop()

    def _serve_connection(self, connection: socket.socket) -> None:
        with connection:
            try:
                request = self._read_request(connection)
                result = self.handle_request(request)
                response = {"ok": True, "result": self._json_value(result)}
            except socket.timeout:
                response = self._error(
                    "REQUEST_TIMEOUT",
                    "camera IPC request timed out",
                )
            except IpcError as exc:
                response = self._error(exc.code, exc.message)
            except Exception as exc:
                self._safe_log("camera IPC request failed", exc)
                response = self._error("INTERNAL_ERROR", "camera operation failed")
            try:
                connection.sendall(
                    json.dumps(response, separators=(",", ":")).encode("utf-8") + b"\n"
                )
            except OSError:
                pass

    @staticmethod
    def _read_request(connection: socket.socket) -> dict[str, Any]:
        data = bytearray()
        while True:
            chunk = connection.recv(min(4096, MAX_MESSAGE_BYTES + 1 - len(data)))
            if not chunk:
                raise IpcError("INVALID_REQUEST", "request must end with a newline")
            data.extend(chunk)
            newline = data.find(b"\n")
            if newline >= 0:
                if newline > MAX_MESSAGE_BYTES:
                    raise IpcError("MESSAGE_TOO_LARGE", "request exceeds size limit")
                if data[newline + 1 :]:
                    raise IpcError("INVALID_REQUEST", "only one request is allowed")
                payload = bytes(data[:newline])
                break
            if len(data) > MAX_MESSAGE_BYTES:
                raise IpcError("MESSAGE_TOO_LARGE", "request exceeds size limit")
        try:
            value = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IpcError("INVALID_JSON", "request is not valid JSON") from exc
        if not isinstance(value, dict):
            raise IpcError("INVALID_REQUEST", "request must be a JSON object")
        return value

    def handle_request(self, request: dict[str, Any]) -> Any:
        if not isinstance(request, dict):
            raise IpcError("INVALID_REQUEST", "request must be a JSON object")
        self._validate_keys(
            request, _ENVELOPE_KEYS, _REQUIRED_ENVELOPE_KEYS, "request"
        )
        operation = request["operation"]
        if not isinstance(operation, str) or not operation:
            raise IpcError("INVALID_REQUEST", "operation must be a string")
        if operation not in _PARAM_KEYS:
            raise IpcError("UNKNOWN_OPERATION", "operation is not allowed")
        params = request.get("params", {})
        if not isinstance(params, dict):
            raise IpcError("INVALID_REQUEST", "params must be an object")
        self._validate_keys(
            params,
            _PARAM_KEYS[operation],
            _REQUIRED_PARAMS.get(operation, set()),
            "params",
        )
        session = request.get("session_id")
        if "session_id" in request and (not isinstance(session, str) or not session):
            raise IpcError("INVALID_REQUEST", "session_id must be a non-empty string")
        with self._state_lock:
            allowed = self._validate_session(session)
            lease = self._session_leases.get(session)
            if lease is not None:
                if (operation in {"prepare_capture", "trigger_prepared", "shoot_speed_list"}
                        and self._lease_stop_events[lease].is_set()):
                    raise IpcError("STOP_REQUESTED", "camera capture admission stopped")
                if operation == "shoot_speed_list" and self._lease_override_events[lease].is_set():
                    raise IpcError("CAPTURE_PREEMPTED", "normal capture preempted by emergency totality")
                scope, count = self._inflight_leases.get(lease, (allowed, 0))
                self._inflight_leases[lease] = (scope, count + 1)
                self._lease_idle_since.pop(lease, None)
        try:
            return self._dispatch_validated(operation, params, session, allowed, lease)
        finally:
            if lease is not None:
                with self._state_lock:
                    scope, count = self._inflight_leases[lease]
                    if count == 1:
                        del self._inflight_leases[lease]
                        # A revoked incarnation must never publish an idle
                        # observation for a newly activated session.
                        if self._session_leases.get(session) is lease:
                            self._lease_idle_since[lease] = time.monotonic()
                    else:
                        self._inflight_leases[lease] = (scope, count - 1)

    def _dispatch_validated(self, operation, params, session, allowed, lease):
        if operation == "ping":
            return {"ok": True}
        if operation == "list_active_camera_rigs":
            rig_ids = (
                tuple(sorted(allowed))
                if allowed is not None
                else self._runtime.active_camera_rig_ids()
            )
            return {"rig_ids": list(rig_ids)}
        if operation == "camera.capabilities":
            rig_id, worker = self._worker(params, allowed=allowed)
            worker.connect()

            camera_type = None
            policy_getter = getattr(self._runtime, "get_policy_config_for_rig", None)
            policy = policy_getter(rig_id) if policy_getter is not None else None
            devices = policy.get("devices") if isinstance(policy, dict) else None
            camera = devices.get("camera") if isinstance(devices, dict) else None
            if isinstance(camera, dict):
                manufacturer = camera.get("manufacturer")
                model = camera.get("model")
                alias = camera.get("alias")
                model_or_alias = (
                    model if isinstance(model, str) and model.strip() else alias
                )
                if (
                    isinstance(manufacturer, str)
                    and manufacturer.strip()
                    and isinstance(model_or_alias, str)
                    and model_or_alias.strip()
                ):
                    try:
                        sensor_db = load_sensor_db(str(_SENSOR_DB_PATH))
                        sensor = resolve_sensor_entry(
                            manufacturer, model_or_alias, sensor_db
                        )
                        camera_type = sensor.get("camera_type")
                    except (KeyError, OSError, TypeError, ValueError):
                        camera_type = None

            capability_getter = getattr(worker, "get_vibration_capabilities", None)
            vibration_caps = (
                self._call_worker(capability_getter)
                if capability_getter is not None
                else None
            )
            return {
                "rig_id": rig_id,
                "camera_type": camera_type,
                "vibration_caps": vibration_caps,
            }
        if operation == "camera.initialize":
            self._optional_strings(params, "aperture", "iso")
            self._optional_strings(
                params, "image_format", "white_balance", nullable=False
            )
            rig_id, worker = self._worker(params, allowed=allowed)

            # Do not call worker.connect() here.
            #
            # The production worker is a ProcessCameraWorker. CameraService.connect()
            # returns the live plugin instance, which owns the gphoto2 camera object
            # and must never cross the multiprocessing boundary.
            #
            # CameraWorker.init_settings(..., recover_connection=True) already
            # establishes/re-establishes the camera connection inside the child.
            try:
                result = self._call_worker(
                    worker.init_settings,
                    aperture=params.get("aperture"),
                    iso=params.get("iso"),
                    image_format=params.get("image_format", "RAW"),
                    white_balance=params.get("white_balance", "Daylight"),
                )
            except IpcError:
                raise
            except Exception as exc:
                # Initialization errors are operator-actionable. Preserve the
                # child-side diagnostic instead of collapsing everything into the
                # generic INTERNAL_ERROR produced by _serve_connection().
                raise IpcError(
                    "CAMERA_INIT_FAILED",
                    str(exc) or "camera initialization failed",
                ) from exc

            plugin_name = None
            policy_getter = getattr(
                self._runtime,
                "get_policy_config_for_rig",
                None,
            )
            if callable(policy_getter):
                try:
                    policy = policy_getter(rig_id)
                    devices = (
                        policy.get("devices")
                        if isinstance(policy, dict)
                        else None
                    )
                    camera_cfg = (
                        devices.get("camera")
                        if isinstance(devices, dict)
                        else None
                    )
                    if isinstance(camera_cfg, dict):
                        value = camera_cfg.get("backend")
                        if isinstance(value, str) and value:
                            plugin_name = value
                except Exception:
                    # plugin_name is diagnostic metadata only.
                    pass

            return {
                "rig_id": rig_id,
                "initialized": True,
                "plugin_name": plugin_name,
                "details": result,
            }
        if operation == "apply_phase_settings":
            self._optional_strings(params, "aperture", "iso")
            iso = params.get("iso")
            if iso is not None and not self._valid_iso_string(iso):
                raise IpcError(
                    "INVALID_REQUEST", "iso must be a positive base-10 integer string"
                )
            rig_id, worker = self._worker(params, allowed=allowed)
            result = self._call_worker(
                worker.apply_phase_settings,
                aperture=params.get("aperture"), iso=iso
            )
            if iso is not None:
                with self._state_lock:
                    self._rig_iso_targets[rig_id] = int(iso)
            return result
        if operation == "camera.preflight":
            required_state = params.get("required_state", {})
            if not isinstance(required_state, dict) or any(
                not isinstance(key, str) or not key
                for key in required_state
            ):
                raise IpcError(
                    "INVALID_REQUEST",
                    "required_state must be an object with string keys",
                )
            rig_id, worker = self._worker(params, allowed=allowed)
            try:
                result = self._call_worker(
                    worker.preflight,
                    required_state,
                )
            except IpcError:
                raise
            except Exception as exc:
                # Preserve the operator-actionable message across IPC.
                raise IpcError("PREFLIGHT_FAILED", str(exc)) from exc
            return {
                "rig_id": rig_id,
                "preflight": result,
            }

        if operation == "camera.get_parameter":
            parameter = params.get("parameter")
            if not isinstance(parameter, str) or not parameter:
                raise IpcError(
                    "INVALID_REQUEST",
                    "parameter must be a non-empty string",
                )
            rig_id, worker = self._worker(params, allowed=allowed)
            result = self._call_worker(
                worker.get_parameter,
                parameter,
            )
            return {
                "rig_id": rig_id,
                "parameter": parameter,
                "value": result,
            }

        scheduled_options = {}
        if "start_before_monotonic" in params:
            start_before = self._positive_number(params["start_before_monotonic"], "start_before_monotonic")
            scheduled_options = {"worker_deadline": start_before, "reject_if_busy": True}

        if operation == "camera.set_parameter":
            parameter = params.get("parameter")
            fallback_parameter = params.get("fallback_parameter")

            if not isinstance(parameter, str) or not parameter:
                raise IpcError(
                    "INVALID_REQUEST",
                    "parameter must be a non-empty string",
                )
            if (
                fallback_parameter is not None
                and (
                    not isinstance(fallback_parameter, str)
                    or not fallback_parameter
                )
            ):
                raise IpcError(
                    "INVALID_REQUEST",
                    "fallback_parameter must be a non-empty string or null",
                )

            rig_id, worker = self._worker(params, allowed=allowed)

            result = self._call_worker(
                worker.set_parameter,
                parameter,
                params.get("value"),
                fallback_parameter=fallback_parameter,
                **scheduled_options,
            )

            return {
                "rig_id": rig_id,
                "applied": bool(result),
            }

        if operation == "camera.execute_photo":
            photo_params = params.get("params")
            if not isinstance(photo_params, dict):
                raise IpcError(
                    "INVALID_REQUEST",
                    "params must be an object",
                )

            rig_id, worker = self._worker(params, allowed=allowed)

            try:
                result = self._call_worker(
                    worker.execute_photo,
                    photo_params,
                    **scheduled_options,
                )
            except IpcError:
                raise
            except Exception as exc:
                observed = getattr(exc, "observed_frames", None)
                expected = getattr(exc, "expected_frames", None)
                if (
                    isinstance(observed, int)
                    and not isinstance(observed, bool)
                    and isinstance(expected, int)
                    and not isinstance(expected, bool)
                    and 0 <= observed < expected
                ):
                    raise IpcError(
                        "CAPTURE_COUNT_ERROR",
                        f"Capture count mismatch: {observed}/{expected}",
                    ) from exc
                raise

            return {
                "rig_id": rig_id,
                "frames": int(getattr(result, "frames", 0) or 0),
                "planned": int(getattr(result, "planned", 0) or 0),
                "detail": str(getattr(result, "detail", "") or ""),
            }

        if operation == "prepare_capture":
            intent_data = params.get("intent")
            if not isinstance(intent_data, dict):
                raise IpcError("INVALID_REQUEST", "intent must be an object")
            self._validate_intent(intent_data)
            origin = intent_data.get("origin")
            request_id = intent_data.get("request_id")
            try:
                intent_values = dict(intent_data)
                intent_values["origin"] = origin
                intent_values["request_id"] = request_id
                intent_values["target_time"] = self._intent_datetime(
                    intent_values.get("target_time"), "target_time", required=True
                )
                intent_values["deadline"] = self._intent_datetime(
                    intent_values.get("deadline"), "deadline", required=False
                )
                intent = CaptureIntent(**intent_values)
            except (TypeError, ValueError) as exc:
                raise IpcError("INVALID_REQUEST", "invalid capture intent") from exc
            rig_id, worker = self._worker(params, allowed=allowed)
            reservation_key = (session, rig_id)
            with self._state_lock:
                if session is not None:
                    session_lease = self._session_leases.get(session)
                    if session_lease is None or session_lease is not lease:
                        raise IpcError(
                            "INVALID_SESSION",
                            "camera IPC session is not active",
                        )
                else:
                    session_lease = None

                if (session_lease is not None and origin != "emergency_totality"
                        and self._lease_override_events[session_lease].is_set()):
                    raise IpcError("CAPTURE_PREEMPTED", "normal capture preempted by emergency totality")

                outstanding = sum(
                    1
                    for value in self._tokens.values()
                    if value[0] == session and value[1] == rig_id
                )
                reserved = self._prepare_reservations.get(reservation_key, 0)
                if outstanding + reserved >= MAX_PREPARED_TOKENS_PER_RIG:
                    raise IpcError(
                        "TOO_MANY_PREPARED",
                        "too many unconsumed prepared captures for this camera RIG",
                    )
                self._prepare_reservations[reservation_key] = reserved + 1

            policy_getter = getattr(self._runtime, "get_policy_config_for_rig", None)
            policy = policy_getter(rig_id) if policy_getter is not None else None
            version = rig_plan_version(policy if isinstance(policy, dict) else {})
            with self._state_lock:
                self._rig_plan_cache.set_version_and_clear_if_changed(
                    rig_id, version
                )

            if intent.speeds is not None:
                fastest, slowest, step, regular = (
                    camera_service._normalized_speed_plan(intent.speeds)
                )
                if regular:
                    logical_intent_key = (
                        "range",
                        fastest,
                        slowest,
                        float(step),
                    )
                else:
                    ordered_speeds = tuple(
                        sorted(
                            dict.fromkeys(str(speed) for speed in intent.speeds),
                            key=camera_service._parse_speed,
                        )
                    )
                    logical_intent_key = ("list", ordered_speeds)
            else:
                bounds = [
                    speed
                    for speed in (intent.shutter_min, intent.shutter_max)
                    if speed is not None
                ]
                fastest, slowest, _, _ = camera_service._normalized_speed_plan(
                    bounds
                )
                logical_intent_key = (
                    "range",
                    fastest,
                    slowest,
                    float(intent.step_ev if intent.step_ev is not None else 1.0),
                )
            logical_intent_key += ("phase", intent.phase)

            augmented = None
            if isinstance(policy, dict):
                constraint = resolve_motion_constraint(policy)
                materialized = None
                if constraint in ("fixed_trailing", "field_rotation"):
                    with self._state_lock:
                        materialized = self._rig_plan_cache.get(
                            rig_id, logical_intent_key
                        )
                        if materialized is None:
                            if constraint == "fixed_trailing":
                                materialized = self._policy_intent(
                                    rig_id, intent, policy
                                )
                            else:
                                materialized = self._field_rotation_policy_intent(
                                    rig_id, intent, policy
                                )
                            if materialized is not None:
                                self._rig_plan_cache.put(
                                    rig_id, logical_intent_key, materialized
                                )
                if materialized is not None:
                    intent, iso_applied, corrections, warnings = materialized
                    augmented = {
                        "iso_applied": str(iso_applied),
                        "corrections": corrections,
                        "warnings": warnings,
                    }
            prepared = None
            published = False
            try:
                prepared = self._call_worker(worker.prepare_capture, intent)
                token_id = secrets.token_urlsafe(24)
                context = {
                    "rig_id": rig_id,
                    "phase": intent.phase,
                    "target_time": intent.target_time.isoformat(),
                    "deadline": (
                        intent.deadline.isoformat() if intent.deadline is not None else None
                    ),
                    "request_id": request_id,
                    "exposures_s": prepared.exposures_s,
                    "planned_count": prepared.planned_count,
                    "plugin_name": prepared.plugin_name,
                    "iso_applied": None,
                    "corrections": None,
                    "warnings": None,
                    "plan_version": version,
                }
                if origin is not None:
                    context["origin"] = origin
                prepared_generation = getattr(
                    prepared,
                    "_process_worker_generation",
                    None,
                )
                if (
                    isinstance(prepared_generation, int)
                    and not isinstance(prepared_generation, bool)
                ):
                    # Source of truth: ProcessCameraWorker stamps the exact
                    # generation while still holding its lock around the
                    # prepare_capture RPC return.
                    context["worker_generation"] = prepared_generation
                else:
                    # Compatibility fallback for workers which expose a
                    # generation counter but do not stamp PreparedCapture.
                    try:
                        worker_generation = getattr(worker, "generation", None)
                    except Exception:
                        worker_generation = None
                    if (
                        isinstance(worker_generation, int)
                        and not isinstance(worker_generation, bool)
                    ):
                        context["worker_generation"] = worker_generation
                if augmented is not None:
                    context.update(augmented)
                with self._state_lock:
                    # A real IPC lease may have been revoked while the camera
                    # was preparing.  Never resurrect a token for a dead
                    # session.  Direct in-process compatibility calls use
                    # session=None and are intentionally exempt.
                    if (
                        session is not None
                        and self._session_leases.get(session) is not session_lease
                    ):
                        session_active = False
                    else:
                        session_active = True
                        # Keep the complete PreparedCapture inside the server.
                        # Its ``token`` member is opaque plugin state, but both
                        # CameraService and camera plugins consume the wrapper.
                        self._tokens[token_id] = (
                            session,
                            rig_id,
                            prepared,
                            context,
                        )
                        published = True

                if not session_active:
                    discard = getattr(worker, "discard_prepared", None)
                    if callable(discard):
                        try:
                            discard(prepared)
                        except Exception as exc:
                            self._safe_log(
                                f"camera IPC prepared-token cleanup failed for RIG {rig_id}",
                                exc,
                            )
                    raise IpcError(
                        "INVALID_SESSION",
                        "camera IPC session is not active",
                    )

                response = {
                    "token_id": token_id,
                    "estimated_total_s": prepared.estimated_total_s,
                    "exposures_s": prepared.exposures_s,
                    "planned_count": prepared.planned_count,
                    "plugin_name": prepared.plugin_name,
                    "request_id": request_id,
                    "plan_version": version,
                }
                if getattr(prepared, "long_first", False) is True:
                    response["long_first"] = True
                watchdog = getattr(prepared, "watchdog_timeout_s", None)
                if watchdog is not None:
                    response["watchdog_timeout_s"] = watchdog
                if augmented is not None:
                    response.update(augmented)
                return response
            finally:
                with self._state_lock:
                    remaining = self._prepare_reservations.get(
                        reservation_key, 0
                    ) - 1
                    if remaining > 0:
                        self._prepare_reservations[reservation_key] = remaining
                    else:
                        self._prepare_reservations.pop(reservation_key, None)

        if operation == "discard_prepared":
            token_id = params.get("token_id")
            if not isinstance(token_id, str) or not token_id:
                raise IpcError(
                    "INVALID_REQUEST",
                    "token_id must be a non-empty string",
                )
            rig_id, worker = self._worker(params, allowed=allowed)

            with self._state_lock:
                token = self._tokens.get(token_id)
                if (
                    token is None
                    or token[0] != session
                    or token[1] != rig_id
                ):
                    return {
                        "rig_id": rig_id,
                        "discarded": False,
                    }
                del self._tokens[token_id]

            prepared = token[2]
            discard = getattr(worker, "discard_prepared", None)
            if callable(discard):
                try:
                    discard(prepared)
                except Exception as exc:
                    # Server-side authority is already revoked.  A failed
                    # child cleanup is best effort and must never resurrect
                    # the public token.
                    self._safe_log(
                        f"camera IPC prepared-token cleanup failed for RIG {rig_id}",
                        exc,
                    )

            return {
                "rig_id": rig_id,
                "discarded": True,
            }

        if operation == "trigger_prepared":
            token_id = params.get("token_id")
            if not isinstance(token_id, str) or not token_id:
                raise IpcError("INVALID_REQUEST", "token_id must be a non-empty string")
            deadline = self._deadline(params.get("deadline"))
            monotonic_deadline = (
                self._positive_number(
                    params["deadline_monotonic"],
                    "deadline_monotonic",
                )
                if params.get("deadline_monotonic") is not None
                else None
            )
            rig_id, worker = self._worker(params, allowed=allowed)
            try:
                current_generation = getattr(worker, "generation", None)
            except Exception:
                current_generation = None

            with self._state_lock:
                token = self._tokens.get(token_id)
                if token is None or token[0] != session or token[1] != rig_id:
                    raise IpcError(
                        "UNKNOWN_TOKEN", "prepared capture token is not valid"
                    )

                metadata = dict(token[3]) if len(token) > 3 else {}
                capture_fences = ()
                if lease is not None:
                    if self._session_leases.get(session) is not lease:
                        raise IpcError("INVALID_SESSION", "camera IPC session is not active")
                    stop_fence = self._lease_stop_events[lease]
                    override_fence = self._lease_override_events[lease]
                    normal = metadata.get("origin") != "emergency_totality"
                    if stop_fence.is_set():
                        raise IpcError("STOP_REQUESTED", "camera capture admission stopped")
                    if normal and override_fence.is_set():
                        raise IpcError("CAPTURE_PREEMPTED", "normal capture preempted by emergency totality")
                    capture_fences = (stop_fence, override_fence) if normal else (stop_fence,)
                prepared_generation = metadata.get("worker_generation")
                generation_changed = (
                    isinstance(prepared_generation, int)
                    and not isinstance(prepared_generation, bool)
                    and isinstance(current_generation, int)
                    and not isinstance(current_generation, bool)
                    and prepared_generation != current_generation
                )

                # Prepared state lives inside one camera child generation.
                # Never send a stale proxy token into a freshly respawned child:
                # that child would correctly reject it as unavailable, and the
                # parent would then kill an otherwise healthy new generation.
                del self._tokens[token_id]
                if generation_changed:
                    raise IpcError(
                        "UNKNOWN_TOKEN",
                        "prepared capture token belongs to a previous camera worker generation",
                    )

            prepared_token = token[2]
            metadata.setdefault("rig_id", rig_id)
            if deadline is None:
                metadata.pop("deadline", None)
            else:
                metadata["deadline"] = deadline.isoformat()
            start_utc = datetime.now(timezone.utc)
            try:
                trigger_kwargs = {"deadline": deadline}
                if getattr(worker, "supports_capture_fences", False) is True:
                    trigger_kwargs["capture_fences"] = capture_fences
                if monotonic_deadline is not None:
                    trigger_kwargs["monotonic_deadline"] = monotonic_deadline
                result = self._call_worker(
                    worker.trigger_prepared,
                    prepared_token,
                    **trigger_kwargs,
                )
            except IpcError as exc:
                end_utc = datetime.now(timezone.utc)
                payload = self._trigger_trace_payload(
                    metadata, start_utc, end_utc
                )
                payload.update(
                    status="expired" if exc.code == "EXPIRED" else "error",
                    code=exc.code,
                    message=exc.message,
                )
                rig_trace.trace_event("camera.trigger_prepared", payload)
                raise
            except Exception as exc:
                end_utc = datetime.now(timezone.utc)
                diagnostic = self._diagnostic_exception_message(exc)
                message = f"camera operation failed: {diagnostic}"
                payload = self._trigger_trace_payload(
                    metadata, start_utc, end_utc
                )
                payload.update(
                    status="error",
                    code="INTERNAL_ERROR",
                    message=message,
                )
                rig_trace.trace_event("camera.trigger_prepared", payload)
                raise IpcError(
                    "INTERNAL_ERROR", message
                ) from exc

            end_utc = datetime.now(timezone.utc)
            result = self._capture_response(result)
            payload = self._trigger_trace_payload(metadata, start_utc, end_utc)
            payload["status"] = "partial_failure" if result.get("detail") == "partial_failure" else "success"
            for field in ("frames", "planned"):
                value = result.get(field)
                if value is not None:
                    payload[field] = value
            rig_trace.trace_event("camera.trigger_prepared", payload)
            return result
        if operation == "shoot_speed_list":
            speeds = params.get("speeds")
            if not isinstance(speeds, list) or any(
                not isinstance(item, str) for item in speeds
            ):
                raise IpcError("INVALID_REQUEST", "speeds must be an array of strings")
            photo_num_start = params.get("photo_num_start", 0)
            if isinstance(photo_num_start, bool) or not isinstance(photo_num_start, int):
                raise IpcError("INVALID_REQUEST", "photo_num_start must be an integer")
            override = params.get("slowest_override_seconds")
            if override is not None and not self._is_number(override):
                raise IpcError(
                    "INVALID_REQUEST", "slowest_override_seconds must be a number"
                )
            deadline = self._deadline(params.get("deadline"))
            monotonic_deadline = (
                self._positive_number(
                    params["deadline_monotonic"],
                    "deadline_monotonic",
                )
                if params.get("deadline_monotonic") is not None
                else None
            )
            rig_id, worker = self._worker(params, allowed=allowed)
            metadata = {
                "rig_id": rig_id,
                "speeds": speeds,
                "photo_num_start": photo_num_start,
                "phase": None,
                "target_time": None,
            }
            if deadline is not None:
                metadata["deadline"] = deadline.isoformat()
            start_utc = datetime.now(timezone.utc)
            try:
                shoot_kwargs = {
                    "photo_num_start": photo_num_start,
                    "deadline": deadline,
                    "slowest_override_seconds": override,
                }
                if monotonic_deadline is not None:
                    shoot_kwargs["monotonic_deadline"] = monotonic_deadline
                result = self._call_worker(
                    worker.shoot_speed_list,
                    speeds,
                    **shoot_kwargs,
                )
            except IpcError as exc:
                end_utc = datetime.now(timezone.utc)
                payload = self._trigger_trace_payload(metadata, start_utc, end_utc)
                payload.update(
                    status="expired" if exc.code == "EXPIRED" else "error",
                    code=exc.code,
                    message=exc.message,
                )
                rig_trace.trace_event("camera.shoot_speed_list", payload)
                raise
            except Exception as exc:
                end_utc = datetime.now(timezone.utc)
                payload = self._trigger_trace_payload(metadata, start_utc, end_utc)
                payload.update(
                    status="error",
                    code="INTERNAL_ERROR",
                    message="camera operation failed",
                )
                rig_trace.trace_event("camera.shoot_speed_list", payload)
                raise IpcError(
                    "INTERNAL_ERROR", "camera operation failed"
                ) from exc

            end_utc = datetime.now(timezone.utc)
            result = self._capture_response(result)
            payload = self._trigger_trace_payload(metadata, start_utc, end_utc)
            payload["status"] = "success"
            for field in ("frames", "planned"):
                value = result.get(field)
                if value is not None:
                    payload[field] = value
            rig_trace.trace_event("camera.shoot_speed_list", payload)
            return result
        raise AssertionError("validated operation was not dispatched")

    @staticmethod
    def _call_worker(method, *args, **kwargs):
        try:
            return method(*args, **kwargs)
        except ExpiredJobError as exc:
            raise IpcError("EXPIRED", "camera worker job expired") from exc
        except BusyDeviceError as exc:
            raise IpcError("BUSY", "camera worker still owns an operation") from exc
        except WorkerTimeoutError as exc:
            # Keep worker internals on the server side.  The stable IPC code
            # is sufficient for client logic; raw worker messages may contain
            # operation names or prior hardware failure details.
            raise IpcError(
                "DEVICE_TIMEOUT",
                "camera worker operation timed out",
            ) from exc
        except WorkerUnavailableError as exc:
            raise IpcError(
                "DEVICE_UNAVAILABLE",
                "camera worker is unavailable",
            ) from exc

    @staticmethod
    def _capture_response(result: Any) -> dict[str, Any]:
        """Convert a camera capture result at the IPC boundary."""
        if isinstance(result, dict):
            return dict(result)

        frames = getattr(result, "frames", None)
        planned = getattr(result, "planned", None)
        detail = getattr(result, "detail", "")
        if (
            isinstance(frames, bool)
            or not isinstance(frames, int)
            or isinstance(planned, bool)
            or not isinstance(planned, int)
            or not isinstance(detail, str)
        ):
            raise IpcError(
                "INVALID_RESPONSE",
                "camera operation returned an invalid capture result",
            )
        response = {"frames": frames, "planned": planned, "detail": detail}
        if detail == "partial_failure":
            response["recovery_required"] = getattr(result, "recovery_required", True) is not False
        return response

    @staticmethod
    def _trigger_trace_payload(metadata, start_utc, end_utc):
        payload = dict(metadata)
        target_time = payload.get("target_time")
        target_utc = (
            datetime.fromisoformat(target_time)
            if isinstance(target_time, str)
            else None
        )
        if target_utc is not None and target_utc.tzinfo is None:
            target_utc = target_utc.replace(tzinfo=timezone.utc)
        return {
            **payload,
            "start_utc": start_utc.isoformat(),
            "end_utc": end_utc.isoformat(),
            "duration_ms": (end_utc - start_utc).total_seconds() * 1000.0,
            "latency_ms": (
                (start_utc - target_utc).total_seconds() * 1000.0
                if target_utc is not None
                else None
            ),
        }

    @staticmethod
    def _valid_iso_string(value: Any) -> bool:
        return (
            isinstance(value, str)
            and _ISO_PATTERN.fullmatch(value) is not None
            and int(value) > 0
        )

    @staticmethod
    def _positive_number(value: Any, field: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise IpcError("POLICY_INVALID", f"{field} must be a positive number")
        converted = float(value)
        if not math.isfinite(converted) or converted <= 0:
            raise IpcError("POLICY_INVALID", f"{field} must be a positive number")
        return converted

    @staticmethod
    def _positive_integer(value: Any, field: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise IpcError("POLICY_INVALID", f"{field} must be a positive integer")
        return value

    def _policy_intent(
        self, rig_id: int, intent: CaptureIntent, policy: dict
    ) -> tuple[CaptureIntent, int, list[str], list[str]]:
        photo = policy.get("photo")
        if not isinstance(photo, dict):
            raise IpcError(
                "POLICY_INVALID",
                "RIG policy snapshot is incomplete",
            )

        iso_max = self._positive_integer(
            photo.get("iso_max"),
            "iso_max",
        )
        iso_compensation_enabled = photo.get(
            "iso_compensation_enabled",
            True,
        )
        if not isinstance(iso_compensation_enabled, bool):
            raise IpcError(
                "POLICY_INVALID",
                "iso_compensation_enabled must be a boolean",
            )
        if intent.phase == "diamond_ring":
            iso_compensation_enabled = False

        with self._state_lock:
            iso_requested = self._rig_iso_targets.get(rig_id)

        if iso_requested is None:
            raise IpcError(
                "POLICY_INVALID",
                "ISO target is missing for RIG",
            )

        try:
            t_max = compute_motion_exposure_ceiling(
                policy,
                intent.target_time,
                sensor_db_path=_SENSOR_DB_PATH,
            )
            if t_max is None:
                raise ValueError(
                    "fixed-trailing exposure ceiling is unavailable"
                )

            return self._materialize_policy_intent(
                intent,
                iso_requested,
                iso_max,
                t_max,
                policy=policy,
                iso_compensation_enabled=iso_compensation_enabled,
            )
        except IpcError:
            raise
        except (
            KeyError,
            OSError,
            OverflowError,
            TypeError,
            ValueError,
        ) as exc:
            raise IpcError(
                "POLICY_INVALID",
                f"anti-trailing policy failed: {exc}",
            ) from exc

    def _field_rotation_policy_intent(
        self, rig_id: int, intent: CaptureIntent, policy: dict
    ) -> tuple[CaptureIntent, int, list[str], list[str]] | None:
        try:
            photo = policy.get("photo")
            if not isinstance(photo, dict):
                raise ValueError(
                    "RIG policy snapshot is incomplete"
                )

            iso_max = self._positive_integer(
                photo.get("iso_max"),
                "iso_max",
            )
            iso_compensation_enabled = photo.get(
                "iso_compensation_enabled",
                True,
            )
            if not isinstance(iso_compensation_enabled, bool):
                raise ValueError(
                    "iso_compensation_enabled must be a boolean"
                )
            if intent.phase == "diamond_ring":
                iso_compensation_enabled = False

            with self._state_lock:
                iso_requested = self._rig_iso_targets.get(rig_id)

            if iso_requested is None:
                raise ValueError(
                    "ISO target is missing for RIG"
                )

            t_max = compute_motion_exposure_ceiling(
                policy,
                intent.target_time,
                sensor_db_path=_SENSOR_DB_PATH,
                # Preserve the existing test/runtime injection point.
                field_rotation_rate_fn=field_rotation_rate_deg_s,
            )

            if t_max is None:
                return None

            return self._materialize_policy_intent(
                intent,
                iso_requested,
                iso_max,
                t_max,
                policy=policy,
                iso_compensation_enabled=iso_compensation_enabled,
            )

        except IpcError as exc:
            reason = exc.message.removeprefix(
                "anti-trailing policy failed: "
            )
            raise IpcError(
                "POLICY_INVALID",
                f"anti-trailing policy failed: {reason}",
            ) from exc

        except (
            FieldRotationSingularityError,
            KeyError,
            OSError,
            OverflowError,
            TypeError,
            ValueError,
        ) as exc:
            raise IpcError(
                "POLICY_INVALID",
                f"anti-trailing policy failed: {exc}",
            ) from exc

    @staticmethod
    def _field_rotation_coordinate(
        value: Any,
        field: str,
        *,
        minimum: float,
        maximum: float,
        minimum_inclusive: bool = True,
        maximum_inclusive: bool = True,
    ) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{field} must be a finite number")
        converted = float(value)
        lower_valid = (
            converted >= minimum if minimum_inclusive else converted > minimum
        )
        upper_valid = (
            converted <= maximum if maximum_inclusive else converted < maximum
        )
        if not math.isfinite(converted) or not lower_valid or not upper_valid:
            left = "[" if minimum_inclusive else "("
            right = "]" if maximum_inclusive else ")"
            raise ValueError(f"{field} must be in {left}{minimum}, {maximum}{right}")
        return converted

    @staticmethod
    def _materialize_policy_intent(
        intent: CaptureIntent,
        iso_requested: int,
        iso_max: int,
        t_max: float,
        *,
        policy: dict,
        iso_compensation_enabled: bool = True,
    ) -> tuple[CaptureIntent, int, list[str], list[str]]:
        try:
            if intent.speeds is not None:
                fastest, slowest, step, regular = (
                    camera_service._normalized_speed_plan(intent.speeds)
                )

                if regular:
                    physical_plan = (
                        True,
                        str(fastest),
                        str(slowest),
                        float(step),
                        None,
                    )
                    physical_speeds = expand_executable_shutters(
                        policy,
                        physical_plan,
                    )
                else:
                    # An irregular explicit list is already a physical plan.
                    # Preserve its exact ordering and duplicates.
                    physical_speeds = [
                        str(speed)
                        for speed in intent.speeds
                    ]
            else:
                if intent.shutter_min is None or intent.shutter_max is None:
                    raise ValueError("intent shutter bounds are incomplete")

                physical_plan = (
                    True,
                    str(intent.shutter_max),
                    str(intent.shutter_min),
                    float(
                        intent.step_ev
                        if intent.step_ev is not None
                        else 1.0
                    ),
                    None,
                )
                physical_speeds = expand_executable_shutters(
                    policy,
                    physical_plan,
                )

            materialized = materialize_exposure_plan(
                speeds=physical_speeds,
                shutter_min=None,
                shutter_max=None,
                step_ev=intent.step_ev,
                iso_requested=iso_requested,
                iso_max=iso_max,
                t_max=t_max,
                iso_compensation_enabled=iso_compensation_enabled,
            )
        except (
            ArithmeticError,
            TypeError,
            ValueError,
        ) as exc:
            raise IpcError(
                "POLICY_INVALID",
                f"anti-trailing policy failed: {exc}",
            ) from exc

        replacement = dataclasses.replace(
            intent,
            shutter_min=None,
            shutter_max=None,
            step_ev=materialized["step_ev"],
            speeds=materialized["speeds"],
            exposure_plan=materialized["exposure_plan"],
        )

        return (
            replacement,
            materialized["iso_applied"],
            materialized["corrections"],
            materialized["warnings"],
        )

    @staticmethod
    def _validate_keys(
        value: dict[str, Any], allowed: set[str], required: set[str], label: str
    ) -> None:
        if any(not isinstance(key, str) for key in value):
            raise IpcError("INVALID_REQUEST", f"{label} keys must be strings")
        if set(value) - allowed:
            raise IpcError("INVALID_REQUEST", f"{label} contains unknown keys")
        if required - set(value):
            raise IpcError("INVALID_REQUEST", f"{label} is missing required keys")

    @staticmethod
    def _is_number(value: Any) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)

    @classmethod
    def _optional_strings(
        cls, params: dict[str, Any], *fields: str, nullable: bool = True
    ) -> None:
        for field in fields:
            value = params.get(field)
            if (
                field in params
                and not isinstance(value, str)
                and not (nullable and value is None)
            ):
                raise IpcError("INVALID_REQUEST", f"{field} must be a string")

    @classmethod
    def _validate_intent(cls, intent: dict[str, Any]) -> None:
        cls._validate_keys(
            intent, _ALLOWED_INTENT_KEYS, _REQUIRED_INTENT_KEYS, "intent"
        )
        for field in ("shutter_min", "shutter_max", "overflow_policy"):
            if intent[field] is not None and not isinstance(intent[field], str):
                raise IpcError("INVALID_REQUEST", f"{field} must be a string or null")
        if intent["step_ev"] is not None and not cls._is_number(intent["step_ev"]):
            raise IpcError("INVALID_REQUEST", "step_ev must be a number or null")
        speeds = intent["speeds"]
        if speeds is not None and (
            not isinstance(speeds, list) or any(not isinstance(item, str) for item in speeds)
        ):
            raise IpcError("INVALID_REQUEST", "speeds must be an array of strings or null")
        if not isinstance(intent["phase"], str):
            raise IpcError("INVALID_REQUEST", "phase must be a string")

        exposure_plan = intent.get("exposure_plan")
        if exposure_plan is None:
            return
        if not isinstance(exposure_plan, list) or not exposure_plan:
            raise IpcError(
                "INVALID_REQUEST",
                "exposure_plan must be a non-empty array or null",
            )
        for index, exposure in enumerate(exposure_plan):
            if not isinstance(exposure, dict):
                raise IpcError(
                    "INVALID_REQUEST",
                    f"exposure_plan[{index}] must be an object",
                )
            cls._validate_keys(
                exposure,
                _ALLOWED_EXPOSURE_KEYS,
                _REQUIRED_EXPOSURE_KEYS,
                f"exposure_plan[{index}]",
            )
            if not isinstance(exposure["shutter"], str) or not exposure["shutter"]:
                raise IpcError(
                    "INVALID_REQUEST",
                    f"exposure_plan[{index}].shutter must be a non-empty string",
                )
            iso = exposure["iso"]
            if not isinstance(iso, int) or isinstance(iso, bool) or iso <= 0:
                raise IpcError(
                    "INVALID_REQUEST",
                    f"exposure_plan[{index}].iso must be a positive integer",
                )
            sequence_group = exposure.get("sequence_group")
            if sequence_group is not None and not isinstance(sequence_group, str):
                raise IpcError(
                    "INVALID_REQUEST",
                    f"exposure_plan[{index}].sequence_group must be a string or null",
                )

    def _validate_session(self, session: Any):
        with self._state_lock:
            if not self._active_sessions and not self._requires_active_session:
                # Compatibility for standalone diagnostic callers that never
                # activate an IPC lease. Runtime-owned servers fail closed.
                return None
            if session not in self._active_sessions:
                raise IpcError("INVALID_SESSION", "camera IPC session is not active")
            return self._active_sessions[session]

    def _worker(self, params: dict[str, Any], *, allowed=None):
        rig_id = params.get("rig_id")
        if not isinstance(rig_id, int) or isinstance(rig_id, bool) or not 1 <= rig_id <= 4:
            raise IpcError("INVALID_RIG", "rig_id must be an integer from 1 to 4")
        if allowed is None:
            # Compatibility for direct in-process calls when exactly one
            # scoped session exists. Normal IPC dispatch supplies its scope.
            with self._state_lock:
                if len(self._active_sessions) == 1:
                    allowed = next(iter(self._active_sessions.values()))
        if allowed is not None and rig_id not in allowed:
            raise IpcError(
                "UNKNOWN_RIG",
                "camera rig is not active in this trigger session",
            )

        worker = self._runtime.get_for_rig(rig_id)
        if worker is None:
            raise IpcError("UNKNOWN_RIG", "camera rig is not active")
        return rig_id, worker

    def _deadline(self, raw: Any) -> datetime | None:
        if raw is None:
            return None
        return self._utc_datetime(raw, "deadline", required=True)

    @staticmethod
    def _intent_datetime(raw: Any, field: str, *, required: bool) -> datetime | None:
        if raw is None and not required:
            return None
        if not isinstance(raw, str):
            raise IpcError("INVALID_REQUEST", f"{field} must be an ISO-8601 string")
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise IpcError("INVALID_REQUEST", f"{field} is not valid ISO-8601") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise IpcError("INVALID_REQUEST", f"{field} must include a UTC offset")
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)

    @staticmethod
    def _utc_datetime(raw: Any, field: str, *, required: bool) -> datetime | None:
        if raw is None and not required:
            return None
        if not isinstance(raw, str):
            raise IpcError(
                "INVALID_DEADLINE", f"{field} must be an ISO-8601 string"
            )
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError as exc:
            raise IpcError(
                "INVALID_DEADLINE", f"{field} is not valid ISO-8601"
            ) from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise IpcError(
                "INVALID_DEADLINE", f"{field} must include a UTC offset"
            )
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)

    @staticmethod
    def _diagnostic_exception_message(exc: BaseException) -> str:
        """Return a bounded, single-line error detail safe for runtime logs."""
        detail = re.sub(r"[\r\n]+", " ", str(exc)).strip()
        detail = re.sub(
            r"(?i)\b(session_id|token_id)\s*=\s*\S+",
            lambda match: f"{match.group(1)}=[redacted]",
            detail,
        )
        if len(detail) > 512:
            detail = detail[:509] + "..."
        class_name = type(exc).__name__
        return f"{class_name}: {detail}" if detail else class_name

    def _safe_log(self, message: str, exc: BaseException) -> None:
        try:
            self._log(f"{message}: {type(exc).__name__}")
        except Exception:
            pass

    @staticmethod
    def _error(code: str, message: str) -> dict[str, Any]:
        return {"ok": False, "error": {"code": code, "message": message}}

    @classmethod
    def _json_value(cls, value: Any) -> Any:
        if dataclasses.is_dataclass(value):
            return cls._json_value(dataclasses.asdict(value))
        if isinstance(value, dict):
            return {str(key): cls._json_value(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [cls._json_value(item) for item in value]
        if isinstance(value, datetime):
            return value.isoformat()
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        raise IpcError("INVALID_RESPONSE", "camera operation returned unsupported data")


__all__ = ["CameraIpcServer", "IpcError", "MAX_MESSAGE_BYTES"]
