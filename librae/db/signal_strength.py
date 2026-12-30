"""A run's signal strength as rows: how ``librae.core.signal_strength`` results are stored and read.

``signal_strength`` has a row for each number of bars later, of each symbol's signals of a type and
side that say how strong they are.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

import pandas as pd
import psycopg2.extras

from librae.core.signal_strength import StrengthAt
from librae.db.signal_effects import Signals, _read, _scalar

if TYPE_CHECKING:
    from psycopg2.extensions import cursor as PgCursor

_FIGURES = (
    "effective", "spread", "slope", "slope_error", "r2", "r2_error",
    "usual", "usual_range", "ends_error", "ends_range_error",
)  # fmt: skip
_RANGES = ("range", "range_error")
_BY_LEVEL = ("change", "error", *_RANGES)
_INSERT = """
    INSERT INTO signal_strength
        (run_id, symbol, signal_type, side, bars_after,
         count, first_signal_at, last_signal_at,
         effective, spread, slope, slope_error, r2, r2_error,
         usual, usual_range, ends_error, ends_range_error,
         gained_at, gained, level_up_to, level_change, level_error, level_range, level_range_error)
    VALUES %s
"""
_SELECT = """
    SELECT bars_after, count, first_signal_at, last_signal_at,
           effective, spread, slope, slope_error, r2, r2_error,
           usual, usual_range, ends_error, ends_range_error,
           gained_at, gained, level_up_to, level_change, level_error, level_range, level_range_error
    FROM signal_strength
    WHERE run_id = %s AND symbol = %s AND signal_type = %s AND side = %s
    ORDER BY bars_after
"""


def write_signal_strength(
    cur: PgCursor, run_id: str, strengths: Mapping[Signals, Mapping[int, StrengthAt]]
) -> int:
    """Store what is known of the strength of a run's signals in place of whatever was, on its
    owner's transaction. Returns the number of rows written."""
    cur.execute("DELETE FROM signal_strength WHERE run_id = %s", (run_id,))
    rows = [
        (run_id, *signals, later, *_row(found))
        for signals, by_bars in strengths.items()
        for later, found in by_bars.items()
    ]
    psycopg2.extras.execute_values(cur, _INSERT, rows)
    return len(rows)


def load_signal_strength(
    run_id: str,
    symbol: str,
    signal_type: str,
    side: int,
    read: Callable[[str, tuple], pd.DataFrame] | None = None,
) -> dict[int, StrengthAt] | None:
    """What a backtest's stronger signals were measured to be followed by, by number of bars later,
    of one type and ``side``.

    None where nothing is stored, for the reasons ``load_signal_effect`` gives, or because the
    signals do not say how strong they are. ``read`` is as there.
    """
    rows = (read or _read)(_SELECT, (run_id, symbol, signal_type, side))
    found = rows.astype(object).to_dict("records")
    return {row["bars_after"]: _strength_at(row) for row in found} or None


def _row(found: StrengthAt) -> tuple:
    levels = found.levels
    # How far price ranged is left out where it was not measured.
    ranges = (None if (each := levels[name]).isna().all() else each.tolist() for name in _RANGES)
    return (
        found.count,
        *(None if ts is None else ts.to_pydatetime() for ts in (found.first, found.last)),
        *(_scalar(getattr(found, name)) for name in _FIGURES),
        list(found.gained.index.to_pydatetime()),
        found.gained.tolist(),
        levels["up_to"].tolist()[:-1],  # the last group has no end
        *(levels[name].tolist() for name in ("change", "error")),
        *ranges,
    )


def _strength_at(row: Mapping[str, Any]) -> StrengthAt:
    def times(values: object) -> pd.DatetimeIndex:
        return pd.DatetimeIndex(pd.to_datetime(values, utc=True))

    ends = (row["first_signal_at"], row["last_signal_at"])
    first, last = (None if pd.isna(ts) else times([ts])[0] for ts in ends)
    up_to = row["level_up_to"]
    levels = {name: row[f"level_{name}"] for name in _BY_LEVEL}
    if levels["change"]:
        up_to = [*up_to, float("nan")]
    return StrengthAt(
        count=int(row["count"]),
        first=first,
        last=last,
        **{name: float("nan" if row[name] is None else row[name]) for name in _FIGURES},
        gained=pd.Series(row["gained"], times(row["gained_at"]), dtype=float),
        levels=pd.DataFrame({"up_to": up_to, **levels}, dtype=float),
    )
