"""Durable per-camera production admission; distinct from model characterization.

The runtime characterization and offline timed qualification share the same evidence checks.
The reference and its physical-device validation are independently recalculated
on every load. No UI flag grants admission.
"""
from datetime import datetime, timezone
import math
import re
import json
from pathlib import Path

from backend.sony_sdk_client import normalize_mac
from backend.sony_wifi_profile import (
    DIRECTORY, _atomic_json, load_candidate, load_reference_check, reference_digest,
)

# Bump this when the verified production execution or initialization contract changes.
EXECUTION_CONTRACT = 1
STEPS = (
    ('partial-single', 'partial', ['1/500']),
    ('partial-bracket', 'partial', ['1/1000', '1/500', '1/250']),
    ('totality-bracket', 'totality', ['1/30', '1/15', '1/8', '1/4', '1/2', '1', '2', '4', '8']),
)
TIMED_STEPS = (
    STEPS[0], STEPS[1],
    ('partial-single-repeat', 'partial', ['1/500']),
    ('partial-bracket-repeat', 'partial', ['1/1000', '1/500', '1/250']),
    STEPS[2],
)
DEADLINE_STEP = ('deadline-no-release', 'totality', ['1/500'])


def qualification_path(mac, directory=DIRECTORY):
    return Path(directory) / 'production' / (normalize_mac(mac).replace(':', '') + '.json')


def timing_evidence_from_logs(lines):
    """Project the actual worker's measured timing logs, not pasted reports."""
    budgets, releases = [], []
    for line in lines:
        match = re.fullmatch(r'SONY_QUALIFICATION_GROUP frames=(\d+) SET=([0-9.]+)/([0-9.]+)ms PHOTO=([0-9.]+)/([0-9.]+)ms', line)
        if match:
            frames, set_ms, set_budget, photo_ms, photo_budget = match.groups()
            budgets.append(dict(frames=int(frames), set_ms=float(set_ms), set_budget_ms=float(set_budget),
                                photo_ms=float(photo_ms), photo_budget_ms=float(photo_budget)))
        match = re.fullmatch(r'SONY_TIMING frames=(\d+) release_error_ms=([+\-0-9.]+) sdk_call_ms=([0-9.]+) first_callback_ms=([0-9.]+)', line)
        if match:
            frames, error, call, callback = match.groups()
            releases.append(dict(frames=int(frames), release_error_ms=float(error),
                                 sdk_call_ms=float(call), first_callback_ms=float(callback)))
    return dict(budgets=budgets, releases=releases)


def _validate_report(report):
    if (not isinstance(report, dict) or report.get('status') != 'PHASE_TIMING_PASS'
            or type(report.get('captures')) is not int or report['captures'] != 17
            or report.get('production_ready') is not False):
        raise ValueError('Timed production test required')
    rows = report['checks']
    if not isinstance(rows, list) or len(rows) != len(TIMED_STEPS) + 1:
        raise ValueError('Incomplete timed qualification')
    previous = None
    for row, (label, phase, speeds) in zip(rows, (*TIMED_STEPS, DEADLINE_STEP)):
        frames = 0 if label == DEADLINE_STEP[0] else len(speeds)
        budget = row['total_budget_s']
        target = datetime.fromisoformat(row['target_utc'])
        if (row['test'] != label or row['phase'] != phase or row['speeds'] != speeds
                or type(row['frames']) is not int or row['frames'] != frames
                or type(row['planned']) is not int or row['planned'] != max(1, frames)
                or row['detail'] != ('fanout' if frames else 'deadline')
                or type(budget) not in (int, float) or not math.isfinite(budget) or not 0 < budget <= 120
                or target.utcoffset() != timezone.utc.utcoffset(target)
                or (previous is not None and target <= previous)):
            raise ValueError('Invalid timed qualification evidence')
        previous = target
    evidence = report['timings']
    budgets, releases = evidence['budgets'], evidence['releases']
    if not isinstance(budgets, list) or not isinstance(releases, list) or len(budgets) != 5 or len(releases) != 5:
        raise ValueError('Missing measured timing evidence')
    for budget, release, (_, _, speeds) in zip(budgets, releases, TIMED_STEPS):
        if budget['frames'] != len(speeds) or release['frames'] != len(speeds):
            raise ValueError('Timing group identity mismatch')
        values = [budget[k] for k in ('set_ms', 'set_budget_ms', 'photo_ms', 'photo_budget_ms')]
        values += [release[k] for k in ('release_error_ms', 'sdk_call_ms', 'first_callback_ms')]
        if (any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in values)
                or not 0 < budget['set_budget_ms'] or not 0 < budget['photo_budget_ms']
                or budget['set_ms'] > budget['set_budget_ms']
                or budget['photo_ms'] > budget['photo_budget_ms']
                or release['release_error_ms'] > 500):
            raise ValueError('Timing qualification exceeded budget')


