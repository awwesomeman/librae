"""One strategy run: its status and description, then results and settings by section."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from librae.console import common, db, queries, ui
from librae.console.views import events, performance, positions


def _run_info(run_id: str) -> pd.Series | None:
    info = db.query(queries.RUN_INFO, (run_id,))
    return None if info.empty else info.iloc[0]


def _settings(selected: common.Selection) -> None:
    """Every setting the run started with, grouped; no account applies."""
    row = _run_info(selected.run["run_id"])
    if row is None:
        st.info("No settings are recorded for this run.")
        return
    ui.settings(queries.settings_groups(row), queries.RUN_INFO_HINTS)
    with st.container(key="librae_chart_of_comparison"):
        _comparison(selected.run, selected.account_id)


def _compared_label(run: pd.Series) -> str:
    parts = (str(run["mode"]).title(), common.run_when(run))
    return " \u00b7 ".join((*parts, common.version_text(run["strategy_version"])))


def _comparison(run: pd.Series, account_id: str | None) -> None:
    """A folded comparison with another run of the strategy, read once the reader opens it."""
    ui.chart_head(
        "Compare with another run",
        explanation=ui.tip(
            "Each run's own results, then the settings that differ",
            "Same version: same code and settings",
        ),
    )
    runs = db.query(queries.STRATEGY_RUNS, (run["strategy_name"], queries.COMPARE_RUNS))
    others = runs[runs["run_id"] != run["run_id"]].set_index("run_id")
    if others.empty:
        st.info("This strategy has no other run to compare with.")
        return
    compared = st.expander(
        "Results and settings", key="librae_compare_open", type="compact", on_change="rerun"
    )
    if compared.open:
        with compared:
            _compared(run, account_id, others, runs)


def _compared(
    run: pd.Series, account_id: str | None, others: pd.DataFrame, runs: pd.DataFrame
) -> None:
    """This run's results and settings beside those of another run of its strategy, by default
    the one that ran the same version as a backtest, else the strategy's latest run."""
    key = f"librae_compare_{run['run_id']}"
    if st.session_state.get(key) not in others.index:
        st.session_state[key] = queries.default_comparison(
            run["run_id"], run["strategy_version"], runs
        )
    other_id = st.selectbox(
        "Compare with",
        others.index.tolist(),
        key=key,
        format_func=lambda run_id: _compared_label(others.loc[run_id]),
        width=420,
    )
    mine = _own_results(run["run_id"], run["mode"], account_id)
    theirs = _own_results(other_id, others.loc[other_id, "mode"], account_id)
    ui.control_label("Results", _OWN_RESULTS)
    _table("Result", [(name, value, theirs[name]) for name, value in mine.items()], other_id)
    this = _run_version(run["run_id"])
    other = _run_version(other_id)
    if this is None or other is None:
        st.info("The run's version record is no longer available.")
        return
    this_accounts = db.query(queries.RUN_ACCOUNT_CASH, (run["run_id"],))
    other_accounts = db.query(queries.RUN_ACCOUNT_CASH, (other_id,))
    if this["strategy_version"] == other["strategy_version"] and pd.notna(this["strategy_version"]):
        ui.control_label("Version")
        st.caption("Same version: the code revision and settings are identical.")
    else:
        if not isinstance(this["version_settings"], dict) or not isinstance(
            other["version_settings"], dict
        ):
            st.caption(
                "A run recorded before versions has no version settings, so its settings "
                "cannot be compared."
            )
        _differences("Version", queries.version_differences(this, other), other_id)
    _differences(
        "Environment",
        queries.environment_differences(this, this_accounts, other, other_accounts),
        other_id,
    )


_OWN_RESULTS = ui.tip(
    "Each run's own results, from its first equity point to its latest",
    "Sim and live: the run alone, as All on Overview, not its whole deployment",
    "Return and Max drawdown: over every equity point, unrealized P&L included",
    "The runs can cover different periods: see Start and End below",
)


