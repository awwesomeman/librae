"""A sim cycle that raises is retried from its last checkpoint, as a restart is.

Whatever fails, and wherever in the cycle, the run ends as one in which
nothing failed: nothing queued is lost, and nothing is filled, charged,
counted or decided twice.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import fields, replace
from datetime import timedelta

import pandas as pd
import pytest
from librae.core.strategy import Context, OrderIntent, Strategy
from librae.live import engine
from librae.live.state import (
    LiveRuntimeState,
    MemoryLiveStateStore,
    StateStoreUnavailableError,
)

from tests.engine.live_factories import (
    _test_cfg,
    _test_execution_identity,
    capture_alerts,
    make_live_runner,
)
from tests.engine.test_bar_grid_alignment import (
    _EXECUTION,
    _entries,
    _mixed_data,
    _Recorder,
    _run,
    _Runtime,
    _utc,
)
from tests.engine.test_financing_cash_flows import _RISING, _hour, _LateFunding, _Targets
from tests.engine.test_live_runner import _mock_order_adapter

_SYMBOLS = ("PERP", "ALT")
# Set for the hour whose bar is decided; filled on the next.
_OPEN, _FLIP, _CLOSE = 1, 2, 4
_BARS = 6


class _Crash(BaseException):
    """The process dies: nothing in it handles this."""


class _Refused(Exception):
    """A sink's error, which is not an outage."""


class _Store(MemoryLiveStateStore):
    """Fails its ``fail_at``-th save, or lets the process die after its ``crash_after``-th.

    It fails every save while ``down``.
    """

    def __init__(self, *, fail_at: int | None = None, crash_after: int | None = None) -> None:
        super().__init__()
        self.saves = 0
        self.down = False
        self._fail_at, self._crash_after = fail_at, crash_after

    def save(self, state, orders=()) -> None:
        self.saves += 1
        if self.down or self.saves == self._fail_at:
            raise StateStoreUnavailableError("timeout")
        super().save(state, orders)
        if self.saves == self._crash_after:
            raise _Crash


class _Watched(_Targets):
    """``_Targets``, each decision grouped when asked, noting what it saw at each bar."""

    def __init__(self, targets, seen: dict, grouped: bool) -> None:
        super().__init__(targets)
        self._seen, self._grouped = seen, grouped

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        held = {symbol: position.periods_held for symbol, position in ctx.positions.items()}
        self._seen[ctx.ts] = (ctx.period_index, held)
        intents = super().on_bar(ctx)
        return (
            [replace(intent, group_id="pair") for intent in intents] if self._grouped else intents
        )


class _Pair(_LateFunding):
    """Two perpetuals held against each other: opened, then flipped or, grouped,
    closed, with a funding settlement on the way."""

    def __init__(self, *, grouped: bool, store=None, fail_event=None, fail_payment=None) -> None:
        steps = {_OPEN: 2.0, _CLOSE: 0.0} if grouped else {_OPEN: 2.0, _FLIP: -1.0, _CLOSE: 0.0}
        super().__init__(
            "H1",
            {
                symbol: {_hour(hour): sign * size for hour, size in steps.items()}
                for symbol, sign in zip(_SYMBOLS, (1, -1), strict=True)
            },
        )
        for symbol in _SYMBOLS:
            self.add(
                symbol,
                bars=_BARS,
                settlements={"2026-01-01T02:30Z": 0.01, "2026-01-01T04:30Z": 0.02},
                prices=_RISING[:_BARS],
            )
        self.grouped = grouped
        self.store = store or _Store()
        self.seen: dict = {}
        self.calls: Counter = Counter()
        self._fails = {"event": fail_event, "payment": fail_payment}
        self.now["now"] = _hour(0).to_pydatetime()
        self.start()

    def strategy(self) -> Strategy:
        return _Watched(self.targets, self.seen, self.grouped)

    def start(self) -> None:
        super().start()
        self.runner._on_position_event = self._record_event

    def _call(self, sink: str) -> None:
        self.calls[sink] += 1
        if self.calls[sink] == self._fails[sink]:
            raise _Refused(sink)

    def _record_event(self, event, sequence: int) -> None:
        self._call("event")
        self.events[sequence] = event

    def append(self, payment) -> None:
        self._call("payment")
        super().append(payment)

    def finish(self, polls) -> _Pair:
        """Poll at each of ``polls``, again when one fails and after a restart when it crashes."""
        self.failures = 0
        for at in polls:
            for _ in range(2):
                try:
                    self.poll(at)
                    break
                except (StateStoreUnavailableError, _Refused):
                    self.failures += 1
                except _Crash:
                    self.failures += 1
                    self.start()
        return self

    def outcome(self) -> dict:
        runner = self.runner
        return {
            "cash": pytest.approx(runner._cash),
            "positions": {symbol: held.quantity for symbol, held in runner._positions.items()},
            "events": [
                (event.symbol, event.event_type, event.ts, event.fill_quantity)
                for _, event in sorted(self.events.items())
            ],
            "payments": {key: item.quantity for key, item in self.payments.items()},
            "seen": self.seen,
            "periods": runner._period_index,
            "pending": runner._pending_decision,
        }


