from __future__ import annotations

import math
import random
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Protocol

from ib_async import IB, LimitOrder, MarketOrder, Order, Stock, Trade

from poma.config import ExecutionPriceSource, OrderType, Settings, TradingMode
from poma.execution_pricing import compute_spread_bps
from poma.models import (
    AccountSnapshot,
    CurrentPosition,
    ExecutionQuote,
    OpenOrderSnapshot,
    OrderResult,
    OrderSide,
    ProposedTrade,
)
from poma.order_lifecycle import IDEMPOTENT_REPLAY_STATUS, ORDER_REF_PREFIX
from poma.ucits_instruments import ucits_listing

# ib_async reports the actual market data type as an enum (or None until reported):
# 1=live, 2=frozen, 3=delayed, 4=delayed-frozen. Only live/frozen reflect real-time prices:
# frozen serves the last real-time quote when the market is closed and requires the same
# entitlement as live, so a frozen tick proves real-time entitlement outside market hours.
MARKET_DATA_TYPE_NAMES = {1: "live", 2: "frozen", 3: "delayed", 4: "delayed_frozen"}
DELAYED_MARKET_DATA_TYPES = {"delayed", "delayed_frozen"}
LIVE_MARKET_DATA_TYPE = 1
FROZEN_MARKET_DATA_TYPE = 2
DELAYED_MARKET_DATA_TYPE = 3
DELAYED_FROZEN_MARKET_DATA_TYPE = 4
REALTIME_MARKET_DATA_TYPE_CODES = {LIVE_MARKET_DATA_TYPE, FROZEN_MARKET_DATA_TYPE}
FROZEN_MARKET_DATA_TYPE_CODES = {FROZEN_MARKET_DATA_TYPE, DELAYED_FROZEN_MARKET_DATA_TYPE}
DELAYED_MARKET_DATA_TYPE_CODES = {DELAYED_MARKET_DATA_TYPE, DELAYED_FROZEN_MARKET_DATA_TYPE}
# The readiness probe walks every market data type so an off-hours check is still conclusive:
# live first, then frozen (after-hours real-time evidence), then the delayed variants. The
# ladder is probe-only; execution pricing never reads frozen data.
PROBE_MARKET_DATA_TYPE_LADDER = (
    LIVE_MARKET_DATA_TYPE,
    FROZEN_MARKET_DATA_TYPE,
    DELAYED_MARKET_DATA_TYPE,
    DELAYED_FROZEN_MARKET_DATA_TYPE,
)
# Delayed-data subscriptions can take noticeably longer than live ones to start ticking,
# especially right after a Gateway restart before market data farm connections have settled.
# A too-short wait here reads identically to "no entitlement at all" (no tick, no error), so err
# generous: this runs once per rebalance/probe, not per symbol.
EXECUTION_QUOTE_WAIT_SECONDS = 5.0
DELAYED_PROBE_WAIT_MULTIPLIER = 2

DONE_STATUSES = {"Filled", "Cancelled", "ApiCancelled", "Inactive"}
CANCELLED_STATUSES = {"Cancelled", "ApiCancelled"}
# A paper/live cancel commonly sits in PendingCancel for several seconds before IBKR confirms it.
CANCEL_CONFIRM_TIMEOUT_SECONDS = 15.0
CANCEL_CONFIRM_POLL_SECONDS = 0.5
ACCEPTED_STATUSES = {"PreSubmitted", "Submitted", "Filled"}
SUCCESS_STATUSES = ACCEPTED_STATUSES
BROKER_UNAVAILABLE_STATUS = "BrokerUnavailable"
ORDER_NOT_ACCEPTED_STATUS = "OrderNotAccepted"
TRADING_PERMISSION_PROBE_SYMBOL = "AAPL"
TRADING_PERMISSION_PROBE_LIMIT_PRICE = 1.0
MARKET_DATA_PROBE_SYMBOL = TRADING_PERMISSION_PROBE_SYMBOL
USD_CASH_TAGS = ("TotalCashValue", "TotalCashBalance", "CashBalance", "SettledCash")
NET_LIQUIDATION_TAGS = ("NetLiquidation", "NetLiquidationByCurrency")
GROSS_POSITION_VALUE_TAGS = ("GrossPositionValue",)
USD_CURRENCY = "USD"
NO_SECURITY_DEFINITION_ERROR = 200

# Health probes use a dedicated client id offset so they never collide with the client id the
# scheduled trader connects with (a duplicate client id is rejected by the gateway).
HEALTH_CLIENT_ID_OFFSET = 90
IBKR_CONNECT_RETRY_DELAY_SECONDS = 2.0  # Exponential, jittered; capped below 8s.
OrderStatusCallback = Callable[[ProposedTrade, OrderResult], None]


class BrokerUnavailable(RuntimeError):
    """Raised when the IBKR API is not ready enough to safely submit orders."""


class CancelNotConfirmed(RuntimeError):
    """A replace's cancel is still in flight; no replacement order was placed."""


@dataclass(frozen=True)
class IbkrHealth:
    connected: bool
    accounts: list[str]
    server_time: str
    stock_positions: int
    trading_permissions_ok: bool
    trading_permissions_message: str
    market_data_ok: bool
    market_data_message: str
    # Which market data type actually ticked ("live"/"frozen"/"delayed"/"delayed_frozen"), or
    # None when nothing ticked (or the probe was skipped). realtime is True only for live/frozen
    # -- the direct answer to "does this session have real-time entitlement". A soft failure is
    # an inconclusive probe (market closed, no tick, no broker error) that must not fail configure.
    market_data_type: str | None = None
    market_data_exchange: str | None = None
    market_data_realtime: bool = False
    market_data_soft_failure: bool = False


@dataclass
class _MarketDataErrors:
    """IBKR API error/warning callbacks captured while market data was being requested."""

    per_symbol: dict[str, list[str]] = field(default_factory=dict)
    general: list[str] = field(default_factory=list)


@contextmanager
def _collect_market_data_errors(ib: IB) -> Iterator[_MarketDataErrors]:
    """Capture ``ib.errorEvent`` callbacks fired while a market data request is outstanding.

    ib_async logs these (e.g. error 354 "not subscribed", warning 10167 "delayed market data
    not available", 2103-2108 market data farm connection status) without raising, so a ticker
    that never receives a tick looks identical whether the account lacks entitlements, the data
    farm connection is down, or the request is merely still warming up. Surfacing the raw IBKR
    text turns that silence into an actionable reason.
    """
    errors = _MarketDataErrors()

    def on_error(_req_id: int, error_code: int, error_string: str, contract: object) -> None:
        message = f"{error_code}: {error_string}"
        symbol = getattr(contract, "symbol", None) if contract is not None else None
        if symbol:
            errors.per_symbol.setdefault(str(symbol).upper(), []).append(message)
        else:
            errors.general.append(message)

    ib.errorEvent += on_error
    try:
        yield errors
    finally:
        ib.errorEvent -= on_error


def _permanent_connection_error(exc: Exception) -> bool:
    """Errors a delayed identical socket retry cannot fix; leave reauth to Gateway Ops."""
    message = str(exc).lower()
    return any(
        marker in message
        for marker in (
            "invalid account",
            "account mismatch",
            "authentication failed",
            "not authorized",
            "two-factor",
            "2fa required",
            "read-only api",
            "server version",
            "minimum supported",
            "unsupported version",
            "protobuf",
        )
    )


def _retry_delay(attempt: int, remaining: float) -> float:
    """Full jitter is unnecessary here; moderate jitter avoids concurrent reconnect storms."""
    base = min(8.0, IBKR_CONNECT_RETRY_DELAY_SECONDS * 2 ** (attempt - 1))
    return min(max(0.0, remaining), base * random.uniform(0.8, 1.2))


