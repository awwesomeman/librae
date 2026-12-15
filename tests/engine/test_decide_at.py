"""``execution.decide_at``: when a strategy decides, apart from its bar timeframe.

Design: docs/decisions/2026-12-10-scheduled-decisions.md
"""

from __future__ import annotations

import sys
import textwrap
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest
from librae.backtest.engine import Backtest
from librae.core.cost_model import CostModel
from librae.core.run_config import (
    AccountConfig,
    DecideAt,
    ExecutionPolicy,
    RunConfig,
    RuntimePolicy,
    default_poll_seconds,
    execution_settings,
    strategy_version,
    version_settings,
)
from librae.core.strategy import Context, OrderIntent, Strategy
from librae.core.trading_calendar import (
    _session_segments,
    decision_bar_start,
    decision_clock_text,
    decision_time_problem,
    decision_times,
    period_close,
)
from librae.live import engine as live_engine
from librae.live.alerts import EVENTS, Level
from librae.live.engine import LiveTrader
from librae.live.state import MemoryLiveStateStore
from librae.orchestration.cli import build_run

from tests.conftest import declare_instruments, make_test_cfg, primary_subscriptions_for
from tests.engine.live_factories import capture_alerts, halt_file_of, titled
from tests.engine.test_live_runner import _broker_report, _mock_order_adapter

CLOSE_MINUS_ONE = DecideAt(anchor="regular_close", offset_minutes=-1)
OPEN = DecideAt(anchor="regular_open", offset_minutes=0)
TAIPEI = "Asia/Taipei"


def _config(**overrides: object) -> RunConfig:
    values: dict[str, object] = {
        "strategy_name": "pinned",
        "symbols": ["BTCUSDT"],
        "timeframe": "H1",
        "market": "crypto",
        "data_source": "binance_spot",
        "account": AccountConfig(currency="USDT", initial_cash=100_000.0),
        "mode": "backtest",
    }
    values.update(overrides)
    return RunConfig(**values)


# ── Config ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("decide_at", "message"),
    [
        ("regular_open", "must be a list"),
        ({"anchor": "regular_open", "offset_minutes": 0}, "must be a list"),
        ([], "must not be empty"),
        ([{"anchor": "regular_open"}], r"exactly the keys anchor and offset_minutes"),
        (
            [{"anchor": "regular_open", "offset_minutes": 0, "weekday": 1}],
            r"exactly the keys anchor and offset_minutes",
        ),
        (["regular_open"], r"decide_at\[0\] must be a mapping"),
        ([{"anchor": "extended_open", "offset_minutes": 0}], "anchor must be one of"),
        ([{"anchor": "regular_open", "offset_minutes": 1.0}], "must be an integer"),
        ([{"anchor": "regular_open", "offset_minutes": True}], "must be an integer"),
        ([{"anchor": "regular_open", "offset_minutes": "5"}], "must be an integer"),
    ],
)
def test_invalid_decide_at_is_refused(decide_at: object, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        ExecutionPolicy(decide_at=decide_at)  # type: ignore[arg-type]


def test_decide_at_is_sorted_and_deduplicated() -> None:
    declared = ExecutionPolicy(
        decide_at=[
            {"anchor": "regular_open", "offset_minutes": 0},
            CLOSE_MINUS_ONE,
            {"anchor": "regular_open", "offset_minutes": 0},
        ]
    )

    assert declared.decide_at == (CLOSE_MINUS_ONE, OPEN)
    assert (
        _config(execution=declared).config_hash
        == _config(execution=ExecutionPolicy(decide_at=(CLOSE_MINUS_ONE, OPEN))).config_hash
    )


def test_unset_decide_at_keeps_the_config_hash_and_strategy_version() -> None:
    """Pinned values of the same config computed before decide_at existed."""
    config = _config()

    assert config.config_hash == "da2284882c86127bc7b6b6c8dee88e5e"
    assert strategy_version(config, "rev") == "d02ecf7298e1064c615a102bc9638e9b"
    assert "decide_at" not in execution_settings(config.execution)


def test_decide_at_changes_the_config_hash_and_strategy_version() -> None:
    unset = _config()
    set_ = _config(execution=ExecutionPolicy(decide_at=(CLOSE_MINUS_ONE, OPEN)))

    assert set_.config_hash != unset.config_hash
    assert strategy_version(set_, "rev") != strategy_version(unset, "rev")
    assert version_settings(set_)["execution"]["decide_at"] == [
        {"anchor": "regular_close", "offset_minutes": -1},
        {"anchor": "regular_open", "offset_minutes": 0},
    ]


@pytest.mark.parametrize("mode", ["sim", "live"])
def test_sim_and_live_take_decide_at(mode: str) -> None:
    config = _config(mode=mode, execution=ExecutionPolicy(decide_at=(OPEN,)))

    assert config.execution.decide_at == (OPEN,)


# ── poll_seconds ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("timeframe", "seconds"),
    [("M1", 6), ("5m", 30), ("M15", 90), ("M30", 180), ("H1", 300), ("D1", 300)],
)
def test_poll_seconds_defaults_to_a_tenth_of_the_timeframe_within_bounds(
    timeframe: str, seconds: int
) -> None:
    assert default_poll_seconds(timeframe) == seconds
    assert _config(timeframe=timeframe, mode="sim").runtime.poll_seconds == seconds


def test_poll_seconds_floor_is_five_seconds() -> None:
    # No supported timeframe is shorter than a minute; the floor is still the rule.
    assert min(default_poll_seconds(f"M{n}") for n in (1, 2)) == 6
    assert default_poll_seconds("M1") >= 5


def test_an_explicit_poll_seconds_wins() -> None:
    for value in (0, 17):
        config = _config(timeframe="M1", runtime=RuntimePolicy(poll_seconds=value))
        assert config.runtime.poll_seconds == value


def test_poll_seconds_stays_out_of_the_config_hash() -> None:
    assert (
        _config(runtime=RuntimePolicy(poll_seconds=17)).config_hash
        == _config(runtime=RuntimePolicy()).config_hash
    )


_CLI_CONFIG = """\
strategy:
  symbol: BTCUSDT
  timeframe: 1m
  execution:
    decide_at:
      - {anchor: regular_close, offset_minutes: -1}
      - {anchor: regular_open, offset_minutes: 0}
"""


def test_cli_sim_needs_no_poll_seconds(tmp_path, monkeypatch) -> None:
    (tmp_path / "config.yaml").write_text("strategy:\n  symbol: BTCUSDT\n  timeframe: 1m\n")
    monkeypatch.setattr(sys, "argv", ["test", "--mode", "sim", "--no-db"])

    config, _ = build_run("test_strat", str(tmp_path / "run.py"))

    assert config.runtime.poll_seconds == 6


def test_cli_reads_decide_at_from_yaml(tmp_path, monkeypatch) -> None:
    (tmp_path / "config.yaml").write_text(textwrap.dedent(_CLI_CONFIG))
    monkeypatch.setattr(sys, "argv", ["test", "--no-db"])

    config, _ = build_run("test_strat", str(tmp_path / "run.py"))

    assert config.execution.decide_at == (CLOSE_MINUS_ONE, OPEN)


# ── Calendar ──────────────────────────────────────────────────────────────


def _local(values) -> list[str]:
    return [pd.Timestamp(value).tz_convert(TAIPEI).strftime("%m-%d %H:%M") for value in values]


