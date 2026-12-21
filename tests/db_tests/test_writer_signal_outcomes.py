"""Tests for signal_events write path in timescale_writer."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from librae.backtest.cache import build_backtest_cache_key
from librae.backtest.schema import StrategyMetrics
from librae.core.market_data import MarketDataSubscription
from librae.core.run_config import RunConfig, version_from_settings, version_settings
from librae.db.timescale_writer import (
    _claim_backtest_cache_key,
    save_backtest_output,
    save_signal_results,
    save_strategy_results,
    write_equity_curve_point,
    write_run_bars,
    write_run_metadata,
    write_signal_event,
    write_strategy_performance,
    write_trade_event,
)

from tests.conftest import make_test_cfg


def _test_cfg(**overrides) -> RunConfig:
    overrides.setdefault("mode", "backtest")
    overrides.setdefault("params", {"a": 1})
    return make_test_cfg(**overrides)


def _subscription(
    *,
    symbol: str = "BTCUSDT",
    timeframe: str = "H1",
    calendar_id: str = "24/7",
    session_mode: str = "extended",
    data_source: str = "test",
    instrument_type: str = "spot",
) -> MarketDataSubscription:
    return MarketDataSubscription(
        symbol=symbol,
        timeframe=timeframe,
        calendar_id=calendar_id,
        session_mode=session_mode,
        data_source=data_source,
        instrument_type=instrument_type,
    )


def _config_subscriptions(config: RunConfig) -> tuple[MarketDataSubscription, ...]:
    from librae.config.symbols import resolve_symbol
    from librae.core.market_data import subscription_from_instrument

    return tuple(
        subscription_from_instrument(
            resolve_symbol(config, symbol),
            timeframe=config.timeframe,
            session_mode=config.session_mode,
        )
        for symbol in config.symbols
    )


@patch("librae.db.timescale_writer.require_current_schema")
def test_run_metadata_persists_execution_policy_separately_from_params(_mock_schema):
    cursor = MagicMock()

    write_run_metadata(
        "run-1",
        "strategy",
        ["BTCUSDT"],
        "H1",
        "backtest",
        data_source="run-default",
        data_source_by_symbol={"BTCUSDT": "instrument-source"},
        session_mode="regular",
        primary_subscriptions=(
            _subscription(
                session_mode="regular",
                data_source="instrument-source",
            ),
        ),
        params={"window": 20},
        execution_policy={
            "max_bar_volume_participation_rate": 0.1,
        },
        risk_policy={"max_drawdown_rate": 0.2},
        config_hash="config-a",
        backtest_revision="revision-a",
        backtest_cache_key="cache-a",
        cur=cursor,
    )

    values = cursor.execute.call_args.args[1]
    sql = cursor.execute.call_args.args[0]
    assert json.loads(values[5]) == {"BTCUSDT": "instrument-source"}
    assert json.loads(values[6]) == [
        _subscription(session_mode="regular", data_source="instrument-source").to_dict()
    ]
    assert values[7] == "regular"
    assert json.loads(values[13]) == {"window": 20}
    assert json.loads(values[14]) == {
        "max_bar_volume_participation_rate": 0.1,
    }
    assert json.loads(values[15]) == {"max_drawdown_rate": 0.2}
    assert values[16:] == (
        "config-a",
        "revision-a",
        "cache-a",
        *(None,) * 7,
    )
    assert "backtest_runs.primary_subscriptions = EXCLUDED.primary_subscriptions" in sql


@patch("librae.db.timescale_writer.require_current_schema")
def test_run_metadata_stores_the_description_and_a_rewrite_replaces_it(_mock_schema) -> None:
    cursor = MagicMock()

    write_run_metadata(
        "run-1",
        "strategy",
        ["BTCUSDT"],
        "H1",
        "sim",
        data_source="test",
        primary_subscriptions=(_subscription(),),
        description="Fades the open.\nFlat by the close.",
        cur=cursor,
    )

    sql, values = cursor.execute.call_args.args
    columns = sql.split("(", 1)[1].split(")", 1)[0].split(",")
    stored = dict(zip((column.strip() for column in columns), values, strict=True))
    assert stored["description"] == "Fades the open.\nFlat by the close."
    assert "description=EXCLUDED.description" in sql


@patch("librae.db.timescale_writer.require_current_schema")
def test_run_metadata_stores_the_display_timeframe_and_a_rewrite_replaces_it(_mock_schema) -> None:
    cursor = MagicMock()

    write_run_metadata(
        "run-1",
        "strategy",
        ["BTCUSDT"],
        "M1",
        "sim",
        data_source="test",
        primary_subscriptions=(_subscription(timeframe="M1"),),
        display_timeframe="1h",
        cur=cursor,
    )

    sql, values = cursor.execute.call_args.args
    columns = sql.split("(", 1)[1].split(")", 1)[0].split(",")
    stored = dict(zip((column.strip() for column in columns), values, strict=True))
    assert stored["display_timeframe"] == "H1"
    assert "display_timeframe=EXCLUDED.display_timeframe" in sql


@patch("librae.db.timescale_writer.require_current_schema")
def test_run_metadata_rejects_existing_different_immutable_identity(_mock_schema) -> None:
    cursor = MagicMock(rowcount=0)

    with pytest.raises(ValueError, match="different immutable identity"):
        write_run_metadata(
            "reused-run",
            "strategy",
            ["BTCUSDT"],
            "H1",
            "backtest",
            data_source="test",
            primary_subscriptions=(_subscription(),),
            cur=cursor,
        )


def _stored_run(cursor: MagicMock) -> dict[str, object]:
    sql, values = cursor.execute.call_args.args
    columns = sql.split("(", 1)[1].split(")", 1)[0].split(",")
    return dict(zip((column.strip() for column in columns), values, strict=True))


@patch("librae.db.timescale_writer.require_current_schema")
def test_run_metadata_stores_the_strategy_version_and_never_changes_it(_mock_schema) -> None:
    cursor = MagicMock(rowcount=1)
    settings = version_settings(_test_cfg())

    write_run_metadata(
        "run-1",
        "strategy",
        ["BTCUSDT"],
        "H1",
        "sim",
        data_source="test",
        primary_subscriptions=(_subscription(),),
        version_settings=settings,
        code_revision=" sha256:image-a ",
        cur=cursor,
    )

    stored = _stored_run(cursor)
    assert stored["strategy_version"] == version_from_settings(settings, "sha256:image-a")
    assert stored["code_revision"] == "sha256:image-a"
    assert json.loads(stored["version_settings"]) == settings
    update, condition = cursor.execute.call_args.args[0].split("WHERE", 1)
    for column in ("strategy_version", "code_revision"):
        assert f"backtest_runs.{column} IS NOT DISTINCT FROM EXCLUDED.{column}" in condition
        assert f"{column}=EXCLUDED.{column}" not in update


@patch("librae.db.timescale_writer.require_current_schema")
def test_run_metadata_stores_the_data_gaps_and_a_rewrite_replaces_them(_mock_schema) -> None:
    cursor = MagicMock(rowcount=1)
    gaps = [{"symbol": "BTCUSDT", "date": "2024-01-02"}]

    write_run_metadata(
        "run-1",
        "strategy",
        ["BTCUSDT"],
        "H1",
        "backtest",
        data_source="test",
        primary_subscriptions=(_subscription(),),
        data_gaps=gaps,
        cur=cursor,
    )

    assert json.loads(_stored_run(cursor)["data_gaps"]) == gaps
    update, condition = cursor.execute.call_args.args[0].split("WHERE", 1)
    assert "data_gaps=EXCLUDED.data_gaps" in update
    assert "data_gaps" not in condition


@patch("librae.db.timescale_writer.require_current_schema")
def test_a_run_without_data_gaps_stores_null(_mock_schema) -> None:
    cursor = MagicMock(rowcount=1)

    write_run_metadata(
        "run-1",
        "strategy",
        ["BTCUSDT"],
        "H1",
        "backtest",
        data_source="test",
        primary_subscriptions=(_subscription(),),
        cur=cursor,
    )

    assert _stored_run(cursor)["data_gaps"] is None


@patch("librae.db.timescale_writer.require_current_schema")
def test_a_run_without_a_code_revision_is_stored_unversioned(_mock_schema) -> None:
    cursor = MagicMock(rowcount=1)
    settings = version_settings(_test_cfg())

    write_run_metadata(
        "run-1",
        "strategy",
        ["BTCUSDT"],
        "H1",
        "backtest",
        data_source="test",
        primary_subscriptions=(_subscription(),),
        version_settings=settings,
        cur=cursor,
    )

    stored = _stored_run(cursor)
    assert stored["strategy_version"] is None
    assert stored["code_revision"] is None
    assert json.loads(stored["version_settings"]) == settings


def test_a_code_revision_without_settings_is_refused() -> None:
    with pytest.raises(ValueError, match="version_settings"):
        write_run_metadata(
            "run-1",
            "strategy",
            ["BTCUSDT"],
            "H1",
            "backtest",
            data_source="test",
            primary_subscriptions=(_subscription(),),
            code_revision="image-a",
            cur=MagicMock(),
        )


@patch("librae.db.timescale_writer.require_current_schema")
def test_run_metadata_keeps_a_runs_mode(_mock_schema) -> None:
    """A backtest save that took over a sim or live run would then clear the
    rows its engine recorded."""
    cursor = MagicMock(rowcount=1)

    write_run_metadata(
        "run-1",
        "strategy",
        ["BTCUSDT"],
        "H1",
        "backtest",
        data_source="test",
        primary_subscriptions=(_subscription(),),
        cur=cursor,
    )

    sql = cursor.execute.call_args.args[0]
    assert "backtest_runs.mode IS NOT DISTINCT FROM EXCLUDED.mode" in sql.split("WHERE", 1)[1]
    assert "mode=EXCLUDED.mode" not in sql


@patch("librae.db.timescale_writer.require_current_schema")
def test_live_run_metadata_persists_sanitized_execution_identity(_mock_schema) -> None:
    cursor = MagicMock(rowcount=1)
    identity = {
        "broker": "ibkr",
        "environment": "paper",
        "endpoint": "gateway:7497",
        "account_fingerprint": "a" * 24,
    }

    write_run_metadata(
        "live-run",
        "strategy",
        ["MU"],
        "H1",
        "live",
        data_source="test",
        primary_subscriptions=(
            MarketDataSubscription(
                symbol="MU",
                timeframe="H1",
                calendar_id="XNYS",
                session_mode="extended",
                data_source="test",
                instrument_type="spot",
            ),
        ),
        execution_identity=identity,
        cur=cursor,
    )

    assert json.loads(cursor.execute.call_args.args[1][19]) == identity


def test_live_run_metadata_requires_execution_identity() -> None:
    with pytest.raises(ValueError, match="requires an execution_identity"):
        write_run_metadata(
            "live-run",
            "strategy",
            ["MU"],
            "H1",
            "live",
            data_source="test",
            primary_subscriptions=(
                MarketDataSubscription(
                    symbol="MU",
                    timeframe="H1",
                    calendar_id="XNYS",
                    session_mode="extended",
                    data_source="test",
                    instrument_type="spot",
                ),
            ),
            cur=MagicMock(),
        )


def test_new_run_metadata_rejects_legacy_empty_subscription_sentinel() -> None:
    with pytest.raises(ValueError, match="primary_subscriptions is required"):
        write_run_metadata(
            "new-run",
            "strategy",
            ["BTCUSDT"],
            "H1",
            "backtest",
            data_source="test",
            primary_subscriptions=(),
            cur=MagicMock(),
        )


class TestBacktestCacheKeyClaim:
    def test_missing_cache_key_disables_deduplication(self) -> None:
        cursor = MagicMock()

        assert (
            _claim_backtest_cache_key(
                cursor,
                None,
                "new-run",
                replace_existing=False,
                store_bars=False,
            )
            is True
        )
        cursor.execute.assert_not_called()

    def test_duplicate_run_is_skipped_after_transaction_lock(self) -> None:
        cursor = MagicMock()
        cursor.fetchone.return_value = ("canonical-run",)

        claimed = _claim_backtest_cache_key(
            cursor,
            "same-config",
            "racing-run",
            replace_existing=False,
            store_bars=False,
        )

        assert claimed is False
        assert "pg_advisory_xact_lock" in cursor.execute.call_args_list[0].args[0]
        assert cursor.execute.call_args_list[0].args[1] == ("same-config",)
        assert all(
            "DELETE FROM backtest_runs" not in call.args[0]
            for call in cursor.execute.call_args_list
        )

    def test_force_recompute_replaces_canonical_run_under_lock(self) -> None:
        cursor = MagicMock()
        cursor.fetchone.return_value = ("canonical-run",)

        claimed = _claim_backtest_cache_key(
            cursor,
            "same-config",
            "forced-run",
            replace_existing=True,
            store_bars=True,
        )

        assert claimed is True
        deletes = [call.args for call in cursor.execute.call_args_list if "DELETE" in call.args[0]]
        # signal_events and position_events have no foreign key to cascade
        # through, so they are deleted first or left orphaned.
        assert deletes == [
            ("DELETE FROM signal_events WHERE run_id = %s", ("canonical-run",)),
            ("DELETE FROM position_events WHERE run_id = %s", ("canonical-run",)),
            ("DELETE FROM backtest_runs WHERE run_id = %s", ("canonical-run",)),
        ]

    def test_same_run_id_remains_idempotent(self) -> None:
        cursor = MagicMock()
        cursor.fetchone.return_value = ("same-run",)

        assert (
            _claim_backtest_cache_key(
                cursor,
                "same-config",
                "same-run",
                replace_existing=False,
                store_bars=True,
            )
            is True
        )

    @pytest.mark.parametrize("canonical_has_bars", [True, False])
    def test_a_duplicate_asking_for_bars_needs_a_canonical_run_that_keeps_them(
        self, canonical_has_bars
    ) -> None:
        """Skipping silently would leave the caller without the bars it asked
        for, and its charts empty."""
        cursor = MagicMock()
        cursor.fetchone.side_effect = [("canonical-run",), (canonical_has_bars,)]

        def claim():
            return _claim_backtest_cache_key(
                cursor, "same-config", "racing-run", replace_existing=False, store_bars=True
            )

        if canonical_has_bars:
            assert claim() is False
        else:
            with pytest.raises(ValueError, match=r"'canonical-run'.*keeps no bars"):
                claim()
        assert cursor.execute.call_args.args == (
            "SELECT EXISTS (SELECT 1 FROM run_bars WHERE run_id = %s)",
            ("canonical-run",),
        )

    @patch("librae.db.timescale_writer.write_run_metadata")
    @patch("librae.db.timescale_writer._claim_backtest_cache_key", return_value=False)
    @patch("librae.db.timescale_writer.get_conn")
    def test_losing_backtest_writer_exits_without_partial_rows(
        self,
        mock_conn_ctx,
        mock_claim,
        mock_write_metadata,
    ) -> None:
        connection = MagicMock()
        connection.__enter__ = MagicMock(return_value=connection)
        connection.__exit__ = MagicMock(return_value=False)
        mock_conn_ctx.return_value = connection
        output = MagicMock()
        output.run_metadata.run_id = "racing-run"
        output.run_metadata.mode = "backtest"

        counts = save_backtest_output(
            output,
            config_hash="same-config",
            backtest_revision="revision-a",
        )

        assert counts == {"backtest_runs": 0}
        cache_key = build_backtest_cache_key("same-config", "revision-a")
        mock_claim.assert_called_once_with(
            connection.cursor.return_value,
            cache_key,
            "racing-run",
            replace_existing=False,
            store_bars=False,
        )
        mock_write_metadata.assert_not_called()


def test_strategy_performance_sql_matches_account_metric_values() -> None:
    cursor = MagicMock()
    metrics = StrategyMetrics(total_return=0.1)

    write_strategy_performance(
        "run-1",
        "account-a",
        "USD",
        100.0,
        110.0,
        10.0,
        metrics,
        cur=cursor,
    )

    sql, values = cursor.execute.call_args.args
    assert sql.count("%s") == len(values) == 29
    assert values[:6] == ("run-1", "account-a", "USD", 100.0, 110.0, 10.0)


@pytest.mark.parametrize(
    ("if_absent", "conflict"), [(False, "DO UPDATE SET"), (True, "DO NOTHING")]
)
def test_strategy_performance_baseline_never_replaces_a_stored_row(
    if_absent: bool, conflict: str
) -> None:
    cursor = MagicMock()

    write_strategy_performance(
        "run-1",
        "account-a",
        "USD",
        100.0,
        100.0,
        0.0,
        StrategyMetrics(total_return=0.0),
        if_absent=if_absent,
        cur=cursor,
    )

    sql, values = cursor.execute.call_args.args
    assert f"ON CONFLICT (run_id, account_id) {conflict}" in sql
    assert sql.count("%s") == len(values) == 29


class TestWriteEquityCurvePoint:
    """write_equity_curve_point single-row upsert."""

    @patch("librae.db.timescale_writer.get_conn")
    def test_on_conflict_updates_every_inserted_column(self, mock_conn_ctx):
        """Every mutable engine-owned equity field is updated on conflict."""
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn.cursor.return_value = mock_cur
        mock_conn_ctx.return_value = mock_conn

        write_equity_curve_point(
            ts=datetime(2024, 6, 1, tzinfo=UTC),
            run_id="test-run-001",
            account_id="default",
            currency="USD",
            equity=105_000.0,
            drawdown=-0.02,
            period_return=0.01,
            strategy_name="test_strat",
        )

        sql = mock_cur.execute.call_args[0][0]
        assert "ON CONFLICT" in sql
        for col in (
            "currency",
            "equity",
            "drawdown",
            "period_return",
            "gross_exposure",
            "net_exposure",
            "concentration",
            "turnover",
            "exposed",
            "strategy_name",
        ):
            assert f"{col}=EXCLUDED.{col}" in sql


@patch("librae.db.timescale_writer.get_conn")
def test_write_trade_event_sql_matches_persisted_cost_fields(mock_conn_ctx) -> None:
    mock_conn = MagicMock()
    mock_cur = MagicMock()
    mock_conn.__enter__ = MagicMock(return_value=mock_conn)
    mock_conn.__exit__ = MagicMock(return_value=False)
    mock_conn.cursor.return_value = mock_cur
    mock_conn_ctx.return_value = mock_conn

    write_trade_event(
        event_id="event-1",
        run_id="run-1",
        account_id="alpha",
        currency="USD",
        strategy_name="test",
        mode="backtest",
        timeframe="H1",
        ts=datetime(2024, 6, 1, tzinfo=UTC),
        symbol="TEST",
        side="long",
        event_type="close",
        fill_quantity=1.0,
        price=110.0,
        entry_price=100.0,
        remaining_quantity=0.0,
        notional=110.0,
        commission=0.2,
        entry_commission=0.1,
        contract="TX202701",
    )

    sql, values = mock_cur.execute.call_args.args
    assert sql.count("%s") == len(values) == 33
    assert "entry_commission, entry_slippage, entry_tax" in sql
    assert values[19:22] == (0.1, None, None)
    assert "cash_flow, contract)" in sql
    assert values[-1] == "TX202701"


def test_write_run_bars_requires_real_volume() -> None:
    frame = pd.DataFrame(
        {
            "open": [100.0],
            "high": [101.0],
            "low": [99.0],
            "close": [100.0],
        },
        index=pd.DatetimeIndex([datetime(2024, 6, 1, tzinfo=UTC)], name="ts"),
    )

    with pytest.raises(ValueError, match="volume"):
        write_run_bars("run-1", _subscription(), frame)


def test_write_run_bars_rejects_partial_scalar_identity() -> None:
    frame = pd.DataFrame(
        {
            "open": [100.0],
            "high": [101.0],
            "low": [99.0],
            "close": [100.0],
            "volume": [10.0],
        },
        index=pd.DatetimeIndex([datetime(2024, 6, 1, tzinfo=UTC)], name="ts"),
    )

    with pytest.raises(TypeError, match="MarketDataSubscription"):
        write_run_bars("run-1", "BTCUSDT", frame)  # type: ignore[arg-type]


def _one_bar(
    ts: datetime = datetime(2024, 6, 3, 13, tzinfo=UTC), **clocks: datetime
) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "open": [100.0],
            "high": [101.0],
            "low": [99.0],
            "close": [100.0],
            "volume": [10.0],
            **{name: [value] for name, value in clocks.items()},
        },
        index=pd.DatetimeIndex([ts], name="ts"),
    )


@patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
@patch("librae.db.timescale_writer.get_conn")
def test_write_run_bars_keys_rows_by_run_and_keeps_the_first_receipt(
    mock_conn_ctx, mock_exec_values
) -> None:
    """A version already stored is left alone: overwriting it would let a
    replayed delivery move when the run received that bar. The values are part
    of the version: a source can revise a closed bar without moving its
    available_at, and a restarted run then reads the revised values."""
    mock_exec_values.return_value = [(1,)]
    mock_conn = MagicMock()
    mock_conn.__enter__.return_value = mock_conn
    mock_conn_ctx.return_value = mock_conn
    subscription = _subscription(
        symbol="AAPL",
        calendar_id="XNYS",
        session_mode="regular",
        data_source="ibkr",
    )
    available_at = datetime(2024, 6, 3, 15, tzinfo=UTC)
    observed_at = datetime(2024, 6, 3, 15, 0, 4, tzinfo=UTC)

    inserted = write_run_bars(
        "run-1",
        subscription,
        _one_bar(
            datetime(2024, 6, 3, 13, 30, tzinfo=UTC),
            available_at=available_at,
            observed_at=observed_at,
        ),
    )

    sql = mock_exec_values.call_args[0][1]
    row = mock_exec_values.call_args[0][2][0]
    assert (
        "ON CONFLICT (run_id, symbol, ts, available_at, open, high, low, close, volume)"
        in " ".join(sql.split())
    )
    assert "DO NOTHING" in sql
    assert "DO UPDATE" not in sql
    assert mock_exec_values.call_args.kwargs["fetch"] is True
    assert inserted == 1
    assert row[1] == "run-1"
    assert row[2:8] == tuple(subscription.to_dict().values())
    assert row[8:10] == (available_at, observed_at)


@patch("librae.db.timescale_writer.psycopg2.extras.execute_values", return_value=[])
@patch("librae.db.timescale_writer.get_conn")
def test_write_run_bars_without_a_receipt_time_stores_none(mock_conn_ctx, mock_exec_values):
    """A backtest replays its inputs; it observed nothing, so no time is invented."""
    mock_conn_ctx.return_value.__enter__.return_value = MagicMock()

    write_run_bars("run-1", _subscription(), _one_bar())

    row = mock_exec_values.call_args[0][2][0]
    assert row[9] is None
    assert row[8] == datetime(2024, 6, 3, 14, tzinfo=UTC)  # derived bar close


def test_write_run_bars_on_a_callers_cursor_opens_no_connection() -> None:
    cursor = MagicMock()
    with (
        patch("librae.db.timescale_writer.get_conn") as get_conn,
        patch("librae.db.timescale_writer.psycopg2.extras.execute_values", return_value=[]) as ev,
    ):
        write_run_bars("run-1", _subscription(), _one_bar(), cur=cursor)

    get_conn.assert_not_called()
    assert ev.call_args[0][0] is cursor


def test_write_run_bars_refuses_a_naive_receipt_time() -> None:
    with pytest.raises(ValueError, match="Timezone-naive"):
        write_run_bars("run-1", _subscription(), _one_bar(observed_at=datetime(2024, 6, 3, 15)))


class TestWriteSignalEvent:
    """write_signal_event single-row upsert."""

    @patch("librae.db.timescale_writer.get_conn")
    def test_inserts_row(self, mock_conn_ctx):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn.cursor.return_value = mock_cur
        mock_conn_ctx.return_value = mock_conn

        ts = datetime(2024, 6, 1, 12, 0, tzinfo=UTC)
        write_signal_event(
            ts=ts,
            run_id="test-run-001",
            strategy_name="test_strat",
            symbol="BTCUSDT",
            mode="sim",
            timeframe="H1",
            signal_value=1.0,
            price=50000.0,
        )

        mock_cur.execute.assert_called_once()
        sql = mock_cur.execute.call_args[0][0]
        assert "signal_events" in sql
        assert "ON CONFLICT" in sql
        assert "DO NOTHING" in sql
        # Regression test: run_id must be part of the dedup key, or two
        # different runs' signals for the same (ts, strategy, symbol, ...)
        # would collide and silently drop one run's row.
        assert (
            "ON CONFLICT (ts, run_id, strategy_name, symbol, mode, timeframe, signal_type)" in sql
        )

    @patch("librae.db.timescale_writer.get_conn")
    def test_accepts_cursor(self, mock_conn_ctx):
        """When cur is provided, uses it directly without opening connection."""
        mock_cur = MagicMock()
        ts = datetime(2024, 6, 1, tzinfo=UTC)

        write_signal_event(
            ts=ts,
            run_id="test-run-001",
            strategy_name="s",
            symbol="S",
            mode="sim",
            timeframe="H1",
            signal_value=1.0,
            cur=mock_cur,
        )

        mock_cur.execute.assert_called_once()
        mock_conn_ctx.assert_not_called()


@patch("librae.db.timescale_writer.write_strategy_performance")
@patch("librae.db.timescale_writer.write_run_metadata")
@patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
@patch("librae.db.timescale_writer.get_conn")
def test_a_backtest_stores_the_configs_description(
    mock_conn_ctx, _exec_values, write_run, _performance
) -> None:
    from librae import Backtest, Context, OrderIntent, Strategy

    class Hold(Strategy):
        def on_bar(self, ctx: Context) -> list[OrderIntent]:
            return []

    config = _test_cfg(description="Holds nothing.")
    timestamps = pd.date_range("2024-01-01", periods=4, freq="1h", tz="UTC")
    frame = pd.DataFrame(
        {
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 1_000.0,
            "entry_signal": [1.0, 0.0, 0.0, 0.0],
        },
        index=pd.MultiIndex.from_arrays(
            [["BTCUSDT"] * 4, timestamps], names=["symbol", "datetime"]
        ),
    )
    backtest = Backtest(frame, Hold(), config=config)
    backtest.run()
    connection = MagicMock()
    connection.__enter__ = MagicMock(return_value=connection)
    connection.__exit__ = MagicMock(return_value=False)
    mock_conn_ctx.return_value = connection

    save_strategy_results(backtest.build_output(), frame, config)

    assert write_run.call_args.kwargs["description"] == "Holds nothing."
    assert write_run.call_args.kwargs["display_timeframe"] is None
    save_strategy_results(
        backtest.build_output(), frame, _test_cfg(description="x", display_timeframe="4h")
    )
    assert write_run.call_args.kwargs["display_timeframe"] == "H4"


@pytest.mark.parametrize("backtest_revision", ["image-a", None])
@patch("librae.db.timescale_writer.write_strategy_performance")
@patch("librae.db.timescale_writer.write_run_metadata")
@patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
@patch("librae.db.timescale_writer.get_conn")
def test_a_backtest_is_versioned_by_its_backtest_revision(
    mock_conn_ctx, _exec_values, write_run, _performance, backtest_revision
) -> None:
    from librae import Backtest, Context, OrderIntent, Strategy

    class Hold(Strategy):
        def on_bar(self, ctx: Context) -> list[OrderIntent]:
            return []

    config = _test_cfg()
    timestamps = pd.date_range("2024-01-01", periods=4, freq="1h", tz="UTC")
    frame = pd.DataFrame(
        {
            "open": 100.0,
            "high": 101.0,
            "low": 99.0,
            "close": 100.5,
            "volume": 1_000.0,
            "entry_signal": [1.0, 0.0, 0.0, 0.0],
        },
        index=pd.MultiIndex.from_arrays(
            [["BTCUSDT"] * 4, timestamps], names=["symbol", "datetime"]
        ),
    )
    backtest = Backtest(frame, Hold(), config=config)
    backtest.run()
    connection = MagicMock()
    connection.__enter__ = MagicMock(return_value=connection)
    connection.__exit__ = MagicMock(return_value=False)
    connection.cursor.return_value.fetchone.return_value = None
    mock_conn_ctx.return_value = connection

    save_strategy_results(
        backtest.build_output(), frame, config, backtest_revision=backtest_revision
    )

    assert write_run.call_args.kwargs["version_settings"] == version_settings(config)
    assert write_run.call_args.kwargs["code_revision"] == backtest_revision


@patch("librae.db.timescale_writer.write_strategy_performance")
@patch("librae.db.timescale_writer.write_run_metadata")
@patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
@patch("librae.db.timescale_writer.get_conn")
def test_a_backtest_stores_the_data_gaps_it_is_given(
    mock_conn_ctx, _exec_values, write_run, _performance
) -> None:
    from librae import Backtest, Context, OrderIntent, Strategy

    class Hold(Strategy):
        def on_bar(self, ctx: Context) -> list[OrderIntent]:
            return []

    config = _test_cfg()
    timestamps = pd.date_range("2024-01-01", periods=4, freq="1h", tz="UTC")
    frame = pd.DataFrame(
        {"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5, "volume": 1_000.0},
        index=pd.MultiIndex.from_arrays(
            [["BTCUSDT"] * 4, timestamps], names=["symbol", "datetime"]
        ),
    )
    backtest = Backtest(frame, Hold(), config=config)
    backtest.run()
    connection = MagicMock()
    connection.__enter__ = MagicMock(return_value=connection)
    connection.__exit__ = MagicMock(return_value=False)
    mock_conn_ctx.return_value = connection
    gaps = [{"symbol": "BTCUSDT", "date": "2024-01-02"}]

    save_strategy_results(backtest.build_output(), frame, config, data_gaps=gaps)

    assert write_run.call_args.kwargs["data_gaps"] == gaps


class TestPersistBacktest:
    """save_strategy_results extracts signals and writes to DB."""

    def _make_featured_df(self, n: int = 20) -> tuple[pd.DataFrame, str]:
        """Create a MultiIndex DataFrame mimicking strategy output."""
        symbol = "BTCUSDT"
        idx = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
        mi = pd.MultiIndex.from_arrays(
            [[symbol] * n, idx],
            names=["symbol", "datetime"],
        )
        df = pd.DataFrame(
            {
                "open": range(n),
                "high": [x + 1 for x in range(n)],
                "low": [max(0, x - 1) for x in range(n)],
                "close": [x + 0.5 for x in range(n)],
                "volume": [100.0] * n,
                "entry_signal": [i % 5 == 0 for i in range(n)],
            },
            index=mi,
        )
        return df, symbol

    @patch("librae.db.timescale_writer.save_backtest_output", return_value={"backtest_runs": 1})
    def test_extracts_signals_and_calls_writer(self, mock_write_bt):
        df, _symbol = self._make_featured_df()
        mock_output = MagicMock()
        config = _test_cfg()
        mock_output.run_metadata.primary_subscriptions = _config_subscriptions(config)

        counts = save_strategy_results(
            mock_output,
            df,
            config,
            backtest_revision="revision-a",
        )

        mock_write_bt.assert_called_once()
        call_kwargs = mock_write_bt.call_args
        signal_series = call_kwargs.kwargs["signal_series_by_symbol"]["BTCUSDT"]
        assert signal_series is not None
        # entry_signal is True every 5th bar → 4 signals (indices 0,5,10,15)
        assert len(signal_series) == 4
        assert all(v == 1.0 for v in signal_series.values.tolist())
        assert call_kwargs.kwargs["execution_policy"] == {
            "max_bar_volume_participation_rate": None,
            "adv_lookback_sessions": None,
            "max_adv_participation_rate": None,
            "max_rebalance_delay_bars": 0,
            "rebalance_residual_policy": "discard",
            "live_order_timeout_seconds": None,
            "warmup_periods": 720,
        }
        assert call_kwargs.kwargs["replace_existing"] is False
        assert call_kwargs.kwargs["backtest_revision"] == "revision-a"

        assert counts == {"backtest_runs": 1}

    @patch("librae.db.timescale_writer.save_backtest_output", return_value={})
    def test_force_recompute_replaces_existing_hash(self, mock_write_bt):
        df, _symbol = self._make_featured_df()
        config = _test_cfg()
        output = MagicMock()
        output.run_metadata.primary_subscriptions = _config_subscriptions(config)

        save_strategy_results(
            output,
            df,
            config,
            replace_existing=True,
            backtest_revision="revision-a",
        )

        assert mock_write_bt.call_args.kwargs["replace_existing"] is True

    def test_force_recompute_requires_revision(self):
        df, _symbol = self._make_featured_df()
        config = _test_cfg()
        output = MagicMock()
        output.run_metadata.mode = "backtest"
        output.run_metadata.primary_subscriptions = _config_subscriptions(config)

        with pytest.raises(ValueError, match="requires backtest_revision"):
            save_strategy_results(
                output,
                df,
                config,
                replace_existing=True,
            )

    @patch("librae.db.timescale_writer.save_backtest_output", return_value={})
    def test_excludes_nan_and_zero_signals(self, mock_write_bt):
        """NaN and 0 values are excluded from signal_series."""
        symbol = "BTCUSDT"
        n = 10
        idx = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
        mi = pd.MultiIndex.from_arrays([[symbol] * n, idx], names=["symbol", "datetime"])
        signals = [1.0, 0.0, float("nan"), -1.0, 0.0, 1.0, float("nan"), 0.0, -0.5, 1.0]
        df = pd.DataFrame(
            {
                "open": range(n),
                "high": range(n),
                "low": range(n),
                "close": range(n),
                "volume": [100] * n,
                "entry_signal": signals,
            },
            index=mi,
        )

        config = _test_cfg()
        output = MagicMock()
        output.run_metadata.primary_subscriptions = _config_subscriptions(config)
        save_strategy_results(output, df, config)

        signal_series = mock_write_bt.call_args.kwargs["signal_series_by_symbol"]["BTCUSDT"]
        # Should keep: 1.0, -1.0, 1.0, -0.5, 1.0 (5 values, excluding NaN and 0)
        assert len(signal_series) == 5
        assert 0.0 not in signal_series.values

    @patch("librae.db.timescale_writer.save_backtest_output", return_value={})
    def test_a_frame_without_entry_signal_records_no_signals(self, mock_write_bt):
        """A strategy that trades from a target column still saves its run and bars."""
        df, symbol = self._make_featured_df(n=4)
        df = df.drop(columns="entry_signal").assign(target=1.0)
        config = _test_cfg()
        output = MagicMock()
        output.run_metadata.primary_subscriptions = _config_subscriptions(config)

        save_strategy_results(output, df, config, store_bars=True)

        kwargs = mock_write_bt.call_args.kwargs
        assert kwargs["signal_series_by_symbol"][symbol].empty
        assert len(kwargs["bars_by_symbol"][symbol]) == 4

    @patch("librae.db.timescale_writer.save_backtest_output", return_value={})
    def test_stored_bars_cover_every_configured_symbol(self, mock_write_bt):
        timestamps = pd.date_range("2024-01-01", periods=3, freq="1h", tz="UTC")
        index = pd.MultiIndex.from_product(
            [["AAA", "BBB"], timestamps],
            names=["symbol", "datetime"],
        )
        df = pd.DataFrame(
            {
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": 1_000.0,
                "entry_signal": [1.0, 0.0, 0.0, 0.0, -1.0, 0.0],
            },
            index=index,
        )

        config = _test_cfg(
            symbols=["AAA", "BBB"],
            instrument_overrides={
                symbol: {
                    "instrument_type": "spot",
                    "currency": "USDT",
                    "data_adapter": "crypto",
                    "calendar_id": "24/7",
                }
                for symbol in ("AAA", "BBB")
            },
            symbol_cost_overrides={symbol: {"multiplier": 1.0} for symbol in ("AAA", "BBB")},
        )
        output = MagicMock()
        output.run_metadata.primary_subscriptions = _config_subscriptions(config)

        save_strategy_results(output, df, config, store_bars=True)

        bars = mock_write_bt.call_args.kwargs["bars_by_symbol"]
        assert set(bars) == {"AAA", "BBB"}
        # Bars only: a feature or signal column is not a bar the run saw.
        assert list(bars["BBB"].columns) == ["open", "high", "low", "close", "volume"]
        assert bars["BBB"].index.name == "ts"
        assert len(bars["BBB"]) == 3
        assert "BBB" in mock_write_bt.call_args.kwargs["signal_series_by_symbol"]

    @patch("librae.db.timescale_writer.save_backtest_output", return_value={})
    def test_input_bars_are_not_copied_by_default(self, mock_write_bt):
        """The run's metadata names the exact series and range it used;
        copying the inputs is for a chart and must be asked for."""
        df, _symbol = self._make_featured_df()
        config = _test_cfg()
        output = MagicMock()
        output.run_metadata.primary_subscriptions = _config_subscriptions(config)

        save_strategy_results(output, df, config)

        assert mock_write_bt.call_args.kwargs["bars_by_symbol"] is None

    @patch("librae.db.timescale_writer.save_backtest_output", return_value={})
    def test_persists_per_instrument_data_source_identity(
        self,
        mock_write_bt,
    ) -> None:
        df, symbol = self._make_featured_df(n=3)
        config = _test_cfg(
            data_source="multi",
            instrument_overrides={
                symbol: {
                    "data_source": "ibkr",
                    "data_adapter": "ibkr",
                    "instrument_type": "spot",
                    "venue_symbol": "BTC/USDT",
                    "security_type": "STK",
                }
            },
        )

        output = MagicMock()
        output.run_metadata.primary_subscriptions = _config_subscriptions(config)

        save_strategy_results(output, df, config)

        assert mock_write_bt.call_args.kwargs["data_source_by_symbol"] == {symbol: "ibkr"}


class TestSaveSignalResults:
    """save_signal_results writes signals independently of backtest."""

    @patch("librae.db.timescale_writer.write_run_metadata")
    @patch("librae.db.timescale_writer._claim_backtest_cache_key", return_value=False)
    @patch("librae.db.timescale_writer.write_run_bars")
    @patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
    @patch("librae.db.timescale_writer.get_conn")
    def test_losing_config_hash_writer_exits_without_partial_rows(
        self,
        mock_conn_ctx,
        mock_exec_values,
        mock_run_bars,
        mock_claim,
        mock_write_metadata,
    ) -> None:
        connection = MagicMock()
        connection.__enter__ = MagicMock(return_value=connection)
        connection.__exit__ = MagicMock(return_value=False)
        mock_conn_ctx.return_value = connection
        index = pd.date_range("2024-01-01", periods=1, freq="1h", tz="UTC")
        df = pd.DataFrame(
            {
                "open": [100.0],
                "high": [101.0],
                "low": [99.0],
                "close": [100.0],
                "volume": [10.0],
                "entry_signal": [1.0],
            },
            index=index,
        )
        config = _test_cfg()

        counts = save_signal_results(
            df,
            "BTCUSDT",
            "H1",
            "test_strategy",
            "binance_spot",
            run_id="racing-run",
            config=config,
            backtest_revision="revision-a",
            store_bars=True,
        )

        assert counts == {"backtest_runs": 0}
        cache_key = build_backtest_cache_key(config.config_hash, "revision-a")
        mock_claim.assert_called_once_with(
            connection.cursor.return_value,
            cache_key,
            "racing-run",
            replace_existing=False,
            store_bars=True,
        )
        mock_write_metadata.assert_not_called()
        mock_exec_values.assert_not_called()
        mock_run_bars.assert_not_called()

    @patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
    @patch("librae.db.timescale_writer.get_conn")
    def test_writes_signal_events_without_backtest(self, mock_conn_ctx, mock_exec_values):
        """Can write signals without BacktestOutput."""
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn.cursor.return_value = mock_cur
        mock_conn_ctx.return_value = mock_conn

        n = 20
        idx = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
        df = pd.DataFrame(
            {
                "open": range(n),
                "high": range(n),
                "low": range(n),
                "close": range(n),
                "volume": [100] * n,
                "entry_signal": [1.0 if i % 5 == 0 else 0.0 for i in range(n)],
            },
            index=idx,
        )

        counts = save_signal_results(
            df,
            "BTCUSDT",
            "H1",
            "test_strategy",
            "binance_spot",
            primary_subscription=_subscription(data_source="binance_spot"),
        )

        assert counts == {"signal_events": 4}  # indices 0,5,10,15
        # Verify DELETE was called
        assert mock_cur.execute.call_count >= 1
        # Verify batch INSERT was called
        mock_exec_values.assert_called_once()

    @pytest.mark.parametrize(
        ("description", "with_config"),
        [("Fades the open.", True), (None, True), (None, False)],
    )
    @patch("librae.db.timescale_writer.write_run_metadata")
    @patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
    @patch("librae.db.timescale_writer.get_conn")
    def test_run_metadata_takes_the_configs_description(
        self, mock_conn_ctx, _exec_values, write_run, description, with_config
    ) -> None:
        mock_conn = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn_ctx.return_value = mock_conn
        idx = pd.date_range("2024-01-01", periods=3, freq="1h", tz="UTC")
        df = pd.DataFrame(
            {
                "open": 1.0,
                "high": 1.0,
                "low": 1.0,
                "close": 1.0,
                "volume": 100.0,
                "entry_signal": [1.0, 0.0, 1.0],
            },
            index=idx,
        )

        save_signal_results(
            df,
            "BTCUSDT",
            "H1",
            "test_strategy",
            "binance_spot",
            run_id="run-A",
            config=_test_cfg(description=description) if with_config else None,
            primary_subscription=(
                None if with_config else _subscription(data_source="binance_spot")
            ),
        )

        assert write_run.call_args.kwargs["description"] == description

    @pytest.mark.parametrize("with_config", [True, False])
    @patch("librae.db.timescale_writer.write_run_metadata")
    @patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
    @patch("librae.db.timescale_writer.get_conn")
    def test_a_signal_run_is_versioned_only_with_its_config(
        self, mock_conn_ctx, _exec_values, write_run, with_config
    ) -> None:
        mock_conn = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn.cursor.return_value.fetchone.return_value = None
        mock_conn_ctx.return_value = mock_conn
        idx = pd.date_range("2024-01-01", periods=3, freq="1h", tz="UTC")
        df = pd.DataFrame(
            {
                "open": 1.0,
                "high": 1.0,
                "low": 1.0,
                "close": 1.0,
                "volume": 100.0,
                "entry_signal": [1.0, 0.0, 1.0],
            },
            index=idx,
        )
        config = _test_cfg(data_source="binance_spot")

        save_signal_results(
            df,
            "BTCUSDT",
            "H1",
            "test_strategy",
            "binance_spot",
            run_id="run-A",
            config=config if with_config else None,
            primary_subscription=(
                None if with_config else _subscription(data_source="binance_spot")
            ),
            # Without a config there is no cache key for a revision to join.
            backtest_revision="image-a" if with_config else None,
        )

        kwargs = write_run.call_args.kwargs
        assert kwargs["version_settings"] == (version_settings(config) if with_config else None)
        assert kwargs["code_revision"] == ("image-a" if with_config else None)

    @patch("librae.db.timescale_writer.require_current_schema")
    @patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
    @patch("librae.db.timescale_writer.get_conn")
    def test_delete_scoped_to_own_run_id(self, mock_conn_ctx, mock_exec_values, _mock_schema):
        """Regression test: re-running save_signal_results for the same
        (strategy, symbol, timeframe) over an overlapping date range must
        only clear its own run's prior signal_events rows, not silently
        delete/overwrite a different run's rows for that same window."""
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn.cursor.return_value = mock_cur
        mock_conn_ctx.return_value = mock_conn

        n = 5
        idx = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
        df = pd.DataFrame(
            {
                "open": range(n),
                "high": range(n),
                "low": range(n),
                "close": range(n),
                "volume": [100] * n,
                "entry_signal": [1.0] * n,
            },
            index=idx,
        )

        save_signal_results(
            df,
            "BTCUSDT",
            "H1",
            "test_strategy",
            "binance_spot",
            run_id="run-A",
            primary_subscription=_subscription(data_source="binance_spot"),
        )

        delete_call = next(
            c for c in mock_cur.execute.call_args_list if "DELETE FROM signal_events" in c.args[0]
        )
        sql, params = delete_call.args
        assert "run_id IS NOT DISTINCT FROM" in sql
        assert params[0] == "run-A"

    @patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
    @patch("librae.db.timescale_writer.get_conn")
    def test_handles_multiindex_df(self, mock_conn_ctx, mock_exec_values):
        """Works with MultiIndex (symbol, datetime) DataFrames."""
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn.cursor.return_value = mock_cur
        mock_conn_ctx.return_value = mock_conn

        n = 10
        idx = pd.date_range("2024-01-01", periods=n, freq="1h", tz="UTC")
        mi = pd.MultiIndex.from_arrays(
            [["BTCUSDT"] * n, idx],
            names=["symbol", "datetime"],
        )
        df = pd.DataFrame(
            {
                "open": range(n),
                "high": range(n),
                "low": range(n),
                "close": range(n),
                "volume": [100] * n,
                "entry_signal": [1.0, 0.0, -1.0, 0.0, 1.0, 0.0, 0.0, 1.0, 0.0, -0.5],
            },
            index=mi,
        )

        counts = save_signal_results(
            df,
            "BTCUSDT",
            "H1",
            "test_strategy",
            "binance_spot",
            primary_subscription=_subscription(data_source="binance_spot"),
        )

        # 1.0, -1.0, 1.0, 1.0, -0.5 = 5 non-zero non-NaN
        assert counts["signal_events"] == 5

    def test_storing_bars_without_a_signal_is_refused_before_connecting(self) -> None:
        """The run's range comes from its signals; with none the save wrote
        nothing and returned, leaving a caller who asked for bars without them."""
        idx = pd.date_range("2024-01-01", periods=3, freq="1h", tz="UTC")
        df = pd.DataFrame(
            {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 1.0},
            index=idx,
        ).assign(entry_signal=0.0)

        with (
            patch("librae.db.timescale_writer.get_conn") as get_conn,
            pytest.raises(ValueError, match="needs at least one signal"),
        ):
            save_signal_results(
                df,
                "BTCUSDT",
                "H1",
                "test_strategy",
                "binance_spot",
                run_id="run-1",
                primary_subscription=_subscription(data_source="binance_spot"),
                store_bars=True,
            )
        get_conn.assert_not_called()

    def test_storing_bars_needs_a_run(self) -> None:
        with pytest.raises(ValueError, match="store_bars=True requires run_id"):
            save_signal_results(
                pd.DataFrame(),
                "BTCUSDT",
                "H1",
                "test_strategy",
                "binance_spot",
                primary_subscription=_subscription(data_source="binance_spot"),
                store_bars=True,
            )

    @pytest.mark.parametrize("mode", ["sim", "live"])
    def test_a_run_of_another_mode_is_refused_before_connecting(self, mode) -> None:
        """The save clears the run's rows first; under a sim or live run_id
        those are the rows its engine recorded."""
        with (
            patch("librae.db.timescale_writer.get_conn") as get_conn,
            pytest.raises(ValueError, match="stores backtest runs"),
        ):
            save_signal_results(
                pd.DataFrame(),
                "BTCUSDT",
                "H1",
                "test_strategy",
                "binance_spot",
                run_id="engine-run",
                mode=mode,
                primary_subscription=_subscription(data_source="binance_spot"),
            )
        get_conn.assert_not_called()

    @patch("librae.db.timescale_writer.require_current_schema")
    @patch("librae.db.timescale_writer.write_run_bars", return_value=5)
    @patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
    @patch("librae.db.timescale_writer.get_conn")
    def test_stored_bars_join_the_run_in_its_transaction(
        self, mock_conn_ctx, _exec_values, mock_run_bars, _schema
    ) -> None:
        """run_bars rows need their run row, so they are written on the cursor
        that registered it, after the run's earlier bars are cleared."""
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_conn.__enter__ = MagicMock(return_value=mock_conn)
        mock_conn.__exit__ = MagicMock(return_value=False)
        mock_conn.cursor.return_value = mock_cur
        mock_conn_ctx.return_value = mock_conn
        idx = pd.date_range("2024-01-01", periods=5, freq="1h", tz="UTC")
        df = pd.DataFrame(
            {
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.0,
                "volume": 10.0,
                "entry_signal": 1.0,
            },
            index=idx,
        )
        subscription = _subscription(data_source="binance_spot")

        counts = save_signal_results(
            df,
            "BTCUSDT",
            "H1",
            "test_strategy",
            "binance_spot",
            run_id="run-A",
            primary_subscription=subscription,
            store_bars=True,
        )

        assert counts["run_bars"] == 5
        run_id, written_subscription, bars = mock_run_bars.call_args.args
        assert (run_id, written_subscription) == ("run-A", subscription)
        assert list(bars.columns) == ["open", "high", "low", "close", "volume"]
        assert mock_run_bars.call_args.kwargs["cur"] is mock_cur
        mock_cur.execute.assert_any_call("DELETE FROM run_bars WHERE run_id = %s", ("run-A",))


