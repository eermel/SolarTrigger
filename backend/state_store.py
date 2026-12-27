from __future__ import annotations
import copy, json, logging, os, threading
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

DEFAULT_STATE = {
    "gps": {"connected": False, "synced": False, "lat": None, "lon": None,
            "alt": None, "date": None, "satellites": 0, "hdop": None,
            "sync_time": None, "timezone": None, "timezone_name": None,
            "utc_offset_minutes": None, "gps_sync_running": False},
    "camera": {"connected": False, "brand": None, "model": None, "battery": None},
    "eclipse": None,
    "circumstances": {"loaded": False, "active_file": None, "meta": {}},
    "capture": {"loaded": False, "active_file": None, "meta": {}},
    "devices": {
        "camera": {"plugin": "none", "active": False},
        "gps": {"plugin": "none", "active": False},
        "focuser": {"plugin": "none", "active": False},
        "mount": {"plugin": "none", "active": False},
        "updated_at": None,
    },
    "focuser_settings": {
        "mode": "slow", "slow_step": 20, "fast_step": 150, "updated_at": None,
    },
    "ui_config": {
        "debug_tab_visible": True,
        "logs_visible": True,
    },
    "trigger": {
        "running": False,
        "phase": "idle",
        "rigs": {
            str(rig_id): {
                "running": False,
                "phase": "idle",
                "mode": None,
                "speed": None,
            }
            for rig_id in range(1, 5)
        },
    },
    "gps_sync_running": False,
    "calc_running": False,
}

class StateStore:
    """Thread-safe runtime state with explicit persistence boundaries."""
    PERSISTED_KEYS = (
        "gps",
        "camera",
        "eclipse",
        "camera_config_file",
        "circumstances",
        "capture",
        "devices",
        "focuser_settings",
        "ui_config",
    )
    DEVICE_NAMES = ("camera", "gps", "focuser", "mount")

    def __init__(self, path: Path, defaults: dict | None = None):
        self.path = Path(path)
        self.lock = threading.RLock()
        self._defaults = copy.deepcopy(defaults or DEFAULT_STATE)
        self._state = self._load()

    def _load(self) -> dict:
        base = copy.deepcopy(self._defaults)
        if self.path.exists():
            try:
                saved = json.loads(self.path.read_text(encoding="utf-8"))
                for key, val in saved.items():
                    if key == "devices" and isinstance(val, dict):
                        val = self._persistable_devices(val)
                    if isinstance(val, dict) and isinstance(base.get(key), dict):
                        base[key].update(val)
                    else:
                        base[key] = val
            except Exception as exc:
                log.warning(
                    "Unable to load persisted state from %s: %s: %s; "
                    "using defaults.",
                    self.path,
                    type(exc).__name__,
                    exc,
                )
        base["trigger"] = copy.deepcopy(self._defaults["trigger"])
        base["gps_sync_running"] = False
        base["calc_running"] = False
        base.setdefault("gps", {})["gps_sync_running"] = False
        base.setdefault("circumstances", {})["loaded"] = False
        base.setdefault("capture", {})["loaded"] = False
        return base

    def _persistable_devices(self, devices: dict) -> dict:
        persisted = {"updated_at": devices.get("updated_at")}
        for name in self.DEVICE_NAMES:
            device = devices.get(name, {})
            if not isinstance(device, dict):
                device = {}
            persisted[name] = {
                "plugin": device.get("plugin", "none"),
                "active": device.get("active", False),
            }
        return persisted

    @property
    def data(self) -> dict:
        """Compatibility view. Prefer get/update/snapshot for new code."""
        return self._state

    def snapshot(self, key: str | None = None):
        with self.lock:
            value = self._state if key is None else self._state.get(key)
            return copy.deepcopy(value)

    def get(self, key: str, default=None):
        with self.lock:
            return copy.deepcopy(self._state.get(key, default))

    def set(self, key: str, value: Any, persist: bool = False):
        with self.lock:
            self._state[key] = value
        if persist:
            self.save()

    def update_section(self, section: str, values: dict, persist: bool = False):
        with self.lock:
            self._state.setdefault(section, {}).update(values)
            snap = copy.deepcopy(self._state[section])
        if persist:
            self.save()
        return snap

    def update_trigger_rig(self, rig_id: int, values: dict):
        """Atomically update runtime trigger state for one RIG."""
        key = str(rig_id)

        with self.lock:
            trigger = self._state.setdefault(
                "trigger",
                {"running": False, "phase": "idle"},
            )
            rigs = trigger.setdefault("rigs", {})
            rig_state = rigs.setdefault(
                key,
                {
                    "running": False,
                    "phase": "idle",
                    "mode": None,
                    "speed": None,
                },
            )
            rig_state.update(values)

            return copy.deepcopy(rig_state)

    def clear_trigger_capture_health(self, rig_id: int):
        with self.lock:
            self._state.get("trigger", {}).get("rigs", {}).get(str(rig_id), {}).pop("capture_health", None)

    def clear_trigger_failure(self, rig_id: int):
        """Remove stale failure metadata before a new run starts."""
        key = str(rig_id)
        with self.lock:
            trigger = self._state.setdefault(
                "trigger",
                {"running": False, "phase": "idle"},
            )
            rigs = trigger.setdefault("rigs", {})
            rig_state = rigs.setdefault(
                key,
                {
                    "running": False,
                    "phase": "idle",
                    "mode": None,
                    "speed": None,
                },
            )
            for field in ("failure_code", "failure_detail", "exit_code"):
                rig_state.pop(field, None)

    def reset_boot_sensitive(self):
        with self.lock:
            gps = self._state.setdefault("gps", {})
            gps.update({"connected": False, "synced": False, "lat": None, "lon": None,
                        "alt": None, "date": None, "satellites": 0, "hdop": None,
                        "sync_time": None, "timezone": None, "gps_sync_running": False})
            self._state["gps_sync_running"] = False
            self._state["trigger"] = copy.deepcopy(
                self._defaults["trigger"]
            )

    def save(self):
        # Serialize the complete persistence transaction. Atomic replace alone
        # is not sufficient when several application threads save concurrently:
        # they would otherwise share the same .tmp path and an older snapshot
        # could overwrite a newer one after the lock had already been released.
        #
        # The temporary file and parent directory are fsync'ed so a successful
        # return also means the new state survived the kernel page cache. This
        # matters on a field Raspberry Pi which may lose battery power abruptly.
        with self.lock:
            snap = {
                k: copy.deepcopy(self._state.get(k))
                for k in self.PERSISTED_KEYS
                if k in self._state
            }
            if "devices" in snap:
                snap["devices"] = self._persistable_devices(snap["devices"])

            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")

            try:
                with tmp.open("w", encoding="utf-8") as stream:
                    json.dump(
                        snap,
                        stream,
                        indent=2,
                        ensure_ascii=False,
                    )
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())

                os.replace(tmp, self.path)

                directory_fd = os.open(
                    self.path.parent,
                    os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
                )
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
