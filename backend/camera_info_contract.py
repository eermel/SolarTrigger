"""Read-only Camera tab projection shared by USB and SDK camera adapters.

This is presentation data, not evidence for admission, timing or SET commands.
Keep the adapters' original snapshots intact for existing runtime/API callers.
"""

# Stable order, including properties not exposed by every adapter. Drive, ISO,
# aperture and exposure speed are intentionally excluded: they vary by phase.
PARAMETERS = (
    ('ExposureProgramMode', 'Exposure mode'),
    ('ShutterType', 'Shutter'),
    ('TimeShiftShooting', 'Pre-shoot'),
    ('FileType', 'File format'),
    ('RAW_FileCompressionType', 'RAW quality'),
    ('StillImageStoreDestination', 'Save to'),
    ('WhiteBalance', 'White balance'),
    ('LongExposureNR', 'Long exposure NR'),
    ('FocusMode', 'Focus mode'),
    ('AFWithShutter', 'AF with shutter'),
    ('PreAF', 'Pre-AF'),
    ('AutoISO', 'Auto ISO'),
    ('HighISONR', 'High ISO NR'),
    ('RAWResolution', 'RAW resolution'),
)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _value(name, value, *, default=False):
    if value is None or value in ('', '—', 'Not reported', 'Not established', 'Unknown'):
        return 'Not established' if default else 'Unknown'
    # Normalize only unambiguous aliases; never use the display string to
    # compare settings or substitute a value sent to a camera.
    if name == 'ExposureProgramMode' and value in ('M', 'Manual', 'M (manual)'):
        return 'M (manual)'
    if name == 'FocusMode' and value in ('Manual', 'Manual Focus', 'MF'):
        return 'MF'
    if name == 'StillImageStoreDestination' and value == 'card+sdram':
        return 'Memory card + SDRAM'
    return str(value)


def settings_rows(rows=None):
    """Project authoritative adapter status onto a fixed, ordered schema."""
    by_name = {
        r['name']: r for r in rows
        if isinstance(r, dict) and isinstance(r.get('name'), str)
    } if isinstance(rows, list) else {}
    result = []
    for name, label in PARAMETERS:
        row = by_name.get(name, {})
        status = row.get('status')
        if status not in ('compliant', 'manual', 'adjustable', 'unknown'):
            status = 'unknown'
        actual = _value(name, row.get('actual'))
        target = _value(name, row.get('target'), default=True)
        if actual == 'Unknown' or target == 'Not established':
            status = 'unknown'
        access = row.get('access')
        if access not in ('Remote', 'Manual / read only', 'Manual / SET not proven', 'Manual'):
            access = 'Unknown'
        result.append(dict(name=name, label=label, actual=actual, target=target,
                           status=status, access=access))
    return result


def with_camera_display(info, binding):
    """Add the same fields to both Read information and maintenance readback."""
    if not isinstance(info, dict):
        return info
    binding = _mapping(binding)
    wifi = str(binding.get('backend', '')).strip().lower() == 'sony_sdk'
    sony = _mapping(info.get('sony')) if wifi else {}
    rows = info.get('eclipse_settings')
    stale = wifi and (sony.get('state') != 'READY' or sony.get('information_stale') is not False)
    if stale:
        rows = None
    if wifi:
        storage = {'card_status': sony.get('memory_card')} if not stale else None
        time_sync = sony.get('time_sync')
        state = sony.get('state') or 'Unknown'
        if sony.get('error'):
            state += ' · ' + str(sony['error'])
    else:
        storage = info.get('storage_info')
        time_sync = info.get('time_sync')
        # A successful USB read is not a timing/production qualification.
        state = 'CONNECTED' if info.get('model') else 'Unknown'
    source = _mapping(sony.get('power')).get('external_power')
    power_source = 'USB' if source == 'usb' else 'Battery' if source == 'battery' else 'Unknown'
    display = dict(
        transport='Wi-Fi' if wifi else 'USB',
        connection_status=state,
        ip_address=(sony.get('ip_address') or 'Unknown') if wifi else 'N/A',
        power_source=power_source,
        manufacturer=(info.get('manufacturer') or info.get('vendor') or info.get('brand') or
                      binding.get('manufacturer') or binding.get('vendor') or binding.get('brand') or
                      _mapping(sony.get('profile')).get('manufacturer') or 'Unknown'),
        model=info.get('model') or binding.get('model') or 'Unknown',
        battery=info.get('battery'),
        storage_info=storage,
        time_sync=time_sync,
        observed_at_utc=sony.get('observed_at_utc') if wifi else info.get('observed_at_utc'),
        settings=settings_rows(rows),
        settings_available=isinstance(rows, list) and bool(rows),
    )
    return {**info, 'camera_display': display}
