"""Perpetual-funding and short-borrow cash-flow accounting tests."""

from __future__ import annotations

import random
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from librae import Backtest, Context, CostModel, OrderIntent, Strategy
from librae.core.executor import PositionEvent
from librae.core.financing import (
    BORROW_RATE_MAX_AGE_QUOTING_PERIODS,
    FinancingCashFlow,
    FinancingLifecycleEvent,
    attach_borrow_rate,
    attach_funding_rate,
    attribute_financing_to_closes,
    calculate_borrow_cash_flows,
    calculate_funding_cash_flows,
)
from librae.core.metrics import closed_trades
from librae.core.run_config import ExecutionPolicy
from librae.core.strategy import PositionState
from librae.core.utils import interval_to_timedelta
from librae.live.engine import LiveTrader
from librae.live.state import MemoryLiveStateStore

from tests.conftest import declare_instruments, make_test_cfg, primary_subscriptions_for
from tests.engine.live_factories import capture_alerts

# A 10x perpetual, and the terms a spot short is held on: a spot long is fully paid.
_MARGIN = {"basis": "rate", "initial": 0.1, "maintenance": 0.0}


def _cost_model(multiplier: float = 10.0) -> CostModel:
    return CostModel(
        multiplier=multiplier,
        commission_rate=0.0,
        min_commission=0.0,
        slippage_ticks=0.0,
        tick_size=0.01,
        tax_rate=0.0,
    )


def _position(side: str = "long") -> PositionState:
    return PositionState(
        symbol="PERP",
        side=side,
        entry_price=100.0,
        quantity=2.0,
        entry_at=datetime(2026, 1, 1, tzinfo=UTC),
        periods_held=1,
        entry_commission=0.0,
        entry_slippage=0.0,
        entry_tax=0.0,
        total_entry_cost=200.0,
    )


def _backtest_frame(
    funding_rates: list[float],
    *,
    mark_prices: list[float] | None = None,
    rate_field: str = "funding_rate",
) -> pd.DataFrame:
    timestamps = pd.date_range("2026-01-01", periods=len(funding_rates), freq="h", tz="UTC")
    index = pd.MultiIndex.from_arrays(
        [["PERP"] * len(timestamps), timestamps],
        names=["symbol", "datetime"],
    )
    data = pd.DataFrame(
        {
            "open": 100.0,
            "high": 100.0,
            "low": 100.0,
            "close": 100.0,
            "volume": 1_000.0,
            rate_field: funding_rates,
        },
        index=index,
    )
    if rate_field == "funding_rate":
        data["funding_settled_at"] = timestamps.where(data["funding_rate"].notna().to_numpy())
    if mark_prices is not None:
        data["funding_mark_price"] = mark_prices
    return data


def _instrument_type(data: pd.DataFrame) -> str:
    """A frame carrying funding is a perpetual's; any other one is spot."""
    return "contract_perpetual" if "funding_rate" in data.columns else "spot"


def _subscriptions(data: pd.DataFrame):
    return primary_subscriptions_for(data, "H1", instrument_type=_instrument_type(data))


def _instruments(data: pd.DataFrame):
    return declare_instruments(data, instrument_type=_instrument_type(data), margin=_MARGIN)


class _OpenOnce(Strategy):
    def __init__(self, side: str = "long") -> None:
        self.side = side

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        if ctx.period_index == 0:
            return [OrderIntent(action=self.side, symbol=ctx.symbol, quantity=2.0)]
        return []


class _OpenThenClose(Strategy):
    """Opens on bar 0, signals close one bar before the end (so the close
    fills normally on the last bar instead of via end-of-run forced
    liquidation) — trade-level stats then see a single closed round-trip
    whose only PnL source is funding accrued while held (flat price + zero
    costs leave basis convergence at 0)."""

    def __init__(self, side: str, n_bars: int) -> None:
        self.side = side
        self._n_bars = n_bars

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        if ctx.period_index == 0:
            return [OrderIntent(action=self.side, symbol=ctx.symbol, quantity=2.0)]
        if ctx.period_index == self._n_bars - 2:
            return [OrderIntent(action="close", symbol=ctx.symbol)]
        return []


class _OpenThenPartialClose(Strategy):
    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        if ctx.period_index == 0:
            return [OrderIntent(action="long", symbol=ctx.symbol, quantity=4.0)]
        if ctx.period_index == 1:
            return [OrderIntent(action="close", symbol=ctx.symbol, quantity=2.0)]
        if ctx.period_index == 3:
            return [OrderIntent(action="close", symbol=ctx.symbol)]
        return []


@pytest.mark.parametrize(
    ("side", "expected_cash_flow"),
    [("long", -20.0), ("short", 20.0)],
)
def test_positive_rate_means_longs_pay_shorts(side: str, expected_cash_flow: float) -> None:
    observed, cash_flows = calculate_funding_cash_flows(
        datetime(2026, 1, 1, tzinfo=UTC),
        {"PERP": {"close": 100.0, "funding_rate": 0.01}},
        {"PERP": _position(side)},
        get_cost_model=lambda _symbol: _cost_model(),
    )

    assert observed == ("PERP",)
    assert len(cash_flows) == 1
    assert cash_flows[0].cash_flow == pytest.approx(expected_cash_flow)


def test_missing_rate_and_flat_position_do_not_create_payments() -> None:
    ts = datetime(2026, 1, 1, tzinfo=UTC)

    observed, cash_flows = calculate_funding_cash_flows(
        ts,
        {"PERP": {"close": 100.0, "funding_rate": np.nan}},
        {"PERP": _position()},
        get_cost_model=lambda _symbol: _cost_model(),
    )
    assert observed == ()
    assert cash_flows == []

    observed, cash_flows = calculate_funding_cash_flows(
        ts,
        {"PERP": {"close": 100.0, "funding_rate": 0.01}},
        {},
        get_cost_model=lambda _symbol: _cost_model(),
    )
    assert observed == ("PERP",)
    assert cash_flows == []


@pytest.mark.parametrize(
    "bar",
    [
        {"close": 100.0, "funding_rate": float("inf")},
        {"close": 100.0, "funding_rate": True},
        {"close": 0.0, "funding_rate": 0.01},
        {"close": 100.0, "funding_rate": 0.01, "funding_mark_price": -1.0},
    ],
)
def test_invalid_funding_inputs_fail_closed(bar: dict[str, float]) -> None:
    with pytest.raises(ValueError, match=r"funding|financing"):
        calculate_funding_cash_flows(
            datetime(2026, 1, 1, tzinfo=UTC),
            {"PERP": bar},
            {"PERP": _position()},
            get_cost_model=lambda _symbol: _cost_model(),
        )


def test_backtest_applies_only_same_timestamp_observations() -> None:
    data = _backtest_frame([0.5, 0.01, np.nan, -0.005, np.nan])
    backtest = Backtest(
        data,
        _OpenOnce(),
        initial_balance=10_000.0,
        cost_model=_cost_model(),
        data_source="test",
        primary_subscriptions=_subscriptions(data),
        instrument_overrides=_instruments(data),
    )

    result = backtest.run()
    output = backtest.build_output()

    assert [item.cash_flow for item in result.financing_cash_flows] == pytest.approx([-20.0, 10.0])
    assert result.final_equity == pytest.approx(9_990.0)
    assert output.account.net_pnl == pytest.approx(-10.0)
    assert output.metrics.total_return == pytest.approx(-0.001)
    assert [item.cash_flow for item in output.financing_cash_flows] == pytest.approx([-20.0, 10.0])
    assert all(event.price == 100.0 for event in output.position_events)


def test_backtest_uses_explicit_funding_mark_price_and_multiplier() -> None:
    data = _backtest_frame(
        [np.nan, 0.01, np.nan, np.nan, np.nan],
        mark_prices=[np.nan, 110.0, np.nan, np.nan, np.nan],
    )
    result = Backtest(
        data,
        _OpenOnce(side="short"),
        initial_balance=10_000.0,
        cost_model=_cost_model(multiplier=5.0),
        data_source="test",
        primary_subscriptions=_subscriptions(data),
        instrument_overrides=_instruments(data),
    ).run()

    assert len(result.financing_cash_flows) == 1
    assert result.financing_cash_flows[0].cash_flow == pytest.approx(11.0)
    assert result.final_equity == pytest.approx(10_011.0)


def test_financing_cash_flow_carries_the_accruing_position_group_id_and_entry_at() -> None:
    position = _position()
    observed, cash_flows = calculate_funding_cash_flows(
        datetime(2026, 1, 1, 1, tzinfo=UTC),
        {"PERP": {"close": 100.0, "funding_rate": 0.01}},
        {"PERP": position},
        get_cost_model=lambda _symbol: _cost_model(),
    )

    assert observed == ("PERP",)
    assert cash_flows[0].group_id == position.group_id
    assert cash_flows[0].entry_at == position.entry_at


