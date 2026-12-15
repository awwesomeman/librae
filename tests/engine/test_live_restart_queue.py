"""Live orders a previous process queued and never sent, met again at startup.

An entry among them is dropped with a ``decision_skipped`` event (reason
``planned_before_restart``): it was decided on bars from before the restart.
Exits still go out, and so do the legs of a group that has started.
"""

from __future__ import annotations

from librae.core.strategy import OrderIntent
from librae.live.state import MemoryLiveStateStore

from tests.engine.live_factories import (
    TEST_CLOCK_NOW,
    _HoldStrategy,
    _test_cfg,
    make_live_trader,
)
from tests.engine.test_live_flatten import SYMBOLS, _adapter, _bars, _trader
from tests.engine.test_live_operator_halt import _resting
from tests.engine.test_live_runner import _broker_report


def _pair() -> list[OrderIntent]:
    return [
        OrderIntent(action="long", symbol="AAA", quantity=1.0, group_id="pair"),
        OrderIntent(action="long", symbol="BBB", quantity=1.0, group_id="pair"),
    ]


def _restart(store, adapter, held: set[str]):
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
    restarted._initialize_run()
    restarted._advance_live_orders()
    return restarted, events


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
    store = MemoryLiveStateStore(restart_durable_for_tests=True)
    trader, _, _ = _trader(_adapter(below_minimum=""), state_store=store)
    trader._advance_live_orders = lambda **_kwargs: None  # the process dies here
    closes = [OrderIntent(action="close", symbol=symbol) for symbol in ("AAA", "BBB")]
    trader._execute_live_decision(closes, _bars(), TEST_CLOCK_NOW)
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


def test_a_group_with_no_leg_sent_is_dropped_whole():
    store = MemoryLiveStateStore(restart_durable_for_tests=True)
    trader, _, _ = _trader(_adapter(below_minimum=""), state_store=store)
    trader._positions = {}
    trader._advance_live_orders = lambda **_kwargs: None  # the process dies here
    trader._execute_live_decision(_pair(), _bars(), TEST_CLOCK_NOW)
    adapter = _adapter(below_minimum="")

    restarted, events = _restart(store, adapter, held=set())

    adapter.place_order.assert_not_called()
    assert restarted._active_orders == []
    assert restarted._unstarted_groups == set()
    assert _dropped(events) == [("AAA", "open"), ("BBB", "open")]
