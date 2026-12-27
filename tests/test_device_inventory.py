import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend import device_inventory
from backend import devices
from backend import indi_device_manager


@pytest.fixture(autouse=True)
def _isolate_indi_serial_state(monkeypatch, tmp_path):
    # Inventory tests must not depend on learned bindings from real runs,
    # other test modules, or the host's /dev/gps0 mapping.
    monkeypatch.setattr(
        indi_device_manager,
        "INDI_MOUNT_BINDINGS_FILE",
        tmp_path / "indi_mount_bindings.json",
    )
    monkeypatch.setattr(
        indi_device_manager.IndiDeviceManager,
        "_reserved_serial_transports",
        staticmethod(lambda: set()),
    )


def _mock_discovery(monkeypatch):
    gphoto = SimpleNamespace(
        Camera=SimpleNamespace(
            autodetect=lambda: [
                ("Canon EOS R", "usb:001,006"),
                ("Canon EOS R", "usb:001,007"),
                ("Canon EOS R", "usb:001,008"),
                ("Canon EOS R", "usb:001,009"),
            ]
        )
    )
    metadata = {
        "usb:001,006": {"manufacturer": "Canon", "model": "EOS R", "serial": "ABCD1234"},
        "usb:001,007": {"manufacturer": "Canon", "model": "EOS R", "serial": "WXYZ1234"},
        "usb:001,008": {"manufacturer": "Canon", "model": "EOS R", "serial": None},
        "usb:001,009": {"manufacturer": "Canon", "model": "EOS R", "serial": None},
    }
    usb_identity = {
        "usb:001,006": {"serial": None, "physical_path": None},
        "usb:001,007": {"serial": None, "physical_path": None},
        "usb:001,008": {"serial": None, "physical_path": "sysfs-usb:1-2.3"},
        "usb:001,009": {"serial": None, "physical_path": None},
    }
    monkeypatch.setitem(__import__("sys").modules, "gphoto2", gphoto)
    monkeypatch.setattr(
        device_inventory,
        "_read_gphoto_metadata",
        lambda _provider, port: metadata[port],
    )
    monkeypatch.setattr(device_inventory, "_usb_identity", lambda port: usb_identity[port])
    monkeypatch.setattr(device_inventory, "_camera_backend", lambda _model: "gphoto2")
    monkeypatch.setattr(device_inventory, "_discover_mounts", lambda: [])
    monkeypatch.setattr(device_inventory, "_discover_focusers", lambda: [])


def test_refresh_inventory_disambiguates_stable_serials_and_bindable(monkeypatch):
    _mock_discovery(monkeypatch)

    cameras = device_inventory.refresh_inventory()["camera"]

    assert [camera["display_label"] for camera in cameras] == [
        "Canon EOS R · D1234",
        "Canon EOS R · Z1234",
        "Canon EOS R",
        "Canon EOS R",
    ]
    assert [camera["bindable"] for camera in cameras] == [True, True, True, False]
    assert cameras[2]["fallback_physical_path"] == "sysfs-usb:1-2.3"
    assert all("usb:" not in camera["display_label"] for camera in cameras)


def test_reserved_mount_is_kept_without_reprobing_owned_serial_path(
    monkeypatch, tmp_path
):
    stable_path = tmp_path / "usb-OnStep-controller"
    stable_path.touch()

    monkeypatch.setattr(device_inventory, "_discover_cameras", lambda: [])
    monkeypatch.setattr(device_inventory, "_discover_focusers", lambda: [])

    captured = {}
    from plugins import mount as mount_registry

    def fake_inventory_mounts(
        *,
        candidates=None,
        log_fn,
        exclude_physical_paths,
    ):
        captured["candidates"] = list(candidates or [])
        captured["excluded"] = set(exclude_physical_paths)
        return []

    monkeypatch.setattr(
        mount_registry,
        "inventory_mounts",
        fake_inventory_mounts,
    )

    binding = {
        "category": "mount",
        "backend": "onstep",
        "manufacturer": "OnStep",
        "model": "On-Step",
        "fallback_physical_path": str(stable_path),
    }

    inventory = device_inventory.refresh_inventory(
        reserved_mounts=[binding],
    )

    assert captured["candidates"] == ["onstep"]
    assert captured["excluded"] == {str(stable_path)}
    assert len(inventory["mount"]) == 1
    assert inventory["mount"][0]["backend"] == "onstep"
    assert inventory["mount"][0]["fallback_physical_path"] == str(stable_path)
    assert inventory["mount"][0]["present"] is True
    assert inventory["mount"][0]["bindable"] is True


