"""Hold what a backtest stores of its signals to what the Signal page works out of its bars.

``check(cursor)`` saves runs on the database of ``TIMESCALE_DSN`` and deletes them again;
``tests.console.signal_sql_check`` runs it. The page needs streamlit, which the trading image
lacks: there only the storing is checked, and ``test_stored_effects`` holds the figures to the page's.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import fields
from datetime import timedelta
from importlib.util import find_spec
from unittest.mock import patch

import numpy as np
import pandas as pd
from librae.backtest.schema import (
    AccountPerformance,
    BacktestOutput,
    EquityCurvePoint,
    PositionEventRecord,
    RunMetadata,
    StrategyMetrics,
)
from librae.core.market_data import MarketDataSubscription
from librae.core.signal_effect import SignalEffect, differences_between
from librae.core.signal_strength import StrengthAt
from librae.db import timescale_writer
from librae.db.signal_effects import load_signal_effect
from librae.db.signal_strength import load_signal_strength

RUNS = ("stored-effects-check-20260101t0000-aaaaaa", "stored-effects-check-20260101t0000-bbbbbb")
SYMBOL = "CHECK"


def some_bars(ts: pd.DatetimeIndex, rng: np.random.Generator) -> pd.DataFrame:
    close = 100 * np.exp(np.cumsum(rng.normal(0, 0.003, len(ts))))
    opens = close * np.exp(rng.normal(0, 0.001, len(ts)))
    high = np.maximum(opens, close) * (1 + rng.uniform(0, 0.002, len(ts)))
    low = np.minimum(opens, close) * (1 - rng.uniform(0, 0.002, len(ts)))
    prices = {"open": opens, "high": high, "low": low, "close": close, "volume": 1.0}
    return pd.DataFrame(prices, index=ts.rename("ts"))


def a_run(
    bars: pd.DataFrame,
    *,
    run_id: str = RUNS[0],
    timeframe: str = "H1",
    calendar_id: str = "24/7",
    contract: str | None = None,
    decided_at: int = 0,
    held: tuple[int, ...] = (10, 12, 40),
    side: str = "long",
) -> BacktestOutput:
    """A backtest on ``bars`` that first decided on one of them and held a trade for so many."""
    start, zero = bars.index[decided_at].to_pydatetime(), timedelta(0)
    return BacktestOutput(
        run_metadata=RunMetadata(
            run_id=run_id,
            strategy_name="stored-effects-check",
            symbols=(SYMBOL,),
            timeframe=timeframe,
            data_source="fixture",
            started_at=start,
            ended_at=bars.index[-1].to_pydatetime(),
            run_at=start,
            primary_subscriptions=(
                MarketDataSubscription(
                    symbol=SYMBOL,
                    timeframe=timeframe,
                    calendar_id=calendar_id,
                    session_mode="extended",
                    data_source="fixture",
                    instrument_type="spot" if calendar_id == "24/7" else "contract_monthly",
                ),
            ),
        ),
        account=AccountPerformance(
            account_id="main",
            currency="USD",
            initial_cash=1.0,
            final_equity=1.0,
            net_pnl=0.0,
            equity_curve=(
                EquityCurvePoint(ts=start + zero, equity=1.0, drawdown=0.0, period_return=None),
            ),
            metrics=StrategyMetrics(total_return=0.0),
        ),
        position_events=tuple(
            PositionEventRecord(
                event_id=f"{run_id}-{n}",
                ts=start,
                account_id="main",
                currency="USD",
                symbol=SYMBOL,
                side=side,
                event_type="close",
                fill_quantity=1.0,
                price=1.0,
                entry_price=1.0,
                remaining_quantity=0.0,
                notional=1.0,
                periods_held=bars_held,
                contract=contract,
            )
            for n, bars_held in enumerate(held)
        ),
        position_snapshots=(),
        allocation_snapshots=(),
    )


@contextmanager
def _opened(
    read: Callable[[str, tuple], pd.DataFrame], run: RunMetadata, kind: str, side: int
) -> Iterator[tuple[object, object]]:
    """The page's module and its reading of a backtest nothing was stored with."""
    from librae.console import db
    from librae.console.views import signals as page

    with (
        patch.object(db, "query", read),
        patch.object(db, "backtest_query", read),
        patch.object(page, "load_signal_effect", return_value=None),
        patch.object(page, "load_signal_strength", return_value=None),
    ):
        held = page._Held(run.run_id, "backtest")
        recorded = held.recorded()
        facts = recorded.iloc[0]
        found = page.choices(recorded, long=bool(facts["long"]), short=bool(facts["short"]))
        (choice,) = [each for each in found if (each.signal_type, each.side) == (kind, side)]
        yield page, page._Reading(held, run.run_id, held.mode, run.timeframe, SYMBOL, choice, 1)


