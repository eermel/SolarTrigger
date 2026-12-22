"""A graceful STOP may arrive during a blocking SET or prepare RPC."""
from datetime import datetime, timedelta
import threading
import unittest
from unittest.mock import Mock

from backend.phase_trigger import PhaseRuntime, build_phase_schedule
from plugins.camera.base import CaptureResult
from scripts.eclipse_trigger import run_emergency_totality


class StopAdmissionTests(unittest.TestCase):
    def test_scheduled_stop_during_phase_entry_or_settings(self):
        base = datetime(2027, 8, 2, 10)
        schedule = build_phase_schedule({
            'C1': base, 'C2': base + timedelta(hours=1),
            'C3': base + timedelta(hours=1, minutes=3),
            'C4': base + timedelta(hours=2),
        }, {'sequence_margin_min': 1, 'phases': {
            'partial': {'interval_s': 60},
            'diamond_ring': {'interval_s': 1, 'duration_s': 20, 'totality_overlap_s': 3},
            'totality': {'interval_s': 0},
        }})
        for timed in (False, True):
            for stage in ('enter', 'settings'):
                with self.subTest(timed=timed, stage=stage):
                    stop = threading.Event()
                    now = [schedule.windows[-1].start]
                    enter = Mock(side_effect=lambda _: stop.set() if stage == 'enter' else None)
                    settings = Mock(side_effect=lambda _: stop.set() if stage == 'settings' else None)
                    photo = Mock()
                    PhaseRuntime(schedule, now=lambda: now[0],
                                 wait_until=lambda t: now.__setitem__(0, t),
                                 enter_phase=enter, reconcile_phase=settings,
                                 capture=photo, log_error=Mock(), stopped=stop.is_set,
                                 reserve_future_target=timed,
                                 capture_lead_s=lambda *_: 1.6 if timed else 0).run()
                    photo.assert_not_called()
                    if stage == 'enter':
                        settings.assert_not_called()

    def test_emergency_stop_during_prepare_or_reinitialization(self):
        config = {'phases': {'totality': {'speeds': ['1/4000'], 'interval_s': 0}}}
        for stage in ('prepare', 'reinitialize', 'photo'):
            with self.subTest(stage=stage):
                stop = threading.Event()
                camera = Mock()
                def prepare(_intent):
                    if stage == 'prepare':
                        stop.set()
                    return Mock(planned_count=1, estimated_total_s=0)
                def initialize(**_settings):
                    if stage == 'reinitialize':
                        if camera.initialize.call_count == 1:
                            raise RuntimeError('initial SET failure')
                        stop.set()
                def photo(*_args, **_kwargs):
                    if stage == 'photo':
                        stop.set()
                    return CaptureResult(1, 1)
                camera.initialize.side_effect = initialize
                camera.prepare_capture.side_effect = prepare
                camera.trigger_prepared.side_effect = photo
                stats = run_emergency_totality(camera, config, {'rig_id': 1, 'photo': {}},
                                               stop, log_fn=Mock())
                expected = 0 if stage == 'prepare' else 1
                self.assertEqual(camera.trigger_prepared.call_count, expected)
                self.assertEqual(stats['photos'], expected)
                if stage == 'reinitialize':
                    self.assertEqual(camera.prepare_capture.call_count, 1)


if __name__ == '__main__':
    unittest.main()
