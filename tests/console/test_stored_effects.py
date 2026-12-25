"""What a backtest stores of its signals: that it is the page's, and that it can fail or be missing
without a trace on the run. ``stored_effects_check`` does the same on a real database."""

from __future__ import annotations

import re
from contextlib import contextmanager
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import psycopg2.extras
import pytest
from librae.backtest.engine import Backtest
from librae.console import queries
from librae.console.views import signals as page
from librae.core import signal_effect
from librae.core.cost_model import CostModel
from librae.db import signal_effects, timescale_writer
from librae.db.signal_effects import load_signal_effect, write_signal_effects

from tests.console.stored_effects_check import (
    RUNS,
    SYMBOL,
    a_run,
    agrees_with_the_page,
    some_bars,
)
from tests.engine.test_backtest_warmup import _24_7_and_xnys, _calendars_config, _FlipEach


def measured(run, bars, signals):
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
    rng = np.random.default_rng(1)
    bars = some_bars(ts, rng)
    run, signals = a_run(bars, **how), some_signals(bars, rng, how.get("decided_at", 0))
    found = measured(run, bars, signals)

    assert set(found) == {(SYMBOL, "entry", 1), (SYMBOL, "entry", -1)}
    calendar, rolled = how.get("calendar_id"), "contract" in how
    changes = queries.contract_changes(pd.Series(ts[[0, -1]]), calendar, rolled=rolled)
    assert len(changes) == (2 if calendar else 0)
    for (_, _, side), effect in found.items():
        assert changes.empty or effect.at[max(effect.at)].crosses
        agrees_with_the_page(
            effect,
            bars,
            signals.index[signals == side],
            changes,
            how.get("timeframe", "H1"),
            since=pd.Timestamp(run.run_metadata.started_at),
            sells=side < 0,
            zone="Asia/Kolkata",  # not whole hours from UTC
        )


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


@pytest.mark.parametrize("traded", [(True, True), (True, False), (False, True), (False, False)])
@pytest.mark.parametrize("signs", [(3, 2), (3, 0), (0, 2)])
@pytest.mark.parametrize("kind", ["entry", "exit"])
def test_the_signals_are_told_apart_as_the_page_tells_them(kind, signs, traded) -> None:
    long, short = traded
    row = {"signal_type": kind, "positive": signs[0], "negative": signs[1]}
    choices = page.choices(pd.DataFrame([row]), long=long, short=short)
    sides = signal_effect.signal_sides(kind, *signs, long=long, short=short)
    assert sides == [(each.side, each.sells) for each in choices]
    assert signal_effect.WINDOWS_BEFORE == queries.FEW_SIGNALS


@pytest.fixture
def database(monkeypatch):
    """The two tables as rows by column, as the writer's statements fill and its reader's read."""
    tables = {"signal_effects": [], "signal_effect_details": []}

    def insert(cursor, sql, rows, page_size) -> None:
        table, columns = re.search(r"INSERT INTO (\w+)\s*\((.*?)\)", sql, re.DOTALL).groups()
        names = [name.strip() for name in columns.split(",")]
        for row in rows:
            tables[table].append(dict(zip(names, row, strict=True)))

    def read(sql: str, params: tuple) -> pd.DataFrame:
        names = re.search(r"SELECT (.*?)\s+FROM", sql, re.DOTALL).group(1).split(",")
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
    return read


def test_what_is_stored_is_read_back_as_it_was(database) -> None:
    rng = np.random.default_rng(2)
    bars = some_bars(pd.date_range("2026-03-01", periods=900, freq="h", tz="UTC"), rng)
    # Of the few on the last bars none has a whole window, so nothing is known of them.
    for signals in (some_signals(bars, rng), pd.Series(1.0, index=bars.index[-1:])):
        effects = measured(a_run(bars), bars, signals)
        write_signal_effects(MagicMock(), RUNS[0], effects)
        for which, effect in effects.items():
            found = load_signal_effect(RUNS[0], *which, database)
            pd.testing.assert_frame_equal(
                found.by_bars, effect.by_bars, check_index_type=False, check_dtype=False
            )
            assert list(found.at) == list(effect.at)
            for one, other in zip(found.at.values(), effect.at.values(), strict=True):
                for name in ("shares", "over_time"):
                    pd.testing.assert_frame_equal(
                        getattr(one, name),
                        getattr(other, name),
                        check_dtype=False,
                        check_index_type=False,
                        check_freq=False,
                    )
                names = [
                    "first",
                    "last",
                    "crosses",
                    "ended",
                    "early",
                    "median",
                    "all_median",
                    "middle",
                ]
                ours, theirs = ([getattr(each, name) for name in names] for each in (one, other))
                assert ours[:5] == theirs[:5]
                np.testing.assert_array_equal(ours[5:], theirs[5:])


def test_a_run_without_stored_figures_says_so_and_does_not_read_as_zero(database) -> None:
    assert load_signal_effect(RUNS[0], SYMBOL, "entry", 0, database) is None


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
    assert CLEARED in events[:first] and "measure" not in events[:first]
    assert events[first + 1 :] == ["measure", "measure", ASKED, CLEARED, "commit"]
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