class TestSaveBacktestOutputBars:
    @staticmethod
    def _output(config: RunConfig) -> MagicMock:
        output = MagicMock()
        output.run_metadata.run_id = "run-1"
        output.run_metadata.mode = "backtest"
        output.run_metadata.timeframe = "H1"
        output.run_metadata.auxiliary_subscriptions = ()
        output.run_metadata.primary_subscriptions = _config_subscriptions(config)
        output.position_events = ()
        output.financing_cash_flows = ()
        output.account.equity_curve = ()
        return output

    @pytest.mark.parametrize("mode", ["sim", "live"])
    def test_a_run_of_another_mode_is_refused_before_connecting(self, mode) -> None:
        output = self._output(_test_cfg())
        output.run_metadata.mode = mode

        with (
            patch("librae.db.timescale_writer.get_conn") as get_conn,
            pytest.raises(ValueError, match="stores backtest runs"),
        ):
            save_backtest_output(output)
        get_conn.assert_not_called()

    @pytest.mark.parametrize(
        "bars_by_symbol",
        [{"ETHUSDT": pd.DataFrame()}, {}],
        ids=["outside the run", "missing a run symbol"],
    )
    def test_bars_must_cover_exactly_the_run_before_connecting(self, bars_by_symbol) -> None:
        """Bars for some symbols only would leave the others' positions
        silently unpriced in every mark."""
        output = self._output(_test_cfg())

        with (
            patch("librae.db.timescale_writer.get_conn") as get_conn,
            pytest.raises(ValueError, match="cover exactly the run symbols"),
        ):
            save_backtest_output(output, bars_by_symbol=bars_by_symbol)

        get_conn.assert_not_called()

    def test_a_symbol_without_bars_is_refused_before_connecting(self) -> None:
        """An empty frame writes nothing, and the run's other bars would let a
        later duplicate asking for bars be skipped as if it had them all."""
        config = _test_cfg()
        output = self._output(config)

        with (
            patch("librae.db.timescale_writer.get_conn") as get_conn,
            pytest.raises(ValueError, match="no bars for"),
        ):
            save_backtest_output(
                output, bars_by_symbol={symbol: pd.DataFrame() for symbol in config.symbols}
            )

        get_conn.assert_not_called()

    @patch("librae.db.timescale_writer.write_strategy_performance")
    @patch("librae.db.timescale_writer.write_run_metadata")
    @patch("librae.db.timescale_writer.write_run_bars", return_value=3)
    @patch("librae.db.timescale_writer.get_conn")
    def test_a_resave_replaces_the_runs_bars_in_one_transaction(
        self, mock_conn_ctx, mock_run_bars, _metadata, _performance
    ) -> None:
        """Re-saving a run replaces its rows: old bars left behind would
        disagree with the new results, and DO NOTHING would keep them."""
        connection = MagicMock()
        connection.__enter__ = MagicMock(return_value=connection)
        connection.__exit__ = MagicMock(return_value=False)
        mock_conn_ctx.return_value = connection
        cursor = connection.cursor.return_value
        config = _test_cfg()
        bars = pd.DataFrame({"open": [1.0]})

        counts = save_backtest_output(self._output(config), bars_by_symbol={"BTCUSDT": bars})

        statements = [call.args[0] for call in cursor.execute.call_args_list]
        assert "DELETE FROM run_bars WHERE run_id = %s" in statements
        assert counts["run_bars"] == 3
        run_id, subscription, written = mock_run_bars.call_args.args
        assert (run_id, subscription) == ("run-1", _config_subscriptions(config)[0])
        assert written is bars
        assert mock_run_bars.call_args.kwargs["cur"] is cursor


