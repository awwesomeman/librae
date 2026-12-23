"""Tests for repository-level sim/live integration wiring."""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from librae.config.symbols import resolve_symbol
from librae.core.run_config import ExecutionPolicy, version_settings
from librae.core.strategy import PortfolioWeights
from librae.live.alerts import Alerts
from librae.live.execution_identity import ExecutionIdentity
from librae.live.state import LiveRuntimeState, MemoryLiveStateStore, TrackedOrder
from librae.orchestration.live import (
    _build_adapter,
    _build_alerts,
    _ready_callback_from_env,
    _TimescaleCallbacks,
    build_live_trader,
)

from tests.conftest import FULL_MARGIN_DECLARATION, make_test_cfg
from tests.engine.live_factories import capture_alerts


def _execution_adapter() -> MagicMock:
    adapter = MagicMock()
    adapter.execution_identity.return_value = ExecutionIdentity(
        "fixture", "paper", "fixture", "a" * 24
    )
    return adapter


def _alerting_callbacks(config, clock=None) -> tuple[_TimescaleCallbacks, list[dict]]:
    alerts = Alerts()
    alerts.bind(
        strategy=config.strategy_name,
        account=config.account_id,
        live=False,
        currency="USDT",
        clock=clock or (lambda: datetime.now(UTC)),
        inhibited=lambda: False,
    )
    callbacks = _TimescaleCallbacks(config, {"BTCUSDT": resolve_symbol(config, "BTCUSDT")}, alerts)
    return callbacks, capture_alerts(alerts)


def _telegram_env(monkeypatch, **values: str) -> None:
    for name, value in values.items():
        monkeypatch.setenv(f"TELEGRAM_{name.upper()}", value)


@pytest.mark.parametrize("config", [None, {}, {"chat_id": "-100"}])
def test_notifier_is_on_by_default_when_the_environment_has_a_token(monkeypatch, config) -> None:
    from librae.orchestration.live import _build_notifier

    _telegram_env(monkeypatch, bot_token="tok", chat_id="123")

    notifier = _build_notifier(config)

    assert notifier is not None and notifier.enabled
    assert notifier._chats["strategy"] == ((config or {}).get("chat_id") or "123")


def test_turning_telegram_off_keeps_the_ops_alerts(monkeypatch) -> None:
    from librae.orchestration.live import _build_notifier

    _telegram_env(monkeypatch, bot_token="tok", chat_id="123", ops_chat_id="456")

    notifier = _build_notifier({"enabled": False})

    assert notifier is not None
    assert notifier._chats == {"strategy": "", "ops": "456"}


def test_turning_telegram_off_without_an_ops_chat_builds_no_notifier(monkeypatch) -> None:
    from librae.orchestration.live import _build_notifier

    _telegram_env(monkeypatch, bot_token="tok", chat_id="123")

    assert _build_notifier({"enabled": False}) is None


@pytest.mark.parametrize("config", [None, {"enabled": True, "chat_id": "-100"}])
def test_no_token_builds_no_notifier(monkeypatch, config) -> None:
    from librae.orchestration.live import _build_notifier

    _telegram_env(monkeypatch, chat_id="123", ops_chat_id="456")

    assert _build_notifier(config) is None


def test_an_injected_notifier_with_notify_false_is_refused() -> None:
    with pytest.raises(ValueError, match="notify=False, not both"):
        build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=make_test_cfg(mode="sim"),
            notifier=MagicMock(),
            notify=False,
        )


@pytest.mark.parametrize("notify", [True, False])
def test_notify_false_builds_no_notifier(notify) -> None:
    with (
        patch("librae.orchestration.live._build_adapter", return_value=MagicMock()),
        patch(
            "librae.orchestration.live._build_state_store",
            return_value=MemoryLiveStateStore(),
        ),
        patch("librae.orchestration.live._build_notifier", return_value=None) as build_notifier,
        patch("librae.orchestration.live._TimescaleCallbacks", return_value=MagicMock()),
    ):
        build_live_trader(
            MagicMock(), lambda frame: frame, config=make_test_cfg(mode="sim"), notify=notify
        )

    assert build_notifier.called is notify


def test_alerts_take_their_time_zone_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("NOTIFY_TZ", "Asia/Taipei")
    alerts = _build_alerts(None)

    assert alerts.format_time(datetime(2026, 1, 2, 0, 30, tzinfo=UTC)) == "2026-01-02 08:30"


def test_alerts_default_to_utc(monkeypatch) -> None:
    monkeypatch.delenv("NOTIFY_TZ", raising=False)
    alerts = _build_alerts(None)

    assert alerts.format_time(datetime(2026, 1, 2, 0, 30, tzinfo=UTC)) == "2026-01-02 00:30"


def test_an_unknown_notification_time_zone_fails_the_start(monkeypatch) -> None:
    monkeypatch.setenv("NOTIFY_TZ", "Mars/Olympus")
    with pytest.raises(Exception, match="Mars/Olympus"):
        _build_alerts(None)


def test_ready_callback_publishes_run_id_to_supervisor_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ready_file = tmp_path / "ready"
    monkeypatch.setenv("LIBRAE_READY_FILE", str(ready_file))

    callback = _ready_callback_from_env()

    assert callback is not None
    callback("run-123")
    marker = ready_file.read_text(encoding="utf-8").strip()
    run_id, separator, generation = marker.partition(":")
    assert run_id == "run-123"
    assert separator == ":"
    assert len(generation) == 32


def test_ready_callback_binds_marker_to_deployment_token(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    ready_file = tmp_path / "ready"
    monkeypatch.setenv("LIBRAE_READY_FILE", str(ready_file))
    monkeypatch.setenv("LIBRAE_READY_TOKEN", "attempt-123")

    callback = _ready_callback_from_env()

    assert callback is not None
    callback("run-123")
    token, run_id, generation = ready_file.read_text(encoding="utf-8").strip().split(":")
    assert token == "attempt-123"
    assert run_id == "run-123"
    assert len(generation) == 32


def test_missing_db_dependency_is_reported_by_deployment_factory(monkeypatch) -> None:
    config = make_test_cfg(mode="sim")
    monkeypatch.setitem(sys.modules, "librae.db.timescale_state", None)

    with (
        patch("librae.orchestration.live._build_adapter", return_value=MagicMock()),
        patch("librae.orchestration.live._build_notifier", return_value=None),
        pytest.raises(ModuleNotFoundError, match="Install Librae's 'db' extra"),
    ):
        build_live_trader(MagicMock(), lambda frame: frame, config=config)


def test_factory_registers_timescale_callbacks() -> None:
    config = make_test_cfg(mode="sim")
    callbacks = MagicMock()

    with (
        patch("librae.orchestration.live._build_adapter", return_value=MagicMock()),
        patch(
            "librae.orchestration.live._build_state_store",
            return_value=MemoryLiveStateStore(),
        ),
        patch("librae.orchestration.live._build_notifier", return_value=None),
        patch("librae.orchestration.live._TimescaleCallbacks", return_value=callbacks),
    ):
        trader = build_live_trader(MagicMock(), lambda frame: frame, config=config)

    callbacks.register_run.assert_called_once_with(trader.run_id)
    # The window a decision reads and a restart's re-read go out as one write
    # per symbol, not one per bar.
    assert trader._on_ohlcv_batch is callbacks.on_ohlcv_batch


def test_database_enabled_sim_checkpoints_portfolio_weights_decision() -> None:
    class JsonRoundTripStateStore:
        def __init__(self) -> None:
            self.raw: dict[str, object] | None = None

        def load(self, state_key: str) -> LiveRuntimeState | None:
            if self.raw is None:
                return None
            return LiveRuntimeState.from_dict(self.raw)

        def save(
            self,
            state: LiveRuntimeState,
            orders: Sequence[TrackedOrder] = (),
        ) -> None:
            self.raw = json.loads(json.dumps(state.to_dict()))

        def acquire_lease(self, state_key: str) -> bool:
            return True

        def release_lease(self, state_key: str) -> None:
            pass

    frame = pd.DataFrame(
        {
            "ts": pd.date_range("2025-01-01", periods=5, freq="h", tz=UTC),
            "open": [100.0] * 5,
            "high": [101.0] * 5,
            "low": [99.0] * 5,
            "close": [100.0] * 5,
            "volume": [1_000.0] * 5,
        }
    )
    adapter = MagicMock()
    adapter.fetch_ohlcv.return_value = frame
    strategy = MagicMock()
    strategy.on_bar.return_value = PortfolioWeights(
        weights={"BTCUSDT": 0.5},
        reason="allocate",
    )
    store = JsonRoundTripStateStore()

    with (
        patch("librae.orchestration.live._build_state_store", return_value=store),
        patch("librae.orchestration.live._build_notifier", return_value=None),
        patch("librae.orchestration.live._TimescaleCallbacks", return_value=MagicMock()),
    ):
        trader = build_live_trader(
            strategy,
            lambda history: history,
            config=make_test_cfg(
                mode="sim",
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None,
                    warmup_periods=5,
                ),
            ),
            data_adapter_overrides={"BTCUSDT": adapter},
        )

    # Fixture bars sit at a fixed 2025-01-01, and simulation fails closed
    # on an observation past its expected close. Give the run a clock its own
    # data is current against: this test is about checkpointing the decision,
    # not about staleness.
    trader._clock = lambda: datetime(2025, 1, 1, 5, 0, tzinfo=UTC)

    trader._poll_cycle()

    assert store.raw is not None
    restored = LiveRuntimeState.from_dict(store.raw)
    assert restored.pending_decision == PortfolioWeights(
        weights={"BTCUSDT": 0.5},
        reason="allocate",
    )


