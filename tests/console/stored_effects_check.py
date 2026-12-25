"""Hold what a backtest stores of its signals to what the Signal page works out of its bars.

``check(cursor)`` saves runs on the database of ``TIMESCALE_DSN`` and deletes them again;
``tests.console.signal_sql_check`` runs it. ``agrees_with_the_page`` needs no database.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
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
from librae.console import queries
from librae.core.market_data import MarketDataSubscription
from librae.core.signal_effect import SignalEffect, differences_between
from librae.core.utils import interval_to_timedelta
from librae.db import timescale_writer
from librae.db.signal_effects import load_signal_effect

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


def windows(
    bars: pd.DataFrame,
    at: pd.DatetimeIndex,
    changes: pd.DatetimeIndex,
    horizon: int,
    timeframe: str,
) -> queries.Windows:
    """What the page has of the windows after the bars that start ``at`` these times: from the next
    bar's open to the open so many bars on, with that open among the prices within."""
    ts, count = pd.DatetimeIndex(bars["ts"]), len(bars)
    # Each has one more, for where the run ends: a time and a contract, but no price.
    price, high, low = (np.r_[bars[name], np.nan] for name in ("open", "high", "low"))
    ts = ts.append(ts[-1:] + interval_to_timedelta(timeframe))
    contract = pd.DatetimeIndex(changes).searchsorted(ts, side="right")
    steps, start = queries.signal_steps(horizon), ts.get_indexer(at) + 1
    found = {name: np.full((len(at), len(steps)), np.nan) for name in ("changes", "highs", "lows")}
    ends = np.full((len(at), len(steps)), np.datetime64("NaT"), "datetime64[us]")
    for n, step in enumerate(steps):
        end = np.minimum(start + step, count)
        out = np.where(contract[start] == contract[end], price[end], np.nan)
        highest = pd.Series(high).rolling(step).max().to_numpy()[end - 1]
        lowest = pd.Series(low).rolling(step).min().to_numpy()[end - 1]
        found["changes"][:, n] = out / price[start] - 1
        found["highs"][:, n] = np.maximum(highest, out) / price[start] - 1
        found["lows"][:, n] = np.minimum(lowest, out) / price[start] - 1
        ends[:, n] = ts.tz_localize(None)[end]
    crosses = contract[start] != contract[np.minimum(start + horizon, count)]
    rows = {"ts": at, "starts": ts[start].tz_localize(None), "start_price": price[start]}
    return queries.Windows(steps, pd.DataFrame({**rows, "crosses": crosses}), **found, ends=ends)


def average_until(every: queries.Windows, fired: pd.DatetimeIndex) -> pd.DataFrame:
    """The average change of the windows that ended by the open of each signal's own bar."""
    ts, change = pd.DatetimeIndex(every.rows["ts"]), pd.Series(every.changes[:, -1])
    ended = ts.get_indexer(fired) - every.steps[-1] - 1
    known = change.expanding().agg(["mean", "count"]).reindex(ended)
    return pd.DataFrame(
        {"average": known["mean"].to_numpy(), "count": known["count"].fillna(0).to_numpy()}, fired
    )


def agrees_with_the_page(
    effect: SignalEffect,
    bars: pd.DataFrame,
    fired: pd.DatetimeIndex,
    changes: pd.DatetimeIndex,
    timeframe: str,
    *,
    since: pd.Timestamp,
    sells: bool,
    zone: str = "Asia/Taipei",
) -> None:
    """Fail unless each figure of ``effect`` is the one the page's functions have of ``windows``.

    It differs by design in the intervals, Newey-West's in place of the page's.
    """
    held = bars.rename_axis("ts").reset_index()
    decided = pd.DatetimeIndex(held["ts"][held["ts"] >= since])
    same = {"check_dtype": False, "check_names": False, "check_index_type": False}
    figures = ["count", "change", "rises", "mfe", "mae", "edge"]
    assert effect.at
    for later, found in effect.at.items():
        ours = windows(held, fired, changes, later, timeframe)
        every = windows(held, decided, changes, later, timeframe)
        summary = queries.signal_summary(ours, sells=sells)
        # The page's table lists some lengths, and its charts draw others on the way.
        assert set(queries.signal_lengths(later)) <= set(effect.by_bars.index)
        steps = summary.index.intersection(effect.by_bars.index)
        stored = effect.by_bars.loc[steps]
        pd.testing.assert_frame_equal(stored[figures], summary.loc[steps, figures], **same)
        usual = queries.signal_summary(every, sells=sells, whole=True)
        renamed = stored[[f"all_{name}" for name in figures]].set_axis(figures, axis=1)
        pd.testing.assert_frame_equal(renamed, usual.loc[steps, figures], **same)

        assert {"crosses": found.crosses, "ended": found.ended, "unlisted": 0} == queries.left_out(
            ours, len(fired)
        )
        times = ours.rows.loc[ours.measured, "ts"]
        assert (found.first, found.last) == (times.iloc[0], times.iloc[-1])
        signals = ours.changes[ours.measured, -1]
        everywhere = every.changes[every.measured, -1]
        assert np.isclose(found.median, np.median(signals), atol=1e-12)
        assert np.isclose(found.all_median, np.median(everywhere), atol=1e-12)
        middle = np.subtract(*np.quantile(signals, [0.55, 0.45]))
        assert np.isclose(found.middle, middle, atol=1e-12)
        pd.testing.assert_frame_equal(
            found.shares, queries.distribution(signals, everywhere), **same
        )

        until = average_until(every, fired)
        enough = queries.enough_before(until, later)
        assert found.early == (ours.measured & ~enough).sum()
        line = queries.over_time(ours, until, enough)
        total = found.over_time["total"].cumsum()
        quarters = pd.DatetimeIndex(line["ts"]).floor("15min")
        by_quarter = line["total"].groupby(quarters).last()
        pd.testing.assert_series_equal(total, by_quarter, **same)
        periods = queries.calendar_periods(
            decided[0], decided[-1], zone, lambda each: np.ones(len(each.labels)), 1
        )
        rows = queries.period_differences(ours, until, enough, periods)
        for part, edges in (
            (rows.iloc[:-1], periods.edges),
            (rows.iloc[-1:], periods.edges[[0, -1]]),
        ):
            stored = differences_between(found.over_time, edges, later).set_index(part.index)
            columns = ["count", "separate", "difference"]
            pd.testing.assert_frame_equal(stored[columns], part[columns], **same)


