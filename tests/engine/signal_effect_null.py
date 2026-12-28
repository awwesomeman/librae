"""How often the signal effect's 95% intervals call a signal that has none a clear one.

``uv run python -m tests.engine.signal_effect_null`` prints the rates, which are 5% where the
intervals are right, for each kind of signal and number of bars later. A run without an interval
counts as called clear, so that it cannot pass for a right one; ``none`` is the share of those.
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from itertools import repeat

import numpy as np
import pandas as pd
from librae.core.signal_effect import measure_signal_effect

BARS = 10_000
LATER = (1, 5, 20, 60)


def random_bars(
    rng: np.random.Generator, count: int, size: float | np.ndarray = 0.001
) -> pd.DataFrame:
    """Hourly bars of a random walk, each made of a few steps so that it has a high and a low, the
    first of them the gap from the last close to its open. ``size`` is how far price typically goes
    from a close to the next, or in each bar."""
    size = np.reshape(size, (-1, 1)) / np.sqrt(6)
    # Less half the variance, so that price, and not its logarithm, is expected to stay.
    steps = rng.normal(0, 1, (count, 6)) * size - size**2 / 2
    path = np.cumsum(steps).reshape(count, 6)
    return pd.DataFrame(
        {
            "ts": pd.date_range("2024-01-01", periods=count, freq="h", tz="UTC"),
            "open": np.exp(path[:, 0]),
            "high": np.exp(path.max(axis=1)),
            "low": np.exp(path.min(axis=1)),
            "close": np.exp(path[:, -1]),
        }
    )


def _dense(rng: np.random.Generator) -> tuple[pd.DataFrame, np.ndarray]:
    return random_bars(rng, BARS), np.flatnonzero(rng.random(BARS) < 0.3)


def _mostly(rng: np.random.Generator) -> tuple[pd.DataFrame, np.ndarray]:
    quiet = rng.choice(BARS // 50, BARS // 500, replace=False)
    return random_bars(rng, BARS), np.flatnonzero(~np.isin(np.arange(BARS) // 50, quiet))


def _some(rng: np.random.Generator, count: int) -> tuple[pd.DataFrame, np.ndarray]:
    return random_bars(rng, BARS), np.sort(rng.choice(BARS, count, replace=False))


def _sparse(rng: np.random.Generator) -> tuple[pd.DataFrame, np.ndarray]:
    return _some(rng, 200)


def _few(rng: np.random.Generator) -> tuple[pd.DataFrame, np.ndarray]:
    return _some(rng, 30)


def _bursts(rng: np.random.Generator) -> tuple[pd.DataFrame, np.ndarray]:
    bars, first = _some(rng, 60)
    fired = np.unique(first[:, None] + np.arange(10))
    return bars, fired[fired < BARS]


def _one_long_run(rng: np.random.Generator) -> tuple[pd.DataFrame, np.ndarray]:
    bars, places = _some(rng, 30)
    whole = rng.integers(30)
    fired = np.r_[np.delete(places, whole), places[whole] + np.arange(100)]
    return bars, np.unique(fired[fired < BARS])


def _volatile(rng: np.random.Generator) -> tuple[pd.DataFrame, np.ndarray]:
    level, noise = np.zeros(BARS), rng.normal(0, 0.12, BARS)
    for i in range(1, BARS):
        level[i] = 0.95 * level[i - 1] + noise[i]
    # It fires while the last day was volatile, which says nothing of where price goes.
    lately = pd.Series(level).rolling(24).mean().to_numpy()
    return random_bars(rng, BARS, 0.001 * np.exp(level)), np.flatnonzero(
        lately > np.nanquantile(lately, 0.9)
    )


KINDS = {
    "dense, 3 in 10 bars": _dense,
    "on 9 in 10 bars, off 50 at once": _mostly,
    "sparse, 200": _sparse,
    "bursts, 60 of 10 bars": _bursts,
    "few, 30": _few,
    "29 and a run of 100": _one_long_run,
    "in volatile times": _volatile,
}


def one_run(kind: str, seed: int) -> pd.DataFrame:
    """Whether each interval leaves out zero or is missing, and how many observations it is of."""
    rng = np.random.default_rng([list(KINDS).index(kind), seed])
    bars, places = KINDS[kind](rng)
    none = pd.DatetimeIndex([], tz="UTC")
    fired = pd.DatetimeIndex(bars["ts"].iloc[places])
    found = measure_signal_effect(bars, fired, none, LATER, "H1").by_bars
    return pd.DataFrame(
        {
            "change": ~((found["change"] - found["all_change"]).abs() <= found["change_error"]),
            "rises": ~((found["rises"] - found["all_rises"]).abs() <= found["rises_error"]),
            "edge": ~((found["edge"] - found["all_edge"]).abs() <= found["edge_error"]),
            "none": found[["change_error", "rises_error", "edge_error"]].isna().any(axis=1),
            "effective": found["effective"],
        }
    )


def rates(kind: str, runs: int, pool: ProcessPoolExecutor | None = None) -> pd.DataFrame:
    """The share of ``runs`` that each interval called clear, by the number of bars later."""
    each = (pool.map if pool else map)(one_run, repeat(kind), range(runs))
    return sum(run.astype(float) for run in each) / runs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=1_000)
    runs = parser.parse_args().runs
    with ProcessPoolExecutor(4) as pool:
        table = pd.concat({kind: rates(kind, runs, pool) for kind in KINDS})
    shares = dict.fromkeys(("change", "rises", "edge", "none"), "{:.1%}".format)
    print(table.to_string(formatters={**shares, "effective": "{:,.1f}".format}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
