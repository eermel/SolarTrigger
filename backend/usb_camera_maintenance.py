"""USB functional characterization and maintenance. Never fires the shutter."""
from copy import deepcopy
from datetime import datetime, timezone

from backend.camera_auxiliary_capabilities import (
    _walk, _write_confirm, _same, _looks_like_shutter_control,
    _classify_shutter_choice,
)
from backend.sony_camera_maintenance import LABELS

VERSION = 1
SPECS = (
    ("ExposureProgramMode", "manual_mode", ("expprogram",), ("M", "Manual")),
    ("ShutterType", "shutter_mode", ("shuttertype", "shuttermode"), ("Electronic",)),
    ("TimeShiftShooting", None, ("preshot", "preshoot", "precapture"), ("Off",)),
    ("FileType", "raw", ("imagequality",), ("RAW", "NEF (Raw)")),
    ("RAW_FileCompressionType", None, ("rawcompression",), ("Lossless", "Lossless compressed")),
    ("StillImageStoreDestination", "capture_target", ("capturetarget",), ("Memory card",)),
    ("WhiteBalance", None, ("whitebalance",), ("Daylight",)),
    ("LongExposureNR", None, ("longexpnr",), ("Off",)),
    ("FocusMode", None, ("focusmode",), ("MF", "Manual", "Manual Focus")),
    ("AFWithShutter", None, ("afwithshutter",), ("Off",)),
    ("PreAF", None, ("preaf",), ("Off",)),
)
# Older full timing characterizations may have measured these settings.
# They are no longer operator defaults and must never be written by maintenance.
LEGACY_TIMING_SETTINGS = {"AutoISO": "autoiso", "HighISONR": "highisonr",
                          "RAWResolution": "rawimagesize"}
# Only an explicitly understood alternative may be used for a round-trip proof.
ALTERNATES = {
    "ExposureProgramMode": ("P", "A", "S", "Program", "Aperture priority"),
    "ShutterType": ("Mechanical", "Electronic Front Curtain"),
    "TimeShiftShooting": ("On",), "RAW_FileCompressionType": ("Compressed", "Uncompressed"),
    "WhiteBalance": ("Auto",), "LongExposureNR": ("On",), "AFWithShutter": ("On",),
    "PreAF": ("On",),
    "FocusMode": ("AF-S", "AF-C", "AF"),
}


def _target(choices, options):
    matched = [choice for choice in choices if isinstance(choice, str)
               and choice.casefold() in {v.casefold() for v in options}]
    return matched[0] if len(matched) == 1 else None


def _candidate(items, name, spec, names, options):
    path = spec.get("path")
    matches = [item for item in items if
               (item.get("path") == path if path else
                _looks_like_shutter_control(item) if name == "ShutterType" else item.get("name") in names)]
    item = matches[0] if len(matches) == 1 else {}
    choices = item.get("choices") or []
    actual = item.get("value")
    if path:
        target = spec.get("value")
    elif name == "ShutterType":
        electronic = [c for c in choices if _classify_shutter_choice(c) == "electronic"]
        target = electronic[0] if len(electronic) == 1 else None
        if not choices and item.get("name") == "electronicshutter" and type(actual) in (bool, int):
            target = type(actual)(1)
    else:
        target = _target(choices, options)
    if target is None and isinstance(actual, str):
        target = _target([actual], options)
    if target is None and options and name != "ShutterType":
        target = options[0]
    return item, target


def _live_writable(item, target):
    return bool(item and item.get("readonly") is False and target is not None and
                (target in (item.get("choices") or []) or
                 (item.get("name") == "electronicshutter" and type(target) in (bool, int))))


def _plan(items, commands, functional=None):
    records = (functional or {}).get("settings", {})
    for name, command, names, options in SPECS:
        core = (commands or {}).get(command) if command else None
        core = core if isinstance(core, dict) else {}
        record = records.get(name, {})
        spec = record if record.get("path") else core
        item, target = _candidate(items, name, spec, names, options)
        actual = item.get("value")
        proven = (record.get("set_proven") is True if record.get("path") else
                  bool(core.get("path") and core.get("set") is True))
        writable = proven and _live_writable(item, target)
        status = ("unknown" if actual is None or target is None else
                  "compliant" if _same(actual, target) else
                  "adjustable" if writable else "manual")
        yield {
            "name": name, "label": LABELS.get(name, name),
            "actual": str(actual) if actual is not None else "Not reported",
            "target": str(target) if target is not None else "Not established",
            "status": status,
            "access": ("Not reported" if not item else "Remote" if writable else
                       "Manual / read only" if item.get("readonly") else "Manual / SET not proven"),
        }, item.get("path"), target


def read_settings(camera, commands, functional=None):
    return [row for row, _, _ in _plan(_walk(camera), commands, functional)]


