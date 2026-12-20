"""Load, validate, and save version 2 multi-rig configuration files.

The module deliberately validates only the minimum shape required by schema v2;
additional keys are preserved by :func:`load` and :func:`save`.
"""

from __future__ import annotations

import json
import os
import tempfile
from os import PathLike
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 2
CIRCUMSTANCE_KEYS = ("C1", "C2", "TMAX", "C3", "C4")
REFERENCE_SITE_KEYS = ("lat", "lon", "alt_m")
DEVICE_KEYS = ("camera", "mount", "focuser")
MIN_RIGS = 1
MAX_RIGS = 4

DEFAULT_MOTION_TOLERANCE_PX = 1.0
DEFAULT_MECHANICAL_VIBRATION_DELAY_S = 2
DEFAULT_ISO_MAX = 6400


def atmospheric_attenuation_enabled(obj: Any) -> bool:
    """Return the global atmospheric attenuation setting from a RIG config."""

    if not isinstance(obj, dict):
        return False
    sequence = obj.get("sequence")
    if not isinstance(sequence, dict):
        return False
    common = sequence.get("common")
    if not isinstance(common, dict):
        return False
    correction = common.get("exposure_correction")
    if not isinstance(correction, dict):
        return False
    return bool(correction.get("atmospheric_attenuation_enabled", False))


FOCUS_MODES = frozenset(("manual", "eaf", "autofocus"))


def focus_mode(rig):
    """Legacy bindings use their external focuser; otherwise default to MF."""
    mode = rig.get("focus_mode")
    if mode is not None:
        return mode
    focuser = (rig.get("devices") or {}).get("focuser")
    return "eaf" if isinstance(focuser, dict) and focuser.get("backend") not in (None, "", "none", "external") else "manual"


def canonical_rig_defaults(
    rig_id: int,
    *,
    atmos_enabled: bool = False,
) -> dict[str, Any]:
    """Build one empty RIG with the canonical optics/photo defaults."""

    return {
        "rig_id": rig_id,
        "name": f"RIG {rig_id}",
        "enabled": False,
        "devices": {
            "camera": None,
            "mount": None,
            "focuser": None,
        },
        "optics": {
            "focal_length_mm": None,
        },
        "photo": {
            "atmos_enabled": bool(atmos_enabled),
            "atmos_replace_enabled": False,
            "anti_trailing_enabled": False,
            "mechanical_vibration_enabled": False,
            "mechanical_vibration_delay_s": DEFAULT_MECHANICAL_VIBRATION_DELAY_S,
            "motion_tolerance_px": DEFAULT_MOTION_TOLERANCE_PX,
            "iso_compensation_enabled": True,
            "iso_max": DEFAULT_ISO_MAX,
        },
    }


def migrate_indi_onstep_bindings(obj: Any) -> bool:
    """Convert persisted legacy INDI-OnStep bindings to direct serial OnStep.

    The September 2026 generic-INDI migration persisted INDI-specific logical
    identity and server metadata. Those fields must not leak into the direct
    serial plugin: the INDI TCP port is not a serial device path.
    """
    if not isinstance(obj, dict):
        return False

    changed = False
    rigs = obj.get("rigs")
    if not isinstance(rigs, list):
        return False

    indi_only_fields = (
        "device_id",
        "device_name",
        "host",
        "port",
        "driver_exec",
        "driver_name",
        "driver_version",
        "driver_interface",
        "categories",
        "connected",
        "present",
        "pilotable",
        "bindable",
        "transport_locator",
    )

    for rig in rigs:
        if not isinstance(rig, dict):
            continue
        devices = rig.get("devices")
        mount = devices.get("mount") if isinstance(devices, dict) else None
        if not isinstance(mount, dict):
            continue
        if str(mount.get("backend") or "").strip().casefold() != "indi":
            continue

        identity = " ".join(
            str(mount.get(field) or "")
            for field in (
                "driver_exec",
                "driver_name",
                "device_name",
                "model",
            )
        ).casefold()
        if "onstep" not in identity:
            continue

        mount["backend"] = "onstep"
        if not str(mount.get("manufacturer") or "").strip():
            mount["manufacturer"] = "OnStep"

        # Direct OnStep inventory is keyed by the stable serial device path.
        # Do not preserve an INDI/protocol serial that the direct plugin cannot
        # reproduce during later inventory presence matching.
        mount["serial"] = None

        for field in indi_only_fields:
            mount.pop(field, None)
        changed = True

    return changed

