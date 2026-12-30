"""Execution layer — separates trade execution from engine logic.

Contains:
- simulate_fill(): pure function for simulated fills
- _size_position(): position sizing using all available margin
- calc_trade_pnl(): shared PnL calculation for backtest + live
- scale_into_position(): add to existing position (weighted avg)
- reduce_position(): shrink position after partial close
- close_position(): full or partial close with correct proceeds
- execute_order_intents(): deterministic simulated action loop and live request planner
- TradePnL: PnL breakdown dataclass

Position sizing is the strategy's responsibility (set OrderIntent.quantity).
If strategy doesn't specify quantity, executor uses all available margin
for initial entries only. Scaling requires explicit quantity.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Container, Iterable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, fields, replace
from datetime import datetime
from math import isfinite
from typing import Literal

import numpy as np

from librae.core import EPSILON

from .cost_model import CostModel
from .margin import (
    REASON_BRACKET_EXCEEDED,
    REASON_LIQUIDATION,
    MarginSpec,
    bracket_room,
    calc_available_margin,
    count_closes_toward_call,
    entry_requirement,
    initial_requirement,
)
from .market_data import CAN_BUY_COLUMN, CAN_SELL_COLUMN, PREVIOUS_CONTRACT_OPEN_COLUMN
from .run_config import RebalanceResidualPolicy
from .strategy import (
    RESTING_TIME_IN_FORCE,
    Fill,
    OrderIntent,
    PortfolioWeights,
    Position,
    PositionEventType,
    PositionSide,
    PositionState,
    StrategyDecision,
    TimeInForce,
)
from .utils import near_quantity_grid, on_quantity_grid

logger = logging.getLogger(__name__)

# Canonical event_type="close"/"reduce" reasons — engine-generated (not
# strategy-chosen) exits use these exact strings so DB records stay queryable
# without free-text drift. Strategy-chosen closes may use any reason string.
REASON_STOP_LOSS = "stop_loss"
REASON_TAKE_PROFIT = "take_profit"
# Reserved for the end-of-run liquidation: financing attribution reads it to
# order that close after the final bar's accrual (FinancingLifecycleEvent).
REASON_FORCE_CLOSE = "force_close"
REASON_DRAWDOWN_BREACH = "drawdown_breach"
# Live only: the exits of LiveTrader.request_flatten.
REASON_OPERATOR_FLATTEN = "operator_flatten"
# Both legs of a roll: the close of the expiring contract and the open of the next.
REASON_ROLL = "roll"


class ExecutionUnavailableError(ValueError):
    """A deterministic batch cannot execute on this bar; a later one may.

    The category, not any one member of it, is what the engine's bounded
    rebalance deferral catches, so a new reason for "not on this bar" reaches
    the same retry without the loop learning about it. Exhausting the bound --
    including its zero default -- is what makes the condition fatal.

    ``symbols`` names what blocked the batch, for the deferral log and the
    bound-exhaustion message; each subclass owns the wording of why.
    """

    def __init__(self, symbols: list[str], message: str) -> None:
        self.symbols = tuple(sorted(symbols))
        super().__init__(message)


class ExecutionPriceUnavailableError(ExecutionUnavailableError):
    """A deterministic batch cannot resolve every required execution price."""

    def __init__(self, symbols: list[str]) -> None:
        joined = ", ".join(sorted(symbols))
        super().__init__(symbols, f"rebalance requires a valid execution price for {joined}")


class ExecutionSideUnavailableError(ExecutionUnavailableError):
    """A deterministic batch requires a market side unavailable on this bar."""

    def __init__(self, symbols: list[str]) -> None:
        joined = ", ".join(sorted(symbols))
        super().__init__(symbols, f"rebalance order side is not tradable for {joined}")


class ExecutionLiquidityUnavailableError(ExecutionUnavailableError):
    """A deterministic batch exhausted this completed bar's capacity."""

    def __init__(self, symbols: list[str]) -> None:
        joined = ", ".join(sorted(symbols))
        super().__init__(symbols, f"rebalance has no remaining liquidity for {joined}")


class AmbiguousBarOrderingError(ExecutionUnavailableError):
    """This bar cannot order a triggered protection against a non-open fill."""

    def __init__(self, symbols: list[str]) -> None:
        joined = ", ".join(sorted(symbols))
        super().__init__(
            symbols,
            "ambiguous same-bar ordering between non-open pending execution "
            f"and triggered protection for {joined}",
        )


def _intent_order_side(
    intent: OrderIntent,
    position_side: PositionSide | None,
) -> Literal["buy", "sell"] | None:
    if intent.action == "long":
        return "buy"
    if intent.action == "short":
        return "sell"
    if intent.action == "close" and position_side is not None:
        return "sell" if position_side == "long" else "buy"
    return None


def order_side_is_tradable(
    bar: Mapping[str, object],
    order_side: Literal["buy", "sell"],
) -> bool:
    """Return normalized side tradability without inferring broker rules.

    The data source owns market-specific facts such as price limits, halts,
    auctions, and empty books. The executor consumes only their common result.
    """
    field = CAN_BUY_COLUMN if order_side == "buy" else CAN_SELL_COLUMN
    has_buy = CAN_BUY_COLUMN in bar
    has_sell = CAN_SELL_COLUMN in bar
    if has_buy != has_sell:
        raise ValueError("bar must provide can_buy and can_sell together")
    if not has_buy:
        return True
    value = bar[field]
    if not isinstance(value, (bool, np.bool_)):
        raise ValueError(f"bar {field} must be boolean")
    return bool(value)


def calculate_signed_position_notionals(
    positions: dict[str, PositionState],
    *,
    prices: Mapping[str, float],
    get_cost_model: Callable[[str], CostModel],
) -> dict[str, float]:
    """Return signed market notional per position at one explicit snapshot."""
    if not positions:
        return {}
    missing_prices = sorted(set(positions) - set(prices))
    if missing_prices:
        raise ValueError(f"portfolio exposure validation is missing prices for {missing_prices}")
    invalid_prices = sorted(
        symbol
        for symbol in positions
        if not isfinite(float(prices[symbol])) or float(prices[symbol]) <= 0
    )
    if invalid_prices:
        raise ValueError(f"portfolio exposure validation has invalid prices for {invalid_prices}")
    return {
        symbol: (
            float(prices[symbol])
            * position.quantity
            * get_cost_model(symbol).multiplier
            * side_multiplier(position.side)
        )
        for symbol, position in positions.items()
    }


def calculate_position_weights(
    positions: dict[str, PositionState],
    equity: float,
    *,
    prices: Mapping[str, float],
    get_cost_model: Callable[[str], CostModel],
) -> dict[str, float]:
    """Return signed position weights using the canonical exposure formula."""
    if equity <= EPSILON:
        return {symbol: 0.0 for symbol in positions}
    return {
        symbol: signed_notional / equity
        for symbol, signed_notional in calculate_signed_position_notionals(
            positions,
            prices=prices,
            get_cost_model=get_cost_model,
        ).items()
    }


def _portfolio_risk_values(
    cash: float,
    positions: dict[str, PositionState],
    *,
    prices: Mapping[str, float],
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
) -> tuple[float, float, float]:
    """Return equity, gross notional, and absolute net notional."""
    signed_notionals = calculate_signed_position_notionals(
        positions,
        prices=prices,
        get_cost_model=get_cost_model,
    )
    equity, _ = calc_equity(
        cash,
        positions,
        get_price=lambda symbol, _position: prices[symbol],
        get_cost_model=get_cost_model,
        is_spot=is_spot,
    )
    return (
        equity,
        sum(abs(notional) for notional in signed_notionals.values()),
        abs(sum(signed_notionals.values())),
    )


def validate_exposure_transition(
    *,
    positions_before: dict[str, PositionState],
    cash_before: float,
    positions_after: dict[str, PositionState],
    cash_after: float,
    prices: Mapping[str, float],
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    max_gross_exposure: float | None,
    max_net_exposure: float | None,
) -> None:
    """Reject a decision batch that worsens an already-breached exposure limit."""
    if max_gross_exposure is None and max_net_exposure is None:
        return
    equity_before, gross_notional_before, net_notional_before = _portfolio_risk_values(
        cash_before,
        positions_before,
        prices=prices,
        get_cost_model=get_cost_model,
        is_spot=is_spot,
    )
    equity_after, gross_notional_after, net_notional_after = _portfolio_risk_values(
        cash_after,
        positions_after,
        prices=prices,
        get_cost_model=get_cost_model,
        is_spot=is_spot,
    )
    if equity_before <= EPSILON or equity_after <= EPSILON:
        if (
            max_gross_exposure is not None
            and gross_notional_after > gross_notional_before + EPSILON
        ):
            raise ValueError(
                "post-decision gross notional increases while portfolio equity is non-positive"
            )
        if max_net_exposure is not None and net_notional_after > net_notional_before + EPSILON:
            raise ValueError(
                "post-decision absolute net notional increases while portfolio "
                "equity is non-positive"
            )
        return

    gross_before = gross_notional_before / equity_before
    net_before = net_notional_before / equity_before
    gross_after = gross_notional_after / equity_after
    net_after = net_notional_after / equity_after
    if (
        max_gross_exposure is not None
        and gross_after > max_gross_exposure + EPSILON
        and gross_after > gross_before + EPSILON
    ):
        raise ValueError(
            f"post-decision gross exposure {gross_after:.6f} exceeds "
            f"max_gross_exposure={max_gross_exposure:.6f}"
        )
    if (
        max_net_exposure is not None
        and net_after > max_net_exposure + EPSILON
        and net_after > net_before + EPSILON
    ):
        raise ValueError(
            f"post-decision absolute net exposure {net_after:.6f} exceeds "
            f"max_net_exposure={max_net_exposure:.6f}"
        )


@dataclass(frozen=True)
class TradeResult:
    """Single completed trade — shared by backtest + live engines."""

    symbol: str
    entry_at: datetime
    exit_at: datetime
    side: PositionSide
    entry_price: float
    exit_price: float
    quantity: float
    gross_pnl: float
    commission: float
    slippage: float
    tax: float
    net_pnl: float
    gross_return: float
    net_return: float
    periods_held: int
    group_id: str | None = None


@dataclass(frozen=True)
class TradePnL:
    """PnL breakdown for a single closed trade. Used by backtest + live."""

    gross_pnl: float
    net_pnl: float
    commission: float
    slippage: float
    tax: float
    gross_return: float
    net_return: float
    # Exit-side costs (for cash proceeds calculation)
    exit_commission: float
    exit_slippage: float
    exit_tax: float


@dataclass(frozen=True)
class PositionEvent:
    """Single position lifecycle event with costs from this execution only."""

    ts: datetime
    symbol: str
    side: PositionSide
    event_type: PositionEventType
    fill_quantity: float
    price: float
    entry_price: float
    remaining_quantity: float
    notional: float
    commission: float
    slippage: float
    tax: float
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
    # The dated contract this fill traded; None for a symbol that is not rolled.
    contract: str | None = None


RuntimeEventType = Literal[
    "state_recovered",
    "decision_skipped",
    "halted",
    "halt_reset",
    "group_failed",
    "margin_call",
]


@dataclass(frozen=True)
class RuntimeEvent:
    """An operational event worth an audit trail — not a fill.

    ``event_type`` is a small, deliberately closed set (matches the
    ``runtime_events`` table's CHECK constraint) — new *kinds* of event
    still extend it deliberately. ``halted``, ``halt_reset`` and
    ``group_failed`` record a live account stopping, an operator starting a
    new risk epoch, and one order group failing while the account keeps
    trading. ``margin_call`` records a simulated account queueing the
    reductions a margin call needs, or a bankrupt account closing out
    (``detail["bankrupt"]``). ``decision_skipped`` instead covers every "a
    decision hit an operational constraint and wasn't executed" case
    (insufficient margin, a
    notional/volume cap, an unresolvable side, a missing quantity, ...)
    under one type, with ``detail["reason"]`` naming which one — a free
    string, not part of the closed set, so a new reason never needs a
    schema change.
    """

    ts: datetime
    event_type: RuntimeEventType
    symbol: str | None = None
    detail: Mapping[str, object] = field(default_factory=dict)


RebalancePhase = Literal["reduction", "addition"]


@dataclass(frozen=True)
class RebalanceOrderState:
    """One fixed-quantity target leg that may span multiple data events."""

    intent: OrderIntent
    phase: RebalancePhase
    requested_quantity: float
    remaining_quantity: float


@dataclass(frozen=True)
class UnresolvedRebalanceLeg:
    """A fixed target notional waiting for its first fresh execution price."""

    symbol: str
    target_signed_notional: float
    reason: str


@dataclass(frozen=True)
class PortfolioRebalanceState:
    """Legs of one portfolio target still to execute.

    A backtest residual carried to later events, or the additions a
    reductions-only pass withheld.
    """

    target: PortfolioWeights
    orders: tuple[RebalanceOrderState, ...]
    unresolved_legs: tuple[UnresolvedRebalanceLeg, ...] = ()


@dataclass(frozen=True)
class _RestingFillCandidate:
    """One reached non-open limit that may overlap position protection."""

    symbol: str
    fill_event_types: frozenset[PositionEventType]
    check_pre_fill_protection: bool


def _skipped(
    ts: datetime, reason: str, *, symbol: str | None = None, **context: object
) -> RuntimeEvent:
    """Build a ``decision_skipped`` RuntimeEvent — the single call every
    "operational constraint blocked a decision" site should use.

    ``symbol`` is a top-level field (not just detail) so multiple skips at
    the same ts for different symbols stay distinguishable in storage.
    """
    return RuntimeEvent(
        ts=ts, event_type="decision_skipped", symbol=symbol, detail={"reason": reason, **context}
    )


def refuse_entries_in_margin_call(
    ts: datetime,
    decision: StrategyDecision,
    *,
    primary_symbol: str,
) -> tuple[StrategyDecision, list[RuntimeEvent]]:
    """The part of a decision an account in margin call keeps, and its refusals.

    Closes are never blocked, so every ``close`` intent is kept: a roll keeps
    the close of the month it leaves, which must fill by that month's last
    bar. Every entry or add is refused with a ``decision_skipped`` event
    (reason ``margin_call``). The closes kept lose their ``group_id``: each
    fills as far as its own bar allows, as a venue liquidating legs does not
    hold a hedge together, and a group's all-or-none rule would undo a close
    the call needs whenever one leg falls short. A whole-book target is kept
    whole; ``execute_pending_decision_and_stops`` runs only its reductions.
    """
    if isinstance(decision, PortfolioWeights):
        return decision, []
    refused = sorted(
        (intent for intent in decision if intent.action != "close"),
        key=lambda intent: intent.symbol or primary_symbol,
    )
    events = [
        _skipped(
            ts,
            "margin_call",
            symbol=intent.symbol or primary_symbol,
            action=intent.action,
            **({"group_id": intent.group_id} if intent.group_id is not None else {}),
        )
        for intent in refused
    ]
    closes = [
        replace(intent, group_id=None) if intent.group_id is not None else intent
        for intent in decision
        if intent.action == "close"
    ]
    return closes, events


def _unreachable_quantity_events(
    ts: datetime, unreachable: Iterable[tuple[str, float, float]]
) -> list[RuntimeEvent]:
    """``quantity_not_executable`` skips for reductions stopped short of an unfillable remainder."""
    return [
        _skipped(
            ts,
            "quantity_not_executable",
            symbol=symbol,
            requested_quantity=asked,
            executable_quantity=planned,
        )
        for symbol, asked, planned in unreachable
    ]


def _withheld_addition_events(
    ts: datetime, withheld: PortfolioRebalanceState | None
) -> list[RuntimeEvent]:
    """``margin_call`` skips for the additions a whole-book target may not make in a call."""
    if withheld is None:
        return []
    symbols = {order.intent.symbol for order in withheld.orders if order.phase == "addition"}
    symbols.update(leg.symbol for leg in withheld.unresolved_legs)
    return [
        _skipped(ts, "margin_call", symbol=symbol, decision="portfolio_weights")
        for symbol in sorted(symbols)
    ]


def _untradable_side_events(
    intents: list[OrderIntent],
    positions: Mapping[str, PositionState],
    bars: Mapping[str, Mapping[str, object]],
    ts: datetime,
    *,
    primary_symbol: str,
) -> list[RuntimeEvent]:
    """``side_not_tradable`` skips for the one-shot ungrouped intents this bar
    cannot fill on their side, as live reports them.

    They expire unfilled like any unpriced intent. A resting one stays
    eligible, and a grouped one fails its group instead.
    """
    events: list[RuntimeEvent] = []
    for intent in intents:
        if intent.group_id is not None or intent.time_in_force in RESTING_TIME_IN_FORCE:
            continue
        symbol = intent.symbol or primary_symbol
        held = positions.get(symbol)
        side = _intent_order_side(intent, held.side if held is not None else None)
        if side is not None and not order_side_is_tradable(bars.get(symbol, {}), side):
            events.append(_skipped(ts, "side_not_tradable", symbol=symbol, side=side))
    return events


@dataclass
class ExecutionResult:
    """Results from executing one decision on one bar."""

    trades: list[TradeResult]
    events: list[PositionEvent]
    cash_delta: float
    runtime_events: list[RuntimeEvent] = field(default_factory=list)
    pending_rebalance: PortfolioRebalanceState | None = None
    # Intents whose "day"/"gtc" lifetime keeps them eligible on a later event.
    # The engine owns re-queueing them; the executor only reports that this
    # event did not resolve them.
    resting_intents: list[OrderIntent] = field(default_factory=list)


def coalesce_runtime_events(events: list[RuntimeEvent]) -> list[RuntimeEvent]:
    """Preserve all detail under the runtime-events persistence identity."""
    reason_priority = {
        "rebalance_residual": 0,
        "rebalance_constrained_by_position_limit": 1,
        "protective_exit_deferred": 2,
        "rebalance_superseded": 3,
        "rebalance_cancelled_by_protective_exit": 4,
        "rebalance_cancelled_by_halt": 4,
    }
    by_key: dict[tuple[datetime, RuntimeEventType, str | None], int] = {}
    coalesced: list[RuntimeEvent] = []

    def split_detail(detail: Mapping[str, object]) -> tuple[dict[str, object], list[object]]:
        primary = dict(detail)
        raw_related = primary.pop("related_events", [])
        related = list(raw_related) if isinstance(raw_related, list) else []
        return primary, related

    for event in events:
        key = (event.ts, event.event_type, event.symbol)
        existing_index = by_key.get(key)
        if existing_index is None:
            by_key[key] = len(coalesced)
            coalesced.append(event)
            continue
        existing = coalesced[existing_index]
        existing_priority = reason_priority.get(str(existing.detail.get("reason")), 0)
        event_priority = reason_priority.get(str(event.detail.get("reason")), 0)
        existing_detail, existing_related = split_detail(existing.detail)
        event_detail, event_related = split_detail(event.detail)
        if event_priority > existing_priority:
            detail = event_detail
            related = [existing_detail, *existing_related, *event_related]
        else:
            detail = existing_detail
            related = [*existing_related, event_detail, *event_related]
        detail["related_events"] = related
        primary_event = event if event_priority > existing_priority else existing
        coalesced[existing_index] = replace(primary_event, detail=detail)
    return coalesced


def log_opposite_side_refusals(events: Iterable[RuntimeEvent], logged: set[str]) -> None:
    """Warn of a refused opposite-side entry once per symbol in ``logged``, the run's record.

    A strategy that keeps asking for the other side while a position is open
    would otherwise repeat the warning on every bar. Each refusal is still its
    own ``decision_skipped`` event.
    """
    for event in events:
        symbol = event.symbol
        if event.detail.get("reason") != "opposite_side" or symbol is None or symbol in logged:
            continue
        logged.add(symbol)
        logger.warning(
            "Refused an entry on %s opposite its open position: no close came before it, or "
            "the close before it (a reversal's or a weights flip's) did not complete, as when "
            "capped by volume. Logged once per symbol per run; every refusal is a "
            "decision_skipped event",
            symbol,
        )


def side_multiplier(side: PositionSide) -> float:
    """Convert side to direction multiplier. +1 for long, -1 for short."""
    return -1.0 if side == "short" else 1.0


def cash_notional(side: PositionSide, notional: float, *, spot: bool) -> float:
    """The notional a position exchanged with cash: signed for spot, none for a contract.

    Cash is the wallet balance. Buying spot pays its notional and a short
    sale receives it, so a spot position holds its signed notional outside
    cash; a contract moves only costs, realized PnL and financing through
    cash, and its margin is a requirement on equity (``librae.core.margin``).
    """
    return side_multiplier(side) * notional if spot else 0.0


def _margin_fields(
    price: float,
    remaining_quantity: float,
    side: PositionSide,
    cost_model: CostModel,
    margin: MarginSpec | None,
    *,
    spot: bool,
    at: datetime,
) -> tuple[float, float | None]:
    """(initial_margin, leverage) of the position left after a PositionEvent.

    The requirement is valued at the fill's price under the terms in force at
    its time; leverage is that position's notional over it. Zero and None
    once fully closed. A position has no liquidation price of its own: a
    margin call is judged across the account.
    """
    if remaining_quantity <= EPSILON:
        return 0.0, None
    initial = initial_requirement(
        side, remaining_quantity, price, cost_model, margin, spot=spot, at=at
    )
    notional = price * remaining_quantity * cost_model.multiplier
    return initial, notional / initial if initial > EPSILON else None


# ---------------------------------------------------------------------------
# Position snapshot + MTM
# ---------------------------------------------------------------------------


def calc_equity(
    cash: float,
    positions: dict[str, PositionState],
    *,
    get_price: Callable[[str, PositionState], float],
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
) -> tuple[float, dict[str, Position]]:
    """Compute portfolio MTM value and position snapshot in a single pass.

    Shared by backtest and live engines. Equity is the wallet balance plus
    each spot position's signed market value and each contract's unrealized
    PnL (see ``cash_notional``).

    Args:
        cash: Current cash (wallet) balance.
        positions: Mutable position states keyed by symbol.
        get_price: (symbol, pos) -> current price for the position.
        get_cost_model: (symbol) -> CostModel for the symbol.
        is_spot: (symbol) -> whether the instrument is spot rather than a contract.

    Returns (mark_to_market, {symbol: Position}).
    """
    mtm = cash
    snapshot: dict[str, Position] = {}
    for sym, ps in positions.items():
        price = get_price(sym, ps)
        cost_model = get_cost_model(sym)
        unrealized = cost_model.calc_pnl(ps.entry_price, price, ps.quantity) * side_multiplier(
            ps.side
        )
        entry_notional = ps.entry_price * ps.quantity * cost_model.multiplier
        mtm += unrealized + cash_notional(ps.side, entry_notional, spot=is_spot(sym))
        snapshot[sym] = Position(
            symbol=sym,
            side=ps.side,
            entry_price=ps.entry_price,
            quantity=ps.quantity,
            entry_at=ps.entry_at,
            periods_held=ps.periods_held,
            unrealized_pnl=unrealized,
            stop_price=ps.stop_price,
            take_profit_price=ps.take_profit_price,
        )
    return mtm, snapshot


# ---------------------------------------------------------------------------
# PnL calculation
# ---------------------------------------------------------------------------


