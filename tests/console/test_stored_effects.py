"""What a backtest stores of its signals: that it is the page's, and that it can fail or be missing
without a trace on the run. ``stored_effects_check`` does the same on a real database."""

from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import psycopg2
import psycopg2.extras
import pytest
from librae.backtest.engine import Backtest
from librae.console import queries
from librae.core.cost_model import CostModel
from librae.core.signal_strength import measure_run_strength
from librae.db import signal_effects, timescale_writer
from librae.db.signal_effects import load_signal_effect, write_signal_effects
from librae.db.signal_strength import load_signal_strength, write_signal_strength

from tests.console import signal_reference
from tests.console.stored_effects_check import (
    RUNS,
    SYMBOL,
    a_run,
    assert_same_effect,
    assert_same_strength,
    some_bars,
    strength_on_opening,
    worked_out_on_opening,
)
from tests.engine.test_backtest_warmup import _24_7_and_xnys, _calendars_config, _FlipEach


def measured(run, bars, signals):
    return measured_both(run, bars, signals)[0]


def measured_both(run, bars, signals):
    (subscription,) = run.run_metadata.primary_subscriptions
    return timescale_writer._measure_signals(
        subscription,
        bars,
        {"entry": signals, "exit": None},
        run.position_events,
        run.run_metadata.started_at,
        run.account.equity_curve[0].ts,
    )


def some_signals(bars: pd.DataFrame, rng: np.random.Generator, first: int = 0) -> pd.Series:
    fires = bars.index[first:][rng.random(len(bars) - first) < 0.2]
    return pd.Series(rng.choice([-1.0, 1.0], len(fires)), index=fires)


def graded_signals(bars: pd.DataFrame, rng: np.random.Generator, first: int = 0) -> pd.Series:
    return some_signals(bars, rng, first).map(lambda way: way * rng.uniform(0.5, 1.5))


@pytest.mark.parametrize(
    ("ts", "how"),
    [
        (pd.date_range("2026-03-01", periods=1_500, freq="h", tz="UTC"), {"decided_at": 60}),
        (
            pd.date_range("2026-10-05", periods=8_000, freq="10min", tz="UTC"),
            {"timeframe": "M10", "calendar_id": "XTAIFEX", "contract": "TX202611"},
        ),
        (
            pd.date_range("2026-10-05", periods=8_000, freq="10min", tz="UTC"),
            {"timeframe": "M10", "calendar_id": "XTAIFEX", "held": (3,)},
        ),
    ],
    ids=["after a warm-up", "a rolled series", "a venue alias"],
)
def test_every_figure_is_the_one_the_page_works_out(ts, how) -> None:
    """A run with stored figures and one without are measured alike: over the same lengths, from
    the same bar on, and without the same windows."""
    rng = np.random.default_rng(1)
    bars = some_bars(ts, rng)
    run, signals = a_run(bars, **how), graded_signals(bars, rng, how.get("decided_at", 0))
    found, strength = measured_both(run, bars, signals)
    recorded = pd.DataFrame({"ts": signals.index, "signal_value": signals.to_numpy()})
    rows = bars.rename_axis("ts").reset_index()

    def read(sql: str, params: tuple) -> pd.DataFrame:
        if sql != queries.SIGNAL_SYMBOLS:
            return signal_reference.answers(sql, params, rows, recorded)
        facts = signal_reference.symbol_facts(rows, pd.Timestamp(run.run_metadata.started_at))
        facts |= {"calendar_id": how.get("calendar_id"), "rolled": "contract" in how, "long": True}
        facts |= {"positive_graded": True, "negative_graded": True}
        facts |= {"graded": True, "recorded": len(signals)}
        facts["median_held"] = np.median(how.get("held", (10, 12, 40)))
        signs = {"positive": (signals > 0).sum(), "negative": (signals < 0).sum()}
        return pd.DataFrame([{"signal_type": "entry", "symbol": SYMBOL, **signs, **facts}])

    assert set(found) == {(SYMBOL, "entry", 1), (SYMBOL, "entry", -1)}
    for (_, kind, side), effect in found.items():
        assert_same_effect(effect, worked_out_on_opening(read, run.run_metadata, kind, side))
        assert bool(effect.at[max(effect.at)].crosses) == ("calendar_id" in how)
        ours = strength[SYMBOL, "entry", side]
        assert_same_strength(ours, strength_on_opening(read, run.run_metadata, kind, side))
        assert list(ours) == list(effect.at) and not ours[1].levels.empty
        assert ours[1].count == effect.by_bars["count"].iloc[0]