def test_run_is_registered_before_first_checkpoint_write() -> None:
    """A durable state_store may enforce that a run is registered before
    accepting its first checkpoint (e.g. TimescaleLiveStateStore's foreign
    key to backtest_runs). register_run() must therefore run before
    LiveTrader's first internal persist, not after build_live_trader()
    returns — MemoryLiveStateStore doesn't enforce this, so it
    can't catch a regression here; this fake does."""
    config = make_test_cfg(mode="sim")
    registered_run_ids: set[str] = set()

    class _RunMustBeRegisteredFirstStore:
        def load(self, state_key):
            return None

        def save(self, state, orders=()):
            if state.run_id not in registered_run_ids:
                raise RuntimeError(f"checkpoint for unregistered run: {state.run_id}")

        def acquire_lease(self, state_key):
            return True

        def release_lease(self, state_key):
            pass

    callbacks = MagicMock()
    callbacks.register_run.side_effect = registered_run_ids.add

    with (
        patch("librae.orchestration.live._build_adapter", return_value=MagicMock()),
        patch("librae.orchestration.live._build_notifier", return_value=None),
        patch("librae.orchestration.live._TimescaleCallbacks", return_value=callbacks),
    ):
        build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=config,
            state_store=_RunMustBeRegisteredFirstStore(),
        )

    callbacks.register_run.assert_called_once()


def test_restored_run_also_calls_register_run() -> None:
    """A restarted process must re-sync callback state too, not just skip
    straight to trading — _TimescaleCallbacks caches run_id purely from
    register_run() and has no other way to learn it after a restart, since
    on_position_event/on_financing_cash_flow/on_runtime_event all read that
    cached value rather than receiving run_id as an argument. Without this,
    every DB write after a restart silently fails on the run_id foreign
    key (caught by _write's best-effort try/except) — invisible short of
    reading warning logs."""
    config = make_test_cfg(mode="sim")
    store = MemoryLiveStateStore()

    first_callbacks = MagicMock()
    with (
        patch("librae.orchestration.live._build_adapter", return_value=MagicMock()),
        patch("librae.orchestration.live._build_notifier", return_value=None),
        patch("librae.orchestration.live._TimescaleCallbacks", return_value=first_callbacks),
    ):
        first = build_live_trader(
            MagicMock(), lambda frame: frame, config=config, state_store=store
        )

    second_callbacks = MagicMock()
    with (
        patch("librae.orchestration.live._build_adapter", return_value=MagicMock()),
        patch("librae.orchestration.live._build_notifier", return_value=None),
        patch("librae.orchestration.live._TimescaleCallbacks", return_value=second_callbacks),
    ):
        second = build_live_trader(
            MagicMock(), lambda frame: frame, config=config, state_store=store
        )

    assert second.run_id == first.run_id
    second_callbacks.register_run.assert_called_once_with(second.run_id)


def test_restored_run_registers_before_state_recovered_event() -> None:
    """register_run() must complete before the state_recovered RuntimeEvent
    fires, not just before build_live_trader() returns — _restore_state
    fires state_recovered synchronously as part of restoration itself, so a
    register_run() called only afterward (at the end of __init__) is too
    late: _TimescaleCallbacks.on_runtime_event would still read the stale
    cached run_id and hit a foreign-key violation on every restart."""
    config = make_test_cfg(mode="sim")
    store = MemoryLiveStateStore()
    call_order: list[str] = []

    first_callbacks = MagicMock()
    with (
        patch("librae.orchestration.live._build_adapter", return_value=MagicMock()),
        patch("librae.orchestration.live._build_notifier", return_value=None),
        patch("librae.orchestration.live._TimescaleCallbacks", return_value=first_callbacks),
    ):
        build_live_trader(MagicMock(), lambda frame: frame, config=config, state_store=store)

    second_callbacks = MagicMock()
    second_callbacks.register_run.side_effect = lambda run_id: call_order.append("register_run")
    second_callbacks.on_runtime_event.side_effect = lambda event: call_order.append(
        f"on_runtime_event:{event.event_type}"
    )
    with (
        patch("librae.orchestration.live._build_adapter", return_value=MagicMock()),
        patch("librae.orchestration.live._build_notifier", return_value=None),
        patch("librae.orchestration.live._TimescaleCallbacks", return_value=second_callbacks),
    ):
        build_live_trader(MagicMock(), lambda frame: frame, config=config, state_store=store)

    assert call_order == ["register_run", "on_runtime_event:state_recovered"]


def test_database_and_telegram_wiring_are_independent() -> None:
    config = make_test_cfg(mode="sim")
    notifier = MagicMock(enabled=True)

    with (
        patch("librae.orchestration.live._build_adapter", return_value=MagicMock()),
        patch("librae.orchestration.live._build_state_store") as build_state_store,
        patch("librae.orchestration.live._build_notifier", return_value=notifier) as build_notifier,
        patch("librae.orchestration.live._TimescaleCallbacks") as build_callbacks,
    ):
        trader = build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=config,
            database_enabled=False,
            telegram_config={"enabled": True},
        )

    build_notifier.assert_called_once_with({"enabled": True})
    build_state_store.assert_not_called()
    build_callbacks.assert_not_called()
    assert trader._alerts._notifier is notifier


def test_factory_builds_external_data_adapter() -> None:
    config = make_test_cfg(
        mode="sim",
        data_source="vendor_feed",
        instrument_overrides={
            "BTCUSDT": {
                "data_adapter": "vendor_plugin",
                "data_source": "vendor_feed",
                "currency": "USDT",
                "instrument_type": "spot",
                "venue_symbol": "BTC/USDT",
            }
        },
    )
    adapter = MagicMock()
    factory = MagicMock(return_value=adapter)

    trader = build_live_trader(
        MagicMock(),
        lambda frame: frame,
        config=config,
        database_enabled=False,
        adapter_factories={"vendor_plugin": factory},
    )

    factory.assert_called_once_with(trading=False)
    assert trader._fetchers


