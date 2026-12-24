"""What a decision queued waits for its turn, however long, unless a store outage held it.

While the state store answers, a closed market, a broker slow to fill or a run
that polls seldom only delays the queue. The strategy decides nothing
meanwhile, so dropping the entry of a reversal would leave the run flat
without deciding to be. An entry the outage itself held back is dropped once
its symbol's calendar has completed a newer bar.
"""

from __future__ import annotations

from contextlib import suppress
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest
from librae.core.run_config import RuntimePolicy
from librae.core.strategy import Context, OrderIntent, Strategy
from librae.core.trading_calendar import period_close
from librae.live.alerts import Alerts
from librae.live.engine import _LiveSwitch
from librae.live.state import MemoryLiveStateStore, StateStoreUnavailableError

from tests.engine.live_factories import (
    _make_ohlcv_df,
    _test_cfg,
    _test_execution_identity,
    capture_alerts,
    make_live_runner,
)

pytest.importorskip("exchange_calendars")

SYMBOLS = ["AAA", "BBB"]


def _utc(*moment: int) -> datetime:
    return datetime(*moment, tzinfo=UTC)  # type: ignore[misc]


# The calendars of AAA and BBB, their timeframe, and the bar starts the run sees.
WEEKEND = (("XNYS", "XNYS"), "D1", [_utc(2026, 11, day, 14, 30) for day in (4, 5, 6, 9)])
DAY_CLOSE = (("XTAIFEX", "XTAIFEX"), "H1", [_utc(2026, 11, 11, hour, 45) for hour in (2, 3, 4)])
ALWAYS = (("24/7", "24/7"), "H1", [_utc(2026, 11, 11, hour) for hour in range(1, 9)])
# AAA trades on past Friday's close, BBB not until Sunday.
ONE_CLOSED = (("24/7", "CMES"), "H1", [_utc(2026, 11, 13, hour) for hour in (20, 21, 22)])

REVERSAL = [
    OrderIntent(action="close", symbol="AAA"),
    OrderIntent(action="short", symbol="AAA", quantity=6.0),
]
TWO_SYMBOLS = [
    OrderIntent(action="long", symbol="AAA", quantity=5.0),
    OrderIntent(action="short", symbol="BBB", quantity=6.0),
]


class _Store(MemoryLiveStateStore):
    down = False

    def save(self, state, orders=()) -> None:
        if self.down:
            raise StateStoreUnavailableError("save")
        super().save(state, orders)