def test_each_symbol_is_measured_from_the_first_bar_the_engine_decided_on() -> None:
    """Of symbols whose days start apart, the one whose bar ends first is decided on first, and
    the account is valued as that bar is available, not at its start."""
    data = _24_7_and_xnys()
    for start in (None, "2026-01-06"):
        config = _calendars_config({"A": "24/7", "B": "XNYS"}, 4, mode="backtest", start=start)
        strategy = _FlipEach(pd.Timestamp("2026-01-26", tz="UTC"))
        backtest = Backtest(data, strategy, config=config, cost_model=CostModel.zero())
        backtest.run()
        run = backtest.build_output()
        first = run.account.equity_curve[0].ts
        assert run.run_metadata.started_at < first
        for subscription in run.run_metadata.primary_subscriptions:
            symbol = subscription.symbol
            bars = data.xs(symbol, level="symbol")
            opens = {ctx.bars[symbol]["open"] for ctx in strategy.calls if symbol in ctx.bars}
            assert bars["open"].is_unique
            since = timescale_writer._first_decided(
                subscription, bars.index, bars, run.run_metadata.started_at, first
            )
            assert bars["open"].isin(opens).tolist() == (bars.index >= since).tolist()


def test_signals_of_both_ways_that_do_not_say_which_are_not_stored() -> None:
    """The page does not measure them either: a rise is good for one and bad for another."""
    rng = np.random.default_rng(6)
    bars = some_bars(pd.date_range("2026-03-01", periods=300, freq="h", tz="UTC"), rng)
    signals = some_signals(bars, rng)
    both = a_run(bars)
    both = replace(
        both, position_events=both.position_events + a_run(bars, side="short").position_events
    )
    assert not measured(both, bars, signals.abs())
    # A sign tells them apart, and so does having traded one way only. Without any trade they are
    # read as buys, as the page says.
    assert [side for _, _, side in measured(both, bars, signals)] == [1, -1]
    for run in (a_run(bars), replace(both, position_events=())):
        assert list(measured(run, bars, signals.abs())) == [(SYMBOL, "entry", 0)]


def test_bars_and_signals_may_mix_zones_as_the_stored_ones_may() -> None:
    rng = np.random.default_rng(5)
    bars = some_bars(pd.date_range("2026-03-01", periods=300, freq="h", tz="UTC"), rng)
    run, signals = a_run(bars), some_signals(bars, rng)

    def mixed(index: pd.DatetimeIndex) -> pd.Index:
        zones = ("UTC", "Asia/Taipei", "Asia/Kolkata")
        return pd.Index([ts.tz_convert(zones[n % 3]) for n, ts in enumerate(index)], dtype=object)

    moved = bars.set_axis(mixed(bars.index)).rename_axis("ts").reset_index()
    found = measured(run, moved, signals.set_axis(mixed(signals.index)))
    for which, effect in measured(run, bars, signals).items():
        pd.testing.assert_frame_equal(found[which].by_bars, effect.by_bars)


@pytest.fixture
def database(monkeypatch):
    """The tables as rows by column, as the writers' statements fill and their readers' read."""
    tables = {"signal_effects": [], "signal_effect_details": [], "signal_strength": []}

    def insert(cursor, sql, rows, page_size=100) -> None:
        table, columns = re.search(r"INSERT INTO (\w+)\s*\((.*?)\)", sql, re.DOTALL).groups()
        names = [name.strip() for name in columns.split(",")]
        for row in rows:
            tables[table].append(dict(zip(names, row, strict=True)))

    def read(sql: str, params: tuple) -> pd.DataFrame:
        names = re.search(r"SELECT (.*?)\s+FROM", sql, re.DOTALL).group(1).split(",")
        if "FROM signal_strength" in sql:
            stored = tables["signal_strength"]
            keys = ("run_id", "symbol", "signal_type", "side")
            rows = [row for row in stored if tuple(row[key] for key in keys) == params]
            names = [name.strip() for name in names]
            return pd.DataFrame([[row[name] for name in names] for row in rows], columns=names)
        keys = ("run_id", "symbol", "signal_type", "side", "bars_after")
        details = {tuple(row[key] for key in keys): row for row in tables["signal_effect_details"]}
        rows = [
            row
            for row in tables["signal_effects"]
            if tuple(row[key] for key in keys[:-1]) == params
        ]
        rows = [row | details.get(tuple(row[key] for key in keys), {}) for row in rows]
        return pd.DataFrame(
            [[row.get(name.strip()) for name in names] for row in rows],
            columns=[name.strip() for name in names],
        )

    monkeypatch.setattr(psycopg2.extras, "execute_values", insert)
    read.tables = tables
    return read


