"""Private persistent registration of Sony Wi-Fi cameras.

The runtime backend is the sole owner. Public projections never include the
username, password or pinned fingerprint. A single private record per MAC is
used for atomic updates of identity and credentials. No browser storage.

Not yet wired into runtime RPC or the UI. Callers must acquire the existing
SolarTrigger device/rig ownership lease before registration or updates in
production; do not use this diagnostic layer while a plan is armed.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
from typing import Callable

from backend.runtime_paths import STATE_DIR
from backend.sony_sdk_client import SonySdkClient, normalize_mac

DEFAULT_DIRECTORY = STATE_DIR / "sony_cameras"
_MAX_RECORD = 16384
_PUBLIC_KEYS = ("schema_version", "device_id", "name", "manufacturer", "model", "backend", "transport", "mac_address", "auto_connect")


class SonyRegistryError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _string(value, maximum, error):
    if not isinstance(value, str) or not value or any(c in value for c in "\r\n\x00"):
        raise SonyRegistryError(error)
    try:
        if len(value.encode("utf-8")) > maximum:
            raise SonyRegistryError(error)
    except UnicodeError:
        raise SonyRegistryError(error) from None
    return value


def _private_fd(fd, *, directory=False):
    st = os.fstat(fd)
    expected_type = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected_type(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise SonyRegistryError("UNSAFE_REGISTRY_PERMISSIONS")
    return st


class SonyCameraRegistry:
    def __init__(self, directory: str | os.PathLike = DEFAULT_DIRECTORY, client_factory: Callable[[], SonySdkClient] = SonySdkClient):
        self.directory = Path(directory)
        self.client_factory = client_factory
        self.directory.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.directory.mkdir(mode=0o700)
        except FileExistsError:
            pass
        with self._directory_fd():
            pass

    @contextmanager
    def _directory_fd(self):
        try:
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError:
            raise SonyRegistryError("UNSAFE_REGISTRY_DIRECTORY") from None
        try:
            _private_fd(fd, directory=True)
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def _filename(mac):
        return normalize_mac(mac).replace(":", "") + ".json"

    @contextmanager
    def _locked(self, mac):
        """Serialize concurrent registration/update across Python processes."""
        name = self._filename(mac) + ".lock"
        with self._directory_fd() as directory:
            fd = os.open(name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
            try:
                _private_fd(fd)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    raise SonyRegistryError("REGISTRATION_BUSY") from None
                yield directory
            finally:
                os.close(fd)

    @staticmethod
    def _validate(record, mac):
        try:
            auth = record["authentication"]
            if (record["schema_version"] != 1 or record["mac_address"] != mac or record["device_id"] != "sony:" + mac or record["backend"] != "sony_sdk" or record["transport"] != "wifi" or record["manufacturer"] != "Sony" or type(record["auto_connect"]) is not bool):
                raise ValueError
            _string(record["name"], 128, "INVALID_RECORD")
            _string(record["model"], 256, "INVALID_RECORD")
            _string(auth["username"], 1024, "INVALID_RECORD")
            _string(auth["password"], 1024, "INVALID_RECORD")
            _string(auth["fingerprint"], 128, "INVALID_RECORD")
            return record
        except (KeyError, TypeError, ValueError, UnicodeError, SonyRegistryError):
            raise SonyRegistryError("INVALID_RECORD") from None

    def _read(self, directory, mac):
        try:
            fd = os.open(self._filename(mac), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return None
        except OSError:
            raise SonyRegistryError("UNSAFE_REGISTRY_FILE") from None
        try:
            st = _private_fd(fd)
            if st.st_size > _MAX_RECORD:
                raise SonyRegistryError("INVALID_RECORD")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                raw = stream.read(_MAX_RECORD + 1)
            if len(raw) > _MAX_RECORD:
                raise SonyRegistryError("INVALID_RECORD")
            try:
                record = json.loads(raw)
            except (ValueError, UnicodeError, RecursionError):
                raise SonyRegistryError("INVALID_RECORD") from None
            return self._validate(record, mac)
        finally:
            os.close(fd)

    def _save(self, directory, mac, record):
        self._validate(record, mac)
        raw = json.dumps(record, ensure_ascii=True, sort_keys=True, indent=2).encode("ascii") + b"\n"
        if len(raw) > _MAX_RECORD:
            raise SonyRegistryError("INVALID_RECORD")
        temporary = "." + self._filename(mac) + "." + secrets.token_hex(12) + ".tmp"
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb", closefd=False) as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._filename(mac), src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
        finally:
            os.close(fd)
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass

    @staticmethod
    def _public(record):
        return {**{key: record[key] for key in _PUBLIC_KEYS}, "registered": True, "fingerprint_registered": True}

    def get(self, mac_address):
        mac = normalize_mac(mac_address)
        with self._directory_fd() as directory:
            record = self._read(directory, mac)
        return self._public(record) if record is not None else None

    def qualification_identity(self, mac_address):
        """Internal identity binding; never expose the pinned fingerprint."""
        mac = normalize_mac(mac_address)
        with self._directory_fd() as directory:
            record = self._read(directory, mac)
        if record is None or record["auto_connect"] is not True:
            return None
        payload = [mac, record["model"], record["authentication"]["fingerprint"]]
        return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()

    def list(self):
        with self._directory_fd() as directory:
            result = []
            for name in sorted(os.listdir(directory)):
                if len(name) != 17 or not name.endswith(".json"):
                    continue
                try:
                    mac = normalize_mac(name[:-5])
                except ValueError:
                    continue
                record = self._read(directory, mac)
                if record is not None:
                    result.append(self._public(record))
            return result

    def discover(self):
        # Never pass credentials or the private record to the UI.
        with self.client_factory() as client:
            discovered = client.discover()
        registered = {d["mac_address"]: d for d in self.list()}
        result = []
        for device in discovered:
            saved = registered.get(device["mac_address"])
            if saved is not None and saved["model"] != device["model"]:
                raise SonyRegistryError("DEVICE_IDENTITY_MISMATCH")
            result.append({**device, **(saved if saved is not None else {"registered": False})})
        return result

    @staticmethod
    def _verify_connection(result, mac, fingerprint=None, model=None):
        try:
            device = result["device"]
            fp = _string(result["fingerprint"], 128, "INVALID_FINGERPRINT")
            if device["mac_address"] != mac or device["transport"] != "wifi" or device["backend"] != "sony_sdk" or device["device_id"] != "sony:" + mac or (model is not None and device["model"] != model):
                raise SonyRegistryError("DEVICE_IDENTITY_MISMATCH")
            if fingerprint is not None and fingerprint != fp:
                raise SonyRegistryError("FINGERPRINT_CHANGED")
            if result["session"]["connected"] is not True or result["properties_ready"] is not True or result["session"]["network_degraded"] is not False:
                raise SonyRegistryError("CAMERA_NOT_READY")
            return device, fp
        except (KeyError, TypeError, ValueError):
            raise SonyRegistryError("INVALID_BRIDGE_RESPONSE") from None

    def register(self, mac_address, name, username, password):
        mac = normalize_mac(mac_address)
        name = _string(name.strip() if isinstance(name, str) else name, 128, "INVALID_CAMERA_NAME")
        username = _string(username, 1024, "INVALID_USERNAME")
        password = _string(password, 1024, "INVALID_PASSWORD")
        with self._locked(mac) as directory:
            if self._read(directory, mac) is not None:
                raise SonyRegistryError("ALREADY_REGISTERED")
            # TOFU: automatically retrieve the fingerprint from the selected
            # camera. Subsequent connections must match the pinned value.
            with self.client_factory() as client:
                result = client.register(mac, username, password)
                device, fp = self._verify_connection(result, mac)
            record = {
                "schema_version": 1,
                "device_id": "sony:" + mac,
                "name": name,
                "manufacturer": "Sony",
                "model": device["model"],
                "backend": "sony_sdk",
                "transport": "wifi",
                "mac_address": mac,
                "auto_connect": True,
                "authentication": {"username": username, "password": password, "fingerprint": fp},
            }
            self._save(directory, mac, record)
            return self._public(record)

    def delete(self, mac_address):
        """Remove only the private registration, never characterization data."""
        mac = normalize_mac(mac_address)
        with self._locked(mac) as directory:
            if self._read(directory, mac) is None:
                raise SonyRegistryError("NOT_REGISTERED")
            os.unlink(self._filename(mac), dir_fd=directory)
            os.fsync(directory)

    def rename(self, mac_address, name):
        mac = normalize_mac(mac_address)
        name = _string(name.strip() if isinstance(name, str) else name, 128, "INVALID_CAMERA_NAME")
        with self._locked(mac) as directory:
            record = self._read(directory, mac)
            if record is None:
                raise SonyRegistryError("NOT_REGISTERED")
            record["name"] = name
            self._save(directory, mac, record)
            return self._public(record)

    def update_credentials(self, mac_address, username, password):
        mac = normalize_mac(mac_address)
        username = _string(username, 1024, "INVALID_USERNAME")
        password = _string(password, 1024, "INVALID_PASSWORD")
        with self._locked(mac) as directory:
            record = self._read(directory, mac)
            if record is None:
                raise SonyRegistryError("NOT_REGISTERED")
            fp = record["authentication"]["fingerprint"]
            with self.client_factory() as client:
                result = client.connect(mac, username, password, fp)
                self._verify_connection(result, mac, fp, record["model"])
            record["authentication"] = {"username": username, "password": password, "fingerprint": fp}
            self._save(directory, mac, record)
            return self._public(record)

    def open_registered(self, mac_address):
        """Connect using pinned credentials. Caller owns the returned client."""
        mac = normalize_mac(mac_address)
        with self._locked(mac) as directory:
            record = self._read(directory, mac)
            if record is None:
                raise SonyRegistryError("NOT_REGISTERED")
            auth = record["authentication"]
            client = self.client_factory()
            try:
                result = client.connect(mac, auth["username"], auth["password"], auth["fingerprint"])
                self._verify_connection(result, mac, auth["fingerprint"], record["model"])
                return client
            except BaseException:
                client.close()
                raise
