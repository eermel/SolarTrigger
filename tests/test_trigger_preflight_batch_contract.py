from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "flask_app" / "app.py").read_text(encoding="utf-8")
JS = (
    ROOT / "flask_app" / "static" / "js" / "solartrigger.js"
).read_text(encoding="utf-8")


def _function_source(name, next_name):
    start = JS.index(f"async function {name}()")
    end = JS.index(f"\nasync function {next_name}()", start)
    return JS[start:end]


def test_batch_preflight_route_checks_gps_before_rig_validation():
    start = APP.index(
        '@app.route("/api/trigger/preflight", methods=["POST"])'
    )
    end = APP.index(
        '@app.route("/api/trigger/start", methods=["POST"])',
        start,
    )
    source = APP[start:end]

    gps = source.index("_validate_sequence_gps_first()")
    rig_ids = source.index('raw_rig_ids = payload.get("rig_ids")')
    run = source.index("_run_trigger_hardware_preflight_batch(")
    tokens = source.index("_issue_trigger_preflight_tokens(")

    assert gps < rig_ids < run < tokens
    assert "Do not issue any token until every RIG has passed" in source


def test_operator_reserves_one_rig_before_preflight_and_commits_afterward():
    source = APP.split("def api_trigger_operator_action(action):", 1)[1].split('@app.route("/api/trigger/preflight"', 1)[0]
    assert source.index('_operator_command(reserve_action') < source.index('_operator_command("check"') < source.index('_run_trigger_hardware_preflight(rig_id, reservation["selected"], reserved=True)') < source.index('_operator_command("commit"')
    assert '_operator_command("release"' in source
    assert "finally:" in source


def test_debug_creates_shared_anchor_once_at_apply():
    source = (ROOT / "backend/trigger_operator.py").read_text()
    assert source.count("generate_debug_now(now)") == 1
    assert 'selected = deepcopy(self._prepared["effective"])' in source


def test_unified_start_uses_one_hardware_preflight_contract_for_all_dates():
    source = JS.split("async function startOperatorRig", 1)[1].split("async function overrideOperatorRig", 1)[0]
    assert "operatorPost('/api/trigger/operator/start'" in source
    assert "/api/trigger/preflight" not in source
    assert "/api/trigger/dryrun" not in JS


def test_debug_backend_carries_preflight_token_into_start_selection():
    start = APP.index(
        '@app.route("/api/trigger/debug", methods=["POST"])'
    )
    end = APP.index("\n@app.route(", start + 1)
    source = APP[start:end]

    assert '"preflight_token": payload.get("preflight_token")' in source
    assert "_start_trigger_with_hardware_preflight(" in source
