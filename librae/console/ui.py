"""Presentation helpers for the read-only console; no queries or trading logic."""

from __future__ import annotations

import base64
import functools
import re
from collections.abc import Callable
from dataclasses import dataclass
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


def few_note(finding: str, detail: str) -> None:
    """A caution over the figures it applies to: what is wrong, then why."""
    st.html(f'<p class="few-note"><strong>{escape(finding)}</strong> {escape(detail)}</p>')


@dataclass(frozen=True)
class Finding:
    """What the figures under a heading say, on the line below it: the finding, then what adds to
    it, ``more``, muted. All of it is muted where the figures cannot tell (``clear`` False).
    ``explanation`` is its hover text."""

    text: str
    more: str = ""
    clear: bool = True
    explanation: str = ""


def finding_line(line: str | Finding) -> str:
    """The line itself, as HTML; a plain string is a finding with nothing to add."""
    said = line if isinstance(line, Finding) else Finding(line)
    if not said.text:
        return ""
    more = f'<span class="more">{escape(said.more)}</span>' if said.more else ""
    unsure = "" if said.clear else " unsure"
    text = hint(said.text, said.explanation) if said.explanation else escape(said.text)
    return f'<p class="section-line{unsure}">{text}{more}</p>'


def finding(line: str | Finding) -> None:
    """The line on its own, below a heading that shares its row with a control."""
    st.html(finding_line(line))


def loading(text: str) -> str:
    """A box, as HTML, that holds a page's height while what goes there is read."""
    return f'<div class="loading" role="status"><p class="measuring">{escape(text)}</p></div>'


# Brings the chosen card into view, clear of the row's edge fades, once the row shows it: only
# along the row, so that the page stays where the reader left it.
_SHOW_CHOSEN = """<script>
(() => {
  const until = performance.now() + 3000;
  const look = () => {
    const row = document.querySelector(".st-key-librae_strategy_cards");
    const card = row && row.querySelector('[class*="st-key-librae_cardbox_%s"] .is-selected');
    if (!card) {
      if (performance.now() < until) requestAnimationFrame(look);
      return;
    }
    const [seen, box] = [row.getBoundingClientRect(), card.getBoundingClientRect()];
    const [before, after] = [box.left - seen.left - 56, box.right - seen.right + 56];
    if (before < 0) row.scrollBy(before, 0);
    else if (after > 0) row.scrollBy(after, 0);
  };
  requestAnimationFrame(look);
})();
</script>"""


def show_chosen_card(place: str) -> None:
    """Scroll the row of cards to the chosen one, at ``place`` in it (``mode_index``).

    The browser runs it again only for another place, so a refresh leaves a row that the reader
    has scrolled alone.
    """
    st.html(_SHOW_CHOSEN % place, unsafe_allow_javascript=True)


def section_header(
    title: str,
    line: str | Finding = "",
    *,
    inline: bool = False,
    level: int = 2,
    explanation: str = "",
) -> None:
    """A heading and, under it, one line on what is below: a chart's or a table's finding.

    How to read it and what its marks mean is the title's hover text, ``explanation``, so nothing
    is written beside or below a chart. ``inline`` sizes it to its text, for a heading that shares
    a row with a control. ``level`` is 3 for a section within another.
    """
    heading = hint(title, explanation) if explanation else escape(title)
    st.html(
        f'<div><div class="section-heading{" inline" if inline else ""}">'
        f"<h{level}>{heading}</h{level}></div>{finding_line(line)}</div>",
        width="content" if inline else "stretch",
    )


@dataclass(frozen=True)
class Headline:
    """The main figure of a chart: its ``value``, muted where it is not ``clear``, what it is
    ``of``, and the ``facts`` beside that, each a name and a value, its 95% range first."""

    value: str
    of: str = ""
    facts: tuple[tuple[str, str], ...] = ()
    clear: bool = True


@dataclass(frozen=True)
class Stat:
    """A figure of the row that sums a page up: a ``name`` and the ``headline`` of its chart."""

    name: str
    headline: Headline
    explanation: str = ""


