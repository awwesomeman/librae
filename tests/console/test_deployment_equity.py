"""A deployment's equity and the parts of its net P&L, against the engine's own accounting."""

from __future__ import annotations

from dataclasses import asdict

import pandas as pd
import pytest
from librae.console import db, queries
from librae.core.cost_model import CostModel
from librae.core.executor import Fill, apply_execution_fill, calc_equity
from librae.core.margin import MarginSpec
from streamlit.testing.v1 import AppTest

from tests.console.sample_data import equity_drawdowns, query
from tests.trade_excursion_contract import stored

ACCOUNT, CASH = "acct", 1_000.0
START = pd.Timestamp("2026-01-05", tz="UTC")
HOUR = pd.Timedelta(hours=1)
COST = CostModel(
    multiplier=10.0,
    commission_rate=0.0,
    min_commission=0.0,
    slippage_ticks=0.0,
    tick_size=0.01,
    tax_rate=0.0,
)

MARGIN = MarginSpec.declared({"basis": "per_contract", "initial": 250, "maintenance": 200})


class Run:
    """One sim run kept by the engine's fill and valuation functions, one bar an hour."""

    def __init__(self, run_id: str, start: pd.Timestamp, cash: float = CASH) -> None:
        self.run_id, self.start, self.initial = run_id, start, cash
        self.cash, self.positions, self.prices = cash, {}, {}
        self.now, self.points, self.events, self.flows = start, [], [], []
        self.bar_end: pd.Timestamp | None = None
        self.bar()

    def bar(self, **prices: float) -> Run:
        """Close a bar at ``prices`` and record the equity point, as the engine does."""
        self.prices |= prices
        equity, _ = calc_equity(
            self.cash,
            self.positions,
            get_price=lambda symbol, _: self.prices[symbol],
            get_cost_model=lambda _: COST,
            is_spot=lambda _: False,
        )
        self.points.append((self.now, equity))
        self.now += HOUR
        return self

    def fill(self, side: str, quantity: float, price: float, symbol: str = "A", group=None) -> Run:
        self.cash, result = apply_execution_fill(
            self.positions,
            self.cash,
            Fill(symbol, "long", price, quantity, commission=2.0 * quantity, slippage=0, tax=1.0),
            self.now,
            order_side=side,
            cost_model=COST,
            spot=False,
            margin=MARGIN,
            group_id=group,
        )
        self.events += [asdict(event) for event in result.events]
        return self

    def fund(self, amount: float, symbol: str = "A") -> Run:
        position = self.positions[symbol]
        self.cash += amount
        self.flows.append(
            {
                "ts": self.now,
                "symbol": symbol,
                "kind": "funding",
                "side": position.side,
                "quantity": position.quantity,
                "mark_price": 1.0,
                "multiplier": 10.0,
                "rate": 0.0,
                "cash_flow": amount,
                "group_id": position.group_id,
                "entry_at": position.entry_at,
            }
        )
        return self


def _history(*runs: Run) -> pd.DataFrame:
    """``DEPLOYMENT_HISTORY`` rows of ``runs``, every equity point kept."""
    return pd.DataFrame(
        {
            "run_id": run.run_id,
            "config_hash": None,
            "continued_from": None,
            "strategy_version": None,
            "code_revision": None,
            "timeframe": "H1",
            "bar_end": run.bar_end or run.points[-1][0] + HOUR,
            "initial_cash": run.initial,
            "started_at": run.start,
            "ended_at": pd.NaT,
            "ts": ts,
            "equity": equity,
        }
        for run in runs
        for ts, equity in run.points
    )


def _rows(runs: tuple[Run, ...], name: str) -> pd.DataFrame:
    frames = [pd.DataFrame(getattr(run, name)).assign(run_id=run.run_id) for run in runs]
    frames = [frame for frame in frames if len(frame)]
    empty = pd.DataFrame(columns=["run_id", "ts", "symbol", "remaining_quantity", "group_id"])
    return pd.concat(frames, ignore_index=True) if frames else empty


def _parts(*runs: Run, chosen: Run | None = None) -> dict[str, float]:
    """The deployment's result and parts, as the Performance section works them out."""
    segment = queries.deployment_segment(_history(*runs), (chosen or runs[-1]).run_id)
    curve, chained = queries.deployment_history(segment.rows)
    own = tuple(run for run in runs if run.run_id in chained.index)
    events = queries.recorded_rows(_rows(own, "events"), chained)
    flows = queries.recorded_rows(_rows(own, "flows"), chained)
    trades = queries.pooled_trades(events, flows)
    parts = queries.split_net_pnl(chained, events, trades, replaced=segment.later)
    result = queries.deployment_result(curve, chained) | parts
    total = parts["closed_pnl"] + parts["open_pnl"] + parts["left_open_pnl"]
    assert total == pytest.approx(result["net_pnl"])
    assert result["equity"] == pytest.approx(result["capital"] + result["net_pnl"])
    assert result["equity"] == pytest.approx(result["capital"] * (1 + result["total_return"]))
    return result


