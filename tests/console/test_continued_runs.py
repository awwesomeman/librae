"""Runs that continue one another are one account to the console.

The engine plays a sim and has its image replaced at every bar; what the console works out of the
rows is held against the same sim never replaced. ``continued_sql_check`` holds the queries that
walk the runs to a database.
"""

from __future__ import annotations

from dataclasses import asdict, fields

import numpy as np
import pandas as pd
import pytest
from librae.console import db, queries
from librae.core.executor import PositionEvent
from librae.core.financing import FinancingCashFlow
from librae.core.metrics import closed_trades
from streamlit.testing.v1 import AppTest

from tests.console import sample_data
from tests.console.sample_data import trade_excursions
from tests.engine.test_financing_cash_flows import _hour, _Targets
from tests.engine.test_sim_continuation import (
    _EVERY_HOUR,
    _SCENARIOS,
    _Crash,
    _Database,
    _JsonStore,
    _play,
    _play_through_a_crash,
    _Sim,
)

_HOUR = pd.Timedelta(hours=1)
_LONG = "one long, added to, reduced, reversed and still held"
_HELD = "one long held to the end beside one that closes"
_AGAIN = "one long closed and opened again"


def _targets(**symbols: dict[int, float]):
    return lambda: _Targets(
        {
            symbol: {_hour(at): size for at, size in steps.items()}
            for symbol, steps in symbols.items()
        }
    )


# The engine's scenarios, and those whose P&L no opposite leg cancels.
_ALL = _SCENARIOS | {
    _LONG: ({"strategy": _targets(PERP={1: 3, 2: 5, 4: 2, 6: -2}, ALT={})}, _EVERY_HOUR),
    _HELD: ({"strategy": _targets(PERP={1: 3}, ALT={1: 1, 5: 0})}, _EVERY_HOUR),
    _AGAIN: ({"strategy": _targets(PERP={1: 3, 3: 2, 4: 0, 6: 2}, ALT={})}, _EVERY_HOUR),
}


def _rows(table: dict, run_ids: list[str]) -> pd.DataFrame:
    """``TRADE_EVENTS`` or ``TRADE_FINANCING`` rows: by run, then as the run made them.

    The database sorts runs by id, which says nothing of when they ran: here the newest is first.
    """
    record = FinancingCashFlow if any("funding" in key for key in table) else PositionEvent
    rows = [
        {"run_id": run_id, **asdict(row)}
        for run_id in reversed(run_ids)
        for key, row in sorted(table.items(), key=lambda item: (item[1].ts, item[0]))
        if key[0] == run_id
    ]
    return pd.DataFrame(rows, columns=["run_id", *(field.name for field in fields(record))])


def _history(kept: _Database, cash: dict[str, float] | None = None) -> pd.DataFrame:
    """``DEPLOYMENT_HISTORY`` rows with every equity point; each run starts as the last ends."""
    rows, start = [], _hour(0)
    for number, run_id in enumerate(kept.runs):
        curve, link = kept.curve_of(run_id), kept.link(run_id)
        last = pd.Timestamp(max(curve)) if curve else None
        for ts, (equity, _) in curve.items():
            rows.append(
                {
                    "run_id": run_id,
                    "config_hash": None,
                    "continued_from": link and link[0],
                    "strategy_version": None,
                    "code_revision": None,
                    "timeframe": "H1",
                    # The point a run takes over with has no bar of its own.
                    "bar_end": last + (pd.Timedelta(microseconds=1) if last.microsecond else _HOUR),
                    "initial_cash": (cash or {}).get(run_id, 100_000.0),
                    "started_at": start + pd.Timedelta(microseconds=number),
                    "ended_at": pd.NaT,
                    "ts": ts,
                    "equity": equity,
                }
            )
        start = max([start, *(pd.Timestamp(ts) + _HOUR for ts in curve)])
    return pd.DataFrame(rows)