def _chart_lines(title: str, headline: Headline, explanation: str) -> tuple[str, str]:
    """The two lines of a chart's head: its title and figure, then what the figure is of."""
    mark = _icon(title, explanation) if explanation else ""
    first = f'<div class="chart-title"><span class="titled"><h2>{escape(title)}</h2>{mark}</span>'
    if headline.value:
        first += f"{_value(headline)}"
    facts = "".join(
        f'<span><span class="name">{escape(name)}</span><span>{escape(fact)}</span></span>'
        for name, fact in headline.facts
    )
    of = f'<span class="of">{escape(headline.of)}</span>' if headline.of else ""
    return f"{first}</div>", f'<div class="chart-of">{of}{facts}</div>'


def slug(title: str) -> str:
    """A title as part of an element's key."""
    return re.sub(r"[^a-z0-9]+", "_", title.lower()).strip("_")


def _value(headline: Headline) -> str:
    return (
        f'<span class="value{"" if headline.clear else " unsure"}">{escape(headline.value)}</span>'
    )


def chart_head_html(title: str, headline: Headline, *, explanation: str = "", end: str = "") -> str:
    """The head of a chart as HTML, for a page outside Streamlit that has this stylesheet.

    ``end`` is HTML for the right end of the title's line, such as a switch.
    """
    first, second = _chart_lines(title, headline, explanation)
    if end:
        first = f'<div class="chart-line">{first}<div>{end}</div></div>'
    return f"<div>{first}{second}</div>"


def chart_head(
    title: str,
    headline: Headline,
    *,
    explanation: str = "",
    key: str = "",
    beside: Callable[[], None] | None = None,
) -> None:
    """The one head of the Signal page's charts, whose sizes and distances are all in style.css.

    How to read the chart, ``explanation``, opens from the mark after the title. ``beside`` draws
    controls at the right end of the title's line, which then needs a ``key`` of its own.
    """
    if beside is None:
        st.html(chart_head_html(title, headline, explanation=explanation))
        return
    first, second = _chart_lines(title, headline, explanation)
    with st.container(horizontal=True, vertical_alignment="top", key=f"librae_chart_line_{key}"):
        st.html(first)
        beside()
    st.html(second)


def stats_html(stats: list[Stat]) -> str:
    """The row of a page's main figures as HTML: each the figure of its chart's own head, in the
    same words."""

    def cell(stat: Stat) -> str:
        name = hint(stat.name, stat.explanation) if stat.explanation else escape(stat.name)
        return (
            f'<div><div class="name">{name}</div>{_value(stat.headline)}'
            f'<div class="of">{escape(stat.headline.of)}</div></div>'
        )

    many = " many" if len(stats) > 4 else ""
    cells = "".join(map(cell, stats))
    return f'<div class="stats{many}">{cells}</div>'


# What the keys of the folded tables start with.
TABLE_KEY = "librae_table_"


def folded_table(name: str, draw: Callable[[], None]) -> None:
    """The figures of the chart right above, that ``draw`` puts in a table once it is open.

    It stays as the reader left it, whatever its place on the page, ``name``, shows next.
    """
    table = st.expander("Table", key=f"{TABLE_KEY}{name}", type="compact", on_change="rerun")
    if table.open:
        with table:
            draw()


def tip(summary: str, *bullets: str) -> str:
    """Hover text for every help marker: the summary line, then each bullet on its own line.

    One style for custom hovers and Streamlit ``help=`` alike (``help_tip``): a summary of
    about 60 characters or fewer, no trailing period, then at most three bullets, the most
    important first; no paragraphs. Where the marker sits follows three tiers:
    ``label_hint`` for a KPI tile, ``hint`` for an
    inline label, ``plain_hint`` for a status chip or chart element. ``style.css`` gives a
    metric's and a widget label's ``help=`` the first tier's marker. A table header keeps
    Streamlit's own, which cannot be restyled; ``figure_table``'s headers are inline labels.
    """
    return "\n".join([summary, *(f"\u2022 {bullet}" for bullet in bullets)])


