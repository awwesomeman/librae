"""A market data feed that stops advancing, and a fetcher whose session is lost.

The fake adapters here answer with the same last frame, or raise, as a
broker session that died does. Nothing in them is specific to one broker.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from librae.core.executor import REASON_DRAWDOWN_BREACH
from librae.core.run_config import AccountConfig, ExecutionPolicy
from librae.live.executor import BrokerUnavailableError
from librae.live.interfaces import BrokerSessionLostError
from librae.live.state import MemoryLiveStateStore, StateStoreUnavailableError

from tests.engine.live_factories import (
    _HoldStrategy,
    _test_cfg,
    capture_alerts,
    make_live_runner,
    make_live_trader,
)
from tests.engine.test_live_runner import _broker_report, _mock_order_adapter

LAST_BAR = datetime(2026, 12, 7, 12, 58, tzinfo=UTC)


def _minute_bars(last: datetime, n: int = 5) -> pd.DataFrame:
    ts = pd.date_range(end=pd.Timestamp(last), periods=n, freq="min", tz=UTC)
    prices = np.arange(100.0, 100.0 + n)
    return pd.DataFrame(
        {
            "ts": ts,
            "open": prices,
            "high": prices + 1.0,
            "low": prices - 1.0,
            "close": prices,
            "volume": np.full(n, 1000.0),
        }
    )


class _Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class _Feed:
    """Serves ``frame`` while ``error`` is None, else raises it."""

    def __init__(self, frame: pd.DataFrame) -> None:
        self.frame = frame
        self.error: Exception | None = None

    def __call__(self, *_args, **_kwargs) -> pd.DataFrame:
        if self.error is not None:
            raise self.error
        return self.frame.copy()


def _runner(clock: _Clock, fetcher, *, config=None, state_store=None):
    extra = {} if state_store is None else {"state_store": state_store}
    runner = make_live_runner(
        fetcher=fetcher, config=config or _test_cfg(timeframe="M1"), clock=clock, **extra
    )
    runner.STALE_DATA_TOLERANCE_BARS = 2
    alerts: list[dict] = []
    capture_alerts(runner, alerts)
    events = []
    runner._on_runtime_event = events.append
    return runner, alerts, events


def _seeded(clock: _Clock, *, config=None):
    """A runner whose feed served bars up to LAST_BAR on a fresh poll."""
    feed = _Feed(_minute_bars(LAST_BAR))
    clock.now = LAST_BAR + timedelta(minutes=1)
    runner, alerts, events = _runner(clock, feed, config=config)
    runner._poll_cycle()
    return runner, alerts, events, feed


def _titled(alerts: list[dict], title: str) -> list[dict]:
    """Alerts named ``title``, or ``name: SYMBOL`` for one symbol's."""
    name, _, symbol = title.partition(": ")
    return [
        alert
        for alert in alerts
        if alert["name"] == name and (not symbol or alert["symbol"] == symbol)
    ]


def _stale_events(events) -> list:
    return [event for event in events if event.detail.get("reason") == "market_data_stale"]


def _us_equity_cfg():
    return _test_cfg(
        symbols=["AAPL"],
        timeframe="M1",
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
    )


# Observation: the engine alerts and records a stall, whatever the adapter.


def test_a_feed_repeating_its_last_frame_is_alerted_and_recorded_once():
    clock = _Clock(LAST_BAR)
    runner, alerts, events, _feed = _seeded(clock)
    assert not _titled(alerts, "Stale Data")

    for minutes in (5, 6, 7):
        clock.now = LAST_BAR + timedelta(minutes=minutes)
        runner._poll_cycle()

    assert len(_titled(alerts, "Stale Data: BTCUSDT")) == 1
    [stale] = _stale_events(events)
    assert stale.event_type == "decision_skipped"
    assert stale.symbol == "BTCUSDT"
    assert stale.detail["latest_bar"] == LAST_BAR.isoformat()


def test_a_feed_that_recovers_alerts_and_records_its_next_stall_again():
    clock = _Clock(LAST_BAR)
    runner, alerts, events, feed = _seeded(clock)
    clock.now = LAST_BAR + timedelta(minutes=5)
    runner._poll_cycle()

    resumed = LAST_BAR + timedelta(minutes=10)
    feed.frame = _minute_bars(resumed, n=15)  # caught up, contiguous with the cache
    clock.now = resumed + timedelta(minutes=1)
    runner._poll_cycle()
    clock.now = resumed + timedelta(minutes=5)
    runner._poll_cycle()

    assert len(_titled(alerts, "Stale Data: BTCUSDT")) == 2
    assert len(_stale_events(events)) == 2


