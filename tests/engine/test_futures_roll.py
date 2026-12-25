"""A rolled futures series: the engine rolls its positions on the product's schedule.

Design: docs/decisions/2026-12-10-engine-futures-roll.md
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import numpy as np
import pandas as pd
import pytest
from librae import Backtest, splice_contract_bars
from librae.config import symbols as symbol_registry
from librae.core.cost_model import CostModel
from librae.core.executor import RollUnavailableError
from librae.core.metrics import (
    closed_trades,
    compute_signal_outcomes,
    compute_trade_entry_outcomes,
    compute_trade_lifecycle_outcomes,
)
from librae.core.run_config import (
    AccountConfig,
    DecideAt,
    ExecutionPolicy,
    RiskPolicy,
    RunConfig,
    RuntimePolicy,
)
from librae.core.strategy import Context, OrderIntent, PortfolioWeights, Strategy
from librae.core.trading_calendar import (
    _session_segments,
    period_close,
    period_start,
    session_bounds,
    sessions_in_range,
)
from librae.live.engine import LiveTrader
from librae.live.state import MemoryLiveStateStore

pytest.importorskip("exchange_calendars")

CALENDAR = "XTAIFEX"
SYMBOL = "TXR1"
TAIPEI = "Asia/Taipei"
INITIAL_CASH = 5_000_000.0  # three TX contracts at their 2026 initial margin
ROLLED = {"product": "TX", "continuous_alias": True, "roll": True}
COSTS = CostModel(
    multiplier=200.0,
    commission_rate=0.0,
    min_commission=0.0,
    commission_per_contract=40.0,
    slippage_ticks=1.0,
    tick_size=1.0,
    tax_rate=0.00002,
)


def _stamps(first: date, last: date) -> pd.DatetimeIndex:
    """``extended`` D1 bar starts of the sessions from ``first`` through ``last``."""
    return pd.DatetimeIndex(
        [session_bounds(day, CALENDAR)[0] for day in sessions_in_range(first, last, CALENDAR)]
    )


def _contract(stamps: pd.DatetimeIndex, price: float, step: float = 0.0) -> pd.DataFrame:
    opens = price + step * np.arange(len(stamps), dtype=float)
    return pd.DataFrame(
        {
            "open": opens,
            "high": opens + 30.0,
            "low": opens - 30.0,
            "close": opens + 5.0 * np.sign(step) if step else opens,
            "volume": 50_000.0,
        },
        index=stamps,
    )


def _spliced(stamps: pd.DatetimeIndex, prices: dict[str, float], step: float = 0.0):
    return splice_contract_bars(
        {contract: _contract(stamps, price, step) for contract, price in prices.items()}, "TX"
    )


def _data(rolled: pd.DataFrame, symbol: str = SYMBOL) -> pd.DataFrame:
    data = rolled.copy()
    data.index = pd.MultiIndex.from_product([[symbol], rolled.index], names=["symbol", "datetime"])
    return data


# November's month rolls on the 17th's session, the one before its final
# settlement on the 18th; that session's D1 bar opens at 15:00 on the 16th.
NOV = _stamps(date(2026, 11, 10), date(2026, 11, 20))
SWITCH = pd.Timestamp(session_bounds(date(2026, 11, 17), CALENDAR)[0])
BEFORE = NOV[NOV.get_loc(SWITCH) - 1]
AFTER = NOV[NOV.get_loc(SWITCH) + 1]
NOV_ROLLED = _spliced(NOV, {"TX202611": 20_000.0, "TX202612": 19_850.0})


class Scripted(Strategy):
    """Decides ``script[ctx.ts]`` and records every Context; keeps no other state."""

    def __init__(self, script: dict[pd.Timestamp, list[OrderIntent] | PortfolioWeights]) -> None:
        self.script = script
        self.contexts: list[Context] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent] | PortfolioWeights:
        self.contexts.append(ctx)
        decision = self.script.get(pd.Timestamp(ctx.ts), [])
        return decision if isinstance(decision, PortfolioWeights) else list(decision)


def _long(quantity: float = 2.0, **fields: object) -> OrderIntent:
    return OrderIntent(action="long", symbol=SYMBOL, quantity=quantity, **fields)  # type: ignore[arg-type]


def _close(**fields: object) -> OrderIntent:
    return OrderIntent(action="close", symbol=SYMBOL, **fields)  # type: ignore[arg-type]


def _backtest(rolled: pd.DataFrame, script, **kwargs: object):
    strategy = Scripted(script)
    backtest = Backtest(
        _data(rolled),
        strategy,
        initial_balance=INITIAL_CASH,
        currency="TWD",
        cost_model=COSTS,
        data_source="my_store",
        instrument_overrides={SYMBOL: ROLLED},
        **kwargs,  # type: ignore[arg-type]
    )
    return backtest, backtest.run(), strategy


def _fills(events) -> list[tuple]:
    return [
        (
            pd.Timestamp(event.ts),
            event.event_type,
            event.reason,
            event.contract,
            event.side,
            event.fill_quantity,
            event.price,
        )
        for event in events
    ]


def _leg_costs(event) -> float:
    return event.commission + event.slippage + event.tax


HOLD = {NOV[0]: [_long()]}


# ── Opt-in ────────────────────────────────────────────────────────────────


def _config(symbol: str = SYMBOL, *, route: dict[str, object] | None = None, **fields):
    values: dict[str, object] = {
        "strategy_name": "rolled",
        "symbols": (symbol,),
        "timeframe": "D1",
        "market": "tw_futures",
        "data_source": "my_store",
        "account": AccountConfig(currency="TWD", initial_cash=INITIAL_CASH),
        "mode": "backtest",
        "instrument_overrides": {
            symbol: {"data_adapter": "test", **ROLLED} if route is None else route
        },
    }
    values.update(fields)
    return RunConfig(**values)  # type: ignore[arg-type]


@pytest.mark.parametrize("timeframe", ["W1", "D2"])
def test_roll_is_refused_on_bars_longer_than_a_session(timeframe: str) -> None:
    with pytest.raises(ValueError, match="span more than one session"):
        _config(timeframe=timeframe)


def test_a_direct_backtest_refuses_roll_on_weekly_bars() -> None:
    days = sessions_in_range(date(2026, 9, 1), date(2026, 11, 30), CALENDAR)
    weeks = pd.DatetimeIndex(
        sorted({period_start(session_bounds(day, CALENDAR)[0], "W1", CALENDAR) for day in days})
    )
    weekly = _contract(weeks, 20_000.0).assign(contract="TX202612")

    with pytest.raises(ValueError, match="W1 bars span more than one session"):
        _backtest(weekly, {})


@pytest.mark.parametrize("symbol", ["TXFR2", "MXFR2", "TMFR2"])
def test_roll_is_refused_on_a_next_month_alias(symbol: str) -> None:
    with pytest.raises(ValueError, match="next-month alias; only the nearest month rolls"):
        _config(symbol, data_source="shioaji", route={"roll": True})


def test_a_registered_front_month_alias_may_roll() -> None:
    config = _config("TXFR1", data_source="shioaji", route={"roll": True})

    assert symbol_registry.resolve_symbol(config, "TXFR1").roll


def test_roll_is_refused_on_a_product_without_a_schedule(monkeypatch) -> None:
    unscheduled = replace(symbol_registry.get_product("TX"), roll_schedule=None)
    monkeypatch.setitem(symbol_registry._BUILTIN_PRODUCTS, "TX", unscheduled)

    with pytest.raises(ValueError, match="its product 'TX' has no roll schedule"):
        _config()


def test_roll_is_refused_on_a_series_without_a_product() -> None:
    with pytest.raises(ValueError, match="a symbol with no product has no roll schedule"):
        _config(
            "BTCUSDT_QUARTERLY",
            market="crypto",
            data_source="binance_futures_continuous",
            account=AccountConfig(currency="USDT", initial_cash=INITIAL_CASH),
            route={"roll": True},
        )


def test_roll_is_refused_on_an_exact_contract() -> None:
    with pytest.raises(ValueError, match="is not a continuous series"):
        _config(
            route={
                "product": "TX",
                "contract_month": "202611",
                "data_adapter": "test",
                "roll": True,
            }
        )


def test_a_live_run_may_roll() -> None:
    assert _config(mode="live", broker="shioaji").mode == "live"


def test_roll_must_be_a_bool() -> None:
    with pytest.raises(TypeError, match="'roll'\\] must be a bool"):
        _config(route={**ROLLED, "data_adapter": "test", "roll": "yes"})


# ── Data contract ─────────────────────────────────────────────────────────


def _off_schedule() -> pd.DataFrame:
    late = NOV_ROLLED.copy()
    late.loc[SWITCH, "contract"] = "TX202611"
    return late


def _with_previous_open(at: pd.Timestamp, value: float) -> pd.DataFrame:
    broken = NOV_ROLLED.copy()
    broken.loc[at, "previous_contract_open"] = value
    return broken


BROKEN = [
    pytest.param(_off_schedule(), "schedule holds 'TX202612'", SWITCH, id="off schedule"),
    pytest.param(
        _with_previous_open(SWITCH, np.nan), "exactly the bars where", SWITCH, id="missing"
    ),
    pytest.param(
        _with_previous_open(AFTER, 20_000.0), "exactly the bars where", AFTER, id="misplaced"
    ),
    pytest.param(
        _with_previous_open(SWITCH, 0.0), "positive and finite", SWITCH, id="non-positive"
    ),
    pytest.param(
        NOV_ROLLED.drop(columns=["contract"]), "do not name their contract", NOV[0], id="no names"
    ),
]


@pytest.mark.parametrize(("broken", "message", "_bad_bar"), BROKEN)
def test_bars_off_the_schedule_are_refused_before_the_first_bar(
    broken: pd.DataFrame, message: str, _bad_bar: pd.Timestamp
) -> None:
    strategy = Scripted(HOLD)
    backtest = Backtest(
        _data(broken),
        strategy,
        initial_balance=INITIAL_CASH,
        currency="TWD",
        cost_model=COSTS,
        data_source="my_store",
        instrument_overrides={SYMBOL: ROLLED},
    )

    with pytest.raises(ValueError, match=message):
        backtest.run()
    assert strategy.contexts == []


def test_a_registered_alias_that_rolls_takes_no_alias_rule() -> None:
    unnamed = _data(NOV_ROLLED.drop(columns=["contract", "previous_contract_open"]))
    unnamed.index = unnamed.index.set_levels(["TXFR1"], level="symbol")
    backtest = Backtest(
        unnamed,
        Scripted({}),
        initial_balance=INITIAL_CASH,
        currency="TWD",
        cost_model=COSTS,
        data_source="shioaji",
        instrument_overrides={"TXFR1": {"roll": True}},
    )

    with pytest.raises(ValueError, match=r"'TXFR1' rolls .* do not name their contract"):
        backtest.run()


@pytest.mark.parametrize(("broken", "_message", "bad_bar"), BROKEN)
def test_bars_off_the_schedule_halt_a_sim_and_fill_nothing(
    broken: pd.DataFrame, _message: str, bad_bar: pd.Timestamp
) -> None:
    sim = _Sim(Scripted(HOLD), broken)
    sim.poll_through(broken.index)

    [halted] = sim.halts
    assert halted.detail["reason"] == "Contract Schedule Mismatch"
    assert f"{SYMBOL} rolls, but" in str(halted.detail["message"])
    assert [event for event in sim.position_events if pd.Timestamp(event.ts) >= bad_bar] == []


# ── Spread is not PnL ─────────────────────────────────────────────────────


@pytest.mark.parametrize("side", ["long", "short"])
def test_the_spread_is_not_pnl(side: str) -> None:
    """Flat contracts 2,000 points apart: equity moves by the two legs' costs only."""
    rolled = _spliced(NOV, {"TX202611": 20_000.0, "TX202612": 18_000.0})
    entry = OrderIntent(action=side, symbol=SYMBOL, quantity=2.0)  # type: ignore[arg-type]

    _, result, _ = _backtest(rolled, {NOV[0]: [entry]})

    equity = {point.ts: point.equity for point in result.account.equity_curve}
    legs = [event for event in result.position_events if event.reason == "roll"]
    assert len(legs) == 2
    assert equity[SWITCH] - equity[BEFORE] == pytest.approx(-sum(map(_leg_costs, legs)))
    assert equity[AFTER] == pytest.approx(equity[SWITCH])
    assert result.trades[0].gross_pnl == 0.0


