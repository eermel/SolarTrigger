"""Portable, review-only camera contributions. Never writes runtime profiles."""
import base64
import hashlib
import io
import json
import math
import re
import zipfile
from pathlib import Path

from backend.camera_profiles import validate_profile, discover_profiles
from backend.sony_wifi_profile import make_candidate, validate_candidate, load_reference_check, DIRECTORY
from backend.runtime_paths import CONFIGS_DIR

MAX_JSON = 2 * 1024 * 1024
MAX_ZIP = 256 * 1024
ENTRY = "characterization.json"
MARKER = "SOLARTRIGGER-CAMERA-ZIP-BASE64"
SYNTHETIC_MAC = "02:00:00:00:00:00"
OBS = "shutter iso aperture frames step_ev predicted_views_s prepare_ms photo_ms ready_ms first_ms last_ms command_ms events_ms".split()
COMMAND = "path value values get set writer name invalidates method completion wait_ms release".split()
LEGACY_TIMING_FIELDS = "set_iso_ms set_capturemode_ms set_shutter_ms trigger_single_lead_ms trigger_single_duration_ms bracket_press_lead_ms bracket_release_ms settle_idle_ms bracket_atomic_ms_by_frames".split()
TRIAL_MS_FIELDS = "trigger_call_ms frame_wait_ms release_ms post_release_wait_ms settle_ms test_pause_ms total_ms".split()
CONTRACT = "version safety_policy set_overhead_ms prepare_lead_ms single_overhead_ms supported_bracket_frames bracket_overhead_ms bracket_inter_image_ms session_first_photo_overhead_ms".split()
SAFE_TEXT = re.compile(r"[\w .+()/,:'%°×µ*=-]{1,160}", re.UNICODE)
PRIVATE = re.compile(r"(?i)(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}|\b[0-9a-f]{12,}\b|\b(?:\d{1,3}\.){3}\d{1,3}\b|password|credential|serialnumber|ownername|artist|copyright|hostname|token|gpslatitude|gpslongitude")
# Only known photographic capabilities, never arbitrary SDK properties.
SONY_PROPERTIES = set("FocusMode ShutterSpeed IsoSensitivity Aperture DriveMode AFWithShutter ExposureProgramMode FileType LongExposureNR RAW_FileCompressionType ShutterType StillImageStoreDestination TimeShiftShooting WhiteBalance PreAF".split())
USB_SETTINGS = set("ExposureProgramMode ShutterType TimeShiftShooting FileType RAW_FileCompressionType StillImageStoreDestination WhiteBalance LongExposureNR FocusMode AFWithShutter PreAF AutoISO HighISONR RAWResolution".split())


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def digest(value):
    return hashlib.sha256(canonical(value)).hexdigest()


def pick(data, keys):
    if not isinstance(data, dict):
        raise ValueError("Invalid characterization object")
    return {k: data[k] for k in keys if k in data}


def safe(value, depth=0):
    """Reject rather than publish unexpected strings or oversized structures."""
    if depth > 12:
        raise ValueError("Characterization nesting too deep")
    if value is None or type(value) is bool:
        return value
    if type(value) in (int, float):
        if not math.isfinite(value) or abs(value) > 1e12:
            raise ValueError("Invalid numeric value")
        return value
    if isinstance(value, str):
        if not SAFE_TEXT.fullmatch(value) or PRIVATE.search(value):
            raise ValueError("Non-portable characterization value")
        return value
    if isinstance(value, list) and len(value) <= 1000:
        return [safe(v, depth+1) for v in value]
    if isinstance(value, dict) and len(value) <= 1000:
        return {safe(k, depth+1): safe(v, depth+1) for k, v in value.items()}
    raise ValueError("Invalid characterization value")


def portable_command(command):
    result = pick(command, COMMAND)
    if "path" in result and not re.fullmatch(r"/main(?:/[a-zA-Z0-9_-]+)+", result["path"]):
        raise ValueError("Non-portable widget path")
    return result


def usb_payload(profile):
    p = validate_profile(profile)
    result = pick(p, "schema_version config_type backend manufacturer model strategy".split())
    result["commands"] = {k: portable_command(v) for k, v in p["commands"].items()
                          if k in {"manual_mode", "capture_target", "raw", "iso", "shutter",
                                   "capture_mode", "battery", "aperture", "trigger_single",
                                   "white_balance", "shutter_mode", "focus_mode", "clock",
                                   "local_datetime", "camera_datetime", "focal_length",
                                   "lens_name", "ready", "capture_ready"}}
    result["brackets"] = {}
    for key, spec in p.get("brackets", {}).items():
        result["brackets"][key] = {**pick(spec, "step_ev mode total_ms atomic_ms shutter_requires_single_mode".split()),
                                    "trigger": portable_command(spec["trigger"])}
    if p.get("timing_contract"):
        if p["timing_contract"].get("version") != 3:
            raise ValueError("Legacy timing contract must be re-characterized before sharing")
        result["timing_contract"] = pick(p["timing_contract"], CONTRACT)
    maintenance = (p.get("capabilities") or {}).get("maintenance") or {}
    if maintenance:
        settings = {k: pick(v, "detected get set_proven value path readonly choices".split())
                    for k,v in maintenance.get("settings", {}).items()
                    if k in USB_SETTINGS}
        result["capabilities"] = {"maintenance": {"version": maintenance["version"], "settings": settings}}
    result = safe(result)
    validate_profile(result)
    return result



