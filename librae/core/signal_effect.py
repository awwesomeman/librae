"""What price did after a signal against after every bar of the run, at some numbers of bars later.

``measure_signal_effect`` works from a run's bars in memory. A window of ``k`` bars
starts at the open of the bar after a signal's and ends at the open ``k`` bars on, the prices that
market orders after the closes before them fill at. So it holds ``k`` bars and every gap between
them, the last one's to the next open included, and how far price went either way within it is over
the ``k`` bars and that last open. It is left out where the run has no such bar to end on, and
where its two opens are of two contracts.

Windows that share bars are not separate observations, so the intervals are Newey-West's
(``_half_width``). Each average, and a ratio of two (by the delta method), is to first order a sum
of one term per bar, its influence, and so is a difference between the signals' and every bar's.
Taking the difference as one sum counts what the two have in common: the signals' own windows, and
those of the bars around them, are among every bar's.

A bar whose window is left out keeps its place in that sum with a term of zero. Two windows either
side of a gap are then as far apart as their bars are, and closing the gap would count windows that
share no bar as neighbours. Windows ``k`` bars apart share none: one ends at the open that the next
starts from, and what price does in between any two opens is in one of them only.
"""

from __future__ import annotations

import math
from array import array
from bisect import bisect_left
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass

import numpy as np
import pandas as pd

from librae.core.taifex import taifex_last_trading_close, taifex_roll_session
from librae.core.trading_calendar import TAIFEX_INDEX_CALENDAR, session_bounds
from librae.core.utils import interval_to_timedelta

# The bars the Bartlett weights reach over, in windows. Over one window alone they would take in
# every lag at which windows share bars but count the variance as little as two thirds of what it
# is; over so many windows, as little as 1 - 1 / (3 * windows) of it. With three, an interval called
# 95% then misses up to about 6.5% of the time, however long the run is.
_WINDOWS_WEIGHED = 3
# The fewest observations that get an interval: ``_student`` is too narrow for fewer.
_FEWEST = 4
# How many windows' worth of bars must have ended before a signal for the average bar to be known
# at its time. The usual number of observations for an average to be about normal.
WINDOWS_BEFORE = 30
# Below this many separate signals an average says little: the usual rule of thumb for a mean.
FEW_SIGNALS = 30
# The types of a signal that is saved on its own, with no strategy to trade it, and whether each
# sells: a ``value`` is not yet a rule to buy or to sell, so it says neither.
STANDALONE_SIGNALS = {"buy": False, "sell": True, "value": None}
# How many bars after a signal are the usual ones where no closed trade says how long a run holds.
DEFAULT_BARS_AFTER = 24
# How many times as long as the run usually holds price is followed for: long enough to see whether
# what a signal starts is over by the time the trade is.
_TIMES_HELD = 2
# The most numbers of bars later that ``lengths_after`` gives, more than a chart shows apart. How
# long a measurement takes goes with how many there are, and next to nothing with how large.
_MOST_LENGTHS = 500
# How long a stretch of time ``EffectAt.over_time`` adds signals up over. Every time zone in use is
# whole quarters of an hour from UTC, so a day, a month or a year of any of them is whole ones too.
_ADDED_OVER = "15min"
# How many bars are worked on at once: few enough to stay in the processor's cache.
_BLOCK = 32_768


@dataclass(frozen=True)
class EffectAt:
    """The windows of a signal effect at one number of bars later, one by one or added up.

    ``first`` and ``last`` are the times of the first and the last signal that are measured, None
    without one. ``crosses`` and ``ended`` are how many signals are not, because the next contract
    opens within the window, as far as the run goes, or else because it has too few bars.

    ``median`` and ``all_median`` are of the change after the signals and after every bar, and
    ``middle`` is how far apart the middle tenth of the signals' changes reaches.
    ``shares`` is their ``distribution``.

    ``over_time`` compares each signal with what was known at its time: its change less the average
    over the windows of every bar that had ended with the open of the signal's own bar or before, as
    the next open is not known when that bar closes. The ``early`` signals, with less than
    ``WINDOWS_BEFORE`` windows' bars before them, are left out. It has a row per quarter of an hour
    with a signal, by its start, which ``differences_between`` adds up: the ``count`` of signals,
    and the ``total`` and the sum of the ``squares`` of their differences. ``bar`` is the place of
    the first of them among the bars, and ``places`` has a bit set for each, the lowest for that
    first one and the next ones for the bars after it.
    """

    first: pd.Timestamp | None
    last: pd.Timestamp | None
    crosses: int
    ended: int
    median: float
    all_median: float
    middle: float
    shares: pd.DataFrame
    early: int
    over_time: pd.DataFrame


