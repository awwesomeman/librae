"""A run restarted for a lost Shioaji session decides and fills as on time as one never lost.

A real LiveTrader, the real adapter and its bar stream run over a fake
session, under a supervisor that starts a new process ``RESTART`` after the
last one exits. The strategies decide at the TAIFEX day close less a minute
(13:44) and at the day open (08:45): in sim the 08:45 decision fills at the
08:45 bar's open, which is recorded once that bar is served, and live sends
the order at the decision.
"""

from __future__ import annotations

import sys
from collections.abc import Callable

import pandas as pd
import pytest
from librae import OrderIntent, Strategy
from librae.brokers.shioaji_adapter import ShioajiAdapter
from librae.brokers.shioaji_stream import ShioajiBarStream
from librae.core.run_config import AccountConfig, DecideAt, ExecutionPolicy, RiskPolicy
from librae.integrations import BrokerSessionLostError
from librae.live.state import MemoryLiveStateStore

from tests.brokers.test_shioaji_lost_session_run import Session, Venue, _sdk
from tests.brokers.test_shioaji_stream import (
    SESSION_NOT_ESTABLISHED,
    Clock,
    _taipei,
    _trade_each_minute,
)
from tests.engine.live_factories import _test_cfg, make_live_runner, make_live_trader

RESTART = pd.Timedelta(seconds=7)
BACKOFF = pd.Timedelta(minutes=1)  # Docker's longest wait between restarts
DAY_OPEN = "2026-11-05 08:45"
WHOLE_BAR = 3.0  # lots the exchange trades each minute


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setitem(sys.modules, "shioaji", _sdk())
    clock = Clock(monkeypatch)
    yield clock
    clock._stop()


class DyingSession(Session):
    """One login, every call of which raises an ``error()`` from ``dies_at`` on.

    Of ``_no_kbars``, only ``kbars()``: the SDK's lookups still answered on
    2026-12-07.
    """

    dies_at: pd.Timestamp | None = None
    error: Callable[[], Exception]

    def _dead(self) -> bool:
        return self.dies_at is not None and self.clock.now >= self.dies_at

    def _gate(self) -> None:
        if self._dead() and self.error is not _no_kbars:
            raise self.error()

    def kbars(self, **query):
        if self._dead():
            raise self.error()
        return super().kbars(**query)


def _no_transport() -> Exception:
    """What a session dead for an hour raised from every contract lookup."""
    return sys.modules["shioaji"].ShioajiValueError(SESSION_NOT_ESTABLISHED)


def _no_kbars() -> Exception:
    return sys.modules["shioaji"].ShioajiConnectionError(SESSION_NOT_ESTABLISHED)


def _no_login() -> Exception:
    return sys.modules["shioaji"].AuthError("Not authenticated")


class HoldOvernight(Strategy):
    """Buys at 13:44 and sells at 08:45, or, given a ``stop`` price, leaves the exit to it."""

    def __init__(self, stop: float | None = None) -> None:
        super().__init__()
        self.stop = stop

    def on_bar(self, ctx):
        if pd.Timestamp(ctx.decision_at).tz_convert("Asia/Taipei").hour == 13:
            return [OrderIntent(action="long", quantity=1.0, stop_price=self.stop)]
        return [OrderIntent(action="close")] if ctx.positions and self.stop is None else []


class BuyOnce(Strategy):
    def on_bar(self, ctx):
        return [] if ctx.positions else [OrderIntent(action="long", quantity=1.0)]


