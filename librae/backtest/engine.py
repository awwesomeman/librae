"""Backtest engine — bar-by-bar execution with Strategy + Executor pattern.

Usage:
    from librae.core.run_config import RunConfig

    bt = Backtest(data=df, strategy=my_strategy, config=config)
    bt.run()
    output = bt.build_output()

The engine owns all position state. Strategies only observe via Context.
Execution uses deterministic simulation functions from core.executor.
Shared PnL calculation uses calc_trade_pnl() from core.executor.

Data format: MultiIndex DataFrame (symbol, datetime) with OHLCV + features.
Single-asset is a special case where symbols has one element.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable, Container, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from numbers import Real
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

from librae.backtest.result import (
    AccountBacktestResult,
    AllocationSnapshot,
    BacktestResult,
    EquitySnapshot,
    ExecutionFacts,
    PortfolioSnapshot,
    PositionSnapshot,
)
from librae.core import EPSILON

if TYPE_CHECKING:
    from librae.backtest.schema import (
        AllocationSnapshotPoint,
        BacktestOutput,
        EquityCurvePoint,
        FinancingCashFlowRecord,
        PositionEventRecord,
        PositionSnapshotPoint,
        StrategyMetrics,
    )
    from librae.config.symbols import SymbolInfo
    from librae.core.run_config import RunConfig

from librae.core.cost_model import CostModel, market_default_cost_fields
from librae.core.executor import (
    REASON_DRAWDOWN_BREACH,
    REASON_FORCE_CLOSE,
    ContractSwitch,
    ExecutionResult,
    ExecutionUnavailableError,
    PortfolioRebalanceState,
    PositionEvent,
    RebalanceOrderState,
    RuntimeEvent,
    TradeResult,
    calc_equity,
    calculate_position_weights,
    calculate_signed_position_notionals,
    check_stop_targets,
    coalesce_runtime_events,
    execute_contract_switches,
    execute_pending_decision_and_stops,
    liquidate_all,
    log_opposite_side_refusals,
    merge_pending_decisions,
    name_bar_contracts,
    partition_pending_decision,
    queue_market_exit_all,
    refuse_cross_grid_legs,
    refuse_entries_in_margin_call,
    validate_strategy_decision,
)
from librae.core.financing import (
    FUNDING_RATE_FIELD,
    FUNDING_SETTLED_AT_FIELD,
    FinancingCashFlow,
    calculate_borrow_cash_flows,
    calculate_funding_cash_flows,
)
from librae.core.liquidity import calculate_lagged_adv
from librae.core.margin import (
    REASON_LIQUIDATION,
    MarginSpec,
    calc_available_margin,
    evaluate_margin,
    margin_call_detail,
    queue_margin_reductions,
)
from librae.core.market_data import (
    AVAILABLE_AT_COLUMN,
    CONTRACT_COLUMN,
    ROLL_COLUMNS,
    BatchFeatureFn,
    FeatureBatch,
    MarketDataSubscription,
    MarketDataView,
    _detach_object_features,
    _MarketDataSource,
    bar_grids_align,
    evaluate_batch_features,
    normalize_bar_times,
    subscription_from_instrument,
    validate_bar_cadence,
    validate_feature_frame,
    validate_ohlcv_values,
)
from librae.core.resting_orders import (
    expire_day_intents,
    replace_resting_intents,
    require_resting_sessions,
    resting_session_of,
)
from librae.core.rolled_series import on_switch_session, validate_rolled_bars
from librae.core.run_config import (
    MARKET_DATA_SESSION_MODES,
    ExecutionPolicy,
    MarketDataSessionMode,
    RiskPolicy,
)
from librae.core.strategy import (
    SIGNAL_INPUTS_COLUMN,
    AccountSnapshot,
    Context,
    OrderIntent,
    PortfolioWeights,
    Position,
    PositionState,
    Strategy,
    StrategyDecision,
)
from librae.core.taifex import final_settlement_follows, taifex_final_settlement_day
from librae.core.trading_calendar import (
    ALWAYS_OPEN_CALENDAR,
    TAIFEX_INDEX_CALENDAR,
    bucket_geometry_is_known,
    close_of_next_period,
    decision_bar_start,
    decision_time_problem,
    decision_times,
    period_start,
    segment_closes,
    session_bounds,
    session_label,
    session_labels,
    session_ordinals,
    validate_calendar_id,
)
from librae.core.utils import (
    generate_run_id,
    infer_timeframe,
    interval_to_timedelta,
    make_event_id,
    timeframe_for_interval,
    to_canonical,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _DecisionEnvelope:
    """One strategy emission and the information frontier that caused it."""

    decision: StrategyDecision
    decision_at: pd.Timestamp | None
    # Bar timestamp this decision FIRST rested on, set only once the executor
    # reports it unresolved. A decision is emitted on one bar and first
    # executable on the next, so anchoring a "day" lifetime to the emitting bar
    # would expire it before it was ever eligible — on daily data, always.
    # None until the decision has actually rested.
    resting_since: pd.Timestamp | None = None
    # A decision made at a decide_at time is cancelled at the first bar
    # starting at or after this, the close of the time's session, if it has
    # not reached the executor by then: it never fills in a later session.
    cancel_at: pd.Timestamp | None = None


def _enveloped_decision(envelopes: Sequence[_DecisionEnvelope]) -> StrategyDecision:
    """Rebuild the executor's public decision shape without losing envelopes."""
    decision: StrategyDecision = []
    for envelope in envelopes:
        decision = merge_pending_decisions(
            decision,
            envelope.decision,
            primary_symbol="",
        )
    return decision


def _merge_enveloped_decision(
    envelopes: Sequence[_DecisionEnvelope],
    new_decision: StrategyDecision,
    *,
    decision_at: pd.Timestamp | None,
    primary_symbol: str,
    cancel_at: pd.Timestamp | None,
) -> list[_DecisionEnvelope]:
    """Apply legacy pending-decision merge rules while preserving causal time."""
    pending = _enveloped_decision(envelopes)
    merge_pending_decisions(pending, new_decision, primary_symbol=primary_symbol)
    if not isinstance(new_decision, PortfolioWeights):
        pending_group_ids = {
            intent.group_id
            for envelope in envelopes
            if not isinstance(envelope.decision, PortfolioWeights)
            for intent in envelope.decision
            if intent.group_id is not None
        }
        new_group_ids = {intent.group_id for intent in new_decision if intent.group_id is not None}
        reused_group_ids = pending_group_ids & new_group_ids
        if reused_group_ids:
            raise ValueError(
                "strategy reused pending group_id across decision emissions: "
                f"{sorted(reused_group_ids)}"
            )
    if not new_decision:
        return list(envelopes)
    envelope = _DecisionEnvelope(
        decision=list(new_decision)
        if not isinstance(new_decision, PortfolioWeights)
        else new_decision,
        decision_at=decision_at,
        cancel_at=cancel_at,
    )
    if isinstance(pending, PortfolioWeights):
        return [envelope]
    return [*envelopes, envelope]


def _partition_enveloped_decisions(
    envelopes: Sequence[_DecisionEnvelope],
    ts: pd.Timestamp,
    bars: dict[str, dict[str, float]],
    positions: dict[str, PositionState],
    *,
    primary_symbol: str,
) -> tuple[StrategyDecision, list[_DecisionEnvelope], list[_DecisionEnvelope]]:
    """Split causal/data-ready decisions without replacing their origin time."""
    ready: list[_DecisionEnvelope] = []
    waiting: list[_DecisionEnvelope] = []
    for envelope in envelopes:
        # A decision fills on the first bar that starts once it was made.
        if envelope.decision_at is not None and ts < envelope.decision_at:
            waiting.append(envelope)
            continue
        executable, data_waiting = partition_pending_decision(
            envelope.decision,
            bars,
            positions,
            primary_symbol=primary_symbol,
        )
        if executable:
            ready.append(replace(envelope, decision=executable))
        if data_waiting:
            waiting.append(replace(envelope, decision=data_waiting))
    return _enveloped_decision(ready), waiting, ready


def _expire_day_intents(
    envelopes: Sequence[_DecisionEnvelope],
    ts: pd.Timestamp,
    priced_symbols: Container[str],
    *,
    primary_symbol: str,
    session_of: Callable[[str, pd.Timestamp], object],
) -> tuple[list[_DecisionEnvelope], list[str]]:
    """Apply ``expire_day_intents`` to each envelope, which rested as one."""
    kept: list[_DecisionEnvelope] = []
    expired: list[str] = []
    for envelope in envelopes:
        if isinstance(envelope.decision, PortfolioWeights):
            kept.append(envelope)
            continue
        live, gone = expire_day_intents(
            envelope.decision,
            ts,
            priced_symbols,
            resting_since=lambda _symbol, since=envelope.resting_since: since,
            primary_symbol=primary_symbol,
            session_of=session_of,
        )
        if not gone:
            kept.append(envelope)
            continue
        expired.extend(gone)
        if live:
            kept.append(replace(envelope, decision=live))
    return kept, expired


def _cancel_decisions_past_session(
    envelopes: Sequence[_DecisionEnvelope], ts: pd.Timestamp
) -> tuple[list[_DecisionEnvelope], list[RuntimeEvent]]:
    """Drop decide_at decisions whose session closed before the bar at ``ts``."""
    kept: list[_DecisionEnvelope] = []
    cancelled: list[RuntimeEvent] = []
    for envelope in envelopes:
        if envelope.cancel_at is None or ts < envelope.cancel_at:
            kept.append(envelope)
            continue
        logger.warning(
            "Decision made for %s cancelled: no tradable bar before its session closed at %s",
            envelope.decision_at,
            envelope.cancel_at,
        )
        cancelled.append(
            RuntimeEvent(
                ts=ts.to_pydatetime(),
                event_type="decision_skipped",
                detail={
                    "reason": "decision_session_closed",
                    "decision_at": envelope.decision_at.isoformat()
                    if envelope.decision_at is not None
                    else None,
                },
            )
        )
    return kept, cancelled


@dataclass(frozen=True, slots=True)
class _StrategyCall:
    """One strategy call of a backtest event and what its decision carries."""

    ts: pd.Timestamp
    bars: dict[str, dict[str, float]]
    # Context.decision_at.
    decision_at: pd.Timestamp | None
    # The envelope's decision_at: the decision fills on the first bar starting then.
    fills_from: pd.Timestamp | None
    # See _DecisionEnvelope.cancel_at; set only for a decide_at time.
    cancel_at: pd.Timestamp | None


@dataclass(frozen=True, slots=True)
class _DecisionTrigger:
    """One decide_at time a backtest fires, with what its decision reads."""

    at: pd.Timestamp
    # Start of the calendar bar the decision reads (decision_bar_start).
    bar_start: pd.Timestamp
    # Close of the time's session; see _DecisionEnvelope.cancel_at.
    session_close: pd.Timestamp


def _refuse_envelope_entries(
    ts: pd.Timestamp,
    envelopes: Sequence[_DecisionEnvelope],
    *,
    primary_symbol: str,
) -> tuple[list[_DecisionEnvelope], list[RuntimeEvent]]:
    """Apply ``refuse_entries_in_margin_call`` to each envelope, keeping its timing."""
    kept: list[_DecisionEnvelope] = []
    refusals: list[RuntimeEvent] = []
    for envelope in envelopes:
        decision, refused = refuse_entries_in_margin_call(
            ts, envelope.decision, primary_symbol=primary_symbol
        )
        refusals.extend(refused)
        if decision:
            kept.append(replace(envelope, decision=decision))
    # Ordered by symbol, as one merged decision's refusals are in simulation.
    return kept, sorted(refusals, key=lambda event: event.symbol or "")


def _replace_resting_intents(
    envelopes: Sequence[_DecisionEnvelope],
    new_decision: StrategyDecision,
    *,
    primary_symbol: str,
) -> tuple[list[_DecisionEnvelope], list[str]]:
    """Apply ``replace_resting_intents`` to each envelope, which rested as one."""
    kept: list[_DecisionEnvelope] = []
    replaced: list[str] = []
    for envelope in envelopes:
        if isinstance(envelope.decision, PortfolioWeights):
            kept.append(envelope)
            continue
        live, gone = replace_resting_intents(
            envelope.decision,
            new_decision,
            resting_since=lambda _symbol, since=envelope.resting_since: since,
            primary_symbol=primary_symbol,
        )
        if not gone:
            kept.append(envelope)
            continue
        replaced.extend(gone)
        if live:
            kept.append(replace(envelope, decision=live))
    return kept, replaced


def _resting_envelopes(
    ready_envelopes: Sequence[_DecisionEnvelope],
    resting_intents: Sequence[OrderIntent],
    ts: pd.Timestamp,
    *,
    primary_symbol: str,
) -> list[_DecisionEnvelope]:
    """Re-queue intents whose lifetime outlived the event that just ran.

    Each one keeps the causal ``decision_at`` that first made it eligible, so
    a resting order never gains a later information frontier than the strategy
    emission that created it, and ``day`` can still tell which session it was
    submitted in.
    """
    if not resting_intents:
        return []
    still_resting = {intent.symbol or primary_symbol: intent for intent in resting_intents}
    envelopes: list[_DecisionEnvelope] = []
    for envelope in ready_envelopes:
        if isinstance(envelope.decision, PortfolioWeights):
            continue
        kept = [
            still_resting[symbol]
            for intent in envelope.decision
            if (symbol := intent.symbol or primary_symbol) in still_resting
        ]
        if kept:
            envelopes.append(
                _DecisionEnvelope(
                    kept,
                    envelope.decision_at,
                    envelope.resting_since if envelope.resting_since is not None else ts,
                )
            )
    return envelopes


@dataclass(frozen=True, slots=True)
class _PrimaryEvent:
    """Primary bars decided together, and the bar starts that fill on them."""

    # ``ts`` of the event's own rows and of its ``Context``.
    key: pd.Timestamp
    # Latest availability among its bars; None for data that declares none.
    available_at: pd.Timestamp | None
    # (bar start, symbols with a bar there), in start order.
    steps: tuple[tuple[pd.Timestamp, tuple[str, ...]], ...]


def _primary_events(
    data: pd.DataFrame,
    symbol_order: Sequence[str],
    *,
    by_availability: bool,
) -> list[_PrimaryEvent]:
    """Group primary bars into the events a run decides, in decision order.

    On one bar grid an event is the bars of one start, keyed by it: starts
    already order the bars by completion. Off it, a bar that starts later can
    complete first, so an event is the bars that become available at one
    instant, keyed by that instant. A bar counts as available no earlier than
    the previous bar of its symbol, so each symbol's bars stay in start order.
    """
    symbols = data.index.get_level_values("symbol").to_numpy()
    starts = pd.DatetimeIndex(data.index.get_level_values("datetime"))
    start_ns = starts.as_unit("ns").asi8
    rank = {symbol: position for position, symbol in enumerate(symbol_order)}
    symbol_rank = np.fromiter((rank[symbol] for symbol in symbols), dtype=np.int64)
    available_ns: np.ndarray | None = None
    if AVAILABLE_AT_COLUMN in data.columns:
        raw = pd.DatetimeIndex(pd.to_datetime(data[AVAILABLE_AT_COLUMN], utc=True))
        raw = raw.as_unit("ns").asi8
        available_ns = (
            pd.Series(raw, index=symbols).groupby(level=0, sort=False).cummax().to_numpy()
        )
        delayed = available_ns > raw
        if by_availability and delayed.any():
            logger.warning(
                "%d primary bar(s) decided after their available_at, by up to %s, "
                "because an earlier bar of the same symbol is available later; "
                "check those symbols for a mis-stamped available_at: %s",
                int(delayed.sum()),
                pd.Timedelta(int((available_ns - raw)[delayed].max()), unit="ns"),
                sorted(set(symbols[delayed].tolist())),
            )
    if by_availability and available_ns is None:
        raise RuntimeError("availability-ordered events require available_at")
    key_ns = available_ns if by_availability and available_ns is not None else start_ns
    order = np.lexsort((symbol_rank, start_ns, key_ns))
    if not len(order):
        return []
    sorted_keys = key_ns[order]
    sorted_starts = start_ns[order]
    new_key = np.diff(sorted_keys) != 0
    event_bounds = np.r_[0, np.flatnonzero(new_key) + 1, len(order)]
    step_bounds = np.r_[0, np.flatnonzero(new_key | (np.diff(sorted_starts) != 0)) + 1, len(order)]
    # NaT is the smallest int64, so it never wins a maximum it is not alone in.
    latest = (
        pd.to_datetime(np.maximum.reduceat(available_ns[order], event_bounds[:-1]), utc=True)
        if available_ns is not None
        else pd.DatetimeIndex([None] * (len(event_bounds) - 1), tz="UTC")
    ).tolist()
    keys = (
        pd.to_datetime(sorted_keys[event_bounds[:-1]], utc=True).tolist()
        if by_availability
        else None
    )
    start_by_ns = {timestamp.value: timestamp for timestamp in starts.unique()}
    step_starts = sorted_starts[step_bounds[:-1]].tolist()
    sorted_symbols = symbols[order].tolist()
    step_bounds_list = step_bounds.tolist()

    events: list[_PrimaryEvent] = []
    step = 0
    for event_index, event_end in enumerate(event_bounds[1:].tolist()):
        steps: list[tuple[pd.Timestamp, tuple[str, ...]]] = []
        while step_bounds_list[step] < event_end:
            steps.append(
                (
                    start_by_ns[step_starts[step]],
                    tuple(sorted_symbols[step_bounds_list[step] : step_bounds_list[step + 1]]),
                )
            )
            step += 1
        available_at = latest[event_index]
        events.append(
            _PrimaryEvent(
                key=keys[event_index] if keys is not None else steps[0][0],
                available_at=None if pd.isna(available_at) else available_at,
                steps=tuple(steps),
            )
        )
    return events


