"""Durable runtime state for simulation and live execution.

The engine owns state transitions; stores only provide atomic load/save.
Broker order history is written separately from the active-order checkpoint so
completed orders do not make the checkpoint grow without bound.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from math import isfinite
from typing import Literal, Protocol

from librae.core import EPSILON
from librae.core.executor import PositionEvent
from librae.core.market_data import MarketDataSubscription
from librae.core.run_config import LiveMode
from librae.core.strategy import (
    OrderIntent,
    PortfolioWeights,
    PositionSide,
    PositionState,
    StrategyDecision,
)

from .execution_identity import ExecutionIdentity
from .executor import OrderRequest, OrderStatus


def _to_utc(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("runtime-state timestamps must be timezone-aware")
    return parsed.astimezone(UTC)


def _timestamps_from_dict(raw: dict, *, field: str) -> dict[str, datetime]:
    timestamps: dict[str, datetime] = {}
    for symbol, value in raw.items():
        timestamp = _to_utc(value)
        if timestamp is None:
            raise ValueError(f"{field}[{symbol!r}] must contain a timestamp")
        timestamps[str(symbol)] = timestamp
    return timestamps


# Bump whenever this document or a persisted nested dataclass changes shape
# or meaning. Old checkpoints are deliberately rejected instead of silently
# defaulted.
_STATE_SCHEMA_VERSION = 42
# The one exception: previous versions that lack only fields no build writing
# them recorded, which load empty, as that build's own restart would. Each bump
# decides afresh which of its previous versions are additive in the same way.
# Version 36 also lacks ``pending_trigger_at`` and ``last_trigger_at``, which
# only a run with ``decide_at`` writes, and no version 36 build ran one in sim
# or live. Versions 36 and 37 lack ``entered_groups``, which only a live run's
# queued order groups set, and neither ran live. Versions 36 to 38 lack each
# tracked order's ``not_before``, ``roll`` and ``roll_group_id``, which only a
# live roll sets, and none of them ran one. Versions 36 to 39 lack
# ``owed_roll_opens``, which none of them recorded; loaded empty, a series a
# roll left flat stays flat, as their own restart leaves it. Versions 36 to 40
# lack ``funding_bars``, which none of them recorded and only a sim has; loaded
# empty, a settlement unpaid at the restart is charged on the first bar after
# it, as their own restart charges it. Versions 36 to 41 lack
# ``pending_position_events``, which none of them recorded; loaded empty, an
# event undelivered at the restart is lost, as their own restart loses it.
_ADDITIVE_PREVIOUS_SCHEMA_VERSIONS: tuple[int, ...] = (36, 37, 38, 39, 40, 41)


def normalize_runtime_revision(
    runtime_revision: str | None,
    *,
    required: bool = False,
) -> str | None:
    """Normalize one caller-owned opaque runtime identity."""
    if runtime_revision is None:
        if required:
            raise ValueError("live mode requires a non-empty runtime_revision")
        return None
    if not isinstance(runtime_revision, str):
        raise TypeError("runtime_revision must be a string or None")
    normalized = runtime_revision.strip()
    if not normalized:
        raise ValueError("runtime_revision must be a non-empty string or None")
    return normalized


def describe_checkpoint_book(raw: Mapping[str, object]) -> str:
    """What a checkpoint document holds, for a refusal to say what giving it up would drop.

    It reads only what every document version has, so it also describes one
    this build cannot load.
    """
    positions = raw.get("positions")
    held = (
        ", ".join(
            f"{symbol} {item.get('side')} {item.get('quantity')}"
            for symbol, item in positions.items()
            if isinstance(item, Mapping)
        )
        if isinstance(positions, Mapping)
        else ""
    )
    text = f"The checkpoint of run {raw.get('run_id')} holds cash {raw.get('cash')} and " + (
        f"positions {held}" if held else "no positions"
    )
    if raw.get("mode") == "sim":
        text += "; --reset-state drops them and starts a new run from the configured cash"
    return text + "."


def _is_positive_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and isfinite(value)
        and value > 0
    )


def _is_positive_quantity(value: object) -> bool:
    return _is_positive_number(value) and value > EPSILON  # type: ignore[operator]


def _validate_quantities(symbol: str, raw: Mapping[str, object]) -> None:
    """Refuse a held or queued quantity no engine could have written.

    Checked on the stored values, before ``PositionState`` snaps them to a
    grid. The position holds more than the engine's zero tolerance
    (``EPSILON``). A queued exit quantity is part of a queued exit, so it
    needs the exit's reason, and it is such an amount no larger than the
    position.
    """
    held = raw.get("quantity")
    if not _is_positive_quantity(held):
        raise ValueError(f"position {symbol!r} holds {held!r}, which is not a positive quantity")
    queued = raw.get("pending_market_exit_quantity")
    if queued is None:
        return
    if raw.get("pending_market_exit_reason") is None:
        raise ValueError(f"position {symbol!r} queues an exit quantity without an exit reason")
    if not _is_positive_quantity(queued) or queued > held + EPSILON:  # type: ignore[operator]
        raise ValueError(
            f"position {symbol!r} queues an exit of {queued!r}, which is not a positive "
            f"quantity up to its {held!r}"
        )


def _position_event_to_dict(event: PositionEvent) -> dict:
    return asdict(event) | {
        "ts": event.ts.isoformat(),
        "entry_at": event.entry_at.isoformat() if event.entry_at else None,
    }


def _position_event_from_dict(raw: dict) -> PositionEvent:
    return PositionEvent(**raw | {"ts": _to_utc(raw["ts"]), "entry_at": _to_utc(raw["entry_at"])})


def _pending_decision_to_dict(decision: StrategyDecision) -> dict:
    """Serialize the two public strategy-decision variants explicitly."""
    if isinstance(decision, PortfolioWeights):
        return {
            "type": "portfolio_weights",
            "weights": {symbol: float(weight) for symbol, weight in decision.weights.items()},
            "reason": decision.reason,
        }
    if not isinstance(decision, list) or not all(
        isinstance(intent, OrderIntent) for intent in decision
    ):
        raise TypeError("pending_decision must be OrderIntents or PortfolioWeights")
    return {
        "type": "order_intents",
        "intents": [asdict(intent) for intent in decision],
    }


def _pending_decision_from_dict(raw: dict) -> StrategyDecision:
    """Restore a tagged strategy decision without guessing malformed shapes."""
    if not isinstance(raw, dict):
        raise TypeError("pending_decision must be an object")
    decision_type = raw.get("type")
    if decision_type == "order_intents":
        if set(raw) != {"type", "intents"}:
            raise ValueError("malformed order_intents pending decision")
        intents = raw["intents"]
        if not isinstance(intents, list) or not all(isinstance(item, dict) for item in intents):
            raise TypeError("order_intents pending decision requires a list of objects")
        return [OrderIntent(**item) for item in intents]
    if decision_type == "portfolio_weights":
        if set(raw) != {"type", "weights", "reason"}:
            raise ValueError("malformed portfolio_weights pending decision")
        if not isinstance(raw["weights"], dict):
            raise TypeError("portfolio_weights pending decision requires a weights object")
        return PortfolioWeights(weights=raw["weights"], reason=raw["reason"])
    raise ValueError(f"unknown pending decision type: {decision_type!r}")


@dataclass
class TrackedOrder:
    """A broker order plus the cumulative fill already applied locally."""

    request: OrderRequest
    placement_attempted: bool = False
    placement_attempted_at: datetime | None = None
    order_id: str = ""
    # WHY: status carries only what the broker reported, so it stays inside the
    # vocabulary the durable store constrains. Wanting to cancel is the
    # engine's own state and gets its own field -- unlike a broker-acknowledged
    # ``cancel_pending``, it permits another idempotent cancel-by-order-id call.
    status: OrderStatus = "submitted"
    cancel_requested: bool = False
    filled_quantity: float = 0.0
    filled_notional: float = 0.0
    commission: float = 0.0
    tax: float = 0.0
    executed_at: datetime | None = None
    # WHY: what a failed placement raised is for the order ledger only, so the
    # checkpoint document leaves it out and keeps its shape; see the
    # ``state_store`` contract in docs/architecture/run-configuration.md.
    error: str = ""
    # Not sent before then: every order queued for a rolled symbol's contract
    # switch waits for the switch bar's start.
    not_before: datetime | None = None
    # A leg of an engine roll. Its request names no group, so no rule judging
    # a group reaches it; ``roll_group_id`` is the group of the rolled
    # position, which the open leg's fill keeps. A flatten clears it on a
    # close still in flight, which then only closes.
    roll: bool = False
    roll_group_id: str | None = None

    def __post_init__(self) -> None:
        # WHY: every live order is prepared against a decision price; one
        # without it would leave its fills' shortfall silently unmeasured.
        if self.request.reference_price is None:
            raise ValueError("tracked order requires the decision reference_price")
        if self.not_before is not None and self.not_before.tzinfo is None:
            raise ValueError("not_before must be timezone-aware")
        if self.roll and (
            self.request.order_type != "market"
            or self.request.group_id is not None
            or self.request.contract_month is None
        ):
            raise ValueError("a roll leg is a market order on a dated contract, in no group")
        if self.roll_group_id is not None and not (
            self.roll and self.request.position_effect == "open"
        ):
            raise ValueError("only a roll's open leg keeps the rolled position's group")

    @property
    def implementation_shortfall(self) -> float | None:
        """Signed fill cost against the decision price, as a fraction of it.

        Uses the average price of everything filled so far. Positive is
        adverse for either side: a buy above, or a sell below, the reference.
        ``None`` until something fills.
        """
        if self.filled_quantity <= EPSILON:
            return None
        reference = self.request.reference_price
        assert reference is not None
        shortfall = (self.filled_notional / self.filled_quantity - reference) / reference
        return shortfall if self.request.side == "buy" else -shortfall

    def to_dict(self) -> dict:
        request = asdict(self.request)
        request["submitted_at"] = self.request.submitted_at.isoformat()
        return {
            "request": request,
            "placement_attempted": self.placement_attempted,
            "placement_attempted_at": (
                self.placement_attempted_at.isoformat() if self.placement_attempted_at else None
            ),
            "order_id": self.order_id,
            "status": self.status,
            "cancel_requested": self.cancel_requested,
            "filled_quantity": self.filled_quantity,
            "filled_notional": self.filled_notional,
            "commission": self.commission,
            "tax": self.tax,
            "executed_at": self.executed_at.isoformat() if self.executed_at else None,
            "not_before": self.not_before.isoformat() if self.not_before else None,
            "roll": self.roll,
            "roll_group_id": self.roll_group_id,
        }

    @classmethod
    def from_dict(cls, raw: dict, *, rolls: bool = True) -> TrackedOrder:
        """Restore one order; without ``rolls``, from a checkpoint version before live rolls."""
        request_raw = dict(raw["request"])
        request_raw["submitted_at"] = _to_utc(request_raw["submitted_at"])
        placement_attempted = bool(raw["placement_attempted"])
        placement_attempted_at = _to_utc(raw["placement_attempted_at"])
        if placement_attempted and placement_attempted_at is None:
            raise ValueError("placement-attempted order is missing placement_attempted_at")
        if not placement_attempted and placement_attempted_at is not None:
            raise ValueError("unattempted order cannot have placement_attempted_at")
        return cls(
            request=OrderRequest(**request_raw),
            placement_attempted=placement_attempted,
            placement_attempted_at=placement_attempted_at,
            order_id=str(raw["order_id"] or ""),
            status=raw["status"],
            cancel_requested=bool(raw.get("cancel_requested", False)),
            filled_quantity=float(raw["filled_quantity"]),
            filled_notional=float(raw["filled_notional"]),
            commission=float(raw["commission"]),
            tax=float(raw["tax"]),
            executed_at=_to_utc(raw["executed_at"]),
            not_before=_to_utc(raw["not_before"]) if rolls else None,
            roll=bool(raw["roll"]) if rolls else False,
            roll_group_id=(
                str(raw["roll_group_id"]) if rolls and raw["roll_group_id"] is not None else None
            ),
        )


@dataclass
class LiveRebalance:
    """Restartable live target execution using one confirmed leg at a time."""

    targets: PortfolioWeights
    reference_prices: dict[str, float]
    reference_volumes: dict[str, float | None]
    lagged_adv_by_symbol: dict[str, float]
    decided_at: datetime
    next_sequence: int = 0
    execution_bar_ts: datetime | None = None
    delay_bars: int = 0
    filled_bar_quantity_by_symbol: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "targets": {"weights": dict(self.targets.weights), "reason": self.targets.reason},
            "reference_prices": self.reference_prices,
            # A NaN volume is missing, as None is, and JSON has no NaN.
            "reference_volumes": {
                symbol: (volume if volume is not None and isfinite(volume) else None)
                for symbol, volume in self.reference_volumes.items()
            },
            "lagged_adv_by_symbol": self.lagged_adv_by_symbol,
            "decided_at": self.decided_at.isoformat(),
            "next_sequence": self.next_sequence,
            "execution_bar_ts": (
                self.execution_bar_ts.isoformat() if self.execution_bar_ts else None
            ),
            "delay_bars": self.delay_bars,
            "filled_bar_quantity_by_symbol": self.filled_bar_quantity_by_symbol,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> LiveRebalance:
        targets = PortfolioWeights(**raw["targets"])
        decided_at = _to_utc(raw["decided_at"])
        if decided_at is None:
            raise ValueError("live rebalance is missing decided_at")
        next_sequence = int(raw["next_sequence"])
        if next_sequence < 0:
            raise ValueError("live rebalance next_sequence must be non-negative")
        delay_bars = int(raw["delay_bars"])
        if delay_bars < 0:
            raise ValueError("live rebalance delay_bars must be non-negative")
        return cls(
            targets=targets,
            reference_prices={
                str(symbol): float(price) for symbol, price in raw["reference_prices"].items()
            },
            reference_volumes={
                str(symbol): (float(volume) if volume is not None else None)
                for symbol, volume in raw["reference_volumes"].items()
            },
            lagged_adv_by_symbol={
                str(symbol): float(value) for symbol, value in raw["lagged_adv_by_symbol"].items()
            },
            decided_at=decided_at,
            next_sequence=next_sequence,
            execution_bar_ts=_to_utc(raw["execution_bar_ts"]),
            delay_bars=delay_bars,
            filled_bar_quantity_by_symbol={
                str(symbol): float(quantity)
                for symbol, quantity in raw["filled_bar_quantity_by_symbol"].items()
            },
        )


@dataclass(frozen=True)
class PendingFlatten:
    """A flatten whose exits wait until the venue confirms its halt's cancels ended."""

    reason: str
    title: str
    detail: str

    def to_dict(self) -> dict:
        return {"reason": self.reason, "title": self.title, "detail": self.detail}

    @classmethod
    def from_dict(cls, raw: dict) -> PendingFlatten:
        return cls(reason=str(raw["reason"]), title=str(raw["title"]), detail=str(raw["detail"]))


