"""Lot 4: independent supervision and preservation of execution time."""
import ast
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import time

from backend.runtime_health import HostHealth, RuntimeHealthMonitor
from backend.runtime_watchdog import RuntimeWatchdog
from backend.trigger_runtime import RuntimeClock
from backend.trigger_run_journal import TriggerRunJournal
from backend.trigger_service import TriggerService, TriggerValidationError
from scripts.camera_ipc_client import CameraIpcClient

ROOT = Path(__file__).resolve().parents[1]


class Lot4Tests(unittest.TestCase):
    def test_watchdog_is_main_loop_driven_and_rate_limited(self):
        env = {"NOTIFY_SOCKET": "@test", "WATCHDOG_USEC": "60000000"}
        events = []
        now = [100.0]
        watchdog = RuntimeWatchdog(environ=env, monotonic=lambda: now[0], send=events.append)
        watchdog.ready()
        watchdog.tick()
        watchdog.tick()
        now[0] += 19.9
        watchdog.tick()
        self.assertEqual(events, ["READY=1", "WATCHDOG=1"])
        now[0] += 0.1
        watchdog.tick()
        self.assertEqual(events[-1], "WATCHDOG=1")
        self.assertEqual(len(events), 3)
        source = (ROOT / "backend/runtime_daemon.py").read_text()
        self.assertIn("def service_actions(self):", source)
        self.assertIn("watchdog.tick()", source)

    def test_watchdog_does_not_send_without_systemd(self):
        send = Mock()
        watchdog = RuntimeWatchdog(environ={}, send=send)
        watchdog.ready()
        watchdog.tick()
        send.assert_not_called()

    def test_watchdog_notification_failure_does_not_block_loop(self):
        send = Mock(side_effect=OSError("missing endpoint"))
        watchdog = RuntimeWatchdog(environ={"NOTIFY_SOCKET": "@test",
                                             "WATCHDOG_USEC": "60000000"}, send=send)
        with self.assertLogs("solartrigger-runtime", "ERROR"):
            self.assertFalse(watchdog.notify("WATCHDOG=1"))

    def test_unit_and_rollback_watchdog_configuration(self):
        for filename in ("install_solareclipse.sh", "install_standalone_runtime_service.sh"):
            unit = (ROOT / "install" / filename).read_text().split("Description=SolarTrigger Autonomous Runtime", 1)[1]
            self.assertIn("Type=notify", unit)
            self.assertIn("WatchdogSec=60s", unit)
            self.assertIn("KillMode=control-group", unit)
        updater = (ROOT / "install/solartrigger-release-update").read_text()
        self.assertIn('if [[ -f "$ACTIVE/backend/runtime_watchdog.py" ]]; then', updater)
        self.assertIn("WatchdogSec=0", updater)

    def test_execution_anchor_preserves_utc_and_ipc_deadline_after_wall_jump(self):
        now = [1000.0]
        wall = [datetime(2027, 8, 2, 9, tzinfo=timezone.utc)]
        with patch("backend.trigger_runtime.current_boot_id", return_value="boot"):
            first = RuntimeClock(wall_clock_fn=lambda: wall[0], monotonic_fn=lambda: now[0])
            first.configure()
            anchor = first.export_anchor()
            deadline = datetime(2027, 8, 2, 9, 1, tzinfo=timezone.utc)
            now[0] += 12
            wall[0] += timedelta(days=1, hours=4)
            recovered = RuntimeClock(wall_clock_fn=lambda: wall[0], monotonic_fn=lambda: now[0])
            recovered.restore_anchor(json.loads(json.dumps(anchor)))
            self.assertEqual(first.now(), recovered.now())
            self.assertEqual(recovered.now(), datetime(2027, 8, 2, 9, 0, 12))
            client = object.__new__(CameraIpcClient)
            client._clock = recovered
            with patch("scripts.camera_ipc_client.time.monotonic", return_value=now[0]):
                self.assertEqual(client._deadline_monotonic(deadline, "test"), 1060.0)

    def test_rejects_bad_or_other_boot_anchor(self):
        with patch("backend.trigger_runtime.current_boot_id", return_value="boot"):
            clock = RuntimeClock(monotonic_fn=lambda: 100.0)
            anchor = {"boot_id": "boot", "utc": "2027-08-02T09:00:00+00:00", "monotonic_s": 50}
            for invalid in (
                None, {}, dict(anchor, boot_id="old"),
                dict(anchor, monotonic_s=float("nan")), dict(anchor, monotonic_s=101),
                dict(anchor, monotonic_s=True), dict(anchor, utc="2027-08-02T09:00:00"),
            ):
                with self.subTest(anchor=invalid), self.assertRaises((ValueError, TypeError)):
                    clock.restore_anchor(invalid)

    def test_journal_preserves_clock_across_recovery_claim(self):
        with tempfile.TemporaryDirectory() as temp:
            journal = TriggerRunJournal(Path(temp) / "run.json")
            clock = RuntimeClock()
            clock.configure()
            anchor = clock.export_anchor()
            first = journal.begin_run(rig_id=1, mode="real", selected={}, clock_anchor=anchor)
            reloaded = TriggerRunJournal(journal.path)
            claimed = reloaded.claim_runtime_recovery(rig_id=1, run_id=first["run_id"])
            self.assertEqual(claimed["clock_anchor"], anchor)
            self.assertEqual(reloaded.active_entries()[0]["clock_anchor"], anchor)

    def test_recovery_checks_actual_schedule_end_against_original_clock(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            circumstances, photo = root / "circ.json", root / "photo.json"
            circumstances.write_text(json.dumps({"_date": "2027-08-02",
                "TSTART": "09:00:00", "C1": "09:10:00", "C4": "10:00:00",
                "TEND": "10:05:00"}))
            photo.write_text(json.dumps({"sequence_margin_min": 30,
                "phases": {"partial": {"interval_s": 30}, "diamond_ring": {}}}))
            service = object.__new__(TriggerService)
            service._active_circumstances_paths = {1: circumstances}
            service._active_photo_paths = {1: photo}
            clock = RuntimeClock(wall_clock_fn=lambda: datetime(2027, 8, 2, 10, 10, tzinfo=timezone.utc))
            clock.configure()
            anchor = clock.export_anchor()
            self.assertTrue(service._recovery_window_open(1, anchor))
            self.assertFalse(service._recovery_window_open(1, None))
            self.assertFalse(service._recovery_window_open(1, dict(anchor, utc="2027-08-02T10:31:00+00:00")))
            with self.assertRaises(TriggerValidationError) as caught:
                service._recovery_clock(None)
            self.assertEqual(caught.exception.code, "RECOVERY_CLOCK_UNVERIFIED")

    def test_gps_legacy_state_post_never_writes_or_syncs(self):
        tree = ast.parse((ROOT / "flask_app/app.py").read_text())
        route = next(node for node in tree.body if isinstance(node, ast.FunctionDef)
                     and node.name == "api_gps_state_set")
        route.decorator_list = []
        state = Mock()
        ns = {"jsonify": lambda value: value, "_state_store": state}
        exec(compile(ast.Module(body=[route], type_ignores=[]), "<gps route>", "exec"), ns)
        result, status = ns["api_gps_state_set"]()
        self.assertEqual(status, 405)
        self.assertEqual(result["code"], "GPS_STATE_READ_ONLY")
        self.assertEqual(state.mock_calls, [])

    def test_host_health_samples_independent_sensors(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "meminfo").write_text("MemTotal: 1048576 kB\nMemAvailable: 524288 kB\nSwapTotal: 102400 kB\nSwapFree: 51200 kB\n")
            (root / "stat").write_text("cpu 10 0 10 80 0 0 0 0\n")
            thermal = root / "temp"
            thermal.write_text("81000")
            run = Mock()
            run.return_value.stdout = "throttled=0x10001\n"
            sampler = HostHealth(root, proc=root, thermal=thermal,
                                 which=lambda _: "/usr/bin/vcgencmd", run=run)
            first = sampler.sample()
            (root / "stat").write_text("cpu 30 0 30 140 0 0 0 0\n")
            second = sampler.sample()
            self.assertEqual(first["ram_available_mib"], 512)
            self.assertEqual(first["swap_used_pct"], 50)
            self.assertEqual(second["cpu_busy_pct"], 40)
            self.assertEqual(second["temperature_c"], 81)
            self.assertTrue(second["undervoltage"])
            self.assertTrue(second["undervoltage_since_boot"])
            self.assertEqual(run.call_args.kwargs["timeout"], 2)
            thermal.unlink()
            self.assertNotIn("temperature_c", sampler.sample())

    def test_health_warning_transitions_and_unknown_are_not_recovery(self):
        monitor = RuntimeHealthMonitor(Mock(), logger=Mock())
        monitor.observe({"cpu_busy_pct": 96, "undervoltage": True})
        self.assertNotIn("cpu_busy_pct", monitor._active)
        self.assertIn("undervoltage", monitor._active)
        monitor.observe({"cpu_busy_pct": 97})
        self.assertIn("cpu_busy_pct", monitor._active)
        self.assertIn("undervoltage", monitor._active)
        monitor.observe({"cpu_busy_pct": 90, "undervoltage": False})
        self.assertIn("cpu_busy_pct", monitor._active)
        self.assertNotIn("undervoltage", monitor._active)
        monitor.observe({"cpu_busy_pct": 80})
        self.assertNotIn("cpu_busy_pct", monitor._active)


if __name__ == "__main__":
    unittest.main()
