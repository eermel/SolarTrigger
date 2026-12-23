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
let failPhoto=false, busyPath=null, waitForResponse=null;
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
function renderRigEclipseSettings(column, rows, stale){settingsRendered.push({rows,stale});}
function renderRigCameraBattery(){}
function renderRigCameraStorage(){}
function flash(){}
async function fetch(path, opts){
  calls.push(path);
  assert.ok([readButton,photoButton,applyButton,syncButton].every(b=>b.disabled));
  const info={sony:{mac_address:'AA',state:'READY',information_stale:false},diagnostic_ready:true};
  const data=path.endsWith('read_info')?info:path.endsWith('test_photo')?{status:'success'}:{status:'success',message:'Done',camera_info:{...info,eclipse_settings:[{name:'ShutterType',status:'compliant'}]}};
  if(waitForResponse) await waitForResponse;
  if (busyPath && path.endsWith(busyPath)) {
    const busy={error:'Camera or trigger is busy',code:'CAMERA_BUSY'};
    return {ok:false,status:409,json:async()=>busy,text:async()=>JSON.stringify(busy)};
  }
  if (failPhoto && path.endsWith('test_photo')) return {ok:false,status:503,json:async()=>({error:'Outcome unknown',code:'RPC_OUTCOME_UNKNOWN'})};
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
  assert.equal(rendered.at(-1).info.eclipse_settings[0].status,'compliant');
  assert.equal(settingsRendered.length,0);
  assert.equal(rendered.length,2);
  assert.equal(applyButton.disabled,false);
  await runRigCameraMaintenance(1,'sync',syncButton);
  assert.deepEqual(calls.slice(-2),['/api/rigs/1/camera/apply_eclipse_settings','/api/rigs/1/camera/sync_time']);
  assert.ok([readButton,photoButton,applyButton,syncButton].every(b=>!b.disabled));
  assert.equal(rendered.length,3);
  // A rejected admission preserves the last verified read and releases the
  // temporary UI lock for every operator action, with no polling or replay.
  const actions=[
    ['read_info',()=>readRigCameraInfo(1,readButton)],
    ['test_photo',()=>testRigCameraPhoto(1,photoButton)],
    ['apply_eclipse_settings',()=>runRigCameraMaintenance(1,'apply',applyButton)],
    ['sync_time',()=>runRigCameraMaintenance(1,'sync',syncButton)]
  ];
  for (const [path,action] of actions){
    busyPath=path;
    const before=calls.length, observation=rendered.at(-1), renderCount=rendered.length;
    await action();
    assert.equal(calls.length,before+1);
    assert.equal(rendered.length,renderCount);
    assert.equal(rendered.at(-1),observation);
    assert.ok([readButton,photoButton,applyButton,syncButton].every(b=>!b.disabled));
    assert.match(column.querySelector('.cam-rig-maintenance-result').textContent,/Try again when idle/);
    busyPath=null;
    await action();
    assert.ok([readButton,photoButton,applyButton,syncButton].every(b=>!b.disabled));
  }
  // Rapid clicks while a request is unresolved must neither submit nor queue
  // a second operation of any kind.
  for (const [,action] of actions){
    let release;
    waitForResponse=new Promise(resolve=>{release=resolve});
    const before=calls.length;
    const pending=action();
    for(const [,other] of actions) await other();
    assert.equal(calls.length,before+1);
    assert.ok([readButton,photoButton,applyButton,syncButton].every(b=>b.disabled));
    release(); await pending; waitForResponse=null;
    assert.ok([readButton,photoButton,applyButton,syncButton].every(b=>!b.disabled));
  }
  // A genuinely failed capture still requires a new operator read.
  failPhoto=true;
  await testRigCameraPhoto(1,photoButton);
  assert.equal(rendered.at(-1).label,'Read Info required');
  assert.equal(readButton.disabled,false);
  assert.equal(photoButton.disabled,true);
  // Busy on a previously unavailable camera must not enable capture controls.
  busyPath='read_info';
  await readRigCameraInfo(1,readButton);
  assert.equal(readButton.disabled,false);
  assert.equal(photoButton.disabled,true);
  busyPath=null;
  failPhoto=false;
  await readRigCameraInfo(1,readButton);
  assert.equal(photoButton.disabled,false);
})().catch(err=>{console.error(err);process.exitCode=1;});
'''
    subprocess.run([node, '-e', script], check=True, capture_output=True, text=True, timeout=10)

def test_auto_focal_selection_is_one_explicit_discovery_with_feedback():
    node = shutil.which('node')
    if not node:
        return
    source = 'async function persistRigFocalMode' + block('async function persistRigFocalMode', '// Operator-triggered device inventory/optics refresh.')
    script = r"""
const assert = require('node:assert/strict');
const calls=[], messages=[], pending = new Set();
const rigOpticsPending=pending;
const rigDevicesState={rigs:[{rig_id:1,devices:{camera:{backend:'sony_sdk',mac_address:'AA'}}}]};
const input={disabled:false}, status={textContent:''};
const select={value:'auto',dataset:{persistedValue:'manual'},disabled:false};
const document={getElementById:id=>id.endsWith('lens-status')?status:input};
let scenario='available';
function flash(message,color){messages.push({message,color});}
async function loadRigDevices(){calls.push('load');return true;}
function renderRigOpticsStatus(rig,item){calls.push('render');select.value=item.optics.mode;input.disabled=item.optics.mode==='auto';}
async function refreshSonyDeviceStatus(){calls.push('cached status');}
async function fetch(path,opts){
  assert.equal(select.disabled,true);
  assert.equal(input.disabled,true);
  assert.equal(status.textContent,'Detecting focal length…');
  calls.push(path);
  assert.deepEqual(JSON.parse(opts.body),{mac_address:'AA'});
  if(scenario==='failed')return {ok:false,json:async()=>({error:'Camera busy'})};
  const available=scenario==='available';
  return {ok:true,json:async()=>({mac_address:'AA',rig_id:1,optics:{
    status:scenario,mode:available?'auto':'manual',source:available?'auto':'manual',
    focal_length_mm:available?317:430
  }})};
}
""" + source + r"""
(async()=>{
  await persistRigFocalMode(1,select);
  assert.deepEqual(calls,['/api/rigs/1/optics/automatic','load','render']);
  assert.equal(status.textContent,'Focal length detected: 317 mm');
  assert.equal(messages.at(-1).color,'green');
  assert.equal(input.disabled,true);
  assert.equal(select.disabled,false);
  scenario='unavailable';select.value='auto';
  await persistRigFocalMode(1,select);
  assert.equal(select.value,'manual');
  assert.equal(input.disabled,false);
  assert.equal(messages.at(-1).color,'yellow');
  scenario='failed';select.value='auto';
  await persistRigFocalMode(1,select);
  assert.equal(select.value,'manual');
  assert.equal(input.disabled,false);
  assert.equal(messages.at(-1).color,'red');
  assert.equal(pending.size,0);
  assert.ok(!calls.includes('cached status'));
})().catch(err=>{console.error(err);process.exitCode=1;});
"""
    subprocess.run([node, '-e', script], check=True, capture_output=True, text=True, timeout=10)


def test_usb_focal_length_discovery_has_no_redundant_rig_button():
    render = block('function renderRigDevices(', 'async function loadRigDevices(')
    assert 'Detect focal length' not in render
    assert 'discoverRigUsbOptics(' not in render
    assert 'persistRigFocalMode(' in render
    change = block('async function persistRigFocalMode(', '// Operator-triggered device inventory/optics refresh.')
    assert "mode === 'auto' && rig?.devices?.camera?.backend !== 'sony_sdk'" in change
    assert 'await discoverRigUsbOptics(rigId, select)' in change
    refresh = block('async function refreshRigDevices(', 'const cameraAddLogState')
    assert '/api/rigs/devices/refresh' in refresh
    assert 'inventory.usb_optics_refresh' in refresh

def test_eaf_selector_only_sends_device_binding():
    assert "focuser: 'EAF'" in JS
    assert "Lens autofocus" not in JS
    assert "@lens-af" not in JS
    assert "renderRigFocusStatus" not in JS
    render = block('function renderRigDevices(', 'async function loadRigDevices(')
    assert "const options = ['<option value=\"\">None</option>'];" in render
    assert 'const persisted = encodedRigBinding(current);' in render
    selection = block('async function selectRigDevice(', 'function renderCameraRigSelection(')
    assert 'devices: {[category]: binding}' in selection
    assert 'focus_mode' not in selection
