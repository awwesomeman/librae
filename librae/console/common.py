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
SIGNAL_MODE_KEY = "librae_signal_mode"
SIGNAL_RUN_KEY = "librae_signal_run_id"
_PENDING_SIGNAL_KEY = "librae_pending_signal_run_id"
ALL_MODES = "all"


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
        SIGNAL_MODE_KEY,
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


def _choose_strategy(name: str, run_id: str) -> None:
    st.session_state[STRATEGY_KEY] = name
    st.session_state[RUN_KEY] = run_id


def _strategy_cards(cards: pd.DataFrame, chosen: str | None) -> None:
    """Every strategy as one card in a sideways-scrolling row, grouped by mode.

    A card opens the run it describes.
    """
    with st.container(horizontal=True, gap="medium", key="librae_strategy_cards"):
        for mode, group in cards.groupby("mode", sort=False):
            with st.container(key=f"librae_cardgroup_{mode}", gap=None, width="content"):
                st.html(
                    f'<div class="card-group-label">{escape(str(mode).title())} '
                    f"<span>{len(group)}</span></div>"
                )
                with st.container(horizontal=True, gap="small", key=f"librae_cardrow_{mode}"):
                    for index, card in group.iterrows():
                        with st.container(key=f"librae_cardbox_{index}", width="content"):
                            st.html(
                                ui.strategy_card(card, selected=card["strategy_name"] == chosen)
                            )
                            st.button(
                                str(card["strategy_name"]),
                                key=f"librae_cardpick_{index}",
                                on_click=_choose_strategy,
                                args=(card["strategy_name"], card["run_id"]),
                            )


def run_selectors(*, signal: bool = False) -> DeltaGenerator | None:
    """Choose a strategy, or a saved signal analysis, and one of its runs.

    A strategy page offers the run alone, with the run's mode in its labels, and gets
    back the empty container to the run list's left, for the run's title line: it needs
    the run the list chooses.
    """
    sql = queries.SIGNAL_RUNS if signal else queries.RUNS
    name_key, run_key = (SIGNAL_NAME_KEY, SIGNAL_RUN_KEY) if signal else (STRATEGY_KEY, RUN_KEY)
    runs = db.query(sql, (queries.RECENT_RUNS,))
    pending = st.session_state.pop(_PENDING_SIGNAL_KEY if signal else _PENDING_RUN_KEY, None)
    if pending is not None:
        match = runs[runs["run_id"] == pending]
        if not match.empty:
            st.session_state[name_key] = match.iloc[0]["strategy_name"]
        else:
            st.warning(
                "The selected run is no longer in the recent run list. Showing the latest run."
            )
        if signal:
            st.session_state[SIGNAL_MODE_KEY] = ALL_MODES
        st.session_state[run_key] = pending
        if not signal:
            st.session_state[SECTION_KEY] = None
            st.session_state[ACCOUNT_KEY] = st.session_state.pop(_PENDING_ACCOUNT_KEY, None)
    preferred = None
    if signal:
        # Most recently recorded analysis first, consistent with the initial run.
        strategies = runs["strategy_name"].drop_duplicates().tolist()
        keep_valid(name_key, strategies)
    else:
        # The first card, a live strategy when there is one, opens by default.
        cards = queries.strategy_cards(
            runs, db.query(queries.ACCOUNT_OVERVIEW, (queries.RECENT_RUNS,)), now()
        )
        strategies = cards["strategy_name"].tolist()
        keep_valid(name_key, strategies)
        if strategies:
            _strategy_cards(cards, st.session_state[name_key])
            preferred = cards.set_index("strategy_name")["run_id"].get(st.session_state[name_key])
    header = None
    with st.container(
        horizontal=True,
        vertical_alignment="bottom" if signal else "center",
        gap="medium",
        key="librae_run_controls",
    ):
        if not signal:
            header = st.container(width="stretch", key="librae_strategy_head")
        else:
            st.selectbox(
                "Analysis",
                strategies,
                key=name_key,
                placeholder="No signals recorded",
                help=f"Saved names in the latest {queries.RECENT_RUNS} runs with signals. "
                "Includes standalone analyses and signals from strategy runs.",
                width=260,
            )
        strategy = st.session_state[name_key]
        shown = runs[runs["strategy_name"] == strategy]
        if signal:
            modes = [ALL_MODES, *sorted(shown["mode"].dropna().unique())]
            keep_valid(SIGNAL_MODE_KEY, modes)
            mode = (
                st.segmented_control(
                    "Mode", modes, key=SIGNAL_MODE_KEY, format_func=str.title, required=True
                )
                or ALL_MODES
            )
            if mode != ALL_MODES:
                shown = shown[shown["mode"] == mode]
        else:
            # Live first, then sim, then backtest, each newest first (the sort is stable).
            order = {"live": 0, "sim": 1, "backtest": 2}
            shown = shown.iloc[shown["mode"].map(order).fillna(len(order)).argsort(kind="stable")]
        run_ids = shown["run_id"].tolist()
        with_timeframe = shown["timeframe"].nunique() > 1
        labels = {
            row.run_id: f"{tz.local(row.run_at):%Y-%m-%d %H:%M:%S} · {row.mode.title()}"
            + (f" · {row.timeframe}" if with_timeframe else "")
            for row in shown.itertuples()
        }
        duplicate_labels = pd.Series(labels, dtype=str).duplicated(keep=False)
        for run_id in duplicate_labels[duplicate_labels].index:
            labels[run_id] += f" · {run_id}"
        if st.session_state.get(run_key) not in run_ids:
            st.session_state[run_key] = (
                preferred if preferred in run_ids else next(iter(run_ids), None)
            )
        st.selectbox(
            "Run",
            run_ids,
            key=run_key,
            format_func=labels.get,
            placeholder="No runs recorded",
            label_visibility="visible" if signal else "collapsed",
            width=300 if signal else 260,
        )
    return header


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


