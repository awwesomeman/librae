"""Account margin: the requirement an account's equity must cover.

A run is one account, and its positions share one margin pool (cross
margin). Each position requires an initial and a maintenance amount at a
mark price; the account compares their sums with its equity. Admission
spends ``available_margin`` (equity less initial margin), and a margin call
starts when equity falls below maintenance margin. Backtest, simulation and
live planning share these functions so the three cannot disagree on what an
account can hold. See docs/decisions/2026-12-05-account-level-margin.md.

A fully paid spot long requires its whole market value at both levels, so
it adds the same amount to equity and to each requirement: with no margin
position left, ``equity < maintenance_margin`` reduces to negative cash,
which the call repays by selling spot.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass, field

from librae.core import EPSILON

from .cost_model import CostModel
from .strategy import PositionSide, PositionState

# The reason engine-owned margin-call and bankruptcy exits carry.
REASON_LIQUIDATION = "liquidation"

_BISECTION_STEPS = 80
# A reduction must exceed the engine's quantity resolution (EPSILON) to fill.
_SMALLEST_REDUCTION = 10 * EPSILON


@dataclass(frozen=True)
class AccountMargin:
    """One account's equity and margin requirements at one set of marks."""

    equity: float
    initial_margin: float
    maintenance_margin: float

    @property
    def available_margin(self) -> float:
        """Equity left after the initial requirement: what an entry may use."""
        return self.equity - self.initial_margin

    @property
    def below_maintenance(self) -> bool:
        """Whether equity no longer covers the maintenance requirement."""
        return self.equity < self.maintenance_margin - _tolerance(self.maintenance_margin)

    @property
    def bankrupt(self) -> bool:
        """Whether equity is gone: the account cannot meet any call."""
        return self.equity <= 0.0


@dataclass(frozen=True)
class MarginEvaluation:
    """What one equity point means for an account's margin call.

    ``reductions`` are quantities to queue on top of exits already queued.
    ``in_margin_call`` is the account's state after this point, and
    ``bankrupt`` asks the engine to close everything and stop trading.
    """

    account: AccountMargin
    reductions: dict[str, float] = field(default_factory=dict)
    in_margin_call: bool = False
    bankrupt: bool = False


def _tolerance(amount: float) -> float:
    return EPSILON * max(1.0, abs(amount))


def _is_fully_paid(side: PositionSide, *, spot: bool) -> bool:
    """A spot long is paid in full; anything else is held on margin."""
    return spot and side == "long"


def initial_requirement(
    side: PositionSide,
    quantity: float,
    price: float,
    cost_model: CostModel,
) -> float:
    """Initial margin of ``quantity`` at ``price``: the side's rate of mark notional.

    A spot long's rate is 1 (see ``validate_fully_paid_spot``), so it
    requires its market value.
    """
    return price * quantity * cost_model.multiplier * cost_model.margin_rate(side)


def _maintenance_requirement(
    side: PositionSide,
    quantity: float,
    price: float,
    cost_model: CostModel,
    *,
    spot: bool,
) -> float:
    """Maintenance margin of ``quantity`` at ``price``.

    A fully paid spot long requires its market value; every other position
    the maintenance rate of mark notional.
    """
    notional = price * quantity * cost_model.multiplier
    if _is_fully_paid(side, spot=spot):
        return notional
    return notional * cost_model.maintenance_margin_rate


def validate_fully_paid_spot(symbol: str, instrument_type: str, cost_model: CostModel) -> None:
    """Refuse a spot long margin rate other than 1.

    A spot long is fully paid: a lower rate would hold more than the cash
    paid for it, a margin loan, with no interest charged on the borrowed
    amount; a higher one would require more than its market value.
    """
    if instrument_type == "spot" and cost_model.long_margin_rate != 1.0:
        raise ValueError(
            f"{symbol!r} is spot with long_margin_rate={cost_model.long_margin_rate!r}; a spot "
            "long is fully paid, so its rate must be 1. A margin loan would need an interest "
            "charge on the borrowed amount, which is not modelled; trade a contract for leverage"
        )