@dataclass(frozen=True)
class SignalEffect:
    """What price did after a run's signals, and after every bar, as fractions of the start price.

    ``by_bars`` has a row per number of bars later that was measured. One is the bar after the
    signal's. For the signals, and with ``all_`` before the name for every bar with a signal or
    without: the ``count`` of windows, the average ``change``, the share that ``rises``, the average
    maximum favorable and adverse excursion ``mfe`` and ``mae``, and ``edge``, the one over the
    other. ``change_error``, ``rises_error`` and ``edge_error`` are half the 95% interval of the
    signals' ``change``, ``rises`` and ``edge`` less every bar's. ``effective`` is how many windows
    that share no bar the averages are as sure as, of those with a signal or of those without,
    whichever are fewer (``_effective``): with few, no interval is to be relied on. Where every bar
    has a signal there is no difference, and they are of the signals' own averages.

    ``at`` has what else there is to know at some of those numbers of bars.
    """

    by_bars: pd.DataFrame
    at: dict[int, EffectAt]


def bars_after(median_held: float | None) -> int:
    """The number of bars after a signal to look at first: as many as the run's closed trades
    typically held for (``median_held``), or ``DEFAULT_BARS_AFTER`` where it closed none.

    ``periods_held`` counts the bar a position was filled in and each one after it before the bar
    of its exit: N for one held from a bar's open to the open N bars on, as a window of N is. One
    closed within the bar it was filled in has 0, and counts as one bar here.
    """
    return DEFAULT_BARS_AFTER if pd.isna(median_held) else max(1, round(float(median_held)))


def signal_lengths(horizon: int) -> list[int]:
    """The numbers of bars a table lists: one, a quarter, half and all of ``horizon``, each once."""
    return sorted({1, *(max(1, round(horizon * part / 4)) for part in (1, 2, 4))})


def length_step(median_held: float | None) -> int:
    """How far apart the numbers of bars later with an ``EffectAt`` are, up and down from
    ``bars_after``: an eighth of the largest, which is a quarter of ``bars_after`` where that is not
    small."""
    return _longest(median_held) // 8


def _longest(median_held: float | None) -> int:
    return max(_TIMES_HELD * bars_after(median_held), DEFAULT_BARS_AFTER)


def lengths_after(median_held: float | None, bars: int) -> tuple[list[int], list[int]]:
    """The numbers of bars later to measure a run of so many ``bars`` at, and those of them to
    have an ``EffectAt`` for.

    The largest is ``_TIMES_HELD`` times ``bars_after``, and ``DEFAULT_BARS_AFTER`` at least. The
    latter are ``bars_after``, every ``length_step`` more or less, and one bar. The former are
    every number up to the largest of those, or where they are more than ``_MOST_LENGTHS`` so many
    evenly spaced ones, and the ``signal_lengths`` of each of the latter. None is so large that the
    run has no window for it.
    """
    usual, step = bars_after(median_held), length_step(median_held)
    detailed = sorted({1, *range(usual % step or step, _longest(median_held) + 1, step)})
    detailed = [each for each in detailed if each < bars - 1] or [1]
    if detailed[-1] <= _MOST_LENGTHS:
        return list(range(1, detailed[-1] + 1)), detailed
    even = np.linspace(1, detailed[-1], _MOST_LENGTHS).round().astype(int)
    listed = (length for each in detailed for length in signal_lengths(each))
    return sorted({*even.tolist(), *listed}), detailed


