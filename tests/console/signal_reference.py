"""The Signal page's reads as a plain loop over the bars, one window at a time.

The page's tests and preview have no database, so they read these instead, and ``signal_sql_check``
holds the SQL to the same rows on one. The tests also hold the console's own measurement of a
shorter run to them.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from librae.console import queries


def signal_windows(bars: pd.DataFrame, params: tuple) -> pd.DataFrame:
    """``SIGNAL_WINDOWS``'s rows."""
    times, _, _, length, parts, _, _, _, horizon = params
    places = {ts: n for n, ts in enumerate(bars["ts"])}
    rows = []
    for at in sorted(pd.Timestamp(ts) for ts in times):
        if at not in places:
            continue
        place = places[at]
        row = {"ts": at, "starts": pd.NaT, "start_price": None}
        lists = ("steps", "prices", "highs", "lows", "ends")
        row |= {"whole": None, **dict.fromkeys(lists)}
        path = bars.iloc[place + 1 : place + horizon + 1].reset_index(drop=True)
        if len(path):
            start = highest = lowest = path["open"][0]
            row |= {"starts": path["ts"][0], "start_price": start}
            row |= {"whole": place + horizon + 1 < len(bars), **{name: [] for name in lists}}
            for step, bar in enumerate(path.itertuples(), 1):
                highest, lowest = max(highest, bar.high), min(lowest, bar.low)
                if step in parts or step == len(path):
                    after = place + step + 1
                    price, ended = bar.close, bar.ts + length
                    if after < len(bars):
                        price, ended = bars["open"].iloc[after], bars["ts"].iloc[after]
                    row["steps"].append(step)
                    row["prices"].append(price)
                    row["highs"].append(max(highest, price))
                    row["lows"].append(min(lowest, price))
                    row["ends"].append(int(ended.timestamp()))
        rows.append(row)
    columns = ["ts", "starts", "start_price", "whole"]
    columns += ["steps", "prices", "highs", "lows", "ends"]
    return pd.DataFrame(rows, columns=columns)


def assert_same_windows(found: queries.Windows, expected: queries.Windows) -> None:
    """Fail unless both measured the same bars and price did the same after each."""
    for name in expected.rows.columns:
        ours, theirs = found.rows[name], expected.rows[name]
        if name == "ts":
            assert ours.tolist() == theirs.tolist()
        elif name in ("starts", "crosses"):
            np.testing.assert_array_equal(ours.to_numpy(), theirs.to_numpy(), err_msg=name)
        else:
            np.testing.assert_allclose(ours, theirs, rtol=1e-9, atol=1e-9, err_msg=name)
    np.testing.assert_array_equal(found.ends, expected.ends)
    for name in ("changes", "highs", "lows"):
        ours, theirs = getattr(found, name), getattr(expected, name)
        np.testing.assert_allclose(ours, theirs, rtol=1e-9, atol=1e-9, err_msg=name)


def average_bar(bars: pd.DataFrame, params: tuple) -> pd.DataFrame:
    """``AVERAGE_BAR``'s rows."""
    _, _, since, every, _, longest, fired, lengths, changes, _ = params
    if since is not None:
        bars = bars[bars["ts"] >= since].reset_index(drop=True)
    ts, price, moves = bars["ts"].tolist(), bars["open"].to_numpy(), {}
    # How many of the signals' bars come before each bar.
    passed = np.searchsorted(pd.DatetimeIndex(fired, tz="UTC"), pd.DatetimeIndex(ts)).tolist()
    for length in lengths:
        for start in range(every - 1, len(bars) - length, every):
            end = start + length
            if start and not any(ts[start] < change <= ts[end] for change in changes):
                before = passed[end] if length == longest else None
                moves.setdefault((before, length), []).append(price[end] / price[start] - 1)
    rows = []
    for (before, length), found in moves.items():
        up = sum(move > 0 for move in found)
        deviation = np.std(found, ddof=1) if len(found) > 1 else None
        rows.append((before, length, np.mean(found), deviation, up, len(found)))
    columns = ["before", "length", "change", "deviation", "rises", "bars"]
    return pd.DataFrame(rows, columns=columns)


def bars_at(bars: pd.DataFrame, params: tuple) -> pd.DataFrame:
    """``BARS_AT``'s rows."""
    times, _, _, length = params
    ts = bars["ts"]
    at = ts.searchsorted(pd.DatetimeIndex(times), side="right") - 1
    open_then = [n for n, time in zip(at, times, strict=True) if n >= 0 and time < ts[n] + length]
    return bars.loc[sorted(set(open_then)), ["ts"]].reset_index(drop=True)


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
        "rolled": False,
        "median_held": None,
        "long": False,
        "short": False,
        "first_bar": bars["ts"].iloc[0],
        "last_bar": bars["ts"].iloc[-1],
        "calendar_id": "24/7",
        "session_mode": "regular",
        "bars": min(len(bars), queries.MOST_BARS + 1),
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
    if sql == queries.SIGNAL_BARS:
        return signal_bars(bars, signals, params)
    if sql == queries.SIGNAL_WINDOWS:
        return signal_windows(bars, params)
    if sql == queries.AVERAGE_BAR:
        return average_bar(bars, params)
    if sql == queries.BARS_AT:
        return bars_at(bars, params)
    if sql == queries.BARS_AROUND:
        return bars_around(bars, params)
    if sql == queries.RUN_BARS_BETWEEN:
        *_, start, end, limit = params
        return bars[bars["ts"].between(start, end)].iloc[::-1].head(limit).reset_index(drop=True)
    if sql == queries.RUN_BARS_BUCKETS:
        seconds, *_, start, end = params
        return buckets(bars[bars["ts"].between(start, end)], seconds)
    return None
