"""A rolled futures series in a live run: the engine rolls a held position itself.

After the last bar before a switch the engine queues the roll, a market close
on the contract held, then a market open on the next, behind the decision's
exits and ahead of its entries, every order waiting for the switch bar's
start and naming a dated contract. A leg that does not fill halts
(``Roll Incomplete``); a halted account does not roll and alerts once the
roll has passed (``Roll Skipped While Halted``).

Design: docs/decisions/2026-12-10-engine-futures-roll.md, "Live roll".
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime

import pandas as pd
import pytest
from librae import Backtest, splice_contract_bars
from librae.core.executor import REASON_DRAWDOWN_BREACH
from librae.core.run_config import DecideAt, ExecutionPolicy, RiskPolicy, RuntimePolicy
from librae.core.strategy import OrderIntent, PortfolioWeights, Strategy
from librae.core.trading_calendar import period_close, session_bounds, sessions_in_range
from librae.live.engine import LiveTrader
from librae.live.execution_identity import ExecutionIdentity
from librae.live.executor import BrokerUnavailableError, PositionRequest
from librae.live.interfaces import BrokerSessionLostError
from librae.live.state import (
    LiveRebalance,
    LiveRuntimeState,
    MemoryLiveStateStore,
    OwedRollOpen,
    StateStoreUnavailableError,
    TrackedOrder,
)

from tests.engine.live_factories import capture_alerts, exactly, halt_file_of
from tests.engine.test_futures_roll import (
    AFTER,
    BEFORE,
    CALENDAR,
    COSTS,
    NOV,
    NOV_ROLLED,
    ROLLED,
    SWITCH,
    SYMBOL,
    Scripted,
    _close,
    _config,
    _contract,
    _data,
    _long,
)

pytest.importorskip("exchange_calendars")

NOV_PRICE = 20_000.0  # each contract's price, as NOV_ROLLED has them
DEC_PRICE = 19_850.0
OTHER = "MXR1"
MTX_ROLLED = splice_contract_bars(
    {"MTX202611": _contract(NOV, NOV_PRICE), "MTX202612": _contract(NOV, DEC_PRICE)}, "MTX"
)
MTX_COSTS = replace(COSTS, multiplier=50.0, commission_per_contract=30.0)


class _Venue:
    """A broker holding each dated contract under its own venue symbol, ``TXF<YYYYMM>``.

    A market order fills whole at its contract's price at once, unless
    ``outcomes`` holds another answer for its venue symbol: ``rejected``, or a
    number, the quantity filled before the rest is cancelled.
    """

    def __init__(self, clock: Callable[[], datetime]) -> None:
        self.clock = clock
        self.prices = {
            "TXF202611": NOV_PRICE,
            "TXF202612": DEC_PRICE,
            "MXF202611": NOV_PRICE,
            "MXF202612": DEC_PRICE,
        }
        self.positions: dict[str, float] = {}
        self.averages: dict[str, float] = {}
        self.reports: dict[str, dict] = {}
        self.placed: list[dict] = []
        self.position_reads: list[str] = []
        self.open_orders: dict[str, list[dict]] = {}
        self.outcomes: dict[str, object] = {}
        # The execution time each venue symbol's next fill reports, else the clock's.
        self.stamps: dict[str, datetime] = {}
        # Contract months whose next lookup the venue leaves unanswered.
        self.unanswered: set[str] = set()

    def execution_identity(self) -> ExecutionIdentity:
        return ExecutionIdentity("fixture", "paper", "fixture", "a" * 24)

    def dated_contract_symbol(self, venue_symbol: str, contract_month: str) -> str:
        if contract_month in self.unanswered:
            self.unanswered.discard(contract_month)
            raise BrokerUnavailableError("contracts lookup timed out")
        roots = {SYMBOL: "TXF", OTHER: "MXF"}
        return f"{roots[venue_symbol]}{contract_month}"

    def prepare_order(self, signal: dict) -> dict:
        return dict(signal)

    def place_order(self, signal: dict) -> dict:
        self.placed.append(signal)
        symbol, quantity = signal["symbol"], float(signal["quantity"])
        outcome = self.outcomes.pop(symbol, quantity)
        report = {
            "id": f"order-{len(self.placed)}",
            "clientOrderId": signal["client_order_id"],
            "symbol": symbol,
            "side": signal["side"],
            "amount": quantity,
            "status": "rejected" if outcome == "rejected" else "filled",
            "filled": 0.0,
        }
        if outcome != "rejected":
            filled = float(outcome)  # type: ignore[arg-type]
            price = self.prices[symbol]
            report.update(
                filled=filled,
                average=price,
                commission=40.0 * filled,
                executed_at=self.stamps.pop(symbol, None) or self.clock(),
                status="filled" if filled == quantity else "cancelled",
            )
            signed = filled if signal["side"] == "buy" else -filled
            held = self.positions.get(symbol, 0.0)
            if abs(held + signed) > 1e-9 and abs(held + signed) > abs(held):
                self.averages[symbol] = price
            self.positions[symbol] = held + signed
        self.reports[report["id"]] = report
        return dict(report)

    def find_order(self, client_order_id: str, symbol: str) -> dict | None:
        for report in self.reports.values():
            if report["clientOrderId"] == client_order_id:
                return dict(report)
        return None

    def get_order(self, order_id: str, symbol: str) -> dict:
        return dict(self.reports[order_id])

    def list_open_orders(self, symbol: str) -> list[dict]:
        return list(self.open_orders.get(symbol, []))

    def cancel_order(self, order_id: str, symbol: str) -> dict:
        return dict(self.reports[order_id])

    def get_position(self, request: PositionRequest) -> dict:
        self.position_reads.append(request.venue_symbol)
        assert not request.continuous_alias, "a rolled series is never read through its alias"
        return {
            "symbol": request.symbol,
            "size": self.positions.get(request.venue_symbol, 0.0),
            "avg_price": self.averages.get(request.venue_symbol),
            "unrealized_pnl": 0.0,
        }


class _FundedVenue(_Venue):
    """A venue whose free balance the engine reads before an entry; ``free``
    answers each read, the last one answering every read after it."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        super().__init__(clock)
        self.free: list[float | Exception] = [1e12]
        self.balance_reads = 0

    def get_balance(self, currency: str) -> dict[str, float]:
        self.balance_reads += 1
        free = self.free[0] if len(self.free) == 1 else self.free.pop(0)
        if isinstance(free, Exception):
            raise free
        return {"free": free, "used": 0.0, "total": 5_000_000.0}


class _WorkingVenue(_Venue):
    """Leaves the next order of each venue symbol in ``working`` open and unfilled
    at the venue until ``fill_working`` fills it as placed."""

    def __init__(self, clock: Callable[[], datetime]) -> None:
        super().__init__(clock)
        self.working: set[str] = set()
        self.unfilled: dict[str, dict] = {}

    def place_order(self, signal: dict) -> dict:
        report = super().place_order(signal)
        if signal["symbol"] not in self.working:
            return report
        self.working.discard(signal["symbol"])
        self.unfilled[report["id"]] = report
        fields = ("id", "clientOrderId", "symbol", "side", "amount")
        self.reports[report["id"]] = {
            **{key: report[key] for key in fields},
            "status": "open",
            "filled": 0.0,
        }
        return dict(self.reports[report["id"]])

    def fill_working(self) -> None:
        self.reports.update(self.unfilled)
        self.unfilled.clear()


def _close_of(start: pd.Timestamp, session_mode: str = "extended") -> pd.Timestamp:
    return period_close(start, "D1", CALENDAR, session_mode=session_mode)


