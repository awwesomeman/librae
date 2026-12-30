"""Open positions marked to market, the fills behind them, and price with fills."""

from __future__ import annotations

from dataclasses import replace

import pandas as pd
import streamlit as st

from librae.console import charts, common, db, queries, tz, ui
from librae.core.utils import interval_to_timedelta

_SNAPSHOT_COLUMNS = {
    "symbol": st.column_config.TextColumn("Symbol"),
    "side": st.column_config.TextColumn("Side"),
    "weight": st.column_config.NumberColumn(
        "Weight",
        format="%.2f%%",
        help=ui.help_tip(
            "Position value ÷ equity, negative when short",
            "Value: latest close × quantity × multiplier",
        ),
    ),
    "remaining_quantity": st.column_config.NumberColumn("Quantity"),
    "entry_price": st.column_config.NumberColumn("Entry price"),
    "market_price": st.column_config.NumberColumn(
        "Mark",
        help=ui.help_tip(
            "Price the position is valued at", "The close of this symbol's latest bar"
        ),
    ),
    "mtm_pnl": st.column_config.NumberColumn("Unrealized P&L", format="%+,.2f"),
    "mtm_return": st.column_config.NumberColumn("Unrealized return", format="%+.2f%%"),
    "initial_margin": st.column_config.NumberColumn(
        "Initial margin",
        format="%,.2f",
        help=ui.help_tip(
            "Initial margin required for the open quantity",
            "Valued at the last fill price and the margin rates then",
            "Margin call: account equity below total maintenance margin",
        ),
    ),
    "leverage": st.column_config.NumberColumn(
        "Leverage",
        format="%.2f",
        help=ui.help_tip(
            "Position notional ÷ its initial margin", "Notional: at the last fill price"
        ),
    ),
    "entry_at": st.column_config.DatetimeColumn(
        "Entered", width=tz.TABLE_WIDTH, format=tz.TABLE_FORMAT, timezone=tz.NAME
    ),
}

# Margin columns are left out of the table while no open position has a value for them.
_MARGIN_COLUMNS = ("initial_margin", "leverage")

_TRADE_COLUMNS = {
    "exit_at": st.column_config.DatetimeColumn(
        "Exit", width=tz.TABLE_WIDTH, format=tz.TABLE_FORMAT, timezone=tz.NAME
    ),
    "entry_at": st.column_config.DatetimeColumn(
        "Entry", width=tz.TABLE_WIDTH, format=tz.TABLE_FORMAT, timezone=tz.NAME
    ),
    "symbol": st.column_config.TextColumn("Symbol"),
    "side": st.column_config.TextColumn("Side"),
    "net_pnl": st.column_config.NumberColumn(
        "Net P&L",
        format="%+,.2f",
        help=ui.help_tip(
            "Profit or loss of the trade after costs",
            "Price P&L - commission, slippage and tax",
            "Plus financing paid or received while held",
        ),
    ),
    "net_return": st.column_config.NumberColumn(
        "Return",
        format="%+.2f%%",
        help=ui.help_tip(
            "Net P&L ÷ entry notional",
            "Entry notional: entry price × quantity × multiplier",
            "On notional, not on margin posted",
        ),
    ),
    "cumulative_pnl": st.column_config.NumberColumn(
        "Cumulative P&L",
        format="%+,.2f",
        help=ui.help_tip(
            "Running total of net P&L, oldest trade first", "Over the trades in this table"
        ),
    ),
    "periods_held": st.column_config.NumberColumn("Bars held"),
    "costs": st.column_config.NumberColumn(
        "Costs",
        format="%,.2f",
        help=ui.help_tip(
            "Commission, slippage and tax", "Entry and exit of this trade", "Financing not included"
        ),
    ),
}

