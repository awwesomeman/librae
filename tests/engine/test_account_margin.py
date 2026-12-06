"""Account-level margin: admission on available margin, margin calls, bankruptcy.

A run is one account whose positions share one margin pool. These tests pin
the account-level rules end to end through the backtest and simulation
runtimes; see docs/decisions/2026-12-05-account-level-margin.md.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
from librae.backtest.engine import Backtest
from librae.core.cost_model import CostModel
from librae.core.run_config import AccountConfig, ExecutionPolicy, RunConfig
from librae.core.strategy import Context, OrderIntent, PortfolioWeights, Strategy

from tests.conftest import declare_instruments
from tests.engine.live_factories import _test_cfg
from tests.margin_terms import BTC_BRACKETS, bracket, margin_of, rate_margin

INITIAL_RATE = 0.075
# TAIFEX's maintenance-to-initial proportion (538,000 / 701,000).
MAINTENANCE_RATE = INITIAL_RATE * 538_000 / 701_000
MULTIPLIER = 200.0
BALANCE = 1_500_000.0


def _tx_margin(
    maintenance: float = MAINTENANCE_RATE, *, initial: float = INITIAL_RATE
) -> dict[str, object]:
    """A TX-like contract's margin, declared as rates of mark notional."""
    return {"basis": "rate", "initial": initial, "maintenance": maintenance}


TXF_ROUTE = {
    "instrument_type": "contract_monthly",
    "contract_month": "202612",
    "currency": "TWD",
    "calendar_id": "24/7",
    "quantity_step": 1.0,
    "min_quantity": 1.0,
    "margin": _tx_margin(),
}
# A 5x perpetual: initial rate 0.2, maintenance 0.004.
_PERP_MARGIN = {"basis": "rate", "initial": 0.2, "maintenance": 0.004}


def _tx_costs(*, commission_per_contract: float = 0.0, tax_rate: float = 0.0) -> CostModel:
    return CostModel(
        multiplier=MULTIPLIER,
        commission_rate=0.0,
        min_commission=0.0,
        commission_per_contract=commission_per_contract,
        slippage_ticks=0.0,
        tick_size=1.0,
        tax_rate=tax_rate,
    )


def _frame(
    bars: list[tuple[float, float, float, float]] | list[float],
    *,
    symbol: str = "TXF",
    volume: float | list[float] = 1_000_000.0,
    freq: str = "D",
) -> pd.DataFrame:
    """Bars as (open, high, low, close), or closes with open = high = low = close."""
    rows = [bar if isinstance(bar, tuple) else (bar, bar, bar, bar) for bar in bars]
    timestamps = pd.date_range("2026-01-01", periods=len(rows), freq=freq, tz="UTC")
    data = pd.DataFrame(rows, columns=["open", "high", "low", "close"])
    data["volume"] = volume
    data.index = pd.MultiIndex.from_arrays(
        [[symbol] * len(rows), timestamps], names=["symbol", "datetime"]
    )
    return data


def _backtest(
    data: pd.DataFrame,
    strategy: Strategy,
    cost_model: CostModel,
    *,
    balance: float = BALANCE,
    execution: ExecutionPolicy | None = None,
    margin: dict[str, object] | None = None,
) -> Backtest:
    route = TXF_ROUTE if margin is None else {**TXF_ROUTE, "margin": margin}
    return Backtest(
        data,
        strategy,
        cost_model=cost_model,
        currency="TWD",
        initial_balance=balance,
        instrument_overrides={"TXF": route},
        execution=execution,
    )


class _Script(Strategy):
    """Return the intents scripted for each decision index."""

    def __init__(self, script: dict[int, list[OrderIntent]]) -> None:
        self.script = script
        self.contexts: list[Context] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        self.contexts.append(ctx)
        return list(self.script.get(ctx.period_index, []))


def _long(quantity: float, symbol: str = "TXF", **kwargs) -> OrderIntent:
    return OrderIntent(action="long", symbol=symbol, quantity=quantity, **kwargs)


def _events(result, event_type: str) -> list:
    return [event for event in result.runtime_events if event.event_type == event_type]


def _skip_reasons(result) -> list[tuple[pd.Timestamp, str | None, str]]:
    reasons = []
    for event in result.runtime_events:
        if event.event_type != "decision_skipped":
            continue
        for detail in [event.detail, *event.detail.get("related_events", [])]:
            reasons.append((pd.Timestamp(event.ts), event.symbol, str(detail.get("reason"))))
    return reasons


def _liquidations(result) -> list[tuple[pd.Timestamp, str, str, float, float]]:
    return [
        (pd.Timestamp(event.ts), event.symbol, event.event_type, event.fill_quantity, event.price)
        for event in result.position_events
        if event.reason == "liquidation"
    ]


def _equity(result) -> dict[pd.Timestamp, float]:
    return {pd.Timestamp(point.ts): point.equity for point in result.account.equity_curve}


# ---------------------------------------------------------------------------
# Admission
# ---------------------------------------------------------------------------


def test_scale_in_beyond_available_margin_is_refused() -> None:
    """Three TX-like contracts at 20,000, then two more at 19,000 while equity
    (900,000) is below the 1,425,000 initial margin five need."""
    closes = [20_000.0, 20_000.0, 19_000.0, 19_000.0, 19_000.0]
    strategy = _Script({0: [_long(3)], 2: [_long(2)]})
    result = _backtest(_frame(closes), strategy, _tx_costs(), margin=_tx_margin(0.0)).run()

    assert [event.event_type for event in result.position_events] == ["open", "close"]
    timestamps = sorted(_equity(result))
    assert (timestamps[3], "TXF", "insufficient_margin") in _skip_reasons(result)
    # The strategy saw what admission allows: equity less three contracts' initial margin.
    account = strategy.contexts[2].account
    assert account.equity == pytest.approx(900_000.0)
    assert account.available_margin == pytest.approx(900_000.0 - 3 * 19_000.0 * 15.0)


def test_grouped_entries_are_admitted_on_available_margin_after_their_exit_legs() -> None:
    """An unrealized loss leaves less available margin than cash: a group whose
    entries fit in cash but not in available margin fails whole, and one whose
    exit leg releases the margin its entry needs succeeds."""
    symbols = ["AAA", "BBB", "CCC", "DDD"]
    costs = {
        symbol: {
            "multiplier": 1.0,
            "commission_rate": 0.0,
            "slippage_ticks": 0.0,
        }
        for symbol in symbols
    }
    config = _test_cfg(
        symbols=symbols,
        mode="backtest",
        account=AccountConfig(currency="USDT", initial_cash=1_000.0),
        instrument_overrides={
            symbol: {
                "instrument_type": "contract_perpetual",
                "currency": "USDT",
                "margin": {"basis": "rate", "initial": 0.1, "maintenance": 0.0},
            }
            for symbol in symbols
        },
        symbol_cost_overrides=costs,
    )
    timestamps = pd.date_range("2026-01-01", periods=6, freq="h", tz="UTC")
    # AAA falls from 100 to 95 after the entry; BBB and CCC stay at 100.
    prices = {
        "AAA": [100.0, 100.0, 95.0, 95.0, 95.0, 95.0],
        **{symbol: [100.0] * 6 for symbol in ("BBB", "CCC", "DDD")},
    }
    rows = []
    for symbol in symbols:
        for ts, price in zip(timestamps, prices[symbol], strict=True):
            rows.append(
                {
                    "symbol": symbol,
                    "datetime": ts,
                    "open": price,
                    "high": price,
                    "low": price,
                    "close": price,
                    "volume": 1e6,
                    "funding_rate": 0.0,
                    "funding_settled_at": ts,
                }
            )
    data = pd.DataFrame(rows).set_index(["symbol", "datetime"]).sort_index()
    script = {
        0: [OrderIntent(action="long", symbol="AAA", quantity=60.0)],
        # Cash, 1,000, covers the pair's 400 of initial margin; AAA's loss of 300 leaves
        # equity 700 against AAA's 570, so 130 available.
        2: [
            OrderIntent(action="long", symbol="BBB", quantity=20.0, group_id="pair"),
            OrderIntent(action="long", symbol="CCC", quantity=20.0, group_id="pair"),
        ],
        # Closing AAA releases its 570; DDD alone needs 200.
        3: [
            OrderIntent(action="close", symbol="AAA", group_id="rotation"),
            OrderIntent(action="long", symbol="DDD", quantity=20.0, group_id="rotation"),
        ],
    }
    result = Backtest(data, _Script(script), config=config).run()

    opens = [
        (pd.Timestamp(e.ts), e.symbol) for e in result.position_events if e.event_type == "open"
    ]
    assert opens == [(timestamps[1], "AAA"), (timestamps[4], "DDD")]
    [failed] = [
        event
        for event in result.runtime_events
        if event.event_type == "decision_skipped"
        and event.detail.get("reason") == "group_unfillable"
    ]
    assert failed.detail["group_id"] == "pair"
    assert failed.detail["failed_reasons"] == ["insufficient_margin"]


def test_a_spot_long_is_fully_paid_and_has_no_rate_to_lower() -> None:
    """A spot long requires its whole value whatever short-sale terms the symbol
    has, and a cost override may not set a rate: a margin loan would need an
    interest charge on the borrowed amount, which is not modelled."""
    data = _frame([100.0] * 5, symbol="SPOT")
    strategy = _Script({0: [_long(15.0, symbol="SPOT")]})
    result = Backtest(
        data,
        strategy,
        cost_model=CostModel.zero(),
        currency="USD",
        initial_balance=1_000.0,
        instrument_overrides=declare_instruments(
            data, margin={"basis": "rate", "initial": 0.5, "maintenance": 0.3}
        ),
    ).run()

    assert result.position_events == []
    assert ("SPOT", "insufficient_margin") in [
        (symbol, reason) for _ts, symbol, reason in _skip_reasons(result)
    ]
    with pytest.raises(ValueError, match="margin is not a cost"):
        _test_cfg(
            symbols=["SPOT"],
            mode="backtest",
            instrument_overrides={"SPOT": {"instrument_type": "spot", "currency": "USDT"}},
            symbol_cost_overrides={"SPOT": {"multiplier": 1.0, "long_margin_rate": 0.5}},
        )


# ---------------------------------------------------------------------------
# Margin call
# ---------------------------------------------------------------------------

SLIDE = [
    20_000.0,
    20_000.0,
    19_000.0,
    19_000.0,
    18_500.0,
    18_500.0,
    17_500.0,
    17_500.0,
    16_500.0,
    16_500.0,
    16_000.0,
    16_000.0,
]


