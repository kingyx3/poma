import io
import tempfile
import unittest
from contextlib import redirect_stdout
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
            "Cannot connect to IBKR": "network_or_broker_connection",
            "SSL handshake error": "tls_or_certificate_error",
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
        self.assertEqual(diag.sample_dialog().category, "credentials_rejected")
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0].exists())

    @patch.object(diag.subprocess, "run")
    def test_capture_failure_does_not_return_raw_output(self, run):
        run.return_value = CompletedProcess(["scrot"], 1, b"private data", b"private error")
        self.assertEqual(diag.sample_dialog(), diag.DialogSample("screen_capture_failed"))

    @patch.object(diag.subprocess, "run")
    def test_unknown_focused_dialog_tries_sparse_full_screen(self, run):
        calls = []

        def simulate(args, **kwargs):
            calls.append(args)
            if args[0] == "scrot":
                Path(args[-1]).write_bytes(b"private screenshot")
                return CompletedProcess(args, 0, b"", b"")
            text = "Private account DU1234567" if args[-1] == "6" else "Server warning: please try again"
            return CompletedProcess(args, 0, text, "")

        run.side_effect = simulate
        sample = diag.sample_dialog()
        self.assertEqual(sample.category, "unclassified")
        self.assertEqual(sample.hints, ("account", "confirmation", "server", "timeout"))
        self.assertNotIn("DU1234567", repr(sample))
        self.assertEqual(sample.text_status, "readable")
        self.assertIn("-u", calls[0])
        self.assertEqual(calls[1][-1], "6")
        self.assertNotIn("-u", calls[2])
        self.assertEqual(calls[3][-1], "11")

    def test_gateway_java_counts_only_its_jvm_and_omits_process_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            for number, arg, cgroup in (
                ("123", b"ibcalpha.ibc.IbcGateway", "0::/system.slice/ibgateway.service\n"),
                ("456", b"ibcalpha.ibc.IbcGateway", "0::/user.slice/session-1.scope\n"),
                ("789", b"unrelated", "0::/system.slice/ibgateway.service\n"),
            ):
                directory = proc / number
                directory.mkdir()
                (directory / "cmdline").write_bytes(b"java\0" + arg + b"\0private-data\0")
                (directory / "cgroup").write_text(cgroup)
                (directory / "status").write_text("VmRSS:\t10240 kB\n")
            stream = io.StringIO()
            with redirect_stdout(stream):
                diag.print_gateway_java_status(proc)
            output = stream.getvalue()
            self.assertIn("gateway_java_process_count=2", output)
            self.assertIn("gateway_java_in_service_count=1", output)
            self.assertIn("gateway_java_outside_service_count=1", output)
            self.assertIn("gateway_java_rss_mib=20", output)
            self.assertNotIn("private-data", output)
            self.assertNotIn("session-1", output)

    def test_login_evidence_distinguishes_ui_events_from_config_keys(self):
        self.assertEqual(diag.login_evidence("ReloginAfterSecondFactorAuthenticationTimeout=yes"),
                         "no_current_login_evidence")
        text = "Click button: Paper Log In\ndetected dialog entitled: ** no title **; event=Focused"
        self.assertEqual(diag.login_evidence(text), "untitled_dialog_after_login")
        self.assertEqual(diag.login_evidence(text + "\nLogin has completed"), "login_completed_api_not_verified")
        self.assertEqual(diag.login_evidence("autorestart file found at private/path"), "cached_session_login")

    def test_build_is_inferred_from_vendor_jars_not_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jars = root / "1019" / "jars"
            jars.mkdir(parents=True)
            for name in ("jts4launch-1045.jar", "twslaunch-1045.jar", "other-1019.jar"):
                (jars / name).touch()
            launcher = root / "gatewaystart.sh"
            launcher.write_text("TWS_MAJOR_VRSN=1019\n")
            self.assertEqual(diag.installed_gateway_builds(root), (1045,))
            self.assertEqual(diag.launcher_version_label(launcher), "1019")


if __name__ == "__main__":
    unittest.main()
