"""Resampler output must survive both cadence gates, on every calendar.

If the resampler, ``validate_bar_cadence`` and the backtest loader each
decided where a bar closed, a series librae produced could be rejected by
librae. These tests run the whole path end to end; the calendars with more
than one segment per session are the ones at risk, and ``XTAIFEX_1725`` is
here as a known-good control.

Whether the calendar describes the geometry at all is a per-series question
answered by ``bucket_geometry_is_known``, so every matrix here runs in both
session modes. Bar phase is deliberately not judged: only the close is.
"""

from __future__ import annotations

from datetime import date

import numpy as np
import pandas as pd
import pytest
from librae.backtest.engine import _resolve_data_timeframe
from librae.core import trading_calendar
from librae.core.market_data import (
    MarketDataSubscription,
    completion_floor,
    normalize_bar_times,
    validate_bar_cadence,
)
from librae.core.trading_calendar import (
    _session_segments,
    period_start,
    resample_session_ohlcv,
)
from librae.core.utils import interval_to_timedelta

from tests.conftest import FULL_MARGIN_DECLARATION

CALENDARS = ("XTAIFEX", "XTAIFEX_1725", "XTKS", "XHKG", "XSHG", "XNYS", "24/7")
TIMEFRAMES = ("M15", "H1", "H2", "H3", "H4", "H6", "D1")
SYMBOL = "SYM"

# Under session_mode="extended" a calendar that models only its regular
# sessions describes none of the feed's geometry, so these series fall back to
# the nominal interval and the short gap a truncated bucket leaves still reads
# as an overlap. Every entry is a library-backed calendar: librae writes the
# TAIFEX segments itself, so XTAIFEX takes the geometry path in either mode and
# is absent here.
REJECTED_UNDER_EXTENDED = frozenset(
    {
        ("XTKS", "H2"),
        ("XTKS", "H4"),
        ("XTKS", "H6"),
        ("XHKG", "H2"),
        ("XHKG", "H4"),
        ("XHKG", "H6"),
        # XSHG's segments are exactly two hours, so no H2 bucket is ever
        # truncated and the nominal rule is satisfied.
        ("XSHG", "H4"),
        ("XSHG", "H6"),
    }
)
# These clear the overlap check but not the loader: with no truncation to
# explain them, the mode of bar-to-bar gaps reads back as another bar size, so
# the declared timeframe is refused.
MISLABELLED_UNDER_EXTENDED = frozenset(
    {("XTKS", "H3"), ("XHKG", "H3"), ("XSHG", "H2"), ("XSHG", "H3")}
)


def _session_minutes(
    calendar_id: str, sessions: int = 12, session_mode: str = "extended"
) -> pd.DatetimeIndex:
    """One-minute bars covering the segments a feed in the mode carries."""
    if calendar_id == "24/7":
        return pd.date_range("2024-06-03", periods=sessions * 1440, freq="1min", tz="UTC")

    import exchange_calendars as xcals

    exchange_id = "XTAI" if calendar_id.startswith("XTAIFEX") else calendar_id
    labels = xcals.get_calendar(exchange_id).sessions_in_range("2024-06-03", "2024-08-30")
    blocks = [
        pd.date_range(segment_open, segment_close, freq="1min", inclusive="left")
        for label in labels[:sessions]
        for segment_open, segment_close in _session_segments(
            calendar_id, label.date(), session_mode
        )
    ]
    return pd.DatetimeIndex(np.concatenate([block.values for block in blocks]), tz="UTC").unique()


def _ohlcv(index: pd.DatetimeIndex) -> pd.DataFrame:
    size = len(index)
    return pd.DataFrame(
        {
            "open": np.full(size, 100.0),
            "high": np.full(size, 101.0),
            "low": np.full(size, 99.0),
            "close": np.full(size, 100.5),
            "volume": np.ones(size),
        },
        index=index,
    )


def _resampled(calendar_id: str, timeframe: str) -> pd.DataFrame:
    target_seconds = int(interval_to_timedelta(timeframe).total_seconds())
    return resample_session_ohlcv(
        _ohlcv(_session_minutes(calendar_id)),
        target_seconds,
        calendar_id,
    )


def _panel(index: pd.DatetimeIndex) -> pd.DataFrame:
    frame = _ohlcv(index)
    frame.index = pd.MultiIndex.from_arrays(
        [[SYMBOL] * len(index), index], names=["symbol", "datetime"]
    )
    return frame


def _load(index: pd.DatetimeIndex, timeframe: str, calendar_id: str, session_mode: str) -> str:
    return _resolve_data_timeframe(
        _panel(index),
        timeframe,
        {SYMBOL: calendar_id},
        session_mode=session_mode,
    )