def test_a_stale_answer_between_failed_fetches_does_not_reset_their_count():
    clock = _Clock(LAST_BAR)
    runner, alerts, _events, feed = _seeded(clock)
    clock.now = LAST_BAR + timedelta(minutes=5)
    for error in (RuntimeError("down"), None, RuntimeError("down"), None, RuntimeError("down")):
        feed.error = error
        runner._poll_cycle()

    assert runner._market_data_fetch_failures["BTCUSDT"] == 3
    [failed] = _titled(alerts, "Fetch Failed: BTCUSDT")
    assert "consecutive" not in failed["message"]
    assert not _titled(alerts, "Recovered")


def test_failing_fetches_judge_the_cached_frame_and_never_end_the_run():
    clock = _Clock(LAST_BAR)
    runner, alerts, events, feed = _seeded(clock)
    feed.error = RuntimeError("venue maintenance")
    stops = []
    runner._on_stop = stops.append

    def advance(_seconds: float) -> None:
        clock.now += timedelta(minutes=5)

    runner._sleep = advance
    runner.run(max_iterations=12)  # an hour of failing fetches

    assert len(_titled(alerts, "Stale Data: BTCUSDT")) == 1
    assert len(_stale_events(events)) == 1
    assert _titled(alerts, "Fetch Failed: BTCUSDT")
    assert stops == [runner._run_id]


def test_a_symbol_still_warming_up_is_not_judged():
    clock = _Clock(LAST_BAR)
    config = _test_cfg(
        timeframe="M1",
        execution=ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=50),
    )
    runner, alerts, events, feed = _seeded(clock, config=config)
    feed.error = RuntimeError("down")
    clock.now = LAST_BAR + timedelta(hours=1)
    runner._poll_cycle()

    assert not runner.warmup_ready
    assert not _titled(alerts, "Stale Data")
    assert not _stale_events(events)


def test_a_closing_feed_is_not_stale_over_the_weekend():
    closed_at = datetime(2025, 1, 3, 20, 59, tzinfo=UTC)
    clock = _Clock(closed_at + timedelta(minutes=5))
    runner, alerts, events = _runner(clock, _Feed(_minute_bars(closed_at)), config=_us_equity_cfg())

    for now in (
        datetime(2025, 1, 4, 15, 0, tzinfo=UTC),
        datetime(2025, 1, 6, 14, 0, tzinfo=UTC),
        datetime(2025, 1, 6, 14, 31, tzinfo=UTC),
    ):
        clock.now = now
        runner._poll_cycle()

    assert not _titled(alerts, "Stale Data")
    assert not events


# Restart: only a fetcher's lost session ends the run.


def test_a_lost_session_ends_a_live_run_without_a_clean_stop():
    clock = _Clock(LAST_BAR + timedelta(minutes=1))
    feed = _Feed(_minute_bars(LAST_BAR))
    store = MemoryLiveStateStore(restart_durable_for_tests=True)
    trader = make_live_trader(
        _HoldStrategy(),
        _mock_order_adapter(),
        state_store=store,
        config=_test_cfg(mode="live", timeframe="M1"),
        clock=clock,
        fetcher=feed,
    )
    alerts: list[dict] = []
    capture_alerts(trader, alerts)
    stops = []
    trader._on_stop = stops.append
    lost = BrokerSessionLostError("session gone")

    def advance(_seconds: float) -> None:
        feed.error = lost
        clock.now += timedelta(minutes=1)

    trader._sleep = advance

    with pytest.raises(BrokerSessionLostError) as raised:
        trader.run(max_iterations=5)

    assert raised.value is lost
    assert stops == []
    assert len(_titled(alerts, "Broker Session Lost")) == 1
    assert store.acquire_lease(trader._account_lease_key)
    assert store.acquire_lease(trader._state_key)


