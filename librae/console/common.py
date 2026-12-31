"""Run selection, the run status panel, and helpers shared by the pages.

Each page renders its own selectors at its top, where a phone shows them
without opening the sidebar; the choice lives in ``st.session_state``, which
``sidebar`` keeps across page switches.
Status fragments that rerun every ``REFRESH_SECONDS`` on their
own, so a refresh re-reads the status and leaves the rest of the page alone.
"""

from __future__ import annotations

import functools
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from typing import Literal

import pandas as pd
import psycopg2
import streamlit as st
from psycopg2.errors import QueryCanceled
from streamlit.delta_generator import DeltaGenerator

from librae.console import db, queries, tz, ui
from librae.core.run_config import HEARTBEAT_STALE_AFTER_POLLS

_logger = logging.getLogger(__name__)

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
_SIGNAL_STRATEGY_KEY = "librae_signal_strategy_pick"
# The chosen mode is shared by the strategy and signal pages, and by the strategy page's list
# filter and run header; every control has its own key, as the modes each can offer differ.
MODE_KEY = "librae_mode"
STRATEGY_FILTER_KEY = "librae_mode_strategy"
STRATEGY_HEAD_MODE_KEY = "librae_head_mode_strategy"
SIGNAL_RUN_KEY = "librae_signal_run_id"
_PENDING_SIGNAL_KEY = "librae_pending_signal_run_id"
_CARD_PICKED_KEY = "librae_card_picked"
# The mode and run each page last drew, and what the signal page holds of its run
# (``signals._Held``).
_STRATEGY_DRAWN_KEY = "librae_strategy_drawn"
_SIGNAL_DRAWN_KEY = "librae_signal_drawn"
SIGNAL_HELD_KEY = "librae_signal_held"
# What the keys of the switches between the charts of one place on the signal page start with.
SIGNAL_VIEW_KEY = "librae_signal_view_"


@dataclass(frozen=True)
class Selection:
    run: pd.Series  # one row of queries.RUNS
    account_id: str | None
    currency: str | None


def keep_valid(key: str, options: list[str]) -> None:
    """Fall back to the first option when the remembered value is no longer offered."""
    if st.session_state.get(key) not in options:
        st.session_state[key] = options[0] if options else None


def keep_views() -> None:
    """Keep which tables are open and which of the charts of one place shows, while those are not
    drawn: on another page, for a signal without them, or until it is measured."""
    for key in list(st.session_state):
        if str(key).startswith((ui.TABLE_KEY, SIGNAL_VIEW_KEY)):
            st.session_state[key] = st.session_state[key]