def calc_trade_pnl(
    entry_price: float,
    exit_price: float,
    quantity: float,
    side: PositionSide,
    cost_model: CostModel,
    entry_commission: float,
    entry_slippage: float,
    entry_tax: float = 0.0,
    exit_bar_volume: float | None = None,
) -> TradePnL:
    """Single trade PnL breakdown. Used by backtest + live."""
    dir_mult = side_multiplier(side)
    gross_pnl = cost_model.calc_pnl(entry_price, exit_price, quantity) * dir_mult

    exit_commission = cost_model.calc_commission(exit_price, quantity)
    exit_slippage = cost_model.calc_slippage(exit_price, quantity, bar_volume=exit_bar_volume)
    exit_tax = cost_model.calc_tax(exit_price, quantity)

    total_commission = entry_commission + exit_commission
    total_slippage = entry_slippage + exit_slippage
    total_tax = entry_tax + exit_tax
    net_pnl = gross_pnl - total_commission - total_slippage - total_tax

    entry_notional = entry_price * quantity * cost_model.multiplier
    gross_return = (gross_pnl / entry_notional * 100) if entry_notional > EPSILON else 0.0
    net_return = (net_pnl / entry_notional * 100) if entry_notional > EPSILON else 0.0

    return TradePnL(
        gross_pnl=gross_pnl,
        net_pnl=net_pnl,
        commission=total_commission,
        slippage=total_slippage,
        tax=total_tax,
        exit_commission=exit_commission,
        exit_slippage=exit_slippage,
        exit_tax=exit_tax,
        gross_return=gross_return,
        net_return=net_return,
    )


# ---------------------------------------------------------------------------
# Position lifecycle
# ---------------------------------------------------------------------------


def scale_into_position(
    pos: PositionState,
    fill: Fill,
    cost_model: CostModel,
) -> None:
    """Scale into an existing position. Mutates pos in place.

    Updates weighted-average entry_price via total_entry_cost to avoid
    float drift on repeated adds (Zipline/QuantConnect pattern).
    """
    add_cost = fill.price * fill.quantity * cost_model.multiplier
    pos.total_entry_cost += add_cost
    pos.quantity = pos.quantity + fill.quantity
    pos.entry_price = pos.total_entry_cost / (pos.quantity * cost_model.multiplier)
    pos.entry_commission += fill.commission
    pos.entry_slippage += fill.slippage
    pos.entry_tax += fill.tax


def reduce_position(pos: PositionState, closed_qty: float) -> None:
    """Shrink position after partial close. Mutates pos in place.

    Pro-rates accumulated entry costs by remaining fraction.
    entry_price is unchanged (weighted-average convention).
    """
    remaining = on_quantity_grid(pos.quantity - closed_qty, pos.quantity_step)
    if remaining <= EPSILON:
        return
    fraction = remaining / pos.quantity
    pos.quantity = remaining
    pos.total_entry_cost *= fraction
    pos.entry_commission *= fraction
    pos.entry_slippage *= fraction
    pos.entry_tax *= fraction


def close_position(
    pos: PositionState,
    exit_price: float,
    cost_model: CostModel,
    *,
    spot: bool,
    quantity: float | None = None,
    bar_volume: float | None = None,
) -> tuple[TradePnL, float, bool]:
    """Close a position (full or partial).

    ``spot`` says whether the instrument is spot, whose notional moves
    through cash (see ``cash_notional``), or a contract.

    Returns (TradePnL, cash_proceeds, fully_closed).
    """
    close_qty = min(quantity, pos.quantity) if quantity is not None else pos.quantity
    if close_qty <= 0:
        return TradePnL(0, 0, 0, 0, 0, 0, 0, 0, 0, 0), 0.0, False

    # Decided on the remainder as the position would hold it, so a close and
    # the reduce that follows never disagree on whether anything is left.
    fully_closed = on_quantity_grid(pos.quantity - close_qty, pos.quantity_step) <= EPSILON

    # Pro-rate entry costs for partial close
    fraction = close_qty / pos.quantity
    pro_entry_commission = pos.entry_commission * fraction
    pro_entry_slippage = pos.entry_slippage * fraction
    pro_entry_tax = pos.entry_tax * fraction

    pnl = calc_trade_pnl(
        entry_price=pos.entry_price,
        exit_price=exit_price,
        quantity=close_qty,
        side=pos.side,
        cost_model=cost_model,
        entry_commission=pro_entry_commission,
        entry_slippage=pro_entry_slippage,
        entry_tax=pro_entry_tax,
        exit_bar_volume=bar_volume,
    )

    # The closed quantity's notional at entry plus its gross PnL is the
    # notional a spot exit exchanges at the exit price (selling a long
    # receives it, covering a short pays it); a contract exchanges none.
    entry_notional = pos.entry_price * close_qty * cost_model.multiplier
    exit_costs = pnl.exit_commission + pnl.exit_slippage + pnl.exit_tax
    proceeds = cash_notional(pos.side, entry_notional, spot=spot) + pnl.gross_pnl - exit_costs

    return pnl, proceeds, fully_closed


def build_close_event(
    pos: PositionState,
    ts: datetime,
    exit_price: float,
    cost_model: CostModel,
    reason: str,
    *,
    spot: bool,
    margin: MarginSpec | None,
    quantity: float | None = None,
    bar_volume: float | None = None,
    time_in_force: TimeInForce | None = None,
) -> tuple[TradeResult, PositionEvent, float, bool]:
    """Close a position (full/partial) and build its TradeResult + PositionEvent together.

    ``margin`` is the instrument's margin spec, which values the event's
    ``initial_margin``.

    Single place that turns a "close at this price" decision into the trade
    record + lifecycle event, whoever the caller is (strategy-driven close,
    stop-loss/take-profit trigger, end-of-run force-close). Keeps the three
    call sites from hand-rolling slightly different PositionEvent constructions.

    Returns (trade, event, cash_proceeds, fully_closed).
    """
    close_qty = min(quantity, pos.quantity) if quantity is not None else pos.quantity
    pnl, proceeds, fully_closed = close_position(
        pos,
        exit_price,
        cost_model,
        spot=spot,
        quantity=close_qty,
        bar_volume=bar_volume,
    )
    trade = build_trade_result(pos, ts, exit_price, close_qty, pnl)
    remaining_qty = (
        0.0
        if fully_closed
        else max(0.0, on_quantity_grid(pos.quantity - close_qty, pos.quantity_step))
    )
    initial_margin, leverage = _margin_fields(
        exit_price, remaining_qty, pos.side, cost_model, margin, spot=spot, at=ts
    )
    event = PositionEvent(
        ts=ts,
        symbol=pos.symbol,
        side=pos.side,
        event_type="close" if fully_closed else "reduce",
        fill_quantity=close_qty,
        price=exit_price,
        entry_price=pos.entry_price,
        remaining_quantity=remaining_qty,
        notional=exit_price * close_qty * cost_model.multiplier,
        commission=pnl.exit_commission,
        slippage=pnl.exit_slippage,
        tax=pnl.exit_tax,
        entry_commission=pnl.commission - pnl.exit_commission,
        entry_slippage=pnl.slippage - pnl.exit_slippage,
        entry_tax=pnl.tax - pnl.exit_tax,
        realized_pnl=pnl.net_pnl,
        net_return=pnl.net_return,
        entry_at=pos.entry_at,
        periods_held=pos.periods_held,
        reason=reason,
        group_id=pos.group_id,
        time_in_force=time_in_force,
        initial_margin=initial_margin,
        leverage=leverage,
        cash_flow=proceeds,
    )
    return trade, event, proceeds, fully_closed


def apply_execution_fill(
    positions: dict[str, PositionState],
    cash: float,
    fill: Fill,
    ts: datetime,
    *,
    order_side: Literal["buy", "sell"],
    cost_model: CostModel,
    spot: bool,
    margin: MarginSpec | None,
    reason: str = "",
    group_id: str | None = None,
    time_in_force: TimeInForce | None = None,
    quantity_step: float | None = None,
) -> tuple[float, ExecutionResult]:
    """Apply one externally confirmed execution to portfolio state.

    Unlike :func:`execute_order_intents`, this function does not simulate price,
    quantity, or costs. ``fill`` must already contain the execution venue's
    confirmed average price, filled quantity, and cash-denominated costs.
    The order side plus current position determines whether the fill opens,
    adds, reduces, or closes exposure. ``spot`` says whether the fill
    exchanges its notional with cash (see ``cash_notional``), and ``margin``
    is the instrument's margin spec, which values the event's
    ``initial_margin``.

    Crossing through an existing position is rejected. Strategies must close
    first and open the opposite side with a separate order, which keeps every
    fill's lifecycle and PnL attribution unambiguous.
    """
    numeric_values = (
        fill.price,
        fill.quantity,
        fill.commission,
        fill.slippage,
        fill.tax,
    )
    if (
        not all(isfinite(value) for value in numeric_values)
        or fill.price <= 0
        or fill.quantity <= 0
        or min(fill.slippage, fill.tax) < 0
    ):
        raise ValueError(
            "execution fill must contain positive price/quantity and non-negative slippage/tax"
        )

    symbol = fill.symbol
    position = positions.get(symbol)
    entry_side: Literal["long", "short"] = "long" if order_side == "buy" else "short"
    costs = fill.commission + fill.slippage + fill.tax
    notional = fill.price * fill.quantity * cost_model.multiplier

    if position is None or position.side == entry_side:
        outlay = cash_notional(entry_side, notional, spot=spot) + costs
        event_type: Literal["open", "add"] = "open" if position is None else "add"
        if position is None:
            position = PositionState(
                symbol=symbol,
                side=entry_side,
                entry_price=fill.price,
                quantity=fill.quantity,
                entry_at=ts,
                periods_held=0,
                entry_commission=fill.commission,
                entry_slippage=fill.slippage,
                entry_tax=fill.tax,
                total_entry_cost=notional,
                group_id=group_id,
            )
            position.quantity_step = quantity_step
            positions[symbol] = position
        else:
            scale_into_position(position, fill, cost_model)

        initial_margin, leverage = _margin_fields(
            fill.price, position.quantity, entry_side, cost_model, margin, spot=spot, at=ts
        )
        event = PositionEvent(
            ts=ts,
            symbol=symbol,
            side=entry_side,
            event_type=event_type,
            fill_quantity=fill.quantity,
            price=fill.price,
            entry_price=position.entry_price,
            remaining_quantity=position.quantity,
            notional=notional,
            commission=fill.commission,
            slippage=fill.slippage,
            tax=fill.tax,
            reason=reason,
            group_id=group_id,
            time_in_force=time_in_force,
            entry_at=position.entry_at,
            initial_margin=initial_margin,
            leverage=leverage,
            cash_flow=-outlay,
        )
        result = ExecutionResult(trades=[], events=[event], cash_delta=-outlay)
        return cash - outlay, result

    if fill.quantity > position.quantity + EPSILON:
        raise ValueError(
            f"execution fill would cross {symbol} from {position.side}: "
            f"filled={fill.quantity}, open={position.quantity}"
        )

    close_quantity = min(fill.quantity, position.quantity)
    fully_closed = (
        on_quantity_grid(position.quantity - close_quantity, position.quantity_step) <= EPSILON
    )
    fraction = close_quantity / position.quantity
    entry_commission = position.entry_commission * fraction
    entry_slippage = position.entry_slippage * fraction
    entry_tax = position.entry_tax * fraction
    gross_pnl = cost_model.calc_pnl(
        position.entry_price, fill.price, close_quantity
    ) * side_multiplier(position.side)
    total_commission = entry_commission + fill.commission
    total_slippage = entry_slippage + fill.slippage
    total_tax = entry_tax + fill.tax
    net_pnl = gross_pnl - total_commission - total_slippage - total_tax
    entry_notional = position.entry_price * close_quantity * cost_model.multiplier
    gross_return = gross_pnl / entry_notional * 100 if entry_notional > EPSILON else 0.0
    net_return = net_pnl / entry_notional * 100 if entry_notional > EPSILON else 0.0
    pnl = TradePnL(
        gross_pnl=gross_pnl,
        net_pnl=net_pnl,
        commission=total_commission,
        slippage=total_slippage,
        tax=total_tax,
        exit_commission=fill.commission,
        exit_slippage=fill.slippage,
        exit_tax=fill.tax,
        gross_return=gross_return,
        net_return=net_return,
    )
    trade = build_trade_result(position, ts, fill.price, close_quantity, pnl)
    remaining_quantity = (
        0.0
        if fully_closed
        else on_quantity_grid(position.quantity - close_quantity, position.quantity_step)
    )
    initial_margin, leverage = _margin_fields(
        fill.price, remaining_quantity, position.side, cost_model, margin, spot=spot, at=ts
    )
    proceeds = cash_notional(position.side, entry_notional, spot=spot) + gross_pnl - costs
    event = PositionEvent(
        ts=ts,
        symbol=symbol,
        side=position.side,
        event_type="close" if fully_closed else "reduce",
        fill_quantity=close_quantity,
        price=fill.price,
        entry_price=position.entry_price,
        remaining_quantity=remaining_quantity,
        notional=notional,
        commission=fill.commission,
        slippage=fill.slippage,
        tax=fill.tax,
        entry_commission=entry_commission,
        entry_slippage=entry_slippage,
        entry_tax=entry_tax,
        realized_pnl=net_pnl,
        net_return=net_return,
        entry_at=position.entry_at,
        periods_held=position.periods_held,
        reason=reason,
        group_id=position.group_id,
        time_in_force=time_in_force,
        initial_margin=initial_margin,
        leverage=leverage,
        cash_flow=proceeds,
    )

    if fully_closed:
        del positions[symbol]
    else:
        reduce_position(position, close_quantity)

    result = ExecutionResult(trades=[trade], events=[event], cash_delta=proceeds)
    return cash + proceeds, result


# ---------------------------------------------------------------------------
# Stop-loss / take-profit
# ---------------------------------------------------------------------------


def _crossed_market_exit(
    pos: PositionState,
    high: float,
    low: float,
) -> tuple[float, str] | None:
    """(level, reason) of the stop-loss level the bar's range crosses, or None."""
    level = pos.stop_price
    if level is not None and (low <= level if pos.side == "long" else high >= level):
        return level, REASON_STOP_LOSS
    return None


def resolve_stop_exit(
    pos: PositionState,
    bar: dict[str, float],
) -> tuple[float, str] | None:
    """Check whether this bar's range triggers pos's stop-loss or take-profit.

    stop_price is modeled as a stop-market order: it fills at the *worse* of
    the level and the bar open, to capture gap-through risk.
    take_profit_price is modeled as a limit order: it fills at the target
    once touched, or at a better open.

    The open is the bar's first observable price, so a target already
    crossed there fills first. Past the open, OHLCV cannot order the
    extremes, so the conservative outcome wins: stop-loss before
    take-profit. A queued market exit (a volume-limited stop, a drawdown or
    margin-call exit) fills at this bar's open without checking a trigger
    level. No position has a liquidation level of its own: a margin call is
    judged across the account (``librae.core.margin``).

    Returns (fill_price, reason) or None if nothing is triggered.
    """
    high, low, open_ = bar.get("high"), bar.get("low"), bar.get("open")
    if high is None or low is None or open_ is None:
        return None
    is_long = pos.side == "long"

    if pos.pending_market_exit_reason is not None:
        return open_, pos.pending_market_exit_reason

    tp = pos.take_profit_price
    # With the target beyond entry, a stop level short of it is uncrossed here.
    if tp is not None and (open_ >= tp if is_long else open_ <= tp):
        return open_, REASON_TAKE_PROFIT

    crossed = _crossed_market_exit(pos, high, low)
    if crossed is not None:
        level, reason = crossed
        return (min(level, open_) if is_long else max(level, open_)), reason

    if tp is not None and (high >= tp if is_long else low <= tp):
        return tp, REASON_TAKE_PROFIT

    return None


def _leave_executable_remainder(
    symbol: str,
    held: float,
    quantity: float,
    *,
    step: float | None,
    round_up_quantity: Callable[[str, float], float] | None,
    get_executable_quantity: Callable[[str, float], float] | None,
) -> float:
    """``quantity`` of ``held``, short by what leaves a remainder an order can close.

    A remainder below the smallest executable quantity could never be closed,
    so the reduction stops where the smallest one is left instead.
    """
    if round_up_quantity is None or quantity <= EPSILON:
        return quantity
    left = on_quantity_grid(held - quantity, step)
    if left <= EPSILON:
        return quantity
    smallest = round_up_quantity(symbol, left)
    if smallest <= left + EPSILON * max(1.0, left):
        return quantity
    quantity = on_quantity_grid(held - smallest, step)
    if get_executable_quantity is not None and quantity > EPSILON:
        quantity = get_executable_quantity(symbol, quantity)
    return quantity


def check_stop_targets(
    positions: dict[str, PositionState],
    bars: dict[str, dict[str, float]],
    ts: datetime,
    *,
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    get_margin: Callable[[str], MarginSpec | None],
    max_bar_volume_participation_rate: float | None = None,
    max_adv_participation_rate: float | None = None,
    get_volume: Callable[[str], float | None] | None = None,
    get_lagged_adv: Callable[[str], float | None] | None = None,
    used_bar_quantity_by_symbol: dict[str, float] | None = None,
    used_adv_quantity_by_symbol: dict[str, float] | None = None,
    eligible_symbols: set[str] | None = None,
    get_executable_quantity: Callable[[str, float], float] | None = None,
    round_up_quantity: Callable[[str, float], float] | None = None,
    queued_exits: bool | None = None,
    bar_cap_exempt_exits: Container[str] = frozenset(),
) -> ExecutionResult:
    """Force-close any position whose stop-loss/take-profit is hit this bar.

    Used by backtest/sim — called once per bar, before the
    strategy sees this bar's Context, so a triggered stop is filled and
    reflected in the same bar's equity (real stop orders don't wait a bar).
    A queued exit of part of a position (a margin call's reduction) fills at
    the open, as much as this bar's liquidity allows; what it leaves stays
    queued for the symbol's next bar, and the rest of the position keeps its
    own stop and take-profit on this bar. With ``round_up_quantity`` (the
    smallest executable quantity not below one), a capped fill leaves no
    remainder, of a queued exit or of the position, too small to execute.
    ``queued_exits`` True fills only the queued market exits, which belong
    at the open and read no trigger price; False checks only the stops and
    targets, the open's own crossings included; None does both, the queued
    exit first for each symbol. ``bar_cap_exempt_exits`` is as in
    ``execute_pending_decision_and_stops``. Mutates *positions* in place.
    """
    trades: list[TradeResult] = []
    events: list[PositionEvent] = []
    runtime_events: list[RuntimeEvent] = []
    cash_delta = 0.0

    def exit_position(
        sym: str,
        pos: PositionState,
        bar: dict[str, float],
        price: float,
        reason: str,
        cost_model: CostModel,
        *,
        limit: float | None,
    ) -> float | None:
        """Close up to ``limit`` (all when None); the quantity filled, or None when deferred."""
        nonlocal cash_delta
        close_side: Literal["buy", "sell"] = "sell" if pos.side == "long" else "buy"
        if not order_side_is_tradable(bar, close_side):
            runtime_events.append(
                _skipped(ts, "protective_exit_deferred", symbol=sym, exit_reason=reason)
            )
            logger.info(
                "%s exit for %s remains pending because the order side is not tradable",
                reason,
                sym,
            )
            return None
        bar_volume = get_volume(sym) if get_volume else bar.get("volume")
        if _impact_volume_unavailable(cost_model, bar_volume):
            runtime_events.append(
                _skipped(
                    ts,
                    "protective_exit_deferred",
                    symbol=sym,
                    exit_reason=reason,
                    unavailable="volume",
                )
            )
            return None
        max_volume_qty = _volume_fill_limit(
            sym,
            None if sym in bar_cap_exempt_exits else max_bar_volume_participation_rate,
            bar_volume,
            max_adv_participation_rate=max_adv_participation_rate,
            lagged_adv=get_lagged_adv(sym) if get_lagged_adv else None,
            used_bar_quantity=(used_bar_quantity_by_symbol or {}).get(sym, 0.0),
            used_adv_quantity=(used_adv_quantity_by_symbol or {}).get(sym, 0.0),
            step=pos.quantity_step,
        )
        close_quantity = pos.quantity if limit is None else min(limit, pos.quantity)
        if max_volume_qty is not None:
            close_quantity = min(close_quantity, max_volume_qty)
        if get_executable_quantity is not None and close_quantity > EPSILON:
            close_quantity = get_executable_quantity(sym, close_quantity)
        close_quantity = _leave_executable_remainder(
            sym,
            pos.quantity if limit is None else min(limit, pos.quantity),
            close_quantity,
            step=pos.quantity_step,
            round_up_quantity=round_up_quantity,
            get_executable_quantity=get_executable_quantity,
        )
        if close_quantity <= EPSILON:
            runtime_events.append(
                _skipped(ts, "protective_exit_deferred", symbol=sym, exit_reason=reason)
            )
            return None
        trade, event, proceeds, fully_closed = build_close_event(
            pos,
            ts,
            price,
            cost_model,
            reason,
            spot=is_spot(sym),
            margin=get_margin(sym),
            quantity=close_quantity,
            bar_volume=bar_volume,
        )
        trades.append(trade)
        events.append(event)
        if used_bar_quantity_by_symbol is not None:
            used_bar_quantity_by_symbol[sym] = (
                used_bar_quantity_by_symbol.get(sym, 0.0) + close_quantity
            )
        if used_adv_quantity_by_symbol is not None:
            used_adv_quantity_by_symbol[sym] = (
                used_adv_quantity_by_symbol.get(sym, 0.0) + close_quantity
            )
        cash_delta += proceeds
        if fully_closed:
            del positions[sym]
        else:
            reduce_position(pos, close_quantity)
        return close_quantity

    for sym in list(positions.keys()):
        if eligible_symbols is not None and sym not in eligible_symbols:
            continue
        bar = bars.get(sym)
        if bar is None:
            continue
        pos = positions[sym]
        cost_model = get_cost_model(sym)
        queued = pos.pending_market_exit_quantity
        if pos.pending_market_exit_reason is not None and queued is not None:
            if bar.get("high") is None or bar.get("low") is None or bar.get("open") is None:
                continue
            if queued_exits is not False:
                filled = exit_position(
                    sym,
                    pos,
                    bar,
                    bar["open"],
                    pos.pending_market_exit_reason,
                    cost_model,
                    limit=queued,
                )
                if sym not in positions:
                    continue
                if filled is not None:
                    left = on_quantity_grid(queued - filled, pos.quantity_step)
                    if left <= EPSILON:
                        pos.pending_market_exit_reason = None
                        pos.pending_market_exit_quantity = None
                    else:
                        pos.pending_market_exit_quantity = left
            if queued_exits:
                continue
            # The rest of the position is an ordinary open position on this bar.
            rest = replace(pos, pending_market_exit_reason=None, pending_market_exit_quantity=None)
            hit = resolve_stop_exit(rest, bar)
            if hit is None:
                continue
            crossed = _crossed_market_exit(rest, bar["high"], bar["low"])
        else:
            carried = pos.pending_market_exit_reason is not None
            if queued_exits is not None and queued_exits != carried:
                continue
            hit = resolve_stop_exit(pos, bar)
            if hit is None:
                continue
            # A take-profit filled at the open can leave a later stop breach for the remainder.
            crossed = (
                _crossed_market_exit(pos, bar["high"], bar["low"])
                if pos.pending_market_exit_reason is None
                else None
            )
        price, reason = hit
        filled = exit_position(sym, pos, bar, price, reason, cost_model, limit=None)
        if crossed is not None and (filled is None or sym in positions):
            # A triggered stop is a market exit: what this bar could not fill
            # continues at the next bar's open, the whole position, which
            # supersedes a partial queued exit.
            pos.pending_market_exit_reason = crossed[1]
            pos.pending_market_exit_quantity = None

    return ExecutionResult(
        trades=trades,
        events=events,
        cash_delta=cash_delta,
        runtime_events=runtime_events,
    )


