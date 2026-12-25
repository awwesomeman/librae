"""The console's SQL and data shaping, without a database or a browser."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from itertools import pairwise

import numpy as np
import pandas as pd
import pytest
from librae import compute_signal_outcomes
from librae.console import queries
from librae.core.metrics import compute_trade_lifecycle_outcomes
from librae.core.utils import interval_to_timedelta

from tests.console import signal_reference
from tests.console.sample_data import equity_drawdowns, subscriptions
from tests.console.signal_samples import sample
from tests.signal_outcome_contract import (
    make_signal_outcome_contract_ohlcv,
)
from tests.sql_schema_check import (
    columns_by_table,
    single_table,
    strip_non_columns,
    unknown_columns,
)
from tests.trade_excursion_contract import (
    HOURS,
    MISSING_BAR_CASES,
    MONTH_BARS,
    MONTH_EXCURSION,
    MONTH_FILLS,
    RESIZED_CASES,
    SESSION_BARS,
    SESSION_CASES,
    TRADE_EXCURSION_CASES,
    as_parameters,
    minute,
    position_events,
    session_time,
    stored,
    trade_excursion_bars,
)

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


def test_with_health_gives_every_run_the_state_its_header_shows() -> None:
    friday_night = pd.Timestamp("2026-12-04 20:00", tz="UTC")
    saturday = pd.Timestamp("2026-12-05 06:00", tz="UTC")
    frame = pd.DataFrame(
        {
            "run_id": ["halted", "weekend", "overdue", "backtest", "weekend"],
            "mode": ["live", "sim", "sim", "backtest", "sim"],
            "last_heartbeat_at": [saturday, saturday, saturday, pd.NaT, saturday],
            "poll_seconds": [60.0, 60.0, 60.0, float("nan"), 60.0],
            "halted": [True, False, False, None, False],
            "bankrupt": [False] * 5,
            "stopped_at": [pd.NaT] * 5,
            "last_decision_bar": [saturday] * 5,
            "last_equity_at": [saturday, friday_night, saturday - pd.Timedelta(days=2)] * 1
            + [saturday, friday_night],
            "timeframe": ["H1"] * 5,
        }
    )
    marks = pd.DataFrame(
        {
            "run_id": ["weekend", "overdue"],
            "symbol": ["TXF", "TXF"],
            "ts": [friday_night, pd.Timestamp("2026-12-03 06:00", tz="UTC")],
            "calendar_id": ["XTAIFEX", "24/7"],
            "session_mode": ["extended", "extended"],
        }
    )

    out = queries.with_health(frame, marks, saturday + pd.Timedelta(seconds=10))

    # A weekend is not overdue; a 24/7 feed that stopped for two days is; a backtest is
    # not polled; both account rows of one run agree.
    assert out["status"].tolist() == ["halted", "closed", "stalled", "not polling", "closed"]
    assert out["behind"].tolist() == [False, False, True, False, False]


def test_with_health_reads_a_recorded_shutdown_as_stopped_and_not_behind() -> None:
    now = pd.Timestamp("2026-12-07 03:10", tz="UTC")
    last_beat = now - pd.Timedelta(days=30)
    frame = pd.DataFrame(
        {
            "run_id": ["stopped", "silent"],
            "mode": ["sim", "sim"],
            "timeframe": ["H1", "H1"],
            "poll_seconds": [30.0, 30.0],
            "last_heartbeat_at": [last_beat, last_beat],
            "stopped_at": [last_beat + pd.Timedelta(seconds=5), pd.NaT],
            "halted": [False, False],
            "bankrupt": [False, False],
            "last_decision_bar": [last_beat, last_beat],
        }
    )
    marks = pd.DataFrame(
        {
            "run_id": ["stopped", "silent"],
            "symbol": ["BTC", "BTC"],
            "ts": [last_beat, last_beat],
            "calendar_id": ["24/7", "24/7"],
            "session_mode": ["extended", "extended"],
        }
    )

    out = queries.with_health(frame, marks, now)

    assert out["status"].tolist() == ["stopped", "stalled"]
    assert out["behind"].tolist() == [False, True]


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
                "initial_margin": 1_000.0,
                "leverage": 10.0,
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
                "initial_margin": 10.0,
                "leverage": 1.0,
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
    assert fut["initial_margin"] == pytest.approx(1_000.0)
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
                "initial_margin": 10.0,
                "leverage": 10.0,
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
        "contract": None,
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
    returns = queries.trade_list(events, financing)["net_return"]
    assert returns.tolist() == pytest.approx([0.03, 0.02])


def test_trade_sharpe_and_its_t_statistic_rest_on_net_trade_returns_of_every_pooled_run() -> None:
    hedge = [
        _exit_event(NOW, "B", 10.0, group_id="hedge"),
        _exit_event(NOW, "C", -6.0, group_id="hedge"),
    ]
    events = pd.DataFrame(
        [
            {**_exit_event(NOW, "A", 5.0), "run_id": "first"},
            *({**event, "run_id": "first"} for event in hedge),
            {**_exit_event(NOW, "A", -1.0), "run_id": "second"},
        ]
    )
    financing = pd.DataFrame(
        [{**_funding(NOW - pd.Timedelta(minutes=30), "A", -2.0), "run_id": "first"}]
    )
    trades = queries.pooled_trades(events, financing)

    # Funding stays with the first run's trade, and the hedge's legs are one trade.
    returns = np.array([0.03, 0.02, -0.01])
    assert trades["net_return"].tolist() == pytest.approx(returns)
    assert trades["run_id"].tolist() == ["first", "first", "second"]
    stats = queries.trade_stats(trades)
    sharpe = returns.mean() / returns.std(ddof=1)
    assert stats["trade_sharpe"] == pytest.approx(sharpe)
    assert stats["trade_t"] == pytest.approx(np.sqrt(3) * sharpe)
    assert stats["trades"] == 3 and stats["win_rate"] == pytest.approx(2 / 3)
    # The t-statistic grows with the number of trades: no cap, unlike a rating scale.
    many = pd.DataFrame({"net_pnl": [1.0, -1.0] * 200, "net_return": [0.02, -0.01] * 200})
    long_record = queries.trade_stats(many)
    assert long_record["trade_t"] == pytest.approx(20 * long_record["trade_sharpe"])
    # One trade has no spread to divide by.
    single = queries.trade_stats(trades.iloc[:1])
    assert np.isnan(single["trade_sharpe"]) and np.isnan(single["trade_t"])


def _bars(start: str, opens: list[float], highs: list[float], lows: list[float]) -> pd.DataFrame:
    """Hourly bars from ``start``, each closing at the next one's open."""
    closes = [*opens[1:], opens[-1]]
    return pd.DataFrame(
        {
            "ts": pd.date_range(start, periods=len(opens), freq="h", tz="UTC"),
            "open": opens,
            "high": highs,
            "low": lows,
            "close": closes,
        }
    )


def _continued(events: pd.DataFrame) -> pd.DataFrame:
    """The runs of ``events``, each continuing the one before it."""
    return pd.DataFrame({"origin": "r"}, index=events["run_id"].unique())


def _measured(events: pd.DataFrame, bars_of, timeframe: str = "H1") -> pd.DataFrame:
    """One account's trades with their excursions over the bars ``bars_of`` reads."""
    from tests.console.sample_data import trade_excursions

    trades = queries.pooled_trades(events, pd.DataFrame(), _continued(events))
    timeframes = pd.DataFrame({"run_id": events["run_id"].unique(), "timeframe": timeframe})
    params, _ = queries.excursion_params(trades, timeframes)
    return queries.with_excursions(trades, trade_excursions(params, bars_of))


def test_excursions_count_whole_bars_and_only_what_follows_a_fill_inside_a_bar() -> None:
    from tests.console.sample_data import trade_excursions

    bars = _bars("2026-03-01 00:00", [100, 101, 99, 102], [110, 104, 103, 130], [90, 95, 80, 60])
    at = pd.Timestamp("2026-03-01", tz="UTC")
    # Epoch seconds from the first bar's start.
    entries, exits, prices = zip(
        # At a bar's open, as a next-bar market order fills: bars 0 to 2 are whole.
        (0, 3 * 3600, 100.0),
        # Inside bar 0 and inside bar 3: bar 0 counts its close, bars 1-2 whole, bar 3 its open.
        (30 * 60, 3.5 * 3600, 100.0),
        # Inside one bar from entry to exit: nothing but the fills is known.
        (10 * 60, 50 * 60, 100.0),
        # A limit reached inside bar 0, stamped with its start: the close alone follows it.
        (0, 3600, 95.0),
        strict=True,
    )
    entries, exits = ([at.timestamp() + second for second in each] for each in (entries, exits))
    params = [0, 1, 2, 3], [1] * 4, entries, exits, prices, [False] * 4, ["r"], ["A"]
    rows = trade_excursions(params, lambda *_: stored(bars, "H1")).set_index("stretch")
    assert rows.loc[0, ["low", "high"]].tolist() == [80, 110]
    assert rows.loc[1, ["low", "high"]].tolist() == [80, 104]
    assert rows.loc[1, "bars"] == 4
    assert rows.loc[2, "bars"] == 1 and rows.loc[2, ["low", "high"]].isna().all()
    assert rows.loc[3, ["low", "high"]].tolist() == [101, 101]
    sql = " ".join(queries.TRADE_EXCURSIONS.split())
    assert "interval '1 microsecond' ELSE interval '0' END AS until" in sql
    # The bars the fills fell in are those stored, a session's short last one included.
    assert "COALESCE(start_bar, start_at) AS since" in sql
    assert "COALESCE(end_bar - interval '1 microsecond', until) AS whole_to" in sql
    # Each stretch's bars by the index alone, and at their last version where one has several.
    for bars in (
        "SELECT ts, open, high, low, close FROM run_bars WHERE run_id = t.run_id "
        "AND symbol = t.symbol AND ts >= t.since AND ts <= t.until ORDER BY ts, available_at",
        "SELECT DISTINCT ON (ts) ts, open, high, low, close FROM run_bars WHERE run_id = t.run_id "
        "AND symbol = t.symbol AND ts >= t.since AND ts <= t.until AND once.versions > once.bars "
        "ORDER BY ts, observed_at DESC NULLS LAST, available_at DESC",
    ):
        assert bars in sql
    for price, whole in (("min", "low"), ("max", "high")):
        assert (
            sql.count(
                f"{price}(CASE WHEN ts > t.start_at OR (ts = t.start_at AND open = t.start_price) "
                f"THEN CASE WHEN ts <= t.whole_to THEN {whole} ELSE open END "
                f"WHEN ts <= t.whole_to THEN close END) AS {whole}"
            )
            == 2
        )
        assert f"WHEN once.versions > once.bars THEN last.{whole} ELSE once.{whole} END" in sql


