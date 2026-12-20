"""One account's results strip, equity now, equity curve and drawdown, exposure, and trade returns."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from librae.console import charts, common, db, queries, ui

_UNREALIZED = "Includes unrealized P&L of open positions"
_AFTER_COSTS = "After commission, slippage, tax and financing"
_WINDOW = f"Window: the latest {queries.HISTORY_ROWS:,} equity points at most"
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
    _WINDOW,
)
_BANKRUPT = ui.tip(
    "Equity fell to zero or below",
    "Return and drawdown: can go below −100%",
    "Sharpe and Sortino: stop at the last positive equity",
)
# Data gaps the hover lists before it only counts the rest.
_GAPS_LISTED = 10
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
    "Sharpe ratio of per-bar returns, not annualized",
    "Mean bar return ÷ its standard deviation, risk-free 0",
    _WINDOW,
)
_SORTINO = ui.tip(
    "Sortino ratio of per-bar returns, not annualized",
    "Mean bar return ÷ downside deviation of losing bars",
    _WINDOW,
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
    _summary(run["run_id"], selected.account_id, selected.currency)
    _account_now(run["run_id"], selected.account_id, selected.currency)
    _history(selected)


def _tone(value: float) -> str:
    return "" if pd.isna(value) else ("up" if value >= 0 else "down")


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
def _summary(run_id: str, account_id: str, currency: str | None) -> None:
    """The account's results in one row, each figure once and current.

    Return, net P&L, drawdown, Sharpe and Sortino come from the equity curve, refreshed
    with the charts; trade counts and rates only change when a trade closes, which is
    when the stored summary is rewritten, so they are read from it.
    """
    equity = queries.oldest_first(
        db.query(queries.EQUITY, (run_id, account_id, queries.HISTORY_ROWS))
    )
    result = queries.equity_result(
        queries.with_drawdown(equity), common.first_equity(run_id, account_id)
    )
    risk = queries.period_risk(equity)
    stored = db.query(queries.PERFORMANCE, (run_id, account_id))
    kpi = stored.iloc[0] if not stored.empty else pd.Series(dtype=object)
    bankrupt = kpi.get("bankrupt")
    if pd.notna(bankrupt) and bankrupt:
        ui.state_note(
            ui.status_chip("bankrupt", ui.STATE_LABELS["bankrupt"], _BANKRUPT),
            "Equity reached zero or below.",
        )
    gaps = queries.data_gaps(db.query(queries.RUN_DATA_GAPS, (run_id,)))
    if gaps:
        listed = [line for _, line in gaps[:_GAPS_LISTED]]
        if len(gaps) > _GAPS_LISTED:
            listed.append(f"and {len(gaps) - _GAPS_LISTED} more")
        ui.state_note(
            ui.status_chip(
                "gaps",
                f"Missing source data: {len(gaps)} session(s)",
                ui.tip(queries.DATA_GAP_NOTE, *listed),
            ),
            "",
        )
    ui.run_summary(
        [
            (
                "Total Return",
                _fmt(result["total_return"], "+.2%"),
                _tone(result["total_return"]),
                _TOTAL_RETURN,
            ),
            (
                f"Net P&L ({currency})" if currency else "Net P&L",
                _fmt(result["net_pnl"], "+,.0f"),
                _tone(result["net_pnl"]),
                _NET_PNL,
            ),
            ("Max Drawdown", _fmt(result["max_drawdown"], ".2%"), "", _MAX_DRAWDOWN),
            (
                "Period Sharpe",
                _fmt(risk["period_sharpe"], ".2f"),
                "",
                _SHARPE,
            ),
            (
                "Period Sortino",
                _fmt(risk["period_sortino"], ".2f"),
                "",
                _SORTINO,
            ),
            ("Trades", _fmt(kpi.get("trades"), "d"), "", _TRADES),
            ("Win Rate", _fmt(kpi.get("win_rate"), ".1%"), "", _WIN_RATE),
            (
                "Profit Factor",
                _fmt(kpi.get("profit_factor"), ".2f"),
                "",
                _PROFIT_FACTOR,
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
    cols[0].metric(f"Equity ({currency})" if currency else "Equity", _fmt(latest_equity, ",.2f"))
    cols[1].metric("Open Positions", len(positions))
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


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
def _history(selected: common.Selection) -> None:
    run_id, account_id = selected.run["run_id"], selected.account_id
    equity = common.history(queries.EQUITY, (run_id, account_id))
    events = common.history(queries.POSITION_EVENTS, (run_id, account_id))
    financing = common.history(queries.FINANCING_CASH_FLOWS, (run_id, account_id))
    curve = queries.with_drawdown(equity)
    gaps = queries.data_gaps(db.query(queries.RUN_DATA_GAPS, (run_id,)))

    _account_charts(curve, events, financing, run_id, account_id, gaps)


def _account_charts(
    equity: pd.DataFrame,
    events: pd.DataFrame,
    financing: pd.DataFrame,
    run_id: str,
    account_id: str | None,
    gaps: list[tuple[str, str]],
) -> None:
    """``equity`` carries the drawdown columns ``queries.with_drawdown`` adds."""
    if equity.empty:
        st.info("No equity points for this account.")
        return
    ui.section_header("Account Equity")
    charts.show(
        charts.equity_and_drawdown(equity, gaps),
        key=f"equity_{run_id}_{account_id}",
    )
    if len(equity) == queries.HISTORY_ROWS:
        st.caption(
            "Drawdown, here and in the results row, and Period Sharpe and Sortino are "
            "measured only within the rows shown, from their own peak."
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
