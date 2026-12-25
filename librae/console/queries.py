"""SQL over the engine tables and the pure functions that shape its results.

Nothing here imports Streamlit, so every function can be tested without a
browser or a database. Each statement takes positional ``%s`` parameters.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from librae.console import tz
from librae.core.metrics import (
    closed_trades,
    drawdown_from_peak,
    solvent_length,
    summarize_performance,
)
from librae.core.readiness import next_expected_close
from librae.core.rolled_series import contract_end
from librae.core.run_config import HEARTBEAT_STALE_AFTER_POLLS, DecideAt
from librae.core.taifex import taifex_last_trading_close, taifex_roll_session
from librae.core.trading_calendar import (
    ALWAYS_OPEN_CALENDAR,
    TAIFEX_INDEX_CALENDAR,
    decision_clock_text,
    next_segment_open_after,
    segment_closes,
    session_bounds,
    trading_days_per_year,
)
from librae.core.utils import interval_to_timedelta, to_canonical

logger = logging.getLogger(__name__)

# Result sizes are bounded: the runs listed, and the newest rows of a run.
RECENT_RUNS = 200
HISTORY_ROWS = 50_000
RECENT_EVENTS = 1_000
# Runs of one strategy offered for comparison: the newest ones, by name rather than
# among the RECENT_RUNS of every strategy.
COMPARE_RUNS = 100
# Runs of one account and mode chained into deployments. A deployment that goes back further
# shows no figures: cutting its first runs would move its start and every figure with it.
DEPLOYMENT_RUNS = 1_000
# Rows of position events, and again of financing, the trade figures read over every run they
# pool: a deployment's runs, or a backtest. More shows no trade figures: cutting rows could
# split a trade.
TRADE_ROWS = 50_000
# Charts draw a series at a display resolution chosen from the span shown, apart from the
# resolution a run executes on. Buckets start at BUCKET_ORIGIN, a Monday at UTC midnight and
# TimescaleDB time_bucket's default origin, so a week starts on Monday and every shorter bucket
# at a whole multiple from it.
RESOLUTIONS = ("M1", "M5", "M15", "M30", "H1", "H4", "D1", "W1")
BUCKET_ORIGIN = pd.Timestamp("2000-01-03", tz="UTC")
# A chart reads at most MAX_POINTS buckets; a longer span is drawn at a coarser resolution or
# in a window of that many buckets. A price bucket aggregates every stored bar in it, so a
# price window also holds at most MAX_SOURCE_BARS of the run's own bars.
MAX_POINTS = 5_000
MAX_SOURCE_BARS = 200_000
# About this many bars between consecutive entries make a trade pattern readable.
BARS_BETWEEN_TRADES = 12
# The Price and fills chart loads bars by time, not by count: the newest
# DEFAULT_WINDOW_BARS bar lengths, or a trade with TRADE_PAD_BARS either side.
DEFAULT_WINDOW_BARS = 1_000
TRADE_PAD_BARS = 50

RUNS = """
    SELECT run_id, strategy_name, mode, timeframe, run_at, started_at, poll_seconds,
           last_heartbeat_at, strategy_version, code_revision
    FROM backtest_runs
    ORDER BY run_at DESC, run_id
    LIMIT %s
"""

SIGNAL_RUNS = """
    SELECT br.run_id, br.strategy_name, br.mode, br.timeframe, br.run_at, br.started_at,
           br.poll_seconds, br.last_heartbeat_at, br.strategy_version, br.code_revision
    FROM backtest_runs br
    WHERE EXISTS (SELECT 1 FROM signal_events s WHERE s.run_id = br.run_id)
    ORDER BY br.run_at DESC, br.run_id
    LIMIT %s
"""

# Halt flag and last decision bar come from the live runtime's checkpoint, the
# state a restart resumes from; a backtest has no checkpoint row. A run is
# bankrupt when any of its accounts is. ``stopped_at`` is when a sim or live
# engine last recorded a clean stop; a backtest never has one.
RUN_STATE = """
    SELECT br.mode, br.timeframe, br.poll_seconds, br.last_heartbeat_at, br.stopped_at,
           rs.halted, rs.last_decision_bar, sp.bankrupt, now() AS read_at
    FROM backtest_runs br
    LEFT JOIN LATERAL (
      SELECT bool_or((state->>'halted')::boolean) AS halted,
             MAX((state->>'last_cycle_ts')::timestamptz) AS last_decision_bar
      FROM execution_runtime_state
      WHERE run_id = br.run_id
    ) rs ON true
    LEFT JOIN LATERAL (
      SELECT COALESCE(bool_or(bankrupt), false) AS bankrupt
      FROM strategy_performance
      WHERE run_id = br.run_id
    ) sp ON true
    WHERE br.run_id = %s
"""

# The configuration a run was started with, for the strategy page's info panel.
RUN_INFO = """
    SELECT run_id, mode, symbols, timeframe, session_mode, data_source,
           data_source_by_symbol, primary_subscriptions, poll_seconds,
           started_at, ended_at, params, execution_policy, risk_policy, description
    FROM backtest_runs
    WHERE run_id = %s
"""

# The trading sessions a backtest's data source had no bars for, as it saved them.
RUN_DATA_GAPS = """
    SELECT session_mode, data_gaps
    FROM backtest_runs
    WHERE run_id = %s
"""

DATA_GAP_NOTE = (
    "No bars for these trading sessions although the exchange calendar has them open; "
    "a position held across them takes the move at the next bar, "
    "which can bias overnight holds"
)


def data_gaps(row: pd.DataFrame) -> list[tuple[str, str]]:
    """``(date, text)`` of each stored data gap of ``RUN_DATA_GAPS``'s row; none when unset or unreadable.

    The text is the symbol, the date and the bar sessions the run covers.
    """
    if row.empty:
        return []
    stored = row["data_gaps"].iloc[0]
    if isinstance(stored, str):
        try:
            stored = json.loads(stored)
        except ValueError:
            return []
    if not isinstance(stored, list):
        return []
    mode = row["session_mode"].iloc[0]
    session = _BAR_SESSIONS.get(mode, str(mode))
    return [
        (gap["date"], f"{gap['symbol']} {gap['date']} ({session})")
        for gap in stored
        if isinstance(gap, dict) and {"date", "symbol"} <= gap.keys()
    ]


# The runs of one strategy a run can be compared with, newest first.
STRATEGY_RUNS = """
    SELECT run_id, mode, strategy_version, code_revision, run_at, started_at
    FROM backtest_runs
    WHERE strategy_name = %s
    ORDER BY run_at DESC, run_id
    LIMIT %s
"""

# What the settings comparison reads of one run: its version settings and the
# environment recorded beside them. ``broker`` is recorded for live runs only.
RUN_VERSION = """
    SELECT run_id, mode, strategy_version, code_revision, version_settings, started_at,
           ended_at, data_source, data_source_by_symbol,
           execution_identity->>'broker' AS broker
    FROM backtest_runs
    WHERE run_id = %s
"""

# The accounts a run reported and the cash each started with.
RUN_ACCOUNT_CASH = """
    SELECT account_id, currency, initial_cash
    FROM strategy_performance
    WHERE run_id = %s
    ORDER BY account_id
"""

# The run that ``run`` continues; no row where it started an account of its own. A sim deployed on
# another image takes over the old run's cash and positions under a new run id, and its first
# runtime event names that run. A position it took over has its earlier fills and financing there.
_CONTINUED = """
          SELECT detail->>'continued_from' AS run_id
          FROM runtime_events
          WHERE run_id = {run} AND event_type = 'state_recovered'
            AND detail->>'continued_from' IS NOT NULL
          ORDER BY ts
          LIMIT 1"""

# The run given and, ``back`` one by one, those it continues. No clock orders the runs of an
# account for certain, so links that led back to a run would be followed for ever: the steps are
# limited, and a run counts once, where it is met first.
_LINEAGE = f"""
    WITH RECURSIVE steps AS (
      SELECT %s::text AS run_id, 0 AS back
      UNION ALL
      SELECT earlier.run_id, s.back + 1
      FROM steps s
      CROSS JOIN LATERAL ({_CONTINUED.format(run="s.run_id")}
      ) earlier
      WHERE s.back < {DEPLOYMENT_RUNS}
    ),
    lineage AS (SELECT run_id, MIN(back) AS back FROM steps GROUP BY run_id)"""

# The recursion of ``bars_of (shown, run_id)``: the bars that stand for run ``shown`` are its own
# and, while it lacks one of a symbol it trades, those of the run it continues. UNION drops a run
# met before, which ends it. The look for a bar starts at the newest, where a run's bars are:
# MIN(ts) would try every chunk from the oldest.
_BARS_OF = f"""UNION
      SELECT b.shown, earlier.run_id
      FROM bars_of b
      CROSS JOIN LATERAL ({_CONTINUED.format(run="b.run_id")}
      ) earlier
      WHERE (
        SELECT bool_or((
          SELECT ts FROM run_bars
          WHERE run_id = b.run_id AND symbol = traded.symbol
          ORDER BY ts DESC
          LIMIT 1
        ) IS NULL)
        FROM backtest_runs r, jsonb_array_elements_text(r.symbols) traded (symbol)
        WHERE r.run_id = b.run_id
      )"""

# When the bar that an equity point of run ``run`` is of ended: when its bars there could first be
# read, which is their close as the trading calendar or the source has it, and a minute more where
# a session ends. The one time a bar's end is taken from: a timeframe's length is not it, as a day
# bar can last over a weekend and a session's last bar an hour of four. Fills, financing and bars
# before it are part of the point, which is stamped with the bar's start and written once it ended.
# Without a stored bar, only what is stamped with the point's own time is: a backtest's and a sim's
# fills all are of a bar's start.
_BAR_END = """COALESCE((
          SELECT MAX(bar.available_at)
          FROM jsonb_array_elements_text({run}.symbols) AS traded (symbol)
          JOIN run_bars bar
            ON bar.run_id = {run}.run_id AND bar.symbol = traded.symbol AND bar.ts = {ts}
        ), {ts} + interval '1 microsecond')"""

# Seek on (run_id, account_id, ts) for each UTC day's last equity over the whole of each run:
# days left out would make one day's change of all that happened in them. It is one seek per day
# a run went on, as ``EQUITY_BUCKETS`` takes for a backtest.
# UNION keeps the first point and collapses repeated samples over market closures.
# The account's runs come from strategy_performance, which a sim or live run seeds when it
# starts, so no other run's equity is read. A run's first point is no older than the newest
# bar when it started, so its seek starts a year before the start, which covers bars up to a
# month long and a market closure: in chunks that one long backtest of the account fills,
# the planner takes the ts index and would otherwise scan each of them for every run.
DEPLOYMENT_HISTORY = f"""
    WITH deployment_runs AS MATERIALIZED (
      SELECT r.run_id, r.config_hash, r.strategy_version, r.code_revision, r.timeframe, r.symbols,
             sp.account_id, sp.initial_cash, COALESCE(r.started_at, r.run_at) AS started_at,
             COALESCE(r.ended_at, CASE WHEN r.last_heartbeat_at IS NULL
                       OR r.stopped_at >= r.last_heartbeat_at THEN r.stopped_at END) AS ended_at
      FROM strategy_performance sp
      JOIN backtest_runs r ON r.run_id = sp.run_id
      WHERE sp.account_id = %s AND r.mode = %s
    ),
    matching AS (
      SELECT d.*, first_point.ts AS first_ts, first_point.equity AS first_equity,
        ({_CONTINUED.format(run="d.run_id")}
        ) AS continued_from
      FROM deployment_runs d
      JOIN LATERAL (
        SELECT ts, equity FROM equity_curve e
        WHERE e.run_id = d.run_id AND e.account_id = d.account_id
          AND e.ts >= d.started_at - interval '366 days'
        ORDER BY ts LIMIT 1
      ) first_point ON true
      ORDER BY d.started_at DESC, d.run_id DESC LIMIT %s + 1
    )
    SELECT m.run_id, m.config_hash, m.strategy_version, m.code_revision, m.timeframe,
           m.initial_cash, m.started_at, m.ended_at, m.continued_from, latest.bar_end,
           points.ts, points.equity
    FROM matching m
    JOIN LATERAL (
      SELECT ts, {_BAR_END.format(run="m", ts="e.ts")} AS bar_end
      FROM equity_curve e
      WHERE e.run_id = m.run_id AND e.account_id = m.account_id
      ORDER BY ts DESC LIMIT 1
    ) latest ON true
    JOIN LATERAL (
      SELECT m.first_ts AS ts, m.first_equity AS equity
      UNION
      SELECT sample.ts, sample.equity
      FROM generate_series(
             date_trunc('day', m.first_ts, 'UTC'),
             date_trunc('day', latest.ts, 'UTC'), interval '24 hours') AS days(start_ts)
      JOIN LATERAL (
        SELECT ts, equity FROM equity_curve e
        WHERE e.run_id = m.run_id AND e.account_id = m.account_id
          AND ts < days.start_ts + interval '24 hours'
        ORDER BY ts DESC LIMIT 1
      ) sample ON true
    ) points ON true
"""

# The worst fall from a previous high of each chain of runs, over every equity point: the
# measure of a backtest's stored drawdown (``drawdown_from_peak``). A run's ``base`` puts its
# equity on its chain's fixed capital (``drawdown_params``).
# The points are read a UTC day at a time, first for each day's high and then against the
# highest point before it, so neither the window over a day's points nor the sort of the days
# grows with the run: a year of minute bars takes a few megabytes.
EQUITY_DRAWDOWNS = """
    WITH spans AS (
      SELECT *, %s::text AS account_id
      FROM unnest(%s::text[], %s::text[], %s::float8[], %s::timestamptz[], %s::timestamptz[])
        WITH ORDINALITY AS s(chain, run_id, base, first_ts, last_ts, place)
    ),
    days AS (
      SELECT s.*, day.start_ts, points.high
      FROM spans s
      CROSS JOIN LATERAL generate_series(
             date_trunc('day', s.first_ts, 'UTC'), s.last_ts, interval '24 hours') AS day(start_ts)
      CROSS JOIN LATERAL (
        SELECT s.base + MAX(equity) AS high
        FROM equity_curve e
        WHERE e.run_id = s.run_id AND e.account_id = s.account_id
          AND ts >= GREATEST(day.start_ts, s.first_ts) AND ts <= s.last_ts
          AND ts < day.start_ts + interval '24 hours'
      ) points
      WHERE points.high IS NOT NULL
    ),
    peaks AS (
      SELECT *, MAX(high) OVER (
               PARTITION BY chain ORDER BY place, start_ts
               ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING) AS earlier_high
      FROM days
    )
    SELECT d.chain AS run_id, MIN(worst.drawdown) AS max_drawdown
    FROM peaks d
    CROSS JOIN LATERAL (
      SELECT MIN(equity / GREATEST(d.earlier_high, high) - 1) AS drawdown
      FROM (
        SELECT d.base + equity AS equity, d.base + MAX(equity) OVER (ORDER BY ts) AS high
        FROM equity_curve e
        WHERE e.run_id = d.run_id AND e.account_id = d.account_id
          AND ts >= GREATEST(d.start_ts, d.first_ts) AND ts <= d.last_ts
          AND ts < d.start_ts + interval '24 hours'
      ) points
    ) worst
    GROUP BY d.chain
"""


@dataclass(frozen=True)
class DeploymentSegment:
    """One deployment's ``DEPLOYMENT_HISTORY`` rows and how it borders the account's others.

    ``earlier_cash`` is the starting capital of the deployment before this one, if any;
    ``later`` says a newer deployment of the account and mode follows.
    """

    rows: pd.DataFrame
    earlier_cash: float | None
    later: bool


# Why a sim or live run has no deployment figures.
NOT_IN_HISTORY = (
    "the run is outside its deployment history: it has no performance row, or its deployment "
    f"goes back beyond the account's latest {DEPLOYMENT_RUNS:,} runs of the mode"
)
UNCHAINED = "the deployment's runs cannot be chained"


def _took_over_unread(runs: pd.DataFrame) -> pd.Series:
    """Which of ``runs``, each with its first ``equity``, took over from a run not among them.

    A run without equity is not among them either, but left nothing: the one that continues it
    starts from the configured cash.
    """
    earlier = runs["continued_from"]
    moved = runs["equity"].astype(float) != runs["initial_cash"].astype(float)
    return earlier.notna() & ~earlier.isin(runs.index) & moved


def deployment_segment(rows: pd.DataFrame, run_id: object) -> DeploymentSegment:
    """The runs of ``rows`` that form the deployment holding ``run_id``.

    A run whose configured initial cash differs from the previous run's starts a new
    deployment, as a track record starts over after a change in capital. One that continues
    another is in that one's deployment, whatever ran in between. Runs are in start
    order, as ``deployment_history`` chains them. A run not among the rows has no
    deployment here (``NOT_IN_HISTORY``): its rows are empty rather than another
    deployment's. So are those of the oldest deployment when ``rows`` holds more than
    ``DEPLOYMENT_RUNS`` runs, as its first runs may not have been read, and of one that took
    over from a run not read.
    """
    if rows.empty or run_id not in set(rows["run_id"]):
        return DeploymentSegment(rows.iloc[:0], None, False)
    runs = rows.sort_values(["started_at", "run_id", "ts"]).drop_duplicates("run_id")
    runs = runs.set_index("run_id")
    cash = runs["initial_cash"].astype(float)
    # Each run's deployment by its first run.
    starts: dict[object, object] = {}
    previous = None
    for run, earlier in zip(cash.index, runs["continued_from"], strict=True):
        if earlier in starts:
            starts[run] = starts[earlier]
        else:
            same = previous is not None and cash[run] == cash[previous]
            starts[run] = starts[previous] if same else run
        previous = run
    segment = pd.Series(starts)
    chosen = segment[run_id]
    cut = chosen == segment.iloc[0] or _took_over_unread(runs)[segment == chosen].any()
    if len(runs) > DEPLOYMENT_RUNS and cut:
        return DeploymentSegment(rows.iloc[:0], None, False)
    before = cash.shift()[chosen]
    return DeploymentSegment(
        rows[rows["run_id"].map(segment) == chosen],
        None if pd.isna(before) else float(before),
        bool(chosen != segment.iloc[-1]),
    )


def deployment_history(rows: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Chain cash changes within each run so restarted capital contributes no P&L.

    A restarted run can record its first points on bars older than the last bar its
    predecessor recorded. Those points move to the predecessor's last time and keep their
    P&L. Runs overlap when an earlier run's recorded end, or the start of its last bar,
    comes after a later run's start. A run without a recorded end is judged by its last bar
    alone, which misses an overlap shorter than a bar plus the bar's delay.

    Each run also keeps ``net_pnl``, its last equity minus its first, and those two points' own
    times, ``first_equity_at`` and ``last_equity_at``, where the chart's points may have moved.
    ``bar_end`` is when the bar of the last one ended (``_BAR_END``).
    ``origin`` is the first run of its account: itself, or that of the run it continues.

    The curve has the cumulative ``pnl``, and ``growth``: what one unit of money would have become
    had each run gone on with all that the one before it left, so that a restart is no return.
    ``starts`` marks a time that has only the first point of a run, which measures nothing yet.
    """
    ordered = rows.sort_values(["started_at", "run_id", "ts"])
    if not np.isfinite(ordered["equity"].astype(float)).all():
        raise ValueError("Missing equity prevents chaining these runs.")
    by_run = ordered.groupby("run_id", sort=False)
    first_bar, last_bar = by_run["ts"].first(), by_run["ts"].last()
    ended = pd.to_datetime(by_run["ended_at"].first(), utc=True).fillna(last_bar)
    reached = last_bar.where(last_bar > ended, ended)
    if (reached.cummax().shift() > by_run["started_at"].first()).any():
        raise ValueError("Run periods overlap. Their P&L cannot be chained.")
    ordered = ordered.assign(ts=ordered["ts"].cummax())
    by_run = ordered.groupby("run_id", sort=False)
    runs = ordered.drop_duplicates("run_id").set_index("run_id")
    runs["last_ts"] = by_run["ts"].last()
    runs["first_equity_at"] = first_bar
    runs["last_equity_at"] = last_bar
    runs["net_pnl"] = by_run["equity"].last() - runs["equity"]
    runs["total_return"] = by_run["equity"].last() / runs["equity"].where(runs["equity"] > 0) - 1
    origins: dict[object, object] = {}
    for run_id, earlier in runs["continued_from"].items():
        origins[run_id] = origins.get(earlier, run_id)
    runs["origin"] = pd.Series(origins)
    # Points sharing a time keep the last cumulative P&L, which includes all of them.
    first, last = by_run["equity"].first(), by_run["equity"].last()
    # A run without equity to start with has no return, and what one lost for good stays lost.
    grew = (last / first).where(first > 0, 0.0).clip(lower=0.0)
    start = grew.cumprod().shift(fill_value=1.0).where(first > 0, 0.0)
    growth = ordered["equity"] / ordered["run_id"].map(first.where(first > 0, 1.0))
    curve = ordered[["ts"]].assign(
        pnl=by_run["equity"].diff().fillna(0).cumsum(),
        growth=growth * ordered["run_id"].map(start),
        starts=(~ordered["run_id"].duplicated()).groupby(ordered["ts"]).transform("all"),
    )
    return curve.drop_duplicates("ts", keep="last"), runs


