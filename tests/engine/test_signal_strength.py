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


def half_width(terms: np.ndarray, reach: int, observed: float) -> float:
    variance = newey_west(terms, reach) * observed / (observed - 1)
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


def measured(bars, places, strength, changes=NO_CHANGES, lengths=(1,), **how):
    fired = pd.DatetimeIndex(bars["ts"].iloc[places])
    return measure_signal_strength(bars, fired, strength, changes, lengths, **how)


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
    assert found.spread == pytest.approx(x.std())
    assert found.usual == pytest.approx(np.nanmean(moved[:-1]), rel=1e-2)

    def error(terms_at: np.ndarray, terms: np.ndarray, observed: float) -> float:
        placed = np.zeros(len(bars))
        np.add.at(placed, terms_at, terms)
        return half_width(placed, 3 * k, observed)

    slope, level = np.polyfit(x, y, 1)
    left = (y - level - slope * x) * (x - x.mean()) / ((x - x.mean()) ** 2).sum()
    assert found.slope == pytest.approx(slope * x.std())
    spread = error(at, left, effective(at, 3 * k)) * x.std()
    assert found.slope_error == pytest.approx(spread)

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


@pytest.mark.parametrize(("k", "count", "reach"), [(1, 2_000, 100), (6, 2_000, 99), (1, 600, 32)])
def test_how_far_price_ranged_is_that_of_a_loop_over_windows(k, count, reach) -> None:
    """From the open after the signal up to the open the window ends at, that one included."""
    bars, places, strength = a_market(count)
    lengths = (2, k) if k > 2 else (k,)
    found = measured(bars, places, strength, CHANGES, lengths, ranges=True)[k]
    opens, highs, lows = (bars[name].to_numpy() for name in ("open", "high", "low"))
    ranged = np.full(len(bars), np.nan)  # by the bar before the window
    for place in range(len(bars)):
        if window(bars, place, k, CHANGES) is None:
            continue
        inside, end = slice(place + 1, place + 1 + k), opens[place + 1 + k]
        most, least = max(highs[inside].max(), end), min(lows[inside].min(), end)
        ranged[place] = (most - least) / opens[place + 1]
    whole = np.isfinite(ranged[places])
    at, x, y = places[whole], strength[whole], ranged[places[whole]]
    assert found.usual_range == pytest.approx(np.nanmean(ranged[:-1]), rel=1e-3)
    groups = np.searchsorted(found.levels["up_to"].to_numpy()[:-1], x)
    means = [y[groups == n].mean() for n in range(len(found.levels))]
    np.testing.assert_allclose(found.levels["range"], means)

    assert len(means) == 5
    own = [np.where(groups == n, (y - means[n]) / (groups == n).sum(), 0) for n in range(5)]
    placed = np.zeros(len(bars))
    np.add.at(placed, at, own[-1] - own[0])
    # Over more bars than the change's: the ranges of volatile times are alike. It is a twentieth
    # of the windows, or in a short run 1.3 times their root.
    kept = np.isfinite(ranged[:-1]).sum()
    assert reach == round(max(kept / 20, 1.3 * kept**0.5)) > 3 * k
    observed = min(effective(at[groups == n], reach) for n in (0, 4))
    assert found.ends_range_error == pytest.approx(half_width(placed, reach, observed), rel=1e-6)
    # Each group's is of its difference from every window's.
    known = np.flatnonzero(np.isfinite(ranged[:-1]))
    terms = np.zeros(len(bars))
    terms[known] = (ranged[known].mean() - ranged[known]) / len(known)
    np.add.at(terms, at, own[2])
    # Wider than if there were any number of windows so far apart: there are some twenty.
    least = half_width(terms, reach, 1e9)
    assert 1.05 * least < found.levels["range_error"][2] < 1.2 * least


def test_how_far_price_ranged_is_measured_only_where_it_is_asked_for() -> None:
    """Of a value that says no way, and not of signals to buy or to sell. The rest is the same."""
    bars, places, strength = a_market()
    signals = pd.DataFrame({"ts": bars["ts"].iloc[places], "signal_value": np.abs(strength)})
    of_run = {"since": None, "contract_changes": NO_CHANGES, "median_held": None}
    value, *others = (
        measure_run_strength(bars, signals, kind, 0, **of_run)[24]
        for kind in ("value", "buy", "sell", "entry")
    )
    ranges = ["range", "range_error"]
    assert np.isfinite([value.usual_range, value.ends_range_error]).all()
    assert value.levels[ranges].notna().all(axis=None)
    for at in others:
        assert np.isnan([at.usual_range, at.ends_range_error]).all()
        assert at.levels[ranges].isna().all(axis=None) and len(at.levels) == 5
        pd.testing.assert_frame_equal(
            at.levels.drop(columns=ranges), value.levels.drop(columns=ranges)
        )
        assert (at.slope, at.ends_error, at.r2) == (value.slope, value.ends_error, value.r2)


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


