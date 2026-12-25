"""The signal effect against a plain loop over windows, and its intervals where there is none."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from librae.core import signal_effect
from librae.core.signal_effect import (
    differences_between,
    lengths_after,
    measure_run_signals,
    measure_signal_effect,
    signal_sides,
)

from tests.engine import signal_effect_null
from tests.engine.signal_effect_null import random_bars

NO_CHANGES = pd.DatetimeIndex([], tz="UTC")


def window(bars: pd.DataFrame, place: int, k: int, changes: pd.DatetimeIndex):
    """The change, MFE and MAE of a buy signal on the bar at ``place``, or None if left out."""
    path = bars.iloc[place + 1 : place + k + 1]
    if len(path) < k:
        return None
    after = bars["ts"][place + k + 1 :]
    end = after.iloc[0] if len(after) else path["ts"].iloc[-1] + pd.Timedelta(hours=1)
    if any(path["ts"].iloc[0] < change < end for change in changes):
        return None
    paid = path["open"].iloc[0]
    return (
        path["close"].iloc[-1] / paid - 1,
        path["high"].max() / paid - 1,
        1 - path["low"].min() / paid,
    )


def newey_west(terms: np.ndarray, reach: int) -> float:
    """The variance of a sum by its autocovariances, one lag at a time."""
    total = terms @ terms
    for lag in range(1, min(reach, len(terms))):
        total += 2 * (1 - lag / reach) * (terms[lag:] @ terms[:-lag])
    return total


def effective(places: np.ndarray, length: int) -> float:
    """How many signals ``length`` apart these are worth, one signal at a time."""
    groups, last = [], None
    for place in places:
        if last is None or place - last >= length:
            last = place
            groups.append(0)
        groups[-1] += 1
    return sum(groups) ** 2 / max(sum(each**2 for each in groups), 1)


def expected_rows(bars, places, changes, lengths, sells):
    """``by_bars`` and the changes at the last of the ``lengths``, one window at a time."""
    rows = []
    for k in lengths:
        found = [window(bars, place, k, changes) for place in range(len(bars))]
        moves = np.array([each or (np.nan,) * 3 for each in found])
        if sells:
            moves = moves[:, [0, 2, 1]]
        measured = np.isfinite(moves[:, 0])
        ours = np.isin(np.arange(len(bars)), places) & measured
        row, influence = {}, {"change": 0.0, "edge": 0.0}
        for name, among, sign in (("", ours, 1), ("all_", measured, -1)):
            count = among.sum()
            row[f"{name}count"] = count
            if not count:
                continue
            change, mfe, mae = moves[among].mean(axis=0)
            row |= {f"{name}change": change, f"{name}mfe": mfe, f"{name}mae": mae}
            row |= {f"{name}rises": (moves[among, 0] > 0).mean(), f"{name}edge": mfe / mae}
            influence["change"] += sign * np.where(among, moves[:, 0] - change, 0) / count
            ratio = (moves[:, 1] - mfe / mae * moves[:, 2]) / mae
            influence["edge"] += sign * np.where(among, ratio, 0) / count
        reach = signal_effect._WINDOWS_WEIGHED * k
        sides = [np.flatnonzero(each) for each in (ours, measured & ~ours) if each.any()]
        sides = sides if ours.any() else [[]]
        observed = min(effective(side, reach) for side in sides)
        for name, terms in influence.items():
            if len(sides) == 1 and ours.any():
                row[f"{name}_error"] = 0.0
            elif observed >= 4:
                terms = np.where(np.isfinite(terms), terms, 0)
                variance = newey_west(terms, reach) * observed / (observed - 1)
                row[f"{name}_error"] = signal_effect._student(observed - 1) * variance**0.5
        rows.append({**row, "effective": min(effective(side, k) for side in sides)})
    return pd.DataFrame(rows, index=lengths), moves[:, 0]


# At the start of the run, between two bars, while the market was closed, and inside its last bar.
CHANGES = pd.DatetimeIndex(
    ["2024-01-01 00:00", "2024-01-03 05:00", "2024-01-05 07:30", "2024-01-07 15:30"], tz="UTC"
)


@pytest.mark.parametrize("block", [7, 32_768])
@pytest.mark.parametrize("sells", [False, True])
@pytest.mark.parametrize(
    ("places", "changes"),
    [
        ([0, 1, 2, 30, 31, 47, 52, 53, 80, 81, 100, 112, 118, 119], CHANGES),
        (range(0, 120, 2), CHANGES[1:3]),
        ([5, 60, 61], NO_CHANGES),
        ([place for place in range(120) if place % 25 > 2], CHANGES[1:3]),
        (range(120), CHANGES),
        ([119], NO_CHANGES),
    ],
)
def test_every_figure_is_that_of_a_loop_over_windows(
    places, changes, sells, block, monkeypatch
) -> None:
    monkeypatch.setattr(signal_effect, "_BLOCK", block)
    # An average is told from three windows on here, or no signal of so few bars had one.
    monkeypatch.setattr(signal_effect, "WINDOWS_BEFORE", 3)
    bars = random_bars(np.random.default_rng(1), 120)
    # The market was closed for a while: a window counts bars, not hours.
    bars.loc[70:, "ts"] += pd.Timedelta(hours=40)
    fired = pd.DatetimeIndex(bars["ts"][list(places)])
    lengths = [*range(1, 11), 15, 24]
    effect = measure_signal_effect(bars, fired, changes, lengths, "H1", sells=sells, detailed=[24])
    rows, changed = expected_rows(bars, list(places), changes, lengths, sells)

    rows = rows.reindex(columns=effect.by_bars.columns)
    pd.testing.assert_frame_equal(
        effect.by_bars, rows, check_dtype=False, check_index_type=False, rtol=1e-9, atol=1e-12
    )
    found, ours = effect.at[24], changed[list(places)]
    measured = [place for place in places if np.isfinite(changed[place])]
    # Those that the run goes on after, to its end, without a contract change.
    left = {place: len(bars) - 1 - place for place in places if place not in measured}
    ended = sum(not bar or window(bars, at, bar, changes) is not None for at, bar in left.items())
    assert (found.crosses, found.ended) == (len(left) - ended, ended)
    ends = [bars["ts"][measured[each]] if measured else None for each in (0, -1)]
    assert [found.first, found.last] == ends
    np.testing.assert_allclose(found.median, np.nanmedian(ours) if measured else np.nan)
    np.testing.assert_allclose(found.all_median, np.nanmedian(changed))
    pd.testing.assert_frame_equal(
        found.shares,
        signal_effect.distribution(ours[np.isfinite(ours)], changed[np.isfinite(changed)]),
    )
    differences, early = {}, 0
    for place in measured:
        # The window of the bar 24 before the signal's ends with the signal's own.
        known = changed[: max(place - 23, 0)]
        known = known[np.isfinite(known)]
        if len(known) < 3 * 24:
            early += 1
            continue
        differences[bars["ts"][place]] = changed[place] - known.mean()
    assert found.early == early
    # The bars are hourly, so each signal has an hour to itself.
    assert list(found.over_time.index) == list(differences)
    np.testing.assert_allclose(found.over_time["total"], list(differences.values()), atol=1e-12)
    np.testing.assert_allclose(
        found.over_time["squares"], np.square(list(differences.values())), atol=1e-12
    )


@pytest.mark.parametrize("reach", [1, 2, 7, 39, 40, 41, 100])
def test_the_variance_is_that_of_the_autocovariances_one_lag_at_a_time(reach) -> None:
    terms = np.random.default_rng(2).normal(0.3, 1, 40)  # they need not add up to zero
    half = signal_effect._half_width(np.r_[0, np.cumsum(terms)], reach, 11.0)
    variance = newey_west(terms, reach) * 11 / 10
    assert half == pytest.approx(signal_effect._student(10.0) * variance**0.5)


def test_a_long_run_of_signals_is_worth_little_more_than_one() -> None:
    at = np.r_[np.arange(29) * 100, 5_000 + np.arange(100)]
    assert signal_effect._effective(at, 100) == pytest.approx(129**2 / (29 + 100**2))
    assert signal_effect._effective(np.arange(0, 3_000, 100), 100) == 30


def test_a_signal_on_nearly_every_bar_is_worth_the_bars_without_one() -> None:
    bars = random_bars(np.random.default_rng(7), 2_000)
    quiet = [300, 301, 900, 1_500]
    fired = pd.DatetimeIndex(bars["ts"].drop(quiet))
    rows = measure_signal_effect(bars, fired, NO_CHANGES, range(1, 11), "H1").by_bars
    assert rows["effective"].tolist() == [4, *[pytest.approx(16 / 6)] * 9]
    assert np.isfinite(rows["change_error"]).tolist() == [False] * 10


def test_too_few_observations_get_no_interval() -> None:
    terms = np.random.default_rng(8).normal(0, 1, 40)
    for observed, given in ((1.0, False), (3.99, False), (4.0, True)):
        half = signal_effect._half_width(np.r_[0, np.cumsum(terms)], 3, observed)
        assert np.isfinite(half) == given


def test_the_t_quantile_is_the_tables() -> None:
    known = {3: 3.18245, 5: 2.57058, 10: 2.22814, 30: 2.04227, 1_000_000: 1.95997}
    assert [signal_effect._student(each) for each in known] == pytest.approx(
        list(known.values()), rel=2e-3
    )


def test_what_a_signal_could_have_known_does_not_change_with_later_bars() -> None:
    bars = random_bars(np.random.default_rng(3), 400)
    fired = pd.DatetimeIndex(bars["ts"][::7])
    later = bars.copy()
    later.loc[301:, ["open", "high", "low", "close"]] *= 1.5
    before, after = (
        measure_signal_effect(each, fired, NO_CHANGES, [5], "H1", detailed=[5]).at[5].over_time
        for each in (bars, later)
    )
    # Those whose window has ended by then too.
    known = before.index <= bars["ts"][295]
    assert 10 < known.sum() < len(before)
    pd.testing.assert_frame_equal(before[known], after[known])
    assert not np.allclose(before["total"][~known], after["total"][~known])


def test_a_run_too_short_for_any_window_has_none() -> None:
    bars = random_bars(np.random.default_rng(4), 5)
    fired, lengths = pd.DatetimeIndex(bars["ts"][1:2]), range(1, 9)
    effect = measure_signal_effect(bars, fired, NO_CHANGES, lengths, "H1", detailed=[8])
    assert effect.by_bars["all_count"].tolist() == [4, 3, 2, 1, 0, 0, 0, 0]
    assert effect.by_bars["count"].tolist() == [1, 1, 1, 0, 0, 0, 0, 0]
    assert effect.by_bars["change_error"].isna().all()
    found = effect.at[8]
    assert (found.first, found.last, found.crosses, found.ended) == (None, None, 0, 1)
    assert np.isnan([found.median, found.all_median, found.middle]).all()
    assert found.over_time.empty and not found.early


def test_a_signal_on_every_bar_has_nothing_to_differ_from() -> None:
    bars = random_bars(np.random.default_rng(5), 300)
    fired = pd.DatetimeIndex(bars["ts"])
    rows = measure_signal_effect(bars, fired, NO_CHANGES, range(1, 6), "H1").by_bars
    np.testing.assert_allclose(rows["change"], rows["all_change"])
    np.testing.assert_allclose(rows[["change_error", "edge_error"]], 0, atol=1e-12)


def test_input_it_cannot_measure_is_refused() -> None:
    bars = random_bars(np.random.default_rng(6), 50)
    ts = pd.DatetimeIndex(bars["ts"])
    for wrong, fired, lengths, message in (
        (bars, ts[:3], [0, 1], "lengths"),
        (bars, ts[:3], [2, 1], "lengths"),
        (bars, ts[:3], [], "lengths"),
        (bars, ts[:3], [1, 3], "detailed"),
        (bars[::-1], ts[:3], [2, 5], "times of bars"),
        (bars, ts[[2, 1]], [2, 5], "times of fired"),
        (bars, ts[:1] + pd.Timedelta(minutes=5), [2, 5], "on one of the bars"),
        (bars, ts[-1:] + pd.Timedelta(hours=1), [2, 5], "on one of the bars"),
        (bars.assign(low=0.0), ts[:3], [2, 5], "positive"),
    ):
        with pytest.raises(ValueError, match=message):
            measure_signal_effect(wrong, fired, NO_CHANGES, lengths, "H1", detailed=[2])


@pytest.mark.parametrize("median_held", [None, np.nan, 0, 1, 3, 13, 24, 50, 249, 250, 840, 5_000])
def test_the_lengths_of_a_run_go_to_twice_what_it_holds(median_held) -> None:
    lengths, detailed = lengths_after(median_held, 100_000)
    usual = signal_effect.bars_after(median_held)
    step = max(1, usual // 4)
    # The usual number of bars and those that its reader steps to, a quarter at a time.
    assert {1, usual, usual + step} <= set(detailed) <= set(lengths)
    assert max(2 * usual, 24) - step < lengths[-1] <= max(2 * usual, 24)
    assert len(detailed) <= 24 and len(lengths) <= 530
    if lengths[-1] <= 500:
        assert lengths == list(range(1, lengths[-1] + 1))
    listed = {length for each in detailed for length in signal_effect.signal_lengths(each)}
    assert listed <= set(lengths)


def test_no_length_is_longer_than_the_run() -> None:
    assert lengths_after(20, 13) == (list(range(1, 11)), [1, 5, 10])
    assert lengths_after(20, 1) == lengths_after(20, 0) == ([1], [1])


def test_the_signals_are_told_apart_by_sign_and_by_the_sides_traded() -> None:
    assert signal_sides("entry", 5, 3, long=True, short=True) == [(1, False), (-1, True)]
    assert signal_sides("exit", 5, 3, long=True, short=True) == [(1, True), (-1, False)]
    assert signal_sides("entry", 0, 3, long=False, short=True) == [(-1, True)]
    assert signal_sides("entry", 5, 0, long=False, short=True) == [(0, True)]
    assert signal_sides("exit", 5, 0, long=True, short=False) == [(0, True)]
    for traded in (True, False):  # mixed, or not known
        assert signal_sides("entry", 5, 0, long=traded, short=traded) == [(0, None)]


def test_a_run_is_measured_from_its_first_decision_on() -> None:
    bars = random_bars(np.random.default_rng(9), 300)
    since = bars["ts"][100]
    # One is from before it, and one falls within a bar.
    times = bars["ts"][[50, 120, 160]] + pd.to_timedelta([0, 7, 0], unit="min")
    signals = pd.DataFrame({"ts": times, "signal_value": [1.0, 1.0, 1.0]})
    how = {"sells": None, "contract_changes": NO_CHANGES, "median_held": 6, "timeframe": "H1"}
    effect = measure_run_signals(bars, signals, 0, since=since, **how)
    rows = effect.by_bars
    assert (rows["count"][1], rows["all_count"][1]) == (2, 199)
    assert (effect.at[6].first, effect.at[6].last) == (bars["ts"][120], bars["ts"][160])


def test_periods_add_up_hours_however_they_are_cut() -> None:
    bars = random_bars(np.random.default_rng(10), 4_000)
    bars["ts"] = pd.date_range("2024-01-01", periods=len(bars), freq="10min", tz="UTC")
    fired = pd.DatetimeIndex(bars["ts"][np.random.default_rng(11).random(len(bars)) < 0.3])
    found = measure_signal_effect(bars, fired, NO_CHANGES, [9], "M10", detailed=[9]).at[9]
    assert found.over_time["count"].max() > 1
    edges = pd.DatetimeIndex(["2024-01-01", "2024-01-11 16:00", "2024-02-01", "2024-03-01"])
    parts = differences_between(found.over_time, edges.tz_localize("UTC"))
    whole = differences_between(found.over_time, edges.tz_localize("UTC")[[0, -1]]).iloc[0]

    assert parts["count"].sum() == whole["count"] == len(fired) - found.early - found.ended
    average = np.average(parts["difference"][:2], weights=parts["count"][:2])
    assert average == pytest.approx(whole["difference"])
    assert parts["count"][2] == 0 and np.isnan(parts["difference"][2])
    # The hours' ``together`` counts, for each signal, those in one stretch of nine bars.
    places = bars["ts"].searchsorted(fired)
    late = places[found.early : len(places) - found.ended]
    assert whole["separate"] == pytest.approx(effective(late, 9))
    assert (parts["error"][:2] > whole["error"]).all()


@pytest.mark.parametrize("kind", signal_effect_null.KINDS)
def test_a_signal_without_effect_is_seldom_called_clear(kind) -> None:
    found = signal_effect_null.rates(kind, 40)
    # Fewer than so many are not to be judged, and may have no interval.
    found = found[found["effective"] >= 20]
    assert len(found) and not found["none"].any()
    # Of 40 at 5%, more than 7 are as rare as one in a thousand.
    assert (found[["change", "edge"]] <= 7 / 40).all(axis=None)
    assert found[["change", "edge"]].any(axis=None)
