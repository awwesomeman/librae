"""Presentation helpers for the read-only console; no queries or trading logic."""

from __future__ import annotations

import base64
import functools
from html import escape
from pathlib import Path

import pandas as pd
import streamlit as st

from librae.console import tz

_FONTS = Path(__file__).with_name("frontend") / "fonts"

THEME_DEFAULTS = {
    "STREAMLIT_THEME_BASE": "light",
    "STREAMLIT_THEME_PRIMARY_COLOR": "#087f8c",
    "STREAMLIT_THEME_BACKGROUND_COLOR": "#f7f9fb",
    "STREAMLIT_THEME_SECONDARY_BACKGROUND_COLOR": "#ffffff",
    "STREAMLIT_THEME_TEXT_COLOR": "#172b35",
    "STREAMLIT_THEME_BORDER_COLOR": "#e3e9ed",
    "STREAMLIT_THEME_FONT": 'Inter, system-ui, -apple-system, "Segoe UI", sans-serif',
    "STREAMLIT_THEME_BASE_FONT_SIZE": "14",
    "STREAMLIT_THEME_SHOW_WIDGET_BORDER": "true",
    "STREAMLIT_THEME_SIDEBAR_BACKGROUND_COLOR": "#152d38",
    "STREAMLIT_THEME_SIDEBAR_SECONDARY_BACKGROUND_COLOR": "#23424e",
    "STREAMLIT_THEME_SIDEBAR_TEXT_COLOR": "#dce8ee",
    "STREAMLIT_THEME_SIDEBAR_PRIMARY_COLOR": "#76c9d1",
    "STREAMLIT_THEME_SIDEBAR_BORDER_COLOR": "#314852",
}


@functools.cache
def _font_face() -> str:
    """``@font-face`` for the vendored Inter, inlined so no launch path needs static serving."""
    font = base64.b64encode((_FONTS / "inter-latin-wght-normal.woff2").read_bytes()).decode()
    return (
        "@font-face { font-family: Inter; font-style: normal; font-weight: 100 900; "
        f"font-display: swap; src: url(data:font/woff2;base64,{font}) format('woff2'); }}"
    )


@functools.cache
def _stylesheet() -> str:
    css = Path(__file__).with_name("style.css").read_text(encoding="utf-8")
    return f"<style>{_font_face()}\n{css}</style>"


def apply_style() -> None:
    st.html(_stylesheet())


def page_topline(section: str) -> None:
    st.html(
        '<div class="page-topline"><span>Strategy Monitor <span class="breadcrumb-slash">/</span> '
        f"{escape(section)}</span><span>Read-only · {escape(tz.NAME)}</span></div>"
    )


def page_title(title: str, description: str = "") -> None:
    st.title(title)
    if description:
        st.html(f'<p class="page-description">{escape(description)}</p>')


def page_description(text: str) -> None:
    st.html(f'<p class="page-description">{escape(text)}</p>')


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


_STATE_LABELS = {"running": "Running", "stale": "Stale", "halted": "Halted"}


def card_notes(card: pd.Series) -> list[str]:
    """The footer's notes: open positions, accounts and runs, each only where it applies."""
    # Positions left at a backtest's end are not monitored, so its card omits them.
    notes = []
    if card["mode"] != "backtest" and pd.notna(card["open_positions"]):
        count = int(card["open_positions"])
        notes.append(
            f"{count} open position{'s' if count != 1 else ''}" if count else "No position"
        )
    if card["accounts"] > 1:
        notes.append(f"{int(card['accounts'])} accounts")
    if card["runs"] > 1:
        notes.append(f"{int(card['runs'])} runs")
    return notes


def card_tooltip(card: pd.Series) -> str:
    """A card's full name and footer, for the hover text of the button laid over it."""
    return " · ".join([str(card["strategy_name"]), str(card["mode"]).title(), *card_notes(card)])


