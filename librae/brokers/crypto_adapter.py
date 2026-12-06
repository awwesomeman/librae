"""CryptoAdapter — CCXT-based market adapter for crypto exchanges.

Wraps CCXT to provide a simple duck-typed interface compatible with
signal_monitor's ``fetch_ohlcv`` protocol, plus optional order/position
methods when API credentials are supplied.

Reusable across any CCXT-supported exchange (set via ``exchange_id``), so
credential loading takes an explicit prefix per exchange rather than a fixed
one — e.g. ``CryptoCredentials.from_env("BINANCE")`` reads ``BINANCE_API_KEY``,
``BINANCE_API_SECRET``, ``BINANCE_EXCHANGE_ID``, ``BINANCE_SANDBOX``. Adding a
second exchange means picking a new prefix (e.g. ``OKX_*``), not new code.
"""

from __future__ import annotations

import functools
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from math import isclose, isfinite
from numbers import Real
from typing import Any, Concatenate

import pandas as pd

from librae.config.env import CredentialConfig, Secret
from librae.config.symbols import (
    SymbolInfo,
    canonicalize_price_to_increment,
)
from librae.core import EPSILON
from librae.core.margin import MarginBracket, MarginTerms, compare_brackets, notional_cap_at
from librae.core.utils import interval_to_timedelta, validate_contract_month
from librae.live.execution_identity import ExecutionIdentity, account_fingerprint
from librae.live.executor import (
    BrokerUnavailableError,
    OrderBelowVenueMinimumError,
    OrderRejectedError,
    PositionRequest,
)

from .base import (
    AdapterInfo,
    drop_incomplete_ohlcv,
    find_position,
    validate_order_signal,
    validate_time_in_force,
)

# Binance family only. A MARKET order takes no timeInForce there — the venue
# rejects the parameter outright, and such an order is filled or cancelled
# immediately, which is IOC by construction. A LIMIT order accepts all four.
# This adapter drives any ccxt exchange, so both the table and the
# market-order omission apply only to the venues they describe; another
# exchange keeps the unconditional forwarding it had, the same stance
# capabilities.py takes for a broker name librae does not know. Splitting
# those two would silently turn an all-or-none market order into a
# partially fillable one on an unvalidated venue.
SUPPORTED_TIME_IN_FORCE: dict[str, frozenset[str]] = {
    "limit": frozenset({"day", "gtc", "ioc", "fok"}),
    "market": frozenset({"ioc"}),
}

# ccxt classes that, raised by create_order, are treated as a refusal that
# left no order at the venue. Evidence: Binance spot and USD-M error bodies
# (-1013 PERCENT_PRICE_BY_SIDE, -1100, -1111, -2010, -2015, -2019, -2022,
# -4131, -4164, -5022) fed offline through ccxt 4.5.66 handle_errors on
# 2026-09-26 raise these classes, while -1001/-1007/-1008 raise
# OperationFailed/RequestTimeout. That holds only because create_order sends
# one request per order; other exchanges are unverified. Matched by exact
# type so a subclass ccxt adds later stays an unknown outcome. Left out on
# purpose: DuplicateOrderId (an order with that id may exist; lookup
# resolves it), OrderNotFound/OrderNotCached (not placement refusals), and
# the NetworkError/OperationFailed families (the request may have landed).
_ORDER_REFUSALS = frozenset(
    {
        "InvalidOrder",
        "OrderImmediatelyFillable",
        "OrderNotFillable",
        "ContractUnavailable",
        "InsufficientFunds",
        "BadRequest",
        "BadSymbol",
        "OperationRejected",
        "MarketClosed",
        "NotSupported",
        "ArgumentsRequired",
    }
)
# Refusals of the account rather than the order: every later order repeats them.
_ACCOUNT_REFUSALS = frozenset(
    {
        "AuthenticationError",
        "AccountSuspended",
        "PermissionDenied",
        "AccountNotEnabled",
        "RestrictedLocation",
        "ManualInteractionNeeded",
        # The venue refused the request's timestamp (Binance -1021: clock skew).
        "InvalidNonce",
    }
)
_PLACEMENT_REFUSALS = _ORDER_REFUSALS | _ACCOUNT_REFUSALS

# Page sizes below are sent only to binance* exchange ids. Other venues are
# unverified, so their pages carry no limit and the venue picks its default.
# ccxt 4.5.66 binance.fetch_ohlcv clamps every candle request to 1000 rows
# (its maxLimit).
_OHLCV_PAGE = 1000
# Binance USD-M GET /fapi/v1/fundingRate, public endpoint, 2026-09-27:
# limit=1000 returned 1000 rows; limit=1001 returned
# {"code":"99099990","errorData":"illegal params."}.
_FUNDING_PAGE = 1000


# The ccxt classes the adapter tests by isinstance; finer checks match an
# exact class name, as the refusal tables above do.
_CLASSIFIED_FAMILIES = ("BaseError", "NetworkError", "InvalidNonce")


# Not ccxt's params={"paginate": True}: in ccxt 4.5.66
# fetch_paginated_call_deterministic stops after paginationCalls pages
# (default 10; silently, or BadRequest with `until`), and
# binance.fetch_funding_rate_history steps it by a hard-coded 8h.
def _walk_forward[T](
    fetch_page: Callable[[int], list[T]],
    since: int,
    ts: Callable[[T], int],
    limit: int | None,
    empty_page_span: int | None = None,
) -> list[T]:
    """Request pages forward from ``since`` until ``limit`` rows or the data runs out.

    Rows before the cursor are dropped, so a venue that ignores ``since`` or
    repeats a page ends the walk. An empty page ends it too, unless
    ``empty_page_span`` says how far that page reached: the cursor then
    steps past it. Every request moves the cursor forward, and none is sent
    past the time the walk began.
    """
    end = int(time.time() * 1000)
    rows: list[T] = []
    cursor = since
    while cursor <= end and (limit is None or len(rows) < limit):
        page = sorted((row for row in fetch_page(cursor) if ts(row) >= cursor), key=ts)
        if not page:
            if empty_page_span is None:
                break
            cursor += empty_page_span
            continue
        rows.extend(page)
        cursor = ts(page[-1]) + 1
    return rows if limit is None else rows[:limit]


