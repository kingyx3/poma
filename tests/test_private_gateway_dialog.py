import struct
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from ops.scripts import send_private_gateway_dialog as diag


def fake_png(width=320, height=200):
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", width, height)


class PrivateGatewayDialogTests(unittest.TestCase):
    def test_sensitive_and_unreadable_modal_text_is_rejected(self):
        for text in (
            "Please enter your password again",
            "Please approve in your mobile app",
            "Your one time code is 438927",
            "Account DU1234567 is unavailable",
            "Paper Log In",
            "Authentication is still in progress",
            "Please scan the QR code",
            "No text",
        ):
            with self.subTest(text=text):
                self.assertFalse(diag.safe_ocr_text(text))
        self.assertTrue(diag.safe_ocr_text("An unexpected problem occurred. Please try again later."))

    @patch.object(diag, "call_telegram")
    def test_get_chat_must_match_private_recipient(self, call):
        call.return_value = {"id": 123, "type": "private"}
        self.assertTrue(diag.private_chat_verified("test-token", "123"))
        call.return_value = {"id": 123, "type": "group"}
        self.assertFalse(diag.private_chat_verified("test-token", "123"))
        call.return_value = {"id": 321, "type": "private"}
        self.assertFalse(diag.private_chat_verified("test-token", "123"))

    @patch.object(diag, "call_telegram")
    def test_send_photo_uses_protected_content_and_one_attempt(self, call):
        call.return_value = {"chat": {"type": "private", "id": 123}}
        self.assertTrue(diag.send_photo("test-token", "123", fake_png()))
        call.assert_called_once()
        args = call.call_args.args
        self.assertEqual(args[1], "sendPhoto")
        self.assertIn(b'name="protect_content"\r\n\r\ntrue', args[2])
        self.assertIn(fake_png(), args[2])

    @patch.object(diag, "api_socket_open", return_value=False)
    @patch.object(diag, "verified_modal", return_value=diag.Modal("0x123", 320, 200))
    @patch.object(diag.subprocess, "run")
    def test_only_focused_exact_crop_is_returned_and_deleted(self, run, modal, socket_check):
        paths = []

        def simulate(args, **kwargs):
            if args[0] == "scrot":
                self.assertIn("-u", args)
                path = Path(args[-1])
                paths.append(path)
                path.write_bytes(fake_png())
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
                return CompletedProcess(args, 0, b"", b"")
            return CompletedProcess(args, 0, "An unexpected problem occurred. Please try again later.", "")

        run.side_effect = simulate
        self.assertEqual(diag.capture_verified_dialog(), fake_png())
        self.assertEqual(modal.call_count, 3)
        socket_check.assert_called_once()
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())

    @patch.object(diag, "verified_modal", return_value=diag.Modal("0x123", 320, 200))
    @patch.object(diag.subprocess, "run")
    def test_fullscreen_crop_is_rejected(self, run, _modal):
        def simulate(args, **kwargs):
            Path(args[-1]).write_bytes(fake_png(1280, 1024))
            return CompletedProcess(args, 0, b"", b"")

        run.side_effect = simulate
        with self.assertRaisesRegex(diag.DiagnosticError, "focused_modal_crop_not_verified"):
            diag.capture_verified_dialog()
        run.assert_called_once()

    @patch.object(diag, "verified_modal", side_effect=[diag.Modal("0x123", 320, 200), diag.Modal("0x456", 320, 200)])
    @patch.object(diag.subprocess, "run")
    def test_changed_focus_is_rejected_before_ocr(self, run, _modal):
        def simulate(args, **kwargs):
            Path(args[-1]).write_bytes(fake_png())
            return CompletedProcess(args, 0, b"", b"")

        run.side_effect = simulate
        with self.assertRaisesRegex(diag.DiagnosticError, "focused_modal_changed"):
            diag.capture_verified_dialog()
        run.assert_called_once()

    @patch.object(diag, "active_window", return_value="0x999")
    @patch.object(diag, "input_focus", return_value="0x123")
    @patch.object(diag, "gateway_pid_verified", return_value=True)
    @patch.object(diag, "x_output")
    def test_java_dialog_without_transient_property_uses_real_input_focus(self, output, *_mocks):
        output.side_effect = [
            'WM_CLASS(STRING) = "sun-awt-X11-XDialogPeer", "ibcalpha-ibc-IbcGateway"',
            "Width: 320\nHeight: 200\nMap State: IsViewable",
        ]
        self.assertEqual(diag.verified_modal(), diag.Modal("0x123", 320, 200))
        self.assertEqual(output.call_args_list[0].args[0][2], "0x123")

    @patch.object(diag, "active_window", return_value="0x123")
    @patch.object(diag, "input_focus", return_value="0x123")
    @patch.object(diag, "gateway_pid_verified", return_value=True)
    @patch.object(diag, "x_output", return_value='WM_CLASS(STRING) = "sun-awt-X11-XFramePeer"')
    def test_java_main_frame_is_never_treated_as_modal(self, *_mocks):
        with self.assertRaisesRegex(diag.DiagnosticError, "not_verified_modal"):
            diag.verified_modal()

    @patch.object(diag, "active_window", return_value="0x123")
    @patch.object(diag, "input_focus", return_value="0x123")
    @patch.object(diag, "gateway_pid_verified", return_value=False)
    @patch.object(diag, "x_output", return_value="_NET_WM_WINDOW_TYPE_DIALOG")
    def test_unrelated_dialog_is_never_sent(self, *_mocks):
        with self.assertRaisesRegex(diag.DiagnosticError, "owner_not_verified"):
            diag.verified_modal()

    @patch.object(diag, "active_window", return_value="0x123")
    @patch.object(diag, "input_focus", return_value="0x123")
    @patch.object(diag, "gateway_pid_verified", side_effect=[False, True])
    @patch.object(diag, "x_output")
    def test_verified_gateway_transient_without_ewmh_type_or_java_class_is_accepted(self, output, *_mocks):
        output.side_effect = [
            'WM_TRANSIENT_FOR(WINDOW): window id # 0x456\nWM_CLASS(STRING) = "Other", "Other"',
            "_NET_WM_PID(CARDINAL) = 123",
            "Width: 320\nHeight: 200\nMap State: IsViewable",
        ]
        self.assertEqual(diag.verified_modal(), diag.Modal("0x123", 320, 200))
        self.assertEqual(output.call_args_list[1].args[0][2], "0x456")

    @patch.object(diag, "active_window", return_value="0x999")
    @patch.object(diag, "input_focus", return_value="0x123")
    @patch.object(diag, "gateway_pid_verified", return_value=True)
    @patch.object(diag, "x_output", return_value="WM_TRANSIENT_FOR(WINDOW): window id # 0x456")
    def test_transient_without_matching_active_focus_is_rejected(self, *_mocks):
        with self.assertRaisesRegex(diag.DiagnosticError, "not_verified_modal"):
            diag.verified_modal()

    @patch.object(diag, "active_window", return_value="0x123")
    @patch.object(diag, "input_focus", return_value="0x123")
    @patch.object(diag, "gateway_pid_verified", return_value=False)
    @patch.object(diag, "x_output", return_value="WM_TRANSIENT_FOR(WINDOW): window id # 0x456")
    def test_unowned_transient_is_rejected(self, *_mocks):
        with self.assertRaisesRegex(diag.DiagnosticError, "owner_not_verified"):
            diag.verified_modal()

    @patch.object(diag, "send_photo")
    @patch.object(diag, "send_notice", return_value=True)
    @patch.object(
        diag, "capture_verified_dialog", side_effect=diag.DiagnosticError("focused_window_not_verified_modal"),
    )
    @patch.object(diag, "private_chat_verified", return_value=True)
    @patch.object(diag, "read_config", return_value=("test-token", "123"))
    @patch.object(diag, "api_socket_open", return_value=False)
    @patch.object(diag.shutil, "which", return_value="/usr/bin/test-tool")
    @patch.object(diag.socket, "gethostname", return_value="poma-dev-free-tier")
    def test_refused_photo_sends_only_fixed_notice(self, *_mocks):
        notice, photo = _mocks[-2:]
        self.assertEqual(diag.main(), 1)
        notice.assert_called_once_with("test-token", "123", "focused_window_not_verified_modal")
        photo.assert_not_called()

    @patch.object(diag, "send_photo")
    @patch.object(diag, "send_notice", return_value=True)
    @patch.object(diag, "private_chat_verified", return_value=True)
    @patch.object(diag, "read_config", return_value=("test-token", "123"))
    @patch.object(diag.shutil, "which", return_value=None)
    @patch.object(diag.socket, "gethostname", return_value="poma-dev-free-tier")
    def test_missing_capture_tools_still_deliver_a_notice(self, *_mocks):
        notice, photo = _mocks[-2:]
        self.assertEqual(diag.main(), 1)
        notice.assert_called_once_with("test-token", "123", "dialog_tools_missing_enable_install_ocr_tools")
        photo.assert_not_called()

    def test_config_disallows_live_trading_and_group_chat_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("TRADING_MODE=live\n")
            with self.assertRaisesRegex(diag.DiagnosticError, "non_paper"):
                diag.read_config(path)
            fake_token = "123456:" + "x" * 35
            path.write_text(f"TRADING_MODE=paper\nTELEGRAM_BOT_TOKEN={fake_token}\nTELEGRAM_CHAT_ID=-123\n")
            with self.assertRaisesRegex(diag.DiagnosticError, "not_private_numeric"):
                diag.read_config(path)

    @patch.object(diag, "send_photo")
    @patch.object(diag, "capture_verified_dialog")
    @patch.object(diag, "private_chat_verified", return_value=False)
    @patch.object(diag, "read_config", return_value=("test-token", "123"))
    @patch.object(diag, "api_socket_open", return_value=False)
    @patch.object(diag.shutil, "which", return_value="/usr/bin/test-tool")
    @patch.object(diag.socket, "gethostname", return_value="poma-dev-free-tier")
    def test_group_destination_prevents_any_capture_or_send(self, *_mocks):
        send = _mocks[-1]
        capture = _mocks[-2]
        self.assertEqual(diag.main(), 1)
        capture.assert_not_called()
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