def _first_trading_event(
    events: Sequence[_PrimaryEvent],
    symbols: Sequence[str],
    *,
    start: pd.Timestamp,
    history_periods: int,
) -> int:
    """Position of the first event a run from ``start`` decides on.

    It is the first whose bars all start at or after ``start`` once every
    symbol has ``history_periods`` bars, counting its own: the readiness a
    polling sim waits for. The events before it are warmup.
    """
    counts = dict.fromkeys(symbols, 0)
    for position, event in enumerate(events):
        for _, step_symbols in event.steps:
            for symbol in step_symbols:
                counts[symbol] += 1
        if event.steps[0][0] >= start and min(counts.values()) >= history_periods:
            return position
    raise ValueError(
        f"no bar at or after start {start.isoformat()} has {history_periods} bars of "
        f"warmup history for every symbol (bars per symbol: {counts}); supply at least "
        "execution.history_periods bars before start"
    )


class _MarketDataReplay:
    """Run-local point-in-time visibility state for primary and auxiliary bars."""

    def __init__(
        self,
        primary_data: pd.DataFrame,
        primary_subscriptions: Sequence[MarketDataSubscription],
        auxiliary_data: Mapping[MarketDataSubscription, pd.DataFrame],
    ) -> None:
        frames: dict[MarketDataSubscription, pd.DataFrame] = {}
        for subscription in primary_subscriptions:
            frames[subscription] = primary_data.xs(subscription.symbol, level="symbol").copy(
                deep=True
            )

        auxiliary_observations: list[
            tuple[pd.Timestamp, pd.Timestamp, MarketDataSubscription, int]
        ] = []
        for subscription, frame in auxiliary_data.items():
            # The normalized frame is already in canonical timestamp order;
            # stable availability sorting therefore yields (available_at, ts).
            replay_frame = frame.sort_values(AVAILABLE_AT_COLUMN, kind="stable").copy(deep=True)
            frames[subscription] = replay_frame
            for row_number, (ts, available_at) in enumerate(
                zip(replay_frame.index, replay_frame[AVAILABLE_AT_COLUMN], strict=True)
            ):
                auxiliary_observations.append(
                    (
                        pd.Timestamp(available_at),
                        pd.Timestamp(ts),
                        subscription,
                        row_number,
                    )
                )

        self._source = _MarketDataSource(frames)
        self._visible_counts = [0] * len(self._source.subscriptions)
        self._primary_subscriptions = tuple(primary_subscriptions)
        self._primary_index = {
            subscription.symbol: self._source.index_of(subscription)
            for subscription in self._primary_subscriptions
        }
        self._auxiliary_observations = sorted(auxiliary_observations)
        self._auxiliary_cursor = 0
        self._frontier: pd.Timestamp | None = None

    def advance_frontier(self, available_at: pd.Timestamp) -> pd.Timestamp:
        """Advance the cumulative availability watermark to one event's."""
        self._frontier = (
            available_at if self._frontier is None else max(self._frontier, available_at)
        )
        while self._auxiliary_cursor < len(self._auxiliary_observations):
            observed_at, _, subscription, row_number = self._auxiliary_observations[
                self._auxiliary_cursor
            ]
            if observed_at > self._frontier:
                break
            index = self._source.index_of(subscription)
            if row_number != self._visible_counts[index]:
                raise RuntimeError("auxiliary replay lost stable prefix ordering")
            self._visible_counts[index] += 1
            self._auxiliary_cursor += 1
        return self._frontier

    def commit_primary(self, event: _PrimaryEvent) -> MarketDataView:
        """Commit the event's primary bars, each next in its symbol's start order."""
        if self._frontier is None:
            raise RuntimeError("market-data frontier must advance before primary commit")
        for _, symbols in event.steps:
            for symbol in symbols:
                self._visible_counts[self._primary_index[symbol]] += 1
        return MarketDataView(
            as_of=self._frontier.to_pydatetime(),
            _source=self._source,
            _visible_counts=tuple(self._visible_counts),
        )

    def active_primary_subscriptions(
        self, symbols: Container[str]
    ) -> tuple[MarketDataSubscription, ...]:
        """Return the event's primaries in their declared subscription order."""
        return tuple(
            subscription
            for subscription in self._primary_subscriptions
            if subscription.symbol in symbols
        )


def _rebalance_symbols(state: PortfolioRebalanceState) -> tuple[str, ...]:
    return tuple(
        sorted(
            {order.intent.symbol for order in state.orders}
            | {leg.symbol for leg in state.unresolved_legs}
        )
    )


def _superseded_rebalance_events(
    ts: datetime,
    state: PortfolioRebalanceState,
    *,
    reason: str = "rebalance_superseded",
) -> list[RuntimeEvent]:
    """Build one persistence-safe cancellation event per symbol.

    ``reason`` names what ended the residual; every path that drops one --
    supersession, a protective exit, a halt -- must leave this audit trail so
    the event log never shows a target that simply stops filling.
    """
    orders_by_symbol: dict[str, list[RebalanceOrderState]] = {}
    for order in state.orders:
        orders_by_symbol.setdefault(order.intent.symbol, []).append(order)

    events: list[RuntimeEvent] = []
    for symbol, raw_orders in orders_by_symbol.items():
        orders = list(raw_orders)
        phases = [
            {
                "phase": order.phase,
                "action": order.intent.action,
                "requested_quantity": order.requested_quantity,
                "filled_quantity": order.requested_quantity - order.remaining_quantity,
                "remaining_quantity": order.remaining_quantity,
            }
            for order in orders
        ]
        detail: dict[str, object] = {
            "reason": reason,
            "quantity_scope": "target",
            "requested_quantity": sum(order.requested_quantity for order in orders),
            "filled_quantity": sum(
                order.requested_quantity - order.remaining_quantity for order in orders
            ),
            "remaining_quantity": sum(order.remaining_quantity for order in orders),
        }
        if len(phases) == 1:
            detail.update({"phase": phases[0]["phase"], "action": phases[0]["action"]})
        else:
            detail["phases"] = phases
        events.append(
            RuntimeEvent(
                ts=ts,
                event_type="decision_skipped",
                symbol=symbol,
                detail=detail,
            )
        )

    for leg in state.unresolved_legs:
        target_notional = abs(leg.target_signed_notional)
        events.append(
            RuntimeEvent(
                ts=ts,
                event_type="decision_skipped",
                symbol=leg.symbol,
                detail={
                    "reason": reason,
                    "sizing_state": "superseded_before_quantity_resolution",
                    "notional_scope": "target_allocation",
                    "requested_notional": target_notional,
                    "filled_notional": 0.0,
                    "remaining_notional": target_notional,
                },
            )
        )
    return events


def _taifex_settlement_days(first: date, last: date) -> list[date]:
    """TAIFEX final settlement days from ``first`` through ``last``, inclusive."""
    # A closure can defer settlement past the month end, so the month before
    # ``first`` can still settle inside the range.
    month_index = first.year * 12 + first.month - 2
    days = []
    while month_index <= last.year * 12 + last.month - 1:
        day = taifex_final_settlement_day(f"{month_index // 12}{month_index % 12 + 1:02d}")
        if first <= day <= last:
            days.append(day)
        month_index += 1
    return days


def _bar_contracts(data: pd.DataFrame) -> dict[str, dict[pd.Timestamp, str]]:
    """The contract behind every bar of each symbol whose bars name one."""
    if CONTRACT_COLUMN not in data.columns:
        return {}
    result: dict[str, dict[pd.Timestamp, str]] = {}
    for symbol, symbol_data in data.groupby(level="symbol", sort=False):
        values = symbol_data[CONTRACT_COLUMN]
        if values.isna().all():
            continue
        if not all(isinstance(value, str) and value for value in values):
            # An unnamed bar's contract is unknown, not unchanged.
            raise ValueError(
                f"{symbol!r} names a {CONTRACT_COLUMN!r} on some bars only; name the "
                "contract of every bar of a symbol, as a non-empty string, or of none"
            )
        timestamps = symbol_data.index.get_level_values("datetime")
        result[symbol] = dict(zip(timestamps, values, strict=True))
    return result


def _last_exits_before_roll(contracts: Mapping[pd.Timestamp, str]) -> set[pd.Timestamp]:
    """Bars on which a close still fills on their contract, at the next bar's
    open, while a close decided a bar later would fill on the next contract."""
    stamps = list(contracts)
    return {
        stamps[i]
        for i in range(len(stamps) - 2)
        if contracts[stamps[i]] == contracts[stamps[i + 1]] != contracts[stamps[i + 2]]
    }


def _contract_switches(contracts: Mapping[pd.Timestamp, str]) -> dict[pd.Timestamp, ContractSwitch]:
    """A rolled symbol's switch bars, each the first bar of a contract after another's."""
    stamps = list(contracts)
    return {
        stamps[i]: ContractSwitch(contracts[stamps[i - 1]], contracts[stamps[i]])
        for i in range(1, len(stamps))
        if contracts[stamps[i]] != contracts[stamps[i - 1]]
    }


class _RollGuard:
    """Refuse a continuous-series position held through a contract change.

    Librae has no roll ledger: a position held across a change would book the
    price gap between the two contracts as PnL. Where the bars name their
    contract (``CONTRACT_COLUMN``), a change falls between two bars, so a
    position must be closed by a fill on the old contract's last bar.

    A registered TAIFEX continuous alias read from its registered source,
    whose bars do not name one, falls back to the venue's alias rule: it moves to the next contract partway through the
    final settlement session, at a time that bars do not reveal. Only the
    session's first open is still certain to be the old contract's, so a
    position must be closed by then and no fill may be priced anywhere else in
    that session.
    """

    def __init__(
        self,
        contracts: Mapping[str, Mapping[pd.Timestamp, str]],
        alias_labels: Mapping[str, Mapping[pd.Timestamp, date]],
    ) -> None:
        self._contracts = contracts
        self._labels = alias_labels
        self._exits = {
            symbol: _last_exits_before_roll(by_bar) for symbol, by_bar in contracts.items()
        }
        self._last_contract: dict[str, str] = {}
        self._last_session: dict[str, date] = {}

    def exit_before_roll(self, bar_ts_by_symbol: Mapping[str, pd.Timestamp]) -> frozenset[str]:
        """Symbols whose bar in this event is the last to close on its contract."""
        flagged = {
            symbol for symbol, exits in self._exits.items() if bar_ts_by_symbol.get(symbol) in exits
        }
        flagged.update(
            symbol
            for symbol, labels in self._labels.items()
            if (bar_ts := bar_ts_by_symbol.get(symbol)) in labels
            and final_settlement_follows(labels[bar_ts])
        )
        return frozenset(flagged)

    def before_fills(
        self,
        ts: pd.Timestamp,
        bars: Mapping[str, object],
        positions: Mapping[str, PositionState],
    ) -> None:
        """Refuse a position carried into another contract's bar, or over a
        settlement session that had no bar."""
        for symbol in bars:
            contract = self._contracts.get(symbol, {}).get(ts)
            if contract is not None:
                previous_contract = self._last_contract.get(symbol)
                self._last_contract[symbol] = contract
                if symbol in positions and previous_contract not in (None, contract):
                    raise ValueError(
                        f"{symbol!r} holds a position on contract {previous_contract!r} into "
                        f"the {ts.isoformat()} bar, which is priced on {contract!r}, and "
                        "backtests do not roll positions. Exit so the order fills no later "
                        f"than {previous_contract!r}'s last bar."
                    )
                continue
            session = self._labels.get(symbol, {}).get(ts)
            if session is None:
                continue
            previous = self._last_session.get(symbol)
            self._last_session[symbol] = session
            if symbol not in positions or previous is None or session <= previous:
                continue
            skipped = _taifex_settlement_days(
                previous + timedelta(days=1), session - timedelta(days=1)
            )
            if skipped:
                raise ValueError(
                    f"{symbol!r} holds a position through the {skipped[0].isoformat()} "
                    "TAIFEX final settlement session, which has no bar, into the "
                    f"{ts.isoformat()} bar; a continuous alias switches contracts in that "
                    "session and backtests do not roll positions"
                )

    def after_fills(
        self,
        ts: pd.Timestamp,
        bars: Mapping[str, Mapping[str, object]],
        positions: Mapping[str, PositionState],
        events: Sequence[PositionEvent],
    ) -> None:
        """Refuse a settlement-session bar's fill away from its open, or a held position."""
        for event in events:
            session = self._labels.get(event.symbol, {}).get(ts)
            if session is None or not _taifex_settlement_days(session, session):
                continue
            open_price = float(bars[event.symbol]["open"])  # type: ignore[arg-type]
            if not math.isclose(event.price, open_price, rel_tol=1e-12):
                raise ValueError(
                    f"{event.symbol!r} fills a {event.event_type} at {event.price} inside the "
                    f"{ts.isoformat()} bar, in the {session.isoformat()} TAIFEX final "
                    "settlement session; the bar's range may already be the next "
                    "contract's, and backtests do not roll positions. Only a fill at the "
                    "session's first open is allowed."
                )
        for symbol in bars:
            session = self._labels.get(symbol, {}).get(ts)
            if session is None or symbol not in positions:
                continue
            if _taifex_settlement_days(session, session):
                raise ValueError(
                    f"{symbol!r} holds a position at the close of the {ts.isoformat()} bar, "
                    f"in the {session.isoformat()} TAIFEX final settlement session; a "
                    "continuous alias switches contracts during that session and backtests "
                    "do not roll positions. Exit so the order fills no later than that "
                    "session's first open."
                )


def _contract_ends(
    data: pd.DataFrame,
    instruments: Mapping[str, SymbolInfo],
    calendar_ids: Mapping[str, str | None],
    timeframes: Mapping[str, str],
) -> dict[str, tuple[pd.Timestamp, str, str]]:
    """When each dated contract has surely stopped trading, how that is known, and its month.

    Its listed last trading day where the instrument knows one
    (``SymbolInfo.last_trading_close``); otherwise the close of the period,
    by its calendar, after its last bar's (``close_of_next_period``): the next
    session, or for a bar of several sessions the next such period, went by
    without a bar. A contract with neither, or one its calendar cannot place,
    gets no entry: nothing is assumed about when it ends.
    """
    ends: dict[str, tuple[pd.Timestamp, str, str]] = {}
    last_bars = data.index.to_frame(index=False).groupby("symbol", sort=False)["datetime"].max()
    for symbol, last in last_bars.items():
        info = instruments[str(symbol)]
        if info.contract_month is None:
            continue
        try:
            listed = info.last_trading_close()
        except ValueError as exc:  # a month past the calendar's range
            logger.warning(
                "%s: its last trading day is unknown (%s); judged by its bars instead", symbol, exc
            )
            listed = None
        if listed is not None:
            ends[str(symbol)] = (
                listed,
                f"its last trade was at {listed.isoformat()}",
                info.contract_month,
            )
            continue
        calendar_id = calendar_ids.get(str(symbol))
        if calendar_id is None:
            continue
        try:
            end = close_of_next_period(last, calendar_id, timeframes[str(symbol)])
        except ValueError:  # outside the calendar: nothing to judge by
            continue
        ends[str(symbol)] = (
            end,
            f"it has had no bar for a whole period after its last, {last.isoformat()}",
            info.contract_month,
        )
    return ends


def _refuse_rolled_positions_past_contract_end(
    ts: pd.Timestamp,
    positions: Mapping[str, PositionState],
    held_contract_end: Callable[[str, PositionState], tuple[str, pd.Timestamp] | None],
) -> None:
    """Refuse a rolled position whose contract stopped trading before it rolled.

    It rolls only on its switch bar, a session before the contract's last
    trade, so the bars stopped or the account halted before then.
    """
    for symbol, position in positions.items():
        end = held_contract_end(symbol, position)
        if end is None or ts < end[1]:
            continue
        contract, last_trade = end
        raise ValueError(
            f"{symbol!r} still holds {contract}, a {position.quantity:g} {position.side} "
            f"position, at {ts.isoformat()}, but its last trade was at "
            f"{last_trade.isoformat()}: it did not roll on its series' switch bar, and "
            "backtests do not settle an expired contract"
        )


def _refuse_positions_past_contract_end(
    ts: pd.Timestamp,
    positions: Mapping[str, PositionState],
    contract_ends: Mapping[str, tuple[pd.Timestamp, str, str]],
) -> None:
    """Refuse a dated contract still held once it has surely stopped trading.

    Backtests neither settle nor roll a position, so one still open then has
    no bar to close on, and an exit queued on it never fills: a margin call's
    would refuse every entry for the rest of the run, and the end-of-run close
    cannot take it. Any other symbol's bars may stop short of the run's end,
    and the end-of-run close reports what it cannot take.
    """
    for symbol, position in positions.items():
        end = contract_ends.get(symbol)
        if end is None or ts < end[0]:
            continue
        raise ValueError(
            f"{symbol!r} (contract month {end[2]}) is still held, a "
            f"{position.quantity:g} {position.side} position, at {ts.isoformat()}, but "
            f"{end[1]}: backtests neither settle nor roll an expired contract. Exit so the "
            "order fills no later than its last bar."
        )


_INDEX_NAMES = ["symbol", "datetime"]
_MIN_SESSION_CADENCE_SAMPLES = 5


