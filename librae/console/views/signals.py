"""A run's raw signals against the bars it stored: what price did after them, and without them."""

from __future__ import annotations

import math
from dataclasses import dataclass

import pandas as pd
import streamlit as st
from streamlit.delta_generator import DeltaGenerator

from librae.console import charts, common, db, queries, tz, ui


def _pct(value: float | None) -> str:
    return "–" if value is None or math.isnan(value) else f"{value:.2%}"


def _change(value: float) -> str:
    text = "–" if math.isnan(value) else f"{value:+.2%}"
    return "0.00%" if text in ("+0.00%", "-0.00%") else text


def _multiple(value: float) -> str:
    return "–" if math.isnan(value) else f"{value:.2f}×"


def _bars(count: int) -> str:
    return f"{count} bar" if count == 1 else f"{count} bars"


_ABOUT = "Measure the price moves after a signal, independently of account performance and trading costs."


@dataclass(frozen=True)
class Areas:
    """Where each part of the page is drawn, from the top down."""

    covers: DeltaGenerator
    controls: DeltaGenerator
    results: DeltaGenerator
    settings: DeltaGenerator


def lay_out() -> Areas:
    """Reserve the page's areas, emptying the two that show figures.

    Streamlit leaves what a page drew last in place until something is drawn over it, so the
    figures of the last strategy or signal would stand under the new one's name while its bars
    are read.
    """
    covers = st.empty()
    with covers:
        ui.page_description(_ABOUT)
    return Areas(
        covers=covers,
        controls=st.container(
            horizontal=True, vertical_alignment="bottom", key="librae_signal_controls"
        ),
        results=st.empty(),
        settings=st.container(),
    )


def render(selected: common.Selection, areas: Areas) -> None:
    run = selected.run
    run_id = run["run_id"]
    recorded = db.query(queries.SIGNAL_SYMBOLS, (run_id,))
    if recorded.empty:
        areas.results.info("This run recorded no signals.")
        return
    types = recorded["signal_type"].unique().tolist()
    with areas.controls:
        signal_type = types[0]
        if len(types) > 1:
            signal_type = (
                st.segmented_control(
                    "Signal",
                    types,
                    default=types[0],
                    key="librae_signal_type",
                    format_func=str.title,
                    help=ui.help_tip(
                        "Which of the strategy's two signals to measure",
                        "Named by the strategy, not by what the signal proves good for",
                    ),
                )
                or types[0]
            )
        symbols = recorded.loc[recorded["signal_type"] == signal_type, "symbol"].tolist()
        if len(symbols) > 1:
            symbol = st.selectbox("Symbol", symbols, key="librae_signal_symbol", width=160)
        else:
            symbol = symbols[0]
            ui.field("Symbol", symbol, stacked=True)
        horizon = int(
            st.number_input(
                "Horizon (Bars)",
                min_value=1,
                value=24,
                key="librae_signal_n",
                width=160,
                help=ui.help_tip(
                    "Row the charts and the sentences follow",
                    "Counts the bars after the one the Reference Price is on",
                    "Any number: it joins the table when not already there",
                ),
            )
        )
        marks = db.query(queries.LATEST_MARKS, (run_id,))
        calendars = marks.loc[marks["symbol"] == symbol, "calendar_id"]
        calendar_id = calendars.iloc[0] if len(calendars) else None
        if calendar_id is not None:
            ui.control_note(f"= {queries.horizon_time(horizon, run['timeframe'], calendar_id)}")
    with areas.settings, st.expander("Other Settings"):
        price_col = st.selectbox(
            "Reference Price",
            ["open", "close"],
            key="librae_signal_price",
            format_func=str.title,
            width=160,
            help=ui.help_tip(
                "Price that returns are measured from",
                "Taken from the first bar after the signal",
                "Open: that bar's own range counts too",
            ),
        )
    label = "Signal" if len(types) == 1 else f"{signal_type.title()} signal"
    rolled = bool(recorded.loc[recorded["symbol"] == symbol, "rolled"].iloc[0])
    with areas.results.container(), st.spinner("Measuring the signals…"):
        _analysis(
            selected, signal_type, symbol, price_col, horizon, calendar_id, rolled, areas.covers
        )
        _price(run_id, signal_type, symbol, label)
        _snapshot(run_id, run["mode"], signal_type, symbol, price_col, rolled)


