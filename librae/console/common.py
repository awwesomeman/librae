"""Run selection, the run status panel, and helpers shared by the pages.

Each page renders its own selectors at its top, where a phone shows them
without opening the sidebar; the choice lives in ``st.session_state``, which
``sidebar`` keeps across page switches.
Status fragments that rerun every ``REFRESH_SECONDS`` on their
own, so a refresh re-reads the status and leaves the rest of the page alone.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from html import escape
from typing import Literal

import pandas as pd
import streamlit as st
from streamlit.delta_generator import DeltaGenerator

from librae.console import charts, db, queries, tz, ui
from librae.core.run_config import HEARTBEAT_STALE_AFTER_POLLS

REFRESH_ENV = "LIBRAE_CONSOLE_REFRESH_SECONDS"
REFRESH_SECONDS = int(os.environ.get(REFRESH_ENV) or 30)
HISTORY_REFRESH_SECONDS = 300
if REFRESH_SECONDS <= 0:
    raise ValueError(f"{REFRESH_ENV} must be a positive number of seconds")

RUN_KEY = "librae_run_id"
_PENDING_RUN_KEY = "librae_pending_run_id"
_PENDING_ACCOUNT_KEY = "librae_pending_account_id"
ACCOUNT_KEY = "librae_account_id"
STRATEGY_KEY = "librae_strategy_name"
SECTION_KEY = "librae_strategy_section"
SIGNAL_NAME_KEY = "librae_signal_analysis"
# The chosen mode is shared by the strategy and signal pages, and by each page's list
# filter and run header; every control has its own key, as the modes each can offer differ.
MODE_KEY = "librae_mode"
STRATEGY_FILTER_KEY = "librae_mode_strategy"
SIGNAL_FILTER_KEY = "librae_mode_signal"
STRATEGY_HEAD_MODE_KEY = "librae_head_mode_strategy"
SIGNAL_HEAD_MODE_KEY = "librae_head_mode_signal"
SIGNAL_RUN_KEY = "librae_signal_run_id"
_PENDING_SIGNAL_KEY = "librae_pending_signal_run_id"


@dataclass(frozen=True)
class Selection:
    run: pd.Series  # one row of queries.RUNS
    account_id: str | None
    currency: str | None


def keep_valid(key: str, options: list[str]) -> None:
    """Fall back to the first option when the remembered value is no longer offered."""
    if st.session_state.get(key) not in options:
        st.session_state[key] = options[0] if options else None


def sidebar() -> None:
    """Keep the run context across pages and footnote the sidebar."""
    # Detach context from widget cleanup when a page that does not show it runs.
    for key in (
        STRATEGY_KEY,
        RUN_KEY,
        ACCOUNT_KEY,
        SECTION_KEY,
        SIGNAL_NAME_KEY,
        MODE_KEY,
        STRATEGY_FILTER_KEY,
        SIGNAL_FILTER_KEY,
        STRATEGY_HEAD_MODE_KEY,
        SIGNAL_HEAD_MODE_KEY,
        SIGNAL_RUN_KEY,
    ):
        if key in st.session_state:
            st.session_state[key] = st.session_state[key]
    with st.sidebar:
        st.html(
            '<div class="sidebar-foot"><strong>Read-only monitoring</strong><br>'
            f"Status refreshes every {REFRESH_SECONDS} s<br>Times shown in {escape(tz.NAME)}<br>"
            'Charts by <a href="https://www.tradingview.com/" target="_blank" rel="noopener">'
            "TradingView Lightweight Charts\u2122</a></div>"
        )


def _remember(name: str | None = None, mode: str | None = None) -> None:
    """Keep the chosen strategy and mode for both pages, which share them."""
    if name is not None:
        st.session_state[STRATEGY_KEY] = name
        st.session_state[SIGNAL_NAME_KEY] = name
    if mode is not None:
        st.session_state[MODE_KEY] = mode


def _choose_strategy(name: str, run_id: str, run_key: str) -> None:
    _remember(name)
    st.session_state[run_key] = run_id


def _choose_mode(widget_key: str) -> None:
    _remember(mode=st.session_state[widget_key])


def _strategy_cards(cards: pd.DataFrame, chosen: str | None, run_key: str) -> None:
    """The strategies of the chosen mode as one card each in a sideways-scrolling row.

    A card opens the run it describes.
    """
    with st.container(horizontal=True, gap="small", key="librae_strategy_cards"):
        for index, card in cards.iterrows():
            with st.container(key=f"librae_cardbox_{card['mode']}_{index}", width="content"):
                st.html(ui.strategy_card(card, selected=card["strategy_name"] == chosen))
                st.button(
                    str(card["strategy_name"]),
                    key=f"librae_cardpick_{card['mode']}_{index}",
                    on_click=_choose_strategy,
                    args=(card["strategy_name"], card["run_id"], run_key),
                    # The button covers the card, so a name the card may cut is its hover text.
                    help=ui.card_help(card),
                )


@dataclass(frozen=True)
class Header:
    """The surface of the chosen strategy: where each part of its header is drawn.

    ``panel`` holds everything below the list of strategies. ``title`` is for the name and
    its status; ``controls`` holds the choices that scope the page (mode, run, and where
    one applies, account); ``facts`` holds when the run last reported and what acts on the
    whole page. The page fills them, then continues in ``panel`` with its own content.
    """

    panel: DeltaGenerator
    title: DeltaGenerator
    controls: DeltaGenerator
    facts: DeltaGenerator


def run_selectors(*, signal: bool = False) -> Header | None:
    """The strategies of one mode as a list of cards, then the chosen strategy's surface.

    The strategy page and the signal page (whose runs are those with signals) share
    this. The list is a heading with the mode filter (one mode is a read-only value) above
    one card per strategy, the chosen one marked. Below it the chosen strategy's ``Header``
    opens a card of its own, where its mode (a strategy with runs of several modes can
    switch) and its run are chosen; both change the one shared mode.
    Returns None when there is no run to choose.
    """
    name_key, run_key = (SIGNAL_NAME_KEY, SIGNAL_RUN_KEY) if signal else (STRATEGY_KEY, RUN_KEY)
    runs = db.query(queries.SIGNAL_RUNS if signal else queries.RUNS, (queries.RECENT_RUNS,))
    pending = st.session_state.pop(_PENDING_SIGNAL_KEY if signal else _PENDING_RUN_KEY, None)
    if pending is not None:
        match = runs[runs["run_id"] == pending]
        if not match.empty:
            _remember(match.iloc[0]["strategy_name"], match.iloc[0]["mode"])
        else:
            st.info("The selected run is no longer in the recent run list. Showing the latest run.")
        st.session_state[run_key] = pending
        if not signal:
            st.session_state[SECTION_KEY] = None
            st.session_state[ACCOUNT_KEY] = st.session_state.pop(_PENDING_ACCOUNT_KEY, None)
    counts = queries.mode_counts(runs)
    if not counts:
        return None
    modes = list(counts)
    widget = SIGNAL_FILTER_KEY if signal else STRATEGY_FILTER_KEY
    # The shared choice applies where this page offers it; otherwise the page shows its
    # first mode and leaves the choice for the page that does.
    chosen_mode = st.session_state.get(MODE_KEY)
    with st.container(key="librae_strategies"):
        with st.container(
            horizontal=True, vertical_alignment="center", gap="medium", key="librae_strategies_head"
        ):
            heading = st.empty()
            if len(modes) == 1:
                # One mode is not a choice to offer: it reads as text.
                mode = modes[0]
                ui.field("Mode", mode.title())
            else:
                st.session_state[widget] = chosen_mode if chosen_mode in modes else modes[0]
                mode = st.segmented_control(
                    "Mode",
                    modes,
                    key=widget,
                    format_func=lambda value: f"{value.title()} {counts[value]}",
                    required=True,
                    label_visibility="collapsed",
                    on_change=_choose_mode,
                    args=(widget,),
                )
        with heading:
            ui.list_heading("Strategies", counts[mode])
        cards = queries.strategy_cards(
            runs,
            db.query(queries.ACCOUNT_OVERVIEW, (queries.RECENT_RUNS,)),
            db.query(queries.RECENT_MARKS, (queries.RECENT_RUNS,)),
            now(),
            mode,
        )
        keep_valid(name_key, cards["strategy_name"].tolist())
        strategy = st.session_state[name_key]
        _strategy_cards(cards, strategy, run_key)
    preferred = cards.set_index("strategy_name")["run_id"].get(strategy)
    shown = runs[(runs["strategy_name"] == strategy) & (runs["mode"] == mode)]
    # A run's own start, not its run time, which each restart updates.
    shown = shown.assign(start=queries.started(shown)).sort_values(
        "start", ascending=False, kind="stable"
    )
    run_ids = shown["run_id"].tolist()
    with_timeframe = shown["timeframe"].nunique() > 1
    labels = {
        row.run_id: f"started {tz.local(row.start):%Y-%m-%d %H:%M}"
        + (f" \u00b7 {row.timeframe}" if with_timeframe else "")
        + f" \u00b7 {_version_text(row.strategy_version)}"
        for row in shown.itertuples()
    }
    duplicate_labels = pd.Series(labels, dtype=str).duplicated(keep=False)
    for run_id in duplicate_labels[duplicate_labels].index:
        labels[run_id] += f" \u00b7 {run_id}"
    if st.session_state.get(run_key) not in run_ids:
        st.session_state[run_key] = preferred if preferred in run_ids else next(iter(run_ids), None)
    strategy_modes = [
        m for m in modes if m in set(runs.loc[runs["strategy_name"] == strategy, "mode"])
    ]
    head_widget = SIGNAL_HEAD_MODE_KEY if signal else STRATEGY_HEAD_MODE_KEY
    panel = st.container(key="librae_detail")
    with panel:
        title = st.container(key="librae_strategy_head")
        controls = st.container(
            horizontal=True, vertical_alignment="center", gap="medium", key="librae_run_controls"
        )
        facts = st.container(
            horizontal=True, vertical_alignment="center", gap="medium", key="librae_detail_facts"
        )
        with controls:
            if len(strategy_modes) > 1:
                with _control_group("librae_mode_pick"):
                    ui.control_label("Mode")
                    st.session_state[head_widget] = mode
                    st.segmented_control(
                        "Run mode",
                        strategy_modes,
                        key=head_widget,
                        format_func=str.title,
                        required=True,
                        label_visibility="collapsed",
                        on_change=_choose_mode,
                        args=(head_widget,),
                    )
            else:
                ui.field("Mode", mode.title())
            with _control_group("librae_run_pick"):
                if len(run_ids) == 1:
                    ui.field("Run", labels[run_ids[0]])
                else:
                    ui.control_label("Run")
                    st.selectbox(
                        "Run",
                        run_ids,
                        key=run_key,
                        format_func=labels.get,
                        placeholder="No runs recorded",
                        label_visibility="collapsed",
                        width=340,
                    )
                    ui.control_note(f"{len(run_ids)} runs")
    return Header(panel, title, controls, facts)


def _version_text(version: object) -> str:
    """A run's version as a run-list label: ``version`` and its code, or ``unversioned``."""
    code = queries.version_code(version)
    return "unversioned" if code is None else f"version {code}"


