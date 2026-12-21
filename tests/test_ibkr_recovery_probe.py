from types import SimpleNamespace
from unittest.mock import Mock

from conftest import make_settings

from poma.ibkr_recovery_probe import collect_recovery_checks


def test_read_only_probe_collects_remaining_api_checks_on_failure(monkeypatch):
    settings = make_settings(TRADING_MODE="paper", IBKR_ACCOUNT="DU1234567")
    ib = Mock()
    ib.client = SimpleNamespace(serverVersion=lambda: 228)
    ib.isConnected.return_value = True
    ib.managedAccounts.return_value = ["DU1234567"]
    ib.reqCurrentTime.return_value = object()
    ib.accountSummary.side_effect = TimeoutError("private broker response")
    ib.portfolio.return_value = []
    ib.reqAllOpenOrders.return_value = []
    ib.reqCompletedOrders.return_value = None
    ib.reqExecutions.return_value = []
    monkeypatch.setattr("poma.ibkr_recovery_probe._connect_ib", lambda *args, **kwargs: ib)

    results = collect_recovery_checks(settings)

    assert results["server_version"] == "ok"
    assert results["account_identity"] == "ok"
    assert results["account_summary"] == "failed:TimeoutError"
    assert results["portfolio"] == "ok"
    assert results["open_orders"] == "ok"
    assert results["completed_orders"] == "failed:missing_or_invalid_response"
    assert results["executions"] == "ok"
    assert "private broker response" not in str(results)
    ib.reqCompletedOrders.assert_called_once_with(apiOnly=True)
    ib.reqExecutions.assert_called_once()
    ib.disconnect.assert_called_once()
    ib.placeOrder.assert_not_called()
    ib.cancelOrder.assert_not_called()
