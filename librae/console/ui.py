"""Presentation helpers for the read-only console; no queries or trading logic."""

from __future__ import annotations

from html import escape
from pathlib import Path

import pandas as pd
import streamlit as st

THEME_DEFAULTS = {
    "STREAMLIT_THEME_BASE": "light",
    "STREAMLIT_THEME_PRIMARY_COLOR": "#087f8c",
    "STREAMLIT_THEME_BACKGROUND_COLOR": "#f7f9fb",
    "STREAMLIT_THEME_SECONDARY_BACKGROUND_COLOR": "#ffffff",
    "STREAMLIT_THEME_TEXT_COLOR": "#172b35",
    "STREAMLIT_THEME_BORDER_COLOR": "#e3e9ed",
    "STREAMLIT_THEME_FONT": '"Segoe UI", sans-serif',
    "STREAMLIT_THEME_BASE_FONT_SIZE": "14",
    "STREAMLIT_THEME_SHOW_WIDGET_BORDER": "true",
    "STREAMLIT_THEME_SIDEBAR_BACKGROUND_COLOR": "#152d38",
    "STREAMLIT_THEME_SIDEBAR_SECONDARY_BACKGROUND_COLOR": "#23424e",
    "STREAMLIT_THEME_SIDEBAR_TEXT_COLOR": "#dce8ee",
    "STREAMLIT_THEME_SIDEBAR_PRIMARY_COLOR": "#76c9d1",
    "STREAMLIT_THEME_SIDEBAR_BORDER_COLOR": "#314852",
}


def apply_style() -> None:
    st.html(Path(__file__).with_name("style.css"))


def page_topline(section: str) -> None:
    st.html(
        '<div class="page-topline"><span>Strategy Monitor <span class="breadcrumb-slash">/</span> '
        f"{escape(section)}</span><span>Read-only · UTC</span></div>"
    )


def page_title(title: str, description: str = "") -> None:
    st.title(title)
    if description:
        st.html(f'<p class="page-description">{escape(description)}</p>')


def section_header(title: str, note: str = "") -> None:
    st.html(
        f'<div class="section-heading"><h2>{escape(title)}</h2><span>{escape(note)}</span></div>'
    )


def hint(label: str, explanation: str) -> str:
    """Expose a short definition on hover, keyboard focus and touch."""
    return (
        '<span class="detail-hint"><button type="button" '
        f'aria-label="{escape(label + ". " + explanation)}">{escape(label)}</button>'
        f'<span class="detail-tooltip" role="tooltip">{escape(explanation)}</span></span>'
    )


def result_table(rows: list[tuple[str, str, str, str]]) -> None:
    """Keep preformatted results in paired metric/value tables that stack on narrow screens."""
    midpoint = (len(rows) + 1) // 2
    tables = []
    for group in (rows[:midpoint], rows[midpoint:]):
        body = "".join(
            '<tr><th scope="row">'
            + hint(label, explanation)
            + '</th><td><div class="result-value">'
            + f'<span class="result-primary">{escape(value)}</span>'
            + (f'<span class="result-secondary">{escape(amount)}</span>' if amount else "")
            + "</div></td></tr>"
            for label, value, amount, explanation in group
        )
        tables.append(
            '<table class="result-table" aria-label="Performance Details">'
            '<thead><tr><th scope="col">Metric</th><th scope="col">Value</th></tr></thead>'
            f"<tbody>{body}</tbody></table>"
        )
    st.html('<div class="results-grid">' + "".join(tables) + "</div>")


def margin_breakdown(rows: list[tuple[str, str, str]], currency: str | None) -> None:
    """Reveal margin amounts and equity shares on hover, focus or touch."""
    meanings = {
        "unlevered": "Full notional is locked; no leverage.",
        "fixed": "Margin is set by the exchange or regulator.",
        "dynamic": "Margin is based on trader-selected leverage.",
        "Unknown": "No margin mode is recorded for these positions.",
    }
    body = "".join(
        '<tr><th scope="row">'
        + f'<span title="{escape(meanings.get(mode, "Margin mode recorded for these positions."))}">'
        + escape(mode.title())
        + "</span>"
        + f"</th><td>{escape(amount)}</td><td>{escape(share)}</td></tr>"
        for mode, amount, share in rows
    )
    unit = f" ({escape(currency)})" if currency else ""
    st.html(
        '<div class="margin-hint"><button type="button" class="margin-trigger" '
        'aria-describedby="librae-margin-details">Margin Breakdown</button>'
        '<div class="margin-breakdown" id="librae-margin-details" role="tooltip">'
        "<table><caption>Margin Breakdown</caption>"
        f'<thead><tr><th scope="col">Mode</th><th scope="col">Locked{unit}</th>'
        '<th scope="col">Of Equity</th></tr></thead>'
        f"<tbody>{body}</tbody></table></div></div>",
        width="content",
    )


_STATE_LABELS = {
    "running": "Running",
    "stale": "Stale",
    "halted": "Halted",
    "not polling": "Not polling",
}


def strategy_card(card: pd.Series, *, selected: bool) -> str:
    """One strategy's name, mode, run state, equity and open positions.

    ``card`` is one row of ``queries.strategy_cards``.
    """
    status = card["status"] if isinstance(card["status"], str) else "unknown"
    state = "Backtest" if card["mode"] == "backtest" else _STATE_LABELS.get(status, "Unknown")
    equity = (
        f"{card['equity']:,.0f} {card['currency'] if pd.notna(card['currency']) else ''}".strip()
        if pd.notna(card["equity"])
        else "No equity yet"
    )
    if pd.isna(card["open_positions"]):
        positions = ""
    elif card["open_positions"] == 0:
        positions = "Flat"
    else:
        positions = f"{int(card['open_positions'])} open"
    more = (
        f'<span class="card-more">+{int(card["accounts"]) - 1} account</span>'
        if card["accounts"] > 1
        else ""
    )
    return (
        f'<div class="strategy-card{" is-selected" if selected else ""}">'
        f'<div class="card-name"><span class="run-state state-{status.replace(" ", "-")}"></span>'
        f"<span>{escape(str(card['strategy_name']))}</span></div>"
        f'<div class="card-meta"><span class="mode-badge mode-{escape(str(card["mode"]))}">'
        f"{escape(str(card['mode']).title())}</span><span>{escape(state)}</span></div>"
        f'<div class="card-figures"><span class="card-equity">{escape(equity)}</span>'
        f"<span>{escape(positions)}</span>{more}</div></div>"
    )


def strategy_rules(
    rules: list[tuple[str, str]] | None, limits: list[str], params: list[tuple[str, str]]
) -> None:
    """The strategy's rules in words beside its engine limits and leading parameters."""
    if rules is None:
        body = (
            '<p class="rules-missing">No rule description is recorded for this strategy. '
            "Its parameters and engine limits are listed here and in Strategy Info.</p>"
        )
    else:
        body = "".join(
            f'<div class="rule"><span class="rule-label">{escape(label)}</span>'
            f'<span class="rule-text">{escape(text)}</span></div>'
            for label, text in rules
        )
    groups = []
    for title, chips in [
        ("Engine Limits", limits),
        ("Parameters", [f"{name} {value}" for name, value in params]),
    ]:
        if chips:
            groups.append(
                f'<div class="chip-group"><span class="chip-title">{title}</span>'
                + "".join(f'<span class="chip">{escape(chip)}</span>' for chip in chips)
                + "</div>"
            )
    st.html(
        '<section class="rules" aria-label="Strategy Rules">'
        f'<div class="rules-list">{body}</div>'
        f'<div class="rules-side">{"".join(groups)}</div></section>'
    )
