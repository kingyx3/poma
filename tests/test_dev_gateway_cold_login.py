from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from ops.scripts import cold_paper_gateway_login as cold
from ops.scripts import diagnose_ib_gateway_runtime as diag
from ops.scripts import gateway_auth_watchdog as watchdog
from ops.scripts import install_ibc_config_helper as installer


class ColdLoginTests(unittest.TestCase):
    def test_only_ephemeral_autorestart_tokens_are_removed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child = root / "settings"
            child.mkdir()
            token = child / "autorestart"
            token.write_text("encrypted token that must never be read")
            account_setting = child / "account.ini"
            account_setting.write_text("keep")
            unrelated = root / "jts.ini"
            unrelated.write_text("keep")
            self.assertEqual(cold.clear_autorestart_tokens(root), 1)
            self.assertFalse(token.exists())
            self.assertEqual(account_setting.read_text(), "keep")
            self.assertEqual(unrelated.read_text(), "keep")
            self.assertEqual(cold.clear_autorestart_tokens(root), 0)

    def test_reject_symlinked_token_without_touching_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            child = root / "settings"
            child.mkdir()
            target = root / "keep"
            target.write_text("keep")
            (child / "autorestart").symlink_to(target)
            with self.assertRaisesRegex(cold.RecoveryRefused, "token_not_verified"):
                cold.clear_autorestart_tokens(root)
            self.assertEqual(target.read_text(), "keep")

    @patch.object(cold.socket, "gethostname", return_value="poma-prd-free-tier")
    def test_refuses_production(self, _hostname):
        with self.assertRaisesRegex(cold.RecoveryRefused, "not_dev_host"):
            cold.verify_dev_paper()

    @patch.object(cold.socket, "gethostname", return_value="poma-dev-free-tier")
    @patch.object(cold, "mode_at", side_effect=["paper", "live"])
    def test_refuses_mismatched_broker_mode(self, *_mocks):
        with self.assertRaisesRegex(cold.RecoveryRefused, "not_paper_configuration"):
            cold.verify_dev_paper()

    @patch.object(cold.subprocess, "run", return_value=CompletedProcess([], 0, "active\n", ""))
    def test_refuses_to_clear_running_gateway(self, _run):
        with self.assertRaisesRegex(cold.RecoveryRefused, "not_stopped"):
            cold.verify_stopped()

    @patch.object(cold.subprocess, "run")
    def test_refuses_stray_gateway_process(self, run):
        run.side_effect = [CompletedProcess([], 0, "inactive\n", ""), CompletedProcess([], 0)]
        with self.assertRaisesRegex(cold.RecoveryRefused, "process_present"):
            cold.verify_stopped()

    def test_preserve_profile_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Jts"
            root.mkdir()
            (root / "jts.ini").write_text("original")
            self.assertEqual(cold.reset_profile_once(root), "original_profile_preserved")
            backup = root.with_name("Jts.poma-pre-recovery")
            self.assertEqual((backup / "jts.ini").read_text(), "original")
            self.assertEqual(list(root.iterdir()), [])
            (root / "new.ini").write_text("new")
            self.assertEqual(cold.reset_profile_once(root), "backup_already_exists")
            self.assertEqual((root / "new.ini").read_text(), "new")

    def test_profile_refuses_symlink_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "Jts"
            root.mkdir()
            (root / "jts.ini").write_text("original")
            root.with_name("Jts.poma-pre-recovery").symlink_to(root)
            with self.assertRaisesRegex(cold.RecoveryRefused, "backup_not_verified"):
                cold.reset_profile_once(root)
            self.assertEqual((root / "jts.ini").read_text(), "original")

    def test_private_trace_config_preserves_credentials(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "config.ini"
            private = Path(tmp) / "private-dialog-logs"
            conf.write_text("IbLoginId=example\nIbPassword=example-secret\nLogComponents=always\n")
            original = conf.read_text()
            cold.prepare_private_trace(conf, private)
            trace = private / "trace.ini"
            self.assertIn("LogStructureWhen=open", trace.read_text())
            self.assertIn("LogStructureScope=untitled", trace.read_text())
            self.assertNotIn("LogComponents", trace.read_text())
            self.assertEqual(trace.stat().st_mode & 0o777, 0o600)
            self.assertEqual(private.stat().st_mode & 0o777, 0o700)
            self.assertTrue((private / "trace-next-launch").is_file())
            self.assertEqual(conf.read_text(), original)
            self.assertIn("IbPassword=example-secret", trace.read_text())

    def test_private_trace_returns_fixed_category_not_text(self):
        trace = "IBC: detected dialog entitled: ** no title **; event=Opened\n"
        result = diag.classify_private_dialog(trace + "Invalid username or password: example-secret")
        self.assertEqual(result.stage, "credentials-rejected")
        self.assertEqual(result.action, "fail")
        self.assertNotIn("example-secret", str(result))
        self.assertIsNone(diag.classify_private_dialog("Configuration: Invalid username or password"))
        self.assertIsNone(diag.classify_private_dialog(
            trace + "Invalid username or password\nIBC: detected dialog entitled: ** no title **; event=Closed\n"
        ))

    def test_vendor_jar_version_wins_over_stale_launcher_label(self):
        with tempfile.TemporaryDirectory() as tmp:
            jars = Path(tmp) / "jars"
            jars.mkdir()
            (jars / "jts4launch-1045.jar").touch()
            (jars / "twslaunch-1045.jar").touch()
            self.assertEqual(installer.gateway_version_from_jars_dir(jars, "TWS_MAJOR_VRSN=1019\n"), "1045")

    def test_persistent_watchdog_backoff_survives_sliding_window(self):
        state = watchdog.State(failures=2)
        self.assertEqual(watchdog.decide(state, "unavailable", 10000), (True, "restart"))
        state.failures = 2
        self.assertEqual(watchdog.decide(state, "unavailable", 10900), (True, "restart"))
        state.failures = 2
        self.assertFalse(watchdog.decide(state, "unavailable", 14000)[0])
        self.assertTrue(watchdog.decide(state, "unavailable", 14500)[0])
        state.failures = 2
        self.assertFalse(watchdog.decide(state, "unavailable", 18100)[0])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            watchdog.save_state(path, state)
            state = watchdog.load_state(path)
        self.assertFalse(watchdog.decide(state, "unavailable", 21699)[0])
        self.assertTrue(watchdog.decide(state, "unavailable", 21700)[0])
        self.assertEqual(watchdog.decide(state, "authenticated", 21701), (False, "recovered"))
        self.assertEqual(state.incident_restarts, 0)

    def test_legacy_watchdog_state_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            path.write_text('{"failures": 2, "incident": true, "last_alert": 100, "restarts": [100]}')
            self.assertEqual(watchdog.load_state(path).incident_restarts, 0)


if __name__ == "__main__":
    unittest.main()