def normalize_rig_defaults(obj: Any) -> Any:
    """Fill missing canonical defaults without overwriting stored values."""

    if not isinstance(obj, dict):
        return obj

    global_atmos = atmospheric_attenuation_enabled(obj)
    rigs = obj.get("rigs")
    if not isinstance(rigs, list):
        return obj

    for rig in rigs:
        if not isinstance(rig, dict):
            continue

        optics = rig.get("optics")
        if isinstance(optics, dict):
            optics.setdefault("focal_length_mm", None)

        photo = rig.get("photo")
        if isinstance(photo, dict):
            photo.setdefault("atmos_enabled", global_atmos)
            photo.setdefault("atmos_replace_enabled", False)
            photo.setdefault("anti_trailing_enabled", False)
            photo.setdefault("mechanical_vibration_enabled", False)
            photo.setdefault(
                "mechanical_vibration_delay_s",
                DEFAULT_MECHANICAL_VIBRATION_DELAY_S,
            )
            photo.setdefault(
                "motion_tolerance_px",
                DEFAULT_MOTION_TOLERANCE_PX,
            )
            photo.setdefault("iso_compensation_enabled", True)
            photo.setdefault("iso_max", DEFAULT_ISO_MAX)

    return obj


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _is_number(value: Any) -> bool:
    """Return whether *value* is a JSON-style number (excluding booleans)."""

    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate(obj: Any) -> None:
    """Validate the minimum required shape of a schema v2 configuration.

    ``ValueError`` is raised at the first missing or incorrectly typed field.
    Extra fields are accepted. A successful validation returns ``None``.
    """

    _require(isinstance(obj, dict), "configuration must be an object")
    _require(obj.get("schema_version") == SCHEMA_VERSION, "schema_version must be 2")

    _require("eclipse" in obj, "eclipse must be an object")
    eclipse = obj["eclipse"]
    _require(
        eclipse is None or isinstance(eclipse, dict),
        "eclipse must be an object or null",
    )

    if eclipse is not None:
        _require(
            isinstance(eclipse.get("date"), str),
            "eclipse.date must be a string",
        )

        reference_site = eclipse.get("reference_site")
        _require(
            isinstance(reference_site, dict),
            "eclipse.reference_site must be an object",
        )
        for key in REFERENCE_SITE_KEYS:
            _require(
                _is_number(reference_site.get(key)),
                f"eclipse.reference_site.{key} must be a number",
            )

        circumstances = eclipse.get("circumstances")
        _require(
            isinstance(circumstances, dict),
            "eclipse.circumstances must be an object",
        )

        for key in ("C1", "TMAX", "C4"):
            _require(
                isinstance(circumstances.get(key), str),
                f"eclipse.circumstances.{key} must be a string",
            )

        for key in ("C2", "C3"):
            value = circumstances.get(key)
            _require(
                value is None or isinstance(value, str),
                f"eclipse.circumstances.{key} must be a string or null",
            )

        _require(
            (circumstances.get("C2") is None)
            == (circumstances.get("C3") is None),
            "eclipse.circumstances.C2 and C3 must both be present or null",
        )

    sequence = obj.get("sequence")
    _require(isinstance(sequence, dict), "sequence must be an object")
    _require(isinstance(sequence.get("common"), dict), "sequence.common must be an object")

    rigs = obj.get("rigs")
    _require(isinstance(rigs, list), "rigs must be a list")
    _require(MIN_RIGS <= len(rigs) <= MAX_RIGS, "rigs must contain between 1 and 4 items")
    for index, rig in enumerate(rigs):
        prefix = f"rigs[{index}]"
        _require(isinstance(rig, dict), f"{prefix} must be an object")
        _require(
            isinstance(rig.get("rig_id"), int) and not isinstance(rig.get("rig_id"), bool),
            f"{prefix}.rig_id must be an integer",
        )
        _require(isinstance(rig.get("enabled"), bool), f"{prefix}.enabled must be a boolean")
        _require(isinstance(rig.get("name"), str), f"{prefix}.name must be a string")

        devices = rig.get("devices")
        _require(isinstance(devices, dict), f"{prefix}.devices must be an object")
        camera = devices.get("camera")
        _require(
            camera is None or isinstance(camera, dict),
            f"{prefix}.devices.camera must be an object or null",
        )
        for key in DEVICE_KEYS[1:]:
            _require(
                devices.get(key) is None or isinstance(devices.get(key), dict),
                f"{prefix}.devices.{key} must be an object or null",
            )

        if "focus_mode" in rig:
            _require(isinstance(rig["focus_mode"], str) and rig["focus_mode"] in FOCUS_MODES,
                     f"{prefix}.focus_mode must be manual, eaf or autofocus")
            focuser = devices.get("focuser")
            assigned = isinstance(focuser, dict) and focuser.get("backend") not in (None, "", "none", "external")
            _require((rig["focus_mode"] == "eaf") == assigned,
                     f"{prefix}.focus_mode must agree with the focuser binding")

        mount = devices.get("mount")
        if isinstance(mount, dict):
            mount_fields = {
                "control": {"none", "external", "indi", "onstep"},
                "geometry": {"equatorial", "altaz"},
                "tracking": {"off", "solar", "sidereal"},
            }
            for key, allowed_values in mount_fields.items():
                if key in mount:
                    _require(
                        isinstance(mount[key], str) and mount[key] in allowed_values,
                        f"{prefix}.devices.mount.{key} must be one of "
                        f"{sorted(allowed_values)}",
                    )

        _require(isinstance(rig.get("optics"), dict), f"{prefix}.optics must be an object")
        for field in ("focal_length_mode", "focal_length_source"):
            if field in rig["optics"]:
                _require(rig["optics"][field] in ("auto", "manual"),
                         f"{prefix}.optics.{field} must be auto or manual")


        photo = rig.get("photo")
        _require(isinstance(photo, dict), f"{prefix}.photo must be an object")
        if "mechanical_vibration_enabled" in photo:
            _require(
                isinstance(photo["mechanical_vibration_enabled"], bool),
                f"{prefix}.photo.mechanical_vibration_enabled must be a boolean",
            )
        if "mechanical_vibration_delay_s" in photo:
            delay = photo["mechanical_vibration_delay_s"]
            _require(
                isinstance(delay, int)
                and not isinstance(delay, bool)
                and 0 <= delay <= 5,
                f"{prefix}.photo.mechanical_vibration_delay_s must be an integer from 0 to 5",
            )