# The fill, its price and what it realized lead; bookkeeping columns follow.
_EVENT_COLUMNS = {
    "ts": st.column_config.DatetimeColumn(
        "Time", width=tz.TABLE_WIDTH, format=tz.TABLE_FORMAT, timezone=tz.NAME
    ),
    "symbol": st.column_config.TextColumn("Symbol"),
    "event_type": st.column_config.TextColumn("Event"),
    "side": st.column_config.TextColumn("Side"),
    "fill_quantity": st.column_config.NumberColumn("Quantity"),
    "price": st.column_config.NumberColumn("Price"),
    "realized_pnl": st.column_config.NumberColumn("P&L", format="%+,.2f"),
    "net_return": st.column_config.NumberColumn(
        "Return",
        format="%+.2f%%",
        help=ui.help_tip(
            "This exit's P&L ÷ entry notional of the quantity closed",
            "P&L: after commission, slippage and tax",
            "Financing not included",
        ),
    ),
    "reason": st.column_config.TextColumn("Reason"),
    "remaining_quantity": st.column_config.NumberColumn("Position after"),
    "entry_price": st.column_config.NumberColumn("Average entry"),
    "cash_flow": st.column_config.NumberColumn(
        "Cash flow",
        format="%+,.2f",
        help=ui.help_tip(
            "Cash paid (-) or received (+) for this fill",
            "Spot: trade value paid or received, minus costs",
            "Futures and other contracts: costs, plus price P&L on exit",
        ),
    ),
    "cost": st.column_config.NumberColumn("Cost", format="%,.2f"),
    "group_id": st.column_config.TextColumn(
        "Group",
        help=ui.help_tip(
            "Legs placed together as one multi-leg order",
            "Same group and entry time: one trade in the counts",
        ),
    ),
    "periods_held": st.column_config.NumberColumn(
        "Bars held",
        help=ui.help_tip(
            "Bars the position was held, at this exit", "Blank on fills that open or add"
        ),
    ),
}

# One page size for every run's event table, as a reader's preference.
_EVENT_ROWS_KEY = "librae_positions_event_rows"

# Only these fills realize a result; open and add rows carry no holding time.
_EXIT_EVENTS = ("reduce", "close")


def _without_empty(table: pd.DataFrame, columns: tuple[str, ...]) -> pd.DataFrame:
    """The table without those of ``columns`` that hold no value in any row."""
    return table.drop(columns=[name for name in columns if table[name].isna().all()])


_PRICES = ("price", "entry_price", "market_price")
_QUANTITIES = ("fill_quantity", "remaining_quantity")


def _with_decimals(columns: dict[str, dict], table: pd.DataFrame) -> dict[str, dict]:
    """``columns`` with the prices and the quantities of ``table`` in the decimals they need."""
    formats = {}
    for names, form in ((_PRICES, ui.price_format), (_QUANTITIES, _quantity_format)):
        found = [name for name in names if name in table]
        formats |= dict.fromkeys(found, form(*(table[name] for name in found)))
    return columns | {
        name: columns[name] | {"type_config": columns[name]["type_config"] | {"format": form}}
        for name, form in formats.items()
    }


def _quantity_format(*columns: pd.Series) -> str:
    return ui.number_format(8, *columns)


def _in_percent(table: pd.DataFrame, *columns: str) -> pd.DataFrame:
    """The table with fractions in percent points, which a two-decimal format needs.

    Streamlit's own percent format drops trailing zeros, so a column's decimals differ.
    """
    return table.assign(**{name: table[name].astype(float) * 100 for name in columns})


def _events_table(events: pd.DataFrame) -> pd.DataFrame:
    """Fills newest first, as the Position events table shows them.

    Holding time and P&L are blank on fills that open
    or add, and a group column nothing fills is left out.
    """
    table = events.assign(cost=events["commission"] + events["slippage"] + events["tax"])
    table = table.sort_values("ts", ascending=False)[list(_EVENT_COLUMNS)]
    # In percent points as the engine writes it, and a number even where no fill has one.
    table["net_return"] = table["net_return"].astype(float)
    for name in ("periods_held", "realized_pnl"):
        value = pd.to_numeric(table[name], errors="coerce")
        table[name] = value.where(table["event_type"].isin(_EXIT_EVENTS))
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
        common.no_equity(selected.run)
        return
    _open_positions(selected.run, selected.account_id)
    _fills(selected)


