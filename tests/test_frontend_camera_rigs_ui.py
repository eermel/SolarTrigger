from tests.frontend_source import frontend_source
import re
from pathlib import Path


INDEX_HTML = frontend_source()


def test_photo_setup_contains_no_rig_columns():
    start = INDEX_HTML.index('<div class="page" id="page-2">')
    end = INDEX_HTML.index('<!-- /page-2 CFG PHOTO -->', start)
    page = INDEX_HTML[start:end]

    assert "camcfg-rig-column-" not in page
    assert "camera-rigs-section" not in page


def test_exposure_opt_contains_exactly_four_rig_columns():
    start = INDEX_HTML.index('<div class="page" id="page-exposure-opt">')
    end = INDEX_HTML.index('<!-- /Exposure Optimization -->', start)
    page = INDEX_HTML[start:end]

    columns = re.findall(
        r'id="camcfg-rig-column-([1-4])"',
        page,
    )
    assert columns == ["1", "2", "3", "4"]


def test_update_rigs_toggles_exposure_opt_column_visibility():
    update_rigs = re.search(
        r"function updateRigs\(rigs\)\s*\{(?P<body>.*?)\n\}",
        INDEX_HTML,
        re.DOTALL,
    )
    assert update_rigs

    body = update_rigs.group("body")

    assert re.search(
        r"document\.getElementById\("
        r"`camcfg-rig-column-\$\{defaultRig\.rig_id\}`\)",
        body,
    )
    assert (
        "const triggerEnabled = "
        "defaultRig.rig_id === 1 || rig.enabled === true"
        in body
    )
    assert (
        "cameraColumn.classList.toggle('enabled', triggerEnabled)"
        in body
    )
    assert "cameraColumn.hidden = !triggerEnabled" in body


def test_camera_tab_has_only_memory_card_row_for_all_four_rigs():
    assert INDEX_HTML.count('>Memory card:</span>') == 4
    assert INDEX_HTML.count('<span class="cam-rig-meta-value cam-rig-storage-media">') == 4
    for field in ('capacity', 'free', 'images'):
        assert f'cam-rig-storage-{field}' not in INDEX_HTML


def test_camera_info_and_photo_test_render_memory_card():
    assert "function renderRigCameraStorage(column, storageInfo)" in INDEX_HTML
    assert "renderRigCameraStorage(column, data.storage_info);" in INDEX_HTML
    assert "renderRigCameraStorage(column, stale ? null : observation?.storage_info);" in INDEX_HTML
    assert "storageInfo.media_count > 0" in INDEX_HTML

def test_memory_card_render_distinguishes_absence_from_unknown():
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        return
    js = (Path(__file__).resolve().parents[1] / "flask_app/static/js/solartrigger.js").read_text()
    function = "function renderRigCameraStorage" + js.split("function renderRigCameraStorage", 1)[1].split("async function readRigCameraInfo", 1)[0]
    subprocess.run([node, "-e", function + r"""
const assert = require('node:assert/strict');
const element = {style:{}};
const column = {querySelector:()=>element};
for(const [info, expected] of [
  [{card_status:'present'}, 'Present'],
  [{card_status:'absent'}, 'No card'],
  [{card_status:'error'}, 'Card error'],
  [{card_status:'unknown'}, 'Unknown'],
  [{supported:true,media_count:1}, 'Present'],
  [{supported:true,media_count:0}, 'No card'],
  [{supported:false,media_count:0}, 'Unknown'],
  [null, 'Unknown']
]) {
  renderRigCameraStorage(column, info);
  assert.equal(element.textContent, expected);
}
"""], check=True, capture_output=True, text=True, timeout=10)


def test_gps_time_sync_is_present_for_every_rig_and_distinguishes_readback():
    import shutil
    import subprocess
    assert INDEX_HTML.count('>Last GPS time sync:</span>') == 4
    node = shutil.which("node")
    if not node:
        return
    js = (Path(__file__).resolve().parents[1] / "flask_app/static/js/solartrigger.js").read_text()
    function = "function renderRigCameraTimeSync" + js.split("function renderRigCameraTimeSync", 1)[1].split("async function readRigCameraInfo", 1)[0]
    subprocess.run([node, "-e", function + r"""
const assert = require('node:assert/strict');
const element = {};
const column = {querySelector:()=>element};
for(const [sync, expected] of [
  [null, 'Not verified this session'],
  [{status:'verified',at_utc:'2026-12-21T19:00:00Z',timezone_verified:true}, 'Verified · 2026-12-21 19:00:00 UTC'],
  [{status:'verified',at_utc:'2026-12-21T21:32:45Z',at_local:'2026-12-21T22:32:45.123456+01:00',timezone_verified:true}, 'Verified · 2026-12-21 22:32:45 UTC+01:00'],
  [{status:'verified',at_utc:'2026-07-01T22:15:00Z',at_local:'2026-07-02T00:15:00+02:00',timezone_verified:true}, 'Verified · 2026-07-02 00:15:00 UTC+02:00'],
  [{status:'verified',timezone_verified:false}, 'Verified · timezone not verified'],
  [{status:'acknowledged'}, 'Write acknowledged — not verified'],
  [{status:'unverified'}, 'Not verified'],
  [{status:'source_unverified'}, 'GPS reference not verified']
]) {
  renderRigCameraTimeSync(column, sync);
  assert.equal(element.textContent, expected);
}
"""], check=True, capture_output=True, text=True, timeout=10)


def test_sony_camera_has_no_separate_production_status():
    assert 'sony-camera-production' not in INDEX_HTML
    assert "if (entry.operational) option.textContent += ' · Operational'" in INDEX_HTML