def test_an_optional_symbols_lost_session_is_only_a_failed_fetch():
    clock = _Clock(LAST_BAR + timedelta(minutes=1))

    def fetcher(symbol, *_args, **_kwargs):
        if symbol == "ETHUSDT":
            raise BrokerSessionLostError("session gone")
        return _minute_bars(LAST_BAR)

    config = _test_cfg(
        timeframe="M1",
        symbols=["BTCUSDT", "ETHUSDT"],
        optional_symbols=["ETHUSDT"],
        instrument_overrides={
            "ETHUSDT": {"instrument_type": "spot", "currency": "USDT", "calendar_id": "24/7"}
        },
        symbol_cost_overrides={"ETHUSDT": {"multiplier": 1.0}},
    )
    runner, _alerts, _events = _runner(clock, fetcher, config=config)

    runner.run(max_iterations=3)

    assert runner._market_data_fetch_failures["ETHUSDT"] == 3
    assert not runner._session_lost


# The safe-exit gate.


def _lost(clock: _Clock, *, config=None, state_store=None):
    """A runner whose required feed has just reported its session lost."""
    feed = _Feed(_minute_bars(LAST_BAR))
    clock.now = LAST_BAR + timedelta(minutes=1)
    runner, alerts, _events = _runner(clock, feed, config=config, state_store=state_store)
    runner._poll_cycle()
    feed.error = BrokerSessionLostError("session gone")
    runner._poll_cycle()
    return runner, alerts, feed


@pytest.mark.parametrize("answer", ["fresh", "empty", "warming up", "sim backoff"])
def test_a_later_answer_does_not_unlock_a_lost_session(answer):
    clock = _Clock(LAST_BAR)
    config = None
    if answer == "warming up":
        config = _test_cfg(
            timeframe="M1",
            execution=ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=50),
        )
    runner, _alerts, feed = _lost(clock, config=config)
    feed.error = None
    if answer in ("fresh", "warming up"):
        feed.frame = _minute_bars(LAST_BAR + timedelta(minutes=1), n=6)
        clock.now = LAST_BAR + timedelta(minutes=2)
    elif answer == "empty":
        feed.frame = _minute_bars(LAST_BAR).iloc[0:0]
    else:
        runner._replay_holes.add("BTCUSDT")
        runner._warmup_exhausted["BTCUSDT"] = (5, 5)

    runner._poll_cycle()

    with pytest.raises(BrokerSessionLostError, match="session gone"):
        runner._exit_on_session_lost()


def test_a_required_auxiliary_loss_skips_the_decision_and_ends_the_run():
    from librae.core.run_config import AuxiliarySubscription
    from librae.core.strategy import Strategy

    decided = []

    class Recording(Strategy):
        def on_bar(self, ctx):
            decided.append(ctx.ts)
            return []

    def fetch(_symbol, timeframe, *_args, **_kwargs):
        if timeframe == "D1":
            raise BrokerSessionLostError("session gone")
        return _minute_bars(LAST_BAR, n=6).assign(
            ts=pd.date_range(end="2025-01-01T05:00Z", periods=6, freq="h", tz=UTC)
        )

    runner = make_live_runner(
        strategy=Recording(),
        fetcher=fetch,
        config=_test_cfg(
            warmup_periods=1,
            auxiliary_subscriptions=(AuxiliarySubscription(symbol="BTCUSDT", timeframe="D1"),),
        ),
    )
    runner._poll_cycle()

    assert decided == []
    with pytest.raises(BrokerSessionLostError, match="session gone"):
        runner._exit_on_session_lost()


def test_a_halted_flat_account_exits_too():
    clock = _Clock(LAST_BAR)
    runner, _alerts, _feed = _lost(clock)
    runner.halt("desk asked")
    assert runner._halted and not runner._positions

    with pytest.raises(BrokerSessionLostError):
        runner._exit_on_session_lost()


