"""A backtest's per-symbol features are computed as sim computes them."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import numpy as np
import pandas as pd
import pytest
from librae import Backtest, MarketDataSubscription, adjust_to_held_contract
from librae.config.symbols import resolve_symbol
from librae.core.cost_model import CostModel
from librae.core.market_data import subscription_from_instrument
from librae.core.run_config import AuxiliarySubscription, DecideAt, ExecutionPolicy
from librae.core.strategy import Context, OrderIntent, Strategy
from librae.core.trading_calendar import period_close
from librae.core.utils import to_canonical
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
        signal = ctx.bar.get("entry_signal")
        if signal is None:
            return []
        if signal and not held:
            return [OrderIntent(action="long", quantity=1.0)]
        if not signal and held:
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


def test_features_are_recorded_only_for_the_trading_segment() -> None:
    data = _bars()
    strategy = _Record()
    start = data.index.get_level_values("datetime")[20]
    backtest = Backtest(
        data,
        strategy,
        config=replace(_config("backtest"), start=start.isoformat()),
        cost_model=CostModel.zero(),
        feature_fn=_ema,
    )
    backtest.run()

    recorded = backtest.features.index.get_level_values("datetime")
    assert recorded.min() == start
    assert list(recorded) == [pd.Timestamp(ctx.ts) for ctx in strategy.calls]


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


# ── The same equality on other event shapes ───────────────────────────────


def _seen(strategy: _Record) -> dict[pd.Timestamp, tuple]:
    """What each call read: its decision time, its market-data windows, and
    every symbol's features."""

    def windows(view) -> dict | None:
        if view is None:
            return None
        return {item: tuple(view.history(item).index) for item in view.subscriptions}

    return {
        pd.Timestamp(ctx.ts): (
            None if ctx.decision_at is None else pd.Timestamp(ctx.decision_at),
            windows(ctx.market_data),
            {symbol: bar["ema"] for symbol, bar in ctx.bars.items()},
        )
        for ctx in strategy.calls
    }


def _equal_where_sim_decides(
    data: pd.DataFrame,
    config,
    feature_fn,
    *,
    cost_model: CostModel | None = None,
    auxiliary: tuple | None = None,
) -> dict[pd.Timestamp, tuple]:
    """Sim polled a minute after each bar's close, each poll serving the bars
    closed by then, against ``Backtest(feature_fn=...)`` of the same bars
    starting at the first bar.

    Asserts both are called at the same times and read the same there, and
    returns what sim read. ``auxiliary`` is ``(subscription, frame)``, served
    by its ``available_at``.
    """
    cost_model = cost_model or CostModel.zero()
    first_bar = data.index.get_level_values("datetime").min()
    backtest_strategy = _Record()
    Backtest(
        data,
        backtest_strategy,
        config=replace(config, start=first_bar.isoformat()),
        cost_model=cost_model,
        feature_fn=feature_fn,
        **({"auxiliary_data": {auxiliary[0]: auxiliary[1]}} if auxiliary else {}),
    ).run()

    sim_config = replace(config, mode="sim")
    subscriptions = {
        symbol: subscription_from_instrument(
            resolve_symbol(sim_config, symbol),
            timeframe=sim_config.timeframe,
            session_mode=sim_config.session_mode,
        )
        for symbol in sim_config.symbols
    }
    frames = {
        symbol: data.xs(symbol, level="symbol").reset_index(names="ts")
        for symbol in sim_config.symbols
    }
    closes = {
        symbol: pd.Series(
            [
                period_close(
                    start,
                    item.timeframe,
                    item.calendar_id,
                    session_mode=item.session_mode,
                )
                for start in frames[symbol]["ts"]
            ]
        )
        for symbol, item in subscriptions.items()
    }
    clock = {"now": pd.Timestamp(min(frame["ts"].iloc[0] for frame in frames.values()))}

    def serve(symbol, timeframe, _limit, **_kwargs) -> pd.DataFrame:
        if auxiliary is not None and to_canonical(timeframe) == auxiliary[0].timeframe:
            frame = auxiliary[1].reset_index(names="ts")
            return frame.loc[frame["available_at"] <= clock["now"]].copy()
        return frames[symbol].loc[closes[symbol] <= clock["now"]].copy()

    sim_strategy = _Record()
    trader = LiveTrader(
        sim_strategy,
        feature_fn,
        config=sim_config,
        adapter=serve,
        cost_model=cost_model,
        clock=lambda: clock["now"].to_pydatetime(),
    )
    for close in sorted({close for series in closes.values() for close in series}):
        clock["now"] = close + pd.Timedelta(minutes=1)
        trader._last_reconciliation_at = clock["now"].to_pydatetime()
        trader._poll_cycle()

    sim = _seen(sim_strategy)
    backtest = _seen(backtest_strategy)
    assert sim, "sim must decide"
    assert backtest == sim
    return sim


