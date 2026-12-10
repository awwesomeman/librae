"""Every run's latest account state: what is running, and where each account stands."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from librae.console import common, db, queries, tz, ui

_SHOWN_KEY = "librae_runs_shown"
_ACCOUNTS_KEY = "librae_runs_accounts_shown"
_CLICK_KEY = "librae_strategy_click"

_COLUMNS = {
    "strategy_name": st.column_config.TextColumn("Strategy"),
    "status": st.column_config.TextColumn(
        "Status",
        help="The same state as the strategy header: Running; Market closed, alive and "
        "waiting for its market to open; Stalled, the engine stopped reporting without "
        "recording a shutdown, or its data is overdue; Stopped, the engine recorded a "
        "shutdown; Halted, the checkpoint says so; Bankrupt, equity is gone. "
        "Not Polling is a backtest.",
    ),
    "mode": st.column_config.TextColumn("Mode"),
    "version": st.column_config.TextColumn(
        "Version",
        help="The first characters of the strategy version: the code revision and the "
        "strategy's settings, without mode, date range, data source, broker or account. "
        "Runs of a strategy with the same code show the same version, in any mode. "
        "Unversioned = no code revision was recorded for the run.",
    ),
    "freshness": st.column_config.TextColumn(
        "Data Freshness",
        help="Latest stored bar against its market's calendar: Current = the next bar is "
        "not yet due, or arrived within three check intervals of its close; Delayed = "
        "overdue while the market is open; Historical = backtest or stopped run, no live freshness check; "
        "No Data = no equity recorded.",
    ),
    "account_id": st.column_config.TextColumn("Account"),
    "currency": st.column_config.TextColumn("Currency"),
    "equity": st.column_config.NumberColumn("Equity", format="%.2f"),
    "gross_exposure": st.column_config.NumberColumn(
        "Gross Exposure",
        format="percent",
        help="Long and short position values added together, as a share of equity.",
    ),
    "net_exposure": st.column_config.NumberColumn(
        "Net Exposure",
        format="percent",
        help="Long position values minus short ones, as a share of equity.",
    ),
    "concentration": st.column_config.NumberColumn(
        "Concentration",
        format="percent",
        help="The largest single position's value, as a share of equity.",
    ),
    "open_positions": st.column_config.NumberColumn("Open Positions"),
    "last_equity_at": st.column_config.DatetimeColumn(
        "Last Equity",
        format=tz.TABLE_FORMAT,
        timezone=tz.NAME,
        help="Time of the account's latest equity point.",
    ),
    "last_heartbeat_at": st.column_config.DatetimeColumn(
        "Updated",
        format=tz.TABLE_FORMAT,
        timezone=tz.NAME,
        help="When the run last reported; a run with no update for three check intervals is "
        "Stalled, unless it recorded a clean stop, which makes it Stopped.",
    ),
    "run_id": st.column_config.TextColumn("Run ID"),
}


def render() -> None:
    ui.page_topline("Overview")
    ui.page_title(
        "Overview",
        "Monitor strategy runs and accounts. Open a strategy to inspect its performance and activity.",
    )
    _overview()


@st.fragment(run_every=common.REFRESH_SECONDS)
def _overview() -> None:
    overview = db.query(queries.ACCOUNT_OVERVIEW, (queries.RECENT_RUNS,))
    marks = db.query(queries.RECENT_MARKS, (queries.RECENT_RUNS,))
    if overview.empty:
        st.info("No runs recorded yet. Saved strategy runs and signal analyses appear here.")
        return
    table = queries.with_health(overview, marks, common.now())
    cols = st.columns(4)
    cols[0].metric(
        "Runs",
        table["run_id"].nunique(),
        help=f"The latest {queries.RECENT_RUNS} recorded runs, including runs without account data.",
    )
    cols[1].metric(
        "Running",
        table.loc[table["status"].isin(["running", "closed"]), "run_id"].nunique(),
        help="Runs that are reporting; a run waiting for its market to open counts.",
    )
    attention = table["status"].isin(["stalled", "halted", "bankrupt"]) | table["behind"]
    cols[2].metric(
        "Needs Attention",
        table.loc[attention, "run_id"].nunique(),
        help="Runs that are Stalled, Halted or Bankrupt, or have overdue data while their market is open.",
    )
    cols[3].metric(
        "Accounts",
        table["account_id"].nunique(),
        help="Distinct account IDs among these runs; balances are not combined.",
    )
    ui.section_header("Run Directory", f"Latest {queries.RECENT_RUNS} runs · Open a strategy name")
    table = queries.directory_order(table)
    table["freshness"] = [freshness_label(row) for _, row in table.iterrows()]
    table["version"] = table["strategy_version"].map(queries.version_label)
    st.session_state[_SHOWN_KEY] = table["run_id"].tolist()
    st.session_state[_ACCOUNTS_KEY] = (
        table["account_id"].where(table["account_id"].notna(), None).tolist()
    )
    st.dataframe(
        table[list(_COLUMNS)].assign(
            status=table["status"].map(lambda status: ui.STATE_LABELS.get(status, "Not Polling")),
            mode=table["mode"].str.title(),
        ),
        column_config={
            **_COLUMNS,
            "strategy_name": st.column_config.ButtonColumn(
                "Strategy",
                type="tertiary",
                alignment="left",
                width="medium",
                pinned=True,
                help="Open this run and account in Strategy.",
                on_click=_apply_click,
                key=_CLICK_KEY,
            ),
        },
        hide_index=True,
        key="librae_run_directory",
    )
    if common.run_requested():
        st.rerun()  # inside a fragment this reruns the whole app, so the sidebar redraws
    common.as_of(overview["last_equity_at"].max())


def clicked_run(row: int | None, shown: list[str]) -> str | None:
    """Resolve a name click against the exact rows displayed, including after sorting."""
    if row is not None and 0 <= row < len(shown):
        return shown[row]
    return None


def freshness_label(row: pd.Series) -> str:
    """Describe a run's data freshness without treating missing data as current."""
    if pd.isna(row["last_equity_at"]):
        return "No Data"
    if row["mode"] == "backtest" or queries.is_stopped(
        row.get("stopped_at"), row["last_heartbeat_at"]
    ):
        return "Historical"
    return "Delayed" if row["behind"] else "Current"


def _apply_click() -> None:
    """Button clicks are transient; no row selection survives a refresh."""
    click = st.session_state.get(_CLICK_KEY)
    if click is None:
        return
    row = click["row"]
    run_id = clicked_run(row, st.session_state.get(_SHOWN_KEY, []))
    if run_id is not None:
        accounts = st.session_state.get(_ACCOUNTS_KEY, [])
        common.request_run(run_id, accounts[row] if row < len(accounts) else None)
