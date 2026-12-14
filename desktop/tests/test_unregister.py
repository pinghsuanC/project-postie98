"""
Desktop unregister: `python main.py --unregister`.

The rule under test: local identity (device.json + device_key.pem) is removed only
once the server has revoked the device (or no longer knows it). A refused unregister
(409, files still in flight) must leave it in place so the user can retry.

Run from inside desktop/:
    python -m unittest discover -s tests -v
"""

import os
import unittest
from unittest import mock

os.environ.setdefault("API_BASE_URL", "http://127.0.0.1:8000")

import main
from app.auth import device_auth_client
from app.auth.device_auth_client import DeviceAuthClient
from exceptions import ApiError

MODULE = device_auth_client


class UnregisterTests(unittest.TestCase):
    def setUp(self):
        # no network, no key file created, no device.json touched
        self.crypto = mock.patch.object(MODULE, "DeviceCrypto").start()
        self.helper = mock.patch.object(MODULE, "DeviceHelper").start()
        self.apis = mock.patch.object(MODULE, "auth_apis").start()
        self.apis.check_health.return_value = "ok"
        self.apis.get_challenge.return_value = "challenge"
        self.apis.verify_challenge.return_value = "token-123"
        self.helper.load_device_id.return_value = "device-1"
        self.addCleanup(mock.patch.stopall)

    def assert_local_identity_removed(self, removed: bool):
        self.assertEqual(self.helper.delete_device_id.called, removed)
        self.assertEqual(self.crypto.delete_key.called, removed)

    def test_success_revokes_on_server_then_removes_local_identity(self):
        self.assertTrue(DeviceAuthClient().unregister())
        self.apis.unregister_device.assert_called_once_with("token-123")
        self.assert_local_identity_removed(True)

    def test_files_in_flight_keeps_local_identity(self):
        self.apis.unregister_device.side_effect = ApiError(409, "pending files")
        self.assertFalse(DeviceAuthClient().unregister())
        self.assert_local_identity_removed(False)

    def test_unknown_or_revoked_device_only_cleans_up_locally(self):
        for status in (403, 404):
            with self.subTest(status=status):
                self.helper.reset_mock()
                self.crypto.reset_mock()
                self.apis.get_challenge.side_effect = ApiError(status, "x")
                self.assertTrue(DeviceAuthClient().unregister())
                self.apis.unregister_device.assert_not_called()
                self.assert_local_identity_removed(True)

    def test_other_server_errors_propagate_and_keep_local_identity(self):
        self.apis.unregister_device.side_effect = ApiError(500, "boom")
        with self.assertRaises(ApiError):
            DeviceAuthClient().unregister()
        self.assert_local_identity_removed(False)

    def test_not_registered_does_not_register_or_call_server(self):
        self.helper.load_device_id.return_value = None
        self.assertTrue(DeviceAuthClient().unregister())
        self.apis.register_device.assert_not_called()
        self.apis.unregister_device.assert_not_called()


class MainFlagTests(unittest.TestCase):
    def run_main(self, argv, unregister_result=True, typed="unregister"):
        with (
            mock.patch.object(main, "DeviceAuthClient") as client,
            mock.patch.object(main, "DesktopClient") as desktop,
            mock.patch("builtins.input", return_value=typed) as ask,
        ):
            client.return_value.unregister.return_value = unregister_result
            code = main.main(argv)
        return code, client, desktop, ask

    def test_no_flag_runs_normal_sync(self):
        code, client, desktop, _ = self.run_main([])
        self.assertEqual(code, 0)
        desktop.return_value.execute.assert_called_once()
        client.assert_not_called()

    def test_unregister_asks_for_confirmation(self):
        code, client, desktop, ask = self.run_main(["--unregister"])
        self.assertEqual(code, 0)
        ask.assert_called_once()
        client.return_value.unregister.assert_called_once()
        desktop.assert_not_called()

    def test_wrong_confirmation_cancels(self):
        code, client, _, _ = self.run_main(["--unregister"], typed="y")
        self.assertEqual(code, 1)
        client.assert_not_called()

    def test_refused_unregister_exits_nonzero(self):
        code, _, _, _ = self.run_main(["--unregister"], unregister_result=False)
        self.assertEqual(code, 1)

    def test_server_error_exits_nonzero(self):
        with mock.patch.object(main, "DesktopClient") as desktop:
            desktop.return_value.execute.side_effect = ApiError(500, "boom")
            self.assertEqual(main.main([]), 1)


if __name__ == "__main__":
    unittest.main()