def queue_market_exit_all(
    positions: dict[str, PositionState],
    *,
    reason: str,
) -> None:
    """Queue market exits of whole positions for the next observed tradable bar."""
    for position in positions.values():
        position.pending_market_exit_reason = reason
        position.pending_market_exit_quantity = None


def liquidate_all(
    positions: dict[str, PositionState],
    bars: dict[str, dict[str, float]],
    ts: datetime,
    *,
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    get_margin: Callable[[str], MarginSpec | None],
    reason: str,
    max_bar_volume_participation_rate: float | None = None,
    max_adv_participation_rate: float | None = None,
    get_lagged_adv: Callable[[str], float | None] | None = None,
    used_bar_quantity_by_symbol: dict[str, float] | None = None,
    used_adv_quantity_by_symbol: dict[str, float] | None = None,
    get_executable_quantity: Callable[[str, float], float] | None = None,
    round_up_quantity: Callable[[str, float], float] | None = None,
) -> ExecutionResult:
    """Force-close every open position right now, at this bar's close price.

    Mutates *positions* in place. A position the bar's liquidity budget
    cannot absorb is closed partially — or not at all — and stays in
    *positions*; there is no later bar to retry on, so every residual is
    reported as a ``decision_skipped`` event with reason
    ``force_close_incomplete``. A partial close leaves a residual an order
    could still close (``_leave_executable_remainder``), as every reduction
    does.
    """
    trades: list[TradeResult] = []
    events: list[PositionEvent] = []
    runtime_events: list[RuntimeEvent] = []
    cash_delta = 0.0
    # WHY: a residual is already reported, but "still open" alone cannot tell a
    # market halt from a data gap from a liquidity budget, and each one asks a
    # different question of the operator.
    causes: dict[str, str] = {}

    for sym in list(positions.keys()):
        pos = positions[sym]
        bar = bars.get(sym)
        if bar is None or bar.get("close") is None:
            causes[sym] = "no_bar"
            continue
        close_side: Literal["buy", "sell"] = "sell" if pos.side == "long" else "buy"
        if not order_side_is_tradable(bar, close_side):
            logger.info(
                "Forced exit for %s cannot fill because the order side is not tradable",
                sym,
            )
            causes[sym] = "side_not_tradable"
            continue
        price = bar["close"]
        bar_volume = bar.get("volume")
        cost_model = get_cost_model(sym)
        if _impact_volume_unavailable(cost_model, bar_volume):
            causes[sym] = "volume_unavailable"
            continue
        max_volume_qty = _volume_fill_limit(
            sym,
            max_bar_volume_participation_rate,
            bar_volume,
            max_adv_participation_rate=max_adv_participation_rate,
            lagged_adv=get_lagged_adv(sym) if get_lagged_adv else None,
            used_bar_quantity=(used_bar_quantity_by_symbol or {}).get(sym, 0.0),
            used_adv_quantity=(used_adv_quantity_by_symbol or {}).get(sym, 0.0),
            step=pos.quantity_step,
        )
        close_quantity = pos.quantity
        if max_volume_qty is not None:
            close_quantity = min(close_quantity, max_volume_qty)
        if get_executable_quantity is not None and close_quantity > EPSILON:
            close_quantity = get_executable_quantity(sym, close_quantity)
        close_quantity = _leave_executable_remainder(
            sym,
            pos.quantity,
            close_quantity,
            step=pos.quantity_step,
            round_up_quantity=round_up_quantity,
            get_executable_quantity=get_executable_quantity,
        )
        if close_quantity <= EPSILON:
            continue
        trade, event, proceeds, fully_closed = build_close_event(
            pos,
            ts,
            price,
            cost_model,
            reason,
            spot=is_spot(sym),
            margin=get_margin(sym),
            quantity=close_quantity,
            bar_volume=bar_volume,
        )
        trades.append(trade)
        events.append(event)
        if used_bar_quantity_by_symbol is not None:
            used_bar_quantity_by_symbol[sym] = (
                used_bar_quantity_by_symbol.get(sym, 0.0) + close_quantity
            )
        if used_adv_quantity_by_symbol is not None:
            used_adv_quantity_by_symbol[sym] = (
                used_adv_quantity_by_symbol.get(sym, 0.0) + close_quantity
            )
        cash_delta += proceeds
        if fully_closed:
            del positions[sym]
        else:
            reduce_position(pos, close_quantity)

    for sym, pos in positions.items():
        runtime_events.append(
            _skipped(
                ts,
                "force_close_incomplete",
                symbol=sym,
                remaining_quantity=pos.quantity,
                cause=causes.get(sym, "liquidity_budget"),
            )
        )

    return ExecutionResult(
        trades=trades, events=events, cash_delta=cash_delta, runtime_events=runtime_events
    )


# ---------------------------------------------------------------------------
# Simulated fill price resolution (backtest/sim)
# ---------------------------------------------------------------------------


def resolve_fill_price(
    bar: dict[str, float],
    intent: OrderIntent,
    *,
    position_side: PositionSide | None = None,
) -> float | None:
    """Resolve a limit price or the causal next-bar open market fill.

    Args:
        bar: Next bar's OHLCV dict (the bar where the fill happens).
        intent: The order intent whose fill-price specification to use.
        position_side: Required to infer the order direction for a close.

    Returns:
        Resolved price, or None if the order should be rejected
        (limit not reachable, field missing/zero).

    A limit price models a resting limit order with full bar liquidity.
    A buy fills when low reaches the limit; a sell fills when high reaches it.
    A gap through the limit receives the opening price, otherwise the limit.
    The intent is good for this eligible bar only.
    """
    order_side = _intent_order_side(intent, position_side)
    if order_side is None:
        logger.warning("Order rejected: cannot infer order side for %s", intent.action)
        return None
    if not order_side_is_tradable(bar, order_side):
        logger.info(
            "%s %s cannot fill because the order side is not tradable",
            order_side,
            intent.symbol,
        )
        return None

    if intent.limit_price is not None:
        limit = float(intent.limit_price)
        if not isfinite(limit) or limit <= 0:
            return None

        low_raw, high_raw = bar.get("low"), bar.get("high")
        if low_raw is None or high_raw is None:
            logger.warning("Limit order rejected: bar is missing low/high")
            return None
        low, high = float(low_raw), float(high_raw)
        if not isfinite(low) or not isfinite(high) or low <= 0 or high <= 0 or low > high:
            logger.warning("Limit order rejected: bar has invalid low/high")
            return None
        open_raw = bar.get("open")
        if open_raw is None:
            logger.warning("Limit order rejected: bar is missing open")
            return None
        open_price = float(open_raw)
        if not isfinite(open_price) or open_price <= 0:
            logger.warning("Limit order rejected: bar has invalid open")
            return None

        reached = low <= limit if order_side == "buy" else high >= limit
        if not reached:
            logger.info(
                "Limit intent expired unfilled: %s %s at %.6f",
                order_side,
                intent.symbol,
                limit,
            )
            return None
        return min(open_price, limit) if order_side == "buy" else max(open_price, limit)

    val = bar.get("open")
    if val is not None and float(val) > 0:
        return float(val)
    logger.warning("open price not found or zero in bar, order rejected")
    return None


# ---------------------------------------------------------------------------
# Fill creation + sizing
# ---------------------------------------------------------------------------


def _size_position(
    cost_model: CostModel,
    price: float,
    available_margin: float,
    initial_per_unit: float,
    *,
    bar_volume: float | None = None,
) -> float:
    """Largest quantity whose initial margin plus costs fits in available margin.

    ``initial_per_unit`` is one unit's initial requirement at ``price``
    (requirements are linear in quantity); with the costs it is what the
    entry takes from available margin.

    Solved directly rather than by pricing 1 unit and extrapolating linearly:
    min_commission is a flat per-trade floor, not a per-unit cost, so a
    1-unit outlay estimate prices it as if it were charged on every unit —
    massively undersizing the position once the real (much larger) quantity
    would clear the floor via the rate-based commission alone.
    """
    notional_per_unit = price * cost_model.multiplier

    def outlay(quantity: float) -> float:
        return initial_per_unit * quantity + cost_model.total_cost(
            price, quantity, bar_volume=bar_volume
        )

    linear = (
        initial_per_unit
        + notional_per_unit * (cost_model.tax_rate + cost_model.slippage_rate)
        + cost_model.slippage_ticks * cost_model.tick_size * cost_model.multiplier
    )
    if linear <= 0:
        return 0.0
    marginal_commission = (
        notional_per_unit * cost_model.commission_rate + cost_model.commission_per_contract
    )

    # Below breakeven_qty, commission is pinned at the flat floor; above it,
    # commission scales with quantity. Solve in whichever regime the budget
    # actually falls into. Zero is exact here: one unit's costs have no scale
    # of their own, and a cheap coin's are tiny while its quantity is huge.
    breakeven_qty = (
        cost_model.min_commission / marginal_commission if marginal_commission > 0 else float("inf")
    )
    if available_margin <= linear * breakeven_qty + cost_model.min_commission:
        qty = (available_margin - cost_model.min_commission) / linear
    else:
        qty = available_margin / (linear + marginal_commission)
    qty = max(qty, 0.0)
    if (
        qty > EPSILON
        and bar_volume is not None
        and bar_volume > 0
        and cost_model.volume_impact_ticks > 0
        and outlay(qty) > available_margin
    ):
        low, high = 0.0, qty
        for _ in range(60):
            middle = (low + high) / 2.0
            if outlay(middle) <= available_margin:
                low = middle
            else:
                high = middle
        qty = low
    return qty


def _shrink_fill(
    fill: Fill,
    cost_model: CostModel,
    target_qty: float,
    bar_volume: float | None,
) -> Fill | None:
    """Rebuild a fill at a smaller target_qty, recomputing commission/
    slippage/tax — they scale with quantity, so a naive quantity clamp
    would overcharge relative to what's actually being filled. Returns
    None if target_qty <= 0, or fill unchanged if target_qty isn't smaller.
    """
    if target_qty <= EPSILON:
        return None
    if target_qty >= fill.quantity - EPSILON:
        return fill
    return Fill(
        symbol=fill.symbol,
        side=fill.side,
        price=fill.price,
        quantity=target_qty,
        commission=cost_model.calc_commission(fill.price, target_qty),
        slippage=cost_model.calc_slippage(fill.price, target_qty, bar_volume=bar_volume),
        tax=cost_model.calc_tax(fill.price, target_qty),
    )


def _cap_fill_to_notional(
    fill: Fill,
    existing_qty: float,
    cost_model: CostModel,
    max_notional: float,
    *,
    bar_volume: float | None = None,
) -> Fill | None:
    """Shrink a fill so (existing_qty + fill.quantity) * price * multiplier
    stays within max_notional. Returns None if there's no room at all
    (existing position already at/over the cap).
    """
    unit_notional = fill.price * cost_model.multiplier
    room = max_notional - existing_qty * unit_notional
    if room <= EPSILON:
        return None
    target_qty = min(fill.quantity, room / unit_notional)
    capped = _shrink_fill(fill, cost_model, target_qty, bar_volume)
    if capped is not None and capped is not fill:
        logger.info(
            "Position cap: %s %s clamped qty %.6f -> %.6f (max_notional=%.2f)",
            fill.side,
            fill.symbol,
            fill.quantity,
            capped.quantity,
            max_notional,
        )
    return capped


def _cap_fill_to_volume(
    fill: Fill,
    cost_model: CostModel,
    max_qty: float,
    *,
    bar_volume: float | None = None,
) -> Fill | None:
    """Shrink a fill to at most max_qty (typically max_bar_volume_participation_rate
    * bar_volume) — a per-fill "how much of this bar's liquidity can I touch"
    constraint, unlike the notional cap which accumulates across a position.
    """
    target_qty = min(fill.quantity, max_qty)
    capped = _shrink_fill(fill, cost_model, target_qty, bar_volume)
    if capped is not None and capped is not fill:
        logger.info(
            "Volume cap: %s %s clamped qty %.6f -> %.6f (max_qty=%.6f)",
            fill.side,
            fill.symbol,
            fill.quantity,
            capped.quantity,
            max_qty,
        )
    return capped


def _volume_fill_limit(
    symbol: str,
    max_bar_volume_participation_rate: float | None,
    bar_volume: float | None,
    *,
    max_adv_participation_rate: float | None = None,
    lagged_adv: float | None = None,
    used_bar_quantity: float = 0.0,
    used_adv_quantity: float = 0.0,
    step: float | None = None,
) -> float | None:
    """Return the tightest configured liquidity budget for this event (``near_quantity_grid``)."""
    remaining_budgets: list[float] = []
    if max_bar_volume_participation_rate is not None:
        if bar_volume is None or not isfinite(bar_volume) or bar_volume < 0:
            logger.warning(
                "Fill rejected for %s: max_bar_volume_participation_rate requires "
                "finite non-negative bar volume",
                symbol,
            )
            return 0.0
        remaining_budgets.append(
            max(max_bar_volume_participation_rate * bar_volume - used_bar_quantity, 0.0)
        )

    if max_adv_participation_rate is not None:
        if lagged_adv is None or not isfinite(lagged_adv) or lagged_adv < 0:
            logger.warning(
                "Fill rejected for %s: max_adv_participation_rate requires "
                "a complete lagged ADV window",
                symbol,
            )
            return 0.0
        remaining_budgets.append(
            max(max_adv_participation_rate * lagged_adv - used_adv_quantity, 0.0)
        )

    if not remaining_budgets:
        return None
    return near_quantity_grid(min(remaining_budgets), step)


def _impact_volume_unavailable(
    cost_model: CostModel,
    bar_volume: float | None,
) -> bool:
    """Return whether configured impact lacks a usable causal volume."""
    return cost_model.volume_impact_ticks > 0 and (
        bar_volume is None or not isfinite(bar_volume) or bar_volume <= 0
    )


def simulate_fill(
    intent: OrderIntent,
    price: float,
    available_margin: float,
    cost_model: CostModel,
    *,
    initial_per_unit: float,
    bar_volume: float | None = None,
    normalize_quantity: Callable[[float], float] | None = None,
) -> Fill | None:
    """Build a Fill for a long/short intent. Returns None if rejected.

    An intent without a quantity is sized to ``available_margin``, each unit
    requiring ``initial_per_unit`` of initial margin at ``price``.
    """
    # Both guards below are unreachable via _try_fill's current callers —
    # execute_order_intents only reaches this path for action in
    # ("long", "short"), and OrderIntent.__post_init__ already rejects a
    # non-positive quantity at construction. Kept as a defensive contract
    # for any future direct caller of this function; _try_fill's caller-
    # facing "insufficient_margin" reason assumes only the sizing path below
    # (qty computed by _size_position) can actually produce qty <= 0.
    if intent.action not in ("long", "short"):
        return None

    qty = intent.quantity
    if qty is None:
        qty = _size_position(
            cost_model,
            price,
            available_margin,
            initial_per_unit,
            bar_volume=bar_volume,
        )
    if normalize_quantity is not None and qty > 0:
        qty = normalize_quantity(qty)
    if qty <= 0:
        return None

    return Fill(
        symbol=intent.symbol,
        side=intent.action,
        price=price,
        quantity=qty,
        commission=cost_model.calc_commission(price, qty),
        slippage=cost_model.calc_slippage(price, qty, bar_volume=bar_volume),
        tax=cost_model.calc_tax(price, qty),
    )


def build_trade_result(
    pos: PositionState,
    exit_at: datetime,
    exit_price: float,
    close_qty: float,
    pnl: TradePnL,
) -> TradeResult:
    """Build a TradeResult from a (partial or full) close."""
    return TradeResult(
        symbol=pos.symbol,
        entry_at=pos.entry_at,
        exit_at=exit_at,
        side=pos.side,
        entry_price=pos.entry_price,
        exit_price=exit_price,
        quantity=close_qty,
        gross_pnl=pnl.gross_pnl,
        commission=pnl.commission,
        slippage=pnl.slippage,
        tax=pnl.tax,
        net_pnl=pnl.net_pnl,
        gross_return=pnl.gross_return,
        net_return=pnl.net_return,
        periods_held=pos.periods_held,
        group_id=pos.group_id,
    )


# ---------------------------------------------------------------------------
# Deterministic action processing (fills backtest/sim; plans live requests on a copy)
# ---------------------------------------------------------------------------


def _try_fill(
    action: OrderIntent,
    price: float,
    available_margin: float,
    cost_model: CostModel,
    *,
    initial_per_unit: float,
    bracket_quantity: float | None = None,
    max_notional: float | None = None,
    existing_qty: float = 0.0,
    max_volume_qty: float | None = None,
    bar_volume: float | None = None,
    normalize_quantity: Callable[[float], float] | None = None,
    min_notional: float | None = None,
) -> tuple[Fill | None, str | None]:
    """Attempt a fill and check that its initial margin and costs fit in available margin.

    ``initial_per_unit`` is one unit's initial requirement at ``price``, and
    ``bracket_quantity`` the most the position may add before passing the
    notional cap its leverage allows (None when its terms have no brackets).

    Returns (fill, None), or (None, skip_reason) when rejected.
    """
    if _impact_volume_unavailable(cost_model, bar_volume):
        return None, "volume_unavailable"
    fill = simulate_fill(
        action,
        price,
        available_margin,
        cost_model,
        initial_per_unit=initial_per_unit,
        bar_volume=bar_volume,
        normalize_quantity=normalize_quantity,
    )
    if not fill or fill.quantity <= 0:
        reason = "insufficient_margin" if action.quantity is None else "quantity_not_executable"
        return None, reason
    if max_notional is not None:
        fill = _cap_fill_to_notional(
            fill, existing_qty, cost_model, max_notional, bar_volume=bar_volume
        )
        if fill is None:
            return None, "notional_capped"
        if normalize_quantity is not None:
            fill = _shrink_fill(
                fill,
                cost_model,
                normalize_quantity(fill.quantity),
                bar_volume,
            )
            if fill is None:
                return None, "notional_capped"
    if max_volume_qty is not None:
        fill = _cap_fill_to_volume(fill, cost_model, max_volume_qty, bar_volume=bar_volume)
        if fill is None:
            return None, "volume_capped"
        if normalize_quantity is not None:
            fill = _shrink_fill(
                fill,
                cost_model,
                normalize_quantity(fill.quantity),
                bar_volume,
            )
            if fill is None:
                return None, "volume_capped"
    if min_notional is not None:
        # Venue minimums apply to the executable order price, not to a
        # research-only slippage adjustment produced by the cost model.
        notional = price * fill.quantity * cost_model.multiplier
        tolerance = max(EPSILON, min_notional * EPSILON)
        if notional < min_notional - tolerance:
            return None, "notional_below_minimum"
    # All-or-none is measured here, after every cap above, so a participation
    # limit, a position-notional cap, or lot rounding cancels the order rather
    # than booking a short fill the strategy never asked for. ``quantity`` is
    # the post-normalization executable size, so venue lot rounding alone is
    # not treated as a shortfall. Insufficient margin keeps its own reason
    # below: it rejects the order outright rather than shortening it.
    if _fok_falls_short(action.time_in_force, requested=action.quantity, fillable=fill.quantity):
        return None, "fok_not_fully_fillable"
    if bracket_quantity is not None and fill.quantity > bracket_quantity + EPSILON * max(
        1.0, bracket_quantity
    ):
        return None, REASON_BRACKET_EXCEEDED
    outlay = initial_per_unit * fill.quantity + cost_model.total_cost(
        price, fill.quantity, bar_volume=bar_volume
    )
    if available_margin - outlay < -EPSILON:
        return None, "insufficient_margin"
    return fill, None


def _entry_cash_outlay(fill: Fill, cost_model: CostModel, *, spot: bool) -> float:
    """Cash an entry fill takes from the wallet: a spot entry's signed notional, plus costs.

    A contract entry takes only its costs; what it takes from available
    margin is ``librae.core.margin.entry_requirement``.
    """
    notional = fill.price * fill.quantity * cost_model.multiplier
    return cash_notional(fill.side, notional, spot=spot) + (
        fill.commission + fill.slippage + fill.tax
    )


def _fok_falls_short(
    time_in_force: TimeInForce | None,
    *,
    requested: float | None,
    fillable: float,
) -> bool:
    """Whether all-or-none must cancel instead of booking a short fill.

    Both the entry and the close path call this after every cap has been
    applied, so a participation limit, a notional cap, or lot rounding cancels
    the order rather than executing part of it.
    """
    return time_in_force == "fok" and requested is not None and fillable < requested - EPSILON


def _ioc_remainder_event(
    ts: datetime,
    symbol: str,
    time_in_force: TimeInForce | None,
    *,
    requested: float | None,
    filled: float,
) -> RuntimeEvent | None:
    """Report the IOC remainder this event books nothing for.

    An IOC order takes whatever the caps allow and cancels the rest, so the
    shortfall is an operational outcome the audit trail should carry even
    though part of the decision did execute. Every other value keeps a short
    fill silently: without a requested lifetime there is no remainder to
    cancel.
    """
    if time_in_force != "ioc" or requested is None:
        return None
    cancelled = requested - filled
    if cancelled <= EPSILON:
        return None
    return _skipped(
        ts,
        "ioc_remainder_cancelled",
        symbol=symbol,
        requested_quantity=requested,
        filled_quantity=filled,
        cancelled_quantity=cancelled,
    )


def normalize_order_intents(
    intents: list[OrderIntent],
    ts: datetime,
    *,
    primary_symbol: str,
    get_executable_quantity: Callable[[str, float], float] | None,
) -> tuple[list[OrderIntent], list[RuntimeEvent]]:
    """Normalize explicit quantities before any execution constraint is applied."""
    if get_executable_quantity is None:
        return intents, []

    normalized: list[OrderIntent] = []
    runtime_events: list[RuntimeEvent] = []
    group_scales: dict[str, list[float]] = {}
    group_symbols: dict[str, list[str]] = {}
    for intent in intents:
        if intent.quantity is None:
            normalized.append(intent)
            continue
        symbol = intent.symbol or primary_symbol
        quantity = float(get_executable_quantity(symbol, intent.quantity))
        if not isfinite(quantity) or quantity < 0 or quantity > intent.quantity + EPSILON:
            raise ValueError(
                f"executable quantity resolver returned invalid quantity for {symbol}: "
                f"requested={intent.quantity:.12g}, normalized={quantity:.12g}"
            )
        if intent.group_id is not None:
            if quantity <= EPSILON:
                raise ValueError(
                    f"group {intent.group_id!r} quantity for {symbol} rounds below its "
                    "executable minimum"
                )
            group_scales.setdefault(intent.group_id, []).append(quantity / intent.quantity)
            group_symbols.setdefault(intent.group_id, []).append(symbol)
        if quantity <= EPSILON:
            runtime_events.append(
                _skipped(
                    ts,
                    "quantity_not_executable",
                    symbol=symbol,
                    requested_quantity=intent.quantity,
                    executable_quantity=0.0,
                )
            )
            continue
        normalized.append(
            intent
            if np.isclose(quantity, intent.quantity, rtol=0.0, atol=EPSILON)
            else replace(intent, quantity=quantity)
        )

    for group_id, scales in group_scales.items():
        first = scales[0]
        if any(not np.isclose(scale, first, rtol=EPSILON, atol=EPSILON) for scale in scales[1:]):
            raise ValueError(
                f"group {group_id!r} quantity normalization changes relative leg ratios "
                f"for {group_symbols[group_id]}: " + ", ".join(f"{scale:.8f}" for scale in scales)
            )
    return normalized, runtime_events


