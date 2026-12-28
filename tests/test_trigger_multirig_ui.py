from tests.frontend_source import frontend_source
from pathlib import Path
import shutil
import subprocess

UI = frontend_source()


def test_trigger_commands_are_independent_and_no_browser_fanout():
    assert "item.querySelector('.rig-start').addEventListener('click', () => startOperatorRig(rigId));" in UI
    assert "item.querySelector('.rig-stop').addEventListener('click', () => stopOperatorRig(rigId));" in UI
    assert "item.querySelector('.rig-override').addEventListener('click', () => overrideOperatorRig(rigId));" in UI
    assert "operatorPost('/api/trigger/operator/stop_all')" in UI
    assert "async function startDebug()" not in UI
    assert "preflightTriggerRigs(" not in UI


def test_trigger_log_is_single_panel_for_selected_rig():
    assert UI.count('id="log-container-trigger"') == 1
    assert "triggerLogEntries[rigId].push(entry);" in UI
    assert "if (rigId !== selectedTriggerRigId) return;" in UI
    assert "rigId = 0;" in UI
    assert "Trigger log — General" in UI
    assert "triggerLogIcon(level)" in UI
    assert "? 'audio' : entry.level || 'info';" in UI


def test_trigger_log_icons_cover_astronomical_phases():
    assert "warning: '☀️'" in UI
    assert "orange: '🌙'" in UI
    assert "purple: '💍'" in UI
    assert "totality: '🌑'" in UI
    assert "audio: '🔊'" in UI


def test_operator_actions_and_confirmation_use_explicit_identity():
    node = shutil.which("node")
    if not node:
        return
    js = Path("flask_app/static/js/solartrigger.js").read_text()
    functions = js[js.index("function selectedTriggerInputs()"):js.index("async function testSound(")]
    scenario = r"""
const assert = require('node:assert/strict');
let operatorStatus = {prepared:null};
let operatorPolling = false, operatorDraftEdited = false, operatorRestoredId = null;
let operatorApplyPending = false, operatorStopAllPending = false;
const operatorPendingRigs = new Set(), operatorPendingStops = new Set();
const state = {triggerRigs:{1:{running:false,phase:'idle'},2:{running:false,phase:'idle'}}};
const calls = [], flashes = [];
const dialog = new EventTarget();
dialog.open = false;
dialog.showModal = () => { dialog.open = true; };
dialog.close = value => {
  dialog.returnValue = value;
  dialog.open = false;
  dialog.dispatchEvent(new Event('close'));
};
const select = value => ({value,options:[{value},{value:''}]});
const elements = {'trigger-command-confirm': dialog, 'trigger-confirm-title':{},
  'trigger-confirm-message':{}, 'trigger-confirm-accept':{},
  'trigger-mode-select':select('debug'), 'trigger-circumstances-select':select('eclipse.json'),
  'trigger-photo-select':select('photo.json'), 'trigger-exposure-opt-select':select('expo.json')};
const document = {getElementById: id => elements[id] || null};
function flash(msg) { flashes.push(msg); }
function renderTriggerRigOverview() {}
function confirm() { throw Error('native confirm must not be used'); }
let prepared = null, rejectStart = false, resolveStart;
const response = data => ({ok:true,json:async()=>data});
async function fetch(url,args) {
  if (url === '/api/trigger/operator') return response({prepared,trigger:{rigs:state.triggerRigs}});
  const body = JSON.parse(args.body);
  calls.push([url,body]);
  if (url.endsWith('/apply')) {
    const {mode,...selected} = body;
    prepared = {id:'applied',mode,selected,valid:true,start_allowed:true};
    return response({prepared});
  }
  if (url.endsWith('/start')) {
    if (rejectStart) return {ok:false,json:async()=>({error:'Preflight refused'})};
    return new Promise(resolve => { resolveStart = () => resolve(response({status:'started'})); });
  }
  if (url.endsWith('/stop_all')) return response({status:'stopped',rigs:{}});
  return response({status:'stopping'});
}
(async () => {
  await applyTriggerConfiguration();
  assert.equal(calls.length,1);
  assert.equal(calls[0][0],'/api/trigger/operator/apply');
  assert.equal(elements['trigger-circumstances-select'].value,'eclipse.json');
  assert.equal(operatorCanStart(),true);
  const start = startOperatorRig(2);
  assert.equal(operatorPendingRigs.has(2),true);
  await startOperatorRig(2);
  assert.equal(calls.length,2);
  assert.deepEqual(calls[1],['/api/trigger/operator/start',{rig_id:2,applied_id:'applied'}]);
  let action = stopOperatorRig(2);
  assert.equal(dialog.open,true);
  dialog.close('confirm');
  await action;
  assert.deepEqual(calls[2],['/api/trigger/stop',{rig_id:2,force:false}]);
  resolveStart();
  await start;
  assert.equal(operatorPendingRigs.size,0);

  rejectStart = true;
  await startOperatorRig(1);
  assert.equal(operatorPendingRigs.size,0);
  assert.match(flashes.at(-1),/Preflight refused/);

  action = overrideOperatorRig(2);
  assert.match(elements['trigger-confirm-title'].textContent,/RIG 2/);
  dialog.close('cancel');
  await action;
  assert.equal(calls.length,4);

  action = stopAllTriggerRigs();
  dialog.close('confirm');
  await action;
  assert.deepEqual(calls.at(-1),['/api/trigger/operator/stop_all',{}]);
  assert.equal(calls.length,5);
  assert.equal(operatorStopAllPending,false);
  elements['trigger-photo-select'].value='changed.json';
  assert.equal(operatorCanStart(),false);
})().catch(err=>{console.error(err);process.exitCode=1;});
"""
    subprocess.run([node, "-e", functions + scenario], check=True, capture_output=True, text=True, timeout=10)
