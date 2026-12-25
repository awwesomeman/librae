"""What price did after a signal against after every bar of the run, at each number of bars later.

``measure_signal_effect`` works from a run's bars in memory. A window of ``k`` bars
starts at the open of the bar after a signal's and ends at the close of the ``k``-th bar from
there, that first one included. It is left out where the run has too few bars, and where it holds a
contract change: prices on either side are two contracts'.

Windows that share bars are not separate observations, so the intervals are Newey-West's
(``_half_width``). Each average, and a ratio of two (by the delta method), is to first order a sum
of one term per bar, its influence, and so is a difference between the signals' and every bar's.
Taking the difference as one sum counts what the two have in common: the signals' own windows, and
those of the bars around them, are among every bar's.

A bar whose window is left out keeps its place in that sum with a term of zero. Two windows either
side of a gap are then as far apart as their bars are, and closing the gap would count windows that
share no bar as neighbours.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass

import numpy as np
import pandas as pd

from librae.core.utils import interval_to_timedelta

# The bars the Bartlett weights reach over, in windows. Over one window alone they would take in
# every lag at which windows share bars but count the variance as little as two thirds of what it
# is; over so many windows, as little as 1 - 1 / (3 * windows) of it. With three, an interval called
# 95% then misses up to about 6.5% of the time, however long the run is.
_WINDOWS_WEIGHED = 3
# The fewest observations that get an interval: ``_student`` is too narrow for fewer.
_FEWEST = 4


@dataclass(frozen=True)
class SignalEffect:
    """What price did after a run's signals, and after every bar, as fractions of the start price.

    ``by_bars`` has a row per number of bars later, from 1, the bar after the signal's, on. For the signals, and with ``all_``
    before the name for every bar with a signal or without: the ``count`` of windows, the average
    ``change``, the share that ``rises``, the average maximum favorable and adverse excursion
    ``mfe`` and ``mae``, and ``edge``, the one over the other. ``change_error`` and ``edge_error``
    are half the 95% interval of the signals' ``change`` and ``edge`` less every bar's. ``effective``
    is how many windows that share no bar the averages are as sure as, of those with a signal or of
    those without, whichever are fewer (``_effective``): with few, neither interval is to be relied
    on. Where every bar has a signal there is no difference, and both errors are zero.

    The other two are at the largest number of bars only. ``signals`` has a row per signal, by its
    bar's time: its ``change``, NaN where its window is left out, and the ``average`` over the
    ``count`` windows of every bar that had ended with the signal's own bar or before.
    ``all_changes`` has the change after each bar whose window is not left out, oldest first.
    """

    by_bars: pd.DataFrame
    signals: pd.DataFrame
    all_changes: np.ndarray


def measure_signal_effect(
    bars: pd.DataFrame,
    fired: pd.DatetimeIndex,
    contract_changes: pd.DatetimeIndex,
    horizon: int,
    timeframe: str,
    *,
    sells: bool = False,
) -> SignalEffect:
    """Measure the signals ``fired`` on some of one symbol's ``bars``, 1 to ``horizon`` bars later.

    Args:
        bars: ``ts``, the start of each bar, ``open``, ``high``, ``low`` and ``close``, oldest
            first. From the run's first decision on: every one of them counts as a bar on which a
            signal could have fired.
        fired: The start of the bar each signal was known on, oldest first, each once.
        contract_changes: When the series goes over to its next contract.
        horizon: The largest number of bars later.
        timeframe: How long a bar is, which tells when the last one ended.
        sells: Whether a fall is favorable.

    Raises:
        ValueError: ``horizon`` below one, times out of order, a signal on none of the bars, or a
            price that is not positive.
    """
    ts = pd.DatetimeIndex(bars["ts"])
    if horizon < 1:
        raise ValueError(f"horizon must be at least 1, got {horizon}")
    for name, times in (("bars", ts), ("fired", fired)):
        if not (times.is_monotonic_increasing and times.is_unique):
            raise ValueError(f"the times of {name} must be in order, each once")
    places = ts.get_indexer(fired)
    if (places < 0).any():
        raise ValueError("every signal must be on one of the bars")
    price, high, low, close = (bars[c].to_numpy(float) for c in ("open", "high", "low", "close"))
    if not all((each > 0).all() and np.isfinite(each).all() for each in (price, high, low, close)):
        raise ValueError("prices must be positive")

    count = len(bars)
    gaps = _gaps(ts, contract_changes, timeframe)
    kept = np.ones(count, dtype=bool)
    # Of those, the ones that no signal came before.
    others = np.ones(count + 1, dtype=bool)
    others[places + 1] = False
    # The highest and the lowest price so far of the window that starts at each bar.
    highest, lowest = high.copy(), low.copy()
    space = np.empty((5, count + 1))
    rows = []
    for k in range(1, horizon + 1):
        # Every array is by the bar its window starts at, up to the last one the run has whole.
        size = max(count - k + 1, 0)
        # No signal is known before the first bar, so no window starts there.
        out = [slice(0, 1), *(slice(max(first - k + 1, 0), last + 1) for first, last in gaps)]
        for each in out:
            kept[each] = others[each] = False
        whole = kept[:size]
        np.maximum(highest[:size], high[k - 1 :], out=highest[:size])
        np.minimum(lowest[:size], low[k - 1 :], out=lowest[:size])
        moved, up, down = space[:3, :size]
        np.divide(close[k - 1 :], price[:size], out=moved)
        np.divide(highest[:size], price[:size], out=up)
        np.divide(lowest[:size], price[:size], out=down)
        moved -= 1
        up -= 1
        np.subtract(1, down, out=down)
        for move in (moved, up, down):
            _clear(move, out)
        mfe, mae = (down, up) if sells else (up, down)

        at = places[places + 1 < size] + 1
        at = at[whole[at]]
        ours = _averages(moved[at], mfe[at], mae[at], len(at))
        every = _averages(moved, mfe, mae, int(np.count_nonzero(whole)))
        reach = _WINDOWS_WEIGHED * k
        effective, observed = _effective_of_both(at, others[:size], (k, reach))
        row = {**ours, "change_error": np.nan, "edge_error": np.nan, "effective": effective}
        term, sums = space[3, :size], space[4, : size + 1]
        if ours["count"] == every["count"] > 0:
            row["change_error"] = row["edge_error"] = 0.0
        elif len(at):
            # Each bar's influence, in units of one over the count of every bar's windows.
            np.subtract(every["change"], moved, out=term)
            _clear(term, out)
            term[at] += (moved[at] - ours["change"]) * (every["count"] / ours["count"])
            row["change_error"] = _half_width(term, reach, observed, sums) / every["count"]
            if np.isfinite(ours["edge"]) and np.isfinite(every["edge"]):
                np.multiply(mae, every["edge"], out=term)
                term -= mfe
                unit = every["count"] * every["mae"]
                own = unit / (ours["count"] * ours["mae"])
                term[at] += (mfe[at] - ours["edge"] * mae[at]) * own
                row["edge_error"] = _half_width(term, reach, observed, sums) / unit
        rows.append({**row, **{f"all_{name}": value for name, value in every.items()}})

    # What the last pass, at ``horizon``, left.
    change = np.full(len(places), np.nan)
    change[np.isin(places + 1, at)] = moved[at]
    ended = np.maximum(places - horizon + 2, 0)
    total, known = np.r_[0.0, np.cumsum(moved)], np.r_[0, np.cumsum(whole)]
    average = np.full(len(places), np.nan)
    np.divide(total[ended], known[ended], out=average, where=known[ended] > 0)
    signals = pd.DataFrame(
        {"change": change, "average": average, "count": known[ended]}, index=fired
    )
    by_bars = pd.DataFrame(rows, index=pd.RangeIndex(1, horizon + 1))
    return SignalEffect(by_bars, signals, moved[whole])


def _gaps(
    ts: pd.DatetimeIndex, contract_changes: pd.DatetimeIndex, timeframe: str
) -> list[tuple[int, int]]:
    """For each contract change, the first bar to end after it and the last to start before it.

    A window crosses it that ends with the first or a later bar and starts at the last or an
    earlier one. A bar ends where the next starts, so one with a change inside it is both.
    """
    if ts.empty:
        return []
    ends = ts[1:].append(ts[-1:] + interval_to_timedelta(timeframe))
    first = ends.searchsorted(contract_changes, side="right")
    last = ts.searchsorted(contract_changes, side="left") - 1
    inside = (first < len(ts)) & (last >= 0)
    return list(zip(first[inside].tolist(), last[inside].tolist(), strict=True))


def _clear(values: np.ndarray, out: list[slice]) -> None:
    for each in out:
        values[each] = 0


def _averages(moved: np.ndarray, mfe: np.ndarray, mae: np.ndarray, count: int) -> dict[str, float]:
    """The averages over ``count`` windows, of values that are zero for any other."""
    if not count:
        return {"count": 0, **dict.fromkeys(("change", "rises", "mfe", "mae", "edge"), np.nan)}
    favorable, adverse = mfe.sum() / count, mae.sum() / count
    return {
        "count": count,
        "change": moved.sum() / count,
        "rises": np.count_nonzero(moved > 0) / count,
        "mfe": favorable,
        "mae": adverse,
        "edge": favorable / adverse if adverse > 0 else np.nan,
    }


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

    Taken in order, each that is so far from the last one taken stands for itself and those up to
    the next. Where some stand for more than others the average is mostly theirs, so a long run of
    signals beside a few single ones is worth little more than one.
    """
    if not len(at):
        return 0.0
    bars, first, place = memoryview(at), [], 0
    while place < len(at):
        first.append(place)
        # The bars are whole numbers, each once, so the next is no more than ``length`` places on.
        place = bisect_left(bars, bars[place] + length, place + 1, min(place + length, len(at)))
    stands_for = np.diff(first, append=len(at))
    return len(at) ** 2 / float((stands_for**2).sum())


def _half_width(terms: np.ndarray, reach: int, observed: float, sums: np.ndarray) -> float:
    """Half the 95% interval of the sum of ``terms``, one per bar in time order.

    The variance is Newey and West's: the terms' autocovariances, with Bartlett weights that fall
    to zero at ``reach`` bars. That is the average of the squared sums over every run of ``reach``
    bars, those that hang over either end included, so it takes one pass however far they reach.
    ``sums`` is room for the running sum, and ``terms`` is written over.

    A sample average is closer to its own sample than the true one is, and few observations tell
    their spread badly. So, as for clustered errors, the variance is raised by ``observed`` over
    ``observed`` less one, and the interval is Student's t with that many degrees of freedom. NaN
    below ``_FEWEST`` observations.
    """
    if observed < _FEWEST:
        return np.nan
    sums[0] = 0
    np.cumsum(terms, out=sums[1:])
    total, size = sums[-1], len(terms)
    inner = min(reach, size)
    before, after = sums[1:inner], total - sums[size - inner + 1 : size]
    squares = before @ before + after @ after
    if reach > size:
        squares += (reach - size + 1) * total**2
    else:
        whole = terms[: size - reach + 1]
        np.subtract(sums[reach:], sums[: size - reach + 1], out=whole)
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
