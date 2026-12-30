"""Deployment wiring for Librae's injected live engine."""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext, suppress
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import pandas as pd

from librae.config.symbols import resolve_symbol
from librae.core.cost_model import CostModel
from librae.core.market_data import BarTimestampError
from librae.core.run_config import execution_settings, version_settings
from librae.core.trading_calendar import bar_start_problem
from librae.core.utils import make_event_id
from librae.integrations import AdapterFactory
from librae.live.alerts import Alerts
from librae.live.engine import (
    LiveTrader,
    _read_market_data_source_capabilities,
    _resolve_effective_calendars_from_capabilities,
    _resolve_market_data_subscription_snapshot,
)
from librae.live.execution_identity import ExecutionIdentity, resolve_execution_identity
from librae.live.interfaces import Notifier
from librae.live.persistent_alerts import REPEAT_INTERVAL
from librae.live.state import normalize_runtime_revision

if TYPE_CHECKING:
    from librae.config.symbols import SymbolInfo
    from librae.core.executor import PositionEvent, RuntimeEvent
    from librae.core.financing import FinancingCashFlow
    from librae.core.market_data import BatchFeatureFn, MarketDataSubscription
    from librae.core.run_config import RunConfig
    from librae.core.strategy import SignalInputs, Strategy
    from librae.live.state import LiveStateStore

logger = logging.getLogger(__name__)

_DATA_ADAPTER_BY_BROKER = {
    "binance": "crypto",
    "shioaji": "shioaji",
}
_DB_FAILURE_ALERT_THRESHOLD = 3
# Version of what deploy/trade.sh relies on from a runner: the ready marker
# (LIBRAE_READY_FILE, LIBRAE_READY_TOKEN), the live halt file
# (LIBRAE_HALT_FILE), SIGUSR1/SIGUSR2 as halt and reset, the runner's
# --mode, --poll-seconds, --runtime-revision and --config, and for a backtest
# its --start, --end and --backtest-revision. A Librae without this constant
# speaks protocol 0. Bump it only when that contract changes, and raise the
# required protocol of the trade.sh subcommands that use the change with it
# (REQUIRED_DEPLOY_PROTOCOL for start and check-image,
# REQUIRED_BACKTEST_PROTOCOL for backtest).
DEPLOY_PROTOCOL = 1
_READY_FILE_ENV = "LIBRAE_READY_FILE"
_READY_TOKEN_ENV = "LIBRAE_READY_TOKEN"
# Where a live halt is written before it acts (LiveTrader's halt_file).
_HALT_FILE_ENV = "LIBRAE_HALT_FILE"
# The IANA time zone notifications show times in and schedule the weekly
# summary by.
_NOTIFY_TZ_ENV = "NOTIFY_TZ"

type _ExecutionRoute = tuple[str, str, str]


def _resolve_live_execution_routes(
    config: RunConfig,
    instruments: Mapping[str, SymbolInfo],
    factories: Mapping[str, AdapterFactory],
) -> dict[str, _ExecutionRoute]:
    """Resolve and validate the run's single execution-adapter route."""
    routes: dict[str, _ExecutionRoute] = {}
    for symbol, instrument in instruments.items():
        broker = config.broker_for(symbol)
        if broker is None:
            raise ValueError(
                f"live execution broker is not configured for {symbol!r}; "
                "set strategy.broker or instrument_overrides"
            )

        adapter_name = _DATA_ADAPTER_BY_BROKER.get(broker, broker)
        if adapter_name not in _DATA_ADAPTER_BY_BROKER.values() and broker not in factories:
            raise ValueError(f"unsupported execution broker: {broker!r}")

        # CCXT uses separate Binance clients for spot and USDS-margined
        # derivatives. Other built-in adapters use one client per account.
        venue = adapter_name
        if adapter_name == "crypto":
            venue = "binance" if instrument.instrument_type == "spot" else "binanceusdm"
        routes[symbol] = (broker, adapter_name, venue)

    unique_routes = set(routes.values())
    if len(unique_routes) > 1:
        brokers = {route[0] for route in unique_routes}
        if len(brokers) > 1:
            raise ValueError(
                "one live run owns one account and requires one execution broker "
                "(why: docs/decisions/2026-09-09-one-run-owns-one-execution-venue.md); "
                f"configured brokers: {sorted(brokers)}"
            )
        venues = sorted({route[2] for route in unique_routes})
        raise ValueError(
            "one live run requires one compatible execution adapter; "
            f"broker {next(iter(brokers))!r} resolves to incompatible venues: {venues}"
        )
    return routes


