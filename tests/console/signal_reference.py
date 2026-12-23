"""The Signal page's reads worked out in pandas, as the console's SQL answers them.

The page's tests and preview have no database, so they read these instead, and
``signal_sql_check`` holds both to the same answers on one. Every bar is measured at once by
shifting whole columns, a different way to the same definitions as the SQL's window by window.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
from librae.console import queries

COLUMNS = [
    "ts",
    "clock",
    "period",
    "fifth",
    "start_price",
    "end_price",
    "end_range",
    "crosses",
    "to_next",
    "changes",
    "ranges",
    "bars",
]


def forward_moves(
    bars: pd.DataFrame, step: int, *, from_open: bool, changes: list = ()
) -> pd.DataFrame:
    """Per bar, what price did from the next bar to ``step`` bars after that one.

    ``change`` runs to that bar's close and ``range`` is the highest less the lowest price on the
    way, both as fractions of the start price. NaN where the bars run out or ``crosses`` one of
    ``changes``: a bar ends where the next starts, so one with a change inside it is on both
    contracts.
    """
    start = bars["open" if from_open else "close"].shift(-1)
    ahead = -(step + 1)
    # From an open the start bar's whole range follows it; from a close, only its close.
    span = step + 1 if from_open else step
    known = pd.concat([start, bars["close"].shift(-1)], axis=1)
    highest = np.maximum(bars["high"].rolling(span).max().shift(ahead), known.max(axis=1))
    lowest = np.minimum(bars["low"].rolling(span).min().shift(ahead), known.min(axis=1))
    crosses = _crossing(bars, step, changes)
    moves = pd.DataFrame(
        {"change": bars["close"].shift(ahead) / start - 1, "range": (highest - lowest) / start}
    )
    moves[crosses] = np.nan
    return moves


def _crossing(bars: pd.DataFrame, step: int, changes: list) -> np.ndarray:
    """Which bars' windows, as far as the bars go, hold a change after their start bar's start."""
    if not len(changes):
        return np.zeros(len(bars), dtype=bool)
    at = pd.to_datetime(list(changes), utc=True)
    started = pd.Series(at.searchsorted(bars["ts"], side="right"), index=bars.index)
    ends = bars["ts"].shift(-1).fillna(bars["ts"].iloc[-1])
    ended = at.searchsorted(ends, side="left")
    last = np.minimum(np.arange(len(bars)) + step + 1, len(bars) - 1)
    return (started.shift(-1) < ended[last]).to_numpy()


def average_bar(bars: pd.DataFrame, params: tuple) -> pd.DataFrame:
    """``AVERAGE_BAR``'s row."""
    lengths = [n - 1 for n in params[: 3 * queries.AVERAGE_LENGTHS : 3]]
    from_open, changes, _, _, _, since = params[3 * queries.AVERAGE_LENGTHS :]
    if since is not None:
        bars = bars[bars["ts"] >= since].reset_index(drop=True)
    row = {}
    for i, step in enumerate(lengths):
        change = forward_moves(bars, step, from_open=from_open, changes=changes)["change"].dropna()
        row[f"change_{i}"] = change.mean() if len(change) else None
        row[f"rises_{i}"], row[f"bars_{i}"] = int((change > 0).sum()), len(change)
    return pd.DataFrame([row])


