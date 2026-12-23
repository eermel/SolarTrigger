"""Presentation-only regression tests for the Trigger console."""
import json
import shutil
import subprocess
import unittest

from tests.frontend_source import HTML_PATH, CSS_PATH, JS_PATH


HTML = HTML_PATH.read_text(encoding="utf-8")
CSS = CSS_PATH.read_text(encoding="utf-8")
JS = JS_PATH.read_text(encoding="utf-8")
TIMELINE = JS[JS.index("function operatorClockText("):JS.index("function requestConfigFilename(")]
OVERVIEW = JS[JS.index("function renderTriggerRigOverview("):JS.index("function updateSelectedTriggerPhase(")]
RIG_SELECT = JS[JS.index("function renderTriggerRigSelection("):JS.index("function selectTriggerRig(")]


def test_clean_buttons_keep_original_labels_and_handlers():
    for handler in ("cleanCircumstances", "cleanCameraConfigs",
                    "cleanExposureOptConfigs", "cleanOperatorTriggerFiles"):
        assert HTML.count(f'onclick="{handler}()">🧹 CLEAN</button>') == 1


def test_general_is_first_and_log_tabs_keep_short_labels():
    assert HTML.index('id="trigger-rig-global"') < HTML.index('id="trigger-rig-1"')
    assert "button.textContent = defaultName;" in RIG_SELECT
    assert "button.setAttribute('aria-label', button.title);" in RIG_SELECT


def test_grid_and_timeline_have_phone_fallback_without_minimum_width():
    layout = CSS.split(".eclipse-timeline {", 1)[1].split("}", 1)[0]
    assert "width: 100%" in layout
    assert "min-width" not in layout
    scroll = CSS.split(".trigger-timeline-scroll {", 1)[1].split("}", 1)[0]
    assert "padding: 20px 0 5px" in scroll
    assert "repeat(var(--rig-columns, 1), minmax(0, 1fr))" in CSS
    assert "overview.style.setProperty('--rig-columns', String(Math.max(1, rigIds.length)))" in OVERVIEW
    assert ".eclipse-timeline { display: none; }" in CSS
    assert ".eclipse-timeline-table { display: table; }" in CSS
    assert "#page-4 .trigger-rig-overview { grid-template-columns: minmax(0, 1fr); }" in CSS


# A clustered total eclipse deliberately exercises both label rows. All dates
# are absolute UTC; local time crosses midnight, rather than using browser time.
EVENTS = [
    dict(name=name, utc=f"2027-08-02T{time}Z")
    for name, time in [
        ("TSTART", "20:00:00"), ("C1", "21:00:00"), ("DR BEFORE", "21:59:40"),
        ("C2", "22:00:00"), ("MID", "22:00:45"), ("C3", "22:01:30"),
        ("DR AFTER", "22:01:50"), ("C4", "23:00:00"), ("TEND", "23:59:00"),
    ]
]
# These are the backend's actual capture windows. In particular C2 and C3
# are inside Diamond Ring windows, not the boundaries of Totality PHOTO.
WINDOWS = [
    dict(phase=phase, start=f"2027-08-02T{start}Z", end=f"2027-08-02T{end}Z")
    for phase, start, end in [
        ("partial", "20:00:00", "21:59:40"),
        ("diamond_ring", "21:59:40", "22:00:05"),
        ("totality", "22:00:05", "22:01:25"),
        ("diamond_ring", "22:01:25", "22:01:50"),
        ("partial", "22:01:50", "23:59:00"),
    ]
]
SETUP = """
let _clockAnchorUtcMs = Date.parse('2027-08-02T21:59:50Z'), _clockAnchorPerfMs = 0;
const _nowAdjustedUtcMs = () => _clockAnchorUtcMs;
const fmt = n => String(n).padStart(2, '0');
let operatorStatus = { gps: { timezone_name: 'Europe/Paris' }, prepared: {
  id: 'scenario', valid: true, timeline: {
    type: 'total', position_type: 'total', totality_s: 90, windows: WINDOWS,
    events: EVENTS
  }
}};
""".replace("events: EVENTS", "events: " + json.dumps(EVENTS)).replace(
    "windows: WINDOWS", "windows: " + json.dumps(WINDOWS)
)


