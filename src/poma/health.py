from __future__ import annotations

from dataclasses import dataclass

from poma.config import Settings, TradingMode
from poma.data import build_data_client

# The readiness check runs on the same tiny VM as the Gateway, often right after a Gateway
# restart while Java login and the docker container fight over 2 shared vCPUs. The API handshake
# can legitimately take far longer than the trading path's 20s there, and a too-short timeout
# reads as "unreachable" and triggers a counterproductive forced Gateway restart upstream.
HEALTH_CONNECT_TIMEOUT_SECONDS = 60.0


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    evidence: tuple[tuple[str, str], ...] = ()


def check_runtime_config(settings: Settings) -> Check:
    """Confirm execution gates are internally safe before touching data or broker APIs."""
    try:
        settings.assert_safe_for_execution()
    except Exception as exc:  # noqa: BLE001 - surface pydantic/runtime safety failures consistently
        return Check("runtime_config", False, str(exc))
    return Check("runtime_config", True, "execution gates ok")


def check_data_provider(settings: Settings) -> Check:
    """Confirm the configured market-data provider returns a usable snapshot."""
    try:
        client = build_data_client(settings)
        snapshot = client.current_universe_snapshot()
    except Exception as exc:  # noqa: BLE001 - report any provider failure as a failed check
        return Check("data_provider", False, f"{settings.data_provider}: {exc}")
    rows = len(snapshot)
    return Check(
        "data_provider",
        rows > 0,
        f"{settings.data_provider}: {rows} rows"
        + ("" if rows else " (provider returned no rows)"),
    )


def check_ibkr(settings: Settings) -> Check:
    """Confirm the IBKR API is reachable, authenticated, and trade-enabled."""
    # Imported lazily so health checks that do not touch IBKR (dry-run) avoid the dependency.
    from poma.broker import probe_ibkr

    if settings.trading_mode == TradingMode.DRY_RUN:
        return Check("ibkr", True, "skipped (dry_run mode does not use IBKR)")
    if not settings.ibkr_account:
        return Check("ibkr", False, f"{settings.trading_mode.value} trading requires IBKR_ACCOUNT")

    try:
        result = probe_ibkr(settings, timeout=HEALTH_CONNECT_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 - any connection/auth failure is a failed check
        # asyncio.TimeoutError stringifies to "", which previously produced the undiagnosable
        # log line "unreachable: " -- always name the exception type.
        detail = str(exc) or exc.__class__.__name__
        return Check("ibkr", False, f"{settings.ibkr_host}:{settings.ibkr_port} unreachable: {detail}")

    detail = (
        f"connected to {settings.ibkr_host}:{settings.ibkr_port}, "
        f"accounts={result.accounts or ['none']}, "
        f"server_time={result.server_time}, stock_positions={result.stock_positions}, "
        f"trading_permissions={result.trading_permissions_message}, "
        f"market_data={result.market_data_message}, "
        f"market_data_type={result.market_data_type or 'none'}, "
        f"market_data_exchange={result.market_data_exchange or 'none'}, "
        f"realtime_entitlement={'yes' if result.market_data_realtime else 'no'}"
    )
    account_ok = settings.ibkr_account in result.accounts
    evidence = (
        ("AUTH", "authenticated" if result.connected and account_ok else "unverified"),
        ("TRADING_PREVIEW", "passed" if result.trading_permissions_ok else "failed"),
        ("MARKET_DATA", "passed" if result.market_data_ok else
         "inconclusive" if result.market_data_soft_failure else "failed"),
        ("REALTIME_ENTITLEMENT", "yes" if result.market_data_realtime else "no"),
    )
    if not account_ok:
        return Check(
            "ibkr",
            False,
            f"configured IBKR_ACCOUNT={settings.ibkr_account} not in {result.accounts}",
            evidence,
        )
    if not result.trading_permissions_ok:
        return Check("ibkr", False, detail, evidence)
    if not result.market_data_ok:
        if result.market_data_soft_failure:
            return Check(
                "ibkr",
                result.connected,
                detail
                + ", market_data_warning=inconclusive (market closed); "
                + "execution still requires fresh quotes before orders",
                evidence,
            )
        return Check("ibkr", False, detail, evidence)
    return Check("ibkr", result.connected, detail, evidence)


def run_checks(settings: Settings) -> list[Check]:
    return [check_runtime_config(settings), check_data_provider(settings), check_ibkr(settings)]