def signal_windows(bars: pd.DataFrame, signals: pd.DataFrame, params: tuple) -> pd.DataFrame:
    """``SIGNAL_WINDOWS``'s rows, from the bars' last versions and one type's signals."""
    _, _, _, side, since, zone, changes, from_open, steps, horizon, lookback, periods = params
    if side:
        signals = signals[np.sign(signals["signal_value"]) == side]
    ts = pd.DatetimeIndex(bars["ts"])
    known_on = np.unique(ts.searchsorted(pd.DatetimeIndex(signals["ts"]), side="right") - 1)
    decided = np.arange(len(bars)) >= (0 if since is None else ts.searchsorted(since))
    fired = np.isin(np.arange(len(bars)), known_on) & decided
    clock = pd.Series(ts.tz_convert(zone).time)
    chosen = np.flatnonzero(clock.isin(set(clock[fired])).to_numpy() & decided)

    moves = [forward_moves(bars, n, from_open=from_open, changes=changes) for n in steps]
    change = np.column_stack([m["change"] for m in moves])
    spans = np.column_stack([m["range"] for m in moves])
    moved = ((bars["high"] - bars["low"]) / bars["close"] * 1e9).round()
    volatility = moved.rolling(lookback).mean()
    whole = np.isfinite(change[:, -1]) & volatility.notna().to_numpy()

    out = pd.DataFrame({"at": chosen, "ts": ts[chosen], "clock": clock[chosen].to_numpy()})
    out["period"] = pd.to_datetime(list(periods), utc=True).searchsorted(out["ts"], side="right")
    out["fifth"] = np.nan
    for _, group in out[whole[chosen]].groupby("clock"):
        ordered = group.assign(v=volatility[group["at"]].to_numpy()).sort_values(["v", "ts"])
        for n, part in enumerate(np.array_split(ordered.index.to_numpy(), 5), start=1):
            out.loc[part, "fifth"] = n

    mine = out[fired[chosen]].reset_index(drop=True)
    crossed = _crossing(bars, horizon, changes)
    rows = []
    for i, row in enumerate(mine.itertuples()):
        first, end = row.at + 1, min(row.at + 1 + horizon, len(bars) - 1)
        got = {name: getattr(row, name) for name in ("ts", "clock", "period", "fifth")}
        if first < len(bars):
            path = bars.iloc[first : end + 1]
            start = path["open" if from_open else "close"].iloc[0]
            seen = path if from_open else path.iloc[1:]
            after = mine["at"].iloc[i + 1] - row.at if i + 1 < len(mine) else 0
            got |= {
                "start_price": start,
                "end_price": path["close"].iloc[-1],
                "end_range": (max(seen["high"].max(), start) - min(seen["low"].min(), start))
                / start
                if len(seen)
                else 0.0,
                "crosses": bool(crossed[row.at]),
                "to_next": min(int(after), horizon + 2),
                "changes": _whole(change[row.at]),
                "ranges": _whole(spans[row.at]),
            }
        rows.append(got)
    others = out[~fired[chosen]]
    for (at_clock, period, fifth), group in others.groupby(
        ["clock", "period", "fifth"], dropna=False
    ):
        beside = spans[group["at"]]
        count = np.isfinite(beside).sum(axis=0)
        known = count > 0
        if known.any():
            rows.append(
                {
                    "clock": at_clock,
                    "period": period,
                    "fifth": fifth,
                    "ranges": np.nanmean(beside[:, known], axis=0).tolist(),
                    "bars": count[known].tolist(),
                }
            )
    found = pd.DataFrame(rows, columns=COLUMNS)
    found["ts"] = pd.to_datetime(found["ts"], utc=True)
    return (
        found.astype({name: object for name in ("changes", "ranges", "bars")})
        .where(lambda frame: frame.notna(), None)
        .assign(ts=found["ts"])
    )


def _whole(values: np.ndarray) -> list[float] | None:
    known = values[np.isfinite(values)].tolist()
    return known or None


def bars_around(bars: pd.DataFrame, params: tuple) -> pd.DataFrame:
    """``BARS_AROUND``'s rows."""
    _, _, at, before, _, _, _, after = params
    through = bars[bars["ts"] <= at].tail(before)
    return pd.concat([through, bars[bars["ts"] > at].head(after)], ignore_index=True)[
        ["ts", "open", "high", "low", "close"]
    ]


def answers(
    sql: str, params: tuple, bars: pd.DataFrame, signals: pd.DataFrame
) -> pd.DataFrame | None:
    """What the page's reads of one symbol's bars and one type's signals return, else None."""
    if sql == queries.AVERAGE_BAR:
        return average_bar(bars, params)
    if sql == queries.SIGNAL_WINDOWS:
        return signal_windows(bars, signals, params)
    if sql == queries.BARS_AROUND:
        return bars_around(bars, params)
    return None