@pytest.mark.parametrize(
    "configured_path,learned_path",
    [
        ("/dev/serial/by-id/usb-EQMOD", None),
        ("/dev/serial/by-id/usb-EQMOD", "/dev/serial/by-id/usb-controller"),
        (None, "/dev/serial/by-id/usb-controller"),
    ],
)
def test_reserved_eqmod_path_is_excluded_from_direct_onstep_probe(
    monkeypatch, tmp_path, configured_path, learned_path,
):
    from plugins import mount as mount_registry

    gps_path = "/dev/serial/by-id/usb-GPS"
    monkeypatch.setattr(
        indi_device_manager.IndiDeviceManager,
        "_reserved_serial_transports",
        staticmethod(lambda: {gps_path}),
    )
    # A configured INDI name alone still reserves its learned transport.
    # An unassigned INDI driver's historical mapping does not reserve a port.
    learned = {"Unassigned Mount": "/dev/serial/by-id/usb-unassigned"}
    if learned_path:
        learned["EQMod Mount"] = learned_path
    (tmp_path / "indi_mount_bindings.json").write_text(
        json.dumps({"bindings": learned}), encoding="utf-8",
    )
    calls = []

    def inventory_mounts(**kwargs):
        calls.append(kwargs)
        return []

    monkeypatch.setattr(
        mount_registry,
        "inventory_mounts",
        inventory_mounts,
    )

    mount_binding = {
        "category": "mount",
        "backend": "indi",
        "device_name": "EQMod Mount",
        "device_id": "indi:127.0.0.1:7624:EQMod Mount",
        "fallback_physical_path": configured_path,
    }

    assert device_inventory._discover_mounts(
        reserved_mounts=[mount_binding],
        indi_catalog=[],
    ) == []
    assert calls[0]["candidates"] == ["onstep"]
    expected = {path for path in (configured_path, learned_path, gps_path) if path}
    assert set(calls[0]["exclude_physical_paths"]) == expected


def test_reserved_eqmod_indi_binding_presence_comes_from_current_catalog():
    mount_binding = {
        "category": "mount",
        "backend": "indi",
        "device_name": "EQMod Mount",
        "device_id": "indi:127.0.0.1:7624:EQMod Mount",
    }
    catalog_entry = {
        "backend": "indi",
        "device_name": "EQMod Mount",
        "device_id": "indi:127.0.0.1:7624:EQMod Mount",
        "model": "EQMod Mount",
        "driver_exec": "indi_eqmod_telescope",
        "categories": ["mount"],
        "present": True,
    }

    discovered = device_inventory._discover_mounts(
        reserved_mounts=[mount_binding],
        indi_catalog=[catalog_entry],
    )

    assert len(discovered) == 1
    assert discovered[0]["device_id"] == mount_binding["device_id"]
    assert discovered[0]["present"] is True


def test_usb_presence_signature_reads_sysfs_without_hardware_probes(
    monkeypatch, tmp_path
):
    _write_usb_device(tmp_path, "1-2", 1, 6, "CAMERA-1")
    camera = tmp_path / "1-2"
    (camera / "idVendor").write_text("054c\n", encoding="utf-8")
    (camera / "idProduct").write_text("0fc6\n", encoding="utf-8")

    _write_usb_device(tmp_path, "1-3", 1, 7)
    focuser = tmp_path / "1-3"
    (focuser / "idVendor").write_text("03c3\n", encoding="utf-8")
    (focuser / "idProduct").write_text("1f10\n", encoding="utf-8")

    monkeypatch.setattr(device_inventory, "SYSFS_USB_DEVICES", tmp_path)
    monkeypatch.setattr(
        device_inventory,
        "_discover_cameras",
        lambda: (_ for _ in ()).throw(AssertionError("must not probe camera")),
    )
    monkeypatch.setattr(
        device_inventory,
        "_discover_indi_catalog",
        lambda: (_ for _ in ()).throw(AssertionError("must not query INDI")),
    )

    assert device_inventory.usb_presence_signature() == (
        ("1-2", "054c", "0fc6", "CAMERA-1"),
        ("1-3", "03c3", "1f10", ""),
    )


