"""Trading-session labels and session-aligned OHLCV resampling.

Bar timestamps remain UTC-aware bar-start instants.  A calendar maps those
instants to per-instrument session labels; a timezone or ``timestamp.date()``
cannot do that for markets whose trading day begins on a prior calendar day.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, time, timedelta
from functools import cache
from math import ceil
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
from pandas.tseries.holiday import (
    GoodFriday,
    Holiday,
    USColumbusDay,
    USLaborDay,
    USMartinLutherKingJr,
    USMemorialDay,
    USPresidentsDay,
    USThanksgivingDay,
    nearest_workday,
    sunday_to_monday,
)

if TYPE_CHECKING:
    from exchange_calendars import ExchangeCalendar

    from librae.core.run_config import DecideAt

logger = logging.getLogger(__name__)

_DAY_SECONDS = 24 * 60 * 60

ALWAYS_OPEN_CALENDAR = "24/7"
TAIFEX_INDEX_CALENDAR = "XTAIFEX"
TAIFEX_LATE_OPEN_CALENDAR = "XTAIFEX_1725"
_TAIFEX_CALENDARS = frozenset({TAIFEX_INDEX_CALENDAR, TAIFEX_LATE_OPEN_CALENDAR})
SIFMA_US_CALENDAR = "SIFMA_US"
# Calendars whose segments already span the whole trading day: librae writes
# the TAIFEX night and day segments itself (see _session_segments), and 24/7
# has no outside to extend into.
_FULL_DAY_CALENDARS = _TAIFEX_CALENDARS | {ALWAYS_OPEN_CALENDAR}
_TAIPEI = "Asia/Taipei"
# Daily returns in a year, the factor a daily Sharpe ratio is annualized by (times its square
# root): an exchange calendar's conventional 252 trading days, or every day of the year for a
# market that never closes.
EXCHANGE_TRADING_DAYS_PER_YEAR = 252
ALWAYS_OPEN_DAYS_PER_YEAR = 365

# First date a calendar is built from, or its bound_min if that is later;
# _CALENDAR_STARTS holds the calendars built from another date, and SIFMA_US
# has its own start, _SIFMA_US_START.
# Without a start exchange_calendars builds only the last 20 years, counted
# from the day the process starts, so a bar older than that reads as out of
# session and the cutoff moves daily. A calendar moves into _CALENDAR_STARTS
# once its earlier sessions are checked against a record of the days traded.
_CALENDAR_START = pd.Timestamp("2000-01-01")
_CALENDAR_STARTS = {
    # The sessions are the days of the CRSP daily market return
    # (https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/data_library.html,
    # daily Fama/French factors). Not earlier: before 1970 exchange_calendars
    # has the NYSE trading on holidays such as New Year's Day.
    "XNYS": pd.Timestamp("1970-01-01"),
}


def _timestamp(value: object) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    if timestamp.tz is None:
        raise ValueError("bar timestamps must be timezone-aware")
    return timestamp.tz_convert("UTC")


@cache
def _exchange_calendar(calendar_id: str) -> ExchangeCalendar:
    try:
        import exchange_calendars as xcals
    except ImportError as exc:  # pragma: no cover - package dependency contract
        raise RuntimeError(
            "Trading calendars require the 'calendars' extra: pip install 'librae[calendars]'"
        ) from exc

    if calendar_id == SIFMA_US_CALENDAR:
        return _sifma_us_calendar()
    exchange_id = "XTAI" if calendar_id in _TAIFEX_CALENDARS else calendar_id
    if exchange_id == "XTAI":
        return _xtai_calendar()
    start = _CALENDAR_STARTS.get(exchange_id, _CALENDAR_START)
    try:
        return xcals.get_calendar(exchange_id, start=start)
    except InvalidCalendarName as exc:
        raise ValueError(f"unknown calendar_id={calendar_id!r}") from exc
    except ValueError:
        # The only way to learn a calendar's bound_min through the public API.
        earliest = type(xcals.get_calendar(exchange_id)).bound_min()
        if earliest is None or earliest <= start:
            raise
        return xcals.get_calendar(exchange_id, start=earliest)


@dataclass(frozen=True)
class _Override:
    """A day on which a calendar departs from the rules it is built on
    (``exchange_calendars``' for XTAI): ``closed`` has no session, ``opened``
    is a session, a weekend day included."""

    day: date
    kind: Literal["closed", "opened"]
    sources: tuple[str, ...]


def _row(day: str, kind: Literal["closed", "opened"], *sources: str) -> _Override:
    return _Override(date.fromisoformat(day), kind, sources)


def _recorded(day: str, kind: Literal["closed", "opened"]) -> _Override:
    """A row whose source is TWSE's daily market record for the day's month,
    which lists every day it traded. TAIFEX's daily futures record
    (https://www.taifex.com.tw/cht/3/futDataDown, TX, one month per query)
    lists the same days."""
    month = day[:7].replace("-", "")
    record = f"https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?date={month}01&response=json"
    return _row(day, kind, record)


# Every day on which XTAI departs from exchange_calendars; the TAIFEX calendars
# trade XTAI's sessions, so they take these too. A row cites the exchange's
# announcement, or the daily record that shows the day traded or not, and
# leaves once an exchange_calendars release has it: a test fails then.
#
# The Saturdays are the alternate Saturdays TWSE traded until 2001, then
# Saturdays made workdays to bridge a holiday. Each trades the hours in
# _SESSION_HOURS: until 2001 TWSE and TAIFEX kept Saturday to their weekday
# hours, and from 2004-10-15, the earliest TWSE serves, its minute index shows
# a bridging Saturday trading the regular 09:00-13:30
# (https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_INDEX?date=20100206&response=json).
_XTAI_OVERRIDES = (
    _recorded("2000-01-03", "closed"),
    _recorded("2000-01-15", "opened"),
    _recorded("2000-01-29", "opened"),
    _recorded("2000-02-02", "closed"),
    _recorded("2000-02-09", "opened"),
    _recorded("2000-02-19", "opened"),
    _recorded("2000-03-04", "opened"),
    _recorded("2000-04-01", "opened"),
    _recorded("2000-04-03", "closed"),
    _recorded("2000-04-08", "opened"),
    _recorded("2000-04-15", "opened"),
    _recorded("2000-04-29", "opened"),
    _recorded("2000-05-06", "opened"),
    _recorded("2000-05-20", "opened"),
    _recorded("2000-06-03", "opened"),
    _recorded("2000-06-17", "opened"),
    _recorded("2000-07-15", "opened"),
    _recorded("2000-07-29", "opened"),
    _recorded("2000-08-05", "opened"),
    _recorded("2000-08-19", "opened"),
    _recorded("2000-08-23", "closed"),
    _recorded("2000-09-02", "opened"),
    _recorded("2000-09-16", "opened"),
    _recorded("2000-09-30", "opened"),
    _recorded("2000-10-07", "opened"),
    _recorded("2000-10-21", "opened"),
    _recorded("2000-11-04", "opened"),
    _recorded("2000-11-18", "opened"),
    _recorded("2000-12-02", "opened"),
    _recorded("2000-12-16", "opened"),
    _recorded("2000-12-25", "closed"),
    _recorded("2000-12-30", "opened"),
    _recorded("2001-01-19", "closed"),
    _recorded("2001-07-30", "closed"),
    _recorded("2001-09-12", "closed"),
    _recorded("2001-09-17", "closed"),
    _recorded("2001-09-18", "closed"),
    _recorded("2005-05-02", "closed"),
    _recorded("2006-10-14", "opened"),
    _recorded("2007-03-03", "opened"),
    _recorded("2007-04-14", "opened"),
    _recorded("2007-06-23", "opened"),
    _recorded("2007-09-29", "opened"),
    _recorded("2009-01-10", "opened"),
    _recorded("2009-01-17", "opened"),
    _recorded("2009-06-06", "opened"),
    _recorded("2010-02-06", "opened"),
    _recorded("2011-05-02", "closed"),
    _recorded("2012-02-04", "opened"),
    _recorded("2012-03-03", "opened"),
    _recorded("2012-12-22", "opened"),
    _recorded("2013-02-23", "opened"),
    _recorded("2013-09-14", "opened"),
    _recorded("2014-12-27", "opened"),
    _recorded("2016-01-30", "opened"),
    _recorded("2016-06-04", "opened"),
    _recorded("2016-09-10", "opened"),
    _recorded("2017-02-18", "opened"),
    _recorded("2017-06-03", "opened"),
    _recorded("2017-09-30", "opened"),
    _recorded("2018-03-31", "opened"),
    _recorded("2018-12-22", "opened"),
    _row(
        "2022-02-04",
        "closed",
        "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20220101&response=json",
    ),
    _row(
        "2023-01-18",
        "closed",
        "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20230101&response=json",
    ),
    _row(
        "2024-10-31",
        "closed",
        "https://www.twse.com.tw/staticFiles/news/news/tsecnews/8a8216d69236c2e30192dd5179bc0327.pdf",
        "https://www.taifex.com.tw/cht/11/newsDetail?newsType=1&idx=15446",
    ),
    _row(
        "2026-07-10",
        "closed",
        "https://www.twse.com.tw/staticFiles/news/news/tsecnews/8a8216d69ef76943019f46cb86ae0110.pdf",
        "https://www.taifex.com.tw/cht/11/newsDetail?newsType=1&idx=17137",
    ),
    _row(
        "2026-10-23",
        "closed",
        "https://www.twse.com.tw/staticFiles/news/news/tsecnews/8a8216d6a0fa351b01a1638507940202.pdf",
        "https://www.taifex.com.tw/cht/11/newsDetail?newsType=1&idx=17441",
    ),
    _row(
        "2027-02-02",
        "closed",
        "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20270101&response=json",
    ),
    _row(
        "2027-02-03",
        "closed",
        "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20270101&response=json",
    ),
    _row(
        "2027-04-06",
        "closed",
        "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20270101&response=json",
    ),
    _row(
        "2027-12-24",
        "closed",
        "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?date=20270101&response=json",
    ),
)


# Evenings on which TAIFEX cancelled the night its hours row has (a typhoon
# warning) while the session it belongs to still traded; that session keeps
# its day segment only. The key is the date the night would have opened on,
# the trading day before that session. A row cites the exchange's
# announcement, and TAIFEX's per-date list of sessions
# (https://www.taifex.com.tw/cht/3/getFutTradingSessionList.do?queryDate=YYYY/MM/DD,
# dated by the trading day) has no after-hours entry, COMMODITY_MARKET_CODE 1,
# for that session. A night lost together with its day is no session at all,
# and a traded Saturday's own night is covered by the night weekdays.
_CANCELLED_NIGHTS: dict[date, tuple[str, ...]] = {
    date(2018, 7, 10): ("https://www.taifex.com.tw/cht/11/newsDetail?newsType=1&idx=8805",),
}


@dataclass(frozen=True)
class _Hours:
    """A calendar's segment hours, local time, from ``start`` (None: from
    before its first session) until its next row.

    ``night`` opens on the trading day before the session it belongs to and
    closes the next calendar day; None when there is no night segment. It
    opens only on a trading day whose weekday (Monday 0) is in
    ``night_weekdays``. Each segment keeps the hours in force on the day it
    opens.
    """

    start: date | None
    day: tuple[time, time]
    night: tuple[time, time] | None
    sources: tuple[str, ...]
    night_weekdays: frozenset[int] = frozenset()

    def __post_init__(self) -> None:
        if (self.night is None) == bool(self.night_weekdays):
            raise ValueError(
                "_Hours: night and night_weekdays go together: a night with no "
                "weekdays never opens, weekdays with no night mean nothing "
                f"(night={self.night}, night_weekdays={set(self.night_weekdays)})"
            )


_TWSE_HOURS_HISTORY = "https://www.twse.com.tw/staticFiles/product/publication/twse60/html/178/"
_TWSE_2001_HOURS = "https://www.twse.com.tw/en/about/company/history.html"
_TAIFEX_HOURS_HISTORY = "https://www.taifex.com.tw/cht/4/historyOfTrading"
# Launch notice for 2017-05-15 and the launch page: index products closing
# 13:45 open the night at 15:00, products closing 16:15 at 17:25, both to 05:00.
_TAIFEX_NIGHT_LAUNCH = (
    "https://www.taifex.com.tw/chinese/event/afterhourstrading/"
    "1060418_%E7%9B%A4%E5%BE%8C%E4%B8%8A%E7%B7%9A%E6%97%A5%E6%9C%9F%E5%85%AC%E5%91%8A.pdf",
    "https://www.taifex.com.tw/chinese/event/afterhourstrading/index.asp",
)
# TAIFEX's daily futures report, queried by the session a night counts toward:
# the TX report of each Monday after a bridging Saturday shows no after-hours
# volume, so no night opened on a traded Saturday, while the night before it
# traded and counts toward the Saturday.
_TAIFEX_DAILY_REPORT = "https://www.taifex.com.tw/cht/3/futDailyMarketReport"


def _taifex_hours(night_open: time) -> tuple[_Hours, ...]:
    return (
        # Monday to Saturday, the stock market's 09:00-12:00 plus 15 minutes.
        _Hours(None, (time(9, 0), time(12, 15)), None, (_TAIFEX_HOURS_HISTORY,)),
        _Hours(date(2001, 1, 2), (time(8, 45), time(13, 45)), None, (_TAIFEX_HOURS_HISTORY,)),
        _Hours(
            date(2017, 5, 15),
            (time(8, 45), time(13, 45)),
            (night_open, time(5, 0)),
            (_TAIFEX_HOURS_HISTORY, *_TAIFEX_NIGHT_LAUNCH, _TAIFEX_DAILY_REPORT),
            night_weekdays=frozenset(range(5)),
        ),
    )


# Hours of the calendars whose hours librae defines; other calendars take
# exchange_calendars' own effective-dated hours. A row cites the exchange's
# record of the change. XTAIFEX_1725's night opens when TAIFEX first opened
# one at 17:25; a product that joined the night session later is not told
# apart, since a calendar carries no product.
_SESSION_HOURS: dict[str, tuple[_Hours, ...]] = {
    # Saturdays traded to 12:00 from 1998-04-04, as weekdays did.
    "XTAI": (
        _Hours(None, (time(9, 0), time(12, 0)), None, (_TWSE_HOURS_HISTORY,)),
        _Hours(
            date(2001, 1, 2),
            (time(9, 0), time(13, 30)),
            None,
            (_TWSE_HOURS_HISTORY, _TWSE_2001_HOURS),
        ),
    ),
    TAIFEX_INDEX_CALENDAR: _taifex_hours(time(15, 0)),
    TAIFEX_LATE_OPEN_CALENDAR: _taifex_hours(time(17, 25)),
}


def _hours_positions(calendar_id: str, days: pd.DatetimeIndex) -> np.ndarray:
    """Position in ``_SESSION_HOURS[calendar_id]`` of the row in force on each day."""
    starts = pd.DatetimeIndex([row.start for row in _SESSION_HOURS[calendar_id][1:]])
    return np.searchsorted(starts, days, side="right")


def _hours(calendar_id: str, day: date) -> _Hours:
    rows = _SESSION_HOURS[calendar_id]
    return rows[int(_hours_positions(calendar_id, pd.DatetimeIndex([day]))[0])]


def _night_opening(row: _Hours, day: date) -> tuple[time, time] | None:
    """Hours of the night segment that opens on trading day ``day``, if any."""
    if day in _CANCELLED_NIGHTS:
        return None
    return row.night if day.weekday() in row.night_weekdays else None


@cache
def _xtai_calendar() -> ExchangeCalendar:
    """One instance shared by XTAI and the TAIFEX calendars, which use its sessions."""
    from exchange_calendars.exchange_calendar_xtai import XTAIExchangeCalendar

    closed = [pd.Timestamp(row.day) for row in _XTAI_OVERRIDES if row.kind == "closed"]
    opened = {pd.Timestamp(row.day) for row in _XTAI_OVERRIDES if row.kind == "opened"}
    # A day of the week with an opened weekend row trades every week, and
    # each such day without a row is an ad-hoc holiday. exchange_calendars' special
    # weekmasks give the same sessions at several times the build cost.
    weekend = {day.weekday() for day in opened if day.weekday() >= 5}
    weekmask = "".join("1" if day < 5 or day in weekend else "0" for day in range(7))
    hours = _SESSION_HOURS["XTAI"]
    starts = [None if row.start is None else pd.Timestamp(row.start) for row in hours]

    class _XTAI(XTAIExchangeCalendar):
        open_times = tuple((start, row.day[0]) for start, row in zip(starts, hours, strict=True))
        close_times = tuple((start, row.day[1]) for start, row in zip(starts, hours, strict=True))

        @property
        def weekmask(self) -> str:
            return weekmask

        @property
        def adhoc_holidays(self) -> list[pd.Timestamp]:
            idle = [
                day
                for day in pd.date_range(_CALENDAR_START, self.default_end())
                if day.weekday() in weekend and day not in opened
            ]
            kept = [day for day in super().adhoc_holidays if day not in opened]
            return [*kept, *closed, *idle]

    return _XTAI(start=_CALENDAR_START)


# The US bond market's trading days: the days SIFMA (before 2006, The Bond
# Market Association) did not recommend a full close. A recommended early
# close is a session, closing at the regular hour; this calendar answers which
# days traded, not when trading stopped.
#
# The federal holidays SIFMA recommends a full close on, each observed as SIFMA
# lists it in its historical table (_SIFMA_HISTORY) and archive
# (_SIFMA_ARCHIVE): New Year's Day and Veterans Day move from a Sunday to the
# Monday and have no close when they fall on a Saturday; Independence Day and
# Christmas move to the nearest weekday. Juneteenth closes from 2022, per
# SIFMA's revised 2022 recommendations
# (https://www.sifma.org/news/press-releases/sifma-revises-2022-fixed-income-market-close-recommendations-in-the-u-s-to-include-full-close-for-juneteenth-national-independence-day);
# a Saturday Juneteenth moving to the Friday is unverified, as none has fallen yet.
_SIFMA_US_RULES = (
    Holiday("New Year's Day", month=1, day=1, observance=sunday_to_monday),
    USMartinLutherKingJr,
    USPresidentsDay,
    GoodFriday,
    USMemorialDay,
    Holiday("Juneteenth", month=6, day=19, start_date="2022-01-01", observance=nearest_workday),
    Holiday("Independence Day", month=7, day=4, observance=nearest_workday),
    USLaborDay,
    USColumbusDay,
    Holiday("Veterans Day", month=11, day=11, observance=sunday_to_monday),
    USThanksgivingDay,
    Holiday("Christmas", month=12, day=25, observance=nearest_workday),
)
# First day of SIFMA_US: the rules and overrides are checked from here on.
_SIFMA_US_START = pd.Timestamp("1997-01-01")
_SIFMA_HISTORY = (
    "https://www.sifma.org/wp-content/uploads/2017/08/"
    "Misc-US-Historical-Holiday-Market-Recommendations-SIFMA.pdf"
)
_SIFMA_ARCHIVE = "https://www.sifma.org/resources/guides-playbooks/us-holiday-archive"

# Every day on which the US bond market departs from _SIFMA_US_RULES. A row
# cites the recommendation, or a record of it where none was found.
#
# The opened Good Fridays are the ones on which the employment report was
# published; SIFMA then recommends an early close instead
# (https://www.sifma.org/wp-content/uploads/2018/01/SIFMA-Policy-on-Unscheduled-Changes-in-Trading-Hours-April-2019.pdf).
# A national day of mourning with an early close, such as 2007-01-02 and
# 2025-01-09, needs no row: no rule closes it.
_SIFMA_US_OVERRIDES = (
    # Trading stopped that morning; no recommendation for the day was found.
    _row(
        "2001-09-11",
        "closed",
        "https://www.institutionalinvestor.com/article/2btfm6nn69in5iznrsxkw/home/startingover",
    ),
    _row(
        "2001-09-12",
        "closed",
        "https://www.emta.org/media/k30hlfnq/fd6ed6ea-6fc2-4d8e-9e8e-ea69f71dc58b.pdf",
        "https://home.treasury.gov/news/press-releases/po627",
    ),
    _row("2004-06-11", "closed", "https://www.isda.org/a/7ViDE/statementfinaljune112004.pdf"),
    _row("2012-10-30", "closed", _SIFMA_HISTORY),
    _row("2018-12-05", "closed", _SIFMA_HISTORY),
    _row("1999-04-02", "opened", _SIFMA_HISTORY),
    _row("2007-04-06", "opened", _SIFMA_HISTORY),
    _row("2010-04-02", "opened", _SIFMA_HISTORY),
    _row("2012-04-06", "opened", _SIFMA_HISTORY),
    # _SIFMA_HISTORY lists a full close; the confirming release and the archive
    # list the early close, and H.15 has a Treasury yield for the day.
    _row(
        "2015-04-03",
        "opened",
        "https://www.sifma.org/news/press-releases/sifma-recommends-early-market-close-on-april-3-for-trading-of-us-dollar-denominated-fixed-income-securities-in-the-us-in-observance-of-the-good-friday-holiday",
        _SIFMA_ARCHIVE,
    ),
    _row("2021-04-02", "opened", _SIFMA_ARCHIVE),
    _row("2023-04-07", "opened", _SIFMA_ARCHIVE),
    _row(
        "2026-04-03",
        "opened",
        "https://www.sifma.org/news/press-releases/sifma-fixed-income-market-close-recommendations-in-the-u-s-the-u-k-and-japan-for-good-friday-easter-monday-holidays-2026",
    ),
)


def _sifma_us_closures(start: pd.Timestamp, end: pd.Timestamp) -> list[pd.Timestamp]:
    """Full closes from ``start`` to ``end``: the rules' days with the
    overrides applied."""
    opened = {pd.Timestamp(row.day) for row in _SIFMA_US_OVERRIDES if row.kind == "opened"}
    closed = [pd.Timestamp(row.day) for row in _SIFMA_US_OVERRIDES if row.kind == "closed"]
    ruled = {day for rule in _SIFMA_US_RULES for day in rule.dates(start, end)}
    return sorted((ruled - opened) | {day for day in closed if start <= day <= end})


@cache
def _sifma_us_calendar() -> ExchangeCalendar:
    from exchange_calendars import ExchangeCalendar

    class _SIFMAUS(ExchangeCalendar):
        name = SIFMA_US_CALENDAR
        tz = ZoneInfo("America/New_York")
        # SIFMA publishes no regular hours; these are pandas_market_calendars'
        # SIFMAUS hours, unverified against a venue.
        open_times = ((None, time(7, 0)),)
        close_times = ((None, time(17, 30)),)

        @classmethod
        def bound_min(cls) -> pd.Timestamp:
            return _SIFMA_US_START

        @property
        def adhoc_holidays(self) -> list[pd.Timestamp]:
            return _sifma_us_closures(_SIFMA_US_START, self.default_end())

    return _SIFMAUS(start=_SIFMA_US_START)


try:
    from exchange_calendars.errors import InvalidCalendarName
except ImportError:  # pragma: no cover - resolved by _exchange_calendar's friendly error
    InvalidCalendarName = ValueError


def _calendar_session(calendar: ExchangeCalendar, value: date) -> pd.Timestamp:
    label = pd.Timestamp(value)
    if not calendar.is_session(label):
        raise ValueError(f"{value.isoformat()} is not a trading session for {calendar.name}")
    return label


@cache
def _taifex_candidate_labels(calendar_id: str, local_date: date) -> tuple[date, ...]:
    # WHY: cached — every bar sharing the same Taipei calendar date (hundreds
    # to thousands per session, replayed again per resample frequency) hits
    # the same exchange_calendars lookups otherwise.
    xtai = _exchange_calendar(calendar_id)
    if xtai.is_session(pd.Timestamp(local_date)):
        return (local_date, xtai.next_session(pd.Timestamp(local_date)).date())
    prior_session = _calendar_session(xtai, local_date - timedelta(days=1))
    return (xtai.next_session(prior_session).date(),)


def _taifex_session_label(timestamp: pd.Timestamp, calendar_id: str) -> date:
    """Resolve the session label by testing it against _session_segments.

    _session_segments is the sole owner of TAIFEX session-boundary geometry;
    this only enumerates which calendar day(s) could plausibly be the label
    for `timestamp` and defers the actual inclusion test to that function so
    the boundary semantics can never drift out of sync between the two.
    """
    local_date = timestamp.tz_convert(_TAIPEI).date()
    candidates = _taifex_candidate_labels(calendar_id, local_date)

    for label in candidates:
        for segment_open, segment_close in _session_segments(calendar_id, label):
            if segment_open <= timestamp < segment_close:
                return label
    raise ValueError(f"{timestamp.isoformat()} is outside the {calendar_id} trading sessions")


def session_label(value: object, calendar_id: str) -> date:
    """Return the exchange trading-date label for a UTC-aware bar start."""
    timestamp = _timestamp(value)
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        return timestamp.date()
    if calendar_id in _TAIFEX_CALENDARS:
        return _taifex_session_label(timestamp, calendar_id)

    # Not exchange_calendars' minute lookups: the first one builds every trading
    # minute of the calendar and keeps it in memory.
    calendar = _exchange_calendar(calendar_id)
    instant = _epoch_ns(timestamp)
    position = int(calendar.opens_nanos.searchsorted(instant, side="right")) - 1
    if position < 0 or instant >= calendar.closes_nanos[position]:
        raise ValueError(f"{timestamp.isoformat()} is outside the {calendar_id} trading session")
    return calendar.sessions[position].date()


def execution_session_label(value: object, calendar_id: str) -> date:
    """Return the session a fill or print at ``value`` counts toward.

    Bars are half-open, but an execution is an instant: one stamped at a
    segment close ends that segment, and one stamped between the segments
    this calendar knows belongs to the session that last traded. So this is
    the session of the latest segment opened at or before ``value``, which
    inside a segment is ``session_label``'s answer. An instant after a close
    is logged: on a venue that trades only in these segments, a correctly
    stamped execution never lands there.
    """
    timestamp = _timestamp(value)
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        return timestamp.date()
    calendar = _exchange_calendar(calendar_id)
    # A session can open on a date before its label (a TAIFEX night segment
    # opens on the previous session's date), so the newest candidate is the
    # first session after the instant's date.
    newest = calendar.date_to_session(
        pd.Timestamp(timestamp.date() + timedelta(days=1)), direction="next"
    )
    for label in reversed(calendar.sessions_window(newest, -3)):
        segments = _session_segments(calendar_id, label.date())
        if segments[0][0] <= timestamp:
            if not any(start <= timestamp <= end for start, end in segments):
                logger.warning(
                    "Execution at %s is after a %s close; counted toward session %s",
                    timestamp.isoformat(),
                    calendar_id,
                    label.date().isoformat(),
                )
            return label.date()
    raise ValueError(f"{timestamp.isoformat()} precedes every {calendar_id} session")


def validate_session_mode(calendar_id: str, session_mode: str) -> None:
    """Check the calendar defines the segments ``session_mode`` reads.

    A mode selects segments of each session, as IBKR's ``useRTH`` selects
    regular trading hours: ``regular`` the venue's regular hours (the TAIFEX
    day segment), ``extended`` every segment (a TAIFEX trading day, the night
    before it included) and ``overnight`` only the segment outside regular
    hours (the TAIFEX night). Only the TAIFEX calendars define that segment;
    ``exchange_calendars`` knows regular hours alone.
    """
    from librae.core.run_config import MARKET_DATA_SESSION_MODES

    if session_mode not in MARKET_DATA_SESSION_MODES:
        raise ValueError(
            f"session_mode must be one of {MARKET_DATA_SESSION_MODES}, got {session_mode!r}"
        )
    if session_mode == "overnight" and calendar_id not in _TAIFEX_CALENDARS:
        raise ValueError(
            f"session_mode='overnight' needs a calendar that defines an overnight "
            f"segment; {calendar_id} does not"
        )


def bucket_geometry_is_known(*, calendar_id: str, session_mode: str) -> bool:
    """Whether this calendar describes bucket geometry for this session mode.

    A calendar whose segments already span the whole trading day describes
    every bar a feed of it can carry, in every mode. The rest come from
    ``exchange_calendars``, which exposes only open/break/close: no after-hours
    geometry exists there, so an extended feed carries hours the calendar says
    nothing about and the nominal interval is all there is.

    One place on purpose: this is what every consumer of that distinction asks.
    """
    return session_mode != "extended" or calendar_id in _FULL_DAY_CALENDARS


# How far a 24/7 calendar is laid out for comparison with session calendars,
# which end where exchange_calendars' schedules do.
_ALWAYS_OPEN_RANGE = (pd.Timestamp("2000-01-01", tz="UTC"), pd.Timestamp("2040-01-01", tz="UTC"))


@cache
def _session_table(calendar_id: str, session_mode: str = "extended") -> pd.DataFrame:
    """Every session of the calendar in ``session_mode``: label, first open,
    final close, and the opens of its later segments (UTC), as
    ``_session_segments`` defines them. A session without a segment in the
    mode has no row."""
    validate_session_mode(calendar_id, session_mode)
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        opens = pd.date_range(*_ALWAYS_OPEN_RANGE, freq="D", inclusive="left")
        return pd.DataFrame(
            {"open": opens, "close": opens + pd.Timedelta(days=1), "later_open": pd.NaT},
            index=pd.Index(opens.date, name="label"),
        )
    if calendar_id in _TAIFEX_CALENDARS:
        sessions = pd.DatetimeIndex(_exchange_calendar(calendar_id).sessions)
        previous, labels = sessions[:-1], sessions[1:]
        rows = _SESSION_HOURS[calendar_id]

        def clocks(times: list[time | None]) -> pd.TimedeltaIndex:
            return pd.TimedeltaIndex(
                [
                    pd.NaT if at is None else pd.Timedelta(hours=at.hour, minutes=at.minute)
                    for at in times
                ]
            )

        day = _hours_positions(calendar_id, labels)
        night = _hours_positions(calendar_id, previous)
        nights = [_night_opening(rows[i], on.date()) for i, on in zip(night, previous, strict=True)]
        night_open = clocks([None if hours is None else hours[0] for hours in nights])
        night_close = clocks([None if hours is None else hours[1] for hours in nights])
        # Fixed Taipei clocks, which keep one UTC offset all year.
        local = labels.tz_localize(_TAIPEI)
        day_open = (local + clocks([rows[i].day[0] for i in day])).tz_convert("UTC")
        day_close = (local + clocks([rows[i].day[1] for i in day])).tz_convert("UTC")
        night_local = previous.tz_localize(_TAIPEI)
        night_open = (night_local + night_open).tz_convert("UTC")
        # A night closes the calendar day after it opens; see _session_segments.
        night_close = (night_local + pd.Timedelta(days=1) + night_close).tz_convert("UTC")
        index = pd.Index(labels.date, name="label")
        if session_mode == "regular":
            return pd.DataFrame(
                {"open": day_open, "close": day_close, "later_open": pd.NaT}, index=index
            )
        if session_mode == "overnight":
            nights_only = pd.DataFrame(
                {"open": night_open, "close": night_close, "later_open": pd.NaT}, index=index
            )
            return nights_only[night_open.notna()]
        return pd.DataFrame(
            {
                "open": night_open.where(night_open.notna(), day_open),
                "close": day_close,
                "later_open": day_open.where(night_open.notna()),
            },
            index=index,
        )
    schedule = _exchange_calendar(calendar_id).schedule
    return pd.DataFrame(
        {
            "open": pd.DatetimeIndex(schedule["open"]),
            "close": pd.DatetimeIndex(schedule["close"]),
            "later_open": pd.DatetimeIndex(schedule["break_end"]),
        },
        index=pd.Index(schedule.index.date, name="label"),
    )


@cache
def segment_open_phases(
    calendar_id: str, period_seconds: int, session_mode: str = "extended"
) -> frozenset[int]:
    """Where the calendar's segments open on the period's grid, in nanoseconds.

    The grid is the period's multiples since the Unix epoch. An intraday bar
    starts at its segment's open plus whole periods (``period_start``), so
    two calendars whose segments all open at one phase start every bar on
    one grid. Every segment the calendar holds is read, across its range.
    """
    period_ns = period_seconds * 10**9
    table = _session_table(calendar_id, session_mode)
    opens = pd.DatetimeIndex(pd.concat([table["open"], table["later_open"]]).dropna())
    return frozenset(np.unique(opens.as_unit("ns").asi8 % period_ns).tolist())


def period_bars(
    calendar_id: str, timeframe: str, session_mode: str = "extended"
) -> tuple[np.ndarray, np.ndarray]:
    """Start and close, in UTC nanoseconds, of every one-period day, week or
    month bar the calendar holds: its first session's open to its last
    session's close, as ``period_start`` and ``period_close`` bound them."""
    from librae.core.utils import to_canonical

    canonical = to_canonical(timeframe)
    table = _session_table(calendar_id, session_mode)
    if canonical == "D1":
        bars = table[["open", "close"]]
    elif canonical in ("W1", "MN1"):
        labels = pd.DatetimeIndex(table.index)
        period = labels.to_period("W-SUN" if canonical == "W1" else "M")
        bars = table.groupby(period.to_numpy()).agg(open=("open", "min"), close=("close", "max"))
    else:
        raise ValueError(f"period bars are one day, week or month; got timeframe={canonical}")
    return (
        pd.DatetimeIndex(bars["open"]).as_unit("ns").asi8,
        pd.DatetimeIndex(bars["close"]).as_unit("ns").asi8,
    )


