"""One strategy run: its headline figures, rules and settings, then results by section."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from librae.console import common, db, queries, tz, ui
from librae.console.views import events, performance, positions

_SECTIONS = {
    "Performance": performance.render,
    "Positions": positions.render,
    "Runtime Events": events.render,
}


_RECOMPUTED = "From the stored performance summary, as of its last recompute."


def _fmt(value: object, spec: str) -> str:
    return "\u2013" if value is None or pd.isna(value) else format(value, spec)


@st.fragment(run_every=common.REFRESH_SECONDS)
def _summary(run_id: str, account_id: str, currency: str | None) -> None:
    """Return, drawdown and trade statistics of the run's chosen account."""
    overview = db.query(queries.ACCOUNT_OVERVIEW, (queries.RECENT_RUNS,))
    account = overview[(overview["run_id"] == run_id) & (overview["account_id"] == account_id)]
    performance = db.query(queries.PERFORMANCE, (run_id, account_id))
    kpi = performance.iloc[0] if not performance.empty else pd.Series(dtype=object)
    equity = account["equity"].iloc[0] if not account.empty else None
    first = account["first_equity"].iloc[0] if not account.empty else None
    growth = equity / first - 1.0 if equity is not None and first and first > 0 else None
    tone = None if growth is None or pd.isna(growth) else ("up" if growth >= 0 else "down")
    ui.run_summary(
        [
            (
                "Return",
                _fmt(growth, "+.2%"),
                tone or "",
                f"Latest equity of {account_id} against its first equity point.",
            ),
            (
                "Net P&L",
                _fmt(None if first is None else equity - first, "+,.2f")
                + (f" {currency}" if currency and first is not None else ""),
                tone or "",
                f"Latest equity minus the first equity point of {account_id}.",
            ),
            ("Max Drawdown", _fmt(kpi.get("max_drawdown"), ".2%"), "", _RECOMPUTED),
            ("Trades", _fmt(kpi.get("trades"), "d"), "", "Closed trades. " + _RECOMPUTED),
            ("Win Rate", _fmt(kpi.get("win_rate"), ".1%"), "", _RECOMPUTED),
            ("Profit Factor", _fmt(kpi.get("profit_factor"), ".2f"), "", _RECOMPUTED),
            (
                "Sharpe",
                _fmt(kpi.get("period_sharpe"), ".2f"),
                "",
                "Of the equity curve's period returns, not annualized. " + _RECOMPUTED,
            ),
        ]
    )


def _info(run_id: str) -> None:
    """The strategy's rules, then every setting the run started with."""
    info = db.query(queries.RUN_INFO, (run_id,))
    if info.empty:
        return
    row = info.iloc[0]
    # No stored field holds the rules yet; only the preview's sample data has one.
    ui.strategy_rules(queries.rule_rows(row.get("rules")))
    ui.settings(queries.settings_groups(row))


def render() -> None:
    ui.page_topline("Strategy")
    common.run_selectors()
    selected = common.selection()
    if selected is None:
        return
    run = selected.run
    ui.page_title(run["strategy_name"])
    common.status_panel(run["run_id"], f"Run · {tz.local(run['run_at']):%Y-%m-%d %H:%M}")
    if selected.account_id is not None:
        _summary(run["run_id"], selected.account_id, selected.currency)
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
