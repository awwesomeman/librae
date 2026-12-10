"""Tests for Backtest.build_output() — Step 10 of the refactor plan."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest
from librae.backtest.engine import Backtest
from librae.backtest.schema import BacktestOutput, StrategyMetrics
from librae.core.cost_model import CostModel
from librae.core.metrics import summarize_performance
from librae.core.strategy import OrderIntent, Strategy

from tests.conftest import FULL_MARGIN_DECLARATION, make_test_cfg

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_df(n: int = 50, symbol: str = "BTCUSDT") -> pd.DataFrame:
    close = 100.0 + np.cumsum(np.random.default_rng(42).normal(0.2, 1, n))
    dt = pd.date_range("2025-01-01", periods=n, freq="h", tz="UTC")
    idx = pd.MultiIndex.from_arrays(
        [[symbol] * n, dt],
        names=["symbol", "datetime"],
    )
    return pd.DataFrame(
        {
            "open": close,
            "high": close * 1.001,
            "low": close * 0.999,
            "close": close,
            "volume": np.full(n, 100.0),
        },
        index=idx,
    )


class BuyBar5CloseBar15(Strategy):
    def on_bar(self, ctx):
        if ctx.period_index == 5 and ctx.symbol not in ctx.positions:
            return [OrderIntent(action="long", symbol=ctx.symbol)]
        if ctx.period_index == 15 and ctx.symbol in ctx.positions:
            return [OrderIntent(action="close", symbol=ctx.symbol)]
        return []


class HoldStrategy(Strategy):
    def on_bar(self, ctx):
        return []


class BuyBar5AndHold(Strategy):
    def on_bar(self, ctx):
        if ctx.period_index == 5 and ctx.symbol not in ctx.positions:
            return [OrderIntent(action="long", symbol=ctx.symbol)]
        return []


class LongThenReverseWhileOpen(Strategy):
    """Requests the opposite side while already long — a skipped decision."""

    def on_bar(self, ctx):
        if ctx.period_index == 5 and ctx.symbol not in ctx.positions:
            return [OrderIntent(action="long", symbol=ctx.symbol)]
        if ctx.period_index == 10:
            return [OrderIntent(action="short", symbol=ctx.symbol)]
        return []


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestBuildOutputValid:
    """build_output() produces a valid BacktestOutput."""

    def test_returns_backtest_output(self) -> None:
        df = _make_df()
        bt = Backtest(
            df,
            BuyBar5CloseBar15(),
            data_source="test",
            cost_model=CostModel.zero(),
            currency="USDT",
        )
        bt.run()
        output = bt.build_output()
        assert isinstance(output, BacktestOutput)

    def test_validate_passes(self) -> None:
        df = _make_df()
        bt = Backtest(
            df,
            BuyBar5CloseBar15(),
            data_source="test",
            cost_model=CostModel.zero(),
            currency="USDT",
        )
        bt.run()
        output = bt.build_output()
        output.validate()

    def test_has_run_metadata(self) -> None:
        df = _make_df()
        bt = Backtest(
            df,
            BuyBar5CloseBar15(),
            data_source="test",
            cost_model=CostModel.zero(),
            currency="USDT",
        )
        bt.run()
        output = bt.build_output()
        meta = output.run_metadata
        assert meta.run_id == bt.run_id
        assert meta.symbols == ("BTCUSDT",)
        assert meta.timeframe == "H1"
        assert meta.strategy_name == "buy_bar5_close_bar15"

    def test_explicit_strategy_name(self) -> None:
        df = _make_df()
        bt = Backtest(
            df,
            BuyBar5CloseBar15(),
            strategy_name="my_custom_name",
            data_source="test",
            cost_model=CostModel.zero(),
            currency="USDT",
        )
        bt.run()
        output = bt.build_output()
        assert output.run_metadata.strategy_name == "my_custom_name"

    def test_run_metadata_preserves_market_data_session_mode(self) -> None:
        df = _make_df()
        config = make_test_cfg(mode="backtest", session_mode="regular")
        bt = Backtest(df, HoldStrategy(), config=config)

        bt.run()

        assert bt.build_output().run_metadata.session_mode == "regular"

        direct = Backtest(
            df,
            HoldStrategy(),
            data_source="fixture",
            session_mode="regular",
            cost_model=CostModel.zero(),
            currency="USDT",
        )
        direct.run()
        assert direct.build_output().run_metadata.session_mode == "regular"

        with pytest.raises(ValueError, match=r"cannot override config\.session_mode"):
            Backtest(df, HoldStrategy(), config=config, session_mode="extended")

    def test_has_close_events(self) -> None:
        df = _make_df()
        bt = Backtest(
            df,
            BuyBar5CloseBar15(),
            data_source="test",
            cost_model=CostModel.zero(),
            currency="USDT",
        )
        bt.run()
        output = bt.build_output()
        close_events = [e for e in output.position_events if e.event_type == "close"]
        assert len(close_events) >= 1

    def test_has_equity_curve(self) -> None:
        df = _make_df()
        bt = Backtest(
            df,
            BuyBar5CloseBar15(),
            data_source="test",
            cost_model=CostModel.zero(),
            currency="USDT",
        )
        bt.run()
        output = bt.build_output()
        assert len(output.equity_curve) == 50

    def test_metrics_accessible(self) -> None:
        df = _make_df()
        bt = Backtest(
            df,
            BuyBar5CloseBar15(),
            data_source="test",
            cost_model=CostModel.zero(),
            currency="USDT",
        )
        bt.run()
        output = bt.build_output()
        assert isinstance(output.metrics, StrategyMetrics)
        assert isinstance(bt.metrics, StrategyMetrics)

    def test_terminal_liquidation_costs_are_in_equity_and_metrics(self) -> None:
        df = _make_df()
        cost = CostModel(
            multiplier=1.0,
            commission_rate=0.001,
            min_commission=0.0,
            slippage_ticks=0.0,
            tick_size=0.01,
            tax_rate=0.0,
        )
        bt = Backtest(
            df,
            BuyBar5AndHold(),
            initial_balance=10_000.0,
            cost_model=cost,
            data_source="test",
            record_position_snapshots=True,
            currency="USDT",
        )

        result = bt.run()
        output = bt.build_output()

        assert result.equity_curve[-1].equity == pytest.approx(result.final_equity)
        assert output.equity_curve[-1].equity == pytest.approx(result.final_equity)
        assert output.metrics.total_return == pytest.approx(
            result.final_equity / result.initial_cash - 1.0
        )
        final_ts = result.equity_curve[-1].ts
        assert all(snapshot.ts != final_ts for snapshot in result.position_snapshots)
        assert all(snapshot.ts != final_ts for snapshot in output.position_snapshots)


class TestEventRecords:
    def test_each_record_keeps_the_contract_its_fill_traded(self) -> None:
        bt = Backtest(
            _make_df(),
            BuyBar5CloseBar15(),
            data_source="test",
            cost_model=CostModel.zero(),
            currency="USDT",
        )
        result = bt.run()
        events = [
            replace(e, contract=f"TX20270{i + 1}") for i, e in enumerate(result.position_events)
        ]
        assert events

        records = bt._build_event_records(replace(result, position_events=events), "run-1")

        assert [r.contract for r in records] == [e.contract for e in events]


class TestBuildOutputBeforeRun:
    """build_output() before run() raises RuntimeError."""

    def test_raises_runtime_error(self) -> None:
        df = _make_df()
        bt = Backtest(
            df,
            HoldStrategy(),
            data_source="test",
            cost_model=CostModel.zero(),
            currency="USDT",
        )
        with pytest.raises(RuntimeError, match="Call run"):
            bt.build_output()

    def test_metrics_before_build_raises(self) -> None:
        df = _make_df()
        bt = Backtest(
            df,
            HoldStrategy(),
            data_source="test",
            cost_model=CostModel.zero(),
            currency="USDT",
        )
        bt.run()
        with pytest.raises(RuntimeError, match="build_output"):
            _ = bt.metrics


class TestPeriodMetrics:
    """Engine output keeps only generic, nonannualized period metrics."""

    def test_build_output_contains_nonannualized_period_metrics(self) -> None:
        df = _make_df()
        bt = Backtest(
            df,
            BuyBar5CloseBar15(),
            data_source="test",
            cost_model=CostModel.zero(),
            currency="USDT",
        )
        bt.run()
        output = bt.build_output()
        assert output.metrics.mean_period_return is not None
        assert output.metrics.period_volatility is not None

    def test_first_point_has_no_return_and_the_rest_summarize_to_the_run_metrics(self) -> None:
        df = _make_df()
        bt = Backtest(
            df,
            BuyBar5CloseBar15(),
            data_source="test",
            cost_model=CostModel.zero(),
            currency="USDT",
        )
        bt.run()
        output = bt.build_output()
        curve = output.equity_curve

        assert curve[0].period_return is None
        assert all(point.period_return is not None for point in curve[1:])

        returns = pd.DataFrame(
            {"run": [point.period_return for point in curve]},
            index=pd.DatetimeIndex([point.ts for point in curve]),
        ).dropna()
        summary = summarize_performance(returns)["run"]
        for name in (
            "total_return",
            "mean_period_return",
            "period_volatility",
            "period_sharpe",
            "max_drawdown",
        ):
            assert summary[name] == pytest.approx(getattr(output.metrics, name))


class TestRuntimeEvents:
    """Operationally skipped decisions reach the output, not just the logger."""

    def test_skipped_decision_is_reported(self) -> None:
        # A contract: a crypto spot short is refused before it can reach this skip.
        df = _make_df(symbol="BTCUSDT_QUARTERLY")
        df["contract"] = "BTCUSDT_260327"  # a continuous series names each bar's contract
        bt = Backtest(
            df,
            LongThenReverseWhileOpen(),
            data_source="test",
            cost_model=CostModel.zero(),
            currency="USDT",
            instrument_overrides={"BTCUSDT_QUARTERLY": {"margin": FULL_MARGIN_DECLARATION}},
        )
        bt.run()
        output = bt.build_output()

        skips = [e for e in output.runtime_events if e.event_type == "decision_skipped"]
        assert [e.detail["reason"] for e in skips] == ["opposite_side"]
        assert skips[0].symbol == "BTCUSDT_QUARTERLY"

    def test_clean_run_reports_no_events(self) -> None:
        df = _make_df()
        bt = Backtest(
            df,
            BuyBar5CloseBar15(),
            data_source="test",
            cost_model=CostModel.zero(),
            currency="USDT",
        )
        bt.run()
        assert bt.build_output().runtime_events == ()
