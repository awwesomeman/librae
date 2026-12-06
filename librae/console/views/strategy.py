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


_SECTIONS = {
    "Performance": performance.render,
    "Positions": positions.render,
    "Runtime Events": events.render,
    "Settings": _settings,
}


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
        common.title_line(run["run_id"], run["strategy_name"], run["mode"], run["timeframe"])
    signal_runs = db.query(queries.SIGNAL_RUNS, (queries.RECENT_RUNS,))
    with header.facts:
        common.freshness_line(run["run_id"], run["mode"])
        if run["run_id"] in signal_runs["run_id"].values:
            st.button(
                "View Signals",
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
            "Strategy Sections",
            list(_SECTIONS),
            key=common.SECTION_KEY,
            horizontal=True,
            label_visibility="collapsed",
        )
        _SECTIONS[section](selected)
