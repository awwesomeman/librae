"""Execution facts: how much of a backtest result rests on assumptions.

Each fact is counted from the run's own fills and cost resolution, attached to
the output, and logged with the run; a non-zero value is a warning only.
"""

from __future__ import annotations

import logging

import numpy as np
import pandas as pd
import pytest
from librae.backtest.engine import Backtest
from librae.backtest.schema import ExecutionFacts
from librae.core.cost_model import CostModel, cost_source
from librae.core.strategy import OrderIntent, Strategy

from tests.conftest import make_test_cfg
from tests.engine.live_factories import _test_cfg

HOURS = pd.date_range("2025-01-01", periods=10, freq="h", tz="UTC")


def _frame(symbols: tuple[str, ...], **columns) -> pd.DataFrame:
    index = pd.MultiIndex.from_product([list(symbols), HOURS], names=["symbol", "datetime"])
    return pd.DataFrame(
        {
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.0,
            "volume": 1_000.0,
            **columns,
        },
        index=index,
    )


def _equity_config(symbols: tuple[str, ...], **overrides):
    # Equity spot: shortable, and its costs come from the us_equity market
    # unless an override sets one. A multiplier is not a cost.
    overrides.setdefault(
        "symbol_cost_overrides", {symbol: {"multiplier": 1.0} for symbol in symbols}
    )
    return _test_cfg(
        mode="backtest",
        symbols=list(symbols),
        instrument_overrides={
            symbol: {"market": "us_equity", "currency": "USDT"} for symbol in symbols
        },
        **overrides,
    )


class _Script(Strategy):
    """Returns the intents listed for each bar."""

    def __init__(self, script: dict[pd.Timestamp, list[OrderIntent]]) -> None:
        self._script = script

    def on_bar(self, ctx):
        return list(self._script.get(ctx.ts, []))


def _run(strategy, data, **kwargs):
    backtest = Backtest(data, strategy, **kwargs)
    backtest.run()
    return backtest.build_output()


def _long_then_close(symbol: str = "AAA") -> _Script:
    return _Script(
        {
            HOURS[2]: [OrderIntent(action="long", symbol=symbol, quantity=1.0)],
            HOURS[5]: [OrderIntent(action="close", symbol=symbol)],
        }
    )


def test_a_round_trip_with_its_own_costs_has_no_warnings(caplog) -> None:
    data = _frame(("AAA",))
    with caplog.at_level(logging.INFO, logger="librae.backtest.engine"):
        output = _run(
            _long_then_close(),
            data,
            config=_equity_config(("AAA",)),
            cost_model=CostModel.zero(),
        )

    assert output.execution_facts == ExecutionFacts(
        same_bar_fills=0,
        default_cost_share=0.0,
        unborrowed_short_bars=0,
        multi_fill_bars=0,
    )
    facts_logs = [record for record in caplog.records if "Execution facts" in record.message]
    assert [record.levelno for record in facts_logs] == [logging.INFO]


def test_a_position_closed_by_the_end_of_the_run_fills_on_the_bar_it_was_decided() -> None:
    data = _frame(("AAA",))
    strategy = _Script({HOURS[2]: [OrderIntent(action="long", symbol="AAA", quantity=1.0)]})

    output = _run(strategy, data, config=_equity_config(("AAA",)), cost_model=CostModel.zero())

    assert output.execution_facts.same_bar_fills == 1


def test_default_cost_share_weights_fills_by_traded_value() -> None:
    """AAA sets its own commission; BBB's costs are all the market's defaults.

    A multiplier override is not a cost, so BBB still counts as default-priced.
    """
    data = _frame(("AAA", "BBB"))
    strategy = _Script(
        {
            HOURS[2]: [
                OrderIntent(action="long", symbol="AAA", quantity=1.0),
                OrderIntent(action="long", symbol="BBB", quantity=3.0),
            ]
        }
    )
    config = _equity_config(
        ("AAA", "BBB"),
        symbol_cost_overrides={
            "AAA": {"multiplier": 1.0, "commission_rate": 0.0},
            "BBB": {"multiplier": 1.0},
        },
    )

    output = _run(strategy, data, config=config)

    assert output.execution_facts.default_cost_share == pytest.approx(0.75)


def test_default_cost_share_is_none_when_nothing_traded() -> None:
    output = _run(
        _Script({}),
        _frame(("AAA",)),
        config=_equity_config(("AAA",)),
    )

    assert output.execution_facts.default_cost_share is None