def _connect_ib(
    settings: Settings,
    *,
    client_id: int,
    timeout: float | None = None,
    deadline: float | None = None,
) -> IB:
    """Retry pre-submission IBKR handshakes only, with fresh sockets and one time budget.

    Callers with a multi-stage read-only operation may pass a shared monotonic
    deadline. A request's per-attempt timeout is clipped to remaining time.
    Failed/uncertain order submissions are NEVER retried by this helper.
    """
    timeout = timeout or settings.ibkr_connect_timeout_seconds
    deadline = deadline if deadline is not None else time.monotonic() + settings.ibkr_connect_budget_seconds
    attempts = max(1, settings.ibkr_connect_attempts)
    last_error: Exception | None = None
    attempted = 0
    for attempt in range(1, attempts + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0.1:
            break
        attempted += 1
        ib = IB()
        try:
            ib.connect(
                settings.ibkr_host,
                settings.ibkr_port,
                clientId=client_id,
                account=settings.ibkr_account or "",
                timeout=min(timeout, remaining),
            )
            ib.RequestTimeout = timeout
            # Request refusals must not look like successful empty order/account results.
            ib.RaiseRequestErrors = True
            ib.reqMarketDataType(LIVE_MARKET_DATA_TYPE)
            return ib
        except Exception as exc:  # noqa: BLE001 - fresh-socket retry before any order submission
            ib.disconnect()
            last_error = exc
            if _permanent_connection_error(exc) or attempt >= attempts:
                break
            delay = _retry_delay(attempt, deadline - time.monotonic())
            if delay <= 0.1:
                break
            time.sleep(delay)
    detail = (str(last_error).strip() or last_error.__class__.__name__) if last_error else "budget exhausted"
    raise BrokerUnavailable(
        f"unable to connect to IBKR API at {settings.ibkr_host}:{settings.ibkr_port} "
        f"(clientId={client_id}, timeout={timeout:g}s) after {attempted} attempt(s) "
        f"(total budget={settings.ibkr_connect_budget_seconds:g}s or caller deadline): {detail}"
    ) from last_error

def _stock_contract(ticker: str, exchange: str, resolved: Stock | None = None) -> Stock:
    """A quote contract for one venue, pinned to the resolved conId when one is known.

    Pinning the conId (and primary exchange) makes a direct-venue request unambiguous even when
    the bare symbol alone does not resolve on that venue.
    """
    listing = ucits_listing(ticker)
    primary_exchange = listing.primary_exchange if listing is not None else ""
    if resolved is not None and getattr(resolved, "conId", 0):
        return Stock(
            symbol=ticker,
            exchange=exchange,
            currency="USD",
            conId=resolved.conId,
            primaryExchange=getattr(resolved, "primaryExchange", "") or primary_exchange,
        )
    if listing is not None:
        return Stock(ticker, exchange, listing.currency, primaryExchange=primary_exchange)
    return Stock(ticker, exchange, "USD")


def _execution_order_contract(ib: IB, ticker: str, settings: Settings) -> Stock:
    """Apply strict UCITS contract and venue safety to paper AND live orders.

    Paper UCITS orders must resolve to exactly the same instrument as live orders.
    Ordinary US stock paper orders preserve the SMART path.
    """
    if settings.trading_mode == TradingMode.LIVE or ucits_listing(ticker) is not None:
        return _live_order_contract(ib, ticker, settings)
    return _stock_contract(ticker, "SMART")


def _live_order_contract(ib: IB, ticker: str, settings: Settings) -> Stock:
    """Validate a listed order's venue and contract before it can be transmitted.

    London USD UCITS listings must qualify to one IBKR conId. Never replace a failed
    qualification with a symbol-only SMART order: USMC also trades on Xetra in EUR.
    The calendar check is deliberately performed at order time, including replacements.
    """
    from poma.market_calendar import is_market_open

    listing = ucits_listing(ticker)
    calendar = listing.calendar if listing is not None else "NASDAQ"
    if not is_market_open(calendar):
        raise BrokerUnavailable(f"{ticker}: {calendar} regular market is closed; no live order placed")
    if listing is None:
        return _stock_contract(ticker, "SMART")

    qualify = getattr(ib, "qualifyContracts", None)
    if not callable(qualify):
        raise BrokerUnavailable(f"{ticker}: IBKR contract qualification is unavailable")
    requested = _stock_contract(ticker, "SMART")
    try:
        qualified = qualify(requested)
    except Exception as exc:
        raise BrokerUnavailable(f"{ticker}: cannot qualify USD {listing.primary_exchange} contract: {exc}") from exc
    if len(qualified) != 1:
        raise BrokerUnavailable(f"{ticker}: IBKR did not uniquely qualify the USD {listing.primary_exchange} contract")
    contract = qualified[0]
    if (
        not getattr(contract, "conId", 0)
        or str(getattr(contract, "symbol", "")).upper() != ticker.upper()
        or str(getattr(contract, "currency", "")).upper() != listing.currency
        or str(getattr(contract, "primaryExchange", "")).upper() != listing.primary_exchange
    ):
        raise BrokerUnavailable(f"{ticker}: IBKR qualified the wrong exchange/currency or missing conId")
    return contract


def _has_tick_time(market_data: object) -> bool:
    return isinstance(getattr(market_data, "time", None), datetime)


def _cancel_market_data(ib: IB, market_data_by_ticker: dict[str, object]) -> None:
    for market_data in market_data_by_ticker.values():
        ib.cancelMktData(getattr(market_data, "contract"))  # noqa: B009


@dataclass(frozen=True)
class _SampledMarketData:
    """A market-data ticker plus the moment it was read, so quote age is measured per sample."""

    market_data: object
    sampled_at: datetime


def _sample_spread_bps(market_data: object) -> float | None:
    return compute_spread_bps(
        _valid_price(getattr(market_data, "bid", None)),
        _valid_price(getattr(market_data, "ask", None)),
    )


def _is_better_sample(candidate: object, current: object | None) -> bool:
    """Prefer a two-sided quote, then the narrower spread, across venues."""
    if current is None:
        return True
    candidate_spread = _sample_spread_bps(candidate)
    current_spread = _sample_spread_bps(current)
    if candidate_spread is None:
        return False
    return current_spread is None or candidate_spread < current_spread


def _request_execution_quotes_for_type(
    ib: IB,
    tickers: set[str],
    exchanges: Sequence[str],
    *,
    market_data_type: int,
    wait_seconds: float,
    max_spread_bps: float | None = None,
    resolved: dict[str, Stock] | None = None,
) -> tuple[dict[str, _SampledMarketData], dict[str, _SampledMarketData]]:
    """Try a market-data type across exchanges, returning the best ticks and last missing attempts.

    A ticker is settled on the first venue that gives a two-sided quote within
    ``max_spread_bps``. A tick that is one-sided or wider than that keeps the ticker on the
    candidate list for the next venue: a single venue's book (IEX in particular) can be far
    wider than the consolidated market, so the narrowest two-sided quote seen wins.
    """
    remaining = set(tickers)
    ticked: dict[str, _SampledMarketData] = {}
    last_missing: dict[str, _SampledMarketData] = {}
    if not remaining:
        return ticked, last_missing
    resolved = resolved or {}
    ib.reqMarketDataType(market_data_type)
    for exchange in exchanges:
        # US-only IEX is not a valid venue for USD-traded London ETFs.
        batch = {
            ticker: ib.reqMktData(_stock_contract(ticker, exchange, resolved.get(ticker)), "", False, False)
            for ticker in remaining
            if ucits_listing(ticker) is None or exchange == "SMART"
        }
        if not batch:
            continue
        ib.sleep(wait_seconds)
        sampled_at = datetime.now(UTC)
        settled: set[str] = set()
        for ticker, market_data in batch.items():
            sample = _SampledMarketData(market_data, sampled_at)
            if not _has_tick_time(market_data):
                if ticker not in ticked:
                    last_missing[ticker] = sample
                continue
            current = ticked.get(ticker)
            if _is_better_sample(market_data, current.market_data if current else None):
                ticked[ticker] = sample
            spread = _sample_spread_bps(market_data)
            if spread is not None and (max_spread_bps is None or spread <= max_spread_bps):
                settled.add(ticker)
        _cancel_market_data(ib, batch)
        remaining -= settled
        if not remaining:
            break
    return ticked, {ticker: sample for ticker, sample in last_missing.items() if ticker not in ticked}


def _request_execution_quote_market_data(
    ib: IB,
    tickers: Sequence[str],
    exchanges: Sequence[str],
    *,
    allow_delayed: bool,
    max_spread_bps: float | None = None,
    resolved: dict[str, Stock] | None = None,
) -> dict[str, _SampledMarketData]:
    remaining = set(tickers)
    market_data_by_ticker: dict[str, _SampledMarketData] = {}
    live_ticks, last_missing = _request_execution_quotes_for_type(
        ib,
        remaining,
        exchanges,
        market_data_type=LIVE_MARKET_DATA_TYPE,
        wait_seconds=EXECUTION_QUOTE_WAIT_SECONDS,
        max_spread_bps=max_spread_bps,
        resolved=resolved,
    )
    market_data_by_ticker.update(live_ticks)
    remaining -= set(live_ticks)
    if remaining:
        market_data_by_ticker.update({ticker: last_missing[ticker] for ticker in remaining if ticker in last_missing})
    if remaining and allow_delayed:
        delayed_ticks, delayed_missing = _request_execution_quotes_for_type(
            ib,
            remaining,
            exchanges,
            market_data_type=DELAYED_MARKET_DATA_TYPE,
            wait_seconds=EXECUTION_QUOTE_WAIT_SECONDS * DELAYED_PROBE_WAIT_MULTIPLIER,
            max_spread_bps=max_spread_bps,
            resolved=resolved,
        )
        market_data_by_ticker.update(delayed_ticks)
        remaining -= set(delayed_ticks)
        if remaining:
            market_data_by_ticker.update(
                {ticker: delayed_missing[ticker] for ticker in remaining if ticker in delayed_missing}
            )
    ib.reqMarketDataType(LIVE_MARKET_DATA_TYPE)
    return market_data_by_ticker


def _resolve_stock_contracts(ib: IB, tickers: Sequence[str]) -> dict[str, Stock] | None:
    """Resolve each symbol to one US stock contract through SMART.

    Returns ``None`` when resolution itself could not run. Streaming requests in ib_async 3
    require a qualified contract, so an unresolved ticker cannot be streamed.
    """
    qualify = getattr(ib, "qualifyContracts", None)
    if qualify is None:
        return None
    contracts = {ticker: _stock_contract(ticker, "SMART") for ticker in tickers}
    try:
        qualify(*contracts.values())
    except Exception:  # noqa: BLE001 - report inability to qualify, never stream an unqualified contract
        return None
    return {ticker: contract for ticker, contract in contracts.items() if getattr(contract, "conId", 0)}


@dataclass(frozen=True)
class _MarketDataProbe:
    ok: bool
    message: str
    ticked_type: str | None
    ticked_exchange: str | None
    realtime: bool
    soft_failure: bool


def _reported_market_data_code(market_data: object) -> int | None:
    reported = getattr(market_data, "marketDataType", None)
    code = getattr(reported, "value", reported)
    return code if isinstance(code, int) and code in MARKET_DATA_TYPE_NAMES else None


def _probe_tick_evidence(market_data: object, data_type: int) -> bool:
    """Whether this ladder step produced usable evidence of market data flowing.

    A tick timestamp is always evidence. Frozen/delayed-frozen snapshots may populate prices
    without a fresh timestamp (they serve the last quote of a closed session), so on those steps
    a finite positive price field also counts -- probe-only, never used for execution pricing.
    """
    if isinstance(getattr(market_data, "time", None), datetime):
        return True
    if data_type not in FROZEN_MARKET_DATA_TYPE_CODES:
        return False
    return any(
        _valid_price(getattr(market_data, price_field, None)) is not None
        for price_field in ("bid", "ask", "last", "close")
    )


def _probe_is_market_open(settings: Settings) -> bool | None:
    """Best-effort market-hours lookup; a calendar failure must never fail a gateway check."""
    from poma.market_calendar import is_market_open

    try:
        return is_market_open(settings.market_calendar)
    except Exception:  # noqa: BLE001 - treat an unreadable calendar as "unknown", like closed
        return None


def _probe_market_data(ib: IB, settings: Settings) -> _MarketDataProbe:
    """Confirm the session actually receives a market data tick, not just an open socket.

    A Gateway session can be fully authenticated and trade-enabled while still returning no
    ticks at all -- e.g. a paper account whose market data sharing was never fully enabled, or
    an exchange data agreement that was never accepted for this account. Walking the full
    market data type ladder (live, frozen, delayed, delayed-frozen) makes the verdict conclusive
    even outside market hours: a frozen tick proves real-time entitlement off-hours, a
    delayed-only tick proves the real-time entitlement is missing.
    """
    symbol = MARKET_DATA_PROBE_SYMBOL
    wait_seconds = settings.market_data_probe_wait_seconds
    ticked_code: int | None = None
    ticked_exchange: str | None = None
    with _collect_market_data_errors(ib) as errors:
        resolved = _resolve_stock_contracts(ib, [symbol])
        if resolved is None or symbol not in resolved:
            return _MarketDataProbe(False, f"unable to qualify {symbol} market-data contract", None, None, False, False)
        for data_type in PROBE_MARKET_DATA_TYPE_LADDER:
            ib.reqMarketDataType(data_type)
            for exchange in settings.ibkr_market_data_exchange_list():
                market_data = ib.reqMktData(_stock_contract(symbol, exchange, resolved[symbol]), "", False, False)
                step_wait = wait_seconds * (
                    DELAYED_PROBE_WAIT_MULTIPLIER if data_type in DELAYED_MARKET_DATA_TYPE_CODES else 1
                )
                ib.sleep(step_wait)
                ib.cancelMktData(getattr(market_data, "contract"))  # noqa: B009
                reported = _reported_market_data_code(market_data)
                if reported is not None and _probe_tick_evidence(market_data, reported):
                    # IBKR may serve delayed data in response to a live request.
                    if ticked_code is None or reported in REALTIME_MARKET_DATA_TYPE_CODES:
                        ticked_code = reported
                        ticked_exchange = exchange
                    if reported in REALTIME_MARKET_DATA_TYPE_CODES:
                        break
            if ticked_code in REALTIME_MARKET_DATA_TYPE_CODES or (
                ticked_code is not None and data_type in DELAYED_MARKET_DATA_TYPE_CODES
            ):
                break
        ib.reqMarketDataType(LIVE_MARKET_DATA_TYPE)

    if ticked_code is not None:
        type_name = MARKET_DATA_TYPE_NAMES[ticked_code]
        exchange_suffix = f" on {ticked_exchange}" if ticked_exchange else ""
        if ticked_code in REALTIME_MARKET_DATA_TYPE_CODES:
            suffix = "" if ticked_code == LIVE_MARKET_DATA_TYPE else "; market closed, last real-time quote"
            return _MarketDataProbe(
                ok=True,
                message=(
                    f"received {type_name} tick for {symbol}{exchange_suffix} "
                    f"(real-time entitlement confirmed{suffix})"
                ),
                ticked_type=type_name,
                ticked_exchange=ticked_exchange,
                realtime=True,
                soft_failure=False,
            )
        detail = "; ".join(errors.per_symbol.get(symbol, []) or errors.general)
        reason = f"; ibkr said: {detail}" if detail else ""
        message = (
            f"received {type_name} tick for {symbol}{exchange_suffix} but real-time entitlement MISSING "
            f"(best available: {type_name}){reason}"
        )
        if settings.require_live_execution_quotes:
            message += "; REQUIRE_LIVE_EXECUTION_QUOTES=true demands a live/frozen tick"
            return _MarketDataProbe(False, message, type_name, ticked_exchange, False, False)
        if not settings.allow_delayed_execution_quotes:
            message += "; ALLOW_DELAYED_EXECUTION_QUOTES=false so execution would block on every order"
            return _MarketDataProbe(False, message, type_name, ticked_exchange, False, False)
        return _MarketDataProbe(True, message, type_name, ticked_exchange, False, False)

    detail = "; ".join(errors.per_symbol.get(symbol, []) or errors.general)
    exchange_list = "/".join(settings.ibkr_market_data_exchange_list())
    base = (
        f"no market data tick received for {symbol} on {exchange_list} "
        "at any market data type (live/frozen/delayed/delayed_frozen)"
    )
    if detail:
        return _MarketDataProbe(False, f"{base}; ibkr said: {detail}", None, None, False, False)
    market_open = _probe_is_market_open(settings)
    if market_open:
        return _MarketDataProbe(
            False,
            f"{base}; US market is open so silence is conclusive -- entitlement or market-data-farm failure",
            None,
            None,
            False,
            False,
        )
    message = f"market closed -- probe inconclusive ({base})"
    if settings.require_live_execution_quotes:
        return _MarketDataProbe(
            False,
            message + "; REQUIRE_LIVE_EXECUTION_QUOTES=true demands proof of a live/frozen tick",
            None,
            None,
            False,
            False,
        )
    return _MarketDataProbe(False, message, None, None, False, True)


def probe_ibkr(settings: Settings, *, timeout: float = 20.0) -> IbkrHealth:
    """Open a short-lived IBKR connection to confirm the API is reachable and authenticated.

    Places no orders. Used by the ``doctor`` command and ops verification.
    """
    ib = _connect_ib(settings, client_id=settings.ibkr_client_id + HEALTH_CLIENT_ID_OFFSET, timeout=timeout)
    try:
        accounts = [account for account in ib.managedAccounts() if account]
        if not accounts or (settings.ibkr_account and settings.ibkr_account not in accounts):
            raise BrokerUnavailable("IBKR did not expose the configured account")
        current_time = ib.reqCurrentTime()
        if current_time is None:
            raise BrokerUnavailable("IBKR server-time request was refused")
        server_time = str(current_time)
        stock_positions = sum(1 for item in ib.portfolio() if item.contract.secType == "STK")
        trading_permissions_ok, trading_permissions_message = _probe_trading_permissions(ib, settings)
        if settings.execution_price_source == ExecutionPriceSource.IBKR:
            probe = _probe_market_data(ib, settings)
        else:
            probe = _MarketDataProbe(
                ok=True,
                message=f"skipped (EXECUTION_PRICE_SOURCE={settings.execution_price_source.value})",
                ticked_type=None,
                ticked_exchange=None,
                realtime=False,
                soft_failure=False,
            )
        return IbkrHealth(
            connected=ib.isConnected(),
            accounts=accounts,
            server_time=server_time,
            stock_positions=stock_positions,
            trading_permissions_ok=trading_permissions_ok,
            trading_permissions_message=trading_permissions_message,
            market_data_ok=probe.ok,
            market_data_message=probe.message,
            market_data_type=probe.ticked_type,
            market_data_exchange=probe.ticked_exchange,
            market_data_realtime=probe.realtime,
            market_data_soft_failure=probe.soft_failure,
        )
    finally:
        ib.disconnect()


class Broker(Protocol):
    def account_snapshot(self) -> AccountSnapshot:
        ...

    def submit_trades(
        self,
        trades: list[ProposedTrade],
        status_callback: OrderStatusCallback | None = None,
    ) -> list[OrderResult]:
        ...

    def fetch_open_order_snapshots(self) -> list[OpenOrderSnapshot]:
        """Poll the broker for currently open POMA orders, for lifecycle reconciliation."""
        ...

    def execution_quotes(self, tickers: list[str]) -> dict[str, ExecutionQuote]:
        """Fetch fresh execution-time quotes for the given tickers, keyed by ticker.

        Called immediately before order submission (and again during reconciliation replace
        decisions) so paper/live pricing anchors on a current broker quote instead of the
        Yahoo screener snapshot used for planning.
        """
        ...

    def cancel_order(self, order_id: int) -> bool:
        ...

    def replace_order(
        self,
        *,
        order_id: int,
        ticker: str,
        side: OrderSide,
        quantity: float,
        new_limit_price: float,
        order_ref: str,
    ) -> OpenOrderSnapshot:
        """Cancel the given order and place a fresh replacement, returning its new snapshot."""
        ...

    def submit_replacement(
        self,
        *,
        ticker: str,
        side: OrderSide,
        quantity: float,
        new_limit_price: float,
        order_ref: str,
    ) -> OpenOrderSnapshot:
        """Place a replacement for an order already confirmed cancelled (idempotent on order_ref)."""
        ...


class DryRunBroker:
    def __init__(self, fallback_portfolio_value_usd: float = 0.0) -> None:
        self.fallback_portfolio_value_usd = fallback_portfolio_value_usd

    def account_snapshot(self) -> AccountSnapshot:
        return AccountSnapshot(
            cash_usd=self.fallback_portfolio_value_usd,
            positions=(),
            positions_market_value_usd=0.0,
            net_liquidation_usd=self.fallback_portfolio_value_usd,
        )

    def submit_trades(
        self,
        trades: list[ProposedTrade],
        status_callback: OrderStatusCallback | None = None,
    ) -> list[OrderResult]:
        results = [
            OrderResult(
                ticker=trade.ticker,
                side=trade.side,
                quantity=trade.quantity,
                notional=trade.notional,
                order_id=None,
                status="dry_run",
                filled=0.0,
                average_fill_price=None,
                message="order not submitted in dry_run mode",
            )
            for trade in trades
        ]
        if status_callback is not None:
            for trade, result in zip(trades, results, strict=True):
                status_callback(trade, result)
        return results

    def fetch_open_order_snapshots(self) -> list[OpenOrderSnapshot]:
        return []

    def execution_quotes(self, tickers: list[str]) -> dict[str, ExecutionQuote]:
        # dry_run never places broker orders, so it has no execution-time quote source; the
        # engine keeps using the Yahoo snapshot reference price it already planned with.
        return {}

    def cancel_order(self, order_id: int) -> bool:
        return False

    def replace_order(
        self,
        *,
        order_id: int,
        ticker: str,
        side: OrderSide,
        quantity: float,
        new_limit_price: float,
        order_ref: str,
    ) -> OpenOrderSnapshot:
        raise NotImplementedError("dry_run mode never places broker orders to replace")

    def submit_replacement(
        self,
        *,
        ticker: str,
        side: OrderSide,
        quantity: float,
        new_limit_price: float,
        order_ref: str,
    ) -> OpenOrderSnapshot:
        raise NotImplementedError("dry_run mode never places broker orders to replace")


class IbkrBroker:
    def __init__(self, settings: Settings) -> None:
        settings.assert_safe_for_execution()
        self.settings = settings

    def _connect(self, *, deadline: float | None = None) -> IB:
        ib = _connect_ib(self.settings, client_id=self.settings.ibkr_client_id, deadline=deadline)
        try:
            self._assert_connected(ib)
        except Exception:
            ib.disconnect()
            raise
        return ib

    def _assert_connected(self, ib: IB) -> None:
        if not ib.isConnected():
            raise BrokerUnavailable(
                f"IBKR API is not connected at {self.settings.ibkr_host}:{self.settings.ibkr_port}"
            )

    def _assert_ready_for_orders(self, ib: IB) -> None:
        """Validate the API handshake before creating any order objects.

        A listening socket is not enough; Gateway must be authenticated, expose the configured
        account, answer a lightweight server-time request, and be logged in with trading
        permissions. Failing here is safe because no order has been accepted by IBKR yet.
        """
        self._assert_connected(ib)
        accounts = [account for account in ib.managedAccounts() if account]
        if self.settings.ibkr_account and self.settings.ibkr_account not in accounts:
            raise BrokerUnavailable(
                f"configured IBKR_ACCOUNT={self.settings.ibkr_account} not in {accounts}"
            )
        if ib.reqCurrentTime() is None:
            raise BrokerUnavailable("IBKR server-time request was refused")
        trading_ok, trading_message = _probe_trading_permissions(ib, self.settings)
        if not trading_ok:
            raise BrokerUnavailable(trading_message)
        self._assert_connected(ib)

    def account_snapshot(self) -> AccountSnapshot:
        """Read USD cash, USD positions, and USD net liquidation from one IBKR session.

        Fetching both in the same connect/disconnect avoids two separate IBKR sessions racing
        against each other and reporting inconsistent cash vs. positions for the same rebalance.
        Non-USD balances and positions are deliberately ignored for rebalancing decisions; POMA
        never treats another currency's cash balance as available USD buying power.
        """
        ib = self._connect()
        try:
            account = self.settings.ibkr_account
            account_rows = list(_request_account_values(ib, account))
            warnings = _ignored_account_balance_warnings(account_rows, account)
            positions, position_warnings = self._positions_from_ib(ib)
            warnings.extend(position_warnings)
            positions_market_value = sum(position.market_value for position in positions)

            cash_usd = _find_usd_account_amount(account_rows, USD_CASH_TAGS, account)
            if cash_usd is None and not _has_account_amount(account_rows, USD_CASH_TAGS, account):
                raise BrokerUnavailable("IBKR did not return a cash balance for the configured account")
            if cash_usd is None:
                cash_usd = 0.0
                warnings.append(
                    "IBKR did not report a USD cash balance; treating available USD cash as $0.00 "
                    "and ignoring non-USD cash balances"
                )

            net_liquidation_usd = None
            net_liquidation = _find_usd_account_amount(account_rows, NET_LIQUIDATION_TAGS, account)
            if net_liquidation is not None:
                net_liquidation_usd = net_liquidation

            summary_positions = _find_usd_account_amount(account_rows, GROSS_POSITION_VALUE_TAGS, account)
            if summary_positions is not None and summary_positions > 0:
                positions_market_value = summary_positions

            return AccountSnapshot(
                cash_usd=cash_usd,
                positions=tuple(positions),
                positions_market_value_usd=positions_market_value,
                net_liquidation_usd=net_liquidation_usd,
                account_id=account,
                timestamp_utc=datetime.now(UTC).isoformat(),
                warnings=tuple(warnings),
            )
        finally:
            ib.disconnect()

    def _positions_from_ib(self, ib: IB) -> tuple[list[CurrentPosition], list[str]]:
        """USD stock positions with market values in USD.

        ``PortfolioItem.marketValue`` is denominated in the contract's currency, so US-listed
        USD stocks (the only thing this strategy trades) pass through unchanged. Non-USD
        positions held in the same account are excluded so they do not distort USD-only
        rebalance deltas.
        """
        rows: list[CurrentPosition] = []
        ignored_currencies: set[str] = set()
        for item in ib.portfolio():
            if item.contract.secType != "STK":
                continue
            account_mismatch = self.settings.ibkr_account and item.account != self.settings.ibkr_account
            if account_mismatch:
                continue
            currency = str(getattr(item.contract, "currency", "") or USD_CURRENCY).upper()
            if currency != USD_CURRENCY:
                ignored_currencies.add(currency)
                continue
            market_value = _parse_account_value(item.marketValue)
            quantity = _parse_account_value(item.position)
            if market_value is None or quantity is None:
                raise BrokerUnavailable(f"IBKR returned an unset position value for {item.contract.symbol}")
            rows.append(
                CurrentPosition(
                    ticker=item.contract.symbol.upper(),
                    quantity=quantity,
                    market_value=market_value,
                )
            )
        warnings = []
        if ignored_currencies:
            currencies = ", ".join(sorted(ignored_currencies))
            warnings.append(
                "ignored non-USD stock positions while building rebalance snapshot "
                f"(currencies: {currencies})"
            )
        return rows, warnings

    def submit_trades(
        self,
        trades: list[ProposedTrade],
        status_callback: OrderStatusCallback | None = None,
    ) -> list[OrderResult]:
        if not trades:
            return []
        ib: IB | None = None
        try:
            ib = self._connect()
            self._assert_ready_for_orders(ib)
        except Exception as exc:  # noqa: BLE001 - normalize connection/auth failures in reports
            if ib is not None:
                ib.disconnect()
            return self._unsubmitted_results(
                trades,
                status_callback,
                f"broker unavailable before submitting orders; no orders submitted: {exc}",
            )

        results: list[OrderResult] = []
        consecutive_acceptance_failures = 0
        try:
            for index, proposed in enumerate(trades):
                submission_started = False
                submitted = None
                try:
                    self._assert_connected(ib)
                    contract = _execution_order_contract(ib, proposed.ticker, self.settings)
                    order = self._build_order(proposed)
                    if self.settings.ibkr_account:
                        order.account = self.settings.ibkr_account
                    submission_started = True
                    submitted = ib.placeOrder(contract, order)
                    self._emit_status(
                        status_callback,
                        proposed,
                        self._order_result(
                            proposed,
                            submitted,
                            fallback_status="Submitted",
                            message="order submitted",
                        ),
                    )
                    result = self._wait_for_acceptance_or_terminal_status(
                        ib,
                        submitted,
                        proposed,
                        status_callback=status_callback,
                    )
                    results.append(result)

                    if result.status in ACCEPTED_STATUSES or result.filled > 0:
                        consecutive_acceptance_failures = 0
                        continue

                    consecutive_acceptance_failures += 1
                    if consecutive_acceptance_failures >= self.settings.max_consecutive_order_acceptance_failures:
                        remaining = trades[index + 1 :]
                        if remaining:
                            results.extend(
                                self._unsubmitted_results(
                                    remaining,
                                    status_callback,
                                    "stopped after "
                                    f"{consecutive_acceptance_failures} consecutive orders were "
                                    "not accepted by IBKR; no further orders submitted",
                                )
                            )
                        break
                except Exception as exc:  # noqa: BLE001 - report per-order failures without hiding context
                    if submission_started:
                        # Once placeOrder is called, a timeout/disconnect (or a failing status
                        # callback) cannot prove rejection. Preserve identity and fail closed.
                        result = (
                            self._order_result(proposed, submitted, fallback_status="SubmissionUnconfirmed")
                            if submitted is not None
                            else _manual_result(proposed, "SubmissionUnconfirmed")
                        )
                        result = replace(
                            result, status="SubmissionUnconfirmed",
                            message=f"submission outcome uncertain; reconcile before retry: {exc}",
                        )
                        self._emit_status(status_callback, proposed, result)
                        results.append(result)
                        results.extend(self._unsubmitted_results(
                            trades[index + 1:], status_callback,
                            "stopped after uncertain submission; remaining orders not submitted",
                        ))
                        break
                    if _looks_like_connection_failure(ib, exc):
                        results.extend(
                            self._unsubmitted_results(
                                trades[index:],
                                status_callback,
                                f"broker connection lost before order acceptance; no further "
                                f"orders submitted: {exc}",
                            )
                        )
                        break
                    result = _manual_result(proposed, "Failed", f"order not accepted by broker: {exc}")
                    self._emit_status(status_callback, proposed, result)
                    results.append(result)
        finally:
            ib.disconnect()
        return results

    def _unsubmitted_results(
        self,
        trades: Sequence[ProposedTrade],
        status_callback: OrderStatusCallback | None,
        message: str,
    ) -> list[OrderResult]:
        results = [_manual_result(trade, BROKER_UNAVAILABLE_STATUS, message) for trade in trades]
        if status_callback is not None:
            for trade, result in zip(trades, results, strict=True):
                status_callback(trade, result)
        return results

    @staticmethod
    def _emit_status(
        callback: OrderStatusCallback | None,
        proposed: ProposedTrade,
        result: OrderResult,
    ) -> None:
        if callback is not None:
            callback(proposed, result)

    def _wait_for_acceptance_or_terminal_status(
        self,
        ib: IB,
        trade: Trade,
        proposed: ProposedTrade,
        *,
        status_callback: OrderStatusCallback | None = None,
    ) -> OrderResult:
        """Wait only until IBKR accepts the order or proves it was not accepted.

        A working ``Submitted``/``PreSubmitted`` limit order is already accepted by IBKR. The
        rebalance run should not cancel it merely because it has not filled within the process
        timeout; subsequent broker/order-status telemetry can report final fills or cancellations.
        """
        deadline = time.monotonic() + self.settings.order_status_timeout_seconds
        last_status = trade.orderStatus.status or "Submitted"
        while time.monotonic() < deadline:
            status = trade.orderStatus.status or last_status
            if status != last_status:
                last_status = status
                self._emit_status(
                    status_callback,
                    proposed,
                    self._order_result(proposed, trade, fallback_status=status),
                )
            if status in ACCEPTED_STATUSES:
                return self._order_result(proposed, trade, fallback_status=status)
            if trade.isDone() or status in DONE_STATUSES:
                message = None
                if status != "Filled" and trade.orderStatus.filled == 0:
                    message = _trade_log_message(trade) or "order reached terminal status before acceptance"
                return self._order_result(proposed, trade, fallback_status=status, message=message)
            ib.sleep(1.0)

        timeout_message = "order did not reach broker accepted/working status before timeout"
        if self.settings.cancel_stale_orders:
            ib.cancelOrder(trade.order)
            cancel_message = f"{timeout_message}; cancel requested"
            self._emit_status(
                status_callback,
                proposed,
                self._order_result(
                    proposed,
                    trade,
                    fallback_status="PendingCancel",
                    message=cancel_message,
                ),
            )
            last_status = "PendingCancel"
            cancel_deadline = time.monotonic() + min(10, self.settings.order_status_timeout_seconds)
            while time.monotonic() < cancel_deadline:
                status = trade.orderStatus.status or last_status
                if status != last_status:
                    last_status = status
                    self._emit_status(
                        status_callback,
                        proposed,
                        self._order_result(proposed, trade, fallback_status=status),
                    )
                if trade.isDone() or status in DONE_STATUSES:
                    return self._order_result(
                        proposed,
                        trade,
                        fallback_status=status,
                        message=cancel_message,
                    )
                ib.sleep(1.0)
        return self._order_result(
            proposed,
            trade,
            fallback_status=ORDER_NOT_ACCEPTED_STATUS,
            message=timeout_message,
        )

    def _order_result(
        self,
        proposed: ProposedTrade,
        trade: Trade,
        *,
        fallback_status: str = "submitted",
        message: str | None = None,
    ) -> OrderResult:
        status = trade.orderStatus
        final_status = status.status or fallback_status
        diagnostic = message
        if diagnostic is None and final_status not in ACCEPTED_STATUSES:
            diagnostic = _trade_log_message(trade)
        return OrderResult(
            ticker=proposed.ticker,
            side=proposed.side,
            quantity=proposed.quantity,
            notional=proposed.notional,
            order_id=getattr(trade.order, "orderId", None),
            status=final_status,
            filled=float(status.filled or 0.0),
            average_fill_price=_none_if_zero(status.avgFillPrice),
            message=diagnostic,
            order_ref=proposed.order_ref,
            perm_id=getattr(trade.order, "permId", None),
        )

    def _build_order(self, trade: ProposedTrade) -> Order:
        if self.settings.order_type == OrderType.MARKET:
            order: Order = MarketOrder(trade.side.value, abs(trade.quantity))
        else:
            if trade.limit_price is None:
                raise ValueError(f"missing limit price for {trade.ticker}")
            order = LimitOrder(trade.side.value, abs(trade.quantity), trade.limit_price)
        order.tif = self.settings.order_time_in_force
        if trade.order_ref:
            order.orderRef = trade.order_ref
        return order

    def fetch_open_order_snapshots(self) -> list[OpenOrderSnapshot]:
        """Read-only query: fresh session retry, governed by one monotonic budget.

        Do not layer another full connect-retry series after the broker's own
        connection budget is exhausted. No failures here authorize new orders.
        """
        deadline = time.monotonic() + self.settings.ibkr_order_query_budget_seconds
        last_error: Exception | None = None
        for attempt in range(2):
            if deadline - time.monotonic() <= 0.1:
                break
            try:
                return self._fetch_open_orders_once(deadline=deadline)
            except BrokerUnavailable:
                # _connect_ib already exhausted its allowed fresh-socket attempts.
                raise
            except Exception as exc:  # noqa: BLE001 - read-only retry on a fresh session
                last_error = exc
                if attempt == 0:
                    delay = _retry_delay(attempt + 1, deadline - time.monotonic())
                    if delay > 0.1:
                        time.sleep(delay)
        raise BrokerUnavailable(
            f"IBKR open-order query failed after reconnect or time budget: {last_error or 'budget exhausted'}"
        ) from last_error

    def _fetch_open_orders_once(self, *, deadline: float | None = None) -> list[OpenOrderSnapshot]:
        ib = self._connect(deadline=deadline)
        try:
            self._assert_connected(ib)
            if ib.reqAllOpenOrders() is None:
                raise BrokerUnavailable("IBKR open-order query was refused")
            ib.sleep(1.0)
            snapshots: list[OpenOrderSnapshot] = []
            for trade in ib.openTrades():
                order = trade.order
                order_ref = str(getattr(order, "orderRef", "") or "")
                if not order_ref.startswith(f"{ORDER_REF_PREFIX}:"):
                    continue
                account = getattr(order, "account", "") or ""
                if self.settings.ibkr_account and account not in ("", self.settings.ibkr_account):
                    continue
                status = trade.orderStatus
                if status.filled is None or status.remaining is None:
                    raise BrokerUnavailable("IBKR open-order quantity is unknown")
                snapshots.append(
                    OpenOrderSnapshot(
                        order_ref=order_ref,
                        order_id=getattr(order, "orderId", None),
                        perm_id=getattr(order, "permId", None),
                        ticker=trade.contract.symbol.upper(),
                        side=OrderSide.BUY if order.action == "BUY" else OrderSide.SELL,
                        raw_status=status.status or "",
                        filled=float(status.filled or 0.0),
                        remaining=float(status.remaining or 0.0),
                        avg_fill_price=_none_if_zero(status.avgFillPrice),
                    )
                )
            # If Gateway drops between requesting and collecting callbacks, an empty
            # cache must not be accepted as verified evidence of no open orders.
            self._assert_connected(ib)
            return snapshots
        finally:
            ib.disconnect()

    def execution_quotes(self, tickers: list[str]) -> dict[str, ExecutionQuote]:
        """Snapshot bid/ask/last for every ticker in one IBKR session, right before submission.

        Symbols are first resolved to one US stock contract each, so a symbol IBKR does not know
        is reported as unresolvable instead of as an endlessly retried missing tick. Quotes are
        then requested per venue in batches; each quote's age is measured when its own batch was
        sampled, not after every venue and delayed fallback has finished.
        """
        unique_tickers = sorted({ticker.upper() for ticker in tickers})
        if not unique_tickers:
            return {}
        ib = self._connect()
        try:
            self._assert_connected(ib)
            with _collect_market_data_errors(ib) as errors:
                resolved = _resolve_stock_contracts(ib, unique_tickers)
                if self.settings.trading_mode == TradingMode.LIVE:
                    # No symbol-only market-data fallback for the live London instruments.
                    for ticker in unique_tickers:
                        listing = ucits_listing(ticker)
                        if listing is None:
                            continue
                        contract = (resolved or {}).get(ticker)
                        if (
                            contract is None
                            or not getattr(contract, "conId", 0)
                            or str(getattr(contract, "currency", "")).upper() != listing.currency
                            or str(getattr(contract, "primaryExchange", "")).upper() != listing.primary_exchange
                        ):
                            raise BrokerUnavailable(
                                f"{ticker}: live USD {listing.primary_exchange} quote contract not uniquely qualified"
                            )
                # Only IBKR's explicit "no security definition" (error 200) proves a symbol is
                # unknown; a lookup that merely came back empty (e.g. a timeout) is quoted by
                # symbol as before rather than condemned.
                unresolved = [
                    ticker
                    for ticker in unique_tickers
                    if resolved is not None
                    and ticker not in resolved
                    and any(message.startswith(f"{NO_SECURITY_DEFINITION_ERROR}:")
                            for message in errors.per_symbol.get(ticker, []))
                ]
                quotable = [ticker for ticker in unique_tickers if ticker in (resolved or {})]
                market_data_by_ticker = _request_execution_quote_market_data(
                    ib,
                    quotable,
                    self.settings.ibkr_market_data_exchange_list(),
                    allow_delayed=self.settings.allow_delayed_execution_quotes,
                    max_spread_bps=self.settings.execution_max_spread_bps,
                    resolved=resolved,
                )
                quotes = {
                    ticker: _execution_quote_from_market_data(
                        ticker,
                        sample.market_data,
                        sample.sampled_at,
                        errors.per_symbol.get(ticker),
                        errors.general,
                    )
                    for ticker, sample in market_data_by_ticker.items()
                }
                now = datetime.now(UTC)
                for ticker in set(unique_tickers) - set(quotable):
                    detail = _dedupe_messages(errors.per_symbol.get(ticker) or [])
                    quotes[ticker] = ExecutionQuote(
                        ticker=ticker,
                        source="ibkr",
                        retrieved_at_utc=now.isoformat(),
                        broker_error="; ".join(detail) if detail else "IBKR contract qualification unavailable",
                        contract_unresolved=ticker in unresolved,
                    )
            return quotes
        finally:
            ib.disconnect()

    def _find_open_poma_trade(
        self,
        ib: IB,
        order_id: int,
        *,
        ticker: str | None = None,
        side: OrderSide | None = None,
    ) -> Trade | None:
        if ib.reqAllOpenOrders() is None:
            raise BrokerUnavailable("IBKR open-order query was refused")
        ib.sleep(1.0)
        account = self.settings.ibkr_account
        for trade in ib.openTrades():
            order = trade.order
            if order.orderId != order_id or not str(order.orderRef or "").startswith(f"{ORDER_REF_PREFIX}:"):
                continue
            if account and (getattr(order, "account", "") or "") not in ("", account):
                continue
            if ticker is not None and trade.contract.symbol.upper() != ticker.upper():
                continue
            if side is not None and order.action != side.value:
                continue
            return trade
        return None

    def cancel_order(self, order_id: int) -> bool:
        """Request cancellation; the caller confirms the terminal state on a later reconcile."""
        ib = self._connect()
        try:
            self._assert_connected(ib)
            target = self._find_open_poma_trade(ib, order_id)
            if target is None:
                return False
            ib.cancelOrder(target.order)
            ib.sleep(1.0)
            return True
        finally:
            ib.disconnect()

    def replace_order(
        self,
        *,
        order_id: int,
        ticker: str,
        side: OrderSide,
        quantity: float,
        new_limit_price: float,
        order_ref: str,
    ) -> OpenOrderSnapshot:
        """Cancel the working order and place a fresh one with an updated limit price.

        This is a cancel-and-resubmit, not an in-place IBKR order modification, so the new
        order gets its own ``order_ref``/``orderId``; the caller is responsible for updating
        the ledger entry's identity to track the replacement.

        The replacement is placed only once IBKR confirms the original is cancelled, so the two
        can never both be working. ``PendingCancel`` is polled for up to
        ``CANCEL_CONFIRM_TIMEOUT_SECONDS``; if it is still unconfirmed, ``CancelNotConfirmed`` is
        raised with the cancel left in flight and nothing placed. If the original fills while
        the cancel is in flight, its own terminal snapshot (with its original orderRef) is
        returned instead of placing a replacement.
        """
        ib = self._connect()
        try:
            self._assert_connected(ib)
            target_trade = self._find_open_poma_trade(ib, order_id, ticker=ticker, side=side)
            if target_trade is None:
                raise RuntimeError(f"cannot replace order {order_id}: original order is no longer open")
            if float(getattr(target_trade.orderStatus, "filled", 0.0) or 0.0) > 0:
                raise RuntimeError(f"cannot replace partially filled order {order_id}: avoiding new commission minimum")
            ib.cancelOrder(target_trade.order)
            cancelled_status = _await_terminal_status(ib, target_trade)
            original = _snapshot_from_trade(target_trade, ticker=ticker, side=side)
            # Partial fills may occur while cancellation is pending. Never place a second
            # order for the remainder when the original has already executed shares.
            if original.filled > 0:
                return original
            if cancelled_status not in CANCELLED_STATUSES:
                raise CancelNotConfirmed(
                    f"cannot replace order {order_id}: cancel not confirmed after "
                    f"{CANCEL_CONFIRM_TIMEOUT_SECONDS:g}s (status={cancelled_status or 'unknown'}); "
                    "cancel still in flight, replacement not placed"
                )
            remaining_qty = float(getattr(target_trade.orderStatus, "remaining", 0.0) or 0.0)
            replacement_qty = min(abs(quantity), remaining_qty)
            if replacement_qty <= 0:
                raise RuntimeError(f"cannot replace order {order_id}: no remaining quantity after cancel")
            return self._place_limit_order(ib, ticker, side, replacement_qty, new_limit_price, order_ref)
        finally:
            ib.disconnect()

    def submit_replacement(
        self,
        *,
        ticker: str,
        side: OrderSide,
        quantity: float,
        new_limit_price: float,
        order_ref: str,
    ) -> OpenOrderSnapshot:
        """Place a replacement whose original is already confirmed cancelled.

        Used to finish a replace whose cancel confirmed only after ``replace_order`` gave up.
        Idempotent on ``order_ref``: an open order already carrying it is returned, not doubled.
        """
        ib = self._connect()
        try:
            self._assert_connected(ib)
            if ib.reqAllOpenOrders() is None:
                raise BrokerUnavailable("IBKR open-order query was refused")
            ib.sleep(1.0)
            for trade in ib.openTrades():
                if str(getattr(trade.order, "orderRef", "") or "") == order_ref:
                    return _snapshot_from_trade(trade, ticker=ticker, side=side)
            return self._place_limit_order(ib, ticker, side, abs(quantity), new_limit_price, order_ref)
        finally:
            ib.disconnect()

    def _place_limit_order(
        self,
        ib: IB,
        ticker: str,
        side: OrderSide,
        quantity: float,
        limit_price: float,
        order_ref: str,
    ) -> OpenOrderSnapshot:
        contract = _execution_order_contract(ib, ticker, self.settings)
        order = LimitOrder(side.value, quantity, limit_price)
        order.tif = self.settings.order_time_in_force
        order.orderRef = order_ref
        if self.settings.ibkr_account:
            order.account = self.settings.ibkr_account
        trade = ib.placeOrder(contract, order)
        ib.sleep(1.0)
        status = trade.orderStatus
        return OpenOrderSnapshot(
            order_ref=order_ref,
            order_id=getattr(trade.order, "orderId", None),
            perm_id=getattr(trade.order, "permId", None),
            ticker=ticker,
            side=side,
            raw_status=status.status or "Submitted",
            filled=float(status.filled or 0.0),
            remaining=float(status.remaining or quantity),
            avg_fill_price=_none_if_zero(status.avgFillPrice),
        )


def _await_terminal_status(ib: IB, trade: Trade) -> str:
    """Poll a trade's status after a cancel request until it is terminal or the wait runs out."""
    polls = max(1, math.ceil(CANCEL_CONFIRM_TIMEOUT_SECONDS / CANCEL_CONFIRM_POLL_SECONDS))
    status = ""
    for _ in range(polls):
        ib.sleep(CANCEL_CONFIRM_POLL_SECONDS)
        status = str(getattr(trade.orderStatus, "status", "") or "")
        if status in DONE_STATUSES:
            break
    return status


def _snapshot_from_trade(trade: Trade, *, ticker: str, side: OrderSide) -> OpenOrderSnapshot:
    status = trade.orderStatus
    return OpenOrderSnapshot(
        order_ref=str(getattr(trade.order, "orderRef", "") or "") or None,
        order_id=getattr(trade.order, "orderId", None),
        perm_id=getattr(trade.order, "permId", None),
        ticker=ticker,
        side=side,
        raw_status=str(getattr(status, "status", "") or ""),
        filled=float(getattr(status, "filled", 0.0) or 0.0),
        remaining=float(getattr(status, "remaining", 0.0) or 0.0),
        avg_fill_price=_none_if_zero(getattr(status, "avgFillPrice", None)),
    )


def _request_account_values(ib: IB, account: str | None) -> Iterable[object]:
    """Return account balance rows from every IBKR cache exposed by the auth session.

    IB Gateway/ib_async can expose balances through account summary rows, account value
    rows populated by the authenticated session, or both. Querying both makes rebalances
    resilient to sessions where one cache is empty even though the authenticated account
    data is available.
    """
    rows: list[object] = []
    for summary_account in _account_summary_queries(account):
        try:
            rows.extend(ib.accountSummary(summary_account))
        except TypeError:
            rows.extend(ib.accountSummary())
            break
    for values_account in _account_values_queries(account):
        account_values = getattr(ib, "accountValues", None)
        if account_values is None:
            break
        try:
            rows.extend(account_values(values_account))
        except TypeError:
            rows.extend(account_values())
            break
    return rows


def _account_summary_queries(account: str | None) -> tuple[str, ...]:
    if account:
        return (account, "")
    return ("",)


def _account_values_queries(account: str | None) -> tuple[str, ...]:
    if account:
        return (account, "")
    return ("",)


def _find_usd_account_amount(
    rows: Iterable[object],
    tags: tuple[str, ...],
    account: str | None,
) -> float | None:
    """Return the first matching USD-denominated account amount."""
    for row in rows:
        if account and getattr(row, "account", "") not in ("", account):
            continue
        tag = getattr(row, "tag", "")
        if tag not in tags:
            continue
        currency = str(getattr(row, "currency", "") or USD_CURRENCY).upper()
        if currency != USD_CURRENCY:
            continue
        parsed = _parse_account_value(getattr(row, "value", None))
        if parsed is not None:
            return parsed
    return None


def _has_account_amount(rows: Iterable[object], tags: tuple[str, ...], account: str | None) -> bool:
    for row in rows:
        if account and getattr(row, "account", "") not in ("", account):
            continue
        if getattr(row, "tag", "") not in tags:
            continue
        if _parse_account_value(getattr(row, "value", None)) is not None:
            return True
    return False


def _ignored_account_balance_warnings(rows: Iterable[object], account: str | None) -> list[str]:
    currencies: set[str] = set()
    tags = USD_CASH_TAGS + NET_LIQUIDATION_TAGS + GROSS_POSITION_VALUE_TAGS
    for row in rows:
        if account and getattr(row, "account", "") not in ("", account):
            continue
        if getattr(row, "tag", "") not in tags:
            continue
        currency = str(getattr(row, "currency", "") or USD_CURRENCY).upper()
        if currency == USD_CURRENCY:
            continue
        if _parse_account_value(getattr(row, "value", None)) is not None:
            currencies.add(currency)
    if not currencies:
        return []
    return [
        "ignored non-USD/BASE account balance rows while building rebalance snapshot "
        f"(currencies: {', '.join(sorted(currencies))})"
    ]


def _parse_account_value(value: object) -> float | None:
    try:
        parsed = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed):
        return None
    return parsed


