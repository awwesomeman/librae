"""A run's signals against the bars it stored: what price did after them, and after the average bar."""

from __future__ import annotations

import copy
import functools
import math
import threading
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
from streamlit.delta_generator import DeltaGenerator

from librae.console import charts, common, db, queries, tz, ui
from librae.core.signal_effect import (
    FEW_SIGNALS,
    STANDALONE_SIGNALS,
    EffectAt,
    SignalEffect,
    bars_after,
    contract_changes,
    differences_between,
    lengths_after,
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
# Set while the whole page is drawn, not its results alone.
_WHOLE_KEY = "librae_signal_whole"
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
# How many answers of before a live run went on are kept to show until they are measured again:
# signals have up to two each.
_MOST_EARLIER = 8
# The rows of a page of the list of signals, and its height, for eight of them and the header.
LIST_ROWS = 5_000
_LIST_HEIGHT = 9 * 35 + 2
# As many rows as fit in that height with the header; a shorter list ends at its last row.
_LIST_SHOWN = 9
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
# The same of a signal that no strategy traded, by its type.
_STANDALONE_HELP = {
    "buy": "A bar where a signal to buy fired. No strategy traded it",
    "sell": "A bar where a signal to sell fired. No strategy traded it",
    "value": "A bar with a value, which says neither to buy nor to sell",
}


@dataclass(frozen=True)
class Choice:
    """A run's signals that are measured together: all of a type, or those of one sign."""

    signal_type: str
    side: int  # the sign of their stored value, 0 for all of them
    label: str
    sells: bool | None = False  # None where it is not known
    mixed: bool = False
    graded: bool = False  # whether they say how strong they are

    @property
    def neutral(self) -> bool:
        """Whether they are values that do not say which way price is to go."""
        return self.signal_type == "value"

    @property
    def direction(self) -> str:
        """Which way they say to trade, in a word."""
        if self.mixed:
            return "Buys and sells mixed"
        if self.neutral or self.sells is None:
            return "Not stated"
        return "Sell" if self.sells else "Buy"

    @property
    def measure(self) -> str:
        """What they are compared by, in a word."""
        return "value" if self.neutral else "strength"


def choices(recorded: pd.DataFrame, *, long: bool, short: bool) -> list[Choice]:
    """The signals one symbol recorded, apart as ``signal_sides`` tells them."""
    found = []
    for row in recorded.itertuples():
        counts = (row.positive, row.negative)
        for side, sells in signal_sides(row.signal_type, *counts, long=long, short=short):
            name = row.signal_type.title()
            if sells is not None and row.signal_type not in STANDALONE_SIGNALS:
                name += " (sell)" if sells else " (buy)"
            mixed = sells is None and long and short
            graded = {1: row.positive_graded, -1: row.negative_graded}.get(side, row.graded)
            # The size of an exit is no forecast of price.
            graded = bool(graded) and row.signal_type != "exit" and not mixed
            found.append(Choice(row.signal_type, side, name, sells, mixed, graded))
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


def render(selected: common.Selection, controls: DeltaGenerator) -> None:
    """The run's signals, with the choices within the run in the ``controls`` of the page's head."""
    run = selected.run
    held = _held(run["run_id"], run["mode"])
    if held.recorded().empty:
        st.info("This run recorded no signals.")
        return
    with controls:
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
    signal_area, after_area = (st.container(width="content", key=key) for key in _PICKS)
    symbols = recorded["symbol"].unique().tolist()
    symbol = symbols[0]
    if len(symbols) > 1:
        symbol = st.selectbox(
            "Symbol",
            symbols,
            key=f"librae_signal_symbol_{run_id}",
            label_visibility="collapsed",
            width=common.head_width(*symbols),
        )
        ui.plain_field(run["timeframe"])
    else:
        ui.plain_field(f"{symbol}, {run['timeframe']}")
    recorded = recorded[recorded["symbol"] == symbol]
    facts = recorded.iloc[0]
    found = choices(recorded, long=bool(facts["long"]), short=bool(facts["short"]))
    choice = found[0]
    with signal_area:
        if len(found) > 1:
            labels = [each.label for each in found]
            picked = st.selectbox(
                "Signal",
                labels,
                key=f"librae_signal_choice_{run_id}_{symbol}",
                label_visibility="collapsed",
                width=common.head_width(*(f"Signal {each}" for each in labels)),
            )
            choice = found[labels.index(picked)]
        else:
            ui.plain_field(choice.label, "Signal")
    if pd.isna(facts["first_bar"]):
        return None
    # Those that there is all to know about.
    _, lengths = lengths_after(facts["median_held"], int(facts["bars"]))
    default = bars_after(facts["median_held"])
    key = f"librae_signal_after_{run_id}_{symbol}"
    if st.session_state.get(key) not in lengths:
        st.session_state[key] = min(lengths, key=lambda bars: abs(bars - default))
    named = {
        bars: f"{_count(bars)}, {_lasting(run['timeframe'], facts['calendar_id'], bars)}"
        for bars in lengths
    }
    with after_area:
        horizon = st.selectbox(
            "Bars after the signal",
            lengths,
            key=key,
            format_func=named.get,
            label_visibility="collapsed",
            width=common.head_width(*(f"After {each}" for each in named.values())),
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


# The fields of the page's head that say what they are of, as style.css has it.
_PICKS = ("librae_pick_signal", "librae_pick_after")


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS, key="librae_signal_results")
@common.says_when_unread("The signal measurements")
def _results(reading: _Reading) -> None:
    """The figures in short, the prices around one signal, then the averages over all of them.

    What takes long is measured on other threads from the start, and the prices do not wait for it.
    """
    whole = st.session_state.pop(_WHOLE_KEY, False)
    if not whole:
        common.keep_views()
    if _read_newest(reading):
        # What was stored with the run is there in a moment.
        wait(asked := _measure(reading).values(), timeout=PATIENCE)
        waits = not all(each.done() for each in asked)
        stats = st.empty()
        stats.html(ui.stats_html(_stats(reading, _figures(*_known(reading)))))
        with st.container(key="librae_signal_charts"):
            _price(reading)
            _averages(reading, stats)
        if waits:
            # Then the prices are drawn again too, whose signal is in one of the measured groups.
            _look_again([*asked])
    if not whole:
        _go_on(reading, _STALE_SECONDS)


def _read_newest(reading: _Reading) -> bool:
    """Read what the parts of the page share, once, so that a read that takes too long says so
    once. Says whether there is a signal to show."""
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
    return recorded.drop(columns=["last_bar", "bars", "recorded"]).assign(**signs)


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


class _Shared:
    """Every bar of a run, read once for the measurements that need it, which wait for it."""

    def __init__(self, reading: _Reading) -> None:
        self._reading = reading
        self._lock = threading.Lock()
        self._bars: pd.DataFrame | None = None

    def bars(self) -> pd.DataFrame:
        with self._lock:
            if self._bars is None:
                self._bars = _every_bar(self._reading)
        if self._bars is None:
            raise _Unmeasured(
                f"This run has more than {queries.MOST_MEASURED:,} bars, too many to measure while "
                "you wait",
                "Run the backtest again to have the figures saved with it. They follow a run just "
                "saved within a minute or so"
                if self._reading.mode == "backtest"
                else "A backtest over the same dates saves the figures with it",
            )
        return self._bars


def _effect(reading: _Reading, shared: _Shared) -> SignalEffect:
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
        shared,
        lambda bars, of_run: measure_run_signals(
            bars,
            _signals(reading),
            choice.side,
            sells=choice.sells,
            timeframe=reading.timeframe,
            **of_run,
        ),
    )


