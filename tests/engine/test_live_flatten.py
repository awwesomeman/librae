"""Closing the account must reach every position the venue can still take.

An ungrouped reduce/close that the adapter rejects as below the venue minimum
is skipped for that symbol, recorded, and alerted once, while the remaining
exits still go out. Entries and every other preparation error stay fail-closed.
A drawdown or flatten exit that ends rejected, cancelled or timed out is
skipped the same way, while a close that only borrows a recovery reason on a
running account keeps halting. An operator flatten runs the drawdown path's
close-everything-and-halt on the polling thread, so the caller's thread never
touches engine state.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from threading import Lock, Thread, get_ident
from unittest.mock import MagicMock

import pytest
from librae.core.executor import REASON_OPERATOR_FLATTEN
from librae.core.run_config import RiskPolicy
from librae.core.strategy import OrderIntent, PortfolioWeights, PositionState, Strategy
from librae.live.executor import OrderBelowVenueMinimumError, OrderRejectedError, OrderRequest
from librae.live.interfaces import BrokerSessionLostError
from librae.live.state import LiveRebalance, MemoryLiveStateStore, TrackedOrder

from tests.ccxt_standin import build_crypto_adapter, errors
from tests.engine.live_factories import (
    TEST_CLOCK_NOW,
    _HoldStrategy,
    _test_cfg,
    capture_alerts,
    make_live_runner,
    make_live_trader,
    titled,
    with_run_leases,
)
from tests.engine.test_live_runner import _broker_report, _mock_order_adapter

SYMBOLS = ["AAA", "BBB", "DUST"]


def _position(symbol: str, quantity: float = 1.0) -> PositionState:
    return PositionState(
        symbol=symbol,
        side="long",
        entry_price=100.0,
        quantity=quantity,
        entry_at=datetime(2025, 1, 1, tzinfo=UTC),
        periods_held=1,
        entry_commission=0.0,
        entry_slippage=0.0,
        entry_tax=0.0,
        total_entry_cost=100.0 * quantity,
    )


def _adapter(below_minimum: str = "DUST"):
    adapter = _mock_order_adapter()

    def prepare_order(signal):
        if signal["canonical_symbol"] == below_minimum:
            raise OrderBelowVenueMinimumError(f"{below_minimum} notional 1.0 is below minimum 5")
        return signal

    adapter.prepare_order.side_effect = prepare_order
    adapter.place_order.side_effect = lambda signal: _broker_report(
        order_id=signal["client_order_id"], quantity=signal["quantity"]
    )
    return adapter


def _trader(adapter, strategy: Strategy | None = None, **kwargs):
    events: list = []
    alerts: list[dict] = []
    trader = with_run_leases(
        make_live_trader(
            strategy or _HoldStrategy(),
            adapter,
            config=_test_cfg(mode="live", symbols=SYMBOLS),
            on_runtime_event=events.append,
            **kwargs,
        )
    )
    capture_alerts(trader, alerts)
    trader._positions = {symbol: _position(symbol) for symbol in SYMBOLS}
    trader._last_prices = {symbol: 100.0 for symbol in SYMBOLS}
    return trader, events, alerts


def _crypto_adapter(limits: dict | None = None, *, zero_amount: str = ""):
    """Order adapter whose preparation is the real CryptoAdapter's.

    ``zero_amount`` names a symbol whose amount ccxt refuses as rounding to zero.
    """
    exchange = MagicMock()
    exchange.market.side_effect = lambda symbol: {
        "symbol": symbol,
        "type": "spot",
        "spot": True,
        "limits": limits or {},
    }

    def amount_to_precision(symbol, amount):
        if symbol == zero_amount:
            raise errors.InvalidOrder(
                f"binance amount of {symbol} must be greater than minimum amount precision"
            )
        return str(amount)

    exchange.amount_to_precision.side_effect = amount_to_precision
    exchange.price_to_precision.side_effect = lambda _symbol, price: str(price)
    crypto = build_crypto_adapter(exchange, api_key="k", api_secret="s")
    adapter = _adapter(below_minimum="")
    adapter.prepare_order.side_effect = crypto.prepare_order
    return adapter


def _submitted(adapter) -> list[str]:
    return [call.args[0]["canonical_symbol"] for call in adapter.place_order.call_args_list]


def _dust_skips(events) -> list:
    return [
        event
        for event in events
        if event.event_type == "decision_skipped"
        and event.detail.get("reason") == "close_below_venue_minimum"
    ]


_titled = titled


def _led_by(alerts, title: str) -> list[dict]:
    """Alerts whose reason starts with ``title``, such as a halt's cause."""
    return [alert for alert in alerts if alert["message"].startswith(f"{title}:")]


def _close_all() -> list[OrderIntent]:
    return [OrderIntent(action="close", symbol=symbol) for symbol in SYMBOLS]


def _bars() -> dict[str, dict[str, float]]:
    return {symbol: {"close": 100.0, "volume": 10_000.0} for symbol in SYMBOLS}