def measure_signal_effect(
    bars: pd.DataFrame,
    fired: pd.DatetimeIndex,
    contract_changes: pd.DatetimeIndex,
    lengths: Sequence[int],
    timeframe: str,
    *,
    sells: bool = False,
    detailed: Collection[int] = (),
) -> SignalEffect:
    """Measure the signals ``fired`` on some of one symbol's ``bars``, some ``lengths`` of bars later.

    Beside the bars it needs about 60 bytes for each of them, and 55 more for each signal.

    Args:
        bars: ``ts``, the start of each bar, ``open``, ``high`` and ``low``, oldest first.
            From the run's first decision on: every one of them counts as a bar on which a signal
            could have fired.
        fired: The start of the bar each signal was known on, oldest first, each once.
        contract_changes: When the series goes over to its next contract.
        lengths: The numbers of bars later, from the smallest on, each once.
        timeframe: How long a bar is, which tells when the last one ended.
        sells: Whether a fall is favorable.
        detailed: Those of the ``lengths`` to have an ``EffectAt`` for.

    Raises:
        ValueError: ``lengths`` below one or out of order, or without one of ``detailed``; times out
            of order, a signal on none of the bars, or a price that is not positive.
    """
    ts = pd.DatetimeIndex(bars["ts"])
    steps = np.diff([0, *lengths])
    if not len(steps) or (steps < 1).any():
        raise ValueError("lengths must be in order, each once and at least 1")
    if not set(detailed) <= set(lengths):
        raise ValueError("detailed must be among the lengths")
    starts, (price, high, low) = _window_starts(bars, fired, ("open", "high", "low"))

    count = len(bars)
    # The first bar to open on each next contract, the one after the last where the run stops just
    # there. A window that starts before one and ends on it or later is on two contracts.
    ended = ts[-1:] + interval_to_timedelta(timeframe)
    rolls = ts.searchsorted(contract_changes[contract_changes <= ended.max()]).tolist()
    # The bars at which a window may start, and those of them that no signal came before.
    kept, others = np.ones(count, dtype=bool), np.ones(count, dtype=bool)
    others[starts[starts < count]] = False
    # The highest and the lowest price so far of the window that starts at each bar.
    windows = _Windows(price, high.copy(), low.copy(), kept, sells=sells)
    space = np.empty((3, count + 1))
    rows, found = [], {}
    for before, k in zip([1, *lengths], lengths, strict=False):
        windows.reach(before, k)
        # Every array is by the bar its window starts at, up to the last one the run has whole: it
        # ends on the last bar's open.
        size = max(count - k, 0)
        # No signal is known before the first bar, so no window starts there.
        for out in (slice(0, 1), *(slice(max(first - k, 0), first) for first in rolls)):
            kept[out] = others[out] = False
        at = starts[: starts.searchsorted(size)]
        at = at[kept[at]]
        ours, every = windows.averages(at)
        reach = _WINDOWS_WEIGHED * k
        effective, observed = _effective_of_both(at, others[:size], (k, reach))
        errors = (np.nan, np.nan, np.nan)
        if observed >= _FEWEST:
            sums = space[:, : size + 1]
            windows.add_influences(at, ours, every, sums)
            errors = (_half_width(each, reach, observed) for each in sums)
        change_error, rises_error, edge_error = errors
        rows.append(
            {
                **ours,
                "change_error": change_error,
                "rises_error": rises_error,
                "edge_error": edge_error,
                "effective": effective,
                **{f"all_{name}": value for name, value in every.items()},
            }
        )
        if k in detailed:
            crosses = int(np.count_nonzero(~kept[starts[starts < count]]))
            moved = np.divide(price[count - size :], price[:size], out=space[0, :size])
            moved -= 1
            found[k] = _effect_at(ts, starts, at, moved, kept[:size], crosses, space[1])
    return SignalEffect(pd.DataFrame(rows, index=pd.Index(lengths)), found)


