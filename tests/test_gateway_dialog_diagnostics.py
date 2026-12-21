import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from ops.scripts import diagnose_gateway_dialog as diag


class GatewayDialogTests(unittest.TestCase):
    def test_known_dialogs(self):
        examples = {
            "You are using an unsupported version. Please download the latest version": "upgrade_required",
            "Account has been locked due to too many attempts": "account_locked_or_disabled",
            "Incorrect username or password": "credentials_rejected",
            "Paper Trading\nPlease acknowledge the disclaimer": "paper_disclaimer",
            "Please accept the user agreement": "consent_or_disclaimer",
            "Another active session exists": "competing_session",
            "Check your IBKR mobile app to approve the login": "mobile_authentication_hint",
            "System maintenance": "broker_maintenance",
            "Unable to connect to the server": "network_or_broker_connection",
            "Authentication failed": "login_rejected_unspecified",
            "Authenticating (trying for another 12 seconds)...": "login_in_progress",
            "Paper Log In": "login_screen",
            "Arbitrary private text DU1234567, password abc123": "unclassified",
        }
        for message, expected in examples.items():
            with self.subTest(expected=expected):
                self.assertEqual(diag.classify_dialog(message), expected)

    @patch.object(diag.subprocess, "run")
    def test_capture_and_ocr_remain_private_and_temporary(self, run):
        seen = []

        def simulate(args, **kwargs):
            if args[0] == "scrot":
                path = Path(args[-1])
                seen.append(path)
                path.write_bytes(b"private screenshot")
                self.assertTrue(path.exists())
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                return CompletedProcess(args, 0, b"", b"")
            self.assertEqual(args[0], "tesseract")
            return CompletedProcess(args, 0, "Incorrect password DU1234567", "")

        run.side_effect = simulate
        self.assertEqual(diag.sample_dialog(), "credentials_rejected")
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0].exists())

    @patch.object(diag.subprocess, "run")
    def test_capture_failure_does_not_return_raw_output(self, run):
        run.return_value = CompletedProcess(["scrot"], 1, b"private data", b"private error")
        self.assertEqual(diag.sample_dialog(), "screen_capture_failed")


if __name__ == "__main__":
    unittest.main()