def _validate_backtest_data(
    data: pd.DataFrame,
    configured_symbols: Sequence[str] | None,
) -> None:
    """Validate the point-in-time OHLCV contract at the engine boundary."""
    if not isinstance(data.index, pd.MultiIndex):
        raise ValueError(
            "data must have MultiIndex (symbol, datetime). "
            "For single-asset: df.index = "
            "pd.MultiIndex.from_arrays([['SYM']*len(df), df.index])"
        )
    if data.index.nlevels != 2 or list(data.index.names) != _INDEX_NAMES:
        raise ValueError("data index levels must be exactly ('symbol', 'datetime')")

    if not data.index.is_unique:
        raise ValueError("data index must contain unique (symbol, datetime) pairs")

    symbols = data.index.get_level_values("symbol").unique().tolist()
    if any(not isinstance(symbol, str) or not symbol for symbol in symbols):
        raise ValueError("data symbols must be non-empty strings")
    if configured_symbols is not None:
        if len(configured_symbols) != len(set(configured_symbols)):
            raise ValueError("config.symbols must not contain duplicates")
        actual = set(symbols)
        expected = set(configured_symbols)
        if actual != expected:
            raise ValueError(
                "config.symbols must exactly match data symbols; "
                f"configured={sorted(expected)}, data={sorted(actual)}"
            )

    timestamps = data.index.get_level_values("datetime")
    if not isinstance(timestamps, pd.DatetimeIndex):
        raise ValueError("data datetime index level must contain pandas timestamps")
    if timestamps.tz is None:
        raise ValueError("data datetime index level must be timezone-aware")
    for symbol, symbol_data in data.groupby(level="symbol", sort=False):
        symbol_timestamps = symbol_data.index.get_level_values("datetime")
        if not symbol_timestamps.is_monotonic_increasing:
            raise ValueError(f"data timestamps must be increasing within symbol {symbol!r}")

    validate_ohlcv_values(data)


def _as_utc_timestamp(value: str) -> pd.Timestamp:
    """``config.start`` as a UTC instant; a value without an offset is UTC, as the CLI reads it."""
    try:
        parsed = pd.Timestamp(value)
    except ValueError as exc:
        raise ValueError(f"config.start must be an ISO 8601 time, got {value!r}") from exc
    return parsed.tz_localize("UTC") if parsed.tzinfo is None else parsed.tz_convert("UTC")


def _evaluate_symbol_features(
    feature_fn: Callable[[pd.DataFrame], pd.DataFrame],
    batch: FeatureBatch,
) -> dict[MarketDataSubscription, pd.DataFrame]:
    """Each active primary's ``feature_fn`` output on its bounded history.

    The history is the frame sim/live hands ``feature_fn``: the subscription's
    last ``warmup_periods`` bars indexed by ``ts``, without ``available_at``,
    and the output is checked as sim/live checks it.
    """
    featured: dict[MarketDataSubscription, pd.DataFrame] = {}
    for subscription in batch.active_primary_subscriptions:
        history = (
            batch.market_data.history(subscription)
            .drop(columns=[AVAILABLE_AT_COLUMN], errors="ignore")
            .rename_axis("ts")
        )
        featured[subscription] = validate_feature_frame(
            feature_fn(history),
            label=subscription.symbol,
            event_ts=history.index[-1].to_pydatetime(),
        )
    return featured


def _signal_row(bar: Mapping[str, object]) -> dict[str, object] | None:
    """The columns signal storage reads from a featured bar, when it carries a
    non-zero entry or exit signal: the bars sim records a signal for."""

    def fires(column: str) -> bool:
        value = bar.get(column)
        return value is not None and not pd.isna(value) and float(value) != 0

    if not (fires("entry_signal") or fires("exit_signal")):
        return None
    return {
        column: bar[column]
        for column in ("entry_signal", "exit_signal", SIGNAL_INPUTS_COLUMN)
        if column in bar
    }


def _canonicalize_backtest_timestamps(data: pd.DataFrame) -> pd.DataFrame:
    """Return canonical-index data without changing the caller-owned frame."""
    if not isinstance(data.index, pd.MultiIndex) or data.index.nlevels != 2:
        return data
    timestamps = data.index.get_level_values(-1)
    if not isinstance(timestamps, pd.DatetimeIndex) or timestamps.tz is None:
        return data
    utc_timestamps = timestamps.tz_convert("UTC")
    if str(timestamps.tz) == "UTC":
        return data
    normalized = data.copy()
    normalized.index = pd.MultiIndex.from_arrays(
        [data.index.get_level_values(0), utc_timestamps],
        names=data.index.names,
    )
    return normalized


def _index_primary_subscriptions(
    data: pd.DataFrame,
    subscriptions: Sequence[MarketDataSubscription],
) -> dict[str, MarketDataSubscription]:
    """Type-check and index one exact subscription per data symbol."""
    if any(not isinstance(item, MarketDataSubscription) for item in subscriptions):
        raise TypeError("primary_subscriptions must contain MarketDataSubscription values")
    subscription_by_symbol = {item.symbol: item for item in subscriptions}
    if len(subscription_by_symbol) != len(subscriptions):
        raise ValueError("primary_subscriptions must contain one identity per symbol")
    data_symbols = tuple(data.index.get_level_values("symbol").unique())
    if set(subscription_by_symbol) != set(data_symbols):
        raise ValueError(
            "primary_subscriptions must exactly cover data symbols; "
            f"subscriptions={sorted(subscription_by_symbol)}, data={sorted(data_symbols)}"
        )
    timeframes = {item.timeframe for item in subscriptions}
    if len(timeframes) != 1:
        raise ValueError(
            f"the current Backtest primary frame requires one timeframe; got {sorted(timeframes)}"
        )
    return subscription_by_symbol


def _validate_primary_subscriptions(
    data: pd.DataFrame,
    subscriptions: Sequence[MarketDataSubscription],
) -> pd.DataFrame:
    """Validate one primary subscription per symbol and normalize availability."""
    subscription_by_symbol = _index_primary_subscriptions(data, subscriptions)

    normalized = data.copy()
    normalized_available = pd.Series(
        pd.NaT,
        index=normalized.index,
        dtype="datetime64[ns, UTC]",
    )
    raw_available = normalized.get(AVAILABLE_AT_COLUMN, None)
    for symbol, subscription in subscription_by_symbol.items():
        symbol_mask = normalized.index.get_level_values("symbol") == symbol
        symbol_rows = normalized.loc[symbol_mask]
        symbol_available = raw_available.loc[symbol_mask] if raw_available is not None else None
        _, available_at = normalize_bar_times(
            symbol_rows.index.get_level_values("datetime"),
            (
                symbol_available
                if symbol_available is not None and symbol_available.notna().any()
                else None
            ),
            subscription,
        )
        normalized_available.loc[symbol_mask] = pd.Series(
            available_at,
            index=symbol_rows.index,
        )
    normalized[AVAILABLE_AT_COLUMN] = normalized_available
    return normalized


def _sort_mixed_primary_data(
    data: pd.DataFrame,
    symbol_order: Sequence[str],
) -> pd.DataFrame:
    """Stably sort primary rows using the declared universe order when valid."""
    if not isinstance(data.index, pd.MultiIndex) or data.index.nlevels != 2:
        return data
    observed_symbols = tuple(data.index.get_level_values(0).unique())
    declared_symbols = tuple(symbol_order)
    symbols = (
        declared_symbols
        if len(declared_symbols) == len(set(declared_symbols))
        and set(declared_symbols) == set(observed_symbols)
        else observed_symbols
    )
    return pd.concat(
        [
            data.xs(symbol, level=0, drop_level=False).sort_index(
                level="datetime",
                kind="stable",
            )
            for symbol in symbols
        ]
    )


def _normalize_auxiliary_frame(
    subscription: MarketDataSubscription,
    data: pd.DataFrame,
) -> pd.DataFrame:
    """Normalize one identity-keyed, observation-only auxiliary frame."""
    if not isinstance(data, pd.DataFrame):
        raise TypeError("auxiliary_data values must be pandas DataFrames")

    if isinstance(data.index, pd.MultiIndex):
        if data.index.nlevels != 2 or list(data.index.names) != _INDEX_NAMES:
            raise ValueError(
                "auxiliary data MultiIndex levels must be exactly ('symbol', 'datetime')"
            )
        symbols = set(data.index.get_level_values("symbol"))
        if symbols != {subscription.symbol}:
            raise ValueError(
                "auxiliary frame symbol must match its subscription; "
                f"expected={subscription.symbol!r}, observed={sorted(symbols)!r}"
            )
        normalized = data.xs(subscription.symbol, level="symbol").copy(deep=True)
    elif isinstance(data.index, pd.DatetimeIndex):
        normalized = data.copy(deep=True)
    else:
        raise ValueError("auxiliary data requires a DatetimeIndex or MultiIndex (symbol, datetime)")

    if not isinstance(normalized.index, pd.DatetimeIndex) or normalized.index.tz is None:
        raise ValueError("auxiliary data timestamps must be timezone-aware")
    normalized.index = normalized.index.tz_convert("UTC")
    normalized.index.name = "datetime"
    normalized = normalized.sort_index(kind="stable")
    if not normalized.index.is_unique:
        raise ValueError("auxiliary data must contain unique timestamps per subscription")
    validate_ohlcv_values(normalized, context=f"auxiliary data for {subscription!r}")

    raw_available = normalized.get(AVAILABLE_AT_COLUMN)
    _, available_at = normalize_bar_times(
        normalized.index,
        raw_available if raw_available is not None and raw_available.notna().any() else None,
        subscription,
    )
    normalized[AVAILABLE_AT_COLUMN] = available_at
    return _detach_object_features(normalized)


def _normalize_auxiliary_data(
    data: Mapping[MarketDataSubscription, pd.DataFrame] | None,
) -> dict[MarketDataSubscription, pd.DataFrame]:
    if data is None:
        return {}
    if not isinstance(data, Mapping):
        raise TypeError("auxiliary_data must be a mapping or None")
    if any(not isinstance(subscription, MarketDataSubscription) for subscription in data):
        raise TypeError("auxiliary_data keys must be MarketDataSubscription values")
    normalized: dict[MarketDataSubscription, pd.DataFrame] = {}
    for subscription in sorted(data):
        normalized[subscription] = _normalize_auxiliary_frame(subscription, data[subscription])
    return normalized


def _terminal_canonical_cadence_start(
    period_ordinals: np.ndarray,
    canonical_starts: np.ndarray,
) -> int | None:
    """Return the start of a terminal run of consecutive canonical periods."""
    minimum = _MIN_SESSION_CADENCE_SAMPLES
    if len(period_ordinals) < minimum * 2 or not canonical_starts[-1]:
        return None

    start = len(period_ordinals) - 1
    while (
        start > 0
        and canonical_starts[start - 1]
        and period_ordinals[start] - period_ordinals[start - 1] == 1
    ):
        start -= 1
    return start if len(period_ordinals) - start >= minimum else None


def _canonical_period_start_flags(
    index: pd.DatetimeIndex,
    period_ordinals: np.ndarray,
    timeframe: str,
    calendar_id: str,
    session_mode: str,
) -> np.ndarray:
    """Map one calendar-owned period start back to every observation."""
    _, first_positions, inverse = np.unique(
        period_ordinals,
        return_index=True,
        return_inverse=True,
    )
    canonical_by_period = pd.DatetimeIndex(
        [
            period_start(index[position], timeframe, calendar_id, session_mode=session_mode)
            for position in first_positions
        ]
    )
    return np.asarray(index == canonical_by_period.take(inverse), dtype=np.bool_)


def _is_exact_daily_prefix(session_ordinal_values: np.ndarray, end: int) -> bool:
    """Return whether the prefix proves one observation per trading session."""
    return end >= _MIN_SESSION_CADENCE_SAMPLES and np.all(
        np.diff(session_ordinal_values[:end]) == 1
    )


def _is_exact_weekly_prefix(
    week_ordinals: np.ndarray,
    week_start_flags: np.ndarray,
    end: int,
) -> bool:
    """Return whether the prefix proves canonical consecutive weekly bars."""
    return (
        end >= _MIN_SESSION_CADENCE_SAMPLES
        and np.all(week_start_flags[:end])
        and np.all(np.diff(week_ordinals[:end]) == 1)
    )


def _infer_symbol_timeframe(
    index: pd.DatetimeIndex, calendar_id: str | None, session_mode: str
) -> str:
    """Infer cadence from the complete per-symbol index."""
    if len(index) < _MIN_SESSION_CADENCE_SAMPLES:
        return infer_timeframe(index)
    if calendar_id is None:
        return infer_timeframe(index)

    try:
        ordinals = np.asarray(session_ordinals(index, calendar_id), dtype=np.int64)
        labels = session_labels(index, calendar_id)
    except ValueError:
        return infer_timeframe(index)
    if len(set(ordinals)) != len(ordinals):
        return infer_timeframe(index)

    month_ordinals = pd.PeriodIndex(pd.to_datetime(labels), freq="M").asi8
    month_diffs = np.diff(month_ordinals)
    month_start_flags = _canonical_period_start_flags(
        index,
        month_ordinals,
        "MN1",
        calendar_id,
        session_mode,
    )
    week_ordinals = pd.PeriodIndex(pd.to_datetime(labels), freq="W-SUN").asi8
    week_start_flags = _canonical_period_start_flags(
        index,
        week_ordinals,
        "W1",
        calendar_id,
        session_mode,
    )

    month_transition_start = _terminal_canonical_cadence_start(
        month_ordinals,
        month_start_flags,
    )
    # Timestamp-only input proves a unit change only when both sides have an
    # exact cadence. Missing observations and non-canonical coarse labels need
    # authoritative subscription metadata rather than another heuristic.
    if month_transition_start is not None and (
        _is_exact_daily_prefix(ordinals, month_transition_start)
        or _is_exact_weekly_prefix(
            week_ordinals,
            week_start_flags,
            month_transition_start,
        )
    ):
        raise ValueError("session cadence changes to MN after earlier denser observations")
    if np.all(month_start_flags) and np.all(month_diffs > 0):
        return f"MN{int(np.gcd.reduce(month_diffs))}"

    week_diffs = np.diff(week_ordinals)
    week_transition_start = _terminal_canonical_cadence_start(
        week_ordinals,
        week_start_flags,
    )
    if week_transition_start is not None and _is_exact_daily_prefix(
        ordinals,
        week_transition_start,
    ):
        raise ValueError("session cadence changes to W after earlier denser observations")
    if np.all(week_start_flags) and np.all(week_diffs > 0):
        return f"W{int(np.gcd.reduce(week_diffs))}"

    session_diffs = np.diff(ordinals)
    return f"D{int(np.gcd.reduce(session_diffs))}"


def _session_timeframe_unit(timeframe: str) -> str | None:
    """Return the calendar cadence unit, keeping day, week, and month distinct."""
    if timeframe.startswith("MN"):
        return "MN"
    if timeframe.startswith(("D", "W")):
        return timeframe[0]
    return None


def _intra_segment_timeframe(
    index: pd.DatetimeIndex,
    timeframe: str,
    calendar_id: str,
    session_mode: str,
) -> str | None:
    """Cadence read from gaps between bars that share a segment.

    Session buckets are truncated at each segment close, so a gap that crosses
    one says nothing about bar size — a venue with 2.5h segments reads back as
    M210 at any declared size. Gaps inside a segment are clean. ``None`` when
    no adjacent pair shares a segment, which leaves nothing to infer from.
    """
    closes = segment_closes(index, timeframe, calendar_id, session_mode=session_mode).asi8
    shared = (closes[1:] == closes[:-1]) & (closes[1:] != pd.NaT.value)
    if not shared.any():
        return None
    gaps = np.diff(index.tz_convert("UTC").as_unit("ns").asi8)[shared]
    modal = int(pd.Series(gaps).mode().iloc[0])
    return timeframe_for_interval(pd.Timedelta(modal, unit="ns"))


