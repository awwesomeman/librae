"""A run's signals against the bars it stored: what price did after them, and after the average bar."""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd
import streamlit as st
from streamlit.delta_generator import DeltaGenerator

from librae.console import charts, common, db, queries, tz, ui
from librae.core.trading_calendar import ALWAYS_OPEN_CALENDAR

_BY_TIME, _BY_DATE = "Time after signal", "Signal date"
# The signal the reader chose to look at, with the ``_Reading.key`` it was chosen among. It is
# forgotten once another strategy or signal is shown, so each opens on its newest.
_CHOSEN_KEY = "librae_signal_chosen"
_DATE_KEY = "librae_signal_date"
_LATEST_ROWS = 5
# How many of the newest signals are measured first, for the parts of the page that show one.
_NEWEST = 50
_NONE = "–"
_SIGNAL_HELP = (
    "A bar where the strategy’s rule to trade fired",
    "Entry: to open a position",
    "Exit: to close one",
)


@dataclass(frozen=True)
class Areas:
    """Where each part of the page is drawn, from the top down."""

    controls: DeltaGenerator
    results: DeltaGenerator


def lay_out() -> Areas:
    """Reserve the page's areas, emptying the one that shows figures.

    Streamlit leaves what a page drew last in place until something is drawn over it, so the
    figures of the last strategy or signal would stand under the new one's name while its bars
    are read.
    """
    return Areas(
        controls=st.container(
            horizontal=True, vertical_alignment="bottom", key="librae_signal_controls"
        ),
        results=st.empty(),
    )


@dataclass(frozen=True)
class Choice:
    """A run's signals that are measured together: all of a type, or those of one sign."""

    signal_type: str
    side: int  # the sign of their stored value, 0 for all of them
    label: str
    sells: bool = False
    mixed: bool = False


def choices(recorded: pd.DataFrame, *, long: bool, short: bool) -> list[Choice]:
    """The signals one symbol recorded, apart by whether they buy or sell where that is known.

    A signal's sign is the side of the position it opens or closes. A type stored without a
    negative value may not use the sign, so the sides the run traded say which way it goes; with
    both sides traded its signals cannot be told apart, and with none it is not known.
    """
    found = []
    for row in recorded.itertuples():
        opens = row.signal_type == "entry"
        name = row.signal_type.title()
        if row.negative:
            sides = [side for side, count in ((1, row.positive), (-1, row.negative)) if count]
        elif long != short:
            sides = [1 if long else -1]
        else:
            found.append(Choice(row.signal_type, 0, name, mixed=long and short))
            continue
        for side in sides:
            buys = opens == (side > 0)
            found.append(
                Choice(
                    row.signal_type,
                    side if row.negative else 0,
                    f"{name} ({'buy' if buys else 'sell'})",
                    sells=not buys,
                )
            )
    return found


@dataclass(frozen=True)
class _Reading:
    """What the reader asked for, and the facts of the run needed to read it."""

    run_id: str
    mode: str
    timeframe: str
    symbol: str
    calendar_id: str | None
    session_mode: str
    rolled: bool
    choice: Choice
    horizon: int

    @property
    def key(self) -> str:
        """Which signals these are, whatever is measured of them."""
        return f"{self.run_id}_{self.symbol}_{self.choice.signal_type}_{self.choice.side}"

    @property
    def read(self) -> Callable[[str, tuple], pd.DataFrame]:
        return db.backtest_query if self.mode == "backtest" else db.query


def render(selected: common.Selection, areas: Areas) -> None:
    run = selected.run
    recorded = db.query(queries.SIGNAL_SYMBOLS, (run["run_id"],))
    if recorded.empty:
        areas.results.info("This run recorded no signals.")
        return
    with areas.controls:
        reading = _controls(run, recorded)
    with areas.results.container():
        if reading is None:
            st.info(
                "This run stored no bars for this symbol, so there is nothing to measure signals "
                f"against. {common.missing_bars(run['mode'])}"
            )
            return
        _results(reading)