class Supervised:
    """Processes started one after another on one store, one venue and one clock."""

    def __init__(
        self,
        clock: Clock,
        *,
        start: str,
        until: str,
        strategy: Callable[[], Strategy] = HoldOvernight,
        dies: list[tuple[str, Callable[[], Exception]]],
        login_refused: tuple[str, str] | None = None,
        mode: str = "sim",
        kbars_lag: float = 0,
        price: Callable[[pd.Timestamp], float] = lambda minute: 20000.0 + minute.minute,
        idle: tuple[str, str] | None = None,
        on_poll: Callable[[Supervised], None] = lambda _run: None,
    ) -> None:
        """Process n's session dies at ``dies[n]``; those after the list live on.

        Logins fail between the two times of ``login_refused``, and the clock
        jumps over ``idle``.
        """
        self.clock, self.mode, self.strategy, self.price = clock, mode, strategy, price
        self.until = _taipei(until)
        self.dies, self.login_refused, self.idle = dies, login_refused, idle
        self.kbars_lag, self.on_poll = pd.Timedelta(seconds=kbars_lag), on_poll
        self.store = MemoryLiveStateStore(restart_durable_for_tests=mode == "live")
        self.venue = Venue()
        self.market = DyingSession(clock, self.venue)  # keeps the exchange's trades
        self.logins: list[str] = []
        self.exits: list[str] = []
        self.decided: list[tuple[str, str]] = []  # (when, the decision time)
        self.decided_volumes: list[float | None] = []  # of the bar each decision read
        self.fills: list[tuple[str, str, str, float]] = []  # (when, type, bar, price)
        clock.at(start)
        before = pd.Timestamp(start) - pd.Timedelta(minutes=1)
        _trade_each_minute(self.market, str(before - pd.Timedelta(minutes=15)), str(before))

    def _local(self) -> pd.Timestamp:
        return self.clock.now.tz_convert("Asia/Taipei").tz_localize(None)

    def _hhmmss(self) -> str:
        return self._local().strftime("%H:%M:%S")

    def _advance(self, by: pd.Timedelta) -> None:
        """Pass ``by``, the exchange trading at 1, 20 and 50 s into each day session
        minute and, to keep the runs short, the night session's last ones."""
        before = self._local()
        end = before + by
        for minute in pd.date_range(before.floor("min"), end, freq="min"):
            at = minute.strftime("%H:%M")
            if not ("08:45" <= at < "13:45" or "04:30" <= at < "05:00"):
                continue
            for second in (1, 20, 50):
                trade = minute + pd.Timedelta(seconds=second)
                if before < trade <= end:
                    self.market.trade(str(trade), self.price(minute), 1)
        self.clock.now += by

    def _login(self) -> DyingSession:
        if self.login_refused is not None:
            first, last = map(_taipei, self.login_refused)
            if first <= self.clock.now < last:
                raise ConnectionError("login: the broker is down")
        session = DyingSession(self.clock, self.venue)
        session.trades, session.totals = self.market.trades, self.market.totals
        session.kbars_lag = self.kbars_lag
        if len(self.logins) < len(self.dies):
            at, error = self.dies[len(self.logins)]
            session.dies_at, session.error = _taipei(at), error
        self.logins.append(self._hhmmss())
        return session

    def _process(self, session: DyingSession):
        adapter = ShioajiAdapter.__new__(ShioajiAdapter)
        adapter._api = session
        adapter._read_only = self.mode != "live"
        adapter._execution_environment = "paper"
        adapter._bar_stream = ShioajiBarStream(session, adapter._kbars_minutes)
        strategy = self.strategy()
        on_bar = strategy.on_bar

        def recorded(ctx):
            at = pd.Timestamp(ctx.decision_at).tz_convert("Asia/Taipei")
            self.decided.append((self._hhmmss(), at.strftime("%H:%M")))
            self.decided_volumes.append(ctx.bar.get("volume"))
            return on_bar(ctx)

        strategy.on_bar = recorded
        config = _test_cfg(
            mode=self.mode,
            symbols=["TXFR1"],
            market="tw_futures",
            data_source="shioaji",
            timeframe="M1",
            poll_seconds=6,
            risk=RiskPolicy(max_position_weight=1.0),
            account=AccountConfig(currency="TWD", initial_cash=10_000_000.0),
            execution=ExecutionPolicy(
                max_bar_volume_participation_rate=None,
                warmup_periods=5,
                decide_at=(
                    DecideAt(anchor="regular_close", offset_minutes=-1),
                    DecideAt(anchor="regular_open", offset_minutes=0),
                ),
            ),
            **({"reconciliation_interval_seconds": 300} if self.mode == "live" else {}),
        )
        shared = {
            "config": config,
            "fetcher": adapter,
            "state_store": self.store,
            "clock": lambda: self.clock.now.to_pydatetime(),
            "on_position_event": lambda event, _sequence: self.fills.append(
                (
                    self._hhmmss(),
                    event.event_type,
                    pd.Timestamp(event.ts).tz_convert("Asia/Taipei").strftime("%H:%M"),
                    event.price,
                )
            ),
        }
        self.trader = (
            make_live_trader(strategy, adapter, **shared)
            if self.mode == "live"
            else make_live_runner(strategy, feature_fn=lambda history: history, **shared)
        )
        self.trader.STALE_DATA_TOLERANCE_BARS = 2  # the engine's own, which the factories widen
        self.trader._sleep = self._sleep
        return self.trader

    def _sleep(self, seconds: float) -> None:
        self.on_poll(self)
        idle = None if self.idle is None else tuple(map(_taipei, self.idle))
        if idle is not None and idle[0] <= self.clock.now < idle[1]:
            self._advance(idle[1] - self.clock.now)
        else:
            self._advance(pd.Timedelta(seconds=max(seconds, 0.1)).round("ms"))
        if self.clock.now >= self.until:
            self.trader.stop()

    def run(self) -> Supervised:
        while self.clock.now < self.until:
            try:
                session = self._login()
            except ConnectionError:
                self._advance(BACKOFF)
                continue
            self.market = session
            try:
                self._process(session).run()
            except BrokerSessionLostError:
                self.exits.append(self._hhmmss())
                self._advance(RESTART)
        return self