def trading_days_per_year(calendar_id: str) -> int:
    """Daily returns a year of ``calendar_id`` holds, for annualizing a daily ratio."""
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        return ALWAYS_OPEN_DAYS_PER_YEAR
    return EXCHANGE_TRADING_DAYS_PER_YEAR


def validate_calendar_id(calendar_id: str) -> None:
    """Resolve a calendar identifier without requiring an in-session timestamp."""
    if calendar_id != ALWAYS_OPEN_CALENDAR:
        _exchange_calendar(calendar_id)


def calendar_range(calendar_id: str) -> tuple[date, date]:
    """The first and last session the calendar holds.

    ``sessions_in_range`` over it lists every session, so a caller needs no
    start date of its own. Raises ``ValueError`` for ``24/7``, which has no end.
    """
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        raise ValueError(f"the {calendar_id} calendar has no first or last session")
    calendar = _exchange_calendar(calendar_id)
    return calendar.first_session.date(), calendar.last_session.date()


def sessions_in_range(start: date, end: date, calendar_id: str) -> tuple[date, ...]:
    """Trading-session labels from ``start`` to ``end``, both included.

    Raises ``ValueError`` for a range reaching before the calendar's first
    session or after its last, where an answer would leave out days the
    calendar does not know.
    """
    if type(start) is not date or type(end) is not date:
        raise TypeError("start and end must be dates")
    if end < start:
        raise ValueError(f"end {end.isoformat()} is before start {start.isoformat()}")
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        return tuple(start + timedelta(days=n) for n in range((end - start).days + 1))
    sessions = _exchange_calendar(calendar_id).sessions_in_range(
        pd.Timestamp(start), pd.Timestamp(end)
    )
    return tuple(session.date() for session in sessions)


