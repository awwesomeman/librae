"""A configured backtest's bars before ``config.start`` are warmup: history
only, as the bars a sim fetches before its first decision."""

from __future__ import annotations

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest
from librae.backtest.engine import Backtest
from librae.core.cost_model import CostModel
from librae.core.run_config import DecideAt, ExecutionPolicy, RunConfig, RuntimePolicy
from librae.core.strategy import Context, OrderIntent, Strategy
from librae.core.trading_calendar import period_close
from librae.live.engine import LiveTrader

from tests.conftest import make_test_cfg

SYMBOL = "SYM"
INTERVALS = {"H1": pd.Timedelta(hours=1), "D1": pd.Timedelta(days=1)}


def _bars(periods: int, timeframe: str = "H1") -> pd.DataFrame:
    index = pd.date_range("2025-01-01", periods=periods, freq=INTERVALS[timeframe], tz="UTC")
    prices = 100.0 + np.arange(periods, dtype=np.float64)
    return pd.DataFrame(
        {
            "open": prices,
            "high": prices + 0.5,
            "low": prices - 0.5,
            "close": prices + 0.25,
            "volume": np.full(periods, 1_000.0),
        },
        index=pd.MultiIndex.from_arrays([[SYMBOL] * periods, index], names=["symbol", "datetime"]),
    )


def _config(mode: str, execution: ExecutionPolicy, timeframe: str, **overrides) -> RunConfig:
    return make_test_cfg(
        mode=mode,
        symbols=[SYMBOL],
        timeframe=timeframe,
        instrument_overrides={
            SYMBOL: {"instrument_type": "spot", "currency": "USDT", "calendar_id": "24/7"}
        },
        symbol_cost_overrides={SYMBOL: {"multiplier": 1.0}},
        execution=execution,
        **overrides,
    )


class _Flip(Strategy):
    """Buys when flat and closes when held, recording every call."""

    def __init__(self) -> None:
        self.calls: list[Context] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        self.calls.append(ctx)
        if ctx.positions:
            return [OrderIntent(action="close")]
        return [OrderIntent(action="long", quantity=1.0)]


class _Sim:
    """A sim of ``data`` polled a minute after given bars close, each poll
    seeing the newest ``limit`` bars closed by then, as a count-based source
    serves them."""

    def __init__(
        self,
        strategy: Strategy,
        data: pd.DataFrame,
        execution: ExecutionPolicy,
        *,
        timeframe: str,
        feature_fn=lambda history: history,
        cost_model: CostModel | None = None,
        state_store=None,
    ) -> None:
        frame = data.xs(SYMBOL, level="symbol").reset_index().rename(columns={"datetime": "ts"})
        self._interval = INTERVALS[timeframe]
        self._starts = list(frame["ts"])
        self.clock = {"now": self._published(0).to_pydatetime()}
        self.position_events: list = []
        self.equity: list[tuple[pd.Timestamp, float]] = []

        def serve(_symbol: str, _timeframe: str, limit: int | None, **_kwargs) -> pd.DataFrame:
            closed = frame.loc[frame["ts"] + self._interval <= self.clock["now"]]
            return (closed if limit is None else closed.iloc[-limit:]).copy()

        self.trader = LiveTrader(
            strategy,
            feature_fn,
            config=_config("sim", execution, timeframe),
            adapter={SYMBOL: serve},
            cost_model=cost_model or CostModel.zero(),
            clock=lambda: self.clock["now"],
            state_store=state_store,
        )
        self.trader._on_position_event = lambda event, _sequence: self.position_events.append(event)
        self.trader._on_bar = lambda _run_id, ts, _account, _currency, equity, *_rest: (
            self.equity.append((pd.Timestamp(ts), equity))
        )
        self.trader._last_reconciliation_at = self.clock["now"]

    def _published(self, bar: int) -> pd.Timestamp:
        return self._starts[bar] + self._interval + pd.Timedelta(minutes=1)

    def poll_from(self, bar: int, stop: int | None = None, after_each=None) -> None:
        """Start at ``bar``'s close and poll after every later bar before
        ``stop``, calling ``after_each`` after each poll."""
        for position in range(bar, len(self._starts) if stop is None else stop):
            self.clock["now"] = self._published(position).to_pydatetime()
            self.trader._poll_cycle()
            if after_each is not None:
                after_each()


def _fills(events) -> list[tuple]:
    return [
        (
            pd.Timestamp(event.ts),
            event.event_type,
            event.side,
            event.fill_quantity,
            event.price,
            event.realized_pnl,
        )
        for event in events
    ]


def _calls(strategy: _Flip) -> list[tuple]:
    return [(pd.Timestamp(ctx.ts), ctx.period_index) for ctx in strategy.calls]


