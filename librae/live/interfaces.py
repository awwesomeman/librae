"""Typed integration boundaries for the live engine."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Protocol

import pandas as pd

from librae.core.executor import PositionEvent, RuntimeEvent
from librae.core.financing import FinancingCashFlow
from librae.core.strategy import SignalInputs


class BarDataFetcher(Protocol):
    """Return recent bars for one canonical symbol."""

    def __call__(
        self,
        symbol: str,
        timeframe: str,
        limit: int,
        *,
        drop_incomplete: bool = False,
    ) -> pd.DataFrame: ...


class BrokerSessionLostError(Exception):
    """The fetcher's stateful connection is gone and only a new process can reconnect.

    A ``BarDataFetcher`` raises it only for a long-lived session or stream
    it cannot recover in this process, once the failure has lasted minutes,
    and only where a new process logs in afresh. A stateless source does
    not: a venue outage, a rate limit or a spent quota is a plain fetch
    error, since a restart would not clear it and would start up against a
    venue that is still down. The engine records it as a failed fetch and,
    for a required symbol, ends the run between poll cycles once its state
    is written (``LiveTrader._exit_on_session_lost``): its supervisor starts
    a new process, which reconnects and recovers its state.
    """


class MarketDataRouteOwner(Protocol):
    """Optional capability declaring which native adapter contract is used.

    A caller-owned fetcher that does not expose this capability owns its own
    normalization contract. Repository adapters expose it so route-specific
    startup validation and argument binding apply only when they are actually
    in the market-data path.
    """

    market_data_route: str


class MarketDataCalendarProvider(Protocol):
    """Optional source capability supplying a missing subscription calendar."""

    market_data_calendar_id: str


class Notifier(Protocol):
    """Operational notification transport used by ``LiveTrader``."""

    @property
    def enabled(self) -> bool: ...

    def send_signal(
        self,
        *,
        strategy: str,
        symbol: str,
        side: str,
        price: float,
        quantity: float | None = None,
        notional: float | None = None,
    ) -> object: ...

    def send_exit(
        self,
        *,
        strategy: str,
        symbol: str,
        side: str,
        entry_price: float,
        exit_price: float,
        net_pnl: float,
        net_return: float,
        periods_held: int,
    ) -> object: ...

    def send_batch(
        self,
        *,
        strategy: str,
        fills: list[dict[str, object]],
    ) -> object: ...

    def send_startup(
        self,
        *,
        strategy: str,
        symbol: str,
        mode: str,
        run_id: str,
    ) -> object: ...

    def send_shutdown(
        self,
        *,
        strategy: str,
        symbol: str,
        reason: str,
    ) -> object: ...

    def send_alert(self, *, title: str, message: str) -> object: ...

    def send_status(
        self,
        *,
        strategy: str,
        symbol: str,
        equity: float,
        drawdown: float,
        period_pnl: float,
        num_periods: int,
        position: str,
    ) -> object: ...


type BarCallback = Callable[
    [str, datetime, str, str, float, float, float, float, float, float, float],
    None,
]
type PositionEventCallback = Callable[[PositionEvent, int], None]
# Best-effort audit projection: fetched history may repeat after restart, while
# a delivery failure is not guaranteed to retry. Sinks must be idempotent on
# the exact subscription plus the row's (ts, available_at) version. The bar
# carries OHLCV, available_at, and observed_at, when the engine received it.
type OhlcvCallback = Callable[[str, str, dict[str, object], datetime], None]
# The same sink's path for many bars of one symbol at once, as (ts, bar) pairs
# in ts order: a start's window, a restart's re-read, or a durable sink's queued
# rows, one write instead of one per bar. Optional; without it those bars go
# through OhlcvCallback one by one. A durable sink's must raise on a failed
# write, since a normal return acknowledges queued rows.
type OhlcvBatchCallback = Callable[[str, str, Sequence[tuple[datetime, dict[str, object]]]], None]
type HeartbeatCallback = Callable[[str], None]
# Called once with the run id when run() returns after a stop request or its
# iteration limit, never when it exits through an exception. The sink must not
# raise: the engine logs and drops a failure.
type StopCallback = Callable[[str], None]
type FinancingCashFlowCallback = Callable[[FinancingCashFlow], None]
type RuntimeEventCallback = Callable[[RuntimeEvent], None]
type PerformanceCallback = Callable[[str, str], None]
# The third argument is a requested history span, not a guaranteed row count.
# LiveTrader may retry this caller-owned DB/API policy with a larger value when
# closed sessions or source limits leave the usable completed history short.
type WarmupFetcher = Callable[[str, str, int], pd.DataFrame]


class SignalOutcomeCallback(Protocol):
    def __call__(
        self,
        symbol: str,
        ts: datetime,
        signal: float,
        price: float,
        *,
        signal_type: str = "entry",
        inputs: SignalInputs | None = None,
    ) -> None: ...