def test_timeline_preserves_temporal_positions_and_mobile_countdowns():
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("Node required for timeline logic test")
    # Minimal DOM for verifying the actual production renderer without a browser.
    dom = """
class Element {
  constructor() {
    this.children = []; this.dataset = {}; this.style = {}; this.className = '';
    this.classList = {toggle: (name, value) => {
      const current = new Set(this.className.split(' ').filter(Boolean));
      if (value) current.add(name); else current.delete(name);
      this.className = [...current].join(' ');
    }};
  }
  appendChild(child) { this.children.push(child); return child; }
  replaceChildren(...children) { this.children = children; }
  setAttribute(name, val) { this[name] = String(val); }
  createTHead() { return this.appendChild(new Element()); }
  createTBody() { return this.appendChild(new Element()); }
  insertRow() { return this.appendChild(new Element()); }
  insertCell() { return this.appendChild(new Element()); }
  querySelectorAll(selector) {
    return this.children.flatMap(child => [
      ...(child.className.split(' ').includes(selector.slice(1)) ? [child] : []),
      ...child.querySelectorAll(selector)
    ]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0]; }
  set innerHTML(value) { this.children = []; }
}
const elements = new Map();
const document = {
  getElementById(id) { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); },
  createElement() { return new Element(); },
  createElementNS() { return new Element(); }
};
"""
    assertions = """
const assert = require('node:assert/strict');
const root = document.getElementById('trigger-contacts');
renderOperatorTimeline();
const labels = root.querySelectorAll('.eclipse-event-label');
const markers = root.querySelectorAll('.eclipse-milestone');
const rows = root.querySelectorAll('.eclipse-table-event');
assert.equal(labels.length, 9);
assert.equal(markers.length, 9);
assert.equal(rows.length, 9);
const events = operatorStatus.prepared.timeline.events;
const first = Date.parse(events[0].utc), last = Date.parse(events.at(-1).utc);
markers.forEach((point,i) => {
  assert.equal(parseFloat(point.style.left), 100 * (Date.parse(events[i].utc)-first)/(last-first));
});
for (const parity of [0,1]) {
  const positions = labels.filter((_,i)=>i%2===parity).map(el=>parseFloat(el.style.left));
  assert(positions.every(x=>x>=0 && x<=100));
  for (let i=1;i<positions.length;i++) assert(positions[i]-positions[i-1]>=21.99);
}
assert.equal(rows[2].querySelector('.event-name').textContent, 'DIAMOND RING');
assert.equal(rows[3].querySelector('.event-utc').textContent, '22:00:00');
assert.equal(rows[3].querySelector('.event-local').textContent, '00:00:00');
assert.equal(rows[2].querySelector('.event-countdown').textContent, '−00:00:10');
assert.equal(rows[3].querySelector('.event-countdown').textContent, '+00:00:10');
assert(rows[3].className.includes('next'));
assert(labels[3].className.includes('next'));
_clockAnchorUtcMs += 20000;
renderOperatorTimeline();
assert.equal(root.querySelectorAll('.eclipse-event-label')[0],labels[0]);
assert.equal(root.querySelectorAll('.eclipse-table-event')[0],rows[0]);
assert.equal(rows[3].querySelector('.event-countdown').textContent, '−00:00:10');
assert(rows[4].className.includes('next'));
// Check the summary against actual capture windows, including exact
// half-open boundaries and contacts that do NOT change capture phase.
const assertPhase = (time, actual, upcoming, remaining) => {
  _clockAnchorUtcMs = time === null ? NaN : Date.parse('2027-08-02T' + time + 'Z');
  renderOperatorTimeline();
  assert.equal(document.getElementById('trigger-timeline-phase').textContent, actual);
  assert.equal(document.getElementById('trigger-timeline-next-label').textContent, upcoming);
  assert.equal(document.getElementById('trigger-timeline-next').textContent, remaining);
  assert.equal(document.getElementById('trigger-timeline-countdown').hidden, remaining === '—');
};
assertPhase(null, '—', '—', '—');
assertPhase('19:59:00', 'WAITING', 'Before Partiality', '00:01:00');
assertPhase('20:00:00', 'Before Partiality', 'PARTIAL', '01:00:00');
assertPhase('20:59:59', 'Before Partiality', 'PARTIAL', '00:00:01');
assertPhase('21:00:00', 'PARTIAL', 'DIAMOND RING', '00:59:40');
assertPhase('21:59:39', 'PARTIAL', 'DIAMOND RING', '00:00:01');
assertPhase('21:59:40', 'DIAMOND RING', 'TOTALITY', '00:00:25');
assertPhase('22:00:00', 'DIAMOND RING', 'TOTALITY', '00:00:05');
assertPhase('22:00:05', 'TOTALITY', 'DIAMOND RING', '00:01:20');
assertPhase('22:01:25', 'DIAMOND RING', 'PARTIAL', '00:00:25');
assertPhase('22:01:30', 'DIAMOND RING', 'PARTIAL', '00:00:20');
assertPhase('22:01:50', 'PARTIAL', 'After Partiality', '00:58:10');
assertPhase('22:59:59', 'PARTIAL', 'After Partiality', '00:00:01');
assertPhase('23:00:00', 'After Partiality', 'END', '00:59:00');
assertPhase('23:59:00', 'COMPLETE', '—', '—');
// A partial eclipse has only five events and no diamond rings.
operatorStatus.prepared.id = 'partial';
operatorStatus.prepared.timeline.events = events.filter(e=>['TSTART','C1','MID','C4','TEND'].includes(e.name));
operatorStatus.prepared.timeline.totality_s = null;
operatorStatus.prepared.timeline.windows = [{phase: 'partial', start: events[0].utc, end: events.at(-1).utc}];
assertPhase('20:00:00', 'Before Partiality', 'PARTIAL', '01:00:00');
assertPhase('22:00:00', 'PARTIAL', 'After Partiality', '01:00:00');
assertPhase('23:00:00', 'After Partiality', 'END', '00:59:00');
assertPhase('23:59:00', 'COMPLETE', '—', '—');
assert.equal(root.querySelectorAll('.eclipse-event-label').length,5);
assert.equal(root.querySelectorAll('.eclipse-table-event').length,5);
// Zero-margin partial eclipse: no artificial Before/After Partiality phase.
operatorStatus.prepared.id = 'partial-no-margin';
const noMargin = operatorStatus.prepared.timeline;
noMargin.events = noMargin.events.map(event => ({...event}));
noMargin.events[0].utc = noMargin.events[1].utc;
noMargin.events.at(-1).utc = noMargin.events.at(-2).utc;
noMargin.windows = [{phase: 'partial', start: noMargin.events[0].utc, end: noMargin.events.at(-1).utc}];
assertPhase('20:59:59', 'WAITING', 'PARTIAL', '00:00:01');
assertPhase('21:00:00', 'PARTIAL', 'END', '02:00:00');
assertPhase('23:00:00', 'COMPLETE', '—', '—');
operatorStatus.prepared = null;
renderOperatorTimeline();
assert.equal(root.querySelectorAll('.eclipse-event-label').length,0);
assert.equal(document.getElementById('trigger-timeline-phase').textContent, 'Not applied');
assert.equal(document.getElementById('trigger-timeline-countdown').hidden, true);
"""
    subprocess.run([node, "-e", dom + SETUP + TIMELINE + assertions],
                   check=True, capture_output=True, text=True, timeout=10)


