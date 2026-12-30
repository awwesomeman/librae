"""A run's signal effects as rows: how ``librae.core.signal_effect`` results are stored and read.

``signal_effects`` has a row per number of bars later and ``signal_effect_details`` a row for each
of those with an ``EffectAt``, for each symbol, type and sign of signals a backtest recorded.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

import pandas as pd
import psycopg2.extras

from librae.core.signal_effect import EffectAt, SignalEffect
from librae.db import get_conn

if TYPE_CHECKING:
    from psycopg2.extensions import cursor as PgCursor

# The symbol, the signal type, and the sign its signals have: 0 for all of them, as
# ``signal_sides`` gives it.
type Signals = tuple[str, str, int]

_BY_QUARTER = ("count", "total", "squares", "bar", "places")
_INSERT_EFFECTS = """
    INSERT INTO signal_effects
        (run_id, symbol, signal_type, side, bars_after,
         count, change, rises, mfe, mae, edge, change_error, rises_error, edge_error,
         effective, all_count, all_change, all_rises, all_mfe, all_mae, all_edge)
    VALUES %s
"""
_INSERT_DETAILS = """
    INSERT INTO signal_effect_details
        (run_id, symbol, signal_type, side, bars_after,
         first_signal_at, last_signal_at, crosses, ended, median, all_median, middle,
         range_low, range_high, range_signals, range_usual, range_beyond,
         early, quarter_starts, quarter_count, quarter_total, quarter_squares, quarter_bar,
         quarter_places)
    VALUES %s
"""
# In one statement, so that both are of the same measurement when the run is saved again.
_SELECT = """
    SELECT bars_after, count, change, rises, mfe, mae, edge, change_error, rises_error, edge_error,
           effective, all_count, all_change, all_rises, all_mfe, all_mae, all_edge,
           first_signal_at, last_signal_at, crosses, ended, median, all_median, middle,
           range_low, range_high, range_signals, range_usual, range_beyond,
           early, quarter_starts, quarter_count, quarter_total, quarter_squares, quarter_bar,
           quarter_places
    FROM signal_effects
    LEFT JOIN signal_effect_details USING (run_id, symbol, signal_type, side, bars_after)
    WHERE run_id = %s AND symbol = %s AND signal_type = %s AND side = %s
    ORDER BY bars_after
"""


def write_signal_effects(
    cur: PgCursor, run_id: str, effects: Mapping[Signals, SignalEffect]
) -> int:
    """Store what is known of a run's signals in place of whatever was, on its owner's transaction.

    Returns the number of ``signal_effects`` rows written.
    """
    cur.execute("DELETE FROM signal_effects WHERE run_id = %s", (run_id,))
    rows = [
        (run_id, *signals, int(later), *map(_scalar, row))
        for signals, effect in effects.items()
        for later, *row in effect.by_bars.itertuples()
    ]
    psycopg2.extras.execute_values(cur, _INSERT_EFFECTS, rows, page_size=1000)
    # A row can hold an entry per quarter of an hour of the run, so each is made and sent alone.
    details = (
        (run_id, *signals, later, *_detail(found))
        for signals, effect in effects.items()
        for later, found in effect.at.items()
    )
    psycopg2.extras.execute_values(cur, _INSERT_DETAILS, details, page_size=1)
    return len(rows)


def load_signal_effect(
    run_id: str,
    symbol: str,
    signal_type: str,
    side: int,
    read: Callable[[str, tuple], pd.DataFrame] | None = None,
) -> SignalEffect | None:
    """What a backtest's signals of one type and ``side`` were measured to be followed by.

    None where nothing is stored: the run was saved without its bars, before such results were, or
    is not a backtest, or they could not be measured or told apart, or are not yet. That says
    nothing of the signals, unlike a stored ``count`` of 0. ``read`` runs a SELECT where the caller
    has a connection of its own; one that remembers its answers must ask again after an empty one,
    which the end of a measurement changes.
    """
    which = (run_id, symbol, signal_type, side)
    read = read or _read
    rows = read(_SELECT, which)
    if rows.empty:
        return None
    by_bars = rows.set_index("bars_after").rename_axis(None).loc[:, :"all_edge"]
    counts = [column for column in by_bars if column.endswith("count")]
    by_bars = by_bars.astype(float).astype(dict.fromkeys(counts, int))
    details = rows[rows["crosses"].notna()].to_dict("records")
    return SignalEffect(by_bars, {row["bars_after"]: _effect_at(row) for row in details})


def _read(sql: str, params: tuple) -> pd.DataFrame:
    with get_conn() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return pd.DataFrame(cur.fetchall(), columns=[column.name for column in cur.description])


def _scalar(value: Any) -> Any:
    """A number as a row holds it, one that is not known as NULL."""
    value = value.item() if hasattr(value, "item") else value
    return None if value != value else value


def _detail(found: EffectAt) -> tuple:
    shares, quarters = found.shares, found.over_time
    return (
        *(None if ts is None else ts.to_pydatetime() for ts in (found.first, found.last)),
        found.crosses,
        found.ended,
        *map(_scalar, (found.median, found.all_median, found.middle)),
        *(shares[name].tolist() for name in ("low", "high", "signals", "usual", "beyond")),
        found.early,
        list(quarters.index.to_pydatetime()),
        *(quarters[name].tolist() for name in _BY_QUARTER),
    )


def _effect_at(row: Mapping[str, Any]) -> EffectAt:
    def times(values: object) -> pd.DatetimeIndex:
        return pd.DatetimeIndex(pd.to_datetime(values, utc=True))

    def known(name: str) -> float:
        return float("nan") if row[name] is None else float(row[name])

    ends = (row["first_signal_at"], row["last_signal_at"])
    first, last = (None if pd.isna(ts) else times([ts])[0] for ts in ends)
    names = ("low", "high", "signals", "usual", "beyond")
    return EffectAt(
        first=first,
        last=last,
        crosses=int(row["crosses"]),
        ended=int(row["ended"]),
        median=known("median"),
        all_median=known("all_median"),
        middle=known("middle"),
        shares=pd.DataFrame({name: row[f"range_{name}"] for name in names}),
        early=int(row["early"]),
        over_time=pd.DataFrame(
            {name: row[f"quarter_{name}"] for name in _BY_QUARTER},
            index=times(row["quarter_starts"]),
        ),
    )
