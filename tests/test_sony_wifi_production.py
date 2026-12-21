"""Production qualification must be durable, exact, and physical-camera bound."""
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
import pytest

from backend.sony_wifi_qualification import (
    TIMED_STEPS, DEADLINE_STEP, reference_binding, publish_production, load_production,
    invalidate_production, qualification_path,
)
from backend.sony_wifi_profile import save_candidate, reference_check, validation_plan
from tests.test_sony_shared_reference import A, B, MODEL, fixture, measurement


def report():
    now = datetime.now(timezone.utc)
    return dict(status='PHASE_TIMING_PASS', captures=17, production_ready=False,
                timings=dict(budgets=[dict(frames=len(speeds), set_ms=300, set_budget_ms=1000,
                                          photo_ms=1000, photo_budget_ms=2000) for _,_,speeds in TIMED_STEPS],
                             releases=[dict(frames=len(speeds), release_error_ms=50, sdk_call_ms=.03,
                                            first_callback_ms=250) for _,_,speeds in TIMED_STEPS]),
                checks=[dict(test=label, phase=phase, speeds=speeds.copy(),
                             frames=len(speeds) if label != DEADLINE_STEP[0] else 0,
                             planned=len(speeds), total_budget_s=20,
                             detail='deadline' if label == DEADLINE_STEP[0] else 'fanout',
                             target_utc=(now+timedelta(seconds=i*30)).isoformat())
                        for i, (label, phase, speeds) in enumerate((*TIMED_STEPS, DEADLINE_STEP))])


def reference(directory):
    profile, plan = fixture()
    save_candidate(profile, directory)
    samples = [measurement(c) for c, _ in validation_plan(profile, plan['cells'])]
    reference_check(profile, A, samples, directory, initialization_settings={'FocusMode': 1})
    return profile


def test_production_proof_is_independent_of_model_and_pinned_to_reference(tmp_path):
    profile = reference(tmp_path)
    binding = reference_binding(A, MODEL, tmp_path)
    assert load_production(A, MODEL, 'pinned', tmp_path)['status'] == 'REQUIRED'
    publish_production(A, MODEL, 'pinned', binding, report(), dry_run_confirmed=True, directory=tmp_path)
    proof = load_production(A, MODEL, 'pinned', tmp_path)
    assert proof['status'] == 'PASS' and proof['captures'] == 17
    assert 'identity_digest' not in proof
    assert load_production(B, MODEL, 'pinned', tmp_path)['status'] == 'REQUIRED'
    assert load_production(A, MODEL, 'other', tmp_path)['status'] == 'STALE'
    save_candidate(dict(profile, created_at_utc='changed'), tmp_path)
    assert load_production(A, MODEL, 'pinned', tmp_path)['status'] != 'PASS'


def test_invalid_or_incomplete_timed_evidence_cannot_be_published(tmp_path):
    reference(tmp_path)
    binding = reference_binding(A, MODEL, tmp_path)
    for mutate in (
        lambda r: r.update(status='PHASE_ADAPTER_PASS'),
        lambda r: r.update(captures=13),
        lambda r: r['checks'].pop(),
        lambda r: r['checks'][4].update(speeds=['1/500']*9),
        lambda r: r['checks'][-1].update(frames=1),
        lambda r: r['checks'][0].update(total_budget_s=float('nan')),
        lambda r: r['timings']['releases'][0].update(release_error_ms=501),
        lambda r: r['timings']['budgets'].pop(),
    ):
        result = report()
        mutate(result)
        with pytest.raises(ValueError):
            publish_production(A, MODEL, 'pinned', binding, result,
                               dry_run_confirmed=True, directory=tmp_path)
    with pytest.raises(ValueError):
        publish_production(A, MODEL, 'pinned', binding, report(),
                           dry_run_confirmed=False, directory=tmp_path)
    assert not qualification_path(A, tmp_path).exists()


def test_failed_attempt_and_corrupt_evidence_fail_closed(tmp_path):
    reference(tmp_path)
    binding = reference_binding(A, MODEL, tmp_path)
    publish_production(A, MODEL, 'pinned', binding, report(), dry_run_confirmed=True, directory=tmp_path)
    invalidate_production(A, tmp_path)
    assert load_production(A, MODEL, 'pinned', tmp_path)['status'] == 'INCOMPLETE'
    publish_production(A, MODEL, 'pinned', binding, report(), dry_run_confirmed=True, directory=tmp_path)
    path = qualification_path(A, tmp_path)
    value = json.loads(path.read_text())
    value['timed_report']['checks'][0]['frames'] = 0
    path.write_text(json.dumps(value))
    assert load_production(A, MODEL, 'pinned', tmp_path)['status'] == 'INVALID'


