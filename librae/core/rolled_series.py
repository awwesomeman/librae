"""A rolled futures series: per-contract bars spliced on the product's schedule.

The series is each held contract's raw bars, so every price the engine uses is
a traded one. ``contract`` names each bar's contract and
``previous_contract_open`` gives, on the first bar of each new contract, the
expiring contract's price at that bar's open: the pair of prices a roll
trades at.

Features may read the series adjusted additively by the roll spreads, but
only back to the contract held at the decision: adjusting the whole sample to
its last contract carries every later roll into earlier values, which a live
run could not know. The adjustment is additive because futures P&L is linear
in points.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date, datetime
from math import isfinite

import numpy as np
import pandas as pd

from librae.config.symbols import get_product
from librae.core.market_data import CONTRACT_COLUMN, PREVIOUS_CONTRACT_OPEN_COLUMN
from librae.core.trading_calendar import (
    execution_session_label,
    previous_session,
    session_bounds,
    session_labels,
    sessions_in_range,
)
from librae.core.utils import validate_contract_month

_PRICE_COLUMNS = ("open", "high", "low", "close")


def splice_contract_bars(
    bars_by_contract: Mapping[str, pd.DataFrame], product: str
) -> pd.DataFrame:
    """Stitch per-contract bars into ``product``'s rolled series, on its roll schedule.

    Each bar comes from the contract the schedule holds on the bar's session,
    so the series switches at the first bar of a roll session in every
    ``session_mode`` and timeframe up to a session. Frames of contracts the
    schedule never holds over the bars' range are ignored. Each bar's session
    is labelled in Python, about 12 µs a bar: fine for D1 and H1, to be
    vectorised before years of M1 bars.

    Args:
        bars_by_contract: One frame per dated contract, keyed by its name,
            ``<product><YYYYMM>`` (for example ``"TX202701"``), with an
            ``open`` column and a timezone-aware ``DatetimeIndex`` of bar
            starts.
        product: A built-in product with a roll schedule, such as ``"TX"``.

    Returns:
        The bars by start time, with ``contract`` on every bar and
        ``previous_contract_open`` on each switch bar (NaN elsewhere).

    Raises:
        ValueError: A malformed contract name or frame; no bar in a session
            holding its contract; a contract the schedule holds between the
            first and last bar with no bar; a switch away from the first bar
            of its roll session, where the new contract's bars have a gap; or
            a switch bar without a positive open on either contract.
    """
    spec = get_product(product)
    if spec.roll_schedule is None or spec.calendar_id is None:
        raise ValueError(f"product {product!r} has no roll schedule")
    frames = {
        contract: _contract_frame(contract, frame, product)
        for contract, frame in bars_by_contract.items()
    }
    held_by_session: dict[date, str] = {}
    labels_by_contract: dict[str, pd.Series] = {}
    pieces = []
    for contract, frame in frames.items():
        labels = pd.Series(session_labels(frame.index, spec.calendar_id), index=frame.index)
        labels_by_contract[contract] = labels
        for label in set(labels) - held_by_session.keys():
            held_by_session[label] = spec.rolled_contract(label)
        held = labels.map(held_by_session).to_numpy()
        piece = frame[held == contract]
        if not piece.empty:
            pieces.append(piece.assign(**{CONTRACT_COLUMN: contract}))
    if not pieces:
        raise ValueError(f"no bar of {sorted(frames)} falls in a session that holds its contract")
    spliced = pd.concat(pieces).sort_index()

    first, last = session_labels(spliced.index[[0, -1]], spec.calendar_id)
    present = set(spliced[CONTRACT_COLUMN])
    missing = sorted(
        {
            spec.rolled_contract(session)
            for session in sessions_in_range(first, last, spec.calendar_id)
        }
        - present
    )
    if missing:
        raise ValueError(
            f"the {product} schedule holds {missing} between {first.isoformat()} and "
            f"{last.isoformat()}, but no bar of {'it' if len(missing) == 1 else 'them'} "
            "falls in those sessions"
        )

    contracts = spliced[CONTRACT_COLUMN]
    previous = contracts.shift()
    previous_open = pd.Series(np.nan, index=spliced.index, dtype=float)
    for position in np.flatnonzero((contracts != previous).to_numpy()[1:]) + 1:
        start = spliced.index[position]
        expiring, following = previous.iloc[position], contracts.iloc[position]
        _require_switch_on_schedule(
            spec.rolled_contract,
            spec.calendar_id,
            start,
            labels_by_contract[following][start],
            labels_by_contract[expiring],
            expiring,
            following,
        )
        if not _is_price(spliced["open"].iloc[position]):
            raise ValueError(
                f"{following} has no positive open at {start.isoformat()}, its first bar in "
                "the rolled series; that open is the roll's open price"
            )
        expiring_bars = frames[expiring]
        price = expiring_bars.at[start, "open"] if start in expiring_bars.index else None
        if not _is_price(price):
            raise ValueError(
                f"{expiring} has no positive open at {start.isoformat()}, where the series "
                f"switches to {following}; that open is the roll's close price"
            )
        previous_open.iloc[position] = float(price)
    return spliced.assign(**{PREVIOUS_CONTRACT_OPEN_COLUMN: previous_open})


def validate_rolled_bars(bars: pd.DataFrame, product: str) -> None:
    """Refuse bars of a rolled series that leave ``product``'s schedule.

    Every bar names the contract the schedule holds on its session, and
    ``previous_contract_open`` is positive and finite on each bar where the
    contract changes and missing on every other; the first bar may or may not
    be a switch. A window without a switch may leave the column out. The
    engine checks a rolled symbol's bars with it, as ``splice_contract_bars``
    builds them.

    Raises:
        ValueError: naming the first bar that breaks the rule.
    """
    spec = get_product(product)
    if spec.roll_schedule is None or spec.calendar_id is None:
        raise ValueError(f"product {product!r} has no roll schedule")
    if CONTRACT_COLUMN not in bars.columns:
        raise ValueError(f"a rolled series needs a {CONTRACT_COLUMN!r} column")
    held: dict[date, str] = {}
    for ts, contract, session in zip(
        bars.index,
        bars[CONTRACT_COLUMN],
        session_labels(pd.DatetimeIndex(bars.index), spec.calendar_id),
        strict=True,
    ):
        if session not in held:
            held[session] = spec.rolled_contract(session)
        if contract != held[session]:
            raise ValueError(
                f"the bar at {pd.Timestamp(ts).isoformat()} names {CONTRACT_COLUMN} "
                f"{contract!r}, but the {product} schedule holds {held[session]!r} on its "
                f"{session.isoformat()} session"
            )
    if PREVIOUS_CONTRACT_OPEN_COLUMN not in bars.columns:
        bars = bars.assign(**{PREVIOUS_CONTRACT_OPEN_COLUMN: np.nan})
    _previous_contract_open(bars)


def on_switch_session(starts: pd.DatetimeIndex, product: str) -> np.ndarray:
    """Whether each bar starting at ``starts`` is in a switch session of
    ``product``'s rolled series: the first session holding a new contract."""
    spec = get_product(product)
    if spec.roll_schedule is None or spec.calendar_id is None:
        raise ValueError(f"product {product!r} has no roll schedule")
    calendar_id = spec.calendar_id
    sessions = session_labels(starts, calendar_id)
    switching = {
        session: spec.roll_schedule(session)
        != spec.roll_schedule(previous_session(session, calendar_id))
        for session in set(sessions)
    }
    return np.array([switching[session] for session in sessions], dtype=bool)