def _control_group(key: str) -> DeltaGenerator:
    """A label and the control it names, kept together where the row wraps."""
    return st.container(
        horizontal=True, vertical_alignment="center", gap="small", width="content", key=key
    )


def selected_accounts() -> pd.DataFrame:
    run_id = st.session_state.get(RUN_KEY)
    if run_id is None:
        return pd.DataFrame(columns=["account_id", "currency"])
    return db.query(queries.RUN_ACCOUNTS, (run_id,))


def request_run(run_id: str, account_id: str | None = None) -> None:
    """Ask for ``run_id`` to become the sidebar's run on the next full rerun.

    The choice is parked under a key no widget owns and applied before the
    sidebar renders: a fragment cannot redraw the sidebar, and a widget's own
    key cannot change once that widget has rendered.
    """
    st.session_state[_PENDING_RUN_KEY] = run_id
    st.session_state[_PENDING_ACCOUNT_KEY] = account_id


def run_requested() -> bool:
    return _PENDING_RUN_KEY in st.session_state


def request_signal(run_id: str) -> None:
    """Open a run's raw signals without changing the strategy's account context."""
    st.session_state[_PENDING_SIGNAL_KEY] = run_id


def signal_requested() -> bool:
    return _PENDING_SIGNAL_KEY in st.session_state


