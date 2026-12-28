"""How often the signal strength's 95% intervals call a strength that means nothing a clear one, and
how well they find one that does.

``uv run python -m tests.engine.signal_strength_null`` prints, for each kind of strength, side and
number of bars later, the share of runs in which each interval leaves out zero, 5% where it is right, and
the share without one, ``none``. ``--worth`` gives the strength that much of a bar's typical move:
``slope`` is then how often the interval of one bar later leaves out the true slope, and ``found``
the average estimate over the true one. That of more bars depends on how long the strength lasts.
"""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from itertools import product, repeat

import numpy as np
import pandas as pd
from librae.core.signal_strength import measure_signal_strength

BARS = 10_000
LATER = (1, 5, 20, 60)
# How far price typically goes in a bar.
MOVE = 0.001


def persistent(rng: np.random.Generator, stays: float, count: int = BARS) -> np.ndarray:
    """A strength of spread 1 that keeps this much of itself from one bar to the next."""
    steps = rng.normal(0, np.sqrt(1 - stays**2), count)
    steps[0] = rng.normal()
    for i in range(1, count):
        steps[i] += stays * steps[i - 1]
    return steps


def _new_every_bar(rng: np.random.Generator, moves: np.ndarray) -> np.ndarray:
    return persistent(rng, 0.0)


def _lasting(rng: np.random.Generator, moves: np.ndarray) -> np.ndarray:
    return persistent(rng, 0.97)


def _very_lasting(rng: np.random.Generator, moves: np.ndarray) -> np.ndarray:
    return persistent(rng, 0.997)


def _of_days(rng: np.random.Generator, moves: np.ndarray) -> np.ndarray:
    """Half of it is left after five days."""
    return persistent(rng, 0.5 ** (1 / 120))


def _wild(rng: np.random.Generator, moves: np.ndarray) -> np.ndarray:
    return persistent(rng, 0.9) * np.exp(persistent(rng, 0.97) / 2)


def _past(rng: np.random.Generator, moves: np.ndarray) -> np.ndarray:
    """How far price has come in the last day, which a random walk does not go on from."""
    return pd.Series(moves).rolling(24, min_periods=1).sum().to_numpy()


def _sparse(rng: np.random.Generator, moves: np.ndarray) -> np.ndarray:
    return np.where(rng.random(BARS) < 0.05, persistent(rng, 0.0), np.nan)


def _few(rng: np.random.Generator, moves: np.ndarray) -> np.ndarray:
    return np.where(rng.random(BARS) < 0.012, persistent(rng, 0.0), np.nan)


KINDS = {
    "new every bar": _new_every_bar,
    "lasts 1 day": _lasting,
    "lasts 10 days": _very_lasting,
    "wild": _wild,
    "the last day's change": _past,
    "sparse, 500": _sparse,
    "few, 120": _few,
    "lasts for days, as volatility": _of_days,
}
# How much of itself the volatility keeps from one bar to the next: usually half after 14 bars, and
# here after ten days, as a market's calm and volatile times last.
KEEPS = {"lasts for days, as volatility": 0.5 ** (1 / 240)}

SIDES = {0: "all", 1: "buys", -1: "sells"}


def priced(moves: np.ndarray) -> pd.DataFrame:
    """Hourly bars whose opens go so far from one to the next, the first from the open of 100, and
    whose prices do not go beyond them."""
    ts = pd.date_range("2024-01-01", periods=len(moves), freq="h", tz="UTC")
    price = 100 * np.exp(np.r_[0, np.cumsum(moves)])
    ends = np.stack([price[:-1], price[1:]])
    return pd.DataFrame({"ts": ts, "open": price[:-1], "high": ends.max(0), "low": ends.min(0)})


def one_run(kind: str, side: int, seed: int, worth: float = 0.0) -> pd.DataFrame:
    """Whether each interval leaves out zero, or for ``slope`` the true one.

    Of a ``side``, the strength is how far above zero the values are, or how far below: as the buys
    of a run are compared, or its sells. 0 takes them all as they are, of either sign.
    """
    rng = np.random.default_rng([list(KINDS).index(kind), seed])
    volatile = np.exp(persistent(rng, KEEPS.get(kind, 0.95)) / 2.5)
    # From each bar's open to the next one's.
    moves = rng.normal(0, 1, BARS) * MOVE * volatile
    strength = KINDS[kind](rng, moves)
    if side:
        strength = np.where(strength * side > 0, np.abs(strength), np.nan)
    # Known when its bar closes, so it can only show in the bars after.
    moves[1:] += worth * MOVE * np.nan_to_num(strength[:-1])
    bars, known = priced(moves), np.flatnonzero(~np.isnan(strength))
    fired, none = pd.DatetimeIndex(bars["ts"].iloc[known]), pd.DatetimeIndex([], tz="UTC")
    rows = {}
    found = measure_signal_strength(bars, fired, strength[known], none, LATER, ranges=True)
    for k, at in found.items():
        true = 0.0 if not worth else worth * MOVE * at.spread if k == 1 else np.nan
        levels = at.levels
        ends, wider = (
            levels[name].iloc[-1] - levels[name].iloc[0] if len(levels) else np.nan
            for name in ("change", "range")
        )
        rows[k] = {
            "slope": np.nan if np.isnan(true) else abs(at.slope - true) > at.slope_error,
            "ends": abs(ends) > at.ends_error,
            "range": abs(wider) > at.ends_range_error,
            "R2 above": at.r2 > at.r2_error,
            "R2 below": -at.r2 > at.r2_error,
            "none": pd.isna(
                [at.slope_error, at.ends_error, at.ends_range_error, at.r2_error]
            ).any(),
            "found": at.slope / true if true else np.nan,
            "R2": at.r2,
        }
    return pd.DataFrame(rows).T.astype(float)


def rates(
    kind: str,
    side: int,
    runs: int,
    worth: float = 0.0,
    pool: ProcessPoolExecutor | None = None,
) -> pd.DataFrame:
    """The averages of so many ``runs``, by the number of bars later."""
    each = (pool.map if pool else map)(
        one_run, repeat(kind), repeat(side), range(runs), repeat(worth)
    )
    return pd.concat(each).groupby(level=0).mean()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs", type=int, default=1_000)
    parser.add_argument("--worth", type=float, default=0.0)
    asked = parser.parse_args()
    with ProcessPoolExecutor(2) as pool:
        table = pd.concat(
            {
                (kind, name): rates(kind, side, asked.runs, asked.worth, pool)
                for kind, (side, name) in product(KINDS, SIDES.items())
            }
        )
    plain = {"found": "{:.2f}".format, "R2": "{:+.3%}".format}
    shares = dict.fromkeys(table.columns.difference([*plain]), "{:.1%}".format)
    print(table.to_string(formatters={**shares, **plain}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
