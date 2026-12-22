"""Read-only optics telemetry and the canonical per-RIG focal length owner.

Lens telemetry is not a second planning input. Only optics.focal_length_mm is
consumed by the exposure/sequence code. An auto preference survives a confirmed
unavailable lens until the operator explicitly enters a manual value.
"""
from __future__ import annotations

import math
import time

from backend.sony_worker_binding import is_sony_sdk, sony_binding_mac


def _positive(value, ceiling=100000):
    return type(value) in (int, float) and 0 < value <= ceiling and math.isfinite(value)


def _text(prop):
    text = prop.get("text")
    if not isinstance(text, str):
        return None
    text = text.strip()
    if not text or len(text) > 256 or text.casefold() in {
        "-", "--", "unknown", "none", "n/a", "nothing", "no lens", "unavailable"
    } or text.startswith("<"):
        return None
    return text


def project_sony_lens(raw):
    """Decode only documented SDK units; no inference from lens names or crop.

    None means no usable *observation*, distinct from a successful read that
    exposes no lens/focal length. Older bridges deliberately return None.
    """
    if not isinstance(raw, list) or len(raw) > 32:
        return None
    props = {}
    for prop in raw:
        if not isinstance(prop, dict) or not isinstance(prop.get("name"), str):
            return None
        name = prop["name"]
        if name in props:
            return None
        props[name] = prop
    readable = {k: v for k, v in props.items() if v.get("readable") is True}
    model = _text(readable.get("LensModelName", {}))
    unit = props.get("ZoomDistanceUnitSetting")
    # Cameras without a selectable unit expose the documented mm property.
    mm = unit is None or (unit.get("readable") is True and unit.get("text") == "mm")
    zoom = readable.get("ZoomDistance", {})
    value = zoom.get("value")
    focal = value / 1000 if mm and type(value) is int and _positive(value / 1000) and value >= 1000 else None
    bounds = zoom.get("range")
    minimum = maximum = None
    if isinstance(bounds, list) and len(bounds) == 3 and all(type(n) is int for n in bounds):
        lo, hi, step = bounds
        if mm and 1000 <= lo <= hi and hi <= 100000000 and step > 0:
            minimum, maximum = lo / 1000, hi / 1000
            if focal is not None and not lo <= value <= hi:
                focal = None
        else:
            focal = None
    aperture_prop = readable.get("FNumber", {})
    def aperture(n):
        return n / 100 if type(n) is int and 50 <= n <= 25600 else None
    fnumber = None if aperture_prop.get("text") == "unavailable" else aperture(aperture_prop.get("value"))
    choices = aperture_prop.get("choices")
    apertures = sorted({v for n in choices if (v := aperture(n)) is not None}) if isinstance(choices, list) else []
    focus = _text(readable.get("FocusMode", {}))
    if focus not in {"MF", "AF-S", "AF-C", "AF-A", "DMF", "AF-D", "PF"}:
        focus = None
    detected = bool(model or focal is not None or fnumber is not None)
    af_modes = {"AF-S", "AF-C", "AF-A", "AF-D", "DMF"}
    focus_options = readable.get("FocusMode", {}).get("choice_texts")
    af_available = detected and (focus in af_modes or (
        isinstance(focus_options, list) and any(isinstance(v, str) and v in af_modes for v in focus_options)))
    return {
        "detected": detected,
        "model": model, "focal_length_mm": focal,
        "min_focal_length_mm": minimum, "max_focal_length_mm": maximum,
        "aperture": fnumber, "available_apertures": apertures,
        "focus_mode": focus,
        # Active AF proves availability; active MF does not prove a manual lens.
        "autofocus_capable": True if af_available else None,
        "serial": _text(readable.get("LensSerialNumber", {})),
        "version": _text(readable.get("LensVersionNumber", {})),
    }


def focal_mode(rig):
    optics = rig.get("optics") or {}
    return optics.get("focal_length_mode", "auto" if is_sony_sdk((rig.get("devices") or {}).get("camera")) else "manual")