def _strengths(reading: _Reading, shared: _Shared) -> dict[int, StrengthAt]:
    """What price did after stronger signals and after weaker ones, by numbers of bars later: as it
    was stored with the run, or else measured now."""
    which = (reading.choice.signal_type, reading.choice.side)
    if reading.mode == "backtest":
        stored = load_signal_strength(reading.run_id, reading.symbol, *which, db.query)
        if stored is not None:
            return stored
    return _measured_now(
        reading,
        shared,
        lambda bars, of_run: measure_run_strength(bars, _signals(reading), *which, **of_run),
    )


def _measured_now[T](
    reading: _Reading, shared: _Shared, work: Callable[[pd.DataFrame, dict], T]
) -> T:
    """What ``work`` gives for the run's bars and what else it needs to know of the run."""
    since, changes = _spans(reading)
    bars, held = shared.bars(), reading.facts["median_held"]
    try:
        return work(bars, {"since": since, "contract_changes": changes, "median_held": held})
    except ValueError as error:
        raise _Unmeasured(f"The figures cannot be worked out: {error}", "") from error


def _works(reading: _Reading) -> dict[str, Callable[[_Reading, _Shared], object]]:
    """What there is to measure of these signals, by the name its answer is held under."""
    choice, works = reading.choice, {}
    if not (choice.mixed or choice.neutral):
        # Without a direction the average change of all of them says nothing, and where every bar
        # has a value there is no other bar to compare with.
        works[reading.key] = _effect
    if choice.graded:
        works[f"{reading.key}_strength"] = _strengths
    return works


def _measure(reading: _Reading) -> dict[str, Future]:
    """Start what is to be measured, unless it is there or under way."""
    held, shared = reading.held, _Shared(reading)
    for name, work in _works(reading).items():
        held.answers()[name] = held.later(
            ("effect", name), functools.partial(work, reading, shared)
        )
    return {name: held.answers()[name] for name in _works(reading)}


def _known(reading: _Reading) -> tuple[_Reading, dict[str, object]]:
    """What is measured by now, by the name of the work: of the reading, or while any of it is
    under way of the run as it was before it went on. Its hold is that of the reading given back,
    so that counts and dates are of the same time as the figures."""
    held, names = reading.held, {work.__name__: name for name, work in _works(reading).items()}
    known = {
        work: held.answers()[name].result()
        for work, name in names.items()
        if (asked := held.answers()[name]).done() and not asked.cancelled() and not _failed(asked)
    }
    earlier = {work: held.earlier[name] for work, name in names.items() if name in held.earlier}
    if len(known) < len(names) and len(earlier) == len(names):
        before = next(iter(earlier.values()))[0]
        if all(each is before for each, _ in earlier.values()):
            return replace(reading, held=before), {
                work: each for work, (_, each) in earlier.items()
            }
    return reading, known


def _count(bars: int) -> str:
    return "1 bar" if bars == 1 else f"{bars:,} bars"


def _lasting(timeframe: str, calendar_id: str, bars: int) -> str:
    """How long that many bars are, short enough to stand beside their number."""
    text = queries.horizon_time(bars, timeframe, calendar_id)
    return text.removeprefix("about ").removesuffix(" of trading")


def _lasts(reading: _Reading, bars: int) -> str:
    return _lasting(reading.timeframe, reading.facts["calendar_id"], bars)


def _choose_signal(key: str, ts: pd.Timestamp | None) -> None:
    """Choose a signal and take the chart to it."""
    st.session_state[_CHOSEN_KEY] = (key, ts)
    st.session_state[_JUMPS_KEY] = st.session_state.get(_JUMPS_KEY, 0) + 1


def _choose_date(key: str, times: pd.DatetimeIndex) -> None:
    """Show the first signal on the chosen date or after it: the field ends at the last one's."""
    day = pd.Timestamp(st.session_state[_DATE_KEY])
    midnight = day.tz_localize(tz.NAME, ambiguous=True, nonexistent="shift_forward")
    _choose_signal(key, times[int(times.searchsorted(midnight))])


def _pick_signal(key: str, times: pd.DatetimeIndex, at: int) -> None:
    """The ways to another signal than the one shown: those beside it, or a date's."""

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

    beside("Previous", at - 1, "chevron_left", "left")
    oldest, shown, newest = (tz.local(times[place]).date() for place in (0, at, -1))
    st.session_state[_DATE_KEY] = shown
    st.date_input(
        "Date: its first signal, or the next one after it",
        min_value=oldest,
        max_value=newest,
        format="YYYY-MM-DD",
        key=_DATE_KEY,
        on_change=_choose_date,
        args=(key, times),
        label_visibility="collapsed",
        width=120,
    )
    beside("Next", at + 1, "chevron_right", "right")