def test_a_slide_queues_a_call_that_restores_initial_margin_after_exit_costs() -> None:
    """The scale-in run sliding to 16,000: the first equity point below
    maintenance queues the smallest reduction that brings initial margin back
    under equity after its exit costs, and the next open fills it."""
    costs = _tx_costs(commission_per_contract=50.0, tax_rate=0.00002)
    result = _backtest(_frame(SLIDE), _Script({0: [_long(3)], 2: [_long(2)]}), costs).run()
    timestamps = sorted(_equity(result))
    equity = _equity(result)

    calls = _events(result, "margin_call")
    assert calls, "a margin call is queued"
    first = calls[0]
    # 18,500 is the first close at which three contracts' equity is below maintenance.
    assert pd.Timestamp(first.ts) == timestamps[4]
    for ts, close in zip(timestamps[1:4], SLIDE[1:4], strict=True):
        assert equity[ts] >= 3 * close * MULTIPLIER * MAINTENANCE_RATE
    assert first.detail["equity"] == pytest.approx(equity[timestamps[4]])
    assert first.detail["maintenance_margin"] == pytest.approx(
        3 * 18_500.0 * MULTIPLIER * MAINTENANCE_RATE
    )
    assert first.detail["initial_margin"] == pytest.approx(3 * 18_500.0 * MULTIPLIER * INITIAL_RATE)
    assert first.detail["reductions"] == [{"symbol": "TXF", "quantity": 1.0}]
    assert first.detail["bankrupt"] is False

    # One contract is the smallest reduction: the next open fills it, and the
    # two left need no more initial margin than the equity its costs leave.
    assert _liquidations(result)[0] == (timestamps[5], "TXF", "reduce", 1.0, 18_500.0)
    exit_costs = costs.total_cost(18_500.0, 1.0)
    assert equity[timestamps[5]] == pytest.approx(equity[timestamps[4]] - exit_costs)
    assert equity[timestamps[5]] >= 2 * 18_500.0 * MULTIPLIER * INITIAL_RATE
    assert equity[timestamps[5]] < 3 * 18_500.0 * MULTIPLIER * INITIAL_RATE
    # Every reduction fills on the bar after the call that queued it, and the
    # account never reaches zero.
    call_bars = [timestamps.index(pd.Timestamp(call.ts)) for call in calls]
    fill_bars = sorted({timestamps.index(fill[0]) for fill in _liquidations(result)})
    assert fill_bars == [index + 1 for index in call_bars]
    assert min(equity.values()) > 0


def test_a_gap_below_zero_ends_in_a_bankrupt_account_that_is_reported_and_stored() -> None:
    """A gap from 20,000 to 12,000 takes three contracts' equity to -3,300,000:
    the account is closed out and halted, and its report says so."""
    from librae.db.timescale_reader import load_backtest_output
    from librae.db.timescale_writer import write_strategy_performance

    closes = [20_000.0, 20_000.0, 20_000.0, 12_000.0, 12_000.0, 12_000.0]
    strategy = _Script({0: [_long(3)], 3: [_long(1)], 4: [_long(1)]})
    backtest = _backtest(_frame(closes), strategy, _tx_costs(), margin=_tx_margin(0.0))
    result = backtest.run()
    output = backtest.build_output()
    timestamps = sorted(_equity(result))

    metrics = output.metrics
    assert metrics.bankrupt is True
    assert metrics.total_return == pytest.approx(-3_300_000.0 / BALANCE - 1.0)
    assert metrics.max_drawdown == pytest.approx(-3_300_000.0 / BALANCE - 1.0)
    assert metrics.total_return < -1.0
    # The period statistics stop at the last positive point.
    assert metrics.mean_period_return == pytest.approx(0.0)
    # Every position is closed at the next open and the account trades no more.
    assert _liquidations(result) == [(timestamps[4], "TXF", "close", 3.0, 12_000.0)]
    assert [event.event_type for event in result.position_events] == ["open", "close"]
    [call] = _events(result, "margin_call")
    assert pd.Timestamp(call.ts) == timestamps[3]
    assert call.detail["bankrupt"] is True

    cursor = MagicMock()
    account = output.account
    write_strategy_performance(
        output.run_metadata.run_id,
        account.account_id,
        account.currency,
        account.initial_cash,
        account.final_equity,
        account.net_pnl,
        metrics,
        cur=cursor,
    )
    sql, values = cursor.execute.call_args.args
    columns = [name.strip() for name in sql.split("(", 1)[1].split(")", 1)[0].split(",")]
    stored = dict(zip(columns, values, strict=True))
    assert stored["bankrupt"] is True
    stored_row = pd.DataFrame([stored])
    curve = pd.DataFrame([asdict(point) for point in account.equity_curve]).rename(
        columns={"ts": "_time"}
    )
    with (
        patch("librae.db.timescale_reader.get_run", return_value=output.run_metadata),
        patch("librae.db.timescale_reader.load_performance", return_value=stored_row),
        patch("librae.db.timescale_reader.load_equity_curve", return_value=curve),
        patch("librae.db.timescale_reader.load_position_events", return_value=pd.DataFrame()),
        patch("librae.db.timescale_reader.load_financing_cash_flows", return_value=pd.DataFrame()),
    ):
        loaded = load_backtest_output(output.run_metadata.run_id)
    assert loaded.metrics == metrics
    assert loaded.metrics.bankrupt is True


def test_maintenance_alone_does_not_liquidate_a_position_the_account_can_carry() -> None:
    """With maintenance set and ample available margin, a 3% adverse move leaves one
    contract open: no position has a liquidation level of its own."""
    bars = [
        20_000.0,
        20_000.0,
        (20_000.0, 20_000.0, 19_400.0, 19_600.0),
        19_600.0,
        19_600.0,
    ]
    result = _backtest(
        _frame(bars), _Script({0: [_long(1)]}), _tx_costs(), margin=_tx_margin(0.05)
    ).run()

    assert _liquidations(result) == []
    assert _events(result, "margin_call") == []
    assert [(event.event_type, event.reason) for event in result.position_events] == [
        ("open", ""),
        ("close", "force_close"),
    ]


def test_a_gap_through_the_call_fills_at_the_open_with_no_margin_refunded() -> None:
    """The reduction a call queued at 18,500 fills at a gap open of 18,000:
    equity falls by the whole book's loss to the fill price and the exit costs,
    and nothing else comes back."""
    bars = [20_000.0, 20_000.0, 19_000.0, 18_500.0, 18_000.0, 18_000.0]
    costs = _tx_costs(commission_per_contract=50.0, tax_rate=0.00002)
    result = _backtest(_frame(bars), _Script({0: [_long(3)]}), costs).run()
    timestamps = sorted(_equity(result))
    equity = _equity(result)

    assert _liquidations(result)[:1] == [(timestamps[4], "TXF", "reduce", 1.0, 18_000.0)]
    assert [pd.Timestamp(call.ts) for call in _events(result, "margin_call")][:1] == [timestamps[3]]
    loss = 3 * (18_500.0 - 18_000.0) * MULTIPLIER
    assert equity[timestamps[4]] == pytest.approx(
        equity[timestamps[3]] - loss - costs.total_cost(18_000.0, 1.0)
    )


def test_a_perpetual_at_five_times_leverage_is_reduced_once_equity_falls_below_maintenance() -> (
    None
):
    """Funding drains a 5x long whose price never moves: no level of its own is
    ever crossed, but the account's equity falls below maintenance margin, and
    the call cuts it to what the equity left can carry."""
    timestamps = pd.date_range("2026-01-01", periods=9, freq="h", tz="UTC")
    # 400 x 100 at 0.2 initial margin leaves 2,000 of 10,000 available; each
    # settlement charges the long 2,470, so four leave 120 of equity against
    # 160 of maintenance (0.004 of 40,000).
    rates = [np.nan, np.nan, 0.06175, 0.06175, 0.06175, 0.06175, np.nan, np.nan, np.nan]
    data = pd.DataFrame(
        {
            "open": 100.0,
            "high": 100.0,
            "low": 100.0,
            "close": 100.0,
            "volume": 1e6,
            "funding_rate": rates,
        },
        index=pd.MultiIndex.from_arrays([["PERP"] * 9, timestamps], names=["symbol", "datetime"]),
    )
    data["funding_settled_at"] = timestamps.where(data["funding_rate"].notna().to_numpy())
    result = Backtest(
        data,
        _Script({0: [_long(400.0, symbol="PERP")]}),
        cost_model=CostModel.zero(),
        currency="USDT",
        initial_balance=10_000.0,
        instrument_overrides=declare_instruments(
            data, currency="USDT", instrument_type="contract_perpetual", margin=_PERP_MARGIN
        ),
    ).run()

    # Six units need 120 of initial margin, the equity left.
    assert _liquidations(result) == [(timestamps[6], "PERP", "reduce", pytest.approx(394.0), 100.0)]
    [call] = _events(result, "margin_call")
    assert pd.Timestamp(call.ts) == timestamps[5]
    assert call.detail["equity"] == pytest.approx(120.0)
    assert call.detail["maintenance_margin"] == pytest.approx(160.0)


def _perpetual_frame(closes: list[float]) -> pd.DataFrame:
    timestamps = pd.date_range("2026-01-01", periods=len(closes), freq="h", tz="UTC")
    return pd.DataFrame(
        {
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": 1e6,
            "funding_rate": 0.0,
            "funding_settled_at": timestamps,
        },
        index=pd.MultiIndex.from_arrays(
            [["PERP"] * len(closes), timestamps], names=["symbol", "datetime"]
        ),
    )


def test_a_five_times_btc_long_is_called_where_its_bracket_maintenance_says() -> None:
    """2 BTC bought at 100,000 at 5x on 160,000, then 6 more: the add takes the
    position from the second bracket into the one whose maintenance is 1% less
    1,300 (800,000 of notional). At 85,000 equity (40,000) covers it (5,500),
    though the 10% of the bracket 5x reaches (68,000) would call; at 80,500
    equity (4,000) falls below it (5,140), though the first bracket's 0.4%
    (2,576) would not. The call cuts the long to what 4,000 margins at 5x."""
    closes = [100_000.0] * 3 + [85_000.0] * 2 + [80_500.0] * 3
    data = _perpetual_frame(closes)
    timestamps = data.index.get_level_values("datetime").unique()
    result = Backtest(
        data,
        _Script({0: [_long(2.0, symbol="PERP")], 1: [_long(6.0, symbol="PERP")]}),
        cost_model=CostModel.zero(),
        currency="USDT",
        initial_balance=160_000.0,
        instrument_overrides={
            "PERP": {
                "instrument_type": "contract_perpetual",
                "currency": "USDT",
                "margin": BTC_BRACKETS,
                "leverage": 5,
            }
        },
    ).run()

    fills = [(event.event_type, event.fill_quantity) for event in result.position_events]
    assert fills[:2] == [("open", 2.0), ("add", 6.0)]
    [call] = _events(result, "margin_call")
    assert pd.Timestamp(call.ts) == timestamps[5]
    assert call.detail["equity"] == pytest.approx(4_000.0)
    assert call.detail["maintenance_margin"] == pytest.approx(8 * 80_500.0 * 0.01 - 1_300.0)
    remaining = 4_000.0 / (0.2 * 80_500.0)
    assert _liquidations(result) == [
        (timestamps[6], "PERP", "reduce", pytest.approx(8.0 - remaining), 80_500.0)
    ]


