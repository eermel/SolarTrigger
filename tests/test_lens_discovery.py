from copy import deepcopy
import time
from types import SimpleNamespace
import pytest

from backend.lens_discovery import (
    project_sony_lens, apply_observations, reset_camera_optics, fresh_sony_lens,
    optics_view, refresh_auto_sony_optics,
)
from backend.camera_worker_runtime import CameraWorkerRuntime

MAC = '02:00:00:00:00:01'
MAC2 = '02:00:00:00:00:02'


def binding(mac=MAC):
    return {'backend': 'sony_sdk', 'transport': 'wifi', 'device_id': 'sony:' + mac,
            'mac_address': mac}


def rig(rig_id=1, mac=MAC, optics=None):
    return {'rig_id': rig_id, 'enabled': True, 'devices': {'camera': binding(mac),
             'mount': {'serial': 'mount'}, 'focuser': {'serial': 'eaf'}},
            'optics': {'focal_length_mm': None} if optics is None else optics}


def prop(name, value=0, text='', **kwargs):
    return {'name': name, 'value': value, 'text': text, 'readable': True, **kwargs}


def properties(value=400000):
    return [prop('LensModelName', text='FE 100-400 GM'),
            prop('ZoomDistance', value, range=[100000, 400000, 1000]),
            prop('FNumber', 560, choices=[450, 560, 800, 65535]),
            prop('FocusMode', 1, 'MF')]


def lens(value=400000):
    return project_sony_lens(properties(value))


def info(mac=MAC, observed=None, stale=False):
    return {'sony': {'mac_address': mac, 'state': 'READY', 'information_stale': stale,
                     'lens': lens() if observed is None else observed}}


def test_sdk_units_and_focus_are_distinct():
    result = lens(317000)
    assert result['focal_length_mm'] == 317
    assert (result['min_focal_length_mm'], result['max_focal_length_mm']) == (100, 400)
    assert result['model'] == 'FE 100-400 GM'
    assert result['aperture'] == 5.6
    assert result['available_apertures'] == [4.5, 5.6, 8]
    assert result['focus_mode'] == 'MF' and result['autofocus_capable'] is None


@pytest.mark.parametrize('bad', [0, -1, 0xffffffff, True, 999, 500000])
def test_bad_focal_is_not_used(bad):
    assert lens(bad)['focal_length_mm'] is None


def test_percent_and_unreadable_are_not_mm():
    props = properties() + [prop('ZoomDistanceUnitSetting', text='percent')]
    assert project_sony_lens(props)['focal_length_mm'] is None
    props = properties()
    props[1]['readable'] = False
    assert project_sony_lens(props)['focal_length_mm'] is None


def test_missing_lens_and_legacy_bridge_are_distinct():
    assert project_sony_lens(None) is None
    missing = project_sony_lens([prop('FocusMode', 1, 'MF'), prop('FNumber', 65535)])
    assert missing['detected'] is False
    assert missing['focal_length_mm'] is None
    assert missing['focus_mode'] == 'MF'
    assert fresh_sony_lens(info(stale=True), MAC) is None
    assert fresh_sony_lens(info(MAC2), MAC) is None


def test_multirig_updates_only_canonical_variable_and_respects_manual():
    a, b = rig(), rig(2, MAC2, {'focal_length_mm': 430, 'focal_length_mode': 'manual'})
    config = {'rigs': [a, b]}
    devices = deepcopy(a['devices'])
    changes = apply_observations(config, {1: (MAC, lens(317000), 10), 2: (MAC2, lens(), 10)}, now=11)
    assert changes == [(1, None, 317)]
    assert a['optics'] == {'focal_length_mm': 317, 'focal_length_source': 'auto'}
    assert b['optics']['focal_length_mm'] == 430
    assert a['devices'] == devices
    assert apply_observations(config, {1: (MAC, lens(317000), 11)}, now=12) == []
    assert apply_observations(config, {1: (MAC, lens(), 0)}, now=20) == []
    assert apply_observations(config, {1: (MAC2, lens(), 20)}, now=21) == []
    assert apply_observations(config, {1: (MAC, lens(), 20)}, now=21) == [(1, 317, 400)]


def test_confirmed_unavailability_clears_auto_but_not_manual_and_reacquires():
    a = rig(optics={'focal_length_mm': 400, 'focal_length_source': 'auto'})
    config = {'rigs': [a]}
    missing = project_sony_lens([])
    assert apply_observations(config, {}, now=1) == []
    assert a['optics']['focal_length_mm'] == 400  # loss of connection does not erase
    assert apply_observations(config, {1: (MAC, missing, 1)}, now=2) == [(1, 400, None)]
    display = optics_view(a, info(observed=missing))
    assert display['mode'] == 'manual' and display['auto_available'] is False
    assert display['preferred_mode'] == 'auto'
    assert apply_observations(config, {1: (MAC, lens(), 2)}, now=3) == [(1, None, 400)]
    a['optics'].update(focal_length_mm=430, focal_length_source='manual', focal_length_mode='manual')
    assert apply_observations(config, {1: (MAC, missing, 3)}, now=4) == []
    assert a['optics']['focal_length_mm'] == 430


