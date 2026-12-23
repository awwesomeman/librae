"""A sim deployed on another image goes on with the account the old one left.

The new image is a new run, so each run's rows stay its own; read together
they are the account of one run that was never replaced.
"""

from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timedelta

import pandas as pd
import pytest
from librae.core.executor import REASON_DRAWDOWN_BREACH, RuntimeEvent
from librae.core.metrics import closed_trades
from librae.core.run_config import AccountConfig, ExecutionPolicy, RiskPolicy
from librae.core.strategy import Context, OrderIntent, Strategy
from librae.live.alerts import Alerts
from librae.live.engine import LiveTrader
from librae.live.state import LiveRuntimeState, MemoryLiveStateStore

from tests.conftest import make_test_cfg
from tests.engine.live_factories import capture_alerts
from tests.engine.test_financing_cash_flows import (
    _MARGIN,
    _RISING,
    _cost_model,
    _hour,
    _PerpetualVenue,
    _Targets,
)

_BARS = 8
_SETTLEMENTS = {"2026-01-01T02:30Z": 0.01, "2026-01-01T04:30Z": 0.02}


class _JsonStore(MemoryLiveStateStore):
    """Keeps each checkpoint as the document the database holds."""

    def load(self, state_key: str) -> LiveRuntimeState | None:
        state = super().load(state_key)
        return (
            LiveRuntimeState.from_dict(json.loads(json.dumps(state.to_dict()))) if state else None
        )


class _Database:
    """What the runs of one account wrote, one row per key as the tables keep them."""

    def __init__(self) -> None:
        self.runs: list[str] = []
        self.equity: dict[tuple[str, datetime], tuple[float, float]] = {}
        self.fills: dict[tuple[str, int], object] = {}
        self.payments: dict[tuple[str, str, str, datetime], object] = {}
        self.runtime_events: list[tuple[str, RuntimeEvent]] = []
        # Raised in place of recording a runtime event, while set.
        self.refuses: Exception | None = None

    def on_run_registered(self, run_id: str) -> None:
        if run_id not in self.runs:
            self.runs.append(run_id)

    def on_bar(self, run_id, ts, _account, _currency, equity, drawdown, *_rest) -> None:
        self.equity[run_id, ts] = (equity, drawdown)

    def on_position_event(self, event, sequence: int) -> None:
        self.fills[self.runs[-1], sequence] = event

    def on_financing_cash_flow(self, payment) -> None:
        self.payments[self.runs[-1], payment.symbol, payment.kind, payment.ts] = payment

    def on_runtime_event(self, event: RuntimeEvent) -> None:
        if self.refuses is not None:
            raise self.refuses
        self.runtime_events.append((self.runs[-1], event))

    def link(self, run_id: str) -> tuple[str, int] | None:
        """The run ``run_id`` continues and the last fill it took over."""
        for run, event in self.runtime_events:
            if run == run_id and "continued_from" in event.detail:
                return event.detail["continued_from"], event.detail["event_sequence"]
        return None

    def curve_of(self, run_id: str) -> dict[datetime, tuple[float, float]]:
        return {ts: point for (run, ts), point in sorted(self.equity.items()) if run == run_id}

    def fills_of(self, run_id: str) -> dict[int, object]:
        return {
            sequence: fill for (run, sequence), fill in sorted(self.fills.items()) if run == run_id
        }

    def account(self) -> dict[str, object]:
        """The runs' rows as one account's: each run's up to where the next took over."""
        curve: dict[datetime, tuple[float, float]] = {}
        fills: dict[int, object] = {}
        payments: dict[tuple[str, str, datetime], object] = {}
        for run in self.runs:
            points = self.curve_of(run)
            if (link := self.link(run)) is not None:
                fills = {number: fill for number, fill in fills.items() if number <= link[1]}
                curve = {ts: point for ts, point in curve.items() if ts < min(points)}
            curve |= points
            fills |= self.fills_of(run)
            payments |= {key[1:]: paid for key, paid in self.payments.items() if key[0] == run}
        events = [asdict(fills[number]) for number in sorted(fills)]
        flows = [asdict(payments[key]) for key in sorted(payments)]
        trades = closed_trades(pd.DataFrame(events), pd.DataFrame(flows))
        return {
            "curve": curve,
            "events": events,
            "payments": flows,
            "trades": trades.to_dict("records"),
        }


