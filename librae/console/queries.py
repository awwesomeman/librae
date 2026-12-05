"""SQL over the engine tables and the pure functions that shape its results.

Nothing here imports Streamlit, so every function can be tested without a
browser or a database. Each statement takes positional ``%s`` parameters.
"""

from __future__ import annotations

from datetime import datetime

import numpy as np
import pandas as pd

from librae.console import tz
from librae.core.metrics import (
    SignalDirection,
    SignalPriceColumn,
    closed_trades,
    compute_performance_series,
    compute_signal_outcomes,
    summarize_performance,
)
from librae.core.run_config import HEARTBEAT_STALE_AFTER_POLLS
from librae.core.utils import interval_to_timedelta

# Result sizes are bounded: the runs listed, and the newest rows of a run.
RECENT_RUNS = 200
HISTORY_ROWS = 50_000
RECENT_EVENTS = 1_000
# The Price And Fills chart loads bars by time, not by count: the newest
# DEFAULT_WINDOW_BARS bar lengths, or a trade with TRADE_PAD_BARS either side.
DEFAULT_WINDOW_BARS = 1_000
TRADE_PAD_BARS = 50

RUNS = """
    SELECT run_id, strategy_name, mode, timeframe, run_at, started_at, poll_seconds,
           last_heartbeat_at
    FROM backtest_runs
    ORDER BY run_at DESC, run_id
    LIMIT %s
"""

SIGNAL_RUNS = """
    SELECT br.run_id, br.strategy_name, br.mode, br.timeframe, br.run_at, br.started_at,
           br.poll_seconds, br.last_heartbeat_at
    FROM backtest_runs br
    WHERE EXISTS (SELECT 1 FROM signal_events s WHERE s.run_id = br.run_id)
    ORDER BY br.run_at DESC, br.run_id
    LIMIT %s
"""

# Halt flag and last decision bar come from the live runtime's checkpoint, the
# state a restart resumes from; a backtest has no checkpoint row.
RUN_STATE = """
    SELECT br.mode, br.timeframe, br.poll_seconds, br.last_heartbeat_at,
           rs.halted, rs.last_decision_bar
    FROM backtest_runs br
    LEFT JOIN LATERAL (
      SELECT bool_or((state->>'halted')::boolean) AS halted,
             MAX((state->>'last_cycle_ts')::timestamptz) AS last_decision_bar
      FROM execution_runtime_state
      WHERE run_id = br.run_id
    ) rs ON true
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

# The latest equity snapshot of each recent run's accounts, its first equity
# point, and the positions open at that snapshot. Every account takes its own latest row, so one that
# stopped writing still shows, with its older timestamp. The accounts of a run
# are found by stepping through the (run_id, account_id, ts) index one account
# at a time, and each latest row comes from the same index, so nothing scans
# equity_curve. Here and in OPEN_POSITIONS, event order on one timestamp is
# (length, text) of event_id, whose numeric suffix makes "-10" follow "-9".
ACCOUNT_OVERVIEW = """
    WITH RECURSIVE recent_runs AS (
      SELECT run_id, strategy_name, mode, timeframe, poll_seconds, last_heartbeat_at,
             run_at, started_at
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
        ec.gross_exposure, ec.net_exposure, ec.concentration, fe.equity AS first_equity
      FROM run_accounts a
      JOIN LATERAL (
        SELECT * FROM equity_curve
        WHERE run_id = a.run_id AND account_id = a.account_id
        ORDER BY ts DESC
        LIMIT 1
      ) ec ON true
      JOIN LATERAL (
        SELECT equity FROM equity_curve
        WHERE run_id = a.run_id AND account_id = a.account_id
        ORDER BY ts
        LIMIT 1
      ) fe ON true
    ),
    position_counts AS (
      SELECT le.run_id, le.account_id,
        COUNT(*) FILTER (WHERE p.remaining_quantity > 0) AS open_positions
      FROM latest_equity le
      LEFT JOIN LATERAL (
        SELECT DISTINCT ON (pe.symbol) pe.remaining_quantity
        FROM position_events pe
        WHERE pe.run_id = le.run_id
          AND pe.account_id = le.account_id
          AND pe.ts <= le.ts
        ORDER BY pe.symbol, pe.ts DESC, length(pe.event_id) DESC, pe.event_id DESC
      ) p ON true
      GROUP BY le.run_id, le.account_id
    )
    SELECT r.strategy_name, r.mode, r.timeframe, r.run_id, le.account_id, le.currency,
           le.ts AS last_equity_at, le.equity, le.first_equity, le.gross_exposure,
           le.net_exposure, le.concentration, pc.open_positions, r.poll_seconds, r.last_heartbeat_at,
           r.run_at, r.started_at, rs.halted
    FROM recent_runs r
    LEFT JOIN latest_equity le ON le.run_id = r.run_id
    LEFT JOIN position_counts pc ON pc.run_id = le.run_id AND pc.account_id = le.account_id
    LEFT JOIN LATERAL (
      SELECT bool_or((state->>'halted')::boolean) AS halted
      FROM execution_runtime_state
      WHERE run_id = r.run_id
    ) rs ON true
    ORDER BY le.ts DESC NULLS LAST, r.strategy_name, r.run_id