def _closed_run() -> Run:
    # In at 100 and out at 90: −100 of price P&L and 3 of costs each way.
    return Run("a", START).fill("buy", 1, 100).bar(A=95).fill("sell", 1, 90).bar(A=90)


def _held_run() -> Run:
    # In at 100, last bar 120, never closed: +200 less the 3 it cost to enter.
    return Run("b", START + 4 * HOUR).fill("buy", 1, 100).bar(A=120)


def test_a_restart_does_not_reset_the_deployments_equity() -> None:
    result = _parts(_closed_run(), _held_run(), Run("c", START + 8 * HOUR))
    # The newest run stands at its starting 1,000; the deployment made −106 and +197.
    assert result["equity"] == pytest.approx(1_091)
    assert result["closed_pnl"] == pytest.approx(-106)
    assert result["open_pnl"] == 0
    assert result["left_open_pnl"] == pytest.approx(197)


def test_the_newest_runs_position_is_open_and_an_earlier_runs_was_left_open() -> None:
    newest = Run("c", START + 8 * HOUR).fill("sell", 1, 50, "B").bar(B=51)
    result = _parts(_held_run(), newest)
    assert result["open_pnl"] == pytest.approx(-13)
    assert result["left_open_pnl"] == pytest.approx(197)
    assert result["closed_pnl"] == pytest.approx(0)


def test_a_partial_exit_takes_its_share_of_entry_costs_and_financing() -> None:
    run = Run("a", START).fill("buy", 4, 100).fund(-8).bar(A=100)
    run.fill("sell", 1, 110).bar(A=105)
    result = _parts(run)
    # A quarter closes: 100 of price P&L, 9/4 of entry costs, 3 to exit, 2 of financing.
    assert result["closed_pnl"] == pytest.approx(100 - 2.25 - 3 - 2)
    # Three quarters stay: 150 of price P&L, 27/4 of entry costs, 6 of financing.
    assert result["open_pnl"] == pytest.approx(150 - 6.75 - 6)


def test_a_multi_leg_orders_closed_leg_is_closed_and_the_other_open() -> None:
    run = Run("a", START).fill("buy", 1, 100, "A", "g").fill("sell", 1, 100, "B", "g")
    run.bar(A=101, B=101).fill("sell", 1, 102, "A").bar(A=102, B=103)
    result = _parts(run)
    assert result["closed_pnl"] == pytest.approx(20 - 6)
    assert result["open_pnl"] == pytest.approx(-30 - 3)


def test_a_flat_deployment_has_only_closed_pnl() -> None:
    assert _parts(Run("a", START).bar())["closed_pnl"] == 0
    result = _parts(_closed_run())
    assert result["closed_pnl"] == pytest.approx(-106)
    assert result["open_pnl"] == result["left_open_pnl"] == 0


def test_a_change_in_capital_leaves_the_earlier_deployments_position_open_for_good() -> None:
    held, newer = _held_run(), Run("c", START + 8 * HOUR, cash=5_000.0).bar()
    earlier = _parts(held, newer, chosen=held)
    # A newer deployment replaced the run, though it is the last of its own.
    assert earlier["open_pnl"] == 0 and earlier["left_open_pnl"] == pytest.approx(197)
    latest = _parts(held, newer)
    assert (latest["equity"], latest["net_pnl"], latest["left_open_pnl"]) == (5_000, 0, 0)


def test_what_happened_after_the_last_equity_point_waits_for_the_next() -> None:
    run = _held_run()
    # The exit is stored, its bar's equity point is not yet: the position still counts as held.
    run.fill("sell", 1, 130)
    waiting = _parts(run)
    assert waiting["open_pnl"] == pytest.approx(197) and waiting["closed_pnl"] == 0
    recorded = _parts(run.bar(A=130))
    assert recorded["open_pnl"] == 0 and recorded["closed_pnl"] == pytest.approx(294)


def test_pnl_that_no_stored_trade_explains_is_refused_not_guessed() -> None:
    run = _closed_run()
    run.events.clear()
    with pytest.raises(ValueError, match="do not explain"):
        _parts(run)


