"""Camera observations are operator-driven, not timer or navigation driven."""
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / 'flask_app/static/js/solartrigger.js').read_text()


def block(start, end):
    return JS.split(start, 1)[1].split(end, 1)[0]


def test_no_sony_status_poll_or_camera_read_on_navigation_or_reload():
    assert 'pollSonyCameraStatus' not in JS
    navigation = block('function showTab(n)', '// Countdown toutes les secondes')
    assert 'refreshSonyDeviceStatus()' not in navigation
    assert 'readRigCameraInfo(' not in navigation
    render = block('function renderRigDevices(', 'async function loadRigDevices(')
    assert 'renderSonyCameraStatus(' not in render
    assert 'refreshSonyDeviceStatus(' not in render
    refresh = block('async function refreshRigDevices(', 'const cameraAddLogState')
    assert 'await refreshSonyDeviceStatus();' in refresh
    devices = block('async function refreshSonyDeviceStatus()', 'function renderRigCameraBattery(')
    assert 'renderSonyCameraStatus(' not in devices
    assert 'sonyRequest(\'status\')' in devices
    assert 'setInterval(refreshSonyDeviceStatus' not in JS


def test_camera_actions_make_only_the_requested_sony_call():
    node = shutil.which('node')
    if not node:
        return
    maintenance = 'async function runRigCameraMaintenance' + block('async function runRigCameraMaintenance', 'function renderSonyCameraStatus')
    read = 'async function readRigCameraInfo' + block('async function readRigCameraInfo', 'async function persistRigName')
    script = r'''
const assert=require('node:assert/strict');
const calls=[], rendered=[], settingsRendered=[];
let failPhoto=false;
const controls={};
const rigDevicesState={rigs:[{rig_id:1,devices:{camera:{backend:'sony_sdk',mac_address:'AA'}}}]};
function control(selector){return controls[selector] ||= {
  dataset:{},disabled:false,textContent:'',matches(s){return s===selector}
}}
const readButton=control('[onclick^="readRigCameraInfo"]');
const photoButton=control('[onclick^="testRigCameraPhoto"]');
const applyButton=control('.sony-apply-settings');
const syncButton=control('.cam-rig-sync');
const column={dataset:{},querySelector:control,querySelectorAll:()=>[readButton,photoButton,applyButton,syncButton]};
const document={getElementById:()=>column};
function renderSonyCameraStatus(rigId, info, label) {
  rendered.push({rigId,info,label});
  for (const btn of [photoButton,applyButton,syncButton]) btn.disabled=!info;
  photoButton.dataset.sonyDiagnostic='true';
}
function renderSonyEclipseSettings(column, rows, stale){settingsRendered.push({rows,stale});}
function renderRigCameraBattery(){}
function renderRigCameraStorage(){}
function flash(){}
async function fetch(path, opts){
  calls.push(path);
  assert.ok([readButton,photoButton,applyButton,syncButton].every(b=>b.disabled));
  const info={sony:{mac_address:'AA',state:'READY',information_stale:false},diagnostic_ready:true};
  const data=path.endsWith('read_info')?info:{status:'success',message:'Done'};
  if (failPhoto && path.endsWith('test_photo')) return {ok:false,status:409,json:async()=>({error:'CAMERA_BUSY'})};
  return {ok:true,text:async()=>JSON.stringify(data),json:async()=>data};
}
''' + maintenance + read + r'''
(async()=>{
  await readRigCameraInfo(1,readButton);
  assert.deepEqual(calls,['/api/rigs/1/camera/read_info']);
  assert.equal(rendered.at(-1).info.diagnostic_ready,true);
  // The confirmed photo leaves the entire last-read presentation untouched,
  // and releases the temporary button lock. Multiple explicit tests work.
  const firstObservation=rendered.at(-1);
  await testRigCameraPhoto(1,photoButton);
  await testRigCameraPhoto(1,photoButton);
  assert.deepEqual(calls,[
    '/api/rigs/1/camera/read_info',
    '/api/rigs/1/camera/test_photo','/api/rigs/1/camera/test_photo'
  ]);
  assert.equal(rendered.length,1);
  assert.equal(rendered.at(-1),firstObservation);
  assert.equal(readButton.disabled,false);
  assert.equal(photoButton.disabled,false);
  assert.equal(applyButton.disabled,false);
  assert.equal(syncButton.disabled,false);
  await runRigCameraMaintenance(1,'apply',applyButton);
  assert.equal(calls.at(-1),'/api/rigs/1/camera/apply_eclipse_settings');
  assert.equal(settingsRendered.at(-1).stale,true);
  assert.equal(rendered.length,1);
  assert.equal(applyButton.disabled,false);
  await runRigCameraMaintenance(1,'sync',syncButton);
  assert.deepEqual(calls.slice(-2),['/api/rigs/1/camera/apply_eclipse_settings','/api/rigs/1/camera/sync_time']);
  assert.ok([readButton,photoButton,applyButton,syncButton].every(b=>!b.disabled));
  assert.equal(rendered.length,1);
  // A genuinely failed capture still requires a new operator read.
  failPhoto=true;
  await testRigCameraPhoto(1,photoButton);
  assert.equal(rendered.at(-1).label,'Read Info required');
  assert.equal(readButton.disabled,false);
  assert.equal(photoButton.disabled,true);
  failPhoto=false;
  await readRigCameraInfo(1,readButton);
  assert.equal(photoButton.disabled,false);
})().catch(err=>{console.error(err);process.exitCode=1;});
'''
    subprocess.run([node, '-e', script], check=True, capture_output=True, text=True, timeout=10)