class _Run:
    """A live run on one market whose broker fills up to ``fills`` of each order."""

    def __init__(self, market, decided_on: datetime, decision, *, poll_seconds: float = 60) -> None:
        calendars, self.timeframe, self.starts = market
        self.calendars = dict(zip(SYMBOLS, calendars, strict=True))
        self.now, self.fills = self.starts[0], float("inf")
        self.orders: dict[str, dict] = {}
        self.sent: list[tuple[str, str, float]] = []
        self.positions = dict.fromkeys(SYMBOLS, 0.0)
        self.events: list = []
        self.alerts: list[dict] = []
        self.store = _Store(restart_durable_for_tests=True)
        # AAA is held from the first bar, for a decision to close.
        script = {decided_on: decision}
        if decision is REVERSAL:
            script[self.starts[0]] = [OrderIntent(action="long", symbol="AAA", quantity=5.0)]

        class Scripted(Strategy):
            def on_bar(self, ctx: Context):
                return script.get(ctx.ts, [])

        alerts = Alerts()
        capture_alerts(alerts, self.alerts)
        self.trader = make_live_runner(
            Scripted(),
            lambda symbol, *_args, **_kwargs: self.frame(symbol),
            config=_test_cfg(
                mode="live",
                symbols=SYMBOLS,
                timeframe=self.timeframe,
                warmup_periods=1,
                runtime=RuntimePolicy(poll_seconds=poll_seconds),
                instrument_overrides={
                    symbol: {
                        "instrument_type": "contract_perpetual",
                        "quantity_step": 1.0,
                        "min_quantity": 1.0,
                        "calendar_id": self.calendars[symbol],
                    }
                    for symbol in SYMBOLS
                },
            ),
            order_adapter=self,
            state_store=self.store,
            clock=lambda: self.now,
            on_runtime_event=self.events.append,
            alerts=alerts,
        )

    def closed(self, start: datetime, symbol: str = "AAA") -> datetime:
        return period_close(start, self.timeframe, self.calendars[symbol]).to_pydatetime()

    def frame(self, symbol: str) -> pd.DataFrame:
        starts = [start for start in self.starts if self.closed(start, symbol) <= self.now]
        closes = [100.0 + number for number in range(len(starts))]
        return _make_ohlcv_df(len(starts)).assign(
            ts=starts,
            open=closes,
            high=closes,
            low=closes,
            close=closes,
            available_at=[self.closed(start, symbol) for start in starts],
        )

    def poll(self, now: datetime) -> None:
        self.now = now
        self.trader._last_reconciliation_at = now
        self.trader._poll_cycle()

    def until(self, start: datetime) -> None:
        """Start the run and poll a minute after each bar up to the one at ``start`` closes."""
        self.now = self.closed(self.starts[0]) + timedelta(minutes=1)
        self.trader._initialize_run()
        for bar in self.starts[: self.starts.index(start) + 1]:
            self.fills = 0.0 if bar == start else float("inf")
            self.poll(self.closed(bar) + timedelta(minutes=1))

    def dropped(self) -> list[str]:
        return [
            event.symbol
            for event in self.events
            if event.event_type == "decision_skipped" and "position_effect" in event.detail
        ]

    # ── the broker ──

    def execution_identity(self):
        return _test_execution_identity()

    def prepare_order(self, signal: dict) -> dict:
        return dict(signal)

    def place_order(self, signal: dict) -> dict:
        order = {
            "id": f"order-{len(self.orders) + 1}",
            "clientOrderId": signal["client_order_id"],
            "symbol": signal["symbol"],
            "side": signal["side"],
            "amount": float(signal["quantity"]),
            "status": "open",
            "filled": 0.0,
        }
        self.orders[order["id"]] = order
        self.sent.append((order["symbol"], signal["position_effect"], order["amount"]))
        return self.get_order(order["id"], order["symbol"])

    def get_order(self, order_id: str, _symbol: str) -> dict:
        order = self.orders[order_id]
        filled = min(order["amount"], self.fills)
        if order["status"] == "open" and filled > order["filled"]:
            bought = filled - order["filled"]
            self.positions[order["symbol"]] += bought if order["side"] == "buy" else -bought
            order.update(
                status="filled" if filled == order["amount"] else "open",
                filled=filled,
                average=100.0,
                commission=0.0,
                executed_at=self.now,
            )
        return dict(order)

    def find_order(self, client_order_id: str, symbol: str) -> dict | None:
        for order in self.orders.values():
            if order["clientOrderId"] == client_order_id:
                return self.get_order(order["id"], symbol)
        return None

    def list_open_orders(self, symbol: str) -> list[dict]:
        return []

    def cancel_order(self, order_id: str, symbol: str) -> dict:
        self.orders[order_id]["status"] = "canceled"
        return dict(self.orders[order_id])

    def get_position(self, request) -> dict:
        return {
            "symbol": request.symbol,
            "size": self.positions[request.venue_symbol],
            "avg_price": 100.0,
            "unrealized_pnl": 0.0,
        }

    def get_balance(self, currency: str) -> dict[str, float]:
        return {"free": 100_000.0, "used": 0.0, "total": 100_000.0}