def _h1(symbol: str, start: str, count: int, seed: int) -> pd.DataFrame:
    index = pd.date_range(start, periods=count, freq="h", name="datetime")
    closes = 100.0 + np.cumsum(np.random.default_rng(seed).normal(0.0, 1.0, count))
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
    return pd.concat({symbol: frame}, names=["symbol", "datetime"])


def _h1_config(symbols: list[str], *, decide_at=None, auxiliary=(), adv_lookback_sessions=None):
    return make_test_cfg(
        mode="backtest",
        symbols=symbols,
        instrument_overrides={
            symbol: {"instrument_type": "spot", "currency": "USDT", "calendar_id": "24/7"}
            for symbol in symbols
        },
        symbol_cost_overrides={symbol: {"multiplier": 1.0} for symbol in symbols},
        execution=ExecutionPolicy(
            max_bar_volume_participation_rate=None,
            warmup_periods=WARMUP,
            decide_at=decide_at,
            adv_lookback_sessions=adv_lookback_sessions,
            max_adv_participation_rate=None if adv_lookback_sessions is None else 1.0,
        ),
        auxiliary_subscriptions=auxiliary,
    )


def test_two_symbols_with_staggered_starts_read_the_same_features() -> None:
    data = pd.concat([_h1("A", "2026-01-01T00:00Z", 60, 1), _h1("B", "2026-01-01T10:00Z", 50, 2)])
    sim = _equal_where_sim_decides(data, _h1_config(["A", "B"]), _ema)
    assert any(set(bars) == {"A", "B"} for _, _, bars in sim.values())


def test_an_adv_limit_does_not_widen_the_feature_window() -> None:
    data = _h1(SYMBOL, "2026-01-01T00:00Z", 60, 5)
    _equal_where_sim_decides(data, _h1_config([SYMBOL], adv_lookback_sessions=WARMUP * 2), _ema)


def test_decide_at_reads_the_same_features() -> None:
    data = _h1(SYMBOL, "2026-01-01T00:00Z", 24 * 4, 3)
    sim = _equal_where_sim_decides(
        data, _h1_config([SYMBOL], decide_at=(DecideAt("regular_open", 600),)), _ema
    )
    assert len(sim) >= 3


def test_an_auxiliary_series_reads_the_same_features_and_window() -> None:
    data = _h1(SYMBOL, "2026-01-01T00:00Z", 24 * 4, 4)
    daily = data.xs(SYMBOL, level="symbol")["close"].resample("D").ohlc()
    daily["volume"] = 1.0
    daily["available_at"] = daily.index + pd.Timedelta(days=1)
    auxiliary = MarketDataSubscription(
        symbol=SYMBOL,
        timeframe="D1",
        calendar_id="24/7",
        session_mode="extended",
        data_source="binance_spot",
        instrument_type="spot",
    )
    config = _h1_config([SYMBOL], auxiliary=(AuxiliarySubscription(symbol=SYMBOL, timeframe="D1"),))
    sim = _equal_where_sim_decides(data, config, _ema, auxiliary=(auxiliary, daily))
    assert all(windows is not None for _, windows, _ in sim.values())


def _held_contract_ema(history: pd.DataFrame) -> pd.DataFrame:
    """An EMA of the series as the contract held at the window's last bar sees it."""
    featured = history.copy()
    adjusted = adjust_to_held_contract(history)
    featured["ema"] = adjusted["close"].ewm(span=40, adjust=False).mean()
    return featured


def test_a_rolled_taifex_series_reads_the_same_features_across_the_roll() -> None:
    from tests.engine.test_futures_roll import COSTS, SWITCH, _config, _data, _spliced, _stamps

    stamps = _stamps(date(2026, 10, 26), date(2026, 11, 27))
    rolled = _spliced(stamps, {"TX202611": 20_000.0, "TX202612": 19_850.0}, step=10.0)
    config = replace(
        _config(),
        execution=ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=WARMUP),
    )
    sim = _equal_where_sim_decides(_data(rolled), config, _held_contract_ema, cost_model=COSTS)
    assert min(sim) < SWITCH < max(sim)
