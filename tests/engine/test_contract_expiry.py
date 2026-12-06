"""A dated contract still held once it has surely stopped trading is refused.

Neither runtime settles or rolls a contract at expiry, so such a position has
no bar to close on: a backtest fails naming it. The end is the listed last
trading day where the instrument knows one, else a whole period of its
calendar without a bar; with neither nothing is assumed. A simulation halts
only on a listed day, once that is certain, and otherwise alerts.
"""

from __future__ import annotations

import pandas as pd
import pytest
from librae.backtest.engine import Backtest
from librae.core.cost_model import CostModel
from librae.core.market_data import MarketDataSubscription
from librae.core.run_config import AccountConfig, RiskPolicy, RunConfig
from librae.core.strategy import Context, OrderIntent, Strategy
from librae.core.trading_calendar import session_bounds

from tests.engine.live_factories import _simple_feature_fn, _test_cfg

pytest.importorskip("exchange_calendars")

MARGIN = {"basis": "rate", "initial": 0.1, "maintenance": 0.05}


class _ByBar(Strategy):
    """Return the intents scripted for each bar start."""

    def __init__(self, script: dict[pd.Timestamp, list[OrderIntent]]) -> None:
        self.script = script

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        return list(self.script.get(pd.Timestamp(ctx.ts), []))


def _frame(symbol: str, stamps: pd.DatetimeIndex, price: float = 100.0) -> pd.DataFrame:
    return pd.DataFrame(
        {"open": price, "high": price, "low": price, "close": price, "volume": 1e6},
        index=pd.MultiIndex.from_product([[symbol], stamps], names=["symbol", "datetime"]),
    )


def _subscription(
    symbol: str,
    calendar_id: str,
    instrument_type: str,
    timeframe: str = "D1",
    session_mode: str = "extended",
) -> MarketDataSubscription:
    return MarketDataSubscription(
        symbol=symbol,
        timeframe=timeframe,
        calendar_id=calendar_id,
        session_mode=session_mode,
        data_source="test",
        instrument_type=instrument_type,
    )


# A quarterly contract whose daily bars end on 7 January while a 24/7 symbol's
# go on to the 12th.
DAYS = pd.date_range("2026-01-01", "2026-01-12", freq="D", tz="UTC")
CONTRACT_DAYS = DAYS[DAYS <= "2026-01-07"]


def _ended_contract_backtest(script: dict[pd.Timestamp, list[OrderIntent]]) -> Backtest:
    return Backtest(
        pd.concat([_frame("ESZ6", CONTRACT_DAYS), _frame("BTC", DAYS)]).sort_index(),
        _ByBar(script),
        cost_model=CostModel.zero(),
        currency="USD",
        initial_balance=1_000_000.0,
        data_source="test",
        primary_subscriptions=(
            _subscription("ESZ6", "24/7", "contract_quarterly"),
            _subscription("BTC", "24/7", "spot"),
        ),
        instrument_overrides={
            "ESZ6": {
                "instrument_type": "contract_quarterly",
                "contract_month": "202612",
                "currency": "USD",
                "margin": MARGIN,
            },
            "BTC": {"instrument_type": "spot", "currency": "USD"},
        },
    )


HOLD_ES = {DAYS[0]: [OrderIntent(action="long", symbol="ESZ6", quantity=1.0)]}


def test_a_contract_with_no_bar_for_a_whole_session_fails_the_backtest_naming_it() -> None:
    """Its last bar is for 7 January; once the 8th's session has closed with
    no bar, the 9th's bar finds it still held and the backtest fails there."""
    with pytest.raises(
        ValueError,
        match=r"'ESZ6' \(contract month 202612\) is still held, .* at 2026-01-09T00:00:00\+00:00",
    ):
        _ended_contract_backtest(HOLD_ES).run()


def test_a_contract_without_a_calendar_is_never_judged_ended() -> None:
    """With no calendar there is no session to miss, so nothing is assumed:
    the run completes, and the end-of-run close reports what it cannot take."""
    backtest = _ended_contract_backtest(HOLD_ES)
    backtest._calendar_ids["ESZ6"] = None

    result = backtest.run()

    skips = [
        event.detail["reason"]
        for event in result.runtime_events
        if event.symbol == "ESZ6" and event.event_type == "decision_skipped"
    ]
    assert skips == ["force_close_incomplete"]