@dataclass(frozen=True)
class OwedRollOpen:
    """The open leg a live roll owes a series its filled close left flat: the
    closed position's side, quantity and group."""

    side: Literal["long", "short"]
    quantity: float
    group_id: str | None = None

    def __post_init__(self) -> None:
        if self.side not in ("long", "short"):
            raise ValueError(f"an owed roll open is long or short, not {self.side!r}")
        if not _is_positive_quantity(self.quantity):
            raise ValueError(f"an owed roll open of {self.quantity!r} is not a positive quantity")

    def to_dict(self) -> dict:
        return {"side": self.side, "quantity": self.quantity, "group_id": self.group_id}

    @classmethod
    def from_dict(cls, raw: dict) -> OwedRollOpen:
        group_id = raw["group_id"]
        return cls(
            side=raw["side"],
            quantity=raw["quantity"],
            group_id=str(group_id) if group_id is not None else None,
        )


# The bars a sim keeps for funding settlements it has not read yet, per
# perpetual. A minute run holds 480 between settlements 8 hours apart, and this
# rides out more than a day without the venue's funding history; past it the
# oldest is dropped, so a history that never answers cannot grow the checkpoint
# without limit.
MAX_FUNDING_BARS = 2_000


@dataclass(frozen=True, slots=True)
class FundingBar:
    """What a funding settlement in one bar is charged on, however late it is read.

    The position the bar's fills left and the bar's price. ``payments`` counts
    what the bar has been charged, which tells its payments' times apart.
    """

    side: PositionSide
    quantity: float
    mark_price: float
    entry_at: datetime
    group_id: str | None = None
    payments: int = 0

    def __post_init__(self) -> None:
        if self.side not in ("long", "short"):
            raise ValueError(f"a funding bar is long or short, not {self.side!r}")
        if not _is_positive_quantity(self.quantity) or not _is_positive_number(self.mark_price):
            raise ValueError(
                f"a funding bar of {self.quantity!r} at {self.mark_price!r} is not a "
                "positive quantity at a positive price"
            )
        if type(self.payments) is not int or self.payments < 0:
            raise ValueError(f"a funding bar cannot have been charged {self.payments!r} times")

    def to_dict(self) -> dict:
        return {**asdict(self), "entry_at": self.entry_at.isoformat()}

    @classmethod
    def from_dict(cls, raw: dict) -> FundingBar:
        entry_at = _to_utc(raw["entry_at"])
        if entry_at is None:
            raise ValueError("a funding bar requires its position's entry_at")
        return cls(
            side=raw["side"],
            quantity=raw["quantity"],
            mark_price=raw["mark_price"],
            entry_at=entry_at,
            group_id=str(raw["group_id"]) if raw["group_id"] is not None else None,
            payments=raw["payments"],
        )