# ── Switch-bar order ──────────────────────────────────────────────────────


def test_a_close_on_the_switch_bar_fills_on_the_expiring_contract_and_nothing_rolls() -> None:
    _, result, _ = _backtest(NOV_ROLLED, {**HOLD, BEFORE: [_close(reason="exit")]})

    assert _fills(result.position_events) == [
        (NOV[1], "open", "", "TX202611", "long", 2.0, 20_000.0),
        (SWITCH, "close", "exit", "TX202611", "long", 2.0, 20_000.0),
    ]
    assert len(result.trades) == 1


def test_a_reduce_fills_on_the_expiring_contract_and_the_rest_rolls() -> None:
    _, result, _ = _backtest(NOV_ROLLED, {**HOLD, BEFORE: [_close(quantity=1.0)]})

    assert _fills(result.position_events)[1:4] == [
        (SWITCH, "reduce", "", "TX202611", "long", 1.0, 20_000.0),
        (SWITCH, "close", "roll", "TX202611", "long", 1.0, 20_000.0),
        (SWITCH, "open", "roll", "TX202612", "long", 1.0, 19_850.0),
    ]


def test_a_reversal_closes_the_expiring_contract_and_opens_the_new_one() -> None:
    reverse = [_close(), OrderIntent(action="short", symbol=SYMBOL, quantity=3.0)]

    _, result, _ = _backtest(NOV_ROLLED, {**HOLD, BEFORE: reverse})

    assert _fills(result.position_events)[1:3] == [
        (SWITCH, "close", "", "TX202611", "long", 2.0, 20_000.0),
        (SWITCH, "open", "", "TX202612", "short", 3.0, 19_850.0),
    ]
    assert not [event for event in result.position_events if event.reason == "roll"]


