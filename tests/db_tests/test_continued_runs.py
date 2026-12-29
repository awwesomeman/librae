"""KPIs of a run that continues another: its own period, with its trades whole."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from librae.core.cost_model import CostModel
from librae.core.metrics import closed_trades
from librae.db import timescale_reader
from librae.db.timescale_reader import derive_closed_trades, get_continued_run
from librae.db.timescale_writer import refresh_performance, save_run_continuation
from librae.live.engine import LiveTrader

from tests.engine.test_financing_cash_flows import _hour, _Targets
from tests.engine.test_sim_continuation import (
    _EVERY_HOUR,
    _SCENARIOS,
    _Database,
    _FailsOnTheFourthBar,
    _pair_targets,
    _play,
    _play_through_a_crash,
    _Sim,
)

_COSTS = CostModel(
    multiplier=10.0,
    commission_rate=0.001,
    min_commission=0.0,
    slippage_ticks=1.0,
    tick_size=0.01,
    tax_rate=0.0005,
)
_COUNTED = ("net_pnl", "trades", "total_commission", "total_slippage", "total_tax")


@pytest.fixture(autouse=True)
def read_runs(monkeypatch) -> list[str]:
    """The KPIs are recomputed when the engine asks, over what the runs wrote.

    Returns the runs whose events are read, in order.
    """
    read: list[str] = []
    current: list[_Database] = []

    def table(rows) -> pd.DataFrame:
        return pd.DataFrame(rows).rename(columns={"ts": "_time"})

    def events(run_id, *, account_id, **_kwargs):
        read.append(run_id)
        return table([asdict(fill) for fill in current[-1].fills_of(run_id).values()])

    def payments(run_id, *, account_id, **_kwargs):
        paid = sorted(current[-1].payments.items(), key=lambda item: item[0][3])
        return table([asdict(payment) for key, payment in paid if key[0] == run_id])

    def curve(run_id, *, account_id, **_kwargs):
        points = current[-1].curve_of(run_id).items()
        return pd.DataFrame([{"_time": ts, "equity": equity} for ts, (equity, _) in points])

    def refresh(db, run_id, account_id):
        current.append(db)
        with patch("librae.db.timescale_writer.write_strategy_performance") as write:
            ended = run_id != db.runs[-1]
            refresh_performance(run_id, account_id, config=db.config, ended=ended)
        if write.called:
            *_, initial_cash, final_equity, net_pnl, metrics = write.call_args.args
            db.kpis[run_id] = {
                "initial_cash": initial_cash,
                "final_equity": final_equity,
                "net_pnl": net_pnl,
                **asdict(metrics),
            }

    monkeypatch.setattr(timescale_reader, "load_position_events", events)
    monkeypatch.setattr(timescale_reader, "load_financing_cash_flows", payments)
    monkeypatch.setattr(timescale_reader, "load_equity_curve", curve)
    monkeypatch.setattr(timescale_reader, "get_continued_run", lambda run: current[-1].link(run))
    monkeypatch.setattr(_Database, "refresh", refresh)
    return read


def _trades_of(sim: _Sim, run_id: str) -> list[dict]:
    earlier, _ = sim.db.link(run_id) or (None, None)
    trades = derive_closed_trades(run_id, sim.db.config.account_id, continued_from=earlier)
    return trades.to_dict("records")


def _total(sim: _Sim) -> dict[str, float]:
    """The runs' stored KPIs added up; a run without any has made nothing yet."""
    return {name: sum(row[name] or 0 for row in sim.db.kpis.values()) for name in _COUNTED}


@pytest.mark.parametrize("scenario", _SCENARIOS)
def test_the_runs_of_one_account_add_up_to_it(scenario) -> None:
    """P&L, trades and costs are counted once each, in the run that made them."""
    options, polls = _SCENARIOS[scenario]
    options = {**options, "cost_model": _COSTS}
    unbroken = _play(polls, **options)
    whole = _total(unbroken)
    assert whole["net_pnl"] == pytest.approx(unbroken.pnl()) != 0
    assert whole["total_commission"] > 0

    cuts = range(len(polls))
    for replaced_after in [*((cut,) for cut in cuts), (2, 4), cuts]:
        sim = _play(polls, replaced_after=replaced_after, **options)

        assert _total(sim) == pytest.approx(whole), replaced_after
        assert {row["initial_cash"] for row in sim.db.kpis.values()} == {100_000.0}


