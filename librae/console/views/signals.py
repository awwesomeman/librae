"""A run's raw signals against the bars it stored: what price did after them, and without them."""

from __future__ import annotations

import math

import pandas as pd
import streamlit as st

from librae.console import charts, common, db, queries, ui


def _pct(value: float | None) -> str:
    return "–" if value is None or math.isnan(value) else f"{value:.2%}"


def _change(value: float) -> str:
    text = "–" if math.isnan(value) else f"{value:+.2%}"
    return "0.00%" if text in ("+0.00%", "-0.00%") else text


def _multiple(value: float) -> str:
    return "–" if math.isnan(value) else f"{value:.2f}×"


def _bars(count: int) -> str:
    return f"{count} bar" if count == 1 else f"{count} bars"


def render(selected: common.Selection) -> None:
    run_id = selected.run["run_id"]
    recorded = db.query(queries.SIGNAL_SYMBOLS, (run_id,))
    if recorded.empty:
        st.info("This run recorded no signals.")
        return
    types = recorded["signal_type"].unique().tolist()
    with st.container(horizontal=True, key="librae_signal_controls"):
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
        price_col = st.selectbox(
            "Reference Price",
            ["open", "close", "high", "low"],
            key="librae_signal_price",
            format_func=str.title,
            width=160,
            help=ui.help_tip(
                "Price that returns are measured from",
                "Taken from the first bar after the signal",
                "Open: that bar's own range counts too",
            ),
        )
        horizon = st.number_input(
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
        window = st.number_input(
            "Rolling Window (Signals)", min_value=2, value=50, key="librae_signal_k", width=160
        )
    label = "Signal" if len(types) == 1 else f"{signal_type.title()} signal"
    rolled = bool(recorded.loc[recorded["symbol"] == symbol, "rolled"].iloc[0])
    _analysis(selected, signal_type, symbol, price_col, int(horizon), int(window), rolled)
    _snapshot(run_id, signal_type, symbol, price_col, rolled)
    _price(run_id, signal_type, symbol, label)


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
    window: int,
    rolled: bool,
) -> None:
    run_id = selected.run["run_id"]
    signals = common.history(queries.SIGNALS, (run_id, signal_type, symbol))
    bars = common.history(queries.RUN_BARS, (run_id, symbol))
    if bars.empty:
        st.info(
            "This run stored no bars for this symbol, so there is nothing to measure signals "
            f"against. {common.missing_bars(selected.run['mode'])}"
        )
        return
    since = db.query(queries.FIRST_DECISION, (run_id,))["ts"].iloc[0]
    marks = db.query(queries.LATEST_MARKS, (run_id,))
    calendars = marks.loc[marks["symbol"] == symbol, "calendar_id"]
    calendar_id = calendars.iloc[0] if len(calendars) else None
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
    trends = queries.signal_trends(moves[horizon], window)
    chosen = rows[horizon]
    compared = not math.isnan(chosen["difference"])
    key = f"signal_{run_id}_{signal_type}_{symbol}_{price_col}_{horizon}"
    direction, volatility = st.container(key="librae_signal_answers").columns(2)
    with direction:
        ui.section_header("Direction", "For entries and exits")
        ui.page_description(_direction_reading(chosen, horizon))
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
        so_far = trends.dropna(subset=["difference"])
        if compared and so_far.empty:
            st.caption(f"The chart starts at {queries.FEW_WINDOWS} non-overlapping windows.")
        elif compared:
            st.caption(
                f"Average Difference over {_bars(horizon)} so far, signal by signal; it ends at the "
                "table's. Holding one level means it keeps working; drifting to zero, that it "
                "faded or was noise."
            )
            charts.show(
                charts.lines(so_far, {"difference": "Average difference so far"}, percent=True),
                key=f"{key}_difference",
            )
    with volatility:
        ui.section_header("Volatility", "For position size and filters")
        ui.page_description(_volatility_reading(chosen, horizon))
        ui.figure_table(
            _VOLATILITY_COLUMNS,
            [
                [
                    _bars(n),
                    _multiple(row["usual_multiple"]),
                    "0" if math.isnan(row["usual_multiple"]) else f"{row['signals']:,}",
                    _multiple(row["similar_multiple"]),
                    f"{row['similar_signals']:,}",
                ]
                for n, row in rows.items()
            ],
            answers={1, 3},
            chosen=horizons.index(horizon),
        )
        if compared and chosen["signals"] >= window:
            st.caption(
                f"Both multiples over {_bars(horizon)}, for the latest {window} signals. If only "
                "vs usual is above 1.00×, recent volatility already told you."
            )
            charts.show(
                charts.lines(trends, {"usual": "vs usual", "similar": "vs similar"}),
                key=f"{key}_multiple_{window}",
            )
        elif compared:
            st.caption(f"The chart needs {window} signals; lower Rolling Window to draw it.")


