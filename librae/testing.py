"""Offline conformance helpers for integrations and caller feature functions."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from numbers import Real

import numpy as np
import pandas as pd
from pandas.api.types import is_numeric_dtype


def validate_feature_causality(
    feature_fn: Callable[[pd.DataFrame], pd.DataFrame],
    bars: pd.DataFrame,
    *,
    cuts: int = 5,
    rtol: float = 1e-9,
    atol: float = 1e-12,
) -> None:
    """Raise when a caller feature function's rows depend on later bars.

    ``feature_fn`` is rerun on ``bars`` cut at ``cuts`` timestamps spread from
    the second to the second-to-last; each prefix's output must match the same
    rows of the full-history output. This catches look-ahead such as
    ``shift(-n)``, ``bfill``, centered windows, and full-sample statistics.
    ``bars`` is a ``DatetimeIndex`` frame or a ``(symbol, datetime)`` panel cut
    at the same instant for every symbol. Passing is evidence on this sample,
    not proof.
    """
    if cuts < 1:
        raise ValueError("cuts must be positive")
    timestamps = _row_timestamps(bars, "bars")
    if not bars.index.is_unique:
        raise ValueError("bars index must be unique")
    distinct = timestamps.unique().sort_values()
    if len(distinct) < cuts + 2:
        raise ValueError(f"bars need at least {cuts + 2} timestamps for {cuts} cuts")

    full = _features(feature_fn, bars)
    full_timestamps = _row_timestamps(full, "feature_fn output")
    positions = np.unique(np.linspace(len(distinct) - 2, 1, cuts).round().astype(int))
    for cut in distinct[positions]:
        prefix = _features(feature_fn, bars[timestamps <= cut])
        _require_same_rows(prefix, full[full_timestamps <= cut], cut, rtol=rtol, atol=atol)


def validate_feature_warmup(
    feature_fn: Callable[[pd.DataFrame], pd.DataFrame],
    bars: pd.DataFrame,
    warmup_periods: int,
    *,
    cuts: int = 5,
    rtol: float = 1e-9,
    atol: float = 1e-12,
) -> None:
    """Raise when a bar's features differ between full history and its warmup window.

    A backtest is given features computed once over the whole history; sim
    and live compute each bar's features from that bar's last
    ``warmup_periods`` bars. At ``cuts`` bars spread from the first with a
    full window to the last, ``feature_fn`` on the window ending there must
    reproduce the full-history row. Fixed windows pass once they fit in
    ``warmup_periods``; features with unbounded memory (EMA, Wilder
    smoothing, cumulative or expanding statistics) pass only when the window
    covers their convergence within the tolerance. ``bars`` is a
    ``DatetimeIndex`` frame or a ``(symbol, datetime)`` panel, windowed per
    symbol. Passing is evidence on this sample, not proof.
    """
    if (
        isinstance(warmup_periods, bool)
        or not isinstance(warmup_periods, int)
        or warmup_periods < 1
    ):
        raise ValueError("warmup_periods must be a positive integer")
    if cuts < 1:
        raise ValueError("cuts must be positive")
    timestamps = _row_timestamps(bars, "bars")
    if not bars.index.is_unique:
        raise ValueError("bars index must be unique")
    distinct = timestamps.unique().sort_values()
    if len(distinct) <= warmup_periods:
        raise ValueError(f"bars need more than warmup_periods={warmup_periods} timestamps")

    full = _features(feature_fn, bars)
    full_timestamps = _row_timestamps(full, "feature_fn output")
    positions = np.unique(np.linspace(len(distinct) - 1, warmup_periods, cuts).round().astype(int))
    for cut in distinct[positions]:
        prefix = bars[timestamps <= cut]
        if isinstance(prefix.index, pd.MultiIndex):
            symbol_levels = [name for name in prefix.index.names if name != "datetime"]
            window = prefix.groupby(level=symbol_levels, group_keys=False).tail(warmup_periods)
        else:
            window = prefix.tail(warmup_periods)
        windowed = _features(feature_fn, window)
        windowed = windowed[_row_timestamps(windowed, "feature_fn output") == cut]
        expected = full[full_timestamps == cut]
        if extra_columns := sorted(set(windowed.columns) ^ set(expected.columns), key=str):
            raise ValueError(
                f"feature_fn columns {extra_columns} at {cut} differ between the full "
                f"history and its last {warmup_periods} bars"
            )
        if len(windowed.index.symmetric_difference(expected.index)):
            raise ValueError(
                f"feature_fn rows at {cut} differ between the full history and its last "
                f"{warmup_periods} bars"
            )
        if difference := _first_difference(windowed, expected, rtol=rtol, atol=atol):
            columns, first = difference
            raise ValueError(
                f"feature_fn columns {columns} at {first} differ between the full history "
                f"and its last {warmup_periods} bars; raise warmup_periods to cover their "
                "memory or bound it in the feature"
            )


def _row_timestamps(frame: pd.DataFrame, label: str) -> pd.DatetimeIndex:
    index = frame.index
    if isinstance(index, pd.MultiIndex) and "datetime" in index.names:
        index = index.get_level_values("datetime")
    if not isinstance(index, pd.DatetimeIndex):
        raise ValueError(f"{label} must use a DatetimeIndex or a (symbol, datetime) MultiIndex")
    return index


def _features(
    feature_fn: Callable[[pd.DataFrame], pd.DataFrame],
    bars: pd.DataFrame,
) -> pd.DataFrame:
    output = feature_fn(bars.copy())
    if not isinstance(output, pd.DataFrame):
        raise TypeError("feature_fn must return a pandas DataFrame")
    if duplicated := output.columns[output.columns.duplicated()].unique().tolist():
        raise ValueError(f"feature_fn output columns must be unique; duplicated: {duplicated}")
    return output


def _require_same_rows(
    prefix: pd.DataFrame,
    expected: pd.DataFrame,
    cut: pd.Timestamp,
    *,
    rtol: float,
    atol: float,
) -> None:
    extra_columns = sorted(set(prefix.columns) ^ set(expected.columns), key=str)
    if extra_columns:
        raise ValueError(f"feature_fn columns {extra_columns} depend on bars after cut at {cut}")
    if len(prefix.index.symmetric_difference(expected.index)):
        raise ValueError(f"feature_fn rows depend on bars after cut at {cut}")

    if difference := _first_difference(prefix, expected, rtol=rtol, atol=atol):
        columns, first = difference
        raise ValueError(
            f"feature_fn columns {columns} at {first} differ from the full-history "
            f"output when bars are cut at {cut}"
        )


def _first_difference(
    actual: pd.DataFrame,
    expected: pd.DataFrame,
    *,
    rtol: float,
    atol: float,
) -> tuple[list[object], object] | None:
    """The columns that differ and the earliest differing row, or None."""
    expected = expected.reindex(actual.index)
    differs = pd.DataFrame(
        {
            column: _differs(actual[column], expected[column], rtol=rtol, atol=atol)
            for column in actual.columns
        },
        index=actual.index,
    )
    rows = differs.any(axis=1).to_numpy()
    if not rows.any():
        return None
    columns = [column for column in actual.columns if differs[column].any()]
    timestamps = _row_timestamps(actual, "feature_fn output")[rows]
    return columns, actual.index[rows][timestamps.argmin()]


def _differs(actual: pd.Series, expected: pd.Series, *, rtol: float, atol: float) -> np.ndarray:
    if is_numeric_dtype(actual) and is_numeric_dtype(expected):
        return ~np.isclose(
            actual.to_numpy(dtype=float, na_value=np.nan),
            expected.to_numpy(dtype=float, na_value=np.nan),
            rtol=rtol,
            atol=atol,
            equal_nan=True,
        )
    same = [
        _same_cell(left, right, rtol=rtol, atol=atol)
        for left, right in zip(actual.to_numpy(), expected.to_numpy(), strict=True)
    ]
    return ~np.array(same, dtype=bool)


def _same_cell(left: object, right: object, *, rtol: float, atol: float) -> bool:
    """Compare object cells as numeric columns are: numbers within tolerance,
    missing equal to missing, recursing into dicts such as ``signal_inputs``,
    whose warm-up NaN must not read as look-ahead."""
    left_missing, right_missing = _is_missing(left), _is_missing(right)
    if left_missing or right_missing:
        return left_missing and right_missing
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return left.keys() == right.keys() and all(
            _same_cell(left[key], right[key], rtol=rtol, atol=atol) for key in left
        )
    if _is_number(left) and _is_number(right):
        return bool(np.isclose(float(left), float(right), rtol=rtol, atol=atol))
    try:
        return bool(left == right)
    except (TypeError, ValueError):
        return False


def _is_missing(value: object) -> bool:
    if value is None or value is pd.NA or value is pd.NaT:
        return True
    return isinstance(value, float | np.floating) and bool(np.isnan(value))


def _is_number(value: object) -> bool:
    return isinstance(value, Real) and not isinstance(value, bool | np.bool_)
