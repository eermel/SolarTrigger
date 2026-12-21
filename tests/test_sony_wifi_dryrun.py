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