_EVERY_BAR = [_hour(hour) for hour in range(1, _BARS + 1)]
# One poll reads the bars of four hours, each its own event.
_CAUGHT_UP = [_hour(1), _hour(5), _hour(6)]


class _Noting(_Store):
    """Notes how far the fills each save holds had been offered, and any it holds as undelivered."""

    def __init__(self) -> None:
        super().__init__()
        self.offered: list[int] = []
        self.noted: list[tuple[int, int, list]] = []

    def save(self, state, orders=()) -> None:
        undelivered = state.to_dict().get("pending_position_events", [])
        self.noted.append((state.event_sequence, len(self.offered), undelivered))
        super().save(state, orders)


@pytest.mark.parametrize("refuses", [False, True])
def test_a_sim_offers_its_fills_before_the_checkpoint_and_keeps_none_there(refuses) -> None:
    """Whether or not a sink that takes an event twice has accepted them."""
    store = _Noting()
    sim = _Pair(grouped=False, store=store)

    def offer(_event, sequence: int) -> None:
        store.offered.append(sequence)
        if refuses:
            raise _Refused

    sim.runner._on_position_event = offer
    sim.runner._durable_position_event_delivery = True
    sim.finish(_EVERY_BAR)

    assert sim.failures == 0
    fills = sim.runner._event_sequence
    assert fills > 2
    if not refuses:
        assert store.offered == list(range(1, fills + 1))
        assert all(offered == held for held, offered, _ in store.noted)
    assert store.noted[-1][0] == fills
    assert all(undelivered == [] for *_, undelivered in store.noted)


@pytest.mark.parametrize(
    ("grouped", "polls"),
    [
        pytest.param(False, _CAUGHT_UP, id="single legs, catching up"),
        pytest.param(True, _EVERY_BAR, id="a group, each bar"),
    ],
)
@pytest.mark.parametrize("failing", ["save", "crash", "event", "payment"])
def test_a_run_ends_the_same_wherever_one_cycle_fails(failing, grouped, polls) -> None:
    """Each run fails once: at one of its saves, right after one, or in one sink call."""
    clean = _Pair(grouped=grouped).finish(polls)
    assert clean.failures == 0
    clean.assert_books_match(clean.backtest(until=_hour(_BARS)))
    first, count = {
        # The first save is the constructor's.
        "save": (2, clean.store.saves),
        "crash": (2, clean.store.saves),
        "event": (1, clean.calls["event"]),
        "payment": (1, clean.calls["payment"]),
    }[failing]
    for at in range(first, count + 1):
        failed = _Pair(
            grouped=grouped,
            store=_Store(**{{"save": "fail_at", "crash": "crash_after"}[failing]: at})
            if failing in ("save", "crash")
            else None,
            fail_event=at if failing == "event" else None,
            fail_payment=at if failing == "payment" else None,
        ).finish(polls)

        assert failed.failures == 1, at
        assert failed.outcome() == clean.outcome(), at


