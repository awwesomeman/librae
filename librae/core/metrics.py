"""Period-return performance metrics and trade/signal outcome analysis.

Core metrics are computed with NumPy so backtests do not require reporting
packages. This module owns computation only (returns primitive sequences and
DataFrames) — charting and reporting on top of it are caller-owned; see
`examples/trade_report.py`.

Performance summaries preserve the observation frequency supplied by the
caller. Annualization, resampling, grouping, and reference alignment remain
reporting or research policies.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from numbers import Real
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from librae.backtest.schema import PositionEventRecord, StrategyMetrics

from librae.core import EPSILON
from librae.core.market_data import CONTRACT_COLUMN
from librae.core.rolled_series import contract_end

logger = logging.getLogger(__name__)

PERCENTAGE_POINTS_PER_FRACTION = 100.0

SignalDirection = Literal["long", "short"]
SignalPriceColumn = Literal["open", "high", "low", "close"]
LifecycleStatus = Literal["complete", "incomplete"]
SummaryMetric = Literal[
    "total_return",
    "mean_period_return",
    "period_volatility",
    "period_downside_deviation",
    "period_sharpe",
    "period_sortino",
    "max_drawdown",
    "positive_period_rate",
]
SeriesMetric = Literal[
    "period_return",
    "wealth_index",
    "cumulative_return",
    "drawdown",
]

_AVAILABLE_SUMMARY_METRICS: tuple[SummaryMetric, ...] = (
    "total_return",
    "mean_period_return",
    "period_volatility",
    "period_downside_deviation",
    "period_sharpe",
    "period_sortino",
    "max_drawdown",
    "positive_period_rate",
)
_AVAILABLE_SERIES_METRICS: tuple[SeriesMetric, ...] = (
    "period_return",
    "wealth_index",
    "cumulative_return",
    "drawdown",
)
DEFAULT_SUMMARY_METRICS: tuple[SummaryMetric, ...] = _AVAILABLE_SUMMARY_METRICS
DEFAULT_SERIES_METRICS: tuple[SeriesMetric, ...] = _AVAILABLE_SERIES_METRICS


def _validated_period_returns(period_returns: pd.DataFrame) -> pd.DataFrame:
    """Return a strict float64 period-return frame without changing alignment."""
    if not isinstance(period_returns, pd.DataFrame):
        raise TypeError("period_returns must be a pandas DataFrame")
    if period_returns.empty:
        raise ValueError("period_returns must contain at least one row and one column")
    if not isinstance(period_returns.index, pd.DatetimeIndex):
        raise ValueError("period_returns must have a DatetimeIndex")
    if period_returns.index.tz is None:
        raise ValueError("period_returns index must be timezone-aware")
    if not period_returns.index.is_unique:
        raise ValueError("period_returns index must be unique")
    if not period_returns.index.is_monotonic_increasing:
        raise ValueError("period_returns index must be sorted")
    if not period_returns.columns.is_unique:
        raise ValueError("period_returns columns must be unique")
    if any(not isinstance(column, str) or not column for column in period_returns.columns):
        raise ValueError("period_returns columns must be non-empty strings")

    try:
        values = period_returns.to_numpy(dtype=np.float64, copy=True)
    except (TypeError, ValueError) as exc:
        raise TypeError("period_returns values must be numeric") from exc
    if not np.isfinite(values).all():
        raise ValueError("period_returns values must be finite")
    if np.any(values <= -1.0):
        raise ValueError("period_returns values must be greater than -1")
    return pd.DataFrame(
        values,
        index=period_returns.index.copy(),
        columns=period_returns.columns.copy(),
    )


def _validated_metrics[Metric: (SummaryMetric, SeriesMetric)](
    metrics: Sequence[Metric],
    *,
    supported: frozenset[str],
) -> tuple[Metric, ...]:
    """Validate a requested metric sequence while preserving caller order."""
    if isinstance(metrics, str):
        raise TypeError("metrics must be a sequence of metric names, not one string")
    selected = tuple(metrics)
    if not selected:
        raise ValueError("metrics must contain at least one metric name")
    if len(selected) != len(set(selected)):
        raise ValueError("metrics must not contain duplicates")
    unsupported = [metric for metric in selected if metric not in supported]
    if unsupported:
        raise ValueError(f"unsupported metrics: {unsupported}")
    return selected


def compute_performance_series(
    period_returns: pd.DataFrame,
    *,
    metrics: Sequence[SeriesMetric] = DEFAULT_SERIES_METRICS,
) -> dict[SeriesMetric, pd.DataFrame]:
    """Compute full-path series without alignment, grouping, or annualization.

    Args:
        period_returns: Already aligned period returns. Rows are timezone-aware
            observations and columns are named strategies or reference curves.
        metrics: Ordered path metrics to return.

    Returns:
        Mapping from metric name to a DataFrame with the input index and
        columns.
    """
    returns = _validated_period_returns(period_returns)
    selected = _validated_metrics(
        metrics,
        supported=frozenset(_AVAILABLE_SERIES_METRICS),
    )
    wealth = (1.0 + returns).cumprod()
    # WHY: Initial capital is a peak even though the input starts at the first
    # return observation, so a first-period loss must produce a drawdown.
    peaks = wealth.cummax().clip(lower=1.0)
    available: dict[SeriesMetric, pd.DataFrame] = {
        "period_return": returns,
        "wealth_index": wealth,
        "cumulative_return": wealth - 1.0,
        "drawdown": wealth / peaks - 1.0,
    }
    return {metric: available[metric].copy() for metric in selected}


def summarize_performance(
    period_returns: pd.DataFrame,
    *,
    metrics: Sequence[SummaryMetric] = DEFAULT_SUMMARY_METRICS,
    period_target_return: float = 0.0,
) -> pd.DataFrame:
    """Summarize aligned period-return columns without annualization.

    Args:
        period_returns: Already aligned period returns. Rows are timezone-aware
            observations and columns are named strategies or reference curves.
        metrics: Ordered scalar metrics to return as the output index.
        period_target_return: Finite scalar target with the same observation
            frequency as ``period_returns``.

    Returns:
        DataFrame indexed by metric name with one column per input series.
        Metrics that are not computable for the sample are ``NaN``.
    """
    if (
        isinstance(period_target_return, bool)
        or not isinstance(period_target_return, Real)
        or not np.isfinite(period_target_return)
    ):
        raise ValueError("period_target_return must be a finite number")
    returns = _validated_period_returns(period_returns)
    selected = _validated_metrics(
        metrics,
        supported=frozenset(_AVAILABLE_SUMMARY_METRICS),
    )
    path = compute_performance_series(
        returns,
        metrics=("wealth_index", "drawdown"),
    )
    excess_returns = returns - float(period_target_return)
    volatility = returns.std(axis="index", ddof=1)
    excess_volatility = excess_returns.std(axis="index", ddof=1)
    downside = excess_returns.clip(upper=0.0)
    downside_deviation = np.sqrt(downside.pow(2).mean(axis="index"))

    available: dict[SummaryMetric, pd.Series] = {
        "total_return": path["wealth_index"].iloc[-1] - 1.0,
        "mean_period_return": returns.mean(axis="index"),
        "period_volatility": volatility,
        "period_downside_deviation": downside_deviation,
        "period_sharpe": excess_returns.mean(axis="index").div(
            excess_volatility.where(excess_volatility > 0.0)
        ),
        "period_sortino": excess_returns.mean(axis="index").div(
            downside_deviation.where(downside_deviation > 0.0)
        ),
        "max_drawdown": path["drawdown"].min(axis="index"),
        "positive_period_rate": returns.gt(0.0).mean(axis="index"),
    }
    return pd.DataFrame(
        [available[metric] for metric in selected],
        index=pd.Index(selected, name="metric"),
        columns=returns.columns,
        dtype=np.float64,
    )


@dataclass(frozen=True)
class _PositionLifecycle:
    """One symbol's ordered position events from flat to flat or end-of-sample."""

    symbol: str
    ordinal: int
    start_sequence: int
    side: SignalDirection
    events: tuple[PositionEventRecord, ...]
    status: LifecycleStatus