@pytest.mark.parametrize("decision", [REVERSAL, TWO_SYMBOLS], ids=["reversal", "two symbols"])
@pytest.mark.parametrize(
    ("market", "decided_on", "working", "filled", "poll_seconds"),
    [
        pytest.param(
            WEEKEND,
            _utc(2026, 11, 6, 14, 30),
            [_utc(2026, 11, 7, 12), _utc(2026, 11, 8, 12)],
            _utc(2026, 11, 9, 14, 31),
            60,
            id="over a weekend",
        ),
        pytest.param(
            DAY_CLOSE,
            _utc(2026, 11, 11, 4, 45),
            [_utc(2026, 11, 11, 6, 50)],
            _utc(2026, 11, 11, 7, 1),
            60,
            id="over the break before a night session",
        ),
        pytest.param(
            ALWAYS,
            _utc(2026, 11, 11, 3),
            [],
            _utc(2026, 11, 11, 6, 1),
            7200,
            id="polled every other bar",
        ),
        pytest.param(
            ALWAYS,
            _utc(2026, 11, 11, 3),
            [_utc(2026, 11, 11, hour, 30) for hour in (4, 5, 6)],
            _utc(2026, 11, 11, 7, 30),
            60,
            id="behind an order the broker is slow to fill",
        ),
    ],
)
def test_an_entry_waits_for_the_order_ahead_while_the_store_answers(
    market, decided_on, working, filled, poll_seconds, decision
) -> None:
    run = _Run(market, decided_on, decision, poll_seconds=poll_seconds)
    run.until(decided_on)
    ahead, entry = (
        [("AAA", "close", 5.0), ("AAA", "open", 6.0)]
        if decision is REVERSAL
        else [("AAA", "open", 5.0), ("BBB", "open", 6.0)]
    )
    assert run.sent[-1] == ahead

    for now in working:
        run.poll(now)
        assert run.sent[-1] == ahead

    run.fills = float("inf")
    run.poll(filled)
    assert run.sent[-2:] == [ahead, entry]
    assert run.dropped() == []
    assert run.positions == (
        {"AAA": -6.0, "BBB": 0.0} if decision is REVERSAL else {"AAA": 5.0, "BBB": -6.0}
    )
    assert run.trader._active_orders == []


def _held_by_an_outage(market, decided_on: datetime, decision) -> _Run:
    """A run whose store went down as it saved the queue of ``decision``."""
    run = _Run(market, decided_on, decision)
    run.until(run.starts[run.starts.index(decided_on) - 1])
    run.fills = float("inf")
    save, sent = run.store.save, len(run.sent)

    def go_down(state, orders=()) -> None:
        run.store.down = run.store.down or any(not row.placement_attempted for row in orders)
        save(state, orders)

    run.store.save = go_down  # type: ignore[method-assign]
    with pytest.raises(StateStoreUnavailableError):
        run.poll(run.closed(decided_on) + timedelta(minutes=1))
    run.store.save = save  # type: ignore[method-assign]
    assert len(run.sent) == sent and len(run.trader._active_orders) == 2
    return run


@pytest.mark.parametrize(
    ("market", "decided_on", "polled", "back_at", "effects"),
    [
        pytest.param(
            WEEKEND,
            _utc(2026, 11, 6, 14, 30),
            [_utc(2026, 11, 7, 12)],
            _utc(2026, 11, 9, 20, 59),
            ["close", "open"],
            id="Friday's daily bar, before Monday's close",
        ),
        pytest.param(
            WEEKEND,
            _utc(2026, 11, 6, 14, 30),
            [_utc(2026, 11, 7, 12)],
            _utc(2026, 11, 9, 21),
            ["close"],
            id="Friday's daily bar, at Monday's close",
        ),
        pytest.param(
            WEEKEND,
            _utc(2026, 11, 6, 14, 30),
            [],
            _utc(2026, 11, 9, 21),
            ["close"],
            id="Friday's daily bar, not polled until Monday's close",
        ),
        pytest.param(
            DAY_CLOSE,
            _utc(2026, 11, 11, 4, 45),
            [_utc(2026, 11, 11, 6, 50)],
            _utc(2026, 11, 11, 7, 59),
            ["close", "open"],
            id="the day session's last bar, before the night's first close",
        ),
        pytest.param(
            DAY_CLOSE,
            _utc(2026, 11, 11, 4, 45),
            [_utc(2026, 11, 11, 6, 50)],
            _utc(2026, 11, 11, 8),
            ["close"],
            id="the day session's last bar, at the night's first close",
        ),
        pytest.param(
            ALWAYS,
            _utc(2026, 11, 11, 3),
            [_utc(2026, 11, 11, 4, 30)],
            _utc(2026, 11, 11, 4, 59),
            ["close", "open"],
            id="an hourly bar, before the next close",
        ),
        pytest.param(
            ALWAYS,
            _utc(2026, 11, 11, 3),
            [_utc(2026, 11, 11, 4, 30)],
            _utc(2026, 11, 11, 5),
            ["close"],
            id="an hourly bar, at the next close",
        ),
    ],
)
def test_an_outage_outdates_an_entry_once_its_calendar_completed_a_newer_bar(
    market, decided_on, polled, back_at, effects
) -> None:
    """The decision is queued a minute into the next bar; the exit ahead goes out regardless."""
    run = _held_by_an_outage(market, decided_on, REVERSAL)
    for now in polled:
        with pytest.raises(StateStoreUnavailableError):
            run.poll(now)

    run.store.down = False
    run.poll(back_at)

    assert [effect for _, effect, _ in run.sent[1:]] == effects
    assert run.dropped() == ["AAA"] * (2 - len(effects))


