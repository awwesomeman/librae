"""One account's results strip, equity now, performance chart, exposure, and trade returns."""

from __future__ import annotations

import pandas as pd
import streamlit as st
from psycopg2.errors import QueryCanceled

from librae.console import charts, common, db, queries, tz, ui

_UNREALIZED = "Includes unrealized P&L of open positions"
_AFTER_COSTS = "After commission, slippage, tax and financing"
_WHOLE_RUN = "Over every equity point of the run"
_DAILY_RETURNS = "Daily: each UTC day's last equity, over the whole run"
_TOTAL_RETURN = ui.tip(
    "Return since the run started", "Latest equity ÷ initial cash − 1", _UNREALIZED, _AFTER_COSTS
)
_NET_PNL = ui.tip(
    "Profit or loss since the run started",
    "Latest equity − initial cash",
    _UNREALIZED,
    _AFTER_COSTS,
)
_MAX_DRAWDOWN = ui.tip(
    "Largest fall in equity from a previous high",
    "(Equity − highest equity so far) ÷ highest so far",
    "Equity taken once per bar, positions at the close",
    _WHOLE_RUN,
)
_BANKRUPT = ui.tip(
    "Equity fell to zero or below",
    "Return and drawdown: can go below −100%",
    "Backtest Sharpe and Sortino stop at the last positive equity",
)
_PER_TRADE = "Each partial or full exit counts as one trade"
_LEGS = "Legs of one multi-leg order count as one trade"
_TRADES = ui.tip("Number of closed trades", _PER_TRADE, _LEGS)
_WIN_RATE = ui.tip(
    "Share of closed trades with a net profit",
    "Net: after commission, slippage, tax and financing",
    _PER_TRADE,
)
_PROFIT_FACTOR = ui.tip(
    "Total profit of winners ÷ total loss of losers",
    "From closed trades, net of costs and financing",
    "Blank when no trade has lost",
)
_SHARPE = ui.tip(
    "Sharpe ratio of daily returns, not annualized",
    "Mean daily return ÷ its standard deviation, risk-free 0",
    _DAILY_RETURNS,
)
_SORTINO = ui.tip(
    "Sortino ratio of daily returns, not annualized",
    "Mean daily return ÷ downside deviation of losing days",
    _DAILY_RETURNS,
)
_CAPITAL = "Initial capital is the first run’s starting equity"
_SEGMENT = "A change in starting capital begins a new deployment"
_DAILY = "Change in cumulative P&L through each observed UTC day, starting from zero"
_DEPLOYMENT_RETURN = ui.tip("Deployment net P&L ÷ initial capital", _CAPITAL, _SEGMENT)
_DEPLOYMENT_PNL = ui.tip(
    "Sum of each run’s last equity minus its first equity", _UNREALIZED, _AFTER_COSTS
)
_DEPLOYMENT_DRAWDOWN = ui.tip(
    "Worst drop in cumulative P&L ÷ initial capital",
    "Measured from the running peak on the deployment chart",
    _CAPITAL,
)
_MONEY = "In money across the deployment, not rescaled by later runs’ capital"
_DEPLOYMENT_SHARPE = ui.tip(
    "Mean daily P&L ÷ its sample standard deviation",
    _DAILY,
    "Risk-free rate zero, unannualized",
    _MONEY,
)
_DEPLOYMENT_SORTINO = ui.tip(
    "Mean daily P&L ÷ downside deviation",
    _DAILY,
    "Root mean square of daily P&L with gains set to zero",
    "Target zero, unannualized, in money across the deployment",
)


def _fmt(value: object, spec: str) -> str:
    if value is None or pd.isna(value):
        return "–"
    return format(value, spec)


def render(selected: common.Selection) -> None:
    run = selected.run
    if selected.account_id is None:
        st.info("This run has not written an equity curve yet.")
        return
    _summary(selected)
    _account_now(run["run_id"], selected.account_id, selected.currency)
    _history(selected)


def _tone(value: float) -> str:
    return "" if pd.isna(value) else ("up" if value >= 0 else "down")


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
def _summary(selected: common.Selection) -> None:
    run_id, account_id = selected.run["run_id"], selected.account_id
    deployment = selected.run["mode"] in ("sim", "live")
    if deployment:
        _deployment(selected)
        ui.section_header("Current run")
    stored = db.query(queries.PERFORMANCE, (run_id, account_id))
    kpi = stored.iloc[0].to_dict() if not stored.empty else {}
    bankrupt = kpi.get("bankrupt")
    if pd.notna(bankrupt) and bankrupt:
        ui.state_note(
            ui.status_chip("bankrupt", ui.STATE_LABELS["bankrupt"], _BANKRUPT),
            "Equity reached zero or below.",
        )
    if not deployment:
        # The whole run's daily closes, whatever resolution the chart below draws. This read
        # is not cut at MAX_POINTS: a cut would leave the ratios over part of the run. It is
        # one index seek per day of the run, about 280 ms for twelve years.
        span = common.run_span(run_id, account_id)
        daily = (
            common.equity_buckets(run_id, account_id, *span, "D1")
            if span is not None
            else pd.DataFrame(columns=["ts", "equity"])
        )
        latest = db.query(queries.LATEST_EQUITY, (run_id, account_id))
        kpi.update(
            queries.backtest_result(
                daily,
                common.first_equity(run_id, account_id),
                None if latest.empty else float(latest["equity"].iloc[0]),
                kpi.get("max_drawdown"),
            )
        )
        _results(kpi, selected.currency, deployment=False)