@dataclass
class _LifecycleState:
    """Mutable reconstruction state; converted to a frozen lifecycle on completion."""

    ordinal: int
    start_sequence: int
    side: SignalDirection
    quantity: float
    entry_price: float
    events: list[PositionEventRecord]


def solvent_length(equity_values: Sequence[float]) -> int:
    """Number of leading equity points before the first one at or below zero.

    A bankrupt account's curve reaches zero or below; its period returns and
    every statistic built on them stop at the last positive point, since the
    loss through zero is not a return.
    """
    array = np.asarray(equity_values, dtype=np.float64)
    non_positive = np.flatnonzero(array <= 0)
    return int(non_positive[0]) if len(non_positive) else len(array)


def drawdown_from_peak(equity_values: Sequence[float]) -> np.ndarray:
    """``(v - peak) / peak`` of each point against the curve's running peak.

    The first point is the starting peak. Taken on the raw values, so a
    bankrupt account's drawdown passes -1 rather than stopping at its last
    positive point.
    """
    array = np.asarray(equity_values, dtype=np.float64)
    peaks = np.maximum.accumulate(array)
    return (array - peaks) / peaks


_CLOSED_TRADE_COLUMNS = (
    "symbol",
    "side",
    "group_id",
    "entry_at",
    "exit_at",
    "net_pnl",
    "financing",
    "commission",
    "slippage",
    "tax",
    "entry_notional",
    "net_return",
    "periods_held",
)
_EXIT_EVENT_TYPES = ("reduce", "close")
_EXIT_FIELDS = (
    "ts",
    "symbol",
    "side",
    "entry_at",
    "fill_quantity",
    "price",
    "entry_price",
    "notional",
    "realized_pnl",
    "commission",
    "slippage",
    "tax",
    "entry_commission",
    "entry_slippage",
    "entry_tax",
)
_LIFECYCLE_FIELDS = (
    "ts",
    "symbol",
    "entry_at",
    "event_type",
    "fill_quantity",
    "remaining_quantity",
)
_FINANCING_FIELDS = (
    "ts",
    "symbol",
    "kind",
    "side",
    "quantity",
    "mark_price",
    "multiplier",
    "rate",
    "cash_flow",
    "group_id",
    "entry_at",
)


def _require_columns(frame: pd.DataFrame, name: str, columns: Sequence[str]) -> None:
    missing = [column for column in columns if column not in frame.columns]
    if missing:
        raise ValueError(f"{name} is missing columns: {', '.join(missing)}")


def _require_values(rows: pd.DataFrame, what: str, fields: Sequence[str]) -> None:
    missing = [field for field in fields if rows[field].isna().any()]
    if missing:
        raise ValueError(f"{what} missing required fields: {', '.join(missing)}")


def _financing_by_exit(events: pd.DataFrame, financing_cash_flows: pd.DataFrame) -> list[float]:
    """Financing released by each exit, in exit order."""
    from librae.core.executor import REASON_FORCE_CLOSE
    from librae.core.financing import (
        FinancingCashFlow,
        FinancingLifecycleEvent,
        attribute_financing_to_closes,
    )

    _require_columns(events, "position_events", (*_LIFECYCLE_FIELDS, "reason"))
    _require_values(events, "position event", _LIFECYCLE_FIELDS)
    _require_columns(financing_cash_flows, "financing_cash_flows", _FINANCING_FIELDS)
    lifecycle = [
        FinancingLifecycleEvent(
            ts=row.ts,
            symbol=str(row.symbol),
            entry_at=row.entry_at,
            event_type=row.event_type,
            fill_quantity=float(row.fill_quantity),
            remaining_quantity=float(row.remaining_quantity),
            # The end-of-run liquidation runs after the last bar's accrual; its
            # reason is the only trace of that order a stored event keeps.
            after_bar_accrual=row.reason == REASON_FORCE_CLOSE,
        )
        for row in events.itertuples(index=False)
    ]
    flows = [
        FinancingCashFlow(
            ts=row.ts,
            symbol=str(row.symbol),
            side=row.side,
            quantity=float(row.quantity),
            mark_price=float(row.mark_price),
            multiplier=float(row.multiplier),
            rate=float(row.rate),
            cash_flow=float(row.cash_flow),
            group_id=row.group_id if pd.notna(row.group_id) else None,
            entry_at=row.entry_at,
            kind=row.kind,
        )
        for row in financing_cash_flows.itertuples(index=False)
    ]
    return attribute_financing_to_closes(lifecycle, flows)