# Each run ends flat at its last bar, so neither ends with a position the
# other cannot close: flipping on every bar, an odd number of bars from the
# first decision; flipping daily, two decisions.
@pytest.mark.parametrize(
    ("start_bar", "execution", "timeframe", "first_decision_bar", "periods"),
    [
        pytest.param(
            6,
            ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=3),
            "H1",
            6,
            17,
            id="warmup full at start",
        ),
        pytest.param(
            2,
            ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=5),
            "H1",
            4,
            15,
            id="warmup short at start",
        ),
        pytest.param(
            1,
            ExecutionPolicy(
                max_bar_volume_participation_rate=None,
                warmup_periods=2,
                adv_lookback_sessions=4,
                max_adv_participation_rate=1.0,
            ),
            "D1",
            4,
            15,
            id="adv history longer than the feature window",
        ),
        pytest.param(
            12,
            ExecutionPolicy(
                max_bar_volume_participation_rate=None,
                warmup_periods=24,
                decide_at=(DecideAt(anchor="regular_open", offset_minutes=600),),
            ),
            "H1",
            33,
            73,
            id="decide_at after a short warmup",
        ),
        pytest.param(
            2,
            ExecutionPolicy(
                max_bar_volume_participation_rate=None,
                warmup_periods=11,
                decide_at=(DecideAt(anchor="regular_open", offset_minutes=600),),
            ),
            "H1",
            33,
            73,
            id="decide_at time at the ready bar's start, reading a warmup bar",
        ),
    ],
)
def test_a_backtest_from_start_decides_and_fills_as_a_sim_started_there(
    start_bar: int,
    execution: ExecutionPolicy,
    timeframe: str,
    first_decision_bar: int,
    periods: int,
) -> None:
    data = _bars(periods, timeframe)
    starts = data.index.get_level_values("datetime")
    backtest_strategy = _Flip()
    result = Backtest(
        data,
        backtest_strategy,
        config=_config("backtest", execution, timeframe, start=starts[start_bar].isoformat()),
        cost_model=CostModel.zero(),
    ).run()
    sim_strategy = _Flip()
    sim = _Sim(sim_strategy, data, execution, timeframe=timeframe)
    sim.poll_from(start_bar)

    assert pd.Timestamp(backtest_strategy.calls[0].ts) == starts[first_decision_bar]
    assert _calls(backtest_strategy) == _calls(sim_strategy)
    assert result.position_events
    assert _fills(result.position_events) == _fills(sim.position_events)
    assert [(pd.Timestamp(point.ts), point.equity) for point in result.account.equity_curve] == (
        sim.equity
    )


# Ten ticks of impact per bar's volume: an open of 0.5 against a volume of 5
# slips one tick, a close of 0.5 against 1,000 a two-hundredth of one.
IMPACT = CostModel(
    multiplier=1.0,
    commission_rate=0.0,
    min_commission=0.0,
    slippage_ticks=0.0,
    tick_size=0.01,
    tax_rate=0.0,
    volume_impact_ticks=10.0,
)


def _one_bar_warmup_backtest(
    data: pd.DataFrame, start_bar: int, strategy: Strategy, cost_model: CostModel
):
    starts = data.index.get_level_values("datetime")
    return Backtest(
        data,
        strategy,
        config=_config(
            "backtest", ExecutionPolicy(warmup_periods=1), "H1", start=starts[start_bar].isoformat()
        ),
        cost_model=cost_model,
    ).run()


def _thin_before_opens(periods: int, start_bar: int) -> pd.DataFrame:
    """Flipping from ``start_bar``, each open is decided on a bar of volume 5
    and each close on one of 1,000: at the default 10% cap an open fills
    0.5 of the 1 asked for and a close finishes."""
    data = _bars(periods)
    data["volume"] = np.where((np.arange(periods) - start_bar) % 2 == 0, 5.0, 1_000.0)
    return data


def _slippage(events) -> list[tuple]:
    return [(pd.Timestamp(event.ts), event.event_type, event.slippage) for event in events]