def worked_out_on_opening(
    read: Callable[[str, tuple], pd.DataFrame], run: RunMetadata, kind: str, side: int
) -> SignalEffect:
    """What the page works out of a backtest's bars where nothing was stored with it."""
    with _opened(read, run, kind, side) as (page, reading):
        return page._effect(reading, page._Shared(reading))


def strength_on_opening(
    read: Callable[[str, tuple], pd.DataFrame], run: RunMetadata, kind: str, side: int
) -> dict[int, StrengthAt]:
    """The same of how strong its signals say they are."""
    with _opened(read, run, kind, side) as (page, reading):
        assert reading.choice.graded
        return page._strengths(reading, page._Shared(reading))


def assert_same_strength(
    found: Mapping[int, StrengthAt], expected: Mapping[int, StrengthAt]
) -> None:
    same = {"check_dtype": False, "check_index_type": False, "check_freq": False}
    assert list(found) == list(expected)
    for one, other in zip(found.values(), expected.values(), strict=True):
        for each in fields(StrengthAt):
            ours, theirs = (getattr(at, each.name) for at in (one, other))
            if isinstance(theirs, pd.DataFrame):
                pd.testing.assert_frame_equal(ours, theirs, check_names=False, **same)
            elif isinstance(theirs, pd.Series):
                pd.testing.assert_series_equal(ours, theirs, check_names=False, **same)
            elif isinstance(theirs, float):
                np.testing.assert_allclose(ours, theirs, err_msg=each.name)
            else:
                assert ours == theirs, each.name


def assert_same_effect(found: SignalEffect, expected: SignalEffect) -> None:
    same = {"check_dtype": False, "check_index_type": False, "check_freq": False}
    pd.testing.assert_frame_equal(found.by_bars, expected.by_bars, **same)
    assert list(found.at) == list(expected.at)
    for one, other in zip(found.at.values(), expected.at.values(), strict=True):
        for name in ("shares", "over_time"):
            pd.testing.assert_frame_equal(getattr(one, name), getattr(other, name), **same)
        for name in ("first", "last", "crosses", "ended", "early"):
            assert getattr(one, name) == getattr(other, name), name
        for name in ("median", "all_median", "middle"):
            np.testing.assert_allclose(getattr(one, name), getattr(other, name), err_msg=name)