class _Live:
    """A live run of ``rolled`` on ``venue``, its clock set by each poll."""

    def __init__(
        self,
        strategy: Strategy,
        *,
        venue: _Venue | None = None,
        store: MemoryLiveStateStore | None = None,
        rolled: pd.DataFrame = NOV_ROLLED,
        risk: RiskPolicy | None = None,
        now: pd.Timestamp | None = None,
        with_other: bool = False,
        session_mode: str = "extended",
        decide_at: tuple[DecideAt, ...] | None = None,
    ) -> None:
        """``with_other`` adds ``OTHER``, a second rolled series, MTX's."""
        frames = {SYMBOL: rolled.reset_index().rename(columns={"index": "ts"})}
        if with_other:
            frames[OTHER] = MTX_ROLLED.reset_index().rename(columns={"index": "ts"})
        self.session_mode = session_mode
        self.now = now if now is not None else _close_of(NOV[0]) + pd.Timedelta(minutes=1)
        self.venue = venue or _Venue(lambda: self.now.to_pydatetime())
        self.venue.clock = lambda: self.now.to_pydatetime()
        self.store = store or MemoryLiveStateStore(restart_durable_for_tests=True)
        self.position_events: list = []
        self.runtime_events: list = []
        self.alerts: list[dict] = []

        def serve(symbol, _timeframe, _limit, **_kwargs) -> pd.DataFrame:
            frame = frames[symbol]
            closed = [_close_of(start, session_mode) <= self.now for start in frame["ts"]]
            return frame.loc[closed].copy()

        self.trader = LiveTrader(
            strategy,
            lambda history: history,
            config=_config(
                mode="live",
                broker="fixture",
                session_mode=session_mode,
                runtime=RuntimePolicy(poll_seconds=0),
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=None, warmup_periods=1, decide_at=decide_at
                ),
                **({"risk": risk} if risk is not None else {}),
                **(
                    {
                        "symbols": (SYMBOL, OTHER),
                        "instrument_overrides": {
                            SYMBOL: {"data_adapter": "test", **ROLLED},
                            OTHER: {"data_adapter": "test", **ROLLED, "product": "MTX"},
                        },
                    }
                    if with_other
                    else {}
                ),
            ),
            adapter=serve,
            cost_model={SYMBOL: COSTS, OTHER: MTX_COSTS} if with_other else COSTS,
            order_adapter=self.venue,
            state_store=self.store,
            runtime_revision="test-runtime",
            halt_file=halt_file_of(self.store),
            clock=lambda: self.now.to_pydatetime(),
            on_runtime_event=self.runtime_events.append,
        )
        self.trader.STALE_DATA_TOLERANCE_BARS = 100
        self.trader._on_position_event = lambda event, _sequence: self.position_events.append(event)
        capture_alerts(self.trader, self.alerts)
        self.trader._initialize_run()

    def poll(self, *instants: pd.Timestamp, reconcile: bool = False) -> None:
        """Poll at each of ``instants``; periodic reconciliation only with ``reconcile``."""
        for now in instants:
            self.now = now
            if not reconcile:
                self.trader._last_reconciliation_at = now.to_pydatetime()
            self.trader._poll_cycle()

    def poll_after(self, *starts: pd.Timestamp) -> None:
        """Poll a minute after each bar closes, before the next session opens."""
        self.poll(
            *(_close_of(start, self.session_mode) + pd.Timedelta(minutes=1) for start in starts)
        )

    @property
    def halts(self) -> list[str]:
        return [
            event.detail["reason"] for event in self.runtime_events if event.event_type == "halted"
        ]

    def placed(self) -> list[tuple[str, str, str, float]]:
        return [
            (signal["symbol"], signal["side"], signal["position_effect"], signal["quantity"])
            for signal in self.venue.placed
        ]

    def held(self, symbol: str = SYMBOL) -> tuple[str, float, str] | None:
        position = self.trader._positions.get(symbol)
        if position is None:
            return None
        instrument = self.trader._instruments[symbol]
        return position.side, position.quantity, instrument.held_contract(position.entry_at)


def _holding(script=None, **kwargs) -> _Live:
    """A run that bought two lots of November's month on its first bar and held them to
    the last bar before the switch, whose decision ``script`` gives."""
    live = _Live(Scripted({NOV[0]: [_long()], **(script or {})}), **kwargs)
    live.poll_after(*NOV[: NOV.get_loc(BEFORE) + 1])
    return live


def _queued(live: _Live) -> list[tuple[str, str, str, float, bool]]:
    return [
        (
            tracked.request.venue_symbol,
            tracked.request.side,
            tracked.request.position_effect,
            tracked.request.quantity,
            tracked.roll,
        )
        for tracked in live.trader._active_orders
    ]


AT_SWITCH = SWITCH + pd.Timedelta(seconds=30)
ROLL = [("TXF202611", "sell", "close", 2.0), ("TXF202612", "buy", "open", 2.0)]


# ── The roll ──────────────────────────────────────────────────────────────


def test_a_held_position_rolls_at_the_switch_bars_start_on_dated_contracts() -> None:
    live = _holding()
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2))

    assert _queued(live) == [
        ("TXF202611", "sell", "close", 2.0, True),
        ("TXF202612", "buy", "open", 2.0, True),
    ]
    assert {tracked.not_before for tracked in live.trader._active_orders} == {SWITCH}
    live.poll(SWITCH - pd.Timedelta(seconds=1))
    assert live.placed() == [("TXF202611", "buy", "open", 2.0)], "nothing goes out before"

    live.poll(AT_SWITCH)

    assert live.placed()[1:] == ROLL
    assert live.held() == ("long", 2.0, "TX202612")
    assert live.trader._positions[SYMBOL].entry_price == DEC_PRICE
    assert [
        (event.event_type, event.reason, event.contract, event.price)
        for event in live.position_events
    ] == [
        ("open", "", "TX202611", NOV_PRICE),
        ("close", "roll", "TX202611", NOV_PRICE),
        ("open", "roll", "TX202612", DEC_PRICE),
    ]
    assert live.halts == []
    assert set(live.venue.position_reads) <= {"TXF202611", "TXF202612"}


def test_the_rolled_position_is_marked_at_its_fill_until_the_switch_bar_closes() -> None:
    """The bars price November's month until then: marked by them, the new
    position would book the spread as PnL."""
    live = _holding()
    equity_before, _ = live.trader._calc_account_snapshot()
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)

    equity_after, _ = live.trader._calc_account_snapshot()

    assert live.trader._last_prices[SYMBOL] == DEC_PRICE
    assert equity_after == pytest.approx(equity_before - 4 * 40.0)


def test_a_position_not_yet_rolled_keeps_its_mark_off_the_next_contracts_bar() -> None:
    """Its roll has not gone out, and the switch bar prices December's month."""
    live = _holding()
    live.trader._queue_due_rolls = lambda: None  # type: ignore[method-assign]
    mark = live.trader._last_prices[SYMBOL]

    live.poll_after(SWITCH)

    assert live.trader._last_bar_ts[SYMBOL] == SWITCH
    assert live.trader._last_prices[SYMBOL] == mark


def test_the_decisions_exit_goes_first_on_the_expiring_contract_and_the_rest_rolls() -> None:
    live = _holding({BEFORE: [_close(quantity=1.0)]})

    live.poll(AT_SWITCH)

    assert live.placed()[1:] == [
        ("TXF202611", "sell", "reduce", 1.0),
        ("TXF202611", "sell", "close", 1.0),
        ("TXF202612", "buy", "open", 1.0),
    ]
    assert live.held() == ("long", 1.0, "TX202612")


