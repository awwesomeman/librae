"""A live bar's decision goes out once, wherever the process dies and is started again.

The broker, the state store and the clock outlive the process. Each run is
repeated with the process dying at every point it reads or writes one of
them, then started again on the same bar, and the broker's own record says
what was sent. No order is sent twice, whatever the strategy decides without
looking at its position; one that never went out is named in an alert; and
one whose outcome nobody knows halts the account. The table of position
events, written after the checkpoint, ends with each fill once.

An error the process survives is held to the same: the next poll finds the
orders of the failed one already out.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Collection, Iterator
from datetime import UTC, datetime

import pandas as pd
import pytest
from librae import Backtest
from librae.core.cost_model import CostModel
from librae.core.executor import PositionEvent
from librae.core.market_data import FeatureBatch
from librae.core.run_config import ExecutionPolicy, RiskPolicy
from librae.core.strategy import Context, OrderIntent, PortfolioWeights, Strategy
from librae.core.utils import make_event_id
from librae.live.alerts import Alerts
from librae.live.executor import BrokerUnavailableError
from librae.live.state import (
    LiveRuntimeState,
    MemoryLiveStateStore,
    StateStoreUnavailableError,
)

from tests.conftest import declare_instruments
from tests.engine.live_factories import (
    _make_ohlcv_df,
    _test_cfg,
    _test_execution_identity,
    capture_alerts,
    make_live_runner,
)

_SYMBOLS = ["AAA", "BBB"]
_PRICE = 100.0
# How many bars have closed when the setup, the decision under test, and the
# next one, which orders nothing, are made.
_SETUP, _DECISION, _NEXT = 5, 6, 7
# The closed bars each poll finds: polls enough for each bar's orders to fill,
# at once or in parts, and for one failed poll to be made up.
_POLLS = {False: [5, 6, 6, 7], True: [5] * 3 + [6] * 6 + [7]}


def _bars(count: int) -> pd.DataFrame:
    return _make_ohlcv_df(count).assign(open=_PRICE, high=_PRICE, low=_PRICE, close=_PRICE)


class _Dies(BaseException):
    """The process is gone: nothing in it handles this."""


class _Store(MemoryLiveStateStore):
    """Passes a point before and after each save."""

    def __init__(self, world: _World) -> None:
        super().__init__(restart_durable_for_tests=True)
        self._world = world
        self.saved: LiveRuntimeState | None = None

    def save(self, state, orders=()) -> None:
        self._world.reach("save", StateStoreUnavailableError)
        super().save(state, orders)
        self.saved = state
        self._world.reach("saved", StateStoreUnavailableError)


class _World:
    """What outlives a process: the clock, the market, the broker and the store.

    The process dies at the ``dies_at``-th point it reaches, or gets an outage
    at ``fails_for`` points from the ``fails_at``-th on, the store's lasting
    until the poll ``back_at`` if given. With ``slow`` an order
    fills 1 one poll after it is placed and whole one poll later, as do those
    placed on the polls in ``rests``; else at once. ``polls`` gives the bars
    closed by each poll, ``late`` those that have arrived for BBB, and
    ``between`` what an operator does before the poll it is keyed by.
    """

    def __init__(
        self,
        script: dict[int, object],
        *,
        slow: bool = False,
        rests: Collection[int] = (),
        batch: bool = False,
        durable_audit: bool = True,
        polls: list[int] | None = None,
        late: list[int] | None = None,
        dies_at: int | None = None,
        fails_at: int | None = None,
        fails_for: int = 1,
        back_at: int = 0,
        risk: RiskPolicy | None = None,
        fill_price: float = _PRICE,
        between: dict[int, Callable[[_World], object]] | None = None,
    ) -> None:
        self._script, self._slow, self._rests, self._batch = script, slow, rests, batch
        self._durable_audit = durable_audit
        self._polls = polls or _POLLS[slow]
        self._arrived = {"AAA": self._polls, "BBB": late or self._polls}
        self._dies_at = dies_at
        self._fails = range(fails_at, fails_at + fails_for) if fails_at else range(0)
        self._back_at = back_at
        self._risk, self._fill_price, self._between = risk, fill_price, between or {}
        # Each point passed, with the bar it was passed on.
        self.points: list[tuple[int, str]] = []
        self.poll = 0
        self.orders: dict[str, dict] = {}
        self.positions: Counter[str] = Counter()
        # Every order the broker took, by the bar it was sent on.
        self.sent: list[tuple[int, str, str, float]] = []
        # The bar each of them was planned on.
        self.planned_on: list[int] = []
        # The ids of orders that came without a saved record of their sending.
        self.unsaved: list[str] = []
        self.calls: list[int] = []
        self.held: dict[int, dict[str, int]] = {}
        # The newest bar of each symbol that the features of each bar read.
        self.read: dict[int, dict[str, int]] = {}
        self._available: dict[tuple[str, int], datetime] = {}
        self.audited: Counter[tuple[str, int]] = Counter()
        # The table of position events: like the database, it keeps the first
        # row of an event id and time, and adds one of another time.
        self.recorded_events: dict[tuple[str, datetime], PositionEvent] = {}
        self.alerts: list[dict] = []
        self.events: list = []
        self.starts = 0
        # When the process died: whether the decision had sent an order, and
        # whether the store held one the broker does not know as sent, or a
        # target rebalance not done yet.
        self.under_way = self.unknown = self.unfinished = False
        self.store = _Store(self)
        self.trader = None

    # ── the clock and the market ──

    @property
    def bars(self) -> int:
        return self.arrived("AAA")

    def arrived(self, symbol: str) -> int:
        return self._arrived[symbol][min(self.poll, len(self._polls) - 1)]

    @property
    def now(self) -> datetime:
        return datetime(2025, 1, 1, self.bars, 1 + self.poll, tzinfo=UTC)

    def frame(self, symbol: str) -> pd.DataFrame:
        """The bars that have arrived, a late one available from when it did."""
        bars = range(1, self.arrived(symbol) + 1)
        for bar in bars:
            closed = datetime(2025, 1, 1, bar, tzinfo=UTC)
            late = self.poll > 0 and bar < self.bars
            self._available.setdefault((symbol, bar), self.now if late else closed)
        return _bars(len(bars)).assign(available_at=[self._available[symbol, bar] for bar in bars])

    def reach(self, point: str, outage: type[Exception]) -> None:
        self.points.append((self.bars, point))
        if len(self.points) == self._dies_at:
            raise _Dies(point)
        down = self._fails and len(self.points) >= self._fails.start and self.poll < self._back_at
        if len(self.points) in self._fails or (down and outage is StateStoreUnavailableError):
            raise outage(point)

    # ── the broker ──

    def execution_identity(self):
        return _test_execution_identity()

    def prepare_order(self, signal: dict) -> dict:
        return dict(signal)

    def place_order(self, signal: dict) -> dict:
        if not any(
            order.placement_attempted and order.request.client_order_id == signal["client_order_id"]
            for order in self.store.saved.active_orders
        ):
            self.unsaved.append(signal["client_order_id"])
        self.reach("place", ConnectionError)
        order = {
            "id": f"order-{len(self.orders) + 1}",
            "clientOrderId": signal["client_order_id"],
            "symbol": signal["symbol"],
            "side": signal["side"],
            "amount": float(signal["quantity"]),
            "status": "open",
            "filled": 0.0,
            "placed": self.poll,
        }
        self.orders[order["id"]] = order
        effect = "entry" if signal["position_effect"] in ("open", "add") else "exit"
        self.sent.append((self.bars, order["symbol"], effect, order["amount"]))
        self.planned_on.append(self.trader._active_orders[0].request.submitted_at.hour + 1)
        report = self._report(order)
        self.reach("placed", ConnectionError)
        return report

    def _report(self, order: dict) -> dict:
        waited = self.poll - order["placed"]
        whole = waited >= 2 or not (self._slow or order["placed"] in self._rests)
        filled = order["amount"] if whole else 1.0 if waited else 0.0
        if filled > order["filled"]:
            signed = filled - order["filled"]
            self.positions[order["symbol"]] += signed if order["side"] == "buy" else -signed
            order.update(
                filled=filled,
                average=self._fill_price,
                commission=0.0,
                executed_at=self.now,
                status="filled" if whole else "partially_filled",
            )
        return {key: value for key, value in order.items() if key != "placed"}

    def find_order(self, client_order_id: str, symbol: str) -> dict | None:
        self.reach("find", BrokerUnavailableError)
        found = [
            order for order in self.orders.values() if order["clientOrderId"] == client_order_id
        ]
        if len(found) > 1:
            raise ValueError(f"duplicate broker clientOrderId: {client_order_id}")
        return self._report(found[0]) if found else None

    def get_order(self, order_id: str, symbol: str) -> dict:
        self.reach("read", BrokerUnavailableError)
        return self._report(self.orders[order_id])

    def list_open_orders(self, symbol: str) -> list[dict]:
        reports = [self._report(order) for order in self.orders.values()]
        return [
            report
            for report in reports
            if report["symbol"] == symbol and report["status"] != "filled"
        ]

    def cancel_order(self, order_id: str, symbol: str) -> dict:
        raise AssertionError("no order here is cancelled")

    def get_position(self, request) -> dict:
        size = self.positions[request.venue_symbol]
        return {
            "symbol": request.symbol,
            "size": size,
            "avg_price": self._fill_price,
            "unrealized_pnl": 0.0,
        }

    def get_balance(self, currency: str) -> dict[str, float]:
        return {"free": 100_000.0, "used": 0.0, "total": 100_000.0}

    # ── the process ──

    def decide(self, ctx: Context):
        if "AAA" not in ctx.bars:
            return []  # a late bar of BBB, an event of its own
        bar = ctx.ts.hour + 1
        self.calls.append(bar)
        self.held[bar] = {symbol: held.periods_held for symbol, held in ctx.positions.items()}
        return self._script.get(bar, [])

    def start(self) -> None:
        world = self

        class Blind(Strategy):
            def on_bar(self, ctx: Context):
                return world.decide(ctx)

        def audit(symbol, _timeframe, _bar, ts) -> None:
            world.audited[symbol, ts.hour + 1] += 1

        audit.durable_ohlcv_delivery = self._durable_audit

        def record(event: PositionEvent, sequence: int) -> None:
            world.reach("record", OSError)
            event_id = make_event_id(world.trader._run_id, sequence)
            world.recorded_events.setdefault((event_id, event.ts), event)
            world.reach("recorded", OSError)

        record.durable_position_event_delivery = True

        def batch_features(batch: FeatureBatch):
            read = {
                subscription: batch.market_data.history(subscription)
                for subscription in batch.primary_subscriptions
            }
            world.read[batch.event_ts.hour + 1] = {
                subscription.symbol: history.index[-1].hour + 1
                for subscription, history in read.items()
            }
            return {active: read[active] for active in batch.active_primary_subscriptions}

        alerts = Alerts()
        capture_alerts(alerts, self.alerts)
        self.starts += 1
        self.trader = make_live_runner(
            Blind(),
            lambda symbol, *_args, **_kwargs: world.frame(symbol),
            batch_feature_fn=batch_features if self._batch else None,
            config=_test_cfg(
                mode="live",
                symbols=_SYMBOLS,
                risk=self._risk or RiskPolicy(),
                instrument_overrides={
                    symbol: {
                        "instrument_type": "contract_perpetual",
                        "quantity_step": 1.0,
                        "min_quantity": 1.0,
                    }
                    for symbol in _SYMBOLS
                },
            ),
            order_adapter=self,
            state_store=self.store,
            clock=lambda: world.now,
            on_ohlcv=audit,
            on_position_event=record,
            on_runtime_event=self.events.append,
            alerts=alerts,
        )

        def next_poll(_seconds: float) -> None:
            world.poll += 1
            world._between.get(world.poll, lambda _world: None)(world)

        self.trader._sleep = next_poll

    def run(self) -> _World:
        """Poll through every bar, starting a new process when one dies or cannot start."""
        while True:
            try:
                self.start()
                self.trader.run(max_iterations=len(self._polls) - self.poll)
            except (_Dies, StateStoreUnavailableError):
                self.under_way = bool(self.sent_on(_DECISION))
                saved = self.store.saved
                known = {order["clientOrderId"] for order in self.orders.values()}
                self.unknown = saved is not None and any(
                    order.placement_attempted and order.request.client_order_id not in known
                    for order in saved.active_orders
                )
                self.unfinished = saved is not None and saved.live_rebalance is not None
                continue
            ids = Counter(order["clientOrderId"] for order in self.orders.values())
            assert max(ids.values(), default=1) == 1, ids
            assert not self.unsaved
            return self

    # ── what came of it ──

    def dropped(self) -> set[tuple[str, str]]:
        """The entries dropped unsent as too old, each named by an event and in an alert."""
        dropped = {
            (event.symbol, "entry")
            for event in self.events
            if event.event_type == "decision_skipped"
            and event.detail["reason"] in ("planned_before_restart", "held_by_store_outage")
        }
        told = " ".join(
            alert["text"] for alert in self.alerts if alert["kind"] == "decision_skipped"
        )
        assert all(symbol in told for symbol, _ in dropped)
        return dropped

    def halts(self) -> list[str]:
        return [event.detail["reason"] for event in self.events if event.event_type == "halted"]

    def decided_again(self) -> bool:
        return self.under_way and self.calls.count(_DECISION) > 1

    def recorded(self, bar: int = _DECISION) -> bool:
        """Whether the audit sink has the bar of every symbol."""
        return all(self.audited[symbol, bar] for symbol in _SYMBOLS)

    def sent_on(self, bar: int) -> set[tuple[str, str]]:
        return {(symbol, effect) for sent_on, symbol, effect, _ in self.sent if sent_on == bar}

    def sent_twice(self) -> bool:
        per_decision = Counter((bar, symbol, effect) for bar, symbol, effect, _ in self.sent)
        return any(times > 1 for times in per_decision.values())

    def misrecorded(self) -> object:
        """What is wrong with the table of position events, if anything.

        Every fill the run holds is in it once, under an id of its own.
        """
        ids = Counter(event_id for event_id, _ in self.recorded_events)
        filled: Counter[str] = Counter()
        for event in self.recorded_events.values():
            bought = (event.side == "long") == (event.event_type in ("open", "add"))
            filled[event.symbol] += event.fill_quantity if bought else -event.fill_quantity
        if max(ids.values(), default=1) > 1:
            return "an id twice", ids
        if filled != self.positions:
            return "not the fills", filled, self.positions
        return None

    def off_the_book(self) -> bool:
        """Whether the run holds other positions than its broker."""
        ledger = {
            symbol: held.quantity if held.side == "long" else -held.quantity
            for symbol, held in self.trader._positions.items()
        }
        broker = {symbol: size for symbol, size in self.positions.items() if abs(size) > 1e-9}
        return ledger != pytest.approx(broker)


def _long(symbol: str, quantity: float, group_id: str | None = None) -> OrderIntent:
    return OrderIntent(action="long", symbol=symbol, quantity=quantity, group_id=group_id)


def _short(symbol: str, quantity: float, group_id: str | None = None) -> OrderIntent:
    return OrderIntent(action="short", symbol=symbol, quantity=quantity, group_id=group_id)


def _close(symbol: str, quantity: float | None = None) -> OrderIntent:
    return OrderIntent(action="close", symbol=symbol, quantity=quantity)


# None of these looks at the position it holds, as one that does could hide a
# second decision on the same bar.
_DECISIONS: dict[str, dict[int, object]] = {
    "nothing": {_SETUP: [_long("AAA", 5.0)]},
    "entry": {_SETUP: [_long("AAA", 5.0)], _DECISION: [_long("AAA", 6.0)]},
    "reduce": {_SETUP: [_long("AAA", 5.0)], _DECISION: [_close("AAA", 2.0)]},
    "reversal": {_SETUP: [_long("AAA", 5.0)], _DECISION: [_close("AAA"), _short("AAA", 6.0)]},
    "two symbols": {_DECISION: [_long("AAA", 5.0), _short("BBB", 6.0)]},
    "pair": {_DECISION: [_long("AAA", 5.0, "pair"), _short("BBB", 6.0, "pair")]},
}


def _clean(script: dict[int, object], **run) -> _World:
    world = _World(script, **run).run()
    assert world.starts == 1 and not world.halts()
    return world


def _sweep(
    kind: str, script: dict[int, object], *, on: int = _DECISION, fails_for: int = 1, **run
) -> Iterator[tuple[str, _World]]:
    """A run for each point a clean one passes on the bar ``on``, dying or failing there."""
    for at, (bar, point) in enumerate(_clean(script, **run).points, start=1):
        if bar == on:
            yield f"{at} {point}", _World(script, **{kind: at}, fails_for=fails_for, **run).run()


@pytest.mark.parametrize(
    ("decision", "slow", "kind"),
    [
        ("reversal", False, "dies_at"),
        ("reversal", True, "dies_at"),
        ("two symbols", False, "dies_at"),
        ("reversal", False, "fails_at"),
    ],
)
def test_each_fill_is_recorded_once_wherever_a_poll_stops(decision, slow, kind) -> None:
    """The next fill, too, takes a number no other had."""
    script = {**_DECISIONS[decision], _NEXT: [_close("AAA", 1.0)]}
    run = {"slow": slow, "polls": [*_POLLS[slow], _NEXT, _NEXT, _NEXT]}
    clean = _clean(script, **run)
    assert clean.misrecorded() is None
    wrong: dict[str, object] = {}

    for point, world in _sweep(kind, script, **run):
        if world.misrecorded():
            wrong[point] = world.misrecorded()
        elif kind == "fails_at" and "record" in point and world.sent != clean.sent:
            wrong[point] = ("a refused record moved an order", world.sent)

    assert wrong == {}


@pytest.mark.parametrize(
    ("decision", "run"),
    [
        *(pytest.param(name, {}, id=f"{name}, at once") for name in _DECISIONS),
        pytest.param("reversal", {"slow": True}, id="reversal, in parts"),
        pytest.param("entry", {"batch": True}, id="entry, batch features"),
        pytest.param(
            "two symbols",
            {"polls": [5, 6, 6, 6, 6, 7], "late": [5, 5, 5, 6, 6, 7]},
            id="two symbols, one waiting for its bar",
        ),
    ],
)
def test_a_bar_is_decided_once_wherever_the_process_dies(decision, run) -> None:
    script = _DECISIONS[decision]
    clean = _clean(script, **run)
    wrong: dict[str, object] = {}

    for point, world in _sweep("dies_at", script, **run):
        assert world.starts == 2
        if world.sent_twice() or world.off_the_book():
            wrong[point] = ("sent twice", world.sent)
        elif world.halts() != ["Ambiguous Restored Order"] * world.unknown:
            wrong[point] = ("halted", world.halts())
        elif world.halts():
            continue
        elif world.decided_again():
            wrong[point] = ("decided again", world.calls)
        elif not world.recorded():
            wrong[point] = ("not recorded", world.audited)
        elif clean.sent_on(_DECISION) - world.sent_on(_DECISION) != world.dropped():
            wrong[point] = ("not as told", world.sent, world.dropped())
        elif (
            not world.held[_NEXT].items() <= clean.held[_NEXT].items()
            or world.trader._period_index != clean.trader._period_index
        ):
            wrong[point] = ("counted twice", world.held, world.trader._period_index)

    assert wrong == {}


@pytest.mark.parametrize(
    ("decision", "run"),
    [
        pytest.param("entry", {}, id="entry, at once"),
        pytest.param("reversal", {}, id="reversal, at once"),
        pytest.param("pair", {}, id="pair, at once"),
        pytest.param("entry", {"slow": True}, id="entry, in parts"),
        pytest.param("entry", {"batch": True}, id="entry, batch features"),
        pytest.param("entry", {"durable_audit": False}, id="entry, best-effort audit"),
        pytest.param(
            "pair", {"fails_for": 3, "polls": [5, 6, 6, 6, 6, 7]}, id="pair, three points in a row"
        ),
    ],
)
def test_a_bar_is_sent_once_when_the_poll_that_sends_it_fails(decision, run) -> None:
    script = _DECISIONS[decision]
    everything = {
        (symbol, "exit" if action == "close" else "entry")
        for symbol, action in ((o.symbol, o.action) for o in script[_DECISION])
    }
    wrong: dict[str, object] = {}

    for point, world in _sweep("fails_at", script, **run):
        if world.sent_twice() or world.off_the_book():
            wrong[point] = ("sent twice", world.sent)
        elif world.halts():
            # Only for a placement the broker never got.
            if not point.endswith("place") or not world.halts()[0].startswith("Ambiguous"):
                wrong[point] = ("halted", world.halts())
        elif world.sent_on(_DECISION) != everything:
            wrong[point] = ("not sent", world.sent)
        elif not world.recorded():
            wrong[point] = ("not recorded", world.audited)

    assert wrong == {}


# The store is back on bar 8, two after the decision: a bar and more has passed.
_LONG_OUTAGE = {"polls": [5, 6, 6, 7, 8, 8, 9, 9], "back_at": 4}


@pytest.mark.parametrize("decision", [name for name in _DECISIONS if name != "nothing"])
def test_an_entry_a_store_outage_held_for_a_bar_is_dropped_as_at_a_restart(decision) -> None:
    """Exits still go out then, and so does the entry of a pair whose other one had."""
    script = _DECISIONS[decision]
    everything = _clean(script).sent_on(_DECISION)
    # The same bars, with nothing decided on the one under test.
    idle = _clean({_SETUP: script.get(_SETUP, [])}, polls=[5, 6, 6, 6, 8, 8, 9, 9])
    wrong: dict[str, object] = {}
    dropped = 0

    for point, world in _sweep("fails_at", script, **_LONG_OUTAGE):
        late = world.sent_on(8) | world.sent_on(9)
        if world.halts():
            # Only for a placement the broker never got.
            if not point.endswith(" place"):
                wrong[point] = ("halted", world.halts())
        elif world.calls != [bar for bar in (5, 6, 8, 9) if bar != 6 or 6 in world.calls]:
            wrong[point] = ("decided again", world.calls)
        elif _DECISION not in world.calls:
            continue
        elif everything - world.sent_on(_DECISION) - late != world.dropped():
            wrong[point] = ("not as told", world.sent, world.dropped())
        elif any(effect == "entry" for _, effect in late) != (
            decision == "pair" and len(world.sent_on(_DECISION)) == 1
        ):
            wrong[point] = ("sent late, or a pair left at half", world.sent)
        elif world.sent_twice() or world.off_the_book() or world.trader._active_orders:
            wrong[point] = ("sent twice", world.sent)
        elif world.store.saved != world.trader._snapshot_state():
            wrong[point] = ("not saved", world.store.saved)
        elif not world.sent_on(_DECISION) and (
            not world.held[9].items() <= idle.held[9].items()
            or world.trader._period_index != idle.trader._period_index
        ):
            wrong[point] = ("counted twice", world.held, world.trader._period_index)
        dropped += len(world.dropped())

    assert wrong == {}
    assert dropped or decision == "reduce"


def test_a_target_a_store_outage_held_for_a_bar_is_replanned_from_the_newest() -> None:
    """Its exit goes out as queued; each entry is sized on the bar it goes out on."""
    script = {
        _SETUP: PortfolioWeights({"AAA": 0.2}),
        _DECISION: PortfolioWeights({"AAA": -0.1, "BBB": 0.2}),
    }
    wrong: dict[str, object] = {}
    dropped = 0

    for point, world in _sweep("fails_at", script, **_LONG_OUTAGE):
        entries = [
            (sent, planned)
            for (sent, _, effect, _), planned in zip(world.sent, world.planned_on, strict=True)
            if effect == "entry"
        ]
        if world.halts():
            if not point.endswith(" place"):
                wrong[point] = ("halted", world.halts())
        elif any(sent != planned for sent, planned in entries):
            wrong[point] = ("sent late", world.sent, world.planned_on)
        elif world.calls.count(_DECISION) > 1 or world.sent_twice() or world.off_the_book():
            wrong[point] = ("sent twice", world.sent)
        elif _DECISION in world.calls and world.positions != {"AAA": -100.0, "BBB": 200.0}:
            wrong[point] = ("not reached", world.positions)
        dropped += len(world.dropped())

    assert wrong == {}
    assert dropped


def test_a_drop_the_store_fails_is_made_and_told_once_by_the_next_poll() -> None:
    script = _DECISIONS["reversal"]
    first_save = next(
        at for at, passed in enumerate(_clean(script).points, 1) if passed == (_DECISION, "save")
    )
    refused = []

    def refuse_a_drop(world: _World) -> None:
        save = world.store.save

        def refuse_once(state, orders=()) -> None:
            if any(row.status == "cancelled" for row in orders) and not refused:
                refused.append(world.poll)
                raise StateStoreUnavailableError("save")
            save(state, orders)

        world.store.save = refuse_once

    # The bar's own save comes first, then the one that queues its decision.
    world = _World(
        script, fails_at=first_save + 2, **_LONG_OUTAGE, between={4: refuse_a_drop}
    ).run()

    assert refused == [4]
    assert [order[:3] for order in world.sent] == [(5, "AAA", "entry"), (8, "AAA", "exit")]
    told = [alert for alert in world.alerts if alert["kind"] == "decision_skipped"]
    assert world.dropped() == {("AAA", "entry")} and len(told) == 1
    assert world.calls == [5, 6, 8, 9]


@pytest.mark.parametrize(
    ("kind", "slow"),
    [("dies_at", False), ("dies_at", True), ("fails_at", False)],
    ids=["dies, at once", "dies, in parts", "fails, at once"],
)
def test_a_target_is_reached_once_wherever_the_process_dies(kind, slow) -> None:
    """What is left of it goes out on the next bar, sized from the book that bar finds."""
    script = {
        _SETUP: PortfolioWeights({"AAA": 0.2}),
        _DECISION: PortfolioWeights({"AAA": -0.1, "BBB": 0.2}),
    }
    target = {"AAA": -100.0, "BBB": 200.0}
    # A leg that rested is followed on the next bar.
    polls = [bars for bars in range(_SETUP, 11) for _ in range(3)] if slow else None
    run = {"slow": slow, "polls": polls}
    assert _clean(script, **run).positions == target
    wrong: dict[str, object] = {}

    for point, world in _sweep(kind, script, **run):
        if world.halts():
            if not world.unknown and not point.endswith("place"):
                wrong[point] = ("halted", world.halts())
        elif world.sent_twice() or world.positions != target:
            wrong[point] = ("sent", world.sent)
        elif world.decided_again():
            wrong[point] = ("decided again", world.calls)
        elif world.unfinished:
            [told] = [alert for alert in world.alerts if alert["kind"] == "state_recovered"]
            if "target rebalance unfinished" not in told["text"]:
                wrong[point] = ("not told", told["text"])

    assert wrong == {}


@pytest.mark.parametrize("kind", ["dies_at", "fails_at"])
@pytest.mark.parametrize(
    ("script", "run"),
    [
        pytest.param(
            {
                _SETUP: PortfolioWeights({"AAA": 0.05, "BBB": 0.05}),
                _DECISION: PortfolioWeights({"AAA": 0.1, "BBB": 0.1}),
                _NEXT: PortfolioWeights({"AAA": 0.15, "BBB": 0.15}),
            },
            {"polls": [5, 6, 6, 6, 7, 7, 7, 8], "rests": {1}},
            id="a target that took two bars",
        ),
        pytest.param(
            {bar: [_long("BBB", 6.0)] for bar in (_SETUP, _DECISION, _NEXT)},
            {"polls": [5, 6, 7, 7, 7, 8], "late": [5, 5, 7, 7, 7, 8]},
            id="an order that waited for its bar",
        ),
    ],
)
def test_an_order_is_not_taken_for_an_equal_one_planned_on_the_same_bar(kind, script, run) -> None:
    """What was left of the bar before goes out, then the bar's own decision adds as much again."""
    clean = _clean(script, **run)
    assert ("BBB", "entry") in clean.sent_on(_NEXT) and clean.sent_twice()
    wrong: dict[str, object] = {}

    for point, world in _sweep(kind, script, on=_NEXT, **run):
        # Only one the broker never got halts: it may have been sent.
        if bool(world.halts()) != (world.unknown or point.endswith(" place")):
            wrong[point] = ("halted", world.halts())
        elif world.off_the_book():
            wrong[point] = ("off the book", world.sent, world.trader._positions)

    assert wrong == {}