def test_usb_operator_inventory_only_displays_present_gps_and_usb_cameras(
    monkeypatch, tmp_path
):
    for topology, address, serial in (
        ("1-1", 2, None),  # built-in hub
        ("1-1.1", 3, None),  # built-in Ethernet controller
        ("1-1.4", 4, "GPS-1"),
        ("1-2", 6, "CAMERA-1"),
        ("1-3", 7, "OTHER-DEVICE"),
        ("1-4", 8, None),
    ):
        _write_usb_device(tmp_path, topology, 1, address, serial)
    monkeypatch.setattr(device_inventory, "SYSFS_USB_DEVICES", tmp_path)
    monkeypatch.setattr(device_inventory, "get_cached_inventory", lambda: {
        "camera": [
            {"present": True, "transport_locator": "usb:001,006",
             "manufacturer": "Nikon", "model": "Nikon D850", "serial": "CAMERA-1"},
            {"present": True, "transport_locator": "usb:001,007",
             "model": "Stale camera", "serial": "OLD-CAMERA"},
            {"present": True, "transport_locator": "usb:001,008",
             "model": "Camera without serial", "fallback_physical_path": "sysfs-usb:1-4"},
            {"present": True, "transport_locator": "usb:001,009", "model": "Unplugged"},
            {"present": False, "transport_locator": "usb:001,003", "model": "Absent"},
            {"present": True, "transport_locator": "sony:01:02:03:04:05:06",
             "model": "Wi-Fi Sony"},
        ],
        "mount": [{"present": True, "transport_locator": "usb:001,004"}],
    })
    expected_cameras = [
        {"category": "camera", "label": "Nikon D850", "detail": "Serial: CAMERA-1"},
        {"category": "camera", "label": "Camera without serial", "detail": "USB camera"},
    ]
    assert device_inventory.usb_device_details(gps_present=True) == [
        {"category": "gps", "label": "GPS USB", "detail": "/dev/gps0"},
        *expected_cameras,
    ]
    assert device_inventory.usb_device_details(gps_present=False) == expected_cameras
    (tmp_path / "1-2" / "devnum").unlink()
    assert device_inventory.usb_device_details(gps_present=False) == expected_cameras[1:]


def test_cached_inventory_returns_last_refresh_without_probing(monkeypatch):
    _mock_discovery(monkeypatch)
    refreshed = device_inventory.refresh_inventory()
    monkeypatch.setattr(
        device_inventory,
        "_discover_cameras",
        lambda: (_ for _ in ()).throw(AssertionError("unexpected probe")),
    )

    cached = device_inventory.get_cached_inventory()

    assert cached == refreshed
    cached["camera"].clear()
    assert device_inventory.get_cached_inventory() == refreshed


class _ConfigNode:
    def __init__(self, values):
        self.values = values

    def get_child_by_name(self, name):
        if name not in self.values:
            raise KeyError(name)
        return SimpleNamespace(get_value=lambda: self.values[name])


class _MockCamera:
    metadata_by_port = {}

    def set_port_info(self, port):
        self.port = port

    def init(self):
        pass

    def get_config(self):
        return _ConfigNode(self.metadata_by_port[self.port])

    def exit(self):
        pass


class _MockPortInfoList:
    def load(self):
        pass

    def lookup_path(self, port):
        return port

    def __getitem__(self, port):
        return port


def _write_usb_device(root: Path, topology: str, bus: int, device: int, serial=None):
    usb_device = root / topology
    usb_device.mkdir()
    (usb_device / "busnum").write_text(f"{bus}\n", encoding="utf-8")
    (usb_device / "devnum").write_text(f"{device}\n", encoding="utf-8")
    if serial is not None:
        (usb_device / "serial").write_text(f"{serial}\n", encoding="utf-8")