class TestSignalInputs:
    """A strategy's ``signal_inputs`` column is stored with each signal it explains."""

    @staticmethod
    def _featured(inputs: list[object]) -> pd.DataFrame:
        timestamps = pd.date_range("2024-01-01", periods=4, freq="1h", tz="UTC")
        frame = pd.DataFrame(
            {
                "open": 100.0,
                "high": 101.0,
                "low": 99.0,
                "close": 100.5,
                "volume": 1_000.0,
                "zscore": [-2.5, 0.1, 2.1, 0.0],
                "entry_signal": [1.0, 0.0, 0.0, 0.0],
                "exit_signal": [0.0, 0.0, -1.0, 0.0],
            },
            index=pd.MultiIndex.from_arrays(
                [["BTCUSDT"] * 4, timestamps], names=["symbol", "datetime"]
            ),
        )
        frame["signal_inputs"] = inputs
        return frame

    @staticmethod
    def _connection() -> MagicMock:
        connection = MagicMock()
        connection.__enter__ = MagicMock(return_value=connection)
        connection.__exit__ = MagicMock(return_value=False)
        return connection

    @staticmethod
    def _stored(execute_values: MagicMock) -> set[tuple[str, str | None]]:
        """(signal_type, inputs) of every signal_events row written."""
        return {
            (row[8], row[9])
            for call in execute_values.call_args_list
            if "INTO signal_events" in call.args[1]
            for row in call.args[2]
        }

    @patch("librae.db.timescale_writer.write_strategy_performance")
    @patch("librae.db.timescale_writer.write_run_metadata")
    @patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
    @patch("librae.db.timescale_writer.get_conn")
    def test_a_backtest_stores_each_signals_inputs(
        self, mock_conn_ctx, mock_exec_values, _metadata, _performance
    ) -> None:
        from librae import Backtest, Context, OrderIntent, Strategy

        class Hold(Strategy):
            def on_bar(self, ctx: Context) -> list[OrderIntent]:
                return []

        config = _test_cfg()
        frame = self._featured([None] * 4)
        frame["signal_inputs"] = frame[["zscore"]].to_dict("records")
        backtest = Backtest(frame, Hold(), config=config)
        backtest.run()
        mock_conn_ctx.return_value = self._connection()

        counts = save_strategy_results(backtest.build_output(), frame, config)

        assert counts["signal_events"] == 2
        assert self._stored(mock_exec_values) == {
            ("entry", '{"zscore": -2.5}'),
            ("exit", '{"zscore": 2.1}'),
        }

    @patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
    @patch("librae.db.timescale_writer.get_conn")
    def test_signal_results_store_nan_as_null_and_a_missing_cell_as_none(
        self, mock_conn_ctx, mock_exec_values
    ) -> None:
        mock_conn_ctx.return_value = self._connection()
        frame = self._featured([{"zscore": float("nan")}, None, float("nan"), None])

        save_signal_results(
            frame,
            "BTCUSDT",
            "H1",
            "test_strategy",
            "binance_spot",
            primary_subscription=_subscription(data_source="binance_spot"),
        )

        assert self._stored(mock_exec_values) == {("entry", '{"zscore": null}'), ("exit", None)}

    @patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
    @patch("librae.db.timescale_writer.get_conn")
    def test_a_frame_without_the_column_stores_null_inputs(
        self, mock_conn_ctx, mock_exec_values
    ) -> None:
        mock_conn_ctx.return_value = self._connection()
        frame = self._featured([None] * 4).drop(columns="signal_inputs")

        save_signal_results(
            frame,
            "BTCUSDT",
            "H1",
            "test_strategy",
            "binance_spot",
            primary_subscription=_subscription(data_source="binance_spot"),
        )

        assert self._stored(mock_exec_values) == {("entry", None), ("exit", None)}

    @patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
    @patch("librae.db.timescale_writer.get_conn")
    def test_only_signal_bars_are_checked(self, mock_conn_ctx, mock_exec_values) -> None:
        """Inputs on a bar without a signal are never stored, so they cannot
        refuse the save."""
        mock_conn_ctx.return_value = self._connection()
        frame = self._featured([{"zscore": -2.5}, {"zscore": float("inf")}, None, None])

        save_signal_results(
            frame,
            "BTCUSDT",
            "H1",
            "test_strategy",
            "binance_spot",
            primary_subscription=_subscription(data_source="binance_spot"),
        )

        assert self._stored(mock_exec_values) == {("entry", '{"zscore": -2.5}'), ("exit", None)}

    @pytest.mark.parametrize(
        ("inputs", "message"),
        [
            ({"zscore": float("inf")}, "only finite numbers"),
            ({"window": [1.0, 2.0]}, "must be a number, string, bool or None"),
        ],
    )
    def test_unstorable_inputs_are_refused_before_connecting(self, inputs, message) -> None:
        config = _test_cfg()
        frame = self._featured([inputs, None, None, None])

        with (
            patch("librae.db.timescale_writer.get_conn") as get_conn,
            pytest.raises(
                ValueError, match=rf"BTCUSDT signal at 2024-01-01 00:00:00\+00:00: .*{message}"
            ),
        ):
            save_strategy_results(TestSaveBacktestOutputBars._output(config), frame, config)
        get_conn.assert_not_called()

    def test_write_signal_event_stores_inputs_as_json(self) -> None:
        cursor = MagicMock()

        write_signal_event(
            ts=datetime(2024, 6, 1, tzinfo=UTC),
            run_id="run-1",
            strategy_name="s",
            symbol="BTCUSDT",
            mode="live",
            timeframe="H1",
            signal_value=1.0,
            price=100.0,
            inputs={"zscore": -2.5, "regime": "calm"},
            cur=cursor,
        )

        sql, values = cursor.execute.call_args.args
        assert "signal_type, inputs" in sql
        assert json.loads(values[-1]) == {"zscore": -2.5, "regime": "calm"}

    def test_write_signal_event_without_inputs_stores_null(self) -> None:
        cursor = MagicMock()

        write_signal_event(
            ts=datetime(2024, 6, 1, tzinfo=UTC),
            run_id="run-1",
            strategy_name="s",
            symbol="BTCUSDT",
            mode="sim",
            timeframe="H1",
            signal_value=1.0,
            cur=cursor,
        )

        assert cursor.execute.call_args.args[1][-1] is None

    def test_write_signal_event_refuses_unstorable_inputs(self) -> None:
        cursor = MagicMock()

        with pytest.raises(ValueError, match=r"BTCUSDT signal at .*only finite numbers"):
            write_signal_event(
                ts=datetime(2024, 6, 1, tzinfo=UTC),
                run_id="run-1",
                strategy_name="s",
                symbol="BTCUSDT",
                mode="sim",
                timeframe="H1",
                signal_value=1.0,
                inputs={"zscore": float("-inf")},
                cur=cursor,
            )
        cursor.execute.assert_not_called()