@st.fragment
@common.says_when_unread("The prices around the signals")
def _price(reading: _Reading) -> None:
    """The candles the reader dragged to, or those around one signal, over what the signals were
    worth where they say so; then the list of them all.

    It draws again alone for another signal: nothing else on the page is of one.
    """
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
    # It opens on the latest signal that all bars after it are known of.
    first = len(times) - (len(newest) - int(measured[-1]) if len(measured) else 1)
    at = first if ts is None else max(0, int(times.searchsorted(ts, side="right")) - 1)
    signal = times[at]
    if opened != chart:
        around = signal
        st.session_state[_OPENED_KEY] = (chart, around)
    candles, resolution, view = _candles(reading, around, request)
    step = interval_to_timedelta(resolution)
    drawn = (candles["ts"].iloc[0], candles["ts"].iloc[-1] + step)
    choice, values = reading.choice, None
    if choice.graded or choice.neutral:
        candles = _with_values(reading, candles, resolution, signal)
        values = (choice.measure.title(), choice.neutral)
    spec = charts.price_and_signals(
        candles,
        times[slice(*times.searchsorted(drawn))],
        signal,
        window=_window(reading, signal, drawn),
        breaks=_breaks(reading, candles["ts"], resolution),
        values=values,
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
    with st.container(key="librae_chart_of_price"):
        ui.chart_head(
            "Price around the signal",
            _outcome(reading, signal, resolution),
            explanation=ui.tip(
                f"Shaded: the {_count(reading.horizon)} counted after the signal chosen",
                "Click a signal, or use Previous, Next and the date. Drag to pan, scroll to zoom",
                *(
                    [
                        f"Below: the {choice.measure} of "
                        f"{'every bar' if choice.neutral else 'each signal'}, the last one where a "
                        "candle has several"
                    ]
                    if values
                    else ["Large arrow: the signal chosen. Small: others"]
                ),
                "Dashed line: the market opened again, or the futures contract changed",
            ),
            key="price",
            beside=lambda: _pick_signal(reading.key, times, at),
        )
        # Its height is held while a jump puts another chart in place, so the page does not move.
        with st.container(key="librae_signal_chart"):
            charts.show(spec, key=chart)
        ui.folded_table("price", lambda: _list(reading, signal))


def _outcome(reading: _Reading, signal: pd.Timestamp, resolution: str) -> ui.Headline:
    """What price did after one signal, from the bars its chart opens on, and what is known of
    the signal."""
    _, changes = _spans(reading)
    window = queries.measure_windows(
        _around(reading, signal),
        pd.DatetimeIndex([signal]),
        changes,
        reading.horizon,
        reading.timeframe,
    )
    (row,) = window.itertuples()
    facts = [
        ("Signal", f"{tz.local(signal):%Y-%m-%d %H:%M}"),
        ("Direction", reading.choice.direction),
    ]
    value = _value_of(reading, signal)
    if (reading.choice.graded or reading.choice.neutral) and value is not None:
        facts.append((reading.choice.measure.title(), _value(value) + _group_of(reading, value)))
    if resolution != reading.timeframe:
        facts.append(("Each candle", queries.horizon_time(1, resolution, ALWAYS_OPEN_CALENDAR)))
    running = reading.mode != "backtest"
    if pd.isna(row.start_price):
        said = "no bar after this signal yet" if running else "the run ended here"
        return ui.Headline(_NONE, said, tuple(facts), clear=False)
    if row.crosses:
        said = "not measured: the futures contract changed after it"
        return ui.Headline(_NONE, said, tuple(facts), clear=False)
    said = f"{_count(reading.horizon)} later"
    if not row.measured:
        said = "so far, its last price is not known yet" if running else "until the run ended"
    return ui.Headline(_percent(row.end_price / row.start_price - 1, 2), said, tuple(facts))


def _group_of(reading: _Reading, value: float) -> str:
    """Which of the groups that the averages compare a value is in, once those are measured."""
    by_bars = _known(reading)[1].get(_strengths.__name__)
    if not by_bars:
        return ""
    levels = by_bars[_nearest(reading, by_bars)].levels
    if levels.empty:
        return ""
    at = int(np.searchsorted(levels["up_to"].to_numpy()[:-1], value))
    return f", {_group_names(reading, len(levels))[at].lower()}"


@_keeps(_of_signals)
def _every_value(reading: _Reading) -> pd.Series:
    """What each signal was stored with, by the bar it was known on, where all bars are held."""
    signals, ts = _signals(reading), pd.DatetimeIndex(_bars(reading)["ts"])
    if reading.choice.side:
        signals = signals[np.sign(signals["signal_value"]) == reading.choice.side]
    values = pd.Series(signals["signal_value"].to_numpy(float), pd.DatetimeIndex(signals["ts"]))
    return _on_bars(values.sort_index(kind="stable"), ts)


def _on_bars(values: pd.Series, starts: pd.DatetimeIndex) -> pd.Series:
    """The last of the ``values`` within each bar, by its start."""
    at = starts.searchsorted(values.index, side="right") - 1
    values = values[at >= 0].set_axis(starts[at[at >= 0]])
    return values[~values.index.duplicated(keep="last")]


@_keeps(_of_signals)
def _values(reading: _Reading, start: pd.Timestamp, end: pd.Timestamp, seconds: int) -> pd.Series:
    """What the signals from ``start`` to ``end`` were stored with, by their time. A long run has
    only the last of every so many ``seconds``, as many as one candle."""
    if _bars(reading) is not None:
        found = _every_value(reading)[start:end]
    else:
        side = reading.choice.side
        which = (reading.run_id, reading.symbol, reading.choice.signal_type, side, side)
        rows = reading.read(
            queries.RUN_SIGNAL_VALUES, (seconds, queries.BUCKET_ORIGIN, *which, start, end)
        )
        found = pd.Series(rows["signal_value"].to_numpy(float), pd.DatetimeIndex(rows["ts"]))
    # A sell signal is stored below zero, and is as strong as it is far from it.
    return found if reading.choice.neutral else found.abs()


# So that every signal is on its own, as no bar is shorter.
_EACH = 1


def _value_of(reading: _Reading, signal: pd.Timestamp) -> float | None:
    """What one signal was stored with, by the bar it was known on."""
    step = interval_to_timedelta(reading.timeframe) - pd.Timedelta(microseconds=1)
    found = _values(reading, signal, signal + step, _EACH)
    return None if found.empty else float(found.iloc[-1])


def _with_values(
    reading: _Reading, candles: pd.DataFrame, resolution: str, signal: pd.Timestamp
) -> pd.DataFrame:
    """The candles with the last value within each and when that was; the chosen signal's own on
    the one that holds it."""
    starts, step = pd.DatetimeIndex(candles["ts"]), interval_to_timedelta(resolution)
    end = starts[-1] + step - pd.Timedelta(microseconds=1)
    seconds = _EACH if resolution == reading.timeframe else queries.bucket_seconds(resolution)
    found = _values(reading, starts[0], end, seconds)
    own = _value_of(reading, signal)
    if own is not None and starts[0] <= signal <= end:
        holds = starts[starts.searchsorted(signal, side="right") - 1]
        elsewhere = (found.index < holds) | (found.index >= holds + step)
        found = pd.concat([found[elsewhere], pd.Series([own], [signal])]).sort_index()
    at = _on_bars(pd.Series(found.index, found.index), starts)
    return candles.assign(
        value=_on_bars(found, starts).reindex(starts).to_numpy(),
        value_at=at.reindex(starts).to_numpy(),
    )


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


@dataclass(frozen=True)
class _Figure:
    """A chart of the page with its head and the table of its figures, as yet undrawn: the row at
    the top of the page has the same ``headline``. Without a ``chart``, ``instead`` says why."""

    title: str
    headline: ui.Headline
    explanation: str
    chart: Callable[[], go.Figure] | None = None
    columns: list[str] = field(default_factory=list)
    rows: list[list[str | ui.Figure]] = field(default_factory=list)
    chosen: int | None = None
    hints: dict[str, str] = field(default_factory=dict)
    instead: tuple[str, str] = ("", "")


# The figures that there are, by name, each worked out where it is shown.
_Figures = dict[str, Callable[[], _Figure]]


def _figures(reading: _Reading, known: dict[str, object]) -> _Figures:
    """The charts of what is ``known`` of a reading, without those that too few signals tell of."""
    figures: _Figures = {}
    effect, by_bars = known.get(_effect.__name__), known.get(_strengths.__name__)
    if effect is not None:
        figures |= _effect_figures(reading, effect)
    if by_bars is not None:
        figures |= _strength_figures(reading, by_bars)
    return figures


def _stats(reading: _Reading, figures: _Figures, unknown: str = "measuring…") -> list[ui.Stat]:
    """The row at the top of the page: the figure of each chart, and how many signals there are."""
    choice, by, stats = reading.choice, reading.choice.measure, []
    names = {} if choice.mixed else {"change": "Average price change"}
    if names:
        names |= {"ratio": "Average MFE ÷ MAE", "spread": "Share that rose"}
    if choice.neutral:
        names = {}
    if choice.graded:
        names["levels"] = f"Change by {by}"
        if choice.neutral:
            names["ranges"] = f"Range by {by}"
        names["forecasts"] = "Out-of-sample R²"
    for name, title in names.items():
        headline = ui.Headline("…" if unknown.endswith("…") else _NONE, unknown, clear=False)
        if name in figures:
            headline = figures[name]().headline
        if name == "spread" and headline.value not in ("…", _NONE):
            headline = replace(headline, of=headline.of.removeprefix(_ROSE))
        stats.append(ui.Stat(title, headline))
    fired = _fired(reading)
    dates = " to ".join(f"{tz.local(ts):%Y-%m-%d}" for ts in fired[[0, -1]])
    stats.append(ui.Stat("Signals", ui.Headline(f"{len(fired):,}", dates), _about(reading)))
    return stats


def _about(reading: _Reading) -> str:
    """What a signal is, which way these go, and how many the averages leave out."""
    choice = reading.choice
    said, *more = [_STANDALONE_HELP.get(choice.signal_type, _SIGNAL_HELP[0])]
    if choice.signal_type not in _STANDALONE_HELP:
        more = list(_SIGNAL_HELP[1:])
    if choice.sells:
        more = ["To sell, so a fall is favorable", *more[:1]]
    elif choice.sells is None and not choice.neutral:
        more = ["Read as buys, as the run does not say which way they go", *more[:1]]
    known_of, known = _known(reading)
    if (effect := known.get(_effect.__name__)) is not None:
        nearest = _nearest(known_of, effect.at)
        reading = replace(known_of, horizon=nearest)
        measured = int(effect.by_bars["count"][nearest])
        more += _left_out(reading, measured, effect.at[nearest])
    elif by_bars := known.get(_strengths.__name__):
        nearest = _nearest(known_of, by_bars)
        reading = replace(known_of, horizon=nearest)
        count = by_bars[nearest].count
        if missing := _recorded(reading, count) - count:
            more.append(
                f"{missing:,} left out of the averages: the run ended, or the futures contract "
                f"changed, within {_count(nearest)}; or a second one on a bar"
            )
    return ui.tip(said, *more)


def _left_out(reading: _Reading, measured: int, found: EffectAt) -> list[str]:
    """Why some of the signals are not in the averages, a line for each reason."""
    total, ahead = (
        _recorded(reading, measured + found.crosses + found.ended),
        _count(reading.horizon),
    )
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
    ]
    return [f"{each:,} not in the averages: {reason}" for each, reason in reasons if each]