def _ready_callback_from_env() -> Callable[[str], None] | None:
    ready_file = os.environ.get(_READY_FILE_ENV)
    if not ready_file:
        return None
    path = Path(ready_file)
    ready_token = os.environ.get(_READY_TOKEN_ENV)

    def mark_ready(run_id: str) -> None:
        marker_parts = [run_id, uuid4().hex]
        if ready_token:
            marker_parts.insert(0, ready_token)
        path.write_text(":".join(marker_parts) + "\n", encoding="utf-8")

    return mark_ready


def _combine_ready_callbacks(
    callback: Callable[[str], None] | None,
) -> Callable[[str], None] | None:
    deployment_callback = _ready_callback_from_env()
    if callback is None:
        return deployment_callback
    if deployment_callback is None:
        return callback

    def notify_ready(run_id: str) -> None:
        callback(run_id)
        deployment_callback(run_id)

    return notify_ready


def _build_adapter(
    name: str,
    *,
    trading: bool,
    factories: Mapping[str, AdapterFactory] | None = None,
    instrument_type: str | None = None,
) -> object:
    """Construct one explicitly configured repository adapter.

    ``instrument_type`` picks the CCXT venue for crypto: Binance splits spot
    and USDS-margined contracts (spot/perpetual/dated futures) into separate
    exchange ids, so a contract symbol built against the default spot venue
    can't resolve its own market (e.g. ``BTC/USDT:USDT`` doesn't exist on
    ``ccxt.binance``).
    """
    factory = (factories or {}).get(name)
    if factory is not None:
        return factory(trading=trading)
    if name == "shioaji":
        from librae.brokers.shioaji_adapter import ShioajiAdapter

        return ShioajiAdapter(trading_enabled=trading)
    if name in ("crypto", "binance"):
        from librae.brokers.crypto_adapter import CryptoAdapter, CryptoCredentials

        exchange_id = "binance" if instrument_type in (None, "spot") else "binanceusdm"
        # Not gated on `trading`: some market data is behind a signed endpoint
        # (borrow rates), and reading one is not placing an order. from_env
        # leaves the keys empty when the environment has none, which is the
        # same read-only adapter as before -- so a deployment that passes
        # credentials gets the signed reads it asked for, and one that does
        # not keeps working on public data.
        credentials = CryptoCredentials.from_env("BINANCE", exchange_id=exchange_id)
        return CryptoAdapter(exchange_id=exchange_id, credentials=credentials)
    raise ValueError(f"unsupported adapter: {name!r}")


def _build_notifier(config: Mapping[str, object] | None) -> Notifier | None:
    """The reference Telegram notifier, on whenever the environment has a bot token and a chat.

    A deployment that leaves out its ``telegram:`` block still sends: the ops
    alerts the platform relies on, and the strategy chat unless the block
    says ``enabled: false``. Without a token, or a chat for either audience,
    there is none.
    """
    from librae.notifications.config import TelegramConfig
    from librae.notifications.telegram import TelegramAdapter, TelegramCredentials

    adapter = TelegramAdapter(
        config=TelegramConfig.from_dict(dict(config or {})),
        credentials=TelegramCredentials.from_env("TELEGRAM"),
    )
    return adapter if adapter.enabled else None


