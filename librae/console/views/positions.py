"""Open positions marked to market, the fills behind them, and price with fills."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from librae.console import charts, common, db, queries, tz, ui
from librae.core.utils import interval_to_timedelta

_SNAPSHOT_COLUMNS = {
    "symbol": st.column_config.TextColumn("Symbol"),
    "side": st.column_config.TextColumn("Side"),
    "weight": st.column_config.NumberColumn(
        "Weight", format="percent", help="Signed notional as a share of equity."
    ),
    "remaining_quantity": st.column_config.NumberColumn("Quantity", format="%.4f"),
    "entry_price": st.column_config.NumberColumn("Entry price", format="%.4f"),
    "market_price": st.column_config.NumberColumn(
        "Mark", format="%.4f", help="Close of the run's latest stored bar."
    ),
    "mtm_pnl": st.column_config.NumberColumn("Unrealized P&L", format="%.2f"),
    "mtm_return": st.column_config.NumberColumn("Unrealized return", format="percent"),
    "initial_margin": st.column_config.NumberColumn(
        "Initial margin",
        format="%.2f",
        help="Initial margin of the quantity still open, at its last fill's price under "
        "the margin terms then in force: what equity must cover, not cash set aside. "
        "The account is called when equity falls below maintenance margin.",
    ),
    "leverage": st.column_config.NumberColumn(
        "Leverage",
        format="%.2f",
        help="Notional of the quantity still open at its last fill's price, over its "
        "initial margin.",
    ),
    "entry_at": st.column_config.DatetimeColumn(
        "Entered", format=tz.TABLE_FORMAT, timezone=tz.NAME
    ),
}

# Margin columns are left out of the table while no open position has a value for them.
_MARGIN_COLUMNS = ("initial_margin", "leverage")

_TRADE_COLUMNS = {
    "exit_at": st.column_config.DatetimeColumn("Exit", format=tz.TABLE_FORMAT, timezone=tz.NAME),
    "entry_at": st.column_config.DatetimeColumn("Entry", format=tz.TABLE_FORMAT, timezone=tz.NAME),
    "symbol": st.column_config.TextColumn("Symbol"),
    "side": st.column_config.TextColumn("Side"),
    "net_pnl": st.column_config.NumberColumn(
        "Net P&L", format="%+.2f", help="Financing and costs included."
    ),
    "net_return": st.column_config.NumberColumn(
        "Return", format="percent", help="Net P&L over entry notional."
    ),
    "cumulative_pnl": st.column_config.NumberColumn(
        "Cumulative P&L", format="%+.2f", help="Net P&L of this and every earlier trade shown."
    ),
    "periods_held": st.column_config.NumberColumn("Bars held"),
    "costs": st.column_config.NumberColumn(
        "Costs", format="%.2f", help="Commission, slippage and tax, entry and exit."
    ),
}

# The fill, its price and what it realized lead; bookkeeping columns follow.
_EVENT_COLUMNS = {
    "ts": st.column_config.DatetimeColumn("Time", format=tz.TABLE_FORMAT, timezone=tz.NAME),
    "symbol": st.column_config.TextColumn("Symbol"),
    "event_type": st.column_config.TextColumn("Event"),
    "side": st.column_config.TextColumn("Side"),
    "fill_quantity": st.column_config.NumberColumn("Quantity", format="%.4f"),
    "price": st.column_config.NumberColumn("Price", format="%.4f"),
    "realized_pnl": st.column_config.NumberColumn("P&L", format="%+.2f"),
    "net_return": st.column_config.NumberColumn(
        "Return",
        format="percent",
        help="Net P&L over the entry notional of the quantity closed.",
    ),
    "reason": st.column_config.TextColumn("Reason"),
    "remaining_quantity": st.column_config.NumberColumn("Position after", format="%.4f"),
    "entry_price": st.column_config.NumberColumn("Avg entry", format="%.4f"),
    "cash_flow": st.column_config.NumberColumn(
        "Cash flow",
        format="%.2f",
        help="What this fill moved in the account's wallet balance, net of its costs. "
        "Spot: buying pays the notional; selling, or selling short, receives it. "
        "Contracts: only the costs, plus the gross P&L a reduce or close realizes.",
    ),
    "cost": st.column_config.NumberColumn("Cost", format="%.2f"),
    "group_id": st.column_config.TextColumn(
        "Group", help="Fills sharing a group were placed together as one multi-leg order."
    ),
    "periods_held": st.column_config.NumberColumn(
        "Bars held", help="Bars the position was held when it was reduced or closed."
    ),
}

# Only these fills realize a result; open and add rows carry no holding time.
_EXIT_EVENTS = ("reduce", "close")


def _without_empty(table: pd.DataFrame, columns: tuple[str, ...]) -> pd.DataFrame:
    """The table without those of ``columns`` that hold no value in any row."""
    return table.drop(columns=[name for name in columns if table[name].isna().all()])


def _events_table(events: pd.DataFrame) -> pd.DataFrame:
    """Fills newest first, as the Position Events table shows them.

    The engine writes the return column in percent; the table shows it as a
    fraction, like Closed Trades. Holding time is blank on fills that open
    or add, and a group column nothing fills is left out.
    """
    table = events.assign(cost=events["commission"] + events["slippage"] + events["tax"])
    table = table.sort_values("ts", ascending=False)[list(_EVENT_COLUMNS)]
    table["net_return"] = table["net_return"].astype(float) / 100
    held = pd.to_numeric(table["periods_held"], errors="coerce")
    table["periods_held"] = held.where(table["event_type"].isin(_EXIT_EVENTS))
    return _without_empty(table, ("group_id",))


def _trades_of(trades: pd.DataFrame, symbol: str | None) -> pd.DataFrame:
    """One symbol's closed trades, a hedge's joined symbols counting for each leg, newest first."""
    if symbol is not None and not trades.empty:
        legs = trades["symbol"].fillna("").str.split(" / ")
        trades = trades[legs.map(lambda names: symbol in names)]
    return trades.assign(cumulative_pnl=trades["net_pnl"].astype(float).cumsum()).iloc[::-1]


def _fills_of(events: pd.DataFrame, symbol: str | None) -> pd.DataFrame:
    """One symbol's fills; every fill when the run has no symbol to filter by."""
    return events if symbol is None or events.empty else events[events["symbol"] == symbol]