def _equity_and_requirements(
    cash: float,
    positions: Mapping[str, PositionState],
    *,
    get_price: Callable[[str, PositionState], float],
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool] | None,
) -> AccountMargin:
    from .executor import calc_equity

    equity, _ = calc_equity(
        cash, dict(positions), get_price=get_price, get_cost_model=get_cost_model
    )
    initial = 0.0
    maintenance = 0.0
    for symbol, position in positions.items():
        price = get_price(symbol, position)
        cost_model = get_cost_model(symbol)
        initial += initial_requirement(position.side, position.quantity, price, cost_model)
        if is_spot is not None:
            maintenance += _maintenance_requirement(
                position.side,
                position.quantity,
                price,
                cost_model,
                spot=is_spot(symbol),
            )
    return AccountMargin(equity=equity, initial_margin=initial, maintenance_margin=maintenance)


def calc_account_margin(
    cash: float,
    positions: Mapping[str, PositionState],
    *,
    get_price: Callable[[str, PositionState], float],
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
) -> AccountMargin:
    """Equity, initial and maintenance margin of an account at the given marks."""
    return _equity_and_requirements(
        cash,
        positions,
        get_price=get_price,
        get_cost_model=get_cost_model,
        is_spot=is_spot,
    )


def calc_available_margin(
    cash: float,
    positions: Mapping[str, PositionState],
    *,
    get_price: Callable[[str, PositionState], float],
    get_cost_model: Callable[[str], CostModel],
) -> float:
    """``calc_account_margin(...).available_margin``, which needs no maintenance terms."""
    return _equity_and_requirements(
        cash,
        positions,
        get_price=get_price,
        get_cost_model=get_cost_model,
        is_spot=None,
    ).available_margin


def _project_close(
    cash: float,
    positions: dict[str, PositionState],
    symbol: str,
    quantity: float,
    price: float,
    cost_model: CostModel,
) -> float:
    """Close ``quantity`` of ``symbol`` at ``price`` on a projected book; return its cash."""
    from .executor import close_position, reduce_position

    position = positions[symbol]
    _, proceeds, fully_closed = close_position(position, price, cost_model, quantity=quantity)
    if fully_closed:
        del positions[symbol]
    else:
        reduce_position(position, quantity)
    return cash + proceeds


def _smallest_sufficient_quantity(
    surplus: float,
    held: float,
    price: float,
    side: PositionSide,
    cost_model: CostModel,
) -> float:
    """Smallest quantity whose close at ``price`` lifts ``surplus`` (equity less initial) to zero.

    Closing at the mark releases the quantity's initial requirement and
    costs its exit costs; the result is ``held`` when no smaller close
    suffices.
    """

    def surplus_after(quantity: float) -> float:
        released = initial_requirement(side, quantity, price, cost_model)
        return surplus + released - cost_model.total_cost(price, quantity)

    if surplus_after(held) < 0.0:
        return held
    low, high = 0.0, held
    for _ in range(_BISECTION_STEPS):
        middle = (low + high) / 2.0
        if surplus_after(middle) >= 0.0:
            high = middle
        else:
            low = middle
    return high


