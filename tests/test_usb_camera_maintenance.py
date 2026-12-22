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
    assert written == [(items[0]["path"], "M"), (items[1]["path"], "NEF (Raw)"),
                       (items[5]["path"], "8256x5504")]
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