def _window_starts(
    bars: pd.DataFrame, fired: pd.DatetimeIndex, columns: Sequence[str]
) -> tuple[np.ndarray, list[np.ndarray]]:
    """The bar the window after each signal starts at, which may be past the last one, and the
    prices in some ``columns``. Raises where they cannot be measured, as
    ``measure_signal_effect`` says."""
    ts = pd.DatetimeIndex(bars["ts"])
    for name, times in (("bars", ts), ("fired", fired)):
        if not (times.is_monotonic_increasing and times.is_unique):
            raise ValueError(f"the times of {name} must be in order, each once")
    at = ts.searchsorted(fired)
    if len(fired) and (at[-1] == len(ts) or (ts[at] != fired).any()):
        raise ValueError("every signal must be on one of the bars")
    prices = [bars[column].to_numpy(float) for column in columns]
    if not all((each > 0).all() and np.isfinite(each).all() for each in prices):
        raise ValueError("prices must be positive")
    return at + 1, prices


@dataclass
class _Windows:
    """The windows of ``bars`` bars that start at each bar of a run, worked on a block at a time.

    ``highest`` and ``lowest`` are of each window's bars, without the open it ends at, and ``kept``
    says which are not left out.
    """

    price: np.ndarray
    highest: np.ndarray
    lowest: np.ndarray
    kept: np.ndarray
    sells: bool
    bars: int = 1

    def reach(self, before: int, bars: int) -> None:
        """Go on from windows of ``before`` bars to longer ones of ``bars``."""
        while before < bars:
            # A longer window is a shorter one and the one that starts so many bars later.
            on = min(before, bars - before)
            before += on
            size = len(self.price) - before + 1
            for best, pick in ((self.highest, np.maximum), (self.lowest, np.minimum)):
                for i in range(0, size, _BLOCK):
                    here = best[i : min(i + _BLOCK, size)]
                    pick(here, best[i + on : i + on + len(here)], out=here)
        self.bars = bars

    def _blocks(self) -> Iterator[tuple[slice, tuple[np.ndarray, np.ndarray, np.ndarray]]]:
        """Each block of windows with their change and how far price went their way and against
        them, all zero where left out. The next block is written over the last."""
        size = max(len(self.price) - self.bars, 0)
        space = np.empty((3, min(size, _BLOCK)))
        for i in range(0, size, _BLOCK):
            block = slice(i, min(i + _BLOCK, size))
            price, out = self.price[block], ~self.kept[block]
            moves = space[:, : len(price)]
            moved, up, down = moves
            moved[:] = self.price[i + self.bars :][: len(price)]
            np.maximum(self.highest[block], moved, out=up)
            np.minimum(self.lowest[block], moved, out=down)
            moves /= price
            moved -= 1
            up -= 1
            np.subtract(1, down, out=down)
            if out.any():
                moves[:, out] = 0
            yield block, (moved, down, up) if self.sells else (moved, up, down)

    def averages(self, at: np.ndarray) -> tuple[dict[str, float], dict[str, float]]:
        """The averages over the windows that start ``at`` some bars, and over all that are kept."""
        ours, every = np.zeros(4), np.zeros(4)
        for block, moves in self._blocks():
            here = at[slice(*at.searchsorted([block.start, block.stop]))] - block.start
            for sums, among in ((ours, here), (every, slice(None))):
                moved, mfe, mae = (move[among] for move in moves)
                sums += moved.sum(), np.count_nonzero(moved > 0), mfe.sum(), mae.sum()
        size = max(len(self.price) - self.bars, 0)
        return _averages(ours, len(at)), _averages(every, int(np.count_nonzero(self.kept[:size])))

    def add_influences(
        self, at: np.ndarray, ours: dict[str, float], every: dict[str, float], sums: np.ndarray
    ) -> None:
        """Add up each bar's influence on what the averages ``at`` some bars differ by from every
        bar's, in ``change``, ``rises`` and ``edge``: the rows of ``sums`` have it up to each bar.
        Where they are every bar's themselves it is the influence on those averages."""
        sums[:, 0] = 0
        weights = [
            (each["edge"], 1 / each["count"], 1 / (each["count"] * (each["mae"] or np.nan)))
            for each in (ours, every)
        ]
        (our_edge, our_change, our_ratio), (edge, one_change, one_ratio) = weights
        if ours["count"] == every["count"]:
            one_change = one_ratio = 0.0
        term = np.empty(_BLOCK)
        for block, (moved, mfe, mae) in self._blocks():
            here = at[slice(*at.searchsorted([block.start, block.stop]))] - block.start
            out = ~self.kept[block]
            to = slice(block.start + 1, block.stop + 1)
            terms = term[: len(moved)]
            for total, name, value in ((sums[0], "change", moved), (sums[1], "rises", moved > 0)):
                np.subtract(every[name], value, out=terms)
                terms *= one_change
                terms[out] = 0
                terms[here] += (value[here] - ours[name]) * our_change
                terms[0] += total[block.start]
                np.cumsum(terms, out=total[to])
            np.multiply(mae, edge, out=terms)
            terms -= mfe
            terms *= one_ratio
            terms[here] += (mfe[here] - our_edge * mae[here]) * our_ratio
            terms[0] += sums[2, block.start]
            np.cumsum(terms, out=sums[2, to])


