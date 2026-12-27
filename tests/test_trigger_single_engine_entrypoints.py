import ast
from pathlib import Path

from tests.frontend_source import frontend_source


ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "flask_app" / "app.py").read_text(encoding="utf-8")
HTML = (ROOT / "flask_app" / "templates" / "index.html").read_text(encoding="utf-8")
UI = frontend_source()


def _slice(source, start_marker, end_marker):
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


def test_modes_share_individual_start_button():
    assert 'value="dry-run"' in HTML
    assert 'value="d-day"' in HTML
    assert 'value="debug"' in HTML
    assert "startOperatorRig(rigId)" in UI
    assert "/api/trigger/dryrun" not in UI
    assert "/api/trigger/dryrun" not in APP
    operator = ast.parse((ROOT / "backend/trigger_operator.py").read_text(encoding="utf-8"))
    # All normal operating modes share exactly one engine handoff. Inspect the
    # call structure rather than requiring an obsolete textual signature.
    starts = [
        node for node in ast.walk(operator)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "start"
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "trigger"
        and isinstance(node.func.value.value, ast.Name)
        and node.func.value.value.id == "self"
    ]
    assert len(starts) == 1
    assert starts[0].args == []
    keywords = {kw.arg: kw.value for kw in starts[0].keywords}
    assert set(keywords) == {"rig_id", "selected", "_admission_cancelled"}
    assert all(
        isinstance(keywords[key], ast.Name) and keywords[key].id == name
        for key, name in (
            ("rig_id", "rig_id"),
            ("selected", "selected"),
            ("_admission_cancelled", "cancelled"),
        )
    )


def test_timeline_uses_pi_authoritative_utc_clock():
    block = _slice(UI, "function renderOperatorTimeline()", "function requestConfigFilename(")
    assert "_clockAnchorUtcMs" in block
    assert "_clockAnchorPerfMs" in block
    assert "_nowAdjustedUtcMs()" in block


def test_normal_start_only_prepares_date_then_calls_shared_engine_handoff():
    prepare = _slice(
        APP,
        "def _prepare_trigger_runtime_circumstances",
        "def _start_trigger_with_hardware_preflight",
    )
    route = _slice(
        APP,
        '@app.route("/api/trigger/start"',
        '@app.route("/api/trigger/simulate"',
    )

    assert "generate_dryrun_today(source, now_utc)" in prepare
    assert 'prepared["_generated_utc"] = now_utc.isoformat()' in prepare
    assert 'effective["circumstances_file"] = filename' in prepare
    assert "_prepare_trigger_runtime_circumstances" in route
    assert "_start_trigger_with_hardware_preflight" in route
    assert "dry_run=True" not in route


def test_debug_generates_inputs_then_calls_same_engine_handoff():
    route = _slice(
        APP,
        "def api_trigger_debug():",
        '@app.route("/api/trigger/stop"',
    )

    assert "generate_debug_now(now_utc)" in route
    assert "_start_trigger_with_hardware_preflight(" in route
    assert "_trigger_service.start(" not in route
    assert "dry_run=True" not in route


def test_shared_handoff_is_the_only_hardware_engine_call_for_prepared_inputs():
    helper = _slice(
        APP,
        "def _start_trigger_with_hardware_preflight",
        '@app.route("/api/trigger/preflight"',
    )

    assert "_trigger_service.start(" in helper
    assert "simulate=False" in helper
    assert "dry_run=" not in helper
