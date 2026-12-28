"""Synthetic signal runs whose answer is known, for the Signal page's tests and preview.

Every run has hourly bars whose volatility clusters and follows the clock, as a market's does, so
a signal can look useful for either reason without being so.
"""

from __future__ import annotations

import functools
from collections.abc import Callable

import numpy as np
import pandas as pd
from librae.console import queries
from librae.core.signal_strength import is_graded

from tests.console import signal_reference

SYMBOL = "BTCUSDT"
BARS = 8_000
# The strategy name of each run, and what its signals truly carry.
RUNS = {
    "run-signal-direction": "Direction Works",
    "run-signal-volatility": "Volatility Only",
    "run-signal-echo": "Volatility Echo",
    "run-signal-random": "Random Signal",
    "run-signal-rare": "Rare Signal",
    "run-signal-both": "Two Signals",
    "run-signal-graded": "Graded Signal",
    "run-signal-graded-null": "Graded, Means Nothing",
    "run-signal-graded-buys": "Graded, Buys Only",
    "run-signal-graded-few": "Graded, Too Few",
    "run-signal-graded-sells": "Graded, Sells Only",
    "run-signal-graded-alone": "Buy Signal Alone",
    "run-signal-graded-index": "Fear Index",
}
# The type of the signals that no strategy traded.
STANDALONE = {"run-signal-graded-alone": "buy", "run-signal-graded-index": "value"}
# How much of its strength a graded signal keeps from bar to bar, and what a strength of one, a
# standard deviation, does to the bar after it.
STAYS, WORTH = 0.98, 0.00008
# What a real signal does to the bars after it.
LASTS, DRIFT, SHOCK = 12, 0.0008, 1.8


@functools.cache
def sample(run_id: str) -> tuple[pd.DataFrame, dict[str, pd.DatetimeIndex]]:
    """The run's bars and, by signal type, the bars its signals fired on."""
    rng = np.random.default_rng(list(RUNS).index(run_id))
    ts = pd.date_range(end=pd.Timestamp("2026-12-01", tz="UTC"), periods=BARS, freq="h")
    noise, level = rng.normal(0, 0.12, BARS), np.zeros(BARS)
    for i in range(1, BARS):
        level[i] = 0.95 * level[i - 1] + noise[i]
    fires = np.sort(rng.choice(np.arange(50, BARS - 60), 6 if "rare" in run_id else 200, False))
    if "echo" in run_id:
        # It fires when the last day was volatile, which says nothing the bars do not.
        lately = pd.Series(level).rolling(24).mean().to_numpy() + rng.normal(0, 0.15, BARS)
        fires = np.flatnonzero(lately > np.nanquantile(lately, 0.93))
    after = np.zeros(BARS, dtype=bool)
    for i in fires:
        after[i + 1 : i + 1 + LASTS] = True
    drift = DRIFT * after * (run_id in ("run-signal-direction", "run-signal-both"))
    # Between signals price gives the drift back, so the run ends about where it began.
    drift = drift - drift.mean()
    if "graded" in run_id:
        drift[1:] += WORTH * _pull(run_id)[:-1]
    shock = np.where(after & (run_id == "run-signal-volatility"), SHOCK, 1.0)
    clock = 1 + 0.5 * np.cos(2 * np.pi * (ts.hour.to_numpy() - 14) / 24)
    size = 0.0009 * np.exp(level) * clock * shock
    steps = rng.normal(0, 1, (BARS, 12)) * size[:, None] + drift[:, None] / 12
    path = np.cumsum(steps.ravel()).reshape(BARS, 12)
    close = 60_000 * np.exp(path[:, -1])
    opens = np.r_[60_000.0, close[:-1]]
    bars = pd.DataFrame(
        {
            "ts": ts,
            "open": opens,
            "high": np.maximum(opens, 60_000 * np.exp(path.max(axis=1))),
            "low": np.minimum(opens, 60_000 * np.exp(path.min(axis=1))),
            "close": close,
        }
    )
    signals = {"entry": ts[fires]}
    if "graded" in run_id:
        signals = {STANDALONE.get(run_id, "entry"): ts[~np.isnan(_strengths(run_id))]}
    if run_id == "run-signal-both":
        signals["exit"] = ts[fires + LASTS]
    return bars, signals