def sidebar() -> None:
    """Keep the run context across pages and footnote the sidebar."""
    keep_views()
    # Detach context from widget cleanup when a page that does not show it runs.
    for key in (
        STRATEGY_KEY,
        RUN_KEY,
        ACCOUNT_KEY,
        SECTION_KEY,
        SIGNAL_NAME_KEY,
        MODE_KEY,
        STRATEGY_FILTER_KEY,
        STRATEGY_HEAD_MODE_KEY,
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


def _why_unread(error: psycopg2.OperationalError) -> str:
    if isinstance(error, QueryCanceled):
        return "reading them took too long"
    if isinstance(error, db.ConsoleBusy):
        return "the console was busy with other reads"
    return "the database did not answer or refused the connection"


def says_when_unread(what: str) -> Callable:
    """Make a part of a page say that ``what`` is missing, why, and what the reader can do, when
    one of its reads times out or gets no answer.

    The rest of the page still draws. It goes under ``st.fragment``, which would show the
    failure as a program error.
    """

    def decorate(draw: Callable) -> Callable:
        @functools.wraps(draw)
        def drawn(*args: object, **kwargs: object) -> object:
            try:
                return draw(*args, **kwargs)
            except psycopg2.OperationalError as error:
                _logger.warning("%s are not shown", what, exc_info=True)
                st.error(
                    f"{what} are not shown: {_why_unread(error)}. "
                    "Press Refresh, or reload the page, to try again."
                )
                return None

        return drawn

    return decorate


def _remember(name: str | None = None, mode: str | None = None) -> None:
    """Keep the chosen strategy and mode for both pages, which share them."""
    if name is not None:
        st.session_state[STRATEGY_KEY] = name
        st.session_state[SIGNAL_NAME_KEY] = name
    if mode is not None:
        st.session_state[MODE_KEY] = mode


def _choose_strategy(name: str, run_id: str) -> None:
    _remember(name)
    st.session_state[RUN_KEY] = run_id
    st.session_state[_CARD_PICKED_KEY] = True


def _choose_mode(widget_key: str) -> None:
    _remember(mode=st.session_state[widget_key])


def _cards(mode: str) -> pd.DataFrame:
    """The cards of one mode, a sim or live one with its deployment's figures."""
    # A card shows the strategy's newest run of the mode, which the _LATEST reads cover.
    states = db.query(queries.ACCOUNT_OVERVIEW_LATEST, (queries.RECENT_RUNS,))
    cards = queries.strategy_cards(
        db.query(queries.RUNS, (queries.RECENT_RUNS,)),
        states,
        db.query(queries.RECENT_MARKS_LATEST, (queries.RECENT_RUNS,)),
        read_at(states),
        mode,
    )
    return queries.with_deployment_returns(cards, deployment_histories(cards))


@st.fragment(run_every=REFRESH_SECONDS)
@says_when_unread("The strategy cards")
def _strategy_cards(mode: str) -> None:
    """The strategies of the chosen mode as one card each in a sideways-scrolling row.

    A card opens the run it describes. It refreshes with the Performance section's figures,
    so the two show one equity.
    """
    if st.session_state.pop(_CARD_PICKED_KEY, False):
        st.rerun()  # a click reruns only this fragment; the page below shows the choice too
    cards = _cards(mode)
    chosen = st.session_state.get(STRATEGY_KEY)
    with st.container(horizontal=True, gap="small", key="librae_strategy_cards"):
        for index, card in cards.iterrows():
            with st.container(key=f"librae_cardbox_{card['mode']}_{index}", width="content"):
                st.html(ui.strategy_card(card, selected=card["strategy_name"] == chosen))
                st.button(
                    str(card["strategy_name"]),
                    key=f"librae_cardpick_{card['mode']}_{index}",
                    on_click=_choose_strategy,
                    args=(card["strategy_name"], card["run_id"]),
                    # The button covers the card, so a name the card may cut is its hover text.
                    help=ui.card_help(card),
                )
    for index in cards.index[cards["strategy_name"] == chosen]:
        ui.show_chosen_card(f"{mode}_{index}")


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


# A sim or live strategy's cards and Deployment group count its deployment's runs instead.
_RUN_COUNT = ui.tip(
    "The recent runs of this strategy in this mode",
    "Its deployment can count fewer: only the runs its results chain together",
    "Not chained: runs before a change in starting capital, or without equity",
)


def _read_signal_page(run_id: str | None) -> None:
    """Read at once what the signal page starts with, instead of one after another."""
    asked = [(queries.SIGNAL_RUNS, (queries.RECENT_RUNS,))]
    held = st.session_state.get(SIGNAL_HELD_KEY)
    if run_id is not None and (held is None or held.run_id != run_id or held.mode != "backtest"):
        asked.append((queries.SIGNAL_SYMBOLS, queries.signal_symbols_params(run_id)))
        if st.session_state.get(MODE_KEY) != "backtest":
            header = (queries.RUN_STATE, queries.LATEST_MARKS, queries.LATEST_HALT)
            asked += [(sql, (run_id,)) for sql in header]
    db.read_ahead(*(functools.partial(db.query, *each) for each in asked))


def _run_labels(shown: pd.DataFrame) -> dict[str, str]:
    """What a list of one strategy's runs calls each, by its id."""
    with_timeframe = shown["timeframe"].nunique() > 1
    labels = {
        row["run_id"]: run_when(row)
        + (f" \u00b7 {row['timeframe']}" if with_timeframe else "")
        + f" \u00b7 {version_text(row['strategy_version'])}"
        for _, row in shown.iterrows()
    }
    duplicate_labels = pd.Series(labels, dtype=str).duplicated(keep=False)
    for run_id in duplicate_labels[duplicate_labels].index:
        labels[run_id] += f" \u00b7 {run_id}"
    return labels


def _runs_of(runs: pd.DataFrame, strategy: str, mode: str) -> pd.DataFrame:
    """A strategy's runs of one mode, the newest start first: a run's own start, not its run time,
    which each restart updates."""
    shown = runs[(runs["strategy_name"] == strategy) & (runs["mode"] == mode)]
    shown = shown.assign(start=queries.started(shown))
    return shown.sort_values("start", ascending=False, kind="stable")


def _pending_run(runs: pd.DataFrame, pending_key: str, run_key: str) -> bool:
    """Go to the run another page asked for, if it did: its strategy, its mode and itself."""
    pending = st.session_state.pop(pending_key, None)
    if pending is None:
        return False
    match = runs[runs["run_id"] == pending]
    if not match.empty:
        _remember(match.iloc[0]["strategy_name"], match.iloc[0]["mode"])
    else:
        st.info("The selected run is no longer in the recent run list. Showing the latest run.")
    st.session_state[run_key] = pending
    return True


def _choose_signal_strategy() -> None:
    _remember(*st.session_state[_SIGNAL_STRATEGY_KEY])


# About how wide a character and the rest of a field of the signal page's head are, in pixels: a
# select box cannot take the width of its value.
_CHARACTER, _FIELD_REST = 6.6, 54


def head_width(*texts: str, scale: float = 1.0) -> int:
    """How wide a field of the signal page's head is for the longest of these ``texts``."""
    return min(440, round(max(map(len, texts)) * _CHARACTER * scale) + _FIELD_REST)


def signal_head() -> tuple[Selection, DeltaGenerator, DeltaGenerator] | None:
    """The signal page's one row of choices: the run to show, where the page adds the choices
    within it, and where it draws the rest. None when no run has signals.

    The strategies of every mode are one list, newest runs first. A strategy with runs of two
    modes is in it twice, and once there is more than one mode each says its own.
    """
    asked = st.session_state.get(_PENDING_SIGNAL_KEY) or st.session_state.get(SIGNAL_RUN_KEY)
    drawn = st.session_state.pop(_SIGNAL_DRAWN_KEY, None)
    head = st.container(horizontal=True, vertical_alignment="center", key="librae_signal_head")
    body = None
    if drawn is not None and drawn != (st.session_state.get(MODE_KEY), asked):
        # Streamlit leaves the last run's figures in place until this one's are drawn.
        body = st.empty()
        body.html(ui.loading("Reading the run…"))
    _read_signal_page(asked)
    runs = db.query(queries.SIGNAL_RUNS, (queries.RECENT_RUNS,))
    _pending_run(runs, _PENDING_SIGNAL_KEY, SIGNAL_RUN_KEY)
    modes = list(queries.mode_counts(runs))
    if not modes:
        st.info("No saved signal runs yet. Save signals with a Run ID to inspect them here.")
        return None
    newest = {
        (row.strategy_name, mode): row.run_id
        for mode in modes
        for row in queries.newest_runs(runs, mode).itertuples()
    }
    kept = (st.session_state.get(SIGNAL_NAME_KEY), st.session_state.get(MODE_KEY))
    # Another page can have left a mode in which this strategy has no signals, or a strategy
    # without any.
    chosen = next(
        (each for each in newest if each == kept),
        next(
            (each for each in newest if each[0] == kept[0]),
            next((each for each in newest if each[1] == kept[1]), next(iter(newest))),
        ),
    )

    def named(each: tuple[str, str]) -> str:
        return each[0] + (f" \u00b7 {each[1].title()}" if len(modes) > 1 else "")

    st.session_state[_SIGNAL_STRATEGY_KEY] = chosen
    st.session_state[SIGNAL_NAME_KEY] = chosen[0]
    shown = _runs_of(runs, *chosen)
    run_ids = shown["run_id"].tolist()
    if st.session_state.get(SIGNAL_RUN_KEY) not in run_ids:
        st.session_state[SIGNAL_RUN_KEY] = newest[chosen]
    run_id = st.session_state[SIGNAL_RUN_KEY]
    st.session_state[_SIGNAL_DRAWN_KEY] = (st.session_state.get(MODE_KEY), run_id)
    if run_id != asked:  # as another mode's, or on the first visit
        _read_signal_page(run_id)
    run = shown[shown["run_id"] == run_id].iloc[0]
    with head:
        with st.container(width="content", key="librae_signal_strategy"):
            st.selectbox(
                "Strategy",
                list(newest),
                key=_SIGNAL_STRATEGY_KEY,
                format_func=named,
                on_change=_choose_signal_strategy,
                label_visibility="collapsed",
                width=head_width(named(chosen), scale=1.25),
            )
        controls = st.container(
            horizontal=True, vertical_alignment="center", key="librae_signal_controls"
        )
        with st.container(
            horizontal=True,
            vertical_alignment="center",
            width="content",
            key="librae_signal_run",
        ):
            signal_status(run_id, run["mode"])
            # The field says what they are, so not that it "ran" then.
            labels = {each: text.partition(" ")[2] for each, text in _run_labels(shown).items()}
            if len(run_ids) == 1:
                ui.plain_field(labels[run_id], "Run")
            else:
                with st.container(width="content", key="librae_pick_run"):
                    st.selectbox(
                        "Run",
                        run_ids,
                        key=SIGNAL_RUN_KEY,
                        format_func=labels.get,
                        label_visibility="collapsed",
                        width=head_width(f"Run {labels[run_id]}"),
                    )
            refresh_button("signal")
    return Selection(run, None, None), controls, body.container() if body else st.container()


def run_selectors() -> Header | None:
    """The strategies of one mode as a list of cards, then the chosen strategy's surface.

    The list is a heading with the mode filter (one mode is a read-only value) above
    one card per strategy, the chosen one marked. Below it the chosen strategy's ``Header``
    opens a card of its own, where its mode (a strategy with runs of several modes can
    switch) and its run are chosen; both change the one shared mode.
    Returns None when there is no run to choose.
    """
    strategies = cleared = None
    asked = st.session_state.get(_PENDING_RUN_KEY) or st.session_state.get(RUN_KEY)
    drawn = st.session_state.pop(_STRATEGY_DRAWN_KEY, None)
    if drawn is not None and drawn != (st.session_state.get(MODE_KEY), asked):
        # Streamlit leaves the last run's header in place until this one's is drawn.
        strategies, cleared = st.container(key="librae_strategies"), st.empty()
        cleared.html(ui.loading("Reading the run…"))
    runs = db.query(queries.RUNS, (queries.RECENT_RUNS,))
    if _pending_run(runs, _PENDING_RUN_KEY, RUN_KEY):
        st.session_state[SECTION_KEY] = None
        st.session_state[ACCOUNT_KEY] = st.session_state.pop(_PENDING_ACCOUNT_KEY, None)
    counts = queries.mode_counts(runs)
    if not counts:
        return None
    modes = list(counts)
    widget = STRATEGY_FILTER_KEY
    # The shared choice applies where this page offers it; otherwise the page shows its
    # first mode and leaves the choice for the page that does.
    chosen_mode = st.session_state.get(MODE_KEY)
    with strategies or st.container(key="librae_strategies"):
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
        newest = queries.newest_runs(runs, mode).set_index("strategy_name")["run_id"]
        keep_valid(STRATEGY_KEY, newest.index.tolist())
        strategy = st.session_state[STRATEGY_KEY]
        _strategy_cards(mode)
    preferred = newest.get(strategy)
    shown = _runs_of(runs, strategy, mode)
    run_ids, labels = shown["run_id"].tolist(), _run_labels(shown)
    if st.session_state.get(RUN_KEY) not in run_ids:
        st.session_state[RUN_KEY] = preferred if preferred in run_ids else next(iter(run_ids), None)
    strategy_modes = [
        m for m in modes if m in set(runs.loc[runs["strategy_name"] == strategy, "mode"])
    ]
    head_widget = STRATEGY_HEAD_MODE_KEY
    chosen = st.session_state[RUN_KEY]
    st.session_state[_STRATEGY_DRAWN_KEY] = (st.session_state.get(MODE_KEY), chosen)
    panel = (cleared or st).container(key="librae_detail")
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
                        key=RUN_KEY,
                        format_func=labels.get,
                        placeholder="No runs recorded",
                        label_visibility="collapsed",
                        width=340,
                    )
                    ui.control_note(
                        f"{len(run_ids)} to choose from",
                        _RUN_COUNT if mode in ("sim", "live") else None,
                    )
    return Header(panel, title, controls, facts)


