"""Position-lifecycle and trade excursion metric contracts."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
import pytest
from librae.backtest.schema import PositionEventRecord
from librae.core.metrics import (
    compute_trade_entry_outcomes,
    compute_trade_lifecycle_outcomes,
    summarize_trade_entry_outcomes,
    summarize_trade_lifecycle_outcomes,
)

from tests.trade_excursion_contract import (
    SESSION_BARS,
    SESSION_CASES,
    TRADE_EXCURSION_CASES,
    as_parameters,
    session_time,
    trade_excursion_bars,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _event(
    event_id: str,
    hour: int,
    event_type: str,
    *,
    symbol: str = "X",
    side: str = "long",
    fill_quantity: float = 1.0,
    price: float = 100.0,
    entry_price: float = 100.0,
    remaining_quantity: float = 1.0,
    realized_pnl: float | None = None,
    periods_held: int | None = None,
) -> PositionEventRecord:
    return PositionEventRecord(
        event_id=event_id,
        ts=T0 + timedelta(hours=hour),
        account_id="default",
        currency="USD",
        symbol=symbol,
        side=side,
        event_type=event_type,
        fill_quantity=fill_quantity,
        price=price,
        entry_price=entry_price,
        remaining_quantity=remaining_quantity,
        notional=price * fill_quantity,
        realized_pnl=realized_pnl,
        periods_held=periods_held,
    )


def _ohlcv(
    *,
    periods: int = 8,
    base: float = 100.0,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
) -> pd.DataFrame:
    index = pd.date_range(T0, periods=periods, freq="1h")
    high_values = highs or [base] * periods
    low_values = lows or [base] * periods
    close_values = np.clip([base] * periods, low_values, high_values)
    return pd.DataFrame(
        {
            "open": close_values,
            "high": high_values,
            "low": low_values,
            "close": close_values,
        },
        index=index,
    )


def test_trade_outcome_functions_are_public() -> None:
    import librae

    assert librae.compute_trade_lifecycle_outcomes is compute_trade_lifecycle_outcomes
    assert librae.summarize_trade_lifecycle_outcomes is summarize_trade_lifecycle_outcomes
    assert librae.compute_trade_entry_outcomes is compute_trade_entry_outcomes
    assert librae.summarize_trade_entry_outcomes is summarize_trade_entry_outcomes


def test_interleaved_symbols_reconstruct_independent_lifecycles() -> None:
    events = [
        _event("a-open", 0, "open", symbol="A"),
        _event(
            "b-open",
            0,
            "open",
            symbol="B",
            price=200.0,
            entry_price=200.0,
        ),
        _event(
            "a-close",
            3,
            "close",
            symbol="A",
            price=105.0,
            remaining_quantity=0.0,
            realized_pnl=5.0,
            periods_held=3,
        ),
        _event(
            "b-close",
            3,
            "close",
            symbol="B",
            price=190.0,
            entry_price=200.0,
            remaining_quantity=0.0,
            realized_pnl=-10.0,
            periods_held=3,
        ),
    ]
    a = _ohlcv(
        highs=[110, 105, 105, 500, 100, 100, 100, 100], lows=[90, 95, 95, 1, 100, 100, 100, 100]
    )
    b = _ohlcv(
        base=200.0,
        highs=[210, 205, 205, 900, 200, 200, 200, 200],
        lows=[180, 190, 190, 1, 200, 200, 200, 200],
    )

    outcomes = compute_trade_lifecycle_outcomes(events, {"A": a, "B": b})

    assert list(outcomes["symbol"]) == ["A", "B"]
    assert list(outcomes["status"]) == ["complete", "complete"]
    assert np.allclose(outcomes["mfe"], [10.0, 5.0])
    assert np.allclose(outcomes["mae"], [10.0, 10.0])
    assert list(outcomes["net_pnl"]) == [5.0, -10.0]


def test_scale_in_basis_applies_prospectively_and_reductions_aggregate() -> None:
    events = [
        _event(
            "open",
            0,
            "open",
            fill_quantity=2.0,
            remaining_quantity=2.0,
        ),
        _event(
            "add",
            2,
            "add",
            fill_quantity=2.0,
            price=200.0,
            entry_price=150.0,
            remaining_quantity=4.0,
        ),
        _event(
            "reduce-1",
            4,
            "reduce",
            price=180.0,
            entry_price=150.0,
            remaining_quantity=3.0,
            realized_pnl=30.0,
        ),
        _event(
            "reduce-2",
            5,
            "reduce",
            price=160.0,
            entry_price=150.0,
            remaining_quantity=2.0,
            realized_pnl=10.0,
        ),
        _event(
            "close",
            6,
            "close",
            fill_quantity=2.0,
            price=120.0,
            entry_price=150.0,
            remaining_quantity=0.0,
            realized_pnl=-40.0,
            periods_held=6,
        ),
    ]
    frame = _ohlcv(
        highs=[100, 110, 200, 180, 180, 160, 120, 100],
        lows=[100, 90, 200, 105, 180, 105, 120, 100],
    )

    outcome = compute_trade_lifecycle_outcomes(events, {"X": frame}).iloc[0]

    assert outcome["status"] == "complete"
    assert outcome["realized_exits"] == 3
    assert outcome["periods_held"] == 6
    assert np.isclose(outcome["net_pnl"], 0.0)
    assert np.isclose(outcome["mfe"], 100.0)
    # The low of 90 happened under the original 100 basis (10% adverse), not
    # retrospectively under the later 150 basis (40% adverse).
    assert np.isclose(outcome["mae"], 30.0)


@pytest.mark.parametrize(
    ("price", "minutes", "entry_bar_counts"),
    [
        pytest.param(100.0, 0, True, id="at-the-open"),
        # Backtest and sim stamp a limit reached inside the bar with the bar's start too.
        pytest.param(98.0, 0, False, id="limit-inside-the-bar"),
        pytest.param(100.0, 20, False, id="broker-fill-inside-the-bar"),
    ],
)
def test_an_entry_bars_range_counts_only_from_a_fill_at_its_open(
    price: float, minutes: int, entry_bar_counts: bool
) -> None:
    opened = _event("open", 0, "open", side="short", price=price, entry_price=price)
    events = [
        replace(opened, ts=opened.ts + timedelta(minutes=minutes)),
        _event(
            "close",
            3,
            "close",
            side="short",
            price=90.0,
            entry_price=price,
            remaining_quantity=0.0,
            realized_pnl=10.0,
            periods_held=3,
        ),
    ]
    # The exit bar's range never counts: a stop fills inside it.
    frame = _ohlcv(
        highs=[130, 110, 105, 1_000, 100, 100, 100, 100],
        lows=[70, 80, 85, 1, 100, 100, 100, 100],
    )

    lifecycle = compute_trade_lifecycle_outcomes(events, {"X": frame}).iloc[0]
    after_entry = compute_trade_entry_outcomes(events, {"X": frame}, max_periods=2)

    high, low = (130.0, 70.0) if entry_bar_counts else (110.0, 80.0)
    expected = {"mfe": (price - low) / price * 100, "mae": (high - price) / price * 100}
    for column, value in expected.items():
        assert np.isclose(lifecycle[column], value)
        assert np.allclose(after_entry[column], value)
    # The horizon still counts the bars after the entry bar.
    closes = frame["close"].iloc[1:3].to_numpy()
    assert np.allclose(after_entry["forward_return"], (price - closes) / price * 100)


def _trade(entry: tuple[int, float], exit_: tuple[int, float]) -> list[PositionEventRecord]:
    """A long opened and closed at (minutes after T0, price)."""
    opened = _event("open", 0, "open", price=entry[1], entry_price=entry[1])
    closed = _event(
        "close",
        0,
        "close",
        price=exit_[1],
        entry_price=entry[1],
        remaining_quantity=0.0,
        realized_pnl=0.0,
        periods_held=0,
    )
    return [
        replace(opened, ts=T0 + timedelta(minutes=entry[0])),
        replace(closed, ts=T0 + timedelta(minutes=exit_[0])),
    ]


@pytest.mark.parametrize(
    ("entry", "exit_", "rows", "mfe", "mae"), **as_parameters(TRADE_EXCURSION_CASES)
)
def test_excursions_count_every_price_known_to_fall_while_held(
    entry: tuple[int, float],
    exit_: tuple[int, float],
    rows: list[tuple[float, float, float, float]],
    mfe: float,
    mae: float,
) -> None:
    outcome = compute_trade_lifecycle_outcomes(
        _trade(entry, exit_), {"X": trade_excursion_bars(rows)}
    ).iloc[0]

    assert outcome[["mfe", "mae"]].tolist() == pytest.approx([mfe, mae])


@pytest.mark.parametrize(("entry", "exit_", "mfe", "mae"), **as_parameters(SESSION_CASES))
def test_excursions_go_by_the_bars_given_where_a_session_ends_in_a_short_one(
    entry: tuple[str, float], exit_: tuple[str, float], mfe: float, mae: float
) -> None:
    opened, closed = _trade((0, entry[1]), (0, exit_[1]))
    fills = [
        replace(opened, ts=session_time(entry[0]).to_pydatetime()),
        replace(closed, ts=session_time(exit_[0]).to_pydatetime()),
    ]
    outcome = compute_trade_lifecycle_outcomes(fills, {"X": SESSION_BARS.set_index("ts")}).iloc[0]

    assert outcome[["mfe", "mae"]].tolist() == pytest.approx([mfe, mae])


def test_entry_outcomes_count_the_close_of_a_bar_filled_inside() -> None:
    # A limit at 95 in a bar that closes at 92; the next bar stays at 95 to 96.
    bars = trade_excursion_bars([(100, 101, 90, 92), (95, 96, 95, 96)])
    outcome = compute_trade_entry_outcomes(
        _trade((0, 95.0), (60, 96.0)), {"X": bars}, max_periods=1
    ).iloc[0]

    assert outcome["forward_return"] == pytest.approx(100 / 95)
    assert outcome[["mfe", "mae"]].tolist() == pytest.approx([100 / 95, 300 / 95])


def test_an_add_inside_a_bar_splits_it_between_the_two_bases() -> None:
    events = [
        _event("open", 0, "open"),
        _event("add", 1, "add", price=90.0, entry_price=95.0, remaining_quantity=2.0),
    ]
    events[1] = replace(events[1], ts=events[1].ts + timedelta(minutes=20))
    # The add's bar opens at 112, 12% over the first basis, and closes at 76, 20% under the
    # second. When it reached 150 and 60 is unknown.
    frame = trade_excursion_bars([(100, 101, 99, 100), (112, 150, 60, 76), (76, 80, 76, 80)])

    outcome = compute_trade_lifecycle_outcomes(events, {"X": frame}).iloc[0]

    assert outcome["status"] == "incomplete"
    assert outcome[["mfe", "mae"]].tolist() == pytest.approx([12.0, 20.0])


def test_fills_older_than_every_bar_have_no_excursion_beyond_their_own_prices() -> None:
    bars = trade_excursion_bars([(100, 200, 10, 100), (100, 200, 10, 100)])
    events = _trade((-120, 100.0), (-60, 99.0))

    (outcome,) = compute_trade_lifecycle_outcomes(events, {"X": bars}).to_dict("records")

    assert [outcome["mfe"], outcome["mae"]] == pytest.approx([0.0, 1.0])


def test_bars_the_run_did_not_trade_on_are_reported(caplog: pytest.LogCaptureFixture) -> None:
    rows = [(100, 101, 99, 100), (100, 103, 97, 100), (100, 102, 98, 100)]
    events, bars = _trade((0, 100.0), (120, 100.0)), trade_excursion_bars(rows)
    compute_trade_lifecycle_outcomes(events, {"X": bars})
    assert not caplog.records

    compute_trade_lifecycle_outcomes(events, {"X": bars - 10})
    assert "2 of 2 fills lie outside the range of the bar" in caplog.text


@pytest.mark.parametrize(
    "analyse",
    [
        compute_trade_lifecycle_outcomes,
        lambda events, bars: compute_trade_entry_outcomes(events, bars, max_periods=1),
    ],
)
def test_trade_outcomes_need_an_open(analyse: Any) -> None:
    bars = {"X": _ohlcv().drop(columns="open")}
    with pytest.raises(ValueError, match=r"missing required columns: \['open'\]"):
        analyse(_trade((0, 100.0), (120, 100.0)), bars)


def test_an_add_or_reduction_at_the_open_counts_the_rest_of_its_bar() -> None:
    events = [
        _event("open", 0, "open", fill_quantity=2.0, remaining_quantity=2.0),
        _event(
            "add",
            2,
            "add",
            fill_quantity=2.0,
            price=200.0,
            entry_price=150.0,
            remaining_quantity=4.0,
        ),
        _event(
            "reduce",
            4,
            "reduce",
            price=180.0,
            entry_price=150.0,
            remaining_quantity=3.0,
            realized_pnl=30.0,
        ),
    ]
    frame = _ohlcv(
        highs=[100, 100, 210, 150, 240, 150, 150, 150],
        lows=[100, 100, 120, 150, 90, 150, 150, 150],
    )
    frame["open"] = [100, 100, 200, 150, 180, 150, 150, 150]
    frame["close"] = 150.0
    frame.iloc[:2, frame.columns.get_loc("close")] = 100.0

    lifecycle = compute_trade_lifecycle_outcomes(events, {"X": frame}).iloc[0]
    added = compute_trade_entry_outcomes(events, {"X": frame}, max_periods=1)
    added = added[added["anchor_event_id"] == "add"].iloc[0]

    # The add's fill marks the original basis of 100: 100% up. The reduction's bar
    # then falls to 90 against the 150 basis.
    assert np.isclose(lifecycle["mfe"], 100.0)
    assert np.isclose(lifecycle["mae"], 40.0)
    # From the add's basis, over its own bar and the next.
    assert np.isclose(added["mfe"], 40.0)
    assert np.isclose(added["mae"], 20.0)


def test_partial_broker_fills_use_open_then_add_without_new_event_type() -> None:
    events = [
        _event(
            "partial-1",
            0,
            "open",
            fill_quantity=4.0,
            remaining_quantity=4.0,
        ),
        _event(
            "partial-2",
            0,
            "add",
            fill_quantity=6.0,
            price=110.0,
            entry_price=106.0,
            remaining_quantity=10.0,
        ),
        _event(
            "close",
            2,
            "close",
            fill_quantity=10.0,
            price=112.0,
            entry_price=106.0,
            remaining_quantity=0.0,
            realized_pnl=60.0,
            periods_held=2,
        ),
    ]

    outcome = compute_trade_lifecycle_outcomes(events, {"X": _ohlcv()}).iloc[0]

    assert outcome["status"] == "complete"
    assert outcome["realized_exits"] == 1
    assert outcome["net_pnl"] == 60.0


def test_incomplete_lifecycle_is_surfaced_and_excluded_from_summary() -> None:
    events = [
        _event("complete-open", 0, "open"),
        _event(
            "complete-close",
            2,
            "close",
            remaining_quantity=0.0,
            realized_pnl=0.0,
            periods_held=2,
        ),
        _event("incomplete-open", 3, "open"),
    ]

    outcomes = compute_trade_lifecycle_outcomes(events, {"X": _ohlcv()})
    summary = summarize_trade_lifecycle_outcomes(outcomes)

    assert list(outcomes["status"]) == ["complete", "incomplete"]
    assert pd.isna(outcomes.iloc[1]["closed_at"])
    assert summary.loc[summary["scope"] == "pooled", "n"].item() == 1


def test_entry_outcomes_include_each_open_add_anchor_and_horizon_counts() -> None:
    events = [
        _event("first-open", 0, "open"),
        _event(
            "first-close",
            2,
            "close",
            remaining_quantity=0.0,
            realized_pnl=0.0,
            periods_held=2,
        ),
        _event("second-open", 4, "open"),
        _event(
            "second-add",
            5,
            "add",
            price=100.0,
            entry_price=100.0,
            remaining_quantity=2.0,
        ),
    ]
    frame = _ohlcv(periods=7)

    outcomes = compute_trade_entry_outcomes(events, {"X": frame}, max_periods=3)
    summary = summarize_trade_entry_outcomes(outcomes)
    pooled = summary[summary["scope"] == "pooled"]

    assert set(outcomes["anchor_event_id"]) == {"first-open", "second-open", "second-add"}
    assert list(pooled["horizon"]) == [1, 2, 3]
    assert list(pooled["n"]) == [3, 2, 1]


def test_lifecycle_summary_reports_pooled_and_per_symbol_equal_weights() -> None:
    outcomes = pd.DataFrame(
        [
            {"symbol": "A", "status": "complete", "mfe": 10.0, "mae": 5.0},
            {"symbol": "A", "status": "complete", "mfe": 20.0, "mae": 15.0},
            {"symbol": "B", "status": "complete", "mfe": 90.0, "mae": 25.0},
        ]
    )

    summary = summarize_trade_lifecycle_outcomes(outcomes)

    pooled = summary[summary["scope"] == "pooled"].iloc[0]
    symbol_a = summary[summary["symbol"] == "A"].iloc[0]
    assert pooled["n"] == 3
    assert pooled["median_mfe"] == 20.0
    assert symbol_a["n"] == 2
    assert symbol_a["median_mfe"] == 15.0


@pytest.mark.parametrize(
    ("events", "message"),
    [
        (
            [_event("close", 1, "close", remaining_quantity=0.0, realized_pnl=0.0)],
            "requires an active position",
        ),
        (
            [_event("reduce", 1, "reduce", remaining_quantity=0.5, realized_pnl=0.0)],
            "requires an active position",
        ),
        (
            [_event("open-1", 0, "open"), _event("open-2", 1, "open")],
            "requires a flat position",
        ),
        (
            [
                _event("open", 0, "open"),
                _event(
                    "close",
                    1,
                    "close",
                    side="short",
                    remaining_quantity=0.0,
                    realized_pnl=0.0,
                ),
            ],
            "side cannot change",
        ),
        (
            [
                _event("open", 0, "open"),
                _event(
                    "add",
                    1,
                    "add",
                    price=120.0,
                    entry_price=105.0,
                    remaining_quantity=2.0,
                ),
            ],
            "weighted-average basis",
        ),
        (
            [
                _event("open", 0, "open"),
                _event(
                    "reduce",
                    1,
                    "reduce",
                    remaining_quantity=0.0,
                    realized_pnl=0.0,
                ),
            ],
            "must leave a positive position",
        ),
        (
            [
                _event("open", 0, "open"),
                _event(
                    "close",
                    1,
                    "close",
                    fill_quantity=0.5,
                    remaining_quantity=0.0,
                    realized_pnl=0.0,
                ),
            ],
            "must fully flatten",
        ),
        (
            [
                _event("same", 0, "open"),
                _event(
                    "same",
                    1,
                    "close",
                    remaining_quantity=0.0,
                    realized_pnl=0.0,
                ),
            ],
            "event_id must be unique",
        ),
        (
            [
                _event("open", 2, "open"),
                _event(
                    "close",
                    1,
                    "close",
                    remaining_quantity=0.0,
                    realized_pnl=0.0,
                ),
            ],
            "must not move backwards",
        ),
    ],
)
def test_malformed_lifecycle_events_fail(events: list[PositionEventRecord], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        compute_trade_lifecycle_outcomes(events, {"X": _ohlcv()})


@pytest.mark.parametrize(
    ("market_data", "error_type", "message"),
    [
        (_ohlcv(), TypeError, "mapping"),
        ({}, ValueError, "missing OHLCV"),
        ({"X": _ohlcv().tz_localize(None)}, ValueError, "timezone-aware"),
        ({"X": _ohlcv().iloc[::-1]}, ValueError, "sorted"),
        (
            {"X": pd.concat([_ohlcv(), _ohlcv().iloc[[-1]]])},
            ValueError,
            "unique",
        ),
    ],
)
def test_trade_market_data_contract_is_explicit(
    market_data: Any, error_type: type[Exception], message: str
) -> None:
    events = [
        _event("open", 0, "open"),
        _event("close", 2, "close", remaining_quantity=0.0, realized_pnl=0.0),
    ]
    with pytest.raises(error_type, match=message):
        compute_trade_lifecycle_outcomes(events, market_data)


def test_naive_event_timestamp_fails() -> None:
    events = [
        _event("open", 0, "open"),
        _event("close", 2, "close", remaining_quantity=0.0, realized_pnl=0.0),
    ]
    events[0] = replace(events[0], ts=events[0].ts.replace(tzinfo=None))

    with pytest.raises(ValueError, match="timestamp must be timezone-aware"):
        compute_trade_lifecycle_outcomes(events, {"X": _ohlcv()})


def test_invalid_trade_ohlcv_fails() -> None:
    frame = _ohlcv()
    frame.loc[frame.index[1], "high"] = np.inf
    events = [
        _event("open", 0, "open"),
        _event("close", 2, "close", remaining_quantity=0.0, realized_pnl=0.0),
    ]

    with pytest.raises(ValueError, match="finite and positive"):
        compute_trade_lifecycle_outcomes(events, {"X": frame})


def test_same_timestamp_events_keep_input_sequence() -> None:
    events = [
        _event("open", 0, "open"),
        _event(
            "add",
            0,
            "add",
            price=120.0,
            entry_price=110.0,
            remaining_quantity=2.0,
        ),
        _event(
            "close",
            2,
            "close",
            fill_quantity=2.0,
            price=110.0,
            entry_price=110.0,
            remaining_quantity=0.0,
            realized_pnl=0.0,
        ),
    ]

    outcome = compute_trade_lifecycle_outcomes(events, {"X": _ohlcv()}).iloc[0]

    assert outcome["status"] == "complete"
    assert outcome["mfe"] == 20.0
