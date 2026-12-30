"""Polling engine for shadow simulation and broker-confirmed live execution.

Processes newly completed bars as data-driven events and routes intents to
LiveExecutor. Infrastructure integrations are constructor-injected; deployment
factories belong outside the engine.
"""

from __future__ import annotations

import itertools
import logging
import os
import signal
import types
from collections import deque
from collections.abc import Callable, Container, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from inspect import getattr_static
from math import isclose, isfinite
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Lock, RLock
from time import perf_counter
from typing import TYPE_CHECKING, Literal

import pandas as pd

from librae.core import EPSILON
from librae.core.executor import (
    REASON_DRAWDOWN_BREACH,
    REASON_OPERATOR_FLATTEN,
    ContractSwitch,
    ExecutionLiquidityUnavailableError,
    ExecutionPriceUnavailableError,
    ExecutionResult,
    ExecutionSideUnavailableError,
    ExecutionUnavailableError,
    PositionEvent,
    RollUnavailableError,
    RuntimeEvent,
    RuntimeEventType,
    apply_execution_fill,
    calc_equity,
    calculate_position_weights,
    check_stop_targets,
    coalesce_runtime_events,
    execute_contract_switches,
    execute_order_intents,
    execute_pending_decision_and_stops,
    execute_portfolio_weights,
    log_opposite_side_refusals,
    merge_pending_decisions,
    name_bar_contracts,
    normalize_order_intents,
    order_side_is_tradable,
    partition_pending_decision,
    queue_market_exit_all,
    refuse_cross_grid_legs,
    refuse_entries_in_margin_call,
    refused_short_symbols,
    skip_switched_prices,
    validate_exposure_transition,
    validate_strategy_decision,
)
from librae.core.financing import (
    FUNDING_RATE_FIELD,
    FUNDING_SETTLED_AT_FIELD,
    FinancingCashFlow,
    attach_borrow_rate,
    attach_funding_rate,
    calculate_borrow_cash_flows,
    calculate_funding_cash_flows,
    funding_mark_price,
)
from librae.core.liquidity import calculate_lagged_adv
from librae.core.margin import (
    REASON_LIQUIDATION,
    MarginSpec,
    calc_available_margin,
    evaluate_margin,
    initial_requirement,
    margin_call_detail,
    queue_margin_reductions,
)
from librae.core.market_data import (
    AVAILABLE_AT_COLUMN,
    CONTRACT_COLUMN,
    OBSERVED_AT_COLUMN,
    OHLCV_COLUMNS,
    ROLL_COLUMNS,
    BatchFeatureFn,
    FeatureBatch,
    MarketDataSubscription,
    MarketDataView,
    bar_grids_align,
    completion_floor,
    evaluate_batch_features,
    normalize_bar_times,
    subscription_from_instrument,
    validate_feature_frame,
    validate_ohlcv_values,
)
from librae.core.readiness import next_expected_close
from librae.core.resting_orders import (
    expire_day_intents,
    replace_resting_intents,
    require_resting_sessions,
    resting_session_of,
)
from librae.core.rolled_series import on_switch_session, validate_rolled_bars
from librae.core.strategy import (
    SIGNAL_INPUTS_COLUMN,
    AccountSnapshot,
    Context,
    Fill,
    OrderIntent,
    PortfolioWeights,
    Position,
    PositionState,
    SignalInputs,
    Strategy,
    StrategyDecision,
    validate_signal_inputs,
)
from librae.core.taifex import final_settlement_follows
from librae.core.trading_calendar import (
    TAIFEX_INDEX_CALENDAR,
    bucket_geometry_is_known,
    close_of_next_period,
    decision_bar_start,
    decision_clock_text,
    decision_time_problem,
    decision_times,
    execution_session_label,
    first_close_after,
    next_segment_open_after,
    period_start,
    session_bounds,
    session_label,
    session_labels,
    validate_calendar_id,
)
from librae.core.utils import on_quantity_grid

from . import (
    auxiliary_cache,
    data_readiness,
    halt_recovery,
    ohlcv_audit,
)
from .alerts import Alerts, SummarySnapshot, format_exact
from .execution_identity import (
    ExecutionIdentity,
    account_lease_key,
    resolve_execution_identity,
    runtime_state_key,
)
from .executor import (
    BrokerUnavailableError,
    ExecutionReport,
    LiveExecutor,
    OrderBelowVenueMinimumError,
    OrderRequest,
)
from .halt_file import read_halt_file, write_halt_file
from .interfaces import (
    BarCallback,
    BarDataFetcher,
    BrokerSessionLostError,
    FinancingCashFlowCallback,
    HeartbeatCallback,
    OhlcvBatchCallback,
    OhlcvCallback,
    PerformanceCallback,
    PositionEventCallback,
    RuntimeEventCallback,
    SignalOutcomeCallback,
    StopCallback,
    WarmupFetcher,
)
from .state import (
    MAX_FUNDING_BARS,
    MAX_PENDING_OHLCV,
    FundingBar,
    HaltResetReadiness,
    LiveRebalance,
    LiveRuntimeState,
    LiveStateStore,
    OwedRollOpen,
    PendingFlatten,
    PendingOhlcvDelivery,
    StateStoreUnavailableError,
    TrackedOrder,
    describe_checkpoint_book,
    normalize_runtime_revision,
)

if TYPE_CHECKING:
    from librae.config.symbols import SymbolInfo
    from librae.core.cost_model import CostModel
    from librae.core.run_config import MarketDataSessionMode, RunConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _LiveSwitch:
    """A rolled symbol whose next bar, starting ``at``, is on ``contract``,
    another contract than its last bar's or than the one its position holds."""

    contract: str
    at: datetime


@dataclass(frozen=True)
class _BrokerPosition:
    side: Literal["long", "short"]
    quantity: float
    average_price: float | None


@dataclass(frozen=True)
class CycleDiagnostics:
    """Measured runtime latency for the latest completed poll cycle."""

    started_at: datetime
    fetch_seconds_by_symbol: tuple[tuple[str, float], ...]
    strategy_seconds: float
    order_seconds: float
    cycle_seconds: float
    deadline_missed: bool


type _OhlcvAuditRow = tuple[datetime, dict[str, object]]


@dataclass(frozen=True)
class _MarketDataFetchResult:
    """One required symbol's explicit outcome for the current poll."""

    outcome: Literal["success", "error", "terminal"]
    frame: pd.DataFrame | None
    elapsed_seconds: float
    audit_rows: tuple[_OhlcvAuditRow, ...] = ()
    corrections: tuple[_OhlcvAuditRow, ...] = ()
    error: Exception | None = None
    # Whether ``frame``, fetched or cached, is past its next observation's due time.
    stale: bool = False


@dataclass(frozen=True, slots=True)
class _DecisionTime:
    """One ``decide_at`` time T and the start of the calendar bar its decision reads."""

    at: datetime
    bar_start: datetime


def _validate_feature_output(
    output: object,
    *,
    symbol: str,
    event_ts: datetime,
) -> pd.DataFrame:
    """Require one causal, current-event feature frame."""
    return validate_feature_frame(output, label=symbol, event_ts=event_ts)


def _funding_history(
    source: object,
    instrument: SymbolInfo,
    route_owner: str | None,
) -> Callable[..., pd.DataFrame] | None:
    """The settlement history a perpetual's bars are funded from, if bound.

    Only the generic adapter route binds one; a bare callable source has no
    settlement history.
    """
    if instrument.instrument_type != "contract_perpetual" or route_owner == "shioaji":
        return None
    if not callable(getattr(source, "fetch_ohlcv", None)):
        return None
    fetch = getattr(source, "fetch_funding_rate_history", None)
    return fetch if callable(fetch) else None


def _bind_market_data_source(
    source: object,
    instrument: SymbolInfo,
    session_mode: MarketDataSessionMode = "extended",
    *,
    route_owner: str | None = None,
    calendar_id: str | None = None,
) -> BarDataFetcher:
    """Bind a callable fetcher or a concrete adapter to one resolved symbol.

    A perpetual's bars carry the per-bar sum of the funding settlements
    fetched with them, for the strategy to read; sim pays the settlements
    themselves (see ``LiveTrader._refresh_funding_settlements``).
    """
    resolved_calendar_id = calendar_id if calendar_id is not None else instrument.calendar_id
    fetch_ohlcv = getattr(source, "fetch_ohlcv", None)
    if not callable(fetch_ohlcv):
        if callable(source):
            return source
        raise TypeError(
            "adapter must be a bar-data callable or expose a callable fetch_ohlcv method"
        )

    if session_mode != "extended":
        raise ValueError(
            f"data adapter route {route_owner or 'caller-owned'!r} cannot honor "
            f"session_mode={session_mode!r}; provide a session-filtered callable "
            "or use session_mode='extended'"
        )
    if route_owner == "shioaji":
        return lambda _symbol, tf, limit, *, drop_incomplete=False: fetch_ohlcv(
            instrument.venue_symbol,
            tf,
            limit=limit,
            calendar_id=resolved_calendar_id,
            continuous_alias=instrument.continuous_alias,
            contract_month=instrument.contract_month,
            drop_incomplete=drop_incomplete,
        )

    def base_fetcher(_symbol, tf, limit, *, drop_incomplete=False):
        return fetch_ohlcv(
            instrument.venue_symbol,
            tf,
            limit=limit,
            continuous_alias=instrument.continuous_alias,
            contract_month=instrument.contract_month,
            drop_incomplete=drop_incomplete,
        )

    is_perpetual = instrument.instrument_type == "contract_perpetual"
    fetch_funding_rate_history = _funding_history(source, instrument, route_owner)
    fetch_borrow_rate_history = getattr(source, "fetch_borrow_rate_history", None)
    reported_rate_failures: set[str] = set()

    def _rates_or_none(fetch, kind, *args, **kwargs):
        """Fetch a financing-rate series without letting it take the bars down.

        The rate enriches a bar; it is not the bar. Letting it raise reaches
        _fetch_with_cache's catch-all, which drops the whole symbol back to its
        previous cache -- so a rate endpoint being unreachable would quietly
        freeze market data instead of merely leaving a position uncharged.
        Warn once per binding: a missing rate repeats every cycle, and the
        operator needs to see it, not scroll past it.
        """
        try:
            return fetch(*args, **kwargs)
        except Exception:
            if kind not in reported_rate_failures:
                reported_rate_failures.add(kind)
                logger.warning(
                    "%s %s rates unavailable for %s; bars continue but positions in it "
                    "will not be charged %s until this is resolved",
                    instrument.symbol,
                    kind,
                    instrument.venue_symbol,
                    kind,
                    exc_info=True,
                )
            return None

    # A perpetual's holding cost is funding; anything else that can be sold
    # short is borrowed and pays interest. Never both, or the position is
    # charged twice (see librae.core.financing).
    if fetch_funding_rate_history is not None:

        def _with_funding(_symbol, tf, limit, *, drop_incomplete=False):
            bars = base_fetcher(_symbol, tf, limit, drop_incomplete=drop_incomplete)
            if bars.empty:
                return bars
            # By time, never by bar count: a warmup spans far more bars than
            # the endpoint accepts as a limit.
            first_bar = pd.Timestamp(bars["ts"].iloc[0])
            funding = _rates_or_none(
                fetch_funding_rate_history,
                "funding",
                instrument.venue_symbol,
                since=int(first_bar.timestamp() * 1000),
                limit=None,
            )
            if funding is None or funding.empty:
                return bars
            # One placement rule for backtest and live; see attach_funding_rate.
            return attach_funding_rate(bars, funding, timeframe=tf)

        return _with_funding

    if not is_perpetual and callable(fetch_borrow_rate_history):

        def _with_borrow(_symbol, tf, limit, *, drop_incomplete=False):
            bars = base_fetcher(_symbol, tf, limit, drop_incomplete=drop_incomplete)
            if bars.empty:
                return bars
            # Deliberately not the bar window funding covers. Only the newest
            # bar ever accrues (the engine charges the current event, see
            # _apply_financing_cash_flows), so the fetch needs to reach back
            # one staleness bound, not across the warmup window -- and this
            # endpoint rejects a bar-sized limit outright.
            borrow = _rates_or_none(fetch_borrow_rate_history, "borrow", instrument.venue_symbol)
            if borrow is None or borrow.empty:
                return bars
            # Unlike a funding settlement, a borrow rate is a step function:
            # the last published rate stays in force until the next one, so
            # every bar after it accrues at that rate. A "nearest" join would
            # charge one bar per publication and leave the rest free.
            # Scaling, join direction and staleness all live in one place so a
            # caller's backtest binding expires a rate at the same moment this
            # does -- see librae.core.financing.attach_borrow_rate.
            return attach_borrow_rate(bars, borrow, timeframe=tf)

        return _with_borrow

    return base_fetcher


_MISSING_MARKET_DATA_CAPABILITY = object()


def _validated_reason(reason: object, label: str) -> str:
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError(f"{label} reason must be a non-empty string")
    return reason.strip()


def _market_data_capability(source: object, name: str) -> str | None:
    """Read one explicitly declared source capability without trusting ``__getattr__``."""
    declaration = getattr_static(source, name, _MISSING_MARKET_DATA_CAPABILITY)
    if declaration is _MISSING_MARKET_DATA_CAPABILITY:
        return None
    value = getattr(source, name)
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a non-empty string when supplied")
    if not value.strip():
        raise ValueError(f"{name} must be a non-empty string when supplied")
    if value != value.strip():
        raise ValueError(f"{name} must not contain leading or trailing whitespace")
    return value


def _market_data_available_at(source: object) -> Callable[..., pd.Timestamp] | None:
    """Read a source's declared ``market_data_available_at``, if it has one.

    Called with a bar's start, timeframe, ``calendar_id`` and
    ``session_mode``, it returns the ``available_at`` the source gives that
    bar. A source without one is taken to give its completion floor.
    """
    declaration = getattr_static(
        source, "market_data_available_at", _MISSING_MARKET_DATA_CAPABILITY
    )
    if declaration is _MISSING_MARKET_DATA_CAPABILITY:
        return None
    available_at = source.market_data_available_at
    if not callable(available_at):
        raise TypeError("market_data_available_at must be callable when supplied")
    return available_at


def _market_data_route_owner(source: object) -> str | None:
    """Read an adapter's explicit native-route capability without duck-mocking it."""
    return _market_data_capability(source, "market_data_route")


def _market_data_calendar_id(source: object) -> str | None:
    """Read a caller-owned source's explicit subscription calendar capability."""
    return _market_data_capability(source, "market_data_calendar_id")


@dataclass(frozen=True, slots=True)
class _MarketDataSubscriptionSnapshot:
    """One-time resolution of source ownership and exact bar identity."""

    route_owners: Mapping[str, str | None]
    subscriptions: Mapping[str, MarketDataSubscription]

    def __post_init__(self) -> None:
        object.__setattr__(self, "route_owners", types.MappingProxyType(dict(self.route_owners)))
        object.__setattr__(self, "subscriptions", types.MappingProxyType(dict(self.subscriptions)))


@dataclass(frozen=True, slots=True)
class _MarketDataSourceCapabilities:
    """Explicit capabilities read once from one concrete source instance."""

    route_owner: str | None
    calendar_id: str | None


def _read_market_data_source_capabilities(
    sources: Mapping[str, object],
) -> dict[str, _MarketDataSourceCapabilities]:
    """Snapshot each concrete source once, even when an instance serves many symbols."""
    by_source_id: dict[int, _MarketDataSourceCapabilities] = {}
    capabilities: dict[str, _MarketDataSourceCapabilities] = {}
    for symbol, source in sources.items():
        source_id = id(source)
        resolved = by_source_id.get(source_id)
        if resolved is None:
            resolved = _MarketDataSourceCapabilities(
                route_owner=_market_data_route_owner(source),
                calendar_id=_market_data_calendar_id(source),
            )
            by_source_id[source_id] = resolved
        capabilities[symbol] = resolved
    return capabilities


def _resolve_effective_calendars_from_capabilities(
    instruments: Mapping[str, SymbolInfo],
    source_capabilities: Mapping[str, _MarketDataSourceCapabilities],
) -> dict[str, str | None]:
    """Resolve source/config calendars from an already-read capability snapshot."""
    calendars: dict[str, str | None] = {}
    for symbol, instrument in instruments.items():
        configured_calendar = instrument.calendar_id
        capability = source_capabilities.get(symbol)
        source_calendar = capability.calendar_id if capability is not None else None
        if (
            configured_calendar is not None
            and source_calendar is not None
            and configured_calendar != source_calendar
        ):
            raise ValueError(
                f"{symbol!r} market-data source calendar_id={source_calendar!r} conflicts "
                f"with configured calendar_id={configured_calendar!r}"
            )
        calendars[symbol] = configured_calendar or source_calendar
    return calendars


def _resolve_market_data_subscriptions(
    timeframe: str,
    session_mode: MarketDataSessionMode,
    instruments: Mapping[str, SymbolInfo],
    calendar_ids: Mapping[str, str | None],
) -> dict[str, MarketDataSubscription]:
    """Build exact subscriptions from the already-resolved source calendars."""
    subscriptions: dict[str, MarketDataSubscription] = {}
    for symbol, instrument in instruments.items():
        calendar_id = calendar_ids.get(symbol)
        if calendar_id is None:
            raise ValueError(
                f"market-data source for {symbol!r} must declare market_data_calendar_id "
                "when the instrument route has no calendar_id"
            )
        subscriptions[symbol] = subscription_from_instrument(
            instrument,
            timeframe=timeframe,
            session_mode=session_mode,
            calendar_id=calendar_id,
        )
    return subscriptions


def _resolve_market_data_subscription_snapshot(
    timeframe: str,
    session_mode: MarketDataSessionMode,
    instruments: Mapping[str, SymbolInfo],
    source_capabilities: Mapping[str, _MarketDataSourceCapabilities],
    *,
    default_route_owners: Mapping[str, str | None] | None = None,
) -> _MarketDataSubscriptionSnapshot:
    """Read source capabilities once and resolve one immutable runtime identity."""
    defaults = default_route_owners or {}
    route_owners = {
        symbol: (
            source_capabilities[symbol].route_owner
            if symbol in source_capabilities
            else defaults.get(symbol)
        )
        for symbol in instruments
    }
    _validate_market_data_poll_routes(instruments, route_owners)
    effective_calendars = _resolve_effective_calendars_from_capabilities(
        instruments,
        source_capabilities,
    )
    subscriptions = _resolve_market_data_subscriptions(
        timeframe,
        session_mode,
        instruments,
        effective_calendars,
    )
    return _MarketDataSubscriptionSnapshot(route_owners, subscriptions)


def _validate_market_data_poll_routes(
    instruments: Mapping[str, SymbolInfo],
    route_owners: Mapping[str, str | None],
) -> None:
    """Fail before polling when a route cannot serve the engine's poll.

    The runtime polls without a date window, which a Shioaji route serves
    from its tick subscription for futures only (``ShioajiAdapter.fetch_ohlcv``),
    so any other contract would fail every poll. The rule names a route here
    rather than living in its adapter because an adapter cannot refuse a run
    it has not been constructed for, and this has to fail at startup rather
    than on the first poll; it keys on a route name the caller declared. A
    declared ``security_type`` names the venue contract; without one, the
    ``contract_*`` instrument types are the futures.
    """
    refused = sorted(
        symbol
        for symbol, instrument in instruments.items()
        if route_owners.get(symbol) == "shioaji"
        and not (
            instrument.security_type == "FUT"
            or (
                instrument.security_type is None
                and instrument.instrument_type.startswith("contract_")
            )
        )
    )
    if refused:
        raise ValueError(
            f"Shioaji market data for {refused} cannot be polled: the runtime fetches "
            "without a date window, which Shioaji serves for futures only"
        )


def _is_recovery_exit(request: OrderRequest) -> bool:
    """Whether ``request`` is an engine-owned drawdown or operator-flatten exit."""
    return request.reason in (
        REASON_DRAWDOWN_BREACH,
        REASON_OPERATOR_FLATTEN,
    ) and request.position_effect in ("reduce", "close")


class ReportNotAppliedError(RuntimeError):
    """A venue answer about a tracked order did not reconcile with it; its cancel went ahead."""

    def __init__(self, message: str, order: TrackedOrder, *, content: str) -> None:
        super().__init__(message)
        self.order = order
        # What makes a later failure the same problem to alert on: the
        # mismatch, without what became of its cancel, which can carry a
        # venue's error text that differs on every attempt.
        self.content = content


def _is_outage(
    error: BaseException,
    kinds: tuple[type[Exception], ...] = (
        BrokerUnavailableError,
        BrokerSessionLostError,
        StateStoreUnavailableError,
    ),
) -> bool:
    """Whether a failed call got no answer from ``kinds``, by default the state store or the venue.

    Each type says the call had no effect and retrying later is safe, on a
    lost broker session by the process that logs in next; it counts here
    whether raised or chained as the cause.
    """
    return _chained(error, kinds) is not None


def _chained(error: BaseException, kinds: tuple[type[Exception], ...]) -> BaseException | None:
    """``error``, or the first error it is chained from as the cause, that is one of ``kinds``."""
    seen: set[int] = set()
    cause: BaseException | None = error
    while cause is not None and id(cause) not in seen:
        if isinstance(cause, kinds):
            return cause
        seen.add(id(cause))
        cause = cause.__cause__
    return None


def _declares_durable_ohlcv(callback: object) -> bool:
    """Whether an OHLCV callback, or the sink it is bound to, declares durable delivery."""
    sink = getattr(callback, "__self__", callback)
    return getattr(sink, "durable_ohlcv_delivery", False) is True


def _report_failure(request: OrderRequest, order_id: str, error: Exception) -> str:
    return (
        f"{request.symbol} order_id={order_id or 'unassigned'} broker report not applied "
        f"({type(error).__name__}: {error})"
    )


def _timeout_message(tracked: TrackedOrder) -> str:
    return (
        f"{tracked.request.symbol} order_id={tracked.order_id} status={tracked.status} "
        f"filled={tracked.filled_quantity:.4f}/{tracked.request.quantity:.4f}"
    )


class LiveTrader:
    """Polling-based runner for sim/live modes.

    Args:
        strategy: Strategy instance (same as backtest).
        feature_fn: Legacy per-symbol callable with entry_signal/exit_signal.
            Exactly one of ``feature_fn`` and ``batch_feature_fn`` is required.
        batch_feature_fn: Explicit cross-asset callback evaluated once per
            committed primary cohort.
        config: RunConfig — the sole configuration source.
        adapter: Callable bar fetcher, concrete adapter with ``fetch_ohlcv``,
            or per-symbol mapping. Required. Extra point-in-time columns reach
            ``feature_fn`` except reserved ``available_at``, which remains on
            the audit/persistence view only.
        order_adapter: Required broker gateway in live mode; unused in sim.
        cost_model: CostModel override. None resolves one model per symbol.
        callbacks: Optional analytics hooks. They have no default persistence
            implementation inside the engine.
        warmup_fetcher: Optional data-layer warmup hook; otherwise the injected
            market-data adapter is used.
        state_store: Optional checkpoint store. Live mode requires a durable
            store so placement attempts and fills survive process restarts.
        _market_data_snapshot: Internal deployment-factory handoff for an
            already-resolved source capability and subscription snapshot.
        runtime_revision: Caller-owned opaque runtime identity. Live mode
            requires it so checkpoints cannot cross code or image revisions;
            a sim whose checkpoint names another revision starts a new run
            that continues the checkpoint's: its cash, positions and pending
            decisions, and its halt.
        halt_file: Live-only path a halt is written to before it acts, in a
            writable directory that outlives the process. Live mode requires
            it, so a restart stays halted until ``reset_halt`` even when the
            state store never recorded the halt.
        execution_identity: Optional factory-observed broker identity. In live
            mode the order adapter is still queried and must report the exact
            same value before checkpoint lookup.
        alerts: Optional ``Alerts`` pushing this run's notifications through
            its notifier; the engine binds the run's identity, clock and halt
            state to it. Without one, events are only logged.
        on_ready: Optional deployment hook called after state restoration,
            durable ownership, and startup broker reconciliation.
        on_run_registered: Optional hook called with the resolved run_id on
            every construction, restored or not, for a caller whose
            state_store enforces a run must be registered first (e.g. a
            foreign key to a run-metadata table). On a fresh run it fires
            before the first durable checkpoint write; on a restored run it
            fires inside state restoration, before the state_recovered
            runtime event, so callers that cache run_id from this call alone
            (e.g. to stamp later DB writes) are in sync before any event can
            reach them — no other callback receives run_id as an argument.
    """

    def __init__(
        self,
        strategy: Strategy,
        feature_fn: Callable[[pd.DataFrame], pd.DataFrame] | None = None,
        *,
        config: RunConfig,
        batch_feature_fn: BatchFeatureFn | None = None,
        adapter: object | Mapping[str, object] | None = None,
        order_adapter: object | Mapping[str, object] | None = None,
        cost_model: CostModel | Mapping[str, CostModel] | None = None,
        alerts: Alerts | None = None,
        on_bar: BarCallback | None = None,
        on_position_event: PositionEventCallback | None = None,
        on_ohlcv: OhlcvCallback | None = None,
        on_ohlcv_batch: OhlcvBatchCallback | None = None,
        on_heartbeat: HeartbeatCallback | None = None,
        on_stop: StopCallback | None = None,
        on_signal_outcome: SignalOutcomeCallback | None = None,
        on_financing_cash_flow: FinancingCashFlowCallback | None = None,
        on_runtime_event: RuntimeEventCallback | None = None,
        on_performance: PerformanceCallback | None = None,
        on_ready: Callable[[str], None] | None = None,
        on_run_registered: Callable[[str], None] | None = None,
        warmup_fetcher: WarmupFetcher | None = None,
        state_store: LiveStateStore | None = None,
        _market_data_snapshot: _MarketDataSubscriptionSnapshot | None = None,
        runtime_revision: str | None = None,
        execution_identity: ExecutionIdentity | None = None,
        clock: Callable[[], datetime] | None = None,
        halt_file: str | os.PathLike[str] | None = None,
    ) -> None:
        from librae.config.symbols import resolve_symbol
        from librae.core.cost_model import CostModel
        from librae.core.utils import generate_run_id, interval_to_timedelta, to_ccxt

        if (feature_fn is None) == (batch_feature_fn is None):
            raise ValueError("exactly one of feature_fn and batch_feature_fn is required")
        if on_ohlcv_batch is not None and on_ohlcv is None:
            raise ValueError("on_ohlcv_batch is the many-bar path of an on_ohlcv sink; pass both")
        if (
            on_ohlcv_batch is not None
            and _declares_durable_ohlcv(on_ohlcv)
            and not _declares_durable_ohlcv(on_ohlcv_batch)
        ):
            # Queued rows are acknowledged through either callable, so a batch
            # path that returns after a failed write would drop them unseen.
            raise ValueError(
                "on_ohlcv declares durable_ohlcv_delivery, so on_ohlcv_batch acknowledges "
                "queued rows too and must come from a sink that declares it as well"
            )
        if feature_fn is not None and not callable(feature_fn):
            raise TypeError("feature_fn must be callable or None")
        if batch_feature_fn is not None and not callable(batch_feature_fn):
            raise TypeError("batch_feature_fn must be callable or None")
        self._strategy = strategy
        self._feature_fn = feature_fn
        self._batch_feature_fn = batch_feature_fn
        self._config = config
        self._symbols = config.symbols
        self._timeframe = to_ccxt(config.timeframe)
        self._interval_delta = interval_to_timedelta(self._timeframe)
        self._poll_seconds = config.runtime.poll_seconds
        # A bar the venue has not closed by one poll waits for the next, so a
        # poll as long as the bar can leave every decision a bar late.
        if self._poll_seconds > 0 and self._poll_seconds >= self._interval_delta.total_seconds():
            logger.warning(
                "poll_seconds=%s is not shorter than timeframe=%s (%s seconds); "
                "runtime polling may observe bars late",
                self._poll_seconds,
                config.timeframe,
                int(self._interval_delta.total_seconds()),
            )
        self._reconciliation_interval_seconds = config.runtime.reconciliation_interval_seconds
        self._market_data_workers = config.runtime.market_data_workers
        self._clock = clock or (lambda: datetime.now(UTC))
        self._live_order_timeout_seconds = config.execution.live_order_timeout_seconds
        self._max_rebalance_delay_bars = config.execution.max_rebalance_delay_bars
        self._runtime_revision = normalize_runtime_revision(
            runtime_revision,
            required=config.mode == "live",
        )

        # --- Build per-symbol cost models and instrument routes ---
        if isinstance(cost_model, Mapping):
            missing = set(self._symbols) - set(cost_model)
            if missing:
                raise ValueError(f"Missing cost models for symbols: {sorted(missing)}")
            resolved_cost_models = dict(cost_model)
        elif cost_model is not None:
            resolved_cost_models = {symbol: cost_model for symbol in self._symbols}
        else:
            resolved_cost_models = {
                symbol: CostModel.from_config(config, symbol=symbol) for symbol in self._symbols
            }
        self._instruments = {
            symbol: resolve_symbol(
                config,
                symbol,
                multiplier=resolved_cost_models[symbol].multiplier,
            )
            for symbol in self._symbols
        }
        # Rolled on their product's schedule (``execute_contract_switches``).
        self._rolled = frozenset(
            symbol for symbol, instrument in self._instruments.items() if instrument.roll
        )
        self._account_id = config.account_id
        self._currency = config.account.currency

        # --- Bind caller-owned market-data adapters ---
        if adapter is None:
            raise ValueError(
                "LiveTrader requires an explicit market-data adapter; use "
                "librae.orchestration.live.build_live_trader() for built-in wiring"
            )
        if isinstance(adapter, Mapping):
            missing = set(self._symbols) - set(adapter)
            if missing:
                raise ValueError(f"Missing market-data adapters for symbols: {sorted(missing)}")
            sources = dict(adapter)
        else:
            sources = {symbol: adapter for symbol in self._symbols}
        snapshot = _market_data_snapshot
        if snapshot is None:
            snapshot = _resolve_market_data_subscription_snapshot(
                self._timeframe,
                config.session_mode,
                self._instruments,
                _read_market_data_source_capabilities(sources),
            )
        expected_symbols = set(self._symbols)
        if (
            set(snapshot.route_owners) != expected_symbols
            or set(snapshot.subscriptions) != expected_symbols
        ):
            raise ValueError("market-data snapshot symbols must exactly match config.symbols")
        self._optional_symbols = frozenset(config.optional_symbols)
        self._market_data_subscriptions = dict(snapshot.subscriptions)
        # Off one bar grid, bar starts no longer order the bars by completion.
        self._events_by_availability = not bar_grids_align(
            [self._market_data_subscriptions[symbol] for symbol in self._symbols]
        )
        # Auxiliary inputs reuse their symbol's resolved instrument, calendar
        # and data route, so they need no separate resolution or source
        # binding — only a different timeframe through the same fetcher.
        self._auxiliary_subscriptions: dict[MarketDataSubscription, str] = {}
        for auxiliary in config.auxiliary_subscriptions:
            subscription = subscription_from_instrument(
                self._instruments[auxiliary.symbol],
                timeframe=auxiliary.timeframe,
                session_mode=config.session_mode,
                calendar_id=snapshot.subscriptions[auxiliary.symbol].calendar_id,
            )
            self._auxiliary_subscriptions[subscription] = auxiliary.symbol
        self._auxiliary_cache: dict[MarketDataSubscription, pd.DataFrame] = {}
        self._primary_subscriptions = tuple(
            self._market_data_subscriptions[symbol] for symbol in self._symbols
        )
        # With decide_at the strategy is called only at those times of each
        # session (docs/decisions/2026-12-10-scheduled-decisions.md), all on
        # one calendar, so the symbols share one bar grid.
        self._decide_at = config.execution.decide_at
        self._decision_calendar: str | None = None
        if self._decide_at is not None:
            calendar_ids = {
                subscription.symbol: subscription.calendar_id
                for subscription in self._primary_subscriptions
            }
            calendars = set(calendar_ids.values())
            if len(calendars) != 1 or None in calendars:
                raise ValueError(
                    "execution.decide_at needs every symbol on one calendar; got "
                    f"{dict(sorted(calendar_ids.items()))}"
                )
            (self._decision_calendar,) = calendars
            # The coming week's times are checked before the run starts; a
            # later one the feed cannot decide at is skipped with an alert
            # when it comes up (_decision_times).
            now = self._utc_now()
            self._decision_times(now, now + timedelta(days=7), refuse_invalid=True)
        self._invalid_decision_times: set[datetime] = set()
        if config.execution.adv_lookback_sessions is not None and self._interval_delta.days < 1:
            for subscription in self._market_data_subscriptions.values():
                validate_calendar_id(subscription.calendar_id)
        # Sim pays each funding settlement once, from the source's settlement
        # history; the per-bar sum on the bars is for the strategy to read.
        # Live pays nothing itself: the venue's own records are authoritative.
        self._funding_histories: dict[str, Callable[..., pd.DataFrame]] = {
            symbol: history
            for symbol in self._symbols
            if config.mode != "live"
            and (
                history := _funding_history(
                    sources[symbol], self._instruments[symbol], snapshot.route_owners[symbol]
                )
            )
            is not None
        }
        self._funding_settlements: dict[str, dict[datetime, float]] = {
            symbol: {} for symbol in self._funding_histories
        }
        self._funding_history_failing: set[str] = set()
        # What a settlement in each bar since the last paid one is charged on.
        self._funding_bars: dict[str, dict[datetime, FundingBar | None]] = {
            symbol: {} for symbol in self._funding_histories
        }
        self._fetchers = {
            symbol: _bind_market_data_source(
                sources[symbol],
                self._instruments[symbol],
                config.session_mode,
                route_owner=snapshot.route_owners[symbol],
                calendar_id=self._market_data_subscriptions[symbol].calendar_id,
            )
            for symbol in self._symbols
        }
        self._declared_available_at = {
            symbol: declared
            for symbol in self._symbols
            if (declared := _market_data_available_at(sources[symbol])) is not None
        }

        if config.mode == "live":
            if isinstance(order_adapter, Mapping):
                order_adapters = dict(order_adapter)
            elif order_adapter is not None:
                order_adapters = {symbol: order_adapter for symbol in self._symbols}
            else:
                raise ValueError(
                    "live mode requires an explicit order_adapter; use "
                    "librae.orchestration.live.build_live_trader() for built-in wiring"
                )
            missing = set(self._symbols) - set(order_adapters)
            if missing:
                raise ValueError(f"Missing order adapters for symbols: {sorted(missing)}")
            if len({id(route) for route in order_adapters.values()}) != 1:
                raise ValueError(
                    "one live run owns one account and requires one shared order "
                    "adapter (why: docs/decisions/2026-09-09-one-run-owns-one-execution-venue.md)"
                )
        else:
            order_adapters = {}

        is_live = config.mode == "live"
        if is_live:
            shared_order_adapter = next(iter(order_adapters.values()))
            observed_execution_identity = resolve_execution_identity(shared_order_adapter)
            if execution_identity is not None and execution_identity != observed_execution_identity:
                raise RuntimeError(
                    "declared and adapter-observed execution identities disagree; "
                    "trading did not start"
                )
            self._execution_identity = observed_execution_identity
            logger.info("Live execution identity: %s", self._execution_identity.summary)
            # Optional: an adapter that cannot read these venue facts starts unchecked.
            verify_venue_setup = getattr(shared_order_adapter, "verify_venue_setup", None)
            if callable(verify_venue_setup):
                verify_venue_setup(self._instruments)
        else:
            if execution_identity is not None:
                raise ValueError("execution_identity is only valid in live mode")
            self._execution_identity = None

        # --- Build run_id ---
        self._run_id = generate_run_id(
            f"{config.strategy_name}_{config.market}",
            config.symbol,
            config.timeframe,
        )

        # --- Build executor ---
        self._executor = LiveExecutor(
            resolved_cost_models,
            simulation=not is_live,
            order_adapter=order_adapters if is_live else None,
            instruments=self._instruments,
        )

        # --- Restore restart-critical state before callbacks capture run_id ---
        self._state_key = runtime_state_key(
            config.mode,
            config.config_hash,
            self._execution_identity,
        )
        self._account_lease_key = (
            account_lease_key(self._execution_identity)
            if self._execution_identity
            else f"sim-account:{self._account_id}"
        )
        self._state_store = state_store
        if is_live and self._state_store is None:
            raise ValueError("live mode requires an explicit durable state_store")
        if is_live and getattr(self._state_store, "restart_durable", False) is not True:
            # Fail closed on silence, and on anything that is not literally
            # True: the persistence methods alone are satisfied by a
            # dictionary, so an undeclared store would reach order-capable
            # startup with no recovery state and only reveal it after a crash.
            # A truthy string or 1 is not the bool claim the Protocol types.
            raise ValueError(
                f"live mode requires a restart-durable state_store; "
                f"{type(self._state_store).__name__} does not declare "
                "restart_durable=True. Use the reference database store, or a "
                "custom store that genuinely survives the process."
            )
        self._halt_file = Path(halt_file) if halt_file is not None else None
        if is_live and self._halt_file is None:
            raise ValueError(
                "live mode requires halt_file, where a halt is written before it acts so a "
                "restart stays halted when the state store never recorded it "
                "(build_live_trader reads it from LIBRAE_HALT_FILE)"
            )
        if self._halt_file is not None:
            if not is_live:
                raise ValueError("halt_file is only valid in live mode")
            # Checked here, not at the first halt, which would find out too late.
            if not os.access(self._halt_file.parent, os.W_OK | os.X_OK):
                raise ValueError(
                    f"halt_file directory {self._halt_file.parent} must exist and be writable"
                )

        self._ohlcv_cache: dict[str, pd.DataFrame] = {}
        # When this process first received each cached row version, keyed by
        # (ts, available_at) in nanoseconds. Kept beside the cache rather than
        # as a column so strategies never see it; it feeds only the audit row.
        self._bar_observed_at: dict[str, dict[tuple[int, int], datetime]] = {}
        self._consecutive_errors: int = 0
        # Of those, the ones not an outage met on a running account.
        self._unclassified_cycle_errors = 0
        # The order whose status reads have failed, unbroken by an answer, and
        # since when. Not checkpointed, as reconciliation's skips are not: a
        # restart reads the head of the order queue and the venue's open
        # orders, and halts if either read fails.
        self._status_unread_since: tuple[str, datetime] | None = None
        self._market_data_fetch_failures: dict[str, int] = {}
        # Recent fetch health is intentionally process-local. Persisting a
        # short operational window across downtime would mix unlike polling
        # cadences and can raise a stale alert after an otherwise clean
        # restart; it is diagnostic state, not execution state.
        self._market_data_fetch_history: dict[str, deque[bool]] = {}
        self._market_data_fetch_degraded: set[str] = set()
        self._last_cycle_ts: datetime | None = None
        self._last_execution_bar_ts: dict[str, datetime] = {}
        # The bar starts of the cycle in progress, before they are committed.
        self._cycle_bar_starts: dict[str, datetime] = {}
        self._execution_bar_filled_quantities: dict[str, float] = {}
        self._last_feature_as_of: datetime | None = None
        self._last_bar_ts: dict[str, datetime] = {}
        # Each symbol's newest bar whose decision window was offered to the
        # audit sink. Behind ``_last_bar_ts`` after a cycle that failed once
        # its bar was decided; the next one's window then reaches back.
        self._window_offered_to: dict[str, datetime] = {}
        self._last_financing_ts: dict[str, datetime] = {}
        self._last_funding_settled_at: dict[str, datetime] = {}
        self._stale_alerted: dict[MarketDataSubscription, bool] = {}
        # The first lost broker session of a required symbol and when it was
        # reported; never cleared, since the run ends on it
        # (_exit_on_session_lost).
        self._session_lost: tuple[BrokerSessionLostError, datetime] | None = None
        self._session_lost_deferral_alerted = False
        self._session_lost_exit_note = ""
        self._data_gap_alerted = False
        self._auxiliary_never_delivered: set[MarketDataSubscription] = set()
        self._unanchored_reported: set[MarketDataSubscription] = set()
        # Contract Bars Overdue alerted, per symbol at its newest bar then.
        self._contract_overdue_alerted: dict[str, datetime] = {}
        self._contract_end_unjudged: set[str] = set()
        # Roll Skipped While Halted alerted, per symbol and contract held.
        self._rolls_skipped_alerted: set[tuple[str, str]] = set()
        # The rolled series a roll's filled close left flat, each with the open
        # it is owed until a fill of the series puts a position on again: a
        # halt before that leaves it to the next roll check (_queue_due_rolls).
        # Checkpointed with the fill.
        self._owed_roll_opens: dict[str, OwedRollOpen] = {}
        # The contracts whose closes a Contract Bars Ended halt kept (_enter_halt).
        self._halt_kept_closes: frozenset[str] = frozenset()
        self._last_prices: dict[str, float] = {}
        self._positions: dict[str, PositionState] = {}
        self._cash = config.account.initial_cash
        self._halted: bool = False
        self._alerts = alerts or Alerts()
        self._alerts.bind(
            strategy=config.strategy_name,
            account=config.account_id,
            live=config.mode == "live",
            currency=config.account.currency,
            clock=self._utc_now,
            # A feed problem says nothing a person can act on while the
            # account is stopped anyway.
            inhibited=lambda: self._halted or self._session_lost is not None,
        )
        # Simulation only: the account is in margin call and opens or adds
        # nothing until it is resolved. Unlike a halt it ends by itself, so it
        # writes no halt file and needs no reset.
        self._margin_call_active: bool = False
        # Operator pause: orders that open or add are dropped, exits still go out.
        self._entries_paused: bool = False
        # A halt the store has not recorded: a restart would resume unhalted
        # unless the halt file holds it.
        self._halt_unpersisted = False
        # Whether a halt still owes the live cancellation it skipped, that failed,
        # or that the venue has not yet confirmed for every tracked order.
        self._halt_cancels_pending = False
        # A flatten whose exits wait on that cancellation; checkpointed.
        self._pending_flatten: PendingFlatten | None = None
        # Each poll cycle and each synchronous operator halt is one pass over
        # the tracked orders, and a cancel goes out at most once per order in
        # a pass: a status read just after it may not show it yet.
        self._order_pass = 0
        # The pass that last sent a cancel the venue answered, by client order
        # id, with the ValueError text if that answer was one: the call may
        # have been refused before it reached the venue. Beyond that pass, a
        # cancel is held back only while the venue reports it pending; a
        # pending state the venue set itself was never ours. Not checkpointed,
        # so after a restart a pending cancel goes out once more.
        self._cancels_sent: dict[str, tuple[int, str]] = {}
        # The pass that first left each tracked order's engine cancel
        # unconfirmed. Not checkpointed: after a restart the count starts over.
        self._cancel_unconfirmed_since: dict[str, int] = {}
        # The order pass of each tracked order's latest unappliable answer,
        # alerted or not.
        self._report_failed_pass: dict[str, int] = {}
        # Consecutive cycles a pending flatten found orders still tracked
        # after its cancels. Venues that confirm a cancel a cycle later make
        # the first one normal.
        self._flatten_waits = 0
        # What a failed checkpoint left unwritten, keyed by client order id, and
        # the fills it left unpublished; the next checkpoint that lands carries both.
        self._unpersisted_orders: dict[str, TrackedOrder] = {}
        self._unpublished_results: list[ExecutionResult] = []
        self._order_ledger_degraded = False
        # Whether the last checkpoint write failed, and the halts, resets and
        # group failures recorded since, held until a checkpoint lands: their
        # sink usually writes to the same database.
        self._checkpoint_failing = False
        # Sim: the last checkpoint, written or not, which a cycle that raises
        # returns to (_poll_cycle).
        self._last_checkpoint: LiveRuntimeState | None = None
        self._held_runtime_events: list[RuntimeEvent] = []
        # Inside ``_acting_through_store_outage``, the store outages its writes
        # met; None outside it.
        self._unrecorded: list[Exception] | None = None
        # A store outage this poll cycle met and held until its risk checks ran.
        self._held_store_outage: Exception | None = None
        self._pending_decision: StrategyDecision = []
        # Bar timestamp each pending intent first rested on, keyed by symbol.
        # A resting "day" limit expires against the session it first rested in.
        self._pending_resting_since: dict[str, datetime] = {}
        # Simulation only: when each pending intent was decided, and when a
        # drawdown breach decided on a bar queued each held symbol's exit.
        # Either fills on its symbol's first bar that starts at or after
        # then, as in a backtest; live sends its orders at once. Each pending
        # intent's event too, which a later decision on that event replaces.
        self._pending_decided_at: dict[str, datetime] = {}
        self._pending_decided_on: dict[str, datetime] = {}
        self._market_exit_decided_at: dict[str, datetime] = {}
        # With decide_at: the decision time each pending intent was decided at,
        # whose session's close cancels it if it has not reached the executor
        # (_cancel_decisions_past_session), and the last time fired or passed
        # over. A new run starts the latter at its first event, so no earlier
        # time fires.
        self._pending_trigger_at: dict[str, datetime] = {}
        self._last_trigger_at: datetime | None = None
        self._active_orders: list[TrackedOrder] = []
        self._live_rebalance: LiveRebalance | None = None
        self._equity_peak = self._cash
        self._prev_equity = self._cash
        self._prev_equity_ts: datetime | None = None
        self._prev_equity_base: float | None = None
        self._prev_equity_traded_notional = 0.0
        self._status_window_equity = self._cash
        self._trade_count: int = 0
        self._event_sequence: int = 0
        self._performance_dirty: bool = False
        self._pending_traded_notional = 0.0
        self._portfolio_diagnostics = (0.0, 0.0, 0.0, 0.0)
        self._period_index: int = 0
        self._status_period_count: int = 0
        self._adv_session_labels: dict[str, str] = {}
        self._adv_filled_quantities: dict[str, float] = {}
        self._last_reconciliation_at: datetime | None = None
        self._resume_unverified = False
        self._reconciliation_unavailable_rounds = 0
        self._reconciliation_history: deque[bool] = deque(maxlen=self.FETCH_HEALTH_WINDOW)
        self._reconciliation_degraded = False
        self._skipped_close_alerts: dict[tuple[str, str], float] = {}
        # Not checkpointed: a restart re-alerts once.
        self._unfunded_entry_alerts: set[tuple[str, str]] = set()
        # Symbols whose refused opposite-side entry was logged. Not checkpointed:
        # a restart logs it once more.
        self._opposite_side_logged: set[str] = set()
        # Queued groups that have sent no leg, which the funding and pause
        # checks still judge. Checkpointed: a restart must neither send an
        # unjudged group nor re-judge a started one.
        self._unstarted_groups: set[str] = set()
        # Queued groups that have sent an entry, whose other entries hedge it,
        # so they are sent however late. Checkpointed.
        self._entered_groups: set[str] = set()
        # When this process planned the queue, and when a checkpoint write last
        # failed since, until ``_drop_outage_held_entries`` has judged it. Not
        # checkpointed: a restart drops every unsent entry.
        self._queued_at: datetime | None = None
        self._store_failed_at: datetime | None = None
        # Set only while a flatten submits its exits, before it halts the account.
        self._flatten_at: datetime | None = None
        # The last order an entry fill was booked for, until the risk limits are checked.
        self._entry_fill_unchecked: TrackedOrder | None = None
        # The bar the last target rebalance stopped on, which no decision
        # replans: the same bar and book would size the same leg and send it
        # again. Checkpointed, so a restart that retries the bar holds it too.
        self._rebalance_stopped_at: datetime | None = None
        # Symbols whose target-rebalance leg last ended unfilled, with no fill
        # of the symbol since; another such end halts. Checkpointed.
        self._failed_rebalance_symbols: set[str] = set()
        # The bar ``_continue_live_rebalance`` is sending legs on, if any.
        self._rebalance_bar: datetime | None = None
        # Whether the order poll placed a rebalance leg, as one a failed write
        # left queued, since the last bar processed: that leg goes out on the
        # next bar processed. Then whether the rebalance stopped since, so
        # that bar is the one no decision replans. Not checkpointed: the bar
        # is recorded within the same poll unless the poll gets none, and a
        # restart before then lets that bar decide once.
        self._leg_ahead_of_bar = False
        self._stop_holds_next_bar = False
        self._cycle_fetch_seconds: dict[str, float] = {}
        self._cycle_strategy_seconds = 0.0
        self._cycle_order_seconds = 0.0
        self._last_cycle_diagnostics: CycleDiagnostics | None = None
        self._warmup_requested_periods: dict[str, int] = {}
        self._warmup_fetch_attempts: dict[str, int] = {}
        # Polls left until the next largest-request re-probe, and the interval.
        self._warmup_exhausted: dict[str, tuple[int, int]] = {}
        # Sim symbols whose newest bars a poll could not bridge to the cache;
        # re-probed on the intervals above.
        self._replay_holes: set[str] = set()
        self._replay_backlog_exhausted: dict[str, tuple[int, int]] = {}
        self._reported_warmup_reasons: dict[str, str] = {}
        self._lease_acquired = False
        self._account_lease_acquired = False
        self._restored_state = False
        self._on_runtime_event = on_runtime_event
        # Before the restore, which refills them from the checkpoint.
        self._pending_ohlcv: list[PendingOhlcvDelivery] = []
        self._pending_position_events: list[tuple[PositionEvent, int]] = []
        continued_from: str | None = None
        if self._state_store is not None:
            restored = self._state_store.load(self._state_key)
            if (
                restored is not None
                and self._executor.simulation
                and restored.runtime_revision != self._runtime_revision
            ):
                # One run is one strategy version: a sim on another revision
                # starts a new run, which goes on with the old one's account.
                # The old run keeps the rows this checkpoint holds (_link_to).
                # Live refuses instead (_validate_checkpoint).
                logger.warning(
                    "Sim checkpoint %s was written by runtime revision %r, not %r; "
                    "run %s continues run %s",
                    self._state_key,
                    restored.runtime_revision,
                    self._runtime_revision,
                    self._run_id,
                    restored.run_id,
                )
                continued_from = restored.run_id
                restored = replace(
                    restored, run_id=self._run_id, runtime_revision=self._runtime_revision
                )
            if restored is not None:
                self._restore_state(restored, on_run_registered, continued_from)

        # Features read the last warmup_periods bars; the cache keeps, and
        # readiness waits for, the longer history the ADV limit may need.
        self._feature_history_limit = config.execution.warmup_periods
        self._warmup_periods = config.execution.history_periods

        self._on_bar = on_bar
        self._on_position_event = on_position_event
        # Opt-in like OHLCV delivery below: only a sink that declares it is
        # idempotent may be offered the same event again.
        position_sink = getattr(on_position_event, "__self__", on_position_event)
        self._durable_position_event_delivery = (
            getattr(position_sink, "durable_position_event_delivery", False) is True
        )
        self._position_event_delivery_degraded = False
        # Poll cycles in which the head of the queue was refused in a row.
        self._head_position_event_failures = 0
        # Poll cycles in a row whose flush drained the queue with nothing refused.
        self._clean_position_event_cycles = 0
        self._dropped_position_event_sequences: list[int] = []
        self._on_ohlcv = on_ohlcv
        self._on_ohlcv_batch = on_ohlcv_batch
        # A sink opts into at-least-once delivery by declaring it. Anything
        # else keeps the documented best-effort contract, because the engine
        # cannot acknowledge on a caller's behalf.
        self._durable_ohlcv_delivery = _declares_durable_ohlcv(on_ohlcv)
        self._ohlcv_audit_degraded = False
        self._on_heartbeat = on_heartbeat
        self._on_stop = on_stop
        self._on_signal_outcome = on_signal_outcome
        self._on_financing_cash_flow = on_financing_cash_flow
        self._on_performance = on_performance
        self._on_ready = on_ready
        self._warmup_fetcher = warmup_fetcher

        self._max_bar_volume_participation_rate = config.execution.max_bar_volume_participation_rate
        self._adv_lookback_sessions = config.execution.adv_lookback_sessions
        self._max_adv_participation_rate = config.execution.max_adv_participation_rate
        self._risk_policy = config.risk
        self._running: bool = False

        # Wakes the sleep between cycles. SimpleQueue.put is reentrant, so a
        # signal handler may call it even while it interrupts a get or put on
        # this thread; Event.set takes a lock the interrupted code may hold.
        self._wake: SimpleQueue[None] = SimpleQueue()
        self._sleep = self._wait_for_next_cycle  # instance attribute so tests can skip real delays
        # Held for each cycle: an operator call from another thread waits for
        # the cycle in progress and applies between cycles.
        self._cycle_lock = RLock()
        # Set once run() has shut down; operator calls then raise instead of
        # mutating a run that no longer owns the account.
        self._closed = False
        # Requests another thread or a signal records; the loop acts on them.
        # Halt and halt reset requests stay lock-free so a signal handler,
        # which interrupts the loop thread mid-cycle, can never block on a
        # lock that thread holds.
        self._halt_requests: SimpleQueue[str] = SimpleQueue()
        # Halt file writes a request could not make; logged by the loop, since
        # logging from a signal handler can re-enter the stream it interrupted.
        self._halt_request_write_failures: SimpleQueue[OSError] = SimpleQueue()
        self._halt_reset_requests: SimpleQueue[None] = SimpleQueue()
        self._flatten_request_lock = Lock()
        self._flatten_request: tuple[int, str] | None = None
        self._flatten_request_sequence = 0
        if not self._restored_state:
            # A restored run already notified on_run_registered inside
            # _restore_state, before it fires the state_recovered event —
            # callers like _TimescaleCallbacks cache run_id from this call
            # alone and have no other way to learn it, since on_bar is the
            # only other callback that receives run_id as an argument rather
            # than reading cached state.
            if on_run_registered is not None:
                on_run_registered(self._run_id)
            self._persist_state()
        elif continued_from is not None:
            self._open_continued_run(continued_from)

    # --- Durable runtime state ---

    def _record_resting_since(
        self,
        decision: StrategyDecision,
        ts: datetime,
        *,
        primary_symbol: str,
    ) -> None:
        """Stamp the event an intent first rested on, once."""
        if isinstance(decision, PortfolioWeights):
            return
        for intent in decision:
            self._pending_resting_since.setdefault(intent.symbol or primary_symbol, ts)

    def _replace_resting_intents(
        self,
        new_decision: StrategyDecision,
        ts: datetime,
        *,
        primary_symbol: str,
    ) -> None:
        if isinstance(self._pending_decision, PortfolioWeights):
            return
        kept, replaced = replace_resting_intents(
            self._pending_decision,
            new_decision,
            resting_since=self._pending_resting_since.get,
            primary_symbol=primary_symbol,
        )
        self._forget_resting(replaced, ts, reason="resting_order_replaced")
        if replaced:
            self._pending_decision = kept

    def _validate_resting_sessions(
        self,
        decision: StrategyDecision,
        *,
        primary_symbol: str,
    ) -> None:
        require_resting_sessions(
            decision,
            primary_symbol=primary_symbol,
            calendar_id_of=lambda symbol: self._instruments[symbol].calendar_id,
            timeframe=self._config.timeframe,
        )

    def _prune_pending_submissions(self, *, primary_symbol: str) -> None:
        """Forget submissions whose intent is no longer pending, and exits no longer owed."""
        self._market_exit_decided_at = {
            symbol: decided_at
            for symbol, decided_at in self._market_exit_decided_at.items()
            if symbol in self._positions
            and self._positions[symbol].pending_market_exit_reason is not None
        }
        if isinstance(self._pending_decision, PortfolioWeights):
            self._pending_resting_since = {}
            return
        still_pending = {intent.symbol or primary_symbol for intent in self._pending_decision}
        self._pending_resting_since = {
            symbol: submitted_at
            for symbol, submitted_at in self._pending_resting_since.items()
            if symbol in still_pending
        }
        self._pending_decided_at = {
            symbol: decided_at
            for symbol, decided_at in self._pending_decided_at.items()
            if symbol in still_pending
        }
        self._pending_decided_on = {
            symbol: event
            for symbol, event in self._pending_decided_on.items()
            if symbol in still_pending
        }
        self._pending_trigger_at = {
            symbol: at for symbol, at in self._pending_trigger_at.items() if symbol in still_pending
        }

    def _record_decision(
        self,
        decision: StrategyDecision,
        event: datetime,
        decided_at: datetime | None,
        *,
        primary_symbol: str,
    ) -> None:
        """Note the event and instant a decision merged into the pending one was made.

        A whole-book target replaces whatever was pending and is recorded under
        every symbol, since it executes as one on a single event.
        """
        if not decision:
            return
        symbols = (
            self._symbols
            if isinstance(decision, PortfolioWeights)
            else [intent.symbol or primary_symbol for intent in decision]
        )
        if isinstance(decision, PortfolioWeights):
            self._pending_decided_at, self._pending_decided_on = {}, {}
        for symbol in symbols:
            self._pending_decided_on[symbol] = event
            if decided_at is not None:
                self._pending_decided_at[symbol] = decided_at

    def _drop_earlier_decision_on(self, event: datetime, *, primary_symbol: str) -> None:
        """Drop what an earlier decision on ``event`` left pending.

        Sim decides an event's bars again when a symbol's bar of the same
        start arrives after they were decided, past the cohort hold or after
        a segment-end settle. A backtest decides those bars once, together,
        so the decision made with all of them replaces the earlier one.
        """
        decided = {symbol for symbol, on in self._pending_decided_on.items() if on == event}
        if not decided:
            return
        if isinstance(self._pending_decision, PortfolioWeights):
            dropped = sorted(decided)
            self._pending_decision = []
        else:
            dropped = [
                symbol
                for intent in self._pending_decision
                if (symbol := intent.symbol or primary_symbol) in decided
            ]
            self._pending_decision = [
                intent
                for intent in self._pending_decision
                if (intent.symbol or primary_symbol) not in decided
            ]
        logger.info("Deciding %s again replaces its earlier pending decision: %s", event, dropped)
        self._forget_resting(
            [symbol for symbol in dropped if symbol in self._pending_resting_since],
            event,
            reason="resting_order_replaced",
        )
        for symbol in decided:
            self._pending_decided_at.pop(symbol, None)
            self._pending_decided_on.pop(symbol, None)

    def _partition_pending(
        self,
        ts: datetime,
        bars: dict[str, dict[str, float]],
        *,
        primary_symbol: str,
    ) -> tuple[StrategyDecision, StrategyDecision]:
        """``partition_pending_decision`` on bars starting at ``ts``, holding
        what was decided after they opened.

        A decision fills on the first bar that starts once it was made, as in
        a backtest: a bar already open then would fill it on prices from
        before it. Legs of one group were decided together and wait together.
        """
        pending = self._pending_decision
        if isinstance(pending, PortfolioWeights):
            decided_at = max(self._pending_decided_at.values(), default=None)
            if decided_at is not None and ts < decided_at:
                return [], pending
            return partition_pending_decision(
                pending, bars, self._positions, primary_symbol=primary_symbol
            )

        def too_new(intent: OrderIntent) -> bool:
            decided_at = self._pending_decided_at.get(intent.symbol or primary_symbol)
            return decided_at is not None and ts < decided_at

        held_groups = {intent.group_id for intent in pending if too_new(intent)} - {None}
        ready, _ = partition_pending_decision(
            [
                intent
                for intent in pending
                if not too_new(intent) and intent.group_id not in held_groups
            ],
            bars,
            self._positions,
            primary_symbol=primary_symbol,
        )
        ready_ids = {id(intent) for intent in ready}
        return ready, [intent for intent in pending if id(intent) not in ready_ids]

    def _session_of(self, symbol: str, ts: datetime) -> object:
        return resting_session_of(
            symbol,
            ts,
            calendar_id=self._instruments[symbol].calendar_id,
            timeframe=self._config.timeframe,
        )

    def _expire_resting_day_intents(
        self,
        ts: datetime,
        priced_symbols: Container[str],
        *,
        primary_symbol: str,
    ) -> None:
        if isinstance(self._pending_decision, PortfolioWeights) or not self._pending_decision:
            return
        kept, expired = expire_day_intents(
            self._pending_decision,
            ts,
            priced_symbols,
            resting_since=self._pending_resting_since.get,
            primary_symbol=primary_symbol,
            session_of=self._session_of,
        )
        self._forget_resting(expired, ts, reason="day_order_expired")
        if expired:
            self._pending_decision = kept

    def _forget_resting(self, symbols: Sequence[str], ts: datetime, *, reason: str) -> None:
        """Drop the resting record of intents that left the book, and audit each."""
        for symbol in symbols:
            self._pending_resting_since.pop(symbol, None)
            if self._on_runtime_event:
                self._on_runtime_event(
                    RuntimeEvent(
                        ts=ts,
                        event_type="decision_skipped",
                        symbol=symbol,
                        detail={"reason": reason},
                    )
                )

    def _without_halted_account(self, decision: StrategyDecision) -> StrategyDecision:
        """``decision`` as a halted account may still act on it: only kept closes."""
        if not self._halted:
            return decision
        if isinstance(decision, PortfolioWeights) or not self._halt_kept_closes:
            return []
        return [
            intent
            for intent in decision
            if intent.action == "close"
            and (intent.symbol or self._symbols[0]) in self._halt_kept_closes
        ]

    def _snapshot_state(self) -> LiveRuntimeState:
        # A fill waits here for the checkpoint that holds it before its events
        # go out, so that checkpoint carries them too, numbered as
        # ``_publish_action_results`` will. A simulation sends them first.
        unpublished = [event for result in self._unpublished_results for event in result.events]
        undelivered: list[tuple[PositionEvent, int]] = []
        if not self._executor.simulation:
            undelivered += self._pending_position_events
            if self._durable_position_event_delivery:
                undelivered += zip(unpublished, itertools.count(self._event_sequence + 1))
        return LiveRuntimeState(
            state_key=self._state_key,
            run_id=self._run_id,
            config_hash=self._config.config_hash,
            mode=self._config.mode,
            account_id=self._account_id,
            execution_identity=self._execution_identity,
            runtime_revision=self._runtime_revision,
            cash=self._cash,
            positions=deepcopy(self._positions),
            last_prices=dict(self._last_prices),
            last_cycle_ts=self._last_cycle_ts,
            last_execution_bar_ts=dict(self._last_execution_bar_ts),
            execution_bar_filled_quantities=dict(self._execution_bar_filled_quantities),
            last_feature_as_of=self._last_feature_as_of,
            last_bar_ts=dict(self._last_bar_ts),
            last_financing_ts=dict(self._last_financing_ts),
            last_funding_settled_at=dict(self._last_funding_settled_at),
            funding_bars={symbol: dict(bars) for symbol, bars in self._funding_bars.items()},
            pending_decision=deepcopy(self._pending_decision),
            pending_resting_since=dict(self._pending_resting_since),
            pending_decided_at=dict(self._pending_decided_at),
            pending_decided_on=dict(self._pending_decided_on),
            market_exit_decided_at=dict(self._market_exit_decided_at),
            pending_trigger_at=dict(self._pending_trigger_at),
            last_trigger_at=self._last_trigger_at,
            pending_ohlcv=list(self._pending_ohlcv),
            active_orders=deepcopy(self._active_orders),
            live_rebalance=deepcopy(self._live_rebalance),
            equity_peak=self._equity_peak,
            prev_equity=self._prev_equity,
            prev_equity_ts=self._prev_equity_ts,
            prev_equity_base=self._prev_equity_base,
            prev_equity_traded_notional=self._prev_equity_traded_notional,
            pending_traded_notional=self._pending_traded_notional,
            status_window_equity=self._status_window_equity,
            trade_count=self._trade_count,
            event_sequence=self._event_sequence + len(unpublished),
            pending_position_events=undelivered,
            period_index=self._period_index,
            status_period_count=self._status_period_count,
            halted=self._halted,
            margin_call_active=self._margin_call_active,
            pending_flatten=self._pending_flatten,
            rebalance_stopped_at=self._rebalance_stopped_at,
            failed_rebalance_symbols=sorted(self._failed_rebalance_symbols),
            entries_paused=self._entries_paused,
            unstarted_groups=sorted(self._unstarted_groups),
            entered_groups=sorted(self._entered_groups),
            adv_session_labels=dict(self._adv_session_labels),
            adv_filled_quantities=dict(self._adv_filled_quantities),
            owed_roll_opens=dict(self._owed_roll_opens),
        )

    def _validate_checkpoint(self, state: LiveRuntimeState) -> None:
        """Refuse a checkpoint this run cannot go on from, and put its quantities on its grid."""
        if state.state_key != self._state_key:
            raise ValueError("runtime state key does not match this configuration")
        if state.config_hash != self._config.config_hash or state.mode != self._config.mode:
            raise ValueError("runtime state configuration does not match this run")
        if not self._executor.simulation and state.runtime_revision != self._runtime_revision:
            raise RuntimeError(
                "live checkpoint runtime revision mismatch: "
                f"checkpoint={state.runtime_revision!r}, requested={self._runtime_revision!r}; "
                "select the matching runtime revision or perform an explicit "
                "checkpoint migration or flat-account reset"
            )
        if state.account_id != self._account_id:
            raise ValueError("runtime state account does not match this run")
        if state.execution_identity != self._execution_identity:
            raise RuntimeError("runtime state execution identity does not match this broker route")
        # A checkpoint bypasses decision preflight, and one written by an
        # engine that let simulation short crypto spot may still queue one.
        # A held short is left alone: closing it is a buy.
        restored_decisions = [("pending decision", state.pending_decision)]
        if state.live_rebalance is not None:
            restored_decisions.append(("live rebalance", state.live_rebalance.targets))
        for label, decision in restored_decisions:
            refused = refused_short_symbols(
                decision, primary_symbol=self._symbols[0], can_short=self._can_short
            )
            if refused:
                raise ValueError(
                    f"runtime checkpoint {label} shorts {refused}, which cannot open or add "
                    "to a short (spot without short-sale margin terms, such as crypto spot, "
                    "which sells owned inventory); perform an explicit checkpoint migration "
                    "that removes it before resuming"
                )
        # A checkpoint holds no instrument spec: each position takes its step
        # from this run's instrument, and one with none to take it from is
        # refused, as is one whose quantities are off that step's grid.
        for symbol, position in state.positions.items():
            instrument = self._instruments.get(symbol)
            if instrument is None:
                raise ValueError(
                    f"runtime checkpoint holds a position in {symbol!r}, which is not an "
                    "instrument of this run"
                )
            position.quantity_step = instrument.quantity_step
            queued = position.pending_market_exit_quantity
            if position.quantity <= EPSILON or (queued is not None and queued <= EPSILON):
                raise ValueError(
                    f"runtime checkpoint holds {symbol!r} at a quantity below its step of "
                    f"{instrument.quantity_step!r}"
                )
        # A roll's open is owed only to a series this run rolls and holds flat.
        misowed = sorted(
            symbol
            for symbol in state.owed_roll_opens
            if symbol not in self._rolled or symbol in state.positions
        )
        if misowed:
            raise ValueError(
                f"runtime checkpoint owes a roll's open to {misowed}, which this run does not "
                "roll or the checkpoint holds"
            )
        owed_roll_opens: dict[str, OwedRollOpen] = {}
        for symbol, owed in state.owed_roll_opens.items():
            step = self._instruments[symbol].quantity_step
            quantity = on_quantity_grid(owed.quantity, step)
            if quantity <= EPSILON:
                raise ValueError(
                    f"runtime checkpoint owes {symbol!r} a roll's open below its step of {step!r}"
                )
            owed_roll_opens[symbol] = replace(owed, quantity=quantity)
        state.owed_roll_opens = owed_roll_opens

    def _restore_state(
        self,
        state: LiveRuntimeState,
        on_run_registered: Callable[[str], None] | None,
        continued_from: str | None = None,
    ) -> None:
        """Go on from ``state``: as its run, or as a new one continuing ``continued_from``."""
        # Before validation, which moves quantities onto this run's grid. It names
        # the run that wrote the checkpoint: the new one is not stored yet.
        book = describe_checkpoint_book(
            state.to_dict() | {"run_id": continued_from or state.run_id}
        )
        try:
            self._validate_checkpoint(state)
        except ValueError as exc:
            raise ValueError(f"{str(exc).rstrip('.')}. {book}") from exc
        self._run_id = state.run_id
        self._load_state(state)
        self._pending_position_events = list(state.pending_position_events)
        for symbol, bars in self._funding_bars.items():
            if symbol in state.last_execution_bar_ts and not bars:
                # Only a checkpoint from before they were kept has none.
                logger.warning(
                    "%s has no record of what its bars before the restart held; a funding "
                    "settlement unpaid from them is charged on the first bar after it",
                    symbol,
                )
        self._restored_state = True
        logger.info(
            "Restored runtime state: key=%s run_id=%s cycle=%s orders=%d halted=%s "
            "entries_paused=%s",
            self._state_key,
            self._run_id,
            self._last_cycle_ts,
            len(self._active_orders),
            self._halted,
            self._entries_paused,
        )
        # Notify callbacks of the restored run_id before firing any event —
        # state_recovered below fires synchronously, and callers like
        # _TimescaleCallbacks cache run_id from on_run_registered alone.
        if on_run_registered is not None:
            on_run_registered(self._run_id)
        if self._halted:
            # Its halt alerted in the process that is gone; a reset here must
            # still resolve it in the ops chat.
            self._alerts.adopt("halted", "restored halted from the checkpoint")
            self._alerts.adopt("trading_stopped", "restored halted from the checkpoint")
        self._alerts.fire(
            "state_recovered",
            f"run {self._run_id}: {len(self._active_orders)} orders tracked"
            + (", target rebalance unfinished" if self._live_rebalance is not None else "")
            + (", halted" if self._halted else "")
            + (", entries paused" if self._entries_paused else ""),
        )
        if self._on_runtime_event:
            self._on_runtime_event(
                RuntimeEvent(
                    ts=self._clock(),
                    event_type="state_recovered",
                    detail={
                        "last_cycle_ts": (
                            self._last_cycle_ts.isoformat() if self._last_cycle_ts else None
                        ),
                        "active_orders": len(self._active_orders),
                        "halted": self._halted,
                        "entries_paused": self._entries_paused,
                        **(self._link_to(continued_from) if continued_from else {}),
                    },
                )
            )

    def _link_to(self, continued_from: str) -> dict[str, object]:
        """The new run's link to the one it continues, and where that one's account ends.

        Rows ``continued_from`` wrote past its checkpoint are not in the
        account taken over: this run makes them again under its own id, as a
        restart would have over the old ones. With these the sink ends the old
        run at the checkpoint and opens this one with the equity taken over, so
        that the two add up to the account.
        """
        tick = timedelta(microseconds=1)
        never = datetime.min.replace(tzinfo=UTC)
        funding_from: dict[str, datetime] = {}
        for symbol, bars in self._funding_bars.items():
            if not bars:
                # Without a bar, or from a checkpoint that did not keep them.
                funding_from[symbol] = self._last_execution_bar_ts.get(symbol, never) + tick
                continue
            # Every bar before the oldest kept is paid, and none after it is
            # (_mark_funding_paid). A flat bar does not say whether it was, so
            # its payments are left in place, even one this run makes again.
            oldest = min(bars)
            bar = bars[oldest]
            funding_from[symbol] = oldest + (
                self._interval_delta if bar is None else bar.payments * tick
            )
        return {
            "continued_from": continued_from,
            "event_sequence": self._event_sequence,
            "opening_equity": self._prev_equity,
            "last_point": self._last_point(),
            "financing_from": {
                "funding": {symbol: ts.isoformat() for symbol, ts in funding_from.items()},
                "borrow": {
                    symbol: (self._last_financing_ts.get(symbol, never) + tick).isoformat()
                    for symbol in self._symbols
                },
            },
        }

    def _last_point(self) -> dict[str, object] | None:
        """The equity point ``_prev_equity`` is of, without the equity; None before any bar.

        A halt reset values the account anew and clears the point's time: that
        value is as of the last bar filled. A point is stamped with its event,
        which on mixed grids is later than any bar's start.
        """
        ts = self._prev_equity_ts or max(
            (
                at
                for at in (*self._last_execution_bar_ts.values(), self._last_cycle_ts)
                if at is not None
            ),
            default=None,
        )
        if ts is None:
            return None
        equity, base, peak = self._prev_equity, self._prev_equity_base, self._equity_peak
        gross, net, concentration = self._exposures(equity)
        return {
            "ts": ts.isoformat(),
            "drawdown": (equity - peak) / peak if peak > 0 else 0.0,
            "period_return": equity / base - 1.0 if base else 0.0,
            "gross_exposure": gross,
            "net_exposure": net,
            "concentration": concentration,
            "turnover": self._prev_equity_traded_notional / equity if equity > EPSILON else 0.0,
        }

    def _open_continued_run(self, continued_from: str) -> None:
        """Write a continuing run's first checkpoint, and announce its halt.

        The checkpoint replaces the old run's, so it comes after the link and
        the old run's KPIs: a start that fails or dies before it leaves the old
        one, and the next start does all of this again.
        """
        if self._on_performance:
            # Its stored KPIs date from its last close, or count rows the link removed.
            self._on_performance(continued_from, self._account_id)
        self._persist_state()
        if self._halted:
            # A new revision may fix what halted the run, but the halt is about
            # the account, so it stays until an operator resets it.
            title = "Halt Carried Over"
            detail = (
                f"run {self._run_id} continues run {continued_from}, which was halted before "
                f"this start ({self._positions_note()}); nothing trades until the halt is reset"
            )
            self._alert_halt(title, detail, stopped=None)
            self._record_runtime_event("halted", {"reason": title, "message": detail})

    def _load_state(self, state: LiveRuntimeState) -> None:
        """Take over every field ``_snapshot_state`` records."""
        self._cash = state.cash
        self._positions = state.positions
        self._last_prices = state.last_prices
        self._last_cycle_ts = state.last_cycle_ts
        self._last_execution_bar_ts = state.last_execution_bar_ts
        self._execution_bar_filled_quantities = state.execution_bar_filled_quantities
        self._last_feature_as_of = state.last_feature_as_of
        self._last_bar_ts = state.last_bar_ts
        self._window_offered_to = dict(state.last_bar_ts)
        self._last_financing_ts = state.last_financing_ts
        self._last_funding_settled_at = state.last_funding_settled_at
        for symbol in self._funding_bars:
            self._funding_bars[symbol] = state.funding_bars.get(symbol, {})
        self._pending_decision = state.pending_decision
        self._pending_resting_since = dict(state.pending_resting_since)
        self._pending_decided_at = dict(state.pending_decided_at)
        self._pending_decided_on = dict(state.pending_decided_on)
        self._market_exit_decided_at = dict(state.market_exit_decided_at)
        self._pending_trigger_at = dict(state.pending_trigger_at)
        self._last_trigger_at = state.last_trigger_at
        self._pending_ohlcv = list(state.pending_ohlcv)
        self._active_orders = state.active_orders
        self._unstarted_groups = set(state.unstarted_groups)
        self._entered_groups = set(state.entered_groups)
        self._live_rebalance = state.live_rebalance
        self._equity_peak = state.equity_peak
        self._prev_equity = state.prev_equity
        self._prev_equity_ts = state.prev_equity_ts
        self._prev_equity_base = state.prev_equity_base
        self._prev_equity_traded_notional = state.prev_equity_traded_notional
        self._pending_traded_notional = state.pending_traded_notional
        self._status_window_equity = state.status_window_equity
        self._trade_count = state.trade_count
        self._event_sequence = state.event_sequence
        self._period_index = state.period_index
        self._status_period_count = state.status_period_count
        self._halted = state.halted
        # Only a Contract Bars Ended halt leaves pending intents, its closes.
        if (
            self._executor.simulation
            and self._halted
            and not isinstance(state.pending_decision, PortfolioWeights)
        ):
            self._halt_kept_closes = frozenset(
                intent.symbol or self._symbols[0]
                for intent in state.pending_decision
                if intent.action == "close"
            )
        self._margin_call_active = state.margin_call_active
        self._pending_flatten = state.pending_flatten
        self._rebalance_stopped_at = state.rebalance_stopped_at
        self._failed_rebalance_symbols = set(state.failed_rebalance_symbols)
        self._entries_paused = state.entries_paused
        self._adv_session_labels = state.adv_session_labels
        self._adv_filled_quantities = state.adv_filled_quantities
        self._owed_roll_opens = state.owed_roll_opens
        # The flag is not checkpointed, so a stop between a close and its
        # refresh would leave the stored KPIs behind the stored trades.
        self._performance_dirty = True

    def _persist_state(self, *orders: TrackedOrder) -> None:
        """Critical checkpoint write; failures propagate and stop the cycle.

        Order rows a failed write did not land ride along with the next one,
        in the same transaction as the snapshot, because an order that went
        terminal meanwhile is no longer in the snapshot to rewrite it.

        A failed write that carried rows is retried with the snapshot alone.
        If that lands, the store is up and a row was refused, so each row is
        written on its own and one the store still refuses is dropped loudly:
        a carried row the store never accepts would otherwise fail every
        later checkpoint, including a halt's, and its cancellation with it.
        A ``StateStoreUnavailableError`` skips that check: a timed-out row
        write, e.g. behind a lock on the row, was not refused.

        Inside ``_acting_through_store_outage`` a store outage returns instead,
        its rows still carried, with ``_checkpoint_failing`` left set. Once
        that work has met an outage, its later writes carry their rows
        without trying the store: each would wait out the outage's timeout
        again before the next cancel or exit goes out.
        """
        if self._executor.simulation:
            self._last_checkpoint = self._snapshot_state()
        if self._state_store is None:
            return
        for tracked in orders:
            self._unpersisted_orders[tracked.request.client_order_id] = tracked
        if self._unrecorded:
            return
        snapshot = self._last_checkpoint or self._snapshot_state()
        self._checkpoint_failing = True
        try:
            try:
                self._state_store.save(snapshot, tuple(self._unpersisted_orders.values()))
            except Exception as exc:
                if (
                    isinstance(exc, StateStoreUnavailableError)
                    or not self._unpersisted_orders
                    or not self._store_accepts(snapshot)
                ):
                    self._log_checkpoint_failure(exc)
                    raise
                self._write_rows_one_by_one(snapshot)
        except Exception as exc:
            self._store_failed_at = self._utc_now()
            if self._unrecorded is None or not _is_outage(exc, (StateStoreUnavailableError,)):
                raise
            self._unrecorded.append(exc)
            return
        self._unpersisted_orders.clear()
        self._checkpoint_failing = False
        # A reset this process could not record is recorded now.
        self._alerts.resolve("store_write_failing", subject="halt_reset")

    @contextmanager
    def _acting_through_store_outage(self) -> Iterator[None]:
        """Let a halt's cancels and a flatten's exits reach the venue while the store is down.

        Every order and cancel is otherwise recorded before it is sent, so a
        restart can find it, and a store outage holds it back. For a halt that
        would leave its orders working, and a flatten its book open, for as
        long as the store is down. In
        here a write that meets an outage keeps its rows carried for the next
        checkpoint that lands and the work goes on; the outermost scope then
        raises the outage, as any failed write does. A restart before a
        checkpoint lands loads one that does not know this work, but starts
        halted from the halt file (``_restore_halt_file``), sending nothing;
        startup reconciliation then alerts the positions or untracked open
        orders a flatten left at the venue.
        """
        if self._unrecorded is not None:
            yield
            return
        self._unrecorded = []
        try:
            yield
            unrecorded = self._unrecorded
        finally:
            self._unrecorded = None
        if unrecorded:
            raise unrecorded[0]

    def _store_accepts(self, snapshot: LiveRuntimeState) -> bool:
        """Write the snapshot with no rows; False means the store itself is failing."""
        try:
            self._state_store.save(snapshot, ())
        except Exception:
            return False
        return True

    def _write_rows_one_by_one(self, snapshot: LiveRuntimeState) -> None:
        """Write each carried row alone, dropping only one the store refuses while up.

        A row is tried twice, so a connection lost mid-write does not read as
        a refusal, and its second failure is re-checked with the snapshot
        alone, so a store that goes down partway keeps the rest carried and
        raises, as an outage does. A ``StateStoreUnavailableError`` raises at
        once, the same way.
        """
        for client_order_id, tracked in list(self._unpersisted_orders.items()):
            try:
                self._save_row(snapshot, tracked)
            except Exception as exc:
                if isinstance(exc, StateStoreUnavailableError) or not self._store_accepts(snapshot):
                    self._log_checkpoint_failure(exc)
                    raise
                del self._unpersisted_orders[client_order_id]
                self._reject_order_row(tracked, exc)
                continue
            del self._unpersisted_orders[client_order_id]

    def _save_row(self, snapshot: LiveRuntimeState, tracked: TrackedOrder) -> None:
        try:
            self._state_store.save(snapshot, (tracked,))
        except StateStoreUnavailableError:
            raise
        except Exception:
            self._state_store.save(snapshot, (tracked,))

    def _log_checkpoint_failure(self, exc: Exception) -> None:
        logger.error(
            "Checkpoint not written (%s); order rows pending: %s",
            exc,
            ", ".join(self._unpersisted_orders) or "none",
        )

    def _reject_order_row(self, tracked: TrackedOrder, exc: Exception) -> None:
        """Drop one order row the store refuses, without stopping the book.

        The broker still holds the order, but a terminal order has left the
        checkpoint, so its ledger row keeps an older state and the runtime
        event is the only record of the refused one. The flag and alert come
        before that event, so a failing event sink cannot hide the gap.
        """
        request = tracked.request
        logger.error(
            "Order row %s (%s) refused by the state store (%s: %s); dropped",
            request.client_order_id,
            tracked.status,
            type(exc).__name__,
            exc,
        )
        if not self._order_ledger_degraded:
            self._order_ledger_degraded = True
            self._alerts.fire(
                "store_write_failing",
                f"broker_orders refused the row of {request.client_order_id} "
                f"({tracked.status}; {type(exc).__name__}: {exc}); each refused row is a "
                "runtime event. Trading continues; the ledger may show an older state.",
                symbol=request.symbol,
                subject="broker_orders",
                key="order record not saved",
            )
        if self._on_runtime_event:
            self._on_runtime_event(
                RuntimeEvent(
                    ts=self._utc_now(),
                    event_type="decision_skipped",
                    symbol=request.symbol,
                    detail={
                        "reason": "order_row_rejected",
                        "client_order_id": request.client_order_id,
                        "status": tracked.status,
                        "error": f"{type(exc).__name__}: {exc}",
                    },
                )
            )

    def _publish_checkpointed_results(self) -> None:
        """Publish fills the last checkpoint holds, oldest first.

        Called only where order work owns the outcome, never from inside a
        checkpoint: a sink error raised there would read as the checkpoint
        failing, and a halt would report itself unpersisted. Nothing goes out
        while the last checkpoint failed, as one acting through a store outage
        does without raising.
        """
        if self._checkpoint_failing:
            return
        while self._unpublished_results:
            self._publish_action_results(self._unpublished_results.pop(0))

    # WHY: 3 consecutive errors likely means a persistent issue (API down, DB
    # unreachable), not a transient blip — worth alerting the operator. When
    # they are not an outage (``_is_outage``) the account halts instead: a
    # defect the cycle repeats every poll would otherwise retry unseen after
    # one alert.
    CONSECUTIVE_ERROR_THRESHOLD = 3

    # WHY: a skipped reconciliation round only stretches the interval, so
    # bounding consecutive skips bounds how long broker/local drift can go
    # undetected. Only consecutive skips halt: every answered round runs a full
    # reconcile, so intermittent skips thin coverage without removing it, and
    # the FETCH_HEALTH_* window below alerts on them instead. The order poll
    # halts after the same span of failed status reads
    # (``_halt_status_unread_too_long``).
    RECONCILIATION_UNAVAILABLE_HALT_ROUNDS = 6

    # A six-poll window catches a sustained two-out-of-three failure pattern
    # without promoting a single transient error. Separate alert and recovery
    # thresholds provide hysteresis so a feed near the boundary does not flap
    # the operator diagnostic.
    FETCH_HEALTH_WINDOW = 6
    FETCH_HEALTH_ALERT_FAILURES = 4
    FETCH_HEALTH_RECOVERY_FAILURES = 2

    # WHY: a completed bar's own timestamp is always ~1 interval behind wall
    # clock even when the feed is perfectly healthy (see _check_staleness) —
    # this is how many *additional* full intervals of no progress are
    # tolerated on top of that before alerting. Live skips stale frames rather
    # than submitting decisions from obsolete market snapshots.
    STALE_DATA_TOLERANCE_BARS = 2

    # How long a run whose broker session is lost keeps running for its
    # checkpoint to land before it exits anyway. A restart from an older
    # checkpoint loses the unwritten rows, which the exit alert lists; a
    # store down this long is its own incident, and the halt file keeps a
    # halt across the restart regardless.
    SESSION_LOST_EXIT_DEADLINE = timedelta(minutes=30)

    # How long past a bar's availability the symbols that have it wait for a
    # required symbol whose bar is available by then too (see _held_cohort).
    # A venue starts each symbol's next candle at its own time, and an
    # adapter releases a bar only then (58 Binance perpetuals took 0.8 to
    # 12.2 seconds after a close on 2026-11-05), so one poll can hold a bar
    # for some symbols and not others. Deciding then would read the rest a
    # bar stale, which a backtest never does. Past the hold the late symbols
    # are decided on their own, a poll later.
    COHORT_HOLD = timedelta(seconds=30)

    # How often a poll past a decision time's wake target (_decision_wake)
    # retries until the time fires: the floor of the default cadence
    # (default_poll_seconds), so waiting on a decision bar never fetches
    # faster than the shortest default poll does.
    DECISION_RETRY_SECONDS = 5

    # The retry queue, one event per fill, is in memory and in every live
    # checkpoint, and this sits far above what a book trades through an
    # outage. Reaching it means the sink keeps refusing something, and the
    # oldest event is dropped so one it never accepts cannot hold back every
    # later one.
    MAX_PENDING_POSITION_EVENTS = 1_000

    # Poll cycles the head event may be refused before it is dropped, so one
    # event the sink never accepts cannot hold back the rest until the bound
    # above. Counted once per cycle, so this spans an hour of 5-second polls
    # and twelve hours of minute polls: long enough to ride out a database
    # restart, while the first refusal already alerts.
    MAX_POSITION_EVENT_ATTEMPTS = 720

    # Clean poll cycles before a degraded episode ends and may alert again,
    # so a sink that fails now and then alerts once rather than every cycle.
    POSITION_EVENT_RECOVERY_CYCLES = 60

    # WHY: a portfolio-level decision (rebalance, multi-symbol entry) can fill
    # many symbols in one cycle — pushing one Telegram message per fill floods
    # the operator's phone. Above this count, fills are summarized in a single
    # grouped message instead of sent individually.
    SIGNAL_BATCH_THRESHOLD = 3

    # A broker may translate ``limit`` into a wall-clock duration, so the
    # first request can contain fewer usable observations across closed
    # sessions. 1x/2x/4x covers the common calendar/session-density gap while
    # keeping the startup request burst explicit and bounded. A full window
    # that does not reach back to a sim's watermark doubles on, about log2 of
    # its replay reach in all (see _warmup_request_sizes).
    WARMUP_MAX_FETCH_ATTEMPTS = 3
    WARMUP_MAX_FETCH_MULTIPLIER = 2 ** (WARMUP_MAX_FETCH_ATTEMPTS - 1)
    # The most uncommitted bars a sim replays: the backlog an outage, or
    # another symbol's warmup stall, leaves behind. It bounds the catch-up
    # cycle and the history kept for it, so it counts bars, a week of minutes,
    # rather than following warmup_periods.
    SIM_REPLAY_MAX_BARS = 7 * 24 * 60
    # Once the largest request stops returning new history, repeating it every
    # poll re-walks the whole window (many pages on a paginated adapter) for
    # history that rarely changes. Doubling keeps the first re-probes prompt;
    # the cap bounds how long newly available older history goes unseen.
    WARMUP_REPROBE_MAX_INTERVAL_POLLS = 32

    def _utc_now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return now.astimezone(UTC)

    def _check_staleness(self, symbol: str, latest_ts: datetime) -> bool:
        subscription = self._market_data_subscriptions[symbol]
        return data_readiness.check_staleness(
            symbol,
            latest_ts,
            subscription=subscription,
            as_of=self._utc_now(),
            grace=self._staleness_grace(subscription),
            stale_alerted=self._stale_alerted,
            unanchored_reported=self._unanchored_reported,
            alerts=self._alerts,
            record=lambda detail: self._record_runtime_event(
                "decision_skipped", detail, symbol=symbol
            ),
        )

    def _judge_freshness(self, symbol: str, result: _MarketDataFetchResult) -> bool:
        """Whether ``result``'s frame is stale, failed fetches included.

        A failed fetch is judged on the cached frame it carries, so a feed
        that alternates errors with stale answers is seen as one stall. A
        symbol still warming up is not judged: its cache can trail a healthy
        feed, as a simulation's does while its source has not filled a hole.
        """
        frame = result.frame
        if (
            result.outcome == "terminal"
            or frame is None
            or frame.empty
            or self._warmup_gap(symbol, self._ohlcv_cache.get(symbol)) is not None
        ):
            return False
        latest = pd.Timestamp(frame["ts"].iloc[-1])
        if latest.tzinfo is None:
            raise ValueError(f"{symbol} latest completed bar timestamp must be timezone-aware")
        latest_ts = latest.to_pydatetime().astimezone(UTC)
        # Simulation runs against a live feed too, so an observation past
        # its expected close means the same thing there as in live: this
        # cycle has no usable market event for that subscription. Backtest
        # replays history and never reaches here, where wall-clock
        # staleness would be meaningless.
        return not self._final_bars_pending(symbol, latest_ts) and self._check_staleness(
            symbol, latest_ts
        )

    def _note_session_lost(self, symbol: str | None, error: BrokerSessionLostError) -> None:
        """Lock the run onto its first required symbol's lost broker session,
        or, with ``symbol`` None, the one an order adapter's read found lost.

        An optional symbol's is only a failed fetch: the run can go on
        without it, and a required symbol sharing the connection reports
        its own. A later answer does not unlock it: the fetcher said only a
        new process can reconnect, and an answer from a cache, a warmup or a
        backoff says nothing about the session.
        """
        if symbol in self._optional_symbols:
            logger.warning("Lost broker session for optional %s; not ending the run", symbol)
            return
        if self._session_lost is None:
            logger.error("Broker session lost for %s: %s", symbol or "order adapter", error)
            self._session_lost = (error, self._utc_now())

    def _note_order_session_lost(self, error: BaseException) -> bool:
        """Lock the run onto the lost session ``error`` carries, raised or chained; return
        whether it did."""
        lost = _chained(error, (BrokerSessionLostError,))
        if not isinstance(lost, BrokerSessionLostError):
            return False
        self._note_session_lost(None, lost)
        return True

    def _exit_on_session_lost(self) -> None:
        """End the run with its locked lost broker session, once its state is written.

        Called between poll cycles. An operator's pending flatten cannot go
        out on a lost session, so it becomes a halt, and pending halts are
        applied, both written to the halt file and the checkpoint rather
        than held in memory. The checkpoint is then retried if it is
        failing. While it still is, the run keeps going, alerting once,
        until ``SESSION_LOST_EXIT_DEADLINE`` after the loss, and then exits
        anyway, listing the orders the checkpoint lacks.
        """
        if self._session_lost is None:
            return
        error, since = self._session_lost
        self._halt_for_pending_operator_requests()
        if self._checkpoint_failing or self._unpersisted_orders:
            try:
                self._persist_state()
            except Exception:
                logger.exception("Checkpoint before exiting on a lost broker session failed")
        if not self._checkpoint_failing:
            # The checkpoint holds these fills, so a sink refusing one is
            # logged rather than allowed to replace the exit.
            while self._unpublished_results:
                result = self._unpublished_results.pop(0)
                try:
                    self._publish_action_results(result)
                except Exception:
                    logger.exception("Publishing a checkpointed result before exiting failed")
            self._offer_held_runtime_events()
        if self._unwritten_state():
            deadline = since + self.SESSION_LOST_EXIT_DEADLINE
            if self._utc_now() < deadline:
                if not self._session_lost_deferral_alerted:
                    self._session_lost_deferral_alerted = True
                    self._alerts.fire(
                        "broker_session_lost",
                        f"{error}. The checkpoint is not written, so the run keeps going "
                        f"until it is, or until {self._alerts.format_time(deadline)}, "
                        "then exits for a restart",
                        content="deferred",
                        key="run continues, state unsaved",
                    )
                return
            unwritten = ", ".join(sorted(self._unpersisted_orders)) or "none"
            self._session_lost_exit_note = (
                f"The checkpoint is still not written; exiting anyway. Orders it lacks: "
                f"{unwritten}. "
            )
        raise error

    def _halt_for_pending_operator_requests(self) -> None:
        """Turn a pending flatten into a halt and apply pending halts, as ``halt`` does."""
        with self._flatten_request_lock:
            request = self._flatten_request
        if request is not None:
            self._clear_flatten_request(request)
            self._flatten_waits = 0
            self._alerts.retain("flatten_waiting", ())
            self._halt_requests.put(f"flatten not executed: broker session lost — {request[1]}")
        if self._halt_requests.empty():
            return
        self._order_pass += 1
        try:
            self._run_requested_halt()
        except Exception:
            # Its alert named the failure; the halt file and checkpoint hold the halt.
            logger.exception("Halt before exiting on a lost broker session not finished")

    def _unwritten_state(self) -> bool:
        """Whether this process holds checkpoint state an exit would drop."""
        return bool(self._checkpoint_failing or self._unpersisted_orders)

    def _check_ended_contracts(self, frames: Mapping[str, pd.DataFrame | None]) -> None:
        """Simulation: halt on a dated contract still held once it has certainly stopped trading.

        A simulation neither settles nor rolls a position, so one still open
        then has no bar to close on, and an exit queued on it never fills (a
        margin call's would refuse every entry from then on). Only a contract
        whose last trading day librae knows is judged certain
        (``_ended_by_listing``); one judged by its calendar alone may only be
        late, so it alerts and trades on (``_alert_overdue_contract``). Run
        every poll, whether or not its fetch succeeded, on ``frames``, the
        bars each symbol has arrived with. The halt keeps the pending closes
        of the contracts it names, so one still fills if a final bar arrives
        late.
        """
        if not self._executor.simulation or self._halted:
            return
        ended: dict[str, str] = {}
        awaiting: set[str] = set()
        for symbol in sorted(self._positions):
            month = self._held_contract_month(symbol)
            if month is None:
                continue
            listed = self._listed_last_trade(symbol)
            if listed is None:
                self._alert_overdue_contract(symbol, frames.get(symbol))
                continue
            verdict = self._ended_by_listing(symbol, listed, frames.get(symbol))
            if verdict is None:
                continue
            basis, final_bar_due = verdict
            position = self._positions[symbol]
            ended[symbol] = (
                f"{symbol} (contract month {month}) holds a "
                f"{position.quantity:g} {position.side} position, but {basis}"
            )
            # A rolled series' bars are the next contract's by then, so a
            # kept close would fill on the wrong one.
            if final_bar_due and symbol not in self._rolled:
                awaiting.add(symbol)
        if not ended:
            return
        kept = (
            "; a pending close of one whose final bar has not arrived is kept, and fills "
            "if that bar arrives"
            if awaiting
            else ""
        )
        self._halt_live(
            title="Contract Bars Ended",
            message=(
                "; ".join(ended.values()) + ". A simulation neither settles nor rolls an "
                f"expired contract{kept}. See Contract Bars Ended in the operational runbook"
            ),
            keep_closes_of=frozenset(awaiting),
        )

    def _alert_rolls_skipped_while_halted(self) -> None:
        """Live: alert, once per contract, a rolled position a halted account holds past its roll.

        A halted account does not roll, so the position stays on the
        expiring contract, which the venue settles at its final settlement
        price outside the ledger. Judged inside a session, whose contract the
        schedule names.
        """
        if self._executor.simulation or not self._halted:
            return
        now = self._utc_now()
        for symbol in sorted(self._rolled & set(self._positions)):
            instrument = self._instruments[symbol]
            try:
                scheduled = instrument.rolled_contract(now)
            except ValueError:  # between sessions
                continue
            position = self._positions[symbol]
            held = instrument.held_contract(position.entry_at)
            if held == scheduled or (symbol, held) in self._rolls_skipped_alerted:
                continue
            self._rolls_skipped_alerted.add((symbol, held))
            settles = instrument.last_trading_close(held[-6:])
            self._alerts.fire(
                "roll_skipped",
                f"holds {position.quantity:g} {position.side} of {held}, but its schedule holds "
                f"{scheduled} from this session, and a halted account does not roll; {held} is "
                "settled at its final settlement price"
                + (f" after {self._alerts.format_time(settles)}" if settles is not None else "")
                + ", outside the ledger.",
                symbol=symbol,
                key=f"{symbol} {held} not rolled",
            )

    def _held_contract_month(self, symbol: str) -> str | None:
        """A dated contract's month, or the one a rolled position holds; None for any other."""
        info = self._instruments[symbol]
        if symbol in self._rolled and symbol in self._positions:
            return info.held_contract(self._positions[symbol].entry_at)[-6:]
        return info.contract_month

    def _listed_last_trade(self, symbol: str) -> pd.Timestamp | None:
        """``SymbolInfo.last_trading_close`` of the contract held, or None where the
        calendar cannot place it."""
        try:
            return self._instruments[symbol].last_trading_close(self._held_contract_month(symbol))
        except ValueError as exc:  # a month past the calendar's range
            self._warn_contract_unjudged(symbol, exc)
            return None

    def _ended_by_listing(
        self, symbol: str, listed: pd.Timestamp, frame: pd.DataFrame | None
    ) -> tuple[str, bool] | None:
        """Why the contract has certainly stopped trading, and whether its final bar is
        still due, or None while it may not have stopped.

        Its final bar is the one its last trade ends. Once that bar has been
        processed nothing is left to fill on; before it arrives, only once its
        availability (``_expected_available_at``) and the publication grace
        (``_staleness_grace``) have both passed, and then it may yet arrive.
        """
        subscription = self._market_data_subscriptions[symbol]
        try:
            final_start = period_start(
                listed - pd.Timedelta(1, unit="ns"),
                subscription.timeframe,
                subscription.calendar_id,
                session_mode=subscription.session_mode,
            )
            due = self._expected_available_at(symbol, final_start)
        except ValueError as exc:  # outside the calendar: nothing to judge by
            self._warn_contract_unjudged(symbol, exc)
            return None
        closed = f"its last trade was at {listed.isoformat()}"
        watermark = self._last_bar_ts.get(symbol)
        if watermark is not None and pd.Timestamp(watermark) >= final_start:
            return (
                f"{closed} and its final bar, {final_start.isoformat()}, has been processed",
                False,
            )
        if frame is not None and bool((pd.to_datetime(frame["ts"], utc=True) >= final_start).any()):
            return None
        due += self._staleness_grace(subscription)
        if self._utc_now() < due:
            return None
        return (
            f"{closed} and its final bar, {final_start.isoformat()}, has not arrived "
            f"by {due.isoformat()}",
            True,
        )

    def _final_bars_pending(self, symbol: str, latest_ts: datetime) -> bool:
        """Simulation: whether a contract past its last trade has bars still to process.

        No bar follows its last, so the staleness check, which waits on the
        next one, would drop them for good, and with them the fill of a close
        its halt kept (``_check_ended_contracts``), however late they come.
        """
        if not self._executor.simulation or self._instruments[symbol].contract_month is None:
            return False
        watermark = self._last_bar_ts.get(symbol)
        if watermark is not None and latest_ts <= watermark:
            return False
        listed = self._listed_last_trade(symbol)
        return listed is not None and self._utc_now() >= listed

    def _alert_overdue_contract(self, symbol: str, frame: pd.DataFrame | None) -> None:
        """Alert once a dated contract with no known last trading day has gone a session silent.

        Its calendar says a whole period passed after its newest bar without
        another (``close_of_next_period``), past the publication grace, which an expired contract and
        a feed outage alike look like; so the run alerts and trades on.
        Again only after a newer bar has been processed.
        """
        watermark = self._last_bar_ts.get(symbol)
        if watermark is None or self._contract_overdue_alerted.get(symbol) == watermark:
            return
        if frame is not None and bool(
            (pd.to_datetime(frame["ts"], utc=True) > pd.Timestamp(watermark)).any()
        ):
            return
        subscription = self._market_data_subscriptions[symbol]
        try:
            end = close_of_next_period(watermark, subscription.calendar_id, subscription.timeframe)
        except ValueError as exc:  # outside the calendar: nothing to judge by
            self._warn_contract_unjudged(symbol, exc)
            return
        if self._utc_now() < end + self._staleness_grace(subscription):
            return
        self._contract_overdue_alerted[symbol] = watermark
        position = self._positions[symbol]
        self._alerts.fire(
            "contract_overdue",
            f"contract month {self._instruments[symbol].contract_month} holds "
            f"{position.quantity:g} {position.side} with no bar for a whole period after "
            f"{self._alerts.format_time(watermark)}; it may have stopped trading, and a "
            "simulation neither settles nor rolls it. Not halted.",
            symbol=symbol,
            key=f"{symbol} no new bars",
        )

    def _warn_contract_unjudged(self, symbol: str, exc: Exception) -> None:
        if symbol in self._contract_end_unjudged:
            return
        self._contract_end_unjudged.add(symbol)
        logger.warning("%s: when its contract stops trading is unknown (%s)", symbol, exc)

    def _expected_available_at(self, symbol: str, start: pd.Timestamp) -> pd.Timestamp:
        """When ``symbol``'s bar starting at ``start`` is available, as its source declares."""
        subscription = self._market_data_subscriptions[symbol]
        declared = self._declared_available_at.get(symbol)
        if declared is None:
            return completion_floor(start, subscription, allow_extended_calendar_inference=True)
        return pd.Timestamp(
            declared(
                start,
                subscription.timeframe,
                calendar_id=subscription.calendar_id,
                session_mode=subscription.session_mode,
            )
        )

    def _report_data_readiness(self, missing: Sequence[str]) -> bool:
        blocking, self._data_gap_alerted = data_readiness.report_data_readiness(
            missing,
            optional_symbols=self._optional_symbols,
            alerted=self._data_gap_alerted,
            alerts=self._alerts,
        )
        return blocking

    def _refresh_auxiliary_cache(self) -> None:
        auxiliary_cache.refresh(
            self._auxiliary_subscriptions,
            self._auxiliary_cache,
            now=self._utc_now(),
            fetchers=self._fetchers,
            history_limit=self._feature_history_limit,
            normalize=self._normalize_runtime_rows,
            never_delivered=self._auxiliary_never_delivered,
            stale_alerted=self._stale_alerted,
            staleness_grace=self._staleness_grace,
            alerts=self._alerts,
            session_lost=self._note_session_lost,
        )

    def _deliver_ohlcv(self, audit_bars: Mapping[str, dict[str, object]], ts: datetime) -> None:
        ohlcv_audit.deliver(
            audit_bars,
            ts,
            on_ohlcv=self._on_ohlcv,
            durable=self._durable_ohlcv_delivery,
            timeframe=self._timeframe,
            flush=self._flush_pending_ohlcv,
        )

    def _queue_ohlcv(self, audit_bars: Mapping[str, dict[str, object]], ts: datetime) -> None:
        self._ohlcv_audit_degraded = ohlcv_audit.queue(
            audit_bars,
            ts,
            self._pending_ohlcv,
            on_ohlcv=self._on_ohlcv,
            durable=self._durable_ohlcv_delivery,
            subscriptions=self._market_data_subscriptions,
            degraded=self._ohlcv_audit_degraded,
            utc_now=self._utc_now,
            on_runtime_event=self._on_runtime_event,
            alerts=self._alerts,
        )

    def _flush_pending_ohlcv(self) -> None:
        was_degraded = self._ohlcv_audit_degraded
        self._ohlcv_audit_degraded = ohlcv_audit.flush_pending(
            self._pending_ohlcv,
            on_ohlcv=self._on_ohlcv,
            on_ohlcv_batch=self._on_ohlcv_batch,
            degraded=self._ohlcv_audit_degraded,
            persist=self._persist_audit_queue,
        )
        if was_degraded and not self._ohlcv_audit_degraded:
            self._alerts.resolve("store_write_failing", subject="ohlcv_audit")

    def _persist_audit_queue(self) -> None:
        """Checkpoint the audit rows a sink took off the queue; hold a store outage.

        The sink may answer while the state store does not. Those rows are
        off the queue in memory, so the next checkpoint that lands records
        them, and the outage must not stop the cycle before its risk checks.
        """
        try:
            self._persist_state()
        except Exception as exc:
            self._hold_store_outage(exc)

    def _staleness_grace(self, subscription: MarketDataSubscription) -> timedelta:
        return data_readiness.staleness_grace(
            subscription, tolerance_bars=self.STALE_DATA_TOLERANCE_BARS
        )

    def _finish_cycle_diagnostics(
        self,
        started_at: datetime,
        started_perf: float,
    ) -> None:
        cycle_seconds = perf_counter() - started_perf
        deadline_missed = self._poll_seconds > 0 and cycle_seconds > self._poll_seconds
        self._last_cycle_diagnostics = CycleDiagnostics(
            started_at=started_at,
            fetch_seconds_by_symbol=tuple(sorted(self._cycle_fetch_seconds.items())),
            strategy_seconds=self._cycle_strategy_seconds,
            order_seconds=self._cycle_order_seconds,
            cycle_seconds=cycle_seconds,
            deadline_missed=deadline_missed,
        )
        log = logger.warning if deadline_missed else logger.debug
        log(
            "Cycle latency: total=%.4fs fetch=%s strategy=%.4fs orders=%.4fs deadline_missed=%s",
            cycle_seconds,
            {key: round(value, 6) for key, value in self._cycle_fetch_seconds.items()},
            self._cycle_strategy_seconds,
            self._cycle_order_seconds,
            deadline_missed,
        )

    def _fetch_runtime_frames(self) -> dict[str, _MarketDataFetchResult]:
        """Fetch every required symbol and report its explicit cycle outcome."""

        def fetch_one(symbol: str) -> _MarketDataFetchResult:
            started = perf_counter()
            audit_rows: list[_OhlcvAuditRow] = []
            corrections: list[_OhlcvAuditRow] = []
            if symbol in self._replay_backlog_exhausted:
                return _MarketDataFetchResult(
                    outcome="terminal",
                    frame=self._ohlcv_cache.get(symbol),
                    elapsed_seconds=perf_counter() - started,
                )
            try:
                frame = self._fetch_with_cache_unchecked(
                    symbol,
                    audit_sink=audit_rows,
                    correction_sink=corrections,
                )
                self._refresh_funding_settlements(symbol, frame)
            except Exception as exc:
                frame = self._ohlcv_cache.get(symbol)
                return _MarketDataFetchResult(
                    outcome="error",
                    frame=frame,
                    elapsed_seconds=perf_counter() - started,
                    audit_rows=tuple(audit_rows),
                    corrections=tuple(corrections),
                    error=exc,
                )
            outcome: Literal["success", "terminal"] = (
                "terminal" if symbol in self._replay_backlog_exhausted else "success"
            )
            return _MarketDataFetchResult(
                outcome=outcome,
                frame=frame,
                elapsed_seconds=perf_counter() - started,
                audit_rows=tuple(audit_rows),
                corrections=tuple(corrections),
            )

        if self._market_data_workers == 1 or len(self._symbols) == 1:
            results = {symbol: fetch_one(symbol) for symbol in self._symbols}
        else:
            worker_count = min(self._market_data_workers, len(self._symbols))
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                futures = {symbol: pool.submit(fetch_one, symbol) for symbol in self._symbols}
                results = {symbol: futures[symbol].result() for symbol in self._symbols}

        def by_version(rows: tuple[_OhlcvAuditRow, ...]) -> list[_OhlcvAuditRow]:
            unique: dict[tuple[int, int], _OhlcvAuditRow] = {}
            for event_ts, audit_bar in rows:
                version = (
                    pd.Timestamp(event_ts).value,
                    pd.Timestamp(audit_bar[AVAILABLE_AT_COLUMN]).value,
                )
                # The last one is what the cache kept: a fetch that merges
                # several responses can revise a bar more than once.
                unique[version] = (event_ts, audit_bar)
            return [unique[version] for version in sorted(unique)]

        corrections_queued = False
        sink_took_burst = True
        reread: list[tuple[str, datetime, dict[str, object]]] = []
        results = {
            symbol: replace(result, stale=self._judge_freshness(symbol, result))
            for symbol, result in results.items()
        }
        for symbol, result in results.items():
            self._cycle_fetch_seconds[symbol] = result.elapsed_seconds
            if result.outcome == "error":
                assert result.error is not None
                self._record_market_data_fetch_failure(symbol, result.error)
                if isinstance(result.error, BrokerSessionLostError):
                    self._note_session_lost(symbol, result.error)
            elif result.outcome == "success" and not result.stale:
                # A stale answer is not a recovery: counted as one, a feed
                # alternating errors with its last good frame never reaches
                # the failure alert.
                self._record_market_data_fetch_success(symbol)
            if self._on_ohlcv is None:
                continue
            # A later version of a bar already decided is what the audit
            # exists to keep, and rare, so it rides the same queue as a
            # decided bar.
            for event_ts, audit_bar in by_version(result.corrections):
                if (
                    self._durable_ohlcv_delivery
                    and sink_took_burst
                    and len(self._pending_ohlcv) >= MAX_PENDING_OHLCV
                ):
                    # A burst (a source restamping a whole window) must not
                    # reach the bound and drop rows a healthy sink would take.
                    # The cache already holds these versions, so one not
                    # queued now is never offered again: a failed checkpoint
                    # is left to the flush below, after every row is queued.
                    # A flush that leaves the queue full is not repeated for
                    # the rest of this fetch.
                    try:
                        self._flush_pending_ohlcv()
                    except Exception:
                        logger.warning(
                            "Checkpoint after flushing a burst of corrections failed",
                            exc_info=True,
                        )
                    sink_took_burst = len(self._pending_ohlcv) < MAX_PENDING_OHLCV
                self._queue_ohlcv({symbol: audit_bar}, event_ts)
                corrections_queued = True
                if not self._durable_ohlcv_delivery:
                    self._deliver_ohlcv({symbol: audit_bar}, event_ts)
            reread.extend(
                (symbol, event_ts, audit_bar)
                for event_ts, audit_bar in by_version(result.audit_rows)
            )
        # Bars already decided before a restart: a refusal is an audit gap,
        # not a reason to skip this cycle's decision.
        self._offer_audit_rows(reread, "restart re-read")
        if corrections_queued and self._durable_ohlcv_delivery:
            # Offered now, as the cycle's first flush was; a refusal keeps
            # them queued for the next checkpoint and retry.
            self._flush_pending_ohlcv()
        return results

    def _record_market_data_fetch_failure(self, symbol: str, error: Exception) -> None:
        failures = self._market_data_fetch_failures.get(symbol, 0) + 1
        self._market_data_fetch_failures[symbol] = failures
        logger.error(
            "Failed to fetch %s (%d failures since an answer not judged stale)",
            symbol,
            failures,
            exc_info=(type(error), error, error.__traceback__),
        )
        opens_incident = (
            failures == self.CONSECUTIVE_ERROR_THRESHOLD
            and symbol not in self._market_data_fetch_degraded
        )
        if failures == self.CONSECUTIVE_ERROR_THRESHOLD:
            self._market_data_fetch_degraded.add(symbol)
        if not opens_incident:
            self._record_market_data_fetch_health(symbol, failed=True, error=error)
            return
        if self._on_runtime_event:
            self._on_runtime_event(
                RuntimeEvent(
                    ts=self._utc_now(),
                    event_type="decision_skipped",
                    symbol=symbol,
                    detail={
                        "reason": "market_data_fetch_failed",
                        "consecutive_failures": failures,
                        "error_type": type(error).__name__,
                        "message": str(error),
                    },
                )
            )
        self._alerts.fire(
            "fetch_failed",
            f"{failures} failed fetches since an answer not judged stale; the strategy "
            f"skips its frames: {type(error).__name__}: {error}",
            symbol=symbol,
            key=f"{symbol} {failures} in a row",
        )
        self._record_market_data_fetch_health(symbol, failed=True, error=error)

    def _record_market_data_fetch_success(self, symbol: str) -> None:
        failures = self._market_data_fetch_failures.pop(symbol, 0)
        if failures:
            logger.info("Market data fetch recovered for %s after %d failures", symbol, failures)
        self._record_market_data_fetch_health(symbol, failed=False)

    def _record_market_data_fetch_health(
        self,
        symbol: str,
        *,
        failed: bool,
        error: Exception | None = None,
    ) -> None:
        """Maintain a bounded rolling failure diagnostic for one feed."""
        history = self._market_data_fetch_history.setdefault(
            symbol, deque(maxlen=self.FETCH_HEALTH_WINDOW)
        )
        history.append(failed)
        if len(history) < self.FETCH_HEALTH_WINDOW:
            return

        failure_count = sum(history)
        is_degraded = symbol in self._market_data_fetch_degraded
        if not is_degraded and failure_count >= self.FETCH_HEALTH_ALERT_FAILURES:
            self._market_data_fetch_degraded.add(symbol)
            failure_rate = failure_count / self.FETCH_HEALTH_WINDOW
            logger.warning(
                "Market data fetch degraded for %s: failures=%d/%d",
                symbol,
                failure_count,
                self.FETCH_HEALTH_WINDOW,
            )
            if self._on_runtime_event:
                self._on_runtime_event(
                    RuntimeEvent(
                        ts=self._utc_now(),
                        event_type="decision_skipped",
                        symbol=symbol,
                        detail={
                            "reason": "market_data_fetch_degraded",
                            "failed_polls": failure_count,
                            "window_polls": self.FETCH_HEALTH_WINDOW,
                            "failure_rate": failure_rate,
                            "current_poll_failed": failed,
                            "error_type": type(error).__name__ if error else None,
                            "message": str(error) if error else None,
                        },
                    )
                )
            self._alerts.fire(
                "fetch_degraded",
                f"{failure_count}/{self.FETCH_HEALTH_WINDOW} recent polls failed "
                f"({failure_rate:.0%}); each failed poll skips strategy evaluation.",
                symbol=symbol,
                key=f"{symbol} {failure_count}/{self.FETCH_HEALTH_WINDOW} recent polls",
            )
        elif is_degraded and not failed and failure_count <= self.FETCH_HEALTH_RECOVERY_FAILURES:
            self._market_data_fetch_degraded.remove(symbol)
            logger.info(
                "Market data fetch health recovered for %s: failures=%d/%d",
                symbol,
                failure_count,
                self.FETCH_HEALTH_WINDOW,
            )
            self._alerts.resolve("fetch_degraded", symbol=symbol)
            self._alerts.resolve("fetch_failed", symbol=symbol)

    def _reconcile_positions(self) -> None:
        """Adopt real broker positions into local state at startup.

        Without this, a process restart while a real position is open left
        local positions/cash ledgers assuming flat/full-balance — the local
        book and the broker's actual book could silently diverge forever
        (double-open on the broker, or reject a legitimate opposite-side
        signal while the broker is actually flat).

        No-op in sim mode. Live mode fails closed: if broker positions cannot
        be read, strategy execution is halted rather than starting from an
        assumed-flat local book.
        """
        if self._executor.simulation:
            return
        if self._restored_state:
            try:
                broker_positions = self._read_broker_positions()
            except Exception:
                logger.exception("Broker position reconciliation failed")
                self._halt_live(
                    title="Position Reconciliation Failed",
                    message="Configured broker positions are unavailable",
                )
                return
            if not self._position_books_match(self._positions, broker_positions):
                self._halt_live(
                    title="Position Reconciliation Mismatch",
                    message="Persisted and broker positions differ for configured symbols",
                    book_differs=True,
                )
            return
        if self._bootstrap_broker_positions():
            self._persist_state()
            return

        self._halt_live(
            title="Position Reconciliation Failed",
            message="Configured broker positions are unavailable",
        )

    def _read_broker_positions(self) -> dict[str, _BrokerPosition]:
        """Read positions for configured symbols, not the whole account.

        A rolled symbol is read per dated contract (``_reconciled_months``):
        its position on the contract the ledger holds under its own key,
        any other as ``<symbol> <contract>``, which the ledger never holds.
        """
        if self._executor.simulation:
            return {}

        positions: dict[str, _BrokerPosition] = {}
        for symbol in self._symbols:
            if symbol not in self._rolled:
                read = self._parse_broker_position(symbol, self._executor.get_position(symbol))
                if read is not None:
                    positions[symbol] = read
                continue
            instrument = self._instruments[symbol]
            held = self._positions.get(symbol)
            held_contract = instrument.held_contract(held.entry_at) if held is not None else None
            for month in self._reconciled_months(symbol):
                contract = f"{instrument.product}{month}"
                read = self._parse_broker_position(
                    f"{symbol} {contract}",
                    self._executor.get_position(symbol, contract_month=month),
                )
                if read is not None:
                    positions[symbol if contract == held_contract else f"{symbol} {contract}"] = (
                        read
                    )
        return positions

    def _reconciled_months(self, symbol: str) -> list[str]:
        """The contract months of rolled ``symbol`` reconciliation reads.

        The one its position holds, the one its schedule holds now or, between
        sessions, from the next, and those of its queued orders: at most two,
        around a switch.
        """
        instrument = self._instruments[symbol]
        contracts: set[str] = set()
        position = self._positions.get(symbol)
        if position is not None:
            contracts.add(instrument.held_contract(position.entry_at))
        now = self._utc_now()
        try:
            contracts.add(instrument.rolled_contract(now))
        except ValueError:  # between sessions
            assert instrument.calendar_id is not None  # a rolled product has one
            contracts.add(
                instrument.rolled_contract(next_segment_open_after(now, instrument.calendar_id))
            )
        months = {contract[-6:] for contract in contracts}
        months.update(
            tracked.request.contract_month
            for tracked in self._active_orders
            if tracked.request.symbol == symbol and tracked.request.contract_month is not None
        )
        return sorted(months)

    def _parse_broker_position(
        self, label: str, broker_pos: Mapping[str, object]
    ) -> _BrokerPosition | None:
        """``broker_pos`` as a held position, or None for a flat one."""
        symbol = label
        if "size" not in broker_pos or broker_pos["size"] is None:
            raise ValueError(f"broker position for {symbol} is missing size")
        try:
            size = float(broker_pos["size"])  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError(f"broker position for {symbol} has invalid size") from exc
        if not isfinite(size):
            raise ValueError(f"broker position for {symbol} has non-finite size")
        if abs(size) <= EPSILON:
            return None
        # CCXT spot balances carry no cost-basis field, so avg_price is
        # legitimately absent here (unlike size, which every broker
        # returns) — _position_books_match already tolerates None.
        raw_average = broker_pos.get("avg_price")
        avg_price: float | None = None
        if raw_average is not None:
            try:
                avg_price = float(raw_average)  # type: ignore[arg-type]
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"open broker position for {symbol} has invalid average price"
                ) from exc
            if not isfinite(avg_price) or avg_price <= 0:
                raise ValueError(f"broker returned invalid average price for {symbol}")
        side: Literal["long", "short"] = "long" if size > 0 else "short"
        return _BrokerPosition(side=side, quantity=abs(size), average_price=avg_price)

    def _position_books_match(
        self,
        local: dict[str, PositionState],
        broker: dict[str, _BrokerPosition],
    ) -> bool:
        if set(local) != set(broker):
            return False
        for symbol, expected in local.items():
            actual = broker[symbol]
            tolerance = max(EPSILON, expected.quantity * 1e-9)
            if expected.side != actual.side or abs(expected.quantity - actual.quantity) > tolerance:
                return False
            if actual.average_price is not None:
                price_tolerance = max(
                    self._get_cost_model(symbol).tick_size + EPSILON,
                    abs(expected.entry_price) * 1e-4,
                )
                if abs(expected.entry_price - actual.average_price) > price_tolerance:
                    return False
        return True

    def _reconcile_open_orders(self) -> None:
        """Fail closed when a configured symbol has an untracked open order."""
        if self._executor.simulation:
            return
        known_ids = {order.order_id for order in self._active_orders if order.order_id}
        known_clients: set[str] = set()
        for order in self._active_orders:
            known_clients.add(order.request.client_order_id)
            adapter = self._executor.get_order_adapter(order.request.symbol)
            if adapter is not None:
                # Raw open orders carry the venue's form of the client id.
                known_clients.add(self._executor.broker_client_order_id(adapter, order.request))
        orphans: list[str] = []
        for symbol in self._symbols:
            # A rolled symbol's orders are on its dated contracts.
            reads = (
                [
                    (
                        f"{symbol} {self._instruments[symbol].product}{month}",
                        self._executor.list_open_orders(symbol, contract_month=month),
                    )
                    for month in self._reconciled_months(symbol)
                ]
                if symbol in self._rolled
                else [(symbol, self._executor.list_open_orders(symbol))]
            )
            for label, raws in reads:
                for raw in raws:
                    order_id = str(raw.get("id") or raw.get("order_id") or "")
                    client_id = str(raw.get("clientOrderId") or raw.get("client_order_id") or "")
                    if order_id not in known_ids and client_id not in known_clients:
                        orphans.append(f"{label}:{order_id or client_id or 'unknown'}")
        if orphans:
            self._halt_live(
                title="Orphan Broker Orders",
                message="Untracked open orders on configured symbols: " + ", ".join(orphans),
                book_differs=True,
            )

    def _bootstrap_broker_positions(self) -> bool:
        """Verify that a first live run starts from a reconstructible book."""
        try:
            snapshot = self._read_broker_positions()
        except Exception:
            logger.exception("Broker position snapshot failed; keeping last confirmed local book")
            return False

        if snapshot:
            symbols = ", ".join(sorted(snapshot))
            self._halt_live(
                title="Non-flat First-run Broker State",
                message=(
                    f"Broker positions exist for configured symbols ({symbols}), but no "
                    "durable checkpoint exists to reconstruct cash, entry costs, and the "
                    "risk epoch. Restore the matching checkpoint or flatten those "
                    "positions before starting this deployment"
                ),
            )
            return True

        self._positions = {}
        return True

    # 1% — same style as CONSECUTIVE_ERROR_THRESHOLD: an engine constant,
    # not a config.params knob (nothing in this run should reasonably need a
    # different tolerance).
    CASH_RECONCILE_TOLERANCE_PCT = 0.01

    # How far before a queued order's ``not_before`` its venue may stamp the
    # fill and still count it in the switch bar it was sent in: an engine
    # constant, as above, bounding a venue clock behind this one.
    NOT_BEFORE_CLOCK_SKEW = timedelta(seconds=60)

    def _reconcile_cash(self) -> None:
        """Best-effort: alert on cash/broker drift at startup, never
        auto-adjusts local account cash.

        Unlike _reconcile_positions (where the broker's side/quantity is
        unambiguous and a wrong local position is actively dangerous for
        signal generation), "free"/"total" balance semantics vary by
        account mode and don't map cleanly onto this engine's cash concept
        — auto-overwriting risks replacing a good local number with a
        misread one. Detect and alert, let a human decide.

        Duck-typed and best-effort: an unavailable capability or unreadable
        balance is reported but does not halt trading because broker balance
        semantics cannot safely replace the local accounting ledger. A
        BrokerUnavailableError propagates so the caller can count the round,
        and a BrokerSessionLostError so the run ends for a new login.
        """
        if self._executor.simulation:
            return

        adapter = self._executor.get_order_adapter(self._symbols[0])
        if not callable(getattr(adapter, "get_balance", None)):
            logger.warning(
                "Cash reconciliation unavailable for account=%s: "
                "order adapter has no get_balance capability",
                self._account_id,
            )
            return
        try:
            broker_total = float(adapter.get_balance(self._currency)["total"])
        except (BrokerUnavailableError, BrokerSessionLostError):
            raise
        except Exception:
            logger.exception(
                "Cash reconciliation failed for account=%s currency=%s; skipping",
                self._account_id,
                self._currency,
            )
            return
        if not isfinite(broker_total):
            logger.warning(
                "Cash reconciliation returned non-finite total for account=%s; skipping",
                self._account_id,
            )
            return
        # Wallet cash can be negative (contract losses, funding) while equity is not.
        drift_pct = abs(broker_total - self._cash) / max(abs(self._cash), EPSILON)
        if drift_pct <= self.CASH_RECONCILE_TOLERANCE_PCT:
            self._alerts.resolve("reconciliation_drift", subject="cash")
            return
        logger.warning(
            "Cash drift: account=%s local=%.2f broker=%.2f (%s), not auto-adjusted",
            self._account_id,
            self._cash,
            broker_total,
            self._currency,
        )
        self._alerts.fire(
            "reconciliation_drift",
            f"ledger cash {self._cash:,.2f} vs broker balance {broker_total:,.2f} "
            f"{self._currency} ({drift_pct:.2%}); not adjusted, trading continues.",
            subject="cash",
            key=f"cash off {drift_pct:.2%}",
        )

    def _maybe_reconcile_runtime(self) -> None:
        """Periodically compare broker facts without mutating the local ledger.

        Not on a lost broker session: a read failing there would halt an
        account the next process reconciles at startup anyway.
        """
        if (
            self._executor.simulation
            or self._halted
            or self._active_orders
            or self._live_rebalance is not None
            or self._session_lost is not None
        ):
            return
        now = self._utc_now()
        if (
            self._last_reconciliation_at is not None
            and (now - self._last_reconciliation_at).total_seconds()
            < self._reconciliation_interval_seconds
        ):
            return
        # Stamped before the reads so an unavailable round waits a full
        # interval too: rounds map to unverified time and a struggling venue
        # is not polled harder.
        self._last_reconciliation_at = now
        try:
            broker_positions = self._read_broker_positions()
            if self._position_books_match(self._positions, broker_positions):
                self._reconcile_open_orders()
                if not self._halted:
                    self._reconcile_cash()
            else:
                self._halt_live(
                    title="Periodic Position Reconciliation Mismatch",
                    message="Local and broker positions differ for configured symbols",
                )
        except BrokerUnavailableError as exc:
            self._record_reconciliation_unavailable(exc)
            return
        except BrokerSessionLostError:
            # The cycle fails with it and the run ends for a new login, whose
            # startup reconciliation reads afresh.
            raise
        except Exception as exc:
            if self._halted:
                # A halt in this round has alerted already; its error is not
                # a reconciliation failure.
                raise
            logger.exception("Periodic broker reconciliation failed")
            self._halt_live(
                title="Periodic Reconciliation Failed",
                message=str(exc),
            )
        if not self._halted:
            self._resume_unverified = False
            self._reconciliation_unavailable_rounds = 0
            self._record_reconciliation_health(skipped=False)

    def _record_reconciliation_unavailable(self, error: BrokerUnavailableError) -> None:
        rounds = self._reconciliation_unavailable_rounds + 1
        self._reconciliation_unavailable_rounds = rounds
        logger.warning(
            "Periodic broker reconciliation skipped: broker unavailable (%d consecutive)",
            rounds,
            exc_info=error,
        )
        if rounds >= self.RECONCILIATION_UNAVAILABLE_HALT_ROUNDS:
            self._halt_live(
                title="Periodic Reconciliation Unavailable",
                message=f"Broker unavailable for {rounds} consecutive rounds: {error}",
            )
            return
        self._record_reconciliation_health(skipped=True, error=error)

    def _record_reconciliation_health(
        self, *, skipped: bool, error: BrokerUnavailableError | None = None
    ) -> None:
        """Alert on skipped rounds over a window, as market-data fetch health does.

        Unlike that feed diagnostic, a partial window counts, so a pure outage
        alerts before the consecutive halt bound.
        """
        history = self._reconciliation_history
        history.append(skipped)
        skipped_rounds = sum(history)
        if not self._reconciliation_degraded and skipped_rounds >= self.FETCH_HEALTH_ALERT_FAILURES:
            self._reconciliation_degraded = True
            trading = (
                "new decisions wait for an answered round"
                if self._resume_unverified
                else "trading continues"
            )
            self._alerts.fire(
                "reconciliation_skipped",
                f"{skipped_rounds}/{len(history)} recent rounds got no broker answer "
                f"({error}); {trading}, halts after "
                f"{self.RECONCILIATION_UNAVAILABLE_HALT_ROUNDS} in a row.",
                key=f"{skipped_rounds}/{len(history)} checks unanswered",
            )
        elif (
            self._reconciliation_degraded
            and not skipped
            and skipped_rounds <= self.FETCH_HEALTH_RECOVERY_FAILURES
        ):
            self._reconciliation_degraded = False
            logger.info(
                "Periodic broker reconciliation recovered: skipped=%d/%d",
                skipped_rounds,
                len(history),
            )
            self._alerts.resolve("reconciliation_skipped")

    def _halt_live(
        self,
        *,
        title: str,
        message: str,
        order: TrackedOrder | None = None,
        book_differs: bool = False,
        keep_closes_of: frozenset[str] = frozenset(),
    ) -> None:
        """Fail closed and cancel every tracked order that may still execute.

        The halt is written to the halt file and checkpointed before
        cancelling, and each cancel records itself. A failure of any still
        alerts, naming it; a checkpoint or cancel failure then propagates. A
        store outage holds back neither the cancels nor the halt file
        (``_acting_through_store_outage``): a cancel adds no exposure, and the
        file keeps a restart halted until the checkpoint records the halt.

        On an account a flatten has halted or is halting, whose only orders
        are its exits, the exits keep working, as for a manual halt:
        cancelling them would leave their positions open. Only ``order``, the
        one the halt is about, is cancelled, and by the order poll, which
        finishes a cancel without halting again, so an exit that stays
        unresolved does not halt the account every cycle. The exits behind it
        stay queued, unsent, until it ends.

        A halt finding the venue's positions or open orders differ from the
        ledger (``book_differs``) cancels them all, since they were sized from
        that ledger. Any halt drops the exits a flatten still waits to send:
        those are sized only when sent, so they go out only from a book no
        halt has called into question, such as one a restart could not read.
        A halt naming ``keep_closes_of`` keeps their pending closes
        (``_enter_halt``).
        """
        was_halted = self._halted
        keep_exits = (
            not book_differs
            and (self._halted or self._flatten_at is not None)
            and self._has_active_recovery_orders()
        )
        cancelled: tuple[TrackedOrder, ...] = ()
        if keep_exits and order is not None and order in self._active_orders:
            order.cancel_requested = True
            cancelled = (order,)
        dropped, self._pending_flatten = self._pending_flatten, None
        on_disk, disk_note = self._write_halt_file(title, message)
        self._enter_halt(keep_closes_of)
        with self._acting_through_store_outage():
            failure, note = self._persist_halt(
                *cancelled, cancel_on_retry=not keep_exits, on_disk=on_disk
            )
            note = disk_note + note
            if keep_exits:
                others = [tracked for tracked in self._active_orders if tracked not in cancelled]
                unsent = sum(1 for tracked in others if not tracked.placement_attempted)
                prefix = "; cancelling that order only; other" if cancelled else ";"
                note += (
                    f"{prefix} recovery exits: {len(others) - unsent} working, "
                    f"{unsent} queued unsent"
                )
            elif failure is None and not self._executor.simulation:
                failure, cancel_note = self._cancel_for_halt()
                note = cancel_note + note
            if dropped is not None:
                note += f"; the {dropped.title} exits not yet sent are dropped"
            if self._owed_roll_opens:
                # After the cancels, which may book a roll's close and drop its open.
                note += (
                    f"; {', '.join(sorted(self._owed_roll_opens))} left flat by a roll whose "
                    "open has not filled; reset_halt() sends it once a reconciliation round "
                    "matches the book"
                )
            logger.error("%s: %s", title, message)
            self._alert_halt(
                title,
                f"{message}; trading halted{note}.",
                stopped=None if was_halted else self._positions_note(),
            )
            self._record_runtime_event("halted", {"reason": title, "message": message})
            if failure is not None:
                raise failure

    def _alert_halt(self, title: str, detail: str, *, stopped: str | None) -> None:
        """Alert ops to a halt named ``title``; a fresh one (``stopped``) also tells the strategy chat.

        ``title`` makes a later halt a new alert, so a second cause on a
        halted account is pushed too. ``stopped`` says what became of the
        positions, for the lines the strategy chat gets.
        """
        self._alerts.fire("halted", f"{title}: {detail}", content=title, key=title.lower())
        if stopped is not None:
            self._alerts.fire("trading_stopped", stopped, key=title.lower())

    def _positions_note(self) -> str:
        """What became of the positions as a halt leaves them: ``flat`` or ``TXFR1 +1 kept``."""
        summary = self._positions_summary()
        return "flat" if summary == "none" else f"{summary} kept"

    def _positions_summary(self) -> str:
        """Each open position as its symbol and signed quantity, or ``none``."""
        return (
            ", ".join(
                f"{symbol} {format_exact(position.quantity * (1 if position.side == 'long' else -1), signed=True)}"
                for symbol, position in sorted(self._positions.items())
            )
            or "none"
        )

    def _record_runtime_event(
        self,
        event_type: RuntimeEventType,
        detail: Mapping[str, object],
        *,
        symbol: str | None = None,
        ts: datetime | None = None,
    ) -> None:
        """Offer a halt, reset, group failure or margin call once the action it records is done.

        Coming last, a slow sink cannot delay the action; a failing one is
        logged rather than raised, so it neither undoes the action nor hides
        the action's own error. Stamped with the wall clock, not a bar ts:
        several can fall in one bar, and the checkpoint or broker call each
        makes first keeps two from sharing a timestamp, which the table's
        dedupe key would merge. A margin call and the entries it refuses
        pass ``ts``, the bar that decided them, as a backtest records them:
        one call per bar, one skip per refused intent.

        While the checkpoint is failing the event is held and offered once
        one lands, since a sink on the same database would drop it. The hold
        is in memory and shutdown offers or logs it, but a crash before it is
        offered loses it, even when the halt's own checkpoint landed and the
        account restores halted.
        """
        if not self._on_runtime_event:
            return
        self._held_runtime_events.append(
            RuntimeEvent(
                ts=self._utc_now() if ts is None else ts,
                event_type=event_type,
                symbol=symbol,
                detail=detail,
            )
        )
        self._offer_held_runtime_events()

    def _offer_held_runtime_events(self) -> None:
        if self._checkpoint_failing:
            return
        events, self._held_runtime_events = self._held_runtime_events, []
        for event in events:
            try:
                self._on_runtime_event(event)
            except Exception:
                logger.exception("Runtime event %s not recorded", event.event_type)

    def _enter_halt(self, keep_closes_of: frozenset[str] = frozenset()) -> None:
        """Mark the account halted, dropping work and any reset that must not outlive it.

        A halt runs only engine-owned exits and supersedes a margin call;
        ``reset_halt`` restores the call while a reduction is still queued.
        The pending closes of ``keep_closes_of``, contracts whose final bar may
        yet arrive, are kept, each without its group, and still fill
        (``_without_halted_account``).
        """
        self._halted = True
        self._margin_call_active = False
        pending = self._pending_decision
        self._pending_decision = (
            [
                replace(intent, group_id=None)
                for intent in pending
                if intent.action == "close"
                and (intent.symbol or self._symbols[0]) in keep_closes_of
            ]
            if keep_closes_of and not isinstance(pending, PortfolioWeights)
            else []
        )
        self._halt_kept_closes = keep_closes_of if self._pending_decision else frozenset()
        self._pending_resting_since = {
            symbol: since
            for symbol, since in self._pending_resting_since.items()
            if symbol in self._halt_kept_closes
        }
        self._live_rebalance = None
        # Reviewed before any reset, so a leg failing after it starts over.
        self._failed_rebalance_symbols.clear()
        self._entry_fill_unchecked = None
        self._drop_pending_halt_reset()

    def _persist_halt(
        self, *orders: TrackedOrder, cancel_on_retry: bool, on_disk: bool
    ) -> tuple[Exception | None, str]:
        """Checkpoint a halt, or keep it for retry and return a note naming the failure.

        ``cancel_on_retry`` is whether the halt still owes a cancellation: a
        plain halt does, a flatten leaves its recovery exits working.
        ``on_disk`` is whether the halt file holds the halt, which keeps a
        restart halted; without it, the note says what a restart would find.

        Acting through a store outage (``_acting_through_store_outage``), a
        halt whose write fails returns no failure: its work goes on.
        """
        try:
            self._persist_state(*orders)
        except Exception as exc:
            self._halt_unpersisted = True
            self._halt_cancels_pending = cancel_on_retry and not self._executor.simulation
            # The caller re-raises it, which logs the traceback.
            logger.error("Halt checkpoint not written: %s", exc)
            restart = "" if on_disk else ", so a restart now would resume unhalted"
            return exc, f"; halt not persisted ({type(exc).__name__}: {exc}){restart}"
        if self._checkpoint_failing and self._unrecorded:
            error = self._unrecorded[-1]
            self._halt_unpersisted = True
            logger.error("Halt checkpoint not written: %s", error)
            restart = (
                ""
                if on_disk
                else (
                    ", so a restart now would resume trading unhalted from the last "
                    "checkpoint, halting only on a venue position or open order that differs "
                    "from it or on an order without group_id that this halt cancelled"
                )
            )
            return None, f"; not recorded yet ({type(error).__name__}: {error}){restart}"
        return None, ""

    def _write_halt_file(self, title: str, message: str) -> tuple[bool, str]:
        """Write a live halt to the halt file before it acts.

        Returns whether the file holds the halt, and a note naming a failure.
        A failure holds nothing back: the cancels and exits that follow matter
        more, and the checkpoint still records the halt once the store takes it.
        """
        if self._halt_file is None:
            return False, ""
        try:
            write_halt_file(self._halt_file, self._halt_record(title, message))
        except OSError as exc:
            logger.error("Halt file %s not written", self._halt_file, exc_info=exc)
            return False, f"; halt file not written ({type(exc).__name__}: {exc})"
        return True, ""

    def _halt_record(self, title: str, message: str) -> dict[str, str]:
        return {
            "title": title,
            "message": message,
            "run_id": self._run_id,
            "halted_at": self._utc_now().isoformat(),
        }

    def _log_halt_request_write_failures(self) -> None:
        while True:
            try:
                exc = self._halt_request_write_failures.get_nowait()
            except Empty:
                return
            logger.error(
                "Halt file %s not written for a halt request", self._halt_file, exc_info=exc
            )

    def _restore_halt_file(self) -> None:
        """Halt a starting run whose halt file holds a halt its checkpoint does not.

        A halt made during a store outage was written there before it acted,
        but reaches the checkpoint only once the store answers, so the two can
        disagree after a restart; the halt wins. It is checkpointed before any
        order work, and a failed write fails the start, so nothing trades
        before it is recorded.
        """
        assert self._halt_file is not None
        recorded = read_halt_file(self._halt_file)
        if recorded is None or self._halted:
            return
        self._enter_halt()
        self._persist_state()
        logger.error("Halt Restored: %s", recorded)
        self._alert_halt(
            "Halt Restored",
            f"restarted halted on a halt the state store never recorded: {recorded}",
            stopped=self._positions_note(),
        )
        self._record_runtime_event("halted", {"reason": "Halt Restored", "message": recorded})

    def _cancel_for_halt(self) -> tuple[Exception | None, str]:
        """Cancel every tracked order, keeping the cancellation owed until the venue confirms.

        Returns the pass's first failure, if any, and a note naming it and
        every order still tracked: a cancel the venue has not confirmed may
        still fill.
        """
        failure: Exception | None = None
        note = ""
        try:
            self._cancel_active_orders()
        except Exception as exc:
            failure = exc
            note = f"; cancelling tracked orders failed ({type(exc).__name__}: {exc})"
        self._halt_cancels_pending = failure is not None or bool(self._active_orders)
        if self._active_orders:
            note += f"; awaiting cancel confirmation for {self._tracked_orders_summary()}"
        return failure, note

    def _tracked_orders_summary(self) -> str:
        """Each tracked order with the status the venue last reported for it."""
        return ", ".join(
            f"{tracked.request.symbol} order_id={tracked.order_id or 'unassigned'} "
            f"({tracked.status})"
            for tracked in self._active_orders
        )

    def _alert_report_not_applied(
        self, tracked: TrackedOrder, message: str, *, content: str | None = None
    ) -> None:
        self._alerts.fire(
            "order_report_not_applied",
            message,
            symbol=tracked.request.symbol,
            subject=tracked.request.client_order_id,
            content=message if content is None else content,
        )

    def _alert_unapplied(self, exc: ReportNotAppliedError, note: str = "") -> None:
        self._alert_report_not_applied(exc.order, f"{exc}{note}", content=f"{exc.content}{note}")

    def _alert_unapplied_while_halted(self, exc: ReportNotAppliedError) -> None:
        """Alert, without failing the cycle: a halted account does no order work to protect."""
        owed = "; the halt's cancellation stays owed" if exc.order in self._active_orders else ""
        self._alert_unapplied(exc, owed)

    def _retry_halt(self) -> bool:
        """Finish a halt's checkpoint, then its owed cancellation, before any other work.

        A failure of either propagates, so no order work runs on a state the
        store never saw or ahead of the cancellation, and the next cycle tries
        again. Once the cancellation completes, here or before a restart, a
        flatten that waited on it sends its exits. Returns whether it sent the
        cancellation pass, which already polled and cancelled every tracked
        order, or those exits, which already advanced the queue.

        A store outage is the exception: a halt's cancels, and a flatten's
        exits, go on through it (``_acting_through_store_outage``). While the
        halt itself is unrecorded the outage then stops the cycle, so a
        flatten's exits are also advanced here.
        """
        flatten_owns_halt = self._flatten_owns_halt()
        with self._acting_through_store_outage():
            sent = self._retry_halt_work()
            if flatten_owns_halt and self._halt_unpersisted and not sent:
                self._advance_live_orders()
                sent = True
        return sent

    def _flatten_owns_halt(self) -> bool:
        """Whether a halted account's order work is a flatten's: its exits, sent or waiting."""
        return self._halted and (
            self._pending_flatten is not None or self._has_active_recovery_orders()
        )

    def _retry_halt_work(self) -> bool:
        if self._halt_unpersisted:
            self._persist_state()
        if self._halt_unpersisted and not self._checkpoint_failing:
            self._halt_unpersisted = False
            logger.warning("Halt checkpoint persisted")
            failure, note = None, ""
            cancelled = self._halt_cancels_pending
            if cancelled:
                failure, note = self._cancel_for_halt()
            self._alerts.fire(
                "halt_progress",
                f"Halt Persisted: the halt is now recorded; a restart resumes halted{note}.",
            )
            if failure is not None:
                raise failure
            return self._send_pending_flatten() or cancelled
        if self._halt_cancels_pending:
            # Owed while any order is tracked, since a cancel the venue has not
            # confirmed may still fill; the halt alert named what was left.
            self._cancel_active_orders()
            if self._active_orders:
                return True
            self._halt_cancels_pending = False
            logger.warning("Halt cancellation completed")
            pending = self._pending_flatten
            self._alerts.fire(
                "halt_progress",
                "Halt Cancellation Completed: the venue confirmed every cancel the halt owed; "
                "no order is tracked"
                + (f"; the {pending.title} exits go out now." if pending else "."),
            )
            self._send_pending_flatten()
            return True
        return self._send_pending_flatten()

    def _send_pending_flatten(self) -> bool:
        """Send the exits of a flatten that waited on its halt's cancellation, once that is done.

        Returns whether it sent them.
        """
        pending = self._pending_flatten
        if (
            pending is None
            or self._halt_cancels_pending
            or self._active_orders
            # Kept for the process that logs in next, which sends it after
            # startup reconciliation.
            or self._session_lost is not None
        ):
            return False
        self._pending_flatten = None
        self._flatten_account_and_halt(
            self._utc_now(), reason=pending.reason, title=pending.title, detail=pending.detail
        )
        return True

    def _fail_group_or_halt(
        self,
        tracked: TrackedOrder,
        *,
        title: str,
        message: str,
        account_fault: bool = False,
    ) -> bool:
        """Scope one leg's *confirmed* terminal failure to its group when possible.

        Only call this once the broker has given a definite answer for
        `tracked` (report.status in ("cancelled", "rejected"), already
        reflected via _apply_order_report — tracked is no longer in
        _active_orders by the time this runs). Anything short of that —
        ambiguous placement, an unresolved timeout, a cancellation attempt
        that raised — means the broker-side state of `tracked` itself is
        unknown, not just its outcome, and must still fail the whole account
        closed via _halt_live regardless of group_id: scoping an unknown
        state to "cancel the group and keep going" risks silently losing
        track of an order that may still be live at the venue.

        An exit of a flatten that has halted, or is halting, the account is
        recorded as a skipped close, even for an account fault: every other
        exit may still be working, and the account stops trading anyway.
        Otherwise a leg with no group_id halts, having no isolation boundary,
        and so does an account fault, which every later order would repeat.
        A roll's leg halts as ``Roll Incomplete``, naming what the ledger
        holds. A grouped leg's confirmed failure cancels
        only that group's other still-active legs and alerts — unrelated
        groups and independent intents keep executing. A target rebalance
        stops instead, since replanning it would send the same leg again;
        the next bar's decision replans from the book. A leg ending unfilled
        for a symbol whose leg did so on the previous target rebalance, with
        no fill of the symbol since, halts instead: the venue keeps refusing
        it, and replanning would send it on every bar. The group's unsent
        legs left the queue in the write that recorded the failure
        (``_apply_order_report``). The stop holds in memory before its
        checkpoint, which is also retried when that write failed, and alerts
        even when the retry fails, which then raises. Returns True if the
        whole account was halted (caller should stop advancing this tick),
        False otherwise (caller should continue to the next active order).
        """
        request = tracked.request
        if (self._halted or self._flatten_at is not None) and _is_recovery_exit(request):
            position = self._positions.get(request.symbol)
            self._report_skipped_close(
                request.symbol,
                quantity=request.quantity - tracked.filled_quantity,
                held=position.quantity if position is not None else None,
                ts=self._flatten_at or self._utc_now(),
                reason=f"close_{tracked.status}",
                title=f"Close {tracked.status.title()}",
                cause=f"{title}: {message}",
            )
            return False
        if tracked.roll:
            self._halt_roll_incomplete(request, f"{title}: {message}")
            return True
        group_id = request.group_id
        if group_id is None or account_fault:
            self._halt_live(title=title, message=message)
            return True
        rebalance_stopped = self._live_rebalance is not None
        if rebalance_stopped and tracked.filled_quantity <= EPSILON:
            if request.symbol in self._failed_rebalance_symbols:
                self._halt_live(
                    title=title,
                    message=(
                        f"{message}; the {request.symbol} leg failed on the previous target "
                        "rebalance too, with no fill since"
                    ),
                )
                return True
            self._failed_rebalance_symbols.add(request.symbol)
        if rebalance_stopped:
            self._stop_live_rebalance()
        if not self._executor.simulation:
            for sibling in list(self._active_orders):
                if sibling.request.group_id == group_id:
                    self._cancel_tracked_order(sibling)
        failure: Exception | None = None
        if rebalance_stopped or self._checkpoint_failing:
            try:
                self._persist_state()
            except Exception as exc:
                failure = exc
        scope = "the target rebalance stopped" if rebalance_stopped else "other groups unaffected"
        outcome = f"{message}; group {group_id!r} cancelled, {scope}"
        if failure is not None:
            outcome += f"; not recorded yet ({type(failure).__name__}: {failure})"
        logger.error("%s: %s", title, outcome)
        self._alerts.fire(
            "group_failed",
            f"{title}: {outcome}.",
            symbol=request.symbol,
            key=f"{request.symbol} {title.lower()}",
        )
        self._record_runtime_event(
            "group_failed",
            {
                "reason": title,
                "group_id": group_id,
                "client_order_id": request.client_order_id,
                "message": message,
                "rebalance_stopped": rebalance_stopped,
            },
            symbol=request.symbol,
        )
        if failure is not None:
            raise failure
        return False

    def _stop_live_rebalance(self) -> None:
        """End the target rebalance short of its targets, before anything records it.

        No decision on the bar its last leg was planned on replans it, also
        when a write that fails after the stop leaves that bar to be retried.
        A leg the order poll placed since the last bar, as one a failed write
        left queued, goes out on the next bar processed instead, which that
        bar's decision would otherwise send again in the same poll; that bar
        is held too. A leg placed on its own bar that ends before the next
        holds only its own: the next bar's decision replans it.
        """
        assert self._live_rebalance is not None
        self._rebalance_stopped_at = self._live_rebalance.execution_bar_ts
        self._stop_holds_next_bar = self._leg_ahead_of_bar
        self._live_rebalance = None

    def _post_fill_risk_halted(self) -> bool:
        """Halt if an entry fill booked since the last check took the account past a limit.

        Any report can carry a fill, whichever path applied it: a status
        read, or the answer to a timeout's or another engine cancel. Not
        while the account is halted, or a flatten submits its exits: both are
        closing the book already, and a halt here would cancel the exits.
        Returns whether it halted.
        """
        filled, self._entry_fill_unchecked = self._entry_fill_unchecked, None
        if filled is None or self._halted or self._flatten_at is not None:
            return False
        violation = self._post_fill_risk_violation()
        if violation is None:
            return False
        self._halt_live(
            title="Post-fill Risk Breach",
            message=(
                f"{violation}; after {filled.request.symbol} order_id={filled.order_id} "
                f"status={filled.status} "
                f"filled={filled.filled_quantity:.4f}/{filled.request.quantity:.4f}"
            ),
        )
        return True

    def _has_active_recovery_orders(self) -> bool:
        """Whether every tracked order is an engine-owned recovery order."""
        return bool(self._active_orders) and all(
            _is_recovery_exit(tracked.request) for tracked in self._active_orders
        )

    def _apply_manual_halt(self, reason: str) -> bool:
        """Halt for an operator, leaving an already-halted account's exits working.

        A halted account's only live orders are recovery exits closing its
        positions; cancelling them would leave the positions open. Returns
        whether it sent a halt's owed cancellation pass, as ``_retry_halt``.
        """
        if not self._halted:
            self._halt_live(title="Manual Halt", message=reason)
            return False
        if self._halt_unpersisted or self._halt_cancels_pending:
            # Answer with the finished halt, its error, or what it still owes.
            logger.warning("Manual Halt: %s; already halted, not yet finished", reason)
            try:
                cancelled = self._retry_halt()
            except ReportNotAppliedError as exc:
                # A signalled halt gets no other answer: the cycle goes on.
                self._alerts.fire(
                    "halt_progress",
                    f"Manual Halt: {reason}; already halted; cancellation owed: {exc}",
                )
                raise
            if self._halt_cancels_pending:
                message = (
                    f"{reason}; already halted; cancellation owed, "
                    f"{len(self._active_orders)} tracked"
                )
                if self._active_orders:
                    message += f": {self._tracked_orders_summary()}"
                logger.warning("Manual Halt: %s", message)
                self._alerts.fire("halt_progress", f"Manual Halt: {message}")
            return cancelled
        exits = sum(1 for tracked in self._active_orders if _is_recovery_exit(tracked.request))
        message = f"{reason}; already halted; {exits} recovery exits keep working"
        logger.warning("Manual Halt: %s", message)
        self._alerts.fire("halt_progress", f"Manual Halt: {message}")
        return False

    def _initialize_run(self) -> None:
        """Acquire live ownership and reconcile broker facts before polling."""
        restored_flatten = self._pending_flatten
        if not self._executor.simulation:
            if not self._state_store.acquire_lease(self._account_lease_key):
                raise RuntimeError(
                    "another live process already owns execution account "
                    f"({self._execution_identity.summary}); configured "
                    f"account_id={self._account_id!r}"
                )
            self._account_lease_acquired = True
            if not self._state_store.acquire_lease(self._state_key):
                raise RuntimeError(
                    f"another live process already owns state_key={self._state_key!r}"
                )
            self._lease_acquired = True
            self._restore_halt_file()
            # Not persisted: a start decides from the checkpoint, as a new process does.
            self._halt_cancels_pending = False
            restored_halted = self._halted
            restored_orders = bool(self._active_orders)
            try:
                if self._halted and not self._has_active_recovery_orders():
                    self._cancel_active_orders()
                    self._halt_cancels_pending = bool(self._active_orders)
                    # The halt that owed these cancels alerted in the process
                    # that is gone, so this one says how its own pass ended.
                    if self._halt_cancels_pending:
                        self._alerts.fire(
                            "halt_progress",
                            "Halt Cancellation Owed: restarted halted; awaiting cancel "
                            f"confirmation for {self._tracked_orders_summary()}",
                        )
                    elif restored_orders:
                        self._alerts.fire(
                            "halt_progress",
                            "Halt Cancellation Completed: restarted halted; the venue "
                            "confirmed every cancel the halt owed; no order is tracked.",
                        )
                else:
                    self._advance_live_orders(submit_planned=False, restoring=True)
            except Exception as exc:
                self._halt_order_reconciliation(exc, halted=restored_halted)
            halted = self._halted
            try:
                # Even when the tracked orders could not be read: an order
                # placed at the venue while the run was down must still halt it.
                self._reconcile_open_orders()
            except Exception as exc:
                self._halt_order_reconciliation(exc, halted=halted)

        self._reconcile_positions()
        if restored_flatten is not None:
            # The breach alerted in the process that is gone. A startup halt
            # dropped the exits if it could not read or match the book.
            if self._pending_flatten is None:
                outcome = (
                    "its exits are dropped, not sent, since startup reconciliation did not "
                    "confirm the book; after review, reset_halt() and request the flatten"
                )
            elif self._halt_cancels_pending:
                outcome = "its exits go out once the venue confirms the cancels owed"
            else:
                outcome = "its exits go out next cycle"
            self._alerts.fire(
                "halt_progress",
                f"{restored_flatten.title}: restarted halted with "
                f"{', '.join(sorted(self._positions)) or 'no position'} open; {outcome}",
            )
        if not self._executor.simulation:
            self._drop_queued_entries(
                "planned_before_restart",
                "queued before the restart, so decided on bars before it",
            )
        try:
            self._reconcile_cash()
        except BrokerUnavailableError:
            # Startup cash is best-effort; positions and orders gate the start.
            logger.warning("Startup cash reconciliation skipped: broker unavailable", exc_info=True)
        # Startup reconciliation is fail-closed, so it verifies a reset too;
        # simulation has nothing to verify.
        self._resume_unverified = False
        if not self._executor.simulation:
            self._last_reconciliation_at = self._utc_now()

    def _drop_outage_held_entries(self, failed_at: datetime) -> None:
        """Drop the entries a state store outage held back until a newer bar had closed.

        Called by the first poll whose store answers again, before it sends
        anything, with the last time a write failed. That failure held the
        queue back if its next order was due by then and is still unsent.
        The strategy has a newer bar to decide on once one has closed, so
        what a restart would drop is dropped here. An entry whose symbol
        completed no bar since it was queued, by its calendar, still goes
        out. So does every entry the store did not hold back, however long
        it waits: over a closed market, behind an order still working, for a
        contract switch or between slow polls.
        """
        if not self._active_orders or self._queued_at is None:
            # A queue restored from a checkpoint had its entries dropped by the start.
            return
        head = self._active_orders[0]
        if head.placement_attempted or (head.not_before and failed_at < head.not_before):
            return
        now = self._utc_now()
        outdated = set()
        for symbol in {tracked.request.symbol for tracked in self._active_orders}:
            subscription = self._market_data_subscriptions[symbol]
            newer_close = first_close_after(
                self._queued_at,
                subscription.timeframe,
                subscription.calendar_id,
                session_mode=subscription.session_mode,
            )
            if newer_close <= now:
                outdated.add(symbol)
        self._drop_queued_entries(
            "held_by_store_outage",
            "held back by a state store outage until a newer bar had closed",
            symbols=outdated,
        )

    def _drop_queued_entries(
        self, reason: str, why: str, *, symbols: Container[str] | None = None
    ) -> None:
        """Drop the queued entries that have not gone out, for ``reason``.

        They were decided and sized on bars since outdated. The strategy's
        next decision, or a target rebalance's next replan, plans again from
        fresh bars. Exits are never dropped, nor a roll's open, which no
        decision made: dropped, it would leave the strategy flat without
        deciding to be. A group whose entry already went out keeps its other
        entries, which hedge it; any other group keeps only its exits. Given
        ``symbols``, drops only their entries, each with the others of its
        group. The drop is written before it is recorded or alerted; a failed
        write puts the queue back and raises, so the next start or poll drops
        and reports them once.
        """
        legs = [
            tracked
            for tracked in self._active_orders
            if not tracked.placement_attempted
            and not tracked.roll
            and tracked.request.position_effect in ("open", "add")
            and tracked.request.group_id not in self._entered_groups
        ]
        if symbols is not None:
            groups = {leg.request.group_id for leg in legs if leg.request.symbol in symbols}
            groups.discard(None)
            legs = [
                leg
                for leg in legs
                if leg.request.symbol in symbols or leg.request.group_id in groups
            ]
        if not legs:
            return
        queue, unstarted = list(self._active_orders), set(self._unstarted_groups)
        statuses = [leg.status for leg in legs]
        for leg in legs:
            leg.status = "cancelled"
            self._active_orders.remove(leg)
        # A group left with only its exits stays unstarted until one goes out.
        self._unstarted_groups -= {leg.request.group_id for leg in legs} - {
            order.request.group_id for order in self._active_orders
        }
        try:
            self._persist_state(*legs)
        except Exception:
            for leg, status in zip(legs, statuses, strict=True):
                leg.status = status
            self._active_orders, self._unstarted_groups = queue, unstarted
            raise
        summary = ", ".join(
            f"{leg.request.symbol} {leg.request.side} {leg.request.quantity:g} to "
            f"{leg.request.position_effect}"
            for leg in legs
        )
        logger.warning("Dropped queued entries (%s): %s", reason, summary)
        for leg in legs:
            request = leg.request
            self._record_runtime_event(
                "decision_skipped",
                {
                    "reason": reason,
                    "client_order_id": request.client_order_id,
                    "group_id": request.group_id,
                    "position_effect": request.position_effect,
                    "quantity": request.quantity,
                },
                symbol=request.symbol,
            )
        self._alerts.fire(
            "decision_skipped",
            f"{summary} not submitted: {why}; the next decision plans again from fresh bars.",
            key="queued entry dropped",
        )

    def _halt_order_reconciliation(self, error: Exception, *, halted: bool) -> None:
        """Halt for a startup order reconciliation that raised ``error``.

        ``halted`` is whether the account was halted before that step: a halt
        during it has alerted already, so its error propagates instead.
        """
        if self._halted and not halted:
            raise error
        logger.error("Broker order reconciliation failed", exc_info=error)
        self._halt_live(title="Order Reconciliation Failed", message=str(error))

    def _release_lease(self) -> None:
        if self._lease_acquired:
            self._state_store.release_lease(self._state_key)
            self._lease_acquired = False
        if self._account_lease_acquired:
            self._state_store.release_lease(self._account_lease_key)
            self._account_lease_acquired = False

    def run(self, max_iterations: int | None = None) -> None:
        """Start the polling loop. Blocks until stopped or max_iterations reached."""
        self._drain_wake()
        # Made while no run owned the account, so not after a review of this one.
        if self._drain_halt_reset_requests():
            logger.warning("Dropped a halt reset request made before run()")
        self._running = True
        self._closed = False
        self._setup_signal_handlers()
        try:
            with self._cycle_lock:
                self._initialize_run()
            if self._on_ready:
                self._on_ready(self._run_id)
        except BaseException:
            self._running = False
            with self._cycle_lock:
                self._close()
            # After the account is released and outside the lock: the wait
            # for unsent notifications must not hold either.
            self._alerts.close()
            raise
        iteration = 0

        logger.info(
            "LiveTrader started: symbols=%s, timeframe=%s, poll=%ss",
            self._symbols,
            self._timeframe,
            self._poll_seconds,
        )
        started = f"run {self._run_id} on {', '.join(self._symbols)} {self._timeframe}"
        if self._decide_at is not None and self._decision_calendar is not None:
            started += ", decides at " + decision_clock_text(
                self._decide_at, self._decision_calendar, self._utc_now().date()
            )
        self._alerts.fire("run_started", started)

        shutdown_reason = "normal"
        stopped_cleanly = False
        try:
            while self._running:
                with self._cycle_lock:
                    cycle_started_at = self._utc_now()
                    cycle_started = perf_counter()
                    self._cycle_fetch_seconds = {}
                    self._cycle_strategy_seconds = 0.0
                    self._cycle_order_seconds = 0.0
                    try:
                        self._poll_cycle()
                        self._consecutive_errors = 0
                        self._unclassified_cycle_errors = 0
                        self._alerts.resolve("poll_failing")
                    except Exception as exc:
                        self._consecutive_errors += 1
                        logger.exception(
                            "Error in poll cycle (%d consecutive), will retry next interval",
                            self._consecutive_errors,
                        )
                        self._note_order_session_lost(exc)
                        self._answer_poll_error(exc)
                    finally:
                        self._finish_cycle_diagnostics(cycle_started_at, cycle_started)
                    self._exit_on_session_lost()
                    self._send_summary_if_due()

                iteration += 1
                if max_iterations is not None and iteration >= max_iterations:
                    logger.info("Reached max_iterations=%d, stopping", max_iterations)
                    break

                if self._running:
                    diagnostics = self._last_cycle_diagnostics
                    cycle_seconds = diagnostics.cycle_seconds if diagnostics else 0.0
                    delay = self._poll_seconds - cycle_seconds
                    if self._decide_at is not None:
                        now = self._utc_now()
                        delay = min(delay, (self._next_poll_at(now) - now).total_seconds())
                    self._sleep(max(0.0, delay))
            stopped_cleanly = True
        except BrokerSessionLostError as exc:
            shutdown_reason = "broker session lost"
            logger.critical("LiveTrader stopped: the broker session is gone", exc_info=True)
            self._alerts.fire(
                "broker_session_lost",
                f"{exc}. {self._session_lost_exit_note}"
                "Exiting so the process supervisor restarts the run.",
                content="exiting",
                key="restarting the run",
            )
            raise
        except Exception as exc:
            shutdown_reason = "unhandled exception"
            logger.exception("LiveTrader crashed")
            self._alerts.fire(
                "run_crashed",
                f"{type(exc).__name__}: {exc}; positions kept: {self._positions_summary()}.",
                key=f"{type(exc).__name__} {exc}",
            )
        finally:
            # Under the lock, so an operator call waiting on the last cycle
            # finds the run closed instead of acting after the lease is gone.
            with self._cycle_lock:
                try:
                    self._alerts.fire("run_stopped", f"run {self._run_id}: {shutdown_reason}")
                finally:
                    self._close()
            # After the account is released and outside the lock: the wait
            # for unsent notifications must not hold either.
            self._alerts.close()
            logger.info("LiveTrader stopped (reason: %s)", shutdown_reason)
            if stopped_cleanly:
                self._record_stop()

    def _record_stop(self) -> None:
        """Tell the sink the run ended on purpose; after the lease is released."""
        if self._on_stop is None:
            return
        try:
            self._on_stop(self._run_id)
        except Exception:
            logger.exception("Recording the clean stop of run %s failed", self._run_id)

    def _answer_poll_error(self, error: Exception) -> None:
        """Alert a cycle failing again and again, halting once its error is not an outage.

        The next cycle retries either way. An outage clears on its own, so it
        only alerts. Any other error may be a defect every cycle repeats, such
        as a decision that preflight refuses, so it halts with the error as
        the reason. A halted account has nothing more to stop.
        """
        if self._halted:
            self._unclassified_cycle_errors = 0
        elif not _is_outage(error):
            self._unclassified_cycle_errors += 1
            if self._unclassified_cycle_errors >= self.CONSECUTIVE_ERROR_THRESHOLD:
                self._unclassified_cycle_errors = 0
                try:
                    self._halt_live(
                        title="Persistent Poll Error",
                        message=(
                            f"{self._consecutive_errors} poll cycles in a row failed, the last "
                            f"{type(error).__name__}: {error}"
                        ),
                    )
                except Exception:
                    # Its alert named the failure, and the next cycle retries it.
                    logger.exception("Persistent Poll Error halt not finished")
                return
        # Every failing cycle from the threshold on, so the alert repeats on
        # its schedule and its resolution counts every cycle.
        if self._consecutive_errors >= self.CONSECUTIVE_ERROR_THRESHOLD:
            self._alerts.fire(
                "poll_failing",
                f"{self._consecutive_errors} cycles in a row failed, the last "
                f"{type(error).__name__}: {error}",
                key=f"{self._consecutive_errors} cycles in a row",
            )

    def _send_summary_if_due(self) -> None:
        """Push the weekly summary once due, then start the next window.

        The equity window lives in the checkpoint, so a restart keeps it;
        trade counts and realized P&L are the process's own.
        """
        if not self._alerts.summary_due():
            return
        equity = self._prev_equity
        try:
            self._alerts.send_summary(
                SummarySnapshot(
                    positions={
                        symbol: position.quantity if position.side == "long" else -position.quantity
                        for symbol, position in sorted(self._positions.items())
                    },
                    equity=equity,
                )
            )
        except Exception:
            # A summary must not cost a cycle.
            logger.exception("Weekly summary not sent")
        self._status_window_equity = equity
        self._status_period_count = 0

    def _close(self) -> None:
        """Refuse further operator calls and release the account; hold the cycle lock."""
        self._closed = True
        dropped = self._drain_halt_requests()
        self._log_halt_request_write_failures()
        if dropped:
            # os.path.exists, unlike Path.exists before Python 3.14, never
            # raises, so a volume error cannot skip releasing the account.
            if self._halt_file is not None and os.path.exists(self._halt_file):
                logger.warning(
                    "Halt requests not applied before shutdown; the halt file keeps the "
                    "next start halted: %s",
                    "; ".join(dropped),
                )
            else:
                logger.warning("Dropped halt requests at shutdown: %s", "; ".join(dropped))
        if self._drain_halt_reset_requests():
            logger.warning("Dropped a halt reset request at shutdown")
        self._offer_held_runtime_events()
        if self._held_runtime_events:
            logger.warning(
                "Dropped runtime events at shutdown, the checkpoint still failing: %s",
                "; ".join(
                    f"{event.event_type} at {event.ts.isoformat()}"
                    for event in self._held_runtime_events
                ),
            )
        if self._pending_position_events:
            try:
                self._flush_pending_position_events()
            except Exception:
                logger.exception("Flushing position events at shutdown failed")
        if self._pending_position_events:
            logger.error(
                "%s, the sink still refusing them: %s",
                "Dropped position events at shutdown"
                if self._executor.simulation
                # Its checkpoint has held each since the fill was booked.
                else "Position events kept for the next start",
                "; ".join(
                    f"sequence {sequence} ({event.symbol} {event.event_type} at "
                    f"{event.ts.isoformat()})"
                    for event, sequence in self._pending_position_events
                ),
            )
        self._release_lease()

    def _require_running(self) -> None:
        if self._closed:
            raise RuntimeError("trader is not running: run() has shut down")
        # Without the leases another process may own the account: acting here
        # would write its checkpoint, cancel its orders and alert, while that
        # process trades on unchanged.
        if not self._executor.simulation and not (
            self._lease_acquired and self._account_lease_acquired
        ):
            raise RuntimeError("trader is not running: run() has not taken the account leases")

    def stop(self) -> None:
        """Signal the runner to stop after the current cycle."""
        self._running = False
        self._wake.put(None)

    def _wait_for_next_cycle(self, seconds: float) -> None:
        """Sleep until the next cycle is due or a stop or halt request wakes it."""
        try:
            self._wake.get(timeout=seconds)
        except Empty:
            return
        # The next cycle answers every request made so far.
        self._drain_wake()

    def _drain_wake(self) -> None:
        while True:
            try:
                self._wake.get_nowait()
            except Empty:
                return

    @property
    def last_cycle_diagnostics(self) -> CycleDiagnostics | None:
        """Return measured latency for the latest poll cycle."""
        return self._last_cycle_diagnostics

    @property
    def warmup_ready(self) -> bool:
        """Whether every required symbol has enough usable feature history.

        An optional subscription cannot hold the run at the gate: the strategy
        declared it can proceed without that input.
        """
        return not self._replay_backlog_exhausted and all(
            self._warmup_gap(symbol, self._ohlcv_cache.get(symbol)) is None
            for symbol in self._symbols
            if symbol not in self._optional_symbols
        )

    @property
    def ohlcv_audit_degraded(self) -> bool:
        """Whether audit rows are being dropped because delivery cannot catch up.

        Terminal for the audit trail, not for trading: the dropped identities
        are recorded individually and the bars are re-fetchable.
        """
        return self._ohlcv_audit_degraded

    @property
    def position_event_delivery_degraded(self) -> bool:
        """Whether position event delivery is failing, set at the first refusal.

        Clears after ``POSITION_EVENT_RECOVERY_CYCLES`` clean poll cycles. What
        was dropped meanwhile is in ``dropped_position_event_sequences``.
        """
        return self._position_event_delivery_degraded

    @property
    def dropped_position_event_sequences(self) -> tuple[int, ...]:
        """Every position event sequence this process dropped undelivered, oldest first.

        The backfill list when the runtime-event sink shares the store that
        refused the events and could not record the drops either.
        """
        return tuple(self._dropped_position_event_sequences)

    @property
    def order_ledger_degraded(self) -> bool:
        """Whether the state store refused an order row, which was dropped.

        Stays set for the process: the ledger has a gap until the row named in
        its runtime event is restored.
        """
        return self._order_ledger_degraded

    @property
    def run_id(self) -> str:
        """Stable id used by callbacks and persisted runtime facts."""
        return self._run_id

    def halt(self, reason: str = "operator requested halt") -> None:
        """Fail closed until an operator calls ``reset_halt``.

        Safe from any thread. The halt is recorded before waiting for the
        cycle in progress, then applied once that cycle ends, raising any
        error to the caller. A cycle that starts first, or never ends,
        applies it itself at its start, so a slow or hung cycle cannot lose it.
        Raises unless ``run`` holds the account: in live mode until it has
        taken its leases (a call made while it takes them waits), and once it
        has shut down. Refused before the leases, the halt stays queued, and
        the first cycle of ``run`` applies it, as it does ``request_halt``.
        """
        reason = _validated_reason(reason, "halt")
        if not self._closed:
            self._halt_requests.put(reason)
        with self._cycle_lock:
            try:
                self._require_running()
            except RuntimeError as exc:
                if self._closed:
                    # Shut down while this call waited: nothing may apply it now.
                    self._drain_halt_requests()
                    raise
                # Only this process's loop applies the queue, once it holds the
                # leases; dropping the halt could lose one made as run() starts.
                raise RuntimeError(
                    f"{exc}; the halt stays queued for the first cycle of run()"
                ) from None
            self._order_pass += 1
            self._run_requested_halt()

    def request_halt(self, reason: str = "operator requested halt") -> None:
        """Ask the polling loop to halt as ``halt`` does, without waiting.

        Safe from any thread and from a signal handler: it records the
        request, in live mode in the halt file too unless that already holds a
        halt, and wakes a sleeping loop, taking no lock and logging nothing.
        The loop applies it first thing in its next cycle, before any order
        work or a pending flatten; a cycle already running finishes first. A
        live restart before then comes up halted from the halt file; in sim a
        restart drops a pending one.
        """
        reason = _validated_reason(reason, "halt")
        # Queued before the file is checked: a reset removing the file in
        # between writes it back for a request it finds queued.
        self._halt_requests.put(reason)
        if self._halt_file is not None:
            try:
                # A halt already there may be one the store missed, such as a
                # flatten's; its record says what a restart must review. The
                # check is inside the try: before Python 3.14, Path.exists
                # raises on errors such as EACCES or EIO.
                if not self._halt_file.exists():
                    write_halt_file(self._halt_file, self._halt_record("Manual Halt", reason))
            except OSError as exc:
                self._halt_request_write_failures.put(exc)
        self._wake.put(None)

    def request_halt_reset(self) -> None:
        """Ask the polling loop to ``reset_halt``, without waiting.

        Safe from any thread and from a signal handler: it only records the
        request and wakes a sleeping loop. The loop applies it early in its
        next cycle, before any order work, and alerts the outcome, since no
        caller waits for an error. Any halt applied while it is pending drops
        it, and a halt requested as it applies lands right after it, so a
        reset never undoes a later halt. An account that is not halted is left
        alone. A restart drops a pending one.
        """
        self._halt_reset_requests.put(None)
        self._wake.put(None)

    def request_flatten(self, reason: str = "operator requested flatten") -> None:
        """Ask the polling loop to close every position and halt, as a drawdown breach does.

        Safe from any thread: it only records the request. The loop acts on it
        at the start of its next cycle, before strategy evaluation, after
        cancelling any working order. A halted account refuses it, and the
        request is not persisted, so a restart drops a pending one.
        """
        reason = _validated_reason(reason, "flatten")
        with self._flatten_request_lock:
            self._flatten_request_sequence += 1
            self._flatten_request = (self._flatten_request_sequence, reason)

    def halt_reset_readiness(self) -> HaltResetReadiness:
        """Whether ``reset_halt`` would be allowed, and why not.

        A query, never a mutation: health tooling and an operator should be
        able to see the blocking reason without provoking an exception to
        obtain it. Remaining halted is always safe; being unable to find out
        why is not. Safe from any thread; it waits for the cycle in progress,
        and raises unless ``run`` holds the account, as ``halt`` does, rather
        than answer for a checkpoint another process may be changing.

        Every open position needs a mark that is both present and current.
        Presence alone would let a reset revalue the book on a price a dead
        feed last produced days ago; freshness reuses the same
        per-subscription evaluator the runtime uses for market data, so a
        closed market is not mistaken for a stalled one.
        """
        with self._cycle_lock:
            self._require_running()
            return halt_recovery.evaluate_reset_readiness(
                halt_persisted=not self._halt_unpersisted,
                active_orders=self._active_orders,
                positions=self._positions,
                last_prices=self._last_prices,
                last_bar_ts=self._last_bar_ts,
                subscriptions=self._market_data_subscriptions,
                now=self._utc_now(),
                staleness_grace=self._staleness_grace,
                ended_contracts=self._ended_contracts(),
            )

    def _ended_contracts(self) -> list[str]:
        """Simulation: the dated contracts held after they certainly stopped trading."""
        if not self._executor.simulation:
            return []
        ended = []
        for symbol in sorted(self._positions):
            if self._held_contract_month(symbol) is None:
                continue
            listed = self._listed_last_trade(symbol)
            if (
                listed is not None
                and self._ended_by_listing(symbol, listed, self._ohlcv_cache.get(symbol))
                is not None
            ):
                ended.append(symbol)
        return ended

    def reset_halt(self) -> None:
        """Start a new risk epoch after operator review.

        Fails closed with the structured reason from ``halt_reset_readiness``
        rather than an unhandled valuation error, and records the refusal so
        an operator can see it after the fact. Safe from any thread, waiting
        for the cycle in progress as ``halt`` does; a halt request still
        pending then applies on the next cycle. Raises unless ``run`` holds
        the account, as ``halt`` does. In live mode it is the only thing that
        removes the halt file.
        """
        with self._cycle_lock:
            readiness = self.halt_reset_readiness()
            if not readiness.ready:
                halt_recovery.refuse_reset(
                    readiness,
                    on_runtime_event=self._on_runtime_event,
                    utc_now=self._utc_now,
                )
            if self._halt_file is not None:
                # Before anything changes, so a failure refuses the reset. The
                # checkpoint holds the halt by now, so a restart stays halted.
                self._halt_file.unlink(missing_ok=True)
                # A halt requested before the removal relied on the file it
                # removed, and applies only after this reset: a restart in
                # between must still come up halted, so a failed write refuses
                # the reset as a failed removal does.
                pending = self._drain_halt_requests()
                for requested in pending:
                    self._halt_requests.put(requested)
                if pending:
                    write_halt_file(
                        self._halt_file, self._halt_record("Manual Halt", "; ".join(pending))
                    )
            equity, _ = self._calc_account_snapshot()
            was_halted = self._halted
            if was_halted:
                # The operator may have touched the account while halted:
                # compare it with the broker on the next cycle, before any new
                # decision.
                self._last_reconciliation_at = None
                self._resume_unverified = True
            self._halted = False
            self._halt_kept_closes = frozenset()
            # A halt that queued no exits of its own leaves a margin call's
            # reductions queued: the account is still in that call.
            self._margin_call_active = any(
                position.pending_market_exit_reason == REASON_LIQUIDATION
                for position in self._positions.values()
            )
            # A reset needs every tracked order resolved: nothing is left to
            # cancel, and a flatten still waiting is the operator's to request again.
            self._halt_cancels_pending = False
            self._pending_flatten = None
            # A new risk epoch starts a fresh unverified window.
            self._reconciliation_unavailable_rounds = 0
            self._reconciliation_history.clear()
            self._reconciliation_degraded = False
            self._skipped_close_alerts.clear()
            self._unfunded_entry_alerts.clear()
            self._equity_peak = equity
            self._prev_equity = equity
            self._prev_equity_ts = self._prev_equity_base = None
            self._prev_equity_traded_notional = 0.0
            self._status_window_equity = equity
            if was_halted:
                # Announced before the checkpoint: the reset already applies.
                self._alerts.resolve("halted")
                self._alerts.resolve("trading_stopped")
                self._alerts.resolve("reconciliation_skipped")
                self._alerts.fire(
                    "trading_resumed",
                    "halt reset by an operator; "
                    + (
                        "the broker is reconciled before any new decision."
                        if not self._executor.simulation
                        else "the next decision trades as usual."
                    ),
                )
            detail = {"was_halted": was_halted, "equity": equity}
            try:
                self._persist_state()
            except Exception:
                # The reset already applied in memory, so it is recorded too.
                self._record_runtime_event("halt_reset", {**detail, "persisted": False})
                raise
            self._record_runtime_event("halt_reset", {**detail, "persisted": True})

    def pause_entries(self, reason: str = "operator paused entries") -> None:
        """Stop submitting orders that open or add to a position, until ``resume_entries``.

        Live mode only, since it gates broker submission. It takes the cycle
        lock, as ``halt`` does, so it never lands mid-submission, and raises
        unless ``run`` holds the account, as ``halt`` does. A successful call
        alerts unless the same pause is already announced, so one whose first
        write failed is still announced once a repeat lands. Behavior: the
        runbook's Pausing entries.
        """
        reason = _validated_reason(reason, "pause")
        if self._executor.simulation:
            raise RuntimeError("pause_entries gates broker order submission; it needs live mode")
        with self._cycle_lock:
            self._require_running()
            self._entries_paused = True
            self._persist_state()
            logger.warning("Entries paused: %s", reason)
            self._alerts.fire(
                "entries_paused",
                f"{reason}; orders that open or add are dropped, exits keep working.",
                content=reason,
                key=reason,
            )

    def resume_entries(self) -> None:
        """Let orders that open or add go out again after ``pause_entries``.

        Raises unless ``run`` holds the account, as ``halt`` does.
        """
        with self._cycle_lock:
            self._require_running()
            if not self._entries_paused:
                return
            self._entries_paused = False
            try:
                self._persist_state()
            except Exception:
                # Fail closed in memory, whatever the store kept.
                self._entries_paused = True
                raise
            logger.warning("Entries resumed")
            self._alerts.resolve("entries_paused")

    def _setup_signal_handlers(self) -> None:
        """Map SIGTERM/SIGINT to shutdown, SIGUSR1 to a halt request, SIGUSR2 to a reset request."""

        def _handler(signum: int, frame: types.FrameType | None) -> None:
            logger.info("Received signal %d, shutting down gracefully", signum)
            self.stop()

        # Both run on the loop thread, possibly mid-cycle: record, never apply.
        def _halt_handler(signum: int, frame: types.FrameType | None) -> None:
            self.request_halt("SIGUSR1 operator halt")

        def _halt_reset_handler(signum: int, frame: types.FrameType | None) -> None:
            self.request_halt_reset()

        signal.signal(signal.SIGTERM, _handler)
        signal.signal(signal.SIGINT, _handler)
        if hasattr(signal, "SIGUSR1"):  # POSIX only, like SIGUSR2
            signal.signal(signal.SIGUSR1, _halt_handler)
            signal.signal(signal.SIGUSR2, _halt_reset_handler)

    def _poll_cycle(self) -> None:
        """Run one poll cycle, then raise a state store outage it held.

        A store outage fails the writes of order work and of the audit queue,
        not the risk checks on what that work read and booked: an order can
        rest through the whole outage. So the cycle holds the outage until
        those checks have run and then fails, before any decision.

        A simulation whose cycle raises returns to its last checkpoint, one
        the store failed included, so the next cycle retries what a restart
        would. Live must not: its orders went out.
        """
        self._held_store_outage = None
        if self._executor.simulation:
            self._last_checkpoint = self._snapshot_state()
        try:
            self._run_poll_cycle()
        except Exception:
            if self._last_checkpoint is not None:
                self._load_state(self._last_checkpoint)
            raise
        if self._held_store_outage is not None:
            raise self._held_store_outage

    def _hold_store_outage(self, error: Exception) -> None:
        """Hold a state store outage for ``_poll_cycle`` to raise; raise anything else."""
        if not _is_outage(error, (StateStoreUnavailableError,)):
            raise error
        if self._held_store_outage is None:
            self._held_store_outage = error

    def _run_poll_cycle(self) -> None:
        """Process completed market-data events without live catch-up orders."""
        self._order_pass += 1
        # An order that ended once its answers applied again resolves; one
        # that ended in the pass an answer failed was alerted as such.
        tracked_ids = {tracked.request.client_order_id for tracked in self._active_orders}
        self._alerts.retain("order_report_not_applied", tracked_ids)
        self._report_failed_pass = {
            client_order_id: failed_in
            for client_order_id, failed_in in self._report_failed_pass.items()
            if client_order_id in tracked_ids
        }
        # An order's end resolves its stuck alert; this drops one whose end
        # was not recorded, as in a store outage.
        self._alerts.retain("order_stuck", tracked_ids)
        # A halt's cancel pass that meets an answer it cannot apply alerts
        # instead of failing the cycle, so reconciliation still runs. A
        # requested halt has already alerted it, naming the order.
        try:
            cancelled = self._run_requested_halt()
        except ReportNotAppliedError:
            logger.exception("Requested halt left its cancellation owed")
            cancelled = True
        try:
            # An owed halt cancellation has already polled and cancelled every
            # tracked order once this cycle; advancing would repeat the head's.
            cancelled = cancelled or self._retry_halt()
        except ReportNotAppliedError as exc:
            self._alert_unapplied_while_halted(exc)
            cancelled = True
        finally:
            # After the retry, so a failing reset cannot skip a halt's owed
            # work; even after a failed one, so a reset is answered in the
            # first cycle after it arrives and never held: refused while the
            # halt's checkpoint is still unwritten, applied once this retry
            # has written it.
            if self._run_requested_halt_reset():
                # A halt requested while the reset applied still wins this cycle.
                cancelled = self._run_requested_halt() or cancelled
        # Order work that hit a store outage may have left ledger rows and
        # fills behind, with no later order work to carry them, and a decided
        # bar's checkpoint has only the next bar to carry it.
        if self._unpersisted_orders or self._checkpoint_failing:
            try:
                self._persist_state()
            except Exception as exc:
                self._hold_store_outage(exc)
        self._publish_checkpointed_results()
        # After the halt retry, which may land the checkpoint they wait on,
        # and never ahead of a requested halt.
        self._offer_held_runtime_events()
        self._flush_pending_position_events(count_attempt=True)
        # A requested flatten drops the queue itself, and nothing goes ahead of it.
        if (
            self._store_failed_at is not None
            and self._held_store_outage is None
            and not self._flatten_cancels_this_cycle()
        ):
            try:
                self._drop_outage_held_entries(self._store_failed_at)
                self._store_failed_at = None
            except Exception as exc:
                self._hold_store_outage(exc)
        if not self._executor.simulation and self._active_orders and not cancelled:
            try:
                if self._flatten_owns_halt():
                    with self._acting_through_store_outage():
                        self._advance_live_orders()
                else:
                    # In an outage, read and book but place nothing: its write would fail.
                    self._advance_live_orders(submit_planned=self._held_store_outage is None)
            except Exception as exc:
                self._hold_store_outage(exc)
        if self._held_store_outage is not None:
            # A fill booked before its write failed skipped this check.
            self._post_fill_risk_halted()
        try:
            with self._acting_through_store_outage():
                self._run_requested_flatten()
        except Exception as exc:
            self._hold_store_outage(exc)
        if self._held_store_outage is None:
            try:
                self._queue_due_rolls()
            except Exception as exc:
                self._hold_store_outage(exc)
        # Retry unacknowledged audit rows every cycle, not only when a new bar
        # arrives: a stalled feed would otherwise leave them queued
        # indefinitely while the database recovers.
        self._flush_pending_ohlcv()
        self._maybe_reconcile_runtime()
        fetch_results = self._fetch_runtime_frames()
        # Before any early return: a contract that stopped trading is
        # judged even when its source errs or returns nothing.
        self._check_ended_contracts(
            {symbol: result.frame for symbol, result in fetch_results.items()}
        )
        self._alert_rolls_skipped_while_halted()
        if any(result.outcome != "success" for result in fetch_results.values()):
            if not self.warmup_ready:
                self._report_incomplete_warmup()
            if (
                self._decide_at is not None
                and not self._executor.simulation
                and self._held_store_outage is None
            ):
                # No bar came in to decide on, but a time live has missed is
                # skipped and alerted now, not once the feed answers again.
                self._pass_over_missed_decision_times()
            return
        if self._on_heartbeat:
            self._on_heartbeat(self._run_id)
        if not self.warmup_ready:
            self._report_incomplete_warmup()
            return
        if self._reported_warmup_reasons:
            logger.info(
                "Live warmup ready: required=%d usable=%s",
                self._warmup_periods,
                {symbol: len(self._ohlcv_cache.get(symbol, ())) for symbol in self._symbols},
            )
            for symbol in self._reported_warmup_reasons:
                self._alerts.resolve("warmup_incomplete", symbol=symbol)
            self._reported_warmup_reasons.clear()

        if self._auxiliary_subscriptions:
            self._refresh_auxiliary_cache()
        if self._session_lost is not None:
            # Decisions would go out on a session the fetcher has given up on.
            return

        frames: dict[str, pd.DataFrame] = {}
        for symbol, result in fetch_results.items():
            df = result.frame
            if df is None or df.empty:
                continue
            if result.stale:
                logger.warning("Skipping stale frame for %s at %s", symbol, df["ts"].iloc[-1])
                continue
            # warmup_ready does not wait on an optional symbol, so an optional
            # one can still be short of history here. Omitting it is what
            # "stepped over" has to mean: a strategy handed one bar would
            # compute indicators over one bar.
            if self._warmup_gap(symbol, self._ohlcv_cache.get(symbol)) is not None:
                logger.info("Omitting under-warmed optional market data: %s", symbol)
                continue
            frames[symbol] = df

        # Report before the active-order gate below, so an outage that starts
        # or clears while an order rests is still announced once; only the hold
        # itself waits for that gate.
        data_not_ready = self._report_data_readiness(sorted(set(self._symbols) - set(frames)))

        # Keep heartbeat, cache, and staleness monitoring alive while a broker
        # order is resting. Strategy evaluation remains serialized behind the
        # active order so a later bar cannot create a conflicting order queue,
        # after a reset behind a periodic round that answered and matched, and
        # behind a store outage the order work met, whose rows are unwritten.
        if self._held_store_outage is not None or (
            not self._executor.simulation
            and (self._active_orders or self._halted or self._resume_unverified)
        ):
            # The drawdown breaker is not held with them. A requested flatten
            # owns the working orders and closes the book itself. A simulation
            # checks each bar once the store is back, as a backtest does.
            if not (
                self._executor.simulation
                or self._halted
                or self._resume_unverified
                or self._flatten_cancels_this_cycle()
            ):
                self._check_drawdown_while_orders_work(frames)
            return

        # A required subscription with no usable observation blocks evaluation
        # rather than letting the strategy silently decide on a partial view.
        # Reconciliation, order monitoring and heartbeat above stay running.
        # A decision time past its grace still fires, on the data at hand.
        if data_not_ready:
            if self._decide_at is not None:
                self._fire_decision_times()
            return

        # Each symbol's bars past its watermark, oldest first.
        candidates: dict[str, list[datetime]] = {}
        skipped_by_symbol: dict[str, int] = {}
        for symbol, frame in frames.items():
            watermark = self._last_bar_ts.get(symbol)
            candidate_rows = (
                frame.iloc[[-1]] if watermark is None else frame.loc[frame["ts"] > watermark]
            )
            if not self._executor.simulation and len(candidate_rows) > 1:
                skipped_by_symbol[symbol] = len(candidate_rows) - 1
                candidate_rows = candidate_rows.iloc[[-1]]
            for raw_ts in candidate_rows["ts"]:
                timestamp = pd.Timestamp(raw_ts)
                if timestamp.tzinfo is None:
                    raise ValueError(f"{symbol} completed bar timestamp must be timezone-aware")
                candidates.setdefault(symbol, []).append(timestamp.to_pydatetime().astimezone(UTC))

        if skipped_by_symbol:
            summary = ", ".join(
                f"{symbol}={count}" for symbol, count in sorted(skipped_by_symbol.items())
            )
            logger.warning("Skipped superseded live bars: %s", summary)
            self._alerts.fire(
                "catch_up_bars",
                f"skipped older uncommitted bars ({summary}); only the latest are tradable.",
            )

        # Events in decision order, each with its symbols' bar starts, oldest
        # first. On one grid an event is the bars of one start, keyed by it.
        events: dict[datetime, dict[str, list[datetime]]] = {}
        if self._events_by_availability:
            events = self._availability_events(frames, candidates)
        else:
            for symbol, starts in candidates.items():
                for start in starts:
                    events.setdefault(start, {})[symbol] = [start]
        held_from = self._held_cohort(frames, events)
        for cycle_ts in sorted(events):
            if held_from is not None and cycle_ts >= held_from:
                break

            bar_starts: dict[str, list[datetime]] | None = None
            if self._events_by_availability:
                bar_starts = events[cycle_ts]
                advanced_symbols = [symbol for symbol in self._symbols if symbol in bar_starts]
                event_frames = {symbol: frames[symbol] for symbol in advanced_symbols}
            else:
                event_frames = {}
                advanced_symbols = []
                event_symbols = set(events[cycle_ts])
                # Sim decides a bar again with a same-start bar that arrived
                # after it, as a backtest decides them once, but only while no
                # later bar has executed: that bar acted on the earlier
                # decision, which deciding again could no longer replace.
                if self._executor.simulation and not self._book_past(cycle_ts):
                    event_symbols.update(
                        symbol
                        for symbol, frame in frames.items()
                        if bool(
                            (pd.to_datetime(frame["ts"], utc=True) == pd.Timestamp(cycle_ts)).any()
                        )
                    )
                for symbol in sorted(event_symbols):
                    frame = frames[symbol]
                    event_frames[symbol] = frame
                    if cycle_ts > self._last_bar_ts.get(
                        symbol,
                        datetime.min.replace(tzinfo=UTC),
                    ):
                        advanced_symbols.append(symbol)

            if not advanced_symbols:
                continue
            if self._decide_at is not None:
                # A decision time this bar starts at or after decides first,
                # on the bars before it, as in a backtest.
                self._fire_decision_times(before=cycle_ts)
            logger.info(
                "New market-data event: ts=%s symbols=%s",
                cycle_ts,
                sorted(event_frames),
            )
            if self._batch_feature_fn is None:
                committed_feature_as_of = self._process_cycle(
                    event_frames, cycle_ts, bar_starts=bar_starts
                )
            else:
                committed_feature_as_of = self._process_cycle(
                    frames,
                    cycle_ts,
                    active_symbols=tuple(event_frames),
                    bar_starts=bar_starts,
                )
                if committed_feature_as_of is None:
                    continue

            # A decided bar's cycle moved them already, to the same place. A
            # bar that ended undecided is passed over here.
            self._advance_watermarks(
                cycle_ts,
                {
                    symbol: cycle_ts if bar_starts is None else bar_starts[symbol][-1]
                    for symbol in advanced_symbols
                },
                committed_feature_as_of,
            )
            self._persist_state()
            # A contract whose final bar this event processed halts before the
            # next event trades on, in a catch-up as on any poll.
            self._check_ended_contracts(frames)
        if self._decide_at is not None:
            self._fire_decision_times()
        self._trim_runtime_caches()

    def _advance_watermarks(
        self, event: datetime, bar_ts: Mapping[str, datetime], feature_as_of: datetime | None
    ) -> None:
        """Move the event and feature frontiers together past a decided event.

        Each symbol's watermark orders its own bars. A bar can still be
        decided after a later event when its source delivered past the hold;
        it is decided, not refused.
        """
        for symbol, start in bar_ts.items():
            self._last_bar_ts[symbol] = max(start, self._last_bar_ts.get(symbol, start))
        self._last_cycle_ts = max(event, self._last_cycle_ts or event)
        if feature_as_of is not None:
            self._last_feature_as_of = max(feature_as_of, self._last_feature_as_of or feature_as_of)
        if self._decide_at is not None and self._last_trigger_at is None:
            # A new run fires no decision time before its first event.
            self._last_trigger_at = event

    def _availability_events(
        self,
        frames: Mapping[str, pd.DataFrame],
        candidates: Mapping[str, Sequence[datetime]],
    ) -> dict[datetime, dict[str, list[datetime]]]:
        """Group the candidate bars by the instant they became available.

        Off one bar grid a bar that starts later can complete first, so an
        event is the bars available at one instant, as in a backtest. A bar
        counts as available no earlier than its symbol's previous bar, so
        each symbol's bars stay in start order and a late bar holds only its
        own symbol.
        """
        events: dict[datetime, dict[str, list[datetime]]] = {}
        delayed: dict[str, pd.Timedelta] = {}
        for symbol, starts in candidates.items():
            frame = frames[symbol]
            available = pd.to_datetime(frame[AVAILABLE_AT_COLUMN], utc=True)
            counted = dict(
                zip(
                    pd.to_datetime(frame["ts"], utc=True),
                    zip(available, available.cummax(), strict=True),
                    strict=True,
                )
            )
            for start in starts:
                own, at = counted[pd.Timestamp(start)]
                if at > own:
                    delayed[symbol] = max(delayed.get(symbol, pd.Timedelta(0)), at - own)
                events.setdefault(at.to_pydatetime(), {}).setdefault(symbol, []).append(start)
        if delayed:
            logger.warning(
                "Bars decided after their available_at because an earlier bar of the same "
                "symbol is available later; check them for a mis-stamped available_at: %s",
                ", ".join(f"{symbol} by up to {delayed[symbol]}" for symbol in sorted(delayed)),
            )
        return events

    def _held_cohort(
        self,
        frames: Mapping[str, pd.DataFrame],
        events: Mapping[datetime, Mapping[str, Sequence[datetime]]],
    ) -> datetime | None:
        """The first event to hold back for a required symbol due it too (``COHORT_HOLD``).

        A symbol is due the event when the bar after its newest one is
        available by the event's own availability: by the ``available_at`` its
        source declares for that bar (``market_data_available_at``), or else by
        its completion floor. A market that is shut then, or a source that
        publishes later, does not hold the rest; the hold only absorbs the
        jitter of a bar arriving after it is available. Nothing is held when
        the next poll comes after the following bar closes: live then keeps
        only each symbol's newest bar and would skip the held one.
        """
        now = self._utc_now()
        next_poll = self._next_poll_at(now)
        available = {
            symbol: frame.set_index("ts")[AVAILABLE_AT_COLUMN] for symbol, frame in frames.items()
        }

        def next_close(symbol: str, after: pd.Timestamp) -> pd.Timestamp | None:
            subscription = self._market_data_subscriptions[symbol]
            try:
                return pd.Timestamp(
                    next_expected_close(
                        after.to_pydatetime(),
                        timeframe=subscription.timeframe,
                        calendar_id=subscription.calendar_id,
                        session_mode=subscription.session_mode,
                    )
                )
            except ValueError:  # outside the calendar: nothing to wait for
                return None

        def next_available(symbol: str, after: pd.Timestamp) -> pd.Timestamp | None:
            due_close = next_close(symbol, after)
            if due_close is None:
                return None
            subscription = self._market_data_subscriptions[symbol]
            try:
                due_start = period_start(
                    due_close - pd.Timedelta(1, unit="ns"),
                    subscription.timeframe,
                    subscription.calendar_id,
                    session_mode=subscription.session_mode,
                )
            except ValueError:  # no calendar geometry: the close is all there is
                return due_close
            return self._expected_available_at(symbol, due_start)

        for event_ts in sorted(events):
            released = events[event_ts]
            event = pd.Timestamp(event_ts)
            # Off one grid the event is its bars' availability; on one, their
            # start, and the hold runs from the first of them to be available.
            event_available = (
                event
                if self._events_by_availability
                else min(available[symbol][event] for symbol in released)
            )
            if now >= event_available + self.COHORT_HOLD:
                continue
            following = [
                close
                for symbol, starts in released.items()
                if (close := next_close(symbol, pd.Timestamp(starts[-1]))) is not None
            ]
            if not following or next_poll >= min(following):
                continue
            late = []
            for symbol in frames:
                newest = pd.Timestamp(frames[symbol]["ts"].iloc[-1])
                if symbol in self._optional_symbols or symbol in released:
                    continue
                # A symbol whose newest bar is in this event or a later one is not late.
                if (
                    available[symbol].max() >= event
                    if self._events_by_availability
                    else newest >= event
                ):
                    continue
                due = next_available(symbol, newest)
                if due is not None and due <= event_available:
                    late.append(symbol)
            if late:
                logger.info(
                    "Holding the %s bar of %s until %s have it or %s",
                    event_ts,
                    sorted(released),
                    sorted(late),
                    event_available + self.COHORT_HOLD,
                )
                return event_ts
        return None

    def _next_poll_at(self, now: datetime) -> datetime:
        """When the poll after one starting at ``now`` starts.

        ``poll_seconds`` later, or sooner at the wake target of the next
        decision time. Past that target the poll retries every
        ``DECISION_RETRY_SECONDS`` while the time can still fire on a bar
        that arrives: not once the grace after it has passed, nor while the
        run cannot decide (``_decisions_blocked``).
        """
        next_check = now + timedelta(seconds=self._poll_seconds)
        if self._decide_at is None or self._last_trigger_at is None:
            return next_check
        upcoming = self._decision_times(self._last_trigger_at, next_check)
        if not upcoming:
            return next_check
        decision = upcoming[0]
        wake = self._decision_wake(decision)
        if wake > now:
            return min(next_check, wake)
        grace = self._staleness_grace(self._primary_subscriptions[0])
        if now >= decision.at + grace or self._decisions_blocked():
            return next_check
        return min(next_check, now + timedelta(seconds=self.DECISION_RETRY_SECONDS))

    def _decisions_blocked(self) -> bool:
        """Whether the run cannot decide now, whatever bar arrives: halted,
        its broker session or a required feed failing, its store failing,
        warming up, or, live, behind working orders, a rebalance or an
        unverified resume."""
        return (
            self._halted
            or self._session_lost is not None
            or self._checkpoint_failing
            or not self.warmup_ready
            or any(
                self._market_data_fetch_failures.get(symbol)
                for symbol in self._symbols
                if symbol not in self._optional_symbols
            )
            or (
                not self._executor.simulation
                and bool(
                    self._active_orders
                    or self._resume_unverified
                    or self._live_rebalance is not None
                )
            )
        )

    def _decision_times(
        self, after: datetime, until: datetime, *, refuse_invalid: bool = False
    ) -> list[_DecisionTime]:
        """The ``decide_at`` times in ``(after, until]``, oldest first.

        Each is checked as before the run starts (``decision_time_problem``),
        rather than moved to a nearby bar: with ``refuse_invalid`` a time the
        feed cannot decide at raises; otherwise it is skipped, alerted once.
        """
        assert self._decide_at is not None and self._decision_calendar is not None
        calendar_id = self._decision_calendar
        subscription = self._primary_subscriptions[0]
        times: list[_DecisionTime] = []
        for at in decision_times(
            self._decide_at,
            (after - timedelta(days=1)).date(),
            (until + timedelta(days=1)).date(),
            calendar_id,
        ):
            if not after < at <= until:
                continue
            problem = decision_time_problem(
                at, subscription.timeframe, calendar_id, session_mode=subscription.session_mode
            )
            if problem is not None:
                message = (
                    f"execution.decide_at gives {at.isoformat()}, which {calendar_id} "
                    f"{subscription.timeframe} bars cannot decide at: {problem}"
                )
                if refuse_invalid:
                    raise ValueError(message)
                self._skip_invalid_decision_time(at.to_pydatetime(), message)
                continue
            bar_start = decision_bar_start(
                at, subscription.timeframe, calendar_id, session_mode=subscription.session_mode
            )
            times.append(_DecisionTime(at.to_pydatetime(), bar_start.to_pydatetime()))
        return times

    def _skip_invalid_decision_time(self, at: datetime, message: str) -> None:
        """Alert, once, a decision time past the startup check that the feed
        cannot decide at; the run goes on without it."""
        if at in self._invalid_decision_times:
            return
        self._invalid_decision_times.add(at)
        logger.error("%s; that time is skipped", message)
        self._record_runtime_event(
            "decision_skipped",
            {"reason": "decision_time_invalid", "decision_at": at.isoformat()},
            ts=at,
        )
        self._alerts.fire(
            "decision_skipped",
            f"{message}. That time is skipped; the run goes on.",
            key="decision time invalid",
        )

    def _decision_wake(self, decision: _DecisionTime) -> datetime:
        """When a decision time is first due: once it has passed and its
        decision bar is expected available (``_expected_available_at``)."""
        available = max(
            self._expected_available_at(symbol, pd.Timestamp(decision.bar_start))
            for symbol in self._symbols
        )
        return max(decision.at, available.to_pydatetime())

    def _decision_session_close(self, at: datetime) -> datetime:
        """The close of the session of the decision time ``at``."""
        assert self._decision_calendar is not None
        _, close = session_bounds(
            session_label(at, self._decision_calendar),
            self._decision_calendar,
            session_mode=self._primary_subscriptions[0].session_mode,
        )
        return close.to_pydatetime()

    def _fire_decision_times(self, *, before: datetime | None = None) -> None:
        """Call the strategy at each ``decide_at`` time now due, oldest first; each fires once.

        A time is due once it has passed and its decision bar is processed,
        or, with ``before``, when a bar starting at or after it is about to
        be: the decision bar then had no trades. With neither by the
        staleness grace past its wake target (``_decision_wake``), it fires
        on the data at hand with an alert. Live sends no late order: a time
        it reaches more than the grace after it, or once its session has
        closed, is passed over, with an alert.
        """
        if self._last_trigger_at is None:
            return
        now = self._utc_now()
        grace = self._staleness_grace(self._primary_subscriptions[0])
        due = self._decision_times(self._last_trigger_at, now if before is None else before)
        if not self._executor.simulation:
            due = self._pass_over_decision_times(due, grace, now)
        for decision in due:
            processed = (
                self._last_cycle_ts is not None and self._last_cycle_ts >= decision.bar_start
            )
            late = before is None and not processed
            if late and now < self._decision_wake(decision) + grace:
                return
            if not self._decide_at_time(decision, late=late):
                return

    def _pass_over_missed_decision_times(self) -> None:
        """Live, on a poll that brought no bars: pass over the times
        ``_fire_decision_times`` would pass over once a fetch goes through."""
        if self._last_trigger_at is None:
            return
        now = self._utc_now()
        grace = self._staleness_grace(self._primary_subscriptions[0])
        self._pass_over_decision_times(self._decision_times(self._last_trigger_at, now), grace, now)

    def _pass_over_decision_times(
        self, due: list[_DecisionTime], grace: timedelta, now: datetime
    ) -> list[_DecisionTime]:
        """Live: record the times of ``due`` reached too late as skipped, sending
        nothing, and return the rest.

        Too late is more than ``grace`` after the time, or once its session
        has closed. Alerted before the checkpoint, so a store outage cannot
        lose the alert of a time the run has already passed over.
        """
        # Each later time has a later grace and session close, so the missed
        # ones lead.
        missed = [
            decision
            for decision in due
            if now > decision.at + grace or now >= self._decision_session_close(decision.at)
        ]
        if not missed:
            return due
        self._last_trigger_at = missed[-1].at
        logger.warning(
            "Decision times passed over, reached more than %s after each or after its "
            "session closed: %s",
            grace,
            [decision.at.isoformat() for decision in missed],
        )
        for decision in missed:
            closed = now >= self._decision_session_close(decision.at)
            self._record_runtime_event(
                "decision_skipped",
                {
                    "reason": "decision_session_closed" if closed else "decision_time_missed",
                    "decision_at": decision.at.isoformat(),
                },
                ts=decision.at,
            )
        first, last = missed[0].at, missed[-1].at
        times = (
            self._alerts.format_time(first)
            if first == last
            else f"{len(missed)} from {self._alerts.format_time(first)} to "
            f"{self._alerts.format_time(last)}"
        )
        self._alerts.fire(
            "decision_skipped",
            f"decision time {times} was reached more than {grace} after it or after its "
            "session closed; no late order is sent, and the next decision time decides "
            "as usual.",
            key="decision time missed",
        )
        self._persist_state()
        return due[len(missed) :]

    def _decide_at_time(self, decision: _DecisionTime, *, late: bool) -> bool:
        """Call the strategy at one decision time on the newest bars before it.

        It reads the newest cached bar starting at or before the decision
        bar: the decision bar itself when it has arrived, whether or not the
        loop processed it, else an earlier bar and an empty ``ctx.bar``. In
        sim that bar's event is the last processed, so the strategy decides
        as a backtest's call after that event does. Live sends the orders at
        once, each priced on its symbol's last close by the decision time,
        with the switches of the bar they fill on, the one after the decision
        bar (``_live_switches``), as a decision on a bar does. Returns False
        while live orders, a live rebalance or a roll's owed open hold
        decisions, so the time waits.
        """
        primary_symbol = self._symbols[0]
        if self._halted:
            # A halted account decides nothing; the time passes, as in a backtest.
            self._last_trigger_at = decision.at
            self._persist_state()
            return True
        if not self._executor.simulation and (
            self._live_rebalance is not None or self._active_orders or self._owed_roll_opens
        ):
            return False
        # Before the strategy is called: an unanswered lookup fails the cycle,
        # and the time is decided on the next poll.
        # decide_at puts every symbol on one calendar, so all share the decision bar.
        switches = (
            {}
            if self._executor.simulation
            else self._live_switches(dict.fromkeys(self._symbols, decision.bar_start))
        )
        self._resolve_switch_contracts(switches)
        now = self._utc_now()
        if late:
            logger.warning(
                "The %s bar the %s decision reads has not arrived; deciding on the data at hand",
                decision.bar_start,
                decision.at,
            )
            self._alerts.fire(
                "decision_bar_missing",
                f"the {self._alerts.format_time(decision.bar_start)} bar the "
                f"{self._alerts.format_time(decision.at)} decision reads had not arrived by "
                "its staleness grace; decided on the data at hand.",
                key="decided without its bar",
            )
        self._cancel_decisions_past_session(
            decision.at if self._executor.simulation else now, primary_symbol=primary_symbol
        )

        # Each usable symbol's history up to its newest bar by the decision time.
        histories: dict[str, pd.DataFrame] = {}
        for symbol in self._symbols:
            frame = self._ohlcv_cache.get(symbol)
            # An optional symbol still warming up is stepped over, as a bar's
            # decision steps over it.
            if frame is None or (
                symbol in self._optional_symbols and self._warmup_gap(symbol, frame) is not None
            ):
                continue
            starts = pd.to_datetime(frame["ts"], utc=True)
            before = starts[starts <= pd.Timestamp(decision.bar_start)]
            if before.empty:
                continue
            history = self._history_at(frame, before.iloc[-1].to_pydatetime())
            assert history is not None
            histories[symbol] = history
        if not histories:
            raise ValueError(
                f"no bar at or before {decision.bar_start}, which the {decision.at} decision "
                "reads, is cached"
            )
        event = max(pd.Timestamp(history.index[-1]) for history in histories.values())
        event = event.to_pydatetime()
        event_symbols = [
            symbol
            for symbol, history in histories.items()
            if pd.Timestamp(history.index[-1]) == pd.Timestamp(event)
        ]
        bar_ts = dict.fromkeys(event_symbols, event)
        frames = {symbol: self._ohlcv_cache[symbol] for symbol in histories}
        # When the event's decision is made, as _process_cycle has it.
        decided_at = max(
            (
                pd.Timestamp(value).to_pydatetime()
                for symbol in event_symbols
                if (value := histories[symbol].iloc[-1].get(AVAILABLE_AT_COLUMN)) is not None
                and not pd.isna(value)
            ),
            default=None,
        )
        if self._last_feature_as_of is not None:
            decided_at = max(at for at in (decided_at, self._last_feature_as_of) if at is not None)
        features = {
            symbol: histories[symbol].drop(columns=[AVAILABLE_AT_COLUMN], errors="ignore")
            for symbol in event_symbols
        }
        market_data: MarketDataView | None = None
        if self._batch_feature_fn is not None:
            feature_batch, evaluated = self._evaluate_batch_features(
                frames, tuple(event_symbols), event, bar_ts=bar_ts, as_of=None
            )
            decided_at = feature_batch.as_of
            market_data = feature_batch.market_data
        else:
            evaluated = self._evaluate_feature_fn(features, bar_ts, event)
            if self._auxiliary_subscriptions:
                market_data = self._build_feature_batch(
                    frames, tuple(event_symbols), event, bar_ts=bar_ts
                ).market_data
        reads_bar = event == decision.bar_start
        bars = {symbol: bar for symbol, (bar, _) in evaluated.items()} if reads_bar else {}

        intent = self._decide(
            ts=decision.bar_start,
            bars=bars,
            # A processed event has counted its bars into periods_held; a
            # backtest decides before counting them.
            counted=frozenset(
                symbol for symbol in event_symbols if self._last_bar_ts.get(symbol) == event
            ),
            decision_at=decision.at,
            market_data=market_data,
            exit_before_roll=self._exit_before_roll(bar_ts),
            latest_bar_starts=self._terms_times(),
            primary_symbol=primary_symbol,
        )
        self._last_trigger_at = decision.at
        if self._executor.simulation:
            self._replace_resting_intents(intent, event, primary_symbol=primary_symbol)
            self._pending_decision = merge_pending_decisions(
                self._pending_decision, intent, primary_symbol=primary_symbol
            )
            # It fills on the first bar starting at or after the decision time.
            fills_from = decision.at if decided_at is None else max(decision.at, decided_at)
            self._record_decision(intent, event, fills_from, primary_symbol=primary_symbol)
            self._record_trigger(intent, decision.at, primary_symbol=primary_symbol)
        else:
            # Each symbol's last close by the decision time prices its order,
            # so none waits for a bar that would close after the time.
            raw_bars = {
                symbol: self._raw_bar(
                    symbol,
                    history.drop(columns=[AVAILABLE_AT_COLUMN], errors="ignore"),
                    history.index[-1],
                )
                for symbol, history in histories.items()
            }
            ready, waiting = partition_pending_decision(
                intent, raw_bars, self._positions, primary_symbol=primary_symbol
            )
            self._pending_decision = merge_pending_decisions(
                self._pending_decision, waiting, primary_symbol=primary_symbol
            )
            self._record_trigger(waiting, decision.at, primary_symbol=primary_symbol)
            if ready:
                self._execute_live_decision(
                    ready,
                    raw_bars,
                    decision.bar_start,
                    lagged_adv_by_symbol={
                        symbol: adv
                        for symbol, history in histories.items()
                        if (adv := self._lagged_adv(symbol, history)) is not None
                    },
                    switches=switches,
                )
        self._persist_state()
        return True

    def _record_trigger(
        self, decision: StrategyDecision, at: datetime, *, primary_symbol: str
    ) -> None:
        """Note the decision time a pending decision was made at, whose session's
        close cancels it (``_cancel_decisions_past_session``)."""
        if not decision:
            return
        if isinstance(decision, PortfolioWeights):
            self._pending_trigger_at = dict.fromkeys(self._symbols, at)
            return
        for intent in decision:
            self._pending_trigger_at[intent.symbol or primary_symbol] = at

    def _forget_triggers(self, executed: StrategyDecision, *, primary_symbol: str) -> None:
        """Drop the decision time of intents that reached the executor: one left
        resting lasts as its time in force says, as in a backtest."""
        if not self._pending_trigger_at or not executed:
            return
        if isinstance(executed, PortfolioWeights):
            self._pending_trigger_at = {}
            return
        for intent in executed:
            self._pending_trigger_at.pop(intent.symbol or primary_symbol, None)

    def _cancel_decisions_past_session(self, ts: datetime, *, primary_symbol: str) -> None:
        """Cancel the pending ``decide_at`` intents whose session closed by ``ts``.

        One that has not reached the executor by the first bar starting at
        its decision time's session close never fills in a later session, at
        an unrelated price. Each is recorded, and the run alerts.
        """
        if not self._pending_trigger_at:
            return
        pending = self._pending_decision
        pending_symbols = (
            set(self._symbols)
            if isinstance(pending, PortfolioWeights)
            else {intent.symbol or primary_symbol for intent in pending}
        )
        closes = {
            at: self._decision_session_close(at) for at in set(self._pending_trigger_at.values())
        }
        closed = {
            symbol: at
            for symbol, at in self._pending_trigger_at.items()
            if symbol in pending_symbols and ts >= closes[at]
        }
        if not closed:
            return
        self._pending_decision = (
            []
            if isinstance(pending, PortfolioWeights)
            else [intent for intent in pending if (intent.symbol or primary_symbol) not in closed]
        )
        self._prune_pending_submissions(primary_symbol=primary_symbol)
        for symbol, at in sorted(closed.items()):
            logger.warning(
                "Decision made at %s for %s cancelled: no tradable bar before its session "
                "closed at %s",
                at,
                symbol,
                closes[at],
            )
            self._record_runtime_event(
                "decision_skipped",
                {"reason": "decision_session_closed", "decision_at": at.isoformat()},
                symbol=symbol,
                ts=ts,
            )
        at = max(closed.values())
        self._alerts.fire(
            "decision_skipped",
            f"the {self._alerts.format_time(at)} decision for {', '.join(sorted(closed))} found "
            f"no tradable bar before its session closed at "
            f"{self._alerts.format_time(closes[at])}; cancelled, not carried into the next session.",
            key="no bar before the session closed",
        )

    def _fetch_with_cache(self, symbol: str) -> pd.DataFrame | None:
        """Fetch OHLCV and keep a complete, deduplicated rolling cache."""
        try:
            return self._fetch_with_cache_unchecked(symbol)
        except Exception:
            logger.exception("Failed to fetch %s", symbol)
            return self._ohlcv_cache.get(symbol)

    def _fetch_with_cache_unchecked(
        self,
        symbol: str,
        *,
        audit_sink: list[_OhlcvAuditRow] | None = None,
        correction_sink: list[_OhlcvAuditRow] | None = None,
    ) -> pd.DataFrame | None:
        """Fetch and cache one symbol, propagating failures to the poll coordinator."""
        cached = self._ohlcv_cache.get(symbol)
        if cached is not None and not cached.empty:
            # Restored and test-injected legacy caches may predate row-version
            # metadata. Normalize them before comparing history fingerprints.
            cached = self._normalize_runtime_rows(symbol, cached)
        first_fill = cached is None or cached.empty
        if symbol in self._replay_backlog_exhausted:
            return cached
        gap = self._warmup_gap(symbol, cached)
        if gap is not None and symbol not in self._replay_holes:
            merged = cached
            all_request_sizes = self._warmup_request_sizes(symbol, gap)
            request_sizes = all_request_sizes

            def merge_fetched(
                base: pd.DataFrame | None,
                fetched: pd.DataFrame,
            ) -> pd.DataFrame | None:
                fetched = self._eligible_runtime_rows(symbol, fetched)
                if fetched.empty:
                    return base
                validate_ohlcv_values(fetched, context=f"{symbol} runtime data")
                return self._merge_runtime_rows(
                    symbol,
                    base,
                    fetched,
                    audit_sink=audit_sink,
                    correction_sink=correction_sink,
                    first_fill=first_fill,
                )

            try:
                backoff = self._warmup_exhausted.get(symbol)
                if (
                    backoff is None
                    and self._warmup_requested_periods.get(symbol) == all_request_sizes[-1]
                ):
                    # A prior largest-rung response added history but did not
                    # close the gap. Re-probe that bound directly; exhaustion
                    # is only established when this rung itself plateaus.
                    request_sizes = [all_request_sizes[-1]]
                if backoff is not None:
                    request_sizes = []
                    # Newly closed bars are the ordinary increment, not history
                    # the largest request uncovered. Fetching them first keeps
                    # the cache fresh between re-probes and keeps them from
                    # counting as re-probe progress. The request widens until
                    # it reaches the cached head: warmup counts rows, so bars a
                    # failed or late poll missed would otherwise let a window
                    # with a hole turn ready.
                    head = None if merged is None or merged.empty else merged["ts"].iloc[-1]
                    recent, reaches_head = self._fetch_back_to(symbol, head, stop_when_short=False)
                    # Merge only the widest response, and only if it bridges
                    # the hole or fills the window alone: merging a narrower
                    # one first would move the head past a hole that a failed
                    # wider request then leaves behind.
                    if reaches_head or len(recent) >= self._warmup_periods:
                        merged = merge_fetched(merged, recent)
                    polls_left, interval = backoff
                    if self._warmup_gap(symbol, merged) is None:
                        self._warmup_exhausted.pop(symbol)
                    elif polls_left > 1:
                        self._warmup_exhausted[symbol] = (polls_left - 1, interval)
                    else:
                        before = self._history_fingerprint(merged)
                        # Back off before walking, so a walk that fails
                        # (rate limit, a page error) is not retried every poll.
                        interval = min(2 * interval, self.WARMUP_REPROBE_MAX_INTERVAL_POLLS)
                        self._warmup_exhausted[symbol] = (interval, interval)
                        merged = merge_fetched(
                            merged,
                            self._fetch_history(symbol, all_request_sizes[-1]),
                        )
                        if self._warmup_gap(symbol, merged) is None:
                            self._warmup_exhausted.pop(symbol)
                        elif self._found_older_history(before, merged):
                            # A backfill may still be filling in: probe again
                            # next poll.
                            self._warmup_exhausted[symbol] = (1, 1)

                walking = request_sizes is all_request_sizes
                index = 0
                while index < len(request_sizes):
                    requested_periods = request_sizes[index]
                    index += 1
                    attempt = all_request_sizes.index(requested_periods) + 1
                    self._warmup_requested_periods[symbol] = requested_periods
                    self._warmup_fetch_attempts[symbol] = attempt
                    before = self._history_fingerprint(merged)
                    merged = merge_fetched(merged, self._fetch_history(symbol, requested_periods))
                    gap = self._warmup_gap(symbol, merged)
                    if gap is None:
                        break
                    if walking:
                        # A full window that does not reach back to a sim's
                        # watermark walks on past 4x.
                        all_request_sizes = request_sizes = self._warmup_request_sizes(symbol, gap)
                    # Only the largest request's plateau shows the source has
                    # nothing older: one that spans whole days or a calendar
                    # window may repeat a narrower one before it widens.
                    if requested_periods == all_request_sizes[-1] and not (
                        self._found_older_history(before, merged)
                    ):
                        # Treat the plateau as an interval-1 re-probe, so the
                        # next waits two polls.
                        self._warmup_exhausted[symbol] = (2, 2)
                        break
            except Exception:
                self._store_runtime_cache(symbol, merged)
                raise
        else:
            if symbol in self._replay_holes:
                polls_left, interval = self._warmup_exhausted.get(symbol, (1, 1))
                if polls_left > 1:
                    self._warmup_exhausted[symbol] = (polls_left - 1, interval)
                    return cached
                # Back off before probing, so a probe that fails is not
                # retried every poll.
                interval = min(2 * interval, self.WARMUP_REPROBE_MAX_INTERVAL_POLLS)
                self._warmup_exhausted[symbol] = (interval, interval)
            else:
                self._warmup_exhausted.pop(symbol, None)
            # Bars that closed while a poll failed, or that a source held back
            # and released together, sit between the head and the newest
            # bars; the cache would carry the hole unseen.
            head = None if cached is None or cached.empty else cached["ts"].iloc[-1]
            replays = self._executor.simulation and self._last_bar_ts.get(symbol) is not None
            if replays and head is not None:
                # A sim replays every bar after its watermark, so it widens
                # past a short answer too, until the answer reaches the bar
                # the calendar expects after the head: across a market
                # closure, a source answering in whole days or a calendar
                # window starts there.
                head = self._next_bar_start(symbol, head)
            new_df, reaches_head = self._fetch_back_to(symbol, head, stop_when_short=not replays)
            if new_df.empty:
                return cached
            validate_ohlcv_values(new_df, context=f"{symbol} runtime data")
            if replays and not reaches_head and len(new_df) <= self.SIM_REPLAY_MAX_BARS:
                # Within its replay reach the source holds nothing back to the
                # head. The cache keeps every bar it holds, and the symbol
                # waits, as for a warmup its source cannot fill, until a
                # re-probe bridges the hole. An answer past the replay bound
                # is merged instead, so that bound stops the sim.
                if symbol not in self._replay_holes:
                    self._replay_holes.add(symbol)
                    # As after a plateau of the largest warmup request.
                    self._warmup_exhausted[symbol] = (2, 2)
                return cached
            merged = self._merge_runtime_rows(
                symbol,
                cached,
                new_df,
                audit_sink=audit_sink,
                correction_sink=correction_sink,
                first_fill=first_fill,
            )
            # Only a merged answer closes the hole: one the merge refuses keeps
            # the symbol waiting, its re-probe backed off.
            self._replay_holes.discard(symbol)
            self._warmup_exhausted.pop(symbol, None)

        return self._store_runtime_cache(symbol, merged)

    def _fetch_back_to(
        self, symbol: str, head: object, *, stop_when_short: bool
    ) -> tuple[pd.DataFrame, bool]:
        """The newest completed bars, asked for in a widening request until
        they reach back to ``head`` or ``_replay_reach``; and whether they
        reach it.

        ``stop_when_short`` stops widening once the source answers with fewer
        bars than asked, past a dropped forming bar: a count-based source then
        has nothing older. A live poll runs every cycle, so it stops there;
        warmup and a sim's poll do not, because a source that serves intraday
        requests in whole days reaches past a market closure only with a wider
        one, and a sim replays every bar it would skip.
        """
        largest = self._replay_reach(symbol)
        # Some adapters count a dropped forming bar in the limit, so three rows
        # reach back to the head after one new bar.
        limit = 3
        while True:
            fetched = self._fetchers[symbol](symbol, self._timeframe, limit, drop_incomplete=True)
            recent = self._eligible_runtime_rows(symbol, fetched)
            reaches_head = head is None or recent.empty or recent["ts"].iloc[0] <= head
            short = stop_when_short and len(fetched) < limit - 1
            if reaches_head or short or limit >= largest:
                return recent, reaches_head
            limit = min(2 * limit, largest)

    def _next_bar_start(self, symbol: str, ts: pd.Timestamp) -> pd.Timestamp:
        """Start of the bar the calendar expects after the one starting at
        ``ts``, or ``ts`` where it cannot say, such as in the extended hours a
        regular-hours calendar does not describe."""
        subscription = self._market_data_subscriptions[symbol]
        if not bucket_geometry_is_known(
            calendar_id=subscription.calendar_id, session_mode=subscription.session_mode
        ):
            return ts
        try:
            close = next_expected_close(
                ts.to_pydatetime(),
                timeframe=subscription.timeframe,
                calendar_id=subscription.calendar_id,
                session_mode=subscription.session_mode,
            )
            return period_start(
                pd.Timestamp(close) - pd.Timedelta(1, unit="ns"),
                subscription.timeframe,
                subscription.calendar_id,
                session_mode=subscription.session_mode,
            )
        except ValueError:  # outside the calendar
            return ts

    def _store_runtime_cache(
        self,
        symbol: str,
        merged: pd.DataFrame | None,
    ) -> pd.DataFrame | None:
        """Persist one causal cache window, retaining pending simulation replay rows."""
        if merged is None or merged.empty:
            return merged
        watermark = self._last_bar_ts.get(symbol)
        queued_rows = (
            int((pd.to_datetime(merged["ts"], utc=True) > watermark).sum())
            if self._executor.simulation and watermark is not None
            else 0
        )
        if queued_rows > self.SIM_REPLAY_MAX_BARS:
            self._replay_backlog_exhausted[symbol] = (queued_rows, self.SIM_REPLAY_MAX_BARS)
            logger.error(
                "Shadow replay backlog exceeded for %s: queued=%d max_replay=%d; "
                "fetching and strategy evaluation are disabled until restart/resynchronization",
                symbol,
                queued_rows,
                self.SIM_REPLAY_MAX_BARS,
            )
            return self._ohlcv_cache.get(symbol)
        if not queued_rows:
            merged = merged.iloc[-self._retained_rows(merged) :]
        merged = merged.reset_index(drop=True)
        self._ohlcv_cache[symbol] = merged
        head = pd.Timestamp(merged["ts"].iloc[0]).value
        received = self._bar_observed_at.get(symbol, {})
        self._bar_observed_at[symbol] = {
            version: at for version, at in received.items() if version[0] >= head
        }
        return merged

    def _replay_reach(self, symbol: str) -> int:
        """The most bars a fetch asks for: four warmup windows, and in a sim
        with a watermark enough to reach back over its largest replay."""
        largest = (self._warmup_periods + 1) * self.WARMUP_MAX_FETCH_MULTIPLIER
        if self._executor.simulation and self._last_bar_ts.get(symbol) is not None:
            largest = max(largest, self._warmup_periods + 1 + self.SIM_REPLAY_MAX_BARS)
        return largest

    def _warmup_request_sizes(self, symbol: str, gap: str) -> list[int]:
        """1x/2x/4x the warmup window and, for a full window that does not
        reach back to a sim's watermark or to the bar a decision time reads,
        doubling on up to ``_replay_reach``."""
        sizes = [
            (self._warmup_periods + 1) * 2**attempt
            for attempt in range(self.WARMUP_MAX_FETCH_ATTEMPTS)
        ]
        if gap in ("warmup_replay_history_incomplete", "warmup_decision_history_incomplete"):
            reach = self._replay_reach(symbol)
            while sizes[-1] < reach:
                sizes.append(min(2 * sizes[-1], reach))
        return sizes

    def _fetch_history(self, symbol: str, requested_periods: int) -> pd.DataFrame:
        """Fetch one completed history window through the configured warmup route."""
        if self._warmup_fetcher:
            return self._warmup_fetcher(symbol, self._timeframe, requested_periods)
        return self._fetchers[symbol](
            symbol,
            self._timeframe,
            requested_periods,
            drop_incomplete=True,
        )

    @classmethod
    def _found_older_history(
        cls,
        before: frozenset[tuple[int, int]],
        merged: pd.DataFrame | None,
    ) -> bool:
        """Whether ``merged`` reaches back past the oldest bar in ``before``.

        Bars that closed during the walk or that an incremental fetch missed,
        and corrections (sources may stamp ``available_at`` differently), are
        merged but do not show a source filling in history.
        """
        oldest_before = min((ts for ts, _ in before), default=None)
        oldest_after = min((ts for ts, _ in cls._history_fingerprint(merged)), default=None)
        return oldest_after is not None and (oldest_before is None or oldest_after < oldest_before)

    @staticmethod
    def _history_fingerprint(
        frame: pd.DataFrame | None,
    ) -> frozenset[tuple[int, int]]:
        """Identify persisted row versions without treating them as extra history."""
        if frame is None or frame.empty:
            return frozenset()
        timestamps = pd.to_datetime(frame["ts"], utc=True)
        if AVAILABLE_AT_COLUMN in frame:
            availability = pd.to_datetime(frame[AVAILABLE_AT_COLUMN], utc=True)
        else:
            # Legacy/manual caches are normalized before storage. Keep their
            # pre-normalization fingerprint deterministic without inventing a
            # second observation identity.
            availability = timestamps
        return frozenset(
            (pd.Timestamp(ts).value, pd.Timestamp(available_at).value)
            for ts, available_at in zip(timestamps, availability, strict=True)
        )

    def _eligible_runtime_rows(self, symbol: str, frame: pd.DataFrame) -> pd.DataFrame:
        """Normalize one exact subscription and expose only causally ready rows."""
        if frame.empty:
            return frame
        if (
            self._executor.simulation
            and symbol not in self._funding_histories
            and FUNDING_RATE_FIELD in frame.columns
            and frame[FUNDING_RATE_FIELD].notna().any()
        ):
            # Refused before the bars reach the cache, so before any fill.
            raise ValueError(
                f"{symbol} bars carry {FUNDING_RATE_FIELD}, but its market-data source "
                "has no fetch_funding_rate_history: sim pays funding once per "
                "settlement from that history, never from a per-bar rate"
            )

        normalized = self._normalize_runtime_rows(symbol, frame)
        eligible = normalized[AVAILABLE_AT_COLUMN] <= pd.Timestamp(self._utc_now())
        return normalized.loc[eligible].copy()

    def _normalize_runtime_rows(
        self,
        symbol: str,
        frame: pd.DataFrame,
        *,
        subscription: MarketDataSubscription | None = None,
    ) -> pd.DataFrame:
        """Normalize one batch while retaining row-version audit metadata.

        ``subscription`` defaults to the symbol's executing cadence; an
        auxiliary input passes its own identity so bar times are normalized
        against the frequency they were actually sampled at.
        """
        if frame.empty:
            return frame.copy()

        if "ts" not in frame:
            raise ValueError(f"{symbol} market data requires a ts column")
        ordered = frame.copy()
        try:
            sort_timestamps = (
                pd.DatetimeIndex(ordered["ts"]).tz_convert("UTC")
                if isinstance(getattr(ordered["ts"], "dtype", None), pd.DatetimeTZDtype)
                else pd.DatetimeIndex(
                    [pd.Timestamp(value).tz_convert("UTC") for value in ordered["ts"]]
                )
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{symbol} bar timestamp must be valid and timezone-aware") from exc
        if sort_timestamps.hasnans:
            raise ValueError(f"{symbol} bar timestamps must not contain NaT")
        ordered["_librae_ts_sort"] = sort_timestamps
        ordered = ordered.sort_values("_librae_ts_sort", kind="stable").reset_index(drop=True)
        if ordered["_librae_ts_sort"].duplicated().any():
            raise ValueError(f"{symbol} runtime data requires unique bar timestamps")
        ordered = ordered.drop(columns="_librae_ts_sort")
        if subscription is None:
            subscription = self._market_data_subscriptions[symbol]
        timestamps, availability = normalize_bar_times(
            ordered["ts"],
            ordered.get(AVAILABLE_AT_COLUMN),
            subscription,
        )
        ordered["ts"] = timestamps
        ordered[AVAILABLE_AT_COLUMN] = availability
        return ordered

    def _merge_runtime_rows(
        self,
        symbol: str,
        cached: pd.DataFrame | None,
        fetched: pd.DataFrame,
        *,
        audit_sink: list[_OhlcvAuditRow] | None = None,
        correction_sink: list[_OhlcvAuditRow] | None = None,
        first_fill: bool = False,
    ) -> pd.DataFrame:
        """Merge causal row versions, then validate the whole cache cadence.

        ``first_fill`` marks a fetch into an empty cache. After a restart it
        offers ``audit_sink`` the window the last decision before it read, a
        best-effort backfill for rows a crash kept from the table; a decision
        records the bars it reads after that (``_offer_decision_window``).
        Older fetched bars are left out: a fetch can reach further back than
        any decision read, a row in the table reads as one a decision read,
        and a crash can keep only the last decision's window from the table.
        """
        fetched = self._normalize_runtime_rows(symbol, fetched)
        if cached is not None and not cached.empty:
            cached = self._normalize_runtime_rows(symbol, cached)
            revised = self._revised_in_place(symbol, cached, fetched)
            missing = cached.columns.difference(fetched.columns)
            if revised.any() and len(missing):
                # A revision keeps what the fetch lacks, such as a financing
                # rate whose endpoint failed this poll.
                carried = cached.set_index("ts").loc[fetched.loc[revised, "ts"], missing]
                carried.index = fetched.index[revised.to_numpy()]
                fetched = fetched.join(carried)
        else:
            revised = pd.Series(False, index=fetched.index)
        observed_at = self._record_observed_at(symbol, fetched)
        watermark = self._last_bar_ts.get(symbol)
        decided = watermark
        if decided is None and self._period_index:
            # The first decision's checkpoint lands before its watermark does;
            # its cycle's execution bar is the bar it decided on.
            decided = self._last_execution_bar_ts.get(symbol)

        def audit_rows(rows: pd.DataFrame) -> list[_OhlcvAuditRow]:
            return [
                (
                    pd.Timestamp(row["ts"]).to_pydatetime(),
                    {**row.drop(labels="ts").to_dict(), OBSERVED_AT_COLUMN: observed_at[index]},
                )
                for index, row in rows.iterrows()
            ]

        accepted_audit_rows: list[_OhlcvAuditRow] = []
        accepted_corrections: list[_OhlcvAuditRow] = []
        if audit_sink is not None and first_fill and decided is not None:
            read = fetched.loc[fetched["ts"] <= pd.Timestamp(decided)]
            accepted_audit_rows = audit_rows(read.iloc[-self._warmup_periods :])
        if cached is None or cached.empty:
            merged = fetched
        else:
            if correction_sink is not None and not first_fill and watermark is not None:
                previous_availability = cached.set_index("ts")[AVAILABLE_AT_COLUMN]
                previous_versions = fetched["ts"].map(previous_availability)
                later = previous_versions.notna() & (
                    fetched[AVAILABLE_AT_COLUMN] > pd.DatetimeIndex(previous_versions)
                )
                accepted_corrections = audit_rows(
                    fetched.loc[(later | revised) & (fetched["ts"] <= pd.Timestamp(watermark))]
                )
            # A revision replaces the version it revises; any other tie keeps
            # the cached row, whose extra columns a fetch may lack.
            cached = cached.loc[~cached["ts"].isin(fetched.loc[revised, "ts"])].copy()
            # A kept row still takes what it lacked, such as a funding
            # settlement published after the bar was first fetched.
            tied = cached["ts"].isin(fetched["ts"])
            if tied.any():
                fresh = (
                    fetched.set_index("ts")
                    .loc[cached.loc[tied, "ts"]]
                    .set_axis(cached.index[tied], axis="index")
                )
                for column in cached.columns.intersection(fresh.columns):
                    cached.loc[tied, column] = cached.loc[tied, column].fillna(fresh[column])
                # A fetch that has seen a later settlement in a bar carries the
                # bar's whole sum. Sim pays each settlement once, not this sum,
                # so taking it changes what the strategy sees, never the cash.
                funding = [FUNDING_RATE_FIELD, FUNDING_SETTLED_AT_FIELD]
                if set(funding) <= set(cached.columns) & set(fresh.columns):
                    later = pd.to_datetime(fresh[FUNDING_SETTLED_AT_FIELD], utc=True) > (
                        pd.to_datetime(cached.loc[tied, FUNDING_SETTLED_AT_FIELD], utc=True)
                    )
                    cached.loc[later.index[later], funding] = fresh.loc[later, funding]
            cached = cached.assign(_librae_source_priority=0)
            fetched = fetched.assign(_librae_source_priority=1)
            merged = pd.concat([cached, fetched], ignore_index=True)
            merged = merged.sort_values(
                ["ts", AVAILABLE_AT_COLUMN, "_librae_source_priority"],
                ascending=[True, False, True],
                kind="stable",
            )
            merged = merged.drop_duplicates(subset="ts", keep="first").drop(
                columns="_librae_source_priority"
            )
        merged = merged.sort_values("ts", kind="stable").reset_index(drop=True)
        # Each fetch can be valid alone while overlapping a cached multi-bar
        # interval. Revalidate only after version selection has made the cache
        # deterministic.
        normalized = self._normalize_runtime_rows(symbol, merged)
        if audit_sink is not None:
            audit_sink.extend(accepted_audit_rows)
        if correction_sink is not None:
            correction_sink.extend(accepted_corrections)
        return normalized

    def _revised_in_place(
        self, symbol: str, cached: pd.DataFrame, fetched: pd.DataFrame
    ) -> pd.Series:
        """Fetched rows that change a cached bar's values under its ``available_at``.

        A source can revise a closed bar without moving the ``available_at``
        its calendar derives, so such a row is a new version of the bar, as
        ``run_bars`` keys it, and later windows read it. Its receipt time is
        reset so it records when this version arrived.
        """
        prior = cached.set_index("ts")
        revised = pd.Series(False, index=fetched.index)
        known = fetched.loc[fetched["ts"].isin(prior.index)]
        if known.empty:
            return revised
        before = prior.loc[known["ts"]].reset_index()
        after = known.reset_index(drop=True)
        old_values = before[list(OHLCV_COLUMNS)]
        new_values = after[list(OHLCV_COLUMNS)]
        # A volume missing in both versions is unchanged, though NaN != NaN.
        differs = old_values.ne(new_values) & ~(old_values.isna() & new_values.isna())
        changed = (
            before[AVAILABLE_AT_COLUMN].eq(after[AVAILABLE_AT_COLUMN]) & differs.any(axis=1)
        ).to_numpy()
        revised.loc[known.index[changed]] = True
        received = self._bar_observed_at.get(symbol, {})
        for (_, old), (_, new) in zip(
            before.loc[changed].iterrows(), after.loc[changed].iterrows(), strict=True
        ):
            received.pop(
                (pd.Timestamp(new["ts"]).value, pd.Timestamp(new[AVAILABLE_AT_COLUMN]).value), None
            )
            logger.warning(
                "%s bar %s changed under the same available_at %s: %s -> %s",
                symbol,
                new["ts"],
                new[AVAILABLE_AT_COLUMN],
                {column: old[column] for column in OHLCV_COLUMNS},
                {column: new[column] for column in OHLCV_COLUMNS},
            )
        return revised

    def _record_observed_at(self, symbol: str, fetched: pd.DataFrame) -> pd.Series:
        """Stamp each fetched row version with the first time it was received.

        A version fetched again on a later poll keeps its first stamp, so the
        audit row says when the engine had that version, not when it last
        asked for it.
        """
        now = self._utc_now()
        received = self._bar_observed_at.setdefault(symbol, {})
        return pd.Series(
            [
                received.setdefault((pd.Timestamp(ts).value, pd.Timestamp(available_at).value), now)
                for ts, available_at in zip(
                    fetched["ts"], fetched[AVAILABLE_AT_COLUMN], strict=True
                )
            ],
            index=fetched.index,
            dtype=object,
        )

    def _observed_at(self, symbol: str, ts: datetime, available_at: object | None) -> datetime:
        """When the engine received the cached version of one bar."""
        if available_at is not None:
            observed = self._bar_observed_at.get(symbol, {}).get(
                (pd.Timestamp(ts).value, pd.Timestamp(available_at).value)
            )
            if observed is not None:
                return observed
        # Every fetched row passes _merge_runtime_rows, so only a cache set
        # without fetching lacks a stamp; the decision time bounds it.
        logger.warning(
            "No receipt time recorded for %s at %s; recording the decision time", symbol, ts
        )
        return self._utc_now()

    def _queue_cycle_bars(
        self, audit_bars: Mapping[str, dict[str, object]], bar_ts: Mapping[str, datetime]
    ) -> None:
        """Queue the event's bars for the audit sink, for the next checkpoint to hold.

        ``bar_ts`` gives each bar's start. The checkpoint that holds a bar's
        watermark holds its row too: nothing records a bar behind the
        watermark again.
        """
        try:
            for symbol, bar in audit_bars.items():
                self._queue_ohlcv({symbol: bar}, bar_ts[symbol])
        except Exception:
            # A full queue reports each dropped row through the runtime-event
            # callback, which may raise; audit work must never stand between
            # a cycle, a halt included, and its checkpoint.
            logger.warning(
                "Queueing this cycle's bars failed; the checkpoint goes ahead without them",
                exc_info=True,
            )

    def _commit_cycle_bars(
        self,
        audit_bars: Mapping[str, dict[str, object]],
        audit_histories: Mapping[str, pd.DataFrame],
        bar_ts: Mapping[str, datetime],
    ) -> None:
        """Checkpoint the cycle with its bars queued, then record them.

        Every return after a decision comes through here, a halt included. The
        window behind the bars is collected only now, after any order went
        out, so audit work never delays one.
        """
        self._persist_state()
        try:
            by_start: dict[datetime, dict[str, dict[str, object]]] = {}
            for symbol, bar in audit_bars.items():
                by_start.setdefault(bar_ts[symbol], {})[symbol] = bar
            for start, bars in by_start.items():
                self._deliver_ohlcv(bars, start)
            window_rows: list[tuple[str, datetime, dict[str, object]]] = []
            for symbol, history in audit_histories.items():
                window_rows.extend(
                    self._unrecorded_window(symbol, history, self._window_offered_to.get(symbol))
                )
                self._window_offered_to[symbol] = bar_ts[symbol]
            self._offer_decision_window(window_rows)
        except Exception:
            # The checkpoint above holds the decided bars; a failure past it
            # (the flush's own checkpoint, or collecting the window) must not
            # turn a finished cycle, or a halt, into a failed one.
            logger.warning("Recording this cycle's bars failed after its checkpoint", exc_info=True)

    def _unrecorded_window(
        self, symbol: str, history: pd.DataFrame, previous: datetime | None
    ) -> list[tuple[str, datetime, dict[str, object]]]:
        """Bars this decision reads that no earlier decision of the symbol recorded.

        ``history`` is the decision's window, indexed by ts and ending at the
        decided bar, which records itself, and ``previous`` the bar of the
        symbol's last recorded decision. In steady state this is empty; it
        holds the window at a start, bars that arrived while warmup was short,
        catch-up bars a live run stepped over, and the bar of a cycle that
        failed after its decision.
        """
        read = history.iloc[:-1]
        if previous is not None:
            read = read.loc[read.index > pd.Timestamp(previous)]
        rows: list[tuple[str, datetime, dict[str, object]]] = []
        for bar_ts, row in read.iterrows():
            bar = row.to_dict()
            bar[OBSERVED_AT_COLUMN] = self._observed_at(
                symbol, bar_ts, bar.get(AVAILABLE_AT_COLUMN)
            )
            rows.append((symbol, pd.Timestamp(bar_ts).to_pydatetime(), bar))
        return rows

    def _offer_decision_window(self, rows: list[tuple[str, datetime, dict[str, object]]]) -> None:
        """Offer a decision's unrecorded window once, after the decision."""
        if rows and self._durable_ohlcv_delivery and self._pending_ohlcv:
            # The sink just refused the decided bar; the window would only
            # wait on the same failing database.
            logger.warning(
                "Skipping %d window bar(s) of this decision: the OHLCV audit sink "
                "refused the decided bar",
                len(rows),
            )
            return
        self._offer_audit_rows(rows, "decision's window")

    def _offer_audit_rows(
        self, rows: list[tuple[str, datetime, dict[str, object]]], what: str
    ) -> None:
        """Offer best-effort audit rows, one batch per symbol when the sink takes batches.

        Not queued: a start's window or a restart's re-read can be thousands
        of rows, too many for the checkpoint and, one write each, enough to
        hold up a poll for minutes. A refusal is logged and the rest skipped
        rather than waiting on a dead sink.
        """
        if self._on_ohlcv is None or not rows:
            return
        batches: list[tuple[str, list[tuple[datetime, dict[str, object]]]]] = []
        in_batch: set[datetime] = set()
        for symbol, bar_ts, bar in rows:
            # A batch holds one version per bar; a second version opens the next.
            if not batches or batches[-1][0] != symbol or bar_ts in in_batch:
                batches.append((symbol, []))
                in_batch = set()
            batches[-1][1].append((bar_ts, bar))
            in_batch.add(bar_ts)
        for symbol, bars in batches:
            try:
                if self._on_ohlcv_batch is not None:
                    self._on_ohlcv_batch(symbol, self._timeframe, bars)
                else:
                    for bar_ts, bar in bars:
                        self._on_ohlcv(symbol, self._timeframe, bar, bar_ts)
            except Exception:
                logger.warning(
                    "OHLCV audit delivery of a %s failed for %s; the rest is not delivered",
                    what,
                    symbol,
                    exc_info=True,
                )
                return

    def _report_incomplete_warmup(self) -> None:
        """Publish an edge-triggered diagnostic after bounded backfill fails."""
        changed: list[tuple[str, str]] = []
        for symbol in self._symbols:
            frame = self._ohlcv_cache.get(symbol)
            gap_reason = self._warmup_gap(symbol, frame)
            backlog = self._replay_backlog_exhausted.get(symbol)
            exhausted = symbol in self._warmup_exhausted
            if backlog is not None:
                reason = "warmup_replay_backlog_exhausted"
            elif gap_reason is not None and exhausted:
                reason = "warmup_backfill_exhausted"
            else:
                reason = gap_reason
            if reason is None:
                if self._reported_warmup_reasons.pop(symbol, None) is not None:
                    self._alerts.resolve("warmup_incomplete", symbol=symbol)
                continue
            usable_periods = len(frame) if frame is not None else 0
            previous_reason = self._reported_warmup_reasons.get(symbol)
            if previous_reason == reason:
                continue
            self._reported_warmup_reasons[symbol] = reason
            requested_periods = self._warmup_requested_periods.get(symbol, 0)
            attempts = self._warmup_fetch_attempts.get(symbol, 0)
            missing_periods = self._warmup_missing_periods(symbol, frame)
            if backlog is not None:
                summary = (
                    f"replay queue of {backlog[0]} periods exceeded its {backlog[1]}-period bound"
                )
            elif gap_reason == "warmup_replay_history_incomplete":
                summary = (
                    f"missing={missing_periods} periods before its next replay candidate "
                    f"(cached total={usable_periods}, requested up to {requested_periods})"
                )
            elif gap_reason == "warmup_decision_history_incomplete":
                summary = (
                    f"missing={missing_periods} periods up to the bar a decision time reads "
                    f"(cached total={usable_periods}, requested up to {requested_periods})"
                )
            else:
                summary = (
                    f"missing={missing_periods} periods "
                    f"(usable={usable_periods}/{self._warmup_periods}, "
                    f"requested up to {requested_periods})"
                )
            changed.append((symbol, summary))
            max_attempts = len(self._warmup_request_sizes(symbol, gap_reason or ""))
            logger.warning(
                "Live warmup unavailable for %s: reason=%s missing=%d usable_total=%d "
                "required=%d requested=%d attempts=%d/%d; strategy evaluation remains disabled",
                symbol,
                reason,
                missing_periods,
                usable_periods,
                self._warmup_periods,
                requested_periods,
                attempts,
                max_attempts,
            )
            if self._on_runtime_event:
                self._on_runtime_event(
                    RuntimeEvent(
                        ts=self._utc_now(),
                        event_type="decision_skipped",
                        symbol=symbol,
                        detail={
                            "reason": reason,
                            "gap_reason": gap_reason,
                            "usable_periods": usable_periods,
                            "required_periods": self._warmup_periods,
                            "missing_periods": missing_periods,
                            "requested_periods": requested_periods,
                            "attempts": attempts,
                            "max_attempts": max_attempts,
                            "terminal": exhausted or backlog is not None,
                            **(
                                {
                                    "queued_replay_periods": backlog[0],
                                    "max_replay_periods": backlog[1],
                                }
                                if backlog is not None
                                else {}
                            ),
                        },
                    )
                )
        for symbol, summary in changed:
            self._alerts.fire(
                "warmup_incomplete",
                f"{summary}; strategy evaluation is held; exhausted sources are re-probed at "
                "growing intervals, while a replay overflow needs a restart",
                symbol=symbol,
                content=summary,
            )

    def _oldest_due_decision(self) -> _DecisionTime | None:
        """The oldest decision time that has passed and will still fire,
        whose decision bar ``_decide_at_time`` reads with its warmup window."""
        if self._decide_at is None or self._last_trigger_at is None:
            return None
        now = self._utc_now()
        due = self._decision_times(self._last_trigger_at, now)
        if not self._executor.simulation:
            # Live passes over these instead of reading their bars.
            grace = self._staleness_grace(self._primary_subscriptions[0])
            due = [
                decision
                for decision in due
                if now <= decision.at + grace and now < self._decision_session_close(decision.at)
            ]
        return due[0] if due else None

    def _decision_history_missing(self, frame: pd.DataFrame) -> int:
        """Rows ``frame`` lacks of the warmup window ending at the bar the oldest
        due decision time reads (``_oldest_due_decision``).

        That bar can precede the newest ones: live steps over all but the
        newest, a restarted live run fetches a window ending at its newest
        bar, and a restarted sim's replay window ends a bar short of it.
        """
        decision = self._oldest_due_decision()
        if decision is None:
            return 0
        starts = pd.to_datetime(frame["ts"], utc=True)
        held = int((starts <= pd.Timestamp(decision.bar_start)).sum())
        return max(0, self._warmup_periods - held)

    def _retained_rows(self, frame: pd.DataFrame) -> int:
        """Rows of ``frame`` the cache keeps: the warmup window, reaching back
        to cover the bar the oldest due decision time reads."""
        decision = self._oldest_due_decision()
        if decision is None:
            return self._warmup_periods
        starts = pd.to_datetime(frame["ts"], utc=True)
        return self._warmup_periods + int((starts > pd.Timestamp(decision.bar_start)).sum())

    def _warmup_missing_periods(
        self,
        symbol: str,
        frame: pd.DataFrame | None,
    ) -> int:
        """Return the actual feature-history shortfall at the next event."""
        if frame is None or len(frame) < self._warmup_periods:
            return self._warmup_periods - (len(frame) if frame is not None else 0)
        missing = self._decision_history_missing(frame)
        if missing:
            return missing
        if not self._executor.simulation:
            return 0
        watermark = self._last_bar_ts.get(symbol)
        if watermark is None:
            return 0
        candidate_positions = pd.to_datetime(frame["ts"], utc=True) > watermark
        if not bool(candidate_positions.any()):
            return 0
        first_position = int(candidate_positions.to_numpy().argmax())
        return max(0, self._replay_history_rows - first_position)

    def _warmup_gap(self, symbol: str, frame: pd.DataFrame | None) -> str | None:
        """Return why a symbol cannot safely evaluate its next runtime event."""
        if frame is None or len(frame) < self._warmup_periods:
            return "warmup_incomplete"
        if self._decision_history_missing(frame):
            return "warmup_decision_history_incomplete"
        if not self._executor.simulation:
            return None
        watermark = self._last_bar_ts.get(symbol)
        if watermark is None:
            return None
        if symbol in self._replay_holes:
            # Its newest bars lie past a hole its source has not filled.
            return "warmup_replay_history_incomplete"
        timestamps = pd.to_datetime(frame["ts"], utc=True)
        candidate_positions = timestamps > watermark
        if not bool(candidate_positions.any()):
            return None
        first_position = int(candidate_positions.to_numpy().argmax())
        if first_position < self._replay_history_rows:
            return "warmup_replay_history_incomplete"
        return None

    @property
    def _replay_history_rows(self) -> int:
        """Bars a sim needs before its first uncommitted one: the warmup
        window's, and at least one at or before the watermark, since a fetch
        reaching no further back may have missed bars in between and a fill
        on that first bar is capped by the volume of the one before it."""
        return max(self._warmup_periods - 1, 1)

    def _trim_runtime_caches(self) -> None:
        """Return temporary simulation replay windows to configured retention."""
        for symbol, frame in self._ohlcv_cache.items():
            retained = self._retained_rows(frame)
            if len(frame) > retained:
                self._ohlcv_cache[symbol] = frame.iloc[-retained:].reset_index(drop=True)

    def _publish_action_results(self, result: ExecutionResult) -> None:
        """Publish notifications and analytics after state is committed."""
        log_opposite_side_refusals(result.runtime_events, self._opposite_side_logged)
        fills: list[dict[str, object]] = []

        for event in result.events:
            self._event_sequence += 1
            self._pending_traded_notional += abs(event.notional)
            logger.info(
                "Order event: %s %s %s %.4f @ %.2f",
                event.event_type,
                event.side,
                event.symbol,
                event.fill_quantity,
                event.price,
            )
            if event.event_type in ("close", "reduce"):
                self._performance_dirty = True
            if self._on_position_event:
                if self._durable_position_event_delivery:
                    self._queue_position_event(event, self._event_sequence)
                else:
                    self._on_position_event(event, self._event_sequence)

            if event.event_type in ("open", "add"):
                label = (
                    event.side.upper()
                    if event.event_type == "open"
                    else f"{event.side.upper()} ADD"
                )
                logger.info("SIGNAL %s %s @ %.2f", label, event.symbol, event.price)
                fills.append(
                    {
                        "type": "entry",
                        "symbol": event.symbol,
                        "side": label,
                        "price": event.price,
                        "quantity": event.fill_quantity,
                        "notional": event.notional,
                        "fees_estimated": self._executor.fees_estimated(event.symbol),
                    }
                )

        self._flush_pending_position_events()

        # Each trade comes with its close or reduce event, in the same order. A
        # notification label must never break the order path: unpaired trades
        # read as closes.
        closings = [event for event in result.events if event.event_type in ("close", "reduce")]
        if len(closings) != len(result.trades):
            logger.warning(
                "%d trades but %d close or reduce events; unpaired trades notify as closes",
                len(result.trades),
                len(closings),
            )
        for index, trade in enumerate(result.trades):
            logger.info("SIGNAL EXIT %s @ %.2f", trade.symbol, trade.exit_price)
            fills.append(
                {
                    "type": "exit",
                    "symbol": trade.symbol,
                    "side": trade.side,
                    "entry_price": trade.entry_price,
                    "exit_price": trade.exit_price,
                    "net_pnl": trade.net_pnl,
                    "net_return": trade.net_return,
                    "entry_at": trade.entry_at,
                    "exit_at": trade.exit_at,
                    "quantity": trade.quantity,
                    "partial": index < len(closings) and closings[index].event_type == "reduce",
                    "fees_estimated": self._executor.fees_estimated(trade.symbol),
                }
            )
            logger.info("Position closed: %s @ %.2f", trade.symbol, trade.exit_price)

        if len(fills) > self.SIGNAL_BATCH_THRESHOLD:
            self._alerts.fills(fills)
            fills = []

        for fill in fills:
            if fill["type"] == "entry":
                self._alerts.entry(
                    symbol=fill["symbol"],
                    side=fill["side"],
                    price=fill["price"],
                    quantity=fill["quantity"],
                    notional=fill["notional"],
                    fees_estimated=fill["fees_estimated"],
                )
            else:
                self._alerts.exit(
                    symbol=fill["symbol"],
                    side=fill["side"],
                    entry_price=fill["entry_price"],
                    exit_price=fill["exit_price"],
                    net_pnl=fill["net_pnl"],
                    net_return=fill["net_return"],
                    entry_at=fill["entry_at"],
                    exit_at=fill["exit_at"],
                    quantity=fill["quantity"],
                    partial=fill["partial"],
                    fees_estimated=fill["fees_estimated"],
                )

        if self._on_runtime_event:
            for runtime_event in result.runtime_events:
                self._on_runtime_event(runtime_event)

    def _queue_position_event(self, event: PositionEvent, sequence: int) -> None:
        pending = self._pending_position_events
        pending.append((event, sequence))
        if len(pending) > self.MAX_PENDING_POSITION_EVENTS:
            # A result with many fills fills the queue before its own flush,
            # so offer it first and drop only what a refusing sink left.
            self._flush_pending_position_events()
        while len(pending) > self.MAX_PENDING_POSITION_EVENTS:
            self._drop_position_event(*pending[0], reason="backlog_full")
            self._pop_head_position_event()

    def _drop_position_event(self, event: PositionEvent, sequence: int, *, reason: str) -> None:
        """Drop one undelivered event loudly, without stopping the book or raising.

        The checkpoint and the broker remain the fill's record, so this loses
        an analytics row, not position truth. The sequence is kept in memory
        and logged before the runtime event is tried, because that sink often
        writes to the store that just refused the event; its failure is logged
        and swallowed so it cannot interrupt queueing or order work.
        """
        self._dropped_position_event_sequences.append(sequence)
        logger.error(
            "Dropped undelivered position event %d (%s %s at %s): %s",
            sequence,
            event.symbol,
            event.event_type,
            event.ts.isoformat(),
            reason,
        )
        self._mark_position_event_delivery_degraded(f"position event {sequence} dropped ({reason})")
        if not self._on_runtime_event:
            return
        try:
            self._on_runtime_event(
                RuntimeEvent(
                    ts=self._utc_now(),
                    event_type="decision_skipped",
                    symbol=event.symbol,
                    detail={
                        "reason": "position_event_delivery_failed",
                        "drop_reason": reason,
                        "sequence": sequence,
                        "event_type": event.event_type,
                        "ts": event.ts.isoformat(),
                    },
                )
            )
        except Exception as exc:
            logger.warning("Runtime event for dropped position event %d failed: %s", sequence, exc)

    def _mark_position_event_delivery_degraded(self, cause: str) -> None:
        """Flag and alert once per episode, at the first failure rather than the first drop.

        Waiting for a drop would leave a sink that refuses one event silent
        while fills pile up behind it, which on a slow book can take months.
        """
        self._clean_position_event_cycles = 0
        if self._position_event_delivery_degraded:
            return
        self._position_event_delivery_degraded = True
        logger.error("Position event delivery failing: %s", cause)
        self._alerts.fire(
            "store_write_failing",
            f"position events: {cause}. Retried every cycle, dropped after "
            f"{self.MAX_POSITION_EVENT_ATTEMPTS} cycles; trading continues, the checkpoint "
            "and broker hold every fill.",
            subject="position_events",
            key="trade records",
        )

    def _pop_head_position_event(self) -> None:
        self._pending_position_events.pop(0)
        self._head_position_event_failures = 0

    def _flush_pending_position_events(self, *, count_attempt: bool = False) -> None:
        """Offer queued position events in sequence order, keeping any not accepted.

        Only the poll cycle's flush counts toward the head's attempt bound and
        toward recovery, so a cycle with many fills cannot use either up.
        """
        while self._pending_position_events:
            event, sequence = self._pending_position_events[0]
            try:
                self._on_position_event(event, sequence)
            except Exception as exc:
                logger.warning(
                    "Position event %d delivery failed (%s); %d event(s) still pending",
                    sequence,
                    exc,
                    len(self._pending_position_events),
                )
                self._mark_position_event_delivery_degraded(
                    f"position event {sequence} refused ({type(exc).__name__}: {exc})"
                )
                if not count_attempt:
                    return
                self._head_position_event_failures += 1
                if self._head_position_event_failures >= self.MAX_POSITION_EVENT_ATTEMPTS:
                    self._drop_position_event(event, sequence, reason="attempts_exhausted")
                    self._pop_head_position_event()
                # The next event gets its first attempt in a later cycle, so an
                # outage drops at most one event per bound's worth of cycles.
                return
            self._pop_head_position_event()
        if not count_attempt or not self._position_event_delivery_degraded:
            return
        self._clean_position_event_cycles += 1
        if self._clean_position_event_cycles >= self.POSITION_EVENT_RECOVERY_CYCLES:
            self._position_event_delivery_degraded = False
            logger.info("Position event delivery recovered")
            self._alerts.resolve("store_write_failing", subject="position_events")

    def _prepare_live_order(
        self,
        request: OrderRequest,
        *,
        reference_price: float,
    ) -> OrderRequest:
        """Apply venue validation, then enforce the live limit-price collar.

        The executor already rejects a prepared order that changes symbol,
        drops or changes a validated limit price, or enlarges the quantity.
        Adapter-owned variable tick rules therefore fail closed instead of
        silently changing strategy intent. The opt-in
        ``max_limit_price_deviation_rate`` collar below additionally bounds
        the limit against the completed-bar reference price.
        """
        prepared = self._executor.prepare_order(
            request,
            reference_price=reference_price,
        )
        max_deviation = self._risk_policy.max_limit_price_deviation_rate
        if prepared.limit_price is None or max_deviation is None:
            return prepared
        deviation = abs(prepared.limit_price - reference_price) / reference_price
        if deviation > max_deviation + EPSILON:
            raise ValueError(
                f"{prepared.symbol} limit price {prepared.limit_price:.6f} is "
                f"{deviation:.2%} from reference {reference_price:.6f}, exceeding "
                f"max_limit_price_deviation_rate={max_deviation:.2%}"
            )
        return prepared

    def _report_group_preflight_rejection(
        self,
        group_id: str,
        actions: list[OrderIntent],
        ts: datetime,
        error: ValueError,
    ) -> None:
        """Report one locally rejected group without halting unrelated work."""
        symbols = [action.symbol or self._symbols[0] for action in actions]
        message = f"group {group_id!r} rejected before submission: {error}"
        logger.error("Live group preflight rejected: %s", message)
        if self._on_runtime_event:
            self._on_runtime_event(
                RuntimeEvent(
                    ts=ts,
                    event_type="decision_skipped",
                    detail={
                        "reason": "group_preflight_rejected",
                        "group_id": group_id,
                        "symbols": symbols,
                        "message": str(error),
                    },
                )
            )
        self._alerts.fire(
            "group_failed",
            f"Live Group Preflight Rejected: {message}; no leg was submitted, unrelated "
            "orders remain eligible.",
            key="group order rejected",
        )

    def _report_skipped_close(
        self,
        symbol: str,
        *,
        quantity: float,
        held: float | None,
        ts: datetime,
        reason: str,
        title: str,
        cause: str,
        others: str = "other orders remain eligible",
    ) -> None:
        """Record a skipped exit every time; alert once per reason and held quantity.

        A strategy that keeps closing the same remainder would otherwise page
        the operator every bar about a position that has not changed.
        ``held`` is None once the position is no longer in the ledger.
        """
        logger.warning("%s skipped for %s: %s", title, symbol, cause)
        if self._on_runtime_event:
            self._on_runtime_event(
                RuntimeEvent(
                    ts=ts,
                    event_type="decision_skipped",
                    symbol=symbol,
                    detail={"reason": reason, "quantity": quantity, "message": cause},
                )
            )
        held_quantity = 0.0 if held is None else held
        alerted = self._skipped_close_alerts.get((reason, symbol))
        if alerted is not None and isclose(alerted, held_quantity, rel_tol=0.0, abs_tol=EPSILON):
            return
        self._skipped_close_alerts[(reason, symbol)] = held_quantity
        remaining = (
            "the position is no longer in the ledger"
            if held is None
            else f"{held:g} stays open in the ledger"
        )
        self._alerts.fire(
            "exit_skipped",
            f"{title}: exit of {quantity:g} skipped: {cause}; {remaining}, {others}.",
            symbol=symbol,
            key=f"{symbol} {title.lower()}",
        )

    def _plan_live_orders(
        self,
        intent: StrategyDecision,
        bars: dict[str, dict[str, float]],
        ts: datetime,
        *,
        apply_volume_limit: bool = True,
        apply_entry_risk_limits: bool = True,
        lagged_adv_by_symbol: dict[str, float] | None = None,
        used_bar_quantity_by_symbol: dict[str, float] | None = None,
        sequence_start: int = 0,
        withheld_entries: set[str] | None = None,
        switches: Mapping[str, _LiveSwitch] | None = None,
    ) -> list[OrderRequest]:
        """Size intent at the latest completed close without inventing fills.

        Given ``withheld_entries``, a target plans only its reductions and adds
        the symbols it would open or add to that set. An order of a rolled
        symbol goes to a dated contract (``_on_dated_contract``).
        """
        primary_symbol = self._symbols[0]
        # Each symbol is priced under the terms in force at its latest bar
        # start, as ctx.account.available_margin showed the decision.
        planning_margin = self._margin_as_of_bar_starts()
        prices = {
            symbol: float(bar["close"])
            for symbol, bar in bars.items()
            if bar.get("close") is not None and float(bar["close"]) > 0
        }
        exposure_prices = dict(self._last_prices)
        exposure_prices.update(prices)
        unavailable_side_symbols: set[str] = set()

        def get_price(symbol: str, action: OrderIntent) -> float | None:
            price = prices.get(symbol)
            if price is None:
                return None
            if action.action == "long":
                order_side: Literal["buy", "sell"] | None = "buy"
            elif action.action == "short":
                order_side = "sell"
            else:
                position = staged_positions.get(symbol)
                order_side = (
                    None if position is None else "sell" if position.side == "long" else "buy"
                )
            if order_side is not None and not order_side_is_tradable(
                bars.get(symbol, {}), order_side
            ):
                unavailable_side_symbols.add(symbol)
                return None
            return price

        def get_volume(symbol: str) -> float | None:
            volume = bars.get(symbol, {}).get("volume")
            return float(volume) if volume is not None else None

        max_order_notional = (
            self._risk_policy.max_order_notional if apply_entry_risk_limits else None
        )
        max_position_notional = None
        if apply_entry_risk_limits and self._risk_policy.max_position_weight:
            execution_equity, _ = calc_equity(
                self._cash,
                self._positions,
                get_price=lambda symbol, _position: exposure_prices[symbol],
                get_cost_model=self._get_cost_model,
                is_spot=self._is_spot,
            )
            max_position_notional = self._risk_policy.max_position_weight * max(
                execution_equity, 0.0
            )
        volume_limit = self._max_bar_volume_participation_rate if apply_volume_limit else None
        adv_limit = self._max_adv_participation_rate if apply_volume_limit else None
        staged_positions = deepcopy(self._positions)
        planned_bar_quantity_by_symbol = dict(used_bar_quantity_by_symbol or {})
        planned_adv_quantity_by_symbol = dict(self._adv_filled_quantities)
        lagged_adv = lagged_adv_by_symbol or {}
        prepared_positions = deepcopy(self._positions)
        prepared_cash = self._cash
        prepared_exposure_prices = dict(exposure_prices)
        prepared_bar_quantity_by_symbol = dict(used_bar_quantity_by_symbol or {})
        prepared_adv_quantity_by_symbol = dict(self._adv_filled_quantities)

        def prepare_and_validate(
            request: OrderRequest,
            *,
            reference_price: float,
        ) -> OrderRequest:
            nonlocal prepared_cash
            prepared = self._prepare_live_order(
                request,
                reference_price=reference_price,
            )
            risk_price = prepared.limit_price or reference_price
            positions_before = deepcopy(prepared_positions)
            cash_before = prepared_cash
            if prepared.position_effect in ("open", "add"):
                action = "long" if prepared.side == "buy" else "short"
            else:
                action = "close"
            validation_result = execute_order_intents(
                [
                    OrderIntent(
                        action=action,
                        symbol=prepared.symbol,
                        quantity=prepared.quantity,
                        reason=prepared.reason,
                        limit_price=(
                            prepared.limit_price if prepared.order_type == "limit" else None
                        ),
                        group_id=prepared.group_id,
                    )
                ],
                prepared_positions,
                prepared_cash,
                ts,
                get_price=lambda _symbol, _action: risk_price,
                get_cost_model=self._get_cost_model,
                is_spot=self._is_spot,
                get_margin=planning_margin,
                primary_symbol=primary_symbol,
                max_position_notional=max_position_notional,
                max_order_notional=max_order_notional,
                max_bar_volume_participation_rate=volume_limit,
                max_adv_participation_rate=adv_limit,
                get_volume=get_volume,
                get_lagged_adv=lambda symbol: lagged_adv.get(symbol),
                used_bar_quantity_by_symbol=prepared_bar_quantity_by_symbol,
                used_adv_quantity_by_symbol=prepared_adv_quantity_by_symbol,
                get_executable_quantity=self._get_executable_quantity,
                validate_intent_prices=self._validate_intent_prices,
                get_min_notional=self._get_min_notional,
                marks=prepared_exposure_prices,
                round_up_quantity=self._round_up_quantity,
                quantity_step_of=self._quantity_step,
            )
            executable_quantity = sum(event.fill_quantity for event in validation_result.events)
            if abs(executable_quantity - prepared.quantity) > EPSILON:
                reasons = [
                    str(event.detail["reason"])
                    for event in validation_result.runtime_events
                    if "reason" in event.detail
                ]
                reason = reasons[0] if reasons else "quantity_capped"
                raise ValueError(
                    f"{prepared.symbol} prepared order failed post-adapter risk "
                    f"validation: quantity={prepared.quantity:.6f}, "
                    f"executable={executable_quantity:.6f}, reason={reason}"
                )

            prepared_cash += validation_result.cash_delta
            prepared_exposure_prices[prepared.symbol] = risk_price
            if apply_entry_risk_limits:
                validate_exposure_transition(
                    positions_before=positions_before,
                    cash_before=cash_before,
                    positions_after=prepared_positions,
                    cash_after=prepared_cash,
                    prices=prepared_exposure_prices,
                    get_cost_model=self._get_cost_model,
                    is_spot=self._is_spot,
                    max_gross_exposure=self._risk_policy.max_gross_exposure,
                    max_net_exposure=self._risk_policy.max_net_exposure,
                )
            return prepared

        if isinstance(intent, PortfolioWeights):
            try:
                result = execute_portfolio_weights(
                    intent,
                    staged_positions,
                    self._cash,
                    ts,
                    get_price=get_price,
                    get_reference_price=lambda symbol: prices.get(symbol),
                    get_cost_model=self._get_cost_model,
                    is_spot=self._is_spot,
                    get_margin=planning_margin,
                    primary_symbol=primary_symbol,
                    max_position_notional=max_position_notional,
                    max_order_notional=max_order_notional,
                    max_bar_volume_participation_rate=volume_limit,
                    max_adv_participation_rate=adv_limit,
                    get_volume=get_volume,
                    get_lagged_adv=lambda symbol: lagged_adv.get(symbol),
                    used_bar_quantity_by_symbol=planned_bar_quantity_by_symbol,
                    used_adv_quantity_by_symbol=planned_adv_quantity_by_symbol,
                    get_executable_quantity=self._get_executable_quantity,
                    get_min_notional=self._get_min_notional,
                    reductions_only=withheld_entries is not None,
                    marks=exposure_prices,
                    round_up_quantity=self._round_up_quantity,
                    quantity_step_of=self._quantity_step,
                )
            except ExecutionPriceUnavailableError as exc:
                if unavailable_side_symbols:
                    raise ExecutionSideUnavailableError(sorted(unavailable_side_symbols)) from exc
                raise
            if withheld_entries is not None and result.pending_rebalance is not None:
                withheld = result.pending_rebalance
                withheld_entries.update(order.intent.symbol for order in withheld.orders)
                withheld_entries.update(leg.symbol for leg in withheld.unresolved_legs)
            temporarily_blocked = sorted(
                {
                    event.symbol
                    for event in result.runtime_events
                    if event.symbol is not None
                    and event.detail.get("reason") in ("volume_capped", "volume_unavailable")
                }
            )
            if not result.events and temporarily_blocked:
                raise ExecutionLiquidityUnavailableError(temporarily_blocked)
            log_opposite_side_refusals(result.runtime_events, self._opposite_side_logged)
            if self._on_runtime_event:
                for runtime_event in result.runtime_events:
                    self._on_runtime_event(runtime_event)
            if apply_entry_risk_limits:
                replay_positions = deepcopy(self._positions)
                replay_cash = self._cash
                replay_prices = dict(exposure_prices)
                for event in result.events:
                    positions_before_event = deepcopy(replay_positions)
                    cash_before_event = replay_cash
                    is_entry = event.event_type in ("open", "add")
                    order_side: Literal["buy", "sell"]
                    if is_entry:
                        order_side = "buy" if event.side == "long" else "sell"
                    else:
                        order_side = "sell" if event.side == "long" else "buy"
                    replay_cash, _ = apply_execution_fill(
                        replay_positions,
                        replay_cash,
                        Fill(
                            symbol=event.symbol,
                            side=event.side,
                            price=event.price,
                            quantity=event.fill_quantity,
                            commission=event.commission,
                            slippage=event.slippage,
                            tax=event.tax,
                        ),
                        ts,
                        order_side=order_side,
                        cost_model=self._get_cost_model(event.symbol),
                        spot=self._is_spot(event.symbol),
                        margin=self._get_margin(event.symbol),
                        reason=event.reason,
                        group_id=event.group_id,
                        time_in_force=event.time_in_force,
                        quantity_step=self._quantity_step(event.symbol),
                    )
                    replay_prices[event.symbol] = event.price
                    validate_exposure_transition(
                        positions_before=positions_before_event,
                        cash_before=cash_before_event,
                        positions_after=replay_positions,
                        cash_after=replay_cash,
                        prices=replay_prices,
                        get_cost_model=self._get_cost_model,
                        is_spot=self._is_spot,
                        max_gross_exposure=self._risk_policy.max_gross_exposure,
                        max_net_exposure=self._risk_policy.max_net_exposure,
                    )
                validate_exposure_transition(
                    positions_before=self._positions,
                    cash_before=self._cash,
                    positions_after=staged_positions,
                    cash_after=self._cash + result.cash_delta,
                    prices=exposure_prices,
                    get_cost_model=self._get_cost_model,
                    is_spot=self._is_spot,
                    max_gross_exposure=self._risk_policy.max_gross_exposure,
                    max_net_exposure=self._risk_policy.max_net_exposure,
                )
            requests = []
            for index, event in enumerate(result.events):
                request = self._on_dated_contract(
                    self._executor.request_from_event(event, sequence=sequence_start + index),
                    ts,
                    switches,
                )
                requests.append(
                    prepare_and_validate(
                        request,
                        reference_price=prices[event.symbol],
                    )
                )
            return requests

        actions = intent
        units: list[tuple[str | None, list[OrderIntent]]] = []
        grouped_units: dict[str, list[OrderIntent]] = {}
        for action in actions:
            group_id = action.group_id
            if group_id is None:
                units.append((None, [action]))
                continue
            if group_id not in grouped_units:
                grouped_units[group_id] = []
                units.append((group_id, grouped_units[group_id]))
            grouped_units[group_id].append(action)

        requests: list[OrderRequest] = []
        planning_cash = self._cash
        planning_exposure_prices = dict(exposure_prices)
        for group_id, unit_actions in units:
            grouped = group_id is not None
            # Staged on copies whenever the unit can be dropped: a group, or a
            # close/reduce, whose exit may be skipped. Only a close intent plans
            # an exit (an opposite-side entry is refused), so entries commit in
            # place as they always have.
            isolated = grouped or any(action.action == "close" for action in unit_actions)
            unit_positions = deepcopy(staged_positions) if isolated else staged_positions
            unit_cash = planning_cash
            unit_exposure_prices = (
                dict(planning_exposure_prices) if isolated else planning_exposure_prices
            )
            unit_bar_quantities = (
                dict(planned_bar_quantity_by_symbol) if isolated else planned_bar_quantity_by_symbol
            )
            unit_adv_quantities = (
                dict(planned_adv_quantity_by_symbol) if isolated else planned_adv_quantity_by_symbol
            )
            unit_skipped = False
            unit_requests: list[OrderRequest] = []
            preparation_scales: list[float] = []
            prepared_positions_before_unit = (
                deepcopy(prepared_positions) if grouped else prepared_positions
            )
            prepared_cash_before_unit = prepared_cash
            prepared_exposure_prices_before_unit = (
                dict(prepared_exposure_prices) if grouped else prepared_exposure_prices
            )
            prepared_bar_quantities_before_unit = (
                dict(prepared_bar_quantity_by_symbol)
                if grouped
                else prepared_bar_quantity_by_symbol
            )
            prepared_adv_quantities_before_unit = (
                dict(prepared_adv_quantity_by_symbol)
                if grouped
                else prepared_adv_quantity_by_symbol
            )

            try:
                unit_actions, normalization_events = normalize_order_intents(
                    unit_actions,
                    ts,
                    primary_symbol=primary_symbol,
                    get_executable_quantity=self._get_executable_quantity,
                )
                if self._on_runtime_event:
                    for runtime_event in normalization_events:
                        self._on_runtime_event(runtime_event)
                for action in unit_actions:
                    if action.stop_price is not None or action.take_profit_price is not None:
                        raise ValueError(
                            "Live stop-loss/take-profit requires broker-native protective "
                            "orders; completed-bar range checks are simulation-only"
                        )
                    symbol = action.symbol or primary_symbol
                    reference_price = prices.get(symbol)
                    # WHY: a group asks for fill-or-kill, so a leg that cannot
                    # be planned fails the group. An ungrouped intent keeps the
                    # simulated semantics -- a missing price or a close with
                    # nothing to close is skipped, not a halt -- because a
                    # close can legitimately arrive after its position is
                    # already gone (idempotent close, restart drift).
                    if reference_price is None:
                        if not grouped:
                            continue
                        raise ValueError(f"{symbol} has no positive live reference price")
                    if grouped and action.action != "close" and action.quantity is None:
                        raise ValueError(
                            f"{symbol} grouped entry intent requires an explicit quantity"
                        )

                    if action.action == "long":
                        order_side = "buy"
                    elif action.action == "short":
                        order_side = "sell"
                    else:
                        position = unit_positions.get(symbol)
                        if position is None:
                            if not grouped:
                                continue
                            raise ValueError(f"{symbol} close intent has no open position")
                        order_side = "sell" if position.side == "long" else "buy"
                    if not order_side_is_tradable(bars.get(symbol, {}), order_side):
                        if grouped:
                            raise ValueError(
                                f"{symbol} {order_side} side is not tradable on the decision bar"
                            )
                        if self._on_runtime_event:
                            self._on_runtime_event(
                                RuntimeEvent(
                                    ts=ts,
                                    event_type="decision_skipped",
                                    symbol=symbol,
                                    detail={
                                        "reason": "side_not_tradable",
                                        "side": order_side,
                                    },
                                )
                            )
                        continue

                    order_type = "limit" if action.limit_price is not None else "market"
                    limit_price = action.limit_price
                    expected_quantity = (
                        unit_positions[symbol].quantity
                        if grouped and action.action == "close" and action.quantity is None
                        else action.quantity
                    )
                    planning_action = replace(
                        action,
                        quantity=expected_quantity,
                    )
                    positions_before_action = deepcopy(unit_positions)
                    cash_before_action = unit_cash
                    result = execute_order_intents(
                        [planning_action],
                        unit_positions,
                        unit_cash,
                        ts,
                        get_price=lambda requested_symbol, _action, _symbol=symbol, _limit=limit_price: (
                            _limit
                            if requested_symbol == _symbol and _limit is not None
                            else prices.get(requested_symbol)
                        ),
                        get_cost_model=self._get_cost_model,
                        is_spot=self._is_spot,
                        get_margin=planning_margin,
                        primary_symbol=primary_symbol,
                        max_position_notional=max_position_notional,
                        max_order_notional=max_order_notional,
                        max_bar_volume_participation_rate=volume_limit,
                        max_adv_participation_rate=adv_limit,
                        get_volume=get_volume,
                        get_lagged_adv=lambda requested_symbol: lagged_adv.get(requested_symbol),
                        used_bar_quantity_by_symbol=unit_bar_quantities,
                        used_adv_quantity_by_symbol=unit_adv_quantities,
                        get_executable_quantity=self._get_executable_quantity,
                        validate_intent_prices=self._validate_intent_prices,
                        get_min_notional=self._get_min_notional,
                        marks=unit_exposure_prices,
                        round_up_quantity=self._round_up_quantity,
                        quantity_step_of=self._quantity_step,
                    )
                    if not grouped:
                        log_opposite_side_refusals(
                            result.runtime_events, self._opposite_side_logged
                        )
                    if not grouped and self._on_runtime_event:
                        for runtime_event in result.runtime_events:
                            self._on_runtime_event(runtime_event)
                    if grouped and len(result.events) != 1:
                        reasons = sorted(
                            {
                                str(event.detail.get("reason", "unplannable"))
                                for event in result.runtime_events
                            }
                        )
                        detail = ", ".join(reasons) if reasons else "no executable position delta"
                        raise ValueError(f"{symbol} intent could not be planned: {detail}")
                    if not result.events:
                        continue
                    event = result.events[0]
                    if grouped and not isclose(
                        event.fill_quantity,
                        expected_quantity,
                        rel_tol=0.0,
                        abs_tol=EPSILON,
                    ):
                        raise ValueError(
                            f"{symbol} planned quantity {event.fill_quantity:.6f} does not "
                            f"fully satisfy requested quantity {expected_quantity:.6f}"
                        )

                    unit_cash += result.cash_delta
                    unit_exposure_prices[event.symbol] = event.price
                    if apply_entry_risk_limits:
                        validate_exposure_transition(
                            positions_before=positions_before_action,
                            cash_before=cash_before_action,
                            positions_after=unit_positions,
                            cash_after=unit_cash,
                            prices=unit_exposure_prices,
                            get_cost_model=self._get_cost_model,
                            is_spot=self._is_spot,
                            max_gross_exposure=self._risk_policy.max_gross_exposure,
                            max_net_exposure=self._risk_policy.max_net_exposure,
                        )

                    request = self._on_dated_contract(
                        self._executor.request_from_event(
                            event,
                            order_type=order_type,
                            limit_price=limit_price,
                            sequence=sequence_start + len(requests) + len(unit_requests),
                        ),
                        ts,
                        switches,
                    )
                    try:
                        prepared = prepare_and_validate(
                            request,
                            reference_price=reference_price,
                        )
                    except OrderBelowVenueMinimumError as exc:
                        # WHY: the venue refuses this size outright, so
                        # failing the batch would only strand every other
                        # exit behind a remainder it cannot close.
                        if grouped or request.position_effect not in ("reduce", "close"):
                            raise
                        self._report_skipped_close(
                            symbol,
                            quantity=request.quantity,
                            held=positions_before_action[symbol].quantity,
                            ts=ts,
                            reason="close_below_venue_minimum",
                            title="Close Below Venue Minimum",
                            cause=str(exc),
                        )
                        assert isolated, "a skipped exit must be staged on copies"
                        unit_skipped = True
                        break
                    preparation_scales.append(prepared.quantity / request.quantity)
                    unit_requests.append(prepared)

                if grouped and preparation_scales:
                    first_scale = preparation_scales[0]
                    if any(
                        not isclose(scale, first_scale, rel_tol=EPSILON, abs_tol=EPSILON)
                        for scale in preparation_scales[1:]
                    ):
                        raise ValueError(
                            "adapter quantity normalization changes relative leg ratios: "
                            + ", ".join(f"{scale:.8f}" for scale in preparation_scales)
                        )
            except ValueError as exc:
                if not grouped:
                    raise
                assert group_id is not None
                prepared_positions = prepared_positions_before_unit
                prepared_cash = prepared_cash_before_unit
                prepared_exposure_prices = prepared_exposure_prices_before_unit
                prepared_bar_quantity_by_symbol = prepared_bar_quantities_before_unit
                prepared_adv_quantity_by_symbol = prepared_adv_quantities_before_unit
                self._report_group_preflight_rejection(group_id, unit_actions, ts, exc)
                continue
            if unit_skipped:
                continue

            staged_positions = unit_positions
            planning_cash = unit_cash
            planning_exposure_prices = unit_exposure_prices
            planned_bar_quantity_by_symbol = unit_bar_quantities
            planned_adv_quantity_by_symbol = unit_adv_quantities
            requests.extend(unit_requests)
        return requests

    def _on_dated_contract(
        self,
        request: OrderRequest,
        ts: datetime,
        switches: Mapping[str, _LiveSwitch] | None,
    ) -> OrderRequest:
        """``request`` sent to its dated contract when its symbol rolls.

        An exit goes to the contract the position holds, an entry to the one
        the schedule names for the bar it fills on: the switch's for a
        symbol in ``switches``, else the one of the bar starting at ``ts``. An
        add to a position on another contract would split the position
        across two, so it raises ``ValueError``.
        """
        symbol = request.symbol
        if symbol not in self._rolled:
            return request
        instrument = self._instruments[symbol]
        position = self._positions.get(symbol)
        held = instrument.held_contract(position.entry_at) if position is not None else None
        if request.position_effect in ("reduce", "close"):
            if held is None:
                raise ValueError(f"{symbol} exit planned with no position held")
            contract = held
        else:
            switch = (switches or {}).get(symbol)
            contract = switch.contract if switch is not None else instrument.rolled_contract(ts)
            if (
                request.position_effect == "add"
                and switch is None
                and held is not None
                and held != contract
            ):
                raise ValueError(
                    f"{symbol} adds on {contract} to a position held on {held}, which has "
                    "not rolled"
                )
        return self._executor.on_contract(request, contract[-6:])

    def _execute_live_decision(
        self,
        intent: StrategyDecision,
        bars: dict[str, dict[str, float]],
        ts: datetime,
        *,
        apply_volume_limit: bool = True,
        lagged_adv_by_symbol: dict[str, float] | None = None,
        switches: Mapping[str, _LiveSwitch] | None = None,
        on_queued: Callable[[], None] | None = None,
    ) -> bool:
        """Persist a deterministic order queue, then advance it serially.

        ``on_queued`` runs right before the checkpoint that first holds the
        queue, or the target rebalance, so that checkpoint also holds what it
        sets, before any of it goes out. Intents refused, or that leave nothing
        to send, return without it; a target always runs it, though its legs
        are planned after and there may be none.

        With ``switches`` (``_live_switches``) the queue follows the switch
        bar: an intent for a switched symbol that carries a price is skipped
        (``contract_roll``), its exits go to the contract its position holds,
        what they leave of the position rolls (``_roll_legs``) and its entries
        go to the switch's contract. The queue is every exit, the rolls'
        closes, their opens, then every entry, and each order waits for the
        switch bar's start (``not_before``). A target rebalance waits for the
        next bar, whose leg is planned from the rolled book.
        """
        if self._flatten_at is None:
            # A flatten that waited on its halt's cancellation exits a halted account.
            intent = self._without_halted_account(intent)
        switches = {} if self._halted or not switches else dict(switches)
        if not intent and not switches:
            return True

        if isinstance(intent, PortfolioWeights):
            if self._live_rebalance is not None:
                raise RuntimeError("cannot replace an active live rebalance")
            self._live_rebalance = LiveRebalance(
                targets=intent,
                reference_prices={
                    symbol: float(bar["close"])
                    for symbol, bar in bars.items()
                    if bar.get("close") is not None
                },
                reference_volumes={
                    symbol: (float(bar["volume"]) if bar.get("volume") is not None else None)
                    for symbol, bar in bars.items()
                },
                lagged_adv_by_symbol=dict(lagged_adv_by_symbol or {}),
                decided_at=ts,
            )
            if on_queued is not None:
                on_queued()
            self._persist_state()
            if switches:
                # The roll goes first (_queue_due_rolls); the next bar replans.
                return False
            return self._continue_live_rebalance(
                bars,
                ts,
                lagged_adv_by_symbol=lagged_adv_by_symbol,
            )

        if switches:
            intent, skipped = skip_switched_prices(ts, intent, switches, self._symbols[0])
            if self._on_runtime_event:
                for runtime_event in skipped:
                    self._on_runtime_event(runtime_event)
        try:
            requests = (
                self._plan_live_orders(
                    intent,
                    bars,
                    ts,
                    apply_volume_limit=apply_volume_limit,
                    lagged_adv_by_symbol=lagged_adv_by_symbol,
                    switches=switches,
                )
                if intent
                else []
            )
            rolls = self._roll_legs(switches, requests, bars, sequence_start=len(requests))
        except RollUnavailableError as exc:
            self._halt_live(
                title="Roll Incomplete",
                message=f"{exc}. See Roll Incomplete in the operational runbook",
            )
            return False
        except ValueError as exc:
            self._halt_live(title="Live Order Preflight Rejected", message=str(exc))
            return False

        queued = [TrackedOrder(request=request) for request in requests]
        if switches:
            # The switch bar's order: every exit, the rolls' closes, their
            # opens, then every entry, so no entry goes out, or takes margin,
            # before a roll. A symbol takes one intent or a reversal, a close
            # planned before its open, so no exit moves ahead of an entry it
            # was sized after.
            legs = [leg for symbol_legs in rolls.values() for leg in symbol_legs]
            queued = [
                *(t for t in queued if t.request.position_effect in ("reduce", "close")),
                *(leg for leg in legs if leg.request.position_effect == "close"),
                *(leg for leg in legs if leg.request.position_effect == "open"),
                *(t for t in queued if t.request.position_effect in ("open", "add")),
            ]
        if not queued:
            return True
        if self._active_orders:
            raise RuntimeError("cannot enqueue a new intent while broker orders are active")
        if switches:
            not_before = max(switch.at for switch in switches.values())
            for tracked in queued:
                tracked.not_before = not_before
        self._queued_at, self._store_failed_at = self._utc_now(), None
        self._active_orders.extend(queued)
        # Marked before the write, so legs a failed write leaves queued are still
        # judged. Assigned, not added: the queue was empty, so any older id is stale.
        self._unstarted_groups = {
            tracked.request.group_id for tracked in queued if tracked.request.group_id is not None
        }
        self._entered_groups = set()
        if on_queued is not None:
            on_queued()
        self._persist_state(*queued)
        self._advance_live_orders()
        return not self._active_orders and not self._halted

    def _live_switches(self, bar_starts: Mapping[str, datetime]) -> dict[str, _LiveSwitch]:
        """The rolled symbols whose bar after the one starting at ``bar_starts`` is on
        another contract than that bar or than the position held, or that are
        owed a roll's open.

        The schedule says so in advance, so the bar the decision follows is
        enough. A position on another contract than the next bar's, also one
        a missed switch left behind, rolls to it, and a series a roll left
        flat (``_owed_roll_opens``) reopens on it.
        """
        switches: dict[str, _LiveSwitch] = {}
        for symbol, start in bar_starts.items():
            if symbol not in self._rolled:
                continue
            instrument = self._instruments[symbol]
            following = self._next_bar_start(symbol, pd.Timestamp(start))
            contract = instrument.rolled_contract(following)
            position = self._positions.get(symbol)
            if (
                contract != instrument.rolled_contract(start)
                or (
                    position is not None and instrument.held_contract(position.entry_at) != contract
                )
                or symbol in self._owed_roll_opens
            ):
                switches[symbol] = _LiveSwitch(contract, following.to_pydatetime())
        return switches

    def _resolve_switch_contracts(self, switches: Mapping[str, _LiveSwitch]) -> None:
        """Look up the venue symbols a switch's orders need before anything decides.

        A lookup the venue leaves unanswered raises ``BrokerUnavailableError``
        before the strategy is called or anything is queued, so the cycle
        fails as an outage and the next poll decides the bar afresh; the
        executor keeps each answer. One the venue refuses is left to the
        order it fails (``Roll Incomplete`` or a preflight halt).
        """
        for symbol, switch in switches.items():
            position = self._positions.get(symbol)
            contracts = {switch.contract}
            if position is not None:
                contracts.add(self._instruments[symbol].held_contract(position.entry_at))
            for contract in sorted(contracts):
                with suppress(ValueError):
                    self._executor.dated_venue_symbol(symbol, contract[-6:])

    def _roll_legs(
        self,
        switches: Mapping[str, _LiveSwitch],
        planned: Sequence[OrderRequest],
        bars: Mapping[str, Mapping[str, float]],
        *,
        sequence_start: int,
    ) -> dict[str, list[TrackedOrder]]:
        """The roll of each position a switch moves off its contract, after ``planned``.

        What ``planned`` leaves of the position: a market close on the
        contract it holds, then a market open of the same side and quantity
        on the switch's contract, taking the position's group at its fill.
        A series a roll left flat gets the open it is owed alone. The venue
        prepares each leg, but no risk limit, volume cap or minimum applies:
        the roll leaves the exposure unchanged. Raises
        ``RollUnavailableError`` when a leg cannot be prepared whole.
        """
        legs: dict[str, list[TrackedOrder]] = {}
        sequence = sequence_start
        submitted_at = self._utc_now()
        for symbol, switch in switches.items():
            position = self._positions.get(symbol)
            owed = self._owed_roll_opens.get(symbol)
            held: str | None = None
            if position is not None:
                held = self._instruments[symbol].held_contract(position.entry_at)
                if held == switch.contract:
                    continue
                exited = sum(
                    request.quantity
                    for request in planned
                    if request.symbol == symbol and request.position_effect in ("reduce", "close")
                )
                side, group_id = position.side, position.group_id
                quantity = on_quantity_grid(position.quantity - exited, self._quantity_step(symbol))
                holding = f"holds {position.quantity:g} {position.side} of {held}"
                roll = f"roll from {held} to {switch.contract}"
            elif owed is not None:
                side, quantity, group_id = owed.side, owed.quantity, owed.group_id
                holding = f"is owed the {quantity:g} {side} open of a roll whose close filled"
                roll = f"roll to {switch.contract} after its close"
            else:
                continue
            if quantity <= EPSILON:
                continue
            reference = bars.get(symbol, {}).get("close", self._last_prices.get(symbol))
            if reference is None or not isfinite(reference) or reference <= 0:
                raise RollUnavailableError(
                    f"{symbol} {holding}, which rolls to {switch.contract}, but no price sizes "
                    "the roll"
                )
            opening: Literal["buy", "sell"] = "buy" if side == "long" else "sell"
            closing: Literal["buy", "sell"] = "sell" if opening == "buy" else "buy"
            symbol_legs: list[TrackedOrder] = []
            for leg_side, effect, contract in (
                *(((closing, "close", held),) if held is not None else ()),
                (opening, "open", switch.contract),
            ):
                try:
                    request = self._executor.roll_request(
                        symbol,
                        side=leg_side,
                        quantity=quantity,
                        position_effect=effect,  # type: ignore[arg-type]
                        contract_month=contract[-6:],
                        ts=submitted_at,
                        sequence=sequence,
                    )
                    prepared = self._executor.prepare_order(
                        request, reference_price=float(reference)
                    )
                except ValueError as exc:
                    raise RollUnavailableError(
                        f"{symbol} {roll}: its {effect} leg of {quantity:g} cannot be prepared "
                        f"({exc})"
                    ) from exc
                if not isclose(prepared.quantity, quantity, rel_tol=0.0, abs_tol=EPSILON):
                    raise RollUnavailableError(
                        f"{symbol} {roll}: the venue prepares its {effect} leg as "
                        f"{prepared.quantity:g}, not the {quantity:g} it rolls"
                    )
                symbol_legs.append(
                    TrackedOrder(
                        request=prepared,
                        roll=True,
                        roll_group_id=group_id if effect == "open" else None,
                    )
                )
                sequence += 1
            legs[symbol] = symbol_legs
        return legs

    def _queue_due_rolls(self) -> None:
        """Queue the roll of each rolled position its last bar's successor moves off its contract,
        and the open a roll owes a series its close left flat.

        The decision on that bar queues a roll with its own orders; this
        queues one no decision did: none was made, or working orders or a
        target rebalance held it back. An owed open is one a halt kept from
        going out or filling. Live only, never on a halted account, with
        nothing queued, and after a reset only once a reconciliation round
        matched the book.
        """
        if (
            self._executor.simulation
            or self._halted
            or self._active_orders
            or self._resume_unverified
        ):
            return
        starts = {
            symbol: self._last_bar_ts[symbol]
            for symbol in sorted(self._rolled & {*self._positions, *self._owed_roll_opens})
            if symbol in self._last_bar_ts
        }
        due = {
            symbol: switch
            for symbol, switch in self._live_switches(starts).items()
            if symbol in self._owed_roll_opens
            or self._instruments[symbol].held_contract(self._positions[symbol].entry_at)
            != switch.contract
        }
        if not due:
            return
        logger.info("Queueing the rolls no decision queued: %s", sorted(due))
        try:
            self._execute_live_decision(
                [],
                {
                    symbol: {"close": self._last_prices[symbol]}
                    for symbol in due
                    if symbol in self._last_prices
                },
                max(starts[symbol] for symbol in due),
                switches=due,
            )
        except BrokerUnavailableError:
            if self._active_orders:
                raise
            # A contract lookup went unanswered and nothing was queued. The
            # next poll tries again, and the periodic reconciliation, which
            # reads the same contracts, counts the outage.
            logger.warning("Rolls of %s not queued: broker unavailable", sorted(due), exc_info=True)

    def _queue_next_live_rebalance_order(
        self,
        bars: dict[str, dict[str, float]],
        ts: datetime,
        *,
        lagged_adv_by_symbol: dict[str, float] | None = None,
    ) -> bool:
        """Recalculate one target leg from a coherent completed-bar snapshot."""
        batch = self._live_rebalance
        if batch is None:
            return False
        if self._active_orders:
            raise RuntimeError("cannot replan live targets while an order is active")

        if batch.execution_bar_ts != ts:
            batch.filled_bar_quantity_by_symbol.clear()
        batch.execution_bar_ts = ts
        batch.reference_prices = {
            symbol: float(bar["close"])
            for symbol, bar in bars.items()
            if bar.get("close") is not None and float(bar["close"]) > 0
        }
        batch.reference_volumes = {
            symbol: (float(bar["volume"]) if bar.get("volume") is not None else None)
            for symbol, bar in bars.items()
        }
        batch.lagged_adv_by_symbol = dict(lagged_adv_by_symbol or {})
        # While paused, only the reductions are planned: one the volume limit
        # caps defers to the next bar as it does unpaused, and the entries,
        # never sent, hold nothing up. With no reduction left the rebalance
        # ends, recording the entries it withheld.
        withheld: set[str] | None = set() if self._entries_paused else None
        required_symbols = set(self._positions)
        if withheld is None:
            required_symbols |= {
                symbol for symbol, weight in batch.targets.weights.items() if abs(weight) > EPSILON
            }
        try:
            missing = sorted(required_symbols - set(batch.reference_prices))
            if missing:
                raise ExecutionPriceUnavailableError(missing)
            requests = self._plan_live_orders(
                batch.targets,
                bars,
                ts,
                lagged_adv_by_symbol=lagged_adv_by_symbol,
                used_bar_quantity_by_symbol=batch.filled_bar_quantity_by_symbol,
                sequence_start=batch.next_sequence,
                withheld_entries=withheld,
            )
        except ExecutionUnavailableError as exc:
            if batch.delay_bars >= self._max_rebalance_delay_bars:
                self._halt_live(
                    title="Live Rebalance Delay Exceeded",
                    message=(
                        "PortfolioWeights exceeded "
                        f"max_rebalance_delay_bars={self._max_rebalance_delay_bars} "
                        f"for {list(exc.symbols)} at {ts}: {exc}"
                    ),
                )
                return False
            batch.delay_bars += 1
            logger.info(
                "Deferring live PortfolioWeights at %s (%d/%d bars): %s",
                ts,
                batch.delay_bars,
                self._max_rebalance_delay_bars,
                exc,
            )
            if self._on_runtime_event:
                self._on_runtime_event(
                    RuntimeEvent(
                        ts=ts,
                        event_type="decision_skipped",
                        detail={
                            "reason": "rebalance_deferred",
                            "symbols": list(exc.symbols),
                            "delay_bars": batch.delay_bars,
                            "max_rebalance_delay_bars": self._max_rebalance_delay_bars,
                            "message": str(exc),
                        },
                    )
                )
            self._persist_state()
            return False
        except ValueError as exc:
            self._halt_live(title="Live Rebalance Replan Rejected", message=str(exc))
            return False
        if not requests:
            self._live_rebalance = None
            self._failed_rebalance_symbols.clear()
            self._persist_state()
            if withheld:
                symbols = sorted(withheld)
                message = (
                    f"target rebalance ended with its reductions done; {', '.join(symbols)} "
                    "not opened or added while entries are paused"
                )
                logger.info("Rebalance entries withheld: %s", message)
                if self._on_runtime_event:
                    self._on_runtime_event(
                        RuntimeEvent(
                            ts=ts,
                            event_type="decision_skipped",
                            detail={
                                "reason": "entries_paused",
                                "symbols": symbols,
                                "message": message,
                            },
                        )
                    )
            return False

        tracked = TrackedOrder(request=requests[0])
        batch.next_sequence += 1
        self._queued_at, self._store_failed_at = self._utc_now(), None
        self._active_orders.append(tracked)
        self._persist_state(tracked)
        return True

    def _continue_live_rebalance(
        self,
        bars: dict[str, dict[str, float]],
        ts: datetime,
        *,
        lagged_adv_by_symbol: dict[str, float] | None = None,
    ) -> bool:
        """Advance serial target legs using only one current market snapshot.

        Returns whether the rebalance is complete. A leg that fails or is
        refused ends it short of its targets (``_stop_live_rebalance``).
        """
        self._rebalance_bar = ts
        try:
            while self._live_rebalance is not None and not self._active_orders and not self._halted:
                if not self._queue_next_live_rebalance_order(
                    bars,
                    ts,
                    lagged_adv_by_symbol=lagged_adv_by_symbol,
                ):
                    break
                self._advance_live_orders()
        finally:
            self._rebalance_bar = None
        return self._live_rebalance is None and not self._active_orders and not self._halted

    def _timed_order_call[T](self, callback: Callable[[], T]) -> T:
        started = perf_counter()
        try:
            return callback()
        finally:
            self._cycle_order_seconds += perf_counter() - started

    def _advance_live_orders(self, *, submit_planned: bool = True, restoring: bool = False) -> None:
        """Poll or submit the head order; dependent orders stay serialized.

        A requested flatten does this work itself, reading, booking and
        cancelling every tracked order. Done here first, a timeout, a venue
        cancel or a fill past a risk limit would halt the account, which then
        refuses the flatten and leaves its positions open, and a queued order
        would go out ahead of it.

        ``submit_planned`` False places no queued order. ``restoring`` is the
        startup restore, where an answer that does not apply fails closed.
        """
        while self._active_orders and (
            not self._halted
            or self._has_active_recovery_orders()
            or self._active_orders[0].cancel_requested
            or self._active_orders[0].status == "cancel_pending"
        ):
            if not restoring and self._flatten_cancels_this_cycle():
                return
            tracked = self._active_orders[0]
            request = tracked.request
            # The engine's own cancels finish here, as does any cancel of an
            # order a halt owns. One the venue started on its own is polled
            # below and fails the order when it ends, as any venue cancel does.
            if tracked.cancel_requested or (
                self._halted
                and tracked.status == "cancel_pending"
                and not _is_recovery_exit(request)
            ):
                try:
                    self._cancel_tracked_order(tracked)
                except ReportNotAppliedError as exc:
                    # The cancel went out regardless. A halt has stopped
                    # trading already. Otherwise what the venue holds is
                    # unknown, unless the cancel's own answer applied and
                    # ended the order: then it ends as any cancel does.
                    if self._halted:
                        self._alert_unapplied_while_halted(exc)
                    elif tracked in self._active_orders:
                        self._halt_live(title="Order Reconciliation Failed", message=str(exc))
                        return
                    else:
                        self._alert_unapplied(exc)
                except Exception:
                    # Booked, but not recorded, as in a store outage. An order
                    # the answer ended still ends below, alerting, before the
                    # error fails the cycle: the bar the next poll retries
                    # would otherwise replan the leg and send it again.
                    if tracked not in self._active_orders:
                        self._end_engine_cancelled(tracked)
                    raise
                if not self._end_engine_cancelled(tracked):
                    return
                continue
            polled = tracked.placement_attempted
            if not polled:
                # On a lost broker session nothing is sent: the order stays
                # planned in the checkpoint for the process that logs in next.
                if not submit_planned or self._session_lost is not None:
                    return
                # A contract switch's orders wait for the switch bar.
                if tracked.not_before is not None and self._utc_now() < tracked.not_before:
                    return
                if self._halt_on_entry_behind_unfilled_close(
                    tracked
                ) or self._halt_on_unfunded_roll(tracked):
                    return
                if self._drop_paused_entry(tracked) or self._drop_unfunded_entry(tracked):
                    continue
                # Persist placement-attempted before network I/O. A crash in
                # the following call is recovered by client-order lookup and
                # never blindly retried.
                attempted_at = self._clock()
                if attempted_at.tzinfo is None:
                    raise ValueError("clock must return a timezone-aware datetime")
                unsent = (
                    set(self._unstarted_groups),
                    set(self._entered_groups),
                    self._leg_ahead_of_bar,
                )
                tracked.placement_attempted = True
                tracked.placement_attempted_at = attempted_at.astimezone(UTC)
                # Its first leg starts a group, and its first entry enters it,
                # recorded in the same write.
                if request.group_id is not None:
                    self._unstarted_groups.discard(request.group_id)
                    if request.position_effect in ("open", "add"):
                        self._entered_groups.add(request.group_id)
                if self._live_rebalance is not None and self._rebalance_bar is None:
                    self._leg_ahead_of_bar = True
                try:
                    self._persist_state(tracked)
                except Exception:
                    # Nothing was sent, so nothing may read it as sent: a later
                    # poll would look it up, find nothing and halt as ambiguous.
                    tracked.placement_attempted = False
                    tracked.placement_attempted_at = None
                    self._unstarted_groups, self._entered_groups, self._leg_ahead_of_bar = unsent
                    raise
                try:
                    report = self._timed_order_call(
                        lambda request=request: self._executor.submit_order(request)
                    )
                except Exception as exc:
                    # The order may rest at the venue, so its status stays
                    # unresolved. The error is written now, since the checkpoint
                    # leaves it out and the lookup below may fail the cycle. A
                    # failed write keeps the row carried and must not stop the
                    # lookup that resolves the order or halts.
                    tracked.error = f"{type(exc).__name__}: {exc}"
                    report = None
                    try:
                        self._persist_state(tracked)
                    except Exception as write_exc:
                        logger.warning(
                            "Placement error of %s not yet written: %s",
                            request.client_order_id,
                            write_exc,
                        )
                if report is None:
                    report = self._timed_order_call(
                        lambda request=request: self._executor.find_order(request)
                    )
                    if report is None:
                        # Genuinely unknown broker state (not a confirmed
                        # rejection) — always halt the whole account, even
                        # for a grouped leg, rather than risk losing track
                        # of an order that may still be live at the venue.
                        self._halt_live(
                            title="Ambiguous Order Placement",
                            message=(
                                f"{request.symbol} qty={request.quantity:.4f} client_order_id="
                                f"{request.client_order_id} was not found after placement failure"
                            ),
                            order=tracked,
                        )
                        return
            else:
                try:
                    if tracked.order_id:
                        report = self._timed_order_call(
                            lambda request=request, order_id=tracked.order_id: (
                                self._executor.get_order(request, order_id)
                            )
                        )
                    else:
                        report = self._timed_order_call(
                            lambda request=request: self._executor.find_order(request)
                        )
                except ValueError as exc:
                    self._status_unread_since = None
                    self._poll_answer_not_applied(
                        tracked, tracked.order_id, exc, restoring=restoring
                    )
                    return
                except BrokerSessionLostError:
                    # Neither a timeout's cancel nor the unread bound: no call
                    # goes through on the session, and the run ends for a new
                    # login, which reads the order afresh.
                    raise
                except Exception as exc:
                    if not self._live_order_timed_out(tracked):
                        # The cycle fails and the next one reads again. Either
                        # way the poll error names the order: an unanswered
                        # read only alerts, any other error halts once it
                        # persists (``_answer_poll_error``), and both halt
                        # once they have lasted too long.
                        failure = (
                            f"{request.symbol} order_id={tracked.order_id or 'unassigned'} "
                            f"status unavailable ({type(exc).__name__}: {exc})"
                        )
                        if self._halt_status_unread_too_long(tracked, failure):
                            return
                        raise RuntimeError(failure) from exc
                    logger.exception(
                        "Order status unavailable after local timeout: %s",
                        request.client_order_id,
                    )
                    self._cancel_timed_out_order(tracked, None, status_error=exc)
                    return
                self._status_unread_since = None
                if report is None:
                    # Same reasoning as "Ambiguous Order Placement" above:
                    # unknown broker state always halts, group or not.
                    self._halt_live(
                        title="Ambiguous Restored Order",
                        message=(
                            f"{request.symbol} client_order_id={request.client_order_id} "
                            "was placement-attempted but cannot be found"
                        ),
                        order=tracked,
                    )
                    return

            try:
                self._apply_order_report(tracked, report)
            except ValueError as exc:
                # A placement's answer still raises, before anything changed,
                # and the next poll retries it here.
                if not polled:
                    raise
                self._poll_answer_not_applied(
                    tracked,
                    tracked.order_id or report.order_id,
                    exc,
                    restoring=restoring,
                )
                return
            except Exception:
                # Booked, but not recorded, as in a store outage. A failed
                # order still ends its group or rebalance, and alerts, before
                # the error fails the cycle: the bar the next poll retries
                # would otherwise replan the leg and send it again.
                if tracked in self._active_orders or report.status not in ("cancelled", "rejected"):
                    raise
                self._fail_reported_order(tracked, report)
                raise
            if self._post_fill_risk_halted():
                return
            if report.status == "cancel_pending":
                # The venue is cancelling it on its own; its outcome is polled,
                # and one that reverts to working is under its timeout again.
                self._alert_overdue(tracked)
                return
            if report.status in ("cancelled", "rejected"):
                if self._fail_reported_order(tracked, report):
                    return
                continue
            if report.status != "filled" and self._live_order_timed_out(tracked):
                self._cancel_timed_out_order(tracked, report)
                return
            if report.status != "filled":
                self._alert_overdue(tracked)
                return

    def _end_engine_cancelled(self, tracked: TrackedOrder) -> bool:
        """Act on how a pass of the engine's cancel left ``tracked``; returns whether to go on.

        Going on means advancing the next order in the queue.
        """
        if self._post_fill_risk_halted():
            return False
        if tracked in self._active_orders or tracked.status not in ("cancelled", "rejected"):
            return False
        # On a halted account the cancel was the halt's or the exit's own
        # timeout's, which a restart leaves no way to tell apart; a recovery
        # exit's position stays open either way, so it is recorded, and a
        # strategy order's end was the halt's to name.
        if self._halted:
            if _is_recovery_exit(tracked.request):
                self._report_exit_a_halt_ended(tracked, in_halt_pass=False)
                return True
            return False
        # Over age, the order fails as its timeout would have failed it,
        # whichever cancel this was: a timeout's cancel the venue only
        # acknowledged, or one a restart came between, ends here, and drops a
        # flatten request. A younger order's cancel was a flatten's or a
        # failed group's, each alerting on its own, as are the cancels of a
        # flatten still waiting on them.
        if self._flatten_request is not None or not self._live_order_timed_out(tracked):
            return False
        return not self._fail_group_or_halt(
            tracked, title="Order Timeout", message=_timeout_message(tracked)
        )

    def _alert_overdue(self, tracked: TrackedOrder) -> None:
        """Alert an order no engine cancel is ending once it outlasts its bound.

        The bound is its timeout, which only a cancel the venue started on
        its own outlasts, or one bar without one: the strategy has then
        skipped a decision behind it. The engine keeps waiting rather than
        cancelling or halting. A venue's own cancel is the venue's to finish,
        and an order without a timeout was left to the venue to end.
        """
        timeout = self._live_order_timeout_seconds
        venue_cancelling = tracked.status == "cancel_pending"
        if timeout is not None and not venue_cancelling:
            return
        bound = f"its {timeout}s timeout" if timeout is not None else f"a {self._timeframe} bar"
        attempted_at = tracked.placement_attempted_at
        assert attempted_at is not None
        limit = timedelta(seconds=timeout) if timeout is not None else self._interval_delta
        if self._utc_now() - attempted_at < limit:
            return
        if venue_cancelling:
            self._alert_stuck(
                tracked,
                "the venue has not finished a cancel it started",
                f"past {bound}; the engine waits for it",
                "cancel unconfirmed",
            )
        else:
            self._alert_stuck(
                tracked,
                "still working",
                f"past {bound} with no live_order_timeout_seconds to cancel it",
                "order unfilled",
            )

    def _alert_stuck(self, tracked: TrackedOrder, problem: str, detail: str, short: str) -> None:
        """Alert ``tracked`` as a lasting problem until it ends, which resolves the alert.

        ``problem`` alone makes a later firing the same alert, so its
        details may change between cycles without alerting again.
        """
        request = tracked.request
        self._alerts.fire(
            "order_stuck",
            f"order_id={tracked.order_id or 'unassigned'} ({tracked.status}): "
            f"{problem}; {detail}; no strategy decision runs while it is tracked",
            symbol=request.symbol,
            subject=request.client_order_id,
            content=problem,
            key=f"{request.symbol} {short}",
        )

    def _fail_reported_order(self, tracked: TrackedOrder, report: ExecutionReport) -> bool:
        """Fail an order the venue reported cancelled or rejected; returns whether that halted."""
        message = (
            f"{tracked.request.symbol} order_id={report.order_id or 'unassigned'} "
            f"filled={report.filled_quantity:.4f}/{report.requested_quantity:.4f}"
        )
        if report.rejection_reason:
            message += f"; venue: {report.rejection_reason}"
        if report.account_fault:
            message += "; the venue refused the account, not only this order"
        return self._fail_group_or_halt(
            tracked,
            title=f"Order {report.status.title()}",
            message=message,
            account_fault=report.account_fault,
        )

    def _poll_answer_not_applied(
        self, tracked: TrackedOrder, order_id: str, error: ValueError, *, restoring: bool
    ) -> None:
        """Alert a polled answer that does not apply to its order, whether read or applied.

        The order may still be working, so it stays tracked and under its
        timeout, and the rest of the cycle goes on. A restore at startup
        fails closed instead, naming the order, unless the order is past its
        timeout: then its cancel goes out, as on a running account.
        """
        self._note_unappliable(tracked)
        failure = _report_failure(tracked.request, order_id, error)
        timed_out = self._live_order_timed_out(tracked)
        if restoring and not timed_out:
            raise ValueError(failure) from error
        self._alert_report_not_applied(
            tracked,
            f"{failure}; "
            + (
                "cancelling it at its timeout"
                if timed_out
                else "the order stays tracked and is polled again next cycle"
            ),
        )
        if timed_out:
            self._cancel_timed_out_order(tracked, None, status_error=error)

    def _halt_on_entry_behind_unfilled_close(self, tracked: TrackedOrder) -> bool:
        """Halt instead of sending an ``open`` while the book still holds its symbol.

        An open is planned against a book that the orders queued ahead of it
        leave flat: a reversal's entry depends on its close filling. The close
        can end short of that in many ways (rejected, cancelled, expired, timed
        out, partly filled), and one closing a grouped position fails only its
        group, so the queue would go on to the entry and leave both sides open.
        Judging the dependency from the ledger as the entry is about to go out
        covers every one of those ends, and a restart between the legs. The
        halt drops the unsent entry. A roll's legs halt as ``Roll Incomplete``
        instead: its close when the ledger no longer holds what it closes,
        its open while the symbol is held. Returns whether it halted.
        """
        request = tracked.request
        held = self._positions.get(request.symbol)
        if tracked.roll:
            # A roll's close may only close what the ledger holds, and its
            # open goes out only once that close left the symbol flat.
            if request.position_effect == "close" and not self._reduces_held_position(request):
                cause = "the ledger no longer holds what it closes"
            elif request.position_effect == "open" and held is not None:
                cause = "the close leg did not leave the symbol flat"
            else:
                return False
            self._halt_roll_incomplete(request, f"not submitted: {cause}")
            return True
        if request.position_effect != "open" or held is None:
            return False
        self._halt_live(
            title="Entry Behind Unfilled Close",
            message=(
                f"{request.symbol} {request.side} {request.quantity:g} to open not submitted: "
                f"the book still holds {held.side} {held.quantity:g}, so the close queued "
                "ahead of it did not fill"
            ),
        )
        return True

    def _drop_paused_entry(self, tracked: TrackedOrder) -> bool:
        """Drop an unsubmitted entry, with its group, while entries are paused.

        A group is judged once, before its first leg goes out, for the hedge
        reason ``_drop_unfunded_entry`` gives; a started group finishes. A
        target rebalance queues no entry while paused, so one dropped here was
        queued before the pause; the rebalance carries on, as replanning
        while paused plans only its reductions. A dropped exit stops it.
        Returns whether anything was dropped.
        """
        if not self._entries_paused or tracked.roll:
            # A roll's open is not an entry: dropping it would leave the
            # strategy flat without deciding to be.
            return False
        group_id = tracked.request.group_id
        if group_id is None:
            legs = [tracked]
        elif group_id in self._unstarted_groups:
            legs = [order for order in self._active_orders if order.request.group_id == group_id]
        else:
            return False
        if all(self._reduces_held_position(leg.request) for leg in legs):
            return False
        scope = "other orders remain eligible"
        if self._live_rebalance is not None and any(
            leg.request.position_effect in ("reduce", "close") for leg in legs
        ):
            # Replanning would queue the same exit again.
            self._stop_live_rebalance()
            scope = "the target rebalance stopped"
        if group_id is not None:
            self._unstarted_groups.discard(group_id)
            scope = f"group {group_id!r} dropped whole"
        failure = self._drop_unsent(legs)
        for leg in legs:
            request = leg.request
            message = (
                f"{request.side} {request.quantity:g} to {request.position_effect} "
                f"not submitted while entries are paused; {scope}"
            )
            logger.info("Dropped %s order: %s", request.symbol, message)
            if self._on_runtime_event:
                self._on_runtime_event(
                    RuntimeEvent(
                        ts=self._utc_now(),
                        event_type="decision_skipped",
                        symbol=request.symbol,
                        detail={
                            "reason": "entries_paused",
                            "group_id": group_id,
                            "position_effect": request.position_effect,
                            "quantity": request.quantity,
                            "message": message,
                        },
                    )
                )
        if failure is not None:
            raise failure
        return True

    def _drop_unsent(self, legs: list[TrackedOrder]) -> Exception | None:
        """Cancel unsent ``legs`` locally in one write; returns the write's failure, if any.

        They leave the queue before the write, so a failed write leaves no leg
        to go out, and the caller still reports the drop before raising it.
        """
        for leg in legs:
            leg.status = "cancelled"
            self._active_orders.remove(leg)
        try:
            self._persist_state(*legs)
        except Exception as exc:
            return exc
        return None

    def _take_unsent_group_legs(self, tracked: TrackedOrder) -> list[TrackedOrder]:
        """Take the unsent legs of a failed ``tracked``'s group off the queue, cancelled.

        The caller writes them with ``tracked``'s own row: a later write that
        failed would leave a restart to find them queued, and they would go
        out alone, unhedged. Every path ending a grouped order so fails its
        group, halts or flattens the account, each of which drops them too,
        except for an exit of a flatten closing the account, whose other
        exits keep going.
        """
        group_id = tracked.request.group_id
        if group_id is None or self._executor.simulation:
            return []
        if (self._halted or self._flatten_at is not None) and _is_recovery_exit(tracked.request):
            return []
        legs = [
            leg
            for leg in self._active_orders
            if leg.request.group_id == group_id and not leg.placement_attempted
        ]
        for leg in legs:
            leg.status = "cancelled"
            self._active_orders.remove(leg)
        if legs:
            logger.warning(
                "Group %r: %s ended %s; unsent %s dropped",
                group_id,
                tracked.request.client_order_id,
                tracked.status,
                ", ".join(leg.request.client_order_id for leg in legs),
            )
        return legs

    def _reduces_held_position(self, request: OrderRequest) -> bool:
        """Whether ``request`` only reduces the ledger position it trades against.

        Its position effect alone is not enough: an exit is sized at planning
        against a staged book that may include an entry dropped since, and
        sent as sized it would cross the position.
        """
        position = self._positions.get(request.symbol)
        return (
            request.position_effect in ("reduce", "close")
            and position is not None
            and request.side == ("sell" if position.side == "long" else "buy")
            and request.quantity <= position.quantity + EPSILON
        )

    def _drop_unfunded_entry(self, tracked: TrackedOrder) -> bool:
        """Drop an unsubmitted entry the broker's free balance cannot fund.

        The ledger sizes every order and is never overwritten from the broker,
        so cash that left the account (a withdrawal, a loss booked outside the
        ledger, another strategy on the account) would still size entries, and
        a margin venue may accept such an order at a higher effective leverage
        than the strategy sized for. The requirement is the initial margin the
        entry adds plus its costs, less what exits queued ahead of it release
        (``_margin_needed_up_front``). An unreadable balance drops the entry
        too. Exits are never checked on their own, and the orders queued
        after a dropped entry still go out.

        A group is checked once, at its first leg, since its legs go out
        serially and withholding a later leg would leave the earlier ones
        unhedged. A refused group is cancelled whole before any leg is sent.
        Returns whether anything was dropped.
        """
        request = tracked.request
        group_id = request.group_id
        if tracked.roll:
            return False  # judged by _halt_on_unfunded_roll
        if group_id is None:
            if request.position_effect not in ("open", "add"):
                return False
            legs = [tracked]
            subject = request.symbol
        else:
            if group_id not in self._unstarted_groups:
                return False
            legs = [order for order in self._active_orders if order.request.group_id == group_id]
            if all(leg.request.position_effect in ("reduce", "close") for leg in legs):
                return False
            subject = f"group {group_id!r}"
        adapter = self._executor.get_order_adapter(request.symbol)
        if not callable(getattr(adapter, "get_balance", None)):
            logger.warning(
                "Free balance check skipped for the %s entry: order adapter has no "
                "get_balance capability",
                subject,
            )
            return False
        entry_symbols = {
            leg.request.symbol for leg in legs if leg.request.position_effect in ("open", "add")
        }
        currency = self._currency
        required: float | None = None
        free: float | None = None
        error: Exception | None = None
        try:
            required = self._margin_needed_up_front(legs)
        except Exception as exc:
            error = exc
        else:
            try:
                balance = self._timed_order_call(lambda: adapter.get_balance(currency))
                free = float(balance["free"])
                if not isfinite(free):
                    raise ValueError(f"free balance is not finite: {free}")
            except BrokerSessionLostError:
                # Not an unfunded entry: it stays queued, and the process that
                # logs in next drops it as planned before the restart.
                raise
            except Exception as exc:
                free, error = None, exc
            else:
                if free + EPSILON >= required:
                    self._unfunded_entry_alerts = {
                        key for key in self._unfunded_entry_alerts if key[1] not in entry_symbols
                    }
                    return False

        scope = "other orders remain eligible"
        if self._live_rebalance is not None:
            # Replanning would queue the same leg again; the next bar's
            # decision replans the targets from the current book.
            self._stop_live_rebalance()
            scope = "the target rebalance stopped"
        if group_id is not None:
            scope = f"group {group_id!r} cancelled, other groups unaffected"
            self._unstarted_groups.discard(group_id)
        write_failure = self._drop_unsent(legs)
        if group_id is None:
            what = f"{request.side} {request.quantity:g} to {request.position_effect}"
            needs = "needs"
        else:
            what, needs = f"{len(legs)} legs", "need"
        failure = f"{type(error).__name__}: {error}"
        if required is None:
            reason, title = "free_balance_unavailable", "Unpriced Entry"
            outcome = f"{what} could not be priced ({failure})"
        elif error is not None:
            reason, title = "free_balance_unavailable", "Free Balance Unavailable"
            outcome = (
                f"{what} {needs} {required:.2f} {currency} but the broker free balance "
                f"could not be read ({failure})"
            )
        else:
            reason, title = "insufficient_free_balance", "Insufficient Free Balance"
            outcome = (
                f"{what} {needs} {required:.2f} {currency} but the broker free balance "
                f"is {free:.2f} {currency}"
            )
        message = f"{outcome}; not submitted, {scope}."
        logger.warning("%s for %s: %s", title, subject, message, exc_info=error)
        if self._on_runtime_event:
            self._on_runtime_event(
                RuntimeEvent(
                    ts=self._utc_now(),
                    event_type="decision_skipped",
                    symbol=request.symbol,
                    detail={
                        "reason": reason,
                        "group_id": group_id,
                        "quantity": request.quantity if group_id is None else None,
                        "required": required,
                        "free": free,
                        "message": message,
                    },
                )
            )
        # Keyed by symbol rather than group id, which may be new every decision.
        alert_keys = {(title, symbol) for symbol in entry_symbols}
        if not alert_keys <= self._unfunded_entry_alerts:
            self._unfunded_entry_alerts |= alert_keys
            self._alerts.fire(
                "entry_unfunded",
                f"{title}: {message}",
                symbol=subject,
                key=f"{subject} {title.lower()}",
            )
        if write_failure is not None:
            raise write_failure
        return True

    def _halt_on_unfunded_roll(self, tracked: TrackedOrder) -> bool:
        """Halt instead of sending a roll's open the broker's free balance cannot fund.

        As for an entry (``_drop_unfunded_entry``), the requirement is the
        initial margin it adds plus its costs, and an unreadable balance
        counts as short. Dropping it as an entry would leave the strategy flat
        without deciding to be, so the account halts flat, its close filled.
        Returns whether it halted.
        """
        request = tracked.request
        if not tracked.roll or request.position_effect != "open":
            return False
        adapter = self._executor.get_order_adapter(request.symbol)
        if not callable(getattr(adapter, "get_balance", None)):
            return False
        currency = self._currency
        try:
            required = self._margin_needed_by(request)
            balance = self._timed_order_call(lambda: adapter.get_balance(currency))
            free = float(balance["free"])
            if not isfinite(free):
                raise ValueError(f"free balance is not finite: {free}")
        except BrokerSessionLostError:
            # The open waits, planned, for the process that logs in next.
            raise
        except Exception as exc:
            logger.warning("Roll open of %s unfunded", request.symbol, exc_info=exc)
            cause = f"its funding could not be checked ({type(exc).__name__}: {exc})"
        else:
            if free + EPSILON >= required:
                return False
            cause = (
                f"it needs {required:.2f} {currency} but the broker free balance is "
                f"{free:.2f} {currency}"
            )
        self._halt_roll_incomplete(request, f"not submitted: {cause}")
        return True

    def _halt_roll_incomplete(self, request: OrderRequest, cause: str) -> None:
        """Halt for a roll leg that did not fill, naming the leg and what the ledger holds."""
        symbol = request.symbol
        instrument = self._instruments[symbol]
        position = self._positions.get(symbol)
        holds = (
            f"the ledger holds {position.quantity:g} {position.side} of "
            f"{instrument.held_contract(position.entry_at)}"
            if position is not None
            else f"the ledger holds no {symbol} position"
        )
        self._halt_live(
            title="Roll Incomplete",
            message=(
                f"{symbol} roll's {request.position_effect} leg, {request.side} "
                f"{request.quantity:g} of {instrument.product}{request.contract_month}: {cause}; "
                f"{holds}. See Roll Incomplete in the operational runbook"
            ),
        )

    def _margin_needed_up_front(self, legs: list[TrackedOrder]) -> float:
        """Free balance *legs* need when their first entry goes out.

        Every entry leg counts, and only exits queued before the first entry
        are credited: one queued after it has released nothing yet when the
        entry is placed.
        """
        need = 0.0
        entry_reached = False
        for leg in legs:
            is_entry = leg.request.position_effect in ("open", "add")
            entry_reached = entry_reached or is_entry
            if is_entry or not entry_reached:
                need += self._margin_needed_by(leg.request)
        return need

    def _margin_needed_by(self, request: OrderRequest) -> float:
        """An order's change in initial margin plus its costs, negative for what an exit releases.

        An exit releases its quantity's initial margin, not its proceeds: a
        free balance already counts the position's unrealized PnL, so closing
        at the mark realizes nothing it did not have.
        """
        price = (
            request.limit_price
            if request.limit_price is not None
            else self._last_prices[request.symbol]
        )
        cost_model = self._get_cost_model(request.symbol)
        costs = cost_model.total_cost(price, request.quantity)
        margin = self._get_margin(request.symbol)
        spot = self._is_spot(request.symbol)
        planned_at = self._terms_times().get(request.symbol, request.submitted_at)
        if request.position_effect in ("open", "add"):
            side: Literal["long", "short"] = "long" if request.side == "buy" else "short"
            return (
                initial_requirement(
                    side, request.quantity, price, cost_model, margin, spot=spot, at=planned_at
                )
                + costs
            )
        position = self._positions.get(request.symbol)
        if position is None:
            return 0.0
        quantity = min(request.quantity, position.quantity)
        return costs - initial_requirement(
            position.side, quantity, price, cost_model, margin, spot=spot, at=planned_at
        )

    def _live_order_timed_out(self, tracked: TrackedOrder) -> bool:
        """Return whether a placement-attempted order exceeded its local timeout."""
        timeout_seconds = self._live_order_timeout_seconds
        if timeout_seconds is None:
            return False
        attempted_at = tracked.placement_attempted_at
        if attempted_at is None:
            raise RuntimeError("placement-attempted order is missing placement_attempted_at")
        now = self._clock()
        if now.tzinfo is None:
            raise ValueError("clock must return a timezone-aware datetime")
        return (now.astimezone(UTC) - attempted_at).total_seconds() >= timeout_seconds

    def _halt_status_unread_too_long(self, tracked: TrackedOrder, failure: str) -> bool:
        """Halt once ``tracked``'s status reads have failed for the span reconciliation allows.

        After ``RECONCILIATION_UNAVAILABLE_HALT_ROUNDS`` unanswered intervals
        an account with no working order halts, and a working order, which
        holds reconciliation and the drawdown check while its reads fail,
        must not stretch that. Halting rather than alerting on also ends
        refusals no retry clears that adapters classify as outages, such as
        Binance's -2015 (see ``CryptoAdapter``); nothing in the error tells
        them from a passing outage, so every failure counts alike. A halted
        account is left alone: it has nothing more to stop, and cancelling a
        recovery exit would leave its position open. Returns whether it halted.
        """
        now = self._utc_now()
        key = tracked.request.client_order_id
        if self._status_unread_since is None or self._status_unread_since[0] != key:
            self._status_unread_since = (key, now)
        unread_for = now - self._status_unread_since[1]
        bound = timedelta(
            seconds=self._reconciliation_interval_seconds
            * self.RECONCILIATION_UNAVAILABLE_HALT_ROUNDS
        )
        if self._halted or unread_for < bound:
            return False
        self._halt_live(
            title="Order Status Unavailable",
            message=(
                f"{failure} for {unread_for.total_seconds() / 60:.0f} minutes, with no "
                "drawdown check meanwhile"
            ),
        )
        return True

    def _cancel_timed_out_order(
        self,
        tracked: TrackedOrder,
        latest_report: ExecutionReport | None,
        *,
        status_error: Exception | None = None,
    ) -> None:
        """Cancel one stale live order, preserving any cumulative broker fill."""
        request = tracked.request
        order_id = (latest_report.order_id if latest_report is not None else "") or tracked.order_id
        if not order_id:
            # No order id to even attempt a cancel with — unknown broker
            # state, always halt regardless of group_id (see
            # _fail_group_or_halt's docstring).
            self._halt_live(
                title="Order Timeout Unresolved",
                message=(
                    f"{request.symbol} client_order_id={request.client_order_id} "
                    "exceeded its local timeout without a broker order id"
                    + (f"; latest status error: {status_error}" if status_error else "")
                ),
                order=tracked,
            )
            return
        # Checkpoint cancellation intent before broker I/O. A restart can
        # retry this transition by order id without resubmitting placement.
        tracked.cancel_requested = True
        self._persist_state(tracked)
        cancel_report: ExecutionReport | None = None
        try:
            cancel_report = self._send_cancel(tracked, order_id)
            self._apply_order_report(tracked, cancel_report)
        except Exception as exc:
            if cancel_report is not None and not isinstance(exc, ValueError):
                # Booked, but not recorded, as in a store outage. An order the
                # answer ended still fails, alerting, before the error fails
                # the cycle; one still working is left to the next poll.
                if tracked not in self._active_orders:
                    self._end_timeout_cancel(tracked, cancel_report)
                raise
            if isinstance(exc, ValueError):
                # The venue answered, with something that does not apply.
                self._note_unappliable(tracked)
            # The cancel attempt itself failed — still unknown broker state.
            self._halt_live(
                title="Order Timeout Cancellation Failed",
                message=(
                    f"{request.symbol} order_id={order_id} could not be confirmed cancelled: {exc}"
                    + (f"; latest status error: {status_error}" if status_error else "")
                ),
                order=tracked,
            )
            return
        self._end_timeout_cancel(tracked, cancel_report)

    def _end_timeout_cancel(self, tracked: TrackedOrder, cancel_report: ExecutionReport) -> None:
        """Fail an order its timeout's cancel ended unfilled, or leave it to finish.

        A cancel the venue has taken but not finished, as IB answers one
        PendingCancel before confirming it, keeps the order tracked with its
        cancel requested. The order poll then finishes it as Order Timeout,
        as it does after a restart, and from the pass after this one names it
        in an Order Stuck alert while the venue does not confirm it.
        """
        if self._post_fill_risk_halted() or cancel_report.status == "filled":
            return
        if cancel_report.status in ("cancelled", "rejected"):
            self._fail_group_or_halt(
                tracked, title="Order Timeout", message=_timeout_message(tracked)
            )
            return
        self._cancel_unconfirmed_since.setdefault(tracked.request.client_order_id, self._order_pass)

    def _note_unappliable(self, tracked: TrackedOrder) -> None:
        """Record an answer met that does not apply, whether or not it is alerted.

        Some are only logged or folded into a halt's alert, and still must
        not let an applied answer in the same pass, or an earlier one, read
        as the problem gone.
        """
        client_order_id = tracked.request.client_order_id
        self._report_failed_pass[client_order_id] = self._order_pass
        self._alerts.hold(
            "order_report_not_applied", symbol=tracked.request.symbol, subject=client_order_id
        )

    def _apply_order_report(
        self,
        tracked: TrackedOrder,
        report: ExecutionReport,
    ) -> None:
        """Apply only the new cumulative-fill delta, then checkpoint it.

        An order it ends unfilled or part-filled takes its group's unsent legs
        off the queue in the same checkpoint (``_take_unsent_group_legs``).
        """
        request = tracked.request
        if (
            report.client_order_id != request.client_order_id
            or report.symbol != request.symbol
            or report.side != request.side
        ):
            raise ValueError("broker report identity does not match the tracked request")
        if tracked.order_id and report.order_id != tracked.order_id:
            raise ValueError("broker order id changed during its lifecycle")
        if report.filled_quantity + EPSILON < tracked.filled_quantity:
            raise ValueError("broker cumulative filled quantity moved backwards")
        if abs(report.requested_quantity - request.quantity) > EPSILON:
            raise ValueError("broker requested quantity does not match the tracked request")
        if self._executor.fees_estimated(report.symbol) and (
            report.commission < tracked.commission - EPSILON or report.tax < tracked.tax - EPSILON
        ):
            # Re-estimated under a cost model changed since the booked part
            # was: the booked fees stand, and the change is not refunded.
            logger.warning(
                "%s order_id=%s fees estimated below those already booked (commission "
                "%.2f < %.2f, tax %.2f < %.2f): the cost model changed; nothing is refunded",
                request.symbol,
                report.order_id,
                report.commission,
                tracked.commission,
                report.tax,
                tracked.tax,
            )
            report = replace(
                report,
                commission=max(report.commission, tracked.commission),
                tax=max(report.tax, tracked.tax),
            )

        result: ExecutionResult | None = None
        off_schedule = ""
        cumulative_notional = (
            report.filled_quantity * report.average_price
            if report.average_price is not None
            else 0.0
        )
        # Float residue of two cumulative fills is not a fill of its own.
        delta_quantity = on_quantity_grid(
            report.filled_quantity - tracked.filled_quantity, self._quantity_step(report.symbol)
        )
        if delta_quantity > EPSILON:
            if report.executed_at is None:
                raise ValueError("new broker fill is missing execution time")
            delta_notional = cumulative_notional - tracked.filled_notional
            if delta_notional <= 0:
                raise ValueError("broker cumulative fill notional moved backwards")
            delta_tax = report.tax - tracked.tax
            if delta_tax < -EPSILON:
                raise ValueError("broker cumulative execution costs moved backwards")
            fill_at = report.executed_at
            if (
                tracked.not_before is not None
                and tracked.not_before - self.NOT_BEFORE_CLOCK_SKEW <= fill_at < tracked.not_before
            ):
                # Sent once this clock reached the switch bar, it filled in
                # that bar: a stamp just before it is the venue's clock.
                fill_at = tracked.not_before
            adv_session = self._fill_adv_session(report.symbol, fill_at)
            held_before = self._positions.get(report.symbol)
            fill = Fill(
                symbol=report.symbol,
                side="long" if report.side == "buy" else "short",
                price=delta_notional / delta_quantity,
                quantity=delta_quantity,
                commission=report.commission - tracked.commission,
                # WHY: the broker price already embeds slippage; it is
                # measured as the order's implementation shortfall instead.
                slippage=0.0,
                tax=max(0.0, delta_tax),
            )
            self._cash, result = apply_execution_fill(
                self._positions,
                self._cash,
                fill,
                fill_at,
                order_side=report.side,
                cost_model=self._get_cost_model(report.symbol),
                spot=self._is_spot(report.symbol),
                margin=self._get_margin(report.symbol),
                reason=request.reason,
                group_id=tracked.roll_group_id if tracked.roll else request.group_id,
                time_in_force=request.time_in_force,
                quantity_step=self._quantity_step(report.symbol),
            )
            if report.symbol in self._rolled:
                instrument = self._instruments[report.symbol]
                contract = f"{instrument.product}{request.contract_month}"
                result.events[:] = [replace(event, contract=contract) for event in result.events]
                position = self._positions.get(report.symbol)
                if position is not None:
                    # Around a switch the last bar may price another contract
                    # than the one held, and marked by it the position would
                    # book the spread as PnL: its fill marks it until the
                    # next bar.
                    self._last_prices[report.symbol] = fill.price
                    # A position on again settles any open a roll owed.
                    self._owed_roll_opens.pop(report.symbol, None)
                elif (
                    tracked.roll and request.position_effect == "close" and held_before is not None
                ):
                    # The roll's close left the series flat: its open is owed
                    # until it fills, whatever halts the account before then.
                    # The queue sends every exit of its batch, and lets it
                    # end, before the roll's close goes out, so flat here is
                    # the roll's own outcome.
                    self._owed_roll_opens[report.symbol] = OwedRollOpen(
                        held_before.side, request.quantity, held_before.group_id
                    )
                if request.position_effect in ("open", "add") and position is not None:
                    # The ledger takes a position's contract from its entry
                    # time, so a fill stamped in another contract's session
                    # would send its later orders there.
                    stamped = instrument.held_contract(position.entry_at)
                    if stamped != contract:
                        off_schedule = (
                            f"{report.symbol} filled {delta_quantity:g} of {contract} at "
                            f"{fill_at.isoformat()}, which the schedule puts on "
                            f"{stamped}, so the ledger would send the position's orders to "
                            f"{stamped}. See Contract Schedule Mismatch in the operational "
                            "runbook"
                        )
            self._record_adv_fill(report.symbol, delta_quantity, adv_session)
            self._failed_rebalance_symbols.discard(report.symbol)
            # A halted account is not checked, and a mark left from its cancel
            # passes would halt the first exit after a reset. A roll's open
            # leaves the exposure as it was.
            if request.position_effect in ("open", "add") and not self._halted and not tracked.roll:
                self._entry_fill_unchecked = tracked
            if self._live_rebalance is not None:
                consumed = self._live_rebalance.filled_bar_quantity_by_symbol
                consumed[report.symbol] = consumed.get(report.symbol, 0.0) + delta_quantity

        tracked.order_id = report.order_id or tracked.order_id
        tracked.status = report.status
        tracked.filled_quantity = report.filled_quantity
        tracked.filled_notional = cumulative_notional
        tracked.commission = report.commission
        tracked.tax = report.tax
        tracked.executed_at = report.executed_at or tracked.executed_at
        tracked.error = report.rejection_reason or tracked.error
        ended = report.status in ("filled", "cancelled", "rejected")
        dropped: list[TrackedOrder] = []
        if ended:
            self._active_orders.remove(tracked)
            self._cancels_sent.pop(request.client_order_id, None)
            self._cancel_unconfirmed_since.pop(request.client_order_id, None)
            if report.status != "filled":
                dropped = self._take_unsent_group_legs(tracked)
        if result is not None:
            self._trade_count += len(result.trades)
            self._unpublished_results.append(result)
        try:
            self._persist_state(tracked, *dropped)
            self._publish_checkpointed_results()
        except ValueError as exc:
            # Booked already: every caller reads a ValueError as an answer
            # that does not apply, and would report this one as not applied.
            raise RuntimeError(f"applied broker report not recorded: {exc}") from exc
        # Last, so no alert runs between booking a fill and recording it. An
        # answer that applies in the pass where another failed has not shown
        # the failure gone, such as a cancel's after an unappliable read.
        if self._report_failed_pass.get(request.client_order_id) != self._order_pass:
            self._alerts.clear(
                "order_report_not_applied",
                symbol=request.symbol,
                subject=request.client_order_id,
            )
        if ended:
            self._alerts.resolve(
                "order_stuck", symbol=request.symbol, subject=request.client_order_id
            )
        if off_schedule:
            if self._halted:
                logger.error("Contract Schedule Mismatch on a halted account: %s", off_schedule)
            else:
                self._halt_live(title="Contract Schedule Mismatch", message=off_schedule)

    def _cancel_tracked_order(self, tracked: TrackedOrder) -> None:
        """Reconcile and cancel one tracked order without resubmitting it.

        The order stays tracked while it may still be working. The cancel goes
        out unless one this process sent still stands
        (``_cancel_outcome_so_far``): neither a pending state the venue set
        itself nor a failed status read holds it back, and in a later pass
        one the venue turned down, leaving the order working, is sent again,
        as is one whose pending state this pass could not read.
        NautilusTrader and LEAN likewise hold back a second cancel only while
        their own is pending.

        A ValueError from a broker call or from applying its report is a venue
        answer that does not reconcile with the tracked order, raised by
        ``_cancel_unreconciled`` once the cancel is out; any other broker error
        is the venue not answering, logged, and the cancel goes out by order id
        all the same.

        An order still tracked in a pass after the one that first left its
        cancel unconfirmed alerts Order Stuck, naming why, since nothing else
        speaks for it: a venue that confirms a cancel a cycle later makes one
        pass normal. A waiting operator flatten alerts for it instead.
        """
        if not tracked.placement_attempted:
            tracked.status = "cancelled"
            self._active_orders.remove(tracked)
            self._persist_state(tracked)
            return

        if not tracked.cancel_requested:
            tracked.cancel_requested = True
            self._persist_state(tracked)

        outcome = self._reconcile_and_cancel(tracked)
        if tracked not in self._active_orders:
            return
        client_order_id = tracked.request.client_order_id
        since = self._cancel_unconfirmed_since.setdefault(client_order_id, self._order_pass)
        # On a lost session the run ends instead, and the next login sends the cancel.
        if (
            since != self._order_pass
            and self._flatten_request is None
            and self._session_lost is None
        ):
            self._alert_stuck(
                tracked,
                "the venue has not confirmed the engine's cancel",
                f"{outcome}; the cancel goes again each cycle the venue does not report it pending",
                "cancel unconfirmed",
            )

    def _reconcile_and_cancel(self, tracked: TrackedOrder) -> str:
        """Read ``tracked``'s status, then cancel it unless a cancel stands; return how that went."""
        request = tracked.request
        order_id = tracked.order_id
        cancel_sent = False
        status_read = False
        unread = ""
        try:
            try:
                report = self._timed_order_call(
                    lambda: (
                        self._executor.get_order(request, order_id)
                        if order_id
                        else self._executor.find_order(request)
                    )
                )
            except ValueError:
                raise
            except Exception as exc:
                if self._note_order_session_lost(exc):
                    # No cancel goes through on it: the run ends this cycle,
                    # and the next process sends the cancel it finds requested.
                    return "the broker session is lost; the next login sends the cancel"
                logger.exception(
                    "Failed to reconcile tracked order before cancellation %s",
                    request.client_order_id,
                )
                unread = f"status unavailable ({type(exc).__name__}: {exc}); "
                if not order_id:
                    return f"{unread}no order id to cancel"
            else:
                if report is None:
                    logger.error("Cannot cancel unresolved order %s", request.client_order_id)
                    return "the venue does not find the order"
                order_id = order_id or report.order_id
                self._apply_order_report(tracked, report)
                if report.status in ("filled", "cancelled", "rejected"):
                    return f"ended {report.status}"
                status_read = True
            standing = self._cancel_outcome_so_far(tracked, status_read=status_read)
            if standing is not None:
                return f"{unread}{standing}"

            try:
                cancel_report = self._send_cancel(tracked, order_id)
            except ValueError:
                raise
            except Exception as exc:
                logger.exception("Failed to cancel tracked order %s", request.client_order_id)
                return f"{unread}cancel failed ({type(exc).__name__}: {exc})"
            # Only once the venue answered: a call that raised may have been
            # refused before anything reached it.
            cancel_sent = True
            self._apply_order_report(tracked, cancel_report)
            return f"{unread}cancel sent"
        except ValueError as exc:
            raise self._cancel_unreconciled(
                tracked, order_id, exc, cancel_sent=cancel_sent
            ) from exc

    def _cancel_outcome_so_far(self, tracked: TrackedOrder, *, status_read: bool) -> str | None:
        """What became of a cancel this process sent that still stands, or None if none does.

        One stands through the rest of the pass that sent it, and while the
        venue reports it pending in an answer ``status_read`` says this pass
        applied: a pending state from an earlier pass, with the status now
        unreadable, may hide an order the venue put back to work. One whose
        call raised stands through its pass, so it is not repeated, but
        reads as not confirmed: the adapter may have refused it unsent.
        """
        sent = self._cancels_sent.get(tracked.request.client_order_id)
        if sent is None:
            return None
        sent_in, raised = sent
        if status_read and tracked.status == "cancel_pending":
            return "cancel already pending"
        if sent_in != self._order_pass:
            return None
        return f"cancel not confirmed ({raised})" if raised else "cancel already sent"

    def _send_cancel(self, tracked: TrackedOrder, order_id: str) -> ExecutionReport:
        """Cancel ``tracked`` by order id, recording the cancel once the venue answers.

        A ValueError is an answer too, recorded with its text. The caller
        applies the report.
        """
        request = tracked.request
        try:
            report = self._timed_order_call(lambda: self._executor.cancel_order(request, order_id))
        except ValueError as exc:
            self._cancels_sent[request.client_order_id] = (
                self._order_pass,
                f"{type(exc).__name__}: {exc}",
            )
            raise
        if report is None:
            raise RuntimeError("broker cancellation returned no execution report")
        self._cancels_sent[request.client_order_id] = (self._order_pass, "")
        return report

    def _cancel_unreconciled(
        self, tracked: TrackedOrder, order_id: str, error: ValueError, *, cancel_sent: bool
    ) -> ReportNotAppliedError:
        """Send the cancel a venue answer that does not reconcile held back; return the error.

        The order may still be working at the venue, and the answer may carry
        fills the ledger lacks, so the error names the order and what became
        of its cancel. The order stays tracked until a report that applies
        ends it. A cancel this process sent that still stands is not sent again.
        """
        # Before the cancel below, whose answer may apply.
        self._note_unappliable(tracked)
        request = tracked.request
        failure = _report_failure(request, order_id, error)
        standing = self._cancel_outcome_so_far(tracked, status_read=False)
        if cancel_sent:
            outcome = "cancel sent"
        elif standing is not None:
            outcome = standing
        elif not order_id:
            outcome = "no order id to cancel"
        else:
            try:
                # An error here may come before anything reached the venue.
                cancel_report = self._send_cancel(tracked, order_id)
            except Exception as exc:
                logger.exception("Cancel not confirmed for %s", request.client_order_id)
                outcome = f"cancel not confirmed ({type(exc).__name__}: {exc})"
            else:
                try:
                    self._apply_order_report(tracked, cancel_report)
                except ValueError as exc:
                    outcome = f"cancel sent, its answer not applied ({type(exc).__name__}: {exc})"
                except Exception as exc:
                    logger.exception("Cancel answer not recorded for %s", request.client_order_id)
                    outcome = f"cancel sent, its answer not recorded ({type(exc).__name__}: {exc})"
                else:
                    outcome = "cancel sent"
        return ReportNotAppliedError(f"{failure}; {outcome}", tracked, content=failure)

    def _cancel_active_orders(self) -> None:
        """Cancel every tracked order, then raise the first failure, if any.

        A failure at one order does not stop the others, so an order queued
        behind it cannot go out ahead of a flatten that waits on this pass.
        On a halted account, each recovery exit the pass ends short of a fill
        is recorded once the pass is done, so a failing record cannot hold
        back a cancel.
        """
        failure: Exception | None = None
        ended_exits: list[TrackedOrder] = []
        for tracked in list(self._active_orders):
            if tracked not in self._active_orders:
                # Unsent, it left with a leg of its group that ended before it.
                continue
            try:
                self._cancel_tracked_order(tracked)
            except Exception as exc:
                if failure is None:
                    failure = exc
                else:
                    logger.error(
                        "Cancelling %s also failed",
                        tracked.request.client_order_id,
                        exc_info=exc,
                    )
            if (
                self._halted
                and _is_recovery_exit(tracked.request)
                and tracked not in self._active_orders
                and tracked.status in ("cancelled", "rejected")
            ):
                ended_exits.append(tracked)
        for tracked in ended_exits:
            try:
                self._report_exit_a_halt_ended(tracked, in_halt_pass=True)
            except Exception:
                logger.exception(
                    "Skipped close not recorded for %s", tracked.request.client_order_id
                )
        if failure is not None:
            raise failure

    def _report_exit_a_halt_ended(self, tracked: TrackedOrder, *, in_halt_pass: bool) -> None:
        """Record a recovery exit that ended short of a fill on a halted account.

        Its position stays open, and the halt's own alert names only the
        orders it has not yet seen end. Which cancel ended it, a halt's or
        the exit's timeout's, or whether the venue ended it first, is not
        known, so the cause says only when it ended: ``in_halt_pass`` is
        whether a halt's cancel pass, which goes to every order, saw it end.
        """
        request = tracked.request
        position = self._positions.get(request.symbol)
        ended = f"ended {tracked.status}" if tracked.placement_attempted else "dropped unsent"
        if in_halt_pass:
            cause = f"{ended} while a halt cancelled the account's orders"
            others = "the halt cancels the account's other orders too"
        else:
            cause = f"{ended} after a cancel the engine requested"
            others = f"still tracked: {self._tracked_orders_summary() or 'none'}"
        self._report_skipped_close(
            request.symbol,
            quantity=request.quantity - tracked.filled_quantity,
            held=position.quantity if position is not None else None,
            ts=self._utc_now(),
            reason=f"close_{tracked.status}",
            title=f"Close {tracked.status.title()}",
            cause=cause,
            others=others,
        )

    def _process_bar(self, symbol: str, raw_df: pd.DataFrame, ts: datetime) -> None:
        """Process one symbol through the portfolio-cycle path."""
        self._process_cycle({symbol: raw_df}, ts)

    def _build_feature_batch(
        self,
        raw_frames: Mapping[str, pd.DataFrame],
        active_symbols: tuple[str, ...],
        ts: datetime,
        *,
        bar_ts: Mapping[str, datetime] | None = None,
        as_of: datetime | None = None,
    ) -> FeatureBatch:
        """Build one causal primary snapshot without using poll wall time as its frontier.

        Each active symbol's history ends at its bar in the event: at ``ts``,
        unless ``bar_ts`` gives another start. The snapshot is as of the
        latest availability among those bars and the previous frontier, or
        ``as_of`` when the caller has it.

        In sim on one grid, a bar decided after a later start, because it
        arrived past the hold, reads every symbol only through its own start
        and as of its own availability, as a backtest's decision on that
        start does: the later frontier would hold its fills a bar past the
        backtest's. Live sends a decision's orders at once, so it decides
        such a bar on everything it has.
        """
        normalized_frames: dict[str, pd.DataFrame] = {}
        cutoffs: dict[str, datetime] = {}
        active_set = set(active_symbols)
        starts = {symbol: (bar_ts or {}).get(symbol, ts) for symbol in active_symbols}
        late = self._executor.simulation and as_of is None and self._book_past(ts)
        for symbol in self._symbols:
            raw_frame = raw_frames.get(symbol)
            if raw_frame is None:
                raw_frame = self._ohlcv_cache.get(symbol)
            if raw_frame is None:
                # An optional symbol may never have delivered. Whether the run
                # may proceed is the readiness gate's decision, already made
                # above; here it is simply a symbol with no visible history.
                raw_frame = pd.DataFrame(columns=["ts", AVAILABLE_AT_COLUMN])
            normalized = self._normalize_runtime_rows(symbol, raw_frame)
            normalized_frames[symbol] = normalized
            cutoff = starts[symbol] if symbol in active_set else self._last_bar_ts.get(symbol)
            if cutoff is not None:
                cutoffs[symbol] = min(cutoff, ts) if late else cutoff

        cohort_availability: list[pd.Timestamp] = []
        for symbol in active_symbols:
            frame = normalized_frames[symbol]
            current = frame.loc[
                pd.to_datetime(frame["ts"], utc=True) == pd.Timestamp(starts[symbol])
            ]
            if current.empty:
                raise ValueError(
                    f"{symbol} batch cohort is missing event timestamp {starts[symbol]}"
                )
            cohort_availability.extend(
                pd.to_datetime(current[AVAILABLE_AT_COLUMN], utc=True).tolist()
            )
        if as_of is not None:
            frontier = pd.Timestamp(as_of)
        else:
            if not cohort_availability:
                raise ValueError("batch feature cohort has no causal availability frontier")
            frontier = max(cohort_availability)
            if self._last_feature_as_of is not None and not late:
                frontier = max(frontier, pd.Timestamp(self._last_feature_as_of))

        histories = {}
        for subscription, owner in self._auxiliary_subscriptions.items():
            frame = self._auxiliary_cache.get(subscription)
            cutoff = cutoffs.get(owner)
            if frame is None or frame.empty or cutoff is None:
                # Registered with nothing visible rather than omitted: a
                # strategy that declared this identity must not get a KeyError
                # from ctx.market_data because one feed is down.
                frame = pd.DataFrame(columns=["ts", AVAILABLE_AT_COLUMN])
                cutoff = None
            timestamps = pd.to_datetime(frame["ts"], utc=True)
            available_at = pd.to_datetime(frame[AVAILABLE_AT_COLUMN], utc=True)
            visible = (
                frame.iloc[0:0]
                if cutoff is None
                else frame.loc[
                    (timestamps <= pd.Timestamp(cutoff)) & (available_at <= frontier)
                ].iloc[-self._feature_history_limit :]
            )
            auxiliary_history = visible.set_index("ts")
            auxiliary_history.index.name = "ts"
            histories[subscription] = auxiliary_history
        for symbol in self._symbols:
            frame = normalized_frames[symbol]
            cutoff = cutoffs.get(symbol)
            if cutoff is None:
                causal = frame.iloc[0:0]
            else:
                timestamps = pd.to_datetime(frame["ts"], utc=True)
                available_at = pd.to_datetime(frame[AVAILABLE_AT_COLUMN], utc=True)
                causal = frame.loc[
                    (timestamps <= pd.Timestamp(cutoff)) & (available_at <= frontier)
                ].iloc[-self._feature_history_limit :]
            history = causal.set_index("ts")
            history.index.name = "ts"
            histories[self._market_data_subscriptions[symbol]] = history

        market_data = MarketDataView._from_causal_frames(
            histories,
            as_of=frontier.to_pydatetime(),
            history_limit=self._feature_history_limit,
        )
        active_subscriptions = tuple(
            self._market_data_subscriptions[symbol]
            for symbol in self._symbols
            if symbol in active_set
        )
        return FeatureBatch(
            event_ts=ts,
            as_of=frontier.to_pydatetime(),
            primary_subscriptions=self._primary_subscriptions,
            active_primary_subscriptions=active_subscriptions,
            market_data=market_data,
        )

    def _adv_session(self, symbol: str, ts: datetime) -> str:
        """Session key one symbol's ADV budget is counted under at a bar."""
        if self._interval_delta.days >= 1:
            return pd.Timestamp(ts).date().isoformat()
        calendar_id = self._market_data_subscriptions[symbol].calendar_id
        return session_label(ts, calendar_id).isoformat()

    def _reset_adv_session(self, symbol: str, session: str) -> None:
        """Reset one symbol's cumulative ADV usage when its session changes."""
        if self._adv_session_labels.get(symbol) != session:
            self._adv_session_labels[symbol] = session
            self._adv_filled_quantities[symbol] = 0.0

    def _fill_adv_session(self, symbol: str, executed_at: datetime) -> str | None:
        """Session a confirmed fill counts toward; None keeps the current one.

        Resolved before the fill is applied, so a calendar that cannot place
        the execution fails before positions or cash change.
        """
        if self._adv_lookback_sessions is None:
            return None
        if self._interval_delta.days >= 1:
            if symbol in self._adv_session_labels:
                return None
            return pd.Timestamp(executed_at).date().isoformat()
        calendar_id = self._market_data_subscriptions[symbol].calendar_id
        return execution_session_label(executed_at, calendar_id).isoformat()

    def _record_adv_fill(self, symbol: str, quantity: float, session: str | None) -> None:
        """Accumulate a confirmed broker fill against its session budget."""
        if self._adv_lookback_sessions is None:
            return
        if session is not None:
            self._reset_adv_session(symbol, session)
        self._adv_filled_quantities[symbol] = (
            self._adv_filled_quantities.get(symbol, 0.0) + quantity
        )

    def _history_at(self, raw_df: pd.DataFrame, start: datetime) -> pd.DataFrame | None:
        """The warmup window of rows ending at the bar starting at ``start``,
        indexed by ts and keeping ``available_at``; None without that bar."""
        audit_history = raw_df[raw_df["ts"] <= start].iloc[-self._warmup_periods :].set_index("ts")
        audit_history.index.name = "ts"
        if audit_history.empty or pd.Timestamp(audit_history.index[-1]).to_pydatetime() != start:
            return None
        return audit_history

    @staticmethod
    def _raw_bar(symbol: str, history: pd.DataFrame, start: datetime) -> dict[str, float]:
        """The newest row of ``history``, refused without a positive close."""
        raw_bar = history.iloc[-1].to_dict()
        close = float(raw_bar.get("close", float("nan")))
        if not isfinite(close) or close <= 0:
            raise ValueError(f"{symbol} has invalid close at {start}: {close}")
        return raw_bar

    def _lagged_adv(self, symbol: str, history: pd.DataFrame) -> float | None:
        """The lagged ADV at the newest bar of ``history``, when the run limits by it."""
        if self._adv_lookback_sessions is None:
            return None
        calendar_id = self._market_data_subscriptions[symbol].calendar_id
        labels = None
        if self._interval_delta.days < 1:
            labels = session_labels(
                pd.DatetimeIndex(history.index),
                calendar_id,
            )
        adv = calculate_lagged_adv(
            history["volume"],
            self._adv_lookback_sessions,
            session_labels=labels,
        ).iloc[-1]
        return None if pd.isna(adv) else float(adv)

    def _evaluate_batch_features(
        self,
        raw_frames: Mapping[str, pd.DataFrame],
        active_symbols: tuple[str, ...],
        ts: datetime,
        *,
        bar_ts: Mapping[str, datetime],
        as_of: datetime | None,
    ) -> tuple[FeatureBatch, dict[str, tuple[dict[str, float], float]]]:
        """The event's feature batch and each active symbol's featured bar and close."""
        assert self._batch_feature_fn is not None
        evaluated_bars: dict[str, tuple[dict[str, float], float]] = {}
        try:
            feature_batch = self._build_feature_batch(
                raw_frames,
                active_symbols,
                ts,
                bar_ts=bar_ts,
                as_of=as_of,
            )
            featured_batch = evaluate_batch_features(self._batch_feature_fn, feature_batch)
            for subscription in feature_batch.active_primary_subscriptions:
                featured = featured_batch[subscription]
                bar = (
                    featured.iloc[-1].drop(labels=[AVAILABLE_AT_COLUMN], errors="ignore").to_dict()
                )
                price = float(bar.get("close", float("nan")))
                if not isfinite(price) or price <= 0:
                    raise ValueError(
                        f"{subscription.symbol} feature output has invalid close at "
                        f"{bar_ts[subscription.symbol]}: {price}"
                    )
                evaluated_bars[subscription.symbol] = (bar, price)
        except Exception:
            logger.exception(
                "Batch feature processing failed; cycle %s remains uncommitted",
                ts,
            )
            # Execution of an already-pending order is independent of
            # feature computation. Persist that fill, but leave the market
            # data watermark unchanged so the decision phase is retried.
            self._persist_state()
            raise
        return feature_batch, evaluated_bars

    def _evaluate_feature_fn(
        self,
        histories: Mapping[str, pd.DataFrame],
        bar_ts: Mapping[str, datetime],
        ts: datetime,
    ) -> dict[str, tuple[dict[str, float], float]]:
        """Each symbol's featured bar and close from ``feature_fn`` on the
        last ``warmup_periods`` bars of its history."""
        if self._feature_fn is None:  # pragma: no cover - constructor invariant
            raise RuntimeError("missing feature callback")
        evaluated_bars: dict[str, tuple[dict[str, float], float]] = {}
        for symbol, history in histories.items():
            try:
                featured = _validate_feature_output(
                    self._feature_fn(history.iloc[-self._feature_history_limit :]),
                    symbol=symbol,
                    event_ts=bar_ts[symbol],
                )
                bar = (
                    featured.iloc[-1].drop(labels=[AVAILABLE_AT_COLUMN], errors="ignore").to_dict()
                )
                price = float(bar.get("close", float("nan")))
                if not isfinite(price) or price <= 0:
                    raise ValueError(
                        f"{symbol} feature output has invalid close at {bar_ts[symbol]}: {price}"
                    )
            except Exception:
                logger.exception(
                    "Feature processing failed for %s; cycle %s remains uncommitted",
                    symbol,
                    ts,
                )
                # Execution of an already-pending order is independent of
                # feature computation. Persist that fill, but leave the market
                # data watermark unchanged so the decision phase is retried.
                self._persist_state()
                raise
            evaluated_bars[symbol] = (bar, price)
        return evaluated_bars

    def _exit_before_roll(self, bar_starts: Mapping[str, datetime]) -> frozenset[str]:
        """The continuous TAIFEX index futures whose bar at its start is the
        last before a final settlement (``Context.exit_before_roll``)."""
        return frozenset(
            symbol
            for symbol, start in bar_starts.items()
            if self._instruments[symbol].continuous_alias
            and symbol not in self._rolled
            and self._instruments[symbol].calendar_id == TAIFEX_INDEX_CALENDAR
            and final_settlement_follows(session_label(start, TAIFEX_INDEX_CALENDAR))
        )

    def _decide(
        self,
        *,
        ts: datetime,
        bars: dict[str, dict[str, float]],
        counted: Container[str],
        decision_at: datetime | None,
        market_data: MarketDataView | None,
        exit_before_roll: frozenset[str],
        latest_bar_starts: Mapping[str, datetime],
        primary_symbol: str,
    ) -> StrategyDecision:
        """Call the strategy on ``bars`` at ``ts`` and return its checked decision.

        ``counted`` holds the symbols whose bar at ``ts`` a held position's
        ``periods_held`` already counts: the strategy sees the count before
        it, as a backtest's decision on that bar does.
        """
        bars = {
            symbol: (
                {name: value for name, value in bar.items() if name not in ROLL_COLUMNS}
                if symbol in self._rolled
                else bar
            )
            for symbol, bar in bars.items()
        }
        equity, position_snapshot = self._calc_account_snapshot()
        position_snapshot = {
            symbol: replace(position, periods_held=position.periods_held - 1)
            if symbol in counted
            else position
            for symbol, position in position_snapshot.items()
        }
        ctx = Context(
            ts=ts,
            symbol=primary_symbol,
            symbols=self._symbols,
            bar=bars.get(primary_symbol, {}),
            bars=bars,
            positions=position_snapshot,
            account_id=self._account_id,
            account=AccountSnapshot(
                currency=self._currency,
                cash=self._cash,
                equity=equity,
                available_margin=calc_available_margin(
                    self._cash,
                    self._positions,
                    get_price=self._get_last_price,
                    get_cost_model=self._get_cost_model,
                    is_spot=self._is_spot,
                    get_margin=self._get_margin,
                    at=latest_bar_starts,
                ),
            ),
            period_index=self._period_index,
            decision_at=decision_at,
            market_data=market_data,
            exit_before_roll=exit_before_roll,
        )
        strategy_started = perf_counter()
        try:
            intent = self._strategy.on_bar(ctx)
        finally:
            self._cycle_strategy_seconds += perf_counter() - strategy_started
        if self._events_by_availability:
            refuse_cross_grid_legs(intent, bars, self._positions, ts, primary_symbol=primary_symbol)
        validate_strategy_decision(
            intent,
            set(self._symbols),
            primary_symbol=primary_symbol,
            bars=bars,
            positions=self._positions,
            broker_for=self._config.broker_for,
            can_short=self._can_short,
        )
        intent = self._without_halted_account(intent)
        if self._margin_call_active and intent:
            intent, refusals = refuse_entries_in_margin_call(
                ts, intent, primary_symbol=primary_symbol
            )
            self._record_margin_call_refusals(refusals)
        self._period_index += 1
        if self._executor.simulation:
            self._validate_resting_sessions(intent, primary_symbol=primary_symbol)
        return intent

    def _process_cycle(
        self,
        raw_frames: dict[str, pd.DataFrame],
        ts: datetime,
        *,
        active_symbols: list[str] | tuple[str, ...] | None = None,
        bar_starts: Mapping[str, Sequence[datetime]] | None = None,
    ) -> datetime | None:
        """Execute and evaluate one data-driven market event.

        Simulation fills previous-cycle intent on this completed raw bar.
        Live mode never books that historical range: it evaluates the
        completed bar, submits the current decision immediately, and commits
        only broker-confirmed execution reports.

        On one bar grid each active symbol's bar starts at ``ts``. Off it,
        ``ts`` is the instant the event's bars became available and
        ``bar_starts`` lists each symbol's bars in it, oldest first:
        simulation fills, stops and finances them one start at a time, in
        start order, and the decision reads each symbol's newest.
        """
        primary_symbol = self._symbols[0]
        active_set = set(raw_frames) if active_symbols is None else set(active_symbols)
        resolved_active_symbols = tuple(symbol for symbol in self._symbols if symbol in active_set)
        if not resolved_active_symbols:
            raise ValueError("market-data event requires at least one active primary symbol")
        starts = {
            symbol: (ts,) if bar_starts is None else tuple(bar_starts[symbol])
            for symbol in resolved_active_symbols
        }
        bar_ts = {symbol: symbol_starts[-1] for symbol, symbol_starts in starts.items()}
        self._cycle_bar_starts = dict(bar_ts)
        latest_bar_starts = self._terms_times()
        # Sim offers a symbol's bar again with a same-start bar that arrived
        # after it was decided.
        decided_before = {
            symbol
            for symbol in resolved_active_symbols
            if (decided := self._last_bar_ts.get(symbol)) is not None and decided >= bar_ts[symbol]
        }
        decides_again = bool(decided_before)
        execution_symbols: set[str] = set()
        for symbol in resolved_active_symbols:
            execution_watermark = self._last_execution_bar_ts.get(symbol)
            # An event retried after its decision failed has executed already,
            # through the watermark when a later bar joined it since.
            if execution_watermark == bar_ts[symbol]:
                continue
            if (
                execution_watermark is not None
                and starts[symbol][0] <= execution_watermark
                and execution_watermark not in starts[symbol]
            ):
                raise RuntimeError(
                    "out-of-order execution phase cannot be applied after a newer event: "
                    f"{symbol} {starts[symbol][0]} is not after {execution_watermark}"
                )
            execution_symbols.add(symbol)
        execution_already_committed = not execution_symbols
        feature_batch: FeatureBatch | None = None
        feature_as_of: datetime | None = None
        histories: dict[str, pd.DataFrame] = {}
        raw_bars: dict[str, dict[str, float]] = {}
        audit_bars: dict[str, dict[str, object]] = {}
        audit_histories: dict[str, pd.DataFrame] = {}
        # Every bar of the event by its start, with the volume before it and
        # its lagged ADV; ``raw_bars`` and the audit rows are each symbol's newest.
        step_bars: dict[datetime, dict[str, dict[str, float]]] = {}
        previous_volumes: dict[datetime, dict[str, float]] = {}
        lagged_adv: dict[datetime, dict[str, float]] = {}
        # Each rolled symbol's switches by bar, which a simulation fills, and
        # its bars off its schedule, which halt the run and fill nothing.
        switches: dict[datetime, dict[str, ContractSwitch]] = {}
        off_schedule: dict[tuple[str, datetime], str] = {}
        for symbol in resolved_active_symbols:
            raw_df = raw_frames[symbol]
            for start in starts[symbol]:
                audit_history = self._history_at(raw_df, start)
                if audit_history is None:
                    continue
                history = audit_history.drop(columns=[AVAILABLE_AT_COLUMN], errors="ignore")
                raw_bar = self._raw_bar(symbol, history, start)
                if symbol in self._funding_bars:
                    # Refused here: once a bar of the event has filled, a bad
                    # mark would leave its fills booked and the bar retried.
                    funding_mark_price(symbol, raw_bar)
                step_bars.setdefault(start, {})[symbol] = raw_bar
                if symbol in self._rolled:
                    try:
                        switch = self._contract_switch(symbol, raw_df, start)
                    except ValueError as exc:
                        off_schedule[(symbol, start)] = f"{symbol} rolls, but {exc}"
                    else:
                        if switch is not None:
                            switches.setdefault(start, {})[symbol] = switch
                # From the cache, as the switch above: the warmup window can
                # be this bar alone, and a fill on it is capped by the one before.
                before = raw_df[raw_df["ts"] < start]
                if not before.empty:
                    previous_volume = before.iloc[-1].get("volume")
                    if previous_volume is not None and not pd.isna(previous_volume):
                        previous_volumes.setdefault(start, {})[symbol] = float(previous_volume)
                adv = self._lagged_adv(symbol, history)
                if adv is not None:
                    lagged_adv.setdefault(start, {})[symbol] = adv
                if start != bar_ts[symbol]:
                    continue
                histories[symbol] = history
                raw_bars[symbol] = raw_bar
                audit_bar = audit_history.iloc[-1].to_dict()
                audit_bar[OBSERVED_AT_COLUMN] = self._observed_at(
                    symbol, start, audit_bar.get(AVAILABLE_AT_COLUMN)
                )
                audit_bars[symbol] = audit_bar
                audit_histories[symbol] = audit_history
        steps = [(start, step_bars[start]) for start in sorted(step_bars)]
        lagged_adv_by_symbol = {
            symbol: value
            for start, values in lagged_adv.items()
            for symbol, value in values.items()
            if bar_ts[symbol] == start
        }

        # When this event's decision is made: the latest availability seen
        # so far. What it decides, and a drawdown exit it queues, fill on a
        # bar that starts at or after then. On one grid that is the latest
        # availability of its bars and of the previous feature snapshot.
        decided_at: datetime | None
        if self._events_by_availability:
            decided_at = max(
                at for at in (ts, self._last_feature_as_of, self._last_cycle_ts) if at is not None
            )
        else:
            decided_at = max(
                (
                    pd.Timestamp(available_at).to_pydatetime()
                    for bar in audit_bars.values()
                    if (available_at := bar.get(AVAILABLE_AT_COLUMN)) is not None
                    and not pd.isna(available_at)
                ),
                default=None,
            )
            if self._last_feature_as_of is not None:
                decided_at = max(
                    at for at in (decided_at, self._last_feature_as_of) if at is not None
                )

        closed = False

        def close_bars() -> None:
            """Mark the event's bars decided: age the positions, move the watermarks, queue the rows.

            In one checkpoint with what the decision queued, before any of it
            goes out: with the orders and not the watermarks, a restart or the
            poll after a failed one would decide the bar, and send it, again.
            """
            nonlocal closed
            if not closed:
                closed = True
                self._age_positions(steps)
                self._advance_watermarks(ts, bar_ts, feature_as_of)
                self._queue_cycle_bars(audit_bars, bar_ts)

        def commit_bars(*, decided: bool = True) -> None:
            if decided:
                close_bars()
            elif not closed:
                self._queue_cycle_bars(audit_bars, bar_ts)
            self._commit_cycle_bars(audit_bars, audit_histories, bar_ts)

        def observe_sessions(start: datetime, bars: Mapping[str, Mapping[str, float]]) -> None:
            if self._adv_lookback_sessions is not None:
                for symbol in bars:
                    self._reset_adv_session(symbol, self._adv_session(symbol, start))

        def observe_prices(bars: Mapping[str, Mapping[str, float]]) -> None:
            for symbol, bar in bars.items():
                self._last_prices[symbol] = float(bar["close"])

        if not self._executor.simulation:
            for start, bars in steps:
                # A rolled position not yet rolled keeps its last mark, as in
                # a simulation: the bars price the next contract.
                observe_prices(
                    {
                        symbol: bar
                        for symbol, bar in bars.items()
                        if self._prices_held_contract(symbol, bar)
                    }
                )
                observe_sessions(start, bars)

        if self._stop_holds_next_bar:
            # The leg that stopped the rebalance went out ahead of this bar.
            self._rebalance_stopped_at = ts
        self._leg_ahead_of_bar = self._stop_holds_next_bar = False
        # Live: the rolled symbols whose next bar is on another contract. The
        # roll goes ahead of a target rebalance, which waits for the next bar.
        # A bar decided again after its decision failed has the same switches.
        live_switches = {} if self._executor.simulation else self._live_switches(bar_ts)
        self._resolve_switch_contracts(live_switches)
        if (
            not execution_already_committed
            and not self._executor.simulation
            and self._live_rebalance is not None
            and not self._active_orders
            and not self._halted
            and not live_switches
        ):
            self._continue_live_rebalance(
                raw_bars,
                ts,
                lagged_adv_by_symbol=lagged_adv_by_symbol,
            )

        # A series owed a roll's open holds decisions too, which would see it
        # flat; the next roll check sends the open from this bar
        # (_queue_due_rolls).
        live_rebalance_blocks_decisions = not self._executor.simulation and (
            self._live_rebalance is not None
            or bool(self._active_orders)
            or bool(self._owed_roll_opens)
        )
        # The bar volume already filled on the bar each symbol last executed,
        # when it is in this event; each step then carries its own.
        newest_used_quantity = {
            symbol: self._execution_bar_filled_quantities.get(symbol, 0.0)
            for symbol in resolved_active_symbols
            if self._last_execution_bar_ts.get(symbol) in starts[symbol]
        }
        if off_schedule and not self._halted and not execution_already_committed:
            self._halt_live(
                title="Contract Schedule Mismatch",
                message=(
                    "; ".join(off_schedule.values())
                    + ". Nothing fills on those bars. See Contract Schedule Mismatch in the "
                    "operational runbook"
                ),
            )
        if self._executor.simulation:
            executed = self._last_execution_bar_ts
            for start, event_bars in steps:
                # Bars up to its watermark were committed before a later part
                # of the event failed. A symbol past this start is not taken
                # back to it by one whose bar came late: its position, mark
                # and used volume are the later bar's.
                bars = {
                    symbol: bar
                    for symbol, bar in event_bars.items()
                    if start >= executed.get(symbol, start)
                }
                if all(start == executed.get(symbol) for symbol in bars):
                    continue
                observe_sessions(start, bars)
                # A bar off its schedule, or of a contract other than the one a
                # rolled position holds, neither fills nor values it.
                checked = {
                    symbol: bar
                    for symbol, bar in bars.items()
                    if (symbol, start) not in off_schedule
                }
                stranded = self._rolled_off_their_contract(start, checked, switches.get(start, {}))
                self._execute_simulated_step(
                    start,
                    {symbol: bar for symbol, bar in checked.items() if symbol not in stranded},
                    switches=switches.get(start, {}),
                    execution_symbols=execution_symbols,
                    previous_volumes=previous_volumes.get(start, {}),
                    lagged_adv=lagged_adv.get(start, {}),
                    used_quantity=newest_used_quantity,
                    primary_symbol=primary_symbol,
                )
                observe_prices(
                    {
                        symbol: bar
                        for symbol, bar in checked.items()
                        if self._prices_held_contract(symbol, bar)
                    }
                )
                if start != steps[-1][0]:
                    # Its fills are published, so a later start that fails must not undo them.
                    for symbol in bars:
                        self._last_execution_bar_ts[symbol] = start
                        self._execution_bar_filled_quantities[symbol] = newest_used_quantity.get(
                            symbol, 0.0
                        )
                    self._persist_state()
        elif not execution_already_committed:
            self._pending_decision = self._without_halted_account(self._pending_decision)
            # Live sends now, so the send time, not the bar's start, must be
            # before the decision's session close.
            self._cancel_decisions_past_session(self._utc_now(), primary_symbol=primary_symbol)
            self._expire_resting_day_intents(ts, raw_bars, primary_symbol=primary_symbol)
            if not live_rebalance_blocks_decisions:
                ready_decision, self._pending_decision = self._partition_pending(
                    ts, raw_bars, primary_symbol=primary_symbol
                )
                self._forget_triggers(ready_decision, primary_symbol=primary_symbol)
                if ready_decision and not self._execute_live_decision(
                    ready_decision,
                    raw_bars,
                    ts,
                    lagged_adv_by_symbol=lagged_adv_by_symbol,
                    switches=live_switches,
                ):
                    commit_bars(decided=False)
                    return None
        if not execution_already_committed:
            for symbol in resolved_active_symbols:
                self._last_execution_bar_ts[symbol] = bar_ts[symbol]
                self._execution_bar_filled_quantities[symbol] = newest_used_quantity.get(
                    symbol, 0.0
                )
            self._persist_state()

        evaluated_bars: dict[str, tuple[dict[str, float], float]] = {}
        if self._batch_feature_fn is not None:
            feature_batch, evaluated_bars = self._evaluate_batch_features(
                raw_frames,
                resolved_active_symbols,
                ts,
                bar_ts=bar_ts,
                as_of=decided_at if self._events_by_availability else None,
            )
            decided_at = feature_as_of = feature_batch.as_of

        # ── Step 1.5: equity/drawdown check — right after this bar's fills
        # and stops are applied, before the strategy sees the bar. Mirrors
        # the backtest engine's ordering so a drawdown breach halts new
        # entries on the same cycle it's detected, not one cycle later.
        # Once the book is past this bar it holds later prices and fills, so
        # the bar is checked for drawdown but writes no point: its fills are
        # valued at the next one ──
        if self._book_past(ts):
            self._check_drawdown(ts, decided_at=decided_at)
        else:
            self._record_equity(ts, decided_at=decided_at)
        if self._executor.simulation and not self._halted:
            self._check_margin(
                ts,
                decided_at=decided_at,
                primary_symbol=primary_symbol,
                latest_bar_starts=latest_bar_starts,
            )
        if self._halted:
            # The book was valued on this bar, so the bar is recorded too.
            commit_bars()
            return feature_as_of

        # A rebalance stopped on this bar is replanned on the next one: the
        # same bar and book would size the same leg and send it again. Kept on
        # the trader, since a cycle that fails after the stop retries the bar.
        if live_rebalance_blocks_decisions or self._rebalance_stopped_at == ts:
            commit_bars()
            return feature_as_of

        # A declared auxiliary input is read through ctx.market_data, which
        # only the batch-feature path built before. Assemble the same view for
        # a plain feature_fn strategy too: reading a second frequency must not
        # require adopting batch features. Off one grid the view is where a
        # strategy reads each bar's own start, so it is always built.
        market_data_view = feature_batch.market_data if feature_batch is not None else None
        if market_data_view is None and (
            self._auxiliary_subscriptions or self._events_by_availability
        ):
            market_data_view = self._build_feature_batch(
                raw_frames,
                resolved_active_symbols,
                ts,
                bar_ts=bar_ts,
                as_of=decided_at if self._events_by_availability else None,
            ).market_data

        if feature_batch is None:
            evaluated_bars = self._evaluate_feature_fn(histories, bar_ts, ts)

        # Validate every symbol before publishing feature-derived facts or
        # invoking the strategy, so one malformed plugin result cannot leave a
        # partially observed multi-asset event.
        bars: dict[str, dict[str, float]] = {}
        for symbol, (bar, price) in evaluated_bars.items():
            bars[symbol] = bar
            if self._prices_held_contract(symbol, raw_bars.get(symbol, {})):
                self._last_prices[symbol] = price

            if self._on_signal_outcome:
                sig = bar.get("entry_signal")
                exit_sig = bar.get("exit_signal")
                has_entry = sig is not None and not pd.isna(sig) and float(sig) != 0
                has_exit = exit_sig is not None and not pd.isna(exit_sig) and float(exit_sig) != 0
                inputs = (
                    self._signal_inputs(symbol, bar_ts[symbol], bar)
                    if has_entry or has_exit
                    else None
                )
                if has_entry:
                    self._on_signal_outcome(
                        symbol, bar_ts[symbol], float(sig), price, inputs=inputs
                    )
                if has_exit:
                    self._on_signal_outcome(
                        symbol,
                        bar_ts[symbol],
                        float(exit_sig),
                        price,
                        signal_type="exit",
                        inputs=inputs,
                    )

        if self._decide_at is not None:
            # The strategy is called only at the decision times, between
            # events (_fire_decision_times).
            commit_bars()
            return feature_as_of

        # PortfolioWeights and grouped OrderIntents must be immediately
        # executable when returned (validate_strategy_decision enforces
        # this), so on_bar is never gated waiting for one to become ready.
        intent = self._decide(
            ts=ts,
            bars=bars,
            # A bar decided again was counted when first decided; the strategy
            # sees the count it saw then, as a backtest's one decision on it does.
            counted=decided_before,
            decision_at=(
                decided_at
                if self._events_by_availability
                else feature_batch.as_of
                if feature_batch is not None
                else None
            ),
            market_data=market_data_view,
            exit_before_roll=self._exit_before_roll({symbol: bar_ts[symbol] for symbol in bars}),
            latest_bar_starts=latest_bar_starts,
            primary_symbol=primary_symbol,
        )
        if self._executor.simulation:
            if decides_again:
                self._drop_earlier_decision_on(ts, primary_symbol=primary_symbol)
            self._replace_resting_intents(intent, ts, primary_symbol=primary_symbol)
            self._pending_decision = merge_pending_decisions(
                self._pending_decision,
                intent,
                primary_symbol=primary_symbol,
            )
            self._record_decision(intent, ts, decided_at, primary_symbol=primary_symbol)
        else:
            ready_decision, waiting_decision = partition_pending_decision(
                intent,
                raw_bars,
                self._positions,
                primary_symbol=primary_symbol,
            )
            self._pending_decision = merge_pending_decisions(
                self._pending_decision,
                waiting_decision,
                primary_symbol=primary_symbol,
            )
            if ready_decision:
                execution_complete = self._execute_live_decision(
                    ready_decision,
                    raw_bars,
                    ts,
                    lagged_adv_by_symbol=lagged_adv_by_symbol,
                    switches=live_switches,
                    on_queued=close_bars,
                )
                if not execution_complete and self._halted:
                    # Halted after it queued, the bar is decided (``close_bars``
                    # ran); refused before that, it stays undecided.
                    commit_bars(decided=False)
                    return None

        # Record OHLCV after processing (equity already recorded in Step 1.5)
        commit_bars()
        return feature_as_of

    def _execute_simulated_step(
        self,
        ts: datetime,
        bars: dict[str, dict[str, float]],
        *,
        switches: Mapping[str, ContractSwitch],
        execution_symbols: Container[str],
        previous_volumes: Mapping[str, float],
        lagged_adv: Mapping[str, float],
        used_quantity: dict[str, float],
        primary_symbol: str,
    ) -> None:
        """Fill the pending decision, stops and financing on the bars starting at ``ts``.

        ``switches`` are the rolled symbols whose bar here starts a new
        contract: what belongs to the expiring one fills first, and the rest
        rolls (``execute_contract_switches``). ``used_quantity`` carries the
        bar volume each symbol's newest bar has filled and is updated with
        what fills here.
        """
        used_bar_quantity = {
            symbol: quantity
            for symbol, quantity in used_quantity.items()
            if self._last_execution_bar_ts.get(symbol) == ts
        }
        # A queued drawdown exit, like a decision, fills on a bar starting at
        # or after the event that decided it. A bar a failed attempt at this
        # event executed is not checked again.
        eligible_stop_symbols = {
            symbol
            for symbol in bars
            if symbol in execution_symbols
            and ts > self._last_execution_bar_ts.get(symbol, datetime.min.replace(tzinfo=UTC))
            and (
                symbol not in self._market_exit_decided_at
                or ts >= self._market_exit_decided_at[symbol]
            )
        }
        self._pending_decision = self._without_halted_account(self._pending_decision)
        self._cancel_decisions_past_session(ts, primary_symbol=primary_symbol)
        self._expire_resting_day_intents(ts, bars, primary_symbol=primary_symbol)
        ready_decision, self._pending_decision = self._partition_pending(
            ts, bars, primary_symbol=primary_symbol
        )
        self._forget_triggers(ready_decision, primary_symbol=primary_symbol)
        exposure_prices = dict(self._last_prices)
        exposure_prices.update(
            {
                symbol: float(bar["open"])
                for symbol, bar in bars.items()
                if bar.get("open") is not None
            }
        )
        switched = {
            symbol: switch
            for symbol, switch in switches.items()
            if symbol in bars and symbol in execution_symbols
        }
        roll_result: ExecutionResult | None = None
        cash = self._cash
        if switched:
            ready_decision, roll_result = self._switch_contracts(
                ts,
                bars,
                ready_decision,
                switched,
                eligible_exit_symbols=eligible_stop_symbols,
                previous_volumes=previous_volumes,
                exposure_prices=exposure_prices,
                primary_symbol=primary_symbol,
            )
            cash += roll_result.cash_delta
            # A position the account did not roll is still on the expiring
            # contract, which nothing on this bar prices.
            unrolled = {
                symbol
                for symbol in switched
                if not self._prices_held_contract(symbol, bars[symbol])
            }
            bars = {symbol: bar for symbol, bar in bars.items() if symbol not in unrolled}
            exposure_prices.update({symbol: self._last_prices[symbol] for symbol in unrolled})
        # A rolled symbol's exits on its switch session are not capped by bar
        # volume (execute_pending_decision_and_stops).
        switch_session_symbols: set[str] = set()
        for symbol in bars.keys() & self._rolled:
            product = self._instruments[symbol].product
            assert product is not None  # validated with the roll key
            if on_switch_session(pd.DatetimeIndex([ts]), product)[0]:
                switch_session_symbols.add(symbol)
        # A halted account runs only engine-owned exits, and any closes its
        # halt kept (_enter_halt), which then fill as a decision does.
        if self._halted and not ready_decision:
            step_result = check_stop_targets(
                self._positions,
                bars,
                ts,
                get_cost_model=self._get_cost_model,
                is_spot=self._is_spot,
                get_margin=self._get_margin,
                max_bar_volume_participation_rate=self._max_bar_volume_participation_rate,
                max_adv_participation_rate=self._max_adv_participation_rate,
                get_volume=lambda symbol: previous_volumes.get(symbol),
                get_lagged_adv=lambda symbol: lagged_adv.get(symbol),
                used_bar_quantity_by_symbol=used_bar_quantity,
                used_adv_quantity_by_symbol=self._adv_filled_quantities,
                eligible_symbols=eligible_stop_symbols,
                get_executable_quantity=self._get_executable_quantity,
                round_up_quantity=self._round_up_quantity,
                bar_cap_exempt_exits=switch_session_symbols,
            )
            staged_cash = cash + step_result.cash_delta
        else:
            max_position_notional = None
            if self._risk_policy.max_position_weight:
                execution_equity, _ = calc_equity(
                    cash,
                    self._positions,
                    get_price=lambda symbol, _position: exposure_prices[symbol],
                    get_cost_model=self._get_cost_model,
                    is_spot=self._is_spot,
                )
                max_position_notional = self._risk_policy.max_position_weight * max(
                    execution_equity, 0.0
                )
            staged_cash, step_result = execute_pending_decision_and_stops(
                ts,
                self._positions,
                cash,
                ready_decision,
                bars,
                get_cost_model=self._get_cost_model,
                is_spot=self._is_spot,
                get_margin=self._get_margin,
                primary_symbol=primary_symbol,
                max_position_notional=max_position_notional,
                max_order_notional=self._risk_policy.max_order_notional,
                max_bar_volume_participation_rate=self._max_bar_volume_participation_rate,
                max_adv_participation_rate=self._max_adv_participation_rate,
                get_previous_volume=lambda symbol: previous_volumes.get(symbol),
                get_lagged_adv=lambda symbol: lagged_adv.get(symbol),
                used_bar_quantity_by_symbol=used_bar_quantity,
                used_adv_quantity_by_symbol=self._adv_filled_quantities,
                eligible_stop_symbols=eligible_stop_symbols,
                # A halted account's kept closes reduce exposure, which a
                # one-legged close of a hedge would breach: none are held to it.
                max_gross_exposure=None if self._halted else self._risk_policy.max_gross_exposure,
                max_net_exposure=None if self._halted else self._risk_policy.max_net_exposure,
                exposure_prices=exposure_prices,
                get_executable_quantity=self._get_executable_quantity,
                validate_intent_prices=self._validate_intent_prices,
                get_min_notional=self._get_min_notional,
                round_up_quantity=self._round_up_quantity,
                entries_refused=self._margin_call_active,
                quantity_step_of=self._quantity_step,
                bar_cap_exempt_exits=switch_session_symbols,
            )
        name_bar_contracts(
            step_result,
            {
                symbol: str(bar[CONTRACT_COLUMN])
                for symbol, bar in bars.items()
                if symbol in self._rolled
            },
        )
        if roll_result is not None:
            step_result = ExecutionResult(
                trades=[*roll_result.trades, *step_result.trades],
                events=[*roll_result.events, *step_result.events],
                cash_delta=roll_result.cash_delta + step_result.cash_delta,
                runtime_events=coalesce_runtime_events(
                    [*roll_result.runtime_events, *step_result.runtime_events]
                ),
                pending_rebalance=step_result.pending_rebalance,
                resting_intents=step_result.resting_intents,
            )
        self._cash = staged_cash
        self._trade_count += len(step_result.trades)
        if step_result.resting_intents:
            resting = list(step_result.resting_intents)
            self._pending_decision = merge_pending_decisions(
                self._pending_decision,
                resting,
                primary_symbol=primary_symbol,
            )
            self._record_resting_since(resting, ts, primary_symbol=primary_symbol)
        self._prune_pending_submissions(primary_symbol=primary_symbol)
        cash_flows = self._apply_financing_cash_flows(ts, bars)
        for symbol in bars.keys() | used_bar_quantity.keys():
            used_quantity[symbol] = used_bar_quantity.get(symbol, 0.0)
        # Last, since an error above takes the whole step back.
        self._publish_action_results(step_result)
        if self._on_financing_cash_flow:
            for cash_flow in cash_flows:
                self._on_financing_cash_flow(cash_flow)

    def _contract_switch(
        self, symbol: str, raw_df: pd.DataFrame, start: datetime
    ) -> ContractSwitch | None:
        """The switch a rolled symbol's bar at ``start`` starts, if any.

        The bar is checked with the one before it against its product's
        schedule (``validate_rolled_bars``), which raises ValueError naming
        what is off. Only a simulation fills the switch; live has rolled
        before the bar (``_live_switches``).
        """
        window = raw_df[raw_df["ts"] <= start].iloc[-2:].set_index("ts")
        product = self._instruments[symbol].product
        assert product is not None  # validated with the roll key
        validate_rolled_bars(window, product)
        if len(window) < 2:
            return None
        expiring, contract = (str(value) for value in window[CONTRACT_COLUMN])
        return ContractSwitch(expiring, contract) if expiring != contract else None

    def _prices_held_contract(self, symbol: str, bar: Mapping[str, object]) -> bool:
        """Whether ``bar`` prices the position held in ``symbol``.

        Always, but for a rolled position not rolled, still on a contract its
        series has moved off: a halted simulation's, or a live one whose
        roll has not gone out yet.
        """
        position = self._positions.get(symbol)
        return (
            symbol not in self._rolled
            or position is None
            or bar.get(CONTRACT_COLUMN)
            == self._instruments[symbol].held_contract(position.entry_at)
        )

    def _rolled_off_their_contract(
        self,
        start: datetime,
        bars: Mapping[str, Mapping[str, object]],
        switches: Mapping[str, ContractSwitch],
    ) -> set[str]:
        """Simulation: rolled symbols whose bar at ``start`` cannot price their position.

        A position rolls on its series' switch bar. One the account did not
        roll there, halted then, is still on the expiring contract while the
        bars price the next, so nothing fills on them. A bar starting at or
        after that contract's last trade halts the run (``Contract Bars
        Ended``), as it fails a backtest.
        """
        stranded: set[str] = set()
        ended: list[str] = []
        for symbol, bar in bars.items():
            position = self._positions.get(symbol)
            if symbol not in self._rolled or position is None:
                continue
            held = self._instruments[symbol].held_contract(position.entry_at)
            listed = self._listed_last_trade(symbol)
            if listed is not None and pd.Timestamp(start) >= listed:
                stranded.add(symbol)
                ended.append(
                    f"{symbol} holds {held}, a {position.quantity:g} {position.side} position, "
                    f"but its last trade was at {listed.isoformat()}, before the "
                    f"{pd.Timestamp(start).isoformat()} bar"
                )
                continue
            switch = switches.get(symbol)
            if not self._prices_held_contract(symbol, bar) and (
                switch is None or switch.expiring != held
            ):
                stranded.add(symbol)
        if ended and not self._halted:
            self._halt_live(
                title="Contract Bars Ended",
                message=(
                    "; ".join(ended) + ". A rolled position rolls on its switch bar, which it "
                    "missed. See Contract Bars Ended in the operational runbook"
                ),
            )
        return stranded

    def _switch_contracts(
        self,
        ts: datetime,
        bars: dict[str, dict[str, float]],
        decision: StrategyDecision,
        switches: Mapping[str, ContractSwitch],
        *,
        eligible_exit_symbols: set[str],
        previous_volumes: Mapping[str, float],
        exposure_prices: Mapping[str, float],
        primary_symbol: str,
    ) -> tuple[StrategyDecision, ExecutionResult]:
        """``execute_contract_switches`` on this step; a roll that cannot run halts.

        A halted account does not roll; its exits on the expiring contract
        still fill. A roll that cannot run (``RollUnavailableError``) halts
        the account (``Roll Incomplete``), which then only exits.
        """

        def switch(decision: StrategyDecision) -> tuple[StrategyDecision, ExecutionResult]:
            return execute_contract_switches(
                ts,
                self._positions,
                self._cash,
                decision,
                bars,
                switches,
                roll=not self._halted,
                get_cost_model=self._get_cost_model,
                is_spot=self._is_spot,
                get_margin=self._get_margin,
                primary_symbol=primary_symbol,
                eligible_exit_symbols=eligible_exit_symbols,
                get_previous_volume=lambda symbol: previous_volumes.get(symbol),
                # A halted account's exits only reduce exposure, as below.
                max_gross_exposure=None if self._halted else self._risk_policy.max_gross_exposure,
                max_net_exposure=None if self._halted else self._risk_policy.max_net_exposure,
                exposure_prices=exposure_prices,
                get_executable_quantity=self._get_executable_quantity,
                round_up_quantity=self._round_up_quantity,
                quantity_step_of=self._quantity_step,
            )

        try:
            return switch(decision)
        except RollUnavailableError as exc:
            self._halt_live(
                title="Roll Incomplete",
                message=f"{exc}. See Roll Incomplete in the operational runbook",
            )
            return switch(self._without_halted_account(decision))

    def _age_positions(self, steps: Sequence[tuple[datetime, Mapping[str, object]]]) -> None:
        """Count each held position's bars in the event, one per bar.

        A bar decided again with a late same-start bar was counted when first
        decided, so only a bar past its symbol's decided watermark counts.
        """
        for start, bars in steps:
            for symbol, position in self._positions.items():
                if symbol in bars and start > self._last_bar_ts.get(
                    symbol, datetime.min.replace(tzinfo=UTC)
                ):
                    position.periods_held += 1

    def _post_fill_risk_violation(self, *, include_net: bool = True) -> str | None:
        """Validate confirmed exposure after an exposure-increasing fill."""
        equity, _ = self._calc_account_snapshot()
        if not self._positions:
            return None
        if equity <= EPSILON:
            return f"account {self._account_id} confirmed equity is non-positive ({equity:.6f})"
        signed_weights = calculate_position_weights(
            self._positions,
            equity,
            prices=self._last_prices,
            get_cost_model=self._get_cost_model,
        )

        max_position_weight = self._risk_policy.max_position_weight
        if max_position_weight is not None:
            for symbol, weight in signed_weights.items():
                if abs(weight) > max_position_weight + EPSILON:
                    return (
                        f"{symbol} confirmed weight {abs(weight):.6f} exceeds "
                        f"max_position_weight={max_position_weight:.6f}"
                    )
        gross = sum(abs(weight) for weight in signed_weights.values())
        max_gross = self._risk_policy.max_gross_exposure
        if max_gross is not None and gross > max_gross + EPSILON:
            return (
                f"account {self._account_id} confirmed gross exposure {gross:.6f} "
                f"exceeds max_gross_exposure={max_gross:.6f}"
            )
        if include_net:
            net = abs(sum(signed_weights.values()))
            max_net = self._risk_policy.max_net_exposure
            if max_net is not None and net > max_net + EPSILON:
                return (
                    f"account {self._account_id} confirmed absolute net exposure "
                    f"{net:.6f} exceeds max_net_exposure={max_net:.6f}"
                )
        return None

    def _get_last_price(self, sym: str, ps: PositionState) -> float:
        try:
            return self._last_prices[sym]
        except KeyError as exc:
            raise ValueError(f"no current valuation mark for open position {sym}") from exc

    def _get_cost_model(self, sym: str) -> CostModel:
        return self._executor.get_cost_model(sym)

    def _get_executable_quantity(self, symbol: str, quantity: float) -> float:
        """Apply the shared instrument quantity contract before broker preparation."""
        return self._instruments[symbol].normalize_quantity(quantity)

    def _is_spot(self, symbol: str) -> bool:
        return self._instruments[symbol].instrument_type == "spot"

    def _get_margin(self, symbol: str) -> MarginSpec | None:
        return self._instruments[symbol].margin

    def _terms_times(self) -> dict[str, datetime]:
        """Each symbol's latest bar start, the instant its margin terms are looked up at.

        Equity points, ``ctx.account.available_margin``, live planning and the
        free-balance check share it, so a decision sees the terms its orders
        are admitted under whether or not the bars share a grid. It takes the
        newest of the bars decided, executed and in progress, and for a held
        symbol none of them covers (a fill persisted before its cycle
        committed), the position's entry.
        """
        times: dict[str, datetime] = {}
        for source in (self._last_bar_ts, self._last_execution_bar_ts, self._cycle_bar_starts):
            for symbol, start in source.items():
                if symbol not in times or start > times[symbol]:
                    times[symbol] = start
        for symbol, position in self._positions.items():
            times.setdefault(symbol, position.entry_at)
        return times

    def _margin_as_of_bar_starts(self) -> Callable[[str], MarginSpec | None]:
        """``get_margin`` with each symbol's spec held at its latest bar start (``_terms_times``)."""
        times = self._terms_times()
        held: dict[str, MarginSpec | None] = {}

        def get_margin(symbol: str) -> MarginSpec | None:
            if symbol not in held:
                spec = self._get_margin(symbol)
                held[symbol] = (
                    spec.as_of(times[symbol]) if spec is not None and symbol in times else spec
                )
            return held[symbol]

        return get_margin

    def _round_up_quantity(self, symbol: str, quantity: float) -> float:
        return self._instruments[symbol].round_up_quantity(quantity)

    def _quantity_step(self, symbol: str) -> float | None:
        return self._instruments[symbol].quantity_step

    def _validate_intent_prices(self, symbol: str, intent: OrderIntent) -> None:
        """Apply the shared authoritative price grid before broker preparation."""
        self._instruments[symbol].validate_order_prices(intent)

    def _get_min_notional(self, symbol: str) -> float | None:
        """Return the shared entry-order minimum, when configured."""
        return self._instruments[symbol].min_notional

    def _can_short(self, symbol: str) -> bool:
        """Apply the shared instrument short restriction before broker preparation."""
        return self._instruments[symbol].can_short

    def _apply_financing_cash_flows(
        self,
        ts: datetime,
        bars: Mapping[str, Mapping[str, object]],
    ) -> list[FinancingCashFlow]:
        """Book each simulation financing observation at most once, and return what it booked.

        Funding and borrow accrue off the same bar event and share one
        per-symbol gate: both are consumed together or not at all.
        """
        bar_start = pd.Timestamp(ts).to_pydatetime()
        eligible_bars = {
            symbol: bar
            for symbol, bar in bars.items()
            if ts
            > self._last_financing_ts.get(
                symbol,
                datetime.min.replace(tzinfo=UTC),
            )
        }
        due_funding: dict[str, dict[datetime, list[datetime]]] = {}
        for symbol in sorted(bars.keys() & self._funding_bars.keys()):
            # Settlements before the first bar this run charges are not its
            # own, so none of them is ever due.
            self._last_funding_settled_at.setdefault(symbol, bar_start - timedelta(microseconds=1))
            self._record_funding_bar(symbol, bar_start, bars[symbol])
            if symbol in eligible_bars and (due := self._due_funding(symbol, bar_start)):
                due_funding[symbol] = due
        cash_flows = [
            cash_flow
            for symbol, due in due_funding.items()
            for cash_flow in self._charge_funding(symbol, due)
        ]
        borrow_symbols, borrow_cash_flows = calculate_borrow_cash_flows(
            ts,
            eligible_bars,
            self._positions,
            get_cost_model=self._get_cost_model,
        )
        cash_flows.extend(borrow_cash_flows)
        for symbol in (*due_funding, *borrow_symbols):
            self._last_financing_ts[symbol] = ts
        for symbol, due in due_funding.items():
            self._mark_funding_paid(symbol, due)
        for symbol in bars.keys() & self._funding_bars.keys():
            self._bound_funding_bars(symbol)
        for cash_flow in cash_flows:
            self._cash += cash_flow.cash_flow
        if cash_flows:
            self._performance_dirty = True
        return cash_flows

    def _record_funding_bar(
        self, symbol: str, bar_start: datetime, bar: Mapping[str, object]
    ) -> None:
        """Keep what a settlement in this bar is charged on, however late it is read."""
        recorded = self._funding_bars[symbol]
        position = self._positions.get(symbol)
        again = recorded.get(bar_start)
        recorded[bar_start] = (
            FundingBar(
                side=position.side,
                quantity=float(position.quantity),
                mark_price=funding_mark_price(symbol, bar),
                entry_at=position.entry_at,
                group_id=position.group_id,
                payments=again.payments if again is not None else 0,
            )
            if position is not None
            else None
        )

    def _due_funding(self, symbol: str, bar_start: datetime) -> dict[datetime, list[datetime]]:
        """Every settlement due through this bar and not yet paid, by the bar it charges.

        A settlement charges the first bar ending after it, the bar
        ``attach_funding_rate`` puts it on, and stays due until paid, so one
        read only after its bar was processed is paid on a later bar instead
        of never. Each is paid once: a later settlement inside a bar already
        paid for is due alone.
        """
        paid_through = self._last_funding_settled_at[symbol]
        bar_end = bar_start + self._interval_delta
        due: dict[datetime, list[datetime]] = {}
        for settled_at in sorted(self._funding_settlements[symbol]):
            if paid_through < settled_at < bar_end:
                charged = min(
                    start
                    for start in self._funding_bars[symbol]
                    if settled_at < start + self._interval_delta
                )
                due.setdefault(charged, []).append(settled_at)
        return due

    def _charge_funding(
        self, symbol: str, due: Mapping[datetime, Sequence[datetime]]
    ) -> list[FinancingCashFlow]:
        """Each bar's due settlements, charged on the position and price the bar left.

        However late they are read, as a backtest charges them; the position
        held by then may be another one. A payment is stamped with the bar it
        charges, so it is attributed to the quantity then open, and each
        further one to the same bar a microsecond later, since the time tells
        a symbol's payments apart. The settlement's own time would not do: in
        a gap it comes before the fills of the bar it charges. Everything the
        stamp depends on is checkpointed, so a payment made again after a
        crash replaces its first copy.
        """
        cash_flows: list[FinancingCashFlow] = []
        for start, settled in due.items():
            bar = self._funding_bars[symbol][start]
            if bar is None:
                continue
            rate = sum(self._funding_settlements[symbol][at] for at in settled)
            _, payments = calculate_funding_cash_flows(
                start + timedelta(microseconds=bar.payments),
                {symbol: {"close": bar.mark_price, FUNDING_RATE_FIELD: rate}},
                {symbol: bar},
                get_cost_model=self._get_cost_model,
            )
            cash_flows.extend(payments)
        return cash_flows

    def _mark_funding_paid(self, symbol: str, due: Mapping[datetime, Sequence[datetime]]) -> None:
        """Move the paid watermark past ``due`` and forget what it leaves behind."""
        paid_through = max(at for settled in due.values() for at in settled)
        self._last_funding_settled_at[symbol] = paid_through
        self._funding_settlements[symbol] = {
            at: rate for at, rate in self._funding_settlements[symbol].items() if at > paid_through
        }
        self._funding_bars[symbol] = {
            start: replace(bar, payments=bar.payments + 1) if bar and start in due else bar
            for start, bar in self._funding_bars[symbol].items()
            if start + self._interval_delta > paid_through
        }

    def _bound_funding_bars(self, symbol: str) -> None:
        """Keep at most ``MAX_FUNDING_BARS``, dropping the oldest.

        No settlement in a dropped bar is due any more: what it would be
        charged on is gone, which the operator is told once until a
        settlement is paid. A flat bar gives up nothing.
        """
        recorded = self._funding_bars[symbol]
        if len(recorded) <= MAX_FUNDING_BARS:
            self._alerts.resolve("funding_uncharged", symbol=symbol)
            return
        dropped = min(recorded)
        held = recorded.pop(dropped) is not None
        self._last_funding_settled_at[symbol] = (
            dropped + self._interval_delta - timedelta(microseconds=1)
        )
        if held:
            self._alerts.fire(
                "funding_uncharged",
                f"no funding settlement read for {MAX_FUNDING_BARS} bars; until one is, any in "
                f"the bars from {self._alerts.format_time(dropped)} on is given up, so cash and "
                "P&L leave it out",
                symbol=symbol,
                key=f"{symbol} funding given up",
            )

    def _refresh_funding_settlements(self, symbol: str, frame: pd.DataFrame | None) -> None:
        """Fetch every settlement after the paid watermark into the ledger.

        From the watermark, not from the bars just fetched: bars can come from
        a ``warmup_fetcher`` or be replayed after a restart, and a settlement
        can be published bars after its own bar closed. Each one stays due
        until paid, so the ledger holds all of them before a bar is processed.
        Until something is paid it starts at the oldest cached bar. Only a
        fetch that brings a bar the run has not processed asks, since no
        other bar can pay.

        Runs on the thread fetching ``symbol``, the only one that touches its
        ledger until the cycle's fetches are done. Times are kept to the
        microsecond the checkpointed watermark holds, so a settlement once
        paid always compares as paid.
        """
        history = self._funding_histories.get(symbol)
        if history is None or frame is None or frame.empty:
            return
        processed = self._last_bar_ts.get(symbol)
        if processed is not None and pd.Timestamp(frame["ts"].iloc[-1]) <= processed:
            return
        since = self._last_funding_settled_at.get(symbol, pd.Timestamp(frame["ts"].iloc[0]))
        try:
            settlements = history(
                self._instruments[symbol].venue_symbol,
                since=pd.Timestamp(since).floor("ms").value // 1_000_000,
                limit=None,
            )
        except Exception:
            # The bars stand without it; whatever this fetch missed stays due
            # and is paid once a later fetch brings it.
            if symbol not in self._funding_history_failing:
                self._funding_history_failing.add(symbol)
                logger.warning(
                    "%s funding settlements unavailable; positions in it are not "
                    "charged funding until a fetch succeeds",
                    symbol,
                    exc_info=True,
                )
            return
        self._funding_history_failing.discard(symbol)
        if settlements.empty:
            return
        times = pd.to_datetime(settlements["ts"], utc=True)
        # Unknown is not free, and one settlement is paid once.
        if settlements[FUNDING_RATE_FIELD].isna().any():
            raise ValueError(f"{symbol} funding settlements must all carry a funding_rate")
        if not times.is_unique:
            raise ValueError(f"{symbol} funding settlement times must be unique")
        ledger = self._funding_settlements[symbol]
        for settled_at, rate in zip(times, settlements[FUNDING_RATE_FIELD], strict=True):
            ledger[settled_at.floor("us").to_pydatetime()] = float(rate)

    def _book_past(self, ts: datetime) -> bool:
        """Whether a later event is committed, bar executed or equity point written.

        The book then holds later fills or prices, so an event at ``ts`` is
        decided late: it no longer replaces what a later bar acted on, and its
        point would be valued with prices from after it. Each condition can
        hold alone: a live decision whose orders fail commits its event
        without an execution watermark or point, and off one grid a later
        event's bars can start before ``ts``.
        """
        return (
            any(executed > ts for executed in self._last_execution_bar_ts.values())
            or (self._prev_equity_ts is not None and ts < self._prev_equity_ts)
            or (self._last_cycle_ts is not None and ts < self._last_cycle_ts)
        )

    def _calc_account_snapshot(self) -> tuple[float, dict[str, Position]]:
        return calc_equity(
            self._cash,
            self._positions,
            get_price=self._get_last_price,
            get_cost_model=self._get_cost_model,
            is_spot=self._is_spot,
        )

    def _check_drawdown(
        self, ts: datetime, *, decided_at: datetime | None = None
    ) -> tuple[float, float]:
        """Value the book, raise the peak, and flatten and halt past ``max_drawdown_rate``.

        ``decided_at`` is when an event's breach is decided; a simulated exit
        it queues fills on its symbol's first bar that starts at or after then.
        Returns the equity and drawdown left after any flatten.
        """
        equity, _ = self._calc_account_snapshot()
        self._equity_peak = max(self._equity_peak, equity)
        drawdown = (
            (equity - self._equity_peak) / self._equity_peak if self._equity_peak > 0 else 0.0
        )
        if (
            self._risk_policy.max_drawdown_rate
            and not self._halted
            and drawdown <= -self._risk_policy.max_drawdown_rate
        ):
            with self._acting_through_store_outage():
                self._flatten_account_and_halt(
                    ts,
                    reason=REASON_DRAWDOWN_BREACH,
                    title="Max Drawdown Breach",
                    detail=f"drawdown={drawdown:.2%} <= -{self._risk_policy.max_drawdown_rate:.2%}",
                    decided_at=decided_at,
                )
            equity, _ = self._calc_account_snapshot()
            drawdown = (
                (equity - self._equity_peak) / self._equity_peak if self._equity_peak > 0 else 0.0
            )
        return equity, drawdown

    def _check_margin(
        self,
        ts: datetime,
        *,
        decided_at: datetime | None,
        primary_symbol: str,
        latest_bar_starts: Mapping[str, datetime],
    ) -> None:
        """Simulation: judge this equity point for a margin call, as a backtest does.

        Queued reductions fill on each symbol's first bar that starts at or
        after ``decided_at``; while the call lasts, entries are refused and
        the strategy's closes still run (``refuse_entries_in_margin_call``).
        A bankrupt account is flattened and
        halted like a drawdown breach. Live leaves margin calls to the broker:
        its ledger books no funding or borrow, so a call computed from it
        would drift from the venue's, and the broker's liquidation shows up
        as a position mismatch that halts the run.

        Every state change comes before the events that record it, which go
        out through ``_record_runtime_event`` and so never raise.
        """
        evaluation = evaluate_margin(
            self._cash,
            self._positions,
            prices=self._last_prices,
            get_cost_model=self._get_cost_model,
            is_spot=self._is_spot,
            get_margin=self._get_margin,
            at=latest_bar_starts,
            round_up_quantity=self._round_up_quantity,
            in_margin_call=self._margin_call_active,
        )
        account = evaluation.account
        if evaluation.bankrupt:
            # The equity point just recorded is the one that makes the stored
            # KPIs bankrupt.
            self._performance_dirty = True
            try:
                with self._acting_through_store_outage():
                    self._flatten_account_and_halt(
                        ts,
                        reason=REASON_LIQUIDATION,
                        title="Bankrupt Account",
                        detail=f"equity={account.equity:.2f} is not positive",
                        decided_at=decided_at,
                    )
            finally:
                self._record_runtime_event("margin_call", margin_call_detail(evaluation), ts=ts)
            self._refresh_performance()
            return
        refusals: list[RuntimeEvent] = []
        if evaluation.in_margin_call and not self._margin_call_active:
            self._pending_decision, refusals = refuse_entries_in_margin_call(
                ts, self._pending_decision, primary_symbol=primary_symbol
            )
            self._prune_pending_submissions(primary_symbol=primary_symbol)
        if evaluation.reductions:
            queue_margin_reductions(self._positions, evaluation.reductions)
            if decided_at is not None:
                self._market_exit_decided_at.update(
                    dict.fromkeys(evaluation.reductions, decided_at)
                )
        self._margin_call_active = evaluation.in_margin_call
        if evaluation.reductions:
            logger.warning(
                "LiveTrader account %s in margin call at %s: equity %.2f below maintenance "
                "%.2f; reductions queued for %s",
                self._account_id,
                ts,
                account.equity,
                account.maintenance_margin,
                sorted(evaluation.reductions),
            )
            self._record_runtime_event("margin_call", margin_call_detail(evaluation), ts=ts)
        self._record_margin_call_refusals(refusals)

    def _record_margin_call_refusals(self, refusals: list[RuntimeEvent]) -> None:
        for event in refusals:
            self._record_runtime_event(
                event.event_type, event.detail, symbol=event.symbol, ts=event.ts
            )

    def _check_drawdown_while_orders_work(self, frames: Mapping[str, pd.DataFrame]) -> None:
        """Mark the book on each frame's latest completed bar and check drawdown.

        A working order holds every strategy decision for as long as it rests,
        days for a day or gtc limit with no timeout, and so does a state store
        outage the order work meets, for as long as it lasts; the breaker must
        wait with neither. A breach cancels the order before the exits go out,
        as on a decided bar. Only the marks and the peak move: the bar stays
        undecided for the decision that follows the order, and the equity
        curve keeps one point per decided bar. Stamped with the wall clock,
        since the breach is not a decision on any bar.

        It waits, as a decision does, while a required feed has no usable
        bar for a held symbol: valued at its old mark, one leg of a hedged
        book could show a breach the other offsets, or hide one. The
        stale-data and not-ready alerts already speak for that feed.
        """
        unready = set(self._positions) - set(frames) - self._optional_symbols
        if unready:
            logger.debug("Drawdown check waits for %s", sorted(unready))
            return
        moved = False
        for symbol, frame in frames.items():
            if not self._prices_held_contract(symbol, frame.iloc[-1]):
                continue
            close = float(frame["close"].iloc[-1])
            if not isfinite(close) or close <= 0:
                raise ValueError(f"{symbol} has invalid latest close: {close}")
            moved = moved or self._last_prices.get(symbol) != close
            self._last_prices[symbol] = close
        self._check_drawdown(self._utc_now())
        # A restart measures drawdown from the checkpointed peak.
        if moved and not self._halted:
            self._persist_state()

    @staticmethod
    def _signal_inputs(symbol: str, ts: datetime, bar: Mapping[str, object]) -> SignalInputs | None:
        """The inputs a signal on this bar was decided from, if the strategy gave any.

        Inputs only explain a signal, so any failure to prepare them costs the
        record its inputs, never the cycle: the strategy still decides on this
        bar and its orders still go out.
        """
        try:
            return validate_signal_inputs(bar.get(SIGNAL_INPUTS_COLUMN))
        except Exception as exc:
            logger.warning(
                "Signal inputs for %s at %s are not stored: %s: %s",
                symbol,
                ts,
                type(exc).__name__,
                exc,
            )
            return None

    def _record_equity(self, ts: datetime, *, decided_at: datetime | None = None) -> None:
        """Calculate equity + drawdown, check the max-drawdown circuit
        breaker, call on_bar callback, and count the bar into the summary window."""
        equity, drawdown = self._check_drawdown(ts, decided_at=decided_at)

        # A point written again, when its bar is decided again or its cycle
        # retried, keeps its return over the point before it and counts every
        # fill since that point in its turnover.
        rewrite = ts == self._prev_equity_ts and self._prev_equity_base is not None
        base = self._prev_equity_base if rewrite else self._prev_equity
        traded_notional = self._pending_traded_notional + (
            self._prev_equity_traded_notional if rewrite else 0.0
        )
        period_return = equity / base - 1.0 if base > 0 else 0.0
        self._prev_equity, self._prev_equity_ts, self._prev_equity_base = equity, ts, base
        self._prev_equity_traded_notional = traded_notional
        self._portfolio_diagnostics = (
            *self._exposures(equity),
            traded_notional / equity if equity > EPSILON else 0.0,
        )
        self._pending_traded_notional = 0.0
        if self._on_bar:
            gross, net, concentration, turnover = self._portfolio_diagnostics
            self._on_bar(
                self._run_id,
                ts,
                self._account_id,
                self._currency,
                equity,
                drawdown,
                period_return,
                gross,
                net,
                concentration,
                turnover,
            )
        # The current equity point must exist before KPI recomputation.
        self._refresh_performance()

        # Bars in the weekly summary's window (_send_summary_if_due).
        self._status_period_count += 1

    def _exposures(self, equity: float) -> tuple[float, float, float]:
        """The held positions' gross and net exposure and largest weight, over ``equity``."""
        weights = calculate_position_weights(
            self._positions,
            equity,
            prices=self._last_prices,
            get_cost_model=self._get_cost_model,
        ).values()
        return (
            sum(abs(weight) for weight in weights),
            sum(weights),
            max((abs(weight) for weight in weights), default=0.0),
        )

    def _refresh_performance(self) -> None:
        """Recompute the stored KPIs when a fill, payment or bankruptcy changed them."""
        if self._performance_dirty:
            if self._on_performance:
                self._on_performance(self._run_id, self._account_id)
            self._performance_dirty = False

    def _flatten_account_and_halt(
        self,
        ts: datetime,
        *,
        reason: str,
        title: str,
        detail: str,
        decided_at: datetime | None = None,
    ) -> None:
        """Queue or submit exits for every position, halt, and alert the outcome.

        Live exits queue behind working orders and are sized from the book
        those leave, so working orders are cancelled first, as for an
        operator flatten. Until the venue confirms every one ended, the halt
        owes their cancellation and no exit goes out; ``_retry_halt`` sends
        the exits once that completes, after a restart too, since the wait is
        checkpointed.

        Sending them alerts the outcome under the same title, which the
        breach's own alert could not know, but records no second ``halted``
        event: the breach halted the account once.

        Callers run it in ``_acting_through_store_outage``, so a store outage
        holds back neither the cancels nor the exits; the alert then says the
        halt is not recorded yet.
        """
        halted = self._halted
        on_disk, disk_note = self._write_halt_file(title, detail)
        exit_queued = False
        exits_owed = False
        submit_failure: Exception | None = None
        cancel_failure: Exception | None = None
        cancel_note = ""
        held_before = set(self._positions)
        if not self._executor.simulation and self._active_orders:
            cancel_failure, cancel_note = self._cancel_for_halt()
            exits_owed = self._halt_cancels_pending
        # A flatten supersedes any roll still in flight: a roll's close whose
        # cancel the venue has not confirmed now only closes, so a late fill
        # owes no open, and no series a roll left flat reopens.
        for tracked in self._active_orders:
            if tracked.roll and tracked.request.position_effect == "close":
                tracked.roll = False
        self._owed_roll_opens.clear()
        if self._executor.simulation:
            queue_market_exit_all(self._positions, reason=reason)
            if decided_at is not None:
                self._market_exit_decided_at.update(dict.fromkeys(self._positions, decided_at))
            flattened = not self._positions
            exit_queued = not flattened
        elif exits_owed:
            self._pending_flatten = PendingFlatten(reason=reason, title=title, detail=detail)
            flattened = False
        else:
            actions = [
                OrderIntent(action="close", symbol=symbol, reason=reason)
                for symbol in self._positions
            ]
            reference_bars = {
                symbol: {"close": self._last_prices[symbol]}
                for symbol in self._positions
                if symbol in self._last_prices
            }
            # An exit with no reference price cannot be sized or checked, so it
            # stays open, recorded, instead of failing every other exit.
            for symbol, position in self._positions.items():
                if symbol not in reference_bars:
                    self._report_skipped_close(
                        symbol,
                        quantity=position.quantity,
                        held=position.quantity,
                        ts=ts,
                        reason="close_without_mark",
                        title="Close Without Mark",
                        cause="no current valuation mark to price the exit",
                    )
            # Live emergency exits submit the full remaining quantity. Broker
            # execution reports remain authoritative for partial fills.
            self._flatten_at = ts
            try:
                # Sent on an account already halted, they are done once none is tracked.
                flattened = self._execute_live_decision(
                    actions,
                    reference_bars,
                    ts,
                    apply_volume_limit=False,
                ) or (halted and not self._active_orders)
            except Exception as exc:
                if self._halted and not halted:
                    # A halt during submission has alerted already.
                    raise
                # Queueing the exits checkpoints them first, so a failed
                # write other than a store outage fails here, before the
                # account is halted.
                submit_failure = exc
                flattened = False
            finally:
                self._flatten_at = None
        self._enter_halt()
        failure, note = self._persist_halt(cancel_on_retry=exits_owed, on_disk=on_disk)
        if submit_failure is not None:
            outcome = f"exit submission failed ({type(submit_failure).__name__}: {submit_failure})"
        elif exits_owed:
            outcome = "exits wait on the working orders' cancellation"
        elif flattened and self._positions and set(self._positions) == held_before:
            outcome = f"no position fully closed; {', '.join(sorted(self._positions))} remain open"
        elif flattened and self._positions:
            outcome = f"closed all but {', '.join(sorted(self._positions))}, which remain open"
        elif flattened:
            outcome = "flattened account positions"
        elif exit_queued:
            outcome = "market exits queued for next observed opens"
        elif self._active_orders:
            outcome = "flattening in progress"
        else:
            outcome = "flatten attempt failed"
        ending = "once the working orders ended; still halted" if halted else "and halted"
        message = f"{detail} — {outcome} {ending}{cancel_note}{disk_note}{note}"
        # On an account already halted, exits that went out or still wait are
        # a step of the halt alerted before; exits that failed, or positions
        # left open with nothing working to close them, need a person.
        unclosed = submit_failure is not None or (
            bool(self._positions) and not exits_owed and not exit_queued and not self._active_orders
        )
        if halted and unclosed:
            self._alerts.fire(
                "flatten_failed", f"{title}: {message}", key=f"{title.lower()}, not closed"
            )
        elif halted:
            self._alerts.fire("halt_progress", f"{title}: {message}")
        else:
            self._alert_halt(title, message, stopped=outcome)
        logger.warning(
            "LiveTrader account %s halted at %s: %s %s — %s",
            self._account_id,
            ts,
            title,
            detail,
            outcome,
        )
        if not halted:
            self._record_runtime_event(
                "halted", {"reason": title, "message": f"{detail} — {outcome}"}
            )
        if submit_failure is not None:
            raise submit_failure
        if cancel_failure is not None:
            raise cancel_failure
        if failure is not None:
            raise failure

    def _run_requested_halt(self) -> bool:
        """Apply pending ``request_halt`` calls from the polling thread.

        First in the cycle, so a planned order is never submitted, and a
        pending flatten is refused rather than having its exits cancelled.
        Returns whether it sent a halt's owed cancellation pass.
        """
        reasons = self._drain_halt_requests()
        self._log_halt_request_write_failures()
        if not reasons:
            return False
        # A manual halt of a halted account skips _enter_halt, yet drops a reset too.
        self._drop_pending_halt_reset()
        return self._apply_manual_halt("; ".join(reasons))

    def _drain_halt_requests(self) -> list[str]:
        reasons: list[str] = []
        while True:
            try:
                reasons.append(self._halt_requests.get_nowait())
            except Empty:
                return reasons

    def _run_requested_halt_reset(self) -> bool:
        """Apply a pending ``request_halt_reset`` through ``reset_halt``, alerting the outcome.

        Returns whether the account was reset.
        """
        if not self._drain_halt_reset_requests():
            return False
        if not self._halted:
            # A reset would re-base a running account's drawdown peak unasked.
            self._refuse_requested_reset("the account is not halted")
            return False
        try:
            self.reset_halt()
        except halt_recovery.HaltResetRefusedError as exc:
            # reset_halt recorded the readiness reason as a runtime event.
            self._refuse_requested_reset(str(exc))
            return False
        except Exception as exc:
            if self._halted:
                self._refuse_requested_reset(f"{type(exc).__name__}: {exc}")
            else:
                # Applied in memory; only its checkpoint failed.
                self._alerts.fire(
                    "store_write_failing",
                    f"halt reset checkpoint not written ({type(exc).__name__}: {exc}), "
                    "so a restart now would resume halted.",
                    subject="halt_reset",
                    key="halt reset not saved",
                )
            raise
        logger.warning("Halt reset by request")
        return True

    def _drop_pending_halt_reset(self) -> None:
        # The order of the two is unknown, and a reset must never undo a later halt.
        if self._drain_halt_reset_requests():
            self._refuse_requested_reset("a halt was applied while the reset was pending")

    def _refuse_requested_reset(self, cause: str) -> None:
        logger.error("Halt reset request refused: %s", cause)
        self._alerts.fire(
            "halt_reset_refused", f"{cause}; nothing was reset.", key=cause.replace("_", " ")
        )

    def _drain_halt_reset_requests(self) -> bool:
        requested = False
        while True:
            try:
                self._halt_reset_requests.get_nowait()
            except Empty:
                return requested
            requested = True

    def _run_requested_flatten(self) -> None:
        """Act on a pending ``request_flatten`` from the polling thread.

        Not on a lost broker session: its exits could not go out, so
        ``_exit_on_session_lost`` turns the request into a halt.
        """
        if self._session_lost is not None:
            return
        with self._flatten_request_lock:
            request = self._flatten_request
        if request is None:
            return
        reason = request[1]
        if self._halted:
            # The refusal says how the wait ended; a resolved one would read as done.
            self._flatten_waits = 0
            self._alerts.retain("flatten_waiting", ())
            self._clear_flatten_request(request)
            logger.error("Operator flatten refused while halted: %s", reason)
            self._alerts.fire(
                "flatten_refused",
                f"{reason} — the account is halted, so its book may not be safe to trade "
                "from; nothing was submitted.",
                key="account halted",
            )
            return
        if self._resume_unverified:
            # A reset book is not traded on until a reconciliation round
            # matches it; the request waits for that like any decision.
            return
        if not self._executor.simulation and self._active_orders:
            # Exits queue behind working orders, so those are cancelled first;
            # a cancellation the venue has not confirmed retries next cycle.
            timed_out = [
                tracked
                for tracked in self._active_orders
                if tracked.placement_attempted and self._live_order_timed_out(tracked)
            ]
            try:
                self._cancel_active_orders()
            except ReportNotAppliedError as exc:
                # Not a halt: one transient answer would then refuse the
                # flatten, and the cancel goes out again each cycle anyway.
                if exc.order not in self._active_orders:
                    # Its cancel's own answer applied and ended it.
                    self._alert_unapplied(exc)
                else:
                    self._flatten_waits += 1
                    self._alert_unapplied(exc, "; the operator flatten waits for it")
                    return
            finally:
                # Ended here rather than by its timeout's cancel, it fails
                # nothing: the account halts once, with this flatten's alert.
                for tracked in timed_out:
                    if tracked not in self._active_orders and tracked.status != "filled":
                        logger.warning(
                            "%s order_id=%s past its timeout ended %s in the operator flatten",
                            tracked.request.symbol,
                            tracked.order_id or "unassigned",
                            tracked.status,
                        )
            if self._active_orders:
                self._flatten_waits += 1
                summary = self._tracked_orders_summary()
                if self._flatten_waits == 1:
                    logger.info("Operator flatten waits for cancels to be confirmed: %s", summary)
                    return
                # Neither a cycle error nor a timeout will speak for it: the
                # venue may be down, or never confirm a cancel it answered.
                self._alerts.fire(
                    "flatten_waiting",
                    f"{reason} — no exit goes out until the venue confirms these orders "
                    f"ended: {summary}",
                    content=summary,
                    key="orders still open",
                )
                return
        self._flatten_waits = 0
        self._alerts.resolve("flatten_waiting")
        self._clear_flatten_request(request)
        self._flatten_account_and_halt(
            self._utc_now(),
            reason=REASON_OPERATOR_FLATTEN,
            title="Operator Flatten",
            detail=reason,
        )

    def _flatten_cancels_this_cycle(self) -> bool:
        """Whether a requested flatten will poll and cancel every tracked order.

        Order work it is about to do is left to it, so an order is not
        cancelled twice in one cycle nor reported twice, and nothing halts the
        account ahead of it. A request that lands while the strategy's orders
        go out stops them at the next order, for the flatten to drop; one
        that lands as a flatten submits its exits leaves them going out.
        """
        with self._flatten_request_lock:
            requested = self._flatten_request is not None
        return (
            requested
            and self._session_lost is None
            and self._flatten_at is None
            and not self._halted
            and not self._resume_unverified
        )

    def _clear_flatten_request(self, handled: tuple[int, str]) -> None:
        # A request that arrived after ``handled`` was read stays pending.
        with self._flatten_request_lock:
            if self._flatten_request == handled:
                self._flatten_request = None
