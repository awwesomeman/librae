"""Every run's latest account state: what is running, and where each account stands."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from librae.console import common, db, queries, tz, ui

_SHOWN_KEY = "librae_runs_shown"
_ACCOUNTS_KEY = "librae_runs_accounts_shown"
_CLICK_KEY = "librae_strategy_click"
_SCOPE_KEY = "librae_runs_scope"
LATEST, ALL = "Latest", "All"
_LATEST_SET = "the newest run of each strategy and mode"
_ALL_SET = f"the latest {queries.RECENT_RUNS} runs recorded"
_DEPLOYMENT = "the whole deployment, across its runs"
_NO_DEPLOYMENT = "no full deployment history for the run, or unchainable runs"
_RUN_ALONE = "Sim and live: starts over at each redeployment, unlike the Strategy page's"

_COLUMNS = {
    "strategy_name": st.column_config.TextColumn("Strategy"),
    "mode": st.column_config.TextColumn("Mode"),
    "status": st.column_config.TextColumn(
        "Status",
        help=ui.help_tip(
            "Run state, the same as in the strategy header",
            "Stalled: no report for 3 check intervals, or data late",
            "Market closed: running, waiting for the open",
            "Finished: a backtest",
        ),
    ),
    # Percent figures are stored in percent points so the KPIs' signed format applies.
    "return_pct": st.column_config.NumberColumn(
        "Return",
        format="%+.2f%%",
        help=ui.help_tip(
            "Return, as Total return on the Strategy page",
            f"Sim and live: {_DEPLOYMENT}",
            f"Sim and live blank: {_NO_DEPLOYMENT}",
            "Backtest: latest equity ÷ initial cash − 1",
        ),
    ),
    "max_drawdown_pct": st.column_config.NumberColumn(
        "Max drawdown",
        format="%.2f%%",
        help=ui.help_tip(
            "Largest fall from a previous high, as on the Strategy page",
            "Over every equity point, unrealized P&L included",
            f"Sim and live: {_DEPLOYMENT}, on starting capital + P&L so far",
            f"Sim and live blank: {_NO_DEPLOYMENT}",
        ),
    ),
    "since": st.column_config.DatetimeColumn(
        "Since",
        width=tz.DATE_WIDTH,
        format=tz.DATE_FORMAT,
        timezone=tz.NAME,
        help=ui.help_tip(
            "Start of what Return, Max drawdown and Equity cover",
            "Sim and live: when the deployment's first run started",
            f"Sim and live blank: {_NO_DEPLOYMENT}",
            "Backtest: the first bar of its data",
        ),
    ),
    "equity_text": st.column_config.TextColumn(
        "Equity",
        alignment="right",
        help=ui.help_tip(
            "Equity, in the account's currency",
            "Sim and live: starting capital + the whole deployment's net P&L, as on the "
            "Strategy page",
            f"Sim and live blank: {_NO_DEPLOYMENT}",
            "Backtest: the run's latest equity",
        ),
    ),
    "positions": st.column_config.NumberColumn(
        "Positions",
        format="%d",
        help=ui.help_tip(
            "Open positions at the latest equity point",
            "Fills up to the end of its bar; a newer live fill shows under Positions first",
            "Blank: no equity yet",
        ),
    ),
    "freshness": st.column_config.TextColumn(
        "Data",
        help=ui.help_tip(
            "Whether the latest price bar arrived on time",
            "Current: on time, or the market is closed",
            "Delayed: next bar overdue while the market is open",
            "Historical: backtest or stopped run; No data: no equity yet",
        ),
    ),
    "last_heartbeat_at": st.column_config.DatetimeColumn(
        "Updated",
        width=tz.TABLE_WIDTH,
        format=tz.TABLE_FORMAT,
        timezone=tz.NAME,
        help=ui.help_tip(
            "When the run last reported in",
            "Stalled: no report for 3 check intervals",
            "Blank for a backtest, which does not report",
        ),
    ),
    "version": st.column_config.TextColumn(
        "Version",
        help=ui.help_tip(
            "Short ID of the strategy's code and settings",
            "Same ID: same code image and strategy settings",
            "Ignores mode, dates, data source, broker and account",
            "Unversioned: no version recorded",
        ),
    ),
}
# The All view's: a row is one run, so its results are that run's alone, and are named so: the
# same run can show others in the Latest view.
_RUN_COLUMNS = _COLUMNS | {
    "return_pct": st.column_config.NumberColumn(
        "Run return",
        format="%+.2f%%",
        help=ui.help_tip(
            "This run's own return",
            "Latest equity ÷ the run's first equity − 1",
            _RUN_ALONE,
        ),
    ),
    "max_drawdown_pct": st.column_config.NumberColumn(
        "Run drawdown",
        format="%.2f%%",
        help=ui.help_tip(
            "This run's own largest fall from a previous high",
            "Over every equity point, unrealized P&L included",
            "Sim and live blank: the run is older than the deployment history read",
            _RUN_ALONE,
        ),
    ),
    "since": st.column_config.DatetimeColumn(
        "Run start",
        width=tz.DATE_WIDTH,
        format=tz.DATE_FORMAT,
        timezone=tz.NAME,
        help=ui.help_tip("When this run started", "Backtest: the first bar of its data"),
    ),
    "equity_text": st.column_config.TextColumn(
        "Run equity",
        alignment="right",
        help=ui.help_tip(
            "This run's own latest equity, in the account's currency",
            "Cash plus open positions at the latest close",
            "Sim and live: can start over at a redeployment, unlike the Strategy page's",
        ),
    ),
}


def render() -> None:
    ui.page_topline("Overview")
    ui.page_title(
        "Overview",
        "Where each strategy stands. Click its name to open it.",
    )
    _overview()


@st.fragment(run_every=common.REFRESH_SECONDS)
@common.says_when_unread("The runs")
def _overview() -> None:
    # The choice is drawn above the table but read first: the counts above follow it.
    latest = st.session_state.get(_SCOPE_KEY, LATEST) == LATEST
    overview, drawdowns, marks = (
        db.query(
            queries.ACCOUNT_OVERVIEW_LATEST if latest else queries.ACCOUNT_OVERVIEW,
            (queries.RECENT_RUNS,),
        ),
        db.query(
            queries.RECENT_DRAWDOWNS_LATEST if latest else queries.RECENT_DRAWDOWNS,
            (queries.RECENT_RUNS,),
        ),
        db.query(
            queries.RECENT_MARKS_LATEST if latest else queries.RECENT_MARKS, (queries.RECENT_RUNS,)
        ),
    )
    if overview.empty:
        st.info("No runs recorded yet. Saved strategy runs and signal analyses appear here.")
        return
    counted = _LATEST_SET if latest else _ALL_SET
    table = queries.with_health(overview, marks, common.read_at(overview))
    cols = st.columns(4)
    cols[0].metric(
        "Runs",
        table["run_id"].nunique(),
        help=ui.help_tip(
            f"Runs shown: {counted}",
            "Includes runs with no account data yet",
        ),
    )
    cols[1].metric(
        "Running",
        table.loc[table["status"].isin(["running", "closed"]), "run_id"].nunique(),
        help=ui.help_tip(
            "Runs reporting on time",
            "Includes runs waiting for the market to open",
            f"Of: {counted}",
        ),
    )
    attention = table["status"].isin(["stalled", "halted", "bankrupt"]) | table["behind"]
    cols[2].metric(
        "Needs attention",
        table.loc[attention, "run_id"].nunique(),
        help=ui.help_tip(
            "Runs to check now",
            "Stalled, Halted or Bankrupt, or price data late",
            f"Of: {counted}",
        ),
    )
    cols[3].metric(
        "Accounts",
        table["account_id"].nunique(),
        help=ui.help_tip(
            "Distinct accounts across the runs shown",
            "Balances are never added together",
            f"Of: {counted}",
        ),
    )
    if latest:
        shown = ui.Finding(
            "Newest run of each strategy and mode",
            "sim and live results cover the whole deployment",
        )
    else:
        full = table["run_id"].nunique() >= queries.RECENT_RUNS
        shown = ui.Finding(
            f"Latest {queries.RECENT_RUNS} runs" if full else "Every run",
            "results are each run's own",
        )
    ui.section_header("Run directory", shown)
    with st.container(horizontal=True, vertical_alignment="center", gap="small", width="content"):
        ui.control_label(
            "Show",
            ui.tip(
                "Which runs the table and the counts include",
                f"{LATEST}: {_LATEST_SET}; sim and live results over {_DEPLOYMENT}",
                f"{ALL}: {_ALL_SET}; each one's own results",
            ),
        )
        st.segmented_control(
            "Show",
            [LATEST, ALL],
            default=LATEST,
            key=_SCOPE_KEY,
            required=True,
            label_visibility="collapsed",
        )
    histories = common.deployment_histories(table)
    polling = common.equity_drawdowns(table, histories, by_deployment=latest)
    table = directory_rows(
        queries.directory_order(table),
        pd.concat([drawdowns, polling], ignore_index=True) if len(polling) else drawdowns,
        histories,
        by_deployment=latest,
    )
    st.session_state[_SHOWN_KEY] = table["run_id"].tolist()
    st.session_state[_ACCOUNTS_KEY] = (
        table["account_id"].where(table["account_id"].notna(), None).tolist()
    )
    st.dataframe(
        table[list(_COLUMNS)],
        column_config={
            **(_COLUMNS if latest else _RUN_COLUMNS),
            "strategy_name": st.column_config.ButtonColumn(
                "Strategy",
                type="tertiary",
                alignment="left",
                width=216,
                pinned=True,
                help=ui.help_tip(
                    "Opens the run and account on the Strategy page",
                    "Run ID: in the strategy title's hover there",
                    "Several accounts: one row each, account after the name",
                ),
                on_click=_apply_click,
                key=_CLICK_KEY,
            ),
        },
        hide_index=True,
        placeholder="",
        key="librae_run_directory",
    )
    if common.run_requested():
        st.rerun()  # inside a fragment this reruns the whole app, so the sidebar redraws
    common.as_of(overview["last_equity_at"].max())


def directory_rows(
    table: pd.DataFrame,
    drawdowns: pd.DataFrame,
    histories: dict[tuple[str, str], pd.DataFrame],
    *,
    by_deployment: bool,
) -> pd.DataFrame:
    """The run directory's cells, from ``with_health`` rows in directory order.

    Return, Max drawdown, Equity and Since of a row share one scope. In sim and live that is
    the deployment holding the run (``by_deployment``), as on the Strategy page, or the run
    alone; ``histories`` is ``common.deployment_histories``. A backtest is one run either way.
    ``drawdowns`` holds each row's in the same scope: ``RECENT_DRAWDOWNS`` for the backtests and
    ``common.equity_drawdowns``. A run with several accounts has one row each, the account after
    its name.
    """
    out = table.merge(
        drawdowns[["run_id", "account_id", "max_drawdown"]],
        on=["run_id", "account_id"],
        how="left",
    )
    accounts = out.groupby("run_id")["account_id"].transform("nunique")
    named = out["strategy_name"].astype(str)
    out["strategy_name"] = named.where(
        accounts <= 1, named + " \u00b7 " + out["account_id"].astype(str)
    )
    first = out["first_equity"].astype(float)
    out["return"] = out["equity"].astype(float) / first.where(first > 0) - 1.0
    out["since"] = queries.started(out)
    if by_deployment:
        out = queries.with_deployment_returns(out, histories)
        backtest = ~out["mode"].isin(["sim", "live"])
        out["equity"] = out["equity"].where(backtest, out["deployment_equity"])
        out["since"] = out["since"].where(backtest, out["deployment_start"])
    out["return_pct"] = out["return"] * 100
    out["max_drawdown_pct"] = out["max_drawdown"].astype(float) * 100
    out["equity_text"] = [
        None
        if pd.isna(equity)
        else f"{equity:,.0f}" + (f" {currency}" if isinstance(currency, str) else "")
        for equity, currency in zip(out["equity"], out["currency"], strict=True)
    ]
    out["positions"] = out["open_positions"].astype("Int64")
    out["status"] = out["status"].map(lambda status: ui.STATE_LABELS.get(status, "Finished"))
    out["freshness"] = [freshness_label(row) for _, row in out.iterrows()]
    out["mode"] = out["mode"].str.title()
    out["version"] = out["strategy_version"].map(queries.version_label)
    return out


def clicked_run(row: int | None, shown: list[str]) -> str | None:
    """Resolve a name click against the exact rows displayed, including after sorting."""
    if row is not None and 0 <= row < len(shown):
        return shown[row]
    return None


def freshness_label(row: pd.Series) -> str:
    """Describe a run's data freshness without treating missing data as current."""
    if pd.isna(row["last_equity_at"]):
        return "No data"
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