def test_an_outage_that_ends_late_in_a_poll_still_outdates_the_entry() -> None:
    run = _held_by_an_outage(WEEKEND, _utc(2026, 11, 6, 14, 30), REVERSAL)
    with pytest.raises(StateStoreUnavailableError):
        run.poll(_utc(2026, 11, 9, 21, 1))
    run.store.down = False
    run.trader._persist_state()  # as the audit queue's write, after the order work, does

    run.poll(_utc(2026, 11, 9, 21, 2))

    assert [effect for _, effect, _ in run.sent[1:]] == ["close"]
    assert run.dropped() == ["AAA"]


def test_an_outage_met_at_the_placement_and_over_in_the_same_poll_outdates_the_entry() -> None:
    """The close fills at 05:01, the write before the entry's placement fails, and the
    drawdown check on the bar that just closed writes again."""
    decided_on = _utc(2026, 11, 11, 3)
    run = _Run(ALWAYS, decided_on, REVERSAL)
    run.until(decided_on)
    save, failed = run.store.save, []

    def fail_the_placement(state, orders=()) -> None:
        if not failed and any(
            row.request.position_effect == "open" and row.placement_attempted for row in orders
        ):
            failed.append(run.now)
            raise StateStoreUnavailableError("save")
        save(state, orders)

    run.store.save = fail_the_placement  # type: ignore[method-assign]
    run.fills = float("inf")
    with pytest.raises(StateStoreUnavailableError):
        run.poll(_utc(2026, 11, 11, 5, 1))
    assert failed and not run.trader._checkpoint_failing

    run.poll(_utc(2026, 11, 11, 5, 2))

    assert [effect for _, effect, _ in run.sent[1:]] == ["close"]
    assert run.dropped() == ["AAA"]


@pytest.mark.parametrize(
    ("down", "sent"),
    [
        ([_utc(2026, 11, 11, 5, 30)], ["AAA"]),
        ([_utc(2026, 11, 11, 5, 30), _utc(2026, 11, 11, 6, 30)], []),
    ],
    ids=["over before the switch", "past the switch"],
)
def test_an_outage_holds_an_entry_that_waits_for_a_switch_only_from_the_switch(down, sent) -> None:
    """BBB's contract switches at 06:00, and AAA's entry, queued with it at 04:01, waits for it."""
    decided_on = _utc(2026, 11, 11, 3)
    run = _Run(ALWAYS, decided_on, [OrderIntent(action="long", symbol="AAA", quantity=5.0)])
    run.trader._live_switches = lambda starts: (  # type: ignore[method-assign]
        {"BBB": _LiveSwitch("BBB202612", _utc(2026, 11, 11, 6))} if "BBB" in starts else {}
    )
    run.until(decided_on)
    assert run.trader._active_orders and run.sent == []

    run.store.down = True
    for now in down:
        with pytest.raises(StateStoreUnavailableError):
            run.poll(now)
    run.store.down, run.fills = False, float("inf")
    run.poll(down[-1] + timedelta(minutes=1))
    run.poll(_utc(2026, 11, 11, 6, 40))

    assert [symbol for symbol, _, _ in run.sent] == sent
    assert run.dropped() == ["AAA"] * (1 - len(sent))


def test_an_outage_that_ended_does_not_outdate_an_entry_that_then_waits() -> None:
    """The store is back on Sunday; the close it held up fills on Tuesday."""
    run = _held_by_an_outage(WEEKEND, _utc(2026, 11, 6, 14, 30), REVERSAL)
    run.store.down, run.fills = False, 0.0
    run.poll(_utc(2026, 11, 8, 12))
    run.poll(_utc(2026, 11, 9, 21, 1))
    run.fills = float("inf")

    run.poll(_utc(2026, 11, 10, 14, 31))

    assert [effect for _, effect, _ in run.sent[1:]] == ["close", "open"]
    assert run.dropped() == []


