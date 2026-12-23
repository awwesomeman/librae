"""Hold the Signal page's SQL to its pandas reference on a real TimescaleDB.

Run with ``TIMESCALE_DSN`` set to a database holding the librae schema::

    python -m tests.console.signal_sql_check

It writes its rows in one transaction and rolls it back.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
import psycopg2
from librae.console import queries

from tests.console import signal_reference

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
    price_col: str = "open"
    side: int = 0
    decided_at: int | None = None
    periods_at: tuple[int, ...] = field(default_factory=tuple)


def _clock(start: str, periods: int, freq: str) -> pd.DatetimeIndex:
    return pd.date_range(start, periods=periods, freq=freq, tz="UTC")


_NOVEMBER = _clock("2026-11-10 00:00", 1500, "10min")
CASES = [
    Case("every bar of a short window", _clock("2026-03-01", 500, "h"), 5),
    Case("a path of spaced points", _clock("2026-03-01", 700, "h"), 50),
    Case("from the close", _clock("2026-03-01", 500, "h"), 24, price_col="close"),
    Case("one bar ahead from the close", _clock("2026-03-01", 300, "h"), 1, price_col="close"),
    Case("daily bars", _clock("2024-03-01", 400, "D"), 2, calendar_id="XNYS"),
    Case("a rolled series", _NOVEMBER, 12, calendar_id="XTAIFEX", rolled=True),
    Case("a venue alias", _NOVEMBER, 12, calendar_id="XTAIFEX"),
    Case("buys only", _clock("2026-03-01", 500, "h"), 10, side=1, fires=0.3),
    Case("sells only", _clock("2026-03-01", 500, "h"), 10, side=-1, fires=0.3),
    Case("after a warm-up", _clock("2026-03-01", 500, "h"), 10, decided_at=200),
    Case("by period", _clock("2026-03-01", 900, "h"), 10, fires=0.3, periods_at=(300, 600)),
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
    ts = case.ts[rng.random(len(case.ts)) < case.fires]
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
            stale = tuple(1.5 * price for price in prices)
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


def _numbers(frame: pd.DataFrame, column: str) -> np.ndarray:
    """A column of numbers or of lists of them as one flat array, NaN for a missing one."""
    cells = [cell if isinstance(cell, list) else [cell] for cell in frame[column]]
    return np.array([np.nan if v is None else float(v) for cell in cells for v in cell])


def compare(found: pd.DataFrame, expected: pd.DataFrame, keys: list[str], what: str) -> None:
    """Fail unless both hold the same rows with the same figures, in any order of the averages."""
    assert len(found) == len(expected), f"{what}: {len(found)} rows, not {len(expected)}"
    if keys:
        found, expected = (
            frame.assign(**{key: frame[key].astype(str) for key in ("ts", "clock")})
            .assign(fifth=pd.to_numeric(frame["fifth"]).fillna(0))
            .sort_values(keys)
            .reset_index(drop=True)
            for frame in (found, expected)
        )
    for column in expected.columns:
        if column in ("ts", "clock"):
            assert found[column].tolist() == expected[column].tolist(), f"{what}: {column}"
            continue
        ours, theirs = _numbers(found, column), _numbers(expected, column)
        assert ours.shape == theirs.shape, f"{what}: {column} lengths"
        np.testing.assert_allclose(ours, theirs, rtol=1e-9, atol=1e-9, err_msg=f"{what}: {column}")


def check(cursor: object, case: Case, seed: int) -> int:
    rng = np.random.default_rng(seed)
    bars, signals = _bars(case, rng), _signals(case, rng)
    _store(cursor, case, bars, signals)
    since = None if case.decided_at is None else case.ts[case.decided_at]
    changes = queries.contract_changes(bars["ts"], case.calendar_id, rolled=case.rolled)
    assert len(changes) or case.calendar_id != "XTAIFEX"

    params = queries.average_bar_params(RUN, SYMBOL, since, changes, case.price_col, case.horizon)
    compare(
        _read(cursor, queries.AVERAGE_BAR, params),
        signal_reference.average_bar(bars, params),
        [],
        f"{case.name}, average bar",
    )
    params = queries.signal_window_params(
        RUN,
        SYMBOL,
        "entry",
        case.side,
        since,
        case.calendar_id,
        changes,
        case.price_col,
        case.horizon,
        tuple(case.ts[at] for at in case.periods_at),
    )
    expected = signal_reference.signal_windows(bars, signals, params)
    found = _read(cursor, queries.SIGNAL_WINDOWS, params)
    compare(found, expected, ["ts", "clock", "period", "fifth"], f"{case.name}, signal windows")
    middle = case.ts[len(case.ts) // 2]
    params = (RUN, SYMBOL, middle, 7, RUN, SYMBOL, middle, 9)
    around, shown = (
        _read(cursor, queries.BARS_AROUND, params),
        signal_reference.bars_around(bars, params),
    )
    assert around["ts"].tolist() == shown["ts"].tolist()
    np.testing.assert_allclose(around.iloc[:, 1:].astype(float), shown.iloc[:, 1:])
    return int(expected["ts"].notna().sum())


def check_choices(cursor: object) -> None:
    """The reads that pick a run's buttons and its look-ahead, over the last case's signals."""
    values = _read(cursor, "SELECT signal_value AS v FROM signal_events WHERE run_id = %s", (RUN,))[
        "v"
    ]
    (row,) = _read(cursor, queries.SIGNAL_SYMBOLS, (RUN,)).itertuples(index=False)
    assert (row.positive, row.negative) == ((values > 0).sum(), (values < 0).sum())
    none = _read(cursor, queries.SIGNAL_TRADES, (RUN, SYMBOL)).iloc[0]
    assert pd.isna(none["median_held"]) and not none["long"] and not none["short"]
    cursor.executemany(
        """
        INSERT INTO position_events (event_id, run_id, strategy_name, mode, timeframe, ts,
                                     account_id, currency, symbol, side, event_type, periods_held)
        VALUES (%s, %s, %s, 'backtest', 'H1', '2026-03-01', 'a', 'USD', %s, 'short', %s, %s)
        """,
        [
            (f"{RUN}-{n}", RUN, RUN, SYMBOL, event, held)
            for n, (event, held) in enumerate(
                [("open", None), ("reduce", 90), ("close", 3), ("close", 7), ("close", 80)]
            )
        ],
    )
    trades = _read(cursor, queries.SIGNAL_TRADES, (RUN, SYMBOL)).iloc[0]
    assert trades["median_held"] == 7 and trades["short"] and not trades["long"]


def main() -> None:
    connection = psycopg2.connect(os.environ["TIMESCALE_DSN"])
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET TIME ZONE 'UTC'")
            for seed, case in enumerate(CASES):
                print(f"{case.name}: {check(cursor, case, seed)} signals agree")
            check_choices(cursor)
    finally:
        connection.rollback()
        connection.close()


if __name__ == "__main__":
    main()
