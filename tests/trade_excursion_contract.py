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


# Four-hour bars of two sessions, the day's from 08:45 to 13:45 and the night's from 15:00: the
# bar of 12:45 lasts an hour, and the next one starts within four hours of it. As the cases above.
SESSION_BARS = pd.DataFrame(
    {
        "ts": pd.to_datetime(
            [f"2026-11-10 {at}+08:00" for at in ("08:45", "12:45", "15:00", "19:00", "23:00")]
        ).tz_convert("UTC"),
        "open": [100.0, 100.0, 101.0, 100.0, 100.0],
        "high": [101.0, 104.0, 102.0, 101.0, 101.0],
        "low": [99.0, 80.0, 99.0, 99.0, 99.0],
        "close": [100.0, 90.0, 100.0, 100.0, 100.0],
    }
)
SESSION_CASES = [
    # The day's last bar had ended by the night's open, so all of it counts.
    pytest.param(("08:45", 100.0), ("15:00", 101.0), 4.0, 20.0, id="out-at-the-next-session"),
    # It had ended before the entry too, and nothing of it counts.
    pytest.param(
        ("15:00", 101.0), ("19:00", 100.0), 100 / 101, 200 / 101, id="in-at-the-next-session"
    ),
    pytest.param(
        ("15:20", 101.0), ("19:10", 100.0), 0.0, 100 / 101, id="broker-fills-inside-both-bars"
    ),
    pytest.param(("12:45", 100.0), ("19:00", 100.0), 4.0, 20.0, id="over-the-break"),
    pytest.param(("12:45", 100.0), ("13:30", 95.0), 0.0, 5.0, id="inside-the-short-bar"),
]


def session_time(clock: str) -> pd.Timestamp:
    """A case's time of the day ``SESSION_BARS`` start on."""
    return pd.Timestamp(f"2026-11-10 {clock}+08:00").tz_convert("UTC")


def trade_excursion_bars(rows: list[tuple[float, float, float, float]]) -> pd.DataFrame:
    """Hourly bars of ``rows`` from the start the cases count minutes from."""
    index = pd.date_range("2026-01-01", periods=len(rows), freq="h", tz="UTC")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=index, dtype=float)
