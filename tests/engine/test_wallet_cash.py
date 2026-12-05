"""Cash is the wallet balance: margin is a requirement on equity, not cash moved.

A contract moves only its costs, realized PnL and financing through cash;
spot exchanges its notional, a short sale crediting its proceeds and covering
paying the buyback. Equity is what it was under the per-position cash lock.
See docs/decisions/2026-12-05-account-level-margin.md.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from librae.backtest.engine import Backtest
from librae.core.cost_model import CostModel
from librae.core.executor import apply_execution_fill, calc_equity
from librae.core.strategy import Fill, OrderIntent, PositionState

from tests.conftest import declare_instruments
from tests.engine.live_factories import TEST_CLOCK_NOW, _HoldStrategy, make_live_trader
from tests.engine.test_account_margin import BALANCE, _backtest, _frame, _long, _Script, _tx_costs
from tests.engine.test_live_runner import _broker_report, _mock_order_adapter, _perpetual_cfg

_CLOSE = OrderIntent(action="close", symbol="TXF")
_PERPETUAL = replace(
    CostModel.zero(),
    long_margin_rate=0.2,
    short_margin_rate=0.2,
    long_margin_mode="dynamic",
    short_margin_mode="dynamic",
)
_SHORTABLE_SPOT = replace(CostModel.zero(), short_margin_rate=0.5, short_margin_mode="fixed")


def _cash_flows(result) -> list[tuple[str, float]]:
    return [(event.event_type, event.cash_flow) for event in result.position_events]


def test_a_contract_moves_only_its_costs_and_realized_pnl_through_cash() -> None:
    strategy = _Script({0: [_long(3)], 3: [_CLOSE]})
    data = _frame([20_000.0, 20_000.0, 19_500.0, 19_500.0, 19_800.0, 19_800.0])
    result = _backtest(
        data, strategy, _tx_costs(commission_per_contract=50.0, tax_rate=0.00002)
    ).run()

    # Entry: 3 x 50 commission + 12,000,000 x 0.00002 tax. Exit at 19,800:
    # -120,000 gross, less 150 commission and 237.6 tax.
    assert _cash_flows(result) == [
        ("open", pytest.approx(-390.0)),
        ("close", pytest.approx(-120_387.6)),
    ]
    opened, closed = BALANCE - 390.0, BALANCE - 390.0 - 120_387.6
    assert [context.cash for context in strategy.contexts] == pytest.approx(
        [BALANCE, opened, opened, opened, closed, closed]
    )
    assert [point.equity for point in result.equity_curve] == pytest.approx(
        [BALANCE, opened, 1_199_610.0, 1_199_610.0, closed, closed]
    )


def test_a_spot_short_sale_credits_its_proceeds_and_covering_pays_the_buyback() -> None:
    data = _frame([100.0, 100.0, 90.0, 90.0, 90.0], symbol="XYZ")
    strategy = _Script(
        {
            0: [OrderIntent(action="short", symbol="XYZ", quantity=10.0)],
            2: [OrderIntent(action="close", symbol="XYZ")],
        }
    )
    costs = replace(
        CostModel.zero(), commission_rate=0.001, short_margin_rate=0.5, short_margin_mode="fixed"
    )
    result = Backtest(
        data,
        strategy,
        cost_model=costs,
        initial_balance=10_000.0,
        instrument_overrides=declare_instruments(data),
    ).run()

    # Sold 1,000 less 1 of commission; bought back 900 plus 0.9.
    assert _cash_flows(result) == [("open", pytest.approx(999.0)), ("close", pytest.approx(-900.9))]
    assert [context.cash for context in strategy.contexts] == pytest.approx(
        [10_000.0, 10_999.0, 10_999.0, 10_098.1, 10_098.1]
    )
    assert [point.equity for point in result.equity_curve] == pytest.approx(
        [10_000.0, 9_999.0, 10_099.0, 10_098.1, 10_098.1]
    )


def _confirmed(symbol: str, order_side: str, price: float, quantity: float, fee: float) -> Fill:
    return Fill(
        symbol=symbol,
        side="long" if order_side == "buy" else "short",
        price=price,
        quantity=quantity,
        commission=fee,
        slippage=0.0,
        tax=0.0,
    )


def test_confirmed_fills_book_a_perpetual_s_costs_and_a_short_sale_s_proceeds() -> None:
    """Broker fills, as live books them: the perpetual long moves only its
    costs and realized PnL through cash, the spot short sale credits its
    proceeds and covering pays the buyback."""
    models = {"PERP": _PERPETUAL, "XYZ": _SHORTABLE_SPOT}
    positions: dict[str, PositionState] = {}
    cash = 100_000.0

    def book(order_side: str, symbol: str, price: float, quantity: float, fee: float) -> None:
        nonlocal cash
        cash, _ = apply_execution_fill(
            positions,
            cash,
            _confirmed(symbol, order_side, price, quantity, fee),
            datetime(2026, 1, 1, tzinfo=UTC),
            order_side=order_side,
            cost_model=models[symbol],
            spot=symbol == "XYZ",
        )

    def equity(perp: float, xyz: float) -> float:
        marks = {"PERP": perp, "XYZ": xyz}
        value, _ = calc_equity(
            cash,
            positions,
            get_price=lambda symbol, _position: marks[symbol],
            get_cost_model=models.__getitem__,
            is_spot=lambda symbol: symbol == "XYZ",
        )
        return value

    book("buy", "PERP", 100.0, 100.0, 5.0)
    book("sell", "XYZ", 100.0, 10.0, 1.0)

    assert cash == pytest.approx(100_000.0 - 5.0 + 1_000.0 - 1.0)
    assert equity(100.0, 100.0) == pytest.approx(99_994.0)
    assert equity(110.0, 90.0) == pytest.approx(99_994.0 + 1_000.0 + 100.0)

    book("sell", "PERP", 110.0, 100.0, 5.5)
    book("buy", "XYZ", 90.0, 10.0, 0.9)

    assert positions == {}
    assert cash == pytest.approx(99_994.0 + 1_000.0 + 100.0 - 5.5 - 0.9)


def test_a_live_perpetual_moves_only_its_costs_and_realized_pnl_through_cash() -> None:
    adapter = _mock_order_adapter()
    reports = iter([(100.0, 5.0), (110.0, 5.5)])

    def filled(signal: dict) -> dict:
        average, fee = next(reports)
        return _broker_report(
            order_id=signal["client_order_id"],
            quantity=signal["quantity"],
            average=average,
            fee=fee,
        )

    adapter.place_order.side_effect = filled
    runner = make_live_trader(
        _HoldStrategy(), adapter, config=_perpetual_cfg(), cost_model=_PERPETUAL
    )
    runner._last_prices = {"PERP": 100.0}

    runner._execute_live_decision(
        [OrderIntent(action="long", symbol="PERP", quantity=100.0)],
        {"PERP": {"close": 100.0, "volume": 10_000.0}},
        TEST_CLOCK_NOW,
    )
    assert runner._cash == pytest.approx(100_000.0 - 5.0)
    runner._last_prices = {"PERP": 110.0}
    assert runner._calc_account_snapshot()[0] == pytest.approx(100_000.0 - 5.0 + 1_000.0)

    runner._execute_live_decision(
        [OrderIntent(action="close", symbol="PERP")],
        {"PERP": {"close": 110.0, "volume": 10_000.0}},
        TEST_CLOCK_NOW + timedelta(hours=1),
    )
    assert runner._positions == {}
    assert runner._cash == pytest.approx(100_000.0 - 5.0 + 1_000.0 - 5.5)