def _averages(sums: np.ndarray, count: int) -> dict[str, float]:
    if not count:
        return {"count": 0, **dict.fromkeys(("change", "rises", "mfe", "mae", "edge"), np.nan)}
    change, rises, mfe, mae = (sums / count).tolist()
    edge = mfe / mae if mae > 0 else np.nan
    return {"count": count, "change": change, "rises": rises, "mfe": mfe, "mae": mae, "edge": edge}


def _effective_of_both(at: np.ndarray, others: np.ndarray, lengths: tuple[int, ...]) -> list[float]:
    """``_effective`` at each of the ``lengths``, of the signals ``at`` these bars or of the
    ``others``, a flag for each bar, whichever is fewer.

    Where nearly every bar has a signal, the few without one decide the difference.
    """
    ours, count = [_effective(at, length) for length in lengths], int(np.count_nonzero(others))
    # No more than ``length`` stand behind one, so ``count`` are worth at least ``count / length``.
    # That spares going through every bar of a long run where signals are rare.
    if not count or all(count >= n * each for n, each in zip(lengths, ours, strict=True)):
        return ours
    rest = np.flatnonzero(others)
    return [min(each, _effective(rest, n)) for n, each in zip(lengths, ours, strict=True)]


def _effective(at: np.ndarray, length: int) -> float:
    """How many windows ``length`` bars apart the average over those ``at`` these bars is as sure
    as.

    Where some of ``_stretches`` have more than others the average is mostly theirs, so a long run
    of signals beside a few single ones is worth little more than one.
    """
    if not len(at):
        return 0.0
    return len(at) ** 2 / float((_stretches(at, length) ** 2).sum())


def _stretches(at: np.ndarray, length: int) -> np.ndarray:
    """How many of the windows that start ``at`` these bars share bars with one another.

    Taken in order, each that is ``length`` bars from the last one taken stands for itself and
    those up to the next. That many are given for each one taken.
    """
    if length == 1:
        return np.ones(len(at), dtype=np.int64)
    bars, first, place = memoryview(at), array("q"), 0
    while place < len(at):
        first.append(place)
        # The bars are whole numbers, each once, so the next is no more than ``length`` places on.
        place = bisect_left(bars, bars[place] + length, place + 1, min(place + length, len(at)))
    return np.diff(np.frombuffer(first, np.int64), append=len(at))