@common.says_when_unread("The averages after the signals")
def _averages(reading: _Reading, stats: DeltaGenerator) -> None:
    """What price did after all the signals, against the average bar.

    Where the run has gone on, the page shows what it last said of the same reading until the new
    signals and bars are measured. Its counts and dates come from the same hold as its figures.
    """
    choice, held = reading.choice, reading.held
    if choice.mixed:
        # A rise after one is as good as a fall after another, so they cancel out.
        ui.few_note(
            "Long and short signals are mixed:",
            "their price changes cancel out. Store short signals as negative values to tell them "
            "apart.",
        )
        return
    if choice.neutral and not choice.graded:
        ui.few_note("Not measured:", f"{_ALIKE}.")
        return
    asked = _measure(reading)
    measured = _done(*asked.values())
    failed = {name: each.exception() for name, each in asked.items() if _failed(each)}
    for name in failed:
        held.let_go(("effect", name))  # the next refresh tries again
    of, known = _known(reading)
    if measured:
        for name in asked:
            held.earlier.pop(name, None)
    figures = _figures(of, known)
    unknown = "measuring…" if not measured else "not measured" if failed else "too few signals"
    stats.html(ui.stats_html(_stats(reading, figures, unknown)))
    for error in failed.values():
        if not isinstance(error, _Unmeasured):
            raise error
    if failed:
        error = next(iter(failed.values()))
        ui.few_note("Not measured:", f"{error.why}. {error.instead}".strip())
    _all(of, known, figures, waits=not measured)


def _all(reading: _Reading, known: dict[str, object], figures: _Figures, waits: bool) -> None:
    """The charts of the averages: the change, what else is known of it two in a row, then the
    parts of the run."""
    works = {work.__name__ for work in _works(reading).values()}
    effect, by_bars = known.get(_effect.__name__), known.get(_strengths.__name__)
    wait = f"Measuring {_recorded(reading):,} signals. The first time takes longest"
    if known:
        lengths = list(effect.at if by_bars is None else by_bars)
        if (nearest := _nearest(reading, lengths)) != reading.horizon:
            _nearest_note(nearest, reading.horizon, lengths)
    if "change" in figures:
        _box("change", {"": "change"}, figures, reading)
    elif effect is not None:
        nearest = _nearest(reading, effect.at)
        of, chosen = replace(reading, horizon=nearest), effect.by_bars.loc[nearest]
        ui.few_note("Too few to judge:", _too_few(of, chosen, effect.at[nearest]))
    elif waits:
        st.html(ui.loading(wait))
    boxes: list[Callable[[], None]] = []
    after = {"MFE ÷ MAE": "ratio", "Distribution": "spread"}
    if "ratio" in figures and reading.choice.graded:
        boxes.append(lambda: _box("after", after, figures, reading))
    elif "ratio" in figures:
        boxes += [
            functools.partial(_box, name, {"": name}, figures, reading) for name in after.values()
        ]
    if "levels" in figures:
        by = {"Group": "levels", "1 SD": "slopes", "R²": "forecasts"}
        boxes.append(lambda: _box("by", by, figures, reading))
    elif by_bars is not None and (effect is None or "change" in figures):
        boxes.append(lambda: _too_few_box(reading, by_bars[_nearest(reading, by_bars)]))
    elif by_bars is None and effect is not None and waits and _strengths.__name__ in works:
        boxes.append(lambda: st.html(ui.loading(wait)))
    if "ranges" in figures:
        boxes.append(lambda: _box("ranges", {"": "ranges"}, figures, reading))
    if boxes:
        with st.container(key="librae_signal_pair"):
            for column, box in zip(st.columns(2), boxes, strict=False):
                with column:
                    box()
    if "periods" in figures:
        _box("periods", {"": "periods"}, figures, reading)