def test_rebinding_clears_only_the_auto_value():
    a = rig(optics={'focal_length_mm': 400, 'focal_length_source': 'auto'})
    reset_camera_optics(a, binding(), binding(MAC2))
    assert a['optics']['focal_length_mm'] is None
    a['optics'].update(focal_length_mm=430, focal_length_source='manual')
    reset_camera_optics(a, binding(MAC2), None)
    assert a['optics']['focal_length_mm'] == 430
    assert a['optics']['focal_length_mode'] == 'manual'


def test_explicit_refresh_respects_trigger_and_never_reads_manual_rigs():
    a = rig()
    manual = rig(2, MAC2, {'focal_length_mm': 430, 'focal_length_mode': 'manual',
                          'focal_length_source': 'manual'})
    config = {'rigs': [a, manual]}
    state = {'busy': True}
    saves, reads = [], []

    def read(rig_id, mac, callback, **kwargs):
        reads.append((rig_id, mac))
        return callback(SimpleNamespace(probe_info=lambda: info()))

    runtime = SimpleNamespace(run_sony_optics_read=read,
                              persist_optics_update=lambda _config, persist: persist())

    def refresh():
        return refresh_auto_sony_optics(runtime, load_config=lambda: config,
                                       save_config=lambda c: saves.append(deepcopy(c)),
                                       trigger_busy=lambda: state['busy'])

    assert refresh() == {'results': [], 'errors': [{'rig_id': 1, 'error': 'CAMERA_BUSY'}]}
    assert not saves and not reads
    state['busy'] = False
    result = refresh()
    assert not result['errors'] and result['results'][0]['optics']['focal_length_mm'] == 400
    assert reads == [(1, MAC)] and len(saves) == 1
    assert manual['optics']['focal_length_mm'] == 430
    assert not refresh()['errors'] and len(saves) == 1
    a['optics'].update(focal_length_mm=430, focal_length_mode='manual', focal_length_source='manual')
    assert refresh() == {'results': [], 'errors': []}
    assert len(saves) == 1 and reads == [(1, MAC), (1, MAC)]


def test_explicit_refresh_keeps_auto_preference_and_last_valid_reference_on_failed_read():
    a = rig(optics={'focal_length_mm': 400, 'focal_length_mode': 'auto',
                    'focal_length_source': 'auto'})
    config = {'rigs': [a]}
    observed = [info(stale=True), info(observed={'detected': False, 'focal_length_mm': None}), info()]
    saves = []

    def read(rig_id, mac, callback, **kwargs):
        return callback(SimpleNamespace(probe_info=lambda: observed.pop(0)))

    runtime = SimpleNamespace(run_sony_optics_read=read,
                              persist_optics_update=lambda c, persist: persist())

    def refresh():
        return refresh_auto_sony_optics(runtime, load_config=lambda: config,
                                       save_config=lambda c: saves.append(deepcopy(c)),
                                       trigger_busy=lambda: False)

    assert refresh()['errors'] == [{'rig_id': 1, 'error': 'LENS_INFORMATION_UNAVAILABLE'}]
    assert a['optics']['focal_length_mm'] == 400 and not saves
    assert not refresh()['errors']
    assert a['optics']['focal_length_mm'] is None and a['optics']['focal_length_mode'] == 'auto'
    assert not refresh()['errors']
    assert a['optics']['focal_length_mm'] == 400 and len(saves) == 2


def test_runtime_cache_is_updated_without_worker_reconciliation_or_lease():
    runtime = CameraWorkerRuntime()
    a = rig()
    runtime._config = {'rigs': [deepcopy(a)]}
    runtime._registry[1] = object()
    a['optics']['focal_length_mm'] = 250
    saved = []
    runtime.persist_optics_update({'rigs': [a]}, lambda: saved.append(True))
    assert runtime.get_policy_config_for_rig(1)['optics']['focal_length_mm'] == 250
    runtime._ipc_session_ids.add('lease')
    from backend.generic_worker import BusyDeviceError
    with pytest.raises(BusyDeviceError):
        runtime.persist_optics_update({'rigs': [a]}, lambda: saved.append(False))
    assert saved == [True]


def test_usb_projection_uses_only_explicit_physical_mm(monkeypatch):
    from backend.lens_discovery import project_gphoto_lens
    import backend.camera_auxiliary_capabilities as caps
    items = [{'name': 'lensname', 'value': 'Test lens'},
             {'name': 'focallength', 'value': '317 mm'},
             {'name': 'fnumber', 'value': 'f/5.6'},
             {'name': 'focusmode', 'value': 'Manual'}]
    monkeypatch.setattr(caps, '_walk', lambda _: items)
    result = project_gphoto_lens(None)
    assert result['focal_length_mm'] == 317 and result['aperture'] == 5.6
    items[1]['value'] = '100-400 mm'
    assert project_gphoto_lens(None)['focal_length_mm'] is None
    items[1]['value'] = 317
    assert project_gphoto_lens(None)['focal_length_mm'] is None
    items[1] = {'name': 'focallength35mm', 'value': '600 mm'}
    assert project_gphoto_lens(None)['focal_length_mm'] is None