def _account(kept: _Database, history: pd.DataFrame | None = None, run_id: str | None = None):
    """The runs, trades and figures of a deployment, as the Performance section works them out."""
    segment = queries.deployment_segment(
        _history(kept) if history is None else history, run_id or kept.runs[-1]
    )
    curve, runs = queries.deployment_history(segment.rows)
    events, financing = (
        queries.recorded_rows(_rows(table, runs.index.tolist()), runs)
        for table in (kept.fills, kept.payments)
    )
    trades = queries.pooled_trades(events, financing, runs)
    parts = queries.split_net_pnl(runs, events, trades, replaced=segment.later)
    result = queries.deployment_result(curve, runs)
    assert sum(parts[part] for part in ("closed_pnl", "open_pnl", "left_open_pnl")) == (
        pytest.approx(result["net_pnl"])
    )
    curve = curve[curve["ts"].dt.microsecond == 0].reset_index(drop=True)
    return runs, trades, curve, result | parts


def _same_trades(found: pd.DataFrame, expected: pd.DataFrame) -> None:
    order = ["exit_at", "symbol", "entry_at"]
    found, expected = (
        trades.drop(columns=["run_id", "held_by", "stretch"]).sort_values(order, ignore_index=True)
        for trades in (found, expected)
    )
    pd.testing.assert_frame_equal(found, expected, check_dtype=False)


def _assert_one_account(sim: _Sim, unbroken: _Sim) -> pd.DataFrame:
    """The runs of ``sim`` show what the single run of ``unbroken`` does. Returns their trades."""
    runs, trades, curve, figures = _account(sim.db)
    _, whole, whole_curve, expected = _account(unbroken.db)

    assert runs.index.tolist() == sim.db.runs
    assert set(runs["origin"]) == {sim.db.runs[0]}
    assert runs["net_pnl"].sum() == pytest.approx(sim.pnl())
    assert figures == pytest.approx(expected, nan_ok=True)
    pd.testing.assert_frame_equal(curve, whole_curve, check_dtype=False)
    _same_trades(trades, whole)
    return trades


@pytest.mark.parametrize("scenario", _ALL)
def test_a_sim_replaced_at_any_bar_shows_what_one_never_replaced_does(scenario) -> None:
    options, polls = _ALL[scenario]
    unbroken = _play(polls, **options)
    every_bar = range(len(polls))
    for replaced_after in [*((bar,) for bar in every_bar), every_bar]:
        _assert_one_account(_play(polls, replaced_after=replaced_after, **options), unbroken)


@pytest.mark.parametrize("save", [1, 2])
def test_so_does_one_whose_process_died_with_rows_past_its_checkpoint(save) -> None:
    options, polls = _ALL[_LONG]
    unbroken = _play(polls, **options)
    for at in range(1, len(polls)):
        _assert_one_account(_play_through_a_crash(polls, at=at, save=save, **options), unbroken)


def test_a_start_that_died_leaves_a_run_that_counts_for_nothing() -> None:
    """It and the start after it both continue the same run."""
    options, polls = _ALL[_LONG]
    sim = _play(polls[:4], **options)
    sim.db.dies_ending_a_run = True
    with pytest.raises(_Crash):
        sim.replace_image()
    sim.db.dies_ending_a_run = False
    sim.replace_image()
    for hour, _ in polls[4:]:
        sim.poll(hour)

    first, *later = sim.db.runs
    assert [sim.db.link(run)[0] for run in later] == [first, first]
    _assert_one_account(sim, _play(polls, **options))


def test_a_trade_names_the_run_that_closed_it_and_every_run_that_held_it() -> None:
    options, polls = _ALL[_HELD]
    sim = _play(polls, replaced_after=(2, 3), **options)
    first, second, third = sim.db.runs
    _, trades, _, figures = _account(sim.db)

    [trade] = trades.to_dict("records")
    assert (trade["run_id"], trade["held_by"]) == (third, [first, second, third])
    assert trade["entry_at"] == _hour(2) and trade["stretch"].runs == (first, second, third)
    # The first run paid part of its financing; its position in PERP is held on, not left open.
    assert not _rows(sim.db.payments, [first]).empty
    assert (figures["left_open"], figures["left_open_pnl"]) == (0, 0)
    assert figures["open_pnl"] > 0


