"""A halt whose checkpoint cannot be written must still reach the operator.

The run stays halted in memory, retries the checkpoint first thing in every
later cycle, and refuses ``reset_halt()`` until the store has recorded the
halt, so nobody resumes from a state the store never saw. An outage fails
every write, so the tests do too unless they pin a narrower path. A halt whose
cancellation fails retries it the same way and says when it has run through. A
broker answer that cannot be applied fails the cancellation without holding
the cancel back.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from librae.core.strategy import OrderIntent
from librae.live.executor import OrderRequest
from librae.live.state import TrackedOrder

from tests.engine.live_factories import TEST_CLOCK_NOW
from tests.engine.test_live_flatten import (
    SYMBOLS,
    _adapter,
    _bars,
    _submitted,
    _titled,
    _trader,
)
from tests.engine.test_live_operator_halt import _resting
from tests.engine.test_live_runner import _broker_report

OUTAGE = "state store unavailable"


def _store_outage(trader, calls: list[str] | None = None, *, halted_only: bool = False):
    """Fail every save while ``outage['down']`` is set, or only halted ones."""
    store = trader._state_store
    save = store.save
    outage = {"down": True}

    def guarded_save(state, orders=()):
        if calls is not None:
            calls.append("save")
        if outage["down"] and (state.halted or not halted_only):
            raise OSError(OUTAGE)
        save(state, orders)

    store.save = guarded_save
    return outage


def _resting_adapter(calls: list[str] | None = None):
    adapter = _adapter(below_minimum="")

    def record(name, result):
        def call(*args):
            if calls is not None:
                calls.append(name)
            return result(*args)

        return call

    adapter.place_order.side_effect = record(
        "place_order", lambda signal: _resting(signal["client_order_id"])
    )
    adapter.get_order.side_effect = record("get_order", lambda order_id, _s: _resting(order_id))
    adapter.cancel_order.side_effect = record(
        "cancel_order", lambda order_id, _s: _resting(order_id, "canceled")
    )
    return adapter


def _buy_two(trader) -> None:
    """Leave AAA resting at the venue and BBB queued behind it."""
    trader._execute_live_decision(
        [
            OrderIntent(action="long", symbol="AAA", quantity=1.0),
            OrderIntent(action="long", symbol="BBB", quantity=1.0),
        ],
        _bars(),
        TEST_CLOCK_NOW,
    )
    assert len(trader._active_orders) == 2


def _halt_by(trader, adapter, path: str) -> None:
    if path == "halt":
        trader.halt("desk asked to stop")
    elif path == "request_halt":
        trader.request_halt("desk asked to stop")
        trader._poll_cycle()
    else:
        adapter.prepare_order.side_effect = ValueError("AAA quantity exceeds maximum")
        trader._execute_live_decision(
            [OrderIntent(action="long", symbol="AAA", quantity=1.0)], _bars(), TEST_CLOCK_NOW
        )


def _halt_alerts(alerts) -> list[dict]:
    return [alert for alert in alerts if not alert["message"].startswith("Halt Persisted")]


class TestHaltCheckpointFailure:
    @pytest.mark.parametrize(
        ("path", "title"),
        [
            ("halt", "Manual Halt"),
            ("request_halt", "Manual Halt"),
            ("preflight", "Live Order Preflight Rejected"),
        ],
    )
    def test_alerts_naming_the_failure_and_stays_halted(self, path, title):
        adapter = _resting_adapter()
        trader, _, alerts = _trader(adapter)
        _store_outage(trader)

        with pytest.raises(OSError, match=OUTAGE):
            _halt_by(trader, adapter, path)

        assert trader._halted is True
        [halt] = _titled(alerts, title)
        assert "not persisted" in halt["message"]
        assert OUTAGE in halt["message"]
        adapter.place_order.assert_not_called()

    def test_next_cycle_retries_before_any_order_work(self):
        calls: list[str] = []
        adapter = _resting_adapter(calls)
        trader, _, alerts = _trader(adapter)
        _buy_two(trader)
        outage = _store_outage(trader, calls)
        with pytest.raises(OSError, match=OUTAGE):
            trader.halt("desk asked to stop")
        adapter.cancel_order.assert_not_called()

        calls.clear()
        with pytest.raises(OSError, match=OUTAGE):
            trader._poll_cycle()
        assert calls == ["save"], "no order work while the halt is not persisted"
        assert _titled(alerts, "Halt Persisted") == []

        outage["down"] = False
        calls.clear()
        trader._poll_cycle()
        trader._poll_cycle()

        assert calls[0] == "save"
        assert trader._halted is True
        assert trader._active_orders == [], "the halt's cancellation is finished"
        assert adapter.cancel_order.call_count == 1
        adapter.place_order.assert_called_once()
        assert len(_titled(alerts, "Halt Persisted")) == 1
        assert trader.halt_reset_readiness().reason != "halt_not_persisted"

    def test_reset_is_refused_until_the_halt_is_persisted(self):
        trader, events, _ = _trader(_resting_adapter())
        trader._positions = {}
        outage = _store_outage(trader)
        with pytest.raises(OSError, match=OUTAGE):
            trader.halt("desk asked to stop")

        readiness = trader.halt_reset_readiness()
        assert readiness.ready is False
        assert readiness.reason == "halt_not_persisted"
        with pytest.raises(RuntimeError, match="halt_not_persisted"):
            trader.reset_halt()
        assert trader._halted is True
        [refusal] = [event for event in events if event.detail.get("cause")]
        assert refusal.detail["cause"] == "halt_not_persisted"

        outage["down"] = False
        trader._poll_cycle()
        trader.reset_halt()

        assert trader._halted is False

    def test_a_repeat_halt_raises_until_the_halt_is_persisted(self):
        adapter = _resting_adapter()
        trader, _, alerts = _trader(adapter)
        _buy_two(trader)
        outage = _store_outage(trader)
        with pytest.raises(OSError, match=OUTAGE):
            trader.halt("desk asked to stop")

        with pytest.raises(OSError, match=OUTAGE):
            trader.halt("desk asked again")
        assert not any("already halted" in alert["message"] for alert in alerts)

        outage["down"] = False
        trader.halt("desk asked a third time")

        assert len(_titled(alerts, "Halt Persisted")) == 1
        assert trader._active_orders == []
        assert trader.halt_reset_readiness().reason != "halt_not_persisted"

    def test_a_reconciliation_halt_alerts_once(self):
        adapter = _resting_adapter()
        trader, _, alerts = _trader(adapter)
        trader._last_reconciliation_at = None
        _store_outage(trader)

        with pytest.raises(OSError, match=OUTAGE):
            trader._maybe_reconcile_runtime()

        [halt] = _halt_alerts(alerts)
        assert halt["message"].startswith("Periodic Position Reconciliation Mismatch")
        assert "not persisted" in halt["message"]

    def test_a_startup_reconciliation_halt_alerts_once(self):
        adapter = _resting_adapter()
        trader, _, alerts = _trader(adapter)
        request = OrderRequest(
            client_order_id="restored-AAA",
            symbol="AAA",
            side="buy",
            quantity=1.0,
            order_type="market",
            submitted_at=TEST_CLOCK_NOW,
            reference_price=100.0,
        )
        trader._active_orders = [
            TrackedOrder(
                request=request,
                placement_attempted=True,
                placement_attempted_at=TEST_CLOCK_NOW - timedelta(minutes=1),
            )
        ]
        _store_outage(trader)

        with pytest.raises(OSError, match=OUTAGE):
            trader._initialize_run()

        [halt] = _halt_alerts(alerts)
        assert halt["message"].startswith("Ambiguous Restored Order")

    def test_a_cancellation_failure_is_not_reported_as_unpersisted(self):
        adapter = _resting_adapter()
        trader, _, alerts = _trader(adapter)
        _buy_two(trader)
        adapter.get_order.side_effect = lambda _order_id, _s: _resting("another-order")

        with pytest.raises(RuntimeError, match="order id changed"):
            trader.halt("desk asked to stop")

        assert trader._state_store.load(trader._state_key).halted is True
        assert trader.halt_reset_readiness().reason != "halt_not_persisted"
        [halt] = _titled(alerts, "Manual Halt")
        assert "not persisted" not in halt["message"]
        assert "cancelling tracked orders failed" in halt["message"]


def _partly_filled(order_id: str, status: str = "open", **fields) -> dict:
    return {**_broker_report(order_id=order_id, status=status, filled=0.5), **fields}


def _unappliable(mismatch: str, order_id: str) -> dict:
    """A status report for ``order_id`` that does not reconcile with what is tracked."""
    if mismatch == "order_id":
        return _partly_filled("another-order")
    if mismatch == "filled_backwards":
        return _partly_filled(order_id, filled=0.25)
    return _partly_filled(order_id, amount=2.0)


class TestAReportThatCannotBeAppliedStillCancels:
    """The order may still be working, so the cancel goes out and the mismatch is raised."""

    @pytest.mark.parametrize("mismatch", ["order_id", "filled_backwards", "quantity"])
    def test_a_halt_sends_the_cancel_and_names_the_mismatch(self, mismatch):
        adapter = _resting_adapter()
        adapter.place_order.side_effect = lambda signal: _partly_filled(signal["client_order_id"])
        adapter.cancel_order.side_effect = lambda order_id, _s: _partly_filled(order_id, "canceled")
        trader, _, alerts = _trader(adapter)
        _buy_two(trader)
        aaa = trader._active_orders[0]
        adapter.get_order.side_effect = lambda order_id, _s: _unappliable(mismatch, order_id)

        with pytest.raises(Exception, match="not applied"):
            trader.halt("desk asked to stop")

        adapter.cancel_order.assert_called_once()
        assert adapter.cancel_order.call_args.args[0] == aaa.order_id
        [halt] = _titled(alerts, "Manual Halt")
        assert "cancelling tracked orders failed" in halt["message"]
        assert f"AAA order_id={aaa.order_id} broker report not applied" in halt["message"]
        assert "cancel sent" in halt["message"]
        # The cancel's own report applied, so the venue has confirmed it, and
        # the pass went on to drop BBB.
        assert aaa.status == "cancelled"
        assert aaa.filled_quantity == pytest.approx(0.5)
        assert trader._active_orders == []

        trader._poll_cycle()
        trader._poll_cycle()

        assert trader._active_orders == []
        assert len(_titled(alerts, "Halt Cancellation Completed")) == 1
        adapter.cancel_order.assert_called_once()

    def test_a_running_account_sends_the_cancel_and_ends_the_order_it_confirms(self):
        """A cancel restored from the checkpoint meets a report naming another order.

        The cancel's own answer applies and ends the order, so what the venue
        holds is known: the order ends as any engine cancel does.
        """
        adapter = _resting_adapter()
        trader, _, alerts = _trader(adapter)
        _buy_two(trader)
        aaa, bbb = trader._active_orders
        aaa.cancel_requested = True
        adapter.get_order.side_effect = lambda _order_id, _s: _resting("another-order")

        trader._advance_live_orders()

        assert trader._halted is False
        adapter.cancel_order.assert_called_once()
        assert adapter.cancel_order.call_args.args[0] == aaa.order_id
        assert aaa.status == "cancelled"
        assert _titled(alerts, "Order Reconciliation Failed") == []
        [mismatch] = _titled(alerts, "Order Report Not Applied")
        assert f"AAA order_id={aaa.order_id} broker report not applied" in mismatch["message"]
        assert "cancel sent" in mismatch["message"]
        assert trader._active_orders == [bbb]
        adapter.place_order.assert_called_once()

    def test_a_running_account_halts_when_the_cancel_answer_does_not_apply_either(self):
        adapter = _resting_adapter()
        trader, _, alerts = _trader(adapter)
        _buy_two(trader)
        aaa = trader._active_orders[0]
        aaa.cancel_requested = True
        _answer_about_another_order(adapter)

        with pytest.raises(Exception, match="cancel already sent"):
            trader._advance_live_orders()

        assert trader._halted is True
        [halt] = _titled(alerts, "Order Reconciliation Failed")
        assert f"AAA order_id={aaa.order_id} broker report not applied" in halt["message"]
        assert "cancel sent, its answer not applied (ValueError: " in halt["message"]
        assert adapter.cancel_order.call_count == 1, "the halt's pass does not send it again"

    def test_a_flatten_sends_the_cancel_and_goes_ahead_once_it_is_confirmed(self):
        """The cancel's own answer ends the order, so the flatten goes ahead, never halting first."""
        adapter = _resting_adapter()
        trader, _, alerts = _trader(adapter)
        _buy_two(trader)
        polls: list[str] = []

        def get_order(order_id, _symbol):
            polls.append(order_id)
            # The flatten's status read, the cycle's first, is answered about another order.
            return _resting("another-order" if len(polls) == 1 else order_id)

        adapter.get_order.side_effect = get_order
        trader.request_flatten("desk asked to close")

        trader._poll_cycle()

        adapter.cancel_order.assert_called_once()
        assert trader._halted is True
        assert len(_submitted(adapter)) == 2, "BBB was dropped, never sent; the first exit went"
        assert len(_titled(alerts, "Operator Flatten")) == 1
        assert _titled(alerts, "Refused") == []
        assert _titled(alerts, "Order Reconciliation Failed") == []
        [mismatch] = _titled(alerts, "Order Report Not Applied")
        assert "order id changed" in mismatch["message"]
        assert "cancel sent" in mismatch["message"]