def deployment_histories(table: pd.DataFrame) -> dict[tuple[str, str], pd.DataFrame]:
    """``DEPLOYMENT_HISTORY`` of each account and mode of the sim and live rows of ``table``.

    The Deployment group of the strategy page runs the same query, so the two share cached rows.
    """
    polling = table[table["mode"].isin(["sim", "live"]) & table["account_id"].notna()]
    keys = polling[["account_id", "mode"]].drop_duplicates().itertuples(index=False)
    return {
        (account, mode): db.query(
            queries.DEPLOYMENT_HISTORY, (account, mode, queries.DEPLOYMENT_RUNS)
        )
        for account, mode in keys
    }


def equity_drawdowns(
    table: pd.DataFrame, histories: dict[tuple[str, str], pd.DataFrame], *, by_deployment: bool
) -> pd.DataFrame:
    """The max drawdown of the sim and live runs of ``table``, over every equity point.

    Of the deployment holding each run (``by_deployment``) or of the run alone, by run and
    account as ``RECENT_DRAWDOWNS`` has a backtest's. ``histories`` is
    ``deployment_histories(table)``; a run they have no figures for is left out.
    """
    found = [pd.DataFrame(columns=["run_id", "account_id", "max_drawdown"])]
    for (account, mode), rows in histories.items():
        chosen = table.loc[(table["account_id"] == account) & (table["mode"] == mode), "run_id"]
        params = queries.drawdown_params(
            rows, chosen.tolist(), account, by_deployment=by_deployment
        )
        if params is not None:
            found.append(db.query(queries.EQUITY_DRAWDOWNS, params).assign(account_id=account))
    return pd.concat(found[1:] or found, ignore_index=True)