def test_a_one_bar_warmup_caps_each_fill_by_the_bar_before_it_as_a_backtest() -> None:
    """The default bar-volume cap and the volume impact read the bar before
    the fill, as in a backtest, though a one-bar warmup trims the sim's cache
    to that bar after every poll."""
    start_bar, periods = 2, 43
    data = _thin_before_opens(periods, start_bar)
    result = _one_bar_warmup_backtest(data, start_bar, backtest_strategy := _Flip(), IMPACT)
    sim_strategy = _Flip()
    sim = _Sim(
        sim_strategy, data, ExecutionPolicy(warmup_periods=1), timeframe="H1", cost_model=IMPACT
    )
    cached: list[list[pd.Timestamp]] = []
    sim.poll_from(
        start_bar,
        after_each=lambda: cached.append(list(sim.trader._ohlcv_cache[SYMBOL]["ts"])),
    )

    assert cached == [[start] for start in data.index.get_level_values("datetime")[start_bar:]]
    assert _calls(backtest_strategy) == _calls(sim_strategy)
    assert {(event.event_type, event.fill_quantity) for event in result.position_events} == {
        ("open", 0.5),
        ("close", 0.5),
    }
    assert _fills(result.position_events) == _fills(sim.position_events)
    assert _slippage(sim.position_events) == _slippage(result.position_events)
    assert {
        (kind, round(slippage, 9)) for _ts, kind, slippage in _slippage(sim.position_events)
    } == {
        ("open", 0.005),
        ("close", 0.000025),
    }
    assert [(pd.Timestamp(point.ts), point.equity) for point in result.account.equity_curve] == (
        sim.equity
    )


def test_a_restarted_one_bar_warmup_sim_caps_its_first_replayed_fill_by_the_bar_before_it() -> None:
    """A sim stopped with an open pending, restarted from its checkpoint after
    three more bars, replays them: the open fills on the first, capped by the
    volume of the bar it was decided on, as in a backtest."""
    from librae.live.state import MemoryLiveStateStore

    start_bar, periods = 2, 13
    data = _thin_before_opens(periods, start_bar)
    result = _one_bar_warmup_backtest(data, start_bar, _Flip(), CostModel.zero())
    store = MemoryLiveStateStore()
    execution = ExecutionPolicy(warmup_periods=1)
    first = _Sim(_Flip(), data, execution, timeframe="H1", state_store=store)
    # Decides an open on its last poll, which then never fills in this process.
    first.poll_from(start_bar, stop=start_bar + 3)
    restarted = _Sim(_Flip(), data, execution, timeframe="H1", state_store=store)
    restarted.poll_from(start_bar + 5)

    replayed = restarted.position_events[0]
    assert (pd.Timestamp(replayed.ts), replayed.event_type, replayed.fill_quantity) == (
        data.index.get_level_values("datetime")[start_bar + 3],
        "open",
        0.5,
    )
    assert _fills(result.position_events) == _fills(
        first.position_events + restarted.position_events
    )


def test_bars_before_start_neither_trade_nor_enter_the_equity_curve() -> None:
    data = _bars(12)
    starts = data.index.get_level_values("datetime")
    backtest = Backtest(
        data,
        _Flip(),
        config=_config(
            "backtest",
            ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=2),
            "H1",
            start=starts[5].isoformat(),
        ),
        cost_model=CostModel.zero(),
    )
    result = backtest.run()

    assert result.account.equity_curve[0].ts == starts[5]
    assert min(event.ts for event in result.position_events) == starts[6]
    assert backtest.build_output().run_metadata.started_at == starts[5].to_pydatetime()


def test_a_start_no_bar_reaches_with_a_full_warmup_is_refused() -> None:
    data = _bars(4)
    with pytest.raises(ValueError, match="warmup"):
        Backtest(
            data,
            _Flip(),
            config=_config(
                "backtest",
                ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=10),
                "H1",
                start=data.index.get_level_values("datetime")[1].isoformat(),
            ),
            cost_model=CostModel.zero(),
        ).run()


def test_the_sim_feature_window_is_warmup_periods_however_long_the_adv_history() -> None:
    windows: list[int] = []

    def features(history: pd.DataFrame) -> pd.DataFrame:
        windows.append(len(history))
        return history

    execution = ExecutionPolicy(
        max_bar_volume_participation_rate=None,
        warmup_periods=3,
        adv_lookback_sessions=8,
        max_adv_participation_rate=1.0,
    )
    sim = _Sim(_Flip(), _bars(14, "D1"), execution, timeframe="D1", feature_fn=features)
    sim.poll_from(9)

    assert windows
    assert set(windows) == {3}


# ── Several symbols, calendars and a rolled future ────────────────────────


