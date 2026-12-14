"""Standardized backtest output schema + data contracts.

The flattened, persistable view of a run. ``librae.backtest.result`` holds
the engine's raw facts; see its module docstring for the (not 1:1) mapping
between the two layers.

All field names: strict snake_case.
Unit fields stored alongside values for multi-market support (USDT, TWD, contracts, etc.).
Cost/slippage fields are optional (may be None for simple backtests).

Persistence is caller-selected; ``librae.db.timescale_writer`` is the reference
database integration.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from librae.core.executor import RuntimeEvent
from librae.core.financing import FinancingKind
from librae.core.market_data import MarketDataSubscription
from librae.core.run_config import MARKET_DATA_SESSION_MODES, MarketDataSessionMode, RunMode
from librae.core.strategy import PositionEventType, PositionSide, TimeInForce
from librae.core.utils import to_canonical

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

RUN_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_\-]*-\d{8}t\d{4}-[a-f0-9]{6}$")

# ---------------------------------------------------------------------------
# Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RunMetadata:
    """Identifies and describes a backtest run."""

    run_id: str
    strategy_name: str
    symbols: tuple[str, ...]
    timeframe: str
    data_source: str
    started_at: datetime
    ended_at: datetime
    run_at: datetime
    mode: RunMode = "backtest"
    session_mode: MarketDataSessionMode = "extended"
    primary_subscriptions: tuple[MarketDataSubscription, ...] = ()
    auxiliary_subscriptions: tuple[MarketDataSubscription, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "symbols", tuple(self.symbols))
        object.__setattr__(self, "timeframe", to_canonical(self.timeframe))
        object.__setattr__(self, "primary_subscriptions", tuple(self.primary_subscriptions))
        raw_auxiliary = tuple(self.auxiliary_subscriptions)
        if any(not isinstance(item, MarketDataSubscription) for item in raw_auxiliary):
            raise TypeError("auxiliary_subscriptions must contain MarketDataSubscription values")
        object.__setattr__(self, "auxiliary_subscriptions", tuple(sorted(raw_auxiliary)))
        if self.mode not in ("backtest", "sim", "live"):
            raise ValueError(f"invalid run mode: {self.mode!r}")
        if self.session_mode not in MARKET_DATA_SESSION_MODES:
            raise ValueError(f"invalid market-data session mode: {self.session_mode!r}")
        subscriptions = self.primary_subscriptions
        if subscriptions:
            if any(not isinstance(item, MarketDataSubscription) for item in subscriptions):
                raise TypeError("primary_subscriptions must contain MarketDataSubscription values")
            if len(subscriptions) != len(set(subscriptions)):
                raise ValueError("primary_subscriptions must not contain duplicate identities")
            subscription_symbols = tuple(item.symbol for item in subscriptions)
            if subscription_symbols != self.symbols:
                raise ValueError("primary_subscriptions must follow and exactly cover run symbols")
            if any(item.timeframe != self.timeframe for item in subscriptions):
                raise ValueError("primary subscription timeframe must match run timeframe")
            if any(item.session_mode != self.session_mode for item in subscriptions):
                raise ValueError("primary subscription session_mode must match run session_mode")
        auxiliary = self.auxiliary_subscriptions
        if len(auxiliary) != len(set(auxiliary)):
            raise ValueError("auxiliary_subscriptions must not contain duplicate identities")
        if auxiliary and not subscriptions:
            raise ValueError("auxiliary_subscriptions require exact primary_subscriptions")
        overlap = set(subscriptions) & set(auxiliary)
        if overlap:
            raise ValueError("primary and auxiliary subscriptions must be distinct")


@dataclass(frozen=True)
class EquityCurvePoint:
    """Single point on the equity curve."""

    ts: datetime
    equity: float
    period_return: float | None
    drawdown: float
    gross_exposure: float = 0.0
    net_exposure: float = 0.0
    concentration: float = 0.0
    turnover: float = 0.0
    strategy_name: str | None = None
    exposed: bool = False


@dataclass(frozen=True)
class PositionEventRecord:
    """Position lifecycle event whose costs belong only to this execution."""

    event_id: str
    ts: datetime
    account_id: str
    currency: str
    symbol: str
    side: PositionSide
    event_type: PositionEventType
    fill_quantity: float
    price: float
    entry_price: float
    remaining_quantity: float
    notional: float
    commission: float = 0.0
    slippage: float = 0.0
    tax: float = 0.0
    realized_pnl: float | None = None
    net_return: float | None = None
    entry_at: datetime | None = None
    periods_held: int | None = None
    reason: str = ""
    entry_commission: float | None = None
    entry_slippage: float | None = None
    entry_tax: float | None = None
    group_id: str | None = None
    time_in_force: TimeInForce | None = None
    initial_margin: float | None = None
    leverage: float | None = None
    cash_flow: float | None = None
    contract: str | None = None


@dataclass(frozen=True)
class PositionSnapshotPoint:
    """One open position's end-of-bar realized portfolio weight.

    ``market_value`` and ``realized_weight`` are signed: long exposure is
    positive and short exposure is negative.
    """

    ts: datetime
    account_id: str
    currency: str
    symbol: str
    side: PositionSide
    quantity: float
    price: float
    market_value: float
    realized_weight: float


@dataclass(frozen=True)
class AllocationSnapshotPoint:
    """One symbol's target-versus-achieved portfolio weight."""

    ts: datetime
    account_id: str
    currency: str
    symbol: str
    target_weight: float | None
    realized_weight: float
    weight_drift: float | None


