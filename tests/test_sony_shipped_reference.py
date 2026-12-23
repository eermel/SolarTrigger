"""The distributed, provenance-preserving reference is never device admission."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend import sony_wifi_profile as profile
from backend.sony_wifi_qualification import load_production

MODEL = "ILCE-7M5"
NEW_MAC = "02:00:00:00:00:99"
DIGEST = "b1130e81d956634b4a7f282de467edafcadfa884d860124155b1f052e51b64a5"


class ShippedSonyReferenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name) / "persistent"
        self.directory.mkdir()
        patcher = patch.object(profile, "DIRECTORY", self.directory)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.path = profile.reference_path(MODEL, profile.SHIPPED_REFERENCE_DIRECTORY)
        self.shipped = json.loads(self.path.read_text())

    def test_exact_recorded_measurements_and_cross_camera_reuse(self):
        result = profile.load_candidate(NEW_MAC, MODEL, self.directory)
        self.assertEqual(profile.reference_digest(result), DIGEST)
        self.assertEqual(len(result["cells"]), 70)
        self.assertEqual(len(result["observations"]), 210)
        self.assertEqual(sum(row.get("frames", 1) for row in result["observations"]), 426)
        self.assertNotEqual(result["mac_address"], NEW_MAC)
        law = profile.timing_model(result)
        self.assertEqual(law["set_overhead_ms"], 1000)
        self.assertEqual(law["single_eclipse_overhead_ms"], 2000)
        self.assertEqual(law["bracket_overhead_ms"], 1750)
        self.assertEqual(law["bracket_inter_image_ms"], 200)
        # Reconstruct the reference-check selection from the measured SDK
        # capabilities, not invented exposure choices.
        raw = [dict(name=name, **properties)
               for name, properties in result["advertised_capabilities"].items()]
        plan = profile.advertised_characterization_plan(raw)
        selected = profile.validation_plan(result, plan["cells"],
                                           live_capabilities=plan["capabilities"])
        self.assertEqual(sum(profile.cell_frames(cell) for cell, _ in selected), 42)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_shipped_reference_does_not_grant_physical_qualification(self):
        summary = profile.characterization_summary(NEW_MAC, MODEL, self.directory)
        self.assertEqual(summary["qualification"], "CANDIDATE")
        self.assertEqual(summary["reference_check"]["status"], "REQUIRED")
        self.assertEqual(load_production(NEW_MAC, MODEL, "test-identity", self.directory),
                         {"status": "REQUIRED"})

    def test_valid_local_model_reference_overrides_shipped_reference(self):
        local = dict(self.shipped, created_at_utc="2026-12-23T00:00:00+00:00")
        profile.save_candidate(local, self.directory)
        self.assertEqual(profile.load_candidate(NEW_MAC, MODEL, self.directory), local)
        self.assertEqual(profile.reference_digest(self.shipped), DIGEST)

    def test_valid_legacy_reference_overrides_shipped_reference(self):
        local = dict(self.shipped, created_at_utc="2026-12-23T00:00:00+00:00")
        legacy = profile.candidate_path(local["mac_address"], self.directory)
        legacy.write_text(json.dumps(local))
        self.assertEqual(profile.load_candidate(NEW_MAC, MODEL, self.directory), local)

    def test_invalid_local_model_not_silently_replaced(self):
        local = profile.reference_path(MODEL, self.directory)
        local.parent.mkdir()
        local.write_text("{}")
        with self.assertRaises((ValueError, KeyError)):
            profile.load_candidate(NEW_MAC, MODEL, self.directory)

    def test_no_fallback_for_unrelated_model_or_temporary_validation_store(self):
        with self.assertRaises(FileNotFoundError):
            profile.load_candidate(NEW_MAC, "ILCE-OTHER", self.directory)
        with self.assertRaises(FileNotFoundError):
            profile.load_candidate(NEW_MAC, MODEL, self.directory / "stage")


if __name__ == "__main__":
    unittest.main()