def test_decision_times_anchor_to_the_regular_session() -> None:
    # 2026-03-03 and 03-04 are TAIFEX sessions with a night segment before them.
    times = decision_times((CLOSE_MINUS_ONE, OPEN), date(2026, 3, 3), date(2026, 3, 4), "XTAIFEX")

    assert _local(times) == ["03-03 08:45", "03-03 13:44", "03-04 08:45", "03-04 13:44"]


def test_the_decision_bar_comes_from_the_calendar() -> None:
    close_time, open_time = (
        decision_times((anchor,), date(2026, 3, 4), date(2026, 3, 4), "XTAIFEX")[0]
        for anchor in (CLOSE_MINUS_ONE, OPEN)
    )

    def bar(at: pd.Timestamp, timeframe: str, mode: str) -> str:
        return _local([decision_bar_start(at, timeframe, "XTAIFEX", session_mode=mode)])[0]

    assert bar(close_time, "M1", "extended") == "03-04 13:43"
    # The open reads the night segment's last bar, not a bar of the day.
    assert bar(open_time, "M1", "extended") == "03-04 04:59"
    # Without the night it reads the previous day's close.
    assert bar(open_time, "M1", "regular") == "03-03 13:44"
    assert bar(open_time, "D1", "regular") == "03-03 08:45"


@pytest.mark.parametrize(
    ("entry", "timeframe", "calendar_id", "mode", "message"),
    [
        (DecideAt("regular_close", 0), "M1", "XTAIFEX", "extended", "not a bar start"),
        (CLOSE_MINUS_ONE, "M15", "XTAIFEX", "extended", "its M15 bar starts at"),
        (DecideAt("regular_open", 30), "D1", "XTAIFEX", "regular", "its D1 bar starts at"),
        (OPEN, "M1", "XNYS", "extended", "does not describe the bars"),
        (DecideAt("regular_close", -10), "M1", "XTAIFEX", "overnight", "not a bar start"),
    ],
)
def test_startup_check_refuses_times_that_are_not_bar_starts(
    entry: DecideAt, timeframe: str, calendar_id: str, mode: str, message: str
) -> None:
    (at,) = decision_times((entry,), date(2026, 3, 4), date(2026, 3, 4), calendar_id)

    problem = decision_time_problem(at, timeframe, calendar_id, session_mode=mode)

    assert problem is not None and message in problem


@pytest.mark.parametrize(
    ("entry", "timeframe", "calendar_id", "mode"),
    [
        (CLOSE_MINUS_ONE, "M1", "XTAIFEX", "extended"),
        (OPEN, "M1", "XTAIFEX", "extended"),
        (DecideAt("regular_close", -15), "M15", "XTAIFEX", "regular"),
        (OPEN, "D1", "XTAIFEX", "regular"),
        (OPEN, "M1", "XNYS", "regular"),
        (DecideAt("regular_close", 0), "H1", "24/7", "extended"),
    ],
)
def test_startup_check_accepts_bar_starts_with_a_bar_before(
    entry: DecideAt, timeframe: str, calendar_id: str, mode: str
) -> None:
    (at,) = decision_times((entry,), date(2026, 3, 4), date(2026, 3, 4), calendar_id)

    assert decision_time_problem(at, timeframe, calendar_id, session_mode=mode) is None


def test_decision_clock_text() -> None:
    assert (
        decision_clock_text((CLOSE_MINUS_ONE, OPEN), "XTAIFEX", date(2026, 3, 4))
        == "13:44 and 08:45 Asia/Taipei, every session"
    )
    assert decision_clock_text((OPEN,), "24/7", date(2026, 3, 4)) == "00:00 UTC, every session"


# ── Backtest ──────────────────────────────────────────────────────────────


def _frame(index: pd.DatetimeIndex, symbol: str = "SYM") -> pd.DataFrame:
    prices = 100.0 + np.arange(len(index), dtype=np.float64)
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


class _Recorder(Strategy):
    """Buys on its first call and sells on its second, recording every call."""

    def __init__(self) -> None:
        self.calls: list[Context] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        self.calls.append(ctx)
        if len(self.calls) == 1:
            return [OrderIntent(action="long", quantity=1.0)]
        if len(self.calls) == 2:
            return [OrderIntent(action="close")]
        return []


def _run(
    data: pd.DataFrame,
    decide_at: tuple[DecideAt, ...] | None,
    *,
    timeframe: str,
    calendar_id: str = "24/7",
    session_mode: str = "extended",
    strategy: Strategy | None = None,
) -> tuple[Backtest, _Recorder]:
    recorder = strategy or _Recorder()
    backtest = Backtest(
        data,
        recorder,
        initial_balance=1_000_000.0,
        cost_model=CostModel.zero(),
        primary_subscriptions=primary_subscriptions_for(
            data, timeframe, calendar_id=calendar_id, session_mode=session_mode
        ),
        instrument_overrides=declare_instruments(data),
        execution=ExecutionPolicy(max_bar_volume_participation_rate=None, decide_at=decide_at),
    )
    backtest.run()
    return backtest, recorder


TEN_UTC = DecideAt("regular_open", 600)


def test_without_decide_at_the_strategy_decides_on_every_bar() -> None:
    data = _frame(pd.date_range("2025-01-01", periods=30, freq="h", tz="UTC"))

    _, recorder = _run(data, None, timeframe="H1")

    assert len(recorder.calls) == 30


def test_backtest_decides_only_at_decision_times() -> None:
    index = pd.date_range("2025-01-01", periods=72, freq="h", tz="UTC")
    backtest, recorder = _run(_frame(index), (TEN_UTC,), timeframe="H1")

    assert [ctx.ts for ctx in recorder.calls] == [
        pd.Timestamp(f"2025-01-0{day} 09:00", tz="UTC") for day in (1, 2, 3)
    ]
    assert [ctx.decision_at for ctx in recorder.calls] == [
        pd.Timestamp(f"2025-01-0{day} 10:00", tz="UTC") for day in (1, 2, 3)
    ]
    assert [ctx.period_index for ctx in recorder.calls] == [0, 1, 2]
    # The decision bar's own data, and fills at the open of the bar at T.
    assert recorder.calls[0].bar["close"] == 109.25
    events = backtest.result.position_events
    assert [(event.ts, event.price) for event in events] == [
        (pd.Timestamp("2025-01-01 10:00", tz="UTC"), 110.0),
        (pd.Timestamp("2025-01-02 10:00", tz="UTC"), 134.0),
    ]


def test_a_decision_bar_without_trades_is_read_empty() -> None:
    index = pd.date_range("2025-01-01", periods=72, freq="h", tz="UTC")
    index = index[index != pd.Timestamp("2025-01-02 09:00", tz="UTC")]
    backtest, recorder = _run(_frame(index), (TEN_UTC,), timeframe="H1")

    second = recorder.calls[1]
    assert second.ts == pd.Timestamp("2025-01-02 09:00", tz="UTC")
    assert dict(second.bar) == {}
    assert second.bars == {}
    assert backtest.result.position_events[1].ts == pd.Timestamp("2025-01-02 10:00", tz="UTC")


