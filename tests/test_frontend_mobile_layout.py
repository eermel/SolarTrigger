"""Regression coverage for the operator portal on narrow touch displays.

The browser test needs Playwright and a browser binary; it does not start
Flask, the autonomous runtime, or a hardware operation.
"""
from html.parser import HTMLParser
import re
import unittest

from tests.frontend_source import CSS_PATH, HTML_PATH, JS_PATH


HTML = HTML_PATH.read_text(encoding="utf-8")
CSS = CSS_PATH.read_text(encoding="utf-8")
JS = JS_PATH.read_text(encoding="utf-8")
PAGES = ("add-camera-panel", "devices-panel", "page-0", "page-1", "page-2",
         "page-exposure-opt", "page-3", "controls-panel", "page-4")
WIDTHS = (320, 375, 390, 430, 768, 1024, 1920)


class PortalElements(HTMLParser):
    def __init__(self):
        super().__init__()
        self.by_id = {}
        self.handlers = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if "id" in values:
            assert values["id"] not in self.by_id
            self.by_id[values["id"]] = (tag, values)
        if "onclick" in values:
            self.handlers.append(values["onclick"])


def test_clock_keeps_unique_runtime_value_ids_and_sync_action():
    elements = PortalElements()
    elements.feed(HTML)
    for value_id in ("sys-date-utc", "sys-time-utc", "sys-timezone", "sys-time-local",
                     "clock-gps-sync", "gps-lat", "gps-lon", "gps-alt"):
        assert value_id in elements.by_id
        assert f"getElementById('{value_id}')" in JS
    assert elements.by_id["btn-gps-sync-time-location"][1]["onclick"] == "syncGpsTimeLocation()"
    assert 'class="system-clock-times"' in HTML
    assert ".system-clock-times { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));" in CSS


def test_three_configuration_rows_share_responsive_file_actions():
    elements = PortalElements()
    elements.feed(HTML)
    for identifier, change, save, clean in (
        ("eclipse-circumstances-select", "loadSavedCircumstances", "saveEclipseConfig", "cleanCircumstances"),
        ("camera-config-select", "loadCameraConfig", "saveCameraConfig", "cleanCameraConfigs"),
        ("exposure-opt-config-select", "loadExposureOptConfig", "saveExposureOptConfig", "cleanExposureOptConfigs"),
    ):
        tag, attrs = elements.by_id[identifier]
        assert tag == "select"
        assert attrs["onchange"] == f"{change}(this.value)"
        assert "config-file-select" in attrs["class"].split()
        assert elements.handlers.count(f"{save}()") == 1
        assert elements.handlers.count(f"{clean}()") == 1
        assert f'onclick="{clean}()">🧹 CLEAN</button>' in HTML
    assert HTML.count('class="config-file-actions"') == 3
    assert ".config-file-actions > select { grid-column: 1 / -1; }" in CSS
    assert ".config-file-actions { grid-template-columns: repeat(2, minmax(0, 1fr));" in CSS


def test_update_and_controls_keep_actions_with_safe_narrow_layout():
    elements = PortalElements()
    elements.feed(HTML)
    for identifier, callback in (
        ("solartrigger-validate-install-release", "validateInstallSolarTriggerRelease()"),
        ("solartrigger-rollback-release", "rollbackSolarTriggerRelease()"),
        ("system-check-update", "checkAndUpdateSystem()"),
        ("erase-persistent-data-reboot", "erasePersistentDataAndReboot()"),
    ):
        assert elements.by_id[identifier][1]["onclick"] == callback
    assert elements.by_id["solartrigger-update-file"][1]["type"] == "file"
    assert elements.by_id["solartrigger-update-file"][1]["accept"] == ".zip"
    assert ".system-update-primary, .system-release-actions { grid-template-columns: minmax(0, 1fr); }" in CSS
    assert '.focuser-target-actions > input { grid-column: 1 / -1; }' in CSS
    assert "min-height: 44px" in CSS


