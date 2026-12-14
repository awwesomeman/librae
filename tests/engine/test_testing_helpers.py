"""Tests for third-party integration conformance helpers."""

from __future__ import annotations

from collections.abc import Callable

import numpy as np
import pandas as pd
import pytest
from librae.testing import validate_feature_causality, validate_feature_warmup


def _bars(periods: int = 120) -> pd.DataFrame:
    rng = np.random.default_rng(7)
    close = 100 * np.cumprod(1 + rng.normal(0, 0.01, periods))
    index = pd.date_range("2026-01-01", periods=periods, freq="h", tz="UTC")
    return pd.DataFrame({"close": close, "volume": rng.uniform(1, 10, periods)}, index=index)


def _panel(periods: int = 120) -> pd.DataFrame:
    return pd.concat(
        {"AAA": _bars(periods), "BBB": _bars(periods) * 2},
        names=["symbol", "datetime"],
    )


def _with(column: Callable[[pd.Series], pd.Series]) -> Callable[[pd.DataFrame], pd.DataFrame]:
    def feature_fn(df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        out["feature"] = column(out["close"])
        return out

    return feature_fn


@pytest.mark.parametrize(
    "column",
    [
        lambda close: close.rolling(10).mean(),
        lambda close: close.ewm(span=10).mean(),
        lambda close: close.pct_change(),
        lambda close: close.shift(1),
        lambda close: (close > close.rolling(5).mean()).astype(object),
    ],
    ids=["rolling", "ewm", "pct_change", "shift_back", "object"],
)
def test_validate_feature_causality_accepts_causal_features(
    column: Callable[[pd.Series], pd.Series],
) -> None:
    validate_feature_causality(_with(column), _bars())


@pytest.mark.parametrize(
    "column",
    [
        lambda close: close.shift(-1),
        lambda close: close.rolling(10).mean().bfill(),
        lambda close: close.rolling(5, center=True).mean(),
        lambda close: (close - close.mean()) / close.std(),
        lambda close: (close > close.mean()).map({True: "hi", False: "lo"}),
    ],
    ids=["shift_forward", "bfill", "centered", "zscore", "non_numeric"],
)
def test_validate_feature_causality_rejects_look_ahead(
    column: Callable[[pd.Series], pd.Series],
) -> None:
    with pytest.raises(ValueError, match=r"'feature'.*cut at"):
        validate_feature_causality(_with(column), _bars())


def _signal_inputs_of(zscore: Callable[[pd.Series], pd.Series]):
    def feature_fn(df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        out["zscore"] = zscore(out["close"])
        out["signal_inputs"] = out[["zscore"]].to_dict("records")
        return out

    return feature_fn


def _rolling_zscore(close: pd.Series) -> pd.Series:
    return (close - close.rolling(20).mean()) / close.rolling(20).std()


def test_signal_inputs_from_a_rolling_feature_are_causal() -> None:
    """The documented one-liner carries the rolling window's warm-up NaN and
    float noise into dicts; neither is look-ahead."""
    validate_feature_causality(_signal_inputs_of(_rolling_zscore), _bars())


def test_signal_inputs_holding_a_future_value_are_rejected() -> None:
    def leaking(df: pd.DataFrame) -> pd.DataFrame:
        out = _signal_inputs_of(_rolling_zscore)(df)
        out["signal_inputs"] = [{"next_close": value} for value in out["close"].shift(-1)]
        return out

    with pytest.raises(ValueError, match=r"'signal_inputs'.*cut at"):
        validate_feature_causality(leaking, _bars())


def test_validate_feature_causality_names_timestamp_and_only_leaking_columns() -> None:
    def feature_fn(df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        out["causal"] = out["close"].shift(1)
        out["future"] = out["close"].shift(-1)
        return out

    bars = _bars()
    with pytest.raises(ValueError) as caught:
        validate_feature_causality(feature_fn, bars, cuts=1)

    message = str(caught.value)
    assert "['future']" in message
    assert "causal" not in message
    assert str(bars.index[-2]) in message


def test_validate_feature_causality_rejects_rows_or_columns_that_depend_on_later_bars() -> None:
    def drops_rows(df: pd.DataFrame) -> pd.DataFrame:
        return df.assign(future=df["close"].shift(-1)).dropna()

    def adds_column(df: pd.DataFrame) -> pd.DataFrame:
        return df.assign(late=1.0) if len(df) == 120 else df.copy()

    with pytest.raises(ValueError, match="rows"):
        validate_feature_causality(drops_rows, _bars())
    with pytest.raises(ValueError, match=r"columns.*'late'"):
        validate_feature_causality(adds_column, _bars())


def test_validate_feature_causality_cuts_panel_symbols_at_same_timestamp() -> None:
    def per_symbol(shift: int) -> Callable[[pd.DataFrame], pd.DataFrame]:
        def feature_fn(df: pd.DataFrame) -> pd.DataFrame:
            out = df.copy()
            out["feature"] = out.groupby(level="symbol")["close"].shift(shift)
            return out

        return feature_fn

    validate_feature_causality(per_symbol(1), _panel())
    with pytest.raises(ValueError, match=r"\('AAA', Timestamp"):
        validate_feature_causality(per_symbol(-1), _panel())


def test_validate_feature_causality_does_not_mutate_bars() -> None:
    def mutating(df: pd.DataFrame) -> pd.DataFrame:
        df["close"] = df["close"].rolling(3).mean()
        return df

    bars = _bars()
    original = bars.copy()

    validate_feature_causality(mutating, bars)

    pd.testing.assert_frame_equal(bars, original)


@pytest.mark.parametrize(
    "bars,cuts,match",
    [
        (_bars(6), 5, "at least 7 timestamps"),
        (_bars(), 0, "cuts must be positive"),
        (_bars().reset_index(drop=True), 5, "DatetimeIndex"),
        (pd.concat([_bars(), _bars()]), 5, "unique"),
    ],
    ids=["too_short", "no_cuts", "bad_index", "duplicates"],
)
def test_validate_feature_causality_rejects_unusable_input(
    bars: pd.DataFrame,
    cuts: int,
    match: str,
) -> None:
    with pytest.raises(ValueError, match=match):
        validate_feature_causality(_with(lambda close: close), bars, cuts=cuts)


def test_validate_feature_causality_requires_frame_output() -> None:
    with pytest.raises(TypeError, match="DataFrame"):
        validate_feature_causality(lambda df: df["close"], _bars())  # type: ignore[arg-type,return-value]


def test_validate_feature_causality_requires_unique_output_columns() -> None:
    def feature_fn(df: pd.DataFrame) -> pd.DataFrame:
        return pd.concat([df, df[["close"]]], axis=1)

    with pytest.raises(ValueError, match=r"unique.*\['close'\]"):
        validate_feature_causality(feature_fn, _bars())


def _wilder_rsi(close: pd.Series, periods: int = 14) -> pd.Series:
    change = close.diff()
    gain = change.clip(lower=0).ewm(alpha=1 / periods, adjust=False).mean()
    loss = (-change.clip(upper=0)).ewm(alpha=1 / periods, adjust=False).mean()
    return 100 - 100 / (1 + gain / loss)


@pytest.mark.parametrize(
    "column,warmup_periods",
    [
        (lambda close: close.rolling(10).mean(), 10),
        (lambda close: close.pct_change(), 2),
        (lambda close: close.ewm(span=10).mean(), 400),
        (_wilder_rsi, 720),
    ],
    ids=["rolling_fits", "pct_change", "ewm_converged", "wilder_rsi_converged"],
)
def test_validate_feature_warmup_accepts_features_the_window_reproduces(
    column: Callable[[pd.Series], pd.Series],
    warmup_periods: int,
) -> None:
    validate_feature_warmup(_with(column), _bars(800), warmup_periods)


@pytest.mark.parametrize(
    "column,warmup_periods",
    [
        (lambda close: close.rolling(30).mean(), 20),
        (lambda close: close.ewm(span=50).mean(), 60),
        (_wilder_rsi, 30),
        (lambda close: close.pct_change().cumsum(), 720),
        (lambda close: close.expanding().mean(), 720),
    ],
    ids=["rolling_too_long", "ewm_short_warmup", "wilder_rsi_short_warmup", "cumsum", "expanding"],
)
def test_validate_feature_warmup_rejects_features_that_need_older_bars(
    column: Callable[[pd.Series], pd.Series],
    warmup_periods: int,
) -> None:
    with pytest.raises(ValueError, match=rf"'feature'.*last {warmup_periods} bars"):
        validate_feature_warmup(_with(column), _bars(800), warmup_periods)


def test_validate_feature_warmup_names_only_the_columns_that_differ() -> None:
    def feature_fn(df: pd.DataFrame) -> pd.DataFrame:
        out = df.copy()
        out["window"] = out["close"].rolling(5).mean()
        out["running"] = out["close"].cumsum()
        return out

    with pytest.raises(ValueError) as caught:
        validate_feature_warmup(feature_fn, _bars(), 20)

    message = str(caught.value)
    assert "['running']" in message
    assert "window" not in message.split("differ")[0]


def test_validate_feature_warmup_windows_panel_symbols_separately() -> None:
    def per_symbol(window: int) -> Callable[[pd.DataFrame], pd.DataFrame]:
        def feature_fn(df: pd.DataFrame) -> pd.DataFrame:
            out = df.copy()
            out["feature"] = out.groupby(level="symbol")["close"].transform(
                lambda close: close.rolling(window).mean()
            )
            return out

        return feature_fn

    validate_feature_warmup(per_symbol(20), _panel(), 20)
    with pytest.raises(ValueError, match=r"\('AAA', Timestamp"):
        validate_feature_warmup(per_symbol(21), _panel(), 20)


@pytest.mark.parametrize(
    "bars,warmup_periods,cuts,match",
    [
        (_bars(20), 20, 5, "more than warmup_periods=20"),
        (_bars(), 0, 5, "warmup_periods must be a positive integer"),
        (_bars(), 20, 0, "cuts must be a positive integer"),
        (_bars(), 20, True, "cuts must be a positive integer"),
        (pd.concat([_bars(), _bars()]), 20, 5, "unique"),
    ],
    ids=["too_short", "no_warmup", "no_cuts", "bool_cuts", "duplicates"],
)
def test_validate_feature_warmup_rejects_unusable_input(
    bars: pd.DataFrame,
    warmup_periods: int,
    cuts: int,
    match: str,
) -> None:
    with pytest.raises(ValueError, match=match):
        validate_feature_warmup(_with(lambda close: close), bars, warmup_periods, cuts=cuts)


def _cumsum_per_symbol(df: pd.DataFrame) -> pd.DataFrame:
    return df.assign(feature=df.groupby(level=0)["close"].cumsum())


def test_validate_feature_warmup_refuses_a_panel_where_no_symbol_outlasts_the_window() -> None:
    """Staggered symbols span more timestamps than the window together, but
    none has a bar with a full window behind it, so nothing would be tested."""
    bars = _bars(800)
    staggered = pd.concat(
        {"AAA": bars.iloc[:400], "BBB": bars.iloc[400:]},
        names=["symbol", "datetime"],
    )

    with pytest.raises(ValueError, match="no symbol in bars has more than warmup_periods=500"):
        validate_feature_warmup(_cumsum_per_symbol, staggered, 500)


def test_validate_feature_warmup_cuts_where_a_staggered_symbol_outlasts_the_window() -> None:
    bars = _bars(300)
    staggered = pd.concat(
        {"AAA": bars.iloc[:150], "BBB": bars.iloc[100:]},
        names=["symbol", "datetime"],
    )

    with pytest.raises(ValueError, match=r"\('BBB', Timestamp.*last 180 bars"):
        validate_feature_warmup(_cumsum_per_symbol, staggered, 180)


def test_validate_feature_warmup_windows_bars_by_time_not_row_order() -> None:
    reversed_bars = _bars().iloc[::-1]

    validate_feature_warmup(_with(lambda close: close.rolling(5).mean()), reversed_bars, 20)
    with pytest.raises(ValueError, match=r"'feature'.*last 20 bars"):
        validate_feature_warmup(_with(lambda close: close.cumsum()), reversed_bars, 20)


@pytest.mark.parametrize(
    "names",
    [[None, "datetime"], ["datetime"]],
    ids=["unnamed_symbol_level", "datetime_level_only"],
)
def test_validate_feature_warmup_accepts_any_symbol_levels(names: list[str | None]) -> None:
    bars = _bars()
    if len(names) == 1:
        bars.index = pd.MultiIndex.from_arrays([bars.index], names=names)
    else:
        bars = pd.concat({"AAA": bars, "BBB": bars * 2}, names=names)

    def rolling(df: pd.DataFrame) -> pd.DataFrame:
        keys = df.index.get_level_values(0) if len(names) > 1 else np.zeros(len(df))
        return df.assign(feature=df["close"].groupby(keys).transform(lambda c: c.rolling(5).mean()))

    def running(df: pd.DataFrame) -> pd.DataFrame:
        keys = df.index.get_level_values(0) if len(names) > 1 else np.zeros(len(df))
        return df.assign(feature=df["close"].groupby(keys).cumsum())

    validate_feature_warmup(rolling, bars, 20)
    with pytest.raises(ValueError, match=r"'feature'.*last 20 bars"):
        validate_feature_warmup(running, bars, 20)


@pytest.mark.parametrize(
    "drop",
    [
        lambda out: out.iloc[0:0],
        lambda out: out.set_axis(out.index + pd.Timedelta("30min")),
    ],
    ids=["no_rows", "off_grid_rows"],
)
def test_validate_feature_warmup_requires_a_row_at_each_cut(
    drop: Callable[[pd.DataFrame], pd.DataFrame],
) -> None:
    def feature_fn(df: pd.DataFrame) -> pd.DataFrame:
        return drop(df.assign(feature=df["close"].cumsum()))

    with pytest.raises(ValueError, match="returns no row at"):
        validate_feature_warmup(feature_fn, _bars(), 20)
