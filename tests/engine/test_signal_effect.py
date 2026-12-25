"""The signal effect against a plain loop over windows, and its intervals where there is none."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from librae.core import signal_effect
from librae.core.signal_effect import measure_signal_effect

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


def expected_rows(bars, places, changes, horizon, sells):
    """``by_bars`` and the changes at ``horizon``, one window at a time."""
    rows = []
    for k in range(1, horizon + 1):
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
    return pd.DataFrame(rows, index=range(1, horizon + 1)), moves[:, 0]


# At the start of the run, between two bars, while the market was closed, and inside its last bar.
CHANGES = pd.DatetimeIndex(
    ["2024-01-01 00:00", "2024-01-03 05:00", "2024-01-05 07:30", "2024-01-07 15:30"], tz="UTC"
)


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
def test_every_figure_is_that_of_a_loop_over_windows(places, changes, sells) -> None:
    bars = random_bars(np.random.default_rng(1), 120)
    # The market was closed for a while: a window counts bars, not hours.
    bars.loc[70:, "ts"] += pd.Timedelta(hours=40)
    fired = pd.DatetimeIndex(bars["ts"][list(places)])
    effect = measure_signal_effect(bars, fired, changes, 24, "H1", sells=sells)
    rows, changed = expected_rows(bars, list(places), changes, 24, sells)

    rows = rows.reindex(columns=effect.by_bars.columns)
    pd.testing.assert_frame_equal(
        effect.by_bars, rows, check_dtype=False, check_index_type=False, rtol=1e-9, atol=1e-12
    )
    np.testing.assert_allclose(effect.signals["change"], changed[list(places)], atol=1e-12)
    np.testing.assert_allclose(effect.all_changes, changed[np.isfinite(changed)], atol=1e-12)
    for place, row in zip(places, effect.signals.itertuples(), strict=True):
        # The window of the bar 24 before the signal's ends with the signal's own.
        known = changed[: max(place - 23, 0)]
        known = known[np.isfinite(known)]
        assert row.count == len(known)
        assert row.average == pytest.approx(known.mean()) if len(known) else np.isnan(row.average)


@pytest.mark.parametrize("reach", [1, 2, 7, 39, 40, 41, 100])
def test_the_variance_is_that_of_the_autocovariances_one_lag_at_a_time(reach) -> None:
    terms = np.random.default_rng(2).normal(0.3, 1, 40)  # they need not add up to zero
    half = signal_effect._half_width(terms.copy(), reach, 11.0, np.empty(41))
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
    rows = measure_signal_effect(bars, fired, NO_CHANGES, 10, "H1").by_bars
    assert rows["effective"].tolist() == [4, *[pytest.approx(16 / 6)] * 9]
    assert np.isfinite(rows["change_error"]).tolist() == [False] * 10


def test_too_few_observations_get_no_interval() -> None:
    terms = np.random.default_rng(8).normal(0, 1, 40)
    for observed, given in ((1.0, False), (3.99, False), (4.0, True)):
        half = signal_effect._half_width(terms.copy(), 3, observed, np.empty(41))
        assert np.isfinite(half) == given


def test_the_t_quantile_is_the_tables() -> None:
    known = {3: 3.18245, 5: 2.57058, 10: 2.22814, 30: 2.04227, 1_000_000: 1.95997}
    assert [signal_effect._student(each) for each in known] == pytest.approx(
        list(known.values()), rel=2e-3
    )


def test_what_a_signal_could_have_known_does_not_change_with_later_bars() -> None:
    bars = random_bars(np.random.default_rng(3), 400)
    fired = pd.DatetimeIndex(bars["ts"][::7])
    before = measure_signal_effect(bars, fired, NO_CHANGES, 20, "H1").signals
    later = bars.copy()
    later.loc[201:, ["open", "high", "low", "close"]] *= 1.5
    after = measure_signal_effect(later, fired, NO_CHANGES, 20, "H1").signals

    known = fired <= bars["ts"][200]
    columns = ["average", "count"]
    pd.testing.assert_frame_equal(before.loc[known, columns], after.loc[known, columns])
    assert not np.allclose(before["average"][~known], after["average"][~known])


def test_a_run_too_short_for_any_window_has_none() -> None:
    bars = random_bars(np.random.default_rng(4), 5)
    effect = measure_signal_effect(bars, pd.DatetimeIndex(bars["ts"][1:2]), NO_CHANGES, 8, "H1")
    assert effect.by_bars["all_count"].tolist() == [4, 3, 2, 1, 0, 0, 0, 0]
    assert effect.by_bars["count"].tolist() == [1, 1, 1, 0, 0, 0, 0, 0]
    assert effect.by_bars["change_error"].isna().all()
    assert effect.signals["change"].isna().all() and not len(effect.all_changes)


def test_a_signal_on_every_bar_has_nothing_to_differ_from() -> None:
    bars = random_bars(np.random.default_rng(5), 300)
    rows = measure_signal_effect(bars, pd.DatetimeIndex(bars["ts"]), NO_CHANGES, 5, "H1").by_bars
    np.testing.assert_allclose(rows["change"], rows["all_change"])
    np.testing.assert_allclose(rows[["change_error", "edge_error"]], 0, atol=1e-12)


def test_input_it_cannot_measure_is_refused() -> None:
    bars = random_bars(np.random.default_rng(6), 50)
    ts = pd.DatetimeIndex(bars["ts"])
    for wrong, fired, horizon, message in (
        (bars, ts[:3], 0, "horizon"),
        (bars[::-1], ts[:3], 5, "times of bars"),
        (bars, ts[[2, 1]], 5, "times of fired"),
        (bars, ts[:1] + pd.Timedelta(minutes=5), 5, "on one of the bars"),
        (bars.assign(low=0.0), ts[:3], 5, "positive"),
    ):
        with pytest.raises(ValueError, match=message):
            measure_signal_effect(wrong, fired, NO_CHANGES, horizon, "H1")


@pytest.mark.parametrize("kind", signal_effect_null.KINDS)
def test_a_signal_without_effect_is_seldom_called_clear(kind) -> None:
    found = signal_effect_null.rates(kind, 40)
    # Fewer than so many are not to be judged, and may have no interval.
    found = found[found["effective"] >= 20]
    assert len(found) and not found["none"].any()
    # Of 40 at 5%, more than 7 are as rare as one in a thousand.
    assert (found[["change", "edge"]] <= 7 / 40).all(axis=None)
    assert found[["change", "edge"]].any(axis=None)