def run_when(run: pd.Series) -> str:
    """How a list tells a run from others of its strategy: when a sim or live run started, or
    when a backtest was run. A backtest's recorded start is the first bar of its data."""
    if run["mode"] == "backtest":
        return f"ran {tz.local(run['run_at']):%Y-%m-%d %H:%M}"
    return f"started {tz.local(queries.started(run.to_frame().T).iloc[0]):%Y-%m-%d %H:%M}"


def version_text(version: object) -> str:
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
        ui.control_label(
            "Account",
            ui.tip(
                "Shows Performance and Positions for one account",
                "Accounts are never added together",
            ),
        )
        account_id = st.segmented_control(
            "Account",
            accounts["account_id"].tolist(),
            key=ACCOUNT_KEY,
            format_func=labels.get,
            required=True,
            label_visibility="collapsed",
        )
    currency = accounts.loc[accounts["account_id"] == account_id, "currency"].iloc[0]
    return Selection(selected.run, account_id, str(currency))


def now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


def read_at(states: pd.DataFrame) -> pd.Timestamp:
    """The database's time when it read ``states``, the rows with each run's last report.

    A report's age is judged at this time, not the page's: the rows may be a cached read, and
    the page may have waited for its other queries since, which is no silence of the run's.
    """
    return now() if states.empty else pd.Timestamp(states["read_at"].iloc[0])


