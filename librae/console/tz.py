"""The time zone the console shows times in, from ``LIBRAE_CONSOLE_TIMEZONE``.

The engine stores and compares every time in UTC; only display converts.
"""

from __future__ import annotations

import os
from zoneinfo import ZoneInfo

import pandas as pd

TIMEZONE_ENV = "LIBRAE_CONSOLE_TIMEZONE"
NAME = os.environ.get(TIMEZONE_ENV) or "UTC"
ZoneInfo(NAME)  # an unknown name stops the console at start, not on a page


def local(ts: object) -> pd.Timestamp:
    """``ts`` in the display zone; a naive time is read as UTC."""
    stamp = pd.Timestamp(ts)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")
    return stamp.tz_convert(NAME)


def label(ts: object, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
    """``ts`` in the display zone, followed by the zone's name."""
    return f"{local(ts):{fmt}} {NAME}"


# Table time columns: Streamlit's moment.js format, and the width in pixels that shows one whole.
# A column left to size itself is measured with proportional digits, narrower than the tabular
# ones style.css draws, so its last digit is cut where the table has no width to spare.
TABLE_FORMAT = "YYYY-MM-DD HH:mm"
TABLE_WIDTH = 134
DATE_FORMAT = "YYYY-MM-DD"
DATE_WIDTH = 96