def reference_binding(mac, model, directory=DIRECTORY):
    profile = load_candidate(mac, model, directory)
    check = load_reference_check(profile, mac, directory, include_evidence=True)
    if check.get('status') != 'PASS' or not check.get('initialization_settings'):
        raise ValueError('Reference validation required')
    return {'reference_digest': reference_digest(profile),
            'validation_digest': reference_digest(check)}


def invalidate_production(mac, directory=DIRECTORY):
    _atomic_json(qualification_path(mac, directory), {'status': 'INCOMPLETE'})


def publish_production(mac, model, identity, binding, report, *,
                       dry_run_confirmed, directory=DIRECTORY):
    """Call only after a successful timed native test and worker cleanup."""
    mac = normalize_mac(mac)
    if dry_run_confirmed is not True or not identity:
        raise ValueError('Physical identity and operator dry-run confirmation required')
    return _publish_admission(mac, model, identity, binding, report,
                              directory=directory, operator_confirmed_full_dry_run=True)


def publish_characterization_admission(mac, model, identity, binding, report, *, directory=DIRECTORY):
    """Internal runtime publisher after integrated measured IPC validation, not a C1-C4 attestation."""
    return _publish_admission(mac, model, identity, binding, report,
                              directory=directory, validation_method='integrated_timed_ipc')


def _publish_admission(mac, model, identity, binding, report, *, directory, **method):
    mac = normalize_mac(mac)
    if not identity:
        raise ValueError('Physical identity required')
    _validate_report(report)
    if reference_binding(mac, model, directory) != binding:
        raise ValueError('Reference changed during qualification')
    record = dict(schema_version=1, execution_contract=EXECUTION_CONTRACT,
                  status='PASS', mac_address=mac, model=model, transport='wifi',
                  identity_digest=identity, **binding,
                  qualified_at_utc=datetime.now(timezone.utc).isoformat(),
                  **method, timed_report=report)
    _atomic_json(qualification_path(mac, directory), record)
    return record


def load_production(mac, model, identity, directory=DIRECTORY):
    """Public-safe result; never project registration fingerprint or raw proof."""
    try:
        mac = normalize_mac(mac)
        if not identity:
            return {'status': 'REQUIRED'}
        with qualification_path(mac, directory).open() as stream:
            record = json.load(stream)
        if record.get('status') == 'INCOMPLETE':
            return {'status': 'INCOMPLETE'}
        if any(record.get(k) != v for k, v in dict(schema_version=1,
                execution_contract=EXECUTION_CONTRACT, status='PASS', mac_address=mac,
                model=model, transport='wifi', identity_digest=identity).items()):
            return {'status': 'STALE'}
        if not (record.get('operator_confirmed_full_dry_run') is True
                or record.get('validation_method') == 'integrated_timed_ipc'):
            return {'status': 'STALE'}
        binding = reference_binding(mac, model, directory)
        if any(record.get(k) != v for k, v in binding.items()):
            return {'status': 'STALE'}
        _validate_report(record['timed_report'])
        date = datetime.fromisoformat(record['qualified_at_utc'])
        if date.utcoffset() != timezone.utc.utcoffset(date):
            raise ValueError('Invalid qualification timestamp')
        return dict(status='PASS', qualified_at_utc=record['qualified_at_utc'],
                    captures=17, evidence_digest=reference_digest(record))
    except FileNotFoundError:
        return {'status': 'REQUIRED'}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
        return {'status': 'INVALID'}