def as_of(ts: object) -> None:
    """Caption the overview, which has no run's header, with the time of its newest equity point
    and of this read. Not the point's age: that grows while the markets are closed."""
    if ts is None or pd.isna(ts):
        st.caption("No data yet.")
        return
    stamp = pd.Timestamp(ts)
    st.html(
        '<div class="data-timestamp">'
        + ui.hint(
            f"Newest equity point {tz.local(stamp):%Y-%m-%d %H:%M}",
            ui.tip(
                "Latest bar for which a run shown here recorded equity",
                "Does not move while the markets are closed",
                "Updated, in the table: when a run last reported, bar or not",
            ),
        )
        + f"<span>Checked {tz.label(now(), '%H:%M:%S')}</span></div>"
    )


def _status_tip(row: pd.Series, status: str) -> tuple[str, list[str]]:
    """A run's status as a summary line and bullets: its check interval and Stalled limit."""
    poll = row["poll_seconds"]
    if status == "stopped":
        return "Shut down cleanly, not restarted since", []
    if pd.isna(poll) or poll <= 0:
        return "No check interval recorded", []
    limit = f"{float(poll) * HEARTBEAT_STALE_AFTER_POLLS:g} s"
    summary = {
        "stale": f"No report for over {limit}",
        "not polling": "No report recorded yet",
    }.get(status, f"Reported within the last {limit}")
    return summary, [f"Check interval: {float(poll):g} s"]


