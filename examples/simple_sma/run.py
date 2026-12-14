"""Runnable example: the "run.py" a strategy repo is expected to write —
librae itself doesn't ship one (see architecture.md). Declares SmaCrossover
once as a StrategySpec; run_strategy runs it in backtest, sim and live.

    uv run python -m examples.simple_sma.run --mode backtest --no-db
    uv run python -m examples.simple_sma.run --mode sim --poll-seconds 5

See examples/README.md for what's librae's job vs yours in this file.
"""

from __future__ import annotations

from datetime import datetime
from functools import partial

import numpy as np
import pandas as pd
from librae import RunConfig, interval_to_timedelta
from librae.orchestration.cli import StrategyParts, StrategySpec, run_strategy

from .strategy import SmaCrossover, prepare_signals


def synthetic_history(
    symbol: str,
    timeframe: str,
    start: datetime,
    end: datetime,
    *,
    history_periods: int,
    session_mode: str,
) -> pd.DataFrame:
    """Stand-in for a real history source (a database or an exchange API) —
    swap this out. It returns the bars from ``history_periods`` before
    ``start`` through ``end``: a ``ts`` column of bar starts plus
    [open, high, low, close, volume]."""
    del symbol, session_mode
    step = interval_to_timedelta(timeframe)
    ts = pd.date_range(pd.Timestamp(start) - step * history_periods, end, freq=step)
    rng = np.random.default_rng(0)
    close = 100 * np.cumprod(1 + rng.normal(0, 0.01, len(ts)))
    return pd.DataFrame(
        {
            "ts": ts,
            "open": close,
            "high": close * 1.005,
            "low": close * 0.995,
            "close": close,
            "volume": rng.uniform(100, 1000, len(ts)),
        }
    )


def build(config: RunConfig) -> StrategyParts:
    params = config.params or {}
    return StrategyParts(
        strategy=SmaCrossover(),
        features=partial(prepare_signals, fast=params["fast"], slow=params["slow"]),
    )


SPEC = StrategySpec(build=build, history=synthetic_history)


if __name__ == "__main__":
    run_strategy("simple_sma", __file__, SPEC)