def test_build_adapter_selects_binanceusdm_for_non_spot_instrument_type() -> None:
    mock_exchange = MagicMock()
    with patch("librae.brokers.crypto_adapter._require_ccxt") as mock_require_ccxt:
        mock_require_ccxt.return_value = MagicMock(
            binanceusdm=MagicMock(return_value=mock_exchange)
        )
        adapter = _build_adapter("crypto", trading=False, instrument_type="contract_perpetual")

    assert adapter._exchange_id == "binanceusdm"


def test_build_adapter_selects_spot_binance_by_default() -> None:
    mock_exchange = MagicMock()
    with patch("librae.brokers.crypto_adapter._require_ccxt") as mock_require_ccxt:
        mock_require_ccxt.return_value = MagicMock(binance=MagicMock(return_value=mock_exchange))
        spot_adapter = _build_adapter("crypto", trading=False, instrument_type="spot")
        omitted_adapter = _build_adapter("crypto", trading=False)

    assert spot_adapter._exchange_id == "binance"
    assert omitted_adapter._exchange_id == "binance"


def test_build_adapter_reads_credentials_even_when_not_trading() -> None:
    """Borrow rates sit behind a signed endpoint, and reading one is not
    placing an order — sim must be able to use credentials the operator
    explicitly supplied, or it silently stops charging shorts."""
    binance = MagicMock(return_value=MagicMock())
    with (
        patch("librae.brokers.crypto_adapter._require_ccxt") as mock_require_ccxt,
        patch.dict(
            os.environ,
            {"BINANCE_API_KEY": "key-from-env", "BINANCE_API_SECRET": "secret-from-env"},
        ),
    ):
        mock_require_ccxt.return_value = MagicMock(binance=binance)
        _build_adapter("crypto", trading=False, instrument_type="spot")

    assert binance.call_args[0][0]["apiKey"] == "key-from-env"


def test_build_adapter_stays_read_only_without_credentials_in_the_environment() -> None:
    binance = MagicMock(return_value=MagicMock())
    with (
        patch("librae.brokers.crypto_adapter._require_ccxt") as mock_require_ccxt,
        patch.dict(os.environ, {}, clear=True),
    ):
        mock_require_ccxt.return_value = MagicMock(binance=binance)
        _build_adapter("crypto", trading=False, instrument_type="spot")

    assert "apiKey" not in binance.call_args[0][0]


def _build_shioaji_adapter(*, trading: bool) -> tuple[object, MagicMock]:
    mock_api = MagicMock()
    with (
        patch(
            "librae.brokers.shioaji_adapter._require_shioaji",
            return_value=MagicMock(Shioaji=MagicMock(return_value=mock_api)),
        ),
        patch.dict(
            os.environ,
            {
                "SHIOAJI_API_KEY": "k",
                "SHIOAJI_SECRET_KEY": "s",
                "SHIOAJI_PERSON_ID": "p",
                "SHIOAJI_CA_PATH": "/path/to/ca",
                "SHIOAJI_CA_PASSWORD": "pw",
            },
            clear=True,
        ),
    ):
        return _build_adapter("shioaji", trading=trading), mock_api


def _place_shioaji_order(adapter: object) -> dict:
    adapter._resolve_contract = MagicMock(
        return_value=SimpleNamespace(security_type="FUT", code="TXFR1", target_code="TXF202608")
    )
    with patch("librae.brokers.shioaji_adapter._require_shioaji", return_value=MagicMock()):
        return adapter.place_order(
            {
                "symbol": "TXFR1",
                "side": "buy",
                "quantity": 1,
                "order_type": "market",
                "time_in_force": "ioc",
                "position_effect": "open",
                "continuous_alias": True,
            }
        )


def test_build_adapter_gives_the_shioaji_order_adapter_its_certificate() -> None:
    adapter, mock_api = _build_shioaji_adapter(trading=True)

    mock_api.activate_ca.assert_called_once()
    _place_shioaji_order(adapter)
    mock_api.place_order.assert_called_once()


def test_build_adapter_keeps_a_data_only_shioaji_adapter_off_the_certificate() -> None:
    adapter, mock_api = _build_shioaji_adapter(trading=False)

    mock_api.activate_ca.assert_not_called()
    with pytest.raises(NotImplementedError, match="read-only"):
        _place_shioaji_order(adapter)


def test_data_adapters_are_not_shared_across_differing_instrument_types() -> None:
    """Same data_adapter/data_source but different instrument_type (spot vs
    perpetual) must not reuse one cached adapter instance — they need
    different CCXT exchange ids (see _build_adapter)."""
    config = make_test_cfg(
        mode="sim",
        symbols=["BTCUSDT", "BTCUSDT_PERP"],
        symbol_cost_overrides={"BTCUSDT_PERP": {"multiplier": 1.0}},
        instrument_overrides={
            "BTCUSDT_PERP": {
                "data_adapter": "crypto",
                "data_source": "binance_spot",
                "instrument_type": "contract_perpetual",
                "margin": FULL_MARGIN_DECLARATION,
                "currency": "USDT",
                "calendar_id": "24/7",
            }
        },
    )
    spot_adapter = MagicMock()
    perp_adapter = MagicMock()

    with patch(
        "librae.orchestration.live._build_adapter",
        side_effect=[spot_adapter, perp_adapter],
    ) as build_adapter:
        build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=config,
            database_enabled=False,
        )

    assert build_adapter.call_count == 2
    instrument_types = {call.kwargs["instrument_type"] for call in build_adapter.call_args_list}
    assert instrument_types == {"spot", "contract_perpetual"}


def test_factory_rejects_different_live_brokers_before_building_adapters() -> None:
    config = make_test_cfg(
        mode="live",
        broker=None,
        symbols=["BTCUSDT", "ETHUSDT"],
        symbol_cost_overrides={"ETHUSDT": {"multiplier": 1.0}},
        instrument_overrides={
            "BTCUSDT": {"broker": "binance"},
            "ETHUSDT": {
                "broker": "shioaji",
                "data_adapter": "crypto",
                "instrument_type": "spot",
                "currency": "USDT",
                "security_type": "STK",
            },
        },
    )

    with (
        patch("librae.orchestration.live._build_adapter") as build_adapter,
        pytest.raises(ValueError, match="requires one execution broker"),
    ):
        build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=config,
            database_enabled=False,
            state_store=MemoryLiveStateStore(),
            runtime_revision="test-runtime",
        )

    build_adapter.assert_not_called()


def test_factory_rejects_mixed_binance_products_before_building_adapters() -> None:
    config = make_test_cfg(
        mode="live",
        broker="binance",
        symbols=["BTCUSDT", "BTCUSDT_PERP"],
        data_source="multi",
        symbol_cost_overrides={"BTCUSDT_PERP": {"multiplier": 1.0}},
        instrument_overrides={
            "BTCUSDT_PERP": {
                "data_adapter": "crypto",
                "data_source": "binance_futures_continuous",
                "venue_symbol": "BTC/USDT:USDT",
                "instrument_type": "contract_perpetual",
                "margin": FULL_MARGIN_DECLARATION,
                "currency": "USDT",
            }
        },
    )

    with (
        patch("librae.orchestration.live._build_adapter") as build_adapter,
        pytest.raises(ValueError, match="incompatible venues"),
    ):
        build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=config,
            database_enabled=False,
            state_store=MemoryLiveStateStore(),
            runtime_revision="test-runtime",
        )

    build_adapter.assert_not_called()