def test_funding_accrued_while_held_is_folded_into_the_closed_trade_stats() -> None:
    """Flat price + zero costs mean the only real PnL for this round-trip is
    the funding received while short — win_rate/avg_trade_return must see
    it, not just the (zero) basis-convergence PnL position_events records."""
    data = _backtest_frame([np.nan, 0.01, np.nan, np.nan, np.nan])
    backtest = Backtest(
        data,
        _OpenThenClose(side="short", n_bars=5),
        initial_balance=10_000.0,
        cost_model=_cost_model(),
        data_source="test",
        primary_subscriptions=_subscriptions(data),
        instrument_overrides=_instruments(data),
    )
    backtest.run()
    output = backtest.build_output()

    assert [item.cash_flow for item in output.financing_cash_flows] == pytest.approx([20.0])
    assert output.metrics.trades == 1
    assert output.metrics.win_rate == pytest.approx(1.0)
    # notional = entry_price(100) * quantity(2) * multiplier(10) = 2_000;
    # funding(20)/notional*100 = 1.0% — the only PnL, since price is flat
    # and costs are zero.
    assert output.metrics.avg_trade_return == pytest.approx(0.01)


def test_backtest_metrics_assign_later_funding_only_to_remaining_quantity() -> None:
    data = _backtest_frame([np.nan, 0.01, np.nan, 0.01, np.nan])
    backtest = Backtest(
        data,
        _OpenThenPartialClose(),
        initial_balance=10_000.0,
        cost_model=_cost_model(),
        data_source="test",
        primary_subscriptions=_subscriptions(data),
        instrument_overrides=_instruments(data),
    )
    backtest.run()

    output = backtest.build_output()

    assert [flow.cash_flow for flow in output.financing_cash_flows] == pytest.approx([-40.0, -20.0])
    assert output.equity_curve[-1].equity == pytest.approx(9_940.0)
    assert output.metrics.trades == 2
    assert output.metrics.avg_trade_return == pytest.approx(-0.015)


@pytest.mark.parametrize(
    ("rate_field", "expected_financing"),
    [("funding_rate", 40.0), ("borrow_rate", -40.0)],
)
def test_financing_on_the_final_bar_reaches_the_end_of_run_forced_close(
    rate_field: str, expected_financing: float
) -> None:
    """A position held into the last bar did live through that bar's
    settlement, so the forced liquidation is attributed after it — every bar
    of a funding-arb run is a settlement, and refusing this blocked the whole
    strategy. Funding and borrow share the accrual pass, so both get here.

    The open bar's accrual pins the other direction: it still follows the fill
    that created the position.
    """
    data = _backtest_frame([np.nan, 0.01, np.nan, np.nan, 0.01], rate_field=rate_field)
    backtest = Backtest(
        data,
        _OpenOnce(side="short"),
        initial_balance=10_000.0,
        cost_model=_cost_model(),
        data_source="test",
        primary_subscriptions=_subscriptions(data),
        instrument_overrides=_instruments(data),
    )
    result = backtest.run()
    output = backtest.build_output()

    # 2 units * 100 * multiplier 10 * 1%, on the open bar and the last one.
    assert [flow.cash_flow for flow in result.financing_cash_flows] == pytest.approx(
        [expected_financing / 2] * 2
    )
    assert output.position_events[-1].reason == "force_close"
    assert output.metrics.trades == 1
    trades = closed_trades(
        pd.DataFrame(output.position_events), pd.DataFrame(output.financing_cash_flows)
    )
    # Flat price and zero costs leave financing as the round-trip's whole PnL.
    assert trades["net_pnl"].iloc[0] == pytest.approx(expected_financing)


def test_a_liquidity_capped_terminal_close_releases_its_share_of_the_last_accrual() -> None:
    """The last bar's liquidity budget can absorb only part of the position,
    and there is no later bar to retry on, so the end-of-run liquidation
    leaves a residual. That partial close is ordered the same way as a full
    one — after the accrual — and releases its fraction of a balance that
    includes it."""
    data = _backtest_frame([np.nan, 0.01, np.nan, np.nan, 0.01])
    # Default participation cap is 10% of bar volume: 1 of the 2 units held.
    data.loc[data.index[-1], "volume"] = 10.0
    backtest = Backtest(
        data,
        _OpenOnce(side="short"),
        initial_balance=10_000.0,
        cost_model=_cost_model(),
        data_source="test",
        primary_subscriptions=_subscriptions(data),
        instrument_overrides=_instruments(data),
    )
    result = backtest.run()
    output = backtest.build_output()

    terminal_event = result.position_events[-1]
    assert (terminal_event.event_type, terminal_event.reason) == ("reduce", "force_close")
    assert terminal_event.remaining_quantity == pytest.approx(1.0)
    trades = closed_trades(
        pd.DataFrame(output.position_events), pd.DataFrame(output.financing_cash_flows)
    )
    # Both accruals (20 each) are in the balance when half the position is
    # closed, so the closed half takes 20 and the residual keeps 20.
    assert trades["net_pnl"].iloc[0] == pytest.approx(20.0)


def test_partial_closes_split_funding_by_closed_quantity_not_double_count_it() -> None:
    """A partial close writes multiple exits sharing one (symbol, entry_at).
    Funding accrued over that round-trip must be split across them by
    closed-quantity share — attributing the full amount to each row
    independently would double (or N-times) count it."""
    entry_at = datetime(2026, 1, 1, tzinfo=UTC)
    exits = [datetime(2026, 1, 1, 2, tzinfo=UTC), datetime(2026, 1, 1, 3, tzinfo=UTC)]
    financing_cash_flows = [
        FinancingCashFlow(
            ts=datetime(2026, 1, 1, 1, tzinfo=UTC),
            symbol="PERP",
            side="short",
            quantity=5.0,
            mark_price=100.0,
            multiplier=1.0,
            rate=0.01,
            cash_flow=50.0,
            group_id=None,
            entry_at=entry_at,
        )
    ]
    exit_fields = {
        "realized_pnl": 0.0,
        "entry_commission": 0.0,
        "entry_slippage": 0.0,
        "entry_tax": 0.0,
        "periods_held": 2,
    }
    position_events = [
        PositionEvent(
            ts=ts,
            symbol="PERP",
            side="short",
            event_type=event_type,
            fill_quantity=fill_quantity,
            price=100.0,
            entry_price=100.0,
            remaining_quantity=remaining_quantity,
            notional=fill_quantity * 100.0,
            commission=0.0,
            slippage=0.0,
            tax=0.0,
            entry_at=entry_at,
            **(exit_fields if event_type != "open" else {}),
        )
        for ts, event_type, fill_quantity, remaining_quantity in [
            (entry_at, "open", 5.0, 5.0),
            (exits[0], "reduce", 3.0, 2.0),
            (exits[1], "close", 2.0, 0.0),
        ]
    ]

    trades = closed_trades(pd.DataFrame(position_events), pd.DataFrame(financing_cash_flows))

    # Split 3:2 by closed quantity (5 total) — not 50.0 attributed to each.
    assert trades["net_pnl"].tolist() == pytest.approx([30.0, 20.0])


def test_financing_after_partial_close_is_not_assigned_to_the_closed_trade() -> None:
    entry_at = datetime(2026, 1, 1, tzinfo=UTC)
    first_exit = datetime(2026, 1, 1, 2, tzinfo=UTC)
    final_exit = datetime(2026, 1, 1, 4, tzinfo=UTC)
    events = [
        FinancingLifecycleEvent(entry_at, "PERP", entry_at, "open", 5.0, 5.0),
        FinancingLifecycleEvent(first_exit, "PERP", entry_at, "reduce", 3.0, 2.0),
        FinancingLifecycleEvent(final_exit, "PERP", entry_at, "close", 2.0, 0.0),
    ]
    cash_flows = [
        FinancingCashFlow(
            ts=datetime(2026, 1, 1, 1, tzinfo=UTC),
            symbol="PERP",
            side="short",
            quantity=5.0,
            mark_price=100.0,
            multiplier=1.0,
            rate=0.01,
            cash_flow=50.0,
            group_id=None,
            entry_at=entry_at,
        ),
        FinancingCashFlow(
            ts=datetime(2026, 1, 1, 3, tzinfo=UTC),
            symbol="PERP",
            side="short",
            quantity=2.0,
            mark_price=100.0,
            multiplier=1.0,
            rate=0.01,
            cash_flow=20.0,
            group_id=None,
            entry_at=entry_at,
        ),
    ]

    attributed = attribute_financing_to_closes(events, cash_flows)

    assert attributed == pytest.approx([30.0, 40.0])