# Backward like ccxt 4.5.66 fetch_paginated_call_dynamic, which stops after
# paginationCalls pages. Relies on the venue answering an end alone with the
# newest rows at or before it, counted across gaps. Observed live on Binance
# on 2026-10-31: on spot BTCUSDT 1h, across its 2019-05-15 02:00-13:00 UTC
# gap, an endTime inside the gap returned the newest rows before it, and a
# limit=100 page spanning the gap returned 100 rows, not the 90 a fixed time
# window would. Unverified for USDT-M perpetuals, where no gap was found to
# test on (BTCUSDT 1h since its 2019-09 listing; no gap over two days in the
# daily bars of 659 perpetuals); there an endTime before the first bar
# returned no rows, which ends the walk. A venue that windows by the end
# instead ends the walk early on a page with no bars, and fetch_ohlcv's
# short-history warning reports it.
def _walk_back(fetch_page: Callable[[int | None], list[list]], limit: int) -> list[list]:
    """Request candle pages back from the newest until ``limit`` rows or history ends.

    Each request after the first ends just before the oldest row held. Rows
    not older than that are dropped, so an empty page, or a venue that
    ignores the end or repeats a page, ends the walk.
    """
    rows: list[list] = []
    end: int | None = None
    while len(rows) < limit:
        page = sorted(
            (row for row in fetch_page(end) if end is None or row[0] <= end),
            key=lambda row: row[0],
        )
        if not page:
            break
        rows[:0] = page
        end = page[0][0] - 1
    return rows[-limit:]


logger = logging.getLogger(__name__)


def _decimal_places_tick(raw_precision: object) -> float | None:
    """Convert CCXT DECIMAL_PLACES metadata into a cost-model tick."""
    if isinstance(raw_precision, bool):
        return None
    try:
        precision = float(raw_precision)
    except (TypeError, ValueError):
        return None
    if not isfinite(precision) or not precision.is_integer():
        return None
    try:
        tick_size = 10.0 ** -int(precision)
    except OverflowError:
        return None
    return tick_size if isfinite(tick_size) and tick_size > 0 else None


def _is_contract(market: dict) -> bool:
    return bool(market.get("contract") or market.get("type") in ("future", "swap", "option"))


def _require_ccxt() -> object:
    """Import and return ccxt, raising a friendly error if missing."""
    try:
        import ccxt

        return ccxt
    except ImportError as e:
        raise ImportError(
            "CryptoAdapter requires the optional 'crypto-live' dependencies. "
            "From a repository clone run: uv sync --extra crypto-live. "
            "For a direct install, include Librae's 'crypto-live' extra."
        ) from e