def apply_settings(camera, commands, functional=None, *, only=None, strict=False):
    items = _walk(camera)
    changed = []
    for name, *_ in SPECS:
        if only is not None and name not in only:
            continue
        row, path, target = next(entry for entry in _plan(items, commands, functional)
                                 if entry[0]["name"] == name)
        if row["status"] == "adjustable":
            _write_confirm(camera, path, target)
            changed.append(name)
            items = _walk(camera)
        if strict:
            verified = next(r for r, _, _ in _plan(items, commands, functional) if r["name"] == name)
            if verified["status"] != "compliant":
                raise RuntimeError(f"Characterized setting not verified: {name}")
    if strict and only is not None:
        # Legacy timing evidence remains valid only at its measured baseline.
        # Check it read-only; never restore these removed settings by SET.
        records = (functional or {}).get("settings", {})
        for name in LEGACY_TIMING_SETTINGS:
            if name not in only:
                continue
            record = records.get(name, {})
            matches = [item for item in items if item.get("path") == record.get("path")]
            target = record.get("value")
            if (not record.get("path") or len(matches) != 1 or target is None or
                    matches[0].get("value") is None or not _same(matches[0]["value"], target)):
                raise RuntimeError(f"Legacy timing setting not verified: {name}; "
                                   "restore manually or recharacterize timing")
    return changed


class FunctionalRestoreError(RuntimeError):
    """Never publish evidence when the camera could not be restored."""


def characterize_settings(camera, commands, job):
    """Enumerate, prove an actual safe SET transition and restore, without capture."""
    results = {}
    for name, command, names, options in SPECS:
        job.check()
        spec = (commands or {}).get(command, {}) if command else {}
        items = _walk(camera)
        item, target = _candidate(items, name, spec, names, options)
        actual = item.get("value")
        record = {"detected": bool(item), "get": actual is not None,
                  "set_proven": False, "value": target}
        results[name] = record
        if not item:
            continue
        record.update(path=item["path"], readonly=item["readonly"], choices=deepcopy(item.get("choices") or []))
        if not _live_writable(item, target) or spec.get("set") is False or actual is None:
            continue
        # Core commands were already qualified by the photographic characterizer.
        if spec.get("set") is True and spec.get("path") == item["path"]:
            record["set_proven"] = True
            continue
        alternate = None
        if not _same(actual, target):
            alternate = target
        elif item.get("name") == "electronicshutter" and type(actual) in (bool, int):
            alternate = type(actual)(0)
        else:
            allowed = {v.casefold() for v in ALTERNATES.get(name, ())}
            alternate = next((v for v in record["choices"] if isinstance(v, str) and v.casefold() in allowed), None)
        if alternate is None or _same(alternate, actual):
            continue
        # Only the allowlisted widget is written. Check known photographic
        # state after restoration; unexpected side effects stop publication.
        watched_paths = {i.get("path") for i in items
                         if i.get("name") in ({n for _, _, ns, _ in SPECS for n in ns}
                                               | set(LEGACY_TIMING_SETTINGS.values()))
                         or any(c.get("path") == i.get("path") for k, c in commands.items()
                                if k in {"iso", "shutter", "aperture", "capture_mode", "manual_mode", "raw", "capture_target"})}
        before = {i["path"]: i.get("value") for i in items if i["path"] in watched_paths}
        try:
            _write_confirm(camera, item["path"], alternate)
            if not _same(alternate, target):
                _write_confirm(camera, item["path"], target)
            record["set_proven"] = True
        except Exception as exc:
            record["error"] = str(exc)
        finally:
            try:
                current = {i["path"]: i.get("value") for i in _walk(camera)}
                if not _same(current.get(item["path"]), actual):
                    _write_confirm(camera, item["path"], actual)
                after = {i["path"]: i.get("value") for i in _walk(camera)}
                if any(not _same(after.get(path), value) for path, value in before.items()):
                    raise RuntimeError("Photographic configuration changed during probe")
            except Exception as exc:
                raise FunctionalRestoreError(f"Cannot restore {name}: {exc}") from exc
        job.log(f"FUNCTIONAL {name}: GET={record['get']} SET={record['set_proven']}")
    return {"version": VERSION, "checked_at_utc": datetime.now(timezone.utc).isoformat(),
            "settings": results, "gps_metadata": {"set_proven": False}}


def functional_complete(profile):
    document = (profile.get("capabilities") or {}).get("maintenance") or {}
    return (document.get("version") == VERSION and
            {s[0] for s in SPECS}.issubset(document.get("settings", {})))


def timing_defaults(functional, commands):
    """Only supplementary, proven settings; core preflight remains unchanged."""
    return {name: deepcopy(functional["settings"][name]) for name, command, *_ in SPECS
            if functional["settings"].get(name, {}).get("set_proven") is True
            and not commands.get(command)}
