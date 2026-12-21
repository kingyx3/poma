"""Read-only authenticated readiness audit: never place, modify or cancel orders."""
from __future__ import annotations

from collections.abc import Callable
from importlib.metadata import version

from poma.broker import HEALTH_CLIENT_ID_OFFSET, _connect_ib
from poma.config import Settings


def collect_recovery_checks(settings: Settings) -> dict[str, str]:
    checks = {"client": version("ib_async")}
    try:
        ib = _connect_ib(settings, client_id=settings.ibkr_client_id + HEALTH_CLIENT_ID_OFFSET)
    except Exception as exc:  # noqa: BLE001 - fixed error class only, no broker/credential data
        checks["handshake"] = "failed:" + type(exc).__name__
        return checks

    def check(name: str, read: Callable[[], object], valid: Callable[[object], bool]) -> None:
        try:
            checks[name] = "ok" if valid(read()) else "failed:missing_or_invalid_response"
        except Exception as exc:  # noqa: BLE001 - collect every independent result
            checks[name] = "failed:" + type(exc).__name__

    try:
        check("handshake", ib.isConnected, bool)
        check("server_version", ib.client.serverVersion, lambda value: isinstance(value, int) and value >= 226)
        check("account_identity", ib.managedAccounts, lambda value: bool(value) and settings.ibkr_account in value)
        check("server_time", ib.reqCurrentTime, lambda value: value is not None)
        check("account_summary", ib.accountSummary, lambda value: bool(value))
        check("portfolio", ib.portfolio, lambda value: value is not None)
        check("open_orders", ib.reqAllOpenOrders, lambda value: value is not None)
        check("completed_orders", lambda: ib.reqCompletedOrders(apiOnly=True), lambda value: value is not None)
        check("executions", ib.reqExecutions, lambda value: value is not None)
        check("still_connected", ib.isConnected, bool)
    finally:
        ib.disconnect()
    return checks