"""

RUN_ACCOUNTS = """
    SELECT DISTINCT account_id, currency
    FROM equity_curve
    WHERE run_id = %s
    ORDER BY account_id
"""

PERFORMANCE = """
    SELECT currency, net_pnl, total_return, max_drawdown, period_sharpe, period_sortino,
           win_rate, profit_factor, trades
    FROM strategy_performance
    WHERE run_id = %s AND account_id = %s
"""

EQUITY = """
    SELECT ts, equity, gross_exposure, net_exposure, concentration
    FROM equity_curve
    WHERE run_id = %s AND account_id = %s
    ORDER BY ts DESC
    LIMIT %s
"""

FIRST_EQUITY = """
    SELECT equity
    FROM equity_curve
    WHERE run_id = %s AND account_id = %s
    ORDER BY ts
    LIMIT 1
"""

LATEST_EQUITY = """
    SELECT ts, equity
    FROM equity_curve
    WHERE run_id = %s AND account_id = %s
    ORDER BY ts DESC
    LIMIT 1
"""

OPEN_POSITIONS = """
    SELECT *
    FROM (
      SELECT DISTINCT ON (symbol)
        symbol, side, remaining_quantity, entry_price, entry_at, price, fill_quantity,
        notional, margin_locked, leverage, liquidation_price, margin_mode
      FROM position_events
      WHERE run_id = %s AND account_id = %s
      ORDER BY symbol, ts DESC, length(event_id) DESC, event_id DESC
    ) latest
    WHERE remaining_quantity > 0
"""

POSITION_EVENTS = """
    SELECT ts, symbol, event_type, side, fill_quantity, price, notional, cash_flow,
           realized_pnl, net_return, margin_roi, margin_mode, entry_price, entry_at,
           remaining_quantity, commission, slippage, tax, entry_commission, entry_slippage,
           entry_tax, group_id, periods_held, reason
    FROM position_events
    WHERE run_id = %s AND account_id = %s
    ORDER BY ts DESC, length(event_id) DESC, event_id DESC
    LIMIT %s
"""

FINANCING_CASH_FLOWS = """
    SELECT ts, symbol, kind, side, quantity, mark_price, multiplier, rate, cash_flow,
           group_id, entry_at
    FROM financing_cash_flows
    WHERE run_id = %s AND account_id = %s
    ORDER BY ts DESC, symbol DESC, kind DESC
    LIMIT %s
"""

# run_bars keeps every version of a bar it received; a run used the last one.
# Bars a backtest stored have no observed_at and fall back to available_at.
LATEST_MARKS = """
    SELECT DISTINCT ON (symbol) symbol, ts, close
    FROM run_bars
    WHERE run_id = %s
    ORDER BY symbol, ts DESC, observed_at DESC NULLS LAST, available_at DESC
"""

RUN_BARS = """
    SELECT DISTINCT ON (ts) ts, open, high, low, close
    FROM run_bars
    WHERE run_id = %s AND symbol = %s
    ORDER BY ts DESC, observed_at DESC NULLS LAST, available_at DESC
    LIMIT %s
