"""KPIs of a run that continues another: its own period, with its trades whole."""

from __future__ import annotations

from dataclasses import asdict
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from librae.core.metrics import closed_trades
from librae.core.utils import make_event_id
from librae.db import timescale_reader
from librae.db.timescale_reader import derive_closed_trades, get_continued_run
from librae.db.timescale_writer import refresh_performance

from tests.engine.test_sim_continuation import _EVERY_HOUR, _SCENARIOS, _play, _Sim


@pytest.fixture
def stored(monkeypatch):
    """The readers over what a ``_Sim``'s runs wrote, and the runs whose events were read."""
    read: list[str] = []

    def install(sim: _Sim) -> list[str]:
        db = sim.db

        def events(run_id, *, account_id, **_kwargs):
            read.append(run_id)
            rows = [
                {"event_id": make_event_id(run_id, number), **asdict(fill)}
                for number, fill in db.fills_of(run_id).items()
            ]
            return pd.DataFrame(rows).rename(columns={"ts": "_time"})

        def payments(run_id, *, account_id, **_kwargs):
            rows = [asdict(paid) for key, paid in db.payments.items() if key[0] == run_id]
            return pd.DataFrame(rows).rename(columns={"ts": "_time"})

        def curve(run_id, *, account_id, **_kwargs):
            points = db.curve_of(run_id).items()
            return pd.DataFrame([{"_time": ts, "equity": equity} for ts, (equity, _) in points])

        monkeypatch.setattr(timescale_reader, "load_position_events", events)
        monkeypatch.setattr(timescale_reader, "load_financing_cash_flows", payments)
        monkeypatch.setattr(timescale_reader, "load_equity_curve", curve)
        monkeypatch.setattr(timescale_reader, "get_continued_run", db.link)
        return read

    return install


def _performance_of(sim: _Sim) -> list[dict]:
    """Each run's ``strategy_performance`` row, refreshed from what is stored."""
    config = sim.runner._config
    rows = []
    for run_id in sim.db.runs:
        with patch("librae.db.timescale_writer.write_strategy_performance") as write:
            refresh_performance(run_id, config.account_id, config=config)
        _, _, _, initial_cash, final_equity, net_pnl, metrics = write.call_args.args
        rows.append(
            {
                "initial_cash": initial_cash,
                "final_equity": final_equity,
                "net_pnl": net_pnl,
                **asdict(metrics),
            }
        )
    return rows


@pytest.mark.parametrize(
    "scenario",
    [
        "a position added to, reduced and reversed",
        "a grouped decision queued",
        "a drawdown exit queued",
    ],
)
def test_the_runs_of_one_account_add_up_to_it(stored, scenario) -> None:
    """Three runs of an account nobody replaced: P&L, trades and costs are
    counted once each, in the run that made them."""
    options, polls = _SCENARIOS[scenario]
    unbroken = _play(polls, **options)
    stored(unbroken)
    [whole] = _performance_of(unbroken)
    sim = _play(polls, replaced_after=(2, 4), **options)
    stored(sim)

    runs = _performance_of(sim)

    assert len(runs) == 3
    assert {row["initial_cash"] for row in runs} == {100_000.0}
    assert whole["net_pnl"] == pytest.approx(sim.runner._cash - 100_000.0)
    for total in ("net_pnl", "trades", "total_commission", "total_slippage", "total_tax"):
        assert sum(row[total] or 0 for row in runs) == pytest.approx(whole[total]), total
    account = sim.runner._config.account_id
    trades = [
        trade
        for run_id in sim.db.runs
        for trade in derive_closed_trades(run_id, account, continued=sim.db.link(run_id)).to_dict(
            "records"
        )
    ]
    assert trades == unbroken.db.account()["trades"]
    assert sum(trade["net_pnl"] for trade in trades) == pytest.approx(whole["net_pnl"])


def test_fills_the_earlier_run_made_past_its_checkpoint_are_not_read(stored) -> None:
    """It adds to the position twice in the tables, once in the account."""
    from copy import deepcopy

    sim = _play(_EVERY_HOUR[:3])
    checkpointed = deepcopy(sim.store)
    sim.poll(4)
    sim.store = checkpointed
    sim.replace_image()
    for hour, _ in _EVERY_HOUR[3:]:
        sim.poll(hour)
    stored(sim)
    second = sim.db.runs[1]

    trades = derive_closed_trades(
        second, sim.runner._config.account_id, continued=sim.db.link(second)
    )

    assert trades.to_dict("records") == sim.db.account()["trades"]


def test_earlier_runs_are_read_only_back_to_the_open_of_what_the_run_touched(stored) -> None:
    sim = _play(_EVERY_HOUR, replaced_after=(0, 3, 6))
    read = stored(sim)
    account = sim.runner._config.account_id
    first, second, third, fourth = sim.db.runs
    assert [len(sim.db.fills_of(run)) for run in sim.db.runs] == [0, 4, 6, 2]

    expected = {second: [second], third: [third, second], fourth: [fourth, third], first: [first]}
    for run_id, runs in expected.items():
        read.clear()
        derive_closed_trades(run_id, account, continued=sim.db.link(run_id))
        assert read == runs


def test_carried_events_shape_later_trades_without_being_trades() -> None:
    sim = _play(_EVERY_HOUR)
    events = pd.DataFrame([asdict(fill) for fill in sim.db.fills_of(sim.db.runs[0]).values()])
    payments = pd.DataFrame([asdict(paid) for paid in sim.db.payments.values()])
    trades = closed_trades(events, payments)
    first_exit = int((events["event_type"] == "reduce").idxmax())

    later = closed_trades(events, payments, carried_events=first_exit + 1)

    pd.testing.assert_frame_equal(later, trades.iloc[1:].reset_index(drop=True))
    assert closed_trades(events, payments, carried_events=len(events)).empty


@pytest.mark.parametrize("row", [("run-1", 7), None])
def test_the_link_is_read_from_the_runs_own_events(row) -> None:
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.cursor.return_value.fetchone.return_value = row

    with patch("librae.db.timescale_reader.get_conn", return_value=connection):
        assert get_continued_run("run-2") == row

    sql, params = connection.cursor.return_value.execute.call_args.args
    assert "detail->>'continued_from'" in sql
    assert params == ("run-2",)