def _results(kpi: dict, currency: str | None, *, deployment: bool) -> None:
    def trade_tip(text: str) -> str:
        return text + "\n• Across all runs in the deployment, in money" if deployment else text

    ui.run_summary(
        [
            (
                "Total Return",
                _fmt(kpi["total_return"], "+.2%"),
                _tone(kpi["total_return"]),
                _DEPLOYMENT_RETURN if deployment else _TOTAL_RETURN,
            ),
            (
                f"Net P&L ({currency})" if currency else "Net P&L",
                _fmt(kpi["net_pnl"], "+,.0f"),
                _tone(kpi["net_pnl"]),
                _DEPLOYMENT_PNL if deployment else _NET_PNL,
            ),
            (
                "Max Drawdown",
                _fmt(kpi["max_drawdown"], ".2%"),
                "",
                _DEPLOYMENT_DRAWDOWN if deployment else _MAX_DRAWDOWN,
            ),
            (
                "Period Sharpe",
                _fmt(kpi["period_sharpe"], ".2f"),
                "",
                _DEPLOYMENT_SHARPE if deployment else _SHARPE,
            ),
            (
                "Period Sortino",
                _fmt(kpi["period_sortino"], ".2f"),
                "",
                _DEPLOYMENT_SORTINO if deployment else _SORTINO,
            ),
            ("Trades", _fmt(kpi.get("trades"), "d"), "", trade_tip(_TRADES)),
            ("Win Rate", _fmt(kpi.get("win_rate"), ".1%"), "", trade_tip(_WIN_RATE)),
            (
                "Profit Factor",
                _fmt(kpi.get("profit_factor"), ".2f"),
                "",
                trade_tip(_PROFIT_FACTOR),
            ),
        ]
    )


@st.fragment(run_every=common.REFRESH_SECONDS)
def _account_now(run_id: str, account_id: str, currency: str | None) -> None:
    """Equity and open positions now."""
    latest = db.query(queries.LATEST_EQUITY, (run_id, account_id))
    positions = db.query(queries.OPEN_POSITIONS, (run_id, account_id))
    marks = db.query(queries.LATEST_MARKS, (run_id,))
    latest_equity = float(latest["equity"].iloc[0]) if not latest.empty else None
    snapshot = queries.position_snapshot(positions, marks, latest_equity)
    unrealized = queries.complete_total(snapshot["mtm_pnl"])
    margin = queries.complete_total(snapshot["initial_margin"])
    denominator = latest_equity if latest_equity and latest_equity > 0 else float("nan")
    unit = f" {currency}" if currency else ""
    cols = st.columns(4)
    cols[0].metric(
        f"Equity ({currency})" if currency else "Equity",
        _fmt(latest_equity, ",.2f"),
        help=ui.help_tip("Latest account equity recorded by this run", _UNREALIZED, _AFTER_COSTS),
    )
    cols[1].metric(
        "Open Positions",
        len(positions),
        help=ui.help_tip("Symbols whose latest fill leaves a positive quantity in this run"),
    )
    cols[2].metric(
        "Unrealized P&L",
        _fmt(unrealized, ",.2f"),
        delta=f"{_fmt(unrealized / denominator, '.1%')} of equity",
        delta_color="off",
        delta_arrow="off",
        help=ui.help_tip(
            "Profit or loss on open positions" + (f", in {currency}" if currency else ""),
            "Latest close vs. average entry price, before costs",
            "Blank if any position has no price",
        ),
    )
    cols[3].metric(
        "Initial Margin",
        _fmt(margin / denominator, ".1%"),
        delta=f"{_fmt(margin, ',.2f')}{unit}",
        delta_color="off",
        delta_arrow="off",
        help=ui.help_tip(
            "Initial margin of open positions ÷ equity",
            "Each valued at its last fill price",
            "Margin call: equity below maintenance margin",
        ),
    )
    if snapshot["mtm_pnl"].isna().any() or snapshot["initial_margin"].isna().any():
        st.caption("Some positions lack a price or margin value; incomplete totals show —.")