@dataclass
class LiveRuntimeState:
    """One restartable strategy deployment checkpoint."""

    state_key: str
    run_id: str
    config_hash: str
    mode: LiveMode
    account_id: str
    cash: float
    execution_identity: ExecutionIdentity | None = None
    runtime_revision: str | None = None
    positions: dict[str, PositionState] = field(default_factory=dict)
    last_prices: dict[str, float] = field(default_factory=dict)
    last_cycle_ts: datetime | None = None
    last_execution_bar_ts: dict[str, datetime] = field(default_factory=dict)
    execution_bar_filled_quantities: dict[str, float] = field(default_factory=dict)
    last_feature_as_of: datetime | None = None
    last_bar_ts: dict[str, datetime] = field(default_factory=dict)
    last_financing_ts: dict[str, datetime] = field(default_factory=dict)
    # Every funding settlement at or before this time has been paid, came
    # before the first bar the run charged, or fell in a bar dropped from
    # ``funding_bars``. The settlements themselves are not kept: a restart
    # fetches them again, and this alone keeps any from being paid twice.
    last_funding_settled_at: dict[str, datetime] = field(default_factory=dict)
    # Simulation only. Each perpetual's bars, by start, that end after that
    # time, None where the bar left no position: a settlement read bars late
    # is charged on its own bar.
    funding_bars: dict[str, dict[datetime, FundingBar | None]] = field(default_factory=dict)
    pending_decision: StrategyDecision = field(default_factory=list)
    # Bar timestamp each pending intent FIRST rested on, keyed by symbol
    # (validate_strategy_decision allows one intent per symbol, or a reversal
    # pair whose market legs cannot rest). A resting "day" limit expires
    # against the session it first rested in, not the one that emitted it — a
    # decision is emitted on one bar and first executable on the next. Only set
    # once an intent has actually rested, and it has to survive a restart along
    # with the intent itself.
    pending_resting_since: dict[str, datetime] = field(default_factory=dict)
    # Simulation only. When each pending intent was decided, keyed by symbol
    # (a whole-book target under every symbol), and when a drawdown breach
    # decided on a bar queued each held symbol's exit: either fills on its
    # symbol's first bar that starts at or after then. And the event each
    # pending intent was decided on, which deciding that event again replaces.
    pending_decided_at: dict[str, datetime] = field(default_factory=dict)
    pending_decided_on: dict[str, datetime] = field(default_factory=dict)
    market_exit_decided_at: dict[str, datetime] = field(default_factory=dict)
    # With ``decide_at``: the decision time each pending intent was decided
    # at, keyed by symbol (a whole-book target under every symbol); one that
    # has not reached the executor by the first bar starting at its session's
    # close is cancelled, never filled in a later session. And the last
    # decision time fired or passed over; a new run starts it at its first
    # bar, so no earlier time fires.
    pending_trigger_at: dict[str, datetime] = field(default_factory=dict)
    last_trigger_at: datetime | None = None
    # Audit rows the runtime accepted but the database has not acknowledged.
    # Lands with the watermark it belongs to, so a crash between the two
    # replays the row rather than losing it.
    pending_ohlcv: list[PendingOhlcvDelivery] = field(default_factory=list)
    active_orders: list[TrackedOrder] = field(default_factory=list)
    live_rebalance: LiveRebalance | None = None
    equity_peak: float = 0.0
    prev_equity: float = 0.0
    # The latest equity point's timestamp, the equity its period return was
    # taken against and the notional its turnover counted, which that point
    # keeps when it is written again; and the notional traded since it.
    prev_equity_ts: datetime | None = None
    prev_equity_base: float | None = None
    prev_equity_traded_notional: float = 0.0
    pending_traded_notional: float = 0.0
    status_window_equity: float = 0.0
    trade_count: int = 0
    # The number of the last position event of a fill this checkpoint holds.
    event_sequence: int = 0
    # Live only: those events a sink that takes one twice has not accepted, each
    # with its number, oldest first. Lands with the fills themselves, so a crash
    # before the sink has them offers them again rather than losing them.
    pending_position_events: list[tuple[PositionEvent, int]] = field(default_factory=list)
    period_index: int = 0
    status_period_count: int = 0
    halted: bool = False
    # Simulation only: the account is in margin call, opening and adding
    # nothing until the reductions queued on its positions fill and its equity
    # covers maintenance margin again. Not a halt.
    margin_call_active: bool = False
    pending_flatten: PendingFlatten | None = None
    # The bar the last target rebalance stopped on, which no decision replans,
    # and the symbols whose rebalance leg last ended unfilled with no fill since.
    rebalance_stopped_at: datetime | None = None
    failed_rebalance_symbols: list[str] = field(default_factory=list)
    entries_paused: bool = False
    # Queued groups that have sent no leg yet, so the entry checks still judge them.
    unstarted_groups: list[str] = field(default_factory=list)
    # Queued groups that have sent an entry, which their other entries hedge.
    entered_groups: list[str] = field(default_factory=list)
    adv_session_labels: dict[str, str] = field(default_factory=dict)
    adv_filled_quantities: dict[str, float] = field(default_factory=dict)
    # Live: the series whose roll's close filled and left them flat, with the
    # open each is owed until a fill of the series puts a position on again.
    owed_roll_opens: dict[str, OwedRollOpen] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.account_id, str) or not self.account_id:
            raise ValueError("live runtime state requires a non-empty account_id")
        self.runtime_revision = normalize_runtime_revision(
            self.runtime_revision,
            required=self.mode == "live",
        )
        if len(self.pending_ohlcv) > MAX_PENDING_OHLCV:
            raise ValueError(
                f"pending_ohlcv exceeds the durable bound of {MAX_PENDING_OHLCV}; "
                "an unavailable database must surface as terminal runtime health "
                "rather than growing the checkpoint without limit"
            )
        if self.mode == "live" and self.execution_identity is None:
            raise ValueError("live runtime state requires an execution_identity")
        if self.mode != "live" and self.execution_identity is not None:
            raise ValueError("simulation runtime state cannot carry an execution_identity")
        self.last_feature_as_of = _to_utc(self.last_feature_as_of)
        self.prev_equity_ts = _to_utc(self.prev_equity_ts)
        if any(
            not isfinite(value)
            for value in (
                self.cash,
                self.equity_peak,
                self.prev_equity,
                self.prev_equity_base if self.prev_equity_base is not None else 0.0,
                self.prev_equity_traded_notional,
                self.pending_traded_notional,
                self.status_window_equity,
            )
        ):
            raise ValueError("live runtime account values must be finite")

    def to_dict(self) -> dict:
        positions: dict[str, dict] = {}
        for symbol, position in self.positions.items():
            item = asdict(position)
            item["entry_at"] = position.entry_at.isoformat()
            positions[symbol] = item
        return {
            "schema_version": _STATE_SCHEMA_VERSION,
            "state_key": self.state_key,
            "run_id": self.run_id,
            "config_hash": self.config_hash,
            "mode": self.mode,
            "account_id": self.account_id,
            "execution_identity": (
                self.execution_identity.to_dict() if self.execution_identity else None
            ),
            "runtime_revision": self.runtime_revision,
            "cash": self.cash,
            "positions": positions,
            "last_prices": self.last_prices,
            "last_cycle_ts": self.last_cycle_ts.isoformat() if self.last_cycle_ts else None,
            "last_execution_bar_ts": {
                symbol: timestamp.isoformat()
                for symbol, timestamp in self.last_execution_bar_ts.items()
            },
            "execution_bar_filled_quantities": self.execution_bar_filled_quantities,
            "last_feature_as_of": (
                self.last_feature_as_of.isoformat() if self.last_feature_as_of else None
            ),
            "last_bar_ts": {
                symbol: timestamp.isoformat() for symbol, timestamp in self.last_bar_ts.items()
            },
            "last_financing_ts": {
                symbol: timestamp.isoformat()
                for symbol, timestamp in self.last_financing_ts.items()
            },
            "last_funding_settled_at": {
                symbol: timestamp.isoformat()
                for symbol, timestamp in self.last_funding_settled_at.items()
            },
            "funding_bars": {
                symbol: {
                    start.isoformat(): bar.to_dict() if bar is not None else None
                    for start, bar in bars.items()
                }
                for symbol, bars in self.funding_bars.items()
            },
            "pending_decision": _pending_decision_to_dict(self.pending_decision),
            "pending_ohlcv": [pending.to_dict() for pending in self.pending_ohlcv],
            "pending_resting_since": {
                symbol: timestamp.isoformat()
                for symbol, timestamp in self.pending_resting_since.items()
            },
            "pending_decided_at": {
                symbol: timestamp.isoformat()
                for symbol, timestamp in self.pending_decided_at.items()
            },
            "pending_decided_on": {
                symbol: timestamp.isoformat()
                for symbol, timestamp in self.pending_decided_on.items()
            },
            "market_exit_decided_at": {
                symbol: timestamp.isoformat()
                for symbol, timestamp in self.market_exit_decided_at.items()
            },
            "pending_trigger_at": {
                symbol: timestamp.isoformat()
                for symbol, timestamp in self.pending_trigger_at.items()
            },
            "last_trigger_at": self.last_trigger_at.isoformat() if self.last_trigger_at else None,
            "active_orders": [order.to_dict() for order in self.active_orders],
            "live_rebalance": self.live_rebalance.to_dict() if self.live_rebalance else None,
            "equity_peak": self.equity_peak,
            "prev_equity": self.prev_equity,
            "prev_equity_ts": self.prev_equity_ts.isoformat() if self.prev_equity_ts else None,
            "prev_equity_base": self.prev_equity_base,
            "prev_equity_traded_notional": self.prev_equity_traded_notional,
            "pending_traded_notional": self.pending_traded_notional,
            "status_window_equity": self.status_window_equity,
            "trade_count": self.trade_count,
            "event_sequence": self.event_sequence,
            "pending_position_events": [
                {"sequence": sequence, "event": _position_event_to_dict(event)}
                for event, sequence in self.pending_position_events
            ],
            "period_index": self.period_index,
            "status_period_count": self.status_period_count,
            "halted": self.halted,
            "margin_call_active": self.margin_call_active,
            "pending_flatten": self.pending_flatten.to_dict() if self.pending_flatten else None,
            "rebalance_stopped_at": (
                self.rebalance_stopped_at.isoformat() if self.rebalance_stopped_at else None
            ),
            "failed_rebalance_symbols": list(self.failed_rebalance_symbols),
            "entries_paused": self.entries_paused,
            "unstarted_groups": list(self.unstarted_groups),
            "entered_groups": list(self.entered_groups),
            "adv_session_labels": self.adv_session_labels,
            "adv_filled_quantities": self.adv_filled_quantities,
            "owed_roll_opens": {
                symbol: owed.to_dict() for symbol, owed in self.owed_roll_opens.items()
            },
        }

    @classmethod
    def from_dict(cls, raw: dict) -> LiveRuntimeState:
        try:
            return cls._parse(raw)
        except ValueError as exc:
            reason = str(exc).rstrip(".")
            raise ValueError(f"{reason}. {describe_checkpoint_book(raw)}") from exc

    @classmethod
    def _parse(cls, raw: dict) -> LiveRuntimeState:
        schema_version = raw.get("schema_version")
        if (
            schema_version != _STATE_SCHEMA_VERSION
            and schema_version not in _ADDITIVE_PREVIOUS_SCHEMA_VERSIONS
        ):
            raise ValueError(
                "unsupported live runtime-state checkpoint: this build writes "
                f"version {_STATE_SCHEMA_VERSION}, the stored document is "
                f"{schema_version!r}. This document is not migrated "
                "automatically: it holds positions, cash, in-flight orders "
                "and the halted flag, so a defaulted field would let the local "
                "book disagree with the broker. Stop flat and start a new "
                "checkpoint, or migrate the stored document externally after "
                "reconciling it; see the live migration procedure in "
                "docs/guides/optional-infrastructure.md. This is the checkpoint "
                "document version, not the database schema revision; upgrading "
                "the database schema does not transform a stored checkpoint."
            )
        positions = {}
        for symbol, item in raw["positions"].items():
            position_raw = dict(item)
            position_raw["entry_at"] = _to_utc(position_raw["entry_at"])
            _validate_quantities(symbol, position_raw)
            positions[symbol] = PositionState(**position_raw)
        return cls(
            state_key=str(raw["state_key"]),
            run_id=str(raw["run_id"]),
            config_hash=str(raw["config_hash"]),
            mode=raw["mode"],
            account_id=str(raw["account_id"]),
            execution_identity=(
                ExecutionIdentity.from_dict(raw["execution_identity"])
                if raw["execution_identity"] is not None
                else None
            ),
            runtime_revision=raw["runtime_revision"],
            cash=float(raw["cash"]),
            positions=positions,
            last_prices={str(symbol): float(price) for symbol, price in raw["last_prices"].items()},
            last_cycle_ts=_to_utc(raw["last_cycle_ts"]),
            last_execution_bar_ts=_timestamps_from_dict(
                raw["last_execution_bar_ts"],
                field="last_execution_bar_ts",
            ),
            execution_bar_filled_quantities={
                str(symbol): float(quantity)
                for symbol, quantity in raw["execution_bar_filled_quantities"].items()
            },
            last_feature_as_of=_to_utc(raw["last_feature_as_of"]),
            last_bar_ts=_timestamps_from_dict(raw["last_bar_ts"], field="last_bar_ts"),
            last_financing_ts=_timestamps_from_dict(
                raw["last_financing_ts"],
                field="last_financing_ts",
            ),
            last_funding_settled_at=_timestamps_from_dict(
                raw["last_funding_settled_at"], field="last_funding_settled_at"
            ),
            funding_bars=(
                {
                    str(symbol): {
                        start: FundingBar.from_dict(bars[at]) if bars[at] is not None else None
                        for at, start in _timestamps_from_dict(
                            {at: at for at in bars}, field="funding_bars"
                        ).items()
                    }
                    for symbol, bars in raw["funding_bars"].items()
                }
                if schema_version > 40
                else {}
            ),
            pending_decision=_pending_decision_from_dict(raw["pending_decision"]),
            pending_ohlcv=[PendingOhlcvDelivery.from_dict(item) for item in raw["pending_ohlcv"]],
            pending_resting_since=_timestamps_from_dict(
                raw["pending_resting_since"], field="pending_resting_since"
            ),
            pending_decided_at=_timestamps_from_dict(
                raw["pending_decided_at"], field="pending_decided_at"
            ),
            pending_decided_on=_timestamps_from_dict(
                raw["pending_decided_on"], field="pending_decided_on"
            ),
            market_exit_decided_at=_timestamps_from_dict(
                raw["market_exit_decided_at"], field="market_exit_decided_at"
            ),
            pending_trigger_at=(
                _timestamps_from_dict(raw["pending_trigger_at"], field="pending_trigger_at")
                if schema_version > 36
                else {}
            ),
            last_trigger_at=_to_utc(raw["last_trigger_at"]) if schema_version > 36 else None,
            active_orders=[
                TrackedOrder.from_dict(item, rolls=schema_version > 38)
                for item in raw["active_orders"]
            ],
            live_rebalance=(
                LiveRebalance.from_dict(raw["live_rebalance"])
                if raw["live_rebalance"] is not None
                else None
            ),
            equity_peak=float(raw["equity_peak"]),
            prev_equity=float(raw["prev_equity"]),
            prev_equity_ts=_to_utc(raw["prev_equity_ts"]),
            prev_equity_base=(
                float(raw["prev_equity_base"]) if raw["prev_equity_base"] is not None else None
            ),
            prev_equity_traded_notional=float(raw["prev_equity_traded_notional"]),
            pending_traded_notional=float(raw["pending_traded_notional"]),
            status_window_equity=float(raw["status_window_equity"]),
            trade_count=int(raw["trade_count"]),
            event_sequence=int(raw["event_sequence"]),
            pending_position_events=(
                [
                    (_position_event_from_dict(item["event"]), int(item["sequence"]))
                    for item in raw["pending_position_events"]
                ]
                if schema_version > 41
                else []
            ),
            period_index=int(raw["period_index"]),
            status_period_count=int(raw["status_period_count"]),
            halted=bool(raw["halted"]),
            margin_call_active=bool(raw["margin_call_active"]),
            pending_flatten=(
                PendingFlatten.from_dict(raw["pending_flatten"])
                if raw["pending_flatten"] is not None
                else None
            ),
            rebalance_stopped_at=_to_utc(raw["rebalance_stopped_at"]),
            failed_rebalance_symbols=[str(symbol) for symbol in raw["failed_rebalance_symbols"]],
            entries_paused=bool(raw["entries_paused"]),
            unstarted_groups=[str(group_id) for group_id in raw["unstarted_groups"]],
            entered_groups=(
                [str(group_id) for group_id in raw["entered_groups"]] if schema_version > 37 else []
            ),
            adv_session_labels={
                str(symbol): str(label) for symbol, label in raw["adv_session_labels"].items()
            },
            adv_filled_quantities={
                str(symbol): float(quantity)
                for symbol, quantity in raw["adv_filled_quantities"].items()
            },
            owed_roll_opens=(
                {
                    str(symbol): OwedRollOpen.from_dict(item)
                    for symbol, item in raw["owed_roll_opens"].items()
                }
                if schema_version > 39
                else {}
            ),
        )