def session_lookback_days(value: object, periods: int, calendar_id: str) -> int:
    """Return calendar days covering the latest ``periods`` session labels.

    A daily-data API commonly accepts a wall-clock duration rather than a row
    count. This translates the requested session count through the exchange
    calendar so weekends and holidays do not shorten the returned history.
    """
    if isinstance(periods, bool) or not isinstance(periods, int) or periods <= 0:
        raise ValueError("periods must be a positive integer")
    timestamp = _timestamp(value)
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        return periods

    calendar = _exchange_calendar(calendar_id)
    last_session = calendar.date_to_session(
        pd.Timestamp(timestamp.date()),
        direction="previous",
    )
    first_session = calendar.sessions_window(last_session, -periods)[0].date()
    first_open = _session_segments(calendar_id, first_session)[0][0]
    return max(1, ceil((timestamp - first_open).total_seconds() / 86_400))


def intraday_lookback_start(
    value: object, periods: int, timeframe: str, calendar_id: str
) -> pd.Timestamp:
    """Start of the oldest of the latest ``periods`` intraday bars closed by ``value``.

    An intraday-data API commonly takes a date range rather than a row count.
    Counting bars back through the calendar's segments keeps weekends,
    holidays and session breaks from shortening the history, as LEAN's
    ``Time.GetStartTimeForTradeBars`` counts only intervals the exchange is
    open (https://github.com/QuantConnect/Lean/blob/master/Common/Time.cs).
    Bars start at each segment's open, the last one ending at its close.
    """
    from librae.core.utils import interval_to_timedelta

    if isinstance(periods, bool) or not isinstance(periods, int) or periods <= 0:
        raise ValueError("periods must be a positive integer")
    interval = interval_to_timedelta(timeframe)
    if interval >= timedelta(days=1):
        raise ValueError(f"intraday_lookback_start counts intraday bars; got {timeframe!r}")
    timestamp = _timestamp(value)
    # A session opens no earlier than the day after the session before it
    # (a TAIFEX night opens then), so none labelled past the first session
    # after this date has opened yet.
    newest = timestamp.date() + timedelta(days=1)
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        # Every day holds at least one intraday bar.
        labels: Iterable[date] = (newest - timedelta(days=n) for n in range(periods + 2))
    else:
        sessions = pd.DatetimeIndex(_exchange_calendar(calendar_id).sessions)
        last = int(sessions.searchsorted(pd.Timestamp(newest)))
        if last == len(sessions):
            raise ValueError(
                f"{timestamp.isoformat()} is past the {calendar_id} calendar's last session"
            )
        labels = (session.date() for session in sessions[: last + 1][::-1])
    remaining = periods
    for label in labels:
        for segment_open, segment_close in reversed(_session_segments(calendar_id, label)):
            if segment_open >= timestamp:
                continue
            if timestamp >= segment_close:
                closed = ceil((segment_close - segment_open) / interval)
            else:
                closed = (timestamp - segment_open) // interval
            if closed >= remaining:
                return segment_open + (closed - remaining) * interval
            remaining -= closed
    raise ValueError(
        f"{periods} {timeframe} bars before {timestamp.isoformat()} reach past "
        f"the {calendar_id} calendar's first session"
    )