@dataclass(frozen=True)
class FinancingCashFlowRecord:
    """One timestamped position-financing payment (funding or short borrow)."""

    ts: datetime
    account_id: str
    currency: str
    symbol: str
    kind: FinancingKind
    side: PositionSide
    quantity: float
    mark_price: float
    multiplier: float
    rate: float
    cash_flow: float
    group_id: str | None
    entry_at: datetime


@dataclass(frozen=True)
class StrategyMetrics:
    """Aggregate performance metrics for a backtest run.

    Units convention (not stored, documented here):
    - return fields: ratio (e.g. 0.05 = 5%)
    - max_drawdown: negative ratio (e.g. -0.15 = 15% decline)
    - win_rate/exposure_ratio: ratio 0-1
    - period_sharpe/period_sortino/profit_factor/payoff_ratio:
      dimensionless scores; None when their required denominator population
      is absent or zero
    - trades: count
    - avg_trade_return: notional-weighted mean net return per realized exit
    - bankrupt: the equity curve reached zero or below; total_return and
      max_drawdown then come from the raw curve and can pass -1, while the
      period statistics stop at the last positive point
    """

    # Universal (all strategies produce these)
    total_return: float
    max_drawdown: float = 0.0
    trades: int = 0
    bankrupt: bool = False

    # Full-sample period-return summary (never annualized)
    mean_period_return: float | None = None
    period_volatility: float | None = None
    period_downside_deviation: float | None = None
    period_sharpe: float | None = None
    period_sortino: float | None = None
    positive_period_rate: float | None = None

    # Most strategies (None if not applicable)
    win_rate: float | None = None
    profit_factor: float | None = None
    payoff_ratio: float | None = None
    avg_trade_return: float | None = None
    exposure_ratio: float | None = None

    # Portfolio diagnostics
    total_turnover: float | None = None
    average_gross_exposure: float | None = None
    max_gross_exposure: float | None = None
    max_abs_net_exposure: float | None = None
    max_concentration: float | None = None

    # Cost breakdown
    total_commission: float | None = None
    total_slippage: float | None = None
    total_tax: float | None = None


