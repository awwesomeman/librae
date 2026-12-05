"""The console's SQL and data shaping, without a database or a browser."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from librae.console import queries

from tests.signal_outcome_contract import (
    SIGNAL_OUTCOME_LONG_FRACTIONS,
    make_signal_outcome_contract_ohlcv,
)
from tests.sql_schema_check import columns_by_table, single_table, unknown_columns

NOW = pd.Timestamp("2026-03-01 12:00", tz="UTC")
STATEMENTS = {
    name: value
    for name, value in vars(queries).items()
    if name.isupper() and isinstance(value, str) and "SELECT" in value
}


def test_single_table_statements_name_columns_that_exist() -> None:
    """The suite never executes this SQL, so a renamed column would surface
    only as an error on the page."""
    schema = columns_by_table()
    checked = {name: single_table(sql, schema) for name, sql in STATEMENTS.items()}
    unknown = {
        name: unknown_columns(*resolved, schema)
        for name, resolved in checked.items()
        if resolved is not None and unknown_columns(*resolved, schema)
    }

    assert unknown == {}
    assert sum(resolved is not None for resolved in checked.values()) >= 10


def test_run_info_reads_the_runs_description() -> None:
    selected = queries.RUN_INFO.split("SELECT", 1)[1].split("FROM", 1)[0]

    assert "description" in {column.strip() for column in selected.split(",")}


def test_statements_only_read() -> None:
    for name, sql in STATEMENTS.items():
        words = set(sql.upper().split())
        assert not words & {"INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP"}, name


@pytest.mark.parametrize(
    ("heartbeat", "poll", "expected"),
    [
        (NOW - pd.Timedelta(seconds=170), 60, "running"),
        (NOW - pd.Timedelta(seconds=181), 60, "stale"),
        (None, 60, "not polling"),
        (NOW, None, "not polling"),
        (NOW, 0, "not polling"),
    ],
)
def test_run_status_allows_three_missed_polls(heartbeat, poll, expected) -> None:
    assert queries.run_status(heartbeat, poll, NOW) == expected


def test_with_status_flags_halted_and_behind_runs_only_while_polling() -> None:
    frame = pd.DataFrame(
        {
            "last_heartbeat_at": [NOW, NOW, pd.NaT],
            "poll_seconds": [60.0, 60.0, float("nan")],
            "halted": [True, None, True],
            "last_equity_at": [NOW, NOW - pd.Timedelta(minutes=14), NOW - pd.Timedelta(days=9)],
            "timeframe": ["M5", "M5", "M5"],
        }
    )

    out = queries.with_status(frame, NOW)

    assert out["status"].tolist() == ["halted", "running", "not polling"]
    assert out["behind"].tolist() == [False, True, False]


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (pd.Timedelta(minutes=12), False),  # two M5 bars plus three 60 s polls is 13 min
        (pd.Timedelta(minutes=13, seconds=1), True),
    ],
)
def test_is_behind_allows_two_bars_and_three_polls(age, expected) -> None:
    assert queries.is_behind(NOW - age, "M5", 60, NOW) is expected


def test_is_behind_without_data_or_poll_interval() -> None:
    assert queries.is_behind(None, "D1", 60, NOW) is False
    assert queries.is_behind(NOW - pd.Timedelta(days=2, seconds=1), "D1", None, NOW) is True


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(45, "45 s"), (600, "10 min"), (5400, "90 min"), (3 * 3600, "3.0 h"), (5 * 86400, "5 d")],
)
def test_format_age(seconds, text) -> None:
    assert queries.format_age(pd.Timedelta(seconds=seconds)) == text


def test_drawdown_is_measured_from_the_running_peak() -> None:
    equity = pd.DataFrame(
        {
            "ts": pd.date_range("2026-03-01", periods=5, freq="1h", tz="UTC"),
            "equity": [100.0, 90.0, 120.0, 90.0, 130.0],
        }
    )

    curve = queries.with_drawdown(equity)

    # The first row is the starting peak, so a first-period loss is a drawdown.
    assert curve["drawdown"].tolist() == pytest.approx([0.0, -0.10, 0.0, -0.25, 0.0])
    assert curve["drawdown_amount"].tolist() == pytest.approx([0.0, -10.0, 0.0, -30.0, 0.0])


def test_drawdown_matches_the_stored_summary_definition() -> None:
    from librae.core.metrics import closed_trades, compute_all

    ts = pd.date_range("2026-03-01", periods=6, freq="1h", tz="UTC")
    values = [100.0, 104.0, 97.0, 99.0, 110.0, 101.0]

    curve = queries.with_drawdown(pd.DataFrame({"ts": ts, "equity": values}))

    stored = compute_all(
        values,
        list(ts),
        trades=closed_trades(pd.DataFrame(), pd.DataFrame()),
        total_periods=len(values),
    )
    assert curve["drawdown"].min() == pytest.approx(stored.max_drawdown)


def test_a_bankrupt_accounts_drawdown_and_period_risk_follow_the_stored_summary() -> None:
    """Equity through zero: drawdown runs from the raw running peak past -100%,
    and period risk stops at the last positive point, as compute_all does."""
    from librae.core.metrics import closed_trades, compute_all

    ts = pd.date_range("2026-03-01", periods=6, freq="1h", tz="UTC")
    values = [100.0, 110.0, 95.0, 105.0, -20.0, -30.0]
    equity = pd.DataFrame({"ts": ts, "equity": values})

    curve = queries.with_drawdown(equity)
    risk = queries.period_risk(equity)

    assert curve["drawdown"].tolist() == pytest.approx(
        [0.0, 0.0, -15 / 110, -5 / 110, -130 / 110, -140 / 110]
    )
    assert curve["drawdown_amount"].tolist() == pytest.approx(
        [0.0, 0.0, -15.0, -5.0, -130.0, -140.0]
    )
    stored = compute_all(
        values,
        list(ts),
        trades=closed_trades(pd.DataFrame(), pd.DataFrame()),
        total_periods=len(values),
    )
    assert stored.bankrupt is True
    assert curve["drawdown"].min() == pytest.approx(stored.max_drawdown)
    assert risk["period_sharpe"] == pytest.approx(stored.period_sharpe)
    assert risk["period_sortino"] == pytest.approx(stored.period_sortino)


def test_drawdown_is_left_empty_for_unusable_equity() -> None:
    ts = pd.date_range("2026-03-01", periods=2, freq="1h", tz="UTC")

    curve = queries.with_drawdown(pd.DataFrame({"ts": ts, "equity": [100.0, None]}))

    assert curve["drawdown"].isna().all()


def test_position_snapshot_marks_to_the_latest_bar_with_the_multiplier() -> None:
    positions = pd.DataFrame(
        [
            {
                "symbol": "FUT",
                "side": "short",
                "remaining_quantity": 2.0,
                "entry_price": 100.0,
                "price": 100.0,
                "fill_quantity": 2.0,
                "notional": 10_000.0,  # multiplier 50
                "margin_locked": 1_000.0,
                "leverage": 10.0,
                "liquidation_price": 120.0,
                "entry_at": NOW,
            },
            {
                "symbol": "NOBAR",
                "side": "long",
                "remaining_quantity": 1.0,
                "entry_price": 10.0,
                "price": 10.0,
                "fill_quantity": 1.0,
                "notional": 10.0,
                "margin_locked": 10.0,
                "leverage": 1.0,
                "liquidation_price": None,
                "entry_at": NOW,
            },
        ]
    )
    marks = pd.DataFrame({"symbol": ["FUT"], "ts": [NOW], "close": [90.0]})

    snapshot = queries.position_snapshot(positions, marks, equity=20_000.0)

    fut = snapshot.iloc[0]
    assert fut["symbol"] == "FUT"
    assert fut["mtm_pnl"] == pytest.approx(1_000.0)  # (100 - 90) * 2 * 50
    assert fut["mtm_return"] == pytest.approx(0.10)
    assert fut["weight"] == pytest.approx(-0.45)  # -(2 * 90 * 50) / 20_000
    assert fut["liquidation_buffer"] == pytest.approx(30 / 90)
    unmarked = snapshot.iloc[1]
    assert pd.isna(unmarked["market_price"]) and pd.isna(unmarked["mtm_pnl"])


def test_position_snapshot_leaves_weights_empty_without_positive_equity() -> None:
    """A bankrupt account's equity is negative: a weight against it would flip sign."""
    positions = pd.DataFrame(
        [
            {
                "symbol": "FUT",
                "side": "long",
                "remaining_quantity": 1.0,
                "entry_price": 100.0,
                "price": 100.0,
                "fill_quantity": 1.0,
                "notional": 100.0,
                "margin_locked": 10.0,
                "leverage": 10.0,
                "liquidation_price": None,
                "entry_at": NOW,
            }
        ]
    )
    marks = pd.DataFrame({"symbol": ["FUT"], "ts": [NOW], "close": [50.0]})

    for equity in (-40.0, 0.0):
        snapshot = queries.position_snapshot(positions, marks, equity=equity)
        assert pd.isna(snapshot.iloc[0]["weight"])