def closed_trades(
    position_events: pd.DataFrame,
    financing_cash_flows: pd.DataFrame,
    *,
    carried_events: int = 0,
) -> pd.DataFrame:
    """The closed trades ``StrategyMetrics`` counts, one row per trade, in exit order.

    Each ``reduce`` or ``close`` is a trade. It carries the entry and exit
    costs of the quantity it closed, and the financing accrued on that
    quantity as ``attribute_financing_to_closes`` allocates it. Exits sharing a
    non-null ``group_id`` and ``entry_at`` (the legs of one hedge, all of their
    exits) are one trade: their amounts sum, ``exit_at`` and ``periods_held``
    are the last leg's, ``symbol`` joins the legs' symbols with ``" / "``, and
    ``side`` is null unless every leg has the same one. ``group_id`` alone may
    repeat across a run's round trips, so ``entry_at`` scopes the merge.

    Args:
        position_events: One account's position events in the order they
            happened, with ``PositionEventRecord`` field names as columns, e.g.
            ``pd.DataFrame(output.position_events)`` or rows of the
            ``position_events`` table.
        financing_cash_flows: The same account's financing payments, with
            ``FinancingCashFlowRecord`` field names as columns; may be empty.
        carried_events: How many of the first events belong to an earlier run
            that the account's run continues. They tell what the later exits
            closed and the financing it had accrued; their own exits are the
            earlier run's trades, not returned here.

    Returns:
        DataFrame with columns ``symbol``, ``side``, ``group_id``,
        ``entry_at``, ``exit_at``, ``net_pnl`` (financing included),
        ``financing``, ``commission``, ``slippage``, ``tax`` (entry plus exit),
        ``entry_notional``, ``net_return`` (``net_pnl`` over
        ``entry_notional``, as a fraction) and ``periods_held``.
    """
    if position_events.empty:
        return pd.DataFrame(columns=list(_CLOSED_TRADE_COLUMNS))
    _require_columns(
        position_events,
        "position_events",
        (*_EXIT_FIELDS, "event_type", "group_id", "periods_held"),
    )
    events = position_events.reset_index(drop=True)
    exits = events[events["event_type"].isin(_EXIT_EVENT_TYPES)]
    exits = exits[exits.index >= carried_events]
    _require_values(exits, "closed trade event", _EXIT_FIELDS)
    # Only the exit's notional carries the contract multiplier, so the entry
    # notional is recovered through the exit price. The executor rejects a
    # fill whose price is not positive; a row that has one is not its output.
    if (exits["price"] <= 0).any():
        raise ValueError("closed trade event price must be positive")
    if financing_cash_flows.empty:
        financing = [0.0] * len(exits)
    else:
        by_exit = _financing_by_exit(events, financing_cash_flows)
        financing = by_exit[len(by_exit) - len(exits) :]

    legs = pd.DataFrame(
        {
            "symbol": exits["symbol"].astype(str),
            "side": exits["side"],
            "group_id": exits["group_id"].where(exits["group_id"].notna(), None),
            "entry_at": exits["entry_at"],
            "exit_at": exits["ts"],
            "net_pnl": exits["realized_pnl"].astype(float) + financing,
            "financing": financing,
            "commission": exits["entry_commission"] + exits["commission"],
            "slippage": exits["entry_slippage"] + exits["slippage"],
            "tax": exits["entry_tax"] + exits["tax"],
            "entry_notional": (exits["notional"] * exits["entry_price"] / exits["price"]).abs(),
            "periods_held": exits["periods_held"],
            "_exit_order": np.arange(len(exits)),
        },
        index=exits.index,
    )
    single = legs[legs["group_id"].isna()]
    grouped = legs[legs["group_id"].notna()]
    if not grouped.empty:
        grouped = grouped.groupby(["group_id", "entry_at"], as_index=False, sort=False).agg(
            symbol=("symbol", lambda symbols: " / ".join(sorted(set(symbols)))),
            side=("side", lambda sides: sides.iloc[0] if sides.nunique() == 1 else None),
            exit_at=("exit_at", "max"),
            net_pnl=("net_pnl", "sum"),
            financing=("financing", "sum"),
            commission=("commission", "sum"),
            slippage=("slippage", "sum"),
            tax=("tax", "sum"),
            entry_notional=("entry_notional", "sum"),
            periods_held=("periods_held", "max"),
            _exit_order=("_exit_order", "max"),
        )
    parts = [part for part in (single, grouped) if not part.empty]
    trades = (
        pd.concat(parts, ignore_index=True).sort_values("_exit_order", ignore_index=True)
        if parts
        else legs
    )
    trades["net_return"] = (trades["net_pnl"] / trades["entry_notional"]).where(
        trades["entry_notional"] > EPSILON, 0.0
    )
    for column in ("side", "group_id"):
        trades[column] = trades[column].astype(object).where(trades[column].notna(), None)
    return trades[list(_CLOSED_TRADE_COLUMNS)]


def compute_all(
    equity_values: Sequence[float],
    timestamps: Sequence[datetime],
    trades: pd.DataFrame,
    total_periods: int,
    exposed_periods: int | None = None,
    turnover_values: Sequence[float] | None = None,
    gross_exposure_values: Sequence[float] | None = None,
    net_exposure_values: Sequence[float] | None = None,
    concentration_values: Sequence[float] | None = None,
    period_target_return: float = 0.0,
) -> StrategyMetrics:
    """Compute all metrics from equity curve + trades.

    Args:
        equity_values: Finite equity values per bar, the first positive. A
            point at or below zero makes the account bankrupt: total return
            and max drawdown come from the raw curve, and the period
            statistics from the points before it (``solvent_length``).
        timestamps: Corresponding timestamps used to index the return series.
        trades: The run's closed trades as ``closed_trades()`` returns them;
            every trade-level stat counts its rows, and ``avg_trade_return``
            weights their ``net_return`` by ``entry_notional``.
        total_periods: Total bar count (for exposure_ratio).
        exposed_periods: Number of bars with at least one open position.
        turnover_values: Per-event absolute traded notional divided by equity.
        gross_exposure_values: Per-event sum of absolute realized weights.
        net_exposure_values: Per-event sum of signed realized weights.
        concentration_values: Per-event largest absolute realized weight.
        period_target_return: Finite target return with the same observation
            frequency as the equity curve.

    Called once by backtest (at build_output time).
    Called periodically by live (based on monitoring frequency).
    """
    from librae.backtest.schema import StrategyMetrics

    _require_columns(
        trades,
        "trades",
        ("net_pnl", "commission", "slippage", "tax", "entry_notional", "net_return"),
    )
    if len(equity_values) == 0:
        return StrategyMetrics(total_return=0.0, trades=0)
    if len(timestamps) != len(equity_values):
        raise ValueError("timestamps length must match equity_values")
    raw = np.asarray(equity_values, dtype=np.float64)
    if not np.isfinite(raw).all() or raw[0] <= 0:
        raise ValueError("equity_values must be finite and start positive")
    solvent = solvent_length(raw)
    bankrupt = solvent < len(raw)
    eq_arr = raw[:solvent]

    with np.errstate(over="ignore", invalid="ignore"):
        returns = eq_arr[1:] / eq_arr[:-1] - 1.0
        total_ret = float(raw[-1] / raw[0] - 1.0)
    if not np.isfinite(returns).all() or not np.isfinite(total_ret):
        raise ValueError("equity_values produce non-finite returns")
    if len(returns) > 0:
        return_frame = pd.DataFrame(
            {"strategy": returns},
            index=pd.DatetimeIndex(timestamps[1:solvent]),
        )
        summary = summarize_performance(
            return_frame,
            period_target_return=period_target_return,
        )["strategy"]
    else:
        summary = pd.Series(dtype=np.float64)

    def optional_summary(name: SummaryMetric) -> float | None:
        value = summary.get(name, np.nan)
        return float(value) if np.isfinite(value) else None

    n_trades = len(trades)
    net_pnls = trades["net_pnl"].to_numpy(dtype=np.float64)
    commissions = trades["commission"].to_numpy(dtype=np.float64)
    slippages = trades["slippage"].to_numpy(dtype=np.float64)
    taxes = trades["tax"].to_numpy(dtype=np.float64)

    wins = net_pnls[net_pnls > 0]
    losses_abs = np.abs(net_pnls[net_pnls < 0])
    win_rate = float(len(wins) / n_trades) if n_trades > 0 else None
    # WHY: profit_factor undefined when no losses (all wins) — return None,
    # not 0.0 which misleadingly suggests worst performance.
    profit_factor = float(wins.sum() / losses_abs.sum()) if len(losses_abs) > 0 else None
    # WHY: payoff_ratio (avg win / avg loss) is undefined without both sides present.
    payoff_ratio = (
        float(wins.mean() / losses_abs.mean()) if len(wins) > 0 and len(losses_abs) > 0 else None
    )

    notional_weights = trades["entry_notional"].to_numpy(dtype=np.float64)
    if not np.isfinite(notional_weights).all() or np.any(notional_weights <= 0):
        raise ValueError("trade entry_notional must be finite and positive")
    avg_trade_return = (
        float(np.average(trades["net_return"].to_numpy(dtype=np.float64), weights=notional_weights))
        if n_trades > 0
        else None
    )

    exposure_ratio: float | None = None
    if exposed_periods is not None and total_periods > 0:
        exposure_ratio = float(exposed_periods / total_periods)

    total_turnover = _sum_optional(turnover_values)
    average_gross_exposure = _mean_optional(gross_exposure_values)
    max_gross_exposure = _max_optional(gross_exposure_values)
    max_abs_net_exposure = _max_optional(
        [abs(value) for value in net_exposure_values] if net_exposure_values is not None else None
    )
    max_concentration = _max_optional(concentration_values)
    max_drawdown = float(drawdown_from_peak(raw).min())

    return StrategyMetrics(
        total_return=total_ret,
        bankrupt=bankrupt,
        mean_period_return=optional_summary("mean_period_return"),
        period_volatility=optional_summary("period_volatility"),
        period_downside_deviation=optional_summary("period_downside_deviation"),
        period_sharpe=optional_summary("period_sharpe"),
        period_sortino=optional_summary("period_sortino"),
        max_drawdown=max_drawdown,
        positive_period_rate=optional_summary("positive_period_rate"),
        trades=n_trades,
        win_rate=win_rate,
        profit_factor=profit_factor,
        payoff_ratio=payoff_ratio,
        avg_trade_return=avg_trade_return,
        exposure_ratio=exposure_ratio,
        total_turnover=total_turnover,
        average_gross_exposure=average_gross_exposure,
        max_gross_exposure=max_gross_exposure,
        max_abs_net_exposure=max_abs_net_exposure,
        max_concentration=max_concentration,
        total_commission=float(commissions.sum()),
        total_slippage=float(slippages.sum()),
        total_tax=float(taxes.sum()),
    )