def test_camera_usb_serial_precedes_protocol_serial(monkeypatch, tmp_path):
    _write_usb_device(tmp_path, "1-2", 1, 6, "USB-SERIAL-A")
    _write_usb_device(tmp_path, "1-3", 1, 7, "USB-SERIAL-B")
    _MockCamera.metadata_by_port = {
        "usb:001,006": {"manufacturer": "Nikon", "cameramodel": "Nikon D850", "serialnumber": "SDK-A"},
        "usb:001,007": {"manufacturer": "Nikon", "cameramodel": "Nikon D850", "serialnumber": "SDK-B"},
    }
    gp = SimpleNamespace(
        Camera=_MockCamera,
        PortInfoList=_MockPortInfoList,
    )
    gp.Camera.autodetect = lambda: [
        ("Nikon D850", "usb:001,006"),
        ("Nikon D850", "usb:001,007"),
    ]
    monkeypatch.setitem(__import__("sys").modules, "gphoto2", gp)
    monkeypatch.setattr(device_inventory, "SYSFS_USB_DEVICES", tmp_path)
    monkeypatch.setattr(device_inventory, "_camera_backend", lambda _model: "nikon")
    monkeypatch.setattr(device_inventory, "_discover_mounts", lambda: [])
    monkeypatch.setattr(device_inventory, "_discover_focusers", lambda: [])

    cameras = device_inventory.refresh_inventory()["camera"]

    assert [camera["serial"] for camera in cameras] == [
        "USB-SERIAL-A",
        "USB-SERIAL-B",
    ]
    assert [camera["transport_locator"] for camera in cameras] == [
        "usb:001,006",
        "usb:001,007",
    ]


def test_sysfs_topology_identity_survives_usb_address_change(monkeypatch, tmp_path):
    _write_usb_device(tmp_path, "2-4.1", 2, 9)
    monkeypatch.setattr(device_inventory, "SYSFS_USB_DEVICES", tmp_path)

    first = device_inventory._usb_identity("usb:002,009")
    (tmp_path / "2-4.1" / "busnum").write_text("3\n", encoding="utf-8")
    (tmp_path / "2-4.1" / "devnum").write_text("12\n", encoding="utf-8")
    second = device_inventory._usb_identity("usb:003,012")

    assert first == {"serial": None, "physical_path": "sysfs-usb:2-4.1"}
    assert second == first


@pytest.mark.parametrize("detected_info", [None, "", []])
def test_presence_only_mount_and_absent_focuser_return_one_and_zero(
    monkeypatch, detected_info
):
    monkeypatch.setattr(device_inventory, "_discover_cameras", lambda: [])
    monkeypatch.setattr(
        devices,
        "detect_mount",
        lambda: {
            "detected": True,
            "detected_info": detected_info,
            "suggested_plugin": "indi_mount",
        },
    )
    monkeypatch.setattr(
        devices,
        "detect_focuser",
        lambda: {"detected": False, "detected_info": "camera-only"},
    )

    inventory = device_inventory.refresh_inventory()

    assert inventory["camera"] == []
    assert inventory["focuser"] == []
    assert len(inventory["mount"]) == 1
    assert inventory["mount"][0]["backend"] == "indi_mount"
    assert inventory["mount"][0]["bindable"] is False


