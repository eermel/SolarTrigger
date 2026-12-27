"""Runtime-only, multi-instance inventory of bindable hardware devices.

Discovery is deliberately explicit: :func:`get_cached_inventory` only returns
the last snapshot, while :func:`refresh_inventory` performs one provider pass.
USB bus/device addresses are retained only as transient transport locators.
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import re
import threading
import time
from typing import Any, Iterable, Mapping

from backend.device_identity import is_usb_bus_device


RIG_CATEGORIES = ("camera", "mount", "focuser")
CATEGORIES = (*RIG_CATEGORIES, "astro")
SYSFS_USB_DEVICES = Path("/sys/bus/usb/devices")
_USB_LOCATOR = re.compile(r"^usb:(\d+),(\d+)$")
_cache_lock = threading.Lock()
_refresh_lock = threading.Lock()
_cache: dict[str, list[dict[str, Any]]] = {name: [] for name in CATEGORIES}
_indi_catalog_refreshed_at = 0.0


def get_cached_inventory() -> dict[str, list[dict[str, Any]]]:
    """Return an isolated copy of the latest snapshot without probing."""

    with _cache_lock:
        return deepcopy(_cache)


def usb_presence_signature() -> tuple[tuple[str, str, str, str], ...]:
    """Return a cheap signature of the current USB device topology.

    This intentionally reads sysfs only: no gphoto2, INDI, serial or vendor
    SDK call is made.  The browser can therefore poll it at 1 Hz and request a
    full inventory refresh only when the physical USB topology changes.
    """

    entries = []
    try:
        candidates = sorted(SYSFS_USB_DEVICES.iterdir(), key=lambda path: path.name)
    except OSError:
        return ()

    for path in candidates:
        if not re.fullmatch(r"\d+-[\d.]+", path.name):
            continue
        vendor = _read(path / "idVendor")
        product = _read(path / "idProduct")
        if not vendor or not product:
            continue
        entries.append((
            path.name,
            vendor.casefold(),
            product.casefold(),
            _read(path / "serial") or "",
        ))
    return tuple(entries)


def usb_device_details(*, gps_present: bool) -> list[dict[str, Any]]:
    """Present recognized Solar Trigger USB cameras and GPS, without probing.

    The camera inventory is populated by the explicit device refresh. Check
    current sysfs presence so a removed camera is not displayed as detected.
    The GPS flag comes from the existing stable /dev/gps0 presence detector.
    """
    devices = []
    if gps_present:
        devices.append({
            "category": "gps",
            "label": "GPS USB",
            "detail": "/dev/gps0",
        })
    for camera in get_cached_inventory()["camera"]:
        locator = camera.get("transport_locator")
        if not camera.get("present") or not _USB_LOCATOR.fullmatch(str(locator or "")):
            continue
        identity = _usb_identity(locator)
        if not identity.get("physical_path"):
            continue
        serial = camera.get("serial")
        if serial and identity.get("serial") and serial != identity["serial"]:
            continue
        physical_path = camera.get("fallback_physical_path")
        if physical_path and physical_path != identity["physical_path"]:
            continue
        devices.append({
            "category": "camera",
            "label": camera.get("display_label") or _label_base(camera),
            "detail": f"Serial: {serial}" if serial else "USB camera",
        })
    return devices


def refresh_inventory(
    *,
    reserved_mounts: Iterable[Mapping[str, Any]] | None = None,
    reserved_focusers: Iterable[Mapping[str, Any]] | None = None,
    reuse_recent_indi_s: float = 0.0,
    indi_provisioner=None,
) -> dict[str, list[dict[str, Any]]]:
    """Perform one explicit discovery pass and atomically replace the cache.

    INDI is queried once and becomes the primary astronomical equipment
    catalogue. DSLR/mirrorless cameras remain on the gphoto2 path.

    Concurrent refreshes are serialized so browser reloads/hot-plug refreshes
    cannot race the same INDI device state.  Callers may explicitly reuse a
    very recent INDI catalogue; manual refreshes keep the default of zero and
    therefore always perform a fresh INDI discovery.
    """

    global _indi_catalog_refreshed_at

    with _refresh_lock:
        indi_catalog = None
        reuse_window = max(0.0, float(reuse_recent_indi_s))
        if reuse_window > 0.0:
            with _cache_lock:
                age = time.monotonic() - _indi_catalog_refreshed_at
                if (
                    _indi_catalog_refreshed_at > 0.0
                    and age <= reuse_window
                ):
                    indi_catalog = deepcopy(_cache.get("astro", []))

        direct_mounts = _discover_direct_onstep_mounts(
            reserved_mounts,
        )
        direct_paths = {
            path
            for entry in direct_mounts
            if (path := _first_text(
                entry,
                "fallback_physical_path",
                "physical_path",
            ))
        }

        discovered_indi = indi_catalog is None
        if discovered_indi and indi_provisioner is not None:
            try:
                # The runtime, not the portal, decides whether provisioning
                # is admissible. On refusal/unknown outcome, only read INDI.
                indi_catalog = indi_provisioner(sorted(direct_paths))
            except (RuntimeError, OSError, ValueError):
                indi_catalog = None
        if indi_catalog is None:
            indi_catalog = (
                _discover_indi_catalog(
                    excluded_serial_paths=direct_paths,
                )
                if direct_paths
                else _discover_indi_catalog()
            )

        if (
            reserved_mounts is None
            and not indi_catalog
            and not direct_mounts
        ):
            # Preserve the original provider call contract for simple refreshes.
            # This also keeps isolated discovery providers/test doubles usable
            # without forcing them to accept orchestration-only keywords.
            mount_entries = _discover_mounts()
        else:
            mount_kwargs = {
                "reserved_mounts": reserved_mounts,
                "indi_catalog": indi_catalog,
            }
            if direct_mounts:
                mount_kwargs["direct_mounts"] = direct_mounts
            mount_entries = _discover_mounts(**mount_kwargs)
        focuser_entries = (
            _discover_focusers()
            if reserved_focusers is None and not indi_catalog
            else _discover_focusers(
                reserved_focusers=reserved_focusers,
                indi_catalog=indi_catalog,
            )
        )
        discovered = {
            "camera": _discover_cameras(),
            "mount": mount_entries,
            "focuser": focuser_entries,
            "astro": indi_catalog,
        }
        normalized = {
            category: (
                _normalize_astro_entries(discovered.get(category, ()))
                if category == "astro"
                else _normalize_entries(category, discovered.get(category, ()))
            )
            for category in CATEGORIES
        }
        for category in RIG_CATEGORIES:
            build_display_labels(normalized[category])
        with _cache_lock:
            _cache.clear()
            _cache.update(deepcopy(normalized))
            if discovered_indi:
                _indi_catalog_refreshed_at = time.monotonic()
        return deepcopy(normalized)


def reclassify_cached_cameras() -> dict[str, list[dict[str, Any]]]:
    """Re-evaluate cached camera backends without probing hardware.

    Characterization publishes a new profile while the physical inventory is
    intentionally frozen.  Reclassifying the existing snapshot makes that
    camera immediately eligible for validation without another USB discovery
    pass.  No gphoto2/INDI/ZWO probe is performed here.
    """

    from backend.camera_profiles import profile_for_model

    with _cache_lock:
        updated = deepcopy(_cache)
        cameras = updated.get("camera", [])
        for entry in cameras:
            if not isinstance(entry, dict):
                continue
            profile = profile_for_model(entry.get("model"))
            backend = profile.get("backend") if isinstance(profile, dict) else None
            entry["backend"] = backend or "gphoto2"
            entry["pilotable"] = bool(backend)
        build_display_labels(cameras)
        _cache.clear()
        _cache.update(deepcopy(updated))
        return deepcopy(updated)


def build_display_labels(
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Add deterministic alias/model labels, disambiguated by stable serial.

    A four-character serial suffix is used where possible and is extended just
    far enough to distinguish otherwise equal labels. Transient USB locators
    are never eligible as label suffixes.
    """

    bases = [_label_base(entry) for entry in entries]
    groups: dict[tuple[str, str], list[int]] = {}
    for index, (entry, base) in enumerate(zip(entries, bases)):
        category = str(entry.get("category") or "")
        groups.setdefault((category, base), []).append(index)

    for (category, _base), indices in groups.items():
        suffixes: dict[int, str] = {}
        serials = {
            index: serial
            for index in indices
            if (serial := _stable_serial(entries[index]))
        }
        distinct_serials = set(serials.values())
        distinct_entries = len(distinct_serials) + len(indices) - len(serials)
        force_serial_label = category in {"mount", "focuser"}

        if (distinct_entries > 1 or force_serial_label) and serials:
            width = 4
            longest = max(len(serial) for serial in distinct_serials)
            while width < longest:
                values = {serial[-width:] for serial in distinct_serials}
                if len(values) == len(distinct_serials):
                    break
                width += 1
            suffixes = {
                index: serial[-width:]
                for index, serial in serials.items()
            }

        separator = " - " if force_serial_label else " · "
        for index in indices:
            suffix = suffixes.get(index)
            entries[index]["display_label"] = (
                f"{bases[index]}{separator}{suffix}"
                if suffix
                else bases[index]
            )
    return entries


