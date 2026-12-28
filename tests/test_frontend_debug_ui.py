from pathlib import Path
import re

from tests.frontend_source import frontend_source


ROOT = Path(__file__).resolve().parents[1]
INDEX = frontend_source()
HTML = (
    ROOT / "flask_app" / "templates" / "index.html"
).read_text(encoding="utf-8")
CSS = (
    ROOT / "flask_app" / "static" / "css" / "solartrigger.css"
).read_text(encoding="utf-8")
APP = (
    ROOT / "flask_app" / "app.py"
).read_text(encoding="utf-8")


def _panel(panel_id):
    start = HTML.index(f'<div class="page" id="{panel_id}">')
    end = HTML.index('</div><!-- /', start)
    return HTML[start:end]


def test_debug_tab_and_panel_are_removed_from_ui():
    assert 'id="debug-tab"' not in HTML
    assert '<span>DEBUG</span>' not in HTML
    assert 'id="debug-panel"' not in HTML
    assert 'onclick="showTab(10)"' not in HTML


def test_trigger_contains_mode_apply_and_clean():
    trigger = _panel("page-4")
    for mode in ("debug", "dry-run", "d-day"):
        assert f'value="{mode}"' in trigger
    assert 'onclick="applyTriggerConfiguration()"' in trigger
    assert 'onclick="cleanOperatorTriggerFiles()"' in trigger
    for old in ("btn-debug", "btn-dryrun", "btn-start", "btn-stop", "btn-totality-only"):
        assert f'id="{old}"' not in trigger


def test_prepare_controls_follow_inputs_and_precede_rig_commands():
    trigger = _panel("page-4")
    assert trigger.index('class="trigger-file-grid"') < trigger.index('class="trigger-prepare-row"') < trigger.index('id="trigger-rig-overview"')
    assert ".trigger-prepare-row { display: grid;" in CSS


def test_removed_debug_panel_has_no_duplicate_controls():
    for identifier in (
        "debug-circumstances-select",
        "debug-photo-select",
        "debug-exposure-opt-select",
        "debug-contacts",
        "debug-target-label",
        "debug-log-title",
        "log-container-debug",
        "btn-debug-start",
        "btn-debug-totality-only",
        "btn-debug-stop",
    ):
        assert f'id="{identifier}"' not in HTML


def test_debug_clean_button_keeps_secondary_style():
    trigger = _panel("page-4")
    clean_match = re.search(
        r'<button[^>]*class="([^"]*)"[^>]*id="btn-debug-clean"',
        trigger,
        re.DOTALL,
    )
    assert clean_match
    assert "btn-secondary" in clean_match.group(1)


def test_apply_is_a_preparation_only_request():
    source = INDEX.split("async function applyTriggerConfiguration()", 1)[1].split("async function startOperatorRig", 1)[0]
    assert "operatorPost('/api/trigger/operator/apply', operatorSelection())" in source
    assert "/api/trigger/operator/start" not in source


def test_debug_clean_endpoint_only_targets_generated_debug_files():
    route_start = APP.index(
        '@app.route("/api/trigger/debug/clean", methods=["POST"])'
    )
    route_end = APP.index(
        '@app.route("/api/trigger/debug", methods=["POST"])',
        route_start,
    )
    source = APP[route_start:route_end]

    assert '_operator_command("clean")' in source
    backend = (ROOT / "backend/trigger_operator.py").read_text()
    assert '"debug_rig_*.json"' in backend
    assert 'glob("*.json")' not in backend
    assert "path.is_symlink()" in backend
    assert 'data.get("_comment")' in backend


def test_debug_navigation_is_removed():
    show_start = INDEX.index("function showTab(n)")
    show_end = INDEX.index("\n}\n", show_start) + 2
    show_tab = INDEX[show_start:show_end]

    assert "'debug-panel'" not in show_tab
    assert "n === 10" not in show_tab


def test_debug_log_uses_same_visual_container_as_other_logs():
    assert re.search(
        r"#log-container-trigger,\s*"
        r"#log-container-debug,\s*"
        r"#camera-add-log,",
        CSS,
    )


def test_timeline_displays_whole_seconds():
    assert "date.toISOString().slice(11, 19)" in INDEX
    assert "hourCycle: 'h23'" in INDEX


def test_timeline_labels_cannot_wrap():
    block = CSS.split(".eclipse-event-label {", 1)[1].split("}", 1)[0]
    assert "white-space: nowrap" in block