def reset_camera_optics(rig, previous, current):
    """A detected value belongs to its old physical camera, not a RIG slot."""
    if previous == current:
        return
    same_sony = is_sony_sdk(previous) and is_sony_sdk(current) and sony_binding_mac(previous) == sony_binding_mac(current)
    if same_sony:
        return
    optics = rig.setdefault("optics", {})
    from backend.device_identity import identity_key
    if isinstance(previous, dict) and isinstance(current, dict) and previous.get("backend") == current.get("backend"):
        old_id = identity_key(previous)
        if old_id is not None and old_id == identity_key(current):
            return
    if is_sony_sdk(previous) or is_sony_sdk(current) or optics.get("focal_length_source") == "auto":
        if optics.get("focal_length_source") == "auto":
            optics["focal_length_mm"] = None
            optics["focal_length_source"] = "manual"
        # A manually supplied value is retained. A fresh Sony binding defaults
        # to auto unless the user explicitly selects manual in the same patch.
        optics["focal_length_mode"] = "auto" if is_sony_sdk(current) else "manual"


def fresh_sony_lens(info, mac):
    if not isinstance(info, dict):
        return None
    view = info.get("sony") or {}
    if (view.get("mac_address") != mac or view.get("state") != "READY"
            or view.get("information_stale") is not False):
        return None
    lens = view.get("lens")
    return lens if isinstance(lens, dict) else None


def focus_view(rig, info=None):
    """Backend reports availability; user-selected mode remains persistent."""
    from backend.rig_config import focus_mode
    binding = (rig.get("devices") or {}).get("camera")
    lens = fresh_sony_lens(info, sony_binding_mac(binding)) if is_sony_sdk(binding) else None
    return {"mode": focus_mode(rig),
            "autofocus_available": bool(lens and lens.get("detected") is True
                                         and lens.get("autofocus_capable") is True)}


def optics_view(rig, info=None):
    """Public display values; the browser never chooses a focal length."""
    optics = rig.get("optics") or {}
    binding = (rig.get("devices") or {}).get("camera")
    sony = is_sony_sdk(binding)
    usb = isinstance(binding, dict) and binding.get("backend") not in (None, "none", "external", "sony_sdk")
    lens = fresh_sony_lens(info, sony_binding_mac(binding)) if sony else None
    available = lens is not None and _positive(lens.get("focal_length_mm"))
    confirmed_unavailable = lens is not None and not available
    mode = focal_mode(rig)
    return {
        "focal_length_mm": optics.get("focal_length_mm"),
        "mode": "manual" if confirmed_unavailable or not (sony or usb) else mode,
        "preferred_mode": mode,
        "source": optics.get("focal_length_source", "manual"),
        "auto_available": (sony or usb) and not confirmed_unavailable,
        "status": ("available" if available else "unavailable" if confirmed_unavailable
                   else "stale" if sony or (usb and mode == "auto") else "manual"),
        "lens": lens,
    }


def apply_observations(config, observations, *, now=None, freshness_s=12):
    """Mutate ONLY canonical optics values for matching current camera owners."""
    now = time.monotonic() if now is None else now
    changes = []
    for rig in config.get("rigs", []):
        rig_id = rig["rig_id"]
        binding = (rig.get("devices") or {}).get("camera")
        if not is_sony_sdk(binding) or focal_mode(rig) != "auto":
            continue
        observed = observations.get(rig_id)
        if observed is None:
            continue
        mac, lens, observed_at = observed
        if mac != sony_binding_mac(binding) or not 0 <= now - observed_at <= freshness_s:
            continue
        optics = rig.setdefault("optics", {})
        old = optics.get("focal_length_mm")
        focal = lens.get("focal_length_mm")
        if _positive(focal):
            if old != focal or optics.get("focal_length_source") != "auto":
                optics.update(focal_length_mm=focal, focal_length_source="auto")
                changes.append((rig_id, old, focal))
        elif optics.get("focal_length_source") == "auto":
            # A confirmed missing/noncommunicating optic is NOT a link failure.
            # Do not plan with the focal length of a previously attached lens.
            optics.update(focal_length_mm=None, focal_length_source="manual")
            changes.append((rig_id, old, None))
    return changes