class _Store(MemoryLiveStateStore):
    """A store whose writes fail while ``down``."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.down = False

    def save(self, state, orders=()):
        if self.down:
            raise StateStoreUnavailableError("store down")
        return super().save(state, orders)


def test_a_failing_checkpoint_holds_the_exit_until_the_gate_writes_it():
    clock = _Clock(LAST_BAR)
    store = _Store()
    runner, alerts, feed = _lost(clock, state_store=store)
    store.down = True
    with pytest.raises(StateStoreUnavailableError):
        runner._persist_state()
    assert runner._checkpoint_failing and not runner._unpersisted_orders

    runner._exit_on_session_lost()
    runner._exit_on_session_lost()
    assert len(_titled(alerts, "Broker Session Lost")) == 1

    store.down = False
    feed.error = RuntimeError("backing off")
    runner._poll_cycle()
    with pytest.raises(BrokerSessionLostError):
        runner._exit_on_session_lost()
    assert not runner._checkpoint_failing
    assert store.load(runner._state_key) is not None


def _halted_owing_cancels(now: list[datetime]):
    """A live account halted with its working order's cancel owed: broker and store down."""
    from tests.engine.test_live_flatten import _adapter, _working_order_trader

    adapter = _adapter(below_minimum="")
    trader, _events, alerts, bbb = _working_order_trader(adapter, now)
    store = trader._state_store
    real_save = store.save
    down = [True]

    def save(state, orders=()):
        if down[0]:
            raise StateStoreUnavailableError("store down")
        return real_save(state, orders)

    store.save = save
    adapter.cancel_order.side_effect = BrokerUnavailableError("broker down")
    with pytest.raises(Exception):  # noqa: B017 - the outage or the cancel, whichever is raised
        trader.halt("desk asked")
    assert trader._halted and trader._halt_cancels_pending and trader._checkpoint_failing
    trader._note_session_lost("AAA", BrokerSessionLostError("session gone"))
    return trader, alerts, store, down, bbb


def test_a_halt_owing_cancels_exits_once_the_store_takes_its_checkpoint():
    now = [LAST_BAR]
    trader, alerts, store, down, _bbb = _halted_owing_cancels(now)

    trader._exit_on_session_lost()
    assert len(_titled(alerts, "Broker Session Lost")) == 1

    down[0] = False
    with pytest.raises(BrokerSessionLostError):
        trader._exit_on_session_lost()
    assert store.load(trader._state_key).halted is True


def test_a_store_down_throughout_exits_at_the_deadline_listing_the_unwritten_orders():
    now = [LAST_BAR]
    trader, _alerts, _store, _down, bbb = _halted_owing_cancels(now)

    trader._exit_on_session_lost()
    now[0] += trader.SESSION_LOST_EXIT_DEADLINE - timedelta(seconds=1)
    trader._exit_on_session_lost()
    now[0] += timedelta(seconds=1)
    with pytest.raises(BrokerSessionLostError):
        trader._exit_on_session_lost()

    note = trader._session_lost_exit_note
    assert "exiting anyway" in note
    assert bbb.request.client_order_id in note


def test_the_exit_alert_lists_the_unwritten_orders_once():
    clock = _Clock(LAST_BAR)
    store = _Store()
    runner, alerts, _feed = _lost(clock, state_store=store)
    store.down = True
    with pytest.raises(StateStoreUnavailableError):
        runner._persist_state()
    runner._unpersisted_orders["client-1"] = object()

    def advance(_seconds: float) -> None:
        clock.now += timedelta(minutes=10)

    runner._sleep = advance
    with pytest.raises(BrokerSessionLostError):
        runner.run(max_iterations=10)

    lost = _titled(alerts, "Broker Session Lost")
    assert len(lost) == 2  # the deferral, then the exit
    assert "Orders it lacks: client-1" in lost[-1]["message"]


def test_the_deadline_counts_from_the_first_loss():
    clock = _Clock(LAST_BAR)
    store = _Store()
    runner, _alerts, _feed = _lost(clock, state_store=store)
    first_loss = runner._session_lost[1]
    store.down = True
    with pytest.raises(StateStoreUnavailableError):
        runner._persist_state()

    def advance(_seconds: float) -> None:
        clock.now += timedelta(minutes=1)

    runner._sleep = advance
    with pytest.raises(BrokerSessionLostError):
        runner.run(max_iterations=120)  # the feed reports the loss every cycle

    assert clock.now - first_loss <= runner.SESSION_LOST_EXIT_DEADLINE + timedelta(minutes=1)


def test_the_gate_publishes_checkpointed_results_and_held_events_before_exiting():
    clock = _Clock(LAST_BAR)
    runner, _alerts, _feed = _lost(clock)
    published = []
    runner._publish_action_results = published.append
    runner._unpublished_results = ["fill"]
    offered = []
    runner._on_runtime_event = offered.append
    held = SimpleNamespace(event_type="halted", ts=LAST_BAR)
    runner._held_runtime_events = [held]

    with pytest.raises(BrokerSessionLostError):
        runner._exit_on_session_lost()

    assert published == ["fill"]
    assert offered == [held]