OVERNIGHT = {
    "start": "2026-11-04 13:42:00",
    "until": "2026-11-05 08:47:10",
    "idle": ("2026-11-04 13:48", "2026-11-05 08:36"),
}
# Idle until just before a session lost in the break is.
BREAK = ("2026-11-04 13:48", "2026-11-05 07:44")


def _overnight(clock: Clock, dies: list, **kwargs) -> Supervised:
    return Supervised(clock, dies=dies, **{**OVERNIGHT, **kwargs}).run()


def _assert_sold_at_the_open(run: Supervised, *, by: str = "08:46:18") -> None:
    """Decided once at 08:45, and filled once at the 08:45 bar's open, recorded by ``by``."""
    assert [at for _, at in run.decided] == ["13:44", "08:45"]
    assert run.decided_volumes == [WHOLE_BAR] * 2
    assert [fill[1:] for fill in run.fills] == [
        ("open", "13:44", 20044.0),
        ("close", "08:45", 20045.0),
    ]
    assert "08:46:00" <= run.fills[-1][0] <= by


def test_a_run_never_lost_fills_as_the_open_bar_closes(clock):
    run = _overnight(clock, [])

    assert run.exits == []
    _assert_sold_at_the_open(run, by="08:46:06")


def test_a_session_lost_in_the_break_is_replaced_before_the_open(clock):
    run = _overnight(clock, [("2026-11-05 07:45:17", _no_transport)], idle=BREAK)

    assert len(run.logins) == 2
    assert "08:25:00" <= run.logins[1] <= "08:26:00", "not at once: the broker may be down"
    assert run.decided[-1][0] <= "08:45:06"
    _assert_sold_at_the_open(run, by="08:46:06")


@pytest.mark.parametrize(
    ("dies_at", "kbars_lag"),
    [
        ("08:44:50", 0),  # seconds before the decision
        ("08:45:00", 3),  # at it
        ("08:45:30", 3),
        ("08:45:47", 0),  # the new subscription starts in the bar's last two seconds
    ],
)
def test_a_session_lost_around_the_open_costs_the_restart_and_no_bar(clock, dies_at, kbars_lag):
    run = _overnight(clock, [(f"2026-11-05 {dies_at}", _no_login)], kbars_lag=kbars_lag)

    assert len(run.logins) == 2
    _assert_sold_at_the_open(run)


@pytest.mark.parametrize(
    ("dies_at", "kbars_lag"), [("13:43:30", 0), ("13:43:46", 3), ("13:43:52", 3), ("13:44:00", 0)]
)
def test_a_session_lost_before_the_close_decision_still_decides_it(clock, dies_at, kbars_lag):
    run = _overnight(
        clock,
        [(f"2026-11-04 {dies_at}", _no_login)],
        kbars_lag=kbars_lag,
        start="2026-11-04 13:30:00",
        until="2026-11-04 13:46:20",
        idle=("2026-11-04 13:31", "2026-11-04 13:41"),
    )

    assert len(run.logins) == 2
    assert [at for _, at in run.decided] == ["13:44"]
    assert run.decided_volumes == [WHOLE_BAR]
    assert run.decided[0][0] <= "13:44:18", "before the market closes at 13:45"
    assert [fill[1:] for fill in run.fills] == [("open", "13:44", 20044.0)]
    assert "13:46:00" <= run.fills[0][0] <= "13:46:06", "as the last bar settles"


