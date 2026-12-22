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
    assert rows()["RAWResolution"]["status"] == "manual"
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
    assert functional["settings"]["RAWResolution"]["set_proven"]
    assert not functional["settings"]["AFWithShutter"]["set_proven"]
    assert not functional["settings"]["FocusMode"]["set_proven"]
    assert "timing_defaults" not in functional
    assert writes == [(items[0]["path"], "Auto"), (items[0]["path"], "Daylight"),
                      (items[1]["path"], "8256x5504"), (items[1]["path"], "4128x2752")]
    writes.clear()
    usb.apply_settings(None, {}, functional)
    assert writes == [(items[1]["path"], "8256x5504")]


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