def require_resting_session_support(*, calendar_id: str | None, timeframe: str) -> None:
    """Check a ``day`` lifetime has a session boundary to expire at.

    Deliberately does not label any timestamp. On a union timeline the bar
    that emits a decision can belong to a different instrument entirely and
    fall outside this symbol's session, which is not an error — only the
    absence of a calendar is.
    """
    if timeframe == "D1":
        return
    if calendar_id is None:
        raise ValueError(
            "time_in_force='day' on intraday data requires a calendar_id: "
            "the session boundary is what makes the order expire"
        )


def resting_session_label(
    value: object,
    *,
    calendar_id: str | None,
    timeframe: str,
) -> object:
    """Session identity a resting order's ``day`` lifetime expires against.

    One daily bar already is one session, so D1 data needs no calendar. Any
    finer timeframe does: without one there is no boundary for the order to
    expire at, and guessing a UTC date would silently mis-expire every venue
    whose session spans midnight. Backtest and simulation share this so a
    deterministic runtime cannot drift on order lifetime.

    Only call this for a timestamp the symbol itself has a bar at; see
    ``require_resting_session_support`` for the emission-time check.
    """
    require_resting_session_support(calendar_id=calendar_id, timeframe=timeframe)
    if timeframe == "D1":
        return _timestamp(value)
    assert calendar_id is not None  # narrowed by the check above
    return session_label(value, calendar_id)


