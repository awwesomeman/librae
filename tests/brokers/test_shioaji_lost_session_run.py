"""A live run whose Shioaji session ends under it exits for a new login, and does not halt.

A real LiveTrader drives a real ShioajiAdapter, its reads and its bar
stream, over a fake session. A logout makes every call raise ``AuthError``,
as the simulation venue did after a logout.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pandas as pd
import pytest
from librae import OrderIntent, Strategy
from librae.brokers.shioaji_adapter import ShioajiAdapter
from librae.brokers.shioaji_stream import ShioajiBarStream
from librae.core.run_config import AccountConfig, RiskPolicy
from librae.integrations import BrokerSessionLostError
from librae.live.state import MemoryLiveStateStore

from tests.brokers.test_shioaji_stream import Clock, FakeSession, _taipei, _trade_each_minute
from tests.engine.live_factories import _HoldStrategy, _test_cfg, capture_alerts, make_live_trader


class ShioajiError(Exception):
    pass


class AuthError(ShioajiError):
    pass


def _sdk() -> SimpleNamespace:
    """The shioaji names the adapter reads, its errors shaped as the SDK declares them."""
    sdk = SimpleNamespace(ShioajiError=ShioajiError, AuthError=AuthError)
    sdk.TokenError = type("TokenError", (AuthError,), {})
    for name, bases in {
        "SystemMaintenance": (ShioajiError,),
        "ShioajiConnectionError": (ShioajiError, ConnectionError),
        "ShioajiTimeoutError": (ShioajiError, TimeoutError),
        "ShioajiValueError": (ShioajiError, ValueError),
    }.items():
        setattr(sdk, name, type(name, bases, {}))
    sdk.Action = SimpleNamespace(Buy="Buy", Sell="Sell")
    sdk.FuturesPriceType = SimpleNamespace(LMT="LMT", MKT="MKT")
    sdk.StockPriceType = SimpleNamespace(LMT="LMT", MKT="MKT")
    sdk.OrderType = SimpleNamespace(ROD="ROD", IOC="IOC", FOK="FOK")
    sdk.FuturesOrder = lambda **kw: SimpleNamespace(**kw)
    sdk.StockOrder = lambda **kw: SimpleNamespace(**kw)
    return sdk


class Venue:
    """What outlives a process: the orders resting at the venue."""

    def __init__(self) -> None:
        self.trades: list[SimpleNamespace] = []
        self.placed_at: list[str] = []


class Session(FakeSession):
    """One login. A logout makes every call raise AuthError; a placement may cause one."""

    def __init__(self, clock: Clock, venue: Venue, *, lose_on_place: bool = False) -> None:
        super().__init__(clock)
        self.venue = venue
        self.lose_on_place = lose_on_place
        self.logged_in = True
        self.contract.limit_up = 22000.0
        self.contract.limit_down = 18000.0
        self.futopt_account = SimpleNamespace(account_id="paper")
        self.stock_account = None

    def _gate(self) -> None:
        if not self.logged_in:
            raise AuthError("Not authenticated")

    def _lookup(self, symbol):
        self._gate()
        return super()._lookup(symbol)

    def kbars(self, **query):
        self._gate()
        return super().kbars(**query)

    def subscribe(self, contract, quote_type):
        self._gate()
        return super().subscribe(contract, quote_type)

    def list_positions(self, account=None):
        self._gate()
        return []

    def update_status(self, account=None, *, trade=None):
        self._gate()

    def list_trades(self):
        self._gate()
        return list(self.venue.trades)

    def margin(self):
        self._gate()
        return SimpleNamespace(equity=10_000_000.0, available_margin=10_000_000.0)

    def place_order(self, contract, order):
        self._gate()
        self.venue.placed_at.append(_hhmmss(self.clock))
        order.id = f"ord{len(self.venue.trades) + 1}"
        trade = SimpleNamespace(
            contract=SimpleNamespace(code="TXFK6"),
            order=order,
            status=SimpleNamespace(
                id=order.id,
                status="Submitted",
                order_quantity=order.quantity,
                deal_quantity=0,
                deals=[],
            ),
        )
        self.venue.trades.append(trade)
        if self.lose_on_place:
            # The order rests at the venue, but the call that sent it raises.
            self.logged_in = False
            raise AuthError("Not authenticated")
        return trade


class BuyOnce(Strategy):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def on_bar(self, ctx):
        self.calls += 1
        return (
            [OrderIntent(action="long", symbol=ctx.symbol, quantity=1.0)] if self.calls == 3 else []
        )


def _hhmmss(clock: Clock) -> str:
    return clock.now.tz_convert("Asia/Taipei").strftime("%H:%M:%S")


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setitem(sys.modules, "shioaji", _sdk())
    clock = Clock(monkeypatch)
    yield clock
    clock._stop()


def _process(
    clock: Clock,
    venue: Venue,
    store: MemoryLiveStateStore,
    *,
    login: str,
    start: str,
    interval: int,
    logout: str | None = None,
    strategy: Strategy | None = None,
    lose_on_place: bool = False,
):
    """A process that logged in at ``login`` and runs from ``start``, its session ending at ``logout``."""
    clock.at(login)
    session = Session(clock, venue, lose_on_place=lose_on_place)
    adapter = ShioajiAdapter.__new__(ShioajiAdapter)
    adapter._api = session
    adapter._read_only = False
    adapter._execution_environment = "paper"
    adapter._bar_stream = ShioajiBarStream(session, adapter._kbars_minutes)
    clock.at(start)
    _trade_each_minute(session, "2026-11-04 15:00", "2026-11-05 04:59")
    _trade_each_minute(session, "2026-11-05 08:45", min(start, "2026-11-05 13:44"))
    config = _test_cfg(
        mode="live",
        symbols=["TXFR1"],
        market="tw_futures",
        data_source="shioaji",
        timeframe="M1",
        poll_seconds=30,
        reconciliation_interval_seconds=interval,
        risk=RiskPolicy(max_position_weight=1.0),
        account=AccountConfig(currency="TWD", initial_cash=10_000_000.0),
    )
    trader = make_live_trader(
        strategy or _HoldStrategy(),
        adapter,
        config=config,
        state_store=store,
        clock=lambda: clock.now.to_pydatetime(),
        fetcher=adapter,
    )
    alerts = capture_alerts(trader)
    ends = None if logout is None else _taipei(logout)

    def sleep(seconds: float) -> None:
        before = clock.now
        clock.now += pd.Timedelta(seconds=max(seconds, 1.0)).ceil("s")
        if ends is not None and before < ends <= clock.now:
            session.logged_in = False
        if session.logged_in:
            minute = clock.now.tz_convert("Asia/Taipei").tz_localize(None).floor("min")
            last = str(minute - pd.Timedelta(minutes=1))
            _trade_each_minute(session, last, last)

    trader._sleep = sleep
    return trader, session, alerts


def _names(alerts: list[dict]) -> set[str]:
    return {alert["name"] for alert in alerts}


@pytest.mark.parametrize(
    ("start", "logout", "interval", "ends_by"),
    [
        # In session the bar feed's next poll finds it.
        ("2026-11-05 09:30", "2026-11-05 10:00", 60, "10:00:30"),
        ("2026-11-05 09:30", "2026-11-05 10:00", 300, "10:00:30"),
        # Between the day close (13:45) and the night open (15:00), and in the
        # morning break, the next reconciliation round does.
        ("2026-11-05 13:30", "2026-11-05 13:50", 60, "13:51:00"),
        ("2026-11-05 13:30", "2026-11-05 13:50", 300, "13:55:00"),
        ("2026-11-05 04:30", "2026-11-05 05:10", 300, "05:15:00"),
    ],
)
def test_a_lost_session_ends_the_run_without_halting(clock, start, logout, interval, ends_by):
    store = MemoryLiveStateStore(restart_durable_for_tests=True)
    trader, _, alerts = _process(
        clock, Venue(), store, login=start, start=start, interval=interval, logout=logout
    )

    with pytest.raises(BrokerSessionLostError, match="AuthError: Not authenticated"):
        trader.run(max_iterations=600)

    assert _hhmmss(clock) <= ends_by
    assert not trader._halted
    assert "Broker Session Lost" in _names(alerts)
    assert "Halted" not in _names(alerts)


def test_the_new_login_outside_the_sessions_runs_on(clock):
    venue = Venue()
    store = MemoryLiveStateStore(restart_durable_for_tests=True)
    trader, _, _ = _process(
        clock,
        venue,
        store,
        login="2026-11-05 13:30",
        start="2026-11-05 13:30",
        interval=300,
        logout="2026-11-05 13:50",
    )
    with pytest.raises(BrokerSessionLostError):
        trader.run(max_iterations=600)
    restart = (
        (clock.now + pd.Timedelta(minutes=1)).tz_convert("Asia/Taipei").tz_localize(None).floor("s")
    )

    trader, session, alerts = _process(
        clock, venue, store, login=str(restart), start=str(restart), interval=300
    )
    trader.run(max_iterations=60)

    assert session.logged_in
    assert not trader._halted
    assert not _names(alerts) & {"Halted", "Broker Session Lost", "Startup Failed"}


def test_an_order_whose_placement_lost_the_session_is_found_by_the_new_login(clock):
    """The order rested at the venue, so the run looks it up rather than send it again."""
    venue = Venue()
    store = MemoryLiveStateStore(restart_durable_for_tests=True)
    trader, _, alerts = _process(
        clock,
        venue,
        store,
        login="2026-11-05 09:00",
        start="2026-11-05 09:30",
        interval=60,
        strategy=BuyOnce(),
        lose_on_place=True,
    )

    with pytest.raises(BrokerSessionLostError, match="AuthError: Not authenticated"):
        trader.run(max_iterations=120)

    assert venue.placed_at == [_hhmmss(clock)], "it exits in the cycle the placement failed"
    assert not trader._halted
    assert "Halted" not in _names(alerts)

    restart = (
        (clock.now + pd.Timedelta(minutes=1)).tz_convert("Asia/Taipei").tz_localize(None).floor("s")
    )
    trader, _, alerts = _process(
        clock, venue, store, login=str(restart), start=str(restart), interval=60
    )
    trader.run(max_iterations=4)

    assert len(venue.placed_at) == 1, "not sent again"
    assert [tracked.order_id for tracked in trader._active_orders] == ["ord1"]
    assert not trader._halted