def signal_selection() -> Selection | None:
    runs = db.query(queries.SIGNAL_RUNS, (queries.RECENT_RUNS,))
    match = runs[runs["run_id"] == st.session_state.get(SIGNAL_RUN_KEY)]
    if match.empty:
        st.info("No saved signal runs yet. Save signals with a Run ID to inspect them here.")
        return None
    return Selection(match.iloc[0], None, None)


def selection() -> Selection | None:
    """The sidebar's choice, or None after telling the reader there is no run."""
    run_id = st.session_state.get(RUN_KEY)
    runs = db.query(queries.RUNS, (queries.RECENT_RUNS,))
    match = runs[runs["run_id"] == run_id]
    if match.empty:
        st.info("No run is recorded in this database yet. Runs appear once a strategy saves one.")
        return None
    accounts = selected_accounts()
    keep_valid(ACCOUNT_KEY, accounts["account_id"].tolist())
    account_id = st.session_state.get(ACCOUNT_KEY)
    currency = accounts.loc[accounts["account_id"] == account_id, "currency"]
    return Selection(
        run=match.iloc[0],
        account_id=account_id,
        currency=None if currency.empty else str(currency.iloc[0]),
    )


def account_control(selected: Selection) -> Selection:
    """The run's account, drawn in the header where it applies to the whole run.

    One account is plain text with its currency; several are a choice, which scopes the
    Performance and Positions sections (balances are never combined).
    """
    accounts = selected_accounts()
    if accounts.empty:
        return selected
    labels = {row.account_id: f"{row.account_id} · {row.currency}" for row in accounts.itertuples()}
    with _control_group("librae_account_pick"):
        if len(accounts) == 1:
            account_id = accounts["account_id"].iloc[0]
            ui.field("Account", labels[account_id])
            return Selection(selected.run, account_id, str(accounts["currency"].iloc[0]))
        ui.control_label("Account")
        account_id = st.segmented_control(
            "Account",
            accounts["account_id"].tolist(),
            key=ACCOUNT_KEY,
            format_func=labels.get,
            required=True,
            label_visibility="collapsed",
            help="Performance and Positions for this account only; balances are never combined.",
        )
    currency = accounts.loc[accounts["account_id"] == account_id, "currency"].iloc[0]
    return Selection(selected.run, account_id, str(currency))


