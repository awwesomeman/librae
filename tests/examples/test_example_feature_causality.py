"""Every bundled example's prepare_signals must not read later bars."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial

import pandas as pd
import pytest
from examples.multi_leg_spread import run as multi_leg_spread
from examples.multi_leg_spread.strategy import prepare_signals as prepare_spread
from examples.simple_sma import run as simple_sma
from examples.simple_sma.strategy import prepare_signals as prepare_sma
from librae.testing import validate_feature_causality


@pytest.mark.parametrize(
    "feature_fn,make_bars",
    [
        (
            prepare_sma,
            lambda: simple_sma.synthetic_history(
                "BTCUSDT",
                "H1",
                datetime(2024, 1, 1, tzinfo=UTC),
                datetime(2024, 1, 21, tzinfo=UTC),
                history_periods=60,
                session_mode="extended",
            ).set_index("ts"),
        ),
        (
            partial(prepare_spread, near_symbol="SPREAD_NEAR", far_symbol="SPREAD_FAR"),
            lambda: multi_leg_spread._make_panel(["SPREAD_NEAR", "SPREAD_FAR"], "XNYS"),
        ),
    ],
    ids=["simple_sma", "multi_leg_spread"],
)
def test_example_features_are_causal(
    feature_fn: Callable[[pd.DataFrame], pd.DataFrame],
    make_bars: Callable[[], pd.DataFrame],
) -> None:
    validate_feature_causality(feature_fn, make_bars(), cuts=10)