class TestBelowMinimumClose:
    def test_drawdown_flatten_skips_the_dust_close_and_submits_the_rest(self):
        adapter = _adapter()
        trader, events, alerts = _trader(adapter)
        trader._risk_policy = RiskPolicy(max_drawdown_rate=0.2)
        trader._cash = 0.0
        trader._equity_peak = 1_000.0

        trader._record_equity(TEST_CLOCK_NOW)

        assert _submitted(adapter) == ["AAA", "BBB"]
        assert set(trader._positions) == {"DUST"}
        assert trader._halted is True
        [skip] = _dust_skips(events)
        assert skip.symbol == "DUST"
        assert skip.detail["quantity"] == pytest.approx(1.0)
        assert "below minimum 5" in skip.detail["message"]
        assert len(_titled(alerts, "Close Below Venue Minimum")) == 1
        [breach] = _titled(alerts, "Max Drawdown Breach")
        assert "flatten attempt failed" not in breach["message"]
        assert "DUST" in breach["message"]

    def test_flatten_skips_a_remainder_ccxt_rounds_to_zero(self):
        adapter = _crypto_adapter(zero_amount="DUST")
        trader, events, _ = _trader(adapter)
        trader._risk_policy = RiskPolicy(max_drawdown_rate=0.2)
        trader._cash = 0.0
        trader._equity_peak = 1_000.0

        trader._record_equity(TEST_CLOCK_NOW)

        assert _submitted(adapter) == ["AAA", "BBB"]
        assert set(trader._positions) == {"DUST"}
        assert trader._halted is True
        [skip] = _dust_skips(events)
        assert "rounds to zero" in skip.detail["message"]

    def test_close_limit_below_the_price_band_still_halts(self):
        adapter = _crypto_adapter({"price": {"min": 10.0, "max": None}})
        trader, events, alerts = _trader(adapter)

        complete = trader._execute_live_decision(
            [OrderIntent(action="close", symbol="AAA", limit_price=5.0)], _bars(), TEST_CLOCK_NOW
        )

        assert complete is False
        assert trader._halted is True
        assert _titled(alerts, "Live Order Preflight Rejected")
        assert _dust_skips(events) == []
        adapter.place_order.assert_not_called()

    def test_reset_halt_forgets_which_remainders_were_alerted(self):
        adapter = _adapter()
        trader, _, alerts = _trader(adapter)
        trader._positions = {"DUST": _position("DUST", 0.01)}
        close_dust = [OrderIntent(action="close", symbol="DUST")]

        trader._execute_live_decision(close_dust, _bars(), TEST_CLOCK_NOW)
        trader._halted = True
        trader._last_bar_ts = {"DUST": TEST_CLOCK_NOW}
        trader.reset_halt()
        trader._execute_live_decision(close_dust, _bars(), TEST_CLOCK_NOW)

        assert len(_titled(alerts, "Close Below Venue Minimum")) == 2

    def test_repeated_dust_close_alerts_once_per_position_quantity(self):
        adapter = _adapter()
        trader, events, alerts = _trader(adapter)
        trader._positions = {"DUST": _position("DUST", 0.01)}

        for _ in range(3):
            assert trader._execute_live_decision(
                [OrderIntent(action="close", symbol="DUST")], _bars(), TEST_CLOCK_NOW
            )
        trader._positions["DUST"].quantity = 0.02
        trader._execute_live_decision(
            [OrderIntent(action="close", symbol="DUST")], _bars(), TEST_CLOCK_NOW
        )

        assert trader._halted is False
        assert len(_dust_skips(events)) == 4
        assert len(_titled(alerts, "Close Below Venue Minimum")) == 2
        adapter.place_order.assert_not_called()

    def test_skipped_close_leaves_the_planned_book_unchanged(self):
        adapter = _adapter()

        def prepare_order(signal):
            if signal["position_effect"] == "close":
                raise OrderBelowVenueMinimumError("DUST notional 1.0 is below minimum 5")
            return signal

        adapter.prepare_order.side_effect = prepare_order
        trader, _, _ = _trader(adapter)
        trader._positions = {"DUST": _position("DUST")}
        trader._cash = 1_000.0

        trader._execute_live_decision(
            [
                OrderIntent(action="close", symbol="DUST"),
                OrderIntent(action="long", symbol="DUST", quantity=1.0),
            ],
            _bars(),
            TEST_CLOCK_NOW,
        )

        [order] = [call.args[0] for call in adapter.place_order.call_args_list]
        assert order["position_effect"] == "add"
        assert trader._positions["DUST"].quantity == pytest.approx(2.0)

    def test_skipped_reduce_leaves_the_planned_book_unchanged(self):
        adapter = _adapter()

        def prepare_order(signal):
            if signal["position_effect"] == "reduce":
                raise OrderBelowVenueMinimumError("DUST notional 50.0 is below minimum 60")
            return signal

        adapter.prepare_order.side_effect = prepare_order
        trader, events, _ = _trader(adapter)
        trader._positions = {"DUST": _position("DUST")}

        trader._execute_live_decision(
            [
                OrderIntent(action="close", symbol="DUST", quantity=0.5),
                OrderIntent(action="close", symbol="DUST"),
            ],
            _bars(),
            TEST_CLOCK_NOW,
        )

        [order] = [call.args[0] for call in adapter.place_order.call_args_list]
        assert order["position_effect"] == "close"
        assert order["quantity"] == pytest.approx(1.0)
        assert len(_dust_skips(events)) == 1

    def test_entry_below_minimum_still_halts(self):
        adapter = _adapter()
        trader, events, alerts = _trader(adapter)
        trader._positions = {}

        complete = trader._execute_live_decision(
            [OrderIntent(action="long", symbol="DUST", quantity=0.01)], _bars(), TEST_CLOCK_NOW
        )

        assert complete is False
        assert trader._halted is True
        assert _titled(alerts, "Live Order Preflight Rejected")
        assert _dust_skips(events) == []
        adapter.place_order.assert_not_called()

    def test_other_preparation_error_on_a_close_still_halts(self):
        adapter = _mock_order_adapter()

        def prepare_order(signal):
            if signal["canonical_symbol"] == "DUST":
                raise ValueError("DUST quantity 1.0 exceeds maximum 0.5")
            return signal

        adapter.prepare_order.side_effect = prepare_order
        trader, events, alerts = _trader(adapter)

        complete = trader._execute_live_decision(_close_all(), _bars(), TEST_CLOCK_NOW)

        assert complete is False
        assert trader._halted is True
        assert _titled(alerts, "Live Order Preflight Rejected")
        assert _dust_skips(events) == []
        adapter.place_order.assert_not_called()

    def test_grouped_close_below_minimum_keeps_group_semantics(self):
        adapter = _adapter()
        trader, events, _ = _trader(adapter)

        trader._execute_live_decision(
            [
                OrderIntent(action="close", symbol="AAA", group_id="pair"),
                OrderIntent(action="close", symbol="DUST", group_id="pair"),
                OrderIntent(action="close", symbol="BBB"),
            ],
            _bars(),
            TEST_CLOCK_NOW,
        )

        assert _submitted(adapter) == ["BBB"]
        assert set(trader._positions) == {"AAA", "DUST"}
        assert trader._halted is False
        assert _dust_skips(events) == []
        assert [event.detail["reason"] for event in events] == ["group_preflight_rejected"]


class _CountingStrategy(Strategy):
    def __init__(self) -> None:
        self.calls = 0

    def on_bar(self, ctx):
        self.calls += 1
        return []


def _accepted(order_id: str) -> dict:
    return {"id": order_id, "status": "open", "amount": 1.0, "filled": 0.0}