def test_cost_source_names_the_layer_that_set_a_cost() -> None:
    config = make_test_cfg(symbols=["BTCUSDT"])

    assert cost_source(config, "BTCUSDT") == "market_default"
    assert cost_source(config, "BTCUSDT", override=CostModel.zero()) == "explicit"
    assert (
        cost_source(
            make_test_cfg(symbols=["BTCUSDT"], cost_overrides={"slippage_ticks": 2.0}),
            "BTCUSDT",
        )
        == "run_override"
    )
    assert (
        cost_source(
            make_test_cfg(
                symbols=["BTCUSDT"],
                cost_overrides={"slippage_ticks": 2.0},
                symbol_cost_overrides={"BTCUSDT": {"tax_rate": 0.0}},
            ),
            "BTCUSDT",
        )
        == "symbol_override"
    )
    assert (
        cost_source(
            make_test_cfg(symbols=["BTCUSDT"], cost_overrides={"tick_size": 0.1}),
            "BTCUSDT",
        )
        == "market_default"
    )


def test_a_spot_short_held_without_a_borrow_rate_is_counted_per_bar(caplog) -> None:
    strategy = _Script(
        {
            HOURS[2]: [OrderIntent(action="short", symbol="AAA", quantity=1.0)],
            HOURS[5]: [OrderIntent(action="close", symbol="AAA")],
        }
    )

    with caplog.at_level(logging.INFO, logger="librae.backtest.engine"):
        output = _run(
            strategy, _frame(("AAA",)), config=_equity_config(("AAA",)), cost_model=CostModel.zero()
        )

    # Opened at HOURS[3]'s open, closed at HOURS[6]'s: held over HOURS[3..5].
    assert output.execution_facts.unborrowed_short_bars == 3
    facts_logs = [record for record in caplog.records if "Execution facts" in record.message]
    assert [record.levelno for record in facts_logs] == [logging.WARNING]
    assert "unborrowed_short_bars=3" in facts_logs[0].message


def test_a_short_whose_bars_carry_a_borrow_rate_is_not_counted() -> None:
    strategy = _Script(
        {
            HOURS[2]: [OrderIntent(action="short", symbol="AAA", quantity=1.0)],
            HOURS[5]: [OrderIntent(action="close", symbol="AAA")],
        }
    )
    data = _frame(("AAA",), borrow_rate=np.full(len(HOURS), 0.0001))

    output = _run(strategy, data, config=_equity_config(("AAA",)), cost_model=CostModel.zero())

    assert output.execution_facts.unborrowed_short_bars == 0


def test_a_reversal_fills_twice_on_one_bar() -> None:
    strategy = _Script(
        {
            HOURS[2]: [OrderIntent(action="long", symbol="AAA", quantity=1.0)],
            HOURS[4]: [
                OrderIntent(action="close", symbol="AAA"),
                OrderIntent(action="short", symbol="AAA", quantity=1.0),
            ],
            HOURS[6]: [OrderIntent(action="close", symbol="AAA")],
        }
    )

    output = _run(
        strategy, _frame(("AAA",)), config=_equity_config(("AAA",)), cost_model=CostModel.zero()
    )

    assert output.execution_facts.multi_fill_bars == 1


def test_execution_facts_are_serialized_with_the_output() -> None:
    output = _run(
        _long_then_close(),
        _frame(("AAA",)),
        config=_equity_config(("AAA",)),
        cost_model=CostModel.zero(),
    )

    assert output.to_dict()["execution_facts"] == {
        "same_bar_fills": 0,
        "default_cost_share": 0.0,
        "unborrowed_short_bars": 0,
        "multi_fill_bars": 0,
    }


def test_a_contract_roll_is_not_counted_as_several_fills_on_one_bar() -> None:
    from tests.engine.test_futures_roll import HOLD, NOV, _backtest, _spliced

    backtest, result, _ = _backtest(
        _spliced(NOV, {"TX202611": 20_000.0, "TX202612": 19_850.0}), HOLD
    )

    assert [event.reason for event in result.position_events].count("roll") == 2
    assert backtest.build_output().execution_facts.multi_fill_bars == 0


def test_a_futures_short_borrows_nothing_and_is_not_counted() -> None:
    from tests.engine.test_futures_roll import NOV, SYMBOL, _backtest, _spliced

    short = OrderIntent(action="short", symbol=SYMBOL, quantity=2.0)
    backtest, _, _ = _backtest(
        _spliced(NOV, {"TX202611": 20_000.0, "TX202612": 19_850.0}), {NOV[0]: [short]}
    )

    assert backtest.build_output().execution_facts.unborrowed_short_bars == 0