def session_labels(index: pd.DatetimeIndex, calendar_id: str) -> pd.Index:
    """Vector-shaped session labels for a timezone-aware bar-start index."""
    if index.tz is None:
        raise ValueError("bar timestamps must be timezone-aware")
    return pd.Index(
        [session_label(timestamp, calendar_id) for timestamp in index],
        name="session_label",
    )


def session_ordinals(index: pd.DatetimeIndex, calendar_id: str) -> tuple[int, ...]:
    """Return monotonically comparable trading-session positions for bars."""
    labels = session_labels(index, calendar_id)
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        epoch = date(1970, 1, 1)
        return tuple((label - epoch).days for label in labels)

    calendar = _exchange_calendar(calendar_id)
    positions = calendar.sessions.get_indexer(pd.DatetimeIndex(labels))
    if (positions < 0).any():  # pragma: no cover - session_label already validates
        raise ValueError(f"bar timestamps include an unknown {calendar_id} session")
    return tuple(int(position) for position in positions)


def _epoch_ns(timestamp: pd.Timestamp) -> int:
    return timestamp.as_unit("ns").value


def _local_timestamp(day: date, clock: time, timezone: str) -> pd.Timestamp:
    return pd.Timestamp.combine(day, clock).tz_localize(timezone).tz_convert("UTC")