def check(cursor: object) -> None:
    rng = np.random.default_rng(0)

    def rows(run_id: str) -> tuple[int, ...]:
        found = []
        for table in ("signal_effects", "signal_effect_details", "signal_strength"):
            cursor.execute(f"SELECT COUNT(*) FROM {table} WHERE run_id = %s", (run_id,))
            found.append(cursor.fetchone()[0])
        return tuple(found)

    def read(sql: str, params: tuple) -> pd.DataFrame:
        cursor.execute(sql, params)
        found = pd.DataFrame(cursor.fetchall(), columns=[each.name for each in cursor.description])
        cursor.connection.rollback()
        return found

    def delete(run_id: str) -> None:
        # Its signals and trades have no foreign key to go with it.
        for table in ("signal_events", "position_events", "backtest_runs"):
            cursor.execute(f"DELETE FROM {table} WHERE run_id = %s", (run_id,))
        assert rows(run_id) == (0, 0, 0)
        cursor.connection.commit()

    page_too = find_spec("streamlit") is not None
    hours = pd.date_range("2026-01-05", periods=3_000, freq="h", tz="UTC")
    minutes = pd.date_range("2026-11-27 23:00", periods=9_000, freq="min", tz="UTC")
    try:
        for bars, how in (
            (some_bars(hours, rng), {"decided_at": 100}),
            (some_bars(minutes, rng), {"timeframe": "M1", "held": (300,)}),
        ):
            delete(RUNS[0])
            timeframe = how.get("timeframe", "H1")
            run = a_run(bars, **how)
            fires = bars.index[rng.random(len(bars)) < 0.2]
            fires = fires[fires >= run.run_metadata.started_at]
            sizes = rng.uniform(0.5, 1.5, len(fires))
            signals = pd.Series(sizes * rng.choice([-1.0, 1.0, 1.0], len(fires)), index=fires)
            saved = {
                "bars_by_symbol": {SYMBOL: bars},
                "signal_series_by_symbol": {SYMBOL: signals},
                "exit_signal_series_by_symbol": {SYMBOL: signals.abs()[::5]},
            }
            counts = timescale_writer.save_backtest_output(run, **saved)
            assert rows(RUNS[0])[0] == counts["signal_effects"] > 0
            for kind, side in (("entry", 1), ("entry", -1), ("exit", 0)):
                effect = load_signal_effect(RUNS[0], SYMBOL, kind, side)
                assert effect.by_bars["count"].iloc[0] > 100
                if page_too:
                    opened = worked_out_on_opening(read, run.run_metadata, kind, side)
                    assert_same_effect(effect, opened)
            for side in (1, -1):
                strength = load_signal_strength(RUNS[0], SYMBOL, "entry", side)
                assert strength[1].count > 100 and len(strength[1].levels) == 5
                if page_too:
                    opened = strength_on_opening(read, run.run_metadata, "entry", side)
                    assert_same_strength(strength, opened)
            # The signals are told apart by sign, so there is nothing for both together.
            assert load_signal_effect(RUNS[0], SYMBOL, "entry", 0) is None
            assert load_signal_strength(RUNS[0], SYMBOL, "entry", 0) is None
            held_to = (
                "are the page's" if page_too else "are read back (no streamlit for the page's)"
            )
            print(f"{timeframe}: the stored figures of {len(signals):,} signals {held_to}")

        # A signal saved on its own, with no strategy, is measured, stored and read the same way.
        bars = some_bars(hours, rng)
        alone = a_run(bars).run_metadata
        values = rng.normal(0, 1, len(bars)).round(1)
        for kind, stored in (("buy", values.clip(0)), ("sell", values.clip(0)), ("value", values)):
            delete(RUNS[0])
            counts = timescale_writer.save_signal_results(
                *(bars.assign(strength=stored), SYMBOL, "H1", "stored-effects-check", "fixture"),
                run_id=RUNS[0],
                primary_subscription=alone.primary_subscriptions[0],
                signal_column="strength",
                store_bars=True,
                signal_type=kind,
            )
            assert counts["signal_events"] == (len(bars) if kind == "value" else (stored > 0).sum())
            effect = load_signal_effect(RUNS[0], SYMBOL, kind, 0)
            strength = load_signal_strength(RUNS[0], SYMBOL, kind, 0)
            assert strength[1].count > 1_000 and len(strength[1].levels) == 5
            if page_too:
                assert_same_effect(effect, worked_out_on_opening(read, alone, kind, 0))
                assert_same_strength(strength, strength_on_opening(read, alone, kind, 0))
        print("a signal to buy, one to sell and a value that says neither are stored alike")
        # Another signal takes the place of all there was, on bars it does not have too.
        timescale_writer.save_signal_results(
            *(bars.iloc[1_000:], SYMBOL, "H1", "stored-effects-check", "fixture"),
            run_id=RUNS[0],
            primary_subscription=alone.primary_subscriptions[0],
            signal_column="open",
            signal_type="sell",
        )
        cursor.execute(
            "SELECT signal_type, COUNT(*) FROM signal_events WHERE run_id = %s GROUP BY 1",
            (RUNS[0],),
        )
        assert cursor.fetchall() == [("sell", len(bars) - 1_000)] and rows(RUNS[0]) == (0, 0, 0)
        delete(RUNS[0])
        timescale_writer.save_backtest_output(run, **saved)

        # Saved again they are those of the run as it is now, and with nothing to measure none.
        before = load_signal_effect(RUNS[0], SYMBOL, "entry", 1).by_bars
        saved["bars_by_symbol"] = {SYMBOL: some_bars(minutes, rng)}
        timescale_writer.save_backtest_output(run, **saved)
        after = load_signal_effect(RUNS[0], SYMBOL, "entry", 1).by_bars
        assert len(after) == len(before) and not np.allclose(after["change"], before["change"])
        with patch.object(timescale_writer, "measure_run_signals", side_effect=MemoryError):
            counts = timescale_writer.save_backtest_output(run, **saved)
        assert counts["signal_effects"] == 0 and counts["run_bars"] == len(minutes)
        assert rows(RUNS[0]) == (0, 0, 0)
        assert load_signal_effect(RUNS[0], SYMBOL, "entry", 1) is None
        timescale_writer.save_backtest_output(run, **saved)
        timescale_writer.save_backtest_output(run, **{**saved, "bars_by_symbol": None})
        assert rows(RUNS[0]) == (0, 0, 0)

        # Sells of one size say nothing of how strong they are, whatever the buys do.
        plain = {**saved, "signal_series_by_symbol": {SYMBOL: signals.clip(lower=-0.1)}}
        timescale_writer.save_backtest_output(run, **plain)
        assert load_signal_strength(RUNS[0], SYMBOL, "entry", -1) is None
        assert load_signal_strength(RUNS[0], SYMBOL, "entry", 1)

        # Another save of the run, even of the same output, or its deletion, while it is measured
        # drops the measurement, and the row it waits on is the one the other save leaves.
        saves = timescale_writer._save_signal_effects

        def after(meanwhile: Callable[[], object]) -> Callable[..., int]:
            def late(*args: object, **kwargs: object) -> int:
                with patch.object(timescale_writer, "_save_signal_effects", saves):
                    meanwhile()
                return saves(*args, **kwargs)

            return late

        def again() -> None:
            timescale_writer.save_backtest_output(run, **{**saved, "bars_by_symbol": other_bars})

        other_bars = {SYMBOL: some_bars(minutes, rng)}
        with patch.object(timescale_writer, "_save_signal_effects", after(again)):
            counts = timescale_writer.save_backtest_output(run, **saved)
        kept = load_signal_effect(RUNS[0], SYMBOL, "entry", 1).by_bars
        again()
        left = load_signal_effect(RUNS[0], SYMBOL, "entry", 1).by_bars
        assert counts["signal_effects"] == 0 and kept.equals(left)
        with patch.object(timescale_writer, "_save_signal_effects", after(lambda: delete(RUNS[0]))):
            assert timescale_writer.save_backtest_output(run, **saved)["signal_effects"] == 0
        assert rows(RUNS[0]) == (0, 0, 0)
        print("a run saved again or deleted while it is measured keeps no figures of before")

        # Signals of which none has a whole window: a count of zero, no averages, empty arrays.
        last = pd.Series(1.0, index=minutes[-1:])
        few = {"bars_by_symbol": saved["bars_by_symbol"], "signal_series_by_symbol": {SYMBOL: last}}
        timescale_writer.save_backtest_output(run, **few)
        effect = load_signal_effect(RUNS[0], SYMBOL, "entry", 0)
        assert load_signal_strength(RUNS[0], SYMBOL, "entry", 0) is None
        assert (effect.by_bars["count"] == 0).all() and effect.by_bars["change"].isna().all()
        for found in effect.at.values():
            assert (found.first, found.last, found.ended, found.early) == (None, None, 1, 0)
            assert found.over_time.empty and found.shares["signals"].isna().all()
            assert np.isfinite(found.shares["usual"]).all() and np.isnan(found.median)
            edges = pd.DatetimeIndex(["2026-11-01", "2026-12-01"], tz="UTC")
            assert differences_between(found.over_time, edges, 1)["count"].tolist() == [0]
        last = pd.Series([1.0, 2.0], index=minutes[-2:])
        few["signal_series_by_symbol"] = {SYMBOL: last}
        timescale_writer.save_backtest_output(run, **few)
        at = load_signal_strength(RUNS[0], SYMBOL, "entry", 0)[1]
        assert (at.count, at.first, at.effective) == (0, None, 0) and np.isnan(at.slope)
        assert at.levels.empty and at.gained.empty
        # All before the first decision: there is nothing to know the spread of either.
        warming = a_run(few["bars_by_symbol"][SYMBOL], timeframe="M1", decided_at=100)
        early = pd.Series([1.0, 2.0], index=minutes[:2])
        few["signal_series_by_symbol"] = {SYMBOL: early}
        assert timescale_writer.save_backtest_output(warming, **few)["signal_effects"] > 0
        at = load_signal_strength(RUNS[0], SYMBOL, "entry", 0)[1]
        assert at.count == 0 and np.isnan(at.spread)
        print("signals without a whole window are stored and read as a count of zero")

        # A run that replaces another, or is deleted, leaves none of its rows behind.
        key = {"config_hash": "stored-effects-check", "backtest_revision": "r1"}
        timescale_writer.save_backtest_output(run, **saved, **key)
        assert all(rows(RUNS[0]))
        other = a_run(saved["bars_by_symbol"][SYMBOL], run_id=RUNS[1], timeframe="M1")
        timescale_writer.save_backtest_output(other, **saved, **key, replace_existing=True)
        assert rows(RUNS[0]) == (0, 0, 0) and all(rows(RUNS[1]))
        delete(RUNS[1])
        print("rewritten, replaced and deleted runs keep no figures of before")
    finally:
        cursor.connection.rollback()
        for table in ("signal_events", "position_events", "backtest_runs"):
            cursor.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (list(RUNS),))
        cursor.connection.commit()