# 10x up to 1,000 of notional; past it maintenance is 50% less 450, more than
# a 10x position's initial margin once its notional passes 1,125.
_PAST_CAP_BRACKETS = {
    "basis": "rate",
    "brackets": [bracket(1_000, 10, 0.05, 0), bracket(1e9, 2, 0.5, 450)],
}


def _past_cap_run(perp_closes: list[float], script: dict, balance: float):
    """A 10x PERP on _PAST_CAP_BRACKETS beside a fully paid SPOT at 10."""
    prices = {"PERP": perp_closes, "SPOT": [10.0] * len(perp_closes)}
    config = _test_cfg(
        symbols=list(prices),
        mode="backtest",
        account=AccountConfig(currency="USDT", initial_cash=balance),
        instrument_overrides={
            "PERP": {
                "instrument_type": "contract_perpetual",
                "currency": "USDT",
                "margin": _PAST_CAP_BRACKETS,
                "leverage": 10,
            },
            "SPOT": {"instrument_type": "spot", "currency": "USDT"},
        },
        symbol_cost_overrides={"PERP": _ZERO_COSTS, "SPOT": _ZERO_COSTS},
    )
    strategy = _Script(script)
    result = Backtest(_crypto_panel(prices, {"PERP"}), strategy, config=config).run()
    return result, strategy, sorted(_equity(result))


def test_an_account_below_its_bracket_maintenance_opens_nothing_and_is_restored_to_it() -> None:
    """A 10x short of 10 at 100 on 12,000 whose price gaps from 600 to 1,000:
    10,000 of notional needs 4,550 of maintenance against 1,000 of initial
    margin, and equity is 3,000. The SPOT buy decided at 600 fills at that open
    and is refused, though equity covers initial margin; the close calls the
    account, and the cut leaves what 3,000 maintains (6,900 of notional), after
    which the account is out of call."""
    result, _strategy, timestamps = _past_cap_run(
        [100.0, 100.0, 600.0, 1_000.0, 1_000.0, 1_000.0, 1_000.0],
        {
            0: [OrderIntent(action="short", symbol="PERP", quantity=10.0)],
            2: [_long(1.0, symbol="SPOT")],
        },
        12_000.0,
    )

    assert (timestamps[3], "SPOT", "insufficient_margin") in _skip_reasons(result)
    assert not [event for event in result.position_events if event.symbol == "SPOT"]
    [call] = _events(result, "margin_call")
    assert pd.Timestamp(call.ts) == timestamps[3]
    assert call.detail["equity"] == pytest.approx(3_000.0)
    assert call.detail["initial_margin"] == pytest.approx(1_000.0)
    assert call.detail["maintenance_margin"] == pytest.approx(4_550.0)
    assert _liquidations(result) == [
        (timestamps[4], "PERP", "reduce", pytest.approx(10.0 - 6.9), 1_000.0)
    ]


def test_margin_a_position_past_its_cap_needs_is_not_available_to_an_entry() -> None:
    """The same short at 1,000 on 14,000: equity 5,000 covers its 4,550 of
    maintenance, so the strategy sees 450 available, not the 4,000 equity
    leaves over initial margin. An add to the short is past its cap and
    refused; an unsized SPOT buy takes the 450 and, at unchanged prices, does
    not call the account."""
    result, strategy, timestamps = _past_cap_run(
        [100.0, 100.0, 1_000.0, 1_000.0, 1_000.0, 1_000.0],
        {
            0: [OrderIntent(action="short", symbol="PERP", quantity=10.0)],
            2: [
                OrderIntent(action="short", symbol="PERP", quantity=1.0),
                OrderIntent(action="long", symbol="SPOT"),
            ],
        },
        14_000.0,
    )

    [decided] = [ctx for ctx in strategy.contexts if ctx.period_index == 2]
    assert decided.account.available_margin == pytest.approx(450.0)
    assert (timestamps[3], "PERP", "margin_bracket_exceeded") in _skip_reasons(result)
    [bought] = [event for event in result.position_events if event.symbol == "SPOT"][:1]
    assert (bought.event_type, bought.fill_quantity) == ("open", pytest.approx(45.0))
    assert _events(result, "margin_call") == []


def test_a_position_grown_past_its_cap_is_cut_to_what_its_bracket_maintenance_allows() -> None:
    """A 10x short of 10 at 100 (1,000, the first bracket's cap) whose price
    reaches 1,000: 10,000 of notional needs 4,550 of maintenance under the
    second bracket (50% less 450), more than its 1,000 of initial margin. With
    3,000 of equity the account is called although equity covers initial
    margin, and the cut leaves what 3,000 maintains: 6,900 of notional."""
    from librae.core.margin import MarginSpec, evaluate_margin
    from librae.core.strategy import PositionState

    spec = MarginSpec.declared(
        {"basis": "rate", "brackets": [bracket(1_000, 10, 0.05, 0), bracket(1e9, 2, 0.5, 450)]}
    )
    position = PositionState(
        symbol="PERP",
        side="short",
        entry_price=100.0,
        quantity=10.0,
        entry_at=datetime(2026, 1, 1, tzinfo=UTC),
        periods_held=1,
        entry_commission=0.0,
        entry_slippage=0.0,
        entry_tax=0.0,
        total_entry_cost=1_000.0,
    )
    evaluation = evaluate_margin(
        12_000.0,
        {"PERP": position},
        prices={"PERP": 1_000.0},
        get_cost_model=lambda _symbol: CostModel.zero(),
        is_spot=lambda _symbol: False,
        get_margin=margin_of(spec),
        at=datetime(2026, 1, 1, tzinfo=UTC),
        round_up_quantity=lambda _symbol, value: value,
        in_margin_call=False,
    )

    assert evaluation.account.equity == pytest.approx(3_000.0)
    assert evaluation.account.initial_margin == pytest.approx(1_000.0)
    assert evaluation.account.maintenance_margin == pytest.approx(4_550.0)
    assert evaluation.in_margin_call
    assert evaluation.reductions == {"PERP": pytest.approx(10.0 - 6.9)}


def test_a_call_stops_cutting_where_lower_brackets_would_cost_more_than_they_release() -> None:
    """Two 10x longs of 10 at 1,000, both past their 1,000 cap, on 4,595 of
    equity against 9,002 of maintenance; exits cost 1% while the first
    bracket keeps only 0.1%. Cutting A to its cap restores maintenance, but
    closing it whole would cost more than its last bracket releases and fall
    6 short: the call cuts A by the 8.99 that suffices, not all of it and some
    of B."""
    from librae.core.margin import MarginSpec, evaluate_margin
    from librae.core.strategy import PositionState

    spec = MarginSpec.declared(
        {"basis": "rate", "brackets": [bracket(1_000, 10, 0.001, 0), bracket(1e9, 2, 0.5, 499)]}
    )
    costs = CostModel(
        multiplier=1.0,
        commission_rate=0.01,
        min_commission=0.0,
        slippage_ticks=0.0,
        tick_size=0.01,
        tax_rate=0.0,
    )

    def long(symbol: str, entry: float) -> PositionState:
        return PositionState(
            symbol=symbol,
            side="long",
            entry_price=entry,
            quantity=10.0,
            entry_at=datetime(2026, 1, 1, tzinfo=UTC),
            periods_held=1,
            entry_commission=0.0,
            entry_slippage=0.0,
            entry_tax=0.0,
            total_entry_cost=10.0 * entry,
        )

    # A has lost 1,000 and B gained it, so equity is the 4,595 of cash and A
    # is cut first.
    evaluation = evaluate_margin(
        4_595.0,
        {"A": long("A", 1_100.0), "B": long("B", 900.0)},
        prices={"A": 1_000.0, "B": 1_000.0},
        get_cost_model=lambda _symbol: costs,
        is_spot=lambda _symbol: False,
        get_margin=margin_of(spec),
        at=datetime(2026, 1, 1, tzinfo=UTC),
        round_up_quantity=lambda _symbol, value: value,
        in_margin_call=False,
    )

    assert evaluation.account.maintenance_margin == pytest.approx(9_002.0)
    # 4,595 - 10q (costs) covers 4,501 + 500 (10 - q) - 499 from q = 4,407 / 490.
    assert evaluation.reductions == {"A": pytest.approx(4_407.0 / 490.0)}


_ZERO_COSTS = {"commission_rate": 0.0, "slippage_ticks": 0.0, "multiplier": 1.0}
_PERPETUAL = _ZERO_COSTS


def _crypto_panel(prices: dict[str, list[float]], perpetuals: set[str]) -> pd.DataFrame:
    """Hourly bars at the given prices; a perpetual's carry zero funding."""
    rows = []
    for symbol, closes in prices.items():
        timestamps = pd.date_range("2026-01-01", periods=len(closes), freq="h", tz="UTC")
        for ts, price in zip(timestamps, closes, strict=True):
            row = {
                "symbol": symbol,
                "datetime": ts,
                "open": price,
                "high": price,
                "low": price,
                "close": price,
                "volume": 1e6,
            }
            if symbol in perpetuals:
                row.update(funding_rate=0.0, funding_settled_at=ts)
            rows.append(row)
    return pd.DataFrame(rows).set_index(["symbol", "datetime"]).sort_index()


def _crypto_config(
    costs: dict[str, dict[str, object]],
    perpetuals: set[str],
    *,
    initial_cash: float = 100_000.0,
    quantity_steps: dict[str, float] | None = None,
) -> RunConfig:
    routes = {
        symbol: {
            "instrument_type": "contract_perpetual" if symbol in perpetuals else "spot",
            "currency": "USDT",
            **({"margin": _PERP_MARGIN} if symbol in perpetuals else {}),
            **(
                {"quantity_step": quantity_steps[symbol]}
                if quantity_steps and symbol in quantity_steps
                else {}
            ),
        }
        for symbol in costs
    }
    return _test_cfg(
        symbols=list(costs),
        mode="backtest",
        account=AccountConfig(currency="USDT", initial_cash=initial_cash),
        instrument_overrides=routes,
        symbol_cost_overrides=costs,
    )