TAIFEX_DAYS = [pd.Timestamp(day).date() for day in pd.bdate_range("2026-11-09", "2026-11-23")]


def _taifex_stamps(days) -> pd.DatetimeIndex:
    return pd.DatetimeIndex([session_bounds(day, "XTAIFEX")[0] for day in days])


def _taifex_backtest(
    script: dict[pd.Timestamp, list[OrderIntent]], expiring: str = "TX202611"
) -> Backtest:
    """TX's November month, which settles on 18 November, and December's."""
    days = [day for day in TAIFEX_DAYS if day.isoformat() <= "2026-11-18"]
    symbols = (expiring, "TX202612")
    config = RunConfig(
        strategy_name="taifex-expiry",
        mode="backtest",
        symbols=symbols,
        timeframe="D1",
        market="tw_futures",
        data_source="test",
        account=AccountConfig(currency="TWD", initial_cash=10_000_000.0),
        symbol_cost_overrides={symbol: {"commission_per_contract": 0.0} for symbol in symbols},
        instrument_overrides={
            symbol: {"product": "TX", "contract_month": symbol[-6:], "data_adapter": "test"}
            for symbol in symbols
        },
    )
    data = pd.concat(
        [
            _frame(expiring, _taifex_stamps(days), 20_000.0),
            _frame("TX202612", _taifex_stamps(TAIFEX_DAYS), 20_000.0),
        ]
    ).sort_index()
    return Backtest(data, _ByBar(script), config=config)


def test_a_taifex_month_held_past_its_settlement_fails_the_backtest_naming_it() -> None:
    """TX202611 is listed to stop trading on its 18 November settlement; the
    next session's bar finds it still held, whatever its data shows."""
    stamps = _taifex_stamps(TAIFEX_DAYS)
    hold = {stamps[0]: [OrderIntent(action="long", symbol="TX202611", quantity=1.0)]}

    with pytest.raises(
        ValueError,
        match=r"'TX202611' \(contract month 202611\) is still held, .*last trade was at",
    ):
        _taifex_backtest(hold).run()


def test_a_taifex_month_closed_before_its_settlement_runs_on() -> None:
    """Closed before its settlement, the month leaves nothing held."""
    stamps = _taifex_stamps(TAIFEX_DAYS)
    script = {
        stamps[0]: [OrderIntent(action="long", symbol="TX202611", quantity=1.0)],
        stamps[1]: [OrderIntent(action="close", symbol="TX202611", reason="expiry")],
    }
    result = _taifex_backtest(script).run()

    assert [(event.symbol, event.event_type, event.reason) for event in result.position_events] == [
        ("TX202611", "open", ""),
        ("TX202611", "close", "expiry"),
    ]


def test_a_bar_stamped_at_midnight_is_read_as_its_own_session() -> None:
    """Friday 13 March's daily bar stamped at midnight UTC lies outside every
    XNYS session; it is Friday's bar, not Thursday's, so the session it must
    be followed by is Monday's, closing at 20:00 UTC. A bar stamped at the
    session's open, as a TAIFEX night open is, gives the same answer."""
    from librae.core.trading_calendar import close_of_next_period

    monday_close = pd.Timestamp("2026-03-16 20:00Z")
    assert close_of_next_period(pd.Timestamp("2026-03-13 00:00Z"), "XNYS", "D1") == monday_close
    assert close_of_next_period(pd.Timestamp("2026-03-13 13:30Z"), "XNYS", "D1") == monday_close
    # The night open on 17 November starts the 18th's session; the 19th's follows.
    assert close_of_next_period(pd.Timestamp("2026-11-17 07:00Z"), "XTAIFEX", "D1") == pd.Timestamp(
        "2026-11-19 05:45Z"
    )


def test_a_bar_of_several_sessions_is_followed_by_the_next_such_period() -> None:
    """A weekly bar stamped Monday 5 January holds the week to Sunday the
    11th; the bar after it is the next week's, closing on the 19th, not the
    session after its stamp. A monthly bar likewise waits a month."""
    from librae.core.trading_calendar import close_of_next_period

    assert close_of_next_period(pd.Timestamp("2026-01-05 00:00Z"), "24/7", "W1") == pd.Timestamp(
        "2026-01-19 00:00Z"
    )
    assert close_of_next_period(pd.Timestamp("2026-03-02 14:30Z"), "XNYS", "MN1") == pd.Timestamp(
        "2026-04-30 20:00Z"
    )