class _Feed:
    """A sim under ``config`` over ``data``, polled just after each bar of
    any symbol closes; each poll sees the bars closed by then."""

    def __init__(
        self,
        strategy: Strategy,
        data: pd.DataFrame,
        config: RunConfig,
        *,
        cost_model: CostModel,
    ) -> None:
        frames = {
            symbol: data.xs(symbol, level="symbol").reset_index().rename(columns={"datetime": "ts"})
            for symbol in config.symbols
        }
        self.now = pd.Timestamp(data.index.get_level_values("datetime").min())
        self.position_events: list = []
        self.equity: list[tuple[pd.Timestamp, float]] = []
        self._closes: dict[str, list[pd.Timestamp]] = {}

        def serve(symbol: str, *_args, **_kwargs) -> pd.DataFrame:
            frame = frames[symbol]
            return frame.loc[[close <= self.now for close in self._closes[symbol]]].copy()

        self.trader = LiveTrader(
            strategy,
            lambda history: history,
            config=config,
            adapter={symbol: serve for symbol in config.symbols},
            cost_model=cost_model,
            clock=lambda: self.now.to_pydatetime(),
        )
        for symbol, frame in frames.items():
            subscription = self.trader._market_data_subscriptions[symbol]
            self._closes[symbol] = [
                pd.Timestamp(
                    period_close(
                        start,
                        subscription.timeframe,
                        subscription.calendar_id,
                        session_mode=subscription.session_mode,
                    )
                )
                for start in frame["ts"]
            ]
        self.trader._on_position_event = lambda event, _sequence: self.position_events.append(event)
        self.trader._on_bar = lambda _run_id, ts, _account, _currency, equity, *_rest: (
            self.equity.append((pd.Timestamp(ts), equity))
        )

    def poll_from(self, first: pd.Timestamp, polls=None) -> None:
        """Poll just after ``first``, then after every later close, or at ``polls``."""
        after = pd.Timedelta(seconds=5)
        if polls is None:
            closes = {close for each in self._closes.values() for close in each}
            polls = [close + after for close in sorted(closes) if close > first]
        for now in [first + after, *polls]:
            self.now = now
            self.trader._last_reconciliation_at = self.now.to_pydatetime()
            self.trader._poll_cycle()


class _FlipEach(Strategy):
    """Opens each symbol with a bar when flat and closes it when held; from
    ``until`` on only closes. Keeps no state of its own."""

    def __init__(self, until: pd.Timestamp) -> None:
        self.until = until
        self.calls: list[Context] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        self.calls.append(ctx)
        closing = pd.Timestamp(ctx.ts) >= self.until
        return [
            OrderIntent(symbol=symbol, action="close")
            if symbol in ctx.positions
            else OrderIntent(symbol=symbol, action="long", quantity=1.0)
            for symbol in sorted(ctx.bars)
            if symbol in ctx.positions or not closing
        ]


def _decisions(strategy) -> list[tuple]:
    return [
        (pd.Timestamp(ctx.ts), ctx.period_index, tuple(sorted(ctx.bars))) for ctx in strategy.calls
    ]


def _symbol_fills(events) -> list[tuple]:
    return sorted(
        (
            pd.Timestamp(event.ts),
            event.symbol,
            event.event_type,
            event.reason,
            event.contract,
            event.fill_quantity,
            event.price,
            event.realized_pnl,
        )
        for event in events
    )


def _assert_backtest_is_the_sim(
    strategy_of, data, sim_config, start, cost_model, polls=None
) -> list:
    """Backtest from ``start`` and a sim started once each symbol's first bar
    at or after it has closed make the same decisions, fills and equity
    points; returns the fills."""
    backtest_strategy = strategy_of()
    result = Backtest(
        data,
        backtest_strategy,
        config=replace(sim_config, mode="backtest", start=start.isoformat()),
        cost_model=cost_model,
    ).run()
    sim_strategy = strategy_of()
    sim = _Feed(sim_strategy, data, sim_config, cost_model=cost_model)
    starts = data.index.get_level_values("datetime")
    sim.poll_from(
        max(
            min(
                close
                for bar_start, close in zip(
                    starts[data.index.get_level_values("symbol") == symbol], closes, strict=True
                )
                if bar_start >= start
            )
            for symbol, closes in sim._closes.items()
        ),
        polls,
    )

    assert _decisions(backtest_strategy)
    assert _decisions(backtest_strategy) == _decisions(sim_strategy)
    assert result.position_events
    assert _symbol_fills(result.position_events) == _symbol_fills(sim.position_events)
    assert [(pd.Timestamp(point.ts), point.equity) for point in result.account.equity_curve] == (
        sim.equity
    )
    return result.position_events


def _symbol_bars(symbol: str, index: pd.DatetimeIndex, base: float) -> pd.DataFrame:
    prices = base + np.arange(len(index), dtype=np.float64)
    return pd.DataFrame(
        {
            "open": prices,
            "high": prices + 0.5,
            "low": prices - 0.5,
            "close": prices + 0.25,
            "volume": np.full(len(index), 1_000.0),
        },
        index=pd.MultiIndex.from_arrays(
            [[symbol] * len(index), index], names=["symbol", "datetime"]
        ),
    )


