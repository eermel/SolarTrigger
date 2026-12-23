from tests.frontend_source import frontend_source


UI = frontend_source()


def test_trigger_global_actions_fan_out_to_all_active_rigs():
    assert "function activeTriggerRigIds()" in UI

    assert "async function startTrigger()" in UI
    assert "for (const rigId of rigIds)" in UI
    assert "'/api/trigger/start'" in UI

    assert "async function startDryRun()" not in UI
    assert "'/api/trigger/dryrun'" not in UI

    assert "async function startDebug()" in UI
    assert "'/api/trigger/debug'" in UI

    assert "Deliberately sequential" in UI


def test_trigger_global_action_labels_keep_debug_all_and_date_driven_start():
    assert "'🧪 DEBUG ALL'" in UI
    assert "const label = isRealDate ? '▶ START' : '🧪 DRY-RUN';" in UI
    assert "'🧪 DRY-RUN ALL'" not in UI


def test_stop_and_totality_override_remain_selected_rig_actions():
    assert "async function stopTrigger()" in UI
    assert "body: JSON.stringify({rig_id: rigId})" in UI

    assert "async function startTotalityOnly()" in UI
    assert "'/api/trigger/totality_only'" in UI


def test_global_start_actions_lock_when_any_active_rig_runs():
    assert "function anyActiveTriggerRunning()" in UI
    assert "const triggerStartLocked = anyActiveTriggerRunning() || Boolean(window._triggerDebugPending);" in UI
    assert "if (btnStart) btnStart.disabled = triggerStartLocked;" in UI
    assert "btnDryRun" not in UI
    assert "if (btnDebug) btnDebug.disabled = triggerStartLocked;" in UI


def test_trigger_log_is_single_panel_for_selected_rig():
    assert UI.count('id="log-container-trigger"') == 1

    for rig_id in range(1, 5):
        assert f'id="log-container-trigger-rig-{rig_id}"' not in UI

    assert 'id="trigger-log-title"' in UI
    assert "const triggerLogEntries = {" in UI
    assert "function renderTriggerLog()" in UI
    assert "function appendTriggerRigLog(entry)" in UI
    assert "triggerLogEntries[rigId].push(entry);" in UI
    assert "`Trigger log — RIG ${selectedTriggerRigId}`" in UI
    assert "`[${timestamp}][RIG${rigId}][${icon}] ${entry.text || ''}`" in UI


def test_trigger_log_icons_cover_astronomical_phases():
    assert "warning: '☀️'" in UI
    assert "orange: '🌙'" in UI
    assert "purple: '💍'" in UI
    assert "totality: '🌑'" in UI


def test_trigger_log_icon_is_driven_by_astronomical_time():
    assert "function triggerAstronomicalIcon(timestamp)" in UI
    assert "state.triggerCircumstances" in UI
    assert "state.triggerDiamondDurationS" in UI

    assert "if (event < c1) return '☀️';" in UI
    assert "if (event < diamondBefore) return '🌙';" in UI
    assert "if (event < c2) return '💍';" in UI
    assert "if (event < c3) return '🌑';" in UI
    assert "if (event < diamondAfter) return '💍';" in UI
    assert "if (event < c4) return '🌙';" in UI

    assert (
        "triggerAstronomicalIcon(entry.timestamp) ||"
        in UI
    )