WEEKS = pd.date_range("2026-03-30", "2026-05-04", freq="7D", tz="UTC")
# Tokyo's week of 4 May opens on Thursday the 7th, after the Golden Week holidays.
TOKYO_WEEKS = WEEKS[:-1].append(pd.DatetimeIndex(["2026-05-07", "2026-05-11"], tz="UTC"))


def _weekly_backtest(tokyo_weeks: pd.DatetimeIndex) -> Backtest:
    return Backtest(
        pd.concat([_frame("ESZ6", WEEKS), _frame("JP", tokyo_weeks)]).sort_index(),
        # Off one bar grid an event is the instant its bars are available:
        # ESZ6's first week, on 6 April.
        _ByBar({WEEKS[1]: [OrderIntent(action="long", symbol="ESZ6", quantity=1.0)]}),
        cost_model=CostModel.zero(),
        currency="USD",
        initial_balance=1_000_000.0,
        data_source="test",
        primary_subscriptions=(
            _subscription("ESZ6", "24/7", "contract_quarterly", "W1", "regular"),
            _subscription("JP", "XTKS", "spot", "W1", "regular"),
        ),
        instrument_overrides={
            "ESZ6": {
                "instrument_type": "contract_quarterly",
                "contract_month": "202612",
                "currency": "USD",
                "margin": MARGIN,
            },
            "JP": {"instrument_type": "spot", "currency": "USD", "calendar_id": "XTKS"},
        },
    )


def test_a_weekly_contract_is_judged_a_whole_week_after_its_last_bar() -> None:
    """ESZ6's last weekly bar holds the week of 4 May, which Tokyo's bar opens
    only on the 7th: that bar is no sign ESZ6 stopped trading. A Tokyo bar
    of the week after next is, since ESZ6 has none for the week of the 11th."""
    result = _weekly_backtest(TOKYO_WEEKS).run()
    assert [(event.symbol, event.event_type) for event in result.position_events] == [
        ("ESZ6", "open"),
        ("ESZ6", "close"),
    ]

    later = TOKYO_WEEKS.append(pd.DatetimeIndex(["2026-05-18"], tz="UTC"))
    with pytest.raises(ValueError, match=r"'ESZ6' .* no bar for a whole period"):
        _weekly_backtest(later).run()


def test_a_contract_month_past_the_calendar_is_judged_by_its_bars() -> None:
    """A TAIFEX month whose settlement lies past the calendar's range has no
    known last trading day: the backtest judges it by its bars, as any other
    dated contract, rather than failing on the calendar."""
    stamps = _taifex_stamps(TAIFEX_DAYS)
    hold = {stamps[0]: [OrderIntent(action="long", symbol="TX203012", quantity=1.0)]}

    with pytest.raises(ValueError, match=r"'TX203012' .* no bar for a whole period"):
        _taifex_backtest(hold, expiring="TX203012").run()


# ---------------------------------------------------------------------------
# Simulation
# ---------------------------------------------------------------------------


def _recording(trader) -> list[dict]:
    alerts: list[dict] = []
    trader._notify = lambda method, **kw: alerts.append(kw) if method == "send_alert" else None
    return alerts


def _titled(alerts: list[dict], title: str) -> list[dict]:
    return [alert for alert in alerts if alert["title"].endswith(f"] {title}")]