def test_a_refusing_result_sink_does_not_replace_the_exit():
    clock = _Clock(LAST_BAR)
    runner, _alerts, _feed = _lost(clock)

    def refuse(_result):
        raise RuntimeError("sink down")

    runner._publish_action_results = refuse
    runner._unpublished_results = ["fill", "fill"]

    with pytest.raises(BrokerSessionLostError):
        runner._exit_on_session_lost()
    assert runner._unpublished_results == []


def test_a_fresh_primary_answer_after_the_lock_makes_no_decision():
    from librae.core.strategy import Strategy

    decided = []

    class Recording(Strategy):
        def on_bar(self, ctx):
            decided.append(ctx.ts)
            return []

    clock = _Clock(LAST_BAR + timedelta(minutes=1))
    feed = _Feed(_minute_bars(LAST_BAR))
    runner = make_live_runner(
        strategy=Recording(), fetcher=feed, config=_test_cfg(timeframe="M1"), clock=clock
    )
    runner._poll_cycle()
    decided.clear()
    feed.error = BrokerSessionLostError("session gone")
    runner._poll_cycle()
    feed.error = None
    feed.frame = _minute_bars(LAST_BAR + timedelta(minutes=1), n=6)
    clock.now = LAST_BAR + timedelta(minutes=2)

    runner._poll_cycle()

    assert decided == []


def _locked_live_with_working_order(now: list[datetime]):
    """A live account holding AAA with a BBB order working, locked and deferring on its store."""
    from tests.engine.test_live_flatten import _adapter, _working_order_trader

    adapter = _adapter(below_minimum="")
    trader, _events, alerts, _bbb = _working_order_trader(adapter, now)
    adapter.get_order.side_effect = lambda order_id, _symbol: {
        "id": order_id,
        "status": "open",
        "amount": 1.0,
        "filled": 0.0,
    }
    store = trader._state_store
    real_save = store.save
    down = [True]

    def save(state, orders=()):
        if down[0]:
            raise StateStoreUnavailableError("store down")
        return real_save(state, orders)

    store.save = save
    with pytest.raises(StateStoreUnavailableError):
        trader._persist_state()
    trader._note_session_lost("AAA", BrokerSessionLostError("session gone"))
    trader._exit_on_session_lost()  # defers on the store
    adapter.reset_mock(return_value=False, side_effect=False)
    return trader, adapter, alerts, down


def test_a_flatten_requested_while_locked_sends_nothing_and_becomes_a_halt():
    now = [LAST_BAR]
    trader, adapter, alerts, down = _locked_live_with_working_order(now)

    trader.request_flatten("desk asked to close")
    with pytest.raises(StateStoreUnavailableError):  # the cycle reports the store outage
        trader._poll_cycle()

    adapter.place_order.assert_not_called()
    adapter.cancel_order.assert_not_called()
    assert trader._flatten_request is not None
    down[0] = False
    with pytest.raises(BrokerSessionLostError):
        trader._exit_on_session_lost()
    reason = "flatten not executed: broker session lost — desk asked to close"
    assert any(reason in alert["message"] for alert in alerts)
    assert trader._halted is True


def test_a_halt_retry_sends_no_queued_exit_while_locked():
    from tests.engine.test_live_flatten import _adapter, _working_exits

    now = [LAST_BAR]
    adapter = _adapter(below_minimum="")
    store = _Store(restart_durable_for_tests=True)
    trader, _events, _alerts = _working_exits(adapter, now, store=store)
    store.down = True
    trader.request_flatten("desk asked to close")
    with pytest.raises(StateStoreUnavailableError):  # the exits go out through the outage
        trader._poll_cycle()
    first, *queued = trader._active_orders
    assert trader._halt_unpersisted and first.placement_attempted
    assert queued and not any(tracked.placement_attempted for tracked in queued)
    trader._note_session_lost("AAA", BrokerSessionLostError("session gone"))
    adapter.get_order.side_effect = lambda order_id, _symbol: _broker_report(
        order_id=order_id, quantity=1.0
    )
    placed = adapter.place_order.call_count

    with pytest.raises(StateStoreUnavailableError):
        trader._poll_cycle()  # the halt retry polls the filled exit

    assert first not in trader._active_orders
    assert adapter.place_order.call_count == placed
    assert not any(tracked.placement_attempted for tracked in trader._active_orders)


