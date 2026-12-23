"""Model-level Wi-Fi reference and per-device checks, independent of USB profiles.

The evidence is an SDK callback and idle/card confirmation, not a sensor
exposure timestamp. A candidate is never implicitly a Trigger qualification.
"""
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import time

from backend.camera_timing_contract import (SAFETY_POLICY, budget_ms, derive_bracket_components,
    validate_timing_contract_v3, single_photo_duration_ms, bracket_photo_duration_ms)
from backend.sony_exposure_planner import SONY_SPEEDS
from backend.runtime_paths import CAMERA_PROFILE_DIR, CONFIGS_DIR
from backend.sony_sdk_client import normalize_mac, SonyBridgeError

DIRECTORY = CAMERA_PROFILE_DIR / 'sony_wifi'
SHIPPED_REFERENCE_DIRECTORY = CONFIGS_DIR / 'sony_wifi_references'
BRACKET_DRIVE = {3: 0x4030a, 5: 0x4030b, 7: 0x4031c, 9: 0x4030c}
MAX_PHOTOS = 500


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


def bracket_views(shutter, frames, *, max_exposure_s=8):
    """Predicted 1-EV exposure grid, not EXIF evidence from the camera."""
    if type(frames) is not int or frames not in (1, *BRACKET_DRIVE):
        raise ValueError('Unsupported native bracket size')
    if frames == 1:
        return [exposure_seconds(shutter)]
    center = exposure_seconds(shutter)
    grid = [float(seconds) for _, seconds in SONY_SPEEDS]
    views = []
    for ev in range(-(frames // 2), frames // 2 + 1):
        target = center * 2**ev
        nearest = min(grid, key=lambda x: abs(math.log2(x / target)))
        if abs(math.log2(nearest / target)) > .12 or nearest > max_exposure_s:
            raise ValueError('Bracket outside supported eclipse exposure range')
        views.append(nearest)
    if len(set(views)) != frames:
        raise ValueError('Duplicate bracket exposure')
    return views


def cell_frames(cell):
    frames = cell[3] if len(cell) == 4 else 1
    if len(cell) not in (3, 4) or type(frames) is not int or frames not in (1, *BRACKET_DRIVE):
        raise ValueError('Invalid characterization cell')
    return frames


def _confirmed_result(result, frames=1):
    if (not isinstance(result, dict) or result.get('ok') is not True
            or result.get('release_attempted') is not True
            or type(result.get('received')) is not int or result['received'] != frames
            or type(result.get('expected')) is not int or result['expected'] != frames
            or result.get('status') != 'EVENTS_OK'
            or not isinstance(result.get('events_ms'), list) or len(result['events_ms']) != frames):
        raise SonyBridgeError('CAPTURE_NOT_CONFIRMED')
    first = _duration(result['first_ms']); last = _duration(result['last_ms'])
    ready = _duration(result['ready_ms']); command = _duration(result['command_ms'])
    events = [_duration(event) for event in result['events_ms']]
    if not (first == events[0] and last == events[-1] and events == sorted(events) and ready >= max(last, command)):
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


def measure_cell(client, shutter, iso, aperture, frames=1, *, expected_session=None):
    """One confirmed native sample; the caller owns the exclusive session."""
    _cell(shutter, iso, aperture)
    start = time.monotonic_ns()
    views = bracket_views(shutter, frames)
    args = (shutter, iso, aperture) if frames == 1 else (shutter, iso, aperture, frames)
    token = client.call('prepare_production', *args, timeout_s=30)
    prepared = time.monotonic_ns()
    if not isinstance(token, dict) or type(token.get('token')) is not int or token['token'] <= 0:
        raise SonyBridgeError('INVALID_PREPARATION_RESPONSE')
    if expected_session is not None and any(token.get(k) != expected_session[k]
                                            for k in ('generation', 'faults', 'captures')):
        client.call('discard_production', token['token'], timeout_s=5)
        raise SonyBridgeError('STALE_PREPARATION')
    result = client.call('fire_production', token['token'], 30, prepared + 5_000_000_000,
                         timeout_s=max(45, 2 * sum(views) + 25 + frames))
    ended = time.monotonic_ns()
    confirmed = _confirmed_result(result, frames)
    sample = dict(shutter=shutter, iso=iso, aperture=aperture,
                  prepare_ms=(prepared-start)/1e6, photo_ms=(ended-prepared)/1e6, **confirmed)
    if frames > 1:
        sample.update(frames=frames, step_ev=1, predicted_views_s=views)
    return sample


def advertised_characterization_plan(raw, *, exhaustive=False):
    """Compact eclipse measurement grid, 3 repeats and at most 171 photos.

    The legacy exhaustive grid is only reconstructed for validation of an
    existing measured reference, never for a new autonomous campaign.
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
    if not codes:
        raise ValueError('No finite shutter choices')
    if exhaustive:
        if len(codes) * 3 > MAX_PHOTOS:
            raise ValueError('Unsupported number of finite shutter choices')
        single_speeds = sorted(codes)
    else:
        # Six anchors cover partial-phase, fast contacts and long totality.
        # Deduplicate nearby selections on cameras advertising fewer speeds.
        in_range = sorted(s for s in codes if Fraction(1, 8000) <= s <= 8)
        if not in_range:
            raise ValueError('No shutter choices in eclipse range')
        single_speeds = sorted({
            min(in_range, key=lambda s: (abs(math.log2(float(s / target))), s))
            for target in (Fraction(1, 8000), Fraction(1, 500), Fraction(1, 30),
                           Fraction(1, 4), Fraction(1), Fraction(8))
        })
    cells = [(codes[s], 100, 0) for s in single_speeds]
    mode = capabilities.get('DriveMode', {})
    advertised = mode.get('choices', []) if mode.get('readable') is True and mode.get('writable') is True else []
    # Match the entire predicted bracket grid with the actual advertised
    # shutters, not merely its centre. Skip out-of-range or clipped groups.
    seconds = {float(s) for s in codes}
    for frames, drive in BRACKET_DRIVE.items():
        if drive not in advertised:
            continue
        possible = []
        for center in sorted(codes):
            try:
                views = bracket_views(codes[center], frames)
            except ValueError:
                continue
            if all(view in seconds for view in views) and (exhaustive or min(views) >= 1/8000):
                possible.append(center)
        if not possible:
            continue
        selected = {possible[0], possible[-1]}
        # BRK3 is the primary partial-phase operation. Other sizes retain
        # only their extreme centers; the legacy grid used two extra centers.
        targets = (1/500, 1/30) if exhaustive else (1/500,) if frames == 3 else ()
        for target in targets:
            selected.add(min(possible, key=lambda center: (abs(math.log2(float(center)/target)), center)))
        cells.extend((codes[center], 100, 0, frames) for center in sorted(selected))
    if sum(cell_frames(cell) for cell in cells) * 3 > (MAX_PHOTOS if exhaustive else 171):
        raise ValueError('Too many planned physical photos')
    return {'cells': cells, 'capabilities': capabilities, 'repeats': 3}


def _validate_observation(sample):
    key = _cell(sample['shutter'], sample['iso'], sample['aperture'])
    frames = cell_frames((*key, sample.get('frames', 1)))
    views = bracket_views(key[0], frames)
    if frames > 1 and (sample.get('step_ev') != 1 or sample.get('predicted_views_s') != views):
        raise ValueError('Invalid bracket exposure evidence')
    for field in ('prepare_ms', 'photo_ms', 'ready_ms', 'first_ms', 'last_ms', 'command_ms'):
        _duration(sample[field])
    events = sample.get('events_ms')
    if (not isinstance(events, list) or len(events) != frames
            or [_duration(event) for event in events] != sorted(events)
            or events[0] != sample['first_ms'] or events[-1] != sample['last_ms']
            or sample['photo_ms'] < sample['ready_ms']
            or sample['ready_ms'] < max(sample['last_ms'], sample['command_ms'])):
        raise ValueError('Inconsistent observed durations')


def make_candidate(mac, model, observations):
    mac = normalize_mac(mac)
    if not isinstance(model, str) or not model:
        raise ValueError('Missing camera model')
    if not isinstance(observations, list) or not 1 <= len(observations) <= 500:
        raise ValueError('Invalid characterization observations')
    grouped = {}
    singles = []
    brackets = {}
    for sample in observations:
        key = _cell(sample['shutter'], sample['iso'], sample['aperture'])
        frames = cell_frames((*key, sample.get('frames', 1)))
        views = bracket_views(key[0], frames)
        if frames > 1:
            if sample.get('step_ev') != 1 or sample.get('predicted_views_s') != views:
                raise ValueError('Invalid bracket exposure evidence')
            brackets.setdefault(frames, []).append(max(0, sample['photo_ms'] - sum(views)*1000))
        else:
            singles.append(sample)
        _validate_observation(sample)
        grouped.setdefault((*key, frames), []).append(sample)
    if not singles or not grouped or any(len(samples) < 3 for samples in grouped.values()):
        raise ValueError('At least three confirmed captures per exposure cell required')
    if sum(key[3] * len(samples) for key, samples in grouped.items()) > MAX_PHOTOS:
        raise ValueError('Too many physical photos')
    # Preserve the legacy single-only schema and exact calculated budgets.
    cells = []
    for key, samples in sorted(grouped.items()):
        cell = dict(shutter=key[0], iso=key[1], aperture=key[2], samples=len(samples),
                    prepare_budget_ms=budget_ms(s['prepare_ms'] for s in samples),
                    photo_budget_ms=budget_ms(s['photo_ms'] for s in samples))
        if key[3] > 1:
            cell.update(frames=key[3], step_ev=1, predicted_views_s=bracket_views(key[0], key[3]))
        cells.append(cell)
    prepare = max(c['prepare_budget_ms'] for c in cells)
    overhead = budget_ms(max(0, s['photo_ms'] - exposure_seconds(s['shutter'])*1000) for s in singles)
    components = derive_bracket_components(brackets) if brackets else None
    contract = dict(version=3, safety_policy=dict(SAFETY_POLICY), set_overhead_ms=prepare,
                    prepare_lead_ms=prepare, single_overhead_ms=overhead,
                    supported_bracket_frames=sorted(brackets),
                    bracket_overhead_ms=budget_ms([components['raw_bracket_overhead_ms']]) if components else 0,
                    bracket_inter_image_ms=budget_ms([components['raw_bracket_inter_image_ms']]) if components else 0)
    validate_timing_contract_v3(contract, bracket_frames=sorted(brackets))
    return dict(schema_version=2 if brackets else 1, config_type='sony_wifi_profile', transport='wifi', backend='sony_sdk',
                mac_address=mac, model=model, created_at_utc=datetime.now(timezone.utc).isoformat(),
                evidence_scope='SDK_CALLBACK_AND_CARD_IDLE', qualification='CANDIDATE',
                timing_contract=contract, cells=cells, observations=observations)


def validate_candidate(profile, mac, model):
    if not isinstance(profile, dict) or any(profile.get(k) != v for k,v in dict(
            config_type='sony_wifi_profile', transport='wifi', backend='sony_sdk', mac_address=normalize_mac(mac),
            model=model, qualification='CANDIDATE', evidence_scope='SDK_CALLBACK_AND_CARD_IDLE').items()):
        raise ValueError('Invalid or incompatible Sony Wi-Fi candidate')
    calculated = make_candidate(mac, model, profile['observations'])
    if any(profile.get(key) != calculated[key] for key in ('schema_version', 'timing_contract', 'cells')):
        raise ValueError('Candidate budgets do not match measurements')
    return profile


def candidate_path(mac, directory=DIRECTORY):
    return Path(directory) / (normalize_mac(mac).replace(':','') + '.json')


def save_candidate(profile, directory=DIRECTORY):
    validate_candidate(profile, profile['mac_address'], profile['model'])
    return _atomic_json(reference_path(profile['model'], directory), profile)


def reference_path(model, directory=DIRECTORY):
    if not isinstance(model, str) or not model:
        raise ValueError('Missing model')
    # Exact SDK model identity (no aliases, fuzzy matches or path interpolation).
    digest = hashlib.sha256(model.encode('utf-8')).hexdigest()
    return Path(directory) / 'models' / (digest + '.json')


def _atomic_json(target, profile):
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


def _read_reference(path, model):
    with path.open() as stream:
        profile = json.load(stream)
    return validate_candidate(profile, profile['mac_address'], model)


def load_candidate(mac, model, directory=DIRECTORY):
    """Resolve local model/legacy measurements first, then the shipped model law.

    The shipped reference is immutable release data, not a local registration
    or admission. Temporary qualification stores must remain self-contained.
    """
    normalize_mac(mac)
    try:
        return _read_reference(reference_path(model, directory), model)
    except FileNotFoundError:
        pass
    # Backward compatibility: old MAC files remain untouched. Do not silently
    # choose between competing measurements for the same model.
    matches = []
    for path in sorted(Path(directory).glob('*.json')):
        try:
            profile = _read_reference(path, model)
            if path == candidate_path(profile['mac_address'], directory):
                matches.append(profile)
        except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
            continue
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise ValueError('Multiple legacy references; explicitly characterize the model')
    # Only the normal persistent profile store can fall back to product data.
    # An explicit local characterization has precedence; do not mask it (or
    # change old reference/validation digests) when installing a release.
    if Path(directory).resolve() == DIRECTORY.resolve():
        try:
            return _read_reference(reference_path(model, SHIPPED_REFERENCE_DIRECTORY), model)
        except FileNotFoundError:
            pass
    raise FileNotFoundError('No Sony Wi-Fi model reference')


def reference_digest(profile):
    return hashlib.sha256(json.dumps(profile, sort_keys=True, separators=(',', ':'),
                                    allow_nan=False).encode('utf-8')).hexdigest()


def _cell_key(cell):
    shutter, iso, aperture = cell[:3]
    return (Fraction(shutter >> 16, shutter & 65535), iso, aperture, cell_frames(cell))


def timing_model(profile):
    """Derive a reusable V3 law from verified candidate measurements.

    Keep the original all-speed budget for long exposures. Old exhaustive
    profiles often include 15--30 s shots with higher overhead; use their
    eclipse-range observations for a tighter independently guarded coefficient.
    No measurements or reference digests are rewritten.
    """
    contract = profile['timing_contract']
    validate_timing_contract_v3(contract, bracket_frames=contract['supported_bracket_frames'])
    eclipse = [max(0, s['photo_ms'] - exposure_seconds(s['shutter'])*1000)
               for s in profile['observations'] if s.get('frames', 1) == 1
               and exposure_seconds(s['shutter']) <= 8]
    return dict(contract, single_eclipse_overhead_ms=budget_ms(eclipse) if eclipse
                else contract['single_overhead_ms'])


def timing_budget(model, cell):
    """Predict SET and PHOTO for a finite shutter/1-EV bracket, not a cell lookup.

    A caller must separately check live SDK shutter/drive availability and
    production qualification. This calculator is not capture admission.
    """
    shutter, iso, aperture = _cell(*cell[:3])
    frames = cell_frames(cell)
    seconds = exposure_seconds(shutter)
    if seconds > 30:
        raise ValueError('Unsupported finite shutter speed')
    if frames == 1:
        overhead = model['single_eclipse_overhead_ms'] if seconds <= 8 else model['single_overhead_ms']
        photo = single_photo_duration_ms(overhead, seconds)
    else:
        if frames not in model['supported_bracket_frames']:
            raise ValueError('Uncharacterized bracket mode')
        views = bracket_views(shutter, frames, max_exposure_s=30)
        photo = bracket_photo_duration_ms(model['bracket_overhead_ms'],
                                          model['bracket_inter_image_ms'], views)
    return dict(prepare_budget_ms=model['set_overhead_ms'], photo_budget_ms=math.ceil(photo))


def validation_plan(profile, live_cells, *, live_capabilities=None):
    """Short physical check of the law; no exact measured shutter required."""
    model = timing_model(profile)
    if live_capabilities:
        # The SDK choices are authoritative, independent of any capture grid.
        iso = live_capabilities.get('IsoSensitivity', {})
        shutter = live_capabilities.get('ShutterSpeed', {})
        drive = live_capabilities.get('DriveMode', {})
        if (not all(p.get('readable') is True and p.get('writable') is True
                    for p in (iso, shutter)) or 100 not in iso.get('choices', [])):
            raise ValueError('REFERENCE_CAPABILITIES_CHANGED')
        codes = {}
        for code in shutter.get('choices', []):
            try:
                sec = exposure_seconds(code)
            except ValueError:
                continue
            if 1/8000 <= sec <= 8:
                codes[sec] = min(code, codes.get(sec, code))
        choices = drive.get('choices', []) if all(drive.get(k) is True for k in ('readable', 'writable')) else []
        live_cells = [(code, 100, 0) for code in codes.values()]
        for frames, mode in BRACKET_DRIVE.items():
            if mode not in choices:
                continue
            for code in codes.values():
                try:
                    views = bracket_views(code, frames)
                except ValueError:
                    continue
                if all(view in codes for view in views):
                    live_cells.append((code, 100, 0, frames))
    live = {_cell_key(c): tuple(c) for c in live_cells}
    sizes = {key[3] for key in live}
    measured = {1, *model['supported_bracket_frames']}
    if not model['supported_bracket_frames']:
        raise ValueError('FULL_ECLIPSE_REFERENCE_REQUIRED')
    if sizes != measured:
        raise ValueError('REFERENCE_CAPABILITIES_CHANGED')
    # ISO/aperture configuration remains the characterized fixed configuration.
    if any((key[1], key[2]) != (100, 0) for key in live):
        raise ValueError('REFERENCE_CAPABILITIES_CHANGED')
    selected = []
    def add(frames, target, repeats=1):
        choices = [key for key in live if key[3] == frames]
        key = min(choices, key=lambda k: (abs(math.log2(float(k[0]/target))), k))
        cell = live[key]
        selected.extend([(cell, timing_budget(model, cell))] * repeats)
    # Fast, intermediate and longest single, twice each; partial BRK3 twice.
    for target in (Fraction(1, 4000), Fraction(1), Fraction(8)):
        add(1, target, 2)
    for frames in sorted(sizes - {1}):
        if frames <= 5:
            add(frames, Fraction(1, 500), 2 if frames == 3 else 1)
        elif frames == 9:
            add(frames, Fraction(2**(frames//2), 8000))
            add(frames, Fraction(8, 2**(frames//2)))
        else:
            add(frames, Fraction(8, 2**(frames//2)))
    return selected


def validation_path(mac, directory=DIRECTORY):
    return Path(directory) / 'validations' / candidate_path(mac, directory).name


def reference_check(profile, mac, measurements, directory=DIRECTORY, *, publish=True,
                    live_cells=None, live_capabilities=None, initialization_settings=None):
    """Persist physical-boîtier evidence only, never production admission."""
    mac = normalize_mac(mac)
    validate_candidate(profile, profile['mac_address'], profile['model'])
    if live_cells is None:
        live_cells = [(c['shutter'], c['iso'], c['aperture'], c.get('frames', 1))
                      for c in profile['cells']]
    # Normalize tuples to JSON lists so persisted evidence can be recalculated.
    live_cells = [list(c) for c in live_cells]
    recorded_settings = profile.get('initialization_settings')
    if recorded_settings is not None and initialization_settings != recorded_settings:
        raise ValueError('REFERENCE_INITIALIZATION_CHANGED')
    expected = validation_plan(profile, live_cells, live_capabilities=live_capabilities)
    if len(measurements) != len(expected):
        raise ValueError('Incomplete reference validation')
    checks = []
    for sample, (cell, budget) in zip(measurements, expected):
        key = _cell_key((sample['shutter'], sample['iso'], sample['aperture'], sample.get('frames', 1)))
        if key != _cell_key(cell):
            raise ValueError('Unexpected validation cell')
        _validate_observation(sample)
        passed = (sample['prepare_ms'] <= budget['prepare_budget_ms']
                  and sample['photo_ms'] <= budget['photo_budget_ms'])
        checks.append(dict(sample=sample, prepare_budget_ms=budget['prepare_budget_ms'],
                           photo_budget_ms=budget['photo_budget_ms'], passed=passed))
    result = dict(schema_version=2, mac_address=mac, model=profile['model'], transport='wifi',
                  reference_digest=reference_digest(profile), checked_at_utc=datetime.now(timezone.utc).isoformat(),
                  status='PASS' if all(c['passed'] for c in checks) else 'FAIL',
                  captures=sum(cell_frames(c) for c, _ in expected), checks=checks,
                  live_cells=live_cells, live_capabilities=live_capabilities,
                  initialization_settings=initialization_settings, production_ready=False)
    if publish:
        _atomic_json(validation_path(mac, directory), result)
    return result


def load_reference_check(profile, mac, directory=DIRECTORY, *, include_evidence=False):
    try:
        with validation_path(mac, directory).open() as stream:
            record = json.load(stream)
        if record['reference_digest'] != reference_digest(profile):
            return {'status': 'STALE'}
        if record.get('status') == 'INCOMPLETE':
            return {'status': 'INCOMPLETE'}
        if record.get('schema_version') != 2:
            return {'status': 'STALE'}
        calculated = reference_check(profile, mac, [c['sample'] for c in record['checks']], directory,
                                     publish=False, live_cells=record['live_cells'],
                                     live_capabilities=record['live_capabilities'],
                                     initialization_settings=record['initialization_settings'])
        if any(calculated[k] != record[k] for k in calculated if k != 'checked_at_utc'):
            raise ValueError('Invalid validation evidence')
        return record if include_evidence else {k: record[k] for k in ('status', 'captures', 'checked_at_utc')}
    except FileNotFoundError:
        return {'status': 'REQUIRED'}
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
        return {'status': 'INVALID'}


def characterization_summary(mac, model, directory=DIRECTORY):
    """Public reference state, independent of a connected camera or RIG."""
    try:
        profile = load_candidate(mac, model, directory)
        return {"qualification": profile["qualification"],
                "created_at_utc": profile["created_at_utc"],
                "cells": len(profile["cells"]), "scope": "MODEL_WIFI",
                "source_mac": profile["mac_address"],
                "reference_check": (load_reference_check(profile, mac, directory)
                                    if profile["timing_contract"]["supported_bracket_frames"]
                                    else {"status": "RECHARACTERIZE_REQUIRED"}),
                "timing_model": timing_model(profile)}
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
        return None


def invalidate_reference_check(profile, mac, directory=DIRECTORY):
    # A new attempt must not leave a previous PASS visible after a failed shot.
    _atomic_json(validation_path(mac, directory), dict(reference_digest=reference_digest(profile), status='INCOMPLETE'))
