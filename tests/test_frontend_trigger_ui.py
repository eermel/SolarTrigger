import importlib.util
import sys
from pathlib import Path
from types import ModuleType

sys.modules.setdefault("gphoto2", ModuleType("gphoto2"))

if "flask" not in sys.modules and importlib.util.find_spec("flask") is None:
    class Response:
        status_code = 200

        def __init__(self, body):
            self.headers = {}
            if isinstance(body, tuple):
                self.body, self.status_code, self.headers = body
            else:
                self.body = body

        def get_data(self, as_text=False):
            return self.body if as_text else self.body.encode()

    class Client:
        def __init__(self, routes):
            self.routes = routes

        def get(self, path):
            return Response(self.routes[(path, "GET")]())

    class Flask:
        def __init__(self, *_args, **_kwargs):
            self.config = {}
            self.routes = {}

        def route(self, path, methods=None, **_kwargs):
            def register(function):
                for method in methods or ("GET",):
                    self.routes[(path, method)] = function
                return function
            return register

        def test_client(self):
            return Client(self.routes)

    flask_stub = ModuleType("flask")
    flask_stub.Flask = Flask
    flask_stub.jsonify = lambda value: value
    flask_stub.request = object()
    flask_stub.send_from_directory = lambda directory, filename: Response(
        (Path(directory) / filename).read_text(encoding="utf-8")
    )
    sys.modules["flask"] = flask_stub

if (
    "flask_socketio" not in sys.modules
    and importlib.util.find_spec("flask_socketio") is None
):
    class SocketIO:
        def __init__(self, *_args, **_kwargs):
            pass

        def emit(self, *_args, **_kwargs):
            pass

        def on(self, *_args, **_kwargs):
            return lambda function: function

    socketio_stub = ModuleType("flask_socketio")
    socketio_stub.SocketIO = SocketIO
    socketio_stub.emit = lambda *_args, **_kwargs: None
    sys.modules["flask_socketio"] = socketio_stub

import flask_app.app as flask_module


def test_trigger_ui_is_simplified_and_ordered(monkeypatch):
    monkeypatch.setattr(flask_module, "send_from_directory",
        lambda directory, filename: (Path(directory) / filename).read_text(encoding="utf-8"))
    response = flask_module.app.test_client().get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    panel = html.split('<div class="page" id="page-4">', 1)[1].split('</div><!-- /page-4 TRIGGER -->', 1)[0]
    ids = ("trigger-mode-select", "trigger-apply", "btn-debug-clean", "trigger-contacts",
           "trigger-rig-overview", "trigger-stop-all", "trigger-log-title")
    positions = [panel.index(f'id="{identifier}"') for identifier in ids]
    assert positions == sorted(positions)
    for old in ("btn-debug", "btn-start", "btn-stop", "btn-totality-only", "btn-dryrun"):
        assert f'id="{old}"' not in panel

def test_trigger_log_clear_uses_standard_single_panel_button():
    html = (
        Path(__file__).resolve().parents[1]
        / "flask_app"
        / "templates"
        / "index.html"
    ).read_text(encoding="utf-8")

    start = html.index('id="trigger-log-title"')
    end = html.index('id="log-container-trigger"', start)
    trigger_log = html[start:end]

    assert html.count('id="log-container-trigger"') == 1
    assert '<button class="btn btn-secondary"' in trigger_log
    assert 'onclick="clearTriggerRigLog()"' in trigger_log
    assert ">CLEAR</button>" in trigger_log
    assert "cursor:pointer" not in trigger_log



def test_trigger_rig_selector_is_immediately_before_log_section():
    html = (
        Path(__file__).resolve().parents[1]
        / "flask_app"
        / "templates"
        / "index.html"
    ).read_text(encoding="utf-8")

    eclipse_index = html.index('id="trigger-contacts"')
    rig_index = html.index(
        'class="controls-rig-selector" role="group" aria-label="Trigger RIG"',
        eclipse_index,
    )
    log_index = html.index('id="trigger-log-title"', rig_index)

    assert eclipse_index < rig_index < log_index