@cache
def _session_segments(
    calendar_id: str, label: date, session_mode: str = "extended"
) -> tuple[tuple[pd.Timestamp, pd.Timestamp], ...]:
    """The session's segments in ``session_mode``, in time order; empty when
    the session has none in that mode (a TAIFEX session with no night).

    ``extended`` on a calendar that knows only regular hours reads those
    hours: their after-hours geometry is unknown, which callers ask
    ``bucket_geometry_is_known`` about first.
    """
    validate_session_mode(calendar_id, session_mode)
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        start = pd.Timestamp(label, tz="UTC")
        return ((start, start + pd.Timedelta(days=1)),)

    calendar = _exchange_calendar(calendar_id)
    session = _calendar_session(calendar, label)
    if calendar_id in _TAIFEX_CALENDARS:
        hours = _hours(calendar_id, label)
        day_open, day_close = hours.day
        day = (
            (
                _local_timestamp(label, day_open, _TAIPEI),
                _local_timestamp(label, day_close, _TAIPEI),
            ),
        )
        if session_mode == "regular":
            return day
        # Hours rows only ever add a night segment, so a session whose own
        # row has none has no night either, and needs no session before it.
        if hours.night is None:
            return () if session_mode == "overnight" else day
        previous_session = calendar.previous_session(session).date()
        night = _night_opening(_hours(calendar_id, previous_session), previous_session)
        if night is None:
            return () if session_mode == "overnight" else day
        # The physical after-hours window always closes the calendar day after
        # it opens, regardless of how many holidays separate previous_session
        # from label (e.g. a Friday night session closes Saturday 05:00 even
        # when the next regular session, label, is the following Monday).
        night_segment = (
            _local_timestamp(previous_session, night[0], _TAIPEI),
            _local_timestamp(previous_session + timedelta(days=1), night[1], _TAIPEI),
        )
        return (night_segment,) if session_mode == "overnight" else (night_segment, *day)

    schedule = calendar.schedule.loc[session]
    open_at = pd.Timestamp(schedule["open"])
    close_at = pd.Timestamp(schedule["close"])
    break_start = schedule.get("break_start")
    break_end = schedule.get("break_end")
    if pd.notna(break_start) and pd.notna(break_end):
        return (
            (open_at, pd.Timestamp(break_start)),
            (pd.Timestamp(break_end), close_at),
        )
    return ((open_at, close_at),)


def _segments_in_mode(
    calendar_id: str, label: date, session_mode: str
) -> tuple[tuple[pd.Timestamp, pd.Timestamp], ...]:
    """``_session_segments``, raising when the session has none in the mode."""
    segments = _session_segments(calendar_id, label, session_mode)
    if not segments:
        raise ValueError(
            f"the {calendar_id} session {label.isoformat()} has no {session_mode} segment"
        )
    return segments


def session_bounds(
    value: date, calendar_id: str, *, session_mode: str = "extended"
) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Return the first open and final close for one trading-session date."""
    if type(value) is not date:
        raise TypeError("session date must be a date")
    segments = _segments_in_mode(calendar_id, value, session_mode)
    return segments[0][0], segments[-1][1]


def close_of_next_period(value: object, calendar_id: str, timeframe: str) -> pd.Timestamp:
    """The close of the period after the one a ``timeframe`` bar starting at ``value`` holds.

    The next session for an intraday or daily bar; for a bar of several
    sessions, such as ``D2``, ``W1`` or ``MN1``, the next such period, so a
    whole bar may pass without one. A bar's session is read both ways it may
    be stamped, at its session's open or at midnight of its date, and the
    later of the two is taken, so the answer is never a period early. Raises
    ``ValueError`` for an instant the calendar cannot place.
    """
    from librae.core.utils import to_canonical

    timestamp = _timestamp(value)
    canonical = to_canonical(timeframe)
    calendar_sized = not canonical.startswith(("M", "H")) or canonical.startswith("MN")
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        label = timestamp.date()
    else:
        dated = _first_session_on_or_after(timestamp.date(), calendar_id)
        try:
            label = max(session_label(timestamp, calendar_id), dated)
        except ValueError:  # between sessions, where a bar stamped at midnight is
            label = dated
    if calendar_sized:
        label = _final_period_label(label, canonical, calendar_id)
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        following = label + timedelta(days=1)
    else:
        calendar = _exchange_calendar(calendar_id)
        following = calendar.next_session(_calendar_session(calendar, label)).date()
    if calendar_sized:
        following = _final_period_label(following, canonical, calendar_id)
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        return pd.Timestamp(following + timedelta(days=1), tz="UTC")
    return session_bounds(following, calendar_id)[1]


def next_session_open(value: date, calendar_id: str) -> pd.Timestamp:
    """Return the first open of the trading session after ``value``."""
    if type(value) is not date:
        raise TypeError("session date must be a date")
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        return pd.Timestamp(value + timedelta(days=1), tz="UTC")
    calendar = _exchange_calendar(calendar_id)
    session = _calendar_session(calendar, value)
    next_label = calendar.next_session(session).date()
    return _session_segments(calendar_id, next_label)[0][0]


def previous_session(value: date, calendar_id: str) -> date:
    """Return the trading session before the session ``value``."""
    if type(value) is not date:
        raise TypeError("session date must be a date")
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        return value - timedelta(days=1)
    calendar = _exchange_calendar(calendar_id)
    return calendar.previous_session(_calendar_session(calendar, value)).date()


def next_segment_open_after(
    value: object, calendar_id: str, *, session_mode: str = "extended"
) -> pd.Timestamp:
    """Open of the first trading segment that begins at or after ``value``.

    Answers "when can the next observation arrive" for an instant at a close,
    between segments, or on a non-session day. A segment rather than a
    session, because a TAIFEX night and day segment, or the two halves around
    a lunch break, belong to one session: resuming at the next session's open
    would skip the rest of this one, and a stall there would go unnoticed.
    """
    timestamp = _timestamp(value)
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        midnight = timestamp.normalize()
        return midnight if midnight == timestamp else midnight + pd.Timedelta(days=1)
    calendar = _exchange_calendar(calendar_id)
    # A session can open on the calendar day before its label (a TAIFEX night
    # segment, or an Asia-Pacific open in UTC); every session labelled earlier
    # than that day has closed before ``timestamp``'s UTC date began.
    label = calendar.date_to_session(
        pd.Timestamp(timestamp.date() - timedelta(days=1)), direction="next"
    )
    while True:
        for segment_open, _ in _session_segments(calendar_id, label.date(), session_mode):
            if segment_open >= timestamp:
                return segment_open
        label = calendar.next_session(label)


def _segment_containing(
    segments: tuple[tuple[pd.Timestamp, pd.Timestamp], ...],
    timestamp: pd.Timestamp,
    calendar_id: str,
) -> tuple[pd.Timestamp, pd.Timestamp]:
    # Segments are half-open, as exchange_calendars' trading minutes are: a bar
    # stamped at its start never starts at a close, and a print stamped there
    # came after the close, so it belongs to no bar of the session.
    for segment_open, segment_close in segments:
        if segment_open <= timestamp < segment_close:
            return segment_open, segment_close
    raise ValueError(f"{timestamp.isoformat()} is outside the {calendar_id} trading segments")


def _bucket_start(
    value: object, target_seconds: int, calendar_id: str, session_mode: str = "extended"
) -> pd.Timestamp:
    timestamp = _timestamp(value)
    label = session_label(timestamp, calendar_id)
    segments = _segments_in_mode(calendar_id, label, session_mode)
    if target_seconds >= _DAY_SECONDS:
        return segments[0][0]
    segment_open, _ = _segment_containing(segments, timestamp, calendar_id)
    offset_seconds = int((timestamp - segment_open).total_seconds())
    return segment_open + pd.Timedelta(seconds=offset_seconds - offset_seconds % target_seconds)


def bar_close(
    value: object, target_seconds: int, calendar_id: str, *, session_mode: str = "extended"
) -> pd.Timestamp:
    """Return the actual close of a session-aligned bar-start timestamp."""
    if target_seconds <= 0:
        raise ValueError("target_seconds must be positive")
    timestamp = _timestamp(value)
    segments = _segments_in_mode(calendar_id, session_label(timestamp, calendar_id), session_mode)
    if target_seconds >= _DAY_SECONDS:
        return segments[-1][1]
    _, segment_close = _segment_containing(segments, timestamp, calendar_id)
    return min(timestamp + pd.Timedelta(seconds=target_seconds), segment_close)


def period_start(
    value: object, timeframe: str, calendar_id: str, *, session_mode: str = "extended"
) -> pd.Timestamp:
    """Return the canonical start of the calendar period containing ``value``.

    Multi-period bars deliberately use the start of their local day, week, or
    month rather than a global phase.  Their cadence is a per-series invariant
    and is validated separately by the consumer.

    A period holds the segments ``session_mode`` reads of the sessions
    labelled in it, so a TAIFEX D1 bar starts at the night open in
    ``extended`` and ``overnight`` and at the day open in ``regular``; an
    instant in another segment of the same session maps to that start.
    """
    from librae.core.utils import interval_to_timedelta, to_canonical

    canonical = to_canonical(timeframe)
    if canonical.startswith(("M", "H")) and not canonical.startswith("MN"):
        interval = interval_to_timedelta(canonical)
        return _bucket_start(value, int(interval.total_seconds()), calendar_id, session_mode)

    timestamp = _timestamp(value)
    label = session_label(timestamp, calendar_id)
    if canonical.startswith("D"):
        first_label = label
    elif canonical.startswith("W"):
        period = pd.Period(label, freq="W-SUN")
        first_label = _first_session_on_or_after(period.start_time.date(), calendar_id)
    elif canonical.startswith("MN"):
        period = pd.Period(label, freq="M")
        first_label = _first_session_on_or_after(period.start_time.date(), calendar_id)
    else:  # pragma: no cover - to_canonical owns supported prefixes
        raise ValueError(f"unsupported session-aligned timeframe={canonical!r}")

    # A session with no segment in the mode (a TAIFEX session without a
    # night) adds nothing to the period, so the period opens at the first
    # one that has one.
    while not _session_segments(calendar_id, first_label, session_mode) and first_label < label:
        first_label = _exchange_calendar(calendar_id).next_session(pd.Timestamp(first_label)).date()
    return _segments_in_mode(calendar_id, first_label, session_mode)[0][0]


def bar_start_problem(
    value: object, timeframe: str, calendar_id: str, *, session_mode: str
) -> str | None:
    """Why ``value`` cannot be the start of one of this feed's bars, else None.

    Where the calendar describes the feed's geometry, a bar starts exactly at
    its ``period_start``. An extended intraday feed on a calendar that knows
    only regular hours has no such geometry (see ``bucket_geometry_is_known``),
    so all that can be checked is that the bar lies on a session day in the
    exchange's time zone and on the timeframe's wall-clock grid there; a
    shifted stamp that stays inside such a day passes. Calendar-sized bars on
    such a calendar use its regular sessions in either mode, as their
    completion does.
    """
    from librae.core.utils import interval_to_timedelta, to_canonical

    timestamp = _timestamp(value)
    canonical = to_canonical(timeframe)
    intraday = canonical.startswith(("M", "H")) and not canonical.startswith("MN")
    if intraday and not bucket_geometry_is_known(
        calendar_id=calendar_id, session_mode=session_mode
    ):
        calendar = _exchange_calendar(calendar_id)
        wall_clock = timestamp.tz_convert(calendar.tz).tz_localize(None)
        try:
            on_session_day = calendar.is_session(wall_clock.normalize())
        except ValueError:  # outside the calendar's date range
            on_session_day = False
        if not on_session_day:
            return f"{wall_clock.date().isoformat()} is not a {calendar_id} trading day"
        if (wall_clock - wall_clock.normalize()) % interval_to_timedelta(canonical):
            return f"not on the {canonical} grid of {calendar.tz} wall-clock time"
        return None

    try:
        expected = period_start(timestamp, canonical, calendar_id, session_mode=session_mode)
    except ValueError:
        return f"outside the {calendar_id} trading sessions"
    if expected != timestamp:
        return f"its {canonical} bar starts at {expected.isoformat()}"
    return None


def decision_times(
    decide_at: Iterable[DecideAt], first: date, last: date, calendar_id: str
) -> tuple[pd.Timestamp, ...]:
    """The decision times of the sessions labelled ``first`` to ``last``, in
    time order and each once.

    An anchor is the session's regular open or close: the first open and the
    final close of its ``regular`` segments, whatever segments the feed
    carries. Every mode takes its decision times from here.
    """
    entries = tuple(decide_at)
    times: set[pd.Timestamp] = set()
    for label in sessions_in_range(first, last, calendar_id):
        segments = _segments_in_mode(calendar_id, label, "regular")
        anchors = {"regular_open": segments[0][0], "regular_close": segments[-1][1]}
        times.update(
            anchors[entry.anchor] + pd.Timedelta(minutes=entry.offset_minutes) for entry in entries
        )
    return tuple(sorted(times))


def decision_bar_start(
    value: object, timeframe: str, calendar_id: str, *, session_mode: str
) -> pd.Timestamp:
    """Start of the bar a decision at ``value`` reads: the last bar of the
    calendar that closes by ``value``.

    That is the bar holding the instant before ``value``, or, when that
    instant falls between segments, the last bar of the segment before it: a
    decision at a TAIFEX day open reads the night's last bar. It comes from
    the calendar, not the data, so a bar without trades is still the one
    read. Raises ``ValueError`` when the calendar does not describe the
    feed's bars (``bucket_geometry_is_known``) or holds no bar before
    ``value``.
    """
    from librae.core.utils import to_canonical

    timestamp = _timestamp(value)
    canonical = to_canonical(timeframe)
    intraday = canonical.startswith(("M", "H")) and not canonical.startswith("MN")
    if intraday and not bucket_geometry_is_known(
        calendar_id=calendar_id, session_mode=session_mode
    ):
        raise ValueError(
            f"the {calendar_id} calendar does not describe the bars of an intraday feed "
            f"in session_mode={session_mode!r}, so the bar read at a decision time is "
            "unknown; use session_mode='regular'"
        )
    instant = pd.Timedelta(1, unit="ns")
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        return period_start(timestamp - instant, canonical, calendar_id, session_mode=session_mode)
    calendar = _exchange_calendar(calendar_id)
    # A session can open on a date before its label (see execution_session_label).
    label = calendar.date_to_session(
        pd.Timestamp(timestamp.date() + timedelta(days=1)), direction="next"
    )
    while True:
        for segment_open, segment_close in reversed(
            _session_segments(calendar_id, label.date(), session_mode)
        ):
            if segment_open < timestamp:
                return period_start(
                    min(timestamp, segment_close) - instant,
                    canonical,
                    calendar_id,
                    session_mode=session_mode,
                )
        label = calendar.previous_session(label)


def decision_time_problem(
    value: object, timeframe: str, calendar_id: str, *, session_mode: str
) -> str | None:
    """Why a decision cannot be made at ``value``, else None.

    The decision fills at the bar starting at ``value``, so ``value`` must be
    a bar start of the feed (``bar_start_problem``), and it reads a completed
    bar before it (``decision_bar_start``). Checked before a run starts
    rather than moving ``value`` to a nearby bar, which would decide at a
    time the strategy did not ask for.
    """
    problem = bar_start_problem(value, timeframe, calendar_id, session_mode=session_mode)
    if problem is not None:
        return f"not a bar start: {problem}"
    try:
        decision_bar_start(value, timeframe, calendar_id, session_mode=session_mode)
    except ValueError as exc:
        return str(exc)
    return None


def calendar_timezone(calendar_id: str | None) -> str:
    """The IANA time zone a calendar's sessions are dated in; UTC for round-the-clock or none."""
    if calendar_id is None or calendar_id == ALWAYS_OPEN_CALENDAR:
        return "UTC"
    return str(_exchange_calendar(calendar_id).tz)