@pytest.mark.usefixtures("live_halt_file")
def test_factory_keys_binance_order_adapter_by_execution_venue() -> None:
    config = make_test_cfg(
        mode="live",
        broker="binance",
        symbols=["BTC_PERP", "ETH_PERP"],
        data_source="vendor_feed",
        symbol_cost_overrides={
            "BTC_PERP": {"multiplier": 1.0},
            "ETH_PERP": {"multiplier": 1.0},
        },
        instrument_overrides={
            symbol: {
                "data_adapter": "vendor_plugin",
                "instrument_type": "contract_perpetual",
                "margin": FULL_MARGIN_DECLARATION,
                "currency": "USDT",
                "calendar_id": "24/7",
            }
            for symbol in ("BTC_PERP", "ETH_PERP")
        },
    )
    data_adapter = MagicMock()
    order_adapter = _execution_adapter()

    with patch(
        "librae.orchestration.live._build_adapter",
        side_effect=[data_adapter, order_adapter],
    ) as build_adapter:
        trader = build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=config,
            database_enabled=False,
            adapter_factories={"vendor_plugin": MagicMock()},
            state_store=MemoryLiveStateStore(restart_durable_for_tests=True),
            runtime_revision="test-runtime",
        )

    assert build_adapter.call_count == 2
    order_call = build_adapter.call_args_list[1]
    assert order_call.args == ("binance",)
    assert order_call.kwargs["trading"] is True
    assert order_call.kwargs["instrument_type"] == "contract_perpetual"
    assert trader._executor.get_order_adapter("BTC_PERP") is order_adapter
    assert trader._executor.get_order_adapter("ETH_PERP") is order_adapter


@pytest.mark.usefixtures("live_halt_file")
def test_live_execution_allows_independent_market_data_sources() -> None:
    config = make_test_cfg(
        mode="live",
        broker="binance",
        symbols=["BTC", "ETH"],
        data_source="multi",
        symbol_cost_overrides={
            "BTC": {"multiplier": 1.0},
            "ETH": {"multiplier": 1.0},
        },
        instrument_overrides={
            "BTC": {
                "data_adapter": "feed_a",
                "data_source": "source_a",
                "instrument_type": "spot",
                "currency": "USDT",
                "calendar_id": "24/7",
            },
            "ETH": {
                "data_adapter": "feed_b",
                "data_source": "source_b",
                "instrument_type": "spot",
                "currency": "USDT",
                "calendar_id": "24/7",
            },
        },
    )
    first_feed = MagicMock()
    second_feed = MagicMock()
    order_adapter = _execution_adapter()
    factories = {
        "feed_a": MagicMock(return_value=first_feed),
        "feed_b": MagicMock(return_value=second_feed),
        "binance": MagicMock(return_value=order_adapter),
    }

    trader = build_live_trader(
        MagicMock(),
        lambda frame: frame,
        config=config,
        database_enabled=False,
        adapter_factories=factories,
        state_store=MemoryLiveStateStore(restart_durable_for_tests=True),
        runtime_revision="test-runtime",
    )

    factories["feed_a"].assert_called_once_with(trading=False)
    factories["feed_b"].assert_called_once_with(trading=False)
    factories["binance"].assert_called_once_with(trading=True)
    assert trader._executor.get_order_adapter("BTC") is order_adapter
    assert trader._executor.get_order_adapter("ETH") is order_adapter


def _build_vendor_live_trader():
    config = make_test_cfg(
        mode="live",
        broker="vendor_plugin",
        data_source="vendor_feed",
        instrument_overrides={
            "BTCUSDT": {
                "data_adapter": "vendor_plugin",
                "data_source": "vendor_feed",
                "currency": "USDT",
                "instrument_type": "spot",
                "venue_symbol": "BTC/USDT",
            }
        },
    )
    adapter = _execution_adapter()
    factory = MagicMock(return_value=adapter)

    trader = build_live_trader(
        MagicMock(),
        lambda frame: frame,
        config=config,
        database_enabled=False,
        adapter_factories={"vendor_plugin": factory},
        state_store=MemoryLiveStateStore(restart_durable_for_tests=True),
        runtime_revision="test-runtime",
    )
    return trader, factory, adapter


def test_factory_reuses_external_adapter_for_live_orders(live_halt_file: Path) -> None:
    trader, factory, adapter = _build_vendor_live_trader()

    factory.assert_called_once_with(trading=True)
    assert trader._executor.get_order_adapter("BTCUSDT") is adapter
    assert trader._halt_file == live_halt_file


def test_live_factory_refuses_a_deployment_without_a_halt_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LIBRAE_HALT_FILE", raising=False)

    with pytest.raises(ValueError, match="LIBRAE_HALT_FILE"):
        _build_vendor_live_trader()


def test_data_adapter_overrides_injects_per_symbol_instance_directly() -> None:
    config = make_test_cfg(mode="sim")
    override_adapter = MagicMock()
    override_adapter.fetch_ohlcv.return_value = pd.DataFrame(
        columns=["ts", "open", "high", "low", "close", "volume"]
    )

    with patch("librae.orchestration.live._build_adapter") as build_adapter:
        trader = build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=config,
            database_enabled=False,
            data_adapter_overrides={"BTCUSDT": override_adapter},
        )

    build_adapter.assert_not_called()
    trader._fetchers["BTCUSDT"]("BTCUSDT", "1h", 10)
    override_adapter.fetch_ohlcv.assert_called_once()


def test_data_adapter_overrides_rejects_unknown_symbol() -> None:
    config = make_test_cfg(mode="sim")

    with (
        patch("librae.orchestration.live._build_adapter") as build_adapter,
        pytest.raises(ValueError, match="unknown symbols"),
    ):
        build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=config,
            database_enabled=False,
            data_adapter_overrides={"NOT_A_SYMBOL": MagicMock()},
        )

    build_adapter.assert_not_called()


def test_factory_rejects_missing_live_revision_before_building_adapters() -> None:
    config = make_test_cfg(mode="live")

    with (
        patch("librae.orchestration.live._build_adapter") as build_adapter,
        pytest.raises(ValueError, match="runtime_revision"),
    ):
        build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=config,
            state_store=MemoryLiveStateStore(),
        )

    build_adapter.assert_not_called()


def test_factory_accepts_injected_notifier_and_state_store() -> None:
    config = make_test_cfg(mode="sim")
    adapter = MagicMock()
    notifier = MagicMock(enabled=True)
    state_store = MemoryLiveStateStore()

    trader = build_live_trader(
        MagicMock(),
        lambda frame: frame,
        config=config,
        database_enabled=False,
        adapter_factories={"crypto": MagicMock(return_value=adapter)},
        notifier=notifier,
        state_store=state_store,
    )

    assert trader._alerts._notifier is notifier
    assert trader._state_store is state_store


def test_factory_rejects_two_notifier_sources() -> None:
    config = make_test_cfg(mode="sim")

    with pytest.raises(ValueError, match="notifier or configure Telegram"):
        build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=config,
            database_enabled=False,
            notifier=MagicMock(),
            telegram_config={"enabled": True},
        )


def test_timescale_callbacks_writes_trade_event() -> None:
    """asdict(PositionEvent) must match write_trade_event's real signature —
    autospec enforces this; a plain MagicMock would hide a mismatch since
    _write() swallows the resulting TypeError as a logged DB failure."""
    config = make_test_cfg(mode="sim")
    callbacks = _TimescaleCallbacks(config, {"BTCUSDT": resolve_symbol(config, "BTCUSDT")}, None)
    callbacks._run_id = "run-1"
    ts = datetime.now(UTC)

    from librae.core.executor import PositionEvent

    event = PositionEvent(
        ts=ts,
        symbol="BTCUSDT",
        side="long",
        event_type="close",
        fill_quantity=1.0,
        price=100.0,
        entry_price=90.0,
        remaining_quantity=0.0,
        notional=100.0,
        commission=0.1,
        slippage=0.05,
        tax=0.0,
        realized_pnl=10.0,
        net_return=11.1,
        entry_at=ts,
        periods_held=3,
        reason="take_profit",
        entry_commission=0.1,
        entry_slippage=0.05,
        entry_tax=0.0,
        group_id="grp-1",
        time_in_force="day",
        initial_margin=0.0,
        leverage=None,
    )

    with patch("librae.db.timescale_writer.write_trade_event", autospec=True) as write:
        callbacks.on_position_event(event, sequence=1)

    assert callbacks._failures.get("write_trade_event", 0) == 0
    write.assert_called_once()
    assert write.call_args.kwargs["group_id"] == "grp-1"
    assert write.call_args.kwargs["time_in_force"] == "day"
    assert write.call_args.kwargs["initial_margin"] == 0.0


