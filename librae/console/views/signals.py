"""A run's signals against the bars it stored: what price did after them, and after the average bar."""

from __future__ import annotations

import copy
import functools
import math
import time
from collections.abc import Callable, Iterable
from concurrent.futures import Future, wait
from dataclasses import dataclass, field, replace
from itertools import pairwise
from typing import Literal

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import psycopg2
import streamlit as st
from psycopg2.errors import QueryCanceled

from librae.console import charts, common, db, queries, tz, ui
from librae.core.calendar_periods import MOST_PERIODS, Periods, calendar_periods
from librae.core.signal_effect import (
    FEW_SIGNALS,
    EffectAt,
    SignalEffect,
    bars_after,
    contract_changes,
    differences_between,
    length_step,
    measure_run_signals,
    signal_bars,
    signal_lengths,
    signal_sides,
)
from librae.core.signal_strength import FEWEST_SIGNALS, StrengthAt, measure_run_strength
from librae.core.trading_calendar import ALWAYS_OPEN_CALENDAR
from librae.core.utils import interval_to_timedelta
from librae.db.signal_effects import load_signal_effect
from librae.db.signal_strength import load_signal_strength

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
_SIGNALS, _EFFECTIVENESS, _STRENGTH = "Signals", "Effectiveness", "Strength"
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
    """The signals one symbol recorded, apart as ``signal_sides`` tells them."""
    found = []
    for row in recorded.itertuples():
        counts = (row.positive, row.negative)
        for side, sells in signal_sides(row.signal_type, *counts, long=long, short=short):
            name = row.signal_type.title()
            if sells is not None:
                name += " (sell)" if sells else " (buy)"
            mixed = sells is None and long and short
            found.append(Choice(row.signal_type, side, name, sells=sells, mixed=mixed))
    return found


class _Unmeasured(Exception):
    """Why a run's signals are not measured, in words for the page's reader."""

    def __init__(self, why: str, instead: str) -> None:
        super().__init__(why)
        self.why = why
        self.instead = instead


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
        # An earlier hold and what was measured in it, by the key its answer has.
        self.earlier: dict[str, tuple[_Held, object]] = {}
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

    def answers(self) -> dict[str, Future]:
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
        for signals, measured in self.answers().items():
            if measured.done() and measured.exception() is None:
                self.earlier.pop(signals, None)  # so that the newest come last
                self.earlier[signals] = (before, measured.result())
        for signals in list(self.earlier)[:-_MOST_EARLIER]:
            del self.earlier[signals]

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
    def graded(self) -> bool:
        """Whether these are entry signals that say how strong they are."""
        choice = self.choice
        return choice.signal_type == "entry" and not choice.mixed and bool(self.facts["graded"])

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
    default = bars_after(facts["median_held"])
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
                step=length_step(facts["median_held"]),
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
    """One of the page's sections. It draws again alone: the rest of the page does not depend
    on it, and has reads of its own that a change of section would wait for."""
    whole = st.session_state.pop(_WHOLE_KEY, False)
    if common.SIGNAL_VIEW_KEY in st.session_state:
        # Streamlit forgets the value of a control that is not drawn, as in the other section.
        st.session_state[common.SIGNAL_VIEW_KEY] = st.session_state[common.SIGNAL_VIEW_KEY]
    sections = [_SIGNALS, _EFFECTIVENESS, *([_STRENGTH] if reading.graded else [])]
    common.keep_valid(common.SIGNAL_SECTION_KEY, sections)
    section = st.radio(
        "Signal sections",
        sections,
        key=common.SIGNAL_SECTION_KEY,
        horizontal=True,
        label_visibility="collapsed",
    )
    changed = st.session_state.get(_SECTION_DRAWN_KEY) != section
    st.session_state[_SECTION_DRAWN_KEY] = section
    with st.container():
        if section == _EFFECTIVENESS:
            _all(reading)
        elif section == _STRENGTH:
            _strength(reading)
        elif _read_newest(reading):
            _list(reading, _price(reading))
        if changed:
            # What another section drew further down would stay until ``_go_on`` is done: the
            # new one is drawn over the old, part by part, so that the page is never empty.
            for _ in range(_MOST_PARTS):
                st.empty()
    if not whole:
        _go_on(reading, db.CACHE_SECONDS if changed else _STALE_SECONDS)