def account_selector(selected: Selection) -> Selection:
    """Account scope applies to performance and positions, never signals or events."""
    accounts = selected_accounts()
    if accounts.empty:
        return selected
    labels = {row.account_id: f"{row.account_id} · {row.currency}" for row in accounts.itertuples()}
    account_id = st.segmented_control(
        "Account",
        accounts["account_id"].tolist(),
        key=ACCOUNT_KEY,
        format_func=labels.get,
        required=True,
        disabled=len(accounts) == 1,
        help="Performance and positions for this account only; balances are never combined.",
    )
    currency = accounts.loc[accounts["account_id"] == account_id, "currency"].iloc[0]
    return Selection(selected.run, account_id, str(currency))


def now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


def as_of(ts: object, *, behind: bool = False, what: str = "The newest data") -> None:
    """Caption a panel with the time of its newest data, warning when that is late."""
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
    if behind:
        st.warning(
            f"{what} is older than two bars plus three poll cycles: the run may have "
            "stalled (a market closure also explains it).",
            icon=":material/schedule:",
        )


def _explain_status(row: pd.Series, status: str) -> str:
    """What a run's status means, with the run's own check interval and Stale limit."""
    poll = row["poll_seconds"]
    valid_poll = pd.notna(poll) and poll > 0
    limit = (
        f"{float(poll) * HEARTBEAT_STALE_AFTER_POLLS:g} seconds"
        if valid_poll
        else "an unavailable threshold"
    )
    cadence = (
        f" The engine fetches market data every {float(poll):g} seconds; after "
        f"{HEARTBEAT_STALE_AFTER_POLLS} missed updates ({limit}) the run is marked Stale."
        if valid_poll
        else ""
    )
    explanation = {
        "running": f"Updated within {limit}.{cadence}",
        "stale": f"No update for more than {limit}.{cadence}",
        "not polling": "No update or valid check interval is recorded for this run.",
    }[status]
    if row["halted"] is False or (pd.notna(row["halted"]) and not row["halted"]):
        explanation += " The checkpoint is not halted."
    return explanation