def _controls(run: pd.Series, recorded: pd.DataFrame) -> _Reading | None:
    """The page's controls; None for a symbol without stored bars."""
    run_id = run["run_id"]
    signal_area = st.container(width="content")
    symbols = recorded["symbol"].unique().tolist()
    symbol = symbols[0]
    if len(symbols) > 1:
        symbol = st.selectbox("Symbol", symbols, key=f"librae_signal_symbol_{run_id}", width=160)
    else:
        ui.field("Symbol", symbol, stacked=True)
    recorded = recorded[recorded["symbol"] == symbol]
    trades = db.query(queries.SIGNAL_TRADES, (run_id, symbol))
    found = choices(
        recorded, long=bool(trades["long"].iloc[0]), short=bool(trades["short"].iloc[0])
    )
    choice = found[0]
    with signal_area:
        if len(found) > 1:
            labels = [each.label for each in found]
            picked = st.segmented_control(
                "Signal",
                labels,
                default=labels[0],
                help=ui.help_tip(*_SIGNAL_HELP),
                key=f"librae_signal_choice_{run_id}_{symbol}",
            )
            choice = found[labels.index(picked or labels[0])]
        else:
            ui.field("Signal", choice.label, stacked=True, explanation=ui.tip(*_SIGNAL_HELP))
    marks = db.query(queries.LATEST_MARKS, (run_id,))
    mark = marks[marks["symbol"] == symbol]
    # Before a run's first bar of a symbol, its mark is that of the run it continues.
    if mark.empty or db.query(queries.FIRST_BAR, (run_id, symbol)).empty:
        return None
    default = queries.look_ahead(trades)
    horizon = int(
        st.number_input(
            "Look ahead",
            min_value=1,
            value=default,
            step=max(1, default // 4),
            help=ui.help_tip(
                "How far after a signal price is followed",
                "Sets both parts of this page",
                "Starts at how long this run typically holds a trade, "
                f"or {queries.DEFAULT_LOOK_AHEAD} bars if it closed none",
            ),
            key=f"librae_signal_ahead_{run_id}_{symbol}",
            width=140,
        )
    )
    calendar_id = mark["calendar_id"].iloc[0]
    duration = queries.horizon_time(horizon, run["timeframe"], calendar_id)
    ui.control_note(
        f"{'bar' if horizon == 1 else 'bars'} ({duration}) from the next bar’s open",
        ui.tip(
            "Price changes count from the open after the signal",
            "It is the earliest price a trade could get",
        ),
    )
    return _Reading(
        run_id=run_id,
        mode=run["mode"],
        timeframe=run["timeframe"],
        symbol=symbol,
        calendar_id=calendar_id,
        session_mode=mark["session_mode"].iloc[0],
        rolled=bool(recorded["rolled"].iloc[0]),
        choice=choice,
        horizon=horizon,
    )


@common.says_when_unread("The signal measurements")
def _results(reading: _Reading) -> None:
    # Read once here: the parts below share it, and a read that takes too long says so once.
    with st.spinner("Reading the signals…"):
        if _fired(reading).empty:
            st.info("None of these signals falls on a bar this run stored and decided on.")
            return
        _newest(reading)
    # Every signal of a long run takes much longer to measure than its newest, so the part that
    # shows only those comes first.
    _one(reading)
    _all(reading)


def _first_bar(reading: _Reading) -> pd.Timestamp:
    return db.query(queries.FIRST_BAR, (reading.run_id, reading.symbol))["ts"].iloc[0]


def _last_bar(reading: _Reading) -> pd.Timestamp:
    marks = db.query(queries.LATEST_MARKS, (reading.run_id,))
    return marks.loc[marks["symbol"] == reading.symbol, "ts"].iloc[0]


def _spans(reading: _Reading) -> tuple[pd.Timestamp | None, pd.DatetimeIndex]:
    """The first bar the run decided on, and the contract changes among its bars."""
    since = db.query(queries.FIRST_DECISION, (reading.run_id,))["ts"].iloc[0]
    changes = queries.contract_changes(
        pd.Series([_first_bar(reading), _last_bar(reading)]),
        reading.calendar_id,
        rolled=reading.rolled,
    )
    return since, changes


def _bars(reading: _Reading) -> pd.DataFrame | None:
    """Every bar the run stored, or None where they are too many to hold."""
    where, most = (reading.run_id, reading.symbol), queries.MOST_BARS
    if reading.read(queries.RUN_SIZE, (*where, most + 1))["bars"].iloc[0] > most:
        return None
    return reading.read(queries.RUN_BARS, where)


def _fired(reading: _Reading) -> pd.DatetimeIndex:
    """The bars the signals were known on, oldest first."""
    since, _ = _spans(reading)
    bars, choice = _bars(reading), reading.choice
    which = (reading.run_id, reading.symbol, choice.signal_type)
    if bars is not None:
        signals = reading.read(queries.RUN_SIGNALS, which)
        return queries.signal_bars(bars, signals, choice.side, since)
    side = (choice.side, choice.side)
    return pd.DatetimeIndex(reading.read(queries.SIGNAL_BARS, (*which, *side, since))["ts"])


def _windows(
    reading: _Reading, at: pd.DatetimeIndex, *, with_volatility: bool = True
) -> queries.Windows:
    """What price did after the bars that start ``at`` these times."""
    _, changes = _spans(reading)
    bars = _bars(reading)
    if bars is not None:
        return queries.measure_windows(bars, at, changes, reading.horizon, reading.timeframe)
    params = queries.signal_window_params(
        reading.run_id,
        reading.symbol,
        at,
        reading.horizon,
        reading.timeframe,
        with_volatility=with_volatility,
    )
    rows = reading.read(queries.SIGNAL_WINDOWS, params)
    return queries.read_windows(rows, changes, reading.horizon)


def _newest(reading: _Reading) -> queries.Windows:
    """The windows of the newest signals, back to at least the last one that has a whole window."""
    fired, count = _fired(reading), _NEWEST
    while True:
        windows = _windows(reading, fired[-count:], with_volatility=False)
        if windows.measured.any() or count >= len(fired):
            return windows
        count *= 4


def _moves(reading: _Reading, periods: tuple[pd.Timestamp, ...] = ()) -> queries.SignalMoves:
    """What followed every signal, against the other bars at their times of day."""
    since, _ = _spans(reading)
    fired, bars, drawn = _fired(reading), _bars(reading), None
    if bars is not None:
        at = queries.bars_at_times_of(
            pd.DatetimeIndex(bars["ts"]), fired, reading.calendar_id, since
        )
    else:
        first = _first_bar(reading) if pd.isna(since) else since
        times, sampled = queries.times_like(fired, reading.calendar_id, first, _last_bar(reading))
        at, drawn = fired.union(times.unique()), times if sampled else None
    return queries.signal_moves(
        _windows(reading, at, with_volatility=drawn is None),
        fired,
        reading.calendar_id,
        reading.horizon,
        periods=periods,
        drawn=drawn,
    )


def _average_bar(reading: _Reading) -> tuple[pd.DataFrame, int]:
    """What price did after the average bar, and one in how many bars it is taken over."""
    since, changes = _spans(reading)
    horizon, bars = reading.horizon, _bars(reading)
    how = (horizon, reading.timeframe)
    if bars is not None:
        return queries.average_bar(bars, since, changes, *how), 1
    every = queries.average_bar_every(_first_bar(reading), _last_bar(reading), reading.timeframe)
    params = queries.average_bar_params(reading.run_id, reading.symbol, since, changes, *how, every)
    rows = reading.read(queries.AVERAGE_BAR, params)
    return queries.read_average_bar(rows, horizon, every), every


def _stamp(ts: pd.Timestamp) -> str:
    return f"{tz.local(ts):%Y-%m-%d %H:%M}"


def _price_texts(prices: list[float]) -> list[str]:
    """Prices of one table, all at the fewest decimals that show them as the price chart does."""
    known = [price for price in prices if math.isfinite(price)]
    smallest = min(map(abs, known), default=0)
    most = 2 if smallest >= 10 else 4 if smallest >= 0.1 else 8
    decimals = next(
        (n for n in range(most) if all(round(p, n) == round(p, most) for p in known)), most
    )
    return [f"{price:,.{decimals}f}" if math.isfinite(price) else _NONE for price in prices]


def _count(bars: int) -> str:
    return "1 bar" if bars == 1 else f"{bars:,} bars"


def _choose_signal(key: str, ts: pd.Timestamp | None) -> None:
    st.session_state[_CHOSEN_KEY] = (key, ts)


def _choose_date(key: str, times: pd.DatetimeIndex) -> None:
    """Show the first signal on the chosen date or after it: the field ends at the last one's."""
    day = pd.Timestamp(st.session_state[_DATE_KEY])
    midnight = day.tz_localize(tz.NAME, ambiguous=True, nonexistent="shift_forward")
    _choose_signal(key, times[int(times.searchsorted(midnight))])


def _pick_signal(key: str, times: pd.DatetimeIndex, at: int) -> None:
    """Which signal is shown, and the ways to another: the ones beside it, or a date's."""

    def beside(label: str, place: int, icon: str, side: Literal["left", "right"]) -> None:
        exists = 0 <= place < len(times)
        st.button(
            label,
            icon=f":material/{icon}:",
            icon_position=side,
            disabled=not exists,
            key=f"librae_signal_{label.lower()}",
            on_click=_choose_signal,
            args=(key, times[place] if exists else None),
        )

    # In a container of their own, so that a narrow page moves them to the next line together.
    with st.container(
        horizontal=True, vertical_alignment="center", width="content", key="librae_signal_pick"
    ):
        beside("Previous", at - 1, "chevron_left", "left")
        ui.control_label(
            "Date",
            ui.tip(
                "Pick a date to see its first signal",
                "If it has none, the next signal after it",
                f"Dates are in {tz.NAME}",
            ),
        )
        first, shown, last = (tz.local(times[place]).date() for place in (0, at, -1))
        st.session_state[_DATE_KEY] = shown
        st.date_input(
            "Date",
            min_value=first,
            max_value=last,
            format="YYYY-MM-DD",
            key=_DATE_KEY,
            on_change=_choose_date,
            args=(key, times),
            label_visibility="collapsed",
            width=150,
        )
        ui.control_note(f"{tz.local(times[at]):%H:%M}, signal {at + 1:,} of {len(times):,}")
        beside("Next", at + 1, "chevron_right", "right")


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
def _one(reading: _Reading) -> None:
    """One signal up close, and the latest ones to choose among."""
    _latest(reading, _price(reading))


@common.says_when_unread("The prices around the signal")
def _price(reading: _Reading) -> pd.Timestamp:
    """The candles around one signal, the reader's or the newest with its whole window; which."""
    times, newest = _fired(reading), _newest(reading)
    measured = np.flatnonzero(newest.measured)
    at = len(times) - (len(newest.rows) - int(measured[-1]) if len(measured) else 1)
    key, ts = st.session_state.get(_CHOSEN_KEY, (None, None))
    if key == reading.key:
        at = max(0, int(times.searchsorted(ts, side="right")) - 1)
    else:
        st.session_state.pop(_CHOSEN_KEY, None)
    with st.container(horizontal=True, vertical_alignment="center", key="librae_signal_one_head"):
        ui.region_header("One signal up close")
        _pick_signal(reading.key, times, at)
    opens_on = f"the latest one with all {_count(reading.horizon)} after it"
    st.html(
        '<p class="signal-note">What price did before and after a single signal, to check that '
        "signals appear where you expect. "
        f"Opens on {opens_on if len(measured) else 'the latest one'}. "
        "One example cannot show whether signals work.</p>"
    )
    signal, (before, later) = times[at], queries.bars_around(reading.horizon)
    bars = _bars(reading)
    if bars is not None:
        bars = queries.around(bars, signal, before, later)
    else:
        where = (reading.run_id, reading.symbol, signal)
        bars = reading.read(queries.BARS_AROUND, (*where, before, *where, later))
    after = bars.loc[bars["ts"] > signal, "ts"].reset_index(drop=True)
    window = None
    if len(after):
        ahead = min(reading.horizon, len(after) - 1)
        whole = _count(reading.horizon)
        text = whole if ahead == reading.horizon else f"{ahead:,} of {whole}"
        window = (after[0], after[ahead], f"{text} after the signal")
    candles, resolution = queries.signal_candles(bars, reading.timeframe)
    charts.show(
        charts.price_around_signal(
            candles,
            signal,
            f"{reading.choice.signal_type.title()} signal",
            sells=reading.choice.sells,
            window=window,
            closures=[
                (opened, _closure(closed, opened))
                for closed, opened in queries.market_closures(
                    bars["ts"], reading.timeframe, reading.calendar_id, reading.session_mode
                )
            ],
        ),
        key=f"signal_price_{reading.key}",
    )
    if resolution != reading.timeframe:
        size = queries.horizon_time(1, resolution, ALWAYS_OPEN_CALENDAR)
        st.caption(f"Each candle covers {size}.")
    return signal


def _closure(closed: pd.Timestamp, opened: pd.Timestamp) -> str:
    """When the market was closed, naming the days where it was for a day or longer."""
    form = "%H:%M" if opened - closed < pd.Timedelta(days=1) else "%a %H:%M"
    return f"Market closed {tz.local(closed):{form}}–{tz.local(opened):{form}}"


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
@common.says_when_unread("The averages after a signal")
def _all(reading: _Reading) -> None:
    """Every signal on average, against the average bar and the same time of day."""
    head = st.container(horizontal=True, vertical_alignment="center", key="librae_signal_all_head")
    with head:
        ui.region_header("All signals on average")
    with st.spinner("Measuring the signals…"):
        moves = _moves(reading)
    with st.spinner("Measuring the average bar…"):
        average, every = _average_bar(reading)
    summary = queries.signal_summary(moves)
    chosen = summary.iloc[-1]
    few = chosen["windows"] < queries.FEW_SIGNALS
    starts = [] if few else queries.signal_groups(moves)
    view = _BY_TIME
    if starts:
        with head:
            ui.control_label(
                "Show by",
                ui.tip(
                    "Two ways to look at the same signals",
                    f"{_BY_TIME}: whether a difference builds up or fades",
                    f"{_BY_DATE}: whether it is there all along or only in some periods",
                ),
            )
            view = (
                st.segmented_control(
                    "Show by",
                    [_BY_TIME, _BY_DATE],
                    default=_BY_TIME,
                    key="librae_signal_view",
                    label_visibility="collapsed",
                )
                or _BY_TIME
            )
    by_date = view == _BY_DATE
    split = (
        f" Split by date into {len(starts)} equal groups, oldest first, each measured over "
        f"{_count(reading.horizon)}."
        if by_date
        else ""
    )
    st.html(f'<p class="signal-note">{_coverage(reading, moves, every)}{split}</p>')
    if few:
        ui.few_note("Too few to judge:", _too_few(reading, moves, int(chosen["windows"])))
    groups = queries.signal_group_summary(_moves(reading, tuple(starts[1:]))) if by_date else None
    key = f"signal_{reading.key}_{reading.horizon}"
    direction, volatility = st.container(key="librae_signal_answers").columns(2)
    with direction:
        _direction(reading, summary, average, every, few, groups, key)
    with volatility:
        _volatility(reading, moves, summary, few, groups, key)


def _coverage(reading: _Reading, moves: queries.SignalMoves, every: int) -> str:
    """What the averages cover: how many of the signals, from when to when, against what."""
    recorded = db.query(queries.SIGNAL_SYMBOLS, (reading.run_id,))
    row = recorded[
        (recorded["symbol"] == reading.symbol)
        & (recorded["signal_type"] == reading.choice.signal_type)
    ].iloc[0]
    total = int(
        {1: row["positive"], -1: row["negative"]}.get(
            reading.choice.side, row["positive"] + row["negative"]
        )
    )
    times = moves.signals.loc[moves.measured, "ts"]
    parts = []
    if len(times):
        count = f"all {total:,}" if len(times) == total else f"{len(times):,} of {total:,}"
        first, last = (f"{tz.local(ts):%Y-%m-%d}" for ts in (times.iloc[0], times.iloc[-1]))
        parts.append(f"Measured on {count} signals, {first} to {last}.")
    crossing = int((moves.signals["crosses"] & ~moves.measured).sum())
    if crossing:
        parts.append(
            f"{crossing:,} left out: a futures contract change falls within their "
            f"{_count(reading.horizon)}."
        )
    counted = "every bar" if every == 1 else f"one in every {every} bars"
    parts.append(f"Average bar: {counted} in this run, with or without a signal.")
    if reading.choice.mixed:
        parts.append("Long and short signals are mixed here.")
    if reading.choice.sells:
        parts.append("For a sell signal, a fall afterwards is what you want.")
    return " ".join(parts)


def _too_few(reading: _Reading, moves: queries.SignalMoves, windows: int) -> str:
    """Why the signals cannot be judged yet, by whichever count falls short."""
    need = f"at least {queries.FEW_SIGNALS} needed."
    total, measured = len(moves.signals), int(moves.measured.sum())
    if total < queries.FEW_SIGNALS:
        so_far = "" if reading.mode == "backtest" else " so far"
        return f"{total} {'signal' if total == 1 else 'signals'}{so_far}, {need}"
    ahead = _count(reading.horizon)
    if measured < queries.FEW_SIGNALS:
        # Those left out for a contract change are counted, with the reason, in the line above.
        if (moves.signals["crosses"] & ~moves.measured).any():
            return f"{measured} of {total:,} signals can be measured over {ahead}, {need}"
        return f"{measured} of {total:,} signals have {ahead} after them, {need}"
    return f"only {windows} of {measured:,} signals are more than {ahead} apart, {need}"


def _decimals(error: float) -> int:
    """Decimals of a percentage that show its error to two digits, from two to four."""
    if not error > 0:
        return 3
    return min(4, max(2, 1 - math.floor(math.log10(100 * error))))


def _percent(value: float, decimals: int, *, signed: bool = True) -> str:
    if not math.isfinite(value):
        return _NONE
    text = f"{value:{'+' if signed else ''}.{decimals}%}"
    return text.lstrip("+-") if float(text.rstrip("%")) == 0 else text.replace("-", "−")


def _times(value: float, error: float) -> str:
    return f"{value:.{_times_decimals(error)}f}×" if math.isfinite(value) else _NONE


def _times_decimals(error: float) -> int:
    return 3 if error < 0.005 else 2


_SHADED = "Shaded: where the true average could plausibly be."
_INTERVALS = "Vertical lines: where the true figure could plausibly be."
_FEW_CHART = f"The chart appears after {queries.FEW_SIGNALS} signals."


def _reach(reading: _Reading, groups: pd.DataFrame | None) -> str:
    """What a chart's result line is about: by date, not one of the groups drawn."""
    return f"{'At' if groups is None else 'All signals at'} {_count(reading.horizon)}"


def _panel_head(title: str, result: str, note: str = "") -> None:
    """What the chart shows and, under it, what the signals say at the chosen length, if they do.

    In one element, as the panels' heads, charts, notes and tables line up side by side.
    """
    ui.section_header(title, note, level=3, under=result)


def _panel_note(text: str) -> None:
    st.html(f'<p class="signal-note small">{text}</p>')


def _no_chart(why: str) -> None:
    st.html(f'<div class="signal-no-chart">{why}</div>')


def _date_table(
    name: str,
    explanation: str,
    groups: pd.DataFrame,
    figures: list[ui.Figure],
    signals: float,
    whole: str | ui.Figure,
) -> None:
    """Each group's dates, how many signals it measured and its figure, then those of all signals,
    which the panel's result is about."""
    rows: list[list[str | ui.Figure]] = [
        [
            f"{tz.local(group.first):%Y-%m-%d} to {tz.local(group.last):%Y-%m-%d}",
            f"{group.signals:,.0f}",
            figure,
        ]
        for group, figure in zip(groups.itertuples(), figures, strict=True)
    ]
    rows.append(["All signals", f"{signals:,.0f}", whole])
    ui.figure_table(
        [_BY_DATE, "Signals", name],
        rows,
        answer=2,
        chosen=len(rows) - 1,
        hints={name: explanation},
    )


def _direction(
    reading: _Reading,
    summary: pd.DataFrame,
    average: pd.DataFrame,
    every: int,
    few: bool,
    groups: pd.DataFrame | None,
    key: str,
) -> None:
    chosen, usual = summary.iloc[-1], average.iloc[-1]
    # With a signal on every bar, the average bar is the signals themselves.
    alone = usual["bars"] * every <= chosen["signals"]
    # An average bar taken over some of the bars is off by a little too.
    off = np.interp(summary.index, average.index, average["error"])
    summary = summary.assign(change_error=np.hypot(summary["change_error"], off))
    error = summary["change_error"].iloc[-1]
    difference = chosen["change"] - usual["change"]
    decimals = _decimals(math.nan if few else error)
    if few:
        result = ""
    elif alone:
        result = "Every bar of this run has a signal, so there is no other bar to compare with."
    else:
        found = (
            " vs average bar, no clear difference"
            if abs(difference) <= error
            else f", {'higher' if difference > 0 else 'lower'} than after the average bar"
        )
        result = (
            f"{_reach(reading, groups)}: {_percent(difference, decimals)} "
            f"± {_percent(error, decimals, signed=False)}{found}"
        )
    _panel_head(
        "Average price change after a signal"
        if groups is None
        else "Price change vs average bar, by signal date",
        result,
    )
    if few:
        _no_chart(_FEW_CHART)
        _panel_note("")
    elif groups is not None:
        groups = groups.assign(
            change=groups["change"] - usual["change"],
            change_error=np.hypot(groups["change_error"], usual["error"]),
        )
        st.plotly_chart(
            charts.signal_groups(
                list(groups["first"]),
                groups["change"],
                groups["change_error"],
                reference=0.0,
                reference_name="No difference",
                percent=True,
                decimals=decimals,
            ),
            key=f"{key}_direction_groups",
            theme=None,
        )
        _panel_note(f"Compared with the average bar of the whole run. {_INTERVALS}")
    else:
        st.plotly_chart(
            charts.signal_path(
                list(summary.index),
                summary["change"],
                summary["change_error"],
                average["change"].iloc[: 0 if alone else None],
                usual_name="Average bar",
                decimals=decimals,
            ),
            key=f"{key}_direction",
            theme=None,
        )
        rises, usually = f"{chosen['rises']:.0%}", f"{usual['rises']:.0%}"
        others = "" if alone else f", against {usually} of all bars"
        _panel_note(f"{_SHADED} {rises} of signals were followed by a rise{others}.")

    def apart(value: float, off: float) -> ui.Figure:
        return ui.Figure(_percent(value, decimals), f"± {_percent(off, decimals, signed=False)}")

    name = "Difference"
    explanation = ui.tip(
        "With signal minus average bar",
        "±: the true difference could be this much higher or lower",
        "Clear only where it is larger than its ±",
    )
    if groups is not None:
        figures = list(map(apart, groups["change"], groups["change_error"]))
        whole = _NONE if alone else apart(difference, error)
        _date_table(name, explanation, groups, figures, chosen["signals"], whole)
        return
    ui.figure_table(
        ["Bars later", "With signal", "Average bar", name],
        [
            [
                _count(n),
                _percent(summary["change"][n], decimals),
                _NONE if alone else _percent(average["change"][n], decimals),
                _NONE
                if few or alone
                else apart(summary["change"][n] - average["change"][n], summary["change_error"][n]),
            ]
            for n in average.index
        ],
        answer=3,
        chosen=len(average) - 1,
        hints={name: explanation},
    )


def _volatility(
    reading: _Reading,
    moves: queries.SignalMoves,
    summary: pd.DataFrame,
    few: bool,
    groups: pd.DataFrame | None,
    key: str,
) -> None:
    chosen = summary.iloc[-1]
    alone = moves.others[-1] == 0
    error = chosen["times_error"]
    lonely = "Every bar at this time of day has a signal, so there is no other to compare with."
    if few:
        result = ""
    elif alone:
        result = lonely
    else:
        found = (
            " vs usual, no clear difference"
            if abs(chosen["times"] - 1) <= error
            else f", {'more' if chosen['times'] > 1 else 'less'} than usual"
        )
        result = (
            f"{_reach(reading, groups)}: {_times(chosen['times'], error)} "
            f"± {error:.{_times_decimals(error)}f}{found}"
        )
    lengths = queries.signal_lengths(reading.horizon)
    # Two decimals, or a third where the first length moves less than they can tell apart.
    decimals = 3 if summary["range"].iloc[0] < 0.001 else 2
    about = ""
    _panel_head(
        "Average price range after a signal"
        if groups is None
        else "Price range vs usual, by signal date",
        result,
        "Highest − lowest",
    )
    if few:
        _no_chart(_FEW_CHART)
        _panel_note(about)
    elif groups is not None and (alone or moves.sampled):
        _no_chart(
            "Nothing to split by date."
            if alone
            else "Not split by date for this run: what is usual comes from a random sample of its "
            f"bars, too few for {len(groups)} groups."
        )
        _panel_note(about)
        groups = groups.head(0)
    elif groups is not None:
        st.plotly_chart(
            charts.signal_groups(
                list(groups["first"]),
                groups["times"],
                groups["times_error"],
                reference=1.0,
                reference_name="Usual",
                percent=False,
                decimals=_times_decimals(error),
            ),
            key=f"{key}_volatility_groups",
            theme=None,
        )
        _panel_note("Each group is compared with the same time of day in its own period.")
    else:
        st.plotly_chart(
            charts.signal_path(
                list(summary.index),
                summary["range"],
                summary["times_error"] * summary["usual"],
                summary["usual"].iloc[: 0 if alone else None],
                usual_name="Same time",
                decimals=decimals,
                from_zero=True,
            ),
            key=f"{key}_volatility",
            theme=None,
        )
        similar = queries.similar_times(moves)
        if not alone and math.isfinite(similar):
            about = (
                "Compared only with times that were already this volatile: "
                f"{_times(similar, error)}."
            )
        elif not alone and moves.sampled:
            about = "The usual range is from a random sample of the bars at these times of day."
        _panel_note(about)

    def ratio(value: float, off: float) -> ui.Figure:
        return ui.Figure(_times(value, error), f"± {off:.{_times_decimals(error)}f}")

    name, usually = "Times usual", "Same time, any day"
    explanation = ui.tip(
        "With signal divided by same time, any day",
        "1.20× is 20% more movement than usual",
        "Clear only where it is further than its ± from 1.00×",
    )
    if groups is not None:
        figures = list(map(ratio, groups["times"], groups["times_error"]))
        whole = _NONE if alone else ratio(chosen["times"], error)
        _date_table(name, explanation, groups, figures, chosen["signals"], whole)
        return
    ui.figure_table(
        ["Bars later", "With signal", usually, name],
        [
            [
                _count(n),
                _percent(summary["range"][n], decimals, signed=False),
                _NONE if alone else _percent(summary["usual"][n], decimals, signed=False),
                _NONE if few or alone else ratio(summary["times"][n], summary["times_error"][n]),
            ]
            for n in lengths
        ],
        answer=3,
        chosen=len(lengths) - 1,
        hints={
            usually: ui.tip(
                "Average movement from the same time of day",
                "Some hours always move more, so each is compared with itself",
                "Every bar at that time counts, with or without a signal",
            ),
            name: explanation,
        },
    )


@common.says_when_unread("The latest signals")
def _latest(reading: _Reading, shown: pd.Timestamp | None) -> None:
    """What became of the last few signals, with the one ``shown`` in the chart marked."""
    windows = _newest(reading)
    running = reading.mode != "backtest"
    rows = []
    newest = windows.rows.iloc[: -_LATEST_ROWS - 1 : -1]
    prices = [*newest["start_price"], *newest["end_price"]]
    texts = _price_texts(prices)
    for row, (at, signal) in enumerate(newest.iterrows()):
        whole, crosses = bool(windows.measured[at]), signal["crosses"]
        if whole or (running and not crosses and pd.notna(signal["start_price"])):
            change = signal["end_price"] / signal["start_price"] - 1
            price = ui.Figure(texts[len(newest) + row], "" if whole else "so far")
            moved = _percent(change, 2)  # without a sign where it reads as zero
            figures = [
                price,
                ui.Figure(moved, tone={"+": "gain", "−": "loss"}.get(moved[0], "")),
                _percent(signal["end_range"], 2, signed=False),
            ]
        else:
            why = (
                "Contract changed first"
                if crosses
                else "Waiting for the next bar"
                if running
                else "Run ended first"
            )
            figures = [why, _NONE, _NONE]
        age = ""
        if running and row == 0:
            age = f"{queries.format_age(common.now() - signal['ts'])} ago"
        rows.append(
            [
                ui.Figure(_stamp(signal["ts"]), age),
                texts[row],
                *figures,
            ]
        )
    ui.section_header("Latest signals", level=3)
    ui.figure_table(
        [
            "Signal",
            "Next bar’s open",
            f"Price {_count(reading.horizon)} later",
            "Change",
            "Highest − lowest",
        ],
        rows,
        answer=3,
        chosen=next((row for row, ts in enumerate(newest["ts"]) if ts == shown), None),
    )
