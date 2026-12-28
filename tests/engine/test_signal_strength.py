"""The signal strength's figures against plain loops, and its intervals where there is none."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from librae.core import signal_effect
from librae.core.signal_strength import (
    FEWEST_SIGNALS,
    is_graded,
    measure_run_strength,
    measure_signal_strength,
)

from tests.engine import signal_strength_null
from tests.engine.signal_effect_null import random_bars
from tests.engine.test_signal_effect import NO_CHANGES, effective, newey_west, window

CHANGES = pd.DatetimeIndex(["2024-01-20 05:00", "2024-02-11 07:30"], tz="UTC")


def half_width(terms: np.ndarray, k: int, observed: float) -> float:
    variance = newey_west(terms, 3 * k) * observed / (observed - 1)
    return signal_effect._student(observed - 1) * variance**0.5


def a_market(
    count: int = 2_000, fires: float = 0.4, seed: int = 1
) -> tuple[pd.DataFrame, np.ndarray, np.ndarray]:
    """Bars, the places of the signals and how strong each is."""
    rng = np.random.default_rng(seed)
    bars = random_bars(rng, count)
    places = np.flatnonzero(rng.random(count) < fires)
    strength = rng.normal(0.1, 1, len(places)).round(3)
    return bars, places, np.where(strength == 0, 0.001, strength)


def measured(bars, places, strength, changes=NO_CHANGES, lengths=(1,)):
    fired = pd.DatetimeIndex(bars["ts"].iloc[places])
    return measure_signal_strength(bars, fired, strength, changes, lengths)


@pytest.mark.parametrize("k", [1, 6])
def test_every_figure_is_that_of_a_loop_over_windows(k) -> None:
    bars, places, strength = a_market()
    found = measured(bars, places, strength, CHANGES, (k,))[k]

    every = [window(bars, place, k, CHANGES) for place in range(len(bars))]
    moved = np.array([np.nan if each is None else each[0] for each in every])
    whole = np.isfinite(moved[places])
    at, x = places[whole], strength[whole]
    y = moved[at]
    assert (found.count, found.first, found.last) == (
        len(at),
        bars["ts"][at[0]],
        bars["ts"][at[-1]],
    )
    assert found.effective == pytest.approx(effective(at, k))
    assert found.spread == pytest.approx(strength.std())
    assert found.usual == pytest.approx(np.nanmean(moved[:-1]), rel=1e-2)

    def error(terms_at: np.ndarray, terms: np.ndarray, observed: float) -> float:
        placed = np.zeros(len(bars))
        np.add.at(placed, terms_at, terms)
        return half_width(placed, k, observed)

    slope, level = np.polyfit(x, y, 1)
    left = (y - level - slope * x) * (x - x.mean()) / ((x - x.mean()) ** 2).sum()
    assert found.slope == pytest.approx(slope * strength.std())
    spread = error(at, left, effective(at, 3 * k)) * strength.std()
    assert found.slope_error == pytest.approx(spread)

    told = y != 0
    up, rises = x[told] > 0, y[told] > 0
    assert found.hit == pytest.approx((up == rises).mean())
    by_chance = up.mean() * rises.mean() + (~up).mean() * (~rises).mean()
    assert found.chance == pytest.approx(by_chance)

    # Each forecast is of a regression on the windows that had ended by the open of the signal's
    # own bar, and its error is compared with that of their average.
    less, without = [], []
    for place, ours, change in zip(at, x, y, strict=True):
        known = at + 1 + k <= place
        if known.sum() < max(0.25 * len(at), 30) or effective(at[known], k) < 30:
            continue
        slope, level = np.polyfit(x[known], y[known], 1)
        without.append((change - y[known].mean()) ** 2)
        less.append(without[-1] - (change - level - slope * ours) ** 2)
    assert found.r2 == pytest.approx(sum(less) / sum(without), rel=1e-6)
    assert found.gained.iloc[-1] == pytest.approx(found.r2)

    groups = np.array_split(np.argsort(x, kind="stable"), len(found.levels))
    means = [y[each].mean() for each in groups]
    # Equal strengths are kept together, which moves a signal or two from group to group.
    np.testing.assert_allclose(found.levels["change"], means, atol=2e-4)
    low, high = x <= found.levels["up_to"].iloc[0], x > found.levels["up_to"].iloc[-2]
    ends = np.where(high, (y - y[high].mean()) / high.sum(), 0)
    ends -= np.where(low, (y - y[low].mean()) / low.sum(), 0)
    observed = min(effective(at[each], 3 * k) for each in (low, high))
    assert found.ends_error == pytest.approx(error(at, ends, observed))

    for start, row in found.periods.iterrows():
        month = bars["ts"][at].dt.tz_localize(None).dt.to_period("M").dt.start_time
        among = (month.dt.tz_localize("UTC") == start).to_numpy()
        assert found.unit == "month" and row["count"] == among.sum()
        apart = y[among & (x > 0)].mean() - y[among & (x < 0)].mean()
        assert row["difference"] == pytest.approx(apart)


def test_a_forecast_does_not_change_with_what_comes_later() -> None:
    bars, places, strength = a_market()
    k, cut = 5, 1_500
    before = measured(bars, places, strength, lengths=(k,))[k].gained
    later = bars.copy()
    later.loc[cut:, "open"] *= np.linspace(1, 3, len(bars) - cut)
    moved = np.where(places >= cut, -strength, strength)
    after = measured(later, places, moved, lengths=(k,))[k].gained
    # Both lines are shares of the whole error, which is another one: so the shape is compared.
    until = bars["ts"][cut - k - 1]
    ours, theirs = (line[:until] for line in (before, after))
    assert len(ours) > 100
    np.testing.assert_allclose(ours / ours.abs().max(), theirs / theirs.abs().max(), atol=1e-9)
    assert not np.allclose(before / ours.abs().max(), after / theirs.abs().max())


def test_a_window_starts_at_the_open_after_the_signal() -> None:
    """The change up to that open, which the strength is made from here, is not counted."""
    bars, *_ = a_market()
    opens = bars["open"].to_numpy()
    places = np.arange(len(bars) - 1)
    known_too_late = opens[1:] / opens[:-1] - 1
    at = measured(bars, places, known_too_late)[1]
    assert abs(at.slope) < 2 * at.slope_error
    at = measured(bars, places[:-1], known_too_late[1:])[1]
    assert at.slope == pytest.approx(known_too_late[1:].std(), rel=1e-6)


def test_signals_one_way_are_compared_by_their_size_alone() -> None:
    bars, places, strength = a_market()
    at = measured(bars, places, np.abs(strength) + 0.1)[1]
    assert np.isfinite([at.slope, at.slope_error, at.r2, at.r2_error]).all()
    assert np.isnan([at.hit, at.chance, at.hit_error, at.ends_error]).all()
    assert at.levels.empty and at.periods.empty and not at.unit


def test_equal_strengths_are_in_one_group() -> None:
    bars, places, strength = a_market()
    three = np.sign(strength) * np.where(np.abs(strength) > 1, 2.0, 1.0)
    levels = measured(bars, places, three)[1].levels
    assert levels["up_to"].tolist()[:-1] == [-1.0, 1.0] or levels["up_to"].tolist()[:-1] == [
        -2.0,
        -1.0,
        1.0,
    ]


@pytest.mark.parametrize(("fires", "groups"), [(0.2, 5), (0.066, 4), (0.05, 3), (0.03, 0)])
def test_fewer_signals_are_split_into_fewer_groups(fires, groups) -> None:
    bars, places, strength = a_market(fires=fires)
    at = measured(bars, places, strength)[1]
    assert len(at.levels) == groups
    assert (at.effective >= FEWEST_SIGNALS) == (groups > 0)


def test_a_run_too_short_for_any_window_has_no_figures() -> None:
    bars, *_ = a_market(count=10)
    at = measured(bars, np.array([8, 9]), np.array([1.0, 2.0]), lengths=(5,))[5]
    assert (at.count, at.first, at.last, at.effective) == (0, None, None, 0)
    assert np.isnan([at.slope, at.slope_error, at.r2]).all()
    assert at.gained.empty and at.levels.empty and at.periods.empty


def test_a_signal_without_a_strength_is_refused() -> None:
    bars, places, strength = a_market()
    for wrong in (strength[:-1], np.r_[strength[:-1], np.nan]):
        with pytest.raises(ValueError, match="strength"):
            measured(bars, places, wrong)


@pytest.mark.parametrize(
    ("values", "graded"),
    [
        ([1, 1, 1], False),
        ([1, -1, 1], False),
        ([1, -2, 1], False),
        ([1, 2], True),
        ([1, -1, -2], True),
        ([], False),
    ],
)
def test_signals_are_graded_where_those_of_one_way_differ(values, graded) -> None:
    assert is_graded(pd.Series(values, dtype=float)) is graded


def test_a_run_is_measured_on_the_bars_its_signals_were_known_on() -> None:
    bars, places, strength = a_market()
    since = bars["ts"][500]
    signals = pd.DataFrame({"ts": bars["ts"].iloc[places].to_numpy(), "signal_value": strength})
    signals["ts"] = pd.to_datetime(signals["ts"], utc=True)
    # Of two on one bar the later is the one known as it closes; the order they come in is not.
    twice = signals.iloc[[-1]].assign(signal_value=9.0)
    signals.loc[signals.index[-1], "ts"] += pd.Timedelta(seconds=7)
    signals = pd.concat([signals, twice]).sample(frac=1, random_state=0)
    of_run = {"since": since, "contract_changes": NO_CHANGES, "median_held": 12}
    found = measure_run_strength(bars, signals, sells=False, **of_run)
    ours = places >= 500
    _, lengths = signal_effect.lengths_after(12, len(bars) - 500)
    decided = bars.iloc[500:].reset_index(drop=True)
    expected = measured(decided, places[ours] - 500, strength[ours], lengths=lengths)
    assert list(found) == list(expected)
    for k, at in found.items():
        assert (at.count, at.first) == (expected[k].count, expected[k].first)
        assert at.slope == pytest.approx(expected[k].slope)

    other = measure_run_strength(bars, signals, sells=True, **of_run)
    assert other[1].slope == pytest.approx(-found[1].slope)


@pytest.mark.parametrize("kind", ["lasts 1 day", "sparse, 500"])
def test_a_strength_that_means_nothing_is_seldom_called_clear(kind) -> None:
    """The rate is 5% where the interval is right. ``signal_strength_null`` has the exact ones."""
    rates = signal_strength_null.rates(kind, 60)
    assert rates.loc[[1, 20], ["slope", "ends", "direction", "R2 above"]].max().max() <= 0.15


def test_a_strength_with_an_effect_is_found_at_its_size() -> None:
    found = signal_strength_null.rates("lasts 1 day", 40, worth=0.05).loc[1]
    assert found["found"] == pytest.approx(1, abs=0.1)
    assert found["slope"] <= 0.15 and found["ends"] > 0.9
    assert found["R2"] > 0