def _probe_trading_permissions(ib: IB, settings: Settings) -> tuple[bool, str]:
    """Verify the current session can validate orders without transmitting a live order."""
    contract = Stock(TRADING_PERMISSION_PROBE_SYMBOL, "SMART", "USD")
    order = LimitOrder("BUY", 1, TRADING_PERMISSION_PROBE_LIMIT_PRICE)
    # Gateway >=1051 no longer accepts the client library's empty default TIF
    # (vendor error 10052). Use the same explicit, valid DAY TIF as real limit
    # orders. This remains a what-if preview, never an executable order.
    order.tif = "DAY"
    order.whatIf = True
    # IBKR rejects what-if orders with transmit=False (Error 321 "What-If order should have
    # transmit flag set to TRUE"); whatIf=True already guarantees nothing is ever executed.
    order.transmit = True
    if settings.ibkr_account:
        order.account = settings.ibkr_account
    try:
        state = ib.whatIfOrder(contract, order)
    except Exception as exc:  # noqa: BLE001 - return the broker's readiness reason to ops/doctor
        detail = str(exc) or exc.__class__.__name__
        if "10052" in detail or "invalid time in force" in detail.lower():
            return False, (
                "IBKR what-if preview request rejected (invalid time in force); check order encoding: " + detail
            )
        return (
            False,
            "IBKR session is connected but not trading-enabled. "
            "Gateway may be logged in without Trading/Market Data permissions or another "
            f"primary trading session is active: {detail}",
        )
    if state is None:
        return False, "IBKR what-if order preview returned no result; trading permission not verified"
    if getattr(state, "whatIfRefused", False):
        return False, "IBKR what-if order preview refused; trading permission not verified"
    warning = str(getattr(state, "warningText", "") or "").strip()
    init_margin = str(getattr(state, "initMarginChange", "") or "").strip()
    detail_parts = [
        f"what-if order preview accepted for {TRADING_PERMISSION_PROBE_SYMBOL}",
    ]
    if init_margin:
        detail_parts.append(f"init_margin_change={init_margin}")
    if warning:
        detail_parts.append(f"warning={warning}")
    return True, ", ".join(detail_parts)