def test_a_hedge_reduces_its_perpetual_first_and_sells_spot_only_for_the_cash_left_short() -> None:
    """Spot long 800 and a 5x perpetual short of 1,000, both at 100, use all
    100,000 of available margin, leaving 20,000 of cash. At 130 the short has
    lost 30,000: closing it is not enough (cash would be -10,000), so spot is
    sold for that deficit only."""
    prices = {"SPOT": [100.0, 100.0, 130.0, 130.0, 130.0, 130.0]}
    prices["PERP"] = list(prices["SPOT"])
    config = _crypto_config({"SPOT": _ZERO_COSTS, "PERP": _PERPETUAL}, {"PERP"})
    strategy = _Script(
        {
            0: [
                _long(800.0, symbol="SPOT"),
                OrderIntent(action="short", symbol="PERP", quantity=1_000.0),
            ],
            3: [OrderIntent(action="close", symbol="SPOT", quantity=1.0)],
        }
    )
    result = Backtest(_crypto_panel(prices, {"PERP"}), strategy, config=config).run()
    timestamps = sorted(_equity(result))

    assert sorted(_liquidations(result)) == [
        (timestamps[3], "PERP", "close", 1_000.0, 130.0),
        (timestamps[3], "SPOT", "reduce", pytest.approx(10_000.0 / 130.0), 130.0),
    ]
    [call] = _events(result, "margin_call")
    assert pd.Timestamp(call.ts) == timestamps[2]
    assert call.detail["equity"] == pytest.approx(94_000.0)
    assert call.detail["maintenance_margin"] == pytest.approx(104_000.0 + 0.004 * 130_000.0)
    # The next equity point is out of call: the decision made on it executes.
    assert _equity(result)[timestamps[3]] == pytest.approx(94_000.0)
    assert [
        (pd.Timestamp(event.ts), event.reason)
        for event in result.position_events
        if event.symbol == "SPOT" and event.reason != "liquidation"
    ][1] == (timestamps[4], "")


@pytest.mark.parametrize(
    ("perpetual_commission", "spot_sold"),
    [(0.0, None), (0.0005, 1.0)],
    ids=["exit-free", "exit-cost"],
)
def test_the_perpetual_exit_costs_decide_whether_spot_is_sold_worst_first(
    perpetual_commission: float, spot_sold: float | None
) -> None:
    """Two spot longs and a perpetual short whose close leaves cash at zero
    before its exit costs. With them (70 at 140), spot is sold for the
    shortfall, one unit at 90, from the holding with the worse unrealized PnL."""
    prices = {
        "AAA": [100.0, 100.0, 90.0, 90.0, 90.0],
        "BBB": [100.0, 100.0, 110.0, 110.0, 110.0],
        "PERP": [100.0, 100.0, 140.0, 140.0, 140.0],
    }
    config = _crypto_config(
        {
            "AAA": _ZERO_COSTS,
            "BBB": _ZERO_COSTS,
            "PERP": {**_PERPETUAL, "commission_rate": perpetual_commission},
        },
        {"PERP"},
        # The entry's commission is funded on top, so cash after the entries is 40,000.
        initial_cash=100_000.0 + perpetual_commission * 100.0 * 1_000.0,
        quantity_steps={"AAA": 1.0, "BBB": 1.0},
    )
    strategy = _Script(
        {
            0: [
                _long(300.0, symbol="AAA"),
                _long(300.0, symbol="BBB"),
                OrderIntent(action="short", symbol="PERP", quantity=1_000.0),
            ]
        }
    )
    result = Backtest(_crypto_panel(prices, {"PERP"}), strategy, config=config).run()
    timestamps = sorted(_equity(result))

    expected = [(timestamps[3], "PERP", "close", 1_000.0, 140.0)]
    if spot_sold is not None:
        expected.append((timestamps[3], "AAA", "reduce", spot_sold, 90.0))
    assert sorted(_liquidations(result), key=lambda fill: fill[1]) == sorted(
        expected, key=lambda fill: fill[1]
    )
    [call] = _events(result, "margin_call")
    assert pd.Timestamp(call.ts) == timestamps[2]


# Three contracts at 20,000 fall to 18,100, where 360,000 of equity is below
# both initial (814,500) and maintenance margin (~624,800); two contracts are
# the smallest reduction that restores initial margin.
CALL_PATH = [20_000.0, 20_000.0, 19_500.0, 18_100.0, 18_100.0, 18_100.0, 18_100.0]


@pytest.mark.parametrize("pending", ["decision", "resting_limit"])
def test_a_call_refuses_the_entries_pending_on_its_bar(pending: str) -> None:
    """While the account is in call it opens and adds nothing: an entry made
    on the call bar and a resting limit entry are skipped as margin_call, so
    neither meets the queued reduction on the next bar."""
    bars: list = list(CALL_PATH)
    script: dict[int, list[OrderIntent]] = {0: [_long(3)]}
    if pending == "decision":
        script[3] = [_long(1)]
    else:
        # The next bar reaches the limit after the reduction's open fill.
        script[2] = [_long(1, limit_price=15_000.0, time_in_force="gtc")]
        bars[4] = (18_100.0, 18_100.0, 15_000.0, 18_100.0)
    result = _backtest(_frame(bars), _Script(script), _tx_costs()).run()
    timestamps = sorted(_equity(result))

    assert [pd.Timestamp(call.ts) for call in _events(result, "margin_call")] == [timestamps[3]]
    assert (timestamps[3], "TXF", "margin_call") in _skip_reasons(result)
    assert [fill[0] for fill in _liquidations(result)] == [timestamps[4]]
    entries = [event for event in result.position_events if event.event_type in ("open", "add")]
    assert [(pd.Timestamp(event.ts), event.fill_quantity) for event in entries] == [
        (timestamps[1], 3.0)
    ]


def test_a_reduction_capped_by_participation_keeps_the_account_in_call_until_it_fills() -> None:
    """The bar after the call has volume for one of the two contracts queued:
    the account stays in call, its entries refused, until the next bar fills
    the remainder; the decision made on that bar then executes."""
    script = {
        0: [_long(3)],
        4: [_long(1)],
        5: [OrderIntent(action="close", symbol="TXF", quantity=1.0)],
    }
    result = _backtest(
        _frame(
            [*CALL_PATH, 18_100.0], volume=[100.0, 100.0, 100.0, 10.0, 10.0, 100.0, 100.0, 100.0]
        ),
        _Script(script),
        _tx_costs(),
        execution=ExecutionPolicy(max_bar_volume_participation_rate=0.1),
    ).run()
    timestamps = sorted(_equity(result))

    assert _liquidations(result) == [
        (timestamps[4], "TXF", "reduce", 1.0, 18_100.0),
        (timestamps[5], "TXF", "reduce", 1.0, 18_100.0),
    ]
    assert (timestamps[4], "TXF", "margin_call") in _skip_reasons(result)
    assert (timestamps[5], "TXF", "margin_call") not in _skip_reasons(result)
    strategy_exits = [
        (pd.Timestamp(event.ts), event.event_type)
        for event in result.position_events
        if event.reason == "" and event.event_type in ("reduce", "close")
    ]
    assert strategy_exits == [(timestamps[6], "close")]
    assert len(_events(result, "margin_call")) == 1


def test_a_queued_full_stop_is_not_shrunk_by_a_call() -> None:
    """A stop that could not fill (its side untradable) stays a full exit: the
    call counts it as closed and reduces only the other position."""
    contract = {**TXF_ROUTE}
    costs = {"multiplier": MULTIPLIER, "commission_rate": 0.0, "slippage_ticks": 0.0}
    config = _test_cfg(
        symbols=["TXF", "MXF"],
        mode="backtest",
        account=AccountConfig(currency="TWD", initial_cash=BALANCE),
        instrument_overrides={"TXF": contract, "MXF": contract},
        symbol_cost_overrides={"TXF": costs, "MXF": costs},
    )
    closes = [20_000.0, 20_000.0, 18_500.0, 18_500.0, 18_500.0]
    frames = []
    for symbol in ("TXF", "MXF"):
        frame = _frame(closes, symbol=symbol, freq="h")
        frame["can_buy"] = True
        frame["can_sell"] = True
        frames.append(frame)
    data = pd.concat(frames).sort_index()
    # TXF's stop is crossed on the 18,500 bar, but nothing can be sold there.
    data.loc[("TXF", data.loc["TXF"].index[2]), "can_sell"] = False
    strategy = _Script({0: [_long(2, stop_price=19_000.0), _long(2, symbol="MXF")]})
    result = Backtest(data, strategy, config=config).run()
    timestamps = sorted(_equity(result))

    calls = _events(result, "margin_call")
    assert [(pd.Timestamp(call.ts), call.detail["reductions"]) for call in calls] == [
        (timestamps[2], [{"symbol": "MXF", "quantity": 1.0}])
    ]
    exits = sorted(
        (event.symbol, event.event_type, event.fill_quantity, event.reason)
        for event in result.position_events
        if pd.Timestamp(event.ts) == timestamps[3]
    )
    assert exits == [("MXF", "reduce", 1.0, "liquidation"), ("TXF", "close", 2.0, "stop_loss")]


@pytest.mark.parametrize("ending", ["call_on_final_bar", "remainder_at_end"])
def test_a_call_still_open_at_the_end_is_recorded_and_the_run_completes(ending: str) -> None:
    """The end-of-run close takes a position whose queued reduction never filled."""
    if ending == "call_on_final_bar":
        bars = [20_000.0, 20_000.0, 19_500.0, 19_500.0, 18_100.0]
        volume, execution, call_bar = 1e6, None, 4
    else:
        # One of the two contracts queued fills on the final bar.
        bars = CALL_PATH[:5]
        volume = [100.0, 100.0, 100.0, 10.0, 100.0]
        execution = ExecutionPolicy(max_bar_volume_participation_rate=0.1)
        call_bar = 3
    backtest = _backtest(
        _frame(bars, volume=volume), _Script({0: [_long(3)]}), _tx_costs(), execution=execution
    )
    result = backtest.run()
    timestamps = sorted(_equity(result))

    calls = _events(result, "margin_call")
    assert [pd.Timestamp(call.ts) for call in calls] == [timestamps[call_bar]]
    last = result.position_events[-1]
    assert (pd.Timestamp(last.ts), last.event_type, last.reason) == (
        timestamps[-1],
        "close",
        "force_close",
    )
    assert backtest.build_output().metrics.bankrupt is False


def test_a_call_fills_no_earlier_than_the_bar_that_decided_it_was_published() -> None:
    """The 18,100 bar starting at 03:00 is published at 05:30, so its call's
    reduction waits for the 06:00 bar, not the 04:00 one."""
    from librae.core.market_data import MarketDataSubscription

    data = _frame([*CALL_PATH, 18_100.0, 18_100.0], freq="h")
    timestamps = data.index.get_level_values("datetime")
    available = pd.Series(timestamps + pd.Timedelta(hours=1))
    available.iloc[3] = pd.Timestamp("2026-01-01 05:30Z")
    data["available_at"] = pd.DatetimeIndex(available)
    subscription = MarketDataSubscription(
        symbol="TXF",
        timeframe="H1",
        calendar_id="24/7",
        session_mode="extended",
        data_source="fixture",
        instrument_type="contract_monthly",
    )
    result = Backtest(
        data,
        _Script({0: [_long(3)]}),
        cost_model=_tx_costs(),
        currency="TWD",
        initial_balance=BALANCE,
        primary_subscriptions=(subscription,),
        instrument_overrides={"TXF": TXF_ROUTE},
    ).run()

    assert [fill[0] for fill in _liquidations(result)] == [pd.Timestamp("2026-01-01 06:00Z")]
    calls = _events(result, "margin_call")
    assert [pd.Timestamp(call.ts) for call in calls] == [pd.Timestamp("2026-01-01 03:00Z")]