def _own_results(run_id: str, mode: str, account_id: str | None) -> dict[str, str]:
    """A run's results as text, in its account of the same name or else its first."""
    accounts = db.query(queries.RUN_ACCOUNTS, (run_id,))["account_id"].tolist()
    result, trades, too_few = {}, None, None
    if accounts:
        account = account_id if account_id in accounts else accounts[0]
        stored = db.query(queries.PERFORMANCE, (run_id, account))
        summary = {} if stored.empty else stored.iloc[0].to_dict()
        trades, drawdown = summary.get("trades"), summary.get("max_drawdown")
        if mode != "backtest":
            row = pd.DataFrame({"run_id": [run_id], "account_id": [account], "mode": [mode]})
            worst = common.equity_drawdowns(
                row, common.deployment_histories(row), by_deployment=False
            )
            drawdown = None if worst.empty else worst["max_drawdown"].iloc[0]
        result = performance.run_results(run_id, account, drawdown)
        too_few = queries.too_few_returns(result["risk_returns"], result["return_period"])

    def text(value: object, spec: str) -> str:
        return queries.EMPTY if value is None or pd.isna(value) else format(value, spec)

    return {
        "Total return": text(result.get("total_return"), "+.2%"),
        "Max drawdown": text(result.get("max_drawdown"), ".2%"),
        "Sharpe (ann.)": too_few or text(result.get("sharpe"), ".2f"),
        "Trades": text(trades, ",.0f"),
    }


def _run_version(run_id: str) -> pd.Series | None:
    version = db.query(queries.RUN_VERSION, (run_id,))
    return None if version.empty else version.iloc[0]


def _differences(title: str, rows: list[tuple[str, str, str]], other_id: str) -> None:
    ui.control_label(title)
    if not rows:
        st.caption("No differences.")
        return
    _table("Setting", rows, other_id)


def _table(kind: str, rows: list[tuple[str, str, str]], other_id: str) -> None:
    st.dataframe(
        pd.DataFrame(rows, columns=[kind, "This run", "Compared run"]),
        hide_index=True,
        column_config={
            "Compared run": st.column_config.TextColumn("Compared run", help=f"Run ID: {other_id}")
        },
    )


_SECTIONS = {
    "Performance": performance.render,
    "Positions": positions.render,
    "Runtime events": events.render,
    "Settings": _settings,
}


@common.says_when_unread("Parts of this page")
def render() -> None:
    ui.page_topline("Strategy")
    header = common.run_selectors()
    selected = common.selection()
    if selected is None or header is None:
        return
    run = selected.run
    with header.controls:
        selected = common.account_control(selected)
    with header.title:
        common.title_line(
            run["run_id"],
            run["strategy_name"],
            run["mode"],
            run["timeframe"],
            run["strategy_version"],
            run["code_revision"],
        )
    signal_runs = db.query(queries.SIGNAL_RUNS, (queries.RECENT_RUNS,))
    with header.facts:
        common.freshness_line(run["run_id"], run["mode"])
        common.data_gaps_line(run["run_id"])
        if run["run_id"] in signal_runs["run_id"].values:
            st.button(
                "View signals",
                type="tertiary",
                icon=":material/arrow_outward:",
                on_click=common.request_signal,
                args=(run["run_id"],),
            )
        common.refresh_button("strategy")
    row = _run_info(run["run_id"])
    with header.panel:
        # The description is optional plain text; a run without one shows no block.
        description = None if row is None else row["description"]
        if isinstance(description, str) and description.strip():
            ui.strategy_description(description)
        common.keep_valid(common.SECTION_KEY, list(_SECTIONS))
        section = st.radio(
            "Strategy sections",
            list(_SECTIONS),
            key=common.SECTION_KEY,
            horizontal=True,
            label_visibility="collapsed",
        )
        with st.container(key="librae_section_charts"):
            _SECTIONS[section](selected)
