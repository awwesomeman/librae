"""The calendar periods to compare averages by, picked by how many observations each has."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class Periods:
    """Calendar periods, oldest first: their ``labels``, and the ``edges`` between them, from when
    the first starts to when the last ends."""

    unit: str
    edges: pd.DatetimeIndex
    labels: list[str]

    def of(self, ts: object) -> np.ndarray:
        """Which period each time is in."""
        return self.edges[1:-1].searchsorted(pd.DatetimeIndex(ts), side="right")


# Months or quarters past this many are not used. Librae's own choice, not a convention: a year
# of months or three of quarters, which a table shows without being read as a long list.
MOST_PERIODS = 12
# How many of the periods with observations must have enough. Librae's own choice too: with
# fewer than half, most of what a table by period says is that there is too little to say.
ENOUGH_PERIODS = 0.5


def calendar_periods(
    first: pd.Timestamp,
    last: pd.Timestamp,
    zone: str,
    count: Callable[[Periods], np.ndarray],
    fewest: float,
) -> Periods:
    """The periods to compare averages by, for observations made between ``first`` and ``last``.

    The shortest of months, quarters and years, in the time zone ``zone``, in which at least
    ``ENOUGH_PERIODS`` of those with any observation, and two or more, have ``fewest`` of them,
    and which are at most ``MOST_PERIODS``; there may be any number of years. Where not even years
    do, all is one stretch without a ``unit`` or ``labels``.

    ``count`` tells how many observations each of some periods has.
    """
    for unit, freq, label in (
        ("month", "M", "%Y-%m"),
        ("quarter", "Q", "%Y Q%q"),
        ("year", "Y", "%Y"),
    ):
        periods = _calendar(first, last, zone, unit, freq, label)
        if unit != "year" and len(periods.labels) > MOST_PERIODS:
            continue
        counts = count(periods)
        if (counts >= fewest).sum() >= max(2, ENOUGH_PERIODS * (counts > 0).sum()):
            return periods
    months = _calendar(first, last, zone, "month", "M", "%Y-%m")
    return Periods("", months.edges[[0, -1]], [])


def _calendar(
    first: pd.Timestamp, last: pd.Timestamp, zone: str, unit: str, freq: str, label: str
) -> Periods:
    start, end = (ts.tz_convert(zone).tz_localize(None) for ts in (first, last))
    periods = pd.period_range(start, end, freq=freq)
    edges = pd.period_range(periods[0], periods[-1] + 1).start_time
    first_of_two = np.ones(len(edges), dtype=bool)  # where summer time ends at midnight
    edges = edges.tz_localize(zone, ambiguous=first_of_two, nonexistent="shift_forward")
    return Periods(unit, edges.tz_convert("UTC"), list(periods.strftime(label)))