def now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


def as_of(ts: object) -> None:
    """Caption a page with the time of its newest data; only the overview, which has no header."""
    if ts is None or pd.isna(ts):
        st.caption("No data yet.")
        return
    stamp = pd.Timestamp(ts)
    current = now()
    st.html(
        '<div class="data-timestamp">'
        + ui.hint(
            f"Latest Data {queries.format_age(current - stamp)} ago",
            f"Newest data timestamp: {tz.label(stamp)}.",
        )
        + f"<span>Checked {tz.label(current, '%H:%M:%S')}</span></div>"
    )


def _explain_status(row: pd.Series, status: str) -> str:
    """What a run's status means, with the run's own check interval and Stalled limit."""
    poll = row["poll_seconds"]
    valid_poll = pd.notna(poll) and poll > 0
    limit = (
        f"{float(poll) * HEARTBEAT_STALE_AFTER_POLLS:g} seconds"
        if valid_poll
        else "an unavailable threshold"
    )
    cadence = (
        f" The engine fetches market data every {float(poll):g} seconds; after "
        f"{HEARTBEAT_STALE_AFTER_POLLS} missed updates ({limit}) the run is marked Stalled."
        if valid_poll
        else ""
    )
    explanation = {
        "running": f"Updated within {limit}.{cadence}",
        "stale": f"No update for more than {limit}.{cadence}",
        "not polling": "No update or valid check interval is recorded for this run.",
        "stopped": "The engine recorded a stop and has not updated since: the run ended on "
        "purpose.",
    }[status]
    if row["halted"] is False or (pd.notna(row["halted"]) and not row["halted"]):
        explanation += " The checkpoint is not halted."
    return explanation


def _health_label(health: queries.RunHealth) -> str:
    if health.state == "closed":
        return f"{ui.STATE_LABELS['closed']} \u00b7 next open {tz.local(health.next_open):%a %m-%d %H:%M}"
    return ui.STATE_LABELS[health.state]


# A halt's own message can run long (a contract halt names each contract); the hover keeps its head.
_HALT_MESSAGE_CHARS = 400


def _halt_reason(halt: pd.DataFrame) -> str:
    """The newest recorded halt as ``title. message``; empty when none was recorded."""
    if halt.empty or pd.isna(halt["reason"].iloc[0]):
        return ""
    text = f"{halt['reason'].iloc[0]}."
    message = halt["message"].iloc[0]
    if isinstance(message, str) and message:
        cut = (
            message
            if len(message) <= _HALT_MESSAGE_CHARS
            else message[:_HALT_MESSAGE_CHARS] + "\u2026"
        )
        text += f" {cut}"
    return text