def _two_symbol_config(calendars: dict[str, str], execution: ExecutionPolicy, **fields):
    fields.setdefault("mode", "sim")
    return make_test_cfg(
        symbols=list(calendars),
        instrument_overrides={
            symbol: {"instrument_type": "spot", "currency": "USDT", "calendar_id": calendar}
            for symbol, calendar in calendars.items()
        },
        symbol_cost_overrides={symbol: {"multiplier": 1.0} for symbol in calendars},
        execution=execution,
        **fields,
    )


@pytest.mark.parametrize(
    "decide_at",
    [
        pytest.param(None, id="every bar"),
        pytest.param((DecideAt(anchor="regular_open", offset_minutes=600),), id="decide_at"),
    ],
)
def test_a_symbol_listed_later_holds_the_first_decision_until_it_is_warm(decide_at) -> None:
    """B's bars start a day after A's, so the run waits for B's warmup
    though A's is full at start."""
    a_index = pd.date_range("2025-01-01", periods=24 * 5, freq="h", tz="UTC")
    b_index = a_index[24:]
    data = pd.concat([_symbol_bars("A", a_index, 100.0), _symbol_bars("B", b_index, 200.0)])
    execution = ExecutionPolicy(
        max_bar_volume_participation_rate=None, warmup_periods=6, decide_at=decide_at
    )
    config = _two_symbol_config({"A": "24/7", "B": "24/7"}, execution)
    until = a_index[24 * 4]

    events = _assert_backtest_is_the_sim(
        lambda: _FlipEach(until), data, config, a_index[10], CostModel.zero()
    )

    assert min(pd.Timestamp(event.ts) for event in events) > b_index[5]


def test_symbols_on_different_calendars_decide_as_a_sim_from_start() -> None:
    """A on 24/7 days and B on XNYS sessions are off one grid, so events are
    ordered by availability."""
    _assert_backtest_is_the_sim(
        lambda: _FlipEach(pd.Timestamp("2026-01-26", tz="UTC")),
        _24_7_and_xnys(),
        _calendars_config({"A": "24/7", "B": "XNYS"}, 2),
        pd.Timestamp("2026-01-06", tz="UTC"),
        CostModel.zero(),
    )


def test_off_one_grid_a_sim_launched_before_readiness_also_decides_a_newest_bar() -> None:
    """B's fourth bar completes on Jan 7 at 21:00. The backtest decides first
    there. A sim launched before then decides, once ready, every symbol's
    newest bar, so also A's Jan 6 bar, completed at midnight when B had
    three: the strategy sees B missing from ``ctx.bars`` and handles it."""
    data = _24_7_and_xnys()
    config = _calendars_config({"A": "24/7", "B": "XNYS"}, 4)
    backtest_strategy = _FlipEach(pd.Timestamp("2026-01-26", tz="UTC"))
    Backtest(
        data,
        backtest_strategy,
        config=replace(config, mode="backtest", start="2026-01-06"),
        cost_model=CostModel.zero(),
    ).run()
    sim_strategy = _FlipEach(pd.Timestamp("2026-01-26", tz="UTC"))
    sim = _Feed(sim_strategy, data, config, cost_model=CostModel.zero())
    sim.poll_from(pd.Timestamp("2026-01-07", tz="UTC"))

    assert _decisions(backtest_strategy)[0] == (
        pd.Timestamp("2026-01-07 21:00", tz="UTC"),
        0,
        ("B",),
    )
    assert _decisions(sim_strategy)[:2] == [
        (pd.Timestamp("2026-01-07", tz="UTC"), 0, ("A",)),
        (pd.Timestamp("2026-01-07 21:00", tz="UTC"), 1, ("B",)),
    ]


@pytest.mark.parametrize(
    ("warmup_periods", "bars_before_switch", "volume_cap"),
    [
        pytest.param(3, 2, None, id="start two bars before the roll"),
        pytest.param(15, 2, None, id="warmup spans an earlier roll"),
        pytest.param(1, 2, 0.1, id="one-bar warmup under the bar-volume cap"),
    ],
)
def test_a_rolled_future_started_just_before_its_roll_rolls_as_in_a_sim(
    warmup_periods: int, bars_before_switch: int, volume_cap: float | None
) -> None:
    pytest.importorskip("exchange_calendars")
    from tests.engine.test_futures_roll import (
        AUTUMN,
        AUTUMN_ROLLED,
        COSTS,
        SWITCH,
        Scripted,
        _close,
        _long,
    )
    from tests.engine.test_futures_roll import _config as rolled_config
    from tests.engine.test_futures_roll import _data as rolled_data

    switch = AUTUMN.get_loc(SWITCH)
    start = AUTUMN[switch - bars_before_switch]
    script = {start: [_long()], AUTUMN[switch + 3]: [_close()]}
    config = rolled_config(
        mode="sim",
        runtime=RuntimePolicy(poll_seconds=0),
        execution=ExecutionPolicy(
            max_bar_volume_participation_rate=volume_cap, warmup_periods=warmup_periods
        ),
    )

    events = _assert_backtest_is_the_sim(
        lambda: _ScriptedCalls(Scripted(script)), rolled_data(AUTUMN_ROLLED), config, start, COSTS
    )

    assert [(event.event_type, event.reason, pd.Timestamp(event.ts)) for event in events][:3] == [
        ("open", "", AUTUMN[switch - bars_before_switch + 1]),
        ("close", "roll", SWITCH),
        ("open", "roll", SWITCH),
    ]


