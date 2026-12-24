"""A run's signals against the bars it stored: what price did after them, and after the average bar."""

from __future__ import annotations

import functools
import math
import time
from collections.abc import Callable
from concurrent.futures import Future, wait
from dataclasses import dataclass, field
from typing import Literal

import numpy as np
import pandas as pd
import streamlit as st

from librae.console import charts, common, db, queries, tz, ui
from librae.core.trading_calendar import ALWAYS_OPEN_CALENDAR
from librae.core.utils import interval_to_timedelta

_BY_TIME, _BY_DATE = "Time after signal", "Signal date"
# The signal the reader chose to look at, with the ``_Reading.key`` it was chosen among. It is
# forgotten once another strategy or signal is shown, so each opens on its newest.
_CHOSEN_KEY = "librae_signal_chosen"
_DATE_KEY = "librae_signal_date"
# How many times the reader went to a signal, and the chart shown with the signal it opened around.
_JUMPS_KEY = "librae_signal_jumps"
_OPENED_KEY = "librae_signal_opened"
# What the reader's page holds of the run it shows; see ``_Held``.
_HELD_KEY = common.SIGNAL_HELD_KEY
# Set when the page draws again only to show what it has measured.
_MEASURED_KEY = "librae_signal_measured"
# The ``_Reading.key`` the page last drew, and the page of the list of signals it shows.
_DRAWN_KEY = "librae_signal_reading"
_PAGE_KEY = "librae_signal_page"
# How long, in seconds, a page waits for a measurement before it draws without it, and how often
# it then looks for it.
PATIENCE = 0.3
_LOOKS_EVERY = 0.5
# How old, in seconds, what a live run's page holds can be when a part of it draws again. Less
# than the time between two refreshes, so that each one reads anew.
_STALE_SECONDS = common.HISTORY_REFRESH_SECONDS / 2
_SIGNALS, _AVERAGES = "Signals", "Averages"
# The rows of a page of the list of signals, and its height, for eight of them and the header.
LIST_ROWS = 5_000
_LIST_HEIGHT = 9 * 35 + 2
# How many of the newest signals are measured first, for the parts of the page that show one.
_NEWEST = 50
# How many blocks of candles are held of a resolution, the farthest from the view going first.
_MOST_BLOCKS = 24
_NONE = "–"
_SIGNAL_HELP = (
    "A bar where the strategy’s rule to trade fired",
    "Entry: to open a position",
    "Exit: to close one",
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


class _Held:
    """What a reader's page has read and worked out of the run it shows.

    Kept with the reader's session, so that drawing again for a drag or a click asks the
    database for nothing it has given before. A live run's is let go when the page refreshes.
    """

    def __init__(self, run_id: str, mode: str) -> None:
        self.run_id = run_id
        self.mode = mode
        self._found: dict[object, object] = {}
        self._since = time.monotonic()

    def get[T](self, key: object, work: Callable[[], T]) -> T:
        found = self._found
        if key not in found:
            found[key] = work()
        return found[key]

    def read(self, sql: str, params: tuple) -> pd.DataFrame:
        return (db.backtest_query if self.mode == "backtest" else db.query)(sql, params)

    def let_go(self, *keys: object) -> None:
        for key in keys:
            self._found.pop(key, None)

    def renew(self, after: float) -> None:
        """Let everything go once it is this many seconds old, unless it can never change."""
        if self.mode != "backtest" and time.monotonic() - self._since >= after:
            self.drop()

    def drop(self) -> None:
        for each in self._found.values():
            if isinstance(each, Future):
                each.cancel()  # one that waits its turn measures what nobody looks at any more
        self._found, self._since = {}, time.monotonic()

    def recorded(self) -> pd.DataFrame:
        """The signals the run recorded, and what the page needs to know of each symbol."""
        params = queries.signal_symbols_params(self.run_id)
        return self.get("recorded", lambda: self.read(queries.SIGNAL_SYMBOLS, params))


def _held(run_id: str, mode: str) -> _Held:
    """The reader's own hold on the run shown, another run's being dropped."""
    held = st.session_state.get(_HELD_KEY)
    if held is None or held.run_id != run_id:
        if held is not None:
            held.drop()
        held = st.session_state[_HELD_KEY] = _Held(run_id, mode)
    if not st.session_state.pop(_MEASURED_KEY, False):
        held.renew(db.CACHE_SECONDS)
    return held


@dataclass(frozen=True)
class _Reading:
    """What the reader asked for of a run."""

    held: _Held = field(compare=False)
    run_id: str
    mode: str
    timeframe: str
    symbol: str
    choice: Choice
    horizon: int

    @property
    def key(self) -> str:
        """Which signals these are, whatever is measured of them."""
        return f"{self.run_id}_{self.symbol}_{self.choice.signal_type}_{self.choice.side}"

    @property
    def facts(self) -> pd.Series:
        """What the run recorded of this symbol and type of signal."""
        rows = self.held.recorded()
        chosen = (rows["symbol"] == self.symbol) & (rows["signal_type"] == self.choice.signal_type)
        return rows[chosen].iloc[0]

    @property
    def read(self) -> Callable[[str, tuple], pd.DataFrame]:
        return self.held.read


def _keeps(what: Callable[[_Reading], object]) -> Callable:
    """Keep what a function gives for a reading with the page's hold on the run.

    ``what`` names the part of the reading it depends on, besides its other arguments.
    """

    def decorate[T](work: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(work)
        def kept(reading: _Reading, *args: object, **kwargs: object) -> T:
            key = (work.__name__, what(reading), args, *kwargs.items())
            return reading.held.get(key, lambda: work(reading, *args, **kwargs))

        return kept

    return decorate


def _of_symbol(reading: _Reading) -> str:
    return reading.symbol


def _of_signals(reading: _Reading) -> str:
    return reading.key


def _of_windows(reading: _Reading) -> tuple[str, int]:
    return reading.key, reading.horizon


def _done(*pending: Future) -> bool:
    """Whether these are measured, after a moment to finish."""
    return not wait(pending, timeout=PATIENCE).not_done


@st.fragment(run_every=_LOOKS_EVERY)
def _look_again(pending: list[Future]) -> None:
    """Draw the page again once these are measured. Until then it answers its reader."""
    if all(each.done() for each in pending):
        st.session_state[_MEASURED_KEY] = True
        st.rerun()


def render(selected: common.Selection) -> None:
    run = selected.run
    held = _held(run["run_id"], run["mode"])
    if held.recorded().empty:
        st.info("This run recorded no signals.")
        return
    with st.container(horizontal=True, vertical_alignment="bottom", key="librae_signal_controls"):
        reading = _controls(run, held)
    if reading is None:
        st.info(
            "This run stored no bars for this symbol, so there is nothing to measure signals "
            f"against. {common.missing_bars(run['mode'])}"
        )
        return
    # Streamlit leaves what a page drew last in place until something is drawn over it, so the
    # figures of the last signal would stand under this one's name while it is read.
    drawn = st.session_state.get(_DRAWN_KEY)
    st.session_state[_DRAWN_KEY] = reading.key
    results = st.container() if drawn == reading.key else st.empty().container()
    with results:
        _results(reading)


def _controls(run: pd.Series, held: _Held) -> _Reading | None:
    """The page's controls; None for a symbol without stored bars."""
    run_id, recorded = run["run_id"], held.recorded()
    signal_area = st.container(width="content")
    symbols = recorded["symbol"].unique().tolist()
    symbol = symbols[0]
    if len(symbols) > 1:
        symbol = st.selectbox("Symbol", symbols, key=f"librae_signal_symbol_{run_id}", width=160)
    else:
        ui.field("Symbol", symbol, stacked=True)
    recorded = recorded[recorded["symbol"] == symbol]
    facts = recorded.iloc[0]
    found = choices(recorded, long=bool(facts["long"]), short=bool(facts["short"]))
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
    if pd.isna(facts["first_bar"]):
        return None
    default = queries.bars_after(facts["median_held"])
    horizon = int(
        st.number_input(
            "Bars after signal",
            min_value=1,
            value=default,
            step=max(1, default // 4),
            help=ui.help_tip(
                "How many bars after a signal price is followed for",
                "Counted from the open of the next bar, the earliest price a trade could get",
                "Applies to everything on this page",
            ),
            key=f"librae_signal_after_{run_id}_{symbol}",
            width=140,
        )
    )
    duration = queries.horizon_time(horizon, run["timeframe"], facts["calendar_id"])
    source = ""
    if horizon == default:
        source = (
            f" · {default}-bar default: this run has closed no trades"
            if pd.isna(facts["median_held"])
            else " · typical holding time of this run’s trades"
        )
    ui.control_note(f"= {duration}{source}")
    return _Reading(
        held=held,
        run_id=run_id,
        mode=run["mode"],
        timeframe=run["timeframe"],
        symbol=symbol,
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
        # A long run's chart most often opens on its last signal, so its candles are read with
        # what says so.
        last = _fired(reading)[-1]
        db.read_ahead(lambda: _newest(reading), lambda: _opening(reading, last))
        _newest(reading)
    common.keep_valid(common.SIGNAL_SECTION_KEY, [_SIGNALS, _AVERAGES])
    section = st.radio(
        "Signal Sections",
        [_SIGNALS, _AVERAGES],
        key=common.SIGNAL_SECTION_KEY,
        horizontal=True,
        label_visibility="collapsed",
    )
    if section == _SIGNALS:
        _one(reading)
    else:
        _all(reading)


def _spans(reading: _Reading) -> tuple[pd.Timestamp | None, pd.DatetimeIndex]:
    """The first bar the run decided on, and the contract changes among its bars."""
    facts = reading.facts
    changes = queries.contract_changes(
        pd.Series([facts["first_bar"], facts["last_bar"]]),
        facts["calendar_id"],
        rolled=bool(facts["rolled"]),
    )
    return facts["since"], changes


@_keeps(_of_symbol)
def _bars(reading: _Reading) -> pd.DataFrame | None:
    """Every bar the run stored, or None where they are too many to hold."""
    if reading.facts["bars"] > queries.MOST_BARS:
        return None
    return reading.read(queries.RUN_BARS, (reading.run_id, reading.symbol))


@_keeps(_of_signals)
def _fired(reading: _Reading) -> pd.DatetimeIndex:
    """The bars the signals were known on, oldest first."""
    since, _ = _spans(reading)
    choice = reading.choice
    which = (reading.run_id, reading.symbol, choice.signal_type)
    if reading.facts["bars"] <= queries.MOST_BARS:
        recorded = (queries.RUN_SIGNALS, which)
        db.at_once(lambda: _bars(reading), lambda: reading.read(*recorded))
        return queries.signal_bars(_bars(reading), reading.read(*recorded), choice.side, since)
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


@_keeps(_of_windows)
def _newest(reading: _Reading) -> queries.Windows:
    """The windows of the newest signals, back to at least the last one that has a whole window."""
    fired, count = _fired(reading), _NEWEST
    while True:
        windows = _windows(reading, fired[-count:], with_volatility=False)
        if windows.measured.any() or count >= len(fired):
            return windows
        count *= 4


@_keeps(_of_windows)
def _compared(reading: _Reading) -> tuple[queries.Windows, pd.DatetimeIndex | None]:
    """The windows of every signal and of other bars at their times of day, which are all of
    those bars or, for a long run, may be a sample: its draws."""
    facts, (since, _) = reading.facts, _spans(reading)
    calendar_id = facts["calendar_id"]
    fired, bars = _fired(reading), _bars(reading)
    if bars is not None:
        at = queries.bars_at_times_of(pd.DatetimeIndex(bars["ts"]), fired, calendar_id, since)
        return _windows(reading, at), None
    first = facts["first_bar"] if pd.isna(since) else since
    times, sampled = queries.times_like(fired, calendar_id, first, facts["last_bar"])
    windows = _windows(reading, fired.union(times.unique()), with_volatility=not sampled)
    return windows, times if sampled else None


@_keeps(_of_windows)
def _moves(reading: _Reading, periods: tuple[pd.Timestamp, ...] = ()) -> queries.SignalMoves:
    """What followed every signal, against the other bars at their times of day."""
    windows, drawn = _compared(reading)
    return queries.signal_moves(
        windows,
        _fired(reading),
        reading.facts["calendar_id"],
        reading.horizon,
        periods=periods,
        drawn=drawn,
    )


@_keeps(_of_windows)
def _average_bar(reading: _Reading) -> tuple[pd.DataFrame, int]:
    """What price did after the average bar, and one in how many bars it is taken over."""
    since, changes = _spans(reading)
    horizon, bars = reading.horizon, _bars(reading)
    how = (horizon, reading.timeframe)
    if bars is not None:
        return queries.average_bar(bars, since, changes, *how), 1
    facts = reading.facts
    every = queries.average_bar_every(facts["first_bar"], facts["last_bar"], reading.timeframe)
    params = queries.average_bar_params(reading.run_id, reading.symbol, since, changes, *how, every)
    rows = reading.read(queries.AVERAGE_BAR, params)
    return queries.read_average_bar(rows, horizon, every), every


def _stamp(ts: pd.Timestamp) -> str:
    return f"{tz.local(ts):%Y-%m-%d %H:%M}"


def _price_decimals(prices: pd.Series) -> int:
    """The fewest decimals that show every price of a table as the price chart does."""
    known = prices.dropna().astype(float)
    smallest = known.abs().min() if len(known) else 0
    most = 2 if smallest >= 10 else 4 if smallest >= 0.1 else 8
    exact = known.round(most)
    return next((n for n in range(most) if (known.round(n) == exact).all()), most)


def _count(bars: int) -> str:
    return "1 bar" if bars == 1 else f"{bars:,} bars"


def _choose_signal(key: str, ts: pd.Timestamp | None) -> None:
    """Choose a signal and take the chart to it."""
    st.session_state[_CHOSEN_KEY] = (key, ts)
    st.session_state[_JUMPS_KEY] = st.session_state.get(_JUMPS_KEY, 0) + 1


def _choose_date(key: str, times: pd.DatetimeIndex) -> None:
    """Show the first signal on the chosen date or after it: the field ends at the last one's."""
    day = pd.Timestamp(st.session_state[_DATE_KEY])
    midnight = day.tz_localize(tz.NAME, ambiguous=True, nonexistent="shift_forward")
    _choose_signal(key, times[int(times.searchsorted(midnight))])


def _pick_signal(key: str, times: pd.DatetimeIndex, at: int, opens_on: str) -> None:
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

    with st.container(horizontal=True, vertical_alignment="center", key="librae_signal_pick"):
        beside("Previous", at - 1, "chevron_left", "left")
        ui.control_label(
            "Date",
            ui.tip(
                "Pick a date to see its first signal",
                "If it has none, the next signal after it",
                f"The chart opens on {opens_on}",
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
    """Price with the signals on it, and what became of each."""
    reading.held.renew(_STALE_SECONDS)
    _list(reading, _price(reading))


@common.says_when_unread("The prices around the signals")
def _price(reading: _Reading) -> pd.Timestamp:
    """The candles the reader dragged to, or those around one signal; which signal is chosen."""
    times, newest = _fired(reading), _newest(reading)
    measured = np.flatnonzero(newest.measured)
    # A jump, or another number of bars after a signal, is another chart, which opens around its
    # signal. Until then it stays where the reader left it, whatever a refresh adds.
    chart = f"signal_price_{reading.key}_{reading.horizon}_{st.session_state.get(_JUMPS_KEY, 0)}"
    request = st.session_state.get(chart)
    picked = charts.picked_signal(request)
    if picked is not None:
        st.session_state[_CHOSEN_KEY] = (reading.key, picked)
    key, ts = st.session_state.get(_CHOSEN_KEY, (None, None))
    opened, around = st.session_state.get(_OPENED_KEY, (None, None))
    if key != reading.key:
        st.session_state.pop(_CHOSEN_KEY, None)
        ts = around if opened == chart else None
    if ts is not None:
        at = max(0, int(times.searchsorted(ts, side="right")) - 1)
    else:
        at = len(times) - (len(newest.rows) - int(measured[-1]) if len(measured) else 1)
    signal = times[at]
    if opened != chart:
        around = signal
        st.session_state[_OPENED_KEY] = (chart, around)
    opens_on = (
        f"the latest with {_count(reading.horizon)} after it" if len(measured) else "the latest"
    )
    _pick_signal(reading.key, times, at, opens_on)
    candles, resolution, view = _candles(reading, around, request)
    step = interval_to_timedelta(resolution)
    drawn = (candles["ts"].iloc[0], candles["ts"].iloc[-1] + step)
    shown = times[slice(*times.searchsorted(drawn))]
    choice = reading.choice
    spec = charts.price_and_signals(
        candles,
        shown,
        signal,
        f"{choice.signal_type.title()} signal",
        points=None if choice.mixed else "down" if choice.sells else "up",
        window=_window(reading, signal, drawn),
        breaks=_breaks(reading, candles["ts"], resolution),
    )
    bounds = (reading.facts["first_bar"], reading.facts["last_bar"])
    spec = charts.zoomable(
        spec,
        resolution,
        tuple(queries.bucket_start(ts, resolution) for ts in bounds),
        finer_below=queries.candles_below(reading.timeframe, resolution),
        request=request,
        opens=tuple(queries.bucket_start(ts, resolution) for ts in view),
        longest=queries.MAX_SOURCE_BARS * interval_to_timedelta(reading.timeframe),
    )
    # Its height is held while a jump puts another chart in place, so the page does not move.
    with st.container(key="librae_signal_chart"):
        charts.show(spec, key=chart)
    hints = []
    if resolution != reading.timeframe:
        size = queries.horizon_time(1, resolution, ALWAYS_OPEN_CALENDAR)
        hints.append(f"Each candle covers {size}.")
    hints.append("Drag to pan, scroll to zoom: a closer view loads finer bars.")
    if len(spec["markers"]) < len(shown):
        hints.append("Some marks stand for several signals: zoom in to tell them apart.")
    hints.append("Click a mark, or a row below, to choose its signal.")
    st.caption(" ".join(hints))
    return signal


@_keeps(_of_windows)
def _around(reading: _Reading, ts: pd.Timestamp) -> pd.Series:
    """When the bars around a signal start: those its chart opens on, and all it is measured over."""
    before, later = queries.bars_around(reading.horizon)
    bars = _bars(reading)
    if bars is None:
        where = (reading.run_id, reading.symbol, ts)
        bars = reading.read(queries.BARS_AROUND, (*where, before, *where, later))
    return queries.around(bars, ts, before, later)["ts"]


def _opening(reading: _Reading, ts: pd.Timestamp) -> None:
    """Read what the chart around a signal opens on. Its candles are read for about where the
    bars around it are, which a closure can stretch: ``_candles`` then reads the few missing."""
    step, (before, later) = (
        interval_to_timedelta(reading.timeframe),
        queries.bars_around(reading.horizon),
    )
    length = (before + later) * step
    resolution = queries.candle_resolution(reading.timeframe, length, queries.SIGNAL_CANDLES)
    view = (ts - before * step, ts + later * step)
    db.at_once(
        lambda: _around(reading, ts), lambda: _candles_from(reading, resolution, view, length)
    )


def _candles(
    reading: _Reading, around: pd.Timestamp, request: object
) -> tuple[pd.DataFrame, str, tuple[pd.Timestamp, pd.Timestamp]]:
    """The candles for the view asked for, or for the one that opens around a signal, with more
    on either side; their resolution; the view."""
    timeframe, step = reading.timeframe, interval_to_timedelta(reading.timeframe)
    view, length = charts.requested_view(request), charts.requested_length(request)
    if view is None or length is None:
        _opening(reading, around)
        opening = _around(reading, around)
        view = (opening.iloc[0], opening.iloc[-1])
        length, most = len(opening) * step, queries.SIGNAL_CANDLES
    else:
        length, most = min(length, view[1] - view[0] + step), queries.VIEW_CANDLES
    resolution = queries.candle_resolution(timeframe, length, most)
    return _candles_from(reading, resolution, view, length), resolution, view


@_keeps(_of_symbol)
def _run_candles(reading: _Reading, resolution: str) -> pd.DataFrame:
    """A run's candles where all of its bars are held."""
    return queries.candles(_bars(reading), resolution)


def _candles_from(
    reading: _Reading,
    resolution: str,
    view: tuple[pd.Timestamp, pd.Timestamp],
    length: pd.Timedelta,
) -> pd.DataFrame:
    """The candles of a view that holds ``length`` of bars, and some views more either side.

    A long run's are read, and kept, in blocks that lie at the same times whatever the view, so
    dragging back and forth reads each once. Those past the view stop at ``MAX_SOURCE_BARS`` a
    time; the chart asks again for more.
    """
    timeframe, step = reading.timeframe, interval_to_timedelta(resolution)
    spare = queries.SPARE_VIEWS * math.ceil(length / step)
    if _bars(reading) is not None:
        return queries.candles_around(_run_candles(reading, resolution), view, spare)
    block = queries.block_length(timeframe, resolution)
    facts = reading.facts
    oldest, newest = (
        (facts[end] - queries.BUCKET_ORIGIN) // block for end in ("first_bar", "last_bar")
    )

    def holding(ts: pd.Timestamp) -> int:
        return int(min(max((ts - queries.BUCKET_ORIGIN) // block, oldest), newest))

    first, last = map(holding, view)
    most = max(
        last - first + 1, queries.MAX_SOURCE_BARS * interval_to_timedelta(timeframe) // block
    )
    # As if the market never closed, then further for as long as it was closed.
    low, high = holding(view[0] - spare * step), holding(view[1] + spare * step)
    while high - low + 1 > most:
        low, high = (low + 1, high) if first - low >= high - last else (low, high - 1)
    while True:
        candles = _blocks(reading, resolution, block, low, high)
        ts = pd.DatetimeIndex(candles["ts"])
        earlier = low > oldest and ts.searchsorted(view[0]) < spare
        later = high < newest and len(ts) - ts.searchsorted(view[1], side="right") < spare
        if not (earlier or later) or high - low + 1 >= most:
            return queries.candles_around(candles, view, spare)
        low, high = low - earlier, high + later


def _blocks(
    reading: _Reading, resolution: str, block: pd.Timedelta, low: int, high: int
) -> pd.DataFrame:
    """The candles of consecutive blocks, of which only those not held yet are read, at once."""
    held = reading.held.get(("blocks", reading.symbol, resolution), dict)
    missing = [at for at in range(low, high + 1) if at not in held]
    if missing:
        start = queries.BUCKET_ORIGIN + missing[0] * block
        end = queries.BUCKET_ORIGIN + (missing[-1] + 1) * block - pd.Timedelta(microseconds=1)
        where = (reading.run_id, reading.symbol, start, end)
        if resolution == reading.timeframe:
            rows = db.query(queries.RUN_BARS_BETWEEN, (*where, queries.MAX_SOURCE_BARS))
            rows = queries.oldest_first(rows)
        else:
            bucket = (queries.bucket_seconds(resolution), queries.BUCKET_ORIGIN)
            rows = db.query(queries.RUN_BARS_BUCKETS, (*bucket, *where))
        of = (rows["ts"] - queries.BUCKET_ORIGIN) // block
        for at in range(missing[0], missing[-1] + 1):
            held[at] = rows[of == at]
        for at in sorted(held, key=lambda at: abs(2 * at - low - high))[_MOST_BLOCKS:]:
            del held[at]
    return pd.concat([held[at] for at in range(low, high + 1)], ignore_index=True)


def _window(
    reading: _Reading, signal: pd.Timestamp, drawn: tuple[pd.Timestamp, pd.Timestamp]
) -> tuple[pd.Timestamp, pd.Timestamp, str] | None:
    """The first and last bar measured after a signal and what the shade says, if any is drawn."""
    ts = _around(reading, signal)
    after = ts[ts > signal].reset_index(drop=True)
    if after.empty:
        return None
    ahead = min(reading.horizon, len(after) - 1)
    if after[ahead] < drawn[0] or after[0] >= drawn[1]:
        return None
    whole = _count(reading.horizon)
    text = whole if ahead == reading.horizon else f"{ahead:,} of {whole}"
    return after[0], after[ahead], f"{text} after the signal"


def _breaks(
    reading: _Reading, starts: pd.Series, resolution: str
) -> list[tuple[pd.Timestamp, str, bool]]:
    """The candles that follow a closure or a contract change: which, why, and whether it is one
    of the few that matter in a long view."""
    step, candles = interval_to_timedelta(resolution), pd.DatetimeIndex(starts)
    found: dict[pd.Timestamp, tuple[str, bool]] = {}

    def candle(ts: pd.Timestamp) -> pd.Timestamp | None:
        """The candle that holds ``ts``, or the next one where the market was closed."""
        at = int(candles.searchsorted(ts - step, side="right"))
        return candles[at] if at < len(candles) else None

    for closed, opened in queries.market_closures(
        starts, resolution, reading.facts["calendar_id"], reading.facts["session_mode"]
    ):
        long = opened - closed >= pd.Timedelta(days=1)
        found[candle(opened)] = (_closure(closed, opened), long)
    _, changes = _spans(reading)
    for change in changes[(changes >= candles[0]) & (changes < candles[-1] + step)]:
        closure = found.get(candle(change), ("", False))[0]
        found[candle(change)] = (" · ".join(filter(None, ("Contract change", closure))), True)
    found.pop(None, None)
    return [(ts, *found[ts]) for ts in sorted(found)]


def _closure(closed: pd.Timestamp, opened: pd.Timestamp) -> str:
    """When the market was closed, naming the days where it was for a day or longer."""
    form = "%H:%M" if opened - closed < pd.Timedelta(days=1) else "%a %H:%M"
    return f"Market closed {tz.local(closed):{form}}–{tz.local(opened):{form}}"


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
@common.says_when_unread("The averages after a signal")
def _all(reading: _Reading) -> None:
    """Every signal on average, against the average bar and the same time of day."""
    held = reading.held
    held.renew(_STALE_SECONDS)
    asked = {("later", work.__name__, reading): work for work in (_moves, _average_bar)}
    pending = [
        held.get(key, lambda work=work: db.later(lambda: work(reading)))
        for key, work in asked.items()
    ]
    if not _done(*pending):
        st.html(f'<p class="signal-note">Measuring {len(_fired(reading)):,} signals…</p>')
        _look_again(pending)
        return
    try:
        moves, (average, every) = (each.result() for each in pending)
    except Exception:
        held.let_go(*asked)  # the next refresh tries again
        raise
    summary = queries.signal_summary(moves)
    chosen = summary.iloc[-1]
    few = chosen["windows"] < queries.FEW_SIGNALS
    starts = [] if few else queries.signal_groups(moves)
    view = _BY_TIME
    if starts:
        with st.container(
            horizontal=True, vertical_alignment="center", key="librae_signal_all_head"
        ):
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
    row = reading.facts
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


def _choose_row(key: str, table: str, listed: pd.DatetimeIndex) -> None:
    """Take the chart to the row clicked. A click on the chosen row would leave none chosen, so
    ``_list`` then marks it again."""
    rows = st.session_state[table]["selection"]["rows"]
    if rows and rows[0] < len(listed):
        _choose_signal(key, listed[rows[0]])


def _list_page(reading: _Reading, total: int) -> int:
    """The heading of the list, with the choice of its page where it has several."""
    if total <= LIST_ROWS:
        ui.section_header("All signals", f"{total:,}, newest first", level=3)
        return 1
    pages = -(-total // LIST_ROWS)
    kept, page = st.session_state.get(_PAGE_KEY, (None, 1))
    widget = f"librae_signal_page_{reading.key}"
    # The field's own state goes when the other section is shown.
    page = st.session_state.get(widget, page if kept == reading.key else 1)
    st.session_state[widget] = min(page, pages)
    with st.container(horizontal=True, vertical_alignment="center", key="librae_signal_pages"):
        ui.section_header("All signals", "newest first", inline=True, level=3)
        ui.control_label("Page")
        page = st.number_input(
            "Page",
            min_value=1,
            max_value=pages,
            step=1,
            key=widget,
            label_visibility="collapsed",
            width=120,
        )
        first = (page - 1) * LIST_ROWS
        ui.control_note(
            f"{first + 1:,}–{min(first + LIST_ROWS, total):,} of {total:,}. "
            "A click on a column’s name sorts this page."
        )
    st.session_state[_PAGE_KEY] = (reading.key, page)
    return page


@_keeps(_of_windows)
def _listed(reading: _Reading, first: int, last: int) -> queries.Windows:
    """The windows of a page of the list, which are the signals from one place to another."""
    return _windows(reading, _fired(reading)[first:last], with_volatility=False)


@common.says_when_unread("The list of signals")
def _list(reading: _Reading, shown: pd.Timestamp | None) -> None:
    """Every signal and what became of it, with the one ``shown`` in the chart marked."""
    times = _fired(reading)
    page = _list_page(reading, len(times))
    last = len(times) - (page - 1) * LIST_ROWS
    first = max(0, last - LIST_ROWS)
    windows, pending = _newest(reading), []
    if len(windows.rows) < last - first or page > 1:
        if _bars(reading) is None:
            # The newest are known already; the others follow, and the reader goes on meanwhile.
            key = ("later", _listed.__name__, reading, first, last)
            pending = [
                reading.held.get(key, lambda: db.later(lambda: _listed(reading, first, last)))
            ]
        if not pending or _done(*pending):
            try:
                windows, pending = _listed(reading, first, last), []
            except Exception:
                reading.held.let_go(key)
                raise
    listed = times[first:last][::-1]
    chosen = None if shown is None else listed.get_indexer([shown])[0]
    # The same table through every change of its rows, so that it keeps its scroll and its sort.
    table = f"librae_signal_list_{reading.key}_{reading.horizon}_{page}"
    marked = [] if chosen is None or chosen < 0 else [int(chosen)]
    if st.session_state.get(table, {}).get("selection", {}).get("rows") != marked:
        st.session_state[table] = {"selection": {"rows": marked}}
    rows = _list_rows(reading, windows, listed, last)
    st.dataframe(
        rows,
        column_config=_list_columns(reading, windows),
        height=min(_LIST_HEIGHT, (len(rows) + 1) * 35 + 2),
        hide_index=True,
        placeholder="",
        key=table,
        on_select=lambda: _choose_row(reading.key, table, listed),
        selection_mode="single-row",
    )
    if not marked and shown is not None:
        at = times.get_loc(shown) + 1
        elsewhere = (len(times) - at) // LIST_ROWS + 1
        st.caption(f"The chosen signal, number {at:,}, is on page {elsewhere}.")
    if pending:
        _look_again(pending)


def _list_rows(
    reading: _Reading, windows: queries.Windows, listed: pd.DatetimeIndex, last: int
) -> pd.DataFrame:
    """A row per signal of a page, newest first, whose prices are of ``windows`` as far as those go."""
    running = reading.mode != "backtest"
    rows = windows.rows.assign(whole=windows.measured).set_index("ts").reindex(listed)
    known = rows["crosses"].notna()
    crosses = rows["crosses"].eq(True)
    begun = rows["start_price"].notna()
    # A window that is still open says how far price has come; one that never closes says nothing.
    told = rows["whole"].eq(True) | (running & ~crosses & begun)
    note = np.select(
        [~known, rows["whole"].eq(True), crosses, begun & running, np.full(len(rows), running)],
        ["Measuring…", "", "Contract change", "So far", "No next bar yet"],
        "Run ended first",
    )
    table = pd.DataFrame(
        {
            "number": np.arange(last, last - len(rows), -1),
            "ts": listed,
            "start_price": rows["start_price"].to_numpy(float),
            "end_price": rows["end_price"].where(told).to_numpy(float),
            "change": 100
            * (rows["end_price"] / rows["start_price"] - 1).where(told).to_numpy(float),
            "range": 100 * rows["end_range"].where(told).to_numpy(float),
            "note": note,
        }
    )
    return table if (table["note"] != "").any() else table.drop(columns="note")


def _list_columns(reading: _Reading, windows: queries.Windows) -> dict[str, object]:
    prices = pd.concat([windows.rows["start_price"], windows.rows["end_price"]])
    price = f"%,.{_price_decimals(prices)}f"
    column = st.column_config
    return {
        "number": column.NumberColumn("No.", width=70, format="%,d", help="1 is the oldest signal"),
        "ts": column.DatetimeColumn(
            "Signal", width=tz.TABLE_WIDTH, format=tz.TABLE_FORMAT, timezone=tz.NAME
        ),
        "start_price": column.NumberColumn(
            "Next bar’s open", format=price, help="The earliest price a trade could get"
        ),
        "end_price": column.NumberColumn(f"Price {_count(reading.horizon)} later", format=price),
        "change": column.NumberColumn("Change", format="%+.2f%%"),
        "range": column.NumberColumn(
            "Highest − lowest",
            format="%.2f%%",
            help="How far apart the highest and lowest price on the way were",
        ),
        "note": column.TextColumn("Note", width=130),
    }
