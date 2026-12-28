"""Exercise the production JS with a deterministic DOM, without camera I/O."""
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "flask_app/static/js/solartrigger.js").read_text()


def section(start, end):
    return JS[JS.index(start):JS.index(end, JS.index(start))]


DOM = r"""
const assert = require('node:assert/strict');
class Element {
  constructor() { this.children=[]; this._top=0; this.clientHeight=100; this.clientTop=0; this.hidden=false; this.dataset={}; this.style={}; this.rebuilds=0; this.textContent=''; }
  get scrollHeight() { return this.clientHeight ? this.children.length*20 : 0; }
  get scrollTop() { return this.clientHeight ? Math.min(this._top, Math.max(0,this.scrollHeight-this.clientHeight)) : 0; }
  set scrollTop(value) { if (this.clientHeight) this._top=Math.max(0, Math.min(value, this.scrollHeight-this.clientHeight)); }
  getBoundingClientRect() { const top=this.parent ? this.parent.children.indexOf(this)*20-this.parent.scrollTop : 0; return {top,bottom:top+20}; }
  appendChild(child) { if (child.fragment) { child.children.slice().forEach(c=>this.appendChild(c)); return child; } if (!child.isText) {child.parent=this;this.children.push(child);} return child; }
  replaceChildren(...children) {this.rebuilds++; this.children=[]; this._top=0; children.forEach(c=>this.appendChild(c));}
  set innerHTML(value){this.replaceChildren();}
  get firstChild(){return this.children[0];}
  removeChild(child){this.children.splice(this.children.indexOf(child),1);}
  cloneNode(){const c=new Element(); c.textContent=this.textContent;return c;}
}
const elements={};
const docEvents={};
const document={
  addEventListener:(name,fn)=>docEvents[name]=fn,
  getElementById:id=>elements[id]||null,
  querySelectorAll:selector=>selector.startsWith('#') && !selector.includes(',') ? [elements[selector.slice(1)]].filter(Boolean) : Object.values(elements),
  createElement:()=>new Element(),
  createDocumentFragment:()=>Object.assign(new Element(),{fragment:true}),
  createTextNode:()=>({isText:true})
};
function make(id) { return elements[id]=new Element(); }
function assertTop(c,top){assert.equal(c.scrollTop,top);}
function seed(c,n){for(let i=0;i<n;i++){const e=new Element();e.textContent='line '+i;c.appendChild(e);}}
let selectedTriggerRigId=0, _logPaused=false;
function triggerLogIcon(){return '•';}
"""