@st.fragment(run_every=common.REFRESH_SECONDS)
@common.says_when_unread("The open positions")
def _open_positions(run: pd.Series, account_id: str) -> None:
    run_id = run["run_id"]
    latest = db.query(queries.LATEST_EQUITY, (run_id, account_id))
    marks = db.query(queries.LATEST_MARKS, (run_id,))
    snapshot = queries.position_snapshot(
        db.query(queries.OPEN_POSITIONS, (run_id, account_id)),
        marks,
        float(latest["equity"].iloc[0]) if not latest.empty else None,
    )
    of = "no open position" if snapshot.empty else "marked to the latest stored bar"
    # The results on Performance are of all the runs of its deployment.
    whose = ", this run only" if run["mode"] in ("sim", "live") else ""
    with st.container(key="librae_chart_of_positions"):
        ui.chart_head(
            "Open positions",
            ui.Headline(of=of + whose),
            explanation=_THIS_RUN if whose else "",
        )
        if snapshot.empty:
            return
        shown = _in_percent(_without_empty(snapshot, _MARGIN_COLUMNS), "weight", "mtm_return")
        st.dataframe(
            shown,
            column_config=_with_decimals(_SNAPSHOT_COLUMNS, shown),
            hide_index=True,
            placeholder="",
        )
        if snapshot["market_price"].isna().any():
            st.caption(
                f"A position without a mark has no stored bar. {common.missing_bars(run['mode'])}"
            )


def _held(run_id: str, account_id: str, symbol: str, marks: pd.DataFrame) -> pd.Series | None:
    """The account's open position in ``symbol``, marked to the latest stored bar, if any."""
    snapshot = queries.position_snapshot(
        db.query(queries.OPEN_POSITIONS, (run_id, account_id)), marks, None
    )
    held = snapshot[snapshot["symbol"] == symbol]
    return None if held.empty else held.iloc[0]


_THIS_RUN = ui.tip(
    "Everything on this page is of the run chosen under Run",
    "Performance: the results of its whole deployment",
)
_PRICE_AND_FILLS = ui.tip(
    "The run's fills on its price bars",
    "A row selected in Closed trades: that trade; clear it for the newest bars",
    "Drag to pan, scroll to zoom: a closer view loads finer bars",
    "Bars longer than the run's own are built from them; a fill sits on the bar that holds it",
)


def _subject(trade: pd.Series | None, held: pd.Series | None) -> ui.Headline:
    """What the price chart is of: the trade chosen in the table, else the open position."""
    if trade is not None:
        when = f"{tz.local(trade['entry_at']):%Y-%m-%d %H:%M}"
        return ui.Headline(
            f"{trade['net_return']:+.2%}", f"return of the {trade['side']} trade entered {when}"
        )
    if held is None:
        return ui.Headline()
    since = f"{held['side']} since {tz.local(held['entry_at']):%Y-%m-%d %H:%M}"
    if pd.isna(held["mtm_return"]):
        return ui.Headline(of=since)
    return ui.Headline(f"{held['mtm_return']:+.2%}", f"unrealized return, {since}")


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
@common.says_when_unread("The fills")
def _fills(selected: common.Selection) -> None:
    """The price chart, then the closed trades and the fills of the symbol chosen in its head."""
    run_id, account_id = selected.run["run_id"], selected.account_id
    with st.container(key="librae_chart_of_fills"):
        symbol, table, table_key, refused = _price_and_fills(selected)
    _closed_trades(symbol, table, table_key, refused)
    _position_events(run_id, account_id, symbol)