def test_only_the_order_and_the_distance_of_strengths_count() -> None:
    """Not their sign: the same values above zero, as of buys alone, tell the same as across it."""
    bars, places, strength = a_market()
    across, above = (measured(bars, places, strength + up)[1] for up in (0, 10))
    np.testing.assert_allclose(across.levels["change"], above.levels["change"])
    np.testing.assert_allclose(across.gained, above.gained)
    for name in ("slope", "slope_error", "r2", "r2_error", "ends_error"):
        assert getattr(across, name) == pytest.approx(getattr(above, name)), name


def test_equal_strengths_are_in_one_group() -> None:
    bars, places, strength = a_market()
    three = np.sign(strength) * np.where(np.abs(strength) > 1, 2.0, 1.0)
    cuts = measured(bars, places, three)[1].levels["up_to"].tolist()[:-1]
    assert len(cuts) >= 2 and set(cuts) < {-2.0, -1.0, 1.0}


def test_values_too_alike_for_three_groups_are_not_split_into_two() -> None:
    """Two groups would not tell a steady rise from a step."""
    bars, places, _ = a_market(fires=0.8)
    turn = np.arange(len(places)) % 20
    alike = np.select([turn < 2, turn == 2], [-1.0, 2.0], 1.0)  # every fifth ends on a buy of 1
    at = measured(bars, places, alike)[1]
    assert at.levels.empty and np.isnan([at.ends_error, at.ends_range_error]).all()
    assert np.isfinite([at.slope, at.r2]).all()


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
    assert at.gained.empty and at.levels.empty


def test_a_signal_without_a_strength_is_refused() -> None:
    bars, places, strength = a_market()
    for wrong in (strength[:-1], *(np.r_[strength[:-1], each] for each in (np.nan, np.inf))):
        with pytest.raises(ValueError, match="strength"):
            measured(bars, places, wrong)


def test_input_it_cannot_measure_is_refused() -> None:
    """As what the signals were followed by is: the two are of the same bars."""
    bars, places, strength = a_market(count=300)
    fired = pd.DatetimeIndex(bars["ts"].iloc[places])
    for price in (0.0, -1.0, np.nan, np.inf):
        wrong = bars.assign(open=bars["open"].where(bars.index != 7, price))
        with pytest.raises(ValueError, match="positive"):
            measured(wrong, places, strength)
    for wrong, at in ((bars.iloc[::-1], fired), (bars, fired[::-1]), (bars, fired.shift(1, "s"))):
        with pytest.raises(ValueError, match=r"order|on one of the bars"):
            measure_signal_strength(wrong, at, strength, NO_CHANGES, (1,))


def test_later_values_do_not_cost_early_forecasts_their_digits() -> None:
    bars, places, strength = a_market()
    line = measured(bars, places, strength)[1].gained
    wild = np.where(np.arange(len(places)) == len(places) - 5, 1e9, strength)
    after = measured(bars, places, wild)[1].gained
    until = bars["ts"][places[-5] - 1]
    ours, theirs = (np.diff(each[:until]) for each in (line, after))
    assert len(ours) > 100 and np.ptp(theirs) > 0
    np.testing.assert_allclose(theirs / np.abs(theirs).max(), ours / np.abs(ours).max(), atol=1e-6)


def test_signals_that_are_all_as_strong_in_the_windows_there_are_tell_nothing() -> None:
    """The one that differs has no whole window: no figure is zero, or known to be."""
    bars, places, _ = a_market()
    alike = np.where(places >= len(bars) - 6, 2.0, 0.1)  # an average of many 0.1 is not 0.1
    at = measured(bars, places, alike, lengths=(5,))[5]
    assert at.effective > FEWEST_SIGNALS and at.spread == 0
    assert np.isnan([at.slope, at.slope_error, at.r2, at.r2_error]).all() and at.gained.empty


@pytest.mark.parametrize(
    ("values", "sides"),
    [
        ([1, 1, 1], []),
        ([1, -2, 1], []),
        ([1, 2], [0, 1]),
        ([1, 2, -5], [0, 1]),
        ([1, -1, -2], [0, -1]),
        ([], []),
        ([1, float("nan"), 1, 0], []),
    ],
)
def test_signals_are_graded_where_those_of_one_way_differ(values, sides) -> None:
    values = pd.Series(values, dtype=float)
    # All of them together, 0, are asked for only where none is below zero.
    asked = (1, -1) if (values < 0).any() else (0, 1, -1)
    assert [side for side in asked if is_graded(values, "entry", side)] == [
        s for s in sides if s in asked
    ]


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
    _, lengths = signal_effect.lengths_after(12, len(bars) - 500)
    decided = bars.iloc[500:].reset_index(drop=True)
    for side in (1, -1):
        found = measure_run_strength(bars, signals, "entry", side, **of_run)
        ours = (places >= 500) & (strength * side > 0)
        expected = measured(decided, places[ours] - 500, np.abs(strength[ours]), lengths=lengths)
        assert list(found) == list(expected)
        for k, at in found.items():
            assert (at.count, at.first) == (expected[k].count, expected[k].first)
            assert at.slope == pytest.approx(expected[k].slope)


