from pathlib import Path

from tests.frontend_source import frontend_source


ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "flask_app" / "app.py").read_text(encoding="utf-8")
UI = frontend_source()


def test_trigger_partial_eclipse_accepts_missing_c2_c3():
    assert 'required = ("TSTART", "C1", "C4", "TEND")' in APP
    assert '(c2 is None) != (c3 is None)' in APP
    assert 'missing.append("C2/C3 pair")' in APP


def test_trigger_partial_circumstances_use_runtime_events():
    assert "timeline.events.map(event => ({...event, ms: Date.parse(event.utc)}))" in UI
    assert "const c1 = events.find(e => e.name === 'C1').ms;" in UI
    assert "const c4 = events.find(e => e.name === 'C4').ms;" in UI


def test_trigger_total_eclipse_shows_runtime_diamond_ring_boundaries():
    backend = (ROOT / "backend/trigger_operator.py").read_text()
    assert '("DR BEFORE", schedule.windows[1].start)' in backend
    assert '("DR AFTER", schedule.windows[3].end)' in backend


def test_trigger_diamond_duration_comes_from_selected_photo_setup():
    backend = (ROOT / "backend/trigger_operator.py").read_text()
    assert "photo = json.loads(photo_raw)" in backend
    assert "display_timeline(generated, photo)" in backend
    assert "timeline, photo, honor_timeline_bounds=" in backend


def test_trigger_dryrun_countdown_uses_rebased_absolute_utc():
    backend = (ROOT / "backend/trigger_operator.py").read_text()
    assert "generate_dryrun_today(generated, now)" in backend
    assert "Date.parse(event.utc)" in UI
    assert "_nowAdjustedUtcMs()" in UI


def test_start_uses_applied_snapshot_not_reloaded_browser_inputs():
    source = UI.split("async function startOperatorRig(rigId)", 1)[1].split("async function overrideOperatorRig", 1)[0]
    assert "operatorStatus.prepared.id" in source
    assert "applied_id: appliedId" in source
    assert "loadTriggerDiamondDuration" not in source


def test_trigger_countdown_timer_prefers_trigger_circumstances():
    assert (
        "const countdownCircumstances = state.triggerCircumstances || state.eclipse;"
        in UI
    )
    assert (
        "if (countdownCircumstances) updateCountdowns(countdownCircumstances);"
        in UI
    )