def test_the_decisions_entry_goes_after_the_roll_on_the_new_contract() -> None:
    live = _holding({BEFORE: [_long(1.0)]})

    assert {tracked.not_before for tracked in live.trader._active_orders} == {SWITCH}
    live.poll(AT_SWITCH)

    assert live.placed()[1:] == [*ROLL, ("TXF202612", "buy", "add", 1.0)]
    assert live.held() == ("long", 3.0, "TX202612")


def test_every_exit_goes_before_the_roll_and_every_entry_after_it() -> None:
    """An entry the decision lists first would otherwise go out, and take
    margin, ahead of the roll."""
    live = _Live(
        Scripted(
            {
                NOV[0]: [_long()],
                BEFORE: [
                    OrderIntent(action="long", symbol=OTHER, quantity=1.0),
                    _close(quantity=1.0),
                ],
            }
        ),
        with_other=True,
    )
    live.poll_after(*NOV[: NOV.get_loc(BEFORE) + 1])

    live.poll(AT_SWITCH)

    assert live.placed()[1:] == [
        ("TXF202611", "sell", "reduce", 1.0),
        ("TXF202611", "sell", "close", 1.0),
        ("TXF202612", "buy", "open", 1.0),
        ("MXF202612", "buy", "open", 1.0),
    ]
    assert live.halts == []


def test_a_close_before_the_switch_fills_on_the_expiring_contract_and_nothing_rolls() -> None:
    live = _holding({BEFORE: [_close()]})

    live.poll(AT_SWITCH, AT_SWITCH + pd.Timedelta(minutes=1))

    assert live.placed()[1:] == [("TXF202611", "sell", "close", 2.0)]
    assert live.held() is None


def test_an_entry_into_a_flat_series_before_the_switch_waits_and_goes_to_the_new_contract() -> None:
    live = _Live(Scripted({BEFORE: [_long()]}))
    live.poll_after(*NOV[: NOV.get_loc(BEFORE) + 1])

    assert live.placed() == []
    live.poll(AT_SWITCH)

    assert live.placed() == [("TXF202612", "buy", "open", 2.0)]
    assert live.held() == ("long", 2.0, "TX202612")


def test_an_entry_into_the_new_contract_is_marked_at_its_fill() -> None:
    """The last bar prices November's month; marked by it, December's
    position would book the spread as PnL."""
    live = _Live(Scripted({BEFORE: [_long()]}))
    live.poll_after(*NOV[: NOV.get_loc(BEFORE) + 1])

    live.poll(AT_SWITCH)

    assert live.trader._last_prices[SYMBOL] == DEC_PRICE


class _DownStore(MemoryLiveStateStore):
    """Loses its connection while ``down``."""

    down = False

    def save(self, state, orders=()):
        if self.down:
            raise StateStoreUnavailableError("save")
        super().save(state, orders)


@pytest.mark.parametrize(
    ("back_after", "sent"),
    [
        (pd.Timedelta(hours=12), [*ROLL, ("TXF202612", "buy", "add", 1.0)]),
        (pd.Timedelta(days=1), ROLL),
    ],
    ids=["within a bar", "after a bar"],
)
def test_an_outage_past_the_switch_keeps_the_roll_and_drops_an_entry_a_bar_late(
    back_after, sent
) -> None:
    """The bar an entry has counts from the switch it waits for, however long before it was queued."""
    store = _DownStore(restart_durable_for_tests=True)
    live = _holding({BEFORE: [_long(1.0)]}, store=store)
    store.down = True
    with pytest.raises(StateStoreUnavailableError):
        live.poll(AT_SWITCH)
    assert len(live.placed()) == 1
    store.down = False

    live.poll(SWITCH + back_after)

    assert live.placed()[1:] == sent
    assert live.held() == ("long", 2.0 if sent == ROLL else 3.0, "TX202612")
    assert live.halts == []


def test_an_intent_carrying_a_price_is_skipped_before_the_switch() -> None:
    live = _holding({BEFORE: [_long(1.0, limit_price=19_900.0)]})

    live.poll(AT_SWITCH)

    assert live.placed()[1:] == ROLL
    [skipped] = [
        event
        for event in live.runtime_events
        if event.event_type == "decision_skipped" and event.detail["reason"] == "contract_roll"
    ]
    assert skipped.symbol == SYMBOL


def test_a_target_rebalance_waits_for_the_roll_and_replans_on_the_next_bar() -> None:
    live = _holding({BEFORE: PortfolioWeights({SYMBOL: 0.5})})
    assert live.trader._live_rebalance is not None

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)
    assert live.placed()[1:] == ROLL
    live.poll_after(SWITCH)

    assert live.placed()[3][0] == "TXF202612"
    assert live.trader._live_rebalance is None


def test_a_rebalance_under_way_waits_for_the_roll_and_replans_from_the_rolled_book() -> None:
    live = _Live(Scripted({NOV[0]: [_long()]}))
    live.poll_after(*NOV[: NOV.get_loc(BEFORE)])
    live.trader._live_rebalance = LiveRebalance(
        targets=PortfolioWeights({SYMBOL: 0.5}),
        reference_prices={SYMBOL: NOV_PRICE},
        reference_volumes={SYMBOL: None},
        lagged_adv_by_symbol={},
        decided_at=NOV[NOV.get_loc(BEFORE) - 1].to_pydatetime(),
    )

    live.poll_after(BEFORE)
    assert live.placed() == [("TXF202611", "buy", "open", 2.0)]
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)
    assert live.placed()[1:] == ROLL
    live.poll_after(SWITCH)

    assert [signal[0] for signal in live.placed()[3:]] == ["TXF202612"]


def test_after_the_roll_the_next_exit_goes_to_the_new_contract() -> None:
    live = _holding({SWITCH: [_close()]})

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)
    live.poll_after(SWITCH)

    assert live.placed()[-1] == ("TXF202612", "sell", "close", 2.0)
    assert live.held() is None


# ── Failures halt ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("venue_symbol", "outcome", "held"),
    [
        ("TXF202611", "rejected", "the ledger holds 2 long of TX202611"),
        ("TXF202611", 1.0, "the ledger holds 1 long of TX202611"),
        ("TXF202612", "rejected", "the ledger holds no TXR1 position"),
        ("TXF202612", 1.0, "the ledger holds 1 long of TX202612"),
    ],
)
def test_a_roll_leg_that_does_not_fill_halts_roll_incomplete(venue_symbol, outcome, held) -> None:
    live = _holding()
    live.venue.outcomes[venue_symbol] = outcome

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)

    assert live.halts == ["Roll Incomplete"]
    [halt] = exactly(live.alerts, "Roll Incomplete")
    assert held in halt["cause"]
    if venue_symbol == "TXF202611":
        assert live.placed()[1:] == [ROLL[0]], "the open goes out only after the close filled"


@pytest.mark.parametrize(
    ("prepare", "cause"),
    [
        (lambda signal: {**signal, "quantity": 1.0}, "prepares its close leg as 1, not the 2"),
        (lambda signal: (_ for _ in ()).throw(ValueError("closed")), "cannot be prepared"),
    ],
)
def test_a_roll_the_venue_cannot_prepare_whole_halts_before_any_leg(prepare, cause) -> None:
    live = _holding()
    live.venue.prepare_order = prepare  # type: ignore[method-assign]

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)

    assert live.halts == ["Roll Incomplete"]
    [halt] = exactly(live.alerts, "Roll Incomplete")
    assert cause in halt["cause"]
    assert live.placed()[1:] == [] and live.trader._active_orders == []