@pytest.mark.parametrize(
    ("target", "opened"),
    [
        pytest.param(PortfolioWeights(weights={}), [], id="target zero"),
        pytest.param(
            PortfolioWeights(weights={SYMBOL: -1.6}),
            [(SWITCH, "open", "", "TX202612", "short", 2.0, 19_850.0)],
            id="reversal",
        ),
    ],
)
def test_a_target_off_the_held_side_closes_on_the_expiring_contract(target, opened) -> None:
    script = {**HOLD, BEFORE: target}
    _, result, _ = _backtest(NOV_ROLLED, script)

    at_switch = [fill for fill in _fills(result.position_events) if fill[0] == SWITCH]
    assert at_switch == [(SWITCH, "close", "", "TX202611", "long", 2.0, 20_000.0), *opened]
    sim = _Sim(Scripted(script), NOV_ROLLED)
    sim.poll_through(NOV_ROLLED.index)
    assert _events(sim.position_events) == _events(
        [event for event in result.position_events if event.reason != "force_close"]
    )


def _with_mtx(script, risk: RiskPolicy | None = None):
    """A backtest of TX and MTX rolled series, MTX flat at the same prices."""
    config = _config(
        symbols=(SYMBOL, "MXR1"),
        instrument_overrides={
            SYMBOL: {"data_adapter": "test", **ROLLED},
            "MXR1": {"data_adapter": "test", **ROLLED, "product": "MTX"},
        },
        execution=ExecutionPolicy(max_bar_volume_participation_rate=None),
        **({"risk": risk} if risk is not None else {}),
    )
    mtx = splice_contract_bars(
        {"MTX202611": _contract(NOV, 20_000.0), "MTX202612": _contract(NOV, 19_850.0)}, "MTX"
    )
    return Backtest(
        pd.concat([_data(NOV_ROLLED), _data(mtx, "MXR1")]), Scripted(script), config=config
    ).run()


def test_a_grouped_close_fills_on_the_expiring_contract_and_the_group_rest_as_usual() -> None:
    """The group closes November's TX and buys more MTX than the account can
    margin: the close fills alone at the switch, the entry is refused."""
    pair = [
        _close(group_id="pair"),
        OrderIntent(action="long", symbol="MXR1", quantity=100.0, group_id="pair"),
    ]
    result = _with_mtx({**HOLD, BEFORE: pair})

    assert [fill for fill in _fills(result.position_events) if fill[0] == SWITCH] == [
        (SWITCH, "close", "", "TX202611", "long", 2.0, 20_000.0)
    ]
    [refused] = [
        event for event in result.runtime_events if event.detail.get("reason") == "group_unfillable"
    ]
    assert (pd.Timestamp(refused.ts), refused.detail["group_id"]) == (SWITCH, "pair")


def test_a_close_on_the_switch_bar_is_held_to_the_exposure_limits() -> None:
    """Closing the long TX leg of a TX/MTX hedge leaves the MTX short past the
    net limit, which refuses the close on a switch bar as on any other."""
    hedge = [_long(1.0), OrderIntent(action="short", symbol="MXR1", quantity=4.0)]

    with pytest.raises(ValueError, match="exceeds max_net_exposure"):
        _with_mtx({NOV[0]: hedge, BEFORE: [_close()]}, RiskPolicy(max_net_exposure=0.3))


def test_an_add_fills_on_the_new_contract_after_the_roll() -> None:
    _, result, strategy = _backtest(NOV_ROLLED, {**HOLD, BEFORE: [_long(1.0)]})

    assert _fills(result.position_events)[1:4] == [
        (SWITCH, "close", "roll", "TX202611", "long", 2.0, 20_000.0),
        (SWITCH, "open", "roll", "TX202612", "long", 2.0, 19_850.0),
        (SWITCH, "add", "", "TX202612", "long", 1.0, 19_850.0),
    ]
    [ctx] = [ctx for ctx in strategy.contexts if ctx.ts == SWITCH]
    assert ctx.positions[SYMBOL].quantity == 3.0
    assert ctx.positions[SYMBOL].entry_price == 19_850.0


