"""Hold the console's queries that walk from a run to those it continues, that read a long run
day by day, that seek the points of runs that ended and that measure a trade's excursions to a
real TimescaleDB.

Run with ``TIMESCALE_DSN`` set to a database holding the librae schema::

    python -m tests.console.continued_sql_check

It writes its rows in one transaction and rolls it back.
"""

from __future__ import annotations

import json
import os

import pandas as pd
import psycopg2
from librae.console import queries

from tests.console.sample_data import trade_excursions
from tests.trade_excursion_contract import (
    HOURS,
    MISSING_BAR_CASES,
    MONTH_BARS,
    MONTH_EXCURSION,
    MONTH_FILLS,
    RESIZED_CASES,
    SESSION_BARS,
    SESSION_CASES,
    position_events,
    session_time,
    stored,
)

OLD, MID, NEW, ALONE, ITSELF, LEFT, RIGHT = RUNS = tuple(
    f"continued-sql-check-{name}"
    for name in ("old", "mid", "new", "alone", "itself", "left", "right")
)
# No engine writes the last three: a query has to end on them all the same.
CONTINUES = {MID: OLD, NEW: MID, ITSELF: ITSELF, LEFT: RIGHT, RIGHT: LEFT}


def _hour(number: float) -> pd.Timestamp:
    return pd.Timestamp("2026-08-01", tz="UTC") + pd.Timedelta(hours=number)


# run, account, hour, symbol, event, quantity held after it, hour of entry. The new run has made
# no fill yet: it holds B from the old run and A as the middle one left it. The middle run closed
# C on the bar the old one had reduced it.
FILLS = [
    (OLD, "main", 1, "A", "open", 3.0, 1),
    (OLD, "main", 1, "B", "open", 1.0, 1),
    (OLD, "main", 1, "C", "open", 2.0, 1),
    (OLD, "main", 4, "C", "reduce", 1.0, 1),
    (OLD, "side", 2, "A", "open", 5.0, 2),
    (MID, "main", 4, "A", "reduce", 2.0, 1),
    (MID, "main", 4, "C", "close", 0.0, 1),
    (ALONE, "main", 1, "A", "open", 9.0, 1),
    (ITSELF, "main", 1, "A", "open", 7.0, 1),
    (LEFT, "main", 1, "A", "open", 6.0, 1),
    (RIGHT, "main", 2, "B", "open", 4.0, 2),
]
# run, account, hour, symbol, hour of entry
PAYMENTS = [
    (OLD, "main", 2, "A", 1),
    (OLD, "main", 2, "C", 1),
    (OLD, "side", 3, "A", 2),
    (MID, "main", 5, "A", 1),
]
EQUITY = {OLD: (1, 3), MID: (4, 6), NEW: (7, 7)} | dict.fromkeys(RUNS[3:], (1, 3))
SYMBOLS = ("A", "B")
# The hour of the last bar of each symbol. The new run has stored none yet, nor has the middle one
# of B, whose market is closed.
BARS = {
    OLD: {"A": 3, "B": 2},
    MID: {"A": 6},
    ALONE: {"A": 3},
    ITSELF: {"A": 3},
    LEFT: {"A": 3},
    RIGHT: {"B": 4},
}
MARKS = BARS | {
    MID: {"A": 6, "B": 2},
    NEW: {"A": 6, "B": 2},
    LEFT: {"A": 3, "B": 4},
    RIGHT: {"A": 3, "B": 4},
}