def project_gphoto_lens(camera):
    """Best-effort explicit USB read, without taking a photo or using EXIF.

    Only unambiguous libgphoto configuration widget names and values with
    explicit units are accepted. Missing widgets are not proof of no optic.
    """
    import re
    from backend.camera_auxiliary_capabilities import _walk
    items = _walk(camera)
    def unique(names):
        matches = [item for item in items if item.get("name") in names]
        return matches[0] if len(matches) == 1 else {}
    name = unique({"lensname", "lensmodel"})
    focal = unique({"focallength", "lensfocallength"})
    # Never accept a focal range, a 35mm-equivalent value, a focus distance,
    # or a unitless vendor-specific code.
    value = focal.get("value")
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*mm\s*", str(value), re.I)
    mm = float(match.group(1)) if match else None
    # libgphoto2's PTP Focal Length range is expressed in millimetres.
    if (mm is None and focal.get("path") == "/main/capturesettings/focallength"
            and focal.get("label_norm") == "focallength"
            and focal.get("widget_type") == 3 and type(value) in (float, int)):
        mm = float(value)
    if not _positive(mm):
        mm = None
    model = _text({"text": name.get("value")})
    fvalue = unique({"aperture", "fnumber"}).get("value")
    match = re.fullmatch(r"\s*(?:f\s*/?\s*)?(\d+(?:\.\d+)?)\s*", str(fvalue), re.I)
    aperture = float(match.group(1)) if match else None
    if not _positive(aperture, 256):
        aperture = None
    mode = unique({"focusmode"}).get("value")
    return {"detected": bool(model or mm or aperture), "model": model,
            "focal_length_mm": mm, "aperture": aperture,
            "focus_mode": str(mode)[:64] if isinstance(mode, str) else None,
            "autofocus_capable": None}


def refresh_usb_optics(runtime, rig_id, *, load_config, save_config, trigger_busy,
                       commit_guard=lambda fn: fn(), select_auto=True):
    """Explicit, single USB read under the same runtime/Trigger admission.

    Unlike a persistent Wi-Fi SDK session, USB is deliberately not awakened
    periodically by lens discovery.
    """
    from backend.runtime_interlock import trigger_idle_section
    if type(rig_id) is not int or not 1 <= rig_id <= 4:
        raise ValueError("Invalid RIG")
    def discover():
        config = load_config()
        rig = next((r for r in config.get("rigs", []) if r["rig_id"] == rig_id), None)
        binding = (rig or {}).get("devices", {}).get("camera")
        if not isinstance(binding, dict) or is_sony_sdk(binding) or binding.get("backend") in (None, "none", "external"):
            raise ValueError("USB camera required")
        if not select_auto and focal_mode(rig) != "auto":
            return {"rig_id": rig_id, "skipped": True}
        from copy import deepcopy
        previous_binding = deepcopy(binding)
        previous_optics = deepcopy(rig.get("optics") or {})
        runtime.reconcile(config)
        worker = runtime.get_for_rig(rig_id)
        if worker is None:
            raise RuntimeError("Camera unavailable")
        lens = worker.read_lens_info()
        config = load_config()
        rig = next((r for r in config.get("rigs", []) if r["rig_id"] == rig_id), None)
        if (not rig or (rig.get("devices") or {}).get("camera") != previous_binding
                or (rig.get("optics") or {}) != previous_optics):
            raise RuntimeError("Optics configuration changed during discovery")
        optics = rig.setdefault("optics", {})
        focal = lens.get("focal_length_mm") if isinstance(lens, dict) else None
        if _positive(focal):
            optics.update(focal_length_mm=focal, focal_length_source="auto", focal_length_mode="auto")
        elif lens is not None:
            if optics.get("focal_length_source") == "auto":
                optics["focal_length_mm"] = None
            optics.update(focal_length_source="manual", focal_length_mode="manual")
        else:
            # Failed read is not an authoritative absence observation.
            raise RuntimeError("Lens information unavailable")
        runtime.persist_optics_update(config, lambda: save_config(config))
        return {"focal_length_mm": optics.get("focal_length_mm"),
                "mode": optics.get("focal_length_mode", "manual"),
                "preferred_mode": optics.get("focal_length_mode", "manual"),
                "source": optics.get("focal_length_source", "manual"),
                "auto_available": _positive(focal), "status": "available" if _positive(focal) else "unavailable",
                "lens": lens}
    with trigger_idle_section(trigger_busy):
        return commit_guard(lambda: runtime.run_usb_optics_read(discover))

