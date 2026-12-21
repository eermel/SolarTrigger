"""Model reference reuse and independent, digest-bound physical checks."""
import json

import pytest

from backend.sony_exposure_planner import SONY_SPEEDS
from backend.sony_wifi_profile import (
    BRACKET_DRIVE, advertised_characterization_plan, bracket_views, candidate_path,
    cell_frames, invalidate_reference_check, load_candidate, load_reference_check,
    make_candidate, reference_check, save_candidate, shutter_code, validation_plan,
    timing_model, timing_budget, exposure_seconds, characterization_summary,
)

A = '02:00:00:00:00:01'
B = '02:00:00:00:00:02'
MODEL = 'ILCE-7M5'


def fixture(*, exhaustive=False):
    raw = [
        dict(name='IsoSensitivity', readable=True, writable=True, choices=[100]),
        dict(name='ShutterSpeed', readable=True, writable=True,
             choices=[shutter_code(s) for s, sec in SONY_SPEEDS if 1/8000 <= sec <= 30]),
        dict(name='DriveMode', readable=True, writable=True, choices=[1, *BRACKET_DRIVE.values()]),
    ]
    plan = advertised_characterization_plan(raw, exhaustive=exhaustive)
    samples = []
    for c in plan['cells']:
        frames = cell_frames(c)
        sample = dict(shutter=c[0], iso=c[1], aperture=c[2], prepare_ms=100,
                      photo_ms=1000, ready_ms=800, first_ms=200, last_ms=200,
                      command_ms=20, events_ms=[200]*frames)
        if frames > 1:
            sample.update(frames=frames, step_ev=1, predicted_views_s=bracket_views(c[0], frames))
        samples.extend([sample]*3)
    return make_candidate(A, MODEL, samples), plan


def test_legacy_reuse_and_model_publication(tmp_path):
    profile, _ = fixture()
    old = candidate_path(A, tmp_path)
    old.write_text(json.dumps(profile))
    assert load_candidate(B, MODEL, tmp_path) == profile
    assert load_reference_check(profile, B, tmp_path) == {'status': 'REQUIRED'}
    path = save_candidate(profile, tmp_path)
    assert path.parent.name == 'models'
    assert old.exists()
    assert load_candidate(B, MODEL, tmp_path)['mac_address'] == A
    with pytest.raises(FileNotFoundError):
        load_candidate(B, 'OTHER', tmp_path)


def test_reference_check_has_all_brackets_and_distinct_device_state(tmp_path):
    profile, plan = fixture()
    selected = validation_plan(profile, plan['cells'])
    assert [cell_frames(c) for c, _ in selected] == [1, 1, 1, 1, 1, 1, 3, 3, 5, 7, 9, 9]
    samples = [measurement(c) for c, _ in selected]
    record = reference_check(profile, B, samples, tmp_path)
    assert record['captures'] == 42 and record['status'] == 'PASS'
    assert record['production_ready'] is False
    assert load_reference_check(profile, A, tmp_path)['status'] == 'REQUIRED'
    assert load_reference_check(profile, B, tmp_path)['status'] == 'PASS'
    over = [dict(samples[0], photo_ms=100000), *samples[1:]]
    assert reference_check(profile, B, over, tmp_path)['status'] == 'FAIL'
    new = dict(profile, created_at_utc='different')
    save_candidate(new, tmp_path)
    assert load_reference_check(new, B, tmp_path)['status'] == 'STALE'
    invalidate_reference_check(new, B, tmp_path)
    assert load_reference_check(new, B, tmp_path)['status'] == 'INCOMPLETE'
    with pytest.raises(ValueError, match='REFERENCE_CAPABILITIES_CHANGED'):
        validation_plan(profile, [c for c in plan['cells'] if cell_frames(c) != 9])


def test_ambiguous_legacy_references_not_silently_selected(tmp_path):
    profile, _ = fixture()
    candidate_path(A, tmp_path).write_text(json.dumps(profile))
    candidate_path(B, tmp_path).write_text(json.dumps(dict(profile, mac_address=B)))
    with pytest.raises(ValueError, match='Multiple legacy'):
        load_candidate(A, MODEL, tmp_path)


def test_runtime_reference_job_validates_physical_camera_and_reuses_model(tmp_path):
    import time
    from backend.sony_characterization_job import SonyCharacterizationJob

    profile, plan = fixture()
    path = save_candidate(profile, tmp_path)
    before = path.read_bytes()

    class Worker:
        generation = 1

        def sony_characterization_plan(self, focus_mode):
            assert focus_mode == 'operator'
            return {**plan, 'identity': {'captures': 0}, 'initialization_settings': {'FocusMode': 1}}

        def sony_characterization_sample(self, cell, identity, *, generation):
            assert generation == self.generation
            sample = measurement(cell)
            return {'sample': sample, 'identity': {'captures': identity['captures'] + cell_frames(cell)}}

    class Runtime:
        owner = None

        def reserve_sony_characterization(self, locator, *, replace_existing):
            assert locator == 'sony:' + B and replace_existing
            self.owner = object()
            return self.owner, {'model': MODEL, 'mac_address': B}, Worker()

        def sony_characterization_identity(self, owner, mac):
            assert self.owner is owner and mac == B
            return 'pinned'

        def quiesce_sony_characterization(self, owner):
            assert self.owner is owner

        def release_sony_characterization(self, owner):
            assert self.owner is owner
            self.owner = None

    runtime = Runtime()
    job = SonyCharacterizationJob(runtime, directory=tmp_path)
    from tests.test_sony_wifi_production import report
    from backend.sony_wifi_qualification import load_production
    job._timed_validation = lambda *args: report()
    try:
        job.start('sony:' + B, validate_reference=True)
        for _ in range(300):
            if job.snapshot()['question']:
                break
            time.sleep(.01)
        assert job.snapshot()['question']
        job.respond(job.snapshot()['question']['id'], True)
        job._thread.join(5)
        assert not job.running
        assert job.snapshot()['result']['status'] == 'OPERATIONAL', job.snapshot()
        assert job.snapshot()['result']['captures'] == 59
        assert load_production(B, MODEL, 'pinned', tmp_path)['status'] == 'PASS'
        assert load_production(A, MODEL, 'pinned', tmp_path)['status'] != 'PASS'
        assert runtime.owner is None
        assert path.read_bytes() == before
        assert load_reference_check(profile, B, tmp_path)['status'] == 'PASS'
    finally:
        job.shutdown(timeout=5)