class _ScriptedCalls(Strategy):
    """A scripted strategy whose calls read as ``calls``."""

    def __init__(self, inner) -> None:
        self._inner = inner

    @property
    def calls(self) -> list[Context]:
        return self._inner.contexts

    def on_bar(self, ctx: Context):
        return self._inner.on_bar(ctx)


def test_a_rolled_minute_future_deciding_at_set_times_starts_as_a_sim() -> None:
    """The overnight hold bought before the 16th's day close rolls at the
    night open and is sold at the 17th's open, from a start that morning."""
    pytest.importorskip("exchange_calendars")
    from datetime import date

    from tests.engine.test_futures_roll import (
        CLOSE_MINUS_ONE,
        COSTS,
        OPEN,
        TAIPEI,
        _minutes,
        _OvernightHold,
        _spliced,
    )
    from tests.engine.test_futures_roll import _config as rolled_config
    from tests.engine.test_futures_roll import _data as rolled_data

    minutes = _minutes((date(2026, 11, 16), date(2026, 11, 17)))
    rolled = _spliced(minutes[:-1], {"TX202611": 20_000.0, "TX202612": 19_850.0})
    config = rolled_config(
        mode="sim",
        timeframe="M1",
        runtime=RuntimePolicy(poll_seconds=0),
        execution=ExecutionPolicy(
            max_bar_volume_participation_rate=None,
            warmup_periods=60,
            decide_at=(CLOSE_MINUS_ONE, OPEN),
        ),
    )
    start = pd.Timestamp("2026-11-16 10:00", tz=TAIPEI).tz_convert("UTC")

    # Polled at each decision time and after the day close, as the decide_at
    # tests poll; each poll catches up on the bars since the last.
    polls = sorted(
        (pd.Timestamp(label, tz=TAIPEI) + offset).tz_convert("UTC")
        for label in ("2026-11-16", "2026-11-17")
        for offset in (
            pd.Timedelta(hours=8, minutes=46, seconds=30),
            pd.Timedelta(hours=13, minutes=44, seconds=30),
            pd.Timedelta(hours=13, minutes=45, seconds=30),
        )
        if (pd.Timestamp(label, tz=TAIPEI) + offset) > start
    )

    events = _assert_backtest_is_the_sim(
        _OvernightHold, rolled_data(rolled), config, start, COSTS, polls
    )

    assert [(event.event_type, event.reason, event.contract) for event in events] == [
        ("open", "", "TX202611"),
        ("close", "roll", "TX202611"),
        ("open", "roll", "TX202612"),
        ("close", "", "TX202612"),
    ]


# ── Readiness, contiguity and ordering ────────────────────────────────────


class _BuyAll(Strategy):
    """Buys every symbol of the run, with a bar in the event or not, on its
    first call or at ``buy_at``, and closes what it holds at ``close_at``."""

    def __init__(self, close_at: pd.Timestamp, buy_at: pd.Timestamp | None = None) -> None:
        self.buy_at = buy_at
        self.close_at = close_at
        self.calls: list[Context] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        self.calls.append(ctx)
        ts = pd.Timestamp(ctx.ts)
        if ts == self.buy_at or (self.buy_at is None and len(self.calls) == 1):
            return [
                OrderIntent(symbol=symbol, action="long", quantity=1.0) for symbol in ctx.symbols
            ]
        if ts == self.close_at:
            return [OrderIntent(symbol=symbol, action="close") for symbol in ctx.positions]
        return []


def _gapped_pair() -> tuple[pd.DataFrame, pd.DatetimeIndex]:
    """A from 00:00 without its 12:00 bar; B listed at 07:00 without its
    11:00 bar, so with five bars of warmup B is ready at 12:00, when A has
    no bar."""
    index = pd.date_range("2025-01-01", periods=40, freq="h", tz="UTC")
    data = pd.concat(
        [
            _symbol_bars("A", index.delete(12), 100.0),
            _symbol_bars("B", index[7:].delete(4), 200.0),
        ]
    )
    return data, index


