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
from librae.core.utils import interval_to_timedelta

from tests.trade_excursion_contract import (
    HOURS,
    RESIZED_CASES,
    SESSION_BARS,
    SESSION_CASES,
    position_events,
    session_time,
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


def check_open_positions(cursor: object) -> None:
    """The run directory counts what a run held at its last equity point, whatever its bars: a
    broker stamps a fill inside the bar the point is of, a sim with the bar's start."""
    at, wanted = _hour(0), {}
    for timeframe in ("M1", "M15", "H1", "H4", "D1", "D3", "W1", "MN1", "MN3"):
        length = interval_to_timedelta(timeframe)
        second = pd.Timedelta(seconds=1)
        for mode, fills in (
            ("live", {"A": at - second, "B": at + length / 2, "C": at + length - second}),
            ("sim", {"A": at - length, "B": at}),
        ):
            run = f"continued-sql-check-{mode}-{timeframe}"
            wanted[run] = len(fills)
            cursor.execute(
                "INSERT INTO backtest_runs (run_id, strategy_name, symbols, timeframe, mode,"
                " primary_subscriptions, started_at) VALUES (%s, %s, '[\"A\"]', %s, %s, '[]', %s)",
                (run, run, timeframe, mode, at),
            )
            cursor.execute(
                "INSERT INTO equity_curve (ts, run_id, account_id, currency, equity, strategy_name)"
                " VALUES (%s, %s, 'main', 'USD', 1000, %s)",
                (at, run, run),
            )
            # The next point has the fills of the bar after it.
            cursor.executemany(
                "INSERT INTO position_events (event_id, run_id, strategy_name, mode, timeframe,"
                " account_id, currency, ts, symbol, side, event_type, remaining_quantity, entry_at)"
                " VALUES (%s, %s, 'x', %s, %s, 'main', 'USD', %s, %s, 'long', 'open', 1, %s)",
                [
                    (f"{run}-e{symbol}", run, mode, timeframe, filled_at, symbol, filled_at)
                    for symbol, filled_at in (fills | {"D": at + length}).items()
                ],
            )
    for sql in (queries.ACCOUNT_OVERVIEW, queries.ACCOUNT_OVERVIEW_LATEST):
        cursor.execute(sql, (queries.RECENT_RUNS,))
        run_id, count = (
            [column.name for column in cursor.description].index(name)
            for name in ("run_id", "open_positions")
        )
        found = {row[run_id]: row[count] for row in cursor.fetchall()}
        assert {run: found[run] for run in wanted} == wanted, found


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


def _store_bars(cursor: object, run: str, timeframe: str, bars: dict[str, pd.DataFrame]) -> None:
    """A run and the ``bars`` it stored of each symbol."""
    cursor.execute(
        "INSERT INTO backtest_runs (run_id, strategy_name, symbols, timeframe, mode,"
        " primary_subscriptions, started_at) VALUES (%s, %s, '[\"A\"]', %s, 'sim', '[]', now())",
        (run, run, timeframe),
    )
    cursor.executemany(
        "INSERT INTO run_bars (ts, run_id, symbol, timeframe, calendar_id, session_mode,"
        " data_source, instrument_type, available_at, open, high, low, close) VALUES"
        " (%s, %s, %s, %s, 'XTAIFEX', 'extended', 'test', 'contract_monthly', %s, %s, %s, %s, %s)",
        [
            (bar.ts, run, symbol, timeframe, bar.ts, bar.open, bar.high, bar.low, bar.close)
            for symbol, own in bars.items()
            for bar in own.itertuples()
        ],
    )


def _read_excursions(cursor: object, positions: list[pd.DataFrame], runs: list[str]) -> list:
    """The MAE and MFE of each exit of one account's ``positions``, as Performance reads them."""
    events = pd.concat(positions, ignore_index=True)
    trades = queries.pooled_trades(
        events, pd.DataFrame(), pd.DataFrame({"origin": runs[0]}, index=runs)
    )
    cursor.execute(queries.RUN_SUBSCRIPTIONS, (runs,))
    timeframes = pd.DataFrame(cursor.fetchall(), columns=[each.name for each in cursor.description])
    params, _ = queries.excursion_params(trades, timeframes)
    cursor.execute(queries.TRADE_EXCURSIONS, params)
    rows = pd.DataFrame(cursor.fetchall(), columns=["stretch", "bars", "low", "high"])
    # By position, and then in the order of its exits.
    trades = queries.with_excursions(trades, rows).sort_values("symbol", kind="stable")
    return trades[["mae", "mfe"]].to_numpy().tolist()


def check_excursions(cursor: object) -> None:
    """Trades over a session that ends in a short bar, held by one run and by two, and trades of
    positions added to and reduced."""
    day, night, resized = (f"continued-sql-check-{name}" for name in ("day", "night", "resized"))
    cases = [case.values for case in SESSION_CASES]
    symbols = [f"S{number}" for number in range(len(cases))]
    late = SESSION_BARS[SESSION_BARS["ts"] >= session_time("15:00")]
    _store_bars(cursor, day, "H4", dict.fromkeys(symbols, SESSION_BARS))
    _store_bars(cursor, night, "H4", dict.fromkeys(symbols, late))
    wanted = [[mae / 100, mfe / 100] for *_, mfe, mae in cases]
    for runs in ([day], [day, night]):
        positions = [
            position_events(
                [
                    (session_time(entry[0]), "open", 1, entry[1], day),
                    (session_time(exit_[0]), "close", 1, exit_[1], runs[-1]),
                ],
                symbol=symbol,
            )
            for symbol, (entry, exit_, *_) in zip(symbols, cases, strict=True)
        ]
        found = _read_excursions(cursor, positions, runs)
        pd.testing.assert_frame_equal(pd.DataFrame(found), pd.DataFrame(wanted))

    bars, positions, wanted = {}, [], []
    for number, case in enumerate(RESIZED_CASES):
        fills, rows, exits = case.values
        symbol = f"R{number}"
        bars[symbol] = pd.DataFrame(rows, columns=["open", "high", "low", "close"], dtype=float)
        bars[symbol]["ts"] = HOURS[: len(rows)]
        positions.append(position_events([(*fill, resized) for fill in fills], symbol=symbol))
        wanted += [[loss / value, profit / value] for loss, profit, value in exits]
    _store_bars(cursor, resized, "H1", bars)
    found = _read_excursions(cursor, positions, [resized])
    pd.testing.assert_frame_equal(pd.DataFrame(found), pd.DataFrame(wanted))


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
    finally:
        connection.rollback()
        connection.close()


if __name__ == "__main__":
    main()