def _build_alerts(notifier: Notifier | None) -> Alerts:
    """One run's notifications, in the time zone the environment names.

    An unknown time zone name fails the start, rather than stamping every
    message in a zone nobody chose.
    """
    from zoneinfo import ZoneInfo

    return Alerts(
        notifier,
        timezone=ZoneInfo(os.environ.get(_NOTIFY_TZ_ENV) or "UTC"),
    )


def _startup_failed_marker(config: RunConfig, adapter: str) -> Path:
    """Where a run remembers its last **Startup Failed** push for ``adapter`` across restarts.

    The temp directory, which a supervisor's restart of the same container
    keeps (unverified on the deployed host); a new container starts over.
    """
    run = "\0".join((config.mode, config.account_id, config.strategy_name, adapter))
    digest = hashlib.sha256(run.encode()).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"librae-startup-failed-{digest}"


def _alert_adapter_failed(
    notifier: Notifier | None, config: RunConfig, name: str, error: Exception
) -> None:
    """Alert **Startup Failed** for an adapter that did not start, and wait for it to go out.

    Building one logs in to its broker, before the run's own alerts exist.
    The supervisor restarts a process that fails there, and while the cause
    lasts every start fails the same way: without this, positions and
    resting orders would go unwatched with nothing said. Such a loop pushes
    as a lasting problem repeats, at most once per ``REPEAT_INTERVAL``,
    until an adapter starts again. Nothing here raises, so the caller's
    error is the one that ends the start.
    """
    reason = (
        f"the {name} adapter did not start ({type(error).__name__}: {error}); "
        "trading did not start."
    )
    try:
        marker = _startup_failed_marker(config, name)
        try:
            pushed_ago = time.time() - marker.stat().st_mtime
        except OSError:
            pushed_ago = None
        if pushed_ago is not None and 0 <= pushed_ago < REPEAT_INTERVAL.total_seconds():
            logger.error(
                "Startup Failed, pushed %.0fs ago, not pushed again: %s", pushed_ago, reason
            )
            return
        alerts = _build_alerts(notifier)
        alerts.bind(
            strategy=config.strategy_name,
            account=config.account_id,
            live=config.mode == "live",
            currency=config.account.currency,
            clock=lambda: datetime.now(UTC),
            inhibited=lambda: False,
        )
        try:
            alerts.fire("startup_failed", reason, key=f"{name} not started")
        finally:
            alerts.close()
    except Exception:
        logger.exception("Startup Failed alert not sent: %s", reason)
        return
    try:
        marker.touch()
    except OSError:
        logger.warning("Startup Failed push not remembered; the next start pushes again")


def _build_state_store() -> object:
    try:
        from librae.db.timescale_state import TimescaleLiveStateStore
    except ModuleNotFoundError as exc:
        raise ModuleNotFoundError(
            "TimescaleDB persistence is enabled but its optional dependencies "
            "are unavailable. Install Librae's 'db' extra or disable repository "
            "database wiring."
        ) from exc
    return TimescaleLiveStateStore()