def refresh_sony_optics(runtime, rig_id, mac, *, load_config, save_config, trigger_busy,
                        commit_guard=lambda fn: fn(), select_auto=True):
    """Explicit lens read; only the Auto-selection action may opt into Auto."""
    from copy import deepcopy
    from backend.runtime_interlock import trigger_idle_section
    from backend.sony_sdk_client import normalize_mac, SonyBridgeError
    if type(rig_id) is not int or not 1 <= rig_id <= 4:
        raise ValueError("Invalid RIG")
    mac = normalize_mac(mac)

    def matching_rig(config):
        rig = next((r for r in config.get("rigs", []) if r["rig_id"] == rig_id), None)
        binding = (rig or {}).get("devices", {}).get("camera")
        if not is_sony_sdk(binding) or sony_binding_mac(binding) != mac:
            raise SonyBridgeError("CAMERA_IDENTITY_MISMATCH")
        return rig

    def discover(worker):
        initial = matching_rig(load_config())
        if not select_auto and focal_mode(initial) != 'auto':
            return {"rig_id": rig_id, "skipped": True}
        previous = deepcopy(initial.get("optics") or {})
        info = worker.probe_info()  # fresh SDK read, not cached sony.status
        lens = fresh_sony_lens(info, mac)
        if lens is None:
            raise RuntimeError("Lens information unavailable")
        config = load_config()
        rig = matching_rig(config)
        if (rig.get("optics") or {}) != previous:
            raise RuntimeError("Optics configuration changed during discovery")
        optics = rig.setdefault("optics", {})
        focal = lens.get("focal_length_mm")
        if not select_auto:
            # Refresh keeps the selected preference and never overwrites a
            # manually configured RIG. Confirmed absence clears only auto data.
            changes = apply_observations(config, {rig_id: (mac, lens, time.monotonic())})
            if changes:
                runtime.persist_optics_update(config, lambda: save_config(config))
            return {"rig_id": rig_id, "mac_address": mac, "optics": optics_view(rig, info),
                    "focus": focus_view(rig, info)}
        if _positive(focal):
            optics.update(focal_length_mm=focal, focal_length_source="auto", focal_length_mode="auto")
        else:
            if optics.get("focal_length_source") == "auto":
                optics["focal_length_mm"] = None
            optics.update(focal_length_source="manual", focal_length_mode="manual")
        runtime.persist_optics_update(config, lambda: save_config(config))
        return {"rig_id": rig_id, "mac_address": mac, "optics": optics_view(rig, info),
                "focus": focus_view(rig, info)}

    with trigger_idle_section(trigger_busy):
        return commit_guard(lambda: runtime.run_sony_optics_read(
            rig_id, mac, discover, trigger_busy=trigger_busy))


def refresh_auto_sony_optics(runtime, *, load_config, save_config, trigger_busy,
                             commit_guard=lambda fn: fn()):
    """Operator Refresh devices: one fresh read per currently automatic Sony RIG.

    Each read uses the existing admission and identity checks. An unavailable
    RIG is reported, not retried; its last valid reference remains untouched.
    No background task, no auto selection for a manually configured RIG.
    """
    from backend.runtime_interlock import TriggerActiveError
    from backend.generic_worker import BusyDeviceError
    from backend.sony_sdk_client import SonyBridgeError
    results, errors = [], []
    for rig in load_config().get('rigs', []):
        binding = (rig.get('devices') or {}).get('camera')
        if not is_sony_sdk(binding) or focal_mode(rig) != 'auto':
            continue
        rig_id = rig['rig_id']
        try:
            result = refresh_sony_optics(runtime, rig_id, sony_binding_mac(binding),
                load_config=load_config, save_config=save_config, trigger_busy=trigger_busy,
                commit_guard=commit_guard, select_auto=False)
            if not result.get('skipped'):
                results.append(result)
        except (TriggerActiveError, BusyDeviceError, SonyBridgeError, RuntimeError, OSError, ValueError) as exc:
            code = ('CAMERA_BUSY' if isinstance(exc, (TriggerActiveError, BusyDeviceError))
                    else getattr(exc, 'code', 'LENS_INFORMATION_UNAVAILABLE'))
            errors.append({'rig_id': rig_id, 'error': code})
    return {'results': results, 'errors': errors}