def _validate_entry_order_notional(
    symbol: str,
    fill: Fill,
    cost_model: CostModel,
    max_order_notional: float | None,
) -> None:
    """Reject an exposure-increasing fill above the configured order-size limit."""
    if max_order_notional is None:
        return
    notional = fill.price * fill.quantity * cost_model.multiplier
    if notional > max_order_notional + EPSILON:
        raise ValueError(
            f"{symbol} entry order notional {notional:.6f} exceeds "
            f"max_order_notional={max_order_notional:.6f}"
        )


def execute_order_intents(
    intents: list[OrderIntent],
    positions: dict[str, PositionState],
    cash: float,
    ts: datetime,
    *,
    get_price: Callable[[str, OrderIntent], float | None],
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    get_margin: Callable[[str], MarginSpec | None],
    primary_symbol: str,
    max_position_notional: float | None = None,
    max_order_notional: float | None = None,
    max_bar_volume_participation_rate: float | None = None,
    max_adv_participation_rate: float | None = None,
    get_volume: Callable[[str], float | None] | None = None,
    get_lagged_adv: Callable[[str], float | None] | None = None,
    used_bar_quantity_by_symbol: dict[str, float] | None = None,
    used_adv_quantity_by_symbol: dict[str, float] | None = None,
    atomic_groups: bool = False,
    get_executable_quantity: Callable[[str, float], float] | None = None,
    validate_intent_prices: Callable[[str, OrderIntent], None] | None = None,
    get_min_notional: Callable[[str], float | None] | None = None,
    marks: Mapping[str, float] | None = None,
    round_up_quantity: Callable[[str, float], float] | None = None,
    quantity_step_of: Callable[[str], float | None] | None = None,
    bar_cap_exempt_exits: Container[str] = frozenset(),
) -> ExecutionResult:
    """Execute symbol-level intents: open, scale, partial/full close.

    Mutates *positions* dict in place. Backtest/sim uses the resulting fills;
    live may use it only on a copied portfolio to size order requests.

    An entry is admitted only when its initial margin and estimated costs fit
    in the account's available margin (``librae.core.margin``), valued at the
    entry's fill price for its own symbol and at ``marks`` for the others,
    under the margin terms in force at ``ts``; a position without a mark is
    valued at its entry price. An entry that would take a rate-basis position
    past the notional cap its leverage allows under its brackets is refused.
    Closes are never blocked by margin. With ``round_up_quantity`` (the
    smallest executable quantity not below one), a reduction stops short of
    leaving a remainder too small for any order to close.

    max_position_notional, when set, caps every symbol's post-fill notional
    (existing + added) to this value — applied identically to new entries
    and scale-ins.

    max_bar_volume_participation_rate gives each symbol one cumulative budget for
    this data event across entries, additions, reductions, and closes. Missing
    volume rejects the fill when this limit is enabled; a close of a symbol in
    ``bar_cap_exempt_exits`` is not capped by it, but counts toward it.
    get_volume also feeds CostModel.calc_slippage's participation-scaled
    impact component. The
    optional ADV limit uses a separate counter that accumulates across every
    bar in the current trading session.

    ``atomic_groups`` is enabled by the backtest/simulation path. Each
    non-None ``group_id`` then uses fill-or-kill semantics: every member must
    fill its entire explicit quantity, otherwise all staged fills and
    liquidity usage for that group are discarded. Live planning deliberately
    leaves this disabled and performs broker-specific group handling itself.
    """
    if validate_intent_prices is not None:
        for intent in intents:
            validate_intent_prices(intent.symbol or primary_symbol, intent)
    intents, normalization_events = normalize_order_intents(
        intents,
        ts,
        primary_symbol=primary_symbol,
        get_executable_quantity=get_executable_quantity,
    )
    _validate_scale_in_group_identity(intents, positions, primary_symbol)
    if atomic_groups and any(intent.group_id is not None for intent in intents):
        result = _execute_order_intent_groups_atomically(
            intents,
            positions,
            cash,
            ts,
            get_price=get_price,
            get_cost_model=get_cost_model,
            is_spot=is_spot,
            get_margin=get_margin,
            marks=marks,
            primary_symbol=primary_symbol,
            max_position_notional=max_position_notional,
            max_order_notional=max_order_notional,
            max_bar_volume_participation_rate=max_bar_volume_participation_rate,
            max_adv_participation_rate=max_adv_participation_rate,
            get_volume=get_volume,
            get_lagged_adv=get_lagged_adv,
            used_bar_quantity_by_symbol=used_bar_quantity_by_symbol,
            used_adv_quantity_by_symbol=used_adv_quantity_by_symbol,
            get_executable_quantity=get_executable_quantity,
            get_min_notional=get_min_notional,
            round_up_quantity=round_up_quantity,
            quantity_step_of=quantity_step_of,
            bar_cap_exempt_exits=bar_cap_exempt_exits,
        )
        result.runtime_events[:0] = normalization_events
        return result

    trades: list[TradeResult] = []
    events: list[PositionEvent] = []
    runtime_events: list[RuntimeEvent] = normalization_events
    resting_intents: list[OrderIntent] = []
    cash_delta = 0.0
    volume_consumed = used_bar_quantity_by_symbol if used_bar_quantity_by_symbol is not None else {}
    adv_consumed = used_adv_quantity_by_symbol if used_adv_quantity_by_symbol is not None else {}

    def available_margin(symbol: str, price: float) -> float:
        def mark(held: str, position: PositionState) -> float:
            if held == symbol:
                return price
            return (marks or {}).get(held, position.entry_price)

        return calc_available_margin(
            cash + cash_delta,
            positions,
            get_price=mark,
            get_cost_model=get_cost_model,
            is_spot=is_spot,
            get_margin=get_margin,
            at=ts,
        )

    def entry_terms(
        symbol: str, side: PositionSide, price: float, held: float
    ) -> tuple[float, float | None]:
        """One entry's per-unit initial requirement and its room under its notional cap."""
        cost_model = get_cost_model(symbol)
        margin = get_margin(symbol)
        spot = is_spot(symbol)
        return (
            initial_requirement(side, 1.0, price, cost_model, margin, spot=spot, at=ts),
            bracket_room(side, margin, price, cost_model, spot=spot, held_quantity=held, at=ts),
        )

    # Resolve every intent's price once so grouped intents can be checked for
    # all-or-nothing pricing before any of them (or an unrelated intent) fills.
    priced_actions = [
        (action, get_price(action.symbol or primary_symbol, action)) for action in intents
    ]
    groups: dict[str, list[tuple[OrderIntent, float | None]]] = {}
    for action, price_raw in priced_actions:
        if action.group_id is not None:
            groups.setdefault(action.group_id, []).append((action, price_raw))
    for group_id, members in groups.items():
        missing = sorted(
            {
                action.symbol or primary_symbol
                for action, price_raw in members
                if price_raw is None or price_raw <= 0
            }
        )
        if missing:
            raise ValueError(
                f"group {group_id!r} lost pricing for {missing} between decision and "
                "execution; cannot fill some legs and not others"
            )

    for action, price_raw in priced_actions:
        sym = action.symbol or primary_symbol
        if price_raw is None or price_raw <= 0:
            # Not marketable on this event. A resting lifetime keeps the intent
            # eligible for the next one; every other value expires here, which
            # is the default one-shot behavior.
            if action.time_in_force in RESTING_TIME_IN_FORCE:
                resting_intents.append(action)
            continue
        price = float(price_raw)
        cost_model = get_cost_model(sym)
        reason = action.reason
        group_id = action.group_id
        time_in_force = action.time_in_force

        if action.action in ("long", "short"):
            desired_side: PositionSide = action.action

            bar_volume = get_volume(sym) if get_volume else None
            max_volume_qty = _volume_fill_limit(
                sym,
                max_bar_volume_participation_rate,
                bar_volume,
                max_adv_participation_rate=max_adv_participation_rate,
                lagged_adv=get_lagged_adv(sym) if get_lagged_adv else None,
                used_bar_quantity=volume_consumed.get(sym, 0.0),
                used_adv_quantity=adv_consumed.get(sym, 0.0),
                step=quantity_step_of(sym) if quantity_step_of else None,
            )

            if sym not in positions:
                # OPEN NEW
                initial_per_unit, bracket_quantity = entry_terms(sym, desired_side, price, 0.0)
                fill, skip_reason = _try_fill(
                    action,
                    price,
                    available_margin(sym, price),
                    cost_model,
                    initial_per_unit=initial_per_unit,
                    bracket_quantity=bracket_quantity,
                    max_notional=max_position_notional,
                    existing_qty=0.0,
                    max_volume_qty=max_volume_qty,
                    bar_volume=bar_volume,
                    normalize_quantity=(
                        (lambda quantity, symbol=sym: get_executable_quantity(symbol, quantity))
                        if get_executable_quantity is not None
                        else None
                    ),
                    min_notional=get_min_notional(sym) if get_min_notional else None,
                )
                if fill:
                    remainder = _ioc_remainder_event(
                        ts,
                        sym,
                        action.time_in_force,
                        requested=action.quantity,
                        filled=fill.quantity,
                    )
                    if remainder is not None:
                        runtime_events.append(remainder)
                    _validate_entry_order_notional(
                        sym,
                        fill,
                        cost_model,
                        max_order_notional,
                    )
                    cash_outlay = _entry_cash_outlay(fill, cost_model, spot=is_spot(sym))
                    cash_delta -= cash_outlay
                    positions[sym] = PositionState(
                        symbol=sym,
                        side=fill.side,
                        entry_price=price,
                        quantity=fill.quantity,
                        entry_at=ts,
                        periods_held=0,
                        entry_commission=fill.commission,
                        entry_slippage=fill.slippage,
                        entry_tax=fill.tax,
                        total_entry_cost=price * fill.quantity * cost_model.multiplier,
                        stop_price=action.stop_price,
                        take_profit_price=action.take_profit_price,
                        group_id=group_id,
                    )
                    positions[sym].quantity_step = (
                        quantity_step_of(sym) if quantity_step_of else None
                    )
                    initial_margin, leverage = _margin_fields(
                        price,
                        fill.quantity,
                        fill.side,
                        cost_model,
                        get_margin(sym),
                        spot=is_spot(sym),
                        at=ts,
                    )
                    events.append(
                        PositionEvent(
                            ts=ts,
                            symbol=sym,
                            side=fill.side,
                            event_type="open",
                            fill_quantity=fill.quantity,
                            price=price,
                            entry_price=price,
                            remaining_quantity=fill.quantity,
                            notional=price * fill.quantity * cost_model.multiplier,
                            commission=fill.commission,
                            slippage=fill.slippage,
                            tax=fill.tax,
                            reason=reason,
                            group_id=group_id,
                            time_in_force=time_in_force,
                            entry_at=positions[sym].entry_at,
                            initial_margin=initial_margin,
                            leverage=leverage,
                            cash_flow=-cash_outlay,
                        )
                    )
                    volume_consumed[sym] = volume_consumed.get(sym, 0.0) + fill.quantity
                    adv_consumed[sym] = adv_consumed.get(sym, 0.0) + fill.quantity
                else:
                    runtime_events.append(_skipped(ts, skip_reason, symbol=sym))

            elif positions[sym].side == desired_side:
                # SCALE IN — must specify quantity: a strategy action silently
                # turned into a no-op, not a normal/expected path.
                if action.quantity is None:
                    logger.warning("Scaling %s requires explicit quantity, skipping", sym)
                    runtime_events.append(_skipped(ts, "missing_quantity", symbol=sym))
                    continue
                initial_per_unit, bracket_quantity = entry_terms(
                    sym, desired_side, price, positions[sym].quantity
                )
                fill, skip_reason = _try_fill(
                    action,
                    price,
                    available_margin(sym, price),
                    cost_model,
                    initial_per_unit=initial_per_unit,
                    bracket_quantity=bracket_quantity,
                    max_notional=max_position_notional,
                    existing_qty=positions[sym].quantity,
                    max_volume_qty=max_volume_qty,
                    bar_volume=bar_volume,
                    normalize_quantity=(
                        (lambda quantity, symbol=sym: get_executable_quantity(symbol, quantity))
                        if get_executable_quantity is not None
                        else None
                    ),
                    min_notional=get_min_notional(sym) if get_min_notional else None,
                )
                if fill:
                    remainder = _ioc_remainder_event(
                        ts,
                        sym,
                        action.time_in_force,
                        requested=action.quantity,
                        filled=fill.quantity,
                    )
                    if remainder is not None:
                        runtime_events.append(remainder)
                    _validate_entry_order_notional(
                        sym,
                        fill,
                        cost_model,
                        max_order_notional,
                    )
                    cash_outlay = _entry_cash_outlay(fill, cost_model, spot=is_spot(sym))
                    cash_delta -= cash_outlay
                    scale_into_position(positions[sym], fill, cost_model)
                    pos = positions[sym]
                    # WHY: re-issuing an add with a new stop/target lets a
                    # strategy trail its stop without a separate action type.
                    if action.stop_price is not None:
                        pos.stop_price = action.stop_price
                    if action.take_profit_price is not None:
                        pos.take_profit_price = action.take_profit_price
                    initial_margin, leverage = _margin_fields(
                        price,
                        pos.quantity,
                        pos.side,
                        cost_model,
                        get_margin(sym),
                        spot=is_spot(sym),
                        at=ts,
                    )
                    events.append(
                        PositionEvent(
                            ts=ts,
                            symbol=sym,
                            side=pos.side,
                            event_type="add",
                            fill_quantity=fill.quantity,
                            price=price,
                            entry_price=pos.entry_price,
                            remaining_quantity=pos.quantity,
                            notional=price * fill.quantity * cost_model.multiplier,
                            commission=fill.commission,
                            slippage=fill.slippage,
                            tax=fill.tax,
                            reason=reason,
                            group_id=group_id,
                            time_in_force=time_in_force,
                            entry_at=pos.entry_at,
                            initial_margin=initial_margin,
                            leverage=leverage,
                            cash_flow=-cash_outlay,
                        )
                    )
                    volume_consumed[sym] = volume_consumed.get(sym, 0.0) + fill.quantity
                    adv_consumed[sym] = adv_consumed.get(sym, 0.0) + fill.quantity
                else:
                    runtime_events.append(_skipped(ts, skip_reason, symbol=sym))

            else:
                # OPPOSITE SIDE — reject. Logged by the run, once per symbol
                # (log_opposite_side_refusals): a strategy asking for the
                # other side on every bar would otherwise log every bar.
                runtime_events.append(_skipped(ts, "opposite_side", symbol=sym))

        elif action.action == "close" and sym in positions:
            pos = positions[sym]
            close_qty = action.quantity

            # Reject zero-quantity close
            if close_qty is not None and close_qty <= 0:
                continue
            bar_volume = get_volume(sym) if get_volume else None
            if _impact_volume_unavailable(cost_model, bar_volume):
                runtime_events.append(_skipped(ts, "volume_unavailable", symbol=sym))
                continue
            max_volume_qty = _volume_fill_limit(
                sym,
                None if sym in bar_cap_exempt_exits else max_bar_volume_participation_rate,
                bar_volume,
                max_adv_participation_rate=max_adv_participation_rate,
                lagged_adv=get_lagged_adv(sym) if get_lagged_adv else None,
                used_bar_quantity=volume_consumed.get(sym, 0.0),
                used_adv_quantity=adv_consumed.get(sym, 0.0),
                step=pos.quantity_step,
            )
            # A close with no explicit quantity means the whole position, which
            # is a deterministic "all" for fill-or-kill to measure against.
            intended_qty = min(close_qty, pos.quantity) if close_qty is not None else pos.quantity
            requested_qty = intended_qty
            if max_volume_qty is not None:
                requested_qty = min(requested_qty, max_volume_qty)
            if get_executable_quantity is not None and requested_qty > EPSILON:
                requested_qty = get_executable_quantity(sym, requested_qty)
            asked_qty = requested_qty
            requested_qty = _leave_executable_remainder(
                sym,
                pos.quantity,
                requested_qty,
                step=pos.quantity_step,
                round_up_quantity=round_up_quantity,
                get_executable_quantity=get_executable_quantity,
            )
            if requested_qty <= EPSILON:
                reason = (
                    "volume_capped" if max_volume_qty is not None else "quantity_not_executable"
                )
                runtime_events.append(_skipped(ts, reason, symbol=sym))
                continue
            if _fok_falls_short(time_in_force, requested=intended_qty, fillable=requested_qty):
                runtime_events.append(
                    _skipped(
                        ts,
                        "fok_not_fully_fillable",
                        symbol=sym,
                        requested_quantity=intended_qty,
                        fillable_quantity=requested_qty,
                    )
                )
                continue
            if requested_qty < asked_qty - EPSILON:
                runtime_events.extend(
                    _unreachable_quantity_events(ts, [(sym, asked_qty, requested_qty)])
                )
            remainder = _ioc_remainder_event(
                ts,
                sym,
                time_in_force,
                requested=intended_qty,
                filled=requested_qty,
            )
            if remainder is not None:
                runtime_events.append(remainder)

            trade, event, proceeds, fully_closed = build_close_event(
                pos,
                ts,
                price,
                cost_model,
                reason,
                spot=is_spot(sym),
                margin=get_margin(sym),
                quantity=requested_qty,
                bar_volume=bar_volume,
                time_in_force=time_in_force,
            )
            trades.append(trade)
            events.append(event)
            volume_consumed[sym] = volume_consumed.get(sym, 0.0) + requested_qty
            adv_consumed[sym] = adv_consumed.get(sym, 0.0) + requested_qty
            cash_delta += proceeds

            if fully_closed:
                del positions[sym]
            else:
                reduce_position(pos, trade.quantity)

    return ExecutionResult(
        trades=trades,
        events=events,
        cash_delta=cash_delta,
        runtime_events=runtime_events,
        resting_intents=resting_intents,
    )


def _validate_scale_in_group_identity(
    intents: list[OrderIntent],
    positions: dict[str, PositionState],
    primary_symbol: str,
) -> None:
    """Refuse a same-side add whose group_id differs from the position's.

    One net position carries one group identity through its add, close,
    trade, and financing records, so it can only be scaled by an intent of
    that identity -- grouped-to-ungrouped and ungrouped-to-grouped included.
    Runs before any mutation so a violating intent anywhere in the batch
    leaves the book untouched; venue attribution never refuses a confirmed
    fill, which is why this lives at plan time and not in apply_execution_fill.
    """
    for intent in intents:
        if intent.action not in ("long", "short"):
            continue
        symbol = intent.symbol or primary_symbol
        position = positions.get(symbol)
        if position is None or position.side != intent.action:
            continue
        if intent.group_id != position.group_id:
            raise ValueError(
                f"cannot scale {symbol} across group identities: "
                f"position={position.group_id!r}, intent={intent.group_id!r}"
            )


def _preflight_intent_group(
    group_id: str,
    members: list[OrderIntent],
    positions: dict[str, PositionState],
    *,
    get_price: Callable[[str, OrderIntent], float | None],
    primary_symbol: str,
) -> tuple[list[str], dict[int, float], list[float]]:
    """Prove every leg can fill as specified, or raise before any mutation.

    Returns (symbols, price by intent id, expected fill per leg). A leg that
    cannot fill as written -- no price, no position to close, or a close
    larger than the position -- fails loudly here: a group is the strategy's
    request for fill-or-kill, and the ADR in
    docs/decisions/2026-08-05-grouped-decisions-no-engine-side-waiting.md
    settled that such a group raises rather than fills asymmetrically or is
    skipped quietly.
    """
    symbols = [intent.symbol or primary_symbol for intent in members]
    prices_by_intent: dict[int, float] = {}
    missing_prices: list[str] = []
    for intent, symbol in zip(members, symbols, strict=True):
        price = get_price(symbol, intent)
        if price is None or price <= 0:
            missing_prices.append(symbol)
        else:
            prices_by_intent[id(intent)] = price
    if missing_prices:
        raise ValueError(
            f"group {group_id!r} lost pricing for {sorted(missing_prices)} between decision "
            "and execution; cannot fill some legs and not others"
        )

    expected_fills: list[float] = []
    for intent, symbol in zip(members, symbols, strict=True):
        if intent.action != "close":
            if intent.quantity is None:
                raise ValueError(
                    f"group {group_id!r} requires explicit quantities on every entry leg"
                )
            expected_fills.append(intent.quantity)
            continue
        position = positions.get(symbol)
        if position is None:
            raise ValueError(f"group {group_id!r} closes {symbol} but no position is open")
        if intent.quantity is None:
            expected_fills.append(position.quantity)
        elif intent.quantity > position.quantity + EPSILON:
            raise ValueError(
                f"group {group_id!r} closes {intent.quantity} {symbol} but only "
                f"{position.quantity} is held; omit the quantity to close the position"
            )
        else:
            expected_fills.append(intent.quantity)
    return symbols, prices_by_intent, expected_fills