class TestOperatorFlatten:
    def test_request_from_another_thread_only_records_it(self):
        adapter = _adapter(below_minimum="")
        trader, events, alerts = _trader(adapter)
        persisted: list = []
        trader._persist_state = lambda *orders: persisted.append(orders)

        caller = Thread(target=trader.request_flatten, args=("desk asked to stop",))
        caller.start()
        caller.join()

        assert trader._halted is False
        assert set(trader._positions) == set(SYMBOLS)
        adapter.prepare_order.assert_not_called()
        adapter.place_order.assert_not_called()
        assert persisted == []
        assert events == []
        assert alerts == []

    def test_request_rejects_an_empty_reason(self):
        trader, _, _ = _trader(_adapter())

        with pytest.raises(ValueError, match="reason"):
            trader.request_flatten("  ")

    def test_next_cycle_flattens_and_halts_before_strategy_evaluation(self):
        adapter = _adapter()
        submitting_threads: list[int] = []

        def place_order(signal):
            submitting_threads.append(get_ident())
            return _broker_report(order_id=signal["client_order_id"], quantity=signal["quantity"])

        adapter.place_order.side_effect = place_order
        strategy = _CountingStrategy()
        trader, events, alerts = _trader(adapter, strategy=strategy)

        trader.request_flatten("desk asked to stop")
        trader._poll_cycle()
        trader._poll_cycle()

        assert _submitted(adapter) == ["AAA", "BBB"]
        assert submitting_threads == [get_ident(), get_ident()]
        assert set(trader._positions) == {"DUST"}
        assert trader._halted is True
        assert strategy.calls == 0
        assert len(_dust_skips(events)) == 1
        [flatten] = _titled(alerts, "Operator Flatten")
        assert "desk asked to stop" in flatten["message"]
        assert "DUST" in flatten["message"]

    def test_exits_whose_preparation_lost_the_session_halt_and_end_the_run(self):
        """The halt it asked for stands; the cycle then fails for the run to end."""
        adapter = _adapter()
        lost = BrokerSessionLostError("session gone")
        adapter.prepare_order.side_effect = lost
        trader, _, _ = _trader(adapter)

        trader.request_flatten("desk asked to stop")
        with pytest.raises(BrokerSessionLostError) as raised:
            trader._poll_cycle()

        assert raised.value is lost
        assert trader._halted is True
        adapter.place_order.assert_not_called()

    def test_deferred_rebalance_does_not_survive_the_flatten(self):
        trader, _, _ = _trader(_adapter(below_minimum=""))
        trader._live_rebalance = LiveRebalance(
            targets=PortfolioWeights({"AAA": 0.5}),
            reference_prices={"AAA": 100.0},
            reference_volumes={"AAA": 1_000.0},
            lagged_adv_by_symbol={},
            decided_at=TEST_CLOCK_NOW,
            delay_bars=1,
        )

        trader.request_flatten("desk asked to stop")
        trader._poll_cycle()

        assert trader._halted is True
        assert trader._live_rebalance is None

    def test_position_without_a_mark_stays_open_and_is_recorded(self):
        adapter = _adapter(below_minimum="")
        trader, events, alerts = _trader(adapter)
        del trader._last_prices["DUST"]

        trader.request_flatten("desk asked to stop")
        trader._poll_cycle()

        assert _submitted(adapter) == ["AAA", "BBB"]
        assert set(trader._positions) == {"DUST"}
        assert trader._halted is True
        [skip] = [
            event
            for event in events
            if event.event_type == "decision_skipped"
            and event.detail.get("reason") == "close_without_mark"
        ]
        assert skip.symbol == "DUST"
        assert skip.detail["quantity"] == pytest.approx(1.0)
        assert len(_titled(alerts, "DUST: Close Without Mark")) == 1
        [flatten] = [
            alert for alert in alerts if alert["text"].startswith("Halted: Operator Flatten:")
        ]
        assert "DUST" in flatten["message"]

    def test_each_skip_reason_alerts_on_its_own(self):
        adapter = _adapter()
        trader, _, alerts = _trader(adapter)
        trader._positions = {"DUST": _position("DUST")}

        trader._execute_live_decision(
            [OrderIntent(action="close", symbol="DUST")], _bars(), TEST_CLOCK_NOW
        )
        del trader._last_prices["DUST"]
        trader.request_flatten("desk asked to stop")
        trader._poll_cycle()

        assert len(_titled(alerts, "DUST: Close Below Venue Minimum")) == 1
        assert len(_titled(alerts, "DUST: Close Without Mark")) == 1

    def test_request_arriving_while_one_is_handled_is_kept(self):
        adapter = _adapter(below_minimum="")
        trader, _, alerts = _trader(adapter)
        trader._halted = True

        class InterleavingLock:
            """Lets a second request land between the loop's read and its clear."""

            def __init__(self) -> None:
                self._lock = Lock()
                self.entries = 0

            def __enter__(self):
                self.entries += 1
                if self.entries == 3:
                    trader.request_flatten("second request")
                return self._lock.__enter__()

            def __exit__(self, *exc):
                return self._lock.__exit__(*exc)

        trader._flatten_request_lock = InterleavingLock()
        trader.request_flatten("first request")
        trader._poll_cycle()
        trader._halted = False
        trader._poll_cycle()

        [refused] = _titled(alerts, "Flatten Refused")
        assert "first request" in refused["message"]
        [flatten] = [
            alert for alert in alerts if alert["text"].startswith("Halted: Operator Flatten:")
        ]
        assert "second request" in flatten["message"]
        assert trader._positions == {}

    def test_a_request_arriving_as_one_submits_its_exits_does_not_hold_them(self):
        adapter = _adapter(below_minimum="")
        trader, _, alerts = _trader(adapter)
        held = trader._flatten_request_lock

        class InterleavingLock:
            """Lets a second request land as the first is cleared, before its exits go out."""

            def __init__(self) -> None:
                self.entries = 0

            def __enter__(self):
                self.entries += 1
                if self.entries == 2:
                    trader.request_flatten("second request")
                return held.__enter__()

            def __exit__(self, *exc):
                return held.__exit__(*exc)

        trader.request_flatten("first request")
        trader._flatten_request_lock = InterleavingLock()
        trader._poll_cycle()

        assert _submitted(adapter) == SYMBOLS
        assert trader._active_orders == []
        assert trader._positions == {}
        [flatten] = [
            alert for alert in alerts if alert["text"].startswith("Halted: Operator Flatten:")
        ]
        assert "first request" in flatten["message"]

    def test_request_after_a_reset_waits_for_a_matching_reconciliation(self):
        adapter = _adapter(below_minimum="")
        adapter.get_position.side_effect = lambda request: {
            "symbol": request.symbol,
            "size": 1.0,
            "avg_price": 100.0,
            "unrealized_pnl": 0.0,
        }
        trader, _, _ = _trader(adapter)
        trader._halted = True
        trader._last_bar_ts = {symbol: TEST_CLOCK_NOW for symbol in SYMBOLS}
        trader.reset_halt()

        trader.request_flatten("desk asked to stop")
        trader._poll_cycle()

        adapter.place_order.assert_not_called()
        assert trader._halted is False

        trader._poll_cycle()

        assert _submitted(adapter) == SYMBOLS
        assert trader._halted is True

    def test_halted_account_refuses_the_request(self):
        adapter = _adapter(below_minimum="")
        trader, _, alerts = _trader(adapter)
        trader._halted = True

        trader.request_flatten("desk asked to stop")
        trader._poll_cycle()
        trader._poll_cycle()

        adapter.place_order.assert_not_called()
        assert set(trader._positions) == set(SYMBOLS)
        assert len(_titled(alerts, "Flatten Refused")) == 1

    def test_resting_order_is_cancelled_before_the_exits(self):
        adapter = _adapter(below_minimum="")
        adapter.get_order.return_value = _accepted("rest-1")
        adapter.cancel_order.return_value = {
            "id": "rest-1",
            "status": "pendingcancel",
            "amount": 1.0,
            "filled": 0.0,
        }
        strategy = _CountingStrategy()
        trader, _, _ = _trader(adapter, strategy=strategy)
        trader._active_orders = [
            TrackedOrder(
                request=OrderRequest(
                    client_order_id="rest-1",
                    symbol="AAA",
                    side="buy",
                    quantity=1.0,
                    order_type="limit",
                    limit_price=90.0,
                    submitted_at=TEST_CLOCK_NOW,
                    reference_price=100.0,
                ),
                placement_attempted=True,
                placement_attempted_at=TEST_CLOCK_NOW,
                order_id="rest-1",
                status="accepted",
            )
        ]

        trader.request_flatten("desk asked to stop")
        trader._poll_cycle()

        adapter.cancel_order.assert_called_once()
        adapter.place_order.assert_not_called()
        assert trader._halted is False
        assert strategy.calls == 0

        adapter.get_order.return_value = {
            "id": "rest-1",
            "status": "canceled",
            "amount": 1.0,
            "filled": 0.0,
        }
        trader._poll_cycle()

        assert _submitted(adapter) == SYMBOLS
        assert trader._positions == {}
        assert trader._halted is True
        assert strategy.calls == 0

    def test_resting_exit_keeps_advancing_while_halted(self):
        adapter = _adapter(below_minimum="")
        adapter.place_order.side_effect = lambda signal: _accepted(signal["client_order_id"])
        trader, _, _ = _trader(adapter)
        trader._positions = {"AAA": _position("AAA")}

        trader.request_flatten("desk asked to stop")
        trader._poll_cycle()

        assert trader._halted is True
        [exit_order] = trader._active_orders
        assert exit_order.request.reason == REASON_OPERATOR_FLATTEN

        adapter.get_order.return_value = _broker_report(
            order_id=exit_order.request.client_order_id, quantity=1.0
        )
        trader._poll_cycle()

        adapter.cancel_order.assert_not_called()
        assert trader._active_orders == []
        assert trader._positions == {}

    def test_sim_exits_at_the_next_observed_open_and_halts(self):
        strategy = _CountingStrategy()
        runner = make_live_runner(
            strategy=strategy,
            config=_test_cfg(mode="sim"),
        )
        position_events: list = []
        runner._on_position_event = lambda event, _sequence: position_events.append(event)
        runner._positions = {"BTCUSDT": _position("BTCUSDT")}
        runner._last_prices = {"BTCUSDT": 100.0}

        runner.request_flatten("desk asked to stop")
        runner._poll_cycle()

        assert runner._halted is True
        assert runner._positions == {}
        assert [(event.event_type, event.reason) for event in position_events] == [
            ("close", REASON_OPERATOR_FLATTEN)
        ]
        assert strategy.calls == 0


