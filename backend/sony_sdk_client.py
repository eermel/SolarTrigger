"""Private local RPC transport for the experimental Sony SDK bridge.

One C++ process owns one camera session. This client is not yet a CameraService
plugin and must not be used by a running eclipse plan. The native bridge owns
capture pending markers and never replays requests; a transport failure closes
this client permanently. No credentials in argv, stdout/stderr or logs.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time
from typing import Any

MAX_REQUEST = 65536
MAX_RESPONSE = 4 * 1024 * 1024
DEFAULT_BINARY = Path(__file__).resolve().parents[1] / "native/sony_sdk/build-native/sony-sdk-bridge"
_MAC = re.compile(r"(?:[0-9a-fA-F]{12}|(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}|(?:[0-9a-fA-F]{2}-){5}[0-9a-fA-F]{2})\Z")
_OPERATION = re.compile(r"[a-z_]{1,32}\Z")
_ERRORS = frozenset({"INVALID_REQUEST", "INVALID_MAC", "INVALID_CREDENTIALS", "DEVICE_BUSY", "DEVICE_NOT_FOUND", "AMBIGUOUS_DEVICE", "FINGERPRINT_CHANGED", "CONNECTION_FAILED", "SDK_OPERATION_FAILED", "NOT_CONNECTED", "SESSION_ACTIVE", "UNKNOWN_OPERATION", "RESPONSE_TOO_LARGE", "CAMERA_NOT_READY", "STALE_PREPARATION", "EXPIRED", "CAMERA_TIME_SYNC_UNSUPPORTED"})
# Fixed native stages; arbitrary SDK messages are still rejected.
_ERRORS |= frozenset("INITIALIZATION_FAILED_" + stage for stage in (
    "Session", "FocusMode", "AFWithShutter", "PreAF", "ExposureProgramMode",
    "TimeShiftShooting", "LongExposureNR", "ShutterType", "DriveMode",
    "WhiteBalance", "FileType", "StillImageStoreDestination",
    "RAW_FileCompressionType", "Readback",
))


def normalize_mac(value: str) -> str:
    if not isinstance(value, str) or not _MAC.fullmatch(value):
        raise ValueError("Invalid camera MAC address")
    compact = value.replace(":", "").replace("-", "").upper()
    return ":".join(compact[i:i + 2] for i in range(0, 12, 2))


class SonyBridgeError(RuntimeError):
    """Fixed, non-sensitive message; never echo arguments or native stderr."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class SonySdkClient:
    """Single-owner private socketpair, bounded requests, no automatic retry."""

    def __init__(self, binary: str | os.PathLike = DEFAULT_BINARY, *, allow_mock=False, startup_timeout_s=15.0):
        self._lock = threading.RLock()
        self._buffer = bytearray()
        self._socket: socket.socket | None = None
        self._process: subprocess.Popen | None = None
        parent, child = socket.socketpair()
        try:
            path = Path(binary).resolve(strict=True)
            self._process = subprocess.Popen(
                [str(path), str(child.fileno()), str(os.getpid())],
                cwd=path.parent,
                pass_fds=(child.fileno(),),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            self._socket = parent
        except (OSError, ValueError):
            parent.close()
            raise SonyBridgeError("BRIDGE_START_FAILED") from None
        finally:
            child.close()
        try:
            hello = self.call("hello", timeout_s=startup_timeout_s)
            expected = "mock" if allow_mock else "native"
            if not isinstance(hello, dict) or hello.get("protocol") != 1 or hello.get("mode") != expected or hello.get("scope") != "diagnostics":
                raise SonyBridgeError("INCOMPATIBLE_BRIDGE")
        except BaseException:
            self.close()
            raise

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    def _abort(self) -> None:
        """Called under lock. A lost response means outcome unknown; never retry."""
        sock, self._socket = self._socket, None
        if sock is not None:
            sock.close()
        self._buffer.clear()
        process, self._process = self._process, None
        if process is not None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)

    @staticmethod
    def _remaining(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    def call(self, operation: str, *args: str | int, timeout_s: float = 15.0) -> Any:
        if not isinstance(operation, str) or not _OPERATION.fullmatch(operation) or len(args) > 7:
            raise ValueError("Invalid Sony operation")
        timeout_s = float(timeout_s)
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("Invalid Sony operation timeout")
        encoded = [operation.encode("ascii")]
        for arg in args:
            if type(arg) not in (str, int):
                raise ValueError("Invalid Sony operation argument")
            raw = str(arg).encode("utf-8")
            if b"\x00" in raw:
                raise ValueError("Invalid Sony operation argument")
            encoded.append(raw.hex().encode("ascii"))
        request = b"\t".join(encoded) + b"\n"
        if len(request) > MAX_REQUEST:
            raise ValueError("Sony operation request too large")
        with self._lock:
            sock = self._socket
            if sock is None:
                raise SonyBridgeError("BRIDGE_CLOSED")
            deadline = time.monotonic() + timeout_s
            try:
                sock.settimeout(self._remaining(deadline))
                sock.sendall(request)
                while b"\n" not in self._buffer:
                    if len(self._buffer) > MAX_RESPONSE:
                        raise ValueError
                    sock.settimeout(self._remaining(deadline))
                    block = sock.recv(65536)
                    if not block:
                        raise EOFError
                    self._buffer.extend(block)
                line, sep, remainder = self._buffer.partition(b"\n")
                if not sep or len(line) > MAX_RESPONSE or remainder:
                    raise ValueError
                self._buffer.clear()
                response = json.loads(line)
                if not isinstance(response, dict) or type(response.get("ok")) is not bool:
                    raise ValueError
                if response["ok"] and "result" not in response:
                    raise ValueError
                if not response["ok"] and response.get("error") not in _ERRORS:
                    raise ValueError
            except (TimeoutError, OSError, EOFError, ValueError, UnicodeError, RecursionError):
                self._abort()
                raise SonyBridgeError("BRIDGE_OUTCOME_UNKNOWN") from None
            except BaseException:
                self._abort()
                raise
            if not response["ok"]:
                raise SonyBridgeError(response["error"])
            return response["result"]

    def discover(self):
        return self.call("discover")

    def register(self, mac_address: str, username: str, password: str):
        return self._connect("register", normalize_mac(mac_address), username, password)

    def connect(self, mac_address: str, username: str, password: str, fingerprint: str):
        return self._connect("connect", normalize_mac(mac_address), username, password, fingerprint)

    def _connect(self, operation, *args):
        # No retry on auth failures. Dispose of the SDK process even if the
        # connect attempt failed after a native handle was allocated.
        try:
            return self.call(operation, *args, timeout_s=45)
        except BaseException:
            self.close()
            raise

    def capture(self, count: int, minimum_timeout_s: int = 30, *, timeout_s: float = 3650):
        """Diagnostic capture, changes RAW/MF/card/drive. Not a scheduler primitive."""
        if type(count) is not int or count not in (1, 3, 5, 9):
            raise ValueError("Unsupported Sony capture count")
        if type(minimum_timeout_s) is not int or not 1 <= minimum_timeout_s <= 300:
            raise ValueError("Invalid Sony capture budget")
        return self.call("capture", count, minimum_timeout_s, timeout_s=timeout_s)

    def close(self):
        with self._lock:
            if self._socket is not None:
                try:
                    self.call("quit", timeout_s=2)
                except SonyBridgeError:
                    pass
            if self._socket is not None:
                self._socket.close()
                self._socket = None
            process = self._process
            if process is not None:
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self._abort()
                else:
                    self._process = None
            self._buffer.clear()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