"""

# The bars of one symbol between two times, newest first; see RUN_BARS.
RUN_BARS_BETWEEN = """
    SELECT DISTINCT ON (ts) ts, open, high, low, close
    FROM run_bars
    WHERE run_id = %s AND symbol = %s AND ts BETWEEN %s AND %s
    ORDER BY ts DESC, observed_at DESC NULLS LAST, available_at DESC
    LIMIT %s
"""

SIGNAL_SYMBOLS = """
    SELECT DISTINCT symbol
    FROM signal_events
    WHERE run_id = %s AND signal_type = %s
    ORDER BY symbol
"""

SIGNALS = """
    SELECT ts, signal_value
    FROM signal_events
    WHERE run_id = %s AND signal_type = %s AND symbol = %s
    ORDER BY ts DESC
    LIMIT %s
"""

SIGNAL_SUMMARY = """
    WITH recent AS (
      SELECT ts, signal_value
      FROM signal_events
      WHERE run_id = %s AND signal_type = %s AND symbol = %s
      ORDER BY ts DESC
      LIMIT %s
    )
    SELECT COUNT(*) AS signal_count, MAX(ts) AS last_ts,
           (ARRAY_AGG(signal_value ORDER BY ts DESC))[1] AS last_value
    FROM recent
"""

SIGNAL_REFERENCE = """
    SELECT ts, open, high, low, close
    FROM run_bars
    WHERE run_id = %s AND symbol = %s AND ts > %s
    ORDER BY ts ASC, observed_at DESC NULLS LAST, available_at DESC
    LIMIT 1
"""

RUNTIME_EVENTS = """
    SELECT ts, event_type, symbol, detail->>'reason' AS reason, detail::text AS detail
    FROM runtime_events
    WHERE run_id = %s
    ORDER BY ts DESC
    LIMIT %s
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
    "Bar Sessions": "The sessions the run's bar data covers, not when the strategy "
    "trades; the strategy description says when it enters and exits.",
    "Check Interval": "The engine fetches market data at this interval; after "
    f"{HEARTBEAT_STALE_AFTER_POLLS} missed updates ({HEARTBEAT_STALE_AFTER_POLLS}\u00d7 the "
    "interval) the run is marked Stale. Set by runtime.poll_seconds in the run config "
    "(--poll-seconds on the command line).",
}


def run_info_rows(row: pd.Series) -> list[tuple[str, str]]:
    """Label and text of a run's scalar settings; per-symbol sources only when set."""
    rows = [
        ("Mode", _text(row["mode"])),
        ("Symbols", _text(row["symbols"])),
        ("Timeframe", _text(row["timeframe"])),
        ("Bar Sessions", _BAR_SESSIONS.get(row["session_mode"], _text(row["session_mode"]))),
        ("Data Source", _text(row["data_source"])),
    ]
    by_symbol = row["data_source_by_symbol"]
    if isinstance(by_symbol, dict) and by_symbol:
        rows.append(("Data Source By Symbol", _text([f"{k}: {v}" for k, v in by_symbol.items()])))
    rows += [
        ("Primary Subscriptions", _text(row["primary_subscriptions"])),
        ("Check Interval", _interval(row["poll_seconds"])),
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


def oldest_first(frame: pd.DataFrame) -> pd.DataFrame:
    """A newest-first, row-limited result back in time order."""
    return frame.iloc[::-1].reset_index(drop=True)


def trade_list(events: pd.DataFrame, financing: pd.DataFrame) -> pd.DataFrame:
    """Closed trades, financing included, as ``strategy_performance`` counts them.

    ``events`` and ``financing`` are a run's newest rows in time order; the
    trades come back in exit order with ``cumulative_pnl`` running over them.
    When the events were cut at ``HISTORY_ROWS``, financing from before the
    oldest event shown is left out: it accrued on quantity whose earlier
    events are missing, so it cannot be attributed against them.
    """
    if len(events) == HISTORY_ROWS and not financing.empty:
        financing = financing[financing["ts"] > events["ts"].min()]
    trades = closed_trades(events, financing)
    return trades.assign(cumulative_pnl=trades["net_pnl"].astype(float).cumsum())


def trade_returns(events: pd.DataFrame, financing: pd.DataFrame) -> pd.Series:
    """Net return per closed trade; see ``trade_list``."""
    return trade_list(events, financing)["net_return"].astype(float)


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


def format_age(age: pd.Timedelta) -> str:
    seconds = max(age.total_seconds(), 0.0)
    if seconds < 120:
        return f"{seconds:.0f} s"
    if seconds < 2 * 3600:
        return f"{seconds / 60:.0f} min"
    if seconds < 2 * 86400:
        return f"{seconds / 3600:.1f} h"
    return f"{seconds / 86400:.0f} d"


def with_status(frame: pd.DataFrame, now: datetime) -> pd.DataFrame:
    """Add ``status`` and ``behind`` for the runs overview.

    ``status`` is ``halted`` when the checkpoint says so, otherwise the
    heartbeat status; ``behind`` flags a polling run whose latest equity
    point is older than its timeframe allows.
    """
    out = frame.copy()
    rows = zip(
        out["last_heartbeat_at"],
        out["poll_seconds"],
        out["halted"],
        out["last_equity_at"],
        out["timeframe"],
        strict=True,
    )
    status, behind = [], []
    for heartbeat, poll, halted, latest, timeframe in rows:
        state = run_status(heartbeat, poll, now)
        polling = state != "not polling"
        status.append("halted" if polling and not pd.isna(halted) and bool(halted) else state)
        behind.append(polling and is_behind(latest, timeframe, poll, now))
    out["status"] = status
    out["behind"] = behind
    return out


def _started(table: pd.DataFrame) -> pd.Series:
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
        table.assign(_rank=rank, _started=_started(table))
        .sort_values(
            ["_rank", "_started", "run_id", "account_id"],
            ascending=[True, False, True, True],
            na_position="last",
            kind="stable",
        )
        .index
    )
    return table.loc[order].reset_index(drop=True)