def _execute_order_intent_groups_atomically(
    intents: list[OrderIntent],
    positions: dict[str, PositionState],
    cash: float,
    ts: datetime,
    *,
    get_price: Callable[[str, OrderIntent], float | None],
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    get_margin: Callable[[str], MarginSpec | None],
    marks: Mapping[str, float] | None,
    primary_symbol: str,
    max_position_notional: float | None,
    max_order_notional: float | None,
    max_bar_volume_participation_rate: float | None,
    max_adv_participation_rate: float | None,
    get_volume: Callable[[str], float | None] | None,
    get_lagged_adv: Callable[[str], float | None] | None,
    used_bar_quantity_by_symbol: dict[str, float] | None,
    used_adv_quantity_by_symbol: dict[str, float] | None,
    get_executable_quantity: Callable[[str, float], float] | None,
    get_min_notional: Callable[[str], float | None] | None,
    round_up_quantity: Callable[[str, float], float] | None = None,
    quantity_step_of: Callable[[str], float | None] | None = None,
    bar_cap_exempt_exits: Container[str] = frozenset(),
) -> ExecutionResult:
    """Execute grouped simulation intents against isolated staged state.

    A group's legs run in order on the staged book, so an exit leg releases
    its initial margin before a later entry leg needs it; requirements add
    up across legs, and a group whose entries do not fit fails whole.
    """
    units: list[tuple[str | None, list[OrderIntent]]] = []
    grouped_units: dict[str, list[OrderIntent]] = {}
    for intent in intents:
        group_id = intent.group_id
        if group_id is None:
            units.append((None, [intent]))
            continue
        if group_id not in grouped_units:
            grouped_units[group_id] = []
            units.append((group_id, grouped_units[group_id]))
        grouped_units[group_id].append(intent)

    trades: list[TradeResult] = []
    events: list[PositionEvent] = []
    runtime_events: list[RuntimeEvent] = []
    cash_delta = 0.0
    volume_consumed = used_bar_quantity_by_symbol if used_bar_quantity_by_symbol is not None else {}
    adv_consumed = used_adv_quantity_by_symbol if used_adv_quantity_by_symbol is not None else {}

    common_kwargs = {
        "get_cost_model": get_cost_model,
        "is_spot": is_spot,
        "get_margin": get_margin,
        "marks": marks,
        "primary_symbol": primary_symbol,
        "max_position_notional": max_position_notional,
        "max_order_notional": max_order_notional,
        "max_bar_volume_participation_rate": max_bar_volume_participation_rate,
        "max_adv_participation_rate": max_adv_participation_rate,
        "get_volume": get_volume,
        "get_lagged_adv": get_lagged_adv,
        "get_executable_quantity": get_executable_quantity,
        "get_min_notional": get_min_notional,
        "round_up_quantity": round_up_quantity,
        "quantity_step_of": quantity_step_of,
        "bar_cap_exempt_exits": bar_cap_exempt_exits,
    }

    # WHY: ungrouped units commit straight into the caller's book as the loop
    # runs, so every group is proven fillable-as-specified before the first
    # unit executes. A raise later would leave positions moved while the cash
    # delta is discarded with the exception. Reading position sizes here is
    # sound because a grouped leg is its symbol's only intent in a decision
    # (a reversal's two legs are ungrouped), so no earlier unit can resize a
    # symbol a later group closes.
    preflight = {
        group_id: _preflight_intent_group(
            group_id,
            members,
            positions,
            get_price=get_price,
            primary_symbol=primary_symbol,
        )
        for group_id, members in units
        if group_id is not None
    }

    for group_id, members in units:
        unit_cash = cash + cash_delta
        if group_id is None:
            result = execute_order_intents(
                members,
                positions,
                unit_cash,
                ts,
                get_price=get_price,
                used_bar_quantity_by_symbol=volume_consumed,
                used_adv_quantity_by_symbol=adv_consumed,
                **common_kwargs,
            )
            trades.extend(result.trades)
            events.extend(result.events)
            runtime_events.extend(result.runtime_events)
            cash_delta += result.cash_delta
            continue

        symbols, prices_by_intent, expected_fills = preflight[group_id]
        staged_positions = deepcopy(positions)
        staged_volume_consumed = dict(volume_consumed)
        staged_adv_consumed = dict(adv_consumed)
        result = execute_order_intents(
            members,
            staged_positions,
            unit_cash,
            ts,
            get_price=lambda _symbol, intent, _prices=prices_by_intent: _prices[id(intent)],
            used_bar_quantity_by_symbol=staged_volume_consumed,
            used_adv_quantity_by_symbol=staged_adv_consumed,
            **common_kwargs,
        )
        # Preflight settled that each leg can fill as written; what remains
        # is whether the venue let it -- margin, bar volume, and ADV budgets.
        fully_filled = len(result.events) == len(members) and all(
            event.symbol == symbol
            and np.isclose(event.fill_quantity, expected, rtol=0.0, atol=EPSILON)
            for symbol, expected, event in zip(symbols, expected_fills, result.events, strict=True)
        )
        if not fully_filled:
            failed_reasons = sorted(
                {str(event.detail.get("reason", "unfilled")) for event in result.runtime_events}
                or {"partial_fill"}
            )
            runtime_events.append(
                _skipped(
                    ts,
                    "group_unfillable",
                    group_id=group_id,
                    symbols=symbols,
                    failed_reasons=failed_reasons,
                )
            )
            continue

        positions.clear()
        positions.update(staged_positions)
        volume_consumed.clear()
        volume_consumed.update(staged_volume_consumed)
        adv_consumed.clear()
        adv_consumed.update(staged_adv_consumed)
        trades.extend(result.trades)
        events.extend(result.events)
        runtime_events.extend(result.runtime_events)
        cash_delta += result.cash_delta

    return ExecutionResult(
        trades=trades,
        events=events,
        cash_delta=cash_delta,
        runtime_events=runtime_events,
    )


def _scale_additions_to_margin(
    actions: list[OrderIntent],
    available_margin: float,
    ts: datetime,
    *,
    prices: dict[str, float],
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    get_margin: Callable[[str], MarginSpec | None],
    get_volume: Callable[[str], float | None] | None = None,
    get_executable_quantity: Callable[[str, float], float] | None = None,
) -> tuple[list[OrderIntent], list[RuntimeEvent]]:
    """Scale all rebalance additions by one factor when available margin is short.

    A common factor preserves the intended cross-sectional allocation better
    than accepting actions in symbol order until margin runs out. The binary
    search accounts for nonlinear minimum commissions.
    """
    if not actions:
        return [], []

    if available_margin <= EPSILON:
        logger.warning("Rebalance additions skipped: insufficient margin after reductions")
        event = _skipped(
            ts,
            "insufficient_margin",
            symbols=sorted({action.symbol for action in actions}),
            available_margin=available_margin,
        )
        return [], [event]

    def total_outlay(scale: float) -> float:
        total = 0.0
        for action in actions:
            quantity = (action.quantity or 0.0) * scale
            if get_executable_quantity is not None and quantity > EPSILON:
                quantity = get_executable_quantity(action.symbol, quantity)
            if quantity <= EPSILON:
                continue
            side: PositionSide = "short" if action.action == "short" else "long"
            total += entry_requirement(
                side,
                quantity,
                prices[action.symbol],
                get_cost_model(action.symbol),
                get_margin(action.symbol),
                spot=is_spot(action.symbol),
                at=ts,
                bar_volume=get_volume(action.symbol) if get_volume else None,
            )
        return total

    if total_outlay(1.0) <= available_margin + EPSILON:
        return actions, []

    low, high = 0.0, 1.0
    for _ in range(60):
        middle = (low + high) / 2.0
        if total_outlay(middle) <= available_margin:
            low = middle
        else:
            high = middle

    if low <= EPSILON:
        logger.warning("Rebalance additions skipped: insufficient margin after reductions")
        event = _skipped(
            ts,
            "insufficient_margin",
            symbols=sorted({action.symbol for action in actions}),
            available_margin=available_margin,
        )
        return [], [event]

    logger.info("Rebalance additions scaled to %.6f of requested quantities", low)
    scaled: list[OrderIntent] = []
    for action in actions:
        quantity = (action.quantity or 0.0) * low
        if get_executable_quantity is not None and quantity > EPSILON:
            quantity = get_executable_quantity(action.symbol, quantity)
        if quantity <= EPSILON:
            continue
        scaled.append(replace(action, quantity=quantity))
    return scaled, []


def _orders_for_target_notional(
    symbol: str,
    target_signed_notional: float,
    reason: str,
    positions: dict[str, PositionState],
    price: float,
    *,
    get_cost_model: Callable[[str], CostModel],
    get_executable_quantity: Callable[[str, float], float] | None = None,
    round_up_quantity: Callable[[str, float], float] | None = None,
    unreachable: list[tuple[str, float, float]] | None = None,
    quantity_step_of: Callable[[str], float | None] | None = None,
) -> list[RebalanceOrderState]:
    """Resolve one fixed target notional into quantities at a fresh price.

    A reduction stops short of a remainder too small for any order, as an
    executed one does (``_leave_executable_remainder``): the target is then as
    near as it can be, and ``unreachable`` gets (symbol, quantity asked,
    quantity planned) rather than a residual no order could fill.
    """
    position = positions.get(symbol)
    current_signed_quantity = (
        position.quantity * side_multiplier(position.side) if position is not None else 0.0
    )
    target_signed_quantity = target_signed_notional / (price * get_cost_model(symbol).multiplier)
    step = (
        quantity_step_of(symbol)
        if quantity_step_of is not None
        else position.quantity_step
        if position is not None
        else None
    )

    def executable(quantity: float) -> float:
        # A target's distance from the position is put on the grid where only
        # float residue keeps it off, so the residue never costs a whole step.
        quantity = near_quantity_grid(quantity, step)
        if quantity <= EPSILON:
            return 0.0
        if get_executable_quantity is None:
            return quantity
        return get_executable_quantity(symbol, quantity)

    reductions: list[OrderIntent] = []
    additions: list[OrderIntent] = []
    current_is_flat = abs(current_signed_quantity) <= EPSILON
    target_is_flat = abs(target_signed_quantity) <= EPSILON
    same_direction = (
        current_is_flat
        or target_is_flat
        or (current_signed_quantity > 0) == (target_signed_quantity > 0)
    )
    if same_direction:
        quantity_delta = abs(target_signed_quantity) - abs(current_signed_quantity)
        if quantity_delta < -EPSILON and position is not None:
            asked = executable(-quantity_delta)
            quantity = _leave_executable_remainder(
                symbol,
                position.quantity,
                asked,
                step=step,
                round_up_quantity=round_up_quantity,
                get_executable_quantity=get_executable_quantity,
            )
            if unreachable is not None and quantity < asked - EPSILON:
                unreachable.append((symbol, asked, quantity))
            if quantity > EPSILON:
                reductions.append(
                    OrderIntent(
                        action="close",
                        symbol=symbol,
                        quantity=quantity,
                        reason=reason,
                    )
                )
        elif quantity_delta > EPSILON:
            quantity = executable(quantity_delta)
            if quantity > EPSILON:
                additions.append(
                    OrderIntent(
                        action="long" if target_signed_quantity > 0 else "short",
                        symbol=symbol,
                        quantity=quantity,
                        reason=reason,
                    )
                )
    else:
        close_quantity = executable(position.quantity if position is not None else 0.0)
        if close_quantity > EPSILON:
            reductions.append(
                OrderIntent(
                    action="close",
                    symbol=symbol,
                    quantity=close_quantity,
                    reason=reason,
                )
            )
        open_quantity = executable(abs(target_signed_quantity))
        if open_quantity > EPSILON:
            additions.append(
                OrderIntent(
                    action="long" if target_signed_quantity > 0 else "short",
                    symbol=symbol,
                    quantity=open_quantity,
                    reason=reason,
                )
            )

    return [
        RebalanceOrderState(
            intent=action,
            phase=phase,
            requested_quantity=action.quantity or 0.0,
            remaining_quantity=action.quantity or 0.0,
        )
        for phase, actions in (("reduction", reductions), ("addition", additions))
        for action in actions
    ]


def _plan_portfolio_weights(
    targets: PortfolioWeights,
    positions: dict[str, PositionState],
    cash: float,
    *,
    get_reference_price: Callable[[str], float | None],
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    get_fresh_price: Callable[[str], float | None] | None = None,
    get_executable_quantity: Callable[[str, float], float] | None = None,
    round_up_quantity: Callable[[str, float], float] | None = None,
    unreachable: list[tuple[str, float, float]] | None = None,
    quantity_step_of: Callable[[str], float | None] | None = None,
) -> tuple[PortfolioRebalanceState, dict[str, float]]:
    """Freeze target notionals and resolve quantities only from fresh prices."""
    target_symbols = {symbol for symbol, weight in targets.weights.items() if abs(weight) > EPSILON}
    relevant_symbols = sorted(set(positions) | target_symbols)
    if not relevant_symbols:
        return PortfolioRebalanceState(target=targets, orders=()), {}

    valuation_prices: dict[str, float] = {}
    unavailable_positions: list[str] = []
    for symbol in positions:
        raw_price = get_reference_price(symbol)
        if raw_price is None or not isfinite(raw_price) or raw_price <= 0:
            unavailable_positions.append(symbol)
        else:
            valuation_prices[symbol] = float(raw_price)
    if unavailable_positions:
        raise ExecutionPriceUnavailableError(unavailable_positions)

    equity, _ = calc_equity(
        cash,
        positions,
        get_price=lambda symbol, _position: valuation_prices[symbol],
        get_cost_model=get_cost_model,
        is_spot=is_spot,
    )
    if equity <= EPSILON:
        raise ValueError("rebalance requires positive execution-time equity")

    fresh_price = get_fresh_price or get_reference_price
    prices: dict[str, float] = {}
    orders: list[RebalanceOrderState] = []
    unresolved_legs: list[UnresolvedRebalanceLeg] = []
    for symbol in relevant_symbols:
        target_signed_notional = targets.weights.get(symbol, 0.0) * equity
        raw_price = fresh_price(symbol)
        if raw_price is None or not isfinite(raw_price) or raw_price <= 0:
            if abs(target_signed_notional) <= EPSILON:
                position = positions.get(symbol)
                if position is not None:
                    orders.extend(
                        _orders_for_target_notional(
                            symbol,
                            target_signed_notional,
                            targets.reason,
                            positions,
                            position.entry_price,
                            get_cost_model=get_cost_model,
                            get_executable_quantity=get_executable_quantity,
                            round_up_quantity=round_up_quantity,
                            unreachable=unreachable,
                            quantity_step_of=quantity_step_of,
                        )
                    )
            else:
                unresolved_legs.append(
                    UnresolvedRebalanceLeg(
                        symbol=symbol,
                        target_signed_notional=target_signed_notional,
                        reason=targets.reason,
                    )
                )
            continue
        price = float(raw_price)
        prices[symbol] = price
        orders.extend(
            _orders_for_target_notional(
                symbol,
                target_signed_notional,
                targets.reason,
                positions,
                price,
                get_cost_model=get_cost_model,
                get_executable_quantity=get_executable_quantity,
                round_up_quantity=round_up_quantity,
                unreachable=unreachable,
                quantity_step_of=quantity_step_of,
            )
        )
    return (
        PortfolioRebalanceState(
            target=targets,
            orders=tuple(orders),
            unresolved_legs=tuple(unresolved_legs),
        ),
        prices,
    )


def execute_portfolio_weights(
    targets: PortfolioWeights,
    positions: dict[str, PositionState],
    cash: float,
    ts: datetime,
    *,
    get_price: Callable[[str, OrderIntent], float | None],
    get_reference_price: Callable[[str], float | None] | None = None,
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    get_margin: Callable[[str], MarginSpec | None],
    primary_symbol: str,
    max_position_notional: float | None = None,
    max_order_notional: float | None = None,
    max_bar_volume_participation_rate: float | None = None,
    max_adv_participation_rate: float | None = None,
    get_volume: Callable[[str], float | None] | None = None,
    get_lagged_adv: Callable[[str], float | None] | None = None,
    used_bar_quantity_by_symbol: dict[str, float] | None = None,
    used_adv_quantity_by_symbol: dict[str, float] | None = None,
    get_executable_quantity: Callable[[str, float], float] | None = None,
    get_min_notional: Callable[[str], float | None] | None = None,
    reductions_only: bool = False,
    marks: Mapping[str, float] | None = None,
    round_up_quantity: Callable[[str, float], float] | None = None,
    quantity_step_of: Callable[[str], float | None] | None = None,
    bar_cap_exempt_exits: Container[str] = frozenset(),
) -> ExecutionResult:
    """Resolve and execute a portfolio rebalance as one deterministic batch.

    Additions are scaled to the available margin the reductions leave, with
    held positions valued at ``marks`` (see ``execute_order_intents``).
    Reductions of a symbol in ``bar_cap_exempt_exits`` are not capped by bar
    volume (``execute_order_intents``).

    ``reductions_only`` executes the reduction phase alone, for a caller that
    may not open or add. The additions are sized but not executed, and come
    back as ``pending_rebalance``; one with no price, or whose execution price
    or side is unavailable, does not stop the reductions. A target that would
    scale a grouped position is still refused, before anything moves.
    """
    volume_consumed = used_bar_quantity_by_symbol if used_bar_quantity_by_symbol is not None else {}
    adv_consumed = used_adv_quantity_by_symbol if used_adv_quantity_by_symbol is not None else {}
    reference_price = get_reference_price or (
        lambda symbol: get_price(
            symbol,
            OrderIntent(
                action=(
                    "long"
                    if targets.weights.get(symbol, 0.0) > EPSILON
                    else "short"
                    if targets.weights.get(symbol, 0.0) < -EPSILON
                    else "close"
                ),
                symbol=symbol,
                reason=targets.reason,
            ),
        )
    )
    unreachable: list[tuple[str, float, float]] = []
    state, prices = _plan_portfolio_weights(
        targets,
        positions,
        cash,
        get_reference_price=reference_price,
        get_cost_model=get_cost_model,
        is_spot=is_spot,
        get_executable_quantity=get_executable_quantity,
        round_up_quantity=round_up_quantity,
        unreachable=unreachable,
        quantity_step_of=quantity_step_of,
    )
    # An unresolved leg is an unheld symbol, so always an addition.
    if state.unresolved_legs and not reductions_only:
        raise ExecutionPriceUnavailableError([leg.symbol for leg in state.unresolved_legs])
    reductions = [order.intent for order in state.orders if order.phase == "reduction"]
    additions = [order.intent for order in state.orders if order.phase == "addition"]

    # WHY: a whole-book target is ungrouped by nature, so adding to a position
    # a group opened would break the one-position-one-group invariant. Refuse
    # before the reductions this target would otherwise execute first, so the
    # book is untouched. A symbol planned in both phases is a
    # flip, not a scale-in: its reduction carries the position's own group_id
    # out before the addition opens a fresh one.
    flipped = {intent.symbol for intent in reductions} & {intent.symbol for intent in additions}
    grouped_scale_ins = sorted(
        {
            intent.symbol
            for intent in additions
            if intent.symbol not in flipped
            and (position := positions.get(intent.symbol)) is not None
            and position.group_id is not None
        }
    )
    if grouped_scale_ins:
        raise ValueError(
            f"PortfolioWeights cannot scale {grouped_scale_ins}: held under a "
            "group id; close the group first or manage the symbol with grouped intents"
        )
    withheld = None
    if reductions_only:
        withheld_orders = tuple(order for order in state.orders if order.phase == "addition")
        if withheld_orders or state.unresolved_legs:
            withheld = PortfolioRebalanceState(targets, withheld_orders, state.unresolved_legs)
        additions = []

    unavailable_actions = sorted(
        {
            action.symbol
            for action in [*reductions, *additions]
            if (price := get_price(action.symbol, action)) is None
            or not isfinite(price)
            or price <= 0
        }
    )
    if unavailable_actions:
        raise ExecutionPriceUnavailableError(unavailable_actions)

    reduction_result = execute_order_intents(
        reductions,
        positions,
        cash,
        ts,
        get_price=get_price,
        get_cost_model=get_cost_model,
        is_spot=is_spot,
        get_margin=get_margin,
        primary_symbol=primary_symbol,
        max_bar_volume_participation_rate=max_bar_volume_participation_rate,
        bar_cap_exempt_exits=bar_cap_exempt_exits,
        max_adv_participation_rate=max_adv_participation_rate,
        get_volume=get_volume,
        get_lagged_adv=get_lagged_adv,
        used_bar_quantity_by_symbol=volume_consumed,
        used_adv_quantity_by_symbol=adv_consumed,
        get_executable_quantity=get_executable_quantity,
        get_min_notional=get_min_notional,
        marks=marks,
        round_up_quantity=round_up_quantity,
        quantity_step_of=quantity_step_of,
    )
    reduction_result.runtime_events[:0] = _unreachable_quantity_events(ts, unreachable)
    if reductions_only:
        reduction_result.pending_rebalance = withheld
        return reduction_result
    cash_after_reductions = cash + reduction_result.cash_delta
    scaled_additions, margin_events = _scale_additions_to_margin(
        additions,
        _available_margin_at(
            cash_after_reductions,
            positions,
            marks,
            get_cost_model=get_cost_model,
            is_spot=is_spot,
            get_margin=get_margin,
            at=ts,
        ),
        ts,
        prices=prices,
        get_cost_model=get_cost_model,
        is_spot=is_spot,
        get_margin=get_margin,
        get_volume=get_volume,
        get_executable_quantity=get_executable_quantity,
    )
    addition_result = execute_order_intents(
        scaled_additions,
        positions,
        cash_after_reductions,
        ts,
        get_price=get_price,
        get_cost_model=get_cost_model,
        is_spot=is_spot,
        get_margin=get_margin,
        primary_symbol=primary_symbol,
        max_position_notional=max_position_notional,
        max_order_notional=max_order_notional,
        max_bar_volume_participation_rate=max_bar_volume_participation_rate,
        max_adv_participation_rate=max_adv_participation_rate,
        get_volume=get_volume,
        get_lagged_adv=get_lagged_adv,
        used_bar_quantity_by_symbol=volume_consumed,
        used_adv_quantity_by_symbol=adv_consumed,
        get_executable_quantity=get_executable_quantity,
        get_min_notional=get_min_notional,
        marks=marks,
        round_up_quantity=round_up_quantity,
        quantity_step_of=quantity_step_of,
    )
    return ExecutionResult(
        trades=[*reduction_result.trades, *addition_result.trades],
        events=[*reduction_result.events, *addition_result.events],
        cash_delta=reduction_result.cash_delta + addition_result.cash_delta,
        runtime_events=[
            *reduction_result.runtime_events,
            *margin_events,
            *addition_result.runtime_events,
        ],
    )


def _available_margin_at(
    cash: float,
    positions: dict[str, PositionState],
    marks: Mapping[str, float] | None,
    *,
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    get_margin: Callable[[str], MarginSpec | None],
    at: datetime,
) -> float:
    """Available margin with held positions at ``marks``, or at entry without one."""
    return calc_available_margin(
        cash,
        positions,
        get_price=lambda symbol, position: (marks or {}).get(symbol, position.entry_price),
        get_cost_model=get_cost_model,
        is_spot=is_spot,
        get_margin=get_margin,
        at=at,
    )


def _rebalance_residual_event(
    ts: datetime,
    order: RebalanceOrderState,
    *,
    requested_quantity: float,
    filled_quantity: float,
    remaining_quantity: float,
    blocked_symbols: list[str] | None = None,
) -> RuntimeEvent:
    detail: dict[str, object] = {
        "phase": order.phase,
        "action": order.intent.action,
        "quantity_scope": "attempt",
        "requested_quantity": requested_quantity,
        "filled_quantity": filled_quantity,
        "remaining_quantity": remaining_quantity,
    }
    if blocked_symbols:
        detail["blocked_symbols"] = blocked_symbols
    return _skipped(ts, "rebalance_residual", symbol=order.intent.symbol, **detail)


def _unresolved_rebalance_event(
    ts: datetime,
    leg: UnresolvedRebalanceLeg,
    *,
    blocked_symbols: list[str] | None = None,
) -> RuntimeEvent:
    target_notional = abs(leg.target_signed_notional)
    detail: dict[str, object] = {
        "sizing_state": "awaiting_fresh_price",
        "notional_scope": "target_allocation",
        "target_side": "long" if leg.target_signed_notional > 0 else "short",
        "requested_notional": target_notional,
        "filled_notional": 0.0,
        "remaining_notional": target_notional,
    }
    if blocked_symbols:
        detail["blocked_symbols"] = blocked_symbols
    return _skipped(ts, "rebalance_residual", symbol=leg.symbol, **detail)


def _rebalance_quantity_events(
    ts: datetime,
    records: list[tuple[RebalanceOrderState, float, float, float]],
    *,
    blocked_symbols: list[str] | None = None,
    report_all_blocked: bool = False,
) -> list[RuntimeEvent]:
    """Emit at most one durable residual event per timestamp and symbol."""
    records_by_symbol: dict[str, list[tuple[RebalanceOrderState, float, float, float]]] = {}
    for record in records:
        records_by_symbol.setdefault(record[0].intent.symbol, []).append(record)

    events: list[RuntimeEvent] = []
    for symbol, symbol_records in records_by_symbol.items():
        if len(symbol_records) == 1:
            order, requested, filled, remaining = symbol_records[0]
            events.append(
                _rebalance_residual_event(
                    ts,
                    order,
                    requested_quantity=requested,
                    filled_quantity=filled,
                    remaining_quantity=remaining,
                    blocked_symbols=(
                        blocked_symbols
                        if blocked_symbols and (report_all_blocked or symbol in blocked_symbols)
                        else None
                    ),
                )
            )
            continue

        phases = [
            {
                "phase": order.phase,
                "action": order.intent.action,
                "requested_quantity": requested,
                "filled_quantity": filled,
                "remaining_quantity": remaining,
            }
            for order, requested, filled, remaining in symbol_records
        ]
        detail: dict[str, object] = {
            "reason": "rebalance_residual",
            "quantity_scope": "attempt",
            "requested_quantity": sum(record[1] for record in symbol_records),
            "filled_quantity": sum(record[2] for record in symbol_records),
            "remaining_quantity": sum(record[3] for record in symbol_records),
            "phases": phases,
        }
        if blocked_symbols and (report_all_blocked or symbol in blocked_symbols):
            detail["blocked_symbols"] = blocked_symbols
        events.append(
            RuntimeEvent(
                ts=ts,
                event_type="decision_skipped",
                symbol=symbol,
                detail=detail,
            )
        )
    return events