def test_financing_after_a_full_close_is_refused_rather_than_dropped() -> None:
    """A flow can only accrue to quantity that is open, so one arriving after
    the position is flat has nowhere to land.

    This is the intra-run close: it fills during the bar's execution, and the
    accrual that follows covers only the positions that survived it, so a flow
    landing here means the producer's ordering is broken. (The end-of-run
    force close is the other way round, and says so -- see
    ``after_bar_accrual``.) The allocator is loud about every other broken
    invariant, and silently discarding money is the one failure that would not
    show up as a wrong number anywhere.
    """
    entry_at = datetime(2026, 1, 1, tzinfo=UTC)
    exit_at = datetime(2026, 1, 1, 4, tzinfo=UTC)
    events = [
        FinancingLifecycleEvent(entry_at, "PERP", entry_at, "open", 2.0, 2.0),
        FinancingLifecycleEvent(exit_at, "PERP", entry_at, "close", 2.0, 0.0),
    ]
    cash_flows = [
        FinancingCashFlow(
            ts=exit_at,
            symbol="PERP",
            side="short",
            quantity=2.0,
            mark_price=100.0,
            multiplier=1.0,
            rate=0.01,
            cash_flow=20.0,
            group_id=None,
            entry_at=entry_at,
        )
    ]

    with pytest.raises(ValueError, match="closed position"):
        attribute_financing_to_closes(events, cash_flows)


def test_an_end_of_run_close_takes_the_financing_of_the_bar_it_closes_on() -> None:
    entry_at = datetime(2026, 1, 1, tzinfo=UTC)
    exit_at = datetime(2026, 1, 1, 4, tzinfo=UTC)
    events = [
        FinancingLifecycleEvent(entry_at, "PERP", entry_at, "open", 2.0, 2.0),
        FinancingLifecycleEvent(
            exit_at,
            "PERP",
            entry_at,
            "close",
            2.0,
            0.0,
            after_bar_accrual=True,
        ),
    ]
    cash_flows = [
        FinancingCashFlow(
            ts=exit_at,
            symbol="PERP",
            side="short",
            quantity=2.0,
            mark_price=100.0,
            multiplier=1.0,
            rate=0.01,
            cash_flow=20.0,
            group_id=None,
            entry_at=entry_at,
        )
    ]

    assert attribute_financing_to_closes(events, cash_flows) == pytest.approx([20.0])


def test_a_residual_leaving_terminal_close_splits_the_accrual_it_follows() -> None:
    entry_at = datetime(2026, 1, 1, tzinfo=UTC)
    capped_exit = datetime(2026, 1, 1, 4, tzinfo=UTC)
    residual_accrual = datetime(2026, 1, 1, 5, tzinfo=UTC)
    residual_exit = datetime(2026, 1, 1, 6, tzinfo=UTC)
    events = [
        FinancingLifecycleEvent(entry_at, "PERP", entry_at, "open", 2.0, 2.0),
        FinancingLifecycleEvent(
            capped_exit,
            "PERP",
            entry_at,
            "reduce",
            1.0,
            1.0,
            after_bar_accrual=True,
        ),
        FinancingLifecycleEvent(residual_exit, "PERP", entry_at, "close", 1.0, 0.0),
    ]
    cash_flows = [
        FinancingCashFlow(
            ts=capped_exit,
            symbol="PERP",
            side="short",
            quantity=2.0,
            mark_price=100.0,
            multiplier=1.0,
            rate=0.01,
            cash_flow=20.0,
            group_id=None,
            entry_at=entry_at,
        ),
        FinancingCashFlow(
            ts=residual_accrual,
            symbol="PERP",
            side="short",
            quantity=1.0,
            mark_price=100.0,
            multiplier=1.0,
            rate=0.01,
            cash_flow=10.0,
            group_id=None,
            entry_at=entry_at,
        ),
    ]

    # Half the position is closed against a balance that already holds the
    # accrual, and the residual keeps the other half plus what it earns after.
    assert attribute_financing_to_closes(events, cash_flows) == pytest.approx([10.0, 20.0])


def test_an_open_precedes_financing_at_the_same_timestamp() -> None:
    entry_at = datetime(2026, 1, 1, tzinfo=UTC)
    exit_at = datetime(2026, 1, 1, 4, tzinfo=UTC)
    events = [
        FinancingLifecycleEvent(entry_at, "PERP", entry_at, "open", 2.0, 2.0),
        FinancingLifecycleEvent(exit_at, "PERP", entry_at, "close", 2.0, 0.0),
    ]
    cash_flows = [
        FinancingCashFlow(
            ts=entry_at,
            symbol="PERP",
            side="short",
            quantity=2.0,
            mark_price=100.0,
            multiplier=1.0,
            rate=0.01,
            cash_flow=20.0,
            group_id=None,
            entry_at=entry_at,
        )
    ]

    # The balance is opened by the fill, so the flow lands on it rather than
    # on a fresh balance the open would then contradict.
    assert attribute_financing_to_closes(events, cash_flows) == pytest.approx([20.0])


def test_financing_pool_tracks_scale_in_and_same_timestamp_close_order() -> None:
    entry_at = datetime(2026, 1, 1, tzinfo=UTC)
    first_exit = datetime(2026, 1, 1, 3, tzinfo=UTC)
    events = [
        FinancingLifecycleEvent(entry_at, "PERP", entry_at, "open", 2.0, 2.0),
        FinancingLifecycleEvent(
            datetime(2026, 1, 1, 2, tzinfo=UTC),
            "PERP",
            entry_at,
            "add",
            2.0,
            4.0,
        ),
        FinancingLifecycleEvent(first_exit, "PERP", entry_at, "reduce", 1.0, 3.0),
        FinancingLifecycleEvent(
            datetime(2026, 1, 1, 5, tzinfo=UTC),
            "PERP",
            entry_at,
            "close",
            3.0,
            0.0,
        ),
    ]
    cash_flows = [
        FinancingCashFlow(
            ts=datetime(2026, 1, 1, 1, tzinfo=UTC),
            symbol="PERP",
            side="short",
            quantity=2.0,
            mark_price=100.0,
            multiplier=1.0,
            rate=0.01,
            cash_flow=20.0,
            group_id=None,
            entry_at=entry_at,
        ),
        FinancingCashFlow(
            ts=first_exit,
            symbol="PERP",
            side="short",
            quantity=3.0,
            mark_price=100.0,
            multiplier=1.0,
            rate=0.01,
            cash_flow=30.0,
            group_id=None,
            entry_at=entry_at,
        ),
    ]

    attributed = attribute_financing_to_closes(events, cash_flows)

    # The first flow is pooled across four units after scale-in, so closing
    # one releases 5. The same-timestamp flow accrues after that reduction
    # and belongs entirely to the remaining three units.
    assert attributed == pytest.approx([5.0, 45.0])


# ---------------------------------------------------------------------------
# Short borrow
# ---------------------------------------------------------------------------


def _borrow_bar(rate: float | None = 0.0001) -> dict[str, dict[str, object]]:
    return {"PERP": {"close": 100.0, "borrow_rate": rate}}


def test_only_shorts_pay_borrow_interest() -> None:
    ts = datetime(2026, 1, 1, 8, tzinfo=UTC)

    _, short_flows = calculate_borrow_cash_flows(
        ts,
        _borrow_bar(),
        {"PERP": _position("short")},
        get_cost_model=lambda _symbol: _cost_model(),
    )
    _, long_flows = calculate_borrow_cash_flows(
        ts,
        _borrow_bar(),
        {"PERP": _position("long")},
        get_cost_model=lambda _symbol: _cost_model(),
    )

    # 2 units * 100 * multiplier 10 * 0.0001, paid out.
    assert [flow.cash_flow for flow in short_flows] == [-0.2]
    assert short_flows[0].kind == "borrow"
    assert long_flows == []


def test_missing_borrow_rate_is_not_free() -> None:
    ts = datetime(2026, 1, 1, 8, tzinfo=UTC)
    positions = {"PERP": _position("short")}
    get_cost_model = lambda _symbol: _cost_model()  # noqa: E731

    observed, flows = calculate_borrow_cash_flows(
        ts, _borrow_bar(None), positions, get_cost_model=get_cost_model
    )
    assert (observed, flows) == ((), [])

    observed, flows = calculate_borrow_cash_flows(
        ts, {"PERP": {"close": 100.0}}, positions, get_cost_model=get_cost_model
    )
    assert (observed, flows) == ((), [])