def _too_few_box(reading: _Reading, found: StrengthAt) -> None:
    title = f"Average price change by {reading.choice.measure}"
    with st.container(key="librae_chart_of_by"):
        ui.chart_head(title, ui.Headline(_NONE, "too few signals", clear=False))
        ui.few_note("Too few to judge:", _too_few_to_grade(reading, found))


@st.fragment
def _box(name: str, options: dict[str, str], figures: _Figures, reading: _Reading) -> None:
    """One place on the page for the figures named by ``options``, of which the reader has one
    shown by its label. It draws again alone."""
    if len(options) == 1:
        _draw(name, figures[next(iter(options.values()))](), reading)
        return
    key = f"{common.SIGNAL_VIEW_KEY}{name}"
    common.keep_valid(key, list(options))

    def switch() -> None:
        st.segmented_control(
            "Show",
            list(options),
            required=True,
            key=key,
            label_visibility="collapsed",
        )

    _draw(name, figures[options[st.session_state[key]]](), reading, switch)


def _draw(
    name: str, figure: _Figure, reading: _Reading, beside: Callable[[], None] | None = None
) -> None:
    """A chart under its head, with its figures in a table that is folded away."""
    with st.container(key=f"librae_chart_of_{name}"):
        ui.chart_head(
            figure.title, figure.headline, explanation=figure.explanation, key=name, beside=beside
        )
        if figure.chart is None:
            ui.few_note(*figure.instead)
            return
        key = f"signal_{reading.key}_{reading.horizon}_{ui.slug(figure.title)}"
        st.plotly_chart(figure.chart(), key=key, theme=None)
        if figure.rows:
            ui.folded_table(
                name,
                lambda: ui.figure_table(
                    figure.columns, figure.rows, chosen=figure.chosen, hints=figure.hints
                ),
            )


def _nearest(asked: _Reading, lengths: Iterable[int]) -> int:
    return min(lengths, key=lambda bars: (abs(bars - asked.horizon), bars))


def _nearest_note(nearest: int, asked: int, lengths: list[int]) -> None:
    """Say that the averages are of another number of bars than the reader chose."""
    text = ui.hint(
        f"The averages are over {_count(nearest)}, not {asked:,}",
        ui.tip(
            "The averages are worked out for some numbers of bars",
            f"For this run: {', '.join(f'{each:,}' for each in lengths)}",
        ),
    )
    st.html(f'<p class="section-line">{text}</p>')


def _recorded(reading: _Reading, known: int = 0) -> int:
    """How many of these signals the run recorded, whether they can be measured or not."""
    row = reading.facts
    signs = {1: row["positive"], -1: row["negative"]}
    return max(int(signs.get(reading.choice.side, row["recorded"])), known)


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


def _ends[T: (float, pd.Series)](
    value: T, error: T, least: float = -math.inf, most: float = math.inf
) -> tuple[T, T]:
    """The two ends of a 95% range of what is never below ``least`` nor above ``most``."""
    return np.maximum(value - error, least), np.minimum(value + error, most)