def test_nothing_is_decided_or_filled_before_every_symbol_is_ready() -> None:
    """A's 11:00 bar is A's newest when B becomes ready at 12:00; deciding on
    it would let an order for B fill on B's 12:00 bar, before the run was
    ready. The run decides first on B's 12:00 bar and trades every event
    from there."""
    data, index = _gapped_pair()
    config = _two_symbol_config(
        {"A": "24/7", "B": "24/7"},
        ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=5),
        mode="backtest",
        start=index[9].isoformat(),
    )
    strategy = _BuyAll(close_at=index[20])
    result = Backtest(data, strategy, config=config, cost_model=CostModel.zero()).run()

    assert pd.Timestamp(strategy.calls[0].ts) == index[12]
    assert min(pd.Timestamp(event.ts) for event in result.position_events) == index[13]
    assert [point.ts for point in result.account.equity_curve] == list(index[12:])


def test_orders_for_symbols_without_a_bar_fill_as_in_a_sim() -> None:
    """After readiness, a decision on B's 20:00 bar, which A lacks, still
    orders A; it fills on A's next bar in both runs."""
    data, index = _gapped_pair()
    data = data.drop(("A", index[20]))
    config = _two_symbol_config(
        {"A": "24/7", "B": "24/7"},
        ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=3),
    )

    events = _assert_backtest_is_the_sim(
        lambda: _BuyAll(close_at=index[25], buy_at=index[20]),
        data,
        config,
        index[13],
        CostModel.zero(),
    )

    assert ("A", pd.Timestamp(index[21])) in {
        (event.symbol, pd.Timestamp(event.ts)) for event in events
    }


def test_a_fill_after_a_gap_is_capped_by_the_last_bar_before_it_as_in_a_sim() -> None:
    """The open decided on 08:00, A's last bar before three missing hours,
    fills at 12:00 capped by 08:00's volume of 5, in both runs: the bar
    before is the symbol's previous bar in the data, however old."""
    index = pd.date_range("2025-01-01", periods=24, freq="h", tz="UTC")
    data = _symbol_bars("A", index, 100.0)
    data.loc[("A", index[8]), "volume"] = 5.0
    data = data.drop([("A", start) for start in index[9:12]])

    events = _assert_backtest_is_the_sim(
        lambda: _FlipEach(index[20]),
        data,
        _two_symbol_config({"A": "24/7"}, ExecutionPolicy(warmup_periods=1), timeframe="H1"),
        index[4],
        CostModel.zero(),
    )

    assert {
        (pd.Timestamp(event.ts), event.event_type, event.fill_quantity) for event in events
    } >= {(index[12], "open", 0.5), (index[13], "close", 0.5)}


def _three_calendars() -> tuple[pd.DataFrame, dict[str, str]]:
    """A on 24/7 days, B on XNYS and C on TAIFEX regular sessions: three bar
    grids, each completing at its own time of day."""
    pytest.importorskip("exchange_calendars")
    from datetime import date

    from librae.core.trading_calendar import _session_segments, sessions_in_range

    def opens(calendar_id: str) -> pd.DatetimeIndex:
        return pd.DatetimeIndex(
            [
                _session_segments(calendar_id, day, "regular")[0][0]
                for day in sessions_in_range(date(2026, 1, 2), date(2026, 2, 6), calendar_id)
            ]
        )

    days = pd.date_range("2026-01-01", "2026-02-06", freq="D", tz="UTC")
    data = pd.concat(
        [
            _symbol_bars("A", days, 100.0),
            _symbol_bars("B", opens("XNYS"), 200.0),
            _symbol_bars("C", opens("XTAIFEX"), 300.0),
        ]
    )
    return data, {"A": "24/7", "B": "XNYS", "C": "XTAIFEX"}


def _calendars_config(calendars: dict[str, str], warmup_periods: int, **fields) -> RunConfig:
    return _two_symbol_config(
        calendars,
        ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=warmup_periods),
        timeframe="D1",
        session_mode="regular",
        **fields,
    )


def test_three_calendars_decide_as_a_sim_from_start() -> None:
    data, calendars = _three_calendars()
    warmup_periods = 2

    _assert_backtest_is_the_sim(
        lambda: _FlipEach(pd.Timestamp("2026-02-02", tz="UTC")),
        data,
        _calendars_config(calendars, warmup_periods),
        pd.Timestamp("2026-01-06", tz="UTC"),
        CostModel.zero(),
    )