# Populate normally asynchronous discovery/telemetry values without calling
# any application endpoint. Deliberately use long names and decimal values.
FIXTURE = r"""
() => {
  const put = (id, value) => document.getElementById(id).textContent = value;
  put('sys-date-utc', '2026-12-23');
  put('sys-time-utc', '03:17:27');
  put('sys-timezone', 'UTC+5:30');
  put('sys-time-local', '08:47:27');
  put('clock-gps-sync', '⏱ GPS time synchronized at 08:47:08.093');
  put('gps-lat', '48.12345'); put('gps-lon', '-123.12345'); put('gps-alt', '4350 m');
  put('gps-status-text', 'Synchronized ✓ — 08:47:08.093');
  put('solartrigger-update-status', 'Installed version: solartrigger-long-build-0123456789abcdef0123456789abcdef');
  for (const select of document.querySelectorAll('.config-file-select')) {
    if (select.id === 'trigger-mode-select') continue;
    select.append(new Option('20270802_configuration_with_a_very_long_filename_for_testing.json', 'test'));
    select.value = 'test';
  }
  for (const details of document.querySelectorAll('details')) details.open = true;
  for (const id of ['camera-validation-question', 'camera-characterization-question',
                    'camera-validation-delete-files', 'camera-reference-action', 'sony-registration-form',
                    'sony-registered-heading', 'focuser-section']) document.getElementById(id).hidden = false;
  put('camera-validation-prompt', 'Validate the number of captured RAW files before continuing.');
  put('camera-characterization-prompt', 'Have all expected photos been taken?');
  document.getElementById('sony-registered-list').innerHTML =
    '<div class="sony-registered-card"><svg class="sony-registered-icon"></svg><div class="sony-registered-details"><strong class="sony-registered-name">Sony ILCE-7M5 very long test alias</strong><span class="sony-registered-mac">00:11:22:33:44:55</span></div><button class="sony-delete-button">Delete</button></div>';
  document.getElementById('sony-discovery-results').innerHTML =
    '<button class="btn btn-full sony-secondary">Sony ILCE-7M5 · 00:11:22:33:44:55 · 192.168.102.123 · Registered</button>';
  document.querySelectorAll('.rig-column').forEach(column => {
    column.classList.add('enabled');
    column.querySelector('.rig-body').innerHTML =
      '<div class="rig-device"><div class="card-title">Camera</div><div class="field"><select><option>Very long camera model and transport / ID</option></select></div><div class="rig-lens-details">Very long camera lens name 100–400mm f/4.5-5.6 GM OSS</div></div>';
  });
  document.getElementById('contacts-card').style.display = 'block';
  document.getElementById('contacts-list').innerHTML =
    '<div class="contact-row" style="flex-direction:column;align-items:stretch;gap:4px"><div class="eclipse-contact-heading"><span>C1</span><span class="contact-countdown">+3177:42:41</span></div><div class="eclipse-contact-times"><span><span>UTC</span><span>17:35:00.152</span></span><span class="eclipse-contact-zone">Timezone UTC+5:30</span><span><span>Local</span><span>23:05:00.152</span></span></div></div>';
  put('eclipse-observation-summary', '2027-08-02 · Calculated for 41.47419°, −1.15651° · 100 m');
  for (const selector of document.querySelectorAll('.controls-rig-selector button')) {
    selector.hidden = false;
    if (!selector.closest('#trigger-log-selector')) selector.textContent = 'RIG 1 — Very long camera RIG name';
  }
  document.querySelectorAll('.cam-rig-column').forEach((column, i) => { column.hidden = i !== 0; });
  document.querySelectorAll('.sony-apply-settings').forEach(b=>b.hidden=false);
  document.querySelectorAll('.sony-camera-settings-list').forEach(body => {
    body.innerHTML='<tr><td>AF with shutter</td><td>Not reported</td><td>Memory card + SDRAM</td><td>Manual / SET not proven</td></tr>';
  });
  const rig = '<div class="trigger-rig-status"><strong class="rig-name">RIG 1 — Long camera alias</strong><span class="rig-camera-label">Sony ILCE-7M5 · Wi-Fi · 00:11:22:33:44:55</span><span class="rig-state-label">WAITING</span><span class="rig-count-label">Reported photos: 0</span><button class="btn btn-success">▶ START</button><button class="btn rig-override">⚠ OVERRIDE TOTALITY</button><button class="btn btn-danger">■ STOP</button></div>';
  document.getElementById('trigger-rig-overview').innerHTML = rig.repeat(4);
  document.getElementById('trigger-rig-overview').style.setProperty('--rig-columns', '4');
  put('camera-add-log', 'A'.repeat(256));
}
"""