def test_worker_qualification_does_not_replace_lease_or_live_connection(tmp_path):
    from services.sony_worker_service import SonyWorkerService
    from backend.sony_sdk_client import SonyBridgeError
    reference(tmp_path)
    view = {'state': 'READY', 'mac_address': A, 'information_stale': False}
    supervisor = SimpleNamespace(start=lambda: None, snapshot=lambda: view.copy())
    registry = SimpleNamespace(get=lambda mac: {'model': MODEL},
                               qualification_identity=lambda mac: 'pinned')
    def owner():
        return SonyWorkerService({'backend':'sony_sdk', 'transport':'wifi', 'mac_address': A, 'device_id':'sony:'+A},
                                 registry=registry, supervisor_factory=lambda *_: supervisor,
                                 qualification_directory=tmp_path)
    service = owner()
    with pytest.raises(SonyBridgeError, match='QUALIFICATION_REQUIRED'):
        service.begin_sony_production('manual', tmp_path)
    publish_production(A, MODEL, 'pinned', reference_binding(A, MODEL, tmp_path),
                       report(), dry_run_confirmed=True, directory=tmp_path)
    assert service.read_info()['production_ready']
    from tests.test_sony_wifi_execution import capabilities
    supervisor.characterization_plan = lambda: {'capabilities': capabilities()}
    assert service.preflight({'iso': '100', 'f-number': 'f/8'})['ok']
    with pytest.raises(SonyBridgeError, match='ISO_NOT_ADVERTISED'):
        service.preflight({'iso': '800'})
    with pytest.raises(SonyBridgeError, match='PROFILE_REQUIRED'):
        service.init_settings()  # preflight never arms SET/PHOTO
    assert owner().read_info()['production_ready']  # restart, durable evidence
    view['state'] = 'OFFLINE'
    assert not service.read_info()['production_ready']
    with pytest.raises(SonyBridgeError, match='CAMERA_NOT_READY'):
        service.begin_sony_production('manual', tmp_path)
    view['state'] = 'READY'
    assert service.begin_sony_production('manual', tmp_path)
    invalidate_production(A, tmp_path)
    with pytest.raises(SonyBridgeError, match='QUALIFICATION_REQUIRED'):
        service.init_settings()
    service.end_sony_dry_run()
    with pytest.raises(SonyBridgeError, match='PROFILE_REQUIRED'):
        service.init_settings()


def test_worker_timing_log_projection():
    from backend.sony_wifi_qualification import timing_evidence_from_logs
    data = timing_evidence_from_logs([
        'SONY_QUALIFICATION_GROUP frames=3 SET=405.9/1000ms PHOTO=1751.8/2157ms',
        'SONY_TIMING frames=3 release_error_ms=+46.818 sdk_call_ms=0.026 first_callback_ms=251.695',
    ])
    assert data['budgets'][0]['photo_budget_ms'] == 2157
    assert data['releases'][0]['release_error_ms'] == 46.818


def test_integrated_admission_is_not_a_fabricated_full_dryrun_attestation(tmp_path):
    from backend.sony_wifi_qualification import publish_characterization_admission
    reference(tmp_path)
    binding = reference_binding(A, MODEL, tmp_path)
    value = publish_characterization_admission(A, MODEL, 'pinned', binding, report(), directory=tmp_path)
    assert value['validation_method'] == 'integrated_timed_ipc'
    assert 'operator_confirmed_full_dry_run' not in value
    assert load_production(A, MODEL, 'pinned', tmp_path)['status'] == 'PASS'
    assert load_production(B, MODEL, 'pinned', tmp_path)['status'] != 'PASS'
    invalid = report()
    invalid['timings']['releases'][0]['release_error_ms'] = 501
    invalidate_production(A, tmp_path)
    with pytest.raises(ValueError):
        publish_characterization_admission(A, MODEL, 'pinned', binding, invalid, directory=tmp_path)
    assert load_production(A, MODEL, 'pinned', tmp_path)['status'] == 'INCOMPLETE'
