"""Golden trade excursions shared by the library's tests, the console's and its SQL check."""

from __future__ import annotations

from typing import Any, NamedTuple

import pandas as pd
from librae.brokers.base import with_settled_available_at

_FLAT = (100.0, 100.0, 100.0, 100.0)


class Case(NamedTuple):
    """What a test is given, and its name. Not pytest's own, as the SQL check runs without it."""

    values: tuple
    id: str


def case(*values: Any, id: str) -> Case:
    return Case(values, id)


def as_parameters(cases: list[Case]) -> dict[str, list]:
    """``cases`` as ``pytest.mark.parametrize`` takes them."""
    return {"argvalues": [case.values for case in cases], "ids": [case.id for case in cases]}


# A long's entry and exit as (minutes after the first hourly bar's start, price), the bars as
# (open, high, low, close), and its MFE and MAE in percent. Backtest and sim stamp every fill with
# its bar's start; a broker stamps the moment of the fill.
TRADE_EXCURSION_CASES = [
    case(
        (0, 100.0), (0, 95.0), [(100, 120, 90, 110), _FLAT], 0.0, 5.0, id="stopped-in-the-entry-bar"
    ),
    case(
        (0, 100.0),
        (60, 95.0),
        [(100, 105, 99, 104), (115, 118, 94, 96), _FLAT],
        15.0,  # The stop's bar opened at 115; whether 118 came before the stop is unknown.
        5.0,
        id="exit-bar-opens-at-the-best-price",
    ),
    case(
        (0, 95.0),
        (120, 96.0),
        [(100, 101, 90, 92), (95, 96, 95, 96), (96, 97, 94, 95)],
        100 / 95,
        300 / 95,  # The limit's bar closed at 92.
        id="limit-inside-a-bar-that-closes-lower",
    ),
    case(
        (0, 100.0),
        (200, 100.0),
        [(100, 101, 99, 100), (100, 103, 97, 100), (100, 102, 98, 100), (100, 150, 60, 100)],
        3.0,
        3.0,
        id="broker-exit-inside-a-bar",
    ),
    case(
        (20, 100.0),
        (140, 101.0),
        [(100, 150, 60, 104), (104, 106, 98, 105), (107, 150, 60, 100)],
        7.0,
        2.0,
        id="broker-entry-and-exit-inside-bars",
    ),
    case((0, 95.0), (0, 105.0), [(100, 120, 90, 110)], 1000 / 95, 0.0, id="limits-in-one-bar"),
]


# Four-hour bars of two sessions, the day's from 08:45 to 13:45 and the night's from 15:00: the
# bar of 12:45 lasts an hour, and the next one starts within four hours of it. As the cases above.
SESSION_BARS = pd.DataFrame(
    {
        "ts": pd.to_datetime(
            [f"2026-11-10 {at}+08:00" for at in ("08:45", "12:45", "15:00", "19:00", "23:00")]
        ).tz_convert("UTC"),
        "open": [100.0, 100.0, 101.0, 100.0, 100.0],
        "high": [101.0, 104.0, 102.0, 101.0, 101.0],
        "low": [99.0, 80.0, 99.0, 99.0, 99.0],
        "close": [100.0, 90.0, 100.0, 100.0, 100.0],
    }
)
SESSION_CASES = [
    # The day's last bar had ended by the night's open, so all of it counts.
    case(("08:45", 100.0), ("15:00", 101.0), 4.0, 20.0, id="out-at-the-next-session"),
    # It had ended before the entry too, and nothing of it counts.
    case(("15:00", 101.0), ("19:00", 100.0), 100 / 101, 200 / 101, id="in-at-the-next-session"),
    case(("15:20", 101.0), ("19:10", 100.0), 0.0, 100 / 101, id="broker-fills-inside-both-bars"),
    case(("12:45", 100.0), ("19:00", 100.0), 4.0, 20.0, id="over-the-break"),
    case(("12:45", 100.0), ("13:30", 95.0), 0.0, 5.0, id="inside-the-short-bar"),
]


# As the cases above without the bar of 15:00: what is stored nearest a fill is not always the bar it
# fell in.
MISSING_BAR_CASES = [
    # The day's last bar had ended by the entry, so its close is of no use.
    case(("15:20", 101.0), ("19:00", 100.0), 0.0, 100 / 101, id="in-on-the-missing-bar"),
    # And by the exit, so all of it counts.
    case(("08:45", 100.0), ("15:20", 101.0), 4.0, 20.0, id="out-on-the-missing-bar"),
]
# Monthly bars, which are not of one length: an exit on the 31st of a month falls in its own bar.
MONTH_BARS = pd.DataFrame(
    {
        "ts": pd.to_datetime(["2026-12-01", "2027-01-01", "2027-02-01"], utc=True),
        "open": [100.0, 101.0, 100.0],
        "high": [103.0, 150.0, 150.0],
        "low": [98.0, 50.0, 50.0],
        "close": [101.0, 100.0, 100.0],
    }
)
MONTH_FILLS = [
    (pd.Timestamp("2026-12-01", tz="UTC"), "open", 1, 100),
    (pd.Timestamp("2027-01-31 12:00", tz="UTC"), "close", 1, 102),
]
MONTH_EXCURSION = (0.02, 0.03)