def deployment_result(curve: pd.DataFrame, runs: pd.DataFrame) -> dict[str, float]:
    """Cash changes share a fixed base even when later runs reset capital.

    ``equity`` is that base, ``capital``, plus the net P&L: what the account would hold had no
    restart reset it. It is ``capital`` times one plus ``total_return``. The max drawdown needs
    every equity point, which ``curve`` does not hold: ``EQUITY_DRAWDOWNS``.

    The ratios are of the daily returns a backtest's are (``daily_risk``), each run's on its own
    equity, linked over restarts by ``growth``. So a deployment of one run reads as that run does.
    """
    capital = float(runs["equity"].iloc[0])
    pnl = curve["pnl"]
    # A restart can give a day several samples. Its last one includes every run. A day with only
    # the start of a later run has no return, as a run's own first day has none. The first point
    # stays beside its day's last, as the start of the first return.
    days = pd.to_datetime(curve["ts"], utc=True).dt.normalize()
    kept = ~days.duplicated(keep="last") & ~curve["starts"].groupby(days).transform("all")
    kept.iloc[0] = True
    daily = curve.loc[kept, ["ts"]].assign(equity=curve.loc[kept, "growth"])
    return {
        "capital": capital,
        "equity": capital + pnl.iloc[-1],
        "net_pnl": pnl.iloc[-1],
        "total_return": pnl.iloc[-1] / capital if capital > 0 else np.nan,
        **daily_risk(daily),
    }


def drawdown_params(
    rows: pd.DataFrame, run_ids: list[str], account_id: str, *, by_deployment: bool
) -> tuple | None:
    """``EQUITY_DRAWDOWNS`` parameters for ``run_ids``, from the account's ``rows``.

    A run's drawdown is that of the deployment holding it (``by_deployment``) or its own.
    ``rows`` is ``DEPLOYMENT_HISTORY``'s. A deployment's equity is its starting capital plus the
    P&L of every run so far, so each run's points are raised by what the earlier runs made and
    by the difference between the two starting equities. Leaves out a run the history does not
    hold, runs that cannot be chained and a start without equity; None when no run is left.
    """
    spans = []
    for run_id in run_ids:
        if by_deployment:
            held = deployment_segment(rows, run_id).rows
        else:
            held = rows if rows.empty else rows[rows["run_id"] == run_id]
        if held.empty:
            continue
        try:
            _, runs = deployment_history(held)
        except ValueError:
            continue
        capital = float(runs["equity"].iloc[0])
        if capital <= 0:
            continue
        earned = 0.0
        for run in runs.itertuples():
            base = capital + earned - float(run.equity)
            spans.append((run_id, run.Index, base, run.first_equity_at, run.last_equity_at))
            earned += float(run.net_pnl)
    if not spans:
        return None
    return (account_id, *(list(column) for column in zip(*spans, strict=True)))


def recorded_rows(rows: pd.DataFrame, runs: pd.DataFrame) -> pd.DataFrame:
    """``TRADE_EVENTS`` or ``TRADE_FINANCING`` rows that are part of their account's last equity.

    ``runs`` is ``deployment_history``'s. The account's last equity is its newest run's and has
    what happened before its ``bar_end``. That run took over with all that is stored of those
    before it, so their rows count whole, as in ``OPEN_POSITIONS_BEFORE`` and ``ACCOUNT_OVERVIEW``.
    """
    if rows.empty:
        return rows
    newest = runs[~runs["origin"].duplicated(keep="last")]
    ends = rows["run_id"].map(pd.to_datetime(newest["bar_end"], utc=True))
    return rows[ends.isna() | (pd.to_datetime(rows["ts"], utc=True) < ends)]


def _in_run_order(rows: pd.DataFrame, run_ids: pd.Index) -> pd.DataFrame:
    """``rows`` by run in the order of ``run_ids``, each run's rows in the order they have."""
    place = {run_id: number for number, run_id in enumerate(run_ids)}
    return rows.iloc[rows["run_id"].map(place).to_numpy().argsort(kind="stable")]


# The share of capital by which a run without a position may differ from its closed trades:
# rounding of stored floats, far below one unit of money.
_UNEXPLAINED = 1e-8


def split_net_pnl(
    runs: pd.DataFrame, events: pd.DataFrame, trades: pd.DataFrame, *, replaced: bool
) -> dict[str, float]:
    """A deployment's net P&L as closed trades, positions held now, and positions left open.

    ``runs`` is ``deployment_history``'s, ``events`` its ``TRADE_EVENTS`` in stored order and
    ``trades`` their ``pooled_trades``, both limited by ``recorded_rows``. ``replaced`` says a
    newer deployment follows, so its last run was replaced too.

    The parts are worked out by account (``origin``): a run that continues another keeps its
    positions, so the two are one, and only a run that starts over leaves positions behind.
    The engine's equity is cash plus positions at their last price, so the part of an account's
    P&L its closed trades do not explain is that of the quantity it still held: price P&L from the
    average entry, minus the entry costs of that quantity, plus the financing accrued on it. An
    exit takes its share of both (``closed_trades``). For the newest run's account this is
    ``open_pnl``; for one that a later run replaced, ``left_open_pnl``: valued at its last price
    and never closed. The three add up to the net P&L. ``left_open`` counts the positions behind
    the last of them, the legs of one order as one, as the closed trades count.

    An account that held nothing must be explained by its closed trades alone. Raises
    ``ValueError`` where it is not, such as when a fill was not stored: the parts would be a guess.
    So they would where a run took over from one that is not in ``runs``, with positions unknown.
    """
    if _took_over_unread(runs).any():
        raise ValueError("a run continues one that is not stored")
    origin = runs["origin"]
    made = runs["net_pnl"].astype(float).groupby(origin, sort=False).sum()
    closed = trades["net_pnl"].astype(float).groupby(trades["run_id"].map(origin)).sum()
    rest = made - closed.reindex(made.index).fillna(0.0)
    last = _in_run_order(events, runs.index).assign(origin=lambda rows: rows["run_id"].map(origin))
    last = last.drop_duplicates(["origin", "symbol"], keep="last")
    last = last[last["remaining_quantity"].astype(float) > 0]
    holding = made.index.isin(last["origin"])
    capital = runs["equity"].reindex(made.index).abs()
    unexplained = ~holding & (rest.abs() > _UNEXPLAINED * capital).to_numpy()
    if unexplained.any():
        raise ValueError("a run without a position has P&L that its closed trades do not explain")
    held = rest.where(holding, 0.0)
    now = 0.0 if replaced else float(held[origin.iloc[-1]])
    left = float(held.sum()) - now
    dropped = last if replaced else last[last["origin"] != origin.iloc[-1]]
    orders = dropped["group_id"].where(dropped["group_id"].notna(), dropped["symbol"])
    return {
        "closed_pnl": float(runs["net_pnl"].sum()) - now - left,
        "open_pnl": now,
        "left_open_pnl": left,
        "left_open": int(orders.groupby(dropped["origin"]).nunique().sum()),
    }


# With fewer daily returns than this an annualized ratio is mostly noise, so none is shown. Weekly
# and monthly returns need fewer, as each covers more time: 30 of them span more than 60 days do, and
# are enough to tell their own spread. The console's own choices, not conventions.
MIN_RATIO_DAYS = 60
MIN_RATIO_LONGER = 30


@dataclass(frozen=True)
class ReturnPeriod:
    """The time each of a run's returns covers, a ``unit``, and how to annualize a ratio of them.

    ``per_year`` is how many of them a year holds, None where that is not known: ``unknown`` says
    why. A ratio needs the ``fewest`` of them.
    """

    unit: str
    per_year: int | None
    fewest: int
    unknown: str = ""


def return_period(runs: pd.DataFrame) -> ReturnPeriod:
    """The period of the returns of ``runs``, their ``RUN_SUBSCRIPTIONS`` rows.

    Returns are daily, from each UTC day's last equity. A run on weekly or monthly bars has an
    equity point a week or a month, so its returns are that long: there are 52 or 12 a year, on
    every calendar. Bars of other lengths over a day, and runs whose returns are of different
    lengths or of markets open a different number of days, have no one number a year.
    """
    lengths = {
        to_canonical(each) if interval_to_timedelta(each) > pd.Timedelta(days=1) else "D1"
        for each in runs["timeframe"]
    }
    if lengths == {"D1"}:
        years = {
            days_per_year(calendars) for calendars in map(_calendars, runs["primary_subscriptions"])
        }
        if None in years:
            return ReturnPeriod("day", None, MIN_RATIO_DAYS, "No trading calendar recorded")
        if len(years) > 1:
            unknown = "Its runs' markets are open a different number of days a year"
            return ReturnPeriod("day", None, MIN_RATIO_DAYS, unknown)
        return ReturnPeriod("day", years.pop(), MIN_RATIO_DAYS)
    if lengths == {"W1"}:
        return ReturnPeriod("week", 52, MIN_RATIO_LONGER)
    if lengths == {"MN1"}:
        return ReturnPeriod("month", 12, MIN_RATIO_LONGER)
    return ReturnPeriod(
        "return", None, MIN_RATIO_LONGER, "Its bars have no fixed number of returns a year"
    )


def too_few_returns(count: object, period: ReturnPeriod) -> str | None:
    """Why ``count`` returns are too few for an annualized ratio; None when they are enough, or
    when no number of them would be."""
    if not period.per_year or count is None or pd.isna(count) or count >= period.fewest:
        return None
    return f"{int(count)} {period.unit}{'' if count == 1 else 's'}, needs {period.fewest}"


def _calendars(subscriptions: object) -> list[str]:
    """The trading calendars of a run's primary ``subscriptions``."""
    if not isinstance(subscriptions, list):
        return []
    return [
        sub["calendar_id"]
        for sub in subscriptions
        if isinstance(sub, dict) and isinstance(sub.get("calendar_id"), str)
    ]


def days_per_year(calendars: list[str]) -> int | None:
    """Daily returns in a year of a run on ``calendars``; None when none is recorded.

    A run with a market that never closes has an equity point, and a daily return, every day
    of the year, whatever its other markets do.
    """
    return max((trading_days_per_year(calendar) for calendar in calendars), default=None)


def annualized(result: dict, period: ReturnPeriod) -> dict[str, float]:
    """``result``'s Sharpe and Sortino times the square root of the returns in a year.

    The square-root rule holds for returns independent from one period to the next, so it is
    never applied to returns shorter than a day: scaling the ratio of an intraday run's per-bar
    returns by bars per year overstates it, and daily aggregation is what makes runs of any
    timeframe comparable. Unknown where ``period`` does not say how many a year holds, and over
    too few of them (``too_few_returns``).
    """
    enough = period.per_year and too_few_returns(result.get("risk_returns"), period) is None
    scale = np.sqrt(period.per_year) if enough else np.nan
    return {
        "sharpe": float(result["period_sharpe"]) * scale,
        "sortino": float(result["period_sortino"]) * scale,
    }


def with_deployment_returns(
    table: pd.DataFrame, histories: dict[tuple[str, str], pd.DataFrame]
) -> pd.DataFrame:
    """``table`` with each sim and live row's results over its deployment.

    ``table`` has ``run_id``, ``account_id``, ``mode`` and ``return``; ``histories`` maps an
    account and mode to its ``DEPLOYMENT_HISTORY`` rows. Its ``return`` and ``deployment_equity``
    are the Deployment group's for that run; ``equity``, where the table has one, stays the run's
    own. ``deployment_runs`` and ``deployment_start`` say how many runs it covers and when the
    first started. Where there is none, both are blank and ``deployment_note`` says why
    (``NOT_IN_HISTORY``, ``UNCHAINED``), never another deployment's figures. Backtest rows, and
    rows without an account, keep their own figures. The max drawdown is ``EQUITY_DRAWDOWNS``'s.
    """
    out = table.copy()
    returns = out["return"].astype(float)
    equities, counts, starts, notes = {}, {}, {}, {}
    results: dict[tuple, tuple[float, float, int, pd.Timestamp] | str] = {}
    for index, row in out.iterrows():
        rows = histories.get((row["account_id"], row["mode"]))
        if row["mode"] not in ("sim", "live") or rows is None:
            continue
        segment = deployment_segment(rows, row["run_id"]).rows
        key = (row["account_id"], row["mode"], row["run_id"] if segment.empty else None)
        key += tuple(segment["run_id"].unique())
        if key not in results:
            results[key] = NOT_IN_HISTORY
            if not segment.empty:
                try:
                    curve, runs = deployment_history(segment)
                except ValueError:
                    results[key] = UNCHAINED
                else:
                    summary = deployment_result(curve, runs)
                    results[key] = (
                        summary["total_return"],
                        summary["equity"],
                        len(runs),
                        pd.Timestamp(runs["started_at"].iloc[0]),
                    )
        result = results[key]
        if isinstance(result, str):
            returns[index], notes[index] = np.nan, result
        else:
            returns[index], equities[index], counts[index], starts[index] = result
    out["return"] = returns
    out["deployment_equity"] = pd.Series(equities, index=out.index, dtype=float)
    out["deployment_runs"] = pd.Series(counts, index=out.index, dtype=float)
    out["deployment_start"] = pd.to_datetime(pd.Series(starts, index=out.index), utc=True)
    out["deployment_note"] = pd.Series(notes, index=out.index, dtype=object)
    return out


@dataclass(frozen=True, eq=False)
class Stretch:
    """A time a position was held, from one of its entries to its next one or to an exit.

    Its ``average`` entry price is the same all through, as an exit leaves it as it is. ``runs``
    held the position, oldest first, and ``contract`` is a rolled series' at the end, None or NaN
    for another symbol. ``before`` is the stretch the entry it starts with ended, None for the
    position's first, and ``kept`` the share of the position after that entry it held before it.
    """

    symbol: str
    side: str
    runs: tuple[str, ...]
    start: pd.Timestamp
    start_price: float
    end: pd.Timestamp
    end_price: float
    average: float
    contract: object
    before: Stretch | None
    kept: float


def pooled_trades(
    events: pd.DataFrame, financing: pd.DataFrame, runs: pd.DataFrame | None = None
) -> pd.DataFrame:
    """The closed trades of every run in ``TRADE_EVENTS`` rows, with their ``run_id``.

    ``runs`` is ``deployment_history``'s, where the rows are a deployment's. Financing is
    attributed and legs grouped within each account (``origin``), as ``closed_trades`` does for
    one run, before they are pooled: a position that a run took over from the one it continues
    is one trade with its original entry. ``run_id`` is the run that closed it, for a multi-leg
    trade the account's last with a fill, and ``held_by`` the runs that held it, oldest first.
    ``stretch`` is the last ``Stretch`` a single-leg trade was held over, from the position's
    latest entry to the trade's exit, and leads to those before it. It is None when no run in
    ``events`` recorded the fill that opened the position, as others may be missing too.
    """
    parts = []
    if not events.empty:
        names = events["run_id"].unique()
        origin = pd.Series(names, index=names) if runs is None else runs["origin"]
        flows = (
            {key: rows for key, rows in financing.groupby(financing["run_id"].map(origin))}
            if not financing.empty
            else {}
        )
        for key, rows in events.groupby(events["run_id"].map(origin), sort=False):
            rows = _in_run_order(rows, origin.index)
            trades = closed_trades(rows, flows.get(key, pd.DataFrame()))
            if not trades.empty:
                parts.append(_with_fills(trades, rows, origin.index[origin == key]))
    if not parts:
        empty = closed_trades(events.iloc[:0], financing.iloc[:0])
        return empty.assign(run_id=None, held_by=None, stretch=None)
    return pd.concat(parts, ignore_index=True)


def _with_fills(trades: pd.DataFrame, events: pd.DataFrame, runs: pd.Index) -> pd.DataFrame:
    """One account's ``trades`` with the runs that closed and held each, and a single-leg trade's
    last stretch. ``runs`` are the account's, in order.

    ``closed_trades`` keeps exits in event order, so an account's single-leg trades are its exits
    without a group, one for one. A multi-leg trade has no one price to measure a move from and
    keeps None.
    """
    out = trades.assign(run_id=events["run_id"].iloc[-1], stretch=None)
    ours = events["event_type"].isin(("reduce", "close")) & events["group_id"].isna()
    exits = events[ours]
    single = out["group_id"].isna().to_numpy()
    if single.sum() != len(exits):
        raise ValueError("closed trades do not match the run's exit events")
    out.loc[single, "run_id"] = exits["run_id"].to_numpy()
    opened = events[events["event_type"] == "open"]
    openers = dict(
        zip(zip(opened["symbol"], opened["ts"], strict=True), opened["run_id"], strict=True)
    )
    place = {run_id: number for number, run_id in enumerate(runs)}
    out["held_by"] = [
        list(runs[place[openers.get((symbol, entry_at), closer)] : place[closer] + 1])
        for symbol, entry_at, closer in zip(
            out["symbol"], out["entry_at"], out["run_id"], strict=True
        )
    ]
    last = pd.Series(_last_stretches(events, runs), index=events.index, dtype=object)
    out.loc[single, "stretch"] = last[ours].to_numpy()
    return out


def _last_stretches(events: pd.DataFrame, runs: pd.Index) -> list[Stretch | None]:
    """The ``Stretch`` each of one account's ``events`` ended, None for one that opens a position
    and where the position's own opening is not among them."""
    names = tuple(runs)
    place = {run_id: number for number, run_id in enumerate(names)}
    ended: list[Stretch | None] = []
    # Of each symbol held: when it was opened, its latest entry, and the ``before`` and ``kept``
    # of a stretch that starts there.
    held: dict[str, tuple] = {}
    for event in events.itertuples(index=False):
        stretch = None
        if event.event_type == "open":
            held[event.symbol] = (event.ts, event, None, 1.0)
        elif event.symbol in held and held[event.symbol][0] == event.entry_at:
            opened_at, entry, before, kept = held[event.symbol]
            stretch = Stretch(
                symbol=event.symbol,
                side=event.side,
                runs=names[place[entry.run_id] : place[event.run_id] + 1],
                start=entry.ts,
                start_price=float(entry.price),
                end=event.ts,
                end_price=float(event.price),
                average=float(entry.entry_price),
                contract=event.contract,
                before=before,
                kept=kept,
            )
            if event.event_type == "add":
                quantity = float(event.remaining_quantity)
                share = 1 - float(event.fill_quantity) / quantity
                held[event.symbol] = (opened_at, event, stretch, share)
        if event.event_type == "close":
            held.pop(event.symbol, None)
        ended.append(stretch)
    return ended