def test_borrow_cost_is_charged_to_the_short_and_folded_into_the_closed_trade() -> None:
    """The mirror of the funding test above: same short, same 1% rate, but
    borrow interest is a cost the short pays rather than income it receives,
    so the identical setup flips the round-trip from a winner to a loser."""
    data = _backtest_frame([np.nan] * 5).drop(columns=["funding_rate"])
    data["borrow_rate"] = [np.nan, 0.01, np.nan, np.nan, np.nan]

    backtest = Backtest(
        data,
        _OpenThenClose(side="short", n_bars=5),
        initial_balance=10_000.0,
        cost_model=_cost_model(),
        data_source="test",
        primary_subscriptions=_subscriptions(data),
        instrument_overrides=_instruments(data),
    )
    backtest.run()
    output = backtest.build_output()

    assert [item.cash_flow for item in output.financing_cash_flows] == pytest.approx([-20.0])
    assert [item.kind for item in output.financing_cash_flows] == ["borrow"]
    assert output.metrics.trades == 1
    assert output.metrics.win_rate == pytest.approx(0.0)
    assert output.metrics.avg_trade_return == pytest.approx(-0.01)


def test_a_long_pays_no_borrow_interest_over_a_whole_backtest() -> None:
    data = _backtest_frame([np.nan] * 5).drop(columns=["funding_rate"])
    data["borrow_rate"] = [np.nan, 0.01, np.nan, np.nan, np.nan]

    backtest = Backtest(
        data,
        _OpenThenClose(side="long", n_bars=5),
        initial_balance=10_000.0,
        cost_model=_cost_model(),
        data_source="test",
        primary_subscriptions=_subscriptions(data),
        instrument_overrides=_instruments(data),
    )
    backtest.run()

    assert backtest.build_output().financing_cash_flows == ()


# ---------------------------------------------------------------------------
# attach_borrow_rate — the one place backtest and live agree on the rules
# ---------------------------------------------------------------------------


def _rate_series(timestamps: list[str], rates: list[float]) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ts": pd.to_datetime(timestamps, utc=True),
            "borrow_rate": rates,
            "rate_period_seconds": [86_400.0] * len(timestamps),
        }
    )


def _bar_frame(timestamps: list[str]) -> pd.DataFrame:
    return pd.DataFrame({"ts": pd.to_datetime(timestamps, utc=True), "close": 100.0})


def test_attach_borrow_rate_scales_a_quoted_rate_to_the_bar() -> None:
    bars = _bar_frame(["2026-01-01T00:00:00Z", "2026-01-01T08:00:00Z"])
    rates = _rate_series(["2025-12-31T00:00:00Z"], [0.00024])

    attached = attach_borrow_rate(bars, rates, timeframe="8h")

    # A daily rate over an 8h bar is a third of a day.
    assert attached["borrow_rate"].tolist() == [pytest.approx(0.00008)] * 2


def test_attach_borrow_rate_carries_one_publication_across_later_bars() -> None:
    bars = _bar_frame([f"2026-01-0{day}T00:00:00Z" for day in (1, 2, 3)])
    rates = _rate_series(["2026-01-01T00:00:00Z"], [0.001])

    attached = attach_borrow_rate(bars, rates, timeframe="1d")

    assert not attached["borrow_rate"].isna().any()


def test_attach_borrow_rate_stops_carrying_past_the_staleness_bound() -> None:
    stale_days = BORROW_RATE_MAX_AGE_QUOTING_PERIODS + 1
    bars = _bar_frame(["2026-01-10T00:00:00Z"])
    rates = _rate_series(
        [(pd.Timestamp("2026-01-10T00:00:00Z") - pd.Timedelta(days=stale_days)).isoformat()],
        [0.001],
    )

    attached = attach_borrow_rate(bars, rates, timeframe="1d")

    assert attached["borrow_rate"].isna().all()


def test_attach_borrow_rate_leaves_bars_alone_when_there_are_no_rates() -> None:
    bars = _bar_frame(["2026-01-01T00:00:00Z"])
    empty = _rate_series([], [])

    attached = attach_borrow_rate(bars, empty, timeframe="1d")

    assert "borrow_rate" not in attached.columns


def _settlements(*times: str, rate: float = 0.001) -> pd.DataFrame:
    return pd.DataFrame(
        {"ts": pd.to_datetime(list(times), utc=True, format="ISO8601"), "funding_rate": rate}
    )


def test_every_settlement_inside_a_coarse_bar_is_paid_in_it() -> None:
    """A daily bar spans three 8h settlements; none may be dropped."""
    bars = pd.DataFrame({"ts": pd.date_range("2026-01-01", periods=2, freq="D", tz="UTC")})
    rates = _settlements("2026-01-01T00:00:00.003Z", "2026-01-01T08:00:00Z", "2026-01-01T16:00:00Z")

    attached = attach_funding_rate(bars, rates, timeframe="1d")

    assert attached["funding_rate"].iloc[0] == pytest.approx(0.003)
    assert attached["funding_settled_at"].iloc[0] == pd.Timestamp("2026-01-01T16:00:00Z")
    assert attached["funding_rate"].iloc[1:].isna().all()


def test_a_settlement_is_never_charged_on_two_one_minute_bars() -> None:
    bars = pd.DataFrame({"ts": pd.date_range("2026-01-01T07:59", periods=3, freq="min", tz="UTC")})

    attached = attach_funding_rate(bars, _settlements("2026-01-01T08:00:00.003Z"), timeframe="1m")

    assert attached["funding_rate"].notna().tolist() == [False, True, False]


def test_a_settlement_in_a_bar_gap_is_paid_on_the_next_bar() -> None:
    bars = pd.DataFrame(
        {"ts": pd.to_datetime(["2026-01-01T06:00Z", "2026-01-01T09:00Z"], utc=True)}
    )

    attached = attach_funding_rate(bars, _settlements("2026-01-01T08:00Z"), timeframe="1h")

    assert attached["funding_rate"].notna().tolist() == [False, True]


def test_backtest_refuses_a_forward_filled_funding_rate() -> None:
    data = _backtest_frame([0.01] * 5)
    data["funding_settled_at"] = data["funding_settled_at"].iloc[0]

    with pytest.raises(ValueError, match="forward-filled"):
        Backtest(
            data,
            _OpenOnce(),
            cost_model=_cost_model(),
            primary_subscriptions=_subscriptions(data),
            instrument_overrides=_instruments(data),
        ).run()


def test_backtest_refuses_a_rate_without_its_settlement_time() -> None:
    data = _backtest_frame([0.01] * 5).drop(columns=["funding_settled_at"])

    with pytest.raises(ValueError, match="attach_funding_rate"):
        Backtest(
            data,
            _OpenOnce(),
            cost_model=_cost_model(),
            primary_subscriptions=_subscriptions(data),
            instrument_overrides=_instruments(data),
        ).run()


def test_backtest_refuses_funding_on_a_non_perpetual() -> None:
    data = _backtest_frame([np.nan, 0.01, np.nan, np.nan, np.nan])

    with pytest.raises(ValueError, match="only a contract_perpetual pays funding"):
        Backtest(
            data,
            _OpenOnce(),
            cost_model=_cost_model(),
            primary_subscriptions=primary_subscriptions_for(data, "H1"),
            instrument_overrides=declare_instruments(data, margin=_MARGIN),
        ).run()


def test_backtest_refuses_an_unfunded_perpetual() -> None:
    """Running without funding cost is a visible data choice: zero rates."""
    unfunded = _backtest_frame([np.nan] * 5).drop(columns=["funding_rate", "funding_settled_at"])
    subscriptions = primary_subscriptions_for(unfunded, "H1", instrument_type="contract_perpetual")

    with pytest.raises(ValueError, match="no funding_rate observations"):
        Backtest(
            unfunded,
            _OpenOnce(),
            cost_model=_cost_model(),
            primary_subscriptions=subscriptions,
            instrument_overrides=declare_instruments(
                unfunded, instrument_type="contract_perpetual", margin=_MARGIN
            ),
        ).run()

    zero = _backtest_frame([0.0] * 5)
    result = Backtest(
        zero,
        _OpenOnce(),
        cost_model=_cost_model(),
        primary_subscriptions=subscriptions,
        instrument_overrides=declare_instruments(
            zero, instrument_type="contract_perpetual", margin=_MARGIN
        ),
    ).run()
    assert {item.cash_flow for item in result.financing_cash_flows} == {0.0}


def test_a_missing_rate_or_a_repeated_settlement_is_refused() -> None:
    bars = pd.DataFrame({"ts": pd.date_range("2026-01-01", periods=2, freq="h", tz="UTC")})
    missing = _settlements("2026-01-01T00:30Z", rate=np.nan)
    repeated = _settlements("2026-01-01T00:30Z", "2026-01-01T00:30Z")

    with pytest.raises(ValueError, match="must all carry a funding_rate"):
        attach_funding_rate(bars, missing, timeframe="1h")
    with pytest.raises(ValueError, match="must be unique"):
        attach_funding_rate(bars, repeated, timeframe="1h")