def _regular_bar_starts(calendar_id: str, timeframe: str) -> pd.DatetimeIndex:
    """Starts of the bars a feed of the regular segments only carries."""
    minutes = _session_minutes(calendar_id, session_mode="regular")
    starts = {
        period_start(minute, timeframe, calendar_id, session_mode="regular") for minute in minutes
    }
    return pd.DatetimeIndex(sorted(starts))


@pytest.mark.parametrize("calendar_id", CALENDARS)
@pytest.mark.parametrize("timeframe", TIMEFRAMES)
def test_regular_session_bars_pass_both_cadence_gates(calendar_id: str, timeframe: str) -> None:
    index = _regular_bar_starts(calendar_id, timeframe)

    validate_bar_cadence(index, timeframe, calendar_id, session_mode="regular")

    if calendar_id.startswith("XTAIFEX") and timeframe == "H6":
        # The five-hour TAIFEX day segment holds one H6 bar, the very bar D1
        # is, so the loader reads the series as D1.
        with pytest.raises(ValueError, match=r"data timeframes=.*D1"):
            _load(index, timeframe, calendar_id, "regular")
        return
    assert _load(index, timeframe, calendar_id, "regular") == timeframe


@pytest.mark.parametrize("calendar_id", CALENDARS)
@pytest.mark.parametrize("timeframe", TIMEFRAMES)
def test_extended_sessions_keep_the_nominal_rule_on_regular_only_calendars(
    calendar_id: str, timeframe: str
) -> None:
    """Only a calendar that stops at its regular sessions falls back."""
    resampled = _resampled(calendar_id, timeframe)
    cell = (calendar_id, timeframe)

    if cell in REJECTED_UNDER_EXTENDED:
        with pytest.raises(ValueError, match=f"overlap timeframe={timeframe}"):
            validate_bar_cadence(resampled.index, timeframe, calendar_id, session_mode="extended")
    else:
        validate_bar_cadence(resampled.index, timeframe, calendar_id, session_mode="extended")

    if cell in REJECTED_UNDER_EXTENDED or cell in MISLABELLED_UNDER_EXTENDED:
        with pytest.raises(ValueError):
            _load(resampled.index, timeframe, calendar_id, "extended")
        return
    assert _load(resampled.index, timeframe, calendar_id, "extended") == timeframe


def test_resampled_taifex_hours_run_through_a_real_backtest() -> None:
    """The shape ``ShioajiAdapter.fetch_ohlcv('TXFR1', '1h')`` returns."""
    from librae.backtest.engine import Backtest
    from librae.core.cost_model import CostModel
    from librae.core.run_config import AccountConfig, RunConfig
    from librae.core.strategy import Strategy

    resampled = _resampled("XTAIFEX", "H1")
    config = RunConfig(
        strategy_name="session-cadence",
        mode="backtest",
        symbols=(SYMBOL,),
        timeframe="H1",
        market="tw_futures",
        data_source="test",
        session_mode="extended",
        account=AccountConfig(currency="TWD", initial_cash=1_000_000.0),
        symbol_cost_overrides={SYMBOL: {"multiplier": 1.0, "commission_per_contract": 0.0}},
        instrument_overrides={
            SYMBOL: {
                "data_adapter": "test",
                "instrument_type": "contract_monthly",
                "margin": FULL_MARGIN_DECLARATION,
                "continuous_alias": True,
                "currency": "TWD",
                "calendar_id": "XTAIFEX",
            }
        },
    )

    class DoNothing(Strategy):
        def on_bar(self, ctx):
            return []

    bars = _panel(resampled.index)
    bars["contract"] = "TX202612"  # a continuous series names each bar's contract
    result = Backtest(
        bars,
        DoNothing(),
        config=config,
        cost_model=CostModel.zero(),
    ).run()

    assert result.position_events == []


def test_truncated_final_bucket_is_cadence_not_overlap() -> None:
    """The gap the fix is about: XTAIFEX H4 leaves 2h15m before the next
    segment opens, which the fixed-duration rule reads as an overlap."""
    index = _resampled("XTAIFEX", "H4").index
    gaps = pd.Series(index).diff().dropna()

    assert bool((gaps < pd.Timedelta(hours=4)).any())


def _hourly(first: str, count: int, step_hours: int = 1) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(
        [pd.Timestamp(first) + pd.Timedelta(hours=step_hours * hour) for hour in range(count)]
    )


OFF_PHASE_FEEDS = {
    # 24/7 H4 anchored anywhere but midnight, and 24/7 H1 on the half hour:
    # the default crypto path, where no venue defines a phase to align to.
    "24/7-H4": ("24/7", "H4", _hourly("2024-06-03T02:00Z", 12, step_hours=4)),
    "24/7-H1": ("24/7", "H1", _hourly("2024-06-03T00:30Z", 12)),
    # Whole UTC hours inside one XNYS session, which opens at 14:30Z.
    "XNYS-H1": ("XNYS", "H1", _hourly("2024-06-03T15:00Z", 5)),
}


