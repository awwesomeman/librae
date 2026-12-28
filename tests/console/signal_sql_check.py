"""Hold the Signal page's SQL to its plain reference on a real TimescaleDB, and what the page makes
of a run too long to hold to what it makes of the same run in memory.

Run with ``TIMESCALE_DSN`` set to a database holding the librae schema::

    python -m tests.console.signal_sql_check

It writes its rows in one transaction and rolls it back, but for the runs it saves to see what is
stored of their signals (``stored_effects_check``), which it deletes again.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import numpy as np
import pandas as pd
import psycopg2
from librae.console import queries
from librae.core.signal_effect import contract_changes, signal_bars
from librae.core.signal_strength import is_graded

from tests.console import signal_reference, stored_effects_check

RUN, SYMBOL = "signal-sql-check", "CHECK"


@dataclass(frozen=True)
class Case:
    """One run's bars and signals, and how the page reads them."""

    name: str
    ts: pd.DatetimeIndex
    horizon: int
    fires: float = 0.1
    calendar_id: str = "24/7"
    rolled: bool = False
    side: int = 0
    decided_at: int | None = None
    timeframe: str = "H1"


def _clock(start: str, periods: int, freq: str) -> pd.DatetimeIndex:
    return pd.date_range(start, periods=periods, freq=freq, tz="UTC")


_ALIAS = {"calendar_id": "XTAIFEX"}
_NOVEMBER = _clock("2026-11-10 00:00", 1500, "10min")
CASES = [
    Case("every bar of a short window", _clock("2026-03-01", 500, "h"), 5),
    Case("a path of spaced points", _clock("2026-03-01", 700, "h"), 50),
    Case("one bar ahead", _clock("2026-03-01", 300, "h"), 1),
    Case("daily bars", _clock("2024-03-01", 400, "D"), 2, calendar_id="XNYS"),
    Case("a rolled series", _NOVEMBER, 12, calendar_id="XTAIFEX", rolled=True),
    Case("a venue alias", _NOVEMBER, 12, calendar_id="XTAIFEX"),
    # The month last trades at 05:30, as the last bar of one starts and inside that of the other.
    Case("ends as a contract changes", _clock("2026-11-17 05:30", 145, "10min"), 12, **_ALIAS),
    Case("ends across a change", _clock("2026-11-16 21:00", 33, "h"), 5, fires=0.5, **_ALIAS),
    Case("buys only", _clock("2026-03-01", 500, "h"), 10, side=1, fires=0.3),
    Case("sells only", _clock("2026-03-01", 500, "h"), 10, side=-1, fires=0.3),
    Case("after a warm-up", _clock("2026-03-01", 500, "h"), 10, decided_at=200),
    Case("a signal on every bar", _clock("2026-03-01", 200, "h"), 10, fires=1.0),
    Case("fewer bars than the window", _clock("2026-03-01", 20, "h"), 40, fires=0.5),
    Case("a daylight saving change", _clock("2026-03-05", 400, "h"), 6, calendar_id="XNYS"),
]


def _bars(case: Case, rng: np.random.Generator) -> pd.DataFrame:
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, len(case.ts))))
    opens = close * np.exp(rng.normal(0, 0.004, len(case.ts)))
    high = np.maximum(opens, close) * (1 + rng.uniform(0, 0.01, len(case.ts)))
    low = np.minimum(opens, close) * (1 - rng.uniform(0, 0.01, len(case.ts)))
    return pd.DataFrame({"ts": case.ts, "open": opens, "high": high, "low": low, "close": close})


def _signals(case: Case, rng: np.random.Generator) -> pd.DataFrame:
    fires = rng.random(len(case.ts)) < case.fires
    if case.decided_at is not None:
        fires[case.decided_at] = True
    ts = case.ts[fires]
    # Some fall between two bars, and one comes before the first.
    ts = ts + pd.to_timedelta(rng.choice([0, 0, 7], len(ts)), unit="s")
    ts = ts.insert(0, case.ts[0] - pd.Timedelta(days=1))
    return pd.DataFrame({"ts": ts, "signal_value": rng.choice([-2.0, 1.0, 1.0], len(ts))})