def _reason_sentence(lead: str, halt: pd.DataFrame | None) -> str:
    reason = "" if halt is None else _halt_reason(halt)
    return lead + reason if reason else ""


def _health_detail(
    health: queries.RunHealth,
    row: pd.Series,
    marks: pd.DataFrame,
    current: pd.Timestamp,
    halt: pd.DataFrame | None = None,
) -> str:
    """What a run's state means, with the run's own check interval and the market's schedule.

    ``halt`` is the run's newest recorded halt (``queries.LATEST_HALT``), whose reason a
    Halted run adds to the explanation.
    """
    detail = {
        "bankrupt": "The account's equity reached zero or below; the run has stopped trading.",
        "stopped": "The engine recorded a shutdown"
        + (f" at {tz.label(row['stopped_at'])}" if pd.notna(row.get("stopped_at")) else "")
        + " and has not reported since. The run is not trading; this is not a fault."
        + (
            _reason_sentence(" Halted before stopping: ", halt)
            if pd.notna(row["halted"]) and row["halted"]
            else ""
        ),
        "halted": "The checkpoint is halted; no new entries are placed until an operator "
        "resets it." + _reason_sentence(" Reason: ", halt),
    }.get(health.state)
    if detail is None:
        match (health.state, health.cause):
            case ("closed", _):
                detail = (
                    f"The market is closed until {tz.label(health.next_open)}, so no new bar is "
                    f"due before then. {_explain_status(row, 'running')}"
                )
            case ("stalled", "data"):
                late = marks[marks["symbol"] == health.symbol]
                detail = (
                    f"The market is open but the next bar of {health.symbol} is overdue: the "
                    f"newest stored one starts at {tz.label(late['ts'].iloc[0])}, and none "
                    f"arrived within {HEARTBEAT_STALE_AFTER_POLLS} check intervals of its "
                    "close."
                )
            case ("stalled", "unplaced"):
                detail = (
                    "The newest bar is older than two bars plus "
                    f"{HEARTBEAT_STALE_AFTER_POLLS} check intervals. No trading calendar could "
                    "place it (or no bar is stored), so a market closure cannot be ruled out."
                )
            case ("stalled", cause):
                detail = _explain_status(row, "stale" if cause == "heartbeat" else "not polling")
            case _:
                detail = _explain_status(row, "running")
    if health.state not in ("halted", "bankrupt", "stopped") and pd.isna(row["halted"]):
        detail += " No halt flag is recorded in the latest checkpoint."
    return f"{detail} Checked {tz.label(current, '%H:%M:%S')}."


@st.fragment(run_every=REFRESH_SECONDS)
def title_line(
    run_id: str,
    name: str,
    mode: str,
    timeframe: str,
    strategy_version: str | None = None,
    code_revision: str | None = None,
) -> None:
    """Strategy name, the run's one status chip, then the timeframe and version tags.

    The chip is the run's only status: ``queries.run_health`` decides it and its hover text
    says why. The run id is the name's hover text. A backtest has no runtime, so it shows
    only the name and tag.
    """
    tags = f'<span class="mode-badge">{escape(str(timeframe))}</span>' + ui.version_tag(
        strategy_version, code_revision
    )
    title = f'<h1 class="strategy-title">{ui.hint(name, f"Run ID: {run_id}")}</h1>'
    state = None if mode == "backtest" else db.query(queries.RUN_STATE, (run_id,))
    chip = ""
    if state is not None and not state.empty:
        row = state.iloc[0]
        marks = db.query(queries.LATEST_MARKS, (run_id,))
        current = now()
        health = queries.run_health(row, marks, current)
        halted = pd.notna(row["halted"]) and bool(row["halted"])
        halt = (
            db.query(queries.LATEST_HALT, (run_id,))
            if halted and health.state in ("halted", "stopped")
            else None
        )
        chip = ui.status_chip(
            health.state, _health_label(health), _health_detail(health, row, marks, current, halt)
        )
    st.html(
        f'<div class="strategy-head"><div class="strategy-head-main">{title}{chip}{tags}</div></div>'
    )