def test_what_is_stored_is_read_back_as_it_was(database) -> None:
    rng = np.random.default_rng(2)
    bars = some_bars(pd.date_range("2026-03-01", periods=900, freq="h", tz="UTC"), rng)
    # Of the few on the last bars none has a whole window, so nothing is known of them.
    for signals in (some_signals(bars, rng), pd.Series(1.0, index=bars.index[-1:])):
        effects = measured(a_run(bars), bars, signals)
        write_signal_effects(MagicMock(), RUNS[0], effects)
        for which, effect in effects.items():
            assert_same_effect(load_signal_effect(RUNS[0], *which, database), effect)


def test_the_strength_that_is_stored_is_read_back_as_it_was(database) -> None:
    rng = np.random.default_rng(7)
    bars = some_bars(pd.date_range("2026-01-01", periods=4_000, freq="h", tz="UTC"), rng)
    graded = graded_signals(bars, rng)
    last = pd.Series([1.0, 2.0], index=bars.index[-2:])
    for signals, sides in ((graded, [1, -1]), (last, [0])):
        _, strength = measured_both(a_run(bars), bars, signals)
        assert list(strength) == [(SYMBOL, "entry", side) for side in sides]
        write_signal_strength(MagicMock(), RUNS[0], strength)
        for which, by_bars in strength.items():
            assert_same_strength(load_signal_strength(RUNS[0], *which, database), by_bars)
            assert by_bars[1].gained.empty == by_bars[1].levels.empty == (signals is last)


def test_how_far_price_ranged_is_stored_of_a_value_and_missing_of_the_others(database) -> None:
    rng = np.random.default_rng(8)
    bars = some_bars(pd.date_range("2026-01-01", periods=2_000, freq="h", tz="UTC"), rng)
    signals = pd.DataFrame({"ts": bars.index, "signal_value": rng.uniform(1, 2, len(bars))})
    bars = bars.rename_axis("ts").reset_index()
    how = {"since": None, "contract_changes": bars["ts"].dt.tz_convert("UTC")[:0]}
    columns = ("usual_range", "ends_range_error", "level_range", "level_range_error")
    for kind in ("value", "buy"):
        strength = measure_run_strength(bars, signals, kind, 0, **how, median_held=None)
        if kind == "value":
            # One group's range is not known, and no group's.
            for k, unknown in ((1, slice(1)), (6, slice(None))):
                levels = strength[k].levels.copy()
                levels.loc[levels.index[unknown], "range_error"] = np.nan
                strength[k] = replace(strength[k], levels=levels)
        write_signal_strength(MagicMock(), kind, {(SYMBOL, kind, 0): strength})
        assert_same_strength(load_signal_strength(kind, SYMBOL, kind, 0, database), strength)
        rows = [row for row in database.tables["signal_strength"] if row["run_id"] == kind]
        assert rows and rows[0]["level_change"]
        for row in rows:
            missing = {name for name in columns if row[name] is None}
            some = {"level_range_error"} if row["bars_after"] == 6 else set()
            assert missing == (set(columns) if kind == "buy" else some)


def test_signals_that_only_fired_as_the_run_warmed_up_can_be_stored(database) -> None:
    rng = np.random.default_rng(11)
    bars = some_bars(pd.date_range("2026-03-01", periods=900, freq="h", tz="UTC"), rng)
    signals = graded_signals(bars.iloc[:100], rng)
    _, strength = measured_both(a_run(bars, decided_at=200), bars, signals)
    write_signal_strength(MagicMock(), RUNS[0], strength)
    for which, by_bars in strength.items():
        assert_same_strength(load_signal_strength(RUNS[0], *which, database), by_bars)
    schema = Path(timescale_writer.__file__).with_name("timescale_init.sql").read_text()
    (table,) = re.findall(r"CREATE TABLE IF NOT EXISTS signal_strength \((.*?)\n\);", schema, re.S)
    required = re.findall(r"^    (\w+) .*NOT NULL", table, re.M)
    rows = database.tables["signal_strength"]
    assert rows and len(required) > 5
    assert not [name for row in rows for name in required if row[name] is None]