def test_backtest_refuses_a_settlement_placed_a_bar_late() -> None:
    """Rounding 07:59:59.997 to the hour moves it onto the next bar."""
    data = _backtest_frame([np.nan, 0.01, np.nan, np.nan, np.nan])
    late = data.index.get_level_values("datetime")[1] - pd.Timedelta(minutes=30)
    data.loc[data["funding_rate"].notna(), "funding_settled_at"] = late

    with pytest.raises(ValueError, match="on the wrong bar"):
        Backtest(
            data,
            _OpenOnce(),
            cost_model=_cost_model(),
            primary_subscriptions=_subscriptions(data),
            instrument_overrides=_instruments(data),
        ).run()


# ---------------------------------------------------------------------------
# Sim pays each settlement once
# ---------------------------------------------------------------------------


class _PerpetualVenue:
    """A perpetual's bars and funding settlements as a venue publishes them.

    A bar is served once it has closed, and a settlement once it is
    published: at its settlement time unless ``published_at`` holds it back.
    Bars open and close at 100 unless ``prices`` gives each its own pair, carry
    a funding mark ``mark_premium`` above the close when given, replaced by
    ``bad_marks``' own while that is set, and leave out the ``missing`` ones
    and, while set, those from ``withheld_from`` on. The settlement history
    raises while ``funding_down``.
    """

    def __init__(
        self,
        clock,
        *,
        timeframe: str,
        bars: int,
        settlements: dict[str, float],
        published_at: dict[str, str] | None = None,
        prices: list[tuple[float, float]] | None = None,
        mark_premium: float | None = None,
        missing: tuple[int, ...] = (),
    ) -> None:
        self.funding_down = False
        self.withheld_from: pd.Timestamp | None = None
        self.bad_marks: dict[int, float] = {}
        self._mark_premium = mark_premium
        self._missing = list(missing)
        self._prices = np.array(prices or [(100.0, 100.0)] * bars)
        self._clock = clock
        self._interval = interval_to_timedelta(timeframe)
        self._starts = pd.date_range("2026-01-01", periods=bars, freq=self._interval, tz="UTC")
        published_at = published_at or {}
        self._settlements = pd.DataFrame(
            {
                "ts": pd.to_datetime(list(settlements), utc=True, format="ISO8601"),
                "funding_rate": list(settlements.values()),
            }
        )
        self._published_at = pd.to_datetime(
            [published_at.get(at, at) for at in settlements], utc=True, format="ISO8601"
        )

    def fetch_ohlcv(self, symbol, timeframe, limit=None, **_kwargs) -> pd.DataFrame:
        bars = pd.DataFrame(
            {
                "ts": self._starts,
                "open": self._prices[:, 0],
                "high": self._prices.max(axis=1),
                "low": self._prices.min(axis=1),
                "close": self._prices[:, 1],
                "volume": 1_000.0,
            }
        )
        if self._mark_premium is not None:
            bars["funding_mark_price"] = bars["close"] + self._mark_premium
        for bar, mark in self.bad_marks.items():
            bars.loc[bar, "funding_mark_price"] = mark
        bars = bars[self._starts + self._interval <= self._clock()]
        bars = bars.drop(index=self._missing, errors="ignore").reset_index(drop=True)
        if self.withheld_from is not None:
            bars = bars[bars["ts"] < self.withheld_from]
        return bars.iloc[-limit:] if limit else bars

    def fetch_funding_rate_history(self, symbol, limit=None, *, since=None) -> pd.DataFrame:
        if self.funding_down:
            raise ConnectionError("funding history unavailable")
        shown = (self._published_at <= self._clock()) & (
            self._settlements["ts"] >= pd.Timestamp(since, unit="ms", tz="UTC")
        )
        return self._settlements[shown].reset_index(drop=True)


def _funded_sim(
    adapter,
    clock,
    store,
    recorded,
    *,
    timeframe: str,
    feature_fn=lambda frame: frame,
    warmup_periods: int = 1,
    warmup_fetcher=None,
    strategy: Strategy | None = None,
) -> LiveTrader:
    symbols = list(adapter) if isinstance(adapter, Mapping) else ["PERP"]
    runner = LiveTrader(
        strategy or _OpenOnce(),
        feature_fn,
        config=make_test_cfg(
            symbols=symbols,
            timeframe=timeframe,
            execution=ExecutionPolicy(
                max_bar_volume_participation_rate=None, warmup_periods=warmup_periods
            ),
            instrument_overrides={
                symbol: {
                    "instrument_type": "contract_perpetual",
                    "currency": "USDT",
                    "calendar_id": "24/7",
                    "margin": _MARGIN,
                }
                for symbol in symbols
            },
        ),
        adapter=adapter,
        cost_model=_cost_model(),
        state_store=store,
        on_bar=None,
        on_position_event=None,
        on_ohlcv=None,
        on_heartbeat=None,
        on_signal_outcome=None,
        on_financing_cash_flow=recorded.append,
        warmup_fetcher=warmup_fetcher,
        clock=clock,
    )
    runner._sleep = lambda _seconds: None
    return runner


def _poll_at(runner: LiveTrader, now: dict, at: str) -> None:
    """Poll just after ``at``, once the bar ending there is published."""
    now["now"] = pd.Timestamp(at).to_pydatetime() + timedelta(seconds=5)
    runner._poll_cycle()


def test_shadow_simulation_applies_and_checkpoints_funding_once() -> None:
    now: dict = {}
    venue = _PerpetualVenue(
        lambda: now["now"],
        timeframe="H1",
        bars=3,
        settlements={"2026-01-01T01:00Z": 0.01, "2026-01-01T02:00Z": -0.005},
    )
    store = MemoryLiveStateStore()
    recorded: list[FinancingCashFlow] = []
    runner = _funded_sim(venue, lambda: now["now"], store, recorded, timeframe="H1")
    for hour in ("01", "02", "03"):
        _poll_at(runner, now, f"2026-01-01T{hour}:00Z")

    # The perpetual's entry takes no cash; only the funding moves it.
    assert runner._cash == pytest.approx(99_990.0)
    assert [item.cash_flow for item in recorded] == pytest.approx([-20.0, 10.0])

    restored = _funded_sim(venue, lambda: now["now"], store, recorded, timeframe="H1")
    _poll_at(restored, now, "2026-01-01T03:00Z")

    assert restored._cash == pytest.approx(99_990.0)
    assert [item.cash_flow for item in recorded] == pytest.approx([-20.0, 10.0])


def test_shadow_simulation_pays_a_late_published_settlement_on_the_next_bar() -> None:
    """The venue publishes the 02:59:59.997 settlement after the 02:00 bar was
    processed; the next bar pays it, booked on the bar it settled in."""
    now: dict = {}
    venue = _PerpetualVenue(
        lambda: now["now"],
        timeframe="H1",
        bars=4,
        settlements={"2026-01-01T01:10Z": 0.01, "2026-01-01T02:59:59.997Z": -0.005},
        published_at={"2026-01-01T02:59:59.997Z": "2026-01-01T03:30Z"},
    )
    recorded: list[FinancingCashFlow] = []
    runner = _funded_sim(
        venue, lambda: now["now"], MemoryLiveStateStore(), recorded, timeframe="H1"
    )
    for hour in ("01", "02", "03", "04"):
        _poll_at(runner, now, f"2026-01-01T{hour}:00Z")

    assert [item.cash_flow for item in recorded] == pytest.approx([-20.0, 10.0])
    assert [pd.Timestamp(item.ts) for item in recorded] == pd.to_datetime(
        ["2026-01-01T01:00Z", "2026-01-01T02:00Z"], utc=True
    ).tolist()


def test_a_settlement_published_bars_late_is_still_paid_once() -> None:
    """Later than any fetch of recent bars reaches back: what is due is
    fetched from the paid watermark, not from the bars just fetched."""
    now: dict = {}
    venue = _PerpetualVenue(
        lambda: now["now"],
        timeframe="H1",
        bars=7,
        settlements={"2026-01-01T01:30Z": 0.01},
        published_at={"2026-01-01T01:30Z": "2026-01-01T05:30Z"},
    )
    recorded: list[FinancingCashFlow] = []
    runner = _funded_sim(
        venue, lambda: now["now"], MemoryLiveStateStore(), recorded, timeframe="H1"
    )
    for hour in range(1, 8):
        _poll_at(runner, now, f"2026-01-01T{hour:02d}:00Z")

    assert [item.cash_flow for item in recorded] == pytest.approx([-20.0])
    assert [pd.Timestamp(item.ts) for item in recorded] == [pd.Timestamp("2026-01-01T01:00Z")]