def _looks_like_connection_failure(ib: IB, exc: Exception) -> bool:
    if isinstance(exc, BrokerUnavailable):
        return True
    try:
        if not ib.isConnected():
            return True
    except Exception:  # noqa: BLE001 - an unreadable connection state is also unsafe
        return True
    message = str(exc).lower()
    return "not connected" in message or "connection" in message


def _trade_log_message(trade: Trade) -> str | None:
    messages: list[str] = []
    for entry in getattr(trade, "log", []) or []:
        message = str(getattr(entry, "message", "") or "").strip()
        if not message:
            continue
        status = str(getattr(entry, "status", "") or "").strip()
        error_code = getattr(entry, "errorCode", None)
        prefix = ""
        if status:
            prefix += f"{status}: "
        if error_code not in (None, 0, "0"):
            prefix += f"{error_code}: "
        rendered = f"{prefix}{message}"
        if rendered not in messages:
            messages.append(rendered)
    if not messages:
        return None
    return "; ".join(messages[-3:])


def _manual_result(proposed: ProposedTrade, status: str, message: str | None = None) -> OrderResult:
    return OrderResult(
        ticker=proposed.ticker,
        side=proposed.side,
        quantity=proposed.quantity,
        notional=proposed.notional,
        order_id=None,
        status=status,
        filled=0.0,
        average_fill_price=None,
        message=message,
        order_ref=proposed.order_ref,
    )