def _simulation():
    """ESZ6 on 24/7 daily bars through 7 January, held from the first; its
    last trading day is not known to librae."""
    from librae.live.engine import LiveTrader
    from librae.live.state import MemoryLiveStateStore

    config = _test_cfg(
        mode="sim",
        symbols=["ESZ6"],
        timeframe="D1",
        warmup_periods=1,
        account=AccountConfig(currency="USD", initial_cash=1_000_000.0),
        instrument_overrides={
            "ESZ6": {
                "instrument_type": "contract_quarterly",
                "contract_month": "202612",
                "currency": "USD",
                "margin": MARGIN,
            }
        },
        symbol_cost_overrides={"ESZ6": {"multiplier": 1.0, "commission_rate": 0.0}},
    )
    frame = _frame("ESZ6", CONTRACT_DAYS).reset_index(level="symbol", drop=True)
    frame = frame.rename_axis("ts").reset_index()
    visible = {"bars": 1}
    now = {"at": (CONTRACT_DAYS[-1] + pd.Timedelta(days=1)).to_pydatetime()}
    runtime_events: list = []
    trader = LiveTrader(
        _ByBar(HOLD_ES),
        _simple_feature_fn,
        config=config,
        adapter=lambda _symbol, _tf, limit, **_kw: frame.iloc[: visible["bars"]].iloc[-limit:],
        on_bar=None,
        on_position_event=lambda _event, _sequence: None,
        on_heartbeat=None,
        on_signal_outcome=None,
        on_ohlcv=None,
        on_runtime_event=runtime_events.append,
        warmup_fetcher=None,
        state_store=MemoryLiveStateStore(),
        clock=lambda: now["at"],
    )
    trader._sleep = lambda _seconds: None
    # Replayed bars all lie before the clock; staleness is not what is tested.
    trader.STALE_DATA_TOLERANCE_BARS = 100
    for count in range(1, len(CONTRACT_DAYS) + 1):
        visible["bars"] = count
        trader._poll_cycle()
    trader.STALE_DATA_TOLERANCE_BARS = 2
    return trader, now, runtime_events


def test_a_contract_without_a_listed_end_never_halts_and_alerts_once_overdue() -> None:
    """ESZ6's last trading day is unknown, so a missing bar may only be late.
    Minutes after the 8th's session closes, or within the two-bar publication
    grace, nothing happens; past it the run alerts once and trades on."""
    trader, now, runtime_events = _simulation()
    alerts = _recording(trader)
    assert trader._positions["ESZ6"].quantity == 1.0

    for at in ("2026-01-09 00:05Z", "2026-01-10 23:59Z"):
        now["at"] = pd.Timestamp(at).to_pydatetime()
        trader._poll_cycle()
    assert _titled(alerts, "Contract Bars Overdue") == []

    for at in ("2026-01-11 00:01Z", "2026-01-11 06:00Z"):
        now["at"] = pd.Timestamp(at).to_pydatetime()
        trader._poll_cycle()

    [overdue] = _titled(alerts, "Contract Bars Overdue")
    assert "ESZ6 (contract month 202612)" in overdue["message"]
    assert trader._halted is False
    assert not [event for event in runtime_events if event.event_type == "halted"]


class _TaifexSim:
    """TAIFEX months on bars served a poll at a time, each symbol up to ``shown`` bars.

    TX202611 settles on 18 November and stops trading at 13:30 Taipei time.
    On daily bars its final bar is the 18th's session, opening at the night
    open on the 17th.
    """

    def __init__(
        self,
        script: dict[pd.Timestamp, list[OrderIntent]],
        frames: dict[str, pd.DatetimeIndex] | None = None,
        *,
        timeframe: str = "D1",
        risk: RiskPolicy | None = None,
    ):
        from librae.live.engine import LiveTrader
        from librae.live.state import MemoryLiveStateStore

        frames = frames or {"TX202611": TX_STAMPS}
        config = _test_cfg(
            mode="sim",
            symbols=list(frames),
            timeframe=timeframe,
            warmup_periods=1,
            account=AccountConfig(currency="TWD", initial_cash=10_000_000.0),
            instrument_overrides={
                symbol: {
                    "product": "TX",
                    "contract_month": symbol[-6:],
                    "instrument_type": "contract_monthly",
                    "currency": "TWD",
                    "calendar_id": "XTAIFEX",
                }
                for symbol in frames
            },
            symbol_cost_overrides={symbol: {"commission_per_contract": 0.0} for symbol in frames},
            **({"risk": risk} if risk is not None else {}),
        )
        self.frames = {
            symbol: pd.DataFrame(
                {
                    "ts": stamps,
                    "open": 20_000.0,
                    "high": 20_000.0,
                    "low": 20_000.0,
                    "close": 20_000.0,
                    "volume": 1e6,
                }
            )
            for symbol, stamps in frames.items()
        }
        self.shown = dict.fromkeys(frames, 1)
        self.fails = False
        self.now = pd.Timestamp(frames[next(iter(frames))][1]).to_pydatetime()
        self.runtime_events: list = []

        def adapter(symbol, _tf, limit, **_kw) -> pd.DataFrame:
            if self.fails:
                raise ValueError("Unknown symbol")
            return self.frames[symbol].iloc[: self.shown[symbol]].iloc[-limit:]

        self.trader = LiveTrader(
            _ByBar(script),
            _simple_feature_fn,
            config=config,
            adapter=adapter,
            on_bar=None,
            on_position_event=lambda _event, _sequence: None,
            on_heartbeat=None,
            on_signal_outcome=None,
            on_ohlcv=None,
            on_runtime_event=self.runtime_events.append,
            warmup_fetcher=None,
            state_store=MemoryLiveStateStore(),
            clock=lambda: self.now,
        )
        self.trader._sleep = lambda _seconds: None
        self.alerts = _recording(self.trader)

    def poll_at(self, at: object, *, shown: int | None = None) -> None:
        if shown is not None:
            self.shown = dict.fromkeys(self.shown, shown)
        self.now = pd.Timestamp(at).to_pydatetime()
        self.trader._poll_cycle()

    def replay_through(self, count: int, stamps: pd.DatetimeIndex | None = None) -> None:
        """Bars up to ``count``, each polled once the next one has opened."""
        stamps = TX_STAMPS if stamps is None else stamps
        for index in range(1, count + 1):
            self.poll_at(stamps[index], shown=index)

    @property
    def halts(self) -> list:
        return [event for event in self.runtime_events if event.event_type == "halted"]