def _price_and_fills(
    selected: common.Selection,
) -> tuple[str | None, pd.DataFrame, str, ValueError | None]:
    """The price chart with its fills.

    Returns the symbol chosen, its closed trades, the key of their table, whose selected row the
    chart follows, and why they cannot be built, if so.
    """
    run_id, account_id = selected.run["run_id"], selected.account_id
    events = common.history(queries.POSITION_EVENTS, (run_id, account_id))
    financing = common.history(queries.FINANCING_CASH_FLOWS, (run_id, account_id))
    # Of the positions taken over from the run this one continues.
    account = (run_id, account_id, account_id)
    carried = (
        db.query(queries.CARRIED_EVENTS, account),
        db.query(queries.CARRIED_FINANCING, account),
    )
    try:
        trades, refused = queries.trade_list(events, financing, carried), None
    except ValueError as exc:
        trades, refused = queries.trade_list(events.iloc[:0], financing.iloc[:0]), exc

    timeframe = selected.run["timeframe"]
    # One read names the symbols with bars and their newest bar, so the two cannot disagree.
    marks = db.query(queries.LATEST_MARKS, (run_id,))
    bar_symbols = marks["symbol"].tolist()
    # A run can fill a symbol it stored no bars for, so the events name symbols too.
    fill_symbols = events["symbol"].dropna().unique().tolist() if not events.empty else []
    symbols = sorted({*bar_symbols, *fill_symbols})
    symbol_key = f"librae_positions_symbol_{run_id}"
    symbol = st.session_state.get(symbol_key)
    if symbol not in symbols:
        symbol = symbols[0] if symbols else None
    # A strategy that trades once a day on minute bars reads on hourly ones.
    entries = _fills_of(events, symbol)
    entries = entries.loc[entries["event_type"] == "open", "ts"] if not entries.empty else None
    auto = (
        queries.trade_resolution(timeframe, entries) if entries is not None else None
    ) or timeframe
    bars_key = f"librae_positions_bars_{run_id}"
    resolution = common.chosen_resolution(bars_key, auto)

    own = _trades_of(trades, symbol)
    table = own.assign(costs=own["commission"] + own["slippage"] + own["tax"])[list(_TRADE_COLUMNS)]
    # The table sits below the chart, so its selection is read from state before the chart draws.
    # Selections are row positions, so a new closed trade must drop them rather than move them.
    table_key = f"librae_positions_trades_{run_id}_{account_id}_{symbol}_{len(table)}"
    trade = _chosen_trade(table_key, table)

    # A chosen trade is the subject, so the open position matters only on the latest view.
    stored = symbol in bar_symbols
    held = _held(run_id, account_id, symbol, marks) if stored and trade is None else None

    def choices() -> None:
        # The symbol scopes this chart and the two tables below it, not Open positions above.
        if len(symbols) > 1:
            with st.container(
                horizontal=True, vertical_alignment="center", gap="medium", width="content"
            ):
                ui.control_label("Symbol")
                st.selectbox(
                    "Symbol", symbols, key=symbol_key, label_visibility="collapsed", width=160
                )
        common.resolution_control(bars_key, queries.resolution_options(timeframe), auto)

    headline = _subject(trade, held)
    if len(symbols) == 1:
        headline = replace(headline, facts=(("Symbol", symbol),))
    ui.chart_head(
        "Price and fills",
        headline,
        explanation=_PRICE_AND_FILLS,
        key="fills",
        beside=choices,
    )
    if not stored:
        what = "This run stored no bars" if symbol is None else f"{symbol} has no stored bars"
        st.info(f"{what}. {common.missing_bars(selected.run['mode'])}")
        return symbol, table, table_key, refused
    newest = marks.loc[marks["symbol"] == symbol, "ts"].max()
    chosen = st.session_state.get(bars_key)
    override = None if chosen in (None, common.AUTO) else chosen
    # Reduces and the final close of one position share an entry time, so the exit is part
    # of the key: each trade gets its own chart and is fitted to the view. One chart per
    # Bars choice too; zooming keeps it and reads the span in view.
    subject = "latest" if trade is None else f"{trade['entry_at']}_{trade['exit_at']}"
    key = f"fills_{run_id}_{account_id}_{symbol}_{subject}_{chosen or common.AUTO}"
    request = st.session_state.get(key)
    view = charts.requested_view(request)
    oldest = db.query(queries.FIRST_BAR, (run_id, symbol))
    bounds = (
        None if oldest.empty else pd.Timestamp(oldest["ts"].iloc[0]),
        newest + interval_to_timedelta(timeframe),
    )
    if view is None:
        start, end = queries.price_window(
            timeframe,
            resolution,
            newest,
            None if trade is None else (trade["entry_at"], trade["exit_at"]),
            None if held is None else held["entry_at"],
        )
    else:
        resolution, start, end = queries.view_window(
            timeframe, view, override, bounds, source_bars=True
        )
    if resolution == timeframe:
        bars = common.history(queries.RUN_BARS_BETWEEN, (run_id, symbol, start, end))
    else:
        bars = db.query(
            queries.RUN_BARS_BUCKETS,
            (
                queries.bucket_seconds(resolution),
                queries.BUCKET_ORIGIN,
                run_id,
                symbol,
                start,
                end,
            ),
        )
    if bars.empty:
        st.info(f"No stored bars for {symbol} in this window.")
    else:
        step = interval_to_timedelta(resolution)
        fills = queries.with_carried(carried[0], events)
        markers = queries.fill_markers(_fills_of(fills, symbol))
        # Fills before the first bar stay: the chart drops their markers but needs them
        # to know what was held when the window opens.
        markers = markers[markers["ts"] < bars["ts"].max() + step]
        line = None
        if held is not None:
            line = charts.open_position(
                held["side"],
                held["remaining_quantity"],
                held["entry_price"],
                held["mtm_pnl"],
                held["entry_at"],
            )
        spec = charts.candles_with_markers(bars, markers, fit_all=trade is not None, position=line)
        finer = None if override else queries.finer_below(timeframe, resolution, source_bars=True)
        charts.show(
            charts.zoomable(spec, resolution, bounds, finer_below=finer, request=request),
            key=key,
        )
    return symbol, table, table_key, refused