def _cancel_rebalance_symbols(
    state: PortfolioRebalanceState,
    exit_reasons: Mapping[str, str],
    ts: datetime,
) -> tuple[PortfolioRebalanceState | None, list[RuntimeEvent]]:
    """Cancel target legs owned by a higher-priority protective exit."""
    cancelled_orders: dict[str, list[RebalanceOrderState]] = {}
    retained_orders: list[RebalanceOrderState] = []
    for order in state.orders:
        symbol = order.intent.symbol
        if symbol in exit_reasons:
            cancelled_orders.setdefault(symbol, []).append(order)
        else:
            retained_orders.append(order)

    cancelled_legs: dict[str, UnresolvedRebalanceLeg] = {}
    retained_legs: list[UnresolvedRebalanceLeg] = []
    for leg in state.unresolved_legs:
        if leg.symbol in exit_reasons:
            cancelled_legs[leg.symbol] = leg
        else:
            retained_legs.append(leg)

    events: list[RuntimeEvent] = []
    for symbol in sorted(set(cancelled_orders) | set(cancelled_legs)):
        phases = [
            {
                "phase": order.phase,
                "action": order.intent.action,
                "requested_quantity": order.requested_quantity,
                "filled_quantity": order.requested_quantity - order.remaining_quantity,
                "cancelled_quantity": order.remaining_quantity,
            }
            for order in cancelled_orders.get(symbol, [])
        ]
        detail: dict[str, object] = {
            "exit_reason": exit_reasons[symbol],
            "phases": phases,
        }
        leg = cancelled_legs.get(symbol)
        if leg is not None:
            detail.update(
                {
                    "sizing_state": "cancelled_before_quantity_resolution",
                    "target_notional": abs(leg.target_signed_notional),
                }
            )
        events.append(
            _skipped(
                ts,
                "rebalance_cancelled_by_protective_exit",
                symbol=symbol,
                **detail,
            )
        )

    next_state = (
        PortfolioRebalanceState(
            target=state.target,
            orders=tuple(retained_orders),
            unresolved_legs=tuple(retained_legs),
        )
        if retained_orders or retained_legs
        else None
    )
    return next_state, events


def execute_portfolio_rebalance_slice(
    state: PortfolioRebalanceState,
    positions: dict[str, PositionState],
    cash: float,
    ts: datetime,
    *,
    residual_policy: RebalanceResidualPolicy,
    get_price: Callable[[str, OrderIntent], float | None],
    get_fresh_price: Callable[[str], float | None],
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    get_margin: Callable[[str], MarginSpec | None],
    primary_symbol: str,
    max_position_notional: float | None = None,
    max_order_notional: float | None = None,
    max_bar_volume_participation_rate: float | None = None,
    max_adv_participation_rate: float | None = None,
    get_volume: Callable[[str], float | None] | None = None,
    get_lagged_adv: Callable[[str], float | None] | None = None,
    used_bar_quantity_by_symbol: dict[str, float] | None = None,
    used_adv_quantity_by_symbol: dict[str, float] | None = None,
    get_executable_quantity: Callable[[str, float], float] | None = None,
    get_min_notional: Callable[[str], float | None] | None = None,
    marks: Mapping[str, float] | None = None,
    round_up_quantity: Callable[[str, float], float] | None = None,
    quantity_step_of: Callable[[str], float | None] | None = None,
    bar_cap_exempt_exits: Container[str] = frozenset(),
) -> ExecutionResult:
    """Execute one bounded-liquidity slice and retain only true residuals.

    Additions are scaled to available margin as in ``execute_portfolio_weights``,
    and reductions take ``bar_cap_exempt_exits`` as there.
    """
    if residual_policy == "discard":
        raise ValueError("discard policy cannot retain a cross-bar rebalance state")

    def on_grid(symbol: str, quantity: float) -> float:
        return on_quantity_grid(quantity, quantity_step_of(symbol) if quantity_step_of else None)

    # A margin call's reduction does not take the symbol over: the target's
    # own reductions count toward it (count_closes_toward_call).
    pending_exit_reasons = {
        symbol: position.pending_market_exit_reason
        for symbol, position in positions.items()
        if position.pending_market_exit_reason not in (None, REASON_LIQUIDATION)
    }
    cancellation_events: list[RuntimeEvent] = []
    if pending_exit_reasons:
        state_symbols = {order.intent.symbol for order in state.orders} | {
            leg.symbol for leg in state.unresolved_legs
        }
        conflicts = sorted(state_symbols & set(pending_exit_reasons))
        if residual_policy == "fail" and conflicts:
            raise ValueError(
                "PortfolioWeights fail policy conflicts with pending protective exits for "
                f"{conflicts}"
            )
        retained_state, cancellation_events = _cancel_rebalance_symbols(
            state,
            pending_exit_reasons,
            ts,
        )
        if retained_state is None:
            return ExecutionResult(
                trades=[],
                events=[],
                cash_delta=0.0,
                runtime_events=cancellation_events,
            )
        state = retained_state

    stage_minimum_preflight = residual_policy == "defer_all" and get_min_notional is not None
    working_positions = deepcopy(positions) if stage_minimum_preflight else positions
    volume_consumed = (
        dict(used_bar_quantity_by_symbol or {})
        if stage_minimum_preflight
        else used_bar_quantity_by_symbol
        if used_bar_quantity_by_symbol is not None
        else {}
    )
    adv_consumed = (
        dict(used_adv_quantity_by_symbol or {})
        if stage_minimum_preflight
        else used_adv_quantity_by_symbol
        if used_adv_quantity_by_symbol is not None
        else {}
    )
    resolved_orders = list(state.orders)
    unresolved_legs: list[UnresolvedRebalanceLeg] = []
    unreachable: list[tuple[str, float, float]] = []
    for leg in state.unresolved_legs:
        raw_price = get_fresh_price(leg.symbol)
        if raw_price is None or not isfinite(raw_price) or raw_price <= 0:
            unresolved_legs.append(leg)
            continue
        resolved_orders.extend(
            _orders_for_target_notional(
                leg.symbol,
                leg.target_signed_notional,
                leg.reason,
                working_positions,
                float(raw_price),
                get_cost_model=get_cost_model,
                get_executable_quantity=get_executable_quantity,
                round_up_quantity=round_up_quantity,
                unreachable=unreachable,
                quantity_step_of=quantity_step_of,
            )
        )

    pending_orders: list[RebalanceOrderState] = []
    for order in resolved_orders:
        remaining_quantity = order.remaining_quantity
        if order.phase == "reduction":
            position = working_positions.get(order.intent.symbol)
            remaining_quantity = (
                min(remaining_quantity, position.quantity) if position is not None else 0.0
            )
            if position is not None:
                # The position may have shrunk since the order was planned.
                kept = _leave_executable_remainder(
                    order.intent.symbol,
                    position.quantity,
                    remaining_quantity,
                    step=position.quantity_step,
                    round_up_quantity=round_up_quantity,
                    get_executable_quantity=get_executable_quantity,
                )
                if kept < remaining_quantity - EPSILON:
                    unreachable.append((order.intent.symbol, remaining_quantity, kept))
                remaining_quantity = kept
        if remaining_quantity > EPSILON:
            pending_orders.append(replace(order, remaining_quantity=remaining_quantity))
    priced_intents: dict[tuple[RebalancePhase, str], tuple[OrderIntent, float | None]] = {}
    blocked_symbols = {leg.symbol for leg in unresolved_legs}
    for order in pending_orders:
        symbol = order.intent.symbol
        intent = replace(order.intent, quantity=order.remaining_quantity)
        raw_price = get_price(symbol, intent)
        price = (
            float(raw_price)
            if raw_price is not None and isfinite(raw_price) and raw_price > 0
            else None
        )
        priced_intents[(order.phase, symbol)] = (intent, price)
        max_volume_qty = _volume_fill_limit(
            symbol,
            None
            if order.phase == "reduction" and symbol in bar_cap_exempt_exits
            else max_bar_volume_participation_rate,
            get_volume(symbol) if get_volume else None,
            max_adv_participation_rate=max_adv_participation_rate,
            lagged_adv=get_lagged_adv(symbol) if get_lagged_adv else None,
            used_bar_quantity=volume_consumed.get(symbol, 0.0),
            used_adv_quantity=adv_consumed.get(symbol, 0.0),
            step=quantity_step_of(symbol) if quantity_step_of else None,
        )
        if price is None or (max_volume_qty is not None and max_volume_qty <= EPSILON):
            blocked_symbols.add(symbol)

    def defer_entire_batch(
        symbols: set[str],
        *,
        constraint_events: list[RuntimeEvent] | None = None,
    ) -> ExecutionResult:
        blocked = sorted(symbols)
        runtime_events = [
            *cancellation_events,
            *_unreachable_quantity_events(ts, unreachable),
            *_rebalance_quantity_events(
                ts,
                [
                    (order, order.remaining_quantity, 0.0, order.remaining_quantity)
                    for order in pending_orders
                ],
                blocked_symbols=blocked,
                report_all_blocked=True,
            ),
        ]
        runtime_events.extend(
            _unresolved_rebalance_event(ts, leg, blocked_symbols=blocked) for leg in unresolved_legs
        )
        runtime_events.extend(constraint_events or [])
        return ExecutionResult(
            trades=[],
            events=[],
            cash_delta=0.0,
            runtime_events=runtime_events,
            pending_rebalance=PortfolioRebalanceState(
                target=state.target,
                orders=tuple(pending_orders),
                unresolved_legs=tuple(unresolved_legs),
            ),
        )

    if residual_policy == "defer_all" and blocked_symbols:
        return defer_entire_batch(blocked_symbols)

    remaining_by_key = {
        (order.phase, order.intent.symbol): order.remaining_quantity for order in pending_orders
    }
    requested_by_key = {
        (order.phase, order.intent.symbol): order.requested_quantity for order in pending_orders
    }
    attempted_by_key: dict[tuple[RebalancePhase, str], float] = {}
    filled_by_key: dict[tuple[RebalancePhase, str], float] = {}
    blocked = sorted(blocked_symbols)

    reduction_intents: list[OrderIntent] = []
    reduction_prices: dict[str, float] = {}
    for order in pending_orders:
        if order.phase != "reduction" or order.intent.symbol in blocked_symbols:
            continue
        key = (order.phase, order.intent.symbol)
        reconciled_quantity = order.remaining_quantity
        _, price = priced_intents[key]
        assert price is not None
        reduction_intents.append(replace(order.intent, quantity=reconciled_quantity))
        reduction_prices[order.intent.symbol] = price
        attempted_by_key[key] = reconciled_quantity

    reduction_result = execute_order_intents(
        reduction_intents,
        working_positions,
        cash,
        ts,
        get_price=lambda symbol, _action: reduction_prices.get(symbol),
        get_cost_model=get_cost_model,
        is_spot=is_spot,
        get_margin=get_margin,
        primary_symbol=primary_symbol,
        max_bar_volume_participation_rate=max_bar_volume_participation_rate,
        bar_cap_exempt_exits=bar_cap_exempt_exits,
        max_adv_participation_rate=max_adv_participation_rate,
        get_volume=get_volume,
        get_lagged_adv=get_lagged_adv,
        used_bar_quantity_by_symbol=volume_consumed,
        used_adv_quantity_by_symbol=adv_consumed,
        get_executable_quantity=get_executable_quantity,
        get_min_notional=get_min_notional,
        marks=marks,
        round_up_quantity=round_up_quantity,
        quantity_step_of=quantity_step_of,
    )
    for event in reduction_result.events:
        key = ("reduction", event.symbol)
        filled_by_key[key] = filled_by_key.get(key, 0.0) + event.fill_quantity
        remaining_by_key[key] = max(
            on_grid(event.symbol, remaining_by_key[key] - event.fill_quantity), 0.0
        )

    cash_after_reductions = cash + reduction_result.cash_delta
    addition_intents: list[OrderIntent] = []
    addition_prices: dict[str, float] = {}
    position_limit_cancellations: dict[tuple[RebalancePhase, str], tuple[float, float]] = {}
    for order in pending_orders:
        if order.phase != "addition" or order.intent.symbol in blocked_symbols:
            continue
        key = (order.phase, order.intent.symbol)
        reduction_remaining = remaining_by_key.get(("reduction", order.intent.symbol), 0.0)
        if reduction_remaining > EPSILON:
            continue
        _, price = priced_intents[key]
        assert price is not None
        quantity = order.remaining_quantity
        if max_position_notional is not None:
            position = working_positions.get(order.intent.symbol)
            existing_quantity = position.quantity if position is not None else 0.0
            unit_notional = price * get_cost_model(order.intent.symbol).multiplier
            available_quantity = max(
                near_quantity_grid(
                    max_position_notional / unit_notional - existing_quantity,
                    quantity_step_of(order.intent.symbol) if quantity_step_of else None,
                ),
                0.0,
            )
            if get_executable_quantity is not None and available_quantity > EPSILON:
                available_quantity = get_executable_quantity(
                    order.intent.symbol,
                    available_quantity,
                )
            if quantity > available_quantity + EPSILON:
                if residual_policy == "fail":
                    raise ValueError(
                        "PortfolioWeights target exceeds max_position_notional for "
                        f"{order.intent.symbol!r}"
                    )
                position_limit_cancellations[key] = (
                    quantity,
                    quantity - available_quantity,
                )
                requested_by_key[key] -= quantity - available_quantity
                quantity = available_quantity
                remaining_by_key[key] = quantity
        if quantity <= EPSILON:
            continue
        addition_intents.append(replace(order.intent, quantity=quantity))
        addition_prices[order.intent.symbol] = price
        attempted_by_key[key] = quantity

    scaled_additions, margin_events = _scale_additions_to_margin(
        addition_intents,
        _available_margin_at(
            cash_after_reductions,
            working_positions,
            marks,
            get_cost_model=get_cost_model,
            is_spot=is_spot,
            get_margin=get_margin,
            at=ts,
        ),
        ts,
        prices=addition_prices,
        get_cost_model=get_cost_model,
        is_spot=is_spot,
        get_margin=get_margin,
        get_volume=get_volume,
        get_executable_quantity=get_executable_quantity,
    )
    has_future_reduction = any(
        remaining_by_key.get(("reduction", order.intent.symbol), 0.0) > EPSILON
        for order in pending_orders
        if order.phase == "reduction"
    ) or any(leg.symbol in working_positions for leg in unresolved_legs)
    margin_limit_cancellations: dict[tuple[RebalancePhase, str], tuple[float, float]] = {}
    if not has_future_reduction:
        scaled_quantity_by_symbol = {
            intent.symbol: intent.quantity or 0.0 for intent in scaled_additions
        }
        for intent in addition_intents:
            key = ("addition", intent.symbol)
            final_quantity = scaled_quantity_by_symbol.get(intent.symbol, 0.0)
            cancelled_quantity = remaining_by_key[key] - final_quantity
            if cancelled_quantity > EPSILON:
                margin_limit_cancellations[key] = (
                    remaining_by_key[key],
                    cancelled_quantity,
                )
            requested_by_key[key] -= cancelled_quantity
            remaining_by_key[key] = final_quantity
            attempted_by_key[key] = final_quantity
    addition_result = execute_order_intents(
        scaled_additions,
        working_positions,
        cash_after_reductions,
        ts,
        get_price=lambda symbol, _action: addition_prices.get(symbol),
        get_cost_model=get_cost_model,
        is_spot=is_spot,
        get_margin=get_margin,
        primary_symbol=primary_symbol,
        max_position_notional=max_position_notional,
        max_order_notional=max_order_notional,
        max_bar_volume_participation_rate=max_bar_volume_participation_rate,
        max_adv_participation_rate=max_adv_participation_rate,
        get_volume=get_volume,
        get_lagged_adv=get_lagged_adv,
        used_bar_quantity_by_symbol=volume_consumed,
        used_adv_quantity_by_symbol=adv_consumed,
        get_executable_quantity=get_executable_quantity,
        get_min_notional=get_min_notional,
        marks=marks,
        round_up_quantity=round_up_quantity,
        quantity_step_of=quantity_step_of,
    )
    for event in addition_result.events:
        key = ("addition", event.symbol)
        filled_by_key[key] = filled_by_key.get(key, 0.0) + event.fill_quantity
        remaining_by_key[key] = max(
            on_grid(event.symbol, remaining_by_key[key] - event.fill_quantity), 0.0
        )
    # An addition past its margin bracket is refused on every later bar too,
    # so it is cancelled now rather than deferred until the delay runs out.
    bracket_cancellations: dict[tuple[RebalancePhase, str], tuple[float, float]] = {}
    for event in addition_result.runtime_events:
        if event.detail.get("reason") != REASON_BRACKET_EXCEEDED or event.symbol is None:
            continue
        key = ("addition", event.symbol)
        if remaining_by_key.get(key, 0.0) <= EPSILON:
            continue
        if residual_policy == "fail":
            raise ValueError(
                f"PortfolioWeights target exceeds the margin bracket for {event.symbol!r}"
            )
        bracket_cancellations[key] = (requested_by_key[key], remaining_by_key[key])
        requested_by_key[key] -= remaining_by_key[key]
        remaining_by_key[key] = 0.0

    minimum_events = [
        event
        for event in addition_result.runtime_events
        if event.detail.get("reason") == "notional_below_minimum"
    ]
    if stage_minimum_preflight and minimum_events:
        minimum_symbols = {event.symbol for event in minimum_events if event.symbol is not None}
        return defer_entire_batch(minimum_symbols, constraint_events=minimum_events)

    updated_orders = tuple(
        replace(
            order,
            requested_quantity=on_grid(
                order.intent.symbol, requested_by_key[(order.phase, order.intent.symbol)]
            ),
            remaining_quantity=on_grid(
                order.intent.symbol, remaining_by_key[(order.phase, order.intent.symbol)]
            ),
        )
        for order in pending_orders
        if remaining_by_key[(order.phase, order.intent.symbol)] > EPSILON
    )
    runtime_events = [
        *cancellation_events,
        *_unreachable_quantity_events(ts, unreachable),
        *reduction_result.runtime_events,
        *margin_events,
        *addition_result.runtime_events,
    ]
    for key, (requested_quantity, cancelled_quantity) in position_limit_cancellations.items():
        _, symbol = key
        runtime_events.append(
            _skipped(
                ts,
                "rebalance_constrained_by_position_limit",
                symbol=symbol,
                phase="addition",
                action=next(
                    order.intent.action
                    for order in pending_orders
                    if (order.phase, order.intent.symbol) == key
                ),
                quantity_scope="target",
                requested_quantity=requested_quantity,
                filled_quantity=filled_by_key.get(key, 0.0),
                cancelled_quantity=cancelled_quantity,
                remaining_quantity=remaining_by_key[key],
            )
        )
    for key, (requested_quantity, cancelled_quantity) in bracket_cancellations.items():
        _, symbol = key
        runtime_events.append(
            _skipped(
                ts,
                "rebalance_constrained_by_margin_bracket",
                symbol=symbol,
                phase="addition",
                action=next(
                    order.intent.action
                    for order in pending_orders
                    if (order.phase, order.intent.symbol) == key
                ),
                quantity_scope="target",
                requested_quantity=requested_quantity,
                filled_quantity=filled_by_key.get(key, 0.0),
                cancelled_quantity=cancelled_quantity,
                remaining_quantity=0.0,
            )
        )
    for key, (requested_quantity, cancelled_quantity) in margin_limit_cancellations.items():
        _, symbol = key
        runtime_events.append(
            _skipped(
                ts,
                "rebalance_constrained_by_margin",
                symbol=symbol,
                phase="addition",
                action=next(
                    order.intent.action
                    for order in pending_orders
                    if (order.phase, order.intent.symbol) == key
                ),
                quantity_scope="target",
                requested_quantity=requested_quantity,
                filled_quantity=filled_by_key.get(key, 0.0),
                cancelled_quantity=cancelled_quantity,
                remaining_quantity=remaining_by_key[key],
            )
        )
    residual_records: list[tuple[RebalanceOrderState, float, float, float]] = []
    for order in pending_orders:
        key = (order.phase, order.intent.symbol)
        remaining_quantity = remaining_by_key[key]
        if remaining_quantity <= EPSILON:
            continue
        residual_records.append(
            (
                order,
                attempted_by_key.get(key, order.remaining_quantity),
                filled_by_key.get(key, 0.0),
                remaining_quantity,
            )
        )
    runtime_events.extend(_rebalance_quantity_events(ts, residual_records, blocked_symbols=blocked))
    runtime_events.extend(_unresolved_rebalance_event(ts, leg) for leg in unresolved_legs)

    next_state = (
        PortfolioRebalanceState(
            target=state.target,
            orders=updated_orders,
            unresolved_legs=tuple(unresolved_legs),
        )
        if updated_orders or unresolved_legs
        else None
    )
    if stage_minimum_preflight:
        positions.clear()
        positions.update(working_positions)
        if used_bar_quantity_by_symbol is not None:
            used_bar_quantity_by_symbol.clear()
            used_bar_quantity_by_symbol.update(volume_consumed)
        if used_adv_quantity_by_symbol is not None:
            used_adv_quantity_by_symbol.clear()
            used_adv_quantity_by_symbol.update(adv_consumed)

    return ExecutionResult(
        trades=[*reduction_result.trades, *addition_result.trades],
        events=[*reduction_result.events, *addition_result.events],
        cash_delta=reduction_result.cash_delta + addition_result.cash_delta,
        runtime_events=runtime_events,
        pending_rebalance=next_state,
    )


# ---------------------------------------------------------------------------
# Combined pending-fill + stop-check step (backtest/sim)
# ---------------------------------------------------------------------------


def refuse_cross_grid_legs(
    decision: StrategyDecision,
    bars: Mapping[str, object],
    positions: Mapping[str, PositionState],
    ts: datetime,
    *,
    primary_symbol: str,
) -> None:
    """Refuse a whole-book target or order group whose legs are on other grids.

    Both execute on one event, and off one bar grid the legs' bars complete at
    different instants, so they would never share one. Filling each leg on its
    own later bar would need per-leg sizing and give up the group's
    all-or-none contract.
    """
    if isinstance(decision, PortfolioWeights):
        needed = {
            "PortfolioWeights": set(positions)
            | {symbol for symbol, weight in decision.weights.items() if abs(weight) > EPSILON}
        }
    else:
        needed = {}
        for intent in decision:
            if intent.group_id is not None:
                needed.setdefault(f"group {intent.group_id!r}", set()).add(
                    intent.symbol or primary_symbol
                )
    for label, symbols in needed.items():
        missing = sorted(symbols - set(bars))
        if missing:
            raise ValueError(
                f"{label} at {ts} needs a bar for {missing} in this event, but the "
                "primaries do not start on one bar grid, so their bars become available "
                "at different instants. PortfolioWeights and group_id orders are not "
                "supported across grids; return per-symbol OrderIntents without a "
                "group_id, which each fill on their own first bar starting at or after "
                "the decision"
            )


