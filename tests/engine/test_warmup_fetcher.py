"""Tests for DB-first warmup fetcher in LiveTrader."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pandas as pd
import pytest
from librae.core.run_config import AccountConfig, ExecutionPolicy, RunConfig
from librae.live.state import MemoryLiveStateStore

from tests.conftest import make_test_cfg
from tests.engine.live_factories import capture_alerts


def _test_cfg(**overrides) -> RunConfig:
    overrides.setdefault(
        "execution",
        ExecutionPolicy(
            max_bar_volume_participation_rate=None,
            warmup_periods=50,
        ),
    )
    return make_test_cfg(**overrides)


def _bars(timestamps: list[datetime], closes: list[float] | None = None) -> pd.DataFrame:
    prices = closes or [float(100 + offset) for offset in range(len(timestamps))]
    return pd.DataFrame(
        {
            "ts": pd.DatetimeIndex(timestamps),
            "open": prices,
            "high": [price + 1.0 for price in prices],
            "low": [price - 1.0 for price in prices],
            "close": prices,
            "volume": [100.0] * len(timestamps),
        }
    )


class TestWarmupFetcher:
    """LiveTrader warmup_fetcher uses get_ohlcv for initial load."""

    def test_warmup_from_db_skips_exchange_api(self):
        """When warmup_fetcher returns data, regular fetcher is not called."""
        from librae.live.engine import LiveTrader

        warmup_df = pd.DataFrame(
            {
                "ts": pd.date_range("2024-01-01", periods=100, freq="1h", tz="UTC"),
                "open": range(1, 101),
                "high": range(1, 101),
                "low": range(1, 101),
                "close": range(1, 101),
                "volume": [100] * 100,
            }
        )
        mock_warmup = MagicMock(return_value=warmup_df)
        mock_fetcher = MagicMock()
        mock_strategy = MagicMock()

        cfg = _test_cfg()
        trader = LiveTrader(
            mock_strategy,
            lambda x: x,
            config=cfg,
            adapter=mock_fetcher,
            warmup_fetcher=mock_warmup,
            on_bar=None,
            on_position_event=None,
            on_ohlcv=None,
            on_heartbeat=None,
            on_signal_outcome=None,
        )

        result = trader._fetch_with_cache("BTCUSDT")

        assert result is not None
        assert len(result) == 50
        mock_warmup.assert_called_once_with("BTCUSDT", trader._timeframe, 51)
        mock_fetcher.assert_not_called()

    def test_warmup_fetcher_none_uses_regular_fetcher(self):
        """When warmup_fetcher is None, uses regular fetcher for warmup."""
        from librae.live.engine import LiveTrader

        mock_strategy = MagicMock()
        warmup_df = pd.DataFrame(
            {
                "ts": pd.date_range("2024-01-01", periods=10, freq="1h", tz="UTC"),
                "open": range(1, 11),
                "high": range(1, 11),
                "low": range(1, 11),
                "close": range(1, 11),
                "volume": [100] * 10,
            }
        )
        mock_fetcher = MagicMock(return_value=warmup_df)
        mock_fetcher.fetch_ohlcv = None

        cfg = _test_cfg(
            execution=ExecutionPolicy(
                max_bar_volume_participation_rate=None,
                warmup_periods=10,
            )
        )
        trader = LiveTrader(
            mock_strategy,
            lambda x: x,
            config=cfg,
            adapter=mock_fetcher,
            warmup_fetcher=None,
            on_bar=None,
            on_position_event=None,
            on_ohlcv=None,
            on_heartbeat=None,
            on_signal_outcome=None,
        )

        result = trader._fetch_with_cache("BTCUSDT")

        mock_fetcher.assert_called_once()
        assert len(result) == 10

    def test_initial_request_allows_one_forming_bar_to_be_removed(self):
        from librae.live.engine import LiveTrader

        frame = _bars([datetime(2025, 1, 1, hour, tzinfo=UTC) for hour in range(6)])
        requests: list[int] = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append(limit)
            # Model an API whose limit includes the current forming bar, which
            # its adapter then removes before returning completed history.
            return frame.iloc[-limit:-1].reset_index(drop=True)

        trader = LiveTrader(
            MagicMock(),
            lambda history: history,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=5,
                )
            ),
            adapter=fetcher,
            clock=lambda: datetime(2025, 1, 1, 6, tzinfo=UTC),
        )

        result = trader._fetch_with_cache("BTCUSDT")

        assert requests == [6]
        assert result is not None
        assert len(result) == 5

    def test_invalid_runtime_ohlcv_is_not_cached(self, caplog):
        from librae.live.engine import LiveTrader

        invalid_df = pd.DataFrame(
            {
                "ts": pd.date_range("2024-01-01", periods=2, freq="1h", tz="UTC"),
                "open": [1.0, 2.0],
                "high": [1.0, 2.0],
                "low": [1.0, 2.0],
                "close": [1.0, float("nan")],
                "volume": [100.0, 100.0],
            }
        )
        mock_fetcher = MagicMock(return_value=invalid_df)
        mock_fetcher.fetch_ohlcv = None
        trader = LiveTrader(
            MagicMock(),
            lambda x: x,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=2,
                )
            ),
            adapter=mock_fetcher,
            warmup_fetcher=None,
            on_bar=None,
            on_position_event=None,
            on_ohlcv=None,
            on_heartbeat=None,
            on_signal_outcome=None,
        )

        assert trader._fetch_with_cache("BTCUSDT") is None
        assert "BTCUSDT" not in trader._ohlcv_cache
        assert "runtime data OHLC prices must be finite" in caplog.text

    def test_partial_warmup_is_retained_when_later_retry_fails(self):
        from librae.live.engine import LiveTrader

        partial = _bars([datetime(2025, 1, 1, hour, tzinfo=UTC) for hour in range(2)])
        warmup_fetcher = MagicMock(side_effect=[partial, RuntimeError("source unavailable")])
        trader = LiveTrader(
            MagicMock(),
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=5,
                )
            ),
            adapter=MagicMock(),
            warmup_fetcher=warmup_fetcher,
        )

        result = trader._fetch_with_cache("BTCUSDT")

        assert result is not None
        assert result["ts"].tolist() == partial["ts"].tolist()
        assert warmup_fetcher.call_args_list[0].args[-1] == 6
        assert warmup_fetcher.call_args_list[1].args[-1] == 12

    def test_regular_session_shortfall_across_weekend_and_holiday_is_backfilled(self):
        from librae.live.engine import LiveTrader

        timestamps = [
            datetime(2024, 12, 27, 20, 30, tzinfo=UTC),
            datetime(2024, 12, 30, 20, 30, tzinfo=UTC),
            datetime(2024, 12, 31, 20, 30, tzinfo=UTC),
            datetime(2025, 1, 2, 20, 30, tzinfo=UTC),
            datetime(2025, 1, 3, 20, 30, tzinfo=UTC),
        ]
        full_history = _bars(timestamps)
        calls: list[dict[str, object]] = []

        class Adapter:
            market_data_route = "ibkr"

            def fetch_ohlcv(self, *_args, **kwargs):
                calls.append(kwargs)
                if kwargs["limit"] == 6:
                    return full_history.iloc[-3:].reset_index(drop=True)
                return full_history.copy()

        strategy = MagicMock()
        strategy.on_bar.return_value = []
        config = _test_cfg(
            symbols=["AAPL"],
            market="us_equity",
            data_source="ibkr",
            session_mode="regular",
            account=AccountConfig(currency="USD", initial_cash=100_000.0),
            instrument_overrides={
                "AAPL": {
                    "data_adapter": "ibkr",
                    "instrument_type": "spot",
                    "currency": "USD",
                    "security_type": "STK",
                    "exchange": "SMART",
                    "calendar_id": "XNYS",
                }
            },
            symbol_cost_overrides={"AAPL": {"multiplier": 1.0}},
            execution=ExecutionPolicy(
                max_bar_volume_participation_rate=None,
                warmup_periods=5,
            ),
        )
        trader = LiveTrader(
            strategy,
            lambda frame: frame,
            config=config,
            adapter=Adapter(),
            clock=lambda: datetime(2025, 1, 4, tzinfo=UTC),
        )

        trader._poll_cycle()

        assert [call["limit"] for call in calls] == [6, 12]
        assert all(call["session_mode"] == "regular" for call in calls)
        assert trader.warmup_ready
        assert len(trader._ohlcv_cache["AAPL"]) == 5
        assert trader._last_bar_ts["AAPL"] == timestamps[-1]
        strategy.on_bar.assert_called_once()

    def test_ibkr_style_duration_plateau_reaches_largest_rung(self):
        """Adjacent row limits may map to the same broker duration."""
        from librae.live.engine import LiveTrader

        history = _bars(
            [datetime(2025, 1, day, hour, tzinfo=UTC) for day in (2, 3) for hour in range(6)]
        )
        requests: list[int] = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append(limit)
            # Mirrors IBKR's coarse mapping: 11 and 22 rows both request one
            # day, while 44 rows cross the boundary into a two-day duration.
            if limit < 44:
                return history.iloc[-6:].reset_index(drop=True)
            return history.copy()

        strategy = MagicMock()
        strategy.on_bar.return_value = []
        trader = LiveTrader(
            strategy,
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=10,
                )
            ),
            adapter=fetcher,
            clock=lambda: datetime(2025, 1, 4, tzinfo=UTC),
        )

        result = trader._fetch_with_cache("BTCUSDT")

        assert requests == [11, 22, 44]
        assert result is not None
        assert len(result) == 10
        assert trader.warmup_ready
        assert "BTCUSDT" not in trader._warmup_exhausted

    def test_empty_intermediate_rungs_are_not_terminal(self):
        from librae.live.engine import LiveTrader

        history = _bars([datetime(2025, 1, 1, hour, tzinfo=UTC) for hour in range(5)])
        requests: list[int] = []
        runtime_events = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append(limit)
            if limit < 24:
                return history.iloc[:0].copy()
            return history.copy()

        strategy = MagicMock()
        strategy.on_bar.return_value = []
        trader = LiveTrader(
            strategy,
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=5,
                )
            ),
            adapter=fetcher,
            on_runtime_event=runtime_events.append,
            clock=lambda: datetime(2025, 1, 1, 6, tzinfo=UTC),
        )

        trader._poll_cycle()

        assert requests == [6, 12, 24]
        assert trader.warmup_ready
        assert not [
            event
            for event in runtime_events
            if event.detail.get("reason") == "warmup_backfill_exhausted"
        ]

    def test_largest_rung_must_plateau_before_terminal_state(self):
        from librae.live.engine import LiveTrader

        history = _bars([datetime(2025, 1, 1, hour, tzinfo=UTC) for hour in range(5)])
        requests: list[int] = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append(limit)
            row_count = 2 if limit < 24 else 3
            return history.iloc[-row_count:].reset_index(drop=True)

        trader = LiveTrader(
            MagicMock(),
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=5,
                )
            ),
            adapter=fetcher,
            clock=lambda: datetime(2025, 1, 1, 6, tzinfo=UTC),
        )

        trader._fetch_with_cache("BTCUSDT")

        assert requests == [6, 12, 24]
        assert "BTCUSDT" not in trader._warmup_exhausted

        trader._fetch_with_cache("BTCUSDT")

        assert requests == [6, 12, 24, 24]
        assert "BTCUSDT" in trader._warmup_exhausted

    def test_bounded_shortfall_disables_all_symbols_without_advancing_watermarks(self):
        from librae.live.engine import LiveTrader

        full = _bars([datetime(2025, 1, day, tzinfo=UTC) for day in range(1, 6)])
        short = full.iloc[-2:].reset_index(drop=True)
        requests: list[tuple[str, int]] = []
        runtime_events = []
        feature = MagicMock(side_effect=lambda frame: frame)
        strategy = MagicMock()
        strategy.on_bar.return_value = []

        def fetcher(symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append((symbol, limit))
            return full.copy() if symbol == "BTCUSDT" else short.copy()

        trader = LiveTrader(
            strategy,
            feature,
            config=_test_cfg(
                symbols=["BTCUSDT", "ETHUSDT"],
                instrument_overrides={
                    "ETHUSDT": {
                        "instrument_type": "spot",
                        "currency": "USDT",
                        "calendar_id": "24/7",
                    }
                },
                symbol_cost_overrides={"ETHUSDT": {"multiplier": 1.0}},
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=5,
                ),
            ),
            adapter=fetcher,
            on_runtime_event=runtime_events.append,
            clock=lambda: datetime(2025, 1, 7, tzinfo=UTC),
        )

        trader._poll_cycle()
        trader._poll_cycle()

        assert requests == [
            ("BTCUSDT", 6),
            ("ETHUSDT", 6),
            ("ETHUSDT", 12),
            ("ETHUSDT", 24),
            ("BTCUSDT", 3),
            ("ETHUSDT", 3),
        ]
        assert not trader.warmup_ready
        feature.assert_not_called()
        strategy.on_bar.assert_not_called()
        assert trader._last_bar_ts == {}
        assert trader._last_cycle_ts is None
        # BTCUSDT is warmed up and its bars are two days old by the clock,
        # so it is reported stale; that is not under test here.
        warmup_events = [
            event for event in runtime_events if event.detail["reason"] != "market_data_stale"
        ]
        assert len(warmup_events) == 1
        assert warmup_events[0].event_type == "decision_skipped"
        assert warmup_events[0].symbol == "ETHUSDT"
        assert warmup_events[0].detail == {
            "reason": "warmup_backfill_exhausted",
            "gap_reason": "warmup_incomplete",
            "usable_periods": 2,
            "required_periods": 5,
            "missing_periods": 3,
            "requested_periods": 24,
            "attempts": 3,
            "max_attempts": 3,
            "terminal": True,
        }

        # One symbol becoming ready must re-arm its own edge even while the
        # other symbol keeps the portfolio-level warmup gate closed.
        alerts: list[tuple[str, dict[str, object]]] = []
        capture_alerts(trader, alerts)
        trader._ohlcv_cache["BTCUSDT"] = short.copy()
        trader._report_incomplete_warmup()
        trader._ohlcv_cache["BTCUSDT"] = full.copy()
        trader._report_incomplete_warmup()
        trader._ohlcv_cache["BTCUSDT"] = short.copy()
        trader._report_incomplete_warmup()

        btc_events = [
            event
            for event in runtime_events
            if event.symbol == "BTCUSDT" and event.detail["reason"] != "market_data_stale"
        ]
        assert len(btc_events) == 2
        assert len([alert for alert in alerts if not alert["resolved"]]) == 2

    def test_exhausted_reprobes_back_off_while_newer_bars_arrive(self):
        """One full history walk per growing interval, not one per poll."""
        from librae.live.engine import LiveTrader

        listed_at = datetime(2025, 1, 1, tzinfo=UTC)
        now = [listed_at + timedelta(hours=2)]
        requests: list[int] = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append(limit)
            # Like the broker adapters, the forming bar counts toward the
            # limit and is then dropped.
            completed = (now[0] - listed_at) // timedelta(hours=1)
            timestamps = [listed_at + timedelta(hours=hour) for hour in range(completed + 1)]
            return _bars(timestamps).iloc[-limit:].iloc[:-1].reset_index(drop=True)

        strategy = MagicMock()
        strategy.on_bar.return_value = []
        trader = LiveTrader(
            strategy,
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=200,
                )
            ),
            adapter=fetcher,
            clock=lambda: now[0],
        )

        trader._poll_cycle()
        assert requests == [201, 402, 804]
        assert "BTCUSDT" in trader._warmup_exhausted

        # Every poll closes one new bar, as when polling once per bar.
        reprobe_polls = []
        for poll in range(1, 101):
            now[0] += timedelta(hours=1)
            requests.clear()
            trader._poll_cycle()
            assert requests in ([3], [3, 804])
            if requests == [3, 804]:
                reprobe_polls.append(poll)

        assert reprobe_polls == [2, 6, 14, 30, 62, 94]
        assert trader.WARMUP_REPROBE_MAX_INTERVAL_POLLS == 32
        assert len(trader._ohlcv_cache["BTCUSDT"]) == 102
        assert not trader.warmup_ready
        strategy.on_bar.assert_not_called()

    @pytest.mark.parametrize("bridge_fails_once", [False, True])
    def test_bars_missed_by_failed_polls_are_filled_before_warmup_turns_ready(
        self, bridge_fails_once: bool
    ):
        from librae.live.engine import LiveTrader

        listed_at = datetime(2025, 1, 1, tzinfo=UTC)
        now = [listed_at + timedelta(hours=2)]
        requests: list[int] = []
        failing = [False]
        poll_number = [0]
        feature_windows: list[list[datetime]] = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append(limit)
            if failing[0] or (bridge_fails_once and poll_number[0] == 37 and limit == 6):
                raise RuntimeError("venue 5xx")
            completed = (now[0] - listed_at) // timedelta(hours=1)
            timestamps = [listed_at + timedelta(hours=hour) for hour in range(completed)]
            return _bars(timestamps).iloc[-limit:].reset_index(drop=True)

        def capture_window(frame: pd.DataFrame) -> pd.DataFrame:
            feature_windows.append([value.to_pydatetime() for value in frame.index])
            return frame

        strategy = MagicMock()
        strategy.on_bar.return_value = []
        trader = LiveTrader(
            strategy,
            capture_window,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=40,
                )
            ),
            adapter=fetcher,
            clock=lambda: now[0],
        )
        trader._poll_cycle()

        ready_poll = None
        for poll in range(1, 41):
            now[0] += timedelta(hours=1)
            poll_number[0] = poll
            failing[0] = poll in (34, 35, 36)
            requests.clear()
            trader._poll_cycle()
            if poll == 37:
                # Four bars closed since the last success: widen until the
                # response reaches the cached head instead of walking. A
                # failed wider request merges nothing, so the next poll
                # bridges the same hole.
                assert requests == [3, 6]
            if trader.warmup_ready:
                ready_poll = poll
                break

        assert ready_poll == 38
        window = feature_windows[-1]
        assert len(window) == 40
        assert (pd.DatetimeIndex(window).to_series().diff().dropna() == timedelta(hours=1)).all()

    def test_reprobe_ignores_bars_newer_than_the_oldest_cached_bar(self):
        """Missed bars are bridged without a walk; neither they nor mid-walk bars reset backoff."""
        from librae.live.engine import LiveTrader

        listed_at = datetime(2025, 1, 1, tzinfo=UTC)
        now = [listed_at + timedelta(hours=2)]
        requests: list[int] = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append(limit)
            if limit == 804:
                now[0] += timedelta(hours=1)  # a bar closes during the walk
            completed = (now[0] - listed_at) // timedelta(hours=1)
            timestamps = [listed_at + timedelta(hours=hour) for hour in range(completed)]
            return _bars(timestamps).iloc[-limit:].reset_index(drop=True)

        trader = LiveTrader(
            MagicMock(),
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=200,
                )
            ),
            adapter=fetcher,
            clock=lambda: now[0],
        )
        trader._fetch_with_cache("BTCUSDT")

        # Three bars close per poll, so the two-bar fetch misses one each time.
        reprobe_polls = []
        for poll in range(1, 41):
            now[0] += timedelta(hours=3)
            requests.clear()
            trader._fetch_with_cache("BTCUSDT")
            if 804 in requests:
                reprobe_polls.append(poll)

        assert reprobe_polls == [2, 6, 14, 30]
        cached = trader._ohlcv_cache["BTCUSDT"]
        assert (cached["ts"].diff().dropna() == timedelta(hours=1)).all()

    def test_failed_reprobe_still_backs_off(self):
        from librae.live.engine import LiveTrader

        history = _bars([datetime(2025, 1, 1, hour, tzinfo=UTC) for hour in range(2)])
        rate_limited = [False]
        requests: list[int] = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append(limit)
            if rate_limited[0] and limit == 24:
                raise RuntimeError("rate limited")
            return history.iloc[-limit:].reset_index(drop=True)

        trader = LiveTrader(
            MagicMock(),
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=5,
                )
            ),
            adapter=fetcher,
            clock=lambda: datetime(2025, 1, 1, 3, tzinfo=UTC),
        )
        trader._fetch_with_cache("BTCUSDT")
        assert "BTCUSDT" in trader._warmup_exhausted

        rate_limited[0] = True
        reprobe_polls = []
        for poll in range(1, 16):
            requests.clear()
            trader._fetch_with_cache("BTCUSDT")
            if 24 in requests:
                reprobe_polls.append(poll)

        assert reprobe_polls == [2, 6, 14]

    def test_reprobe_that_finds_older_history_probes_again_next_poll(self):
        from librae.live.engine import LiveTrader

        history = _bars([datetime(2025, 1, 1, hour, tzinfo=UTC) for hour in range(6)])
        available_start = [3]
        requests: list[int] = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append(limit)
            return history.iloc[available_start[0] :].iloc[-limit:].reset_index(drop=True)

        trader = LiveTrader(
            MagicMock(),
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=5,
                )
            ),
            adapter=fetcher,
            clock=lambda: datetime(2025, 1, 1, 7, tzinfo=UTC),
        )

        trader._fetch_with_cache("BTCUSDT")
        assert requests == [6, 12, 24]
        assert "BTCUSDT" in trader._warmup_exhausted

        available_start[0] = 2
        for _ in range(3):
            trader._fetch_with_cache("BTCUSDT")

        assert requests == [6, 12, 24, 3, 3, 24, 3, 24]
        assert len(trader._ohlcv_cache["BTCUSDT"]) == 4
        assert trader._warmup_exhausted["BTCUSDT"] == (2, 2)

    def test_reprobe_merges_correction_without_resetting_backoff(self):
        from librae.live.engine import LiveTrader

        timestamps = [datetime(2025, 1, 1, hour, tzinfo=UTC) for hour in range(4)]
        original = _bars(timestamps, closes=[100.0, 101.0, 102.0, 103.0])
        original["available_at"] = pd.DatetimeIndex(
            [timestamp + timedelta(hours=1) for timestamp in timestamps]
        )
        corrected = original.copy()
        corrected.loc[0, ["open", "high", "low", "close"]] = [99.0, 100.0, 98.0, 99.0]
        corrected.loc[0, "available_at"] = pd.Timestamp("2025-01-01T04:00:00Z")
        requests: list[int] = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append(limit)
            return corrected.iloc[-limit:].reset_index(drop=True)

        trader = LiveTrader(
            MagicMock(),
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=5,
                )
            ),
            adapter=fetcher,
            clock=lambda: datetime(2025, 1, 1, 5, tzinfo=UTC),
        )
        trader._ohlcv_cache["BTCUSDT"] = trader._eligible_runtime_rows("BTCUSDT", original)
        trader._warmup_exhausted["BTCUSDT"] = (1, 8)

        result = trader._fetch_with_cache("BTCUSDT")

        assert requests == [3, 24]
        assert result is not None
        assert result.loc[0, "close"] == 99.0
        assert result.loc[0, "available_at"] == pd.Timestamp("2025-01-01T04:00:00Z")
        assert trader._warmup_exhausted["BTCUSDT"] == (16, 16)

    def test_replay_diagnostic_reports_history_missing_before_first_candidate(self):
        from librae.live.engine import LiveTrader

        history = _bars([datetime(2025, 1, 1, hour, tzinfo=UTC) for hour in range(6)])
        runtime_events = []
        trader = LiveTrader(
            MagicMock(),
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=5,
                )
            ),
            adapter=lambda *_args, **_kwargs: history.copy(),
            on_runtime_event=runtime_events.append,
            clock=lambda: datetime(2025, 1, 1, 7, tzinfo=UTC),
        )
        trader._ohlcv_cache["BTCUSDT"] = history.copy()
        trader._last_bar_ts["BTCUSDT"] = history.loc[1, "ts"].to_pydatetime()
        trader._last_cycle_ts = trader._last_bar_ts["BTCUSDT"]
        notifications = capture_alerts(trader)

        trader._poll_cycle()

        assert len(runtime_events) == 1
        assert runtime_events[0].detail["gap_reason"] == "warmup_replay_history_incomplete"
        assert runtime_events[0].detail["usable_periods"] == 6
        assert runtime_events[0].detail["missing_periods"] == 2
        assert runtime_events[0].detail["terminal"] is True
        assert "missing=2 periods before its next replay candidate" in notifications[0]["message"]

    def test_exhausted_replay_detects_newly_available_older_history(self):
        from librae.live.engine import LiveTrader

        history = _bars([datetime(2025, 1, 1, hour, tzinfo=UTC) for hour in range(7)])
        available_start = [2]
        requests: list[int] = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append(limit)
            return history.iloc[available_start[0] :].iloc[-limit:].reset_index(drop=True)

        trader = LiveTrader(
            MagicMock(),
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=5,
                )
            ),
            adapter=fetcher,
            clock=lambda: datetime(2025, 1, 1, 8, tzinfo=UTC),
        )
        trader._ohlcv_cache["BTCUSDT"] = history.iloc[2:].copy()
        trader._last_bar_ts["BTCUSDT"] = history.loc[4, "ts"].to_pydatetime()

        trader._fetch_with_cache("BTCUSDT")
        assert "BTCUSDT" in trader._warmup_exhausted

        available_start[0] = 1
        trader._fetch_with_cache("BTCUSDT")
        assert "BTCUSDT" in trader._warmup_exhausted
        trader._fetch_with_cache("BTCUSDT")

        # A sim with a watermark walks on past 4x to its replay reach.
        ladder = trader._warmup_request_sizes("BTCUSDT", "warmup_replay_history_incomplete")
        assert ladder[:4] == [6, 12, 24, 48]
        assert requests == [*ladder, 3, 3, ladder[-1]]
        assert trader._warmup_gap("BTCUSDT", trader._ohlcv_cache["BTCUSDT"]) is None
        assert "BTCUSDT" not in trader._warmup_exhausted

    def test_shadow_replay_backlog_is_bounded_until_operator_resynchronizes(self):
        from librae.live.engine import LiveTrader

        start = datetime(2025, 1, 1, tzinfo=UTC)
        history = _bars([start + pd.Timedelta(hours=offset) for offset in range(20)])
        latest_period = [2]
        requests: list[tuple[str, int]] = []
        runtime_events = []
        heartbeat = MagicMock()

        def fetcher(symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append((symbol, limit))
            if symbol == "BBB":
                return history.iloc[:1].copy()
            end = latest_period[0]
            return history.iloc[max(0, end - limit) : end].copy()

        trader = LiveTrader(
            MagicMock(),
            lambda frame: frame,
            config=_test_cfg(
                symbols=["AAA", "BBB"],
                instrument_overrides={
                    "AAA": {
                        "instrument_type": "spot",
                        "currency": "USDT",
                        "calendar_id": "24/7",
                    },
                    "BBB": {
                        "instrument_type": "spot",
                        "currency": "USDT",
                        "calendar_id": "24/7",
                    },
                },
                symbol_cost_overrides={
                    "AAA": {"multiplier": 1.0},
                    "BBB": {"multiplier": 1.0},
                },
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=2,
                ),
            ),
            adapter=fetcher,
            on_runtime_event=runtime_events.append,
            on_heartbeat=heartbeat,
            clock=lambda: datetime(2025, 1, 2, tzinfo=UTC),
        )
        trader.SIM_REPLAY_MAX_BARS = 6
        trader._ohlcv_cache["AAA"] = history.iloc[:2].copy()
        trader._last_bar_ts["AAA"] = history.loc[1, "ts"].to_pydatetime()
        trader._last_cycle_ts = trader._last_bar_ts["AAA"]

        for end in range(3, 15):
            latest_period[0] = end
            trader._poll_cycle()

        aaa_requests_before_terminal_poll = sum(symbol == "AAA" for symbol, _ in requests)
        heartbeat.reset_mock()
        trader._market_data_fetch_failures["AAA"] = 2
        trader._poll_cycle()

        assert trader._replay_backlog_exhausted["AAA"] == (7, 6)
        assert list(trader._ohlcv_cache["AAA"]["ts"]) == list(history["ts"].iloc[:8])
        assert sum(symbol == "AAA" for symbol, _ in requests) == aaa_requests_before_terminal_poll
        heartbeat.assert_not_called()
        assert trader._market_data_fetch_failures["AAA"] == 2
        backlog_events = [
            event
            for event in runtime_events
            if event.detail["reason"] == "warmup_replay_backlog_exhausted"
        ]
        assert len(backlog_events) == 1
        assert backlog_events[0].detail["terminal"] is True
        assert not trader.warmup_ready

    @staticmethod
    def _replaying_trader(
        warmup: int,
        latest: list[int],
        now: list[datetime],
        oldest: list[int] | None = None,
        **trader_kwargs,
    ):
        """A sim over hourly bars whose count-based source holds those from
        ``oldest`` (all by default) up to ``latest``."""
        from librae.live.engine import LiveTrader

        start = datetime(2025, 1, 1, tzinfo=UTC)
        history = _bars([start + timedelta(hours=offset) for offset in range(60)])
        strategy = MagicMock()
        strategy.on_bar.return_value = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            first = max(0 if oldest is None else oldest[0], latest[0] - limit)
            return history.iloc[first : latest[0]].reset_index(drop=True)

        trader = LiveTrader(
            strategy,
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=warmup,
                )
            ),
            adapter=fetcher,
            clock=lambda: now[0],
            **trader_kwargs,
        )
        return trader, strategy, history

    @pytest.mark.parametrize("warmup", [1, 5])
    def test_a_sim_replays_a_gap_longer_than_four_warmup_windows(self, warmup):
        """A source that holds bars back and releases them together leaves a
        backlog the replay bound does not size by the warmup window."""
        latest = [warmup + 1]
        now = [datetime(2025, 1, 1, warmup + 1, tzinfo=UTC)]
        trader, strategy, history = self._replaying_trader(warmup, latest, now)
        trader._poll_cycle()
        assert strategy.on_bar.call_count == 1

        latest[0] = warmup + 1 + 40
        now[0] += timedelta(hours=40)
        trader._poll_cycle()

        assert not trader._replay_backlog_exhausted
        assert strategy.on_bar.call_count == 41
        assert trader._last_bar_ts["BTCUSDT"] == history["ts"].iloc[latest[0] - 1]

    @pytest.mark.parametrize("warmup", [1, 5])
    def test_a_restarted_sim_replays_every_bar_since_its_watermark(self, warmup):
        latest = [50]
        now = [datetime(2025, 1, 3, 2, tzinfo=UTC)]
        trader, strategy, history = self._replaying_trader(warmup, latest, now)
        trader._last_bar_ts["BTCUSDT"] = history.loc[9, "ts"].to_pydatetime()
        trader._last_cycle_ts = trader._last_bar_ts["BTCUSDT"]

        trader._poll_cycle()

        decided = [call.args[0].ts for call in strategy.on_bar.call_args_list]
        assert decided == list(history["ts"].iloc[10:50])

    def test_a_sim_reaches_its_watermark_through_a_source_that_answers_by_days(self):
        """IBKR turns a bar count into whole days: on a thin market a few
        larger requests repeat one day's bars before one reaches past it."""
        from librae.live.engine import LiveTrader

        start = datetime(2025, 1, 1, tzinfo=UTC)
        history = _bars([start + timedelta(hours=6 * offset) for offset in range(16)])
        now = start + timedelta(hours=91)
        strategy = MagicMock()
        strategy.on_bar.return_value = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            days = -(-limit // 24)
            return history.loc[history["ts"] >= now - timedelta(days=days)].reset_index(drop=True)

        trader = LiveTrader(
            strategy,
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=1)
            ),
            adapter=fetcher,
            clock=lambda: now,
        )
        trader._last_bar_ts["BTCUSDT"] = history.loc[5, "ts"].to_pydatetime()
        trader._last_cycle_ts = trader._last_bar_ts["BTCUSDT"]

        trader._poll_cycle()

        decided = [call.args[0].ts for call in strategy.on_bar.call_args_list]
        assert decided == list(history["ts"].iloc[6:])

    def test_a_sim_waits_for_bars_its_source_no_longer_holds(self):
        """A count-based source that answers short holds nothing older, so a
        sim does not replay across the bars between its cache and that answer:
        it waits as for a warmup its source cannot fill, and replays them once
        the source serves them again."""
        latest, oldest = [6], [0]
        now = [datetime(2025, 1, 1, 6, tzinfo=UTC)]
        events = []
        trader, strategy, history = self._replaying_trader(
            5, latest, now, oldest, on_runtime_event=events.append
        )
        trader._poll_cycle()
        watermark = history["ts"].iloc[5]
        assert trader._last_bar_ts["BTCUSDT"] == watermark

        # Bars 6 and 7 close while the source drops everything before bar 8.
        latest[0], oldest[0] = 10, 8
        now[0] += timedelta(hours=4)
        trader._poll_cycle()

        decided = [call.args[0].ts for call in strategy.on_bar.call_args_list]
        assert decided == [watermark]
        assert trader._last_bar_ts["BTCUSDT"] == watermark
        assert [event.detail["reason"] for event in events] == ["warmup_backfill_exhausted"]

        oldest[0] = 0
        trader._poll_cycle()
        trader._poll_cycle()

        decided = [call.args[0].ts for call in strategy.on_bar.call_args_list]
        assert decided == list(history["ts"].iloc[5:10])

    def test_a_hole_stays_open_when_the_answer_that_bridges_it_fails_to_merge(self, monkeypatch):
        """Only a merged answer closes a hole: until one is, the symbol keeps
        waiting and its re-probe stays backed off."""
        latest, oldest = [6], [0]
        now = [datetime(2025, 1, 1, 6, tzinfo=UTC)]
        trader, strategy, history = self._replaying_trader(5, latest, now, oldest)
        trader._poll_cycle()
        latest[0], oldest[0] = 10, 8
        now[0] += timedelta(hours=4)
        trader._poll_cycle()
        assert "BTCUSDT" in trader._replay_holes

        oldest[0] = 0
        merge = trader._merge_runtime_rows
        refusals = []

        def refuse_once(*args, **kwargs):
            if not refusals:
                refusals.append(args)
                raise ValueError("bar revision refused")
            return merge(*args, **kwargs)

        monkeypatch.setattr(trader, "_merge_runtime_rows", refuse_once)
        for _ in range(trader.WARMUP_REPROBE_MAX_INTERVAL_POLLS + 1):
            trader._poll_cycle()
            if refusals:
                break
        assert refusals, "no re-probe reached the merge"

        assert "BTCUSDT" in trader._replay_holes
        assert "BTCUSDT" in trader._warmup_exhausted
        assert (
            trader._warmup_gap("BTCUSDT", trader._ohlcv_cache["BTCUSDT"])
            == "warmup_replay_history_incomplete"
        )
        # The refused probe backed off, so the next poll waits rather than probing again.
        fetches = []
        fetch = trader._fetchers["BTCUSDT"]
        trader._fetchers["BTCUSDT"] = lambda *args, **kwargs: (
            fetches.append(args) or fetch(*args, **kwargs)
        )
        trader._poll_cycle()
        assert not fetches
        strategy.on_bar.assert_called_once()
        for _ in range(trader.WARMUP_REPROBE_MAX_INTERVAL_POLLS + 1):
            trader._poll_cycle()
        decided = [call.args[0].ts for call in strategy.on_bar.call_args_list]
        assert decided == list(history["ts"].iloc[5:10])
        assert "BTCUSDT" not in trader._replay_holes

    def test_a_sim_keeps_the_bars_it_holds_across_a_hole(self):
        """Bars already cached stay, decided or not, so a source that later
        serves only the bars from the hole on still lets the sim replay every
        bar after its watermark."""
        latest, oldest = [12], [10]
        now = [datetime(2025, 1, 1, 12, tzinfo=UTC)]
        events = []
        trader, strategy, history = self._replaying_trader(
            5, latest, now, oldest, on_runtime_event=events.append
        )
        # Bars 6 and 7 wait past the watermark, as a cohort hold leaves them.
        trader._ohlcv_cache["BTCUSDT"] = history.iloc[1:8].reset_index(drop=True)
        trader._last_bar_ts["BTCUSDT"] = history["ts"].iloc[5].to_pydatetime()
        trader._last_cycle_ts = trader._last_bar_ts["BTCUSDT"]

        # The source lost bars 8 and 9.
        trader._poll_cycle()

        strategy.on_bar.assert_not_called()
        assert [event.detail["reason"] for event in events] == ["warmup_backfill_exhausted"]

        oldest[0] = 8
        trader._poll_cycle()
        trader._poll_cycle()

        decided = [call.args[0].ts for call in strategy.on_bar.call_args_list]
        assert decided == list(history["ts"].iloc[6:12])

    def test_a_sim_resumes_once_a_source_answering_by_days_fills_its_hole(self):
        """What a source answering in whole days still holds after a hole is
        less than a warmup window; the sim keeps its cache and replays the
        hole once a re-probe reaches back to it, however many days that takes."""
        from librae.live.engine import LiveTrader

        start = datetime(2025, 1, 1, tzinfo=UTC)
        history = _bars([start + timedelta(hours=offset) for offset in range(0, 151, 6)])
        now = start + timedelta(hours=121)
        oldest = [start + timedelta(hours=114)]
        events = []
        strategy = MagicMock()
        strategy.on_bar.return_value = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            days = -(-limit // 24)
            held = (history["ts"] >= oldest[0]) & (history["ts"] + timedelta(hours=1) <= now)
            recent = history["ts"] >= now - timedelta(days=days)
            return history.loc[held & recent].tail(limit).reset_index(drop=True)

        trader = LiveTrader(
            strategy,
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=5)
            ),
            adapter=fetcher,
            on_runtime_event=events.append,
            clock=lambda: now,
        )
        watermark = start + timedelta(hours=90)
        trader._ohlcv_cache["BTCUSDT"] = (
            history.loc[history["ts"] <= watermark].tail(5).reset_index(drop=True)
        )
        trader._last_bar_ts["BTCUSDT"] = watermark
        trader._last_cycle_ts = watermark

        trader._poll_cycle()

        strategy.on_bar.assert_not_called()
        assert [event.detail["reason"] for event in events] == ["warmup_backfill_exhausted"]

        oldest[0] = start
        trader._poll_cycle()
        trader._poll_cycle()

        decided = [call.args[0].ts for call in strategy.on_bar.call_args_list]
        assert decided == [start + timedelta(hours=offset) for offset in range(96, 121, 6)]

    def test_an_answer_past_the_replay_bound_stops_the_sim_as_a_backlog(self):
        """An outage longer than the replay bound leaves more bars than a sim
        replays, which a restart resolves; re-probing for the hole would not."""
        latest = [6]
        now = [datetime(2025, 1, 1, 6, tzinfo=UTC)]
        events = []
        trader, strategy, _ = self._replaying_trader(1, latest, now, on_runtime_event=events.append)
        trader.SIM_REPLAY_MAX_BARS = 4
        trader._poll_cycle()

        latest[0] = 20
        now[0] += timedelta(hours=14)
        trader._poll_cycle()

        assert trader._replay_backlog_exhausted["BTCUSDT"] == (8, 4)
        assert "BTCUSDT" not in trader._replay_holes
        assert [event.detail["reason"] for event in events] == ["warmup_replay_backlog_exhausted"]
        strategy.on_bar.assert_called_once()

    @pytest.mark.parametrize(
        ("new_bars", "polled_at"),
        [(range(96, 121, 6), 121), (range(150, 157, 6), 157)],
        ids=["missed-bars", "days-without-trades"],
    )
    def test_a_sim_widens_an_answer_by_days_back_to_its_cache(self, new_bars, polled_at):
        """IBKR turns a bar count into whole days, so a short request stops
        short of the cached head after a day without a poll: across bars the
        sim must replay, or across days that traded none though the calendar
        expected some."""
        from librae.live.engine import LiveTrader

        start = datetime(2025, 1, 1, tzinfo=UTC)
        offsets = [*range(0, 91, 6), *new_bars]
        history = _bars([start + timedelta(hours=offset) for offset in offsets])
        now = [start + timedelta(hours=91)]
        events = []
        strategy = MagicMock()
        strategy.on_bar.return_value = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            days = -(-limit // 24)
            closed = history["ts"] + timedelta(hours=1) <= now[0]
            recent = history["ts"] >= now[0] - timedelta(days=days)
            return history.loc[closed & recent].tail(limit).reset_index(drop=True)

        trader = LiveTrader(
            strategy,
            lambda frame: frame,
            config=_test_cfg(
                execution=ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=2)
            ),
            adapter=fetcher,
            on_runtime_event=events.append,
            clock=lambda: now[0],
        )
        trader._poll_cycle()
        assert trader._last_bar_ts["BTCUSDT"] == start + timedelta(hours=90)

        now[0] = start + timedelta(hours=polled_at)
        trader._poll_cycle()

        decided = [call.args[0].ts for call in strategy.on_bar.call_args_list]
        assert decided[1:] == [start + timedelta(hours=offset) for offset in new_bars]
        assert events == []

    @staticmethod
    def _ibkr_stock_trader(fetch, now: list[datetime], session_mode: str, events: list):
        """A sim of AAPL on XNYS with a warmup of two bars, through an IBKR
        route that answers ``fetch(limit)``."""
        from librae.live.engine import LiveTrader

        class Adapter:
            market_data_route = "ibkr"

            def fetch_ohlcv(self, *_args, **kwargs):
                return fetch(kwargs["limit"])

        strategy = MagicMock()
        strategy.on_bar.return_value = []
        trader = LiveTrader(
            strategy,
            lambda frame: frame,
            config=_test_cfg(
                symbols=["AAPL"],
                market="us_equity",
                data_source="ibkr",
                session_mode=session_mode,
                account=AccountConfig(currency="USD", initial_cash=100_000.0),
                instrument_overrides={
                    "AAPL": {
                        "data_adapter": "ibkr",
                        "instrument_type": "spot",
                        "currency": "USD",
                        "security_type": "STK",
                        "exchange": "SMART",
                        "calendar_id": "XNYS",
                    }
                },
                symbol_cost_overrides={"AAPL": {"multiplier": 1.0}},
                execution=ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=2),
            ),
            adapter=Adapter(),
            on_runtime_event=events.append,
            clock=lambda: now[0],
        )
        return trader, strategy

    def test_a_sim_replays_monday_from_an_answer_by_days_without_widening(self):
        """Over a weekend IBKR's one-day answer holds Monday's bars alone, and
        the calendar expects none before them, so the sim replays them."""

        def session(day: int) -> list[datetime]:
            # XNYS regular hours in hourly bars, 14:30-21:00 UTC in January.
            first = datetime(2025, 1, day, 14, 30, tzinfo=UTC)
            return [first + timedelta(hours=hour) for hour in range(7)]

        history = _bars([*session(2), *session(3), *session(6)])
        now = [datetime(2025, 1, 3, 21, 35, tzinfo=UTC)]
        requests: list[int] = []
        events = []

        def fetch(limit: int) -> pd.DataFrame:
            requests.append(limit)
            days = -(-limit // 24)
            closed = history["ts"] + timedelta(hours=1) <= now[0]
            recent = history["ts"] >= now[0] - timedelta(days=days)
            return history.loc[closed & recent].tail(limit).reset_index(drop=True)

        trader, strategy = self._ibkr_stock_trader(fetch, now, "regular", events)
        trader._poll_cycle()
        assert trader._last_bar_ts["AAPL"] == session(3)[-1]

        now[0] = datetime(2025, 1, 6, 15, 35, tzinfo=UTC)
        requests.clear()
        trader._poll_cycle()

        decided = [call.args[0].ts for call in strategy.on_bar.call_args_list]
        assert decided == [session(3)[-1], session(6)[0]]
        assert requests == [3]
        assert events == []

    def test_a_sim_does_not_take_extended_hours_for_a_closure(self):
        """A regular-hours calendar does not describe pre-market bars, so an
        answer from the next regular one can skip some: the sim still waits
        for its source to reach back to the cache."""
        first = datetime(2025, 1, 6, 9, tzinfo=UTC)
        history = _bars([first + timedelta(hours=hour) for hour in range(8)])
        now = [datetime(2025, 1, 6, 15, 5, tzinfo=UTC)]
        oldest = [first + timedelta(hours=5)]
        events = []

        def fetch(limit: int) -> pd.DataFrame:
            held = (history["ts"] >= oldest[0]) & (history["ts"] + timedelta(hours=1) <= now[0])
            return history.loc[held].tail(limit).reset_index(drop=True)

        trader, strategy = self._ibkr_stock_trader(fetch, now, "extended", events)
        watermark = first + timedelta(hours=3)
        trader._ohlcv_cache["AAPL"] = history.iloc[2:4].reset_index(drop=True)
        trader._last_bar_ts["AAPL"] = watermark
        trader._last_cycle_ts = watermark

        # The source lost the 13:00 bar and answers from 14:00.
        trader._poll_cycle()

        strategy.on_bar.assert_not_called()
        assert [event.detail["reason"] for event in events] == ["warmup_backfill_exhausted"]

        oldest[0] = first
        trader._poll_cycle()
        trader._poll_cycle()

        decided = [call.args[0].ts for call in strategy.on_bar.call_args_list]
        assert decided == [first + timedelta(hours=4), first + timedelta(hours=5)]

    def test_partial_warmup_progress_does_not_repeat_outward_alerts(self):
        from librae.live.engine import LiveTrader

        full = _bars([datetime(2025, 1, day, tzinfo=UTC) for day in range(1, 6)])
        usable_periods = [2]
        runtime_events = []
        alerts: list[tuple[str, dict[str, object]]] = []
        strategy = MagicMock()
        strategy.on_bar.return_value = []

        def fetcher(*_args, **_kwargs):
            return full.iloc[-usable_periods[0] :].reset_index(drop=True)

        trader = LiveTrader(
            strategy,
            lambda history: history,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=5,
                )
            ),
            adapter=fetcher,
            on_runtime_event=runtime_events.append,
            clock=lambda: datetime(2025, 1, 5, 1, tzinfo=UTC),
        )
        capture_alerts(trader, alerts)

        for count in (2, 3, 4):
            usable_periods[0] = count
            trader._poll_cycle()

        assert [event.detail["usable_periods"] for event in runtime_events] == [2]
        assert len(alerts) == 1
        strategy.on_bar.assert_not_called()

        usable_periods[0] = 5
        trader._poll_cycle()
        assert trader.warmup_ready
        strategy.on_bar.assert_called_once()

        trader._ohlcv_cache["BTCUSDT"] = full.iloc[-2:].reset_index(drop=True)
        usable_periods[0] = 2
        trader._poll_cycle()

        assert [event.detail["usable_periods"] for event in runtime_events] == [2, 2]
        assert len([alert for alert in alerts if not alert["resolved"]]) == 2

    def test_source_unavailable_rows_do_not_satisfy_warmup(self):
        from librae.live.engine import LiveTrader

        now = datetime(2025, 1, 1, 5, tzinfo=UTC)
        frame = _bars([datetime(2025, 1, 1, hour, tzinfo=UTC) for hour in range(5)])
        frame["available_at"] = pd.DatetimeIndex(
            [datetime(2025, 1, 1, hour + 1, tzinfo=UTC) for hour in range(4)]
            + [datetime(2025, 1, 1, 6, tzinfo=UTC)]
        )
        runtime_events = []
        strategy = MagicMock()
        strategy.on_bar.return_value = []
        trader = LiveTrader(
            strategy,
            lambda history: history,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=5,
                )
            ),
            adapter=lambda *_args, **_kwargs: frame,
            on_runtime_event=runtime_events.append,
            clock=lambda: now,
        )

        trader._poll_cycle()

        assert not trader.warmup_ready
        assert len(trader._ohlcv_cache["BTCUSDT"]) == 4
        strategy.on_bar.assert_not_called()
        assert runtime_events[0].detail["usable_periods"] == 4

    def test_recursive_feature_uses_fixed_window_after_recovery_and_increment(self):
        from librae.live.engine import LiveTrader

        timestamps = [datetime(2025, 1, 1, hour, tzinfo=UTC) for hour in range(6)]
        full = _bars(timestamps, [100.0, 102.0, 101.0, 105.0, 104.0, 108.0])
        requests: list[int] = []
        feature_inputs: list[list[float]] = []
        observed_recursive: list[float] = []

        def fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append(limit)
            if requests == [6]:
                return full.iloc[2:5].reset_index(drop=True)
            if limit == 12:
                return full.iloc[:5].copy()
            return full.iloc[-2:].copy()

        def recursive_feature(frame: pd.DataFrame) -> pd.DataFrame:
            feature_inputs.append(frame["close"].tolist())
            result = frame.copy()
            result["recursive"] = result["close"].ewm(alpha=0.5, adjust=False).mean()
            return result

        class CaptureStrategy:
            def on_bar(self, ctx):
                observed_recursive.append(float(ctx.bar["recursive"]))
                return []

        trader = LiveTrader(
            CaptureStrategy(),
            recursive_feature,
            config=_test_cfg(
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=5,
                )
            ),
            adapter=fetcher,
            clock=lambda: datetime(2025, 1, 1, 7, tzinfo=UTC),
        )

        trader._poll_cycle()
        trader._poll_cycle()

        assert requests == [6, 12, 3]
        assert feature_inputs == [
            [100.0, 102.0, 101.0, 105.0, 104.0],
            [102.0, 101.0, 105.0, 104.0, 108.0],
        ]
        assert len(observed_recursive) == 2
        assert len(trader._ohlcv_cache["BTCUSDT"]) == 5

    def test_restored_simulation_backfills_pre_warmup_history_before_replay(self):
        from librae.live.engine import LiveTrader

        timestamps = [datetime(2025, 1, 1, hour, tzinfo=UTC) for hour in range(7)]
        full = _bars(timestamps)
        config = _test_cfg(
            execution=ExecutionPolicy(
                max_bar_volume_participation_rate=None,
                warmup_periods=5,
            )
        )
        store = MemoryLiveStateStore()
        first_strategy = MagicMock()
        first_strategy.on_bar.return_value = []
        first = LiveTrader(
            first_strategy,
            lambda frame: frame,
            config=config,
            adapter=lambda *_args, **_kwargs: full.iloc[:5].copy(),
            state_store=store,
            clock=lambda: datetime(2025, 1, 1, 8, tzinfo=UTC),
        )
        first._poll_cycle()
        assert first._last_bar_ts["BTCUSDT"] == timestamps[4]

        requests: list[int] = []
        replay_windows: list[list[datetime]] = []
        second_strategy = MagicMock()
        second_strategy.on_bar.return_value = []

        def restored_fetcher(_symbol: str, _timeframe: str, limit: int, **_kwargs):
            requests.append(limit)
            return full.iloc[-limit:].copy()

        def capture_window(frame: pd.DataFrame) -> pd.DataFrame:
            replay_windows.append([value.to_pydatetime() for value in frame.index])
            return frame

        restored = LiveTrader(
            second_strategy,
            capture_window,
            config=config,
            adapter=restored_fetcher,
            state_store=store,
            clock=lambda: datetime(2025, 1, 1, 8, tzinfo=UTC),
        )

        restored._poll_cycle()

        assert requests == [6]
        assert replay_windows == [timestamps[1:6], timestamps[2:7]]
        assert second_strategy.on_bar.call_count == 2
        assert restored._last_bar_ts["BTCUSDT"] == timestamps[6]
        assert len(restored._ohlcv_cache["BTCUSDT"]) == 5
