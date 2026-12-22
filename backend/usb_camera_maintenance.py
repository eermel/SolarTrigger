"""Conservative USB maintenance: profile targets plus explicit live capabilities."""
import re

from backend.camera_auxiliary_capabilities import _walk, _write_confirm, _same
from backend.sony_camera_maintenance import LABELS

# Never equate gphoto's software autofocus command with AF-with-shutter.
# Exposure duration, aperture, ISO and drive mode belong to the capture plan.
SPECS = (
    ("ExposureProgramMode", "manual_mode", ("expprogram",), ("M", "Manual")),
    ("ShutterType", "shutter_mode", ("shuttertype", "shuttermode"), ()),
    ("TimeShiftShooting", None, ("preshot", "preshoot", "precapture"), ("Off",)),
    ("FileType", "raw", ("imagequality",), ("RAW", "NEF (Raw)")),
    ("RAW_FileCompressionType", None, ("rawcompression",), ("Lossless", "Lossless compressed")),
    ("StillImageStoreDestination", "capture_target", ("capturetarget",), ("Memory card",)),
    ("WhiteBalance", None, ("whitebalance",), ("Daylight",)),
    ("LongExposureNR", None, ("longexpnr",), ("Off",)),
    ("FocusMode", None, ("focusmode",), ("MF", "Manual", "Manual Focus")),
    ("AFWithShutter", None, ("afwithshutter",), ("Off",)),
    ("PreAF", None, ("preaf",), ("Off",)),
    ("AutoISO", None, ("autoiso",), ("Off",)),
    ("HighISONR", None, ("highisonr",), ("Off",)),
    ("RAWResolution", None, ("rawimagesize",), ()),
)
EXTRA_LABELS = {"AutoISO": "Auto ISO", "HighISONR": "High ISO NR", "RAWResolution": "RAW resolution"}


def _target(choices, options):
    matched = [choice for choice in choices if isinstance(choice, str)
               and choice.casefold() in {v.casefold() for v in options}]
    return matched[0] if len(matched) == 1 else None


def _resolution(choices):
    sizes = [re.fullmatch(r"(\d+)\s*x\s*(\d+)", str(c), re.I) for c in choices]
    if not sizes or not all(sizes):
        return None
    return max(zip(choices, sizes), key=lambda pair: int(pair[1][1]) * int(pair[1][2]))[0]


def _plan(items, commands):
    for name, command, names, options in SPECS:
        spec = (commands or {}).get(command) if command else None
        spec = spec if isinstance(spec, dict) else {}
        path = spec.get("path")
        matches = [item for item in items if
                   (item.get("path") == path if path else item.get("name") in names)]
        item = matches[0] if len(matches) == 1 else {}
        actual = item.get("value")
        choices = item.get("choices") or []
        target = spec.get("value") if path else (
            _resolution(choices) if name == "RAWResolution" else _target(choices, options))
        # Read-only widgets can still match a known default even with no choices.
        if target is None and len(options) == 1:
            target = options[0]
        if target is None and isinstance(actual, str):
            target = _target([actual], options)
        if target is None and options:
            target = options[0]
        writable = bool(item and item.get("readonly") is False and
                        spec.get("set") is not False and target is not None and
                        target in choices and name != "FocusMode")
        status = ("unknown" if actual is None or target is None else
                  "compliant" if _same(actual, target) else
                  "adjustable" if writable else "manual")
        yield {
            "name": name, "label": LABELS.get(name, EXTRA_LABELS.get(name, name)),
            "actual": str(actual) if actual is not None else "Not reported",
            "target": str(target) if target is not None else "Not established",
            "status": status,
            "access": ("Not reported" if not item else "Remote" if writable else "Manual / read only"),
        }, item.get("path"), target


def read_settings(camera, commands):
    return [row for row, _, _ in _plan(_walk(camera), commands)]


def apply_settings(camera, commands):
    # Re-read before every write: another setting may change available choices.
    # An ambiguous write failure stops the operation; no automatic replay.
    items = _walk(camera)
    for name, *_ in SPECS:
        row, path, target = next(entry for entry in _plan(items, commands)
                                 if entry[0]["name"] == name)
        if row["status"] == "adjustable":
            _write_confirm(camera, path, target)
            items = _walk(camera)