@pytest.mark.parametrize(
    ("script", "held"),
    [
        pytest.param({**HOLD, BEFORE: [_close(limit_price=19_000.0)]}, True, id="limit close"),
        pytest.param({BEFORE: [_long(stop_price=19_000.0)]}, False, id="entry with a stop"),
        pytest.param(
            {BEFORE: [_long(limit_price=21_000.0, time_in_force="gtc")]}, False, id="resting"
        ),
    ],
)
def test_an_intent_carrying_a_price_is_skipped_on_the_switch_bar(script, held: bool) -> None:
    _, result, _ = _backtest(NOV_ROLLED, script)

    skipped = [
        event
        for event in result.runtime_events
        if event.event_type == "decision_skipped" and event.detail.get("reason") == "contract_roll"
    ]
    assert [(pd.Timestamp(event.ts), event.symbol) for event in skipped] == [(SWITCH, SYMBOL)]
    at_switch = [event for event in result.position_events if event.ts == SWITCH]
    assert [event.reason for event in at_switch] == (["roll", "roll"] if held else [])


def test_the_stop_and_take_profit_move_by_the_spread() -> None:
    """Long at 20,000 with a stop at 19,900, rolled 150 points lower: the stop
    is 19,750. December's low of 19,800 after the roll would have hit the old
    stop; 19,700 hits the moved one."""
    rolled = NOV_ROLLED.copy()
    rolled.loc[AFTER, "low"] = 19_800.0
    rolled.loc[NOV[NOV.get_loc(AFTER) + 1], "low"] = 19_700.0
    entry = _long(stop_price=19_900.0, take_profit_price=20_400.0)

    _, result, strategy = _backtest(rolled, {NOV[0]: [entry]})

    [ctx] = [ctx for ctx in strategy.contexts if ctx.ts == SWITCH]
    assert (ctx.positions[SYMBOL].stop_price, ctx.positions[SYMBOL].take_profit_price) == (
        19_750.0,
        20_250.0,
    )
    [stopped] = [event for event in result.position_events if event.reason == "stop_loss"]
    assert (pd.Timestamp(stopped.ts), stopped.price, stopped.contract) == (
        NOV[NOV.get_loc(AFTER) + 1],
        19_750.0,
        "TX202612",
    )


def test_a_queued_exit_fills_on_the_expiring_contract_and_a_halted_account_does_not_roll() -> None:
    """A drawdown breach on the bar before the switch queues the exit, which
    fills at the expiring contract's open."""
    rolled = NOV_ROLLED.copy()
    rolled.loc[BEFORE, ["low", "close"]] = 18_500.0

    _, result, _ = _backtest(rolled, HOLD, risk=RiskPolicy(max_drawdown_rate=0.1))

    assert _fills(result.position_events)[1:] == [
        (SWITCH, "close", "drawdown_breach", "TX202611", "long", 2.0, 20_000.0),
    ]


def test_a_halted_account_does_not_roll_and_raises_on_a_position_left() -> None:
    """The breach is decided once the bar before the switch is available, an
    hour into the switch bar, so its exit is not due there: a halted account
    does not roll, and the expiring contract has no later bar to exit on."""
    rolled = NOV_ROLLED.copy()
    rolled.loc[BEFORE, ["low", "close"]] = 18_500.0
    rolled["available_at"] = [
        period_close(start, "D1", CALENDAR, session_mode="extended") + pd.Timedelta(minutes=1)
        for start in rolled.index
    ]
    rolled.loc[BEFORE, "available_at"] = SWITCH + pd.Timedelta(hours=1)

    with pytest.raises(ValueError, match=r"\['TXR1'\] are held into their switch bar .* halted"):
        _backtest(rolled, HOLD, risk=RiskPolicy(max_drawdown_rate=0.1))


def _untradable_buy() -> pd.DataFrame:
    rolled = NOV_ROLLED.copy()
    rolled["can_buy"] = True
    rolled["can_sell"] = True
    rolled.loc[SWITCH, "can_buy"] = False
    return rolled


def test_a_roll_whose_open_leg_cannot_trade_raises() -> None:
    with pytest.raises(RollUnavailableError, match="TX202612 cannot be bought on it"):
        _backtest(_untradable_buy(), HOLD)


def _equity_from(sim: _Sim, start: pd.Timestamp) -> set[float]:
    return {equity for ts, equity in sim.equity if ts >= start}


def test_a_roll_whose_open_leg_cannot_trade_halts_a_sim_on_the_expiring_contract() -> None:
    """November's position, stopped at 19,900, is left unrolled: December's
    bars, all below the stop, neither fill nor value it."""
    rolled = _untradable_buy()
    sim = _Sim(Scripted({NOV[0]: [_long(stop_price=19_900.0)]}), rolled)
    sim.poll_through(rolled.index)

    [halted] = sim.halts
    assert halted.detail["reason"] == "Roll Incomplete"
    assert "TX202612 cannot be bought" in str(halted.detail["message"])
    assert [event.reason for event in sim.position_events] == [""]
    assert sim.trader._positions[SYMBOL].entry_at < SWITCH
    assert _equity_from(sim, BEFORE) == {INITIAL_CASH - _leg_costs(sim.position_events[0])}


def test_a_sim_halted_before_the_switch_neither_rolls_nor_fills_on_the_next_contract() -> None:
    sim = _Sim(Scripted({NOV[0]: [_long(stop_price=19_900.0)]}), NOV_ROLLED)
    sim.poll_through(NOV[: NOV.get_loc(BEFORE) + 1])
    sim.trader.request_halt("operator review")
    sim.poll_through(NOV[NOV.get_loc(SWITCH) :])

    assert [halted.detail["reason"] for halted in sim.halts] == ["Manual Halt"]
    assert [event.reason for event in sim.position_events] == [""]
    assert sim.trader._positions[SYMBOL].entry_at < SWITCH
    assert _equity_from(sim, BEFORE) == {INITIAL_CASH - _leg_costs(sim.position_events[0])}


def test_a_sim_keeps_no_close_for_a_rolled_position_whose_contract_ended() -> None:
    """The bars stop before the switch, with a close decided for the next
    bar: once November's final bar is overdue the run halts and drops the
    close, which would fill on December's bars."""
    stopped = NOV_ROLLED.loc[:BEFORE]
    sim = _Sim(Scripted({**HOLD, BEFORE: [_close()]}), stopped)
    sim.poll_through(stopped.index)
    sim.poll(pd.Timestamp("2026-11-21 06:00Z"))

    [halted] = sim.halts
    assert halted.detail["reason"] == "Contract Bars Ended"
    assert "(contract month 202611)" in str(halted.detail["message"])
    assert sim.trader._pending_decision == []