# Bounded so an unavailable database cannot grow the checkpoint without limit.
# Sized to cover a long outage for a realistic universe at intraday cadence
# while staying small next to the positions and orders in the same document;
# crossing it is terminal runtime health, not a silent drop.
MAX_PENDING_OHLCV = 2_000


@dataclass(frozen=True, slots=True)
class PendingOhlcvDelivery:
    """One audit row accepted by the runtime but not yet acknowledged.

    The runtime advances its watermark and lands the checkpoint before the
    audit write is attempted, so without this record a failed write would be
    lost outright: the writer treats an equal row version as an idempotent
    no-op, and nothing else re-delivers it. Carrying the pending row in the
    same checkpoint makes the queue land atomically with the watermark it
    belongs to.

    ``identity`` is the exact subscription, the bar timestamp, and the row
    version. A correction shares its timestamp with the bar it replaces, so
    the version is what makes the two distinct.

    ``observed_at`` rides along so a replay records when the row was received,
    not when the database came back.
    """

    subscription: MarketDataSubscription
    ts: datetime
    available_at: datetime
    observed_at: datetime
    bar: dict[str, float]

    @property
    def identity(self) -> tuple[tuple[str, ...], str, str]:
        subscription = self.subscription.to_dict()
        return (
            tuple(subscription[field] for field in sorted(subscription)),
            self.ts.isoformat(),
            self.available_at.isoformat(),
        )

    def to_dict(self) -> dict:
        return {
            "subscription": self.subscription.to_dict(),
            "ts": self.ts.isoformat(),
            "available_at": self.available_at.isoformat(),
            "observed_at": self.observed_at.isoformat(),
            # JSON has no NaN, so a missing value (unreported volume) is null.
            "bar": {
                key: (float(value) if isfinite(value) else None) for key, value in self.bar.items()
            },
        }

    @classmethod
    def from_dict(cls, raw: dict) -> PendingOhlcvDelivery:
        ts = _to_utc(raw["ts"])
        available_at = _to_utc(raw["available_at"])
        observed_at = _to_utc(raw["observed_at"])
        if ts is None or available_at is None or observed_at is None:
            raise ValueError("pending OHLCV delivery requires ts, available_at and observed_at")
        return cls(
            subscription=MarketDataSubscription.from_dict(raw["subscription"]),
            ts=ts,
            available_at=available_at,
            observed_at=observed_at,
            bar={
                str(key): float(value) if value is not None else float("nan")
                for key, value in raw["bar"].items()
            },
        )


