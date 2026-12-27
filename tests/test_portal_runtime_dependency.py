"""Portal lifecycle must never extend the runtime watchdog restart latency."""
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "install"


class TestPortalRuntimeDependency(unittest.TestCase):
    def test_new_unit_and_migration_dropin_use_weak_dependency(self):
        fresh = (INSTALL / "install_solareclipse.sh").read_text()
        migration = (INSTALL / "install_standalone_runtime_service.sh").read_text()
        portal = fresh.split(
            "cat > /etc/systemd/system/solareclipse.service <<EOL", 1
        )[1].split("\nEOL", 1)[0]
        migrated = migration.split(
            "cat > /etc/systemd/system/solareclipse.service.d/"
            "standalone-runtime.conf <<'EOF'", 1
        )[1].split("\nEOF", 1)[0]

        for unit in (portal, migrated):
            with self.subTest(unit=unit):
                self.assertIn("solartrigger-runtime.service", next(
                    line for line in unit.splitlines() if line.startswith("Wants=")
                ).split())
                self.assertIn("solartrigger-runtime.service", next(
                    line for line in unit.splitlines() if line.startswith("After=")
                ).split())
                self.assertFalse(any(
                    line.startswith(("Requires=", "BindsTo=", "PartOf="))
                    and "solartrigger-runtime.service" in line
                    for line in unit.splitlines()
                ))
                self.assertIn('Environment="SOLARTRIGGER_RUNTIME_CLIENT=1"', unit)
        self.assertIn('standalone-runtime.conf\nif [[ -f "$legacy_portal_dropin"', fresh)
        self.assertIn('portal_unit=/etc/systemd/system/solareclipse.service', migration)

    def test_release_update_and_rollback_apply_migration_before_daemon_reload(self):
        source = (INSTALL / "solartrigger-release-update").read_text()
        ensure = source.split("ensure_runtime_ipc_permissions() {", 1)[1].split("\n}\n", 1)[0]
        self.assertLess(ensure.index("migrate_portal_runtime_dependency"),
                        ensure.index("/usr/bin/systemctl daemon-reload"))
        for function in ("install_release", "rollback_release"):
            body = source.split(function + "() {", 1)[1].split("\n}\n", 1)[0]
            self.assertIn("ensure_runtime_ipc_permissions", body)

    def test_legacy_base_and_dropin_migration_is_idempotent_and_preserves_settings(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            units = root / "units"
            units.mkdir()
            dropins = units / "solareclipse.service.d"
            dropins.mkdir()
            base = units / "solareclipse.service"
            dropin = dropins / "standalone-runtime.conf"
            custom = dropins / "custom.conf"
            base_text = ("[Unit]\nRequires=solartrigger-runtime.service\n"
                         "Wants=network.target\nRequires=other.service\n"
                         "After=solartrigger-runtime.service\n"
                         "[Service]\nUser=airone\nExecStart=/bin/true\n")
            dropin_text = ("[Unit]\nRequires=solartrigger-runtime.service\n"
                           "Wants=solartrigger-indi.service\n[Service]\nKillMode=control-group\n")
            base.write_text(base_text)
            dropin.write_text(dropin_text)
            custom.write_text("[Service]\nRestartSec=8\n")
            base.chmod(0o640)
            helper = root / "functions.sh"
            helper.write_text((INSTALL / "solartrigger-release-update").read_text()
                              .split('case "${1:-}" in', 1)[0])

            cmd = ["bash", "-c",
                   'export SOLARTRIGGER_USER=$(id -un); '
                   'source "$1"; migrate_portal_runtime_dependency "$2"',
                   "test", str(helper), str(units)]
            first = subprocess.run(cmd, check=True, capture_output=True, text=True)
            self.assertEqual(first.stdout.count("Decoupled portal"), 2)
            self.assertEqual(base.read_text(), base_text.replace(
                "Requires=solartrigger-runtime.service", "Wants=solartrigger-runtime.service"))
            self.assertEqual(dropin.read_text(), dropin_text.replace(
                "Requires=solartrigger-runtime.service", "Wants=solartrigger-runtime.service"))
            self.assertEqual(custom.read_text(), "[Service]\nRestartSec=8\n")
            self.assertEqual(base.stat().st_mode & 0o777, 0o640)
            before = (base.stat().st_mtime_ns, dropin.stat().st_mtime_ns)
            second = subprocess.run(cmd, check=True, capture_output=True, text=True)
            self.assertEqual(second.stdout, "")
            self.assertEqual(before, (base.stat().st_mtime_ns, dropin.stat().st_mtime_ns))

    def test_missing_unit_is_noop(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            helper = root / "functions.sh"
            helper.write_text((INSTALL / "solartrigger-release-update").read_text()
                              .split('case "${1:-}" in', 1)[0])
            subprocess.run(["bash", "-c",
                            'export SOLARTRIGGER_USER=$(id -un); '
                            'source "$1"; migrate_portal_runtime_dependency "$2"',
                            "test", str(helper), str(root / "absent")], check=True)
            self.assertFalse((root / "absent").exists())


if __name__ == "__main__":
    unittest.main()