def _health_label(health: queries.RunHealth) -> str:
    if health.state == "closed":
        return f"{ui.STATE_LABELS['closed']} \u00b7 next open {tz.local(health.next_open):%a %m-%d %H:%M}"
    return ui.STATE_LABELS[health.state]


# A halt's own message can run long (a contract halt names each contract); the hover keeps
# the head of its first sentence.
_HALT_MESSAGE_CHARS = 70


def _halt_bullets(halt: pd.DataFrame | None, reason_label: str) -> list[str]:
    """The newest recorded halt as a reason bullet and a detail bullet; none if not recorded."""
    if halt is None or halt.empty or pd.isna(halt["reason"].iloc[0]):
        return []
    bullets = [f"{reason_label}: {halt['reason'].iloc[0]}"]
    message = halt["message"].iloc[0]
    if isinstance(message, str) and message:
        first = message.split(". ")[0].rstrip(".")
        if len(first) > _HALT_MESSAGE_CHARS:
            first = first[: _HALT_MESSAGE_CHARS - 1] + "\u2026"
        bullets.append(f"Detail: {first}")
    return bullets


def _health_detail(
    health: queries.RunHealth,
    row: pd.Series,
    marks: pd.DataFrame,
    current: pd.Timestamp,
    halt: pd.DataFrame | None = None,
) -> str:
    """What a run's state means: a summary line and up to three bullets.

    ``halt`` is the run's newest recorded halt (``queries.LATEST_HALT``), whose reason a
    Halted run adds to the explanation. An unrecorded halt flag and the check time follow
    the state's own bullets while there is room.
    """
    found: tuple[str, list[str]] | None = {
        "bankrupt": ("Equity fell to zero or below", ["Sim: positions closed and trading halted"]),
        "stopped": (
            "Shut down cleanly, not restarted since",
            [
                *(
                    [f"Stopped at: {tz.label(row['stopped_at'])}"]
                    if pd.notna(row.get("stopped_at"))
                    else []
                ),
                *(
                    _halt_bullets(halt, "Halted before stopping")[:1]
                    if pd.notna(row["halted"]) and row["halted"]
                    else []
                ),
            ],
        ),
        "halted": ("Trading halted until an operator resets it", _halt_bullets(halt, "Reason")),
    }.get(health.state)
    if found is None:
        match (health.state, health.cause):
            case ("closed", _):
                found = (
                    f"Market closed until {tz.label(health.next_open)}",
                    [_status_tip(row, "running")[0]],
                )
            case ("stalled", "data"):
                late = marks[marks["symbol"] == health.symbol]
                found = (
                    "Price data late: no new bar, market open",
                    [f"Latest bar: {health.symbol} at {tz.label(late['ts'].iloc[0])}"],
                )
            case ("stalled", "unplaced"):
                found = (
                    "Latest bar is older than expected",
                    ["Market hours unknown: may be a closure or a data gap"],
                )
            case ("stalled", cause):
                found = _status_tip(row, "stale" if cause == "heartbeat" else "not polling")
            case _:
                found = _status_tip(row, "running")
    summary, bullets = found
    if health.state not in ("halted", "bankrupt", "stopped") and pd.isna(row["halted"]):
        bullets.append("Halt status: not recorded")
    if len(bullets) < 3:
        bullets.append(f"Checked: {tz.label(current, '%H:%M:%S')}")
    return ui.tip(summary, *bullets[:3])