def _half_width(sums: np.ndarray, reach: int, observed: float) -> float:
    """Half the 95% interval of a sum of terms, one per bar in time order, given as the ``sums`` of
    the terms before each bar and of all.

    The variance is Newey and West's: the terms' autocovariances, with Bartlett weights that fall
    to zero at ``reach`` bars. That is the average of the squared sums over every run of ``reach``
    bars, those that hang over either end included, so it takes one pass however far they reach.

    A sample average is closer to its own sample than the true one is, and few observations tell
    their spread badly. So, as for clustered errors, the variance is raised by ``observed`` over
    ``observed`` less one, and the interval is Student's t with that many degrees of freedom. NaN
    below ``_FEWEST`` observations.
    """
    if observed < _FEWEST:
        return np.nan
    total, size = sums[-1], len(sums) - 1
    inner = min(reach, size)
    before, after = sums[1:inner], total - sums[size - inner + 1 : size]
    squares = before @ before + after @ after
    if reach > size:
        squares += (reach - size + 1) * total**2
    for i in range(0, size - reach + 1, _BLOCK):
        ends = sums[i + reach : i + reach + _BLOCK]
        whole = ends - sums[i : i + len(ends)]
        squares += whole @ whole
    return _student(observed - 1) * np.sqrt(squares / reach * observed / (observed - 1))


def _student(freedom: float) -> float:
    """The 97.5% quantile of Student's t: Abramowitz and Stegun 26.7.5, which is within 0.2% from
    three degrees of freedom on, and too narrow below."""
    z = 1.959963984540054
    tail = (
        (z**3 + z) / 4,
        (5 * z**5 + 16 * z**3 + 3 * z) / 96,
        (3 * z**7 + 19 * z**5 + 17 * z**3 - 15 * z) / 384,
        (79 * z**9 + 776 * z**7 + 1482 * z**5 - 1920 * z**3 - 945 * z) / 92160,
    )
    return z + sum(term / freedom**power for power, term in enumerate(tail, start=1))


def _effect_at(
    ts: pd.DatetimeIndex,
    starts: np.ndarray,
    at: np.ndarray,
    moved: np.ndarray,
    whole: np.ndarray,
    crossed: int,
    space: np.ndarray,
) -> EffectAt:
    """What ``EffectAt`` tells of the windows that start at each bar: how far price ``moved`` in it
    and whether it is ``whole``. ``at`` are the starts of the signals' whole windows. ``moved`` and
    ``space``, room for as many, are written over."""
    k = len(ts) - len(moved)
    change = moved[at]
    every = np.compress(whole, moved, out=space[: np.count_nonzero(whole)])
    middle = np.subtract(*np.quantile(change, [0.55, 0.45])) if len(at) else np.nan
    shares = distribution(change, every)
    medians = [np.median(each) if len(each) else np.nan for each in (change, every)]

    # The last window known at a signal ends at the open of the signal's own bar: it starts ``k``
    # bars before that one, which is before the first bar for some signals, and these are early.
    moved[~whole] = 0
    before = at - 1 - k
    average = np.cumsum(moved, out=moved).take(before, mode="clip")
    known = before + 1 - np.flatnonzero(~whole).searchsorted(before, side="right")
    late = known >= WINDOWS_BEFORE * k
    average /= np.maximum(known, 1)
    change -= average
    del before, average, known
    difference, bar = change[late], at[late] - 1
    del change
    quarters = ts[bar].floor(_ADDED_OVER)
    first = np.flatnonzero(np.r_[True, quarters[1:] != quarters[:-1]][: len(quarters)])
    count = np.diff(first, append=len(quarters))
    further = bar - np.repeat(bar[first], count)
    if len(further) and further.max() > 62:
        raise ValueError(f"bars must be a minute apart: more than 63 within {_ADDED_OVER}")

    def added(values: np.ndarray) -> np.ndarray:
        return np.add.reduceat(values, first) if len(first) else values

    return EffectAt(
        first=ts[at[0] - 1] if len(at) else None,
        last=ts[at[-1] - 1] if len(at) else None,
        crosses=crossed,
        ended=len(starts) - len(at) - crossed,
        median=float(medians[0]),
        all_median=float(medians[1]),
        middle=float(middle),
        shares=shares,
        early=int(np.count_nonzero(~late)),
        over_time=pd.DataFrame(
            {
                "count": count,
                "total": added(difference),
                "squares": added(difference**2),
                "bar": bar[first],
                "places": added(np.left_shift(1, further)),
            },
            index=quarters[first].rename(None),
        ),
    )