@pytest.mark.parametrize("session_mode", ("regular", "extended"))
@pytest.mark.parametrize("feed", sorted(OFF_PHASE_FEEDS))
def test_a_series_on_its_own_phase_is_accepted(feed: str, session_mode: str) -> None:
    """Phase is the series' own: only the close decides an overlap."""
    calendar_id, timeframe, index = OFF_PHASE_FEEDS[feed]

    validate_bar_cadence(index, timeframe, calendar_id, session_mode=session_mode)

    assert _load(index, timeframe, calendar_id, session_mode) == timeframe


@pytest.mark.parametrize("session_mode", ("regular", "extended"))
def test_out_of_session_bar_still_loads(session_mode: str) -> None:
    """The loader accepts bars outside every segment. The write path rejects
    them through ``completion_floor``; tightening the loader to match is a
    separate decision.
    """
    index = _resampled("XNYS", "H1").index.insert(0, pd.Timestamp("2024-06-03T00:00Z"))

    validate_bar_cadence(index, "H1", "XNYS", session_mode=session_mode)

    assert _load(index, "H1", "XNYS", session_mode) == "H1"


@pytest.mark.parametrize("session_mode", ("regular", "extended"))
@pytest.mark.parametrize("declared", ("M15", "M30"))
def test_coarse_data_cannot_pass_as_a_finer_declared_timeframe(
    declared: str, session_mode: str
) -> None:
    index = _resampled("XNYS", "H1").index

    with pytest.raises(ValueError, match=f"config.timeframe={declared} does not match"):
        _load(index, declared, "XNYS", session_mode)


@pytest.mark.parametrize("session_mode", ("regular", "extended"))
def test_the_declared_timeframe_the_data_really_is_loads(session_mode: str) -> None:
    index = _resampled("XNYS", "H1").index

    assert _load(index, "H1", "XNYS", session_mode) == "H1"


@pytest.mark.parametrize("session_mode", ("regular", "extended"))
@pytest.mark.parametrize("calendar_id", CALENDARS)
def test_overlapping_bar_is_rejected(calendar_id: str, session_mode: str) -> None:
    """H1 rather than H4 so the extra bar cannot also change what size the
    series looks like: every calendar here fits several H1 buckets in one
    segment, so the modal intra-segment gap stays an hour."""
    index = _resampled(calendar_id, "H1").index
    overlapping = index.insert(1, index[0] + pd.Timedelta(minutes=30)).sort_values()

    with pytest.raises(ValueError, match="overlap timeframe=H1"):
        validate_bar_cadence(overlapping, "H1", calendar_id, session_mode=session_mode)
    with pytest.raises(ValueError, match="overlap timeframe=H1"):
        _load(overlapping, "H1", calendar_id, session_mode)


def _subscription(calendar_id: str, timeframe: str, session_mode: str) -> MarketDataSubscription:
    return MarketDataSubscription(SYMBOL, timeframe, calendar_id, session_mode, "feed", "spot")


def _bars(calendar_id: str, timeframe: str, session_mode: str) -> pd.DatetimeIndex:
    """Intraday bar starts of a week with an early close (XNYS, July 3) and a weekend."""
    labels = trading_calendar.sessions_in_range(date(2024, 7, 1), date(2024, 7, 8), calendar_id)
    interval = interval_to_timedelta(timeframe)
    return pd.DatetimeIndex(
        [
            bar
            for label in labels
            for opened, closed in _session_segments(calendar_id, label, session_mode)
            for bar in pd.date_range(opened, closed, freq=interval, inclusive="left")
        ]
    )


def _bar_by_bar(
    index: pd.DatetimeIndex, subscription: MarketDataSubscription
) -> pd.DatetimeIndex | str:
    """What each bar alone completes at, or why the first one refused is."""
    try:
        return pd.DatetimeIndex(
            [
                completion_floor(bar, subscription, allow_extended_calendar_inference=False)
                for bar in index
            ]
        )
    except ValueError as refused:
        return str(refused)


