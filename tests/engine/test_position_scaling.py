"""Tests for position scaling, partial close, and short positions.

Covers executor unit tests, short integration, scaling integration, and
edge cases.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from librae.config.market_config import get_market
from librae.core.cost_model import CostModel
from librae.core.executor import (
    ExecutionResult,
    close_position,
    execute_order_intents,
    reduce_position,
    scale_into_position,
)
from librae.core.margin import MarginSpec, entry_requirement
from librae.core.strategy import Fill, OrderIntent, PositionState

from tests.margin_terms import FULL_MARGIN, margin_of, rate_margin

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _zero_cost() -> CostModel:
    return CostModel.zero()


def _crypto_cost() -> CostModel:
    return CostModel(
        multiplier=1.0,
        commission_rate=0.001,
        min_commission=0.0,
        slippage_ticks=0.0,
        tick_size=0.01,
        tax_rate=0.0,
    )


def _tw_futures_cost() -> CostModel:
    """Taiwan futures: tax on sell side only."""
    return CostModel(
        multiplier=1.0,
        commission_rate=0.0,
        min_commission=0.0,
        slippage_ticks=0.0,
        tick_size=1.0,
        tax_rate=0.00002,
    )


def _make_pos(
    symbol: str = "TEST",
    side: str = "long",
    entry_price: float = 100.0,
    quantity: float = 10.0,
    periods_held: int = 5,
    cm: CostModel | None = None,
) -> PositionState:
    cm = cm or _zero_cost()
    return PositionState(
        symbol=symbol,
        side=side,
        entry_price=entry_price,
        quantity=quantity,
        entry_at=datetime(2026, 1, 1, tzinfo=UTC),
        periods_held=periods_held,
        entry_commission=cm.calc_commission(entry_price, quantity),
        entry_slippage=cm.calc_slippage(entry_price, quantity),
        entry_tax=cm.calc_tax(entry_price, quantity),
        total_entry_cost=entry_price * quantity * cm.multiplier,
    )


def _make_fill(
    symbol: str = "TEST",
    side: str = "long",
    price: float = 120.0,
    quantity: float = 5.0,
    cm: CostModel | None = None,
) -> Fill:
    cm = cm or _zero_cost()
    return Fill(
        symbol=symbol,
        side=side,
        price=price,
        quantity=quantity,
        commission=cm.calc_commission(price, quantity),
        slippage=cm.calc_slippage(price, quantity),
        tax=cm.calc_tax(price, quantity),
    )


TS = datetime(2026, 1, 10, tzinfo=UTC)


def _run_actions(
    actions: list[OrderIntent],
    positions: dict[str, PositionState] | None = None,
    cash: float = 100_000.0,
    prices: dict[str, float] | None = None,
    cm: CostModel | None = None,
    spot: bool = True,
    margin: MarginSpec = FULL_MARGIN,
) -> ExecutionResult:
    if positions is None:
        positions = {}
    if prices is None:
        prices = {"TEST": 100.0}
    cm = cm or _zero_cost()
    return execute_order_intents(
        actions,
        positions,
        cash,
        TS,
        get_price=lambda s, action: prices.get(s),
        get_cost_model=lambda s: cm,
        is_spot=lambda _symbol: spot,
        get_margin=margin_of(margin),
        primary_symbol="TEST",
    )


def _outlay(
    cm: CostModel,
    price: float,
    quantity: float,
    side: str,
    *,
    margin: MarginSpec = FULL_MARGIN,
    spot: bool = True,
) -> float:
    """What an entry takes from available margin: initial margin plus costs."""
    return entry_requirement(side, quantity, price, cm, margin, spot=spot, at=TS)


# ===========================================================================
# Executor unit tests
# ===========================================================================


class TestScaleIntoPosition:
    """scale_into_position updates avg price and accumulates costs."""

    def test_weighted_avg_price(self):
        cm = _zero_cost()
        pos = _make_pos(entry_price=100.0, quantity=10.0, cm=cm)
        fill = _make_fill(price=120.0, quantity=10.0, cm=cm)

        scale_into_position(pos, fill, cm)

        assert pos.quantity == 20.0
        assert pos.entry_price == pytest.approx(110.0)  # (100*10 + 120*10) / 20

    def test_accumulates_costs(self):
        cm = _crypto_cost()
        pos = _make_pos(entry_price=100.0, quantity=10.0, cm=cm)
        initial_comm = pos.entry_commission
        fill = _make_fill(price=120.0, quantity=5.0, cm=cm)

        scale_into_position(pos, fill, cm)

        assert pos.entry_commission == pytest.approx(initial_comm + fill.commission)

    def test_three_adds_weighted_mean(self):
        """Buy 5@100, buy 3@120, buy 2@150 → avg = (500+360+300)/10 = 116."""
        cm = _zero_cost()
        pos = _make_pos(entry_price=100.0, quantity=5.0, cm=cm)

        scale_into_position(pos, _make_fill(price=120.0, quantity=3.0, cm=cm), cm)
        scale_into_position(pos, _make_fill(price=150.0, quantity=2.0, cm=cm), cm)

        assert pos.quantity == 10.0
        assert pos.entry_price == pytest.approx(116.0)


class TestReducePosition:
    """reduce_position pro-rates costs."""

    def test_pro_rates_costs(self):
        cm = _crypto_cost()
        pos = _make_pos(entry_price=100.0, quantity=10.0, cm=cm)
        original_comm = pos.entry_commission

        reduce_position(pos, 5.0)

        assert pos.quantity == 5.0
        assert pos.entry_commission == pytest.approx(original_comm * 0.5)

    def test_entry_price_unchanged(self):
        pos = _make_pos(entry_price=100.0, quantity=10.0)
        reduce_position(pos, 3.0)
        assert pos.entry_price == pytest.approx(100.0)


class TestClosePosition:
    """Partial and full close."""

    def test_partial_close_pnl(self):
        cm = _zero_cost()
        pos = _make_pos(entry_price=100.0, quantity=10.0, cm=cm)
        pnl, _proceeds, fully_closed = close_position(pos, 110.0, cm, spot=True, quantity=5.0)

        assert not fully_closed
        assert pnl.gross_pnl == pytest.approx(50.0)  # (110-100)*5

    def test_full_close_equals_quantity_none(self):
        cm = _zero_cost()
        pos1 = _make_pos(entry_price=100.0, quantity=10.0, cm=cm)
        pos2 = _make_pos(entry_price=100.0, quantity=10.0, cm=cm)

        pnl_full, _, closed_full = close_position(pos1, 110.0, cm, spot=True)
        pnl_qty, _, closed_qty = close_position(pos2, 110.0, cm, spot=True, quantity=10.0)

        assert closed_full and closed_qty
        assert pnl_full.net_pnl == pytest.approx(pnl_qty.net_pnl)


# ===========================================================================
# Short tests
# ===========================================================================


class TestShortPositions:
    def test_short_profitable(self):
        """Sell@100, close@90 → profit."""
        cm = _zero_cost()
        pos = _make_pos(side="short", entry_price=100.0, quantity=1.0, cm=cm)
        pnl, proceeds, _ = close_position(pos, 90.0, cm, spot=True)

        assert pnl.gross_pnl == pytest.approx(10.0)
        assert proceeds == pytest.approx(-90.0)  # covering buys back at 90; the sale credited 100

    def test_short_losing(self):
        """Sell@100, close@110 → loss."""
        cm = _zero_cost()
        pos = _make_pos(side="short", entry_price=100.0, quantity=1.0, cm=cm)
        pnl, proceeds, _ = close_position(pos, 110.0, cm, spot=True)

        assert pnl.gross_pnl == pytest.approx(-10.0)
        assert proceeds == pytest.approx(-110.0)  # covering buys back at 110

    def test_short_round_trip_zero_cost(self):
        """Short round-trip at same price → cash unchanged."""
        positions: dict[str, PositionState] = {}
        opened = _run_actions([OrderIntent(action="short", symbol="TEST", quantity=1.0)], positions)
        _, proceeds, _ = close_position(positions["TEST"], 100.0, _zero_cost(), spot=True)

        assert opened.cash_delta == pytest.approx(100.0)  # the short sale is credited
        assert opened.cash_delta + proceeds == pytest.approx(0.0)

    def test_short_close_tax_symmetric(self):
        """Tax is symmetric — buy-to-cover also incurs tax."""
        cm = _tw_futures_cost()
        pos = _make_pos(side="short", entry_price=20000.0, quantity=1.0, cm=cm)
        pnl, _, _ = close_position(pos, 19900.0, cm, spot=False)

        # 19900 * 1 * 1.0 * 0.00002 = 0.398
        assert pnl.exit_tax == pytest.approx(19900.0 * 0.00002)


# ===========================================================================
# Scaling integration tests
# ===========================================================================


class TestScalingIntegration:
    def test_long_scale_and_close(self):
        """Buy@100, add@120, close@130 → correct PnL."""
        positions: dict[str, PositionState] = {}
        actions = [OrderIntent(action="long", symbol="TEST", quantity=10.0)]
        result = _run_actions(actions, positions, prices={"TEST": 100.0})
        assert "TEST" in positions
        assert result.cash_delta == pytest.approx(-100.0 * 10.0)

        # Scale in
        actions2 = [OrderIntent(action="long", symbol="TEST", quantity=5.0)]
        result2 = _run_actions(
            actions2, positions, cash=100_000 + result.cash_delta, prices={"TEST": 120.0}
        )
        assert positions["TEST"].quantity == 15.0
        expected_avg = (100.0 * 10.0 + 120.0 * 5.0) / 15.0
        assert positions["TEST"].entry_price == pytest.approx(expected_avg)

        # Close all
        actions3 = [OrderIntent(action="close", symbol="TEST")]
        result3 = _run_actions(
            actions3,
            positions,
            cash=100_000 + result.cash_delta + result2.cash_delta,
            prices={"TEST": 130.0},
        )
        assert "TEST" not in positions
        assert len(result3.trades) == 1
        assert result3.trades[0].gross_pnl == pytest.approx((130.0 - expected_avg) * 15.0)

    def test_scale_partial_close_then_full(self):
        """Add, partial close, then close rest."""
        cm = _zero_cost()
        positions: dict[str, PositionState] = {}
        _run_actions(
            [OrderIntent(action="long", symbol="TEST", quantity=10.0)],
            positions,
            prices={"TEST": 100.0},
            cm=cm,
        )

        # Partial close 4
        result = _run_actions(
            [OrderIntent(action="close", symbol="TEST", quantity=4.0)],
            positions,
            prices={"TEST": 120.0},
            cm=cm,
        )
        assert len(result.trades) == 1
        assert result.trades[0].quantity == 4.0
        assert result.trades[0].gross_pnl == pytest.approx(80.0)  # (120-100)*4
        assert positions["TEST"].quantity == pytest.approx(6.0)

        # Close rest
        result2 = _run_actions(
            [OrderIntent(action="close", symbol="TEST")],
            positions,
            prices={"TEST": 130.0},
            cm=cm,
        )
        assert "TEST" not in positions
        assert result2.trades[0].gross_pnl == pytest.approx(180.0)  # (130-100)*6

    def test_two_partial_then_full_no_penny_leak(self):
        """Cumulative PnL from partials matches single full close."""
        cm = _zero_cost()

        # Single full close
        pos_full = _make_pos(entry_price=100.0, quantity=10.0, cm=cm)
        pnl_full, _, _ = close_position(pos_full, 150.0, cm, spot=True)

        # Two partials + rest
        pos_parts = _make_pos(entry_price=100.0, quantity=10.0, cm=cm)
        pnl1, _, _ = close_position(pos_parts, 150.0, cm, spot=True, quantity=3.0)
        reduce_position(pos_parts, 3.0)
        pnl2, _, _ = close_position(pos_parts, 150.0, cm, spot=True, quantity=4.0)
        reduce_position(pos_parts, 4.0)
        pnl3, _, _ = close_position(pos_parts, 150.0, cm, spot=True)

        total_pnl = pnl1.net_pnl + pnl2.net_pnl + pnl3.net_pnl
        assert total_pnl == pytest.approx(pnl_full.net_pnl)

    def test_short_scale_partial_close(self):
        """Short scaling + partial close."""
        cm = _zero_cost()
        positions: dict[str, PositionState] = {}

        # Open short
        _run_actions(
            [OrderIntent(action="short", symbol="TEST", quantity=5.0)],
            positions,
            prices={"TEST": 100.0},
            cm=cm,
        )
        assert positions["TEST"].side == "short"

        # Scale short
        _run_actions(
            [OrderIntent(action="short", symbol="TEST", quantity=3.0)],
            positions,
            prices={"TEST": 110.0},
            cm=cm,
        )
        assert positions["TEST"].quantity == 8.0

        # Partial close (buy-to-cover 4)
        result = _run_actions(
            [OrderIntent(action="close", symbol="TEST", quantity=4.0)],
            positions,
            prices={"TEST": 90.0},
            cm=cm,
        )
        assert positions["TEST"].quantity == pytest.approx(4.0)
        assert result.trades[0].gross_pnl > 0  # price dropped, short profits


# ===========================================================================
# Edge cases
# ===========================================================================


class TestEdgeCases:
    def test_scale_without_quantity_rejected(self, caplog):
        """Scaling requires explicit quantity — must warn, not just
        silently no-op, since this is a strategy action being dropped."""
        positions: dict[str, PositionState] = {}
        _run_actions(
            [OrderIntent(action="long", symbol="TEST", quantity=10.0)],
            positions,
            prices={"TEST": 100.0},
        )

        # Try to scale without quantity
        with caplog.at_level("WARNING"):
            result = _run_actions(
                [OrderIntent(action="long", symbol="TEST")], positions, prices={"TEST": 120.0}
            )
        assert positions["TEST"].quantity == 10.0  # unchanged
        assert result.cash_delta == 0.0
        assert any("requires explicit quantity" in r.message for r in caplog.records)

    def test_buy_while_short_rejected(self):
        """Opposite-side action rejected."""
        positions: dict[str, PositionState] = {}
        _run_actions(
            [OrderIntent(action="short", symbol="TEST", quantity=5.0)],
            positions,
            prices={"TEST": 100.0},
        )

        result = _run_actions(
            [OrderIntent(action="long", symbol="TEST", quantity=5.0)],
            positions,
            prices={"TEST": 90.0},
        )
        assert positions["TEST"].side == "short"  # unchanged
        assert result.cash_delta == 0.0

    def test_partial_close_clamps_to_position(self):
        """Close more than held → clamp to full close."""
        cm = _zero_cost()
        pos = _make_pos(quantity=10.0, cm=cm)
        pnl, _, fully_closed = close_position(pos, 110.0, cm, spot=True, quantity=999.0)

        assert fully_closed
        assert pnl.gross_pnl == pytest.approx(100.0)  # (110-100)*10, not *999

    def test_zero_quantity_close_rejected(self):
        """Close with quantity=0 does nothing."""
        cm = _zero_cost()
        pos = _make_pos(cm=cm)
        _pnl, proceeds, fully_closed = close_position(pos, 110.0, cm, spot=True, quantity=0.0)

        assert not fully_closed
        assert proceeds == 0.0

    def test_tiny_quantity_pnl_non_negative_costs(self):
        """Very small fractional quantity → costs are non-negative."""
        cm = _crypto_cost()
        pos = _make_pos(entry_price=100.0, quantity=1e-8, cm=cm)
        pnl, _proceeds, _ = close_position(pos, 110.0, cm, spot=True)

        assert pnl.commission >= 0
        assert pnl.slippage >= 0

    def test_scale_insufficient_margin_rejected(self):
        """Scaling rejected when available margin is insufficient."""
        positions: dict[str, PositionState] = {}
        _run_actions(
            [OrderIntent(action="long", symbol="TEST", quantity=10.0)],
            positions,
            cash=1100.0,
            prices={"TEST": 100.0},
        )

        # Cash 100 is all the available margin left; adding 10 @ 100 needs 1,000
        result = _run_actions(
            [OrderIntent(action="long", symbol="TEST", quantity=10.0)],
            positions,
            cash=100.0,
            prices={"TEST": 100.0},
        )
        assert positions["TEST"].quantity == 10.0  # unchanged
        assert result.cash_delta == 0.0

    def test_multi_symbol_independence(self):
        """Scaling A doesn't affect B."""
        positions: dict[str, PositionState] = {}
        prices = {"A": 100.0, "B": 200.0}
        cm = _zero_cost()

        _run_actions(
            [
                OrderIntent(action="long", symbol="A", quantity=5.0),
                OrderIntent(action="long", symbol="B", quantity=3.0),
            ],
            positions,
            prices=prices,
            cm=cm,
        )

        assert positions["A"].quantity == 5.0
        assert positions["B"].quantity == 3.0

        # Scale A
        _run_actions(
            [OrderIntent(action="long", symbol="A", quantity=2.0)], positions, prices=prices, cm=cm
        )
        assert positions["A"].quantity == 7.0
        assert positions["B"].quantity == 3.0  # unchanged

    def test_equity_with_scaled_position(self):
        """MTM correct after scaling."""
        from librae.core.executor import side_multiplier

        cm = _zero_cost()
        pos = _make_pos(entry_price=100.0, quantity=10.0, cm=cm)
        scale_into_position(pos, _make_fill(price=120.0, quantity=5.0, cm=cm), cm)

        # MTM at price=130
        current_price = 130.0
        unrealized = cm.calc_pnl(pos.entry_price, current_price, pos.quantity) * side_multiplier(
            pos.side
        )
        notional = pos.entry_price * pos.quantity * cm.multiplier
        equity_contribution = unrealized + notional

        # Should equal current_price * total_qty (for zero-cost long)
        assert equity_contribution == pytest.approx(current_price * 15.0)

    def test_force_close_scaled_position(self):
        """Force-close uses avg entry price."""
        cm = _zero_cost()
        pos = _make_pos(entry_price=100.0, quantity=10.0, cm=cm)
        scale_into_position(pos, _make_fill(price=120.0, quantity=10.0, cm=cm), cm)

        pnl, _, fully_closed = close_position(pos, 130.0, cm, spot=True)

        assert fully_closed
        expected_avg = (100.0 * 10.0 + 120.0 * 10.0) / 20.0  # 110
        assert pnl.gross_pnl == pytest.approx((130.0 - expected_avg) * 20.0)  # 400

    def test_long_only_regression(self):
        """Existing long-only pattern works identically."""
        positions: dict[str, PositionState] = {}
        cm = _zero_cost()

        # Open
        _run_actions(
            [OrderIntent(action="long", symbol="TEST")],  # auto-size
            positions,
            cash=10_000.0,
            prices={"TEST": 100.0},
            cm=cm,
        )
        assert "TEST" in positions
        assert positions["TEST"].quantity == pytest.approx(100.0)  # 10000/100

        # Hold (no action)
        result2 = _run_actions([], positions, cm=cm)
        assert result2.cash_delta == 0.0

        # Close
        result3 = _run_actions(
            [OrderIntent(action="close", symbol="TEST")],
            positions,
            prices={"TEST": 110.0},
            cm=cm,
        )
        assert "TEST" not in positions
        assert result3.trades[0].gross_pnl == pytest.approx(1000.0)  # (110-100)*100


