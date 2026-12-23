"""Public camera settings projection and synchronized host clock reference."""
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from backend.rig_config import focus_mode
from backend.sony_sdk_client import SonyBridgeError

LABELS = {
    'ExposureProgramMode': 'Exposure mode', 'ShutterType': 'Shutter',
    'TimeShiftShooting': 'Pre-shoot', 'FileType': 'File format',
    'RAW_FileCompressionType': 'RAW quality', 'StillImageStoreDestination': 'Save to',
    'DriveMode': 'Drive mode', 'WhiteBalance': 'White balance',
    'LongExposureNR': 'Long exposure NR', 'FocusMode': 'Focus mode',
    'AFWithShutter': 'AF with shutter', 'PreAF': 'Pre-AF',
    'IsoSensitivity': 'ISO', 'FNumber': 'Aperture', 'ShutterSpeed': 'Exposure',
}
ENUMS = {
    'ShutterType': {2: 'Mechanical', 3: 'Electronic'},
    'TimeShiftShooting': {1: 'Off', 2: 'On'},
    'FileType': {2: 'RAW'},
    'RAW_FileCompressionType': {0: 'Uncompressed', 2: 'Lossless', 5: 'Lossless L'},
    'StillImageStoreDestination': {2: 'Memory card'},
    'DriveMode': {1: 'Single', 0x4030a: 'BRK 3', 0x4030b: 'BRK 5', 0x4031c: 'BRK 7', 0x4030c: 'BRK 9'},
    'FocusMode': {1: 'MF', 2: 'AF-S'},
    'AFWithShutter': {1: 'Off', 2: 'On'},
    'LongExposureNR': {1: 'Off'},
}
PHASE = {'IsoSensitivity', 'FNumber', 'ShutterSpeed'}


def project_settings(raw):
    """Allowlist finite scalar values only; never expose arbitrary SDK data."""
    if not isinstance(raw, list):
        return None
    result = {}
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get('name'), str) or item['name'] not in LABELS:
            continue
        name = item['name']
        if name in result:
            return None
        if type(item.get('readable')) is not bool or type(item.get('writable')) is not bool:
            return None
        value, target = item.get('value'), item.get('target')
        if any(v is not None and (type(v) is not int or not 0 <= v < 2**64) for v in (value, target)):
            return None
        result[name] = dict(value=value if item['readable'] else None, target=target,
                            readable=item['readable'], writable=item['writable'] and item['readable'])
    return result


def _label(name, value, target):
    if value is None:
        return 'Not reported'
    if name == 'ExposureProgramMode' and value == target:
        return 'M (manual)'
    if name == 'WhiteBalance' and value == target:
        return 'Daylight'
    if name == 'PreAF' and value == target:
        return 'Off'
    if name == 'IsoSensitivity':
        return str(value) if 0 < value <= 1024000 else f'SDK value {value}'
    if name == 'FNumber' and 0 < value < 65535:
        return f'f/{value/100:g}'
    if name == 'ShutterSpeed':
        n, d = value >> 16, value & 0xffff
        if n and d:
            return f'{n}/{d} s' if n < d else f'{n/d:g} s'
    return ENUMS.get(name, {}).get(value, f'SDK value {value}')


def decorate_info(info, rig):
    """Backend computes target and compliance, frontend only displays."""
    if not isinstance(info, dict):
        return info
    sony = info.get('sony') or {}
    raw = sony.get('camera_settings')
    if sony.get('information_stale', True) or sony.get('state') != 'READY' or not isinstance(raw, dict):
        info['eclipse_settings'] = None
        return info
    rows = []
    for name, label in LABELS.items():
        prop = raw.get(name, {})
        value, target = prop.get('value'), prop.get('target')
        if name == 'FocusMode':
            target = 2 if focus_mode(rig) == 'autofocus' else 1
        if name in PHASE:
            status = 'phase' if value is not None else 'unknown'
        elif value is None or target is None:
            status = 'unknown'
        elif value == target:
            status = 'compliant'
        elif name == 'FocusMode' or not prop.get('writable'):
            status = 'manual'
        else:
            status = 'adjustable'
        rows.append(dict(name=name, label=label, actual=_label(name, value, target),
                         target='Per phase' if name in PHASE else
                         (_label(name, target, target) if target is not None else 'Not reported'),
                         status=status, access=(
                             'Unknown' if value is None else
                             'Manual' if name == 'FocusMode' else
                             'Remote' if prop.get('writable') else 'Manual / read only')))
    info['eclipse_settings'] = rows
    return info


def clock_reference(gps, now=None):
    """Compute Sony standard area + DST from the synchronized runtime zone."""
    if gps.get('synced') is not True or gps.get('gps_sync_running'):
        raise SonyBridgeError('GPS_SYNC_REQUIRED')
    now = now or datetime.now(timezone.utc)
    name = gps.get('timezone_name')
    try:
        local = now.astimezone(ZoneInfo(name))
        offset = local.utcoffset()
        dst = local.dst() or timedelta(0)
        if dst not in (timedelta(0), timedelta(hours=1)) or offset is None:
            raise ValueError
        if offset.total_seconds() % 60 or type(gps.get('utc_offset_minutes')) is not int:
            raise ValueError
        total = int(offset.total_seconds() // 60)
        if total != gps['utc_offset_minutes']:
            raise ValueError
        standard = total - int(dst.total_seconds() // 60)
        if abs(standard) > 840:
            raise ValueError
        hours, minutes = divmod(abs(standard), 60)
        area = f'{"+" if standard >= 0 else "-"}{hours:02d}{minutes:02d}'
    except (TypeError, ValueError, KeyError, OSError):
        raise SonyBridgeError('GPS_TIMEZONE_UNAVAILABLE') from None
    return dict(area=area, daylight=bool(dst), timezone_name=name, utc_offset_minutes=total)