def test_explicit_usb_read_reuses_canonical_reference_and_respects_trigger():
    from backend.lens_discovery import refresh_usb_optics
    from backend.runtime_interlock import TriggerActiveError
    a = rig(optics={'focal_length_mm': 430})
    a['devices']['camera'] = {'backend': 'gphoto2', 'serial': 'USB'}
    config = {'rigs': [a]}
    result = {'detected': True, 'focal_length_mm': 317}
    calls = []
    worker = SimpleNamespace(read_lens_info=lambda: result)
    runtime = SimpleNamespace(
        reconcile=lambda c: calls.append('reconcile'),
        get_for_rig=lambda _: worker,
        persist_optics_update=lambda c, persist: persist(),
        run_usb_optics_read=lambda fn: fn(),
    )
    kwargs = dict(load_config=lambda: config, save_config=lambda c: calls.append('save'))
    with pytest.raises(TriggerActiveError):
        refresh_usb_optics(runtime, 1, trigger_busy=lambda: True, **kwargs)
    assert calls == []
    view = refresh_usb_optics(runtime, 1, trigger_busy=lambda: False, **kwargs)
    assert view['focal_length_mm'] == 317
    assert a['optics']['focal_length_mm'] == 317
    assert calls == ['reconcile', 'save']
    result['focal_length_mm'] = None
    view = refresh_usb_optics(runtime, 1, trigger_busy=lambda: False, **kwargs)
    assert view['mode'] == 'manual' and a['optics']['focal_length_mm'] is None


def test_mf_with_advertised_af_does_not_mean_manual_lens():
    props = properties()
    props[-1]['choice_texts'] = ['MF', 'AF-S']
    assert project_sony_lens(props)['autofocus_capable'] is True


def test_disabled_bound_rig_can_be_configured_before_enabling():
    a = rig(2, MAC2)
    a["enabled"] = False
    assert apply_observations({"rigs": [a]}, {2: (MAC2, lens(), 1)}, now=2) == [(2, None, 400)]
    assert a["enabled"] is False

def test_explicit_sony_auto_selection_uses_fresh_read_and_manual_fallback():
    from backend.lens_discovery import refresh_sony_optics
    from backend.runtime_interlock import TriggerActiveError
    a = rig(optics={"focal_length_mm": 430, "focal_length_mode": "manual",
                    "focal_length_source": "manual"})
    config = {"rigs": [a, rig(2, MAC2)]}
    before_other = deepcopy(config["rigs"][1])
    before_devices = deepcopy(a["devices"])
    observations = [info(observed=lens(317000)),
                    info(observed={"detected": False, "focal_length_mm": None}),
                    info(stale=True)]
    calls = []
    worker = SimpleNamespace(probe_info=lambda: (calls.append("probe"), observations.pop(0))[1])
    def read(rig_id, mac, callback, **kwargs):
        assert rig_id == 1 and mac == MAC
        return callback(worker)
    runtime = SimpleNamespace(run_sony_optics_read=read,
                              persist_optics_update=lambda c, persist: persist())
    kwargs = dict(load_config=lambda: config, save_config=lambda c: calls.append("save"))
    with pytest.raises(TriggerActiveError):
        refresh_sony_optics(runtime, 1, MAC, trigger_busy=lambda: True, **kwargs)
    assert calls == []
    result = refresh_sony_optics(runtime, 1, MAC, trigger_busy=lambda: False, **kwargs)
    assert result["optics"]["focal_length_mm"] == 317
    assert a["optics"] == {"focal_length_mm": 317, "focal_length_mode": "auto",
                           "focal_length_source": "auto"}
    a["optics"].update(focal_length_mm=430, focal_length_mode="manual", focal_length_source="manual")
    result = refresh_sony_optics(runtime, 1, MAC, trigger_busy=lambda: False, **kwargs)
    assert result["optics"]["status"] == "unavailable"
    assert result["optics"]["mode"] == "manual"
    assert a["optics"]["focal_length_mm"] == 430
    before = deepcopy(config)
    with pytest.raises(RuntimeError, match="Lens information unavailable"):
        refresh_sony_optics(runtime, 1, MAC, trigger_busy=lambda: False, **kwargs)
    assert config == before
    assert calls == ["probe", "save", "probe", "save", "probe"]
    assert a["devices"] == before_devices and config["rigs"][1] == before_other


def test_usb_ptp_numeric_focal_range(monkeypatch):
    from backend.lens_discovery import project_gphoto_lens
    from backend import camera_auxiliary_capabilities as caps
    item = {'name': 'focallength', 'path': '/main/capturesettings/focallength',
            'label_norm': 'focallength', 'widget_type': 3, 'value': 50.0}
    monkeypatch.setattr(caps, '_walk', lambda _: [item])
    assert project_gphoto_lens(None)['focal_length_mm'] == 50
    item['widget_type'] = 1
    assert project_gphoto_lens(None)['focal_length_mm'] is None
