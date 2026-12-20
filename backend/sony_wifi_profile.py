"""Per-MAC Wi-Fi characterization, independent of USB model profiles.

The evidence is an SDK callback and idle/card confirmation, not a sensor
exposure timestamp. A candidate is never implicitly a Trigger qualification.
"""
from datetime import datetime, timezone
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import tempfile
import time

from backend.camera_timing_contract import SAFETY_POLICY, budget_ms, validate_timing_contract_v3
from backend.runtime_paths import CAMERA_PROFILE_DIR
from backend.sony_sdk_client import normalize_mac, SonyBridgeError

DIRECTORY = CAMERA_PROFILE_DIR / 'sony_wifi'


def shutter_code(value):
    fraction = Fraction(str(value))
    if not 0 < fraction <= 30 or fraction.numerator > 65535 or fraction.denominator > 65535:
        raise ValueError('Unsupported finite shutter speed')
    return (fraction.numerator << 16) | fraction.denominator


def exposure_seconds(code):
    if type(code) is not int or not 0 < code <= 0xffffffff or not code >> 16 or not code & 0xffff:
        raise ValueError('Invalid Sony shutter code')
    return (code >> 16) / (code & 0xffff)


def _duration(value):
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError('Invalid timing observation')
    return float(value)


def _cell(shutter, iso, aperture):
    exposure_seconds(shutter)
    if type(iso) is not int or not 1 <= iso <= 1024000:
        raise ValueError('Invalid ISO')
    if type(aperture) is not int or not 0 <= aperture <= 65535:
        raise ValueError('Invalid aperture code')
    return shutter, iso, aperture


def _confirmed_result(result):
    if (not isinstance(result, dict) or result.get('ok') is not True
            or result.get('release_attempted') is not True
            or type(result.get('received')) is not int or result['received'] != 1
            or type(result.get('expected')) is not int or result['expected'] != 1
            or result.get('status') != 'EVENTS_OK'
            or not isinstance(result.get('events_ms'), list) or len(result['events_ms']) != 1):
        raise SonyBridgeError('CAPTURE_NOT_CONFIRMED')
    first = _duration(result['first_ms']); last = _duration(result['last_ms'])
    ready = _duration(result['ready_ms']); command = _duration(result['command_ms'])
    event = _duration(result['events_ms'][0])
    if not (first == last == event and ready >= max(last, command)):
        raise ValueError('Inconsistent capture observations')
    return {key: result[key] for key in ('first_ms', 'last_ms', 'ready_ms', 'command_ms', 'events_ms')}


def characterize(client, record, cells, *, repeats=3):
    """Explicit exclusive session, no retry and no publication after a failed shot."""
    if type(repeats) is not int or not 3 <= repeats <= 100:
        raise ValueError('Three to 100 repetitions required')
    cells = list(dict.fromkeys(_cell(*cell) for cell in cells))
    if not cells or len(cells) * repeats > 500:
        raise ValueError('One to 500 captures per characterization')
    mac = normalize_mac(record['mac_address'])
    if record.get('transport') != 'wifi' or record.get('backend') != 'sony_sdk':
        raise ValueError('Sony Wi-Fi registration required')
    # Read live advertised options; match equivalent SDK rational encodings
    # rather than invent a shutter encoding for a supported speed.
    raw = client.call('properties')
    props = {p['name']: p for p in raw if p.get('readable') is True}
    shutter_choices = props.get('ShutterSpeed', {}).get('choices', [])
    resolved = []
    for shutter, iso, aperture in cells:
        wanted = Fraction(shutter >> 16, shutter & 65535)
        matching = [v for v in shutter_choices if type(v) is int and 0 < v <= 0xffffffff and v >> 16 and v & 65535 and Fraction(v >> 16, v & 65535) == wanted]
        if shutter in matching:
            actual = shutter
        elif len(matching) == 1:
            actual = matching[0]
        else:
            raise ValueError('Shutter not uniquely advertised by camera')
        if iso not in props.get('IsoSensitivity', {}).get('choices', []):
            raise ValueError('ISO not advertised by camera')
        if aperture and aperture not in props.get('FNumber', {}).get('choices', []):
            raise ValueError('Aperture not advertised by camera')
        resolved.append((actual, iso, aperture))
    observations = [measure_cell(client, shutter, iso, aperture)
                    for _ in range(repeats) for shutter, iso, aperture in resolved]
    return make_candidate(mac, record['model'], observations)


def measure_cell(client, shutter, iso, aperture, *, expected_session=None):
    """One confirmed native sample; the caller owns the exclusive session."""
    _cell(shutter, iso, aperture)
    start = time.monotonic_ns()
    token = client.call('prepare_production', shutter, iso, aperture, timeout_s=30)
    prepared = time.monotonic_ns()
    if not isinstance(token, dict) or type(token.get('token')) is not int or token['token'] <= 0:
        raise SonyBridgeError('INVALID_PREPARATION_RESPONSE')
    if expected_session is not None and any(token.get(k) != expected_session[k]
                                            for k in ('generation', 'faults', 'captures')):
        client.call('discard_production', token['token'], timeout_s=5)
        raise SonyBridgeError('STALE_PREPARATION')
    result = client.call('fire_production', token['token'], 30, prepared + 5_000_000_000,
                         timeout_s=max(45, 2 * exposure_seconds(shutter) + 25))
    ended = time.monotonic_ns()
    confirmed = _confirmed_result(result)
    return dict(shutter=shutter, iso=iso, aperture=aperture,
                prepare_ms=(prepared-start)/1e6, photo_ms=(ended-prepared)/1e6, **confirmed)