def _answer_about_another_order(adapter):
    """Make every status and cancel answer name another order; return what undoes it.

    No answer can be applied, so the venue never confirms the cancel.
    """
    answers = adapter.get_order.side_effect, adapter.cancel_order.side_effect
    adapter.get_order.side_effect = lambda _order_id, _s: _resting("another-order")
    adapter.cancel_order.side_effect = lambda _order_id, _s: _resting("another-order", "canceled")

    def undo():
        adapter.get_order.side_effect, adapter.cancel_order.side_effect = answers

    return undo


class TestHaltCancellationFailure:
    @pytest.mark.parametrize("retry_by", ["poll_cycle", "repeat_halt"])
    def test_it_is_retried_until_it_completes(self, retry_by):
        adapter = _resting_adapter()
        trader, _, alerts = _trader(adapter)
        _buy_two(trader)
        undo = _answer_about_another_order(adapter)

        def retry():
            if retry_by == "poll_cycle":
                trader._poll_cycle()
            else:
                trader.halt("desk asked again")

        with pytest.raises(RuntimeError, match="order id changed"):
            trader.halt("desk asked to stop")
        if retry_by == "poll_cycle":
            # The cycle goes on, and an alert names the order instead.
            retry()
            [mismatch] = _titled(alerts, "Order Report Not Applied")
            assert "order id changed" in mismatch["message"]
            assert "the halt's cancellation stays owed" in mismatch["message"]
        else:
            with pytest.raises(RuntimeError, match="order id changed"):
                retry()
        assert _titled(alerts, "Halt Cancellation Completed") == []

        undo()
        retry()
        retry()

        assert trader._halted is True
        assert trader._active_orders == [], "the order queued behind the failure is cancelled"
        assert adapter.cancel_order.call_count == 3, "one per pass until the venue confirms"
        adapter.place_order.assert_called_once()
        assert len(_titled(alerts, "Halt Cancellation Completed")) == 1
        assert _titled(alerts, "Halt Persisted") == []

    def test_one_failing_after_the_checkpoint_retry_is_retried_too(self):
        adapter = _resting_adapter()
        trader, _, alerts = _trader(adapter)
        _buy_two(trader)
        outage = _store_outage(trader)
        with pytest.raises(OSError, match=OUTAGE):
            trader.halt("desk asked to stop")

        outage["down"] = False
        answers = adapter.get_order.side_effect
        adapter.get_order.side_effect = lambda _order_id, _s: _resting("another-order")
        trader._poll_cycle()
        [persisted] = _titled(alerts, "Halt Persisted")
        assert "cancelling tracked orders failed" in persisted["message"]
        assert "order id changed" in persisted["message"]
        assert _titled(alerts, "Halt Cancellation Completed") == []

        adapter.get_order.side_effect = answers
        trader._poll_cycle()

        assert trader._active_orders == []
        assert len(_titled(alerts, "Halt Cancellation Completed")) == 1

    def test_it_is_not_reported_done_while_an_order_is_still_tracked(self):
        adapter = _resting_adapter()
        trader, _, alerts = _trader(adapter)
        _buy_two(trader)
        undo = _answer_about_another_order(adapter)
        with pytest.raises(RuntimeError, match="order id changed"):
            trader.halt("desk asked to stop")

        undo()
        cancels = adapter.cancel_order.side_effect
        # Swallowed per order: the retry runs through with AAA still working.
        adapter.cancel_order.side_effect = RuntimeError("venue busy")
        trader._poll_cycle()

        assert [order.request.symbol for order in trader._active_orders] == ["AAA"]
        assert _titled(alerts, "Halt Cancellation Completed") == []

        adapter.cancel_order.side_effect = cancels
        trader._poll_cycle()
        trader._poll_cycle()

        assert trader._active_orders == []
        assert len(_titled(alerts, "Halt Cancellation Completed")) == 1

    @staticmethod
    def _cancellation_owed_with_aaa_working(calls: list[str]):
        """Halt with its cancellation owed, then leave AAA working at a busy venue."""
        adapter = _resting_adapter(calls)
        trader, _, alerts = _trader(adapter)
        _buy_two(trader)
        undo = _answer_about_another_order(adapter)
        with pytest.raises(RuntimeError, match="order id changed"):
            trader.halt("desk asked to stop")
        undo()

        def busy(_order_id, _symbol):
            calls.append("cancel_order")
            raise RuntimeError("venue busy")

        adapter.cancel_order.side_effect = busy
        trader._poll_cycle()
        assert [order.request.symbol for order in trader._active_orders] == ["AAA"]
        return trader, alerts

    @pytest.mark.parametrize("repeat_halt", [False, True])
    def test_each_cycle_polls_and_cancels_a_tracked_order_once(self, repeat_halt):
        calls: list[str] = []
        trader, _ = self._cancellation_owed_with_aaa_working(calls)

        for _ in range(2):
            calls.clear()
            if repeat_halt:
                trader.request_halt("desk asked again")
            trader._poll_cycle()
            assert calls == ["get_order", "cancel_order"]

    def test_a_repeat_halt_says_the_cancellation_is_still_owed(self):
        trader, alerts = self._cancellation_owed_with_aaa_working([])

        trader.halt("desk asked again")

        [repeat] = [
            alert
            for alert in _titled(alerts, "Manual Halt")
            if "desk asked again" in alert["message"]
        ]
        assert "already halted; cancellation owed, 1 tracked" in repeat["message"]
        assert trader._halt_cancels_pending is True

    def test_a_reset_leaves_no_cancellation_owed(self):
        adapter = _resting_adapter()
        trader, _, alerts = _trader(adapter)
        trader._positions = {}
        _buy_two(trader)
        answers = adapter.get_order.side_effect
        adapter.get_order.side_effect = lambda _order_id, _s: _resting("another-order")
        with pytest.raises(RuntimeError, match="order id changed"):
            trader.halt("desk asked to stop")
        # The orders resolve before any retry, so the operator may reset.
        trader._active_orders = []
        adapter.get_order.side_effect = answers
        trader.reset_halt()

        _buy_two(trader)
        adapter.cancel_order.reset_mock()
        trader._retry_halt()

        adapter.cancel_order.assert_not_called()
        assert not any(order.cancel_requested for order in trader._active_orders)
        assert _titled(alerts, "Halt Cancellation Completed") == []