def _store(cursor: object) -> None:
    for number, run in enumerate(RUNS):
        cursor.execute(
            "INSERT INTO backtest_runs (run_id, strategy_name, symbols, timeframe, mode,"
            " primary_subscriptions, started_at) VALUES (%s, %s, %s, 'H1', 'sim', '[{}, {}]', %s)",
            (run, run, json.dumps(SYMBOLS), _hour(number)),
        )
        # A restart of its own records a recovery too, and continues nothing.
        cursor.execute(
            "INSERT INTO runtime_events (run_id, ts, event_type, detail)"
            " VALUES (%s, %s, 'state_recovered', '{\"halted\": false}')",
            (run, _hour(EQUITY[run][1])),
        )
        if run in CONTINUES:
            cursor.execute(
                "INSERT INTO runtime_events (run_id, ts, event_type, detail)"
                " VALUES (%s, %s, 'state_recovered', jsonb_build_object('continued_from', %s))",
                (run, _hour(EQUITY[run][0] - 0.5), CONTINUES[run]),
            )
        for account in ("main", "side"):
            cursor.execute(
                "INSERT INTO strategy_performance (run_id, account_id, currency, initial_cash,"
                " final_equity, net_pnl, total_return) VALUES (%s, %s, 'USD', 1000, 1000, 0, 0)",
                (run, account),
            )
            for hour in sorted(set(EQUITY[run])):
                cursor.execute(
                    "INSERT INTO equity_curve (ts, run_id, account_id, currency, equity,"
                    " strategy_name) VALUES (%s, %s, %s, 'USD', 1000, %s)",
                    (_hour(hour), run, account, run),
                )
        for symbol, last in BARS.get(run, {}).items():
            cursor.executemany(
                "INSERT INTO run_bars (run_id, symbol, ts, available_at, open, high, low, close,"
                " timeframe, calendar_id, session_mode, data_source, instrument_type)"
                " VALUES (%s, %s, %s, %s, 1, 1, 1, %s, 'H1', '24/7', 'extended', 'x', 'spot')",
                [(run, symbol, _hour(at), _hour(at + 1), at) for at in (last - 1, last)],
            )
    cursor.executemany(
        "INSERT INTO position_events (event_id, run_id, strategy_name, mode, timeframe, account_id,"
        " currency, ts, symbol, side, event_type, remaining_quantity, entry_at)"
        " VALUES (%s, %s, 'x', 'sim', 'H1', %s, 'USD', %s, %s, 'long', %s, %s, %s)",
        [
            (f"{run}-e{number:04d}", run, account, _hour(at), symbol, event, held, _hour(entry))
            for number, (run, account, at, symbol, event, held, entry) in enumerate(FILLS)
        ],
    )
    cursor.executemany(
        "INSERT INTO financing_cash_flows (run_id, account_id, currency, ts, symbol, kind, side,"
        " quantity, mark_price, multiplier, rate, cash_flow, entry_at)"
        " VALUES (%s, %s, 'USD', %s, %s, 'funding', 'long', 1, 1, 1, 0, -1, %s)",
        [(run, account, _hour(at), sym, _hour(entry)) for run, account, at, sym, entry in PAYMENTS],
    )


def check(cursor: object) -> None:
    def read(sql: str, params: tuple, *columns: str) -> list[tuple]:
        cursor.execute(sql, params)
        names = [column.name for column in cursor.description]
        rows = pd.DataFrame(cursor.fetchall(), columns=names)
        return list(rows[list(columns)].itertuples(index=False, name=None))

    def held(run: str, account: str = "main", before: float | None = None) -> dict[str, float]:
        if before is None:
            rows = read(queries.OPEN_POSITIONS, (run, account), "symbol", "remaining_quantity")
        else:
            params = (run, account, _hour(before))
            rows = read(queries.OPEN_POSITIONS_BEFORE, params, "symbol", "remaining_quantity")
        return dict(rows)

    assert held(OLD) == {"A": 3, "B": 1, "C": 1}
    assert held(MID) == held(NEW) == {"A": 2, "B": 1}
    # A run's own fills are cut at its last point; those it took over with are all in its equity.
    assert held(OLD, before=4) == {"A": 3, "B": 1, "C": 2}
    assert held(NEW, before=0) == held(NEW)
    assert held(NEW, "side") == {"A": 5}
    assert held(ALONE) == {"A": 9} and held(ALONE, "side") == {}
    assert held(ITSELF) == {"A": 7}
    assert held(LEFT) == held(RIGHT) == {"A": 6, "B": 4}

    def carried(sql: str, run: str, account: str = "main") -> list[tuple]:
        return read(sql, (run, account, account), "symbol", "ts")

    first = [("A", _hour(1)), ("B", _hour(1)), ("C", _hour(1)), ("C", _hour(4))]
    assert carried(queries.CARRIED_EVENTS, MID) == first
    # C is closed since, so nothing of it is carried further.
    assert carried(queries.CARRIED_EVENTS, NEW) == [*first[:2], ("A", _hour(4))]
    assert carried(queries.CARRIED_FINANCING, MID) == [("A", _hour(2)), ("C", _hour(2))]
    assert carried(queries.CARRIED_FINANCING, NEW) == [("A", _hour(2)), ("A", _hour(5))]
    assert carried(queries.CARRIED_EVENTS, NEW, "side") == [("A", _hour(2))]
    assert carried(queries.CARRIED_EVENTS, LEFT) == [("B", _hour(2))]
    for run in (OLD, ALONE, ITSELF):
        for sql in (queries.CARRIED_EVENTS, queries.CARRIED_FINANCING):
            assert carried(sql, run) == []

    recent = read(queries.RECENT_MARKS, (queries.RECENT_RUNS,), "run_id", "symbol", "ts")
    recent = [row for row in recent if row[0] in RUNS]
    assert sorted(recent) == sorted(
        (run, symbol, _hour(at)) for run, marks in MARKS.items() for symbol, at in marks.items()
    )
    for run, marks in MARKS.items():
        assert read(queries.LATEST_MARKS, (run,), "symbol", "ts", "close") == [
            (symbol, _hour(at), at) for symbol, at in marks.items()
        ]

    counts = {
        (run, account): len(held(run, account)) for run in RUNS for account in ("main", "side")
    }
    columns = ("run_id", "account_id", "open_positions")
    for sql in (queries.ACCOUNT_OVERVIEW, queries.ACCOUNT_OVERVIEW_LATEST):
        rows = read(sql, (queries.RECENT_RUNS,), *columns)
        assert {row[:2]: row[2] for row in rows if row[0] in RUNS} == counts

    for account in ("main", "side"):
        params = (account, "sim", queries.DEPLOYMENT_RUNS)
        links = dict(read(queries.DEPLOYMENT_HISTORY, params, "run_id", "continued_from"))
        assert {run: links[run] for run in RUNS if pd.notna(links[run])} == CONTINUES


