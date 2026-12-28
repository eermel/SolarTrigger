"""Client for the local camera worker JSON-lines IPC protocol."""

from __future__ import annotations

import dataclasses
import json
import math
import re
import socket
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from backend.camera_ipc_server import MAX_MESSAGE_BYTES


def _log(message: str) -> None:
    """Emit a client diagnostic without buffering it behind eclipse output."""

    print(message, flush=True)


class CameraIpcError(Exception):
    """A stable, operation-scoped failure returned by camera IPC."""

    def __init__(self, code: str, operation: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.operation = operation
        self.message = message
        self.logged = False
        self.initialization_pending = False


def _sanitized_log_value(value: Any, secrets: tuple[str, ...] = ()) -> str:
    """Return one printable field value with IPC credentials removed."""

    text = "".join(
        " " if unicodedata.category(character).startswith("C") else character
        for character in str(value)
    )
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    text = re.sub(
        r"(?i)(?:session_id|token_id)(?:\s*[:=]\s*|\s+)[^\s,;]+",
        "[redacted]",
        text,
    )
    text = re.sub(r"(?i)session_id|token_id", "[redacted]", text)
    return " ".join(text.split()) or "none"


class CameraIpcClient:
    """Make isolated request/response calls to a camera IPC server."""

    MAX_MESSAGE_BYTES = MAX_MESSAGE_BYTES
    DEFAULT_TIMEOUT_S = 5.0
    CONTROL_TIMEOUT_S = 30.0
    CAPTURE_TIMEOUT_S = 120.0
    DEADLINE_RESPONSE_GRACE_S = 2.0

    def __init__(
        self,
        socket_path: str | Path,
        session_id: str,
        log_fn: Callable[[str], None] = _log,
        clock=None,
    ) -> None:
        self.socket_path = str(socket_path)
        self.session_id = session_id
        self._log = log_fn
        self._clock = clock
        self._log_lock = threading.Lock()
        self._pending_initializations = set()

    def ping(self, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> dict[str, Any]:
        return self._call("ping", {}, timeout_s=timeout_s)

    def list_active_camera_rigs(
        self, *, timeout_s: float = DEFAULT_TIMEOUT_S
    ) -> dict[str, list[int]]:
        result = self._call("list_active_camera_rigs", {}, timeout_s=timeout_s)
        rig_ids = result.get("rig_ids") if isinstance(result, dict) else None
        if not isinstance(rig_ids, list) or any(
            not isinstance(rig_id, int) or isinstance(rig_id, bool)
            for rig_id in rig_ids
        ):
            self._fail("INVALID_RESPONSE", "list_active_camera_rigs", "invalid rig list")
        return result

    def list_rigs(
        self, *, timeout_s: float = DEFAULT_TIMEOUT_S
    ) -> dict[str, list[int]]:
        """Compatibility shorthand for the protocol's rig-list operation."""

        return self.list_active_camera_rigs(timeout_s=timeout_s)

    def initialize(
        self,
        rig_id: int,
        *,
        aperture: str | None = None,
        iso: str | None = None,
        image_format: str = "RAW",
        white_balance: str = "Daylight",
        timeout_s: float = CONTROL_TIMEOUT_S,
        allow_initialization_pending: bool = False,
    ) -> Any:
        return self._call(
            "camera.initialize",
            {
                "rig_id": rig_id,
                "aperture": aperture,
                "iso": iso,
                "image_format": image_format,
                "white_balance": white_balance,
            },
            timeout_s=timeout_s,
            **({"allow_initialization_pending": True} if allow_initialization_pending else {}),
        )

    def initialize_camera(self, rig_id: int, **kwargs: Any) -> Any:
        """Compatibility name matching the dotted ``camera.initialize`` op."""

        return self.initialize(rig_id, **kwargs)

    def apply_phase_settings(
        self,
        rig_id: int,
        *,
        aperture: str | None = None,
        iso: str | None = None,
        timeout_s: float = CONTROL_TIMEOUT_S,
    ) -> Any:
        return self._call(
            "apply_phase_settings",
            {"rig_id": rig_id, "aperture": aperture, "iso": iso},
            timeout_s=timeout_s,
        )

    def preflight(
        self,
        rig_id: int,
        required_state: dict[str, Any] | None = None,
        *,
        timeout_s: float = 15.0,
    ) -> Any:
        return self._call(
            "camera.preflight",
            {
                "rig_id": rig_id,
                "required_state": dict(required_state or {}),
            },
            timeout_s=timeout_s,
        )

    def get_parameter(
        self,
        rig_id: int,
        parameter: str,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> Any:
        result = self._call(
            "camera.get_parameter",
            {"rig_id": rig_id, "parameter": parameter},
            timeout_s=timeout_s,
        )
        if not isinstance(result, dict) or "value" not in result:
            self._fail(
                "INVALID_RESPONSE",
                "camera.get_parameter",
                "camera parameter response is invalid",
                rig_id=rig_id,
            )
        return result["value"]

    def set_parameter(
        self,
        rig_id: int,
        parameter: str,
        value: Any,
        *,
        fallback_parameter: str | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        scheduled: bool = False,
    ) -> Any:
        return self._call(
            "camera.set_parameter",
            {
                **({"start_before_monotonic": time.monotonic() + .1} if scheduled else {}),
                "rig_id": rig_id,
                "parameter": parameter,
                "value": value,
                "fallback_parameter": fallback_parameter,
            },
            timeout_s=timeout_s,
        )

    def execute_photo(
        self,
        rig_id: int,
        params: dict[str, Any],
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        scheduled: bool = False,
    ) -> Any:
        return self._call(
            "camera.execute_photo",
            {
                **({"start_before_monotonic": time.monotonic() + .1} if scheduled else {}),
                "rig_id": rig_id,
                "params": params,
            },
            timeout_s=timeout_s,
        )

    def prepare_capture(
        self,
        rig_id: int,
        intent: Any,
        *,
        timeout_s: float = CONTROL_TIMEOUT_S,
    ) -> Any:
        return self._call(
            "prepare_capture",
            {"rig_id": rig_id, "intent": self._json_value(intent)},
            timeout_s=timeout_s,
        )

    def discard_prepared(
        self,
        rig_id: int,
        token_id: str,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
    ) -> Any:
        return self._call(
            "discard_prepared",
            {
                "rig_id": rig_id,
                "token_id": token_id,
            },
            timeout_s=timeout_s,
        )

    def trigger_prepared(
        self,
        rig_id: int,
        token_id: str,
        *,
        deadline: datetime | None = None,
        timeout_s: float = CAPTURE_TIMEOUT_S,
        await_atomic: bool = False,
    ) -> Any:
        monotonic_deadline = self._deadline_monotonic(
            deadline,
            "trigger_prepared",
            rig_id=rig_id,
        )
        params = {
            "rig_id": rig_id,
            "token_id": token_id,
            "deadline": self._deadline_value(
                deadline, "trigger_prepared", rig_id=rig_id
            ),
            "deadline_monotonic": monotonic_deadline,
        }
        if await_atomic and monotonic_deadline is not None:
            # Admission is still enforced by the server / native SDK. Only
            # the response wait can extend past a phase boundary, so an
            # admitted PHOTO is never made ambiguous by a client timeout.
            if monotonic_deadline <= time.monotonic():
                self._raise("TIMEOUT", "trigger_prepared", "deadline has passed", rig_id)
            return self._call("trigger_prepared", params, timeout_s=timeout_s)
        if monotonic_deadline is None:
            return self._call(
                "trigger_prepared",
                params,
                timeout_s=timeout_s,
            )
        return self._call(
            "trigger_prepared",
            params,
            timeout_s=timeout_s,
            deadline_monotonic=monotonic_deadline,
        )

    def shoot_speed_list(
        self,
        rig_id: int,
        speeds: list[str],
        *,
        photo_num_start: int = 0,
        deadline: datetime | None = None,
        slowest_override_seconds: float | None = None,
        timeout_s: float = CAPTURE_TIMEOUT_S,
    ) -> Any:
        monotonic_deadline = self._deadline_monotonic(
            deadline,
            "shoot_speed_list",
            rig_id=rig_id,
        )
        params = {
            "rig_id": rig_id,
            "speeds": speeds,
            "photo_num_start": photo_num_start,
            "deadline": self._deadline_value(
                deadline, "shoot_speed_list", rig_id=rig_id
            ),
            "deadline_monotonic": monotonic_deadline,
            "slowest_override_seconds": slowest_override_seconds,
        }
        if monotonic_deadline is None:
            return self._call(
                "shoot_speed_list",
                params,
                timeout_s=timeout_s,
            )
        return self._call(
            "shoot_speed_list",
            params,
            timeout_s=timeout_s,
            deadline_monotonic=monotonic_deadline,
        )

    def _call(
        self,
        operation: str,
        params: dict[str, Any],
        *,
        timeout_s: float,
        deadline_monotonic: float | None = None,
        allow_initialization_pending: bool = False,
    ) -> Any:
        rig_id = params.get("rig_id")
        if not isinstance(rig_id, int) or isinstance(rig_id, bool):
            rig_id = None
        try:
            timeout = self._effective_timeout(
                timeout_s,
                deadline_monotonic=deadline_monotonic,
            )
            request = json.dumps(
                {
                    "operation": operation,
                    "params": params,
                    "session_id": self.session_id,
                },
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
            if len(request) > MAX_MESSAGE_BYTES:
                self._raise(
                    "MESSAGE_TOO_LARGE", operation, "request exceeds size limit", rig_id
                )

            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(timeout)
                connection.connect(self.socket_path)
                connection.sendall(request + b"\n")
                response = self._read_response(connection, operation, rig_id)
        except CameraIpcError:
            raise
        except ValueError as exc:
            self._fail("INVALID_REQUEST", operation, str(exc), exc, rig_id)
        except (socket.timeout, TimeoutError) as exc:
            self._fail("TIMEOUT", operation, "camera IPC request timed out", exc, rig_id)
        except (OSError, EOFError) as exc:
            self._fail("IPC_UNAVAILABLE", operation, "camera IPC is unavailable", exc, rig_id)

        if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
            self._fail(
                "INVALID_RESPONSE", operation, "invalid camera IPC response", rig_id=rig_id
            )
        if response["ok"]:
            if set(response) != {"ok", "result"}:
                self._fail(
                    "INVALID_RESPONSE",
                    operation,
                    "camera IPC result is missing",
                    rig_id=rig_id,
                )
            if operation == "camera.initialize":
                with self._log_lock:
                    self._pending_initializations.discard(rig_id)
            return response["result"]

        if set(response) != {"ok", "error"}:
            self._fail(
                "INVALID_RESPONSE", operation, "camera IPC error is invalid", rig_id=rig_id
            )
        error = response.get("error")
        if not isinstance(error, dict) or set(error) != {"code", "message"}:
            self._fail(
                "INVALID_RESPONSE", operation, "camera IPC error is invalid", rig_id=rig_id
            )
        code, message = error.get("code"), error.get("message")
        if not isinstance(code, str) or not code or not isinstance(message, str):
            self._fail(
                "INVALID_RESPONSE", operation, "camera IPC error is invalid", rig_id=rig_id
            )
        token_id = params.get("token_id")
        sensitive_values = (token_id,) if isinstance(token_id, str) else ()
        self._fail(
            code,
            operation,
            message,
            rig_id=rig_id,
            sensitive_values=sensitive_values,
            initialization_pending=(
                allow_initialization_pending
                and operation == "camera.initialize"
                and code == "BUSY"
            ),
        )

    def _read_response(
        self, connection: socket.socket, operation: str, rig_id: int | None
    ) -> Any:
        data = bytearray()
        while True:
            chunk = connection.recv(min(4096, MAX_MESSAGE_BYTES + 1 - len(data)))
            if not chunk:
                raise EOFError("connection closed before a complete response")
            data.extend(chunk)
            newline = data.find(b"\n")
            if newline >= 0:
                if newline > MAX_MESSAGE_BYTES:
                    self._raise(
                        "MESSAGE_TOO_LARGE", operation, "response exceeds size limit", rig_id
                    )
                if data[newline + 1 :]:
                    self._raise(
                        "INVALID_RESPONSE", operation, "multiple responses received", rig_id
                    )
                payload = bytes(data[:newline])
                break
            if len(data) > MAX_MESSAGE_BYTES:
                self._raise(
                    "MESSAGE_TOO_LARGE", operation, "response exceeds size limit", rig_id
                )
        try:
            return json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._fail(
                "INVALID_RESPONSE",
                operation,
                "response is not valid JSON",
                exc,
                rig_id,
            )

    @staticmethod
    def _effective_timeout(
        timeout_s: float,
        *,
        deadline_monotonic: float | None = None,
    ) -> float:
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
            raise ValueError("timeout_s must be a positive number")
        timeout = float(timeout_s)
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout_s must be a positive finite number")
        if deadline_monotonic is not None:
            if (
                isinstance(deadline_monotonic, bool)
                or not isinstance(deadline_monotonic, (int, float))
            ):
                raise ValueError("deadline_monotonic must be a number")
            deadline_value = float(deadline_monotonic)
            if not math.isfinite(deadline_value):
                raise ValueError("deadline_monotonic must be finite")
            remaining = deadline_value - time.monotonic()
            if remaining <= 0:
                raise socket.timeout("deadline has passed")

            # The hard deadline constrains camera execution on the server.
            # Do not make the client socket expire at that exact instant:
            # a capture may have completed safely just before the deadline
            # while its JSON response is still crossing the local IPC socket.
            # Waiting a short response-only grace avoids turning a successful
            # photo into an ambiguous TIMEOUT that the scheduler may retry.
            timeout = min(
                timeout,
                remaining + CameraIpcClient.DEADLINE_RESPONSE_GRACE_S,
            )
        return timeout

    def _deadline_monotonic(
        self,
        deadline: datetime | None,
        operation: str,
        *,
        rig_id: int | None = None,
    ) -> float | None:
        if deadline is None:
            return None
        self._deadline_value(deadline, operation, rig_id=rig_id)
        if self._clock is None:
            self._fail(
                "INVALID_DEADLINE",
                operation,
                "execution clock is not configured",
                rig_id=rig_id,
            )
        runtime_deadline = (
            deadline.astimezone(timezone.utc).replace(tzinfo=None)
        )
        return time.monotonic() + float(
            self._clock.remaining(runtime_deadline)
        )

    def _deadline_value(
        self, deadline: datetime | None, operation: str, *, rig_id: int | None = None
    ) -> str | None:
        if deadline is None:
            return None
        if (
            not isinstance(deadline, datetime)
            or deadline.tzinfo is None
            or deadline.utcoffset() is None
        ):
            self._fail(
                "INVALID_DEADLINE",
                operation,
                "deadline must be an aware datetime",
                rig_id=rig_id,
            )
        return deadline.astimezone(timezone.utc).isoformat()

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
        return value

    def _raise(
        self, code: str, operation: str, message: str, rig_id: int | None = None
    ) -> None:
        self._fail(code, operation, message, rig_id=rig_id)

    def _fail(
        self,
        code: str,
        operation: str,
        message: str,
        cause: BaseException | None = None,
        rig_id: int | None = None,
        sensitive_values: tuple[str, ...] = (),
        initialization_pending: bool = False,
    ) -> None:
        secrets = (self.session_id, *sensitive_values)
        safe_code = _sanitized_log_value(code, secrets)
        safe_operation = _sanitized_log_value(operation, secrets)
        safe_rig_id = (
            "none" if rig_id is None else _sanitized_log_value(rig_id, secrets)
        )
        safe_message = _sanitized_log_value(message, secrets)
        error = CameraIpcError(code, operation, message)
        error.initialization_pending = initialization_pending
        try:
            with self._log_lock:
                if initialization_pending:
                    if rig_id not in self._pending_initializations:
                        self._log(
                            "INFO Camera initialization in progress; "
                            f"rig_id={safe_rig_id}; awaiting confirmation"
                        )
                        self._pending_initializations.add(rig_id)
                elif code in {"STOP_REQUESTED", "CAPTURE_PREEMPTED"}:
                    reason = "stopped" if code == "STOP_REQUESTED" else "preempted"
                    self._log(f"INFO Camera capture admission {reason}; rig_id={safe_rig_id}")
                else:
                    if operation == "camera.initialize":
                        self._pending_initializations.discard(rig_id)
                    self._log(
                        f"CAMERA_IPC_ERROR code={safe_code} operation={safe_operation} "
                        f"rig_id={safe_rig_id} message={safe_message}"
                    )
                error.logged = True
        except Exception:
            pass
        if cause is None:
            raise error
        raise error from cause


__all__ = ["CameraIpcClient", "CameraIpcError", "MAX_MESSAGE_BYTES"]