def contract_end(contract: str, held_from: datetime, held_to: datetime) -> pd.Timestamp | None:
    """When a rolled series left ``contract``, as events name it, while a position held it.

    That is the start of the first session, from ``held_from`` through ``held_to``, on which the
    series holds another contract: its bars from there on do not price the position. None if
    the series held ``contract`` throughout.
    """
    spec = get_product(contract[:-6])
    if spec.calendar_id is None:
        raise ValueError(f"product {spec.product!r} has no roll schedule")
    first, last = (execution_session_label(at, spec.calendar_id) for at in (held_from, held_to))
    for session in sessions_in_range(first, last, spec.calendar_id):
        if spec.rolled_contract(session) != contract:
            return session_bounds(session, spec.calendar_id)[0]
    return None


def roll_offset(bars: pd.DataFrame) -> pd.Series:
    """Sum of the roll spreads up to each bar of a rolled series.

    A switch bar's spread is its ``open`` minus ``previous_contract_open``.
    ``bars[price] - roll_offset(bars)`` is the forward-adjusted series, true to
    the contract held before the first switch in ``bars``: point-in-time, but
    its level depends on where ``bars`` starts, so only its differences are
    comparable between windows.
    """
    previous_open = _previous_contract_open(bars)
    spread = (bars["open"] - previous_open).where(previous_open.notna(), 0.0)
    return spread.cumsum().rename("roll_offset")


