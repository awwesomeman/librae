"""A notification never holds back or interrupts the run, and its problems close where they end.

Shutdown releases the account before it waits, briefly, for unsent messages;
a push that fails is logged; a deferred flatten that leaves positions open
pages; a failing poll repeats and resolves on its schedule; a halt restored
from the checkpoint still resolves in the ops chat when reset; and a reset
the store did not take resolves once a checkpoint lands.
"""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from librae.live.alerts import Alerts
from librae.live.executor import BrokerUnavailableError
from librae.live.persistent_alerts import REPEAT_INTERVAL
from librae.live.state import MemoryLiveStateStore

from tests.engine.live_factories import (
    TEST_CLOCK_NOW,
    _HoldStrategy,
    _test_cfg,
    capture_alerts,
    make_live_runner,
    make_live_trader,
    with_run_leases,
)
from tests.engine.test_live_flatten import (
    BREACH_TS,
    _accepted,
    _adapter,
    _breached_with_a_working_order,
)
from tests.engine.test_live_runner import _mock_order_adapter


class _BlockingNotifier:
    enabled = True

    def __init__(self) -> None:
        self.release = threading.Event()
        self.sent: list[str] = []

    def send_message(self, text: str, *, audience: str, silent: bool) -> None:
        self.release.wait(10)
        self.sent.append(text)


class TestShutdown:
    def test_the_run_releases_the_account_before_waiting_on_notifications(self):
        runner = make_live_runner()
        steps: list[str] = []
        close_run, close_alerts = runner._close, runner._alerts.close

        def record_run_close():
            steps.append("run")
            close_run()

        def record_alerts_close(*args, **kwargs):
            steps.append("lock free" if runner._cycle_lock.acquire(blocking=False) else "lock held")
            close_alerts(*args, **kwargs)

        runner._close = record_run_close
        runner._alerts.close = record_alerts_close
        runner.run(max_iterations=1)

        assert steps == ["run", "lock free"]


class TestPushFailures:
    @pytest.mark.parametrize(
        "call",
        [
            lambda alerts: alerts.fire("trading_resumed", "halt reset"),
            lambda alerts: alerts.fire("exit_skipped", "x", symbol="AAA"),
            lambda alerts: alerts.entry(
                symbol="AAA", side="LONG", price=1.0, quantity=1.0, notional=None
            ),
            lambda alerts: alerts.exit(
                symbol="AAA",
                side="long",
                entry_price=1.0,
                exit_price=2.0,
                net_pnl=1.0,
                net_return=1.0,
                periods_held=1,
            ),
            lambda alerts: alerts.fills(
                [{"type": "entry", "symbol": "AAA", "side": "LONG", "price": 1.0}]
            ),
        ],
    )
    def test_a_failing_push_is_logged_not_raised(self, call, caplog):
        notifier = _BlockingNotifier()
        notifier.release.set()
        alerts = Alerts(notifier)

        def broken(_out):
            raise RuntimeError("queue unavailable")

        alerts._post = broken
        call(alerts)
        alerts.close()

        assert "Notification" in caplog.text and "failed" in caplog.text

    def test_a_reset_goes_through_a_failing_notifier(self):
        runner = with_run_leases(make_live_runner())
        runner._halt_live(title="Manual Halt", message="desk")

        def broken(*_args, **_kwargs):
            raise RuntimeError("notifier down")

        runner._alerts._push = broken
        runner.reset_halt()

        assert runner._halted is False


def test_a_deferred_flatten_whose_exits_fail_pages():
    adapter = _adapter(below_minimum="")
    adapter.cancel_order.return_value = {**_accepted("rest-1"), "status": "pending_cancel"}
    trader, _, alerts, _ = _breached_with_a_working_order(adapter)
    trader._record_equity(BREACH_TS)
    assert trader._halted is True

    adapter.get_order.return_value = {**_accepted("rest-1"), "status": "canceled"}
    adapter.place_order.side_effect = RuntimeError("venue down")
    trader._execute_live_decision = _raise(RuntimeError("venue down"))
    with pytest.raises(RuntimeError, match="venue down"):
        trader._poll_cycle()

    [failed] = [alert for alert in alerts if alert["kind"] == "flatten_failed"]
    assert failed["message"].startswith("Max Drawdown Breach:")
    assert "exit submission failed" in failed["message"]


def _raise(error):
    def raising(*_args, **_kwargs):
        raise error

    return raising


def test_a_failing_poll_repeats_hourly_and_resolves_with_every_cycle_counted():
    now = [TEST_CLOCK_NOW]
    runner = make_live_runner(clock=lambda: now[0])
    alerts = capture_alerts(runner)
    outage = BrokerUnavailableError("venue unreachable")

    for _ in range(63):  # alerting from the third, then an hour on
        runner._consecutive_errors += 1
        runner._answer_poll_error(outage)
        now[0] += timedelta(minutes=1)
    runner._alerts.resolve("poll_failing")

    first, repeat, resolved = alerts
    assert "63 cycles in a row failed" in repeat["message"]
    assert "still so after 1h 0m, seen 61 times" in repeat["message"]
    assert "seen 61 times; last: 63 cycles in a row failed" in resolved["message"]
    assert first["kind"] == repeat["kind"] == resolved["kind"] == "poll_failing"


def test_a_halt_restored_from_the_checkpoint_resolves_in_the_ops_chat_when_reset():
    store = MemoryLiveStateStore(restart_durable_for_tests=True)
    config = _test_cfg(mode="live")
    first = with_run_leases(
        make_live_trader(_HoldStrategy(), _mock_order_adapter(), state_store=store, config=config)
    )
    first._halt_live(title="Manual Halt", message="desk")
    first._release_lease()

    restarted = with_run_leases(
        make_live_trader(_HoldStrategy(), _mock_order_adapter(), state_store=store, config=config)
    )
    alerts = capture_alerts(restarted)
    restarted.reset_halt()

    assert [alert["name"] for alert in alerts] == ["Halted Resolved"]


def test_a_reset_the_store_refused_resolves_once_a_checkpoint_lands():
    runner = with_run_leases(make_live_trader(_HoldStrategy(), _mock_order_adapter()))
    alerts = capture_alerts(runner)
    runner._alerts.fire(
        "store_write_failing", "halt reset checkpoint not written", subject="halt_reset"
    )

    runner._persist_state()

    assert [(alert["name"], alert["resolved"]) for alert in alerts] == [
        ("Store Write Failing", False),
        ("Store Write Failing Resolved", True),
    ]
    assert REPEAT_INTERVAL  # the resolution needs no hold-down
