"""Golden trade excursions shared by the library's tests and the console's SQL stand-in."""

from __future__ import annotations

import pandas as pd
import pytest

_FLAT = (100.0, 100.0, 100.0, 100.0)

# A long's entry and exit as (minutes after the first hourly bar's start, price), the bars as
# (open, high, low, close), and its MFE and MAE in percent. Backtest and sim stamp every fill with
# its bar's start; a broker stamps the moment of the fill.
TRADE_EXCURSION_CASES = [
    pytest.param(
        (0, 100.0), (0, 95.0), [(100, 120, 90, 110), _FLAT], 0.0, 5.0, id="stopped-in-the-entry-bar"
    ),
    pytest.param(
        (0, 100.0),
        (60, 95.0),
        [(100, 105, 99, 104), (115, 118, 94, 96), _FLAT],
        15.0,  # The stop's bar opened at 115; whether 118 came before the stop is unknown.
        5.0,
        id="exit-bar-opens-at-the-best-price",
    ),
    pytest.param(
        (0, 95.0),
        (120, 96.0),
        [(100, 101, 90, 92), (95, 96, 95, 96), (96, 97, 94, 95)],
        100 / 95,
        300 / 95,  # The limit's bar closed at 92.
        id="limit-inside-a-bar-that-closes-lower",
    ),
    pytest.param(
        (0, 100.0),
        (200, 100.0),
        [(100, 101, 99, 100), (100, 103, 97, 100), (100, 102, 98, 100), (100, 150, 60, 100)],
        3.0,
        3.0,
        id="broker-exit-inside-a-bar",
    ),
    pytest.param(
        (20, 100.0),
        (140, 101.0),
        [(100, 150, 60, 104), (104, 106, 98, 105), (107, 150, 60, 100)],
        7.0,
        2.0,
        id="broker-entry-and-exit-inside-bars",
    ),
    pytest.param(
        (0, 95.0), (0, 105.0), [(100, 120, 90, 110)], 1000 / 95, 0.0, id="limits-in-one-bar"
    ),
]


def trade_excursion_bars(rows: list[tuple[float, float, float, float]]) -> pd.DataFrame:
    """Hourly bars of ``rows`` from the start the cases count minutes from."""
    index = pd.date_range("2026-01-01", periods=len(rows), freq="h", tz="UTC")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=index, dtype=float)
