"""Live orders a previous process queued and never sent, met again at startup.

An entry among them is dropped with a ``decision_skipped`` event (reason
``planned_before_restart``): it was decided on bars from before the restart.
Exits still go out, and so do the entries of a group whose entry already went
out, which hedge it.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from librae.core.strategy import OrderIntent, PortfolioWeights
from librae.live.state import MemoryLiveStateStore

from tests.engine.live_factories import (
    TEST_CLOCK_NOW,
    _HoldStrategy,
    _test_cfg,
    capture_alerts,
    make_live_trader,
)
from tests.engine.test_live_flatten import SYMBOLS, _adapter, _bars, _position, _trader
from tests.engine.test_live_operator_halt import _resting
from tests.engine.test_live_runner import _broker_report


def _pair() -> list[OrderIntent]:
    return [
        OrderIntent(action="long", symbol="AAA", quantity=1.0, group_id="pair"),
        OrderIntent(action="long", symbol="BBB", quantity=1.0, group_id="pair"),
    ]


def _new_process(store, adapter, held: set[str]):
    """A new process on ``store`` whose venue holds one lot of each of ``held``."""
    adapter.get_position.side_effect = lambda request: {
        "symbol": request.symbol,
        "size": 1.0 if request.symbol in held else 0.0,
        "avg_price": 100.0,
        "unrealized_pnl": 0.0,
    }
    events: list = []
    restarted = make_live_trader(
        _HoldStrategy(),
        adapter,
        state_store=store,
        config=_test_cfg(mode="live", symbols=SYMBOLS),
        on_runtime_event=events.append,
    )
    return restarted, events


def _restart(store, adapter, held: set[str]):
    restarted, events = _new_process(store, adapter, held)
    restarted._initialize_run()
    restarted._advance_live_orders()
    return restarted, events


def _died_before_sending(decision, positions=None):
    """A store holding ``decision`` queued by a process that died before sending any of it."""
    store = MemoryLiveStateStore(restart_durable_for_tests=True)
    trader, _, _ = _trader(_adapter(below_minimum=""), state_store=store)
    if positions is not None:
        trader._positions = positions
    trader._advance_live_orders = lambda **_kwargs: None  # the process dies here
    trader._execute_live_decision(decision, _bars(), TEST_CLOCK_NOW)
    return store


def _effects(adapter) -> list[tuple[str, str]]:
    return [
        (call.args[0]["canonical_symbol"], call.args[0]["position_effect"])
        for call in adapter.place_order.call_args_list
    ]


def _dropped(events) -> list[tuple[str, str]]:
    return [
        (event.symbol, event.detail["position_effect"])
        for event in events
        if event.event_type == "decision_skipped"
        and event.detail["reason"] == "planned_before_restart"
    ]


def test_queued_exits_still_go_out():
    closes = [OrderIntent(action="close", symbol=symbol) for symbol in ("AAA", "BBB")]
    store = _died_before_sending(closes)
    adapter = _adapter(below_minimum="")

    restarted, events = _restart(store, adapter, held=set(SYMBOLS))

    assert _effects(adapter) == [("AAA", "close"), ("BBB", "close")]
    assert set(restarted._positions) == {"DUST"}
    assert _dropped(events) == []


def test_a_group_with_a_leg_sent_finishes():
    store = MemoryLiveStateStore(restart_durable_for_tests=True)
    working = _adapter(below_minimum="")
    working.place_order.side_effect = lambda signal: _resting(signal["client_order_id"])
    trader, _, _ = _trader(working, state_store=store)
    trader._positions = {}
    trader._execute_live_decision(_pair(), _bars(), TEST_CLOCK_NOW)
    adapter = _adapter(below_minimum="")
    adapter.get_order.side_effect = lambda order_id, _symbol: _broker_report(
        order_id=order_id, quantity=1.0
    )

    restarted, events = _restart(store, adapter, held={"AAA"})

    assert _effects(adapter) == [("BBB", "open")]
    assert set(restarted._positions) == {"AAA", "BBB"}
    assert _dropped(events) == []


def _sent_first_leg_then_died(decision, positions):
    """A store holding ``decision`` whose first leg went out and rests, by a process now gone."""
    store = MemoryLiveStateStore(restart_durable_for_tests=True)
    working = _adapter(below_minimum="")
    working.place_order.side_effect = lambda signal: _resting(signal["client_order_id"])
    trader, _, _ = _trader(working, state_store=store)
    trader._positions = positions
    trader._execute_live_decision(decision, _bars(), TEST_CLOCK_NOW)
    first, second = trader._active_orders
    assert first.placement_attempted and not second.placement_attempted
    return store


@pytest.mark.parametrize(
    ("polled", "venue_aaa", "still_working"),
    [
        (lambda order_id: _broker_report(order_id=order_id, quantity=1.0), 0.0, False),
        (lambda order_id: _resting(order_id), 1.0, True),
        (
            lambda order_id: {
                **_broker_report(order_id=order_id, quantity=1.0, filled=0.4),
                "status": "partially_filled",
            },
            0.6,
            True,
        ),
    ],
    ids=["exit-filled", "exit-working", "exit-partly-filled"],
)
def test_a_group_whose_only_sent_leg_was_an_exit_loses_its_entries(
    polled, venue_aaa, still_working
):
    """Its sent exit needs no hedge, so its entry would only trade an old decision."""
    rotation = [
        OrderIntent(action="close", symbol="AAA", group_id="rotation"),
        OrderIntent(action="long", symbol="BBB", quantity=1.0, group_id="rotation"),
    ]
    held = replace(_position("AAA"), group_id="rotation")
    store = _sent_first_leg_then_died(rotation, {"AAA": held})
    adapter = _adapter(below_minimum="")
    adapter.get_order.side_effect = lambda order_id, _symbol: polled(order_id)
    restarted, events = _new_process(store, adapter, held=set())
    adapter.get_position.side_effect = lambda request: {
        "symbol": request.symbol,
        "size": venue_aaa if request.symbol == "AAA" else 0.0,
        "avg_price": 100.0,
        "unrealized_pnl": 0.0,
    }

    restarted._initialize_run()
    restarted._advance_live_orders()

    adapter.place_order.assert_not_called()
    assert _dropped(events) == [("BBB", "open")]
    assert [order.request.symbol for order in restarted._active_orders] == (
        ["AAA"] if still_working else []
    )


def test_a_group_whose_add_filled_during_the_restart_keeps_its_entries():
    """The add went out, so the rest of its group hedges it."""
    pair = [
        OrderIntent(action="long", symbol="AAA", quantity=1.0, group_id="pair"),
        OrderIntent(action="long", symbol="BBB", quantity=1.0, group_id="pair"),
    ]
    held = replace(_position("AAA"), group_id="pair")
    store = _sent_first_leg_then_died(pair, {"AAA": held})
    adapter = _adapter(below_minimum="")
    adapter.get_order.side_effect = lambda order_id, _symbol: _broker_report(
        order_id=order_id, quantity=1.0
    )
    restarted, events = _new_process(store, adapter, held=set())
    adapter.get_position.side_effect = lambda request: {
        "symbol": request.symbol,
        "size": 2.0 if request.symbol == "AAA" else 0.0,
        "avg_price": 100.0,
        "unrealized_pnl": 0.0,
    }

    restarted._initialize_run()
    restarted._advance_live_orders()

    assert _effects(adapter) == [("BBB", "open")]
    assert restarted._positions["AAA"].quantity == pytest.approx(2.0)
    assert _dropped(events) == []


def test_a_group_with_no_leg_sent_loses_its_entries():
    store = _died_before_sending(_pair(), positions={})
    adapter = _adapter(below_minimum="")

    restarted, events = _restart(store, adapter, held=set())

    adapter.place_order.assert_not_called()
    assert restarted._active_orders == []
    assert restarted._unstarted_groups == set()
    assert _dropped(events) == [("AAA", "open"), ("BBB", "open")]


def test_a_group_with_no_leg_sent_keeps_its_exit():
    rotation = [
        OrderIntent(action="close", symbol="AAA", group_id="rotation"),
        OrderIntent(action="long", symbol="BBB", quantity=1.0, group_id="rotation"),
    ]
    held = replace(_position("AAA"), group_id="rotation")
    store = _died_before_sending(rotation, positions={"AAA": held})
    adapter = _adapter(below_minimum="")

    restarted, events = _restart(store, adapter, held={"AAA"})

    assert _effects(adapter) == [("AAA", "close")]
    assert restarted._positions == {}
    assert _dropped(events) == [("BBB", "open")]


def test_a_rebalance_leg_queued_before_the_restart_is_replanned_not_sent():
    store = _died_before_sending(PortfolioWeights({"AAA": 0.5}), positions={})
    adapter = _adapter(below_minimum="")

    restarted, events = _restart(store, adapter, held=set())

    adapter.place_order.assert_not_called()
    assert restarted._active_orders == []
    assert restarted._live_rebalance is not None  # the next bar replans it
    assert _dropped(events) == [("AAA", "open")]


class _DownAtTheDrop(MemoryLiveStateStore):
    """Goes down at the write that records an unsent order as cancelled."""

    down = False

    def save(self, state, orders=()):
        if any(not row.placement_attempted and row.status == "cancelled" for row in orders):
            self.down = True
        if self.down:
            raise OSError("checkpoint store unavailable")
        super().save(state, orders)


def test_a_drop_the_store_refuses_fails_the_start_and_records_nothing():
    store = _DownAtTheDrop(restart_durable_for_tests=True)
    trader, _, _ = _trader(_adapter(below_minimum=""), state_store=store)
    trader._positions = {}
    trader._advance_live_orders = lambda **_kwargs: None  # the process dies here
    trader._execute_live_decision(_pair(), _bars(), TEST_CLOCK_NOW)
    adapter = _adapter(below_minimum="")
    restarted, events = _new_process(store, adapter, held=set())
    alerts = capture_alerts(restarted)

    with pytest.raises(OSError, match="checkpoint store"):
        restarted._initialize_run()

    adapter.place_order.assert_not_called()
    assert [order.request.symbol for order in restarted._active_orders] == ["AAA", "BBB"]
    assert all(order.status == "submitted" for order in restarted._active_orders)
    assert restarted._unstarted_groups == {"pair"}
    assert _dropped(events) == []
    assert [alert for alert in alerts if alert["kind"] == "decision_skipped"] == []