def decision_clock_text(decide_at: Iterable[DecideAt], calendar_id: str, on: date) -> str:
    """The decision times as local clock times, for example
    ``13:44 and 08:45 Asia/Taipei, every session``.

    Read from the first session on or after ``on``: a session with other
    hours, such as an early close, decides at other clock times.
    """
    label = _first_session_on_or_after(on, calendar_id)
    timezone = calendar_timezone(calendar_id)
    clocks: list[str] = []
    for entry in decide_at:
        (at,) = decision_times((entry,), label, label, calendar_id)
        clock = at.tz_convert(timezone).strftime("%H:%M")
        if clock not in clocks:
            clocks.append(clock)
    listed = clocks[0] if len(clocks) == 1 else f"{', '.join(clocks[:-1])} and {clocks[-1]}"
    return f"{listed} {timezone}, every session"


def period_close(
    value: object, timeframe: str, calendar_id: str, *, session_mode: str = "extended"
) -> pd.Timestamp:
    """Return the real close boundary for one session-aligned bar period: the
    final close, in ``session_mode``, of the sessions it holds."""
    from librae.core.utils import interval_to_timedelta, to_canonical

    canonical = to_canonical(timeframe)
    if canonical.startswith(("M", "H")) and not canonical.startswith("MN"):
        interval = interval_to_timedelta(canonical)
        return bar_close(
            value, int(interval.total_seconds()), calendar_id, session_mode=session_mode
        )

    timestamp = _timestamp(value)
    label = session_label(timestamp, calendar_id)
    final_label = _final_period_label(label, canonical, calendar_id)

    while not _session_segments(calendar_id, final_label, session_mode) and final_label > label:
        final_label = (
            _exchange_calendar(calendar_id).previous_session(pd.Timestamp(final_label)).date()
        )
    return _segments_in_mode(calendar_id, final_label, session_mode)[-1][1]