def _deployment(selected: common.Selection) -> None:
    account, mode = selected.account_id, selected.run["mode"]
    rows = db.query(queries.DEPLOYMENT_HISTORY, (account, mode, queries.DEPLOYMENT_RUNS))
    segment = queries.deployment_segment(rows, selected.run["run_id"])
    if segment.rows.empty:
        ui.section_header("Deployment", "No deployment figures for this run")
        st.info(
            "No equity points for this deployment."
            if rows.empty
            else f"No deployment figures: {queries.NOT_IN_HISTORY}."
        )
        return
    try:
        curve, runs = queries.deployment_history(segment.rows)
    except ValueError as exc:
        st.error(str(exc))
        return
    params = (runs.index.tolist(), account)
    kpi = queries.deployment_result(curve, runs)
    count = len(runs)
    ui.section_header(
        "Deployment",
        f"{count} run{'s' if count != 1 else ''} since "
        f"{tz.local(runs['started_at'].iloc[0]):%Y-%m-%d} · starting capital "
        f"{runs['initial_cash'].iloc[0]:,.0f}"
        + (f" {selected.currency}" if selected.currency else ""),
    )
    if segment.later:
        st.caption(
            "Starting capital changed after this deployment, which began a new one. "
            "Choose a newer run under Run to see it."
        )
    try:
        cap = queries.DEPLOYMENT_TRADE_ROWS
        events = db.query(queries.DEPLOYMENT_EVENTS, (*params, cap + 1))
        financing = db.query(queries.DEPLOYMENT_FINANCING, (*params, cap + 1))
        if max(len(events), len(financing)) > cap:
            st.caption(
                f"Trades, Win Rate and Profit Factor are not shown: the deployment has more "
                f"than {cap:,} event or financing rows."
            )
        else:
            kpi.update(queries.deployment_trades(events, financing))
    except ValueError as exc:
        st.error(queries.trades_refused(exc))
    except QueryCanceled:
        st.caption(
            "Trades, Win Rate and Profit Factor are not shown: reading the deployment's "
            "trades took too long."
        )
    _results(kpi, selected.currency, deployment=True)
    spec = charts.deployment_pnl(curve, runs, selected.currency, segment.earlier_cash)
    caption = "Run starts and daily closes (UTC)"
    if spec["boundaries"]:
        caption += " · Hover over a vertical line to see what changed"
    ui.section_header("Deployment P&L", caption)
    charts.show(spec, key=f"pnl_{mode}_{account}")


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
def _history(selected: common.Selection) -> None:
    run_id, account_id = selected.run["run_id"], selected.account_id
    events = common.history(queries.POSITION_EVENTS, (run_id, account_id))
    financing = common.history(queries.FINANCING_CASH_FLOWS, (run_id, account_id))
    span = common.run_span(run_id, account_id)
    if span is None:
        st.info("No equity points for this account.")
        return
    timeframe = selected.run["timeframe"]
    resolution = queries.span_resolution(timeframe, *span)

    if selected.run["mode"] == "backtest":
        gaps = queries.data_gaps(db.query(queries.RUN_DATA_GAPS, (run_id,)))
        with st.container(horizontal=True, vertical_alignment="center", gap="medium"):
            ui.section_header("Account Equity", inline=True)
            resolution = common.resolution_control(
                f"librae_equity_bars_{run_id}_{account_id}",
                queries.resolution_options(timeframe),
                resolution,
            )
    first, last = queries.equity_window(*span, resolution)
    equity = common.equity_buckets(run_id, account_id, first, last, resolution)
    if selected.run["mode"] == "backtest":
        charts.show(
            charts.equity_and_drawdown(queries.with_drawdown(equity), gaps),
            key=f"equity_{run_id}_{account_id}_{resolution}",
        )
        shown = "the whole run" if first == span[0] else f"its latest {queries.MAX_POINTS:,} bars"
        st.caption(
            f"Last equity of each {resolution} bar (UTC), {shown}; drag to pan, scroll to zoom. "
            "Drawdown here is at bar closes; Max Drawdown above covers every equity point."
        )

    left, right = st.columns(2)
    with left:
        ui.section_header(
            "Exposure", "Notional as a share of equity; Largest is the biggest single position"
        )
        charts.show(
            charts.lines(
                equity,
                {"gross_exposure": "Gross", "net_exposure": "Net", "concentration": "Largest"},
                percent=True,
            ),
            key=f"exposure_{run_id}_{account_id}",
        )
    with right:
        ui.section_header(
            "Trade Returns",
            "One value per exit, financing included; legs sharing a group_id and entry "
            "time count as one trade",
        )
        try:
            returns = queries.trade_returns(events, financing)
        except ValueError as exc:
            st.error(queries.trades_refused(exc))
        else:
            if returns.empty:
                st.info("No closed trades yet.")
            else:
                st.plotly_chart(
                    charts.histogram(returns, "Net return on entry notional, per trade"),
                    key=f"trade_returns_{run_id}_{account_id}",
                )