@dataclass(frozen=True)
class ExecutionFacts:
    """How much of a run rests on execution assumptions rather than modelled fills.

    Counted from the run's own fills and cost resolution. A non-zero value
    is a warning to read the result with, never a failure.

    - same_bar_fills: fills priced from a bar their decision had already
      seen. Every strategy decision fills on a later bar, so these are the
      forced end-of-run exits at the final close.
    - default_cost_share: share of traded notional in symbols whose pricing
      fields all came from market-level defaults (``cost_source`` in
      ``librae.core.cost_model``); None when nothing traded.
    - unborrowed_short_bars: symbol-bars over which a spot short was held
      while its bar carried no ``borrow_rate``, so it paid no borrow cost.
    - multi_fill_bars: symbol-bars with more than one fill, contract rolls
      excluded. An OHLC bar cannot tell in which order those fills happened.
      Counted from fills, so an order that did not fill is not counted.
    """

    same_bar_fills: int
    default_cost_share: float | None
    unborrowed_short_bars: int
    multi_fill_bars: int


@dataclass(frozen=True)
class AccountPerformance:
    """Equity, PnL, and metrics for one non-netted account."""

    account_id: str
    currency: str
    initial_cash: float
    final_equity: float
    net_pnl: float
    equity_curve: Sequence[EquityCurvePoint]
    metrics: StrategyMetrics

    def __post_init__(self) -> None:
        if not self.account_id:
            raise ValueError("account_id must be non-empty")
        if not self.currency:
            raise ValueError("currency must be non-empty")


@dataclass(frozen=True)
class BacktestOutput:
    """Top-level backtest output container.

    This is the canonical output object produced after a backtest run. Callers
    may persist it through the reference DB writer or a tabular artifact.
    ``execution_facts`` is set by ``Backtest.build_output`` and is not
    written to the database, so a run read back from it has None.
    """

    run_metadata: RunMetadata
    account: AccountPerformance
    position_events: Sequence[PositionEventRecord]
    position_snapshots: Sequence[PositionSnapshotPoint]
    allocation_snapshots: Sequence[AllocationSnapshotPoint]
    financing_cash_flows: Sequence[FinancingCashFlowRecord] = ()
    runtime_events: Sequence[RuntimeEvent] = ()
    execution_facts: ExecutionFacts | None = None

    @property
    def equity_curve(self) -> Sequence[EquityCurvePoint]:
        return self.account.equity_curve

    @property
    def metrics(self) -> StrategyMetrics:
        return self.account.metrics

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a plain dict with ISO datetime strings."""

        def _convert(obj: Any) -> Any:
            if isinstance(obj, datetime):
                return obj.isoformat()
            if isinstance(obj, dict):
                return {k: _convert(v) for k, v in obj.items()}
            if isinstance(obj, (list, tuple)):
                return [_convert(item) for item in obj]
            return obj

        payload = _convert(asdict(self))
        if not self.run_metadata.auxiliary_subscriptions:
            payload["run_metadata"].pop("auxiliary_subscriptions", None)
        return payload

    def validate(self) -> None:
        """Raise ValueError if required fields are empty/missing."""
        if not self.run_metadata.run_id:
            raise ValueError("run_metadata.run_id is required")
        if not RUN_ID_PATTERN.match(self.run_metadata.run_id):
            raise ValueError(
                f"run_metadata.run_id must match pattern "
                f"'<strategy>-<symbol>-<timeframe>-<YYYYMMDDThhmm>-<hex6>', "
                f"got {self.run_metadata.run_id!r}"
            )
        if not self.run_metadata.strategy_name:
            raise ValueError("run_metadata.strategy_name is required")
        if not self.run_metadata.symbols or any(not symbol for symbol in self.run_metadata.symbols):
            raise ValueError("run_metadata.symbols must contain non-empty identifiers")
        if not self.run_metadata.timeframe:
            raise ValueError("run_metadata.timeframe is required")
        account_records = (
            *self.position_events,
            *self.position_snapshots,
            *self.allocation_snapshots,
            *self.financing_cash_flows,
        )
        for record in account_records:
            if record.account_id != self.account.account_id:
                raise ValueError(f"record references unknown account_id: {record.account_id!r}")
            if record.currency != self.account.currency:
                raise ValueError(
                    f"record currency {record.currency!r} does not match account "
                    f"{record.account_id!r} currency {self.account.currency!r}"
                )