@pytest.mark.parametrize("save", [1, 2])
@pytest.mark.parametrize("scenario", _SCENARIOS)
def test_they_add_up_when_the_earlier_run_died_before_its_checkpoint(scenario, save) -> None:
    """Its KPIs counted the bar it had written, which the next run counts now."""
    options, polls = _SCENARIOS[scenario]
    options = {**options, "cost_model": _COSTS}
    whole = _total(_play(polls, **options))

    for at in range(len(polls)):
        sim = _play_through_a_crash(polls, at=at, save=save, **options)

        assert _total(sim) == pytest.approx(whole), at


@pytest.mark.parametrize("reset_first", [False, True])
def test_they_add_up_as_soon_as_a_halted_run_is_replaced(reset_first) -> None:
    """The bar it failed on is the next run's, whichever image lifts the halt."""
    unbroken = _play(_EVERY_HOUR, cost_model=_COSTS)
    sim = _play(_EVERY_HOUR[:3], strategy=_FailsOnTheFourthBar, cost_model=_COSTS)
    first = sim.runner.run_id
    sim.at(4)
    halted = LiveTrader.CONSECUTIVE_ERROR_THRESHOLD
    if reset_first:
        # Lifted while the old image still runs, which then fails on the bar again.
        runner = sim.runner
        runner._sleep = lambda _seconds: runner._halted and runner.request_halt_reset()
        runner.run(max_iterations=halted + 1)
    else:
        sim.runner.run(max_iterations=halted)
    assert sim.runner._halted is not reset_first
    sim.strategy = lambda: _Targets(_pair_targets())
    sim.replace_image()

    # The reset valued the account on the bar's fills; without one, the bar's
    # P&L waits for its point, which the next poll writes.
    taken_over = sim.runner._prev_equity - sim.initial_cash
    kept = sim.db.curve_of(first)
    assert max(kept) == _hour(3 if reset_first else 2)
    # A reset starts the drawdown over, but no point changes its equity.
    curve = unbroken.db.account()["curve"]
    assert {ts: equity for ts, (equity, _) in kept.items()} == {ts: curve[ts][0] for ts in kept}
    assert (taken_over == pytest.approx(sim.pnl())) is reset_first
    assert _total(sim)["net_pnl"] == pytest.approx(taken_over) != 0
    assert sim.db.pnl() == pytest.approx(taken_over)
    for hour in range(4, 9 if reset_first else 5):
        sim.poll(hour)
    assert (sim.runner._positions == {}) is reset_first
    assert _total(sim)["net_pnl"] == pytest.approx(sim.pnl())
    assert sim.db.pnl() == pytest.approx(sim.pnl())


def test_a_trade_held_across_runs_is_whole_in_the_one_that_closes_it() -> None:
    unbroken = _play(_EVERY_HOUR, cost_model=_COSTS)
    sim = _play(_EVERY_HOUR, replaced_after=(2, 4), cost_model=_COSTS)

    trades = [_trades_of(sim, run) for run in sim.db.runs]

    assert [len(made) for made in trades] == [0, 2, 4]
    assert [trade for made in trades for trade in made] == unbroken.db.account()["trades"]
    assert all(trade["financing"] for trade in trades[1])


class _ReducedHedge(_Targets):
    """PERP against ALT as one order group, halved on one bar and closed on a later one."""

    def __init__(self) -> None:
        steps = {_hour(1): 4.0, _hour(3): 2.0, _hour(5): 0.0}
        super().__init__({"PERP": steps, "ALT": {at: -size for at, size in steps.items()}})

    def on_bar(self, ctx):
        return [replace(intent, group_id="hedge") for intent in super().on_bar(ctx)]


