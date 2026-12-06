"""Executable quantity contracts shared by backtest, simulation, and live planning."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from librae.config.symbols import SymbolInfo, get_symbol, resolve_symbol
from librae.core.cost_model import CostModel
from librae.core.executor import (
    REASON_FORCE_CLOSE,
    check_stop_targets,
    execute_order_intents,
    execute_pending_decision_and_stops,
    execute_portfolio_weights,
    liquidate_all,
)
from librae.core.run_config import AccountConfig, RunConfig
from librae.core.strategy import OrderIntent, PortfolioWeights, PositionState

from tests.margin_terms import margin_of

TS = datetime(2026, 9, 8, tzinfo=UTC)


def _instrument(
    symbol: str,
    *,
    quantity_step: float,
    min_quantity: float | None = None,
    price_increment: float | None = None,
    min_notional: float | None = None,
) -> SymbolInfo:
    return SymbolInfo(
        symbol=symbol,
        market="test",
        data_source="test",
        instrument_type="spot",
        multiplier=1.0,
        data_adapter="test",
        venue_symbol=symbol,
        currency="USD",
        quantity_step=quantity_step,
        min_quantity=min_quantity,
        price_increment=price_increment,
        min_notional=min_notional,
    )


def _normalizer(instruments: dict[str, SymbolInfo]):
    return lambda symbol, quantity: instruments[symbol].normalize_quantity(quantity)


def _execute(
    intents: list[OrderIntent],
    instruments: dict[str, SymbolInfo],
    *,
    atomic_groups: bool = False,
    max_position_notional: float | None = None,
    max_volume_quantity: float | None = None,
):
    return execute_order_intents(
        intents,
        {},
        100_000.0,
        TS,
        get_price=lambda _symbol, _intent: 100.0,
        get_cost_model=lambda _symbol: CostModel.zero(),
        is_spot=lambda _symbol: True,
        get_margin=margin_of(),
        primary_symbol=next(iter(instruments)),
        atomic_groups=atomic_groups,
        max_position_notional=max_position_notional,
        max_bar_volume_participation_rate=(1.0 if max_volume_quantity is not None else None),
        get_volume=(
            (lambda _symbol: max_volume_quantity) if max_volume_quantity is not None else None
        ),
        get_executable_quantity=_normalizer(instruments),
        validate_intent_prices=lambda symbol, intent: instruments[symbol].validate_order_prices(
            intent
        ),
        get_min_notional=lambda symbol: instruments[symbol].min_notional,
    )


def test_symbol_quantity_uses_decimal_rounding_toward_zero() -> None:
    instrument = _instrument("COIN", quantity_step=0.001, min_quantity=0.005)

    assert instrument.normalize_quantity(1.2349) == pytest.approx(1.234)
    assert instrument.normalize_quantity(0.0049) == 0.0


def test_builtin_futures_and_equity_declare_whole_units() -> None:
    for symbol in ("TXFR1", "MXFR1", "TMFR1", "MU"):
        instrument = get_symbol(symbol)
        assert instrument.quantity_step == 1.0
        assert instrument.min_quantity == 1.0


def test_instrument_override_supplies_crypto_step_and_minimum() -> None:
    config = RunConfig(
        strategy_name="quantity",
        symbols=["COIN"],
        timeframe="H1",
        market="crypto",
        data_source="test",
        account=AccountConfig(currency="USD", initial_cash=10_000.0),
        mode="backtest",
        instrument_overrides={
            "COIN": {
                "data_adapter": "test",
                "instrument_type": "spot",
                "currency": "USD",
                "quantity_step": 0.01,
                "min_quantity": 0.05,
            }
        },
        symbol_cost_overrides={"COIN": {"multiplier": 1.0}},
    )

    instrument = resolve_symbol(config, "COIN")

    assert instrument.normalize_quantity(0.079) == pytest.approx(0.07)
    assert instrument.normalize_quantity(0.049) == 0.0


def test_explicit_quantity_is_normalized_before_fill() -> None:
    instruments = {"FUT": _instrument("FUT", quantity_step=1.0, min_quantity=1.0)}

    result = _execute(
        [OrderIntent(action="long", symbol="FUT", quantity=2.9)],
        instruments,
    )

    assert result.events[0].fill_quantity == 2.0


@pytest.mark.parametrize(
    ("constraint", "expected"),
    [("position", 2.0), ("volume", 2.0)],
)
def test_constraint_created_fraction_is_normalized(
    constraint: str,
    expected: float,
) -> None:
    instruments = {"FUT": _instrument("FUT", quantity_step=1.0, min_quantity=1.0)}
    kwargs = (
        {"max_position_notional": 290.0}
        if constraint == "position"
        else {"max_volume_quantity": 2.9}
    )

    result = _execute(
        [OrderIntent(action="long", symbol="FUT", quantity=10.0)],
        instruments,
        **kwargs,
    )

    assert result.events[0].fill_quantity == expected


def test_quantity_below_minimum_is_audited_as_skipped() -> None:
    instruments = {"COIN": _instrument("COIN", quantity_step=0.01, min_quantity=0.05)}

    result = _execute(
        [OrderIntent(action="long", symbol="COIN", quantity=0.049)],
        instruments,
    )

    assert result.events == []
    assert result.runtime_events[0].detail == {
        "reason": "quantity_not_executable",
        "requested_quantity": 0.049,
        "executable_quantity": 0.0,
    }


@pytest.mark.parametrize(("quantity", "fills"), [(0.99, False), (1.0, True)])
def test_minimum_notional_is_enforced_after_quantity_normalization(
    quantity: float,
    fills: bool,
) -> None:
    instruments = {
        "COIN": _instrument(
            "COIN",
            quantity_step=0.01,
            min_notional=100.0,
        )
    }

    result = _execute(
        [OrderIntent(action="long", symbol="COIN", quantity=quantity)],
        instruments,
    )

    assert bool(result.events) is fills
    if not fills:
        assert result.runtime_events[0].detail["reason"] == "notional_below_minimum"


def test_cost_model_slippage_cannot_satisfy_minimum_notional() -> None:
    instrument = _instrument("COIN", quantity_step=0.01, min_notional=100.0)

    result = execute_order_intents(
        [OrderIntent(action="long", symbol="COIN", quantity=1.0)],
        {},
        100_000.0,
        TS,
        get_price=lambda _symbol, _intent: 90.0,
        get_cost_model=lambda _symbol: CostModel(
            multiplier=1.0,
            commission_rate=0.0,
            min_commission=0.0,
            slippage_ticks=2.0,
            tick_size=10.0,
            tax_rate=0.0,
        ),
        is_spot=lambda _symbol: True,
        get_margin=margin_of(),
        primary_symbol="COIN",
        get_min_notional=lambda _symbol: instrument.min_notional,
    )

    assert result.events == []
    assert result.runtime_events[0].detail["reason"] == "notional_below_minimum"


def test_sizing_cap_cannot_leave_an_entry_below_minimum_notional() -> None:
    instruments = {"COIN": _instrument("COIN", quantity_step=0.01, min_notional=100.0)}

    result = _execute(
        [OrderIntent(action="long", symbol="COIN", quantity=2.0)],
        instruments,
        max_position_notional=99.0,
    )

    assert result.events == []
    assert result.runtime_events[0].detail["reason"] == "notional_below_minimum"


def test_portfolio_weight_entry_respects_minimum_notional() -> None:
    instruments = {"COIN": _instrument("COIN", quantity_step=0.01, min_notional=150.0)}

    result = execute_portfolio_weights(
        PortfolioWeights({"COIN": 0.1}),
        {},
        1_000.0,
        TS,
        get_price=lambda _symbol, _intent: 100.0,
        get_cost_model=lambda _symbol: CostModel.zero(),
        is_spot=lambda _symbol: True,
        get_margin=margin_of(),
        primary_symbol="COIN",
        get_executable_quantity=_normalizer(instruments),
        get_min_notional=lambda symbol: instruments[symbol].min_notional,
    )

    assert result.events == []
    assert result.runtime_events[0].detail["reason"] == "notional_below_minimum"


def test_defer_all_preflights_minimum_notional_before_selling() -> None:
    instruments = {
        "A": _instrument("A", quantity_step=1.0),
        "B": _instrument("B", quantity_step=1.0, min_notional=150.0),
    }
    positions = {
        "A": PositionState(
            symbol="A",
            side="long",
            entry_price=100.0,
            quantity=10.0,
            entry_at=TS,
            periods_held=1,
            entry_commission=0.0,
            entry_slippage=0.0,
            entry_tax=0.0,
            total_entry_cost=1_000.0,
        )
    }
    bars = {
        symbol: {
            "open": 100.0,
            "high": 100.0,
            "low": 100.0,
            "close": 100.0,
            "volume": 100.0,
        }
        for symbol in instruments
    }

    updated_cash, result = execute_pending_decision_and_stops(
        TS,
        positions,
        0.0,
        PortfolioWeights({"B": 0.1}),
        bars,
        get_cost_model=lambda _symbol: CostModel.zero(),
        is_spot=lambda _symbol: True,
        get_margin=margin_of(),
        primary_symbol="A",
        rebalance_residual_policy="defer_all",
        get_executable_quantity=_normalizer(instruments),
        get_min_notional=lambda symbol: instruments[symbol].min_notional,
    )

    assert updated_cash == 0.0
    assert positions["A"].quantity == 10.0
    assert "B" not in positions
    assert result.events == []
    assert result.trades == []
    assert result.pending_rebalance is not None
    remaining_orders = {
        (order.phase, order.intent.symbol, order.remaining_quantity)
        for order in result.pending_rebalance.orders
    }
    assert remaining_orders == {
        ("reduction", "A", 10.0),
        ("addition", "B", 1.0),
    }
    residuals = [
        event
        for event in result.runtime_events
        if event.detail.get("reason") == "rebalance_residual"
    ]
    assert [(event.symbol, event.detail["filled_quantity"]) for event in residuals] == [
        ("A", 0.0),
        ("B", 0.0),
    ]
    assert all(event.detail["blocked_symbols"] == ["B"] for event in residuals)
    b_residual = next(event for event in residuals if event.symbol == "B")
    assert any(
        related.get("reason") == "notional_below_minimum"
        for related in b_residual.detail["related_events"]
    )


def test_minimum_notional_never_blocks_an_exposure_reducing_close() -> None:
    positions = {
        "COIN": PositionState(
            symbol="COIN",
            side="long",
            entry_price=100.0,
            quantity=0.5,
            entry_at=TS,
            periods_held=1,
            entry_commission=0.0,
            entry_slippage=0.0,
            entry_tax=0.0,
            total_entry_cost=50.0,
        )
    }

    result = execute_order_intents(
        [OrderIntent(action="close", symbol="COIN")],
        positions,
        1_000.0,
        TS,
        get_price=lambda _symbol, _intent: 90.0,
        get_cost_model=lambda _symbol: CostModel.zero(),
        is_spot=lambda _symbol: True,
        get_margin=margin_of(),
        primary_symbol="COIN",
        get_min_notional=lambda _symbol: 100.0,
    )

    assert positions == {}
    assert result.events[0].event_type == "close"


def test_minimum_notional_rejects_an_entire_atomic_group() -> None:
    instruments = {
        "A": _instrument("A", quantity_step=1.0, min_notional=50.0),
        "B": _instrument("B", quantity_step=1.0, min_notional=150.0),
    }
    positions: dict[str, PositionState] = {}

    result = execute_order_intents(
        [
            OrderIntent(action="long", symbol="A", quantity=1.0, group_id="spread"),
            OrderIntent(action="short", symbol="B", quantity=1.0, group_id="spread"),
        ],
        positions,
        100_000.0,
        TS,
        get_price=lambda _symbol, _intent: 100.0,
        get_cost_model=lambda _symbol: CostModel.zero(),
        is_spot=lambda _symbol: True,
        get_margin=margin_of(),
        primary_symbol="A",
        atomic_groups=True,
        get_executable_quantity=_normalizer(instruments),
        get_min_notional=lambda symbol: instruments[symbol].min_notional,
    )

    assert positions == {}
    assert result.events == []
    assert result.runtime_events[0].detail["reason"] == "group_unfillable"
    assert result.runtime_events[0].detail["failed_reasons"] == ["notional_below_minimum"]


def test_invalid_price_grid_rejects_group_before_any_position_mutation() -> None:
    instruments = {
        "A": _instrument("A", quantity_step=1.0, price_increment=0.25),
        "B": _instrument("B", quantity_step=1.0, price_increment=0.25),
    }
    positions: dict[str, PositionState] = {}

    with pytest.raises(ValueError, match=r"limit_price.*price_increment"):
        execute_order_intents(
            [
                OrderIntent(
                    action="long",
                    symbol="A",
                    quantity=1.0,
                    limit_price=100.25,
                    group_id="spread",
                ),
                OrderIntent(
                    action="short",
                    symbol="B",
                    quantity=1.0,
                    limit_price=100.125,
                    group_id="spread",
                ),
            ],
            positions,
            100_000.0,
            TS,
            get_price=lambda _symbol, intent: intent.limit_price,
            get_cost_model=lambda _symbol: CostModel.zero(),
            is_spot=lambda _symbol: True,
            get_margin=margin_of(),
            primary_symbol="A",
            atomic_groups=True,
            get_executable_quantity=_normalizer(instruments),
            validate_intent_prices=lambda symbol, intent: instruments[symbol].validate_order_prices(
                intent
            ),
        )

    assert positions == {}


def test_group_rejects_quantity_normalization_that_changes_leg_ratios() -> None:
    instruments = {
        "A": _instrument("A", quantity_step=1.0),
        "B": _instrument("B", quantity_step=2.0),
    }
    positions = {}

    with pytest.raises(ValueError, match="changes relative leg ratios"):
        execute_order_intents(
            [
                OrderIntent(action="long", symbol="A", quantity=2.7, group_id="spread"),
                OrderIntent(action="short", symbol="B", quantity=5.0, group_id="spread"),
            ],
            positions,
            100_000.0,
            TS,
            get_price=lambda _symbol, _intent: 100.0,
            get_cost_model=lambda _symbol: CostModel.zero(),
            is_spot=lambda _symbol: True,
            get_margin=margin_of(),
            primary_symbol="A",
            atomic_groups=True,
            get_executable_quantity=_normalizer(instruments),
        )

    assert positions == {}


def test_group_accepts_quantity_normalization_that_preserves_leg_ratios() -> None:
    instruments = {
        "A": _instrument("A", quantity_step=1.0),
        "B": _instrument("B", quantity_step=2.0),
    }

    result = _execute(
        [
            OrderIntent(action="long", symbol="A", quantity=2.7, group_id="spread"),
            OrderIntent(action="short", symbol="B", quantity=5.4, group_id="spread"),
        ],
        instruments,
        atomic_groups=True,
    )

    assert [event.fill_quantity for event in result.events] == [2.0, 4.0]


def test_portfolio_weight_sizing_is_normalized_before_execution() -> None:
    instruments = {"FUT": _instrument("FUT", quantity_step=1.0, min_quantity=1.0)}

    result = execute_portfolio_weights(
        PortfolioWeights({"FUT": 1.0}),
        {},
        1_000.0,
        TS,
        get_price=lambda _symbol, _intent: 300.0,
        get_cost_model=lambda _symbol: CostModel.zero(),
        is_spot=lambda _symbol: True,
        get_margin=margin_of(),
        primary_symbol="FUT",
        get_executable_quantity=_normalizer(instruments),
    )

    assert result.events[0].fill_quantity == 3.0


def _long_future_with_stop() -> PositionState:
    return PositionState(
        symbol="FUT",
        side="long",
        entry_price=100.0,
        quantity=5.0,
        entry_at=TS,
        periods_held=1,
        entry_commission=0.0,
        entry_slippage=0.0,
        entry_tax=0.0,
        total_entry_cost=500.0,
        stop_price=90.0,
    )


def test_volume_limited_protective_exit_keeps_whole_contracts() -> None:
    instrument = _instrument("FUT", quantity_step=1.0, min_quantity=1.0)
    positions = {"FUT": _long_future_with_stop()}

    result = check_stop_targets(
        positions,
        {"FUT": {"open": 85.0, "high": 90.0, "low": 80.0, "volume": 2.9}},
        TS,
        get_cost_model=lambda _symbol: CostModel.zero(),
        is_spot=lambda _symbol: True,
        get_margin=margin_of(),
        max_bar_volume_participation_rate=1.0,
        get_executable_quantity=lambda _symbol, quantity: instrument.normalize_quantity(quantity),
    )

    assert result.events[0].fill_quantity == 2.0
    assert positions["FUT"].quantity == 3.0


def test_volume_limited_forced_close_keeps_whole_contracts() -> None:
    instrument = _instrument("FUT", quantity_step=1.0, min_quantity=1.0)
    positions = {"FUT": _long_future_with_stop()}

    result = liquidate_all(
        positions,
        {"FUT": {"close": 100.0, "volume": 2.9}},
        TS,
        get_cost_model=lambda _symbol: CostModel.zero(),
        is_spot=lambda _symbol: True,
        get_margin=margin_of(),
        reason=REASON_FORCE_CLOSE,
        max_bar_volume_participation_rate=1.0,
        get_executable_quantity=lambda _symbol, quantity: instrument.normalize_quantity(quantity),
    )

    assert result.events[0].fill_quantity == 2.0
    assert positions["FUT"].quantity == 3.0


def test_round_up_lands_on_the_step_grid_above_the_minimum() -> None:
    """A minimum off the step grid rounds up onto it."""
    instrument = _instrument("X", quantity_step=0.003, min_quantity=0.01)

    assert instrument.round_up_quantity(0.001) == pytest.approx(0.012)
    assert instrument.round_up_quantity(0.013) == pytest.approx(0.015)


def test_round_up_keeps_a_quantity_within_float_noise_of_a_step() -> None:
    """0.025 - 0.02 is 0.0050000000000000044: one step, not two."""
    instrument = _instrument("X", quantity_step=0.001)

    assert instrument.round_up_quantity(0.025 - 0.02) == pytest.approx(0.005)
    assert instrument.round_up_quantity(0.0051) == pytest.approx(0.006)


def test_round_up_never_rounds_a_positive_quantity_to_zero() -> None:
    """A quantity far below a coarse step is still one step, not none."""
    from librae.core.utils import ceil_to_step

    assert ceil_to_step(1e-9, 1.0) == 1.0
    assert _instrument("X", quantity_step=10.0).round_up_quantity(1e-8) == 10.0


def test_rounding_down_never_lands_above_the_quantity_asked() -> None:
    """A quantity a hair under a whole step, as notional / price can give, rounds
    down to the step below: an order is never sized above what was asked."""
    from librae.core.utils import floor_to_step

    quantity = 10_000_000.0 - 2e-9
    instrument = _instrument("COIN", quantity_step=1.0)

    assert floor_to_step(quantity, 1.0) == 9_999_999.0
    result = execute_order_intents(
        [OrderIntent(action="long", symbol="COIN", quantity=quantity)],
        {},
        2e10,
        TS,
        get_price=lambda _symbol, _intent: 1.0,
        get_cost_model=lambda _symbol: CostModel.zero(),
        is_spot=lambda _symbol: True,
        get_margin=margin_of(),
        primary_symbol="COIN",
        get_executable_quantity=lambda _symbol, value: instrument.normalize_quantity(value),
    )
    assert [event.fill_quantity for event in result.events] == [9_999_999.0]


def _held(quantity: float, quantity_step: float = 0.001) -> dict[str, PositionState]:
    position = PositionState(
        symbol="COIN",
        side="long",
        entry_price=100.0,
        quantity=quantity,
        entry_at=TS,
        periods_held=1,
        entry_commission=0.0,
        entry_slippage=0.0,
        entry_tax=0.0,
        total_entry_cost=100.0 * quantity,
    )
    # As an engine sets it from the instrument when it creates the position.
    position.quantity_step = quantity_step
    return {"COIN": position}


def _close(
    positions: dict[str, PositionState],
    quantity: float | None,
    instrument: SymbolInfo,
    **kwargs,
):
    return execute_order_intents(
        [OrderIntent(action="close", symbol="COIN", quantity=quantity)],
        positions,
        1_000.0,
        TS,
        get_price=lambda _symbol, _intent: 100.0,
        get_cost_model=lambda _symbol: CostModel.zero(),
        is_spot=lambda _symbol: True,
        get_margin=margin_of(),
        primary_symbol="COIN",
        get_executable_quantity=lambda _symbol, value: instrument.normalize_quantity(value),
        **kwargs,
    )


def test_a_reduction_stops_short_of_a_remainder_below_the_minimum() -> None:
    """Closing 0.095 of 0.1 would leave 0.005, below the 0.01 minimum, which
    no order could ever close: the reduction stops at 0.09 and leaves 0.01."""
    instrument = _instrument("COIN", quantity_step=0.001, min_quantity=0.01)
    positions = _held(0.1)

    result = _close(
        positions,
        0.095,
        instrument,
        round_up_quantity=lambda _symbol, value: instrument.round_up_quantity(value),
    )

    assert [(event.event_type, event.fill_quantity) for event in result.events] == [
        ("reduce", 0.09)
    ]
    assert positions["COIN"].quantity == 0.01
    assert [dict(event.detail) for event in result.runtime_events] == [
        {
            "reason": "quantity_not_executable",
            "requested_quantity": 0.095,
            "executable_quantity": 0.09,
        }
    ]


@pytest.mark.parametrize("policy", ["discard", "defer_symbols", "fail"])
def test_a_target_below_the_minimum_is_reached_as_near_as_an_order_can(policy: str) -> None:
    """A whole-book target of 0.005 of a 0.1 position, below the 0.01 minimum,
    is planned as the 0.09 reduction an order can make: reported, not left as
    a residual no order fills, which the fail policy would abort on."""
    instrument = _instrument("COIN", quantity_step=0.001, min_quantity=0.01)
    positions = _held(0.1)

    _, result = execute_pending_decision_and_stops(
        TS,
        positions,
        0.0,
        PortfolioWeights({"COIN": 0.05}),
        {"COIN": {"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1e6}},
        get_cost_model=lambda _symbol: CostModel.zero(),
        is_spot=lambda _symbol: True,
        get_margin=margin_of(),
        primary_symbol="COIN",
        rebalance_residual_policy=policy,
        get_executable_quantity=lambda _symbol, value: instrument.normalize_quantity(value),
        round_up_quantity=lambda _symbol, value: instrument.round_up_quantity(value),
    )

    assert [(event.event_type, event.fill_quantity) for event in result.events] == [
        ("reduce", 0.09)
    ]
    assert positions["COIN"].quantity == 0.01
    assert result.pending_rebalance is None
    assert [dict(event.detail) for event in result.runtime_events] == [
        {
            "reason": "quantity_not_executable",
            "requested_quantity": 0.095,
            "executable_quantity": 0.09,
        }
    ]


def test_a_position_below_the_minimum_is_reported_not_closed() -> None:
    """A position already below the minimum order cannot be closed on any
    venue; a close of it is skipped and reported, as live refuses it."""
    instrument = _instrument("COIN", quantity_step=0.001, min_quantity=0.01)
    positions = _held(0.005)

    result = _close(positions, None, instrument)

    assert result.events == []
    assert positions["COIN"].quantity == 0.005
    assert [event.detail["reason"] for event in result.runtime_events] == [
        "quantity_not_executable"
    ]


def _on_grid(quantity: float, step: float) -> bool:
    from decimal import Decimal

    return quantity == float(Decimal(round(quantity / step)) * Decimal(str(step)))


@pytest.mark.parametrize("step", [1.0, 0.25, 0.001, 0.003, 100.0])
def test_random_trading_keeps_positions_on_the_grid_and_full_closes_reach_zero(
    step: float,
) -> None:
    """Adds, partial closes and queued partial exits, their quantities worked
    out in binary floats as a strategy would, never leave a position or a
    queued exit off the step grid or below the minimum, and a close of the
    whole position, asked for in full or as the quantity held, ends at zero."""
    import random

    instrument = _instrument("COIN", quantity_step=step, min_quantity=step)
    kwargs = {
        "get_price": lambda _symbol, _intent: 7.3,
        "get_cost_model": lambda _symbol: CostModel.zero(),
        "is_spot": lambda _symbol: True,
        "get_margin": margin_of(),
        "primary_symbol": "COIN",
        "get_executable_quantity": lambda _symbol, value: instrument.normalize_quantity(value),
        "round_up_quantity": lambda _symbol, value: instrument.round_up_quantity(value),
        "quantity_step_of": lambda _symbol: instrument.quantity_step,
    }
    bar = {"COIN": {"open": 7.3, "high": 7.3, "low": 7.3, "close": 7.3, "volume": 1e12}}
    for seed in range(40):
        rng = random.Random(seed)
        positions: dict[str, PositionState] = {}
        for _ in range(40):
            held = positions["COIN"].quantity if "COIN" in positions else 0.0
            roll = rng.random()
            if held == 0.0 or roll < 0.35:
                intent = OrderIntent(
                    action="long", symbol="COIN", quantity=rng.randint(1, 60) * step * 1.0
                )
            elif roll < 0.6:
                part = held * rng.uniform(0.05, 0.99)
                intent = OrderIntent(action="close", symbol="COIN", quantity=max(part, step))
            elif roll < 0.75:
                position = positions["COIN"]
                position.pending_market_exit_reason = "liquidation"
                # Sized as a margin call sizes it: rounded up to an executable quantity.
                position.pending_market_exit_quantity = min(
                    instrument.round_up_quantity(held * rng.uniform(0.05, 0.99)), held
                )
                check_stop_targets(
                    positions,
                    bar,
                    TS,
                    get_cost_model=kwargs["get_cost_model"],
                    is_spot=kwargs["is_spot"],
                    get_margin=kwargs["get_margin"],
                    get_executable_quantity=kwargs["get_executable_quantity"],
                    round_up_quantity=kwargs["round_up_quantity"],
                    queued_exits=True,
                )
                intent = None
            else:
                whole = rng.random() < 0.5
                intent = OrderIntent(
                    action="close", symbol="COIN", quantity=None if whole else held
                )
            if intent is not None:
                execute_order_intents([intent], positions, 1e15, TS, **kwargs)
            if intent is not None and intent.action == "close" and intent.quantity in (None, held):
                assert "COIN" not in positions, (seed, held)
            if "COIN" in positions:
                position = positions["COIN"]
                assert _on_grid(position.quantity, step), (seed, position.quantity)
                assert position.quantity >= step, (seed, position.quantity)
                queued = position.pending_market_exit_quantity
                assert queued is None or _on_grid(queued, step), (seed, queued)
                position.pending_market_exit_reason = None
                position.pending_market_exit_quantity = None


def test_a_deferred_reduction_keeps_a_closable_remainder_when_the_position_shrank() -> None:
    """A residual planned to sell 0.08 of 0.1 meets a position a margin call has
    since cut to 0.085: selling 0.08 would leave 0.005, below the minimum, so
    it sells 0.075, leaves 0.01 and reports the rest instead of a residual."""
    from librae.core.executor import PortfolioRebalanceState, RebalanceOrderState

    instrument = _instrument("COIN", quantity_step=0.001, min_quantity=0.01)
    positions = _held(0.085)
    state = PortfolioRebalanceState(
        target=PortfolioWeights({"COIN": 0.2}),
        orders=(
            RebalanceOrderState(
                intent=OrderIntent(action="close", symbol="COIN", quantity=0.08),
                phase="reduction",
                requested_quantity=0.08,
                remaining_quantity=0.08,
            ),
        ),
    )

    _, result = execute_pending_decision_and_stops(
        TS,
        positions,
        0.0,
        [],
        {"COIN": {"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1e6}},
        get_cost_model=lambda _symbol: CostModel.zero(),
        is_spot=lambda _symbol: True,
        get_margin=margin_of(),
        primary_symbol="COIN",
        rebalance_state=state,
        rebalance_residual_policy="defer_symbols",
        get_executable_quantity=lambda _symbol, value: instrument.normalize_quantity(value),
        round_up_quantity=lambda _symbol, value: instrument.round_up_quantity(value),
        quantity_step_of=lambda _symbol: instrument.quantity_step,
    )

    assert [(event.event_type, event.fill_quantity) for event in result.events] == [
        ("reduce", 0.075)
    ]
    assert positions["COIN"].quantity == 0.01
    assert result.pending_rebalance is None
    assert [
        event.detail["reason"]
        for event in result.runtime_events
        if event.detail["reason"] == "quantity_not_executable"
    ] == ["quantity_not_executable"]


def _sell_coin(positions: dict[str, PositionState], quantity: float):
    from librae.core.executor import apply_execution_fill
    from librae.core.strategy import Fill

    return apply_execution_fill(
        positions,
        0.0,
        Fill(
            symbol="COIN",
            side="long",
            price=100.0,
            quantity=quantity,
            commission=0.0,
            slippage=0.0,
            tax=0.0,
        ),
        TS,
        order_side="sell",
        cost_model=CostModel.zero(),
        spot=True,
        margin=None,
    )


def test_a_venue_fill_within_float_noise_of_the_grid_closes_the_position() -> None:
    """A venue reports 9.9999995 of 10 sold on a 1.0 step. A venue fills on
    its grid, so what the report misses 10 by is float noise: the sale closes
    the position rather than leaving 0.0000005 no order could close."""
    positions = _held(10.0, quantity_step=1.0)

    cash, result = _sell_coin(positions, 9.9999995)

    assert "COIN" not in positions
    assert [event.event_type for event in result.events] == ["close"]
    assert cash == pytest.approx(999.99995)


def test_a_venue_fill_off_the_grid_is_refused_as_a_data_error() -> None:
    """A venue reports 9.5 of 10 sold on a 1.0 step. No venue fills off its
    grid, so the report is a data error: it raises and books nothing."""
    positions = _held(10.0, quantity_step=1.0)

    with pytest.raises(ValueError, match="off its step grid"):
        _sell_coin(positions, 9.5)

    assert positions["COIN"].quantity == 10.0


@pytest.mark.parametrize(
    ("quantity", "step", "snapped"),
    [
        (0.013999999999999999, 0.001, 0.014),
        (9.9999995, 1.0, 10.0),
        (5e-7, 1.0, 0.0),
        (1.0 - 0.99999, 1e-5, 1e-5),
        (5000.0 - 4999.97, 0.001, 0.03),
        (2.5, None, 2.5),
        (1e-10, None, 0.0),
    ],
)
def test_a_quantity_within_a_millionth_of_a_step_is_snapped_onto_it(
    quantity: float, step: float | None, snapped: float
) -> None:
    from librae.core.utils import near_quantity_grid, on_quantity_grid

    assert on_quantity_grid(quantity, step) == snapped
    assert near_quantity_grid(quantity, step) == snapped


def test_a_quantity_off_the_grid_raises_where_it_must_be_on_it() -> None:
    """A held, queued or filled quantity farther than a millionth of a step
    from the grid is a data error. A target or a budget, which need not be
    on the grid, is kept as it is and rounded down where it is used."""
    from librae.core.utils import near_quantity_grid, on_quantity_grid

    with pytest.raises(ValueError, match="off its step grid"):
        on_quantity_grid(9.99999, 1.0)
    assert near_quantity_grid(9.99999, 1.0) == 9.99999
    with pytest.raises(ValueError, match="off its step grid"):
        _held(10.5, quantity_step=1.0)