def _range(
    value: float,
    error: float,
    decimals: int,
    form: Callable[[float, int], str] = _percent,
    least: float = -math.inf,
    most: float = math.inf,
) -> str:
    """A 95% range, with the decimals that show a range on one side of zero to be so."""
    if not (math.isfinite(value) and math.isfinite(error)):
        return _NONE
    ends = _ends(value, error, least, most)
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
    it reads, ``by`` how a difference does, and ``least`` and ``most`` what it is never beyond.
    """

    rows: pd.DataFrame
    name: str
    alone: bool
    decimals: int
    form: Callable[[float, int], str] = _percent
    by: Callable[[float, int], str] = _percent
    least: float = -math.inf
    most: float = math.inf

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
            return _range(ours, error, self.decimals, self.form, self.least, self.most)
        return _range(difference, error, self.decimals, self.by)

    def clear(self, bars: int) -> bool:
        _, difference, error = self._at(bars)
        return not self.alone and _side(difference, error) != 0

    def headline(self, bars: int, of: str = "") -> ui.Headline:
        """The difference from the average bar, with what it is ``of`` where the title does not
        say so."""
        likely = (_RANGE_NAME, self.likely(bars))
        if self.alone:
            return ui.Headline(self.value(bars), f"{of}{_ALONE}", (likely,), clear=False)
        return ui.Headline(
            self.difference(bars), f"{of}{_VERSUS}", (likely,), clear=self.clear(bars)
        )

    def table(self, reading: _Reading) -> list[list[str | ui.Figure]]:
        """A row for some of the numbers of bars later, up to the one chosen."""
        return [
            [
                ui.Figure(_count(n), _lasts(reading, n)),
                self.value(n),
                self.usual(n),
                ui.Figure(self.difference(n), clear=self.clear(n)),
                self.likely(n),
            ]
            for n in signal_lengths(reading.horizon)
        ]

    def _hover(self, bars: int) -> str:
        """What is known besides the average, a line for each."""
        of = "95% range" if self.alone else "95% range of the difference"
        said = {"Difference": self.difference(bars), of: self.likely(bars)}
        return "".join(f"<br>{name}: {text}" for name, text in said.items() if text != _NONE)

    def chart(
        self,
        reading: _Reading,
        form: str,
        favorable: Literal["up", "down"] | None,
        height: int = charts.SIGNAL_HEIGHT,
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
            height=height,
        )


_SEPARATE = "signals close together share bars and count as fewer"
_VERSUS, _ROSE = "vs average bar", "share that rose, "
_ALONE = "on average: every bar has a signal, so there is no other to compare with"
_DARK = "Dark: the 95% range is off zero, by luck in about 1 of 20. Pale: it holds zero"
_DARK_OF_RANGES = (
    "Dark: the 95% range is off zero, by luck in about 1 of 20, more often in a run of less than "
    "a year. Pale: it holds zero"
)
_WHISKERS = "Thin lines: 95% range of the difference from the average bar"
_RANGE = (
    "The range is wider where signals share bars (Newey-West method). With few signals it is "
    "still a little too narrow"
)
_RANGE_OF_RANGES = (
    "The range is wide, as calm and volatile times last for days (Newey-West method). In a run "
    "of less than a year it is still too narrow"
)
_AVERAGE_BAR = "Every bar of the run on average, with a signal or without"
_BOLD = "Bold: zero is outside the 95% range"
_AFTER, _WITH, _USUAL_NAME = "Bars after", "With signal", "Average bar"
_DIFFERENCE, _RANGE_NAME = "Difference", "95% range"
_COLUMNS = [_AFTER, _WITH, _USUAL_NAME, _DIFFERENCE, _RANGE_NAME]
_HINTS = {
    _USUAL_NAME: _AVERAGE_BAR,
    _DIFFERENCE: ui.tip("With signal minus average bar", _BOLD),
    _RANGE_NAME: ui.tip("95% range of the difference", _RANGE),
}


def _effect_figures(asked: _Reading, effect: SignalEffect) -> _Figures:
    """What price did after the signals and after the average bar, at the number of bars later
    nearest to the one asked for that all there is to show is known at."""
    nearest = _nearest(asked, effect.at)
    reading, found = replace(asked, horizon=nearest), effect.at[nearest]
    rows = effect.by_bars.loc[:nearest]
    if rows["effective"].iloc[-1] < FEW_SIGNALS:
        return {}
    # With a signal on every bar, the average bar is the signals themselves.
    own = rows["count"] == rows["all_count"]
    alone = bool(own.iloc[-1])
    if alone:
        # Shorter windows can reach some last bars of the run without a signal. What is known of
        # those is how sure the difference from these few is, and not the average itself.
        errors = rows[["change_error", "rises_error", "edge_error"]].where(own)
        rows = rows.assign(**errors)
    figures: _Figures = {
        "change": lambda: _change(reading, rows, alone),
        "ratio": lambda: _excursions(reading, rows, alone),
        "spread": lambda: _spread(reading, rows, found, alone),
    }
    if not alone:
        figures["periods"] = lambda: _by_period(reading, found)
    return figures


def _change(reading: _Reading, rows: pd.DataFrame, alone: bool) -> _Figure:
    """The average price change bar by bar."""
    decimals, sells = _decimals(rows["change_error"].iloc[-1]), reading.choice.sells
    average = _Average(rows, "change", alone, decimals)
    return _Figure(
        "Average price change",
        average.headline(reading.horizon),
        ui.tip(
            "After the signals, less that after the average bar, before costs",
            "From the next bar’s open. Shaded: 95% range of the difference, drawn around the "
            "signals’ line",
            _DARK,
            "Judge by the right end: the more lengths you compare, the likelier one is off by luck",
        ),
        chart=lambda: average.chart(
            reading, f".{decimals}%", "down" if sells else None, charts.MAIN_HEIGHT
        ),
        columns=_COLUMNS,
        rows=(table := average.table(reading)),
        chosen=len(table) - 1,
        hints=_HINTS,
    )


def _excursions(reading: _Reading, rows: pd.DataFrame, alone: bool) -> _Figure:
    """How far price went the signals' way over how far it went against it, bar by bar."""
    average, known = (
        _Average(rows, "edge", alone, 2, _edge, _edge_change, least=0.0),
        bool(rows["edge"].notna().any()),
    )
    headline = average.headline(reading.horizon)
    if not math.isfinite(rows["edge"].iloc[-1]):
        headline = ui.Headline(_NONE, "price never went against these signals", clear=False)
    n = reading.horizon
    sizes = (_percent(rows[name][n], 2, signed=False) for name in ("mfe", "mae"))
    return _Figure(
        "Average MFE ÷ average MAE",
        headline,
        ui.tip(
            "MFE: furthest price went the signals’ way. MAE: furthest against it",
            "From the next bar’s open, here {} and {} on average".format(*sizes),
            _DARK,
        ),
        chart=(lambda: average.chart(reading, ".2f", "up" if reading.choice.sells else None))
        if known
        else None,
        columns=_COLUMNS,
        rows=(table := average.table(reading)),
        chosen=len(table) - 1,
        hints=_HINTS,
        instead=("No ratio:", "price never went against these signals."),
    )


def _spread(reading: _Reading, rows: pd.DataFrame, found: EffectAt, alone: bool) -> _Figure:
    """How the price changes behind the averages lie, against those after all bars."""
    share = functools.partial(_percent, signed=False)
    rose = _Average(rows, "rises", alone, 1, share, least=0.0, most=1.0)
    n, last = reading.horizon, rows.iloc[-1]
    # The medians to as many decimals as tell them apart from the changes around them.
    decimals = _decimals(found.middle)
    medians = [_percent(each, decimals) for each in (found.median, found.all_median)]
    return _Figure(
        "Distribution of price changes",
        rose.headline(n, _ROSE),
        ui.tip(
            f"The signals by price change {_count(n)} later",
            "Share that rose: the part to the right of zero"
            + ("" if alone else ". Outline: every bar of the run"),
            *(["To sell, look for less than the average bar"] if reading.choice.sells else []),
            _DARK,
        ),
        chart=lambda: charts.signal_distribution(found.shares, compared=not alone),
        columns=["", _WITH, "All bars"],
        rows=[
            ["Rose", rose.value(n), rose.usual(n)],
            [
                "Did not rise",
                share(1 - last["rises"], 1),
                _NONE if alone else share(1 - last["all_rises"], 1),
            ],
            ["Median price change", medians[0], _NONE if alone else medians[1]],
        ],
    )