def advertised_characterization_plan(raw):
    """Only advertised finite shutter choices, at ISO100 and fixed aperture.

    This is a conservative single-exposure characterization, not proof of
    other ISO/aperture combinations or native bracketing support.
    """
    names = {'ShutterSpeed', 'IsoSensitivity', 'FNumber', 'DriveMode', 'FileType',
             'ShutterType', 'ExposureProgramMode', 'FocusMode', 'StillImageStoreDestination'}
    if not isinstance(raw, list):
        raise ValueError('Invalid SDK properties')
    capabilities = {p['name']: {k: p[k] for k in ('readable', 'writable', 'value', 'choices') if k in p}
                    for p in raw if isinstance(p, dict) and p.get('name') in names}
    iso = capabilities.get('IsoSensitivity', {})
    shutter = capabilities.get('ShutterSpeed', {})
    if iso.get('readable') is not True or iso.get('writable') is not True or 100 not in iso.get('choices', []):
        raise ValueError('ISO 100 is not advertised as writable')
    if shutter.get('readable') is not True or shutter.get('writable') is not True:
        raise ValueError('Shutter speed is not advertised as writable')
    codes = {}
    for code in shutter.get('choices', []):
        try:
            seconds = exposure_seconds(code)
        except ValueError:
            continue
        if seconds <= 30:
            fraction = Fraction(code >> 16, code & 65535)
            codes[fraction] = min(code, codes.get(fraction, code))
    if not codes or len(codes) * 3 > 500:
        raise ValueError('Unsupported number of finite shutter choices')
    return {'cells': [(codes[s], 100, 0) for s in sorted(codes)],
            'capabilities': capabilities, 'repeats': 3}


def make_candidate(mac, model, observations):
    mac = normalize_mac(mac)
    if not isinstance(model, str) or not model:
        raise ValueError('Missing camera model')
    if not isinstance(observations, list) or not 1 <= len(observations) <= 500:
        raise ValueError('Invalid characterization observations')
    grouped = {}
    for sample in observations:
        key = _cell(sample['shutter'], sample['iso'], sample['aperture'])
        for field in ('prepare_ms', 'photo_ms', 'ready_ms', 'first_ms', 'last_ms', 'command_ms'):
            _duration(sample[field])
        events = sample.get('events_ms')
        if (not isinstance(events, list) or len(events) != 1
                or _duration(events[0]) != sample['first_ms']
                or sample['photo_ms'] < sample['ready_ms']
                or sample['ready_ms'] < max(sample['first_ms'], sample['command_ms'])
                or sample['first_ms'] != sample['last_ms']):
            raise ValueError('Inconsistent observed durations')
        grouped.setdefault(key, []).append(sample)
    if not grouped or any(len(samples) < 3 for samples in grouped.values()):
        raise ValueError('At least three confirmed captures per exposure cell required')
    # Full wall-time budget per measured cell; no extrapolation to untested cells.
    cells = [dict(shutter=key[0], iso=key[1], aperture=key[2], samples=len(samples),
                  prepare_budget_ms=budget_ms(s['prepare_ms'] for s in samples),
                  photo_budget_ms=budget_ms(s['photo_ms'] for s in samples))
             for key, samples in sorted(grouped.items())]
    prepare = max(c['prepare_budget_ms'] for c in cells)
    overhead = budget_ms(max(0, s['photo_ms'] - exposure_seconds(s['shutter'])*1000) for s in observations)
    contract = dict(version=3, safety_policy=dict(SAFETY_POLICY), set_overhead_ms=prepare,
                    prepare_lead_ms=prepare, single_overhead_ms=overhead,
                    supported_bracket_frames=[], bracket_overhead_ms=0, bracket_inter_image_ms=0)
    validate_timing_contract_v3(contract, bracket_frames=[])
    return dict(schema_version=1, config_type='sony_wifi_profile', transport='wifi', backend='sony_sdk',
                mac_address=mac, model=model, created_at_utc=datetime.now(timezone.utc).isoformat(),
                evidence_scope='SDK_CALLBACK_AND_CARD_IDLE', qualification='CANDIDATE',
                timing_contract=contract, cells=cells, observations=observations)


def validate_candidate(profile, mac, model):
    if not isinstance(profile, dict) or any(profile.get(k) != v for k,v in dict(schema_version=1,
            config_type='sony_wifi_profile', transport='wifi', backend='sony_sdk', mac_address=normalize_mac(mac),
            model=model, qualification='CANDIDATE', evidence_scope='SDK_CALLBACK_AND_CARD_IDLE').items()):
        raise ValueError('Invalid or incompatible Sony Wi-Fi candidate')
    calculated = make_candidate(mac, model, profile['observations'])
    if any(profile.get(key) != calculated[key] for key in ('timing_contract', 'cells')):
        raise ValueError('Candidate budgets do not match measurements')
    return profile


def candidate_path(mac, directory=DIRECTORY):
    return Path(directory) / (normalize_mac(mac).replace(':','') + '.json')


def save_candidate(profile, directory=DIRECTORY):
    validate_candidate(profile, profile['mac_address'], profile['model'])
    target = candidate_path(profile['mac_address'], directory)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix='.candidate-', dir=target.parent)
    try:
        with os.fdopen(fd, 'w') as stream:
            json.dump(profile, stream, indent=2, allow_nan=False)
            stream.write('\n'); stream.flush(); os.fsync(stream.fileno())
        os.replace(path, target)
        parent = os.open(target.parent, os.O_DIRECTORY | os.O_RDONLY)
        try: os.fsync(parent)
        finally: os.close(parent)
    finally:
        if os.path.exists(path): os.unlink(path)
    return target


def load_candidate(mac, model, directory=DIRECTORY):
    with candidate_path(mac, directory).open() as stream:
        return validate_candidate(json.load(stream), mac, model)
