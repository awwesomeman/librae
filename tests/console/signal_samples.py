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
}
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
    if run_id == "run-signal-both":
        signals["exit"] = ts[fires + LASTS]
    return bars, signals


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
            return pd.DataFrame(
                {
                    "signal_type": sorted(signals),
                    "symbol": SYMBOL,
                    "positive": [len(signals[name]) for name in sorted(signals)],
                    "negative": 0,
                    "rolled": False,
                }
            )
        if sql == queries.SIGNAL_TRADES:
            return pd.DataFrame({"median_held": [None], "long": False, "short": False})
        if sql in (queries.FIRST_DECISION, queries.FIRST_BAR):
            return bars[["ts"]].head(1).reset_index(drop=True)
        if sql == queries.LATEST_MARKS:
            return (
                bars[["ts", "close"]]
                .tail(1)
                .assign(symbol=SYMBOL, calendar_id="24/7", session_mode="regular")
            )
        fired = signals[params[2]] if sql in (queries.RUN_SIGNALS, queries.SIGNAL_BARS) else ()
        read = signal_reference.answers(
            sql, params, bars, pd.DataFrame({"ts": fired, "signal_value": 1.0})
        )
        if read is not None:
            return read
        return query(sql, ("run-signals", *params[1:]))

    return wrapped