def _working_order_trader(adapter, now: list[datetime]):
    """A trader holding AAA, with an ungrouped BBB entry working at the venue.

    Its orders time out 30 seconds after placement.
    """
    adapter.place_order.side_effect = lambda signal: _accepted(signal["client_order_id"])
    adapter.cancel_order.side_effect = lambda order_id, _symbol: {
        **_accepted(order_id),
        "status": "canceled",
    }
    trader, events, alerts = _trader(adapter, clock=lambda: now[0])
    trader._live_order_timeout_seconds = 30
    trader._positions = {"AAA": _position("AAA")}
    trader._execute_live_decision(
        [OrderIntent(action="long", symbol="BBB", quantity=1.0)], _bars(), TEST_CLOCK_NOW
    )
    [bbb] = trader._active_orders
    adapter.place_order.side_effect = lambda signal: _broker_report(
        order_id=signal["client_order_id"], quantity=signal["quantity"]
    )
    return trader, events, alerts, bbb


def _flattened_once(trader, events, alerts) -> None:
    """The flatten went ahead and is the only thing that halted the account."""
    assert trader._halted is True
    assert trader._positions == {}
    assert [alert for alert in alerts if "Refused" in alert["name"]] == []
    assert [alert["kind"] for alert in alerts] == ["halted"]
    assert _led_by(alerts, "Operator Flatten") == alerts
    assert [event.detail["reason"] for event in events if event.event_type == "halted"] == [
        "Operator Flatten"
    ]


class TestAPendingFlattenDoesTheCyclesOrderWork:
    """Nothing in the cycle's order poll halts the account ahead of a requested flatten.

    A halted account refuses the flatten, which would leave its positions open.
    """

    def test_an_order_timing_out_as_it_is_requested_is_cancelled_by_it(self, caplog):
        adapter = _adapter(below_minimum="")
        now = [TEST_CLOCK_NOW]
        trader, events, alerts, bbb = _working_order_trader(adapter, now)
        adapter.get_order.side_effect = lambda order_id, _symbol: _accepted(order_id)
        now[0] += timedelta(seconds=30)

        trader.request_flatten("desk asked to close")
        trader._poll_cycle()

        adapter.cancel_order.assert_called_once()
        assert adapter.cancel_order.call_args.args[0] == bbb.order_id
        assert bbb.status == "cancelled"
        assert _submitted(adapter) == ["BBB", "AAA"]
        _flattened_once(trader, events, alerts)
        [logged] = [record for record in caplog.records if "past its timeout" in record.message]
        assert logged.message == (
            f"BBB order_id={bbb.order_id} past its timeout ended cancelled in the operator flatten"
        )

    def test_a_timed_out_order_is_logged_once_it_ends_and_only_if_unfilled(self, caplog):
        adapter = _adapter(below_minimum="")
        now = [TEST_CLOCK_NOW]
        trader, _, _, bbb = _working_order_trader(adapter, now)
        adapter.get_order.side_effect = lambda order_id, _symbol: _accepted(order_id)
        adapter.cancel_order.side_effect = lambda order_id, _symbol: {
            **_accepted(order_id),
            "status": "pending_cancel",
        }
        now[0] += timedelta(seconds=30)
        trader.request_flatten("desk asked to close")

        for _ in range(3):
            trader._poll_cycle()
        adapter.get_order.side_effect = lambda order_id, _symbol: _broker_report(
            order_id=order_id, quantity=1.0
        )
        trader._poll_cycle()

        assert bbb.status == "filled"
        assert trader._halted is True
        assert "past its timeout" not in caplog.text

    def test_an_order_restored_after_a_restart_is_cancelled_by_it_too(self):
        adapter = _adapter(below_minimum="")
        now = [TEST_CLOCK_NOW]
        before, _, _, _ = _working_order_trader(adapter, now)
        adapter.get_order.side_effect = lambda order_id, _symbol: _accepted(order_id)
        adapter.get_position.side_effect = lambda request: {
            "symbol": request.symbol,
            "size": 1.0 if request.symbol == "AAA" else 0.0,
            "avg_price": 100.0,
            "unrealized_pnl": 0.0,
        }
        events: list = []
        alerts: list[dict] = []
        trader = with_run_leases(
            make_live_trader(
                _HoldStrategy(),
                adapter,
                config=_test_cfg(mode="live", symbols=SYMBOLS),
                state_store=before._state_store,
                clock=lambda: now[0],
                on_runtime_event=events.append,
            )
        )
        capture_alerts(trader, alerts)
        trader._live_order_timeout_seconds = 30
        trader._last_prices = {symbol: 100.0 for symbol in SYMBOLS}
        trader._initialize_run()
        [bbb] = trader._active_orders
        events.clear()
        now[0] += timedelta(seconds=30)

        trader.request_flatten("desk asked to close")
        trader._poll_cycle()

        adapter.cancel_order.assert_called_once()
        assert bbb.status == "cancelled"
        assert _submitted(adapter) == ["BBB", "AAA"]
        _flattened_once(trader, events, alerts)

    @pytest.mark.parametrize("status", ["canceled", "rejected"])
    def test_an_order_the_venue_ended_does_not_refuse_it(self, status):
        adapter = _adapter(below_minimum="")
        trader, events, alerts, bbb = _working_order_trader(adapter, [TEST_CLOCK_NOW])
        adapter.get_order.side_effect = lambda order_id, _symbol: {
            **_accepted(order_id),
            "status": status,
        }

        trader.request_flatten("desk asked to close")
        trader._poll_cycle()

        adapter.cancel_order.assert_not_called()
        assert bbb.status == status.replace("canceled", "cancelled")
        assert _submitted(adapter) == ["BBB", "AAA"]
        _flattened_once(trader, events, alerts)

    def test_a_fill_past_a_risk_limit_is_booked_then_closed(self):
        adapter = _adapter(below_minimum="")
        trader, events, alerts, bbb = _working_order_trader(adapter, [TEST_CLOCK_NOW])
        trader._risk_policy = RiskPolicy(max_position_weight=0.0001)
        adapter.get_order.side_effect = lambda order_id, _symbol: _broker_report(
            order_id=order_id, quantity=1.0
        )

        trader.request_flatten("desk asked to close")
        trader._poll_cycle()

        assert bbb.status == "filled"
        assert _submitted(adapter) == ["BBB", "AAA", "BBB"]
        _flattened_once(trader, events, alerts)

    def test_a_queued_order_does_not_go_out_ahead_of_it(self):
        adapter = _adapter(below_minimum="")
        adapter.place_order.side_effect = lambda signal: _accepted(signal["client_order_id"])
        trader, events, alerts = _trader(adapter)
        trader._positions = {}
        trader._execute_live_decision(
            [
                OrderIntent(action="long", symbol="AAA", quantity=1.0),
                OrderIntent(action="long", symbol="BBB", quantity=1.0),
            ],
            _bars(),
            TEST_CLOCK_NOW,
        )
        aaa, bbb = trader._active_orders
        adapter.get_order.side_effect = lambda order_id, _symbol: _broker_report(
            order_id=order_id, quantity=1.0
        )
        adapter.place_order.side_effect = lambda signal: _broker_report(
            order_id=signal["client_order_id"], quantity=signal["quantity"]
        )

        trader.request_flatten("desk asked to close")
        trader._poll_cycle()

        assert aaa.status == "filled"
        assert bbb.placement_attempted is False
        assert bbb.status == "cancelled"
        assert _submitted(adapter) == ["AAA", "AAA"], "AAA's entry, then its exit; BBB never"
        _flattened_once(trader, events, alerts)

    def test_one_arriving_as_the_strategy_sends_its_orders_stops_them(self):
        adapter = _adapter(below_minimum="")
        trader, events, alerts = _trader(adapter)
        trader._positions = {}

        def place_order(signal):
            trader.request_flatten("desk asked to close")
            return _broker_report(order_id=signal["client_order_id"], quantity=signal["quantity"])

        adapter.place_order.side_effect = place_order
        complete = trader._execute_live_decision(
            [
                OrderIntent(action="long", symbol="AAA", quantity=1.0),
                OrderIntent(action="long", symbol="BBB", quantity=1.0),
            ],
            _bars(),
            TEST_CLOCK_NOW,
        )

        assert complete is False
        assert _submitted(adapter) == ["AAA"]
        [bbb] = trader._active_orders
        assert bbb.placement_attempted is False

        adapter.place_order.side_effect = lambda signal: _broker_report(
            order_id=signal["client_order_id"], quantity=signal["quantity"]
        )
        trader._poll_cycle()

        assert bbb.status == "cancelled"
        assert _submitted(adapter) == ["AAA", "AAA"], "AAA's entry, then its exit; BBB never"
        _flattened_once(trader, events, alerts)