def test_mount_and_focuser_identities_are_normalized_and_separated(monkeypatch):
    monkeypatch.setattr(
        device_inventory,
        "_discover_cameras",
        lambda: [{"category": "camera", "backend": "gphoto2", "model": "EOS R"}],
    )
    monkeypatch.setattr(
        devices,
        "detect_mount",
        lambda: {
            "detected": True,
            "suggested_plugin": "indi_mount",
            "detected_info": [
                {"category": "camera", "usb_serial": "CAMERA-SERIAL"},
                {
                    "category": "mount",
                    "usb_serial": "MOUNT-SERIAL",
                    "physical_path": "pci-0000:00:14.0-usb-0:2",
                    "indi_device_name": "EQMod Mount",
                },
            ],
        },
    )
    from plugins import focuser as focuser_registry

    monkeypatch.setattr(
        focuser_registry,
        "inventory_focusers",
        lambda log_fn=None: [
            {
                "category": "focuser",
                "backend": "indi_focuser",
                "device_name": "MoonLite Focuser",
            }
        ],
    )

    inventory = device_inventory.refresh_inventory()

    assert [entry["category"] for entry in inventory["camera"]] == ["camera"]
    assert [entry["category"] for entry in inventory["mount"]] == ["mount"]
    assert [entry["category"] for entry in inventory["focuser"]] == ["focuser"]
    mount = inventory["mount"][0]
    assert mount["serial"] == "MOUNT-SERIAL"
    assert mount["fallback_physical_path"] == "pci-0000:00:14.0-usb-0:2"
    assert mount["device_name"] == "EQMod Mount"
    assert mount["bindable"] is True
    assert inventory["focuser"][0]["device_name"] == "MoonLite Focuser"
    assert inventory["focuser"][0]["bindable"] is False


def test_non_mapping_provider_value_and_transient_usb_are_not_stable(monkeypatch):
    monkeypatch.setattr(device_inventory, "_discover_cameras", lambda: [])
    monkeypatch.setattr(
        devices,
        "detect_mount",
        lambda: {
            "detected": True,
            "detected_info": "lx200",
            "suggested_plugin": None,
        },
    )
    from plugins import focuser as focuser_registry

    monkeypatch.setattr(
        focuser_registry,
        "inventory_focusers",
        lambda log_fn=None: [
            {
                "category": "focuser",
                "backend": "indi_focuser",
                "usb_serial": "usb:002,009",
            }
        ],
    )

    inventory = device_inventory.refresh_inventory()

    assert inventory["mount"][0]["backend"] == "lx200"
    assert inventory["mount"][0]["model"] == "lx200"
    assert inventory["mount"][0]["bindable"] is False
    assert inventory["focuser"][0]["serial"] is None
    assert inventory["focuser"][0]["bindable"] is False


def test_focuser_device_id_is_normalized_and_bindable(monkeypatch):
    monkeypatch.setattr(device_inventory, "_discover_cameras", lambda: [])
    monkeypatch.setattr(device_inventory, "_discover_mounts", lambda: [])
    monkeypatch.setattr(
        device_inventory,
        "_discover_focusers",
        lambda: [{
            "backend": "zwo_eaf",
            "manufacturer": "ZWO",
            "model": "EAF",
            "device_id": "zwo_eaf:0",
        }],
    )

    inventory = device_inventory.refresh_inventory()

    focuser = inventory["focuser"][0]
    assert focuser["device_id"] == "zwo_eaf:0"
    assert focuser["serial"] is None
    assert focuser["bindable"] is True


def test_refresh_with_usb_serial_does_not_probe_camera_protocol(
    monkeypatch, tmp_path
):
    _write_usb_device(tmp_path, "1-2", 1, 6, "USB-STABLE")

    gp = SimpleNamespace(
        Camera=SimpleNamespace(
            autodetect=lambda: [
                ("Sony ILCE-7M5 (PC Control)", "usb:001,006"),
            ]
        )
    )

    monkeypatch.setitem(__import__("sys").modules, "gphoto2", gp)
    monkeypatch.setattr(device_inventory, "SYSFS_USB_DEVICES", tmp_path)
    monkeypatch.setattr(
        device_inventory,
        "_read_gphoto_metadata",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("protocol metadata must not be probed")
        ),
    )
    monkeypatch.setattr(
        device_inventory,
        "_camera_backend",
        lambda _model: "sony",
    )
    monkeypatch.setattr(device_inventory, "_discover_mounts", lambda: [])
    monkeypatch.setattr(device_inventory, "_discover_focusers", lambda: [])

    camera = device_inventory.refresh_inventory()["camera"][0]

    assert camera["serial"] == "USB-STABLE"
    assert camera["model"] == "Sony ILCE-7M5 (PC Control)"
    assert camera["transport_locator"] == "usb:001,006"