@dataclass(frozen=True, slots=True)
class HaltResetReadiness:
    """Whether a halted run may start a new risk epoch, and why not.

    Structured rather than a bare exception so an operator and health tooling
    read the same answer, and so the blocking cause survives into an audit
    record instead of only into a traceback.
    """

    ready: bool
    reason: str | None = None
    blocking_symbols: tuple[str, ...] = ()
    required_action: str = ""


class StateStoreUnavailableError(Exception):
    """A save ended before the store judged its rows: a timeout or lost connection.

    A store raises it, chained from the driver error, so the engine treats
    the failure as an outage and keeps every row for the next checkpoint. Any
    other error from a save that carried rows may be a refusal of one row,
    which the engine drops once the snapshot alone still lands; a timeout
    there would drop a row the store never refused.
    """


class LiveStateStore(Protocol):
    """Minimal persistence boundary used by ``LiveTrader``.

    ``restart_durable`` is the capability an order-capable live run requires:
    whether this store's writes survive the process. The persistence methods
    alone cannot express it — a dictionary satisfies them — so a live runner
    had no way to tell production storage from a test double, and the gap only
    showed after a crash, with the book gone and the broker still holding
    positions. Declaring nothing means not durable: silence is not a claim.
    """

    restart_durable: bool

    def load(self, state_key: str) -> LiveRuntimeState | None: ...

    def save(
        self,
        state: LiveRuntimeState,
        orders: Sequence[TrackedOrder] = (),
    ) -> None: ...

    def acquire_lease(self, state_key: str) -> bool: ...

    def release_lease(self, state_key: str) -> None: ...