def _read_newest(reading: _Reading) -> bool:
    """Read what the parts of the list of signals share, once, so that a read that takes too long
    says so once. Says whether there is a signal to show."""
    with st.spinner("Reading the signals…"):
        if _fired(reading).empty:
            st.info("None of these signals falls on a bar this run stored and decided on.")
            return False
        _read_opening(reading)
        _newest(reading)
    return True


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
    changes = contract_changes(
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


def _every_bar(reading: _Reading) -> pd.DataFrame | None:
    """Every bar the run stored, or None where they are too many to measure while a reader waits.

    More than the page holds are read some at a time, as each row takes several times the memory
    until it is in the table that they add up to.
    """
    held, facts = _bars(reading), reading.facts
    if held is not None or facts["bars"] > queries.MOST_MEASURED:
        return held
    length = queries.MOST_BARS * interval_to_timedelta(reading.timeframe)
    parts = [
        db.query(
            queries.RUN_BARS_BETWEEN,
            (
                reading.run_id,
                reading.symbol,
                start,
                start + length - pd.Timedelta(microseconds=1),
                queries.MOST_BARS,
            ),
        )
        for start in pd.date_range(facts["first_bar"], facts["last_bar"], freq=length)
    ]
    return pd.concat(map(queries.oldest_first, parts), ignore_index=True)


@_keeps(lambda reading: (reading.symbol, reading.choice.signal_type))
def _signals(reading: _Reading) -> pd.DataFrame:
    """The signals of this type that the run recorded, of either sign."""
    which = (reading.run_id, reading.symbol, reading.choice.signal_type)
    return reading.read(queries.RUN_SIGNALS, which)


@_keeps(_of_signals)
def _fired(reading: _Reading) -> pd.DatetimeIndex:
    """The bars the signals were known on, oldest first."""
    since, _ = _spans(reading)
    side = reading.choice.side
    if reading.facts["bars"] <= queries.MOST_BARS:
        bars, signals = db.at_once(lambda: _bars(reading), lambda: _signals(reading))
        return signal_bars(bars, signals, side, since)
    which = (reading.run_id, reading.symbol, reading.choice.signal_type, side, side, since)
    return pd.DatetimeIndex(reading.read(queries.SIGNAL_BARS, which)["ts"])


def _windows(reading: _Reading, at: pd.DatetimeIndex) -> pd.DataFrame:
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
    return queries.read_windows(rows, changes)


@_keeps(_of_windows)
def _newest(reading: _Reading) -> pd.DataFrame:
    """The windows of the newest signals, back to at least the last one that has a whole window."""
    fired, count = _fired(reading), _NEWEST
    while True:
        windows = _windows(reading, fired[-count:])
        if windows["measured"].any() or count >= len(fired):
            return windows
        count *= 4


def _effect(reading: _Reading) -> SignalEffect:
    """What price did after the signals and after the average bar, at every number of bars later
    there is: as it was stored with the run, or else measured now from the run's bars."""
    choice = reading.choice
    if reading.mode == "backtest":
        # Not through ``reading.read``, which would keep an empty answer: a run's effects are
        # stored a while after the run.
        which = (reading.run_id, reading.symbol, choice.signal_type, choice.side)
        stored = load_signal_effect(*which, db.query)
        if stored is not None:
            return stored
    return _measured_now(
        reading,
        lambda bars, of_run: measure_run_signals(
            bars,
            _signals(reading),
            choice.side,
            sells=choice.sells,
            timeframe=reading.timeframe,
            **of_run,
        ),
    )


def _strengths(reading: _Reading) -> dict[int, StrengthAt]:
    """What price did after stronger signals and after weaker ones, by numbers of bars later: as it
    was stored with the run, or else measured now."""
    if reading.mode == "backtest":
        stored = load_signal_strength(reading.run_id, reading.symbol, db.query)
        if stored is not None:
            return stored
    return _measured_now(
        reading,
        lambda bars, of_run: measure_run_strength(
            bars, _signals(reading), sells=_unsigned_sells(reading), **of_run
        ),
    )


def _unsigned_sells(reading: _Reading) -> bool:
    """Whether the signals sell without a value below zero that says so."""
    return reading.choice.side == 0 and bool(reading.choice.sells)


def _measured_now[T](reading: _Reading, work: Callable[[pd.DataFrame, dict], T]) -> T:
    """What ``work`` gives for the run's bars and what else it needs to know of the run."""
    since, changes = _spans(reading)
    bars = _every_bar(reading)
    if bars is None:
        raise _Unmeasured(
            f"This run has more than {queries.MOST_MEASURED:,} bars, too many to measure while you "
            "wait",
            "Run the backtest again to have the figures saved with it. They follow a run just "
            "saved within a minute or so"
            if reading.mode == "backtest"
            else "A backtest over the same dates saves the figures with it",
        )
    held = reading.facts["median_held"]
    try:
        return work(bars, {"since": since, "contract_changes": changes, "median_held": held})
    except ValueError as error:
        raise _Unmeasured(f"The figures cannot be worked out: {error}", "") from error


def _count(bars: int) -> str:
    return "1 bar" if bars == 1 else f"{bars:,} bars"


def _lasts(reading: _Reading, bars: int) -> str:
    """How long that many bars are, short enough to stand beside their number."""
    text = queries.horizon_time(bars, reading.timeframe, reading.facts["calendar_id"])
    return text.removeprefix("about ").removesuffix(" of trading")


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
    measured = np.flatnonzero(newest["measured"])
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
    first = len(times) - (len(newest) - int(measured[-1]) if len(measured) else 1)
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
    (row,) = window.itertuples()
    finding = _outcome(row, reading)
    if resolution != reading.timeframe:
        size = f"each candle {queries.horizon_time(1, resolution, ALWAYS_OPEN_CALENDAR)}"
        finding = replace(finding, more=" · ".join(filter(None, (finding.more, size))))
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


def _outcome(row: object, reading: _Reading) -> ui.Finding:
    """What became of one signal, from its row of ``queries.read_windows``."""
    running = reading.mode != "backtest"
    if pd.isna(row.start_price):
        return ui.Finding("No bar after this signal yet" if running else "The run ended here")
    if row.crosses:
        return ui.Finding("Not measured", "the futures contract changed after it", clear=False)
    moved = _percent(row.end_price / row.start_price - 1, 2)
    if row.measured:
        return ui.Finding(f"{_count(reading.horizon)} later: {moved}")
    if running:
        return ui.Finding(f"So far: {moved}", "its last price is not known yet")
    return ui.Finding(f"Until the run ended: {moved}")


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
    _show(reading, reading.key, _effect, _answer)


def _show[T](
    reading: _Reading,
    name: str,
    work: Callable[[_Reading], T],
    draw: Callable[[_Reading, T], None],
) -> None:
    """Draw what ``work`` measures for a reading, held under a ``name``, once it is there."""
    held, key = reading.held, ("effect", name)
    pending = held.answers()[name] = held.later(key, lambda: work(reading))
    if not _done(pending):
        if name in held.earlier:
            before, found = held.earlier[name]
            draw(replace(reading, held=before), found)
        else:
            st.html(
                f'<p class="section-line measuring">Measuring {_recorded(reading):,} signals…'
                '<span class="more">the first time takes longest, and goes on while you look '
                "around</span></p>"
            )
        _look_again([pending])
        return
    if _failed(pending):
        held.let_go(key)  # the next refresh tries again
    try:
        found = pending.result()
    except _Unmeasured as error:
        ui.few_note("Not measured:", f"{error.why}. {error.instead}".strip())
        return
    held.earlier.pop(name, None)
    draw(reading, found)


def _answer(asked: _Reading, effect: SignalEffect) -> None:
    """What price did after the signals and after the average bar, at the number of bars later
    nearest to the one asked for that all there is to show is known at."""
    nearest = _nearest(asked, effect.at)
    reading, found = replace(asked, horizon=nearest), effect.at[nearest]
    rows = effect.by_bars.loc[:nearest]
    chosen = rows.iloc[-1]
    few = chosen["effective"] < FEW_SIGNALS
    # With a signal on every bar, the average bar is the signals themselves.
    own = rows["count"] == rows["all_count"]
    alone = own.iloc[-1]
    if alone:
        # Shorter windows can reach some last bars of the run without a signal. What is known of
        # those is how sure the difference from these few is, and not the average itself.
        errors = rows[["change_error", "edge_error"]].where(own)
        rows = rows.assign(**errors)
    view = _BY_BARS if few or alone else _view()
    if nearest != asked.horizon:
        _nearest_note(nearest, asked.horizon, list(effect.at))
    _coverage(reading, int(chosen["count"]), found, over_time=view == _BY_DATE)
    if few:
        ui.few_note("Too few to judge:", _too_few(reading, chosen, found))
        return
    key = f"signal_{reading.key}_{nearest}"
    if view == _BY_DATE:
        _over_time(reading, found.over_time, key)
        return
    change, excursions = st.container(key="librae_signal_answers").columns(2)
    with change:
        _change(reading, rows, alone, key)
    with excursions:
        _excursions(reading, rows, alone, key)
    _spread(reading, chosen, found, alone, key)


def _nearest(asked: _Reading, lengths: Iterable[int]) -> int:
    return min(lengths, key=lambda bars: (abs(bars - asked.horizon), bars))


def _nearest_note(nearest: int, asked: int, lengths: list[int]) -> None:
    """Say that the figures are of another number of bars than the reader entered."""
    text = ui.hint(
        f"Measured over {_count(nearest)}, not {asked:,}",
        ui.tip(
            "The figures here are worked out for some numbers of bars",
            f"For this run: {', '.join(f'{each:,}' for each in lengths)}",
            "The + and - beside the number go from one to the next",
            f"The {_SIGNALS} section follows each signal for the number entered",
        ),
    )
    more = "the nearest number of bars there are figures for"
    st.html(f'<p class="section-line">{text}<span class="more">{more}</span></p>')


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


def _recorded(reading: _Reading, known: int = 0) -> int:
    """How many of these signals the run recorded, whether they can be measured or not."""
    row = reading.facts
    signs = {1: row["positive"], -1: row["negative"]}
    count = signs.get(reading.choice.side, row["positive"] + row["negative"])
    # One stored as zero is of neither sign, and is among those ``known`` to be on a bar.
    return max(int(count), known)


def _coverage(reading: _Reading, measured: int, found: EffectAt, *, over_time: bool) -> None:
    """How many of the signals the figures cover and from when to when, with why the others are
    left out on hover; then which way the signals go and what the figures are not.

    ``over_time`` counts only the signals with enough of the run before them.
    """
    total = _recorded(reading, measured + found.crosses + found.ended)
    early = found.early if over_time else 0
    drawn, ends = measured - early, (found.first, found.last)
    count = f"All {total:,}" if drawn == total > 1 else f"{drawn:,} of {total:,}"
    text = f"{count} signal{'s' if total > 1 else ''}"
    if drawn:
        ends = found.over_time.index[[0, -1]] if over_time else ends
        text += ", {} to {}".format(*(f"{tz.local(ts):%Y-%m-%d}" for ts in ends))
    if missing := total - drawn:
        ahead = _count(reading.horizon)
        reasons = [
            (found.crosses, f"the futures contract changed by the end of the {ahead} after"),
            (
                found.ended,
                f"the run ended before the open after the {ahead}"
                if reading.mode == "backtest"
                else f"the open after the {ahead} is not known yet",
            ),
            (
                total - measured - found.crosses - found.ended,
                "on the same bar as another, or before the run’s first decision",
            ),
            (early, "too few bars came before to know the average bar"),
        ]
        why = [f"{each:,}: {reason}" for each, reason in reasons if each]
        text = ui.hint(text, ui.tip(f"{missing:,} left out", *why))
    way = {
        True: "sell signals, so a fall is favorable",
        False: "",
        None: _READ_AS_BUYS,
    }[reading.choice.sells]
    more = " · ".join(filter(None, (way, "price moves, not the strategy’s profit")))
    st.html(f'<p class="section-line">{text}<span class="more">{more}</span></p>')


_READ_AS_BUYS = "read as buys, as the run does not say which way they go"


def _too_few(reading: _Reading, chosen: pd.Series, found: EffectAt) -> str:
    """Why the signals cannot be judged yet, by whichever count falls short."""
    need, ahead = f"at least {FEW_SIGNALS} needed.", _count(reading.horizon)
    measured, others = int(chosen["count"]), int(chosen["all_count"] - chosen["count"])
    total = _recorded(reading, measured + found.crosses + found.ended)
    alike = math.floor(chosen["effective"])
    if total < FEW_SIGNALS:
        so_far = "" if reading.mode == "backtest" else " so far"
        return f"{total} {'signal' if total == 1 else 'signals'}{so_far}, {need}"
    if measured < FEW_SIGNALS:
        return f"{measured} of {total:,} signals can be measured over {ahead}, {need}"
    if 0 < others < measured:
        return (
            f"most bars have a signal. The {others:,} without one, which the signals are "
            f"compared with, tell as much over {ahead} as {alike} separate, {need}"
        )
    return (
        f"many of the {measured:,} signals are within {ahead} of one another. Together they tell "
        f"as much as {alike} separate, {need}"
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
    return text.lstrip("+-") if float(text.rstrip("%")) == 0 else text


def _edge(value: float, decimals: int = 2) -> str:
    return f"{value:.{decimals}f}" if math.isfinite(value) else _NONE


def _edge_change(value: float, decimals: int) -> str:
    """By how much one MFE ÷ MAE is above another, or below it."""
    if not math.isfinite(value):
        return _NONE
    text = f"{value:+.{decimals}f}"
    return text.lstrip("+-") if float(text) == 0 else text


def _side(value: float, error: float) -> int:
    """Which side of zero all of a 95% range is on: 1 above, -1 below, 0 where it holds zero or is
    not known. Only a range on one side is a clear difference."""
    return int(value > error) - int(-value > error)


def _ends[T: (float, pd.Series)](value: T, error: T, least: float = -math.inf) -> tuple[T, T]:
    """The two ends of a 95% range of what is never below ``least``."""
    return np.maximum(value - error, least), value + error


def _range(
    value: float,
    error: float,
    decimals: int,
    form: Callable[[float, int], str] = _percent,
    least: float = -math.inf,
) -> str:
    """A 95% range, with the decimals that show a range on one side of zero to be so."""
    if not (math.isfinite(value) and math.isfinite(error)):
        return _NONE
    ends = _ends(value, error, least)
    while _side(value, error) and form(0.0, decimals) in (
        shown := [form(end, decimals) for end in ends]
    ):
        decimals += 1
    shown = [form(end, decimals) for end in ends]
    return " to ".join(shown)


@dataclass(frozen=True)
class _Average:
    """An average after the signals beside that of every bar, by number of bars later, as its
    title, chart, hover text and table all give it.

    The 95% range is of the difference of the two, or of the average itself where every bar has a
    signal and it stands ``alone``. ``name`` is its column in ``SignalEffect.by_bars``, ``form`` how
    it reads, ``by`` how a difference does, and ``least`` what it is never below.
    """

    rows: pd.DataFrame
    name: str
    alone: bool
    decimals: int
    form: Callable[[float, int], str] = _percent
    by: Callable[[float, int], str] = _percent
    least: float = -math.inf

    def _at(self, bars: int) -> tuple[float, float, float]:
        """The average, the difference and how far the range goes either side."""
        columns = (self.name, f"all_{self.name}", f"{self.name}_error")
        ours, usual, error = (self.rows[column][bars] for column in columns)
        return ours, ours - usual, error

    def value(self, bars: int) -> str:
        return self.form(self.rows[self.name][bars], self.decimals)

    def usual(self, bars: int) -> str:
        return (
            _NONE if self.alone else self.form(self.rows[f"all_{self.name}"][bars], self.decimals)
        )

    def difference(self, bars: int) -> str:
        return _NONE if self.alone else self.by(self._at(bars)[1], self.decimals)

    def likely(self, bars: int) -> str:
        ours, difference, error = self._at(bars)
        if self.alone:
            return _range(ours, error, self.decimals, self.form, self.least)
        return _range(difference, error, self.decimals, self.by)

    def clear(self, bars: int) -> bool:
        _, difference, error = self._at(bars)
        return not self.alone and _side(difference, error) != 0

    def finding(self, bars: int) -> ui.Finding:
        likely = f"95% range {self.likely(bars)}"
        more = f"average bar {self.usual(bars)} · difference {self.difference(bars)}, {likely}"
        if self.alone:
            more = f"{likely} · {_ALONE}"
        return ui.Finding(f"{_count(bars)} later: {self.value(bars)}", more)

    def _hover(self, bars: int) -> str:
        """What is known besides the average, a line for each."""
        of = "95% range" if self.alone else "95% range of the difference"
        said = {"Difference": self.difference(bars), of: self.likely(bars)}
        return "".join(f"<br>{name}: {text}" for name, text in said.items() if text != _NONE)

    def chart(
        self, reading: _Reading, form: str, favorable: Literal["up", "down"] | None
    ) -> go.Figure:
        ours, error = self.rows[self.name], self.rows[f"{self.name}_error"]
        bars = self.rows.index
        return charts.signal_path(
            ours,
            _ends(ours, error, self.least if self.alone else -math.inf),
            self.rows[f"all_{self.name}"].iloc[: 0 if self.alone else None],
            form=form,
            times=[_lasts(reading, n) for n in bars],
            more=[self._hover(n) for n in bars],
            clear=None if self.alone else self.clear(bars[-1]),
            favorable=favorable,
        )


_SEPARATE = "signals close together share bars and count as fewer"
_ALONE = "every bar has a signal, so there is no other to compare with"
_LINES = (
    "Shaded: 95% range of the difference from the average bar, drawn around the signals’ line",
    "A clear difference only where the dashed line is outside the shade: filled dot, else hollow",
)
_LINE_ALONE = "Shaded: 95% range"
_RIGHT_END = (
    "Judge by the right end: the more lengths you compare, the likelier one differs by luck"
)
_RANGE = (
    "The range is wider where signals share bars (Newey-West method). With few signals it is "
    "still a little too narrow"
)
_AVERAGE_BAR = "Every bar of the run on average, with a signal or without"


def _change(reading: _Reading, rows: pd.DataFrame, alone: bool, key: str) -> None:
    """The average price change bar by bar."""
    decimals = _decimals(rows["change_error"].iloc[-1])
    average = _Average(rows, "change", alone, decimals)
    ui.section_header(
        "Average price change after a signal",
        average.finding(reading.horizon),
        level=3,
        explanation=ui.tip(
            "From the next bar’s open to the open that many bars later",
            *([_LINE_ALONE] if alone else [*_LINES, _RIGHT_END]),
            _RANGE,
        ),
    )
    st.plotly_chart(
        average.chart(reading, f".{decimals}%", "down" if reading.choice.sells else None),
        key=f"{key}_change",
        theme=None,
    )
    table = [
        [
            ui.Figure(_count(n), _lasts(reading, n)),
            average.value(n),
            average.usual(n),
            ui.Figure(average.difference(n), clear=average.clear(n)),
            average.likely(n),
        ]
        for n in signal_lengths(reading.horizon)
    ]
    with ui.folded_table(f"{key}_change_table"):
        ui.figure_table(
            ["After signal", "With signal", "Average bar", _DIFFERENCE, _LIKELY],
            table,
            chosen=len(table) - 1,
            hints={
                "Average bar": _AVERAGE_BAR,
                _DIFFERENCE: ui.tip("With signal minus average bar", _BOLD),
                _LIKELY: _likely_hint(alone),
            },
        )


_BOLD = "Bold: zero is outside the 95% range"
_DIFFERENCE, _LIKELY = "Difference", "95% range"


def _likely_hint(alone: bool, *difference: str) -> str:
    """What the range of a table's row is of, and about the ``difference`` where that is."""
    if alone:
        return ui.tip("95% range of the average itself", _RANGE)
    return ui.tip("95% range of the difference", *difference, _RANGE)


def _excursions(reading: _Reading, rows: pd.DataFrame, alone: bool, key: str) -> None:
    """How far price went the signals' way over how far it went against it, bar by bar."""
    average = _Average(rows, "edge", alone, 2, _edge, _edge_change, least=0.0)
    ui.section_header(
        "Average MFE ÷ average MAE after a signal",
        average.finding(reading.horizon)
        if math.isfinite(rows["edge"].iloc[-1])
        else ui.Finding("Price never went against these signals"),
        level=3,
        explanation=ui.tip(
            "How far price went the signals’ way, over how far it went against them",
            "Maximum favorable and adverse excursion, from the next bar’s open",
            *([_LINE_ALONE] if alone else _LINES),
            "The ratio is compared, not the sizes: busy hours move more both ways",
        ),
    )
    if rows["edge"].notna().any():
        st.plotly_chart(
            average.chart(reading, ".2f", "up" if reading.choice.sells else None),
            key=f"{key}_excursions",
            theme=None,
        )
    else:
        st.empty()
    # Two decimals, or a third where the first length moves less than they can tell apart.
    decimals = 3 if rows[["mfe", "mae"]].iloc[0].min() < 0.001 else 2
    ratio = "MFE ÷ MAE"
    table = [
        [
            ui.Figure(_count(n), _lasts(reading, n)),
            _percent(rows["mfe"][n], decimals, signed=False),
            _percent(rows["mae"][n], decimals, signed=False),
            average.value(n),
            average.usual(n),
            ui.Figure(average.likely(n), clear=average.clear(n)),
        ]
        for n in signal_lengths(reading.horizon)
    ]
    with ui.folded_table(f"{key}_excursions_table"):
        ui.figure_table(
            # No column for the difference itself: the table is as wide as its place without one.
            ["After signal", "MFE", "MAE", ratio, "Average bar", _LIKELY],
            table,
            chosen=len(table) - 1,
            hints={
                ratio: "Average MFE ÷ average MAE",
                "Average bar": _AVERAGE_BAR,
                _LIKELY: _likely_hint(
                    alone, "MFE ÷ MAE with signal minus the average bar’s", _BOLD
                ),
            },
        )


def _spread(reading: _Reading, chosen: pd.Series, found: EffectAt, alone: bool, key: str) -> None:
    """How the price changes behind the averages lie, against those after all bars."""
    # The medians to as many decimals as tell them apart from the changes around them.
    decimals = _decimals(found.middle)
    rises = f"Rose after {chosen['rises']:.0%} of the signals"
    if not alone:
        rises += f", and after {chosen['all_rises']:.0%} of all bars"
    ui.section_header(
        "Distribution of price changes after a signal",
        ui.Finding(
            f"Median {_percent(found.median, decimals)} with signal",
            "" if alone else f"{_percent(found.all_median, decimals)} over all bars",
        ),
        level=3,
        explanation=ui.tip(
            f"The share of signals by how far price had moved {_count(reading.horizon)} later",
            *([] if alone else ["Outline: all bars, with a signal or without"]),
            rises,
            "Average far from the median: a few large moves pull it",
        ),
    )
    st.plotly_chart(
        charts.signal_distribution(found.shares, compared=not alone),
        key=f"{key}_spread",
        theme=None,
    )


def _in_all(row: pd.Series, decimals: int) -> ui.Finding:
    """The average difference. Not what the signals add up to: a sum over windows that overlap
    reads as a profit nobody could have made."""
    if row["separate"] < FEW_SIGNALS:
        return ui.Finding("Too few to judge", clear=False)
    return ui.Finding(
        f"Average difference: {_percent(row['difference'], decimals)}",
        f"95% range {_range(row['difference'], row['error'], decimals)}",
    )


def _over_time(reading: _Reading, by_quarter: pd.DataFrame, key: str) -> None:
    """Whether the signals were followed by more or less than the average bar all along, from
    ``EffectAt.over_time``."""
    facts, (since, _) = reading.facts, _spans(reading)
    title = "Price change vs average bar, added up over time"
    if by_quarter.empty:
        ui.section_header(
            title,
            ui.Finding(
                "No signal has enough of the run before it to know its average bar", clear=False
            ),
            level=3,
        )
        return

    def compared(edges: pd.DatetimeIndex) -> pd.DataFrame:
        return differences_between(by_quarter, edges, reading.horizon)

    first_bar = facts["first_bar"] if pd.isna(since) else since
    periods = calendar_periods(
        first_bar,
        facts["last_bar"],
        tz.NAME,
        lambda each: compared(each.edges)["separate"].to_numpy(),
        FEW_SIGNALS,
    )
    whole = compared(periods.edges[[0, -1]]).iloc[0]
    rows = compared(periods.edges).set_axis(periods.labels or ["All"])
    ts, decimals = by_quarter.index, _decimals(whole["error"])
    first, last = periods.of(ts[[0, -1]])
    # The run can end, or start, well within a period.
    span = (
        max(periods.edges[first], first_bar),
        min(periods.edges[last + 1], facts["last_bar"] + interval_to_timedelta(reading.timeframe)),
    )
    # The two charts are about as tall as the table beside them, with their own heads.
    height = min(300, max(200, (_ROW_HEIGHT * (len(rows) + 1) - 100) // 2))
    with st.container(key="librae_signal_over_time"):
        figures, table = st.columns([3, 2]) if periods.unit else (st.container(), None)
    sells = bool(reading.choice.sells)
    with figures:
        ui.section_header(
            title,
            _in_all(whole, decimals),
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
                by_quarter[["count", "total"]].cumsum(),
                span,
                decimals=decimals,
                height=height,
                favorable="down" if sells else None,
            ),
            key=f"{key}_over_time",
            theme=None,
        )
        _each_period(rows, periods, span, decimals, height, sells, key)
    if table is not None:
        with table:
            _period_table(rows, periods.unit, decimals)


def _each_period(
    rows: pd.DataFrame,
    periods: Periods,
    span: charts.Span,
    decimals: int,
    height: int,
    sells: bool,
    key: str,
) -> None:
    """The average difference of each period with enough signals."""
    few, unit = FEW_SIGNALS, periods.unit
    title = f"Average price change vs average bar, by {unit or 'period'}"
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
        ui.Finding(f"Above zero in {(each['difference'] > 0).sum()} of {len(each)} {unit}s"),
        level=3,
        explanation=ui.tip(
            f"The same differences, averaged over each {unit}",
            "Thin lines: 95% range. Dark: zero is outside it, by luck in about 1 of 20. Pale: inside",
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


def _period_table(rows: pd.DataFrame, unit: str, decimals: int) -> None:
    """The figures of each period; the finding above the first chart is over all of them."""
    ui.section_header(
        f"Average difference by {unit}",
        level=3,
        explanation=ui.tip(
            f"By {unit}: the shortest period of which at least half have {FEW_SIGNALS} "
            "separate signals",
            f"Separate: {_SEPARATE}",
            f"Months and quarters are used up to {MOST_PERIODS} rows",
        ),
    )
    table = []
    for row in rows.rename(columns={"count": "signals"}).itertuples():
        told = row.separate >= FEW_SIGNALS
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
        [unit.title(), "Signals", _DIFFERENCE, _LIKELY],
        table,
        hints={
            _DIFFERENCE: ui.tip(
                "Price change less the average bar’s until then, on average",
                "Below zero: price rose less, or fell more, than after the average bar",
                _BOLD,
            ),
            _LIKELY: "95% range of the difference",
        },
    )


@common.says_when_unread("What stronger signals were followed by")
def _strength(reading: _Reading) -> None:
    """Whether stronger signals were followed by larger price changes, buys and sells together."""
    _show(reading, f"{reading.run_id}_{reading.symbol}_strength", _strengths, _strength_answer)


def _strength_answer(asked: _Reading, by_bars: dict[int, StrengthAt]) -> None:
    nearest = _nearest(asked, by_bars)
    reading, found = replace(asked, horizon=nearest), by_bars[nearest]
    if nearest != asked.horizon:
        _nearest_note(nearest, asked.horizon, list(by_bars))
    _strength_coverage(reading, found)
    if found.effective < FEWEST_SIGNALS:
        ui.few_note("Too few to judge:", _too_few_to_grade(reading, found))
        return
    key = f"signal_strength_{reading.run_id}_{reading.symbol}_{nearest}"
    if _both_ways(reading):
        levels, periods = st.container(key="librae_signal_levels").columns(2)
        with levels:
            _by_level(found, key)
        with periods:
            _up_minus_down(reading, found, key)
    slopes, forecasts = st.container(key="librae_signal_slopes").columns(2)
    with slopes:
        _by_slope(reading, by_bars, key)
    with forecasts:
        _forecasts(reading, by_bars, key)


def _both_ways(reading: _Reading) -> bool:
    return bool(reading.facts["positive"] and reading.facts["negative"])


def _all_recorded(reading: _Reading, known: int = 0) -> int:
    """How many signals of this type the run recorded, of either sign."""
    return max(int(reading.facts["positive"] + reading.facts["negative"]), known)


def _strength_coverage(reading: _Reading, found: StrengthAt) -> None:
    """How many of the signals the figures cover and from when to when, and what they compare."""
    total = _all_recorded(reading, found.count)
    text = f"All {total:,}" if found.count == total > 1 else f"{found.count:,} of {total:,}"
    text = f"{text} signal{'s' if total > 1 else ''}"
    if found.count:
        text += ", {} to {}".format(
            *(f"{tz.local(ts):%Y-%m-%d}" for ts in (found.first, found.last))
        )
    if missing := total - found.count:
        ahead = _count(reading.horizon)
        text = ui.hint(
            text,
            ui.tip(
                f"{missing:,} left out",
                f"The futures contract changed, or the run ended, by the open after the {ahead}",
                "Or on the same bar as another, or before the run’s first decision",
            ),
        )
    way = "buys and sells together" if _both_ways(reading) else ""
    if reading.choice.sells is None:
        way = _READ_AS_BUYS
    more = " · ".join(
        filter(
            None,
            (way, "price moves, not the strategy’s profit"),
        )
    )
    st.html(f'<p class="section-line">{text}<span class="more">{more}</span></p>')


def _too_few_to_grade(reading: _Reading, found: StrengthAt) -> str:
    need, ahead = f"at least {FEWEST_SIGNALS} needed.", _count(reading.horizon)
    total = _all_recorded(reading, found.count)
    if total < FEWEST_SIGNALS:
        so_far = "" if reading.mode == "backtest" else " so far"
        return f"{total} {'signal' if total == 1 else 'signals'}{so_far}, {need}"
    if found.count < FEWEST_SIGNALS:
        return f"{found.count} of {total:,} signals can be measured over {ahead}, {need}"
    return (
        f"many of the {found.count:,} signals are within {ahead} of one another. Together they "
        f"tell as much as {math.floor(found.effective)} separate, {need}"
    )


_LEVEL_NAMES = {
    3: ("Lowest", "Middle", "Highest"),
    4: ("Lowest", "Low", "High", "Highest"),
    5: ("Lowest", "Low", "Middle", "High", "Highest"),
}
_WHISKERS = "Thin lines: 95% range"
_ENDS = "Highest − lowest"


def _value(value: float) -> str:
    """A signal's value as the run stored it, to three digits."""
    text = f"{value:,.0f}" if abs(value) >= 1_000 else f"{value:.3g}"
    return "0" if float(text.replace(",", "")) == 0 else text


def _by_level(found: StrengthAt, key: str) -> None:
    """The average price change after weaker and after stronger signals."""
    levels, title = found.levels, "Average price change by signal level"
    if levels.empty:
        ui.section_header(
            title,
            ui.Finding("Too few signals to compare one level with another", clear=False),
            level=3,
            explanation=ui.tip(
                "The signals in groups of about equal size, by their value",
                f"Shown once three groups have {FEW_SIGNALS} separate signals each: {_SEPARATE}",
                "Signals of one value stay in one group",
            ),
        )
        return
    names = _LEVEL_NAMES[len(levels)]
    ends = levels["change"].iloc[-1] - levels["change"].iloc[0]
    decimals = _decimals(found.ends_error)
    difference = levels["change"] - found.usual
    rows = levels.assign(
        clear=[_side(*each) != 0 for each in zip(difference, levels["error"], strict=True)],
        likely=[_range(*each, decimals) for each in zip(difference, levels["error"], strict=True)],
        difference=difference,
    ).set_axis(names)
    ui.section_header(
        title,
        ui.Finding(
            f"{_ENDS}: {_percent(ends, decimals)}",
            f"95% range {_range(ends, found.ends_error, decimals)}",
        ),
        level=3,
        explanation=ui.tip(
            f"The run’s signals, sorted by their value into {len(levels)} groups of about equal size",
            "Lowest: the signal expects a fall. Highest: a rise",
            "A signal whose strength means something climbs from left to right",
            "Dark bar: clearly off the average bar. Pale: not clear. "
            f"{_WHISKERS} of that difference",
        ),
    )
    st.plotly_chart(
        charts.strength_levels(rows, found.usual, decimals=decimals),
        key=f"{key}_levels",
        theme=None,
    )
    cuts = [_value(each) for each in levels["up_to"].iloc[:-1]]
    spans = [f"up to {cuts[0]}", *(f"{a} to {b}" for a, b in pairwise(cuts)), f"above {cuts[-1]}"]
    table = [
        [
            ui.Figure(row.Index, span),
            _percent(row.change, decimals),
            ui.Figure(_percent(row.difference, decimals), clear=row.clear),
            row.likely,
        ]
        for row, span in zip(rows.itertuples(), spans, strict=True)
    ]
    clear = _side(ends, found.ends_error) != 0
    total = ui.Figure(_percent(ends, decimals), clear=clear)
    table.append([_ENDS, "", total, _range(ends, found.ends_error, decimals)])
    with ui.folded_table(f"{key}_levels_table"):
        ui.figure_table(
            ["Signal level", "With signal", _DIFFERENCE, _LIKELY],
            table,
            hints={
                "Signal level": "With the values the run stored: above zero to buy, below zero to sell",
                _DIFFERENCE: ui.tip(
                    f"Average change less the average bar’s, {_percent(found.usual, decimals)}",
                    _BOLD,
                ),
                _LIKELY: ui.tip("95% range of the difference", _RANGE),
            },
        )


def _up_minus_down(reading: _Reading, found: StrengthAt, key: str) -> None:
    """Whether buys were followed by more than sells all along, or only for a while."""
    unit, rows = found.unit, found.periods
    title = f"Average price change, up minus down signals, by {unit or 'period'}"
    if not unit:
        ui.section_header(
            title,
            ui.Finding("Too few signals to compare one period with another", clear=False),
            level=3,
            explanation=ui.tip(
                "Whether the difference lasted or came from a single period",
                f"Shown once half of the periods with signals, and two or more, have {FEW_SIGNALS} "
                f"separate ones each way: {_SEPARATE}",
            ),
        )
        return
    facts, (since, _) = reading.facts, _spans(reading)
    first_bar = facts["first_bar"] if pd.isna(since) else since
    past = facts["last_bar"] + interval_to_timedelta(reading.timeframe)
    starts = rows.index
    ends = starts + pd.DateOffset(months={"month": 1, "quarter": 3, "year": 12}[unit])
    form = {"month": "{0:%Y-%m}", "quarter": "{0:%Y} Q{0.quarter}", "year": "{0:%Y}"}[unit]
    rows = rows.assign(starts=starts, ends=ends).set_axis([form.format(ts) for ts in starts])
    rows["starts"], rows["ends"] = (
        rows["starts"].clip(lower=first_bar),
        rows["ends"].clip(upper=past),
    )
    drawn = rows[rows["separate"] >= FEW_SIGNALS]
    decimals = _decimals(drawn["error"].median())
    drawn = drawn.assign(
        clear=[_side(row.difference, row.error) != 0 for row in drawn.itertuples()],
        likely=[_range(row.difference, row.error, decimals) for row in drawn.itertuples()],
    )
    zone = "" if tz.NAME == "UTC" else f". Each {unit} is a UTC one"
    ui.section_header(
        title,
        ui.Finding(f"Above zero in {(drawn['difference'] > 0).sum()} of {len(drawn)} {unit}s"),
        level=3,
        explanation=ui.tip(
            "Whether the difference lasted or came from a single stretch",
            "Above the zero line: price did better after signals to buy than after those to sell",
            f"Dark bar: clear on its own, by luck in about 1 of 20. Pale: not clear. {_WHISKERS}",
            f"No bar under {FEW_SIGNALS} separate signals either way: {_SEPARATE}{zone}",
        ),
    )
    st.plotly_chart(
        charts.signal_periods(
            drawn,
            (rows["starts"].iloc[0], rows["ends"].iloc[-1]),
            decimals=decimals,
            height=charts.SIGNAL_HEIGHT,
            zero="No difference",
        ),
        key=f"{key}_periods",
        theme=None,
    )
    table = []
    for row in rows.itertuples():
        told = row.separate >= FEW_SIGNALS
        clear = told and _side(row.difference, row.error) != 0
        figures = [
            ui.Figure(_percent(row.difference, decimals), clear=clear),
            _range(row.difference, row.error, decimals),
        ]
        missing = [_NONE, "Too few signals" if row.count else _NONE]
        table.append(
            [row.Index, f"{rows['count'][row.Index]:,.0f}", *(figures if told else missing)]
        )
    with ui.folded_table(f"{key}_periods_table"):
        ui.figure_table(
            [unit.title(), "Signals", "Up − down", _LIKELY],
            table,
            hints={
                "Up − down": ui.tip(
                    "Average change after signals to buy, less that after signals to sell", _BOLD
                ),
                _LIKELY: ui.tip("95% range of the difference", _RANGE),
            },
        )


def _by_slope(reading: _Reading, by_bars: dict[int, StrengthAt], key: str) -> None:
    """How much more price rose after a stronger signal, by the number of bars later."""
    found, title = by_bars[reading.horizon], "Average price change per 1 SD of signal"
    if not math.isfinite(found.slope):
        ui.section_header(title, ui.Finding(_ALIKE, clear=False), level=3)
        return
    shown = {
        n: at
        for n, at in by_bars.items()
        if at.effective >= FEWEST_SIGNALS and math.isfinite(at.slope)
    }
    decimals = _decimals(found.slope_error)
    rows = pd.DataFrame(
        [
            {
                "slope": at.slope,
                "error": at.slope_error,
                "clear": _side(at.slope, at.slope_error) != 0,
                "after": f"{_count(bars)} ({_lasts(reading, bars)})",
                "shown": _percent(at.slope, own),
                "likely": _range(at.slope, at.slope_error, own),
            }
            for bars, at in shown.items()
            for own in (_decimals(at.slope_error),)
        ],
        index=[f"{n:,}" for n in shown],
    )
    ui.section_header(
        title,
        ui.Finding(
            f"{_count(reading.horizon)} later: {_percent(found.slope, decimals)}",
            f"95% range {_range(found.slope, found.slope_error, decimals)}",
        ),
        level=3,
        explanation=ui.tip(
            "How much more price rose when the signal was one standard deviation (SD) higher"
            if not _unsigned_sells(reading)
            else "How much more price fell when the signal to sell was one standard deviation (SD) "
            "stronger",
            f"1 SD: the signal’s typical swing, here {_value(found.spread)}",
            "Above the zero line: stronger signals were followed by more of what they expect",
            f"Filled dot: a clear difference. Hollow: not clear. {_WHISKERS}",
            _RIGHT_LENGTH,
        ),
    )
    st.plotly_chart(
        charts.strength_slopes(rows, decimals=decimals), key=f"{key}_slopes", theme=None
    )
    table = [
        [
            ui.Figure(_count(n), _lasts(reading, n)),
            ui.Figure(rows["shown"][label], clear=bool(rows["clear"][label])),
            rows["likely"][label],
        ]
        for n in by_bars
        if (label := f"{n:,}") in rows.index
    ]
    with ui.folded_table(f"{key}_slopes_table"):
        ui.figure_table(
            ["After signal", "Per 1 SD", _LIKELY],
            table,
            chosen=rows.index.get_loc(f"{reading.horizon:,}"),
            hints={
                "Per 1 SD": ui.tip(
                    "Above zero: stronger signals were followed by more of what they expect", _BOLD
                ),
                _LIKELY: _RANGE,
            },
        )


_ALIKE = "The signals that can be measured are all as strong"
_RIGHT_LENGTH = (
    "Judge by the bars you chose: the more lengths you compare, the likelier one differs by luck"
)


def _forecasts(reading: _Reading, by_bars: dict[int, StrengthAt], key: str) -> None:
    """Whether the strength would have forecast price better than the average so far."""
    found, title = by_bars[reading.horizon], "Out-of-sample R², added up over time"
    said = [
        "How much closer forecasts were with the signal than without it",
        "Without it: always the average change after the signals so far, the zero line",
        "Rising: the signal helped in that stretch. Falling: it hurt",
        "Each forecast uses only outcomes already known then. The first comes after a quarter of "
        f"the signals, and {FEW_SIGNALS} separate ones at least",
    ]
    if found.gained.empty:
        ui.section_header(
            title,
            ui.Finding(
                "Too few signals to judge forecasts" if found.spread else _ALIKE, clear=False
            ),
            level=3,
            explanation=ui.tip(*said),
        )
        return
    decimals = _decimals(found.r2_error)
    ui.section_header(
        title,
        ui.Finding(
            f"{_count(reading.horizon)} later: R² {_percent(found.r2, decimals)}",
            f"95% range {_range(found.r2, found.r2_error, decimals)}",
        ),
        level=3,
        explanation=ui.tip(
            *said,
            "A signal that means nothing ends a little below zero: estimating its worth adds error",
        ),
    )
    ends = (found.gained.index[0], found.gained.index[-1])
    st.plotly_chart(
        charts.strength_gained(found.gained, ends, decimals=decimals),
        key=f"{key}_forecasts",
        theme=None,
    )
    pointed = _both_ways(reading)
    table, chosen = [], 0
    for n, at in by_bars.items():
        if at.effective < FEWEST_SIGNALS:
            continue
        chosen = len(table) if n == reading.horizon else chosen
        own = _decimals(at.r2_error)
        row = [
            ui.Figure(_count(n), _lasts(reading, n)),
            ui.Figure(_percent(at.r2, own), clear=_side(at.r2, at.r2_error) > 0),
            _range(at.r2, at.r2_error, own),
        ]
        if pointed:
            sure = _side(at.hit - at.chance, at.hit_error) != 0
            hit, chance = (_percent(each, 1, signed=False) for each in (at.hit, at.chance))
            row += [ui.Figure(hit, clear=sure), chance]
        table.append(row)
    with ui.folded_table(f"{key}_forecasts_table"):
        ui.figure_table(
            ["After signal", "R²", _LIKELY, *(["Right way", "By chance"] if pointed else [])],
            table,
            chosen=chosen,
            hints={
                "R²": ui.tip(
                    "Share of the squared forecast error that the signal took away",
                    "Even useful signals take little: prices are mostly noise",
                    "Bold: all of the 95% range is above zero",
                ),
                _LIKELY: _RANGE,
                "Right way": ui.tip(
                    "How often price went the way the signal pointed, where it moved",
                    "Bold: clearly more or less often than by chance",
                ),
                "By chance": "How often it would have, had the signals pointed as often each way "
                "at random",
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
def _listed(reading: _Reading, first: int, last: int) -> pd.DataFrame:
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
    if len(windows) < last - first or page > 1:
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
    reading: _Reading, windows: pd.DataFrame, listed: pd.DatetimeIndex, last: int
) -> pd.DataFrame:
    """A row per signal of a page, newest first, whose prices are of ``windows`` as far as those go."""
    running = reading.mode != "backtest"
    rows = windows.set_index("ts").reindex(listed)
    known = rows["crosses"].notna()
    crosses = rows["crosses"].eq(True)
    begun = rows["start_price"].notna()
    # A window that is still open says how far price has come; one that never closes says nothing.
    told = rows["measured"].eq(True) | (running & ~crosses & begun)
    note = np.select(
        [~known, rows["measured"].eq(True), crosses, begun & running, np.full(len(rows), running)],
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


def _list_columns(reading: _Reading, windows: pd.DataFrame) -> dict[str, object]:
    price = ui.price_format(windows["start_price"], windows["end_price"])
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