def test_logins_refused_until_after_the_open_decide_once(clock):
    run = _overnight(
        clock,
        [("2026-11-05 07:45:17", _no_transport)],
        idle=BREAK,
        login_refused=("2026-11-05 07:45", "2026-11-05 08:45:10"),
    )

    assert len(run.logins) == 2
    _assert_sold_at_the_open(run)


@pytest.mark.parametrize("error", [_no_transport, _no_kbars])
def test_a_new_login_that_is_dead_too_is_replaced_before_the_open(clock, error):
    run = _overnight(
        clock,
        [("2026-11-05 07:45:17", _no_transport), ("2026-11-05 08:25:00", error)],
        idle=BREAK,
    )

    assert len(run.logins) == 3
    assert run.logins[-1] < "08:42:00"
    assert run.decided[-1][0] <= "08:45:06"
    _assert_sold_at_the_open(run, by="08:46:06")


def test_a_stop_gapped_through_at_the_open_fills_once_after_the_restart(clock):
    run = _overnight(
        clock,
        [("2026-11-05 07:45:17", _no_transport)],
        idle=BREAK,
        strategy=lambda: HoldOvernight(stop=19950.0),
        price=lambda minute: 19000.0 if minute >= pd.Timestamp(DAY_OPEN) else 20000.0,
    )

    assert [fill[1:] for fill in run.fills] == [
        ("open", "13:44", 20000.0),
        ("close", "08:45", 19000.0),
    ]
    assert run.fills[-1][0] <= "08:46:06"


LIVE = {
    "mode": "live",
    "strategy": BuyOnce,
    "start": "2026-11-05 04:57:00",
    "until": "2026-11-05 08:47:10",
    "idle": ("2026-11-05 05:03", "2026-11-05 08:09"),
}


@pytest.mark.parametrize(
    ("dies_at", "error", "sent_by"),
    [
        ("08:10:17", _no_transport, "08:45:06"),
        ("08:44:50", _no_login, "08:45:12"),
        ("08:45:00", _no_login, "08:45:13"),
    ],
)
def test_live_sends_the_open_order_once_after_the_restart(clock, dies_at, error, sent_by):
    """Only for a loss short of halting the run before the restart.

    One that leaves ``RECONCILIATION_UNAVAILABLE_HALT_ROUNDS`` reconciliations
    in a row unanswered halts a live run first, and it then sends nothing at
    the open. Every 300 s here, that takes half an hour, so a session lost
    before about 07:55 is not covered; 08:10:17 is not such a loss.
    """
    run = Supervised(clock, dies=[(f"2026-11-05 {dies_at}", error)], **LIVE).run()

    assert len(run.logins) == 2
    assert len(run.venue.placed_at) == 1
    assert "08:45:00" <= run.venue.placed_at[0] <= sent_by
    assert not run.trader._halted


@pytest.mark.parametrize("dies_at", ["13:43:30", "13:43:52", "13:44:00"])
def test_live_sends_the_close_order_once_before_the_market_closes(clock, dies_at):
    run = Supervised(
        clock,
        mode="live",
        strategy=BuyOnce,
        dies=[(f"2026-11-04 {dies_at}", _no_login)],
        kbars_lag=3,
        start="2026-11-04 13:30:00",
        until="2026-11-04 13:46:20",
        idle=("2026-11-04 13:31", "2026-11-04 13:41"),
    ).run()

    assert len(run.logins) == 2
    assert run.decided_volumes == [WHOLE_BAR]
    assert len(run.venue.placed_at) == 1
    assert "13:44:00" <= run.venue.placed_at[0] <= "13:44:18"


def test_a_halt_before_the_restart_still_holds_at_the_open(clock):
    def halt(run: Supervised) -> None:
        if len(run.logins) == 1 and not run.trader._halted:
            run.trader.request_halt("operator")

    run = Supervised(
        clock, dies=[("2026-11-05 08:10:17", _no_transport)], on_poll=halt, **LIVE
    ).run()

    assert len(run.logins) == 2
    assert run.trader._halted
    assert run.venue.placed_at == []