def first_close_after(
    value: object, timeframe: str, calendar_id: str, *, session_mode: str = "extended"
) -> pd.Timestamp:
    """When the first bar to complete after ``value``, any instant, does."""
    try:
        start = period_start(value, timeframe, calendar_id, session_mode=session_mode)
        close = period_close(start, timeframe, calendar_id, session_mode=session_mode)
        if close > _timestamp(value):
            return close
        # In a segment the mode does not read: the overnight bar of a TAIFEX
        # session has closed by its day segment.
    except ValueError:  # between sessions
        pass
    start = next_segment_open_after(value, calendar_id, session_mode=session_mode)
    return period_close(start, timeframe, calendar_id, session_mode=session_mode)


def _final_period_label(label: date, canonical: str, calendar_id: str) -> date:
    """The last session of the calendar-sized period ``label`` is in."""
    if canonical.startswith("D"):
        count = int(canonical[1:])
        if calendar_id == ALWAYS_OPEN_CALENDAR:
            return label + timedelta(days=count - 1)
        calendar = _exchange_calendar(calendar_id)
        return calendar.session_offset(_calendar_session(calendar, label), count - 1).date()
    if canonical.startswith("W"):
        period = pd.Period(label, freq="W-SUN") + int(canonical[1:]) - 1
        return _last_session_on_or_before(period.end_time.date(), calendar_id)
    if canonical.startswith("MN"):
        period = pd.Period(label, freq="M") + int(canonical[2:]) - 1
        return _last_session_on_or_before(period.end_time.date(), calendar_id)
    raise ValueError(f"unsupported session-aligned timeframe={canonical!r}")  # pragma: no cover


def _from_epoch_ns(values: np.ndarray) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(values.view("datetime64[ns]"), tz="UTC")


def segment_closes(
    index: pd.DatetimeIndex, timeframe: str, calendar_id: str, *, session_mode: str = "extended"
) -> pd.DatetimeIndex:
    """Close of the trading segment each bar in ``index`` falls in.

    An intraday bar ends where its segment does when the segment ends first,
    which is what makes the short gap before the next segment opens cadence
    rather than an overlap; a nominal duration reads it as one on every venue
    with more than one segment per session. This is the whole-series form of
    the clamp ``bar_close`` applies to a single timestamp.

    Bars outside every segment ``session_mode`` reads get ``NaT`` — an
    off-hours print belongs to no segment — leaving the caller to decide what
    bound to use instead.

    Intraday only: a calendar-sized period spans whole sessions and closes
    where ``period_close`` says, not where a segment does.

    ``index`` must be increasing: one calendar lookup per run of bars sharing a
    segment rather than one per bar is what keeps validating millions of bars
    off the calendar lookup path.
    """
    from librae.core.utils import to_canonical

    canonical = to_canonical(timeframe)
    if not canonical.startswith(("M", "H")) or canonical.startswith("MN"):
        raise ValueError(f"segment closes are intraday-only; got timeframe={canonical}")
    if index.tz is None:
        raise ValueError("bar timestamps must be timezone-aware")
    if not index.is_monotonic_increasing:
        raise ValueError("segment closes require increasing bar timestamps")

    utc = index.tz_convert("UTC").as_unit("ns")
    values = utc.asi8
    closes = np.full(len(values), pd.NaT.value, dtype=np.int64)
    position = 0
    while position < len(values):
        timestamp = utc[position]
        try:
            segments = _session_segments(
                calendar_id, session_label(timestamp, calendar_id), session_mode
            )
            _, segment_close = _segment_containing(segments, timestamp, calendar_id)
        except ValueError:
            position += 1
            continue
        close_ns = _epoch_ns(segment_close)
        # Bars before the close share this lookup. Segments are half-open, so
        # a bar at the closing instant is in the next segment or in none, and
        # the next iteration decides which.
        stop = max(int(np.searchsorted(values, close_ns, side="left")), position + 1)
        closes[position:stop] = close_ns
        position = stop
    return _from_epoch_ns(closes)


def _first_session_on_or_after(boundary: date, calendar_id: str) -> date:
    """Resolve the first trading-session label starting at a calendar boundary."""
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        return boundary
    calendar = _exchange_calendar(calendar_id)
    return calendar.date_to_session(pd.Timestamp(boundary), direction="next").date()


def _last_session_on_or_before(boundary: date, calendar_id: str) -> date:
    """Resolve the final trading-session label ending at a calendar boundary."""
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        return boundary
    calendar = _exchange_calendar(calendar_id)
    return calendar.date_to_session(pd.Timestamp(boundary), direction="previous").date()


_MAX_TOLERATED_OUTLIERS = 5
_MAX_TOLERATED_OUTLIER_RATIO = 0.01


def _bucket_starts_skipping_outliers(
    index: pd.DatetimeIndex, target_seconds: int, calendar_id: str
) -> tuple[pd.DatetimeIndex, pd.DatetimeIndex]:
    """Bucket-start for every bar that resolves to a session, dropping the rest.

    A handful of bars in real Shioaji history sit entirely outside any
    session/segment window — isolated off-hours prints (block trades, error
    corrections) rather than continuous-auction data (e.g. a single-lot
    print on a Saturday evening with no other activity that day). Those
    can't be assigned to any session's OHLC bucket by construction, so they
    are dropped with a logged warning instead of failing the whole
    resample. This is a distinct concern from _session_segments' own
    boundary geometry (which decides what counts as in-session, excluding
    each segment's close) — that stays strict; this is just the
    caller's tolerance for isolated exceptions to it. A future grace
    window for near-boundary trailing prints (e.g. a closing-auction
    settlement tick a minute or two after nominal close) would extend
    _session_segments/`_taifex_session_label` instead of this function.

    Tolerance is bounded: more than _MAX_TOLERATED_OUTLIERS bars, and more
    than _MAX_TOLERATED_OUTLIER_RATIO of the input, raises instead of
    silently dropping — past that point it no longer looks like isolated
    noise and more like a systemic problem (wrong calendar_id, a broken
    upstream timestamp normalization), which should fail loudly rather than
    return a quietly-truncated result.

    Returns (kept_index, buckets) — same length, positionally aligned.
    """
    kept: list[pd.Timestamp] = []
    buckets: list[pd.Timestamp] = []
    skipped: list[pd.Timestamp] = []
    for timestamp in index:
        try:
            bucket = _bucket_start(timestamp, target_seconds, calendar_id)
        except ValueError:
            skipped.append(timestamp)
            continue
        kept.append(timestamp)
        buckets.append(bucket)

    if skipped:
        tolerated = max(_MAX_TOLERATED_OUTLIERS, len(index) * _MAX_TOLERATED_OUTLIER_RATIO)
        if len(skipped) > tolerated:
            raise ValueError(
                f"resample_session_ohlcv: {len(skipped)}/{len(index)} bars outside any "
                f"{calendar_id} session/segment — too many to treat as isolated noise "
                f"(check calendar_id and upstream timestamp normalization): "
                f"{skipped[:5]}{', ...' if len(skipped) > 5 else ''}"
            )
        logger.warning(
            "resample_session_ohlcv: dropped %d bar(s) outside any %s session/segment "
            "(e.g. isolated off-hours prints): %s%s",
            len(skipped),
            calendar_id,
            skipped[:5],
            ", ..." if len(skipped) > 5 else "",
        )

    return (
        pd.DatetimeIndex(kept, tz=index.tz, name=index.name),
        pd.DatetimeIndex(buckets, tz=index.tz),
    )


def resample_session_ohlcv(
    frame: pd.DataFrame,
    target_seconds: int,
    calendar_id: str,
) -> pd.DataFrame:
    """Aggregate 1-minute OHLCV on exchange-session bucket boundaries.

    Bars are cut by the calendar's extended segments. Bars that resolve to no
    segment (see _bucket_starts_skipping_outliers) are dropped, not fatal.
    """
    if target_seconds <= 0:
        raise ValueError("target_seconds must be positive")
    if target_seconds > 24 * 60 * 60:
        raise ValueError("session-aligned resampling supports intervals up to D1")
    if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is None:
        raise ValueError("OHLCV must have a timezone-aware DatetimeIndex")

    kept_index, buckets = _bucket_starts_skipping_outliers(frame.index, target_seconds, calendar_id)
    frame = frame.loc[kept_index]
    grouped = frame.groupby(buckets)
    result = pd.DataFrame(
        {
            "open": grouped["open"].first(),
            "high": grouped["high"].max(),
            "low": grouped["low"].min(),
            "close": grouped["close"].last(),
            # A bucket with any unreported minute has unknown volume, not a
            # partial sum.
            "volume": grouped["volume"].sum().mask(frame["volume"].isna().groupby(buckets).any()),
        }
    )
    result.index.name = frame.index.name
    return result