def trade_stats(trades: pd.DataFrame) -> dict[str, float]:
    """Trade figures of ``pooled_trades``: count, win rate, profit factor and Trade Sharpe.

    Trade Sharpe is the mean over the sample standard deviation of the trades' net returns,
    per trade and not annualized. ``trade_t`` is its t-statistic, Trade Sharpe times the
    square root of the number of trades: how many standard errors the mean trade lies above
    zero. Both need two trades and some spread.
    """
    pnl = trades["net_pnl"].astype(float).to_numpy()
    returns = trades["net_return"].astype(float).to_numpy()
    wins, losses = pnl[pnl > 0], -pnl[pnl < 0]
    spread = returns.std(ddof=1) if len(returns) > 1 else np.nan
    sharpe = returns.mean() / spread if spread > 0 else np.nan
    return {
        "trades": len(pnl),
        "win_rate": len(wins) / len(pnl) if len(pnl) else np.nan,
        "profit_factor": wins.sum() / losses.sum() if len(losses) else np.nan,
        "trade_sharpe": sharpe,
        "trade_t": np.sqrt(len(returns)) * sharpe,
    }


# What a stretch's bars say of it: how many there are, how many stored versions they have, and
# the lowest and highest price that counts. Inside a bar the order of prices is unknown, so a bar
# holding the fill it starts with counts only its close, the one price known to follow the fill,
# and a bar holding the fill it ends with only its open; one holding both adds nothing to them.
_HELD_PRICES = """count(DISTINCT ts) AS bars, count(*) AS versions,
        min(CASE WHEN ts > t.start_at OR (ts = t.start_at AND open = t.start_price)
                 THEN CASE WHEN ts <= t.whole_to THEN low ELSE open END
                 WHEN ts <= t.whole_to THEN close END) AS low,
        max(CASE WHEN ts > t.start_at OR (ts = t.start_at AND open = t.start_price)
                 THEN CASE WHEN ts <= t.whole_to THEN high ELSE open END
                 WHEN ts <= t.whole_to THEN close END) AS high"""
_HELD_BARS = """FROM run_bars
        WHERE run_id = t.run_id AND symbol = t.symbol AND ts >= t.since AND ts <= t.until"""

# The lowest and highest price over each ``Stretch`` of closed trades, from its runs' stored bars
# at their last version, as RUN_BARS reads them. A fill at a bar's open, as a market order on the
# next bar is, leaves that bar whole. Backtest and sim stamp every fill with its bar's start, a
# limit or stop reached inside the bar included: the price of the fill it starts with tells the
# two apart, and the bar it ends in counts only its open either way. Bars of a rolled series count
# whole up to its switch, as an exit there trades the expiring contract and the bar is the next
# one's. ``bars`` counts the stored bars the stretch touched: none means the run stored no bars
# there, not a quiet market. The parameters are ``excursion_params``'s.
#
# A long run's trades hold millions of bars, so each bar must cost little. ``once`` reads a
# stretch's bars from the (run_id, symbol, ts, available_at, prices) index alone, in its order: no
# table page, no sort. That index lacks ``observed_at``, which says what version is the last, so
# only a stretch with a bar of several versions reads its bars again, from the table, in ``last``.
# The bounds are worked out in ``held``, once per stretch and not per bar.
#
# The bars its two fills fell in, ``start_bar`` and ``end_bar``, are looked up in ``filled``: the
# last to start by then, unless it had ended (``available_at``, as in ``_BAR_END``), which leaves
# none where a session was closed or a bar is not stored. The bars before the latter have ended,
# whatever their length, so ``whole_to`` is just before it.
# Where several runs held the position each stored only the bars of its own time, so the two go by
# the latest any has, and ``missing`` says a run lacks its part: it stored none though it has equity
# after its first point, which it writes before it reads a bar of its own.
TRADE_EXCURSIONS = f"""
    WITH asked AS MATERIALIZED (
      SELECT stretch, run_id, symbol, start_price, switched,
        to_timestamp(start_s) AS start_at, to_timestamp(end_s) AS end_at
      FROM unnest(%s::int[], %s::int[], %s::float8[], %s::float8[], %s::float8[], %s::bool[])
        AS t(stretch, series, start_s, end_s, start_price, switched)
      JOIN unnest(%s::text[], %s::text[]) WITH ORDINALITY
        AS s(run_id, symbol, series) USING (series)
    ), filled AS MATERIALIZED (
      SELECT a.*, COUNT(*) OVER own AS runs, MAX(starting.ts) OVER own AS start_bar,
        MAX(ending.ts) OVER own AS end_bar
      FROM asked a
      LEFT JOIN LATERAL (
        SELECT ts, available_at FROM run_bars
        WHERE run_id = a.run_id AND symbol = a.symbol AND ts <= a.start_at
        ORDER BY ts DESC, available_at DESC LIMIT 1
      ) starting ON starting.available_at > a.start_at
      LEFT JOIN LATERAL (
        SELECT ts, available_at FROM run_bars
        WHERE run_id = a.run_id AND symbol = a.symbol AND ts <= a.end_at AND NOT a.switched
        ORDER BY ts DESC, available_at DESC LIMIT 1
      ) ending ON ending.available_at > a.end_at
      WINDOW own AS (PARTITION BY stretch)
    ), held AS MATERIALIZED (
      SELECT stretch, runs, run_id, symbol, start_price, start_at,
        COALESCE(start_bar, start_at) AS since, until,
        COALESCE(end_bar - interval '1 microsecond', until) AS whole_to
      FROM filled
      CROSS JOIN LATERAL (
        SELECT end_at - CASE WHEN switched THEN interval '1 microsecond'
                             ELSE interval '0' END AS until
      ) bound
    )
    SELECT t.stretch, once.bars,
      once.bars = 0 AND t.runs > 1 AND EXISTS (
        SELECT 1 FROM equity_curve
        WHERE run_id = t.run_id AND ts BETWEEN t.since AND t.until
          AND ts > (SELECT MIN(ts) FROM equity_curve WHERE run_id = t.run_id)
      ) AS missing,
      CASE WHEN once.versions > once.bars THEN last.low ELSE once.low END AS low,
      CASE WHEN once.versions > once.bars THEN last.high ELSE once.high END AS high
    FROM held t
    CROSS JOIN LATERAL (
      SELECT {_HELD_PRICES}
      FROM (
        SELECT ts, open, high, low, close
        {_HELD_BARS}
        ORDER BY ts, available_at
      ) stored
    ) once
    LEFT JOIN LATERAL (
      SELECT {_HELD_PRICES}
      FROM (
        SELECT DISTINCT ON (ts) ts, open, high, low, close
        {_HELD_BARS} AND once.versions > once.bars
        ORDER BY ts, observed_at DESC NULLS LAST, available_at DESC
      ) stored
    ) last ON once.versions > once.bars
"""

RUN_SUBSCRIPTIONS = """
    SELECT run_id, timeframe, primary_subscriptions
    FROM backtest_runs
    WHERE run_id = ANY(%s)
"""

# Bar lengths of wall-clock time an excursion read may span, summed over its trades. A market
# with closures stores fewer bars than that; a 24/7 market at the bound takes several seconds to
# read, more when the server has to fetch the bars from disk.
MAX_EXCURSION_BARS = 6_000_000


def _stretches(trades: pd.DataFrame) -> list[Stretch]:
    """Every ``Stretch`` of ``pooled_trades`` rows once, each after the one before it.

    The exits of one position share those up to its last entry before them.
    """
    found: dict[Stretch, None] = {}
    for stretch in trades["stretch"].dropna():
        chain = []
        while stretch is not None and stretch not in found:
            chain.append(stretch)
            stretch = stretch.before
        found.update(dict.fromkeys(reversed(chain)))
    return list(found)


def excursion_params(trades: pd.DataFrame, runs: pd.DataFrame) -> tuple[tuple | None, int]:
    """``TRADE_EXCURSIONS``'s parameters for the stretches of ``pooled_trades`` rows.

    Parallel arrays, first one entry per stretch: its place in ``_stretches``, its series, its
    start and end in epoch seconds, the price of the fill it starts with and whether its end is a
    switch of contract. Then one entry per series, counted from one: a run and a symbol.
    Thousands of stretches share a few series and are sent to the server on every first read, so
    each names its own by number.

    A stretch held by several runs has an entry for each, as each stored the bars of its own time.
    ``runs`` is ``RUN_SUBSCRIPTIONS``. Also returns how many bar lengths the stretches last, to
    hold against ``MAX_EXCURSION_BARS``; the parameters are None with none to read.
    """
    steps = {
        run_id: bucket_seconds(timeframe)
        for run_id, timeframe in zip(runs["run_id"], runs["timeframe"], strict=True)
    }
    columns = ["symbol", "runs", "start", "end", "start_price", "contract"]
    rows = [[getattr(stretch, name) for name in columns] for stretch in _stretches(trades)]
    held = pd.DataFrame(rows, columns=columns).explode("runs")
    held = held[held["runs"].isin(steps)]
    if held.empty:
        return None, 0
    step = held["runs"].map(steps).astype(int)
    start = pd.to_datetime(held["start"], utc=True)
    end = pd.to_datetime(held["end"], utc=True)
    switch = pd.Series(
        [
            contract_end(contract, since, until) if isinstance(contract, str) else None
            for contract, since, until in zip(held["contract"], start, end, strict=True)
        ],
        index=held.index,
        dtype=start.dtype,
    )
    end = switch.fillna(end)
    lengths = (end - start).dt.total_seconds() / step + 2
    bars = int(lengths[~held.index.duplicated()].sum())
    names = pd.MultiIndex.from_arrays([held["runs"].astype(str), held["symbol"].astype(str)])
    series, distinct = names.factorize()
    return (
        [int(i) for i in held.index],
        (series + 1).tolist(),
        [at.timestamp() for at in start],
        [at.timestamp() for at in end],
        held["start_price"].tolist(),
        switch.notna().tolist(),
        distinct.get_level_values(0).tolist(),
        distinct.get_level_values(1).tolist(),
    ), bars


def with_excursions(trades: pd.DataFrame, rows: pd.DataFrame) -> pd.DataFrame:
    """``trades`` with ``mae`` and ``mfe``: the largest open loss and open profit of each, held.

    Open P&L is that of the quantity the trade closed, as much of it as was held at the time, at
    the average entry price of the time and before costs. Both are fractions of the trade's entry
    notional, what its net return is a fraction of. P&L that other exits of the position realized
    is in neither, as each is a trade of its own. For a trade of one entry they are the worst and
    best price's distance from it, as a fraction of it.

    An entry leaves a share ``kept`` of the position to what was held before, and an exit closes
    every part of it alike. So the largest loss up to an entry, per unit held, counts for ``kept``
    of itself after it. ``rows`` is ``TRADE_EXCURSIONS``'s; the fills count as well. A trade with a
    stretch without stored bars, or with those of a run ``missing``, has neither figure.
    """
    out = trades.assign(mae=np.nan, mfe=np.nan)
    lacking = rows.loc[rows["missing"].astype(bool), "stretch"]
    seen = rows[(rows["bars"] > 0) & ~rows["stretch"].isin(lacking)]
    seen = seen.astype({"low": float, "high": float})
    lowest, highest = (
        getattr(seen.groupby("stretch")[name], pick)().to_dict()
        for name, pick in (("low", "min"), ("high", "max"))
    )
    # The largest loss and profit up to a stretch's end, in price per unit held then.
    largest: dict[Stretch, tuple[float, float]] = {}
    for number, stretch in enumerate(_stretches(trades)):
        before = stretch.before
        if number not in lowest or (before is not None and before not in largest):
            continue
        fills = stretch.start_price, stretch.end_price
        low, high = np.fmin(min(fills), lowest[number]), np.fmax(max(fills), highest[number])
        loss, profit = stretch.average - low, high - stretch.average
        if stretch.side == "short":
            loss, profit = profit, loss
        if before is not None:
            earlier = largest[before]
            loss = max(loss, stretch.kept * earlier[0])
            profit = max(profit, stretch.kept * earlier[1])
        largest[stretch] = loss, profit
    measured = {
        index: tuple(moved / stretch.average for moved in largest[stretch])
        for index, stretch in trades["stretch"].dropna().items()
        if stretch in largest and stretch.average > 0
    }
    if measured:
        out.loc[list(measured), ["mae", "mfe"]] = list(measured.values())
    return out


def excursion_stats(trades: pd.DataFrame) -> dict[str, float]:
    """Average and worst MAE, average MFE and the edge ratio of ``with_excursions`` rows.

    The edge ratio is average MFE over average MAE; ``excursion_trades`` counts the trades
    they rest on, those with both.
    """
    measured = trades.dropna(subset=["mae", "mfe"]) if "mae" in trades else trades.iloc[:0]
    mae, mfe = (
        measured.get("mae", pd.Series(dtype=float)),
        measured.get("mfe", pd.Series(dtype=float)),
    )
    avg_mae = float(mae.mean()) if len(mae) else np.nan
    return {
        "avg_mae": avg_mae,
        "worst_mae": float(mae.max()) if len(mae) else np.nan,
        "avg_mfe": float(mfe.mean()) if len(mfe) else np.nan,
        "edge_ratio": float(mfe.mean()) / avg_mae if avg_mae > 0 else np.nan,
        "excursion_trades": len(measured),
    }


# The latest equity snapshot of each recent run's accounts, its first equity
# point, and the positions open at that snapshot. Every account takes its own latest row, so one that
# stopped writing still shows, with its older timestamp. The accounts of a run
# are found by stepping through the (run_id, account_id, ts) index one account
# at a time, and each first and latest row comes from the same index, so nothing scans
# equity_curve. The first is asked for as the first of this account and those after it: with
# the account fixed, the planner may walk the time index over every other run's older points
# instead. A snapshot has the fills up to the end of its bar (``_BAR_END``), and a broker's
# are stamped inside it. Here and in OPEN_POSITIONS, event order on one timestamp is
# (length, text) of event_id, whose numeric suffix makes "-10" follow "-9", and a symbol's position
# is that of the run's own last fill in it, else of the run it continues (``_LINEAGE``). The last
# fills of the runs that others continue are read once, not again for each of those others.
ACCOUNT_OVERVIEW = f"""
    WITH RECURSIVE recent_runs AS (
      SELECT run_id, strategy_name, mode, symbols, timeframe, poll_seconds, last_heartbeat_at,
             run_at, started_at, stopped_at, strategy_version, code_revision
      FROM backtest_runs
      ORDER BY run_at DESC, run_id
      LIMIT %s
    ),
    run_accounts AS (
      SELECT r.run_id,
        (SELECT MIN(account_id) FROM equity_curve WHERE run_id = r.run_id) AS account_id
      FROM recent_runs r
      UNION ALL
      SELECT a.run_id,
        (SELECT MIN(account_id) FROM equity_curve
         WHERE run_id = a.run_id AND account_id > a.account_id)
      FROM run_accounts a
      WHERE a.account_id IS NOT NULL
    ),
    latest_equity AS (
      SELECT ec.run_id, ec.account_id, ec.currency, ec.ts, ec.equity,
        ec.gross_exposure, ec.net_exposure, ec.concentration, fe.equity AS first_equity,
        {_BAR_END.format(run="r", ts="ec.ts")} AS bar_end
      FROM run_accounts a
      JOIN recent_runs r USING (run_id)
      JOIN LATERAL (
        SELECT * FROM equity_curve
        WHERE run_id = a.run_id AND account_id = a.account_id
        ORDER BY ts DESC
        LIMIT 1
      ) ec ON true
      JOIN LATERAL (
        SELECT equity FROM equity_curve
        WHERE run_id = a.run_id AND account_id >= a.account_id
        ORDER BY account_id, ts
        LIMIT 1
      ) fe ON true
    ),
    steps AS (
      SELECT run_id, run_id AS held_by, 0 AS back FROM recent_runs
      UNION ALL
      SELECT s.run_id, earlier.run_id, s.back + 1
      FROM steps s
      CROSS JOIN LATERAL ({_CONTINUED.format(run="s.held_by")}
      ) earlier
      WHERE s.back < {DEPLOYMENT_RUNS}
    ),
    lineage AS (
      SELECT run_id, held_by, MIN(back) AS back FROM steps GROUP BY run_id, held_by
    ),
    continued_fills AS MATERIALIZED (
      SELECT c.held_by, p.*
      FROM (SELECT DISTINCT held_by FROM lineage WHERE back > 0) c
      CROSS JOIN LATERAL (
        SELECT DISTINCT ON (account_id, symbol) account_id, symbol, remaining_quantity
        FROM position_events
        WHERE run_id = c.held_by
        ORDER BY account_id, symbol, ts DESC, length(event_id) DESC, event_id DESC
      ) p
    ),
    position_counts AS (
      SELECT run_id, account_id,
        COUNT(*) FILTER (WHERE remaining_quantity > 0) AS open_positions
      FROM (
        SELECT DISTINCT ON (run_id, account_id, symbol) *
        FROM (
          SELECT le.run_id, le.account_id, p.symbol, p.remaining_quantity, 0 AS back
          FROM latest_equity le
          LEFT JOIN LATERAL (
            SELECT DISTINCT ON (pe.symbol) pe.symbol, pe.remaining_quantity
            FROM position_events pe
            WHERE pe.run_id = le.run_id
              AND pe.account_id = le.account_id
              AND pe.ts < le.bar_end
            ORDER BY pe.symbol, pe.ts DESC, length(pe.event_id) DESC, pe.event_id DESC
          ) p ON true
          UNION ALL
          SELECT l.run_id, c.account_id, c.symbol, c.remaining_quantity, l.back
          FROM lineage l
          JOIN continued_fills c USING (held_by)
          WHERE l.back > 0
        ) fills
        ORDER BY run_id, account_id, symbol, back
      ) latest
      GROUP BY run_id, account_id
    )
    SELECT r.strategy_name, r.mode, r.timeframe, r.run_id, le.account_id, le.currency,
           le.ts AS last_equity_at, le.equity, le.first_equity, le.gross_exposure,
           le.net_exposure, le.concentration, pc.open_positions, r.poll_seconds, r.last_heartbeat_at,
           r.run_at, r.started_at, r.stopped_at, r.strategy_version, r.code_revision,
           rs.halted, rs.last_decision_bar, sp.bankrupt, now() AS read_at
    FROM recent_runs r
    LEFT JOIN latest_equity le ON le.run_id = r.run_id
    LEFT JOIN position_counts pc ON pc.run_id = le.run_id AND pc.account_id = le.account_id
    LEFT JOIN LATERAL (
      SELECT bool_or((state->>'halted')::boolean) AS halted,
             MAX((state->>'last_cycle_ts')::timestamptz) AS last_decision_bar
      FROM execution_runtime_state
      WHERE run_id = r.run_id
    ) rs ON true
    LEFT JOIN LATERAL (
      SELECT COALESCE(bool_or(bankrupt), false) AS bankrupt
      FROM strategy_performance
      WHERE run_id = r.run_id
    ) sp ON true
    ORDER BY le.ts DESC NULLS LAST, r.strategy_name, r.run_id
"""

# The worst drawdown of each recent backtest's accounts, from its stored summary (over every
# equity point). Sim and live runs' come from ``EQUITY_DRAWDOWNS``: their summary is
# stored after a close only, so it misses what an open position lost since.
RECENT_DRAWDOWNS = """
    WITH recent_runs AS (
      SELECT run_id, mode
      FROM backtest_runs
      ORDER BY run_at DESC, run_id
      LIMIT %s
    )
    SELECT sp.run_id, sp.account_id, sp.max_drawdown
    FROM recent_runs r
    JOIN strategy_performance sp ON sp.run_id = r.run_id
    WHERE r.mode = 'backtest'
"""

