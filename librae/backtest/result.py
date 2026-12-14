"""Side-effect-free result models produced by the backtest engine.

These are the engine's raw facts. ``librae.backtest.schema`` holds the
flattened, persistable view of the same run, and the two layers are not
1:1 -- most notably ``EquityCurvePoint`` is one ``EquitySnapshot`` joined
with the matching ``PortfolioSnapshot``, which is why it carries exposure
and turnover fields no ``EquitySnapshot`` has. The mapping:

===========================  ==================================
this module                  schema.py
===========================  ==================================
EquitySnapshot               EquityCurvePoint (+ PortfolioSnapshot)
PortfolioSnapshot            EquityCurvePoint (merged, see above)
PositionEvent (core)         PositionEventRecord
PositionSnapshot             PositionSnapshotPoint
AllocationSnapshot           AllocationSnapshotPoint
FinancingCashFlow (core)     FinancingCashFlowRecord
RuntimeEvent (core)          RuntimeEvent (reused as-is)
ExecutionFacts               ExecutionFacts (reused as-is)
TradeResult (core)           -- folded into StrategyMetrics
===========================  ==================================
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from librae.core.executor import PositionEvent, RuntimeEvent, TradeResult
from librae.core.financing import FinancingCashFlow


@dataclass(frozen=True)
class EquitySnapshot:
    """Single bar equity snapshot."""

    ts: datetime
    equity: float


@dataclass(frozen=True)
class PositionSnapshot:
    """One open position's end-of-bar portfolio snapshot."""

    ts: datetime
    symbol: str
    side: Literal["long", "short"]
    quantity: float
    price: float
    market_value: float
    realized_weight: float


@dataclass(frozen=True)
class AllocationSnapshot:
    """One symbol's target-versus-achieved end-of-event allocation."""

    ts: datetime
    symbol: str
    target_weight: float | None
    realized_weight: float
    weight_drift: float | None


@dataclass(frozen=True)
class PortfolioSnapshot:
    """Portfolio exposure and trading diagnostics for one event."""

    ts: datetime
    gross_exposure: float
    net_exposure: float
    concentration: float
    turnover: float
    exposed: bool


@dataclass(frozen=True)
class ExecutionFacts:
    """How much of a run rests on cost and financing assumptions.

    Counted from the run's own fills and cost resolution. A non-zero value
    is a warning to read the result with, never a failure.

    - default_cost_share: share of traded notional in symbols with any cost
      field taken from market-level defaults
      (``librae.core.cost_model.market_default_cost_fields``); None when
      nothing traded.
    - unborrowed_short_bars: symbol-bars over which a spot short was held
      while its bar carried no ``borrow_rate``, so it paid no borrow cost.

    A fill on its decision's own bar, and several fills of one symbol in one
    bar in an order OHLCV cannot establish, are not counted because the
    engine does not produce them: every strategy, risk and margin decision
    fills on a later bar (the end-of-run close marks the window's edge), and
    the executor defers or refuses a same-bar ordering it cannot establish
    (``AmbiguousBarOrderingError``).
    """

    default_cost_share: float | None
    unborrowed_short_bars: int


@dataclass(frozen=True)
class AccountBacktestResult:
    """Raw facts for one isolated account ledger."""

    account_id: str
    currency: str
    equity_curve: Sequence[EquitySnapshot]
    portfolio_snapshots: Sequence[PortfolioSnapshot]
    initial_cash: float
    final_equity: float
    exposed_periods: int = 0


@dataclass(frozen=True)
class BacktestResult:
    """Raw backtest facts without derived performance metrics."""

    trades: Sequence[TradeResult]
    position_events: Sequence[PositionEvent]
    position_snapshots: Sequence[PositionSnapshot]
    allocation_snapshots: Sequence[AllocationSnapshot]
    financing_cash_flows: Sequence[FinancingCashFlow]
    runtime_events: Sequence[RuntimeEvent]
    account: AccountBacktestResult
    execution_facts: ExecutionFacts

    @property
    def equity_curve(self) -> Sequence[EquitySnapshot]:
        return self.account.equity_curve

    @property
    def portfolio_snapshots(self) -> Sequence[PortfolioSnapshot]:
        return self.account.portfolio_snapshots

    @property
    def initial_cash(self) -> float:
        return self.account.initial_cash

    @property
    def final_equity(self) -> float:
        return self.account.final_equity

    @property
    def exposed_periods(self) -> int:
        return self.account.exposed_periods