def _chosen_trade(key: str, table: pd.DataFrame) -> pd.Series | None:
    """The row selected in the closed-trades table, read before the table is drawn below the chart."""
    state = st.session_state.get(key)
    rows = state["selection"]["rows"] if state else []
    return table.iloc[rows[0]] if rows and rows[0] < len(table) else None


def render(selected: common.Selection) -> None:
    if selected.account_id is None:
        st.info("This run has not written an equity curve yet.")
        return
    _open_positions(selected.run["run_id"], selected.account_id, selected.run["mode"])
    _fills(selected)


@st.fragment(run_every=common.REFRESH_SECONDS)
def _open_positions(run_id: str, account_id: str, mode: str) -> None:
    latest = db.query(queries.LATEST_EQUITY, (run_id, account_id))
    marks = db.query(queries.LATEST_MARKS, (run_id,))
    snapshot = queries.position_snapshot(
        db.query(queries.OPEN_POSITIONS, (run_id, account_id)),
        marks,
        float(latest["equity"].iloc[0]) if not latest.empty else None,
    )
    ui.section_header("Open Positions", "Marked to the latest stored bar")
    if snapshot.empty:
        st.info("Flat: no open position.")
    else:
        shown = _without_empty(snapshot, _MARGIN_COLUMNS)
        st.dataframe(shown, column_config=_SNAPSHOT_COLUMNS, hide_index=True)
        if snapshot["market_price"].isna().any():
            st.caption(f"A position without a mark has no stored bar. {common.missing_bars(mode)}")