def evaluate_margin(
    cash: float,
    positions: Mapping[str, PositionState],
    *,
    prices: Mapping[str, float],
    get_cost_model: Callable[[str], CostModel],
    is_spot: Callable[[str], bool],
    round_up_quantity: Callable[[str, float], float],
    in_margin_call: bool,
) -> MarginEvaluation:
    """Judge one equity point and size the reductions a margin call needs.

    ``prices`` are the marks the equity point records. A call is met by
    reductions that restore ``initial_margin <= equity`` on a projected copy
    of the account, each close at its mark less estimated exit costs. Exits
    already queued count as closed (a queued full exit is never shrunk).
    Margin positions go first, worst unrealized PnL first, each by the
    smallest executable quantity that suffices; fully paid spot longs are
    sold, again worst first, only when every margin position is closed and
    projected cash is still negative. A projected equity at or below zero
    closes everything as a bankrupt account.

    ``round_up_quantity(symbol, quantity)`` gives the smallest executable
    quantity not below ``quantity``. A reduction that would leave less than
    an executable quantity closes the position instead, so no remainder is
    left that no order could close. The state is cleared at the first point
    where equity covers maintenance and no ``liquidation`` exit is queued.
    """

    def mark(symbol: str, _position: PositionState) -> float:
        return prices[symbol]

    account = calc_account_margin(
        cash, positions, get_price=mark, get_cost_model=get_cost_model, is_spot=is_spot
    )
    if account.bankrupt:
        return MarginEvaluation(account=account, bankrupt=True)
    liquidation_queued = any(
        position.pending_market_exit_reason == REASON_LIQUIDATION for position in positions.values()
    )
    if not account.below_maintenance:
        return MarginEvaluation(
            account=account, in_margin_call=in_margin_call and liquidation_queued
        )

    projected = deepcopy(dict(positions))
    projected_cash = cash
    # A queued exit is already on its way out: project it first.
    closable: list[str] = []
    for symbol, position in list(projected.items()):
        reason = position.pending_market_exit_reason
        queued = position.pending_market_exit_quantity
        if reason is not None and (queued is None or queued >= position.quantity - EPSILON):
            projected_cash = _project_close(
                projected_cash,
                projected,
                symbol,
                position.quantity,
                prices[symbol],
                get_cost_model(symbol),
            )
            continue
        if reason is not None and queued is not None and queued > EPSILON:
            projected_cash = _project_close(
                projected_cash, projected, symbol, queued, prices[symbol], get_cost_model(symbol)
            )
        closable.append(symbol)

    def projected_account() -> AccountMargin:
        return calc_account_margin(
            projected_cash,
            projected,
            get_price=mark,
            get_cost_model=get_cost_model,
            is_spot=is_spot,
        )

    def unrealized(symbol: str) -> float:
        position = projected[symbol]
        direction = -1.0 if position.side == "short" else 1.0
        return (
            get_cost_model(symbol).calc_pnl(position.entry_price, prices[symbol], position.quantity)
            * direction
        )

    margin_symbols = sorted(
        (
            symbol
            for symbol in closable
            if not _is_fully_paid(projected[symbol].side, spot=is_spot(symbol))
        ),
        key=lambda symbol: (unrealized(symbol), symbol),
    )
    paid_symbols = sorted(
        (
            symbol
            for symbol in closable
            if _is_fully_paid(projected[symbol].side, spot=is_spot(symbol))
        ),
        key=lambda symbol: (unrealized(symbol), symbol),
    )
    reductions: dict[str, float] = {}
    for symbol in [*margin_symbols, *paid_symbols]:
        state = projected_account()
        if state.bankrupt:
            break
        surplus = state.available_margin
        if surplus >= -_tolerance(state.initial_margin):
            break
        position = projected[symbol]
        cost_model = get_cost_model(symbol)
        if position.quantity <= EPSILON:
            continue
        quantity = _smallest_sufficient_quantity(
            surplus, position.quantity, prices[symbol], position.side, cost_model
        )
        quantity = min(
            round_up_quantity(symbol, max(quantity, _SMALLEST_REDUCTION)), position.quantity
        )
        if not _executable(round_up_quantity, symbol, position.quantity - quantity):
            quantity = position.quantity
        if quantity <= EPSILON:
            continue
        projected_cash = _project_close(
            projected_cash, projected, symbol, quantity, prices[symbol], cost_model
        )
        reductions[symbol] = quantity
    if projected_account().bankrupt:
        return MarginEvaluation(account=account, bankrupt=True)
    return MarginEvaluation(
        account=account,
        reductions=reductions,
        in_margin_call=in_margin_call or bool(reductions),
    )


def _executable(
    round_up_quantity: Callable[[str, float], float], symbol: str, quantity: float
) -> bool:
    """Whether a remainder of ``quantity`` is nothing, or an order could close it."""
    if quantity <= EPSILON:
        return True
    return round_up_quantity(symbol, quantity) <= quantity + _tolerance(quantity)


def queue_margin_reductions(
    positions: Mapping[str, PositionState],
    reductions: Mapping[str, float],
) -> None:
    """Queue ``reductions`` as ``liquidation`` market exits on top of queued ones."""
    for symbol, quantity in reductions.items():
        position = positions[symbol]
        queued = (
            position.pending_market_exit_quantity
            if position.pending_market_exit_reason == REASON_LIQUIDATION
            else None
        )
        total = (queued or 0.0) + quantity
        position.pending_market_exit_reason = REASON_LIQUIDATION
        position.pending_market_exit_quantity = (
            None if total >= position.quantity - EPSILON else total
        )


def margin_call_detail(evaluation: MarginEvaluation) -> dict[str, object]:
    """The ``margin_call`` runtime event's detail for one evaluation."""
    account = evaluation.account
    return {
        "equity": account.equity,
        "initial_margin": account.initial_margin,
        "maintenance_margin": account.maintenance_margin,
        "reductions": [
            {"symbol": symbol, "quantity": quantity}
            for symbol, quantity in sorted(evaluation.reductions.items())
        ],
        "bankrupt": evaluation.bankrupt,
    }