_REDUCE_ONLY_REFUSAL = 'binance {"code":-2022,"msg":"ReduceOnly Order is rejected."}'


def _refusing(symbol: str, error: OrderRejectedError, *, working: bool):
    """Adapter that refuses ``symbol``'s exit and accepts or fills the rest."""
    adapter = _adapter(below_minimum="")

    def place_order(signal):
        if signal["canonical_symbol"] == symbol:
            raise error
        order_id = signal["client_order_id"]
        if working:
            return _accepted(order_id)
        return _broker_report(order_id=order_id, quantity=signal["quantity"])

    adapter.place_order.side_effect = place_order
    adapter.get_order.side_effect = lambda order_id, _symbol: _broker_report(
        order_id=order_id, quantity=1.0
    )
    return adapter


def _skips(events, reason: str) -> list:
    return [
        event
        for event in events
        if event.event_type == "decision_skipped" and event.detail.get("reason") == reason
    ]


def _refusal_skips(events) -> list:
    return _skips(events, "close_rejected")


class TestRefusedRecoveryExit:
    def test_refused_flatten_exit_does_not_strand_the_others(self):
        adapter = _refusing("BBB", OrderRejectedError(_REDUCE_ONLY_REFUSAL), working=True)
        trader, events, alerts = _trader(adapter)

        trader.request_flatten("desk asked to stop")
        for _ in range(3):
            trader._poll_cycle()

        assert _submitted(adapter) == SYMBOLS
        adapter.cancel_order.assert_not_called()
        adapter.find_order.assert_not_called()
        assert trader._active_orders == []
        assert set(trader._positions) == {"BBB"}
        assert trader._halted is True
        assert trader.halt_reset_readiness().reason != "unresolved_broker_orders"
        [skip] = _refusal_skips(events)
        assert skip.symbol == "BBB"
        assert "ReduceOnly Order is rejected." in skip.detail["message"]
        [alert] = _titled(alerts, "BBB: Close Rejected")
        assert "ReduceOnly Order is rejected." in alert["message"]
        assert _led_by(alerts, "Order Rejected") == []

    def test_refused_drawdown_exit_does_not_strand_the_others(self):
        adapter = _refusing("AAA", OrderRejectedError(_REDUCE_ONLY_REFUSAL), working=False)
        trader, events, alerts = _trader(adapter)
        trader._risk_policy = RiskPolicy(max_drawdown_rate=0.2)
        trader._cash = 0.0
        trader._equity_peak = 1_000.0

        bar_ts = datetime(2025, 1, 1, 9, tzinfo=UTC)

        trader._record_equity(bar_ts)

        assert _submitted(adapter) == SYMBOLS
        assert set(trader._positions) == {"AAA"}
        assert trader._halted is True
        [skip] = _refusal_skips(events)
        assert (skip.symbol, skip.ts) == ("AAA", bar_ts)
        [breach] = _titled(alerts, "Max Drawdown Breach")
        assert "closed all but AAA" in breach["message"]

    def test_account_fault_refusal_during_a_flatten_keeps_the_other_exits(self):
        adapter = _refusing(
            "BBB",
            OrderRejectedError("Timestamp outside of the recvWindow", account_fault=True),
            working=True,
        )
        trader, _, alerts = _trader(adapter)

        trader.request_flatten("desk asked to stop")
        for _ in range(3):
            trader._poll_cycle()

        assert _submitted(adapter) == SYMBOLS
        adapter.cancel_order.assert_not_called()
        assert trader._active_orders == []
        assert set(trader._positions) == {"BBB"}
        assert trader._halted is True
        [alert] = _titled(alerts, "BBB: Close Rejected")
        assert "recvWindow" in alert["message"]
        assert "refused the account" in alert["message"]
        assert _led_by(alerts, "Order Rejected") == []

    def test_cancelled_flatten_exits_are_recorded_and_the_rest_submitted(self):
        adapter = _adapter(below_minimum="")
        adapter.place_order.side_effect = lambda signal: {
            "id": signal["client_order_id"],
            "status": "canceled",
            "amount": signal["quantity"],
            "filled": 0.0,
        }
        trader, events, alerts = _trader(adapter)

        trader.request_flatten("desk asked to stop")
        trader._poll_cycle()

        assert _submitted(adapter) == SYMBOLS
        assert set(trader._positions) == set(SYMBOLS)
        assert trader._halted is True
        assert [event.symbol for event in _skips(events, "close_cancelled")] == SYMBOLS
        assert len(_titled(alerts, "Close Cancelled")) == 3
        assert _led_by(alerts, "Order Cancelled") == []
        [flatten] = [
            alert for alert in alerts if alert["text"].startswith("Halted: Operator Flatten:")
        ]
        assert "no position fully closed; AAA, BBB, DUST remain open" in flatten["message"]

    def test_timed_out_flatten_exit_is_recorded_and_the_rest_submitted(self):
        adapter = _adapter(below_minimum="")
        adapter.place_order.side_effect = lambda signal: (
            _accepted(signal["client_order_id"])
            if signal["canonical_symbol"] == "BBB"
            else _broker_report(order_id=signal["client_order_id"], quantity=signal["quantity"])
        )
        adapter.cancel_order.side_effect = lambda order_id, _symbol: {
            "id": order_id,
            "status": "canceled",
            "amount": 1.0,
            "filled": 0.0,
        }
        trader, events, _ = _trader(adapter)
        trader._live_order_timeout_seconds = 0.0

        trader.request_flatten("desk asked to stop")
        for _ in range(2):
            trader._poll_cycle()

        assert _submitted(adapter) == SYMBOLS
        adapter.cancel_order.assert_called_once()
        assert trader._active_orders == []
        assert set(trader._positions) == {"BBB"}
        assert trader._halted is True
        [skip] = _skips(events, "close_cancelled")
        assert skip.symbol == "BBB"
        assert "Order Timeout" in skip.detail["message"]

    def test_an_exit_the_venue_cancels_in_two_steps_is_recorded(self):
        adapter = _adapter(below_minimum="")
        adapter.place_order.side_effect = lambda signal: _accepted(signal["client_order_id"])
        trader, events, alerts = _trader(adapter)
        trader._positions = {"AAA": _position("AAA")}
        trader.request_flatten("desk asked to stop")
        trader._poll_cycle()
        [exit_order] = trader._active_orders

        answers = iter(["pending_cancel", "canceled"])
        adapter.get_order.side_effect = lambda order_id, _symbol: {
            **_accepted(order_id),
            "status": next(answers),
        }
        trader._poll_cycle()
        assert exit_order.status == "cancel_pending"
        trader._poll_cycle()

        adapter.cancel_order.assert_not_called()
        assert trader._active_orders == []
        assert set(trader._positions) == {"AAA"}
        [skip] = _skips(events, "close_cancelled")
        assert skip.symbol == "AAA"
        assert len(_titled(alerts, "Close Cancelled")) == 1

    def test_every_refused_exit_reports_that_no_position_fully_closed(self):
        adapter = _adapter(below_minimum="")
        adapter.place_order.side_effect = OrderRejectedError(_REDUCE_ONLY_REFUSAL)
        trader, events, alerts = _trader(adapter)

        trader.request_flatten("desk asked to stop")
        trader._poll_cycle()

        assert _submitted(adapter) == SYMBOLS
        assert len(_refusal_skips(events)) == 3
        [flatten] = [
            alert for alert in alerts if alert["text"].startswith("Halted: Operator Flatten:")
        ]
        assert "no position fully closed; AAA, BBB, DUST remain open" in flatten["message"]
        assert "closed all but" not in flatten["message"]

    def test_close_with_a_spoofed_recovery_reason_on_a_running_account_halts(self):
        adapter = _refusing("AAA", OrderRejectedError(_REDUCE_ONLY_REFUSAL), working=False)
        trader, events, alerts = _trader(adapter)

        complete = trader._execute_live_decision(
            [
                OrderIntent(action="close", symbol=symbol, reason=REASON_OPERATOR_FLATTEN)
                for symbol in SYMBOLS
            ],
            _bars(),
            TEST_CLOCK_NOW,
        )

        assert complete is False
        assert _submitted(adapter) == ["AAA"]
        assert trader._halted is True
        assert _refusal_skips(events) == []
        assert _titled(alerts, "Order Rejected")

    def test_failed_entry_with_a_recovery_reason_halts_even_while_halted(self):
        trader, events, _ = _trader(_adapter(below_minimum=""))
        trader._halted = True
        tracked = TrackedOrder(
            request=OrderRequest(
                client_order_id="entry-1",
                symbol="AAA",
                side="buy",
                quantity=1.0,
                order_type="market",
                submitted_at=TEST_CLOCK_NOW,
                reference_price=100.0,
                reason=REASON_OPERATOR_FLATTEN,
                position_effect="open",
            ),
            status="rejected",
        )

        assert trader._fail_group_or_halt(tracked, title="Order Rejected", message="AAA") is True
        assert _refusal_skips(events) == []

    def test_refused_strategy_close_still_halts(self):
        adapter = _refusing("AAA", OrderRejectedError(_REDUCE_ONLY_REFUSAL), working=False)
        trader, events, alerts = _trader(adapter)

        complete = trader._execute_live_decision(_close_all(), _bars(), TEST_CLOCK_NOW)

        assert complete is False
        assert _submitted(adapter) == ["AAA"]
        assert trader._halted is True
        assert _refusal_skips(events) == []
        [alert] = _titled(alerts, "Order Rejected")
        assert "ReduceOnly Order is rejected." in alert["message"]

    def test_skipped_close_names_a_position_gone_from_the_ledger(self):
        trader, _, alerts = _trader(_adapter(below_minimum=""))

        trader._report_skipped_close(
            "AAA",
            quantity=1.0,
            held=None,
            ts=TEST_CLOCK_NOW,
            reason="close_rejected",
            title="Close Rejected",
            cause="venue refused",
        )

        [alert] = _titled(alerts, "AAA: Close Rejected")
        assert "no longer in the ledger" in alert["message"]
        assert "stays open" not in alert["message"]


