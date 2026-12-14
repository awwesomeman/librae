"""A backtest's per-symbol features are computed as sim computes them."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from librae import Backtest
from librae.core.cost_model import CostModel
from librae.core.run_config import ExecutionPolicy
from librae.core.strategy import Context, OrderIntent, Strategy
from librae.db.timescale_writer import _extract_signals
from librae.live.engine import LiveTrader
from librae.testing import validate_feature_warmup

from tests.conftest import make_test_cfg

WARMUP = 5
SYMBOL = "SYM"
INSTRUMENTS = {SYMBOL: {"instrument_type": "spot", "currency": "USDT", "calendar_id": "24/7"}}


def _ema(history: pd.DataFrame) -> pd.DataFrame:
    """An EMA whose memory is far longer than the warmup window."""
    featured = history.copy()
    featured["ema"] = featured["close"].ewm(span=40, adjust=False).mean()
    featured["entry_signal"] = (featured["close"] > featured["ema"]).astype(float)
    return featured


def _bars(count: int = 60) -> pd.DataFrame:
    index = pd.date_range("2026-01-01T00:00Z", periods=count, freq="h", name="datetime")
    closes = 100.0 + np.cumsum(np.random.default_rng(7).normal(0.0, 1.0, count))
    frame = pd.DataFrame(
        {
            "open": closes - 0.1,
            "high": closes + 0.5,
            "low": closes - 0.5,
            "close": closes,
            "volume": 1_000.0,
        },
        index=index,
    )
    return pd.concat({SYMBOL: frame}, names=["symbol", "datetime"])


def _config(mode: str):
    return make_test_cfg(
        mode=mode,
        symbols=[SYMBOL],
        instrument_overrides=INSTRUMENTS,
        symbol_cost_overrides={SYMBOL: {"multiplier": 1.0}},
        execution=ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=WARMUP),
    )


class _Record(Strategy):
    """Goes long on the feature's signal and flat without it, recording every call."""

    def __init__(self) -> None:
        self.calls: list[Context] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        self.calls.append(ctx)
        held = bool(ctx.positions)
        if ctx.bar["entry_signal"] and not held:
            return [OrderIntent(action="long", quantity=1.0)]
        if not ctx.bar["entry_signal"] and held:
            return [OrderIntent(action="close")]
        return []


def _emas(strategy: _Record) -> dict[pd.Timestamp, float]:
    return {pd.Timestamp(ctx.ts): ctx.bar["ema"] for ctx in strategy.calls}


def _sim(data: pd.DataFrame) -> _Record:
    """Sim polled a minute after each bar closes."""
    strategy = _Record()
    frame = data.xs(SYMBOL, level="symbol").reset_index(names="ts")
    starts = data.index.get_level_values("datetime")
    clock = {"now": starts[0].to_pydatetime()}
    trader = LiveTrader(
        strategy,
        _ema,
        config=_config("sim"),
        adapter={SYMBOL: lambda *_args, **_kwargs: frame.copy()},
        cost_model=CostModel.zero(),
        clock=lambda: clock["now"],
    )
    for start in starts:
        clock["now"] = (start + pd.Timedelta(hours=1, minutes=1)).to_pydatetime()
        trader._poll_cycle()
    return strategy


def test_backtest_feature_fn_computes_each_bar_on_the_window_sim_uses() -> None:
    data = _bars()
    sim = _sim(data)
    sim_emas = _emas(sim)
    assert len(sim_emas) >= len(data) - WARMUP

    windowed = _Record()
    backtest = Backtest(
        data, windowed, config=_config("backtest"), cost_model=CostModel.zero(), feature_fn=_ema
    )
    backtest.run()
    windowed_emas = _emas(windowed)
    assert {ts: windowed_emas[ts] for ts in sim_emas} == sim_emas
    recorded = backtest.features.xs(SYMBOL, level="symbol")
    assert recorded.index.equals(pd.DatetimeIndex(sorted(windowed_emas), name="datetime"))
    assert {ts: recorded.at[ts, "ema"] for ts in sim_emas} == sim_emas
    # Sim gives a plain feature_fn strategy neither; replaying only to window
    # the features adds neither here.
    assert all(ctx.market_data is None and ctx.decision_at is None for ctx in sim.calls)
    assert all(ctx.market_data is None and ctx.decision_at is None for ctx in windowed.calls)

    precomputed = _Record()
    Backtest(_ema(data), precomputed, config=_config("backtest"), cost_model=CostModel.zero()).run()
    precomputed_emas = _emas(precomputed)
    # Only where the window still reaches the first bar do the two agree.
    first_full_window = data.index.get_level_values("datetime")[WARMUP - 1]
    assert [ts for ts in sim_emas if precomputed_emas[ts] != sim_emas[ts]] == [
        ts for ts in sim_emas if ts > first_full_window
    ]
    # The offline check flags exactly this whole-history divergence.
    with pytest.raises(ValueError, match="differ between the full history"):
        validate_feature_warmup(_ema, data, WARMUP)


def test_recorded_features_carry_the_signals_the_strategy_read() -> None:
    data = _bars()
    strategy = _Record()
    backtest = Backtest(
        data, strategy, config=_config("backtest"), cost_model=CostModel.zero(), feature_fn=_ema
    )
    with pytest.raises(RuntimeError, match="Call run"):
        _ = backtest.features
    backtest.run()

    _, signals = _extract_signals(backtest.features, SYMBOL)
    read = {pd.Timestamp(ctx.ts) for ctx in strategy.calls if ctx.bar["entry_signal"]}
    assert set(signals.index) == read
    assert "available_at" not in backtest.features.columns


def test_features_are_recorded_only_when_the_backtest_computes_them() -> None:
    backtest = Backtest(
        _ema(_bars()), _Record(), config=_config("backtest"), cost_model=CostModel.zero()
    )
    backtest.run()
    with pytest.raises(ValueError, match="recorded only when"):
        _ = backtest.features


def test_feature_fn_refuses_a_second_feature_source_or_no_subscriptions() -> None:
    data = _bars()
    with pytest.raises(ValueError, match="at most one of feature_fn and batch_feature_fn"):
        Backtest(
            data,
            _Record(),
            config=_config("backtest"),
            cost_model=CostModel.zero(),
            feature_fn=_ema,
            batch_feature_fn=lambda _batch: {},
        )
    with pytest.raises(ValueError, match="feature_fn requires primary_subscriptions"):
        Backtest(data, _Record(), cost_model=CostModel.zero(), feature_fn=_ema)
    with pytest.raises(TypeError, match="feature_fn must be callable"):
        Backtest(data, _Record(), cost_model=CostModel.zero(), feature_fn=1)