def test_bars_replayed_after_downtime_each_pay_their_own_settlements() -> None:
    """The restart's bars come from a warmup_fetcher and reach back past the
    warmup window, so the settlement fetch cannot start at those bars."""
    now: dict = {}
    venue = _PerpetualVenue(
        lambda: now["now"],
        timeframe="H1",
        bars=10,
        settlements={f"2026-01-01T{hour:02d}:30Z": 0.01 for hour in range(10)},
    )

    def warmup_fetcher(symbol, timeframe, limit):
        return venue.fetch_ohlcv(symbol, timeframe, limit)

    store = MemoryLiveStateStore()
    recorded: list[FinancingCashFlow] = []

    def start() -> LiveTrader:
        return _funded_sim(
            venue,
            lambda: now["now"],
            store,
            recorded,
            timeframe="H1",
            warmup_periods=2,
            warmup_fetcher=warmup_fetcher,
        )

    runner = start()
    for hour in ("02", "03", "04"):
        _poll_at(runner, now, f"2026-01-01T{hour}:00Z")
    # Down for six bars, three times the warmup window.
    runner = start()
    for _ in range(8):
        _poll_at(runner, now, "2026-01-01T10:00Z")

    assert [item.cash_flow for item in recorded] == pytest.approx([-20.0] * 8)
    assert [pd.Timestamp(item.ts) for item in recorded] == list(
        pd.date_range("2026-01-01T02:00Z", periods=8, freq="h")
    )


def test_a_late_first_settlement_is_paid_on_the_next_bar() -> None:
    """No settlement has been paid yet, and the next bar holds none."""
    now: dict = {}
    venue = _PerpetualVenue(
        lambda: now["now"],
        timeframe="H1",
        bars=3,
        settlements={"2026-01-01T01:30Z": 0.01},
        published_at={"2026-01-01T01:30Z": "2026-01-01T02:30Z"},
    )
    recorded: list[FinancingCashFlow] = []
    runner = _funded_sim(
        venue, lambda: now["now"], MemoryLiveStateStore(), recorded, timeframe="H1"
    )
    for hour in ("01", "02", "03"):
        _poll_at(runner, now, f"2026-01-01T{hour}:00Z")

    assert [item.cash_flow for item in recorded] == pytest.approx([-20.0])
    assert [pd.Timestamp(item.ts) for item in recorded] == [pd.Timestamp("2026-01-01T01:00Z")]


# One 4h bar holds two settlements, and the second is published only after
# that bar was processed.
_COARSE_SETTLEMENTS = {
    "2026-01-01T05:00Z": 0.01,
    "2026-01-01T07:00Z": 0.002,
    "2026-01-01T13:00Z": -0.005,
}
_LATE_SECOND = {"2026-01-01T07:00Z": "2026-01-01T09:00Z"}
_COARSE_CLOSES = [
    "2026-01-01T04:00Z",
    "2026-01-01T08:00Z",
    "2026-01-01T12:00Z",
    "2026-01-01T16:00Z",
]


@pytest.mark.parametrize(
    "restart_after",
    [None, "2026-01-01T08:00Z", "2026-01-01T12:00Z"],
    ids=["no restart", "restart before the late settlement", "restart after paying it"],
)
def test_a_late_second_settlement_in_one_bar_is_paid_once(restart_after: str | None) -> None:
    now: dict = {}
    venue = _PerpetualVenue(
        lambda: now["now"],
        timeframe="H4",
        bars=4,
        settlements=_COARSE_SETTLEMENTS,
        published_at=_LATE_SECOND,
    )
    store = MemoryLiveStateStore()
    recorded: list[FinancingCashFlow] = []
    runner = _funded_sim(venue, lambda: now["now"], store, recorded, timeframe="H4")
    for close in _COARSE_CLOSES:
        _poll_at(runner, now, close)
        if close == restart_after:
            runner = _funded_sim(venue, lambda: now["now"], store, recorded, timeframe="H4")
    # Every later poll fetches the paid settlements again.
    _poll_at(runner, now, _COARSE_CLOSES[-1])

    # Long 2 x 100 x multiplier 10: the 05:00 settlement on its own bar, the
    # 07:00 one alone once published, never 05:00 again, then the 13:00 one.
    # Both are the 04:00 bar's, the late one a microsecond on: a second row at
    # 04:00 would replace the first in the database.
    assert [item.cash_flow for item in recorded] == pytest.approx([-20.0, -4.0, 10.0])
    assert [pd.Timestamp(item.ts) for item in recorded] == pd.to_datetime(
        ["2026-01-01T04:00Z", "2026-01-01T04:00:00.000001Z", "2026-01-01T12:00Z"],
        utc=True,
        format="ISO8601",
    ).tolist()
    assert runner._cash == pytest.approx(100_000.0 - 20.0 - 4.0 + 10.0)


def test_a_bar_shows_every_settlement_known_for_it() -> None:
    """The strategy reads the per-bar sum; a late settlement joins it."""
    now: dict = {}
    venue = _PerpetualVenue(
        lambda: now["now"],
        timeframe="H4",
        bars=4,
        settlements=_COARSE_SETTLEMENTS,
        published_at=_LATE_SECOND,
    )
    seen: list[pd.DataFrame] = []

    def feature_fn(history: pd.DataFrame) -> pd.DataFrame:
        seen.append(history.copy())
        return history

    runner = _funded_sim(
        venue,
        lambda: now["now"],
        MemoryLiveStateStore(),
        [],
        timeframe="H4",
        feature_fn=feature_fn,
        warmup_periods=2,
    )
    for close in _COARSE_CLOSES[:3]:
        _poll_at(runner, now, close)

    bar = pd.Timestamp("2026-01-01T04:00Z")
    before, after = (history.loc[bar] for history in seen[-2:])
    assert before["funding_rate"] == pytest.approx(0.01)
    assert after["funding_rate"] == pytest.approx(0.012)
    assert after["funding_settled_at"] == pd.Timestamp("2026-01-01T07:00Z")


def test_shadow_simulation_refuses_a_per_bar_rate_before_any_fill(caplog) -> None:
    """A bare callable source has no settlement history, so its bars'
    funding_rate would otherwise go unpaid; the bars never reach the run."""
    now: dict = {}
    venue = _PerpetualVenue(
        lambda: now["now"],
        timeframe="H1",
        bars=3,
        settlements={f"2026-01-01T{hour:02d}:30Z": 0.01 for hour in range(3)},
    )

    def bars_with_rates(_symbol, timeframe, limit, *, drop_incomplete=False):
        bars = venue.fetch_ohlcv("PERP", timeframe, limit)
        return attach_funding_rate(
            bars, venue.fetch_funding_rate_history("PERP", since=0), timeframe=timeframe
        )

    runner = _funded_sim(
        bars_with_rates, lambda: now["now"], MemoryLiveStateStore(), [], timeframe="H1"
    )
    for hour in ("01", "02", "03"):
        _poll_at(runner, now, f"2026-01-01T{hour}:00Z")

    assert runner._period_index == 0
    assert not runner._positions
    assert "has no fetch_funding_rate_history" in caplog.text


# ---------------------------------------------------------------------------
# A settlement charged late is charged as if on time
# ---------------------------------------------------------------------------


class _Targets(Strategy):
    """Moves each symbol to the signed quantity its targets hold for the bar."""

    def __init__(self, targets: dict[str, dict[pd.Timestamp, float]]) -> None:
        self._targets = targets

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        intents = []
        for symbol, targets in self._targets.items():
            position = ctx.positions.get(symbol)
            held = 0.0
            if position is not None:
                held = position.quantity * (1 if position.side == "long" else -1)
            target = targets.get(pd.Timestamp(ctx.ts), held)
            side = "long" if target > 0 else "short"
            change = abs(target) - abs(held)
            if held * target > 0.0:
                if change:
                    action = side if change > 0 else "close"
                    intents.append(OrderIntent(action=action, symbol=symbol, quantity=abs(change)))
                continue
            if held:
                intents.append(OrderIntent(action="close", symbol=symbol))
            if target:
                intents.append(OrderIntent(action=side, symbol=symbol, quantity=abs(target)))
        return intents


def _hour(hour: int) -> pd.Timestamp:
    return pd.Timestamp("2026-01-01", tz="UTC") + pd.Timedelta(hours=hour)


_RISING = [(100.0 + 7 * hour, 103.0 + 7 * hour) for hour in range(12)]