def _network_errors_unavailable[**P, R](
    read: Callable[Concatenate[CryptoAdapter, P], R],
) -> Callable[Concatenate[CryptoAdapter, P], R]:
    """Classify ccxt's NetworkError family on a reconciliation or order status read.

    ccxt raises that family for timeouts, connection failures, rate limits
    and unavailable-status replies (``Exchange.httpExceptions``).
    Authentication and permission errors sit under ExchangeError instead and
    keep their type, so they fail closed. Some refusals no wait clears land
    in the family all the same: the ``httpExceptions`` fallback files an
    unrecognized 400/403/404/451 reply there, and binance raises -2015
    (invalid key, IP or permissions) as DDoSProtection once a session has
    authenticated (ccxt 4.5.66 ``binance.handle_errors``). The engine's time
    bound on unanswered reads caps those.
    InvalidNonce (and its ChecksumError subclass) is in the family but is a
    client-side fault the venue answered (ccxt's binance table maps -1021,
    a request timestamp outside recvWindow, to it), so waiting cannot clear it.
    """

    @functools.wraps(read)
    def wrapper(self: CryptoAdapter, /, *args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return read(self, *args, **kwargs)
        except Exception as exc:
            network = self._is_ccxt_error(exc, "NetworkError")
            if not network or self._is_ccxt_error(exc, "InvalidNonce"):
                raise
            raise BrokerUnavailableError(str(exc)) from exc

    return wrapper


def _patch_binance_sandbox_urls(exchange) -> None:
    """Redirect Binance sandbox URLs to their current Demo Trading domains
    and disable a currency-config call Demo Trading accounts don't expose.

    Binance migrated Spot Testnet to demo-api.binance.com and USDS-Margined
    Futures Testnet to demo-fapi.binance.com; the old testnet.binance.vision
    / testnet.binancefuture.com domains no longer accept authenticated
    requests. ccxt's set_sandbox_mode() hasn't been updated for either
    migration yet (ccxt/ccxt#27266, open as of 2026-07).

    Separately, binanceusdm's create_order()/fetch_balance()/
    fetch_positions() all call load_markets(), which fetches currency
    config from a SAPI endpoint (sapi/v1/capital/config/getall) that 404s
    on the demo domain — a demo account has no real capital to configure.
    That failure happens before the actual request, breaking every private
    call even though order/account endpoints work fine. Disabling
    fetchCurrencies skips it; nothing here needs it.

    Remove this patch once ccxt ships fixes for both issues upstream.
    """
    urls = exchange.urls.get("api")
    if isinstance(urls, dict):
        for key, url in urls.items():
            if not isinstance(url, str):
                continue
            if "testnet.binance.vision" in url:
                urls[key] = url.replace("testnet.binance.vision", "demo-api.binance.com")
            elif "testnet.binancefuture.com" in url:
                urls[key] = url.replace("testnet.binancefuture.com", "demo-fapi.binance.com")
            elif key.startswith("sapi") and url.startswith("https://api.binance.com"):
                urls[key] = url.replace("api.binance.com", "demo-api.binance.com", 1)
    exchange.has["fetchCurrencies"] = False
    exchange.options["fetchCurrencies"] = False


@dataclass
class CryptoCredentials(CredentialConfig):
    """Credentials for a CCXT-backed exchange."""

    api_key: Secret = field(default_factory=Secret)
    api_secret: Secret = field(default_factory=Secret)
    exchange_id: str = "binance"
    sandbox: bool = False

    def __post_init__(self) -> None:
        super().__post_init__()
        if isinstance(self.sandbox, str):
            self.sandbox = self.sandbox.lower() == "true"
        # Both or neither: half a pair is a typo'd env var name, and the
        # adapter would otherwise treat it as an intentional read-only run.
        if bool(self.api_key) != bool(self.api_secret):
            raise ValueError(
                "api_key and api_secret must be set together or both left empty "
                "(env: {PREFIX}_API_KEY / {PREFIX}_API_SECRET)"
            )


class CryptoAdapter:
    """Crypto exchange adapter backed by CCXT.

    Parameters
    ----------
    exchange_id : str
        CCXT exchange id (default ``"binance"``).
    api_key, api_secret : str
        Exchange credentials. Empty strings → read-only mode.
    sandbox : bool
        If True, enable the exchange sandbox/testnet.
    credentials : CryptoCredentials | None
        Alternative to individual params.  When given, the explicit
        params above are ignored.
    """

    market_data_route = "crypto"

    def __init__(
        self,
        exchange_id: str = "binance",
        api_key: str = "",
        api_secret: str = "",
        sandbox: bool = False,
        credentials: CryptoCredentials | None = None,
    ) -> None:
        if credentials is not None:
            exchange_id = credentials.exchange_id if credentials.exchange_id else exchange_id
            api_key = credentials.api_key.reveal() if credentials.api_key else api_key
            api_secret = credentials.api_secret.reveal() if credentials.api_secret else api_secret
            sandbox = credentials.sandbox or sandbox

        ccxt = _require_ccxt()
        exchange_class = getattr(ccxt, exchange_id, None)
        if exchange_class is None:
            raise ValueError(f"Unknown CCXT exchange: {exchange_id}")

        config: dict[str, Any] = {"enableRateLimit": True}
        if api_key:
            config["apiKey"] = api_key
        if api_secret:
            config["secret"] = api_secret

        self._exchange = exchange_class(config)
        if sandbox:
            self._exchange.set_sandbox_mode(True)
            if exchange_id.startswith("binance"):
                _patch_binance_sandbox_urls(self._exchange)

        self._read_only = not bool(api_key)
        self._exchange_id = exchange_id
        self._sandbox = bool(sandbox)
        # CCXT exposes no portable account identifier across venues, so the
        # fingerprint is derived from the API key: it is stable, distinguishes
        # accounts, and never leaves this process in raw form. The tradeoff is
        # that rotating a key changes the live state key even though the
        # account did not — rotate only against a flat book (see the live
        # migration procedure in docs/guides/optional-infrastructure.md).
        self._account_fingerprint = account_fingerprint(exchange_id, api_key) if api_key else None
        self._tick_size_precision_mode = getattr(ccxt, "TICK_SIZE", None)
        self._decimal_places_precision_mode = getattr(ccxt, "DECIMAL_PLACES", None)
        # Taken from the module the exchange was built from, so classification
        # matches the classes that exchange raises and no call imports ccxt.
        self._ccxt_errors: dict[str, type[BaseException]] = {
            family: getattr(ccxt, family) for family in _CLASSIFIED_FAMILIES
        }

    def _is_ccxt_error(self, exc: BaseException, family: str = "BaseError") -> bool:
        """Whether ``exc`` is an instance of this exchange's ccxt ``family`` class."""
        return isinstance(exc, self._ccxt_errors[family])

    def _is_account_refusal(self, exc: BaseException) -> bool:
        """Whether ccxt raised ``exc`` as a refusal of the account, not the order."""
        return self._is_ccxt_error(exc) and type(exc).__name__ in _ACCOUNT_REFUSALS

    def info(self) -> AdapterInfo:
        """Return adapter metadata (consistent with ABC adapters)."""
        return AdapterInfo(
            adapter_id=f"crypto_{self._exchange_id}",
            venue=self._exchange_id.upper(),
            market_type="spot",
        )

    def execution_identity(self) -> ExecutionIdentity:
        """Return the authenticated CCXT venue/account boundary."""
        if self._read_only or self._account_fingerprint is None:
            raise RuntimeError(f"{self._exchange_id} adapter has no authenticated trading account")
        return ExecutionIdentity(
            broker=self._exchange_id,
            environment="sandbox" if self._sandbox else "production",
            endpoint=self._exchange_id,
            account_fingerprint=self._account_fingerprint,
        )

    def verify_venue_setup(self, instruments: Mapping[str, SymbolInfo]) -> None:
        """Refuse a live start whose venue contradicts what the engine assumes.

        Decision preflight takes spot versus contract from the declared
        ``instrument_type`` (``SymbolInfo.can_short``), while ``prepare_order``
        takes it from the CCXT market, so a mismatch applies two rules to one
        symbol. The engine holds one net position per instrument and never
        sends ``positionSide``, so a hedge-mode derivatives account is refused
        here rather than at its first ``reduceOnly`` exit. The engine margins
        the run as one cross-margin account and admits an entry on its
        instrument's initial rate, so an isolated-margin contract is refused,
        and so is one the venue holds at another leverage than the run sets,
        or, with none set, at a leverage whose initial rate exceeds the
        engine's or, under notional brackets, whose cap is below the engine's:
        the venue would refuse entries the engine admits. Declared
        notional brackets looser than the venue's are refused for the same
        reason, and because the engine would then hold a position on less
        maintenance than the venue liquidates it at.
        """
        self._exchange.load_markets()
        contract_symbols: list[str] = []
        contracts: dict[str, SymbolInfo] = {}
        markets: dict[str, Mapping[str, Any]] = {}
        for symbol, instrument in instruments.items():
            venue_symbol = instrument.venue_symbol
            try:
                market = self._exchange.market(venue_symbol)
            except Exception as exc:
                exc.add_note(f"{symbol}: venue symbol {venue_symbol} not verified at startup")
                raise
            listed_contract = _is_contract(market)
            if listed_contract != (instrument.instrument_type != "spot"):
                listed = "contract" if listed_contract else "spot"
                raise ValueError(
                    f"{symbol} is declared {instrument.instrument_type!r} but "
                    f"{self._exchange_id} lists {venue_symbol} as a {listed} market; "
                    "trading did not start"
                )
            if listed_contract:
                contract_symbols.append(venue_symbol)
                contracts[venue_symbol] = instrument
                markets[venue_symbol] = market
        if not contract_symbols:
            return
        self._verify_position_mode(contract_symbols)
        self._verify_cross_margin(contract_symbols)
        # Before the leverage check: a declared max leverage the venue does
        # not offer otherwise surfaces there as a leverage to set.
        venue_brackets = self._verify_brackets(contracts, markets)
        self._verify_leverage(contracts, venue_brackets)

    def _verify_position_mode(self, contract_symbols: list[str]) -> None:
        if not self._exchange.has.get("fetchPositionMode"):
            logger.warning(
                "%s does not report its position mode through ccxt; the account "
                "must be in one-way mode, which was not verified",
                self._exchange_id,
            )
            return
        for venue_symbol in contract_symbols:
            try:
                hedged = self._exchange.fetch_position_mode(venue_symbol).get("hedged")
            except Exception as exc:
                exc.add_note(f"{venue_symbol}: position mode not verified at startup")
                raise
            if hedged is None:
                raise ValueError(
                    f"{self._exchange_id} did not report the position mode for "
                    f"{venue_symbol}; trading did not start"
                )
            if hedged:
                raise ValueError(
                    f"{self._exchange_id} account is in hedge position mode for "
                    f"{venue_symbol}; Librae supports only one-way (net) mode. "
                    "Switch the account to one-way mode; trading did not start"
                )

    def _verify_cross_margin(self, contract_symbols: list[str]) -> None:
        if not self._exchange.has.get("fetchMarginMode"):
            logger.warning(
                "%s does not report its margin mode through ccxt; each contract must "
                "be in cross margin mode, which was not verified",
                self._exchange_id,
            )
            return
        for venue_symbol in contract_symbols:
            try:
                mode = (self._exchange.fetch_margin_mode(venue_symbol) or {}).get("marginMode")
            except Exception as exc:
                exc.add_note(f"{venue_symbol}: margin mode not verified at startup")
                raise
            if mode != "cross":
                raise ValueError(
                    f"{self._exchange_id} reports margin mode {mode!r} for {venue_symbol}; "
                    "Librae margins the run as one cross-margin account. Switch the "
                    "contract to cross margin; trading did not start"
                )

    def _verify_brackets(
        self, contracts: Mapping[str, SymbolInfo], markets: Mapping[str, Mapping[str, Any]]
    ) -> dict[str, tuple[MarginBracket, ...]]:
        """Compare declared brackets with the venue's; returns the venue's brackets it read."""
        now = datetime.now(UTC)
        bracketed: dict[str, MarginTerms] = {}
        for venue_symbol, instrument in contracts.items():
            if instrument.margin is None or instrument.margin.basis != "rate":
                continue
            terms = instrument.margin.terms_at(now)
            if terms.brackets:
                bracketed[venue_symbol] = terms
        if not bracketed:
            return {}
        if not self._exchange.has.get("fetchLeverageTiers"):
            logger.warning(
                "%s does not report leverage tiers through ccxt; the declared margin brackets "
                "of %s were not verified",
                self._exchange_id,
                sorted(bracketed),
            )
            return {}
        comparable = sorted(
            venue_symbol
            for venue_symbol in bracketed
            if self._reports_notional_tiers(markets[venue_symbol])
        )
        unverified = sorted(set(bracketed) - set(comparable))
        if unverified:
            logger.warning(
                "the declared margin brackets of %s were not verified against %s: ccxt's "
                "leverage tiers are read as notional brackets for Binance's linear contracts only",
                unverified,
                self._exchange_id,
            )
        if not comparable:
            return {}
        try:
            reported = self._exchange.fetch_leverage_tiers(comparable)
        except Exception as exc:
            exc.add_note(f"{', '.join(comparable)}: margin brackets not verified at startup")
            raise
        if not isinstance(reported, Mapping):
            reported = {}
        venue_brackets: dict[str, tuple[MarginBracket, ...]] = {}
        for venue_symbol in comparable:
            venue = self._venue_brackets(venue_symbol, reported.get(venue_symbol))
            venue_brackets[venue_symbol] = venue
            comparison = compare_brackets(bracketed[venue_symbol], venue)
            name = f"{contracts[venue_symbol].symbol} ({venue_symbol})"
            if comparison.looser:
                raise ValueError(
                    f"{name}: the declared margin brackets are looser than {self._exchange_id}'s: "
                    f"{'; '.join(comparison.looser)}. The engine would admit positions the venue "
                    "refuses, or hold them on less maintenance than the venue liquidates at; "
                    "declare the venue's brackets; trading did not start"
                )
            if comparison.stricter:
                logger.warning(
                    "%s: the declared margin brackets are stricter than %s's: %s. The engine "
                    "admits less, or calls margin sooner, than the venue would",
                    name,
                    self._exchange_id,
                    "; ".join(comparison.stricter),
                )
        return venue_brackets

    def _reports_notional_tiers(self, market: Mapping[str, Any]) -> bool:
        """Whether ccxt's leverage tiers for ``market`` are the venue's notional brackets.

        ccxt 4.5.66 ``binance.parse_market_leverage_tiers`` maps a USDⓈ-M
        bracket's ``notionalFloor``/``notionalCap``, ``initialLeverage`` and
        ``maintMarginRatio`` to ``minNotional``/``maxNotional``,
        ``maxLeverage`` and ``maintenanceMarginRate``, and keeps the
        maintenance amount (``cum``) only in ``info``. The same fields carry
        a COIN-M bracket's quantity (``qtyFloor``/``qtyCap``), and
        ``okx.parse_market_leverage_tiers`` fills them with contract sizes
        (``minSz``/``maxSz``), so only a Binance linear contract qualifies.
        """
        return self._exchange_id.startswith("binance") and market.get("linear") is True

    def _venue_brackets(self, venue_symbol: str, tiers: Any) -> tuple[MarginBracket, ...]:
        """The venue's brackets from ccxt's tiers of one market; refused unless they form a table."""
        if not isinstance(tiers, list) or not tiers:
            raise ValueError(
                f"{self._exchange_id} reported no leverage tiers for {venue_symbol}; "
                "trading did not start"
            )
        brackets: list[MarginBracket] = []
        floor = 0.0
        for number, tier in enumerate(tiers, start=1):
            try:
                start = tier.get("minNotional")
                if isinstance(start, bool) or not isinstance(start, Real):
                    raise ValueError(f"floor {start!r} is not a number")
                if not isclose(start, floor, rel_tol=EPSILON):
                    raise ValueError(
                        f"floor {start:.12g} is not the {floor:.12g} the previous bracket ends at"
                    )
                bracket = MarginBracket(
                    notional_cap=tier.get("maxNotional"),
                    max_leverage=tier.get("maxLeverage"),
                    maintenance=tier.get("maintenanceMarginRate"),
                    maintenance_amount=(tier.get("info") or {}).get("cum"),
                )
                if bracket.notional_cap <= floor:
                    raise ValueError(
                        f"cap {bracket.notional_cap:.12g} is not above its floor {floor:.12g}"
                    )
                if brackets and bracket.max_leverage > brackets[-1].max_leverage:
                    raise ValueError(
                        f"max leverage {bracket.max_leverage:.12g} is above the previous "
                        f"bracket's {brackets[-1].max_leverage:.12g}"
                    )
                brackets.append(bracket)
            except (AttributeError, TypeError, ValueError) as exc:
                raise ValueError(
                    f"{self._exchange_id} reported leverage tiers for {venue_symbol} that are no "
                    f"notional bracket table: bracket {number}: {exc}; trading did not start"
                ) from exc
            floor = brackets[-1].notional_cap
        return tuple(brackets)

    def _verify_leverage(
        self,
        contracts: Mapping[str, SymbolInfo],
        venue_brackets: Mapping[str, tuple[MarginBracket, ...]],
    ) -> None:
        rated = {
            venue_symbol: instrument
            for venue_symbol, instrument in contracts.items()
            if instrument.margin is not None and instrument.margin.basis == "rate"
        }
        if not rated:
            return
        if not self._exchange.has.get("fetchLeverage"):
            logger.warning(
                "%s does not report leverage through ccxt; the leverage of %s was not verified",
                self._exchange_id,
                sorted(rated),
            )
            return
        now = datetime.now(UTC)
        for venue_symbol, instrument in rated.items():
            try:
                reported = self._exchange.fetch_leverage(venue_symbol) or {}
            except Exception as exc:
                exc.add_note(f"{venue_symbol}: leverage not verified at startup")
                raise
            venue = {reported.get("longLeverage"), reported.get("shortLeverage")}
            if not all(
                not isinstance(level, bool)
                and isinstance(level, Real)
                and isfinite(level)
                and level > 0
                for level in venue
            ):
                raise ValueError(
                    f"{self._exchange_id} reported leverage {sorted(venue, key=str)} for "
                    f"{venue_symbol}, not a positive number; trading did not start"
                )
            configured = instrument.leverage
            if configured is not None:
                if venue != {configured}:
                    raise ValueError(
                        f"{self._exchange_id} holds {venue_symbol} at leverage "
                        f"{sorted(venue, key=str)}, but the run configures {configured:g}; set "
                        "the venue's leverage to match instrument_overrides[symbol]['leverage'], "
                        "or change the setting; trading did not start"
                    )
                continue
            assert instrument.margin is not None
            terms = instrument.margin.terms_at(now)
            initial = terms.initial
            if any(1.0 / level > initial * (1 + EPSILON) for level in venue):
                raise ValueError(
                    f"{self._exchange_id} holds {venue_symbol} at leverage "
                    f"{sorted(venue, key=str)}, whose initial margin exceeds the {initial:g} "
                    "rate the engine admits entries on; set the venue's leverage to at least "
                    f"{1.0 / initial:g}, or set instrument_overrides[symbol]['leverage'] to the "
                    "venue's; trading did not start"
                )
            # Under brackets a higher leverage reaches fewer of them, so the
            # venue's own leverage, not the engine's, sets what it admits.
            if venue_symbol not in venue_brackets:
                continue
            cap = terms.notional_cap()
            assert cap is not None
            allowed = min(
                notional_cap_at(venue_brackets[venue_symbol], 1.0 / level) for level in venue
            )
            if allowed < cap * (1 - EPSILON):
                raise ValueError(
                    f"{self._exchange_id} holds {venue_symbol} at leverage "
                    f"{sorted(venue, key=str)}, where it admits {allowed:.12g} of notional, below "
                    f"the {cap:.12g} the engine admits at leverage {1.0 / initial:g}; set the "
                    f"venue's leverage to {1.0 / initial:g}, or set "
                    "instrument_overrides[symbol]['leverage'] to the venue's; trading did not start"
                )

    # ------------------------------------------------------------------
    # Market data
    # ------------------------------------------------------------------

    def _binance_page(self, page: int) -> int | None:
        """A verified Binance page size, or None to leave another venue's default."""
        return page if self._exchange_id.startswith("binance") else None

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        limit: int = 200,
        *,
        since: int | None = None,
        drop_incomplete: bool = False,
        continuous_alias: bool = False,
        contract_month: str | None = None,
    ) -> pd.DataFrame:
        """Fetch OHLCV candles and return a standardised DataFrame.

        A ``limit`` above one venue page is fetched page by page: forward
        from ``since``, or without it back from the newest bar until
        ``limit`` bars are collected or the venue's history ends.

        Args:
            symbol: Trading pair (e.g. "BTC/USDT").
            timeframe: Candle interval (e.g. "1h", "1d").
            limit: Max number of candles to fetch.
            since: Start timestamp in milliseconds (CCXT convention).
            drop_incomplete: If True, drop the venue's newest candle unless
                it has shown it closed, so only closed candles are returned
                (see ``drop_incomplete_ohlcv``).
            continuous_alias: Unsupported for this CCXT path; continuous
                klines are research data, not an orderable identity.
            contract_month: Expected ``YYYYMM`` for a delivery-future symbol.

        Returns columns: ``[ts, open, high, low, close, volume]``
        where ``ts`` is the UTC-aware bar-start ``datetime``.
        """
        if continuous_alias or contract_month is not None:
            self._exchange.load_markets()
            self._validate_contract_selection(
                symbol,
                self._exchange.market(symbol),
                continuous_alias=continuous_alias,
                contract_month=contract_month,
            )
        if limit <= _OHLCV_PAGE:
            raw = self._exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit, since=since)
        else:
            page_limit = self._binance_page(_OHLCV_PAGE)

            def page(cursor: int) -> list[list]:
                return self._exchange.fetch_ohlcv(
                    symbol, timeframe=timeframe, limit=page_limit, since=cursor
                )

            def page_before(end: int | None) -> list[list]:
                # ccxt 4.5.66 binance.fetch_ohlcv sends params["until"] as endTime.
                params = {} if end is None else {"until": end}
                return self._exchange.fetch_ohlcv(
                    symbol, timeframe=timeframe, limit=page_limit, since=None, params=params
                )

            interval_ms = interval_to_timedelta(timeframe) // pd.Timedelta(milliseconds=1)
            # ccxt 4.5.66 binance.fetch_ohlcv ends an inverse-market request at
            # since + limit x interval (it cites ccxt#8454), so an empty page
            # there may precede listing or sit inside an outage: step past it.
            empty_span = page_limit * interval_ms if page_limit else None
            if since is None:
                raw = _walk_back(page_before, limit)
            else:
                raw = _walk_forward(page, since, lambda row: row[0], limit, empty_span)
        df = pd.DataFrame(raw, columns=["ts", "open", "high", "low", "close", "volume"])
        df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)

        if len(df) < limit and since is None:
            logger.warning(
                "fetch_ohlcv returned %d bars (requested %d) for %s %s",
                len(df),
                limit,
                symbol,
                timeframe,
            )

        if drop_incomplete:
            df = drop_incomplete_ohlcv(df, timeframe)

        return df

    def fetch_funding_rate_history(
        self,
        symbol: str,
        limit: int | None = 100,
        *,
        since: int | None = None,
    ) -> pd.DataFrame:
        """Fetch settled funding payments for a perpetual contract.

        Only meaningful for perpetual symbols (e.g. ``"BTC/USDT:USDT"``) —
        spot and dated-future markets have no funding schedule and ccxt
        raises for them.

        Returns columns: ``[ts, funding_rate]`` where ``ts`` is the
        UTC-aware payment ``datetime`` and ``funding_rate`` is the decimal
        rate paid at that settlement (positive = longs pay shorts).

        Without ``since`` this is one request for the latest ``limit``
        settlements. With it, settlements from ``since`` are walked forward
        in pages the endpoint accepts, up to ``limit``, or to now when
        ``limit`` is None.
        """
        if since is None:
            raw = self._exchange.fetch_funding_rate_history(symbol, since=None, limit=limit)
        else:
            cap = self._binance_page(_FUNDING_PAGE)
            page_size = limit if cap is None else min(limit or cap, cap)
            raw = _walk_forward(
                lambda cursor: self._exchange.fetch_funding_rate_history(
                    symbol, since=cursor, limit=page_size
                ),
                since,
                lambda row: row["timestamp"],
                limit,
            )
        df = pd.DataFrame(raw)
        if df.empty:
            return pd.DataFrame(columns=["ts", "funding_rate"])
        df = df.rename(columns={"fundingRate": "funding_rate"})
        df["ts"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
        return df[["ts", "funding_rate"]].astype({"funding_rate": float})

    def fetch_borrow_rate_history(
        self,
        symbol: str,
        limit: int | None = None,
        *,
        since: int | None = None,
    ) -> pd.DataFrame:
        """Fetch margin borrow rates for the asset a short of *symbol* borrows.

        Selling spot short means borrowing the pair's base asset, so this
        queries by that currency (``"BTC"`` for ``"BTC/USDT"``), unlike
        funding, which is quoted per contract. Meaningless for perpetuals:
        their holding cost is funding, and charging both double-counts it.

        Returns columns ``[ts, borrow_rate, rate_period_seconds]`` where
        ``borrow_rate`` is the exchange's quoted rate over
        ``rate_period_seconds`` (Binance quotes a daily rate, so 86400) --
        the caller scales it to its own bar interval. Both are returned
        because a rate without its period is not interpretable.

        ``rate_period_seconds`` is the rate's *quoting* basis, not how often
        the venue republishes: Binance quotes a daily rate but reprices it
        several times a day. ccxt hardcodes the field per exchange, so it
        cannot describe cadence even in principle.

        ``limit`` is not the bar count its OHLCV siblings take: ccxt rejects
        anything above 93 outright, and without ``since`` the venue answers
        over its own recent window regardless of the value. Leave both unset
        to get that recent window, or pass ``since`` to ask for an explicit
        one -- ccxt then derives the end from ``limit`` in *days*.

        Requires API credentials: unlike funding-rate history this is a
        signed endpoint, so a data-only deployment cannot reach it.
        """
        self._exchange.load_markets()
        base = self._exchange.market(symbol)["base"]
        raw = self._exchange.fetch_borrow_rate_history(base, since=since, limit=limit)
        df = pd.DataFrame(raw)
        if df.empty:
            return pd.DataFrame(columns=["ts", "borrow_rate", "rate_period_seconds"])
        df = df.rename(columns={"rate": "borrow_rate"})
        df["ts"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
        df["rate_period_seconds"] = df["period"].astype(float) / 1000.0
        return df[["ts", "borrow_rate", "rate_period_seconds"]].astype(
            {"borrow_rate": float, "rate_period_seconds": float}
        )

    def fetch_continuous_ohlcv(
        self,
        pair: str,
        contract_type: str,
        timeframe: str,
        limit: int = 200,
        *,
        since: int | None = None,
    ) -> pd.DataFrame:
        """Fetch OHLCV for a Binance continuous futures contract (e.g. quarterly).

        Unlike ``fetch_ohlcv``, this queries by ``(pair, contract_type)``
        rather than a dated contract symbol (e.g. ``"BTCUSDT_260925"``) —
        Binance resolves server-side which concrete contract is currently
        ``CURRENT_QUARTER``/``NEXT_QUARTER``/``PERPETUAL``, so the caller
        never has to track the expiry date or re-register a new symbol each
        quarter as the front contract rolls. Only supported on
        ``binanceusdm``/``binancecoinm`` — this hits Binance's
        ``continuousKlines`` REST endpoint directly (fapi/dapi), not a
        general ccxt feature other exchanges expose.

        Args:
            pair: Underlying pair, e.g. ``"BTCUSDT"`` — not a dated symbol.
            contract_type: ``"PERPETUAL"``, ``"CURRENT_QUARTER"``, or
                ``"NEXT_QUARTER"``.
            timeframe: Candle interval (e.g. ``"1h"``, ``"1d"``).
            limit: Max candles per page (Binance caps at 1500).
            since: Start timestamp in milliseconds.

        Returns columns: ``[ts, open, high, low, close, volume]``
        where ``ts`` is a UTC-aware ``datetime``.
        """
        if self._exchange_id not in ("binanceusdm", "binancecoinm"):
            raise ValueError(
                "fetch_continuous_ohlcv requires exchange_id='binanceusdm' or "
                f"'binancecoinm', got {self._exchange_id!r}"
            )
        method = (
            self._exchange.fapiPublicGetContinuousKlines
            if self._exchange_id == "binanceusdm"
            else self._exchange.dapiPublicGetContinuousKlines
        )
        params: dict[str, Any] = {
            "pair": pair,
            "contractType": contract_type,
            "interval": timeframe,
            "limit": limit,
        }
        if since is not None:
            params["startTime"] = since

        raw = method(params)
        df = pd.DataFrame(
            raw,
            columns=[
                "ts",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "close_ts",
                "quote_volume",
                "trades",
                "taker_buy_base",
                "taker_buy_quote",
                "ignore",
            ],
        )
        df = df[["ts", "open", "high", "low", "close", "volume"]].copy()
        df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
        for col in ("open", "high", "low", "close", "volume"):
            df[col] = df[col].astype(float)
        return df

    # ------------------------------------------------------------------
    # Order management (requires API key)
    # ------------------------------------------------------------------

    def _require_auth(self) -> None:
        if self._read_only:
            raise NotImplementedError(
                "API key not configured — CryptoAdapter is in read-only mode. "
                "Provide api_key/api_secret to enable trading."
            )

    def normalize_limit_price(self, signal: dict) -> float:
        """Return CCXT's native precision result for one limit signal."""
        validate_order_signal(signal)
        if signal.get("order_type") != "limit":
            raise ValueError("normalize_limit_price requires a limit order")
        self._exchange.load_markets()
        price = float(self._exchange.price_to_precision(signal["symbol"], signal["price"]))
        if not isfinite(price) or price <= 0:
            raise ValueError(f"{signal['symbol']} price rounds to zero or a non-finite value")
        return price

    def prepare_order(self, signal: dict) -> dict:
        """Apply CCXT precision/limit rules and reject spot short opens."""
        validate_order_signal(signal)
        self._exchange.load_markets()
        symbol = signal["symbol"]
        market = self._exchange.market(symbol)
        self._validate_contract_selection(
            symbol,
            market,
            continuous_alias=signal.get("continuous_alias", False),
            contract_month=signal.get("contract_month"),
        )
        prepared = dict(signal)

        try:
            rounded = self._exchange.amount_to_precision(symbol, signal["quantity"])
        except Exception as exc:
            # WHY: ccxt's base Exchange.amount_to_precision raises exactly
            # InvalidOrder only when the amount truncates to zero, and no
            # exchange override raises at all; subclasses mean something else.
            if not self._is_ccxt_error(exc) or type(exc).__name__ != "InvalidOrder":
                raise
            raise OrderBelowVenueMinimumError(f"{symbol} quantity rounds to zero: {exc}") from exc
        quantity = float(rounded)
        if quantity <= 0:
            raise OrderBelowVenueMinimumError(f"{symbol} quantity rounds to zero")
        prepared["quantity"] = quantity

        price = signal.get("price")
        if price is not None:
            requested_price = float(price)
            native_price = self.normalize_limit_price(signal)
            raw_increment = signal.get("price_increment")
            if raw_increment is not None:
                authoritative_price = canonicalize_price_to_increment(
                    requested_price,
                    raw_increment,
                    context=f"{symbol} limit price",
                )
                native_price = canonicalize_price_to_increment(
                    native_price,
                    raw_increment,
                    context=f"{symbol} CCXT-normalized limit price",
                )
                if native_price != authoritative_price:
                    raise ValueError(
                        f"{symbol} CCXT precision would change an authoritative limit price"
                    )
                price = authoritative_price
            else:
                price = native_price
            prepared["price"] = price

        is_spot = bool(market.get("spot") or market.get("type") == "spot")
        if (
            is_spot
            and signal["side"] == "sell"
            and signal.get("position_effect") in ("open", "add")
        ):
            raise ValueError(f"{symbol} spot inventory cannot open a short position")

        limits = market.get("limits") or {}
        self._validate_limit(quantity, limits.get("amount"), "quantity", symbol, size=True)
        if price is not None:
            self._validate_limit(price, limits.get("price"), "price", symbol)
        reference_price = price or signal.get("reference_price")
        if reference_price is not None:
            raw_contract_size = market.get("contractSize")
            if _is_contract(market) and raw_contract_size is None:
                raise ValueError(f"{symbol} derivative is missing contractSize")
            contract_size = float(raw_contract_size or 1.0)
            if contract_size <= 0:
                raise ValueError(f"{symbol} contractSize must be positive")
            notional = quantity * float(reference_price) * contract_size
            self._validate_limit(notional, limits.get("cost"), "notional", symbol, size=True)
        return prepared

    @staticmethod
    def _validate_limit(
        value: float,
        limits: dict | None,
        name: str,
        symbol: str,
        *,
        size: bool = False,
    ) -> None:
        """Check one venue limit; only a size minimum is typed as unclosable dust.

        A price outside the venue's band is a bad order, not a remainder the
        venue will never take, so it stays a plain ``ValueError``.
        """
        if not limits:
            return
        minimum = limits.get("min")
        maximum = limits.get("max")
        if minimum is not None and value < float(minimum):
            error = OrderBelowVenueMinimumError if size else ValueError
            raise error(f"{symbol} {name} {value} is below minimum {minimum}")
        if maximum is not None and value > float(maximum):
            raise ValueError(f"{symbol} {name} {value} exceeds maximum {maximum}")

    def place_order(self, signal: dict) -> dict:
        """Place an order.

        Expected *signal* keys: ``symbol``, ``side``, ``quantity``,
        ``order_type`` (``"market"`` or ``"limit"``), ``time_in_force``
        (``"day"``/``"gtc"``/``"ioc"``/``"fok"``; forwarded as ccxt's unified
        ``timeInForce`` param on a limit order only, where ``"day"`` maps to
        ``"GTC"`` — a market order carries no lifetime parameter), optionally
        ``price`` for limit orders, and optionally ``client_order_id``
        (forwarded as ccxt's unified ``clientOrderId`` param, exchange-side
        dedup/audit). A contract-market ``position_effect`` of ``"reduce"`` or
        ``"close"`` is sent with ccxt's unified ``reduceOnly`` param.

        Nothing reaches the venue before ``create_order``, so any failure up
        to it raises ``OrderRejectedError``; a ``create_order`` failure does
        only for the ccxt classes in ``_PLACEMENT_REFUSALS``.
        """
        try:
            self._require_auth()
        except NotImplementedError as exc:
            raise OrderRejectedError(str(exc), account_fault=True) from exc
        try:
            order = self._order_request(signal)
        except Exception as exc:
            raise OrderRejectedError(
                f"{signal.get('symbol')} not sent: {exc}",
                account_fault=self._is_account_refusal(exc),
            ) from exc
        try:
            result = self._exchange.create_order(**order)
        except Exception as exc:
            if not self._is_ccxt_error(exc) or type(exc).__name__ not in _PLACEMENT_REFUSALS:
                raise
            raise OrderRejectedError(str(exc), account_fault=self._is_account_refusal(exc)) from exc
        return self._backfill_fee(result, signal["symbol"])

    def _order_request(self, signal: dict) -> dict[str, Any]:
        """Validate ``signal`` and build the ``create_order`` arguments; sends nothing."""
        validate_order_signal(signal)
        self._exchange.load_markets()
        market = self._exchange.market(signal["symbol"])
        self._validate_contract_selection(
            signal["symbol"],
            market,
            continuous_alias=signal.get("continuous_alias", False),
            contract_month=signal.get("contract_month"),
        )
        order_type = signal["order_type"]
        price = signal.get("price")
        if self._exchange_id.startswith("binance"):
            validate_time_in_force(
                self._exchange_id, SUPPORTED_TIME_IN_FORCE, order_type, signal["time_in_force"]
            )
        params: dict[str, Any] = {}
        if order_type == "limit" or not self._exchange_id.startswith("binance"):
            # "day" has no ccxt/exchange equivalent on a 24/7 market with no
            # session end, so it maps to GTC (rest until cancelled).
            params["timeInForce"] = {"day": "GTC", "gtc": "GTC", "ioc": "IOC", "fok": "FOK"}[
                signal["time_in_force"]
            ]
        if signal.get("client_order_id"):
            params["clientOrderId"] = signal["client_order_id"]
        if _is_contract(market) and signal.get("position_effect") in ("reduce", "close"):
            # A stale local book must not let an exit open opposite exposure;
            # the venue refuses the order instead.
            params["reduceOnly"] = True
        return {
            "symbol": signal["symbol"],
            "type": order_type,
            "side": signal["side"],
            "amount": signal["quantity"],
            "price": price,
            "params": params,
        }

    def _backfill_fee(self, order: dict, symbol: str) -> dict:
        """Fill commission from fetch_my_trades() when missing — binanceusdm's
        create_order()/fetchOrder() never include fee, unlike spot, which
        otherwise permanently fails LiveExecutor's fill-report validation."""
        if order.get("fee") or order.get("fees"):
            return order
        if not (order.get("filled") or 0) or not order.get("id"):
            return order
        if not self._exchange.has.get("fetchMyTrades"):
            return order
        trades = self._exchange.fetch_my_trades(symbol, params={"orderId": order["id"]})
        fees = [
            trade["fee"]
            for trade in trades
            if trade.get("order") == order["id"] and trade.get("fee")
        ]
        if not fees:
            return order
        order = dict(order)
        order["fees"] = fees
        return order

    @_network_errors_unavailable
    def find_order(self, client_order_id: str, symbol: str) -> dict | None:
        """Find an open or final order after an ambiguous create response."""
        self._require_auth()
        if self._exchange.has.get("fetchOrders"):
            orders = self._exchange.fetch_orders(symbol)
        elif self._exchange.has.get("fetchOpenOrders") and self._exchange.has.get(
            "fetchClosedOrders"
        ):
            orders = self._exchange.fetch_open_orders(symbol)
            orders.extend(self._exchange.fetch_closed_orders(symbol))
        else:
            raise NotImplementedError(
                f"{self._exchange_id} cannot look up both open and final orders; "
                "durable live execution is unsupported"
            )
        matches = [
            order for order in orders if str(order.get("clientOrderId") or "") == client_order_id
        ]
        if len(matches) > 1:
            raise ValueError(f"duplicate broker clientOrderId: {client_order_id}")
        return self._backfill_fee(matches[0], symbol) if matches else None

    @_network_errors_unavailable
    def get_order(self, order_id: str, symbol: str) -> dict:
        """Return the latest cumulative CCXT order state."""
        return self._read_order(order_id, symbol)

    def _read_order(self, order_id: str, symbol: str) -> dict:
        self._require_auth()
        if not self._exchange.has.get("fetchOrder"):
            raise NotImplementedError(f"{self._exchange_id} does not support fetchOrder")
        return self._backfill_fee(self._exchange.fetch_order(order_id, symbol), symbol)

    @_network_errors_unavailable
    def list_open_orders(self, symbol: str) -> list[dict]:
        """Return currently resting orders for orphan detection."""
        self._require_auth()
        if not self._exchange.has.get("fetchOpenOrders"):
            raise NotImplementedError(f"{self._exchange_id} does not support fetchOpenOrders")
        return self._exchange.fetch_open_orders(symbol)

    def cancel_order(self, order_id: str, symbol: str) -> dict:
        """Cancel an order, then fetch its cumulative terminal state."""
        self._require_auth()
        if not self._exchange.has.get("cancelOrder"):
            raise NotImplementedError(f"{self._exchange_id} does not support cancelOrder")
        self._exchange.cancel_order(order_id, symbol)
        # Unclassified: once the cancel went out, a read that fails after it
        # must not say the call had no effect.
        return self._read_order(order_id, symbol)

    @_network_errors_unavailable
    def get_balance(self, currency: str) -> dict[str, float]:
        """Return real free/used/total balance for *currency* from the exchange."""
        self._require_auth()
        balance = self._exchange.fetch_balance()
        entry = balance.get(currency)
        if entry is None:
            # CCXT omits currencies with no balance; that absence means zero,
            # unlike a present-but-incomplete balance record.
            return {"free": 0.0, "used": 0.0, "total": 0.0}
        missing = [field for field in ("free", "used", "total") if entry.get(field) is None]
        if missing:
            raise ValueError(f"{currency} balance is missing fields: {', '.join(missing)}")
        return {
            "free": float(entry["free"]),
            "used": float(entry["used"]),
            "total": float(entry["total"]),
        }

    @_network_errors_unavailable
    def get_position(self, request: PositionRequest) -> dict:
        """Return the current position for one configured instrument.

        Returns ``{symbol, size, avg_price, unrealized_pnl}``.
        """
        self._require_auth()
        symbol = request.venue_symbol
        self._exchange.load_markets()
        market = self._exchange.market(symbol)
        self._validate_contract_selection(
            symbol,
            market,
            continuous_alias=request.continuous_alias,
            contract_month=request.contract_month,
        )
        if market.get("spot") or market.get("type") == "spot":
            balance = self._exchange.fetch_balance()
            base = market["base"]
            entry = balance.get(base) or {}
            total = entry.get("total")
            if total is None and isinstance(balance.get("total"), dict):
                total = balance["total"].get(base)
            if total is None:
                free = entry.get("free")
                used = entry.get("used")
                if free is None or used is None:
                    raise ValueError(f"{symbol} balance is missing total and free/used")
                total = float(free) + float(used)
            return {
                "symbol": request.symbol,
                "size": float(total),
                "avg_price": None,
                "unrealized_pnl": 0.0,
            }

        positions = self._exchange.fetch_positions([symbol])

        def signed_contracts(position: dict) -> float:
            if position.get("contracts") is None:
                raise ValueError(f"{symbol} derivative position is missing contracts")
            contracts = float(position["contracts"])
            if not isfinite(contracts) or contracts < 0:
                raise ValueError(f"{symbol} derivative position has invalid contracts")
            if contracts == 0:
                return 0.0
            side = position.get("side")
            if side == "long":
                return contracts
            if side == "short":
                return -contracts
            raise ValueError(f"{symbol} derivative position has unsupported side: {side!r}")

        def entry_price(position: dict) -> float:
            if position.get("entryPrice") is None:
                raise ValueError(f"{symbol} derivative position is missing entryPrice")
            return float(position["entryPrice"])

        return find_position(
            positions,
            request.symbol,
            matches=lambda p: p.get("symbol") == symbol,
            size=signed_contracts,
            avg_price=entry_price,
            pnl=lambda p: float(p.get("unrealizedPnl", 0) or 0),
        )

    @staticmethod
    def _validate_contract_selection(
        symbol: str,
        market: dict,
        *,
        continuous_alias: bool,
        contract_month: str | None,
    ) -> None:
        """Verify the common contract identity against CCXT market metadata."""
        if not isinstance(continuous_alias, bool):
            raise TypeError("continuous_alias must be a bool")
        contract_month = validate_contract_month(contract_month)
        if continuous_alias:
            raise ValueError(
                "CryptoAdapter does not order continuous aliases; "
                "configure an exact CCXT delivery symbol"
            )
        unified_symbol = market.get("symbol")
        if isinstance(unified_symbol, str) and unified_symbol and unified_symbol != symbol:
            # ccxt resolves a raw market id too, but every order it returns
            # names the unified symbol, which LiveExecutor compares against
            # the configured venue_symbol.
            raise ValueError(
                f"{symbol} must be configured as the CCXT unified symbol {unified_symbol!r}"
            )

        is_delivery_future = bool(market.get("future") or market.get("type") == "future")
        if contract_month is None:
            if is_delivery_future:
                raise ValueError(f"{symbol} delivery future requires contract_month='YYYYMM'")
            return
        if not is_delivery_future:
            raise ValueError(f"{symbol} contract_month is valid only for a CCXT delivery future")
        raw_expiry = market.get("expiry")
        if isinstance(raw_expiry, bool) or not isinstance(raw_expiry, (int, float)):
            raise ValueError(f"{symbol} delivery future has no numeric CCXT expiry")
        expiry = float(raw_expiry)
        if not isfinite(expiry):
            raise ValueError(f"{symbol} delivery future has invalid CCXT expiry")
        resolved_month = pd.to_datetime(expiry, unit="ms", utc=True).strftime("%Y%m")
        if resolved_month != contract_month:
            raise ValueError(
                f"CCXT contract month mismatch for {symbol}: "
                f"configured={contract_month}, broker={resolved_month}"
            )