def with_drawdown(equity: pd.DataFrame) -> pd.DataFrame:
    """Add ``drawdown`` (a fraction) and ``drawdown_amount`` (in the account's currency).

    The fraction comes from ``compute_performance_series``, the definition
    the stored performance summary uses: equity against its running peak, the
    first row counting as the starting peak. ``equity`` is in time order; the
    result covers only the rows given. Missing or non-positive equity leaves
    both columns empty rather than guessing.
    """
    out = equity.copy()
    out["drawdown"] = np.nan
    out["drawdown_amount"] = np.nan
    values = out["equity"].astype(float).to_numpy()
    if len(values) == 0 or not np.isfinite(values).all() or (values <= 0).any():
        return out
    drawdown = np.zeros(len(values))
    if len(values) > 1:
        returns = pd.DataFrame(
            {"equity": values[1:] / values[:-1] - 1.0},
            index=pd.DatetimeIndex(out["ts"].iloc[1:]),
        )
        series = compute_performance_series(returns, metrics=("drawdown",))
        drawdown[1:] = series["drawdown"]["equity"].to_numpy()
    out["drawdown"] = drawdown
    out["drawdown_amount"] = values - values / (1.0 + drawdown)
    return out


def period_risk(curve: pd.DataFrame) -> dict[str, float]:
    """Period Sharpe and Sortino of an account's equity curve, as the stored summary computes them.

    ``curve`` is the equity rows as loaded, in time order. The figures come from
    ``summarize_performance``, which ``compute_all`` calls when it writes
    ``strategy_performance``, over the same period returns, so they match it up to
    the rows loaded. Equity that is missing or not positive, or fewer than two rows,
    leaves NaN.
    """
    nan = {"period_sharpe": float("nan"), "period_sortino": float("nan")}
    values = curve["equity"].astype(float).to_numpy()
    if len(values) < 2 or not np.isfinite(values).all() or (values <= 0).any():
        return nan
    returns = pd.DataFrame(
        {"equity": values[1:] / values[:-1] - 1.0}, index=pd.DatetimeIndex(curve["ts"].iloc[1:])
    )
    summary = summarize_performance(returns, metrics=("period_sharpe", "period_sortino"))
    return {name: float(summary.loc[name, "equity"]) for name in nan}


