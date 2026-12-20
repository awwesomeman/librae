"""Stable public contracts for caller-owned Librae integrations.

Third-party packages should import protocols and value types from this module
instead of depending on engine-private implementation details.
"""

from datetime import datetime
from typing import Protocol

import pandas as pd

from librae.live.execution_identity import (
    ExecutionIdentity,
    ExecutionIdentityProvider,
    account_fingerprint,
)
from librae.live.executor import (
    BalanceReader,
    BrokerBalance,
    BrokerOrderReport,
    BrokerPosition,
    BrokerUnavailableError,
    ExecutionReport,
    OrderAdapter,
    OrderBelowVenueMinimumError,
    OrderRejectedError,
    OrderRequest,
    OrderSignal,
    PositionRequest,
)
from librae.live.interfaces import (
    Audience,
    BarDataFetcher,
    BrokerSessionLostError,
    MarketDataCalendarProvider,
    MarketDataRouteOwner,
    Notifier,
)
from librae.live.state import LiveStateStore, StateStoreUnavailableError


class AdapterFactory(Protocol):
    """Construct one data/order adapter for repository orchestration."""

    def __call__(self, *, trading: bool) -> object: ...


class HistorySource(Protocol):
    """Return one subscription's bars for a backtest run by ``run_strategy``.

    The frame has the shape a ``BarDataFetcher`` returns: a timezone-aware
    ``ts`` column holding each bar's start, OHLCV, and any data column the
    strategy or the engine reads (``available_at``, ``contract``, the
    ``funding_rate`` and ``borrow_rate`` columns built with
    ``attach_funding_rate`` and ``attach_borrow_rate``). It holds every bar
    starting from ``start`` through ``end`` plus the ``history_periods`` bars
    before ``start``; only the source knows how far back that many bars
    reach across its calendar and gaps. A date-only ``--end`` reaches the end
    of that UTC day.

    A source that knows trading sessions it had no bars for lists their
    ``YYYY-MM-DD`` dates in ``frame.attrs["data_gaps"]``; the run saves those
    inside its window, for the console to flag.
    """

    def __call__(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        *,
        history_periods: int,
        session_mode: str,
    ) -> pd.DataFrame: ...


__all__ = [
    "AdapterFactory",
    "Audience",
    "BalanceReader",
    "BarDataFetcher",
    "BrokerBalance",
    "BrokerOrderReport",
    "BrokerPosition",
    "BrokerSessionLostError",
    "BrokerUnavailableError",
    "ExecutionIdentity",
    "ExecutionIdentityProvider",
    "ExecutionReport",
    "HistorySource",
    "LiveStateStore",
    "MarketDataCalendarProvider",
    "MarketDataRouteOwner",
    "Notifier",
    "OrderAdapter",
    "OrderBelowVenueMinimumError",
    "OrderRejectedError",
    "OrderRequest",
    "OrderSignal",
    "PositionRequest",
    "StateStoreUnavailableError",
    "account_fingerprint",
]