def _by_period(reading: _Reading, found: EffectAt) -> _Figure:
    """Whether the signals were followed by more or less than the average bar all along, from
    ``EffectAt.over_time``."""
    facts, (since, _) = reading.facts, _spans(reading)

    def compared(edges: pd.DatetimeIndex) -> pd.DataFrame:
        return differences_between(found.over_time, edges, reading.horizon)

    said = [
        "Each signal’s price change, less the average bar’s until then",
        "Until then: only what had happened when the signal came. By year; a shorter run goes by "
        "quarter, by month or by week",
        f"{_WHISKERS}. None under {FEW_SIGNALS} separate signals: {_SEPARATE}",
        _DARK,
    ]
    title = "Average price change by {}"
    periods = whole = None
    if not found.over_time.empty:
        periods = queries.calendar_periods(
            facts["first_bar"] if pd.isna(since) else since,
            facts["last_bar"],
            tz.NAME,
            lambda each: compared(each.edges)["separate"].to_numpy(),
            FEW_SIGNALS,
        )
        whole = compared(periods.edges[[0, -1]]).iloc[0]
    if periods is None or not periods.unit:
        return _Figure(
            title.format("period"),
            ui.Headline(_NONE, "too few signals", clear=False),
            ui.tip(*said),
            instead=(
                "Too few to judge:",
                "too few signals to compare one part of the run with another. Two parts, and half "
                f"of those with signals, need {FEW_SIGNALS} separate ones.",
            ),
        )
    rows, decimals = compared(periods.edges).set_axis(periods.labels), _decimals(whole["error"])
    told = rows["separate"] >= FEW_SIGNALS
    rows = rows.assign(
        difference=rows["difference"].where(told),
        error=rows["error"].where(told),
        likely=[_range(row.difference, row.error, decimals) for row in rows.itertuples()],
        clear=[_side(row.difference, row.error) != 0 for row in rows.itertuples()],
    )
    table = [
        [
            row.Index,
            f"{signals:,}",
            ui.Figure(_percent(row.difference, decimals), clear=row.clear and enough),
            row.likely if enough else "Too few signals" if signals else _NONE,
        ]
        for row, signals, enough in zip(rows.itertuples(), rows["count"], told, strict=True)
    ]
    return _Figure(
        title.format(periods.unit),
        ui.Headline(
            _percent(whole["difference"], decimals),
            f"{_VERSUS} until then, whole run",
            ((_RANGE_NAME, _range(whole["difference"], whole["error"], decimals)),),
            clear=_side(whole["difference"], whole["error"]) != 0,
        ),
        ui.tip(*said),
        chart=lambda: charts.signal_periods(
            rows, decimals=decimals, favorable="down" if reading.choice.sells else None
        ),
        columns=[periods.unit.title(), "Signals", _DIFFERENCE, _RANGE_NAME],
        rows=table,
        hints={
            _DIFFERENCE: ui.tip(
                "Price change less the average bar’s until then, on average",
                "Below zero: price rose less, or fell more, than after the average bar",
                _BOLD,
            ),
            _RANGE_NAME: "95% range of the difference",
        },
    )


def _strength_figures(asked: _Reading, by_bars: dict[int, StrengthAt]) -> _Figures:
    """What stronger signals were followed by, at the number of bars later nearest to the one
    asked for."""
    nearest = _nearest(asked, by_bars)
    reading, found = replace(asked, horizon=nearest), by_bars[nearest]
    if found.effective < FEWEST_SIGNALS:
        return {}
    figures: _Figures = {
        "levels": lambda: _by_level(reading, found),
        "slopes": lambda: _by_slope(reading, by_bars),
        "forecasts": lambda: _forecasts(reading, by_bars),
    }
    if reading.choice.neutral:
        figures["ranges"] = lambda: _by_level(reading, found, ranges=True)
    return figures


def _too_few_to_grade(reading: _Reading, found: StrengthAt) -> str:
    need, ahead = f"at least {FEWEST_SIGNALS} needed.", _count(reading.horizon)
    total = _recorded(reading, found.count)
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
    3: ("Weakest", "Middle", "Strongest"),
    4: ("Weakest", "Weak", "Strong", "Strongest"),
    5: ("Weakest", "Weak", "Middle", "Strong", "Strongest"),
}
# The same of values that say neither whether to buy nor to sell.
_VALUE_NAMES = {
    3: ("Lowest", "Middle", "Highest"),
    4: ("Lowest", "Low", "High", "Highest"),
    5: ("Lowest", "Low", "Middle", "High", "Highest"),
}


def _group_names(reading: _Reading, count: int) -> tuple[str, ...]:
    return (_VALUE_NAMES if reading.choice.neutral else _LEVEL_NAMES)[count]


def _value(value: float) -> str:
    """A signal's strength in the unit the run stored, to three digits."""
    text = f"{value:,.0f}" if abs(value) >= 1_000 else f"{value:.3g}"
    return "0" if float(text.replace(",", "")) == 0 else text


def _name_of(reading: _Reading) -> str:
    if reading.choice.neutral:
        return "values"
    return {True: "sell signals", False: "buy signals", None: "signals"}[reading.choice.sells]


def _by_level(reading: _Reading, found: StrengthAt, *, ranges: bool = False) -> _Figure:
    """The average price change after weaker signals and after stronger ones, or how far price
    ranged."""
    choice, sells = reading.choice, bool(reading.choice.sells)
    what, name = ("range", "range") if ranges else ("change", "change")
    title = f"Average price {what} by {choice.measure}"
    said = (
        "Every value stored counts, zero and those below it too"
        if choice.neutral
        else "Strength: the size of the stored value"
        + (", without its minus sign" if choice.side < 0 else "")
    )
    levels = found.levels
    if levels.empty:
        return _Figure(
            title,
            ui.Headline(_NONE, "too few signals", clear=False),
            said,
            instead=(
                "Too few to judge:",
                f"three groups need {FEW_SIGNALS} separate signals each: {_SEPARATE}, and equal "
                "ones stay in one group.",
            ),
        )
    names = _group_names(reading, len(levels))
    apart = f"{names[-1].lower()} - {names[0].lower()}"
    average, error = levels[name], levels["range_error" if ranges else "error"]
    usual, wide = (
        (found.usual_range, found.ends_range_error) if ranges else (found.usual, found.ends_error)
    )
    ends, decimals = average.iloc[-1] - average.iloc[0], _decimals(wide)
    difference = average - usual
    rows = pd.DataFrame(
        {
            "average": average,
            "error": error,
            "difference": difference,
            "clear": [_side(*each) != 0 for each in zip(difference, error, strict=True)],
            "likely": [_range(*each, decimals) for each in zip(difference, error, strict=True)],
        }
    ).set_axis(names)
    cuts = [_value(each) for each in levels["up_to"].iloc[:-1]]
    spans = [f"up to {cuts[0]}", *(f"{a} to {b}" for a, b in pairwise(cuts)), f"above {cuts[-1]}"]
    clear, likely = _side(ends, wide) != 0, _range(ends, wide, decimals)
    table = [
        [
            row.Index,
            span,
            _percent(row.average, decimals, signed=not ranges),
            ui.Figure(_percent(row.difference, decimals), clear=row.clear),
            row.likely,
        ]
        for row, span in zip(rows.itertuples(), spans, strict=True)
    ]
    table.append(
        [apart.capitalize(), "", "", ui.Figure(_percent(ends, decimals), clear=clear), likely]
    )
    measure = choice.measure.title()
    return _Figure(
        title,
        ui.Headline(_percent(ends, decimals), apart, ((_RANGE_NAME, likely),), clear=clear),
        ui.tip(
            "The highest price less the lowest on the way, as a share of the open"
            if ranges
            else f"The {_name_of(reading)} in {len(levels)} groups of about equal size",
            "It says how much price moved, not which way" if ranges else said,
            _WHISKERS,
            _DARK_OF_RANGES if ranges else _DARK,
        ),
        chart=lambda: charts.strength_levels(
            rows,
            usual,
            decimals=decimals,
            signed=not ranges,
            favorable="down" if sells and not ranges else None,
        ),
        columns=["Group", measure, "Average", _DIFFERENCE, _RANGE_NAME],
        rows=table,
        hints={
            measure: said,
            _DIFFERENCE: ui.tip(
                f"Less the average bar’s, {_percent(usual, decimals, signed=not ranges)}", _BOLD
            ),
            _RANGE_NAME: ui.tip(
                "95% range of the difference", _RANGE_OF_RANGES if ranges else _RANGE
            ),
        },
    )