class _Sim:
    """One account's sim over two perpetuals, on whichever image was deployed last."""

    def __init__(
        self,
        strategy=None,
        *,
        prices=_RISING[:_BARS],
        risk: RiskPolicy | None = None,
        initial_cash: float = 100_000.0,
    ) -> None:
        self.now = _hour(0).to_pydatetime()
        self.db = _Database()
        self.store = _JsonStore()
        self.strategy = strategy or (lambda: _Targets(_pair_targets()))
        self.risk = risk or RiskPolicy()
        self.initial_cash = initial_cash
        self.venues = {
            symbol: _PerpetualVenue(
                lambda: self.now,
                timeframe="H1",
                bars=_BARS,
                settlements=_SETTLEMENTS,
                prices=prices,
            )
            for symbol in ("PERP", "ALT")
        }
        self.deploy("image-1")

    def deploy(self, image: str | None = None) -> None:
        """Start a process on ``image``, the running one unless given, over the same store."""
        self.image = image or self.image
        config = make_test_cfg(
            symbols=list(self.venues),
            account=AccountConfig(currency="USDT", initial_cash=self.initial_cash),
            execution=ExecutionPolicy(max_bar_volume_participation_rate=None, warmup_periods=1),
            risk=self.risk,
            instrument_overrides={
                symbol: {
                    "instrument_type": "contract_perpetual",
                    "currency": "USDT",
                    "calendar_id": "24/7",
                    "margin": _MARGIN,
                }
                for symbol in self.venues
            },
        )
        alerts = Alerts()
        self.alerts = capture_alerts(alerts)
        self.runner = LiveTrader(
            self.strategy(),
            lambda frame: frame,
            config=config,
            adapter=self.venues,
            cost_model=_cost_model(),
            state_store=self.store,
            clock=lambda: self.now,
            alerts=alerts,
            runtime_revision=self.image,
            on_run_registered=self.db.on_run_registered,
            on_bar=self.db.on_bar,
            on_position_event=self.db.on_position_event,
            on_financing_cash_flow=self.db.on_financing_cash_flow,
            on_runtime_event=self.db.on_runtime_event,
        )
        self.runner._sleep = lambda _seconds: None

    def replace_image(self) -> None:
        self.deploy(f"image-{len(self.db.runs) + 1}")

    def poll(self, hour: int, *, funding_down=(), alt_from: int | None = None) -> None:
        """Poll once ``hour``'s bar start is past; ALT serves no bar from ``alt_from`` on."""
        self.at(hour, funding_down=funding_down, alt_from=alt_from)
        self.runner._poll_cycle()

    def at(self, hour: int, *, funding_down=(), alt_from: int | None = None) -> None:
        for symbol, venue in self.venues.items():
            venue.funding_down = symbol in funding_down
        self.venues["ALT"].withheld_from = None if alt_from is None else _hour(alt_from)
        self.now = _hour(hour).to_pydatetime() + LiveTrader.COHORT_HOLD + timedelta(seconds=5)

    def outcome(self) -> dict[str, object]:
        runner = self.runner
        return {
            **self.db.account(),
            "cash": runner._cash,
            "positions": {symbol: asdict(held) for symbol, held in runner._positions.items()},
            "pending": runner._pending_decision,
            "halted": runner._halted,
            "peak": runner._equity_peak,
            "periods": runner._period_index,
        }