def help_tip(summary: str, *bullets: str) -> str:
    """``tip`` for a Streamlit ``help=`` tooltip, which reads markdown."""
    return "  \n".join([summary, *(f"\u2022 {bullet}" for bullet in bullets)])


def _hint(tier: str, label: str, explanation: str) -> str:
    return (
        f'<span class="detail-hint {tier}"><button type="button" '
        f'aria-label="{escape(label + ". " + explanation)}">{escape(label)}</button>'
        f'<span class="detail-tooltip" role="tooltip">{escape(explanation)}</span></span>'
    )


def hint(label: str, explanation: str) -> str:
    """Tier 2: an inline text label or fact with help, marked by a dotted underline."""
    return _hint("help-label", label, explanation)


def plain_hint(label: str, explanation: str) -> str:
    """Tier 3: a status chip, tag or title whose hover carries no marker."""
    return _hint("help-plain", label, explanation)


def label_hint(label: str, explanation: str) -> str:
    """Tier 1: a KPI tile's label followed by an ⓘ that opens ``explanation``.

    A text marker, because Streamlit sanitizes inline SVG out of ``st.html``.
    """
    return _icon(label, explanation, shown=True)


def _icon(label: str, explanation: str, *, shown: bool = False) -> str:
    """The ⓘ of tier 1, with its label or after one that is shown on its own, such as a heading."""
    name = f"<span>{escape(label)}</span>" if shown else ""
    return (
        f'<span class="detail-hint help-icon">{name}<button type="button" class="hint-icon" '
        f'aria-label="{escape("Help for " + label + ". " + explanation)}">ⓘ</button>'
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
        detail = tip(
            "Version of the strategy's code and settings",
            f"Version: {version}",
            f"Code image: {queries.image_label(code_revision)}",
        )
    return f'<span class="mode-badge">{plain_hint(label, detail)}</span>'


def status_chip(state: str, label: str, detail: str) -> str:
    """A run's state as a dot and its words, with what it means on hover or focus."""
    return f'<span class="run-state state-{state}">{plain_hint(label, detail)}</span>'


def state_note(chip: str, text: str) -> None:
    """A state chip with one line beside it, for a state that holds on the page's data."""
    st.html(f'<div class="state-note">{chip}<span>{escape(text)}</span></div>')


def plain_field(value: str, label: str = "") -> None:
    """A control with a single choice, or a fact beside the controls of a row, as plain text."""
    name = f'<span class="field-label">{escape(label)}</span> ' if label else ""
    st.html(f'<span class="plain-field">{name}{escape(value)}</span>', width="content")


def field(label: str, value: str, *, stacked: bool = False, explanation: str | None = None) -> None:
    """A control with a single choice: its label, then the one value as a read-only pill.

    ``stacked`` puts the label above the value, as a form control's label sits. ``explanation``
    adds the help on hover, as ``control_label``'s does.
    """
    name = escape(label) if explanation is None else hint(label, explanation)
    st.html(
        f'<div class="field{" stacked" if stacked else ""}"><span class="field-label">{name}</span>'
        f'<span class="field-value">{escape(value)}</span></div>',
        width="content",
    )


def control_label(text: str, explanation: str | None = None) -> None:
    """The label of a control drawn beside it, at the size every field label has.

    ``explanation`` adds a dotted underline with the help on hover: Streamlit hides a
    widget's own ``help=`` with its collapsed label.
    """
    label = escape(text) if explanation is None else hint(text, explanation)
    st.html(f'<span class="field-label">{label}</span>', width="content")


def control_note(text: str, explanation: str | None = None) -> None:
    """A muted note after a control, such as how many runs its list holds.

    ``explanation`` adds the help on hover, as ``control_label``'s does.
    """
    note = escape(text) if explanation is None else hint(text, explanation)
    st.html(f'<span class="field-note">{note}</span>', width="content")


def number_format(most: int, *columns: pd.Series) -> str:
    """The format of a table's numbers: the fewest decimals, ``most`` or fewer, that show each."""
    known = pd.concat(columns).dropna().astype(float)
    exact = known.round(most)
    decimals = next((n for n in range(most) if (known.round(n) == exact).all()), most)
    return f"%,.{decimals}f"


def price_format(*columns: pd.Series) -> str:
    """``number_format`` of prices, with no more decimals than the price chart gives them."""
    known = pd.concat(columns).dropna().astype(float)
    smallest = known.abs().min() if len(known) else 0
    return number_format(2 if smallest >= 10 else 4 if smallest >= 0.1 else 8, *columns)


def list_heading(title: str, count: int) -> None:
    """A list's heading with how many items it holds."""
    st.html(
        f'<div class="list-heading"><h2>{escape(title)}</h2><span>{count}</span></div>',
        width="content",
    )


def _card_runs(card: pd.Series) -> int:
    """The runs a card's figures cover: its deployment's in sim and live, else its mode's.

    Zero when the card has no deployment figures (``deployment_note``).
    """
    if isinstance(card.get("deployment_note"), str):
        return 0
    deployment = card.get("deployment_runs")
    return int(card["runs"] if deployment is None or pd.isna(deployment) else deployment)


def card_notes(card: pd.Series) -> list[str]:
    """The footer's notes: open positions, accounts and runs, each only where it applies."""
    # Positions left at a backtest's end are not monitored, so its card omits them.
    notes = []
    if card["mode"] != "backtest" and pd.notna(card["open_positions"]):
        count = int(card["open_positions"])
        notes.append(f"{count} position{'s' if count != 1 else ''}" if count else "No position")
    if card["accounts"] > 1:
        notes.append(f"{int(card['accounts'])} accounts")
    if _card_runs(card) > 1:
        notes.append(f"{_card_runs(card)} runs")
    return notes


# A name this long can run past the card's two lines, so the card's button carries it in full.
LONG_NAME = 28


def card_help(card: pd.Series) -> str | None:
    """The card's hover text, on the button over it.

    A sim or live card always says what its figures cover. Otherwise there is hover text only
    where the name may be cut, and it carries the name in full.
    """
    name = str(card["strategy_name"])
    if card["mode"] in ("sim", "live"):
        start = card.get("deployment_start")
        since = f" {tz.local(start):%Y-%m-%d}" if start is not None and pd.notna(start) else ""
        runs = _card_runs(card)
        blank = card.get("deployment_note")
        if isinstance(blank, str):
            return help_tip(name, f"Total return and Equity: blank, as {blank}")
        return help_tip(
            name,
            f"Total return: since the deployment started{since}, "
            f"over {runs} run{'s' if runs != 1 else ''}",
            "Equity: starting capital + net P&L over the same runs, unrealized included",
        )
    if len(name) <= LONG_NAME:
        return None
    return help_tip(name, f"Mode: {str(card['mode']).title()}")


def signed(value: float, spec: str) -> tuple[str, str]:
    """``value`` as text with its sign, and its tone: up, down, or neither where it reads as zero."""
    text = format(value, f"+{spec}")
    if not any(digit in text for digit in "123456789"):
        return format(0, spec), ""
    return text, "up" if value > 0 else "down"


def strategy_card(card: pd.Series, *, selected: bool) -> str:
    """One strategy's card: name, return and equity, then a footer.

    ``card`` is one row of ``queries.strategy_cards``, with a sim or live card's return and
    equity over its deployment (``queries.with_deployment_returns``). The name takes the card's width
    and wraps to a second line, even inside one long word (``card_help`` carries what
    still does not fit). Total return, the only coloured figure, and Equity are labelled
    rows, a dash where there is no equity yet. The footer holds one tag, a polling run's state or
    else the mode, which the list's filter names for every card, then, muted, ``card_notes``,
    which wrap between notes.
    """
    state = card["status"] if card["mode"] != "backtest" else None
    state = state if state in STATE_LABELS else None
    if pd.notna(card["return"]):
        text, tone = signed(card["return"], ".2%")
        total_return = f'<span class="card-return{" " + tone if tone else ""}">{text}</span>'
    else:
        total_return = '<span class="card-return none">\u2014</span>'
    amount = card["equity"] if card["mode"] == "backtest" else card.get("deployment_equity")
    if pd.notna(amount):
        currency = f" {escape(card['currency'])}" if pd.notna(card["currency"]) else ""
        equity = f'<span class="card-equity">{amount:,.0f}{currency}</span>'
    else:
        equity = '<span class="card-equity none">\u2014</span>'
    rows = (
        '<div class="card-figures">'
        f'<div class="card-row"><span class="card-label">Total return</span>{total_return}</div>'
        f'<div class="card-row"><span class="card-label">Equity</span>{equity}</div></div>'
    )
    notes = card_notes(card)
    # A no-break space inside a note leaves only the gaps between notes to wrap at.
    whole = " · ".join(note.replace(" ", "\u00a0") for note in notes)
    footer = f'<span class="card-notes">{escape(whole)}</span>' if notes else ""
    name = escape(str(card["strategy_name"]))
    tag = (
        f'<span class="run-state state-{state}">{STATE_LABELS[state]}</span>'
        if state
        else f'<span class="mode-badge">{escape(str(card["mode"]).title())}</span>'
    )
    return (
        f'<div class="strategy-card{" is-selected" if selected else ""}">'
        f'<div class="card-name">{name}</div>'
        f"{rows}"
        f'<div class="card-foot">{tag}{footer}</div></div>'
    )


def _kpi_figure(value: str, note: str = "") -> str:
    figure = f'<div class="kpi-value">{escape(value)}</div>'
    if not note:
        return figure
    return f'<div class="kpi-noted">{figure}<span class="kpi-note">{escape(note)}</span></div>'


def run_summary(rows: list[list[tuple[str, ...]]]) -> None:
    """Headline figures, one row of tiles per group.

    Each is a label, value, tone and definition, then optionally a short note beside the value:
    what it leaves out, or why there is none.
    """
    st.html(
        '<div class="kpis" aria-label="Performance summary">'
        + "".join(
            '<div class="kpi-row">'
            + "".join(
                f'<div class="kpi{" " + tone if tone else ""}"><div class="kpi-label">'
                + label_hint(label, explanation)
                + f"</div>{_kpi_figure(value, *note)}</div>"
                for label, value, tone, explanation, *note in items
            )
            + "</div>"
            for items in rows
        )
        + "</div>"
    )


@dataclass(frozen=True)
class Figure:
    """A cell of a table of figures, with a muted note after it. ``clear`` sets it heavier, as the
    one kind of figure in the table that can be read as a difference."""

    value: str
    note: str = ""
    clear: bool = False


def figure_table(
    columns: list[str],
    rows: list[list[str | Figure]],
    *,
    chosen: int | None = None,
    hints: dict[str, str] | None = None,
) -> None:
    """A small table of figures read as text: a row label, then one figure per column.

    ``chosen`` is the row the charts beside the table follow. ``hints`` defines columns by name,
    shown on hover, focus or touch. A data grid would hide columns behind a scroll of its own.
    """
    hints = hints or {}
    head = "".join(
        f'<th scope="col">{hint(label, hints[label]) if label in hints else escape(label)}</th>'
        for label in columns
    )
    body = "".join(
        f"<tr{' class=chosen' if index == chosen else ''}>"
        + "".join(_figure(cell, column) for column, cell in enumerate(row))
        + "</tr>"
        for index, row in enumerate(rows)
    )
    st.html(
        f'<div class="figures"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'
    )


def _figure(cell: str | Figure, column: int) -> str:
    figure = cell if isinstance(cell, Figure) else Figure(cell)
    note = f'<span class="note"> {escape(figure.note)}</span>' if figure.note else ""
    text = f"{escape(figure.value)}{note}"
    if column == 0:
        return f'<th scope="row">{text}</th>'
    return f"<td{' class=clear' if figure.clear else ''}>{text}</td>"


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
        f'<section class="description" aria-label="Strategy description"><p>{body}</p></section>'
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