def _reverses_position(intents: list[OrderIntent], position: PositionState | None) -> bool:
    """Whether one symbol's intents are ``[close, entry]`` reversing the held position.

    Executed in order, the pair takes the reduce-then-add sequence a
    PortfolioWeights flip takes: the close fills first, at the same fill
    point in a simulation and before the entry is sent live, so an entry that
    finds the close incomplete is refused as any opposite-side entry is and
    the position never ends larger than asked. The close must take the whole
    position for the same reason. Both legs are ungrouped market orders that
    cannot rest, so they resolve on one event and the per-symbol pending
    state (resting record, decision time) still describes one decision.
    """
    if len(intents) != 2 or position is None:
        return False
    close, entry = intents
    return (
        close.action == "close"
        and entry.action in ("long", "short")
        and entry.action != position.side
        and (close.quantity is None or close.quantity >= position.quantity - EPSILON)
        and all(
            leg.group_id is None
            and leg.limit_price is None
            and leg.time_in_force not in RESTING_TIME_IN_FORCE
            for leg in intents
        )
    )


def validate_strategy_decision(
    decision: StrategyDecision,
    universe: set[str],
    *,
    primary_symbol: str,
    bars: dict[str, dict[str, float]],
    positions: dict[str, PositionState],
    broker_for: Callable[[str], str | None] | None = None,
    can_short: Callable[[str], bool] | None = None,
) -> None:
    """Validate one strategy return value before it enters engine state.

    PortfolioWeights must be immediately executable: every symbol it needs
    must already have a bar this period. OrderIntents sharing a group_id form
    an atomic related-order group with the same requirement — the engine
    does not wait across periods for a grouped decision's data to arrive;
    strategies check readiness themselves via ctx.available_symbols before
    returning one (see examples/multi_leg_spread/strategy.py). Ungrouped
    intents may wait for their own symbol's next bar.

    A symbol takes one intent, or a reversal pair (``_reverses_position``).
    """
    if isinstance(decision, PortfolioWeights):
        symbols = set(decision.weights)
        target_symbols = {
            symbol for symbol, weight in decision.weights.items() if abs(weight) > EPSILON
        }
        missing = (set(positions) | target_symbols) - set(bars)
        if missing:
            raise ValueError(
                f"PortfolioWeights requires a bar for {sorted(missing)} this period; "
                "check ctx.available_symbols before returning PortfolioWeights"
            )
    else:
        if not isinstance(decision, list):
            raise TypeError("strategy decision must be list[OrderIntent] or PortfolioWeights")
        invalid = [
            type(intent).__name__ for intent in decision if not isinstance(intent, OrderIntent)
        ]
        if invalid:
            raise TypeError(f"strategy decision contains non-OrderIntent values: {invalid}")
        by_symbol: dict[str, list[OrderIntent]] = {}
        for intent in decision:
            by_symbol.setdefault(intent.symbol or primary_symbol, []).append(intent)
        if any(
            len(intents) > 1 and not _reverses_position(intents, positions.get(symbol))
            for symbol, intents in by_symbol.items()
        ):
            raise ValueError(
                "strategy decision must contain at most one intent per symbol, except a "
                "reversal: a close of the whole held position followed by an entry on the "
                "other side, both ungrouped market orders without a resting time_in_force"
            )
        symbols = set(by_symbol)

        # WHY: the rejections below are about what this engine can express,
        # so a run with no configured broker stays venue-neutral. A market
        # order is deliberately NOT rejected here: it resolves on its first
        # eligible event, so every lifetime collapses to the same behavior.
        # Venue rules are layered on top per symbol, via broker_for.

        for intent in decision:
            # WHY: an entry with no quantity sizes from available margin, so
            # there is no requested amount for "all or none" to be measured
            # against. A close with no quantity means the whole position,
            # which is a deterministic "all" — the same carve-out groups make.
            if (
                intent.time_in_force == "fok"
                and intent.quantity is None
                and intent.action != "close"
            ):
                raise ValueError(
                    f"{intent.symbol or primary_symbol} time_in_force='fok' requires an "
                    "explicit quantity on an entry: an order sized to available margin has "
                    "no requested amount to fill in full"
                )
            # A configured broker adds its own rules on top: the same
            # combination that a broker-neutral run accepts is refused here
            # rather than at submission, hours into a live session. Resolved
            # per symbol, because a run may route one instrument to another
            # venue — checking the run's broker against a symbol that trades
            # elsewhere both misses violations and invents them. An unset
            # time_in_force is left alone: the engine's per-order-type
            # default is accepted everywhere.
            if broker_for is not None and intent.time_in_force is not None:
                venue = broker_for(intent.symbol or primary_symbol)
                if venue is not None:
                    # Local, and not until a symbol has actually resolved to a
                    # venue. Every run that can emit order intents supplies
                    # broker_for, so importing on the callable alone charged a
                    # broker-neutral backtest for loading the whole reference
                    # adapter package. architecture.md records why core reaches
                    # librae/brokers at all.
                    from librae.brokers.capabilities import validate_broker_time_in_force

                    validate_broker_time_in_force(
                        venue,
                        "limit" if intent.limit_price is not None else "market",
                        intent.time_in_force,
                    )
            if intent.time_in_force not in RESTING_TIME_IN_FORCE:
                continue
            symbol = intent.symbol or primary_symbol
            if intent.group_id is not None:
                raise ValueError(
                    f"group {intent.group_id!r} leg {symbol} cannot use "
                    f"time_in_force={intent.time_in_force!r}: a group executes atomically "
                    "on one event, so a resting leg would break its all-or-none contract; "
                    "use 'ioc' or 'fok'"
                )

        groups: dict[str, list[OrderIntent]] = {}
        for intent in decision:
            if intent.group_id is not None:
                groups.setdefault(intent.group_id, []).append(intent)
        for group_id, members in groups.items():
            # WHY: an entry with no quantity sizes from available margin, which
            # is not deterministic across legs. A close with no quantity means
            # the whole position, which is -- and it is the only way to exit a
            # leg whose size changed underneath the strategy.
            if any(member.quantity is None and member.action != "close" for member in members):
                raise ValueError(
                    f"group {group_id!r} requires explicit quantities on every entry leg"
                )
            group_symbols = {member.symbol or primary_symbol for member in members}
            missing = group_symbols - set(bars)
            if missing:
                raise ValueError(
                    f"group {group_id!r} requires a bar for {sorted(missing)} this period; "
                    "check ctx.available_symbols before returning a grouped decision"
                )
    unknown = symbols - universe
    if unknown:
        raise ValueError(f"strategy decision contains unknown symbols: {sorted(unknown)}")
    # A short on an instrument that cannot hold one is never executable, so
    # it fails on the emitting bar in every mode rather than filling in
    # simulation and failing only at live order preparation.
    if can_short is not None:
        refused = refused_short_symbols(
            decision, primary_symbol=primary_symbol, can_short=can_short
        )
        if refused:
            remedy = (
                "set a non-negative target weight"
                if isinstance(decision, PortfolioWeights)
                else "reduce a long with action='close'"
            )
            raise ValueError(
                f"strategy decision shorts {refused}, which cannot open or add to a short "
                f"(spot without short-sale margin terms, such as crypto spot, which sells "
                f"owned inventory); {remedy}, or declare the instrument_type via "
                "instrument_overrides if this is a contract"
            )


def refused_short_symbols(
    decision: StrategyDecision,
    *,
    primary_symbol: str,
    can_short: Callable[[str], bool],
) -> list[str]:
    """Return the symbols this decision would short although they cannot be shorted."""
    if isinstance(decision, PortfolioWeights):
        shorted = {symbol for symbol, weight in decision.weights.items() if weight < -EPSILON}
    else:
        shorted = {
            intent.symbol or primary_symbol for intent in decision if intent.action == "short"
        }
    return sorted(symbol for symbol in shorted if not can_short(symbol))


def _intent_fill_timing(
    intent: OrderIntent,
    bar: dict[str, float],
    *,
    position_side: PositionSide | None = None,
) -> Literal["open", "intrabar"] | None:
    """Classify a fill without inventing an intrabar path.

    ``resolve_fill_price`` remains the source of truth for whether an intent
    can fill on this bar. A reached limit that was not marketable at the open
    has only an unordered intrabar timestamp at OHLCV resolution.
    """
    if (
        resolve_fill_price(
            bar,
            intent,
            position_side=position_side,
        )
        is None
    ):
        return None
    if intent.limit_price is None:
        return "open"

    order_side = _intent_order_side(intent, position_side)
    open_raw = bar.get("open")
    if order_side is None or open_raw is None:
        return None
    open_price = float(open_raw)
    if order_side == "buy":
        return "open" if open_price <= intent.limit_price else "intrabar"
    return "open" if open_price >= intent.limit_price else "intrabar"


def _intent_executes_at_open(
    intent: OrderIntent,
    bar: dict[str, float],
    *,
    position_side: PositionSide | None = None,
) -> bool:
    """Return whether an intent is causally known to fill at bar open."""
    return (
        _intent_fill_timing(
            intent,
            bar,
            position_side=position_side,
        )
        == "open"
    )


def partition_pending_decision(
    decision: StrategyDecision,
    bars: dict[str, dict[str, float]],
    positions: dict[str, PositionState],
    *,
    primary_symbol: str,
) -> tuple[StrategyDecision, StrategyDecision]:
    """Split a decision into executable-now and waiting-for-data parts.

    Per-symbol order intents become eligible on that symbol's next observed
    bar and can wait indefinitely without blocking anything else. PortfolioWeights
    and grouped OrderIntents (group_id is not None) are always returned fully
    ready: validate_strategy_decision already required every symbol they need
    to have a bar one period earlier, at decision time — grouped intents can
    never end up waiting.
    """
    if isinstance(decision, PortfolioWeights):
        return decision, []

    ready: list[OrderIntent] = []
    waiting: list[OrderIntent] = []
    for intent in decision:
        symbol = intent.symbol or primary_symbol
        if intent.group_id is not None or symbol in bars:
            ready.append(intent)
        else:
            waiting.append(intent)
    return ready, waiting


def merge_pending_decisions(
    pending: StrategyDecision,
    new_decision: StrategyDecision,
    *,
    primary_symbol: str,
) -> StrategyDecision:
    """Merge a new decision without replacing unresolved engine state.

    Pending values are normally independent per-symbol intents. A backtest
    may also retain ``PortfolioWeights`` while its bounded whole-book
    execution delay is active. A newer complete target supersedes the older
    unfilled target; mixing a portfolio target with symbol-level intents is
    rejected because there is no unambiguous merge rule.
    """
    if not pending:
        return new_decision
    if not new_decision:
        return pending
    if isinstance(pending, PortfolioWeights):
        if isinstance(new_decision, PortfolioWeights):
            return new_decision
        raise ValueError("cannot emit OrderIntents while a PortfolioWeights rebalance is deferred")
    if isinstance(new_decision, PortfolioWeights):
        raise ValueError(
            "cannot return PortfolioWeights while per-symbol intents are still pending"
        )

    pending_intents = list(pending)
    new_intents = list(new_decision)

    pending_symbols = {intent.symbol or primary_symbol for intent in pending_intents}
    new_symbols = {intent.symbol or primary_symbol for intent in new_intents}
    overlap = pending_symbols & new_symbols
    if overlap:
        raise ValueError(f"strategy emitted duplicate pending intents for {sorted(overlap)}")
    return [*pending_intents, *new_intents]


def _resting_fill_candidates(
    pending_decision: StrategyDecision,
    positions: dict[str, PositionState],
    bars: dict[str, dict[str, float]],
    *,
    primary_symbol: str,
    rebalance_state: PortfolioRebalanceState | None = None,
) -> list[_RestingFillCandidate]:
    """Return reached non-open limits that need transactional execution.

    Price reachability only decides whether staging is needed. The canonical
    executor still decides whether margin, quantity, and liquidity permit a
    positive fill; the ambiguity guard consumes its resulting events instead
    of duplicating those sizing rules.
    """

    def candidate(
        intent: OrderIntent,
        symbol: str,
        *,
        rebalance_phase: RebalancePhase | None = None,
    ) -> _RestingFillCandidate | None:
        position = positions.get(symbol)
        if position is None or (
            _intent_fill_timing(
                intent,
                bars.get(symbol, {}),
                position_side=position.side,
            )
            != "intrabar"
        ):
            return None

        if intent.action == "close":
            fill_event_types: frozenset[PositionEventType] = frozenset(("close", "reduce"))
            check_pre_fill_protection = True
        elif rebalance_phase == "addition" and intent.action != position.side:
            # A PortfolioWeights flip first closes the old side, then opens the
            # other one. Its addition cannot overlap the old side's protection.
            fill_event_types = frozenset(("open",))
            check_pre_fill_protection = False
        else:
            # Same-side entries produce add events. An opposite-side explicit
            # intent or a missing-quantity scale-in produces no such event, so
            # it cannot become an ambiguity false positive.
            fill_event_types = frozenset(("add",))
            check_pre_fill_protection = True
        return _RestingFillCandidate(
            symbol=symbol,
            fill_event_types=fill_event_types,
            check_pre_fill_protection=check_pre_fill_protection,
        )

    candidates: list[_RestingFillCandidate] = []
    if not isinstance(pending_decision, PortfolioWeights):
        for intent in pending_decision:
            symbol = intent.symbol or primary_symbol
            if (item := candidate(intent, symbol)) is not None:
                candidates.append(item)
    if rebalance_state is not None:
        for order in rebalance_state.orders:
            if (
                item := candidate(
                    order.intent,
                    order.intent.symbol,
                    rebalance_phase=order.phase,
                )
            ) is not None:
                candidates.append(item)
    return candidates


def _protection_triggers(position: PositionState, bar: dict[str, float]) -> bool:
    """Whether this bar triggers the position's protection, or it still owes a whole exit.

    A whole position still owed a market exit after the open (its side
    untradable, or its volume spent) must not be traded around, so it counts
    too. A partial exit owed leaves the rest an ordinary position.
    """
    if position.pending_market_exit_reason is not None:
        if position.pending_market_exit_quantity is None:
            return True
        position = replace(
            position, pending_market_exit_reason=None, pending_market_exit_quantity=None
        )
    return resolve_stop_exit(position, bar) is not None


def _validate_no_ambiguous_stop_conflicts(
    candidates: list[_RestingFillCandidate],
    positions_before: dict[str, PositionState],
    positions_after: dict[str, PositionState],
    fill_events: list[PositionEvent],
    bars: dict[str, dict[str, float]],
    protected: Container[str],
) -> None:
    """Refuse to guess the order of a fill inside the bar and a protective exit.

    OHLCV bars cannot establish whether a stop/target the bar triggers
    occurred before or after a limit fill that is not at the open. Queued
    market exits and orders marketable at the open have already run when this
    is checked; a stop or target is checked after it, so any the bar
    triggers, at its open or inside it, on a symbol whose protection runs on
    this bar (``protected``) collides with such a fill. Detect it before the
    fill commits so no cash, position, or liquidity-budget mutation can leak
    from the bar, and raise it as a deferrable condition: moving the fill to
    a later bar leaves the protection alone on this one, at its own price, so
    the ordering stops being a question rather than being guessed. Where no
    deferral is configured the caller sees the raise, which is the
    fail-closed default.
    """

    if not candidates:
        return

    filled_event_types = {
        (event.symbol, event.event_type) for event in fill_events if event.fill_quantity > EPSILON
    }
    conflicts: set[str] = set()
    for item in candidates:
        if item.symbol not in protected or not any(
            (item.symbol, event_type) in filled_event_types for event_type in item.fill_event_types
        ):
            continue
        bar = bars[item.symbol]
        before = positions_before[item.symbol]
        owes_whole_exit = (
            before.pending_market_exit_reason is not None
            and before.pending_market_exit_quantity is None
        )
        before_triggered = owes_whole_exit or (
            item.check_pre_fill_protection and _protection_triggers(before, bar)
        )
        after = positions_after.get(item.symbol)
        after_triggered = after is not None and _protection_triggers(after, bar)
        if before_triggered or after_triggered:
            conflicts.add(item.symbol)
    if conflicts:
        raise AmbiguousBarOrderingError(sorted(conflicts))


def _fills_inside_bar(
    intent: OrderIntent,
    positions: Mapping[str, PositionState],
    bars: dict[str, dict[str, float]],
    *,
    primary_symbol: str,
) -> bool:
    """Whether a limit reaches its price only after the bar's open."""
    symbol = intent.symbol or primary_symbol
    position = positions.get(symbol)
    timing = _intent_fill_timing(
        intent,
        bars.get(symbol, {}),
        position_side=position.side if position is not None else None,
    )
    return timing == "intrabar"


def _split_by_fill_time(
    decision: StrategyDecision,
    positions: Mapping[str, PositionState],
    bars: dict[str, dict[str, float]],
    *,
    primary_symbol: str,
) -> tuple[StrategyDecision, list[OrderIntent]]:
    """The part of a decision that fills at the bar's open, and the part inside it.

    A group runs whole with its latest leg. A whole-book target sizes and
    fills at the open.
    """
    if isinstance(decision, PortfolioWeights):
        return decision, []
    inside = {
        id(intent)
        for intent in decision
        if _fills_inside_bar(intent, positions, bars, primary_symbol=primary_symbol)
    }
    inside_groups = {
        intent.group_id
        for intent in decision
        if id(intent) in inside and intent.group_id is not None
    }

    def fills_inside(intent: OrderIntent) -> bool:
        return id(intent) in inside or (
            intent.group_id is not None and intent.group_id in inside_groups
        )

    return (
        [intent for intent in decision if not fills_inside(intent)],
        [intent for intent in decision if fills_inside(intent)],
    )


def _less_liquidated(
    intents: list[OrderIntent],
    liquidated: Mapping[str, float],
    ts: datetime,
    *,
    primary_symbol: str,
    quantity_step_of: Callable[[str], float | None] | None,
) -> tuple[list[OrderIntent], list[RuntimeEvent]]:
    """Take what a margin call liquidated of each symbol at the open off later closes.

    The counterpart of ``count_closes_toward_call``: whichever fills first,
    the position ends where the larger of the two reductions leaves it. A
    close of the whole position takes whatever is left; one the liquidation
    already covers is skipped (``covered_by_liquidation``).
    """
    kept: list[OrderIntent] = []
    events: list[RuntimeEvent] = []
    for intent in intents:
        symbol = intent.symbol or primary_symbol
        taken = liquidated.get(symbol, 0.0)
        if intent.action != "close" or intent.quantity is None or taken <= EPSILON:
            kept.append(intent)
            continue
        step = quantity_step_of(symbol) if quantity_step_of is not None else None
        left = near_quantity_grid(intent.quantity - taken, step)
        if left <= EPSILON:
            events.append(
                _skipped(
                    ts,
                    "covered_by_liquidation",
                    symbol=symbol,
                    requested_quantity=intent.quantity,
                    liquidated_quantity=taken,
                )
            )
            continue
        kept.append(replace(intent, quantity=left))
    return kept, events


def _closed_quantities(
    events: Iterable[PositionEvent], *, reason: str | None = None
) -> dict[str, float]:
    """The quantity reduced or closed of each symbol, of one reason or all."""
    closed: dict[str, float] = {}
    for event in events:
        if event.event_type in ("reduce", "close") and (reason is None or event.reason == reason):
            closed[event.symbol] = closed.get(event.symbol, 0.0) + event.fill_quantity
    return closed


def _commit_book(positions: dict[str, PositionState], book: Mapping[str, PositionState]) -> None:
    """Make ``positions`` the staged ``book``, keeping each surviving position's object."""
    for symbol in [symbol for symbol in positions if symbol not in book]:
        del positions[symbol]
    for symbol, staged in book.items():
        current = positions.get(symbol)
        if current is None:
            positions[symbol] = staged
            continue
        for item in fields(PositionState):
            setattr(current, item.name, getattr(staged, item.name))


class RollUnavailableError(ValueError):
    """A position held into its rolled symbol's switch bar cannot roll there.

    A backtest raises it and a simulation halts on it, the position left on
    the expiring contract. It is not an ``ExecutionUnavailableError``: no
    later bar prices the expiring contract, so nothing waits for one.
    """


@dataclass(frozen=True)
class ContractSwitch:
    """A rolled symbol's switch bar: the first bar of ``contract``, after ``expiring``.

    The bar's ``open`` is ``contract``'s and its ``previous_contract_open``
    is ``expiring``'s price at that open.
    """

    expiring: str
    contract: str