def test_mount_and_focuser_labels_always_include_serial_suffix():
    entries = [
        {
            "category": "mount",
            "manufacturer": "Sky-Watcher",
            "model": "EQ6-R Pro",
            "serial": "MOUNT12345678",
        },
        {
            "category": "focuser",
            "manufacturer": "ZWO",
            "model": "EAF",
            "serial": "EAFABC9876",
        },
    ]

    device_inventory.build_display_labels(entries)

    assert entries[0]["display_label"] == "Sky-Watcher EQ6-R Pro - 5678"
    assert entries[1]["display_label"] == "ZWO EAF - 9876"


def test_reclassify_cached_camera_after_characterization_does_not_probe(monkeypatch):
    original = {
        "camera": [{
            "category": "camera",
            "backend": "gphoto2",
            "pilotable": False,
            "manufacturer": "Sony",
            "model": "Sony Test Camera",
            "serial": "SERIAL-1",
            "device_id": None,
            "fallback_physical_path": None,
            "present": True,
            "transport_locator": "usb:001,002",
            "bindable": True,
            "display_label": "Sony Test Camera",
        }],
        "mount": [],
        "focuser": [],
    }
    with device_inventory._cache_lock:
        device_inventory._cache.clear()
        device_inventory._cache.update(original)

    monkeypatch.setattr(
        device_inventory,
        "_discover_cameras",
        lambda: (_ for _ in ()).throw(AssertionError("unexpected camera probe")),
    )
    from backend import camera_profiles
    monkeypatch.setattr(
        camera_profiles,
        "profile_for_model",
        lambda model: (
            {"backend": "profile-sony-test-camera"}
            if model == "Sony Test Camera"
            else None
        ),
    )

    updated = device_inventory.reclassify_cached_cameras()

    assert updated["camera"][0]["backend"] == "profile-sony-test-camera"
    assert updated["camera"][0]["pilotable"] is True
    assert updated["camera"][0]["transport_locator"] == "usb:001,002"


def test_focuser_discovery_uses_vendor_sdk_even_when_indi_catalog_exists(
    monkeypatch,
):
    monkeypatch.setattr(device_inventory, "_discover_cameras", lambda: [])
    monkeypatch.setattr(
        device_inventory,
        "_discover_mounts",
        lambda reserved_mounts=None, indi_catalog=None: [],
    )

    from plugins import focuser as focuser_registry

    calls = []

    def fake_inventory_focusers(*, log_fn, exclude_device_ids=None):
        calls.append(set(exclude_device_ids or ()))
        return [{
            "category": "focuser",
            "backend": "zwo_eaf",
            "manufacturer": "ZWO",
            "model": "EAF",
            "device_id": "zwo_eaf:3",
            "present": True,
        }]

    monkeypatch.setattr(
        focuser_registry,
        "inventory_focusers",
        fake_inventory_focusers,
    )
    monkeypatch.setattr(
        device_inventory,
        "_discover_indi_catalog",
        lambda: [{
            "backend": "indi",
            "device_name": "EQMod Mount",
            "device_id": "indi:127.0.0.1:7624:EQMod Mount",
            "categories": ["mount"],
            "present": True,
        }],
    )

    inventory = device_inventory.refresh_inventory()

    assert calls == [set()]
    assert len(inventory["focuser"]) == 1
    assert inventory["focuser"][0]["backend"] == "zwo_eaf"
    assert inventory["focuser"][0]["device_id"] == "zwo_eaf:3"



def test_eqmod_indi_and_direct_onstep_can_coexist(monkeypatch):
    from plugins import mount as mount_registry

    direct_onstep = {
        "category": "mount",
        "backend": "onstep",
        "manufacturer": "OnStep",
        "model": "On-Step",
        "fallback_physical_path": "/dev/serial/by-id/usb-ch340",
    }
    monkeypatch.setattr(
        mount_registry,
        "inventory_mounts",
        lambda **kwargs: [direct_onstep],
    )
    catalog = [
        {
            "backend": "indi",
            "device_name": "EQMod Mount",
            "device_id": "indi:127.0.0.1:7624:EQMod Mount",
            "model": "EQMod Mount",
            "driver_exec": "indi_eqmod_telescope",
            "categories": ["guider", "mount"],
            "present": True,
            "connected": True,
            "fallback_physical_path": "/dev/serial/by-id/usb-ftdi",
        },
        {
            # A stale/legacy INDI OnStep advertisement must never become the
            # pilotable OnStep backend again.
            "backend": "indi",
            "device_name": "LX200 OnStep",
            "device_id": "indi:127.0.0.1:7624:LX200 OnStep",
            "model": "LX200 OnStep",
            "driver_exec": "indi_lx200_OnStep",
            "categories": ["mount"],
            "present": True,
            "connected": True,
            "fallback_physical_path": "/dev/serial/by-id/usb-ch340",
        },
    ]

    mounts = device_inventory._discover_mounts(indi_catalog=catalog)

    assert [entry["backend"] for entry in mounts] == ["indi", "onstep"]
    assert mounts[0]["device_name"] == "EQMod Mount"
    assert mounts[1]["fallback_physical_path"] == (
        "/dev/serial/by-id/usb-ch340"
    )


