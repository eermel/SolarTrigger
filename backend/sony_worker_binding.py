"""Explicit Sony SDK binding, independent of USB model/profile identity."""
from backend.sony_sdk_client import normalize_mac


def is_sony_sdk(entry):
    return isinstance(entry, dict) and str(entry.get("backend", "")).strip().lower() == "sony_sdk"


def has_reserved_sony_identity(entry):
    return isinstance(entry, dict) and str(entry.get("device_id", "")).casefold().startswith("sony:")


def sony_binding_mac(entry):
    """Never infer a Wi-Fi device from its model, IP or USB serial."""
    if not is_sony_sdk(entry):
        raise ValueError("Not a Sony SDK camera binding")
    try:
        mac = normalize_mac(entry.get("mac_address"))
    except ValueError:
        raise ValueError("Sony SDK binding requires a valid MAC address") from None
    if entry.get("device_id") != "sony:" + mac or entry.get("transport") != "wifi":
        raise ValueError("Sony SDK binding requires canonical device_id and wifi transport")
    if entry.get("serial") or entry.get("fallback_physical_path"):
        raise ValueError("Sony SDK binding must not contain USB identity selectors")
    if any(key in entry for key in ("authentication", "username", "password", "fingerprint")):
        raise ValueError("Sony SDK credentials belong only in the private registry")
    return mac