def _ms(value):
    if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 1e12:
        raise ValueError("Invalid USB timing measurement")
    return value


def _legacy_ms_block(block):
    result = pick(block, LEGACY_TIMING_FIELDS)
    if not result:
        raise ValueError("Empty USB timing block")
    for key, value in result.items():
        if key == "bracket_atomic_ms_by_frames":
            if not isinstance(value, dict) or len(value) > 100:
                raise ValueError("Invalid USB bracket timing")
            for frames, ms in value.items():
                if not isinstance(frames, str) or not re.fullmatch(r"[1-9][0-9]?", frames):
                    raise ValueError("Invalid USB bracket frame count")
                _ms(ms)
        else:
            _ms(value)
    return result


def legacy_usb_timing(profile, timing):
    """Review legacy source measurements without upgrading them to contract v3."""
    if (not isinstance(timing, dict) or type(timing.get("schema_version")) is not int
            or timing["schema_version"] != 1 or timing.get("config_type") != "camera_timing"
            or any(timing.get(key) != profile[key] for key in ("backend", "manufacturer", "model"))
            or "timing_contract" in timing):
        raise ValueError("Incompatible USB timing document")
    result = pick(timing, ("schema_version", "config_type", "backend", "manufacturer", "model"))
    result["timing"] = _legacy_ms_block(timing["timing"])
    if "raw_timing" in timing:
        result["raw_timing"] = _legacy_ms_block(timing["raw_timing"])
    if "timing_rounding_ms" in timing:
        result["timing_rounding_ms"] = _ms(timing["timing_rounding_ms"])
    if "measurement_status" in timing:
        statuses = pick(timing["measurement_status"], LEGACY_TIMING_FIELDS)
        if any(value not in ("measured", "scheduler_default", "not_applicable", "unmeasured")
               for value in statuses.values()):
            raise ValueError("Invalid timing measurement status")
        result["measurement_status"] = statuses
    if "timing_trials" in timing:
        trials = timing["timing_trials"]
        if not isinstance(trials, list) or len(trials) > 100:
            raise ValueError("Invalid USB timing trials")
        result["timing_trials"] = []
        for trial in trials:
            record = pick(trial, ("frames", "status"))
            if (type(record.get("frames")) is not int or not 1 <= record["frames"] <= 99
                    or record.get("status") not in ("validated", "rejected")):
                raise ValueError("Invalid USB timing trial")
            record["trigger"] = portable_command(trial["trigger"])
            if record["trigger"].get("method") not in ("trigger_capture", "capture", "widget"):
                raise ValueError("Invalid USB trial method")
            if "samples" in trial:
                if not isinstance(trial["samples"], list) or len(trial["samples"]) > 1000:
                    raise ValueError("Invalid USB timing samples")
                record["samples"] = [{k: _ms(v) for k, v in pick(s, TRIAL_MS_FIELDS).items()}
                                     for s in trial["samples"]]
            if "median" in trial:
                record["median"] = {k: _ms(v) for k, v in pick(trial["median"], TRIAL_MS_FIELDS).items()}
            result["timing_trials"].append(record)
    return safe(result)


def sony_payload(profile):
    validate_candidate(profile, profile["mac_address"], profile["model"])
    samples = safe([pick(s, OBS) for s in profile["observations"]])
    p = make_candidate(SYNTHETIC_MAC, safe(profile["model"]), samples)
    # Recalculate instead of copying arbitrary fields or identity.
    del p["mac_address"], p["created_at_utc"]
    props = {}
    for k,v in profile.get("advertised_capabilities", {}).items():
        if k not in SONY_PROPERTIES:
            continue
        props[k] = {key: value for key,value in pick(v, ("readable","writable","value","choices")).items()
                    if type(value) in (bool,int) or isinstance(value,list) and all(type(i) is int for i in value)}
    if props:
        p["advertised_capabilities"] = props
    if isinstance(profile.get("initialization_settings"), dict):
        p["initialization_settings"] = {k:v for k,v in profile["initialization_settings"].items()
                                        if k in SONY_PROPERTIES and type(v) in (int,bool)}
    return safe(p)