def execute_contract_switches(
    ts: datetime,
    positions: dict[str, PositionState],
    cash: float,
    decision: StrategyDecision,
    bars: Mapping[str, dict[str, float]],
    switches: Mapping[str, ContractSwitch],
    *,
    roll: bool,
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    get_margin: Callable[[str], MarginSpec | None],
    primary_symbol: str,
    eligible_exit_symbols: Container[str] | None = None,
    get_previous_volume: Callable[[str], float | None] | None = None,
    max_gross_exposure: float | None = None,
    max_net_exposure: float | None = None,
    exposure_prices: Mapping[str, float] | None = None,
    get_executable_quantity: Callable[[str, float], float] | None = None,
    round_up_quantity: Callable[[str, float], float] | None = None,
    quantity_step_of: Callable[[str], float | None] | None = None,
) -> tuple[StrategyDecision, ExecutionResult]:
    """Fill the expiring contracts' part of the switch bars at their open, before anything else.

    For each symbol in ``switches``, in this order:

    1. The market exits of its held position fill on the expiring contract at
       ``previous_contract_open``: its ``close`` intents without a limit (one
       in a group fills on its own, the rest of the group then trades as
       usual), a ``PortfolioWeights`` target of zero or of the other side, which
       closes it whole, and then a queued engine exit of a symbol in
       ``eligible_exit_symbols``. The exposure limits apply as to any
       decision.
    2. What remains rolls, unless ``roll`` is False (a halted account): a
       close at ``previous_contract_open``, then an open of the same side and
       quantity at the bar's open, with the closed position's ``group_id``
       and its stop and take-profit moved by the roll spread (the open
       minus ``previous_contract_open``), both with reason ``roll``.
    3. Is left to the caller: entries and adds fill on the new contract at
       the open, and stops and take-profits are checked there, as on any bar.
    4. Every intent for it carrying a price (a limit, stop or take-profit),
       with the rest of its group, is skipped as ``contract_roll``: its price
       was set against the expiring contract.

    Steps 1 and 2 are neither capped by volume or ADV nor count against
    either budget, and assume the expiring contract tradable; the open leg
    needs its side tradable on the bar, or ``RollUnavailableError`` is
    raised with nothing changed. A target that only resizes the position,
    and a rebalance residual, trade on the new contract after the roll.
    Each event names its contract.

    Returns the decision left for the bar and what filled; ``positions``
    holds the result.
    """
    decision, runtime_events = skip_switched_prices(ts, decision, switches, primary_symbol)

    held = [symbol for symbol in switches if symbol in positions]
    if not held:
        return decision, ExecutionResult(
            trades=[], events=[], cash_delta=0.0, runtime_events=runtime_events
        )
    book = deepcopy(positions)
    trades: list[TradeResult] = []
    events: list[PositionEvent] = []
    cash_delta = 0.0

    def take(result: ExecutionResult) -> None:
        nonlocal cash_delta
        trades.extend(result.trades)
        events.extend(result.events)
        runtime_events.extend(result.runtime_events)
        cash_delta += result.cash_delta

    # The expiring contract at the open: tradable, and priced at the open alone.
    expiring_bars = {
        symbol: dict.fromkeys(
            ("open", "high", "low", "close"),
            float(bars[symbol][PREVIOUS_CONTRACT_OPEN_COLUMN]),
        )
        for symbol in held
    }
    if isinstance(decision, PortfolioWeights):
        exits = [
            OrderIntent(action="close", symbol=symbol, reason=decision.reason)
            for symbol in held
            if decision.weights.get(symbol, 0.0) * side_multiplier(positions[symbol].side)
            <= EPSILON
        ]
    else:
        exits = [
            intent for intent in decision if _exits_switched_position(intent, held, primary_symbol)
        ]
        decision = [
            intent
            for intent in decision
            if not _exits_switched_position(intent, held, primary_symbol)
        ]
    if exits:
        before = deepcopy(book)
        result = execute_order_intents(
            exits,
            book,
            cash,
            ts,
            get_price=lambda symbol, intent: resolve_fill_price(
                expiring_bars[symbol], intent, position_side=book[symbol].side
            ),
            get_cost_model=get_cost_model,
            is_spot=is_spot,
            get_margin=get_margin,
            primary_symbol=primary_symbol,
            get_volume=get_previous_volume,
            get_executable_quantity=get_executable_quantity,
            round_up_quantity=round_up_quantity,
            quantity_step_of=quantity_step_of,
        )
        if max_gross_exposure is not None or max_net_exposure is not None:
            if exposure_prices is None:
                raise ValueError("portfolio exposure limits require explicit exposure_prices")
            validate_exposure_transition(
                positions_before=before,
                cash_before=cash,
                positions_after=book,
                cash_after=cash + result.cash_delta,
                prices={
                    **exposure_prices,
                    **{symbol: bar["open"] for symbol, bar in expiring_bars.items()},
                },
                get_cost_model=get_cost_model,
                is_spot=is_spot,
                max_gross_exposure=max_gross_exposure,
                max_net_exposure=max_net_exposure,
            )
        take(result)
        count_closes_toward_call(
            book, _closed_quantities(result.events), round_up_quantity=round_up_quantity
        )
    take(
        check_stop_targets(
            book,
            expiring_bars,
            ts,
            get_cost_model=get_cost_model,
            is_spot=is_spot,
            get_margin=get_margin,
            get_volume=get_previous_volume,
            eligible_symbols=(
                None
                if eligible_exit_symbols is None
                else {symbol for symbol in held if symbol in eligible_exit_symbols}
            ),
            get_executable_quantity=get_executable_quantity,
            round_up_quantity=round_up_quantity,
            queued_exits=True,
        )
    )
    events[:] = [replace(event, contract=switches[event.symbol].expiring) for event in events]

    for symbol in held:
        position = book.get(symbol)
        if position is None or not roll:
            continue
        switch = switches[symbol]
        bar = bars[symbol]
        open_side: Literal["buy", "sell"] = "buy" if position.side == "long" else "sell"
        if not order_side_is_tradable(bar, open_side):
            raise RollUnavailableError(
                f"{symbol} holds {position.quantity:g} {position.side} of {switch.expiring} into "
                f"its switch bar at {ts.isoformat()}, but {switch.contract} cannot be "
                f"{'bought' if open_side == 'buy' else 'sold'} on it, so the roll's open leg "
                "cannot fill"
            )
        cost_model = get_cost_model(symbol)
        volume = get_previous_volume(symbol) if get_previous_volume is not None else None
        expiring_price = expiring_bars[symbol]["open"]
        price = float(bar["open"])
        trade, close_event, proceeds, _ = build_close_event(
            position,
            ts,
            expiring_price,
            cost_model,
            REASON_ROLL,
            spot=is_spot(symbol),
            margin=get_margin(symbol),
            bar_volume=volume,
        )
        del book[symbol]
        trades.append(trade)
        events.append(replace(close_event, contract=switch.expiring))
        cash_delta += proceeds
        quantity = position.quantity
        _, opened = apply_execution_fill(
            book,
            cash + cash_delta,
            Fill(
                symbol=symbol,
                side=position.side,
                price=price,
                quantity=quantity,
                commission=cost_model.calc_commission(price, quantity),
                slippage=cost_model.calc_slippage(price, quantity, bar_volume=volume),
                tax=cost_model.calc_tax(price, quantity),
            ),
            ts,
            order_side=open_side,
            cost_model=cost_model,
            spot=is_spot(symbol),
            margin=get_margin(symbol),
            reason=REASON_ROLL,
            group_id=position.group_id,
            quantity_step=position.quantity_step,
        )
        events.extend(replace(event, contract=switch.contract) for event in opened.events)
        cash_delta += opened.cash_delta
        rolled = book[symbol]
        spread = price - expiring_price
        if position.stop_price is not None:
            rolled.stop_price = position.stop_price + spread
        if position.take_profit_price is not None:
            rolled.take_profit_price = position.take_profit_price + spread
        # An engine exit not yet eligible here stays owed on the new contract.
        rolled.pending_market_exit_reason = position.pending_market_exit_reason
        rolled.pending_market_exit_quantity = position.pending_market_exit_quantity

    _commit_book(positions, book)
    return decision, ExecutionResult(
        trades=trades, events=events, cash_delta=cash_delta, runtime_events=runtime_events
    )


def skip_switched_prices(
    ts: datetime, decision: StrategyDecision, switches: Container[str], primary_symbol: str
) -> tuple[StrategyDecision, list[RuntimeEvent]]:
    """``decision`` without its intents for a symbol in ``switches`` that carry a
    price (a limit, stop or take-profit), each with the rest of its group, and
    a ``decision_skipped`` event (reason ``contract_roll``) per intent dropped.

    The price was set against the expiring contract.
    """
    if isinstance(decision, PortfolioWeights):
        return decision, []
    priced_groups = {
        intent.group_id
        for intent in decision
        if intent.group_id is not None and _carries_switched_price(intent, switches, primary_symbol)
    }
    skipped = [
        intent
        for intent in decision
        if _carries_switched_price(intent, switches, primary_symbol)
        or intent.group_id in priced_groups - {None}
    ]
    events = [
        _skipped(
            ts,
            "contract_roll",
            symbol=intent.symbol or primary_symbol,
            action=intent.action,
            **({"group_id": intent.group_id} if intent.group_id is not None else {}),
        )
        for intent in skipped
    ]
    skipped_ids = {id(intent) for intent in skipped}
    return [intent for intent in decision if id(intent) not in skipped_ids], events


def _carries_switched_price(
    intent: OrderIntent, switches: Container[str], primary_symbol: str
) -> bool:
    return (intent.symbol or primary_symbol) in switches and (
        intent.limit_price is not None
        or intent.stop_price is not None
        or intent.take_profit_price is not None
    )


def _exits_switched_position(
    intent: OrderIntent, held: Container[str], primary_symbol: str
) -> bool:
    return (
        intent.action == "close"
        and intent.limit_price is None
        and (intent.symbol or primary_symbol) in held
    )


def name_bar_contracts(result: ExecutionResult, contracts: Mapping[str, str]) -> None:
    """Name the contract of each fill of a rolled symbol that names none: its bar's.

    ``contracts`` maps each rolled symbol to its bar's contract; a fill that
    traded the expiring contract on a switch bar is named already.
    """
    result.events[:] = [
        replace(event, contract=contracts[event.symbol])
        if event.contract is None and event.symbol in contracts
        else event
        for event in result.events
    ]


def execute_pending_decision_and_stops(
    ts: datetime,
    positions: dict[str, PositionState],
    cash: float,
    pending_decision: StrategyDecision,
    bars: dict[str, dict[str, float]],
    *,
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    get_margin: Callable[[str], MarginSpec | None],
    primary_symbol: str,
    max_position_notional: float | None = None,
    max_order_notional: float | None = None,
    max_bar_volume_participation_rate: float | None = None,
    max_adv_participation_rate: float | None = None,
    get_previous_volume: Callable[[str], float | None] | None = None,
    get_lagged_adv: Callable[[str], float | None] | None = None,
    used_bar_quantity_by_symbol: dict[str, float] | None = None,
    used_adv_quantity_by_symbol: dict[str, float] | None = None,
    eligible_stop_symbols: set[str] | None = None,
    max_gross_exposure: float | None = None,
    max_net_exposure: float | None = None,
    exposure_prices: Mapping[str, float] | None = None,
    rebalance_state: PortfolioRebalanceState | None = None,
    rebalance_residual_policy: RebalanceResidualPolicy = "discard",
    get_executable_quantity: Callable[[str, float], float] | None = None,
    validate_intent_prices: Callable[[str, OrderIntent], None] | None = None,
    get_min_notional: Callable[[str], float | None] | None = None,
    round_up_quantity: Callable[[str, float], float] | None = None,
    entries_refused: bool = False,
    quantity_step_of: Callable[[str], float | None] | None = None,
    bar_cap_exempt_exits: Container[str] = frozenset(),
) -> tuple[float, ExecutionResult]:
    """Fill pending decisions and causally eligible protective exits, in bar time.

    Orders marketable at the bar's open fill first, then the queued market
    exits, which belong to the open too and read no trigger price. Limits that
    reach their price only after the open fill next, on what the open left of
    each position and of its liquidity budget; a position the open closed
    lends its same-bar protection to none a limit opens. Stops and targets
    are checked last, the open's own crossings included, as when nothing fills
    inside the bar. A stop or target the bar triggers on a symbol a limit
    fills inside the bar, or a whole position still owed a market exit there,
    cannot be ordered from OHLCV and raises ``AmbiguousBarOrderingError``
    (``_validate_no_ambiguous_stop_conflicts``); while that can happen the bar
    runs on a copy, committed only once the check passes.

    Positions already open before this bar and entries known to fill at the
    bar open may trigger protection on this bar. Protection on a new resting
    limit fill starts on the next bar because OHLCV cannot
    establish whether the bar's stop/target occurred before or after entry.
    Backtest and real-time simulation share this conservative convention.
    Live broker execution intentionally does not call it. Open and limit fills
    use ``get_previous_volume`` so their liquidity cap and impact never depend
    on information completed after the fill timestamp.

    Every exit (a close, a reduction, a stop, target or queued exit) of a
    symbol in ``bar_cap_exempt_exits`` is not capped by
    ``max_bar_volume_participation_rate``; it still counts toward that budget,
    and the ADV cap still applies. The engines pass a rolled symbol on its
    switch session (``on_switch_session``), where the previous bar can be the
    new contract's, thin until the old one expires.

    A margin call's queued reduction and the strategy's closes of the same
    symbol count toward each other, whichever fills first
    (``count_closes_toward_call``, ``_less_liquidated``). With
    ``entries_refused`` (an account in margin call) a whole-book target or
    residual runs only its reductions, and its additions are skipped as
    ``margin_call``; an intent list arrives already without entries
    (``refuse_entries_in_margin_call``).

    Returns (updated cash, combined ExecutionResult for both phases).
    """
    trades: list[TradeResult] = []
    events: list[PositionEvent] = []
    runtime_events: list[RuntimeEvent] = []
    resting_intents: list[OrderIntent] = []
    cash_delta_total = 0.0
    next_rebalance_state: PortfolioRebalanceState | None = None
    same_bar_protection_symbols = set(positions)
    if eligible_stop_symbols is not None:
        same_bar_protection_symbols.intersection_update(eligible_stop_symbols)

    if pending_decision and rebalance_state is not None:
        raise ValueError("cannot execute a new decision while a portfolio residual is pending")
    enforce_portfolio_limits = max_gross_exposure is not None or max_net_exposure is not None
    if enforce_portfolio_limits and exposure_prices is None:
        raise ValueError("portfolio exposure limits require explicit exposure_prices")

    if isinstance(pending_decision, PortfolioWeights):
        same_bar_protection_symbols.update(pending_decision.weights)
    elif rebalance_state is not None:
        same_bar_protection_symbols.update(
            order.intent.symbol for order in rebalance_state.orders if order.phase == "addition"
        )
    else:
        for intent in pending_decision:
            symbol = intent.symbol or primary_symbol
            if intent.action in ("long", "short") and _intent_executes_at_open(
                intent,
                bars.get(symbol, {}),
            ):
                same_bar_protection_symbols.add(symbol)

    open_decision, inside_decision = _split_by_fill_time(
        pending_decision, positions, bars, primary_symbol=primary_symbol
    )
    rebalance_inside = rebalance_state is not None and any(
        _fills_inside_bar(order.intent, positions, bars, primary_symbol=primary_symbol)
        for order in rebalance_state.orders
    )
    # A fill inside the bar may yet meet a protective exit it cannot be
    # ordered against: the whole bar then runs on a copy, so a refusal leaves
    # no mutation behind.
    staged = bool(inside_decision) or rebalance_inside
    book = deepcopy(positions) if staged else positions
    bar_used = dict(used_bar_quantity_by_symbol or {})
    if not staged and used_bar_quantity_by_symbol is not None:
        bar_used = used_bar_quantity_by_symbol
    adv_used = used_adv_quantity_by_symbol
    if staged and used_adv_quantity_by_symbol is not None:
        adv_used = dict(used_adv_quantity_by_symbol)

    def get_fresh_reference_price(sym: str) -> float | None:
        raw_price = bars.get(sym, {}).get("open")
        if raw_price is None or not isfinite(raw_price) or raw_price <= 0:
            return None
        return float(raw_price)

    def get_valuation_price(sym: str) -> float | None:
        return get_fresh_reference_price(sym) or (exposure_prices or {}).get(sym)

    def get_execution_volume(sym: str) -> float | None:
        return get_previous_volume(sym) if get_previous_volume else None

    def run_decision(
        decision: StrategyDecision,
        state: PortfolioRebalanceState | None,
        cash: float,
    ) -> ExecutionResult:
        """Fill one phase's part of the decision into ``book``."""
        strict_rebalance = (
            isinstance(decision, PortfolioWeights) and rebalance_residual_policy == "fail"
        )
        retained_rebalance = (
            isinstance(decision, PortfolioWeights) or state is not None
        ) and rebalance_residual_policy != "discard"
        stage_execution = enforce_portfolio_limits or retained_rebalance
        execution_positions = deepcopy(book) if stage_execution else book
        execution_adv_quantities = dict(adv_used or {}) if stage_execution else None
        adv_quantities = execution_adv_quantities if stage_execution else adv_used

        def get_price(sym: str, action: OrderIntent) -> float | None:
            return resolve_fill_price(
                bars.get(sym, {}),
                action,
                position_side=(
                    execution_positions[sym].side if sym in execution_positions else None
                ),
            )

        # Admission values held positions at this bar's open, or their last
        # mark without one, and an entry at its own fill price.
        execution_marks = {
            symbol: price for symbol in book if (price := get_valuation_price(symbol)) is not None
        }
        common_kwargs = {
            "get_price": get_price,
            "get_cost_model": get_cost_model,
            "is_spot": is_spot,
            "get_margin": get_margin,
            "marks": execution_marks,
            "primary_symbol": primary_symbol,
            "max_position_notional": max_position_notional,
            "max_order_notional": max_order_notional,
            "max_bar_volume_participation_rate": max_bar_volume_participation_rate,
            "max_adv_participation_rate": max_adv_participation_rate,
            "get_volume": get_execution_volume,
            "get_lagged_adv": get_lagged_adv,
            "get_executable_quantity": get_executable_quantity,
            "get_min_notional": get_min_notional,
            "round_up_quantity": round_up_quantity,
            "quantity_step_of": quantity_step_of,
            "bar_cap_exempt_exits": bar_cap_exempt_exits,
        }
        refusals: list[RuntimeEvent] = []
        if isinstance(decision, PortfolioWeights) or state is not None:
            if rebalance_residual_policy == "discard":
                if state is not None:
                    raise ValueError("discard policy cannot retain a portfolio rebalance residual")
                assert isinstance(decision, PortfolioWeights)
                fill_result = execute_portfolio_weights(
                    decision,
                    execution_positions,
                    cash,
                    ts,
                    get_reference_price=lambda sym: bars.get(sym, {}).get("open"),
                    used_bar_quantity_by_symbol=bar_used,
                    used_adv_quantity_by_symbol=adv_quantities,
                    reductions_only=entries_refused,
                    **common_kwargs,
                )
                if entries_refused:
                    refusals = _withheld_addition_events(ts, fill_result.pending_rebalance)
                    fill_result.pending_rebalance = None
            else:
                if state is None:
                    assert isinstance(decision, PortfolioWeights)
                    unreachable: list[tuple[str, float, float]] = []
                    state, _ = _plan_portfolio_weights(
                        decision,
                        execution_positions,
                        cash,
                        get_reference_price=get_valuation_price,
                        get_fresh_price=get_fresh_reference_price,
                        get_cost_model=get_cost_model,
                        is_spot=is_spot,
                        get_executable_quantity=get_executable_quantity,
                        round_up_quantity=round_up_quantity,
                        unreachable=unreachable,
                        quantity_step_of=quantity_step_of,
                    )
                    refusals.extend(_unreachable_quantity_events(ts, unreachable))
                if entries_refused:
                    refusals.extend(_withheld_addition_events(ts, state))
                    state = replace(
                        state,
                        orders=tuple(order for order in state.orders if order.phase == "reduction"),
                        unresolved_legs=(),
                    )
                fill_result = execute_portfolio_rebalance_slice(
                    state,
                    execution_positions,
                    cash,
                    ts,
                    residual_policy=rebalance_residual_policy,
                    get_fresh_price=get_fresh_reference_price,
                    used_bar_quantity_by_symbol=bar_used,
                    used_adv_quantity_by_symbol=adv_quantities,
                    **common_kwargs,
                )
                if strict_rebalance and fill_result.pending_rebalance is not None:
                    residual_symbols = sorted(
                        {order.intent.symbol for order in fill_result.pending_rebalance.orders}
                        | {leg.symbol for leg in fill_result.pending_rebalance.unresolved_legs}
                    )
                    raise ValueError(
                        "PortfolioWeights fail policy rejected incomplete execution; "
                        f"residual remains for {residual_symbols}"
                    )
        else:
            refusals = _untradable_side_events(
                decision, execution_positions, bars, ts, primary_symbol=primary_symbol
            )
            # execute_order_intents raises rather than silently skipping a
            # leg with no price, so a grouped decision never fills some legs
            # and not others.
            fill_result = execute_order_intents(
                decision,
                execution_positions,
                cash,
                ts,
                **common_kwargs,
                used_bar_quantity_by_symbol=bar_used,
                used_adv_quantity_by_symbol=adv_quantities,
                atomic_groups=True,
                validate_intent_prices=validate_intent_prices,
            )
        if enforce_portfolio_limits:
            assert exposure_prices is not None
            validation_prices = dict(exposure_prices)
            validation_prices.update({event.symbol: event.price for event in fill_result.events})
            validate_exposure_transition(
                positions_before=book,
                cash_before=cash,
                positions_after=execution_positions,
                cash_after=cash + fill_result.cash_delta,
                prices=validation_prices,
                get_cost_model=get_cost_model,
                is_spot=is_spot,
                max_gross_exposure=max_gross_exposure,
                max_net_exposure=max_net_exposure,
            )
        if stage_execution:
            book.clear()
            book.update(execution_positions)
            if adv_used is not None and execution_adv_quantities is not None:
                adv_used.clear()
                adv_used.update(execution_adv_quantities)
        fill_result.runtime_events[:0] = refusals
        return fill_result

    def take(result: ExecutionResult) -> None:
        nonlocal cash, cash_delta_total
        trades.extend(result.trades)
        events.extend(result.events)
        runtime_events.extend(result.runtime_events)
        resting_intents.extend(result.resting_intents)
        cash_delta_total += result.cash_delta
        cash += result.cash_delta

    def protect(queued_exits: bool | None) -> ExecutionResult:
        result = check_stop_targets(
            book,
            bars,
            ts,
            get_cost_model=get_cost_model,
            is_spot=is_spot,
            get_margin=get_margin,
            max_bar_volume_participation_rate=max_bar_volume_participation_rate,
            max_adv_participation_rate=max_adv_participation_rate,
            get_volume=get_previous_volume,
            get_lagged_adv=get_lagged_adv,
            used_bar_quantity_by_symbol=bar_used,
            used_adv_quantity_by_symbol=adv_used,
            eligible_symbols=same_bar_protection_symbols,
            get_executable_quantity=get_executable_quantity,
            round_up_quantity=round_up_quantity,
            queued_exits=queued_exits,
            bar_cap_exempt_exits=bar_cap_exempt_exits,
        )
        take(result)
        return result

    # ── At the open ──
    open_rebalance = None if rebalance_inside else rebalance_state
    if open_decision or open_rebalance is not None:
        result = run_decision(open_decision, open_rebalance, cash)
        take(result)
        next_rebalance_state = result.pending_rebalance
        count_closes_toward_call(
            book, _closed_quantities(result.events), round_up_quantity=round_up_quantity
        )
    protective: list[ExecutionResult] = []
    if not (inside_decision or rebalance_inside):
        if book:
            protective.append(protect(None))
    else:
        if book:
            protective.append(protect(True))
        # A position the open closed lends no protection to one a limit
        # opens inside the bar: that protection starts on the next bar.
        same_bar_protection_symbols.intersection_update(book)

        # ── Inside the bar ──
        inside_decision, covered = _less_liquidated(
            inside_decision,
            _closed_quantities(
                protective[0].events if protective else [], reason=REASON_LIQUIDATION
            ),
            ts,
            primary_symbol=primary_symbol,
            quantity_step_of=quantity_step_of,
        )
        runtime_events.extend(covered)
        inside_rebalance = rebalance_state if rebalance_inside else None
        candidates = _resting_fill_candidates(
            inside_decision,
            book,
            bars,
            primary_symbol=primary_symbol,
            rebalance_state=inside_rebalance,
        )
        before = deepcopy(book)
        result = run_decision(inside_decision, inside_rebalance, cash)
        _validate_no_ambiguous_stop_conflicts(
            candidates, before, book, result.events, bars, same_bar_protection_symbols
        )
        take(result)
        if inside_rebalance is not None:
            next_rebalance_state = result.pending_rebalance
        count_closes_toward_call(
            book, _closed_quantities(result.events), round_up_quantity=round_up_quantity
        )
        if book:
            protective.append(protect(False))

    # A stop or target owns its symbol's rebalance legs; a margin call's
    # reduction counts them instead.
    protective_exit_reasons = {
        event.symbol: event.reason
        for result in protective
        for event in result.events
        if event.reason in (REASON_STOP_LOSS, REASON_TAKE_PROFIT)
    }
    protective_exit_reasons.update(
        {
            event.symbol: str(event.detail["exit_reason"])
            for result in protective
            for event in result.runtime_events
            if event.symbol is not None
            and event.detail.get("reason") == "protective_exit_deferred"
            and event.detail.get("exit_reason") != REASON_LIQUIDATION
        }
    )
    if next_rebalance_state is not None and protective_exit_reasons:
        next_rebalance_state, cancellation_events = _cancel_rebalance_symbols(
            next_rebalance_state,
            protective_exit_reasons,
            ts,
        )
        runtime_events.extend(cancellation_events)

    if staged:
        _commit_book(positions, book)
        if used_bar_quantity_by_symbol is not None:
            used_bar_quantity_by_symbol.clear()
            used_bar_quantity_by_symbol.update(bar_used)
        if used_adv_quantity_by_symbol is not None and adv_used is not None:
            used_adv_quantity_by_symbol.clear()
            used_adv_quantity_by_symbol.update(adv_used)
    return cash, ExecutionResult(
        trades=trades,
        events=events,
        cash_delta=cash_delta_total,
        runtime_events=coalesce_runtime_events(runtime_events),
        pending_rebalance=next_rebalance_state,
        resting_intents=resting_intents,
    )
