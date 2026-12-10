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
        help=ui.help_tip(
            "The run state, as in the strategy header",
            "Stalled: no report, or data overdue",
            "Market closed: alive, waiting to open",
            "Not Polling: a backtest",
        ),
    ),
    "mode": st.column_config.TextColumn("Mode"),
    "version": st.column_config.TextColumn(
        "Version",
        help=ui.help_tip(
            "First characters of the strategy version",
            "Same version: same code and settings",
            "Unversioned: no version recorded",
        ),
    ),
    "freshness": st.column_config.TextColumn(
        "Data Freshness",
        help=ui.help_tip(
            "Latest stored bar against its market's calendar",
            "Current: next bar not due, or on time",
            "Delayed: overdue while the market is open",
            "Historical: backtest or stopped; No Data: no equity",
        ),
    ),
    "account_id": st.column_config.TextColumn("Account"),
    "currency": st.column_config.TextColumn("Currency"),
    "equity": st.column_config.NumberColumn("Equity", format="%.2f"),
    "gross_exposure": st.column_config.NumberColumn(
        "Gross Exposure",
        format="percent",
        help="Long plus short position values, over equity",
    ),
    "net_exposure": st.column_config.NumberColumn(
        "Net Exposure",
        format="percent",
        help="Long minus short position values, over equity",
    ),
    "concentration": st.column_config.NumberColumn(
        "Concentration",
        format="percent",
        help="Largest single position's value, over equity",
    ),
    "open_positions": st.column_config.NumberColumn("Open Positions"),
    "last_equity_at": st.column_config.DatetimeColumn(
        "Last Equity",
        format=tz.TABLE_FORMAT,
        timezone=tz.NAME,
        help="Time of the account's latest equity point",
    ),
    "last_heartbeat_at": st.column_config.DatetimeColumn(
        "Updated",
        format=tz.TABLE_FORMAT,
        timezone=tz.NAME,
        help=ui.help_tip(
            "When the run last reported",
            "Stalled: no update for three check intervals",
            "Stopped: a recorded clean stop",
        ),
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
        help=ui.help_tip(
            f"The latest {queries.RECENT_RUNS} recorded runs", "Includes: runs without account data"
        ),
    )
    cols[1].metric(
        "Running",
        table.loc[table["status"].isin(["running", "closed"]), "run_id"].nunique(),
        help=ui.help_tip(
            "Runs that are reporting", "Includes: runs waiting for their market to open"
        ),
    )
    attention = table["status"].isin(["stalled", "halted", "bankrupt"]) | table["behind"]
    cols[2].metric(
        "Needs Attention",
        table.loc[attention, "run_id"].nunique(),
        help=ui.help_tip(
            "Runs that need a look",
            "Stalled, Halted or Bankrupt",
            "Overdue data while the market is open",
        ),
    )
    cols[3].metric(
        "Accounts",
        table["account_id"].nunique(),
        help=ui.help_tip("Distinct account IDs among these runs", "Balances: not combined"),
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
                help="Open this run and account in Strategy",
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