def test_each_run_lists_its_own_exits_with_all_their_costs_and_financing() -> None:
    options, polls = _ALL[_AGAIN]

    def lists(sim: _Sim) -> list[pd.DataFrame]:
        """Closed trades of each run, what it took over read as ``CARRIED_EVENTS`` does."""
        found, taken_over = [], None
        for run_id in sim.db.runs:
            own = tuple(
                _rows(table, [run_id]).drop(columns="run_id")
                for table in (sim.db.fills, sim.db.payments)
            )
            found.append(queries.trade_list(*own, taken_over).drop(columns="cumulative_pnl"))
            taken_over = own
        return found

    # The first run opens the position and exits a third of it; the second exits the rest.
    [whole] = lists(_play(polls, **options))
    first, second = lists(_play(polls, replaced_after=(4,), **options))
    assert (len(first), len(second)) == (1, 1)
    pd.testing.assert_frame_equal(
        pd.concat([first, second], ignore_index=True), whole, check_dtype=False
    )


@pytest.mark.parametrize("scenario", [_HELD, _LONG])
def test_excursions_of_a_trade_cover_the_bars_of_every_run_that_held_it(scenario) -> None:
    options, polls = _ALL[scenario]
    bars = pd.DataFrame({"ts": pd.date_range(_hour(0), periods=9, freq="h")})
    bars = bars.assign(open=100.0, close=100.0, low=100.0, high=100.0)
    bars["available_at"] = bars["ts"] + _HOUR
    # The one held from 02:00 to 06:00 is worst off in the second run and best off in the third.
    bars.loc[3, "low"], bars.loc[5, "high"] = 60.0, 210.0

    def excursions(sim: _Sim, lost: int | None = None) -> pd.DataFrame:
        _, trades, *_ = _account(sim.db)
        # A run stores the bars past the one the run it continues ended on.
        ends = pd.Series([max(sim.db.curve_of(run)) for run in sim.db.runs]).cummax()
        stored = np.append(sim.db.runs, "none")[ends.searchsorted(bars["ts"])]
        frames = pd.DataFrame({"run_id": sim.db.runs, "timeframe": "H1"})
        params, lengths = queries.excursion_params(trades, frames)
        gone = None if lost is None else sim.db.runs[lost]
        read = trade_excursions(
            params, lambda run, *_: bars[(stored == run) & (run != gone)], sim.db.curve_of
        )
        return queries.with_excursions(trades, read)[["mae", "mfe"]].assign(lengths=lengths)

    whole = excursions(_play(polls, **options))
    assert (whole["mae"] > 0).all() and (whole["mfe"] > 0).all()
    pd.testing.assert_frame_equal(excursions(_play(polls, replaced_after=(2, 3), **options)), whole)
    # Half of a trade's bars would show the worst of that half as the whole trade's.
    partly = excursions(_play(polls, replaced_after=(2, 3), **options), lost=1)
    assert partly.loc[0, ["mae", "mfe"]].isna().all()
    # A run replaced before it read a bar had none to store.
    sim = _play(polls[:4], **options)
    sim.replace_image()
    sim.replace_image()
    for hour, feed in polls[4:]:
        sim.poll(hour, **feed)
    assert len(sim.db.runs) == 3 and len(sim.db.curve_of(sim.db.runs[1])) == 1
    pd.testing.assert_frame_equal(excursions(sim), whole)