def test_selected_rig_confirmation_does_not_depend_on_browser_prompts():
    import shutil
    import subprocess
    from pathlib import Path
    assert 'id="trigger-command-confirm"' in UI
    assert 'method="dialog"' in UI
    assert "btnStop.disabled = !selectedTriggerRigId || stopPending;" in UI
    node = shutil.which("node")
    if not node:
        return
    js = (Path(__file__).resolve().parents[1] / "flask_app/static/js/solartrigger.js").read_text()
    functions = js[js.index("async function refreshTriggerStatus()"):js.index("async function testSound(")]
    subprocess.run([node, "-e", functions + r"""
const assert = require('node:assert/strict');
const calls = [];
let selectedTriggerRigId = 1;
const state = {triggerRigs:{1:{running:false,phase:'idle'},2:{running:false,phase:'idle'}}};
const window = {};
const dialog = new EventTarget();
dialog.open = false;
dialog.showModal = () => { dialog.open = true; };
dialog.close = value => {
  dialog.returnValue = value;
  dialog.open = false;
  dialog.dispatchEvent(new Event('close'));
};
const elements = {'trigger-command-confirm': dialog, 'trigger-confirm-title':{},
  'trigger-confirm-message':{}, 'trigger-confirm-accept':{}, 'btn-stop':{}};
const document = {getElementById: id => elements[id] || null};
function flash() {}
function updateSelectedTriggerPhase() {}
function syncDebugActionState() {}
function confirm() { throw Error('native confirm must not be used'); }
async function fetch(url, args) {
  if (url === '/api/status') return {ok:false};
  calls.push([url, JSON.parse(args.body)]);
  return {ok:true, json:async () => url.endsWith('/stop') ?
    {status:'stopping'} : {status:'ok', action:'started'}};
}
(async () => {
  let action = startTotalityOnly();
  assert.equal(dialog.open, true);
  assert.match(elements['trigger-confirm-title'].textContent, /RIG 1/);
  assert.equal(calls.length, 0);
  dialog.close('cancel');
  await action;
  assert.equal(calls.length, 0);
  action = startTotalityOnly();
  // A change in the selected tab cannot redirect a pending command.
  selectedTriggerRigId = 2;
  dialog.close('confirm');
  await action;
  assert.deepEqual(calls[0], ['/api/trigger/totality_only', {rig_id:1}]);
  assert.equal(state.triggerRigs[1].phase, 'totality_override');
  action = stopTrigger();
  assert.equal(dialog.open, true);
  dialog.close('confirm');
  await action;
  assert.deepEqual(calls[1], ['/api/trigger/stop', {rig_id:2, force:false}]);
  action = stopTrigger();
  assert.match(elements['trigger-confirm-title'].textContent,/Force STOP/);
  dialog.close('cancel');
  await action;
  assert.equal(calls.length, 2);
})().catch(err => { console.error(err); process.exitCode = 1; });
"""], check=True, capture_output=True, text=True, timeout=10)