def test_a_pending_drawdown_flatten_waits_for_the_next_process():
    from tests.engine.test_live_flatten import SYMBOLS, _adapter, _working_order_trader

    now = [LAST_BAR]
    adapter = _adapter(below_minimum="")
    trader, _events, _alerts, bbb = _working_order_trader(adapter, now)
    adapter.get_order.side_effect = lambda order_id, _symbol: {
        "id": order_id,
        "status": "open",
        "amount": 1.0,
        "filled": 0.0,
    }
    adapter.cancel_order.side_effect = lambda order_id, _symbol: {
        "id": order_id,
        "status": "pending_cancel",
        "amount": 1.0,
        "filled": 0.0,
    }
    trader._flatten_account_and_halt(
        now[0], reason=REASON_DRAWDOWN_BREACH, title="Max Drawdown Breach", detail="drawdown 25%"
    )
    assert trader._pending_flatten is not None and trader._halt_cancels_pending
    trader._note_session_lost("AAA", BrokerSessionLostError("session gone"))
    adapter.get_order.side_effect = lambda order_id, _symbol: {
        "id": order_id,
        "status": "canceled",
        "amount": 1.0,
        "filled": 0.0,
    }
    placed = adapter.place_order.call_count

    trader._poll_cycle()  # the venue confirms the cancel
    with pytest.raises(BrokerSessionLostError):
        trader._exit_on_session_lost()

    assert bbb not in trader._active_orders
    assert adapter.place_order.call_count == placed
    assert trader._state_store.load(trader._state_key).pending_flatten is not None

    adapter.get_position.side_effect = lambda request: {
        "symbol": request.symbol,
        "size": 1.0 if request.symbol == "AAA" else 0.0,
        "avg_price": 100.0,
        "unrealized_pnl": 0.0,
    }
    adapter.list_open_orders.return_value = []
    adapter.place_order.side_effect = lambda signal: _broker_report(
        order_id=signal["client_order_id"], quantity=signal["quantity"]
    )
    restarted = make_live_trader(
        _HoldStrategy(),
        adapter,
        config=_test_cfg(mode="live", symbols=SYMBOLS),
        state_store=trader._state_store,
        clock=lambda: now[0],
    )
    restarted._last_prices = {symbol: 100.0 for symbol in SYMBOLS}
    restarted._initialize_run()
    restarted._poll_cycle()  # sends the pending flatten's exits
    restarted._poll_cycle()  # places them

    sent = [call.args[0] for call in adapter.place_order.call_args_list[placed:]]
    assert [(signal["canonical_symbol"], signal["side"]) for signal in sent] == [("AAA", "sell")]
    assert restarted._pending_flatten is None


def _locked_live_flat(store: _Store):
    """A flat, unhalted live account, locked and deferring on its store."""
    from tests.engine.live_factories import with_run_leases

    adapter = _mock_order_adapter()
    trader = with_run_leases(
        make_live_trader(
            _HoldStrategy(),
            adapter,
            state_store=store,
            config=_test_cfg(mode="live"),
            clock=lambda: LAST_BAR,
        )
    )
    alerts: list[dict] = []
    capture_alerts(trader, alerts)
    store.down = True
    with pytest.raises(StateStoreUnavailableError):
        trader._persist_state()
    trader._note_session_lost("BTCUSDT", BrokerSessionLostError("session gone"))
    trader._exit_on_session_lost()  # defers on the store
    return trader, adapter, alerts


def test_no_periodic_reconciliation_runs_on_a_lost_session():
    trader, adapter, alerts = _locked_live_flat(_Store(restart_durable_for_tests=True))
    adapter.get_position.side_effect = RuntimeError("session gone")
    trader._last_reconciliation_at = None  # due

    with pytest.raises(StateStoreUnavailableError):  # the store is still down
        trader._poll_cycle()

    adapter.get_position.assert_not_called()
    assert trader._halted is False
    assert not trader._halt_file.exists()
    assert not [alert for alert in alerts if "Reconciliation" in alert["text"]]