def differences_between(
    over_time: pd.DataFrame, edges: pd.DatetimeIndex, later: int
) -> pd.DataFrame:
    """What the ``EffectAt.over_time`` of so many bars ``later`` adds up to from each of the
    ``edges`` to the next.

    The ``count`` of signals, how many ``separate`` ones tell as much, of those alone
    (``_effective``), their average ``difference`` from the average bar and half its 95% interval,
    ``error``: Student's t, with the separate ones as observations. ValueError for an edge within a
    quarter of an hour, whose signals are not told apart.
    """
    if (edges != edges.floor(_ADDED_OVER)).any():
        raise ValueError(f"edges must be whole multiples of {_ADDED_OVER} in UTC")
    place = over_time.index.searchsorted(edges)
    sums = np.cumsum(over_time[["count", "total", "squares"]].to_numpy(float), axis=0)
    count, total, squares = np.diff(np.r_[np.zeros((1, 3)), sums][place], axis=0).T
    bits = over_time["places"].to_numpy("<i8").view(np.uint8).reshape(-1, 8)
    row, further = np.nonzero(np.unpackbits(bits, axis=1, bitorder="little"))
    bars = over_time["bar"].to_numpy(np.int64)[row] + further
    parts = np.split(bars, row.searchsorted(place))[1:-1]
    separate = np.array([_effective(each, later) for each in parts])
    with np.errstate(divide="ignore", invalid="ignore"):
        average = total / count
        spread = np.maximum(squares - count * average**2, 0) / (count - 1)
        error = np.sqrt(spread / separate)
    enough = separate >= _FEWEST
    error[~enough] = np.nan
    error[enough] *= [_student(each - 1) for each in separate[enough]]
    return pd.DataFrame(
        {
            "count": count.astype(int),
            "separate": separate,
            "difference": average,
            "error": error,
        }
    )


def distribution(signals: np.ndarray, usual: np.ndarray) -> pd.DataFrame:
    """The share of the price changes after the ``signals``, and of the ``usual`` ones, in each of
    the same ranges, from ``low`` to ``high``. ``usual`` may be empty, and its shares are then NaN.

    The ranges are of one round width, one of them around zero, as a price that did not change is
    neither up nor down. They stop a little past the middle 98% of either, and the outermost then
    hold what lies ``beyond`` them, so each column adds up to 1.
    """
    limits, found = [(0.0, 0.0)], [moves for moves in (signals, usual) if len(moves)]
    for moves in found:
        low, high = np.quantile(moves, [0.01, 0.99])
        spare = (high - low) / 4
        limits.append((max(moves.min(), low - spare), min(moves.max(), high + spare)))
        limits.append((moves.mean(), moves.mean()))  # drawn too, so always within
    low, high = min(each[0] for each in limits), max(each[1] for each in limits)
    # More signals fill narrower ranges.
    raw = (high - low) / min(40, max(10, round(math.sqrt(len(signals))))) or 0.001
    size = 10.0 ** math.floor(math.log10(raw))
    width = next(size * step for step in (1, 2, 5, 10) if size * step >= raw * (1 - 1e-9))
    first, last = math.floor(low / width + 0.5), math.ceil(high / width - 0.5)
    edges = width * (np.arange(first, last + 2) - 0.5)

    def share(moves: np.ndarray) -> np.ndarray:
        if not len(moves):
            return np.full(len(edges) - 1, np.nan)
        return np.histogram(np.clip(moves, edges[0], edges[-1]), edges)[0] / len(moves)

    beyond = np.zeros(len(edges) - 1, dtype=bool)
    beyond[0] = any(moves.min() < edges[0] - width / 1e6 for moves in found)
    beyond[-1] = any(moves.max() > edges[-1] + width / 1e6 for moves in found)
    return pd.DataFrame(
        {
            "low": edges[:-1],
            "high": edges[1:],
            "signals": share(signals),
            "usual": share(usual),
            "beyond": beyond,
        }
    )