class _LateFunding:
    """A sim over venues that may be late, and the backtest of the same venues on time.

    Payments and position events are kept as the database keeps them: a
    payment replaces the one of its symbol and time, an event the one of its
    sequence.
    """

    def __init__(self, timeframe: str, targets: dict[str, dict[pd.Timestamp, float]]) -> None:
        self.now: dict = {}
        self.timeframe = timeframe
        self.targets = targets
        self.venues: dict[str, _PerpetualVenue] = {}
        self.payments: dict[tuple[str, datetime], FinancingCashFlow] = {}
        self.events: dict[int, object] = {}
        self.store = MemoryLiveStateStore()

    def add(self, symbol: str, **venue) -> None:
        self.venues[symbol] = _PerpetualVenue(
            lambda: self.now["now"], timeframe=self.timeframe, **venue
        )

    def strategy(self) -> Strategy:
        return _Targets(self.targets)

    def start(self) -> None:
        self.runner = _funded_sim(
            self.venues,
            lambda: self.now["now"],
            self.store,
            self,
            timeframe=self.timeframe,
            strategy=self.strategy(),
        )
        self.runner._on_position_event = lambda event, sequence: self.events.update(
            {sequence: event}
        )

    def append(self, payment: FinancingCashFlow) -> None:
        self.payments[payment.symbol, payment.ts] = payment

    def poll(self, at: pd.Timestamp, *, funding_down: tuple[str, ...] = ()) -> None:
        for symbol, venue in self.venues.items():
            venue.funding_down = symbol in funding_down
        _poll_at(self.runner, self.now, at.isoformat())

    def poll_and_crash(self, at: pd.Timestamp, *, funding_down: tuple[str, ...] = ()) -> None:
        """Poll, but lose every checkpoint of it: what it wrote elsewhere stays."""
        checkpointed = deepcopy(self.store)
        self.poll(at, funding_down=funding_down)
        self.store = checkpointed
        self.start()

    def backtest(self, *, until: pd.Timestamp):
        self.now["now"] = until.to_pydatetime()
        frames = []
        for symbol, venue in self.venues.items():
            venue.funding_down = False
            bars = venue.fetch_ohlcv(symbol, self.timeframe)
            settlements = venue.fetch_funding_rate_history(symbol, since=0)
            frames.append(
                attach_funding_rate(bars, settlements, timeframe=self.timeframe).assign(
                    symbol=symbol
                )
            )
        data = pd.concat(frames).rename(columns={"ts": "datetime"})
        data = data.set_index(["symbol", "datetime"])
        return Backtest(
            data,
            self.strategy(),
            initial_balance=100_000.0,
            cost_model=_cost_model(),
            data_source="test",
            execution=ExecutionPolicy(max_bar_volume_participation_rate=None),
            primary_subscriptions=primary_subscriptions_for(
                data, self.timeframe, instrument_type="contract_perpetual"
            ),
            instrument_overrides=_instruments(data),
        ).run()

    def assert_books_match(self, expected) -> None:
        """Payments bar by bar, the trades they belong to, and the cash."""
        payments = [self.payments[key] for key in sorted(self.payments)]
        events = [self.events[sequence] for sequence in sorted(self.events)]
        pd.testing.assert_frame_equal(
            _charges(payments, self.timeframe),
            _charges(expected.financing_cash_flows, self.timeframe),
        )
        pd.testing.assert_frame_equal(
            _trades(events, payments),
            _trades(expected.position_events, expected.financing_cash_flows),
        )
        assert self.runner._cash == pytest.approx(expected.final_equity)
        assert self.runner._cash == pytest.approx(
            100_000.0
            + sum(event.realized_pnl or 0.0 for event in events)
            + sum(payment.cash_flow for payment in payments)
        )


def _charges(payments, timeframe: str) -> pd.DataFrame:
    """What each bar's position was charged, however many payments made it up."""
    rows = pd.DataFrame([asdict(payment) for payment in payments])
    rows["ts"] = pd.to_datetime(rows["ts"], utc=True).dt.floor(interval_to_timedelta(timeframe))
    rows["entry_at"] = pd.to_datetime(rows["entry_at"], utc=True)
    keys = ["ts", "symbol", "side", "quantity", "mark_price", "entry_at"]
    return rows.groupby(keys, as_index=False)[["rate", "cash_flow"]].sum()


def _trades(events, payments) -> pd.DataFrame:
    return closed_trades(
        pd.DataFrame([asdict(event) for event in events]),
        pd.DataFrame([asdict(payment) for payment in payments]),
    )


@pytest.mark.parametrize(
    ("before", "after"),
    [(2.0, 0.0), (0.0, 2.0), (2.0, -2.0), (-2.0, 3.0), (1.0, 3.0), (3.0, 1.0)],
    ids=["closed", "opened", "reversed to short", "reversed to long", "added to", "reduced"],
)
@pytest.mark.parametrize(("bars_late", "mark_premium"), [(1, None), (3, None), (3, 5.0)])
def test_a_settlement_after_a_failed_poll_is_charged_on_the_position_it_settled_on(
    before: float, after: float, bars_late: int, mark_premium: float | None
) -> None:
    """The poll at the end of the 02:00 bar fails, the position changes at
    03:00, and a later bar's poll brings the 02:30 settlement."""
    sim = _LateFunding("H1", {"PERP": {_hour(0): before, _hour(2): after, _hour(6): 0.0}})
    sim.add(
        "PERP",
        bars=8,
        settlements={"2026-01-01T02:30Z": 0.01},
        prices=_RISING[:8],
        mark_premium=mark_premium,
    )
    expected = sim.backtest(until=_hour(8))
    sim.start()
    for hour in range(1, 9):
        sim.poll(_hour(hour), funding_down=("PERP",) if 3 <= hour < 3 + bars_late else ())

    # The bar the settlement fell in closed at 117; multiplier 10.
    mark = 117.0 + (mark_premium or 0.0)
    charged = [-0.01 * before * mark * 10.0] if before else []
    assert [item.cash_flow for item in sim.payments.values()] == pytest.approx(charged)
    assert [asdict(item) for item in sim.payments.values()] == [
        asdict(item) for item in expected.financing_cash_flows
    ]
    assert sim.runner._cash == pytest.approx(expected.final_equity)
    if before:
        sim.assert_books_match(expected)


def _random_run(rng: random.Random, bars: int) -> _LateFunding:
    """Two perpetuals with random targets and prices, and up to three
    settlements in one 4h bar, some published bars late."""
    sim = _LateFunding("H4", {})
    for symbol in ("PERP", "ALT"):
        prices = []
        price = 100.0
        for _ in range(bars):
            opened = price * rng.uniform(0.97, 1.03)
            price = opened * rng.uniform(0.97, 1.03)
            prices.append((opened, price))
        settled = [
            _hour(4 * bar) + pd.Timedelta(minutes=minute)
            for bar in range(bars - 1)
            for minute in sorted(rng.sample(range(240), rng.choice([0, 1, 1, 2, 3])))
        ]
        published: dict[str, str] = {}
        latest = _hour(0)
        for at in settled:
            # Settlements are published in order.
            delay = pd.Timedelta(hours=rng.choice([0, 0, 0, 5, 10]))
            latest = min(max(latest, at + delay), _hour(4 * bars))
            published[at.isoformat()] = latest.isoformat()
        sim.add(
            symbol,
            bars=bars,
            settlements={at: rng.uniform(-0.01, 0.01) for at in published},
            published_at=published,
            prices=prices,
            mark_premium=rng.choice([None, 1.0]),
        )
        sim.targets[symbol] = {
            _hour(4 * bar): float(rng.choice([-3, -2, -1, 0, 0, 1, 2, 3]))
            for bar in range(bars - 3)
        }
        sim.targets[symbol][_hour(4 * (bars - 3))] = 0.0
    return sim


@pytest.mark.parametrize("restarts", [False, True], ids=["one process", "restarts and crashes"])
@pytest.mark.parametrize("seed", range(10))
def test_sim_charges_what_a_backtest_does_whatever_polls_fail(seed: int, restarts: bool) -> None:
    """Every poll but the last may fail to read either perpetual's settlements;
    a run may restart after any poll, or crash before any checkpoint of one."""
    rng = random.Random(seed)
    bars = 40
    sim = _random_run(rng, bars)
    expected = sim.backtest(until=_hour(4 * bars))
    sim.start()

    def down(bar: int) -> tuple[str, ...]:
        return tuple(symbol for symbol in sim.venues if bar < bars and rng.random() < 0.4)

    for bar in range(1, bars + 1):
        while restarts and rng.random() < 0.3:
            sim.poll_and_crash(_hour(4 * bar), funding_down=down(bar))
        sim.poll(_hour(4 * bar), funding_down=down(bar))
        if restarts and rng.random() < 0.3:
            sim.start()

    sim.assert_books_match(expected)