# ---------------------------------------------------------------------------
# Strategy exits during a call
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("quantity", "group_id", "expected"),
    [
        # One closed by the strategy counts toward the two queued: one is left to liquidate.
        (1.0, None, [("reduce", 1.0, "exit", 2.0), ("reduce", 1.0, "liquidation", 1.0)]),
        (1.0, "exit", [("reduce", 1.0, "exit", 2.0), ("reduce", 1.0, "liquidation", 1.0)]),
        # Two meet the call: nothing is left to liquidate.
        (2.0, None, [("reduce", 2.0, "exit", 1.0)]),
        # The whole position leaves nothing for the queued reduction to close.
        (None, None, [("close", 3.0, "exit", 0.0)]),
    ],
)
def test_a_close_during_a_call_counts_toward_the_queued_reduction(
    quantity: float | None, group_id: str | None, expected: list
) -> None:
    """The call on the 18,100 bar queues two of three contracts and the
    strategy closes on the same bar. Its close fills first at the next open,
    and the queued reduction closes only what is still owed: the position
    ends where the larger of the two reductions leaves it, never below."""
    close = OrderIntent(
        action="close", symbol="TXF", quantity=quantity, reason="exit", group_id=group_id
    )
    result = _backtest(_frame(CALL_PATH), _Script({0: [_long(3)], 3: [close]}), _tx_costs()).run()
    timestamps = sorted(_equity(result))

    calls = _events(result, "margin_call")
    assert [(pd.Timestamp(call.ts), call.detail["reductions"]) for call in calls] == [
        (timestamps[3], [{"symbol": "TXF", "quantity": 2.0}])
    ]
    fills = [
        (event.event_type, event.fill_quantity, event.reason, event.remaining_quantity)
        for event in result.position_events
        if pd.Timestamp(event.ts) == timestamps[4]
    ]
    assert fills == expected
    assert not [skip for skip in _skip_reasons(result) if skip[2] == "margin_call"]


def test_a_continuous_series_in_call_still_exits_before_its_contract_changes() -> None:
    """The bars name their contract, which changes on the eighth bar. In call
    from the fourth, its reduction held back by thin bars, the strategy exits
    when ``exit_before_roll`` says so: the close fills on the old contract's
    last bar, so no position is carried into the next contract's prices."""

    class ExitBeforeRoll(Strategy):
        def on_bar(self, ctx: Context) -> list[OrderIntent]:
            if ctx.period_index == 0:
                return [_long(3)]
            if "TXF" in ctx.exit_before_roll and "TXF" in ctx.positions:
                return [OrderIntent(action="close", symbol="TXF", reason="roll")]
            return []

    data = _frame(
        [*CALL_PATH, 18_150.0, 18_150.0],
        volume=[100.0, 100.0, 100.0, 5.0, 5.0, 100.0, 100.0, 100.0, 100.0],
    )
    data["contract"] = ["TXF202601"] * 7 + ["TXF202602"] * 2
    result = _backtest(
        data,
        ExitBeforeRoll(),
        _tx_costs(),
        execution=ExecutionPolicy(max_bar_volume_participation_rate=0.1),
    ).run()
    timestamps = sorted(_equity(result))

    assert [pd.Timestamp(call.ts) for call in _events(result, "margin_call")] == [timestamps[3]]
    assert [
        (pd.Timestamp(event.ts), event.event_type, event.fill_quantity, event.reason)
        for event in result.position_events
    ] == [(timestamps[1], "open", 3.0, ""), (timestamps[6], "close", 3.0, "roll")]


@pytest.mark.parametrize(
    ("quantity", "expected"),
    [
        # The two liquidated at the open already cover a close of one.
        (1.0, [("reduce", 2.0, 18_100.0, "liquidation")]),
        # A close of all three leaves one for the limit once the open took two.
        (3.0, [("reduce", 2.0, 18_100.0, "liquidation"), ("close", 1.0, 18_500.0, "exit")]),
        (None, [("reduce", 2.0, 18_100.0, "liquidation"), ("close", 1.0, 18_500.0, "exit")]),
    ],
)
def test_a_limit_close_inside_the_bar_follows_the_reduction_at_its_open(
    quantity: float | None, expected: list
) -> None:
    """The call queues two of three contracts and the strategy rests a limit
    close at 18,500, which the next bar reaches only after its 18,100 open.
    The reduction fills at the open, the limit inside the bar on what is
    left, less what the reduction already took: an order, not an ambiguity."""
    bars: list = list(CALL_PATH)
    bars[4] = (18_100.0, 18_600.0, 18_100.0, 18_100.0)
    close = OrderIntent(
        action="close", symbol="TXF", quantity=quantity, limit_price=18_500.0, reason="exit"
    )
    result = _backtest(_frame(bars), _Script({0: [_long(3)], 3: [close]}), _tx_costs()).run()
    timestamps = sorted(_equity(result))

    assert [
        (event.event_type, event.fill_quantity, event.price, event.reason)
        for event in result.position_events
        if pd.Timestamp(event.ts) == timestamps[4]
    ] == expected
    covered = [skip for skip in _skip_reasons(result) if skip[2] == "covered_by_liquidation"]
    assert covered == (
        [(timestamps[4], "TXF", "covered_by_liquidation")] if quantity == 1.0 else []
    )


def test_a_group_close_in_call_fills_as_far_as_its_bar_allows() -> None:
    """In call, a grouped close of all three contracts meets a bar with volume
    for one. Its group no longer makes it all or none: it closes the one,
    which counts toward the two queued, instead of rolling back to none."""
    script = {0: [_long(3)], 3: [OrderIntent(action="close", symbol="TXF", group_id="exit")]}
    result = _backtest(
        _frame(CALL_PATH, volume=[100.0, 100.0, 100.0, 10.0, 100.0, 100.0, 100.0]),
        _Script(script),
        _tx_costs(),
        execution=ExecutionPolicy(max_bar_volume_participation_rate=0.1),
    ).run()
    timestamps = sorted(_equity(result))

    assert [
        (pd.Timestamp(event.ts), event.event_type, event.fill_quantity, event.reason)
        for event in result.position_events
        if event.reason != "force_close"
    ] == [
        (timestamps[1], "open", 3.0, ""),
        (timestamps[4], "reduce", 1.0, ""),
        (timestamps[5], "reduce", 1.0, "liquidation"),
    ]
    assert not [skip for skip in _skip_reasons(result) if skip[2] == "group_unfillable"]


def _two_contract_config(policy: str) -> RunConfig:
    costs = {"multiplier": MULTIPLIER, "commission_rate": 0.0, "slippage_ticks": 0.0}
    return _test_cfg(
        symbols=["TXF", "MXF"],
        mode="backtest",
        account=AccountConfig(currency="TWD", initial_cash=BALANCE),
        execution=ExecutionPolicy(
            max_bar_volume_participation_rate=None,
            rebalance_residual_policy=policy,
            max_rebalance_delay_bars=5,
        ),
        instrument_overrides={"TXF": TXF_ROUTE, "MXF": TXF_ROUTE},
        symbol_cost_overrides={"TXF": costs, "MXF": costs},
    )


@pytest.mark.parametrize("policy", ["discard", "defer_symbols"])
def test_a_whole_book_target_in_call_runs_its_reductions_and_refuses_its_additions(
    policy: str,
) -> None:
    """On the call's bar the strategy moves its whole book out of TXF and into
    MXF. Next bar, TXF is closed, which meets the reduction queued on it, and
    the MXF addition is refused as margin_call."""
    frames = [
        _frame(CALL_PATH, symbol="TXF", freq="h"),
        _frame([100.0] * len(CALL_PATH), symbol="MXF", freq="h"),
    ]
    data = pd.concat(frames).sort_index()
    script = {0: [_long(3)], 3: PortfolioWeights({"TXF": 0.0, "MXF": 0.2})}

    class Scripted(Strategy):
        def on_bar(self, ctx: Context):
            decision = script.get(ctx.period_index, [])
            return decision if isinstance(decision, PortfolioWeights) else list(decision)

    result = Backtest(data, Scripted(), config=_two_contract_config(policy)).run()
    timestamps = sorted(_equity(result))

    assert [
        (pd.Timestamp(event.ts), event.symbol, event.event_type, event.fill_quantity, event.reason)
        for event in result.position_events
    ] == [(timestamps[1], "TXF", "open", 3.0, ""), (timestamps[4], "TXF", "close", 3.0, "")]
    refused = [
        (pd.Timestamp(event.ts), event.symbol, dict(event.detail))
        for event in result.runtime_events
        if event.event_type == "decision_skipped" and event.detail.get("reason") == "margin_call"
    ]
    assert refused == [
        (timestamps[4], "MXF", {"reason": "margin_call", "decision": "portfolio_weights"})
    ]


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------

_SIM_STARTS = pd.date_range("2026-01-01", periods=9, freq="h", tz="UTC")
# The call path, then a recovery that clears the call, on hourly bars.
_SIM_CLOSES = [*CALL_PATH, 18_300.0, 18_300.0]
_SIM_SCRIPT = {0: [_long(3)], 3: [_long(1)], 4: [OrderIntent(action="close", symbol="TXF")]}


def _contract_config(mode: str, margin: dict[str, object] | None = None) -> RunConfig:
    route = TXF_ROUTE if margin is None else {**TXF_ROUTE, "margin": margin}
    return _test_cfg(
        mode=mode,
        symbols=["TXF"],
        warmup_periods=1,
        account=AccountConfig(currency="TWD", initial_cash=BALANCE),
        instrument_overrides={"TXF": route},
        symbol_cost_overrides={
            "TXF": {
                "multiplier": MULTIPLIER,
                "commission_rate": 0.0,
                "commission_per_contract": 50.0,
                "slippage_ticks": 0.0,
                "tax_rate": 0.00002,
            }
        },
    )


def _sim_bars(count: int, closes: list[float] = _SIM_CLOSES) -> pd.DataFrame:
    closes = closes[:count]
    return pd.DataFrame(
        {
            "ts": _SIM_STARTS[:count],
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": 1e6,
        }
    )


