"""Whether stronger signals were followed by larger price changes, for signals that say how strong
they are.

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

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise

import numpy as np
import pandas as pd

from librae.core.calendar_periods import Periods, calendar_periods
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

    ``hit`` is how often price went the way the signals pointed and ``chance`` how often it would
    have if they had pointed as often each way at random; ``hit_error`` is of the difference. The
    three are NaN where all signals point one way.

    ``levels`` has a row for each group of signals, from the lowest strength to the highest: the
    strength it goes ``up_to``, the average ``change`` and the ``error`` of its difference from
    ``usual``, every bar's. ``ends_error`` is that of the difference between its last row and its
    first. It is empty where a group would have too few signals.

    ``periods`` has a row for each calendar period, by its start in UTC, all of one ``unit``: the
    ``count`` of its signals, the ``difference`` between the average change after those that expect
    a rise and after those that expect a fall, and how many ``separate`` ones the fewer of the two
    are worth. It is empty without a ``unit`` that has enough of them, or where all signals point
    one way.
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
    hit: float
    chance: float
    hit_error: float
    usual: float
    levels: pd.DataFrame
    ends_error: float
    unit: str
    periods: pd.DataFrame


def is_graded(values: pd.Series) -> bool:
    """Whether signals say how strong they are: those of one sign have values of several sizes."""
    ways = (values[values > 0], values[values < 0])
    return any(len(way) and bool(way.min() < way.max()) for way in ways)


def measure_run_strength(
    bars: pd.DataFrame,
    signals: pd.DataFrame,
    *,
    sells: bool,
    since: pd.Timestamp | None,
    contract_changes: pd.DatetimeIndex,
    median_held: float | None,
) -> dict[int, StrengthAt]:
    """``measure_signal_strength`` of a run's recorded entry ``signals``, of either sign, from all
    the ``bars`` it stored, at each number of bars later that has an ``EffectAt``.

    ``sells`` is for a run whose signals all sell without a sign that says so.
    """
    signals = signals[signals["signal_value"].abs() > 0]  # neither zero nor NaN is a signal
    fired = signal_bars(bars, signals, 0, since)
    recorded = pd.DatetimeIndex(pd.to_datetime(signals["ts"], utc=True))
    values = pd.Series(signals["signal_value"].to_numpy(float), recorded)
    # The last signal known on a bar, where several are.
    values = values.sort_index()
    known = pd.DatetimeIndex(bars["ts"]).searchsorted(values.index, side="right") - 1
    values = values.groupby(known).last()
    values = values[pd.DatetimeIndex(bars["ts"]).searchsorted(fired)].to_numpy()
    if since is not None and not pd.isna(since):
        bars = bars.iloc[pd.DatetimeIndex(bars["ts"]).searchsorted(since) :]
    _, lengths = lengths_after(median_held, len(bars))
    return measure_signal_strength(
        bars, fired, -values if sells else values, contract_changes, lengths
    )


def measure_signal_strength(
    bars: pd.DataFrame,
    fired: pd.DatetimeIndex,
    strength: np.ndarray,
    contract_changes: pd.DatetimeIndex,
    lengths: Sequence[int],
) -> dict[int, StrengthAt]:
    """Measure the signals ``fired`` on some of one symbol's ``bars``, each of a ``strength``.

    ``bars``, ``fired`` and ``contract_changes`` are as for ``measure_signal_effect``. A strength
    is above zero where a rise is expected and below it where a fall is, the further the surer.
    Raises ``ValueError`` for what that refuses, and for a strength that is zero or not finite.
    """
    starts, (price,) = _window_starts(bars, fired, ("open",))
    ts = pd.DatetimeIndex(bars["ts"])
    if len(strength) != len(fired) or not (np.isfinite(strength) & (strength != 0)).all():
        raise ValueError("every signal must have a strength")
    rolls = ts.searchsorted(contract_changes)
    space = np.empty(len(ts) + 1)
    found = {}
    for k in lengths:
        size = max(len(ts) - k, 0)
        kept = np.ones(size, dtype=bool)
        kept[:1] = False  # no signal is known before the first bar
        for first in rolls[rolls < len(ts)]:
            kept[max(first - k, 0) : first] = False
        moved = np.zeros(size)
        np.divide(price[k:], price[:size], out=moved, where=kept)
        moved[kept] -= 1
        whole = starts < size
        whole[whole] = kept[starts[whole]]
        at, ours = starts[whole], strength[whole]
        found[k] = _Windows(ts, moved, kept, at, ours, k, space).measure()
    return found


@dataclass(frozen=True)
class _Windows:
    """The windows of ``k`` bars of a run: by the bar each starts at, how far price ``moved`` in it
    and whether it is ``kept``, and those after the signals, ``at`` some of them."""

    ts: pd.DatetimeIndex
    moved: np.ndarray
    kept: np.ndarray
    at: np.ndarray
    strength: np.ndarray
    k: int
    space: np.ndarray  # room for a sum up to each bar, written over

    def measure(self) -> StrengthAt:
        at, x, y = self.at, self.strength, self.moved[self.at]
        effective, some = _effective(at, self.k), len(at) > 0
        spread = np.nan if not some else 0.0 if _alike(x) else float(np.std(x))
        rises = x > 0
        both = some and bool(rises.any() and not rises.all())
        slope, slope_error = self._slope(x, y)
        r2, r2_error, gained = self._out_of_sample(x, y)
        hit, chance, hit_error = self._direction(rises, y) if both else (np.nan,) * 3
        levels, ends_error = self._levels(x, y) if both else _NO_LEVELS
        unit, periods = self._periods(rises, y) if both else ("", _NO_PERIODS)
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
            hit=hit,
            chance=chance,
            hit_error=hit_error,
            usual=float(self.moved[self.kept].mean()) if self.kept.any() else np.nan,
            levels=levels,
            ends_error=ends_error,
            unit=unit,
            periods=periods,
        )

    def _error(self, at: np.ndarray, influence: np.ndarray, observed: float) -> float:
        """Half the 95% interval of a figure from its ``influence``s, a term for each window that
        starts ``at`` these bars, of so many ``observed`` windows."""
        if not len(at):
            return np.nan
        # Bars before the first window and after the last add nothing but the reach either side.
        size = int(at[-1] - at[0]) + 1
        sums = self.space[: size + 1]
        sums[:] = 0
        sums[at - at[0] + 1] = influence
        np.cumsum(sums, out=sums)
        return _half_width(sums, self._reach, observed)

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
        return slope, self._error(self.at, apart * left / squares, _effective(self.at, self._reach))

    def _direction(self, rises: np.ndarray, y: np.ndarray) -> tuple[float, float, float]:
        """How often the way price went was the one expected, and how often it would be if the two had
        nothing to do with each other, without the windows price ended level in."""
        told = y != 0
        if not told.any():
            return np.nan, np.nan, np.nan
        signal, price = rises[told].astype(float), (y[told] > 0).astype(float)
        right = signal == price
        ours, up = signal.mean(), price.mean()
        hit, chance = right.mean(), ours * up + (1 - ours) * (1 - up)
        influence = right - hit - (signal - ours) * (2 * up - 1) - (price - up) * (2 * ours - 1)
        at = self.at[told]
        return hit, chance, self._error(at, influence / len(at), _effective(at, self._reach))

    def _levels(self, x: np.ndarray, y: np.ndarray) -> tuple[pd.DataFrame, float]:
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
        every = np.flatnonzero(self.kept)
        terms = np.zeros(len(self.kept))
        terms[every] = (self.moved[every].mean() - self.moved[every]) / len(every)
        errors, changes, own, observed = [], [], [], []
        for part in parts:
            at, change = self.at[part], y[part].mean()
            others = self.kept.copy()
            others[at] = False
            observed += _effective_of_both(at, others, (self._reach,))
            own.append((y[part] - change) / len(part))
            influence = terms.copy()
            influence[at] += own[-1]
            errors.append(self._error(every, influence[every], observed[-1]))
            changes.append(change)
        ends = np.r_[parts[0], parts[-1]]
        order = ends.argsort()
        ends_error = self._error(
            self.at[ends[order]],
            np.r_[-own[0], own[-1]][order],
            min(observed[0], observed[-1]),
        )
        up_to = [*cuts, np.nan]
        return pd.DataFrame({"up_to": up_to, "change": changes, "error": errors}), ends_error

    def _periods(self, rises: np.ndarray, y: np.ndarray) -> tuple[str, pd.DataFrame]:
        fired = self.ts[self.at - 1]

        def parts(periods: Periods) -> list[tuple[np.ndarray, np.ndarray]]:
            """The signals of each period that expect a rise and those that expect a fall."""
            places = fired.searchsorted(periods.edges)
            each = [np.arange(*ends) for ends in pairwise(places)]
            return [(among[rises[among]], among[~rises[among]]) for among in each]

        def separate(periods: Periods) -> np.ndarray:
            return np.array(
                [min(_effective(self.at[way], self.k) for way in ways) for ways in parts(periods)]
            )

        periods = calendar_periods(self.ts[0], self.ts[-1], "UTC", separate, FEW_SIGNALS)
        if not periods.unit:
            return "", _NO_PERIODS
        rows = []
        for ways in parts(periods):
            if not all(map(len, ways)):
                rows.append((np.nan, np.nan))
                continue
            up, down = (y[way].mean() for way in ways)
            influence = np.r_[(y[ways[0]] - up) / len(ways[0]), (down - y[ways[1]]) / len(ways[1])]
            among = np.concatenate(ways)
            order = among.argsort()
            observed = min(_effective(self.at[way], self._reach) for way in ways)
            rows.append((up - down, self._error(self.at[among[order]], influence[order], observed)))
        table = pd.DataFrame(rows, columns=["difference", "error"], index=periods.edges[:-1])
        count = [sum(map(len, ways)) for ways in parts(periods)]
        table = table.assign(count=count, separate=separate(periods))
        return periods.unit, table[_NO_PERIODS.columns]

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
        error = self._error(
            at[first:], (less - r2 * without) / total, _effective(at[first:], self._reach)
        )
        shown = np.unique(np.linspace(0, len(line) - 1, _MOST_POINTS).round().astype(int))
        gained = pd.Series(line[shown], index=self.ts[at[first:][shown] - 1].rename(None))
        return float(r2), error, gained


def _alike(strength: np.ndarray) -> bool:
    return bool(strength.min() == strength.max())


_NO_LEVELS = (
    pd.DataFrame({name: [] for name in ("up_to", "change", "error")}, dtype=float),
    np.nan,
)
_NO_PERIODS = pd.DataFrame(
    {name: [] for name in ("count", "difference", "error", "separate")},
    index=pd.DatetimeIndex([], tz="UTC"),
    dtype=float,
)
_NO_FORECASTS = pd.Series(index=pd.DatetimeIndex([], tz="UTC"), dtype=float)