def test_absent_legacy_indi_onstep_falls_back_to_direct_serial(monkeypatch):
    from plugins import mount as mount_registry

    calls = []
    direct_onstep = {
        "category": "mount",
        "backend": "onstep",
        "manufacturer": "OnStep",
        "model": "On-Step",
        "fallback_physical_path": "/dev/serial/by-id/usb-ch340",
    }

    def inventory_mounts(**kwargs):
        calls.append(kwargs)
        return [direct_onstep]

    monkeypatch.setattr(
        mount_registry,
        "inventory_mounts",
        inventory_mounts,
    )
    catalog = [{
        "backend": "indi",
        "device_name": "LX200 OnStep",
        "device_id": "indi:127.0.0.1:7624:LX200 OnStep",
        "driver_exec": "indi_lx200_OnStep",
        "categories": ["mount"],
        "present": False,
        "connected": False,
        "fallback_physical_path": None,
    }]

    assert device_inventory._discover_mounts(
        indi_catalog=catalog,
    ) == [direct_onstep]
    assert calls[0]["candidates"] == ["onstep"]



def test_single_zwo_binding_survives_sdk_id_reenumeration(monkeypatch):
    from plugins import focuser as focuser_registry

    monkeypatch.setattr(
        focuser_registry,
        "inventory_focusers",
        lambda **_kwargs: [{
            "category": "focuser",
            "backend": "zwo_eaf",
            "manufacturer": "ZWO",
            "model": "EAF",
            "device_id": "zwo_eaf:7",
            "sdk_id": 7,
            "present": True,
        }],
    )

    reserved = {
        "category": "focuser",
        "backend": "zwo_eaf",
        "manufacturer": "ZWO",
        "model": "EAF",
        "device_id": "zwo_eaf:0",
    }

    discovered = device_inventory._discover_focusers(
        reserved_focusers=[reserved],
        indi_catalog=[],
    )

    assert len(discovered) == 1
    assert discovered[0]["device_id"] == "zwo_eaf:0"
    assert discovered[0]["sdk_id"] == 7
    assert discovered[0]["present"] is True


def test_multiple_zwo_focusers_never_guess_reenumerated_binding(monkeypatch):
    from plugins import focuser as focuser_registry

    monkeypatch.setattr(
        focuser_registry,
        "inventory_focusers",
        lambda **_kwargs: [
            {
                "category": "focuser",
                "backend": "zwo_eaf",
                "device_id": "zwo_eaf:7",
                "sdk_id": 7,
            },
            {
                "category": "focuser",
                "backend": "zwo_eaf",
                "device_id": "zwo_eaf:9",
                "sdk_id": 9,
            },
        ],
    )

    reserved = {
        "category": "focuser",
        "backend": "zwo_eaf",
        "device_id": "zwo_eaf:0",
    }

    discovered = device_inventory._discover_focusers(
        reserved_focusers=[reserved],
        indi_catalog=[],
    )

    assert [entry["device_id"] for entry in discovered] == [
        "zwo_eaf:7",
        "zwo_eaf:9",
    ]


