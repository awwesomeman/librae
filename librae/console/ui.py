"""Presentation helpers for the read-only console; no queries or trading logic."""

from __future__ import annotations

import base64
import functools
import re
from html import escape
from pathlib import Path

import pandas as pd
import streamlit as st

from librae.console import queries, tz

_FONTS = Path(__file__).with_name("frontend") / "fonts"

THEME_DEFAULTS = {
    "STREAMLIT_THEME_BASE": "light",
    "STREAMLIT_THEME_PRIMARY_COLOR": "#087f8c",
    "STREAMLIT_THEME_BACKGROUND_COLOR": "#ffffff",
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


def section_header(title: str, note: str = "", *, inline: bool = False) -> None:
    """A section's heading and, muted beside it, what it covers.

    ``inline`` sizes it to its text, for a heading that shares a row with a control.
    """
    st.html(
        f'<div class="section-heading{" inline" if inline else ""}"><h2>{escape(title)}</h2>'
        f"<span>{escape(note)}</span></div>",
        width="content" if inline else "stretch",
    )


def tip(summary: str, *bullets: str) -> str:
    """Hover text for ``hint``: the summary line, then each bullet on its own line."""
    return "\n".join([summary, *(f"\u2022 {bullet}" for bullet in bullets)])


def help_tip(summary: str, *bullets: str) -> str:
    """``tip`` for a Streamlit ``help=`` tooltip, which reads markdown."""
    return "  \n".join([summary, *(f"\u2022 {bullet}" for bullet in bullets)])


def hint(label: str, explanation: str) -> str:
    """Expose a short definition on hover, keyboard focus and touch.

    One style for every hover in the console, ``hint`` and ``help=`` alike: one summary
    line (a plain sentence of about 60 characters or fewer, no trailing period), then at
    most three bullets (``Label: value`` or a short phrase), the most important first; no
    paragraphs. Build them with ``tip`` or ``help_tip``.

    Where the hover sits depends on what carries it. A label of something else (a KPI
    title, a setting's name, a control's label) shows the "?" marker after it: Streamlit's
    own ``help=`` on a metric or widget, ``label_hint`` in custom HTML, drawn like it.
    An inline chip, tag or fact (run state, version tag, the header's freshness facts,
    the strategy name) is itself the target: ``hint``, with no marker, a help cursor
    and a dotted underline.
    """
    return (
        '<span class="detail-hint"><button type="button" '
        f'aria-label="{escape(label + ". " + explanation)}">{escape(label)}</button>'
        f'<span class="detail-tooltip" role="tooltip">{escape(explanation)}</span></span>'
    )


# Streamlit's help icon (Feather's help-circle), which the stylesheet sizes and colours as
# Streamlit draws it beside a metric's or a widget's label.
_HELP_ICON = (
    '<svg class="icon" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
    'stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" '
    'aria-hidden="true" focusable="false"><circle cx="12" cy="12" r="10"></circle>'
    '<path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"></path>'
    '<line x1="12" y1="17" x2="12.01" y2="17"></line></svg>'
)


def label_hint(label: str, explanation: str) -> str:
    """A label followed by the "?" marker that opens ``explanation``; see ``hint``."""
    return (
        f'<span class="detail-hint label-hint"><span>{escape(label)}</span>'
        '<button type="button" class="hint-icon" '
        f'aria-label="{escape("Help for " + label + ". " + explanation)}">{_HELP_ICON}</button>'
        f'<span class="detail-tooltip" role="tooltip">{escape(explanation)}</span></span>'
    )


# One word per run state, on a strategy card, in the run directory and in the
# header's chip: the states of ``queries.RunHealth``.
STATE_LABELS = {
    "running": "Running",
    "closed": "Market closed",
    "stalled": "Stalled",
    "stopped": "Stopped",
    "halted": "Halted",
    "bankrupt": "Bankrupt",
}


def version_tag(version: object, code_revision: object) -> str:
    """A run's short version code as a tag, with the full version and its image on hover.

    A run without a version reads ``Unversioned``, and its hover text says why.
    """
    label = queries.version_label(version)
    if queries.version_code(version) is None:
        detail = tip(
            "No version recorded",
            "Run predates versions, or ran outside a container image",
        )
    else:
        image = str(code_revision)[: len("sha256:") + 12]
        detail = tip(
            "Version of the strategy's code and settings",
            f"Version: {version}",
            f"Code image: {image}",
        )
    return f'<span class="mode-badge">{hint(label, detail)}</span>'


def status_chip(state: str, label: str, detail: str) -> str:
    """A run's state as a dot and its words, with what it means on hover or focus."""
    return f'<span class="run-state state-{state}">{hint(label, detail)}</span>'


def state_note(chip: str, text: str) -> None:
    """A state chip with one line beside it, for a state that holds on the page's data."""
    st.html(f'<div class="state-note">{chip}<span>{escape(text)}</span></div>')


def field(label: str, value: str, *, stacked: bool = False) -> None:
    """A control with a single choice: its label, then the one value as a read-only pill.

    ``stacked`` puts the label above the value, as a form control's label sits.
    """
    st.html(
        f'<div class="field{" stacked" if stacked else ""}"><span class="field-label">{escape(label)}</span>'
        f'<span class="field-value">{escape(value)}</span></div>',
        width="content",
    )


def control_label(text: str, explanation: str | None = None) -> None:
    """The label of a control drawn beside it, at the size every field label has.

    ``explanation`` adds the "?" marker: Streamlit hides a widget's own ``help=`` with its
    collapsed label.
    """
    label = escape(text) if explanation is None else label_hint(text, explanation)
    st.html(f'<span class="field-label">{label}</span>', width="content")


def control_note(text: str) -> None:
    """A muted note after a control, such as how many runs its list holds."""
    st.html(f'<span class="field-note">{escape(text)}</span>', width="content")


def list_heading(title: str, count: int) -> None:
    """A list's heading with how many items it holds."""
    st.html(
        f'<div class="list-heading"><h2>{escape(title)}</h2><span>{count}</span></div>',
        width="content",
    )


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


# A name this long can run past the card's two lines, and footer notes this long past its
# one, so the card's button carries them in full.
LONG_NAME = 28
LONG_NOTES = 16


def card_help(card: pd.Series) -> str | None:
    """The card's full text as the hover text of the button over it, only where it may be cut."""
    name = str(card["strategy_name"])
    notes = card_notes(card)
    if len(name) <= LONG_NAME and len(" \u00b7 ".join(notes)) <= LONG_NOTES:
        return None
    bullets = [f"Mode: {str(card['mode']).title()}"]
    return help_tip(name, *bullets, *([f"Notes: {' \u00b7 '.join(notes)}"] if notes else []))


def strategy_card(card: pd.Series, *, selected: bool) -> str:
    """One strategy's card: name, return and equity, then a footer.

    ``card`` is one row of ``queries.strategy_cards``. The name takes the card's width
    and wraps to a second line, even inside one long word (``card_help`` carries what
    still does not fit). Total Return, the only coloured figure, and Equity are labelled
    rows, a dash where there is no equity yet. The footer holds the run state tag, shown
    only for a polling run (a backtest's mode already says it has none), then the mode
    tag and, muted, ``card_notes``.
    """
    state = card["status"] if card["mode"] != "backtest" else None
    state = state if state in STATE_LABELS else None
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
    chip = f'<span class="run-state state-{state}">{STATE_LABELS[state]}</span>' if state else ""
    return (
        f'<div class="strategy-card{" is-selected" if selected else ""}">'
        f'<div class="card-name">{name}</div>'
        f'<div class="card-figures">{figures}</div>'
        f'<div class="card-foot">{chip}<span class="mode-badge">'
        f"{escape(str(card['mode']).title())}</span>{footer}</div></div>"
    )


def run_summary(items: list[tuple[str, str, str, str]]) -> None:
    """Headline figures in one row; each is a label, value, tone and definition."""
    st.html(
        '<div class="kpis" aria-label="Run Summary"><div class="kpi-row">'
        + "".join(
            f'<div class="kpi{" " + tone if tone else ""}"><div class="kpi-label">'
            + label_hint(label, explanation)
            + f'</div><div class="kpi-value">{escape(value)}</div></div>'
            for label, value, tone, explanation in items
        )
        + "</div></div>"
    )


# A line's leading label: up to 24 characters ending in a colon that is followed by a space,
# the end of the line or a full-width colon's text, so a time such as 12:30 or a URL is not one.
_LABEL = re.compile(r"^([^:\uff1a\s][^:\uff1a]{0,23})(:(?=\s|$)|\uff1a)")


def _description_line(line: str) -> str:
    label = _LABEL.match(line)
    if label is None:
        return escape(line)
    return f"<strong>{escape(label.group(0))}</strong>{escape(line[label.end() :])}"


def strategy_description(text: str) -> None:
    """The strategy's description as written: line breaks kept, no markup read.

    A line that starts with a short label and a colon (``Entry:``) shows the label bold.
    """
    body = "\n".join(_description_line(line) for line in text.strip().split("\n"))
    st.html(
        f'<section class="description" aria-label="Strategy Description"><p>{body}</p></section>'
    )


# Rows a settings group shows before its Show All toggle.
SETTINGS_SHOWN = 8


def _settings_rows(rows: list[tuple[str, str]], hints: dict[str, str]) -> str:
    return "".join(
        '<div class="kv"><span class="kv-key">'
        + (label_hint(key, hints[key]) if key in hints else escape(key))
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