def load(path: str | PathLike[str]) -> Any:
    """Read UTF-8 JSON from *path*, validate it, and return the decoded object."""

    with Path(path).open("r", encoding="utf-8") as stream:
        obj = json.load(stream)
    validate(obj)
    normalize_rig_defaults(obj)
    validate(obj)
    return obj


def save(path: str | PathLike[str], obj: Any, *, preserve_owner: bool = False) -> None:
    """Validate *obj* and atomically persist it as indented UTF-8 JSON."""

    validate(obj)
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)

    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)

            json.dump(obj, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())

        if destination.exists():
            existing = destination.stat()
            if preserve_owner and os.geteuid() == 0:
                os.chown(temporary_path, existing.st_uid, existing.st_gid)
            os.chmod(temporary_path, existing.st_mode & 0o777)
        else:
            os.chmod(temporary_path, 0o644)

        os.replace(temporary_path, destination)
        temporary_path = None

        directory_fd = os.open(
            destination.parent,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
        )
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass


def migrate_legacy(state_store: Any, configs_dir: str | PathLike[str]) -> dict[str, Any]:
    """Build a schema v2 configuration from the legacy single-rig state."""

    configs_path = Path(configs_dir)
    devices = state_store.snapshot("devices") or {}
    circumstances_state = state_store.snapshot("circumstances") or {}
    # Reading this snapshot is part of the legacy-state contract even though the
    # capture document itself remains the authoritative source for its content.
    state_store.snapshot("capture")

    circumstances_source: dict[str, Any] = {}
    active_file = circumstances_state.get("active_file")
    if active_file:
        circumstances_file = configs_path / "circumstances" / active_file
        if circumstances_file.exists():
            with circumstances_file.open("r", encoding="utf-8") as stream:
                loaded_circumstances = json.load(stream)
            if isinstance(loaded_circumstances, dict):
                circumstances_source = loaded_circumstances

    capture_source: dict[str, Any] = {}
    camera_config_file = state_store.get("camera_config_file")
    if camera_config_file:
        filename = Path(camera_config_file).name
        for subdir in ("camera_cfg", "capture"):
            candidate = configs_path / subdir / filename
            if candidate.exists():
                with candidate.open("r", encoding="utf-8") as stream:
                    loaded_capture = json.load(stream)
                if isinstance(loaded_capture, dict):
                    capture_source = loaded_capture
                break

    common = {
        key: capture_source[key]
        for key in ("phases", "exposure_correction")
        if key in capture_source
    }
    exposure_correction = capture_source.get("exposure_correction")
    atmos_enabled = bool(
        exposure_correction.get("atmospheric_attenuation_enabled", False)
        if isinstance(exposure_correction, dict)
        else False
    )

    def plugin_id(device_name: str) -> Any:
        device = devices.get(device_name)
        return device.get("plugin") if isinstance(device, dict) else None

    def active_device(device_name: str) -> dict[str, Any] | None:
        device = devices.get(device_name)
        plugin = plugin_id(device_name)
        if not isinstance(device, dict) or device.get("active") is not True:
            return None
        if not plugin or plugin == "none":
            return None
        return {
            "backend": plugin,
            "manufacturer": None,
            "model": None,
            "serial": None,
            "alias": None,
            "fallback_physical_path": None,
        }

    camera_plugin = plugin_id("camera")
    camera_known = bool(camera_plugin and camera_plugin != "none")
    camera = {
        "backend": camera_plugin if camera_known else "none",
        "manufacturer": None,
        "model": None,
        "serial": None,
        "alias": None,
        "fallback_physical_path": None,
    }
    camera_state = devices.get("camera")
    enabled = bool(
        isinstance(camera_state, dict)
        and camera_state.get("active") is True
        and camera_known
    )

    eclipse = None

    location = circumstances_source.get("_circumstances_location")
    eclipse_date = (
        circumstances_source.get("_date")
        or circumstances_source.get("_date_utc")
    )

    if isinstance(location, dict) and eclipse_date:
        eclipse = {
            "date": eclipse_date,
            "reference_site": {
                "lat": location["latitude"],
                "lon": location["longitude"],
                "alt_m": location["altitude_m"],
            },
            "circumstances": {
                key: circumstances_source.get(key)
                for key in CIRCUMSTANCE_KEYS
            },
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "eclipse": eclipse,
        "sequence": {"common": common},
        "rigs": [
            {
                **canonical_rig_defaults(
                    1,
                    atmos_enabled=atmos_enabled,
                ),
                "enabled": enabled,
                "devices": {
                    "camera": camera,
                    "mount": active_device("mount"),
                    "focuser": active_device("focuser"),
                },
            }
        ],
    }