@pytest.mark.parametrize("slow", [False, True], ids=["at once", "in parts"])
def test_a_position_is_as_old_as_in_a_backtest_and_each_bar_is_recorded_once(slow) -> None:
    script = _DECISIONS["reversal"]
    held: dict[int, dict[str, int]] = {}

    class Scripted(Strategy):
        def on_bar(self, ctx: Context):
            bar = ctx.ts.hour + 1
            held[bar] = {
                symbol: position.periods_held for symbol, position in ctx.positions.items()
            }
            return script.get(bar, [])

    data = pd.concat({"AAA": _bars(_NEXT).set_index("ts")}, names=["symbol", "datetime"])
    Backtest(
        data,
        Scripted(),
        initial_balance=100_000.0,
        cost_model=CostModel.zero(),
        instrument_overrides=declare_instruments(data),
        execution=ExecutionPolicy(max_bar_volume_participation_rate=None),
    ).run()

    world = _clean(script, slow=slow)

    assert world.held == {bar: held[bar] for bar in (_SETUP, _DECISION, _NEXT)}
    assert world.audited == dict.fromkeys(
        ((symbol, bar) for symbol in _SYMBOLS for bar in range(1, _NEXT + 1)), 1
    )


@pytest.mark.parametrize("decision", ["nothing", "entry"])
def test_a_decided_bar_is_written_by_the_poll_after_one_that_failed(decision) -> None:
    """Not with the next bar, which can be a day away.

    A restart until then would decide it again, and the audit sink not have it.
    """
    unwritten: dict[int, bool] = {}
    recorded: dict[int, bool] = {}

    def look(world: _World) -> None:
        unwritten[world.poll] = world.trader._checkpoint_failing
        recorded[world.poll] = world.recorded()

    failed = 0
    for point, _ in _sweep("fails_at", _DECISIONS[decision], between={2: look, 3: look}):
        failed += unwritten[2]
        assert recorded[3] and not unwritten[3], point

    assert failed