def _page(
    monkeypatch,
    runs: tuple[Run, ...],
    *,
    with_exposure: bool = True,
    missing_margin: bool = False,
) -> tuple[AppTest, list]:
    """The Performance section's deployment fragment over ``runs``, and its reads."""
    calls = []
    newest = runs[-1]

    def read(sql, params=()):
        calls.append((sql, params))
        if sql == queries.DEPLOYMENT_HISTORY:
            return _history(*runs)
        if sql == queries.EQUITY_DRAWDOWNS:
            return equity_drawdowns(_history(*runs), params)
        if sql == queries.TRADE_EVENTS:
            return _rows(tuple(run for run in runs if run.run_id in params[0]), "events")
        if sql == queries.TRADE_FINANCING:
            return _rows(tuple(run for run in runs if run.run_id in params[0]), "flows")
        if sql == queries.OPEN_POSITIONS_BEFORE:
            last = pd.DataFrame(newest.events, columns=["symbol", *_POSITION_FIELDS, "ts"])
            last = last[last["ts"] < params[2]].drop_duplicates("symbol", keep="last")
            open_rows = last[last["remaining_quantity"] > 0].assign(leverage=1.0)
            if missing_margin and not open_rows.empty:
                open_rows = open_rows.assign(initial_margin=float("nan"))
            return open_rows
        if sql == queries.FIRST_EQUITY:
            if not with_exposure:
                return pd.DataFrame(columns=["ts", "equity"])
            ts, equity = newest.points[0]
            return pd.DataFrame({"ts": [ts], "equity": [equity]})
        if sql == queries.LATEST_EQUITY:
            ts, equity = newest.points[-1]
            return pd.DataFrame({"ts": [ts], "equity": [equity], "bar_end": [ts + HOUR]})
        if sql == queries.EQUITY_BUCKETS:
            return pd.DataFrame(
                {
                    "ts": [ts for ts, _ in newest.points],
                    "equity": [equity for _, equity in newest.points],
                    "gross_exposure": 0.5,
                    "net_exposure": 0.0,
                    "concentration": 0.0,
                }
            )
        if sql == queries.PERFORMANCE:
            return pd.DataFrame()
        if sql == queries.RUN_SUBSCRIPTIONS:
            return query(sql, params)
        raise AssertionError(f"unexpected read: {sql}")

    monkeypatch.setattr(db, "query", read)
    app = AppTest.from_string(
        "import pandas as pd\n"
        "from librae.console import common\n"
        "from librae.console.views import performance\n"
        f"run = pd.Series({{'run_id': {newest.run_id!r}, 'mode': 'sim', 'timeframe': 'H1'}})\n"
        f"performance._deployment(common.Selection(run, {ACCOUNT!r}, 'USD'))",
    ).run()
    assert not app.exception
    return app, calls


_POSITION_FIELDS = (
    "side",
    "remaining_quantity",
    "entry_price",
    "entry_at",
    "price",
    "fill_quantity",
    "notional",
    "initial_margin",
)


@pytest.mark.parametrize("with_exposure", [True, False])
@pytest.mark.parametrize("missing_margin", [False, True])
def test_deployment_shows_equity_parts_and_margin_caption_with_one_history_read(
    with_exposure, missing_margin, monkeypatch
) -> None:
    from tests.console.test_monitoring import _results
    from tests.console.test_pages import _finding, _findings

    newest = Run("c", START + 8 * HOUR).fill("buy", 1, 100).bar(A=110)
    app, calls = _page(
        monkeypatch,
        (_held_run(), newest),
        with_exposure=with_exposure,
        missing_margin=missing_margin,
    )
    tiles = _results(app)
    html = "".join(item.proto.body for item in app.get("html"))
    # Equity sits in the Deployment caption; Net P&L parts sit on one quiet line under the row.
    assert "1,000 → 1,294 USD" in html
    assert tiles["Net P&L (USD)"] == "+294"
    assert set(tiles) == {
        "Total return",
        "Net P&L (USD)",
        "Max drawdown",
        "Sharpe (ann.)",
        "Sortino (ann.)",
    }
    parts = next(line for line in _findings(app) if line.text.startswith("Net P&L:"))
    assert parts.text == "Net P&L: open +97 · left open at redeploys +197"
    assert "Closed:" in parts.tip
    assert "Open:" in parts.tip
    assert "Left open at redeploys:" in parts.tip
    assert [line.text for line in _findings(app)].count("No closed trades") == 1
    assert ">Trade returns<" not in html
    assert not app.metric and ">Current run<" not in html
    # The P&L's chart, and the exposure's where any was recorded.
    assert len(app.get("component_instance")) == (2 if with_exposure else 1)
    pos = _finding(app, "Exposure")
    assert pos.text == "1 open position" and pos.clear
    if missing_margin:
        margin = "initial margin unavailable (a position lacks a margin value)"
    else:
        # Share is of the run's own 1,097, not the deployment's 1,294.
        margin = "initial margin 22.8% (250 USD)"
    assert pos.more == f"{margin} · this run only"
    assert "this run's own equity, 1,097 USD" in pos.tip
    assert "2026-01-05 09:00 UTC bar" in pos.tip
    # Positions are read up to the end of the bar the equity point stands for, and history once.
    reads = {sql: params for sql, params in calls}
    ends = newest.points[-1][0] + HOUR
    assert reads[queries.OPEN_POSITIONS_BEFORE] == ("c", ACCOUNT, ends)
    assert [sql for sql, _ in calls].count(queries.DEPLOYMENT_HISTORY) == 1


