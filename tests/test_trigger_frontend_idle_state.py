from tests.frontend_source import frontend_source


def test_start_lock_uses_per_rig_authoritative_running_state():
    source = frontend_source()
    assert "Boolean(reservation || observed.running)" in source
    assert "!operatorCanStart() || running || pending || stopPending" in source
    assert "stop.disabled = stopPending;" in source


def test_trigger_phase_event_synchronizes_running_state():
    handler = frontend_source().split("socket.on('trigger_phase', d => {", 1)[1].split("\n});", 1)[0]
    assert "const nextPhase = d.phase || 'idle';" in handler
    assert "phase: nextPhase" in handler
    assert "running: nextPhase !== 'idle'" in handler
