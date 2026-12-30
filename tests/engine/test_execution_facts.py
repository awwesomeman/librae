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
from librae.core.cost_model import CostModel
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


# Every pricing field set for the symbol itself: nothing left to market defaults.
OWN_COSTS = {
    "multiplier": 1.0,
    "commission_rate": 0.0,
    "min_commission": 0.0,
    "commission_per_contract": 0.0,
    "tax_rate": 0.0,
    "slippage_ticks": 0.0,
    "tick_size": 0.01,
    "volume_impact_ticks": 0.0,
}


def _facts_logs(caplog) -> list[logging.LogRecord]:
    return [record for record in caplog.records if "Execution facts" in record.message]


def _long_then_close(symbol: str = "AAA") -> _Script:
    return _Script(
        {
            HOURS[2]: [OrderIntent(action="long", symbol=symbol, quantity=1.0)],
            HOURS[5]: [OrderIntent(action="close", symbol=symbol)],
        }
    )


def test_a_round_trip_with_its_own_costs_has_no_warnings(caplog) -> None:
    with caplog.at_level(logging.INFO, logger="librae.backtest.engine"):
        output = _run(
            _long_then_close(),
            _frame(("AAA",)),
            config=_equity_config(("AAA",)),
            cost_model=CostModel.zero(),
        )

    assert output.execution_facts == ExecutionFacts(
        default_cost_share=0.0,
        unborrowed_short_bars=0,
    )
    assert [record.levelno for record in _facts_logs(caplog)] == [logging.INFO]


def test_a_run_ending_with_an_open_position_has_no_warnings(caplog) -> None:
    """Closing at the end of the data is the backtest window, not an assumption."""
    strategy = _Script({HOURS[2]: [OrderIntent(action="long", symbol="AAA", quantity=1.0)]})

    with caplog.at_level(logging.INFO, logger="librae.backtest.engine"):
        _run(
            strategy, _frame(("AAA",)), config=_equity_config(("AAA",)), cost_model=CostModel.zero()
        )

    assert [record.levelno for record in _facts_logs(caplog)] == [logging.INFO]


def test_a_reversal_at_the_open_has_no_warnings(caplog) -> None:
    """Both legs fill at one open in a known order, so nothing is assumed."""
    strategy = _Script(
        {
            HOURS[2]: [OrderIntent(action="long", symbol="AAA", quantity=1.0)],
            HOURS[4]: [
                OrderIntent(action="close", symbol="AAA"),
                OrderIntent(action="short", symbol="AAA", quantity=1.0),
            ],
            HOURS[5]: [OrderIntent(action="close", symbol="AAA")],
        }
    )

    with caplog.at_level(logging.INFO, logger="librae.backtest.engine"):
        _run(
            strategy, _frame(("AAA",)), config=_equity_config(("AAA",)), cost_model=CostModel.zero()
        )

    # The short is held over HOURS[5] without a borrow rate; nothing else warns.
    (record,) = _facts_logs(caplog)
    assert "unborrowed_short_bars=1" in record.message
    assert "multi_fill" not in record.message and "same_bar" not in record.message


def test_default_cost_share_weights_fills_by_traded_value() -> None:
    """AAA sets every pricing field; BBB sets one fee and leaves the rest to the market."""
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
        symbol_cost_overrides={"AAA": OWN_COSTS, "BBB": {"multiplier": 1.0, "tax_rate": 0.0}},
    )

    output = _run(strategy, data, config=config)

    assert output.execution_facts.default_cost_share == pytest.approx(0.75)


def test_default_cost_share_is_none_when_nothing_traded() -> None:
    output = _run(_Script({}), _frame(("AAA",)), config=_equity_config(("AAA",)))

    assert output.execution_facts.default_cost_share is None


@pytest.mark.parametrize("mode", ["backtest", "sim", "live"])
def test_a_crypto_round_trip_pays_its_default_slippage_on_traded_value(mode) -> None:
    """A live config too: a backtest's fills are simulated whatever mode it is for."""
    config = make_test_cfg(mode=mode, symbols=["BTCUSDT"])

    output = _run(_long_then_close("BTCUSDT"), _frame(("BTCUSDT",)), config=config)

    fills = output.position_events
    assert len(fills) == 2
    for fill in fills:
        assert fill.slippage == pytest.approx(0.0005 * fill.price * fill.fill_quantity)