def test_all_nine_tabs_fit_supported_viewports():
    try:
        from playwright.sync_api import sync_playwright, Error
    except ImportError:
        raise unittest.SkipTest("Playwright not installed")
    with sync_playwright() as pw:
        try:
            browser = pw.chromium.launch(headless=True, args=["--no-sandbox"])
        except Error as exc:
            raise unittest.SkipTest(f"Chromium unavailable: {exc}")
        try:
            page = browser.new_page()
            page.route("**/*", lambda route: route.abort())
            markup = re.sub(r"<script\b[^>]*>.*?</script>", "", HTML, flags=re.S | re.I)
            markup = re.sub(r'<link rel="stylesheet"[^>]*>', lambda _: '<style>' + CSS + '</style>', markup)
            page.set_content(markup)
            page.evaluate(FIXTURE)
            for width in WIDTHS:
                page.set_viewport_size({"width": width, "height": 1000})
                for panel in PAGES:
                    metrics = page.evaluate("""panel => {
                      document.querySelectorAll('.page').forEach(p=>p.classList.toggle('active', p.id===panel));
                      const p = document.getElementById(panel);
                      const bounds = p.getBoundingClientRect();
                      const visible = e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden';
                      const overflow = [...p.querySelectorAll('.card, .btn, input, select, .rig-device, .mount-joystick, .system-section')]
                        .filter(visible).filter(e=>{
                          const r=e.getBoundingClientRect();
                          return r.left<bounds.left-1 || r.right>bounds.right+1;
                        }).map(e=>e.id || e.className);
                      const clipped = [...p.querySelectorAll('button.btn, button.sony-delete-button')].filter(visible).filter(e=>{
                        const b=e.getBoundingClientRect();
                        const range=document.createRange(); range.selectNodeContents(e);
                        return [...range.getClientRects()].some(r=>r.left<b.left-1 || r.right>b.right+1 || r.top<b.top-1 || r.bottom>b.bottom+1);
                      }).map(e=>e.id || e.textContent.trim());
                      const small = [...p.querySelectorAll('button.btn, button.sony-delete-button')].filter(visible)
                        .filter(e=>e.getBoundingClientRect().height<43.5).map(e=>e.id || e.textContent.trim());
                      return {overflow, clipped, small, scrolls:p.scrollWidth>p.clientWidth+1};
                    }""", panel)
                    assert not metrics["overflow"] and not metrics["scrolls"], (width, panel, metrics)
                    if width <= 600:
                        assert not metrics["clipped"] and not metrics["small"], (width, panel, metrics)
                # Compare actual geometry: mobile file selector above equal buttons.
                for panel in ("page-1", "page-2", "page-exposure-opt"):
                    result = page.evaluate("""panel=>{
                      document.querySelectorAll('.page').forEach(p=>p.classList.toggle('active',p.id===panel));
                      const row=document.querySelector('#'+panel+' .config-file-actions');
                      const [s,a,b]=[...row.children].map(e=>e.getBoundingClientRect());
                      return {stacked:s.bottom<=a.top, equal:Math.abs(a.width-b.width)<1, aligned:Math.abs(a.top-b.top)<1};
                    }""", panel)
                    assert result["aligned"] and result["stacked"] == (width <= 600), (width, panel, result)
                    if width <= 600:
                        assert result["equal"], (width, panel, result)
        finally:
            browser.close()
