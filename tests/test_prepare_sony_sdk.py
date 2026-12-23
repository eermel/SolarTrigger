"""SDK preparation tests: fake vendor ZIPs, no SDK, root or camera required."""
import hashlib
import io
from pathlib import Path
import stat
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from install import prepare_sony_sdk as installer


def elf(machine=183):
    header = bytearray(b"\x7fELF\x02\x01" + b"\x00" * 14)
    struct.pack_into("<HH", header, 16, 3, machine)
    return bytes(header)


def zip_link(name, target):
    info = zipfile.ZipInfo(name)
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    return info, target


class PrepareSonySdkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.sdk = self.root / "store" / "SimpleCli"
        self.sdk.parent.mkdir()
        self.archive = self.root / "official.zip"
        # Temporary paths and tests run as an unprivileged user in CI.
        for name in ("_create_store", "verify_existing"):
            patcher = patch.object(installer, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(installer, "_architecture", return_value="aarch64")
        patcher.start()
        self.addCleanup(patcher.stop)

    def create_archive(self, *, extra=(), machine=183, include_header=True):
        inner = io.BytesIO()
        with zipfile.ZipFile(inner, "w") as archive:
            if include_header:
                archive.writestr("app/CRSDK/CameraRemote_SDK.h", "header")
            archive.writestr("app/CRSDK/CrDeviceProperty.h", "properties")
            archive.writestr("external/crsdk/libCr_Core.so", elf(machine))
            archive.writestr("external/crsdk/CrAdapter/libAdapter.so", "adapter")
            archive.writestr("app/main.cpp", "not needed")
            for name, value in extra:
                archive.writestr(name, value)
        with zipfile.ZipFile(self.archive, "w") as archive:
            archive.writestr("SimpleCli.zip", inner.getvalue())
            archive.writestr("RemoteSampleApp.pdf", "not needed")
        return hashlib.sha256(self.archive.read_bytes()).hexdigest()

    def test_extracts_only_headers_and_complete_libraries(self):
        digest = self.create_archive(extra=[
            zip_link("external/crsdk/libAlias.so", "libCr_Core.so"),
            zip_link("external/crsdk/libAlias2.so", "libAlias.so"),
        ])
        installer.install_sdk(self.archive, digest, self.sdk)
        self.assertTrue((self.sdk / "app/CRSDK/CameraRemote_SDK.h").is_file())
        self.assertTrue((self.sdk / "external/crsdk/CrAdapter/libAdapter.so").is_file())
        self.assertEqual((self.sdk / "external/crsdk/libAlias2.so").read_bytes(), elf())
        self.assertFalse((self.sdk / "external/crsdk/libAlias2.so").is_symlink())
        self.assertFalse((self.sdk / "app/main.cpp").exists())
        self.assertFalse((self.sdk / "SimpleCli.zip").exists())
        self.assertEqual(stat.S_IMODE((self.sdk / "external/crsdk/libAlias.so").stat().st_mode), 0o644)
        self.assertEqual(list(self.sdk.parent.iterdir()), [self.sdk])

    def test_checksum_is_checked_before_extraction(self):
        self.create_archive()
        with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
            installer.install_sdk(self.archive, "f" * 64, self.sdk)
        self.assertFalse(self.sdk.exists())

    def test_mismatched_architecture_not_installed(self):
        digest = self.create_archive(machine=62)
        with self.assertRaisesRegex(RuntimeError, "does not match"):
            installer.install_sdk(self.archive, digest, self.sdk)
        self.assertFalse(self.sdk.exists())

    def test_missing_header_not_installed(self):
        digest = self.create_archive(include_header=False)
        with self.assertRaisesRegex(RuntimeError, "Missing Sony SDK file"):
            installer.install_sdk(self.archive, digest, self.sdk)
        self.assertFalse(self.sdk.exists())

    def test_traversal_not_installed(self):
        digest = self.create_archive(extra=[("external/crsdk/../../escape", "bad")])
        with self.assertRaisesRegex(RuntimeError, "Unsafe ZIP member"):
            installer.install_sdk(self.archive, digest, self.sdk)
        self.assertFalse(self.sdk.exists())
        self.assertFalse((self.root / "escape").exists())

    def test_escaping_symlink_not_installed(self):
        digest = self.create_archive(extra=[zip_link("external/crsdk/escape", "../../../outside")])
        with self.assertRaisesRegex(RuntimeError, "escapes"):
            installer.install_sdk(self.archive, digest, self.sdk)
        self.assertFalse(self.sdk.exists())

    def test_cyclic_symlink_not_installed(self):
        digest = self.create_archive(extra=[
            zip_link("external/crsdk/a", "b"),
            zip_link("external/crsdk/b", "a"),
        ])
        with self.assertRaisesRegex(RuntimeError, "Cyclic"):
            installer.install_sdk(self.archive, digest, self.sdk)
        self.assertFalse(self.sdk.exists())

    def test_does_not_replace_existing_sdk(self):
        digest = self.create_archive()
        self.sdk.mkdir()
        marker = self.sdk / "existing"
        marker.write_text("unchanged")
        with self.assertRaisesRegex(RuntimeError, "already installed"):
            installer.install_sdk(self.archive, digest, self.sdk)
        self.assertEqual(marker.read_text(), "unchanged")

    def test_reference_digest_and_custom_archives(self):
        self.assertEqual(installer._expected_digest(Path(installer.ARM_ARCHIVE), None, "aarch64"),
                         installer.ARM_SHA256)
        with self.assertRaisesRegex(RuntimeError, "recorded"):
            installer._expected_digest(Path(installer.ARM_ARCHIVE), "a" * 64, "aarch64")
        with self.assertRaisesRegex(RuntimeError, "Provide"):
            installer._expected_digest(Path("another.zip"), None, "x86_64")
        self.assertEqual(installer._expected_digest(Path("another.zip"), "B" * 64, "x86_64"), "b" * 64)

    def test_installer_prepares_before_install_and_requires_native_bridge(self):
        script = (Path(__file__).resolve().parents[1] / "install/install_solareclipse.sh").read_text()
        self.assertLess(script.index('step "STEP 3d'), script.index('step "STEP 4'))
        self.assertLess(script.index('step "STEP 5b'), script.index("Bootstrap release manifest finalized"))
        self.assertIn('"$SONY_SDK_HELPER" --check', script)
        self.assertIn('"$PACKAGE_DIR" "$RELEASE_DIR" --require', script)
        self.assertIn("Sony Wi-Fi camera SDK skipped by operator.", script)


class SonySdkDownloadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.destination = self.root / installer.ARM_ARCHIVE
        self.payload = b"pinned test archive"
        for name, value in (
            ("_architecture", "aarch64"),
            ("ARM_SHA256", hashlib.sha256(self.payload).hexdigest()),
        ):
            patcher = (patch.object(installer, name, return_value=value)
                       if name == "_architecture" else patch.object(installer, name, value))
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_wget(self, codes, payload=None):
        calls = []

        def run(command, *, timeout, check):
            calls.append(command)
            self.assertEqual(command[-1], installer.ARM_MIRROR)
            self.assertIn("--no-config", command)
            self.assertIn("--no-netrc", command)
            self.assertIn("--max-redirect=0", command)
            self.assertEqual(timeout, 1800)
            code = codes.pop(0)
            Path(command[command.index("-O") + 1]).write_bytes(
                self.payload if payload is None else payload
            )
            result = subprocess.CompletedProcess(command, code)
            if check:
                result.check_returncode()
            return result
        return run, calls

    def test_https_success_never_disables_certificates(self):
        run, calls = self.fake_wget([0])
        with patch.object(installer.subprocess, "run", side_effect=run):
            installer.download_arm64_archive(self.destination)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("--no-check-certificate", calls[0])
        self.assertEqual(self.destination.read_bytes(), self.payload)
        self.assertEqual(list(self.root.iterdir()), [self.destination])

    def test_tls_verification_failure_retries_only_pinned_mirror(self):
        run, calls = self.fake_wget([5, 0])
        with patch.object(installer.subprocess, "run", side_effect=run):
            installer.download_arm64_archive(self.destination)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("--no-check-certificate", calls[0])
        self.assertIn("--no-check-certificate", calls[1])
        self.assertEqual(self.destination.read_bytes(), self.payload)

    def test_fallback_with_wrong_digest_never_publishes(self):
        run, calls = self.fake_wget([5, 0], payload=b"modified archive")
        with patch.object(installer.subprocess, "run", side_effect=run):
            with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                installer.download_arm64_archive(self.destination)
        self.assertEqual(len(calls), 2)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_ordinary_download_error_does_not_bypass_tls(self):
        run, calls = self.fake_wget([4])
        with patch.object(installer.subprocess, "run", side_effect=run):
            with self.assertRaises(subprocess.CalledProcessError):
                installer.download_arm64_archive(self.destination)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("--no-check-certificate", calls[0])
        self.assertFalse(self.destination.exists())

    def test_existing_archive_not_overwritten(self):
        self.destination.write_bytes(b"existing")
        with patch.object(installer.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "already exists"):
                installer.download_arm64_archive(self.destination)
            run.assert_not_called()
        self.assertEqual(self.destination.read_bytes(), b"existing")

    def test_x86_cannot_download_arm_archive(self):
        with patch.object(installer, "_architecture", return_value="x86_64"), \
                patch.object(installer.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "only the pinned ARM64"):
                installer.download_arm64_archive(self.destination)
            run.assert_not_called()

    def test_installer_requires_mirror_consent_and_runs_download_unprivileged(self):
        script = (Path(__file__).resolve().parents[1] / "install/install_solareclipse.sh").read_text()
        self.assertIn("Have you accepted Sony's licence and authorize downloading", script)
        self.assertIn('sudo -u "$CURRENT_USER" -H /usr/bin/python3 -I "$SONY_SDK_HELPER"', script)
        self.assertIn('--download-arm64 "$SONY_ARCHIVE"', script)
        self.assertLess(script.index('DO_SONY_DOWNLOAD'), script.index('--download-arm64 "$SONY_ARCHIVE"'))
        self.assertLess(script.index('--download-arm64 "$SONY_ARCHIVE"'),
                        script.index('/usr/bin/python3 -I "$SONY_SDK_HELPER" "$SONY_ARCHIVE"'))


if __name__ == "__main__":
    unittest.main()