def _switch_missing() -> pd.DataFrame:
    """No bar in the 17th's and 18th's sessions: December's first is the
    19th's, after November's last trade at 13:30 on the 18th."""
    gapped = NOV_ROLLED.drop(index=[SWITCH, AFTER])
    gapped.loc[NOV[NOV.get_loc(AFTER) + 1], "previous_contract_open"] = 20_000.0
    return gapped


def test_a_contract_held_past_its_last_trade_without_a_roll_raises() -> None:
    with pytest.raises(ValueError, match=r"'TXR1' still holds TX202611, a 2 long position"):
        _backtest(_switch_missing(), HOLD)


def test_a_contract_held_past_its_last_trade_without_a_roll_halts_a_sim() -> None:
    gapped = _switch_missing()
    sim = _Sim(Scripted(HOLD), gapped)
    sim.poll_through(gapped.index)

    [halted] = sim.halts
    assert halted.detail["reason"] == "Contract Bars Ended"
    assert "TXR1 holds TX202611" in str(halted.detail["message"])
    assert [event.reason for event in sim.position_events] == [""]


# ── Records ───────────────────────────────────────────────────────────────


def test_a_roll_writes_two_ordinary_trades_named_by_contract() -> None:
    entry = _long(group_id="hedge", stop_price=19_000.0, take_profit_price=21_000.0)
    backtest, result, strategy = _backtest(NOV_ROLLED, {NOV[0]: [entry]})

    close, opened = (event for event in result.position_events if event.reason == "roll")
    assert (close.event_type, close.contract, close.price) == ("close", "TX202611", 20_000.0)
    assert (opened.event_type, opened.contract, opened.price) == ("open", "TX202612", 19_850.0)
    assert (opened.entry_at, opened.group_id) == (SWITCH, "hedge")
    roll_trade = result.trades[0]
    assert (roll_trade.exit_at, roll_trade.exit_price, roll_trade.group_id) == (
        SWITCH,
        20_000.0,
        "hedge",
    )
    [ctx] = [ctx for ctx in strategy.contexts if ctx.ts == SWITCH]
    position = ctx.positions[SYMBOL]
    assert (position.entry_at, position.entry_price, position.periods_held) == (
        SWITCH,
        19_850.0,
        0,
    )
    assert (position.stop_price, position.take_profit_price) == (18_850.0, 20_850.0)
    assert SYMBOL not in ctx.exit_before_roll
    assert not {"contract", "previous_contract_open"} & set(ctx.bar)

    output = backtest.build_output()
    assert [record.contract for record in output.position_events] == [
        "TX202611",
        "TX202611",
        "TX202612",
        "TX202612",
    ]
    trades = closed_trades(pd.DataFrame(output.position_events), pd.DataFrame())
    assert len(trades) == 2
    assert trades["net_pnl"].sum() == pytest.approx(result.final_equity - INITIAL_CASH)


# ── Analytics ─────────────────────────────────────────────────────────────


def test_a_forward_walk_ends_at_its_contracts_last_bar() -> None:
    backtest, _, _ = _backtest(NOV_ROLLED, HOLD)
    records = backtest.build_output().position_events
    bars_to_switch = NOV.get_loc(SWITCH) - NOV.get_loc(NOV[1]) - 1

    named = compute_trade_entry_outcomes(records, {SYMBOL: NOV_ROLLED}, max_periods=8)
    unnamed = compute_trade_entry_outcomes(
        records, {SYMBOL: NOV_ROLLED.drop(columns=["contract"])}, max_periods=8
    )

    first = named[named["anchor_ts"] == NOV[1]]
    assert first["bar_offset"].max() == bars_to_switch
    rolled_anchor = named[named["anchor_ts"] == SWITCH]
    assert rolled_anchor["bar_offset"].max() == len(NOV) - 1 - NOV.get_loc(SWITCH)
    assert unnamed[unnamed["anchor_ts"] == NOV[1]]["bar_offset"].max() > bars_to_switch
    signals = compute_signal_outcomes([NOV[0]], NOV_ROLLED, max_periods=8)
    assert signals["bar_offset"].max() == bars_to_switch
    # Read on the bar before the last of November's, a signal's reference bar
    # is November's last: no horizon is left on its contract.
    before_last = NOV[NOV.get_loc(BEFORE) - 1]
    assert compute_signal_outcomes([before_last], NOV_ROLLED, max_periods=8).empty


@pytest.mark.parametrize("named", [True, False])
@pytest.mark.parametrize("closed", [False, True])
def test_a_lifecycles_excursion_ends_at_its_contracts_last_bar(
    named: bool, closed: bool, caplog
) -> None:
    """Rolled or closed on the switch bar, the position trades the expiring contract there."""
    script = {**HOLD, BEFORE: [_close()]} if closed else HOLD
    backtest, _, _ = _backtest(NOV_ROLLED, script)
    records = backtest.build_output().position_events
    bars = NOV_ROLLED if named else NOV_ROLLED[["open", "high", "low", "close"]]

    outcomes = compute_trade_lifecycle_outcomes(records, {SYMBOL: bars})

    # Each contract's bars reach 30 points either way of its own price, 150 apart.
    held = [20_000.0] if closed else [20_000.0, 19_850.0]
    assert outcomes["mae"].tolist() == pytest.approx([3_000 / price for price in held])
    assert outcomes["mfe"].tolist() == pytest.approx([3_000 / price for price in held])
    assert "lie outside" not in caplog.text


def test_a_position_left_on_an_expiring_contract_ends_at_that_contracts_last_bar() -> None:
    """A halted account does not roll, so its position stays open on the old contract."""
    opened = _backtest(NOV_ROLLED, HOLD)[0].build_output().position_events[:1]

    (outcome,) = compute_trade_lifecycle_outcomes(opened, {SYMBOL: NOV_ROLLED}).to_dict("records")

    assert [outcome["mae"], outcome["mfe"]] == pytest.approx([0.15, 0.15])


