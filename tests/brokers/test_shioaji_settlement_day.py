"""A live MXFR1 poll on a final settlement day reads the new near month from 13:30.

The expiring month (MXFL6, 202612) stops trading at 13:30 on 2026-12-16; the
new near month (MXFA7) trades to 13:45. The fake venue behaves as Shioaji did
that day: the SDK's alias still names the expiring month after its last trade
(at a 13:48 login), until ``alias_moves_at``; kbars() of the alias answers the
expiring month's minutes, ending at 13:29, both before and after the alias
moves (seeds at 13:48 and 13:55); ticks and kbars() of a dated contract are
that contract's.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pandas as pd
import pytest
from librae.brokers.shioaji_adapter import ShioajiAdapter
from librae.brokers.shioaji_stream import ShioajiBarStream
from librae.core.run_config import AccountConfig, RiskPolicy
from librae.live.state import MemoryLiveStateStore

from tests.brokers.test_shioaji_lost_session_run import Session, Venue, _sdk
from tests.brokers.test_shioaji_stream import Clock, FakeSession, _taipei
from tests.engine.live_factories import _HoldStrategy, _test_cfg, capture_alerts, make_live_trader

EXPIRING, NEW = "MXFL6", "MXFA7"
MONTHS = {EXPIRING: "202612", NEW: "202701"}


class SettlementVenue(FakeSession):
    """MXFR1 and its two months around the 202612 expiry."""

    def __init__(self, clock: Clock) -> None:
        super().__init__(clock)
        self.alias_moves_at = _taipei("2026-12-16 13:55")
        self.contracts = SimpleNamespace(get=self._lookup, info=lambda contract: contract)

    def _lookup(self, symbol):
        if self.lookup_error is not None:
            raise self.lookup_error
        limits = {"limit_up": 26000.0, "limit_down": 20000.0}
        if symbol == "MXFR1":
            target = EXPIRING if self.clock.now < self.alias_moves_at else NEW
            return SimpleNamespace(security_type="FUT", code=symbol, target_code=target, **limits)
        if symbol in MONTHS:
            return SimpleNamespace(
                security_type="FUT",
                code=symbol,
                target_code="",
                delivery_month=MONTHS[symbol],
                **limits,
            )
        return None

    def kbars(self, *, contract, start, end):
        if contract.code == "MXFR1":
            contract = SimpleNamespace(code=EXPIRING, target_code="")
        return super().kbars(contract=contract, start=start, end=end)

    def trade_minute(self, minute: pd.Timestamp) -> None:
        """Each month's trades in ``minute``, while it trades."""
        day_break = pd.Timestamp("2026-12-16 13:45") <= minute < pd.Timestamp("2026-12-16 15:00")
        morning_break = (
            pd.Timestamp("2026-12-16 05:00") <= minute < pd.Timestamp("2026-12-16 08:45")
        )
        if day_break or morning_break:
            return
        for code, price in ((EXPIRING, 22000.0), (NEW, 22100.0)):
            if code == EXPIRING and minute >= pd.Timestamp("2026-12-16 13:30"):
                continue
            self.trade(str(minute + pd.Timedelta(seconds=20)), price + minute.minute, 1, code=code)
            self.trade(
                str(minute + pd.Timedelta(seconds=50)), price + minute.minute - 1, 2, code=code
            )

    def trade_until(self, first: str, last: str) -> None:
        for minute in pd.date_range(first, last, freq="min"):
            self.trade_minute(minute)


@pytest.fixture
def clock(monkeypatch):
    clock = Clock(monkeypatch)
    yield clock
    clock._stop()


def _adapter(session) -> ShioajiAdapter:
    adapter = ShioajiAdapter.__new__(ShioajiAdapter)
    adapter._api = session
    adapter._read_only = True
    adapter._bar_stream = ShioajiBarStream(session, adapter._kbars_minutes)
    return adapter


def _poll(adapter, clock, at: str) -> pd.DataFrame:
    clock.at(f"2026-12-16 {at}")
    bars = adapter.fetch_ohlcv("MXFR1", "1m", limit=30, continuous_alias=True, drop_incomplete=True)
    bars.index = (
        pd.to_datetime(bars.pop("ts"), utc=True).dt.tz_convert("Asia/Taipei").dt.strftime("%H:%M")
    )
    return bars


def _new_month_closes() -> list[float]:
    return [22100.0 + minute - 1 for minute in range(30, 45)]


@pytest.mark.parametrize("restart", ["13:48:05", "13:56:05"])
def test_a_poll_started_after_the_expiry_reads_the_new_month(clock, restart):
    """Whether or not the SDK's alias has moved on yet."""
    session = SettlementVenue(clock)
    session.trade_until("2026-12-15 15:00", "2026-12-16 13:44")
    adapter = _adapter(session)

    bars = _poll(adapter, clock, restart)

    assert bars.index[-1] == "13:44"
    assert bars.loc["13:30":"13:44", "close"].tolist() == _new_month_closes()
    assert session.calls == [("subscribe", NEW)]


