"""Operator save dialogs and compact phase layout regression guards."""
from tests.frontend_source import HTML_PATH, JS_PATH, CSS_PATH

HTML = HTML_PATH.read_text(encoding="utf-8")
JS = JS_PATH.read_text(encoding="utf-8")
CSS = CSS_PATH.read_text(encoding="utf-8")


def test_all_three_configuration_saves_allow_named_files():
    for function, endpoint in (
        ("saveEclipseConfig", "/api/configs/save"),
        ("saveCameraConfig", "/api/configs/save_photo"),
        ("saveExposureOptConfig", "/api/configs/save_exposure_opt"),
    ):
        block = JS.split(f"async function {function}()", 1)[1].split("\nasync function ", 1)[0]
        assert "await requestConfigFilename(" in block
        assert endpoint in block
        assert "await confirmTriggerCommand('Overwrite file'" in block
        assert "prompt(" not in block
        assert "if (!await confirmTriggerCommand" in block


def test_filename_dialog_supports_cancel_and_enter():
    dialog = HTML.split('<dialog id="config-save-dialog"', 1)[1].split("</dialog>", 1)[0]
    assert 'method="dialog"' in dialog
    assert 'id="config-save-filename"' in dialog
    assert 'required' in dialog
    assert 'type="button"' in dialog
    assert 'value="save"' in dialog
    assert "dialog.returnValue === 'save' ? input.value.trim() : null" in JS
    assert "dialog.showModal()" in JS


def test_photo_phases_are_full_width_with_aligned_exposure_fields():
    assert HTML.count('class="card photo-phase-card"') == 3
    assert HTML.count('class="photo-exposure-grid"') == 3
    assert HTML.count('class="photo-timing-grid"') == 2
    assert ".photo-phase-grid { display: grid; grid-template-columns: minmax(0, 1fr)" in CSS
    assert ".photo-exposure-grid { grid-template-columns: repeat(4, minmax(0, 1fr))" in CSS


def test_usb_list_and_single_characterization_action():
    assert 'id="usb-device-list"' in HTML
    assert "/api/rigs/devices/usb-inventory" in JS
    assert "setInterval(loadUsbDeviceInventory" not in JS
    assert "WIFI Device Registration - SONY ONLY" in HTML
    assert 'id="camera-reference-action"' not in HTML
    assert HTML.index('id="camera-characterization-select"') < HTML.index('id="camera-characterization-start"')
    assert HTML.index('Advanced settings') < HTML.index('id="camera-recharacterization-start"')
    assert 'id="camera-characterization-cancel"' not in HTML
    assert 'id="camera-reference-recharacterize"' not in HTML
    assert "main.textContent = running ? 'Cancel'" in JS


def test_usb_cards_show_recognized_device_labels_instead_of_raw_ids():
    block = JS.split("async function loadUsbDeviceInventory()", 1)[1].split(
        "async function loadSonyRegistered", 1
    )[0]
    assert "textContent = device.label" in block
    assert "textContent = device.detail" in block
    assert "device.vendor_id" not in block
    assert "device.product_id" not in block
