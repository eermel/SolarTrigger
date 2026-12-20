import pytest
from backend.runtime_rpc import RuntimeOutcomeUnknownError


def test_rpc_registration_outcome_confirmed_without_reposting(monkeypatch):
    flask = pytest.importorskip('flask')
    if not getattr(flask, '__file__', None):
        pytest.skip('Real Flask required')
    from backend import sony_wifi_routes as routes
    mac = '02:00:00:00:00:01'
    calls = []
    record = {'mac_address': mac, 'registered': True, 'name': 'A'}

    class Runtime:
        def sony_registry_operation(self, operation, payload):
            calls.append(operation)
            if operation == 'register':
                raise RuntimeOutcomeUnknownError('lost response', request_id='r', operation='sony.register')
            return {'cameras': [record]}

    monkeypatch.setattr(routes, 'runtime_client_enabled', lambda: True)
    app = flask.Flask(__name__)
    routes.register_sony_wifi_routes(app, runtime_getter=Runtime, config_loader=lambda: {},
                                    trigger_busy=lambda: False, maintenance_busy=lambda: False)
    response = app.test_client().post('/api/sony-wifi/register', json={
        'mac_address': mac, 'name': 'A', 'username': 'u', 'password': 'p'})
    assert response.status_code == 200
    assert response.get_json() == {'camera': record, 'confirmation': 'registry'}
    assert calls == ['register', 'list']