_DIRECTION_COLUMNS = [
    (
        "Horizon",
        ui.tip(
            "Bars after the one the Reference Price is on",
            "Returns end at that last bar's close",
        ),
    ),
    (
        "Signal",
        ui.tip("Average return after a signal", "Up is positive; a short earns the opposite"),
    ),
    (
        "No signal",
        ui.tip(
            "Average return after bars without a signal",
            "Only bars at the same time of day as the signals",
            "Not the history a sim or live run loads before its first decision",
        ),
    ),
    (
        "Difference",
        ui.tip(
            "Signal less No signal",
            "Positive favours a long, negative a short",
            "Before trading costs",
        ),
    ),
    (
        "Signals",
        ui.tip(
            "Signals with bars to compare with",
            "The averages cover these",
            "Left out: a horizon that crosses a futures contract change",
        ),
    ),
]
_VOLATILITY_COLUMNS = [
    (
        "Horizon",
        ui.tip(
            "Bars after the one the Reference Price is on",
            "Range: highest less lowest price on the way",
        ),
    ),
    (
        "vs usual",
        ui.tip(
            "Average range after a signal ÷ without one",
            "1.00× means the signal changes nothing",
            "Only bars at the same time of day as the signals",
        ),
    ),
    (
        "Signals",
        ui.tip(
            "Signals with bars to compare with",
            "Left out: a horizon that crosses a futures contract change",
        ),
    ),
    (
        "vs similar",
        ui.tip(
            "The same, against bars that were as volatile before",
            "A little above 1.00× can still be recent volatility: the match is coarse",
            f"As volatile: last {queries.RANGE_LOOKBACK} bars' average range in the same fifth",
        ),
    ),
    ("Signals", ui.tip("Signals with bars as volatile before to compare with")),
]


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
@common.says_when_unread("The signal measurements")
def _analysis(
    selected: common.Selection,
    signal_type: str,
    symbol: str,
    price_col: str,
    horizon: int,
    calendar_id: str | None,
    rolled: bool,
    covers: DeltaGenerator,
) -> None:
    run_id = selected.run["run_id"]
    signals, bars = _rows(run_id, signal_type, symbol)
    if bars.empty:
        st.info(
            "This run stored no bars for this symbol, so there is nothing to measure signals "
            f"against. {common.missing_bars(selected.run['mode'])}"
        )
        return
    since = db.query(queries.FIRST_DECISION, (run_id,))["ts"].iloc[0]
    with covers:
        ui.page_description(f"{_ABOUT} {_coverage(bars, since)}")
    horizons = sorted({*queries.SIGNAL_HORIZONS, horizon})
    moves = {
        n: _moves(signals["ts"], bars, n, price_col, calendar_id, rolled, since) for n in horizons
    }
    if moves[horizon].empty:
        futures = len(queries.contract_changes(bars["ts"], calendar_id, rolled=rolled)) > 0
        st.info(
            f"No signal has {_bars(horizon)} after its reference bar yet"
            f"{', on the same futures contract' if futures else ''}."
        )
        return
    rows = {n: queries.signal_summary(moves[n]) for n in horizons}
    chosen = rows[horizon]
    compared = not math.isnan(chosen["difference"])
    key = f"signal_{run_id}_{signal_type}_{symbol}_{price_col}_{horizon}"
    ui.verdict(_finding(chosen, horizon), _basis(chosen))
    direction, volatility = st.container(key="librae_signal_answers").columns(2)
    with direction:
        ui.section_header("Direction", "For entries and exits")
        ui.figure_table(
            _DIRECTION_COLUMNS,
            [
                [
                    _bars(n),
                    _change(row["signal_return"]),
                    _change(row["usual_return"]),
                    _change(row["difference"]),
                    f"{row['signals']:,}",
                ]
                for n, row in rows.items()
            ],
            answers={3},
            chosen=horizons.index(horizon),
        )
        if compared:
            _difference_chart(moves[horizon], horizon, key)
    with volatility:
        ui.section_header("Volatility", "For position size and filters")
        ui.page_description(_volatility_reading(chosen, horizon))
        if compared:
            _volatility_table(rows, horizon)
            _volatility_chart(moves[horizon], horizon, key)