class FrontendLogFollowTests(unittest.TestCase):
    def run_js(self, source, scenario, setup=DOM):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node required for frontend behavior tests")
        run = subprocess.run([node, "-"], input=setup + source + scenario,
                             text=True, capture_output=True, timeout=15)
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_streamed_logs_follow_only_at_tail_and_survive_eviction(self):
        self.run_js(
            section("const logScrollViews =", "function renderTriggerRigSelection()") +
            section("function appendLog(", "let _logPaused = false;"),
            r"""
for(const source of ['gps_sync','calculator','exposure_opt','']) {
  const c=make(source?'log-container-'+source:'log-container');
  seed(c,600);c.scrollTop=c.scrollHeight;
  appendLog('new','info',source);
  assertTop(c,c.scrollHeight-c.clientHeight);
  c.scrollTop=500;
  appendLog('another','info',source);
  assertTop(c,480); // surviving line stays in view after oldest-line eviction
  c.scrollTop=c.scrollHeight-102; // 2 px rounding tolerance
  appendLog('tail','info',source);
  assertTop(c,c.scrollHeight-c.clientHeight);
  c.scrollTop=c.scrollHeight-120; // deliberately scrolled up
  appendLog('paused','info',source);
  assertTop(c,c.scrollHeight-140);
}
const c=make('calc-log'); seed(c,20);
c.scrollTop=100; appendCalcLog('new');assertTop(c,100);
c.scrollTop=c.scrollHeight;appendCalcLog('tail');assertTop(c,c.scrollHeight-c.clientHeight);
""")

    def test_rig_selection_poll_preserves_independent_scroll_positions(self):
        self.run_js(
            section("const triggerLogEntries =", "function renderTriggerRigSelection()"),
            r"""
const c=make('log-container-trigger');
make('trigger-log-title');
for(let rig=0;rig<=2;rig++) for(let i=0;i<30;i++)
  appendTriggerRigLog({rig_id:rig,text:'rig'+rig+' '+i,timestamp:String(i)});
assertTop(c,500);
c.scrollTop=120;const rebuilds=c.rebuilds;
for(let i=0;i<10;i++)renderTriggerLog();
assert.equal(c.rebuilds,rebuilds);
appendTriggerRigLog({rig_id:0,text:'new general'});assertTop(c,120);
selectedTriggerRigId=1;renderTriggerLog();assertTop(c,500);
c.scrollTop=200;
selectedTriggerRigId=2;renderTriggerLog();assertTop(c,500);
selectedTriggerRigId=0;renderTriggerLog();assertTop(c,120);
selectedTriggerRigId=1;renderTriggerLog();assertTop(c,200);
renderTriggerLog(true);assertTop(c,200);
c.scrollTop=c.scrollHeight;appendTriggerRigLog({rig_id:1,text:'new rig'});assertTop(c,c.scrollHeight-c.clientHeight);
""")

    def test_runtime_audio_routes_to_general_live_and_history(self):
        self.run_js(
            section("const triggerLogEntries =", "function renderTriggerRigSelection()") +
            section("socket.on('log_line'", "// FOCUSER UI START"),
            r"""
const c=make('log-container-trigger');
const audio={source:'audio',text:'TRIGGER_AUDIO human_wav/totality.wav',level:'info',timestamp:'12:00:00'};
const general={source:'trigger',text:'Applied DEBUG configuration'};
const rig={source:'trigger',rig_id:1,text:'PHOTO frames=3'};
const warning={source:'audio',rig_id:1,text:'WARNING audio playback failed',level:'warning'};
const other={source:'runtime',text:'SET camera shutter'};
handlers.log_line(general);
handlers.log_line(audio);
handlers.log_line(rig);
handlers.log_line(warning);
handlers.log_line(other);
assert.deepEqual(triggerLogEntries[0],[general,audio,warning]);
assert.deepEqual(triggerLogEntries[1],[rig]);
assert.deepEqual(ordinary,[other.text]);
assert.equal(c.children[1].className,'log-line audio');
assert.match(c.children[1].textContent,/GENERAL.*TRIGGER_AUDIO/);
assert.equal(c.children[2].className,'log-line warning');
selectedTriggerRigId=1;renderTriggerLog();
handlers.log_line({...audio,text:'TRIGGER_AUDIO filter_on.wav'});
assert.equal(c.children.length,1);
assert.match(c.children[0].textContent,/RIG1.*PHOTO/);
handlers.log_history([general,audio,rig,warning,other]);
assert.deepEqual(triggerLogEntries[0],[general,audio,warning]);
assert.deepEqual(triggerLogEntries[1],[rig]);
selectedTriggerRigId=0;renderTriggerLog();
assert.equal(c.children.length,3);
assert.equal(c.children[1].className,'log-line audio');
""", setup=DOM + r"""
const handlers={};
const socket={on:(name,fn)=>handlers[name]=fn};
const ordinary=[];
function appendLog(text){ordinary.push(text);}
function appendCalcLog(){}
""")

    def test_system_snapshot_preserves_position_and_avoids_unchanged_rebuild(self):
        self.run_js(
            section("const logScrollViews =", "function renderTriggerRigSelection()") +
            section("const cameraAddLogState =", "let cameraCharacterizationQuestion"),
            r"""
const c=make('camera-add-log');
const lines=Array.from({length:30},(_,i)=>'line '+i);
updateCameraAddLog('characterization',lines);assertTop(c,c.scrollHeight-c.clientHeight);
c.scrollTop=200;const rebuilds=c.rebuilds;
updateCameraAddLog('characterization',lines);assert.equal(c.rebuilds,rebuilds);assertTop(c,200);
updateCameraAddLog('characterization',[...lines,'new']);assertTop(c,200);
updateCameraAddLog('characterization',['insert before',...lines,'new']);assertTop(c,220);
c.scrollTop=c.scrollHeight;updateCameraAddLog('characterization',[...lines,'new','newer']);assertTop(c,c.scrollHeight-c.clientHeight);
""")

    def test_exposure_preview_and_hidden_log_preserve_view(self):
        self.run_js(
            section("const logScrollViews =", "function renderTriggerRigSelection()") +
            section("function _exposureOptLogContainer()", "function _exposureOptFormat("),
            r"""
const c=make('log-container-exposure_opt');seed(c,30);
c.scrollTop=100;_exposureOptAddLine('first');_exposureOptSeparator();assertTop(c,100);
_captureLogView(c);c.clientHeight=0;_exposureOptAddLine('hidden');
c.clientHeight=100;_restoreVisibleLogViews();assertTop(c,100);
c.scrollTop=c.scrollHeight;_captureLogView(c);c.clientHeight=0;
_exposureOptAddLine('hidden at tail');_exposureOptSeparator();
c.clientHeight=100;_restoreVisibleLogViews();assertTop(c,c.scrollHeight-c.clientHeight);
""")

    def test_contextual_button_and_forced_reference_are_distinct(self):
        setup = r"""
const assert=require('node:assert/strict');
let cameraCharacterizationRunning=false,cameraCharacterizationStarting=false,cameraValidationStarting=false;
const window={cameraValidationRunning:false};
const option={dataset:{},disabled:false};
const select={value:'sony:1',selectedOptions:[option]};
const button={}, force={}, advanced={value:'sony:1',selectedOptions:[option]};
const document={getElementById:id=>({'camera-characterization-select':select,
'camera-characterization-start':button,'camera-recharacterization-select':advanced,
'camera-recharacterization-start':force})[id]};
const calls=[];
async function startCameraCharacterizationAction(action,camera){calls.push([action,camera]);}
async function cancelCameraQualification(){calls.push(['cancel']);}
let confirm=true;
async function confirmTriggerCommand(){return confirm;}
"""
        self.run_js(
            section("function updateCameraReferenceActions()", "function updateAdvancedCharacterizationCandidates(") +
            section("async function startCameraCharacterization()", "async function startCameraCharacterizationAction(") +
            section("async function startCameraRecharacterization()", "async function maintenanceJsonResponse("),
            r"""
(async()=>{
for(const [action,label] of [['start','Characterize & Validate'],['usb-enrich','Discover capabilities'],
['usb-validate','Validate reference'],['validate-reference','Validate reference'],['recharacterize','Re-characterize']]){
  option.dataset.referenceAction=action;updateCameraReferenceActions();assert.equal(button.textContent,label);
}
await startCameraCharacterization();assert.deepEqual(calls.pop(),['default',undefined]);
confirm=false;await startCameraRecharacterization();assert.equal(calls.length,0);
confirm=true;await startCameraRecharacterization();assert.deepEqual(calls.pop(),['recharacterize',advanced]);
cameraCharacterizationRunning=true;updateCameraReferenceActions();assert.equal(button.textContent,'Cancel');assert.equal(force.disabled,true);
await startCameraCharacterization();assert.deepEqual(calls.pop(),['cancel']);
})().catch(err=>{console.error(err);process.exit(1)});
""", setup=setup)
