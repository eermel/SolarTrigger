"""Exercise the browser registration handler with a mocked HTTP response."""
from html.parser import HTMLParser
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / 'flask_app/static/js/solartrigger.js').read_text()
HTML = (ROOT / 'flask_app/templates/index.html').read_text()


def test_registration_form_keeps_approved_readonly_identity_and_plain_text_credentials():
    for key in ('model', 'mac', 'ip', 'fingerprint'):
        assert f'<output id="sony-registration-{key}"' in HTML
    class RegistrationInputs(HTMLParser):
        def __init__(self):
            super().__init__()
            self.fields = {}

        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag in ('form', 'input') and attrs.get('id', '').startswith('sony-registration-'):
                self.fields[attrs['id']] = attrs

    parser = RegistrationInputs()
    parser.feed(HTML)
    assert parser.fields['sony-registration-form']['autocomplete'] == 'off'
    for key in ('access-id', 'access-code'):
        attrs = parser.fields[f'sony-registration-{key}']
        assert attrs['type'] == 'text'
        assert attrs['autocomplete'] == 'off'
        assert attrs['autocapitalize'] == 'none'
        assert attrs['autocorrect'] == 'off'
        assert attrs['spellcheck'] == 'false'
        assert 'required' in attrs
        assert 'name' not in attrs
    assert 'sony-registration-password' not in HTML
    assert 'sony-registration-username' not in HTML
    assert 'class="sony-identity-grid"' in HTML
    assert 'class="sony-credential-grid"' in HTML


@pytest.mark.parametrize('code', ['DEVICE_NOT_FOUND', 'CONNECTION_FAILED', 'success', 'unknown', 'lost-success', 'invalid-confirmation'])
def test_registration_single_submission_and_error_recovery(code):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js unavailable')
    source = JS.split('// Sony registration:', 1)[1].split('function renderSonyCameraStatus', 1)[0]
    source = '// Sony registration:' + source
    script = r'''
const assert = require('node:assert/strict');
const resultCode = process.argv[1];
const elements = {};
const key = s => 'sony-registration-' + s;
for (const id of [key('name'), key('access-id'), key('access-code'), key('form'), key('status'), 'sony-register-button', 'sony-discover-button', 'sony-discovery-results', 'sony-registered-list']) {
  elements[id] = {value:'', disabled:false, hidden:false, dataset:{}, focus(){}, replaceChildren(){}};
}
const form = elements[key('form')];
form.querySelectorAll = () => [elements[key('name')], elements[key('access-id')], elements[key('access-code')], elements['sony-register-button']];
form.reset = () => form.querySelectorAll().forEach(x => x.value = '');
const document = {getElementById: id => elements[id]};
let posts=0, refreshes=0, listReads=0;
async function fetch(url, options) {
  if(url.endsWith('/list')) { listReads++; return {ok:true,json:async()=>({cameras:resultCode==='lost-success' ? [{registered:true,mac_address:'02:00:00:00:00:01'}] : []})}; }
  posts++;
  assert.equal(JSON.parse(options.body).password,'test-password');
  assert.equal(JSON.parse(options.body).username,'user');
  assert.equal(elements['sony-register-button'].disabled,true);
  if(['unknown','lost-success'].includes(resultCode)) throw new Error('network');
  if(resultCode==='success') return {ok:true,json:async()=>({camera:{registered:true,mac_address:'02:00:00:00:00:01'}})};
  if(resultCode==='invalid-confirmation') return {ok:true,json:async()=>({confirmation:'registry',camera:{registered:true,mac_address:'02:00:00:00:00:02'}})};
  return {ok:false,json:async()=>({error:resultCode,code:resultCode})};
}
async function loadRigDevices(){refreshes++;}
''' + source + r'''
(async()=>{
  // Rendering registered cards is exercised separately below.
  loadSonyRegistered = async () => { await sonyRequest('list'); return true; };
  sonySelectedMac='02:00:00:00:00:01';
  elements[key('name')].value='A'; elements[key('access-id')].value='user'; elements[key('access-code')].value='test-password';
  const event={preventDefault(){}};
  await Promise.all([registerSonyCamera(event),registerSonyCamera(event)]);
  assert.equal(posts,1);
  assert.equal(elements['sony-register-button'].disabled,false);
  const status=elements[key('status')];
  if(['success','lost-success'].includes(resultCode)) {
    assert.equal(form.hidden,true); assert.equal(refreshes,1); assert.equal(status.dataset.kind,'success');
    assert.equal(elements[key('access-code')].value,'');
    if(resultCode==='lost-success') { assert.equal(listReads,2); assert.ok(status.textContent.includes('confirmed in the runtime registry')); }
  } else {
    assert.equal(form.hidden,false); assert.equal(refreshes,0); assert.equal(status.dataset.kind,'error');
    assert.equal(elements[key('access-id')].value,'user');
    assert.equal(elements[key('access-code')].value,resultCode==='DEVICE_NOT_FOUND'?'test-password':'');
    assert.notEqual(status.textContent,resultCode);
  }
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
    subprocess.run([node, '-e', script, code], check=True, capture_output=True, text=True, timeout=10)


@pytest.mark.parametrize('scenario', ['cancel', 'success', 'busy', 'network'])
def test_registered_camera_card_and_delete_action(scenario):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js unavailable')
    source = '// Sony registration:' + JS.split('// Sony registration:', 1)[1].split('function renderSonyCameraStatus', 1)[0]
    script = r'''