def test_excursion_params_name_a_run_and_symbol_once_and_keep_times_exact() -> None:
    at = pd.Timestamp("2026-11-10 07:00:00.123457", tz="UTC")
    hours = [at + pd.Timedelta(hours=hour) for hour in range(4)]
    resized = zip(hours, ["open", "add", "reduce", "close"], [1, 1, 1, 1], strict=True)
    plain = [(at, "open", 1, 1.0), (hours[2], "close", 1, 1.0)]
    events = pd.concat(
        [
            position_events([(*fill, 1.0) for fill in resized]),
            position_events(plain, symbol="B"),
            position_events(plain).assign(run_id="s"),
        ]
    )
    trades = queries.pooled_trades(events, pd.DataFrame())
    timeframes = pd.DataFrame({"run_id": ["r", "s"], "timeframe": ["M1", "H1"]})
    params, _ = queries.excursion_params(trades, timeframes)

    # The stretch before the add belongs to both exits and is asked for once.
    assert params[:2] == ([0, 1, 2, 3, 4], [1, 1, 1, 2, 3])
    assert params[6:] == (["r", "r", "s"], ["A", "B", "A"])
    # A stored time has microseconds, which to_timestamp rounds a float's seconds to.
    starts = [round(1e6 * start) for start in params[2]]
    assert starts == [hours[number].value // 1000 for number in (0, 1, 1, 0, 0)]


@pytest.mark.parametrize(
    ("entry", "exit_", "rows", "mfe", "mae"), **as_parameters(TRADE_EXCURSION_CASES)
)
def test_excursions_are_the_librarys_for_the_same_fills(entry, exit_, rows, mfe, mae) -> None:
    bars = trade_excursion_bars(rows)
    at = [bars.index[0] + pd.Timedelta(minutes=minutes) for minutes, _ in (entry, exit_)]
    events = position_events([(at[0], "open", 2.0, entry[1]), (at[1], "close", 2.0, exit_[1])])

    out = _measured(events, lambda *_: stored(bars, "H1")).iloc[0]
    assert [100 * out["mfe"], 100 * out["mae"]] == pytest.approx([mfe, mae])


@pytest.mark.parametrize(("entry", "exit_", "mfe", "mae"), **as_parameters(SESSION_CASES))
@pytest.mark.parametrize("closer", ["r", "s"])
def test_excursions_go_by_the_stored_bars_where_a_session_ends_in_a_short_one(
    closer, entry, exit_, mfe, mae
) -> None:
    at = [session_time(clock) for clock, _ in (entry, exit_)]
    events = position_events(
        [(at[0], "open", 1.0, entry[1], "r"), (at[1], "close", 1.0, exit_[1], closer)]
    )

    def bars_of(run_id, *_):
        # A second run that took the trade over stored only what came after, and changes nothing.
        night = SESSION_BARS["ts"] >= session_time("15:00")
        bars = SESSION_BARS if closer == "r" else SESSION_BARS[night == (run_id == "s")]
        return stored(bars, "H4", "XTAIFEX")

    out = _measured(events, bars_of, "H4").iloc[0]
    assert [100 * out["mfe"], 100 * out["mae"]] == pytest.approx([mfe, mae])


@pytest.mark.parametrize(("entry", "exit_", "mfe", "mae"), **as_parameters(MISSING_BAR_CASES))
def test_a_fill_whose_bar_is_not_stored_is_not_put_in_the_one_before(
    entry, exit_, mfe, mae
) -> None:
    fills = [
        (session_time(entry[0]), "open", 1, entry[1]),
        (session_time(exit_[0]), "close", 1, exit_[1]),
    ]
    bars = SESSION_BARS[SESSION_BARS["ts"] != session_time("15:00")]
    out = _measured(position_events(fills), lambda *_: stored(bars, "H4", "XTAIFEX"), "H4").iloc[0]
    assert [100 * out["mfe"], 100 * out["mae"]] == pytest.approx([mfe, mae])


def test_a_months_bar_lasts_the_month_whatever_its_days() -> None:
    out = _measured(position_events(MONTH_FILLS), lambda *_: stored(MONTH_BARS, "MN1"), "MN1")
    assert out.loc[0, ["mae", "mfe"]].tolist() == pytest.approx(list(MONTH_EXCURSION))


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize(("fills", "rows", "wanted"), **as_parameters(RESIZED_CASES))
def test_a_resized_positions_excursions_are_its_open_losses_and_profits(
    fills, rows, wanted, side
) -> None:
    """A short's figures are a long's with its losses and profits the other way round."""
    bars = pd.DataFrame(rows, columns=["open", "high", "low", "close"], dtype=float)
    bars["ts"] = HOURS[: len(rows)]
    out = _measured(position_events(fills, side), lambda *_: stored(bars, "H1"))

    found = out[["mae", "mfe"] if side == "long" else ["mfe", "mae"]].to_numpy()
    expected = [(loss / value, profit / value) for loss, profit, value in wanted]
    assert found == pytest.approx(np.array(expected))


def test_a_position_reversed_inside_a_bar_leaves_each_side_its_own_prices() -> None:
    long = position_events([(HOURS[0], "open", 1, 100), (minute(1, 20), "close", 1, 104)])
    short = position_events([(minute(1, 20), "open", 1, 104), (HOURS[3], "close", 1, 100)], "short")
    bars = _bars("2026-03-01 00:00", [100, 103, 102, 100], [105, 150, 110, 101], [98, 50, 97, 99])
    out = _measured(pd.concat([long, short]), lambda *_: stored(bars, "H1"))
    assert out.loc[0, ["mae", "mfe"]].tolist() == pytest.approx([0.02, 0.05])
    assert out.loc[1, ["mae", "mfe"]].tolist() == pytest.approx([6 / 104, 7 / 104])


def test_a_position_added_to_and_then_rolled_is_a_trade_of_each_contract() -> None:
    from tests.engine.test_futures_roll import BEFORE, HOLD, NOV_ROLLED, _backtest, _long

    rolled = NOV_ROLLED.copy()
    held, added = rolled.index[1:3]
    # Two units bought at 20,000 fall 400, a third is added at 20,300, and the three, at 20,100 on
    # average, are up 300 each at best. The next contract opens 450 lower.
    rolled.loc[held, ["low", "high"]] = [19_600.0, 20_100.0]
    rolled.loc[added:BEFORE, ["open", "high", "low", "close"]] += 300.0
    rolled.loc[BEFORE, "high"] = 20_400.0
    backtest, _, _ = _backtest(rolled, HOLD | {held: [_long(1.0)]})
    events = pd.DataFrame(backtest.build_output().position_events).assign(run_id="r")
    out = _measured(events, lambda *_: stored(rolled, "D1", "XTAIFEX"), "D1")

    assert out.loc[0, "mae"] == pytest.approx(2 * 400 / (3 * 20_100))
    assert out.loc[0, "mfe"] == pytest.approx(3 * 300 / (3 * 20_100))
    assert out.loc[1, ["mae", "mfe"]].tolist() == pytest.approx([30 / 19_850] * 2)


def test_a_switch_bars_prices_are_not_an_expiring_contracts() -> None:
    from tests.console.sample_data import trade_excursions
    from tests.engine.test_futures_roll import HOLD, NOV_ROLLED, SYMBOL, _backtest

    backtest, _, _ = _backtest(NOV_ROLLED, HOLD)
    records = backtest.build_output().position_events
    events = pd.DataFrame(records).assign(run_id="r")
    trades = queries.pooled_trades(events, pd.DataFrame())
    params, _ = queries.excursion_params(
        trades, pd.DataFrame({"run_id": ["r"], "timeframe": ["D1"]})
    )
    bars = stored(NOV_ROLLED, "D1", "XTAIFEX")
    out = queries.with_excursions(trades, trade_excursions(params, lambda *_: bars))

    assert params[5] == [True, False]
    # Held at 20,000 on bars 30 points either way; the next contract opens 150 lower.
    assert out.loc[0, ["mae", "mfe"]].tolist() == pytest.approx([0.0015, 0.0015])
    library = compute_trade_lifecycle_outcomes(records, {SYMBOL: NOV_ROLLED})
    assert (100 * out["mae"]).tolist() == pytest.approx(library["mae"].tolist())
    assert (100 * out["mfe"]).tolist() == pytest.approx(library["mfe"].tolist())


def test_a_regular_session_bar_before_the_switch_counts_whole() -> None:
    """The switch is the after-hours open: later than the bar's end, sooner than a day after its
    start."""
    from tests.console.sample_data import trade_excursions
    from tests.engine.test_futures_roll import SYMBOL, _backtest, _long, _spliced

    sessions = pd.bdate_range("2026-11-10", "2026-11-20", tz="UTC")
    opens = sessions + pd.Timedelta(minutes=45)
    rolled = _spliced(opens, {"TX202611": 20_000.0, "TX202612": 19_850.0})
    last = rolled.index[rolled["contract"] == "TX202611"][-1]
    rolled.loc[last, ["low", "high"]] = [19_900.0, 20_200.0]
    backtest, _, _ = _backtest(rolled, {opens[0]: [_long()]}, session_mode="regular")
    records = backtest.build_output().position_events
    trades = queries.pooled_trades(pd.DataFrame(records).assign(run_id="r"), pd.DataFrame())
    params, _ = queries.excursion_params(
        trades, pd.DataFrame({"run_id": ["r"], "timeframe": ["D1"]})
    )
    assert params[5] == [True, False]
    assert last < pd.Timestamp(params[3][0], unit="s", tz="UTC") < last + pd.Timedelta(days=1)

    bars = stored(rolled, "D1", "XTAIFEX")
    out = queries.with_excursions(trades, trade_excursions(params, lambda *_: bars))
    assert out.loc[0, ["mae", "mfe"]].tolist() == pytest.approx([0.005, 0.01])
    library = compute_trade_lifecycle_outcomes(records, {SYMBOL: rolled})
    assert (100 * out["mae"]).tolist() == pytest.approx(library["mae"].tolist())
    assert (100 * out["mfe"]).tolist() == pytest.approx(library["mfe"].tolist())


def test_excursions_read_fills_that_name_a_contract_beside_fills_that_do_not() -> None:
    """An account's earlier run traded a venue's alias, its next one a series librae rolls."""
    at = pd.Timestamp("2026-11-10 07:00", tz="UTC")
    switch = pd.Timestamp("2026-11-16 07:00", tz="UTC")
    alias, rolled = (
        position_events(
            [(at, "open", 1.0, 1.0, run_id), (switch, "close", 1.0, 1.0, run_id)], symbol=symbol
        )
        for run_id, symbol in (("alias", "MXFR1"), ("rolled", "TXR1"))
    )
    # As the database reader builds them, so that a NULL beside text reads back as NaN.
    rows = pd.concat([alias.assign(contract=None), rolled.assign(contract="TX202611")])
    events = pd.DataFrame(list(rows.itertuples(index=False, name=None)), columns=rows.columns)
    trades = queries.pooled_trades(events, pd.DataFrame())

    params, _ = queries.excursion_params(
        trades, pd.DataFrame({"run_id": ["alias", "rolled"], "timeframe": ["D1", "D1"]})
    )
    assert params[5] == [False, True]


def test_mae_and_mfe_are_moves_against_and_for_the_side_in_entry_price_terms() -> None:
    at = NOW - pd.Timedelta(hours=2)
    events = pd.concat(
        [
            *(
                position_events(
                    [(at, "open", 1.0, 100.0), (NOW, "close", 1.0, price)], side, symbol
                )
                for symbol, side, price in (
                    ("A", "long", 104.0),
                    ("B", "short", 103.0),
                    ("C", "long", 90.0),
                    ("D", "long", 70.0),
                )
            ),
            pd.DataFrame([_exit_event(NOW, "E", 1.0) | {"run_id": "r"}]),
            pd.DataFrame([_exit_event(NOW, "F", 1.0, group_id="pair") | {"run_id": "r"}]),
        ]
    )
    trades = queries.pooled_trades(events, pd.DataFrame())
    # D's run stored no bars.
    rows = pd.DataFrame(
        {"stretch": range(4), "bars": [5, 5, 5, 0], "missing": False, "low": 95.0, "high": 108.0}
    )
    out = queries.with_excursions(trades, rows).set_index("symbol")
    # A long's adverse move is down and a short's up; MFE is the other way.
    assert out.loc["A", ["mae", "mfe"]].tolist() == pytest.approx([0.05, 0.08])
    assert out.loc["B", ["mae", "mfe"]].tolist() == pytest.approx([0.08, 0.05])
    # The exit fill is a price the trade reached, whatever the bars say.
    assert out.loc["C", "mae"] == pytest.approx(0.10)
    # No stored bars, no opening fill to say what else entered the position, or several legs.
    blank = out.drop(index=["A", "B", "C"])
    assert len(blank) == 3 and blank[["mae", "mfe"]].isna().all().all()
    stats = queries.excursion_stats(out.drop(index="C"))
    assert stats["avg_mae"] == pytest.approx(0.065) and stats["worst_mae"] == pytest.approx(0.08)
    assert stats["edge_ratio"] == pytest.approx(0.065 / 0.065)
    assert stats["excursion_trades"] == 2


def test_a_trade_with_a_stretch_no_bars_are_stored_for_has_no_excursion() -> None:
    fills = [(HOURS[0], "open", 1, 100), (HOURS[1], "add", 1, 110), (HOURS[3], "close", 2, 115)]
    trades = queries.pooled_trades(position_events(fills), pd.DataFrame())
    rows = pd.DataFrame(
        {"stretch": [0, 1], "bars": [0, 3], "missing": False, "low": 95.0, "high": 120.0}
    )
    assert queries.with_excursions(trades, rows)[["mae", "mfe"]].isna().all().all()


def test_excursions_start_at_the_fill_that_opened_the_position_whatever_run_made_it() -> None:
    fills = [
        (minute(0, 0), "open", 1.0, 9.0, "r1"),
        (minute(0, 30), "add", 1.0, 11.0, "r2"),
        (minute(1, 0), "reduce", 1.0, 10.0, "r2"),
        (minute(2, 0), "close", 1.0, 10.0, "r3"),
    ]
    events = position_events(fills)
    trades = queries.pooled_trades(events, pd.DataFrame(), _continued(events))
    params, bars = queries.excursion_params(
        trades, pd.DataFrame({"run_id": ["r1", "r2", "r3"], "timeframe": ["M5"] * 3})
    )

    # Open to add, add to the first exit, add to the second.
    assert params[:2] == ([0, 0, 1, 2, 2], [1, 2, 2, 2, 3])
    assert params[4] == [9.0, 9.0, 11.0, 11.0, 11.0]
    # Two half hours and one of an hour and a half, and the bars at their ends.
    assert bars == 6 + 6 + 18 + 3 * 2


def test_excursions_read_single_leg_trades() -> None:
    at = NOW - pd.Timedelta(hours=1)
    hedge = [
        _exit_event(NOW, "B", 10.0, group_id="hedge"),
        _exit_event(NOW, "C", -6.0, group_id="hedge"),
    ]
    alone = position_events([(at, "open", 1.0, 10.0), (NOW, "close", 1.0, 10.0)])
    events = pd.concat([alone, pd.DataFrame(hedge).assign(run_id="r")])
    trades = queries.pooled_trades(events, pd.DataFrame())
    params, bars = queries.excursion_params(
        trades, pd.DataFrame({"run_id": ["r"], "timeframe": ["M5"]})
    )
    assert params[:2] == ([0], [1]) and params[6:] == (["r"], ["A"])
    assert bars == 12 + 2
    assert (
        queries.excursion_params(trades, pd.DataFrame(columns=["run_id", "timeframe"]))[0] is None
    )


def test_trade_returns_drop_financing_older_than_cut_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Funding before the oldest event shown accrued while events now cut
    away changed the position, so it cannot be replayed against the rest."""
    monkeypatch.setattr(queries, "HISTORY_ROWS", 1)
    events = pd.DataFrame([_exit_event(NOW, "A", 5.0)])
    financing = pd.DataFrame([_funding(NOW - pd.Timedelta(days=1), "A", -2.0)])

    assert queries.trade_list(events, financing)["net_return"].tolist() == pytest.approx([0.05])


def test_margin_total_is_unknown_when_any_position_lacks_it() -> None:
    snapshot = pd.DataFrame(
        {
            "initial_margin": [100.0, 20.0, None, 40.0, 10.0],
        }
    )
    assert pd.isna(queries.complete_total(snapshot["initial_margin"]))
    assert queries.complete_total(pd.Series(dtype=float)) == 0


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

    # The range runs to the last instant of the newest bar's bucket, which BETWEEN includes.
    hour = pd.Timedelta(hours=1) - pd.Timedelta(microseconds=1)
    start, end = queries.price_window("H1", "H1", latest)
    assert end == latest + hour
    assert start == latest - pd.Timedelta(hours=queries.DEFAULT_WINDOW_BARS)

    pad = pd.Timedelta(hours=queries.TRADE_PAD_BARS)
    assert queries.price_window("H1", "H1", latest, (entry, exit_)) == (
        entry - pad,
        exit_ + pad + hour,
    )
    assert (
        queries.price_window("D1", "D1", latest, (entry, exit_))[0]
        == (entry - queries.TRADE_PAD_BARS * pd.Timedelta(days=1)).normalize()
    )
    # Both ends fall on bucket edges, so no edge bucket is built from part of its bars.
    start, end = queries.price_window("M1", "H4", latest + pd.Timedelta(minutes=97))
    assert start == queries.bucket_start(start, "H4")
    assert end + pd.Timedelta(microseconds=1) == queries.bucket_start(latest, "H4") + pd.Timedelta(
        hours=4
    )


def test_bars_are_read_by_time_range_not_sliced_from_a_full_load() -> None:
    assert "ts BETWEEN %s AND %s" in queries.RUN_BARS_BETWEEN
    assert "LIMIT %s" in queries.RUN_BARS_BETWEEN


def _contract_bars() -> pd.DataFrame:
    return make_signal_outcome_contract_ohlcv().rename_axis("ts").reset_index()


def test_bars_after_a_signal_count_from_the_next_open_to_the_open_that_many_bars_later() -> None:
    """However many bars are followed, that many are measured: from memory and from the database."""
    ts = pd.date_range("2026-03-01", periods=6, freq="h", tz="UTC")
    bars = pd.DataFrame({"ts": ts, "open": [90.0, 100, 101, 104, 105, 107]})
    bars = bars.assign(close=[100.0, 102, 103, 105, 108, 109])
    bars = bars.assign(high=bars["close"] + 2, low=bars["open"] - 1)
    at, none = ts[:1], ts[:0]
    for count, price, high in ((1, 101, 104), (2, 104, 105), (3, 105, 107)):
        params = queries.signal_window_params("run", "S", at, count, "H1")
        for windows in (
            queries.measure_windows(bars, at, none, count, "H1"),
            queries.read_windows(signal_reference.signal_windows(bars, params), none, count),
        ):
            assert windows.steps[-1] == count and windows.steps[0] == 1
            assert windows.changes[0, -1] == pytest.approx(price / 100 - 1)
            assert windows.highs[0, -1] == pytest.approx(high / 100 - 1)
            assert windows.lows[0, -1] == pytest.approx(-0.01)
            assert pd.Timestamp(windows.ends[0, -1], tz="UTC") == ts[count + 1]
        # The average bar is every bar measured the same way, and as many are left out at the end.
        read, _ = _read_average(bars, count)
        moves = bars["open"].shift(-count - 1) / bars["open"].shift(-1) - 1
        assert read["change"][count] == pytest.approx(moves.mean())
        assert read["count"][count] == moves.count() == 5 - count


def test_a_window_without_the_open_it_ends_at_goes_to_the_last_close() -> None:
    ts = pd.date_range("2026-03-01", periods=4, freq="h", tz="UTC")
    bars = pd.DataFrame({"ts": ts, "open": 100.0, "high": 103.0, "low": 99.0, "close": 102.0})
    for horizon in (3, 5):  # with all of its bars, and without
        params = queries.signal_window_params("run", "S", ts[:1], horizon, "H1")
        for windows in (
            queries.measure_windows(bars, ts[:1], ts[:0], horizon, "H1"),
            queries.read_windows(signal_reference.signal_windows(bars, params), ts[:0], horizon),
        ):
            assert not windows.measured.any() and np.isnat(windows.ends[0, -1])
            assert windows.rows[["end_price", "end_range"]].iloc[0].tolist() == [102.0, 0.04]


@pytest.mark.parametrize(
    ("signal", "held"),
    [(1, 4), (1, 5), (5, 1), (4, 1), (2, 8)],
    ids=["to a session's open", "over the closure", "in a session", "the closure", "two closures"],
)
def test_price_moves_as_much_as_a_market_trade_of_that_length_makes(signal, held) -> None:
    """A trade in at the open after its signal and out at the open N bars on, closures and all."""
    from librae import Backtest

    from tests.engine.test_backtest_engine import (
        SignalDrivenStrategy,
        _make_multiindex_df,
        _zero_cost,
    )

    frame = _make_multiindex_df([100.0 + 2 * (bar % 3) for bar in range(14)])
    # Three sessions, each opening far from the last close.
    session = np.searchsorted([6, 10], np.arange(14), side="right")
    frame[["open", "high", "low", "close"]] *= np.array([1.0, 0.9, 1.05])[session][:, None]
    frame["open"] -= 0.3
    frame["low"] -= 0.3
    ts = frame.index.get_level_values("datetime") + pd.to_timedelta(15 * session, unit="h")
    frame.index = pd.MultiIndex.from_arrays(
        [frame.index.get_level_values("symbol"), ts], names=frame.index.names
    )
    frame.iloc[signal, frame.columns.get_loc("entry_signal")] = True
    frame.iloc[signal + held, frame.columns.get_loc("exit_signal")] = True
    settings = {"cost_model": _zero_cost(), "data_source": "test", "currency": "USDT"}
    backtest = Backtest(frame, SignalDrivenStrategy(), initial_balance=10_000, **settings)
    (trade,) = backtest.run().trades
    assert trade.periods_held == held

    bars = frame.droplevel("symbol").rename_axis("ts").reset_index()
    at, horizon = pd.DatetimeIndex(bars["ts"].iloc[[signal]]), queries.bars_after(held)
    params = queries.signal_window_params("run", "S", at, horizon, "H1")
    outcome = compute_trade_lifecycle_outcomes(
        backtest.build_output().position_events, {"BTCUSDT": frame.droplevel("symbol")}
    ).iloc[0]
    for windows in (
        queries.measure_windows(bars, at, at[:0], horizon, "H1"),
        queries.read_windows(signal_reference.signal_windows(bars, params), at[:0], horizon),
    ):
        assert windows.changes[0, -1] == pytest.approx(trade.exit_price / trade.entry_price - 1)
        assert 100 * windows.highs[0, -1] == pytest.approx(outcome["mfe"])
        assert -100 * windows.lows[0, -1] == pytest.approx(outcome["mae"])
        assert pd.Timestamp(windows.rows["starts"][0], tz="UTC") == trade.entry_at
        assert pd.Timestamp(windows.ends[0, -1], tz="UTC") == trade.exit_at


def _to_next_open(bars: pd.DataFrame) -> pd.DataFrame:
    """``bars`` as if each went on to the open of the next: what the library's function, which
    ends at a close, has to be given to end where a window does."""
    after = bars["open"].shift(-1)
    held = bars.assign(
        close=after,
        high=np.maximum(bars["high"], after),
        low=np.minimum(bars["low"], after),
    )
    return held.iloc[:-1]


def test_the_measured_moves_agree_with_the_library_on_every_bar() -> None:
    """The library's offsets count the bars after the first one a window holds."""
    bars, _ = sample("run-signal-random")
    # Every other bar, so that prices jump between one bar's close and the next one's open.
    bars = bars.head(600).iloc[::2].reset_index(drop=True)
    library = compute_signal_outcomes(
        pd.DatetimeIndex(bars["ts"]), _to_next_open(bars.set_index("ts")), 24, "long", "open"
    )
    for offset in (1, 5, 24):
        ours = _every_window(bars, offset + 1)
        known = ours.measured
        theirs = library[library["bar_offset"] == offset]
        assert bars["ts"][known].tolist() == pd.to_datetime(theirs["ts"]).tolist()
        assert 100 * ours.changes[known, -1] == pytest.approx(theirs["forward_return"].to_numpy())
        assert 100 * ours.highs[known, -1] == pytest.approx(theirs["mfe"].to_numpy())
        assert -100 * ours.lows[known, -1] == pytest.approx(theirs["mae"].to_numpy())


def _days(rows: list[tuple[float, float, float]], opens: object = 100.0) -> pd.DataFrame:
    """Daily bars from their high, low and close."""
    ts = pd.date_range("2026-03-01", periods=len(rows), freq="D", tz="UTC")
    high, low, close = zip(*rows, strict=True)
    return pd.DataFrame({"ts": ts, "open": opens, "high": high, "low": low, "close": close})


def _every_window(bars: pd.DataFrame, horizon: int, changes: list = ()) -> queries.Windows:
    """The window after every bar."""
    at, changes = pd.DatetimeIndex(bars["ts"]), pd.DatetimeIndex(changes, tz="UTC")
    return queries.measure_windows(bars, at, changes, horizon, "H1")


def _moves(
    fired: pd.Series,
    bars: pd.DataFrame,
    horizon: int,
    *,
    calendar_id: str = "24/7",
    rolled: bool = False,
    since: pd.Timestamp | None = None,
    side: int = 0,
    values: float | list[float] = 1.0,
) -> queries.Windows:
    """The signals as the page measures them in a run whose bars it holds."""
    signals = pd.DataFrame({"ts": fired, "signal_value": values})
    known = queries.signal_bars(bars, signals, side, since)
    changes = queries.contract_changes(bars["ts"], calendar_id, rolled=rolled)
    return queries.measure_windows(bars, known, changes, horizon, "H1")


def _average(bars: pd.DataFrame, horizon: int, *, sells: bool = False, **how: object) -> pd.Series:
    """What followed the average bar, over the whole horizon."""
    windows = _moves(bars["ts"], bars, horizon, **how)
    return queries.signal_summary(windows, sells=sells, whole=True).iloc[-1]


def test_the_signal_figures_match_ones_worked_out_by_hand() -> None:
    """From the next bar's open to the open two bars on, and how far price went on the way.

    ====  ======  =============  ===========  ===========
    bar   signal  opens          highest      lowest
    ====  ======  =============  ===========  ===========
    0     yes     100, 102: +2%  103: +3%     98: -2%
    1             100, 101: +1%  103: +3%     98: -2%
    2     yes     100, 104: +4%  106: +6%     96: -4%
    3             100, 99: -1%   107.05: +7%  96.95: -3%
    4             100, 101: +1%  101: +1%     94.26: -6%
    ====  ======  =============  ===========  ===========

    The highest after bar 4 is the open it ends at. Bars 5 to 7 have no open two bars on. The
    prices after bars 2 to 4 are multiples of what they start at: 102, 101 and 106.08.
    """
    bars = _days(
        [
            (100, 100, 100),
            (101, 99, 100),
            (103, 98, 102),
            (102, 100, 101),
            (1.06 * 102, 0.96 * 102, 104),
            (1.04 * 102, 104, 105),
            (101, 0.99 * 101, 101),
            (108, 107, 107),
        ],
        opens=[100, 100, 100, 102, 101, 1.04 * 102, 0.99 * 101, 1.01 * 1.04 * 102],
    )
    moves = _moves(bars["ts"].iloc[[0, 2, 6]], bars, 2)
    assert moves.measured.tolist() == [True, True, False]
    row, average = queries.signal_summary(moves).iloc[-1], _average(bars, 2)

    assert row["count"] == 2 and row["separate"] == 2 and row["rises"] == 1.0
    assert row["change"] == pytest.approx(0.03)  # (2 + 4) / 2
    # 1.96 standard errors: the deviation of 2 and 4 is √2, over √2 of them.
    assert row["change_error"] == pytest.approx(0.0196)
    # The average bar is every bar, the two with a signal too.
    assert average["change"] == pytest.approx(0.07 / 5)  # (2 + 1 + 4 - 1 + 1) / 5
    assert average["count"] == 5 and average["rises"] == pytest.approx(4 / 5)
    assert average["change_error"] == average["edge_error"] == 0.0

    # To buy, up is favorable: (3 + 6) / 2 over (2 + 4) / 2.
    assert (row["mfe"], row["mae"]) == pytest.approx((0.045, 0.03))
    assert row["edge"] == pytest.approx(1.5)
    rose = [0.03, 0.03, 0.06, 1.06 * 102 / 101 - 1, 0.01]
    fell = [0.02, 0.02, 0.04, 1 - 0.96 * 102 / 101, 1 - 0.99 * 101 / (1.04 * 102)]
    assert (average["mfe"], average["mae"]) == pytest.approx((sum(rose) / 5, sum(fell) / 5))
    assert average["edge"] == pytest.approx(sum(rose) / sum(fell))
    # Both signals went 1.5 times as far up as down, so nothing says the ratio could be another.
    assert row["edge_error"] == pytest.approx(0.0, abs=1e-12)
    # To sell, down is, and nothing else changes.
    sell, usual = queries.signal_summary(moves, sells=True).iloc[-1], _average(bars, 2, sells=True)
    assert (sell["mfe"], sell["mae"]) == pytest.approx((0.03, 0.045))
    assert sell["edge"] == pytest.approx(2 / 3) and usual["edge"] == pytest.approx(
        1 / average["edge"]
    )
    assert sell["change"] == row["change"] and sell["rises"] == row["rises"]


def test_the_ratio_of_excursions_is_as_uncertain_as_its_draws_are_apart() -> None:
    """Many draws of the same signals give ratios that spread as wide as one draw says."""
    rng, ratios, said = np.random.default_rng(5), [], []
    count = 400
    ts = pd.date_range("2026-01-01", periods=2 * count + 1, freq="D", tz="UTC")
    for _ in range(300):
        up, down = rng.exponential(0.02, (2, len(ts)))
        bars = pd.DataFrame({"ts": ts, "open": 100.0, "close": 100.0})
        bars = bars.assign(high=100 * (1 + up), low=100 * (1 - down))
        row = queries.signal_summary(_moves(bars["ts"].iloc[: 2 * count - 1 : 2], bars, 1)).iloc[-1]
        assert row["separate"] == count
        ratios.append(row["edge"])
        said.append(row["edge_error"])
    assert np.mean(ratios) == pytest.approx(1.0, abs=0.01)
    assert np.mean(said) == pytest.approx(1.96 * np.std(ratios), rel=0.15)


def test_a_signal_the_bars_cannot_measure_is_kept_but_not_averaged() -> None:
    bars = _contract_bars()
    before = pd.Series([bars["ts"][0] - pd.Timedelta(hours=5)])
    assert _moves(before, bars, 1).rows.empty

    late = _moves(bars["ts"].iloc[[-1]], bars, 1)
    assert late.measured.tolist() == [False] and late.rows["start_price"].isna().all()
    summary = queries.signal_summary(late)
    assert summary["count"].tolist() == [0] and summary["change"].isna().all()
    # Each length covers the signals that have that many bars after them.
    longer = queries.signal_summary(_moves(bars["ts"].head(1), bars, len(bars)))
    assert longer["count"].iloc[0] == 1 and longer["count"].iloc[-1] == 0


def test_bars_from_before_the_run_decided_are_not_compared_with() -> None:
    """A sim stores the history it warms up on; no signal was looked for there."""
    opens = [100.0] * 14 + [110.0] + [121.0] * 11
    bars = _days([(price + 1, price - 1, price) for price in opens], opens)
    fired, since = bars["ts"].iloc[[4, 18]], bars["ts"][16]

    # The two rises are over before the first bar the run decided on.
    assert _average(bars, 1)["change"] > 0.005
    assert _average(bars, 1, since=since)["change"] == 0.0
    assert len(_moves(fired, bars, 1).rows) == 2
    assert _moves(fired, bars, 1, since=since).rows["ts"].tolist() == [fired.iloc[1]]
    # Bar 16 is the first decided on, and it and all others but the last two are measured.
    assert _average(bars, 1, since=since)["count"] == 8


def test_each_side_of_the_signals_is_measured_apart() -> None:
    bars = _days([(101, 99, 100)] * 8)
    fired, values = bars["ts"].iloc[[0, 1, 3]], [1.0, -1.0, -2.0]

    assert _moves(fired, bars, 1, values=values).rows["ts"].tolist() == fired.tolist()
    for side, places in ((1, [0]), (-1, [1, 2])):
        moves = _moves(fired, bars, 1, values=values, side=side)
        assert moves.rows["ts"].tolist() == fired.iloc[places].tolist()


@pytest.mark.parametrize(
    ("bars", "timeframe", "calendar_id", "text"),
    [
        (24, "H8", "24/7", "8 days"),
        (24, "M5", "24/7", "2 h"),
        (1, "M5", "24/7", "5 min"),
        (24, "H1", "24/7", "1 day"),
        (300, "M5", "24/7", "25 h"),
        # A market that closes: bars are trading time, never calendar days.
        (24, "M1", "XTAIFEX", "24 min of trading"),
        (300, "M1", "XTAIFEX", "5 h of trading"),
        (24, "H1", "XNYS", "about 24 h of trading"),
        (24, "D1", "XNYS", "24 trading days"),
        (1, "D1", "XNYS", "1 trading day"),
        (4, "W1", "XNYS", "4 weeks"),
    ],
)
def test_a_horizon_in_time_is_trading_time_where_the_market_closes(
    bars, timeframe, calendar_id, text
) -> None:
    assert queries.horizon_time(bars, timeframe, calendar_id) == text


def test_only_windows_that_share_no_bar_count() -> None:
    starts = np.array([0, 1, 2, 5, 9, 10, 11])
    assert queries.non_overlapping(starts, starts + 5).tolist() == (
        [True, False, False, True, False, True, False]
    )

    bars = _days([(101, 99, 100)] * 60, opens=100 + np.arange(60) % 2)
    burst = queries.signal_summary(_moves(bars["ts"].iloc[10:20], bars, 24)).iloc[-1]
    # Ten signals that share their bars are one observation, which has no error to tell.
    assert burst["count"] == 10 and burst["separate"] == 1 and np.isnan(burst["change_error"])
    # One bar after each is a bar of its own; two bars are shared with the next signal.
    for horizon, count in ((1, 10), (2, 5)):
        apart = queries.signal_summary(_moves(bars["ts"].iloc[10:20], bars, horizon)).iloc[-1]
        assert apart["separate"] == count
    two = _moves(bars["ts"].iloc[[0, 1, 23, 24]], bars, 24)
    row = queries.signal_summary(two).iloc[-1]
    changes = two.changes[:, -1]
    # Two do not overlap. One stands for three signals and the other for itself, so they are as
    # sure as 4² / (3² + 1²) that count alike.
    assert row["separate"] == pytest.approx(1.6)
    assert row["change_error"] == pytest.approx(1.96 * changes.std(ddof=1) / 1.6**0.5)


def test_a_streak_of_signals_does_not_make_the_average_look_surer_than_it_is() -> None:
    """Forty signals on their own and a hundred bars in a row, on prices they say nothing of."""
    rng, called = np.random.default_rng(0), 0
    ts = pd.date_range("2026-01-01", periods=4_000, freq="h", tz="UTC")
    for _ in range(100):
        close = 100 * np.exp(np.cumsum(rng.normal(0, 0.002, len(ts))))
        opens = np.r_[100.0, close[:-1]]
        bars = pd.DataFrame({"ts": ts, "open": opens, "close": close})
        bars = bars.assign(high=np.maximum(opens, close), low=np.minimum(opens, close))
        streak = rng.integers(3_800) + np.arange(100)
        fired = ts[np.union1d(rng.choice(3_900, 40, replace=False), streak)]
        moves = _moves(pd.Series(fired), bars, 24)
        row = queries.signal_summary(moves).iloc[-1]
        called += abs(row["change"] - _average(bars, 24)["change"]) > row["change_error"]
    assert called <= 10  # 5 are expected


def test_a_streak_beside_lone_signals_is_worth_few_of_them() -> None:
    """Thirty windows that do not overlap, one of which stands for a hundred signals in a row."""
    bars = _days([(102, 99, 100)] * 3_300, opens=100 + np.arange(3_300) % 3)
    places = [*range(0, 2_900, 100), *range(3_000, 3_100)]
    windows = _moves(bars["ts"].iloc[places], bars, 100)
    worth = 129**2 / (29 + 100**2)
    assert queries.signal_summary(windows)["separate"].iloc[-1] == pytest.approx(worth)
    # One bar after each shares nothing.
    assert queries.signal_summary(windows)["separate"].iloc[0] == 129
    # The periods to compare are picked, and each judged, by the same count.
    halves = queries.Periods(
        "part", pd.DatetimeIndex(bars["ts"].iloc[[0, 2_950, 3_299]]), ["lone", "streak"]
    )
    everything = np.ones(len(places), dtype=bool)
    assert queries.separate_by_period(windows, everything, halves).tolist() == [29, 1]


def test_signals_that_stand_for_as_many_each_all_count() -> None:
    bars = _days([(102, 99, 100)] * 400, opens=100 + np.arange(400) % 3)
    for places in (np.arange(0, 300, 7), np.arange(300)):  # apart, and on every bar
        moves = _moves(bars["ts"].iloc[places], bars, 5)
        row, changes = queries.signal_summary(moves).iloc[-1], moves.changes[:, -1]
        assert row["separate"] == len(places) / (1 if places[1] > 5 else 5)
        assert row["change_error"] == pytest.approx(
            1.96 * changes.std(ddof=1) / np.sqrt(row["separate"])
        )


def _counted(observed: object) -> Callable[[queries.Periods], np.ndarray]:
    """How many of the times ``observed`` each of some periods has."""
    return lambda periods: np.bincount(periods.of(observed), minlength=len(periods.labels))


def _periods(first: str, last: str, *observed: pd.DatetimeIndex) -> tuple[str, list[str]]:
    found = queries.calendar_periods(
        *(pd.Timestamp(ts, tz="UTC") for ts in (first, last)),
        "UTC",
        _counted(pd.DatetimeIndex(np.concatenate(observed), tz="UTC")),
        30,
    )
    assert len(found.edges) == max(len(found.labels), 1) + 1
    return found.unit, found.labels


def _every(freq: str, first: str, last: str) -> pd.DatetimeIndex:
    return pd.date_range(first, last, freq=freq)


def test_periods_are_the_shortest_in_which_most_have_enough_observations() -> None:
    half = ("2026-01-05", "2026-06-30")
    unit, labels = _periods(*half, _every("8h", *half))
    assert unit == "month" and labels == [f"2026-0{n}" for n in range(1, 7)]
    # One each weekday is some 21 a month.
    assert _periods(*half, _every("B", *half)) == ("quarter", ["2026 Q1", "2026 Q2"])
    # More months than fit a table, and then more quarters.
    long = ("2025-01-01", "2026-01-31")
    assert _periods(*long, _every("8h", *long))[0] == "quarter"
    longer = ("2021-06-15", "2024-06-14")
    unit, labels = _periods(*longer, _every("8h", *longer))
    assert (unit, labels) == ("year", ["2021", "2022", "2023", "2024"])
    # Years are not too many: nothing longer would take their place.
    longest = ("2005-01-01", "2026-12-01")
    assert len(_periods(*longest, _every("D", *longest))[1]) == 22


def test_periods_need_half_of_those_with_observations_and_two_with_enough() -> None:
    year = ("2026-01-01", "2026-12-31")
    dense = [_every("8h", f"2026-{month}-01", f"2026-{month}-20") for month in ("03", "05")]
    sparse = [_every("D", f"2026-{month}-01", f"2026-{month}-05") for month in ("07", "08")]
    assert _periods(*year, *dense)[0] == "month"  # the empty months do not count against it
    assert _periods(*year, *dense, *sparse)[0] == "month"
    assert _periods(*year, dense[0], *sparse) == ("", [])
    assert _periods(*year, _every("W", *year)) == ("", [])


@pytest.mark.parametrize("zone", ["Asia/Taipei", "America/New_York", "America/Havana", "UTC"])
def test_a_period_starts_at_midnight_where_the_reader_is(zone) -> None:
    """Havana sets its clocks back at midnight, onto the hour that ends the day before."""
    first, last = (pd.Timestamp(ts, tz="UTC") for ts in ("2026-06-10", "2026-12-20"))
    days = pd.date_range(first, last, freq="h")
    periods = queries.calendar_periods(first, last, zone, _counted(days), 30)
    local = periods.edges.tz_convert(zone)
    assert local.strftime("%Y-%m").tolist() == [*periods.labels, "2027-01"]
    assert set(local.hour) == {0}
    second = pd.Timedelta(seconds=1)
    for n, start in enumerate(periods.edges[1:-1], 1):
        assert periods.of([start - second, start]).tolist() == [n - 1, n]
    assert periods.of([first, last]).tolist() == [0, len(periods.labels) - 1]


def _differences(
    bars: pd.DataFrame, places: object, horizon: int, **how: object
) -> tuple[pd.DataFrame, queries.Windows, pd.DataFrame, np.ndarray]:
    windows = _moves(bars["ts"].iloc[places], bars, horizon, **how)
    every = _moves(bars["ts"], bars, horizon, **how)
    until = queries.average_until(every, pd.DatetimeIndex(windows.rows["ts"]))
    enough = queries.enough_before(until, horizon)
    return queries.over_time(windows, until, enough), windows, until, enough


def test_each_signal_is_added_up_against_the_average_known_by_then(monkeypatch) -> None:
    """Two bars after: the change after a bar is known at the open three bars on.

    ====  ======  ===========================  ==================
    bar   change  known by then                less their average
    ====  ======  ===========================  ==================
    0     +1%     none
    1     +3%     none
    2     +2%     none
    3     -1%     bar 0: +1%                   -2%
    4     +6%     bars 0 and 1: +2%            +4%
    5     +1%     bars 0 to 2: +2%             -1%
    ====  ======  ===========================  ==================
    """
    opens = [100, 100, 100, 101, 103, 1.02 * 101, 0.99 * 103]
    opens += [1.06 * opens[5], 1.01 * opens[6]]
    bars = _days([(110, 90, 100)] * 9, opens)
    monkeypatch.setattr(queries, "FEW_SIGNALS", 0.5)  # one bar is enough of an average

    line, windows, until, enough = _differences(bars, [2, 3, 4, 5, 6], 2)
    assert until["count"].tolist() == [0, 1, 2, 3, 4]
    assert until["average"].tolist()[1:4] == pytest.approx([0.01, 0.02, 0.02])
    # Bar 2 has nothing before it to be compared with, and bar 6 no open two bars on.
    assert line["ts"].tolist() == bars["ts"].iloc[[3, 4, 5]].tolist()
    assert line["difference"].tolist() == pytest.approx([-0.02, 0.04, -0.01])
    assert line["total"].tolist() == pytest.approx([-0.02, 0.02, 0.01])

    edges = pd.DatetimeIndex(bars["ts"].iloc[[0, 4, 8]])
    periods = queries.Periods("month", edges, ["early", "late"])
    rows = queries.period_differences(windows, until, enough, periods)
    assert rows.index.tolist() == ["early", "late", "All"]
    assert rows["count"].tolist() == [1, 2, 3]
    assert rows["difference"].tolist() == pytest.approx([-0.02, 0.015, 0.01 / 3])
    # The windows of bars 4 and 5 share a bar, so they are one observation, and say no error.
    assert rows["separate"].tolist() == pytest.approx([1, 1, 3**2 / (1 + 2**2)]) and np.isnan(
        rows["error"].iloc[1]
    )


def test_a_periods_error_is_half_its_95_percent_interval() -> None:
    bars, _ = sample("run-signal-random")
    line, windows, until, enough = _differences(bars, np.arange(0, 8_000, 10), 5)
    first, last = bars["ts"].iloc[[0, -1]]
    periods = queries.calendar_periods(
        first, last, "UTC", _counted(line["ts"]), queries.FEW_SIGNALS
    )
    assert periods.unit == "month"
    rows = queries.period_differences(windows, until, enough, periods)
    # Five bars each, ten apart: every signal is an observation of its own.
    by_period = line["difference"].groupby(periods.of(line["ts"]))
    expected = 1.96 * by_period.std() / np.sqrt(by_period.count())
    assert rows["error"].iloc[:-1].dropna().tolist() == pytest.approx(expected.tolist())


def test_the_reasons_signals_are_left_out_add_up() -> None:
    ts = pd.date_range("2026-11-10", periods=1_500, freq="10min", tz="UTC")
    bars = pd.DataFrame({"ts": ts, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0})
    changes = queries.contract_changes(bars["ts"], "XTAIFEX", rolled=True)
    at = int(ts.searchsorted(changes[0]))
    places = [100, at - 3, at - 2, 1_490, 1_499]
    windows = queries.measure_windows(bars, ts[places], changes, 12, "M10")
    # Seven were recorded; two of them share a bar with another, or come before the first decision.
    found = queries.left_out(windows, 7)
    assert found == {"crosses": 2, "ended": 2, "unlisted": 2}
    assert sum(found.values()) == 7 - windows.measured.sum()


def test_a_distribution_adds_up_and_gathers_what_lies_far_out() -> None:
    draws = np.random.default_rng(4)
    signals = np.r_[draws.normal(0.001, 0.01, 900), 0.8, 0.9, -0.5]
    usual = draws.normal(0, 0.01, 5_000)
    shares = queries.distribution(signals, usual)
    assert shares[["signals", "usual"]].sum().tolist() == pytest.approx([1, 1])
    # The ranges fit the bulk, so three moves far out share the outermost with the rest.
    low, high = shares["low"].iloc[0], shares["high"].iloc[-1]
    assert -0.06 < low < -0.02 and 0.02 < high < 0.06
    assert shares["beyond"].tolist() == [True, *[False] * (len(shares) - 2), True]
    inner = shares["low"].iloc[-1]
    assert shares["signals"].iloc[-1] == pytest.approx((signals > inner).mean())
    assert shares["signals"].iloc[-1] >= 2 / len(signals)
    # A price that did not change is in a range of its own kind: neither up nor down.
    around = shares[(shares["low"] < 0) & (shares["high"] > 0)]
    assert (around["low"] + around["high"]).tolist() == pytest.approx([0])


@pytest.mark.parametrize(
    ("signals", "usual"),
    [
        (np.zeros(40), np.zeros(90)),
        (np.full(40, 0.013), np.array([])),
        (np.linspace(0.01, 0.02, 40), np.linspace(-0.02, 0.01, 90)),
    ],
)
def test_a_distribution_without_far_moves_says_none_lie_beyond(signals, usual) -> None:
    shares = queries.distribution(signals, usual)
    assert shares["signals"].sum() == pytest.approx(1) and not shares["beyond"].any()
    if len(usual):
        assert shares["usual"].sum() == pytest.approx(1)
    else:
        assert shares["usual"].isna().all()


@pytest.mark.parametrize("horizon", [1, 6, 24])
def test_what_happens_later_does_not_move_the_line_before(horizon) -> None:
    bars, _ = sample("run-signal-random")
    places = np.sort(np.random.default_rng(2).choice(3_900, 300, replace=False))
    whole, *_ = _differences(bars.head(4_000), places, horizon)
    for known in (1_500, 2_345, 3_001):
        # Another future: every bar from this one on is at twice the price.
        other = bars.head(4_000).copy()
        prices = ["open", "high", "low", "close"]
        other.loc[known:, prices] = 2 * other.loc[known:, prices]
        changed, *_ = _differences(other, places, horizon)
        short, *_ = _differences(bars.head(known), places[places < known], horizon)
        # The windows that end before it are the same in all three.
        before = whole["ts"] < bars["ts"][known - horizon - 1]
        assert before.sum() > 20
        for line in (changed, short):
            pd.testing.assert_frame_equal(line[: before.sum()], whole[before])
        assert not changed["total"].equals(whole["total"])


def test_a_contract_change_is_in_no_average_a_signal_is_held_to() -> None:
    ts = pd.date_range("2026-11-10", periods=1_500, freq="10min", tz="UTC")
    changes = queries.contract_changes(pd.Series(ts), "XTAIFEX", rolled=True)
    price = np.where(ts < changes[0], 20_000.0, 19_000.0)
    bars = pd.DataFrame({"ts": ts, "open": price, "high": price, "low": price, "close": price})
    line, windows, *_ = _differences(
        bars, np.arange(200, 1_450, 2), 2, calendar_id="XTAIFEX", rolled=True
    )
    assert windows.rows["crosses"].any() and len(line) == windows.measured.sum()
    assert (line["total"] == 0).all()


def test_signals_are_left_out_until_the_run_knows_its_average() -> None:
    bars = _days([(101, 99, 100)] * 200)
    line, _, until, enough = _differences(bars, np.arange(1, 190, 2), 3)
    # Thirty windows of three bars are 90 bars: as many windows have ended by bar 93's open.
    assert until["count"][enough].iloc[0] == 90 and not enough[:46].any()
    assert line["ts"].iloc[0] == bars["ts"][93]
    assert queries.enough_before(until.assign(count=until["count"] / 7), 3, 7).tolist() == (
        enough.tolist()
    )


@pytest.mark.parametrize("horizon", [1, 5, 50, 400])
def test_a_long_runs_windows_are_the_ones_measured_from_its_bars(horizon) -> None:
    """The database gives a long run's prices window by window; here a plain loop does."""
    bars, _ = sample("run-signal-random")
    # Bars are missing, and the last windows run out of them.
    bars = bars.tail(700).drop(index=bars.index[-300:-280]).reset_index(drop=True)
    changes = pd.DatetimeIndex([bars["ts"][150], bars["ts"][400] + pd.Timedelta(minutes=5)])
    at = pd.DatetimeIndex(bars["ts"].iloc[[0, 5, *range(130, 160), 399, 400, 650, 675, 678, 679]])
    asked = at.append(pd.DatetimeIndex([bars["ts"].iloc[-1] + pd.Timedelta(days=1)]))

    params = queries.signal_window_params("run", "S", asked, horizon, "H1")
    read = queries.read_windows(signal_reference.signal_windows(bars, params), changes, horizon)
    measured = queries.measure_windows(bars, at, changes, horizon, "H1")
    signal_reference.assert_same_windows(read, measured)
    assert measured.rows["crosses"].any() and not measured.rows["crosses"].all()
    assert (measured.measured.any() and not measured.measured.all()) or horizon == 400


def test_windows_without_a_bar_after_the_signal_are_read_as_not_there() -> None:
    bars = _days([(101, 99, 100)] * 3)
    last = pd.DatetimeIndex(bars["ts"].tail(1))
    params = queries.signal_window_params("run", "S", last, 5, "D1")
    rows = signal_reference.signal_windows(bars, params)
    for asked in (rows, rows.head(0)):
        read = queries.read_windows(asked, last[:0], 5)
        assert len(read.rows) == len(asked) and not read.measured.any()
        assert read.rows["start_price"].isna().all() and not read.rows["crosses"].any()


def _read_average(
    bars: pd.DataFrame,
    horizon: int,
    every: int = 1,
    *,
    since: pd.Timestamp | None = None,
    changes: object = (),
    timeframe: str = "H1",
    sells: bool = False,
    fired: object = (),
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """The average bar of a run too long to hold, read from the reference's rows."""
    changes, fired = (pd.DatetimeIndex(ts, tz="UTC") for ts in (changes, fired))
    first, last = bars["ts"].iloc[0] if since is None else since, bars["ts"].iloc[-1]
    params = queries.average_bar_params("run", "S", since, changes, horizon, fired, every)
    at = queries.bars_at_params("run", "S", first, last, timeframe)
    at = pd.DatetimeIndex(signal_reference.bars_at(bars, at)["ts"])
    drawn = queries.measure_windows(bars, at, changes, horizon, timeframe)
    rows = signal_reference.average_bar(bars, params)
    return queries.read_average_bar(rows, drawn, fired, horizon, every, sells=sells)


@pytest.mark.parametrize("every", [1, 7])
@pytest.mark.parametrize("sells", [False, True])
def test_a_long_runs_average_bar_is_the_one_measured_from_its_bars(every, sells) -> None:
    bars, _ = sample("run-signal-direction")
    changes, since, horizon = [bars["ts"][4000]], bars["ts"][100], 24
    fired = pd.DatetimeIndex(bars["ts"].iloc[[100, 126, 130, 2_000, 4_010, 7_999]])
    read, until = _read_average(
        bars, horizon, every, since=since, changes=changes, sells=sells, fired=fired
    )
    every_bar = queries.measure_windows(
        bars, pd.DatetimeIndex(bars["ts"].iloc[100:]), pd.DatetimeIndex(changes), horizon, "H1"
    )
    held = queries.signal_summary(every_bar, sells=sells, whole=True).loc[read.index]
    held_until = queries.average_until(every_bar, fired)
    lengths = queries.signal_lengths(horizon)
    assert read["change"].dropna().index.tolist() == lengths
    # The first window ends at the open of the 25th bar after the first decided on.
    assert held_until["count"].tolist()[:3] == [0, 2, 6]
    if every == 1:
        same = {"check_names": False, "check_dtype": False}
        columns = ["count", "change", "rises", "change_error"]
        pd.testing.assert_frame_equal(
            read[columns].loc[lengths], held[columns].loc[lengths], **same
        )
        pd.testing.assert_frame_equal(until, held_until, **same)
    else:
        assert (read["count"] - held["count"] / every).abs().max() <= 1.5
        assert (read["rises"] - held["rises"]).abs().max() < 0.03
        assert (until["count"] - held_until["count"] / every).abs().max() <= 1.5
        assert (until["average"] - held_until["average"]).tail(3).abs().max() < 0.001
    # The excursions are of bars drawn at random: near, by as much as they say or a little more.
    assert ((read["edge"] - held["edge"]).abs() < 2 * read["edge_error"]).all()
    assert (read["mfe"] / held["mfe"] - 1).abs().max() < 0.05
    assert (read["edge_error"] < 0.2).all()


def test_bars_drawn_from_a_long_run_are_spread_over_its_trading_time() -> None:
    """A closed market has no bar to draw, and a long gap does not weigh on the bar before it."""
    ts = pd.date_range("2024-01-01", "2026-01-01", freq="h", tz="UTC")
    bars = pd.DataFrame({"ts": ts[(ts.hour < 6) & (ts.weekday < 5)]})
    params = queries.bars_at_params("run", "S", ts[0], ts[-1], "H1")
    drawn = pd.DatetimeIndex(signal_reference.bars_at(bars, params)["ts"])
    assert len(params[0]) <= queries.EXCURSION_TIMES
    assert params == queries.bars_at_params("run", "S", ts[0], ts[-1], "H1")
    assert drawn.is_unique and drawn.isin(bars["ts"]).all()
    shares = drawn.hour.value_counts(normalize=True)
    assert shares.min() > 0.13 and shares.max() < 0.20


def test_an_average_over_some_bars_says_how_far_off_it_is() -> None:
    """Beside the average over every bar, counting from another bar each time."""
    every, horizon, off, said = 7, 27, [], []
    lengths = queries.signal_lengths(horizon)
    for seed in range(12):
        move = np.random.default_rng(seed).normal(0, 0.001, 2_000)
        ts = pd.date_range("2026-01-01", periods=len(move), freq="h", tz="UTC")
        close = 100 * np.exp(np.cumsum(move))
        bars = pd.DataFrame({"ts": ts, "open": np.r_[100.0, close[:-1]], "close": close})
        bars = bars.assign(high=bars.max(axis=1, numeric_only=True), low=close)
        exact = queries.signal_summary(_every_window(bars, horizon), whole=True).loc[lengths]
        assert (exact["change_error"] == 0).all()
        for first in range(every):
            read, _ = _read_average(bars[first:].reset_index(drop=True), horizon, every)
            off.append(read["change"] - exact["change"])
            said.append(read["change_error"])
    found, told = pd.DataFrame(off).pow(2).mean() ** 0.5 * 1.96, pd.DataFrame(said).mean()
    assert (found / told)[[1, 27]].tolist() == pytest.approx([1.0] * 2, abs=0.25)
    # Of windows of seven bars, one in seven has every bar in as many of them.
    assert told[7] == 0 and found[7] < 0.2 * found[1]


def test_the_average_bar_skips_more_bars_the_longer_the_run() -> None:
    start = pd.Timestamp("2010-01-01", tz="UTC")

    def every(days: float, timeframe: str) -> int:
        return queries.average_bar_every(start, start + pd.Timedelta(days=days), timeframe)

    assert every(60, "M1") == every(3650, "H1") == 1
    assert every(3650, "M1") == 47
    # As many bars are left as before the run was too long to count each.
    assert 3650 * 1440 / every(3650, "M1") > queries.AVERAGE_BARS


def test_nothing_is_averaged_over_a_run_with_no_whole_window() -> None:
    bars = _days([(101, 99, 100)] * 4)
    read, until = _read_average(bars, 5, timeframe="D1", fired=bars["ts"])
    read = read.loc[queries.signal_lengths(5)]
    assert read["count"].tolist() == [2, 1, 0] and read["change"].isna().tolist() == [0, 0, 1]
    assert until["count"].tolist() == [0] * 4 and until["average"].isna().all()
    pd.testing.assert_frame_equal(
        until,
        queries.average_until(_every_window(bars, 5), pd.DatetimeIndex(bars["ts"])),
        check_names=False,
        check_dtype=False,
    )


@pytest.mark.parametrize(("held", "bars"), [(840.0, 840), (7.5, 8), (0.0, 1), (None, 24)])
def test_price_is_followed_for_as_long_as_the_run_holds(held, bars) -> None:
    assert queries.bars_after(held) == bars


def test_a_table_lists_parts_of_the_horizon_and_its_chart_passes_through_them() -> None:
    assert queries.signal_lengths(840) == [1, 210, 420, 840]
    assert queries.signal_lengths(24) == [1, 6, 12, 24]
    assert queries.signal_lengths(2) == [1, 2] and queries.signal_lengths(1) == [1]
    for horizon in range(1, 1500):
        steps = queries.signal_steps(horizon)
        assert len(steps) <= queries.PATH_POINTS and steps == sorted(set(steps))
        assert set(queries.signal_lengths(horizon)) <= set(steps) and steps[-1] == horizon


def test_the_chart_around_a_signal_stays_readable_however_long_the_window() -> None:
    before, after = queries.bars_around(840)
    ts = pd.date_range("2026-03-02", periods=before + after, freq="min", tz="UTC")
    bars = pd.DataFrame({"ts": ts, "open": np.arange(len(ts)), "close": np.arange(len(ts)) + 1.0})
    bars = bars.assign(high=bars["close"] + 1, low=bars["open"] - 1)

    length = len(bars) * pd.Timedelta(minutes=1)
    assert queries.candle_resolution("M1", length, queries.SIGNAL_CANDLES) == "M5"
    candles = queries.candles(bars, "M5")
    assert len(candles) <= queries.SIGNAL_CANDLES
    first = candles.iloc[0]
    assert (first["open"], first["high"], first["low"], first["close"]) == (0, 6, -1, 5)
    assert queries.candle_resolution("M1", pd.Timedelta(minutes=50), 50) == "M1"
    assert queries.candles(bars.head(50), "M1")["ts"].tolist() == ts[:50].tolist()
    # The window starts at the bar after the signal's, and all of it is read.
    assert after > 841 and queries.bars_around(1)[1] > 2


def test_dragging_never_changes_the_candles_and_zooming_in_far_enough_does() -> None:
    """The view a chart asks finer candles below gets them, and one as long as it opened with, or
    a little longer, keeps those it has."""
    for timeframe in ("M1", "H1"):
        options = queries.resolution_options(timeframe)
        for finer, resolution in pairwise(options):
            below = pd.Timedelta(seconds=queries.candles_below(timeframe, resolution))
            assert queries.candle_resolution(timeframe, below, queries.VIEW_CANDLES) == finer
        assert queries.candles_below(timeframe, timeframe) is None
        length = queries.SIGNAL_CANDLES * pd.Timedelta(hours=1)
        opened = queries.candle_resolution(timeframe, length, queries.SIGNAL_CANDLES)
        for longer in (1.0, 1.1, 1.2):
            assert queries.candle_resolution(timeframe, longer * length, 300) == opened


@pytest.mark.parametrize("timeframe", ["M1", "H1", "D1"])
def test_a_long_runs_candles_are_read_in_blocks_of_whole_candles(timeframe) -> None:
    source = pd.Timedelta(seconds=queries.bucket_seconds(timeframe))
    for resolution in queries.resolution_options(timeframe):
        step = pd.Timedelta(seconds=queries.bucket_seconds(resolution))
        block = queries.block_length(timeframe, resolution)
        assert block % step == pd.Timedelta(0) and block >= step
        assert block == step or block <= queries.MAX_SOURCE_BARS / 4 * source
    assert queries.block_length("M1", "M1") == pd.Timedelta(days=7)
    assert queries.block_length("M1", "M15") == 1_000 * pd.Timedelta(minutes=15)


def test_a_view_comes_with_as_many_candles_either_side_as_asked_where_they_exist() -> None:
    ts = pd.date_range("2026-03-02", periods=100, freq="h", tz="UTC")
    candles = pd.DataFrame({"ts": ts})
    half = pd.Timedelta(minutes=30)

    def around(first: int, last: int, spare: int) -> list[int]:
        # A view starts within a candle, which is then in it.
        found = queries.candles_around(candles, (ts[first] + half, ts[last]), spare)["ts"]
        return [ts.get_loc(found.iloc[0]), ts.get_loc(found.iloc[-1])]

    assert around(40, 50, 10) == [30, 60]
    assert around(5, 95, 10) == [0, 99]


def test_closures_are_the_hours_the_market_was_shut_not_missing_bars() -> None:
    taipei = "Asia/Taipei"
    evening = pd.date_range("2026-03-03 13:40", "2026-03-03 13:44", freq="min", tz=taipei)
    night = pd.date_range("2026-03-03 15:00", "2026-03-03 15:20", freq="min", tz=taipei)
    # Five minutes are missing from the night session.
    ts = pd.Series(evening.append(night.delete(slice(5, 10)))).dt.tz_convert("UTC")

    ((closed, opened),) = queries.market_closures(ts, "M1", "XTAIFEX", "extended")
    assert closed == pd.Timestamp("2026-03-03 13:45", tz=taipei)
    assert opened == pd.Timestamp("2026-03-03 15:00", tz=taipei)
    assert queries.market_closures(ts, "M1", "24/7", "extended") == []
    days = pd.Series(pd.date_range("2026-03-02", periods=9, freq="B", tz="UTC"))
    assert queries.market_closures(days, "D1", "XTAIFEX", "regular") == []


# November's month last trades at 13:30 Taipei on the 18th; librae's rolled series leaves it as
# the 17th's session starts, at 15:00 on the 16th.
_ROLL = pd.Timestamp("2026-11-16 15:00", tz="Asia/Taipei").tz_convert("UTC")
_LAST_TRADE = pd.Timestamp("2026-11-18 13:30", tz="Asia/Taipei").tz_convert("UTC")


@pytest.mark.parametrize(
    ("change", "rolled"),
    [(_ROLL, True), (_LAST_TRADE, False)],
    ids=["rolled series", "venue alias"],
)
def test_a_futures_contract_change_is_not_a_move(change, rolled) -> None:
    clock = pd.date_range(change - pd.Timedelta(minutes=50), periods=10, freq="10min")
    # Flat at 20,000, then at the next contract's 19,850.
    price = np.where(clock < change, 20_000.0, 19_850.0)
    bars = pd.DataFrame({"ts": clock, "open": price, "close": price})
    bars = bars.assign(high=price + 10, low=price - 10)
    assert queries.contract_changes(bars["ts"], "XTAIFEX", rolled=rolled).tolist() == [change]

    unaware, moves = _every_window(bars, 3).changes[:, -1], _every_window(bars, 3, [change])
    # Bar 5 opens the next contract. The windows of bars 1 to 3 start before it and end at its open
    # or later; bar 4's starts at bar 5 itself.
    assert unaware[[1, 2, 3]].tolist() == pytest.approx([-0.0075] * 3)
    assert moves.measured.tolist() == [True, *[False] * 3, True, True, *[False] * 4]
    assert np.isnan(moves.highs[~moves.measured, -1]).all()
    assert np.isnan(moves.lows[~moves.measured, -1]).all()
    assert moves.changes[moves.measured, -1].tolist() == [0.0] * 3
    # Signals and the average bar leave the same windows out.
    kept = _moves(bars["ts"].iloc[[0, 2, 3]], bars, 3, calendar_id="XTAIFEX", rolled=rolled)
    assert kept.measured.tolist() == [True, False, False]
    assert kept.rows["crosses"].tolist() == [False, True, True]
    average = _average(bars, 3, calendar_id="XTAIFEX", rolled=rolled)
    assert average["count"] == 3 and average["change"] == 0.0
    # The next contract is 150 points lower, which is no adverse move: both went 10 either way.
    signals = queries.signal_summary(kept).iloc[-1]
    assert (signals["mfe"], signals["mae"]) == pytest.approx((10 / 20_000, 10 / 20_000))
    assert average["edge"] == pytest.approx(1.0)
    assert -np.nanmin(_every_window(bars, 3).lows) > 150 / 20_000
    # Any other market's bars are one instrument throughout.
    assert queries.contract_changes(bars["ts"], "24/7", rolled=rolled).empty


@pytest.mark.parametrize(
    ("last_start", "freq", "timeframe"),
    [
        (_LAST_TRADE, "10min", "M10"),  # the next contract's first bar
        (_LAST_TRADE - pd.Timedelta(minutes=45), "h", "H1"),  # on both contracts
        (_LAST_TRADE - pd.Timedelta(minutes=10), "10min", "M10"),  # ends as it changes
    ],
)
def test_a_contract_change_at_the_newest_bar_is_not_a_move_either(
    last_start, freq, timeframe
) -> None:
    """No later bar shows when that one ends. A window that goes on from it ends on the next
    contract, whatever comes, and one that ends at its open does where the contract is new there."""
    ts = pd.date_range(end=last_start, periods=6, freq=freq)
    new = last_start == _LAST_TRADE
    price = np.where((np.arange(6) < 5) | (not new), 20_000.0, 19_850.0)
    bars = pd.DataFrame({"ts": ts, "open": price, "high": price, "low": price, "close": price})
    bars.loc[5, ["low", "close"]] = 19_850.0
    changes = queries.contract_changes(bars["ts"], "XTAIFEX", rolled=False)
    params = queries.signal_window_params("run", "S", ts, 3, timeframe)
    for windows in (
        queries.measure_windows(bars, ts, changes, 3, timeframe),
        queries.read_windows(signal_reference.signal_windows(bars, params), changes, 3),
    ):
        assert windows.measured.tolist() == [True, not new, *[False] * 4]
        assert windows.rows["crosses"].tolist() == [False, new, True, True, not new, False]
        assert np.nanmax(abs(windows.changes)) == 0.0
    held = queries.signal_summary(
        queries.measure_windows(bars, ts, changes, 3, timeframe), whole=True
    )
    read, _ = _read_average(bars, 3, changes=changes, timeframe=timeframe)
    for average in (held, read):
        assert average["change"].dropna().tolist() == [0.0] * 3
        assert average["count"].tolist() == ([3, 2, 1] if new else [4, 3, 2])


@pytest.mark.parametrize("rolled", [True, False])
def test_futures_bars_older_than_the_calendar_are_measured_without_its_changes(rolled) -> None:
    clock = pd.date_range("1999-11-01", "2000-01-31", freq="D", tz="UTC")
    bars = pd.DataFrame({"ts": clock, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0})

    (change,) = queries.contract_changes(bars["ts"], "XTAIFEX", rolled=rolled)
    assert f"{change:%Y-%m}" == "2000-01"
    moves = _moves(bars["ts"].head(3), bars, 1, calendar_id="XTAIFEX", rolled=rolled)
    assert moves.changes[:, -1].tolist() == [0.0] * 3


@pytest.mark.parametrize("offset", [1, 2])
def test_a_rolled_series_moves_are_the_librarys_where_bars_name_their_contract(offset) -> None:
    from tests.engine.test_futures_roll import NOV_ROLLED

    bars = NOV_ROLLED.rename_axis("ts").reset_index()
    # A contract's last bar goes on to an open of the next one's, so no window ends there.
    same = NOV_ROLLED["contract"].eq(NOV_ROLLED["contract"].shift(-1))
    own = _to_next_open(NOV_ROLLED)[same.iloc[:-1]]
    signals = bars["ts"][bars["ts"].shift(-1).isin(own.index)]
    library = compute_signal_outcomes(signals.tolist(), own, max_periods=offset)
    library = library[library["bar_offset"] == offset]
    changes = queries.contract_changes(bars["ts"], "XTAIFEX", rolled=True)
    ours = _every_window(bars, offset + 1, changes)
    known = ours.measured

    assert known.any() and bars["ts"][known].tolist() == library["ts"].tolist()
    assert (100 * ours.changes[known, -1]).tolist() == pytest.approx(
        library["forward_return"].tolist()
    )
    assert (100 * ours.highs[known, -1]).tolist() == pytest.approx(library["mfe"].tolist())
    assert (-100 * ours.lows[known, -1]).tolist() == pytest.approx(library["mae"].tolist())


def _figures(fired: pd.Series, bars: pd.DataFrame, horizon: int) -> dict[str, float]:
    row = queries.signal_summary(_moves(fired, bars, horizon)).iloc[-1]
    average = _average(bars, horizon)
    difference, edge = row["change"] - average["change"], row["edge"] - average["edge"]
    return {
        "difference": difference,
        "clear": abs(difference) > row["change_error"],
        "edge": edge,
        "edge_clear": abs(edge) > row["edge_error"],
    }


def test_random_signals_lean_no_way_and_are_rarely_called_clear() -> None:
    """One draw of 200 signals is off by a few percent by chance; many show there is no lean."""
    bars, _ = sample("run-signal-random")
    rng = np.random.default_rng(7)
    average = pd.DataFrame(
        _figures(
            bars["ts"].iloc[np.sort(rng.choice(np.arange(50, 7900), 200, replace=False))], bars, 6
        )
        for _ in range(60)
    ).mean()
    assert average["difference"] == pytest.approx(0.0, abs=0.0005)
    assert average["edge"] == pytest.approx(0.0, abs=0.04)
    # A 95% interval calls about one draw in twenty clear.
    assert average["clear"] <= 0.15 and average["edge_clear"] <= 0.15


def test_the_figures_tell_a_direction_from_volatility() -> None:
    """A signal that only comes before larger moves has them both ways, so its ratio stays put."""

    def figures(run_id: str) -> dict[str, float]:
        bars, signals = sample(run_id)
        return _figures(pd.Series(signals["entry"]), bars, 12)

    direction, volatility, echo = (
        figures(f"run-signal-{name}") for name in ("direction", "volatility", "echo")
    )
    # 0.08% a bar for 12 bars is 0.96%, less the drift the sample gives back over the whole run.
    assert 0.005 < direction["difference"] < 0.011 and direction["clear"]
    assert direction["edge"] > 0.2 and direction["edge_clear"]
    for each in (volatility, echo):
        assert not each["clear"] and not each["edge_clear"]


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
        "Decides": "every bar",
        "Bar sessions": "Regular hours only",
        "Data source": queries.EMPTY,
        "Data source by symbol": "BBB: other",
        "Primary subscriptions": queries.EMPTY,
        "Check interval": "every 30s",
        "Started": "2026-03-01 12:00:00 UTC",
        "Ended": queries.EMPTY,
        "Run ID": "r1",
    }
    backtest = live.copy()
    backtest["data_source_by_symbol"] = {}
    backtest["poll_seconds"] = None
    backtest["ended_at"] = NOW
    rows = dict(queries.run_info_rows(backtest))
    assert "Data source by symbol" not in rows
    assert rows["Check interval"] == queries.EMPTY
    assert rows["Ended"] == "2026-03-01 12:00:00 UTC"


def test_run_info_rows_show_decide_at_as_clock_times_of_the_calendar() -> None:
    row = pd.Series(
        {
            "run_id": "r1",
            "mode": "backtest",
            "symbols": ["TXFR1"],
            "timeframe": "M1",
            "session_mode": "extended",
            "data_source": "x",
            "data_source_by_symbol": {},
            "primary_subscriptions": [{"symbol": "TXFR1", "calendar_id": "XTAIFEX"}],
            "poll_seconds": None,
            "started_at": pd.Timestamp("2026-03-03 00:00", tz="UTC"),
            "ended_at": pd.NaT,
            "execution_policy": {
                "decide_at": [
                    {"anchor": "regular_close", "offset_minutes": -1},
                    {"anchor": "regular_open", "offset_minutes": 0},
                ]
            },
        }
    )

    assert dict(queries.run_info_rows(row))["Decides"] == (
        "13:44 and 08:45 Asia/Taipei, every session"
    )
    row["execution_policy"] = {"warmup_periods": 720}
    assert dict(queries.run_info_rows(row))["Decides"] == "every bar"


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

    assert dict(queries.run_info_rows(row))["Primary subscriptions"] == (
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


def test_the_bar_window_reaches_back_to_a_position_still_open() -> None:
    latest = pd.Timestamp("2026-12-05 12:00", tz="UTC")
    hour = pd.Timedelta(hours=1) - pd.Timedelta(microseconds=1)
    default = queries.price_window("H1", "H1", latest)
    assert default == (latest - pd.Timedelta(hours=queries.DEFAULT_WINDOW_BARS), latest + hour)

    recent = latest - pd.Timedelta(hours=30)
    assert queries.price_window("H1", "H1", latest, held_since=recent) == default
    old = latest - pd.Timedelta(hours=queries.DEFAULT_WINDOW_BARS + 400)
    start, end = queries.price_window("H1", "H1", latest, held_since=old)
    assert (start, end) == (old - pd.Timedelta(hours=queries.TRADE_PAD_BARS), latest + hour)
    # A chosen trade is the subject: the open position does not widen its window.
    trade = (latest - pd.Timedelta(hours=60), latest - pd.Timedelta(hours=50))
    assert queries.price_window("H1", "H1", latest, trade, held_since=old) == queries.price_window(
        "H1", "H1", latest, trade
    )


def _health(
    *,
    now,
    last_bar,
    heartbeat_age=10,
    halted=False,
    bankrupt=False,
    stopped_age=None,
    calendar="XTAIFEX",
    mode="extended",
):
    now = pd.Timestamp(now, tz="UTC")
    row = pd.Series(
        {
            "timeframe": "H1",
            "poll_seconds": 30,
            "last_heartbeat_at": now - pd.Timedelta(seconds=heartbeat_age),
            "stopped_at": pd.NaT
            if stopped_age is None
            else now - pd.Timedelta(seconds=stopped_age),
            "halted": halted,
            "bankrupt": bankrupt,
            "last_decision_bar": pd.Timestamp(last_bar, tz="UTC"),
        }
    )
    marks = pd.DataFrame(
        {
            "symbol": ["TXF"],
            "ts": [pd.Timestamp(last_bar, tz="UTC")],
            "calendar_id": [calendar],
            "session_mode": [mode],
        }
    )
    return queries.run_health(row, marks, now)


def test_a_weekend_is_a_closed_market_not_a_stall() -> None:
    # TAIFEX's last bar of the week starts Friday 20:00 UTC (04:00 Saturday in Taipei).
    health = _health(now="2026-12-05 06:00", last_bar="2026-12-04 20:00")

    assert health.state == "closed"
    assert health.next_open == pd.Timestamp("2026-12-07 00:45", tz="UTC")


def test_the_same_gap_during_a_session_is_a_stall() -> None:
    # Monday 03:10 UTC is mid-session, and the first bar of the week closed over an hour ago.
    health = _health(now="2026-12-07 03:10", last_bar="2026-12-04 20:00")

    assert (health.state, health.cause, health.symbol) == ("stalled", "data", "TXF")
    # The bar before the one in progress is current.
    assert _health(now="2026-12-07 03:10", last_bar="2026-12-07 01:45").state == "running"


def test_a_silent_engine_is_stalled_even_while_the_market_is_closed() -> None:
    health = _health(now="2026-12-05 06:00", last_bar="2026-12-04 20:00", heartbeat_age=600)

    assert (health.state, health.cause) == ("stalled", "heartbeat")


def test_bankruptcy_and_a_halt_outrank_every_other_state() -> None:
    quiet = {"now": "2026-12-05 06:00", "last_bar": "2026-12-04 20:00"}

    assert _health(**quiet, halted=True).state == "halted"
    assert _health(**quiet, halted=True, bankrupt=True).state == "bankrupt"
    assert _health(**quiet, heartbeat_age=600, halted=True).state == "halted"


def test_a_recorded_shutdown_is_stopped_however_long_ago_and_whatever_the_market() -> None:
    long_ago = 40 * 86400
    # Mid-session with an old bar, the shape that reads as an overdue bar while a run lives.
    mid_session = {"now": "2026-12-07 03:10", "last_bar": "2026-12-04 20:00"}

    stopped = _health(**mid_session, heartbeat_age=long_ago, stopped_age=long_ago - 5)
    assert (stopped.state, stopped.cause, stopped.late) == ("stopped", "", False)
    # Silence alone is never a stop: without the record the same run is stalled.
    silent = _health(**mid_session, heartbeat_age=long_ago)
    assert (silent.state, silent.cause) == ("stalled", "heartbeat")


def test_a_restart_after_a_shutdown_is_not_stopped_and_a_bankruptcy_still_shows() -> None:
    quiet = {"now": "2026-12-05 06:00", "last_bar": "2026-12-04 20:00"}

    # The heartbeat is newer than the shutdown it outlived.
    assert _health(**quiet, heartbeat_age=10, stopped_age=3600).state == "closed"
    # A stopped run has no halt to act on, but its bankruptcy is a fact of the account.
    assert _health(**quiet, heartbeat_age=605, stopped_age=600, halted=True).state == "stopped"
    both = _health(**quiet, heartbeat_age=605, stopped_age=600, halted=True, bankrupt=True)
    assert both.state == "bankrupt"


def test_a_run_whose_calendar_is_unknown_falls_back_to_the_bar_age(caplog) -> None:
    row = pd.Series(
        {
            "timeframe": "H1",
            "poll_seconds": 30,
            "last_heartbeat_at": pd.Timestamp("2026-12-05 06:00", tz="UTC"),
            "halted": False,
            "bankrupt": False,
            "last_decision_bar": pd.Timestamp("2026-12-04 20:00", tz="UTC"),
        }
    )
    now = pd.Timestamp("2026-12-05 06:00:10", tz="UTC")
    marks = pd.DataFrame(
        {
            "symbol": ["TXF"],
            "ts": [row["last_decision_bar"]],
            "calendar_id": ["NOPE"],
            "session_mode": ["extended"],
        }
    )

    queries._WARNED.clear()
    with caplog.at_level("WARNING", logger=queries.logger.name):
        health = queries.run_health(row, marks, now)
        queries.run_health(row, marks, now)
    # It cannot claim the market is open: the bar is old and nothing says why.
    assert (health.state, health.cause, health.symbol) == ("stalled", "unplaced", None)
    # The degradation is logged, once for the calendar rather than at every refresh.
    assert [r.getMessage() for r in caplog.records].count(caplog.records[0].getMessage()) == 1
    assert len(caplog.records) == 1 and "'NOPE'" in caplog.records[0].getMessage()
    # With no stored bar at all, the last decision bar stands in.
    empty = marks.iloc[:0]
    assert queries.run_health(row, empty, now).cause == "unplaced"
    row["last_decision_bar"] = now
    assert queries.run_health(row, empty, now).state == "running"


def test_a_margin_call_reads_as_a_sentence() -> None:
    called = {
        "equity": 9400.0,
        "initial_margin": 11200.0,
        "maintenance_margin": 9800.0,
        "reductions": [
            {"symbol": "BTCUSDT", "quantity": 0.2},
            {"symbol": "ETHUSDT", "quantity": 1},
        ],
        "bankrupt": False,
    }
    events = pd.DataFrame(
        {
            "ts": pd.date_range("2026-12-05", periods=4, freq="h", tz="UTC"),
            "event_type": ["margin_call", "margin_call", "margin_call", "halted"],
            "symbol": ["", "", "", ""],
            "reason": [None, None, None, "Operator review"],
            "detail": [
                json.dumps(called),
                json.dumps({**called, "equity": -5.0, "reductions": [], "bankrupt": True}),
                "not json",
                '{"source": "x"}',
            ],
        }
    )

    out = queries.readable_events(events)

    assert out.loc[0, "reason"] == "Equity below maintenance margin"
    assert out.loc[0, "detail"] == (
        "Equity 9,400.00, maintenance margin 9,800.00, initial margin 11,200.00. "
        "Reducing BTCUSDT 0.2, ETHUSDT 1."
    )
    assert (
        out.loc[1, "reason"] == "Bankrupt"
        and "every position is closed out" in out.loc[1, "detail"]
    )
    # What it cannot read, and every other event, stays as stored.
    assert out.loc[2:, ["reason", "detail"]].equals(events.loc[2:, ["reason", "detail"]])


def test_the_header_and_the_run_directory_read_marks_for_the_same_symbols() -> None:
    # Both step through the symbols run_bars holds, so one run cannot be judged on
    # different symbols in its header and in the directory. The symbols a run names only
    # decide whether the bars of the run it continues are looked at too.
    for sql in (queries.LATEST_MARKS, queries.RECENT_MARKS):
        own = sql.replace(queries._BARS_OF, "").replace("run_symbols", "")
        assert "MIN(symbol) FROM run_bars" in own and "symbols" not in own


def test_marks_find_the_newest_bar_on_the_index_before_choosing_its_version() -> None:
    # The (run_id, symbol, ts) index does not order versions as a run used them, so one ORDER BY
    # over both would sort every bar of the run.
    for sql in (
        queries.LATEST_MARKS,
        queries.RECENT_MARKS,
        queries.RECENT_MARKS_LATEST,
        queries.RECENT_MARKS_SIGNALS,
    ):
        flat = " ".join(sql.split())
        newest = "AND ts = ( SELECT ts FROM run_bars WHERE run_id = s.run_id AND symbol = s.symbol"
        assert newest in flat and "ORDER BY ts DESC LIMIT 1 ) ORDER BY observed_at" in flat
        assert "ts DESC, observed_at" not in flat


def test_the_signal_reads_cover_the_newest_run_with_signals_of_each_strategy() -> None:
    for sql in (queries.ACCOUNT_OVERVIEW_SIGNALS, queries.RECENT_MARKS_SIGNALS):
        flat = " ".join(sql.split())
        assert (
            "SELECT DISTINCT ON (strategy_name, mode) * FROM backtest_runs br WHERE EXISTS "
            "(SELECT 1 FROM signal_events s WHERE s.run_id = br.run_id) "
            "ORDER BY strategy_name, mode, run_at DESC, run_id" in flat
        )


def _health_of(marks, now, *, timeframe="D1", heartbeat_age=10):
    now = pd.Timestamp(now, tz="UTC")
    row = pd.Series(
        {
            "timeframe": timeframe,
            "poll_seconds": 30,
            "last_heartbeat_at": now - pd.Timedelta(seconds=heartbeat_age),
            "halted": False,
            "bankrupt": False,
            "last_decision_bar": pd.NaT,
        }
    )
    frame = pd.DataFrame(
        [
            {
                "symbol": symbol,
                "ts": pd.Timestamp(ts, tz="UTC"),
                "calendar_id": cal,
                "session_mode": mode,
            }
            for symbol, ts, cal, mode in marks
        ]
    )
    return queries.run_health(row, frame, now)


# TAIFEX's extended daily bar of Friday 2026-12-04 starts at that day's night open
# (07:00 UTC) and spans the day session too; the next one closes Tuesday 05:45 UTC.
FRIDAY_D1 = ("TXF", "2026-12-04 07:00", "XTAIFEX", "extended")


def test_a_bar_that_spans_sessions_follows_the_calendar_not_its_own_start() -> None:
    # The weekend, the next bar's own start (Monday 07:00 UTC) still ahead: closed.
    weekend = _health_of([FRIDAY_D1], "2026-12-05 12:00")
    assert (weekend.state, weekend.next_open) == (
        "closed",
        pd.Timestamp("2026-12-07 00:45", tz="UTC"),
    )
    # Monday's day session is open although that bar has not started: not closed.
    assert _health_of([FRIDAY_D1], "2026-12-07 03:00").state == "running"
    # Between the day session's close and the night's open the market is closed again, and
    # its next open comes from the calendar, not from the bar.
    gap = _health_of([FRIDAY_D1], "2026-12-07 06:30")
    assert (gap.state, gap.next_open) == ("closed", pd.Timestamp("2026-12-07 07:00", tz="UTC"))
    # A bar overdue by the engine's own rule is stalled whatever the calendar says.
    overdue = _health_of([FRIDAY_D1], "2026-12-09 03:00")
    assert (overdue.state, overdue.cause, overdue.symbol) == ("stalled", "data", "TXF")


def test_a_lunch_break_is_a_closed_market() -> None:
    # Tokyo's regular session pauses 11:30 to 12:30 local (02:30 to 03:30 UTC); the bar
    # before the pause starts at 02:00 UTC.
    lunch = _health_of(
        [("N225", "2026-12-07 02:00", "XTKS", "regular")], "2026-12-07 03:00", timeframe="H1"
    )
    assert (lunch.state, lunch.next_open) == ("closed", pd.Timestamp("2026-12-07 03:30", tz="UTC"))
    morning = _health_of(
        [("N225", "2026-12-07 00:00", "XTKS", "regular")], "2026-12-07 02:00", timeframe="H1"
    )
    assert morning.state == "running"


def test_a_24_7_market_is_never_closed_even_when_the_clock_is_a_second_slow() -> None:
    bar = ("BTC", "2026-12-07 06:00", "24/7", "extended")

    # The bar closes at 07:00; a console clock one second behind the writer's still reads
    # inside it, and it is neither closed nor late.
    assert _health_of([bar], "2026-12-07 06:59:59", timeframe="H1").state == "running"
    assert _health_of([bar], "2026-12-07 07:00:30", timeframe="H1").state == "running"
    assert _health_of([bar], "2026-12-07 07:02:00", timeframe="H1").state == "running"
    assert _health_of([bar], "2026-12-07 08:05:00", timeframe="H1").state == "stalled"


def test_a_run_is_closed_only_when_every_symbol_is_and_waits_for_the_first_to_open() -> None:
    taifex = ("TXF", "2026-12-04 20:00", "XTAIFEX", "extended")
    # Both symbols closed: the soonest open is the TAIFEX one (Monday 00:45 UTC); NYSE opens at 14:30.
    nyse = ("SPY", "2026-12-04 20:00", "XNYS", "regular")
    both = _health_of([nyse, taifex], "2026-12-05 12:00", timeframe="H1")
    assert (both.state, both.next_open) == ("closed", pd.Timestamp("2026-12-07 00:45", tz="UTC"))
    # One open, one closed: the run is running.
    mixed = _health_of(
        [taifex, ("BTC", "2026-12-05 10:00", "24/7", "extended")],
        "2026-12-05 12:00",
        timeframe="H1",
    )
    assert mixed.state == "running" and mixed.next_open is None
    # One closed and one overdue: the overdue one decides.
    late = _health_of(
        [taifex, ("BTC", "2026-12-04 10:00", "24/7", "extended")],
        "2026-12-05 12:00",
        timeframe="H1",
    )
    assert (late.state, late.symbol) == ("stalled", "BTC")


def test_the_mark_statements_name_columns_that_exist() -> None:
    """LATEST_MARKS and RECENT_MARKS are CTEs, which the single-table check skips: check
    each read of one table on its own."""
    schema = columns_by_table()
    read = re.compile(
        r"SELECT\s+(?:MIN\(\w+\)|[\w\s,]+?)\s+FROM\s+(run_bars|backtest_runs)\b[^()]*"
    )
    found = 0
    for sql in (queries.LATEST_MARKS, queries.RECENT_MARKS):
        for match in read.finditer(sql):
            table = match.group(1)
            stripped = strip_non_columns(match.group(0))
            assert unknown_columns(table, stripped, schema) == [], match.group(0)
            found += 1
    assert found >= 7


def test_the_directory_and_the_header_fall_back_on_the_same_decision_bar() -> None:
    now = pd.Timestamp("2026-12-07 03:00", tz="UTC")
    bar = now - pd.Timedelta(days=2)
    fields = {
        "timeframe": "H1",
        "poll_seconds": 30,
        "last_heartbeat_at": now,
        "stopped_at": pd.NaT,
        "halted": False,
        "bankrupt": False,
        "last_decision_bar": bar,
    }
    no_marks = pd.DataFrame(columns=["run_id", "symbol", "ts", "calendar_id", "session_mode"])

    header = queries.run_health(pd.Series(fields), no_marks.drop(columns="run_id"), now)
    directory = queries.with_health(
        pd.DataFrame([{"run_id": "r", "mode": "sim", "last_equity_at": now, **fields}]),
        no_marks,
        now,
    )

    assert (header.state, header.cause) == ("stalled", "unplaced")
    assert directory["status"].tolist() == ["stalled"] and directory["behind"].tolist() == [True]


def test_a_version_shows_its_first_characters_and_an_unversioned_run_says_so() -> None:
    version = "1a2b3c4d5e6f708192a3b4c5d6e7f801"

    assert queries.version_code(version) == "1a2b3c4d"
    assert queries.version_label(version) == "1a2b3c4d"
    for missing in (None, np.nan, pd.NA):
        assert queries.version_code(missing) is None
        assert queries.version_label(missing) == "Unversioned"


def _strategy_runs(*rows: tuple[str, str, str | None]) -> pd.DataFrame:
    """Runs of one strategy, newest first, as ``run_id, mode, version``."""
    return pd.DataFrame(rows, columns=["run_id", "mode", "strategy_version"])


def test_the_default_comparison_is_the_latest_backtest_of_the_same_version() -> None:
    runs = _strategy_runs(
        ("sim-new", "sim", "v2"),
        ("bt-other", "backtest", "v1"),
        ("bt-same-new", "backtest", "v2"),
        ("sim-same", "sim", "v2"),
        ("bt-same-old", "backtest", "v2"),
    )

    assert queries.default_comparison("sim-new", "v2", runs) == "bt-same-new"
    # A backtest compares with another backtest of its version, never with itself.
    assert queries.default_comparison("bt-same-new", "v2", runs) == "bt-same-old"


def test_without_a_same_version_backtest_the_default_is_the_strategys_latest_run() -> None:
    runs = _strategy_runs(
        ("sim-new", "sim", "v2"), ("bt-other", "backtest", "v1"), ("sim-old", "sim", "v2")
    )

    assert queries.default_comparison("sim-new", "v2", runs) == "bt-other"
    # An unversioned run has no version to match, even against another unversioned backtest.
    runs = _strategy_runs(("sim", "sim", None), ("bt", "backtest", None), ("old", "sim", "v1"))
    assert queries.default_comparison("sim", None, runs) == "bt"
    assert queries.default_comparison("old", "v1", runs) == "sim"


def test_a_strategy_with_one_run_has_nothing_to_compare() -> None:
    assert queries.default_comparison("only", "v1", _strategy_runs(("only", "sim", "v1"))) is None


def _version_run(revision: str | None, settings: dict | None, **environment: object) -> pd.Series:
    return pd.Series(
        {
            "mode": "sim",
            "code_revision": revision,
            "version_settings": settings,
            "started_at": pd.Timestamp("2026-12-01", tz="UTC"),
            "ended_at": pd.NaT,
            "data_source": "exchange",
            "data_source_by_symbol": {},
            "broker": None,
            **environment,
        }
    )


def test_version_differences_list_only_what_differs_with_the_code_revision_first() -> None:
    settings = {"symbols": ["BTCUSDT"], "params": {"lookback": 20, "bands": {"upper": 2.0}}}
    this = _version_run("sha256:aaaa", settings)
    same = _version_run("sha256:aaaa", json.loads(json.dumps(settings)))
    other = _version_run(
        "sha256:bbbb",
        {"symbols": ["BTCUSDT"], "params": {"lookback": 30, "bands": {"upper": 2.0}, "stop": 1}},
    )

    assert queries.version_differences(this, same) == []
    assert queries.version_differences(this, other) == [
        ("Code revision", "sha256:aaaa", "sha256:bbbb"),
        ("params.lookback", "20", "30"),
        ("params.stop", queries.EMPTY, "1"),
    ]


def test_differing_code_revisions_are_shortened_to_be_read_side_by_side() -> None:
    this, other = (_version_run("sha256:" + digit * 64, {}) for digit in "ab")

    assert queries.version_differences(this, other) == [
        ("Code revision", "sha256:" + "a" * 12, "sha256:" + "b" * 12)
    ]


def test_a_run_without_version_settings_is_compared_by_its_code_revision_only() -> None:
    old = _version_run(None, None)
    new = _version_run("sha256:aaaa", {"params": {"lookback": 20}})

    assert queries.version_differences(old, new) == [
        ("Code revision", queries.EMPTY, "sha256:aaaa")
    ]
    assert queries.version_differences(old, old) == []


def _cash(*accounts: tuple[str, str, float]) -> pd.DataFrame:
    return pd.DataFrame(accounts, columns=["account_id", "currency", "initial_cash"])


def test_environment_differences_cover_mode_window_source_broker_and_cash() -> None:
    sim = _version_run("r", {}, broker="paper-broker")
    backtest = _version_run(
        "r",
        {},
        mode="backtest",
        started_at=pd.Timestamp("2025-01-01", tz="UTC"),
        ended_at=pd.Timestamp("2025-12-31", tz="UTC"),
        data_source="vendor",
        data_source_by_symbol={"ETHUSDT": "other"},
    )
    cash = _cash(("USD-main", "USD", 100000.0))
    more_cash = _cash(("USD-main", "USD", 1000000.0))

    shown = {
        name: (a, b)
        for name, a, b in queries.environment_differences(sim, cash, backtest, more_cash)
    }

    assert list(shown) == [
        "Mode",
        "Start",
        "End",
        "Data source",
        "Data source by symbol",
        "Broker",
        "Initial cash",
    ]
    assert shown["Mode"] == ("sim", "backtest")
    assert shown["Initial cash"] == ("USD-main: 100,000.00 USD", "USD-main: 1,000,000.00 USD")
    assert shown["Broker"] == ("paper-broker", queries.EMPTY)
    assert shown["Data source by symbol"] == (queries.EMPTY, "ETHUSDT: other")


def test_identical_environments_have_no_differences() -> None:
    run = _version_run("r", {})
    cash = _cash(("USD-main", "USD", 100000.0), ("USD-second", "USD", 5000.0))

    assert queries.environment_differences(run, cash, run, cash) == []
    # The account list is part of the environment.
    assert [row[0] for row in queries.environment_differences(run, cash, run, cash.head(1))] == [
        "Account",
        "Initial cash",
    ]


def test_the_comparison_reads_runs_by_strategy_name_not_the_recent_run_limit() -> None:
    assert "WHERE strategy_name = %s" in queries.STRATEGY_RUNS
    assert queries.COMPARE_RUNS != queries.RECENT_RUNS
    for sql in (queries.RUNS, queries.SIGNAL_RUNS, queries.ACCOUNT_OVERVIEW):
        assert "strategy_version" in sql and "code_revision" in sql


def _gap_row(gaps: object, session_mode: str = "regular") -> pd.DataFrame:
    return pd.DataFrame([{"session_mode": session_mode, "data_gaps": gaps}])


def test_data_gaps_read_back_as_dates_with_the_session_the_run_trades() -> None:
    row = _gap_row(
        [{"symbol": "TXR1", "date": "2026-12-16"}, {"symbol": "TXR1", "date": "2026-12-17"}]
    )

    assert queries.data_gaps(row) == [
        ("2026-12-16", "TXR1 2026-12-16 (Regular hours only)"),
        ("2026-12-17", "TXR1 2026-12-17 (Regular hours only)"),
    ]
    night = _gap_row([{"symbol": "TXR1", "date": "2026-12-16"}], "overnight")
    assert queries.data_gaps(night) == [("2026-12-16", "TXR1 2026-12-16 (Overnight session only)")]
    whole = _gap_row([{"symbol": "TXR1", "date": "2026-12-16"}], "extended")
    assert queries.data_gaps(whole) == [("2026-12-16", "TXR1 2026-12-16 (All sessions)")]


@pytest.mark.parametrize("stored", [None, [], float("nan"), "not json", '{"date": "2026-12-16"}'])
def test_a_run_without_readable_data_gaps_has_none(stored: object) -> None:
    assert queries.data_gaps(_gap_row(stored)) == []
    assert queries.data_gaps(pd.DataFrame()) == []


def test_data_gaps_stored_as_json_text_are_read() -> None:
    row = _gap_row('[{"symbol": "TXR1", "date": "2026-12-16"}]')

    assert queries.data_gaps(row) == [("2026-12-16", "TXR1 2026-12-16 (Regular hours only)")]


def test_the_data_gap_statement_reads_the_runs_stored_gaps() -> None:
    assert "data_gaps" in queries.RUN_DATA_GAPS and "WHERE run_id = %s" in queries.RUN_DATA_GAPS


def test_a_runs_accounts_step_through_the_index_instead_of_reading_its_equity() -> None:
    # A DISTINCT reads every equity point; a long minute-bar backtest has millions.
    sql = " ".join(queries.RUN_ACCOUNTS.split())
    assert "DISTINCT" not in sql and sql.count("%s") == 1
    assert (
        "(SELECT MIN(account_id) FROM equity_curve WHERE run_id = a.run_id "
        "AND account_id > a.account_id)"
    ) in sql
    assert "WHERE run_id = a.run_id AND account_id = a.account_id LIMIT 1" in sql


def test_deployment_filters_only_account_and_mode_before_limiting_and_sampling() -> None:
    group, samples = " ".join(queries.DEPLOYMENT_HISTORY.split()).split("LIMIT %s")
    # The account's runs come from strategy_performance before any equity seek, so a run
    # of another account costs nothing, whatever the planner estimates for equity_curve.
    runs, first = group.split("matching AS")
    assert "AS MATERIALIZED" in runs and "r.*" not in runs
    assert "FROM strategy_performance sp JOIN backtest_runs r ON r.run_id = sp.run_id" in runs
    assert "WHERE sp.account_id = %s AND r.mode = %s" in runs
    assert "WHERE e.run_id = d.run_id AND e.account_id = d.account_id" in first
    # The first point's seek starts before the run's start, off older chunks.
    assert "AND e.ts >= d.started_at - interval '366 days' ORDER BY ts LIMIT 1" in first
    assert "%s" not in first
    assert "r.config_hash" in group and "m.config_hash" in samples
    assert "sp.initial_cash" in runs and "m.initial_cash" in samples
    assert samples.count("e.account_id = m.account_id") == 2
    assert "generate_series" in samples and "interval '24 hours'" in samples
    # Every day of a run, however long: a stretch left out would read as one day's change.
    days = (
        "generate_series( date_trunc('day', m.first_ts, 'UTC'), date_trunc('day', latest.ts, 'UTC')"
    )
    assert days in samples
    # One run more than the limit is read, which tells a cut history from a full one.
    assert samples.startswith(" + 1 )")


def test_a_deployment_reaching_past_the_runs_read_has_no_figures(monkeypatch) -> None:
    monkeypatch.setattr(queries, "DEPLOYMENT_RUNS", 3)
    days = pd.date_range(NOW, periods=4)
    rows = pd.DataFrame(
        {
            "run_id": list("abcd"),
            "initial_cash": [100, 100, 200, 200],
            "continued_from": None,
            "started_at": days,
            "ended_at": pd.NaT,
            "ts": days,
            "equity": [100, 110, 200, 210],
        }
    )
    # Four runs were read where three are allowed: more may precede run a.
    assert queries.deployment_segment(rows, "a").rows.empty
    assert queries.deployment_segment(rows, "b").rows.empty
    newest = queries.deployment_segment(rows, "d")
    assert newest.rows["run_id"].tolist() == ["c", "d"]
    assert newest.earlier_cash == 100
    # Within the limit nothing was cut, so the first deployment is whole.
    assert queries.deployment_segment(rows.iloc[:3], "a").rows["run_id"].tolist() == ["a", "b"]


def test_deployment_chains_cash_changes_across_resets_and_shared_timestamps() -> None:
    times = pd.date_range(NOW, periods=4, freq="h")
    rows = pd.DataFrame(
        {
            "run_id": ["b", "b", "a", "a", "a"],
            "continued_from": None,
            "started_at": [times[2]] * 2 + [times[0]] * 3,
            "ended_at": pd.NaT,
            "ts": [times[3], times[2], *times[:3]],
            "equity": [450, 500, 100, 90, 130],
        }
    )
    curve, runs = queries.deployment_history(rows)
    assert curve["ts"].tolist() == list(times)
    assert curve["pnl"].tolist() == [0, -10, 30, -20]
    assert runs.index.tolist() == ["a", "b"]
    assert runs["total_return"].tolist() == pytest.approx([0.3, -0.1])
    with pytest.raises(ValueError, match="Missing equity"):
        queries.deployment_history(rows.assign(equity=np.nan))
    # Run a's last bar starts after run b started: two runs traded the account at once.
    rows.loc[rows["run_id"] == "b", "started_at"] = times[1]
    with pytest.raises(ValueError, match="overlap"):
        queries.deployment_history(rows)


def test_a_restart_that_starts_from_an_older_bar_chains_at_its_predecessors_last_time() -> None:
    # Run a records the 14:36 bar and stops; run b starts at 14:37:42 and records 14:35 first.
    bar = pd.Timestamp("2026-12-16 14:30", tz="UTC") + pd.to_timedelta([0, 6, 5, 7, 8], "min")
    rows = pd.DataFrame(
        {
            "run_id": ["a", "a", "b", "b", "b"],
            "continued_from": None,
            "started_at": [bar[0]] * 2 + [pd.Timestamp("2026-12-16 14:37:42", tz="UTC")] * 3,
            "ended_at": [pd.Timestamp("2026-12-16 14:37:34", tz="UTC")] * 2 + [pd.NaT] * 3,
            "ts": bar,
            "equity": [100, 120, 500, 510, 490],
        }
    )
    curve, runs = queries.deployment_history(rows)
    assert curve["ts"].tolist() == [bar[0], bar[1], bar[3], bar[4]]
    assert curve["pnl"].tolist() == [0, 20, 30, 10]
    assert runs.loc["b", "ts"] == bar[1]
    assert runs["total_return"].tolist() == pytest.approx([0.2, -0.02])
    # Run a stopped after run b started, within one bar: its bars alone cannot show it.
    rows.loc[rows["run_id"] == "a", "ended_at"] = pd.Timestamp("2026-12-16 14:37:50", tz="UTC")
    with pytest.raises(ValueError, match="overlap"):
        queries.deployment_history(rows)


def test_single_run_preserves_its_own_pnl_and_return() -> None:
    rows = pd.DataFrame(
        {
            "run_id": "a",
            "continued_from": None,
            "started_at": NOW,
            "ended_at": pd.NaT,
            "ts": pd.date_range(NOW, periods=3),
            "equity": [200, 230, 190],
        }
    )
    curve, runs = queries.deployment_history(rows)
    assert curve["pnl"].tolist() == [0, 30, -10]
    assert runs["total_return"].item() == pytest.approx(-0.05)


def test_deployment_result_measures_every_run_against_the_first_runs_capital() -> None:
    day = pd.Timestamp("2026-01-05", tz="UTC")
    rows = pd.DataFrame(
        {
            "run_id": ["a", "a", "b", "b", "c"],
            "continued_from": None,
            "started_at": [day] * 2
            + [day + pd.Timedelta(days=1)] * 2
            + [day + pd.Timedelta(days=2)],
            "ended_at": pd.NaT,
            "ts": [
                day,
                day + pd.Timedelta(hours=12),
                day + pd.Timedelta(days=1),
                day + pd.Timedelta(days=1, hours=12),
                day + pd.Timedelta(days=2),
            ],
            "equity": [1000, 1100, 5000, 4700, 300],
        }
    )
    curve, runs = queries.deployment_history(rows)
    result = queries.deployment_result(curve, runs)
    # Run a +100, run b −300, run c has not moved: −200 on 1,000 of initial capital.
    assert result["net_pnl"] == pytest.approx(-200)
    assert result["total_return"] == pytest.approx(-0.2)
    # Each run's daily returns are on its own equity: +10% and −6%. What a run starts with is no
    # return: not the 5,000 of run b, and not the only point of run c.
    daily = np.array([0.1, -0.06])
    assert result["period_sharpe"] == pytest.approx(daily.mean() / daily.std(ddof=1))
    assert result["period_sortino"] == pytest.approx(daily.mean() / np.sqrt(0.06**2 / 2))
    assert result["risk_returns"] == 2


@pytest.mark.parametrize(("step", "gap"), [("D", 0), ("D", 1), ("7D", 0)])
@pytest.mark.parametrize("continued", [False, True])
def test_a_restart_adds_no_return_of_its_own(step, gap, continued) -> None:
    """A run on daily or weekly bars has one point a bar, so a later run's first is alone."""
    moves = [0.02, -0.01, 0.04, 0.03]
    bar = pd.Timedelta(step if step[0].isdigit() else f"1{step}")
    first = pd.Timestamp("2026-01-05", tz="UTC")
    left = [100.0, 102.0, 102.0 * 0.99]
    if continued:
        # From the equity and the bar the first run ended on, as ``save_run_continuation`` writes.
        opening, start = left[-1], first + 2 * bar - pd.Timedelta(microseconds=1)
        times = [start, *(first + (3 + gap + number) * bar for number in range(2))]
    else:
        opening = 100.0
        times = [first + (3 + gap + number) * bar for number in range(3)]
    taken = [opening, opening * 1.04, opening * 1.04 * 1.03]
    rows = pd.DataFrame(
        {
            "run_id": ["a"] * 3 + ["b"] * 3,
            "continued_from": [None] * 3 + ["a" if continued else None] * 3,
            "started_at": [first] * 3 + [first + 3 * bar] * 3,
            "ended_at": pd.NaT,
            "ts": [first, first + bar, first + 2 * bar, *times],
            "equity": left + taken,
        }
    )
    result = queries.deployment_result(*queries.deployment_history(rows))
    returns = np.array(moves)
    assert result["risk_returns"] == 4
    assert result["period_sharpe"] == pytest.approx(returns.mean() / returns.std(ddof=1))


def test_the_bar_a_run_took_over_on_and_decided_again_is_no_return() -> None:
    bar = pd.Timestamp("2026-01-05", tz="UTC")
    times = [bar - pd.Timedelta(microseconds=1), bar, bar + pd.Timedelta(days=1)]
    daily = pd.DataFrame({"ts": times, "equity": [100.0, 100.0, 104.0]})
    assert queries.daily_risk(daily)["risk_returns"] == 1


def _single_run(equity: list[float]) -> pd.DataFrame:
    """A run with an equity point at the start of its first day, then one near each day's end."""
    first = pd.Timestamp("2026-01-05", tz="UTC")
    ts = [first, *(first + pd.Timedelta(hours=23 + 24 * day) for day in range(len(equity) - 1))]
    return pd.DataFrame(
        {
            "run_id": "a",
            "continued_from": None,
            "started_at": first,
            "ended_at": pd.NaT,
            "ts": ts,
            "equity": equity,
        }
    )


@pytest.mark.parametrize(
    ("equity", "returns"),
    [
        # Doubling and halving: a fixed capital would count 100, −100, 100 as the same size.
        ([100.0, 200.0, 100.0, 150.0, 90.0], 4),
        # Bankrupt on the third day, whatever the equity does after it.
        ([100.0, 120.0, 90.0, -10.0, 50.0], 2),
        ([100.0, 0.0, 0.0], 0),
    ],
)
def test_a_deployment_of_one_run_has_that_runs_own_ratios(equity, returns) -> None:
    rows = _single_run(equity)
    deployment = queries.deployment_result(*queries.deployment_history(rows))
    own = queries.backtest_result(rows[["ts", "equity"]], equity[0], equity[-1], None)
    for name in ("period_sharpe", "period_sortino", "risk_returns"):
        assert deployment[name] == pytest.approx(own[name], nan_ok=True)
    assert own["risk_returns"] == returns


def test_what_a_bankrupt_run_lost_stays_lost_after_a_redeploy() -> None:
    rows = _single_run([100.0, 110.0, 99.0, -20.0])
    later = pd.Timedelta(days=5)
    again = rows.assign(run_id="b", started_at=rows["started_at"] + later, ts=rows["ts"] + later)
    curve, runs = queries.deployment_history(pd.concat([rows, again], ignore_index=True))
    assert (curve["growth"].iloc[4:] == 0).all()
    # The days up to it are all that has a return: +10% and −10%.
    result = queries.deployment_result(curve, runs)
    assert result["risk_returns"] == 2 and result["period_sharpe"] == pytest.approx(0)


def _capital_change_rows() -> pd.DataFrame:
    """Run a started with 8,000,000; runs b and c with 1,000,000, each up 10,000."""
    day = pd.Timestamp("2026-12-09", tz="UTC")
    starts = [day, day + pd.Timedelta(days=1), day + pd.Timedelta(days=2)]
    return pd.DataFrame(
        {
            "run_id": ["a", "a", "b", "b", "c", "c"],
            "initial_cash": [8_000_000.0] * 2 + [1_000_000.0] * 4,
            "continued_from": None,
            "started_at": [starts[0]] * 2 + [starts[1]] * 2 + [starts[2]] * 2,
            "ended_at": [starts[1]] * 2 + [starts[2]] * 2 + [pd.NaT] * 2,
            "ts": [s + pd.Timedelta(hours=h) for s in starts for h in (0, 12)],
            "equity": [8_000_000, 7_900_000, 1_000_000, 1_010_000, 1_000_000, 1_010_000],
        }
    )


def test_a_change_in_starting_capital_starts_a_new_deployment() -> None:
    rows = _capital_change_rows()
    latest = queries.deployment_segment(rows, "c")
    assert latest.rows["run_id"].unique().tolist() == ["b", "c"]
    assert (latest.earlier_cash, latest.later) == (8_000_000.0, False)
    # 20,000 on 1,000,000, not on the first run's 8,000,000 nor net of its −100,000.
    result = queries.deployment_result(*queries.deployment_history(latest.rows))
    assert result["total_return"] == pytest.approx(0.02)
    assert queries.deployment_segment(rows, "b").rows.equals(latest.rows)
    # A run outside the history has no deployment here, never another one's.
    missing = queries.deployment_segment(rows, "unknown")
    assert missing.rows.empty and (missing.earlier_cash, missing.later) == (None, False)
    earlier = queries.deployment_segment(rows, "a")
    assert earlier.rows["run_id"].unique().tolist() == ["a"]
    assert (earlier.earlier_cash, earlier.later) == (None, True)
    # Capital that returns to an earlier amount is still a change.
    rows.loc[rows["run_id"] == "c", "initial_cash"] = 8_000_000.0
    assert queries.deployment_segment(rows, "c").rows["run_id"].unique().tolist() == ["c"]


def test_a_sim_drawdown_is_a_backtests_over_every_equity_point() -> None:
    day = pd.Timestamp("2026-01-05", tz="UTC")
    hour = pd.Timedelta(hours=1)

    def run(run_id: str, start: int, *equity: float) -> pd.DataFrame:
        ts = [day + (start + i) * hour for i in range(len(equity))]
        return pd.DataFrame({"run_id": run_id, "ts": ts, "equity": equity})

    # Run a dips to 1,000 and recovers within the day. Run b restarts from other cash: its fall
    # of 300 starts at the 1,150 the deployment had reached.
    points = pd.concat(
        [run("a", 0, 1_000, 1_250, 1_000, 1_150), run("b", 24, 500, 200, 600), run("c", 48, 700)]
    )
    history = points.assign(
        started_at=points.groupby("run_id")["ts"].transform("min"),
        ended_at=pd.NaT,
        continued_from=None,
        initial_cash=1_000.0,
    )
    closes = history.drop_duplicates(["run_id"], keep="last")
    rows = pd.concat([history.drop_duplicates(["run_id"]), closes]).drop_duplicates()

    def drawdowns(run_ids: list[str], *, by_deployment: bool) -> dict[str, float]:
        params = queries.drawdown_params(rows, run_ids, "acct", by_deployment=by_deployment)
        assert params[0] == "acct"
        return equity_drawdowns(points, params).set_index("run_id")["max_drawdown"].to_dict()

    chained = pd.Series([1_000, 1_250, 1_000, 1_150, 1_150, 850, 1_250, 1_250], dtype=float)
    worst = (chained / chained.cummax() - 1).min()
    assert worst == pytest.approx(850 / 1_250 - 1)
    # Whichever of its runs is chosen, a deployment has one drawdown.
    whole = drawdowns(["c", "a"], by_deployment=True)
    assert whole == {"c": pytest.approx(worst), "a": pytest.approx(worst)}
    # A run alone reads as a backtest of the same points.
    alone = drawdowns(["a", "b", "c", "gone"], by_deployment=False)
    assert alone == {"a": pytest.approx(-0.2), "b": pytest.approx(-0.6), "c": 0.0}

    assert queries.drawdown_params(rows, ["gone"], "acct", by_deployment=True) is None
    overlapping = rows.assign(started_at=day)
    assert queries.drawdown_params(overlapping, ["c"], "acct", by_deployment=True) is None


def test_deployment_returns_are_the_deployment_groups_total_return() -> None:
    rows = _capital_change_rows()
    table = pd.DataFrame(
        {
            "run_id": ["c", "a", "x", "y"],
            "account_id": ["acct", "acct", "acct", None],
            "mode": ["sim", "sim", "backtest", "live"],
            "return": [0.01, -0.0125, 0.3, 0.4],
        }
    )
    out = queries.with_deployment_returns(table, {("acct", "sim"): rows})
    assert out["return"].tolist() == pytest.approx([0.02, -0.0125, 0.3, 0.4])
    assert out["deployment_runs"].tolist()[:2] == [2, 1]
    assert out["deployment_start"].tolist()[:2] == [rows["started_at"][2], rows["started_at"][0]]
    assert out[["deployment_runs", "deployment_start"]].iloc[2:].isna().all().all()
    assert out["deployment_note"].isna().all()
    # Runs that cannot be chained leave the return blank rather than the run's own.
    overlapping = rows.assign(ended_at=pd.NaT, ts=rows["ts"] + pd.Timedelta(days=5))
    out = queries.with_deployment_returns(table, {("acct", "sim"): overlapping})
    assert np.isnan(out["return"].iloc[0]) and out["return"].iloc[2] == 0.3
    assert out["deployment_note"].iloc[0] == queries.UNCHAINED
    # A run the history does not hold, such as one past its latest runs, shows no figures and
    # says why, rather than the latest deployment's return and run count.
    outside = table.assign(run_id=["gone", "a", "x", "y"])
    out = queries.with_deployment_returns(outside, {("acct", "sim"): rows})
    assert np.isnan(out["return"].iloc[0]) and np.isnan(out["deployment_runs"].iloc[0])
    assert out["deployment_note"].iloc[0] == queries.NOT_IN_HISTORY
    assert out["return"].iloc[1] == pytest.approx(-0.0125)


def test_pooled_trades_stay_empty_before_the_first_exit() -> None:
    empty = queries.trade_stats(queries.pooled_trades(pd.DataFrame(), pd.DataFrame()))
    assert empty["trades"] == 0
    assert np.isnan(empty["win_rate"]) and np.isnan(empty["profit_factor"])


def test_deployment_daily_changes_skip_a_first_day_with_only_the_starting_point() -> None:
    day = pd.Timestamp("2026-01-05", tz="UTC")
    rows = pd.DataFrame(
        {
            "run_id": "a",
            "continued_from": None,
            "started_at": day,
            "ended_at": pd.NaT,
            "ts": [day, day + pd.Timedelta(days=1), day + pd.Timedelta(days=2)],
            "equity": [1000, 1100, 1050],
        }
    )
    result = queries.deployment_result(*queries.deployment_history(rows))
    # Two daily returns; a zero for the starting day would lower both figures' spread.
    daily = np.array([0.1, 1050 / 1100 - 1])
    assert result["period_sharpe"] == pytest.approx(daily.mean() / daily.std(ddof=1))
    assert result["period_sortino"] == pytest.approx(daily.mean() / np.sqrt(daily[1] ** 2 / 2))


def test_buckets_start_where_time_bucket_puts_them() -> None:
    ts = pd.Timestamp("2026-12-17 13:47", tz="UTC")  # a Thursday
    assert queries.bucket_start(ts, "H1") == pd.Timestamp("2026-12-17 13:00", tz="UTC")
    assert queries.bucket_start(ts, "H4") == pd.Timestamp("2026-12-17 12:00", tz="UTC")
    assert queries.bucket_start(ts, "D1") == pd.Timestamp("2026-12-17", tz="UTC")
    assert queries.bucket_start(ts, "W1") == pd.Timestamp("2026-12-14", tz="UTC")  # Monday
    # Buckets are UTC-aligned whatever zone the time is given in.
    assert queries.bucket_start(ts.tz_convert("Asia/Taipei"), "D1") == queries.bucket_start(
        ts, "D1"
    )
    assert queries.bucket_count(ts, ts + pd.Timedelta(hours=2), "H1") == 3
    assert queries.resolution_options("M1") == list(queries.RESOLUTIONS)
    assert queries.resolution_options("H1") == ["H1", "H4", "D1", "W1"]
    # A coarser resolution holds a whole number of the run's bars.
    assert queries.resolution_options("M3") == ["M3", "M15", "M30", "H1", "H4", "D1", "W1"]
    assert queries.resolution_options("M45") == ["M45", "D1", "W1"]


def test_a_chart_reads_a_bounded_number_of_buckets_however_long_the_run() -> None:
    first = pd.Timestamp("2014-03-21 00:45", tz="UTC")
    last = pd.Timestamp("2026-12-18 10:39", tz="UTC")
    # Twelve years of minute bars are drawn whole on daily ones.
    assert queries.span_resolution("M1", first, last) == "D1"
    assert queries.bucket_count(first, last, "D1") <= queries.MAX_POINTS
    assert queries.equity_window(first, last, "D1") == (first, last)
    assert queries.span_resolution("M1", last - pd.Timedelta(days=2), last) == "M1"
    assert queries.span_resolution("M1", last - pd.Timedelta(days=10), last) == "M5"
    # A finer resolution than the span allows reads the latest MAX_POINTS buckets.
    start, end = queries.equity_window(first, last, "M1")
    assert end == last and queries.bucket_count(start, end, "M1") == queries.MAX_POINTS
    params = queries.equity_bucket_params("r", "a", start, end, "M1")
    assert len(params) == queries.EQUITY_BUCKETS.count("%s")
    assert (params[4] - params[3]) / pd.Timedelta(seconds=params[5]) + 1 == queries.MAX_POINTS
    # A price window holds at most MAX_POINTS buckets and MAX_SOURCE_BARS of the run's bars.
    start, end = queries.price_window("M1", "D1", last)
    instant = pd.Timedelta(microseconds=1)
    assert end + instant == queries.bucket_start(last, "D1") + pd.Timedelta(days=1)
    assert end + instant - start <= queries.MAX_SOURCE_BARS * pd.Timedelta(minutes=1)
    start, end = queries.price_window("M1", "M5", last, (first, last))
    assert end + instant == queries.bucket_start(
        last + queries.TRADE_PAD_BARS * pd.Timedelta(minutes=5), "M5"
    ) + pd.Timedelta(minutes=5)
    assert (end + instant - start) / pd.Timedelta(minutes=5) == queries.MAX_POINTS


def test_a_zoomed_view_reads_its_span_and_as_much_either_side_at_the_finest_fitting_bars() -> None:
    first = pd.Timestamp("2014-03-21 00:45", tz="UTC")
    last = pd.Timestamp("2026-12-18 10:39", tz="UTC")
    # The whole run in view reads the whole run, at the resolution the chart opens on.
    whole = queries.view_window("M1", (first, last), bounds=(first, last))
    assert whole[0] == queries.span_resolution("M1", first, last) == "D1"
    assert whole[1] == queries.bucket_start(first, "D1") and whole[2] > last
    # Two weeks in the middle read six weeks of finer bars.
    start = pd.Timestamp("2020-06-01", tz="UTC")
    end = start + pd.Timedelta(days=14)
    resolution, lo, hi = queries.view_window("M1", (start, end), bounds=(first, last))
    assert resolution == "M15"
    assert lo == start - pd.Timedelta(days=14) and hi < end + pd.Timedelta(days=14, minutes=15)
    assert queries.bucket_count(lo, hi, resolution) <= queries.MAX_POINTS
    assert queries.bucket_count(lo, hi, "M5") > queries.MAX_POINTS
    # The reader's bars hold: a span too long for them keeps MAX_POINTS around the middle.
    resolution, lo, hi = queries.view_window("M1", (start, end), "M1", (first, last))
    middle = start + (end - start) / 2
    assert resolution == "M1" and lo < middle < hi
    assert queries.bucket_count(lo, hi, "M1") == queries.MAX_POINTS
    # A price window also holds at most MAX_SOURCE_BARS of the run's own bars.
    resolution, lo, hi = queries.view_window(
        "M1", (first, last), bounds=(first, last), source_bars=True
    )
    assert hi - lo <= queries.MAX_SOURCE_BARS * pd.Timedelta(minutes=1)


def test_the_chart_asks_for_finer_bars_exactly_where_the_view_window_reads_them() -> None:
    start = pd.Timestamp("2020-06-01", tz="UTC")
    for source_bars in (False, True):
        for resolution in ("M5", "H1", "D1"):
            below = queries.finer_below("M1", resolution, source_bars=source_bars)
            for length, finer in ((below - 3600, True), (below + 86400, False)):
                view = (start, start + pd.Timedelta(seconds=length))
                read, *_ = queries.view_window("M1", view, source_bars=source_bars)
                shorter = interval_to_timedelta(read) < interval_to_timedelta(resolution)
                assert shorter is finer, (source_bars, resolution, length, read)
    assert queries.finer_below("M1", "M1") is None


def test_a_drawdown_inside_a_run_runs_from_the_peak_before_it() -> None:
    equity = pd.DataFrame(
        {"ts": pd.date_range("2026-01-01", periods=3, freq="D"), "equity": [90.0, 95.0, 85.0]}
    )
    assert queries.with_drawdown(equity)["drawdown"].tolist() == pytest.approx([0, 0, -10 / 95])
    after = queries.with_drawdown(equity, prior_peak=100.0)
    assert after["drawdown"].tolist() == pytest.approx([-0.1, -0.05, -0.15])
    assert after["drawdown_amount"].tolist() == pytest.approx([-10, -5, -15])
    assert queries.with_drawdown(equity, prior_peak=80.0)["drawdown"].iloc[0] == 0


def test_a_strategy_that_trades_once_a_day_on_minute_bars_is_drawn_on_hourly_ones() -> None:
    days = pd.bdate_range("2026-11-02", periods=30, tz="UTC")
    entries = pd.Series(days + pd.Timedelta(hours=7))
    assert queries.trade_resolution("M1", entries) == "H1"
    # Entries an hour apart leave nothing coarser than the run's own bars.
    hourly = pd.Series(pd.date_range("2026-11-02", periods=30, freq="h", tz="UTC"))
    assert queries.trade_resolution("M1", hourly) == "M5"
    assert queries.trade_resolution("H1", hourly) == "H1"
    assert queries.trade_resolution("M1", entries.iloc[:1]) is None


def test_bucket_queries_aggregate_in_the_database_and_seek_one_point_per_bucket() -> None:
    bars = " ".join(queries.RUN_BARS_BUCKETS.split())
    assert "time_bucket(make_interval(secs => %s), ts, %s::timestamptz)" in bars
    for aggregate in ("first(open, ts)", "max(high)", "min(low)", "last(close, ts)"):
        assert aggregate in bars
    # Each bar counts once, at its last stored version.
    assert "DISTINCT ON (ts)" in bars
    assert "ORDER BY ts, observed_at DESC NULLS LAST, available_at DESC" in bars
    equity = " ".join(queries.EQUITY_BUCKETS.split())
    assert "generate_series(%s::timestamptz, %s::timestamptz, make_interval(secs => %s))" in equity
    assert "e.ts < k.start_ts + make_interval(secs => %s) ORDER BY e.ts DESC LIMIT 1" in equity
    # A backtest's drawdown on the Overview is its stored one, over every equity point;
    # sim and live drawdowns come from DEPLOYMENT_HISTORY, so RECENT_DRAWDOWNS skips them.
    for sql in (queries.RECENT_DRAWDOWNS, queries.RECENT_DRAWDOWNS_LATEST):
        flat = " ".join(sql.split())
        assert "JOIN strategy_performance sp ON sp.run_id = r.run_id" in flat
        assert "WHERE r.mode = 'backtest'" in flat
        assert "equity_curve" not in flat and sql.count("%s") == 1


def test_backtest_ratios_come_from_daily_returns_of_the_whole_run() -> None:
    from tests.console.sample_data import equity_buckets

    # Thirty days of minute equity gaining 0.1% a day under minute noise.
    times = pd.date_range("2026-11-01", periods=30 * 1440, freq="min", tz="UTC")
    rng = np.random.default_rng(1)
    drift = 0.001 / 1440 + rng.normal(0, 4e-5, len(times))
    minutes = pd.DataFrame(
        {
            "ts": times,
            "equity": 1_000_000 * np.cumprod(1 + drift),
            "gross_exposure": 0.0,
            "net_exposure": 0.0,
            "concentration": 0.0,
        }
    )
    # Per-minute ratios read 0.00 whatever the strategy earned.
    assert abs(queries.period_risk(minutes)["period_sharpe"]) < 0.05
    params = queries.equity_bucket_params("r", "a", times[0], times[-1], "D1")
    daily = equity_buckets(minutes, params)
    assert len(daily) == 31  # the first point, then each day's last
    result = queries.backtest_result(daily, 1_000_000.0, minutes["equity"].iloc[-1], -0.05)
    assert result["period_sharpe"] > 0.3 and result["period_sortino"] > 0.3
    assert result["max_drawdown"] == -0.05
    assert result["total_return"] == pytest.approx(minutes["equity"].iloc[-1] / 1e6 - 1)
    # The daily closes would give a smaller one, so without a stored drawdown there is none.
    unstored = queries.backtest_result(daily, 1e6, minutes["equity"].iloc[-1], None)
    assert np.isnan(unstored["max_drawdown"])
    # Return is the latest equity point's, not the last daily sample's.
    assert queries.backtest_result(daily.iloc[:-1], 1e6, 1.5e6, None)["total_return"] == 0.5


def test_ratios_annualize_daily_figures_by_the_trading_days_of_the_runs_calendars() -> None:
    assert queries.days_per_year(["XTAIFEX", "SIFMA_US"]) == 252
    # A market open every day gives the run a daily return every day of the year.
    assert queries.days_per_year(["XTAIFEX", "24/7"]) == 365
    assert queries.days_per_year([]) is None
    daily = {"period_sharpe": 0.1, "period_sortino": 0.2}
    exchange = queries.return_period(
        subscriptions(("H1", "XTAIFEX"), ("M5", "XNYS"), ("D1", "XTAIFEX"))
    )
    assert (exchange.unit, exchange.per_year, exchange.fewest) == ("day", 252, 60)
    assert queries.annualized(daily, exchange) == pytest.approx(
        {"sharpe": 0.1 * np.sqrt(252), "sortino": 0.2 * np.sqrt(252)}
    )
    unknown = queries.return_period(subscriptions(("H1", None)))
    assert unknown.per_year is None and unknown.unknown == "No trading calendar recorded"
    assert all(np.isnan(v) for v in queries.annualized(daily, unknown).values())
    # Under sixty days both are withheld, and one place says so.
    assert queries.annualized(daily | {"risk_returns": 60}, exchange)["sharpe"] > 0
    few = queries.annualized(daily | {"risk_returns": 59}, exchange)
    assert all(np.isnan(v) for v in few.values())
    assert queries.too_few_returns(60, exchange) is None
    assert queries.too_few_returns(None, exchange) is None
    assert queries.too_few_returns(59, exchange) == "59 days, needs 60"
    assert queries.too_few_returns(1, exchange) == "1 day, needs 60"
    # A deployment whose runs trade by different years has no one of them, whichever is chosen.
    mixed = queries.return_period(subscriptions(("H1", "XTAIFEX"), ("H1", "24/7")))
    assert mixed.per_year is None and "different number of days" in mixed.unknown
    assert np.isnan(queries.annualized(daily, mixed)["sharpe"])
    assert queries.too_few_returns(10, mixed) is None
    # The days a ratio rests on: daily returns after the first point, or daily P&L changes.
    times = pd.date_range("2026-11-01", periods=5, freq="D", tz="UTC")
    curve = pd.DataFrame({"ts": times, "equity": [100.0, 101, 99, 102, 103]})
    assert queries.backtest_result(curve, 100.0, 103.0, None)["risk_returns"] == 4
    runs = curve.assign(run_id="r", started_at=times[0], ended_at=pd.NaT, initial_cash=100.0)
    runs["continued_from"] = None
    result = queries.deployment_result(*queries.deployment_history(runs))
    assert result["risk_returns"] == 4


@pytest.mark.parametrize(
    ("timeframe", "days", "per_year", "short"),
    [("W1", 7, 52, "29 weeks, needs 30"), ("MN1", 30, 12, "29 months, needs 30")],
)
def test_weekly_and_monthly_returns_are_annualized_as_what_they_are(
    timeframe, days, per_year, short
) -> None:
    """A run on such bars has no equity from one day to the next, whatever its market trades."""
    moves = np.random.default_rng(0).normal(0.01, 0.02, 104)
    ts = pd.date_range("2024-01-01", periods=105, freq=f"{days}D", tz="UTC")
    curve = pd.DataFrame({"ts": ts, "equity": 100 * np.cumprod(np.r_[1, 1 + moves])})
    result = queries.backtest_result(curve, 100.0, curve["equity"].iloc[-1], None)
    period = queries.return_period(subscriptions((timeframe, "24/7")))
    assert result["risk_returns"] == 104
    expected = moves.mean() / moves.std(ddof=1) * np.sqrt(per_year)
    assert queries.annualized(result, period)["sharpe"] == pytest.approx(expected)
    assert queries.too_few_returns(29, period) == short
    assert queries.too_few_returns(30, period) is None
    # Neither other lengths over a day nor a mix of lengths has one number of returns a year.
    for mixed in ([timeframe, "H1"], ["W2"], ["D3"]):
        period = queries.return_period(subscriptions(*((each, "24/7") for each in mixed)))
        assert np.isnan(queries.annualized(result, period)["sharpe"])
        # And no number of them would do, so none is asked for.
        assert queries.too_few_returns(10, period) is None


def test_buckets_are_fixed_lengths_in_seconds_whatever_the_session_time_zone() -> None:
    from datetime import timedelta

    # A day or week sent as an interval is a calendar unit, which PostgreSQL steps in the
    # session's time zone: across a daylight saving change in New York time, daily buckets
    # shift by an hour, to 01:00 or 23:00 UTC.
    for resolution in queries.RESOLUTIONS:
        params = queries.equity_bucket_params("r", "a", NOW, NOW, resolution)
        steps = [p for p in params if isinstance(p, (int, float, timedelta, pd.Timedelta))]
        assert steps == [queries.bucket_seconds(resolution)] * 2
        assert all(type(step) is int for step in steps)
    assert queries.bucket_seconds("D1") == 86_400 and queries.bucket_seconds("W1") == 604_800
    for sql, steps in ((queries.EQUITY_BUCKETS, 2), (queries.RUN_BARS_BUCKETS, 1)):
        assert "::interval" not in sql and sql.count("make_interval(secs => %s)") == steps


def test_reads_made_at_once_do_not_wait_for_one_another(monkeypatch) -> None:
    import threading

    import psycopg2
    from librae.console import db

    class Connection:
        closed = False

    opened, dropped = [], []
    together = threading.Barrier(3, timeout=10)

    def fetch(conn, sql, params):
        if conn in dropped:
            conn.closed = True
            raise psycopg2.OperationalError("server closed the connection")
        if sql == "together":
            together.wait()  # passes only once three reads are running
        return pd.DataFrame({"read": [sql]})

    monkeypatch.setenv(db.DSN_ENV, "dbname=at-once")
    monkeypatch.setattr(db, "_connect", lambda dsn: opened.append(Connection()) or opened[-1])
    monkeypatch.setattr(db, "_fetch", fetch)
    db.query.clear()
    db.at_once(*(lambda n=n: db.query("together", (n,)) for n in range(3)))
    assert len(opened) == 3
    # Their connections serve the reads after them, and one that dropped meanwhile is replaced.
    db.query("next")
    assert len(opened) == 3
    dropped.extend(opened)
    assert db.query("later")["read"].tolist() == ["later"] and len(opened) == 4
    # A failure is the reader's to tell of; a page that only reads ahead leaves it to its parts.
    dropped.append(opened[-1])
    monkeypatch.setattr(db, "_connect", lambda dsn: opened[-1])
    with pytest.raises(psycopg2.OperationalError):
        db.at_once(lambda: db.query("fails"))
    db.read_ahead(lambda: db.query("fails"))
    db.query.clear()


def test_the_console_session_reads_in_utc(monkeypatch) -> None:
    import psycopg2
    from librae.console import db

    executed = []

    class Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params=None):
            executed.append(sql)

    class Connection:
        closed = False

        def set_session(self, **kwargs):
            pass

        def cursor(self):
            return Cursor()

    monkeypatch.setattr(psycopg2, "connect", lambda dsn, **params: Connection())
    db._connect("dbname=fake")
    assert "SET TIME ZONE 'UTC'" in executed
