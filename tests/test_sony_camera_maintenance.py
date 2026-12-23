from datetime import datetime, timezone
import pytest
from backend.sony_camera_maintenance import clock_reference, decorate_info, project_settings
from backend.sony_sdk_client import SonyBridgeError


@pytest.mark.parametrize('day,offset,dst', [(1, 60, False), (7, 120, True)])
def test_clock_reference_paris_standard_area_and_dst(day, offset, dst):
    ref = clock_reference({'synced': True, 'timezone_name': 'Europe/Paris',
                           'utc_offset_minutes': offset},
                          datetime(2026, day, 15, tzinfo=timezone.utc))
    assert ref['area'] == '+0100' and ref['daylight'] is dst
    assert ref['utc_offset_minutes'] == offset


@pytest.mark.parametrize('gps,code', [
    ({'synced': False, 'timezone_name': 'UTC', 'utc_offset_minutes': 0}, 'GPS_SYNC_REQUIRED'),
    ({'synced': True, 'gps_sync_running': True}, 'GPS_SYNC_REQUIRED'),
    ({'synced': True, 'timezone_name': 'Europe/Paris', 'utc_offset_minutes': 0}, 'GPS_TIMEZONE_UNAVAILABLE'),
    ({'synced': True, 'timezone_name': None, 'utc_offset_minutes': 0}, 'GPS_TIMEZONE_UNAVAILABLE'),
])
def test_clock_reference_rejects_unsynchronized_or_inconsistent_clock(gps, code):
    with pytest.raises(SonyBridgeError, match=code):
        clock_reference(gps, datetime(2026, 1, 15, tzinfo=timezone.utc))


def test_camera_settings_are_backend_projected_and_stale_values_hidden():
    raw = project_settings([
        {'name': 'ExposureProgramMode', 'value': 2, 'target': 1, 'readable': True, 'writable': False},
        {'name': 'FocusMode', 'value': 1, 'target': 1, 'readable': True, 'writable': True},
        {'name': 'TimeShiftShooting', 'value': None, 'target': 1, 'readable': False, 'writable': False},
        {'name': 'FNumber', 'value': 800, 'target': None, 'readable': True, 'writable': True},
        {'name': 'PrivateSDKData', 'value': 1, 'target': None, 'readable': True, 'writable': True},
    ])
    assert 'PrivateSDKData' not in raw
    info = {'sony': {'camera_settings': raw, 'state': 'READY', 'information_stale': False}}
    rows = {r['name']: r for r in decorate_info(info, {'focus_mode': 'autofocus'})['eclipse_settings']}
    assert rows['ExposureProgramMode']['status'] == 'manual'
    assert rows['ExposureProgramMode']['access'] == 'Manual / read only'
    assert rows['ExposureProgramMode']['target'] == 'M (manual)'
    assert rows['FocusMode']['status'] == 'compliant' and rows['FocusMode']['target'] == 'MF'
    assert rows['FocusMode']['access'] == 'Manual'
    assert rows['TimeShiftShooting']['status'] == 'unknown'
    assert rows['TimeShiftShooting']['access'] == 'Unknown'
    assert rows['FNumber']['actual'] == 'f/8' and rows['FNumber']['status'] == 'phase'
    assert rows['FNumber']['access'] == 'Remote'
    info['sony']['information_stale'] = True
    assert decorate_info(info, {})['eclipse_settings'] is None


def test_camera_setting_projection_rejects_malformed_values():
    assert project_settings([{'name': 'FocusMode', 'value': True, 'target': 1,
                              'readable': True, 'writable': True}]) is None