def check(cursor: object) -> None:
    rng = np.random.default_rng(0)

    def rows(run_id: str) -> tuple[int, int]:
        found = []
        for table in ("signal_effects", "signal_effect_details"):
            cursor.execute(f"SELECT COUNT(*) FROM {table} WHERE run_id = %s", (run_id,))
            found.append(cursor.fetchone()[0])
        return tuple(found)

    def delete(run_id: str) -> None:
        cursor.execute("DELETE FROM backtest_runs WHERE run_id = %s", (run_id,))
        assert rows(run_id) == (0, 0)
        cursor.connection.commit()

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
            signals = pd.Series(rng.choice([-1.0, 1.0, 1.0], len(fires)), index=fires)
            saved = {
                "bars_by_symbol": {SYMBOL: bars},
                "signal_series_by_symbol": {SYMBOL: signals},
                "exit_signal_series_by_symbol": {SYMBOL: signals.abs()[::5]},
            }
            counts = timescale_writer.save_backtest_output(run, **saved)
            assert rows(RUNS[0])[0] == counts["signal_effects"] > 0
            for kind, side, among, sells in (
                ("entry", 1, signals > 0, False),
                ("entry", -1, signals < 0, True),
                ("exit", 0, np.arange(len(signals)) % 5 == 0, True),
            ):
                effect = load_signal_effect(RUNS[0], SYMBOL, kind, side)
                agrees_with_the_page(
                    effect,
                    bars,
                    signals.index[among],
                    pd.DatetimeIndex([], tz="UTC"),
                    timeframe,
                    since=pd.Timestamp(run.run_metadata.started_at),
                    sells=sells,
                )
            # The signals are told apart by sign, so there is nothing for both together.
            assert load_signal_effect(RUNS[0], SYMBOL, "entry", 0) is None
            print(f"{timeframe}: the stored figures of {len(signals):,} signals are the page's")

        # Saved again they are those of the run as it is now, and with nothing to measure none.
        before = load_signal_effect(RUNS[0], SYMBOL, "entry", 1).by_bars
        saved["bars_by_symbol"] = {SYMBOL: some_bars(minutes, rng)}
        timescale_writer.save_backtest_output(run, **saved)
        after = load_signal_effect(RUNS[0], SYMBOL, "entry", 1).by_bars
        assert len(after) == len(before) and not np.allclose(after["change"], before["change"])
        with patch.object(timescale_writer, "measure_run_signals", side_effect=MemoryError):
            counts = timescale_writer.save_backtest_output(run, **saved)
        assert counts["signal_effects"] == 0 and counts["run_bars"] == len(minutes)
        assert rows(RUNS[0]) == (0, 0)
        assert load_signal_effect(RUNS[0], SYMBOL, "entry", 1) is None
        timescale_writer.save_backtest_output(run, **saved)
        timescale_writer.save_backtest_output(run, **{**saved, "bars_by_symbol": None})
        assert rows(RUNS[0]) == (0, 0)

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
        assert rows(RUNS[0]) == (0, 0)
        print("a run saved again or deleted while it is measured keeps no figures of before")

        # Signals of which none has a whole window: a count of zero, no averages, empty arrays.
        last = pd.Series(1.0, index=minutes[-1:])
        few = {"bars_by_symbol": saved["bars_by_symbol"], "signal_series_by_symbol": {SYMBOL: last}}
        timescale_writer.save_backtest_output(run, **few)
        effect = load_signal_effect(RUNS[0], SYMBOL, "entry", 0)
        assert (effect.by_bars["count"] == 0).all() and effect.by_bars["change"].isna().all()
        for found in effect.at.values():
            assert (found.first, found.last, found.ended, found.early) == (None, None, 1, 0)
            assert found.over_time.empty and found.shares["signals"].isna().all()
            assert np.isfinite(found.shares["usual"]).all() and np.isnan(found.median)
            edges = pd.DatetimeIndex(["2026-11-01", "2026-12-01"], tz="UTC")
            assert differences_between(found.over_time, edges, 1)["count"].tolist() == [0]
        print("signals without a whole window are stored and read as a count of zero")

        # A run that replaces another, or is deleted, leaves none of its rows behind.
        key = {"config_hash": "stored-effects-check", "backtest_revision": "r1"}
        timescale_writer.save_backtest_output(run, **saved, **key)
        assert all(rows(RUNS[0]))
        other = a_run(saved["bars_by_symbol"][SYMBOL], run_id=RUNS[1], timeframe="M1")
        timescale_writer.save_backtest_output(other, **saved, **key, replace_existing=True)
        assert rows(RUNS[0]) == (0, 0) and all(rows(RUNS[1]))
        delete(RUNS[1])
        print("rewritten, replaced and deleted runs keep no figures of before")
    finally:
        cursor.connection.rollback()
        for table in ("signal_events", "position_events", "backtest_runs"):
            cursor.execute(f"DELETE FROM {table} WHERE run_id = ANY(%s)", (list(RUNS),))
        cursor.connection.commit()