def test_a_session_with_no_tradable_bar_cancels_the_decision() -> None:
    # Session 2025-01-01 has no bar from 10:00 on, so the decision for 10:00
    # must not fill at the next session's first bar.
    index = pd.date_range("2025-01-01", periods=72, freq="h", tz="UTC")
    index = index[(index < pd.Timestamp("2025-01-01 10:00", tz="UTC")) | (index.day != 1)]
    backtest, recorder = _run(_frame(index), (TEN_UTC,), timeframe="H1")

    assert len(recorder.calls) == 3
    events = backtest.result.position_events
    # The buy decided for day 1 never fills; day 2's close finds nothing to
    # close, and nothing fills before day 2's own decision time.
    assert all(event.ts >= pd.Timestamp("2025-01-02 10:00", tz="UTC") for event in events)
    cancelled = [
        event
        for event in backtest.result.runtime_events
        if event.detail.get("reason") == "decision_session_closed"
    ]
    assert len(cancelled) == 1
    assert cancelled[0].ts == pd.Timestamp("2025-01-02 00:00", tz="UTC")
    assert cancelled[0].detail["decision_at"] == "2025-01-01T10:00:00+00:00"


def test_backtest_refuses_decision_times_that_are_not_bar_starts() -> None:
    index = pd.date_range("2025-01-01", periods=48, freq="h", tz="UTC")
    recorder = _Recorder()

    with pytest.raises(ValueError, match="H1 bars cannot decide at"):
        _run(_frame(index), (DecideAt("regular_open", 30),), timeframe="H1", strategy=recorder)
    assert recorder.calls == []


def _taifex_minutes(labels: tuple[date, ...], mode: str = "extended") -> pd.DatetimeIndex:
    blocks = [
        pd.date_range(segment_open, segment_close, freq="1min", inclusive="left")
        for label in labels
        for segment_open, segment_close in _session_segments("XTAIFEX", label, mode)
    ]
    return pd.DatetimeIndex(np.concatenate([block.values for block in blocks]), tz="UTC")


def test_backtest_refuses_symbols_on_different_calendars() -> None:
    index = _taifex_minutes((date(2026, 3, 3), date(2026, 3, 4)), "regular")
    data = pd.concat([_frame(index, "AAA"), _frame(index, "BBB")])
    subscriptions = primary_subscriptions_for(
        data.loc[["AAA"]], "M1", calendar_id="XTAIFEX", session_mode="regular"
    ) + primary_subscriptions_for(
        data.loc[["BBB"]], "M1", calendar_id="XTAIFEX_1725", session_mode="regular"
    )
    recorder = _Recorder()
    backtest = Backtest(
        data,
        recorder,
        initial_balance=1_000_000.0,
        cost_model=CostModel.zero(),
        primary_subscriptions=subscriptions,
        instrument_overrides=declare_instruments(data),
        execution=ExecutionPolicy(decide_at=(OPEN,)),
    )

    with pytest.raises(ValueError, match="needs every symbol on one calendar"):
        backtest.run()
    assert recorder.calls == []


def test_backtest_refuses_a_symbol_without_a_calendar() -> None:
    data = _frame(pd.date_range("2025-01-01", periods=48, freq="h", tz="UTC"))
    backtest = Backtest(
        data,
        _Recorder(),
        initial_balance=1_000_000.0,
        cost_model=CostModel.zero(),
        instrument_overrides=declare_instruments(data),
        execution=ExecutionPolicy(decide_at=(OPEN,)),
    )

    with pytest.raises(
        ValueError, match=r"needs every symbol on one calendar; got \{'SYM': None\}"
    ):
        backtest.run()


class _OvernightHold(Strategy):
    """Buys one minute before the day-session close and sells at the next open."""

    def __init__(self) -> None:
        self.calls: list[Context] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        self.calls.append(ctx)
        assert ctx.decision_at is not None
        if pd.Timestamp(ctx.decision_at).tz_convert(TAIPEI).hour == 13:
            return [] if ctx.positions else [OrderIntent(action="long", quantity=1.0)]
        return [OrderIntent(action="close")] if ctx.positions else []


def test_a_session_without_bars_cancels_its_decisions_before_the_next_one() -> None:
    # The 03-04 session has no bars, as a session cancelled after the calendar
    # was built: its open close-out would otherwise still be pending when the
    # 03-05 open decides the same close again.
    index = _taifex_minutes((date(2026, 3, 3), date(2026, 3, 5), date(2026, 3, 6)), "regular")
    strategy = _OvernightHold()
    backtest, _ = _run(
        _frame(index),
        (CLOSE_MINUS_ONE, OPEN),
        timeframe="M1",
        calendar_id="XTAIFEX",
        session_mode="regular",
        strategy=strategy,
    )

    assert "03-04 08:45" in _local(ctx.decision_at for ctx in strategy.calls)
    cancelled = [
        event.detail["decision_at"]
        for event in backtest.result.runtime_events
        if event.detail.get("reason") == "decision_session_closed"
    ]
    assert cancelled == ["2026-03-04T00:45:00+00:00"]
    # Bought before the 03-03 close, sold at the 03-05 open.
    assert _local(event.ts for event in backtest.result.position_events)[:2] == [
        "03-03 13:44",
        "03-05 08:45",
    ]


def test_the_taifex_example_decides_before_the_close_and_at_the_open() -> None:
    index = _taifex_minutes((date(2026, 3, 3), date(2026, 3, 4), date(2026, 3, 5)))
    strategy = _OvernightHold()
    backtest, _ = _run(
        _frame(index),
        (CLOSE_MINUS_ONE, OPEN),
        timeframe="M1",
        calendar_id="XTAIFEX",
        strategy=strategy,
    )

    # The open reads the night's last bar, hours before the decision time.
    assert _local(ctx.ts for ctx in strategy.calls) == [
        "03-03 04:59",
        "03-03 13:43",
        "03-04 04:59",
        "03-04 13:43",
        "03-05 04:59",
        "03-05 13:43",
    ]
    assert _local(ctx.decision_at for ctx in strategy.calls) == [
        "03-03 08:45",
        "03-03 13:44",
        "03-04 08:45",
        "03-04 13:44",
        "03-05 08:45",
        "03-05 13:44",
    ]
    assert _local(event.ts for event in backtest.result.position_events)[:4] == [
        "03-03 13:44",
        "03-04 08:45",
        "03-04 13:44",
        "03-05 08:45",
    ]


# ── Sim and live ──────────────────────────────────────────────────────────


class _Flip(Strategy):
    """Buys when flat and closes when held, recording every call; keeps no
    state of its own, so a restarted run decides as an unbroken one."""

    def __init__(self) -> None:
        self.calls: list[Context] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        self.calls.append(ctx)
        if ctx.positions:
            return [OrderIntent(action="close")]
        return [OrderIntent(action="long", quantity=1.0)]


def _execution(decide_at: tuple[DecideAt, ...], warmup_periods: int = 1) -> ExecutionPolicy:
    return ExecutionPolicy(
        max_bar_volume_participation_rate=None, warmup_periods=warmup_periods, decide_at=decide_at
    )


def _backtest(
    data: pd.DataFrame,
    decide_at: tuple[DecideAt, ...],
    strategy: Strategy,
    *,
    timeframe: str,
    calendar_id: str = "24/7",
    session_mode: str = "extended",
):
    return Backtest(
        data,
        strategy,
        initial_balance=100_000.0,
        cost_model=CostModel.zero(),
        primary_subscriptions=primary_subscriptions_for(
            data, timeframe, calendar_id=calendar_id, session_mode=session_mode
        ),
        instrument_overrides=declare_instruments(data),
        execution=_execution(decide_at),
    ).run()