def test_a_flatten_requested_while_locked_and_flat_places_nothing():
    trader, adapter, _alerts = _locked_live_flat(_Store(restart_durable_for_tests=True))
    trader._positions = {"BTCUSDT": SimpleNamespace(quantity=1.0, side="long")}

    trader.request_flatten("desk asked to close")
    with pytest.raises(StateStoreUnavailableError):  # the store is still down
        trader._poll_cycle()

    adapter.place_order.assert_not_called()
    assert trader._flatten_request is not None  # left for the gate to turn into a halt


def test_a_halt_file_alone_restarts_the_account_halted():
    from tests.engine.test_live_flatten import SYMBOLS, _adapter, _working_order_trader

    now = [LAST_BAR]
    adapter = _adapter(below_minimum="")
    trader, _events, _alerts, _bbb = _working_order_trader(adapter, now)
    store = trader._state_store
    real_save = store.save
    down = [True]

    def save(state, orders=()):
        if down[0]:
            raise StateStoreUnavailableError("store down")
        return real_save(state, orders)

    store.save = save
    adapter.cancel_order.side_effect = RuntimeError("session gone")
    trader.request_flatten("desk asked to close")
    trader._note_session_lost("AAA", BrokerSessionLostError("session gone"))
    trader._exit_on_session_lost()  # the halt is in the halt file, not the checkpoint
    now[0] += trader.SESSION_LOST_EXIT_DEADLINE
    with pytest.raises(BrokerSessionLostError):
        trader._exit_on_session_lost()
    down[0] = False
    assert store.load(trader._state_key) is None or not store.load(trader._state_key).halted

    restarted = make_live_trader(
        _HoldStrategy(),
        adapter,
        config=_test_cfg(mode="live", symbols=SYMBOLS),
        state_store=store,
        clock=lambda: now[0],
    )
    assert restarted._halted is False
    restarted._restore_halt_file()
    assert restarted._halted is True


def test_a_pending_flatten_on_a_lost_session_becomes_a_durable_halt():
    from tests.engine.test_live_flatten import SYMBOLS, _adapter, _working_order_trader

    now = [LAST_BAR]
    adapter = _adapter(below_minimum="")
    trader, _events, alerts, _bbb = _working_order_trader(adapter, now)
    adapter.cancel_order.side_effect = RuntimeError("session gone")
    trader.request_flatten("desk asked to close")
    trader._note_session_lost("AAA", BrokerSessionLostError("session gone"))

    with pytest.raises(BrokerSessionLostError):
        trader._exit_on_session_lost()

    reason = "flatten not executed: broker session lost — desk asked to close"
    assert any(reason in alert["message"] for alert in alerts)
    assert trader._flatten_request is None
    assert trader._halt_file.exists()
    assert json.loads(trader._halt_file.read_text())["message"] == reason
    assert trader._state_store.load(trader._state_key).halted is True
    restarted = make_live_trader(
        _HoldStrategy(),
        adapter,
        config=_test_cfg(mode="live", symbols=SYMBOLS),
        state_store=trader._state_store,
        clock=lambda: now[0],
    )
    restarted._restore_halt_file()
    assert restarted._halted is True


def test_a_pending_halt_request_is_applied_and_written_before_the_exit():
    clock = _Clock(LAST_BAR)
    store = _Store()
    runner, alerts, _feed = _lost(clock, state_store=store)
    runner.request_halt("desk asked")

    with pytest.raises(BrokerSessionLostError):
        runner._exit_on_session_lost()

    assert runner._halted is True
    assert store.load(runner._state_key).halted is True
    assert [alert for alert in alerts if alert["message"].startswith("Manual Halt:")]


def test_close_flushes_position_events_and_logs_the_ones_dropped(caplog):
    runner, _alerts, _events = _runner(_Clock(LAST_BAR), _Feed(_minute_bars(LAST_BAR)))
    delivered = []

    def sink(_event, sequence):
        if sequence == 9:
            raise RuntimeError("sink down")
        delivered.append(sequence)

    runner._on_position_event = sink
    event = SimpleNamespace(symbol="BTCUSDT", event_type="open", ts=LAST_BAR)
    runner._pending_position_events = [(event, 8), (event, 9)]

    with caplog.at_level(logging.ERROR, logger="librae.live.engine"):
        runner._close()

    assert delivered == [8]
    dropped = [record for record in caplog.records if "Dropped position events" in record.message]
    assert len(dropped) == 1
    assert "sequence 9" in dropped[0].message