def test_trigger_active_configuration_has_no_redundant_eclipse_metadata():
    html = (Path(__file__).resolve().parents[1] / "flask_app/templates/index.html").read_text()
    active = html.split('class="card trigger-config-card"', 1)[1].split('class="card trigger-timeline-card"', 1)[0]
    assert "trig-eclipse-type2" not in active
    assert "trig-eclipse-type-gps" not in active


def test_trigger_eclipse_circumstances_shows_type_and_gps_type_same_header():
    html = (
        Path(__file__).resolve().parents[1]
        / "flask_app"
        / "templates"
        / "index.html"
    ).read_text(encoding="utf-8")

    start = html.index("Eclipse circumstances", html.index('id="page-4"'))
    end = html.index('id="trigger-contacts"', start)
    header = html[start:end]

    assert 'id="trig-eclipse-type2"' in header
    assert 'id="trig-eclipse-type-gps"' in header
    assert "GPS position type:" in header
    assert 'id="trigger-eclipse-type"' not in header


def test_trigger_partiality_log_uses_eclipse_moon_icon():
    js = (
        Path(__file__).resolve().parents[1]
        / "flask_app"
        / "static"
        / "js"
        / "solartrigger.js"
    ).read_text(encoding="utf-8")

    start = js.index("function triggerLogIcon(level)")
    end = js.index("\n}", start) + 2
    icon_function = js[start:end]

    assert "orange: '🌙'" in icon_function
    assert "orange: '🌒'" not in icon_function



def test_main_tabs_show_non_blocking_numbered_workflow():
    html = (
        Path(__file__).resolve().parents[1]
        / "flask_app"
        / "templates"
        / "index.html"
    ).read_text(encoding="utf-8")

    expected = (
        ("1", "DEVICES"),
        ("2", "SYNC GPS"),
        ("3", "ECLIPSE"),
        ("4", "PHOTO SETUP"),
        ("5", "EXPO. OPT."),
        ("6", "CAMERA"),
        ("7", "CONTROLS"),
        ("8", "TRIGGER"),
    )

    positions = []

    for number, label in expected:
        marker = (
            f'<i class="workflow-step-number" '
            f'data-step="{number}" aria-hidden="true"></i>'
        )
        assert marker in html
        assert f"<span>{label}</span>" in html
        positions.append(html.index(marker))

    assert positions == sorted(positions)

    # Auxiliary/non-workflow tabs stay unnumbered.
    add_camera_start = html.index('id="add-camera-tab"')
    add_camera_end = html.index("</button>", add_camera_start)
    assert "workflow-step-number" not in html[add_camera_start:add_camera_end]

    assert 'id="sequencer-tab"' not in html


def test_workflow_tabs_have_visual_arrows_only():
    css = (
        Path(__file__).resolve().parents[1]
        / "flask_app"
        / "static"
        / "css"
        / "solartrigger.css"
    ).read_text(encoding="utf-8")

    assert "#tabs .workflow-step-number" in css
    assert "content: attr(data-step);" in css
    assert (
        "#tabs .tab[data-workflow-step]:not([data-workflow-last])::before"
        in css
    )
    assert "content: '→';" in css



def test_trigger_stop_is_graceful_then_explicit_force_stop():
    js = (Path(__file__).resolve().parents[1] / "flask_app/static/js/solartrigger.js").read_text()
    assert "?.phase === 'stopping' && !operatorStatus?.reservations" in js
    assert "operatorPost('/api/trigger/stop', {rig_id: rigId, force})" in js
    assert "■ FORCE STOP" in js
    assert "SIGKILL can interrupt the current atomic PHOTO" in js
    assert "Allow the current atomic PHOTO to finish" in js