def test_settlements_in_a_gap_read_one_at_a_time_are_each_kept() -> None:
    """The 03:00 and 04:00 bars are missing, so the 05:00 bar is charged for
    the settlements in them and its own at 05:00, each read a bar apart."""
    sim = _LateFunding("H1", {"PERP": {_hour(0): 2.0, _hour(5): -1.0, _hour(8): 0.0}})
    sim.add(
        "PERP",
        bars=10,
        settlements={
            "2026-01-01T03:30Z": 0.01,
            "2026-01-01T04:30Z": 0.02,
            "2026-01-01T05:00Z": 0.04,
        },
        published_at={
            "2026-01-01T04:30Z": "2026-01-01T06:30Z",
            "2026-01-01T05:00Z": "2026-01-01T07:30Z",
        },
        prices=_RISING[:10],
        missing=(3, 4),
    )
    expected = sim.backtest(until=_hour(10))
    sim.start()
    for hour in (1, 2, 3, 6, 7, 8, 9, 10):
        sim.poll(_hour(hour))

    # The 05:00 bar closed at 138; multiplier 10.
    assert [item.cash_flow for item in sim.payments.values()] == pytest.approx(
        [-rate * 2.0 * 138.0 * 10.0 for rate in (0.01, 0.02, 0.04)]
    )
    assert [pd.Timestamp(item.ts) - _hour(5) for item in sim.payments.values()] == [
        pd.Timedelta(microseconds=count) for count in range(3)
    ]
    sim.assert_books_match(expected)


def test_a_bar_decided_again_keeps_count_of_its_payments() -> None:
    """The 04:00 bar pays its 05:00 settlement, is decided again when the other
    symbol's bar arrives, and then its 07:00 settlement is published."""
    sim = _LateFunding("H4", {"PERP": {_hour(0): 2.0, _hour(12): 0.0}, "ALT": {_hour(0): 1.0}})
    sim.add(
        "PERP",
        bars=6,
        settlements={"2026-01-01T05:00Z": 0.01, "2026-01-01T07:00Z": 0.02},
        published_at={"2026-01-01T07:00Z": "2026-01-01T09:00Z"},
        prices=_RISING[:6],
    )
    sim.add("ALT", bars=6, settlements={"2026-01-01T05:00Z": 0.01}, prices=_RISING[:6])
    sim.targets["ALT"][_hour(12)] = 0.0
    expected = sim.backtest(until=_hour(24))
    sim.start()
    sim.poll(_hour(4))
    sim.venues["ALT"].withheld_from = _hour(4)
    sim.poll(_hour(8))
    sim.poll(_hour(8) + sim.runner.COHORT_HOLD)
    assert [key[0] for key in sim.payments] == ["PERP"]
    sim.venues["ALT"].withheld_from = None
    sim.poll(_hour(8) + 2 * sim.runner.COHORT_HOLD)
    assert [key[0] for key in sim.payments] == ["PERP", "ALT"]
    for hour in (12, 16, 20, 24):
        sim.poll(_hour(hour))

    assert len(sim.payments) == 3
    sim.assert_books_match(expected)


@pytest.mark.parametrize("after", [0.0, -2.0], ids=["closed", "reversed"])
def test_a_late_payment_made_again_after_a_crash_replaces_its_first_copy(after: float) -> None:
    """The 01:30 settlement is read two bars late, by when the position it is
    charged on is gone, and its payment reaches the database but not the
    checkpoint."""
    sim = _LateFunding("H1", {"PERP": {_hour(0): 2.0, _hour(1): after, _hour(5): 0.0}})
    sim.add("PERP", bars=8, settlements={"2026-01-01T01:30Z": 0.01}, prices=_RISING[:8])
    expected = sim.backtest(until=_hour(8))
    sim.start()
    sim.poll(_hour(1))
    for hour in (2, 3):
        sim.poll(_hour(hour), funding_down=("PERP",))
    sim.poll_and_crash(_hour(4))
    assert len(sim.payments) == 1
    for hour in range(4, 9):
        sim.poll(_hour(hour))

    assert len(sim.payments) == 1
    sim.assert_books_match(expected)


@pytest.mark.parametrize("mark", [0.0, -1.0, float("inf")])
def test_a_bar_without_a_usable_funding_mark_is_refused_before_it_fills(mark: float) -> None:
    """The 02:00 bar reverses the position and a settlement falls in it. Tried
    twice with a bad mark, it leaves the book as it was; corrected, it fills once."""
    sim = _LateFunding("H1", {"PERP": {_hour(0): 2.0, _hour(1): -1.0, _hour(5): 0.0}})
    sim.add(
        "PERP",
        bars=8,
        settlements={"2026-01-01T01:30Z": 0.01, "2026-01-01T02:30Z": 0.02},
        prices=_RISING[:8],
        mark_premium=1.0,
    )
    expected = sim.backtest(until=_hour(8))
    sim.start()
    for hour in (1, 2):
        sim.poll(_hour(hour))

    def book():
        runner = sim.runner
        return deepcopy(
            (runner._cash, runner._positions, runner._pending_decision, sim.events, sim.payments)
        )

    before = book()
    sim.venues["PERP"].bad_marks = {2: mark}
    for _ in range(2):
        with pytest.raises(ValueError, match=r"PERP.*finite"):
            sim.poll(_hour(3))
        assert book() == before
    sim.venues["PERP"].bad_marks = {}
    sim.start()
    for hour in range(3, 9):
        sim.poll(_hour(hour))

    sim.assert_books_match(expected)


def test_a_sim_that_cannot_read_funding_keeps_a_bounded_number_of_bars(monkeypatch) -> None:
    """Three bars are kept, so of the settlements missed over six, the ones in
    the last three are charged once the history answers."""
    monkeypatch.setattr("librae.live.engine.MAX_FUNDING_BARS", 3)
    sim = _LateFunding("H1", {"PERP": {_hour(0): 2.0}})
    sim.add(
        "PERP",
        bars=8,
        settlements={f"2026-01-01T{hour:02d}:30Z": 0.01 for hour in range(1, 7)},
    )
    sim.now["now"] = _hour(0).to_pydatetime()
    sim.start()
    sim.poll(_hour(1))
    for hour in range(2, 8):
        sim.poll(_hour(hour), funding_down=("PERP",))
        assert len(sim.runner._funding_bars["PERP"]) <= 3
    # The bound is checkpointed: a restart does not bring the rest back.
    sim.start()
    sim.poll(_hour(8))

    assert [pd.Timestamp(item.ts) for item in sim.payments.values()] == [
        _hour(4),
        _hour(5),
        _hour(6),
    ]


def test_giving_up_unread_funding_alerts_once_per_outage(monkeypatch) -> None:
    """Three outages, each longer than the three bars kept. The account is flat
    through the first, which gives up nothing, and long through the others."""
    monkeypatch.setattr("librae.live.engine.MAX_FUNDING_BARS", 3)
    sim = _LateFunding("H1", {"PERP": {_hour(7): 2.0}})
    sim.add(
        "PERP",
        bars=24,
        settlements={
            (_hour(hour) + pd.Timedelta(minutes=30)).isoformat(): 0.01 for hour in range(24)
        },
    )
    sim.now["now"] = _hour(0).to_pydatetime()
    sim.start()
    alerts = capture_alerts(sim.runner)
    answers = (1, 8, 9, 16, 23, 24)
    for hour in range(1, 25):
        sim.poll(_hour(hour), funding_down=() if hour in answers else ("PERP",))

    assert [(item["kind"], item["symbol"], item["resolved"]) for item in alerts] == [
        ("funding_uncharged", "PERP", False),
        ("funding_uncharged", "PERP", True),
    ] * 2
    # Each of the two gave up the settlements of three held bars.
    charged = {pd.Timestamp(item.ts) for item in sim.payments.values()}
    assert {hour for hour in range(8, 24) if _hour(hour) not in charged} == {9, 10, 11, 16, 17, 18}


def test_a_checkpoint_without_funding_bars_warns_and_goes_on(caplog) -> None:
    """One an earlier version wrote: what its bars held is not known."""
    sim = _LateFunding("H1", {"PERP": {_hour(0): 2.0}})
    sim.add("PERP", bars=5, settlements={"2026-01-01T01:30Z": 0.01})
    sim.now["now"] = _hour(0).to_pydatetime()
    sim.start()
    sim.poll(_hour(1))
    sim.poll(_hour(2), funding_down=("PERP",))
    [state] = sim.store._states.values()
    state.funding_bars = {}
    sim.start()
    sim.poll(_hour(3))

    assert caplog.text.count("has no record of what its bars before the restart held") == 1
    assert [pd.Timestamp(item.ts) for item in sim.payments.values()] == [_hour(2)]