class _Runtime:
    """Sim, or live with an ``order_adapter``, of ``data``'s symbols on one
    calendar, polled at given instants. Each poll sees the bars available by
    then, as a feed serves them, except those starting in ``withheld``; with
    ``limited``, only the newest bars a fetch asks for."""

    def __init__(
        self,
        strategy: Strategy,
        data: pd.DataFrame,
        decide_at: tuple[DecideAt, ...],
        *,
        timeframe: str,
        now: pd.Timestamp,
        calendar_id: str = "24/7",
        session_mode: str = "extended",
        state_store: MemoryLiveStateStore | None = None,
        order_adapter=None,
        withheld: set[pd.Timestamp] | None = None,
        poll_seconds: int = 0,
        warmup_periods: int = 1,
        feature_fn=lambda history: history,
        limited: bool = False,
    ) -> None:
        symbols = list(dict.fromkeys(data.index.get_level_values("symbol")))
        frames = {
            symbol: data.xs(symbol, level="symbol").reset_index().rename(columns={"datetime": "ts"})
            for symbol in symbols
        }
        self.withheld = withheld if withheld is not None else set()
        self.clock = {"now": now.to_pydatetime()}
        self.position_events: list = []
        self.equity: list[tuple[pd.Timestamp, float]] = []
        self.runtime_events: list = []
        self.order_adapter = order_adapter
        live: dict = {}
        overrides: dict = {}
        if order_adapter is not None:
            state_store = state_store or MemoryLiveStateStore(restart_durable_for_tests=True)
            live = {
                "order_adapter": order_adapter,
                "runtime_revision": "decide",
                "halt_file": halt_file_of(state_store),
            }
            # Reconciliation reads the mock's flat book; these tests are about decisions.
            overrides = {"broker": "binance", "reconciliation_interval_seconds": 10**7}
        self.trader = LiveTrader(
            strategy,
            feature_fn,
            state_store=state_store,
            **live,
            config=make_test_cfg(
                mode="live" if live else "sim",
                symbols=symbols,
                timeframe=timeframe,
                session_mode=session_mode,
                instrument_overrides={
                    symbol: {
                        "instrument_type": "spot",
                        "currency": "USDT",
                        "calendar_id": calendar_id,
                    }
                    for symbol in symbols
                },
                symbol_cost_overrides={symbol: {"multiplier": 1.0} for symbol in symbols},
                execution=_execution(decide_at, warmup_periods),
                poll_seconds=poll_seconds,
                **overrides,
            ),
            adapter={
                symbol: (
                    lambda _symbol, _timeframe, limit, frame=frames[symbol], **_kwargs: self._serve(
                        frame, limit if limited else None
                    )
                )
                for symbol in symbols
            },
            cost_model=CostModel.zero(),
            clock=lambda: self.clock["now"],
            on_runtime_event=self.runtime_events.append,
        )
        self.alerts = capture_alerts(self.trader)
        self.trader._on_position_event = lambda event, _sequence: self.position_events.append(event)
        self.trader._on_bar = lambda _run_id, ts, _account, _currency, equity, *_rest: (
            self.equity.append((pd.Timestamp(ts), equity))
        )
        self.trader._last_reconciliation_at = self.clock["now"]

    def _serve(self, frame: pd.DataFrame, limit: int | None) -> pd.DataFrame:
        served = frame.loc[~frame["ts"].isin(self.withheld)]
        if limit is None:
            return served.copy()
        subscription = self.trader._primary_subscriptions[0]
        closed = [
            period_close(
                start,
                subscription.timeframe,
                subscription.calendar_id,
                session_mode=subscription.session_mode,
            )
            <= self.clock["now"]
            for start in served["ts"]
        ]
        return served.loc[closed].tail(limit).copy()

    def poll(self, *instants: pd.Timestamp) -> None:
        for now in instants:
            self.clock["now"] = now.to_pydatetime()
            self.trader._poll_cycle()


def _utc(text: str) -> pd.Timestamp:
    return pd.Timestamp(text, tz="UTC")


def _hourly(*, missing: tuple[str, ...] = (), until: str = "2025-01-03 09:00") -> pd.DataFrame:
    """Hourly bars from 2025-01-01 through ``until``. Through day 3's 09:00,
    day 3's decision reads the last bar and is left unfilled, so a run that
    flips each day ends flat."""
    index = pd.date_range(_utc("2025-01-01"), _utc(until), freq="h")
    return _frame(index[~index.isin([_utc(text) for text in missing])])


def _published(data: pd.DataFrame, after: pd.Timedelta) -> list[pd.Timestamp]:
    """``after`` past the close of each hourly bar of ``data``."""
    starts = data.index.get_level_values("datetime")
    return [start + pd.Timedelta(hours=1) + after for start in starts]


def _calls(strategy) -> list[tuple]:
    return [
        (
            pd.Timestamp(ctx.ts),
            pd.Timestamp(ctx.decision_at),
            ctx.period_index,
            {field: ctx.bar[field] for field in ("open", "close") if field in ctx.bar},
            {
                symbol: (position.side, position.quantity, position.periods_held)
                for symbol, position in ctx.positions.items()
            },
        )
        for ctx in strategy.calls
    ]


def _fills(events) -> list[tuple]:
    return [
        (
            pd.Timestamp(event.ts),
            event.event_type,
            event.side,
            event.fill_quantity,
            event.price,
            event.realized_pnl,
            event.periods_held,
        )
        for event in events
    ]


def _assert_sim_is_the_backtest(runtimes: list[_Runtime], result, backtest_strategy) -> None:
    """Calls, position events, equity curve and closed trades all match."""
    assert [call for runtime in runtimes for call in _calls(runtime.trader._strategy)] == _calls(
        backtest_strategy
    )
    events = [event for runtime in runtimes for event in runtime.position_events]
    assert _fills(events) == _fills(result.position_events)
    assert [point for runtime in runtimes for point in runtime.equity] == [
        (pd.Timestamp(point.ts), point.equity) for point in result.account.equity_curve
    ]
    assert [
        (pd.Timestamp(event.entry_at), pd.Timestamp(event.ts), event.realized_pnl)
        for event in events
        if event.event_type == "close"
    ] == [
        (pd.Timestamp(trade.entry_at), pd.Timestamp(trade.exit_at), trade.net_pnl)
        for trade in result.trades
    ]


def _restarted(data: pd.DataFrame, decide_at, chunks: list[list[pd.Timestamp]], **kwargs):
    """A sim of ``_Flip`` over ``chunks`` of polls on one state store, started
    again at each chunk's first poll."""
    store = MemoryLiveStateStore()
    runtimes = []
    for chunk in chunks:
        runtime = _Runtime(_Flip(), data, decide_at, now=chunk[0], state_store=store, **kwargs)
        runtime.poll(*chunk)
        runtimes.append(runtime)
    return runtimes


def _skipped(runtime: _Runtime, reason: str) -> list[str]:
    return [
        event.detail["decision_at"]
        for event in runtime.runtime_events
        if event.event_type == "decision_skipped" and event.detail.get("reason") == reason
    ]