def test_each_way_has_a_strength_where_its_own_signals_differ_in_size() -> None:
    rng = np.random.default_rng(8)
    bars = some_bars(pd.date_range("2026-03-01", periods=900, freq="h", tz="UTC"), rng)
    signals = graded_signals(bars, rng)

    def ways(run, signals: pd.Series) -> list[int]:
        return [side for *_, side in measured_both(run, bars, signals)[1]]

    run, short = a_run(bars), a_run(bars, side="short")
    both = replace(run, position_events=run.position_events + short.position_events)
    assert ways(both, signals) == [1, -1]
    # Buys of one size and sells of another tell only which way they go.
    assert ways(run, np.sign(signals)) == ways(run, signals.clip(-0.1, 0.2)) == []
    assert ways(run, signals.clip(upper=0.1)) == [-1] and ways(run, signals.clip(lower=-0.1)) == [1]
    assert ways(both, signals.abs()) == []  # which of them buy is not known
    assert ways(run, signals.abs()) == ways(short, signals.abs()) == [0]


def test_one_way_is_measured_as_if_the_other_were_not_there() -> None:
    """Whatever makes a strategy sell, and on whatever scale, says nothing of its buys."""
    rng = np.random.default_rng(12)
    bars = some_bars(pd.date_range("2026-03-01", periods=2_000, freq="h", tz="UTC"), rng)
    signals, run = graded_signals(bars, rng), a_run(bars)
    _, strength = measured_both(run, bars, signals)
    _, scaled = measured_both(run, bars, signals.map(lambda x: x if x > 0 else 100 * x))
    assert_same_strength(scaled[SYMBOL, "entry", 1], strength[SYMBOL, "entry", 1])
    for side in (1, -1):
        # With a sign or without, a larger size is a stronger signal and a fall is a fall.
        _, alone = measured_both(run, bars, signals[signals * side > 0].abs())
        assert_same_strength(alone[SYMBOL, "entry", 0], strength[SYMBOL, "entry", side])
    ups = strength[SYMBOL, "entry", -1][1].levels["up_to"].dropna()
    assert (ups > 0).all() and ups.is_monotonic_increasing


def test_a_run_without_stored_figures_says_so_and_does_not_read_as_zero(database) -> None:
    assert load_signal_effect(RUNS[0], SYMBOL, "entry", 0, database) is None
    assert load_signal_strength(RUNS[0], SYMBOL, "entry", 0, database) is None


@pytest.fixture
def saving(monkeypatch):
    """Saving a run with bars, with what happened on its connections in order, and which save the
    run is of as it is committed and as it has been measured."""
    events, saves = [], [("7",), ("7",)]

    @contextmanager
    def get_conn(dsn=None):
        conn = MagicMock()
        cursor = conn.cursor.return_value
        cursor.__enter__.return_value = cursor
        cursor.execute.side_effect = lambda sql, params=None: events.append(" ".join(sql.split()))
        cursor.fetchone.side_effect = lambda: saves[min(events.count("commit"), 1)]
        yield conn
        events.append("commit")

    for name in ("write_run_metadata", "write_run_bars", "write_strategy_performance"):
        monkeypatch.setattr(timescale_writer, name, MagicMock(return_value=1))
    monkeypatch.setattr(timescale_writer, "get_conn", get_conn)
    monkeypatch.setattr(psycopg2.extras, "execute_values", MagicMock())
    rng = np.random.default_rng(3)
    bars = some_bars(pd.date_range("2026-03-01", periods=300, freq="h", tz="UTC"), rng)
    signals = {SYMBOL: some_signals(bars, rng)}

    def save(**kwargs):
        kwargs = {"bars_by_symbol": {SYMBOL: bars}, **kwargs}
        return timescale_writer.save_backtest_output(
            a_run(bars), signal_series_by_symbol=signals, **kwargs
        )

    return save, events, saves


ASKED = "SELECT xmin::text FROM backtest_runs WHERE run_id = %s FOR UPDATE"
CLEARED = "DELETE FROM signal_effects WHERE run_id = %s"
CLEARED_STRENGTH = "DELETE FROM signal_strength WHERE run_id = %s"