# ===========================================================================
# Margin terms
# ===========================================================================


# US equity spot shorts on Reg T initial and FINRA maintenance terms.
_REG_T = get_market("us_equity").short_sale_margin
# A futures contract at a 10% initial rate.
_FUTURES_MARGIN = rate_margin(0.1, 0.05)


def _us_equity_cost() -> CostModel:
    """US equity spot, no costs."""
    return CostModel.zero()


def _futures_cost() -> CostModel:
    """Futures: multiplier=50, no costs."""
    return replace(CostModel.zero(), multiplier=50.0, tick_size=1.0)


class TestMarginRate:
    """Margin terms set what an entry takes from available margin, not cash.

    Cash is the wallet balance: spot exchanges its notional (a short sale
    credits it, covering pays the buyback), a contract moves only costs and
    realized PnL, and equity is the same either way.
    """

    def test_us_short_outlay_is_half_notional(self):
        """Reg T: a short takes 50% of notional from available margin."""
        cm = _us_equity_cost()
        outlay = _outlay(cm, 200.0, 100.0, "short", margin=_REG_T)
        # notional=20000, margin=20000*0.5=10000, costs=0
        assert outlay == pytest.approx(10_000.0)

    def test_us_long_outlay_is_full_notional(self):
        cm = _us_equity_cost()
        outlay = _outlay(cm, 200.0, 100.0, "long", margin=_REG_T)
        assert outlay == pytest.approx(20_000.0)

    def test_futures_outlay_is_margin_only(self):
        cm = _futures_cost()
        # price=20000, qty=1, multiplier=50 → notional=1,000,000
        outlay = _outlay(cm, 20_000.0, 1.0, "long", margin=_FUTURES_MARGIN, spot=False)
        assert outlay == pytest.approx(100_000.0)  # 10% of 1M

    def test_us_short_sale_credits_its_proceeds(self):
        result = _run_actions(
            [OrderIntent(action="short", symbol="TEST", quantity=100.0)],
            prices={"TEST": 200.0},
            cm=_us_equity_cost(),
            margin=_REG_T,
        )

        assert result.cash_delta == pytest.approx(20_000.0)
        assert result.events[0].cash_flow == pytest.approx(20_000.0)

    def test_us_short_cover_pays_the_buyback(self):
        """Short $20k at 200, cover at 180 → profit $2k, paid by a $18k buyback."""
        cm = _us_equity_cost()
        pos = _make_pos(side="short", entry_price=200.0, quantity=100.0, cm=cm)
        pnl, proceeds, _ = close_position(pos, 180.0, cm, spot=True)

        assert pnl.gross_pnl == pytest.approx(2_000.0)
        assert proceeds == pytest.approx(-18_000.0)

    def test_us_short_losing_cover(self):
        """Short $20k at 200, cover at 220 → loss $2k."""
        cm = _us_equity_cost()
        pos = _make_pos(side="short", entry_price=200.0, quantity=100.0, cm=cm)
        pnl, proceeds, _ = close_position(pos, 220.0, cm, spot=True)

        assert pnl.gross_pnl == pytest.approx(-2_000.0)
        assert proceeds == pytest.approx(-22_000.0)

    def test_us_short_round_trip_cash_balanced(self):
        """Open short, close at same price → cash unchanged."""
        cm = _us_equity_cost()
        positions: dict[str, PositionState] = {}
        opened = _run_actions(
            [OrderIntent(action="short", symbol="TEST", quantity=100.0)],
            positions,
            prices={"TEST": 200.0},
            cm=cm,
            margin=_REG_T,
        )
        _, proceeds, _ = close_position(positions["TEST"], 200.0, cm, spot=True)

        assert opened.cash_delta + proceeds == pytest.approx(0.0)

    def test_futures_open_takes_only_its_costs(self):
        cm = replace(_futures_cost(), commission_per_contract=40.0)
        result = _run_actions(
            [OrderIntent(action="long", symbol="TEST", quantity=1.0)],
            cash=500_000.0,
            prices={"TEST": 20_000.0},
            cm=cm,
            spot=False,
            margin=_FUTURES_MARGIN,
        )

        assert result.cash_delta == pytest.approx(-40.0)
        assert result.events[0].cash_flow == pytest.approx(-40.0)

    def test_futures_round_trip_cash_balanced(self):
        """Futures: open + close at same price → cash unchanged."""
        cm = _futures_cost()
        positions: dict[str, PositionState] = {}
        opened = _run_actions(
            [OrderIntent(action="long", symbol="TEST", quantity=1.0)],
            positions,
            cash=500_000.0,
            prices={"TEST": 20_000.0},
            cm=cm,
            spot=False,
            margin=_FUTURES_MARGIN,
        )
        _, proceeds, _ = close_position(positions["TEST"], 20_000.0, cm, spot=False)

        assert opened.cash_delta + proceeds == pytest.approx(0.0)

    def test_futures_short_profitable(self):
        """Futures short: price drops → profit, and only the profit reaches cash."""
        cm = _futures_cost()
        pos = _make_pos(side="short", entry_price=20_000.0, quantity=1.0, cm=cm)
        pnl, proceeds, _ = close_position(pos, 19_800.0, cm, spot=False)

        # gross_pnl = (20000-19800)*1*50 = 10000
        assert pnl.gross_pnl == pytest.approx(10_000.0)
        assert proceeds == pytest.approx(10_000.0)

    def test_equity_with_margin(self):
        """A spot short's equity is the cash its sale left less the buyback at the mark."""
        from librae.core.executor import calc_equity

        cm = _us_equity_cost()
        pos = _make_pos(side="short", entry_price=200.0, quantity=100.0, cm=cm)
        cash = 100_000.0 + 20_000.0  # the short sale credited 20000

        # Price drops to 180 → unrealized profit = 2000
        mtm, _ = calc_equity(
            cash,
            {"TEST": pos},
            get_price=lambda s, p: 180.0,
            get_cost_model=lambda s: cm,
            is_spot=lambda _symbol: True,
        )
        # 120000 - 18000 (buyback at the mark) = 102000
        assert mtm == pytest.approx(102_000.0)

    def test_sizing_respects_margin(self):
        """Position sizing uses the initial rate, allowing larger futures positions."""
        cm = _futures_cost()
        positions: dict[str, PositionState] = {}
        _run_actions(
            [OrderIntent(action="long", symbol="TEST")],
            positions,
            cash=100_000.0,
            prices={"TEST": 20_000.0},
            cm=cm,
            spot=False,
            margin=_FUTURES_MARGIN,
        )
        # outlay_per_unit = 20000 * 50 * 0.1 = 100000
        # qty = 100000 / 100000 = 1.0
        assert positions["TEST"].quantity == pytest.approx(1.0)