def strategy_card(card: pd.Series, *, selected: bool) -> str:
    """One strategy's card: name and run state, return and equity, then a footer.

    ``card`` is one row of ``queries.strategy_cards``. The name is one line; its full text
    is the hover text of the button over the card (``card_tooltip``). The state is a dot with
    its word, shown only for a polling run (a backtest's mode already says it has none).
    Total Return, the only coloured figure, and Equity are labelled rows, a dash where there
    is no equity yet. The footer holds the mode tag and, muted, ``card_notes``.
    """
    status = card["status"] if isinstance(card["status"], str) else "unknown"
    state = _STATE_LABELS.get(status, "") if card["mode"] != "backtest" else ""
    if pd.notna(card["return"]):
        sign = "up" if card["return"] >= 0 else "down"
        total_return = f'<span class="card-return {sign}">{card["return"]:+.2%}</span>'
    else:
        total_return = '<span class="card-return none">\u2014</span>'
    if pd.notna(card["equity"]):
        currency = f" {escape(card['currency'])}" if pd.notna(card["currency"]) else ""
        equity = f'<span class="card-equity">{card["equity"]:,.0f}{currency}</span>'
    else:
        equity = '<span class="card-equity none">\u2014</span>'
    figures = (
        f'<div class="card-row"><span class="card-label">Total Return</span>{total_return}</div>'
        f'<div class="card-row"><span class="card-label">Equity</span>{equity}</div>'
    )
    notes = card_notes(card)
    footer = f"<span>{escape(' · '.join(notes))}</span>" if notes else ""
    name = escape(str(card["strategy_name"]))
    return (
        f'<div class="strategy-card{" is-selected" if selected else ""}">'
        '<div class="card-top">'
        f'<div class="card-name"><span>{name}</span></div>'
        + (
            f'<span class="run-state state-{status.replace(" ", "-")}">{state}</span>'
            if state
            else ""
        )
        + "</div>"
        f'<div class="card-figures">{figures}</div>'
        f'<div class="card-foot"><span class="mode-badge mode-{escape(str(card["mode"]))}">'
        f"{escape(str(card['mode']).title())}</span>{footer}</div></div>"
    )


def run_summary(items: list[tuple[str, str, str, str]]) -> None:
    """Headline figures in one row; each is a label, value, tone and definition."""
    st.html(
        '<div class="kpis" aria-label="Run Summary"><div class="kpi-row">'
        + "".join(
            f'<div class="kpi{" " + tone if tone else ""}"><div class="kpi-label">'
            + hint(label, explanation)
            + f'</div><div class="kpi-value">{escape(value)}</div></div>'
            for label, value, tone, explanation in items
        )
        + "</div></div>"
    )


def strategy_description(text: str) -> None:
    """The strategy's description as written: line breaks kept, no markup read."""
    st.html(
        '<section class="description" aria-label="Strategy Description">'
        f'<h3 class="panel-title">Strategy</h3><p>{escape(text.strip())}</p></section>'
    )


# Rows a settings group shows before its Show All toggle.
SETTINGS_SHOWN = 8


def _settings_rows(rows: list[tuple[str, str]], hints: dict[str, str]) -> str:
    return "".join(
        '<div class="kv"><span class="kv-key">'
        + (hint(key, hints[key]) if key in hints else escape(key))
        + f'</span><span class="kv-value">{escape(value)}</span></div>'
        for key, value in rows
    )


def settings(
    groups: list[tuple[str, list[tuple[str, str]]]], hints: dict[str, str] | None = None
) -> None:
    """Every setting of the run, one card per group; a long group folds its tail.

    ``hints`` defines settings by name, shown on hover, focus or touch.
    """
    hints = hints or {}
    cards = []
    for index, (title, rows) in enumerate(groups):
        rest = rows[SETTINGS_SHOWN:]
        # A checkbox before the tail, its label after it: the toggle stays last
        # whether the tail is shown or not, and it works without script.
        more = (
            f'<input type="checkbox" class="kv-toggle" id="kv-more-{index}" />'
            f'<div class="kv-more">{_settings_rows(rest, hints)}</div>'
            f'<label class="kv-label" for="kv-more-{index}">'
            f'<span class="kv-open">Show all {len(rows)}</span>'
            '<span class="kv-close">Show fewer</span></label>'
            if rest
            else ""
        )
        cards.append(
            f'<div class="settings-card"><h4>{escape(title)}</h4>'
            f"{_settings_rows(rows[:SETTINGS_SHOWN], hints)}{more}</div>"
        )
    st.html(
        '<section class="settings" aria-label="Settings">'
        f'<div class="settings-grid">{"".join(cards)}</div></section>'
    )
