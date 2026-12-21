from datetime import datetime, timedelta, timezone
import threading

import pytest

from backend import devices
from backend.state_store import StateStore


def test_ttl_expired_is_strictly_after_72_hours_and_normalizes_dates():
    now = datetime(2026, 8, 22, 12, tzinfo=timezone.utc)

    assert not devices.ttl_expired("2026-08-19T12:00:00Z", now)
    assert devices.ttl_expired("2026-08-19T11:59:59+00:00", now)
    assert not devices.ttl_expired("2026-08-19T12:00:00", now)
    assert not devices.ttl_expired(now - timedelta(hours=72), now)
    assert devices.ttl_expired(None, now)
    assert devices.ttl_expired("not-a-date", now)


@pytest.mark.parametrize(
    ("payload", "expected_plugin", "expected_active"),
    [
        (None, None, False),
        ("", "", False),
        ("none", "none", False),
        ("gpsd", "gpsd", True),
    ],
)
def test_normalize_selection_strings(payload, expected_plugin, expected_active):
    assert devices.normalize_selection(payload) == {
        "plugin": expected_plugin,
        "active": expected_active,
    }


def test_normalize_selection_preserves_mapping_keys_and_overrides_active():
    payload = {"plugin": "onstep", "active": False, "port": "/dev/test"}

    assert devices.normalize_selection(payload) == {
        "plugin": "onstep",
        "active": True,
        "port": "/dev/test",
    }


def test_camera_plugin_for_model_returns_characterized_profile(monkeypatch):
    import backend.camera_profiles as camera_profiles

    monkeypatch.setattr(
        camera_profiles,
        "profile_for_model",
        lambda model: {"backend": "profile-test"} if model == "Test model" else None,
    )

    assert devices.camera_plugin_for_model("Test model") == "profile-test"


def test_camera_plugin_for_model_has_no_reference_plugin_fallback(monkeypatch):
    import backend.camera_profiles as camera_profiles

    monkeypatch.setattr(camera_profiles, "profile_for_model", lambda _model: None)
    monkeypatch.setattr(
        devices.camera,
        "_load_reference_plugin_classes",
        lambda: (_ for _ in ()).throw(
            AssertionError("production detection must not inspect reference plugins")
        ),
    )

    assert devices.camera_plugin_for_model("Sony ILCE-7M5 (PC Control)") is None


def test_detect_camera_reports_uncharacterized_model_without_suggestion(monkeypatch):
    import backend.camera_profiles as camera_profiles

    monkeypatch.setattr(camera_profiles, "profile_for_model", lambda _model: None)

    result = devices.detect_camera("Test model")

    assert result["detected"] is True
    assert result["detected_model"] == "Test model"
    assert result["suggested_plugin"] is None


def test_detect_camera_reports_characterized_profile(monkeypatch):
    import backend.camera_profiles as camera_profiles

    monkeypatch.setattr(
        camera_profiles,
        "profile_for_model",
        lambda model: {"backend": "profile-camera"} if model == "Test model" else None,
    )

    result = devices.detect_camera("Test model")

    assert result["detected"] is True
    assert result["suggested_plugin"] == "profile-camera"


def test_detect_camera_autodetects_model_when_missing(monkeypatch):
    monkeypatch.setattr(
        devices.camera,
        "get_camera_model",
        lambda _camera: "Detected model",
    )
    monkeypatch.setattr(
        devices,
        "camera_plugin_for_model",
        lambda model: "profile-camera" if model == "Detected model" else None,
    )

    result = devices.detect_camera()

    assert result["detected"] is True
    assert result["detected_model"] == "Detected model"
    assert result["suggested_plugin"] == "profile-camera"


class _Probe:
    def __init__(self, outcome):
        self.outcome = outcome

    def probe(self):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_detect_gps_uses_only_the_live_udev_alias(monkeypatch, tmp_path):
    alias = tmp_path / "gps0"
    target = tmp_path / "ttyUSB0"
    monkeypatch.setattr(devices, "GPS_USB_PATH", alias)
    monkeypatch.setattr(devices.gps, "available_plugins",
                        lambda: pytest.fail("GPS detection must not probe drivers"))

    assert devices.detect_gps()["detected"] is False
    alias.symlink_to(target)
    assert devices.detect_gps()["detected"] is False
    target.touch()
    assert devices.detect_gps() == {
        "detected": True, "detected_info": ["gpsd"],
        "detected_model": None, "suggested_plugin": "gpsd",
    }
    target.unlink()
    assert devices.detect_gps()["detected"] is False