@pytest.mark.parametrize(
    ("missing", "polled"),
    [
        pytest.param((), "every bar", id="polled at every bar"),
        pytest.param((), "daily", id="polled daily, catching up"),
        pytest.param(("2025-01-02 09:00",), "every bar", id="a decision bar without trades"),
        pytest.param(("2025-01-02 09:00",), "daily", id="without trades, catching up"),
    ],
)
def test_sim_decides_and_fills_as_a_backtest_does(missing: tuple[str, ...], polled: str) -> None:
    data = _hourly(missing=missing)
    backtest_strategy = _Flip()
    result = _backtest(data, (TEN_UTC,), backtest_strategy, timeframe="H1")
    strategy = _Flip()
    published = _published(data, pd.Timedelta(minutes=1))
    polls = (
        published
        if polled == "every bar"
        else [published[0], _utc("2025-01-01 23:30"), _utc("2025-01-02 23:30"), published[-1]]
    )
    runtime = _Runtime(strategy, data, (TEN_UTC,), timeframe="H1", now=polls[0])
    runtime.poll(*polls)

    assert [pd.Timestamp(ctx.decision_at) for ctx in strategy.calls] == [
        _utc(f"2025-01-0{day} 10:00") for day in (1, 2, 3)
    ]
    _assert_sim_is_the_backtest([runtime], result, backtest_strategy)
    assert [event.event_type for event in runtime.position_events] == ["open", "close"]


def test_a_restart_between_the_decision_and_its_fill_fills_as_a_backtest_does() -> None:
    data = _hourly()
    backtest_strategy = _Flip()
    result = _backtest(data, (TEN_UTC,), backtest_strategy, timeframe="H1")
    published = _published(data, pd.Timedelta(minutes=1))
    decided = published.index(_utc("2025-01-01 10:01")) + 1
    first, restarted = _restarted(
        data, (TEN_UTC,), [published[:decided], published[decided:]], timeframe="H1"
    )

    assert len(first.trader._strategy.calls) == 1
    assert first.position_events == []
    _assert_sim_is_the_backtest([first, restarted], result, backtest_strategy)


def _xnys_hours(labels: tuple[date, ...]) -> pd.DataFrame:
    blocks = [
        pd.date_range(segment_open, segment_close, freq="h", inclusive="left")
        for label in labels
        for segment_open, segment_close in _session_segments("XNYS", label, "regular")
    ]
    return _frame(pd.DatetimeIndex(np.concatenate([block.values for block in blocks]), tz="UTC"))


def test_a_restart_between_the_decision_bar_and_the_decision_time_decides_on_that_bar() -> None:
    """The open reads the previous session's last bar, processed the evening
    before; restarted overnight, sim decides on it at the open."""
    data = _xnys_hours((date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)))
    backtest_strategy = _Flip()
    result = _backtest(
        data, (OPEN,), backtest_strategy, timeframe="H1", calendar_id="XNYS", session_mode="regular"
    )
    starts = list(data.index.get_level_values("datetime"))
    closes = [min(start + pd.Timedelta(hours=1), _utc(f"{start.date()} 21:00")) for start in starts]
    polls = [close + pd.Timedelta(minutes=1) for close in closes]
    night = _utc("2026-01-06 12:00")
    runtimes = _restarted(
        data,
        (OPEN,),
        [
            [poll for poll in polls if poll < night],
            # Down overnight: the first poll is a minute after the open, with no new bar.
            [_utc("2026-01-06 14:31"), *(poll for poll in polls if poll > night)],
        ],
        timeframe="H1",
        calendar_id="XNYS",
        session_mode="regular",
    )

    first_call = runtimes[1].trader._strategy.calls[0]
    assert pd.Timestamp(first_call.ts) == _utc("2026-01-05 20:30")
    assert pd.Timestamp(first_call.decision_at) == _utc("2026-01-06 14:30")
    _assert_sim_is_the_backtest(runtimes, result, backtest_strategy)


def test_a_decision_bar_late_within_the_grace_is_waited_for() -> None:
    data = _hourly()
    backtest_strategy = _Flip()
    result = _backtest(data, (TEN_UTC,), backtest_strategy, timeframe="H1")
    strategy = _Flip()
    published = _published(data, pd.Timedelta(minutes=1))
    late = _utc("2025-01-01 09:00")
    runtime = _Runtime(
        strategy, data, (TEN_UTC,), timeframe="H1", now=published[0], withheld={late}
    )
    runtime.poll(*(poll for poll in published if poll < _utc("2025-01-01 10:30")))
    assert strategy.calls == []

    runtime.withheld.clear()
    runtime.poll(*(poll for poll in published if poll > _utc("2025-01-01 10:30")))

    _assert_sim_is_the_backtest([runtime], result, backtest_strategy)
    assert not titled(runtime.alerts, "Decision Bar Missing")


def test_past_the_grace_sim_decides_on_the_data_at_hand_with_an_alert() -> None:
    """The 09:00 bar had no trades and the feed serves nothing after it for
    hours: past the grace the decision is made on the bars before it, as a
    backtest of the same bars makes it, and fills once the feed resumes."""
    data = _hourly(missing=("2025-01-01 09:00",))
    backtest_strategy = _Flip()
    result = _backtest(data, (TEN_UTC,), backtest_strategy, timeframe="H1")
    strategy = _Flip()
    published = _published(data, pd.Timedelta(minutes=1))
    after_outage = {_utc("2025-01-01 10:00"), _utc("2025-01-01 11:00")}
    runtime = _Runtime(
        strategy, data, (TEN_UTC,), timeframe="H1", now=published[0], withheld=set(after_outage)
    )
    runtime.poll(*(poll for poll in published if poll < _utc("2025-01-01 10:30")))
    runtime.poll(_utc("2025-01-01 11:59"))
    assert strategy.calls == []

    # The feed is stale by now, which holds every-bar decisions, not this one.
    runtime.poll(_utc("2025-01-01 12:01"))
    assert titled(runtime.alerts, "Stale Data")
    assert [pd.Timestamp(ctx.ts) for ctx in strategy.calls] == [_utc("2025-01-01 09:00")]
    assert titled(runtime.alerts, "Decision Bar Missing")

    runtime.withheld.clear()
    runtime.poll(*(poll for poll in published if poll > _utc("2025-01-01 12:01")))

    _assert_sim_is_the_backtest([runtime], result, backtest_strategy)


def test_a_decision_bar_arriving_past_the_grace_is_read_by_no_decision() -> None:
    """Decided without it, the decision still fills at the bar at its time,
    not on the late bar, which starts before that time."""
    data = _hourly()
    strategy = _Flip()
    published = _published(data, pd.Timedelta(minutes=1))
    late = {_utc(f"2025-01-01 {hour}:00") for hour in ("09", "10", "11")}
    runtime = _Runtime(
        strategy, data, (TEN_UTC,), timeframe="H1", now=published[0], withheld=set(late)
    )
    runtime.poll(*(poll for poll in published if poll < _utc("2025-01-01 10:30")))
    runtime.poll(_utc("2025-01-01 12:01"))
    runtime.withheld.clear()
    runtime.poll(_utc("2025-01-01 12:02"))

    assert [(pd.Timestamp(ctx.ts), dict(ctx.bar)) for ctx in strategy.calls] == [
        (_utc("2025-01-01 09:00"), {})
    ]
    assert [(event.event_type, pd.Timestamp(event.ts)) for event in runtime.position_events] == [
        ("open", _utc("2025-01-01 10:00"))
    ]