def _difference_chart(moves: pd.DataFrame, horizon: int, key: str) -> None:
    so_far = queries.signal_trends(moves, 1).dropna(subset=["difference"])
    if so_far.empty:
        st.caption(f"The chart starts at {queries.FEW_WINDOWS} non-overlapping windows.")
        return
    st.caption(
        f"Average Difference over {_bars(horizon)} so far, signal by signal; it ends at the "
        "table's. Holding one level means it keeps working; drifting to zero, that it faded or "
        "was noise."
    )
    charts.show(
        charts.lines(so_far, {"difference": "Average difference so far"}, percent=True),
        key=f"{key}_difference",
    )


def _volatility_table(rows: dict[int, dict[str, float]], horizon: int) -> None:
    # The two multiples usually cover the same signals, and then one count says so for both.
    shown = [0, 1, 2, 3]
    if any(row["similar_signals"] != row["signals"] for row in rows.values()):
        shown.append(4)
    ui.figure_table(
        [_VOLATILITY_COLUMNS[column] for column in shown],
        [
            [
                [
                    _bars(n),
                    _multiple(row["usual_multiple"]),
                    "0" if math.isnan(row["usual_multiple"]) else f"{row['signals']:,}",
                    _multiple(row["similar_multiple"]),
                    f"{row['similar_signals']:,}",
                ][column]
                for column in shown
            ]
            for n, row in rows.items()
        ],
        answers={1, 3},
        chosen=list(rows).index(horizon),
    )


def _volatility_chart(moves: pd.DataFrame, horizon: int, key: str) -> None:
    window = int(
        st.number_input(
            "Rolling Window (Signals)", min_value=2, value=50, key="librae_signal_k", width=160
        )
    )
    if moves["usual_range"].notna().sum() < window:
        st.caption(f"The chart needs {window} signals; lower Rolling Window to draw it.")
        return
    st.caption(
        f"Both multiples over {_bars(horizon)}, for the latest {window} signals. If only "
        "vs usual is above 1.00×, recent volatility already told you."
    )
    charts.show(
        charts.lines(
            queries.signal_trends(moves, window), {"usual": "vs usual", "similar": "vs similar"}
        ),
        key=f"{key}_multiple_{window}",
    )


