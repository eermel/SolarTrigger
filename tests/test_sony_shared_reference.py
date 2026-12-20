"""Model reference reuse and independent, digest-bound physical checks."""
import json

import pytest

from backend.sony_exposure_planner import SONY_SPEEDS
from backend.sony_wifi_profile import (
    BRACKET_DRIVE, advertised_characterization_plan, bracket_views, candidate_path,
    cell_frames, invalidate_reference_check, load_candidate, load_reference_check,
    make_candidate, reference_check, save_candidate, shutter_code, validation_plan,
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
    assert [cell_frames(c) for c, _ in selected] == [1, 3, 5, 7, 9]
    samples = [next(s for s in profile['observations'] if s['shutter'] == c[0]
                    and s.get('frames', 1) == cell_frames(c)) for c, _ in selected]
    record = reference_check(profile, B, samples, tmp_path)
    assert record['captures'] == 25 and record['status'] == 'PASS'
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
        validation_plan(profile, plan['cells'][:-1])


def test_ambiguous_legacy_references_not_silently_selected(tmp_path):
    profile, _ = fixture()
    candidate_path(A, tmp_path).write_text(json.dumps(profile))
    candidate_path(B, tmp_path).write_text(json.dumps(dict(profile, mac_address=B)))
    with pytest.raises(ValueError, match='Multiple legacy'):
        load_candidate(A, MODEL, tmp_path)


def test_runtime_reference_job_publishes_only_device_check(tmp_path):
    import time
    from backend.sony_characterization_job import SonyCharacterizationJob

    profile, plan = fixture()
    path = save_candidate(profile, tmp_path)
    before = path.read_bytes()

    class Worker:
        generation = 1

        def sony_characterization_plan(self):
            return {**plan, 'identity': {'captures': 0}}

        def sony_characterization_sample(self, cell, identity, *, generation):
            assert generation == self.generation
            sample = next(s for s in profile['observations'] if s['shutter'] == cell[0]
                          and s.get('frames', 1) == cell_frames(cell))
            return {'sample': sample, 'identity': {'captures': identity['captures'] + cell_frames(cell)}}

    class Runtime:
        owner = None

        def reserve_sony_characterization(self, locator, *, replace_existing):
            assert locator == 'sony:' + B and replace_existing
            self.owner = object()
            return self.owner, {'model': MODEL, 'mac_address': B}, Worker()

        def release_sony_characterization(self, owner):
            assert self.owner is owner
            self.owner = None

    runtime = Runtime()
    job = SonyCharacterizationJob(runtime, directory=tmp_path)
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
        assert job.snapshot()['result']['status'] == 'REFERENCE_PASS'
        assert job.snapshot()['result']['captures'] == 25
        assert runtime.owner is None
        assert path.read_bytes() == before
        assert load_reference_check(profile, B, tmp_path)['status'] == 'PASS'
    finally:
        job.shutdown(timeout=5)


def test_full_legacy_reference_remains_usable_with_compact_live_grid():
    profile, legacy = fixture(exhaustive=True)
    _, compact = fixture()
    assert len(profile['cells']) > len(compact['cells'])
    assert validation_plan(profile, compact['cells'], live_capabilities=compact['capabilities']) == validation_plan(profile, legacy['cells'])
    with pytest.raises(ValueError, match='REFERENCE_CAPABILITIES_CHANGED'):
        validation_plan(profile, compact['cells'])
