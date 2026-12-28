"""A run's signal strength as rows: how ``librae.core.signal_strength`` results are stored and read.

``signal_strength`` has a row for each number of bars later, of the entry signals of each symbol
whose signals say how strong they are.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

import pandas as pd
import psycopg2.extras

from librae.core.signal_strength import StrengthAt
from librae.db.signal_effects import _read, _scalar

if TYPE_CHECKING:
    from psycopg2.extensions import cursor as PgCursor

_FIGURES = (
    "effective", "spread", "slope", "slope_error", "r2", "r2_error", "hit", "chance", "hit_error",
    "usual", "ends_error",
)  # fmt: skip
_BY_LEVEL = ("up_to", "change", "error")
_BY_PERIOD = ("count", "difference", "error", "separate")
_INSERT = """
    INSERT INTO signal_strength
        (run_id, symbol, bars_after, count, first_signal_at, last_signal_at,
         effective, spread, slope, slope_error, r2, r2_error, hit, chance, hit_error, usual,
         ends_error,
         gained_at, gained, level_up_to, level_change, level_error,
         period_unit, period_starts, period_count, period_difference, period_error,
         period_separate)
    VALUES %s
"""
_SELECT = """
    SELECT bars_after, count, first_signal_at, last_signal_at,
           effective, spread, slope, slope_error, r2, r2_error, hit, chance, hit_error, usual,
           ends_error,
           gained_at, gained, level_up_to, level_change, level_error,
           period_unit, period_starts, period_count, period_difference, period_error,
           period_separate
    FROM signal_strength
    WHERE run_id = %s AND symbol = %s
    ORDER BY bars_after
"""


def write_signal_strength(
    cur: PgCursor, run_id: str, strengths: Mapping[str, Mapping[int, StrengthAt]]
) -> int:
    """Store what is known of the strength of a run's signals, by symbol, in place of whatever was,
    on its owner's transaction. Returns the number of rows written."""
    cur.execute("DELETE FROM signal_strength WHERE run_id = %s", (run_id,))
    rows = [
        (run_id, symbol, later, *_row(found))
        for symbol, by_bars in strengths.items()
        for later, found in by_bars.items()
    ]
    psycopg2.extras.execute_values(cur, _INSERT, rows)
    return len(rows)


def load_signal_strength(
    run_id: str, symbol: str, read: Callable[[str, tuple], pd.DataFrame] | None = None
) -> dict[int, StrengthAt] | None:
    """What a backtest's stronger signals were measured to be followed by, by number of bars later.

    None where nothing is stored, for the reasons ``load_signal_effect`` gives, or because the
    signals do not say how strong they are. ``read`` is as there.
    """
    rows = (read or _read)(_SELECT, (run_id, symbol))
    found = rows.astype(object).to_dict("records")
    return {row["bars_after"]: _strength_at(row) for row in found} or None


def _row(found: StrengthAt) -> tuple:
    levels, periods = found.levels, found.periods
    return (
        found.count,
        *(None if ts is None else ts.to_pydatetime() for ts in (found.first, found.last)),
        *(_scalar(getattr(found, name)) for name in _FIGURES),
        list(found.gained.index.to_pydatetime()),
        found.gained.tolist(),
        levels["up_to"].tolist()[:-1],  # the last group has no end
        *(levels[name].tolist() for name in _BY_LEVEL[1:]),
        found.unit,
        list(periods.index.to_pydatetime()),
        periods["count"].astype(int).tolist(),
        *(periods[name].tolist() for name in _BY_PERIOD[1:]),
    )


def _strength_at(row: Mapping[str, Any]) -> StrengthAt:
    def times(values: object) -> pd.DatetimeIndex:
        return pd.DatetimeIndex(pd.to_datetime(values, utc=True))

    ends = (row["first_signal_at"], row["last_signal_at"])
    first, last = (None if pd.isna(ts) else times([ts])[0] for ts in ends)
    up_to = row["level_up_to"]
    levels = {name: row[f"level_{name}"] for name in _BY_LEVEL[1:]}
    if levels["change"]:
        up_to = [*up_to, float("nan")]
    return StrengthAt(
        count=int(row["count"]),
        first=first,
        last=last,
        **{name: float("nan" if row[name] is None else row[name]) for name in _FIGURES},
        gained=pd.Series(row["gained"], times(row["gained_at"]), dtype=float),
        levels=pd.DataFrame({"up_to": up_to, **levels}, dtype=float),
        unit=row["period_unit"],
        periods=pd.DataFrame(
            {name: row[f"period_{name}"] for name in _BY_PERIOD},
            index=times(row["period_starts"]),
            dtype=float,
        ),
    )