@st.fragment(run_every=REFRESH_SECONDS)
def title_line(run_id: str, name: str, mode: str, timeframe: str) -> None:
    """Strategy name, timeframe tag and status, with when the run last reported below.

    The run id is the name's hover text. A backtest has no runtime, so it shows no status.
    """
    tags = f'<span class="mode-badge">{escape(str(timeframe))}</span>'
    title = f'<h1 class="strategy-title">{ui.hint(name, f"Run ID: {run_id}")}</h1>'
    state = db.query(queries.RUN_STATE, (run_id,))
    if mode == "backtest" or state.empty:
        st.html(
            f'<div class="strategy-head"><div class="strategy-head-main">{title}{tags}</div></div>'
        )
        return
    row = state.iloc[0]
    current = now()
    status = queries.run_status(row["last_heartbeat_at"], row["poll_seconds"], current)
    halted = None if pd.isna(row["halted"]) else bool(row["halted"])
    heartbeat = row["last_heartbeat_at"]
    decision = row["last_decision_bar"]
    explanation = _explain_status(row, status)
    updated = (
        "No updates yet"
        if pd.isna(heartbeat)
        else f"Updated {queries.format_age(current - heartbeat)} ago"
    )
    last_check = (
        "No signal check yet"
        if pd.isna(decision)
        else f"Signals checked on the {tz.local(decision):%m-%d %H:%M} bar"
    )
    state_class = "halted" if halted else status.replace(" ", "-")
    pill = (
        f'<span class="run-state state-{state_class}">'
        + ui.hint(
            "Halted" if halted else status.title(),
            "The checkpoint is halted; no new entries are placed." if halted else explanation,
        )
        + "</span>"
        + (
            ui.hint("Halt Unknown", "No halt flag is recorded in the latest checkpoint.")
            if halted is None
            else ""
        )
    )
    meta = (
        ui.hint(
            updated,
            explanation
            + (f" Last updated: {tz.label(heartbeat)}." if pd.notna(heartbeat) else "")
            + f" Checked {tz.label(current, '%H:%M:%S')}.",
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
    st.html(
        f'<div class="strategy-head"><div class="strategy-head-main">{title}{tags}{pill}</div>'
        f'<div class="strategy-head-meta">{meta}</div></div>'
    )


@st.fragment(run_every=REFRESH_SECONDS)
def status_alerts(run_id: str) -> None:
    """The halt and overdue-bar warnings of a run, refreshed with its status."""
    state = db.query(queries.RUN_STATE, (run_id,))
    if state.empty or state.iloc[0]["mode"] == "backtest":
        return
    row = state.iloc[0]
    if row["halted"] is True or (pd.notna(row["halted"]) and bool(row["halted"])):
        st.error("The run is halted: it places no new entries until an operator resets it.")
    if queries.is_behind(row["last_decision_bar"], row["timeframe"], row["poll_seconds"], now()):
        st.warning(
            "The newest bar the strategy has evaluated is older than two bars plus three "
            "poll cycles. The run may have stalled, or its market may be closed.",
            icon=":material/schedule:",
        )


def missing_bars(mode: str) -> str:
    """Why a run has no stored bars: only a backtest can be saved without them."""
    if mode == "backtest":
        return "A backtest stores its bars only when saved with store_bars=True."
    return "A sim or live run stores the bars behind its decisions; none are recorded here."


def refresh_toolbar(
    ts: object, page: Literal["performance", "positions", "signal"], *, what: str
) -> None:
    """Keep freshness and whole-page refresh together without resetting selections."""
    checked = now()
    has_data = ts is not None and pd.notna(ts)
    freshness = (
        f"Latest Data {queries.format_age(checked - pd.Timestamp(ts))} ago"
        if has_data
        else "No Data Yet"
    )
    timestamp = f"{what}: {tz.label(ts)}. " if has_data else f"{what}: not recorded. "
    with st.container(
        horizontal=True,
        horizontal_alignment="distribute",
        vertical_alignment="center",
        key=f"librae_{page}_toolbar",
    ):
        st.html(
            '<div class="data-timestamp">'
            + ui.hint(freshness, timestamp + f"Snapshot checked {tz.label(checked, '%H:%M:%S')}.")
            + ui.hint(
                "Auto Refresh",
                f"Latest snapshot: every {REFRESH_SECONDS} seconds. "
                "Historical results and charts: every 5 minutes. "
                "Refresh updates the whole page immediately.",
            )
            + "</div>",
            width="content",
        )
        if st.button(
            "Refresh",
            icon=":material/refresh:",
            type="tertiary",
            key=f"librae_{page}_refresh",
        ):
            db.clear_query_cache()
            st.rerun()


def first_equity(run_id: str, account_id: str) -> float | None:
    """The account's first equity point, the base its return is measured from."""
    overview = db.query(queries.ACCOUNT_OVERVIEW, (queries.RECENT_RUNS,))
    match = overview.loc[
        (overview["run_id"] == run_id) & (overview["account_id"] == account_id), "first_equity"
    ]
    return None if match.empty or pd.isna(match.iloc[0]) else float(match.iloc[0])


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