def _working_exits(adapter, now: list[datetime], store=None):
    """A trader holding AAA, BBB and DUST whose exits rest at the venue when sent.

    Its orders time out after 30 seconds. A flatten sends one exit at a time,
    so behind the first the others wait, unsent.
    """
    adapter.place_order.side_effect = lambda signal: _accepted(signal["client_order_id"])
    adapter.get_order.side_effect = lambda order_id, _symbol: _accepted(order_id)
    kwargs = {"state_store": store} if store is not None else {}
    trader, events, alerts = _trader(adapter, clock=lambda: now[0], **kwargs)
    trader._live_order_timeout_seconds = 30
    return trader, events, alerts


def _held_everywhere(request) -> dict:
    return {"symbol": request.symbol, "size": 1.0, "avg_price": 100.0, "unrealized_pnl": 0.0}


class TestAnExitAHaltEnds:
    """A halt of an account a flatten is closing cancels only the exit it is about.

    The other exits keep working, as for a manual halt, and the order poll
    finishes that one cancel without halting again. An exit a halt ends
    leaves its position open, so it is recorded as any failed exit. One whose
    timeout's cancel the venue only acknowledged ends the same way, with no
    halt at all.
    """

    def test_a_halt_for_one_exit_keeps_the_others_working(self):
        adapter = _adapter(below_minimum="")
        now = [TEST_CLOCK_NOW]
        trader, events, alerts = _working_exits(adapter, now)
        trader.request_flatten("desk asked to close")
        trader._poll_cycle()
        aaa, bbb, dust = trader._active_orders

        def cancel_order(_order_id, _symbol):
            raise RuntimeError("venue did not answer the cancel")

        adapter.cancel_order.side_effect = cancel_order
        now[0] += timedelta(seconds=30)
        trader._poll_cycle()

        title = "Order Timeout Cancellation Failed"
        [halt] = _titled(alerts, title)
        assert (
            "cancelling that order only; other recovery exits: 0 working, 2 queued unsent"
        ) in halt["message"]
        assert trader._active_orders == [aaa, bbb, dust]
        assert not bbb.cancel_requested and not dust.cancel_requested
        assert _skips(events, "close_cancelled") == []

        trader._poll_cycle()
        adapter.get_order.side_effect = lambda order_id, _symbol: (
            {**_accepted(order_id), "status": "canceled"}
            if order_id == aaa.order_id
            else _accepted(order_id)
        )
        trader._poll_cycle()

        assert len(_titled(alerts, title)) == 1, "the unresolved exit halts once"
        assert [event.detail["reason"] for event in events if event.event_type == "halted"] == [
            "Operator Flatten",
            title,
        ]
        assert trader._active_orders == [bbb, dust]
        assert _submitted(adapter) == ["AAA", "BBB"]
        [skip] = _skips(events, "close_cancelled")
        assert skip.symbol == "AAA"
        assert skip.detail["message"] == "ended cancelled after a cancel the engine requested"

    def test_an_exit_whose_timeout_cancel_is_only_acknowledged_ends_without_a_halt(self):
        adapter = _adapter(below_minimum="")
        now = [TEST_CLOCK_NOW]
        trader, events, alerts = _working_exits(adapter, now)
        trader.request_flatten("desk asked to close")
        trader._poll_cycle()
        aaa, bbb, dust = trader._active_orders
        adapter.cancel_order.side_effect = lambda order_id, _symbol: {
            **_accepted(order_id),
            "status": "pending_cancel",
        }
        now[0] += timedelta(seconds=30)
        trader._poll_cycle()

        assert (aaa.status, aaa.cancel_requested) == ("cancel_pending", True)
        assert trader._active_orders == [aaa, bbb, dust]
        adapter.get_order.side_effect = lambda order_id, _symbol: (
            {**_accepted(order_id), "status": "canceled"}
            if order_id == aaa.order_id
            else _accepted(order_id)
        )
        trader._poll_cycle()

        assert _titled(alerts, "Order Timeout") == []
        assert [event.detail["reason"] for event in events if event.event_type == "halted"] == [
            "Operator Flatten"
        ]
        assert trader._active_orders == [bbb, dust]
        assert _submitted(adapter) == ["AAA", "BBB"]
        [skip] = _skips(events, "close_cancelled")
        assert skip.symbol == "AAA"
        assert skip.detail["message"] == "ended cancelled after a cancel the engine requested"

    def test_an_exit_placed_ambiguously_halts_once_and_the_rest_wait_for_it(self):
        adapter = _adapter(below_minimum="")
        now = [TEST_CLOCK_NOW]
        trader, events, alerts = _working_exits(adapter, now)
        trader.request_flatten("desk asked to close")
        trader._poll_cycle()
        _, bbb, dust = trader._active_orders
        adapter.get_order.side_effect = lambda order_id, _symbol: _broker_report(
            order_id=order_id, quantity=1.0
        )
        adapter.place_order.side_effect = RuntimeError("connection reset")

        for _ in range(3):
            trader._poll_cycle()

        assert len(_titled(alerts, "Ambiguous")) == 1
        [halt] = _titled(alerts, "Ambiguous Order Placement")
        assert (
            "cancelling that order only; other recovery exits: 0 working, 1 queued unsent"
        ) in halt["message"]
        assert trader._active_orders == [bbb, dust]
        assert bbb.cancel_requested and not dust.cancel_requested
        assert _submitted(adapter) == ["AAA", "BBB"]

        adapter.find_order.side_effect = lambda client_order_id, _symbol: _accepted(client_order_id)
        adapter.cancel_order.side_effect = lambda order_id, _symbol: {
            **_accepted(order_id),
            "status": "canceled",
        }
        adapter.place_order.side_effect = lambda signal: _accepted(signal["client_order_id"])
        trader._poll_cycle()

        assert trader._active_orders == [dust]
        assert _submitted(adapter) == ["AAA", "BBB", "DUST"]
        [skip] = _skips(events, "close_cancelled")
        assert skip.symbol == "BBB"

    def test_an_exit_placed_ambiguously_as_the_flatten_sends_them_keeps_the_rest(self):
        adapter = _adapter(below_minimum="")
        adapter.place_order.side_effect = RuntimeError("connection reset")
        trader, events, alerts = _trader(adapter)

        trader.request_flatten("desk asked to close")
        trader._poll_cycle()

        aaa, bbb, dust = trader._active_orders
        assert aaa.cancel_requested and not bbb.cancel_requested and not dust.cancel_requested
        assert _submitted(adapter) == ["AAA"]
        assert [alert["message"].split(":")[0] for alert in alerts] == [
            "Ambiguous Order Placement",
            "Operator Flatten",
        ]
        assert {alert["kind"] for alert in alerts} == {"halted"}
        assert "flattening in progress" in alerts[-1]["message"]
        assert _skips(events, "close_cancelled") == []

    def test_a_status_read_failing_at_a_restart_leaves_every_exit_working(self):
        store = MemoryLiveStateStore(restart_durable_for_tests=True)
        adapter = _adapter(below_minimum="")
        adapter.get_position.side_effect = _held_everywhere
        now = [TEST_CLOCK_NOW]
        trader, _, _ = _working_exits(adapter, now, store)
        trader.request_flatten("desk asked to close")
        trader._poll_cycle()
        exits = [order.request.client_order_id for order in trader._active_orders]

        trader, events, alerts = _working_exits(adapter, now, store)
        adapter.get_order.side_effect = RuntimeError("venue did not answer")
        trader._initialize_run()

        adapter.cancel_order.assert_not_called()
        assert [order.request.client_order_id for order in trader._active_orders] == exits
        assert not any(order.cancel_requested for order in trader._active_orders)
        [halt] = _titled(alerts, "Order Reconciliation Failed")
        assert "venue did not answer" in halt["message"]
        assert "recovery exits: 1 working, 2 queued unsent" in halt["message"]
        assert _skips(events, "close_cancelled") == []

        adapter.get_order.side_effect = lambda order_id, _symbol: _broker_report(
            order_id=order_id, quantity=1.0
        )
        trader._poll_cycle()

        assert _submitted(adapter) == ["AAA", "BBB"]
        assert len(trader._active_orders) == 2

    @pytest.mark.parametrize("head_read", ["answers", "fails"])
    @pytest.mark.parametrize("book", ["positions", "open_orders"])
    def test_a_book_that_differs_at_a_restart_still_cancels_every_exit(self, book, head_read):
        """They were sized from the ledger the venue no longer agrees with.

        The book is checked even when the working exit's status cannot be
        read, so a close the operator sent at the venue during the downtime
        is not sent a second time by the exits queued behind it.
        """
        store = MemoryLiveStateStore(restart_durable_for_tests=True)
        adapter = _adapter(below_minimum="")
        adapter.get_position.side_effect = _held_everywhere
        now = [TEST_CLOCK_NOW]
        trader, _, _ = _working_exits(adapter, now, store)
        trader.request_flatten("desk asked to close")
        trader._poll_cycle()

        trader, events, alerts = _working_exits(adapter, now, store)
        if book == "positions":
            adapter.get_position.side_effect = None
            title = "Position Reconciliation Mismatch"
        else:
            adapter.list_open_orders.return_value = [{"id": "placed-at-the-venue"}]
            title = "Orphan Broker Orders"
        if head_read == "fails":
            adapter.get_order.side_effect = RuntimeError("venue did not answer")
        adapter.cancel_order.side_effect = lambda order_id, _symbol: {
            **_accepted(order_id),
            "status": "canceled",
        }
        trader._initialize_run()

        assert len(_titled(alerts, title)) == 1
        assert len(_titled(alerts, "Order Reconciliation Failed")) == (head_read == "fails")
        assert trader._active_orders == []
        skips = _skips(events, "close_cancelled")
        assert sorted(skip.symbol for skip in skips) == SYMBOLS
        assert all(
            skip.detail["message"].endswith("while a halt cancelled the account's orders")
            for skip in skips
        )
        closes = _titled(alerts, "Close Cancelled")
        assert len(closes) == len(SYMBOLS)
        assert all(
            "the halt cancels the account's other orders too" in a["message"] for a in closes
        )

        adapter.get_order.side_effect = lambda order_id, _symbol: _broker_report(
            order_id=order_id, quantity=1.0
        )
        trader._poll_cycle()

        assert _submitted(adapter) == ["AAA"], "no exit goes out after the restart"

    @pytest.mark.parametrize("read", ["applies", "cannot_apply"])
    def test_one_whose_cancel_ends_after_a_restart_is_recorded_whatever_its_age(self, read):
        """Past its timeout too: after a restart the engine cannot tell which cancel it was."""
        store = MemoryLiveStateStore(restart_durable_for_tests=True)
        adapter = _adapter(below_minimum="")
        adapter.get_position.side_effect = _held_everywhere
        now = [TEST_CLOCK_NOW]
        trader, _, _ = _working_exits(adapter, now, store)
        trader.request_flatten("desk asked to close")
        trader._poll_cycle()
        aaa = trader._active_orders[0]
        trader._halt_live(
            title="Ambiguous Restored Order", message="an exit cannot be found", order=aaa
        )
        assert aaa.cancel_requested

        now[0] += timedelta(seconds=60)
        trader, events, alerts = _working_exits(adapter, now, store)
        cancelled = lambda order_id, _symbol: {**_accepted(order_id), "status": "canceled"}  # noqa: E731
        if read == "applies":
            adapter.get_order.side_effect = cancelled
        else:
            adapter.get_order.side_effect = lambda order_id, _symbol: {
                **_accepted(order_id),
                "status": "bogus-status",
            }
            adapter.cancel_order.side_effect = cancelled
        trader._initialize_run()

        assert [order.request.symbol for order in trader._active_orders] == ["BBB", "DUST"]
        [skip] = _skips(events, "close_cancelled")
        assert skip.symbol == "AAA"
        assert skip.detail["message"] == "ended cancelled after a cancel the engine requested"
        [close] = _titled(alerts, "Close Cancelled")
        assert "still tracked: BBB" in close["message"]
        assert _titled(alerts, "Order Timeout") == []

    def test_a_failing_event_sink_does_not_hold_back_the_halt_s_cancels(self):
        """A halt of a running account ends a close carrying a recovery reason too."""
        adapter = _adapter(below_minimum="")
        now = [TEST_CLOCK_NOW]
        trader, _, alerts = _working_exits(adapter, now)
        trader._execute_live_decision(
            [
                OrderIntent(action="close", symbol=symbol, reason=REASON_OPERATOR_FLATTEN)
                for symbol in SYMBOLS
            ],
            _bars(),
            TEST_CLOCK_NOW,
        )
        [aaa, *_] = trader._active_orders

        def failing_sink(event):
            if event.event_type == "decision_skipped":
                raise RuntimeError("custom sink down")

        trader._on_runtime_event = failing_sink
        adapter.cancel_order.side_effect = lambda order_id, _symbol: (
            (_ for _ in ()).throw(RuntimeError("venue did not answer the cancel"))
            if order_id == aaa.order_id
            else {**_accepted(order_id), "status": "canceled"}
        )
        trader.halt("desk asked to stop")

        assert trader._active_orders == [aaa], "BBB and DUST were dropped all the same"
        [halt] = _titled(alerts, "Manual Halt")
        assert "custom sink down" not in halt["message"]