def test_the_signals_are_measured_once_the_run_is_committed(saving, monkeypatch) -> None:
    save, events, _ = saving
    measure = timescale_writer.measure_run_signals

    def measuring(*args, **kwargs):
        events.append("measure")
        return measure(*args, **kwargs)

    monkeypatch.setattr(timescale_writer, "measure_run_signals", measuring)
    counts = save()
    # What an earlier save of the run left goes with the bars it was worked out from.
    first = events.index("commit")
    assert {CLEARED, CLEARED_STRENGTH} <= set(events[:first]) and "measure" not in events[:first]
    assert events[first + 1 :] == [
        "measure",
        "measure",
        ASKED,
        "SAVEPOINT signal_strength",
        CLEARED_STRENGTH,
        CLEARED,
        "commit",
    ]
    assert counts["signal_effects"] == 2 * 24


@pytest.mark.parametrize("now", [("8",), None], ids=["saved again", "deleted"])
def test_figures_of_a_run_that_is_no_longer_the_one_measured_are_dropped(saving, now) -> None:
    save, events, saves = saving
    saves[1] = now
    counts = save()
    assert events[-2:] == [ASKED, "commit"] and counts["signal_effects"] == 0


def test_a_run_saved_without_bars_keeps_no_figures(saving) -> None:
    save, events, _ = saving
    counts = save(bars_by_symbol=None)
    assert CLEARED in events and events.count("commit") == 1
    assert "signal_effects" not in counts


@pytest.mark.parametrize(
    ("module", "name"),
    [(timescale_writer, "measure_run_signals"), (timescale_writer, "write_signal_effects")],
)
def test_a_failure_to_measure_or_store_loses_nothing_of_the_run(
    module, name, saving, monkeypatch, caplog
) -> None:
    save, events, _ = saving
    monkeypatch.setattr(module, name, MagicMock(side_effect=MemoryError("too much")))
    counts = save()
    assert "commit" in events and counts["strategy_performance"] == 1
    assert counts["signal_effects"] == 0
    (record,) = caplog.records
    assert record.levelname == "WARNING" and RUNS[0] in record.getMessage()


@pytest.mark.parametrize("error", [psycopg2.IntegrityError("refused"), ValueError("no such row")])
def test_a_strength_that_cannot_be_stored_leaves_the_other_figures(
    error, saving, monkeypatch, caplog
) -> None:
    save, events, _ = saving
    failing = MagicMock(side_effect=error)
    monkeypatch.setattr(timescale_writer, "write_signal_strength", failing)
    counts = save()
    assert counts["signal_effects"] > 0 and events[-1] == "commit"
    assert events[-3:-1] == ["ROLLBACK TO SAVEPOINT signal_strength", CLEARED]
    (record,) = caplog.records
    assert record.levelname == "WARNING" and RUNS[0] in record.getMessage()


def test_a_strength_that_cannot_be_measured_leaves_the_other_figures(monkeypatch, caplog) -> None:
    rng = np.random.default_rng(9)
    bars = some_bars(pd.date_range("2026-03-01", periods=300, freq="h", tz="UTC"), rng)
    failing = MagicMock(side_effect=[MemoryError("too much"), {}])
    monkeypatch.setattr(timescale_writer, "measure_run_strength", failing)
    found, strength = measured_both(a_run(bars), bars, graded_signals(bars, rng))
    assert len(found) == 2 and list(strength) == [(SYMBOL, "entry", -1)]
    (record,) = caplog.records
    assert record.levelname == "WARNING" and SYMBOL in record.getMessage()


def test_standalone_signals_are_measured_too(saving, monkeypatch) -> None:
    _, events, _ = saving
    stored = MagicMock(return_value=24)
    monkeypatch.setattr(timescale_writer, "write_signal_effects", stored)
    rng = np.random.default_rng(4)
    bars = some_bars(pd.date_range("2026-03-01", periods=300, freq="h", tz="UTC"), rng)
    bars["entry_signal"] = (rng.random(len(bars)) < 0.2).astype(float)
    (subscription,) = a_run(bars).run_metadata.primary_subscriptions
    how = {"primary_subscription": subscription, "run_id": RUNS[0]}
    args = (bars, SYMBOL, "H1", "stored-effects-check", "fixture")

    counts = timescale_writer.save_signal_results(*args, store_bars=True, **how)
    assert events.count(CLEARED) == 1 and counts["signal_effects"] == 24
    # The strength is cleared with the bars it came from, and again as the new one is stored.
    assert events[: events.index("commit")].count(CLEARED_STRENGTH) == 1
    assert events.count(CLEARED_STRENGTH) == 2
    (_, run_id, effects) = stored.call_args.args
    # No trade says which way they go or how long to follow them.
    assert run_id == RUNS[0] and list(effects) == [(SYMBOL, "entry", 0)]
    assert list(effects[SYMBOL, "entry", 0].by_bars.index) == list(range(1, 49))

    counts = timescale_writer.save_signal_results(*args, **how)
    assert events.count(CLEARED) == 2 and "signal_effects" not in counts
    assert events.count(CLEARED_STRENGTH) == 3