def test_debug_uses_portal_confirmation_and_locks_only_while_request_pending():
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if not node:
        return
    js = (Path(__file__).resolve().parents[1] / "flask_app/static/js/solartrigger.js").read_text()
    functions = "\n".join(
        js[js.index(start):js.index(end, js.index(start))]
        for start, end in (
            ("function renderDebugButtonLabel()", "function renderTriggerRigSelection()"),
            ("function updateSelectedTriggerPhase()", "const DEFAULT_SPEEDS ="),
            ("function selectedTriggerInputs()", "async function startTrigger()"),
            ("async function startDebug()", "async function stopTrigger()"),
        )
    )
    subprocess.run([node, "-e", functions + r"""
const assert = require('node:assert/strict');
const window = {};
let selectedTriggerRigId = 1;
let rigIds = [1,3];
const idle = () => ({1:{running:false,phase:'idle'},3:{running:false,phase:'idle'}});
const state = {triggerRigs:idle()};
let backendRigs = idle();
const calls = [];
const messages = [];
const displayed = [];
let rejectPreflight = false;
let rejectDebug = false;
let blockPreflight = false;
let resolvePreflight;
const dialog = new EventTarget();
dialog.open = false;
dialog.showModal = () => { dialog.open = true; };
dialog.close = value => {
  dialog.returnValue = value;
  dialog.open = false;
  dialog.dispatchEvent(new Event('close'));
};
const btnDebug = {setAttribute(name,value) { this[name] = value; }};
const elements = {
  'trigger-command-confirm': dialog, 'trigger-confirm-title':{},
  'trigger-confirm-message':{}, 'trigger-confirm-accept':{},
  'btn-start':{}, 'btn-debug':btnDebug, 'btn-debug-clean':{},
  'btn-stop':{}, 'btn-totality-only':{style:{}},
  'trigger-circumstances-select':{value:'eclipse.json'},
  'trigger-photo-select':{value:'photo.json'},
  'trigger-exposure-opt-select':{value:'exposure.json'}
};
const document = {getElementById: id => elements[id] || null};
function confirm() { throw Error('native confirm must not be used'); }
function flash(message,color) { messages.push([message,color]); }
function activeTriggerRigIds() { return rigIds; }
function renderTriggerRigOverview() {}
function renderContacts(circumstances) { displayed.push(circumstances); }
async function loadTriggerDiamondDuration(name) {
  assert.equal(name,'photo.json');
}
function response(data, ok=true) { return {ok,status:ok?200:400,json:async()=>data}; }
async function fetch(url, args) {
  if (url === '/api/status') return response({trigger:{rigs:backendRigs}});
  calls.push([url, JSON.parse(args.body)]);
  if (url === '/api/trigger/preflight') {
    if (rejectPreflight) return response({error:'Camera busy',code:'CAMERA_BUSY'},false);
    const result = () => response({tokens:Object.fromEntries(rigIds.map(rig=>[rig,'token'+rig]))});
    if (blockPreflight) return new Promise(resolve => { resolvePreflight = () => resolve(result()); });
    return result();
  }
  assert.equal(url,'/api/trigger/debug');
  const rig = JSON.parse(args.body).rig_id;
  if (rejectDebug) return response({error:'Camera unavailable',code:'CAMERA_UNAVAILABLE'},false);
  backendRigs[rig] = {running:true,phase:'partial'};
  return response({rig_id:rig,circumstances:{rig}});
}

(async () => {
  updatePhase('idle');
  assert.equal(btnDebug.textContent,'🧪 DEBUG ALL');
  let action = startDebug();
  assert.equal(dialog.open,true);
  assert.match(elements['trigger-confirm-title'].textContent,/2 active RIGs/);
  assert.equal(calls.length,0);
  dialog.close('cancel');
  await action;
  assert.equal(calls.length,0);
  assert.equal(btnDebug.disabled,false);

  blockPreflight = true;
  action = startDebug();
  dialog.close('confirm');
  await Promise.resolve();
  assert.equal(calls.length,1);
  assert.equal(calls[0][0],'/api/trigger/preflight');
  assert.deepEqual(calls[0][1].rig_ids,[1,3]);
  assert.equal(btnDebug.textContent,'⏳ DEBUG…');
  assert.equal(btnDebug['aria-busy'],'true');
  assert.equal(btnDebug.disabled,true);
  assert.equal(elements['btn-start'].disabled,true);
  assert.equal(elements['btn-debug-clean'].disabled,true);
  assert.equal(elements['btn-stop'].disabled,false);

  // Status events and RIG selector refreshes cannot re-enable pending DEBUG.
  updatePhase('idle');
  renderDebugButtonLabel();
  await startDebug();
  assert.equal(calls.length,1);
  assert.equal(dialog.open,false);
  assert.equal(btnDebug.disabled,true);
  assert.equal(btnDebug.textContent,'⏳ DEBUG…');
  resolvePreflight();
  await action;
  assert.equal(calls.length,3);
  assert.deepEqual(calls.slice(1).map(call=>call[1].rig_id),[1,3]);
  assert.deepEqual(calls.slice(1).map(call=>call[1].preflight_token),['token1','token3']);
  assert.ok(calls[1][1].debug_anchor_utc);
  assert.equal(calls[1][1].debug_anchor_utc,calls[2][1].debug_anchor_utc);
  assert.equal(displayed[0].rig,1);
  assert.equal(elements['trigger-circumstances-select'].value,'eclipse.json');
  assert.equal(btnDebug['aria-busy'],'false');
  assert.equal(btnDebug.textContent,'🧪 DEBUG ALL');
  assert.equal(btnDebug.disabled,true); // Authoritative status: running.

  // A preflight refusal is visible, launches no RIG, and allows a retry.
  backendRigs = idle();
  state.triggerRigs = idle();
  updatePhase('idle');
  blockPreflight = false;
  rejectPreflight = true;
  calls.length = 0;
  action = startDebug();
  dialog.close('confirm');
  await action;
  assert.equal(calls.length,1);
  assert.match(messages.at(-1)[0],/Camera busy/);
  assert.equal(btnDebug.disabled,false);
  assert.equal(btnDebug['aria-busy'],'false');

  // A launch refusal also releases the request lock.
  rejectPreflight = false;
  rejectDebug = true;
  rigIds = [1];
  action = startDebug();
  dialog.close('confirm');
  await action;
  assert.equal(calls.at(-1)[0],'/api/trigger/debug');
  assert.match(messages.at(-1)[0],/RIG 1: Camera unavailable/);
  assert.equal(btnDebug.textContent,'🧪 DEBUG');
  assert.equal(btnDebug.disabled,false);
  assert.equal(btnDebug['aria-busy'],'false');
})().catch(err => { console.error(err); process.exitCode = 1; });
"""], check=True, capture_output=True, text=True, timeout=10)