BREACH_TS = datetime(2025, 1, 1, 9, tzinfo=UTC)


def _breached_with_a_working_order(adapter, **kwargs):
    """A trader past its drawdown limit while an AAA buy still works at the venue."""
    trader, events, alerts = _trader(adapter, **kwargs)
    trader._risk_policy = RiskPolicy(max_drawdown_rate=0.2)
    trader._cash = 0.0
    trader._equity_peak = 1_000.0
    working = TrackedOrder(
        request=OrderRequest(
            client_order_id="rest-1",
            symbol="AAA",
            side="buy",
            quantity=1.0,
            order_type="limit",
            limit_price=90.0,
            submitted_at=TEST_CLOCK_NOW,
            reference_price=100.0,
        ),
        placement_attempted=True,
        placement_attempted_at=TEST_CLOCK_NOW,
        order_id="rest-1",
        status="accepted",
    )
    trader._active_orders = [working]
    adapter.get_order.return_value = _accepted("rest-1")
    return trader, events, alerts, working


class TestDrawdownBreachWithAWorkingOrder:
    """Exits are sized from the book a working order leaves, so it is cancelled first."""

    def test_an_order_the_venue_cancels_at_once_is_followed_by_the_exits(self):
        adapter = _adapter(below_minimum="")
        adapter.cancel_order.return_value = {**_accepted("rest-1"), "status": "canceled"}
        trader, _, alerts, _ = _breached_with_a_working_order(adapter)

        trader._record_equity(BREACH_TS)

        adapter.cancel_order.assert_called_once()
        assert _submitted(adapter) == SYMBOLS
        assert trader._active_orders == []
        assert trader._positions == {}
        assert trader._halted is True
        [breach] = _titled(alerts, "Max Drawdown Breach")
        assert "flattened account positions and halted" in breach["message"]

    def test_exits_wait_until_the_venue_confirms_the_order_ended(self):
        adapter = _adapter(below_minimum="")
        pending = {**_accepted("rest-1"), "status": "pending_cancel"}
        adapter.cancel_order.return_value = pending
        trader, events, alerts, working = _breached_with_a_working_order(adapter)

        trader._record_equity(BREACH_TS)

        adapter.place_order.assert_not_called()
        assert trader._halted is True
        assert trader._active_orders == [working]
        [breach] = _titled(alerts, "Max Drawdown Breach")
        assert (
            "exits wait on the working orders' cancellation and halted; "
            "awaiting cancel confirmation for AAA order_id=rest-1 (cancel_pending)"
        ) in breach["message"]

        adapter.get_order.return_value = pending
        trader._poll_cycle()

        adapter.place_order.assert_not_called()
        adapter.cancel_order.assert_called_once()

        adapter.get_order.return_value = {**_accepted("rest-1"), "status": "canceled"}
        trader._poll_cycle()

        assert _submitted(adapter) == SYMBOLS
        assert trader._active_orders == []
        assert trader._positions == {}
        assert trader._halted is True
        [completed] = _titled(alerts, "Halt Cancellation Completed")
        assert "the Max Drawdown Breach exits go out now" in completed["message"]
        _, flattened = _titled(alerts, "Max Drawdown Breach")
        assert (
            "flattened account positions once the working orders ended; still halted"
            in flattened["message"]
        )
        assert [event.detail["reason"] for event in events if event.event_type == "halted"] == [
            "Max Drawdown Breach"
        ], "one breach, one halt"

    @pytest.mark.parametrize(
        ("book", "halt"),
        [
            ("matches", None),
            ("differs", "Position Reconciliation Mismatch"),
            ("positions_unread", "Position Reconciliation Failed"),
            ("open_orders_unread", "Order Reconciliation Failed"),
        ],
    )
    def test_a_restart_during_the_wait_sends_the_exits_only_from_a_matched_book(self, book, halt):
        """The exits are sized at the restart, so a book it could not read or match drops them.

        During the downtime the operator may have closed BBB at the venue,
        which a second close would reopen the other way.
        """
        store = MemoryLiveStateStore(restart_durable_for_tests=True)
        adapter = _adapter(below_minimum="")
        adapter.get_position.side_effect = _held_everywhere
        adapter.cancel_order.return_value = {**_accepted("rest-1"), "status": "pending_cancel"}
        trader, _, _, _ = _breached_with_a_working_order(adapter, state_store=store)
        trader._record_equity(BREACH_TS)
        assert trader._halted is True
        adapter.place_order.assert_not_called()

        trader, _, alerts = _trader(adapter, state_store=store)
        adapter.get_order.return_value = {**_accepted("rest-1"), "status": "canceled"}
        if book == "differs":
            adapter.get_position.side_effect = lambda request: (
                {"symbol": "BBB", "size": 0.0, "avg_price": None, "unrealized_pnl": 0.0}
                if request.symbol == "BBB"
                else _held_everywhere(request)
            )
        elif book == "positions_unread":
            adapter.get_position.side_effect = RuntimeError("positions unavailable")
        elif book == "open_orders_unread":
            adapter.list_open_orders.side_effect = RuntimeError("open orders unavailable")
        trader._initialize_run()
        adapter.get_position.side_effect = _held_everywhere
        adapter.list_open_orders.side_effect = None
        trader._poll_cycle()

        assert trader._halted is True
        if halt is None:
            restarted, sent = _titled(alerts, "Max Drawdown Breach")
            assert (
                "restarted halted with AAA, BBB, DUST open; its exits go out next cycle"
                in restarted["message"]
            )
            assert "flattened account positions once the working orders ended" in sent["message"]
            assert _submitted(adapter) == SYMBOLS
            assert trader._positions == {}
        else:
            [halted] = _titled(alerts, halt)
            assert "the Max Drawdown Breach exits not yet sent are dropped" in halted["message"]
            [restarted] = _titled(alerts, "Max Drawdown Breach")
            assert (
                "restarted halted with AAA, BBB, DUST open; its exits are dropped, not sent"
                in restarted["message"]
            )
            adapter.place_order.assert_not_called()
            assert trader._pending_flatten is None
