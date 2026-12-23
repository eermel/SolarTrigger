"""Portable installer checks without the proprietary SDK or a camera."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from install import build_sony_runtime as installer


class SonyRuntimeInstallTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.release = self.root / "release"
        self.release.mkdir()
        self.sdk = self.root / "sdk"
        self.manifest = self.release / "RELEASE_MANIFEST.json"
        self.original = {"files": {"app.py": {"sha256": "unchanged"}}}
        self.manifest.write_text(json.dumps(self.original))
        for name in installer.SOURCE_FILES:
            path = self.source / installer.SOURCE / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("test source")

    def test_optional_sdk_and_required_sdk(self):
        self.assertFalse(installer.prepare_runtime(self.source, self.release, self.sdk))
        with self.assertRaisesRegex(RuntimeError, "SDK is missing"):
            installer.prepare_runtime(self.source, self.release, self.sdk, require=True)
        self.assertEqual(json.loads(self.manifest.read_text()), self.original)
        self.assertFalse((self.release / installer.OUTPUT).exists())

    @staticmethod
    def _fake_build(source, sdk, work, bundle):
        assert (source / "src/bridge.cpp").is_file()
        bundle.mkdir()
        binary = bundle / installer.BRIDGE
        binary.write_bytes(b"native")
        binary.chmod(0o755)
        (bundle / "libCr_Core.so").write_bytes(b"local sdk")

    def test_build_records_derived_files_only(self):
        self.sdk.mkdir()
        with patch.object(installer, "_trusted_sdk"), \
             patch.object(installer, "_build", side_effect=self._fake_build), \
             patch.object(installer, "_probe") as probe:
            self.assertTrue(installer.prepare_runtime(self.source, self.release, self.sdk))
        probe.assert_called_once()
        manifest = json.loads(self.manifest.read_text())
        self.assertEqual(manifest["files"]["app.py"], self.original["files"]["app.py"])
        path = installer.OUTPUT / installer.BRIDGE
        self.assertEqual(manifest["files"][path.as_posix()]["sha256"], hashlib.sha256(b"native").hexdigest())
        self.assertTrue((self.release / installer.OUTPUT / "libCr_Core.so").exists())
        self.assertFalse((self.release / "cmake").exists())

    def test_failed_probe_does_not_publish_runtime(self):
        self.sdk.mkdir()
        with patch.object(installer, "_trusted_sdk"), \
             patch.object(installer, "_build", side_effect=self._fake_build), \
             patch.object(installer, "_probe", side_effect=RuntimeError("native hello failed")):
            with self.assertRaisesRegex(RuntimeError, "native hello failed"):
                installer.prepare_runtime(self.source, self.release, self.sdk)
        self.assertFalse((self.release / installer.OUTPUT).exists())
        self.assertEqual(json.loads(self.manifest.read_text()), self.original)

    def test_compiler_failure_does_not_publish_runtime(self):
        self.sdk.mkdir()
        with patch.object(installer, "_trusted_sdk"), \
             patch.object(installer, "_build", side_effect=RuntimeError("compile failed")):
            with self.assertRaisesRegex(RuntimeError, "compile failed"):
                installer.prepare_runtime(self.source, self.release, self.sdk)
        self.assertFalse((self.release / installer.OUTPUT).exists())
        self.assertEqual(json.loads(self.manifest.read_text()), self.original)


if __name__ == "__main__":
    unittest.main()