@pytest.mark.parametrize(
    ("fills", "sent"), [(0.0, ["AAA", "BBB"]), (1.0, ["AAA", "BBB"]), (5.0, ["AAA"])]
)
def test_an_outage_holds_an_entry_only_once_the_order_ahead_of_it_ended(fills, sent) -> None:
    decided_on = _utc(2026, 11, 11, 3)
    run = _Run(ALWAYS, decided_on, TWO_SYMBOLS)
    run.until(decided_on)
    run.store.down, run.fills = True, fills
    with suppress(StateStoreUnavailableError):  # none if there is no fill to save
        run.poll(_utc(2026, 11, 11, 5, 30))

    run.store.down, run.fills = False, float("inf")
    run.poll(_utc(2026, 11, 11, 5, 31))

    assert [symbol for symbol, _, _ in run.sent] == sent
    assert run.dropped() == ["BBB"] * (2 - len(sent))


@pytest.mark.parametrize(("group", "sent"), [(None, ["BBB"]), ("pair", [])])
def test_each_symbol_is_judged_by_its_own_calendar_and_a_group_whole(group, sent) -> None:
    decision = [
        OrderIntent(action="long", symbol="AAA", quantity=5.0, group_id=group),
        OrderIntent(action="short", symbol="BBB", quantity=6.0, group_id=group),
    ]
    run = _held_by_an_outage(ONE_CLOSED, _utc(2026, 11, 13, 22), decision)

    run.store.down = False
    run.poll(_utc(2026, 11, 14, 0, 1))

    assert [symbol for symbol, _, _ in run.sent] == sent
    assert run.dropped() == [symbol for symbol in SYMBOLS if symbol not in sent]


@pytest.mark.parametrize("fails", [False, True], ids=["the store takes it", "its write fails"])
def test_a_flatten_goes_ahead_of_the_drop(fails) -> None:
    """It drops the queue itself, in its own writes, and alerts as a flatten only."""
    run = _held_by_an_outage(WEEKEND, _utc(2026, 11, 6, 14, 30), REVERSAL)
    run.store.down = False
    save, close = run.store.save, run.trader._active_orders[0].request.client_order_id

    def refuse_the_drop(state, orders=()) -> None:
        # The drop's own write: the entry gone with the exit ahead of it still queued.
        if fails and [order.request.client_order_id for order in state.active_orders] == [close]:
            raise RuntimeError("refused")
        save(state, orders)

    run.store.save = refuse_the_drop  # type: ignore[method-assign]
    run.trader.request_flatten("drill")

    run.poll(_utc(2026, 11, 9, 21, 1))

    assert run.positions == {"AAA": 0.0, "BBB": 0.0}
    assert run.trader._halted
    assert run.dropped() == []
    assert "decision_skipped" not in {alert["kind"] for alert in run.alerts}


@pytest.mark.parametrize("stop", ["request_halt", "request_flatten"])
def test_the_outage_is_forgotten_with_the_queue_it_held(stop) -> None:
    """So it cannot outdate a queue planned after the account trades again."""
    run = _held_by_an_outage(WEEKEND, _utc(2026, 11, 6, 14, 30), REVERSAL)
    run.store.down = False
    getattr(run.trader, stop)("drill")

    run.poll(_utc(2026, 11, 9, 21, 1))
    run.poll(_utc(2026, 11, 9, 21, 2))

    assert run.trader._halted and run.trader._active_orders == []
    assert run.trader._store_failed_at is None
    assert run.dropped() == []


def test_a_queue_is_not_held_back_by_a_failure_from_before_it_was_planned() -> None:
    """With ``decide_at`` a decision can follow a failed audit write in the same poll."""
    decided_on = _utc(2026, 11, 11, 3)
    run = _Run(ALWAYS, decided_on, REVERSAL)
    decide = run.trader._strategy.on_bar

    def fail_then_decide(ctx: Context):
        run.trader._store_failed_at = run.now
        return decide(ctx)

    run.trader._strategy.on_bar = fail_then_decide  # type: ignore[method-assign]
    run.until(decided_on)

    assert len(run.trader._active_orders) == 2
    assert run.trader._store_failed_at is None