class _Simulation:
    """A simulated runtime on the contract config, served one more bar each poll."""

    def __init__(
        self,
        strategy: Strategy,
        *,
        state_store=None,
        visible: int = 1,
        closes: list[float] = _SIM_CLOSES,
        margin: dict[str, object] | None = None,
        config: RunConfig | None = None,
        frames: dict[str, pd.DataFrame] | None = None,
    ) -> None:
        from librae.live.engine import LiveTrader
        from librae.live.state import MemoryLiveStateStore

        from tests.engine.live_factories import _simple_feature_fn

        self.visible = visible
        self.position_events: list = []
        self.runtime_events: list = []
        self.store = state_store or MemoryLiveStateStore()

        def adapter(symbol: str, _tf, limit, **_kw) -> pd.DataFrame:
            if frames is None:
                return _sim_bars(self.visible, closes).iloc[-limit:]
            published = frames[symbol]
            return published[published["ts"] <= _SIM_STARTS[self.visible - 1]].iloc[-limit:]

        self.trader = LiveTrader(
            strategy,
            _simple_feature_fn,
            config=config or _contract_config("sim", margin),
            adapter=adapter,
            on_bar=None,
            on_position_event=lambda event, _sequence: self.position_events.append(event),
            on_heartbeat=None,
            on_signal_outcome=None,
            on_ohlcv=None,
            on_runtime_event=self.runtime_events.append,
            warmup_fetcher=None,
            state_store=self.store,
            clock=lambda: (_SIM_STARTS[-1] + pd.Timedelta(hours=1)).to_pydatetime(),
        )
        self.trader._sleep = lambda _seconds: None
        self.trader.STALE_DATA_TOLERANCE_BARS = 100

    def poll_through(self, bars: int) -> None:
        for count in range(self.visible, bars + 1):
            self.visible = count
            self.trader._poll_cycle()


def _margin_outcome(position_events, runtime_events) -> tuple[list, list, list]:
    calls = [
        (pd.Timestamp(event.ts), dict(event.detail))
        for event in runtime_events
        if event.event_type == "margin_call"
    ]
    fills = [
        (pd.Timestamp(event.ts), event.event_type, event.fill_quantity, event.price, event.reason)
        for event in position_events
    ]
    skips = sorted(
        (pd.Timestamp(event.ts), event.symbol)
        for event in runtime_events
        if event.event_type == "decision_skipped" and event.detail.get("reason") == "margin_call"
    )
    return calls, fills, skips


def test_backtest_and_simulation_run_one_margin_call_alike() -> None:
    """One shared account function and one queue: the same calls, liquidation
    fills and discarded decisions on the same bars in both runtimes."""
    data = _sim_bars(len(_SIM_STARTS)).drop(columns="ts")
    data.index = pd.MultiIndex.from_product([["TXF"], _SIM_STARTS], names=["symbol", "datetime"])
    result = Backtest(data, _Script(_SIM_SCRIPT), config=_contract_config("backtest")).run()
    backtest = _margin_outcome(result.position_events, result.runtime_events)
    simulation = _Simulation(_Script(_SIM_SCRIPT))
    simulation.poll_through(len(_SIM_STARTS))
    simulated = _margin_outcome(simulation.position_events, simulation.runtime_events)

    calls, fills, skips = backtest
    assert [ts for ts, _ in calls] == [_SIM_STARTS[3]]
    assert (_SIM_STARTS[4], "reduce", 2.0, 18_100.0, "liquidation") in fills
    assert skips == [(_SIM_STARTS[3], "TXF")]
    # The bar after the reduction is out of call: its decision closes the rest.
    assert fills[-1] == (_SIM_STARTS[5], "close", 1.0, 18_100.0, "")
    # The end-of-run close is backtest-only.
    assert simulated == (calls, fills, skips)


# Two months of a TX-like contract as their own symbols. The expiring month's
# last bar is the seventh. A fill may take a tenth of the previous bar's
# volume, so the thin bars after the call leave its reduction unfilled until
# the last bar. Simulation warms up on two bars (one gives no previous
# volume), so the script is keyed by bar, not by decision index.
_EXPIRING, _NEXT = "TXF202601", "TXF202602"
_ROLL_BARS = {
    _EXPIRING: ([*[20_000.0] * 3, *[18_100.0] * 4], [100.0, 100.0, 100.0, 5.0, 5.0, 100.0, 100.0]),
    _NEXT: ([*[20_050.0] * 3, *[18_150.0] * 6], [100.0] * 9),
}
_ROLL_SCRIPT = {
    1: [OrderIntent(action="long", symbol=_EXPIRING, quantity=3.0)],
    # The roll, decided on the expiring month's next-to-last bar while in call.
    5: [
        OrderIntent(action="close", symbol=_EXPIRING, reason="roll", group_id="roll"),
        OrderIntent(action="long", symbol=_NEXT, quantity=3.0, reason="roll", group_id="roll"),
    ],
    # The call is resolved on the expiring month's last bar: an entry is admitted again.
    6: [OrderIntent(action="long", symbol=_NEXT, quantity=1.0, reason="entry")],
}


class _ByBar(Strategy):
    """Return the intents scripted for each bar of ``_SIM_STARTS``."""

    def __init__(self, script: dict[int, list[OrderIntent]]) -> None:
        self.script = script

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        return list(self.script.get(_SIM_STARTS.get_loc(pd.Timestamp(ctx.ts)), []))


def _roll_config(mode: str) -> RunConfig:
    costs = {"multiplier": MULTIPLIER, "commission_rate": 0.0, "slippage_ticks": 0.0}
    return _test_cfg(
        mode=mode,
        symbols=[_EXPIRING, _NEXT],
        account=AccountConfig(currency="TWD", initial_cash=BALANCE),
        execution=ExecutionPolicy(max_bar_volume_participation_rate=0.1, warmup_periods=2),
        instrument_overrides={
            symbol: {**TXF_ROUTE, "contract_month": symbol[-6:]} for symbol in _ROLL_BARS
        },
        symbol_cost_overrides={symbol: costs for symbol in _ROLL_BARS},
    )


def _roll_frames() -> dict[str, pd.DataFrame]:
    return {
        symbol: pd.DataFrame(
            {
                "ts": _SIM_STARTS[: len(closes)],
                "open": closes,
                "high": closes,
                "low": closes,
                "close": closes,
                "volume": volume,
            }
        )
        for symbol, (closes, volume) in _ROLL_BARS.items()
    }


def _roll_backtest() -> Backtest:
    data = pd.concat(
        frame.drop(columns="ts").set_index(
            pd.MultiIndex.from_product([[symbol], frame["ts"]], names=["symbol", "datetime"])
        )
        for symbol, frame in _roll_frames().items()
    ).sort_index()
    return Backtest(data, _ByBar(_ROLL_SCRIPT), config=_roll_config("backtest"))


def test_a_roll_during_a_call_closes_the_expiring_month_and_refuses_the_new_one() -> None:
    """In call from the fourth bar, its reduction unfilled, the strategy rolls
    on the expiring month's next-to-last bar. The roll's close fills on the
    last bar, taking the reduction with it; its opening leg is refused, as an
    entry in call is. No position is left in a month with no bar to close it
    on, and the account trades again once the call is resolved."""
    result = _roll_backtest().run()
    position_events, runtime_events = result.position_events, result.runtime_events

    calls = [event for event in runtime_events if event.event_type == "margin_call"]
    assert [(pd.Timestamp(call.ts), call.detail["reductions"]) for call in calls] == [
        (_SIM_STARTS[3], [{"symbol": _EXPIRING, "quantity": 2.0}])
    ]
    fills = [
        (pd.Timestamp(event.ts), event.symbol, event.event_type, event.fill_quantity, event.reason)
        for event in position_events
    ]
    assert fills == [
        (_SIM_STARTS[2], _EXPIRING, "open", 3.0, ""),
        (_SIM_STARTS[6], _EXPIRING, "close", 3.0, "roll"),
        (_SIM_STARTS[7], _NEXT, "open", 1.0, "entry"),
        (_SIM_STARTS[8], _NEXT, "close", 1.0, "force_close"),
    ]
    refused = [
        (pd.Timestamp(event.ts), event.symbol, dict(event.detail))
        for event in runtime_events
        if event.event_type == "decision_skipped" and event.detail.get("reason") == "margin_call"
    ]
    assert refused == [
        (_SIM_STARTS[5], _NEXT, {"reason": "margin_call", "action": "long", "group_id": "roll"})
    ]


def test_backtest_and_simulation_roll_through_a_call_alike() -> None:
    """The roll through a call fills, refuses and clears the same in both runtimes."""
    result = _roll_backtest().run()
    simulation = _Simulation(
        _ByBar(_ROLL_SCRIPT), config=_roll_config("sim"), frames=_roll_frames()
    )
    simulation.poll_through(len(_SIM_STARTS))

    # The end-of-run close is backtest-only.
    fills = [event for event in result.position_events if event.reason != "force_close"]
    backtest = _margin_outcome(fills, result.runtime_events)
    simulated = _margin_outcome(simulation.position_events, simulation.runtime_events)
    assert backtest[1][1] == (_SIM_STARTS[6], "close", 3.0, 18_100.0, "roll")
    assert simulated == backtest


def test_a_simulation_refuses_an_entry_still_resting_when_the_call_starts() -> None:
    """A gtc limit entry rests from the bar before the call. The call refuses
    it, as a backtest does, so it never fills while the account is in call,
    though the next bar reaches its price."""
    closes = list(_SIM_CLOSES)
    lows = list(closes)
    lows[4] = 15_000.0
    frame = pd.DataFrame(
        {
            "ts": _SIM_STARTS,
            "open": closes,
            "high": closes,
            "low": lows,
            "close": closes,
            "volume": 1e6,
        }
    )
    script = {0: [_long(3)], 2: [_long(1, limit_price=15_000.0, time_in_force="gtc")]}
    simulation = _Simulation(_Script(script), frames={"TXF": frame})
    simulation.poll_through(len(_SIM_STARTS))
    data = frame.drop(columns="ts")
    data.index = pd.MultiIndex.from_product([["TXF"], _SIM_STARTS], names=["symbol", "datetime"])
    result = Backtest(data, _Script(script), config=_contract_config("backtest")).run()

    calls, fills, skips = _margin_outcome(simulation.position_events, simulation.runtime_events)
    assert [ts for ts, _ in calls] == [_SIM_STARTS[3]]
    assert skips == [(_SIM_STARTS[3], "TXF")]
    assert [fill[1] for fill in fills if fill[1] in ("open", "add")] == ["open"]
    # The end-of-run close is backtest-only.
    backtest_fills = [event for event in result.position_events if event.reason != "force_close"]
    assert (calls, fills, skips) == _margin_outcome(backtest_fills, result.runtime_events)


# A TX-like contract whose maintenance rises past 3,000,000 of notional: 3%
# below, 6% less 90,000 above, continuous at the cap; initial 8% (12.5x).
_TXF_BRACKETS = {
    "basis": "rate",
    "brackets": [bracket(3_000_000, 12.5, 0.03, 0), bracket(30_000_000, 12.5, 0.06, 90_000)],
}
_BRACKET_CLOSES = [20_000.0, 20_000.0, 18_500.0, *[18_400.0] * 6]
_BRACKET_SCRIPT = {0: [_long(3)], 4: [OrderIntent(action="close", symbol="TXF")]}


