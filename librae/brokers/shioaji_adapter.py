"""ShioajiAdapter — Sinopac Shioaji adapter for Taiwan futures.

Wraps Shioaji SDK using the same flat, duck-typed adapter style as
CryptoAdapter.

Authentication is **required** for all operations (including market data).
Order placement additionally requires CA certificate activation.

Order submission is futures-only: stock (STK) contracts resolve and fetch
market data, but ``prepare_order`` rejects them before submission — there
is no stock settlement account on a certified Sinopac test account.

Credentials can be passed explicitly or loaded from environment variables
using the ``SHIOAJI_`` prefix convention::

    SHIOAJI_API_KEY, SHIOAJI_SECRET_KEY, SHIOAJI_PERSON_ID, SHIOAJI_CA_PATH

Install: ``pip install shioaji`` or ``pip install -e '.[tw-live]'``
"""

from __future__ import annotations

import base64
import functools
import hashlib
import logging
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from math import ceil, isfinite
from numbers import Real
from typing import Concatenate

import pandas as pd

from librae.config.env import CredentialConfig, Secret
from librae.config.symbols import (
    canonicalize_price_to_increment,
    get_symbol,
)
from librae.core.trading_calendar import (
    TAIFEX_INDEX_CALENDAR,
    intraday_lookback_start,
    next_segment_open_after,
    period_close,
    period_start,
    resample_session_ohlcv,
    session_lookback_days,
)
from librae.core.utils import (
    floor_to_step,
    interval_to_timedelta,
    validate_contract_month,
    validate_futures_selector,
)
from librae.live.execution_identity import ExecutionIdentity, account_fingerprint
from librae.live.executor import (
    BrokerUnavailableError,
    OrderBelowVenueMinimumError,
    PositionRequest,
)
from librae.live.interfaces import BrokerSessionLostError

from .base import (
    AdapterInfo,
    drop_incomplete_ohlcv,
    find_position,
    settled_available_at,
    validate_order_signal,
    validate_time_in_force,
    with_settled_available_at,
)
from .shioaji_stream import ShioajiBarStream, log_session_event
from .shioaji_time import fold_closing_minutes, shioaji_kbar_starts

logger = logging.getLogger(__name__)

_TAIPEI = "Asia/Taipei"

# A TAIFEX monthly future's code is its product root, a month letter (A for
# January to L for December) and the year's last digit, as TXFA7 for TXF's
# 2027-01 month. Unverified against the venue: the codes the tests use follow
# it, and dated_contract_symbol checks each against the contract's own
# delivery month, which also refuses the decade one digit cannot tell.
_MONTH_LETTERS = "ABCDEFGHIJKL"

# TAIFEX order conditions are ROD, IOC and FOK: there is no multi-day resting
# order, so "gtc" has no equivalent, and a market order cannot be ROD
# (rejected as op_code 9938).
SUPPORTED_TIME_IN_FORCE: dict[str, frozenset[str]] = {
    "limit": frozenset({"day", "ioc", "fok"}),
    "market": frozenset({"ioc", "fok"}),
}


def _require_shioaji():
    """Import and return shioaji, raising a friendly error if missing."""
    try:
        import shioaji

        return shioaji
    except ImportError as e:
        raise ImportError(
            "ShioajiAdapter requires the optional 'tw-live' dependencies. "
            "From a repository clone run: uv sync --extra tw-live. "
            "For a direct install, include Librae's 'tw-live' extra."
        ) from e


# The SDK's own types for a transport failure, a request timeout and server
# maintenance (HTTP 503), per its type stub (shioaji 1.7.0, ``_core.pyi``).
# Which one a network blip raises has not been observed live.
_UNANSWERED_ERRORS = ("ShioajiConnectionError", "ShioajiTimeoutError", "SystemMaintenance")

# The subcode the SDK names a call with no session to the server, so the venue
# never saw it. Its type varies: on 2026-12-09 every contract lookup raised it
# as ShioajiValueError until the process restarted, its text ending
# "code: NotReady, SubCode(SessionNotEstablished)" (see ``shioaji_stream``).
_NO_SESSION_SUBCODE = "SubCode(SessionNotEstablished)"

# The SDK's type for a call without a valid session, which only a new login
# clears (``ShioajiBarStream.counts_as_lost``). Just after a login a read that
# raises it is unanswered; after that ``_lost_session_ends_the_run`` applies.
_NO_SESSION_ERROR = "AuthError"