def _alone(monkeypatch, signal_type: str, values: np.ndarray) -> tuple[list[tuple], dict, dict]:
    """The signal rows, the effects and the strengths stored of a signal saved on its own."""
    kept = {}
    for name in ("write_signal_effects", "write_signal_strength"):
        store = MagicMock(
            side_effect=lambda cur, run_id, found, name=name: kept.update({name: found})
        )
        monkeypatch.setattr(timescale_writer, name, store)
    rows = MagicMock()
    monkeypatch.setattr(psycopg2.extras, "execute_values", rows)
    bars = some_bars(
        pd.date_range("2026-03-01", periods=len(values), freq="h", tz="UTC"),
        np.random.default_rng(4),
    ).assign(vix=values, exit_signal=1.0)
    (subscription,) = a_run(bars).run_metadata.primary_subscriptions
    timescale_writer.save_signal_results(
        *(bars, SYMBOL, "H1", "stored-effects-check", "fixture"),
        run_id=RUNS[0],
        primary_subscription=subscription,
        signal_column="vix",
        store_bars=True,
        signal_type=signal_type,
    )
    written = [row for call in rows.call_args_list for row in call.args[2]]
    return written, kept["write_signal_effects"], kept["write_signal_strength"]


def test_a_signal_on_its_own_is_stored_as_the_way_it_goes(saving, monkeypatch) -> None:
    rng = np.random.default_rng(13)
    values = np.where(rng.random(900) < 0.4, rng.uniform(1, 2, 900), 0.0)
    for signal_type in ("buy", "sell"):
        rows, effects, strengths = _alone(monkeypatch, signal_type, values)
        assert {row[8] for row in rows} == {signal_type} and len(rows) == (values > 0).sum()
        assert list(effects) == list(strengths) == [(SYMBOL, signal_type, 0)]
    # A sell is measured as one: how far price fell is what is favorable.
    bought = _alone(monkeypatch, "buy", values)[1][SYMBOL, "buy", 0].by_bars
    sold = _alone(monkeypatch, "sell", values)[1][SYMBOL, "sell", 0].by_bars
    pd.testing.assert_series_equal(sold["mfe"], bought["mae"], check_names=False)


def test_every_value_that_says_no_way_is_stored(saving, monkeypatch) -> None:
    """Zero and those below it too: only one that is not there is none."""
    values = np.random.default_rng(14).normal(0, 1, 900).round(1)
    values[:3] = np.nan
    rows, effects, strengths = _alone(monkeypatch, "value", values)
    assert (values == 0).any() and [row[6] for row in rows] == values[3:].tolist()
    assert list(effects) == list(strengths) == [(SYMBOL, "value", 0)]
    assert strengths[SYMBOL, "value", 0][1].count == 897 - 1 - 1  # the last two have no window


@pytest.mark.parametrize(
    ("signal_type", "value", "said"),
    [("sell", -1.0, "below zero"), ("value", np.inf, "finite"), ("exit", 1.0, "signal_type")],
)
def test_a_signal_whose_values_do_not_fit_its_type_is_refused(
    signal_type, value, said, saving, monkeypatch
) -> None:
    with pytest.raises(ValueError, match=said):
        _alone(monkeypatch, signal_type, np.array([1.0, 2.0, value, 3.0]))
    assert not saving[1]


def test_the_reader_opens_a_connection_of_its_own_where_none_is_given(monkeypatch) -> None:
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value, cursor.description = [], []
    get_conn = MagicMock()
    get_conn.return_value.__enter__.return_value = conn
    monkeypatch.setattr(signal_effects, "get_conn", get_conn)
    assert load_signal_effect(RUNS[0], SYMBOL, "entry", 0) is None
    assert cursor.execute.call_args.args[1] == (RUNS[0], SYMBOL, "entry", 0)