def test_a_group_with_exits_in_two_runs_is_a_trade_in_each() -> None:
    options = {"strategy": _ReducedHedge, "cost_model": _COSTS}
    whole = _total(_play(_EVERY_HOUR, **options))
    sim = _play(_EVERY_HOUR, replaced_after=(4,), **options)

    assert whole["trades"] == 1
    assert [sim.db.kpis[run]["trades"] for run in sim.db.runs] == [1, 1]
    assert _total(sim) == pytest.approx(whole | {"trades": 2})


def test_a_run_that_continues_none_counts_from_its_configured_cash() -> None:
    """Whatever its first stored point is."""
    sim = _play(_EVERY_HOUR[:4], cost_model=_COSTS)
    [run] = sim.db.runs
    for ts in list(sim.db.curve_of(run))[:2]:
        del sim.db.equity[run, ts]

    sim.db.on_performance(run, sim.db.config.account_id)

    assert sim.db.kpis[run]["net_pnl"] == pytest.approx(sim.pnl()) != 0


@pytest.mark.parametrize("scenario", _SCENARIOS)
def test_a_run_of_one_bar_keeps_its_baseline_until_it_ends(scenario) -> None:
    """No costs known is not costs of nothing; once it ends, its KPIs must not
    count what its successor makes again."""
    options, polls = _SCENARIOS[scenario]
    sim = _Sim(cost_model=_COSTS, **options)
    # A restart recomputes the KPIs at the next point, here the first.
    sim.deploy()
    hour, feed = polls[0]
    sim.poll(hour, **feed)
    [run] = sim.db.runs
    assert len(sim.db.curve_of(run)) == 1
    assert sim.db.kpis == {}

    sim.replace_image()
    assert sim.db.kpis[run]["net_pnl"] == 0.0
    assert set(sim.db.kpis) == {run}


def test_earlier_runs_are_read_only_back_to_the_open_of_what_the_run_touched(read_runs) -> None:
    sim = _play(_EVERY_HOUR, replaced_after=(0, 3, 6))
    first, second, third, fourth = sim.db.runs
    assert [len(sim.db.fills_of(run)) for run in sim.db.runs] == [0, 4, 6, 2]

    expected = {second: [second], third: [third, second], fourth: [fourth, third], first: [first]}
    for run_id, runs in expected.items():
        read_runs.clear()
        _trades_of(sim, run_id)
        assert read_runs == runs


def test_carried_events_shape_later_trades_without_being_trades() -> None:
    sim = _play(_EVERY_HOUR)
    events = pd.DataFrame([asdict(fill) for fill in sim.db.fills_of(sim.db.runs[0]).values()])
    payments = pd.DataFrame([asdict(paid) for paid in sim.db.payments.values()])
    trades = closed_trades(events, payments)
    first_exit = int((events["event_type"] == "reduce").idxmax())

    later = closed_trades(events, payments, carried_events=first_exit + 1)

    pd.testing.assert_frame_equal(later, trades.iloc[1:].reset_index(drop=True))
    assert closed_trades(events, payments, carried_events=len(events)).empty


@pytest.mark.parametrize("row", [("run-1", 100_250.5), None])
def test_the_link_is_read_from_the_runs_own_events(row) -> None:
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.cursor.return_value.fetchone.return_value = row

    with patch("librae.db.timescale_reader.get_conn", return_value=connection):
        assert get_continued_run("run-2") == row

    sql, params = connection.cursor.return_value.execute.call_args.args
    assert "detail->>'continued_from'" in sql
    assert params == ("run-2",)


class _Cursor:
    """Answers ``save_run_continuation``'s reads and keeps what it executed."""

    def __init__(self, *, mode: str | None, last_row: tuple | None = None) -> None:
        self.executed: list[tuple[str, tuple]] = []
        self.rowcount = 1
        self._mode, self._last_row = mode, last_row

    def execute(self, sql: str, params: tuple) -> None:
        self.executed.append((" ".join(sql.split()), params))

    def fetchone(self):
        if "SELECT mode" in self.executed[-1][0]:
            return self._mode and (self._mode,)
        return self._last_row

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        pass


