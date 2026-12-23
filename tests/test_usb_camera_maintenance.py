from backend import usb_camera_maintenance as usb


def widget(name, actual, choices=(), readonly=False, path=None):
    return dict(name=name, path=path or "/main/capturesettings/" + name,
                value=actual, choices=list(choices), readonly=readonly)


def test_d850_capabilities_and_profile_targets(monkeypatch):
    items = [
        widget("expprogram", "A", ["A", "M"]),
        widget("imagequality", "JPEG", ["JPEG", "NEF (Raw)"]),
        widget("focusmode", "AF-S", readonly=True),
        widget("autofocus", "On", ["On", "Off"]),
        widget("rawcompression", "Lossless", ["Lossless", "Compressed"]),
        widget("rawimagesize", "4128x2752", ["4128x2752", "8256x5504"]),
        widget("capturemode", "Continuous Low Speed", readonly=True),
    ]
    commands = {"manual_mode": {"path": items[0]["path"], "value": "M", "set": True},
                "raw": {"path": items[1]["path"], "value": "NEF (Raw)", "set": True}}
    monkeypatch.setattr(usb, "_walk", lambda _: items)
    def rows():
        return {r["name"]: r for r in usb.read_settings(None, commands)}
    before = rows()
    assert before["ExposureProgramMode"]["status"] == "adjustable"
    assert before["FocusMode"]["status"] == "manual"
    assert before["AFWithShutter"]["status"] == "unknown"
    assert before["ShutterType"]["status"] == "unknown"
    assert "DriveMode" not in before
    assert before["RAW_FileCompressionType"]["status"] == "compliant"
    written = []
    def write(_, path, value):
        written.append((path, value))
        next(item for item in items if item["path"] == path)["value"] = value
    monkeypatch.setattr(usb, "_write_confirm", write)
    usb.apply_settings(None, commands)
    assert written == [(items[0]["path"], "M"), (items[1]["path"], "NEF (Raw)")]
    assert "RAWResolution" not in rows()
    assert rows()["ExposureProgramMode"]["status"] == "compliant"
    assert rows()["FocusMode"]["status"] == "manual"


def test_ambiguous_widget_and_unavailable_target_are_never_written(monkeypatch):
    items = [widget("whitebalance", "Auto", ["Auto", "Daylight"]),
             widget("whitebalance", "Auto", ["Auto", "Daylight"], path="/other/whitebalance"),
             widget("shuttertype", "Mechanical", ["Mechanical", "Electronic"]),
             widget("imagequality", "JPEG", ["JPEG"])]
    monkeypatch.setattr(usb, "_walk", lambda _: items)
    monkeypatch.setattr(usb, "_write_confirm", lambda *_: (_ for _ in ()).throw(AssertionError("unexpected write")))
    usb.apply_settings(None, {})


def test_functional_discovery_restores_and_requires_real_transition(monkeypatch):
    from types import SimpleNamespace
    items = [widget("whitebalance", "Daylight", ["Daylight", "Auto"]),
             widget("rawimagesize", "4128x2752", ["4128x2752", "8256x5504"]),
             widget("autoiso", "On", ["Off", "On"]),
             widget("highisonr", "High", ["Off", "High"]),
             widget("autofocus", "On", ["On", "Off"]),
             widget("focusmode", "AF-S", readonly=True)]
    monkeypatch.setattr(usb, "_walk", lambda _: items)
    writes = []
    def write(_, path, value):
        writes.append((path, value))
        next(item for item in items if item["path"] == path)["value"] = value
    monkeypatch.setattr(usb, "_write_confirm", write)
    job = SimpleNamespace(check=lambda: None, log=lambda _: None)
    functional = usb.characterize_settings(None, {}, job)
    assert items[0]["value"] == "Daylight" and items[1]["value"] == "4128x2752"
    assert functional["settings"]["WhiteBalance"]["set_proven"]
    from backend.camera_info_contract import PARAMETERS
    assert tuple(functional["settings"]) == tuple(name for name, _ in PARAMETERS)
    assert len(functional["settings"]) == 11
    assert not functional["settings"]["AFWithShutter"]["set_proven"]
    assert not functional["settings"]["FocusMode"]["set_proven"]
    assert "timing_defaults" not in functional
    assert writes == [(items[0]["path"], "Auto"), (items[0]["path"], "Daylight")]
    writes.clear()
    usb.apply_settings(None, {}, functional)
    assert writes == []
    assert [item["value"] for item in items[1:4]] == ["4128x2752", "On", "High"]


def test_failed_restore_fails_functional_probe(monkeypatch):
    from types import SimpleNamespace
    import pytest
    item = widget("whitebalance", "Auto", ["Auto", "Daylight"])
    monkeypatch.setattr(usb, "_walk", lambda _: [item])
    def write(_, path, value):
        if value == "Auto":
            raise RuntimeError("restore failed")
        item["value"] = value
    monkeypatch.setattr(usb, "_write_confirm", write)
    with pytest.raises(usb.FunctionalRestoreError):
        usb.characterize_settings(None, {}, SimpleNamespace(check=lambda: None, log=lambda _: None))


