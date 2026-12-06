"""Core utility functions shared by backtest and live runtimes.

Provides:
- generate_run_id(): Deterministic-prefix run ID generation
- infer_timeframe(): Infer canonical timeframe label from data index
- to_ccxt() / to_canonical(): Timeframe format conversion
- interval_to_timedelta(): Timeframe string → pd.Timedelta
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN, Decimal
from math import isfinite

import pandas as pd

from librae.core import EPSILON


def floor_to_step(value: float, step: float) -> float:
    """Round a positive quantity down to an executable step exactly.

    It never rounds up, so the result never exceeds a quantity held or asked
    for; held quantities stay exactly on their grid (``on_quantity_grid``).
    """
    return _round_to_step(value, step, ROUND_FLOOR)


def ceil_to_step(value: float, step: float) -> float:
    """Round a positive quantity up to an executable step exactly.

    A value within float noise of a step stays on it: a quantity left by
    subtracting two on-grid quantities must not round up a whole step. A
    positive value never rounds to zero.
    """
    nearest = _round_to_step(value, step, ROUND_HALF_EVEN)
    if nearest > 0 and abs(value - nearest) <= _STEP_NOISE * max(step, abs(value)):
        return nearest
    return _round_to_step(value, step, ROUND_CEILING)


# A quantity this close to a multiple of its step, as a fraction of the step,
# is that multiple: far above the float error of adding and subtracting
# on-grid quantities, far below any quantity a venue distinguishes.
_GRID_TOLERANCE = 1e-6


def near_quantity_grid(quantity: float, step: float | None) -> float:
    """``quantity`` on the step grid where float noise is all that keeps it off.

    One within a millionth of ``step`` of a multiple of it becomes that
    multiple exactly, zero included; any other is kept. Without a step, one
    at or below the engine's zero tolerance (``EPSILON``) becomes zero. For a
    quantity that need not be on the grid, such as a target or a volume
    budget, before it is rounded down to an executable one: binary residue
    (``0.099 - 0.085`` is ``0.013999999999999999``) must not cost a step.
    """
    if not isfinite(quantity):
        return quantity
    if step is None or step <= 0:
        return 0.0 if abs(quantity) <= EPSILON else quantity
    snapped = _snapped_to_grid(quantity, step)
    return quantity if snapped is None else snapped


def on_quantity_grid(quantity: float, step: float | None) -> float:
    """``quantity`` as a position, queued exit or remaining order holds it.

    Every such quantity, and every broker fill, is written through here and
    snapped as ``near_quantity_grid`` snaps it, so a remainder never misses
    the grid by float residue and leaves what no order can close. A venue
    enforces its step, so one farther from the grid is a data error and
    raises rather than being kept.
    """
    if not isfinite(quantity) or step is None or step <= 0:
        return near_quantity_grid(quantity, step)
    snapped = _snapped_to_grid(quantity, step)
    if snapped is None:
        raise ValueError(f"quantity {quantity!r} is off its step grid of {step!r}")
    return snapped


def _snapped_to_grid(quantity: float, step: float) -> float | None:
    units = round(quantity / step)
    if abs(quantity - units * step) > step * _GRID_TOLERANCE:
        return None
    return float(Decimal(units) * Decimal(str(step))) if units else 0.0


# Relative to the step: well above the float error of subtracting two
# on-grid quantities, well below any quantity a venue distinguishes.
_STEP_NOISE = 1e-12


def _round_to_step(value: float, step: float, rounding: str) -> float:
    if not isfinite(value) or value <= 0 or not isfinite(step) or step <= 0:
        raise ValueError("value and step must be positive and finite")
    units = (Decimal(str(value)) / Decimal(str(step))).to_integral_value(rounding=rounding)
    return float(units * Decimal(str(step)))


# ---------------------------------------------------------------------------
# Run / Trade ID
# ---------------------------------------------------------------------------


def _sanitize_slug(name: str) -> str:
    """Lowercase and replace spaces with underscores for use in IDs."""
    return name.lower().replace(" ", "_")


def generate_run_id(strategy: str, symbol: str, timeframe: str) -> str:
    """Build ``<strategy>-<symbol>-<timeframe>-<ts>-<short_uuid>``."""
    ts = datetime.now(tz=UTC).strftime("%Y%m%dt%H%M")
    short = uuid.uuid4().hex[:6]
    return (
        f"{_sanitize_slug(strategy)}-{_sanitize_slug(symbol)}-"
        f"{_sanitize_slug(timeframe)}-{ts}-{short}"
    )


def make_event_id(run_id: str, index: int) -> str:
    """Canonical event ID: {run_id}-e{index:04d}."""
    return f"{run_id}-e{index:04d}"


def validate_contract_month(contract_month: object) -> str | None:
    """Validate an optional futures contract month in ``YYYYMM`` form."""
    if contract_month is None:
        return None
    if (
        not isinstance(contract_month, str)
        or len(contract_month) != 6
        or not contract_month.isdigit()
        or not 1 <= int(contract_month[4:]) <= 12
    ):
        raise ValueError("contract_month must use YYYYMM format")
    return contract_month


def validate_futures_selector(
    continuous_alias: bool,
    contract_month: str | None,
    *,
    context: str,
    alias_meaning: str,
) -> None:
    """Require exactly one futures selector, naming who refuses and what its alias means.

    ``alias_meaning`` is venue-specific: what ``continuous_alias=True`` buys
    differs per venue, so a caller who read another venue's path first does
    not carry its convention over.
    """
    if continuous_alias == (contract_month is not None):
        raise ValueError(
            f"{context} requires exactly one of continuous_alias=True "
            f"({alias_meaning}) or contract_month='YYYYMM'"
        )


# ---------------------------------------------------------------------------
# Timeframe utilities
# ---------------------------------------------------------------------------
#
# Two formats are supported throughout the codebase:
#
#   Canonical label  │  Examples          │  Used in: DB, config, internal APIs
#   ─────────────────┼────────────────────┼──────────────────────────────────
#   {PREFIX}{N}      │  M1 M5 M30 H1 H4   │  prefix letters = unit, N = count
#                    │  D1 W1 MN1         │
#
#   ccxt / exchange  │  Examples          │  Used in: exchange APIs (Binance etc.)
#   ─────────────────┼────────────────────┼──────────────────────────────────
#   {N}{unit}        │  1m 5m 30m 1h 4h   │  unit letter = m/h/d/w/M
#                    │  1d 1w 1M          │
#
# Mapping between the two is done via _parse_timeframe() which uses regex,
# so any valid combination (M30, H6, H12, D3, W2, MN3 …) works without
# requiring an explicit entry in a lookup table.

_CCXT_RE = re.compile(r"^(\d+)([mhdwM])$")
_CANONICAL_RE = re.compile(r"^([A-Z]+)(\d+)$")

# Canonical prefix → ccxt unit character
_PREFIX_TO_CCXT_UNIT: dict[str, str] = {
    "M": "m",  # minutes
    "H": "h",  # hours
    "D": "d",  # days
    "W": "w",  # weeks
    "MN": "M",  # months  (ccxt uses uppercase M)
}
_CCXT_UNIT_TO_PREFIX: dict[str, str] = {v: k for k, v in _PREFIX_TO_CCXT_UNIT.items()}

# Canonical prefix → lambda(n) → pd.Timedelta
_PREFIX_TO_TIMEDELTA = {
    "M": lambda n: pd.Timedelta(minutes=n),
    "H": lambda n: pd.Timedelta(hours=n),
    "D": lambda n: pd.Timedelta(days=n),
    "W": lambda n: pd.Timedelta(weeks=n),
    # Monthly is approximate (avg 30.44 days); use with care for gap detection
    "MN": lambda n: pd.Timedelta(days=round(n * 30.44)),
}


def _parse_timeframe(interval: str) -> tuple[int, str]:
    """Parse any timeframe string to ``(n, canonical_prefix)``.

    Accepts ccxt format (``'30m'``, ``'4h'``, ``'1M'``) and canonical labels
    (``'M30'``, ``'H4'``, ``'MN1'``).  Any positive integer N is valid, so
    non-standard intervals like H6, H12, M45 are handled without code changes.

    Returns
    -------
    n : int
        The multiplier (e.g. 30 for M30 / 30m).
    canonical_prefix : str
        The canonical unit prefix (e.g. ``'M'`` for minutes, ``'H'`` for hours).

    Raises
    ------
    ValueError
        If the string does not match either format or the unit is unrecognized.
    """
    # ccxt format: digits + single unit char (e.g. "30m", "1h", "1M")
    m = _CCXT_RE.match(interval)
    if m:
        n = int(m.group(1))
        unit = m.group(2)
        prefix = _CCXT_UNIT_TO_PREFIX.get(unit)
        if prefix is None:
            raise ValueError(
                f"Unrecognized ccxt unit '{unit}' in '{interval}'. "
                f"Supported: {list(_CCXT_UNIT_TO_PREFIX)}"
            )
        if n <= 0:
            raise ValueError(f"Timeframe count must be a positive integer, got {interval!r}")
        return n, prefix

    # Canonical format: letter prefix + digits (e.g. "M30", "H4", "MN1")
    m = _CANONICAL_RE.match(interval.upper())
    if m:
        prefix = m.group(1)
        n = int(m.group(2))
        if prefix not in _PREFIX_TO_CCXT_UNIT:
            raise ValueError(
                f"Unrecognized canonical prefix '{prefix}' in '{interval}'. "
                f"Supported: {list(_PREFIX_TO_CCXT_UNIT)}"
            )
        if n <= 0:
            raise ValueError(f"Timeframe count must be a positive integer, got {interval!r}")
        return n, prefix

    raise ValueError(
        f"Cannot parse timeframe '{interval}'. "
        "Expected ccxt format (e.g. '1h', '30m', '1M') "
        "or canonical label (e.g. 'H1', 'M30', 'MN1')."
    )


def to_ccxt(timeframe: str) -> str:
    """Convert any timeframe string to ccxt format.

    Examples: ``'H1'`` → ``'1h'``, ``'M30'`` → ``'30m'``, ``'1h'`` → ``'1h'``
    """
    n, prefix = _parse_timeframe(timeframe)
    return f"{n}{_PREFIX_TO_CCXT_UNIT[prefix]}"


def to_canonical(timeframe: str) -> str:
    """Convert any timeframe string to canonical label.

    Examples: ``'1h'`` → ``'H1'``, ``'30m'`` → ``'M30'``, ``'H1'`` → ``'H1'``
    """
    n, prefix = _parse_timeframe(timeframe)
    return f"{prefix}{n}"


def interval_to_timedelta(interval: str) -> pd.Timedelta:
    """Convert any timeframe string to ``pd.Timedelta``.

    Accepts both ccxt (``'1h'``) and canonical (``'H1'``) formats.
    Any valid interval (``'M30'``, ``'H6'``, ``'H12'``, ``'D3'`` …) is supported.
    """
    n, prefix = _parse_timeframe(interval)
    fn = _PREFIX_TO_TIMEDELTA.get(prefix)
    if fn is None:
        raise ValueError(f"No timedelta mapping for prefix '{prefix}'")
    return fn(n)


_MIN_BARS_FOR_INFERENCE = 5
_HOUR_MIN = 60
_DAY_MIN = 24 * _HOUR_MIN
_WEEK_MIN = 7 * _DAY_MIN


def infer_timeframe(index: pd.DatetimeIndex) -> str:
    """Infer canonical timeframe label from a DatetimeIndex.

    Uses the mode of bar-to-bar timedeltas (robust to occasional gaps).
    Works for any bar size that is a whole number of minutes; does not
    require pre-registration of the timeframe.

    Returns canonical label: ``'M1'``, ``'M5'``, ``'M30'``, ``'H1'``,
    ``'H4'``, ``'D1'``, ``'W1'``, ``'MN1'`` etc.

    Raises
    ------
    ValueError
        If fewer than 5 bars are provided or the mode timedelta is
        non-positive or sub-minute.
    """
    if len(index) < _MIN_BARS_FOR_INFERENCE:
        raise ValueError(
            f"Cannot infer timeframe from {len(index)} bars "
            f"(minimum {_MIN_BARS_FOR_INFERENCE} required)"
        )
    diffs = pd.Series(index).diff().dropna()
    return timeframe_for_interval(diffs.mode().iloc[0])


def timeframe_for_interval(interval: pd.Timedelta) -> str:
    """Canonical label for one bar-to-bar interval.

    Split out from ``infer_timeframe`` because a caller that already knows
    which gaps are evidence needs the labelling without the mode.
    """
    total_secs = interval.total_seconds()
    if total_secs <= 0:
        raise ValueError(f"Non-positive bar timedelta {interval}; cannot infer timeframe")

    total_minutes = total_secs / 60

    # Monthly: 25–32 days (handles variable month lengths)
    if _DAY_MIN * 25 <= total_minutes <= _DAY_MIN * 32:
        return "MN1"
    if total_minutes >= _WEEK_MIN and total_minutes % _WEEK_MIN == 0:
        return f"W{int(total_minutes // _WEEK_MIN)}"
    if total_minutes >= _DAY_MIN and total_minutes % _DAY_MIN == 0:
        return f"D{int(total_minutes // _DAY_MIN)}"
    if total_minutes >= _HOUR_MIN and total_minutes % _HOUR_MIN == 0:
        return f"H{int(total_minutes // _HOUR_MIN)}"

    n_min = round(total_minutes)
    if n_min < 1:
        raise ValueError(
            f"Bar interval {interval} is sub-minute; not supported by canonical labels"
        )
    return f"M{n_min}"