@pytest.mark.parametrize("restarted", [False, True], ids=["unbroken", "restarted before the close"])
def test_a_decision_whose_session_closes_without_a_bar_is_cancelled_with_an_alert(
    restarted: bool,
) -> None:
    # Day 1 has no bar from 10:00: its decision must not fill on day 2. Day
    # 2 then buys, and day 3 sells on the last bar.
    data = _hourly(
        missing=tuple(f"2025-01-01 {hour}:00" for hour in range(10, 24)),
        until="2025-01-03 10:00",
    )
    backtest_strategy = _Flip()
    result = _backtest(data, (TEN_UTC,), backtest_strategy, timeframe="H1")
    published = _published(data, pd.Timedelta(minutes=1))
    decided = published.index(_utc("2025-01-01 10:01")) + 1
    runtimes = _restarted(
        data,
        (TEN_UTC,),
        [published[:decided], published[decided:]] if restarted else [published],
        timeframe="H1",
    )

    _assert_sim_is_the_backtest(runtimes, result, backtest_strategy)
    runtime = runtimes[-1]
    assert _skipped(runtime, "decision_session_closed") == ["2025-01-01T10:00:00+00:00"]
    assert [
        event.detail["decision_at"]
        for event in result.runtime_events
        if event.detail.get("reason") == "decision_session_closed"
    ] == ["2025-01-01T10:00:00+00:00"]
    assert titled(runtime.alerts, "Decision Skipped")


def _taifex(labels: tuple[date, ...], mode: str) -> pd.DataFrame:
    """Minute bars of the sessions, but for the last one's 13:44 bar: the
    decision before that close is left unfilled, so both runs end flat."""
    return _frame(_taifex_minutes(labels, mode)[:-1])


def _taifex_polls(data: pd.DataFrame, mode: str) -> list[pd.Timestamp]:
    """Polls at a few instants of each session, past each decision time and
    fill bar, so every other bar is caught up on."""
    starts = data.index.get_level_values("datetime")
    labels = sorted({start.tz_convert(TAIPEI).date() for start in starts})
    polls = [starts[0] + pd.Timedelta(minutes=1, seconds=5)]
    for label in labels:
        local = pd.Timestamp(label).tz_localize(TAIPEI)
        polls.extend(
            (local + offset).tz_convert("UTC")
            for offset in (
                pd.Timedelta(hours=8, minutes=45, seconds=30),
                pd.Timedelta(hours=8, minutes=46, seconds=30),
                pd.Timedelta(hours=13, minutes=44, seconds=30),
                pd.Timedelta(hours=13, minutes=45, seconds=30),
            )
        )
    return sorted(poll for poll in polls if poll >= polls[0])


@pytest.mark.parametrize(
    ("labels", "mode"),
    [
        pytest.param(
            (date(2026, 3, 3), date(2026, 3, 4), date(2026, 3, 5)),
            "extended",
            id="the open reads the night's last bar",
        ),
        pytest.param(
            (date(2026, 3, 3), date(2026, 3, 5), date(2026, 3, 6)),
            "regular",
            id="a session without bars cancels its decisions",
        ),
    ],
)
def test_the_taifex_example_runs_in_sim_as_in_a_backtest(
    labels: tuple[date, ...], mode: str
) -> None:
    data = _taifex(labels, mode)
    backtest_strategy = _OvernightHold()
    result = _backtest(
        data,
        (CLOSE_MINUS_ONE, OPEN),
        backtest_strategy,
        timeframe="M1",
        calendar_id="XTAIFEX",
        session_mode=mode,
    )
    strategy = _OvernightHold()
    polls = _taifex_polls(data, mode)
    runtime = _Runtime(
        strategy,
        data,
        (CLOSE_MINUS_ONE, OPEN),
        timeframe="M1",
        calendar_id="XTAIFEX",
        session_mode=mode,
        now=polls[0],
    )
    runtime.poll(*polls)

    assert len(strategy.calls) == len(backtest_strategy.calls) > 4
    _assert_sim_is_the_backtest([runtime], result, backtest_strategy)
    assert _skipped(runtime, "decision_session_closed") == [
        event.detail["decision_at"]
        for event in result.runtime_events
        if event.detail.get("reason") == "decision_session_closed"
    ]


class _RestingBuy(Strategy):
    """At its first decision time bids below the market until cancelled; at
    its second closes what filled."""

    def __init__(self) -> None:
        self.calls: list[Context] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        self.calls.append(ctx)
        if len(self.calls) == 1:
            return [
                OrderIntent(action="long", quantity=1.0, limit_price=105.0, time_in_force="gtc")
            ]
        return [OrderIntent(action="close")] if ctx.positions else []


def test_a_decision_left_resting_outlives_its_session_as_in_a_backtest() -> None:
    """The bid reaches the executor at its decision time's bar and rests:
    its time in force, not that session's close, ends it."""
    data = _hourly(until="2025-01-02 10:00")
    low = data.index.get_level_values("datetime") == _utc("2025-01-02 03:00")
    data.loc[low, "low"] = 104.0
    backtest_strategy = _RestingBuy()
    result = _backtest(data, (TEN_UTC,), backtest_strategy, timeframe="H1")
    strategy = _RestingBuy()
    published = _published(data, pd.Timedelta(minutes=1))
    runtime = _Runtime(strategy, data, (TEN_UTC,), timeframe="H1", now=published[0])
    runtime.poll(*published)

    assert [(event.event_type, pd.Timestamp(event.ts)) for event in runtime.position_events] == [
        ("open", _utc("2025-01-02 03:00")),
        ("close", _utc("2025-01-02 10:00")),
    ]
    _assert_sim_is_the_backtest([runtime], result, backtest_strategy)
    assert _skipped(runtime, "decision_session_closed") == []


def _live(
    strategy: Strategy,
    data: pd.DataFrame,
    now: pd.Timestamp,
    placed: list,
    decide_at: tuple[DecideAt, ...] = (TEN_UTC,),
    timeframe: str = "H1",
    **kwargs,
) -> _Runtime:
    """A live ``_Runtime`` whose broker fills each order at once, noting when it was sent."""
    adapter = _mock_order_adapter()
    runtime: _Runtime | None = None

    def place(signal):
        assert runtime is not None
        placed.append((signal["canonical_symbol"], pd.Timestamp(runtime.clock["now"])))
        return _broker_report(order_id=signal["client_order_id"], quantity=signal["quantity"])

    adapter.place_order.side_effect = place
    runtime = _Runtime(
        strategy, data, decide_at, timeframe=timeframe, now=now, order_adapter=adapter, **kwargs
    )
    return runtime


def _references(runtime: _Runtime) -> dict[str, float]:
    """The decision price each live order was prepared against, by symbol."""
    return {
        call.args[0]["canonical_symbol"]: call.args[0]["reference_price"]
        for call in runtime.order_adapter.prepare_order.call_args_list
    }


def test_live_sends_its_order_at_the_decision_time() -> None:
    placed: list = []
    strategy = _Flip()
    runtime = _live(strategy, _hourly(), _utc("2025-01-01 09:01"), placed)
    runtime.poll(_utc("2025-01-01 09:01"), _utc("2025-01-01 09:59"))
    assert strategy.calls == []

    runtime.poll(_utc("2025-01-01 10:00:05"))

    assert placed == [("SYM", _utc("2025-01-01 10:00:05"))]
    assert pd.Timestamp(strategy.calls[0].ts) == _utc("2025-01-01 09:00")
    assert pd.Timestamp(strategy.calls[0].decision_at) == _utc("2025-01-01 10:00")