def _pair_targets() -> dict[str, dict[pd.Timestamp, float]]:
    """PERP held against ALT from the 02:00 bar: added to, reduced, reversed, then closed."""
    steps = {_hour(1): 3.0, _hour(2): 4.0, _hour(3): 3.0, _hour(4): -2.0, _hour(6): 0.0}
    return {
        symbol: {at: sign * size for at, size in steps.items()}
        for symbol, sign in (("PERP", 1), ("ALT", -1))
    }


class _Hedge(_Targets):
    """``_pair_targets`` as one order group."""

    def __init__(self) -> None:
        steps = {_hour(1): 2.0, _hour(4): 0.0}
        super().__init__({"PERP": steps, "ALT": {at: -size for at, size in steps.items()}})

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        return [replace(intent, group_id="hedge") for intent in super().on_bar(ctx)]


class _LongWithStop(Strategy):
    """Buys PERP on the 02:00 bar with a stop at 95."""

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        if ctx.ts != _hour(1):
            return []
        return [OrderIntent(symbol="PERP", action="long", quantity=2.0, stop_price=95.0)]


class _LongUntilStopped(Strategy):
    """Holds PERP long, sized so that a tenth off its price breaches a 1% drawdown."""

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        return [] if ctx.positions else [OrderIntent(symbol="PERP", action="long", quantity=20.0)]


# The 03:00 bar trades down to 90 and every later one opens at 100 again.
_DIP = [(100.0, 100.0)] * 3 + [(100.0, 90.0)] + [(100.0, 100.0)] * (_BARS - 4)
_EVERY_HOUR = [(hour, {}) for hour in range(1, _BARS + 1)]

_SCENARIOS = {
    "a position added to, reduced and reversed": ({}, _EVERY_HOUR),
    "bars missed while down": ({}, [(1, {}), (2, {}), (6, {}), (7, {}), (8, {})]),
    "a grouped decision queued": ({"strategy": _Hedge}, _EVERY_HOUR),
    "a stop touched on a missed bar": (
        {"strategy": _LongWithStop, "prices": _DIP},
        [(1, {}), (2, {}), (3, {}), (7, {}), (8, {})],
    ),
    "a drawdown exit queued": (
        {
            "strategy": _LongUntilStopped,
            "prices": _DIP,
            "risk": RiskPolicy(max_drawdown_rate=0.01),
        },
        _EVERY_HOUR,
    ),
    "a funding settlement read late": (
        {},
        [
            (hour, {"funding_down": ("PERP", "ALT")} if hour in (3, 4, 5) else {})
            for hour in range(1, _BARS + 1)
        ],
    ),
    "a second symbol served late": (
        {
            # Neither decides on the bars ALT serves late: it would decide them twice.
            "strategy": lambda: _Targets(
                {
                    "PERP": {_hour(1): 4.0, _hour(5): -2.0, _hour(6): 0.0},
                    "ALT": {_hour(1): -4.0, _hour(5): 0.0},
                }
            )
        },
        [(hour, {"alt_from": 2} if hour in (3, 4) else {}) for hour in range(1, _BARS + 1)],
    ),
}


def _play(polls, *, replaced_after=(), **options) -> _Sim:
    sim = _Sim(**options)
    for number, (hour, feed) in enumerate(polls):
        sim.poll(hour, **feed)
        if number in replaced_after:
            sim.replace_image()
    return sim


@pytest.mark.parametrize("scenario", _SCENARIOS)
def test_the_account_is_the_same_whenever_the_image_is_replaced(scenario) -> None:
    options, polls = _SCENARIOS[scenario]
    unbroken = _play(polls, **options)
    assert len(unbroken.db.runs) == 1

    cuts = range(len(polls))
    for replaced_after in [*((cut,) for cut in cuts), cuts]:
        replaced = _play(polls, replaced_after=replaced_after, **options)

        assert len(replaced.db.runs) == len(replaced_after) + 1
        assert replaced.outcome() == unbroken.outcome(), replaced_after