def test_timescale_callbacks_bound_each_write_on_the_loop() -> None:
    """A hung statement would otherwise stall the loop, halts included."""
    import librae.db as db

    config = make_test_cfg(mode="sim")
    callbacks = _TimescaleCallbacks(config, {"BTCUSDT": resolve_symbol(config, "BTCUSDT")}, None)
    bounded: list[bool] = []

    with patch("librae.db.timescale_writer.update_heartbeat", autospec=True) as write:
        write.side_effect = lambda *args, **kwargs: bounded.append(db._bounded.get())
        callbacks.on_heartbeat("run-1")

    assert bounded == [True]
    assert db._bounded.get() is False


def test_timescale_callbacks_record_a_stop_as_one_bounded_write() -> None:
    import librae.db as db

    config = make_test_cfg(mode="sim")
    callbacks = _TimescaleCallbacks(config, {"BTCUSDT": resolve_symbol(config, "BTCUSDT")}, None)
    bounded: list[bool] = []

    with patch("librae.db.timescale_writer.update_stopped_at", autospec=True) as write:
        write.side_effect = lambda *args, **kwargs: bounded.append(db._bounded.get())
        callbacks.on_stop("run-1")

    write.assert_called_once_with("run-1")
    assert bounded == [True]


def test_timescale_callbacks_leave_the_kpi_refresh_reads_unbounded() -> None:
    """Its reads cover the whole run, so a long run may exceed the bound. A run
    that is not the registered one has ended."""
    import librae.db as db

    config = make_test_cfg(mode="sim")
    callbacks = _TimescaleCallbacks(config, {"BTCUSDT": resolve_symbol(config, "BTCUSDT")}, None)
    bounded: list[bool] = []

    with patch("librae.db.timescale_writer.refresh_performance", autospec=True) as refresh:
        refresh.side_effect = lambda *args, **kwargs: bounded.append(db._bounded.get())
        callbacks._run_id = "run-2"
        callbacks.on_performance("run-1", config.account_id)
        callbacks.on_performance("run-2", config.account_id)

    assert bounded == [False, False]
    assert [call.kwargs["ended"] for call in refresh.call_args_list] == [True, False]


def test_register_run_seeds_zero_baseline_strategy_performance() -> None:
    """Without this seed row, strategy_performance has no row at all until
    the first close/reduce (on_performance is dirty-flag gated — see
    live/engine.py), so Total Return/Max Drawdown/Sharpe show "No data"
    next to an already-live Unrealized P&L. register_run() must seed a
    $0/0.0% baseline instead."""
    config = make_test_cfg(mode="sim", initial_balance=50_000.0)
    callbacks = _TimescaleCallbacks(
        config,
        {"BTCUSDT": resolve_symbol(config, "BTCUSDT")},
        None,
    )

    with (
        patch("librae.db.timescale_writer.write_run_metadata", autospec=True),
        patch("librae.db.timescale_writer.write_strategy_performance", autospec=True) as write_perf,
    ):
        callbacks.register_run("run-1")

    write_perf.assert_called_once()
    kwargs = write_perf.call_args.kwargs
    assert kwargs["run_id"] == "run-1"
    assert kwargs["initial_cash"] == kwargs["final_equity"] == 50_000.0
    assert kwargs["net_pnl"] == 0.0
    assert kwargs["metrics"].total_return == 0.0
    # A restored run registers again; its computed KPIs must survive that.
    assert kwargs["if_absent"] is True


def test_register_run_persists_poll_seconds_for_runtime_health() -> None:
    config = make_test_cfg(mode="sim", poll_seconds=17, session_mode="regular")
    callbacks = _TimescaleCallbacks(
        config,
        {"BTCUSDT": resolve_symbol(config, "BTCUSDT")},
        None,
    )

    with (
        patch("librae.db.timescale_writer.write_run_metadata", autospec=True) as write_run,
        patch("librae.db.timescale_writer.write_strategy_performance", autospec=True),
    ):
        callbacks.register_run("run-1")

    assert write_run.call_args.kwargs["poll_seconds"] == 17
    assert write_run.call_args.kwargs["session_mode"] == "regular"
    subscription = write_run.call_args.kwargs["primary_subscriptions"][0]
    assert subscription.symbol == "BTCUSDT"
    assert subscription.calendar_id == "24/7"
    assert write_run.call_args.kwargs["config_hash"] == config.config_hash


def test_register_run_persists_the_description() -> None:
    config = make_test_cfg(mode="sim", description="Sells strength.\nCovers at the mean.")
    callbacks = _TimescaleCallbacks(
        config,
        {"BTCUSDT": resolve_symbol(config, "BTCUSDT")},
        None,
    )

    with (
        patch("librae.db.timescale_writer.write_run_metadata", autospec=True) as write_run,
        patch("librae.db.timescale_writer.write_strategy_performance", autospec=True),
    ):
        callbacks.register_run("run-1")

    assert write_run.call_args.kwargs["description"] == "Sells strength.\nCovers at the mean."


@pytest.mark.parametrize("runtime_revision", ["image-a", None])
def test_a_sim_registers_its_strategy_version_from_its_runtime_revision(
    runtime_revision,
) -> None:
    config = make_test_cfg(mode="sim")

    with (
        patch("librae.orchestration.live._build_adapter", return_value=MagicMock()),
        patch("librae.orchestration.live._build_notifier", return_value=None),
        patch("librae.db.timescale_writer.write_run_metadata", autospec=True) as write_run,
        patch("librae.db.timescale_writer.write_strategy_performance", autospec=True),
    ):
        build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=config,
            state_store=MemoryLiveStateStore(),
            runtime_revision=runtime_revision,
        )

    assert write_run.call_args.kwargs["version_settings"] == version_settings(config)
    assert write_run.call_args.kwargs["code_revision"] == runtime_revision


def test_a_live_run_registers_its_runtime_revision_as_its_code_revision() -> None:
    config = make_test_cfg(mode="live")
    callbacks = _TimescaleCallbacks(
        config,
        {"BTCUSDT": resolve_symbol(config, "BTCUSDT")},
        None,
        execution_identity=ExecutionIdentity("fixture", "paper", "fixture", "a" * 24),
        runtime_revision="image-a",
    )

    with (
        patch("librae.db.timescale_writer.write_run_metadata", autospec=True) as write_run,
        patch("librae.db.timescale_writer.write_strategy_performance", autospec=True),
    ):
        callbacks.register_run("run-1")

    assert write_run.call_args.kwargs["version_settings"] == version_settings(config)
    assert write_run.call_args.kwargs["code_revision"] == "image-a"


def test_register_run_persists_resolved_per_symbol_data_sources() -> None:
    config = make_test_cfg(
        data_source="multi",
        instrument_overrides={
            "BTCUSDT": {
                "data_source": "ibkr",
                "data_adapter": "ibkr",
                "instrument_type": "spot",
                "venue_symbol": "BTC/USDT",
                "security_type": "STK",
            }
        },
    )
    instruments = {"BTCUSDT": resolve_symbol(config, "BTCUSDT")}
    callbacks = _TimescaleCallbacks(config, instruments, None)

    with (
        patch("librae.db.timescale_writer.write_run_metadata", autospec=True) as write_run,
        patch("librae.db.timescale_writer.write_strategy_performance", autospec=True),
    ):
        callbacks.register_run("run-1")

    assert write_run.call_args.kwargs["data_source"] == "multi"
    assert write_run.call_args.kwargs["data_source_by_symbol"] == {"BTCUSDT": "ibkr"}