def test_an_unwritten_checkpoint_is_tried_again_before_any_new_bar(monkeypatch) -> None:
    """The store goes down as the 02:00 bar is decided, and stays down past the
    next bar. Every poll tries it, which alerts, and the 03:00 bar waits, its
    marks not taken either; nothing is lost once the store is back."""
    clean = _Pair(grouped=True).finish(_EVERY_BAR)
    sim = _Pair(grouped=True)
    for hour in (1, 2):
        sim.poll(_hour(hour))
    alerts = capture_alerts(sim.runner)
    decide = sim.runner._strategy.on_bar

    def store_goes_down(ctx: Context) -> list[OrderIntent]:
        sim.store.down = True
        return decide(ctx)

    with monkeypatch.context() as patched:
        patched.setattr(sim.runner._strategy, "on_bar", store_goes_down)
        sim.now["now"] = _hour(3).to_pydatetime()
        sim.runner.run(max_iterations=sim.runner.CONSECUTIVE_ERROR_THRESHOLD)
    assert "poll_failing" in [alert["kind"] for alert in alerts]
    marks = dict(sim.runner._last_prices)
    with pytest.raises(StateStoreUnavailableError):
        sim.poll(_hour(4))
    assert sim.runner._last_bar_ts["PERP"] == _hour(2)
    assert sim.runner._last_prices == marks

    sim.store.down = False
    assert sim.finish(_EVERY_BAR[3:]).failures == 0
    assert sim.outcome() == clean.outcome()


def test_a_step_that_never_completes_records_none_of_its_fills(monkeypatch) -> None:
    """The 02:00 bar opens both positions and pays their funding, then fails on
    every retry. No later call would replace what a sink was given, so it must
    have been given nothing."""
    sim = _Pair(grouped=False)
    for hour in (1, 2):
        sim.poll(_hour(hour))

    def no_rate(*_args, **_kwargs):
        raise ValueError("borrow rate unusable")

    # Read after the step's fills and its funding.
    monkeypatch.setattr(engine, "calculate_borrow_cash_flows", no_rate)
    sim.now["now"] = _hour(3).to_pydatetime() + timedelta(seconds=5)
    sim.runner.run(max_iterations=sim.runner.CONSECUTIVE_ERROR_THRESHOLD)

    assert sim.runner._halted
    assert (sim.events, sim.payments, sim.runner._positions) == ({}, {}, {})
    assert sim.runner._cash == 100_000.0


_BEFORE_PUBLISHING, _IN_THE_SINK, _IN_THE_DECISION = (
    "before it is published",
    "in the payment's sink",
    "in the decision after it",
)