def _discover_cameras() -> list[dict[str, Any]]:
    try:
        from backend.gphoto_runtime import import_gphoto2
        gp = import_gphoto2()
    except Exception:
        return []

    try:
        detected = list(gp.Camera.autodetect())
    except Exception:
        return []

    entries = []
    for detected_model, port in detected:
        sysfs = _usb_identity(port)
        usb_serial = _text(sysfs.get("serial"))

        # The USB/sysfs serial is the canonical physical identity.  Unlike
        # protocol metadata it remains available while a persistent worker
        # already owns the camera.  Avoid opening the camera during refresh
        # when that stable identity is available.
        protocol = (
            {}
            if usb_serial
            else _read_gphoto_metadata(gp, port)
        )

        model = _text(protocol.get("model")) or _text(detected_model)
        manufacturer = (
            _text(protocol.get("manufacturer"))
            or _manufacturer(model)
        )
        protocol_serial = _text(protocol.get("serial"))
        serial = usb_serial or protocol_serial

        backend = _camera_backend(model)
        # A brand-level fallback is not evidence that this model was measured.
        # Legacy models remain eligible through their existing timing document.
        from backend.camera_profiles import is_characterized_model
        if not is_characterized_model(manufacturer, model):
            backend = "gphoto2"
        entry = {
            "category": "camera",
            "backend": backend,
            "pilotable": backend != "gphoto2",
            "manufacturer": manufacturer,
            "model": model,
            "serial": serial,
            "fallback_physical_path": (
                None if serial else sysfs.get("physical_path")
            ),
            "present": True,
            "transport_locator": _text(port),
        }
        entries.append(entry)
    return entries


