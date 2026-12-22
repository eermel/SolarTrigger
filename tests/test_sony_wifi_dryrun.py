from tools.sony_wifi_dryrun import read_ready_sony


def test_preflight_retries_only_busy_status_and_never_sends_capture():
    class Client:
        def __init__(self, states):
            self.states = iter(states)
            self.calls = []

        def call(self, operation):
            self.calls.append(operation)
            state = next(self.states)
            return {'cameras': [{'rig_id': 1, 'info': {'diagnostic_ready': state == 'READY',
                                                       'sony': {'state': state}}}]}

    for states, expected, delays in [
        (['BUSY', 'BUSY', 'READY'], 'READY', 2),
        (['OFFLINE'], 'OFFLINE', 0),
        (['BUSY'] * 5, 'BUSY', 4),
        (['BUSY', 'UNAVAILABLE'], 'UNAVAILABLE', 1),
    ]:
        client = Client(states)
        sleeps = []
        assert read_ready_sony(client, 1, sleep=sleeps.append)['sony']['state'] == expected
        assert client.calls == ['sony.status'] * len(states)
        assert sleeps == [.20] * delays


def test_endurance_extends_both_partial_phases_without_extending_totality():
    from datetime import datetime, timezone, timedelta
    from backend.timeline import build_timeline
    from tools.sony_wifi_dryrun import build_test_scenario
    now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
    short = build_timeline(build_test_scenario(now, [1], 0))
    long = build_timeline(build_test_scenario(now, [1], 60))
    hour = timedelta(hours=1)
    assert long["TSTART"] == short["TSTART"]
    assert long["C1"] == short["C1"]
    assert long["C2"] == short["C2"] + hour
    assert long["C3"] == short["C3"] + hour
    assert long["C4"] == short["C4"] + 2*hour
    assert long["TEND"] == short["TEND"] + 2*hour
    assert long["C3"] - long["C2"] == short["C3"] - short["C2"]


def test_multirig_scenario_reserves_startup_time_and_refuses_utc_rollover():
    from datetime import datetime, timezone, timedelta
    import pytest
    from backend.timeline import build_timeline
    from tools.sony_wifi_dryrun import build_test_scenario
    now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
    short = build_timeline(build_test_scenario(now, [1], 0))
    multi = build_timeline(build_test_scenario(now, [1, 2, 3, 4], 0))
    assert multi["TSTART"] == short["TSTART"] + timedelta(seconds=120)
    with pytest.raises(ValueError, match="UTC day"):
        build_test_scenario(now.replace(hour=22), [1, 2], 60)


def test_multirig_start_passes_shared_inputs_only_to_selected_rigs():
    from datetime import datetime, timezone, timedelta
    from tools.sony_wifi_dryrun import start_selected_rigs
    now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
    calls = []

    class Client:
        def call(self, operation, payload, **kwargs):
            calls.append((operation, payload, kwargs))
            return True

    selected = {"circumstances_file": "debug_sony_test.json", "photo_file": "photo.json",
                "exposure_opt_file": "expo.json"}
    assert start_selected_rigs(Client(), [1, 3], selected,
                               start_deadline=now+timedelta(minutes=3), now=lambda: now) == [1, 3]
    assert calls == [
        ("trigger.start", {"rig_id": rig_id, "dry_run": True, "selected": selected}, {"timeout": 60})
        for rig_id in [1, 3]
    ]


def test_multirig_rejected_or_unknown_start_does_not_launch_other_rigs():
    from datetime import datetime, timezone, timedelta
    import pytest
    from backend.runtime_rpc import RuntimeOutcomeUnknownError
    from tools.sony_wifi_dryrun import start_selected_rigs
    now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
    for result in (False, RuntimeOutcomeUnknownError("lost response", request_id="x", operation="trigger.start")):
        calls = []

        class Client:
            def call(self, operation, payload, **kwargs):
                calls.append(payload["rig_id"])
                if len(calls) == 1:
                    return True
                if isinstance(result, Exception):
                    raise result
                return result

        with pytest.raises(RuntimeError, match=r"already confirmed: \[1\]"):
            start_selected_rigs(Client(), [1, 2, 3], {},
                                start_deadline=now+timedelta(minutes=4), now=lambda: now)
        assert calls == [1, 2]


def test_multirig_start_does_not_admit_after_deadline_reservation():
    from datetime import datetime, timezone, timedelta
    import pytest
    from tools.sony_wifi_dryrun import start_selected_rigs
    now = datetime(2026, 12, 22, 10, tzinfo=timezone.utc)
    with pytest.raises(RuntimeError, match="Too late"):
        start_selected_rigs(None, [1], {}, start_deadline=now+timedelta(seconds=30),
                            now=lambda: now)