@pytest.mark.parametrize("read_again", [True, False], ids=["read again", "unread on the retry"])
@pytest.mark.parametrize("retried_by", ["the process", "a restart"])
@pytest.mark.parametrize("fails", [_BEFORE_PUBLISHING, _IN_THE_SINK, _IN_THE_DECISION])
def test_a_late_funding_payment_survives_the_cycle_that_makes_it(
    fails, retried_by, read_again, monkeypatch
) -> None:
    """The 02:30 settlement is read on the 03:00 bar, which reverses the
    position, and that cycle fails. It is charged once, on the long it settled
    on, whether or not the venue still answers when the bar is tried again."""
    sim = _LateFunding("H1", {"PERP": {_hour(0): 2.0, _hour(2): -1.0, _hour(5): 0.0}})
    sim.add("PERP", bars=8, settlements={"2026-01-01T02:30Z": 0.01}, prices=_RISING[:8])
    expected = sim.backtest(until=_hour(8))
    sim.start()
    for hour in (1, 2):
        sim.poll(_hour(hour))
    sim.poll(_hour(3), funding_down=("PERP",))

    def refuse(*_args, **_kwargs):
        raise _Refused(fails)

    target, name = {
        _BEFORE_PUBLISHING: (sim.runner, "_publish_action_results"),
        _IN_THE_SINK: (sim.runner, "_on_financing_cash_flow"),
        _IN_THE_DECISION: (sim.runner._strategy, "on_bar"),
    }[fails]
    with monkeypatch.context() as patched:
        patched.setattr(target, name, refuse)
        with pytest.raises(_Refused):
            sim.poll(_hour(4))
    if retried_by == "a restart":
        sim.start()
    sim.poll(_hour(4), funding_down=() if read_again else ("PERP",))
    for hour in range(5, 9):
        sim.poll(_hour(hour))

    [payment] = sim.payments.values()
    # The 02:00 bar closed at 117; multiplier 10.
    assert (payment.side, payment.cash_flow) == ("long", pytest.approx(-0.01 * 2 * 117 * 10))
    sim.assert_books_match(expected)


@pytest.mark.parametrize("retried_by", ["the process", "a restart", "a process without a store"])
@pytest.mark.parametrize("polls", [[4], [2, 3, 4]], ids=["catching up", "each bar"])
def test_a_queued_group_waits_for_the_bar_of_its_late_leg(polls, retried_by) -> None:
    """The group fills on the 02:00 bar, which ALT's feed serves late."""
    sim = _Pair(grouped=True)
    if retried_by == "a process without a store":
        sim.store = None
        sim.start()
    sim.poll(_hour(1))
    late = sim.venues["ALT"]
    late.withheld_from = _hour(2)
    hold = sim.runner.COHORT_HOLD
    for hour in polls:
        if hour < 3:
            sim.poll(_hour(hour))
            continue
        with pytest.raises(ValueError, match="lost pricing"):
            sim.poll(_hour(hour) + hold)
        assert [intent.symbol for intent in sim.runner._pending_decision] == list(_SYMBOLS)
        assert sim.runner._last_bar_ts["PERP"] == _hour(1)
        if sim.store is not None:
            [stored] = sim.store._states.values()
            assert sim.runner._snapshot_state().to_dict() == stored.to_dict()
    assert sim.events == {}
    late.withheld_from = None
    if retried_by == "a restart":
        sim.start()
    for hour in range(4, _BARS + 1):
        sim.poll(_hour(hour) + 2 * hold)

    sim.assert_books_match(sim.backtest(until=_hour(_BARS)))


def test_a_queued_group_whose_leg_has_no_bar_halts_the_run() -> None:
    """ALT has no 02:00 bar at all, which fails a backtest too. The sim tries as
    often as any error is tried, then halts naming the group; it goes on
    halted, without it."""
    sim = _Pair(grouped=True)
    sim.venues["ALT"]._missing = [2]
    sim.poll(_hour(1))
    sim.poll(_hour(2))
    alerts = capture_alerts(sim.runner)
    sim.now["now"] = _hour(4).to_pydatetime() + sim.runner.COHORT_HOLD
    sim.runner.run(max_iterations=sim.runner.CONSECUTIVE_ERROR_THRESHOLD)

    assert sim.runner._halted
    [halted] = [alert for alert in alerts if alert["kind"] == "halted"]
    assert "Persistent Poll Error" in halted["text"]
    assert "group 'pair' lost pricing for ['ALT']" in halted["text"]
    sim.poll(_hour(5))
    assert sim.runner._last_bar_ts == dict.fromkeys(_SYMBOLS, _hour(4))
    assert (sim.events, sim.runner._positions, sim.runner._pending_decision) == ({}, {}, [])
    with pytest.raises(ValueError, match="group 'pair' lost pricing for \\['ALT'\\]"):
        sim.backtest(until=_hour(5))