def test_a_fill_long_after_the_switch_counts_no_bar_of_the_next_contract() -> None:
    """A broker's fill comes some time into the switch session, bars after it began."""
    opened, closed, *_ = _backtest(NOV_ROLLED, HOLD)[0].build_output().position_events
    late = SWITCH + pd.Timedelta(minutes=3)
    minutes = pd.date_range(SWITCH, periods=5, freq="min")
    bars = pd.concat([NOV_ROLLED[NOV_ROLLED.index < SWITCH], _contract(minutes, 19_850.0)])

    (outcome,) = compute_trade_lifecycle_outcomes(
        [opened, replace(closed, ts=late)], {SYMBOL: bars}
    ).to_dict("records")

    assert [outcome["mae"], outcome["mfe"]] == pytest.approx([0.15, 0.15])


# ── Backtest equals sim ───────────────────────────────────────────────────


class _Sim:
    """A sim of ``rolled`` under the backtest's settings, polled a minute after
    each bar closes; each poll sees the bars closed by then."""

    def __init__(
        self,
        strategy: Strategy,
        rolled: pd.DataFrame,
        *,
        store: MemoryLiveStateStore | None = None,
        timeframe: str = "D1",
        decide_at: tuple[DecideAt, ...] | None = None,
        max_bar_volume_participation_rate: float | None = None,
    ) -> None:
        frame = rolled.reset_index().rename(columns={"index": "ts"})
        self.timeframe = timeframe
        self.now = pd.Timestamp(rolled.index[0])
        self.position_events: list = []
        self.runtime_events: list = []
        self.equity: list[tuple[pd.Timestamp, float]] = []

        def serve(_symbol, _timeframe, _limit, **_kwargs) -> pd.DataFrame:
            closed = [self._close(start) <= self.now for start in frame["ts"]]
            return frame.loc[closed].copy()

        self.trader = LiveTrader(
            strategy,
            lambda history: history,
            config=_config(
                mode="sim",
                timeframe=timeframe,
                runtime=RuntimePolicy(poll_seconds=0),
                execution=ExecutionPolicy(
                    max_bar_volume_participation_rate=max_bar_volume_participation_rate,
                    warmup_periods=1,
                    decide_at=decide_at,
                ),
            ),
            adapter=serve,
            cost_model=COSTS,
            state_store=store or MemoryLiveStateStore(),
            clock=lambda: self.now.to_pydatetime(),
            on_runtime_event=self.runtime_events.append,
        )
        self.trader._on_position_event = lambda event, _sequence: self.position_events.append(event)
        self.trader._on_bar = lambda _run, ts, _account, _currency, equity, *_rest: (
            self.equity.append((pd.Timestamp(ts), equity))
        )

    def _close(self, start: pd.Timestamp) -> pd.Timestamp:
        return period_close(start, self.timeframe, CALENDAR, session_mode="extended")

    def poll(self, *instants: pd.Timestamp) -> None:
        for now in instants:
            self.now = now
            self.trader._last_reconciliation_at = now.to_pydatetime()
            self.trader._poll_cycle()

    def poll_through(self, starts) -> None:
        self.poll(*(self._close(start) + pd.Timedelta(minutes=1) for start in starts))

    @property
    def halts(self) -> list:
        return [event for event in self.runtime_events if event.event_type == "halted"]


def _events(events) -> list[tuple]:
    return [
        (
            pd.Timestamp(event.ts),
            event.contract,
            event.event_type,
            event.reason,
            event.fill_quantity,
            event.price,
            event.commission,
            event.slippage,
            event.tax,
            event.realized_pnl,
            pd.Timestamp(event.entry_at),
        )
        for event in events
    ]


# Three rolls, of October's, November's and December's month.
AUTUMN = _stamps(date(2026, 10, 12), date(2026, 12, 18))
AUTUMN_ROLLED = _spliced(
    AUTUMN,
    {"TX202610": 20_000.0, "TX202611": 19_900.0, "TX202612": 19_820.0, "TX202701": 19_700.0},
    step=10.0,
)
THIRD_SWITCH = pd.Timestamp(session_bounds(date(2026, 12, 15), CALENDAR)[0])
DECIDED_EXIT = AUTUMN[AUTUMN.get_loc(THIRD_SWITCH) - 1]
HOLD_TWO_ROLLS = {
    AUTUMN[0]: [_long(stop_price=18_000.0, take_profit_price=23_000.0)],
    DECIDED_EXIT: [_close()],
}


def test_a_sim_rolls_as_a_backtest_does_across_a_restart_before_the_switch() -> None:
    """Held through October's and November's rolls, the position is closed
    on the third switch bar on December's month. The sim restarts after the
    exit is decided and before the switch bar it fills on."""
    config = _config(execution=ExecutionPolicy(max_bar_volume_participation_rate=None))
    backtest = Backtest(
        _data(AUTUMN_ROLLED), Scripted(HOLD_TWO_ROLLS), config=config, cost_model=COSTS
    )
    result = backtest.run()

    store = MemoryLiveStateStore()
    first = _Sim(Scripted(HOLD_TWO_ROLLS), AUTUMN_ROLLED, store=store)
    first.poll_through(AUTUMN[: AUTUMN.get_loc(DECIDED_EXIT) + 1])
    assert [event.contract for event in first.position_events][-1] == "TX202612"
    restarted = _Sim(Scripted(HOLD_TWO_ROLLS), AUTUMN_ROLLED, store=store)
    restarted.poll_through(AUTUMN[AUTUMN.get_loc(THIRD_SWITCH) :])

    events = [*first.position_events, *restarted.position_events]
    assert _events(events) == _events(result.position_events)
    assert [(event.contract, event.event_type, event.reason) for event in events] == [
        ("TX202610", "open", ""),
        ("TX202610", "close", "roll"),
        ("TX202611", "open", "roll"),
        ("TX202611", "close", "roll"),
        ("TX202612", "open", "roll"),
        ("TX202612", "close", ""),
    ]
    assert pd.Timestamp(events[-1].ts) == THIRD_SWITCH
    assert [*first.equity, *restarted.equity] == [
        (pd.Timestamp(point.ts), point.equity) for point in result.account.equity_curve
    ]
    assert [
        (pd.Timestamp(event.entry_at), pd.Timestamp(event.ts), event.realized_pnl)
        for event in events
        if event.event_type == "close"
    ] == [
        (pd.Timestamp(trade.entry_at), pd.Timestamp(trade.exit_at), trade.net_pnl)
        for trade in result.trades
    ]
    assert not first.halts and not restarted.halts
    contexts = [*first.trader._strategy.contexts, *restarted.trader._strategy.contexts]
    assert not any(ctx.exit_before_roll for ctx in contexts)
    assert not any({"contract", "previous_contract_open"} & set(ctx.bar) for ctx in contexts)