@functools.cache
def _strengths(run_id: str) -> np.ndarray:
    """What a graded run stored for its signal on each bar, NaN on those without one."""
    rng = np.random.default_rng([7, list(RUNS).index(run_id)])
    strength = _lasting(rng)
    if run_id == "run-signal-graded":
        # Buys come from one factor and sells from another, on a scale of its own.
        return np.where(strength > 0, strength, -20 * np.abs(_lasting(rng)))
    if "index" in run_id:
        return 20 * np.exp(strength / 3)  # above zero on every bar, as a volatility index
    if "buys" in run_id or "sells" in run_id or "alone" in run_id:
        return np.where(strength > 0, strength, np.nan)
    if "few" in run_id:
        return np.where(np.arange(BARS) % 700 == 0, strength, np.nan)
    return strength


def _lasting(rng: np.random.Generator) -> np.ndarray:
    factor = rng.normal(0, np.sqrt(1 - STAYS**2), BARS)
    for i in range(1, BARS):
        factor[i] += STAYS * factor[i - 1]
    return factor


def _pull(run_id: str) -> np.ndarray:
    """How the strength of each bar's signal moves price after it."""
    values = np.nan_to_num(_strengths(run_id))
    if "null" in run_id:
        return 0 * values
    if run_id == "run-signal-graded":
        return values.clip(0)  # what makes it sell means nothing
    if "index" in run_id:
        return 3 * np.log(values / 20)
    return -values if "sells" in run_id else values


def signal_values(run_id: str, fired: pd.DatetimeIndex) -> float | np.ndarray:
    """What the run stored as the value of each of its signals."""
    if "graded" not in run_id:
        return 1.0
    bars, _ = sample(run_id)
    return _strengths(run_id)[pd.DatetimeIndex(bars["ts"]).get_indexer(fired)]


def with_signal_runs(query: Callable[..., pd.DataFrame]) -> Callable[..., pd.DataFrame]:
    """``query`` with these runs added; anything else about them reads as the sample's own
    signal-only run."""

    def wrapped(sql: str, params: tuple = ()) -> pd.DataFrame:
        if sql == queries.SIGNAL_RUNS:
            rows = query(sql, params)
            own = rows[rows["run_id"] == "run-signals"]
            added = [own.assign(run_id=run_id, strategy_name=name) for run_id, name in RUNS.items()]
            return pd.concat([*added, rows], ignore_index=True)
        run_id = next((each for each in params if isinstance(each, str) and each in RUNS), None)
        if run_id is None:
            return query(sql, params)
        bars, signals = sample(run_id)
        if sql == queries.SIGNAL_SYMBOLS:
            sells = "sells" in run_id  # with values above zero, so its trades say which way
            values = [
                pd.Series(signal_values(run_id, signals[name]), signals[name])
                for name in sorted(signals)
            ]
            return pd.DataFrame(
                {
                    "signal_type": sorted(signals),
                    "symbol": SYMBOL,
                    "recorded": [len(each) for each in values],
                    "positive": [(each > 0).sum() for each in values],
                    "negative": [(each < 0).sum() for each in values],
                    **signal_reference.symbol_facts(bars, bars["ts"].iloc[0]),
                    "graded": [is_graded(each, "value", 0) for each in values],
                    "positive_graded": [is_graded(each, "entry", 1) for each in values],
                    "negative_graded": [is_graded(each, "entry", -1) for each in values],
                    **({"short": True} if sells else {}),
                }
            )
        kind = {queries.RUN_SIGNALS: 2, queries.SIGNAL_BARS: 2, queries.RUN_SIGNAL_VALUES: 4}
        fired = signals[params[kind[sql]]] if sql in kind else ()
        recorded = pd.DataFrame({"ts": fired, "signal_value": signal_values(run_id, fired)})
        read = signal_reference.answers(sql, params, bars, recorded)
        if read is not None:
            return read
        return query(sql, ("run-signals", *params[1:]))

    return wrapped
