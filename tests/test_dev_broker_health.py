"""Safety and evidence contract for the DEV-only scheduled health canary."""
from __future__ import annotations

import copy
import datetime as dt
import json
import sys
from types import SimpleNamespace
from unittest.mock import patch

from ops.scripts import dev_broker_health as health


def repair_candidate():
    return {
        "paper_guard": True,
        "authentication": "unavailable",
        "builds": [1045],
        "api_ports": {"7497": False},
        "units": {unit: "active" for unit in health.UNITS},
        "resources": {"disk_free_mib": 2048},
        "network": {"ndc1.ibllc.com": True},
        "dialog": "upgrade_required",
    }


def category(checks):
    return health.classify(checks, 1051)[0]


def test_old_build_only_is_repairable():
    assert category(repair_candidate()) == "repairable_obsolete_gateway"


def test_never_repair_live_unknown_multiple_builds_or_busy():
    for overrides in (
        {"paper_guard": False},
        {"authentication": "busy"},
        {"authentication": "probe_error"},
        {"authentication": "disabled"},
        {"builds": []},
        {"builds": [1045, 1053]},
        {"builds": [1053]},
        {"api_ports": {}},
        {"api_ports": {"7497": True}},
        {"resources": {"disk_free_mib": 256}},
        {"network": {}},
        {"dialog": "credentials_rejected"},
        {"dialog": "mobile_authentication_hint"},
        {"dialog": "account_locked_or_disabled"},
        {"units": {"docker": "failed", "poma-gateway-watchdog.timer": "active"}},
    ):
        row = repair_candidate()
        row.update(overrides)
        assert category(row) != "repairable_obsolete_gateway", overrides


def test_working_session_does_not_get_restarted():
    row = repair_candidate()
    row.update(authentication="authenticated", builds=[1053], broker_audit={"status": "complete"},
               readiness_preview={"status": "complete"},
               api_ports={"7497": True}, cron={"monitor": 1, "reconcile": 1},
               reconcile={"log_age_seconds": 120, "recent_successes": 20, "recent_failures": 0})
    assert category(row) == "healthy"
    for overrides in ({"cron": {"monitor": 0, "reconcile": 0}},
                      {"reconcile": {"log_age_seconds": 700, "recent_successes": 1, "recent_failures": 0}},
                      {"builds": [1045]}, {"broker_audit": {"status": "failed"}}):
        changed = copy.deepcopy(row)
        changed.update(overrides)
        assert category(changed) == "authenticated_but_degraded"


def test_strict_paper_guard_has_no_default_or_duplicate():
    assert health.paper_config("TRADING_MODE=paper\nALLOW_LIVE_TRADING=false\n")
    for text in ("", "TRADING_MODE=paper", "TRADING_MODE=live\nALLOW_LIVE_TRADING=false",
                 "TRADING_MODE=paper\nALLOW_LIVE_TRADING=true",
                 "TRADING_MODE=paper\nTRADING_MODE=live\nALLOW_LIVE_TRADING=false"):
        assert not health.paper_config(text)


def test_non_dev_does_not_probe_or_inspect_private_files():
    with patch.object(health.socket, "gethostname", return_value="poma-prd-free-tier"), \
         patch.object(health, "auth_status") as auth, patch.object(health, "safe_read") as read:
        result = health.collect(1051)
        assert result["status"] == "unsafe_configuration"
        auth.assert_not_called()
        read.assert_not_called()


def test_watchdog_exit_must_confirm_authentication():
    with patch.object(health, "run", return_value=(1, "Gateway watchdog verification: authenticated")):
        assert health.auth_status() == "probe_unavailable"
    with patch.object(health, "run", return_value=(75, "private lock metadata")):
        assert health.auth_status() == "busy"


