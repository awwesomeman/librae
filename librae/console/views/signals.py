"""A run's signals against the bars it stored: what price did after them, and after the average bar."""

from __future__ import annotations

import copy
import functools
import math
import time
from collections.abc import Callable
from concurrent.futures import Future, wait
from dataclasses import dataclass, field, replace
from typing import Literal

import numpy as np
import pandas as pd
import psycopg2
import streamlit as st
from psycopg2.errors import QueryCanceled

from librae.console import charts, common, db, queries, tz, ui
from librae.core.trading_calendar import ALWAYS_OPEN_CALENDAR
from librae.core.utils import interval_to_timedelta

_BY_BARS, _BY_DATE = "Time after signal", "Over time"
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
# Set while the whole page is drawn, not its results alone, and the section those last showed.
_WHOLE_KEY = "librae_signal_whole"
_SECTION_DRAWN_KEY = "librae_signal_section_drawn"
# More than the parts, one under another, that either section is drawn in.
_MOST_PARTS = 10
# The ``_Reading.key`` the page last drew, and the page of the list of signals it shows.
_DRAWN_KEY = "librae_signal_reading"
_PAGE_KEY = "librae_signal_page"
# How long, in seconds, a page waits for a measurement before it draws without it, and how often
# it then looks for it.
PATIENCE = 0.3
_LOOKS_EVERY = 0.5
# How long, in seconds, the windows of one measurement may take to read, all parts together.
_MOST_MEASURING = 60
# How old, in seconds, what a live run's page holds can get before it is read again although no
# bar or signal came: a stored bar can be corrected. Less than the time between two refreshes, so
# that each one reads anew.
_STALE_SECONDS = common.HISTORY_REFRESH_SECONDS / 2
# How many answers of before a live run went on are kept to show until they are measured again.
_MOST_EARLIER = 4
_SIGNALS, _EFFECTIVENESS = "Signals", "Effectiveness"
# The rows of a page of the list of signals, and its height, for eight of them and the header.
LIST_ROWS = 5_000
_LIST_HEIGHT = 9 * 35 + 2
# As many rows as fit in that height with the header; a shorter list ends at its last row.
_LIST_SHOWN = 9
# The height of a row of a table of figures.
_ROW_HEIGHT = 39
# How many of the newest signals are measured first, for the parts of the page that show one.
_NEWEST = 50
# How many blocks of candles are held of a resolution, the farthest from the view going first.
_MOST_BLOCKS = 24
_NONE = "–"
_SIGNAL_HELP = (
    "A bar where the strategy’s rule to trade fired",
    "Entry: to open a position. Exit: to close one",
    "Their counts can differ: a rule can fire with nothing to open or close",
)