def session_time(clock: str) -> pd.Timestamp:
    """A case's time of the day ``SESSION_BARS`` start on."""
    return pd.Timestamp(f"2026-11-10 {clock}+08:00").tz_convert("UTC")


HOURS = [pd.Timestamp("2026-03-01", tz="UTC") + pd.Timedelta(hours=hour) for hour in range(5)]


def minute(hour: int, past: int) -> pd.Timestamp:
    """``past`` minutes into the bar of ``HOURS[hour]``."""
    return HOURS[hour] + pd.Timedelta(minutes=past)


# The fills of a long as (time, type, quantity, price), each bar's (open, high, low, close), and
# each exit's largest open loss and open profit in money with the entry value they are held
# against.
RESIZED_CASES = [
    case(
        [(HOURS[0], "open", 1, 100), (HOURS[1], "add", 1, 110), (HOURS[2], "close", 2, 115)],
        [(100, 112, 90, 110), (110, 120, 104, 115), (115, 200, 10, 115)],
        # One unit lost 10 before the second came at 110, and two at 105 on average gained 15 each.
        [(10, 30, 210)],
        id="added-to-a-winner",
    ),
    case(
        [(HOURS[0], "open", 1, 100), (HOURS[1], "add", 1, 90), (HOURS[2], "close", 2, 95)],
        [(100, 104, 88, 90), (90, 101, 80, 95), (95, 200, 10, 95)],
        [(30, 12, 190)],
        id="averaged-down",
    ),
    case(
        [(HOURS[0], "open", 2, 100), (HOURS[1], "reduce", 1, 110), (HOURS[2], "close", 1, 105)],
        [(100, 112, 90, 110), (110, 115, 80, 105), (105, 200, 10, 105)],
        # What the first exit realized is not the second's.
        [(10, 12, 100), (20, 15, 100)],
        id="reduced",
    ),
    case(
        [
            (HOURS[0], "open", 2, 100),
            (HOURS[1], "reduce", 1, 108),
            (HOURS[2], "add", 3, 120),
            (HOURS[3], "reduce", 2, 118),
            (HOURS[4], "close", 2, 116),
        ],
        [
            (100, 109, 90, 108),
            (108, 121, 60, 120),
            (120, 125, 110, 118),
            (118, 130, 84, 116),
            (116, 200, 10, 116),
        ],
        # A quarter of the four units at 115 was held before the add: half a unit of each exit's
        # two, which lost 40 a unit.
        [(10, 9, 100), (20, 20, 230), (62, 30, 230)],
        id="reduced-then-added-to",
    ),
    case(
        [
            (minute(0, 10), "open", 1, 100),
            (minute(0, 20), "add", 1, 104),
            (minute(0, 30), "reduce", 1, 103),
            (minute(1, 10), "close", 1, 101),
        ],
        [(100, 200, 10, 106), (99, 200, 10, 101)],
        # Of the first bar only the fills are known until the last, then its close, and of the
        # second its open.
        [(0, 2, 102), (3, 4, 102)],
        id="several-fills-inside-a-bar",
    ),
    case(
        [(HOURS[0], "open", 1, 100), (HOURS[0], "add", 1, 96), (HOURS[1], "close", 2, 97)],
        [(100, 200, 10, 95), (97, 200, 10, 97)],
        # A limit reached inside the bar that opened the position, stamped with its start.
        [(6, 0, 196)],
        id="opened-and-added-to-in-one-bar",
    ),
]


def trade_excursion_bars(rows: list[tuple[float, float, float, float]]) -> pd.DataFrame:
    """Hourly bars of ``rows`` from the start the cases count minutes from."""
    index = pd.date_range("2026-01-01", periods=len(rows), freq="h", tz="UTC")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=index, dtype=float)


def stored(bars: pd.DataFrame, timeframe: str, calendar_id: str = "24/7") -> pd.DataFrame:
    """``bars`` as a run stores them, with the time each could first be read."""
    timed = bars if "ts" in bars else bars.rename_axis("ts").reset_index()
    return with_settled_available_at(timed, timeframe, calendar_id)


def position_events(fills: list[tuple], side: str = "long", symbol: str = "A") -> pd.DataFrame:
    """The events of one position from its ``fills``: a time, type, quantity, price and, where
    it is not ``r``, the run."""
    rows, held, average = [], 0.0, 0.0
    for at, event_type, quantity, price, *run_id in fills:
        entry = event_type in ("open", "add")
        if entry:
            average = (held * average + quantity * price) / (held + quantity)
        held += quantity if entry else -quantity
        rows.append(
            {
                "ts": at,
                "run_id": run_id[0] if run_id else "r",
                "symbol": symbol,
                "side": side,
                "event_type": event_type,
                "fill_quantity": float(quantity),
                "remaining_quantity": held,
                "price": float(price),
                "entry_price": average,
                "entry_at": fills[0][0],
                "notional": float(quantity * price),
                "realized_pnl": 0.0,
                "commission": 0.0,
                "slippage": 0.0,
                "tax": 0.0,
                "entry_commission": 0.0,
                "entry_slippage": 0.0,
                "entry_tax": 0.0,
                "group_id": None,
                "periods_held": 1,
                "reason": "",
                "contract": None,
            }
        )
    return pd.DataFrame(rows)