def test_a_later_start_that_fails_leaves_the_earlier_ones_of_its_event_filled(monkeypatch) -> None:
    """A's Jan 6, 7 and 8 bars become available together, so one event fills
    them in turn, B's of Jan 7 between. Filling the last fails once, after both opened."""
    data = _mixed_data(["2026-01-06", "2026-01-09", "2026-01-08", "2026-01-09", "2026-01-10"])
    when = lambda ctx: ctx.ts == _utc("2026-01-06 21:00")  # noqa: E731
    result = _run(_Recorder(buy=("A", "B"), when=when), data, execution=_EXECUTION)
    strategy = _Recorder(buy=("A", "B"), when=when)
    sim = _Runtime(strategy, data, [_utc("2026-01-06 00:01")])
    execute = engine.execute_pending_decision_and_stops
    failures, executed = [_utc("2026-01-08")], []

    def fails_once(ts, *args, **kwargs):
        if failures and ts == failures[0]:
            failures.pop()
            raise RuntimeError("no fill")
        executed.append(ts)
        return execute(ts, *args, **kwargs)

    monkeypatch.setattr(engine, "execute_pending_decision_and_stops", fails_once)
    with pytest.raises(RuntimeError, match="no fill"):
        sim.poll(_utc("2026-01-09 00:01"))
    assert sim.entries() == _entries(result)
    assert sim.trader._last_execution_bar_ts["A"] == _utc("2026-01-07")
    for now in (_utc("2026-01-09 00:02"), _utc("2026-01-10 00:01")):
        sim.poll(now)

    assert Counter((event.symbol, event.event_type) for event in sim.position_events) == {
        ("A", "open"): 1,
        ("B", "open"): 1,
    }
    assert sim.entries() == _entries(result)
    assert len(executed) == len(set(executed)), "a start was filled twice"
    assert sim.trader._cash == pytest.approx(100_000.0 - 200.0)


def test_every_checkpoint_field_comes_back_from_the_last_checkpoint() -> None:
    """Each field is given a value the run does not have, so one that
    ``_snapshot_state`` or ``_load_state`` leaves out, now or when it is added,
    does not come back."""
    runner = _Pair(grouped=False).runner
    # Without one, a snapshot that left it out would show the same default.
    runner._runtime_revision = "image-1"
    own = runner._snapshot_state()
    # What the process is, rather than what a cycle changes.
    identity = {
        "state_key",
        "run_id",
        "config_hash",
        "mode",
        "account_id",
        "execution_identity",
        "runtime_revision",
    }
    values = {
        # Those whose contents are read or checked on the way.
        "pending_decision": [OrderIntent(symbol="PERP", action="close")],
        "funding_bars": {symbol: {_hour(1): None} for symbol in _SYMBOLS},
        "prev_equity_base": 0.5,
        "pending_position_events": [],  # a sim keeps none there
    }
    for number, field in enumerate(fields(LiveRuntimeState), start=1):
        had = getattr(own, field.name)
        if field.name in identity or field.name in values:
            continue
        if isinstance(had, bool):
            values[field.name] = not had
        elif isinstance(had, int | float):
            values[field.name] = had + number
        elif isinstance(had, dict):
            values[field.name] = {field.name: number}
        elif isinstance(had, list):
            values[field.name] = [field.name]
        else:
            values[field.name] = _hour(number).to_pydatetime()

    runner._load_state(replace(own, **values))

    back = runner._snapshot_state()
    assert {name: getattr(back, name) for name in values} == values
    assert {name: getattr(back, name) for name in identity} == {
        "state_key": runner._state_key,
        "run_id": runner._run_id,
        "config_hash": runner._config.config_hash,
        "mode": "sim",
        "account_id": runner._account_id,
        "execution_identity": None,  # a sim has none; live's is below
        "runtime_revision": "image-1",
    }