def _resolve_data_timeframe(
    data: pd.DataFrame,
    configured_timeframe: str | None,
    calendar_ids: dict[str, str | None],
    *,
    session_mode: MarketDataSessionMode,
    authoritative_timeframe: bool = False,
) -> str:
    """Validate one coherent bar interval, preferring declared exact identity."""
    indexes_by_symbol = {
        str(symbol): pd.DatetimeIndex(symbol_data.index.get_level_values("datetime"))
        for symbol, symbol_data in data.groupby(level="symbol", sort=False)
    }
    short_session_samples: dict[str, int] = {}
    for symbol, index in indexes_by_symbol.items():
        calendar_id = calendar_ids.get(symbol)
        if len(index) >= _MIN_SESSION_CADENCE_SAMPLES or calendar_id is None:
            continue
        try:
            ordinals = session_ordinals(index, calendar_id)
        except ValueError:
            continue
        if len(set(ordinals)) == len(ordinals):
            short_session_samples[symbol] = len(index)
    if short_session_samples and not authoritative_timeframe:
        raise ValueError(
            "cannot validate session cadence: at least five session bars are required "
            f"per symbol; got {short_session_samples}"
        )

    inferred_by_symbol: dict[str, str] = {}
    for symbol, index in indexes_by_symbol.items():
        if len(index) < _MIN_SESSION_CADENCE_SAMPLES:
            continue
        try:
            inferred_by_symbol[symbol] = _infer_symbol_timeframe(
                index,
                calendar_ids.get(symbol),
                session_mode,
            )
        except ValueError as exc:
            raise ValueError(f"data symbol {symbol!r} {exc}") from exc
    if configured_timeframe is not None:
        expected = to_canonical(configured_timeframe)
        expected_session_unit = _session_timeframe_unit(expected)
        mismatches: dict[str, str] = {}
        for symbol, timeframe in inferred_by_symbol.items():
            if timeframe == expected or authoritative_timeframe:
                continue
            calendar_id = calendar_ids.get(symbol)
            if calendar_id is None or _session_timeframe_unit(timeframe) != expected_session_unit:
                mismatches[symbol] = timeframe
                continue
            if expected_session_unit is not None:
                continue
            if not bucket_geometry_is_known(calendar_id=calendar_id, session_mode=session_mode):
                mismatches[symbol] = timeframe
                continue
            observed = _intra_segment_timeframe(
                indexes_by_symbol[symbol],
                expected,
                calendar_id,
                session_mode,
            )
            if observed is not None and observed != expected:
                mismatches[symbol] = observed
        if mismatches:
            raise ValueError(
                f"config.timeframe={expected} does not match per-symbol data "
                f"timeframes={mismatches}"
            )
        data_timeframe = expected
    else:
        if not inferred_by_symbol:
            raise ValueError(
                "cannot infer a data timeframe: at least one symbol requires five bars"
            )
        inferred = set(inferred_by_symbol.values())
        if len(inferred) != 1:
            raise ValueError(f"data symbols have inconsistent timeframes: {inferred_by_symbol}")
        data_timeframe = next(iter(inferred))

    if _session_timeframe_unit(data_timeframe) is not None and not authoritative_timeframe:
        short_session_samples = {
            symbol: len(index)
            for symbol, index in indexes_by_symbol.items()
            if len(index) < _MIN_SESSION_CADENCE_SAMPLES
        }
        if short_session_samples:
            raise ValueError(
                "cannot validate session cadence: at least five session bars are required "
                f"per symbol; got {short_session_samples}"
            )

    if data_timeframe.startswith(("D", "W", "MN")):
        calendar_validated: set[str] = set()
        for symbol, index in indexes_by_symbol.items():
            calendar_id = calendar_ids.get(symbol)
            if data_timeframe.startswith("MN") and calendar_id is None:
                calendar_id = ALWAYS_OPEN_CALENDAR
            if calendar_id is None:
                continue
            validate_bar_cadence(
                index,
                data_timeframe,
                calendar_id,
                session_mode=session_mode,
                context=f"data symbol {symbol!r}",
            )
            calendar_validated.add(symbol)
    else:
        calendar_validated = set()

    base_interval = interval_to_timedelta(data_timeframe)
    for symbol, index in indexes_by_symbol.items():
        if len(index) < 2 or symbol in calendar_validated:
            continue
        calendar_id = calendar_ids.get(symbol)
        if calendar_id is not None:
            validate_bar_cadence(
                index,
                data_timeframe,
                calendar_id,
                session_mode=session_mode,
                context=f"data symbol {symbol!r}",
            )
            continue
        # Without a calendar there is no bucket geometry to align to, so the
        # nominal grid is all that is left: whole multiples of the interval.
        diffs = pd.Series(index).diff().dropna()
        if any(diff < base_interval or diff % base_interval != pd.Timedelta(0) for diff in diffs):
            raise ValueError(
                f"data symbol {symbol!r} timestamps are not aligned to timeframe={data_timeframe}"
            )
    return data_timeframe


def _validate_funding(
    data: pd.DataFrame,
    instrument_types: Mapping[str, str | None],
    timeframe: str,
) -> None:
    """Refuse funding that would be charged on the wrong bars or instruments.

    Every bar carrying a ``funding_rate`` is charged, so the frame alone
    decides what a perpetual pays: a forward-filled rate charges every bar,
    and a rate on a non-perpetual charges a position that pays no funding.
    """
    has_rates = FUNDING_RATE_FIELD in data.columns
    period = interval_to_timedelta(timeframe)
    for symbol, instrument_type in instrument_types.items():
        if has_rates:
            rows = data.xs(symbol, level="symbol")
            charged = rows[rows[FUNDING_RATE_FIELD].notna()]
        else:
            charged = data.iloc[:0]
        is_perpetual = instrument_type == "contract_perpetual"
        if charged.empty:
            if is_perpetual:
                raise ValueError(
                    f"{symbol!r} is a perpetual with no funding_rate observations; attach "
                    "its settlements with attach_funding_rate. To run it without funding "
                    "cost, attach settlements whose funding_rate is 0"
                )
            continue
        if not is_perpetual:
            raise ValueError(
                f"{symbol!r} carries funding_rate but its instrument_type is "
                f"{instrument_type!r}; only a contract_perpetual pays funding"
            )
        if FUNDING_SETTLED_AT_FIELD not in charged.columns:
            raise ValueError(
                f"{symbol!r} funding_rate has no {FUNDING_SETTLED_AT_FIELD}; build the "
                "columns with attach_funding_rate"
            )
        settled_at = pd.to_datetime(charged[FUNDING_SETTLED_AT_FIELD], utc=True).to_numpy()
        starts = pd.DatetimeIndex(rows.index)
        # A settlement belongs to the bar containing it, or to the bar after a
        # gap: after the previous bar's end and before its own bar's end.
        previous_end = (
            pd.Series(starts + period, index=starts)
            .shift(1)
            .fillna(pd.Series(starts, index=starts))
        )
        charged_starts = pd.DatetimeIndex(charged.index)
        if (
            pd.isna(settled_at).any()
            or len(set(settled_at)) != len(settled_at)
            or bool((settled_at >= (charged_starts + period).to_numpy()).any())
            or bool((settled_at < previous_end.loc[charged_starts].to_numpy()).any())
        ):
            raise ValueError(
                f"{symbol!r} funding settlements must each sit on the bar they are paid "
                "in; a forward-filled, rounded or as-of-joined rate puts one on the wrong "
                "bar or on many. Build the columns with attach_funding_rate"
            )


# ---------------------------------------------------------------------------
# Backtest class
# ---------------------------------------------------------------------------