class _TimescaleCallbacks:
    """Reference DB sink; run identity is required, analytics are best-effort.

    ``_write`` runs on the trading loop, so it bounds each write's
    statements (``_bounded_statements``).
    """

    def __init__(
        self,
        config: RunConfig,
        instruments: dict[str, SymbolInfo],
        alerts: Alerts | None = None,
        subscriptions: Mapping[str, MarketDataSubscription] | None = None,
        execution_identity: ExecutionIdentity | None = None,
        runtime_revision: str | None = None,
    ) -> None:
        self._config = config
        self._instruments = instruments
        # The run's code revision: it versions the run (strategy_version).
        self._runtime_revision = runtime_revision
        self._alerts = alerts or Alerts()
        self._subscriptions = dict(subscriptions or {})
        self._execution_identity = execution_identity
        self._run_id = ""
        self._failures: dict[str, int] = {}

    def _write(
        self,
        callback: Callable[..., object],
        *args: object,
        critical: bool = False,
        propagate: bool = False,
        bounded: bool = True,
        **kwargs: object,
    ) -> None:
        """Run one best-effort DB write.

        ``bounded=False`` leaves the statement timeout to the callback, for
        reporting whose reads legitimately grow with the run.

        ``propagate=True`` re-raises after recording, for a caller that owns
        retry. Swallowing there would be read as acknowledgement and the work
        would be dropped, which is worse than the failure itself.

        ``critical=True`` alerts on the first failure instead of after
        ``_DB_FAILURE_ALERT_THRESHOLD`` consecutive ones — for per-event,
        irreplaceable writes such as a fill or funding payment, unlike a
        recoverable next-bar snapshot such as equity_curve. Run registration
        uses a separate fail-closed path because it is a foreign-key parent.
        """
        from librae.db import _bounded_statements

        name = callback.__name__
        try:
            with _bounded_statements() if bounded else nullcontext():
                callback(*args, **kwargs)
        except BarTimestampError:
            # Refused input, not a failing database: the caller handles it.
            raise
        except Exception as exc:
            failures = self._failures.get(name, 0) + 1
            self._failures[name] = failures
            logger.warning(
                "DB %s failed (%d consecutive): %s",
                name,
                failures,
                exc,
            )
            threshold = 1 if critical else _DB_FAILURE_ALERT_THRESHOLD
            if failures == threshold:
                self._alerts.fire(
                    "store_write_failing",
                    f"{name}: {failures} failures in a row ({type(exc).__name__}: {exc}); "
                    "trading continues.",
                    subject=name,
                    key=name.removeprefix("write_").replace("_", " "),
                )
            if propagate:
                raise
        else:
            if self._failures.get(name):
                self._alerts.resolve("store_write_failing", subject=name)
            self._failures[name] = 0

    def _write_required_run_metadata(
        self,
        callback: Callable[..., object],
        **kwargs: object,
    ) -> None:
        """Persist the foreign-key parent or stop construction before polling."""
        try:
            callback(**kwargs)
        except Exception as exc:
            logger.exception(
                "DB run registration failed for run_id=%s; trading will not start",
                self._run_id,
            )
            self._alerts.fire(
                "startup_failed",
                f"run metadata for {self._run_id} not stored ({type(exc).__name__}: {exc}); "
                "trading did not start.",
                key="run metadata not stored",
            )
            raise RuntimeError(
                f"required run metadata persistence failed for {self._run_id}; "
                "trading did not start"
            ) from exc

    def register_run(self, run_id: str) -> None:
        from librae.backtest.schema import StrategyMetrics
        from librae.core.market_data import subscription_from_instrument
        from librae.db.timescale_writer import write_run_metadata, write_strategy_performance

        self._run_id = run_id
        subscriptions = tuple(
            self._subscriptions.get(symbol)
            or subscription_from_instrument(
                self._instruments[symbol],
                timeframe=self._config.timeframe,
                session_mode=self._config.session_mode,
            )
            for symbol in self._config.symbols
        )
        self._write_required_run_metadata(
            write_run_metadata,
            run_id=run_id,
            strategy_name=self._config.strategy_name,
            symbols=self._config.symbols,
            timeframe=self._config.timeframe,
            mode=self._config.mode,
            started_at=datetime.now(tz=UTC),
            data_source=self._config.data_source,
            data_source_by_symbol={
                symbol: instrument.data_source for symbol, instrument in self._instruments.items()
            },
            session_mode=self._config.session_mode,
            primary_subscriptions=subscriptions,
            poll_seconds=self._config.runtime.poll_seconds,
            params=self._config.params,
            description=self._config.description,
            execution_policy=execution_settings(self._config.execution),
            risk_policy=asdict(self._config.risk),
            config_hash=self._config.config_hash,
            execution_identity=(
                self._execution_identity.to_dict() if self._execution_identity else None
            ),
            version_settings=version_settings(self._config),
            code_revision=self._runtime_revision,
        )
        # Seed a $0/0.0% baseline row up front — otherwise strategy_performance
        # has no row at all until the first close/reduce (on_performance is
        # dirty-flag gated, see live/engine.py), so every KPI panel sourced
        # from it (Total Return, Max Drawdown, Sharpe, ...) shows "No data"
        # next to an already-live Unrealized P&L, which reads as broken.
        # A restored run registers again and must keep the KPIs it has.
        # One that continues another opens with that one's equity instead, which
        # its link writes (save_run_continuation).
        self._write(
            write_strategy_performance,
            critical=True,
            if_absent=True,
            run_id=run_id,
            account_id=self._config.account_id,
            currency=self._config.account.currency,
            initial_cash=self._config.account.initial_cash,
            final_equity=self._config.account.initial_cash,
            net_pnl=0.0,
            metrics=StrategyMetrics(total_return=0.0, max_drawdown=0.0, trades=0),
        )

    def on_bar(
        self,
        run_id: str,
        ts: datetime,
        account_id: str,
        currency: str,
        equity: float,
        drawdown: float,
        period_return: float,
        gross_exposure: float,
        net_exposure: float,
        concentration: float,
        turnover: float,
    ) -> None:
        from librae.db.timescale_writer import write_equity_curve_point

        self._write(
            write_equity_curve_point,
            ts=ts,
            run_id=run_id,
            account_id=account_id,
            currency=currency,
            equity=equity,
            drawdown=drawdown,
            period_return=period_return,
            gross_exposure=gross_exposure,
            net_exposure=net_exposure,
            concentration=concentration,
            turnover=turnover,
            exposed=gross_exposure > 0,
            strategy_name=self._config.strategy_name,
        )

    # The engine queues each event until this returns and offers it again on
    # a later cycle, or a live one after a restart; write_trade_event ignores
    # an event_id it already holds.
    durable_position_event_delivery = True

    def on_position_event(self, event: PositionEvent, sequence: int) -> None:
        from librae.db.timescale_writer import write_trade_event

        fields = asdict(event)
        fields.update(
            event_id=make_event_id(self._run_id, sequence),
            run_id=self._run_id,
            strategy_name=self._config.strategy_name,
            mode=self._config.mode,
            timeframe=self._config.timeframe,
            account_id=self._config.account_id,
            currency=self._config.account.currency,
        )
        self._write(write_trade_event, critical=True, propagate=True, **fields)

    def on_financing_cash_flow(self, cash_flow: FinancingCashFlow) -> None:
        from librae.db.timescale_writer import write_financing_cash_flow

        self._write(
            write_financing_cash_flow,
            critical=True,
            run_id=self._run_id,
            account_id=self._config.account_id,
            currency=self._config.account.currency,
            ts=cash_flow.ts,
            symbol=cash_flow.symbol,
            kind=cash_flow.kind,
            side=cash_flow.side,
            quantity=cash_flow.quantity,
            mark_price=cash_flow.mark_price,
            multiplier=cash_flow.multiplier,
            rate=cash_flow.rate,
            cash_flow=cash_flow.cash_flow,
            group_id=cash_flow.group_id,
            entry_at=cash_flow.entry_at,
        )

    def on_runtime_event(self, event: RuntimeEvent) -> None:
        from librae.db.timescale_writer import save_run_continuation, write_runtime_event

        if "continued_from" in event.detail:
            # The only record that this run continues another: without it, the old
            # run's position reads as left open and this run's as from nowhere.
            self._write_required_run_metadata(
                save_run_continuation,
                run_id=self._run_id,
                ts=event.ts,
                detail=event.detail,
                account_id=self._config.account_id,
                currency=self._config.account.currency,
                strategy_name=self._config.strategy_name,
            )
            return
        self._write(
            write_runtime_event,
            run_id=self._run_id,
            ts=event.ts,
            event_type=event.event_type,
            symbol=event.symbol,
            detail=event.detail,
        )

    # The first-party persistence path opts into at-least-once delivery: the
    # engine queues each row in the checkpoint before offering it, and only
    # drops it once this returns. write_run_bars stores each row version once,
    # so a duplicate replay is a deterministic no-op.
    durable_ohlcv_delivery = True

    def on_ohlcv(
        self,
        symbol: str,
        timeframe: str,
        bar: dict[str, object],
        ts: datetime,
    ) -> None:
        self.on_ohlcv_batch(symbol, timeframe, [(ts, bar)])

    def on_ohlcv_batch(
        self,
        symbol: str,
        timeframe: str,
        bars: Sequence[tuple[datetime, dict[str, object]]],
    ) -> None:
        from librae.core.market_data import (
            AVAILABLE_AT_COLUMN,
            OBSERVED_AT_COLUMN,
            subscription_from_instrument,
        )
        from librae.db.timescale_writer import write_run_bars

        rows = []
        for ts, bar in bars:
            row = {
                "ts": ts,
                "open": bar["open"],
                "high": bar["high"],
                "low": bar["low"],
                "close": bar["close"],
                "volume": bar["volume"],
            }
            for clock in (AVAILABLE_AT_COLUMN, OBSERVED_AT_COLUMN):
                if clock in bar:
                    row[clock] = bar[clock]
            rows.append(row)
        frame = pd.DataFrame(rows).set_index("ts")
        instrument = self._instruments[symbol]
        subscription = self._subscriptions.get(symbol) or subscription_from_instrument(
            instrument,
            timeframe=timeframe,
            session_mode=self._config.session_mode,
        )
        # A failed write propagates: this sink declares durable delivery, and
        # the engine reads a normal return as acknowledgement, so swallowing it
        # would drop the row the queue exists to protect. A bar whose timestamp
        # the writer refuses is the exception: no retry fixes it, and the queue
        # is ordered, so holding it back would hold back every row behind it.
        # It is acknowledged after alerting, and does not count as the database
        # failing; in a batch the writer refuses all its bars. Trading does not
        # depend on the stored copy.
        try:
            self._write(
                write_run_bars,
                self._run_id,
                subscription,
                frame,
                propagate=True,
            )
        except BarTimestampError as exc:
            # Each error names its own bar; the problem is the feed's.
            self._alerts.fire(
                "bar_rejected",
                f"{exc}. Those bars were not stored; trading continues.",
                symbol=subscription.symbol,
                subject=subscription,
            )
            # The writer refuses a whole batch for one bad stamp; one stray bar
            # must not cost a decision window of good ones.
            accepted = [
                (ts, bar)
                for ts, bar in bars
                if bar_start_problem(
                    ts,
                    subscription.timeframe,
                    subscription.calendar_id,
                    session_mode=subscription.session_mode,
                )
                is None
            ]
            if accepted and len(accepted) < len(bars):
                self.on_ohlcv_batch(symbol, timeframe, accepted)
            return
        self._alerts.clear("bar_rejected", symbol=subscription.symbol, subject=subscription)

    def on_heartbeat(self, run_id: str) -> None:
        from librae.db.timescale_writer import update_heartbeat

        self._write(update_heartbeat, run_id)

    def on_stop(self, run_id: str) -> None:
        from librae.db.timescale_writer import update_stopped_at

        self._write(update_stopped_at, run_id)

    def on_signal_outcome(
        self,
        symbol: str,
        ts: datetime,
        signal_value: float,
        price: float,
        signal_type: str = "entry",
        inputs: SignalInputs | None = None,
    ) -> None:
        from librae.db.timescale_writer import write_signal_event

        self._write(
            write_signal_event,
            ts=ts,
            run_id=self._run_id,
            strategy_name=self._config.strategy_name,
            symbol=symbol,
            mode=self._config.mode,
            timeframe=self._config.timeframe,
            signal_value=signal_value,
            price=price,
            signal_type=signal_type,
            inputs=inputs,
        )

    def on_performance(self, run_id: str, account_id: str) -> None:
        from librae.db.timescale_writer import refresh_performance

        self._write(
            refresh_performance,
            run_id,
            account_id,
            config=self._config,
            ended=run_id != self._run_id,
            bounded=False,
        )