def test_a_roll_whose_preparation_lost_the_session_waits_for_the_next_login() -> None:
    """The lookup a preparation makes is not a refusal of the roll, so nothing halts."""
    live = _holding()
    lost = BrokerSessionLostError("session lost")
    live.venue.prepare_order = lambda signal: (_ for _ in ()).throw(lost)  # type: ignore[method-assign]

    with pytest.raises(BrokerSessionLostError) as raised:
        live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2))

    assert raised.value is lost
    assert live.halts == []
    assert live.placed()[1:] == [] and live.trader._active_orders == []


def test_a_roll_with_no_price_to_size_it_halts() -> None:
    live = _holding()
    del live.trader._last_prices[SYMBOL]

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2))

    assert live.halts == ["Roll Incomplete"]
    assert live.trader._active_orders == []


def test_a_halted_account_queues_no_roll_even_when_asked() -> None:
    live = _holding()
    live.trader._account_lease_acquired = live.trader._lease_acquired = True
    live.trader.halt("operator")
    switches = live.trader._live_switches({SYMBOL: BEFORE.to_pydatetime()})
    assert switches

    live.trader._execute_live_decision([], {}, BEFORE.to_pydatetime(), switches=switches)

    assert live.trader._active_orders == []


def test_pausing_entries_does_not_drop_the_rolls_open() -> None:
    live = _holding()
    live.trader._account_lease_acquired = live.trader._lease_acquired = True
    live.trader.pause_entries()

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)

    assert live.placed()[1:] == ROLL
    assert live.held() == ("long", 2.0, "TX202612")


@pytest.mark.parametrize(
    ("free", "cause"),
    [(0.0, "the broker free balance is 0.00 TWD"), (ConnectionError("down"), "could not be")],
)
def test_a_roll_open_the_balance_cannot_fund_halts_instead_of_dropping(free, cause) -> None:
    venue = _FundedVenue(lambda: datetime.now(UTC))
    live = _holding(venue=venue)
    venue.free = [free]

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)

    assert live.placed()[1:] == [ROLL[0]]
    assert live.halts == ["Roll Incomplete"]
    [halt] = exactly(live.alerts, "Roll Incomplete")
    assert cause in halt["cause"] and "the ledger holds no TXR1 position" in halt["cause"]


def test_a_roll_open_whose_balance_read_lost_the_session_waits_for_the_next_login() -> None:
    venue = _FundedVenue(lambda: datetime.now(UTC))
    live = _holding(venue=venue)
    lost = BrokerSessionLostError("session lost")
    venue.free = [lost]

    with pytest.raises(BrokerSessionLostError) as raised:
        live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)

    assert raised.value is lost
    assert live.placed()[1:] == [ROLL[0]], "the open stays planned"
    assert live.halts == []


def test_a_funded_roll_open_goes_out_on_one_balance_read() -> None:
    """Read again as an entry's, a balance short by then would drop it."""
    venue = _FundedVenue(lambda: datetime.now(UTC))
    live = _holding(venue=venue)
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2))
    venue.free, venue.balance_reads = [1e12, 0.0], 0

    live.poll(AT_SWITCH)

    assert live.placed()[1:] == ROLL
    assert venue.balance_reads == 1


def test_the_rolls_open_fill_is_not_judged_as_an_entry() -> None:
    """The roll leaves the exposure as it was, so a limit the held position
    already exceeds does not halt it."""
    live = _holding()
    live.trader._risk_policy = replace(live.trader._risk_policy, max_gross_exposure=0.1)

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)

    assert live.halts == []
    assert live.held() == ("long", 2.0, "TX202612")


def test_a_roll_close_that_would_cross_the_position_halts_unsent() -> None:
    live = _holding()
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2))
    live.trader._positions[SYMBOL].quantity = 1.0  # something closed one lot meanwhile

    live.poll(AT_SWITCH)

    assert live.placed()[1:] == []
    assert live.halts == ["Roll Incomplete"]
    [halt] = exactly(live.alerts, "Roll Incomplete")
    assert "the ledger no longer holds what it closes" in halt["cause"]


def test_a_roll_open_behind_a_close_that_left_the_position_halts_unsent() -> None:
    live = _holding()
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2))
    close, _ = live.trader._active_orders
    close.request = replace(close.request, quantity=1.0)  # closes less than held

    live.poll(AT_SWITCH)

    assert live.placed()[1:] == [("TXF202611", "sell", "close", 1.0)]
    assert live.halts == ["Roll Incomplete"]
    [halt] = exactly(live.alerts, "Roll Incomplete")
    assert "the close leg did not leave the symbol flat" in halt["cause"]


def test_an_add_to_a_position_left_on_its_old_contract_is_refused() -> None:
    """An add would otherwise split one position across two contracts."""
    live = _holding()
    live.trader._account_lease_acquired = live.trader._lease_acquired = True
    live.now = AT_SWITCH
    bars = {SYMBOL: {"close": DEC_PRICE, "open": DEC_PRICE, "high": DEC_PRICE, "low": DEC_PRICE}}

    live.trader._execute_live_decision([_long(1.0)], bars, SWITCH.to_pydatetime())

    assert live.halts == ["Live Order Preflight Rejected"]
    assert live.placed()[1:] == []


def test_a_fill_stamped_just_before_the_switch_counts_in_the_switch_bar() -> None:
    """The order went out once this clock reached the switch bar: a stamp a
    second earlier is the venue's clock."""
    live = _holding()
    live.venue.stamps["TXF202612"] = (SWITCH - pd.Timedelta(seconds=1)).to_pydatetime()

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)
    live.poll(AT_SWITCH + pd.Timedelta(minutes=1))

    assert live.halts == []
    assert live.held() == ("long", 2.0, "TX202612")
    assert live.trader._positions[SYMBOL].entry_at == SWITCH
    assert live.placed()[1:] == ROLL


def test_a_fill_stamped_in_another_contracts_session_halts() -> None:
    """The ledger takes the position's contract from its fill time, and would
    roll the new position again."""
    live = _holding()
    live.venue.stamps["TXF202612"] = (SWITCH - pd.Timedelta(minutes=2)).to_pydatetime()

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)
    live.poll(AT_SWITCH + pd.Timedelta(minutes=1))

    assert live.halts == ["Contract Schedule Mismatch"]
    [halt] = exactly(live.alerts, "Contract Schedule Mismatch")
    assert "filled 2 of TX202612" in halt["cause"] and "puts on TX202611" in halt["cause"]
    assert live.placed()[1:] == ROLL


# ── Decision times ────────────────────────────────────────────────────────

# Regular-session D1 bars, deciding at each regular open on the bar before it.
# The switch session's open decides on the last bar before the switch, on
# November's month, and its orders fill in the switch session, on December's.
OPEN = DecideAt(anchor="regular_open", offset_minutes=0)
REGULAR = pd.DatetimeIndex(
    [
        session_bounds(day, CALENDAR, session_mode="regular")[0]
        for day in sessions_in_range(date(2026, 11, 10), date(2026, 11, 20), CALENDAR)
    ]
)
REGULAR_ROLLED = splice_contract_bars(
    {"TX202611": _contract(REGULAR, NOV_PRICE), "TX202612": _contract(REGULAR, DEC_PRICE)}, "TX"
)
REGULAR_SWITCH = pd.Timestamp(
    session_bounds(date(2026, 11, 17), CALENDAR, session_mode="regular")[0]
)
REGULAR_BEFORE = REGULAR[REGULAR.get_loc(REGULAR_SWITCH) - 1]