def provision_unowned_indi_mounts(config, excluded_serial_paths=()):
    """Called exclusively under authoritative idle admission."""
    from backend.indi_device_manager import IndiDeviceManager

    protected = set()
    excluded = set(excluded_serial_paths)
    for rig in config.get("rigs", ()):
        mount = (rig.get("devices") or {}).get("mount") or {}
        if mount.get("backend") == "indi" and mount.get("device_name"):
            protected.add(mount["device_name"])
        for field in ("fallback_physical_path", "physical_path", "serial_port"):
            if mount.get(field):
                excluded.add(mount[field])
    return IndiDeviceManager(excluded_serial_paths=excluded).provision_unowned_mounts(
        protected_devices=protected)


def _discover_indi_catalog(
    excluded_serial_paths: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Return astronomical devices advertised by INDI.

    Direct-serial mount transports are excluded from INDI auto-probing so one
    physical controller can never be owned by both backends.
    """
    try:
        from backend.indi_device_manager import IndiDeviceManager

        return IndiDeviceManager(
            excluded_serial_paths=excluded_serial_paths,
        ).discover()
    except Exception:
        return []


def _has_reserved_indi(
    sources: Iterable[Mapping[str, Any]] | None,
) -> bool:
    return any(
        isinstance(source, Mapping)
        and str(source.get("backend") or "").strip().lower() == "indi"
        for source in (sources or ())
    )


def _reserved_entries(
    category: str,
    sources: Iterable[Mapping[str, Any]] | None,
) -> tuple[list[dict[str, Any]], set[str], set[str]]:
    entries = []
    physical_paths: set[str] = set()
    device_ids: set[str] = set()

    for source in sources or ():
        if not isinstance(source, Mapping):
            continue
        backend = _text(source.get("backend"))
        if not backend or backend in {"none", "external"}:
            continue
        if backend.strip().lower() == "indi":
            # INDI bindings are logical identities. Their live presence comes
            # exclusively from the current INDI catalogue; never synthesize a
            # present entry from persisted configuration.
            continue

        entry = dict(source)
        entry.setdefault("category", category)

        physical_path = _first_text(
            source,
            "fallback_physical_path",
            "physical_path",
        )
        if physical_path:
            try:
                present = Path(physical_path).exists()
            except OSError:
                present = False
            if present:
                entry["fallback_physical_path"] = physical_path
                physical_paths.add(physical_path)

        device_id = _first_text(source, "device_id")
        if device_id:
            device_ids.add(device_id)

        entry["present"] = True
        entries.append(entry)

    return entries, physical_paths, device_ids


def _discover_direct_onstep_mounts(
    reserved_mounts: Iterable[Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Discover direct OnStep controllers before INDI probes serial ports."""
    reserved_entries, _reserved_paths, _reserved_ids = _reserved_entries(
        "mount",
        reserved_mounts,
    )
    reserved_onstep = []
    for entry in reserved_entries:
        if str(entry.get("backend") or "").strip().casefold() != "onstep":
            continue
        path = _first_text(
            entry,
            "fallback_physical_path",
            "physical_path",
        )
        if not path:
            continue
        try:
            if not Path(path).exists():
                continue
        except OSError:
            continue
        reserved_onstep.append(entry)

    # Never probe a transport already assigned to any mount. Bound OnStep
    # entries are represented directly from their stable path; bound EQMod
    # transports must also remain untouched by the LX200 identity probe.
    assigned_paths = {
        path
        for source in (reserved_mounts or ())
        if isinstance(source, Mapping)
        if (path := _first_text(
            source,
            "fallback_physical_path",
            "physical_path",
        ))
    }

    try:
        from backend.indi_device_manager import IndiDeviceManager

        assigned_paths.update(IndiDeviceManager._reserved_serial_transports())
        learned = IndiDeviceManager()._load_mount_bindings()
        for source in reserved_mounts or ():
            if isinstance(source, Mapping) and source.get("backend") == "indi":
                path = learned.get(source.get("device_name"))
                if path:
                    assigned_paths.add(path)
    except Exception:
        pass

    try:
        from plugins.mount import inventory_mounts

        discovered = list(inventory_mounts(
            candidates=["onstep"],
            log_fn=lambda *_args: None,
            exclude_physical_paths=assigned_paths,
        ))
    except Exception:
        discovered = []

    return [*reserved_onstep, *discovered]


def _is_onstep_indi_entry(entry: Mapping[str, Any]) -> bool:
    """Return True for legacy INDI representations of an OnStep controller."""
    identity = " ".join(
        str(entry.get(field) or "")
        for field in (
            "driver_exec",
            "driver_name",
            "device_name",
            "model",
        )
    ).casefold()
    return "onstep" in identity


def _discover_mounts(
    reserved_mounts: Iterable[Mapping[str, Any]] | None = None,
    indi_catalog: list[dict[str, Any]] | None = None,
    direct_mounts: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Aggregate EQMod/INDI mounts and direct-serial OnStep mounts.

    OnStep is intentionally excluded from the INDI control path.  The custom
    LX200 serial plugin owns OnStep controllers, while INDI remains the owner
    of EQMod and other explicitly supported INDI telescope drivers.
    """

    reserved_entries, reserved_paths, reserved_ids = _reserved_entries(
        "mount",
        reserved_mounts,
    )

    try:
        from backend.indi_device_manager import IndiDeviceManager

        indi_mounts = [
            entry
            for entry in IndiDeviceManager.inventory_entries(
                indi_catalog or [],
                "mount",
            )
            if not _is_onstep_indi_entry(entry)
            and _text(entry.get("device_id")) not in reserved_ids
        ]
    except Exception:
        indi_mounts = []

    if direct_mounts is None:
        direct_mounts = _discover_direct_onstep_mounts(reserved_mounts)

    # _discover_direct_onstep_mounts already carries bound direct entries.
    # Avoid duplicating those entries from _reserved_entries here.
    reserved_non_onstep = [
        entry
        for entry in reserved_entries
        if str(entry.get("backend") or "").strip().casefold() != "onstep"
    ]

    discovered = [*reserved_non_onstep, *indi_mounts, *direct_mounts]
    if discovered:
        return discovered

    return _discover_legacy_category("mount")


def _discover_focusers(
    reserved_focusers: Iterable[Mapping[str, Any]] | None = None,
    indi_catalog: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Discover focusers through vendor SDKs; INDI is mount-only for now.

    Persisted bindings are configuration, not proof of live presence.  Vendor
    inventory enumeration is therefore still performed for an already-bound
    focuser and the reserved metadata is retained only when that physical
    device is actually enumerated.  This is important for USB hot-unplug:
    otherwise a bound EAF would be synthesized as permanently present.
    """

    reserved_entries, _reserved_paths, _reserved_ids = _reserved_entries(
        "focuser",
        reserved_focusers,
    )

    try:
        from plugins.focuser import inventory_focusers

        discovered = list(inventory_focusers(log_fn=lambda *_args: None))

        reserved_by_id = {
            _text(entry.get("device_id")): entry
            for entry in reserved_entries
            if _text(entry.get("device_id"))
        }
        merged = []
        seen_reserved_ids = set()
        unmatched_live = []
        for live in discovered:
            if not isinstance(live, Mapping):
                continue
            live_entry = dict(live)
            device_id = _text(
                live_entry.get("device_id") or live_entry.get("sdk_id")
            )
            reserved = reserved_by_id.get(device_id)
            if reserved is not None:
                combined = dict(reserved)
                combined.update(live_entry)
                combined["present"] = True
                merged.append(combined)
                seen_reserved_ids.add(device_id)
            else:
                unmatched_live.append(live_entry)

        unmatched_reserved_zwo = [
            entry
            for device_id, entry in reserved_by_id.items()
            if device_id not in seen_reserved_ids
            and str(entry.get("backend") or "").strip().casefold()
            == "zwo_eaf"
        ]
        unmatched_live_zwo = [
            entry
            for entry in unmatched_live
            if str(entry.get("backend") or "").strip().casefold()
            == "zwo_eaf"
        ]

        if (
            len(unmatched_reserved_zwo) == 1
            and len(unmatched_live_zwo) == 1
        ):
            # The ZWO SDK can expose a different numeric ID after USB
            # re-enumeration. With a single configured and a single live EAF,
            # preserve the logical binding identity while taking all current
            # live metadata from the SDK. Never guess when several EAFs exist.
            reserved = unmatched_reserved_zwo[0]
            live_entry = unmatched_live_zwo[0]
            combined = dict(reserved)
            combined.update(live_entry)
            combined["device_id"] = reserved.get("device_id")
            combined["present"] = True
            merged.append(combined)
            unmatched_live.remove(live_entry)

        merged.extend(unmatched_live)

        # Bindings without a vendor identity can still use a stable physical
        # path.  Keep those only while that path is currently present.
        for reserved in reserved_entries:
            device_id = _text(reserved.get("device_id"))
            if device_id:
                continue
            physical_path = _text(reserved.get("fallback_physical_path"))
            if physical_path:
                try:
                    if Path(physical_path).exists():
                        merged.append(reserved)
                except OSError:
                    pass

        return merged
    except Exception:
        # Do not turn persisted configuration into a false-positive presence
        # result when vendor enumeration itself failed.
        return []


def _discover_legacy_category(category: str) -> list[dict[str, Any]]:
    """Adapt the current single-instance detectors to the inventory contract."""

    try:
        from backend import devices

        result = getattr(devices, f"detect_{category}")()
    except Exception:
        return []
    if not isinstance(result, Mapping) or not result.get("detected"):
        return []
    info = result.get("detected_info")
    values = info if isinstance(info, list) else [info]
    if not values or all(value in (None, "") for value in values):
        values = [{}]

    entries = []
    for value in values:
        if value in (None, ""):
            continue
        if isinstance(value, Mapping):
            reported_category = _text(value.get("category"))
            if reported_category and reported_category != category:
                continue
            entry = dict(value)
            entry.setdefault("backend", result.get("suggested_plugin"))
        else:
            entry = {
                "backend": result.get("suggested_plugin") or _text(value),
                "model": _text(value),
            }
        entries.append(entry)
    return entries


def _normalize_entries(
    category: str, entries: Iterable[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    normalized = []
    for source in entries or ():
        if not isinstance(source, Mapping):
            continue
        serial = _first_text(source, "serial", "usb_serial")
        if serial and is_usb_bus_device(serial):
            serial = None
        device_id = _first_text(source, "device_id", "sdk_id")
        physical_path = _first_text(
            source, "fallback_physical_path", "physical_path"
        )
        device_name = _first_text(source, "device_name", "indi_device_name")
        entry = {
            "category": category,
            "backend": _text(source.get("backend")) or category,
            "manufacturer": _text(source.get("manufacturer")),
            "model": _text(source.get("model")),
            "serial": serial,
            "device_id": device_id,
            "fallback_physical_path": physical_path,
            "present": source.get("present") is not False,
            "transport_locator": _text(source.get("transport_locator")),
        }
        if device_name:
            entry["device_name"] = device_name

        for field in (
            "host",
            "port",
            "driver_exec",
            "driver_name",
            "driver_version",
            "driver_interface",
            "connected",
        ):
            if field in source and source.get(field) is not None:
                entry[field] = source.get(field)

        categories = source.get("categories")
        if isinstance(categories, (list, tuple)):
            entry["categories"] = [
                str(value) for value in categories if str(value).strip()
            ]

        alias = _text(source.get("alias"))
        if alias:
            entry["alias"] = alias

        entry["bindable"] = (
            serial is not None
            or device_id is not None
            or entry["fallback_physical_path"] is not None
        )
        if "pilotable" in source:
            entry["pilotable"] = source.get("pilotable") is True
        normalized.append(entry)
    return normalized


def _normalize_astro_entries(
    entries: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize the complete INDI catalogue without making it RIG-bindable."""
    result = []
    for source in entries or ():
        if not isinstance(source, Mapping):
            continue
        entry = dict(source)
        entry["category"] = "astro"
        entry["pilotable"] = False
        entry["bindable"] = False
        result.append(entry)
    return result

def _read_gphoto_metadata(gp: Any, port: str) -> dict[str, str | None]:
    camera = None
    try:
        camera = gp.Camera()
        port_list = gp.PortInfoList()
        port_list.load()
        camera.set_port_info(port_list[port_list.lookup_path(port)])
        camera.init()
        config = camera.get_config()
        return {
            "manufacturer": _config_value(config, "manufacturer"),
            "model": _config_value(config, "cameramodel", "model", "modelname"),
            "serial": _config_value(config, "serialnumber", "serial", "serial_number"),
        }
    except Exception:
        return {}
    finally:
        if camera is not None:
            try:
                camera.exit()
            except Exception:
                pass


def _config_value(config: Any, *names: str) -> str | None:
    for name in names:
        try:
            value = _text(config.get_child_by_name(name).get_value())
            if value:
                return value
        except Exception:
            continue
    return None


def _usb_identity(locator: Any) -> dict[str, str | None]:
    match = _USB_LOCATOR.fullmatch(str(locator or ""))
    if not match:
        return {"serial": None, "physical_path": None}
    busnum, devnum = (str(int(value)) for value in match.groups())
    try:
        candidates = sorted(SYSFS_USB_DEVICES.iterdir(), key=lambda path: path.name)
    except OSError:
        return {"serial": None, "physical_path": None}
    for path in candidates:
        if (_read(path / "busnum") == busnum and _read(path / "devnum") == devnum):
            serial = _text(_read(path / "serial"))
            physical = (
                f"sysfs-usb:{path.name}"
                if re.fullmatch(r"\d+-[\d.]+", path.name)
                else None
            )
            return {"serial": serial, "physical_path": physical}
    return {"serial": None, "physical_path": None}


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _camera_backend(model: str | None) -> str:
    try:
        from backend.devices import suggest_camera_plugin

        return suggest_camera_plugin(model) or "gphoto2"
    except Exception:
        return "gphoto2"


def _manufacturer(model: str | None) -> str | None:
    value = _text(model)
    return value.split(None, 1)[0] if value and " " in value else None


def _label_base(entry: Mapping[str, Any]) -> str:
    if entry.get("backend") == "sony_sdk":
        label = _text(entry.get("alias")) or _text(entry.get("model")) or "Sony"
        mac = _text(entry.get("mac_address")) or "Unknown MAC"
        return f"{label} · Wi-Fi · {mac}"
    alias = _text(entry.get("alias"))
    if alias:
        return alias
    manufacturer = _text(entry.get("manufacturer"))
    model = _text(entry.get("model"))
    if manufacturer and model:
        if model.casefold().startswith(manufacturer.casefold() + " "):
            return model
        return f"{manufacturer} {model}"
    return manufacturer or model or _text(entry.get("backend")) or "Device"


def _stable_serial(entry: Mapping[str, Any]) -> str:
    serial = _text(entry.get("serial"))
    return serial if serial and not is_usb_bus_device(serial) else ""


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _first_text(source: Mapping[str, Any], *keys: str) -> str | None:
    for key in keys:
        value = _text(source.get(key))
        if value:
            return value
    return None


__all__ = [
    "build_display_labels",
    "get_cached_inventory",
    "reclassify_cached_cameras",
    "refresh_inventory",
    "usb_presence_signature",
    "usb_device_details",
]