def test_live_bar_is_stored_under_the_run_with_both_clocks() -> None:
    """The row says which run saw the bar and when it received it; without
    the run the bars of every sim on one feed would be one series again."""
    config = make_test_cfg(mode="sim", session_mode="regular")
    callbacks = _TimescaleCallbacks(
        config,
        {"BTCUSDT": resolve_symbol(config, "BTCUSDT")},
        None,
    )
    callbacks._run_id = "run-1"

    with patch("librae.db.timescale_writer.write_run_bars", autospec=True) as write:
        callbacks.on_ohlcv(
            "BTCUSDT",
            "H1",
            {
                "open": 99.0,
                "high": 101.0,
                "low": 98.0,
                "close": 100.0,
                "volume": 10.0,
                "available_at": datetime(2025, 1, 1, 1, tzinfo=UTC),
                "observed_at": datetime(2025, 1, 1, 1, 0, 2, tzinfo=UTC),
            },
            datetime(2025, 1, 1, tzinfo=UTC),
        )

    run_id, subscription, frame = write.call_args.args
    assert run_id == "run-1"
    assert subscription.to_dict() == {
        "symbol": "BTCUSDT",
        "timeframe": "H1",
        "calendar_id": "24/7",
        "session_mode": "regular",
        "data_source": "binance_spot",
        "instrument_type": "spot",
    }
    assert frame["available_at"].iloc[0] == datetime(2025, 1, 1, 1, tzinfo=UTC)
    assert frame["observed_at"].iloc[0] == datetime(2025, 1, 1, 1, 0, 2, tzinfo=UTC)


def test_live_ohlcv_analytics_write_records_and_propagates() -> None:
    """This write is not best-effort.

    The sink declares durable delivery, and the engine reads a normal return
    as acknowledgement, so swallowing here would drop the row the queue exists
    to protect. The failure still counts toward the alert threshold, and the
    exception reaches the engine, which keeps the row queued and retries it.
    """
    config = make_test_cfg(mode="sim")
    callbacks = _TimescaleCallbacks(
        config,
        {"BTCUSDT": resolve_symbol(config, "BTCUSDT")},
        None,
    )

    with (
        patch(
            "librae.db.timescale_writer.write_run_bars",
            autospec=True,
            side_effect=RuntimeError("database unavailable"),
        ) as write,
        pytest.raises(RuntimeError, match="database unavailable"),
    ):
        callbacks.on_ohlcv(
            "BTCUSDT",
            "H1",
            {
                "open": 99.0,
                "high": 101.0,
                "low": 98.0,
                "close": 100.0,
                "volume": 10.0,
                "available_at": datetime(2025, 1, 1, 1, tzinfo=UTC),
            },
            datetime(2025, 1, 1, tzinfo=UTC),
        )

    write.assert_called_once()
    assert callbacks._failures["write_run_bars"] == 1


def test_a_batch_of_bars_is_one_write_with_every_clock() -> None:
    config = make_test_cfg(mode="sim")
    callbacks = _TimescaleCallbacks(
        config,
        {"BTCUSDT": resolve_symbol(config, "BTCUSDT")},
        None,
    )
    callbacks._run_id = "run-1"
    bars = [
        (
            datetime(2025, 1, 1, hour, tzinfo=UTC),
            {
                "open": 99.0,
                "high": 101.0,
                "low": 98.0,
                "close": 100.0 + hour,
                "volume": 10.0,
                "available_at": datetime(2025, 1, 1, hour + 1, tzinfo=UTC),
                "observed_at": datetime(2025, 1, 1, 6, 0, 3, tzinfo=UTC),
            },
        )
        for hour in range(5)
    ]

    with patch("librae.db.timescale_writer.write_run_bars", autospec=True) as write:
        callbacks.on_ohlcv_batch("BTCUSDT", "H1", bars)

    write.assert_called_once()
    run_id, _subscription, frame = write.call_args.args
    assert run_id == "run-1"
    assert frame["close"].tolist() == [100.0, 101.0, 102.0, 103.0, 104.0]
    assert frame["observed_at"].nunique() == 1
    assert frame.index.tolist() == [ts for ts, _bar in bars]


def test_one_misstamped_bar_does_not_cost_the_rest_of_a_batch() -> None:
    """The writer refuses a whole batch for one bad stamp, and a batch can be
    a decision's whole window; the good bars are written without it."""
    config = make_test_cfg(mode="sim")
    callbacks, alerts = _alerting_callbacks(config)
    callbacks._run_id = "run-1"
    bar = {"open": 99.0, "high": 101.0, "low": 98.0, "close": 100.0, "volume": 10.0}
    stamps = [
        datetime(2025, 1, 1, 0, tzinfo=UTC),
        datetime(2025, 1, 1, 1, 30, tzinfo=UTC),  # not an H1 bar start
        datetime(2025, 1, 1, 3, tzinfo=UTC),
    ]
    written: list[list[datetime]] = []

    def record(_cur, _sql, rows, **_kwargs):
        written.append([row[0] for row in rows])
        return [(1,)] * len(rows)

    with (
        patch("librae.db.timescale_writer.get_conn"),
        patch("librae.db.timescale_writer.psycopg2.extras.execute_values", side_effect=record),
    ):
        callbacks.on_ohlcv_batch("BTCUSDT", "H1", [(ts, dict(bar)) for ts in stamps])

    assert written == [[stamps[0], stamps[2]]]
    assert [alert["kind"] for alert in alerts] == ["bar_rejected"]


def test_failing_bar_writes_alert_once_per_streak_and_never_stop_propagating() -> None:
    """The engine keeps each refused row queued, so every failure must reach
    it; the person needs one alert for the outage, not one per bar."""
    config = make_test_cfg(mode="sim")
    callbacks, alerts = _alerting_callbacks(config)
    bar = {"open": 99.0, "high": 101.0, "low": 98.0, "close": 100.0, "volume": 10.0}

    with patch(
        "librae.db.timescale_writer.write_run_bars",
        autospec=True,
        side_effect=RuntimeError("database unavailable"),
    ):
        for hour in range(5):
            with pytest.raises(RuntimeError, match="database unavailable"):
                callbacks.on_ohlcv("BTCUSDT", "H1", bar, datetime(2025, 1, 1, hour, tzinfo=UTC))

    assert [alert["kind"] for alert in alerts] == ["store_write_failing"]
    assert alerts[0]["message"].startswith("write_run_bars: 3 failures in a row")
    assert callbacks._failures["write_run_bars"] == 5


def test_live_ohlcv_bar_with_a_rejected_timestamp_is_alerted_and_acknowledged() -> None:
    """No retry fixes a timestamp, and the delivery queue is ordered: a row
    the writer refuses for its timestamp must not hold back the rows behind
    it, so the sink alerts and returns instead of propagating."""
    from librae.core.market_data import BarTimestampError

    config = make_test_cfg(mode="sim")
    callbacks, alerts = _alerting_callbacks(config)

    with patch(
        "librae.db.timescale_writer.write_run_bars",
        autospec=True,
        side_effect=BarTimestampError("1 of 1 timestamps are not H1 bar starts"),
    ):
        callbacks.on_ohlcv(
            "BTCUSDT",
            "H1",
            {"open": 99.0, "high": 101.0, "low": 98.0, "close": 100.0, "volume": 10.0},
            datetime(2025, 1, 1, 0, 30, tzinfo=UTC),
        )

    [alert] = alerts
    assert alert["kind"] == "bar_rejected"
    assert "not H1 bar starts" in alert["message"]
    # The database did not fail, so this must not build toward "DB Write Failing".
    assert callbacks._failures.get("write_run_bars", 0) == 0


