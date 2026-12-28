"""Whether stronger signals were followed by larger price changes, or by price that moved more
whichever way, for signals that say how strong they are.

``measure_signal_strength`` compares one market's own signals with one another through time. A
window after a signal is the one ``librae.core.signal_effect`` measures: from the open of the next
bar to the open so many bars on, left out where the run has no such bar or the contract changes
within. Its intervals are Newey-West's as there, of terms that keep their bar's place.

The main figure is the slope of a predictive regression, of the change on the strength. How well
the strength would have forecast is judged out of sample: each forecast comes from a regression on
the windows that had ended by then, and its squared error is compared with that of their average
change.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import pandas as pd

from librae.core import signal_effect
from librae.core.signal_effect import (
    FEW_SIGNALS,
    _effective,
    _effective_of_both,
    _half_width,
    _stretches,
    _window_starts,
    lengths_after,
    signal_bars,
)

# How many groups the signals are split into by strength: fifths, the usual number, or fewer where
# a fifth is too few signals to have an average. Two would not tell a steady rise from a step.
LEVELS = (5, 4, 3)
# The fewest separate signals any figure is given for: enough for the fewest groups.
FEWEST_SIGNALS = LEVELS[-1] * FEW_SIGNALS
# The part of the signals that comes before the first forecast. A regression on few of them
# forecasts badly whatever the strength is worth, and one on most leaves few forecasts to judge.
_LEARNED_FROM = 0.25
# The most points the line of the forecasts is kept at, more than a chart shows apart.
_MOST_POINTS = 500
# The bars the Bartlett weights reach over, in windows, as in ``signal_effect``.
_WINDOWS_WEIGHED = 3
# Those of how far price ranged reach further where the run is long, as a price change tells nothing
# of the next, but volatile times last for days however short a bar is, and the ranges in them are
# alike. They reach over this part of all bars, which is our own choice and holds the intervals near
# 95% where ``signal_strength_null`` has volatility and the strength last for days. A fixed part
# leaves few stretches to tell the spread by, so the interval has to be wider for it (Kiefer and
# Vogelsang, 2005): it is, by the Student's t of as many observations as there are stretches.
_PART_WEIGHED = 1 / 20
# In a short run they reach over this many times the root of the number of bars, which is then
# more. The rule and its 1.3 are Lazarus, Lewis, Stock and Watson's (2018, "HAR Inference:
# Recommendations for Practice").
_ROOT_WEIGHED = 1.3


@dataclass(frozen=True)
class StrengthAt:
    """What a run's signals of more and of less strength were followed by, so many bars later.

    A price change is a fraction of the start price, and an ``error`` half a 95% interval, NaN
    where it is not known.

    ``count`` signals are measured, the ``first`` to the ``last``. They are worth ``effective``
    ones whose windows share no bar. ``spread`` is one standard deviation of their strength, and
    ``slope`` how much more price changes for a signal so much stronger.

    ``r2`` is the out-of-sample R²: the part of the squared error of the average change so far
    that the strength took away. ``gained`` adds it up over time, and ends at ``r2``.

    ``levels`` has a row for each group of signals, from the lowest strength to the highest: the
    strength it goes ``up_to``, the average ``change`` and the ``error`` of its difference from
    ``usual``, every bar's. ``ends_error`` is that of the difference between its last row and its
    first. ``range`` is how far the highest price in the window was above the lowest, on average,
    with a ``range_error``, ``usual_range`` and ``ends_range_error`` as the change has, all NaN
    where it was not asked for. ``levels`` is empty where a group would have too few signals.
    """

    count: int
    first: pd.Timestamp | None
    last: pd.Timestamp | None
    effective: float
    spread: float
    slope: float
    slope_error: float
    r2: float
    r2_error: float
    gained: pd.Series
    usual: float
    usual_range: float
    levels: pd.DataFrame
    ends_error: float
    ends_range_error: float


def is_graded(values: pd.Series, signal_type: str, side: int) -> bool:
    """Whether the signals of one type and ``side`` say how strong they are: they are not all as
    strong. Exits do not: the size of one is no forecast of price."""
    strength = _strength_of(values, signal_type, side)
    return signal_type != "exit" and bool(strength.min() < strength.max())


def _strength_of(values: pd.Series, signal_type: str, side: int) -> pd.Series:
    """The strength of each signal stored with these ``values``, NaN for one that is not of this
    ``side``, or none.

    A signal to buy or to sell is as strong as its value is large, whatever its sign, and zero is
    none. A ``value`` that says neither is taken as it is: zero is one like any other.
    """
    values = values.astype(float)
    if signal_type == "value":
        return values
    sizes = values * side if side else values.abs()
    return sizes.where(sizes > 0)


def measure_run_strength(
    bars: pd.DataFrame,
    signals: pd.DataFrame,
    signal_type: str,
    side: int,
    *,
    since: pd.Timestamp | None,
    contract_changes: pd.DatetimeIndex,
    median_held: float | None,
) -> dict[int, StrengthAt]:
    """``measure_signal_strength`` of a run's recorded ``signals`` of one type and ``side``, as of
    ``signal_sides``, from all the ``bars`` it stored, at each number of bars later that has an
    ``EffectAt``.

    Buys are compared with buys and sells with sells, as each may come from a rule of its own, on
    a scale of its own. A stronger sell is one of a larger value, so what it is worth shows in a
    price that falls more. How far price ranged is measured of a ``value`` alone, which may say how
    much price will move and not which way.
    """
    strength = _strength_of(signals["signal_value"], signal_type, side)
    signals, strength = signals[strength.notna()], strength[strength.notna()]
    fired = signal_bars(bars, signals, 0, since)
    # The last signal known on a bar, where several are.
    recorded = pd.DatetimeIndex(pd.to_datetime(signals["ts"], utc=True))
    strength = pd.Series(strength.to_numpy(), recorded).sort_index()
    known = pd.DatetimeIndex(bars["ts"]).searchsorted(strength.index, side="right") - 1
    strength = strength.groupby(known).last()
    strength = strength[pd.DatetimeIndex(bars["ts"]).searchsorted(fired)].to_numpy()
    if since is not None and not pd.isna(since):
        bars = bars.iloc[pd.DatetimeIndex(bars["ts"]).searchsorted(since) :]
    _, lengths = lengths_after(median_held, len(bars))
    ranges = signal_type == "value"
    return measure_signal_strength(bars, fired, strength, contract_changes, lengths, ranges=ranges)


def measure_signal_strength(
    bars: pd.DataFrame,
    fired: pd.DatetimeIndex,
    strength: np.ndarray,
    contract_changes: pd.DatetimeIndex,
    lengths: Sequence[int],
    *,
    ranges: bool = False,
) -> dict[int, StrengthAt]:
    """Measure the signals ``fired`` on some of one symbol's ``bars``, each of a ``strength``, and
    with ``ranges`` how far price ranged after them too.

    ``bars``, ``fired`` and ``contract_changes`` are as for ``measure_signal_effect``. A strength
    can be any number, below zero too, as of a factor that is not yet a rule to buy or to sell:
    the figures say how the change goes with it, whichever way that is. Raises ``ValueError`` for
    what that refuses, and for a strength that is not finite.
    """
    columns = ("open", "high", "low") if ranges else ("open",)
    starts, (price, *extremes) = _window_starts(bars, fired, columns)
    ts = pd.DatetimeIndex(bars["ts"])
    if len(strength) != len(fired) or not np.isfinite(strength).all():
        raise ValueError("every signal must have a strength")
    rolls = ts.searchsorted(contract_changes)
    space = np.empty(len(ts) + 1)
    if ranges:
        # The highest and the lowest price so far of the window that starts at each bar.
        every = np.ones(len(ts), dtype=bool)
        high, low = (each.copy() for each in extremes)
        prices = signal_effect._Windows(price, high, low, every, sells=False)
    found = {}
    for before, k in zip([1, *lengths], lengths, strict=False):
        size = max(len(ts) - k, 0)
        kept = np.ones(size, dtype=bool)
        kept[:1] = False  # no signal is known before the first bar
        for first in rolls[rolls < len(ts)]:
            kept[max(first - k, 0) : first] = False
        moved = np.zeros(size)
        np.divide(price[k:], price[:size], out=moved, where=kept)
        moved[kept] -= 1
        ranged = None
        if ranges:
            prices.reach(before, k)
            # With the open the window ends at, as the change is of.
            ranged = np.maximum(prices.highest[:size], price[k:])
            ranged -= np.minimum(prices.lowest[:size], price[k:])
            ranged /= price[:size]
        whole = starts < size
        whole[whole] = kept[starts[whole]]
        at, ours = starts[whole], strength[whole]
        found[k] = _Windows(ts, moved, ranged, kept, at, ours, k, space).measure()
    return found


@dataclass(frozen=True)
class _Windows:
    """The windows of ``k`` bars of a run: by the bar each starts at, how far price ``moved`` in it,
    how far it ``ranged``, where that was asked for, and whether it is ``kept``, and those after the
    signals, ``at`` some of them."""

    ts: pd.DatetimeIndex
    moved: np.ndarray
    ranged: np.ndarray | None
    kept: np.ndarray
    at: np.ndarray
    strength: np.ndarray
    k: int
    space: np.ndarray  # room for a sum up to each bar, written over

    def measure(self) -> StrengthAt:
        at, x, y = self.at, self.strength, self.moved[self.at]
        effective, some = _effective(at, self.k), len(at) > 0
        spread = np.nan if not some else 0.0 if _alike(x) else float(np.std(x))
        slope, slope_error = self._slope(x, y)
        r2, r2_error, gained = self._out_of_sample(x, y)
        levels, ends_error, ends_range_error = self._levels(x) if some else _NO_LEVELS
        usual, usual_range = (
            float(each[self.kept].mean()) if each is not None and self.kept.any() else np.nan
            for each in (self.moved, self.ranged)
        )
        return StrengthAt(
            count=len(at),
            first=self.ts[at[0] - 1] if some else None,
            last=self.ts[at[-1] - 1] if some else None,
            effective=effective,
            spread=spread,
            slope=slope * spread,
            slope_error=slope_error * spread,
            r2=r2,
            r2_error=r2_error,
            gained=gained,
            usual=usual,
            usual_range=usual_range,
            levels=levels,
            ends_error=ends_error,
            ends_range_error=ends_range_error,
        )

    def _error(self, at: np.ndarray, influence: np.ndarray, reach: int, observed: float) -> float:
        """Half the 95% interval of a figure from its ``influence``s, a term for each window that
        starts ``at`` these bars, weighed over ``reach`` bars, of so many ``observed`` windows."""
        if not len(at):
            return np.nan
        # Bars before the first window and after the last add nothing but the reach either side.
        size = int(at[-1] - at[0]) + 1
        sums = self.space[: size + 1]
        sums[:] = 0
        sums[at - at[0] + 1] = influence
        np.cumsum(sums, out=sums)
        return _half_width(sums, reach, observed)

    @property
    def _reach(self) -> int:
        return _WINDOWS_WEIGHED * self.k

    def _slope(self, x: np.ndarray, y: np.ndarray) -> tuple[float, float]:
        if not len(x) or _alike(x):
            return np.nan, np.nan
        apart = x - x.mean()
        squares = float(apart @ apart)
        slope = float(apart @ y) / squares
        left = y - y.mean() - slope * apart
        worth = _effective(self.at, self._reach)
        return slope, self._error(self.at, apart * left / squares, self._reach, worth)

    def _levels(self, x: np.ndarray) -> tuple[pd.DataFrame, float, float]:
        for count in LEVELS:
            # Equal strengths stay together, so a strength of few values has as many groups.
            cuts = np.unique(np.quantile(x, np.arange(1, count) / count, method="lower"))
            cuts = cuts[cuts < x.max()]
            group = cuts.searchsorted(x)
            parts = [np.flatnonzero(group == each) for each in range(len(cuts) + 1)]
            if len(parts) >= LEVELS[-1] and all(
                _effective(self.at[part], self.k) >= FEW_SIGNALS for part in parts
            ):
                break
        else:
            return _NO_LEVELS
        change, error, ends_error = self._by_group(self.moved, parts, self._reach)
        ranged = range_error = ends_range_error = np.nan
        if self.ranged is not None:
            kept = np.count_nonzero(self.kept)
            lasts = round(max(_ROOT_WEIGHED * math.sqrt(kept), _PART_WEIGHED * kept))
            ranged, range_error, ends_range_error = self._by_group(
                self.ranged, parts, max(self._reach, lasts)
            )
        levels = {
            "up_to": [*cuts, np.nan],
            "change": change,
            "error": error,
            "range": ranged,
            "range_error": range_error,
        }
        return pd.DataFrame(levels), ends_error, ends_range_error

    def _by_group(
        self, values: np.ndarray, parts: list[np.ndarray], reach: int
    ) -> tuple[list[float], list[float], float]:
        """The average of the windows' ``values`` in each of the ``parts`` of the signals; the
        error of its difference from the average of every window; and that of the last part less
        the first. The errors are weighed over ``reach`` bars, and of as many observations as there
        are windows so far apart."""
        every = np.flatnonzero(self.kept)
        terms = np.zeros(len(self.kept))
        terms[every] = (values[every].mean() - values[every]) / len(every)
        averages, errors, own, observed = [], [], [], []
        for part in parts:
            at = self.at[part]
            others = self.kept.copy()
            others[at] = False
            observed += _effective_of_both(at, others, (reach,))
            average = values[at].mean()
            own.append((values[at] - average) / len(part))
            influence = terms.copy()
            influence[at] += own[-1]
            averages.append(average)
            errors.append(self._error(every, influence[every], reach, observed[-1]))
        ends = np.r_[parts[0], parts[-1]]
        order = ends.argsort()
        ends_error = self._error(
            self.at[ends[order]],
            np.r_[-own[0], own[-1]][order],
            reach,
            min(observed[0], observed[-1]),
        )
        return averages, errors, ends_error

    def _out_of_sample(self, x: np.ndarray, y: np.ndarray) -> tuple[float, float, pd.Series]:
        """How much less the forecasts from the strength were off than the average change so far.

        At a signal the windows are known that ended by the open of its own bar, as the next open
        is not known when that bar closes.
        """
        at, none = self.at, (np.nan, np.nan, _NO_FORECASTS)
        stretches = np.cumsum(_stretches(at, self.k)) if len(at) else np.empty(0)
        if len(stretches) < FEW_SIGNALS:
            return none
        needed = max(stretches[FEW_SIGNALS - 1], _LEARNED_FROM * len(at))
        known = at.searchsorted(at - 1 - self.k, side="right")
        first = int(known.searchsorted(needed))
        judged = _effective(at[first:], self.k)
        if judged < FEW_SIGNALS:
            return none
        n = known[first:]
        # Around the averages at the first forecast only for the sums to lose no digits: no
        # forecast depends on what they are, nor may on anything later.
        x, y = x - x[: n[0]].mean(), y - y[: n[0]].mean()
        sums = (np.cumsum(each)[n - 1] for each in (x, y, x * x, x * y))
        sx, sy, sxx, sxy = sums
        spread, usual = sxx - sx * sx / n, sy / n
        slope = np.divide(
            sxy - sx * sy / n, spread, out=np.zeros(len(n)), where=spread > 1e-12 * sxx
        )
        without = (y[first:] - usual) ** 2
        less = without - (y[first:] - usual - slope * (x[first:] - sx / n)) ** 2
        total = without.sum()
        if not total > 0 or not less.any():
            return none  # the strength never differed, so it had nothing to tell
        r2, line = less.sum() / total, np.cumsum(less) / total
        worth = _effective(at[first:], self._reach)
        error = self._error(at[first:], (less - r2 * without) / total, self._reach, worth)
        shown = np.unique(np.linspace(0, len(line) - 1, _MOST_POINTS).round().astype(int))
        gained = pd.Series(line[shown], index=self.ts[at[first:][shown] - 1].rename(None))
        return float(r2), error, gained


def _alike(strength: np.ndarray) -> bool:
    return bool(strength.min() == strength.max())


_NO_LEVELS = (
    pd.DataFrame(
        {name: [] for name in ("up_to", "change", "error", "range", "range_error")}, dtype=float
    ),
    np.nan,
    np.nan,
)
_NO_FORECASTS = pd.Series(index=pd.DatetimeIndex([], tz="UTC"), dtype=float)