def _held(run_id: str, account_id: str, symbol: str, marks: pd.DataFrame) -> pd.Series | None:
    """The account's open position in ``symbol``, marked to the latest stored bar, if any."""
    snapshot = queries.position_snapshot(
        db.query(queries.OPEN_POSITIONS, (run_id, account_id)), marks, None
    )
    held = snapshot[snapshot["symbol"] == symbol]
    return None if held.empty else held.iloc[0]


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
def _fills(selected: common.Selection) -> None:
    run_id, account_id = selected.run["run_id"], selected.account_id
    events = common.history(queries.POSITION_EVENTS, (run_id, account_id))
    financing = common.history(queries.FINANCING_CASH_FLOWS, (run_id, account_id))
    trades = queries.trade_list(events, financing)

    # One read names the symbols with bars and their newest bar, so the two cannot disagree.
    marks = db.query(queries.LATEST_MARKS, (run_id,))
    bar_symbols = marks["symbol"].tolist()
    # A run can fill a symbol it stored no bars for, so the events name symbols too.
    fill_symbols = events["symbol"].dropna().unique().tolist() if not events.empty else []
    symbols = sorted({*bar_symbols, *fill_symbols})
    symbol = symbols[0] if symbols else None
    # The symbol scopes this heading and the two tables below it, not Open Positions above.
    with st.container(
        horizontal=True, vertical_alignment="center", gap="medium", key="librae_fills_head"
    ):
        ui.section_header("Price And Fills", inline=True)
        if len(symbols) > 1:
            ui.control_label("Symbol")
            symbol = st.selectbox(
                "Symbol",
                symbols,
                key=f"librae_positions_symbol_{run_id}",
                label_visibility="collapsed",
                width=200,
            )
        elif symbol is not None:
            ui.field("Symbol", symbol)

    own = _trades_of(trades, symbol)
    table = own.assign(costs=own["commission"] + own["slippage"] + own["tax"])[list(_TRADE_COLUMNS)]
    # The table sits below the chart, so its selection is read from state before the chart draws.
    # Selections are row positions, so a new closed trade must drop them rather than move them.
    table_key = f"librae_positions_trades_{run_id}_{account_id}_{symbol}_{len(table)}"
    trade = _chosen_trade(table_key, table)

    if symbol not in bar_symbols:
        what = "This run stored no bars" if symbol is None else f"{symbol} has no stored bars"
        st.info(f"{what}. {common.missing_bars(selected.run['mode'])}")
    else:
        # A chosen trade is the subject, so the open position matters only on the latest view.
        held = None if trade is not None else _held(run_id, account_id, symbol, marks)
        start, end = queries.bar_window(
            selected.run["timeframe"],
            marks.loc[marks["symbol"] == symbol, "ts"].max(),
            None if trade is None else (trade["entry_at"], trade["exit_at"]),
            None if held is None else held["entry_at"],
        )
        bars = common.history(queries.RUN_BARS_BETWEEN, (run_id, symbol, start, end))
        if bars.empty:
            st.info(f"No stored bars for {symbol} in this window.")
        else:
            step = interval_to_timedelta(selected.run["timeframe"])
            markers = queries.fill_markers(_fills_of(events, symbol))
            markers = markers[
                (markers["ts"] >= bars["ts"].min()) & (markers["ts"] < bars["ts"].max() + step)
            ]
            # Reduces and the final close of one position share an entry time, so the exit
            # is part of the key: each trade gets its own chart and is fitted to the view.
            span = "latest" if trade is None else f"{trade['entry_at']}_{trade['exit_at']}"
            line = None
            if held is not None:
                line = charts.open_position(
                    held["side"],
                    held["remaining_quantity"],
                    held["entry_price"],
                    held["mtm_pnl"],
                    held["entry_at"],
                )
            charts.show(
                charts.candles_with_markers(
                    bars, markers, fit_all=trade is not None, position=line
                ),
                key=f"fills_{run_id}_{account_id}_{symbol}_{span}",
            )

    ui.section_header(
        "Closed Trades",
        f"{symbol + ' · ' if symbol else ''}Newest first; select a row to chart that trade",
    )
    if table.empty:
        st.info("No closed trades yet.")
    else:
        st.dataframe(
            table,
            column_config=_TRADE_COLUMNS,
            hide_index=True,
            key=table_key,
            on_select="rerun",
            selection_mode="single-row",
        )

    ui.section_header("Position Events", symbol or "")
    shown = _fills_of(events, symbol)
    if shown.empty:
        st.info(f"No fills recorded for {symbol or 'this account'}.")
        return
    st.dataframe(
        _events_table(shown),
        column_config=_EVENT_COLUMNS,
        hide_index=True,
    )
