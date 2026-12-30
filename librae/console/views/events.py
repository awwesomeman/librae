"""A run's runtime events: restarts, skipped decisions, halts and group failures."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from librae.console import common, db, queries, tz, ui


def render(selected: common.Selection) -> None:
    _events(selected.run["run_id"], selected.run["mode"])


@st.fragment(run_every=common.REFRESH_SECONDS)
@common.says_when_unread("The runtime events")
def _events(run_id: str, mode: str) -> None:
    events = db.query(queries.RUNTIME_EVENTS, (run_id, queries.RECENT_EVENTS))
    if events.empty:
        st.info(
            "Only sim and live runs record runtime events; a backtest stores none."
            if mode == "backtest"
            else "No runtime events: the run has not restarted, skipped a decision or halted."
        )
        return
    with st.container(key="librae_chart_of_log"):
        ui.chart_head(
            "Event log", ui.Headline(of=f"latest {len(events):,} events, all accounts of this run")
        )
        _log(queries.readable_events(events))


def _log(events: pd.DataFrame) -> None:
    kinds = sorted(events["event_type"].unique())
    chosen = st.multiselect("Event types", kinds, default=kinds)
    shown = events[events["event_type"].isin(chosen)]
    st.dataframe(
        shown,
        column_config={
            "ts": st.column_config.DatetimeColumn(
                "Time", width=tz.TABLE_WIDTH, format=tz.TABLE_FORMAT, timezone=tz.NAME
            ),
            "event_type": st.column_config.TextColumn(
                "Event",
                help=ui.help_tip(
                    "What happened, by event type",
                    "state_recovered: restarted from saved state; decision_skipped: order not sent",
                    "halted: trading stopped; halt_reset: resumed, drawdown peak reset",
                    "group_failed: a multi-leg order failed; margin_call: equity below maintenance",
                ),
            ),
            "symbol": st.column_config.TextColumn("Symbol"),
            "reason": st.column_config.TextColumn("Reason"),
            "detail": st.column_config.TextColumn("Detail"),
        },
        column_order=["ts", "event_type", "symbol", "reason", "detail"],
        hide_index=True,
        placeholder="",
    )
