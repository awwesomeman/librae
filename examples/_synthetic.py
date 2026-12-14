"""Shared helpers for the examples that run on calendar-aligned synthetic data."""

from __future__ import annotations

import exchange_calendars as xcals
import pandas as pd
from librae import RunConfig
from librae.orchestration.cli import build_run, setup_logging


def backtest_config(strategy_name: str, run_file: str) -> RunConfig:
    """The run's config from the command line, refusing sim and live.

    These examples run a direct ``Backtest`` on dated synthetic data, which
    no live feed can continue, so they stop before the strategy runs.
    """
    setup_logging()
    config, _options = build_run(strategy_name, run_file)
    if config.mode != "backtest":
        raise ValueError(
            f"{strategy_name!r} does not support mode={config.mode!r}: it runs on "
            "synthetic data. Use --mode backtest, or write a runner with real "
            "market-data, broker and state wiring (see examples/simple_sma)."
        )
    return config


def session_opens(
    calendar_id: str,
    *,
    start: str,
    periods: int,
) -> pd.DatetimeIndex:
    """Return consecutive canonical session opens for an exchange calendar."""
    if periods <= 0:
        raise ValueError("periods must be positive")

    calendar = xcals.get_calendar(calendar_id)
    first_session = calendar.date_to_session(pd.Timestamp(start), direction="next")
    sessions = calendar.sessions_window(first_session, periods)
    return pd.DatetimeIndex(calendar.schedule.loc[sessions, "open"])