def adjust_to_held_contract(bars: pd.DataFrame) -> pd.DataFrame:
    """The price columns of a rolled series adjusted to the contract of its last bar.

    A bar's prices move by the spreads of the rolls after it, up to the last
    bar: ``raw(t') + offset(t) - offset(t')``. On a window that ends at a
    decision bar, this is the series as the contract held at the decision
    sees it, uses no later bar, and does not depend on where the window
    starts. Applied once to a whole sample, it is the look-ahead to avoid.
    Other columns are returned unchanged.
    """
    offset = roll_offset(bars)
    shift = offset.iloc[-1] - offset if len(offset) else offset
    adjusted = bars.copy()
    for column in _PRICE_COLUMNS:
        if column in adjusted.columns:
            adjusted[column] = bars[column] + shift
    return adjusted


def _contract_frame(contract: object, frame: pd.DataFrame, product: str) -> pd.DataFrame:
    month = contract[len(product) :] if isinstance(contract, str) else None
    try:
        valid = contract == f"{product}{validate_contract_month(month)}"
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(
            f"contract {contract!r} is not named <product><YYYYMM>, as {product}202701"
        )
    if not isinstance(frame.index, pd.DatetimeIndex) or frame.index.tz is None:
        raise ValueError(f"{contract} bars need a timezone-aware DatetimeIndex of bar starts")
    if not frame.index.is_unique:
        raise ValueError(f"{contract} bars repeat a timestamp")
    if "open" not in frame.columns:
        raise ValueError(f"{contract} bars have no 'open' column")
    if PREVIOUS_CONTRACT_OPEN_COLUMN in frame.columns:
        raise ValueError(f"{contract} bars already carry {PREVIOUS_CONTRACT_OPEN_COLUMN!r}")
    if CONTRACT_COLUMN in frame.columns and not (frame[CONTRACT_COLUMN] == contract).all():
        raise ValueError(f"{contract} bars name another contract in {CONTRACT_COLUMN!r}")
    return frame.sort_index()


def _previous_contract_open(bars: pd.DataFrame) -> pd.Series:
    """``previous_contract_open``, checked to mark the bars where ``contract`` changes."""
    for column in ("open", CONTRACT_COLUMN, PREVIOUS_CONTRACT_OPEN_COLUMN):
        if column not in bars.columns:
            raise ValueError(f"a rolled series needs a {column!r} column")
    if not bars.index.is_monotonic_increasing or not bars.index.is_unique:
        raise ValueError("a rolled series' bars must be in time order, one per timestamp")
    contracts = bars[CONTRACT_COLUMN]
    if contracts.isna().any():
        raise ValueError(f"a rolled series names a {CONTRACT_COLUMN!r} on every bar")
    previous_open = bars[PREVIOUS_CONTRACT_OPEN_COLUMN].astype(float)
    switches = (contracts != contracts.shift()).to_numpy()
    marked = previous_open.notna().to_numpy()
    # The first bar may or may not be a switch: the window can start anywhere.
    misplaced = np.flatnonzero(switches[1:] != marked[1:]) + 1
    if len(misplaced):
        raise ValueError(
            f"{PREVIOUS_CONTRACT_OPEN_COLUMN!r} must be set on exactly the bars where "
            f"{CONTRACT_COLUMN!r} changes; bar {bars.index[misplaced[0]]} breaks this"
        )
    for column, values in (
        (PREVIOUS_CONTRACT_OPEN_COLUMN, previous_open[marked]),
        ("open", bars["open"][marked].astype(float)),
    ):
        if not np.all(np.isfinite(values) & (values > 0)):
            raise ValueError(f"{column!r} must be positive and finite on every switch bar")
    return previous_open


def _is_price(value: object) -> bool:
    try:
        price = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    return isfinite(price) and price > 0


def _require_switch_on_schedule(
    rolled_contract: Callable[[date], str],
    calendar_id: str,
    start: pd.Timestamp,
    session: date,
    expiring_labels: pd.Series,
    expiring: str,
    following: str,
) -> None:
    """Refuse a switch the schedule did not put there: a gap in the new
    contract's bars would move the roll to a later bar."""
    earlier = expiring_labels[expiring_labels.index < start]
    since = earlier.iloc[-1] if len(earlier) else session
    scheduled = next(
        day
        for day in sessions_in_range(since, session, calendar_id)
        if rolled_contract(day) == following
    )
    if scheduled != session:
        raise ValueError(
            f"{following} has no bar in the {scheduled.isoformat()} session, where the "
            f"schedule switches to it; the series would roll at {start.isoformat()} instead"
        )
    dropped = earlier[earlier == session]
    if len(dropped):
        raise ValueError(
            f"{expiring} has bars in the {session.isoformat()} session from "
            f"{dropped.index[0].isoformat()} on, before {following}'s first bar at "
            f"{start.isoformat()}; the series switches at that session's first bar"
        )
