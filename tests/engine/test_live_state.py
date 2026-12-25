"""Runtime checkpoint serialization and store contract tests."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from librae.core.executor import PositionEvent
from librae.core.strategy import OrderIntent, PortfolioWeights, PositionState
from librae.live.execution_identity import ExecutionIdentity
from librae.live.executor import OrderRequest
from librae.live.state import (
    FundingBar,
    LiveRebalance,
    LiveRuntimeState,
    MemoryLiveStateStore,
    OwedRollOpen,
    PendingFlatten,
    TrackedOrder,
)


def _execution_identity() -> ExecutionIdentity:
    return ExecutionIdentity("fixture", "paper", "fixture", "a" * 24)


def _position() -> PositionState:
    return PositionState(
        symbol="BTC/USDT",
        side="long",
        entry_price=100.0,
        quantity=2.0,
        entry_at=datetime(2025, 1, 1, tzinfo=UTC),
        periods_held=3,
        entry_commission=0.2,
        entry_slippage=0.0,
        entry_tax=0.0,
        total_entry_cost=200.0,
        pending_market_exit_reason="stop_loss",
        group_id="pair-1",
    )


def _order() -> TrackedOrder:
    return TrackedOrder(
        request=OrderRequest(
            client_order_id="strategy-order-1",
            symbol="BTC/USDT",
            side="buy",
            quantity=2.0,
            order_type="limit",
            limit_price=99.0,
            submitted_at=datetime(2025, 1, 2, tzinfo=UTC),
            reference_price=100.0,
        ),
        placement_attempted=True,
        placement_attempted_at=datetime(2025, 1, 2, tzinfo=UTC),
        order_id="broker-1",
        status="partial",
        filled_quantity=0.5,
        filled_notional=49.5,
        commission=0.1,
        executed_at=datetime(2025, 1, 2, 0, 1, tzinfo=UTC),
    )


@pytest.mark.parametrize(
    ("order_type", "limit_price", "expected"),
    [("market", None, "ioc"), ("limit", 99.0, "day")],
)
def test_order_request_resolves_default_time_in_force(order_type, limit_price, expected):
    request = OrderRequest(
        client_order_id="strategy-order-1",
        symbol="BTC/USDT",
        side="buy",
        quantity=2.0,
        order_type=order_type,
        limit_price=limit_price,
        submitted_at=datetime(2025, 1, 2, tzinfo=UTC),
    )
    assert request.time_in_force == expected


def test_order_request_preserves_explicit_time_in_force():
    request = OrderRequest(
        client_order_id="strategy-order-1",
        symbol="BTC/USDT",
        side="buy",
        quantity=2.0,
        order_type="limit",
        limit_price=99.0,
        submitted_at=datetime(2025, 1, 2, tzinfo=UTC),
        time_in_force="fok",
    )
    assert request.time_in_force == "fok"


def test_order_request_rejects_invalid_time_in_force():
    with pytest.raises(ValueError, match="time_in_force"):
        OrderRequest(
            client_order_id="strategy-order-1",
            symbol="BTC/USDT",
            side="buy",
            quantity=2.0,
            order_type="market",
            submitted_at=datetime(2025, 1, 2, tzinfo=UTC),
            time_in_force="gtd",
        )


def test_runtime_state_round_trip_preserves_restart_fields():
    state = LiveRuntimeState(
        state_key="live:abc",
        run_id="run-1",
        config_hash="abc",
        mode="live",
        account_id="default",
        execution_identity=_execution_identity(),
        runtime_revision="revision-a",
        cash=800.0,
        positions={"BTC/USDT": _position()},
        last_prices={"BTC/USDT": 101.0},
        last_cycle_ts=datetime(2025, 1, 2, tzinfo=UTC),
        last_execution_bar_ts={"BTC/USDT": datetime(2025, 1, 2, tzinfo=UTC)},
        execution_bar_filled_quantities={"BTC/USDT": 0.5},
        last_feature_as_of=datetime(2025, 1, 2, 0, 5, tzinfo=UTC),
        last_bar_ts={"BTC/USDT": datetime(2025, 1, 2, tzinfo=UTC)},
        last_financing_ts={"BTC/USDT": datetime(2025, 1, 2, tzinfo=UTC)},
        last_funding_settled_at={"BTC/USDT": datetime(2025, 1, 2, 0, 0, 0, 3000, tzinfo=UTC)},
        pending_decision=[OrderIntent(action="close", symbol="BTC/USDT")],
        pending_decided_at={"BTC/USDT": datetime(2025, 1, 2, 1, tzinfo=UTC)},
        pending_decided_on={"BTC/USDT": datetime(2025, 1, 2, tzinfo=UTC)},
        market_exit_decided_at={"BTC/USDT": datetime(2025, 1, 2, 1, 30, tzinfo=UTC)},
        pending_trigger_at={"BTC/USDT": datetime(2025, 1, 2, 1, tzinfo=UTC)},
        last_trigger_at=datetime(2025, 1, 2, 1, tzinfo=UTC),
        active_orders=[_order()],
        equity_peak=1_050.0,
        prev_equity=1_002.0,
        prev_equity_ts=datetime(2025, 1, 2, tzinfo=UTC),
        prev_equity_base=998.0,
        prev_equity_traded_notional=150.0,
        pending_traded_notional=40.0,
        trade_count=4,
        event_sequence=7,
        period_index=8,
        status_period_count=2,
        halted=True,
        pending_flatten=PendingFlatten(
            reason="drawdown_breach", title="Max Drawdown Breach", detail="drawdown=-25.00%"
        ),
        rebalance_stopped_at=datetime(2025, 1, 2, tzinfo=UTC),
        failed_rebalance_symbols=["BTC/USDT"],
        entries_paused=True,
        unstarted_groups=["pair"],
        adv_session_labels={"BTC/USDT": "2025-01-02"},
        adv_filled_quantities={"BTC/USDT": 0.5},
    )

    restored = LiveRuntimeState.from_dict(state.to_dict())

    assert restored == state


@pytest.mark.parametrize(
    ("reason", "quantity"),
    [(None, 1.0), ("liquidation", -1.0), ("liquidation", 0.0), ("liquidation", 3.0)],
    ids=["without-reason", "negative", "zero", "above-position"],
)
def test_a_checkpoint_refuses_a_queued_exit_quantity_no_engine_writes(reason, quantity):
    """A queued quantity belongs to a queued exit and is part of the position."""
    raw = LiveRuntimeState(
        state_key="sim:abc",
        run_id="run-1",
        config_hash="abc",
        mode="sim",
        account_id="default",
        cash=1_000.0,
        positions={"BTC/USDT": _position()},
    ).to_dict()
    raw["positions"]["BTC/USDT"]["pending_market_exit_reason"] = reason
    raw["positions"]["BTC/USDT"]["pending_market_exit_quantity"] = quantity

    with pytest.raises(ValueError, match="BTC/USDT"):
        LiveRuntimeState.from_dict(raw)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("quantity", True),
        ("quantity", float("inf")),
        ("quantity", float("nan")),
        ("quantity", -1.0),
        ("quantity", 1e-10),
        ("pending_market_exit_quantity", True),
        ("pending_market_exit_quantity", float("inf")),
        ("pending_market_exit_quantity", float("nan")),
        ("pending_market_exit_quantity", 1e-10),
    ],
)
def test_a_checkpoint_refuses_a_stored_quantity_before_it_is_snapped(field, value):
    """The stored values are checked as stored: a boolean is not coerced to 1.0,
    an infinite one does not overflow, and one within the zero tolerance is not
    snapped to an empty position or queued exit."""
    raw = LiveRuntimeState(
        state_key="sim:abc",
        run_id="run-1",
        config_hash="abc",
        mode="sim",
        account_id="default",
        cash=1_000.0,
        positions={"BTC/USDT": _position()},
    ).to_dict()
    raw["positions"]["BTC/USDT"]["pending_market_exit_reason"] = "liquidation"
    raw["positions"]["BTC/USDT"][field] = value

    with pytest.raises(ValueError, match="BTC/USDT"):
        LiveRuntimeState.from_dict(raw)


def test_a_checkpoint_keeps_no_instrument_step() -> None:
    """The step is the instrument's, set again on restore, so the checkpoint
    keeps the shape it had and a stale step cannot outlive a spec change."""
    position = _position()
    position.quantity_step = 0.001
    state = LiveRuntimeState(
        state_key="sim:abc",
        run_id="run-1",
        config_hash="abc",
        mode="sim",
        account_id="default",
        cash=1_000.0,
        positions={"BTC/USDT": position},
    )

    stored = state.to_dict()["positions"]["BTC/USDT"]

    assert "quantity_step" not in stored and "_quantity_step" not in stored
    assert LiveRuntimeState.from_dict(state.to_dict()).positions["BTC/USDT"].quantity_step is None


@pytest.mark.parametrize("runtime_revision", [None, "", "   "])
def test_live_runtime_state_requires_non_empty_runtime_revision(runtime_revision):
    with pytest.raises(ValueError, match="runtime_revision"):
        LiveRuntimeState(
            state_key="live:abc",
            run_id="run-1",
            config_hash="abc",
            mode="live",
            account_id="default",
            runtime_revision=runtime_revision,
            cash=1_000.0,
        )


def test_exact_future_order_identity_survives_checkpoint_round_trip():
    order = TrackedOrder(
        request=OrderRequest(
            client_order_id="strategy-es-1",
            symbol="ES_202609",
            venue_symbol="ES",
            side="buy",
            quantity=1.0,
            order_type="market",
            submitted_at=datetime(2025, 1, 2, tzinfo=UTC),
            reference_price=100.0,
            security_type="FUT",
            exchange="CME",
            currency="USD",
            contract_month="202609",
        )
    )

    restored = TrackedOrder.from_dict(order.to_dict())

    assert restored.request.symbol == "ES_202609"
    assert restored.request.venue_symbol == "ES"
    assert restored.request.contract_month == "202609"


def _filled(side: str, average_price: float) -> TrackedOrder:
    return TrackedOrder(
        request=OrderRequest(
            client_order_id="strategy-order-1",
            symbol="BTC/USDT",
            side=side,
            quantity=2.0,
            order_type="market",
            submitted_at=datetime(2025, 1, 2, tzinfo=UTC),
            reference_price=100.0,
        ),
        status="filled",
        filled_quantity=2.0,
        filled_notional=2.0 * average_price,
    )


@pytest.mark.parametrize(
    ("side", "average_price", "expected"),
    [
        ("buy", 101.0, 0.01),
        ("sell", 99.0, 0.01),
        ("buy", 99.0, -0.01),
        ("sell", 101.0, -0.01),
    ],
)
def test_implementation_shortfall_is_positive_when_the_fill_is_adverse(
    side, average_price, expected
):
    assert _filled(side, average_price).implementation_shortfall == pytest.approx(expected)


def test_implementation_shortfall_is_unmeasured_before_any_fill():
    order = _filled("buy", 101.0)
    order.filled_quantity = 0.0
    order.filled_notional = 0.0

    assert order.implementation_shortfall is None


def test_reference_price_and_shortfall_survive_checkpoint_round_trip():
    restored = TrackedOrder.from_dict(_filled("sell", 99.0).to_dict())

    assert restored.request.reference_price == 100.0
    assert restored.implementation_shortfall == pytest.approx(0.01)


def test_tracked_order_requires_the_decision_reference_price():
    request = OrderRequest(
        client_order_id="strategy-order-1",
        symbol="BTC/USDT",
        side="buy",
        quantity=2.0,
        order_type="market",
        submitted_at=datetime(2025, 1, 2, tzinfo=UTC),
    )

    with pytest.raises(ValueError, match="reference_price"):
        TrackedOrder(request=request)


@pytest.mark.parametrize("reference_price", [0.0, -1.0, float("nan"), float("inf")])
def test_order_request_rejects_an_invalid_reference_price(reference_price):
    with pytest.raises(ValueError, match="reference_price"):
        OrderRequest(
            client_order_id="strategy-order-1",
            symbol="BTC/USDT",
            side="buy",
            quantity=2.0,
            order_type="market",
            submitted_at=datetime(2025, 1, 2, tzinfo=UTC),
            reference_price=reference_price,
        )


def test_live_rebalance_round_trip_and_memory_store_isolation():
    """pending_decision is always plain OrderIntents (validate_strategy_decision
    requires PortfolioWeights/grouped OrderIntents to be immediately
    executable, so they never sit as pending state); live_rebalance is the
    separate, still-PortfolioWeights-typed state for an in-flight leg-by-leg
    rebalance.
    """
    store = MemoryLiveStateStore()
    targets = PortfolioWeights(weights={"AAA": 0.6, "BBB": 0.4})
    state = LiveRuntimeState(
        state_key="sim:abc",
        run_id="run-1",
        config_hash="abc",
        mode="sim",
        account_id="default",
        cash=1_000.0,
        pending_decision=[OrderIntent(action="long", symbol="CCC", quantity=1.0)],
        live_rebalance=LiveRebalance(
            targets=targets,
            reference_prices={"AAA": 100.0, "BBB": 200.0},
            reference_volumes={"AAA": 1_000.0, "BBB": None},
            lagged_adv_by_symbol={"AAA": 10_000.0},
            decided_at=datetime(2025, 1, 1, tzinfo=UTC),
            next_sequence=1,
            execution_bar_ts=datetime(2025, 1, 2, tzinfo=UTC),
            delay_bars=1,
            filled_bar_quantity_by_symbol={"AAA": 5.0},
        ),
        equity_peak=1_000.0,
        prev_equity=1_000.0,
    )
    store.save(state)

    first = store.load(state.state_key)
    assert first is not None
    first.cash = 0.0
    second = store.load(state.state_key)

    assert second is not None
    assert second.cash == 1_000.0
    assert second.pending_decision == state.pending_decision


def test_pending_order_intents_round_trip_through_to_dict():
    decision = [
        OrderIntent(action="long", symbol="AAA", quantity=1.0),
        OrderIntent(action="short", symbol="BBB", quantity=2.0),
    ]
    state = LiveRuntimeState(
        state_key="live:abc",
        run_id="run-1",
        config_hash="abc",
        mode="sim",
        account_id="default",
        cash=1_000.0,
        pending_decision=decision,
        equity_peak=1_000.0,
        prev_equity=1_000.0,
    )

    raw = state.to_dict()
    restored = LiveRuntimeState.from_dict(raw)

    assert raw["pending_decision"] == {
        "type": "order_intents",
        "intents": [
            {
                "action": "long",
                "symbol": "AAA",
                "quantity": 1.0,
                "reason": "",
                "limit_price": None,
                "stop_price": None,
                "take_profit_price": None,
                "group_id": None,
                "time_in_force": None,
            },
            {
                "action": "short",
                "symbol": "BBB",
                "quantity": 2.0,
                "reason": "",
                "limit_price": None,
                "stop_price": None,
                "take_profit_price": None,
                "group_id": None,
                "time_in_force": None,
            },
        ],
    }
    assert restored.pending_decision == decision


def test_pending_portfolio_weights_round_trip_through_to_dict():
    decision = PortfolioWeights(weights={"AAA": 0.6, "BBB": -0.4}, reason="rebalance")
    state = LiveRuntimeState(
        state_key="sim:abc",
        run_id="run-1",
        config_hash="abc",
        mode="sim",
        account_id="default",
        cash=1_000.0,
        pending_decision=decision,
        equity_peak=1_000.0,
        prev_equity=1_000.0,
    )

    raw = state.to_dict()
    restored = LiveRuntimeState.from_dict(raw)

    assert raw["pending_decision"] == {
        "type": "portfolio_weights",
        "weights": {"AAA": 0.6, "BBB": -0.4},
        "reason": "rebalance",
    }
    assert restored.pending_decision == decision


@pytest.mark.parametrize(
    ("pending_decision", "error", "match"),
    [
        ([], TypeError, "must be an object"),
        ({"type": "unknown"}, ValueError, "unknown pending decision type"),
        ({"type": "order_intents"}, ValueError, "malformed order_intents"),
        (
            {"type": "order_intents", "intents": {}},
            TypeError,
            "requires a list of objects",
        ),
        (
            {"type": "portfolio_weights", "weights": {"AAA": 1.0}},
            ValueError,
            "malformed portfolio_weights",
        ),
        (
            {"type": "portfolio_weights", "weights": [], "reason": ""},
            TypeError,
            "requires a weights object",
        ),
    ],
)
def test_runtime_state_rejects_malformed_pending_decision(
    pending_decision: object,
    error: type[Exception],
    match: str,
) -> None:
    raw = LiveRuntimeState(
        state_key="sim:abc",
        run_id="run-1",
        config_hash="abc",
        mode="sim",
        account_id="default",
        cash=1_000.0,
    ).to_dict()
    raw["pending_decision"] = pending_decision

    with pytest.raises(error, match=match):
        LiveRuntimeState.from_dict(raw)


def test_memory_store_keeps_a_recorded_error_when_a_later_save_carries_none():
    """The same rule as the durable store: a restored order carries no error."""
    store = MemoryLiveStateStore()
    state = LiveRuntimeState(
        state_key="sim:abc",
        run_id="run-1",
        config_hash="abc",
        mode="sim",
        account_id="default",
        cash=1_000.0,
    )
    failed = replace(_order(), error="TimeoutError: read timed out")

    store.save(state, [failed])
    store.save(state, [TrackedOrder.from_dict(failed.to_dict())])

    assert store.orders["strategy-order-1"].error == "TimeoutError: read timed out"
    store.save(state, [replace(failed, error="OrderRejectedError: newer")])
    assert store.orders["strategy-order-1"].error == "OrderRejectedError: newer"


def test_memory_store_lease_is_exclusive_until_release():
    store = MemoryLiveStateStore()

    assert store.acquire_lease("live:abc") is True
    assert store.acquire_lease("live:abc") is False
    store.release_lease("live:abc")
    assert store.acquire_lease("live:abc") is True


@pytest.mark.parametrize("version_delta", [-7, 1])
def test_runtime_state_rejects_non_current_schema(version_delta):
    raw = LiveRuntimeState(
        state_key="sim:abc",
        run_id="run-1",
        config_hash="abc",
        mode="sim",
        account_id="default",
        cash=1_000.0,
        equity_peak=1_000.0,
        prev_equity=1_000.0,
    ).to_dict()
    raw["schema_version"] += version_delta

    with pytest.raises(ValueError, match=r"this build writes version \d+"):
        LiveRuntimeState.from_dict(raw)


def _roll_leg() -> TrackedOrder:
    return TrackedOrder(
        request=OrderRequest(
            client_order_id="strategy-TXR1-rollopen-1",
            symbol="TXR1",
            side="buy",
            quantity=2.0,
            order_type="market",
            submitted_at=datetime(2025, 1, 2, tzinfo=UTC),
            reason="roll",
            venue_symbol="TXFA5",
            security_type="FUT",
            contract_month="202501",
            reference_price=20_000.0,
        ),
        not_before=datetime(2025, 1, 2, 7, tzinfo=UTC),
        roll=True,
        roll_group_id="pair",
    )


_FUNDING_BARS = {
    "BTC/USDT:USDT": {
        datetime(2025, 1, 2, 7, tzinfo=UTC): FundingBar(
            side="short",
            quantity=0.5,
            mark_price=90_000.0,
            entry_at=datetime(2025, 1, 2, 3, tzinfo=UTC),
            group_id="pair",
            payments=1,
        ),
        datetime(2025, 1, 2, 8, tzinfo=UTC): None,
    }
}


_UNDELIVERED = [
    (
        PositionEvent(
            ts=datetime(2025, 1, 2, 8, 0, 0, 123456, tzinfo=UTC),
            symbol="MXR1",
            side="long",
            event_type="reduce",
            fill_quantity=1.0,
            price=0.1 + 0.2,
            entry_price=100.0,
            remaining_quantity=2.0,
            notional=5.0,
            commission=1.0,
            slippage=0.0,
            tax=0.1,
            realized_pnl=-3.0,
            net_return=-1.5,
            entry_at=datetime(2025, 1, 2, 3, tzinfo=UTC),
            periods_held=4,
            reason="exit",
            group_id="pair",
            time_in_force="day",
            leverage=None,
            contract="MXF202501",
        ),
        7,
    ),
    (
        PositionEvent(
            ts=datetime(2025, 1, 2, 9, tzinfo=UTC),
            symbol="BTC/USDT:USDT",
            side="short",
            event_type="open",
            fill_quantity=0.5,
            price=90_000.0,
            entry_price=90_000.0,
            remaining_quantity=0.5,
            notional=45_000.0,
            commission=0.0,
            slippage=0.0,
            tax=0.0,
        ),
        8,
    ),
]


def _checkpoint_with_decision_times_and_entered_groups() -> dict:
    return LiveRuntimeState(
        state_key="sim:abc",
        run_id="run-1",
        config_hash="abc",
        mode="sim",
        account_id="default",
        cash=1_000.0,
        pending_trigger_at={"BTC/USDT": datetime(2025, 1, 2, 1, tzinfo=UTC)},
        last_trigger_at=datetime(2025, 1, 2, 1, tzinfo=UTC),
        entered_groups=["pair"],
        active_orders=[_roll_leg()],
        owed_roll_opens={"MXR1": OwedRollOpen("short", 3.0, "pair")},
        funding_bars=_FUNDING_BARS,
        pending_position_events=_UNDELIVERED,
        event_sequence=8,
    ).to_dict()


def _before_pending_position_events(raw: dict) -> dict:
    del raw["pending_position_events"]
    return raw


def _before_funding_bars(raw: dict) -> dict:
    del _before_pending_position_events(raw)["funding_bars"]
    return raw


def _before_owed_roll_opens(raw: dict) -> dict:
    del _before_funding_bars(raw)["owed_roll_opens"]
    return raw


def _before_live_rolls(raw: dict) -> dict:
    for order in _before_owed_roll_opens(raw)["active_orders"]:
        del order["not_before"], order["roll"], order["roll_group_id"]
    return raw


def test_a_roll_leg_survives_a_checkpoint_round_trip():
    [restored] = LiveRuntimeState.from_dict(
        _checkpoint_with_decision_times_and_entered_groups()
    ).active_orders

    assert restored == _roll_leg()


def test_an_owed_roll_open_survives_a_checkpoint_round_trip():
    restored = LiveRuntimeState.from_dict(_checkpoint_with_decision_times_and_entered_groups())

    assert restored.owed_roll_opens == {"MXR1": OwedRollOpen("short", 3.0, "pair")}


@pytest.mark.parametrize(
    ("owed", "message"),
    [
        ({"side": "buy", "quantity": 1.0, "group_id": None}, "long or short"),
        ({"side": "long", "quantity": 0.0, "group_id": None}, "not a positive quantity"),
    ],
)
def test_a_checkpoint_refuses_an_owed_roll_open_no_engine_writes(owed, message):
    raw = _checkpoint_with_decision_times_and_entered_groups()
    raw["owed_roll_opens"] = {"MXR1": owed}

    with pytest.raises(ValueError, match=message):
        LiveRuntimeState.from_dict(raw)


def test_funding_bars_survive_a_checkpoint_round_trip():
    raw = json.loads(json.dumps(_checkpoint_with_decision_times_and_entered_groups()))

    assert LiveRuntimeState.from_dict(raw).funding_bars == _FUNDING_BARS


def test_a_funding_bar_takes_any_price_an_accrual_does():
    raw = _checkpoint_with_decision_times_and_entered_groups()
    [bars] = raw["funding_bars"].values()
    next(iter(bars.values()))["mark_price"] = 1e-10

    [restored] = LiveRuntimeState.from_dict(raw).funding_bars.values()

    assert next(iter(restored.values())).mark_price == 1e-10


@pytest.mark.parametrize(
    "wrong",
    [
        {"side": "flat"},
        {"quantity": 0.0},
        {"mark_price": 0.0},
        {"mark_price": float("inf")},
        {"payments": -1},
        {"payments": True},
    ],
)
def test_a_checkpoint_refuses_a_funding_bar_no_engine_writes(wrong):
    raw = _checkpoint_with_decision_times_and_entered_groups()
    [bars] = raw["funding_bars"].values()
    next(iter(bars.values())).update(wrong)

    with pytest.raises(ValueError, match="a funding bar"):
        LiveRuntimeState.from_dict(raw)


def test_undelivered_position_events_survive_a_checkpoint_round_trip():
    raw = json.loads(json.dumps(_checkpoint_with_decision_times_and_entered_groups()))

    assert LiveRuntimeState.from_dict(raw).pending_position_events == _UNDELIVERED


def test_version_41_loads_without_undelivered_position_events():
    """None of its builds recorded them."""
    raw = _before_pending_position_events(_checkpoint_with_decision_times_and_entered_groups())
    raw["schema_version"] = 41

    restored = LiveRuntimeState.from_dict(raw)

    assert restored.pending_position_events == []
    assert restored.event_sequence == 8
    assert restored.funding_bars == _FUNDING_BARS


def test_version_40_loads_without_funding_bars():
    """None of its builds recorded them."""
    raw = _before_funding_bars(_checkpoint_with_decision_times_and_entered_groups())
    raw["schema_version"] = 40

    restored = LiveRuntimeState.from_dict(raw)

    assert restored.funding_bars == {}
    assert restored.owed_roll_opens == {"MXR1": OwedRollOpen("short", 3.0, "pair")}


def test_version_39_loads_without_owed_roll_opens():
    """None of its builds recorded one."""
    raw = _before_owed_roll_opens(_checkpoint_with_decision_times_and_entered_groups())
    raw["schema_version"] = 39

    restored = LiveRuntimeState.from_dict(raw)

    assert restored.owed_roll_opens == {}
    assert restored.active_orders == [_roll_leg()]


def test_version_38_loads_its_orders_as_no_roll():
    """Only a live roll sets them, and none ran before."""
    raw = _before_live_rolls(_checkpoint_with_decision_times_and_entered_groups())
    raw["schema_version"] = 38

    restored = LiveRuntimeState.from_dict(raw)

    [order] = restored.active_orders
    assert (order.not_before, order.roll, order.roll_group_id) == (None, False, None)
    assert restored.entered_groups == ["pair"]


def test_version_37_loads_without_entered_groups():
    """Only a live run's queued groups set them, and none ran live before."""
    raw = _before_live_rolls(_checkpoint_with_decision_times_and_entered_groups())
    raw["schema_version"] = 37
    del raw["entered_groups"]

    restored = LiveRuntimeState.from_dict(raw)

    assert restored.entered_groups == []
    assert restored.pending_trigger_at == {"BTC/USDT": datetime(2025, 1, 2, 1, tzinfo=UTC)}
    assert restored.last_trigger_at == datetime(2025, 1, 2, 1, tzinfo=UTC)