def equity_result(curve: pd.DataFrame, first_equity: float | None) -> dict[str, float]:
    """Total return, net P&L and worst drawdown of an account, from its equity curve.

    ``curve`` is the account's equity rows as loaded, in time order, with the
    columns ``with_drawdown`` adds. Return and net P&L compare its latest point
    with ``first_equity``, the account's first equity point, which stays the
    account's own when the rows loaded were cut; the drawdown covers only the
    rows loaded. Unknown inputs leave NaN.
    """
    nan = float("nan")
    if curve.empty:
        return dict.fromkeys(("total_return", "net_pnl", "max_drawdown"), nan)
    latest = float(curve["equity"].iloc[-1])
    base = float(first_equity) if first_equity is not None and pd.notna(first_equity) else nan
    base = base if base > 0 else nan
    return {
        "total_return": latest / base - 1.0,
        "net_pnl": latest - base,
        "max_drawdown": float(curve["drawdown"].min()),
    }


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
        "margin_locked",
        "leverage",
        "margin_mode",
        "liquidation_price",
        "liquidation_buffer",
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
    out["weight"] = signed_notional / equity if equity else np.nan
    out["liquidation_buffer"] = (sign * (out["market_price"] - out["liquidation_price"])) / out[
        "market_price"
    ].replace(0, np.nan)
    out = out.reindex(out["weight"].abs().sort_values(ascending=False, na_position="last").index)
    return out[columns].reset_index(drop=True)


def complete_total(values: pd.Series) -> float:
    """Zero for a flat account; unknown if any open position is missing a value."""
    return float("nan") if values.isna().any() else float(values.sum())


def margin_breakdown(snapshot: pd.DataFrame, equity: float | None) -> pd.DataFrame:
    """Margin by engine regime, preserving unknown amounts and unlabelled modes."""
    grouped = (
        snapshot.assign(margin_mode=snapshot["margin_mode"].fillna("Unknown"))
        .groupby("margin_mode")["margin_locked"]
        .agg(complete_total)
        .rename("amount")
        .reset_index()
    )
    grouped["share"] = grouped["amount"] / equity if equity and equity > 0 else np.nan
    return grouped


def bar_window(
    timeframe: str,
    latest: pd.Timestamp,
    trade: tuple[pd.Timestamp, pd.Timestamp] | None = None,
) -> tuple[pd.Timestamp, pd.Timestamp]:
    """The time range of bars to load: the newest ``DEFAULT_WINDOW_BARS``, or around a trade.

    ``trade`` is its ``(entry_at, exit_at)``; the range then runs
    ``TRADE_PAD_BARS`` bar lengths beyond each end. Bar lengths are wall-clock,
    so a market with closures holds fewer bars than the count.
    """
    step = interval_to_timedelta(timeframe)
    if trade is None:
        return latest - DEFAULT_WINDOW_BARS * step, latest
    entry_at, exit_at = trade
    return entry_at - TRADE_PAD_BARS * step, exit_at + TRADE_PAD_BARS * step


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


def signal_markers(signals: pd.DataFrame, bars: pd.DataFrame, label: str) -> pd.DataFrame:
    """Signals as chart markers at the close of the latest bar at or before each signal."""
    if signals.empty or bars.empty:
        return pd.DataFrame(columns=["ts", "price", "label"])
    placed = pd.merge_asof(
        signals[["ts"]].sort_values("ts"),
        bars[["ts", "close"]].sort_values("ts"),
        on="ts",
        direction="backward",
    )
    return pd.DataFrame({"ts": placed["ts"], "price": placed["close"], "label": label})


def signal_outcomes_at(
    signal_ts: pd.Series,
    bars: pd.DataFrame,
    horizon: int,
    direction: SignalDirection,
    price_col: SignalPriceColumn,
) -> pd.DataFrame:
    """Per-signal forward return, MFE and MAE at ``horizon`` bars, as fractions.

    Delegates to ``compute_signal_outcomes``, so the console and a Python
    report agree on the reference bar and the offsets. Signals without
    ``horizon`` bars after their reference bar, or older than the first bar
    loaded, are left out.
    """
    columns = ["ts", "forward_return", "mfe", "mae"]
    if not bars.empty:
        signal_ts = signal_ts[signal_ts >= bars["ts"].iloc[0]]
    if signal_ts.empty or bars.empty:
        return pd.DataFrame(columns=columns)
    outcomes = compute_signal_outcomes(
        list(signal_ts),
        bars.set_index("ts"),
        max_periods=horizon,
        direction=direction,
        price_col=price_col,
    )
    at = outcomes[outcomes["bar_offset"] == horizon]
    out = at[columns].copy()
    out[["forward_return", "mfe", "mae"]] = out[["forward_return", "mfe", "mae"]] / 100.0
    return out.sort_values("ts").reset_index(drop=True)