def test_a_reset_run_starts_over_and_leaves_the_position_behind() -> None:
    options, polls = _ALL[_HELD]
    sim = _play(polls[:4], replaced_after=(1,), **options)
    sim.store = _JsonStore()  # --reset-state
    sim.replace_image()
    for hour, _ in polls[4:]:
        sim.poll(hour)

    first, second, third = sim.db.runs
    assert sim.db.link(third) is None
    runs, _, _, figures = _account(sim.db)
    assert runs["origin"].tolist() == [first, first, third]
    assert (figures["left_open"], figures["open_pnl"]) == (2, 0)
    assert figures["left_open_pnl"] == pytest.approx(runs.loc[[first, second], "net_pnl"].sum())


def test_a_run_with_other_capital_in_between_is_not_the_accounts(monkeypatch) -> None:
    options, polls = _ALL[_LONG]
    unbroken = _play(polls, **options)
    sim = _play(polls[:3], **options)
    sim.initial_cash = 50_000.0
    sim.replace_image()
    sim.poll(4)
    sim.initial_cash = 100_000.0
    sim.replace_image()
    for hour, _ in polls[3:]:
        sim.poll(hour)

    first, other, last = sim.db.runs
    assert sim.db.link(last)[0] == first
    history = _history(sim.db, {other: 50_000.0})
    # The runs overlap in bars, as the last works through those the account missed.
    history.loc[history["run_id"] == last, "started_at"] += _HOUR * 2
    runs, trades, _, figures = _account(sim.db, history)
    assert runs.index.tolist() == [first, last]
    assert figures == pytest.approx(_account(unbroken.db)[3], nan_ok=True)
    _same_trades(trades, _account(unbroken.db)[1])
    assert _account(sim.db, history, other)[0].index.tolist() == [other]
    assert queries.deployment_segment(history, other).earlier_cash == 100_000.0

    # With the first run past the limit on those read, the last does not begin a deployment.
    monkeypatch.setattr(queries, "DEPLOYMENT_RUNS", 1)
    assert queries.deployment_segment(history[history["run_id"] != first], last).rows.empty


@pytest.mark.parametrize("reset", [False, True])
def test_what_a_run_took_over_from_one_no_longer_stored_is_refused_not_guessed(reset) -> None:
    """Also where no fill shows it: the second run opens ALT and leaves PERP as it was."""
    options = {"strategy": _targets(PERP={1: 3}, ALT={5: 1})}
    sim = _play(_EVERY_HOUR[:-1], replaced_after=(3,), **options)
    first, second = sim.db.runs
    if reset:
        sim.store = _JsonStore()
        sim.replace_image()
        sim.poll(_EVERY_HOUR[-1][0])
    history = _history(sim.db)
    assert _account(sim.db, history, second)[3]["left_open"] == (2 if reset else 0)
    with pytest.raises(ValueError, match="continues one that is not stored"):
        _account(sim.db, history[history["run_id"] != first], second)


def test_runs_that_name_themselves_or_each_other_are_worked_out_all_the_same() -> None:
    """No engine writes such a link."""
    options, polls = _ALL[_LONG]
    sim = _play(polls, replaced_after=(3,), **options)
    first, second = sim.db.runs
    history = _history(sim.db)
    expected = _account(sim.db, history)[3]
    for link in (first, second):
        history.loc[history["run_id"] == first, "continued_from"] = link
        assert _account(sim.db, history)[3] == pytest.approx(expected, nan_ok=True)


def test_a_run_replaced_before_its_first_point_leaves_nothing_to_miss() -> None:
    """The run after it names one that has no equity, and opened all it holds itself."""
    options, polls = _ALL[_LONG]
    sim = _play([], **options)
    sim.replace_image()
    for hour, _ in polls:
        sim.poll(hour)
    first, second = sim.db.runs
    assert sim.db.link(second)[0] == first and not sim.db.curve_of(first)
    assert _account(sim.db)[3] == pytest.approx(
        _account(_play(polls, **options).db)[3], nan_ok=True
    )