@pytest.mark.parametrize("batch", [False, True], ids=["bar features", "batch features"])
def test_a_reset_does_not_decide_again_the_bar_whose_fill_halted(batch) -> None:
    world = _World(
        {_DECISION: [_long("AAA", 10.0)]},
        batch=batch,
        risk=RiskPolicy(max_position_weight=0.01),
        fill_price=101.0,
        between={2: lambda world: world.trader.reset_halt()},
    ).run()

    assert world.halts() == ["Post-fill Risk Breach"]
    assert world.calls == [_SETUP, _DECISION, _NEXT]


def test_a_reset_does_not_decide_again_the_bar_whose_target_was_halted_unsent() -> None:
    """A store outage fails the poll that decides, and an operator halts before the next."""
    script = {_DECISION: PortfolioWeights({"AAA": 0.1})}
    points = _clean(script).points

    def halt_and_reset(world: _World) -> None:
        world.trader.halt()
        world.trader.reset_halt()

    for at in [at for at, point in enumerate(points, start=1) if point == (_DECISION, "save")]:
        world = _World(script, fails_at=at, between={2: halt_and_reset}).run()
        assert world.calls == [_SETUP, _DECISION, _NEXT]


@pytest.mark.parametrize(
    ("batch", "calls"),
    [(True, [_SETUP, _DECISION, _NEXT]), (False, [_SETUP, _DECISION])],
    ids=["batch features", "bar features"],
)
def test_a_bar_held_back_by_a_waiting_order_is_recorded(batch, calls) -> None:
    """Its cycle ends before the strategy is asked, so it does not count as decided.

    With batch features the bar is decided once the order fills; with bar
    features it is passed over.
    """
    world = _clean(
        {_DECISION: [_short("BBB", 6.0)]},
        slow=True,
        batch=batch,
        polls=[5, 6, 7, 7, 7, 7],
        late=[5, 5, 7, 7, 7, 7],
    )

    assert world.sent == [(_NEXT, "BBB", "entry", 6.0)]
    assert world.calls == calls
    assert world.recorded(_NEXT)


def test_a_bar_held_back_by_an_unfinished_target_ages_the_positions() -> None:
    world = _clean(
        {
            _SETUP: [_long("AAA", 5.0)],
            _DECISION: PortfolioWeights({"AAA": 0.02, "BBB": 0.02}),
        },
        slow=True,
        polls=[bars for bars in (_SETUP, _DECISION, _NEXT, 8) for _ in range(3)],
    )

    assert world.calls == [_SETUP, _DECISION, 8]
    assert world.held[8]["AAA"] == 2


def test_a_restart_reads_every_bar_the_process_before_it_read() -> None:
    """BBB's bar comes after AAA's next one closed, so that one's own availability hides it."""
    run = {"batch": True, "polls": [5, 6, 7], "late": [5, 5, 6]}
    clean = _clean({}, **run)
    assert clean.read[_NEXT] == {"AAA": 7, "BBB": 6}

    for point, world in _sweep("dies_at", {}, on=_NEXT, **run):
        assert world.read == clean.read, point