def _by_slope(reading: _Reading, by_bars: dict[int, StrengthAt]) -> _Figure:
    """How much more price changed after a stronger signal, by the number of bars later."""
    found, sells, neutral = (
        by_bars[reading.horizon],
        bool(reading.choice.sells),
        reading.choice.neutral,
    )
    title = "Average price change per 1 SD"
    more = "higher" if neutral else "stronger"
    said = ui.tip(
        f"How the price change differed after a {'value' if neutral else 'signal'} 1 SD {more}",
        f"1 SD, a standard deviation: {_value(found.spread)}. "
        + (
            "Below zero: price fell more after stronger signals"
            if sells
            else "Above zero: price rose more after "
            + ("higher values" if neutral else "stronger signals")
        ),
        "Filled dot: a clear difference. Hollow: not clear. Thin lines: 95% range",
        "Judge by the bars you chose: the more lengths you compare, the likelier one is off by luck",
    )
    if not math.isfinite(found.slope):
        return _Figure(
            title,
            ui.Headline(_NONE, "not measured", clear=False),
            said,
            instead=("Not measured:", f"{_ALIKE}."),
        )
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
    return _Figure(
        title,
        ui.Headline(
            _percent(found.slope, decimals),
            f"1 SD {more}",
            ((_RANGE_NAME, _range(found.slope, found.slope_error, decimals)),),
            clear=_side(found.slope, found.slope_error) != 0,
        ),
        said,
        chart=lambda: charts.strength_slopes(
            rows, decimals=decimals, favorable="down" if sells else None
        ),
        columns=[_AFTER, "Per 1 SD", _RANGE_NAME],
        rows=[
            [
                ui.Figure(_count(n), _lasts(reading, n)),
                ui.Figure(row.shown, clear=row.clear),
                row.likely,
            ]
            for n, row in zip(shown, rows.itertuples(), strict=True)
        ],
        chosen=list(shown).index(reading.horizon),
        hints={"Per 1 SD": _BOLD, _RANGE_NAME: ui.tip(_RANGE_NAME, _RANGE)},
    )


_ALIKE = "The signals that can be measured all have one value"


def _forecasts(reading: _Reading, by_bars: dict[int, StrengthAt]) -> _Figure:
    """Whether the strength would have forecast price better than the average so far."""
    of, found, title = reading.choice.measure, by_bars[reading.horizon], "Out-of-sample R²"
    said = ui.tip(
        f"How much of the price change the {of} foretold, added up",
        "On bars it had not been fitted to, against always the average change after the signals so "
        "far",
        "Above zero: better than that. Rising: it helped in that stretch",
        f"A {of} that means nothing ends a little below zero: estimating its worth adds error",
    )
    if found.gained.empty:
        few = bool(found.spread)
        return _Figure(
            title,
            ui.Headline(_NONE, "too few signals" if few else "not measured", clear=False),
            said,
            instead=("Too few to judge:", "too few signals to judge forecasts.")
            if few
            else ("Not measured:", f"{_ALIKE}."),
        )
    decimals = _decimals(found.r2_error)
    ends = (found.gained.index[0], found.gained.index[-1])
    table, chosen = [], 0
    for n, at in by_bars.items():
        if at.effective < FEWEST_SIGNALS:
            continue
        chosen = len(table) if n == reading.horizon else chosen
        own = _decimals(at.r2_error)
        table.append(
            [
                ui.Figure(_count(n), _lasts(reading, n)),
                ui.Figure(_percent(at.r2, own), clear=_side(at.r2, at.r2_error) != 0),
                _range(at.r2, at.r2_error, own),
            ]
        )
    return _Figure(
        title,
        ui.Headline(
            _percent(found.r2, decimals),
            "vs average so far",
            ((_RANGE_NAME, _range(found.r2, found.r2_error, decimals)),),
            clear=_side(found.r2, found.r2_error) != 0,
        ),
        said,
        chart=lambda: charts.strength_gained(found.gained, ends, decimals=decimals),
        columns=[_AFTER, "R²", _RANGE_NAME],
        rows=table,
        chosen=chosen,
        hints={
            "R²": ui.tip(
                f"Share of the squared forecast error that the {of} took away",
                "Even a useful one takes little: prices are mostly noise",
                _BOLD,
            ),
            _RANGE_NAME: ui.tip(_RANGE_NAME, _RANGE),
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
    """The page of the list the reader chose, where it has several."""
    if total <= LIST_ROWS:
        return 1
    pages = -(-total // LIST_ROWS)
    kept, page = st.session_state.get(_PAGE_KEY, (None, 1))
    widget = f"librae_signal_page_{reading.key}"
    # The field's own state goes when the list is folded away.
    page = st.session_state.get(widget, page if kept == reading.key else 1)
    st.session_state[widget] = min(page, pages)
    with st.container(horizontal=True, vertical_alignment="center", key="librae_signal_pages"):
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
    choice = reading.choice
    worth = {}
    if choice.graded or choice.neutral:
        until = listed[0] + interval_to_timedelta(reading.timeframe) - pd.Timedelta(microseconds=1)
        found = _values(reading, listed[-1], until, _EACH)
        worth = {"value": _on_bars(found, listed[::-1]).reindex(listed).to_numpy(float)}
    table = pd.DataFrame(
        {
            "number": np.arange(last, last - len(rows), -1),
            "ts": listed,
            **worth,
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
        "value": column.NumberColumn(reading.choice.measure.title(), format="%.3g"),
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
        "change": column.NumberColumn("Price change", format="%+.2f%%"),
        "range": column.NumberColumn(
            "Price range",
            format="%.2f%%",
            help="How far apart the highest and lowest price on the way were",
        ),
        "note": column.TextColumn("Note", width=130),
    }