def test_the_scenarios_do_what_they_are_named_for() -> None:
    accounts = {
        name: _play(polls, **options).outcome() for name, (options, polls) in _SCENARIOS.items()
    }

    moves = {event["event_type"] for event in accounts[next(iter(_SCENARIOS))]["events"]}
    assert moves == {"open", "add", "reduce", "close"}
    [_, stop] = accounts["a stop touched on a missed bar"]["events"]
    assert (stop["event_type"], stop["ts"], stop["price"]) == ("close", _hour(3), 95.0)
    drawdown = accounts["a drawdown exit queued"]
    assert drawdown["halted"]
    assert (drawdown["events"][-1]["reason"], drawdown["events"][-1]["ts"]) == (
        REASON_DRAWDOWN_BREACH,
        _hour(4),
    )
    late = accounts["a funding settlement read late"]
    assert late["payments"] == accounts[next(iter(_SCENARIOS))]["payments"] != []


def test_a_run_that_continues_another_opens_at_the_equity_it_took_over() -> None:
    sim = _play(_EVERY_HOUR[:3])
    [first] = sim.db.runs
    sim.replace_image()

    second = sim.db.runs[1]
    assert sim.db.link(second) == (first, 2)
    last = max(sim.db.curve_of(first))
    assert sim.db.curve_of(second) == {last: sim.db.curve_of(first)[last]}
    assert sim.db.fills_of(second) == {}
    [stored] = sim.store._states.values()
    assert (stored.run_id, stored.runtime_revision) == (second, "image-2")

    # A restart on the same image is the same run, and continues nothing.
    sim.deploy()
    assert sim.runner.run_id == second
    assert "continued_from" not in sim.db.runtime_events[-1][1].detail


@pytest.mark.parametrize("lost", [3, 5, 6])
def test_fills_written_after_the_last_checkpoint_are_made_again_by_the_next_run(lost) -> None:
    """The process dies with a bar's fills and funding written but its
    checkpoint not: the next image starts from the one before."""
    unbroken = _play(_EVERY_HOUR)
    sim = _play(_EVERY_HOUR[: lost - 1])
    checkpointed = deepcopy(sim.store)
    sim.poll(lost)
    sim.store = checkpointed
    sim.replace_image()
    for hour in range(lost, _BARS + 1):
        sim.poll(hour)

    first, second = sim.db.runs
    _, taken_over = sim.db.link(second)
    assert max(sim.db.fills_of(first)) > taken_over
    assert min(sim.db.fills_of(second)) == taken_over + 1
    assert sim.outcome() == unbroken.outcome()


def test_a_start_that_cannot_record_the_link_leaves_the_account_to_the_next_one() -> None:
    unbroken = _play(_EVERY_HOUR)
    sim = _play(_EVERY_HOUR[:3])
    [first] = sim.db.runs
    before = deepcopy(sim.store._states)

    sim.db.refuses = RuntimeError("database down")
    with pytest.raises(RuntimeError, match="database down"):
        sim.replace_image()
    assert sim.store._states == before

    sim.db.refuses = None
    # Registered before it failed, with nothing else to its name.
    del sim.db.runs[1]
    sim.replace_image()
    assert sim.db.link(sim.runner.run_id)[0] == first
    for hour in range(4, _BARS + 1):
        sim.poll(hour)
    assert sim.outcome() == unbroken.outcome()


class _FailsOnTheFourthBar(_Targets):
    def __init__(self) -> None:
        super().__init__(_pair_targets())

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        if ctx.ts == _hour(3):
            raise ValueError("strategy bug")
        return super().on_bar(ctx)


@pytest.mark.parametrize("failed_polls", [1, 2])
def test_a_fixed_image_decides_the_bar_the_old_one_failed_on(failed_polls) -> None:
    """The failed bar's fills and equity are written, its checkpoint is not."""
    unbroken = _play(_EVERY_HOUR)
    sim = _play(_EVERY_HOUR[:3], strategy=_FailsOnTheFourthBar)
    for _ in range(failed_polls):
        with pytest.raises(ValueError, match="strategy bug"):
            sim.poll(4)
    first = sim.runner.run_id
    sim.strategy = lambda: _Targets(_pair_targets())
    sim.replace_image()

    assert max(sim.db.curve_of(first)) > min(sim.db.curve_of(sim.runner.run_id))
    for hour in range(4, _BARS + 1):
        sim.poll(hour)
    assert sim.outcome() == unbroken.outcome()


