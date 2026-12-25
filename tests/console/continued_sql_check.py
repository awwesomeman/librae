"""Hold the console's queries that walk from a run to those it continues, that read a long run
day by day and that measure a trade's excursions to a real TimescaleDB.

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

from tests.trade_excursion_contract import SESSION_BARS, SESSION_CASES, session_time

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
    assert held(NEW, before=4) == {"A": 3, "B": 1, "C": 2}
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


def check_excursions(cursor: object) -> None:
    """Trades over a session that ends in a short bar, held by one run and by two."""
    names, bars = ["continued-sql-check-day", "continued-sql-check-night"], SESSION_BARS
    night = bars["ts"] >= session_time("15:00")
    stored = {names[0]: bars, names[1]: bars[night]}
    for run, own in stored.items():
        cursor.execute(
            "INSERT INTO backtest_runs (run_id, strategy_name, symbols, timeframe, mode,"
            " primary_subscriptions, started_at) VALUES (%s, %s, '[\"A\"]', 'H4', 'sim', '[]', %s)",
            (run, run, bars["ts"].iloc[0]),
        )
        cursor.executemany(
            "INSERT INTO run_bars (ts, run_id, symbol, timeframe, calendar_id, session_mode,"
            " data_source, instrument_type, available_at, open, high, low, close) VALUES"
            " (%s, %s, 'A', 'H4', 'XTAIFEX', 'extended', 'test', 'contract_monthly', %s, %s, %s, %s, %s)",
            [
                (bar.ts, run, bar.ts, bar.open, bar.high, bar.low, bar.close)
                for bar in own.itertuples()
            ],
        )
    cases = [case.values for case in SESSION_CASES]
    trades = pd.DataFrame(
        {
            "side": "long",
            "entry_price": [entry[1] for entry, *_ in cases],
            "exit_price": [exit_[1] for _, exit_, *_ in cases],
        }
    )
    for held_by in (1, 2):
        each = [number for number in range(len(cases)) for _ in range(held_by)]
        params = (
            each,
            [*range(1, held_by + 1)] * len(cases),
            [session_time(cases[number][0][0]).timestamp() for number in each],
            [session_time(cases[number][1][0]).timestamp() for number in each],
            [cases[number][0][1] for number in each],
            [False] * len(each),
            names[:held_by],
            ["A"] * held_by,
            [4 * 3600] * held_by,
        )
        cursor.execute(queries.TRADE_EXCURSIONS, params)
        found = pd.DataFrame(cursor.fetchall(), columns=["trade", "bars", "low", "high"])
        out = queries.with_excursions(trades, found)
        wanted = pd.DataFrame([case[2:] for case in cases], columns=["mfe", "mae"]) / 100
        pd.testing.assert_frame_equal(out[["mfe", "mae"]], wanted)


def main() -> None:
    connection = psycopg2.connect(os.environ["TIMESCALE_DSN"])
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET TIME ZONE 'UTC'")
            cursor.execute("SET statement_timeout = '10s'")
            _store(cursor)
            check(cursor)
            print("the queries over continued runs agree")
            check_long_run(cursor)
            print("a long run is read day by day")
            check_excursions(cursor)
            print("a trade's excursions go by the bars stored")
    finally:
        connection.rollback()
        connection.close()


if __name__ == "__main__":
    main()