def test_single_timeline_has_no_debug_mirror():
    assert "installDebugUiMirror" not in INDEX
    assert "syncDebugCircumstances" not in INDEX
    assert HTML.count('id="trigger-contacts"') == 1


def test_stop_remains_available_during_pending_start():
    assert "stop.disabled = stopPending;" in INDEX
    assert "operatorPendingStops.has(rigId)" in INDEX


def test_debug_uses_single_rig_scoped_log_view():
    assert "syncDebugLog" not in INDEX
    assert HTML.count('id="log-container-trigger"') == 1
    assert "if (rigId !== selectedTriggerRigId) return;" in INDEX


def test_trigger_logs_preserve_manual_scroll_position():
    assert "function _logNearBottom(container, thresholdPx = 2)" in INDEX
    append = INDEX.split("function appendTriggerRigLog(entry)", 1)[1].split("\n}\n", 1)[0]
    assert "const view = _captureLogView(container);" in append
    assert "_restoreLogView(container, view);" in append


def test_applied_inputs_are_restored_from_runtime():
    source = INDEX.split("function restoreOperatorSelection()", 1)[1].split("function triggerSelectionChanged()", 1)[0]
    assert "operatorStatus?.prepared" in source
    assert "photo_file: 'trigger-photo-select'" in source
    assert "exposure_opt_file: 'trigger-exposure-opt-select'" in source
    assert "prepared.selected[field]" in source


def test_reconnect_restores_runtime_inputs_and_rig_devices():
    assert "if (data.prepared?.id !== operatorRestoredId) restoreOperatorSelection();" in INDEX
    assert "await loadRigDevices();" in INDEX
    assert "fetch('/api/trigger/operator'" in INDEX


def test_system_tab_uses_settings_icon_and_hides_empty_release_prompt():
    system_start = HTML.index('id="add-camera-tab"')
    system_start = HTML.rfind("<button", 0, system_start)
    system_end = HTML.index("</button>", system_start)
    system_button = HTML[system_start:system_end]

    assert '<circle cx="12" cy="12" r="3"/>' in system_button
    assert "M20 13v6H3V7" not in system_button

    assert "Select an offline release ZIP." not in HTML
    assert '<div id="solartrigger-update-status"></div>' in HTML
    assert "#solartrigger-update-status:empty" in CSS


def test_camera_buttons_match_trigger_start_height():
    large_start = CSS.index("#btn-focuser-home,")
    large_end = CSS.index("}", large_start)
    large_controls = CSS[large_start:large_end]

    assert ".cam-rig-button" not in large_controls

    cam_start = CSS.index(".cam-rig-button {")
    cam_end = CSS.index("}", cam_start)
    cam_button = CSS[cam_start:cam_end]

    trigger_start = CSS.index(".trigger-action-stack > .trigger-action-button,")
    trigger_end = CSS.index("}", trigger_start)
    trigger_button = CSS[trigger_start:trigger_end]

    expected = "height: calc(var(--btn-h) * 1.5);"
    expected_min = "min-height: calc(var(--btn-h) * 1.5);"

    assert expected in cam_button
    assert expected_min in cam_button
    assert expected in trigger_button
    assert expected_min in trigger_button


def test_timeline_updates_progress_without_rebuilding_labels():
    source = INDEX.split("function renderOperatorTimeline()", 1)[1].split("function requestConfigFilename(", 1)[0]
    assert "if (root.dataset.timelineKey !== key)" in source
    assert "root.replaceChildren(chart, table)" in source
    assert source.index("root.replaceChildren(chart, table)") < source.index("const now = _nowAdjustedUtcMs()")
    assert "style.clipPath" in source


def test_timeline_uses_runtime_schedule():
    assert "const timeline = prepared?.timeline;" in INDEX
    assert "timeline.windows.map(" in INDEX


def test_timeline_key_rebuilds_only_for_applied_input_or_zone_change():
    assert "const key = prepared.id + '|' + zone + '|' + prepared.valid;" in INDEX


def test_debug_circumstances_embed_authoritative_diamond_duration():
    route_start = APP.index(
        '@app.route("/api/trigger/debug", methods=["POST"])'
    )
    route_end = APP.index(
        '\n@app.route(',
        route_start + 1,
    )
    route = APP[route_start:route_end]

    assert 'debug_photo_setup = json.load(handle)' in route
    assert 'generated["_diamond_ring_duration_s"] = diamond_duration' in route


def test_trigger_timeline_labels_come_from_backend_absolute_times():
    assert "Date.parse(event.utc)" in INDEX
    assert "operatorClockText(event.ms, true)" in INDEX
    assert "timeline.events.map(" in INDEX
