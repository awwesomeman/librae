"""A backtest's per-symbol features are computed as sim computes them."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import numpy as np
import pandas as pd
import pytest
from librae import Backtest, FeatureBatch, MarketDataSubscription, adjust_to_held_contract
from librae.config.symbols import resolve_symbol
from librae.core.cost_model import CostModel
from librae.core.market_data import subscription_from_instrument
from librae.core.run_config import AuxiliarySubscription, DecideAt, ExecutionPolicy, RiskPolicy
from librae.core.strategy import Context, OrderIntent, Strategy
from librae.core.trading_calendar import period_close
from librae.core.utils import to_canonical
from librae.db.timescale_writer import _extract_exit_signals, _extract_signals
from librae.live.engine import LiveTrader
from librae.testing import validate_feature_warmup

from tests.conftest import make_test_cfg

WARMUP = 5
SYMBOL = "SYM"


def _ema(history: pd.DataFrame) -> pd.DataFrame:
    """An EMA whose memory is far longer than the warmup window, and signals on it."""
    featured = history.copy()
    featured["ema"] = featured["close"].ewm(span=40, adjust=False).mean()
    featured["entry_signal"] = (featured["close"] > featured["ema"]).astype(float)
    featured["exit_signal"] = (featured["close"] < featured["ema"]).astype(float)
    return featured


def _batch_ema(batch: FeatureBatch) -> dict[MarketDataSubscription, pd.DataFrame]:
    return {
        subscription: _ema(batch.market_data.history(subscription))
        for subscription in batch.active_primary_subscriptions
    }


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


def _config(
    symbols: list[str],
    *,
    calendars: dict[str, str] | None = None,
    decide_at=None,
    auxiliary=(),
    adv_lookback_sessions=None,
    **fields,
):
    return make_test_cfg(
        mode="backtest",
        symbols=symbols,
        instrument_overrides={
            symbol: {
                "instrument_type": "spot",
                "currency": "USDT",
                "calendar_id": (calendars or {}).get(symbol, "24/7"),
            }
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
        **fields,
    )


class _Record(Strategy):
    """Goes long on the primary's entry signal and flat on its exit signal,
    recording every call."""

    def __init__(self, quantity: float = 1.0) -> None:
        self.quantity = quantity
        self.calls: list[Context] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        self.calls.append(ctx)
        held = bool(ctx.positions)
        if ctx.bar.get("entry_signal") and not held:
            return [OrderIntent(action="long", quantity=self.quantity)]
        if ctx.bar.get("exit_signal") and held:
            return [OrderIntent(action="close")]
        return []


def _calls(strategy: _Record) -> list[tuple]:
    """Every call in order: what it decided on and every feature it read."""

    def windows(view) -> dict | None:
        if view is None:
            return None
        return {item: tuple(view.history(item).index) for item in view.subscriptions}

    return [
        (
            pd.Timestamp(ctx.ts),
            None if ctx.decision_at is None else pd.Timestamp(ctx.decision_at),
            ctx.period_index,
            windows(ctx.market_data),
            {symbol: bar.get("ema") for symbol, bar in sorted(ctx.bars.items())},
        )
        for ctx in strategy.calls
    ]


def _stored(signals: pd.DataFrame) -> list[tuple]:
    """The signal rows a backtest stores, read as ``save_strategy_results`` reads them."""
    rows = []
    for symbol in signals.index.get_level_values("symbol").unique():
        _, entries = _extract_signals(signals, symbol)
        exits = _extract_exit_signals(signals, symbol)
        rows += [(symbol, pd.Timestamp(ts), "entry", value) for ts, value in entries.items()]
        rows += [(symbol, pd.Timestamp(ts), "exit", value) for ts, value in exits.items()]
    return sorted(rows)


class _Sim:
    """A sim of ``config`` over ``data``, polled a minute after the first
    close at or after ``start`` and then after every later close; each poll
    serves the bars closed by then, and an auxiliary frame's rows by their
    ``available_at``."""

    def __init__(
        self,
        strategy: Strategy,
        data: pd.DataFrame,
        config,
        *,
        feature_fn=None,
        batch_feature_fn=None,
        cost_model: CostModel,
        auxiliary: tuple | None = None,
    ) -> None:
        self.signals: list[tuple] = []
        self.auxiliary = auxiliary
        subscriptions = {
            symbol: subscription_from_instrument(
                resolve_symbol(config, symbol),
                timeframe=config.timeframe,
                session_mode=config.session_mode,
            )
            for symbol in config.symbols
        }
        self.frames = {
            symbol: data.xs(symbol, level="symbol").reset_index(names="ts")
            for symbol in config.symbols
        }
        self.closes = {
            symbol: pd.Series(
                [
                    pd.Timestamp(
                        period_close(
                            start, item.timeframe, item.calendar_id, session_mode=item.session_mode
                        )
                    )
                    for start in self.frames[symbol]["ts"]
                ]
            )
            for symbol, item in subscriptions.items()
        }
        self.now = pd.Timestamp(data.index.get_level_values("datetime").min())

        def record(symbol, ts, value, _price, signal_type="entry", inputs=None) -> None:
            self.signals.append((symbol, pd.Timestamp(ts), signal_type, value))

        self.trader = LiveTrader(
            strategy,
            feature_fn,
            batch_feature_fn=batch_feature_fn,
            config=config,
            adapter=self._serve,
            cost_model=cost_model,
            clock=lambda: self.now.to_pydatetime(),
            on_signal_outcome=record,
        )

    def _serve(self, symbol, timeframe, _limit, **_kwargs) -> pd.DataFrame:
        if self.auxiliary is not None and to_canonical(timeframe) == self.auxiliary[0].timeframe:
            frame = self.auxiliary[1].reset_index(names="ts")
            return frame.loc[frame["available_at"] <= self.now].copy()
        return self.frames[symbol].loc[self.closes[symbol] <= self.now].copy()

    def poll_from(self, start: pd.Timestamp) -> None:
        first = max(
            min(
                close
                for bar, close in zip(frame["ts"], self.closes[symbol], strict=True)
                if bar >= start
            )
            for symbol, frame in self.frames.items()
        )
        closes = sorted({close for each in self.closes.values() for close in each})
        for close in [first, *(close for close in closes if close > first)]:
            self.now = close + pd.Timedelta(minutes=1)
            self.trader._last_reconciliation_at = self.now.to_pydatetime()
            self.trader._poll_cycle()


def _assert_backtest_is_the_sim(
    data: pd.DataFrame,
    config,
    start: pd.Timestamp,
    *,
    feature_fn=_ema,
    batch_feature_fn=None,
    cost_model: CostModel | None = None,
    auxiliary: tuple | None = None,
    quantity: float = 1.0,
    first_view_partial: bool = False,
) -> tuple[list[tuple], Backtest]:
    """A backtest from ``start`` makes the same calls as a sim started then,
    each reading the same decision time, market-data windows and features,
    and stores the signals sim records. Returns sim's calls and the backtest."""
    cost_model = cost_model or CostModel.zero()
    if batch_feature_fn is not None:
        feature_fn = None
    backtest_strategy = _Record(quantity)
    backtest = Backtest(
        data,
        backtest_strategy,
        config=replace(config, mode="backtest", start=start.isoformat()),
        cost_model=cost_model,
        feature_fn=feature_fn,
        batch_feature_fn=batch_feature_fn,
        **({"auxiliary_data": {auxiliary[0]: auxiliary[1]}} if auxiliary else {}),
    )
    backtest.run()
    sim_strategy = _Record(quantity)
    sim = _Sim(
        sim_strategy,
        data,
        replace(config, mode="sim"),
        feature_fn=feature_fn,
        batch_feature_fn=batch_feature_fn,
        cost_model=cost_model,
        auxiliary=auxiliary,
    )
    sim.poll_from(start)

    calls = _calls(sim_strategy)
    assert calls, "sim must decide"
    backtest_calls = _calls(backtest_strategy)
    if first_view_partial:
        # Off one grid, sim's first cycle builds the view only for the
        # symbols with a bar in it; the features it reads are the same.
        assert backtest_calls[0][:3] + backtest_calls[0][4:] == calls[0][:3] + calls[0][4:]
        backtest_calls, calls = backtest_calls[1:], calls[1:]
    assert backtest_calls == calls
    assert sim.signals, "sim must record signals"
    assert _stored(backtest.signals) == sorted(sim.signals)
    assert backtest.signals.index.is_monotonic_increasing
    return calls, backtest


