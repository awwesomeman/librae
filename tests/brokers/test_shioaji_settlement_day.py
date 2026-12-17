"""A live MXFR1 poll reads as the venue's stored R1 across a final settlement.

The expiring month (MXFL6, 202612) stops trading at 13:30 on its last trading
day, 2026-12-16; the new near month (MXFA7) trades to 13:45. Stored R1
minutes are the expiring month's through 13:29 and the new month's from
13:30. The fake venue behaves as Shioaji did that day: the SDK's alias still
names the expiring month after its last trade (at a 13:48 login), until
``alias_moves_at``; kbars() of the alias answers the expiring month through
13:29 and nothing of the new month before the night session, both before and
after the alias moves (seeds at 13:48 and 13:55); ticks and kbars() of a
dated contract are that contract's.
"""

from __future__ import annotations

import sys
from datetime import time
from types import SimpleNamespace

import pandas as pd
import pytest
from librae.brokers.shioaji_adapter import ShioajiAdapter
from librae.brokers.shioaji_stream import _SESSION_LOST_AFTER_NS, ShioajiBarStream
from librae.core.run_config import AccountConfig, RiskPolicy
from librae.integrations import BrokerSessionLostError
from librae.live.state import MemoryLiveStateStore

from tests.brokers.test_shioaji_lost_session_run import Session, Venue, _sdk
from tests.brokers.test_shioaji_stream import (
    Clock,
    FakeConnectionError,
    FakeSession,
    _taipei,
)
from tests.engine.live_factories import _HoldStrategy, _test_cfg, capture_alerts, make_live_trader

EXPIRING, NEW = "MXFL6", "MXFA7"
MONTHS = {EXPIRING: "202612", NEW: "202701"}
OLD_PRICE, NEW_PRICE = 22000.0, 22100.0


class SettlementVenue(FakeSession):
    """MXFR1 and its two months around the 202612 expiry at ``expiry``."""

    def __init__(self, clock: Clock, expiry: str = "2026-12-16 13:30") -> None:
        super().__init__(clock)
        self.expiry = pd.Timestamp(expiry)
        self.alias_moves_at = _taipei(str(self.expiry + pd.Timedelta(minutes=25)))
        self.failing_lookups: dict[str, Exception] = {}
        self.answering_empty: set[str] = set()  # codes whose kbars() come back empty
        self.contracts = SimpleNamespace(get=self._lookup, info=lambda contract: contract)

    def _lookup(self, symbol):
        if self.lookup_error is not None:
            raise self.lookup_error
        if symbol in self.failing_lookups:
            raise self.failing_lookups[symbol]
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
        if contract.code in self.answering_empty:
            return {column: [] for column in ("ts", "Open", "High", "Low", "Close", "Volume")}
        if contract.code != "MXFR1":
            return super().kbars(contract=contract, start=start, end=end)
        night = self.expiry.normalize() + pd.Timedelta(hours=15)
        answer = {}
        for code, kept in (
            (EXPIRING, lambda stamp: stamp <= self.expiry),
            (NEW, lambda stamp: stamp > night),
        ):
            part = super().kbars(
                contract=SimpleNamespace(code=code, target_code=""), start=start, end=end
            )
            rows = [i for i, ts in enumerate(part["ts"]) if kept(pd.Timestamp(ts))]
            for column, values in part.items():
                answer.setdefault(column, []).extend(values[i] for i in rows)
        return answer

    def trade_minute(self, minute: pd.Timestamp) -> None:
        """Each month's trades in ``minute``, while it trades."""
        at = minute.time()
        if not (time(8, 45) <= at < time(13, 45) or at >= time(15) or at < time(5)):
            return
        for code, price in ((EXPIRING, OLD_PRICE), (NEW, NEW_PRICE)):
            if code == EXPIRING and minute >= self.expiry:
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


def _poll(adapter, clock, at: str, *, day: str = "2026-12-16", limit: int = 30) -> pd.DataFrame:
    """A live poll at ``at`` on ``day``, indexed by Taipei bar start."""
    clock.at(f"{day} {at}")
    bars = adapter.fetch_ohlcv(
        "MXFR1", "1m", limit=limit, continuous_alias=True, drop_incomplete=True
    )
    bars.index = pd.to_datetime(bars.pop("ts"), utc=True).dt.tz_convert("Asia/Taipei")
    bars.index = bars.index.strftime("%m-%d %H:%M" if limit > 30 else "%H:%M")
    return bars