_LINK = {
    "halted": False,
    "continued_from": "run-1",
    "event_sequence": 6,
    "opening_equity": 100_250.5,
    "last_point": {
        "ts": "2026-01-01T03:00:00+00:00",
        "drawdown": -0.01,
        "period_return": 0.002,
        "gross_exposure": 0.5,
        "net_exposure": 0.0,
        "concentration": 0.25,
        "turnover": 0.1,
    },
    "financing_from": {
        "funding": {"PERP": "2026-01-01T03:00:00+00:00"},
        "borrow": {"PERP": "0001-01-01T00:00:00.000001+00:00"},
    },
}


def _continue(cursor: _Cursor, link: dict = _LINK) -> list[tuple[str, tuple]]:
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.cursor.return_value = cursor
    with patch("librae.db.timescale_writer.get_conn", return_value=connection) as get_conn:
        save_run_continuation(
            "run-2",
            datetime(2026, 1, 1, 5, tzinfo=UTC),
            link,
            account_id="alpha",
            currency="USDT",
            strategy_name="pair",
        )
    get_conn.assert_called_once()
    return cursor.executed


_LAST_TS = datetime(2026, 1, 1, 3, tzinfo=UTC)


@pytest.mark.parametrize(
    ("last_row", "rewritten_as_exposed"),
    [
        pytest.param((100_250.5, _LAST_TS, False), None, id="as the checkpoint has it"),
        pytest.param((100_000.0, _LAST_TS, False), False, id="decided again since"),
        pytest.param((100_000.0, _LAST_TS, None), True, id="written before exposure was kept"),
        pytest.param((100_000.0, _hour(2), False), True, id="never written"),
        pytest.param(None, True, id="no point written"),
    ],
)
def test_the_link_ends_the_earlier_run_in_its_own_transaction(
    last_row, rewritten_as_exposed
) -> None:
    executed = _continue(_Cursor(mode="sim", last_row=last_row))

    deletes = [(sql, params) for sql, params in executed if sql.startswith("DELETE")]
    assert [sql.split()[2] for sql, _ in deletes] == [
        "position_events",
        "financing_cash_flows",
        "financing_cash_flows",
        "equity_curve",
    ]
    assert all(params[:2] == ("run-1", "alpha") for _, params in deletes)
    columns = ("ts", "run_id", "equity", "period_return", "gross_exposure", "turnover", "exposed")
    points = [
        dict(zip(re.findall(r"\w+", sql.split("(")[1].split(")")[0]), params, strict=True))
        for sql, params in executed
        if sql.startswith("INSERT INTO equity_curve")
    ]
    rewritten = (_LAST_TS, "run-1", 100_250.5, 0.002, 0.5, 0.1, rewritten_as_exposed)
    opening = (_LAST_TS - timedelta(microseconds=1), "run-2", 100_250.5, 0.0, 0.5, 0.0, True)
    assert [tuple(point[column] for column in columns) for point in points] == (
        [opening] if rewritten_as_exposed is None else [rewritten, opening]
    )
    sql, (_, run_id, event_type, _, detail) = executed[-1]
    assert sql.startswith("INSERT INTO runtime_events")
    assert (run_id, event_type) == ("run-2", "state_recovered")
    removed = {"position_events": 1, "financing_cash_flows": 2, "equity_curve": 1}
    assert json.loads(detail) == _LINK | {"removed": removed}


@pytest.mark.parametrize("last_point", [_LINK["last_point"], None])
def test_the_runs_baseline_is_the_equity_it_took_over(last_point) -> None:
    """Not the configured cash it was registered with, until its KPIs are first computed."""
    executed = _continue(_Cursor(mode="sim"), _LINK | {"last_point": last_point})

    [(sql, params)] = [entry for entry in executed if "strategy_performance" in entry[0]]
    assert sql == (
        "UPDATE strategy_performance SET final_equity = %s WHERE run_id = %s AND account_id = %s"
        " AND net_pnl = 0"
    )
    assert params == (100_250.5, "run-2", "alpha")


@pytest.mark.parametrize("mode", ["live", "backtest", None])
def test_only_a_sim_is_ever_ended(mode) -> None:
    cursor = _Cursor(mode=mode)

    with pytest.raises(ValueError, match="can only continue a stored sim run, not run-1"):
        _continue(cursor)

    assert len(cursor.executed) == 1