def test_recent_reconcile_reports_signatures_not_raw_credentials():
    log = "username=secret Password=secret DU123456789 ConnectionRefusedError\n===== command end: status=1\n"
    with patch.object(health, "safe_read", return_value=log):
        evidence = health.reconcile_health()
    assert evidence["recent_failures"] == 1
    assert evidence["error_signatures"] == ["connection_refused"]
    assert "secret" not in json.dumps(evidence)
    assert "DU123456789" not in json.dumps(evidence)


def test_dependency_and_workflow_safety_contract():
    from pathlib import Path
    workflow = Path(".github/workflows/dev-broker-health.yml").read_text()
    assert "github.event.workflow_run.head_repository.full_name == github.repository" in workflow
    assert "poma-ib-gateway-ops-dev" in workflow
    assert 'deploy_environment: dev' in workflow and 'action: configure-paper' in workflow
    assert 'deploy_environment: prd' not in workflow
    assert 'if: ${{ always() }}' in workflow
    assert 'actions/upload-artifact@v4' in workflow
    assert 'send_private_gateway_dialog_on_failure: false' in workflow

def test_broker_audit_requires_every_read_path_and_never_emits_raw_output():
    rows = "\n".join(f"IBKR_RECOVERY_{key.upper()}=ok" for key in sorted(health.AUDIT_CHECKS))
    complete = health.audit_result(0, rows + "\nIBKR_RECOVERY_CLIENT=3.1.0")
    assert complete["status"] == "complete"
    failed = health.audit_result(0, rows.replace("IBKR_RECOVERY_EXECUTIONS=ok",
                                  "IBKR_RECOVERY_EXECUTIONS=failed:private_account_secret"))
    assert failed["status"] == "failed"
    assert failed["checks"]["executions"] == "failed:unclassified"
    assert "secret" not in json.dumps(failed)
    assert health.audit_result(0, "IBKR_RECOVERY_HANDSHAKE=ok")["status"] == "failed"

def test_probe_requires_what_if_and_quote_checks_and_masks_vendor_errors():
    output = ("IBKR_CHECK_AUTH=authenticated\nIBKR_CHECK_TRADING_PREVIEW=passed\n"
              "IBKR_CHECK_MARKET_DATA=passed\nIBKR_CHECK_REALTIME_ENTITLEMENT=no\n"
              "Error 10089 secret-account")
    result = health.preview_result(0, output)
    assert result["status"] == "complete"
    assert result["known_error_codes"] == ["10089"]
    assert "secret-account" not in json.dumps(result)
    assert health.preview_result(1, output.replace("passed", "failed"))["status"] == "failed"
    assert health.preview_result(75, "")["status"] == "busy"


def test_main_emits_timestamped_evidence_without_datetime_utc(monkeypatch, capsys):
    # The VM uses Python 3.10, where datetime.UTC does not exist.
    monkeypatch.setattr(health, "dt", SimpleNamespace(datetime=dt.datetime, timezone=dt.timezone))
    monkeypatch.setattr(sys, "argv", ["dev_broker_health.py", "--minimum", "1051"])
    payload = {"status": "healthy", "checks": {"paper_guard": True}, "next_action": "No repair"}
    with patch.object(health, "collect", return_value=payload) as collect:
        health.main()
    collect.assert_called_once_with(1051)
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "healthy"
    assert report["checks"] == {"paper_guard": True}
    assert report["schema_version"] == 1
    assert dt.datetime.fromisoformat(report["collected_at"]).utcoffset() == dt.timedelta(0)


def test_main_emits_safe_collector_error_without_datetime_utc(monkeypatch, capsys):
    monkeypatch.setattr(health, "dt", SimpleNamespace(datetime=dt.datetime, timezone=dt.timezone))
    monkeypatch.setattr(sys, "argv", ["dev_broker_health.py", "--minimum", "1051"])
    with patch.object(health, "collect", side_effect=RuntimeError("private_account_secret")):
        health.main()
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["status"] == "collector_error"
    assert report["checks"] == {}
    assert report["schema_version"] == 1
    assert dt.datetime.fromisoformat(report["collected_at"]).utcoffset() == dt.timedelta(0)
    assert "private_account_secret" not in output
