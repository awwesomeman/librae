"""``execution.decide_at``: when a strategy decides, apart from its bar timeframe.

Design: docs/decisions/2026-12-10-scheduled-decisions.md
"""

from __future__ import annotations

import sys
import textwrap
from datetime import date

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
)
from librae.orchestration.cli import build_run

from tests.conftest import declare_instruments, primary_subscriptions_for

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
def test_sim_and_live_refuse_decide_at(mode: str) -> None:
    with pytest.raises(ValueError, match="decide_at is supported only when mode='backtest'"):
        _config(mode=mode, execution=ExecutionPolicy(decide_at=(OPEN,)))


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