def _closed_trades(
    symbol: str | None, table: pd.DataFrame, table_key: str, refused: ValueError | None
) -> None:
    with st.container(key="librae_chart_of_trades"):
        if refused is not None:
            ui.chart_head("Closed trades")
            st.error(queries.trades_refused(refused))
            return
        if table.empty:
            ui.chart_head("Closed trades", ui.Headline(of="no closed trades"))
            return
        ui.chart_head(
            "Closed trades",
            ui.Headline(of=f"{symbol}, newest first" if symbol else "newest first"),
            explanation=ui.tip("Select a row to chart that trade under Price and fills"),
        )
        st.dataframe(
            _in_percent(table, "net_return"),
            column_config=_TRADE_COLUMNS,
            hide_index=True,
            placeholder="",
            key=table_key,
            on_select="rerun",
            selection_mode="single-row",
        )


def _position_events(run_id: str, account_id: str, symbol: str | None) -> None:
    params = (run_id, account_id, symbol)
    total = 0
    if symbol is not None:
        total = int(db.query(queries.POSITION_EVENT_COUNT, params)["events"].iloc[0])
    with st.container(key="librae_chart_of_events"):
        ui.chart_head(
            "Position events", ui.Headline(of=f"{symbol}, newest first" if total else "no fills")
        )
        if total:
            with st.container(key="librae_event_page"):
                _event_page(params, total)


def _event_page(params: tuple[str, str, str], total: int) -> None:
    """One page of the symbol's fills, newest first, read from the database page by page."""
    run_id, account_id, symbol = params
    page_key = f"librae_positions_event_page_{run_id}_{account_id}"
    # Another symbol's table starts on its first page.
    if st.session_state.get(f"{page_key}_symbol") != symbol:
        st.session_state[f"{page_key}_symbol"] = symbol
        st.session_state[page_key] = 1
    with st.container(
        horizontal=True, vertical_alignment="center", gap="medium", key="librae_event_pages"
    ):
        ui.control_label("Rows")
        st.session_state.setdefault(_EVENT_ROWS_KEY, queries.EVENT_PAGE_SIZES[1])
        size = st.segmented_control(
            "Rows per page",
            queries.EVENT_PAGE_SIZES,
            key=_EVENT_ROWS_KEY,
            required=True,
            label_visibility="collapsed",
        )
        pages = -(-total // size)
        # A page past the end, after a larger page size, falls back to the last one.
        st.session_state[page_key] = min(st.session_state.get(page_key, 1), pages)
        ui.control_label("Page")
        page = st.number_input(
            "Page",
            min_value=1,
            max_value=pages,
            step=1,
            key=page_key,
            label_visibility="collapsed",
            width=120,
        )
        first = (page - 1) * size
        ui.control_note(f"{first + 1:,}–{min(first + size, total):,} of {total:,}")
    table = _events_table(db.query(queries.POSITION_EVENT_PAGE, (*params, size, first)))
    st.dataframe(
        table,
        column_config=_with_decimals(_EVENT_COLUMNS, table),
        hide_index=True,
        placeholder="",
    )