def test_trigger_viewports_in_chromium():
    """Use actual CSS and renderer when the optional test browser is installed."""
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
            section = HTML.split('<div class="page" id="page-4">', 1)[1].split(
                '</div><!-- /page-4 TRIGGER -->', 1)[0]
            markup = '<style>' + CSS + '</style><div class="page active" id="page-4">' + section + '</div>'
            page = browser.new_page()
            page.set_content(markup)
            page.evaluate("() => { " + SETUP + TIMELINE + """
              renderOperatorTimeline();
              const rigDevicesState = {rigs: Array.from({length: 4}, (_, i) => ({
                rig_id: i + 1, name: 'RIG ' + (i + 1) + ' — very long camera alias',
                devices: {camera: {}}
              }))};
              const state = {triggerRigs: {}};
              const operatorPendingRigs = new Set(), operatorPendingStops = new Set();
              const PHASE_LABELS = {};
              const activeTriggerRigIds = () => [1,2,3,4];
              const rigDeviceDisplayLabel = () => 'Sony A7 V · Wi-Fi · 0C:80:2F:6E:FC:CF';
              const operatorCanStart = () => true;
              const updateOperatorControls = () => {};
              """ + OVERVIEW + """
              renderTriggerRigOverview();
              document.querySelectorAll('[data-trigger-rig-id]').forEach(b=>{b.hidden=false;b.disabled=false;});
            }""")
            for width in (320, 430, 601, 768, 820, 1024, 1366):
                page.set_viewport_size({"width": width, "height": 1000})
                measurements = page.evaluate("""() => {
                  const card = document.querySelector('.trigger-timeline-card');
                  const view = document.querySelector('#trigger-contacts');
                  const bounds = card.getBoundingClientRect();
                  const cards = [...document.querySelectorAll('.trigger-rig-status')];
                  const labels = [...document.querySelectorAll('.eclipse-event-label')].map(e=>e.getBoundingClientRect());
                  const table = document.querySelector('.eclipse-timeline-table');
                  const visible = getComputedStyle(table).display !== 'none';
                  const cellFits = !visible || [...table.querySelectorAll('td,th')].every(e=>e.scrollWidth<=e.clientWidth+1);
                  return {
                    cellFits,
                    scrolls: view.scrollWidth > view.clientWidth + 1,
                    phone: visible,
                    rows: new Set(cards.map(e=>e.offsetTop)).size,
                    inside: visible || labels.every(r=>r.left>=bounds.left && r.right<=bounds.right),
                    noOverlap: visible || labels.every((r,i)=>labels.every((q,j)=>
                      i===j || r.right<=q.left || q.right<=r.left || r.bottom<=q.top || q.bottom<=r.top)),
                    tabsFit: [...document.querySelectorAll('#trigger-log-selector button')].every(e=>e.scrollWidth<=e.clientWidth+1),
                    statusFits: [...document.querySelectorAll('.trigger-timeline-status, .timeline-phase-group')].every(e=>e.scrollWidth<=e.clientWidth+1),
                    statusCentered: getComputedStyle(document.querySelector('.trigger-timeline-status')).justifyContent === 'center' 
                  };
                }""")
                assert not measurements["scrolls"], (width, measurements)
                assert measurements["phone"] == (width <= 600), (width, measurements)
                assert measurements["rows"] == (4 if width <= 600 else 1), (width, measurements)
                assert measurements["inside"] and measurements["noOverlap"] and measurements["tabsFit"] and measurements["cellFits"], (width, measurements)
                assert measurements["statusFits"] and measurements["statusCentered"], (width, measurements)
        finally:
            browser.close()