def rolling_signal_stats(outcomes: pd.DataFrame, window: int) -> pd.DataFrame:
    """Cumulative return, rolling mean return and rolling edge ratio (mean MFE / mean MAE)."""
    out = outcomes[["ts"]].copy()
    out["cumulative_return"] = outcomes["forward_return"].cumsum()
    out["rolling_mean_return"] = outcomes["forward_return"].rolling(window).mean()
    mean_mae = outcomes["mae"].rolling(window).mean().replace(0, np.nan)
    out["rolling_edge_ratio"] = outcomes["mfe"].rolling(window).mean() / mean_mae
    return out


def edge_ratio(outcomes: pd.DataFrame) -> float:
    """Mean MFE over mean MAE; NaN when there is no adverse excursion to divide by."""
    mean_mae = outcomes["mae"].mean()
    return float(outcomes["mfe"].mean() / mean_mae) if mean_mae else float("nan")


def signal_return(
    reference: float | None, latest_close: float | None, direction: SignalDirection
) -> float | None:
    """Return from a known reference; unavailable prices stay unknown."""
    if pd.isna(reference) or pd.isna(latest_close) or reference == 0:
        return None
    sign = 1.0 if direction == "long" else -1.0
    return sign * (float(latest_close) - float(reference)) / float(reference)


_MODE_ORDER = {"live": 0, "sim": 1, "backtest": 2}


def mode_counts(runs: pd.DataFrame) -> dict[str, int]:
    """Strategies with at least one run of each mode, live, sim, then backtest.

    A mode nobody ran is left out. A strategy with runs in two modes counts in both.
    """
    counts = runs.groupby("mode")["strategy_name"].nunique()
    known = [mode for mode in _MODE_ORDER if counts.get(mode, 0) > 0]
    return {mode: int(counts[mode]) for mode in known}


def strategy_cards(
    runs: pd.DataFrame, overview: pd.DataFrame, now: datetime, mode: str
) -> pd.DataFrame:
    """One row per strategy that has a run of ``mode``, describing its newest one.

    The card stands for that run, which is also the run list's default, so a strategy
    with live and sim runs has a card under each mode; ``runs`` counts the strategy's
    runs of that mode among ``runs``. Cards run newest start first.
    ``runs`` is ``RUNS`` (newest first) and ``overview`` is ``ACCOUNT_OVERVIEW``. The
    figures are the run's most recently updated account's, and ``return`` is its
    latest equity over its first equity point; ``accounts`` counts the accounts,
    as balances in different accounts are never added up.
    """
    columns = [
        "strategy_name",
        "run_id",
        "mode",
        "status",
        "equity",
        "currency",
        "return",
        "open_positions",
        "accounts",
        "runs",
    ]
    of_mode = runs[runs["mode"] == mode]
    chosen = of_mode.drop_duplicates("strategy_name")
    if chosen.empty:
        return pd.DataFrame(columns=columns)
    cards = chosen.set_index("run_id")[["strategy_name", "mode", "started_at", "run_at"]]
    states = with_status(overview, now)
    by_run = states.groupby("run_id", sort=False)
    per_run = pd.DataFrame(
        {
            "status": by_run["status"].first(),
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
    out["_started"] = _started(out)
    out = out.sort_values("_started", ascending=False, na_position="last", kind="stable")
    return out[columns].reset_index(drop=True)


def settings_groups(row: pd.Series) -> list[tuple[str, list[tuple[str, str]]]]:
    """A run's settings grouped as the run, its params and its two policies; empty ones left out."""
    groups = [
        ("Run", run_info_rows(row)),
        ("Params", flatten_settings(row["params"])),
        ("Execution Policy", flatten_settings(row["execution_policy"])),
        ("Risk Policy", flatten_settings(row["risk_policy"])),
    ]
    return [(title, rows) for title, rows in groups if rows]