def _closes(price: float, first: int, last: int) -> list[float]:
    return [price + minute - 1 for minute in range(first, last + 1)]


@pytest.mark.parametrize("restart", ["13:48:05", "13:56:05"])
def test_a_poll_started_after_the_expiry_reads_each_month_on_its_side(clock, restart):
    """Whether or not the SDK's alias has moved on yet."""
    session = SettlementVenue(clock)
    session.trade_until("2026-12-15 15:00", "2026-12-16 13:44")
    adapter = _adapter(session)

    bars = _poll(adapter, clock, restart)

    assert bars.index[-1] == "13:44"
    assert bars.loc["13:20":"13:29", "close"].tolist() == _closes(OLD_PRICE, 20, 29)
    assert bars.loc["13:30":"13:44", "close"].tolist() == _closes(NEW_PRICE, 30, 44)
    assert session.calls == [("subscribe", NEW)]


def test_a_stream_running_through_the_expiry_moves_to_the_new_month(clock):
    session = SettlementVenue(clock)
    session.trade_until("2026-12-15 15:00", "2026-12-16 13:14")
    adapter = _adapter(session)
    _poll(adapter, clock, "13:15:05")
    for minute in pd.date_range("2026-12-16 13:15", "2026-12-16 13:24", freq="min"):
        session.trade_minute(minute)
        _poll(adapter, clock, (minute + pd.Timedelta(minutes=1, seconds=5)).strftime("%H:%M:%S"))
    served = _poll(adapter, clock, "13:25:05")

    newest = {}
    for minute in pd.date_range("2026-12-16 13:25", "2026-12-16 14:10", freq="min"):
        session.trade_minute(minute)
        at = (minute + pd.Timedelta(minutes=1, seconds=5)).strftime("%H:%M:%S")
        bars = _poll(adapter, clock, at)
        newest[at] = bars.index[-1]
        served = pd.concat([served, bars.loc[~bars.index.isin(served.index)]])
        # A bar once served is never served otherwise.
        pd.testing.assert_frame_equal(bars, served.loc[bars.index])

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
    assert bars.loc["13:20":"13:29", "close"].tolist() == _closes(OLD_PRICE, 20, 29)
    assert bars.loc["13:30":"13:44", "close"].tolist() == _closes(NEW_PRICE, 30, 44)
    assert session.calls == [
        ("subscribe", EXPIRING),
        ("unsubscribe", EXPIRING),
        ("subscribe", NEW),
    ]


@pytest.mark.parametrize("empty", ["MXFR1", NEW])
def test_a_refill_with_one_side_empty_settles_nothing(clock, empty):
    """An empty half is unanswered: the minutes it would replace stay, and
    the next query settles them."""
    session = SettlementVenue(clock)
    session.trade_until("2026-12-15 15:00", "2026-12-16 13:44")
    adapter = _adapter(session)
    _poll(adapter, clock, "13:40:05")
    session.answering_empty.add(empty)

    with pytest.raises(RuntimeError, match=f"kbars\\(\\) of {empty} came back empty"):
        _poll(adapter, clock, "13:46:05")
    session.answering_empty.clear()
    bars = _poll(adapter, clock, "14:00:05")

    assert bars.loc["13:20":"13:29", "close"].tolist() == _closes(OLD_PRICE, 20, 29)
    assert bars.loc["13:30":"13:44", "close"].tolist() == _closes(NEW_PRICE, 30, 44)


def test_a_seed_with_the_alias_side_empty_is_asked_again(clock):
    session = SettlementVenue(clock)
    session.trade_until("2026-12-15 15:00", "2026-12-16 13:44")
    adapter = _adapter(session)
    session.answering_empty.add("MXFR1")

    with pytest.raises(RuntimeError, match="came back empty"):
        _poll(adapter, clock, "13:48:05")
    session.answering_empty.clear()
    bars = _poll(adapter, clock, "13:58:05")

    assert bars.loc["13:20":"13:29", "close"].tolist() == _closes(OLD_PRICE, 20, 29)
    assert bars.loc["13:30":"13:44", "close"].tolist() == _closes(NEW_PRICE, 30, 44)