# A point's timeframe, calendar and time; fills a broker made while its bar lasted, and one after.
POINTS = [
    ("M1", "24/7", "2026-08-01", ["2026-08-01 00:00:59"], "2026-08-01 00:01"),
    ("H1", "24/7", "2026-08-01", ["2026-08-01 00:30"], "2026-08-01 01:00:02"),
    # A day's bar of a night session that opens on Friday lasts to Monday's close.
    (
        "D1",
        "XTAIFEX",
        "2026-11-06 15:00+08:00",
        ["2026-11-06 21:00+08:00", "2026-11-09 13:00+08:00"],
        "2026-11-09 15:05+08:00",
    ),
    # A session's last bar ends with it.
    (
        "H4",
        "XTAIFEX",
        "2026-11-10 12:45+08:00",
        ["2026-11-10 13:30+08:00"],
        "2026-11-10 15:05+08:00",
    ),
    ("MN1", "24/7", "2026-07-01", ["2026-07-31 12:00"], "2026-08-01"),
    ("MN1", "24/7", "2027-02-01", ["2027-02-28 12:00"], "2027-03-01 09:00"),
]


def check_open_positions(cursor: object) -> None:
    """Every page counts what a run held at its last equity point: a broker stamps a fill inside
    the bar the point is of, a sim with the bar's start."""

    def read(sql: str, params: tuple) -> pd.DataFrame:
        cursor.execute(sql, params)
        return pd.DataFrame(cursor.fetchall(), columns=[each.name for each in cursor.description])

    wanted = {}
    for number, (timeframe, calendar_id, at, inside, after) in enumerate(POINTS):
        at, after, *inside = (pd.Timestamp(each) for each in (at, after, *inside))
        at, after, *inside = (
            each.tz_localize("UTC") if each.tz is None else each for each in (at, after, *inside)
        )
        # A run without bars has what is stamped with the point's own time.
        for name, fills, bars in (
            ("live", [at, *inside], True),
            ("sim", [at], True),
            ("no-bars", [at], False),
        ):
            run = f"continued-sql-check-{name}-{number}"
            wanted[run] = len(fills)
            symbols = [f"S{each}" for each in range(len(fills) + 1)]
            flat = pd.DataFrame({"ts": [at], "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0})
            flat = stored(flat, timeframe, calendar_id)
            _store_run(cursor, run, timeframe, {"S0": flat} if bars else {}, symbols, [at])
            cursor.executemany(
                "INSERT INTO position_events (event_id, run_id, strategy_name, mode, timeframe,"
                " account_id, currency, ts, symbol, side, event_type, remaining_quantity, entry_at)"
                " VALUES (%s, %s, 'x', 'sim', %s, 'main', 'USD', %s, %s, 'long', 'open', 1, %s)",
                [
                    (f"{run}-e{symbol}", run, timeframe, filled_at, symbol, filled_at)
                    for symbol, filled_at in zip(symbols, [*fills, after], strict=True)
                ],
            )
    history = read(queries.DEPLOYMENT_HISTORY, ("main", "sim", queries.DEPLOYMENT_RUNS))
    ends = history.drop_duplicates("run_id").set_index("run_id")["bar_end"]
    for sql in (queries.ACCOUNT_OVERVIEW, queries.ACCOUNT_OVERVIEW_LATEST):
        rows = read(sql, (queries.RECENT_RUNS,)).dropna(subset="account_id")
        rows = rows[rows["account_id"] == "main"].set_index("run_id")["open_positions"]
        assert rows[list(wanted)].to_dict() == wanted
        # The runs that continue others too, before and after a point of their own.
        for run in (*RUNS, *wanted):
            [end] = read(queries.LATEST_EQUITY, (run, "main"))["bar_end"]
            assert end == ends[run]
            held = read(queries.OPEN_POSITIONS_BEFORE, (run, "main", end))
            assert len(held) == rows[run], run


def check_long_run(cursor: object) -> None:
    """A run of over a year keeps every day apart: its first 35 make 1,000 each, and the rest 100
    up and down, which one day's change of 35,000 would drown."""
    run = "continued-sql-check-long"
    daily = [0.0] + [1_000.0] * 35 + [100.0, -100.0] * 182
    ts = pd.date_range("2024-01-01", periods=len(daily), freq="D", tz="UTC")
    equity = 1_000_000 + pd.Series(daily).cumsum()
    cursor.execute(
        "INSERT INTO backtest_runs (run_id, strategy_name, symbols, timeframe, mode,"
        " primary_subscriptions, started_at) VALUES (%s, %s, '[\"A\"]', 'D1', 'sim', '[]', %s)",
        (run, run, ts[0]),
    )
    cursor.execute(
        "INSERT INTO strategy_performance (run_id, account_id, currency, initial_cash,"
        " final_equity, net_pnl, total_return) VALUES (%s, 'long', 'USD', 1000000, 1, 0, 0)",
        (run,),
    )
    cursor.executemany(
        "INSERT INTO equity_curve (ts, run_id, account_id, currency, equity, strategy_name)"
        " VALUES (%s, %s, 'long', 'USD', %s, %s)",
        [(at, run, value, run) for at, value in zip(ts, equity, strict=True)],
    )
    cursor.execute(queries.DEPLOYMENT_HISTORY, ("long", "sim", queries.DEPLOYMENT_RUNS))
    rows = pd.DataFrame(cursor.fetchall(), columns=[column.name for column in cursor.description])
    rows = rows.sort_values("ts", ignore_index=True)
    assert rows["ts"].tolist() == ts.tolist() and rows["equity"].tolist() == equity.tolist()
    result = queries.deployment_result(*queries.deployment_history(rows))
    assert result["risk_returns"] == len(daily) - 1
    assert 0.28 < result["period_sharpe"] < 0.32


def check_ended_runs(cursor: object) -> None:
    """Runs that ended before a chunk that another run fills do not read that run's points. The
    years are those of no other check, so that the chunk holds that one run."""
    ended = [f"continued-sql-check-ended-{number}" for number in range(5)]
    for number, run in enumerate(ended):
        points = pd.date_range("2022-01-01", periods=3, freq="D", tz="UTC")
        _store_run(cursor, run, "D1", {}, ["A"], list(points + pd.Timedelta(days=number)))
        cursor.execute(
            "UPDATE strategy_performance SET account_id = 'ended' WHERE run_id = %s", (run,)
        )
        cursor.execute("UPDATE equity_curve SET account_id = 'ended' WHERE run_id = %s", (run,))
    filling, minutes = "continued-sql-check-filling", 5_000
    _store_run(cursor, filling, "M1", {}, ["A"], [pd.Timestamp("2029-06-01", tz="UTC")])
    cursor.execute(
        "INSERT INTO equity_curve (ts, run_id, account_id, currency, equity, strategy_name)"
        " SELECT TIMESTAMPTZ '2029-06-01 00:00Z' + n * interval '1 minute', %s, 'main', 'USD',"
        " 1000, 'x' FROM generate_series(1, %s) AS n",
        (filling, minutes),
    )
    # The planner knows that one run fills the chunk only from its statistics.
    cursor.execute("ANALYZE equity_curve")
    cursor.execute(
        f"EXPLAIN (ANALYZE, FORMAT JSON) {queries.DEPLOYMENT_HISTORY}",
        ("ended", "sim", queries.DEPLOYMENT_RUNS),
    )
    [[[explained]]] = cursor.fetchall()

    def passed_over(node: dict) -> int:
        own = node.get("Rows Removed by Filter", 0) * node["Actual Loops"]
        return own + sum(passed_over(child) for child in node.get("Plans", []))

    assert passed_over(explained["Plan"]) < minutes


def _store_run(
    cursor: object,
    run: str,
    timeframe: str,
    bars: dict[str, pd.DataFrame],
    symbols: list[str],
    points: list[pd.Timestamp],
) -> None:
    """A run of ``symbols`` with the ``bars`` it stored of each and its equity ``points``."""
    cursor.execute(
        "INSERT INTO backtest_runs (run_id, strategy_name, symbols, timeframe, mode,"
        " primary_subscriptions, started_at) VALUES (%s, %s, %s, %s, 'sim', '[]', %s)",
        (run, run, json.dumps(symbols), timeframe, points[0]),
    )
    cursor.execute(
        "INSERT INTO strategy_performance (run_id, account_id, currency, initial_cash,"
        " final_equity, net_pnl, total_return) VALUES (%s, 'main', 'USD', 1000, 1000, 0, 0)",
        (run,),
    )
    cursor.executemany(
        "INSERT INTO equity_curve (ts, run_id, account_id, currency, equity, strategy_name)"
        " VALUES (%s, %s, 'main', 'USD', 1000, %s)",
        [(at, run, run) for at in points],
    )
    cursor.executemany(
        "INSERT INTO run_bars (ts, run_id, symbol, timeframe, calendar_id, session_mode,"
        " data_source, instrument_type, available_at, open, high, low, close) VALUES"
        " (%s, %s, %s, %s, 'x', 'extended', 'test', 'contract_monthly', %s, %s, %s, %s, %s)",
        [
            (
                bar.ts,
                run,
                symbol,
                timeframe,
                bar.available_at,
                bar.open,
                bar.high,
                bar.low,
                bar.close,
            )
            for symbol, own in bars.items()
            for bar in own.itertuples()
        ],
    )


def _check_excursions(
    cursor: object,
    name: str,
    timeframe: str,
    held: dict[str, tuple[list[tuple], pd.DataFrame]],
    wanted: list[tuple[float, float]],
    stores: tuple = (lambda bars: bars,),
    decides: tuple | None = None,
) -> None:
    """The MAE and MFE of each exit of positions, by symbol their fills and stored bars.

    ``stores`` picks of each run that held them, oldest first, the bars it stored, and ``decides``
    those it has equity of where they are others. The first run opened every position and the last
    closed it. The stand-in the page tests read has to say of each stretch what the database does.
    """
    runs = [f"continued-sql-check-{name}-{number}" for number in range(len(stores))]
    kept = {
        run: {symbol: pick(bars) for symbol, (_, bars) in held.items()}
        for run, pick in zip(runs, stores, strict=True)
    }
    decided = sorted({at for _, bars in held.values() for at in bars["ts"]})
    points, start = {}, decided[0]
    for run, pick in zip(runs, decides or stores, strict=True):
        # A run that takes over starts from the point the one before it ended on.
        opening = [] if run == runs[0] else [start - pd.Timedelta(microseconds=1)]
        points[run] = opening + pick(pd.DataFrame({"ts": decided}))["ts"].tolist()
        start = max(points[run])
        _store_run(cursor, run, timeframe, kept[run], list(held), points[run])
    events = pd.concat(
        [
            position_events(
                [(*fill, runs[0] if fill[1] == "open" else runs[-1]) for fill in fills],
                symbol=symbol,
            )
            for symbol, (fills, _) in held.items()
        ],
        ignore_index=True,
    )
    trades = queries.pooled_trades(
        events, pd.DataFrame(), pd.DataFrame({"origin": runs[0]}, index=runs)
    )
    cursor.execute(queries.RUN_SUBSCRIPTIONS, (runs,))
    named = pd.DataFrame(cursor.fetchall(), columns=[each.name for each in cursor.description])
    params, _ = queries.excursion_params(trades, named)
    cursor.execute(queries.TRADE_EXCURSIONS, params)
    rows = pd.DataFrame(cursor.fetchall(), columns=[each.name for each in cursor.description])
    stand_in = trade_excursions(params, lambda run, symbol, *_: kept[run][symbol], points.get)
    order = ["stretch", "bars", "low", "high"]
    pd.testing.assert_frame_equal(
        rows.sort_values(order, ignore_index=True),
        stand_in.sort_values(order, ignore_index=True),
        check_dtype=False,
    )
    # By position, and then in the order of its exits.
    trades = queries.with_excursions(trades, rows).sort_values("symbol", kind="stable")
    found = trades[["mae", "mfe"]].reset_index(drop=True)
    pd.testing.assert_frame_equal(found, pd.DataFrame(wanted, columns=["mae", "mfe"], dtype=float))


def check_excursions(cursor: object) -> None:
    """Trades over a session that ends in a short bar, over bars that are not stored and in months
    of any length, held by one run and by several, and trades of positions added to and reduced."""

    def sessions(cases: list, bars: pd.DataFrame) -> tuple[dict, list]:
        held = {
            f"S{number}": (
                [
                    (session_time(entry[0]), "open", 1, entry[1]),
                    (session_time(exit_[0]), "close", 1, exit_[1]),
                ],
                stored(bars, "H4", "XTAIFEX"),
            )
            for number, (entry, exit_, *_) in enumerate(case.values for case in cases)
        }
        return held, [(mae / 100, mfe / 100) for *_, mfe, mae in (case.values for case in cases)]

    def day(bars: pd.DataFrame) -> pd.DataFrame:
        return bars[bars["ts"] < session_time("15:00")]

    def night(bars: pd.DataFrame) -> pd.DataFrame:
        return bars[bars["ts"] >= session_time("15:00")]

    def nothing(bars: pd.DataFrame) -> pd.DataFrame:
        return bars.iloc[:0]

    held, wanted = sessions(SESSION_CASES, SESSION_BARS)
    _check_excursions(cursor, "one", "H4", held, wanted)
    # The second run stored what came after, and one between them was replaced before any bar.
    _check_excursions(cursor, "two", "H4", held, wanted, (lambda bars: bars, night))
    over = {symbol: held[symbol] for symbol in ("S0", "S3")}
    _check_excursions(cursor, "three", "H4", over, [wanted[0], wanted[3]], (day, nothing, night))

    # One that decided bars it did not store leaves a part of the trade unknown.
    unknown = [(float("nan"), float("nan"))] * 2
    _check_excursions(cursor, "lost", "H4", over, unknown, (day, nothing), (day, night))

    short = SESSION_BARS[SESSION_BARS["ts"] != session_time("15:00")]
    _check_excursions(cursor, "missing", "H4", *sessions(MISSING_BAR_CASES, short))
    months = {"M": (MONTH_FILLS, stored(MONTH_BARS, "MN1"))}
    _check_excursions(cursor, "month", "MN1", months, [MONTH_EXCURSION])

    held, wanted = {}, []
    for number, case in enumerate(RESIZED_CASES):
        fills, rows, exits = case.values
        bars = pd.DataFrame(rows, columns=["open", "high", "low", "close"], dtype=float)
        held[f"R{number}"] = fills, stored(bars.assign(ts=HOURS[: len(rows)]), "H1")
        wanted += [(loss / value, profit / value) for loss, profit, value in exits]
    _check_excursions(cursor, "resized", "H1", held, wanted)


def main() -> None:
    connection = psycopg2.connect(os.environ["TIMESCALE_DSN"])
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET TIME ZONE 'UTC'")
            cursor.execute("SET statement_timeout = '10s'")
            _store(cursor)
            check(cursor)
            print("the queries over continued runs agree")
            check_open_positions(cursor)
            print("open positions are those of the last equity point")
            check_long_run(cursor)
            print("a long run is read day by day")
            check_excursions(cursor)
            print("a trade's excursions go by the bars stored and the quantity held")
            check_ended_runs(cursor)
            print("a run that ended does not read the points of one that goes on")
    finally:
        connection.rollback()
        connection.close()


if __name__ == "__main__":
    main()