def test_backtest_and_simulation_call_a_bracketed_contract_alike() -> None:
    """Three contracts (12,000,000 at 20,000) sit in the second bracket. At
    18,400 equity is below its maintenance (6% less 90,000, 572,400), which the
    first bracket's 3% (331,200) would not reach: both runtimes call on that
    bar and cut two contracts at the next open."""
    data = _sim_bars(len(_SIM_STARTS), _BRACKET_CLOSES).drop(columns="ts")
    data.index = pd.MultiIndex.from_product([["TXF"], _SIM_STARTS], names=["symbol", "datetime"])
    result = Backtest(
        data, _Script(_BRACKET_SCRIPT), config=_contract_config("backtest", _TXF_BRACKETS)
    ).run()
    backtest = _margin_outcome(result.position_events, result.runtime_events)
    simulation = _Simulation(_Script(_BRACKET_SCRIPT), closes=_BRACKET_CLOSES, margin=_TXF_BRACKETS)
    simulation.poll_through(len(_SIM_STARTS))
    simulated = _margin_outcome(simulation.position_events, simulation.runtime_events)

    calls, fills, _skips = backtest
    assert [ts for ts, _ in calls] == [_SIM_STARTS[3]]
    assert calls[0][1]["maintenance_margin"] == pytest.approx(
        3 * 18_400.0 * MULTIPLIER * 0.06 - 90_000.0
    )
    assert calls[0][1]["reductions"] == [{"symbol": "TXF", "quantity": 2.0}]
    assert (_SIM_STARTS[4], "reduce", 2.0, 18_400.0, "liquidation") in fills
    assert fills[-1] == (_SIM_STARTS[5], "close", 1.0, 18_400.0, "")
    assert simulated == backtest


def test_a_restored_simulation_keeps_its_margin_call_and_fills_the_queued_reduction() -> None:
    """Restarted between the call and its fill, the account is still in call,
    not halted, and the reduction fills on the next bar."""
    from librae.live.state import LiveRuntimeState, MemoryLiveStateStore

    class SerializingStore(MemoryLiveStateStore):
        """Keep each checkpoint as the document a durable store writes."""

        def save(self, state, orders=()):
            super().save(LiveRuntimeState.from_dict(state.to_dict()), orders)

    first = _Simulation(_Script(_SIM_SCRIPT), state_store=SerializingStore())
    first.poll_through(4)
    calls = [event for event in first.runtime_events if event.event_type == "margin_call"]
    assert [pd.Timestamp(call.ts) for call in calls] == [_SIM_STARTS[3]]

    restarted = _Simulation(_Script({}), state_store=first.store, visible=4)
    assert restarted.trader._margin_call_active is True
    assert restarted.trader._positions["TXF"].pending_market_exit_quantity == 2.0
    # The checkpoint keeps no step: the restored position takes the instrument's.
    assert restarted.trader._positions["TXF"].quantity_step == TXF_ROUTE["quantity_step"]
    assert restarted.trader._halted is False
    restarted.poll_through(5)

    assert [
        (pd.Timestamp(event.ts), event.event_type, event.fill_quantity, event.reason)
        for event in restarted.position_events
    ] == [(_SIM_STARTS[4], "reduce", 2.0, "liquidation")]
    assert restarted.trader._margin_call_active is False
    assert restarted.trader._halted is False
    assert not [event for event in restarted.runtime_events if event.event_type == "halted"]


def test_a_restored_position_without_an_instrument_is_refused() -> None:
    """A checkpoint carries no instrument spec, so a position in a symbol this
    run does not trade has no step to take, and the restart is refused."""
    first = _Simulation(_Script(_SIM_SCRIPT))
    first.poll_through(4)
    [state] = first.store._states.values()
    state.positions["ZZZ"] = state.positions.pop("TXF")

    with pytest.raises(ValueError, match="ZZZ"):
        _Simulation(_Script({}), state_store=first.store, visible=4)


@pytest.mark.parametrize("quantity", [2.5, 5e-7], ids=["off-the-grid", "noise-above-zero"])
def test_a_restored_position_off_its_instrument_step_is_refused(quantity: float) -> None:
    """A venue holds whole TXF contracts, so a checkpoint holding 2.5, or a
    quantity that is only float noise above zero, is no state an engine
    wrote: the restart is refused rather than trading on it."""
    first = _Simulation(_Script(_SIM_SCRIPT))
    first.poll_through(4)
    [state] = first.store._states.values()
    position = state.positions["TXF"]
    position.quantity_step = None
    position.pending_market_exit_reason = None
    position.pending_market_exit_quantity = None
    position.quantity = quantity

    with pytest.raises(ValueError, match="step"):
        _Simulation(_Script({}), state_store=first.store, visible=4)


# ---------------------------------------------------------------------------
# Executable reductions
# ---------------------------------------------------------------------------

# 0.001 steps, 0.01 at least: a remainder below 0.01 cannot be ordered.
_FINE_ROUTE = {
    **TXF_ROUTE,
    "quantity_step": 0.001,
    "min_quantity": 0.01,
    "margin": {"basis": "rate", "initial": 0.1, "maintenance": 0.05},
}


def _fine_costs() -> CostModel:
    return CostModel.zero()


def _fine_backtest(balance: float, volume: list[float], script: dict) -> Backtest:
    """0.1 contracts at 1,000 fall to 900, where equity is below maintenance (4.5)."""
    closes = [1_000.0, 1_000.0, 900.0, 900.0, 900.0, 900.0, 900.0]
    return Backtest(
        _frame(closes, volume=volume),
        _Script(script),
        cost_model=_fine_costs(),
        currency="TWD",
        initial_balance=balance,
        instrument_overrides={"TXF": _FINE_ROUTE},
        execution=ExecutionPolicy(max_bar_volume_participation_rate=0.1),
    )


def test_a_capped_reduction_leaves_a_remainder_an_order_can_fill() -> None:
    """Equity 4 needs 0.056 cut. The next bar's volume allows 0.05, which would
    leave 0.006 queued, below the 0.01 minimum and so never filled: the fill
    stops at 0.046 and the 0.01 left fills on the bar after, ending the call."""
    volume = [10.0, 10.0, 0.5, 100.0, 100.0, 100.0, 100.0]
    script = {0: [_long(0.1)], 5: [OrderIntent(action="close", symbol="TXF")]}
    result = _fine_backtest(14.0, volume, script).run()
    timestamps = sorted(_equity(result))

    assert _liquidations(result) == [
        (timestamps[3], "TXF", "reduce", pytest.approx(0.046), 900.0),
        (timestamps[4], "TXF", "reduce", pytest.approx(0.01), 900.0),
    ]
    closes = [
        (pd.Timestamp(event.ts), event.reason)
        for event in result.position_events
        if event.event_type == "close"
    ]
    assert closes == [(timestamps[6], "")]


def test_a_strategy_close_leaves_a_queued_remainder_an_order_can_fill() -> None:
    """Equity 4 needs 0.056 cut and the strategy closes 0.05 on the call's
    bar. The 0.006 still owed is below the 0.01 minimum, which no order could
    fill and would keep the account in call: 0.01 is closed instead."""
    script = {0: [_long(0.1)], 2: [OrderIntent(action="close", symbol="TXF", quantity=0.05)]}
    result = _fine_backtest(14.0, [10.0] * 7, script).run()
    timestamps = sorted(_equity(result))

    assert [
        (pd.Timestamp(event.ts), event.fill_quantity, event.reason)
        for event in result.position_events
        if event.event_type == "reduce"
    ] == [
        (timestamps[3], pytest.approx(0.05), ""),
        (timestamps[3], pytest.approx(0.01), "liquidation"),
    ]
    assert len(_events(result, "margin_call")) == 1


def test_a_strategy_close_leaves_no_remainder_below_the_minimum() -> None:
    """Closing 0.095 of 0.1 would leave 0.005, below the 0.01 minimum, which
    no order could close and a later call could not reduce: the close stops
    at 0.09 and leaves 0.01."""
    script = {0: [_long(0.1)], 1: [OrderIntent(action="close", symbol="TXF", quantity=0.095)]}
    result = Backtest(
        _frame([1_000.0] * 5, volume=10.0),
        _Script(script),
        cost_model=_fine_costs(),
        currency="TWD",
        initial_balance=1_000.0,
        instrument_overrides={"TXF": _FINE_ROUTE},
    ).run()

    assert [
        (event.event_type, event.fill_quantity, event.remaining_quantity, event.reason)
        for event in result.position_events
    ] == [
        ("open", 0.1, 0.1, ""),
        ("reduce", 0.09, 0.01, ""),
        ("close", 0.01, 0.0, "force_close"),
    ]


def test_a_target_of_zero_reached_over_two_bars_closes_the_whole_position() -> None:
    """A target of zero sells 0.085 of 0.099 on a bar with volume for that, and
    the 0.014 still to go on the next: what is left to sell stays on the step
    grid, so the next bar sells all of it and the residual ends."""

    class Scripted(Strategy):
        def on_bar(self, ctx: Context):
            if ctx.period_index == 0:
                return [_long(0.099)]
            if ctx.period_index == 1:
                return PortfolioWeights({"TXF": 0.0})
            return []

    result = Backtest(
        _frame([1_000.0] * 6, volume=[10.0, 0.85, 10.0, 10.0, 10.0, 10.0]),
        Scripted(),
        cost_model=_fine_costs(),
        currency="TWD",
        initial_balance=1_000.0,
        instrument_overrides={"TXF": _FINE_ROUTE},
        execution=ExecutionPolicy(
            max_bar_volume_participation_rate=0.1,
            rebalance_residual_policy="defer_symbols",
            max_rebalance_delay_bars=3,
        ),
    ).run()
    timestamps = sorted(_equity(result))

    assert [
        (pd.Timestamp(event.ts), event.event_type, event.fill_quantity, event.remaining_quantity)
        for event in result.position_events
    ] == [
        (timestamps[1], "open", 0.099, 0.099),
        (timestamps[2], "reduce", 0.085, 0.014),
        (timestamps[3], "close", 0.014, 0.0),
    ]


def test_the_end_of_run_close_leaves_a_remainder_an_order_could_close() -> None:
    """The final bar's volume allows 0.095 of 0.1: closing that would leave
    0.005, below the 0.01 minimum, so the end-of-run close stops at 0.09 and
    reports 0.01 still open, as every reduction does."""
    result = Backtest(
        _frame([1_000.0] * 5, volume=[10.0, 10.0, 10.0, 10.0, 0.95]),
        _Script({0: [_long(0.1)]}),
        cost_model=_fine_costs(),
        currency="TWD",
        initial_balance=1_000.0,
        instrument_overrides={"TXF": _FINE_ROUTE},
        execution=ExecutionPolicy(max_bar_volume_participation_rate=0.1),
    ).run()

    closes = [event for event in result.position_events if event.reason == "force_close"]
    assert [(event.fill_quantity, event.remaining_quantity) for event in closes] == [(0.09, 0.01)]
    [incomplete] = [
        event
        for event in result.runtime_events
        if event.detail.get("reason") == "force_close_incomplete"
    ]
    assert incomplete.detail["remaining_quantity"] == 0.01