def test_a_stream_running_through_the_expiry_moves_to_the_new_month(clock):
    session = SettlementVenue(clock)
    session.trade_until("2026-12-15 15:00", "2026-12-16 13:14")
    adapter = _adapter(session)
    _poll(adapter, clock, "13:15:05")
    for minute in pd.date_range("2026-12-16 13:15", "2026-12-16 13:24", freq="min"):
        session.trade_minute(minute)
        _poll(adapter, clock, (minute + pd.Timedelta(minutes=1, seconds=5)).strftime("%H:%M:%S"))

    newest = {}
    for minute in pd.date_range("2026-12-16 13:25", "2026-12-16 14:10", freq="min"):
        session.trade_minute(minute)
        at = (minute + pd.Timedelta(minutes=1, seconds=5)).strftime("%H:%M:%S")
        newest[at] = _poll(adapter, clock, at).index[-1]

    # The engine's staleness check holds a bar due two minutes after the
    # next one closes: four after it starts, up to the day's last.
    late = {
        at: bar
        for at, bar in newest.items()
        if pd.Timestamp(at) - pd.Timestamp(bar) > pd.Timedelta(minutes=4)
        and not (at > "13:48" and bar == "13:44")
    }
    assert late == {}
    assert newest["14:10:05"] == "13:44"
    bars = _poll(adapter, clock, "14:30:05")
    assert bars.loc["13:30":"13:44", "close"].tolist() == _new_month_closes()
    assert session.calls == [
        ("subscribe", EXPIRING),
        ("unsubscribe", EXPIRING),
        ("subscribe", NEW),
    ]


def test_an_alias_short_of_its_month_s_expiry_follows_the_sdk(clock):
    """Before 13:30 the alias's own target is polled."""
    session = SettlementVenue(clock)
    session.trade_until("2026-12-15 15:00", "2026-12-16 13:28")

    bars = _poll(_adapter(session), clock, "13:29:55")

    assert bars.index[-1] == "13:27"
    assert bars.loc["13:27", "close"] == 22000.0 + 27 - 1
    assert session.calls == [("subscribe", EXPIRING)]


# ── In a live run ─────────────────────────────────────────────────────────


class SettlementSession(Session, SettlementVenue):
    """One login to the settlement-day venue, with the reads a live run makes."""


@pytest.fixture
def run_clock(monkeypatch):
    monkeypatch.setitem(sys.modules, "shioaji", _sdk())
    clock = Clock(monkeypatch)
    yield clock
    clock._stop()


@pytest.mark.parametrize("start", ["2026-12-16 13:20", "2026-12-16 13:48"])
def test_no_stale_data_across_the_expiry_and_the_day_break(run_clock, start):
    """A run through 13:30 and one restarted after it decide on 13:44 and wait quietly for 15:00."""
    clock = run_clock
    clock.at(start)
    session = SettlementSession(clock, Venue())
    adapter = _adapter(session)
    adapter._read_only = False
    adapter._execution_environment = "paper"
    session.trade_until("2026-12-15 15:00", str(pd.Timestamp(start) - pd.Timedelta(minutes=1)))
    config = _test_cfg(
        mode="live",
        symbols=["MXFR1"],
        market="tw_futures",
        data_source="shioaji",
        timeframe="M1",
        poll_seconds=30,
        reconciliation_interval_seconds=300,
        risk=RiskPolicy(max_position_weight=1.0),
        account=AccountConfig(currency="TWD", initial_cash=10_000_000.0),
    )
    trader = make_live_trader(
        _HoldStrategy(),
        adapter,
        config=config,
        clock=lambda: clock.now.to_pydatetime(),
        fetcher=adapter,
        state_store=MemoryLiveStateStore(restart_durable_for_tests=True),
    )
    trader.STALE_DATA_TOLERANCE_BARS = 2  # the engine's own, which the factory widens
    alerts = capture_alerts(trader, audience=None)

    def sleep(seconds: float) -> None:
        before = clock.now.tz_convert("Asia/Taipei").tz_localize(None).floor("min")
        clock.now += pd.Timedelta(seconds=max(seconds, 1.0)).ceil("s")
        now = clock.now.tz_convert("Asia/Taipei").tz_localize(None).floor("min")
        for minute in pd.date_range(before, now, freq="min", inclusive="left"):
            session.trade_minute(minute)

    trader._sleep = sleep
    trader.run(max_iterations=400)

    assert clock.now > _taipei("2026-12-16 15:01")
    assert {alert["name"] for alert in alerts} & {"Stale Data", "Market Data Not Ready"} == set()
    decided = pd.Timestamp(trader._last_bar_ts["MXFR1"]).tz_convert("Asia/Taipei")
    assert decided >= pd.Timestamp("2026-12-16 15:00", tz="Asia/Taipei")