def document(transport, profile, version="unknown", validation=None, usb_timing=None):
    if transport == "wifi":
        payload = sony_payload(profile)
        evidence = "sdk_observations"
    elif transport == "usb":
        payload = usb_payload(profile)
        evidence = "usb_timing_contract" if payload.get("timing_contract") else "usb_functional_only"
    else:
        raise ValueError("Unknown camera transport")
    doc = {"schema_version": 1, "type": "solartrigger_camera_contribution",
            "transport": transport, "application_version": version if isinstance(version, str) and re.fullmatch(r"[a-zA-Z0-9.-]{1,80}", version) else "unknown",
            "evidence": evidence, "profile": payload, "measurement_sha256": digest(payload)}
    if usb_timing is not None:
        if transport != "usb" or payload.get("timing_contract"):
            raise ValueError("Legacy USB timing requires a legacy USB profile")
        doc["usb_timing"] = legacy_usb_timing(payload, usb_timing)
        doc["evidence"] = "usb_legacy_timing"
        doc["measurement_sha256"] = digest({"profile": payload, "usb_timing": doc["usb_timing"]})
    if validation is not None:
        if (transport != "wifi" or not isinstance(validation, dict)
                or set(validation) != {"status", "captures"}
                or validation["status"] not in ("PASS", "FAIL")
                or type(validation["captures"]) is not int
                or not 1 <= validation["captures"] <= 500):
            raise ValueError("Invalid reference check summary")
        doc["reference_check_reported"] = validation
    return doc


def verify(doc):
    if not isinstance(doc, dict):
        raise ValueError("Invalid contribution")
    if doc.get("transport") == "wifi":
        profile = {**doc["profile"], "mac_address": SYNTHETIC_MAC}
    else:
        profile = doc["profile"]
    expected = document(doc["transport"], profile, doc["application_version"], doc.get("reference_check_reported"), usb_timing=doc.get("usb_timing"))
    if canonical(doc) != canonical(expected):
        raise ValueError("Contribution schema, privacy rules or digest mismatch")
    return doc


def pack(doc):
    raw = canonical(verify(doc))
    if len(raw) > MAX_JSON:
        raise ValueError("Contribution too large")
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(zipfile.ZipInfo(ENTRY), raw, compress_type=zipfile.ZIP_DEFLATED)
    data = stream.getvalue()
    if len(data) > MAX_ZIP:
        raise ValueError("Contribution ZIP too large")
    return data


def unpack(data):
    if len(data) > MAX_ZIP:
        raise ValueError("Contribution ZIP too large")
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        entries = z.infolist()
        if len(entries) != 1 or entries[0].filename != ENTRY or entries[0].file_size > MAX_JSON:
            raise ValueError("Unexpected ZIP contents")
        with z.open(entries[0]) as stream:
            raw = stream.read(MAX_JSON+1)
        if len(raw) > MAX_JSON:
            raise ValueError("Contribution JSON too large")
    return verify(json.loads(raw))


def issue_body(data):
    doc = unpack(data)
    encoded = base64.b64encode(data).decode("ascii")
    body = ("Review-only camera characterization. Physical validation required.\n\n"
            f"Measurement SHA-256: {doc['measurement_sha256']}\n\n"
            f"```{MARKER}\n{encoded}\n```")
    if len(body) > 60000:
        raise ValueError("Contribution is too large for GitHub; export ZIP instead")
    return body


def from_issue(body):
    matches = re.findall(r"```" + MARKER + r"\n([A-Za-z0-9+/=]+)\n```", body)
    if len(matches) != 1 or len(matches[0]) > MAX_ZIP * 2:
        raise ValueError("Missing or oversized contribution")
    return unpack(base64.b64decode(matches[0], validate=True))


def version():
    root = CONFIGS_DIR.parent
    try:
        version = json.loads((root / "RELEASE_MANIFEST.json").read_text())["version"]
        if isinstance(version, str) and re.fullmatch(r"[a-zA-Z0-9.-]{1,80}", version):
            return version
    except (OSError, ValueError, TypeError, KeyError):
        pass
    for name in ("RELEASE_VERSION", "BUILD_COMMIT"):
        try:
            value = (root / name).read_text().strip()
            if re.fullmatch(r"[a-zA-Z0-9.-]{1,80}", value):
                return value
        except OSError:
            pass
    return "development"


def catalog():
    """Only saved model data. No camera discovery or hardware operations."""
    found = {}
    def add(transport, profile):
        validation = None
        timing = None
        if transport == "usb" and not profile.get("timing_contract"):
            path = CONFIGS_DIR / "camera_timing" / (profile["backend"].removeprefix("profile-") + ".json")
            try:
                if path.stat().st_size > MAX_JSON:
                    raise ValueError("USB timing document too large")
                timing = json.loads(path.read_text())
                if not isinstance(timing, dict):
                    raise ValueError("Invalid USB timing document")
            except FileNotFoundError:
                pass
        if transport == "wifi":
            check = load_reference_check(profile, profile["mac_address"])
            if check.get("status") in ("PASS", "FAIL"):
                validation = pick(check, ("status", "captures"))
        doc = document(transport, profile, version(), validation, usb_timing=timing)
        key = doc["measurement_sha256"]
        found[key] = doc
    # discover_profiles validates identities and rejects ambiguous profiles.
    for p in discover_profiles(CONFIGS_DIR / "camera_profiles").values():
        try:
            add("usb", p)
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            continue
    for path in sorted(DIRECTORY.glob("models/*.json")):
        try:
            if path.stat().st_size <= MAX_JSON:
                add("wifi", json.loads(path.read_text()))
        except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
            continue
    return found


def catalog_entries(docs):
    return [{"id": key, "model": doc["profile"]["model"], "transport": doc["transport"],
             "evidence": doc["evidence"]} for key,doc in docs.items()]