class _BuyBoth(Strategy):
    def __init__(self) -> None:
        self.calls: list[Context] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        self.calls.append(ctx)
        if len(self.calls) > 1:
            return []
        return [
            OrderIntent(symbol=symbol, action="long", quantity=1.0) for symbol in ("SYM", "OTH")
        ]


def test_live_sends_every_leg_at_the_decision_time_priced_on_its_last_close() -> None:
    """OTH has no bar at 09:00: its leg goes out with SYM's, priced on OTH's
    08:00 close, rather than waiting for a bar that closes after 10:00."""
    oth = pd.date_range(_utc("2025-01-01"), _utc("2025-01-03 09:00"), freq="h")
    oth = oth[oth != _utc("2025-01-01 09:00")]
    data = pd.concat([_hourly(), _frame(oth, "OTH")])
    placed: list = []
    first_poll = _utc("2025-01-01 01:01")
    runtime = _live(_BuyBoth(), data, first_poll, placed)
    # Past 10:00:30 the 09:00 bar no longer waits for OTH's (COHORT_HOLD).
    runtime.poll(first_poll, _utc("2025-01-01 09:01"), _utc("2025-01-01 10:00:35"))

    assert sorted(placed) == [
        ("OTH", _utc("2025-01-01 10:00:35")),
        ("SYM", _utc("2025-01-01 10:00:35")),
    ]
    closes = data["close"]
    assert _references(runtime) == {
        "SYM": closes[("SYM", _utc("2025-01-01 09:00"))],
        "OTH": closes[("OTH", _utc("2025-01-01 08:00"))],
    }


def test_live_skips_a_decision_reached_after_its_session_closed() -> None:
    """The 23:00 decision bar had no trades and the next bar, the first
    after the day's close, is what shows it: within the grace, but nothing
    may be sent into the next session."""
    placed: list = []
    strategy = _Flip()
    data = _hourly(missing=("2025-01-01 22:00",), until="2025-01-02 02:00")
    runtime = _live(
        strategy,
        data,
        _utc("2025-01-01 01:01"),
        placed,
        decide_at=(DecideAt("regular_close", -60),),
    )
    runtime.poll(_utc("2025-01-01 01:01"), _utc("2025-01-01 22:01"), _utc("2025-01-01 23:00:05"))
    assert strategy.calls == []

    runtime.poll(_utc("2025-01-02 00:01"))

    assert placed == []
    assert strategy.calls == []
    assert _skipped(runtime, "decision_session_closed") == ["2025-01-01T23:00:00+00:00"]
    (skipped,) = titled(runtime.alerts, "Decision Skipped")
    assert EVENTS[skipped["kind"]].level == Level.ACTION


def _with_rows(history: pd.DataFrame) -> pd.DataFrame:
    """The history, each bar carrying how many bars its window held."""
    return history.assign(rows=len(history))


@pytest.mark.parametrize(
    "restart",
    [
        pytest.param(_utc("2025-01-01 11:30"), id="one bar after the decision bar"),
        pytest.param(_utc("2025-01-01 12:00"), id="two bars after it, at the grace's end"),
    ],
)
def test_a_restarted_live_run_decides_on_the_decision_bar_with_its_whole_window(
    restart: pd.Timestamp,
) -> None:
    """Down from 07:01, live restarts after the 10:00 decision time with the
    09:00 decision bar among bars it steps over: it still reads that bar,
    with a full five-bar window, and prices the order on its close."""
    placed: list = []
    store = MemoryLiveStateStore(restart_durable_for_tests=True)
    data = _hourly()
    kwargs = {"state_store": store, "warmup_periods": 5, "feature_fn": _with_rows, "limited": True}
    first = _live(_Flip(), data, _utc("2025-01-01 05:01"), placed, **kwargs)
    first.poll(_utc("2025-01-01 05:01"), _utc("2025-01-01 07:01"))
    first.trader._release_lease()

    strategy = _Flip()
    restarted = _live(strategy, data, restart, placed, **kwargs)
    restarted.poll(restart)

    (ctx,) = strategy.calls
    nine = data.loc[("SYM", _utc("2025-01-01 09:00"))]
    assert pd.Timestamp(ctx.ts) == _utc("2025-01-01 09:00")
    assert (ctx.bar["close"], ctx.bar["rows"]) == (nine["close"], 5)
    assert placed == [("SYM", restart)]
    assert _references(restarted) == {"SYM": nine["close"]}


@pytest.mark.parametrize(
    ("restart", "sent"),
    [
        pytest.param(_utc("2025-01-01 10:30"), True, id="within the grace it fires"),
        pytest.param(_utc("2025-01-01 12:30"), False, id="past the grace it is passed over"),
    ],
)
def test_live_fires_a_missed_decision_time_only_within_its_grace(
    restart: pd.Timestamp, sent: bool
) -> None:
    """Down from 09:30, the run restarts after the 10:00 decision time; the
    grace of H1 bars is two hours."""
    placed: list = []
    store = MemoryLiveStateStore(restart_durable_for_tests=True)
    first = _live(_Flip(), _hourly(), _utc("2025-01-01 09:01"), placed, state_store=store)
    first.poll(_utc("2025-01-01 09:01"))
    first.trader._release_lease()

    strategy = _Flip()
    restarted = _live(strategy, _hourly(), restart, placed, state_store=store)
    restarted.poll(restart)

    assert placed == ([("SYM", restart)] if sent else [])
    assert [pd.Timestamp(ctx.decision_at) for ctx in strategy.calls] == (
        [_utc("2025-01-01 10:00")] if sent else []
    )
    assert _skipped(restarted, "decision_time_missed") == (
        [] if sent else ["2025-01-01T10:00:00+00:00"]
    )
    assert bool(titled(restarted.alerts, "Decision Skipped")) is not sent
    assert restarted.trader._last_trigger_at == _utc("2025-01-01 10:00")


def test_live_passes_over_a_decision_time_while_its_feed_fails() -> None:
    """The feed fails from 10:00: past that time's grace it is skipped with
    an alert then, not once the feed answers again."""
    placed: list = []
    strategy = _Flip()
    runtime = _live(strategy, _hourly(), _utc("2025-01-01 09:01"), placed)
    runtime.poll(_utc("2025-01-01 09:01"))
    serve = runtime._serve

    def failing(*_args) -> pd.DataFrame:
        raise ConnectionError("feed down")

    runtime._serve = failing
    # At the grace's end the time is not missed yet, nor decided on old bars.
    runtime.poll(_utc("2025-01-01 10:00:05"), _utc("2025-01-01 12:00"))
    assert _skipped(runtime, "decision_time_missed") == []
    assert (placed, strategy.calls) == ([], [])
    assert not titled(runtime.alerts, "Decision Bar Missing")

    runtime.poll(_utc("2025-01-01 12:00:05"))

    assert _skipped(runtime, "decision_time_missed") == ["2025-01-01T10:00:00+00:00"]
    assert titled(runtime.alerts, "Decision Skipped")
    runtime._serve = serve
    runtime.poll(_utc("2025-01-01 12:01"))
    assert placed == []
    assert strategy.calls == []
    assert len(titled(runtime.alerts, "Decision Skipped")) == 1