TX_DAYS = [day for day in TAIFEX_DAYS if day.isoformat() <= "2026-11-19"]
TX_STAMPS = _taifex_stamps(TX_DAYS)
# The 18th's session, the month's last, and the 19th's, which it never trades.
FINAL, AFTER = TX_STAMPS[-2], TX_STAMPS[-1]
HOLD_TX = {TX_STAMPS[0]: [OrderIntent(action="long", symbol="TX202611", quantity=1.0)]}
CLOSE_FOR_FINAL = {TX_STAMPS[-3]: [OrderIntent(action="close", symbol="TX202611")]}


def test_a_close_for_the_settlement_bar_fills_when_the_bar_comes_after_the_close() -> None:
    """The close decided on the 17th fills on the 18th's bar, which is
    available a minute after the 13:45 close. A poll in that minute is no
    sign the month has ended; the bar then closes the position."""
    sim = _TaifexSim({**HOLD_TX, **CLOSE_FOR_FINAL})
    sim.replay_through(len(TX_STAMPS) - 2)
    assert sim.trader._positions["TX202611"].quantity == 1.0

    sim.poll_at("2026-11-18 05:45:30Z")
    assert sim.halts == []
    sim.poll_at("2026-11-18 05:47Z", shown=len(TX_STAMPS) - 1)
    sim.poll_at("2026-11-18 06:00Z")

    assert "TX202611" not in sim.trader._positions
    assert sim.halts == []


def test_a_month_still_held_after_its_final_bar_halts_on_that_bar() -> None:
    """Held through the 18th's bar, the month has nothing left to fill on:
    the run halts in the poll that processed it, says why and where to look,
    keeps no close, and refuses a reset while the position is held."""
    sim = _TaifexSim({**HOLD_TX, FINAL: [OrderIntent(action="close", symbol="TX202611")]})
    sim.replay_through(len(TX_STAMPS) - 2)
    sim.poll_at("2026-11-18 05:47Z", shown=len(TX_STAMPS) - 1)

    [halted] = sim.halts
    assert halted.detail["reason"] == "Contract Bars Ended"
    assert "TX202611 (contract month 202611)" in str(halted.detail["message"])
    assert "has been processed" in str(halted.detail["message"])
    [alert] = _titled(sim.alerts, "Contract Bars Ended")
    assert "operational runbook" in alert["message"]
    assert sim.trader._pending_decision == []
    readiness = sim.trader.halt_reset_readiness()
    assert (readiness.ready, readiness.reason) == (False, "contract_ended")


def test_a_final_bar_overdue_past_its_grace_halts_and_still_fills_the_close_days_later() -> None:
    """The 18th's bar does not come. Until its availability and the two-bar
    publication grace have passed it may only be late; then the run halts,
    keeping the close decided for it. The bar arrives two days after the
    halt, when the staleness check would wait on a next bar the month never
    has: it is processed all the same, the close fills, and the halt can
    be reset."""
    sim = _TaifexSim({**HOLD_TX, **CLOSE_FOR_FINAL})
    sim.replay_through(len(TX_STAMPS) - 2)

    sim.poll_at("2026-11-19 06:00Z")
    assert sim.halts == []
    sim.poll_at("2026-11-20 06:00Z")
    [halted] = sim.halts
    assert "has not arrived" in str(halted.detail["message"])

    sim.poll_at("2026-11-22 06:00Z", shown=len(TX_STAMPS) - 1)

    assert "TX202611" not in sim.trader._positions
    assert sim.trader.halt_reset_readiness().ready is True