# The newest stored bar of each symbol of the recent sim and live runs, with the calendar
# that says when the next one is due. Like LATEST_MARKS, whose symbols they share, it
# steps through each run's symbols on the (run_id, symbol, ts) index, finds the newest bar's
# time there, and only then picks its newest version: that order is not the index's, so
# sorting by both at once would sort every bar of the run. A run that continues another stores no
# bar before the first it decides on, which can be days later, and later still for a symbol whose
# market is closed: until then a symbol's newest bar is that of the run it continues (``_BARS_OF``).
RECENT_MARKS = f"""
    WITH RECURSIVE recent AS (
      SELECT run_id, mode
      FROM backtest_runs
      ORDER BY run_at DESC, run_id
      LIMIT %s
    ),
    bars_of AS (
      SELECT run_id AS shown, run_id FROM recent WHERE mode <> 'backtest'
      {_BARS_OF}
    ),
    run_symbols AS (
      SELECT r.shown, r.run_id,
        (SELECT MIN(symbol) FROM run_bars WHERE run_id = r.run_id) AS symbol
      FROM bars_of r
      UNION ALL
      SELECT s.shown, s.run_id,
        (SELECT MIN(symbol) FROM run_bars WHERE run_id = s.run_id AND symbol > s.symbol)
      FROM run_symbols s
      WHERE s.symbol IS NOT NULL
    )
    SELECT DISTINCT ON (s.shown, s.symbol)
           s.shown AS run_id, s.symbol, b.ts, b.calendar_id, b.session_mode
    FROM run_symbols s
    JOIN LATERAL (
      SELECT ts, calendar_id, session_mode
      FROM run_bars
      WHERE run_id = s.run_id AND symbol = s.symbol AND ts = (
        SELECT ts FROM run_bars
        WHERE run_id = s.run_id AND symbol = s.symbol
        ORDER BY ts DESC
        LIMIT 1
      )
      ORDER BY observed_at DESC NULLS LAST, available_at DESC
      LIMIT 1
    ) b ON true
    WHERE s.symbol IS NOT NULL
    ORDER BY s.shown, s.symbol, b.ts DESC
"""

_RECENT_WINDOW = """
      FROM backtest_runs
      ORDER BY run_at DESC, run_id
      LIMIT %s"""
# The newest run of each strategy in each mode, however old: the run directory's Latest
# view. The limit stays as a cap on how many such runs a page draws.
_LATEST_WINDOW = """
      FROM (
        SELECT DISTINCT ON (strategy_name, mode) *
        FROM backtest_runs
        ORDER BY strategy_name, mode, run_at DESC, run_id
      ) latest_runs
      ORDER BY run_at DESC, run_id
      LIMIT %s"""


# The same among the runs with signals, as a signal card shows: ``newest_runs`` of SIGNAL_RUNS.
_SIGNAL_WINDOW = _LATEST_WINDOW.replace(
    "FROM backtest_runs\n",
    """FROM backtest_runs br
        WHERE EXISTS (SELECT 1 FROM signal_events s WHERE s.run_id = br.run_id)
""",
)


def _over(window: str, sql: str) -> str:
    """``sql`` over the runs of ``window`` instead of the recent runs."""
    if sql.count(_RECENT_WINDOW) != 1:
        raise ValueError("query has no single recent-run window to replace")
    return sql.replace(_RECENT_WINDOW, window)


ACCOUNT_OVERVIEW_LATEST = _over(_LATEST_WINDOW, ACCOUNT_OVERVIEW)
RECENT_DRAWDOWNS_LATEST = _over(_LATEST_WINDOW, RECENT_DRAWDOWNS)
RECENT_MARKS_LATEST = _over(_LATEST_WINDOW, RECENT_MARKS)
ACCOUNT_OVERVIEW_SIGNALS = _over(_SIGNAL_WINDOW, ACCOUNT_OVERVIEW)
RECENT_MARKS_SIGNALS = _over(_SIGNAL_WINDOW, RECENT_MARKS)


# The accounts a run wrote equity for, with their currency. As in ACCOUNT_OVERVIEW, the
# accounts are found by stepping through the (run_id, account_id, ts) index one account at
# a time, so the read does not grow with the run's equity points.
RUN_ACCOUNTS = """
    WITH RECURSIVE run_accounts AS (
      SELECT r.run_id,
        (SELECT MIN(account_id) FROM equity_curve WHERE run_id = r.run_id) AS account_id
      FROM (SELECT %s::text AS run_id) r
      UNION ALL
      SELECT a.run_id,
        (SELECT MIN(account_id) FROM equity_curve
         WHERE run_id = a.run_id AND account_id > a.account_id)
      FROM run_accounts a
      WHERE a.account_id IS NOT NULL
    )
    SELECT a.account_id, c.currency
    FROM run_accounts a
    JOIN LATERAL (
      SELECT currency FROM equity_curve
      WHERE run_id = a.run_id AND account_id = a.account_id
      LIMIT 1
    ) c ON true
    ORDER BY a.account_id
"""

PERFORMANCE = """
    SELECT currency, net_pnl, total_return, max_drawdown, period_sharpe, period_sortino,
           win_rate, profit_factor, trades, bankrupt
    FROM strategy_performance
    WHERE run_id = %s AND account_id = %s
"""

FIRST_EQUITY = """
    SELECT ts, equity
    FROM equity_curve
    WHERE run_id = %s AND account_id = %s
    ORDER BY ts
    LIMIT 1
"""

LATEST_EQUITY = f"""
    SELECT e.ts, e.equity, {_BAR_END.format(run="r", ts="e.ts")} AS bar_end
    FROM (
      SELECT run_id, ts, equity
      FROM equity_curve
      WHERE run_id = %s AND account_id = %s
      ORDER BY ts DESC
      LIMIT 1
    ) e
    JOIN backtest_runs r USING (run_id)
"""

_OPEN_POSITIONS = (
    _LINEAGE
    + """
    SELECT *
    FROM (
      SELECT DISTINCT ON (symbol)
        symbol, side, remaining_quantity, entry_price, entry_at, price, fill_quantity,
        notional, initial_margin, leverage
      FROM lineage JOIN position_events USING (run_id)
      WHERE account_id = %s{before}
      ORDER BY symbol, back, ts DESC, length(event_id) DESC, event_id DESC
    ) latest
    WHERE remaining_quantity > 0
"""
)
OPEN_POSITIONS = _OPEN_POSITIONS.format(before="")
# The same at an equity point, whose ``bar_end`` the run's own fills are read up to. Those of the
# runs it continues are all in its equity from the start.
OPEN_POSITIONS_BEFORE = _OPEN_POSITIONS.format(before=" AND (back > 0 OR ts < %s)")

_EVENT_FIELDS = """
           ts, symbol, event_type, side, fill_quantity, price, notional, cash_flow,
           realized_pnl, net_return, entry_price, entry_at,
           remaining_quantity, commission, slippage, tax, entry_commission, entry_slippage,
           entry_tax, group_id, periods_held, reason
"""
_FINANCING_FIELDS = """
           ts, symbol, kind, side, quantity, mark_price, multiplier, rate, cash_flow,
           group_id, entry_at
"""

POSITION_EVENTS = f"""
    SELECT {_EVENT_FIELDS}
    FROM position_events
    WHERE run_id = %s AND account_id = %s
    ORDER BY ts DESC, length(event_id) DESC, event_id DESC
    LIMIT %s
"""

# One page of an account's fills in one symbol, newest first, as the Position events table
# reads them; POSITION_EVENT_COUNT counts them all. The page offset grows with the page
# number, so a deep page reads the rows before it on the (run_id, ts) index.
POSITION_EVENT_PAGE = f"""
    SELECT {_EVENT_FIELDS}
    FROM position_events
    WHERE run_id = %s AND account_id = %s AND symbol = %s
    ORDER BY ts DESC, length(event_id) DESC, event_id DESC
    LIMIT %s OFFSET %s
"""

POSITION_EVENT_COUNT = """
    SELECT count(*) AS events
    FROM position_events
    WHERE run_id = %s AND account_id = %s AND symbol = %s
"""

EVENT_PAGE_SIZES = (50, 100, 500)

FINANCING_CASH_FLOWS = f"""
    SELECT {_FINANCING_FIELDS}
    FROM financing_cash_flows
    WHERE run_id = %s AND account_id = %s
    ORDER BY ts DESC, symbol DESC, kind DESC
    LIMIT %s
"""

# Limit by the runs pooled, plus one row past TRADE_ROWS to tell a cut from a
# fit. Never use a cut result: it can split a trade or its financing.
TRADE_EVENTS = f"""
    SELECT run_id, contract, {_EVENT_FIELDS}
    FROM position_events
    WHERE run_id = ANY(%s) AND account_id = %s
    ORDER BY run_id, ts, length(event_id), event_id
    LIMIT %s
"""

TRADE_FINANCING = f"""
    SELECT run_id, {_FINANCING_FIELDS}
    FROM financing_cash_flows
    WHERE run_id = ANY(%s) AND account_id = %s
    ORDER BY run_id, ts, symbol, kind
    LIMIT %s
"""

# The fills and the financing, in the runs that a run continues, of the positions it took over
# from them: what its exits of those need besides its own rows (``trade_list``).
_CARRIED = (
    _LINEAGE
    + """,
    taken_over AS (
      SELECT symbol, entry_at
      FROM (
        SELECT DISTINCT ON (symbol) symbol, entry_at, remaining_quantity
        FROM lineage JOIN position_events USING (run_id)
        WHERE back > 0 AND account_id = %s
        ORDER BY symbol, back, ts DESC, length(event_id) DESC, event_id DESC
      ) latest
      WHERE remaining_quantity > 0
    )
"""
)
CARRIED_EVENTS = f"""{_CARRIED}
    SELECT {_EVENT_FIELDS}
    FROM lineage JOIN position_events USING (run_id) JOIN taken_over USING (symbol, entry_at)
    WHERE back > 0 AND account_id = %s
    ORDER BY back DESC, ts, length(event_id), event_id
"""
CARRIED_FINANCING = f"""{_CARRIED}
    SELECT {_FINANCING_FIELDS}
    FROM lineage JOIN financing_cash_flows USING (run_id) JOIN taken_over USING (symbol, entry_at)
    WHERE back > 0 AND account_id = %s
    ORDER BY back DESC, ts, symbol, kind
"""

# run_bars keeps every version of a bar it received; a run used the last one.
# Bars a backtest stored have no observed_at and fall back to available_at. The
# calendar and session mode say when the symbol's next bar is due.
LATEST_MARKS = f"""
    WITH RECURSIVE bars_of AS (
      SELECT r.run_id AS shown, r.run_id FROM (SELECT %s::text AS run_id) r
      {_BARS_OF}
    ),
    run_symbols AS (
      SELECT (SELECT MIN(symbol) FROM run_bars WHERE run_id = r.run_id) AS symbol, r.run_id
      FROM bars_of r
      UNION ALL
      SELECT (SELECT MIN(symbol) FROM run_bars WHERE run_id = s.run_id AND symbol > s.symbol),
             s.run_id
      FROM run_symbols s
      WHERE s.symbol IS NOT NULL
    )
    SELECT DISTINCT ON (s.symbol) s.symbol, b.ts, b.close, b.calendar_id, b.session_mode
    FROM run_symbols s
    JOIN LATERAL (
      SELECT ts, close, calendar_id, session_mode
      FROM run_bars
      WHERE run_id = s.run_id AND symbol = s.symbol AND ts = (
        SELECT ts FROM run_bars
        WHERE run_id = s.run_id AND symbol = s.symbol
        ORDER BY ts DESC
        LIMIT 1
      )
      ORDER BY observed_at DESC NULLS LAST, available_at DESC
      LIMIT 1
    ) b ON true
    WHERE s.symbol IS NOT NULL
    ORDER BY s.symbol, b.ts DESC
"""

# The last equity point of each bucket from the second to the third parameter, a bucket
# starting every fourth (in seconds), and the first point from the first: one seek on the
# (run_id, account_id, ts) index per bucket, however many points the run stored. A drawdown
# drawn from these points is at bucket closes; the stored summary's covers every point.
EQUITY_BUCKETS = """
    SELECT ts, equity, gross_exposure, net_exposure, concentration
    FROM (
      SELECT ts, equity, gross_exposure, net_exposure, concentration
      FROM equity_curve
      WHERE run_id = %s AND account_id = %s AND ts >= %s
      ORDER BY ts
      LIMIT 1
    ) first_point
    UNION
    SELECT b.ts, b.equity, b.gross_exposure, b.net_exposure, b.concentration
    FROM generate_series(%s::timestamptz, %s::timestamptz, make_interval(secs => %s))
      AS k(start_ts)
    JOIN LATERAL (
      SELECT ts, equity, gross_exposure, net_exposure, concentration
      FROM equity_curve e
      WHERE e.run_id = %s AND e.account_id = %s
        AND e.ts >= k.start_ts AND e.ts < k.start_ts + make_interval(secs => %s)
      ORDER BY e.ts DESC
      LIMIT 1
    ) b ON true
    ORDER BY ts
"""


def equity_bucket_params(
    run_id: str, account_id: str, first: pd.Timestamp, last: pd.Timestamp, resolution: str
) -> tuple:
    """``EQUITY_BUCKETS``'s parameters for the buckets holding ``first`` through ``last``."""
    step = bucket_seconds(resolution)
    start, end = bucket_start(first, resolution), bucket_start(last, resolution)
    return (run_id, account_id, start, start, end, step, run_id, account_id, step)


def bucket_seconds(resolution: str) -> int:
    """A bucket's length in seconds, as the bucket queries take it.

    A day or a week passed as an interval would be a calendar unit, which PostgreSQL steps
    in the session's time zone, so a bucket would move by the zone's offset and a daylight
    saving change; seconds keep every bucket a fixed length from ``BUCKET_ORIGIN``.
    """
    return int(interval_to_timedelta(resolution).total_seconds())


# One symbol's bars aggregated into display buckets: the first open, highest high, lowest low
# and last close of the bars each holds, each bar at its last stored version.
# The window comes from ``price_window``, which bounds the bars read.
RUN_BARS_BUCKETS = """
    SELECT time_bucket(make_interval(secs => %s), ts, %s::timestamptz) AS ts,
           first(open, ts) AS open, max(high) AS high, min(low) AS low, last(close, ts) AS close
    FROM (
      SELECT DISTINCT ON (ts) ts, open, high, low, close
      FROM run_bars
      WHERE run_id = %s AND symbol = %s AND ts BETWEEN %s AND %s
      ORDER BY ts, observed_at DESC NULLS LAST, available_at DESC
    ) bars
    GROUP BY 1
    ORDER BY 1
"""