def _sum_optional(values: Sequence[float] | None) -> float | None:
    return float(np.sum(values)) if values is not None else None


def _mean_optional(values: Sequence[float] | None) -> float | None:
    return float(np.mean(values)) if values is not None and len(values) > 0 else None


def _max_optional(values: Sequence[float] | None) -> float | None:
    return float(np.max(values)) if values is not None and len(values) > 0 else None


def _lifecycle_error(event: PositionEventRecord, message: str) -> ValueError:
    return ValueError(f"{event.symbol} event {event.event_id}: {message}")


def _validate_event_values(event: PositionEventRecord) -> pd.Timestamp:
    if not event.event_id:
        raise ValueError("order event IDs must be non-empty")
    if not event.symbol:
        raise ValueError(f"event {event.event_id}: symbol must be non-empty")
    if event.event_type not in {"open", "add", "reduce", "close"}:
        raise _lifecycle_error(event, f"unsupported event_type {event.event_type!r}")
    _validate_direction(event.side)

    positive = {
        "fill_quantity": event.fill_quantity,
        "price": event.price,
        "entry_price": event.entry_price,
        "notional": event.notional,
    }
    for name, value in positive.items():
        if not np.isfinite(value) or value <= 0:
            raise _lifecycle_error(event, f"{name} must be finite and positive")
    if not np.isfinite(event.remaining_quantity) or event.remaining_quantity < 0:
        raise _lifecycle_error(event, "remaining_quantity must be finite and non-negative")
    if event.event_type in {"reduce", "close"} and (
        event.realized_pnl is None or not np.isfinite(event.realized_pnl)
    ):
        raise _lifecycle_error(event, "realized exit events require finite realized_pnl")

    timestamp = pd.Timestamp(event.ts)
    if pd.isna(timestamp):
        raise _lifecycle_error(event, "timestamp must not be NaT")
    if timestamp.tzinfo is None:
        raise _lifecycle_error(event, "timestamp must be timezone-aware")
    return timestamp.tz_convert("UTC")


def _quantities_match(left: float, right: float) -> bool:
    return bool(np.isclose(left, right, rtol=1e-9, atol=EPSILON))


def _reconstruct_position_lifecycles(
    position_events: Sequence[PositionEventRecord],
) -> list[_PositionLifecycle]:
    """Validate events and reconstruct independent per-symbol 0 -> N -> 0 lifecycles."""
    active: dict[str, _LifecycleState] = {}
    ordinals: dict[str, int] = {}
    last_timestamp: dict[str, pd.Timestamp] = {}
    seen_event_ids: set[str] = set()
    lifecycles: list[_PositionLifecycle] = []

    for sequence, event in enumerate(position_events):
        timestamp = _validate_event_values(event)
        if event.event_id in seen_event_ids:
            raise _lifecycle_error(event, "event_id must be unique")
        seen_event_ids.add(event.event_id)

        previous_timestamp = last_timestamp.get(event.symbol)
        if previous_timestamp is not None and timestamp < previous_timestamp:
            raise _lifecycle_error(event, "timestamps must not move backwards within a symbol")
        last_timestamp[event.symbol] = timestamp

        state = active.get(event.symbol)
        if event.event_type == "open":
            if state is not None:
                raise _lifecycle_error(event, "open requires a flat position")
            if not _quantities_match(event.remaining_quantity, event.fill_quantity):
                raise _lifecycle_error(event, "open remaining_quantity must equal fill_quantity")
            if not _quantities_match(event.entry_price, event.price):
                raise _lifecycle_error(event, "open entry_price must equal fill price")
            ordinal = ordinals.get(event.symbol, 0) + 1
            ordinals[event.symbol] = ordinal
            active[event.symbol] = _LifecycleState(
                ordinal=ordinal,
                start_sequence=sequence,
                side=event.side,
                quantity=event.remaining_quantity,
                entry_price=event.entry_price,
                events=[event],
            )
            continue

        if state is None:
            raise _lifecycle_error(event, f"{event.event_type} requires an active position")
        if event.side != state.side:
            raise _lifecycle_error(event, "side cannot change within a lifecycle")

        if event.event_type == "add":
            expected_quantity = state.quantity + event.fill_quantity
            expected_basis = (
                state.entry_price * state.quantity + event.price * event.fill_quantity
            ) / expected_quantity
            if not _quantities_match(event.remaining_quantity, expected_quantity):
                raise _lifecycle_error(event, "add remaining_quantity is inconsistent")
            if not _quantities_match(event.entry_price, expected_basis):
                raise _lifecycle_error(event, "add entry_price is not the weighted-average basis")
            state.quantity = event.remaining_quantity
            state.entry_price = event.entry_price
            state.events.append(event)
            continue

        expected_quantity = state.quantity - event.fill_quantity
        if not _quantities_match(event.entry_price, state.entry_price):
            raise _lifecycle_error(event, f"{event.event_type} must preserve entry_price")
        if event.event_type == "reduce":
            if expected_quantity <= EPSILON:
                raise _lifecycle_error(event, "reduce must leave a positive position")
            if not _quantities_match(event.remaining_quantity, expected_quantity):
                raise _lifecycle_error(event, "reduce remaining_quantity is inconsistent")
            state.quantity = event.remaining_quantity
            state.events.append(event)
            continue

        if not _quantities_match(expected_quantity, 0.0) or not _quantities_match(
            event.remaining_quantity, 0.0
        ):
            raise _lifecycle_error(event, "close must fully flatten the position")
        state.events.append(event)
        lifecycles.append(
            _PositionLifecycle(
                symbol=event.symbol,
                ordinal=state.ordinal,
                start_sequence=state.start_sequence,
                side=state.side,
                events=tuple(state.events),
                status="complete",
            )
        )
        del active[event.symbol]

    for symbol, state in active.items():
        lifecycles.append(
            _PositionLifecycle(
                symbol=symbol,
                ordinal=state.ordinal,
                start_sequence=state.start_sequence,
                side=state.side,
                events=tuple(state.events),
                status="incomplete",
            )
        )
    return sorted(lifecycles, key=lambda lifecycle: lifecycle.start_sequence)