def _store(cursor: object, case: Case, bars: pd.DataFrame, signals: pd.DataFrame) -> None:
    cursor.execute("DELETE FROM backtest_runs WHERE run_id = %s", (RUN,))
    cursor.execute("DELETE FROM signal_events WHERE run_id = %s", (RUN,))
    cursor.execute(
        "INSERT INTO backtest_runs (run_id, strategy_name, symbols, timeframe, primary_subscriptions)"
        " VALUES (%s, %s, '[]', 'H1', '[]')",
        (RUN, RUN),
    )
    insert = """
        INSERT INTO run_bars (run_id, symbol, ts, available_at, observed_at, open, high, low, close,
                              timeframe, calendar_id, session_mode, data_source, instrument_type)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'H1', %s, 'extended', 'fixture', 'spot')
    """
    rows = []
    for n, bar in enumerate(bars.itertuples(index=False)):
        prices = (bar.open, bar.high, bar.low, bar.close)
        known = bar.ts + pd.Timedelta(hours=1)
        seen = known + pd.Timedelta(hours=1)
        rows.append((RUN, SYMBOL, bar.ts, known, seen, *prices, case.calendar_id))
        if n % 5 == 0:  # earlier versions, one of them never observed
            stale = (1.5 * bar.open, 1.7 * bar.high, 1.5 * bar.low, 1.5 * bar.close)
            rows.append((RUN, SYMBOL, bar.ts, known, known, *stale, case.calendar_id))
            rows.append((RUN, SYMBOL, bar.ts, known, None, *prices[:3], 0.1, case.calendar_id))
    cursor.executemany(insert, rows)
    cursor.executemany(
        """
        INSERT INTO signal_events
            (run_id, strategy_name, symbol, mode, timeframe, signal_type, ts, signal_value)
        VALUES (%s, %s, %s, 'backtest', 'H1', 'entry', %s, %s)
        """,
        [(RUN, RUN, SYMBOL, row.ts, row.signal_value) for row in signals.itertuples()],
    )


def _read(cursor: object, sql: str, params: tuple) -> pd.DataFrame:
    cursor.execute(sql, params)
    return pd.DataFrame(cursor.fetchall(), columns=[column.name for column in cursor.description])


def compare(found: pd.DataFrame, expected: pd.DataFrame, what: str) -> None:
    """Fail unless both hold the same rows with the same figures."""
    found, expected = (rows.sort_values("ts", ignore_index=True) for rows in (found, expected))
    assert list(found.columns) == list(expected.columns), f"{what}: columns"
    for column in expected.columns:
        ours, theirs = found[column], expected[column]
        assert ours.isna().tolist() == theirs.isna().tolist(), f"{what}: {column} missing"
        known = theirs.notna()
        if column in ("ts", "starts", "ends", "bucket"):
            assert ours[known].tolist() == theirs[known].tolist(), f"{what}: {column}"
            continue
        for n, (one, other) in enumerate(zip(ours[known], theirs[known], strict=True)):
            np.testing.assert_allclose(
                np.asarray(one, float), np.asarray(other, float), err_msg=f"{what}: {column} {n}"
            )