def bucket_start(ts: object, resolution: str) -> pd.Timestamp:
    """The start of the ``resolution`` bucket holding ``ts``, as ``time_bucket`` places it."""
    step = interval_to_timedelta(resolution)
    stamp = pd.Timestamp(ts)
    stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
    return BUCKET_ORIGIN + ((stamp - BUCKET_ORIGIN) // step) * step


def bucket_count(first: object, last: object, resolution: str) -> int:
    """How many ``resolution`` buckets run from the one holding ``first`` to ``last``'s."""
    step = interval_to_timedelta(resolution)
    return int((bucket_start(last, resolution) - bucket_start(first, resolution)) // step) + 1


def resolution_options(timeframe: str) -> list[str]:
    """The resolutions a run's chart can show: its own timeframe, then each coarser one.

    A coarser one must hold a whole number of the run's bars, so no bar is split.
    """
    step = interval_to_timedelta(timeframe)
    coarser = [interval_to_timedelta(r) for r in RESOLUTIONS]
    return [
        timeframe,
        *(
            r
            for r, size in zip(RESOLUTIONS, coarser, strict=True)
            if size > step and size % step == pd.Timedelta(0)
        ),
    ]


def span_resolution(timeframe: str, first: object, last: object) -> str:
    """The finest resolution that draws ``first`` through ``last`` in ``MAX_POINTS`` buckets."""
    options = resolution_options(timeframe)
    return next((r for r in options if bucket_count(first, last, r) <= MAX_POINTS), options[-1])


def trade_resolution(timeframe: str, entries: pd.Series) -> str | None:
    """The coarsest resolution leaving ``BARS_BETWEEN_TRADES`` bars between typical entries.

    Typical is the median time between consecutive entries; a strategy that trades once a day
    on minute bars is drawn on hourly ones. None with fewer than two entries.
    """
    times = pd.to_datetime(entries.dropna(), utc=True).drop_duplicates().sort_values()
    if len(times) < 2:
        return None
    gap = times.diff().median()
    options = resolution_options(timeframe)
    fitting = [r for r in options if interval_to_timedelta(r) * BARS_BETWEEN_TRADES <= gap]
    return fitting[-1] if fitting else options[0]


def equity_window(
    first: pd.Timestamp, last: pd.Timestamp, resolution: str
) -> tuple[pd.Timestamp, pd.Timestamp]:
    """The span an equity chart reads: all of it, or the newest ``MAX_POINTS`` buckets."""
    if bucket_count(first, last, resolution) <= MAX_POINTS:
        return first, last
    return bucket_start(last, resolution) - (MAX_POINTS - 1) * interval_to_timedelta(
        resolution
    ), last


# A zoomed chart reads the span in view and as much again either side, so a reader can pan
# before the next read: VIEW_SHARE times the view, at a resolution that fits MAX_POINTS.
VIEW_SHARE = 3


def _bucket_limit(timeframe: str, resolution: str, source_bars: bool) -> int:
    """The most ``resolution`` buckets a chart reads; see ``view_window``."""
    if not source_bars:
        return MAX_POINTS
    bars = MAX_SOURCE_BARS * interval_to_timedelta(timeframe) // interval_to_timedelta(resolution)
    return min(MAX_POINTS, max(1, bars))


def finer_below(timeframe: str, resolution: str, *, source_bars: bool = False) -> int | None:
    """The view length, in seconds, under which ``view_window`` reads finer bars than
    ``resolution``: its padded span then fits the next finer resolution. None at the finest."""
    options = resolution_options(timeframe)
    at = options.index(resolution) if resolution in options else 0
    if at == 0:
        return None
    finer = options[at - 1]
    buckets = _bucket_limit(timeframe, finer, source_bars) // VIEW_SHARE - 1
    return bucket_seconds(finer) * max(buckets, 1)


def view_window(
    timeframe: str,
    view: tuple[pd.Timestamp, pd.Timestamp],
    resolution: str | None = None,
    bounds: tuple[pd.Timestamp | None, pd.Timestamp | None] = (None, None),
    *,
    source_bars: bool = False,
) -> tuple[str, pd.Timestamp, pd.Timestamp]:
    """The resolution and the span a chart reads for the span ``view`` in it, as a datafeed would.

    The span is ``view`` with its length added either side, within ``bounds`` (the series'
    first and last time, where known). ``resolution`` is the reader's choice of bars, else the
    finest of ``resolution_options`` that draws the span in ``MAX_POINTS`` buckets, and with
    ``source_bars`` from at most ``MAX_SOURCE_BARS`` of the run's own bars, which a price bucket
    aggregates. A span with more keeps that many buckets around the view's middle. It runs from
    the start of one bucket to the last instant of another, as ``price_window``'s does.
    """
    start, end = sorted(pd.Timestamp(t) for t in view)
    options = resolution_options(timeframe)

    def limit(option: str) -> int:
        return _bucket_limit(timeframe, option, source_bars)

    def padded(option: str) -> tuple[pd.Timestamp, pd.Timestamp]:
        length = max(end - start, interval_to_timedelta(option))
        first, last = start - length, end + length
        if bounds[0] is not None:
            first = max(first, pd.Timestamp(bounds[0]))
        if bounds[1] is not None:
            last = min(last, pd.Timestamp(bounds[1]))
        return first, max(first, last)

    if resolution is None:
        resolution = next(
            (r for r in options if bucket_count(*padded(r), r) <= limit(r)), options[-1]
        )
    step = interval_to_timedelta(resolution)
    first, last = (bucket_start(t, resolution) for t in padded(resolution))
    most = limit(resolution)
    if (last - first) // step + 1 > most:
        first = bucket_start(start + (end - start) / 2, resolution) - (most // 2) * step
        last = first + (most - 1) * step
    return resolution, first, last + step - pd.Timedelta(microseconds=1)


# The time of a symbol's first stored bar, where a zoomed price chart stops reading back.
FIRST_BAR = """
    SELECT ts
    FROM run_bars
    WHERE run_id = %s AND symbol = %s
    ORDER BY ts
    LIMIT 1
"""

RUN_BARS_BETWEEN = """
    SELECT DISTINCT ON (ts) ts, open, high, low, close
    FROM run_bars
    WHERE run_id = %s AND symbol = %s AND ts BETWEEN %s AND %s
    ORDER BY ts DESC, observed_at DESC NULLS LAST, available_at DESC
    LIMIT %s
"""

# What the Signal page needs to know of a run before it reads any bar, one row per symbol and type
# of signal, all NULL or zero where the run has nothing to say.
#
# ``positive`` and ``negative`` count the values stored, which are the side of the position each
# opens or closes. ``rolled``: librae rolls the symbol's series, as its fills then name their
# contract. ``median_held`` is how many bars the run's closed trades were held, ``long`` and
# ``short`` which sides it traded. ``bars`` counts what it stored, every version of a
# bar, up to a limit.
#
# ``since`` is the first bar the run decided on. An engine values the account on every bar it
# decides and on none it only warms up on, whatever its mode, so the first equity point is that
# bar. Its start time cannot tell: a source that lags at the start leaves the first decision on
# an older bar. NULL for signals saved without an account, worked out over all of their bars.
#
# ``signal_symbols_params`` binds it, giving the run to every part: joined to one another they
# would be planned without knowing which run it is, and read the bars of others.
SIGNAL_SYMBOLS = """
    WITH counted AS (
      SELECT signal_type, symbol, COUNT(*) FILTER (WHERE signal_value > 0) AS positive,
             COUNT(*) FILTER (WHERE signal_value < 0) AS negative
      FROM signal_events
      WHERE run_id = %s
      GROUP BY signal_type, symbol
    )
    SELECT c.signal_type, c.symbol, c.positive, c.negative, of_symbol.*,
           (SELECT MIN(ts) FROM equity_curve WHERE run_id = %s) AS since
    FROM (SELECT DISTINCT symbol FROM counted) s
    CROSS JOIN LATERAL (
      SELECT traded.*, oldest.ts AS first_bar, newest.ts AS last_bar, newest.calendar_id,
             newest.session_mode, stored.bars
      FROM (
        SELECT COALESCE(bool_or(contract IS NOT NULL), false) AS rolled,
               percentile_cont(0.5) WITHIN GROUP (ORDER BY periods_held)
                 FILTER (WHERE event_type = 'close') AS median_held,
               COALESCE(bool_or(side = 'long'), false) AS long,
               COALESCE(bool_or(side = 'short'), false) AS short
        FROM position_events
        WHERE run_id = %s AND symbol = s.symbol
      ) traded
      CROSS JOIN (
        SELECT COUNT(*) AS bars
        FROM (SELECT FROM run_bars WHERE run_id = %s AND symbol = s.symbol LIMIT %s) counted
      ) stored
      LEFT JOIN LATERAL (
        SELECT ts FROM run_bars WHERE run_id = %s AND symbol = s.symbol ORDER BY ts LIMIT 1
      ) oldest ON true
      LEFT JOIN LATERAL (
        SELECT ts, calendar_id, session_mode
        FROM run_bars
        WHERE run_id = %s AND symbol = s.symbol
        ORDER BY ts DESC
        LIMIT 1
      ) newest ON true
    ) of_symbol
    JOIN counted c ON c.symbol = s.symbol
    ORDER BY c.signal_type, c.symbol
"""

# The most bars of one symbol that the Signal page reads whole and measures in memory: a few
# megabytes, and every window at once. A longer run stays in the database, which measures its
# windows one by one, so there the number of signals and of bars after each set how long it takes.
MOST_BARS = 100_000
# About how many bars the windows that SIGNAL_WINDOWS reads in one statement hold together: a
# second or two of a small server's work, far from the statement timeout on a busy one too.
WINDOW_BARS = 500_000

# Every bar a run stored of one symbol, at its last stored version. For at most MOST_BARS.
RUN_BARS = """
    SELECT DISTINCT ON (ts) ts, open, high, low, close
    FROM run_bars
    WHERE run_id = %s AND symbol = %s
    ORDER BY ts, observed_at DESC NULLS LAST, available_at DESC
"""


def signal_symbols_params(run_id: str) -> tuple:
    """``SIGNAL_SYMBOLS``'s parameters: bars are counted to just past what the page holds."""
    return (run_id, run_id, run_id, run_id, MOST_BARS + 1, run_id, run_id)


# A run's signals of one symbol and type.
RUN_SIGNALS = """
    SELECT ts, signal_value
    FROM signal_events
    WHERE run_id = %s AND symbol = %s AND signal_type = %s
    ORDER BY ts
"""

# The bars of a long run that its signals were known on, as ``signal_bars`` finds them among bars
# in memory: the last one to start by the signal's time, from the run's first decision on.
SIGNAL_BARS = """
    SELECT DISTINCT known.ts
    FROM signal_events s
    CROSS JOIN LATERAL (
      SELECT b.ts
      FROM run_bars b
      WHERE b.run_id = s.run_id AND b.symbol = s.symbol AND b.ts <= s.ts
      ORDER BY b.ts DESC
      LIMIT 1
    ) known
    WHERE s.run_id = %s AND s.symbol = %s AND s.signal_type = %s
      AND (%s = 0 OR sign(s.signal_value) = %s)
      AND known.ts >= COALESCE(%s::timestamptz, '-infinity')
    ORDER BY known.ts
"""

# The prices of a long run after each of the bars given by their times, one row per bar stored;
# ``signal_window_params`` binds it and ``read_windows`` works out what price did.
#
# A window starts at the bar after (``starts``, at its open, ``start_price``). ``steps`` count its
# bars from that one, which is step 1, and are those its prices are given at: the steps asked for
# that the run reaches, and its last bar where it ends before the window does. Each has the
# ``prices`` once that bar ended, which is the open of the next one, the highest and the lowest price
# from the start to there (``highs`` and ``lows``), and when that is (``ends``, in epoch seconds).
# The last bar stored has no next one: its close and one bar later stand in, and the window is not
# ``whole``, which only its last step can tell.
#
# Every window reads its own bars through the index, so memory does not grow with the run. Do not
# collect a run's bars into an array instead: the planner can copy it for every window.
SIGNAL_WINDOWS = """
    SELECT given.ts, ahead.*
    FROM unnest(%s::timestamptz[]) AS given(ts)
    CROSS JOIN LATERAL (
      SELECT FROM run_bars WHERE run_id = %s AND symbol = %s AND ts = given.ts LIMIT 1
    ) stored
    CROSS JOIN LATERAL (
      SELECT MIN(starts) AS starts, MAX(start_price) AS start_price,
             bool_and(whole) AS whole,
             array_agg(step ORDER BY step) AS steps, array_agg(price ORDER BY step) AS prices,
             array_agg(GREATEST(high, price) ORDER BY step) AS highs,
             array_agg(LEAST(low, price) ORDER BY step) AS lows,
             array_agg(ends ORDER BY step) AS ends
      FROM (
        -- One row for the bars up to each step from the step before.
        SELECT MAX(n) AS step, MIN(ts) AS starts, MAX(open) FILTER (WHERE n = 1) AS start_price,
               LEAD(MIN(ts)) OVER w IS NOT NULL AS whole,
               COALESCE(LEAD(first(open, n)) OVER w, last(close, n)) AS price,
               MAX(MAX(high)) OVER w AS high, MIN(MIN(low)) OVER w AS low,
               EXTRACT(EPOCH FROM LEAD(MIN(ts), 1, MAX(ts) + %s) OVER w)::bigint AS ends
        FROM (
          SELECT numbered.*, width_bucket(n - 1, %s) AS part
          FROM (
            SELECT row_number() OVER (ORDER BY ts) AS n, newest.*
            FROM (
              -- The window ends at the open of one bar past it.
              SELECT DISTINCT ON (ts) ts, open, high, low, close
              FROM run_bars
              WHERE run_id = %s AND symbol = %s AND ts > given.ts
              ORDER BY ts, observed_at DESC NULLS LAST, available_at DESC
              LIMIT %s
            ) newest
          ) numbered
        ) parted
        GROUP BY part
        WINDOW w AS (ORDER BY part)
      ) path
      WHERE step <= %s
    ) ahead
    ORDER BY given.ts
"""

# What price did after the average bar of a long run, at each of some lengths: every so many-th
# bar counts, with a signal or without, measured as SIGNAL_WINDOWS measures a signal. The longest
# windows are apart by how many of the signals' bars are ``before`` the bar at whose open they end,
# so that their sums up to one tell the average of those that had ended by then.
# ``average_bar_params`` binds it. One pass numbers the bars and keeps the few at whose open a window
# starts or ends, as working every bar's out takes several times as long.
AVERAGE_BAR = """
    WITH kept AS MATERIALIZED (
      SELECT n, known, ts, open
      FROM (
        SELECT row_number() OVER w AS n, LAG(ts) OVER w AS known, ts, open
        FROM (
          SELECT DISTINCT ON (ts) ts, open
          FROM run_bars
          WHERE run_id = %s AND symbol = %s AND ts >= COALESCE(%s::timestamptz, '-infinity')
          ORDER BY ts, observed_at DESC NULLS LAST, available_at DESC
        ) newest
        WINDOW w AS (ORDER BY ts)
      ) numbered
      WHERE n %% %s = ANY(%s)
    )
    SELECT CASE WHEN length = %s THEN width_bucket(last.known, %s::timestamptz[]) END AS before,
           length,
           AVG(last.open / start.open - 1) AS change,
           STDDEV_SAMP(last.open / start.open - 1) AS deviation,
           COUNT(*) FILTER (WHERE last.open > start.open) AS rises, COUNT(*) AS bars
    FROM kept start
    CROSS JOIN unnest(%s) AS length
    JOIN kept last ON last.n = start.n + length
    CROSS JOIN (SELECT %s::timestamptz[] AS at) changes
    WHERE start.n %% %s = 0 AND start.n > 1
      AND COALESCE(changes.at[width_bucket(start.ts, changes.at) + 1] > last.ts, true)
    GROUP BY before, length
"""

# The bars of a long run that were trading at each of some times.
BARS_AT = """
    SELECT DISTINCT known.ts
    FROM unnest(%s::timestamptz[]) AS given(at)
    CROSS JOIN LATERAL (
      SELECT ts
      FROM run_bars
      WHERE run_id = %s AND symbol = %s AND ts <= given.at
      ORDER BY ts DESC
      LIMIT 1
    ) known
    WHERE given.at < known.ts + %s
    ORDER BY known.ts
"""

# The bars of a long run around one time, as ``around`` takes them from bars in memory: up to so
# many through it, and up to so many after it.
BARS_AROUND = """
    SELECT ts, open, high, low, close
    FROM (
      (
        SELECT DISTINCT ON (ts) ts, open, high, low, close
        FROM run_bars
        WHERE run_id = %s AND symbol = %s AND ts <= %s
        ORDER BY ts DESC, observed_at DESC NULLS LAST, available_at DESC
        LIMIT %s
      )
      UNION ALL
      (
        SELECT DISTINCT ON (ts) ts, open, high, low, close
        FROM run_bars
        WHERE run_id = %s AND symbol = %s AND ts > %s
        ORDER BY ts, observed_at DESC NULLS LAST, available_at DESC
        LIMIT %s
      )
    ) around
    ORDER BY ts
"""

RUNTIME_EVENTS = """
    SELECT ts, event_type, symbol, detail->>'reason' AS reason, detail::text AS detail
    FROM runtime_events
    WHERE run_id = %s
    ORDER BY ts DESC
    LIMIT %s
"""

# Why the run is halted: the newest halt it recorded. A halt reset after it clears the
# run's halted flag, so the header asks only while the checkpoint says halted.
LATEST_HALT = """
    SELECT detail->>'reason' AS reason, detail->>'message' AS message
    FROM runtime_events
    WHERE run_id = %s AND event_type = 'halted'
    ORDER BY ts DESC
    LIMIT 1
"""


EMPTY = "\u2014"


def _text(value: object) -> str:
    """One cell of the run info; null and empty values read as a dash."""
    if value is None or (not isinstance(value, (dict, list, tuple, str)) and pd.isna(value)):
        return EMPTY
    if isinstance(value, dict):
        return " ".join(f"{key}={_text(item)}" for key, item in value.items()) or EMPTY
    if isinstance(value, list | tuple):
        return ", ".join(_text(item) for item in value) or EMPTY
    if isinstance(value, float) and value.is_integer():
        return f"{value:.0f}"
    if isinstance(value, pd.Timestamp | datetime):
        return tz.label(value)
    return str(value) if str(value) else EMPTY


def _interval(seconds: object) -> str:
    """A polling interval as ``every 30s``; a run that does not poll reads as a dash."""
    text = _text(seconds)
    return text if text == EMPTY else f"every {text}s"


# A run's session_mode says which of a venue's sessions its bars cover.
_BAR_SESSIONS = {
    "extended": "All sessions",
    "regular": "Regular hours only",
    "overnight": "Overnight session only",
}
# Definitions shown beside run settings whose name alone misleads.
RUN_INFO_HINTS = {
    "Bar sessions": "Trading sessions the price bars include\n"
    "\u2022 Which data is used, not when the strategy trades",
    "Check interval": "How often the run checks for a new bar\n"
    f"\u2022 Stalled: no report for {HEARTBEAT_STALE_AFTER_POLLS} intervals\n"
    "\u2022 Set by: runtime.poll_seconds (--poll-seconds), else a tenth of the "
    "timeframe, 5 to 300 seconds",
    "Decides": "When the strategy is called\n"
    "\u2022 Set by: execution.decide_at; bars are still read at the timeframe",
}


def _decides(row: pd.Series) -> str:
    """When a run's strategy is called: its decide_at times, else every bar."""
    policy = row.get("execution_policy")
    entries = policy.get("decide_at") if isinstance(policy, dict) else None
    if not entries:
        return "every bar"
    started = row["started_at"]
    return decision_clock_text(
        [DecideAt(**entry) for entry in entries],
        row["primary_subscriptions"][0]["calendar_id"],
        (pd.Timestamp.now(tz="UTC") if pd.isna(started) else pd.Timestamp(started)).date(),
    )


def run_info_rows(row: pd.Series) -> list[tuple[str, str]]:
    """Label and text of a run's scalar settings; per-symbol sources only when set."""
    rows = [
        ("Mode", _text(row["mode"])),
        ("Symbols", _text(row["symbols"])),
        ("Timeframe", _text(row["timeframe"])),
        ("Decides", _decides(row)),
        ("Bar sessions", _BAR_SESSIONS.get(row["session_mode"], _text(row["session_mode"]))),
        ("Data source", _text(row["data_source"])),
    ]
    by_symbol = row["data_source_by_symbol"]
    if isinstance(by_symbol, dict) and by_symbol:
        rows.append(("Data source by symbol", _text([f"{k}: {v}" for k, v in by_symbol.items()])))
    rows += [
        ("Primary subscriptions", _text(row["primary_subscriptions"])),
        ("Check interval", _interval(row["poll_seconds"])),
        ("Started", _text(row["started_at"])),
        ("Ended", _text(row["ended_at"])),
        ("Run ID", _text(row["run_id"])),
    ]
    return rows


def flatten_settings(settings: object, prefix: str = "") -> list[tuple[str, str]]:
    """Dotted-name and text rows of a stored settings value, in stored order.

    Nested objects are flattened; any other value, a list of objects included, is one
    row. A value that is not an object at the top is a single row named ``value``.
    """
    if not isinstance(settings, dict):
        text = _text(settings)
        return [] if text == EMPTY else [("value", text)]
    rows: list[tuple[str, str]] = []
    for key, value in settings.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict) and value:
            rows += flatten_settings(value, f"{name}.")
        else:
            rows.append((name, _text(value)))
    return rows


def _margin_call(detail: dict) -> tuple[str, str]:
    """A ``margin_call`` event's reason and detail as sentences."""
    equity = float(detail["equity"])
    maintenance = float(detail["maintenance_margin"])
    initial = float(detail["initial_margin"])
    figures = (
        f"Equity {equity:,.2f}, maintenance margin {maintenance:,.2f}, "
        f"initial margin {initial:,.2f}."
    )
    if detail.get("bankrupt"):
        return "Bankrupt", f"{figures} Equity is gone: every position is closed out."
    cuts = ", ".join(f"{cut['symbol']} {cut['quantity']:g}" for cut in detail.get("reductions", []))
    return "Equity below maintenance margin", f"{figures} Reducing {cuts}." if cuts else figures


def readable_events(events: pd.DataFrame) -> pd.DataFrame:
    """``RUNTIME_EVENTS`` rows with each margin call's JSON read as a sentence.

    Other events keep their stored reason and detail; so does a margin call whose
    detail is not the shape the engine writes.
    """
    out = events.copy()
    for index, row in events[events["event_type"] == "margin_call"].iterrows():
        try:
            reason, detail = _margin_call(json.loads(row["detail"]))
        except (TypeError, ValueError, KeyError):
            continue
        out.loc[index, ["reason", "detail"]] = [reason, detail]
    return out


def oldest_first(frame: pd.DataFrame) -> pd.DataFrame:
    """A newest-first, row-limited result back in time order."""
    return frame.iloc[::-1].reset_index(drop=True)


TRADES_UNREADABLE = "Closed trades cannot be built from this account's stored events"


def trades_refused(error: ValueError) -> str:
    """Log why ``closed_trades`` refused a page's rows and return what the page
    shows in place of its trades, so the rest of the page stays readable."""
    logger.warning("console: %s: %s", TRADES_UNREADABLE, error)
    return f"{TRADES_UNREADABLE}: {error}"


def with_carried(carried: pd.DataFrame, own: pd.DataFrame) -> pd.DataFrame:
    """A run's ``own`` rows after those ``carried`` from the runs it continues."""
    if carried.empty or own.empty:
        return own if carried.empty else carried
    return pd.concat([carried, own], ignore_index=True)


def trade_list(
    events: pd.DataFrame,
    financing: pd.DataFrame,
    carried: tuple[pd.DataFrame, pd.DataFrame] | None = None,
) -> pd.DataFrame:
    """Closed trades, financing included, as ``strategy_performance`` counts them.

    ``events`` and ``financing`` are a run's newest rows in time order; the
    trades come back in exit order with ``cumulative_pnl`` running over them.
    ``carried`` is ``CARRIED_EVENTS`` and ``CARRIED_FINANCING``: with them a position
    the run took over is whole in the trades that closed it.
    When the events were cut at ``HISTORY_ROWS``, financing from before the
    oldest event shown is left out: it accrued on quantity whose earlier
    events are missing, so it cannot be attributed against them. So is what was carried.
    """
    before = 0
    if len(events) == HISTORY_ROWS:
        if not financing.empty:
            financing = financing[financing["ts"] > events["ts"].min()]
    elif carried is not None:
        before = len(carried[0])
        events, financing = with_carried(carried[0], events), with_carried(carried[1], financing)
    trades = closed_trades(events, financing, carried_events=before)
    return trades.assign(cumulative_pnl=trades["net_pnl"].astype(float).cumsum())


def run_status(
    last_heartbeat_at: datetime | None, poll_seconds: float | None, now: datetime
) -> str:
    """``running``, ``stale`` (missed heartbeats), or ``not polling`` (a backtest)."""
    if pd.isna(last_heartbeat_at) or pd.isna(poll_seconds) or poll_seconds <= 0:
        return "not polling"
    stale_after = pd.Timedelta(seconds=float(poll_seconds) * HEARTBEAT_STALE_AFTER_POLLS)
    return "running" if last_heartbeat_at >= now - stale_after else "stale"


def is_behind(
    latest: datetime | None, timeframe: str, poll_seconds: float | None, now: datetime
) -> bool:
    """Whether ``latest``, a bar's start, is older than the run should ever let it get.

    The next bar completes two bar lengths after the start of this one, and a
    polling run notices it within three check intervals. Market closures are not
    modelled, so a run on a session calendar reads as behind while closed.
    """
    if latest is None or pd.isna(latest):
        return False
    allowance = 2 * interval_to_timedelta(timeframe)
    if not pd.isna(poll_seconds):
        allowance += pd.Timedelta(seconds=float(poll_seconds) * HEARTBEAT_STALE_AFTER_POLLS)
    return pd.Timestamp(now) - pd.Timestamp(latest) > allowance


@dataclass(frozen=True)
class RunHealth:
    """Where a polling run stands: the one state every page shows for it.

    ``state`` is ``running``, ``closed`` (alive, waiting for ``next_open``),
    ``stalled``, ``stopped`` (its engine recorded a shutdown and has not reported
    since), ``halted`` or ``bankrupt``. A stalled run says why in
    ``cause``: ``no_heartbeat`` (nothing recorded), ``heartbeat`` (the engine
    stopped reporting), ``data`` (the market is open but ``symbol``'s next
    bar is overdue) or ``unplaced`` (the newest bar is old, and no calendar could say
    whether the market was closed). ``late`` is whether data is overdue, whatever
    the state.
    """

    state: str
    cause: str = ""
    symbol: str | None = None
    next_open: pd.Timestamp | None = None
    late: bool = False


def _flag(value: object) -> bool:
    return False if value is None or pd.isna(value) else bool(value)


def is_stopped(stopped_at: object, last_heartbeat_at: object) -> bool:
    """Whether the engine recorded a shutdown that no later heartbeat has outlived.

    A run is stopped on that record alone, never on how long it has been quiet:
    silence also describes a hung or crashed engine, which is ``stalled``. A restart
    reports again, so its heartbeat is newer than the shutdown it left behind.
    """
    if stopped_at is None or pd.isna(stopped_at):
        return False
    return bool(pd.isna(last_heartbeat_at) or last_heartbeat_at <= stopped_at)


def _market_wait(
    last: pd.Timestamp,
    timeframe: str,
    calendar_id: str,
    session_mode: str,
    now: pd.Timestamp,
    grace: pd.Timedelta,
) -> tuple[bool, pd.Timestamp | None]:
    """``(late, next_open)`` for a symbol whose newest stored bar starts at ``last``.

    The engine's own rule decides lateness first: the next bar is due when the
    calendar says it closes (``next_expected_close``, which skips a weekend or a
    holiday), and late once ``grace`` for the feed has passed. A symbol that is not
    late is then asked of the trading calendar directly, never inferred from where the
    next bar starts, which says nothing about a bar that spans sessions (a daily or
    weekly bar, a lunch break): ``next_open`` is None while ``now`` is inside one of
    the calendar's trading segments and the next segment's open otherwise. A 24/7
    market is always open. The raise is the calendar's own when it cannot place the
    bar.
    """
    expected = pd.Timestamp(
        next_expected_close(
            last, timeframe=timeframe, calendar_id=calendar_id, session_mode=session_mode
        )
    )
    if now > expected + grace:
        return True, None
    if calendar_id == ALWAYS_OPEN_CALENDAR:
        return False, None
    minute = pd.DatetimeIndex([now.floor("min")])
    if pd.notna(segment_closes(minute, "M1", calendar_id, session_mode=session_mode)[0]):
        return False, None
    return False, pd.Timestamp(next_segment_open_after(now, calendar_id, session_mode=session_mode))


_WARNED: set[tuple[str, str]] = set()


def _warn_unplaced(calendar_id: str, error: Exception) -> None:
    """Log once per calendar why its bars fall back to the bar-age rule."""
    key = (calendar_id, type(error).__name__)
    if key not in _WARNED:
        _WARNED.add(key)
        logger.warning(
            "console: calendar %r cannot place a run's newest bar (%s: %s); "
            "using the bar age, which does not know market closures",
            calendar_id,
            type(error).__name__,
            error,
        )


def run_health(row: pd.Series, marks: pd.DataFrame, now: datetime) -> RunHealth:
    """The one state of a polling run, for its header, its card and the run directory.

    ``row`` has the run's ``timeframe``, ``poll_seconds``, ``last_heartbeat_at``,
    ``stopped_at``, ``halted``, ``bankrupt`` and ``last_decision_bar``, and ``marks`` the
    newest stored bar of each of its symbols (``LATEST_MARKS``). Bankruptcy comes first,
    then a recorded shutdown (``is_stopped``), which ends every other question: a run
    that is not running has no overdue bar and no halt to act on. A halt follows;
    then a silent engine (``run_status``), which a closed market does not explain;
    last, each symbol's newest bar against its own trading calendar, so that a bar
    the market has not yet opened for is not overdue. A run with no stored bar, or
    whose calendar cannot place one, falls back to ``is_behind`` on the bar's time
    (``last_decision_bar`` when none is stored), which does not know closures; the
    verdict is then ``unplaced``, not an overdue bar of an open market.
    """
    if is_stopped(row.get("stopped_at"), row["last_heartbeat_at"]):
        return RunHealth("bankrupt" if _flag(row["bankrupt"]) else "stopped")
    poll = row["poll_seconds"]
    grace = pd.Timedelta(
        seconds=float(poll) * HEARTBEAT_STALE_AFTER_POLLS if pd.notna(poll) and poll > 0 else 0
    )
    current = pd.Timestamp(now)
    late_symbol: str | None = None
    late = False
    opens: list[pd.Timestamp] = []
    for mark in marks.itertuples():
        try:
            behind, next_open = _market_wait(
                pd.Timestamp(mark.ts),
                row["timeframe"],
                mark.calendar_id,
                mark.session_mode,
                current,
                grace,
            )
        except (ValueError, RuntimeError) as error:
            _warn_unplaced(mark.calendar_id, error)
            behind = is_behind(mark.ts, row["timeframe"], poll, now)
            next_open = None
        else:
            if behind and late_symbol is None:
                late_symbol = mark.symbol
        late = late or behind
        if next_open is not None:
            opens.append(next_open)
    if marks.empty:
        late = is_behind(row["last_decision_bar"], row["timeframe"], poll, now)
    soonest = min(opens) if len(opens) == len(marks) and opens else None
    found = {"late": late, "symbol": late_symbol}
    if _flag(row["bankrupt"]):
        return RunHealth("bankrupt", **found)
    if _flag(row["halted"]):
        return RunHealth("halted", **found)
    heartbeat = run_status(row["last_heartbeat_at"], poll, now)
    if heartbeat != "running":
        cause = "no_heartbeat" if heartbeat == "not polling" else "heartbeat"
        return RunHealth("stalled", cause, **found)
    if late:
        # An overdue bar a calendar placed is named; one it could not place is not.
        return RunHealth("stalled", "data" if late_symbol else "unplaced", **found)
    if soonest is not None:
        return RunHealth("closed", next_open=soonest, **found)
    return RunHealth("running", **found)


def format_age(age: pd.Timedelta) -> str:
    seconds = max(age.total_seconds(), 0.0)
    if seconds < 120:
        return f"{seconds:.0f} s"
    if seconds < 2 * 3600:
        return f"{seconds / 60:.0f} min"
    if seconds < 2 * 86400:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.0f} d"


def with_health(frame: pd.DataFrame, marks: pd.DataFrame, now: datetime) -> pd.DataFrame:
    """Add ``status`` and ``behind`` to ``ACCOUNT_OVERVIEW`` rows, from ``run_health``.

    ``marks`` is ``RECENT_MARKS``. ``status`` is the run's state, the same word its
    header chip shows; a backtest is ``not polling``. ``behind`` flags a polling run
    whose data is overdue by its own market's calendar. A run's account rows share
    one verdict, read from the same checkpoint fields as the header's.
    """
    out = frame.copy()
    stored = {run_id: group for run_id, group in marks.groupby("run_id")}
    verdicts: dict[str, RunHealth | None] = {}
    for row in out.itertuples(index=False):
        if row.run_id in verdicts:
            continue
        if row.mode == "backtest":
            verdicts[row.run_id] = None
            continue
        verdicts[row.run_id] = run_health(
            pd.Series(
                {
                    "timeframe": row.timeframe,
                    "poll_seconds": row.poll_seconds,
                    "last_heartbeat_at": row.last_heartbeat_at,
                    "stopped_at": row.stopped_at,
                    "halted": row.halted,
                    "bankrupt": row.bankrupt,
                    "last_decision_bar": row.last_decision_bar,
                }
            ),
            stored.get(row.run_id, marks.iloc[:0]),
            now,
        )
    health = [verdicts[run_id] for run_id in out["run_id"]]
    out["status"] = ["not polling" if h is None else h.state for h in health]
    out["behind"] = [h is not None and h.late for h in health]
    return out


def started(table: pd.DataFrame) -> pd.Series:
    """When each run started, its run time where none was recorded."""
    return pd.to_datetime(table["started_at"], utc=True).fillna(
        pd.to_datetime(table["run_at"], utc=True)
    )


def directory_order(table: pd.DataFrame) -> pd.DataFrame:
    """Runs by mode (live, sim, backtest), then start newest first (run time if none).

    The rows of one run, one per account, stay together.
    """
    rank = table["mode"].map(_MODE_ORDER).fillna(len(_MODE_ORDER))
    order = (
        table.assign(_rank=rank, _started=started(table))
        .sort_values(
            ["_rank", "_started", "run_id", "account_id"],
            ascending=[True, False, True, True],
            na_position="last",
            kind="stable",
        )
        .index
    )
    return table.loc[order].reset_index(drop=True)


def with_drawdown(equity: pd.DataFrame, prior_peak: float | None = None) -> pd.DataFrame:
    """Add ``drawdown`` (a fraction) and ``drawdown_amount`` (in the account's currency).

    Both come from equity against its running peak, the first row counting
    as the starting peak (``drawdown_from_peak``, the definition the stored
    performance summary uses), so a bankrupt account's drawdown passes -1.
    ``equity`` is in time order. ``prior_peak`` is the highest equity before the
    first row, for rows that start inside a run; without it the result covers
    only the rows given. Missing equity, or a first row that is not positive,
    leaves both columns empty rather than guessing.
    """
    out = equity.copy()
    out["drawdown"] = np.nan
    out["drawdown_amount"] = np.nan
    values = out["equity"].astype(float).to_numpy()
    if len(values) == 0 or not np.isfinite(values).all() or values[0] <= 0:
        return out
    if prior_peak is not None and np.isfinite(prior_peak) and prior_peak > values[0]:
        peaks = np.maximum.accumulate(np.r_[prior_peak, values])
        out["drawdown"] = drawdown_from_peak(np.r_[prior_peak, values])[1:]
        out["drawdown_amount"] = values - peaks[1:]
        return out
    peaks = np.maximum.accumulate(values)
    out["drawdown"] = drawdown_from_peak(values)
    out["drawdown_amount"] = values - peaks
    return out


def period_risk(curve: pd.DataFrame) -> dict[str, float]:
    """Period Sharpe and Sortino of the returns between consecutive rows of an equity curve.

    ``curve`` is in time order. The figures come from ``summarize_performance``, as the stored
    summary's do, over whatever period the rows are apart: a bankrupt account's stop at its last
    positive point (``solvent_length``). Missing equity, or fewer than two positive rows before
    the first that is not, leaves NaN.
    """
    nan = {"period_sharpe": float("nan"), "period_sortino": float("nan")}
    values = curve["equity"].astype(float).to_numpy()
    if not np.isfinite(values).all():
        return nan
    solvent = solvent_length(values)
    if solvent < 2:
        return nan
    returns = pd.DataFrame(
        {"equity": values[1:solvent] / values[: solvent - 1] - 1.0},
        index=pd.DatetimeIndex(curve["ts"].iloc[1:solvent]),
    )
    summary = summarize_performance(returns, metrics=("period_sharpe", "period_sortino"))
    return {name: float(summary.loc[name, "equity"]) for name in nan}


def daily_risk(daily: pd.DataFrame) -> dict[str, float]:
    """``period_risk`` of the first equity point and each day's last, and how many
    ``risk_returns`` it is over.

    A run that continues another starts a microsecond before the bar that one ended on, which it
    may decide again: the two points are of one time, and the later one counts.
    """
    daily = daily[~pd.to_datetime(daily["ts"], utc=True).dt.ceil("ms").duplicated(keep="last")]
    values = daily["equity"].astype(float).to_numpy()
    solvent = solvent_length(values) if np.isfinite(values).all() else 0
    return {**period_risk(daily), "risk_returns": max(solvent - 1, 0)}


def backtest_result(
    daily: pd.DataFrame,
    first_equity: float | None,
    latest_equity: float | None,
    stored_drawdown: object,
) -> dict[str, float]:
    """A backtest account's results row figures from the whole run, never from a chart's points.

    ``daily`` is ``EQUITY_BUCKETS`` at D1 over the whole run. Return and net P&L compare
    ``latest_equity`` (``LATEST_EQUITY``) with ``first_equity``; the worst drawdown is the
    stored summary's, over every equity point, and unknown without one, as daily closes would
    give a smaller one under the same name; Period Sharpe and Sortino come from daily returns, ``risk_returns`` of them (see ``annualized``). Per-bar
    returns of minute bars put the mean so close to zero against their spread that both
    ratios read 0.00 whatever the strategy earned.
    """
    nan = float("nan")
    latest = float(latest_equity) if latest_equity is not None else nan
    stored = stored_drawdown is not None and pd.notna(stored_drawdown)
    result = {
        "total_return": latest / first_equity - 1.0 if first_equity and first_equity > 0 else nan,
        "net_pnl": latest - first_equity if first_equity is not None else nan,
        "max_drawdown": float(stored_drawdown) if stored else nan,
    }
    return result | daily_risk(daily)


def position_snapshot(
    positions: pd.DataFrame, marks: pd.DataFrame, equity: float | None
) -> pd.DataFrame:
    """Mark open positions to the run's latest stored bar.

    The contract multiplier is recovered from the symbol's latest event:
    ``notional = price * fill_quantity * multiplier``. A symbol without a
    stored bar keeps an empty mark rather than a guessed one.
    """
    columns = [
        "symbol",
        "side",
        "remaining_quantity",
        "entry_price",
        "market_price",
        "mtm_pnl",
        "mtm_return",
        "weight",
        "initial_margin",
        "leverage",
        "entry_at",
    ]
    if positions.empty:
        return pd.DataFrame(columns=columns)
    out = positions.merge(
        marks[["symbol", "close"]].rename(columns={"close": "market_price"}),
        on="symbol",
        how="left",
    )
    sign = np.where(out["side"] == "long", 1.0, -1.0)
    multiplier = out["notional"] / (out["price"] * out["fill_quantity"]).replace(0, np.nan)
    move = sign * (out["market_price"] - out["entry_price"])
    out["mtm_pnl"] = move * out["remaining_quantity"] * multiplier
    out["mtm_return"] = move / out["entry_price"].replace(0, np.nan)
    signed_notional = sign * out["remaining_quantity"] * out["market_price"] * multiplier
    # A weight is a share of positive equity; a bankrupt account has none.
    out["weight"] = signed_notional / equity if equity is not None and equity > 0 else np.nan
    out = out.reindex(out["weight"].abs().sort_values(ascending=False, na_position="last").index)
    return out[columns].reset_index(drop=True)


def complete_total(values: pd.Series) -> float:
    """Zero for a flat account; unknown if any open position is missing a value."""
    return float("nan") if values.isna().any() else float(values.sum())


def price_window(
    timeframe: str,
    resolution: str,
    latest: pd.Timestamp,
    trade: tuple[pd.Timestamp, pd.Timestamp] | None = None,
    held_since: pd.Timestamp | None = None,
) -> tuple[pd.Timestamp, pd.Timestamp]:
    """The time range of bars to load: the newest ``DEFAULT_WINDOW_BARS``, or around a trade.

    Counts are of ``resolution`` buckets, and the range runs from the start of one bucket to
    the end of another, so no bucket at either edge is drawn from part of its bars. ``trade``
    is its ``(entry_at, exit_at)``; the range then runs ``TRADE_PAD_BARS`` buckets beyond each
    end. Otherwise ``held_since``, the entry of a position still open, extends the range back
    to its entry. Either way the range holds at most ``MAX_POINTS`` buckets and
    ``MAX_SOURCE_BARS`` of the run's ``timeframe`` bars, keeping its end (the trade's exit, or
    the newest bar). Bar lengths are wall-clock, so a market with closures holds fewer bars
    than the count.
    """
    step = interval_to_timedelta(resolution)
    if trade is None:
        start, end = latest - DEFAULT_WINDOW_BARS * step, latest
        if held_since is not None and pd.notna(held_since):
            start = min(start, held_since - TRADE_PAD_BARS * step)
    else:
        entry_at, exit_at = trade
        start, end = entry_at - TRADE_PAD_BARS * step, exit_at + TRADE_PAD_BARS * step
    sources = max(1, MAX_SOURCE_BARS * interval_to_timedelta(timeframe) // step)
    last = bucket_start(end, resolution)
    first = max(bucket_start(start, resolution), last - (min(MAX_POINTS, sources) - 1) * step)
    # BETWEEN is inclusive: the range stops just before the next bucket.
    return first, last + step - pd.Timedelta(microseconds=1)


def fill_markers(events: pd.DataFrame) -> pd.DataFrame:
    """Fills as chart markers at their execution time and price, labelled by the trade.

    A fill that opens or adds to a long buys and one that reduces or closes it
    sells; a short is the other way round. The quantity, realized P&L, net
    return (percent) and reason ride along for the chart's tooltip.
    """
    labels = []
    for kind, side in zip(events["event_type"], events["side"], strict=True):
        opens = kind in ("open", "add")
        buys = opens == (side == "long")
        labels.append(f"{'Buy' if buys else 'Sell'} to {'open' if opens else 'close'}")
    return pd.DataFrame(
        {
            "ts": events["ts"],
            "price": events["price"],
            "label": labels,
            "quantity": events["fill_quantity"],
            "realized_pnl": events["realized_pnl"],
            "net_return": events["net_return"],
            "reason": events["reason"],
        }
    )


# Below this many separate signals (``_separate``) an average says little, and the page says so.
FEW_SIGNALS = 30
# How many bars after a signal the Signal page follows price for when no closed trade says how
# long the run holds.
DEFAULT_BARS_AFTER = 24
# The most points a path chart is drawn through.
PATH_POINTS = 24
# The most bars a long run's average bar is taken over, and how many times in it are drawn for the
# highest and lowest price after one, which is read bar by bar: enough to add little to the error
# of the signals' own averages.
AVERAGE_BARS = 100_000
EXCURSION_TIMES = 3_000


def horizon_time(bars: int, timeframe: str, calendar_id: str | None) -> str:
    """How long ``bars`` bars last: clock time where the market never closes, else trading time.

    A market that closes does not trade through 24 hourly bars in a day, so its bars are not
    turned into days unless they are daily. Bars longer than half an hour need not fill a session
    evenly, and the last one of it is then shorter.
    """
    step = bucket_seconds(timeframe)
    seconds = bars * step
    if step % (7 * 86400) == 0:
        return _counted(seconds // (7 * 86400), "week")
    if calendar_id != ALWAYS_OPEN_CALENDAR:
        if step >= 86400:
            return _counted(seconds // 86400, "trading day")
        about = "about " if step > 1800 else ""
        return f"{about}{_clock(seconds)} of trading"
    # Hours up to two days, so 25 h does not round to a day.
    if seconds < 2 * 86400 and seconds != 86400:
        return _clock(seconds)
    return _counted(seconds / 86400, "day")


def _clock(seconds: float) -> str:
    return f"{seconds / 60:g} min" if seconds < 3600 else f"{round(seconds / 3600, 1):g} h"


def _counted(count: float, unit: str) -> str:
    return f"{round(count, 1):g} {unit}{'' if count == 1 else 's'}"


def contract_changes(ts: pd.Series, calendar_id: str | None, *, rolled: bool) -> pd.DatetimeIndex:
    """When a TAIFEX index futures series goes over to its next contract, each month ``ts`` covers.

    Prices on either side are two contracts', and the stored bars do not name theirs. A series
    librae rolls (``rolled``, as SIGNAL_SYMBOLS tells) changes as the roll session starts, a
    venue's alias as the expiring month stops trading, a session later. Empty for other calendars,
    and without the months the exchange calendar does not reach.
    """
    if calendar_id != TAIFEX_INDEX_CALENDAR or ts.empty:
        return pd.DatetimeIndex([], tz="UTC")
    months = pd.date_range(ts.min().normalize().replace(day=1), ts.max(), freq="MS")
    changes = []
    for month in months.strftime("%Y%m"):
        try:
            changes.append(
                session_bounds(taifex_roll_session(month), calendar_id)[0]
                if rolled
                else taifex_last_trading_close(month)
            )
        except ValueError:  # DateOutOfBounds: the calendar starts in 2000
            continue
    return pd.DatetimeIndex(changes, tz="UTC")


def non_overlapping(starts: np.ndarray, ends: np.ndarray) -> np.ndarray:
    """Which of the windows, in order, to keep so that each starts after the last one kept ended.

    Moves measured over the same bars are close to one observation counted twice.
    """
    keep = np.zeros(len(starts), dtype=bool)
    following = np.searchsorted(starts, ends).tolist()
    at = 0
    while at < len(starts):
        keep[at] = True
        at = max(at + 1, following[at])
    return keep


def bars_after(median_held: float | None) -> int:
    """How many bars after a signal price is followed for unless the reader says: as long as the
    run typically holds a trade, where it closed any.

    ``periods_held`` counts the bar a position was filled in and each one after it before the bar
    of its exit: N for one held from a bar's open to the open N bars on, as a window of N is. One
    closed within the bar it was filled in has 0, and counts as one bar here.
    """
    return DEFAULT_BARS_AFTER if pd.isna(median_held) else max(1, round(float(median_held)))


def signal_lengths(horizon: int) -> list[int]:
    """The numbers of bars a table lists: one, a quarter, half and all of ``horizon``, each once."""
    return sorted({1, *(max(1, round(horizon * part / 4)) for part in (1, 2, 4))})


def signal_steps(horizon: int) -> list[int]:
    """The numbers of bars a path chart is drawn at: each, or evenly spaced ones of a long horizon.

    ``signal_lengths`` are among them, so a table and its chart read the same windows.
    """
    if horizon <= PATH_POINTS:
        return list(range(1, horizon + 1))
    return sorted({1, *(round(horizon * part / 20) for part in range(1, 21))})


def signal_bars(
    bars: pd.DataFrame, signals: pd.DataFrame, side: int, since: pd.Timestamp | None
) -> pd.DatetimeIndex:
    """The bars the signals were known on: the last one to start by each signal's time.

    ``side`` picks the signals of one sign, 0 all of them. ``since`` is the run's
    first decision (``SIGNAL_SYMBOLS``): no signal was looked for on the bars before it.
    """
    if side:
        signals = signals[np.sign(signals["signal_value"]) == side]
    ts = pd.DatetimeIndex(bars["ts"])
    at = np.unique(ts.searchsorted(pd.DatetimeIndex(signals["ts"]), side="right") - 1)
    known = ts[at[at >= 0]]
    return known if pd.isna(since) else known[known >= since]


def bars_at_params(
    run_id: str, symbol: str, first: pd.Timestamp, last: pd.Timestamp, timeframe: str
) -> tuple:
    """``BARS_AT``'s parameters for ``EXCURSION_TIMES`` random times of a long run.

    Random ones, as evenly spaced ones would fall on the same few times of day. The same ones every
    time, so that a figure does not change when it is read again.
    """
    seconds = int((last - first).total_seconds()) + 1
    drawn = np.unique(np.random.default_rng(0).integers(seconds, size=EXCURSION_TIMES))
    return (
        _times(first + pd.to_timedelta(drawn, unit="s")),
        run_id,
        symbol,
        _bar_length(timeframe),
    )


@dataclass(frozen=True)
class Periods:
    """Calendar periods, oldest first: their ``labels``, and the ``edges`` between them, from when
    the first starts to when the last ends."""

    unit: str
    edges: pd.DatetimeIndex
    labels: list[str]

    def of(self, ts: object) -> np.ndarray:
        """Which period each time is in."""
        return self.edges[1:-1].searchsorted(pd.DatetimeIndex(ts), side="right")


# Months or quarters past this many are not used. The console's own choice, not a convention: a year
# of months or three of quarters, which a table shows without being read as a long list.
MOST_PERIODS = 12
# How many of the periods with observations must have enough. The console's own choice too: with
# fewer than half, most of what a table by period says is that there is too little to say.
ENOUGH_PERIODS = 0.5


def calendar_periods(
    first: pd.Timestamp,
    last: pd.Timestamp,
    zone: str,
    count: Callable[[Periods], np.ndarray],
    fewest: float,
) -> Periods:
    """The periods to compare averages by, for observations made between ``first`` and ``last``.

    The shortest of months, quarters and years, in the time zone ``zone``, in which at least
    ``ENOUGH_PERIODS`` of those with any observation, and two or more, have ``fewest`` of them,
    and which are at most ``MOST_PERIODS``; there may be any number of years. Where not even years
    do, all is one stretch without a ``unit`` or ``labels``.

    ``count`` tells how many observations each of some periods has.
    """
    for unit, freq, label in (
        ("month", "M", "%Y-%m"),
        ("quarter", "Q", "%Y Q%q"),
        ("year", "Y", "%Y"),
    ):
        periods = _calendar(first, last, zone, unit, freq, label)
        if unit != "year" and len(periods.labels) > MOST_PERIODS:
            continue
        counts = count(periods)
        if (counts >= fewest).sum() >= max(2, ENOUGH_PERIODS * (counts > 0).sum()):
            return periods
    months = _calendar(first, last, zone, "month", "M", "%Y-%m")
    return Periods("", months.edges[[0, -1]], [])


def _calendar(
    first: pd.Timestamp, last: pd.Timestamp, zone: str, unit: str, freq: str, label: str
) -> Periods:
    start, end = (ts.tz_convert(zone).tz_localize(None) for ts in (first, last))
    periods = pd.period_range(start, end, freq=freq)
    edges = pd.period_range(periods[0], periods[-1] + 1).start_time
    first_of_two = np.ones(len(edges), dtype=bool)  # where summer time ends at midnight
    edges = edges.tz_localize(zone, ambiguous=first_of_two, nonexistent="shift_forward")
    return Periods(unit, edges.tz_convert("UTC"), list(periods.strftime(label)))


@dataclass(frozen=True)
class Windows:
    """What price did after some of a run's bars, one row per bar, oldest first.

    A window starts at the bar after, at its open, ``start_price``, and has a column per ``signal_steps``.
    A step of N holds N bars, that one the first, and ends at the open of the bar after them, where
    a position held for N bars is closed: ``changes`` is that open less the start price, and
    ``highs`` and ``lows`` the highest and the lowest price of the N bars and of that open less it,
    all as fractions of it.
    They are NaN where the run has no such bar, and where the window crosses a contract change.
    ``ends`` is when the bar each one ends at the open of starts, so windows one after another leave
    no time out.

    ``rows`` has each bar's ``ts``, when its window ``starts``, ``start_price``, and the
    ``end_price`` and ``end_range``, the highest less the lowest price, as far as the run goes, to
    its last close where the window is not whole, and whether it ``crosses`` a contract change by
    then.
    """

    steps: list[int]
    rows: pd.DataFrame
    changes: np.ndarray
    highs: np.ndarray
    lows: np.ndarray
    ends: np.ndarray

    @property
    def measured(self) -> np.ndarray:
        """Which bars have their whole window."""
        return np.isfinite(self.changes[:, -1])


def _utc(ts: object) -> np.ndarray:
    """Times as numpy holds them, to the second."""
    return pd.DatetimeIndex(ts).tz_convert(None).to_numpy("datetime64[s]")


def _crosses(starts: np.ndarray, ends: np.ndarray, changes: pd.DatetimeIndex) -> np.ndarray:
    """Which windows have a contract change after their start and by their end.

    One that ends as the contract changes ends at the next one's open.
    """
    at = _utc(changes)
    return at.searchsorted(starts, side="right") < at.searchsorted(ends, side="right")


def _ended(times: np.ndarray, timeframe: str) -> np.ndarray:
    """When each bar ended: as the next one starts, or one bar later for the last."""
    return np.append(times[1:], times[-1:] + np.timedelta64(_bar_length(timeframe), "s"))


def measure_windows(
    bars: pd.DataFrame,
    at: pd.DatetimeIndex,
    changes: pd.DatetimeIndex,
    horizon: int,
    timeframe: str,
) -> Windows:
    """The windows after the bars that start ``at`` these times, from a run's bars in memory."""
    ts = pd.DatetimeIndex(bars["ts"])
    places = ts.get_indexer(at)
    if len(places):  # only the bars any of the windows needs
        first = places[0]
        bars, places = bars.iloc[first : places[-1] + horizon + 2], places - first
    times = _utc(bars["ts"])
    price, high, low, close = (bars[c].to_numpy(float) for c in ("open", "high", "low", "close"))
    count, steps = len(bars), signal_steps(horizon)
    # What each bar left price at, and when: the next one's open, or for the last its own close.
    ended, left_at = _ended(times, timeframe), np.append(price[1:], close[-1:])
    start = places + 1
    exists = start < count
    opened = np.full(len(at), np.nan)
    starts = np.full(len(at), np.datetime64("NaT"), "datetime64[s]")
    starts[exists], opened[exists] = times[start[exists]], price[start[exists]]

    shape = (len(at), len(steps))
    change, up, down = (np.full(shape, np.nan) for _ in range(3))
    ends = np.full(shape, np.datetime64("NaT"), "datetime64[s]")
    end_range = np.full(len(at), np.nan)
    for column, step in enumerate(steps):
        whole = start + step < count
        last, paid = start[whole] + step - 1, opened[whole]
        highest = np.maximum(pd.Series(high).rolling(step).max().to_numpy()[last], left_at[last])
        lowest = np.minimum(pd.Series(low).rolling(step).min().to_numpy()[last], left_at[last])
        ends[whole, column] = ended[last]
        kept = ~_crosses(starts[whole], ended[last], changes)
        for moved, to in ((change, left_at[last]), (up, highest), (down, lowest)):
            moved[whole, column] = np.where(kept, to / paid - 1, np.nan)
        end_range[whole] = (highest - lowest) / paid

    # As far as the run goes: a window that is not whole has every bar that is left.
    reached = np.minimum(start[exists] + horizon, count) - 1
    end_price = np.full(len(at), np.nan)
    crosses = np.zeros(len(at), dtype=bool)
    end_price[exists] = left_at[reached]
    crosses[exists] = _crosses(starts[exists], ended[reached], changes)
    cut = exists & (start + horizon >= count)
    highest = np.maximum.accumulate(high[::-1])[::-1][start[cut]]
    lowest = np.minimum.accumulate(low[::-1])[::-1][start[cut]]
    end_range[cut] = (highest - lowest) / opened[cut]
    rows = pd.DataFrame(
        {
            "ts": at,
            "starts": starts,
            "start_price": opened,
            "end_price": end_price,
            "end_range": end_range,
            "crosses": crosses,
        }
    )
    return Windows(steps, rows, change, up, down, ends)


def signal_window_params(
    run_id: str, symbol: str, at: pd.DatetimeIndex, horizon: int, timeframe: str
) -> tuple:
    """``SIGNAL_WINDOWS``'s parameters for the windows after the bars that start ``at`` these times."""
    run = (run_id, symbol)
    path = (signal_steps(horizon), *run, horizon + 1)
    return (_times(at), *run, _bar_length(timeframe), *path, horizon)


def read_windows(rows: pd.DataFrame, changes: pd.DatetimeIndex, horizon: int) -> Windows:
    """``SIGNAL_WINDOWS``'s rows as ``measure_windows`` works them out."""
    steps = np.array(signal_steps(horizon))
    shape = (len(rows), len(steps))
    change, up, down = (np.full(shape, np.nan) for _ in range(3))
    ends = np.full(shape, np.datetime64("NaT"), "datetime64[s]")
    kept = rows[["ts", "starts", "start_price"]].reset_index(drop=True)
    kept = kept.assign(end_price=np.nan, end_range=np.nan, crosses=False)
    has_bars = rows["steps"].notna().to_numpy()
    if not has_bars.any():
        kept["starts"] = np.full(len(rows), np.datetime64("NaT"), "datetime64[s]")
        return Windows(
            signal_steps(horizon), kept.astype({"start_price": float}), change, up, down, ends
        )
    given = rows[has_bars]
    # One row per price given: which window it is of, and how many bars in.
    sizes = given["steps"].map(len).to_numpy()
    row = np.repeat(np.flatnonzero(has_bars), sizes)
    step, prices, highs, lows, until = (
        np.concatenate(given[name].to_numpy())
        for name in ("steps", "prices", "highs", "lows", "ends")
    )
    last = np.cumsum(sizes) - 1
    until = until.astype("datetime64[s]")
    kept["starts"] = _utc(pd.to_datetime(kept["starts"], utc=True))
    kept["start_price"] = kept["start_price"].astype(float)
    paid = kept["start_price"].to_numpy()[row]
    crosses = _crosses(kept["starts"].to_numpy()[row], until, changes)
    column = np.minimum(np.searchsorted(steps, step), len(steps) - 1)
    asked = steps[column] == step
    asked[last] &= given["whole"].to_numpy(bool)
    ends[row[asked], column[asked]] = until[asked]
    whole = asked & ~crosses
    for moved, to in ((change, prices), (up, highs), (down, lows)):
        moved[row[whole], column[whole]] = to[whole] / paid[whole] - 1
    kept.loc[has_bars, "end_price"] = prices[last]
    kept.loc[has_bars, "end_range"] = ((highs - lows) / paid)[last]
    kept.loc[has_bars, "crosses"] = crosses[last]
    return Windows(signal_steps(horizon), kept, change, up, down, ends)


def average_bar_every(first: pd.Timestamp, last: pd.Timestamp, timeframe: str) -> int:
    """How many bars of a long run ``AVERAGE_BAR`` goes on by: to every bar, or to one in so many.

    Two neighbouring bars' windows hold nearly the same bars, so skipping some loses little, and
    tens of thousands are left. The numbers are primes, so that a day seldom has a whole number of
    them and the bars counted move through the day.
    """
    most = (last - first) / interval_to_timedelta(timeframe) / AVERAGE_BARS
    return max(every for every in (1, 7, 11, 17, 29, 37, 47, 59, 71, 97) if every <= max(1, most))


def average_bar_params(
    run_id: str,
    symbol: str,
    since: pd.Timestamp | None,
    changes: pd.DatetimeIndex,
    horizon: int,
    fired: pd.DatetimeIndex,
    every: int = 1,
) -> tuple:
    """``AVERAGE_BAR``'s parameters for ``signal_lengths``, from one bar in ``every``. ``fired`` are
    the bars of the signals, oldest first."""
    lengths = signal_lengths(horizon)
    kept = sorted({0, *(length % every for length in lengths)})
    bars = (run_id, symbol, _time(since), every, kept)
    return (*bars, horizon, _times(fired), lengths, _times(changes), every)


def signal_summary(windows: Windows, *, sells: bool = False, whole: bool = False) -> pd.DataFrame:
    """What followed the bars of ``windows`` on average, one row per step.

    Each step covers every bar with that many bars after it: ``count``, which tell as much as
    ``separate`` ones would (``_separate``). ``change`` is the average, ``rises`` the share price was higher
    after. ``mfe`` and ``mae`` are the average maximum favorable and adverse excursion: the
    furthest price went up and down, or down and up where the signals are ``sells``. ``edge`` is
    the one over the other.

    The two errors are half the 95% interval of the average change and of ``edge``, 1.96 standard
    errors, over the ``separate`` signals. NaN where those are not more than one. The error of ``edge`` is that of a ratio of two averages over the same signals (the delta
    method). Both are 0 for the ``whole`` of what is asked about, such as every bar of a run.
    """
    rows = [
        _averages(windows, column, sells=sells, whole=whole) for column in range(len(windows.steps))
    ]
    return pd.DataFrame(rows, index=windows.steps)


def _averages(windows: Windows, column: int, *, sells: bool, whole: bool) -> dict[str, float]:
    """One row of ``signal_summary``."""
    among = np.isfinite(windows.changes[:, column])
    change = windows.changes[among, column]
    up, down = windows.highs[among, column], -windows.lows[among, column]
    mfe, mae = (down, up) if sells else (up, down)
    count = len(change)
    if not count:
        none = dict.fromkeys(("change", "rises", "mfe", "mae", "edge"), np.nan)
        return {"count": 0, "separate": 0.0, **none, "change_error": np.nan, "edge_error": np.nan}
    edge = _ratio(mfe.mean(), mae.mean())
    row = {
        "count": count,
        "separate": float(count),
        "change": change.mean(),
        "rises": (change > 0).mean(),
        "mfe": mfe.mean(),
        "mae": mae.mean(),
        "edge": edge,
        "change_error": 0.0,
        "edge_error": 0.0,
    }
    if not whole:
        separate = row["separate"] = _separate(windows, among, column)
        row["change_error"] = _error(change, separate)
        row["edge_error"] = _ratio(_error(mfe - edge * mae, separate), mae.mean())
    return row


def _separate(windows: Windows, among: np.ndarray, column: int) -> float:
    """How many signals with windows of their own would tell as much as those ``among`` do.

    Signals closer than a window share most of its bars, so only the ones that do not overlap,
    taken in order, count as observations, each standing for itself and those up to the next.
    Where some stand for more signals than others the average is mostly theirs, and is as
    uncertain as one over fewer signals that count alike: the square of the signals over the sum
    of the squares of what each stands for (Kish's effective sample size).
    """
    starts = windows.rows["starts"].to_numpy()[among]
    if not len(starts):
        return 0.0
    first = np.flatnonzero(non_overlapping(starts, windows.ends[among, column]))
    stands_for = np.diff(first, append=len(starts))
    return len(starts) ** 2 / (stands_for**2).sum()


def separate_by_period(windows: Windows, among: np.ndarray, periods: Periods) -> np.ndarray:
    """How many ``_separate`` signals each period has of those ``among``, over whole windows."""
    period = periods.of(windows.rows["ts"])
    each = range(len(periods.labels))
    return np.array([_separate(windows, among & (period == n), -1) for n in each])


def _error(values: np.ndarray, observations: float) -> float:
    return 1.96 * values.std(ddof=1) / np.sqrt(observations) if observations > 1 else np.nan


def _ratio(value: float, base: float) -> float:
    return float(value / base) if base > 0 else float("nan")


def left_out(windows: Windows, recorded: int) -> dict[str, int]:
    """Why some of the signals a run ``recorded`` are not measured, and how many for each reason.

    ``crosses``: a contract change falls within the window. ``ended``: the run has not reached the
    open it ends at. ``unlisted``: it is not in ``windows``, which have one row per bar from the run's
    first decision on. The three add up to all that are not measured.
    """
    missing, crosses = ~windows.measured, windows.rows["crosses"].to_numpy(bool)
    return {
        "crosses": int((missing & crosses).sum()),
        "ended": int((missing & ~crosses).sum()),
        "unlisted": recorded - len(windows.rows),
    }


def distribution(signals: np.ndarray, usual: np.ndarray) -> pd.DataFrame:
    """The share of the price changes after the ``signals``, and of the ``usual`` ones, in each of
    the same ranges, from ``low`` to ``high``. ``usual`` may be empty, and its shares are then NaN.

    The ranges are of one round width, one of them around zero, as a price that did not change is
    neither up nor down. They stop a little past the middle 98% of either, and the outermost then
    hold what lies ``beyond`` them, so each column adds up to 1.
    """
    limits = []
    for moves in (signals, usual):
        if len(moves):
            low, high = np.quantile(moves, [0.01, 0.99])
            spare = (high - low) / 4
            limits.append((max(moves.min(), low - spare), min(moves.max(), high + spare)))
            limits.append((moves.mean(), moves.mean()))  # drawn too, so always within
    low, high = min(0.0, *(each[0] for each in limits)), max(0.0, *(each[1] for each in limits))
    # More signals fill narrower ranges.
    raw = (high - low) / min(40, max(10, round(math.sqrt(len(signals))))) or 0.001
    size = 10.0 ** math.floor(math.log10(raw))
    width = next(size * step for step in (1, 2, 5, 10) if size * step >= raw * (1 - 1e-9))
    first, last = math.floor(low / width + 0.5), math.ceil(high / width - 0.5)
    edges = width * (np.arange(first, last + 2) - 0.5)

    def share(moves: np.ndarray) -> np.ndarray:
        if not len(moves):
            return np.full(len(edges) - 1, np.nan)
        return np.histogram(np.clip(moves, edges[0], edges[-1]), edges)[0] / len(moves)

    everything = np.r_[signals, usual]
    beyond = np.zeros(len(edges) - 1, dtype=bool)
    beyond[0] = everything.min() < edges[0] - width / 1e6
    beyond[-1] = everything.max() > edges[-1] + width / 1e6
    return pd.DataFrame(
        {
            "low": edges[:-1],
            "high": edges[1:],
            "signals": share(signals),
            "usual": share(usual),
            "beyond": beyond,
        }
    )


def average_until(windows: Windows, fired: pd.DatetimeIndex) -> pd.DataFrame:
    """The average change over a whole window at the time of each signal, from the ``windows`` of
    every bar: over the ``count`` that had ended by the open of the signal's own bar."""
    horizon = windows.steps[-1]
    change = windows.changes[:, -1]
    known = np.isfinite(change)
    total = np.r_[0.0, np.cumsum(np.where(known, change, 0.0))]
    count = np.r_[0, np.cumsum(known)]
    # The window after a bar ends at the open ``horizon`` bars after the next one's.
    ended = pd.DatetimeIndex(windows.rows["ts"]).get_indexer(fired) - horizon
    return _until(fired, total[np.maximum(ended, 0)], count[np.maximum(ended, 0)])


def _until(fired: pd.DatetimeIndex, total: np.ndarray, count: np.ndarray) -> pd.DataFrame:
    average = np.divide(total, count, out=np.full(len(fired), np.nan), where=count > 0)
    return pd.DataFrame({"average": average, "count": count}, index=fired)


def read_average_bar(
    rows: pd.DataFrame,
    drawn: Windows,
    fired: pd.DatetimeIndex,
    horizon: int,
    every: int = 1,
    *,
    sells: bool = False,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """What price did after the average bar of a long run: ``signal_summary``, whose change is only
    known at ``signal_lengths``, and ``average_until``.

    The change is from ``AVERAGE_BAR``'s ``rows``, one bar in ``every``, and the excursions from
    the windows of bars ``drawn`` at random, whose errors are a sample's.

    A bar's own move is in as many of the windows as hold it. With one window in every so many,
    that is one more for some bars than for others, and it is what the average change is off by:
    nothing where a window holds a multiple of so many bars, and as much as an average of that
    many separate moves where it holds few.
    """
    count, change = rows["bars"].astype(float), rows["change"].astype(float)
    squares = (count - 1) * rows["deviation"].astype(float).fillna(0.0) ** 2 + count * change**2
    # The parts the longest windows are in add up to all of them.
    parts = pd.DataFrame({"count": count, "total": count * change, "squares": squares})
    parts["rises"] = rows["rises"].astype(float)
    sums = parts.groupby(rows["length"]).sum().reindex(signal_lengths(horizon))
    some = sums["count"].where(sums["count"] > 0)
    average = sums["total"] / some
    spread = (sums["squares"] - some * average**2) / (some - 1).where(some > 1)
    held = sums.index.to_numpy() / every
    uneven = held % 1 * (1 - held % 1) / held
    error = 1.96 * np.sqrt(spread.clip(lower=0) * uneven / some)
    ahead = pd.DataFrame(
        {
            "count": sums["count"].fillna(0),
            "change": average,
            "rises": sums["rises"] / some,
            "change_error": error if every > 1 else 0.0 * average,
        }
    )
    ahead = signal_summary(drawn, sells=sells)[["mfe", "mae", "edge", "edge_error"]].join(ahead)

    whole = rows["length"] == horizon
    before = parts[whole].groupby(rows["before"][whole].astype(int)).sum()
    ended = before.reindex(range(len(fired)), fill_value=0.0).cumsum()
    return ahead, _until(fired, ended["total"].to_numpy(), ended["count"].to_numpy())


def enough_before(until: pd.DataFrame, horizon: int, every: int = 1) -> np.ndarray:
    """Which signals had enough of the run before them to know its average: as long as
    ``FEW_SIGNALS`` windows that do not overlap. ``until`` counts one bar in ``every``."""
    return until["count"].to_numpy() * every >= FEW_SIGNALS * horizon


def over_time(windows: Windows, until: pd.DataFrame, enough: np.ndarray) -> pd.DataFrame:
    """Each signal's change over the whole window less the average ``until`` it, and their running
    ``total``, oldest first: of those measured that had ``enough`` before them.

    Nothing after a signal's window is in its row, or in any before it.
    """
    drawn = windows.measured & enough
    difference = windows.changes[drawn, -1] - until["average"].to_numpy()[drawn]
    ts = pd.DatetimeIndex(windows.rows["ts"])[drawn]
    return pd.DataFrame({"ts": ts, "difference": difference, "total": np.cumsum(difference)})


def period_differences(
    windows: Windows, until: pd.DataFrame, enough: np.ndarray, periods: Periods
) -> pd.DataFrame:
    """The average ``difference`` of ``over_time`` in each period and, last, over all of them: how
    many signals it is over (``count``, worth so many ``separate`` ones) and half its 95% interval
    (``error``)."""
    differences = windows.changes[:, -1] - until["average"].to_numpy()
    drawn, period = windows.measured & enough, periods.of(windows.rows["ts"])
    rows = []
    for among in (*(drawn & (period == each) for each in range(len(periods.labels))), drawn):
        separate = _separate(windows, among, -1)
        values = differences[among]
        average = values.mean() if len(values) else np.nan
        row = {"count": len(values), "separate": separate, "difference": average}
        rows.append({**row, "error": _error(values, separate)})
    return pd.DataFrame(rows, index=[*periods.labels, "All"])


def _time(ts: pd.Timestamp | None) -> datetime | None:
    return None if ts is None or pd.isna(ts) else pd.Timestamp(ts).to_pydatetime()


def _bar_length(timeframe: str) -> timedelta:
    return interval_to_timedelta(timeframe).to_pytimedelta()


def _times(times: object) -> list[datetime]:
    return [pd.Timestamp(ts).to_pydatetime() for ts in times]


def around(bars: pd.DataFrame, ts: pd.Timestamp, before: int, after: int) -> pd.DataFrame:
    """The bars around one time: up to so many through it, and up to so many after it."""
    place = int(pd.DatetimeIndex(bars["ts"]).searchsorted(ts, side="right"))
    return bars.iloc[max(0, place - before) : place + after].reset_index(drop=True)


# About how many candles the signal chart opens with, and the most a view of it holds once the
# reader moves it: a few more, so that dragging alone does not change their length.
SIGNAL_CANDLES = 240
VIEW_CANDLES = 300


def bars_around(horizon: int) -> tuple[int, int]:
    """How many bars the chart around a signal reads: through the signal's, and after it.

    The window itself, from the bar after the signal, with some of the market on either side.
    """
    return max(24, horizon // 5), horizon + max(6, horizon // 14)


def candle_resolution(timeframe: str, length: pd.Timedelta, most: int) -> str:
    """The finest resolution that draws ``length`` of bars in at most ``most`` candles.

    ``length`` leaves out the hours a market is closed, unlike a span on the clock, so a view
    across a weekend keeps its candles.
    """
    options = resolution_options(timeframe)
    return next((r for r in options if length <= most * interval_to_timedelta(r)), options[-1])


def candles_below(timeframe: str, resolution: str) -> int | None:
    """The length of bars in view, in seconds, under which finer candles than ``resolution``
    are read; None at the finest."""
    options = resolution_options(timeframe)
    at = options.index(resolution)
    return SIGNAL_CANDLES * bucket_seconds(options[at - 1]) if at else None


# How many views of candles the signal chart is given on either side of the one in sight, for a
# reader to drag on through while the next are read. chart.js asks once two are left.
SPARE_VIEWS = 4


def block_length(timeframe: str, resolution: str) -> pd.Timedelta:
    """How long a stretch of a long run's candles is read, and kept, at a time.

    A thousand candles, but at least a week, so that one has candles from both sides of a
    weekend, and at most a quarter of ``MAX_SOURCE_BARS``.
    """
    step = interval_to_timedelta(resolution)
    most = MAX_SOURCE_BARS // 4 * interval_to_timedelta(timeframe)
    return max(1, min(max(1_000 * step, pd.Timedelta(days=7)), most) // step) * step


def candles_around(
    candles: pd.DataFrame, view: tuple[pd.Timestamp, pd.Timestamp], spare: int
) -> pd.DataFrame:
    """The candles of a view, with up to ``spare`` more on either side of it."""
    first, last = pd.DatetimeIndex(candles["ts"]).searchsorted(list(view), side="right")
    return candles.iloc[max(0, first - 1 - spare) : last + spare].reset_index(drop=True)


def candles(bars: pd.DataFrame, resolution: str) -> pd.DataFrame:
    """``bars`` in candles of ``resolution``, as ``RUN_BARS_BUCKETS`` reads them."""
    step = interval_to_timedelta(resolution)
    starts = BUCKET_ORIGIN + (bars["ts"] - BUCKET_ORIGIN) // step * step
    return (
        bars.groupby(starts.rename("ts"))
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
        )
        .reset_index()
    )


def market_closures(
    ts: pd.Series, timeframe: str, calendar_id: str | None, session_mode: str
) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
    """Each stretch the market was closed for between consecutive intraday bars, from and to.

    A gap within trading hours is missing data, not a closure, and is left out.
    """
    step = interval_to_timedelta(timeframe)
    if calendar_id in (None, ALWAYS_OPEN_CALENDAR) or step >= pd.Timedelta(days=1):
        return []
    times = pd.DatetimeIndex(ts)
    before = np.flatnonzero(times[1:] - times[:-1] > step)
    closes = segment_closes(times[before], timeframe, calendar_id, session_mode=session_mode)
    return [
        (close, next_segment_open_after(close, calendar_id, session_mode=session_mode))
        for close, resumed in zip(closes, times[before + 1], strict=True)
        if pd.notna(close) and close < resumed
    ]


_MODE_ORDER = {"live": 0, "sim": 1, "backtest": 2}


def mode_counts(runs: pd.DataFrame) -> dict[str, int]:
    """Strategies with at least one run of each mode, live, sim, then backtest.

    A mode nobody ran is left out. A strategy with runs in two modes counts in both.
    """
    counts = runs.groupby("mode")["strategy_name"].nunique()
    known = [mode for mode in _MODE_ORDER if counts.get(mode, 0) > 0]
    return {mode: int(counts[mode]) for mode in known}


def newest_runs(runs: pd.DataFrame, mode: str) -> pd.DataFrame:
    """The newest run of ``mode`` of each strategy in ``runs`` (newest first), latest start first."""
    chosen = runs[runs["mode"] == mode].drop_duplicates("strategy_name")
    return chosen.assign(_started=started(chosen)).sort_values(
        "_started", ascending=False, na_position="last", kind="stable"
    )


def strategy_cards(
    runs: pd.DataFrame, overview: pd.DataFrame, marks: pd.DataFrame, now: datetime, mode: str
) -> pd.DataFrame:
    """One row per strategy that has a run of ``mode``, describing its newest one.

    The card stands for that run, which is also the run list's default, so a strategy
    with live and sim runs has a card under each mode; ``runs`` counts the strategy's
    runs of that mode among ``runs``. Cards run newest start first.
    ``runs`` is ``RUNS`` (newest first); ``overview`` and ``marks`` are ``ACCOUNT_OVERVIEW``
    and ``RECENT_MARKS`` over at least those newest runs, such as their ``_LATEST``
    forms, which read nothing else. The card's state is the run's ``run_health``. The
    figures are the run's most recently updated account's, ``account_id``, and ``return``
    is its latest equity over its first equity point; ``with_deployment_returns`` replaces it
    for a sim or live card and adds the equity that card shows. ``accounts`` counts the accounts, as balances in
    different accounts are never added up.
    """
    columns = [
        "strategy_name",
        "run_id",
        "mode",
        "status",
        "account_id",
        "equity",
        "currency",
        "return",
        "open_positions",
        "accounts",
        "runs",
    ]
    of_mode = runs[runs["mode"] == mode]
    chosen = newest_runs(runs, mode)
    if chosen.empty:
        return pd.DataFrame(columns=columns)
    cards = chosen.set_index("run_id")[["strategy_name", "mode"]]
    states = with_health(overview, marks, now)
    by_run = states.groupby("run_id", sort=False)
    per_run = pd.DataFrame(
        {
            "status": by_run["status"].first(),
            "account_id": by_run["account_id"].first(),
            "equity": by_run["equity"].first(),
            "first_equity": by_run["first_equity"].first(),
            "currency": by_run["currency"].first(),
            "open_positions": by_run["open_positions"].sum(min_count=1),
            "accounts": by_run["account_id"].nunique(),
        }
    )
    out = cards.join(per_run).rename_axis("run_id").reset_index()
    out["return"] = out["equity"] / out["first_equity"].where(out["first_equity"] > 0) - 1.0
    out["accounts"] = out["accounts"].fillna(0).astype(int)
    out["runs"] = out["strategy_name"].map(of_mode.groupby("strategy_name").size()).astype(int)
    return out[columns]


def settings_groups(row: pd.Series) -> list[tuple[str, list[tuple[str, str]]]]:
    """A run's settings grouped as the run, its params and its two policies; empty ones left out."""
    groups = [
        ("Run", run_info_rows(row)),
        ("Params", flatten_settings(row["params"])),
        ("Execution policy", flatten_settings(row["execution_policy"])),
        ("Risk policy", flatten_settings(row["risk_policy"])),
    ]
    return [(title, rows) for title, rows in groups if rows]


# A version is a 32-character hash; this many leading characters tell versions apart on screen.
VERSION_CODE_LENGTH = 8
UNVERSIONED = "Unversioned"


def version_code(version: object) -> str | None:
    """The short code of a ``strategy_version``; None for an unversioned run."""
    if version is None or (not isinstance(version, str) and pd.isna(version)):
        return None
    return str(version)[:VERSION_CODE_LENGTH] or None


def version_label(version: object) -> str:
    """A run's short version code, or ``Unversioned`` where it has none."""
    return version_code(version) or UNVERSIONED


def image_label(code_revision: object) -> str:
    """The image digest with its first twelve digits, or a dash if absent."""
    return _text(code_revision)[: len("sha256:") + 12]


def default_comparison(run_id: str, version: object, runs: pd.DataFrame) -> str | None:
    """The run to compare ``run_id`` with: its version's latest backtest, else the strategy's latest.

    ``runs`` is ``STRATEGY_RUNS`` (newest first). The run itself is never its own comparison;
    None when the strategy has no other run.
    """
    others = runs[runs["run_id"] != run_id]
    if others.empty:
        return None
    if version_code(version) is not None:
        same = others[(others["strategy_version"] == version) & (others["mode"] == "backtest")]
        if not same.empty:
            return str(same["run_id"].iloc[0])
    return str(others["run_id"].iloc[0])


def _differences(
    this: list[tuple[str, str]], other: list[tuple[str, str]]
) -> list[tuple[str, str, str]]:
    """Rows whose value differs between two labelled lists; a row one side lacks reads as a dash."""
    mine, theirs = dict(this), dict(other)
    names = [*mine, *(name for name in theirs if name not in mine)]
    return [
        (name, mine.get(name, EMPTY), theirs.get(name, EMPTY))
        for name in names
        if mine.get(name, EMPTY) != theirs.get(name, EMPTY)
    ]


def version_differences(this: pd.Series, other: pd.Series) -> list[tuple[str, str, str]]:
    """Name and both values of every version field two runs differ in, code revision first.

    ``this`` and ``other`` are rows of ``RUN_VERSION``. Settings are the flattened
    ``version_settings``; when either run recorded none, they are not compared (the
    whole of one side would read as different) and only the code revision is.
    """
    comparable = isinstance(this["version_settings"], dict) and isinstance(
        other["version_settings"], dict
    )

    def rows(run: pd.Series) -> list[tuple[str, str]]:
        revision = ("Code revision", image_label(run["code_revision"]))
        return [revision, *flatten_settings(run["version_settings"] if comparable else None)]

    return _differences(rows(this), rows(other))


def _initial_cash(accounts: pd.DataFrame) -> str:
    cash = [
        f"{row.account_id}: {row.initial_cash:,.2f} {row.currency}" for row in accounts.itertuples()
    ]
    return _text(cash)


def environment_rows(run: pd.Series, accounts: pd.DataFrame) -> list[tuple[str, str]]:
    """Label and text of what a run ran on, which its version leaves out.

    ``run`` is a row of ``RUN_VERSION`` and ``accounts`` is ``RUN_ACCOUNT_CASH``.
    """
    by_symbol = run["data_source_by_symbol"]
    return [
        ("Mode", _text(run["mode"])),
        ("Start", _text(run["started_at"])),
        ("End", _text(run["ended_at"])),
        ("Data source", _text(run["data_source"])),
        (
            "Data source by symbol",
            _text([f"{k}: {v}" for k, v in by_symbol.items()])
            if isinstance(by_symbol, dict)
            else EMPTY,
        ),
        ("Broker", _text(run["broker"])),
        ("Account", _text(accounts["account_id"].tolist())),
        ("Initial cash", _initial_cash(accounts)),
    ]


def environment_differences(
    this: pd.Series, this_accounts: pd.DataFrame, other: pd.Series, other_accounts: pd.DataFrame
) -> list[tuple[str, str, str]]:
    """Name and both values of every environment field two runs differ in."""
    return _differences(
        environment_rows(this, this_accounts), environment_rows(other, other_accounts)
    )