@pytest.mark.parametrize("start", ["2026-01-06", "2026-01-07 03:00", "2026-01-08 12:00"])
@pytest.mark.parametrize("warmup_periods", [2, 4, 5, 6])
def test_three_calendars_trade_every_event_from_the_first_decision(
    warmup_periods: int, start: str
) -> None:
    """The first decision is on the first event whose bars all start at or
    after start once every symbol has its warmup; every later event is
    valued, so no position goes unmarked between two decisions."""
    data, calendars = _three_calendars()
    at = pd.Timestamp(start, tz="UTC")
    strategy = _FlipEach(pd.Timestamp("2026-02-02", tz="UTC"))
    backtest = Backtest(
        data,
        strategy,
        config=_calendars_config(calendars, warmup_periods, mode="backtest", start=start),
        cost_model=CostModel.zero(),
    )
    result = backtest.run()

    first = pd.Timestamp(strategy.calls[0].ts)
    counts = dict.fromkeys(calendars, 0)
    expected = None
    available = {
        symbol: [
            pd.Timestamp(period_close(bar, "D1", calendars[symbol], session_mode="regular"))
            for bar in data.xs(symbol, level="symbol").index
        ]
        for symbol in calendars
    }
    for instant in sorted({close for closes in available.values() for close in closes}):
        bars = {
            symbol: data.xs(symbol, level="symbol").index[closes.index(instant)]
            for symbol, closes in available.items()
            if instant in closes
        }
        for symbol in bars:
            counts[symbol] += 1
        if min(bars.values()) >= at and min(counts.values()) >= warmup_periods:
            expected = instant
            break
    assert first == expected
    curve = [point.ts for point in result.account.equity_curve]
    assert curve == sorted(
        {close for closes in available.values() for close in closes if close >= first}
    )


def _24_7_and_xnys() -> pd.DataFrame:
    """A on 24/7 days and B on January's XNYS sessions."""
    pytest.importorskip("exchange_calendars")
    days = pd.date_range("2026-01-01", "2026-01-31", freq="D", tz="UTC")
    holidays = {"01-01", "01-19"}
    sessions = pd.DatetimeIndex(
        [
            day + pd.Timedelta(hours=14, minutes=30)
            for day in days
            if day.dayofweek < 5 and day.strftime("%m-%d") not in holidays
        ]
    )
    return pd.concat([_symbol_bars("A", days, 100.0), _symbol_bars("B", sessions, 200.0)])


def test_no_warning_when_start_falls_before_the_first_session_bar(caplog) -> None:
    """Start at midnight; B's first bar at or after it opens at 14:30, and
    the warmup is full there."""
    data = _24_7_and_xnys()
    config = _calendars_config({"A": "24/7", "B": "XNYS"}, 2, mode="backtest", start="2026-01-06")
    Backtest(
        data,
        _FlipEach(pd.Timestamp("2026-01-26", tz="UTC")),
        config=config,
        cost_model=CostModel.zero(),
    ).run()

    assert "first decides at" not in caplog.text


def test_a_short_warmup_is_warned_about(caplog) -> None:
    data = _24_7_and_xnys()
    config = _calendars_config({"A": "24/7", "B": "XNYS"}, 5, mode="backtest", start="2026-01-06")
    Backtest(
        data,
        _FlipEach(pd.Timestamp("2026-01-26", tz="UTC")),
        config=config,
        cost_model=CostModel.zero(),
    ).run()

    assert "first decides at" in caplog.text


def test_an_adv_cap_limits_fills_as_in_a_sim() -> None:
    """ADV over four daily sessions of 1,000 at a 0.05% cap allows 0.5 a
    session: an order for 1 fills half."""
    execution = ExecutionPolicy(
        max_bar_volume_participation_rate=None,
        warmup_periods=2,
        adv_lookback_sessions=4,
        max_adv_participation_rate=0.0005,
    )
    data = _bars(16, "D1")
    starts = data.index.get_level_values("datetime")

    events = _assert_backtest_is_the_sim(
        lambda: _FlipEach(starts[12]),
        data.rename(index={SYMBOL: "A"}, level="symbol"),
        _two_symbol_config({"A": "24/7"}, execution, timeframe="D1"),
        starts[5],
        CostModel.zero(),
    )

    assert {event.fill_quantity for event in events} == {0.5}


def test_the_sim_feature_window_with_decide_at_is_warmup_periods() -> None:
    """Decision times compute features again from the bar cache, through the
    same window as every bar."""
    windows: list[int] = []

    def features(history: pd.DataFrame) -> pd.DataFrame:
        windows.append(len(history))
        return history

    execution = ExecutionPolicy(
        max_bar_volume_participation_rate=None,
        warmup_periods=2,
        adv_lookback_sessions=4,
        max_adv_participation_rate=1.0,
        decide_at=(DecideAt(anchor="regular_open", offset_minutes=600),),
    )
    strategy = _Flip()
    sim = _Sim(strategy, _bars(24 * 3), execution, timeframe="H1", feature_fn=features)
    sim.poll_from(30)

    assert strategy.calls
    assert set(windows) == {2}