def test_a_live_checkpoint_names_its_broker_account_and_revision() -> None:
    runner = make_live_runner(
        config=_test_cfg(mode="live"),
        order_adapter=_mock_order_adapter(),
        runtime_revision="image-1",
    )

    written = runner._state_store.load(runner._state_key)

    assert written.execution_identity == _test_execution_identity()
    assert written.runtime_revision == "image-1"


class _LimitOnA(Strategy):
    """Bids for A below the market once B's Jan 7 bar closes, with a stop just under."""

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        if ctx.ts != _utc("2026-01-07 21:00"):
            return []
        return [
            OrderIntent(symbol="A", action="long", quantity=1.0, limit_price=99.5, stop_price=99.2)
        ]


def test_a_late_bar_does_not_take_another_symbol_back_to_bars_it_has_filled() -> None:
    """A's Jan 6, 7 and 8 bars fill as one event, whose decision then fails.
    Tried again it also has C's Jan 7 bar, late, and the checkpoint after that
    bar fails too. A stays past Jan 8, on which its limit filled inside the
    bar: the stop it touches may have come first, so it is not checked there."""
    published = ["2026-01-06", "2026-01-09", "2026-01-08", "2026-01-09", "2026-01-10"]
    data = _mixed_data(published)
    data.loc[("A", _utc("2026-01-08")), "close"] = 142.0
    late = data.xs("A", level="symbol", drop_level=False).rename(index={"A": "C"})
    failures = [_utc("2026-01-08")]

    def features(frame):
        if failures and frame.index[-1] == failures[0]:
            failures.pop()
            raise RuntimeError("feature source down")
        return frame

    store, saved = _Store(), []
    save = store.save

    def noting(state, orders=()) -> None:
        saved.append(state)
        save(state, orders)

    store.save = noting
    sim = _Runtime(
        _LimitOnA(),
        pd.concat([data, late]),
        [_utc("2026-01-06 00:01")],
        feature_fn=features,
        state_store=store,
    )
    sim.withheld["C"] = _utc("2026-01-07")
    with pytest.raises(RuntimeError, match="feature source down"):
        sim.poll(_utc("2026-01-09 00:01"))
    assert sim.entries() == {"A": _utc("2026-01-08")}

    sim.withheld["C"] = _utc("2026-01-08")
    store._fail_at = store.saves + 1
    with pytest.raises(StateStoreUnavailableError):
        sim.poll(_utc("2026-01-09 00:02"))
    sim.poll(_utc("2026-01-09 00:03"))
    assert sim.trader._last_bar_ts == {
        "A": _utc("2026-01-08"),
        "B": _utc("2026-01-08 14:30"),
        "C": _utc("2026-01-07"),
    }
    assert sim.exits() == {}
    for symbol in ("A", "B", "C"):
        starts = [state.last_execution_bar_ts.get(symbol, _utc("2026-01-01")) for state in saved]
        assert starts == sorted(starts), symbol
    # Its mark and the volume it took from the bar stay the later bar's too.
    assert {
        (state.last_prices["A"], state.execution_bar_filled_quantities["A"])
        for state in saved
        if state.last_execution_bar_ts.get("A") == _utc("2026-01-08")
    } == {(142.0, 1.0)}


def test_a_failed_cycle_keeps_the_halt_it_made(monkeypatch) -> None:
    """A halt is checkpointed as it happens, so an error after it does not lift it."""
    sim = _Pair(grouped=False)
    for hour in (1, 2, 3):
        sim.poll(_hour(hour))

    def halts_then_fails(*_args, **_kwargs):
        sim.runner._halt_live(title="Test Halt", message="halted mid-cycle")
        raise RuntimeError("after the halt")

    with monkeypatch.context() as patched:
        patched.setattr(sim.runner, "_check_margin", halts_then_fails)
        with pytest.raises(RuntimeError, match="after the halt"):
            sim.poll(_hour(4))
    assert sim.runner._halted
    sim.poll(_hour(4))
    assert sim.runner._halted