class TestSizePosition:
    """_size_position must fully deploy cash even when min_commission (a flat
    per-trade floor, not a per-unit cost) is set — pricing 1 unit and
    extrapolating linearly would treat the floor as if it were charged on
    every unit, undersizing the position."""

    def test_rate_based_commission_with_floor_uses_full_cash(self):
        cm = CostModel(
            multiplier=1.0,
            commission_rate=0.001,
            min_commission=50.0,
            slippage_ticks=0.0,
            tick_size=0.01,
            tax_rate=0.0,
        )
        positions: dict[str, PositionState] = {}
        _run_actions(
            [OrderIntent(action="long", symbol="TEST")],
            positions,
            cash=100_000.0,
            prices={"TEST": 100.0},
            cm=cm,
        )
        outlay = _outlay(cm, 100.0, positions["TEST"].quantity, "long")
        assert outlay == pytest.approx(100_000.0)

    def test_flat_only_commission_uses_full_cash(self):
        """commission_rate=0.0, so commission is always exactly
        min_commission regardless of quantity."""
        cm = CostModel(
            multiplier=1.0,
            commission_rate=0.0,
            min_commission=100.0,
            slippage_ticks=0.0,
            tick_size=1.0,
            tax_rate=0.0,
        )
        positions: dict[str, PositionState] = {}
        _run_actions(
            [OrderIntent(action="long", symbol="TEST")],
            positions,
            cash=10_000.0,
            prices={"TEST": 50.0},
            cm=cm,
        )
        outlay = _outlay(cm, 50.0, positions["TEST"].quantity, "long")
        assert outlay == pytest.approx(10_000.0)

    def test_per_contract_fee_is_charged_on_every_unit_when_sizing(self):
        """Above the floor, commission_per_contract is a per-unit cost, so
        sizing must price it into every unit or the outlay overshoots cash."""
        cm = CostModel(
            multiplier=1.0,
            commission_rate=0.0,
            min_commission=100.0,
            commission_per_contract=2.0,
            slippage_ticks=0.0,
            tick_size=1.0,
            tax_rate=0.0,
        )
        positions: dict[str, PositionState] = {}
        _run_actions(
            [OrderIntent(action="long", symbol="TEST")],
            positions,
            cash=10_000.0,
            prices={"TEST": 50.0},
            cm=cm,
        )
        quantity = positions["TEST"].quantity
        assert quantity == pytest.approx(10_000.0 / 52.0)
        assert _outlay(cm, 50.0, quantity, "long") == pytest.approx(10_000.0)