const assert = require('node:assert/strict');
const scenario = process.argv[1];
const camera = {name:'<camera>',model:'ILCE-7M5',mac_address:'02:00:00:00:00:01'};
const elements = {};
function element(){return {disabled:false,hidden:false,dataset:{},children:[],nodes:{},
  append(x){this.children.push(x)},replaceChildren(){this.children=[]},reset(){},
  querySelector(s){return this.nodes[s] ||= element()},setAttribute(){},addEventListener(e,fn){this[e]=fn}}}
const document = {getElementById:id=>elements[id] ||= element(),createElement:()=>element(),querySelectorAll:()=>[]};
const window = {confirm:()=>scenario!=='cancel'};
let posts=0, refreshes=0, deleted=false;
async function fetch(url,options){
  if(url.endsWith('/list')) return {ok:true,json:async()=>({cameras:deleted?[]:[camera]})};
  assert.ok(url.endsWith('/delete'));
  assert.deepEqual(JSON.parse(options.body),{mac_address:camera.mac_address});
  posts++;
  if(scenario==='network') throw new Error('network');
  if(scenario==='busy') return {ok:false,json:async()=>({error:'CAMERA_BUSY',code:'CAMERA_BUSY'})};
  deleted=true;
  return {ok:true,json:async()=>({deleted:true,mac_address:camera.mac_address})};
}
async function loadRigDevices(){refreshes++}
''' + source + r'''
(async()=>{
  await loadSonyRegistered();
  const list=elements['sony-registered-list'];
  assert.equal(list.children.length,1);
  const card=list.children[0];
  assert.equal(card.className,'sony-registered-card');
  assert.equal(card.nodes['.sony-registered-name'].textContent,'<camera>');
  assert.ok(!card.innerHTML.includes('<camera>'));
  assert.equal(card.nodes['.sony-registered-mac'].textContent,camera.mac_address);
  assert.ok(card.innerHTML.includes('Registered'));
  await Promise.all([deleteSonyCamera(camera),deleteSonyCamera(camera)]);
  assert.equal(posts,scenario==='cancel'?0:1);
  assert.equal(refreshes,scenario==='cancel'?0:1);
  assert.equal(sonyRegistrationBusy,false);
  assert.equal(list.children.length,scenario==='success'?0:1);
  if(scenario==='success') assert.equal(elements['sony-registration-status'].dataset.kind,'success');
  if(['busy','network'].includes(scenario)) assert.equal(elements['sony-registration-status'].dataset.kind,'error');
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
    subprocess.run([node, '-e', script, scenario], check=True, capture_output=True, text=True, timeout=10)


def test_registered_cards_display_authoritative_qualification_in_either_response_order():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js unavailable')
    source = '// Sony registration:' + JS.split('// Sony registration:', 1)[1].split('function renderSonyCameraStatus', 1)[0]
    script = r'''
const assert = require('node:assert/strict');
const cameras = ['01','02','03','04'].map(end=>({name:end,mac_address:'02:00:00:00:00:'+end}));
const elements = {};
function element(){return {dataset:{},children:[],nodes:{},textContent:'',
  append(x){this.children.push(x)},replaceChildren(){this.children=[]},
  querySelector(s){return this.nodes[s] ||= element()},setAttribute(){},addEventListener(){}}}
const document = {getElementById:id=>elements[id] ||= element(),createElement:()=>element()};
let reads = 0;
async function fetch(){reads++;return {ok:true,json:async()=>({cameras})};}
''' + source + r'''
(async()=>{
  const entries = cameras.slice(0,3).map((camera,i)=>({mac_address:camera.mac_address,
    backend:'sony_sdk',transport:'wifi',operational:i===0,characterized:i!==2}));
  const list = document.getElementById('sony-registered-list');
  const states = () => list.children.map(card=>card.querySelector('.sony-registered-state'));
  const labels = () => states().map(field=>field.textContent);
  const expected = ['Registered · ✓ Operational','Registered · Validation required',
    'Registered · Characterization required','Registered · Status unavailable'];
  // Characterization snapshot arrives first.
  updateSonyRegisteredQualification(entries);
  await loadSonyRegistered();
  assert.deepEqual(labels(),expected);
  assert.deepEqual(states().map(field=>field.dataset.kind),['operational','required','required','unknown']);
  // Unknown/failed status clears old evidence without removing cards.
  const firstCard = list.children[0];
  updateSonyRegisteredQualification([]);
  assert.ok(labels().every(label=>label==='Registered · Status unavailable'));
  assert.equal(list.children[0],firstCard);
  // Registry response arrives first; subsequent evidence updates existing DOM.
  await loadSonyRegistered();
  const newCard = list.children[0];
  updateSonyRegisteredQualification(entries);
  assert.deepEqual(labels(),expected);
  assert.equal(list.children[0],newCard);
  // Admission revoked; qualification must not leak between MACs or from USB.
  updateSonyRegisteredQualification([{...entries[0],operational:false},
    {...entries[1],operational:true,transport:'usb'}]);
  assert.equal(labels()[0],'Registered · Validation required');
  assert.equal(labels()[1],'Registered · Status unavailable');
  assert.equal(reads,2);
})().catch(error=>{console.error(error);process.exitCode=1;});
'''
    subprocess.run([node, '-e', script], check=True, capture_output=True, text=True, timeout=10)


def test_status_uses_runtime_timestamp_and_never_stale_other_camera():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js unavailable')
    source = 'function renderSonyCameraStatus' + JS.split('function renderSonyCameraStatus', 1)[1].split('async function refreshSonyDeviceStatus', 1)[0]
    source += 'function formatCameraObservedUtc' + JS.split('function formatCameraObservedUtc', 1)[1].split('function renderUsbCameraInfo', 1)[0]
    script = r'''
const assert = require('node:assert/strict');
const fields = {};
const column = {dataset:{}, querySelector:s=>fields[s] ||= {dataset:{},textContent:''},querySelectorAll:()=>[]};
function renderRigEclipseSettings(column, rows, stale) {column.lastRendered={rows,stale};}
const document={getElementById:()=>column};
const rigDevicesState={rigs:[{rig_id:1,devices:{camera:{backend:'sony_sdk',mac_address:'02:00:00:00:00:01'}}}]};
function renderRigCameraBattery(el,value){el.textContent=value;}
function renderRigCameraStorage(column,info){column.cardStatus=info?.card_status;}
function renderRigCameraTimeSync(column,info){column.timeStatus=info;}
''' + source + r'''
const observed={mac_address:'02:00:00:00:00:01',state:'READY',information_stale:false,ip_address:'192.0.2.1',observed_at_utc:'2026-12-15T23:13:44.281178+00:00',power:{external_power:'usb'},memory_card:'present',time_sync:{status:'verified',timezone_verified:true}};
function info(view, settings) {
  return {sony:view,battery:45,camera_display:{transport:'Wi-Fi',connection_status:view.state,
    manufacturer:'Sony',model:'ILCE-7M5',ip_address:view.ip_address,power_source:'USB',
    observed_at_utc:view.observed_at_utc,battery:45,settings,storage_info:{card_status:view.memory_card},time_sync:view.time_sync}};
}
renderSonyCameraStatus(1,info(observed));
assert.equal(fields['.cam-rig-last-read'].textContent,'2026-12-15 23:13:44 UTC');
assert.equal(fields['.cam-rig-ip'].textContent,'192.0.2.1');
assert.equal(column.cardStatus,'present');
assert.equal(column.timeStatus.status,'verified');
const settings=[{name:'ShutterType',actual:'Electronic',target:'Electronic',status:'compliant'}];
renderSonyCameraStatus(1,{...info(observed,settings),diagnostic_ready:true,production_ready:false});
const button=fields['[onclick^="testRigCameraPhoto"]'];
assert.equal(button.disabled,false);
renderSonyCameraStatus(1,{sony:{...observed,state:'RECOVERING',information_stale:true},diagnostic_ready:false});
assert.equal(button.disabled,true);
assert.equal(fields['.sony-apply-settings'].disabled,true);
assert.equal(fields['.cam-rig-sync'].disabled,true);
assert.equal(fields['.cam-rig-last-read'].textContent,'2026-12-15 23:13:44 UTC (stale)');
assert.equal(fields['.cam-rig-ip'].textContent,'192.0.2.1');
assert.equal(fields['.cam-rig-battery'].textContent,45);
assert.deepEqual(column.lastRendered,{rows:settings,stale:true});
assert.equal(column.cardStatus,undefined);
renderSonyCameraStatus(1,{sony:{...observed,state:'UNAVAILABLE',information_stale:true,observed_at_utc:'2026-12-15T23:14:00Z'},diagnostic_ready:true});
assert.equal(button.disabled,true);
assert.equal(fields['.cam-rig-last-read'].textContent,'2026-12-15 23:13:44 UTC (stale)');
assert.deepEqual(column.lastRendered,{rows:settings,stale:true});
assert.equal(column.cardStatus,undefined);
renderSonyCameraStatus(1,null);
assert.equal(fields['.cam-rig-last-read'].textContent,'2026-12-15 23:13:44 UTC (stale)');

renderSonyCameraStatus(1,{sony:{...observed,mac_address:'02:00:00:00:00:02'},battery:45});
assert.equal(fields['.cam-rig-last-read'].textContent,'—');
assert.equal(fields['.cam-rig-ip'].textContent,'Unknown');
assert.equal(column.timeStatus,undefined);
assert.deepEqual(column.lastRendered,{rows:undefined,stale:true});
renderSonyCameraStatus(1,info({...observed,observed_at_utc:null}));
assert.equal(fields['.cam-rig-last-read'].textContent,'—');
'''
    subprocess.run([node, '-e', script], check=True, capture_output=True, text=True, timeout=10)


def test_camera_settings_render_backend_compliance_and_manual_warning():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node.js unavailable')
    from backend.camera_info_contract import settings_rows
    import json
    source = 'function renderRigEclipseSettings' + JS.split('function renderRigEclipseSettings', 1)[1].split('async function runRigCameraMaintenance', 1)[0]
    schema_json = json.dumps(settings_rows())
    script = 'const schema = ' + schema_json + ';\n' + r'''
const assert = require('node:assert/strict');
function element() {return {children:[],textContent:'',className:'',append(...v){this.children.push(...v)},replaceChildren(){this.children=[]},setAttribute(){}}}
const list=element();
const column={querySelector:()=>list};
const document={createElement:()=>element(),getElementById:()=>({textContent:JSON.stringify(schema)})};
function projection(rows) { return schema.map(row => ({...row,...rows.find(value=>value.name===row.name)})); }
''' + source + r'''
renderRigEclipseSettings(column,projection([
  {name:'ExposureProgramMode',label:'Exposure mode',actual:'SDK value 2',target:'M (manual)',status:'manual'},
  ...['IsoSensitivity','FNumber','ShutterSpeed','DriveMode'].map(name=>({name,label:name,actual:'1',target:'1',status:'compliant'})),
  {name:'FuturePhaseSetting',label:'Future phase setting',actual:'1',target:'Per phase',status:'phase'}
]));
assert.equal(list.children.length,11);
assert.deepEqual(list.children[0].children.slice(0,3).map(x=>x.textContent),['Exposure mode','SDK value 2','M (manual)']);
assert.deepEqual(list.children[0].children[3].children.map(x=>x.textContent),['⚠','Set manually on camera']);
const settings=[{name:'ShutterType',label:'Shutter',actual:'Electronic',target:'Electronic',status:'compliant'}];
renderRigEclipseSettings(column,projection(settings));
assert.equal(list.children.length,11);
const stableRow=list.children[1];
renderRigEclipseSettings(column,projection(settings));
assert.equal(list.children[1],stableRow);
renderRigEclipseSettings(column,projection(settings),true);
assert.equal(list.children.length,11);
assert.equal(list.children[1].children[1].textContent,'Electronic');
assert.equal(list.children[1].children[3].children[0].textContent,'Stale');
assert.ok(list.children[1].className.includes('sony-setting-stale-row'));
renderRigEclipseSettings(column,null,true);
assert.equal(list.children.length,11);
assert.equal(list.children[1].children[1].textContent,'Unknown');
assert.equal(list.children[1].children[3].children[0].textContent,'?');
'''
    subprocess.run([node, '-e', script], check=True, capture_output=True, text=True, timeout=10)