def test_live_ohlcv_bars_rejected_for_hours_record_once_and_resolve_once() -> None:
    """A feed that misstamps every bar is one problem, not one per bar: it is
    recorded at the first bar and resolved once its bars have been stored for
    an hour. A bad bar among good ones before then is the same problem."""
    from librae.core.market_data import BarTimestampError

    config = make_test_cfg(mode="sim")
    start = datetime(2025, 1, 1, tzinfo=UTC)
    now = [start]
    callbacks, alerts = _alerting_callbacks(config, clock=lambda: now[0])
    bar = {"open": 99.0, "high": 101.0, "low": 98.0, "close": 100.0, "volume": 10.0}

    with patch(
        "librae.db.timescale_writer.write_run_bars",
        autospec=True,
        side_effect=BarTimestampError("1 of 1 timestamps are not M1 bar starts"),
    ) as write:
        rejected = write.side_effect
        for minute in range(163):
            now[0] = start + timedelta(minutes=minute)
            write.side_effect = None if minute == 100 or minute >= 102 else rejected
            callbacks.on_ohlcv("BTCUSDT", "M1", bar, now[0])
            if minute == 161:
                assert len(alerts) == 1, "not yet clear for an hour"

    assert [(alert["kind"], alert["resolved"]) for alert in alerts] == [
        ("bar_rejected", False),
        ("bar_rejected", True),
    ]
    assert "not M1 bar starts" in alerts[0]["message"]
    assert "cleared after 1h 42m, seen 101 times" in alerts[1]["message"]


def test_timescale_callbacks_writes_runtime_event() -> None:
    config = make_test_cfg(mode="sim")
    callbacks = _TimescaleCallbacks(config, {"BTCUSDT": resolve_symbol(config, "BTCUSDT")}, None)
    callbacks._run_id = "run-1"
    ts = datetime.now(UTC)

    with patch("librae.db.timescale_writer.write_runtime_event", autospec=True) as write:
        from librae.core.executor import RuntimeEvent

        callbacks.on_runtime_event(RuntimeEvent(ts=ts, event_type="state_recovered", detail={}))

    write.assert_called_once_with(
        run_id="run-1",
        ts=ts,
        event_type="state_recovered",
        symbol=None,
        detail={},
    )


def test_a_continuing_run_does_not_start_without_its_link() -> None:
    """Any other runtime event is best-effort: a restart must not fail on one."""
    from librae.core.executor import RuntimeEvent

    config = make_test_cfg(mode="sim")
    callbacks, alerts = _alerting_callbacks(config)
    ts, link = datetime.now(UTC), {"continued_from": "run-1"}
    refused = RuntimeError("db down")
    with (
        patch("librae.db.timescale_writer.write_runtime_event", autospec=True, side_effect=refused),
        patch(
            "librae.db.timescale_writer.save_run_continuation", autospec=True, side_effect=refused
        ) as save,
    ):
        callbacks.on_runtime_event(RuntimeEvent(ts, "state_recovered"))
        assert alerts == []
        save.assert_not_called()
        with pytest.raises(RuntimeError, match="trading did not start"):
            callbacks.on_runtime_event(RuntimeEvent(ts, "state_recovered", detail=link))

    save.assert_called_once_with(
        run_id=callbacks._run_id,
        ts=ts,
        detail=link,
        account_id=config.account_id,
        currency=config.account.currency,
        strategy_name=config.strategy_name,
    )
    assert [alert["kind"] for alert in alerts] == ["startup_failed"]


def test_timescale_callbacks_store_a_signals_inputs() -> None:
    config = make_test_cfg(mode="sim")
    callbacks = _TimescaleCallbacks(config, {"BTCUSDT": resolve_symbol(config, "BTCUSDT")}, None)
    callbacks._run_id = "run-1"
    ts = datetime.now(UTC)

    with patch("librae.db.timescale_writer.write_signal_event", autospec=True) as write:
        callbacks.on_signal_outcome(
            "BTCUSDT", ts, -1.0, 100.0, signal_type="exit", inputs={"zscore": 2.1}
        )

    assert callbacks._failures.get("write_signal_event", 0) == 0
    write.assert_called_once()
    assert write.call_args.kwargs["signal_type"] == "exit"
    assert write.call_args.kwargs["inputs"] == {"zscore": 2.1}


def test_timescale_callbacks_alert_after_repeated_write_failures() -> None:
    config = make_test_cfg(mode="sim")
    callbacks, alerts = _alerting_callbacks(config)
    failing_write = MagicMock(side_effect=RuntimeError("db down"))
    failing_write.__name__ = "failing_write"
    succeeding = MagicMock()
    succeeding.__name__ = "failing_write"

    for _ in range(3):
        callbacks._write(failing_write)
    callbacks._write(succeeding)

    assert [(alert["kind"], alert["resolved"]) for alert in alerts] == [
        ("store_write_failing", False),
        ("store_write_failing", True),
    ]


def test_timescale_callbacks_track_failures_per_callback() -> None:
    """A different callback succeeding (e.g. equity_curve writes every bar)
    must not reset another callback's consecutive-failure streak (e.g.
    trade_event writes failing every time) — each is tracked independently."""
    config = make_test_cfg(mode="sim")
    callbacks, alerts = _alerting_callbacks(config)

    failing_write = MagicMock(side_effect=RuntimeError("db down"))
    failing_write.__name__ = "failing_write"
    succeeding_write = MagicMock()
    succeeding_write.__name__ = "succeeding_write"

    callbacks._write(failing_write)
    callbacks._write(succeeding_write)
    callbacks._write(failing_write)
    callbacks._write(succeeding_write)
    callbacks._write(failing_write)

    assert len(alerts) == 1
    assert callbacks._failures["failing_write"] == 3
    assert callbacks._failures["succeeding_write"] == 0


def test_timescale_callbacks_critical_write_alerts_on_first_failure() -> None:
    """Critical event writes alert immediately but remain best-effort."""
    config = make_test_cfg(mode="sim")
    callbacks, alerts = _alerting_callbacks(config)
    failing_write = MagicMock(side_effect=RuntimeError("db down"))
    failing_write.__name__ = "failing_write"

    callbacks._write(failing_write, critical=True)

    assert len(alerts) == 1
    assert callbacks._failures["failing_write"] == 1


def test_run_metadata_failure_stops_startup_and_reports_distinct_alert(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = make_test_cfg(mode="sim")
    callbacks, alerts = _alerting_callbacks(config)

    with (
        patch(
            "librae.db.timescale_writer.write_run_metadata",
            autospec=True,
            side_effect=RuntimeError("schema is stale"),
        ),
        patch("librae.db.timescale_writer.write_strategy_performance", autospec=True) as write_perf,
        caplog.at_level("ERROR", logger="librae.orchestration.live"),
        pytest.raises(RuntimeError, match=r"required run metadata.*trading did not start"),
    ):
        callbacks.register_run("run-1")

    write_perf.assert_not_called()
    [alert] = alerts
    assert alert["kind"] == "startup_failed"
    assert "trading did not start" in alert["message"]
    assert "trading will not start" in caplog.text


@pytest.mark.parametrize("notification_failure", ["enabled", "send"])
def test_notification_failure_cannot_mask_run_metadata_failure(
    notification_failure: str,
) -> None:
    class FailingNotifier:
        @property
        def enabled(self) -> bool:
            if notification_failure == "enabled":
                raise RuntimeError("enabled unavailable")
            return True

        def send_message(self, text: str, **_kwargs: object) -> None:
            raise RuntimeError("send unavailable")

    config = make_test_cfg(mode="sim")
    alerts = Alerts(FailingNotifier())
    callbacks = _TimescaleCallbacks(
        config,
        {"BTCUSDT": resolve_symbol(config, "BTCUSDT")},
        alerts,
    )
    database_error = RuntimeError("schema is stale")

    with (
        patch(
            "librae.db.timescale_writer.write_run_metadata",
            autospec=True,
            side_effect=database_error,
        ),
        patch("librae.db.timescale_writer.write_strategy_performance", autospec=True),
        pytest.raises(RuntimeError, match="required run metadata") as error,
    ):
        callbacks.register_run("run-1")
    alerts.close()

    assert error.value.__cause__ is database_error


def test_reference_factory_does_not_return_when_run_metadata_parent_is_missing() -> None:
    config = make_test_cfg(mode="sim")
    adapter = MagicMock()

    with (
        patch("librae.orchestration.live._build_adapter", return_value=adapter),
        patch("librae.orchestration.live._build_notifier", return_value=None),
        patch(
            "librae.db.timescale_writer.write_run_metadata",
            autospec=True,
            side_effect=RuntimeError("missing schema column"),
        ),
        patch("librae.db.timescale_writer.write_strategy_performance", autospec=True) as write_perf,
        pytest.raises(RuntimeError, match=r"required run metadata.*trading did not start"),
    ):
        build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=config,
            state_store=MemoryLiveStateStore(),
        )

    write_perf.assert_not_called()
    adapter.fetch_ohlcv.assert_not_called()