def test_pnl_parts_line_omits_when_only_one_part_is_nonzero_and_shows_all_three_when_present(
    monkeypatch,
) -> None:
    from tests.console.test_pages import _findings

    single, _ = _page(monkeypatch, (_closed_run(),))
    assert not any(line.text.startswith("Net P&L:") for line in _findings(single))

    newest = Run("c", START + 8 * HOUR).fill("buy", 1, 100).bar(A=110)
    all_three, _ = _page(monkeypatch, (_closed_run(), _held_run(), newest))
    parts = next(line for line in _findings(all_three) if line.text.startswith("Net P&L:"))
    assert parts.text == "Net P&L: closed -106 · open +97 · left open at redeploys +197"


def test_trades_say_how_many_positions_redeploys_left_open(monkeypatch) -> None:
    from tests.console.test_monitoring import _note, _tips

    def hedge(run_id: str, hour: int) -> Run:
        run = Run(run_id, START + hour * HOUR).fill("buy", 1, 100, "A", "g")
        return run.fill("buy", 1, 100, "B", "g").bar(A=101, B=99)

    held, two_legs = _held_run(), hedge("c", 8)
    newest = Run("d", START + 12 * HOUR).fill("buy", 1, 100).bar(A=110)
    # The legs of one order count once, and what the newest run holds is open, not left open.
    assert _parts(held, two_legs, newest)["left_open"] == 2
    assert _parts(held)["left_open"] == 0
    # A newer deployment replaces the last run of the one before it too.
    larger = Run("e", START + 16 * HOUR, cash=5_000.0).bar()
    assert _parts(held, larger, chosen=held)["left_open"] == 1

    app, _ = _page(monkeypatch, (_closed_run(), held, two_legs, newest))
    assert _note(app, "Trades") == "excludes 2 left open"
    assert "left open at redeploys" in _tips(app)["Trades"]
    # Without one there is nothing to say.
    closed, _ = _page(monkeypatch, (_closed_run(), newest))
    assert _note(closed, "Trades") is None


def test_parts_that_cannot_be_explained_are_blank_with_the_reason(monkeypatch) -> None:
    from tests.console.test_monitoring import _results
    from tests.console.test_pages import _findings

    run = _closed_run()
    run.events.clear()
    app, _ = _page(monkeypatch, (run,))
    tiles = _results(app)
    html = "".join(item.proto.body for item in app.get("html"))
    assert "1,000 → 894 USD" in html and tiles["Net P&L (USD)"] == "-106"
    assert not any(line.text.startswith("Net P&L:") for line in _findings(app))
    assert any("closed trades do not explain" in caption.value for caption in app.caption)


def test_reads_before_a_time_differ_from_the_plain_ones_only_by_that_bound() -> None:
    bound = " AND (back > 0 OR ts < %s)"
    assert queries.OPEN_POSITIONS_BEFORE.replace(bound, "") == queries.OPEN_POSITIONS
    assert queries.OPEN_POSITIONS_BEFORE.count("%s") == queries.OPEN_POSITIONS.count("%s") + 1


def test_a_day_bar_over_a_weekend_has_the_fills_of_all_of_it() -> None:
    """A broker stamps a fill inside its bar, here on the Monday of a bar that opened on Friday."""
    friday = pd.Timestamp("2026-11-06 15:00", tz="Asia/Taipei")
    bar = pd.DataFrame({"ts": [friday], "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0})
    run = Run("a", friday - pd.Timedelta(days=1))
    run.now = pd.Timestamp("2026-11-09 11:00", tz="Asia/Taipei")
    run.fill("buy", 2, 100.0)
    run.now += HOUR
    run.fill("sell", 2, 110.0)
    run.now = friday
    run.bar(A=110.0)
    run.bar_end = stored(bar, "D1", "XTAIFEX")["available_at"].iloc[0]
    # A trade whose fills were left out would be P&L that nothing explains, which is refused.
    result = _parts(run)
    assert result["closed_pnl"] == pytest.approx(result["net_pnl"]) and result["net_pnl"] > 0
    assert result["open_pnl"] == result["left_open_pnl"] == 0