def contract_changes(ts: pd.Series, calendar_id: str | None, *, rolled: bool) -> pd.DatetimeIndex:
    """When a TAIFEX index futures series goes over to its next contract, each month ``ts`` covers.

    Prices on either side are two contracts', and the stored bars do not name theirs. A series
    librae rolls (``rolled``: its fills name their contract) changes as the roll session starts, a
    venue's alias as the expiring month stops trading, a session later. Empty for other calendars,
    and without the months the exchange calendar does not reach.
    """
    if calendar_id != TAIFEX_INDEX_CALENDAR or ts.empty:
        return pd.DatetimeIndex([], tz="UTC")
    months = pd.date_range(ts.min().normalize().replace(day=1), ts.max(), freq="MS")
    changes = []
    for month in months.strftime("%Y%m"):
        try:
            changes.append(
                session_bounds(taifex_roll_session(month), calendar_id)[0]
                if rolled
                else taifex_last_trading_close(month)
            )
        except ValueError:  # DateOutOfBounds: the calendar starts in 2000
            continue
    return pd.DatetimeIndex(changes, tz="UTC")


def signal_bars(
    bars: pd.DataFrame, signals: pd.DataFrame, side: int, since: pd.Timestamp | None
) -> pd.DatetimeIndex:
    """The bars the signals were known on: the last one to start by each signal's time.

    ``side`` picks the signals of one sign, 0 all of them. ``since`` is the run's
    first decision: no signal was looked for on the bars before it.
    """
    if side:
        signals = signals[np.sign(signals["signal_value"]) == side]
    ts = pd.DatetimeIndex(bars["ts"])
    fired = pd.DatetimeIndex(pd.to_datetime(signals["ts"], utc=True))
    at = np.unique(ts.searchsorted(fired, side="right") - 1)
    known = ts[at[at >= 0]]
    return known if pd.isna(since) else known[known >= since]


def signal_sides(
    signal_type: str, positive: int, negative: int, *, long: bool, short: bool
) -> list[tuple[int, bool | None]]:
    """The signals of one type and symbol to measure apart: the sign of each part, 0 for all of
    them, and whether they sell, None where that is not known.

    A signal's sign is the side of the position it opens or closes. A type without a negative
    value may not use the sign, so the sides the run traded, ``long`` and ``short``, say which way
    it goes. With both traded its signals cannot be told apart, and with none it is not known.
    One of ``STANDALONE_SIGNALS`` says so itself, whatever its values.
    """
    if signal_type in STANDALONE_SIGNALS:
        return [(0, STANDALONE_SIGNALS[signal_type])]
    opens = signal_type == "entry"
    if negative:
        found = [side for side, count in ((1, positive), (-1, negative)) if count]
        return [(side, opens != (side > 0)) for side in found]
    return [(0, None if long == short else opens != long)]


def measure_run_signals(
    bars: pd.DataFrame,
    signals: pd.DataFrame,
    side: int,
    *,
    sells: bool | None,
    since: pd.Timestamp | None,
    contract_changes: pd.DatetimeIndex,
    median_held: float | None,
    timeframe: str,
) -> SignalEffect:
    """``measure_signal_effect`` of a run's recorded ``signals`` at the numbers of bars later that
    suit it (``lengths_after``), from all the ``bars`` it stored.

    ``side`` and ``sells`` are one of ``signal_sides``, and ``since`` is as for ``signal_bars``.
    """
    fired = signal_bars(bars, signals, side, since)
    if since is not None and not pd.isna(since):
        bars = bars.iloc[pd.DatetimeIndex(bars["ts"]).searchsorted(since) :]
    lengths, detailed = lengths_after(median_held, len(bars))
    return measure_signal_effect(
        bars, fired, contract_changes, lengths, timeframe, sells=bool(sells), detailed=detailed
    )
