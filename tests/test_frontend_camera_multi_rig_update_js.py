from tests.frontend_source import frontend_source
import re
import shutil
import subprocess
from pathlib import Path


INDEX_HTML = frontend_source()


def _update_rigs_body():
    update_rigs = re.search(
        r"function updateRigs\(rigs\)\s*\{(?P<body>.*?)\n\}"
        r"\s*\n\s*document\.addEventListener",
        INDEX_HTML,
        flags=re.DOTALL,
    )
    assert update_rigs, "updateRigs function is missing"
    return update_rigs.group("body")


def test_update_rigs_hides_inactive_camera_rig_columns():
    body = _update_rigs_body()

    assert re.search(
        r"document\.getElementById\("
        r"`cam-rig-column-\$\{defaultRig\.rig_id\}`\)",
        body,
    )
    assert (
        "const triggerEnabled = "
        "defaultRig.rig_id === 1 || rig.enabled === true"
        in body
    )
    assert re.search(
        r"cameraRigColumn\.classList\.toggle\("
        r"'enabled',\s*triggerEnabled\)",
        body,
    )
    assert re.search(
        r"cameraRigColumn\.hidden\s*=\s*!triggerEnabled",
        body,
    )

def test_update_rigs_does_not_add_camera_polling():
    body = _update_rigs_body()

    assert not re.search(r"\bset(?:Interval|Timeout)\s*\(", body)

def test_camera_selection_is_independent_and_survives_refresh():
    node = shutil.which("node")
    if not node:
        return
    js = (Path(__file__).resolve().parents[1] / "flask_app/static/js/solartrigger.js").read_text()
    selection = js.split("function renderCameraRigSelection()", 1)[1].split("function updateRigs(rigs)", 1)[0]
    source = """
const assert=require('node:assert/strict');
const DEFAULT_RIGS=[1,2,3,4].map(rig_id=>({rig_id}));
const rigDevicesState={rigs:[{rig_id:1},{rig_id:2,enabled:true,name:'Telephoto'},{rig_id:3,enabled:false},{rig_id:4,enabled:true}]};
const elements={};
const document={getElementById:id=>elements[id] ||= {classList:{toggle(k,v){this[k]=v}},setAttribute(k,v){this[k]=v}}};
let selectedCameraRigId=1;
function rigIsOperationallyActive(rig){return rig && (rig.rig_id===1 || rig.enabled===true)}
function firstOperationalRigId(){return rigDevicesState.rigs.find(rigIsOperationallyActive)?.rig_id ?? null}
function renderCameraRigSelection()""" + selection + """
renderCameraRigSelection();
assert.equal(elements['cam-rig-column-1'].hidden,false);
assert.equal(elements['camera-rig-3'].hidden,true);
assert.equal(elements['camera-rig-2'].textContent,'RIG 2 — Telephoto');
selectCameraRig(2);
assert.equal(elements['camera-rig-2']['aria-pressed'],'true');
assert.equal(elements['cam-rig-column-1'].hidden,true);
assert.equal(elements['cam-rig-column-2'].hidden,false);
selectCameraRig(3);
assert.equal(selectedCameraRigId,2);
renderCameraRigSelection();
assert.equal(selectedCameraRigId,2);
rigDevicesState.rigs[1].enabled=false;
renderCameraRigSelection();
assert.equal(selectedCameraRigId,1);
assert.equal(elements['cam-rig-column-2'].hidden,true);
assert.equal(elements['camera-rig-2'].disabled,true);
assert.equal(elements['cam-rig-column-1'].hidden,false);
"""
    subprocess.run([node, "-e", source], check=True, capture_output=True, text=True, timeout=10)