def _exit_event(ts, symbol: str, realized_pnl: float, group_id: str | None = None) -> dict:
    return {
        "ts": ts,
        "symbol": symbol,
        "side": "long",
        "event_type": "close",
        "fill_quantity": 10.0,
        "remaining_quantity": 0.0,
        "price": 10.0,
        "entry_price": 10.0,
        "notional": 100.0,
        "realized_pnl": realized_pnl,
        "commission": 0.0,
        "slippage": 0.0,
        "tax": 0.0,
        "entry_commission": 0.0,
        "entry_slippage": 0.0,
        "entry_tax": 0.0,
        "entry_at": NOW - pd.Timedelta(hours=1),
        "group_id": group_id,
        "periods_held": 1,
        "reason": "",
    }


def _funding(ts, symbol: str, cash_flow: float) -> dict:
    return {
        "ts": ts,
        "symbol": symbol,
        "kind": "funding",
        "side": "long",
        "quantity": 10.0,
        "mark_price": 10.0,
        "multiplier": 1.0,
        "rate": -cash_flow / 100.0,
        "cash_flow": cash_flow,
        "group_id": None,
        "entry_at": NOW - pd.Timedelta(hours=1),
    }


def test_trade_returns_count_hedge_legs_as_one_trade_and_include_financing() -> None:
    events = pd.DataFrame(
        [
            _exit_event(NOW, "A", 5.0),
            _exit_event(NOW, "B", 10.0, group_id="hedge"),
            _exit_event(NOW, "C", -6.0, group_id="hedge"),
        ]
    )
    financing = pd.DataFrame([_funding(NOW - pd.Timedelta(minutes=30), "A", -2.0)])

    # A keeps 5 less 2 of funding on 100; the two legs net 4 on 200 of notional.
    assert queries.trade_returns(events, financing).tolist() == pytest.approx([0.03, 0.02])