def test_a_start_failing_on_its_run_row_still_delivers_startup_failed() -> None:
    """The process exits right after, so the factory waits for the alert to go out."""

    class Recording:
        enabled = True

        def __init__(self) -> None:
            self.sent: list[tuple[str, str]] = []

        def send_message(self, text: str, *, audience: str, silent: bool) -> None:
            time.sleep(0.2)  # a network send: it lands only if someone waits
            self.sent.append((audience, text))

    notifier = Recording()
    with (
        patch("librae.orchestration.live._build_adapter", return_value=MagicMock()),
        patch("librae.orchestration.live._build_notifier", return_value=notifier),
        patch(
            "librae.db.timescale_writer.write_run_metadata",
            autospec=True,
            side_effect=RuntimeError("missing schema column"),
        ),
        patch("librae.db.timescale_writer.write_strategy_performance", autospec=True),
        pytest.raises(RuntimeError, match="trading did not start"),
    ):
        build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=make_test_cfg(mode="sim"),
            state_store=MemoryLiveStateStore(),
            telegram_config=None,
        )

    [(audience, text)] = notifier.sent
    assert audience == "ops"
    assert "<b>Startup Failed" in text.split("\n")[0]


class _Recording:
    enabled = True

    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []

    def send_message(self, text: str, *, audience: str, silent: bool) -> None:
        time.sleep(0.2)  # a network send: it lands only if someone waits
        self.sent.append((text, silent))


def _start_live(notifier, build_adapter) -> None:
    """Build a live trader whose adapters ``build_adapter`` stands in for."""
    with (
        patch("librae.orchestration.live._build_adapter", build_adapter),
        patch("librae.orchestration.live._build_notifier", return_value=notifier),
    ):
        build_live_trader(
            MagicMock(),
            lambda frame: frame,
            config=make_test_cfg(mode="live", broker="binance"),
            runtime_revision="test-runtime",
            database_enabled=False,
            state_store=MemoryLiveStateStore(),
            telegram_config=None,
        )


def _refused_login(*_args, **_kwargs):
    raise RuntimeError("login refused: SessionNotEstablished")


def test_a_start_whose_broker_login_fails_rings_startup_failed(monkeypatch, tmp_path) -> None:
    """A supervisor that keeps restarting a process failing at login would otherwise be silent."""
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    notifier = _Recording()

    with pytest.raises(RuntimeError, match="login refused"):
        _start_live(notifier, _refused_login)

    [(text, silent)] = notifier.sent
    assert "<b>Startup Failed" in text.split("\n")[0]
    assert "login refused: SessionNotEstablished" in text
    assert silent is False


def test_a_login_failing_on_every_restart_pushes_once_until_one_starts(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    notifier = _Recording()

    for _ in range(3):  # the supervisor's restarts
        with pytest.raises(RuntimeError, match="login refused"):
            _start_live(notifier, _refused_login)
    assert len(notifier.sent) == 1

    with suppress(Exception):  # the adapter starts; the rest of the start is not under test
        _start_live(notifier, MagicMock(return_value=_execution_adapter()))
    with pytest.raises(RuntimeError, match="login refused"):
        _start_live(notifier, _refused_login)
    assert len(notifier.sent) == 2


def test_a_data_adapter_starting_does_not_reopen_a_failing_order_adapters_pushes(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    notifier = _Recording()

    def data_starts_orders_refused(name, **_kwargs):
        if name == "shioaji":
            raise RuntimeError("login refused")
        return MagicMock()

    for _ in range(2):  # the supervisor's restarts
        with (
            patch("librae.orchestration.live._build_adapter", data_starts_orders_refused),
            patch("librae.orchestration.live._build_notifier", return_value=notifier),
            pytest.raises(RuntimeError, match="login refused"),
        ):
            build_live_trader(
                MagicMock(),
                lambda frame: frame,
                config=make_test_cfg(mode="live", broker="shioaji"),
                runtime_revision="test-runtime",
                database_enabled=False,
                state_store=MemoryLiveStateStore(),
            )

    assert len(notifier.sent) == 1


def test_an_alert_that_fails_to_fire_still_closes_its_sender(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))

    with (
        patch.object(Alerts, "fire", side_effect=ValueError("alert not composed")),
        patch.object(Alerts, "close", autospec=True) as close,
        pytest.raises(RuntimeError, match="login refused"),
    ):
        _start_live(_Recording(), _refused_login)

    close.assert_called_once()


def test_an_alert_that_cannot_be_sent_leaves_the_login_error(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))

    with (
        patch.object(Alerts, "bind", side_effect=ValueError("alert not composed")),
        pytest.raises(RuntimeError, match="login refused"),
    ):
        _start_live(_Recording(), _refused_login)


def test_timescale_callbacks_mark_financing_writes_critical() -> None:
    """Irreplaceable event writes must request immediate alerts."""
    config = make_test_cfg(mode="sim")
    callbacks = _TimescaleCallbacks(config, {"BTCUSDT": resolve_symbol(config, "BTCUSDT")}, None)
    callbacks._run_id = "run-1"

    with patch.object(callbacks, "_write") as write:
        from librae.core.financing import FinancingCashFlow

        callbacks.on_financing_cash_flow(
            FinancingCashFlow(
                ts=datetime.now(UTC),
                symbol="BTCUSDT",
                side="long",
                quantity=1.0,
                mark_price=100.0,
                multiplier=1.0,
                rate=0.0001,
                cash_flow=-0.01,
                group_id=None,
                entry_at=datetime.now(UTC),
            )
        )
    matching = [
        call
        for call in write.call_args_list
        if call.args[0].__name__ == "write_financing_cash_flow"
    ]
    assert len(matching) == 1
    assert matching[0].kwargs["critical"] is True


def test_timescale_callbacks_on_position_event_marks_write_trade_event_critical() -> None:
    config = make_test_cfg(mode="sim")
    callbacks = _TimescaleCallbacks(config, {"BTCUSDT": resolve_symbol(config, "BTCUSDT")}, None)
    callbacks._run_id = "run-1"

    from librae.core.executor import PositionEvent

    ts = datetime.now(UTC)
    event = PositionEvent(
        ts=ts,
        symbol="BTCUSDT",
        side="long",
        event_type="open",
        fill_quantity=1.0,
        price=100.0,
        entry_price=100.0,
        remaining_quantity=1.0,
        notional=100.0,
        commission=0.1,
        slippage=0.05,
        tax=0.0,
        realized_pnl=None,
        net_return=None,
        entry_at=ts,
        periods_held=0,
        reason="entry_signal",
        entry_commission=0.1,
        entry_slippage=0.05,
        entry_tax=0.0,
        group_id=None,
        time_in_force="day",
        initial_margin=100.0,
        leverage=1.0,
    )

    with patch.object(callbacks, "_write") as write:
        callbacks.on_position_event(event, sequence=1)

    assert write.call_args.args[0].__name__ == "write_trade_event"
    assert write.call_args.kwargs["critical"] is True
    # The engine retries only a sink that declares it and raises on failure.
    assert write.call_args.kwargs["propagate"] is True
    assert _TimescaleCallbacks.durable_position_event_delivery is True