@patch("librae.db.timescale_writer.get_conn")
def test_update_stopped_at_stamps_only_its_own_run_with_the_database_clock(get_conn) -> None:
    from librae.db.timescale_writer import update_stopped_at

    cursor = get_conn.return_value.__enter__.return_value.cursor.return_value

    update_stopped_at("run-1")

    sql, values = cursor.execute.call_args.args
    assert "SET stopped_at = NOW()" in sql and "WHERE run_id = %s" in sql
    assert values == ("run-1",)


@patch("librae.db.timescale_writer.write_run_metadata")
@patch("librae.db.timescale_writer._claim_backtest_cache_key", return_value=True)
@patch("librae.db.timescale_writer.psycopg2.extras.execute_values")
@patch("librae.db.timescale_writer.get_conn")
def test_save_backtest_output_writes_the_contract_each_fill_traded(
    get_conn, execute_values, _claim, _metadata
) -> None:
    from librae.backtest.schema import (
        AccountPerformance,
        BacktestOutput,
        PositionEventRecord,
        RunMetadata,
    )
    from librae.db.timescale_writer import save_backtest_output

    get_conn.return_value.__enter__.return_value = get_conn.return_value
    ts = datetime(2027, 1, 20, 5, tzinfo=UTC)
    event = PositionEventRecord(
        event_id="tx-20270120t0500-abcdef-e0",
        ts=ts,
        account_id="tw",
        currency="TWD",
        symbol="TX",
        side="long",
        event_type="open",
        fill_quantity=1.0,
        price=23_000.0,
        entry_price=23_000.0,
        remaining_quantity=1.0,
        notional=4_600_000.0,
        contract="TX202702",
    )
    output = BacktestOutput(
        run_metadata=RunMetadata(
            run_id="tx-20270120t0500-abcdef",
            strategy_name="tx",
            symbols=("TX",),
            timeframe="D1",
            data_source="test",
            started_at=ts,
            ended_at=ts,
            run_at=ts,
        ),
        account=AccountPerformance(
            account_id="tw",
            currency="TWD",
            initial_cash=1_000_000.0,
            final_equity=1_000_000.0,
            net_pnl=0.0,
            equity_curve=(),
            metrics=StrategyMetrics(total_return=0.0),
        ),
        position_events=(event,),
        position_snapshots=(),
        allocation_snapshots=(),
    )

    save_backtest_output(output)

    _, sql, rows = next(
        call.args
        for call in execute_values.call_args_list
        if "INSERT INTO position_events" in call.args[1]
    )
    columns = [c.strip() for c in sql[sql.index("(") + 1 : sql.index(")")].split(",")]
    assert dict(zip(columns, rows[0], strict=True))["contract"] == "TX202702"


def test_version_settings_with_nan_are_refused_before_the_database() -> None:
    cursor = MagicMock(rowcount=1)

    with pytest.raises(ValueError, match="JSON compliant"):
        write_run_metadata(
            "run-1",
            "strategy",
            ["BTCUSDT"],
            "H1",
            "backtest",
            data_source="test",
            primary_subscriptions=(_subscription(),),
            version_settings={"params": {"x": float("nan")}},
            cur=cursor,
        )

    cursor.execute.assert_not_called()
