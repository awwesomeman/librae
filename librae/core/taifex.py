"""TAIFEX contract rules that bar data cannot show.

Requires the ``calendars`` extra, like every TAIFEX session lookup.
"""

from __future__ import annotations

from datetime import date, time, timedelta
from functools import cache

import pandas as pd

from librae.core.trading_calendar import (
    TAIFEX_INDEX_CALENDAR,
    next_session_open,
    session_bounds,
    session_label,
    sessions_in_range,
)
from librae.core.utils import validate_contract_month


@cache
def taifex_final_settlement_day(contract_month: str) -> date:
    """Final settlement day of a TAIFEX monthly futures contract.

    The contract specifications for the TAIEX futures and their mini and micro
    contracts make the last trading day the third Wednesday of the delivery
    month and the final settlement day the same day
    (https://www.taifex.com.tw/cht/2/tX). When TAIFEX is closed on that
    Wednesday, settlement moves to the next trading session: the January 2023
    contract settled on 2023-01-30 (https://www.taifex.com.tw/cht/5/futIndxFSP).
    Sessions come from the ``XTAIFEX`` calendar, which adds closures the
    upstream calendar lacks.

    Args:
        contract_month: Delivery month as ``"YYYYMM"``.
    """
    if not isinstance(contract_month, str):
        raise TypeError("contract_month must be a 'YYYYMM' string")
    validate_contract_month(contract_month)
    first = date(int(contract_month[:4]), int(contract_month[4:]), 1)
    day = first + timedelta(days=(2 - first.weekday()) % 7 + 14)
    while True:
        try:
            session_bounds(day, TAIFEX_INDEX_CALENDAR)
        except ValueError as exc:
            # Reached only once session_bounds has loaded exchange_calendars.
            from exchange_calendars.errors import DateOutOfBounds

            if isinstance(exc, DateOutOfBounds):
                raise
            day += timedelta(days=1)
            continue
        return day


# The expiring month's last trade on its final settlement day, Taipei time,
# a quarter hour before the other months close.
_EXPIRING_MONTH_CLOSE = time(13, 30)


def taifex_last_trading_close(contract_month: str) -> pd.Timestamp:
    """When a TAIFEX index futures month stops trading: 13:30 on its final settlement day.

    The other months trade on to the session's 13:45 close; the expiring one
    has no bar after 13:30, so that is when its last bar ends.
    """
    day = taifex_final_settlement_day(contract_month)
    expiring = pd.Timestamp.combine(day, _EXPIRING_MONTH_CLOSE).tz_localize("Asia/Taipei")
    return min(expiring.tz_convert("UTC"), session_bounds(day, TAIFEX_INDEX_CALENDAR)[1])


@cache
def final_settlement_follows(session: date) -> bool:
    """Whether the TAIFEX session after ``session`` is a final settlement session.

    A continuous alias switches contracts during that session, so a position
    in it must be closed no later than that session's first open: a strategy
    exits on a bar of ``session`` for which this is true.
    """
    following = session_label(
        next_session_open(session, TAIFEX_INDEX_CALENDAR), TAIFEX_INDEX_CALENDAR
    )
    # A closure can defer the previous month's settlement into this month.
    month_index = following.year * 12 + following.month - 1
    return any(
        taifex_final_settlement_day(f"{index // 12}{index % 12 + 1:02d}") == following
        for index in (month_index - 1, month_index)
    )


@cache
def taifex_roll_session(contract_month: str) -> date:
    """First session on which a rolled series no longer holds ``contract_month``.

    The session before the month's final settlement session: a roll there
    trades both months in an ordinary session and leaves a whole session to
    recover a failed roll before the month is cash-settled.
    """
    day = taifex_final_settlement_day(contract_month) - timedelta(days=1)
    while not sessions_in_range(day, day, TAIFEX_INDEX_CALENDAR):
        day -= timedelta(days=1)
    return day


@cache
def taifex_rolled_month(session: date) -> str:
    """Contract month, ``"YYYYMM"``, a rolled TAIFEX index futures series holds on ``session``.

    The nearest month whose roll session (``taifex_roll_session``) is still
    ahead, so from the first bar of that session on the series holds the next
    month.
    """
    if type(session) is not date:
        raise TypeError("session must be a date")
    if not sessions_in_range(session, session, TAIFEX_INDEX_CALENDAR):
        raise ValueError(f"{session.isoformat()} is not a {TAIFEX_INDEX_CALENDAR} session")
    # A closure only defers settlement past the third Wednesday; the roll
    # session, the last one before settlement, still precedes it, so no
    # earlier month is held in this one.
    month_index = session.year * 12 + session.month - 1
    while True:
        month = f"{month_index // 12}{month_index % 12 + 1:02d}"
        if taifex_roll_session(month) > session:
            return month
        month_index += 1