def build_live_trader(
    strategy_name: Strategy,
    feature_fn: Callable[[pd.DataFrame], pd.DataFrame] | None = None,
    *,
    config: RunConfig,
    batch_feature_fn: BatchFeatureFn | None = None,
    database_enabled: bool = True,
    telegram_config: Mapping[str, object] | None = None,
    notify: bool = True,
    adapter_factories: Mapping[str, AdapterFactory] | None = None,
    data_adapter_overrides: Mapping[str, object] | None = None,
    notifier: Notifier | None = None,
    state_store: LiveStateStore | None = None,
    runtime_revision: str | None = None,
    on_ready: Callable[[str], None] | None = None,
) -> LiveTrader:
    """Build a sim/live deployment from built-in or caller-registered factories.

    ``data_adapter_overrides`` injects a concrete market-data adapter
    instance for specific symbols directly, bypassing ``adapter_factories``
    (which resolves by adapter *type*, not per symbol) — for a symbol that
    needs a bespoke data source ``instrument_overrides``' ``data_adapter``
    type can't express.

    Without an injected ``notifier``, the reference Telegram notifier is on
    whenever the environment has a bot token and a chat, ``telegram_config``
    able to turn off only the strategy chat; ``notify=False`` sends nothing,
    as a dry run wants.

    A live run takes its halt file from ``LIBRAE_HALT_FILE``, which it
    requires.
    """
    if (feature_fn is None) == (batch_feature_fn is None):
        raise ValueError("exactly one of feature_fn and batch_feature_fn is required")
    resolved_runtime_revision = normalize_runtime_revision(
        runtime_revision,
        required=config.mode == "live",
    )
    factories = dict(adapter_factories or {})
    if notifier is not None and telegram_config:
        raise ValueError("inject notifier or configure Telegram, not both")
    if notifier is not None and not notify:
        raise ValueError("inject notifier or set notify=False, not both")
    resolved_notifier = notifier or (_build_notifier(telegram_config) if notify else None)
    cost_models = {
        symbol: CostModel.from_config(config, symbol=symbol) for symbol in config.symbols
    }
    instruments = {
        symbol: resolve_symbol(
            config,
            symbol,
            multiplier=cost_models[symbol].multiplier,
        )
        for symbol in config.symbols
    }
    execution_routes = (
        _resolve_live_execution_routes(config, instruments, factories)
        if config.mode == "live"
        else {}
    )

    overrides = dict(data_adapter_overrides or {})
    unknown_overrides = set(overrides) - set(instruments)
    if unknown_overrides:
        raise ValueError(f"data_adapter_overrides has unknown symbols: {sorted(unknown_overrides)}")
    override_capabilities = _read_market_data_source_capabilities(overrides)
    # Refuse a calendar conflict between the config and an injected source
    # before any adapter is constructed (and logs in).
    _resolve_effective_calendars_from_capabilities(instruments, override_capabilities)

    def start_adapter(name: str, *, trading: bool, instrument_type: str | None) -> object:
        try:
            adapter = _build_adapter(
                name, trading=trading, factories=factories, instrument_type=instrument_type
            )
        except Exception as exc:
            _alert_adapter_failed(resolved_notifier, config, name, exc)
            raise
        # A later failure is a new problem and pushes at once.
        with suppress(OSError):
            _startup_failed_marker(config, name).unlink(missing_ok=True)
        return adapter

    adapter_instances: dict[tuple[str, str, str], object] = {}
    data_adapters: dict[str, object] = {}
    for symbol, instrument in instruments.items():
        if symbol in overrides:
            data_adapters[symbol] = overrides[symbol]
            continue
        if instrument.data_adapter == "crypto" and instrument.continuous_alias:
            raise ValueError(
                f"{symbol!r} is a continuous crypto alias and is not directly orderable; "
                "configure a concrete venue_symbol or inject a custom adapter into LiveTrader"
            )
        broker = config.broker_for(symbol)
        trading = (
            config.mode == "live"
            and broker is not None
            and _DATA_ADAPTER_BY_BROKER.get(broker, broker) == instrument.data_adapter
        )
        key = (instrument.data_adapter, instrument.data_source, instrument.instrument_type)
        instance = adapter_instances.get(key)
        if instance is None:
            instance = start_adapter(
                instrument.data_adapter,
                trading=trading,
                instrument_type=instrument.instrument_type,
            )
            adapter_instances[key] = instance
        data_adapters[symbol] = instance

    registered_product_sources = {
        symbol: data_adapters[symbol]
        for symbol, instrument in instruments.items()
        if symbol not in overrides and instrument.data_adapter in factories
    }
    source_capabilities = {
        **override_capabilities,
        **_read_market_data_source_capabilities(registered_product_sources),
    }
    market_data_snapshot = _resolve_market_data_subscription_snapshot(
        config.timeframe,
        config.session_mode,
        instruments,
        source_capabilities,
        default_route_owners={
            symbol: instrument.data_adapter for symbol, instrument in instruments.items()
        },
    )

    order_adapters: dict[str, object] | None = None
    execution_identity: ExecutionIdentity | None = None
    if config.mode == "live":
        route_instances: dict[_ExecutionRoute, object] = {}
        order_adapters = {}
        for symbol, instrument in instruments.items():
            execution_route = execution_routes[symbol]
            broker, adapter_name, _venue = execution_route
            instance = route_instances.get(execution_route)
            if instance is None:
                data_instance = data_adapters[symbol]
                instance = (
                    data_instance
                    if adapter_name == instrument.data_adapter
                    else start_adapter(
                        broker,
                        trading=True,
                        instrument_type=instrument.instrument_type,
                    )
                )
                route_instances[execution_route] = instance
            order_adapters[symbol] = instance
        execution_identity = resolve_execution_identity(next(iter(order_adapters.values())))

    resolved_state_store = state_store
    if resolved_state_store is None and database_enabled:
        resolved_state_store = _build_state_store()
    # Built here, so the close below covers every failure after its sender starts.
    alerts = _build_alerts(resolved_notifier)
    try:
        callbacks = (
            _TimescaleCallbacks(
                config,
                instruments,
                alerts,
                market_data_snapshot.subscriptions,
                execution_identity,
                resolved_runtime_revision,
            )
            if database_enabled
            else None
        )
        trader = LiveTrader(
            strategy_name,
            feature_fn,
            config=config,
            batch_feature_fn=batch_feature_fn,
            adapter=data_adapters,
            order_adapter=order_adapters,
            cost_model=cost_models,
            alerts=alerts,
            state_store=resolved_state_store,
            runtime_revision=resolved_runtime_revision,
            execution_identity=execution_identity,
            on_bar=callbacks.on_bar if callbacks else None,
            on_position_event=callbacks.on_position_event if callbacks else None,
            on_ohlcv=callbacks.on_ohlcv if callbacks else None,
            on_ohlcv_batch=callbacks.on_ohlcv_batch if callbacks else None,
            on_heartbeat=callbacks.on_heartbeat if callbacks else None,
            on_stop=callbacks.on_stop if callbacks else None,
            on_signal_outcome=callbacks.on_signal_outcome if callbacks else None,
            on_financing_cash_flow=callbacks.on_financing_cash_flow if callbacks else None,
            on_runtime_event=callbacks.on_runtime_event if callbacks else None,
            on_performance=callbacks.on_performance if callbacks else None,
            on_ready=_combine_ready_callbacks(on_ready),
            # Must run before LiveTrader's own first checkpoint write, which a
            # durable state_store may reject until the run is registered (e.g. a
            # foreign key to a run-metadata table) — calling this only after
            # construction returns is too late, since __init__ already persisted.
            on_run_registered=callbacks.register_run if callbacks else None,
            _market_data_snapshot=market_data_snapshot,
            halt_file=(os.environ.get(_HALT_FILE_ENV) or None) if config.mode == "live" else None,
        )
    except BaseException:
        # A start that fails here never reaches run(), which closes them:
        # close now, so a Startup Failed alert goes out before the exit.
        alerts.close()
        raise
    return trader