def test_version_36_loads_without_decision_times_either():
    """Only a run with decide_at writes them, and none ran in sim or live before."""
    raw = _before_live_rolls(_checkpoint_with_decision_times_and_entered_groups())
    raw["schema_version"] = 36
    del raw["pending_trigger_at"], raw["last_trigger_at"], raw["entered_groups"]

    restored = LiveRuntimeState.from_dict(raw)

    assert restored.pending_trigger_at == {}
    assert restored.last_trigger_at is None
    assert restored.entered_groups == []


def test_entered_groups_survive_a_checkpoint_round_trip():
    raw = _checkpoint_with_decision_times_and_entered_groups()

    assert LiveRuntimeState.from_dict(raw).entered_groups == ["pair"]


def test_runtime_state_rejects_missing_required_fact_instead_of_defaulting():
    raw = LiveRuntimeState(
        state_key="sim:abc",
        run_id="run-1",
        config_hash="abc",
        mode="sim",
        account_id="default",
        cash=1_000.0,
        equity_peak=1_000.0,
        prev_equity=1_000.0,
    ).to_dict()
    del raw["adv_filled_quantities"]

    with pytest.raises(KeyError, match="adv_filled_quantities"):
        LiveRuntimeState.from_dict(raw)


def test_live_runtime_state_rejects_missing_revision_in_current_schema():
    raw = LiveRuntimeState(
        state_key="live:abc",
        run_id="run-1",
        config_hash="abc",
        mode="live",
        account_id="default",
        execution_identity=_execution_identity(),
        runtime_revision="revision-a",
        cash=1_000.0,
    ).to_dict()
    del raw["runtime_revision"]

    with pytest.raises(KeyError, match="runtime_revision"):
        LiveRuntimeState.from_dict(raw)


def test_runtime_state_rejects_attempted_order_without_attempt_time():
    state = LiveRuntimeState(
        state_key="live:abc",
        run_id="run-1",
        config_hash="abc",
        mode="live",
        account_id="default",
        execution_identity=_execution_identity(),
        runtime_revision="revision-a",
        cash=1_000.0,
        active_orders=[_order()],
        equity_peak=1_000.0,
        prev_equity=1_000.0,
    )
    raw = state.to_dict()
    raw["active_orders"][0]["placement_attempted_at"] = None

    with pytest.raises(ValueError, match="missing placement_attempted_at"):
        LiveRuntimeState.from_dict(raw)