def test_a_halt_outlives_the_image_and_says_whose_it_is() -> None:
    """The bug that halted the run may be fixed, but the halt is the account's."""
    sim = _play(_EVERY_HOUR[:3], strategy=_FailsOnTheFourthBar)
    sim.at(4)
    sim.runner.run(max_iterations=LiveTrader.CONSECUTIVE_ERROR_THRESHOLD)
    assert sim.runner._halted
    first, held = sim.runner.run_id, asdict(sim.runner._positions["PERP"])
    sim.strategy = lambda: _Targets(_pair_targets())
    sim.replace_image()

    second = sim.runner.run_id
    assert sim.runner._halted
    [halted] = [alert for alert in sim.alerts if alert["kind"] == "halted"]
    assert halted["message"] == (
        f"Halt Carried Over: run {second} continues run {first}, which was halted before this "
        "start (ALT -4, PERP +4 kept); nothing trades until the halt is reset"
    )
    [recovered, recorded] = [event for run, event in sim.db.runtime_events if run == second]
    assert recovered.detail["halted"]
    assert (recorded.event_type, recorded.detail["reason"]) == ("halted", "Halt Carried Over")
    sim.poll(5)
    assert sim.db.fills_of(second) == {}
    assert sim.runner._positions["PERP"].quantity == held["quantity"]

    # A restart on this image was told already.
    sim.deploy()
    assert "halted" not in [alert["kind"] for alert in sim.alerts]

    sim.at(6)
    sim.runner._sleep = lambda _seconds: sim.runner.request_halt_reset()
    sim.runner.run(max_iterations=2)
    assert not sim.runner._halted
    for hour in (7, 8):
        sim.poll(hour)
    assert {fill.event_type for fill in sim.db.fills_of(second).values()} == {"close"}
    assert sim.runner._positions == {}


def test_other_settings_start_their_own_account() -> None:
    sim = _play(_EVERY_HOUR[:3])
    first = sim.runner.run_id
    sim.initial_cash = 50_000.0
    sim.replace_image()

    assert sim.runner.run_id != first
    assert (sim.runner._cash, sim.runner._positions) == (50_000.0, {})
    assert sim.db.link(sim.runner.run_id) is None


@pytest.mark.parametrize("image", ["image-1", "image-2"])
def test_a_checkpoint_that_cannot_be_resumed_names_what_a_reset_drops(image, monkeypatch) -> None:
    """The start is refused on either image: only an operator gives positions up."""
    sim = _play(_EVERY_HOUR[:3])
    first = sim.runner.run_id
    book = (
        f"run {first} holds cash {sim.runner._cash} and positions PERP long 3.0, ALT short 3.0; "
        "--reset-state drops them and starts a new run from the configured cash"
    )
    before = deepcopy(sim.store._states)

    with monkeypatch.context() as patched:
        patched.setattr("librae.live.state._STATE_SCHEMA_VERSION", 99)
        document = sim.store._states[sim.runner._state_key].to_dict()
    with pytest.raises(ValueError, match="unsupported live runtime-state checkpoint") as unread:
        LiveRuntimeState.from_dict(document)
    assert book in str(unread.value)

    [state] = sim.store._states.values()
    state.positions["GONE"] = deepcopy(state.positions["PERP"])
    with pytest.raises(ValueError, match="'GONE', which is not an instrument") as refused:
        sim.deploy(image)
    assert "PERP long 3.0, ALT short 3.0, GONE long 3.0; --reset-state drops" in str(refused.value)
    assert sim.db.runs == [first]
    del state.positions["GONE"]
    assert sim.store._states == before