class TestFlattenCheckpointFailure:
    def test_an_outage_still_halts_and_alerts_then_the_exits_go_out(self):
        adapter = _resting_adapter()
        trader, _, alerts = _trader(adapter)
        outage = _store_outage(trader)

        trader.request_flatten("desk asked to close")
        with pytest.raises(OSError, match=OUTAGE):
            trader._poll_cycle()

        assert trader._halted is True
        adapter.place_order.assert_not_called()
        [flatten] = _titled(alerts, "Operator Flatten")
        assert "exit submission failed" in flatten["message"]
        assert "not persisted" in flatten["message"]
        assert trader.halt_reset_readiness().reason == "halt_not_persisted"

        outage["down"] = False
        trader._poll_cycle()

        adapter.cancel_order.assert_not_called()
        assert _submitted(adapter) == [SYMBOLS[0]]
        assert len(trader._active_orders) == len(SYMBOLS)
        assert len(_titled(alerts, "Halt Persisted")) == 1

    def test_a_failed_halt_checkpoint_keeps_the_submitted_exits(self):
        calls: list[str] = []
        adapter = _resting_adapter(calls)
        trader, _, alerts = _trader(adapter)
        outage = _store_outage(trader, calls, halted_only=True)

        trader.request_flatten("desk asked to close")
        with pytest.raises(OSError, match=OUTAGE):
            trader._poll_cycle()

        exits = list(trader._active_orders)
        assert len(exits) == len(SYMBOLS)
        [flatten] = _titled(alerts, "Operator Flatten")
        assert "flattening in progress" in flatten["message"]
        assert "not persisted" in flatten["message"]

        calls.clear()
        with pytest.raises(OSError, match=OUTAGE):
            trader._poll_cycle()
        assert calls == ["save"], "working exits are not polled before the retry"

        outage["down"] = False
        trader._poll_cycle()

        adapter.cancel_order.assert_not_called()
        assert trader._active_orders == exits
        assert not any(order.cancel_requested for order in exits)
        assert len(_titled(alerts, "Halt Persisted")) == 1

    @pytest.mark.parametrize("store_down", [False, True])
    def test_a_halt_inside_the_flatten_cancels_its_exit_as_with_the_store_up(self, store_down):
        adapter = _resting_adapter()
        # Placement fails and the client-id lookup finds nothing.
        adapter.place_order.side_effect = lambda _signal: None
        trader, _, alerts = _trader(adapter)
        # Only the halt's write fails, so the flatten reaches its first placement.
        outage = _store_outage(trader, halted_only=True)
        outage["down"] = store_down

        trader.request_flatten("desk asked to close")
        if store_down:
            with pytest.raises(OSError, match=OUTAGE):
                trader._poll_cycle()
            outage["down"] = False
        else:
            trader._poll_cycle()
        trader._poll_cycle()

        assert len(_titled(alerts, "Ambiguous Order Placement")) == 1
        # Its cancel is owed, so the next cycle's order poll does not halt on it again.
        assert _titled(alerts, "Ambiguous Restored Order") == []
        assert [order.request.symbol for order in trader._active_orders] == SYMBOLS
        assert [order.cancel_requested for order in trader._active_orders] == [True, False, False]
        assert trader.halt_reset_readiness().reason != "halt_not_persisted"


def test_a_checkpoint_failure_outside_a_halt_is_unchanged():
    adapter = _resting_adapter()
    trader, _, alerts = _trader(adapter)
    _store_outage(trader)

    with pytest.raises(OSError, match=OUTAGE):
        trader._execute_live_decision(
            [OrderIntent(action="long", symbol="AAA", quantity=1.0)], _bars(), TEST_CLOCK_NOW
        )

    assert trader._halted is False
    assert trader._halt_unpersisted is False
    assert alerts == []
    adapter.place_order.assert_not_called()