def test_backtest_feature_fn_computes_each_bar_on_the_window_sim_uses() -> None:
    data = _h1(SYMBOL, "2026-01-01T00:00Z", 60, 7)
    start = data.index.get_level_values("datetime")[10]
    calls, _ = _assert_backtest_is_the_sim(data, _config([SYMBOL]), start)
    # Sim gives a plain feature_fn strategy neither a view nor a decision time.
    assert all(decision_at is None and view is None for _, decision_at, _, view, _ in calls)

    precomputed = _Record()
    Backtest(
        _ema(data),
        precomputed,
        config=replace(_config([SYMBOL]), start=start.isoformat()),
        cost_model=CostModel.zero(),
    ).run()
    assert len(_calls(precomputed)) == len(calls)
    assert all(mine[4] != sims[4] for mine, sims in zip(_calls(precomputed), calls, strict=True)), (
        "whole-history features differ from sim's at every bar"
    )
    with pytest.raises(ValueError, match="differ between the full history"):
        validate_feature_warmup(_ema, data, WARMUP)


def test_two_symbols_with_staggered_starts_read_the_same_features() -> None:
    data = pd.concat([_h1("A", "2026-01-01T00:00Z", 60, 1), _h1("B", "2026-01-01T10:00Z", 50, 2)])
    calls, backtest = _assert_backtest_is_the_sim(
        data, _config(["A", "B"]), pd.Timestamp("2026-01-01T12:00Z")
    )
    assert any(set(bars) == {"A", "B"} for *_, bars in calls)
    assert set(backtest.signals.loc["B"].index) <= set(data.loc["B"].index)