@st.fragment(run_every=REFRESH_SECONDS)
@says_when_unread("The strategy name and status")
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
    title = f'<h1 class="strategy-title">{ui.plain_hint(name, f"Run ID: {run_id}")}</h1>'
    chip = _status_chip(run_id, mode)
    st.html(
        f'<div class="strategy-head"><div class="strategy-head-main">{title}{chip}{tags}</div></div>'
    )


def _status_chip(run_id: str, mode: str) -> str:
    """A run's state as a chip whose hover text says why; empty for a backtest, which has none."""
    state = None if mode == "backtest" else db.query(queries.RUN_STATE, (run_id,))
    if state is None or state.empty:
        return ""
    row = state.iloc[0]
    marks = db.query(queries.LATEST_MARKS, (run_id,))
    current = read_at(state)
    health = queries.run_health(row, marks, current)
    halted = pd.notna(row["halted"]) and bool(row["halted"])
    halt = (
        db.query(queries.LATEST_HALT, (run_id,))
        if halted and health.state in ("halted", "stopped")
        else None
    )
    detail = _health_detail(health, row, marks, current, halt)
    return ui.status_chip(health.state, _health_label(health), detail)


@st.fragment(run_every=REFRESH_SECONDS)
@says_when_unread("The status")
def signal_status(run_id: str, mode: str) -> None:
    """The state of the run whose signals are shown, in the row of the signal page's choices."""
    if chip := _status_chip(run_id, mode):
        st.html(chip, width="content")


@st.fragment(run_every=REFRESH_SECONDS)
@says_when_unread("The update times")
def freshness_line(run_id: str, mode: str) -> None:
    """How long ago the run updated, its newest stored bar and the bar its signals were last checked on.

    A backtest has no runtime, so it has none of the three.
    """
    state = None if mode == "backtest" else db.query(queries.RUN_STATE, (run_id,))
    if state is None or state.empty:
        return
    row = state.iloc[0]
    marks = db.query(queries.LATEST_MARKS, (run_id,))
    current = read_at(state)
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
    if pd.notna(decision):
        last_check = f"Signals checked on the {tz.local(decision):%m-%d %H:%M} bar"
        check_tip = ui.tip(
            "Latest bar the strategy evaluated",
            f"Bar start: {tz.label(decision)}",
            "Resulting orders: see Positions and Runtime events",
        )
    elif db.query(queries.RUN_ACCOUNTS, (run_id,)).empty:
        last_check = "No signal check yet"
        check_tip = "The strategy has not evaluated a bar yet"
    else:
        # An engine writes equity for the bars it evaluates.
        last_check = "Last signal check not recorded"
        check_tip = "The run evaluated bars but holds no record of the last one"
    summary, bullets = _status_tip(
        row,
        "stopped"
        if queries.is_stopped(row.get("stopped_at"), heartbeat)
        else queries.run_status(heartbeat, row["poll_seconds"], current),
    )
    if pd.notna(heartbeat):
        bullets.append(f"Last report: {tz.label(heartbeat)}")
    meta = (
        ui.hint(updated, ui.tip(summary, *bullets))
        + '<span class="sep" aria-hidden="true">\u00b7</span>'
        + ui.hint(
            latest_bar,
            _no_bars_tip(mode)
            if newest is None
            else ui.tip(
                "Newest price bar the run has stored",
                "Time shown: the bar's start; stored once it closes",
                f"Checked: {tz.label(current, '%H:%M:%S')}",
            ),
        )
        + '<span class="sep" aria-hidden="true">\u00b7</span>'
        + ui.hint(last_check, check_tip)
    )
    st.html(f'<div class="strategy-head-meta">{meta}</div>', width="content")


# Data gaps the hover lists before it only counts the rest.
_GAPS_LISTED = 10


def data_gaps_line(run_id: str) -> None:
    """The run's data gaps beside its other header facts, with their dates on hover; nothing without any."""
    gaps = queries.data_gaps(db.query(queries.RUN_DATA_GAPS, (run_id,)))
    if not gaps:
        return
    listed = [line for _, line in gaps[:_GAPS_LISTED]]
    if len(gaps) > _GAPS_LISTED:
        listed.append(f"and {len(gaps) - _GAPS_LISTED} more")
    label = f"Data: {len(gaps)} session{'s' if len(gaps) > 1 else ''} missing"
    meta = ui.hint(label, ui.tip(queries.DATA_GAP_NOTE, *listed))
    st.html(f'<div class="strategy-head-meta">{meta}</div>', width="content")