@dataclass(frozen=True)
class Choice:
    """A run's signals that are measured together: all of a type, or those of one sign."""

    signal_type: str
    side: int  # the sign of their stored value, 0 for all of them
    label: str
    sells: bool | None = False  # None where it is not known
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
            found.append(Choice(row.signal_type, 0, name, sells=None, mixed=long and short))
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
    database for nothing it has given before. A live run's is let go once the run has recorded
    more, but not while a measurement is under way: one that takes longer than the run takes to
    go on would otherwise start over at every click. ``earlier`` has the answers of until then.
    """

    def __init__(self, run_id: str, mode: str) -> None:
        self.run_id = run_id
        self.mode = mode
        # An earlier hold and what was measured in it, by the reading it answers.
        self.earlier: dict[_Reading, tuple[_Held, list[Future]]] = {}
        self._start({})

    def _start(self, found: dict[object, object]) -> None:
        self._found = found
        self._since = self._looked = time.monotonic()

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

    def later(self, key: object, work: Callable[[], object]) -> Future:
        """What ``work`` gives, measured on another thread and held as it is."""
        return self.get(key, lambda: db.later(work))

    def answers(self) -> dict[_Reading, list[Future]]:
        """What is measured, or being measured, to tell what price did after the signals."""
        return self.get("answers", dict)

    def _measurements(self) -> list[Future]:
        # A copy, as a measurement under way adds what it finds from its own thread.
        return [each for each in list(self._found.values()) if isinstance(each, Future)]

    def renew(self, after: float) -> bool:
        """Look whether the run has gone on, if that was last done this many seconds ago or more.

        Everything is let go if it has, or once it is ``_STALE_SECONDS`` old. Says whether it was.
        """
        now = time.monotonic()
        if self.mode == "backtest" or now - self._looked < after:
            return False
        if not all(each.done() for each in self._measurements()):
            return False
        self._looked = now
        try:
            recorded = self._read_recorded()
        except psycopg2.Error:
            return False  # what is held is still true of the run as it was
        if now - self._since < _STALE_SECONDS and recorded.equals(self.recorded()):
            return False
        self._keep_answers()
        # Rows cached from before would otherwise pass for those of the run as it is now.
        db.forget_queries()
        self._start({"recorded": recorded})
        return True

    def _keep_answers(self) -> None:
        """Have what is measured by now among the ``earlier`` answers."""
        before = copy.copy(self)
        for reading, measured in self.answers().items():
            if all(each.done() and each.exception() is None for each in measured):
                self.earlier.pop(reading, None)  # so that the newest come last
                self.earlier[reading] = (before, measured)
        for reading in list(self.earlier)[:-_MOST_EARLIER]:
            del self.earlier[reading]

    def anew(self) -> _Held:
        """A hold on the same run that has read nothing, with the answers of this one to show
        until it has. Measurements under way go on filling this one."""
        self._keep_answers()
        held = _Held(self.run_id, self.mode)
        held.earlier = self.earlier
        return held

    def drop(self) -> None:
        for each in self._measurements():
            each.cancel()  # one that waits its turn measures what nobody looks at any more
        self.earlier.clear()
        self._start({})

    def recorded(self) -> pd.DataFrame:
        """The signals the run recorded, and what the page needs to know of each symbol."""
        return self.get("recorded", self._read_recorded)

    def _read_recorded(self) -> pd.DataFrame:
        return self.read(queries.SIGNAL_SYMBOLS, queries.signal_symbols_params(self.run_id))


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


def _later(reading: _Reading, work: Callable, *args: object) -> Future:
    """What ``work`` gives for a reading, measured on another thread and held as it is."""
    key = ("later", work.__name__, reading, *args)
    return reading.held.later(key, lambda: work(reading, *args))


def _let_go(reading: _Reading, work: Callable, *args: object) -> None:
    reading.held.let_go(("later", work.__name__, reading, *args))


def _failed(measured: Future) -> bool:
    return measured.done() and not measured.cancelled() and measured.exception() is not None


def _done(*pending: Future) -> bool:
    """Whether these are measured, after a moment to finish."""
    return not wait(pending, timeout=PATIENCE).not_done


@st.fragment(run_every=_LOOKS_EVERY)
def _look_again(pending: list[Future]) -> None:
    """Draw the page again once these are measured, or one could not be. Until then it answers its
    reader."""
    if all(each.done() for each in pending) or any(map(_failed, pending)):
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
    st.session_state[_WHOLE_KEY] = True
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
                required=True,
                help=ui.help_tip(*_SIGNAL_HELP),
                key=f"librae_signal_choice_{run_id}_{symbol}",
            )
            choice = found[labels.index(picked)]
        else:
            ui.field("Signal", choice.label, stacked=True, explanation=ui.tip(*_SIGNAL_HELP))
    if pd.isna(facts["first_bar"]):
        return None
    default = queries.bars_after(facts["median_held"])
    with st.container(
        horizontal=True,
        vertical_alignment="bottom",
        gap="small",
        width="content",
        key="librae_signal_after",
    ):
        horizon = int(
            st.number_input(
                "Bars after signal",
                min_value=1,
                value=default,
                step=max(1, default // 4),
                help=ui.help_tip(
                    "How many bars after a signal price is followed for",
                    "From the open of the next bar, the earliest price a trade could get, to the "
                    "open that many bars later, as a trade held for them",
                    "Applies to everything on this page",
                ),
                key=f"librae_signal_after_{run_id}_{symbol}",
                width=140,
            )
        )
        duration = queries.horizon_time(horizon, run["timeframe"], facts["calendar_id"])
        ui.control_note(
            f"= {duration}",
            ui.tip(
                f"Opens on {_count(default)}: "
                + (
                    "this run has closed no trades"
                    if pd.isna(facts["median_held"])
                    else "how long this run typically holds a trade"
                )
            ),
        )
    return _Reading(
        held=held,
        run_id=run_id,
        mode=run["mode"],
        timeframe=run["timeframe"],
        symbol=symbol,
        choice=choice,
        horizon=horizon,
    )


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS, key="librae_signal_results")
@common.says_when_unread("The signal measurements")
def _results(reading: _Reading) -> None:
    """One of the page's two sections. It draws again alone: the rest of the page does not depend
    on it, and has reads of its own that a change of section would wait for."""
    whole = st.session_state.pop(_WHOLE_KEY, False)
    if common.SIGNAL_VIEW_KEY in st.session_state:
        # Streamlit forgets the value of a control that is not drawn, as in the other section.
        st.session_state[common.SIGNAL_VIEW_KEY] = st.session_state[common.SIGNAL_VIEW_KEY]
    # Read once here: the parts below share it, and a read that takes too long says so once.
    with st.spinner("Reading the signals…"):
        if _fired(reading).empty:
            st.info("None of these signals falls on a bar this run stored and decided on.")
            return
        _read_opening(reading)
        _newest(reading)
    common.keep_valid(common.SIGNAL_SECTION_KEY, [_SIGNALS, _EFFECTIVENESS])
    section = st.radio(
        "Signal sections",
        [_SIGNALS, _EFFECTIVENESS],
        key=common.SIGNAL_SECTION_KEY,
        horizontal=True,
        label_visibility="collapsed",
    )
    changed = st.session_state.get(_SECTION_DRAWN_KEY) != section
    st.session_state[_SECTION_DRAWN_KEY] = section
    with st.container():
        if section == _SIGNALS:
            _list(reading, _price(reading))
        else:
            _all(reading)
        if changed:
            # What the other section drew further down would stay until ``_go_on`` is done: the
            # new one is drawn over the old, part by part, so that the page is never empty.
            for _ in range(_MOST_PARTS):
                st.empty()
    if not whole:
        _go_on(reading, db.CACHE_SECONDS if changed else _STALE_SECONDS)


def _go_on(reading: _Reading, after: float) -> None:
    """Draw again if the run has recorded more, now that its reader has what was held."""
    held, before = reading.held, _of_controls(reading.held.recorded())
    if held.renew(after):
        same = before.equals(_of_controls(held.recorded()))
        st.rerun(scope="fragment" if same else "app")


def _of_controls(recorded: pd.DataFrame) -> pd.DataFrame:
    """What the page's controls are drawn from, of the signals a run recorded."""
    signs = {sign: recorded[sign] > 0 for sign in ("positive", "negative")}
    return recorded.drop(columns=["last_bar", "bars"]).assign(**signs)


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