def _valid_price(value: float | None) -> float | None:
    """Normalize an IBKR tick field: NaN or non-positive values mean "no data"."""
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


def _dedupe_messages(messages: Iterable[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for message in messages:
        if message in seen:
            continue
        deduped.append(message)
        seen.add(message)
    return deduped


def _execution_quote_from_market_data(
    ticker: str,
    market_data: object,
    retrieved_at: datetime,
    per_symbol_errors: list[str] | None,
    general_errors: list[str],
) -> ExecutionQuote:
    bid = _valid_price(getattr(market_data, "bid", None))
    ask = _valid_price(getattr(market_data, "ask", None))
    last = _valid_price(getattr(market_data, "last", None))
    close = _valid_price(getattr(market_data, "close", None))
    tick_time = getattr(market_data, "time", None)
    tick_time_iso = tick_time.isoformat() if isinstance(tick_time, datetime) else None
    age_seconds = (retrieved_at - tick_time).total_seconds() if isinstance(tick_time, datetime) else None
    market_data_type = MARKET_DATA_TYPE_NAMES.get(_reported_market_data_code(market_data))
    broker_error = None
    if market_data_type is None:
        bid = ask = last = close = None
        broker_error = "IBKR did not report the market data type"
    elif market_data_type in {"frozen", "delayed_frozen"}:
        bid = ask = last = close = None
        broker_error = "Frozen market data is not executable"
    if age_seconds is None:
        # A farm-wide connectivity/entitlement problem fires without a per-symbol contract, so
        # every ticker in the batch falls back to the same general reason rather than reporting
        # nothing just because IBKR didn't attribute the error to this specific symbol.
        combined = _dedupe_messages(per_symbol_errors or general_errors)
        broker_error = "; ".join(combined) if combined else broker_error
    return ExecutionQuote(
        ticker=ticker,
        source="ibkr",
        retrieved_at_utc=retrieved_at.isoformat(),
        selected_price_as_of_utc=tick_time_iso,
        age_seconds=age_seconds,
        bid=bid,
        ask=ask,
        last=last,
        close=close,
        spread_bps=compute_spread_bps(bid, ask),
        is_delayed=market_data_type in DELAYED_MARKET_DATA_TYPES,
        raw_market_data_type=market_data_type,
        broker_error=broker_error,
    )


def _none_if_zero(value: float | None) -> float | None:
    if value is None or value == 0:
        return None
    return float(value)


def _is_idempotent_replay(result: OrderResult) -> bool:
    """An IdempotentReplay result reports on an order an earlier attempt already submitted.

    Its ``message`` is purely informational (not a diagnostic of a problem), and the order it
    reports on was, by construction, already accepted by (or resolved at) the broker before this
    run started. It must not be treated as a submission failure just because its own ``status``
    string is not one of the broker's own accepted-order statuses.
    """
    return result.status == IDEMPOTENT_REPLAY_STATUS


def order_results_have_issues(results: list[OrderResult]) -> bool:
    return any(
        not _is_idempotent_replay(result) and (result.status not in SUCCESS_STATUSES or result.message)
        for result in results
    )


def order_results_have_no_accepted_orders(results: list[OrderResult]) -> bool:
    return bool(results) and all(
        not _is_idempotent_replay(result) and result.filled <= 0 and result.status not in SUCCESS_STATUSES
        for result in results
    )


def build_broker(settings: Settings) -> Broker:
    if settings.trading_mode == TradingMode.DRY_RUN:
        return DryRunBroker(settings.dry_run_portfolio_value_usd)
    return IbkrBroker(settings)