def _deciding_at_the_open(script) -> _Live:
    """A live run deciding ``script`` at each regular open, polled at each open
    and after each close through the last bar before the switch."""
    live = _Live(
        Scripted(script),
        rolled=REGULAR_ROLLED,
        session_mode="regular",
        decide_at=(OPEN,),
        now=_close_of(REGULAR[0], "regular") + pd.Timedelta(minutes=1),
    )
    live.poll_after(REGULAR[0])
    for start in REGULAR[1 : REGULAR.get_loc(REGULAR_BEFORE) + 1]:
        live.poll(start + pd.Timedelta(seconds=30))
        live.poll_after(start)
    return live


def test_an_entry_decided_at_the_switch_sessions_open_goes_to_the_new_contract() -> None:
    script = {REGULAR_BEFORE: [_long()]}
    live = _deciding_at_the_open(script)

    live.poll(REGULAR_SWITCH + pd.Timedelta(seconds=30))

    assert live.placed() == [("TXF202612", "buy", "open", 2.0)]
    assert live.held() == ("long", 2.0, "TX202612")
    assert live.halts == []
    backtest = Backtest(
        _data(REGULAR_ROLLED),
        Scripted(script),
        config=_config(
            session_mode="regular",
            execution=ExecutionPolicy(max_bar_volume_participation_rate=None, decide_at=(OPEN,)),
        ),
        cost_model=COSTS,
    ).run()
    assert backtest.position_events[0].contract == "TX202612"


def test_an_add_decided_at_the_switch_sessions_open_goes_to_the_rolled_contract() -> None:
    live = _deciding_at_the_open({REGULAR[0]: [_long()], REGULAR_BEFORE: [_long(1.0)]})

    live.poll(REGULAR_SWITCH + pd.Timedelta(seconds=30))

    assert live.placed()[1:] == [*ROLL, ("TXF202612", "buy", "add", 1.0)]
    assert live.held() == ("long", 3.0, "TX202612")
    assert live.halts == []


def test_a_priced_intent_decided_at_the_switch_sessions_open_is_skipped() -> None:
    """Its price was set on the expiring contract's bars, as on the switch bar."""
    live = _deciding_at_the_open({REGULAR_BEFORE: [_long(limit_price=19_900.0)]})

    live.poll(REGULAR_SWITCH + pd.Timedelta(seconds=30))

    assert live.placed() == []
    [skipped] = [
        event
        for event in live.runtime_events
        if event.event_type == "decision_skipped" and event.detail["reason"] == "contract_roll"
    ]
    assert skipped.symbol == SYMBOL


def test_an_unanswered_lookup_at_a_decision_time_fails_before_the_strategy_decides() -> None:
    """The next poll decides the time once, on December's month."""
    live = _deciding_at_the_open({REGULAR_BEFORE: [_long()]})
    live.trader._executor._dated_symbols.clear()  # as a new process starts
    live.venue.unanswered.add("202612")

    with pytest.raises(BrokerUnavailableError):
        live.poll(REGULAR_SWITCH + pd.Timedelta(seconds=30))
    live.poll(REGULAR_SWITCH + pd.Timedelta(minutes=1))

    contexts = live.trader._strategy.contexts
    assert [pd.Timestamp(ctx.ts) for ctx in contexts].count(REGULAR_BEFORE) == 1
    assert live.placed() == [("TXF202612", "buy", "open", 2.0)]


def test_a_decision_time_after_a_reset_waits_for_the_open_a_roll_owes() -> None:
    """The reset's reconciliation round reaches the next open's decision
    time, which waits until the open fills rather than see the series flat."""
    live = _deciding_at_the_open({REGULAR[0]: [_long()]})
    live.venue.outcomes["TXF202612"] = "rejected"
    live.poll(REGULAR_SWITCH + pd.Timedelta(seconds=30))
    live.poll_after(REGULAR_SWITCH)
    assert live.halts == ["Roll Incomplete"]
    next_open = REGULAR[REGULAR.get_loc(REGULAR_SWITCH) + 1]

    _reset(live, next_open + pd.Timedelta(seconds=30))
    live.poll(next_open + pd.Timedelta(minutes=1))

    assert live.placed()[1:] == [*ROLL, ROLL[1]]
    [decided] = [
        ctx for ctx in live.trader._strategy.contexts if pd.Timestamp(ctx.decision_at) == next_open
    ]
    assert SYMBOL in decided.positions


# ── An unanswered contract lookup ─────────────────────────────────────────


@pytest.mark.parametrize("held", [True, False])
def test_an_unanswered_lookup_fails_the_cycle_before_the_strategy_decides(held) -> None:
    """The next poll decides the bar afresh, once, as the switch bar: nothing
    goes out before it, nothing to the expiring contract but the roll's close."""
    script = {BEFORE: [_long(1.0)], **({NOV[0]: [_long()]} if held else {})}
    strategy = Scripted(script)
    live = _Live(strategy)
    live.poll_after(*NOV[: NOV.get_loc(BEFORE)])
    live.venue.unanswered.add("202612")

    with pytest.raises(BrokerUnavailableError):
        live.poll_after(BEFORE)
    assert live.trader._active_orders == []
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), SWITCH - pd.Timedelta(seconds=1))

    assert [pd.Timestamp(ctx.ts) for ctx in strategy.contexts].count(BEFORE) == 1
    roll = [("TXF202611", "sell", "close", 2.0, True), ("TXF202612", "buy", "open", 2.0, True)]
    entry = ("TXF202612", "buy", "add" if held else "open", 1.0, False)
    assert _queued(live) == [*(roll if held else []), entry]
    assert {tracked.not_before for tracked in live.trader._active_orders} == {SWITCH}
    assert live.placed() == ([("TXF202611", "buy", "open", 2.0)] if held else [])
    assert live.halts == []


class _FailsOnceAt(Scripted):
    """Raises on its first decision at ``at``, as a strategy reading a venue might."""

    def __init__(self, script, at: pd.Timestamp) -> None:
        super().__init__(script)
        self.fail_at: pd.Timestamp | None = at

    def on_bar(self, ctx):
        if pd.Timestamp(ctx.ts) == self.fail_at:
            self.fail_at = None
            raise BrokerUnavailableError("venue read timed out")
        return super().on_bar(ctx)


def test_a_switch_bar_decided_again_is_still_a_switch() -> None:
    """Its execution was committed on the first attempt; the second decision
    must still wait for the switch bar and go to the new contract."""
    live = _Live(_FailsOnceAt({NOV[0]: [_long()], BEFORE: [_long(1.0)]}, BEFORE))
    live.poll_after(*NOV[: NOV.get_loc(BEFORE)])

    with pytest.raises(BrokerUnavailableError):
        live.poll_after(BEFORE)
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), SWITCH - pd.Timedelta(seconds=1))

    assert live.placed() == [("TXF202611", "buy", "open", 2.0)]
    assert _queued(live) == [
        ("TXF202611", "sell", "close", 2.0, True),
        ("TXF202612", "buy", "open", 2.0, True),
        ("TXF202612", "buy", "add", 1.0, False),
    ]
    live.poll(AT_SWITCH)
    assert live.placed()[1:] == [*ROLL, ("TXF202612", "buy", "add", 1.0)]


def test_an_unanswered_lookup_leaves_the_roll_to_the_next_poll() -> None:
    """The rest of the poll goes on; the outage is the venue's, not the store's."""
    live = _holding()
    live.trader._executor._dated_symbols.clear()  # as a new process starts
    live.venue.unanswered.add("202612")

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2))
    assert live.trader._active_orders == []
    assert live.trader._held_store_outage is None
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=3), AT_SWITCH)

    assert live.placed()[1:] == ROLL
    assert live.halts == []


# ── Halted accounts ───────────────────────────────────────────────────────