# The 18th's day session in five-minute bars: the expiring month's last one
# starts at 13:25 Taipei time (05:25 UTC), the other months' at 13:40.
M5_STAMPS = pd.date_range("2026-11-18 04:45Z", "2026-11-18 05:25Z", freq="5min")


def test_an_intraday_close_fills_on_a_last_bar_that_comes_after_the_halt() -> None:
    """On five-minute bars the month's last trade is at 13:30, not the
    session's 13:45 close. Its 13:25 bar, carrying the close decided on the
    13:20 bar, is overdue ten minutes later and halts the run; arriving
    after that, it is processed all the same and the close fills."""
    script = {
        M5_STAMPS[0]: [OrderIntent(action="long", symbol="TX202611", quantity=1.0)],
        M5_STAMPS[-2]: [OrderIntent(action="close", symbol="TX202611")],
    }
    sim = _TaifexSim(script, {"TX202611": M5_STAMPS}, timeframe="M5")
    sim.replay_through(len(M5_STAMPS) - 1, M5_STAMPS)
    assert sim.trader._positions["TX202611"].quantity == 1.0

    sim.poll_at("2026-11-18 05:41Z")
    [halted] = sim.halts
    assert "has not arrived" in str(halted.detail["message"])

    sim.poll_at("2026-11-18 05:50Z", shown=len(M5_STAMPS))

    assert "TX202611" not in sim.trader._positions


def test_a_kept_close_of_one_hedge_leg_fills_past_the_net_exposure_limit() -> None:
    """Long November against short December, under a 0.5 net exposure
    limit. The close kept for November's late final bar leaves December
    alone, past the limit; it reduces exposure, so it fills all the same."""
    script = {
        TX_STAMPS[0]: [
            OrderIntent(action="long", symbol="TX202611", quantity=2.0),
            OrderIntent(action="short", symbol="TX202612", quantity=2.0),
        ],
        **CLOSE_FOR_FINAL,
    }
    sim = _TaifexSim(
        script,
        {"TX202611": TX_STAMPS[:-1], "TX202612": TX_STAMPS},
        risk=RiskPolicy(max_net_exposure=0.5),
    )
    sim.replay_through(len(TX_STAMPS) - 2)
    assert sim.trader._positions["TX202612"].quantity == 2.0

    sim.poll_at("2026-11-20 06:00Z")
    [halted] = sim.halts
    assert "TX202611" in str(halted.detail["message"])

    sim.poll_at("2026-11-20 12:00Z", shown=len(TX_STAMPS) - 1)

    assert "TX202611" not in sim.trader._positions
    assert sim.trader._positions["TX202612"].quantity == 2.0


def test_a_feed_that_fails_after_settlement_still_halts() -> None:
    """Past settlement a venue stops serving the month and its fetch fails;
    the run still halts once the final bar is overdue, rather than retrying
    in silence."""
    sim = _TaifexSim(HOLD_TX)
    sim.replay_through(len(TX_STAMPS) - 2)
    sim.fails = True

    sim.poll_at("2026-11-20 06:00Z")

    [halted] = sim.halts
    assert halted.detail["reason"] == "Contract Bars Ended"


def test_a_month_past_the_calendar_is_not_judged_and_warns_once(caplog) -> None:
    """A month settling past the calendar's range has no known last trading
    day: the cycle neither fails nor halts on it, and warns once."""
    sim = _TaifexSim(
        {TX_STAMPS[0]: [OrderIntent(action="long", symbol="TX203012", quantity=1.0)]},
        {"TX203012": TX_STAMPS},
    )
    with caplog.at_level("WARNING", logger="librae.live.engine"):
        sim.replay_through(len(TX_STAMPS) - 2)
        sim.poll_at("2026-11-20 06:00Z")

    assert sim.halts == []
    assert sim.trader._positions["TX203012"].quantity == 1.0
    assert len([r for r in caplog.records if "when its contract stops trading" in r.message]) == 1