def test_trade_returns_drop_financing_older_than_cut_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Funding before the oldest event shown accrued while events now cut
    away changed the position, so it cannot be replayed against the rest."""
    monkeypatch.setattr(queries, "HISTORY_ROWS", 1)
    events = pd.DataFrame([_exit_event(NOW, "A", 5.0)])
    financing = pd.DataFrame([_funding(NOW - pd.Timedelta(days=1), "A", -2.0)])

    assert queries.trade_returns(events, financing).tolist() == pytest.approx([0.05])


def test_margin_total_is_unknown_when_any_position_lacks_it() -> None:
    snapshot = pd.DataFrame(
        {
            "margin_locked": [100.0, 20.0, None, 40.0, 10.0],
        }
    )
    assert pd.isna(queries.complete_total(snapshot["margin_locked"]))
    assert queries.complete_total(pd.Series(dtype=float)) == 0


@pytest.mark.parametrize("reference", [None, float("nan"), 0])
def test_signal_return_needs_a_reference_price(reference) -> None:
    assert queries.signal_return(reference, 101, "long") is None


def test_signal_return_keeps_direction_and_missing_close() -> None:
    assert queries.signal_return(100, 110, "long") == pytest.approx(0.1)
    assert queries.signal_return(100, 110, "short") == pytest.approx(-0.1)
    assert queries.signal_return(100, None, "long") is None


def test_oldest_first_restores_time_order() -> None:
    newest_first = pd.DataFrame({"ts": [3, 2, 1]})

    assert queries.oldest_first(newest_first)["ts"].tolist() == [1, 2, 3]


def test_fill_markers_label_the_trade_from_event_and_side() -> None:
    events = pd.DataFrame(
        {
            "ts": [NOW] * 4,
            "price": [1.0, 2.0, 3.0, 4.0],
            "event_type": ["open", "reduce", "add", "close"],
            "side": ["long", "long", "short", "short"],
            "fill_quantity": [1.0, 2.0, 3.0, 4.0],
            "realized_pnl": [0.0, 5.0, 0.0, -5.0],
            "net_return": [None, 1.0, None, -1.0],
            "reason": [None, "Take profit", None, "Stop loss"],
        }
    )

    assert queries.fill_markers(events)["label"].tolist() == [
        "Buy to open",
        "Sell to close",
        "Sell to open",
        "Buy to close",
    ]


def test_the_default_bar_window_ends_at_the_latest_bar_and_a_trade_gets_padding() -> None:
    latest = pd.Timestamp("2026-03-10 12:00", tz="UTC")
    entry, exit_ = latest - pd.Timedelta(days=3), latest - pd.Timedelta(days=2)

    start, end = queries.bar_window("H1", latest)
    assert end == latest
    assert start == latest - pd.Timedelta(hours=queries.DEFAULT_WINDOW_BARS)

    pad = pd.Timedelta(hours=queries.TRADE_PAD_BARS)
    assert queries.bar_window("H1", latest, (entry, exit_)) == (entry - pad, exit_ + pad)
    assert queries.bar_window("D1", latest, (entry, exit_))[0] == entry - queries.TRADE_PAD_BARS * (
        pd.Timedelta(days=1)
    )


def test_bars_are_read_by_time_range_not_sliced_from_a_full_load() -> None:
    assert "ts BETWEEN %s AND %s" in queries.RUN_BARS_BETWEEN
    assert "LIMIT %s" in queries.RUN_BARS_BETWEEN


def test_signal_markers_sit_on_the_latest_bar_at_or_before_the_signal() -> None:
    bars = pd.DataFrame(
        {"ts": pd.date_range("2026-03-01", periods=3, freq="1h", tz="UTC"), "close": [1, 2, 3]}
    )
    signals = pd.DataFrame({"ts": [bars["ts"][1] + pd.Timedelta(minutes=30)]})

    assert queries.signal_markers(signals, bars, "Entry")["price"].tolist() == [2]


def _contract_bars() -> pd.DataFrame:
    return make_signal_outcome_contract_ohlcv().rename_axis("ts").reset_index()


def test_signal_outcomes_follow_the_golden_contract_in_fractions() -> None:
    bars = _contract_bars()
    signal = pd.Series([bars["ts"][0]])

    for horizon in (1, 2, 3):
        outcome = queries.signal_outcomes_at(signal, bars, horizon, "long", "open").iloc[0]
        for column, expected in SIGNAL_OUTCOME_LONG_FRACTIONS.items():
            assert outcome[column] == pytest.approx(expected[horizon - 1]), (column, horizon)


def test_signal_outcomes_leave_out_signals_older_than_the_loaded_bars() -> None:
    bars = _contract_bars()
    before = pd.Series([bars["ts"][0] - pd.Timedelta(hours=5)])

    assert queries.signal_outcomes_at(before, bars, 1, "long", "open").empty


def test_signal_outcomes_leave_out_signals_without_enough_bars() -> None:
    bars = _contract_bars()

    assert queries.signal_outcomes_at(pd.Series([bars["ts"][0]]), bars, 5, "long", "open").empty


def test_rolling_stats_and_edge_ratio() -> None:
    outcomes = pd.DataFrame(
        {
            "ts": pd.date_range("2026-03-01", periods=3, freq="1h", tz="UTC"),
            "forward_return": [0.01, -0.02, 0.03],
            "mfe": [0.02, 0.01, 0.03],
            "mae": [0.01, 0.03, 0.0],
        }
    )

    stats = queries.rolling_signal_stats(outcomes, window=2)

    assert stats["cumulative_return"].tolist() == pytest.approx([0.01, -0.01, 0.02])
    assert stats["rolling_mean_return"].tolist()[1:] == pytest.approx([-0.005, 0.005])
    assert stats["rolling_edge_ratio"].tolist()[1:] == pytest.approx([0.75, 4 / 3])
    assert queries.edge_ratio(outcomes) == pytest.approx(0.06 / 0.04)


def test_run_info_rows_show_a_live_run_and_dash_what_is_missing() -> None:
    live = pd.Series(
        {
            "run_id": "r1",
            "mode": "sim",
            "symbols": ["AAA", "BBB"],
            "timeframe": "H1",
            "session_mode": "regular",
            "data_source": None,
            "data_source_by_symbol": {"BBB": "other"},
            "primary_subscriptions": [],
            "poll_seconds": 30.0,
            "started_at": NOW,
            "ended_at": pd.NaT,
        }
    )

    assert dict(queries.run_info_rows(live)) == {
        "Mode": "sim",
        "Symbols": "AAA, BBB",
        "Timeframe": "H1",
        "Bar Sessions": "Regular hours only",
        "Data Source": queries.EMPTY,
        "Data Source By Symbol": "BBB: other",
        "Primary Subscriptions": queries.EMPTY,
        "Check Interval": "every 30s",
        "Started": "2026-03-01 12:00:00 UTC",
        "Ended": queries.EMPTY,
        "Run ID": "r1",
    }
    backtest = live.copy()
    backtest["data_source_by_symbol"] = {}
    backtest["poll_seconds"] = None
    backtest["ended_at"] = NOW
    rows = dict(queries.run_info_rows(backtest))
    assert "Data Source By Symbol" not in rows
    assert rows["Check Interval"] == queries.EMPTY
    assert rows["Ended"] == "2026-03-01 12:00:00 UTC"


def test_run_info_rows_keep_the_values_of_subscription_objects() -> None:
    row = pd.Series(
        {
            "run_id": "r1",
            "mode": "live",
            "symbols": ["AAA"],
            "timeframe": "H1",
            "session_mode": "regular",
            "data_source": "x",
            "data_source_by_symbol": {},
            "primary_subscriptions": [{"symbol": "AAA", "timeframe": "H1"}, {"symbol": "BBB"}],
            "poll_seconds": 30,
            "started_at": NOW,
            "ended_at": NOW,
        }
    )

    assert dict(queries.run_info_rows(row))["Primary Subscriptions"] == (
        "symbol=AAA timeframe=H1, symbol=BBB"
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ([1, 2], [("value", "1, 2")]),
        ("fast", [("value", "fast")]),
        (0, [("value", "0")]),
        (False, [("value", "False")]),
        ([], []),
        ("", []),
    ],
)
def test_flatten_settings_shows_a_value_that_is_not_an_object(value, expected) -> None:
    assert queries.flatten_settings(value) == expected


def test_flatten_settings_keeps_the_content_of_a_nested_list_of_objects() -> None:
    settings = {"legs": [{"symbol": "AAA", "weight": 0.5}, {"symbol": "BBB", "weight": 1.0}]}

    assert queries.flatten_settings(settings) == [
        ("legs", "symbol=AAA weight=0.5, symbol=BBB weight=1")
    ]


def test_flatten_settings_dots_nested_names_and_ignores_missing_objects() -> None:
    settings = {"lookback": 20, "bands": {"upper": 2.0, "tags": ["a", "b"]}, "empty": {}, "x": None}

    assert queries.flatten_settings(settings) == [
        ("lookback", "20"),
        ("bands.upper", "2"),
        ("bands.tags", "a, b"),
        ("empty", queries.EMPTY),
        ("x", queries.EMPTY),
    ]
    assert queries.flatten_settings(None) == []
    assert queries.flatten_settings({}) == []


def test_period_risk_matches_what_the_stored_summary_computes() -> None:
    from librae.core.metrics import compute_all

    ts = pd.date_range("2026-01-01", periods=40, freq="h", tz="UTC")
    values = 100.0 * np.cumprod(1.0 + 0.004 * np.sin(np.arange(40) / 3.0) + 0.001)
    curve = pd.DataFrame({"ts": ts, "equity": values})
    trades = pd.DataFrame(
        columns=["net_pnl", "commission", "slippage", "tax", "entry_notional", "net_return"]
    )

    stored = compute_all(list(values), list(ts), trades, total_periods=len(values))
    risk = queries.period_risk(curve)

    assert risk["period_sharpe"] == pytest.approx(stored.period_sharpe)
    assert risk["period_sortino"] == pytest.approx(stored.period_sortino)
    assert all(np.isnan(v) for v in queries.period_risk(curve.iloc[:1]).values())
    assert all(np.isnan(v) for v in queries.period_risk(curve.assign(equity=0.0)).values())


def test_equity_result_measures_return_against_the_accounts_first_equity() -> None:
    ts = pd.date_range("2026-01-01", periods=4, freq="h", tz="UTC")
    curve = queries.with_drawdown(pd.DataFrame({"ts": ts, "equity": [100.0, 120.0, 90.0, 110.0]}))

    result = queries.equity_result(curve, 100.0)

    assert result == {
        "total_return": pytest.approx(0.10),
        "net_pnl": pytest.approx(10.0),
        "max_drawdown": pytest.approx(-0.25),
    }
    # The base is the account's own first point, not the first row loaded.
    assert queries.equity_result(curve, 80.0)["net_pnl"] == pytest.approx(30.0)
    for unknown in (None, float("nan"), 0.0, -5.0):
        result = queries.equity_result(curve, unknown)
        assert np.isnan(result["total_return"]) and np.isnan(result["net_pnl"])
        assert result["max_drawdown"] == pytest.approx(-0.25)
    empty = queries.equity_result(curve.iloc[0:0], 100.0)
    assert set(empty) == {"total_return", "net_pnl", "max_drawdown"}
    assert all(np.isnan(value) for value in empty.values())