def check(cursor: object, case: Case, seed: int) -> int:
    rng = np.random.default_rng(seed)
    bars, signals = _bars(case, rng), _signals(case, rng)
    _store(cursor, case, bars, signals)
    since = None if case.decided_at is None else case.ts[case.decided_at]
    changes = contract_changes(bars["ts"], case.calendar_id, rolled=case.rolled)
    assert len(changes) or case.calendar_id != "XTAIFEX"
    how = (case.horizon, case.timeframe)

    def read(sql: str, params: tuple) -> pd.DataFrame:
        """The rows the database gives, once they are the reference's."""
        found = _read(cursor, sql, params)
        expected = signal_reference.answers(sql, params, bars, signals)
        compare(found, expected.reset_index(drop=True), f"{case.name}, {sql.split()[1]}")
        return found

    # As the page reads a run it can hold.
    stored = len(bars) + 2 * len(bars[::5])  # with the earlier versions
    *run, symbols_most, first, last = queries.signal_symbols_params(RUN)
    assert symbols_most == queries.MOST_MEASURED + 1
    for most in (stored - 1, stored + 1):
        found = _read(cursor, queries.SIGNAL_SYMBOLS, (*run, most, first, last)).iloc[0]
        assert found["bars"] == min(most, stored)
        assert (found["first_bar"], found["last_bar"]) == (bars["ts"].iloc[0], bars["ts"].iloc[-1])
        assert found["calendar_id"] == case.calendar_id
    held = read(queries.RUN_BARS, (RUN, SYMBOL))
    known = read(queries.RUN_SIGNALS, (RUN, SYMBOL, "entry"))
    fired = signal_bars(held, known, case.side, since)
    short = queries.measure_windows(held, fired, changes, *how)

    # And as it reads a longer one.
    rows = read(queries.SIGNAL_BARS, (RUN, SYMBOL, "entry", case.side, case.side, since))
    assert rows["ts"].tolist() == fired.tolist()
    params = queries.signal_window_params(RUN, SYMBOL, fired, *how)
    windows = queries.read_windows(read(queries.SIGNAL_WINDOWS, params), changes)
    pd.testing.assert_frame_equal(windows, short, check_dtype=False)
    middle = case.ts[len(case.ts) // 2]
    around = read(queries.BARS_AROUND, (RUN, SYMBOL, middle, 7, RUN, SYMBOL, middle, 9))
    compare(around, queries.around(held, middle, 7, 9), f"{case.name}, around")

    # The candles a drag reads, from the run's own bars and from longer ones.
    span = (case.ts[len(case.ts) // 4], middle)
    rows = _read(cursor, queries.RUN_BARS_BETWEEN, (RUN, SYMBOL, *span, 1_000))
    inside = held[held["ts"].between(*span)].reset_index(drop=True)
    compare(queries.oldest_first(rows), inside, f"{case.name}, between")
    # What the signals in it are worth, each one's or the last of a candle's.
    for side in (0, 1, -1):
        for resolution in ("M1", "H4"):
            bucket = (queries.bucket_seconds(resolution), queries.BUCKET_ORIGIN)
            which = (RUN, SYMBOL, "entry", side, side)
            read(queries.RUN_SIGNAL_VALUES, (*bucket, *which, *span))
    for resolution in ("H4", "D1"):
        step = queries.interval_to_timedelta(resolution)
        start, end = queries.bucket_start(span[0], resolution), span[1].floor("D") + step
        bucket = (queries.bucket_seconds(resolution), queries.BUCKET_ORIGIN)
        rows = read(queries.RUN_BARS_BUCKETS, (*bucket, RUN, SYMBOL, start, end))
        inside = held[held["ts"].between(start, end)]
        compare(rows, queries.candles(inside, resolution), f"{case.name}, {resolution}")
    return len(fired)


def check_choices(cursor: object) -> None:
    """What picks a run's buttons and the bars after its signals, over the last case's signals."""

    def found() -> dict:
        rows = _read(cursor, queries.SIGNAL_SYMBOLS, queries.signal_symbols_params(RUN))
        (row,) = rows.to_dict("records")
        return row

    values = _read(cursor, "SELECT signal_value AS v FROM signal_events WHERE run_id = %s", (RUN,))[
        "v"
    ]
    none = found()
    assert (none["positive"], none["negative"]) == ((values > 0).sum(), (values < 0).sum())
    assert none["recorded"] == len(values) and none["graded"] == is_graded(values, "entry", 0)
    # A zero is a strength of its own in a value, and no signal in the others.
    cursor.execute("SAVEPOINT kinds")
    for stored in ([0.0, 1.0], [1.0, 1.0], [1.0, 2.0], [-1.0, 1.0], [0.0, 0.0]):
        for kind in ("entry", "exit", "buy", "sell", "value"):
            cursor.execute(
                "UPDATE signal_events SET signal_type = %s, signal_value = CASE ts "
                "WHEN (SELECT MAX(ts) FROM signal_events WHERE run_id = %s) THEN %s ELSE %s END "
                "WHERE run_id = %s",
                (kind, RUN, *stored, RUN),
            )
            # The size of an exit is told apart like any other here, and left out by the page.
            told = is_graded(pd.Series(stored), "entry" if kind == "exit" else kind, 0)
            assert found()["graded"] == told, (kind, stored)
    cursor.execute("ROLLBACK TO SAVEPOINT kinds")
    # The sells here are all of one size and so are the buys, until one is not.
    names = {1: "positive_graded", -1: "negative_graded"}
    for side, name in names.items():
        assert not none[name] and not is_graded(values, "entry", side)
        # NaN is above zero to PostgreSQL, so of the sells it only leaves one less to count.
        usual = float(values[values * side > 0].iloc[0])
        for size in (2 * usual, float("nan"), usual):
            cursor.execute(
                "UPDATE signal_events SET signal_value = %s WHERE run_id = %s AND ts = "
                "(SELECT MAX(ts) FROM signal_events WHERE run_id = %s "
                "AND (sign(signal_value) = %s OR signal_value = 'NaN'))",
                (size, RUN, RUN, side),
            )
            row = found()
            assert row[name] == (size == 2 * usual) and not row[names[-side]]
    assert pd.isna(none["median_held"]) and pd.isna(none["since"])
    assert not (none["long"] or none["short"] or none["rolled"])
    cursor.executemany(
        """
        INSERT INTO position_events (event_id, run_id, strategy_name, mode, timeframe, ts, contract,
                                     account_id, currency, symbol, side, event_type, periods_held)
        VALUES (%s, %s, %s, 'backtest', 'H1', '2026-03-01', %s, 'a', 'USD', %s, 'short', %s, %s)
        """,
        [
            (f"{RUN}-{n}", RUN, RUN, contract, SYMBOL, event, held)
            for n, (contract, event, held) in enumerate(
                [
                    ("202603", "open", None),
                    (None, "reduce", 90),
                    (None, "close", 3),
                    (None, "close", 7),
                    (None, "close", 80),
                ]
            )
        ],
    )
    cursor.executemany(
        """
        INSERT INTO equity_curve (run_id, strategy_name, account_id, currency, ts, equity)
        VALUES (%s, %s, 'a', 'USD', %s, 1)
        """,
        [(RUN, RUN, "2026-03-04 05:00+00"), (RUN, RUN, "2026-03-04 04:00+00")],
    )
    trades = found()
    assert trades["median_held"] == 7 and trades["short"] and not trades["long"]
    assert trades["rolled"] and trades["since"] == pd.Timestamp("2026-03-04 04:00", tz="UTC")
    # A start before the first point says that bars are decided on as they are available: the bar
    # that is so at that point, and not the one before it, is the symbol's first.
    bars = _read(cursor, "SELECT DISTINCT ts, available_at FROM run_bars WHERE run_id = %s", (RUN,))
    bar = bars.sort_values("ts").iloc[10]
    cursor.execute("DELETE FROM equity_curve WHERE run_id = %s AND ts > %s", (RUN, trades["since"]))
    cursor.execute("UPDATE equity_curve SET ts = %s WHERE run_id = %s", (bar["available_at"], RUN))
    for mode, start, since in (
        ("backtest", bar["ts"], bar["ts"]),
        ("backtest", bar["available_at"], bar["available_at"]),
        ("sim", bar["ts"], bar["available_at"]),
    ):
        cursor.execute(
            "UPDATE backtest_runs SET mode = %s, started_at = %s WHERE run_id = %s",
            (mode, start, RUN),
        )
        assert found()["since"] == since


def main() -> None:
    connection = psycopg2.connect(os.environ["TIMESCALE_DSN"])
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET TIME ZONE 'UTC'")
            for seed, case in enumerate(CASES):
                print(f"{case.name}: {check(cursor, case, seed)} signals agree")
            check_choices(cursor)
            connection.rollback()
            stored_effects_check.check(cursor)
    finally:
        connection.rollback()
        connection.close()


if __name__ == "__main__":
    main()