def test_runs_without_a_link_are_worked_out_one_by_one() -> None:
    """Each run's trades are its own, and what it held when replaced was left open."""
    options, polls = _ALL[_LONG]
    sim = _play(polls[:3], **options)
    for hour, _ in polls[3:]:
        sim.store = _JsonStore()
        sim.replace_image()
        sim.poll(hour)
    runs, trades, _, figures = _account(sim.db)
    assert runs["origin"].tolist() == runs.index.tolist() == sim.db.runs

    alone, left = [], 0.0
    for run_id in reversed(sim.db.runs):
        events, financing = (_rows(table, [run_id]) for table in (sim.db.fills, sim.db.payments))
        if events.empty:
            continue
        own = closed_trades(events, financing).assign(run_id=run_id)
        alone.append(own)
        if run_id != sim.db.runs[-1]:
            left += runs.loc[run_id, "net_pnl"] - own["net_pnl"].sum()
    expected = pd.concat([own for own in alone if len(own)] or alone, ignore_index=True)
    pd.testing.assert_frame_equal(trades[expected.columns], expected, check_dtype=False)
    assert trades["held_by"].tolist() == [[run_id] for run_id in trades["run_id"]]
    assert figures["left_open_pnl"] == pytest.approx(left)


def _page(monkeypatch, changes: dict, script: str) -> AppTest:
    """A page of the sample data, with the reads in ``changes`` answered by it instead."""

    def read(sql, params=()):
        found = sample_data.query(sql, params)
        return changes[sql](found) if sql in changes else found

    monkeypatch.setattr(db, "query", read)
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from librae.console import common\n"
        f"from librae.console.views import {script}\n"
        "st.session_state.setdefault(common.SECTION_KEY, 'Positions')\n"
        "st.session_state.setdefault(common.STRATEGY_KEY, 'Momentum Trend')\n"
        "st.session_state.setdefault(common.MODE_KEY, 'sim')\n"
        f"common.sidebar()\n{script}.render()",
        default_timeout=30,
    ).run()
    assert not app.exception
    return app


def test_closed_trades_of_a_run_list_what_it_took_over_whole(monkeypatch) -> None:
    def closed(changes: dict) -> pd.DataFrame:
        return _page(monkeypatch, changes, "strategy").dataframe[1].value

    whole = closed({})
    paid = sample_data.query(queries.FINANCING_CASH_FLOWS, ("run-trend", "USD-main"))
    trade = whole[whole["entry_at"].isin(paid["entry_at"])].iloc[-1]
    cut = trade["exit_at"] - _HOUR

    def own(rows: pd.DataFrame) -> pd.DataFrame:
        return rows[rows["ts"] > cut].reset_index(drop=True)

    def carried(table: str):
        """The rows before the cut of the position held then, oldest first."""
        rows = sample_data.query(table, ("run-trend", "USD-main"))
        held = (rows["symbol"] == trade["symbol"]) & (rows["entry_at"] == trade["entry_at"])
        return lambda _: queries.oldest_first(rows[(rows["ts"] <= cut) & held])

    replaced = {queries.POSITION_EVENTS: own, queries.FINANCING_CASH_FLOWS: own}
    taken_over = {
        queries.CARRIED_EVENTS: carried(queries.POSITION_EVENTS),
        queries.CARRIED_FINANCING: carried(queries.FINANCING_CASH_FLOWS),
    }
    first = closed(replaced | taken_over).iloc[-1]
    assert (first["exit_at"], first["entry_at"]) == (trade["exit_at"], trade["entry_at"])
    assert first["net_pnl"] == pytest.approx(trade["net_pnl"])
    # On its own rows the run would list it without the financing paid before.
    assert closed(replaced).iloc[-1]["net_pnl"] != pytest.approx(trade["net_pnl"])


def test_the_signals_page_measures_nothing_before_a_runs_own_first_bar(monkeypatch) -> None:
    """Its latest prices are then those of the run it continues."""
    no_bars = {queries.SIGNAL_SYMBOLS: lambda found: found.assign(first_bar=pd.NaT)}
    app = _page(monkeypatch, no_bars, "signal")
    assert any("stored no bars" in item.value for item in app.info)
