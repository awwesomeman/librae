"""A configured backtest's bars before ``config.start`` are warmup: history
only, as the bars a sim fetches before its first decision."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from librae.backtest.engine import Backtest
from librae.core.cost_model import CostModel
from librae.core.run_config import DecideAt, ExecutionPolicy, RunConfig
from librae.core.strategy import Context, OrderIntent, Strategy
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
    seeing the bars closed by then."""

    def __init__(
        self,
        strategy: Strategy,
        data: pd.DataFrame,
        execution: ExecutionPolicy,
        *,
        timeframe: str,
        feature_fn=lambda history: history,
    ) -> None:
        frame = data.xs(SYMBOL, level="symbol").reset_index().rename(columns={"datetime": "ts"})
        self._interval = INTERVALS[timeframe]
        self._starts = list(frame["ts"])
        self.clock = {"now": self._published(0).to_pydatetime()}
        self.position_events: list = []
        self.equity: list[tuple[pd.Timestamp, float]] = []
        self.trader = LiveTrader(
            strategy,
            feature_fn,
            config=_config("sim", execution, timeframe),
            adapter={SYMBOL: lambda _symbol, _timeframe, _limit, **_kwargs: frame.copy()},
            cost_model=CostModel.zero(),
            clock=lambda: self.clock["now"],
        )
        self.trader._on_position_event = lambda event, _sequence: self.position_events.append(event)
        self.trader._on_bar = lambda _run_id, ts, _account, _currency, equity, *_rest: (
            self.equity.append((pd.Timestamp(ts), equity))
        )
        self.trader._last_reconciliation_at = self.clock["now"]

    def _published(self, bar: int) -> pd.Timestamp:
        return self._starts[bar] + self._interval + pd.Timedelta(minutes=1)

    def poll_from(self, bar: int) -> None:
        """Start at ``bar``'s close and poll after every later bar."""
        for position in range(bar, len(self._starts)):
            self.clock["now"] = self._published(position).to_pydatetime()
            self.trader._poll_cycle()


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