# ── Decision times ────────────────────────────────────────────────────────

CLOSE_MINUS_ONE = DecideAt(anchor="regular_close", offset_minutes=-1)
OPEN = DecideAt(anchor="regular_open", offset_minutes=0)


def _minutes(labels: tuple[date, ...]) -> pd.DatetimeIndex:
    blocks = [
        pd.date_range(segment_open, segment_close, freq="1min", inclusive="left")
        for label in labels
        for segment_open, segment_close in _session_segments(CALENDAR, label, "extended")
    ]
    return pd.DatetimeIndex(np.concatenate([block.values for block in blocks]), tz="UTC")


class _OvernightHold(Strategy):
    """Buys one minute before the day-session close and sells at the next open."""

    def __init__(self) -> None:
        self.calls: list[Context] = []

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        self.calls.append(ctx)
        assert ctx.decision_at is not None
        if pd.Timestamp(ctx.decision_at).tz_convert(TAIPEI).hour == 13:
            return [] if ctx.positions else [_long(1.0)]
        return [_close()] if ctx.positions else []


def test_a_position_held_overnight_into_the_roll_session_rolls_before_the_open_decision() -> None:
    """Bought before the 16th's close, the position rolls at the 17th's first
    bar, the night open, and the 17th's open decision sees December's
    position and sells it on December's month; a sim does the same."""
    labels = (date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18))
    minutes = _minutes(labels)
    rolled = _spliced(minutes[:-1], {"TX202611": 20_000.0, "TX202612": 19_850.0})
    switch = pd.Timestamp(session_bounds(date(2026, 11, 17), CALENDAR)[0])
    config = _config(
        timeframe="M1",
        execution=ExecutionPolicy(
            max_bar_volume_participation_rate=None, decide_at=(CLOSE_MINUS_ONE, OPEN)
        ),
    )
    strategy = _OvernightHold()
    result = Backtest(_data(rolled), strategy, config=config, cost_model=COSTS).run()

    fills = [
        (pd.Timestamp(event.ts).tz_convert(TAIPEI).strftime("%m-%d %H:%M"), event.contract)
        for event in result.position_events
    ]
    assert fills[:4] == [
        ("11-16 13:44", "TX202611"),
        ("11-16 15:00", "TX202611"),
        ("11-16 15:00", "TX202612"),
        ("11-17 08:45", "TX202612"),
    ]
    [opening] = [
        ctx
        for ctx in strategy.calls
        if pd.Timestamp(ctx.decision_at).tz_convert(TAIPEI).strftime("%m-%d %H:%M") == "11-17 08:45"
    ]
    assert opening.positions[SYMBOL].entry_at == switch
    assert opening.positions[SYMBOL].entry_price == 19_850.0
    assert not opening.exit_before_roll

    sim_strategy = _OvernightHold()
    sim = _Sim(sim_strategy, rolled, timeframe="M1", decide_at=(CLOSE_MINUS_ONE, OPEN))
    polls = sorted(
        {
            (pd.Timestamp(label).tz_localize(TAIPEI) + offset).tz_convert("UTC")
            for label in labels
            for offset in (
                pd.Timedelta(hours=8, minutes=46, seconds=30),
                pd.Timedelta(hours=13, minutes=44, seconds=30),
                pd.Timedelta(hours=13, minutes=45, seconds=30),
            )
        }
    )
    sim.poll(minutes[0] + pd.Timedelta(minutes=1, seconds=5), *polls)

    assert _events(sim.position_events) == _events(
        [event for event in result.position_events if event.reason != "force_close"]
    )
    assert len(sim_strategy.calls) == len(strategy.calls)


# ── Switch-session liquidity ──────────────────────────────────────────────


class _AtDecisionTimes(Strategy):
    """Decides ``script`` keyed by the decision's Taipei time, ``"%m-%d %H:%M"``."""

    def __init__(self, script: dict[str, list[OrderIntent]]) -> None:
        self.script = script

    def on_bar(self, ctx: Context) -> list[OrderIntent]:
        assert ctx.decision_at is not None
        at = pd.Timestamp(ctx.decision_at).tz_convert(TAIPEI).strftime("%m-%d %H:%M")
        return list(self.script.get(at, []))


SWITCH_LABELS = (date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18))
SWITCH_MINUTES = _minutes(SWITCH_LABELS)[:-1]
SWITCH_NIGHT_OPEN = pd.Timestamp(session_bounds(date(2026, 11, 17), CALENDAR)[0])
SWITCH_DAY_OPEN = pd.Timestamp("2026-11-17 08:45", tz=TAIPEI).tz_convert("UTC")


def _new_month(volume: float = 7.0, *, wide_from: pd.Timestamp | None = None) -> pd.DataFrame:
    """December's month: 50,000 lots a minute until November rolls into it,
    ``volume`` from then on; from ``wide_from`` each bar reaches 100 points
    below its open."""
    frame = _contract(SWITCH_MINUTES, 19_850.0)
    frame.loc[frame.index >= SWITCH_NIGHT_OPEN, "volume"] = volume
    if wide_from is not None:
        frame.loc[frame.index >= wide_from, "low"] = frame["open"] - 100.0
    return frame


def _switch_rolled(new_month: pd.DataFrame) -> pd.DataFrame:
    return splice_contract_bars(
        {"TX202611": _contract(SWITCH_MINUTES, 20_000.0), "TX202612": new_month}, "TX"
    )


SWITCH_DECIDE_AT = (CLOSE_MINUS_ONE, OPEN)