def test_a_halted_account_does_not_roll_and_alerts_once_the_roll_passed() -> None:
    live = _holding()
    live.trader._account_lease_acquired = live.trader._lease_acquired = True
    live.trader.halt("operator")
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), SWITCH - pd.Timedelta(seconds=1))
    assert exactly(live.alerts, "Roll Skipped While Halted") == []

    live.poll(AT_SWITCH, AT_SWITCH + pd.Timedelta(minutes=5))

    assert live.placed()[1:] == []
    assert live.held() == ("long", 2.0, "TX202611")
    [alert] = exactly(live.alerts, "Roll Skipped While Halted")
    assert "holds 2 long of TX202611" in alert["cause"]


def test_after_a_reset_a_position_left_behind_rolls_once_the_book_is_reconciled() -> None:
    live = _holding()
    live.trader._account_lease_acquired = live.trader._lease_acquired = True
    live.trader.halt("operator")
    live.poll(AT_SWITCH)
    live.trader.reset_halt()

    live.poll(AT_SWITCH + pd.Timedelta(minutes=1), reconcile=True)
    assert live.placed()[1:] == [], "nothing goes out before a round matched the book"
    assert not live.trader._resume_unverified
    live.poll(AT_SWITCH + pd.Timedelta(minutes=2))

    assert live.placed()[1:] == ROLL
    assert live.held() == ("long", 2.0, "TX202612")


def test_a_halted_account_does_not_look_for_rolls(caplog) -> None:
    live = _holding()
    live.trader._account_lease_acquired = live.trader._lease_acquired = True
    live.trader.halt("operator")

    with caplog.at_level("INFO", logger="librae.live.engine"):
        live.poll(AT_SWITCH, AT_SWITCH + pd.Timedelta(minutes=1))

    assert "Queueing the rolls" not in caplog.text


def test_a_reset_after_the_switch_bar_closed_rolls_the_position_left_behind() -> None:
    """The bar the run resumes on is already the new contract's: the roll is
    due only because the position is still on the expiring one."""
    live = _holding()
    live.trader._account_lease_acquired = live.trader._lease_acquired = True
    live.trader.halt("operator")
    live.poll(_close_of(SWITCH) + pd.Timedelta(minutes=1))
    live.trader.reset_halt()

    live.poll(_close_of(SWITCH) + pd.Timedelta(minutes=2), reconcile=True)
    assert live.trader._last_bar_ts[SYMBOL] == SWITCH
    live.poll(_close_of(SWITCH) + pd.Timedelta(minutes=3))
    assert {tracked.not_before for tracked in live.trader._active_orders} == {AFTER}
    live.poll(AFTER + pd.Timedelta(seconds=30))

    assert live.placed()[1:] == ROLL
    assert live.held() == ("long", 2.0, "TX202612")
    assert live.halts == ["Manual Halt"]


def test_a_halt_while_the_roll_waits_drops_it() -> None:
    live = _holding()
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2))
    live.trader._account_lease_acquired = live.trader._lease_acquired = True

    live.trader.halt("operator")
    live.poll(AT_SWITCH)

    assert live.trader._active_orders == []
    assert live.placed()[1:] == []
    assert len(exactly(live.alerts, "Roll Skipped While Halted")) == 1


# ── A roll left flat ──────────────────────────────────────────────────────


def _holding_both() -> _Live:
    """A run holding two lots of each series, November's months, to the last bar
    before the switch; OTHER's position in group ``pair``."""
    other = OrderIntent(action="long", symbol=OTHER, quantity=2.0, group_id="pair")
    live = _Live(Scripted({NOV[0]: [_long(), other]}), with_other=True)
    live.poll_after(*NOV[: NOV.get_loc(BEFORE) + 1])
    return live


def _reset(live: _Live, at: pd.Timestamp) -> None:
    """Reset the halt, then poll at ``at`` with the reconciliation round that verifies it."""
    live.trader._account_lease_acquired = live.trader._lease_acquired = True
    live.trader.reset_halt()
    live.poll(at, reconcile=True)


LEFT_FLAT = "left flat by a roll whose open has not filled"


def test_a_series_left_flat_by_another_series_roll_halting_is_named_and_reopens_after_a_reset() -> (
    None
):
    """Rolling together, OTHER's close fills and TXR1's is refused: the halt
    drops OTHER's open, unsent. It names OTHER, and after a reset OTHER's open
    goes out with TXR1's roll once a reconciliation round matched the book."""
    live = _holding_both()
    live.venue.outcomes["TXF202611"] = "rejected"

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)

    assert live.placed()[2:] == [
        ("MXF202611", "sell", "close", 2.0),
        ("TXF202611", "sell", "close", 2.0),
    ]
    assert live.held(OTHER) is None
    [halt] = exactly(live.alerts, "Roll Incomplete")
    assert f"{OTHER} {LEFT_FLAT}" in halt["cause"]
    _reset(live, AT_SWITCH + pd.Timedelta(minutes=1))
    assert live.placed()[4:] == [], "nothing goes out before a round matched the book"
    live.poll(AT_SWITCH + pd.Timedelta(minutes=2))

    assert live.placed()[4:] == [
        ("TXF202611", "sell", "close", 2.0),
        ("MXF202612", "buy", "open", 2.0),
        ("TXF202612", "buy", "open", 2.0),
    ]
    assert live.held(OTHER) == ("long", 2.0, "MTX202612")
    assert live.trader._positions[OTHER].group_id == "pair"
    assert live.held() == ("long", 2.0, "TX202612")
    assert live.halts == ["Roll Incomplete"]


def test_any_halt_between_a_rolls_close_fill_and_its_open_leaves_the_open_to_the_reset() -> None:
    """An operator halts while the close works at the venue, which has filled
    it: the halt's cancel finds it filled and drops the open, unsent."""
    venue = _WorkingVenue(lambda: datetime.now(UTC))
    live = _holding(venue=venue)
    venue.working.add("TXF202611")
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)
    assert live.placed()[1:] == [ROLL[0]]
    venue.fill_working()
    live.trader._account_lease_acquired = live.trader._lease_acquired = True

    live.trader.halt("operator")

    assert live.held() is None and live.trader._active_orders == []
    [halt] = exactly(live.alerts, "Manual Halt")
    assert f"{SYMBOL} {LEFT_FLAT}" in halt["cause"]
    _reset(live, AT_SWITCH + pd.Timedelta(minutes=1))
    live.poll(AT_SWITCH + pd.Timedelta(minutes=2))

    assert live.placed()[1:] == ROLL
    assert live.held() == ("long", 2.0, "TX202612")


def test_after_a_reset_no_decision_sees_the_series_flat_before_its_open_fills() -> None:
    """The switch bar closed while halted. Its decision is passed over rather
    than made on a book without the position, and the open waits for the next
    session's start."""
    live = _holding()
    live.venue.outcomes["TXF202612"] = "rejected"
    live.poll(
        _close_of(BEFORE) + pd.Timedelta(minutes=2),
        AT_SWITCH,
        _close_of(SWITCH) + pd.Timedelta(minutes=1),
    )
    [halt] = exactly(live.alerts, "Roll Incomplete")
    assert f"{SYMBOL} {LEFT_FLAT}" in halt["cause"]

    _reset(live, _close_of(SWITCH) + pd.Timedelta(minutes=2))
    live.poll(_close_of(SWITCH) + pd.Timedelta(minutes=3))
    assert {tracked.not_before for tracked in live.trader._active_orders} == {AFTER}
    live.poll(AFTER + pd.Timedelta(seconds=30))
    live.poll_after(AFTER)

    assert live.placed()[1:] == [*ROLL, ROLL[1]]
    assert live.held() == ("long", 2.0, "TX202612")
    decided = {pd.Timestamp(ctx.ts): ctx for ctx in live.trader._strategy.contexts}
    assert SWITCH not in decided
    assert SYMBOL in decided[AFTER].positions
    assert live.halts == ["Roll Incomplete"]