def _rows(run_id: str, signal_type: str, symbol: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """The newest ``HISTORY_ROWS`` signals and bars, oldest first; ``_coverage`` says what they span."""
    signals, bars = (
        queries.oldest_first(db.query(sql, (*params, queries.HISTORY_ROWS)))
        for sql, params in (
            (queries.SIGNALS, (run_id, signal_type, symbol)),
            (queries.RUN_BARS, (run_id, symbol)),
        )
    )
    return signals, bars


def _coverage(bars: pd.DataFrame, since: pd.Timestamp | None) -> str:
    """The time the figures are measured over, and whether the run goes back further."""
    first, last = bars["ts"].iloc[0], bars["ts"].iloc[-1]
    known = since is not None and pd.notna(since)
    if known:
        first = max(first, since)
    text = f"Covers {tz.local(first):%Y-%m-%d %H:%M} to {tz.local(last):%Y-%m-%d %H:%M}"
    if len(bars) < queries.HISTORY_ROWS:
        return f"{text}."
    text += f", the run's latest {len(bars):,} bars"
    if known and since < first:
        text += f"; it goes back to {tz.local(since):%Y-%m-%d}"
    return f"{text}."


def _finding(row: dict[str, float], horizon: int) -> str:
    if math.isnan(row["difference"]):
        return (
            "Nothing to compare with: every bar the run decided on at this time of day has a "
            "signal."
        )
    size = f"{abs(row['difference']):.2%}"
    if size == "0.00%":
        finding = "about the same as without one"
    else:
        finding = f"{size} {'higher' if row['difference'] > 0 else 'lower'} than without one"
    return f"{_bars(horizon)} after a signal, price averages {finding}."


def _volatility_reading(row: dict[str, float], horizon: int) -> str:
    if math.isnan(row["usual_multiple"]):
        return "No bars without a signal to compare the range with."
    text = f"Range over {_bars(horizon)}: {row['usual_multiple']:.2f}× usual"
    if not math.isnan(row["similar_multiple"]):
        text += f", {row['similar_multiple']:.2f}× that of similar bars"
    return f"{text}."


def _windows(count: int) -> str:
    return f"{count:,} non-overlapping window{'' if count == 1 else 's'}"


def _basis(row: dict[str, float]) -> str:
    """How much the averages rest on: too few moves that share no bars, or how many there are."""
    signals, windows, beside = row["signals"], row["windows"], row["usual_windows"]
    compared = not math.isnan(row["difference"])
    if windows < queries.FEW_WINDOWS:
        counted = (
            f"{signals:,} signal{'' if signals == 1 else 's'}"
            if windows == signals
            else f"{_windows(windows)} among {signals:,} signals"
        )
        return f"Only {counted}: too few to judge."
    if compared and beside < queries.FEW_WINDOWS:
        return f"Only {_windows(beside)} without a signal: too few to judge."
    if not compared:
        return "The averages after it could be the market's own moves."
    return (
        f"Rests on {_windows(windows)} with a signal and {beside:,} without. The chart shows "
        "whether it held over time."
    )


@st.fragment(run_every=common.REFRESH_SECONDS)
@common.says_when_unread("The latest signals")
def _snapshot(
    run_id: str, mode: str, signal_type: str, symbol: str, price_col: str, rolled: bool
) -> None:
    summary = db.query(queries.SIGNAL_SUMMARY, (run_id, signal_type, symbol, queries.HISTORY_ROWS))
    if summary.empty or not summary.iloc[0]["signal_count"]:
        st.info("No signals recorded for this selection.")
        return
    last = summary.iloc[0]
    ui.section_header("Latest Signals")
    cols = st.columns(3)
    cols[0].metric(
        "Signals",
        f"{int(last['signal_count']):,}",
        help=ui.help_tip(
            "Signals recorded for this symbol and type",
            f"Counts the latest {queries.HISTORY_ROWS:,} at most",
        ),
    )
    if mode == "backtest":
        return  # its last signal is only where its data ends
    reference = db.query(queries.SIGNAL_REFERENCE, (run_id, symbol, last["last_ts"]))
    marks = db.query(queries.LATEST_MARKS, (run_id,))
    mark = marks.loc[marks["symbol"] == symbol]
    value = None
    if not reference.empty and not mark.empty and mark.iloc[0]["ts"] >= reference.iloc[0]["ts"]:
        since, latest = reference.iloc[0]["ts"], mark.iloc[0]["ts"]
        changes = queries.contract_changes(
            pd.Series([since, latest]), mark.iloc[0]["calendar_id"], rolled=rolled
        )
        if not ((changes > since) & (changes <= latest)).any():
            value = queries.signal_return(reference.iloc[0][price_col], mark.iloc[0]["close"])
    cols[1].metric("Last Signal", f"{queries.format_age(common.now() - last['last_ts'])} ago")
    cols[2].metric(
        "Since Last Signal",
        _pct(value),
        help=ui.help_tip(
            "Price change since the latest signal",
            "From the Reference Price of the next bar to the latest close",
            "Blank until that next bar is stored, or after a futures contract change",
        ),
    )


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
@common.says_when_unread("The price bars")
def _price(run_id: str, signal_type: str, symbol: str, label: str) -> None:
    signals, bars = _rows(run_id, signal_type, symbol)
    if bars.empty:
        return
    ui.section_header("Price")
    shown = common.recent(bars)
    in_view = signals[signals["ts"] >= shown["ts"].min()]
    charts.show(
        charts.candles_with_markers(shown, queries.signal_markers(in_view, bars, label)),
        key=f"signal_price_{run_id}_{signal_type}_{symbol}",
    )
    st.caption("Markers sit at the signal bar's close; returns start from the next bar.")


@st.cache_data(ttl=common.HISTORY_REFRESH_SECONDS, show_spinner=False)
def _moves(
    signal_ts: pd.Series,
    bars: pd.DataFrame,
    horizon: int,
    price_col: str,
    calendar_id: str | None,
    rolled: bool,
    since: pd.Timestamp | None,
) -> pd.DataFrame:
    return queries.signal_moves(
        signal_ts, bars, horizon, price_col, calendar_id, rolled=rolled, since=since
    )
