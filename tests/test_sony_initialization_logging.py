"""Initial waiting is observational, never permission to capture."""
import unittest
from unittest.mock import patch

from scripts.camera_ipc_client import CameraIpcClient, CameraIpcError
from scripts.fanout_camera_adapter import FanoutCameraAdapter


class SonyInitializationLoggingTests(unittest.TestCase):
    def setUp(self):
        self.logs = []
        self.client = CameraIpcClient("/unused", "secret", log_fn=self.logs.append)

    def call_with_error(self, operation, code, **kwargs):
        response = {"ok": False, "error": {"code": code, "message": "worker unavailable"}}
        with patch("scripts.camera_ipc_client.socket.socket"), patch.object(
            self.client, "_read_response", return_value=response
        ):
            with self.assertRaises(CameraIpcError) as caught:
                getattr(self.client, operation)(1, **kwargs)
        self.assertEqual(caught.exception.code, code)
        self.assertTrue(caught.exception.logged)

    def test_prestart_busy_is_informational_but_still_rejected(self):
        self.call_with_error("initialize", "BUSY", allow_initialization_pending=True)
        self.assertEqual(self.logs, [
            "INFO Camera initialization in progress; rig_id=1; awaiting confirmation"
        ])

    def test_other_initialization_fault_remains_error(self):
        self.call_with_error("initialize", "CAMERA_INIT_FAILED", allow_initialization_pending=True)
        self.assertIn("CAMERA_IPC_ERROR code=CAMERA_INIT_FAILED", self.logs[0])

    def test_normal_initialization_busy_remains_error(self):
        self.call_with_error("initialize", "BUSY")
        self.assertIn("CAMERA_IPC_ERROR code=BUSY", self.logs[0])

    def test_adapter_does_not_authorize_capture_or_log_twice(self):
        response = {"ok": False, "error": {"code": "BUSY", "message": "worker unavailable"}}
        with patch.object(self.client, "list_active_camera_rigs", return_value={"rig_ids": [1]}), \
             patch("scripts.camera_ipc_client.socket.socket"), \
             patch.object(self.client, "_read_response", return_value=response):
            adapter = FanoutCameraAdapter(self.client, log_fn=self.logs.append)
            try:
                with self.assertRaisesRegex(RuntimeError, "code=BUSY"):
                    adapter.initialize(allow_initialization_pending=True)
            finally:
                adapter.close()
        self.assertEqual(len(self.logs), 1)
        self.assertIn("initialization in progress", self.logs[0])

    def test_successful_initialization_unchanged(self):
        with patch("scripts.camera_ipc_client.socket.socket"), patch.object(
            self.client, "_read_response", return_value={"ok": True, "result": {"ready": True}}
        ):
            self.assertEqual(self.client.initialize(1, allow_initialization_pending=True), {"ready": True})
        self.assertEqual(self.logs, [])