def test_a_flatten_requested_after_the_reset_keeps_the_series_flat() -> None:
    live = _holding()
    live.venue.outcomes["TXF202612"] = "rejected"
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)
    live.trader._account_lease_acquired = live.trader._lease_acquired = True
    live.trader.reset_halt()
    live.trader.request_flatten()
    live.poll(AT_SWITCH + pd.Timedelta(minutes=1), reconcile=True)
    live.poll(AT_SWITCH + pd.Timedelta(minutes=2))
    assert live.halts == ["Roll Incomplete", "Operator Flatten"]

    _reset(live, AT_SWITCH + pd.Timedelta(minutes=3))
    live.poll(AT_SWITCH + pd.Timedelta(minutes=4))

    assert live.placed()[1:] == ROLL
    assert live.held() is None


def test_a_decisions_exit_ends_before_the_rolls_close_so_the_close_owes_what_it_rolled() -> None:
    """The queue lets the exit end before the roll's close goes out, so the
    close leaves the series flat whichever fill comes last at the venue."""
    live = _holding({BEFORE: [_close(quantity=1.0)]})
    live.venue.outcomes["TXF202612"] = "rejected"

    live.poll(AT_SWITCH)

    assert live.placed()[1:] == [
        ("TXF202611", "sell", "reduce", 1.0),
        ("TXF202611", "sell", "close", 1.0),
        ("TXF202612", "buy", "open", 1.0),
    ]
    assert live.trader._owed_roll_opens == {SYMBOL: OwedRollOpen("long", 1.0)}
    _reset(live, AT_SWITCH + pd.Timedelta(minutes=1))
    live.poll(AT_SWITCH + pd.Timedelta(minutes=2))
    assert live.placed()[4:] == [("TXF202612", "buy", "open", 1.0)]
    assert live.held() == ("long", 1.0, "TX202612")


def test_a_partly_filled_roll_open_settles_what_the_roll_owed() -> None:
    """The part that filled holds the series: the halt names it, and nothing
    is owed or reopened."""
    live = _holding()
    live.venue.outcomes["TXF202612"] = 1.0

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)

    [halt] = exactly(live.alerts, "Roll Incomplete")
    assert "the ledger holds 1 long of TX202612" in halt["cause"]
    assert LEFT_FLAT not in halt["cause"]
    assert live.trader._owed_roll_opens == {}
    _reset(live, AT_SWITCH + pd.Timedelta(minutes=1))
    live.poll(AT_SWITCH + pd.Timedelta(minutes=2))
    assert live.placed()[1:] == ROLL
    assert live.held() == ("long", 1.0, "TX202612")


def test_a_flatten_supersedes_a_roll_close_whose_cancel_the_venue_has_not_confirmed() -> None:
    """A breach flattens while the roll's close works and the venue confirms
    no cancel; a halt that finds the book differs drops the flatten's exits,
    and the close then fills. The series stays flat after a reset."""
    venue = _WorkingVenue(lambda: datetime.now(UTC))
    live = _holding(venue=venue)
    venue.working.add("TXF202611")
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)
    assert live.placed()[1:] == [ROLL[0]]
    live.trader._flatten_account_and_halt(
        AT_SWITCH.to_pydatetime(),
        reason=REASON_DRAWDOWN_BREACH,
        title="Drawdown Breach",
        detail="max drawdown exceeded",
    )
    assert live.trader._pending_flatten is not None
    live.trader._halt_live(
        title="Periodic Position Reconciliation Mismatch",
        message="Local and broker positions differ for configured symbols",
        book_differs=True,
    )
    assert live.trader._pending_flatten is None

    venue.fill_working()
    live.poll(AT_SWITCH + pd.Timedelta(minutes=1))
    assert live.trader._active_orders == [] and live.held() is None
    _reset(live, AT_SWITCH + pd.Timedelta(minutes=2))
    live.poll(AT_SWITCH + pd.Timedelta(minutes=3))

    assert live.placed()[1:] == [ROLL[0]]
    assert live.trader._owed_roll_opens == {}


# ── Restarts ──────────────────────────────────────────────────────────────


def _restarted(live: _Live) -> _Live:
    """A new process on ``live``'s store and venue, at ``live``'s time."""
    live.store._leases.clear()  # the old process is gone
    return _Live(Scripted({}), venue=live.venue, store=live.store, now=live.now)


class _JsonStore(MemoryLiveStateStore):
    """Keeps each checkpoint as the JSON a database store writes."""

    def __init__(self) -> None:
        super().__init__(restart_durable_for_tests=True)

    def save(self, state, orders=()):
        super().save(LiveRuntimeState.from_dict(json.loads(json.dumps(state.to_dict()))), orders)


class _Crash(BaseException):
    """The process dies mid-call; no handler of the engine's catches it."""


class _DyingVenue(_Venue):
    """Takes and fills the order for ``die_on``, then the process dies before its answer."""

    die_on: str | None = None

    def place_order(self, signal: dict) -> dict:
        report = super().place_order(signal)
        if signal["symbol"] == self.die_on:
            self.die_on = None
            raise _Crash
        return report


def test_a_restart_before_the_switch_keeps_the_roll_and_drops_the_queued_entry() -> None:
    live = _holding({BEFORE: [_long(1.0)]}, store=_JsonStore())

    restarted = _restarted(live)

    assert _queued(restarted) == [
        ("TXF202611", "sell", "close", 2.0, True),
        ("TXF202612", "buy", "open", 2.0, True),
    ]
    restarted.poll(AT_SWITCH)
    assert restarted.placed()[1:] == ROLL
    assert restarted.held() == ("long", 2.0, "TX202612")


@pytest.mark.parametrize("leg", ["TXF202611", "TXF202612"])
def test_a_restart_after_a_leg_went_out_unanswered_finds_it_and_sends_nothing_twice(leg) -> None:
    venue = _DyingVenue(lambda: datetime.now(UTC))
    live = _holding(venue=venue, store=_JsonStore())
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2))
    venue.die_on = leg
    with pytest.raises(_Crash):
        live.poll(AT_SWITCH)

    restarted = _restarted(live)
    restarted.poll(AT_SWITCH + pd.Timedelta(seconds=10))
    restarted.poll(AT_SWITCH + pd.Timedelta(minutes=1), reconcile=True)

    assert restarted.placed()[1:] == ROLL
    assert venue.positions == {"TXF202611": 0.0, "TXF202612": 2.0}
    assert restarted.held() == ("long", 2.0, "TX202612")
    assert restarted.halts == []


@pytest.mark.parametrize("leg", ["TXF202611", "TXF202612"])
def test_a_restart_after_a_leg_the_venue_cannot_find_halts_without_resending(leg) -> None:
    venue = _DyingVenue(lambda: datetime.now(UTC))
    live = _holding(venue=venue, store=_JsonStore())
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2))
    venue.die_on = leg
    with pytest.raises(_Crash):
        live.poll(AT_SWITCH)
    sent = list(live.placed())
    venue.reports.clear()  # the venue no longer finds it

    restarted = _restarted(live)
    restarted.poll(AT_SWITCH + pd.Timedelta(seconds=10))

    assert restarted.placed() == sent
    assert restarted.halts[0] == "Ambiguous Restored Order"


class _Died(Exception):
    """The process ends here."""


