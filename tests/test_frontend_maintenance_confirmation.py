"""Run real maintenance UI handlers against a minimal browser double."""
from pathlib import Path
import shutil
import subprocess
import unittest

JS = (Path(__file__).resolve().parents[1] / "flask_app/static/js/solartrigger.js").read_text()


def section(start, end):
    return JS[JS.index(start):JS.index(end, JS.index(start))]


class MaintenanceConfirmationTests(unittest.TestCase):
    def test_confirm_cancel_stale_selection_and_validation_order(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node required for frontend behavior tests")
        setup = r"""
const assert = require('node:assert/strict');
const dialog = new EventTarget();
dialog.open = false;
dialog.showModal = () => { dialog.open = true; };
dialog.close = value => {
  dialog.returnValue = value;
  dialog.open = false;
  dialog.dispatchEvent(new Event('close'));
};
const file = {name:'solartrigger-update-1.0.0-rc6.zip'};
const input = {files:[file], disabled:false};
const rollback = {value:'1.0.0-rc5', disabled:false};
const elements = {'trigger-command-confirm':dialog, 'trigger-confirm-title':{},
  'trigger-confirm-message':{}, 'trigger-confirm-accept':{},
  'system-check-update':{disabled:false}, 'solartrigger-update-file':input,
  'solartrigger-validate-install-release':{disabled:false},
  'solartrigger-update-status':{}, 'solartrigger-rollback-version':rollback};
const document = {getElementById:id=>elements[id] || null};
const cameraAddLogState = {};
const calls = [], flashes = [], logs = [];
function flash(message) { flashes.push(message); }
function renderCameraAddLog() {}
function appendCameraAddLogLine(section,message) { logs.push([section,message]); }
function startMaintenancePolling() {}
function confirm() { throw Error('native confirmation is forbidden'); }
class FormData { append(key,value) { this[key]=value; } }
let failValidation = false, finishUpload = null, holdUpload = false;
function response(data, ok=true) {
  return {ok,status:ok?200:400,statusText:'',text:async()=>JSON.stringify(data)};
}
async function fetch(url,args) {
  calls.push([url,args.body]);
  if (url.endsWith('upload-release')) {
    if (holdUpload) await new Promise(resolve=>{finishUpload=resolve;});
    if (failValidation) return response({error:'Invalid package'},false);
    return response({upload_token:'verified-token',version:'1.0.0-rc6',file_count:100});
  }
  return response({status:'started'});
}
"""
        scenario = r"""
(async () => {
  let action = checkAndUpdateSystem();
  assert.equal(dialog.open,true);
  assert.equal(elements['trigger-confirm-title'].textContent,'Update System');
  assert.equal(calls.length,0);
  dialog.close('cancel'); await action;
  assert.equal(calls.length,0);
  action = checkAndUpdateSystem();
  dialog.close('confirm'); await action;
  assert.equal(calls[0][0],'/api/system/maintenance/update-system');

  action = validateInstallSolarTriggerRelease();
  assert.equal(dialog.open,true);
  assert.match(elements['trigger-confirm-message'].textContent,new RegExp(file.name));
  assert.equal(calls.length,1);
  dialog.close('cancel'); await action;
  assert.equal(calls.length,1);

  action = validateInstallSolarTriggerRelease();
  input.files=[{name:'other.zip'}];
  dialog.close('confirm');await action;
  assert.equal(calls.length,1);
  input.files=[file];

  failValidation=true;
  action = validateInstallSolarTriggerRelease();
  dialog.close('confirm');await action;
  assert.equal(calls.length,2);
  assert.equal(calls[1][0],'/api/system/maintenance/upload-release');
  assert.equal(input.disabled,false);
  assert.match(flashes.at(-1),/Invalid package/);

  holdUpload=true;failValidation=false;
  action = validateInstallSolarTriggerRelease();
  dialog.close('confirm');
  await Promise.resolve();
  assert.equal(input.disabled,true);
  await rollbackSolarTriggerRelease();
  assert.equal(dialog.open,false);
  assert.equal(calls.length,3);
  assert.equal(calls[2][1].file,file);
  finishUpload();await action;
  assert.equal(calls[3][0],'/api/system/maintenance/install-release');
  assert.deepEqual(JSON.parse(calls[3][1]),{upload_token:'verified-token'});

  action=rollbackSolarTriggerRelease();
  assert.match(elements['trigger-confirm-message'].textContent,/1.0.0-rc5/);
  assert.match(elements['trigger-confirm-accept'].className,/btn-danger/);
  dialog.close('cancel');await action;
  assert.equal(calls.length,4);

  action=rollbackSolarTriggerRelease();
  rollback.value='1.0.0-rc4';
  dialog.close('confirm');await action;
  assert.equal(calls.length,4);

  rollback.value='1.0.0-rc5';
  action=rollbackSolarTriggerRelease();
  dialog.close('confirm');await action;
  assert.equal(calls[4][0],'/api/system/maintenance/rollback-release');
  assert.deepEqual(JSON.parse(calls[4][1]),{version:'1.0.0-rc5'});
  assert.equal(maintenanceCommandPending,false);
})().catch(err=>{console.error(err);process.exit(1)});
"""
        source = (
            section("function confirmTriggerCommand(", "async function testSound(")
            + section("async function maintenanceJsonResponse(", "function renderInstalledSolarTriggerReleases(")
            + section("let maintenanceCommandPending = false;", "// Maintenance state is only relevant")
        )
        result = subprocess.run([node, "-"], input=setup + source + scenario,
                                text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