class Backtest:
    """Bar-by-bar backtest engine.

    Two supported construction styles:
      - Direct args (initial_balance/data_source below): a
        standalone single-run constructor, no RunConfig needed — the
        standard choice for tests, notebooks, and simple scripts.
      - config=RunConfig: derives cost model/initial_balance/data_source
        from config and additionally resolves a per-symbol CostModel for every
        symbol in a multi-asset run — required when running through the
        CLI/DB pipeline (librae/orchestration/cli.py), which builds a RunConfig.
    Both are first-class; neither is deprecated.

    Args:
        data: MultiIndex DataFrame (symbol, datetime) with OHLCV + features.
              For single-asset, wrap with: pd.MultiIndex.from_arrays([["SYM"]*len(df), df.index])
        strategy: Strategy subclass.
        config: RunConfig — see "config=RunConfig" above. With
              ``config.start``, the bars before it are warmup: history only,
              never decided, filled or valued on. Trading starts on the
              first bar at or after it once every symbol has
              ``execution.history_periods`` bars, as a sim waits for.
        initial_balance: Starting cash — direct-args style.
        strategy_name: Override strategy name (default: from config or snake_case of class name).
        cost_model: CostModel directly (for tests or custom cost models).
        data_source: Data source identifier — direct-args style.
        instrument_overrides: Per-symbol instrument declarations for direct
            construction, keyed like ``RunConfig.instrument_overrides``. Every
            symbol must be registered or declared here. With ``config``,
            ``config.instrument_overrides`` is the only source.
        session_mode: Market-data session identity for direct-args data. With
            ``config``, ``config.session_mode`` is the only source.
        primary_subscriptions: Optional exact primary identities. In direct
            construction their order is the authoritative universe order; with
            ``config`` they must match ``config.symbols`` and resolved routes.
        auxiliary_data: Optional observation-only frames keyed by their exact
            market-data subscription. Auxiliary bars advance by ``available_at``
            but never create execution/equity events.
        feature_fn: Optional per-symbol callback, the one sim/live calls:
            at each event it gets each active symbol's last
            ``warmup_periods`` bars and returns them with feature columns,
            whose last row is the strategy's bar. ``data`` then holds raw
            bars. Needs ``config`` or ``primary_subscriptions``.
        batch_feature_fn: Optional explicit cross-asset callback evaluated
            once for each committed primary cohort on the same window. With
            neither callback, ``data`` already carries the features.
        record_position_snapshots: Record per-symbol end-of-event positions,
            realized weights, and target-versus-achieved allocations. Off by
            default to avoid O(events × configured symbols) memory growth.
        execution: Fill-price and volume assumptions for direct
            construction. With ``config``, ``config.execution`` is the only source.
        risk: Portfolio risk limits for direct construction. With ``config``,
            ``config.risk`` is the only source.
    """

    def __init__(
        self,
        data: pd.DataFrame,
        strategy: Strategy,
        config: RunConfig | None = None,
        initial_balance: float = 100_000.0,
        *,
        account_id: str = "default",
        currency: str = "USD",
        strategy_name: str | None = None,
        cost_model: CostModel | None = None,
        data_source: str = "",
        instrument_overrides: Mapping[str, Mapping[str, object]] | None = None,
        session_mode: MarketDataSessionMode | None = None,
        primary_subscriptions: Sequence[MarketDataSubscription] | None = None,
        auxiliary_data: Mapping[MarketDataSubscription, pd.DataFrame] | None = None,
        feature_fn: Callable[[pd.DataFrame], pd.DataFrame] | None = None,
        batch_feature_fn: BatchFeatureFn | None = None,
        record_position_snapshots: bool = False,
        execution: ExecutionPolicy | None = None,
        risk: RiskPolicy | None = None,
    ) -> None:
        if feature_fn is not None and not callable(feature_fn):
            raise TypeError("feature_fn must be callable or None")
        if batch_feature_fn is not None and not callable(batch_feature_fn):
            raise TypeError("batch_feature_fn must be callable or None")
        if feature_fn is not None and batch_feature_fn is not None:
            raise ValueError("pass at most one of feature_fn and batch_feature_fn")
        feature_callback = "feature_fn" if feature_fn is not None else "batch_feature_fn"
        computes_features = feature_fn is not None or batch_feature_fn is not None
        data = _canonicalize_backtest_timestamps(data)
        normalized_auxiliary_data = _normalize_auxiliary_data(auxiliary_data)
        if config is not None:
            # Backtest is handed its auxiliary frames; live fetches them. A
            # RunConfig must therefore declare exactly the frames it is given,
            # or the same config silently yields a different ctx.market_data
            # per mode.
            declared = {
                (auxiliary.symbol, auxiliary.timeframe)
                for auxiliary in config.auxiliary_subscriptions
            }
            supplied = {
                (subscription.symbol, subscription.timeframe)
                for subscription in normalized_auxiliary_data
            }
            if declared != supplied:
                raise ValueError(
                    "auxiliary_data must supply exactly the identities in "
                    f"config.auxiliary_subscriptions; declared={sorted(declared)}, "
                    f"supplied={sorted(supplied)}"
                )
        try:
            supplied_subscriptions = (
                () if primary_subscriptions is None else tuple(primary_subscriptions)
            )
        except TypeError as exc:
            raise TypeError(
                "primary_subscriptions must be a sequence of MarketDataSubscription values"
            ) from exc
        if computes_features and config is None and not supplied_subscriptions:
            raise ValueError(
                f"direct Backtest {feature_callback} requires primary_subscriptions "
                "covering every primary symbol"
            )
        if normalized_auxiliary_data or computes_features:
            if supplied_subscriptions:
                _index_primary_subscriptions(data, supplied_subscriptions)
            declared_symbol_order = (
                tuple(config.symbols)
                if config is not None
                else tuple(item.symbol for item in supplied_subscriptions)
            )
            data = _sort_mixed_primary_data(data, declared_symbol_order)
            data = _detach_object_features(data)
        _validate_backtest_data(data, config.symbols if config is not None else None)
        if supplied_subscriptions and not normalized_auxiliary_data:
            _index_primary_subscriptions(data, supplied_subscriptions)
        if config is not None and execution is not None:
            raise ValueError(
                "execution cannot override config.execution; use one configuration source"
            )
        if config is not None and risk is not None:
            raise ValueError("risk cannot override config.risk; use one configuration source")
        if config is not None and instrument_overrides is not None:
            raise ValueError(
                "instrument_overrides cannot override config.instrument_overrides; "
                "use one configuration source"
            )
        if config is not None and session_mode is not None:
            raise ValueError(
                "session_mode cannot override config.session_mode; use one configuration source"
            )
        supplied_session_modes = {item.session_mode for item in supplied_subscriptions}
        if len(supplied_session_modes) > 1:
            raise ValueError("primary_subscriptions must use one session_mode")
        supplied_session_mode = next(iter(supplied_session_modes), None)
        resolved_session_mode = config.session_mode if config is not None else session_mode
        if resolved_session_mode is None:
            resolved_session_mode = supplied_session_mode
        if resolved_session_mode is None:
            resolved_session_mode = "extended"
        if resolved_session_mode not in MARKET_DATA_SESSION_MODES:
            raise ValueError(
                f"session_mode must be one of {MARKET_DATA_SESSION_MODES}, "
                f"got {resolved_session_mode!r}"
            )
        if (
            isinstance(initial_balance, bool)
            or not isinstance(initial_balance, Real)
            or not np.isfinite(initial_balance)
            or initial_balance <= 0
        ):
            raise ValueError("initial_balance must be finite and positive")
        if not isinstance(account_id, str) or not account_id:
            raise ValueError("account_id must be a non-empty string")
        if not isinstance(currency, str) or not currency:
            raise ValueError("currency must be a non-empty string")

        self._strategy = strategy
        self._feature_fn = feature_fn
        self._batch_feature_fn = batch_feature_fn
        self._signal_rows: list[tuple[str, pd.Timestamp, dict[str, object]]] | None = None
        self._signals: pd.DataFrame | None = None
        self._config = config
        self._session_mode: MarketDataSessionMode = resolved_session_mode
        self._run_id: str | None = None
        self._timeframe: str | None = None
        self._result: BacktestResult | None = None
        self._metrics: StrategyMetrics | None = None
        self._record_position_snapshots = record_position_snapshots

        if config is not None:
            self._symbols = list(config.symbols)
        elif supplied_subscriptions:
            self._symbols = [item.symbol for item in supplied_subscriptions]
        else:
            self._symbols = data.index.get_level_values(0).unique().tolist()
            if len(self._symbols) > 1:
                # Whether the symbols' bars start on one grid, and so how events
                # are ordered, is read from their calendars, which only
                # subscriptions declare; without them a decision on one symbol's
                # bar can fill another's before it.
                raise ValueError(
                    "direct multi-symbol Backtest requires primary_subscriptions "
                    "(or config) so their bar grids can be read"
                )
        self._timeline = sorted(data.index.get_level_values("datetime").unique())
        from librae.config.symbols import (
            resolve_direct_symbol,
            resolve_symbol,
            validate_instrument_overrides,
            validate_product_overrides,
        )

        # Resolve from config or explicit args
        if config is not None:
            self._instruments = {symbol: resolve_symbol(config, symbol) for symbol in self._symbols}
            self._account_id = config.account_id
            self._currency = config.account.currency
            self._initial_cash = config.account.initial_cash
            self._data_source = config.data_source
            resolved_name = config.strategy_name
            # Its fills are simulated, whatever mode the config is for.
            cost_config = replace(config, mode="backtest")
            resolved_cm = CostModel.from_config(cost_config, override=cost_model)
            self._market_default_cost_fields: dict[str, frozenset[str]] = {
                symbol: (
                    frozenset()
                    if cost_model is not None
                    else market_default_cost_fields(cost_config, symbol)
                )
                for symbol in self._symbols
            }
        else:
            if cost_model is None:
                # A run with no costs overstates every result; make it a choice.
                raise ValueError(
                    "direct Backtest requires cost_model; pass CostModel.zero() "
                    "for a deliberately cost-free run"
                )
            overrides = dict(instrument_overrides or {})
            validate_instrument_overrides(overrides, symbols=tuple(self._symbols))
            validate_product_overrides(
                tuple(self._symbols),
                instrument_overrides=overrides,
                cost_overrides={},
                symbol_cost_overrides={},
            )
            subscribed_sources = {item.symbol: item.data_source for item in supplied_subscriptions}
            self._instruments = {
                symbol: resolve_direct_symbol(
                    symbol,
                    overrides,
                    data_source=subscribed_sources.get(symbol, data_source),
                    account_id=account_id,
                    currency=currency,
                    multiplier=cost_model.multiplier,
                )
                for symbol in self._symbols
            }
            # PnL is booked with the passed cost model, so a symbol whose
            # registry entry or product fixes another multiplier would be
            # mis-sized; RunConfig refuses the same contradiction.
            for symbol, instrument in self._instruments.items():
                if instrument.multiplier != cost_model.multiplier:
                    raise ValueError(
                        f"cost_model.multiplier={cost_model.multiplier!r}, but {symbol!r} has "
                        f"multiplier={instrument.multiplier!r} and a direct Backtest books PnL "
                        "with its cost_model; pass a cost_model with "
                        f"multiplier={instrument.multiplier!r}, for example "
                        "dataclasses.replace(CostModel.zero(), "
                        f"multiplier={instrument.multiplier!r}), or a RunConfig to run "
                        "symbols with different multipliers together"
                    )
            self._account_id = account_id
            self._currency = currency
            self._initial_cash = initial_balance
            self._data_source = data_source
            resolved_name = None
            resolved_cm = cost_model
            self._market_default_cost_fields = dict.fromkeys(self._symbols, frozenset())
        if config is not None:
            resolved_subscriptions = tuple(
                subscription_from_instrument(
                    self._instruments[symbol],
                    timeframe=config.timeframe,
                    session_mode=config.session_mode,
                )
                for symbol in self._symbols
            )
            if supplied_subscriptions and supplied_subscriptions != resolved_subscriptions:
                raise ValueError(
                    "primary_subscriptions do not match identities resolved from config"
                )
        else:
            resolved_subscriptions = supplied_subscriptions
            if resolved_subscriptions and supplied_session_mode != resolved_session_mode:
                raise ValueError("session_mode does not match the supplied primary subscriptions")
            if data_source and any(
                item.data_source != data_source for item in resolved_subscriptions
            ):
                raise ValueError("data_source does not match the supplied primary subscriptions")
            if resolved_subscriptions and not data_source:
                resolved_sources = {item.data_source for item in resolved_subscriptions}
                self._data_source = (
                    next(iter(resolved_sources)) if len(resolved_sources) == 1 else "multi"
                )
        # Off one bar grid, bar starts no longer order the bars by completion.
        self._events_by_availability = not bar_grids_align(resolved_subscriptions)
        self._primary_subscriptions = resolved_subscriptions
        if normalized_auxiliary_data and not resolved_subscriptions:
            raise ValueError(
                "direct Backtest auxiliary_data requires primary_subscriptions "
                "covering every primary symbol"
            )
        primary_identity_set = set(resolved_subscriptions)
        overlap = primary_identity_set & set(normalized_auxiliary_data)
        if overlap:
            raise ValueError(
                "auxiliary_data identities must be distinct from primary subscriptions: "
                f"{sorted(overlap)!r}"
            )
        self._auxiliary_data = normalized_auxiliary_data
        self._auxiliary_subscriptions = tuple(sorted(normalized_auxiliary_data))
        self._data = data
        subscription_by_symbol = {item.symbol: item for item in resolved_subscriptions}
        self._calendar_ids = {
            symbol: (
                subscription_by_symbol[symbol].calendar_id
                if symbol in subscription_by_symbol
                else instrument.calendar_id
            )
            for symbol, instrument in self._instruments.items()
        }

        self._cost_models: dict[str, CostModel] = {"__default__": resolved_cm}
        if config is not None and cost_model is None:
            # Resolve every other symbol in this run independently (each
            # against its own registry entry/cost_overrides/symbol_cost_overrides
            # entry) — a multi-asset run isn't guaranteed to share one
            # multiplier (e.g. tw_futures TXFR1=200 vs MXFR1=50), so only
            # config.symbol (symbols[0]) got a correct CostModel above.
            for sym in self._symbols:
                if sym != config.symbol:
                    self._cost_models[sym] = CostModel.from_config(cost_config, symbol=sym)
        resolved_execution = config.execution if config else execution or ExecutionPolicy()
        self._max_bar_volume_participation_rate = (
            resolved_execution.max_bar_volume_participation_rate
        )
        self._adv_lookback_sessions = resolved_execution.adv_lookback_sessions
        self._max_adv_participation_rate = resolved_execution.max_adv_participation_rate
        self._max_rebalance_delay_bars = resolved_execution.max_rebalance_delay_bars
        self._rebalance_residual_policy = resolved_execution.rebalance_residual_policy
        self._batch_history_limit = resolved_execution.warmup_periods
        self._history_periods = resolved_execution.history_periods
        self._start = _as_utc_timestamp(config.start) if config and config.start else None
        # The first bar a run from config.start decides on, set by run().
        self._trading_start: pd.Timestamp | None = None
        self._decide_at = resolved_execution.decide_at
        self._risk_policy = config.risk if config else risk or RiskPolicy()

        if strategy_name is not None:
            self._strategy_name = strategy_name.lower().replace(" ", "_")
        elif resolved_name:
            self._strategy_name = resolved_name
        else:
            cls_name = type(strategy).__name__
            if cls_name.endswith("Strategy") and len(cls_name) > 8:
                cls_name = cls_name[:-8]
            s = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", cls_name)
            self._strategy_name = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s).lower()

    # --- Public properties ---

    @property
    def result(self) -> BacktestResult:
        """Access BacktestResult. Raises RuntimeError if run() not called."""
        if self._result is None:
            raise RuntimeError("Call run() before accessing result")
        return self._result

    @property
    def signals(self) -> pd.DataFrame:
        """The signals the strategy read, by sorted ``(symbol, datetime)``.

        Recorded when ``feature_fn`` or ``batch_feature_fn`` computes the
        features: one row for each trading bar whose featured row carries a
        non-zero ``entry_signal`` or ``exit_signal``, with those columns and
        ``signal_inputs``, as sim records them. It is the frame
        ``save_strategy_results`` stores signals from; the warmup before
        ``config.start`` and bars after a halt have none. Without either
        callback the input ``data`` is that frame.
        """
        if self._result is None:
            raise RuntimeError("Call run() before accessing signals")
        if self._signal_rows is None:
            raise ValueError(
                "signals are recorded only when feature_fn or batch_feature_fn computes "
                "the features; the input data carries this run's signals"
            )
        if self._signals is None:
            index = pd.MultiIndex.from_arrays(
                [
                    [symbol for symbol, _, _ in self._signal_rows],
                    pd.DatetimeIndex([ts for _, ts, _ in self._signal_rows], tz="UTC"),
                ],
                names=["symbol", "datetime"],
            )
            self._signals = pd.DataFrame(
                [row for _, _, row in self._signal_rows], index=index
            ).sort_index()
        return self._signals

    @property
    def primary_subscriptions(self) -> tuple[MarketDataSubscription, ...]:
        """Return exact primary market-data identities, when declared."""
        return self._primary_subscriptions

    @property
    def auxiliary_subscriptions(self) -> tuple[MarketDataSubscription, ...]:
        """Return sorted observation-only market-data identities."""
        return self._auxiliary_subscriptions

    @property
    def run_id(self) -> str:
        """Access run_id. Raises RuntimeError if run() not called."""
        if self._run_id is None:
            raise RuntimeError("Call run() before accessing run_id")
        return self._run_id

    @staticmethod
    def _without_halted_account(
        decision: StrategyDecision,
        halted: bool,
    ) -> StrategyDecision:
        """Discard exposure decisions after the account is drawdown-halted."""
        return [] if halted else decision

    def _execute_steps(
        self,
        ts: datetime,
        positions: dict[str, PositionState],
        cash: float,
        decision: StrategyDecision,
        bars: dict[str, dict[str, float]],
        *,
        primary_symbol: str,
        halted: bool,
        get_previous_volume: Callable[[str], float | None],
        get_lagged_adv: Callable[[str], float | None],
        used_adv_quantity_by_symbol: dict[str, float],
        exposure_prices: dict[str, float],
        rebalance_state: PortfolioRebalanceState | None = None,
        stop_eligible_symbols: set[str] | None = None,
        entries_refused: bool = False,
        bar_cap_exempt_exits: Container[str] = frozenset(),
    ) -> tuple[float, ExecutionResult]:
        if halted:
            result = check_stop_targets(
                positions,
                bars,
                ts,
                get_cost_model=self._get_cost_model,
                is_spot=self._is_spot,
                get_margin=self._get_margin,
                max_bar_volume_participation_rate=self._max_bar_volume_participation_rate,
                max_adv_participation_rate=self._max_adv_participation_rate,
                get_volume=get_previous_volume,
                get_lagged_adv=get_lagged_adv,
                used_adv_quantity_by_symbol=used_adv_quantity_by_symbol,
                eligible_symbols=stop_eligible_symbols,
                get_executable_quantity=self._get_executable_quantity,
                round_up_quantity=self._round_up_quantity,
                bar_cap_exempt_exits=bar_cap_exempt_exits,
            )
            return cash + result.cash_delta, result
        max_position_notional = None
        if self._risk_policy.max_position_weight:
            execution_equity, _ = calc_equity(
                cash,
                positions,
                get_price=lambda symbol, _position: exposure_prices[symbol],
                get_cost_model=self._get_cost_model,
                is_spot=self._is_spot,
            )
            max_position_notional = self._risk_policy.max_position_weight * max(
                execution_equity, 0.0
            )
        return execute_pending_decision_and_stops(
            ts,
            positions,
            cash,
            decision,
            bars,
            get_cost_model=self._get_cost_model,
            is_spot=self._is_spot,
            get_margin=self._get_margin,
            primary_symbol=primary_symbol,
            max_position_notional=max_position_notional,
            max_order_notional=self._risk_policy.max_order_notional,
            max_bar_volume_participation_rate=self._max_bar_volume_participation_rate,
            max_adv_participation_rate=self._max_adv_participation_rate,
            get_previous_volume=get_previous_volume,
            get_lagged_adv=get_lagged_adv,
            used_adv_quantity_by_symbol=used_adv_quantity_by_symbol,
            eligible_stop_symbols=stop_eligible_symbols,
            max_gross_exposure=self._risk_policy.max_gross_exposure,
            max_net_exposure=self._risk_policy.max_net_exposure,
            exposure_prices=exposure_prices,
            rebalance_state=rebalance_state,
            rebalance_residual_policy=self._rebalance_residual_policy,
            get_executable_quantity=self._get_executable_quantity,
            validate_intent_prices=self._validate_intent_prices,
            get_min_notional=self._get_min_notional,
            round_up_quantity=self._round_up_quantity,
            entries_refused=entries_refused,
            quantity_step_of=self._quantity_step,
            bar_cap_exempt_exits=bar_cap_exempt_exits,
        )

    # --- Private helpers ---

    def _decision_triggers(self, events: Sequence[_PrimaryEvent]) -> list[_DecisionTrigger]:
        """Check ``decide_at`` against the calendar and list the times this run fires.

        Every decision time of the sessions the bars span must be a bar start
        with a completed bar before it, or the run is refused before it starts.
        A time fires once the run has seen a bar before it, and only up to the
        one whose decision bar is the run's last.
        """
        assert self._decide_at is not None and self._timeframe is not None
        calendars = set(self._calendar_ids.values())
        if len(calendars) != 1 or None in calendars:
            raise ValueError(
                "execution.decide_at needs every symbol on one calendar; got "
                f"{dict(sorted(self._calendar_ids.items()))}"
            )
        (calendar_id,) = calendars
        assert calendar_id is not None  # refused above
        if not events:
            return []
        first, last = events[0].key, events[-1].key
        triggers: list[_DecisionTrigger] = []
        for at in decision_times(
            self._decide_at,
            session_label(first, calendar_id),
            session_label(last, calendar_id),
            calendar_id,
        ):
            problem = decision_time_problem(
                at, self._timeframe, calendar_id, session_mode=self._session_mode
            )
            if problem is not None:
                raise ValueError(
                    f"execution.decide_at gives {at.isoformat()}, which {calendar_id} "
                    f"{self._timeframe} bars cannot decide at: {problem}"
                )
            bar_start = decision_bar_start(
                at, self._timeframe, calendar_id, session_mode=self._session_mode
            )
            if at <= first or bar_start > last:
                continue
            _, session_close = session_bounds(
                session_label(at, calendar_id), calendar_id, session_mode=self._session_mode
            )
            triggers.append(_DecisionTrigger(at, bar_start, session_close))
        return triggers

    def _get_cost_model(self, symbol: str) -> CostModel:
        """Get a symbol override or the constructor-created default model."""
        return self._cost_models.get(symbol, self._cost_models["__default__"])

    def _get_executable_quantity(self, symbol: str, quantity: float) -> float:
        """Apply the instrument's size rules."""
        return self._instruments[symbol].normalize_quantity(quantity)

    def _validate_intent_prices(self, symbol: str, intent: OrderIntent) -> None:
        """Apply authoritative instrument price grids before matching."""
        self._instruments[symbol].validate_order_prices(intent)

    def _get_min_notional(self, symbol: str) -> float | None:
        """Return the shared entry-order minimum, when configured."""
        return self._instruments[symbol].min_notional

    def _can_short(self, symbol: str) -> bool:
        """Apply the instrument's short restriction."""
        return self._instruments[symbol].can_short

    def _is_spot(self, symbol: str) -> bool:
        return self._instruments[symbol].instrument_type == "spot"

    def _get_margin(self, symbol: str) -> MarginSpec | None:
        return self._instruments[symbol].margin

    def _refuse_bars_outside_margin_coverage(self) -> None:
        """Refuse a run whose bars start before a symbol's margin terms do.

        Terms are looked up at each bar's time, and a run outside a spec's
        coverage is refused up front rather than priced with terms from
        another period, even on bars where nothing is held.
        """
        starts = (
            self._data.index.to_frame(index=False).groupby("symbol", sort=False)["datetime"].min()
        )
        for symbol, first in starts.items():
            margin = self._instruments[symbol].margin
            if margin is None or first >= margin.terms[0].effective_at:
                continue
            raise ValueError(
                f"{symbol!r} has bars from {first.isoformat()}, but its margin terms take effect "
                f"at {margin.terms[0].effective_at.isoformat()}; a run outside the spec's "
                "coverage is refused, so start the bars at or after it"
            )

    def _round_up_quantity(self, symbol: str, quantity: float) -> float:
        return self._instruments[symbol].round_up_quantity(quantity)

    def _quantity_step(self, symbol: str) -> float | None:
        return self._instruments[symbol].quantity_step

    def run(self) -> BacktestResult:
        """Execute the backtest. Generates run_id at start. Returns BacktestResult."""
        computes_features = self._feature_fn is not None or self._batch_feature_fn is not None
        direct_mixed = self._config is None and bool(self._auxiliary_data or computes_features)
        configured_timeframe = (
            self._config.timeframe
            if self._config is not None
            else self._primary_subscriptions[0].timeframe
            if direct_mixed
            else None
        )
        self._timeframe = _resolve_data_timeframe(
            self._data,
            configured_timeframe,
            self._calendar_ids,
            session_mode=self._session_mode,
            authoritative_timeframe=direct_mixed,
        )
        if self._primary_subscriptions and any(
            item.timeframe != self._timeframe for item in self._primary_subscriptions
        ):
            raise ValueError(
                "primary subscription timeframe does not match validated data timeframe"
            )
        if self._primary_subscriptions:
            self._data = _validate_primary_subscriptions(
                self._data,
                self._primary_subscriptions,
            )
        subscription_types = {
            item.symbol: item.instrument_type for item in self._primary_subscriptions
        }
        _validate_funding(
            self._data,
            {
                symbol: subscription_types.get(symbol) or instrument.instrument_type
                for symbol, instrument in self._instruments.items()
            },
            self._timeframe,
        )
        market_data_replay = (
            _MarketDataReplay(
                self._data,
                self._primary_subscriptions,
                self._auxiliary_data,
            )
            # Off one grid, the history is where a strategy reads each bar's
            # own start: Context.ts is the instant the event became available.
            if self._auxiliary_data or computes_features or self._events_by_availability
            else None
        )
        # Sim/live give a per-symbol feature_fn strategy a market-data view
        # only for auxiliary inputs or off-grid bars, and a decision time only
        # off-grid; replaying to window the features must not add them here.
        context_view = self._feature_fn is None or bool(
            self._auxiliary_data or self._events_by_availability
        )
        context_decision_at = market_data_replay is not None and (
            self._feature_fn is None or self._events_by_availability
        )
        signal_rows: list[tuple[str, pd.Timestamp, dict[str, object]]] = []
        self._signal_rows = signal_rows if computes_features else None
        self._signals = None
        if self._adv_lookback_sessions is not None and self._timeframe != "D1":
            missing_calendars = sorted(
                symbol for symbol, calendar_id in self._calendar_ids.items() if calendar_id is None
            )
            if missing_calendars:
                raise ValueError(
                    "intraday ADV requires calendar_id for every symbol; missing "
                    f"{missing_calendars}"
                )
            for calendar_id in self._calendar_ids.values():
                validate_calendar_id(calendar_id)
        self._refuse_bars_outside_margin_coverage()
        self._run_id = generate_run_id(self._strategy_name, self._symbols[0], self._timeframe)
        logger.info("Backtest started: run_id=%s", self._run_id)

        # WHY: pre-convert all bars once — avoids per-bar DataFrame.to_dict()
        # which is the dominant cost in the hot loop.
        all_bars = self._precompute_bars()
        all_lagged_adv = self._precompute_lagged_adv()
        all_session_labels = self._precompute_session_labels()

        cash = self._initial_cash
        positions: dict[str, PositionState] = {}
        # Each symbol's latest bar start: an equity point values a position
        # under the margin terms in force when its own latest bar began,
        # whether or not the run's bars share one grid.
        latest_bar_starts: dict[str, pd.Timestamp] = {}
        trades: list[TradeResult] = []
        all_events: list[PositionEvent] = []
        equity_curve: list[EquitySnapshot] = []
        exposed_periods = 0
        unborrowed_short_bars = 0
        primary_symbol = self._symbols[0]
        universe = set(self._symbols)
        pending_envelopes: list[_DecisionEnvelope] = []
        pending_rebalance: PortfolioRebalanceState | None = None
        position_snapshots: list[PositionSnapshot] = []
        allocation_snapshots: list[AllocationSnapshot] = []
        financing_cash_flows: list[FinancingCashFlow] = []
        runtime_events: list[RuntimeEvent] = []
        opposite_side_logged: set[str] = set()
        portfolio_snapshots: list[PortfolioSnapshot] = []
        active_target_weights: dict[str, float] | None = None
        last_prices: dict[str, float] = {}
        decision_index = 0
        equity_peak = self._initial_cash
        halted = False
        # In margin call the account refuses entries until the call is
        # resolved; a bankrupt account is halted for good.
        margin_call_active = False
        adv_session_by_symbol: dict[str, object] = {}
        used_adv_quantity_by_symbol: dict[str, float] = {}
        previous_volumes: dict[str, float] = {}
        rebalance_delay_bars = 0
        unavailable_rebalance_symbols: tuple[str, ...] = ()
        # When a queued drawdown or margin-call exit was decided: it fills on
        # its symbol's first bar starting at or after then.
        market_exit_origins: dict[str, pd.Timestamp] = {}
        contracts = _bar_contracts(self._data)
        timeframe = self._timeframe
        assert timeframe is not None  # resolved above
        rolled_contracts = self._rolled_contracts(contracts, timeframe)
        roll_guard = _RollGuard(contracts, self._alias_rule_session_labels(contracts))
        switches_by_ts: dict[pd.Timestamp, dict[str, ContractSwitch]] = {}
        # A rolled symbol's exits on its switch session are not capped by bar
        # volume (execute_pending_decision_and_stops).
        switch_session_symbols: dict[pd.Timestamp, set[str]] = {}
        for symbol, by_bar in rolled_contracts.items():
            for switch_ts, switch in _contract_switches(by_bar).items():
                switches_by_ts.setdefault(switch_ts, {})[symbol] = switch
            product = self._instruments[symbol].product
            assert product is not None  # validated with the roll key
            starts = pd.DatetimeIndex(list(by_bar))
            for start in starts[on_switch_session(starts, product)]:
                switch_session_symbols.setdefault(start, set()).add(symbol)
        held_contract_ends: dict[tuple[str, pd.Timestamp], tuple[str, pd.Timestamp] | None] = {}

        def held_contract_end(
            symbol: str, position: PositionState
        ) -> tuple[str, pd.Timestamp] | None:
            """A rolled position's contract and its last trade, when librae knows it."""
            if symbol not in rolled_contracts:
                return None
            key = (symbol, pd.Timestamp(position.entry_at))
            if key not in held_contract_ends:
                info = self._instruments[symbol]
                contract = info.rolled_contract(position.entry_at)
                listed = info.last_trading_close(contract[-6:])
                held_contract_ends[key] = None if listed is None else (contract, listed)
            return held_contract_ends[key]

        timeframes = dict.fromkeys(self._instruments, timeframe)
        timeframes.update({item.symbol: item.timeframe for item in self._primary_subscriptions})
        contract_ends = _contract_ends(
            self._data, self._instruments, self._calendar_ids, timeframes
        )

        events = _primary_events(
            self._data,
            self._symbols,
            by_availability=self._events_by_availability,
        )
        triggers = self._decision_triggers(events) if self._decide_at is not None else None
        trigger_position = 0
        first_trading_event = 0
        if self._start is not None:
            first_trading_event = _first_trading_event(
                events,
                self._symbols,
                start=self._start,
                history_periods=self._history_periods,
            )
            self._trading_start = events[first_trading_event].steps[0][0]
            # The first event at or after start may come well after it (a
            # session's open after a midnight start); only a later first
            # decision means the warmup was short.
            first_event = next(
                position
                for position, event in enumerate(events)
                if event.steps[0][0] >= self._start
            )
            if first_trading_event > first_event:
                logger.warning(
                    "Backtest from %s first decides at %s, once every symbol has "
                    "%d bars of history",
                    events[first_event].steps[0][0],
                    self._trading_start,
                    self._history_periods,
                )
        decided_at: pd.Timestamp | None = None
        event_start_index = 0
        for event_position, primary_event in enumerate(events):
            # When this event's decision is made: the latest availability seen
            # so far. Its fills, and a drawdown exit it may queue, wait for it.
            if primary_event.available_at is not None:
                decided_at = (
                    primary_event.available_at
                    if decided_at is None
                    else max(decided_at, primary_event.available_at)
                )
            if market_data_replay is not None and decided_at is not None:
                market_data_replay.advance_frontier(decided_at)
            if event_position < first_trading_event:
                # Warmup is history only, as the bars a sim fetches before its
                # first decision: nothing is decided, filled or valued on it.
                for ts, step_symbols in primary_event.steps:
                    bars = {symbol: all_bars[ts][symbol] for symbol in step_symbols}
                    latest_bar_starts.update(dict.fromkeys(bars, ts))
                    roll_guard.before_fills(ts, bars, positions)
                    for symbol, bar in bars.items():
                        close = bar.get("close")
                        if close is not None and np.isfinite(close) and close > 0:
                            last_prices[symbol] = float(close)
                    previous_volumes.update(
                        {
                            symbol: float(bar["volume"])
                            for symbol, bar in bars.items()
                            if bar.get("volume") is not None
                        }
                    )
                if market_data_replay is not None:
                    market_data_replay.commit_primary(primary_event)
                following = events[event_position + 1].key
                while (
                    triggers is not None
                    and trigger_position < len(triggers)
                    and triggers[trigger_position].at <= following
                ):
                    trigger_position += 1
                continue
            event_start_index = len(all_events)
            step_bars: list[dict[str, dict[str, float]]] = []
            bar_ts_by_symbol: dict[str, pd.Timestamp] = {}
            for ts, step_symbols in primary_event.steps:
                bars = all_bars[ts]
                if len(step_symbols) != len(bars):
                    bars = {symbol: bars[symbol] for symbol in step_symbols}
                step_bars.append(bars)
                bar_ts_by_symbol.update(dict.fromkeys(bars, ts))
                latest_bar_starts.update(dict.fromkeys(bars, ts))
                roll_guard.before_fills(ts, bars, positions)
                _refuse_positions_past_contract_end(ts, positions, contract_ends)
                _refuse_rolled_positions_past_contract_end(ts, positions, held_contract_end)
                lagged_adv = all_lagged_adv.get(ts, {})
                current_session_labels = all_session_labels.get(ts, {})
                for symbol, label in current_session_labels.items():
                    if symbol in bars and adv_session_by_symbol.get(symbol) != label:
                        adv_session_by_symbol[symbol] = label
                        used_adv_quantity_by_symbol[symbol] = 0.0

                def get_lagged_adv(
                    symbol: str,
                    values: dict[str, float] = lagged_adv,
                ) -> float | None:
                    return values.get(symbol)

                def get_previous_volume(
                    symbol: str,
                    values: dict[str, float] = previous_volumes,
                ) -> float | None:
                    return values.get(symbol)

                exposure_prices = dict(last_prices)
                for symbol, bar in bars.items():
                    open_price = bar.get("open")
                    if open_price is not None and np.isfinite(open_price) and open_price > 0:
                        exposure_prices[symbol] = float(open_price)
                    close = bar.get("close")
                    if close is not None and np.isfinite(close) and close > 0:
                        last_prices[symbol] = float(close)

                if halted:
                    pending_envelopes = []
                pending_envelopes, cancelled = _cancel_decisions_past_session(pending_envelopes, ts)
                runtime_events.extend(cancelled)
                pending_envelopes, expired_day_symbols = _expire_day_intents(
                    pending_envelopes,
                    ts,
                    bars,
                    primary_symbol=primary_symbol,
                    session_of=self._session_of,
                )
                runtime_events.extend(
                    RuntimeEvent(
                        ts=ts.to_pydatetime(),
                        event_type="decision_skipped",
                        symbol=symbol,
                        detail={"reason": "day_order_expired"},
                    )
                    for symbol in expired_day_symbols
                )
                decision_to_execute, pending_envelopes, ready_envelopes = (
                    _partition_enveloped_decisions(
                        pending_envelopes,
                        ts,
                        bars,
                        positions,
                        primary_symbol=primary_symbol,
                    )
                )
                if pending_rebalance is not None and decision_to_execute:
                    raise ValueError(
                        "cannot execute a new decision while a rebalance residual is pending"
                    )
                stop_eligible_symbols = {
                    symbol
                    for symbol in positions
                    if symbol not in market_exit_origins or ts >= market_exit_origins[symbol]
                }
                bar_contracts = {
                    symbol: rolled_contracts[symbol][ts]
                    for symbol in bars
                    if symbol in rolled_contracts
                }

                # ── Step 0: on a rolled symbol's switch bar, what belongs to
                # the expiring contract fills first, and the rest rolls ──
                step_switches = {
                    symbol: switch
                    for symbol, switch in switches_by_ts.get(ts, {}).items()
                    if symbol in bars
                }
                roll_result: ExecutionResult | None = None
                if step_switches:
                    decision_to_execute, roll_result = execute_contract_switches(
                        ts,
                        positions,
                        cash,
                        decision_to_execute,
                        bars,
                        step_switches,
                        roll=not halted,
                        get_cost_model=self._get_cost_model,
                        is_spot=self._is_spot,
                        get_margin=self._get_margin,
                        primary_symbol=primary_symbol,
                        eligible_exit_symbols=stop_eligible_symbols,
                        get_previous_volume=get_previous_volume,
                        max_gross_exposure=self._risk_policy.max_gross_exposure,
                        max_net_exposure=self._risk_policy.max_net_exposure,
                        exposure_prices=exposure_prices,
                        get_executable_quantity=self._get_executable_quantity,
                        round_up_quantity=self._round_up_quantity,
                        quantity_step_of=self._quantity_step,
                    )
                    cash += roll_result.cash_delta
                    # A rolled position starts at this bar; one still on the
                    # expiring contract started before it.
                    unrolled = sorted(
                        symbol
                        for symbol in step_switches
                        if symbol in positions and positions[symbol].entry_at < ts
                    )
                    if unrolled:
                        raise ValueError(
                            f"{unrolled} are held into their switch bar at {ts.isoformat()} by "
                            "a halted account, whose exits were not yet due there; a halted "
                            "account does not roll, and the expiring contract has no later bar"
                        )

                # ── Steps 1+1.5: fill the previous pending decision at current
                # bar's price, then check stop-loss/take-profit — shared with
                # LiveTrader's simulation mode so deterministic runtimes cannot
                # drift on this sequence ──
                try:
                    cash, step_result = self._execute_steps(
                        ts,
                        positions,
                        cash,
                        decision_to_execute,
                        bars,
                        primary_symbol=primary_symbol,
                        halted=halted,
                        entries_refused=margin_call_active,
                        get_previous_volume=get_previous_volume,
                        get_lagged_adv=get_lagged_adv,
                        used_adv_quantity_by_symbol=used_adv_quantity_by_symbol,
                        exposure_prices=exposure_prices,
                        rebalance_state=pending_rebalance,
                        stop_eligible_symbols=stop_eligible_symbols,
                        bar_cap_exempt_exits=switch_session_symbols.get(ts, frozenset()),
                    )
                    # WHY: only an executed target is the active one. Recording it
                    # before this call would let a deferred target show up in the
                    # allocation snapshots of every deferral bar, with drift
                    # measured against a book that still reflects the last target.
                    if isinstance(decision_to_execute, PortfolioWeights):
                        active_target_weights = dict(decision_to_execute.weights)
                # WHY: catch the category, not one reason. Any condition that only
                # this bar cannot satisfy reaches the same bounded retry, and the
                # raised instance keeps naming which one it was.
                except ExecutionUnavailableError as exc:
                    if not isinstance(decision_to_execute, PortfolioWeights):
                        raise
                    if self._rebalance_residual_policy == "fail":
                        raise
                    if rebalance_delay_bars >= self._max_rebalance_delay_bars:
                        if self._max_rebalance_delay_bars == 0:
                            raise
                        raise ValueError(
                            "PortfolioWeights exceeded "
                            f"max_rebalance_delay_bars={self._max_rebalance_delay_bars} "
                            f"for {list(exc.symbols)} at {ts}: {exc}"
                        ) from exc
                    rebalance_delay_bars += 1
                    unavailable_rebalance_symbols = exc.symbols
                    pending_envelopes = [*ready_envelopes, *pending_envelopes]
                    logger.info(
                        "Deferring PortfolioWeights at %s (%d/%d bars): %s",
                        ts,
                        rebalance_delay_bars,
                        self._max_rebalance_delay_bars,
                        exc,
                    )
                    cash, step_result = self._execute_steps(
                        ts,
                        positions,
                        cash,
                        [],
                        bars,
                        primary_symbol=primary_symbol,
                        halted=halted,
                        get_previous_volume=get_previous_volume,
                        get_lagged_adv=get_lagged_adv,
                        used_adv_quantity_by_symbol=used_adv_quantity_by_symbol,
                        exposure_prices=exposure_prices,
                        bar_cap_exempt_exits=switch_session_symbols.get(ts, frozenset()),
                    )
                else:
                    was_rebalance = (
                        isinstance(decision_to_execute, PortfolioWeights)
                        or pending_rebalance is not None
                    )
                    pending_rebalance = step_result.pending_rebalance
                    if was_rebalance and pending_rebalance is not None:
                        residual_symbols = _rebalance_symbols(pending_rebalance)
                        if rebalance_delay_bars >= self._max_rebalance_delay_bars:
                            raise ValueError(
                                "PortfolioWeights exceeded "
                                f"max_rebalance_delay_bars={self._max_rebalance_delay_bars}; "
                                f"residual remains for {list(residual_symbols)} at {ts}"
                            )
                        rebalance_delay_bars += 1
                        unavailable_rebalance_symbols = residual_symbols
                    elif was_rebalance:
                        rebalance_delay_bars = 0
                        unavailable_rebalance_symbols = ()
                pending_envelopes = [
                    *_resting_envelopes(
                        ready_envelopes,
                        step_result.resting_intents,
                        ts,
                        primary_symbol=primary_symbol,
                    ),
                    *pending_envelopes,
                ]
                name_bar_contracts(step_result, bar_contracts)
                if roll_result is not None:
                    trades.extend(roll_result.trades)
                    all_events.extend(roll_result.events)
                    runtime_events.extend(roll_result.runtime_events)
                trades.extend(step_result.trades)
                all_events.extend(step_result.events)
                runtime_events.extend(step_result.runtime_events)
                log_opposite_side_refusals(step_result.runtime_events, opposite_side_logged)
                roll_guard.after_fills(ts, bars, positions, step_result.events)
                market_exit_origins = {
                    symbol: origin
                    for symbol, origin in market_exit_origins.items()
                    if symbol in positions
                    and positions[symbol].pending_market_exit_reason is not None
                }
                _, event_financing_cash_flows = calculate_funding_cash_flows(
                    ts,
                    bars,
                    positions,
                    get_cost_model=self._get_cost_model,
                )
                borrow_symbols, event_borrow_cash_flows = calculate_borrow_cash_flows(
                    ts,
                    bars,
                    positions,
                    get_cost_model=self._get_cost_model,
                )
                unborrowed_short_bars += sum(
                    1
                    for symbol, position in positions.items()
                    if symbol in bars
                    and position.side == "short"
                    and self._is_spot(symbol)
                    and symbol not in borrow_symbols
                )
                event_financing_cash_flows.extend(event_borrow_cash_flows)
                for cash_flow in event_financing_cash_flows:
                    cash += cash_flow.cash_flow
                financing_cash_flows.extend(event_financing_cash_flows)
                previous_volumes.update(
                    {
                        symbol: float(bar["volume"])
                        for symbol, bar in bars.items()
                        if bar.get("volume") is not None
                    }
                )
            # The event's own rows are keyed by it, and the strategy reads the
            # newest bar of each symbol it holds.
            ts = primary_event.key
            bars = step_bars[0] if len(step_bars) == 1 else {}
            if len(step_bars) > 1:
                for each in step_bars:
                    bars.update(each)
            # ── Step 2: equity and drawdown check ──
            mtm, position_view = self._calc_equity_snapshot(
                cash,
                positions,
                last_prices,
            )
            if positions:
                exposed_periods += 1
            equity_peak = max(equity_peak, mtm)
            drawdown = (mtm - equity_peak) / equity_peak if equity_peak > 0 else 0.0
            breached = bool(
                self._risk_policy.max_drawdown_rate
                and not halted
                and drawdown <= -self._risk_policy.max_drawdown_rate
            )
            equity_curve.append(EquitySnapshot(ts=ts, equity=mtm))
            event_turnover = (
                sum(event.notional for event in all_events[event_start_index:]) / mtm
                if mtm > EPSILON
                else 0.0
            )
            portfolio_snapshots.append(
                self._snapshot_portfolio(
                    ts,
                    positions,
                    last_prices,
                    mtm,
                    event_turnover,
                )
            )
            if self._record_position_snapshots:
                position_snapshots.extend(
                    self._snapshot_positions(
                        ts,
                        positions,
                        last_prices,
                        mtm,
                    )
                )
                allocation_snapshots.extend(
                    self._snapshot_allocations(
                        ts,
                        positions,
                        last_prices,
                        mtm,
                        active_target_weights,
                    )
                )
            account_snapshot = AccountSnapshot(
                currency=self._currency,
                cash=cash,
                equity=mtm,
                available_margin=calc_available_margin(
                    cash,
                    positions,
                    get_price=lambda symbol, _position: last_prices[symbol],
                    get_cost_model=self._get_cost_model,
                    is_spot=self._is_spot,
                    get_margin=self._get_margin,
                    at=latest_bar_starts,
                ),
            )

            if breached:
                queue_market_exit_all(
                    positions,
                    reason=REASON_DRAWDOWN_BREACH,
                )
                if decided_at is not None:
                    market_exit_origins.update({symbol: decided_at for symbol in positions})
                halted = True
                margin_call_active = False
                logger.warning(
                    "Backtest account %s halted at %s: drawdown %.2f%% breached "
                    "max_drawdown_rate=%.2f%% — market exits queued for next "
                    "observed opens",
                    self._account_id,
                    ts,
                    drawdown * 100,
                    self._risk_policy.max_drawdown_rate * 100,
                )

            # ── Step 2.5: margin call, at the marks the equity point records ──
            if not halted:
                evaluation = evaluate_margin(
                    cash,
                    positions,
                    prices=last_prices,
                    get_cost_model=self._get_cost_model,
                    is_spot=self._is_spot,
                    get_margin=self._get_margin,
                    at=latest_bar_starts,
                    round_up_quantity=self._round_up_quantity,
                    in_margin_call=margin_call_active,
                )
                queued_exits: list[str] = []
                if evaluation.bankrupt:
                    queued_exits = sorted(positions)
                    queue_market_exit_all(positions, reason=REASON_LIQUIDATION)
                    halted = True
                    margin_call_active = False
                    logger.warning(
                        "Backtest account %s is bankrupt at %s: equity %.2f; every position "
                        "is closed and the account halted",
                        self._account_id,
                        ts,
                        evaluation.account.equity,
                    )
                else:
                    if evaluation.reductions:
                        queue_margin_reductions(positions, evaluation.reductions)
                        queued_exits = sorted(evaluation.reductions)
                        logger.info(
                            "Backtest account %s in margin call at %s: equity %.2f below "
                            "maintenance %.2f; reductions queued for %s",
                            self._account_id,
                            ts,
                            evaluation.account.equity,
                            evaluation.account.maintenance_margin,
                            queued_exits,
                        )
                    if evaluation.in_margin_call and not margin_call_active:
                        # A whole-book target or residual stays: in call it
                        # executes only its reductions.
                        pending_envelopes, refusals = _refuse_envelope_entries(
                            ts, pending_envelopes, primary_symbol=primary_symbol
                        )
                        runtime_events.extend(refusals)
                    margin_call_active = evaluation.in_margin_call
                if queued_exits and decided_at is not None:
                    market_exit_origins.update(dict.fromkeys(queued_exits, decided_at))
                if evaluation.bankrupt or evaluation.reductions:
                    runtime_events.append(
                        RuntimeEvent(
                            ts=ts,
                            event_type="margin_call",
                            detail=margin_call_detail(evaluation),
                        )
                    )

            market_data_view = (
                market_data_replay.commit_primary(primary_event)
                if market_data_replay is not None
                else None
            )
            strategy_bars = bars
            # Halted, sim neither evaluates a per-symbol feature_fn nor records
            # a signal; its batch callback is still evaluated.
            if computes_features and not (halted and self._feature_fn is not None):
                if market_data_view is None or decided_at is None:
                    raise RuntimeError("features require a committed market-data frontier")
                market_data_view = market_data_view._with_history_limit(self._batch_history_limit)
                feature_batch = FeatureBatch(
                    event_ts=ts.to_pydatetime(),
                    as_of=decided_at.to_pydatetime(),
                    primary_subscriptions=self._primary_subscriptions,
                    active_primary_subscriptions=(
                        market_data_replay.active_primary_subscriptions(bar_ts_by_symbol)
                        if market_data_replay is not None
                        else ()
                    ),
                    market_data=market_data_view,
                )
                featured = (
                    _evaluate_symbol_features(self._feature_fn, feature_batch)
                    if self._feature_fn is not None
                    else evaluate_batch_features(self._batch_feature_fn, feature_batch)
                )
                evaluated_bars: dict[str, dict[str, float]] = {}
                for subscription in feature_batch.active_primary_subscriptions:
                    frame = featured[subscription]
                    bar = (
                        frame.iloc[-1].drop(labels=[AVAILABLE_AT_COLUMN], errors="ignore").to_dict()
                    )
                    price = float(bar.get("close", float("nan")))
                    if not np.isfinite(price) or price <= 0:
                        raise ValueError(
                            f"{subscription.symbol} feature output has invalid close "
                            f"at {ts}: {price}"
                        )
                    evaluated_bars[subscription.symbol] = bar
                    if not halted and (signal := _signal_row(bar)) is not None:
                        signal_rows.append((subscription.symbol, frame.index[-1], signal))
                strategy_bars = evaluated_bars
                if not context_view:
                    market_data_view = None
            if rolled_contracts:
                strategy_bars = {
                    symbol: (
                        {name: value for name, value in bar.items() if name not in ROLL_COLUMNS}
                        if symbol in rolled_contracts
                        else bar
                    )
                    for symbol, bar in strategy_bars.items()
                }

            # ── Step 3: strategy decision (becomes eligible on a later bar) ──
            calls: list[_StrategyCall] = []
            if triggers is None:
                calls.append(
                    _StrategyCall(
                        ts=ts,
                        bars=strategy_bars,
                        decision_at=decided_at if context_decision_at else None,
                        fills_from=decided_at,
                        cancel_at=None,
                    )
                )
            else:
                # The decision times after this event and no later than the
                # next one: their decision bar is this event's, or had no
                # trades. After the last event, those that read it.
                following = (
                    events[event_position + 1].key if event_position + 1 < len(events) else None
                )
                while trigger_position < len(triggers) and (
                    triggers[trigger_position].at <= following
                    if following is not None
                    else triggers[trigger_position].bar_start <= ts
                ):
                    trigger = triggers[trigger_position]
                    trigger_position += 1
                    calls.append(
                        _StrategyCall(
                            ts=trigger.bar_start,
                            bars=strategy_bars if trigger.bar_start == ts else {},
                            decision_at=trigger.at,
                            fills_from=(
                                trigger.at if decided_at is None else max(trigger.at, decided_at)
                            ),
                            cancel_at=trigger.session_close,
                        )
                    )
            if halted:
                if pending_rebalance is not None:
                    runtime_events.extend(
                        _superseded_rebalance_events(
                            ts, pending_rebalance, reason="rebalance_cancelled_by_halt"
                        )
                    )
                pending_envelopes = []
                pending_rebalance = None
                calls = []
            for call in calls:
                if call.cancel_at is not None and call.decision_at is not None:
                    # Several decision times can fall in one gap of the data;
                    # an earlier one whose session has closed by this one is
                    # cancelled before this decision is made.
                    pending_envelopes, cancelled = _cancel_decisions_past_session(
                        pending_envelopes, call.decision_at
                    )
                    runtime_events.extend(cancelled)
                context_bars = call.bars
                ctx = Context(
                    ts=call.ts,
                    symbol=primary_symbol,
                    symbols=self._symbols,
                    bar=context_bars.get(primary_symbol, {}),
                    bars=context_bars,
                    positions=position_view,
                    account_id=self._account_id,
                    account=account_snapshot,
                    period_index=decision_index,
                    decision_at=(
                        call.decision_at.to_pydatetime() if call.decision_at is not None else None
                    ),
                    market_data=market_data_view,
                    exit_before_roll=roll_guard.exit_before_roll(bar_ts_by_symbol),
                )
                new_decision = self._strategy.on_bar(ctx)
                if self._events_by_availability:
                    refuse_cross_grid_legs(
                        new_decision, context_bars, positions, ts, primary_symbol=primary_symbol
                    )
                validate_strategy_decision(
                    new_decision,
                    universe,
                    primary_symbol=primary_symbol,
                    bars=context_bars,
                    positions=positions,
                    broker_for=(self._config.broker_for if self._config is not None else None),
                    can_short=self._can_short,
                )
                new_decision = self._without_halted_account(new_decision, halted)
                if margin_call_active and new_decision:
                    new_decision, refusals = refuse_entries_in_margin_call(
                        ts, new_decision, primary_symbol=primary_symbol
                    )
                    runtime_events.extend(refusals)
                require_resting_sessions(
                    new_decision,
                    primary_symbol=primary_symbol,
                    calendar_id_of=self._calendar_ids.get,
                    timeframe=self._timeframe,
                )
                if pending_rebalance is not None:
                    if isinstance(new_decision, PortfolioWeights):
                        runtime_events.extend(_superseded_rebalance_events(ts, pending_rebalance))
                        pending_rebalance = None
                        unavailable_rebalance_symbols = ()
                    elif new_decision:
                        raise ValueError(
                            "cannot emit OrderIntents while a PortfolioWeights "
                            "rebalance is deferred"
                        )
                pending_decision = _enveloped_decision(pending_envelopes)
                if isinstance(pending_decision, PortfolioWeights) and isinstance(
                    new_decision, PortfolioWeights
                ):
                    runtime_events.append(
                        RuntimeEvent(
                            ts=ts,
                            event_type="decision_skipped",
                            detail={"reason": "rebalance_superseded"},
                        )
                    )
                if new_decision:
                    pending_envelopes, replaced_symbols = _replace_resting_intents(
                        pending_envelopes,
                        new_decision,
                        primary_symbol=primary_symbol,
                    )
                    runtime_events.extend(
                        RuntimeEvent(
                            ts=ts.to_pydatetime(),
                            event_type="decision_skipped",
                            symbol=symbol,
                            detail={"reason": "resting_order_replaced"},
                        )
                        for symbol in replaced_symbols
                    )
                pending_envelopes = _merge_enveloped_decision(
                    pending_envelopes,
                    new_decision,
                    decision_at=call.fills_from,
                    primary_symbol=primary_symbol,
                    cancel_at=call.cancel_at,
                )
                decision_index += 1

            for each in step_bars:
                self._increment_periods_held(positions, each)

        pending_decision = _enveloped_decision(pending_envelopes)
        if (
            isinstance(pending_decision, PortfolioWeights) or pending_rebalance is not None
        ) and rebalance_delay_bars:
            raise ValueError(
                "backtest ended before deferred PortfolioWeights could execute; "
                f"still blocked on {list(unavailable_rebalance_symbols)}"
            )
        # WHY: the final intent is discarded because there is no T+1 bar to fill it.
        if pending_decision:
            logger.warning(
                "Discarding unresolved end-of-run strategy decision: %r", pending_decision
            )
        # A margin-call reduction still queued is not an error: the
        # end-of-run close below takes that position with the rest.
        unresolved_risk_exits = sorted(
            symbol
            for symbol, position in positions.items()
            if position.pending_market_exit_reason not in (None, REASON_LIQUIDATION)
        )
        if unresolved_risk_exits:
            raise ValueError(
                "cannot execute queued risk exits without a subsequent tradable bar: "
                f"{unresolved_risk_exits}"
            )
        # Force-close all open positions at the end of the run
        if events:
            last_ts = events[-1].key
            # On one grid every position closes on the last event's bar, and a
            # symbol without one stays open. Off one grid the symbols' last
            # bars complete at different times, so each position closes on its
            # own last bar, which the run has already seen.
            if self._events_by_availability:
                last_bar_ts = (
                    self._data.index.to_frame(index=False)
                    .groupby("symbol")["datetime"]
                    .max()
                    .to_dict()
                )
                close_groups = [
                    (close_ts, [symbol for symbol in positions if last_bar_ts[symbol] == close_ts])
                    for close_ts in sorted({last_bar_ts[symbol] for symbol in positions})
                ]
            else:
                ((close_ts, _),) = events[-1].steps
                close_groups = [(close_ts, None)]
            for close_ts, close_symbols in close_groups:
                closing = (
                    positions
                    if close_symbols is None
                    else {symbol: positions[symbol] for symbol in close_symbols}
                )
                used_bar_quantity = self._filled_quantities(
                    event for event in all_events if event.ts == close_ts
                )
                close_result = liquidate_all(
                    closing,
                    all_bars[close_ts],
                    close_ts,
                    get_cost_model=self._get_cost_model,
                    is_spot=self._is_spot,
                    get_margin=self._get_margin,
                    reason=REASON_FORCE_CLOSE,
                    max_bar_volume_participation_rate=self._max_bar_volume_participation_rate,
                    max_adv_participation_rate=self._max_adv_participation_rate,
                    get_lagged_adv=lambda symbol, at=close_ts: all_lagged_adv.get(at, {}).get(
                        symbol
                    ),
                    used_bar_quantity_by_symbol=used_bar_quantity,
                    used_adv_quantity_by_symbol=used_adv_quantity_by_symbol,
                    get_executable_quantity=self._get_executable_quantity,
                    round_up_quantity=self._round_up_quantity,
                )
                for symbol in close_symbols or ():
                    if symbol not in closing:
                        del positions[symbol]
                name_bar_contracts(
                    close_result,
                    {
                        symbol: by_bar[close_ts]
                        for symbol, by_bar in rolled_contracts.items()
                        if close_ts in by_bar
                    },
                )
                trades.extend(close_result.trades)
                all_events.extend(close_result.events)
                cash += close_result.cash_delta
                # WHY: the last bar's liquidity budget can be too small to absorb a
                # position, and there is no later bar to retry on. Report what is
                # left rather than discarding the whole run — the residual is
                # carried into the terminal marks below, so equity stays honest.
                runtime_events.extend(close_result.runtime_events)
            # WHY: forced liquidation happens after the bar snapshot. Replace
            # that point so the curve, metrics, and final account cash reconcile
            # without creating a duplicate timestamp.
            terminal_equity, _ = self._calc_equity_snapshot(cash, positions, last_prices)
            if equity_curve:
                equity_curve[-1] = EquitySnapshot(ts=last_ts, equity=terminal_equity)
            terminal_events = all_events[event_start_index:]
            portfolio_snapshots[-1] = self._snapshot_portfolio(
                last_ts,
                positions,
                last_prices,
                terminal_equity,
                (
                    sum(event.notional for event in terminal_events) / terminal_equity
                    if terminal_equity > EPSILON
                    else 0.0
                ),
                exposed=portfolio_snapshots[-1].exposed,
            )
            if self._record_position_snapshots:
                position_snapshots = [
                    snapshot for snapshot in position_snapshots if snapshot.ts != last_ts
                ]
                position_snapshots.extend(
                    self._snapshot_positions(last_ts, positions, last_prices, terminal_equity)
                )
                allocation_snapshots = [
                    snapshot for snapshot in allocation_snapshots if snapshot.ts != last_ts
                ]
                allocation_snapshots.extend(
                    self._snapshot_allocations(
                        last_ts,
                        positions,
                        last_prices,
                        terminal_equity,
                        active_target_weights,
                    )
                )

        execution_facts = self._execution_facts(all_events, unborrowed_short_bars)
        self._result = BacktestResult(
            trades=trades,
            position_events=all_events,
            position_snapshots=position_snapshots,
            allocation_snapshots=allocation_snapshots,
            financing_cash_flows=financing_cash_flows,
            runtime_events=coalesce_runtime_events(runtime_events),
            execution_facts=execution_facts,
            account=AccountBacktestResult(
                account_id=self._account_id,
                currency=self._currency,
                equity_curve=tuple(equity_curve),
                portfolio_snapshots=tuple(portfolio_snapshots),
                initial_cash=self._initial_cash,
                # Terminal liquidation can leave an unfilled residual position.
                # Account equity must include its final valuation mark, as the
                # equity curve and metrics already do.
                final_equity=equity_curve[-1].equity,
                exposed_periods=exposed_periods,
            ),
        )
        return self._result

    def build_output(self) -> BacktestOutput:
        """Compute metrics + build canonical output in one call.

        All metadata is auto-derived from the engine state:
        - run_id: generated in run()
        - started_at/ended_at: from self._timeline; with config.start,
          started_at is the first bar the run trades on
        - symbol: from self._symbols[0]
        - strategy_name: from type(strategy).__name__
        - timeframe: inferred from data index

        Raises RuntimeError if called before run().
        """
        from librae.backtest.schema import (
            AccountPerformance,
            BacktestOutput,
            RunMetadata,
        )
        from librae.core.metrics import closed_trades, compute_all

        if self._result is None:
            raise RuntimeError("Call run() before build_output()")

        result = self._result
        run_id = self._run_id

        timeline = self._timeline
        first = timeline[0] if self._trading_start is None else self._trading_start
        started_at = first.to_pydatetime() if hasattr(first, "to_pydatetime") else first
        ended_at = (
            timeline[-1].to_pydatetime() if hasattr(timeline[-1], "to_pydatetime") else timeline[-1]
        )
        timeframe = self._timeframe

        account = result.account
        event_records = self._build_event_records(result, run_id)
        financing_cash_flow_records = self._build_financing_cash_flow_records(result)
        metrics = compute_all(
            equity_values=[snapshot.equity for snapshot in account.equity_curve],
            timestamps=[snapshot.ts for snapshot in account.equity_curve],
            # The stored events are what a refresh reads back, so the summary
            # is built from the same rows the database will hold.
            trades=closed_trades(
                pd.DataFrame(event_records),
                pd.DataFrame(financing_cash_flow_records),
            ),
            total_periods=len(account.equity_curve),
            exposed_periods=account.exposed_periods,
            turnover_values=[snapshot.turnover for snapshot in account.portfolio_snapshots],
            gross_exposure_values=[
                snapshot.gross_exposure for snapshot in account.portfolio_snapshots
            ],
            net_exposure_values=[snapshot.net_exposure for snapshot in account.portfolio_snapshots],
            concentration_values=[
                snapshot.concentration for snapshot in account.portfolio_snapshots
            ],
        )
        account_output = AccountPerformance(
            account_id=account.account_id,
            currency=account.currency,
            initial_cash=account.initial_cash,
            final_equity=account.final_equity,
            net_pnl=account.final_equity - account.initial_cash,
            equity_curve=tuple(
                self._enrich_equity_curve(
                    account.equity_curve,
                    account.portfolio_snapshots,
                )
            ),
            metrics=metrics,
        )
        self._metrics = metrics

        run_metadata = RunMetadata(
            run_id=run_id,
            strategy_name=self._strategy_name,
            symbols=tuple(self._symbols),
            timeframe=timeframe,
            data_source=self._data_source,
            started_at=started_at,
            ended_at=ended_at,
            run_at=datetime.now(tz=UTC),
            session_mode=self._session_mode,
            primary_subscriptions=self._primary_subscriptions,
            auxiliary_subscriptions=self._auxiliary_subscriptions,
        )

        position_snapshot_points = self._build_position_snapshot_records(result)
        allocation_snapshot_points = self._build_allocation_snapshot_records(result)

        return BacktestOutput(
            run_metadata=run_metadata,
            account=account_output,
            position_events=tuple(event_records),
            position_snapshots=tuple(position_snapshot_points),
            allocation_snapshots=tuple(allocation_snapshot_points),
            financing_cash_flows=tuple(financing_cash_flow_records),
            runtime_events=tuple(result.runtime_events),
            execution_facts=result.execution_facts,
        )

    def _execution_facts(
        self, events: Sequence[PositionEvent], unborrowed_short_bars: int
    ) -> ExecutionFacts:
        """Count the run's execution facts and log them once, as a warning when any is non-zero."""
        traded = sum(abs(event.notional) for event in events)
        defaulted_notional: dict[str, float] = {}
        for event in events:
            if self._market_default_cost_fields[event.symbol]:
                defaulted_notional[event.symbol] = defaulted_notional.get(event.symbol, 0.0) + abs(
                    event.notional
                )
        facts = ExecutionFacts(
            # A non-finite notional stays visible as NaN rather than reading as no trades.
            default_cost_share=(None if traded == 0 else sum(defaulted_notional.values()) / traded),
            unborrowed_short_bars=unborrowed_short_bars,
        )
        line = (
            f"default_cost_share={facts.default_cost_share} "
            f"unborrowed_short_bars={facts.unborrowed_short_bars}"
        )
        if not facts.default_cost_share and not facts.unborrowed_short_bars:
            logger.info("Execution facts for %s: %s", self._run_id, line)
            return facts
        defaulted_fields = {
            symbol: sorted(self._market_default_cost_fields[symbol])
            for symbol in sorted(defaulted_notional)
        }
        logger.warning(
            "Execution facts for %s: %s; non-zero facts rest on assumptions%s",
            self._run_id,
            line,
            f" (market-default cost fields: {defaulted_fields})" if defaulted_fields else "",
        )
        return facts

    @property
    def metrics(self) -> StrategyMetrics:
        if self._metrics is None:
            raise RuntimeError("Call build_output() before accessing metrics")
        return self._metrics

    def _build_event_records(
        self,
        result: BacktestResult,
        run_id: str,
    ) -> list[PositionEventRecord]:
        """Map PositionEvent -> PositionEventRecord."""
        from librae.backtest.schema import PositionEventRecord

        return [
            PositionEventRecord(
                event_id=make_event_id(run_id, i),
                ts=e.ts,
                account_id=self._account_id,
                currency=self._currency,
                symbol=e.symbol,
                side=e.side,
                event_type=e.event_type,
                fill_quantity=float(e.fill_quantity),
                price=float(e.price),
                entry_price=float(e.entry_price),
                remaining_quantity=float(e.remaining_quantity),
                notional=float(e.notional),
                commission=float(e.commission),
                slippage=float(e.slippage),
                tax=float(e.tax),
                entry_commission=(
                    float(e.entry_commission) if e.entry_commission is not None else None
                ),
                entry_slippage=(float(e.entry_slippage) if e.entry_slippage is not None else None),
                entry_tax=float(e.entry_tax) if e.entry_tax is not None else None,
                realized_pnl=float(e.realized_pnl) if e.realized_pnl is not None else None,
                net_return=float(e.net_return) if e.net_return is not None else None,
                entry_at=e.entry_at,
                periods_held=e.periods_held,
                reason=e.reason,
                group_id=e.group_id,
                time_in_force=e.time_in_force,
                initial_margin=(float(e.initial_margin) if e.initial_margin is not None else None),
                leverage=float(e.leverage) if e.leverage is not None else None,
                cash_flow=float(e.cash_flow) if e.cash_flow is not None else None,
                contract=e.contract,
            )
            for i, e in enumerate(result.position_events)
        ]

    def _build_position_snapshot_records(
        self,
        result: BacktestResult,
    ) -> list[PositionSnapshotPoint]:
        """Map raw engine position snapshots to the canonical output schema."""
        from librae.backtest.schema import PositionSnapshotPoint

        return [
            PositionSnapshotPoint(
                ts=snapshot.ts,
                account_id=self._account_id,
                currency=self._currency,
                symbol=snapshot.symbol,
                side=snapshot.side,
                quantity=float(snapshot.quantity),
                price=float(snapshot.price),
                market_value=float(snapshot.market_value),
                realized_weight=float(snapshot.realized_weight),
            )
            for snapshot in result.position_snapshots
        ]

    def _build_allocation_snapshot_records(
        self,
        result: BacktestResult,
    ) -> list[AllocationSnapshotPoint]:
        """Map target-versus-achieved allocation facts to output schema."""
        from librae.backtest.schema import AllocationSnapshotPoint

        return [
            AllocationSnapshotPoint(
                ts=snapshot.ts,
                account_id=self._account_id,
                currency=self._currency,
                symbol=snapshot.symbol,
                target_weight=snapshot.target_weight,
                realized_weight=float(snapshot.realized_weight),
                weight_drift=snapshot.weight_drift,
            )
            for snapshot in result.allocation_snapshots
        ]

    def _build_financing_cash_flow_records(
        self,
        result: BacktestResult,
    ) -> list[FinancingCashFlowRecord]:
        """Map financing cash flows to the canonical output schema."""
        from librae.backtest.schema import FinancingCashFlowRecord

        return [
            FinancingCashFlowRecord(
                ts=cash_flow.ts,
                account_id=self._account_id,
                currency=self._currency,
                symbol=cash_flow.symbol,
                kind=cash_flow.kind,
                side=cash_flow.side,
                quantity=cash_flow.quantity,
                mark_price=cash_flow.mark_price,
                multiplier=cash_flow.multiplier,
                rate=cash_flow.rate,
                cash_flow=cash_flow.cash_flow,
                group_id=cash_flow.group_id,
                entry_at=cash_flow.entry_at,
            )
            for cash_flow in result.financing_cash_flows
        ]

    @staticmethod
    def _enrich_equity_curve(
        equity_curve: Sequence[EquitySnapshot],
        portfolio_snapshots: Sequence[PortfolioSnapshot],
    ) -> list[EquityCurvePoint]:
        """Build EquityCurvePoints with drawdown and period return."""
        from librae.backtest.schema import EquityCurvePoint

        equity_points: list[EquityCurvePoint] = []
        peak = 0.0
        prev_eq: float | None = None
        for i, snap in enumerate(equity_curve):
            portfolio = portfolio_snapshots[i]
            eq = snap.equity
            peak = max(peak, eq)
            drawdown = (eq - peak) / peak if peak > 0 else 0.0
            # The first point has no earlier equity to compare with, so it has no return.
            period_return = (
                None if prev_eq is None else (eq / prev_eq - 1.0 if prev_eq > 0 else 0.0)
            )
            prev_eq = eq

            equity_points.append(
                EquityCurvePoint(
                    ts=snap.ts,
                    equity=float(eq),
                    period_return=None if period_return is None else float(period_return),
                    drawdown=float(drawdown),
                    gross_exposure=float(portfolio.gross_exposure),
                    net_exposure=float(portfolio.net_exposure),
                    concentration=float(portfolio.concentration),
                    turnover=float(portfolio.turnover),
                    exposed=portfolio.exposed,
                )
            )
        return equity_points

    def _precompute_bars(self) -> dict[pd.Timestamp, dict[str, dict[str, float]]]:
        """Pre-convert all cross-sections to dicts once.

        Eliminates per-bar DataFrame.to_dict() calls in the hot loop.
        Trades O(N_bars) memory for O(1) per-bar lookup.

        A single ``to_dict(orient="index")`` over the whole frame, not
        ``groupby(level="datetime")`` + per-group ``to_dict`` — pandas
        groupby iteration has real per-group construction overhead that
        dominates when there are many small groups (one row per group for
        a single-symbol backtest, which is the common case). Verified
        ~1770x faster on a 97,633-row single-symbol M5 frame (groupby
        ~490 rows/sec vs this ~869k rows/sec), same output.
        """
        result: dict[pd.Timestamp, dict[str, dict[str, float]]] = {}
        # Row timing/identity facts are audit metadata, not numeric market
        # fields. They must never leak into executor bars or ``Context``.
        # The contract name feeds only the roll guard.
        market_values = self._data.drop(
            columns=[AVAILABLE_AT_COLUMN, CONTRACT_COLUMN], errors="ignore"
        )
        raw = market_values.to_dict(orient="index")
        for (sym, ts), row in raw.items():
            result.setdefault(ts, {})[sym] = row
        symbol_rank = {symbol: rank for rank, symbol in enumerate(self._symbols)}
        ordered: dict[pd.Timestamp, dict[str, dict[str, float]]] = {}
        for ts, bars in result.items():
            try:
                present_symbols = sorted(bars, key=symbol_rank.__getitem__)
            except KeyError as exc:  # guarded by the constructor's exact-cover validation
                raise ValueError(
                    f"bar symbol {exc.args[0]!r} is outside the resolved backtest universe"
                ) from exc
            ordered[ts] = {symbol: bars[symbol] for symbol in present_symbols}
        return ordered

    def _precompute_lagged_adv(self) -> dict[pd.Timestamp, dict[str, float]]:
        """Precompute point-in-time ADV from completed trading sessions."""
        lookback = self._adv_lookback_sessions
        if lookback is None:
            return {}

        result: dict[pd.Timestamp, dict[str, float]] = {}
        for symbol, symbol_data in self._data.groupby(level="symbol", sort=False):
            volume = symbol_data["volume"].droplevel("symbol")
            labels = None
            if self._timeframe != "D1":
                calendar_id = self._calendar_ids[symbol]
                if calendar_id is None:  # guarded at run() boundary
                    raise RuntimeError(f"missing calendar_id for {symbol}")
                labels = session_labels(pd.DatetimeIndex(volume.index), calendar_id)
            lagged = calculate_lagged_adv(
                volume,
                lookback,
                session_labels=labels,
            )
            for ts, value in lagged.dropna().items():
                result.setdefault(ts, {})[symbol] = float(value)
        return result

    def _session_of(self, symbol: str, ts: pd.Timestamp) -> object:
        return resting_session_of(
            symbol,
            ts,
            calendar_id=self._calendar_ids.get(symbol),
            timeframe=self._timeframe,
        )

    def _rolled_contracts(
        self, contracts: dict[str, dict[pd.Timestamp, str]], timeframe: str
    ) -> dict[str, dict[pd.Timestamp, str]]:
        """Take each rolled symbol's contracts out of ``contracts``, checked against its schedule.

        A rolled symbol is not under the roll guard: it rolls. Its bars must
        name their contracts on its product's schedule, with the expiring
        contract's open on each switch bar, or the run is refused before its
        first bar.
        """
        from librae.config.symbols import refuse_roll_on_long_bars

        rolled = sorted(symbol for symbol, info in self._instruments.items() if info.roll)
        refuse_roll_on_long_bars(rolled, timeframe)
        result: dict[str, dict[pd.Timestamp, str]] = {}
        for symbol in rolled:
            if symbol not in contracts:
                raise ValueError(
                    f"{symbol!r} rolls (instrument_overrides roll), but its bars do not name "
                    f"their contract; add {CONTRACT_COLUMN!r} and the expiring contract's open "
                    "on each switch bar, as splice_contract_bars builds them"
                )
            product = self._instruments[symbol].product
            assert product is not None  # validated with the roll key
            try:
                validate_rolled_bars(self._data.xs(symbol, level="symbol"), product)
            except ValueError as exc:
                raise ValueError(f"{symbol!r} rolls, but {exc}") from exc
            result[symbol] = contracts.pop(symbol)
        return result

    def _alias_rule_session_labels(
        self, contracts: Mapping[str, object]
    ) -> dict[str, dict[pd.Timestamp, date]]:
        """Session label of every bar of each continuous alias that rolls by
        the TAIFEX alias rule.

        That rule describes the venue's own alias, so it holds only for a
        registered TAIFEX alias whose bars come from its registered
        data_source. Any other continuous series must name each bar's
        contract: a guessed roll would book the gap between contracts as PnL.
        """
        from librae.config.symbols import load_symbol_registry

        registry = load_symbol_registry()
        sources = {item.symbol: item.data_source for item in self._primary_subscriptions}
        result: dict[str, dict[pd.Timestamp, date]] = {}
        for symbol, symbol_data in self._data.groupby(level="symbol", sort=False):
            if (
                not self._instruments[symbol].continuous_alias
                or symbol in contracts
                or self._instruments[symbol].roll
            ):
                continue
            registered = registry.get(symbol)
            source = sources.get(symbol, self._data_source)
            if (
                registered is None
                or not registered.continuous_alias
                or registered.calendar_id != TAIFEX_INDEX_CALENDAR
                or self._calendar_ids.get(symbol) != TAIFEX_INDEX_CALENDAR
                or source != registered.data_source
            ):
                raise ValueError(
                    f"{symbol!r} is a continuous series (continuous_alias=True) read from "
                    f"data_source={source!r}, and its bars do not name their contract, so "
                    "a backtest cannot tell where it rolls; add a "
                    f"{CONTRACT_COLUMN!r} column naming the contract each bar is priced on "
                    "(for example 'TX202611'). Only a registered TAIFEX alias read from its "
                    "registered data_source rolls by the venue's rule without one."
                )
            timestamps = pd.DatetimeIndex(symbol_data.index.get_level_values("datetime"))
            labels = session_labels(timestamps, TAIFEX_INDEX_CALENDAR)
            result[symbol] = dict(zip(timestamps, labels, strict=True))
        return result

    def _precompute_session_labels(self) -> dict[pd.Timestamp, dict[str, object]]:
        """Map every bar to its instrument session for cumulative ADV usage."""
        if self._adv_lookback_sessions is None:
            return {}

        result: dict[pd.Timestamp, dict[str, object]] = {}
        for symbol, symbol_data in self._data.groupby(level="symbol", sort=False):
            timestamps = pd.DatetimeIndex(symbol_data.index.get_level_values("datetime"))
            if self._timeframe == "D1":
                labels: Iterable[object] = timestamps
            else:
                calendar_id = self._calendar_ids[symbol]
                if calendar_id is None:  # guarded at run() boundary
                    raise RuntimeError(f"missing calendar_id for {symbol}")
                labels = session_labels(timestamps, calendar_id)
            for timestamp, label in zip(timestamps, labels, strict=True):
                result.setdefault(timestamp, {})[symbol] = label
        return result

    @staticmethod
    def _increment_periods_held(
        positions: dict[str, PositionState],
        bars: dict[str, dict[str, float]],
    ) -> None:
        """Advance holding age only when that position has a market bar."""
        for symbol, position in positions.items():
            if symbol in bars:
                position.periods_held += 1

    def _calc_equity_snapshot(
        self,
        cash: float,
        positions: dict[str, PositionState],
        last_prices: dict[str, float],
    ) -> tuple[float, dict[str, Position]]:
        """Compute portfolio MTM from the latest point-in-time marks."""

        def _price(sym: str, _position: PositionState) -> float:
            try:
                return last_prices[sym]
            except KeyError as exc:
                raise RuntimeError(
                    f"no point-in-time mark available for open position {sym}"
                ) from exc

        return calc_equity(
            cash,
            positions,
            get_price=_price,
            get_cost_model=self._get_cost_model,
            is_spot=self._is_spot,
        )

    def _snapshot_positions(
        self,
        ts: datetime,
        positions: dict[str, PositionState],
        last_prices: dict[str, float],
        equity: float,
    ) -> list[PositionSnapshot]:
        """Build deterministic end-of-bar position and realized-weight facts."""
        snapshots: list[PositionSnapshot] = []
        signed_notionals = calculate_signed_position_notionals(
            positions,
            prices=last_prices,
            get_cost_model=self._get_cost_model,
        )
        realized_weights = calculate_position_weights(
            positions,
            equity,
            prices=last_prices,
            get_cost_model=self._get_cost_model,
        )
        for symbol in sorted(positions):
            position = positions[symbol]
            price = last_prices[symbol]
            snapshots.append(
                PositionSnapshot(
                    ts=ts,
                    symbol=symbol,
                    side=position.side,
                    quantity=position.quantity,
                    price=price,
                    market_value=signed_notionals[symbol],
                    realized_weight=realized_weights[symbol],
                )
            )
        return snapshots

    def _realized_weights(
        self,
        positions: dict[str, PositionState],
        last_prices: dict[str, float],
        equity: float,
    ) -> dict[str, float]:
        return calculate_position_weights(
            positions,
            equity,
            prices=last_prices,
            get_cost_model=self._get_cost_model,
        )

    def _snapshot_allocations(
        self,
        ts: datetime,
        positions: dict[str, PositionState],
        last_prices: dict[str, float],
        equity: float,
        target_weights: dict[str, float] | None,
    ) -> list[AllocationSnapshot]:
        """Record every configured symbol, including unfilled targets."""
        realized_weights = self._realized_weights(positions, last_prices, equity)
        snapshots = []
        for symbol in sorted(self._symbols):
            target_weight = target_weights.get(symbol, 0.0) if target_weights is not None else None
            realized_weight = realized_weights.get(symbol, 0.0)
            snapshots.append(
                AllocationSnapshot(
                    ts=ts,
                    symbol=symbol,
                    target_weight=target_weight,
                    realized_weight=realized_weight,
                    weight_drift=(
                        realized_weight - target_weight if target_weight is not None else None
                    ),
                )
            )
        return snapshots

    def _snapshot_portfolio(
        self,
        ts: datetime,
        positions: dict[str, PositionState],
        last_prices: dict[str, float],
        equity: float,
        turnover: float,
        *,
        exposed: bool | None = None,
    ) -> PortfolioSnapshot:
        """Compute end-of-event exposure ratios from signed market values."""
        realized_weights = self._realized_weights(positions, last_prices, equity)
        return PortfolioSnapshot(
            ts=ts,
            gross_exposure=sum(abs(weight) for weight in realized_weights.values()),
            net_exposure=sum(realized_weights.values()),
            concentration=max((abs(weight) for weight in realized_weights.values()), default=0.0),
            turnover=turnover,
            exposed=bool(positions) if exposed is None else exposed,
        )

    @staticmethod
    def _filled_quantities(events: Iterable[PositionEvent]) -> dict[str, float]:
        """Aggregate quantity already matched per symbol in one data event."""
        quantities: dict[str, float] = {}
        for event in events:
            quantities[event.symbol] = quantities.get(event.symbol, 0.0) + event.fill_quantity
        return quantities