def _direction_reading(row: dict[str, float], horizon: int) -> str:
    if math.isnan(row["difference"]):
        return (
            "Every bar the run decided on at this time of day has a signal, so there is nothing "
            f"to compare with.{_few(row)}"
        )
    size = f"{abs(row['difference']):.2%}"
    if size == "0.00%":
        finding = "about the same as without one"
    else:
        finding = f"{size} {'higher' if row['difference'] > 0 else 'lower'} than without one"
    return f"{_bars(horizon)} after a signal, price averages {finding}.{_few(row)}"


def _volatility_reading(row: dict[str, float], horizon: int) -> str:
    if math.isnan(row["usual_multiple"]):
        return f"No bars without a signal to compare the range with.{_few(row)}"
    text = f"Range over {_bars(horizon)}: {row['usual_multiple']:.2f}× usual"
    if not math.isnan(row["similar_multiple"]):
        text += f", {row['similar_multiple']:.2f}× that of similar bars"
    return f"{text}.{_few(row)}"


def _windows(count: int) -> str:
    return f"{count:,} non-overlapping window{'' if count == 1 else 's'}"


def _few(row: dict[str, float]) -> str:
    """Why the averages say little, where they do: too few moves that share no bars, on either side."""
    signals, windows, beside = row["signals"], row["windows"], row["usual_windows"]
    if windows < queries.FEW_WINDOWS:
        counted = (
            f"{signals:,} signal{'' if signals == 1 else 's'}"
            if windows == signals
            else f"{_windows(windows)} among {signals:,} signals"
        )
    elif beside < queries.FEW_WINDOWS and not math.isnan(row["difference"]):
        counted = f"{_windows(beside)} without a signal"
    else:
        return ""
    return f" Only {counted}: too few to judge."


@st.fragment(run_every=common.REFRESH_SECONDS)
@common.says_when_unread("The latest signals")
def _snapshot(run_id: str, signal_type: str, symbol: str, price_col: str, rolled: bool) -> None:
    summary = db.query(queries.SIGNAL_SUMMARY, (run_id, signal_type, symbol, queries.HISTORY_ROWS))
    if summary.empty or not summary.iloc[0]["signal_count"]:
        st.info("No signals recorded for this selection.")
        return
    last = summary.iloc[0]
    reference = db.query(queries.SIGNAL_REFERENCE, (run_id, symbol, last["last_ts"]))
    marks = db.query(queries.LATEST_MARKS, (run_id,))
    mark = marks.loc[marks["symbol"] == symbol]
    ui.section_header("Latest Signals")
    value = None
    if not reference.empty and not mark.empty and mark.iloc[0]["ts"] >= reference.iloc[0]["ts"]:
        since, latest = reference.iloc[0]["ts"], mark.iloc[0]["ts"]
        changes = queries.contract_changes(
            pd.Series([since, latest]), mark.iloc[0]["calendar_id"], rolled=rolled
        )
        if not ((changes > since) & (changes <= latest)).any():
            value = queries.signal_return(reference.iloc[0][price_col], mark.iloc[0]["close"])
    cols = st.columns(4)
    cols[0].metric(
        "Signals",
        f"{int(last['signal_count']):,}",
        help=ui.help_tip(
            "Signals recorded for this symbol and type",
            f"Counts the latest {queries.HISTORY_ROWS:,} at most",
        ),
    )
    cols[1].metric("Last Signal", f"{queries.format_age(common.now() - last['last_ts'])} ago")
    cols[2].metric(
        "Last Value", f"{last['last_value']:.4g}" if pd.notna(last["last_value"]) else "—"
    )
    cols[3].metric(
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
    # The analysis above reads the same rows, and says so when a run holds more.
    signals, bars = (
        queries.oldest_first(db.query(sql, (*params, queries.HISTORY_ROWS)))
        for sql, params in (
            (queries.SIGNALS, (run_id, signal_type, symbol)),
            (queries.RUN_BARS, (run_id, symbol)),
        )
    )
    if bars.empty:
        return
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