def test_live_skips_the_day_close_decision_when_its_feed_fails_to_the_close() -> None:
    """TAIFEX's 13:44 decision with the feed failing from 13:44: the day
    session closes at 13:45, inside the two-minute grace, and the time is
    skipped then as one its session closed on."""
    placed: list = []
    strategy = _Flip()
    data = _frame(_taifex_minutes((date(2026, 3, 3),)))
    start = pd.Timestamp("2026-03-03 13:40:05", tz=TAIPEI).tz_convert("UTC")
    runtime = _live(
        strategy,
        data,
        start,
        placed,
        decide_at=(CLOSE_MINUS_ONE,),
        timeframe="M1",
        calendar_id="XTAIFEX",
    )
    runtime.poll(start)

    def failing(*_args) -> pd.DataFrame:
        raise ConnectionError("feed down")

    runtime._serve = failing
    runtime.poll(pd.Timestamp("2026-03-03 13:44:30", tz=TAIPEI).tz_convert("UTC"))
    assert _skipped(runtime, "decision_session_closed") == []

    runtime.poll(pd.Timestamp("2026-03-03 13:45:30", tz=TAIPEI).tz_convert("UTC"))

    assert _skipped(runtime, "decision_session_closed") == ["2026-03-03T05:44:00+00:00"]
    assert titled(runtime.alerts, "Decision Skipped")
    assert (placed, strategy.calls) == ([], [])


def test_the_loop_wakes_at_the_decision_time_and_retries_until_it_fires() -> None:
    strategy = _Flip()
    runtime = _Runtime(
        strategy,
        _hourly(),
        (TEN_UTC,),
        timeframe="H1",
        now=_utc("2025-01-01 01:01"),
        poll_seconds=300,
        withheld={_utc("2025-01-01 09:00")},
    )
    runtime.poll(_utc("2025-01-01 01:01"), _utc("2025-01-01 09:01"))
    next_poll = runtime.trader._next_poll_at

    assert next_poll(_utc("2025-01-01 09:50").to_pydatetime()) == _utc("2025-01-01 09:55")
    assert next_poll(_utc("2025-01-01 09:58").to_pydatetime()) == _utc("2025-01-01 10:00")
    # Due, but its bar has not arrived: it retries soon.
    runtime.poll(_utc("2025-01-01 10:00:02"))
    assert strategy.calls == []
    assert next_poll(_utc("2025-01-01 10:00:02").to_pydatetime()) == _utc("2025-01-01 10:00:07")

    runtime.withheld.clear()
    runtime.poll(_utc("2025-01-01 10:00:07"))
    assert len(strategy.calls) == 1
    assert next_poll(_utc("2025-01-01 10:00:07").to_pydatetime()) == _utc("2025-01-01 10:05:07")


@pytest.mark.parametrize(
    ("state", "now"),
    [
        pytest.param({"_halted": True}, "2025-01-01 10:00:02", id="halted"),
        pytest.param(
            {"_market_data_fetch_failures": {"SYM": 1}}, "2025-01-01 10:00:02", id="fetch failing"
        ),
        pytest.param({}, "2025-01-01 12:00:02", id="past the grace"),
    ],
)
def test_the_short_retry_stops_once_a_new_bar_cannot_make_the_time_fire(
    state: dict, now: str
) -> None:
    strategy = _Flip()
    runtime = _Runtime(
        strategy,
        _hourly(),
        (TEN_UTC,),
        timeframe="H1",
        now=_utc("2025-01-01 01:01"),
        poll_seconds=300,
        withheld={_utc("2025-01-01 09:00")},
    )
    runtime.poll(_utc("2025-01-01 01:01"), _utc("2025-01-01 09:01"), _utc("2025-01-01 10:00:02"))
    for name, value in state.items():
        setattr(runtime.trader, name, value)
    runtime.clock["now"] = _utc(now).to_pydatetime()

    assert runtime.trader._next_poll_at(_utc(now).to_pydatetime()) == _utc(now) + pd.Timedelta(
        minutes=5
    )


def test_a_later_decision_time_the_feed_cannot_decide_at_is_skipped_with_an_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the startup check, a time the calendar gives but the bars do not
    allow is passed over once, alerted, and the run decides on."""
    data = _hourly()
    strategy = _Flip()
    published = _published(data, pd.Timedelta(minutes=1))
    runtime = _Runtime(strategy, data, (TEN_UTC,), timeframe="H1", now=published[0])
    bad = _utc("2025-01-02 10:00")
    checked = live_engine.decision_time_problem
    monkeypatch.setattr(
        live_engine,
        "decision_time_problem",
        lambda at, *args, **kwargs: (
            "not a bar start: closed early" if at == bad else checked(at, *args, **kwargs)
        ),
    )
    runtime.poll(*published)
    runtime.trader._next_poll_at((bad - pd.Timedelta(minutes=1)).to_pydatetime())

    assert [pd.Timestamp(ctx.decision_at) for ctx in strategy.calls] == [
        _utc("2025-01-01 10:00"),
        _utc("2025-01-03 10:00"),
    ]
    assert _skipped(runtime, "decision_time_invalid") == ["2025-01-02T10:00:00+00:00"]
    (skipped,) = titled(runtime.alerts, "Decision Skipped")
    assert "closed early" in skipped["cause"]


def test_run_sleeps_until_the_decision_time_and_says_when_it_decides() -> None:
    strategy = _Flip()
    runtime = _Runtime(
        strategy,
        _hourly(),
        (TEN_UTC,),
        timeframe="H1",
        now=_utc("2025-01-01 01:01"),
        poll_seconds=300,
    )
    runtime.poll(_utc("2025-01-01 01:01"), _utc("2025-01-01 09:01"))
    runtime.clock["now"] = _utc("2025-01-01 09:57").to_pydatetime()
    sleeps: list[float] = []

    def advance(seconds: float) -> None:
        sleeps.append(seconds)
        runtime.clock["now"] += timedelta(seconds=seconds)

    runtime.trader._sleep = advance
    runtime.trader.run(max_iterations=2)

    assert sleeps == [180.0]
    assert [pd.Timestamp(ctx.decision_at) for ctx in strategy.calls] == [_utc("2025-01-01 10:00")]
    (started,) = [alert for alert in runtime.alerts if alert["kind"] == "run_started"]
    assert started["cause"].endswith("on SYM 1h, decides at 10:00 UTC, every session")


@pytest.mark.parametrize(
    ("decide_at", "message"),
    [
        pytest.param((DecideAt("regular_open", 30),), "H1 bars cannot decide at", id="not a bar"),
        pytest.param((TEN_UTC,), "needs every symbol on one calendar", id="two calendars"),
    ],
)
def test_sim_refuses_decision_times_before_it_starts(
    decide_at: tuple[DecideAt, ...], message: str
) -> None:
    calendars = {"A": "24/7", "B": "24/7" if message.startswith("H1") else "XNYS"}
    with pytest.raises(ValueError, match=message):
        LiveTrader(
            _Flip(),
            lambda history: history,
            config=make_test_cfg(
                mode="sim",
                symbols=list(calendars),
                timeframe="H1",
                session_mode="regular",
                instrument_overrides={
                    symbol: {"instrument_type": "spot", "currency": "USDT", "calendar_id": calendar}
                    for symbol, calendar in calendars.items()
                },
                execution=_execution(decide_at),
            ),
            adapter=lambda *_args, **_kwargs: pd.DataFrame(),
            cost_model=CostModel.zero(),
            clock=lambda: _utc("2025-01-01").to_pydatetime(),
        )