def test_a_full_reduction_after_partial_closes_takes_the_whole_position() -> None:
    """0.099 less a close of 0.085 is 0.013999999999999999 in binary floats.
    Rounded down to the 0.001 step, the call's full reduction would close
    0.013 and leave dust below the 0.01 minimum that no order fills, keeping
    the account in call for good: the position holds 0.014 and is closed whole."""
    closes = [1_000.0, 1_000.0, 1_000.0, 300.0, 300.0, 300.0]
    script = {
        0: [_long(0.099)],
        1: [OrderIntent(action="close", symbol="TXF", quantity=0.085)],
    }
    result = Backtest(
        _frame(closes, volume=10.0),
        _Script(script),
        cost_model=_fine_costs(),
        currency="TWD",
        initial_balance=10.0,
        instrument_overrides={"TXF": _FINE_ROUTE},
        execution=ExecutionPolicy(max_bar_volume_participation_rate=0.1),
    ).run()
    timestamps = sorted(_equity(result))

    assert _liquidations(result) == [(timestamps[4], "TXF", "close", 0.014, 300.0)]
    assert [pd.Timestamp(call.ts) for call in _events(result, "margin_call")] == [timestamps[3]]


def test_a_reduction_that_would_leave_less_than_an_order_closes_the_position() -> None:
    """Equity 0.4 needs 0.096 of 0.1 cut: the 0.004 left could never be closed,
    so the whole position goes."""
    volume = [10.0] * 7
    result = _fine_backtest(10.4, volume, {0: [_long(0.1)]}).run()
    timestamps = sorted(_equity(result))

    assert _liquidations(result) == [(timestamps[3], "TXF", "close", 0.1, 900.0)]


def test_a_capped_full_close_leaves_a_remainder_an_order_can_fill() -> None:
    """The call closes all 0.1 (0.004 left would be too small to order), but
    the next bar's volume allows 0.095, which would leave 0.005: the fill
    stops at 0.09 and the last 0.01 fills on the bar after."""
    volume = [10.0, 10.0, 0.95, 10.0, 10.0, 10.0, 10.0]
    result = _fine_backtest(10.4, volume, {0: [_long(0.1)]}).run()
    timestamps = sorted(_equity(result))

    assert _liquidations(result) == [
        (timestamps[3], "TXF", "reduce", pytest.approx(0.09), 900.0),
        (timestamps[4], "TXF", "close", pytest.approx(0.01), 900.0),
    ]


def test_a_capped_stop_leaves_a_remainder_an_order_can_fill() -> None:
    """A stop whose bar allows 0.095 of 0.1 would leave 0.005, below the 0.01
    minimum: it fills 0.09 and the last 0.01 on the next bar."""
    closes = [1_000.0, 1_000.0, (1_000.0, 1_000.0, 940.0, 950.0), 950.0, 950.0, 950.0]
    result = Backtest(
        _frame(closes, volume=[10.0, 0.95, 10.0, 10.0, 10.0, 10.0]),
        _Script({0: [_long(0.1, stop_price=960.0)]}),
        cost_model=_fine_costs(),
        currency="TWD",
        initial_balance=1_000.0,
        instrument_overrides={"TXF": _FINE_ROUTE},
        execution=ExecutionPolicy(max_bar_volume_participation_rate=0.1),
    ).run()
    timestamps = sorted(_equity(result))

    stops = [
        (pd.Timestamp(event.ts), event.event_type, event.fill_quantity)
        for event in result.position_events
        if event.reason == "stop_loss"
    ]
    assert stops == [
        (timestamps[2], "reduce", pytest.approx(0.09)),
        (timestamps[3], "close", pytest.approx(0.01)),
    ]


def test_a_tiny_deficit_still_queues_a_reduction_that_can_fill() -> None:
    """A deficit worth less than the engine's quantity resolution in units
    still reduces, by more than that resolution, rather than leaving the
    account below maintenance with nothing queued."""
    from librae.core.margin import evaluate_margin
    from librae.core.strategy import PositionState

    costs = CostModel.zero()
    price, quantity = 1e8, 0.001
    position = PositionState(
        symbol="BIG",
        side="long",
        entry_price=price,
        quantity=quantity,
        entry_at=datetime(2026, 1, 1, tzinfo=UTC),
        periods_held=1,
        entry_commission=0.0,
        entry_slippage=0.0,
        entry_tax=0.0,
        total_entry_cost=price * quantity,
    )
    # Equity is 0.001 below both requirements (20,000): a cut of 5e-11 units.
    evaluation = evaluate_margin(
        20_000.0 - 0.001,
        {"BIG": position},
        prices={"BIG": price},
        get_cost_model=lambda _symbol: costs,
        is_spot=lambda _symbol: False,
        get_margin=margin_of(rate_margin(0.2, 0.2)),
        at=datetime(2026, 1, 1, tzinfo=UTC),
        round_up_quantity=lambda _symbol, value: value,
        in_margin_call=False,
    )

    assert evaluation.account.below_maintenance
    assert evaluation.reductions.get("BIG", 0.0) > 1e-9
    assert evaluation.in_margin_call


def test_a_pure_price_drop_reduces_a_five_times_perpetual_long() -> None:
    """500 at 100 on 10,000 uses all available margin. At 80.3 equity (150) is below
    maintenance (0.004 of 40,150): the long is cut to what 150 margins, not
    closed at a level of its own."""
    timestamps = pd.date_range("2026-01-01", periods=6, freq="h", tz="UTC")
    closes = [100.0, 100.0, 80.3, 80.3, 80.3, 80.3]
    data = pd.DataFrame(
        {
            "open": closes,
            "high": closes,
            "low": closes,
            "close": closes,
            "volume": 1e6,
            "funding_rate": 0.0,
            "funding_settled_at": timestamps,
        },
        index=pd.MultiIndex.from_arrays([["PERP"] * 6, timestamps], names=["symbol", "datetime"]),
    )
    result = Backtest(
        data,
        _Script({0: [_long(500.0, symbol="PERP")]}),
        cost_model=CostModel.zero(),
        currency="USDT",
        initial_balance=10_000.0,
        instrument_overrides=declare_instruments(
            data, currency="USDT", instrument_type="contract_perpetual", margin=_PERP_MARGIN
        ),
    ).run()

    remaining = 150.0 / (0.2 * 80.3)
    assert _liquidations(result) == [
        (timestamps[3], "PERP", "reduce", pytest.approx(500.0 - remaining), 80.3)
    ]
    [call] = _events(result, "margin_call")
    assert pd.Timestamp(call.ts) == timestamps[2]
    assert call.detail["equity"] == pytest.approx(150.0)


# ---------------------------------------------------------------------------
# Simulated account states
# ---------------------------------------------------------------------------


def test_a_simulated_bankruptcy_flattens_halts_and_stores_the_bankrupt_kpis() -> None:
    """A gap from 20,000 to 12,000 takes three contracts' equity below zero on
    a bar with no fill: the account is halted with every position queued, the
    stored KPIs are refreshed on that bar, and the exits fill at the next open."""
    simulation = _Simulation(
        _Script({0: [_long(3)], 3: [_long(1)]}),
        closes=[20_000.0, 20_000.0, 20_000.0, 12_000.0, 12_000.0],
    )
    refreshed: list = []
    simulation.trader._on_performance = lambda *_args: refreshed.append(
        simulation.trader._prev_equity_ts
    )
    simulation.poll_through(4)

    assert simulation.trader._halted is True
    assert simulation.trader._positions["TXF"].pending_market_exit_reason == "liquidation"
    assert refreshed[-1:] == [_SIM_STARTS[3]]
    calls = [e for e in simulation.runtime_events if e.event_type == "margin_call"]
    assert [(pd.Timestamp(e.ts), e.detail["bankrupt"]) for e in calls] == [(_SIM_STARTS[3], True)]
    simulation.poll_through(5)
    assert [
        (pd.Timestamp(event.ts), event.event_type, event.fill_quantity, event.reason)
        for event in simulation.position_events
    ][-1] == (_SIM_STARTS[4], "close", 3.0, "liquidation")


def test_a_failing_event_sink_does_not_undo_a_simulated_margin_call() -> None:
    """The call's state lands before its events, and a sink that raises is
    logged rather than failing the cycle."""
    simulation = _Simulation(_Script(_SIM_SCRIPT))

    def refuse(event) -> None:
        if event.event_type in ("margin_call", "decision_skipped"):
            raise RuntimeError("sink down")
        simulation.runtime_events.append(event)

    simulation.trader._on_runtime_event = refuse
    simulation.poll_through(4)

    assert simulation.trader._margin_call_active is True
    assert simulation.trader._positions["TXF"].pending_market_exit_quantity == 2.0
    assert simulation.trader._pending_decision == []


def test_a_halt_ends_a_simulated_margin_call() -> None:
    """A halt's exits take every position, as a backtest's drawdown halt does,
    so the account is no longer in call, nor after a reset."""
    simulation = _Simulation(_Script(_SIM_SCRIPT))
    simulation.poll_through(4)
    assert simulation.trader._margin_call_active is True

    simulation.trader._flatten_account_and_halt(
        _SIM_STARTS[3].to_pydatetime(),
        reason="drawdown_breach",
        title="Max Drawdown Breach",
        detail="drawdown",
    )

    assert simulation.trader._halted is True
    assert simulation.trader._margin_call_active is False
    assert simulation.trader._snapshot_state().margin_call_active is False


def test_a_reset_halt_keeps_the_margin_call_whose_reduction_is_still_queued() -> None:
    """An operator halt queues no exits of its own, so a margin call's
    reduction is still queued when the halt is reset: the account is still
    in that call, not free to trade around it."""
    from tests.engine.live_factories import with_run_leases

    simulation = _Simulation(_Script(_SIM_SCRIPT))
    simulation.poll_through(4)
    trader = with_run_leases(simulation.trader)

    trader.halt("operator review")
    assert trader._margin_call_active is False
    trader.reset_halt()

    assert trader._halted is False
    assert trader._positions["TXF"].pending_market_exit_reason == "liquidation"
    assert trader._margin_call_active is True


def test_a_filled_reduction_leaves_no_exit_decision_time_behind() -> None:
    """Once the queued reduction fills, the position keeps no record of when
    an exit it no longer owes was decided."""
    simulation = _Simulation(_Script(_SIM_SCRIPT))
    simulation.poll_through(4)
    assert set(simulation.trader._market_exit_decided_at) == {"TXF"}

    simulation.poll_through(5)

    assert simulation.trader._positions["TXF"].pending_market_exit_reason is None
    assert simulation.trader._market_exit_decided_at == {}