def _lost_session_ends_the_run[**P, R](
    call: Callable[Concatenate[ShioajiAdapter, P], R],
) -> Callable[Concatenate[ShioajiAdapter, P], R]:
    """Raise ``BrokerSessionLostError`` for an SDK error that says the session is gone.

    That is ``ShioajiBarStream.counts_as_lost``, whatever the hour, so the
    run ends for a new login rather than skip reconciliation rounds or refuse
    an order until it halts. Every other error keeps its type.
    """

    @functools.wraps(call)
    def wrapper(self: ShioajiAdapter, /, *args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return call(self, *args, **kwargs)
        except Exception as exc:
            if not self._bar_stream.counts_as_lost(exc):
                raise
            raise BrokerSessionLostError(
                f"Shioaji session lost: {type(exc).__name__}: {exc}"
            ) from exc

    return wrapper


def _unanswered_reads_unavailable[**P, R](
    read: Callable[Concatenate[ShioajiAdapter, P], R],
) -> Callable[Concatenate[ShioajiAdapter, P], R]:
    """Classify a reconciliation or order status read Shioaji left unanswered or lost its session.

    Every other SDK error keeps its type and fails closed.
    """
    answered_or_lost = _lost_session_ends_the_run(read)

    @functools.wraps(read)
    def wrapper(self: ShioajiAdapter, /, *args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return answered_or_lost(self, *args, **kwargs)
        except Exception as exc:
            # An SDK error implies the SDK is imported; without it nothing classifies.
            sdk = sys.modules.get("shioaji")
            unanswered = (
                tuple(getattr(sdk, name) for name in (*_UNANSWERED_ERRORS, _NO_SESSION_ERROR))
                if sdk
                else ()
            )
            no_session = (
                sdk is not None
                and isinstance(exc, getattr(sdk, "ShioajiError", ()))
                and _NO_SESSION_SUBCODE in str(exc)
            )
            if not (isinstance(exc, unanswered) or no_session):
                raise
            raise BrokerUnavailableError(str(exc)) from exc

    return wrapper


@dataclass
class ShioajiCredentials(CredentialConfig):
    """Credentials for Sinopac Shioaji API."""

    api_key: Secret = field(default_factory=Secret)
    secret_key: Secret = field(default_factory=Secret)
    person_id: Secret = field(default_factory=Secret)
    ca_path: str = ""
    ca_password: Secret = field(default_factory=Secret)
    sandbox: bool = False

    def __post_init__(self) -> None:
        super().__post_init__()
        if isinstance(self.sandbox, str):
            self.sandbox = self.sandbox.lower() == "true"
        # Both or neither: half a pair is a typo'd env var name, and the
        # adapter would otherwise treat it as an intentional read-only run.
        # ca_path/ca_password stay optional — no CA is a supported data-only mode.
        if bool(self.api_key) != bool(self.secret_key):
            raise ValueError(
                "api_key and secret_key must be set together or both left empty "
                "(env: SHIOAJI_API_KEY / SHIOAJI_SECRET_KEY)"
            )


class ShioajiAdapter:
    """Taiwan futures adapter backed by Shioaji SDK (order submission is
    futures-only — see module docstring).

    Parameters
    ----------
    credentials : ShioajiCredentials | None
        If None, loads from env vars with ``SHIOAJI_`` prefix (including
        ``SHIOAJI_SANDBOX``).
    simulation : bool
        If True, use Shioaji simulation mode (paper trading). Mirrors
        CryptoAdapter's ``sandbox`` param — deliberately orthogonal to
        RunConfig.mode (sim/live): mode decides whether LiveExecutor
        submits real orders at all, this decides which Shioaji venue an
        adapter instance talks to. ``credentials.sandbox`` takes
        precedence when both are supplied, same as CryptoAdapter.
    trading_enabled : bool
        If False (default), the CA certificate is never touched and
        ``place_order``/``get_position`` raise ``NotImplementedError`` —
        market data needs no certificate, so a stale ``ca_path`` cannot
        break a data-only caller. If True, the certificate is activated
        during ``__init__`` and an unusable one fails the run at startup
        rather than at its first order.

    Unlike CryptoAdapter, Shioaji **requires** login for all operations
    including market data. The adapter logs in during ``__init__``.
    Call ``close()`` or use as context manager to log out.
    """

    market_data_route = "shioaji"
    # A Shioaji Deal carries only seq, price, quantity and ts (shioaji 1.7.0
    # and 1.8.1 type stubs; https://sinotrade.github.io/tutor/order/FutureOption/).
    # A futures fee appears only in account queries keyed to positions, not
    # orders: position detail, realized profit and loss, and margin's daily
    # totals (https://sinotrade.github.io/tutor/accounting/position/), most of
    # which the simulation venue does not serve
    # (https://sinotrade.github.io/tutor/simulation/).
    fill_reports_carry_fees = False

    def market_data_available_at(
        self,
        ts: pd.Timestamp,
        timeframe: str,
        *,
        calendar_id: str,
        session_mode: str,
    ) -> pd.Timestamp:
        """When the bar at ``ts`` is safe to observe: the ``available_at`` a
        fetch stamps on it (``settled_available_at``).

        A fetch serves every segment, so only ``extended`` bars are its."""
        if session_mode != "extended":
            raise ValueError(
                f"Shioaji bars carry every session; session_mode={session_mode!r} is not served"
            )
        return settled_available_at(ts, timeframe, calendar_id)

    def __init__(
        self,
        credentials: ShioajiCredentials | None = None,
        simulation: bool = False,
        *,
        trading_enabled: bool = False,
    ) -> None:
        sj = _require_shioaji()
        creds = credentials or ShioajiCredentials.from_env("SHIOAJI")
        simulation = creds.sandbox or simulation

        if not creds.api_key or not creds.secret_key:
            raise ValueError(
                "Shioaji requires API credentials for all operations. "
                "Set SHIOAJI_API_KEY and SHIOAJI_SECRET_KEY env vars, "
                "or pass ShioajiCredentials explicitly."
            )

        self._api = sj.Shioaji(simulation=simulation)
        # Before login: the SDK's default handler prints each session event,
        # info included, and that text carries the account identifier.
        self._api.set_event_callback(log_session_event)
        # login() takes no person_id (removed upstream — it returns the
        # accounts tied to api_key instead); person_id is still needed by
        # activate_ca() below to pick which account's CA to activate.
        self._api.login(api_key=creds.api_key.reveal(), secret_key=creds.secret_key.reveal())
        self._execution_environment = "paper" if simulation else "production"
        self._bar_stream = ShioajiBarStream(self._api, self._kbars_minutes)
        logger.info("Shioaji login successful (simulation=%s)", simulation)

        self._read_only = True
        if trading_enabled:
            # login() has already succeeded, so any failure here must log out
            # before it leaves the constructor or the session outlives its owner.
            try:
                if not creds.ca_path:
                    raise ValueError(
                        "Shioaji order placement requires a CA certificate: "
                        "set SHIOAJI_CA_PATH, or drop trading_enabled for market data."
                    )
                activated = self._api.activate_ca(
                    ca_path=creds.ca_path,
                    ca_passwd=creds.ca_password.reveal(),
                    person_id=creds.person_id.reveal(),
                )
                # Documented success is True; `is False` rather than a falsy
                # test so a build that returns None on success still passes.
                if activated is False:
                    raise ValueError(f"Shioaji rejected the CA certificate at {creds.ca_path}")
            except Exception:
                self.close()
                raise
            self._read_only = False
            logger.info("Shioaji CA activated — trading enabled")

    def info(self) -> AdapterInfo:
        return AdapterInfo(
            adapter_id="shioaji",
            venue="SINOPAC",
            market_type="tw_futures",
        )

    def execution_identity(self) -> ExecutionIdentity:
        # login() returns whichever accounts the api_key owns — futures/options,
        # stock, or both — and this adapter trades all of them (place_order and
        # get_position both branch on security_type). Fingerprint every account
        # the login actually exposed instead of assuming a futures account:
        # a stock-only login has futopt_account=None and would otherwise be
        # unable to report an identity at all.
        return ExecutionIdentity(
            broker="shioaji",
            environment=self._execution_environment,
            endpoint="sinopac",
            account_fingerprint=account_fingerprint(
                "shioaji",
                *(
                    str(getattr(account, "account_id", "") or "")
                    for account in (
                        getattr(self._api, "futopt_account", None),
                        getattr(self._api, "stock_account", None),
                    )
                ),
            ),
        )

    # ------------------------------------------------------------------
    # Market data
    # ------------------------------------------------------------------

    def fetch_ohlcv(
        self,
        symbol: str,
        timeframe: str = "1m",
        *,
        start: datetime | str | None = None,
        end: datetime | str | None = None,
        limit: int = 200,
        drop_incomplete: bool = False,
        calendar_id: str | None = None,
        continuous_alias: bool = False,
        contract_month: str | None = None,
    ) -> pd.DataFrame:
        """Fetch OHLCV via Shioaji kbars API.

        Shioaji kbars always returns 1-min bars. When *timeframe* is coarser,
        the result is resampled on the instrument's calendar boundaries.
        Futures default to ``XTAIFEX`` and stocks to ``XTAI``; callers must
        override ``calendar_id`` for products with a different session.

        Shioaji's raw kbar ``ts`` is a Taipei wall clock posing as UTC and
        marks the minute's end; ``shioaji_time.shioaji_kbar_starts`` turns
        it into the UTC minute start before any resampling.

        Args:
            symbol: Contract code (e.g. ``"TXFR1"``, ``"2330"``).
            timeframe: Target candle interval, ccxt or canonical format
                (e.g. ``"1m"``, ``"5m"``, ``"30m"``, ``"1h"``, ``"1d"``) —
                same convention as CryptoAdapter.
            start/end: Taipei dates, as ``"YYYY-MM-DD"`` or a datetime (an
                aware one counts by its Taipei date); ``end`` defaults to
                today and needs ``start``. A daily window the trading
                calendar cannot place, at or past either end of its range,
                raises ``ValueError`` before any query.
                Returns only whole bars: intraday bars starting on these
                dates and daily bars of these trading days, with the minutes
                fetched as far either side as those bars reach (a TAIFEX
                daily bar opens the night before its trading day). If both
                are omitted, fetches the most recent *limit* bars, intraday
                ones through the dates the trading calendar says hold them
                and daily ones through such a window of their trading days,
                from the future's tick subscription (see ``shioaji_stream``), since
                Shioaji rules out polling kbars() during the session. That
                path is verified for futures only: a dateless fetch of any
                other contract raises ``ValueError``. A range longer than Shioaji's 30-day
                kbars() query limit is fetched in multiple chunked calls and
                concatenated transparently.
            limit: Max bars (used only when start/end are omitted).
            drop_incomplete: Drop the newest bar unless the source has
                shown it closed (see ``drop_incomplete_ohlcv``), and any bar
                holding a streamed minute that may lack trades.
            calendar_id: Trading-calendar identifier used for resampling.
            continuous_alias: For futures only, require a native R1/R2 route.
            contract_month: For exact futures only, expected ``YYYYMM`` month.

        Returns columns: ``[ts, open, high, low, close, volume, available_at]``
        where ``ts`` is the true UTC-aware bar-start datetime and
        ``available_at`` comes from ``market_data_available_at``.
        """

        def selected_contract() -> object:
            contract = self._resolve_contract(symbol)
            self._validate_contract_selection(
                contract,
                continuous_alias=continuous_alias,
                contract_month=contract_month,
            )
            return contract

        dateless = not start and not end
        # A live poll's lookup counts toward a lost session; only a future,
        # on its default calendar unless given one, is polled.
        contract = (
            self._bar_stream.contract(selected_contract, calendar_id or TAIFEX_INDEX_CALENDAR)
            if dateless
            else selected_contract()
        )
        security_type = getattr(contract, "security_type", None)
        if dateless and security_type != "FUT":
            # The tick path is verified on TAIFEX futures only; how stock,
            # index and option ticks make kbars() minutes is unverified.
            # kbars() is capped at 270 queries a session
            # (https://sinotrade.github.io/zh/tutor/limit/), so it cannot
            # stand in for it.
            raise ValueError(
                f"Shioaji {symbol!r} ({security_type}) cannot be polled without a date "
                "window: the tick path is verified for futures only, and polling "
                "kbars() would exhaust its query quota; pass start (and end)"
            )
        resolved_calendar = calendar_id or (
            TAIFEX_INDEX_CALENDAR if security_type == "FUT" else "XTAI"
        )

        empty = pd.DataFrame(
            columns=["ts", "open", "high", "low", "close", "volume", "available_at"]
        )
        if dateless and interval_to_timedelta(timeframe) == timedelta(days=1):
            start = _dateless_first_day(limit, resolved_calendar)
        today = pd.Timestamp.now(tz=_TAIPEI).date()
        window = None
        complete_through = None
        if start:
            last_day = _to_date(end) if end else today
            window = _date_window(_to_date(start), last_day, timeframe, resolved_calendar)
            bars_from, bars_before, first_query_day, last_query_day = window
            # No minute stamped after today exists to fetch.
            last_query_day = min(last_query_day, today)
            if bars_from >= bars_before or first_query_day > last_query_day:
                return empty
        elif end:
            raise ValueError("a date window needs start; end alone has no first date")
        else:
            first_query_day = _dateless_first_intraday_day(limit, timeframe, resolved_calendar)
            last_query_day = today
        if dateless:
            streamed, earlier = self._streamed_contract(contract, resolved_calendar)
            df, complete_through = self._bar_stream.minutes(
                streamed,
                first_query_day,
                last_query_day,
                resolved_calendar,
                complete_only=drop_incomplete,
                series=str(contract.code),
                earlier=earlier,
            )
        else:
            df = self._kbars_minutes(contract, first_query_day, last_query_day, resolved_calendar)
        if df.empty:
            return empty

        # Resample if requested timeframe is coarser than 1-min
        if timeframe != "1m":
            target_seconds = int(interval_to_timedelta(timeframe).total_seconds())
            # kbars() answers by whole stamp dates (see _date_window), so take
            # a poll's window to open at the Taipei midnight of the first raw
            # stamp (the first minute's end), not at the first minute: a thin
            # contract may not trade at once.
            window_open = (df["ts"].min() + pd.Timedelta(minutes=1)).tz_convert(_TAIPEI).normalize()
            df = resample_session_ohlcv(
                df.set_index("ts"),
                target_seconds,
                resolved_calendar,
            ).reset_index()
            # An intraday bucket that opened before the poll's first date,
            # mid night session, lacks its head: drop it rather than return it
            # as a whole bar.
            if window is None:
                df = df.loc[df["ts"] >= window_open].reset_index(drop=True)
        if window is not None:
            df = df.loc[(df["ts"] >= bars_from) & (df["ts"] < bars_before)].reset_index(drop=True)

        if drop_incomplete:
            if complete_through is None:
                df = drop_incomplete_ohlcv(
                    df,
                    timeframe,
                    calendar_id=resolved_calendar,
                )
            else:
                # The stream left minutes from here to kbars(): a bar reaching
                # past it may lack some even after it closed. Every bar before
                # it is whole, though the later one that shows so is not here.
                settled = pd.Timestamp(complete_through, tz=UTC)
                while not df.empty and (
                    period_close(df["ts"].iloc[-1], timeframe, resolved_calendar) > settled
                ):
                    df = df.iloc[:-1]
        if dateless and len(df) > limit:
            df = df.tail(limit).reset_index(drop=True)

        df = with_settled_available_at(
            df[["ts", "open", "high", "low", "close", "volume"]], timeframe, resolved_calendar
        )
        return df.reset_index(drop=True)

    def _kbars_minutes(
        self, contract: object, first_day: date, last_day: date, calendar_id: str
    ) -> pd.DataFrame:
        """kbars() minutes stamped ``first_day`` to ``last_day``, start-stamped
        in UTC, in as few queries as Shioaji's 30-day limit allows."""
        return _kbar_frame(
            (
                self._api.kbars(
                    contract=contract,
                    start=chunk_start.isoformat(),
                    end=chunk_end.isoformat(),
                )
                for chunk_start, chunk_end in _kbar_date_chunks(
                    first_day, last_day, _MAX_KBAR_QUERY_DAYS
                )
            ),
            calendar_id,
        )

    # ------------------------------------------------------------------
    # Order management (requires CA)
    # ------------------------------------------------------------------

    def _require_auth(self) -> None:
        if self._read_only:
            raise NotImplementedError(
                "ShioajiAdapter is read-only: built for market data, so no CA "
                "certificate was activated. Pass trading_enabled=True to place orders."
            )

    @_lost_session_ends_the_run
    def prepare_order(self, signal: dict) -> dict:
        """Normalize quantity and validate known fixed-price constraints."""
        validate_order_signal(signal)
        contract = self._resolve_contract(signal["symbol"])
        self._validate_contract_selection(
            contract,
            continuous_alias=signal.get("continuous_alias", False),
            contract_month=signal.get("contract_month"),
        )
        if getattr(contract, "security_type", None) == "STK":
            raise ValueError(
                f"{signal['symbol']} is a Taiwan stock; ShioajiAdapter supports "
                "futures order submission only. Stock market data remains "
                "available via fetch_ohlcv."
            )
        prepared = dict(signal)
        quantity = floor_to_step(float(signal["quantity"]), 1.0)
        if quantity < 1:
            raise OrderBelowVenueMinimumError(f"{signal['symbol']} quantity rounds below one lot")
        prepared["quantity"] = quantity

        if signal.get("order_type") == "limit":
            price = float(signal["price"])
            raw_increment = signal.get("price_increment")
            if raw_increment is not None:
                price = canonicalize_price_to_increment(
                    price,
                    raw_increment,
                    context=f"{signal['symbol']} limit price",
                )
            raw_lower = getattr(contract, "limit_down", None)
            raw_upper = getattr(contract, "limit_up", None)
            if raw_lower is None or raw_upper is None:
                raise ValueError(f"{signal['symbol']} contract is missing price-limit boundaries")
            lower = float(raw_lower)
            upper = float(raw_upper)
            if not isfinite(lower) or not isfinite(upper) or lower <= 0 or upper <= lower:
                raise ValueError(f"{signal['symbol']} contract has invalid price-limit boundaries")
            if price < lower:
                raise ValueError(f"{signal['symbol']} price is below limit_down {lower}")
            if price > upper:
                raise ValueError(f"{signal['symbol']} price exceeds limit_up {upper}")
            # A missing fixed increment is intentional for price-band markets.
            # Preserve the requested price and let Shioaji/the venue perform
            # its authoritative variable-tick validation.
            prepared["price"] = price
        return prepared

    def place_order(self, signal: dict) -> dict:
        """Place an order.

        Expected *signal* keys: ``symbol``, ``side`` (``"buy"``/``"sell"``),
        ``quantity``, ``order_type`` (``"market"``/``"limit"``),
        ``time_in_force`` (``"day"``/``"ioc"``/``"fok"`` — no ``"gtc"``),
        and optionally ``price`` for limit orders.

        ``custom_field`` is assumed to hold six characters (unverified against
        the venue: the SDK declares it ``Optional[str]`` with no length bound),
        so a deterministic base32 digest of ``client_order_id`` is used for
        restart lookup. Duplicate digest matches fail closed instead of
        guessing ownership.
        """
        self._require_auth()
        validate_order_signal(signal)

        sj = _require_shioaji()
        contract = self._resolve_contract(signal["symbol"])
        self._validate_contract_selection(
            contract,
            continuous_alias=signal.get("continuous_alias", False),
            contract_month=signal.get("contract_month"),
        )
        is_futures = getattr(contract, "security_type", None) == "FUT"

        # shioaji >=1.4 moved these enums from shioaji.order.* to top-level
        # shioaji.* (member names unchanged) — sj.order.Action etc. raises
        # AttributeError on current versions.
        action = sj.Action.Buy if signal["side"] == "buy" else sj.Action.Sell
        is_limit = signal["order_type"] == "limit"
        if is_futures:
            price_type = sj.FuturesPriceType.LMT if is_limit else sj.FuturesPriceType.MKT
        else:
            price_type = sj.StockPriceType.LMT if is_limit else sj.StockPriceType.MKT

        # Market orders (MKT) are rejected by TAIFEX/TWSE with ROD (rest-of-day)
        # time-in-force -- confirmed live 2026-07-20, op_code 9938: "市價單不允許
        # 當日有效委託(ROD)". A market order that stays resting all day is a
        # contradiction in terms; it must be IOC or FOK. Both rules live in
        # SUPPORTED_TIME_IN_FORCE, which the run's preflight reads too.
        time_in_force = signal["time_in_force"]
        validate_time_in_force(
            "shioaji",
            SUPPORTED_TIME_IN_FORCE,
            "limit" if is_limit else "market",
            time_in_force,
        )
        order_type = {
            "day": sj.OrderType.ROD,
            "ioc": sj.OrderType.IOC,
            "fok": sj.OrderType.FOK,
        }[time_in_force]

        # shioaji >=1.5 deprecated the generic Order() in favour of
        # StockOrder()/FuturesOrder() (place_order's type hint is now
        # Union[StockOrder, FuturesOrder]) — confirmed via DeprecationWarning
        # running against a real sandbox session 2026-07-26.
        order_cls = sj.FuturesOrder if is_futures else sj.StockOrder
        quantity = float(signal["quantity"])
        if not quantity.is_integer() or quantity < 1:
            raise ValueError("Shioaji quantity must be a positive whole lot; call prepare_order")
        order_kwargs = dict(
            price=signal.get("price", 0),
            quantity=int(quantity),
            action=action,
            price_type=price_type,
            order_type=order_type,
        )
        if signal.get("client_order_id"):
            order_kwargs["custom_field"] = self.broker_client_order_id(signal["client_order_id"])
        order = order_cls(**order_kwargs)
        trade = self._api.place_order(contract, order)
        return self._trade_to_order(trade, symbol=signal["symbol"])

    @_unanswered_reads_unavailable
    def find_order(self, client_order_id: str, symbol: str) -> dict | None:
        """Find an order by its deterministic six-character custom field."""
        self._require_auth()
        tag = self.broker_client_order_id(client_order_id)
        matches = [
            trade
            for trade in self._trades(symbol)
            if str(getattr(trade.order, "custom_field", "") or "") == tag
        ]
        if len(matches) > 1:
            raise ValueError(f"duplicate Shioaji custom_field digest: {tag}")
        return self._trade_to_order(matches[0], symbol=symbol) if matches else None

    @_unanswered_reads_unavailable
    def get_order(self, order_id: str, symbol: str) -> dict:
        """Refresh and return one cumulative Shioaji Trade state."""
        self._require_auth()
        for trade in self._trades(symbol):
            status_id = str(getattr(trade.status, "id", "") or "")
            order_obj_id = str(getattr(trade.order, "id", "") or "")
            if order_id in (status_id, order_obj_id):
                return self._trade_to_order(trade, symbol=symbol)
        raise LookupError(f"Shioaji order not found: {order_id}")

    @_unanswered_reads_unavailable
    def list_open_orders(self, symbol: str) -> list[dict]:
        """Return non-final orders after refreshing the account state."""
        open_statuses = {"PendingSubmit", "PreSubmitted", "Submitted", "PartFilled"}
        return [
            self._trade_to_order(trade, symbol=symbol)
            for trade in self._trades(symbol)
            if str(
                getattr(
                    getattr(trade.status, "status", ""),
                    "value",
                    getattr(trade.status, "status", ""),
                )
            )
            in open_statuses
        ]

    def cancel_order(self, order_id: str, symbol: str) -> dict:
        """Cancel a Shioaji Trade object and return its refreshed state.

        Its reads stay unclassified: once the cancel went out, a refresh that
        fails after it must not say the call had no effect.
        """
        self._require_auth()
        for trade in self._trades(symbol):
            status_id = str(getattr(trade.status, "id", "") or "")
            order_obj_id = str(getattr(trade.order, "id", "") or "")
            if order_id in (status_id, order_obj_id):
                self._api.cancel_order(trade)
                self._api.update_status(trade=trade)
                return self._trade_to_order(trade, symbol=symbol)
        raise LookupError(f"Shioaji order not found: {order_id}")

    def _trades(self, symbol: str) -> list:
        contract = self._resolve_contract(symbol)
        contract_codes = self._contract_codes(contract)
        self._api.update_status()
        return [
            trade
            for trade in self._api.list_trades()
            if str(getattr(trade.contract, "code", "")) in contract_codes
        ]

    def broker_client_order_id(self, client_order_id: str) -> str:
        """Map Librae's durable id to the six-character custom field this adapter assumes."""
        digest = hashlib.sha256(client_order_id.encode()).digest()
        return base64.b32encode(digest).decode("ascii")[:6]

    @staticmethod
    def _trade_to_order(trade, *, symbol: str | None = None) -> dict:
        """Translate a Shioaji Trade into one cumulative execution report."""
        status = trade.status
        order = trade.order
        deals = list(getattr(status, "deals", None) or [])
        requested = getattr(status, "order_quantity", None)
        if not isinstance(requested, Real) or requested <= 0:
            # A Trade returned straight from place_order may not carry the
            # venue-side order_quantity yet; the order we sent is the
            # requested quantity and must match the tracked request exactly.
            requested = getattr(order, "quantity", 0)
        filled = getattr(status, "deal_quantity", 0)
        filled = float(filled) if isinstance(filled, Real) else 0.0
        result = {
            "id": str(getattr(status, "id", "") or getattr(order, "id", "") or ""),
            "status": str(
                getattr(
                    getattr(status, "status", "unknown"),
                    "value",
                    getattr(status, "status", "unknown"),
                )
            ),
            "amount": float(requested),
            "filled": filled,
        }
        client_order_id = getattr(order, "custom_field", None)
        if isinstance(client_order_id, str) and client_order_id:
            result["clientOrderId"] = client_order_id
        if symbol is not None:
            # The caller resolves and filters the concrete Shioaji contract for
            # this venue symbol before mapping it back to the shared contract.
            result["symbol"] = symbol
        raw_side = getattr(order, "action", None)
        side = getattr(raw_side, "value", raw_side)
        if isinstance(side, str) and side.lower() in ("buy", "sell"):
            result["side"] = side.lower()
        if filled and deals:
            result["average"] = (
                sum(float(deal.price) * float(deal.quantity) for deal in deals) / filled
            )
            result["executed_at"] = max(
                getattr(deal, "datetime", None) or datetime.fromtimestamp(float(deal.ts), tz=UTC)
                for deal in deals
            )
        return result

    @_unanswered_reads_unavailable
    def get_position(self, request: PositionRequest) -> dict:
        """Return the current position for one configured instrument."""
        self._require_auth()
        sj = _require_shioaji()
        symbol = request.venue_symbol
        contract = self._resolve_contract(symbol)
        self._validate_contract_selection(
            contract,
            continuous_alias=request.continuous_alias,
            contract_month=request.contract_month,
        )
        contract_codes = self._contract_codes(contract)
        account = (
            self._api.futopt_account
            if getattr(contract, "security_type", None) == "FUT"
            else self._api.stock_account
        )
        positions = self._api.list_positions(account=account)

        def signed_quantity(position: object) -> float:
            quantity = float(position.quantity)
            if not isfinite(quantity) or quantity < 0:
                raise ValueError(f"invalid Shioaji position quantity for {symbol}: {quantity!r}")
            if quantity == 0:
                return 0.0
            if position.direction == sj.Action.Buy:
                return quantity
            if position.direction == sj.Action.Sell:
                return -quantity
            raise ValueError(
                f"unknown Shioaji position direction for {symbol}: {position.direction!r}"
            )

        return find_position(
            positions,
            request.symbol,
            matches=lambda p: str(p.code) in contract_codes,
            size=signed_quantity,
            avg_price=lambda p: p.price,
            pnl=lambda p: getattr(p, "pnl", 0),
        )

    @_unanswered_reads_unavailable
    def dated_contract_symbol(self, venue_symbol: str, contract_month: str) -> str:
        """The code of ``contract_month`` of the future whose R1/R2 alias is ``venue_symbol``.

        The engine sends a rolled series' orders and position reads there,
        never to the alias, which resolves to the month it points at when the
        order arrives. The code is built (``_MONTH_LETTERS``) and then checked
        against the venue's delivery month for it.
        """
        month = validate_contract_month(contract_month)
        assert month is not None
        alias = self._resolve_contract(venue_symbol)
        self._validate_contract_selection(alias, continuous_alias=True, contract_month=None)
        code = _dated_code(alias, month)
        self._validate_contract_selection(
            self._resolve_contract(code), continuous_alias=False, contract_month=month
        )
        return code

    @_unanswered_reads_unavailable
    def get_balance(self, currency: str) -> dict[str, float]:
        """Return futures account margin balance (TWD only — Shioaji futures
        accounts don't hold other currencies).

        Verified against a live Shioaji sandbox session on 2026-07-26:
        ``margin()`` returns ``Margin(equity=..., available_margin=...,
        risk_indicator=...)`` — ``equity``, not ``equity_amount`` (reading
        that name would silently set ``total``/``used`` to 0 regardless of
        actual account equity).
        """
        self._require_auth()
        if currency != "TWD":
            raise ValueError(f"Shioaji futures balance supports TWD only, got {currency!r}")
        margin = self._api.margin()
        raw_total = getattr(margin, "equity", None)
        raw_free = getattr(margin, "available_margin", None)
        if raw_total is None or raw_free is None:
            raise ValueError("Shioaji margin is missing equity or available_margin")
        total = float(raw_total)
        free = float(raw_free)
        if not isfinite(total) or not isfinite(free):
            raise ValueError("Shioaji margin contains non-finite balance values")
        return {"free": free, "used": total - free, "total": total}

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Logout from Shioaji API."""
        try:
            self._api.logout()
            logger.info("Shioaji logout successful")
        except Exception as e:
            logger.warning("Shioaji logout failed: %s", e)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    def _resolve_contract(self, symbol: str):
        """Resolve a symbol string to a Shioaji contract object."""
        # api.Contracts (capitalised, split .Futures/.Stocks lookup) is
        # deprecated in favour of api.contracts (lowercase, "contracts v2")
        # — confirmed via DeprecationWarning against a real sandbox session
        # 2026-07-26. api.contracts.futures/.stocks turned out to be
        # *methods*, not sub-containers with a .get() like the legacy API
        # (confirmed via AttributeError against the same session) — the v2
        # container instead exposes a single unified .get(symbol) covering
        # futures/stocks/options/index, so there's no fallback branch left.
        contract = self._api.contracts.get(symbol)
        if contract is None:
            raise ValueError(f"Unknown symbol: {symbol}")
        return contract

    def _streamed_contract(
        self, contract: object, calendar_id: str
    ) -> tuple[object, tuple[int, object] | None]:
        """What a live poll of ``contract`` streams, and where its minutes switch.

        A registered R1 alias reads as the venue's stored R1: a month through
        its last trade (``SymbolInfo.last_trading_close``, 13:30 on a TAIFEX
        index future's final settlement day), the next month from then on,
        which trades to the session's close. So from the latest last trade on
        the poll subscribes to, and asks ``kbars()`` for, the dated contract
        the alias stands for, and the next month while the alias still names
        the one that stopped; minutes before it are the alias's ``kbars()``.
        Returned as the dated contract, looked up once a session, and the
        switch's start with the alias. On the 202612 final settlement day
        (2026-12-16) the SDK's MXFR1 still named the expiring MXFL6 at a 13:48
        login, 18 minutes after its last trade, and a run polling the alias
        served none of MXFA7's 13:30-13:44 minutes, though the alias named
        MXFA7 and was seeded again from 13:55. Any other contract, R2
        included, is polled as itself.
        """
        code = str(getattr(contract, "code", ""))
        target = str(getattr(contract, "target_code", "") or "")
        expiry = _latest_expiry(code) if target and code.endswith("R1") else None
        if expiry is None:
            return contract, None
        month, switch = expiry
        if target == _dated_code(contract, month):
            index = int(month[:4]) * 12 + int(month[4:])
            month = f"{index // 12}{index % 12 + 1:02d}"
            target = _dated_code(contract, month)
            following: str | None = month
        else:
            following = None

        def lookup() -> object:
            dated = self._resolve_contract(target)
            if following is not None:
                self._validate_contract_selection(
                    dated, continuous_alias=False, contract_month=following
                )
            return dated

        dated = self._bar_stream.contract(lookup, calendar_id, key=target)
        return dated, (switch.value, contract)

    def _validate_contract_selection(
        self,
        contract: object,
        *,
        continuous_alias: bool,
        contract_month: str | None,
    ) -> None:
        """Verify the common contract identity against Shioaji metadata."""
        if not isinstance(continuous_alias, bool):
            raise TypeError("continuous_alias must be a bool")
        contract_month = validate_contract_month(contract_month)
        is_futures = getattr(contract, "security_type", None) == "FUT"
        if not is_futures:
            if continuous_alias or contract_month is not None:
                raise ValueError(
                    "continuous_alias and contract_month are valid only for Shioaji futures"
                )
            return
        validate_futures_selector(
            continuous_alias,
            contract_month,
            context="Shioaji future",
            alias_meaning="the venue's native R1/R2 alias",
        )

        code = str(getattr(contract, "code", "") or "")
        target_code = str(getattr(contract, "target_code", "") or "")
        is_native_alias = bool(target_code) or code.endswith(("R1", "R2"))
        if continuous_alias:
            if not is_native_alias:
                raise ValueError(f"Shioaji contract {code!r} is not a continuous R1/R2 alias")
            return
        if is_native_alias:
            raise ValueError(
                f"Shioaji exact contract_month={contract_month} cannot use "
                f"continuous alias {code!r}"
            )

        info = self._api.contracts.info(contract)
        resolved_month = str(
            getattr(info, "delivery_month", None) or getattr(contract, "delivery_month", "") or ""
        )
        if not resolved_month:
            raise ValueError(f"Shioaji contract {code!r} has no delivery_month metadata")
        if resolved_month != contract_month:
            raise ValueError(
                f"Shioaji contract month mismatch for {code!r}: "
                f"configured={contract_month}, broker={resolved_month}"
            )

    @staticmethod
    def _contract_codes(contract: object) -> set[str]:
        """Return native codes that may appear in Shioaji order/position state."""
        codes = {
            str(value)
            for value in (
                getattr(contract, "code", None),
                getattr(contract, "target_code", None),
            )
            if value
        }
        if not codes:
            raise ValueError("Shioaji contract has no stable code")
        return codes


def _dated_code(alias: object, contract_month: str) -> str:
    """The code of ``contract_month`` of the future whose R1/R2 alias is ``alias`` (``_MONTH_LETTERS``)."""
    code = str(getattr(alias, "code", ""))
    root = code[:-2]
    if not root or not code.endswith(("R1", "R2")):
        raise ValueError(f"Shioaji alias {code!r} names no product root")
    return f"{root}{_MONTH_LETTERS[int(contract_month[4:]) - 1]}{contract_month[3]}"


def _latest_expiry(symbol: str) -> tuple[str, pd.Timestamp] | None:
    """The month of registered ``symbol``'s product that last stopped trading, and
    when: this Taipei month's or the last one's, whose last trading day a
    closure can move into this one. None for any other symbol or month."""
    try:
        info = get_symbol(symbol)
    except KeyError:
        return None
    now = pd.Timestamp.now(tz=_TAIPEI)
    index = now.year * 12 + now.month - 1
    for month in (f"{i // 12}{i % 12 + 1:02d}" for i in (index, index - 1)):
        last_trade = info.last_trading_close(month)
        if last_trade is None:
            return None
        if last_trade <= now:
            return month, last_trade
    return None


def _to_date(dt: datetime | str) -> date:
    """The Taipei date of ``dt``; a naive datetime is read as Taipei time."""
    if isinstance(dt, str):
        # A string with a time would have to be read in some time zone; pass
        # a datetime for that, so there is one rule for it.
        try:
            return date.fromisoformat(dt)
        except ValueError:
            raise ValueError(f"expected a 'YYYY-MM-DD' date string, got {dt!r}") from None
    if dt.tzinfo is not None:
        return pd.Timestamp(dt).tz_convert(_TAIPEI).date()
    return dt.date()


def _taipei_midnight(day: date) -> pd.Timestamp:
    return pd.Timestamp(day, tz=_TAIPEI).tz_convert(UTC)


def _date_window(
    first_day: date, last_day: date, timeframe: str, calendar_id: str
) -> tuple[pd.Timestamp, pd.Timestamp, date, date]:
    """Bar starts ``[from, before)`` of the bars dated ``first_day`` to
    ``last_day``, and the first and last kbars dates holding their minutes.

    A daily bar is dated by its trading day and an intraday bar by the Taipei
    date it starts on. So a TAIFEX daily bar starts at the previous trading
    day's night open, and an intraday bar starting late on ``last_day`` runs
    into the next date. kbars() dates a minute by its raw stamp, the minute's
    end, so the minute ending at midnight belongs to the next date. Observed
    on 2026-11-04: TXFR1 kbars for 2026-10-31 to 2026-11-03 ran from stamp
    10-31 00:00 to 11-03 23:59, Saturday's night minutes included, and were
    the very rows a 2026-10-21 to 2026-11-04 query held on those dates.
    """
    if interval_to_timedelta(timeframe) >= timedelta(days=1):

        def first_open(day: date) -> pd.Timestamp:
            """Open of the first trading day on or after ``day``."""
            segment_open = next_segment_open_after(_taipei_midnight(day), calendar_id)
            return period_start(segment_open, "D1", calendar_id)

        bars_from = first_open(first_day)
        bars_before = first_open(last_day + timedelta(days=1))
        # A trading day closes on its own date.
        last_stamp_day = last_day
    else:
        bars_from = _taipei_midnight(first_day)
        bars_before = _taipei_midnight(last_day + timedelta(days=1))
        last_minute = bars_before - pd.Timedelta(minutes=1)
        try:
            bar_start = period_start(last_minute, timeframe, calendar_id)
            last_stamp = period_close(bar_start, timeframe, calendar_id)
        except ValueError:  # no session at the window's last minute
            last_stamp = last_minute
        last_stamp_day = last_stamp.tz_convert(_TAIPEI).date()
    first_stamp_day = (bars_from + pd.Timedelta(minutes=1)).tz_convert(_TAIPEI).date()
    return bars_from, bars_before, first_stamp_day, last_stamp_day


# Shioaji rejects a single kbars() query spanning more than this many days:
# https://sinotrade.github.io/zh/tutor/limit/
_MAX_KBAR_QUERY_DAYS = 30

# A poll spends the intraday kbars() quota, so a dateless poll of daily bars
# looks back at most this far: one query even after _date_window widens it to
# the trading night before (12 days over the 2026 Lunar New Year).
_DATELESS_DAILY_LOOKBACK_DAYS = 14


def _dateless_first_day(limit: int, calendar_id: str) -> str:
    """First date of the window a dateless poll of daily bars asks for.

    A dateless kbars() call answers yesterday and today by stamp date, its
    documented default (https://sinotrade.github.io/zh/tutor/market_data/historical/;
    on 2026-11-05 it started at stamp 11-04 00:00). A TAIFEX daily bar opens
    the evening before its trading day, a Monday's on Friday, so that window
    cuts them; their trading days are asked for by date instead.
    """
    now = pd.Timestamp.now(tz=_TAIPEI)
    # No more sessions than days fit in the cap, so a warmup-sized limit
    # cannot reach past the calendar.
    sessions = min(limit + 1, _DATELESS_DAILY_LOOKBACK_DAYS)
    days = min(session_lookback_days(now, sessions, calendar_id), _DATELESS_DAILY_LOOKBACK_DAYS)
    return (now.date() - timedelta(days=days)).isoformat()


def _dateless_first_intraday_day(limit: int, timeframe: str, calendar_id: str) -> date:
    """First stamp date of the window a dateless intraday poll asks for.

    Yesterday and today by stamp date, the dateless kbars() default (see
    ``_dateless_first_day``), or, when fewer than ``limit`` bars closed since,
    back to the date the trading calendar says holds them, as a warmup after
    a weekend or a holiday needs. At most the days one kbars() query spans,
    since the stream counts a seed as one query against its budget; older
    history is for a ``warmup_fetcher`` to serve.
    """
    now = pd.Timestamp.now(tz=_TAIPEI)
    yesterday = now.date() - timedelta(days=1)
    if interval_to_timedelta(timeframe) >= timedelta(days=1):
        return yesterday  # a period longer than a day is not counted in bars here
    first_queryable = now.date() - timedelta(days=_MAX_KBAR_QUERY_DAYS - 1)
    # One more for a closed bar the poll still holds back (drop_incomplete),
    # and no more than those days can hold: more reach past them anyway, and
    # counting them walks the calendar for years. A segment's last bar may be
    # short, so each segment can add one to what the open hours fill, and
    # the TAIFEX and TWSE calendars open at most two segments a day.
    window = timedelta(days=_MAX_KBAR_QUERY_DAYS)
    periods = min(
        limit + 1,
        ceil(window / interval_to_timedelta(timeframe)) + 2 * window.days + 1,
    )
    first_bar = intraday_lookback_start(now, periods, timeframe, calendar_id)
    # kbars() dates a minute by its end.
    first_stamp_day = (first_bar + pd.Timedelta(minutes=1)).tz_convert(_TAIPEI).date()
    return max(min(yesterday, first_stamp_day), first_queryable)


def _kbar_frame(responses: Iterable[Mapping[str, list]], calendar_id: str) -> pd.DataFrame:
    """kbars() answers as one frame of lower-case columns and minute starts,
    each segment's closing trades in its last minute."""
    frames = [frame for response in responses if not (frame := pd.DataFrame({**response})).empty]
    if not frames:
        return pd.DataFrame(columns=["ts", "open", "high", "low", "close", "volume"])
    df = pd.concat(frames, ignore_index=True)
    # Shioaji names the price columns capitalised.
    df.columns = df.columns.str.lower()
    df["ts"] = shioaji_kbar_starts(df["ts"])
    return fold_closing_minutes(df.sort_values("ts", kind="stable", ignore_index=True), calendar_id)


def _kbar_date_chunks(start: date, end: date, max_days: int) -> list[tuple[date, date]]:
    """Split [start, end] into consecutive windows no wider than max_days."""
    chunks = []
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(chunk_start + timedelta(days=max_days - 1), end)
        chunks.append((chunk_start, chunk_end))
        chunk_start = chunk_end + timedelta(days=1)
    return chunks