def test_bound_focuser_is_not_synthesized_present_after_usb_unplug(monkeypatch):
    """A persisted EAF binding must disappear when vendor inventory is empty."""
    monkeypatch.setattr(device_inventory, "_discover_cameras", lambda: [])
    monkeypatch.setattr(
        device_inventory,
        "_discover_mounts",
        lambda reserved_mounts=None, indi_catalog=None: [],
    )
    monkeypatch.setattr(device_inventory, "_discover_indi_catalog", lambda: [])

    from plugins import focuser as focuser_registry
    calls = []

    def fake_inventory_focusers(*, log_fn, exclude_device_ids=None):
        calls.append(exclude_device_ids)
        return []

    monkeypatch.setattr(
        focuser_registry,
        "inventory_focusers",
        fake_inventory_focusers,
    )

    binding = {
        "category": "focuser",
        "backend": "zwo_eaf",
        "manufacturer": "ZWO",
        "model": "EAF",
        "device_id": "zwo_eaf:0",
    }

    inventory = device_inventory.refresh_inventory(
        reserved_focusers=[binding],
    )

    assert calls == [None]
    assert inventory["focuser"] == []


def test_bound_focuser_keeps_binding_metadata_when_vendor_inventory_sees_it(monkeypatch):
    monkeypatch.setattr(device_inventory, "_discover_cameras", lambda: [])
    monkeypatch.setattr(
        device_inventory,
        "_discover_mounts",
        lambda reserved_mounts=None, indi_catalog=None: [],
    )
    monkeypatch.setattr(device_inventory, "_discover_indi_catalog", lambda: [])

    from plugins import focuser as focuser_registry

    monkeypatch.setattr(
        focuser_registry,
        "inventory_focusers",
        lambda **_kwargs: [{
            "category": "focuser",
            "backend": "zwo_eaf",
            "manufacturer": "ZWO",
            "model": "EAF",
            "device_id": "zwo_eaf:0",
            "present": True,
        }],
    )

    binding = {
        "category": "focuser",
        "backend": "zwo_eaf",
        "manufacturer": "ZWO",
        "model": "EAF",
        "device_id": "zwo_eaf:0",
        "alias": "Solar focuser",
    }

    inventory = device_inventory.refresh_inventory(
        reserved_focusers=[binding],
    )

    assert len(inventory["focuser"]) == 1
    focuser = inventory["focuser"][0]
    assert focuser["device_id"] == "zwo_eaf:0"
    assert focuser["present"] is True



def test_refresh_can_reuse_recent_indi_catalog(monkeypatch):
    catalog = [{
        "backend": "indi",
        "device_name": "EQMod Mount",
        "device_id": "indi:127.0.0.1:7624:EQMod Mount",
        "model": "EQMod Mount",
        "driver_exec": "indi_eqmod_telescope",
        "categories": ["mount"],
        "present": True,
        "connected": True,
    }]
    with device_inventory._cache_lock:
        device_inventory._cache["astro"] = list(catalog)
    monkeypatch.setattr(
        device_inventory,
        "_indi_catalog_refreshed_at",
        device_inventory.time.monotonic(),
    )
    monkeypatch.setattr(
        device_inventory,
        "_discover_indi_catalog",
        lambda: (_ for _ in ()).throw(
            AssertionError("fresh INDI catalogue must be reused")
        ),
    )
    monkeypatch.setattr(device_inventory, "_discover_cameras", lambda: [])
    monkeypatch.setattr(device_inventory, "_discover_mounts", lambda **_kwargs: [])
    monkeypatch.setattr(device_inventory, "_discover_focusers", lambda **_kwargs: [])

    refreshed = device_inventory.refresh_inventory(reuse_recent_indi_s=30.0)

    assert refreshed["astro"][0]["device_name"] == "EQMod Mount"


def test_manual_refresh_never_reuses_recent_indi_catalog(monkeypatch):
    calls = []
    monkeypatch.setattr(
        device_inventory,
        "_discover_indi_catalog",
        lambda: calls.append("indi") or [],
    )
    monkeypatch.setattr(device_inventory, "_discover_cameras", lambda: [])
    monkeypatch.setattr(device_inventory, "_discover_mounts", lambda **_kwargs: [])
    monkeypatch.setattr(device_inventory, "_discover_focusers", lambda **_kwargs: [])

    device_inventory.refresh_inventory()

    assert calls == ["indi"]