class MemoryLiveStateStore:
    """Process-local store for deterministic tests; not restart durability.

    ``restart_durable_for_tests`` exists so a test can exercise the live path
    without a database. It is deliberately verbose and greppable: production
    storage must never acquire durability by accident, and the flag names the
    only reason to set it.
    """

    def __init__(self, *, restart_durable_for_tests: bool = False) -> None:
        self.restart_durable = bool(restart_durable_for_tests)
        self._states: dict[str, LiveRuntimeState] = {}
        self.orders: dict[str, TrackedOrder] = {}
        self._leases: set[str] = set()

    def load(self, state_key: str) -> LiveRuntimeState | None:
        state = self._states.get(state_key)
        return deepcopy(state) if state else None

    def save(
        self,
        state: LiveRuntimeState,
        orders: Sequence[TrackedOrder] = (),
    ) -> None:
        self._states[state.state_key] = deepcopy(state)
        for order in orders:
            stored = deepcopy(order)
            previous = self.orders.get(order.request.client_order_id)
            if not stored.error and previous is not None:
                stored.error = previous.error
            self.orders[order.request.client_order_id] = stored

    def acquire_lease(self, state_key: str) -> bool:
        if state_key in self._leases:
            return False
        self._leases.add(state_key)
        return True

    def release_lease(self, state_key: str) -> None:
        self._leases.discard(state_key)