def test_a_batch_feature_fn_stores_the_signals_sim_records() -> None:
    data = pd.concat([_h1("A", "2026-01-01T00:00Z", 60, 1), _h1("B", "2026-01-01T10:00Z", 50, 2)])
    _assert_backtest_is_the_sim(
        data, _config(["A", "B"]), pd.Timestamp("2026-01-01T12:00Z"), batch_feature_fn=_batch_ema
    )


def test_an_adv_limit_does_not_widen_the_feature_window() -> None:
    data = _h1(SYMBOL, "2026-01-01T00:00Z", 60, 5)
    _assert_backtest_is_the_sim(
        data,
        _config([SYMBOL], adv_lookback_sessions=WARMUP * 2),
        data.index.get_level_values("datetime")[20],
    )


def test_decide_at_reads_the_same_features_and_stores_every_bar_signal() -> None:
    """Sim runs feature_fn and records signals on every bar, deciding only at
    the decision times; the backtest stores the same signals."""
    data = _h1(SYMBOL, "2026-01-01T00:00Z", 24 * 4, 3)
    calls, backtest = _assert_backtest_is_the_sim(
        data,
        _config([SYMBOL], decide_at=(DecideAt("regular_open", 600),)),
        data.index.get_level_values("datetime")[6],
    )
    assert len(calls) >= 3
    assert len(_stored(backtest.signals)) > len(calls)


def _daily(data: pd.DataFrame) -> pd.DataFrame:
    daily = data.xs(SYMBOL, level="symbol")["close"].resample("D").ohlc()
    daily["volume"] = 1.0
    daily["available_at"] = daily.index + pd.Timedelta(days=1)
    return daily


DAILY = MarketDataSubscription(
    symbol=SYMBOL,
    timeframe="D1",
    calendar_id="24/7",
    session_mode="extended",
    data_source="binance_spot",
    instrument_type="spot",
)


@pytest.mark.parametrize("adv_lookback_sessions", [None, WARMUP * 2])
def test_an_auxiliary_series_reads_the_same_features_and_window(adv_lookback_sessions) -> None:
    data = _h1(SYMBOL, "2026-01-01T00:00Z", 24 * 20, 4)
    config = _config(
        [SYMBOL],
        auxiliary=(AuxiliarySubscription(symbol=SYMBOL, timeframe="D1"),),
        adv_lookback_sessions=adv_lookback_sessions,
    )
    calls, _ = _assert_backtest_is_the_sim(
        data,
        config,
        pd.Timestamp("2026-01-12T00:00Z"),
        auxiliary=(DAILY, _daily(data)),
    )
    # The daily window is full: the sim's view keeps warmup_periods rows of it.
    assert {len(view[DAILY]) for _, _, _, view, _ in calls} == {WARMUP}


def _held_contract_ema(history: pd.DataFrame) -> pd.DataFrame:
    """Signals on an EMA of the series as the contract held at the window's last bar sees it."""
    featured = _ema(adjust_to_held_contract(history))
    for column in ("open", "high", "low", "close"):
        featured[column] = history[column]
    return featured


