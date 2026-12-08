"""Stable public contracts for caller-owned Librae integrations.

Third-party packages should import protocols and value types from this module
instead of depending on engine-private implementation details.
"""

from typing import Protocol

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