def _validate_direction(direction: str) -> SignalDirection:
    if direction not in {"long", "short"}:
        raise ValueError("direction must be 'long' or 'short'")
    return direction


def _validate_positive_integer(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _normalize_ohlcv(
    ohlcv: pd.DataFrame,
    *,
    price_col: str | None = None,
) -> tuple[pd.DataFrame, bool]:
    """Validate single-symbol OHLCV and normalize aware indexes to UTC."""
    if not isinstance(ohlcv.index, pd.DatetimeIndex):
        raise TypeError("ohlcv must use a DatetimeIndex")
    if not ohlcv.index.is_monotonic_increasing:
        raise ValueError("ohlcv index must be sorted in increasing order")
    if not ohlcv.index.is_unique:
        raise ValueError("ohlcv index must contain unique timestamps")

    required = {"high", "low", "close"}
    if price_col is not None:
        if price_col not in {"open", "high", "low", "close"}:
            raise ValueError("price_col must be one of: open, high, low, close")
        required.add(price_col)
    missing = required - set(ohlcv.columns)
    if missing:
        raise ValueError(f"ohlcv is missing required columns: {sorted(missing)}")

    normalized = ohlcv.copy()
    index_is_aware = normalized.index.tz is not None
    if index_is_aware:
        normalized.index = normalized.index.tz_convert("UTC")

    if normalized.empty:
        return normalized, index_is_aware

    values = normalized.loc[:, sorted(required)].to_numpy(dtype=np.float64)
    if not np.isfinite(values).all() or (values <= 0).any():
        raise ValueError("ohlcv prices must be finite and positive")
    if (normalized["high"] < normalized["low"]).any():
        raise ValueError("ohlcv high must be greater than or equal to low")
    if (normalized["close"] > normalized["high"]).any() or (
        normalized["close"] < normalized["low"]
    ).any():
        raise ValueError("ohlcv close must be within the high/low range")
    if price_col == "open" and (
        (normalized["open"] > normalized["high"]).any()
        or (normalized["open"] < normalized["low"]).any()
    ):
        raise ValueError("ohlcv open must be within the high/low range")
    return normalized, index_is_aware


def _normalize_timestamp(ts: datetime, *, index_is_aware: bool, name: str) -> pd.Timestamp:
    normalized = pd.Timestamp(ts)
    if pd.isna(normalized):
        raise ValueError(f"{name} must not be NaT")
    timestamp_is_aware = normalized.tzinfo is not None
    if timestamp_is_aware != index_is_aware:
        raise ValueError(f"{name} and ohlcv index must both be timezone-aware or both be naive")
    if timestamp_is_aware:
        normalized = normalized.tz_convert("UTC")
    return normalized


def _walk_forward_matrices(
    entries: Sequence[tuple[datetime, float, SignalDirection, bool]],
    ohlcv: pd.DataFrame,
    max_periods: int,
) -> tuple[list[int], np.ndarray, np.ndarray, np.ndarray]:
    """Shared kernel: per-entry-point forward-return/MFE/MAE, walking forward.

    For each ``(ts, price, direction, at_open)`` entry, walks up to
    ``max_periods`` OHLCV bars strictly after ``ts`` and at each offset
    T=1..max_periods tracks: forward_return (bar T's close vs. entry price),
    running MFE (best favorable excursion up to and including bar T), running
    MAE (worst adverse excursion up to and including bar T) — all
    direction-adjusted so a positive value is favorable.

    ``at_open`` says the entry is at the open of the bar at ``ts``: that whole
    bar then follows it, so its high and low count toward every offset's MFE
    and MAE. After any other entry the order of prices inside the bar is
    unknown, and only its close is known to follow. Offsets count the bars
    after it either way.

    This is the walk-forward math shared by trade-entry envelope decay
    (``compute_trade_entry_outcomes``, entries = post-open/add bases,
    ``ts`` is the fill bar itself) and signal-outcome curves
    (``compute_signal_outcomes``, entries = the bar *after* each raw signal,
    since a signal has no fill of its own) — the only difference is what
    supplies the entry points, not the math.

    Excursions are non-negative magnitudes with a zero floor. Entries with
    no bars after them are dropped entirely. Entries with
    fewer than ``max_periods`` bars remaining are NaN-padded past their
    available bars.

    Bars that name their contract (``contract``, as a rolled series does)
    end each walk at the last bar of the contract the entry's bar is on: a
    horizon past the switch would count the spread between two contracts as
    a return. Longer horizons are missing, as past the end of the data.

    Returns:
        ``(kept_indices, return_mat, mfe_mat, mae_mat)`` — the input index
        of each kept entry and three ``(n_kept, max_periods)`` matrices.
    """
    _validate_positive_integer(max_periods, "max_periods")
    normalized, index_is_aware = _normalize_ohlcv(ohlcv)

    contracts = (
        normalized[CONTRACT_COLUMN].to_numpy() if CONTRACT_COLUMN in normalized.columns else None
    )
    kept_indices: list[int] = []
    return_rows: list[np.ndarray] = []
    mfe_rows: list[np.ndarray] = []
    mae_rows: list[np.ndarray] = []
    for entry_index, (ts, price, direction, at_open) in enumerate(entries):
        validated_direction = _validate_direction(direction)
        if not np.isfinite(price) or price <= 0:
            raise ValueError("entry prices must be finite and positive")
        entry_ts = _normalize_timestamp(ts, index_is_aware=index_is_aware, name="entry timestamp")
        # WHY side="right": exact and intra-bar timestamps both resolve to the
        # first actually observed bar strictly after the entry point.
        start_pos = normalized.index.searchsorted(entry_ts, side="right")
        window = normalized.iloc[start_pos : start_pos + max_periods]
        if contracts is not None and not window.empty:
            # The entry's bar is the last at or before it.
            anchor = contracts[max(start_pos - 1, 0)]
            same = contracts[start_pos : start_pos + len(window)] == anchor
            window = window.iloc[: len(same) if same.all() else int(np.argmin(same))]
        if window.empty:
            continue
        sign = -1.0 if validated_direction == "short" else 1.0
        closes = window["close"].to_numpy(dtype=np.float64)
        highs = window["high"].to_numpy(dtype=np.float64)
        lows = window["low"].to_numpy(dtype=np.float64)
        ret_curve = sign * (closes - price) / price * PERCENTAGE_POINTS_PER_FRACTION
        running_max_h = np.maximum.accumulate(highs)
        running_min_l = np.minimum.accumulate(lows)
        if start_pos > 0:
            entry_bar = normalized.iloc[start_pos - 1]
            highest, lowest = ("high", "low") if at_open else ("close", "close")
            running_max_h = np.maximum(running_max_h, float(entry_bar[highest]))
            running_min_l = np.minimum(running_min_l, float(entry_bar[lowest]))
        if validated_direction == "short":
            mfe_curve = (price - running_min_l) / price * PERCENTAGE_POINTS_PER_FRACTION
            mae_curve = (running_max_h - price) / price * PERCENTAGE_POINTS_PER_FRACTION
        else:
            mfe_curve = (running_max_h - price) / price * PERCENTAGE_POINTS_PER_FRACTION
            mae_curve = (price - running_min_l) / price * PERCENTAGE_POINTS_PER_FRACTION
        mfe_curve = np.maximum(mfe_curve, 0.0)
        mae_curve = np.maximum(mae_curve, 0.0)
        pad = max_periods - len(ret_curve)
        if pad > 0:
            ret_curve = np.concatenate([ret_curve, np.full(pad, np.nan)])
            mfe_curve = np.concatenate([mfe_curve, np.full(pad, np.nan)])
            mae_curve = np.concatenate([mae_curve, np.full(pad, np.nan)])
        kept_indices.append(entry_index)
        return_rows.append(ret_curve)
        mfe_rows.append(mfe_curve)
        mae_rows.append(mae_curve)

    if not kept_indices:
        empty = np.empty((0, max_periods))
        return kept_indices, empty, empty, empty
    return kept_indices, np.vstack(return_rows), np.vstack(mfe_rows), np.vstack(mae_rows)


def compute_signal_outcomes(
    signal_timestamps: Sequence[datetime],
    ohlcv: pd.DataFrame,
    max_periods: int,
    direction: SignalDirection = "long",
    price_col: SignalPriceColumn = "open",
) -> pd.DataFrame:
    """Per-signal, per-offset forward-return/MFE/MAE curve.

    Computed on demand (nothing persisted). Signal and trade callers share
    ``_walk_forward_matrices``.

    Each signal's reference price is the *next* bar's ``price_col``
    (default "open"), not the
    signal's own bar. Offset 1 is the first observed bar after that
    reference bar, two after the signal's, so an offset ends at the same close
    whichever price is the reference. From an "open" reference, MFE and MAE
    include the reference bar's own high and low, as the return includes its
    move; from any other only its close. The console's Signal page counts the
    reference bar as the first: its N bars after a signal are offset N - 1 here from
    an "open" reference, and its 1, that bar alone, has none. Results are gross
    hypothetical outcomes, not executable fills, and are returned in percentage
    points.

    Args:
        signal_timestamps: Raw signal timestamps (``signal_events.ts``).
        ohlcv: Single-symbol OHLCV DataFrame with DatetimeIndex and
            'open'/'close'/'high'/'low'. With a ``contract`` column, a curve
            ends at its reference bar's contract's last bar
            (``_walk_forward_matrices``).
        max_periods: How many bars forward to compute, per signal.
        direction: Expected "long" or "short" price direction for this batch.
            This is independent of an event's entry/exit label.
        price_col: Which next-observed-bar OHLCV field is the reference price.

    Returns:
        Long-format DataFrame, one row per (signal, offset) that has data:
        columns ``ts`` (signal timestamp), ``bar_offset``, ``forward_return``,
        ``mfe``, ``mae``. A signal near the end of available OHLCV history
        simply contributes fewer offset rows rather than NaN-padded ones.
    """
    columns = ["ts", "bar_offset", "forward_return", "mfe", "mae"]
    validated_direction = _validate_direction(direction)
    _validate_positive_integer(max_periods, "max_periods")
    normalized, index_is_aware = _normalize_ohlcv(ohlcv, price_col=price_col)
    if not len(signal_timestamps) or normalized.empty:
        return pd.DataFrame(columns=columns)

    entries: list[tuple[datetime, float, SignalDirection, bool]] = []
    resolved_signal_ts: list[datetime] = []
    for sig_ts in signal_timestamps:
        signal_ts = _normalize_timestamp(
            sig_ts, index_is_aware=index_is_aware, name="signal timestamp"
        )
        reference_pos = normalized.index.searchsorted(signal_ts, side="right")
        if reference_pos >= len(normalized):
            continue
        reference_ts = normalized.index[reference_pos]
        reference_price = float(normalized.iloc[reference_pos][price_col])
        entries.append((reference_ts, reference_price, validated_direction, price_col == "open"))
        resolved_signal_ts.append(sig_ts)

    if not entries:
        return pd.DataFrame(columns=columns)

    kept_indices, return_mat, mfe_mat, mae_mat = _walk_forward_matrices(
        entries, normalized, max_periods
    )

    rows: list[tuple[datetime, int, float, float, float]] = []
    for row_index, entry_index in enumerate(kept_indices):
        sig_ts = resolved_signal_ts[entry_index]
        for offset in range(max_periods):
            ret = return_mat[row_index, offset]
            if np.isnan(ret):
                break  # ran out of forward bars; later offsets are NaN too
            mfe = mfe_mat[row_index, offset]
            mae = mae_mat[row_index, offset]
            rows.append((sig_ts, offset + 1, float(ret), float(mfe), float(mae)))

    return pd.DataFrame(rows, columns=columns)


def _normalize_trade_ohlcv(
    lifecycles: Sequence[_PositionLifecycle],
    ohlcv_by_symbol: Mapping[str, pd.DataFrame],
) -> dict[str, pd.DataFrame]:
    """Each traded symbol's validated bars, with a warning when they are not the run's own."""
    symbols = {lifecycle.symbol for lifecycle in lifecycles}
    if isinstance(ohlcv_by_symbol, pd.DataFrame) or not isinstance(ohlcv_by_symbol, Mapping):
        raise TypeError("ohlcv_by_symbol must be a mapping of symbol to OHLCV DataFrame")
    missing = symbols - set(ohlcv_by_symbol)
    if missing:
        raise ValueError(f"missing OHLCV for event symbols: {sorted(missing)}")

    normalized: dict[str, pd.DataFrame] = {}
    for symbol in sorted(symbols):
        frame = ohlcv_by_symbol[symbol]
        if not isinstance(frame, pd.DataFrame):
            raise TypeError(f"OHLCV for {symbol} must be a pandas DataFrame")
        symbol_frame, index_is_aware = _normalize_ohlcv(frame, price_col="open")
        if not index_is_aware:
            raise ValueError(f"OHLCV index for {symbol} must be timezone-aware")
        if symbol_frame.empty:
            raise ValueError(f"OHLCV for {symbol} must not be empty")
        normalized[symbol] = symbol_frame

    fills = [event for lifecycle in lifecycles for event in lifecycle.events]
    outside = sum(not _in_its_bar(event, normalized[event.symbol]) for event in fills)
    if outside:
        logger.warning(
            "%d of %d fills lie outside the range of the bar they fall in: these are not the "
            "bars the run traded on (adjusted, another source, or some missing), so MFE and "
            "MAE are unreliable",
            outside,
            len(fills),
        )
    return normalized


def _bar_of(event: PositionEventRecord, bars: pd.DataFrame) -> int:
    """Position of the bar ``event`` filled in, the last to start by then; -1 before the first."""
    ts = _normalize_timestamp(event.ts, index_is_aware=True, name="event timestamp")
    return int(bars.index.searchsorted(ts, side="right")) - 1


def _in_its_bar(event: PositionEventRecord, bars: pd.DataFrame) -> bool:
    """Whether ``event`` filled within its bar's range; an expiring contract's fill, on a bar of
    the next one, has no range to check."""
    if event.contract is not None and contract_end(event.contract, event.ts, event.ts):
        return True
    position = _bar_of(event, bars)
    if position < 0:
        return False
    bar = bars.iloc[position]
    return bar["low"] * (1 - EPSILON) <= event.price <= bar["high"] * (1 + EPSILON)


def _filled_at_open(event: PositionEventRecord, bars: pd.DataFrame) -> bool:
    """Whether ``event`` filled at a bar's open, so that whole bar follows the fill.

    Backtest and sim stamp every fill with its bar's start, a limit or stop
    reached inside the bar included: the price tells the two apart.
    """
    return event.ts in bars.index and float(bars.at[event.ts, "open"]) == event.price


def _prices_between(
    after: PositionEventRecord, until: PositionEventRecord | None, bars: pd.DataFrame
) -> list[float]:
    """The extreme prices known to fall between two of a position's fills, the fills aside.

    A bar wholly between them counts its low and high. Inside a bar the order of
    prices is unknown, so the bar ``after`` filled inside counts only its close and
    the bar ``until`` filled in only its open; one bar holding both adds nothing.
    ``until`` is None for a position still open, which runs to the last bar. Bars of
    a rolled series count up to its switch: an exit on the switch bar trades the
    expiring contract, and that bar's prices are the next one's.
    """
    first = _bar_of(after, bars)
    last = len(bars) if until is None else _bar_of(until, bars)
    if after.contract is not None:
        switch = contract_end(
            after.contract, after.ts, bars.index[-1] if until is None else until.ts
        )
        if switch is not None:
            last, until = int(bars.index.searchsorted(switch)), None
    if last < 0:
        return []  # both fills are older than the bars
    whole = bars.iloc[first if _filled_at_open(after, bars) else first + 1 : last]
    prices = [] if whole.empty else [float(whole["low"].min()), float(whole["high"].max())]
    if 0 <= first < last:
        prices.append(float(bars["close"].iloc[first]))
    if until is not None and first < last:
        prices.append(float(bars["open"].iloc[last]))
    return prices


def _directional_return(mark: float, basis: float, side: SignalDirection) -> float:
    sign = -1.0 if side == "short" else 1.0
    return sign * (mark - basis) / basis * PERCENTAGE_POINTS_PER_FRACTION


def _update_point_excursion(
    mfe: float,
    mae: float,
    *,
    mark: float,
    basis: float,
    side: SignalDirection,
) -> tuple[float, float]:
    outcome = _directional_return(mark, basis, side)
    return max(mfe, outcome, 0.0), max(mae, -outcome, 0.0)


def compute_trade_lifecycle_outcomes(
    position_events: Sequence[PositionEventRecord],
    ohlcv_by_symbol: Mapping[str, pd.DataFrame],
) -> pd.DataFrame:
    """Return one actual-excursion fact row per complete or incomplete position lifecycle.

    Entry basis changes apply prospectively. MFE and MAE cover every price known to
    fall while the position was held: the fills, the full range of the bars between
    them and of a bar an event fills at the open of (``_filled_at_open``), the close
    of a bar filled inside and the open of the bar the next event falls in.

    ``ohlcv_by_symbol`` must be the bars the run traded on, ``open`` included. On
    others a fill at the open no longer equals its bar's, and that bar's range is
    dropped; fills outside their bar's range are logged as a warning.
    """
    columns = [
        "symbol",
        "lifecycle_ordinal",
        "status",
        "side",
        "opened_at",
        "closed_at",
        "realized_exits",
        "periods_held",
        "net_pnl",
        "mfe",
        "mae",
    ]
    lifecycles = _reconstruct_position_lifecycles(position_events)
    if not lifecycles:
        return pd.DataFrame(columns=columns)
    normalized = _normalize_trade_ohlcv(lifecycles, ohlcv_by_symbol)

    rows: list[dict[str, Any]] = []
    for lifecycle in lifecycles:
        frame = normalized[lifecycle.symbol]
        basis = lifecycle.events[0].entry_price
        mfe = 0.0
        mae = 0.0
        previous = lifecycle.events[0]
        for event in lifecycle.events[1:]:
            for mark in (*_prices_between(previous, event, frame), event.price):
                mfe, mae = _update_point_excursion(
                    mfe, mae, mark=mark, basis=basis, side=lifecycle.side
                )
            if event.event_type == "add":
                basis = event.entry_price
                mfe, mae = _update_point_excursion(
                    mfe, mae, mark=event.price, basis=basis, side=lifecycle.side
                )
            previous = event

        if lifecycle.status == "incomplete":
            for mark in _prices_between(previous, None, frame):
                mfe, mae = _update_point_excursion(
                    mfe, mae, mark=mark, basis=basis, side=lifecycle.side
                )

        exit_events = [
            event for event in lifecycle.events if event.event_type in {"reduce", "close"}
        ]
        close_event = lifecycle.events[-1] if lifecycle.status == "complete" else None
        rows.append(
            {
                "symbol": lifecycle.symbol,
                "lifecycle_ordinal": lifecycle.ordinal,
                "status": lifecycle.status,
                "side": lifecycle.side,
                "opened_at": lifecycle.events[0].ts,
                "closed_at": close_event.ts if close_event is not None else pd.NaT,
                "realized_exits": len(exit_events),
                "periods_held": (close_event.periods_held if close_event is not None else None),
                "net_pnl": float(sum(event.realized_pnl for event in exit_events)),
                "mfe": float(mfe),
                "mae": float(mae),
            }
        )
    return pd.DataFrame(rows, columns=columns)


def _summary_groups(
    outcomes: pd.DataFrame,
) -> list[tuple[Literal["pooled", "symbol"], str | None, pd.DataFrame]]:
    groups: list[tuple[Literal["pooled", "symbol"], str | None, pd.DataFrame]] = [
        ("pooled", None, outcomes)
    ]
    groups.extend(
        ("symbol", str(symbol), group) for symbol, group in outcomes.groupby("symbol", sort=True)
    )
    return groups


def summarize_trade_lifecycle_outcomes(outcomes: pd.DataFrame) -> pd.DataFrame:
    """Summarize completed lifecycle MAE/MFE with equal weight per lifecycle."""
    columns = [
        "scope",
        "symbol",
        "n",
        "median_mfe",
        "p75_mfe",
        "median_mae",
        "p75_mae",
    ]
    required = {"symbol", "status", "mfe", "mae"}
    missing = required - set(outcomes.columns)
    if missing:
        raise ValueError(f"lifecycle outcomes are missing columns: {sorted(missing)}")
    completed = outcomes[outcomes["status"] == "complete"]
    if completed.empty:
        return pd.DataFrame(columns=columns)

    rows: list[dict[str, Any]] = []
    for scope, symbol, group in _summary_groups(completed):
        rows.append(
            {
                "scope": scope,
                "symbol": symbol,
                "n": len(group),
                "median_mfe": float(group["mfe"].median()),
                "p75_mfe": float(group["mfe"].quantile(0.75)),
                "median_mae": float(group["mae"].median()),
                "p75_mae": float(group["mae"].quantile(0.75)),
            }
        )
    return pd.DataFrame(rows, columns=columns)


def compute_trade_entry_outcomes(
    position_events: Sequence[PositionEventRecord],
    ohlcv_by_symbol: Mapping[str, pd.DataFrame],
    max_periods: int,
) -> pd.DataFrame:
    """Return hypothetical fixed-horizon outcomes for each post-open/add entry basis.

    Horizons count the bars after the anchor's bar. MFE and MAE also count the
    anchor's own bar when it filled at that bar's open (``_filled_at_open``), and
    otherwise that bar's close. ``ohlcv_by_symbol`` is as
    ``compute_trade_lifecycle_outcomes`` needs it.
    A symbol whose bars name their contract ends each anchor's horizons at
    its contract's last bar (``_walk_forward_matrices``).
    """
    columns = [
        "symbol",
        "lifecycle_ordinal",
        "anchor_event_id",
        "anchor_type",
        "anchor_ts",
        "bar_offset",
        "forward_return",
        "mfe",
        "mae",
    ]
    _validate_positive_integer(max_periods, "max_periods")
    lifecycles = _reconstruct_position_lifecycles(position_events)
    if not lifecycles:
        return pd.DataFrame(columns=columns)
    normalized = _normalize_trade_ohlcv(lifecycles, ohlcv_by_symbol)

    anchors_by_symbol: dict[str, list[tuple[_PositionLifecycle, PositionEventRecord]]] = {}
    for lifecycle in lifecycles:
        anchors_by_symbol.setdefault(lifecycle.symbol, []).extend(
            (lifecycle, event) for event in lifecycle.events if event.event_type in {"open", "add"}
        )

    rows: list[tuple[Any, ...]] = []
    for symbol, anchors in anchors_by_symbol.items():
        entries = [
            (
                event.ts,
                event.entry_price,
                lifecycle.side,
                _filled_at_open(event, normalized[symbol]),
            )
            for lifecycle, event in anchors
        ]
        kept_indices, return_mat, mfe_mat, mae_mat = _walk_forward_matrices(
            entries, normalized[symbol], max_periods
        )
        for row_index, anchor_index in enumerate(kept_indices):
            lifecycle, event = anchors[anchor_index]
            for offset_index in range(max_periods):
                forward_return = return_mat[row_index, offset_index]
                if np.isnan(forward_return):
                    break
                rows.append(
                    (
                        symbol,
                        lifecycle.ordinal,
                        event.event_id,
                        event.event_type,
                        event.ts,
                        offset_index + 1,
                        float(forward_return),
                        float(mfe_mat[row_index, offset_index]),
                        float(mae_mat[row_index, offset_index]),
                    )
                )
    return pd.DataFrame(rows, columns=columns)


def summarize_trade_entry_outcomes(outcomes: pd.DataFrame) -> pd.DataFrame:
    """Summarize entry-anchor curves with equal weight and per-horizon valid counts."""
    columns = [
        "scope",
        "symbol",
        "horizon",
        "n",
        "median_forward_return",
        "median_mfe",
        "p75_mfe",
        "median_mae",
        "p75_mae",
    ]
    required = {"symbol", "bar_offset", "forward_return", "mfe", "mae"}
    missing = required - set(outcomes.columns)
    if missing:
        raise ValueError(f"entry outcomes are missing columns: {sorted(missing)}")
    if outcomes.empty:
        return pd.DataFrame(columns=columns)

    rows: list[dict[str, Any]] = []
    for scope, symbol, scoped in _summary_groups(outcomes):
        for horizon, group in scoped.groupby("bar_offset", sort=True):
            rows.append(
                {
                    "scope": scope,
                    "symbol": symbol,
                    "horizon": int(horizon),
                    "n": len(group),
                    "median_forward_return": float(group["forward_return"].median()),
                    "median_mfe": float(group["mfe"].median()),
                    "p75_mfe": float(group["mfe"].quantile(0.75)),
                    "median_mae": float(group["mae"].median()),
                    "p75_mae": float(group["mae"].quantile(0.75)),
                }
            )
    return pd.DataFrame(rows, columns=columns)


def split_lifecycle_by_oos_start(
    completed: pd.DataFrame,
    entry_outcomes: pd.DataFrame,
    oos_start: datetime,
) -> dict[str, tuple[pd.DataFrame, pd.DataFrame]]:
    """Split already-reconstructed lifecycle/entry-outcome tables by closed_at/anchor_ts.

    `completed`/`entry_outcomes` must come from `compute_trade_lifecycle_outcomes()`/
    `compute_trade_entry_outcomes()` run on the *full* event stream — lifecycle
    reconstruction needs every event to classify a lifecycle as complete, so
    split the resulting tables rather than pre-filtering `position_events`; a
    lifecycle opened in-sample and closed out-of-sample is bucketed by
    `closed_at` and stays correctly `complete` either way.

    Returns `{"in_sample": (completed, entry_outcomes), "out_of_sample": (...)}`
    so callers can build any presentation (combined page, side-by-side
    subplots, a third rolling-window cut, ...) without reimplementing the
    cutoff logic.
    """
    cutoff = _normalize_timestamp(oos_start, index_is_aware=True, name="oos_start")
    return {
        "in_sample": (
            completed[completed["closed_at"] < cutoff],
            entry_outcomes[entry_outcomes["anchor_ts"] < cutoff],
        ),
        "out_of_sample": (
            completed[completed["closed_at"] >= cutoff],
            entry_outcomes[entry_outcomes["anchor_ts"] >= cutoff],
        ),
    }