@pytest.mark.parametrize("category", ["focuser", "mount"])
@pytest.mark.parametrize(
    ("outcomes", "detected", "suggested"),
    [
        ({"first": True, "second": False}, True, "first"),
        ({"first": True, "second": True}, True, None),
        ({"first": False, "second": RuntimeError("unavailable")}, False, None),
    ],
)
def test_detect_loaded_registry_plugins(
    monkeypatch, category, outcomes, detected, suggested
):
    registry_module = getattr(devices, category)
    loader_name = "load_focuser" if category == "focuser" else "load_mount"
    monkeypatch.setattr(
        registry_module,
        "available_plugins",
        lambda: [{"id": "none"}] + [{"id": key} for key in outcomes],
    )
    monkeypatch.setattr(
        registry_module,
        loader_name,
        lambda plugin_id, log_fn: _Probe(outcomes[plugin_id]),
    )

    result = getattr(devices, f"detect_{category}")()

    assert result["detected"] is detected
    assert result["suggested_plugin"] == suggested


def test_detect_all_isolates_timeout_and_error(monkeypatch):
    blocked = threading.Event()
    good_result = {
        "detected": True,
        "detected_info": "ready",
        "detected_model": None,
        "suggested_plugin": "unique",
    }

    def wait_forever_for_test():
        blocked.wait(1)
        return good_result

    monkeypatch.setattr(
        devices,
        "DETECTORS",
        {
            "camera": wait_forever_for_test,
            "gps": lambda: good_result,
            "focuser": lambda: (_ for _ in ()).throw(RuntimeError("failed")),
            "mount": lambda: good_result,
        },
    )
    try:
        result = devices.detect_all(
            {"camera": 0.01, "gps": 0.2, "focuser": 0.2, "mount": 0.2}
        )
    finally:
        blocked.set()

    assert result["camera"]["detected_info"] == {"timeout": True}
    assert result["gps"] == good_result
    assert result["focuser"]["detected_info"] == {"error": "failed"}
    assert result["mount"] == good_result


def test_detect_all_applies_independent_category_deadlines(monkeypatch):
    release = threading.Event()

    def delayed():
        release.wait(0.05)
        return {"detected": True, "detected_info": None,
                "detected_model": None, "suggested_plugin": "found"}

    monkeypatch.setattr(devices, "DETECTORS", dict.fromkeys(devices.CATEGORIES, delayed))
    timer = threading.Timer(0.03, release.set)
    timer.start()
    try:
        result = devices.detect_all(
            {"camera": 0.01, "gps": 0.1, "focuser": 0.1, "mount": 0.1}
        )
    finally:
        release.set()
        timer.cancel()

    assert result["camera"]["detected_info"] == {"timeout": True}
    assert all(result[name]["detected"] for name in ("gps", "focuser", "mount"))


def test_detection_only_probes_without_persisting_or_acting(monkeypatch):
    calls = []

    class ReadOnlyPlugin:
        def __init__(self, plugin_id):
            self.plugin_id = plugin_id

        def probe(self):
            calls.append((self.plugin_id, "probe"))
            return True

        def connect(self):
            pytest.fail("detection must not connect hardware")

        def move(self, *_args):
            pytest.fail("detection must not move hardware")

        def start_tracking(self, *_args):
            pytest.fail("detection must not start hardware")

        def trigger(self, *_args):
            pytest.fail("detection must not trigger hardware")

    monkeypatch.setattr(
        StateStore, "save", lambda _self: pytest.fail("detection must not persist state")
    )
    monkeypatch.setattr(
        devices,
        "camera_plugin_for_model",
        lambda _model: None,
    )
    monkeypatch.setattr(devices, "GPS_USB_PATH",
                        type("PresentAlias", (), {"exists": lambda self: True})())
    for category, loader_name in (("focuser", "load_focuser"), ("mount", "load_mount")):
        registry = getattr(devices, category)
        monkeypatch.setattr(
            registry,
            "available_plugins",
            lambda category=category: [{"id": category}],
        )
        monkeypatch.setattr(
            registry,
            loader_name,
            lambda plugin_id, log_fn: ReadOnlyPlugin(plugin_id),
        )

    result = devices.detect_all(dict.fromkeys(devices.CATEGORIES, 0.5))

    assert result["camera"]["detected"] is False
    assert all(result[name]["detected"] for name in ("gps", "focuser", "mount"))
    assert sorted(calls) == [
        ("focuser", "probe"),
        ("mount", "probe"),
    ]
