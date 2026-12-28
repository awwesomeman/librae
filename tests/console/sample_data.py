"""Synthetic query results for populated console tests; no database connection."""

from __future__ import annotations

import functools
import json

import numpy as np
import pandas as pd
from librae.console import queries
from librae.core.trading_calendar import period_start

from tests.console import signal_reference

# Each run's latest equity on its main account; the signal-only run has none.
FINAL_EQUITY = {
    "run-trend": 113200.0,
    "run-carry": 105400.0,
    "run-breakout": 98750.0,
    "run-backtest": 124800.0,
    "run-trend-backtest": 120000.0,
}
PARAMS = {
    "run-trend": {"lookback": 20, "bands": {"upper": 2.0, "lower": -2.0}},
    "run-trend-backtest": {"lookback": 20, "bands": {"upper": 2.0, "lower": -2.0}},
    "run-carry": {"funding_threshold": 0.0001, "settlements": 3, "basis_stop": 0.01},
    "run-breakout": {"atr_window": 14, "breakout_atr": 2.5},
    "run-backtest": {"zscore_window": 48, "entry_z": 2.0, "exit_z": 0.5},
}

# The version of the Momentum Trend runs: the sim and its backtest ran one image with one set
# of settings, an earlier sim ran another image with another lookback; other runs have none.
VERSIONS = {
    "run-trend": "1a2b3c4d5e6f708192a3b4c5d6e7f801",
    "run-trend-backtest": "1a2b3c4d5e6f708192a3b4c5d6e7f801",
    "run-trend-2": "9f8e7d6c5b4a39281706f5e4d3c2b1a0",
}
CONFIG_HASHES = {"run-trend": "a" * 32, "run-trend-2": "b" * 32, "run-carry": "c" * 32}
CODE_REVISIONS = {
    "run-trend": "sha256:aaaa1111",
    "run-trend-backtest": "sha256:aaaa1111",
    "run-trend-2": "sha256:bbbb2222",
}
VERSION_SETTINGS = {
    "run-trend": {"params": {"lookback": 20, "bands": {"upper": 2.0}}, "timeframe": "H1"},
    "run-trend-backtest": {"params": {"lookback": 20, "bands": {"upper": 2.0}}, "timeframe": "H1"},
    "run-trend-2": {"params": {"lookback": 30, "bands": {"upper": 2.0}}, "timeframe": "H1"},
}

# More strategies, so the strip of strategy cards scrolls and folds its backtests.
EXTRA_RUNS = [
    (f"run-{name.lower().replace(' ', '-')}", name, mode, days, poll, 10 if poll else 0)
    for name, mode, days, poll in [
        ("Opening Range", "sim", 4, 30),
        ("Basis Spread", "sim", 6, 30),
        ("Night Session", "sim", 7, 60),
        ("Pairs Rotation", "backtest", 13, None),
        ("Gap Fade", "backtest", 14, None),
        ("RSI Reversion", "backtest", 15, None),
        ("Donchian Breakout", "backtest", 16, None),
        ("Vol Target", "backtest", 17, None),
        ("Calendar Spread", "backtest", 18, None),
        ("Momentum Decay", "backtest", 19, None),
    ]
]
FINAL_EQUITY |= {key: 100000.0 + 1500.0 * (i - 4) for i, (key, *_) in enumerate(EXTRA_RUNS)}

# Earlier runs of strategies above, so a card has more than one run of its mode to count.
EARLIER_RUNS = [
    ("run-backtest-2", "Mean Reversion", "backtest", 20, None, 0),
    ("run-backtest-3", "Mean Reversion", "backtest", 30, None, 0),
    ("run-trend-2", "Momentum Trend", "sim", 9, 30, 10),
]
FINAL_EQUITY |= {"run-backtest-2": 117300.0, "run-backtest-3": 109800.0, "run-trend-2": 102600.0}

# A sim whose name outruns a card's line, and one whose engine recorded a shutdown long ago.
LONG_NAME_RUN = "run-funding-arb"
STOPPED_RUN = "run-atr-breakout"
LONG_RUNS = [
    (LONG_NAME_RUN, "funding_rate_arb_binance_btcusdt_perp", "sim", 8, 30, 10),
    (STOPPED_RUN, "btc_atr_breakout", "sim", 40, 30, 40 * 86400),
]
FINAL_EQUITY |= {LONG_NAME_RUN: 101200.0, STOPPED_RUN: 96400.0}

# Descriptions as runs store them (backtest_runs.description); runs not listed have none.
DESCRIPTIONS = {
    "run-trend": """Entry: long when the close breaks above the 20-bar upper band (2 sigma) \
while the 50-bar trend is rising.
Exit: close when the close falls back below the 20-bar mean.
Stop loss: 1.5 x ATR(14) below the entry price, placed with the entry.
Take profit: none; the trend exit takes profit.
Size: risk 0.5% of equity per trade, at most 50% of equity in one position.""",
    "run-carry": """Entry: short the perpetual and buy spot when the 8-hour funding rate is \
above 0.01% for three settlements.
Exit: unwind both legs when funding turns negative or the basis inverts.
Stop loss: unwind if the basis moves 1% against the position.
Size: equal notional legs, 40% of equity.""",
}


# A sim run whose market is closed (a weekend, a holiday or between sessions), and one
# whose account went bankrupt; the other sim and live runs have their own states.
CLOSED_RUN = "run-opening-range"
BANKRUPT_RUN = "run-basis-spread"
FINAL_EQUITY[BANKRUPT_RUN] = -500.0

# The Momentum Trend and Funding Carry deployments, and every backtest, use USD-main; each
# other sim or live strategy has an account of its own, as a deployment does.
_OWN_ACCOUNT = [key for key, _, mode, *_ in [*EXTRA_RUNS, *LONG_RUNS] if mode != "backtest"] + [
    "run-breakout"
]


def account_of(run_id: str) -> str:
    """The main account of a sample run."""
    return f"USD-{run_id.removeprefix('run-')}" if run_id in _OWN_ACCOUNT else "USD-main"


_CALENDARS = (
    ("XTAIFEX", "extended"),
    ("SIFMA_US", "regular"),
    ("XNYS", "regular"),
    ("XTKS", "regular"),
    ("XLON", "regular"),
    ("XHKG", "regular"),
)


@functools.cache
def _closed_market(minute: pd.Timestamp) -> tuple[str, str, pd.Timestamp]:
    """A calendar whose market is closed at ``minute``, its session mode and newest bar start.

    Some exchange is always closed, so the preview shows the closed state at any hour.
    """
    for calendar_id, session_mode in _CALENDARS:
        for back in range(15, 60 * 24 * 10, 15):
            candidate = minute.floor("15min") - pd.Timedelta(minutes=back)
            try:
                aligned = period_start(candidate, "H1", calendar_id, session_mode=session_mode)
            except ValueError:
                continue
            if aligned != candidate:
                continue
            closed = queries.run_health(
                pd.Series(
                    {
                        "bankrupt": False,
                        "halted": False,
                        "last_heartbeat_at": minute,
                        "poll_seconds": 30,
                        "timeframe": "H1",
                        "last_decision_bar": candidate,
                    }
                ),
                pd.DataFrame(
                    {
                        "symbol": ["BTCUSDT"],
                        "ts": [candidate],
                        "calendar_id": [calendar_id],
                        "session_mode": [session_mode],
                    }
                ),
                minute,
            )
            if closed.state == "closed":
                return calendar_id, session_mode, candidate
            break
    raise AssertionError("no sample calendar is closed")