def test_a_restart_between_the_legs_sends_the_open_from_a_flat_ledger() -> None:
    live = _holding()
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2))

    def die_before_the_open(tracked: TrackedOrder) -> bool:
        if tracked.request.position_effect == "open":
            raise _Died
        return False

    live.trader._halt_on_unfunded_roll = die_before_the_open  # type: ignore[method-assign]
    with pytest.raises(_Died):
        live.poll(AT_SWITCH)
    assert live.placed()[1:] == [ROLL[0]]

    restarted = _restarted(live)
    assert restarted.held() is None
    restarted.poll(AT_SWITCH + pd.Timedelta(seconds=10))

    assert restarted.placed()[1:] == ROLL
    assert restarted.held() == ("long", 2.0, "TX202612")
    assert restarted.halts == []
    assert not [
        event
        for event in restarted.runtime_events
        if event.event_type == "decision_skipped"
        and event.detail["reason"] == "planned_before_restart"
    ]


def test_a_restart_keeps_the_open_a_roll_owes() -> None:
    live = _holding(store=_JsonStore())
    live.venue.outcomes["TXF202612"] = "rejected"
    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)

    restarted = _restarted(live)
    _reset(restarted, AT_SWITCH + pd.Timedelta(minutes=1))
    restarted.poll(AT_SWITCH + pd.Timedelta(minutes=2))

    assert restarted.placed()[1:] == [*ROLL, ROLL[1]]
    assert restarted.held() == ("long", 2.0, "TX202612")


def test_a_checkpoint_owing_a_roll_open_off_the_series_step_is_refused() -> None:
    live = _Live(Scripted({}), store=_JsonStore())
    live.trader._owed_roll_opens[SYMBOL] = OwedRollOpen("long", 1.5)
    live.trader._persist_state()

    with pytest.raises(ValueError, match="off its step grid"):
        _restarted(live)


def test_a_checkpoint_owing_a_roll_open_to_a_series_it_holds_is_refused() -> None:
    live = _holding(store=_JsonStore())
    live.trader._owed_roll_opens[SYMBOL] = OwedRollOpen("long", 2.0)
    live.trader._persist_state()

    with pytest.raises(ValueError, match="owes a roll's open to \\['TXR1'\\]"):
        _restarted(live)


# ── Reconciliation ────────────────────────────────────────────────────────


def test_reconciliation_halts_on_a_position_in_another_month_than_the_ledger_holds() -> None:
    live = _holding()
    live.venue.positions["TXF202612"] = 1.0

    live.trader._last_reconciliation_at = None
    live.trader._maybe_reconcile_runtime()

    assert live.halts == ["Periodic Position Reconciliation Mismatch"]
    assert "TXF202612" in live.venue.position_reads


def test_reconciliation_halts_on_an_open_order_in_another_month() -> None:
    live = _holding()
    live.venue.open_orders["TXF202612"] = [{"id": "foreign", "clientOrderId": "x"}]

    live.trader._last_reconciliation_at = None
    live.trader._maybe_reconcile_runtime()

    assert live.halts == ["Orphan Broker Orders"]


def _reconciled(live: _Live) -> list[str]:
    live.venue.position_reads.clear()
    live.trader._last_reconciliation_at = None
    live.trader._maybe_reconcile_runtime()
    assert live.halts == []
    return sorted(set(live.venue.position_reads))


def test_reconciliation_reads_the_contract_held_and_the_one_scheduled() -> None:
    """Before the switch session the schedule's is the next month's; after
    the roll both are December's."""
    live = _holding()
    assert _reconciled(live) == ["TXF202611", "TXF202612"]

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)

    assert _reconciled(live) == ["TXF202612"]


# ── Wiring ────────────────────────────────────────────────────────────────


def test_a_live_rolled_series_needs_an_adapter_that_resolves_dated_contracts() -> None:
    class _AliasOnly(_Venue):
        dated_contract_symbol = None  # type: ignore[assignment]

    with pytest.raises(ValueError, match="declares no dated_contract_symbol"):
        _Live(Scripted({}), venue=_AliasOnly(lambda: datetime.now(UTC)))


def test_bars_off_the_schedule_halt_a_live_run() -> None:
    off = NOV_ROLLED.copy()
    off.loc[AFTER, "contract"] = "TX202611"

    live = _Live(Scripted({}), rolled=off)
    live.poll_after(*NOV[: NOV.get_loc(AFTER) + 1])

    assert live.halts == ["Contract Schedule Mismatch"]


def test_a_live_position_holds_the_contract_of_the_session_its_fill_counts_toward() -> None:
    instrument = _Live(Scripted({})).trader._instruments[SYMBOL]
    # 13:45 Taipei on the 16th closes the session before the switch.
    at_close = pd.Timestamp("2026-11-16 05:45", tz="UTC").to_pydatetime()

    assert instrument.held_contract(at_close) == "TX202611"
    assert instrument.held_contract(SWITCH.to_pydatetime()) == "TX202612"


def test_an_adapter_forwarding_its_methods_may_roll() -> None:
    class _Forwarding:
        def __init__(self, venue: _Venue) -> None:
            self._venue = venue

        def __getattr__(self, name: str):
            return getattr(self._venue, name)

    live = _Live(Scripted({}), venue=_Forwarding(_Venue(lambda: datetime.now(UTC))))  # type: ignore[arg-type]

    assert live.trader._executor.dated_venue_symbol(SYMBOL, "202612") == "TXF202612"


@pytest.mark.parametrize("resolved", ["", None, 7])
def test_a_dated_contract_must_resolve_to_a_venue_symbol(resolved) -> None:
    live = _Live(Scripted({}))
    live.venue.dated_contract_symbol = lambda *_args: resolved  # type: ignore[method-assign]
    executor = live.trader._executor

    with pytest.raises(ValueError, match="not a venue symbol"):
        executor.dated_venue_symbol(SYMBOL, "202701")


def test_a_roll_leg_is_a_market_order_on_its_dated_contract() -> None:
    executor = _Live(Scripted({})).trader._executor
    ts = datetime(2026, 11, 16, 7, tzinfo=UTC)

    request = executor.roll_request(
        SYMBOL,
        side="sell",
        quantity=2.0,
        position_effect="close",
        contract_month="202611",
        ts=ts,
        sequence=0,
    )

    assert (request.venue_symbol, request.contract_month, request.continuous_alias) == (
        "TXF202611",
        "202611",
        False,
    )
    assert (request.reason, request.order_type, request.group_id) == ("roll", "market", None)


def test_a_roll_leg_carries_no_group_so_no_group_rule_reaches_it() -> None:
    request = _Live(Scripted({})).trader._executor.roll_request(
        SYMBOL,
        side="buy",
        quantity=1.0,
        position_effect="open",
        contract_month="202612",
        ts=datetime(2026, 11, 16, 7, tzinfo=UTC),
        sequence=1,
    )
    request = replace(request, reference_price=DEC_PRICE)
    with pytest.raises(ValueError, match="in no group"):
        TrackedOrder(request=replace(request, group_id="pair"), roll=True)
    with pytest.raises(ValueError, match="only a roll's open leg"):
        TrackedOrder(request=request, roll_group_id="pair")


def test_the_rolled_position_keeps_its_group() -> None:
    """The strategy's later intents under the group still apply to it."""
    live = _holding({NOV[0]: [_long(group_id="pair")]})

    live.poll(_close_of(BEFORE) + pd.Timedelta(minutes=2), AT_SWITCH)

    assert live.trader._positions[SYMBOL].group_id == "pair"
    assert [event.group_id for event in live.position_events] == ["pair", "pair", "pair"]