def _windows(reading: _Reading, at: pd.DatetimeIndex) -> queries.Windows:
    """What price did after the bars that start ``at`` these times."""
    _, changes = _spans(reading)
    bars = _bars(reading)
    if bars is not None:
        return queries.measure_windows(bars, at, changes, reading.horizon, reading.timeframe)
    # Each window is read alone, so many are read a part at a time: no one statement comes near
    # the timeout, and other reads have their turn in between.
    most, began, rows = max(1, queries.WINDOW_BARS // reading.horizon), time.monotonic(), []
    for first in range(0, max(1, len(at)), most):
        if time.monotonic() - began > _MOST_MEASURING:
            raise QueryCanceled(f"the windows took more than {_MOST_MEASURING} s to read")
        params = queries.signal_window_params(
            reading.run_id,
            reading.symbol,
            at[first : first + most],
            reading.horizon,
            reading.timeframe,
        )
        rows.append(reading.read(queries.SIGNAL_WINDOWS, params))
    rows = rows[0] if len(rows) == 1 else pd.concat(rows, ignore_index=True)
    return queries.read_windows(rows, changes, reading.horizon)


@_keeps(_of_windows)
def _newest(reading: _Reading) -> queries.Windows:
    """The windows of the newest signals, back to at least the last one that has a whole window."""
    fired, count = _fired(reading), _NEWEST
    while True:
        windows = _windows(reading, fired[-count:])
        if windows.measured.any() or count >= len(fired):
            return windows
        count *= 4


@_keeps(_of_windows)
def _average_bar(reading: _Reading) -> tuple[pd.DataFrame, pd.DataFrame, np.ndarray]:
    """What price did after the average bar of the run, with a signal or without: at each length,
    over the whole of it as each signal could have known it, and after each bar, or in a long run
    after those drawn at random."""
    (since, changes), fired = _spans(reading), _fired(reading)
    horizon, bars, sells = reading.horizon, _bars(reading), bool(reading.choice.sells)
    if bars is not None:
        ts = pd.DatetimeIndex(bars["ts"])
        windows = _windows(reading, ts if pd.isna(since) else ts[ts >= since])
        ahead = queries.signal_summary(windows, sells=sells, whole=True)
        return ahead, queries.average_until(windows, fired), windows.changes[windows.measured, -1]
    every = _every(reading)
    # Read at the times of both signs' signals, so that going from one to the other keeps it.
    both = _fired(replace(reading, choice=replace(reading.choice, side=0)))
    params = queries.average_bar_params(
        reading.run_id, reading.symbol, since, changes, horizon, both, every
    )
    # One after the other, as both keep the server busy, and so does what followed the signals, which
    # is read meanwhile: more of these at once slow each other towards the statement timeout.
    rows = reading.read(queries.AVERAGE_BAR, params)
    windows = _windows(reading, _drawn_bars(reading))
    ahead, until = queries.read_average_bar(rows, windows, both, horizon, every, sells=sells)
    return ahead, until.loc[fired], windows.changes[windows.measured, -1]


@_keeps(_of_symbol)
def _drawn_bars(reading: _Reading) -> pd.DatetimeIndex:
    """The bars of a long run that stand for all of them where each price on the way counts."""
    facts, (since, _) = reading.facts, _spans(reading)
    first = facts["first_bar"] if pd.isna(since) else since
    params = queries.bars_at_params(
        reading.run_id, reading.symbol, first, facts["last_bar"], reading.timeframe
    )
    return pd.DatetimeIndex(reading.read(queries.BARS_AT, params)["ts"])


def _every(reading: _Reading) -> int:
    """One in how many bars the average bar's change is taken over."""
    facts = reading.facts
    if facts["bars"] <= queries.MOST_BARS:
        return 1
    return queries.average_bar_every(facts["first_bar"], facts["last_bar"], reading.timeframe)


def _stamp(ts: pd.Timestamp) -> str:
    return f"{tz.local(ts):%Y-%m-%d %H:%M}"


def _count(bars: int) -> str:
    return "1 bar" if bars == 1 else f"{bars:,} bars"


def _lasts(reading: _Reading, bars: int) -> str:
    """How long that many bars are, short enough to stand beside their number."""
    text = queries.horizon_time(bars, reading.timeframe, reading.facts["calendar_id"])
    return text.removeprefix("about ").removesuffix(" of trading")


def _timed(reading: _Reading, bars: int) -> str:
    return f"{_count(bars)} ({_lasts(reading, bars)})"


def _choose_signal(key: str, ts: pd.Timestamp | None) -> None:
    """Choose a signal and take the chart to it."""
    st.session_state[_CHOSEN_KEY] = (key, ts)
    st.session_state[_JUMPS_KEY] = st.session_state.get(_JUMPS_KEY, 0) + 1


def _choose_date(key: str, times: pd.DatetimeIndex) -> None:
    """Show the first signal on the chosen date or after it: the field ends at the last one's."""
    day = pd.Timestamp(st.session_state[_DATE_KEY])
    midnight = day.tz_localize(tz.NAME, ambiguous=True, nonexistent="shift_forward")
    _choose_signal(key, times[int(times.searchsorted(midnight))])


def _pick_signal(key: str, times: pd.DatetimeIndex, at: int, first: int, opens_on: str) -> None:
    """Which signal is shown, and the ways to another: the ones beside it, or a date's.

    The page opens on the one at ``first``, which ``opens_on`` describes; a newer one can exist.
    """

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
        oldest, shown, newest = (tz.local(times[place]).date() for place in (0, at, -1))
        st.session_state[_DATE_KEY] = shown
        st.date_input(
            "Date",
            min_value=oldest,
            max_value=newest,
            format="YYYY-MM-DD",
            key=_DATE_KEY,
            on_change=_choose_date,
            args=(key, times),
            label_visibility="collapsed",
            width=150,
        )
        why = f", {opens_on}" if at == first < len(times) - 1 else ""
        ui.control_note(f"{tz.local(times[at]):%H:%M}, signal {at + 1:,} of {len(times):,}{why}")
        beside("Next", at + 1, "chevron_right", "right")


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
    first = len(times) - (len(newest.rows) - int(measured[-1]) if len(measured) else 1)
    at = first if ts is None else max(0, int(times.searchsorted(ts, side="right")) - 1)
    signal = times[at]
    if opened != chart:
        around = signal
        st.session_state[_OPENED_KEY] = (chart, around)
    opens_on = (
        f"the latest with {_count(reading.horizon)} after it" if len(measured) else "the latest"
    )
    _pick_signal(reading.key, times, at, first, opens_on)
    candles, resolution, view = _candles(reading, around, request)
    # One element from here to the chart, so that it stays put while another is read.
    _price_head(reading, signal, resolution)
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
    return signal


def _price_head(reading: _Reading, signal: pd.Timestamp, resolution: str) -> None:
    """What price did after the one signal shown, from the bars its chart opens on."""
    _, changes = _spans(reading)
    bars = _around(reading, signal)
    window = queries.measure_windows(
        bars, pd.DatetimeIndex([signal]), changes, reading.horizon, reading.timeframe
    )
    (row,), (ended,) = window.rows.itertuples(), window.measured
    finding = _outcome(row, ended=ended, running=reading.mode != "backtest")
    if resolution != reading.timeframe:
        size = queries.horizon_time(1, resolution, ALWAYS_OPEN_CALENDAR)
        finding = replace(finding, more=f"{finding.more}, each candle {size}")
    ui.section_header(
        "Price around the signal",
        finding,
        level=3,
        explanation=ui.tip(
            "Shaded: the bars counted after the signal, whose mark is dark",
            "Pale marks: other signals, or several on one candle. Dots: buys and sells mixed",
            "Dashed line: the market opened again, or the futures contract changed",
            "Drag to pan, scroll to zoom. Click a mark, or a row below, to choose its signal",
        ),
    )


def _outcome(row: object, *, ended: bool, running: bool) -> ui.Finding:
    """What became of one signal: ``row`` is its window's, ``ended`` where that is whole."""
    if pd.isna(row.start_price):
        return ui.Finding("No bar after this signal yet" if running else "The run ended here")
    if row.crosses:
        return ui.Finding("Not measured", "the futures contract changed after it", clear=False)
    moved = row.end_price - row.start_price
    way = "rose" if moved > 0 else "fell" if moved < 0 else "ended where it began"
    if ended:
        return ui.Finding(f"Price {way} after this signal", "one example, not evidence")
    why = "its last price is not known yet" if running else "the run ended before its last price"
    return ui.Finding(f"Price {way} so far" if running else f"Price {way} until the end", why)


@_keeps(_of_windows)
def _around(reading: _Reading, ts: pd.Timestamp) -> pd.DataFrame:
    """The bars around a signal: those its chart opens on, and all it is measured over."""
    before, later = queries.bars_around(reading.horizon)
    bars = _bars(reading)
    if bars is None:
        where = (reading.run_id, reading.symbol, ts)
        bars = reading.read(queries.BARS_AROUND, (*where, before, *where, later))
    return queries.around(bars, ts, before, later)


@_keeps(_of_windows)
def _read_opening(reading: _Reading) -> None:
    """Read the newest signals and, with them, the candles around the last one: a long run's chart
    most often opens on it."""
    last = _fired(reading)[-1]
    db.read_ahead(lambda: _newest(reading), lambda: _opening(reading, last))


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
        opening = _around(reading, around)["ts"]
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
    ts = _around(reading, signal)["ts"]
    after = ts[ts > signal].reset_index(drop=True)
    if after.empty:
        return None
    ahead = min(reading.horizon, len(after))
    if after[ahead - 1] < drawn[0] or after[0] >= drawn[1]:
        return None
    whole = _count(reading.horizon)
    text = whole if ahead == reading.horizon else f"{ahead:,} of {whole}"
    return after[0], after[ahead - 1], f"{text} after the signal"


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
    """When the market opened again, as the line stands there, and since when it was closed; with
    the days where that was for a day or longer."""
    form = "%H:%M" if opened - closed < pd.Timedelta(days=1) else "%a %H:%M"
    return f"Opens {tz.local(opened):{form}}, closed since {tz.local(closed):{form}}"


@common.says_when_unread("The averages after a signal")
def _all(reading: _Reading) -> None:
    """Every signal on average, against the average bar.

    Where the run has gone on, the page shows what it last said of the same reading until the new
    signals and bars are measured. Its counts and dates come from the same hold as its figures.
    """
    if reading.choice.mixed:
        # A rise after one is as good as a fall after another, so they cancel out.
        ui.section_header(
            "Long and short signals are mixed",
            ui.Finding(
                "Not measured",
                "their price changes cancel out; store short signals as negative values to tell "
                "them apart",
                clear=False,
            ),
            level=3,
        )
        return
    held, every_signal = reading.held, (0, len(_fired(reading)))
    pending = [_later(reading, _listed, *every_signal), _later(reading, _average_bar)]
    held.answers()[reading] = pending
    if not (_done(*pending) or any(map(_failed, pending))):
        if reading in held.earlier:
            before, measured = held.earlier[reading]
            _answer(replace(reading, held=before), *(each.result() for each in measured))
        else:
            st.html(
                f'<p class="section-line measuring">Measuring {every_signal[1]:,} signals…'
                '<span class="more">the first time takes longest, and goes on while you look '
                "around</span></p>"
            )
        _look_again(pending)
        return
    works = (_listed, *every_signal), (_average_bar,)
    failed = [(each, work) for each, work in zip(pending, works, strict=True) if _failed(each)]
    for _, work in failed:
        _let_go(reading, *work)  # the next refresh tries again
    if failed:
        failed[0][0].result()  # raises why
    measured = [each.result() for each in pending]
    held.earlier.pop(reading, None)
    _answer(reading, *measured)


def _answer(
    reading: _Reading,
    windows: queries.Windows,
    usual_bar: tuple[pd.DataFrame, pd.DataFrame, np.ndarray],
) -> None:
    """What price did after the signals of ``windows`` and after the average bar."""
    average, until, usual = usual_bar
    summary = queries.signal_summary(windows, sells=bool(reading.choice.sells))
    chosen = summary.iloc[-1]
    few = chosen["separate"] < queries.FEW_SIGNALS
    # With a signal on every bar, the average bar is the signals themselves.
    alone = average["count"].iloc[-1] * _every(reading) <= chosen["count"]
    view = _BY_BARS if few or alone else _view()
    enough = (
        queries.enough_before(until, reading.horizon, _every(reading)) if view == _BY_DATE else None
    )
    _coverage(reading, windows, enough)
    if few:
        ui.few_note("Too few to judge:", _too_few(reading, windows, chosen["separate"]))
        return
    key = f"signal_{reading.key}_{reading.horizon}"
    if view == _BY_DATE:
        _over_time(reading, windows, until, enough, key)
        return
    change, excursions = st.container(key="librae_signal_answers").columns(2)
    with change:
        _change(reading, summary, average, alone, key)
    with excursions:
        _excursions(reading, summary, average, alone, key)
    rises = f"Rose after {chosen['rises']:.0%} of the signals"
    if not alone:
        rises += f", and after {average['rises'].iloc[-1]:.0%} of all bars"
    _spread(reading, windows, usual[: 0 if alone else None], rises, key)


def _view() -> str:
    """Which of the two ways to look at the averages the reader chose."""
    with st.container(horizontal=True, vertical_alignment="center", key="librae_signal_all_head"):
        ui.control_label(
            "View",
            ui.tip(
                "Two ways to look at the same signals",
                f"{_BY_BARS}: whether a difference builds up or fades",
                f"{_BY_DATE}: whether it was there all along or only for a while",
            ),
        )
        common.keep_valid(common.SIGNAL_VIEW_KEY, [_BY_BARS, _BY_DATE])
        return st.segmented_control(
            "View",
            [_BY_BARS, _BY_DATE],
            required=True,
            key=common.SIGNAL_VIEW_KEY,
            label_visibility="collapsed",
        )


def _recorded(reading: _Reading, windows: queries.Windows) -> int:
    """How many of these signals the run recorded, whether they can be measured or not."""
    row = reading.facts
    signs = {1: row["positive"], -1: row["negative"]}
    count = signs.get(reading.choice.side, row["positive"] + row["negative"])
    # One stored as zero is of neither sign, and is measured with the rest.
    return max(int(count), len(windows.rows))


def _coverage(
    reading: _Reading, windows: queries.Windows, enough: np.ndarray | None = None
) -> None:
    """How many of the signals the figures cover and from when to when, with why the others are
    left out on hover; then which way the signals go and what the figures are not.

    ``enough`` are the signals with enough of the run before them, where that counts.
    """
    drawn = windows.measured if enough is None else windows.measured & enough
    total, times = _recorded(reading, windows), windows.rows.loc[drawn, "ts"]
    count = f"All {total:,}" if len(times) == total > 1 else f"{len(times):,} of {total:,}"
    text = f"{count} signal{'s' if total > 1 else ''}"
    if len(times):
        first, last = (f"{tz.local(ts):%Y-%m-%d}" for ts in (times.iloc[0], times.iloc[-1]))
        text += f", {first} to {last}"
    if missing := total - len(times):
        ahead = _count(reading.horizon)
        reasons = {
            "crosses": f"the futures contract changed by the end of the {ahead} after",
            "ended": f"the run ended before the open after the {ahead}"
            if reading.mode == "backtest"
            else f"the open after the {ahead} is not known yet",
            "unlisted": "on the same bar as another, or before the run’s first decision",
            "early": "too few bars came before to know the average bar",
        }
        found = queries.left_out(windows, total)
        found["early"] = int((windows.measured & ~drawn).sum())
        why = [f"{found[each]:,}: {reason}" for each, reason in reasons.items() if found[each]]
        text = ui.hint(text, ui.tip(f"{missing:,} left out", *why))
    way = {
        True: "sell signals, so a fall is favorable",
        False: "",
        None: "read as buys, as the run does not say which way they go",
    }[reading.choice.sells]
    more = " · ".join(filter(None, (way, "price moves, not the strategy’s profit")))
    st.html(f'<p class="section-line">{text}<span class="more">{more}</span></p>')


def _too_few(reading: _Reading, windows: queries.Windows, separate: float) -> str:
    """Why the signals cannot be judged yet, by whichever count falls short."""
    need = f"at least {queries.FEW_SIGNALS} needed."
    total, measured = _recorded(reading, windows), int(windows.measured.sum())
    if total < queries.FEW_SIGNALS:
        so_far = "" if reading.mode == "backtest" else " so far"
        return f"{total} {'signal' if total == 1 else 'signals'}{so_far}, {need}"
    ahead = _count(reading.horizon)
    if measured < queries.FEW_SIGNALS:
        return f"{measured} of {total:,} signals can be measured over {ahead}, {need}"
    return (
        f"many of the {measured:,} signals are within {ahead} of one another. Together they tell "
        f"as much as {math.floor(separate)} separate, {need}"
    )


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


def _edge(value: float) -> str:
    return f"{value:.2f}" if math.isfinite(value) else _NONE


def _side(value: float, error: float, against: float = 0.0) -> int:
    """Which side of ``against`` all of a 95% range is on: 1 above, -1 below, 0 where it holds it
    or is not known. Only a range on one side is a clear difference."""
    return int(value - against > error) - int(against - value > error)


def _range(value: float, error: float, decimals: int) -> str:
    """A 95% range, with the decimals that show a range on one side of zero to be so."""
    if not (math.isfinite(value) and math.isfinite(error)):
        return _NONE
    ends = value - error, value + error
    while _side(value, error) and _percent(0.0, decimals) in (
        shown := [_percent(end, decimals) for end in ends]
    ):
        decimals += 1
    shown = [_percent(end, decimals) for end in ends]
    return " to ".join(shown)


def _edge_range(value: float, error: float) -> str:
    """A 95% range of MFE ÷ MAE, which is never below zero."""
    if not (math.isfinite(value) and math.isfinite(error)):
        return _NONE
    return f"{_edge(max(0.0, value - error))} to {_edge(value + error)}"


_CANNOT_TELL = "Can’t tell from these signals"


def _compared(difference: float, error: float, decimals: int) -> ui.Finding:
    """What a difference from the average bar says, with where it likely is."""
    side, likely = _side(difference, error), _range(difference, error, decimals)
    if not side:
        more = "" if likely == _NONE else f"any difference is likely {likely}"
        return ui.Finding(_CANNOT_TELL, more, clear=False)
    way = "Higher" if side > 0 else "Lower"
    return ui.Finding(f"{way} than after the average bar", f"difference {likely}")


def _compared_edge(ours: float, theirs: float, error: float) -> ui.Finding:
    """What the signals' MFE ÷ MAE says against the average bar's."""
    if not math.isfinite(ours):
        return ui.Finding("Price never went against these signals")
    side, likely = _side(ours, error, theirs), _edge_range(ours, error)
    usual = f"average bar’s {_edge(theirs)}"
    if not side:
        return ui.Finding(_CANNOT_TELL, f"ratio likely {likely}, {usual}", clear=False)
    way = "More" if side > 0 else "Less"
    return ui.Finding(f"{way} favorable than the average bar", f"ratio {likely}, {usual}")


_SEPARATE = "signals close together share bars and count as fewer"
_ALONE = "every bar has a signal, so there is no other to compare with"
_LINES = (
    "Shaded: 95% range. Can’t tell where it holds the dashed average bar; filled dot: it does not"
)
_LINE_ALONE = "Shaded: 95% range"
_RIGHT_END = (
    "Judge by the right end: the more lengths you compare, the likelier one differs by luck"
)


def _average_bar_hint(sample: str) -> str:
    """What the average bar is and, where not all bars are read, which ``sample`` stands for them."""
    return ui.tip(
        "Every bar of the run on average, with a signal or without",
        *([f"Worked out from {sample}"] if sample else []),
    )


def _one_in(reading: _Reading) -> str:
    """Which bars the average bar's change is taken over, where that is not all of them."""
    every = _every(reading)
    return "" if every == 1 else f"one in every {every} bars"


def _at_random(reading: _Reading) -> str:
    """Which bars its MFE and MAE, and the distribution, are of, where that is not all of them."""
    return "" if _bars(reading) is not None else "a random sample of its bars"


def _change(
    reading: _Reading,
    summary: pd.DataFrame,
    average: pd.DataFrame,
    alone: bool,
    key: str,
) -> None:
    """The average price change bar by bar."""
    lengths = queries.signal_lengths(reading.horizon)
    if not alone:
        # An average bar taken over some of the bars is off by a little too.
        usual_error = average["change_error"].reindex(lengths)
        off = np.interp(summary.index, lengths, usual_error)
        summary = summary.assign(change_error=np.hypot(summary["change_error"], off))
    chosen, error = summary.iloc[-1], summary["change_error"].iloc[-1]
    difference = chosen["change"] - average["change"].iloc[-1]
    decimals = _decimals(error)
    ui.section_header(
        "Average price change after a signal",
        ui.Finding(_range(chosen["change"], error, decimals), _ALONE, clear=False)
        if alone
        else _compared(difference, error, decimals),
        level=3,
        explanation=ui.tip(
            "From the next bar’s open to the open that many bars later",
            _LINE_ALONE if alone else _LINES,
            *([] if alone else [_RIGHT_END]),
        ),
    )
    st.plotly_chart(
        charts.signal_path(
            summary["change"],
            summary["change_error"],
            average["change"].iloc[: 0 if alone else None],
            form=f".{decimals}%",
            times=[_lasts(reading, n) for n in summary.index],
            clear=None if alone else _side(difference, error) != 0,
            favorable="down" if reading.choice.sells else None,
        ),
        key=f"{key}_change",
        theme=None,
    )
    rows = []
    for n in lengths:
        ours, usual = summary["change"][n], average["change"][n]
        off = summary["change_error"][n]
        rows.append(
            [
                ui.Figure(_count(n), _lasts(reading, n)),
                _percent(ours, decimals),
                _NONE if alone else _percent(usual, decimals),
                _NONE
                if alone
                else ui.Figure(
                    _range(ours - usual, off, decimals), clear=_side(ours - usual, off) != 0
                ),
            ]
        )
    with ui.folded_table(f"{key}_change_table"):
        ui.figure_table(
            ["After signal", "With signal", "Average bar", "Difference"],
            rows,
            chosen=len(lengths) - 1,
            hints={
                "Difference": ui.tip("With signal minus average bar, 95% range", _BOLD),
                "Average bar": _average_bar_hint(_one_in(reading)),
            },
        )


_BOLD = "Bold: a clear difference, as zero is outside the range"


def _excursions(
    reading: _Reading,
    summary: pd.DataFrame,
    average: pd.DataFrame,
    alone: bool,
    key: str,
) -> None:
    """How far price went the signals' way over how far it went against it, bar by bar."""
    if not alone:
        edge_error = np.hypot(summary["edge_error"], average["edge_error"])
        summary = summary.assign(edge_error=edge_error)
    ours, error = summary["edge"].iloc[-1], summary["edge_error"].iloc[-1]
    theirs = average["edge"].iloc[-1]
    ui.section_header(
        "MFE ÷ MAE after a signal",
        ui.Finding(_edge_range(ours, error), _ALONE, clear=False)
        if alone
        else _compared_edge(ours, theirs, error),
        level=3,
        explanation=ui.tip(
            "How far price went the signals’ way, over how far it went against them",
            "Maximum favorable and adverse excursion, averaged, from the next bar’s open",
            _LINE_ALONE if alone else _LINES,
            "The ratio is compared, not the sizes: busy hours move more both ways",
        ),
    )
    if summary["edge"].notna().any():
        st.plotly_chart(
            charts.signal_path(
                summary["edge"],
                summary["edge_error"],
                average["edge"].iloc[: 0 if alone else None],
                form=".2f",
                times=[_lasts(reading, n) for n in summary.index],
                clear=None if alone else _side(ours, error, theirs) != 0,
                favorable="up" if reading.choice.sells else None,
            ),
            key=f"{key}_excursions",
            theme=None,
        )
    else:
        st.empty()
    # Two decimals, or a third where the first length moves less than they can tell apart.
    decimals = 3 if summary[["mfe", "mae"]].iloc[0].min() < 0.001 else 2
    lengths = queries.signal_lengths(reading.horizon)
    ratio = "MFE ÷ MAE"
    rows = []
    for n in lengths:
        edge, off, usual = summary["edge"][n], summary["edge_error"][n], average["edge"][n]
        rows.append(
            [
                ui.Figure(_count(n), _lasts(reading, n)),
                _percent(summary["mfe"][n], decimals, signed=False),
                _percent(summary["mae"][n], decimals, signed=False),
                ui.Figure(_edge_range(edge, off), clear=not alone and _side(edge, off, usual) != 0),
                _NONE if alone else _edge(usual),
            ]
        )
    with ui.folded_table(f"{key}_excursions_table"):
        ui.figure_table(
            ["After signal", "MFE", "MAE", ratio, "Average bar"],
            rows,
            chosen=len(lengths) - 1,
            hints={
                ratio: ui.tip(
                    "Average MFE ÷ average MAE, 95% range",
                    "Bold: a clear difference, as the average bar’s is outside the range",
                ),
                "Average bar": _average_bar_hint(_at_random(reading)),
            },
        )


def _spread(
    reading: _Reading, windows: queries.Windows, usual: np.ndarray, rises: str, key: str
) -> None:
    """How the price changes behind the averages lie, against ``usual``, those after all bars."""
    signals = windows.changes[windows.measured, -1]
    sample = ", a random sample of them" if _at_random(reading) else ""
    # The medians to as many decimals as tell them apart from the changes around them.
    decimals = _decimals(float(np.subtract(*np.quantile(signals, [0.55, 0.45]))))
    ui.section_header(
        "Distribution of price changes after a signal",
        ui.Finding(
            f"Median {_percent(np.median(signals), decimals)} with signal",
            f"{_percent(np.median(usual), decimals)} over all bars" if len(usual) else "",
        ),
        level=3,
        explanation=ui.tip(
            f"The share of signals by how far price had moved {_count(reading.horizon)} later",
            *([f"Outline: all bars, with a signal or without{sample}"] if len(usual) else []),
            rises,
            "Average far from the median: a few large moves pull it",
        ),
    )
    st.plotly_chart(
        charts.signal_distribution(queries.distribution(signals, usual), compared=len(usual) > 0),
        key=f"{key}_spread",
        theme=None,
    )


def _by_period(periods: pd.DataFrame, unit: str, *, sells: bool) -> ui.Finding:
    """In how many of the periods with enough signals price did what the signals want against the
    average bar, and in how many the difference is clear, either way."""
    wanted, other = (-1, "higher") if sells else (1, "lower")
    way = "Lower" if sells else "Higher"
    sides = [_side(*row) for row in periods[["difference", "error"]].itertuples(index=False)]
    clear, against = sides.count(wanted), sides.count(-wanted)
    went = int((wanted * periods["difference"] > 0).sum())
    if not clear and not against:
        return ui.Finding(
            f"Can’t tell in any of the {len(periods)} {unit}s",
            f"{way.lower()} than the average bar in {went}",
            clear=False,
        )
    return ui.Finding(
        f"{way} than the average bar in {went} of {len(periods)} {unit}s",
        f"clearly in {clear or 'none'}" + (f", clearly {other} in {against}" if against else ""),
    )


def _in_all(row: pd.Series, decimals: int) -> ui.Finding:
    """What the signals added up say. Not how much that is: a sum over windows that overlap reads
    as a profit nobody could have made."""
    if row["separate"] < queries.FEW_SIGNALS:
        return ui.Finding("Too few to judge", clear=False)
    return _compared(row["difference"], row["error"], decimals)


def _over_time(
    reading: _Reading, windows: queries.Windows, until: pd.DataFrame, enough: np.ndarray, key: str
) -> None:
    """Whether the signals were followed by more or less than the average bar all along."""
    facts, (since, _) = reading.facts, _spans(reading)
    title = "Price change vs average bar, added up over time"
    line = queries.over_time(windows, until, enough)
    if line.empty:
        ui.section_header(
            title,
            ui.Finding(
                "No signal has enough of the run before it to know its average bar", clear=False
            ),
            level=3,
        )
        return
    first_bar = facts["first_bar"] if pd.isna(since) else since
    periods = queries.calendar_periods(
        first_bar,
        facts["last_bar"],
        tz.NAME,
        functools.partial(queries.separate_by_period, windows, windows.measured & enough),
        queries.FEW_SIGNALS,
    )
    rows = queries.period_differences(windows, until, enough, periods)
    ts, decimals = pd.DatetimeIndex(line["ts"]), _decimals(rows["error"].iloc[-1])
    first, last = periods.of(ts[[0, -1]])
    # The run can end, or start, well within a period.
    span = (
        max(periods.edges[first], first_bar),
        min(periods.edges[last + 1], facts["last_bar"] + interval_to_timedelta(reading.timeframe)),
    )
    # The two charts are about as tall as the table beside them, with their own heads.
    height = min(300, max(200, (_ROW_HEIGHT * len(rows) - 100) // 2))
    with st.container(key="librae_signal_over_time"):
        figures, table = st.columns([3, 2]) if periods.unit else (st.container(), None)
    sells = bool(reading.choice.sells)
    with figures:
        ui.section_header(
            title,
            _in_all(rows.iloc[-1], decimals),
            level=3,
            explanation=ui.tip(
                "Each signal’s price change less the average bar’s until then, added up",
                "A steady slope: the difference was there all along. A steep stretch: only then",
                "Until then: only what had already happened when the signal came",
                "Not a return: nearby signals share bars, and trading costs are left out",
            ),
        )
        st.plotly_chart(
            charts.signal_total(
                ts,
                line["total"],
                span,
                decimals=decimals,
                height=height,
                favorable="down" if sells else None,
            ),
            key=f"{key}_over_time",
            theme=None,
        )
        _each_period(rows[:-1], periods, span, decimals, height, sells, key)
    if table is not None:
        with table:
            _period_table(reading, rows[:-1], periods.unit, decimals)


def _each_period(
    rows: pd.DataFrame,
    periods: queries.Periods,
    span: charts.Span,
    decimals: int,
    height: int,
    sells: bool,
    key: str,
) -> None:
    """The average difference of each period with enough signals."""
    few, unit = queries.FEW_SIGNALS, periods.unit
    title = f"Price change vs average bar, by {unit or 'period'}"
    if not unit:
        ui.section_header(
            title,
            ui.Finding("Too few signals to compare one period with another", clear=False),
            level=3,
            explanation=ui.tip(
                "The same differences, averaged over each month, quarter or year",
                f"Shown once half of the periods with signals, and two or more, have {few} "
                f"separate ones: {_SEPARATE}",
            ),
        )
        return
    each = rows.assign(
        starts=periods.edges[:-1].map(lambda ts: max(ts, span[0])),
        ends=periods.edges[1:].map(lambda ts: min(ts, span[1])),
    )
    each = each[each["separate"] >= few]
    clear = [_side(row.difference, row.error) != 0 for row in each.itertuples()]
    likely = [_range(row.difference, row.error, decimals) for row in each.itertuples()]
    ui.section_header(
        title,
        _by_period(each, unit, sells=sells),
        level=3,
        explanation=ui.tip(
            f"The same differences, averaged over each {unit}",
            "Dark: a clear difference, though about 1 in 20 is by luck. Pale: can’t tell",
            "Thin lines: 95% range",
            f"No bar under {few} separate signals: {_SEPARATE}",
        ),
    )
    st.plotly_chart(
        charts.signal_periods(
            each.assign(clear=clear, likely=likely),
            span,
            decimals=decimals,
            height=height,
            favorable="down" if sells else None,
        ),
        key=f"{key}_periods",
        theme=None,
    )


def _period_table(reading: _Reading, rows: pd.DataFrame, unit: str, decimals: int) -> None:
    """The figures of each period; the finding above the first chart is over all of them."""
    ui.section_header(
        f"Difference by {unit}",
        level=3,
        explanation=ui.tip(
            f"By {unit}: the shortest period of which at least half have {queries.FEW_SIGNALS} "
            "separate signals",
            f"Separate: {_SEPARATE}",
            f"Months and quarters are used up to {queries.MOST_PERIODS} rows",
        ),
    )
    name, sample = "Difference", _one_in(reading)
    likely = "95% range"
    table = []
    for row in rows.rename(columns={"count": "signals"}).itertuples():
        told = row.separate >= queries.FEW_SIGNALS
        table.append(
            [
                row.Index,
                f"{row.signals:,.0f}",
                ui.Figure(
                    _percent(row.difference, decimals), clear=_side(row.difference, row.error) != 0
                )
                if told
                else _NONE,
                _range(row.difference, row.error, decimals)
                if told
                else "Too few signals"
                if row.signals
                else _NONE,
            ]
        )
    ui.figure_table(
        [unit.title(), "Signals", name, likely],
        table,
        hints={
            name: ui.tip(
                "Price change less the average bar’s until then, on average",
                "Below zero: price rose less, or fell more, than after the average bar",
                _BOLD,
                *([f"Average bar: worked out from {sample}"] if sample else []),
            )
        },
    )


def _choose_row(key: str, table: str, listed: pd.DatetimeIndex, marked: list[int]) -> None:
    """Take the chart to the row clicked. A click on the chosen row would leave none chosen, so
    ``_list`` then marks it again.

    The browser also sends the row the page itself ``marked`` with the reader's next action, as
    if it were clicked. To go to it would put a new chart in place of the one they are using.
    """
    rows = st.session_state[table]["selection"]["rows"]
    if rows and rows != marked and rows[0] < len(listed):
        _choose_signal(key, listed[rows[0]])


def _list_page(reading: _Reading, total: int) -> int:
    """The heading of the list, with the choice of its page where it has several."""
    if total <= LIST_ROWS:
        ui.section_header("All signals", ui.Finding("Newest first", clear=False), level=3)
        return 1
    pages = -(-total // LIST_ROWS)
    kept, page = st.session_state.get(_PAGE_KEY, (None, 1))
    widget = f"librae_signal_page_{reading.key}"
    # The field's own state goes when the other section is shown.
    page = st.session_state.get(widget, page if kept == reading.key else 1)
    st.session_state[widget] = min(page, pages)
    with st.container(horizontal=True, vertical_alignment="center", key="librae_signal_pages"):
        ui.section_header("All signals", inline=True, level=3)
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
            f"{first + 1:,}–{min(first + LIST_ROWS, total):,} of {total:,}, newest first",
            ui.tip("A click on a column’s name sorts this page"),
        )
    st.session_state[_PAGE_KEY] = (reading.key, page)
    return page


@_keeps(_of_windows)
def _listed(reading: _Reading, first: int, last: int) -> queries.Windows:
    """The windows of the signals from one place to another, such as a page of the list."""
    return _windows(reading, _fired(reading)[first:last])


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
            pending = [_later(reading, _listed, first, last)]
        if not pending or _done(*pending):
            try:
                windows = pending[0].result() if pending else _listed(reading, first, last)
                pending = []
            except Exception:
                _let_go(reading, _listed, first, last)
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
        height="content" if len(rows) <= _LIST_SHOWN else _LIST_HEIGHT,
        hide_index=True,
        placeholder="",
        key=table,
        on_select=lambda: _choose_row(reading.key, table, listed, marked),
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
    price = ui.price_format(windows.rows["start_price"], windows.rows["end_price"])
    column = st.column_config
    return {
        "number": column.NumberColumn("No.", width=70, format="%,d", help="1 is the oldest signal"),
        "ts": column.DatetimeColumn(
            "Signal", width=tz.TABLE_WIDTH, format=tz.TABLE_FORMAT, timezone=tz.NAME
        ),
        "start_price": column.NumberColumn(
            "Next bar’s open", format=price, help="The earliest price a trade could get"
        ),
        "end_price": column.NumberColumn(
            f"Price {_count(reading.horizon)} later"
            + ("" if reading.mode == "backtest" else ", or now"),
            format=price,
            help="The open that many bars after the next bar’s"
            + ("" if reading.mode == "backtest" else ". Until then, the last close"),
        ),
        "change": column.NumberColumn("Change", format="%+.2f%%"),
        "range": column.NumberColumn(
            "Highest − lowest",
            format="%.2f%%",
            help="How far apart the highest and lowest price on the way were",
        ),
        "note": column.TextColumn("Note", width=130),
    }