def measurement(cell):
    frames = cell_frames(cell)
    sample = dict(shutter=cell[0], iso=cell[1], aperture=cell[2], prepare_ms=100,
                  photo_ms=1000, ready_ms=800, first_ms=200, last_ms=200,
                  command_ms=20, events_ms=[200]*frames)
    if frames > 1:
        sample.update(frames=frames, step_ev=1, predicted_views_s=bracket_views(cell[0], frames))
    return sample


def test_full_legacy_reference_remains_usable_with_compact_live_grid(tmp_path):
    profile, legacy = fixture(exhaustive=True)
    _, compact = fixture()
    assert len(profile['cells']) > len(compact['cells'])
    selected = validation_plan(profile, compact['cells'], live_capabilities=compact['capabilities'])
    assert sum(cell_frames(c) for c, _ in selected) == 42
    assert sum(cell_frames(c) for c, _ in validation_plan(profile, compact['cells'])) == 42
    candidate_path(A, tmp_path).write_text(json.dumps(profile))
    assert characterization_summary(B, MODEL, tmp_path)['reference_check']['status'] == 'REQUIRED'
    settings = {'ShutterType': 3, 'FileType': 2}
    check = reference_check(profile, B, [measurement(c) for c, _ in selected], tmp_path,
                            live_cells=compact['cells'], live_capabilities=compact['capabilities'],
                            initialization_settings=settings)
    assert check['initialization_settings'] == settings
    assert check['status'] == 'PASS'
    assert load_reference_check(profile, B, tmp_path)['status'] == 'PASS'
    assert load_candidate(B, MODEL, tmp_path) == profile


def test_computed_budgets_for_unmeasured_exposures():
    profile, plan = fixture()
    model = timing_model(profile)
    # This Single and intermediate BRK9 center weren't in the compact grid.
    single = (shutter_code('5'), 100, 0)
    bracket = (shutter_code('1/125'), 100, 0, 9)
    assert single not in plan['cells'] and bracket not in plan['cells']
    assert timing_budget(model, single)['photo_budget_ms'] == 5000 + model['single_eclipse_overhead_ms']
    assert timing_budget(model, (shutter_code('8'), 100, 0))['photo_budget_ms'] == 8000 + model['single_eclipse_overhead_ms']
    assert timing_budget(model, (shutter_code('15'), 100, 0))['photo_budget_ms'] == 15000 + model['single_overhead_ms']
    expected = sum(bracket_views(bracket[0], 9))*1000 + model['bracket_overhead_ms'] + 8*model['bracket_inter_image_ms']
    import math
    assert timing_budget(model, bracket)['photo_budget_ms'] == math.ceil(expected)
    # The estimate is not limited to the old 8 s characterization range.
    long_bracket = (shutter_code('8'), 100, 0, 3)
    assert timing_budget(model, long_bracket)['photo_budget_ms'] == 27000 + model['bracket_overhead_ms'] + 2*model['bracket_inter_image_ms']
    with pytest.raises(ValueError, match='Unsupported finite'):
        timing_budget(model, (31 << 16 | 1, 100, 0))
    with pytest.raises(ValueError, match='Uncharacterized bracket mode'):
        timing_budget(dict(model, supported_bracket_frames=[3]), bracket)


def test_validation_tests_speeds_not_in_reference_grid(tmp_path):
    profile, compact = fixture()
    selected = validation_plan(profile, compact['cells'], live_capabilities=compact['capabilities'])
    assert any(c not in compact['cells'] for c, _ in selected)
    assert exposure_seconds(selected[0][0][0]) == 1/4000
    check = reference_check(profile, B, [measurement(c) for c, _ in selected], tmp_path,
                            live_cells=compact['cells'], live_capabilities=compact['capabilities'])
    assert check['status'] == 'PASS'
    assert load_reference_check(profile, B, tmp_path)['status'] == 'PASS'
    # Previously published exact-cell checks must not be interpreted as law checks.
    from backend.sony_wifi_profile import validation_path
    path = validation_path(B, tmp_path)
    path.write_text(json.dumps(dict(check, schema_version=1)))
    assert load_reference_check(profile, B, tmp_path)['status'] == 'STALE'


def test_cli_estimate_is_read_only():
    import contextlib
    import io
    from unittest.mock import patch
    from tools import sony_wifi_characterize as cli
    profile, _ = fixture()
    with patch.object(cli, 'SonyCameraRegistry') as registry, \
            patch.object(cli, 'load_candidate', return_value=profile), \
            contextlib.redirect_stdout(io.StringIO()) as output:
        registry.return_value.get.return_value = {'model': MODEL}
        assert cli.main(['estimate', A, '--shutter', '5']) == 0
        result = json.loads(output.getvalue())
        assert result['photo_budget_ms'] == 5000 + timing_model(profile)['single_eclipse_overhead_ms']
        assert result['production_ready'] is False
        registry.return_value.open_registered.assert_not_called()