def test_a_rolled_taifex_series_reads_the_same_features_across_the_roll() -> None:
    from tests.engine.test_futures_roll import COSTS, SWITCH, _data, _spliced, _stamps
    from tests.engine.test_futures_roll import _config as _rolled_config

    stamps = _stamps(date(2026, 10, 26), date(2026, 11, 27))
    rolled = _spliced(stamps, {"TX202611": 20_000.0, "TX202612": 19_850.0}, step=10.0)
    config = replace(
        _rolled_config(),
        execution=ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=WARMUP),
    )
    calls, _ = _assert_backtest_is_the_sim(
        _data(rolled), config, stamps[WARMUP], feature_fn=_held_contract_ema, cost_model=COSTS
    )
    assert calls[0][0] < SWITCH < calls[-1][0]


def test_symbols_off_one_bar_grid_read_the_same_features() -> None:
    """A on 24/7 days and B on XNYS sessions: events are ordered by
    availability, and sim then gives the strategy a view and a decision time."""
    from tests.engine.test_backtest_warmup import _24_7_and_xnys

    calls, _ = _assert_backtest_is_the_sim(
        _24_7_and_xnys(),
        _config(["A", "B"], calendars={"B": "XNYS"}, timeframe="D1", session_mode="regular"),
        pd.Timestamp("2026-01-12", tz="UTC"),
        first_view_partial=True,
    )
    assert all(decision_at is not None and view is not None for _, decision_at, _, view, _ in calls)


def test_a_halted_run_stores_no_signals_after_the_halt() -> None:
    """A drawdown halt ends the strategy's calls and sim's signal records; the
    backtest's signals end with them."""
    data = _h1(SYMBOL, "2026-01-01T00:00Z", 60, 7)
    config = _config([SYMBOL], risk=RiskPolicy(max_drawdown_rate=0.002))
    calls, backtest = _assert_backtest_is_the_sim(
        data, config, data.index.get_level_values("datetime")[10], quantity=200.0
    )
    last_call = calls[-1][0]
    assert last_call < data.index.get_level_values("datetime")[-1]
    assert max(ts for _, ts, _, _ in _stored(backtest.signals)) <= last_call


def test_signals_are_recorded_only_for_the_trading_segment() -> None:
    data = _h1(SYMBOL, "2026-01-01T00:00Z", 60, 7)
    strategy = _Record()
    start = data.index.get_level_values("datetime")[20]
    backtest = Backtest(
        data,
        strategy,
        config=replace(_config([SYMBOL]), start=start.isoformat()),
        cost_model=CostModel.zero(),
        feature_fn=_ema,
    )
    with pytest.raises(RuntimeError, match="Call run"):
        _ = backtest.signals
    backtest.run()

    assert backtest.signals is backtest.signals
    assert list(backtest.signals.columns) == ["entry_signal", "exit_signal"]
    assert backtest.signals.index.get_level_values("datetime").min() == start
    read = [
        (SYMBOL, pd.Timestamp(ctx.ts), kind, 1.0)
        for ctx in strategy.calls
        for kind in ("entry", "exit")
        if ctx.bar[f"{kind}_signal"]
    ]
    assert _stored(backtest.signals) == sorted(read)


def test_signals_are_recorded_only_when_the_backtest_computes_features() -> None:
    data = _h1(SYMBOL, "2026-01-01T00:00Z", 60, 7)
    backtest = Backtest(
        _ema(data), _Record(), config=_config([SYMBOL]), cost_model=CostModel.zero()
    )
    backtest.run()
    with pytest.raises(ValueError, match="recorded only when"):
        _ = backtest.signals


def test_feature_fn_refuses_a_second_feature_source_or_no_subscriptions() -> None:
    data = _h1(SYMBOL, "2026-01-01T00:00Z", 60, 7)
    with pytest.raises(ValueError, match="at most one of feature_fn and batch_feature_fn"):
        Backtest(
            data,
            _Record(),
            config=_config([SYMBOL]),
            cost_model=CostModel.zero(),
            feature_fn=_ema,
            batch_feature_fn=_batch_ema,
        )
    with pytest.raises(ValueError, match="feature_fn requires primary_subscriptions"):
        Backtest(data, _Record(), cost_model=CostModel.zero(), feature_fn=_ema)
    with pytest.raises(TypeError, match="feature_fn must be callable"):
        Backtest(data, _Record(), cost_model=CostModel.zero(), feature_fn=1)
