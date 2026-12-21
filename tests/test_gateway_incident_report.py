from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ops.scripts import gateway_incident_report as report
from ops.scripts import repair_ib_gateway_runtime as repair


class IncidentReportTests(unittest.TestCase):
    def test_collects_all_known_markers_without_raw_text(self):
        text = (
            "java.net.UnknownHostException: private-host-secret\n"
            "javax.net.ssl.SSLHandshakeException: private-id-secret\n"
            "java.lang.OutOfMemoryError: private-memory-secret\n"
            "Failed to create browser: private-license-secret\n"
            "IBC: Click button: Paper Log In\n"
        )
        findings = report.safe_findings(text)
        self.assertIn("network_dns_error", findings)
        self.assertIn("tls_failure", findings)
        self.assertIn("jvm_out_of_memory", findings)
        self.assertIn("browser_license_or_render_failure", findings)
        self.assertIn("credential_login_submitted", findings)
        self.assertNotIn("secret", str(findings))

    @patch.object(report, "bounded_command", return_value=(1, "private exception"))
    def test_network_failure_returns_fixed_status(self, _run):
        self.assertEqual(report.probe("sdc1.ibllc.com", 4001), ("sdc1.ibllc.com:4001", "unreachable"))

    @patch.object(report, "bounded_command", return_value=(
        0, 'State Recv-Q Send-Q Local Address:Port Peer Address:Port Process\n'
        'ESTAB 0 0 192.0.2.4:53000 192.0.2.5:4001 users:(("java",pid=123,fd=10))\n',
    ))
    def test_socket_summary_has_no_addresses_or_pids(self, _run):
        self.assertEqual(report.socket_state_counts(), {"4001:ESTAB": 1})

    def test_gateway_version_validation_rejects_retired_build(self):
        with tempfile.TemporaryDirectory() as directory:
            jars = Path(directory) / "jars"
            jars.mkdir()
            old = jars / "jts4launch-1045.jar"
            old.touch()
            with patch.object(repair, "IB_GATEWAY_DIR", Path(directory)):
                self.assertFalse(repair.gateway_build_supported())
                with self.assertRaisesRegex(RuntimeError, "unsupported"):
                    repair.require_supported_gateway()
                old.unlink()
                (jars / "jts4launch-1053.jar").touch()
                self.assertTrue(repair.gateway_build_supported())

    def test_runtime_refresh_preserves_previous_and_skips_repeated_attempts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ibc"
            path.mkdir()
            (path / "old").touch()

            def install():
                path.mkdir()
                (path / "new").touch()

            self.assertTrue(repair.preserve_and_refresh(path, install, label="TEST"))
            self.assertTrue((path.with_name("ibc.poma-pre-recovery") / "old").exists())
            self.assertTrue((path / "new").exists())
            self.assertFalse(repair.preserve_and_refresh(path, install, label="TEST"))

    def test_runtime_refresh_rolls_back_failed_install(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ibc"
            path.mkdir()
            (path / "old").touch()

            def install():
                path.mkdir()
                (path / "partial").touch()
                raise RuntimeError("installer failure")

            self.assertFalse(repair.preserve_and_refresh(path, install, label="TEST"))
            self.assertTrue((path / "old").exists())
            self.assertFalse((path / "partial").exists())

    def test_interrupted_install_restores_previous(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ibc"
            backup = path.with_name("ibc.poma-pre-recovery")
            backup.mkdir()
            (backup / "old").touch()
            self.assertFalse(repair.preserve_and_refresh(path, lambda: None, label="TEST"))
            self.assertTrue((path / "old").exists())

    @patch.dict("os.environ", {"POMA_DEV_GATEWAY_REFRESH": "1"})
    @patch.object(repair.socket, "gethostname", return_value="poma-prd-free-tier")
    def test_runtime_refresh_refuses_production(self, _hostname):
        with self.assertRaisesRegex(RuntimeError, "non-DEV"):
            repair.verify_dev_recovery()


if __name__ == "__main__":
    unittest.main()