@pytest.mark.parametrize("unit", ("s", "ms", "us", "ns"))
@pytest.mark.parametrize("timeframe", [each for each in TIMEFRAMES if each != "D1"])
@pytest.mark.parametrize(
    ("calendar_id", "session_mode"),
    [(calendar_id, "regular") for calendar_id in CALENDARS]
    + [(calendar_id, "extended") for calendar_id in ("XTAIFEX", "XTAIFEX_1725", "24/7")]
    + [(calendar_id, "overnight") for calendar_id in ("XTAIFEX", "XTAIFEX_1725")],
)
def test_a_series_completes_where_each_of_its_bars_does(
    calendar_id: str, session_mode: str, timeframe: str, unit: str
) -> None:
    """A series is clocked whole, a bar alone: both say the same, resolution included.

    ``merge_asof`` refuses keys of two resolutions, so one symbol's completion times
    must not come in another than they did.
    """
    index = _bars(calendar_id, timeframe, session_mode).as_unit(unit)
    subscription = _subscription(calendar_id, timeframe, session_mode)

    timestamps, available_at = normalize_bar_times(index, None, subscription)

    expected = _bar_by_bar(index, subscription)
    pd.testing.assert_index_equal(timestamps, index)
    pd.testing.assert_index_equal(available_at, expected)
    assert (timestamps.dtype, available_at.dtype) == (index.dtype, expected.dtype)


@pytest.mark.parametrize("unit", ("s", "ms", "us", "ns"))
def test_a_series_without_known_geometry_completes_after_its_interval(unit: str) -> None:
    """Bars off any one grid, as an after-hours feed has them across a clock change."""
    index = pd.DatetimeIndex(["2024-06-03T08:00Z", "2024-06-03T12:30Z", "2024-06-03T17:15Z"])
    index = index.as_unit(unit)
    subscription = _subscription("XNYS", "H4", "extended")

    _, available_at = normalize_bar_times(index, None, subscription)

    expected = _bar_by_bar(index, subscription)
    pd.testing.assert_index_equal(available_at, expected)
    assert available_at.dtype == expected.dtype


@pytest.mark.parametrize(
    ("calendar_id", "stray"),
    [
        ("24/7", "2024-07-03T03:02:00Z"),
        ("24/7", "2024-07-03T03:00:00.250Z"),
        ("XNYS", "2024-07-03T03:00:00Z"),
        ("XTAIFEX", "2024-07-03T03:02:00Z"),
    ],
)
@pytest.mark.parametrize("another_at_the_end", (False, True))
def test_a_series_names_its_first_misplaced_bar(
    calendar_id: str, stray: str, another_at_the_end: bool
) -> None:
    """Also where it is the only one, between bars that are in place."""
    bar = pd.Timestamp(stray)
    index = _bars(calendar_id, "M5", "regular")
    clear = index[abs(index - bar) >= pd.Timedelta(minutes=5)]  # so that no two bars overlap
    strays = [bar, index[-1] + pd.Timedelta(minutes=7)][: 1 + another_at_the_end]
    series = clear.append(pd.DatetimeIndex(strays)).sort_values()
    subscription = _subscription(calendar_id, "M5", "regular")

    with pytest.raises(ValueError) as refused:
        normalize_bar_times(series, None, subscription)

    assert str(refused.value) == _bar_by_bar(series, subscription)
    assert bar.isoformat() in str(refused.value)


@pytest.mark.parametrize("session_mode", ("extended", "overnight"))
def test_a_night_the_calendar_ends_in_is_refused_from_midnight(
    session_mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A TAIFEX night is on two local dates, and the second one's session can be past the
    calendar's last: the bars before midnight do not vouch for those after it."""
    midnight = pd.Timestamp("2024-07-03", tz="Asia/Taipei").tz_convert("UTC")
    known = trading_calendar.session_label

    def ending(value: object, calendar_id: str) -> date:
        if pd.Timestamp(value) >= midnight:
            raise ValueError("past the calendar's last session")
        return known(value, calendar_id)

    monkeypatch.setattr(trading_calendar, "session_label", ending)
    index = _bars("XTAIFEX", "H1", session_mode)
    subscription = _subscription("XTAIFEX", "H1", session_mode)

    before = index[index < midnight]
    pd.testing.assert_index_equal(
        normalize_bar_times(before, None, subscription)[1], _bar_by_bar(before, subscription)
    )
    for hours in (0, 2):
        through = index[index <= midnight + pd.Timedelta(hours=hours)]
        with pytest.raises(ValueError) as refused:
            normalize_bar_times(through, None, subscription)
        assert str(refused.value) == _bar_by_bar(through, subscription)
        assert midnight.isoformat() in str(refused.value)


def test_clocking_a_window_asks_the_calendar_per_segment_not_per_bar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sim clocks its whole cached window on every poll, new bar or not, so a
    lookup per bar is what an idle sim spends its processor time on."""
    days, lookups = 30, 0
    window = pd.date_range("2024-06-03", periods=days * 288, freq="5min", tz="UTC")
    containing = trading_calendar._segment_containing

    def counted(*args: object) -> object:
        nonlocal lookups
        lookups += 1
        return containing(*args)

    monkeypatch.setattr(trading_calendar, "_segment_containing", counted)

    normalize_bar_times(window, None, _subscription("24/7", "M5", "extended"))

    # A day is one segment: its overlap check, its close, and the start and the close of
    # its first and last bar.
    assert 0 < lookups <= 6 * days