# Each query over the newest run of every strategy and mode: the query it narrows and the runs
# it picks them from.
_LATEST_QUERIES = {
    queries.ACCOUNT_OVERVIEW_LATEST: (queries.ACCOUNT_OVERVIEW, queries.RUNS),
    queries.RECENT_DRAWDOWNS_LATEST: (queries.RECENT_DRAWDOWNS, queries.RUNS),
    queries.RECENT_MARKS_LATEST: (queries.RECENT_MARKS, queries.RUNS),
    queries.ACCOUNT_OVERVIEW_SIGNALS: (queries.ACCOUNT_OVERVIEW, queries.SIGNAL_RUNS),
    queries.RECENT_MARKS_SIGNALS: (queries.RECENT_MARKS, queries.SIGNAL_RUNS),
}
_OVERVIEWS = (
    queries.ACCOUNT_OVERVIEW,
    queries.ACCOUNT_OVERVIEW_LATEST,
    queries.ACCOUNT_OVERVIEW_SIGNALS,
)


def _buckets(ts: pd.Series, step: pd.Timedelta) -> pd.Series:
    """Each time's bucket start, as time_bucket places it from ``queries.BUCKET_ORIGIN``."""
    origin = queries.BUCKET_ORIGIN
    return origin + ((pd.to_datetime(ts, utc=True) - origin) // step) * step


def equity_buckets(points: pd.DataFrame, params: tuple) -> pd.DataFrame:
    """``EQUITY_BUCKETS`` over ``points``: the first from its start, then each bucket's last."""
    _, _, start, first_bucket, last_bucket, step, *_ = params
    step = pd.Timedelta(seconds=step)
    later = points[points["ts"] >= pd.Timestamp(start)].head(1)
    inside = points[
        (points["ts"] >= pd.Timestamp(first_bucket))
        & (points["ts"] < pd.Timestamp(last_bucket) + step)
    ]
    lasts = inside.groupby(_buckets(inside["ts"], step)).tail(1)
    out = pd.concat([later, lasts]).drop_duplicates("ts").sort_values("ts")
    return out[["ts", "equity", "gross_exposure", "net_exposure", "concentration"]].reset_index(
        drop=True
    )


def equity_drawdowns(points: pd.DataFrame, params: tuple) -> pd.DataFrame:
    """``EQUITY_DRAWDOWNS`` over ``points`` (run_id, ts, equity) of one account."""
    worst = {}
    for chain, run_id, base, first, last in zip(*params[1:], strict=True):
        own = points[(points["run_id"] == run_id) & points["ts"].between(first, last)]
        worst.setdefault(chain, []).append(own.sort_values("ts")["equity"].astype(float) + base)
    return pd.DataFrame(
        [
            (chain, queries.with_drawdown(pd.concat(parts).to_frame("equity"))["drawdown"].min())
            for chain, parts in worst.items()
        ],
        columns=["run_id", "max_drawdown"],
    )


def event_page(events: pd.DataFrame, sql: str, params: tuple) -> pd.DataFrame:
    """``POSITION_EVENT_COUNT`` or ``POSITION_EVENT_PAGE`` over ``events`` in time order."""
    own = events[events["symbol"] == params[2]].iloc[::-1]
    if sql == queries.POSITION_EVENT_COUNT:
        return pd.DataFrame({"events": [len(own)]})
    size, offset = params[3:]
    return own.iloc[offset : offset + size].reset_index(drop=True)


def trade_excursions(params: tuple, bars_of, points_of=lambda run_id: ()) -> pd.DataFrame:
    """``TRADE_EXCURSIONS`` over the bars ``bars_of(run_id, symbol, start, end)`` returns, each
    with its ``available_at``, and the times ``points_of(run_id)`` has equity at.

    A bar wholly inside the stretch counts its low and high, one holding the fill it starts with
    its close, one holding the fill it ends with its open, one holding both nothing, as the SQL's
    CASE does. The switch bar a contract's last trade exits on is not one of its bars.
    """
    named = list(zip(*params[6:], strict=True))
    asked = pd.DataFrame(
        list(zip(*params[:6], strict=True)),
        columns=["stretch", "series", "start_at", "end_at", "price", "switched"],
    )
    for name in ("start_at", "end_at"):
        asked[name] = [pd.Timestamp(at, unit="s", tz="UTC") for at in asked[name]]

    def open_at(series: int, at: pd.Timestamp) -> pd.Timestamp:
        """The start of the last bar to start by ``at``, NaT if it had ended or there is none."""
        # A near look first, as the long run makes the bars it is asked for.
        for back in (pd.Timedelta(hours=1), pd.Timedelta(days=60)):
            bars = bars_of(*named[series - 1], at - back, at)
            bars = bars[bars["ts"] <= at]
            if len(bars):
                last = bars.iloc[-1]
                return last["ts"] if last["available_at"] > at else pd.NaT
        return pd.NaT

    found = {
        "start_bar": [open_at(row.series, row.start_at) for row in asked.itertuples(index=False)],
        "end_bar": [
            pd.NaT if row.switched else open_at(row.series, row.end_at)
            for row in asked.itertuples(index=False)
        ],
    }
    own = asked.assign(**{name: pd.to_datetime(at, utc=True) for name, at in found.items()})
    own = own.groupby("stretch")
    for name in found:
        asked[name] = own[name].transform("max")
    asked["runs"] = own["series"].transform("size")
    rows = []
    for row in asked.itertuples(index=False):
        run_id, symbol = named[row.series - 1]
        since = row.start_at if pd.isna(row.start_bar) else row.start_bar
        bars = bars_of(run_id, symbol, since, row.end_at)
        bars = bars[(bars["ts"] >= since) & (bars["ts"] <= row.end_at)]
        bars = bars[~(row.switched & (bars["ts"] == row.end_at))]
        from_open = bars["ts"] > row.start_at
        from_open |= (bars["ts"] == row.start_at) & (bars["open"] == row.price)
        to_close = pd.isna(row.end_bar) | (bars["ts"] < row.end_bar)
        whole, first, last = from_open & to_close, ~from_open & to_close, from_open & ~to_close
        lows = pd.concat([bars["low"][whole], bars["close"][first], bars["open"][last]])
        highs = pd.concat([bars["high"][whole], bars["close"][first], bars["open"][last]])
        points = list(points_of(run_id))
        lived = any(since <= at <= row.end_at and at > min(points) for at in points)
        missing = bars.empty and row.runs > 1 and lived
        rows.append((row.stretch, len(bars), missing, lows.min(), highs.max()))
    return pd.DataFrame(rows, columns=["stretch", "bars", "missing", "low", "high"])


def bar_buckets(bars: pd.DataFrame, params: tuple) -> pd.DataFrame:
    """``RUN_BARS_BUCKETS`` over ``bars``: first open, highest high, lowest low, last close."""
    seconds, _, _, _, start, end = params
    step = pd.Timedelta(seconds=seconds)
    inside = bars[(bars["ts"] >= pd.Timestamp(start)) & (bars["ts"] <= pd.Timestamp(end))]
    inside = inside.sort_values("ts")
    grouped = inside.groupby(_buckets(inside["ts"], step))
    out = pd.DataFrame(
        {
            "open": grouped["open"].first(),
            "high": grouped["high"].max(),
            "low": grouped["low"].min(),
            "close": grouped["close"].last(),
        }
    )
    return out.rename_axis("ts").reset_index()


def query(sql: str, params: tuple = ()) -> pd.DataFrame:
    """The sample's rows for ``sql``; a run directory Latest query keeps each strategy and
    mode's newest run, as its SQL does."""
    if sql in _LATEST_QUERIES:
        whole, runs_sql = _LATEST_QUERIES[sql]
        rows = _query(whole, params)
        runs = _query(runs_sql).sort_values(["run_at", "run_id"], ascending=[False, True])
        newest = runs.drop_duplicates(["strategy_name", "mode"])["run_id"]
        return rows[rows["run_id"].isin(newest)].reset_index(drop=True)
    return _query(sql, params)


# A minute-bar backtest of twelve years that trades once each weekday, as a night-session
# futures strategy does: the preview's long run, drawn at display resolutions.
LONG_RUN = "run-night-long"
LONG_ACCOUNT = "TWD-night"
LONG_SYMBOL = "MXFR1"
LONG_START = pd.Timestamp("2014-03-21 00:45", tz="UTC")
# Its newest bar, so a weekday's: the run has no bars on a weekend.
LONG_END = pd.Timestamp("2026-12-18 10:39", tz="UTC")


def _weekday_minute(ts: pd.DatetimeIndex) -> pd.DatetimeIndex:
    """Each time, or the Friday 20:59 before it when it falls on a weekend."""
    back = np.select([ts.weekday == 5, ts.weekday == 6], [1, 2], 0)
    weekend = back > 0
    friday = ts.normalize() - pd.to_timedelta(back, unit="D") + pd.Timedelta("20:59:00")
    return pd.DatetimeIndex(np.where(weekend, friday, ts)).tz_localize(None).tz_localize("UTC")


def long_equity(ts: pd.DatetimeIndex) -> np.ndarray:
    """The long run's equity: a 126% gain with slow swings and a dip inside each day."""
    days = (ts - LONG_START) / pd.Timedelta(days=1)
    total = (LONG_END - LONG_START) / pd.Timedelta(days=1)
    minute = ts.hour * 60 + ts.minute
    return np.asarray(
        1_000_000 * (1 + 1.26 * days / total)
        + 45_000 * np.sin(days / 45)
        - 6_000 * np.sin(np.pi * minute / 1440)
    )


def long_price(ts: pd.DatetimeIndex) -> np.ndarray:
    days = (ts - LONG_START) / pd.Timedelta(days=1)
    minutes = (ts - LONG_START) / pd.Timedelta(minutes=1)
    return np.asarray(9_000 + 1.9 * days + 900 * np.sin(days / 300) + 40 * np.sin(minutes / 37))


def long_bars(start: object, end: object) -> pd.DataFrame:
    """The long run's minute bars from ``start`` to ``end``, weekdays only."""
    first = max(pd.Timestamp(start), LONG_START).ceil("min")
    times = pd.date_range(first, min(pd.Timestamp(end), LONG_END), freq="min")
    times = times[times.weekday < 5]
    opens = long_price(times)
    closes = long_price(times + pd.Timedelta(minutes=1))
    return pd.DataFrame(
        {
            "ts": times,
            "available_at": times + pd.Timedelta(minutes=1),
            "open": opens,
            "high": np.maximum(opens, closes) + 4,
            "low": np.minimum(opens, closes) - 4,
            "close": closes,
        }
    )


def subscriptions(*runs: tuple[str, str | None], run_ids: list[str] | None = None) -> pd.DataFrame:
    """``RUN_SUBSCRIPTIONS`` of runs of one symbol, each a timeframe and calendar, if recorded."""
    return pd.DataFrame(
        {
            "run_id": run_ids or [f"r{number}" for number in range(len(runs))],
            "timeframe": [timeframe for timeframe, _ in runs],
            "primary_subscriptions": [
                None if calendar_id is None else [{"calendar_id": calendar_id}]
                for _, calendar_id in runs
            ],
        }
    )


@functools.cache
def _long_events(end: pd.Timestamp) -> pd.DataFrame:
    """One long trade each weekday, in at 07:00 UTC and out at 20:00, every day of the run."""
    days = pd.date_range(LONG_START.normalize() + pd.Timedelta(days=1), end.normalize(), freq="D")
    days = days[days.weekday < 5]
    entry_at, exit_at = days + pd.Timedelta(hours=7), days + pd.Timedelta(hours=20)
    entry, exit_ = long_price(entry_at), long_price(exit_at)
    common = {
        "symbol": LONG_SYMBOL,
        "side": "long",
        "fill_quantity": 1.0,
        "entry_price": entry,
        "entry_at": entry_at,
        "commission": 20.0,
        "slippage": 10.0,
        "tax": 4.0,
        "group_id": None,
    }
    opened = pd.DataFrame(
        common
        | {
            "ts": entry_at,
            "event_type": "open",
            "price": entry,
            "notional": entry * 50,
            "cash_flow": -34.0,
            "realized_pnl": 0.0,
            "net_return": np.nan,
            "remaining_quantity": 1.0,
            "entry_commission": 0.0,
            "entry_slippage": 0.0,
            "entry_tax": 0.0,
            "periods_held": 0,
            "reason": "Night session entry",
        }
    )
    closed = pd.DataFrame(
        common
        | {
            "ts": exit_at,
            "event_type": "close",
            "price": exit_,
            "notional": exit_ * 50,
            "cash_flow": (exit_ - entry) * 50 - 34.0,
            "realized_pnl": (exit_ - entry) * 50,
            "net_return": (exit_ / entry - 1) * 100,
            "remaining_quantity": 0.0,
            "entry_commission": 20.0,
            "entry_slippage": 10.0,
            "entry_tax": 4.0,
            "periods_held": 780,
            "reason": "Session exit",
        }
    )
    return pd.concat([opened, closed]).sort_values("ts", ignore_index=True)


@functools.cache
def _long_excursions(params: tuple) -> pd.DataFrame:
    """The long run's trade excursions; a page reads them more than once."""
    return trade_excursions(params, lambda run_id, symbol, start, end: long_bars(start, end))


def _long_query(sql: str, params: tuple) -> pd.DataFrame | None:
    """The long run's rows for ``sql``, or None when the run is not what ``sql`` asks about."""
    end = LONG_END
    if sql in (queries.RUNS, queries.SIGNAL_RUNS):
        return pd.DataFrame(
            [
                {
                    "run_id": LONG_RUN,
                    "strategy_name": "Night Long",
                    "mode": "backtest",
                    "timeframe": "M1",
                    "run_at": end + pd.Timedelta(days=1),
                    "started_at": LONG_START,
                    "poll_seconds": None,
                    "last_heartbeat_at": pd.NaT,
                    "strategy_version": None,
                    "code_revision": None,
                    "stopped_at": pd.NaT,
                }
            ]
        )
    if sql in _OVERVIEWS:
        row = _long_query(queries.RUNS, ()).iloc[0].to_dict()
        first, last = long_equity(pd.DatetimeIndex([LONG_START, end]))
        return pd.DataFrame(
            [
                row
                | {
                    "account_id": LONG_ACCOUNT,
                    "currency": "TWD",
                    "last_equity_at": end,
                    "equity": last,
                    "first_equity": first,
                    "gross_exposure": 0.0,
                    "net_exposure": 0.0,
                    "concentration": 0.0,
                    "open_positions": 0,
                    "halted": False,
                    "bankrupt": False,
                    "last_decision_bar": end,
                }
            ]
        )
    if sql in (queries.RECENT_DRAWDOWNS, queries.RECENT_DRAWDOWNS_LATEST):
        return pd.DataFrame(
            [{"run_id": LONG_RUN, "account_id": LONG_ACCOUNT, "max_drawdown": -0.2261}]
        )
    if sql == queries.TRADE_EXCURSIONS and LONG_RUN in params[6]:
        return _long_excursions(tuple(tuple(column) for column in params))
    run_id = params[2] if sql == queries.RUN_BARS_BUCKETS else (params[0] if params else None)
    if isinstance(run_id, list):
        run_id = run_id[0] if run_id else None
    if run_id != LONG_RUN:
        return None
    if sql == queries.RUN_ACCOUNTS:
        return pd.DataFrame({"account_id": [LONG_ACCOUNT], "currency": ["TWD"]})
    if sql in (queries.FIRST_EQUITY, queries.LATEST_EQUITY):
        ts = LONG_START if sql == queries.FIRST_EQUITY else end
        equity = long_equity(pd.DatetimeIndex([ts]))
        return pd.DataFrame({"ts": [ts], "equity": equity, "bar_end": ts + pd.Timedelta(minutes=1)})
    if sql == queries.EQUITY_BUCKETS:
        _, _, start, first_bucket, last_bucket, step, *_ = params
        step = pd.Timedelta(seconds=step)
        starts = pd.date_range(pd.Timestamp(first_bucket), pd.Timestamp(last_bucket), freq=step)
        last = _weekday_minute(starts + step - pd.Timedelta(minutes=1))
        last = pd.DatetimeIndex(np.minimum(last, end)).tz_convert("UTC")
        inside = (last >= starts) & (last >= LONG_START)
        times = pd.DatetimeIndex([max(pd.Timestamp(start), LONG_START), *last[inside]])
        times = times.drop_duplicates().sort_values()
        return pd.DataFrame(
            {
                "ts": times,
                "equity": long_equity(times),
                "gross_exposure": 0.0,
                "net_exposure": 0.0,
                "concentration": 0.0,
            }
        )
    if sql == queries.PERFORMANCE:
        return pd.DataFrame(
            [
                {
                    "currency": "TWD",
                    "net_pnl": 1_263_079.0,
                    "total_return": 1.2631,
                    "max_drawdown": -0.2261,
                    # Per-bar ratios of minute returns, as the engine stores them.
                    "period_sharpe": 0.0013,
                    "period_sortino": 0.0019,
                    "win_rate": 0.52,
                    "profit_factor": 1.31,
                    "trades": len(_long_events(end)) // 2,
                    "bankrupt": False,
                }
            ]
        )
    if sql == queries.LATEST_MARKS:
        return pd.DataFrame(
            {
                "symbol": [LONG_SYMBOL],
                "ts": [end],
                "close": long_price(pd.DatetimeIndex([end])),
                "calendar_id": ["24/7"],
                "session_mode": ["extended"],
            }
        )
    if sql == queries.FIRST_BAR:
        return pd.DataFrame({"ts": [LONG_START]})
    if sql == queries.RUN_BARS_BETWEEN:
        return long_bars(params[2], params[3]).iloc[::-1].reset_index(drop=True)
    if sql == queries.RUN_BARS_BUCKETS:
        return bar_buckets(long_bars(params[4], params[5]), params)
    if sql == queries.POSITION_EVENTS:
        return _long_events(end).iloc[::-1].head(params[-1]).reset_index(drop=True)
    if sql in (queries.POSITION_EVENT_COUNT, queries.POSITION_EVENT_PAGE):
        return event_page(_long_events(end), sql, params)
    if sql == queries.TRADE_EVENTS:
        return _long_events(end).assign(run_id=LONG_RUN, contract=None)
    if sql == queries.RUN_SUBSCRIPTIONS:
        return subscriptions(("M1", "XTAIFEX"), run_ids=[LONG_RUN])
    if sql in (queries.FINANCING_CASH_FLOWS, queries.OPEN_POSITIONS, queries.RUN_DATA_GAPS):
        frame = query(sql, ("run-backtest", *params[1:]))
        return frame.iloc[:0] if sql != queries.RUN_DATA_GAPS else frame.assign(data_gaps=None)
    frame = query(sql, ("run-backtest", *params[1:]))
    if "run_id" in frame:
        frame = frame.assign(run_id=LONG_RUN)
    if sql == queries.RUN_INFO:
        frame = frame.assign(
            symbols=[[LONG_SYMBOL]],
            timeframe="M1",
            started_at=LONG_START,
            ended_at=end,
            primary_subscriptions=[
                [{"symbol": LONG_SYMBOL, "timeframe": "M1", "calendar_id": "XTAIFEX"}]
            ],
        )
    if sql == queries.RUN_ACCOUNT_CASH:
        frame = frame.assign(account_id=LONG_ACCOUNT, currency="TWD", initial_cash=1_000_000.0)
    return frame


def preview_query(sql: str, params: tuple = ()) -> pd.DataFrame:
    """The preview's rows: ``query``'s, the long run's (``LONG_RUN``), and a deployment.

    The long run is a twelve-year minute-bar backtest that trades once each weekday. The
    deployment is a fresh sim or live run, after a run with ten times its starting capital
    and one with the same capital: the capital change makes the earlier run a deployment of
    its own, in sim run-trend-2, which the run list offers. The run before the fresh one
    stopped holding a position worth 2,000.
    """
    long = _long_query(sql, params)
    if long is not None and not (
        sql in (queries.RUNS, queries.SIGNAL_RUNS)
        or sql in _OVERVIEWS
        or sql in (queries.RECENT_DRAWDOWNS, queries.RECENT_DRAWDOWNS_LATEST)
    ):
        return long
    latest = ("run-trend", "run-carry")
    end = pd.Timestamp.now(tz="UTC").floor("h") - pd.Timedelta(hours=1)
    days = pd.date_range(end=end.normalize(), periods=4)
    if sql == queries.DEPLOYMENT_HISTORY and params[0] == "USD-main":
        earlier = "run-trend-2" if params[1] == "sim" else "first"
        current = "run-trend" if params[1] == "sim" else "run-carry"
        return pd.DataFrame(
            {
                "run_id": [earlier] * 2 + ["second"] * 3 + [current],
                "ts": [days[0], days[1], days[1], days[2], days[3], end],
                "equity": [1_000_000, 1_100_000, 100000, 97000, 105000, FINAL_EQUITY[current]],
                "initial_cash": [1_000_000.0] * 2 + [100000.0] * 4,
                "started_at": [days[0]] * 2 + [days[1]] * 3 + [end],
                "ended_at": [days[1]] * 2 + [days[3]] * 3 + [pd.NaT],
                "timeframe": "H1",
                "bar_end": [
                    at + pd.Timedelta(hours=1) for at in [days[1]] * 2 + [days[3]] * 3 + [end]
                ],
                "continued_from": None,
                "config_hash": ["c" * 32] * 2 + ["b" * 32] * 3 + ["a" * 32],
                "strategy_version": VERSIONS["run-trend"],
                "code_revision": [CODE_REVISIONS["run-trend-2"]] * 5
                + [CODE_REVISIONS["run-trend"]],
            }
        )
    if sql == queries.EQUITY_DRAWDOWNS and params[0] == "USD-main":
        history = [
            preview_query(queries.DEPLOYMENT_HISTORY, (params[0], mode, queries.DEPLOYMENT_RUNS))
            for mode in ("sim", "live")
        ]
        return equity_drawdowns(pd.concat(history).drop_duplicates(["run_id", "ts"]), params)
    frame = query(sql, params)
    if sql == queries.TRADE_EVENTS and params[1] == "USD-main":
        earlier = "run-trend-2" if "run-trend-2" in params[0] else "first"
        # Each trade fills at the open of the bars it spans, so its excursions are the bars'.
        opens = query(queries.RUN_BARS_BETWEEN, ("run-trend", "BTCUSDT", days[0], end))
        opens = opens.set_index("ts")["open"]
        closes = (
            frame[frame.event_type == "close"]
            .iloc[:3]
            .assign(
                run_id=[earlier, "second", "second"],
                realized_pnl=[100000, -3000, 6000],
                ts=days[1:],
                entry_at=days[:-1],
                entry_price=opens.reindex(days[:-1]).to_numpy(),
                price=opens.reindex(days[1:]).to_numpy(),
            )
        )
        closes["notional"] = closes["price"] * closes["fill_quantity"]
        # Each run opened the trades it closed, and the last bought once more.
        opened = closes.assign(ts=closes["entry_at"], price=closes["entry_price"])
        held = closes.iloc[[2]].assign(entry_at=days[3])
        opened = pd.concat([opened, held]).assign(
            event_type="open", realized_pnl=0.0, remaining_quantity=0.2
        )
        rows = pd.concat([closes, opened], ignore_index=True)
        rows = rows.sort_values(["ts", "event_type"], kind="stable", ignore_index=True)
        return rows[rows["run_id"].isin(params[0])]
    if long is not None:
        frame = pd.concat([frame, long], ignore_index=True)
    if sql in (queries.RUNS, queries.RUN_INFO, queries.STRATEGY_RUNS):
        frame.loc[frame.run_id.isin(latest), "started_at"] = end
    if sql in _OVERVIEWS:
        fresh = frame.run_id.isin(latest)
        frame.loc[fresh, "first_equity"] = frame.loc[fresh, "equity"]
        frame.loc[fresh, "open_positions"] = 0
        # Its run alone is a deployment, so both views of the run directory agree on it.
        earlier = frame.run_id == "run-trend-2"
        frame.loc[earlier, ["first_equity", "equity"]] = [1_000_000.0, 1_100_000.0]
    if sql == queries.RUN_ACCOUNT_CASH and params[0] in latest:
        return frame.assign(initial_cash=FINAL_EQUITY[params[0]])
    if len(params) >= 2 and params[0] in latest and params[1] == "USD-main":
        if sql == queries.FIRST_EQUITY:
            return frame.assign(equity=FINAL_EQUITY[params[0]])
        if sql in (
            queries.POSITION_EVENTS,
            queries.POSITION_EVENT_PAGE,
            queries.FINANCING_CASH_FLOWS,
            queries.OPEN_POSITIONS,
            queries.OPEN_POSITIONS_BEFORE,
        ):
            return frame.iloc[:0]
        if sql == queries.POSITION_EVENT_COUNT:
            return frame.assign(events=0)
        if sql == queries.EQUITY_BUCKETS:
            return frame.iloc[:1].assign(gross_exposure=0, net_exposure=0, concentration=0)
        if sql == queries.PERFORMANCE:
            return frame.assign(
                trades=0, profit_factor=None, win_rate=None, total_return=0, net_pnl=0
            )
    return frame


def _query(sql: str, params: tuple = ()) -> pd.DataFrame:
    current = pd.Timestamp.now(tz="UTC").floor("min")
    times = pd.date_range(end=current.floor("h") - pd.Timedelta(hours=1), periods=240, freq="h")
    x = np.arange(len(times))
    close = 60000 + x * 12 + np.sin(x / 8) * 500
    bars = pd.DataFrame(
        {
            "ts": times,
            "open": np.r_[close[0] - 60, close[:-1]],
            "high": close + 150,
            "low": close - 150,
            "close": close,
            "volume": 100 + x,
        }
    )
    runs = pd.DataFrame(
        [
            {
                "run_id": key,
                "strategy_name": name,
                "mode": mode,
                "timeframe": "H1",
                "run_at": current.floor("D") - pd.Timedelta(days=days),
                "started_at": current.floor("D") - pd.Timedelta(days=days),
                "poll_seconds": poll,
                "last_heartbeat_at": current - pd.Timedelta(seconds=age) if poll else pd.NaT,
            }
            for key, name, mode, days, poll, age in [
                ("run-trend", "Momentum Trend", "sim", 1, 30, 10),
                ("run-signals", "Signal Lab", "backtest", 2, None, 0),
                ("run-carry", "Funding Carry", "live", 3, 30, 10),
                ("run-breakout", "Volatility Breakout", "live", 5, 60, 480),
                ("run-backtest", "Mean Reversion", "backtest", 10, None, 0),
                ("run-trend-backtest", "Momentum Trend", "backtest", 12, None, 0),
                *EXTRA_RUNS,
                *EARLIER_RUNS,
                *LONG_RUNS,
            ]
        ]
    )
    runs["strategy_version"] = runs["run_id"].map(VERSIONS)
    runs["code_revision"] = runs["run_id"].map(CODE_REVISIONS)
    # The engine wrote its shutdown seconds after its last heartbeat; no other run did.
    runs["stopped_at"] = (runs["last_heartbeat_at"] + pd.Timedelta(seconds=5)).where(
        runs["run_id"] == STOPPED_RUN
    )
    base = 100000 + x * 55 + np.sin(x / 10) * 800

    def curve(run_id: str, account_id: str) -> pd.DataFrame:
        """One account's equity, scaled so its last point is the run's latest equity."""
        final = FINAL_EQUITY[run_id] if account_id != "USD-secondary" else 25000.0
        equity = base * final / base[-1]
        if run_id == BANKRUPT_RUN:
            # Margin calls eat the account: equity falls through zero at the end.
            equity = np.linspace(100000.0, final, len(times))
        return pd.DataFrame(
            {
                "ts": times,
                "equity": equity,
                "gross_exposure": 0.6 + np.sin(x / 12) * 0.1,
                "net_exposure": 0.2 + np.sin(x / 14) * 0.1,
                "concentration": 0.35,
            }
        )

    # Hourly bars for 1,300 hours ending with ``times``: the fills before the latest
    # window (``queries.DEFAULT_WINDOW_BARS``) have bars to sit on.
    long_times = pd.date_range(end=times[-1], periods=1300, freq="h")
    lx = np.arange(1300) - 1060
    long_close = 60000 + lx * 12 + np.sin(lx / 8) * 500
    long_bars = pd.DataFrame(
        {
            "ts": long_times,
            "open": np.r_[long_close[0] - 60, long_close[:-1]],
            "high": long_close + 150,
            "low": long_close - 150,
            "close": long_close,
        }
    )

    # ETHUSDT trades near 1/20 of BTCUSDT; its short was opened 840 bars before the newest.
    eth_scale = 0.05
    eth_entry_at = long_times[-841]
    eth_entry = round(float(long_close[-841]) * eth_scale, 2)
    eth_bars = long_bars.assign(
        **{column: long_bars[column] * eth_scale for column in ("open", "high", "low", "close")}
    )

    def round_trip(i: int, side: str) -> list[dict]:
        """An open at bar ``i - 10`` and its close at bar ``i`` of the long series."""
        sign = 1.0 if side == "long" else -1.0
        entry, exit_ = long_close[i - 10], long_close[i]
        row = {
            "symbol": "BTCUSDT",
            "side": side,
            "fill_quantity": 0.2,
            "entry_price": entry,
            "entry_at": long_times[i - 10],
            "commission": 2.0,
            "slippage": 1.0,
            "tax": 0.0,
            "group_id": None,
        }
        opened = row | {
            "ts": long_times[i - 10],
            "event_type": "open",
            "price": entry,
            "notional": entry * 0.2,
            "cash_flow": -entry * 0.2 * sign,
            "realized_pnl": 0.0,
            "net_return": np.nan,
            "remaining_quantity": 0.2,
            "entry_commission": 0.0,
            "entry_slippage": 0.0,
            "entry_tax": 0.0,
            "periods_held": 0,
            "reason": "Signal entry",
        }
        closed = row | {
            "ts": long_times[i],
            "event_type": "close",
            "price": exit_,
            "notional": exit_ * 0.2,
            "cash_flow": exit_ * 0.2 * sign,
            "realized_pnl": (exit_ - entry) * 0.2 * sign,
            "net_return": (exit_ / entry - 1) * 100 * sign,
            "remaining_quantity": 0.0,
            "entry_commission": 2.0,
            "entry_slippage": 1.0,
            "entry_tax": 0.0,
            "periods_held": 10,
            "reason": "Signal exit" if side == "long" else "Stop loss",
        }
        return [opened, closed]

    # Trades inside the sample's 240 bars alternate long and short; the older ones
    # are long trades before the latest window.
    recent_trades = [
        (1060 + i, "short" if n % 3 == 2 else "long") for n, i in enumerate(range(20, 240, 15))
    ]
    older_trades = [(i, "long") for i in range(100, 1000, 150)]
    eth_open = {
        "ts": eth_entry_at,
        "symbol": "ETHUSDT",
        "event_type": "open",
        "side": "short",
        "fill_quantity": 4.0,
        "price": eth_entry,
        "notional": eth_entry * 4.0,
        "cash_flow": eth_entry * 4.0,
        "realized_pnl": 0.0,
        "net_return": np.nan,
        "entry_price": eth_entry,
        "entry_at": eth_entry_at,
        "remaining_quantity": 4.0,
        "commission": 1.0,
        "slippage": 0.5,
        "tax": 0.0,
        "entry_commission": 0.0,
        "entry_slippage": 0.0,
        "entry_tax": 0.0,
        "group_id": None,
        "periods_held": 0,
        "reason": "Signal entry",
    }
    events = pd.DataFrame(
        [
            *(row for i, side in (*older_trades, *recent_trades) for row in round_trip(i, side)),
            eth_open,
        ]
    ).sort_values("ts", kind="stable", ignore_index=True)
    financing = pd.DataFrame(
        [
            {
                "ts": times[i - 5],
                "symbol": "BTCUSDT",
                "kind": "funding",
                "side": "long",
                "quantity": 0.2,
                "mark_price": close[i - 5],
                "multiplier": 1.0,
                "rate": 0.0001,
                "cash_flow": -close[i - 5] * 0.2 * 0.0001,
                "group_id": None,
                "entry_at": times[i - 10],
            }
            for i in range(20, 240, 15)
        ]
    )
    if sql == queries.RUNS:
        return runs
    if sql == queries.SIGNAL_RUNS:
        return runs.loc[runs["run_id"] != "run-breakout"].reset_index(drop=True)
    if sql == queries.RUN_STATE:
        row = runs.loc[runs.run_id == params[0]].iloc[0].to_dict()
        row.update(
            halted=params[0] == "run-carry",
            bankrupt=params[0] == BANKRUPT_RUN,
            last_decision_bar=times[-1],
            read_at=pd.Timestamp.now(tz="UTC"),
        )
        return pd.DataFrame([row])
    if sql == queries.LATEST_HALT:
        return pd.DataFrame(
            [
                {
                    "reason": "Contract Bars Ended",
                    "message": "TXFL6 (contract month 202612) holds a 1 long position, but "
                    "its last trading day has passed. See Contract Bars Ended in the "
                    "operational runbook",
                }
            ]
        )
    if sql == queries.RUN_DATA_GAPS:
        # Two sessions the source had no bars for in one backtest's window; every other run has none.
        gaps = [
            {"symbol": "BTCUSDT", "date": (current - pd.Timedelta(days=days)).strftime("%Y-%m-%d")}
            for days in (5, 3)
        ]
        return pd.DataFrame(
            [
                {
                    "session_mode": "extended",
                    "data_gaps": gaps if params[0] == "run-backtest" else None,
                }
            ]
        )
    if sql == queries.RUN_INFO:
        mode = runs.loc[runs["run_id"] == params[0], "mode"].iloc[0]
        live = mode != "backtest"
        return pd.DataFrame(
            [
                {
                    "run_id": params[0],
                    "mode": mode,
                    "symbols": ["BTCUSDT", "ETHUSDT"],
                    "timeframe": "H1",
                    "session_mode": "extended",
                    "data_source": "exchange",
                    "data_source_by_symbol": {"ETHUSDT": "other"} if live else {},
                    "primary_subscriptions": [
                        {"symbol": symbol, "timeframe": "H1", "calendar_id": "24/7"}
                        for symbol in ("BTCUSDT", "ETHUSDT")
                    ],
                    "poll_seconds": 30 if live else None,
                    "started_at": current - pd.Timedelta(days=3),
                    "ended_at": pd.NaT if live else current,
                    "params": PARAMS.get(params[0], PARAMS["run-trend"]),
                    "execution_policy": {"order_type": "market"} if live else None,
                    "risk_policy": {"max_position_weight": 0.5, "max_drawdown_rate": 0.2}
                    if live
                    else {},
                    "description": DESCRIPTIONS.get(params[0]),
                }
            ]
        )
    if sql == queries.DEPLOYMENT_HISTORY:
        account, mode, limit = params
        own = [key for key in _OWN_ACCOUNT if account_of(key) == account]
        if own:
            # A strategy with an account of its own is one run so far, sampled daily.
            run = runs.set_index("run_id").loc[own[0]]
            equity = curve(own[0], account).set_index("ts")["equity"]
            daily = equity.groupby(equity.index.normalize()).tail(1)
            return pd.DataFrame(
                {
                    "run_id": own[0],
                    "timeframe": "H1",
                    "bar_end": daily.index[-1] + pd.Timedelta(hours=1),
                    "config_hash": None,
                    "continued_from": None,
                    "strategy_version": run["strategy_version"],
                    "code_revision": run["code_revision"],
                    "initial_cash": 100000.0,
                    "started_at": run["started_at"],
                    "ended_at": run["stopped_at"],
                    "ts": [equity.index[0], *daily.index],
                    "equity": [equity.iloc[0], *daily],
                }
            ).drop_duplicates("ts")
        if account not in ("USD-main", "USD-secondary"):
            return pd.DataFrame()
        # Sample one deployment per mode, with a capital reset between the two sim runs.
        matches = runs[runs.run_id.isin(["run-trend", "run-trend-2", "run-carry"])]
        matches = matches[matches["mode"] == mode].head(limit)
        history = []
        end = times[-1]
        for run in matches.itertuples():
            start = run.started_at
            samples = pd.date_range(end=end, start=start, freq="24h").union(pd.DatetimeIndex([end]))
            final = FINAL_EQUITY[run.run_id] if account == "USD-main" else 25000.0
            history.append(
                pd.DataFrame(
                    {
                        "run_id": run.run_id,
                        "started_at": start,
                        "ended_at": end if history else pd.NaT,
                        "timeframe": run.timeframe,
                        "bar_end": end + pd.Timedelta(hours=1),
                        "config_hash": CONFIG_HASHES[run.run_id],
                        "continued_from": None,
                        "initial_cash": 100000.0,
                        "strategy_version": run.strategy_version,
                        "code_revision": run.code_revision,
                        "ts": samples,
                        "equity": np.linspace(
                            100000 if account == "USD-main" else 26000, final, len(samples)
                        ),
                    }
                )
            )
            end = start - pd.Timedelta(hours=1)
        return pd.concat(history, ignore_index=True)
    if sql == queries.EQUITY_DRAWDOWNS:
        history = [
            query(queries.DEPLOYMENT_HISTORY, (params[0], mode, queries.DEPLOYMENT_RUNS))
            for mode in ("sim", "live")
        ]
        return equity_drawdowns(pd.concat(history), params)
    if sql == queries.STRATEGY_RUNS:
        of_strategy = runs[runs["strategy_name"] == params[0]]
        return of_strategy[
            ["run_id", "mode", "strategy_version", "code_revision", "run_at", "started_at"]
        ].reset_index(drop=True)
    if sql == queries.RUN_VERSION:
        run = runs.loc[runs["run_id"] == params[0]].iloc[0]
        backtest = run["mode"] == "backtest"
        return pd.DataFrame(
            [
                {
                    "run_id": params[0],
                    "mode": run["mode"],
                    "strategy_version": run["strategy_version"],
                    "code_revision": run["code_revision"],
                    "version_settings": VERSION_SETTINGS.get(params[0]),
                    "started_at": run["started_at"],
                    "ended_at": current if backtest else pd.NaT,
                    "data_source": "exchange",
                    "data_source_by_symbol": {},
                    "broker": None,
                }
            ]
        )
    if sql == queries.RUN_ACCOUNT_CASH:
        cash = 1_000_000.0 if params[0] == "run-trend-backtest" else 100_000.0
        return pd.DataFrame(
            {"account_id": ["USD-main"], "currency": ["USD"], "initial_cash": [cash]}
        )
    if sql == queries.RUN_ACCOUNTS:
        if params[0] == "run-signals":
            return pd.DataFrame(columns=["account_id", "currency"])
        return pd.DataFrame(
            {"account_id": [account_of(params[0]), "USD-secondary"], "currency": ["USD", "USD"]}
        )
    if sql == queries.ACCOUNT_OVERVIEW:
        overview = runs.assign(
            account_id=runs["run_id"].map(account_of),
            currency="USD",
            last_equity_at=times[-1],
            equity=runs["run_id"].map(FINAL_EQUITY),
            first_equity=runs["run_id"].map(
                lambda run_id: (
                    curve(run_id, account_of(run_id))["equity"].iloc[0]
                    if run_id in FINAL_EQUITY
                    else np.nan
                )
            ),
            gross_exposure=0.65,
            net_exposure=0.2,
            concentration=0.35,
            open_positions=runs["run_id"]
            .map(
                {
                    "run-trend": 2,
                    "run-carry": 2,
                    "run-breakout": 1,
                    "run-backtest": 0,
                    "run-trend-backtest": 0,
                    "run-opening-range": 0,
                }
            )
            .fillna(1),
            halted=runs["run_id"] == "run-carry",
            bankrupt=runs["run_id"] == BANKRUPT_RUN,
            last_decision_bar=times[-1],
            read_at=pd.Timestamp.now(tz="UTC"),
        )
        overview.loc[overview["run_id"] == "run-signals", ["account_id", "currency"]] = None
        overview.loc[overview["run_id"] == "run-signals", "last_equity_at"] = pd.NaT
        overview.loc[
            overview["run_id"] == "run-signals",
            [
                "equity",
                "first_equity",
                "gross_exposure",
                "net_exposure",
                "concentration",
                "open_positions",
            ],
        ] = np.nan
        return overview
    if sql == queries.RECENT_DRAWDOWNS:
        backtests = runs.loc[runs["mode"] == "backtest", "run_id"]
        rows = [
            (
                run_id,
                account_of(run_id),
                queries.with_drawdown(curve(run_id, account_of(run_id)))["drawdown"].min(),
            )
            for run_id in backtests
            if run_id in FINAL_EQUITY
        ]
        return pd.DataFrame(rows, columns=["run_id", "account_id", "max_drawdown"])
    if sql == queries.FIRST_EQUITY:
        return curve(params[0], params[1]).iloc[[0]][["ts", "equity"]].reset_index(drop=True)
    if sql == queries.LATEST_EQUITY:
        last = curve(params[0], params[1]).iloc[[-1]][["ts", "equity"]].reset_index(drop=True)
        return last.assign(bar_end=last["ts"] + pd.Timedelta(hours=1))
    if sql == queries.EQUITY_BUCKETS:
        return equity_buckets(curve(params[0], params[1]), params)
    if sql == queries.PERFORMANCE:
        return pd.DataFrame(
            [
                {
                    "currency": "USD",
                    "net_pnl": 11250.0,
                    "total_return": 0.1125,
                    "max_drawdown": -0.034,
                    "period_sharpe": 1.84,
                    "period_sortino": 2.31,
                    "win_rate": 0.586,
                    "profit_factor": 1.72,
                    "trades": 128,
                    "bankrupt": params[0] == BANKRUPT_RUN,
                }
            ]
        )
    if sql in (queries.OPEN_POSITIONS, queries.OPEN_POSITIONS_BEFORE):
        return pd.DataFrame(
            [
                {
                    "symbol": symbol,
                    "side": side,
                    "remaining_quantity": quantity,
                    "entry_price": entry,
                    "entry_at": times[-12] if symbol == "BTCUSDT" else eth_entry_at,
                    "price": price,
                    "fill_quantity": quantity,
                    "notional": price * quantity,
                    "initial_margin": price * quantity / 2,
                    "leverage": 2.0,
                }
                for symbol, side, quantity, price, entry in [
                    ("BTCUSDT", "long", 0.4, 62000.0, 62000.0),
                    ("ETHUSDT", "short", 4.0, 3200.0, eth_entry),
                ]
            ]
        )

    def marks_of(run_id: str) -> pd.DataFrame:
        """The newest bar of each symbol; the closed run's market is not open now."""
        marks = pd.DataFrame(
            {
                "symbol": ["BTCUSDT", "ETHUSDT"],
                "ts": [times[-1]] * 2,
                "close": [close[-1], 3150.0],
                "calendar_id": "24/7",
                "session_mode": "extended",
            }
        )
        if run_id == CLOSED_RUN:
            calendar_id, session_mode, newest = _closed_market(current)
            marks = marks.assign(ts=newest, calendar_id=calendar_id, session_mode=session_mode)
        return marks

    if sql == queries.LATEST_MARKS:
        return marks_of(params[0])
    if sql == queries.RECENT_MARKS:
        polling = runs.loc[runs["mode"] != "backtest", "run_id"]
        return pd.concat(
            [marks_of(run_id).assign(run_id=run_id) for run_id in polling], ignore_index=True
        )[["run_id", "symbol", "ts", "calendar_id", "session_mode"]]
    if sql == queries.TRADE_EVENTS:
        return events.assign(run_id=params[0][0], contract=None)
    if sql == queries.RUN_SUBSCRIPTIONS:
        return subscriptions(*[("H1", "24/7")] * len(params[0]), run_ids=params[0])
    if sql == queries.TRADE_EXCURSIONS:
        stored = {
            symbol: held.assign(available_at=held["ts"] + pd.Timedelta(hours=1))
            for symbol, held in (("ETHUSDT", eth_bars), ("BTCUSDT", long_bars))
        }
        return trade_excursions(params, lambda run_id, symbol, start, end: stored[symbol])
    if sql == queries.TRADE_FINANCING:
        return financing.iloc[:0].assign(run_id=None)
    if sql == queries.POSITION_EVENTS:
        return events.iloc[::-1].reset_index(drop=True)
    if sql in (queries.POSITION_EVENT_COUNT, queries.POSITION_EVENT_PAGE):
        return event_page(events, sql, params)
    if sql == queries.FINANCING_CASH_FLOWS:
        return financing.iloc[::-1].reset_index(drop=True)
    if sql == queries.CARRIED_EVENTS:
        return events.iloc[:0]
    if sql == queries.CARRIED_FINANCING:
        return financing.iloc[:0]
    if sql == queries.SIGNAL_SYMBOLS:
        return pd.DataFrame(
            {
                "signal_type": ["entry"],
                "symbol": ["BTCUSDT"],
                "recorded": [len(times[10::3])],
                "positive": [len(times[10::3])],
                "negative": [0],
                **signal_reference.symbol_facts(
                    bars, None if params[0] == "run-signals" else times[0]
                ),
            }
        )
    # The other runs' candles come from their own bars, below.
    if "run-signals" in params or sql not in (queries.RUN_BARS_BUCKETS, queries.RUN_BARS_BETWEEN):
        fired = pd.DataFrame({"ts": times[10::3], "signal_value": 1.0})
        read = signal_reference.answers(sql, params, bars, fired)
        if read is not None:
            return read
    if sql == queries.RUN_BARS_BUCKETS:
        series = eth_bars if params[3] == "ETHUSDT" else long_bars
        return bar_buckets(series, params)
    if sql == queries.FIRST_BAR:
        series = eth_bars if params[1] == "ETHUSDT" else long_bars
        return series[["ts"]].head(1)
    if sql == queries.RUN_BARS_BETWEEN:
        start, end = pd.Timestamp(params[2]), pd.Timestamp(params[3])
        series = eth_bars if params[1] == "ETHUSDT" else long_bars
        window = series[(series["ts"] >= start) & (series["ts"] <= end)]
        return window.iloc[::-1].reset_index(drop=True)
    if sql == queries.RUNTIME_EVENTS:
        called = {
            "equity": 9400.0,
            "initial_margin": 11200.0,
            "maintenance_margin": 9800.0,
            "reductions": [
                {"symbol": "BTCUSDT", "quantity": 0.2},
                {"symbol": "ETHUSDT", "quantity": 1},
            ],
            "bankrupt": False,
        }
        return pd.DataFrame(
            [
                {
                    "ts": current - pd.Timedelta(minutes=i * 9),
                    "event_type": kind,
                    "symbol": symbol,
                    "reason": reason,
                    "detail": detail,
                }
                for i, (kind, symbol, reason, detail) in enumerate(
                    [
                        ("runtime_started", "", "Runtime checkpoint restored", None),
                        ("decision_skipped", "BTCUSDT", "No newly completed bar", None),
                        ("halted", "ETHUSDT", "Reconciliation requires operator review", None),
                        ("margin_call", "", None, json.dumps(called)),
                        (
                            "margin_call",
                            "",
                            None,
                            json.dumps({**called, "equity": -500.0, "bankrupt": True}),
                        ),
                    ]
                )
            ]
        )
    raise AssertionError("Unexpected console query")