def test_enrichment_preserves_timing_and_capture_commands(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    import json
    from backend import camera_characterization as char
    from backend import camera_auxiliary_capabilities as caps
    from backend import lens_discovery
    root = Path(__file__).resolve().parents[1]
    slug = "nikon_nikon_dsc_d850_8769b3e7"
    paths = {}
    for folder in ("camera_profiles", "camera_timing"):
        dest = tmp_path / "configs" / folder / (slug + ".json")
        dest.parent.mkdir(parents=True)
        dest.write_bytes((root / "configs" / folder / (slug + ".json")).read_bytes())
        paths[folder] = dest
    original = json.loads(paths["camera_profiles"].read_text())
    timing = paths["camera_timing"].read_bytes()
    monkeypatch.setattr(usb, "_walk", lambda _: [])
    monkeypatch.setattr(caps, "_walk", lambda _: [])
    monkeypatch.setattr(caps, "_clock_capability", lambda *_: {"local_sync_supported": False})
    monkeypatch.setattr(caps, "read_camera_storage", lambda _: {})
    monkeypatch.setattr(caps, "storage_capability_from_snapshot", lambda _: {"query_supported": False})
    monkeypatch.setattr(lens_discovery, "project_gphoto_lens", lambda _: {"focal_length_mm": 50})
    job = SimpleNamespace(check=lambda: None, log=lambda _: None)
    entry = {k: original[k] for k in ("backend", "manufacturer", "model")}
    char.enrich_functional_profile(None, entry, tmp_path, job)
    updated = json.loads(paths["camera_profiles"].read_text())
    assert paths["camera_timing"].read_bytes() == timing
    assert {k: v for k, v in updated.items() if k != "capabilities"} == {
        k: v for k, v in original.items() if k != "capabilities"}
    assert usb.functional_complete(updated)
    assert updated["capabilities"]["maintenance"]["focal_length_readable"]
    assert "timing_defaults" not in updated["capabilities"]["maintenance"]

def test_legacy_extra_settings_are_not_defaults_or_written(monkeypatch):
    from backend.camera_info_contract import PARAMETERS
    items = [
        widget("autoiso", "On", ["Off", "On"]),
        widget("highisonr", "High", ["Off", "High"]),
        widget("rawimagesize", "4128x2752", ["4128x2752", "8256x5504"]),
        widget("whitebalance", "Auto", ["Auto", "Daylight"]),
    ]
    baseline = {
        name: {"path": item["path"], "value": target, "set_proven": True}
        for name, item, target in zip(
            ("AutoISO", "HighISONR", "RAWResolution", "WhiteBalance"),
            items, ("Off", "Off", "8256x5504", "Daylight"))
    }
    functional = {"version": usb.VERSION, "settings": {
        **{name: {} for name, _ in PARAMETERS}, **baseline}}
    assert usb.functional_complete({"capabilities": {"maintenance": functional}})
    assert usb.timing_defaults(functional, {}) == {"WhiteBalance": baseline["WhiteBalance"]}
    monkeypatch.setattr(usb, "_walk", lambda _: items)
    writes = []

    def write(_, path, value):
        writes.append((path, value))
        next(item for item in items if item["path"] == path)["value"] = value

    monkeypatch.setattr(usb, "_write_confirm", write)
    assert usb.apply_settings(None, {}, functional) == ["WhiteBalance"]
    assert writes == [(items[3]["path"], "Daylight")]
    assert [item["value"] for item in items[:3]] == ["On", "High", "4128x2752"]
    assert tuple(row["name"] for row in usb.read_settings(None, {}, functional)) == tuple(
        name for name, _ in PARAMETERS)


def test_legacy_measured_baseline_is_read_only_at_initialization(monkeypatch):
    import pytest
    from plugins.camera.profile import ProfilePlugin
    items = [
        widget("autoiso", "Off", ["Off", "On"]),
        widget("highisonr", "Off", ["Off", "High"]),
        widget("rawimagesize", "8256x5504", ["4128x2752", "8256x5504"]),
    ]
    baseline = {name: {"path": item["path"], "value": item["value"], "set_proven": True}
                for name, item in zip(("AutoISO", "HighISONR", "RAWResolution"), items)}
    plugin = object.__new__(ProfilePlugin)
    plugin.commands = {"iso": {"value": "100"}}
    plugin.profile = {"capabilities": {"maintenance": {"timing_defaults": baseline}}}
    plugin.camera = object()
    plugin.clear_runtime_state = lambda: None
    plugin.preflight = lambda required: required
    monkeypatch.setattr(usb, "_walk", lambda _: items)
    def unexpected(*args):
        raise AssertionError("Excluded legacy properties must never be written")
    monkeypatch.setattr(usb, "_write_confirm", unexpected)

    assert plugin.init_settings()["iso"] == 100
    for name, item, other in zip(baseline, items, ("On", "High", "4128x2752")):
        original = item["value"]
        item["value"] = other
        with pytest.raises(RuntimeError, match=f"Legacy timing setting not verified: {name}"):
            plugin.init_settings()
        item["value"] = original
