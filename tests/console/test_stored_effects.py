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
        facts["graded"] = True
        facts["median_held"] = np.median(how.get("held", (10, 12, 40)))
        signs = {"positive": (signals > 0).sum(), "negative": (signals < 0).sum()}
        return pd.DataFrame([{"signal_type": "entry", "symbol": SYMBOL, **signs, **facts}])

    assert set(found) == {(SYMBOL, "entry", 1), (SYMBOL, "entry", -1)}
    for (_, kind, side), effect in found.items():
        assert_same_effect(effect, worked_out_on_opening(read, run.run_metadata, kind, side))
        assert bool(effect.at[max(effect.at)].crosses) == ("calendar_id" in how)
        # The strength is of both ways together, whichever is looked at.
        assert_same_strength(strength, strength_on_opening(read, run.run_metadata, side))
    lengths = found[SYMBOL, "entry", 1].at
    assert list(strength) == list(lengths) and not strength[1].levels.empty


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
            rows = [row for row in stored if (row["run_id"], row["symbol"]) == params]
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
    for name, signals in (("BOTH", graded), ("BUYS", graded[graded > 0]), ("NONE", last)):
        _, strength = measured_both(a_run(bars), bars, signals)
        write_signal_strength(MagicMock(), RUNS[0], {name: strength})
        assert_same_strength(load_signal_strength(RUNS[0], name, database), strength)
        assert strength[1].periods.empty == strength[1].levels.empty == (name != "BOTH")
        assert strength[1].gained.empty == (name == "NONE")


def test_signals_that_only_fired_as_the_run_warmed_up_can_be_stored(database) -> None:
    rng = np.random.default_rng(11)
    bars = some_bars(pd.date_range("2026-03-01", periods=900, freq="h", tz="UTC"), rng)
    signals = graded_signals(bars.iloc[:100], rng)
    _, strength = measured_both(a_run(bars, decided_at=200), bars, signals)
    write_signal_strength(MagicMock(), RUNS[0], {SYMBOL: strength})
    assert_same_strength(load_signal_strength(RUNS[0], SYMBOL, database), strength)
    schema = Path(timescale_writer.__file__).with_name("timescale_init.sql").read_text()
    (table,) = re.findall(r"CREATE TABLE IF NOT EXISTS signal_strength \((.*?)\n\);", schema, re.S)
    required = re.findall(r"^    (\w+) .*NOT NULL", table, re.M)
    rows = database.tables["signal_strength"]
    assert rows and len(required) > 5
    assert not [name for row in rows for name in required if row[name] is None]


def test_only_entry_signals_of_several_sizes_have_a_strength() -> None:
    rng = np.random.default_rng(8)
    bars = some_bars(pd.date_range("2026-03-01", periods=900, freq="h", tz="UTC"), rng)
    signals = graded_signals(bars, rng)
    assert not measured_both(a_run(bars), bars, np.sign(signals))[1]
    # Buys of one size and sells of another tell only which way they go.
    assert not measured_both(a_run(bars), bars, signals.map(lambda x: 1.0 if x > 0 else -2.0))[1]
    both = a_run(bars)
    both = replace(
        both, position_events=both.position_events + a_run(bars, side="short").position_events
    )
    assert measured_both(both, bars, signals)[1]
    assert not measured_both(both, bars, signals.abs())[1]
    # A run that only sells expects the more of a fall, the higher its unsigned values.
    short = a_run(bars, side="short")
    unsigned = measured_both(short, bars, signals.abs())[1]
    assert_same_strength(unsigned, measured_both(short, bars, -signals.abs())[1])


def test_a_run_without_stored_figures_says_so_and_does_not_read_as_zero(database) -> None:
    assert load_signal_effect(RUNS[0], SYMBOL, "entry", 0, database) is None
    assert load_signal_strength(RUNS[0], SYMBOL, database) is None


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


def test_a_strength_that_cannot_be_stored_leaves_the_other_figures(
    saving, monkeypatch, caplog
) -> None:
    save, events, _ = saving
    failing = MagicMock(side_effect=psycopg2.IntegrityError("refused"))
    monkeypatch.setattr(timescale_writer, "write_signal_strength", failing)
    counts = save()
    assert counts["signal_effects"] > 0 and events[-1] == "commit"
    assert events[-3:-1] == ["ROLLBACK TO SAVEPOINT signal_strength", CLEARED]
    (record,) = caplog.records
    assert record.levelname == "WARNING" and RUNS[0] in record.getMessage()


def test_a_strength_that_cannot_be_measured_leaves_the_other_figures(monkeypatch, caplog) -> None:
    rng = np.random.default_rng(9)
    bars = some_bars(pd.date_range("2026-03-01", periods=300, freq="h", tz="UTC"), rng)
    failing = MagicMock(side_effect=MemoryError("too much"))
    monkeypatch.setattr(timescale_writer, "measure_run_strength", failing)
    found, strength = measured_both(a_run(bars), bars, graded_signals(bars, rng))
    assert len(found) == 2 and not strength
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
    (_, run_id, effects) = stored.call_args.args
    # No trade says which way they go or how long to follow them.
    assert run_id == RUNS[0] and list(effects) == [(SYMBOL, "entry", 0)]
    assert list(effects[SYMBOL, "entry", 0].by_bars.index) == list(range(1, 49))

    counts = timescale_writer.save_signal_results(*args, **how)
    assert events.count(CLEARED) == 2 and "signal_effects" not in counts


def test_the_reader_opens_a_connection_of_its_own_where_none_is_given(monkeypatch) -> None:
    conn = MagicMock()
    cursor = conn.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value, cursor.description = [], []
    get_conn = MagicMock()
    get_conn.return_value.__enter__.return_value = conn
    monkeypatch.setattr(signal_effects, "get_conn", get_conn)
    assert load_signal_effect(RUNS[0], SYMBOL, "entry", 0) is None
    assert cursor.execute.call_args.args[1] == (RUNS[0], SYMBOL, "entry", 0)