@st.fragment(run_every=REFRESH_SECONDS)
def freshness_line(run_id: str, mode: str) -> None:
    """How long ago the run updated, its newest stored bar and the bar its signals were last checked on.

    A backtest has no runtime, so it has none of the three.
    """
    state = None if mode == "backtest" else db.query(queries.RUN_STATE, (run_id,))
    if state is None or state.empty:
        return
    row = state.iloc[0]
    marks = db.query(queries.LATEST_MARKS, (run_id,))
    current = now()
    heartbeat = row["last_heartbeat_at"]
    decision = row["last_decision_bar"]
    newest = marks["ts"].max() if not marks.empty else None
    updated = (
        "No updates yet"
        if pd.isna(heartbeat)
        else f"Updated {queries.format_age(current - heartbeat)} ago"
    )
    latest_bar = (
        "No bars stored" if newest is None else f"Latest bar {tz.local(newest):%m-%d %H:%M}"
    )
    last_check = (
        "No signal check yet"
        if pd.isna(decision)
        else f"Signals checked on the {tz.local(decision):%m-%d %H:%M} bar"
    )
    meta = (
        ui.hint(
            updated,
            _explain_status(
                row,
                "stopped"
                if queries.is_stopped(row.get("stopped_at"), heartbeat)
                else queries.run_status(heartbeat, row["poll_seconds"], current),
            )
            + (f" Last updated: {tz.label(heartbeat)}." if pd.notna(heartbeat) else "")
            + f" Checked {tz.label(current, '%H:%M:%S')}.",
        )
        + '<span class="sep" aria-hidden="true">\u00b7</span>'
        + ui.hint(
            latest_bar,
            missing_bars(mode)
            if newest is None
            else "Start time of the newest bar stored for this run; bars are written when "
            f"they close. Equity, positions and prices are as of this bar. Checked "
            f"{tz.label(current, '%H:%M:%S')}.",
        )
        + '<span class="sep" aria-hidden="true">\u00b7</span>'
        + ui.hint(
            last_check,
            "No signal check is recorded in the checkpoint."
            if pd.isna(decision)
            else "The strategy last checked for entry and exit signals on the bar that starts "
            f"at {tz.label(decision)}. This is not an order time; orders are in Positions "
            "and Runtime Events.",
        )
    )
    st.html(f'<div class="strategy-head-meta">{meta}</div>', width="content")


def missing_bars(mode: str) -> str:
    """Why a run has no stored bars: only a backtest can be saved without them."""
    if mode == "backtest":
        return "A backtest stores its bars only when saved with store_bars=True."
    return "A sim or live run stores the bars behind its decisions; none are recorded here."


def refresh_button(page: Literal["strategy", "signal"]) -> None:
    """Refresh the whole page now, without resetting selections."""
    if st.button(
        "Refresh",
        icon=":material/refresh:",
        type="tertiary",
        key=f"librae_{page}_refresh",
        help=f"Latest snapshot: every {REFRESH_SECONDS} seconds. "
        f"Historical results and charts: every {HISTORY_REFRESH_SECONDS // 60} minutes. "
        "Refresh updates the whole page now.",
    ):
        db.clear_query_cache()
        st.rerun()


def first_equity(run_id: str, account_id: str) -> float | None:
    """The account's first equity point, the base its return is measured from."""
    first = db.query(queries.FIRST_EQUITY, (run_id, account_id))
    return (
        None if first.empty or pd.isna(first["equity"].iloc[0]) else float(first["equity"].iloc[0])
    )


def history(sql: str, params: tuple) -> pd.DataFrame:
    """The newest ``HISTORY_ROWS`` rows of a run in time order, saying so when that cut it."""
    frame = queries.oldest_first(db.query(sql, (*params, queries.HISTORY_ROWS)))
    if len(frame) == queries.HISTORY_ROWS:
        st.caption(f"Showing the latest {queries.HISTORY_ROWS:,} rows of this run.")
    return frame


def recent(bars: pd.DataFrame) -> pd.DataFrame:
    """The last bars, as many as the reader asks for; a full run can be too many to send."""
    if len(bars) <= 50:
        return bars
    count = st.number_input(
        "Bars Loaded",
        min_value=50,
        max_value=len(bars),
        value=min(1000, len(bars)),
        step=50,
        help=f"The chart opens on the latest {charts.RECENT_POINTS}; drag it to reach the rest.",
        width=200,
    )
    return bars.tail(int(count))