def _switch_day_runs(script: dict[str, list[OrderIntent]], new_month: pd.DataFrame | None = None):
    """A backtest and a sim of ``script`` on M1 bars around November's roll
    under the default 10% bar cap, December's month trading 7 lots a minute
    unless ``new_month`` says otherwise."""
    rolled = _switch_rolled(_new_month() if new_month is None else new_month)
    config = _config(timeframe="M1", execution=ExecutionPolicy(decide_at=SWITCH_DECIDE_AT))
    assert config.execution.max_bar_volume_participation_rate == 0.1
    result = Backtest(
        _data(rolled), _AtDecisionTimes(script), config=config, cost_model=COSTS
    ).run()

    sim = _Sim(
        _AtDecisionTimes(script),
        rolled,
        timeframe="M1",
        decide_at=SWITCH_DECIDE_AT,
        max_bar_volume_participation_rate=0.1,
    )
    polls = sorted(
        {
            (pd.Timestamp(label).tz_localize(TAIPEI) + offset).tz_convert("UTC")
            for label in SWITCH_LABELS
            for offset in (
                pd.Timedelta(hours=8, minutes=46, seconds=30),
                pd.Timedelta(hours=13, minutes=44, seconds=30),
                pd.Timedelta(hours=13, minutes=45, seconds=30),
            )
        }
    )
    sim.poll(SWITCH_MINUTES[0] + pd.Timedelta(minutes=1, seconds=5), *polls)
    assert _events(sim.position_events) == _events(
        [event for event in result.position_events if event.reason != "force_close"]
    )
    assert not sim.halts
    return result, sim


def _local_fills(events) -> list[tuple]:
    return [
        (
            pd.Timestamp(event.ts).tz_convert(TAIPEI).strftime("%m-%d %H:%M"),
            event.event_type,
            event.reason,
            event.contract,
            event.fill_quantity,
        )
        for event in events
    ]


def _capped_at(events) -> list[str]:
    return [
        pd.Timestamp(event.ts).tz_convert(TAIPEI).strftime("%m-%d %H:%M")
        for event in events
        if event.detail.get("reason") == "volume_capped"
    ]


ROLLED_IN = [
    ("11-16 13:44", "open", "", "TX202611", 2.0),
    ("11-16 15:00", "close", "roll", "TX202611", 2.0),
    ("11-16 15:00", "open", "roll", "TX202612", 2.0),
]


def test_a_close_on_the_switch_session_is_not_capped_by_the_thin_new_month() -> None:
    """The roll legs and a close at the switch session's day open, sized
    against the new month's 7-lot night minute, all fill that session."""
    _, sim = _switch_day_runs({"11-16 13:44": [_long(2.0)], "11-17 08:45": [_close()]})

    assert _local_fills(sim.position_events) == [
        *ROLLED_IN,
        ("11-17 08:45", "close", "", "TX202612", 2.0),
    ]


def test_a_stop_on_the_switch_session_is_not_capped_by_the_thin_new_month() -> None:
    """The stop, moved by the roll to 19,800, is crossed at the day open."""
    _, sim = _switch_day_runs(
        {"11-16 13:44": [_long(2.0, stop_price=19_950.0)]},
        _new_month(wide_from=SWITCH_DAY_OPEN),
    )

    assert _local_fills(sim.position_events) == [
        *ROLLED_IN,
        ("11-17 08:45", "close", "stop_loss", "TX202612", 2.0),
    ]


def test_a_close_after_the_switch_session_is_capped() -> None:
    result, sim = _switch_day_runs({"11-16 13:44": [_long(2.0)], "11-18 08:45": [_close()]})

    assert _local_fills(sim.position_events) == ROLLED_IN
    assert _capped_at(result.runtime_events) == _capped_at(sim.runtime_events) == ["11-18 08:45"]


@pytest.mark.parametrize(
    ("script", "fills"),
    [
        ({"11-16 13:44": [_long(2.0)], "11-17 08:45": [_long(1.0)]}, ROLLED_IN),
        ({"11-17 08:45": [_long(1.0)]}, []),
    ],
    ids=["add", "entry"],
)
def test_an_add_or_entry_on_the_switch_session_is_capped(script, fills) -> None:
    result, sim = _switch_day_runs(script)

    assert _local_fills(sim.position_events) == fills
    assert _capped_at(result.runtime_events) == _capped_at(sim.runtime_events) == ["11-17 08:45"]


def test_an_uncapped_close_counts_toward_the_bar_volume_budget() -> None:
    """At 15 lots a minute the budget is 1.5: the close of 2 exceeds it, and
    the short of 1, which alone would fit, finds none left."""
    reverse = [_close(), OrderIntent(action="short", symbol=SYMBOL, quantity=1.0)]
    result, sim = _switch_day_runs(
        {"11-16 13:44": [_long(2.0)], "11-17 08:45": reverse}, _new_month(15.0)
    )

    assert _local_fills(sim.position_events) == [
        *ROLLED_IN,
        ("11-17 08:45", "close", "", "TX202612", 2.0),
    ]
    assert _capped_at(result.runtime_events) == _capped_at(sim.runtime_events) == ["11-17 08:45"]


def test_a_close_of_an_unrolled_contract_on_the_switch_session_is_capped() -> None:
    """December's dated contract, traded beside the rolled series on the same
    thin bars, keeps the cap."""
    dated = "TX202612"
    rolled = _switch_rolled(_new_month())
    data = pd.concat([_data(rolled), _data(_new_month(), dated)]).sort_index()
    config = _config(
        timeframe="M1",
        symbols=(SYMBOL, dated),
        instrument_overrides={
            SYMBOL: {"data_adapter": "test", **ROLLED},
            dated: {"data_adapter": "test", "product": "TX", "contract_month": "202612"},
        },
        execution=ExecutionPolicy(decide_at=SWITCH_DECIDE_AT),
    )
    both = [SYMBOL, dated]
    script = {
        "11-16 13:44": [OrderIntent(action="long", symbol=s, quantity=1.0) for s in both],
        "11-17 08:45": [OrderIntent(action="close", symbol=s) for s in both],
    }
    result = Backtest(data, _AtDecisionTimes(script), config=config, cost_model=COSTS).run()

    assert [
        (event.symbol, *fill)
        for event in result.position_events
        if (fill := _local_fills([event])[0])[0] == "11-17 08:45"
    ] == [(SYMBOL, "11-17 08:45", "close", "", "TX202612", 1.0)]
    assert [
        (event.symbol, *_capped_at([event]))
        for event in result.runtime_events
        if event.detail.get("reason") == "volume_capped"
    ] == [(dated, "11-17 08:45")]