def test_every_symbol_of_a_live_config_pays_the_simulated_default_in_a_backtest() -> None:
    symbols = ("BTCUSDT", "ETHUSDT")
    config = _test_cfg(
        mode="live",
        symbols=list(symbols),
        symbol_cost_overrides={"ETHUSDT": {"multiplier": 1.0}},
    )
    strategy = _Script(
        {HOURS[2]: [OrderIntent(action="long", symbol=each, quantity=1.0) for each in symbols]}
    )

    output = _run(strategy, _frame(symbols), config=config)

    paid = {fill.symbol: fill.slippage for fill in output.position_events}
    assert paid == pytest.approx(dict.fromkeys(symbols, 0.05))


def test_market_default_cost_fields_follow_the_cost_resolution() -> None:
    from librae.core.cost_model import market_default_cost_fields

    plain = market_default_cost_fields(make_test_cfg(symbols=["BTCUSDT"]), "BTCUSDT")
    assert "multiplier" not in plain
    assert {"commission_rate", "slippage_rate", "tick_size", "commission_per_contract"} <= plain

    one_fee = market_default_cost_fields(
        make_test_cfg(symbols=["BTCUSDT"], symbol_cost_overrides={"BTCUSDT": {"tax_rate": 0.0}}),
        "BTCUSDT",
    )
    assert one_fee == plain - {"tax_rate"}

    run_wide = market_default_cost_fields(
        make_test_cfg(symbols=["BTCUSDT"], cost_overrides={"tick_size": 0.1}), "BTCUSDT"
    )
    assert run_wide == plain - {"tick_size"}

    own_slippage = market_default_cost_fields(
        make_test_cfg(symbols=["BTCUSDT"], cost_overrides={"slippage_ticks": 1.0}), "BTCUSDT"
    )
    assert own_slippage == plain - {"slippage_ticks", "slippage_rate"}

    own = market_default_cost_fields(
        make_test_cfg(symbols=["BTCUSDT"], symbol_cost_overrides={"BTCUSDT": OWN_COSTS}),
        "BTCUSDT",
    )
    assert own == frozenset()


def test_a_product_fee_is_not_a_market_default() -> None:
    from librae.core.cost_model import market_default_cost_fields

    from tests.engine.test_futures_roll import _config

    fields = market_default_cost_fields(_config(), "TXR1")

    assert "commission_per_contract" not in fields
    assert "slippage_ticks" in fields


def test_the_warning_names_only_default_priced_symbols_that_traded(caplog) -> None:
    strategy = _Script({HOURS[2]: [OrderIntent(action="long", symbol="AAA", quantity=1.0)]})

    with caplog.at_level(logging.INFO, logger="librae.backtest.engine"):
        _run(strategy, _frame(("AAA", "BBB")), config=_equity_config(("AAA", "BBB")))

    (record,) = _facts_logs(caplog)
    assert record.levelno == logging.WARNING
    assert "'AAA'" in record.message
    assert "'BBB'" not in record.message


def test_the_facts_are_logged_once_per_run(caplog) -> None:
    backtest = Backtest(
        _frame(("AAA",)),
        _long_then_close(),
        config=_equity_config(("AAA",)),
    )
    with caplog.at_level(logging.INFO, logger="librae.backtest.engine"):
        backtest.run()
        first = backtest.build_output()
        second = backtest.build_output()

    assert len(_facts_logs(caplog)) == 1
    assert first.execution_facts == second.execution_facts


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
    (record,) = _facts_logs(caplog)
    assert record.levelno == logging.WARNING
    assert "unborrowed_short_bars=3" in record.message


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


def test_a_futures_short_borrows_nothing_and_is_not_counted() -> None:
    from tests.engine.test_futures_roll import NOV, SYMBOL, _backtest, _spliced

    short = OrderIntent(action="short", symbol=SYMBOL, quantity=2.0)
    backtest, _, _ = _backtest(
        _spliced(NOV, {"TX202611": 20_000.0, "TX202612": 19_850.0}), {NOV[0]: [short]}
    )

    assert backtest.build_output().execution_facts.unborrowed_short_bars == 0


def test_execution_facts_are_serialized_with_the_output() -> None:
    output = _run(
        _long_then_close(),
        _frame(("AAA",)),
        config=_equity_config(("AAA",)),
        cost_model=CostModel.zero(),
    )

    assert output.to_dict()["execution_facts"] == {
        "default_cost_share": 0.0,
        "unborrowed_short_bars": 0,
    }
