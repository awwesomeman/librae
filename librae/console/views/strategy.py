"""One strategy run, with account results and run-wide analysis in one place."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from librae.console import common, db, queries, ui
from librae.console.views import events, performance, positions

_SECTIONS = {
    "Performance": performance.render,
    "Positions": positions.render,
    "Runtime Events": events.render,
}


_ROW_PIXELS = 35
_MAX_TABLE_PIXELS = 320
# Parameters shown beside the rules; Strategy Info lists every one.
_LEADING_PARAMS = 6


def _table(rows: list[tuple[str, str]]) -> None:
    """Long settings scroll inside the table instead of stretching the page."""
    st.dataframe(
        pd.DataFrame(rows, columns=["Setting", "Value"]),
        hide_index=True,
        height=min((len(rows) + 1) * _ROW_PIXELS + 3, _MAX_TABLE_PIXELS),
    )


def _info(run_id: str) -> None:
    """The strategy's rules up front; every setting, collapsed, so the page opens on results."""
    info = db.query(queries.RUN_INFO, (run_id,))
    if info.empty:
        return
    row = info.iloc[0]
    ui.strategy_rules(
        # No stored field holds the rules yet; only the preview's sample data has one.
        queries.rule_rows(row.get("rules")),
        queries.risk_limits(row["risk_policy"]),
        queries.flatten_settings(row["params"])[:_LEADING_PARAMS],
    )
    with st.expander("Strategy Info"):
        _table(queries.run_info_rows(row))
        for title, column in [
            ("Params", "params"),
            ("Execution Policy", "execution_policy"),
            ("Risk Policy", "risk_policy"),
        ]:
            rows = queries.flatten_settings(row[column])
            if rows:
                st.caption(title)
                _table(rows)


def render() -> None:
    ui.page_topline("Strategy")
    common.run_selectors()
    selected = common.selection()
    if selected is None:
        return
    run = selected.run
    ui.page_title(run["strategy_name"])
    common.status_panel(run["run_id"], f"Run · {run['run_at']:%Y-%m-%d %H:%M:%S}")
    _info(run["run_id"])

    signal_runs = db.query(queries.SIGNAL_RUNS, (queries.RECENT_RUNS,))
    if run["run_id"] in signal_runs["run_id"].values:
        st.button(
            "View Signals",
            type="tertiary",
            icon=":material/arrow_outward:",
            on_click=common.request_signal,
            args=(run["run_id"],),
        )
    common.keep_valid(common.SECTION_KEY, list(_SECTIONS))
    section = st.radio(
        "Strategy Sections",
        list(_SECTIONS),
        key=common.SECTION_KEY,
        horizontal=True,
        label_visibility="collapsed",
    )
    if section in ("Performance", "Positions"):
        selected = common.account_selector(selected)
    _SECTIONS[section](selected)