def test_a_value_that_is_no_signal_has_no_strength() -> None:
    """Neither zero nor NaN buys or sells, nor takes the place of another on its bar."""
    bars, places, strength = a_market()
    signals = pd.DataFrame({"ts": bars["ts"].iloc[places], "signal_value": np.abs(strength)})
    rest = np.setdiff1d(np.arange(len(bars)), places)
    none = pd.DataFrame({"ts": bars["ts"].iloc[rest], "signal_value": 0.0})
    none.loc[none.index[::2], "signal_value"] = np.nan
    late = signals.assign(ts=signals["ts"] + pd.Timedelta(seconds=7), signal_value=np.nan)
    of_run = {"since": None, "contract_changes": NO_CHANGES, "median_held": None}
    for side in (0, 1):
        found = measure_run_strength(
            bars, pd.concat([signals, none, late]), "entry", side, **of_run
        )
        expected = measure_run_strength(bars, signals, "entry", side, **of_run)
        for k, at in found.items():
            assert (at.count, at.slope) == (expected[k].count, expected[k].slope)


def test_a_value_without_a_way_is_taken_as_it_is() -> None:
    """Zero and what is below it are values like any other, and only NaN is none."""
    bars, places, strength = a_market()
    strength[::7], strength[1::7] = 0.0, np.nan
    signals = pd.DataFrame({"ts": bars["ts"].iloc[places], "signal_value": strength})
    of_run = {"since": None, "contract_changes": NO_CHANGES, "median_held": None}
    known = ~np.isnan(strength)
    found = measure_run_strength(bars, signals, "value", 0, **of_run)[1]
    expected = measured(bars, places[known], strength[known])[1]
    assert (found.count, found.slope) == (expected.count, expected.slope)
    assert found.levels["up_to"].iloc[0] < 0 < found.levels["up_to"].iloc[-2]
    values = signals["signal_value"]
    assert is_graded(values, "value", 0) and not is_graded(values, "exit", 0)
    assert is_graded(pd.Series([0.0, 1.0]), "value", 0)
    assert not is_graded(pd.Series([0.0, 1.0]), "buy", 0)


def test_signals_may_be_recorded_in_more_than_one_zone() -> None:
    bars, places, strength = a_market()
    ts = bars["ts"].iloc[places]
    of_run = {"since": None, "contract_changes": NO_CHANGES, "median_held": None}
    zones = ("UTC", "Asia/Taipei", "America/New_York")
    mixed = [each.tz_convert(zones[n % 3]) for n, each in enumerate(ts)]
    found, expected = (
        measure_run_strength(
            bars, pd.DataFrame({"ts": at, "signal_value": strength}), "entry", 1, **of_run
        )
        for at in (pd.Series(mixed, dtype=object), ts.to_numpy())
    )
    assert found[1].slope == expected[1].slope


@pytest.mark.parametrize("side", [0, 1, -1])
@pytest.mark.parametrize("kind", ["lasts 1 day", "sparse, 500"])
def test_a_strength_that_means_nothing_is_seldom_called_clear(kind, side) -> None:
    """The rate is 5% where the interval is right. ``signal_strength_null`` has the exact ones."""
    rates = signal_strength_null.rates(kind, side, 100)
    assert rates.loc[[1, 20], ["slope", "ends", "range", "R2 above"]].max().max() <= 0.15


def test_calm_and_volatile_times_that_last_for_days_do_not_make_a_value_look_worth_anything() -> (
    None
):
    """Weighed over no more bars than their root, the range is called clear in one run of six."""
    rates = signal_strength_null.rates("lasts for days, as volatility", 0, 200)
    assert rates.loc[[1, 20, 60], "range"].max() <= 0.12
    assert rates["none"].max() == 0


def test_a_strength_with_an_effect_is_found_at_its_size() -> None:
    found = signal_strength_null.rates("lasts 1 day", 0, 40, worth=0.05).loc[1]
    assert found["found"] == pytest.approx(1, abs=0.1)
    assert found["slope"] <= 0.15 and found["ends"] > 0.9
    assert found["R2"] > 0