def no_equity(run: pd.Series) -> None:
    """Say that an account has no equity to show, and whether any may still come."""
    if run["mode"] == "backtest":
        st.info("This backtest stored no equity.")
        return
    state = db.query(queries.RUN_STATE, (run["run_id"],))
    stopped = not state.empty and queries.is_stopped(
        state["stopped_at"].iloc[0], state["last_heartbeat_at"].iloc[0]
    )
    st.info("This run stopped before it recorded any equity." if stopped else "No equity yet.")


def _no_bars_tip(mode: str) -> str:
    """The hover text of a run with no stored bar."""
    return ui.tip(
        "No price bars stored for this run",
        "To store them: save the backtest with store_bars=True"
        if mode == "backtest"
        else "None found in the database",
    )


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
        help=ui.help_tip(
            "Reload the whole page now",
            f"Status, positions and sim or live results: refresh every {REFRESH_SECONDS} s",
            f"Backtest results and other charts: refresh every {HISTORY_REFRESH_SECONDS // 60} min",
        ),
    ):
        db.clear_query_cache()
        if SIGNAL_HELD_KEY in st.session_state:
            st.session_state[SIGNAL_HELD_KEY] = st.session_state[SIGNAL_HELD_KEY].anew()
        st.rerun()


def first_equity(run_id: str, account_id: str) -> float | None:
    """The account's first equity point, the base its return is measured from."""
    first = db.query(queries.FIRST_EQUITY, (run_id, account_id))
    return (
        None if first.empty or pd.isna(first["equity"].iloc[0]) else float(first["equity"].iloc[0])
    )


def run_span(run_id: str, account_id: str) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """When the account's first and latest equity points fall; None before the first."""
    first = db.query(queries.FIRST_EQUITY, (run_id, account_id))
    latest = db.query(queries.LATEST_EQUITY, (run_id, account_id))
    if first.empty or latest.empty:
        return None
    return pd.Timestamp(first["ts"].iloc[0]), pd.Timestamp(latest["ts"].iloc[0])


def equity_buckets(
    run_id: str, account_id: str, first: pd.Timestamp, last: pd.Timestamp, resolution: str
) -> pd.DataFrame:
    """``queries.EQUITY_BUCKETS`` for the account from ``first`` to ``last``."""
    params = queries.equity_bucket_params(run_id, account_id, first, last, resolution)
    return db.query(queries.EQUITY_BUCKETS, params)


AUTO = "Auto"


def chosen_resolution(key: str, auto: str) -> str:
    """The resolution chosen in the ``resolution_control`` of ``key``, which may be drawn later."""
    chosen = st.session_state.get(key)
    return auto if chosen in (None, AUTO) else chosen


def resolution_control(key: str, options: list[str], auto: str) -> None:
    """A chart's resolution: Auto, which is ``auto``, or one of ``options`` the reader picks."""
    st.session_state.setdefault(key, AUTO)
    # One item of the caller's row, so that the label wraps with its buttons.
    with st.container(horizontal=True, vertical_alignment="center", gap="medium", width="content"):
        ui.control_label(
            "Bars",
            ui.tip(
                "Resolution the chart draws; the run's own bars are the finest",
                f"{AUTO}: {auto}, chosen for what the chart shows",
                "Each bar spans a UTC-aligned bucket",
            ),
        )
        st.segmented_control(
            "Bars",
            [AUTO, *options],
            key=key,
            required=True,
            label_visibility="collapsed",
        )


def history(sql: str, params: tuple) -> pd.DataFrame:
    """The newest ``HISTORY_ROWS`` rows of a run in time order, saying so when that cut it."""
    frame = queries.oldest_first(db.query(sql, (*params, queries.HISTORY_ROWS)))
    if len(frame) == queries.HISTORY_ROWS:
        st.caption(f"Showing the latest {queries.HISTORY_ROWS:,} rows of this run.")
    return frame