def test_a_poll_the_next_day_reads_the_expiring_month_before_its_last_trade(clock):
    session = SettlementVenue(clock)
    session.trade_until("2026-12-15 15:00", "2026-12-17 08:59")

    bars = _poll(_adapter(session), clock, "09:00:30", day="2026-12-17", limit=1000)

    assert bars.loc["12-16 13:20":"12-16 13:29", "close"].tolist() == _closes(OLD_PRICE, 20, 29)
    assert bars.loc["12-16 13:30":"12-16 13:44", "close"].tolist() == _closes(NEW_PRICE, 30, 44)
    assert bars.loc["12-16 15:00", "close"] == NEW_PRICE - 1
    assert session.calls == [("subscribe", NEW)]


def test_an_alias_short_of_its_month_s_expiry_follows_the_sdk(clock):
    """Before 13:30 the alias's own target is polled."""
    session = SettlementVenue(clock)
    session.trade_until("2026-12-15 15:00", "2026-12-16 13:28")

    bars = _poll(_adapter(session), clock, "13:29:55")

    assert bars.index[-1] == "13:27"
    assert bars.loc["13:27", "close"] == OLD_PRICE + 27 - 1
    assert session.calls == [("subscribe", EXPIRING)]


def test_a_last_trading_day_a_closure_moved_into_the_next_month_switches_too(clock, monkeypatch):
    """TAIFEX moves a settlement past a closure; the switch follows the day
    the month last trades, whichever calendar month that falls in."""
    import librae.core.taifex as taifex

    actual = taifex.taifex_last_trading_close
    moved = pd.Timestamp("2027-01-04 13:30", tz="Asia/Taipei").tz_convert("UTC")
    monkeypatch.setattr(
        taifex,
        "taifex_last_trading_close",
        lambda month: moved if month == "202612" else actual(month),
    )
    session = SettlementVenue(clock, expiry="2027-01-04 13:30")
    session.trade_until("2027-01-04 08:45", "2027-01-04 13:44")

    bars = _poll(_adapter(session), clock, "13:48:05", day="2027-01-04")

    assert bars.index[-1] == "13:44"
    assert bars.loc["13:29", "close"] == OLD_PRICE + 29 - 1
    assert bars.loc["13:30":"13:44", "close"].tolist() == _closes(NEW_PRICE, 30, 44)


def test_a_dated_lookup_that_keeps_failing_ends_the_process(clock, monkeypatch):
    """The alias's own lookup going through does not keep the session counted alive."""
    monkeypatch.setitem(sys.modules, "shioaji", _sdk_errors())
    session = SettlementVenue(clock)
    session.trade_until("2026-12-15 15:00", "2026-12-16 13:29")
    adapter = _adapter(session)
    _poll(adapter, clock, "13:20:05")
    session.failing_lookups[NEW] = FakeConnectionError("contracts: ... SessionNotEstablished")

    failing_since = _taipei("2026-12-16 13:30:05")
    polls = pd.date_range(failing_since, periods=12, freq="min")
    lost_by = failing_since + pd.Timedelta(_SESSION_LOST_AFTER_NS, unit="ns")
    for at in polls:
        clock.now = at
        if at < lost_by:
            with pytest.raises(FakeConnectionError):
                adapter.fetch_ohlcv("MXFR1", "1m", limit=30, continuous_alias=True)
        else:
            with pytest.raises(BrokerSessionLostError, match="SessionNotEstablished"):
                adapter.fetch_ohlcv("MXFR1", "1m", limit=30, continuous_alias=True)
            return
    pytest.fail("the process was never ended")


def _sdk_errors() -> SimpleNamespace:
    from tests.brokers.test_shioaji_stream import FakeAuthError, FakeSdkError, FakeTokenError

    return SimpleNamespace(
        ShioajiError=FakeSdkError, AuthError=FakeAuthError, TokenError=FakeTokenError
    )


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
def test_no_stale_data_or_revision_across_the_expiry_and_the_day_break(run_clock, start, caplog):
    """A run through 13:30 and one restarted after it decide on 13:44, revise
    no bar they read, and wait quietly for 15:00."""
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
    with caplog.at_level("WARNING", logger="librae.live.engine"):
        trader.run(max_iterations=400)

    assert clock.now > _taipei("2026-12-16 15:01")
    assert {alert["name"] for alert in alerts} & {"Stale Data", "Market Data Not Ready"} == set()
    assert "changed under the same available_at" not in caplog.text
    decided = pd.Timestamp(trader._last_bar_ts["MXFR1"]).tz_convert("Asia/Taipei")
    assert decided >= pd.Timestamp("2026-12-16 15:00", tz="Asia/Taipei")
