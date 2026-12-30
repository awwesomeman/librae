"""The Signal page's reads as a plain loop over the bars, one window at a time.

The page's tests and preview have no database, so they read these instead, and ``signal_sql_check``
holds the SQL to the same rows on one. The tests also hold the console's own measurement of a
shorter run to them.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from librae.console import queries
from librae.db import signal_effects, signal_strength


def signal_windows(bars: pd.DataFrame, params: tuple) -> pd.DataFrame:
    """``SIGNAL_WINDOWS``'s rows."""
    times, _, _, horizon, length, *_ = params
    places = {ts: n for n, ts in enumerate(bars["ts"])}
    rows = []
    for at in sorted(pd.Timestamp(ts) for ts in times):
        if at not in places:
            continue
        ahead = [*bars.iloc[places[at] + 1 :].head(horizon + 1).itertuples()]
        within, row = ahead[:horizon], {"ts": at, "whole": len(ahead) > horizon}
        if ahead:
            row |= {"starts": ahead[0].ts, "start_price": ahead[0].open}
            row |= {"ends": ahead[-1].ts, "end_price": ahead[-1].open}
            if not row["whole"]:
                row |= {"ends": ahead[-1].ts + length, "end_price": ahead[-1].close}
            row["highest"] = max(bar.high for bar in within)
            row["lowest"] = min(bar.low for bar in within)
        rows.append(row)
    columns = ["ts", "starts", "ends", "start_price", "end_price", "highest", "lowest", "whole"]
    return pd.DataFrame(rows, columns=columns)


def signal_bars(bars: pd.DataFrame, signals: pd.DataFrame, params: tuple) -> pd.DataFrame:
    """``SIGNAL_BARS``'s rows."""
    *_, side, _, since = params
    known = set()
    for signal in signals.itertuples():
        before = bars["ts"][bars["ts"] <= signal.ts]
        if len(before) and (not side or np.sign(signal.signal_value) == side):
            known.add(before.iloc[-1])
    kept = sorted(ts for ts in known if pd.isna(since) or ts >= since)
    return pd.DataFrame({"ts": pd.to_datetime(kept, utc=True)})


def signal_values(signals: pd.DataFrame, params: tuple) -> pd.DataFrame:
    """``RUN_SIGNAL_VALUES``'s rows."""
    seconds, origin, *_, side, _, start, end = params
    last = {}
    for signal in signals.sort_values("ts", kind="stable").itertuples():
        if start <= signal.ts <= end and (not side or np.sign(signal.signal_value) == side):
            past = (signal.ts - origin).total_seconds() % seconds
            last[signal.ts - pd.Timedelta(seconds=past)] = (signal.ts, signal.signal_value)
    rows = [(bucket, *found) for bucket, found in last.items()]
    return pd.DataFrame(rows, columns=["bucket", "ts", "signal_value"])


def bars_around(bars: pd.DataFrame, params: tuple) -> pd.DataFrame:
    """``BARS_AROUND``'s rows."""
    _, _, at, before, _, _, _, after = params
    through = bars[bars["ts"] <= at].tail(before)
    return pd.concat([through, bars[bars["ts"] > at].head(after)], ignore_index=True)


def buckets(bars: pd.DataFrame, seconds: int) -> pd.DataFrame:
    """``RUN_BARS_BUCKETS``'s rows."""
    rows: dict[pd.Timestamp, list] = {}
    for ts, start, high, low, close in bars.itertuples(index=False):
        past = (ts - queries.BUCKET_ORIGIN).total_seconds() % seconds
        row = rows.setdefault(ts - pd.Timedelta(seconds=past), [start, high, low, close])
        row[1:] = [max(row[1], high), min(row[2], low), close]
    columns = ["ts", "open", "high", "low", "close"]
    return pd.DataFrame([(ts, *row) for ts, row in rows.items()], columns=columns)


def symbol_facts(bars: pd.DataFrame, since: pd.Timestamp | None) -> dict[str, object]:
    """What ``SIGNAL_SYMBOLS`` tells of a symbol whose run closed no trades, by column."""
    return {
        "graded": False,
        "positive_graded": False,
        "negative_graded": False,
        "rolled": False,
        "median_held": None,
        "long": False,
        "short": False,
        "first_bar": bars["ts"].iloc[0],
        "last_bar": bars["ts"].iloc[-1],
        "calendar_id": "24/7",
        "session_mode": "regular",
        "bars": min(len(bars), queries.MOST_MEASURED + 1),
        "since": pd.NaT if since is None else since,
    }


def answers(
    sql: str, params: tuple, bars: pd.DataFrame, signals: pd.DataFrame
) -> pd.DataFrame | None:
    """What the page's reads of one symbol's bars and one type's signals return, else None."""
    bars = bars[["ts", "open", "high", "low", "close"]]
    if sql == queries.RUN_BARS:
        return bars
    if sql == queries.RUN_SIGNALS:
        return signals[["ts", "signal_value"]]
    if sql == queries.RUN_SIGNAL_VALUES:
        return signal_values(signals, params)
    if sql == queries.SIGNAL_BARS:
        return signal_bars(bars, signals, params)
    if sql == queries.SIGNAL_WINDOWS:
        return signal_windows(bars, params)
    if sql == queries.BARS_AROUND:
        return bars_around(bars, params)
    if sql == queries.RUN_BARS_BETWEEN:
        *_, start, end, limit = params
        return bars[bars["ts"].between(start, end)].iloc[::-1].head(limit).reset_index(drop=True)
    if sql == queries.RUN_BARS_BUCKETS:
        seconds, *_, start, end = params
        return buckets(bars[bars["ts"].between(start, end)], seconds)
    if sql in (signal_effects._SELECT, signal_strength._SELECT):
        return pd.DataFrame()  # nothing was stored with the run
    return None
