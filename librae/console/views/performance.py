"""One account's results strip, equity now, performance chart, exposure, and trade returns."""

from __future__ import annotations

import math

import pandas as pd
import streamlit as st
from psycopg2.errors import QueryCanceled

from librae.console import charts, common, db, queries, tz, ui

_UNREALIZED = "Includes unrealized P&L of open positions"
_AFTER_COSTS = "After commission, slippage, tax and financing"
_WHOLE_RUN = "Over every equity point of the run"
_RUN_RETURNS = "each {}'s last equity, whole run"
_TOTAL_RETURN = ui.tip(
    "Return since the run started", "Latest equity ÷ initial cash − 1", _UNREALIZED, _AFTER_COSTS
)
_NET_PNL = ui.tip(
    "Profit or loss since the run started",
    "Latest equity − initial cash",
    _UNREALIZED,
    _AFTER_COSTS,
)
_MAX_DRAWDOWN = ui.tip(
    "Largest fall in equity from a previous high",
    "(Equity − highest equity so far) ÷ highest so far",
    "Equity marked to market at each bar's close, unrealized P&L included",
    _WHOLE_RUN,
)
_BANKRUPT = ui.tip(
    "Equity fell to zero or below",
    "Return and drawdown: can go below −100%",
    "Sharpe and Sortino stop at the last positive equity",
)
_PER_TRADE = "Each partial or full exit counts as one trade"
_LEGS = "Legs of one multi-leg order count as one trade"
_TRADES = ui.tip("Number of closed trades", _PER_TRADE, _LEGS)
_WIN_RATE = ui.tip(
    "Share of closed trades with a net profit",
    "Net: after commission, slippage, tax and financing",
    _PER_TRADE,
)
_PROFIT_FACTOR = ui.tip(
    "Total profit of winners ÷ total loss of losers",
    "From closed trades, net of costs and financing",
    "Blank when no trade has lost",
)

_TRADE_SHARPE = "Mean ÷ standard deviation of trade returns"
_PER_TRADE_RETURNS = "Net return per closed trade, not annualized"
_MAE = "% of entry value; stored highs and lows against the average entry price at the time"


def _trade_t(kpi: dict) -> str:
    """Whether the mean trade is reliably above zero: its t-statistic and the trades behind it."""
    count, t = kpi.get("trades"), kpi.get("trade_t")
    if kpi.get("trades_unread"):
        return f"Not shown: {kpi['trades_unread']}"
    if count is None or pd.isna(count) or t is None or pd.isna(t):
        return "t-statistic: needs two trades with some spread"
    verdict = "reliably above zero" if t >= 2 else "not reliably above zero"
    return f"t = Trade Sharpe × √N = {t:.2f}, N = {int(count):,}: mean {verdict} (t ≥ 2)"


def _ratio_tip(name: str, kpi: dict, *, deployment: bool) -> str:
    """The hover of an annualized Sharpe or Sortino tile: its definition and its sample."""
    period, count = kpi["return_period"], kpi.get("risk_returns")
    often = {"day": "daily", "week": "weekly", "month": "monthly"}.get(period.unit, "")
    what = f"{often} returns".strip()
    spread = "its standard deviation" if name == "Sharpe" else "downside deviation"
    if not period.per_year:
        scale = f"{period.unknown}, so not annualized"
    else:
        year = {365: "a market open every day", 252: "exchange trading days"}.get(
            period.per_year, f"{period.unit}s in a year"
        )
        scale = f"Times √{period.per_year}: {year}, risk-free 0"
    used = "none" if count is None or pd.isna(count) else f"{int(count):,}"
    sample = f"{period.unit.title()}s used: {used}"
    if queries.too_few_returns(count, period) is not None:
        sample += f"; under {period.fewest} the ratio is mostly noise, so not shown"
    points = "UTC day" if period.unit == "day" else "bar"
    return ui.tip(
        f"Annualized {name} ratio of {what}",
        f"Mean ÷ {spread}; {(_DEPLOYMENT_RETURNS if deployment else _RUN_RETURNS).format(points)}",
        scale,
        sample,
    )


_CAPITAL = "Starting capital is the first run’s starting equity"
_SEGMENT = "A change in starting capital begins a new deployment"
_DEPLOYMENT_RETURNS = "each {}'s last equity, linked over redeploys"
_DEPLOYMENT_RETURN = ui.tip("Deployment net P&L ÷ starting capital", _CAPITAL, _SEGMENT)
_DEPLOYMENT_PNL = ui.tip(
    "Sum of each run’s last equity minus its first equity",
    "= Closed + open + left open at redeploys",
    _UNREALIZED,
    _AFTER_COSTS,
)
_PNL_PARTS_HELP = ui.tip(
    "Deployment net P&L by what produced it, after costs and financing",
    "Closed: all runs' closed trades (partial exits and legs as each closes)",
    "Open: positions the newest run holds (price P&L − entry costs + financing)",
    "Left open at redeploys: held by a replaced run, not taken over by another, at its last price",
)
_DEPLOYMENT_DRAWDOWN = ui.tip(
    "Largest fall in the deployment's equity from a previous high",
    "(Equity − highest equity so far) ÷ highest so far, as for a backtest",
    "Equity: starting capital + every run's P&L so far, unrealized included",
    "Over every equity point of the deployment",
)
_EXPOSURE_NOTE = ui.tip(
    "Value of the open positions ÷ equity, at the close of each bar drawn",
    "Gross: all of them added up. Net: long less short",
    "Largest: the biggest single position",
)
_PNL_NOTE = ui.tip(
    "Net P&L so far at each day's last point (UTC), unrealized included",
    "Vertical lines: where a run’s settings or version changed. Hover over one for details",
    "Max drawdown is over every equity point, so this chart can miss it",
)
_EQUITY_NOTE = ui.tip(
    "Last equity of each bar drawn (UTC), and its fall from the high so far",
    "Max drawdown is over every equity point, so this chart can miss it",
    "Drag to pan, scroll to zoom: a closer view loads finer bars",
)


def _from_highest(values: pd.Series, ts: pd.Series, unit: str, more: str = "") -> ui.Finding:
    """Where a curve ends against its high."""
    values = values.astype(float).reset_index(drop=True)
    last, highest = values.iloc[-1], values.max()
    if not highest > last:
        return ui.Finding("At its high", more)
    when = tz.local(pd.Series(ts).iloc[int(values.idxmax())])
    return ui.Finding(f"Down {highest - last:,.0f}{unit} from its high on {when:%Y-%m-%d}", more)


def _fmt(value: object, spec: str) -> str:
    if value is None or pd.isna(value):
        return "–"
    return format(value, spec)


def render(selected: common.Selection) -> None:
    run = selected.run
    if selected.account_id is None:
        common.no_equity(run)
        return
    if run["mode"] in ("sim", "live"):
        _deployment(selected)
    else:
        _summary(selected)
        _account_now(run["run_id"], selected.account_id, selected.currency)
        _history(selected)
    # Last, as reading every trade's bars can take seconds: the page above draws first.
    _trade_excursions(selected)


def _stored_summary(run_id: str, account_id: str) -> dict:
    """The run's stored performance summary, after a note where its account is bankrupt."""
    stored = db.query(queries.PERFORMANCE, (run_id, account_id))
    kpi = stored.iloc[0].to_dict() if not stored.empty else {}
    bankrupt = kpi.get("bankrupt")
    if pd.notna(bankrupt) and bankrupt:
        ui.state_note(
            ui.status_chip("bankrupt", ui.STATE_LABELS["bankrupt"], _BANKRUPT),
            "Equity reached zero or below.",
        )
    return kpi


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
@common.says_when_unread("The results")
def _summary(selected: common.Selection) -> None:
    """A backtest's results over the whole run."""
    run_id, account_id = selected.run["run_id"], selected.account_id
    _whole_run(selected)
    kpi = _stored_summary(run_id, account_id)
    kpi.update(run_results(run_id, account_id, kpi.get("max_drawdown")))
    # Every trade figure from one list of the run's trades, which the stored summary's
    # count, win rate and profit factor come from too; they stay where it cannot be read.
    _trade_figures(kpi, [run_id], account_id, "run")
    _results(kpi, selected.currency, deployment=False)


def _whole_run(selected: common.Selection) -> None:
    """What a backtest's results cover: from when to when, and from what equity to what."""
    run_id, account_id = selected.run["run_id"], selected.account_id
    span = common.run_span(run_id, account_id)
    if span is None:
        return
    first = common.first_equity(run_id, account_id)
    latest = float(db.query(queries.LATEST_EQUITY, (run_id, account_id))["equity"].iloc[0])
    start, end = (tz.local(ts) for ts in span)
    days = (span[1] - span[0]) / pd.Timedelta(days=1)
    length = f"{days / 365.25:.1f} years" if days >= 365.25 else f"{math.ceil(days):,} days"
    unit = f" {selected.currency}" if selected.currency else ""
    ui.section_header(
        "Backtest",
        ui.Finding(
            f"{start:%Y-%m-%d} to {end:%Y-%m-%d} ({length})",
            f"{_fmt(first, ',.0f')} → {_fmt(latest, ',.0f')}{unit}",
        ),
        explanation=ui.tip(
            "The time and the equity that the results are over, first point to last",
            f"Ran at: {tz.label(selected.run['run_at'])}",
        ),
    )


def run_results(run_id: str, account_id: str, drawdown: object) -> dict[str, float]:
    """One run's own results over the whole run (``queries.backtest_result``), its ratios annualized.

    ``drawdown`` is its max drawdown over every equity point.
    """
    # The whole run's daily closes, whatever resolution a chart draws. This read
    # is not cut at MAX_POINTS: a cut would leave the ratios over part of the run. It is
    # one index seek per day of the run.
    span = common.run_span(run_id, account_id)
    daily = (
        common.equity_buckets(run_id, account_id, *span, "D1")
        if span is not None
        else pd.DataFrame(columns=["ts", "equity"])
    )
    latest = db.query(queries.LATEST_EQUITY, (run_id, account_id))
    result = queries.backtest_result(
        daily,
        common.first_equity(run_id, account_id),
        None if latest.empty else float(latest["equity"].iloc[0]),
        drawdown,
    )
    _annualize(result, run_id)
    return result


def _trade_rows(
    run_ids: list[str], account_id: str, scope: str
) -> tuple[tuple[pd.DataFrame, pd.DataFrame] | None, str]:
    """Every fill and financing row of ``run_ids``, or None and why they cannot all be read.

    ``scope`` names what the runs are, the deployment or the run, in the reason.
    """
    cap = queries.TRADE_ROWS
    try:
        events = db.query(queries.TRADE_EVENTS, (run_ids, account_id, cap + 1))
        financing = db.query(queries.TRADE_FINANCING, (run_ids, account_id, cap + 1))
    except QueryCanceled:
        return None, f"reading the {scope}'s trades took too long"
    if max(len(events), len(financing)) > cap:
        return None, f"the {scope} has more than {cap:,} event or financing rows"
    return (events, financing), ""


def _trades(
    run_ids: list[str], account_id: str, scope: str, runs: pd.DataFrame | None = None
) -> tuple[pd.DataFrame | None, str]:
    """Every closed trade of ``run_ids``, or None and why; see ``_trade_rows``.

    With a deployment's ``runs``, those in their last equity, as its trade figures count.
    """
    rows, why = _trade_rows(run_ids, account_id, scope)
    if rows is not None and runs is not None:
        rows = tuple(queries.recorded_rows(frame, runs) for frame in rows)
    return (None if rows is None else queries.pooled_trades(*rows, runs)), why


def _excursions(trades: pd.DataFrame) -> tuple[pd.DataFrame, str]:
    """``trades`` with their MAE and MFE where they can be read, and why not where they cannot."""
    runs = trades["held_by"].explode().dropna().unique().tolist()
    timeframes = db.query(queries.RUN_TIMEFRAMES, (runs,))
    params, bars = queries.excursion_params(trades, timeframes)
    if params is None:
        return queries.with_excursions(trades, _NO_EXCURSIONS), ""
    if bars > queries.MAX_EXCURSION_BARS:
        why = f"the trades are held for more than {queries.MAX_EXCURSION_BARS:,} bars"
        return queries.with_excursions(trades, _NO_EXCURSIONS), why
    try:
        rows = db.settled_query(queries.TRADE_EXCURSIONS, params)
    except QueryCanceled:
        return queries.with_excursions(
            trades, _NO_EXCURSIONS
        ), "reading the trades' bars took too long"
    return queries.with_excursions(trades, rows), ""


_NO_EXCURSIONS = pd.DataFrame(columns=["stretch", "bars", "low", "high"])


def _trade_figures(
    kpi: dict,
    run_ids: list[str],
    account_id: str,
    scope: str,
    deployment: tuple[pd.DataFrame, bool] | None = None,
) -> pd.DataFrame | None:
    """Add the trade figures of ``run_ids`` to ``kpi``, saying why where they cannot be read.

    Returns the trades they count, or None there.

    ``deployment`` is the runs of ``queries.deployment_history`` and whether a newer
    deployment follows. The trades are then those in the runs' last equity, and the parts of
    the net P&L (``queries.split_net_pnl``) come from the same rows.
    """
    try:
        rows, why = _trade_rows(run_ids, account_id, scope)
        runs = None if deployment is None else deployment[0]
        if rows is not None and runs is not None:
            events, financing = (queries.recorded_rows(frame, runs) for frame in rows)
            rows = events, financing
        trades = None if rows is None else queries.pooled_trades(*rows, runs)
    except ValueError as exc:
        st.error(queries.trades_refused(exc))
        kpi["trades_unread"] = "its closed trades cannot be built from the stored events"
        return None
    if trades is None:
        what = "Trade figures are" if deployment is None else "Trade figures and P&L parts are"
        st.caption(f"{what} not shown: {why}.")
        kpi["trades_unread"] = why
        return None
    kpi.update(queries.trade_stats(trades))
    if deployment is not None:
        try:
            kpi.update(queries.split_net_pnl(runs, rows[0], trades, replaced=deployment[1]))
        except ValueError as exc:
            kpi["pnl_parts_note"] = f"Closed, open and left-open P&L are not shown: {exc}."
    return trades


def _annualize(kpi: dict, run_id: str, runs: pd.DataFrame | None = None) -> None:
    """Add the annualized ratios, from the trading calendars the run subscribed to and the bars it
    ran on, or all of a deployment's ``runs`` did."""
    info = db.query(queries.RUN_INFO, (run_id,))
    timeframes = (info if runs is None else runs)["timeframe"].unique()
    kpi["return_period"] = queries.return_period(timeframes, queries.run_calendars(info))
    kpi.update(queries.annualized(kpi, kpi["return_period"]))


def _pnl_parts_line(kpi: dict) -> str | None:
    """One-line breakdown of deployment net P&L; omitted when at most one part is non-zero."""
    parts = [
        f"{label} {_fmt(value, '+,.0f')}"
        for label, key in (
            ("closed", "closed_pnl"),
            ("open", "open_pnl"),
            ("left open at redeploys", "left_open_pnl"),
        )
        if (value := kpi.get(key)) is not None and pd.notna(value) and round(value) != 0
    ]
    return f"Net P&L: {' · '.join(parts)}" if len(parts) >= 2 else None


_NO_CLOSED = ui.Finding("No closed trades", clear=False)


def _results(kpi: dict, currency: str | None, *, deployment: bool) -> None:
    """The results strip: the account's figures, then its closed trades' on a row of their own."""

    def trade_tip(text: str) -> str:
        return (
            text + "\n• All runs' closed trades; not positions open now or left open at redeploys"
            if deployment
            else text
        )

    left_open = kpi.get("left_open", 0)
    count = kpi.get("trades")
    too_few = queries.too_few_returns(kpi.get("risk_returns"), kpi["return_period"]) or ""
    unit = f" ({currency})" if currency else ""

    def signed(value: float, spec: str) -> tuple[str, str]:
        return ("–", "") if pd.isna(value) else ui.signed(value, spec)

    account_row = [
        (
            "Total return",
            *signed(kpi["total_return"], ".2%"),
            _DEPLOYMENT_RETURN if deployment else _TOTAL_RETURN,
        ),
        (
            "Net P&L" + unit,
            *signed(kpi["net_pnl"], ",.0f"),
            _DEPLOYMENT_PNL if deployment else _NET_PNL,
        ),
        (
            "Max drawdown",
            _fmt(kpi["max_drawdown"], ".2%"),
            "",
            _DEPLOYMENT_DRAWDOWN if deployment else _MAX_DRAWDOWN,
        ),
        (
            "Sharpe (ann.)",
            _fmt(kpi["sharpe"], ".2f"),
            "",
            _ratio_tip("Sharpe", kpi, deployment=deployment),
            too_few,
        ),
        (
            "Sortino (ann.)",
            _fmt(kpi["sortino"], ".2f"),
            "",
            _ratio_tip("Sortino", kpi, deployment=deployment),
            too_few,
        ),
    ]
    trade_row = [
        (
            "Trades",
            _fmt(count, ",d"),
            "",
            trade_tip(_TRADES),
            f"excludes {left_open:,} left open" if left_open else "",
        ),
        ("Win rate", _fmt(kpi.get("win_rate"), ".1%"), "", trade_tip(_WIN_RATE)),
        (
            "Profit factor",
            _fmt(kpi.get("profit_factor"), ".2f"),
            "",
            trade_tip(_PROFIT_FACTOR),
        ),
        (
            "Trade Sharpe",
            _fmt(kpi.get("trade_sharpe"), ".2f"),
            "",
            trade_tip(ui.tip(_TRADE_SHARPE, _PER_TRADE_RETURNS, _trade_t(kpi))),
        ),
    ]
    no_closed = not kpi.get("trades_unread") and count == 0
    parts_line = _pnl_parts_line(kpi) if deployment else None
    parts_note = kpi.get("pnl_parts_note") if deployment else None
    if parts_line is not None or parts_note is not None:
        ui.run_summary([account_row])
        if parts_line is not None:
            ui.finding(ui.Finding(parts_line, explanation=_PNL_PARTS_HELP))
        else:
            st.caption(parts_note)
        if no_closed:
            ui.finding(_NO_CLOSED)
        else:
            ui.run_summary([trade_row])
    elif no_closed:
        ui.run_summary([account_row])
        ui.finding(_NO_CLOSED)
    else:
        ui.run_summary([account_row, trade_row])


@st.fragment(run_every=common.REFRESH_SECONDS)
@common.says_when_unread("The last equity and open positions")
def _account_now(run_id: str, account_id: str, currency: str | None) -> None:
    """The positions a backtest still held at its end."""
    latest = db.query(queries.LATEST_EQUITY, (run_id, account_id))
    equity = float(latest["equity"].iloc[0]) if not latest.empty else None
    positions = db.query(queries.OPEN_POSITIONS, (run_id, account_id))
    if positions.empty:
        ui.finding(ui.Finding("No position was open at the end", clear=False))
        return
    snapshot = queries.position_snapshot(
        positions, db.query(queries.LATEST_MARKS, (run_id,)), equity
    )
    unrealized = queries.complete_total(snapshot["mtm_pnl"])
    margin = queries.complete_total(snapshot["initial_margin"])
    denominator = equity if equity and equity > 0 else float("nan")
    unit = f" {currency}" if currency else ""
    ui.run_summary(
        [
            [
                (
                    "Open positions",
                    f"{len(positions):,}",
                    "",
                    ui.tip("Symbols whose latest fill leaves a positive quantity in this run"),
                ),
                (
                    f"Unrealized P&L ({currency})" if currency else "Unrealized P&L",
                    _fmt(unrealized, "+,.0f"),
                    "",
                    ui.tip(
                        "Profit or loss on open positions",
                        "Latest close vs. average entry price, before costs",
                        "Blank if any position has no price",
                    ),
                    f"{_fmt(unrealized / denominator, '.1%')} of equity",
                ),
                (
                    "Initial margin",
                    _fmt(margin / denominator, ".1%"),
                    "",
                    ui.tip(
                        "Initial margin of open positions ÷ equity",
                        "Each valued at its last fill price",
                        "Margin call: equity below maintenance margin",
                    ),
                    f"{_fmt(margin, ',.0f')}{unit}",
                ),
            ]
        ]
    )
    if snapshot["mtm_pnl"].isna().any() or snapshot["initial_margin"].isna().any():
        st.caption("Some positions lack a price or margin value; incomplete totals show —.")


@st.fragment(run_every=common.REFRESH_SECONDS)
@common.says_when_unread("The deployment’s results")
def _deployment(selected: common.Selection) -> None:
    """The deployment's results, then the selected run's exposure and open positions.

    One fragment, and every figure at the runs' last equity points in one read of
    ``DEPLOYMENT_HISTORY``, so the numbers can be held against each other.
    """
    account, mode = selected.account_id, selected.run["mode"]
    rows = db.query(queries.DEPLOYMENT_HISTORY, (account, mode, queries.DEPLOYMENT_RUNS))
    _stored_summary(selected.run["run_id"], account)
    _deployment_results(selected, rows)
    _deployment_exposure(selected, rows)


def _position_line(selected: common.Selection, rows: pd.DataFrame) -> ui.Finding | None:
    """The selected run's open position count and initial margin at its last equity point.

    Shares are of the run's own equity, not the deployment's: the engine sizes positions and
    checks margin on it, and the weights under Positions use it too.
    """
    run_id, account_id = selected.run["run_id"], selected.account_id
    own = rows[rows["run_id"] == run_id] if not rows.empty else rows
    if own.empty:
        own = db.query(queries.LATEST_EQUITY, (run_id, account_id))
    if own.empty:
        return None
    point = own.sort_values("ts").iloc[-1]
    equity = float(point["equity"])
    before = queries.recorded_before(point["ts"], selected.run["timeframe"])
    positions = db.query(queries.OPEN_POSITIONS_BEFORE, (run_id, account_id, before))
    count = len(positions)
    unit = f" {selected.currency}" if selected.currency else ""
    text, margin_text = f"{count} open position{'s' if count != 1 else ''}", ""
    if count == 0:
        text = "No open positions"
    elif positions["initial_margin"].isna().any():
        lack = (
            "a position lacks a margin value"
            if count == 1
            else "some positions lack a margin value"
        )
        margin_text = f"initial margin unavailable ({lack})"
    else:
        margin = queries.complete_total(positions["initial_margin"])
        denominator = equity if equity > 0 else float("nan")
        margin_text = (
            f"initial margin {_fmt(margin / denominator, '.1%')} ({_fmt(margin, ',.0f')}{unit})"
        )
    bar_time = tz.label(point["ts"], "%Y-%m-%d %H:%M")
    help_text = ui.tip(
        f"Selected run at its {bar_time} bar",
        f"Initial margin share: of this run's own equity, {_fmt(equity, ',.0f')}{unit}",
        "Each position's margin at its last fill price; unrealized P&L is on Positions",
        "Margin call: equity below maintenance margin",
    )
    more = " · ".join(filter(None, (margin_text, "this run only")))
    return ui.Finding(text, more, clear=count > 0, explanation=help_text)


def _deployment_exposure(selected: common.Selection, rows: pd.DataFrame) -> None:
    """The selected run's exposure chart, under its open positions and initial margin."""
    run_id, account_id = selected.run["run_id"], selected.account_id
    line = _position_line(selected, rows)
    span = common.run_span(run_id, account_id)
    spec = None
    if span is not None:
        resolution = queries.span_resolution(selected.run["timeframe"], *span)
        first, last = queries.equity_window(*span, resolution)
        spec = charts.exposure(common.equity_buckets(run_id, account_id, first, last, resolution))
    _exposure(spec, line, f"exposure_{run_id}_{account_id}")


def _exposure(spec: dict | None, line: ui.Finding | None, key: str) -> None:
    """The exposure chart (``charts.exposure``) under ``line``, or why there is none."""
    if spec is None and (line is None or not line.clear):
        line = ui.Finding(
            "No position at the close of any bar", line.more if line else "", clear=False
        )
    ui.section_header("Exposure", line or "", explanation=_EXPOSURE_NOTE)
    if spec is not None:
        charts.show(spec, key=key)


def _deployment_results(selected: common.Selection, rows: pd.DataFrame) -> None:
    account, mode = selected.account_id, selected.run["mode"]
    segment = queries.deployment_segment(rows, selected.run["run_id"])
    if segment.rows.empty:
        ui.section_header("Deployment", ui.Finding("No figures for this run", clear=False))
        st.info(
            "No equity points for this deployment."
            if rows.empty
            else f"No deployment figures: {queries.NOT_IN_HISTORY}."
        )
        return
    try:
        curve, runs = queries.deployment_history(segment.rows)
    except ValueError as exc:
        st.error(str(exc))
        return
    kpi = queries.deployment_result(curve, runs)
    worst = common.equity_drawdowns(
        pd.DataFrame({"run_id": [selected.run["run_id"]], "account_id": account, "mode": mode}),
        {(account, mode): rows},
        by_deployment=True,
    )
    kpi["max_drawdown"] = float("nan") if worst.empty else float(worst["max_drawdown"].iloc[0])
    count = len(runs)
    unit = f" {selected.currency}" if selected.currency else ""
    ui.section_header(
        "Deployment",
        ui.Finding(
            f"{count} run{'s' if count != 1 else ''} since "
            f"{tz.local(runs['started_at'].iloc[0]):%Y-%m-%d}",
            f"{_fmt(kpi['capital'], ',.0f')} → {_fmt(kpi['equity'], ',.0f')}{unit}",
        ),
        explanation=ui.tip(
            "The runs since the starting capital last changed, as one track record",
            "The same whichever of its runs you choose under Run",
            "Parts marked “this run only” show the run you chose",
        ),
    )
    if segment.later:
        st.caption(
            "Starting capital changed after this deployment, which began a new one. "
            "Choose a newer run under Run to see it."
        )
    trades = _trade_figures(
        kpi, runs.index.tolist(), account, "deployment", deployment=(runs, segment.later)
    )
    _annualize(kpi, selected.run["run_id"], runs)
    _results(kpi, selected.currency, deployment=True)
    if not curve["pnl"].astype(float).any():
        ui.section_header(
            "Deployment P&L",
            ui.Finding("No profit or loss so far", clear=False),
            explanation=_PNL_NOTE,
        )
        return
    spec = charts.deployment_pnl(curve, runs, selected.currency, segment.earlier_cash)
    ui.section_header(
        "Deployment P&L",
        _from_highest(curve["pnl"], curve["ts"], unit),
        explanation=_PNL_NOTE,
    )
    charts.show(spec, key=f"pnl_{mode}_{account}")
    _trade_returns(trades, kpi.get("trades_unread", ""), f"trade_returns_{mode}_{account}")


def _excursion_chart(trades: pd.DataFrame, key: str) -> None:
    """Each closed trade's worst move against it while held, against its net return."""
    measured = trades.dropna(subset=["mae"])
    # The figure's own colours, not the Streamlit theme's: a dark theme's light text would
    # vanish on the console's white charts.
    st.plotly_chart(charts.excursions(measured), key=key, theme=None)


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
@common.says_when_unread("The charts")
def _history(selected: common.Selection) -> None:
    """A backtest's equity chart, exposure chart, and trade returns."""
    run_id, account_id = selected.run["run_id"], selected.account_id
    span = common.run_span(run_id, account_id)
    if span is None:
        st.info("No equity points for this account.")
        return
    timeframe = selected.run["timeframe"]
    resolution = queries.span_resolution(timeframe, *span)
    unit = f" {selected.currency}" if selected.currency else ""
    resolution = _equity_chart(run_id, account_id, timeframe, span, resolution, unit)
    first, last = queries.equity_window(*span, resolution)
    equity = common.equity_buckets(run_id, account_id, first, last, resolution)
    try:
        trades, why = _trades([run_id], account_id, "run")
        refused = None
    except ValueError as exc:
        trades, why, refused = None, "", exc
    show_returns = refused is not None or trades is None or not trades.empty
    exposure = charts.exposure(equity)
    pair = st.container(key="librae_section_pair")
    if show_returns and exposure is not None:
        left, right = pair.columns(2)
    else:
        left, right = pair, pair if show_returns else None
    with left:
        highest = equity["gross_exposure"].astype(float).max()
        line = ui.Finding(f"Gross up to {highest:.0%} of equity") if highest > 0 else None
        _exposure(exposure, line, f"exposure_{run_id}_{account_id}")
    if right is not None:
        with right:
            if refused is not None:
                ui.section_header("Trade returns", explanation=_TRADE_RETURNS)
                st.error(queries.trades_refused(refused))
            else:
                _trade_returns(trades, why, f"trade_returns_{run_id}_{account_id}")


def _trade_runs(selected: common.Selection) -> tuple[list[str], str, pd.DataFrame | None] | None:
    """The runs whose trades the excursions cover, what they are, and a deployment's
    ``deployment_history`` runs: a backtest, or the deployment holding a sim or live run;
    None where the deployment cannot be read."""
    run_id = selected.run["run_id"]
    if selected.run["mode"] not in ("sim", "live"):
        return [run_id], "run", None
    rows = db.query(
        queries.DEPLOYMENT_HISTORY,
        (selected.account_id, selected.run["mode"], queries.DEPLOYMENT_RUNS),
    )
    segment = queries.deployment_segment(rows, run_id)
    if segment.rows.empty:
        return None
    try:
        _, runs = queries.deployment_history(segment.rows)
    except ValueError:
        return None
    return runs.index.tolist(), "deployment", runs


def _worst_moves(trades: pd.DataFrame) -> ui.Finding:
    """How far price typically went against the trades that won, and those that lost."""
    sides = {
        "winners": trades.loc[trades["net_pnl"] > 0, "mae"].dropna(),
        "losers": trades.loc[trades["net_pnl"] <= 0, "mae"].dropna(),
    }
    said = [f"{name} {mae.median():.2%}" for name, mae in sides.items() if len(mae)]
    return ui.Finding(f"Median worst move while held: {', '.join(said)}")


_EDGE = "Not volatility-normalized (Faith's e-ratio uses ATR); measured to exit"


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
@common.says_when_unread("The trades’ excursions")
def _trade_excursions(selected: common.Selection) -> None:
    """MAE, MFE and the edge ratio of every closed trade, beside a chart of MAE against return.

    Its own fragment, drawn last: the first read of a long backtest's bars takes seconds.
    """
    scope = _trade_runs(selected)
    if scope is None:
        return
    run_ids, what, runs = scope
    account_id = selected.account_id
    note = ui.tip(
        "Largest open loss and open profit of each closed trade while held",
        f"Of every closed trade of the {what}",
        "Further right: a larger open loss. Higher: the trade returned more",
    )
    try:
        trades, why = _trades(run_ids, account_id, what, runs)
    except ValueError as exc:
        ui.section_header("MAE / MFE", explanation=note)
        st.error(queries.trades_refused(exc))
        return
    if trades is not None and trades.empty:
        return
    # A multi-leg trade has no one price to measure a move from (``pooled_trades``).
    if trades is not None and trades["group_id"].notna().all():
        ui.section_header(
            "MAE / MFE",
            ui.Finding(
                "Not measured", "a trade of several legs has no single entry price", clear=False
            ),
            explanation=note,
        )
        return
    heading = st.empty()
    with heading:
        ui.section_header("MAE / MFE", explanation=note)
    if trades is None:
        st.info(f"Not shown: {why}.")
        return
    with st.spinner("Reading each closed trade's bars…"):
        trades, why = _excursions(trades)
    if trades["mae"].notna().any():
        with heading:
            ui.section_header("MAE / MFE", _worst_moves(trades), explanation=note)
    kpi = queries.excursion_stats(trades)
    if not kpi["excursion_trades"]:
        st.info(
            f"Not shown: {why}."
            if why
            else "Not shown: no bars are stored for these trades. "
            + common.missing_bars(selected.run["mode"])
        )
        return
    measured = f"N: {int(kpi['excursion_trades']):,} trades with stored bars"
    ui.run_summary(
        [
            [
                (
                    "Avg MAE",
                    _fmt(kpi["avg_mae"], ".2%"),
                    "",
                    ui.tip("Average of each trade's largest open loss while held", _MAE, measured),
                ),
                (
                    "Worst MAE",
                    _fmt(kpi["worst_mae"], ".2%"),
                    "",
                    ui.tip("Largest open loss of any one trade while held", _MAE, measured),
                ),
                (
                    "Avg MFE",
                    _fmt(kpi["avg_mfe"], ".2%"),
                    "",
                    ui.tip("Average largest open profit of a trade while held", _MAE, measured),
                ),
                (
                    "Edge ratio",
                    _fmt(kpi["edge_ratio"], ".2f"),
                    "",
                    ui.tip(
                        "Average MFE ÷ average MAE",
                        f"Avg MFE {_fmt(kpi['avg_mfe'], '.2%')} ÷ avg MAE "
                        f"{_fmt(kpi['avg_mae'], '.2%')}; {measured[3:]}",
                        _EDGE,
                    ),
                ),
            ]
        ]
    )
    _excursion_chart(trades, f"excursions_{'_'.join(run_ids[:1])}_{what}_{account_id}")


def _equity_chart(
    run_id: str,
    account_id: str,
    timeframe: str,
    span: tuple[pd.Timestamp, pd.Timestamp],
    auto: str,
    unit: str,
) -> str:
    """Account equity with its Bars control, reading the span in view as the reader zooms.

    Returns the resolution the Bars control sets for the charts below, which do not zoom.
    """
    gaps = queries.data_gaps(db.query(queries.RUN_DATA_GAPS, (run_id,)))
    bars_key = f"librae_equity_bars_{run_id}_{account_id}"
    with st.container(
        horizontal=True, vertical_alignment="center", gap="medium", key="librae_equity_head"
    ):
        ui.section_header("Account equity", inline=True, explanation=_EQUITY_NOTE)
        resolution = common.resolution_control(
            bars_key, queries.resolution_options(timeframe), auto
        )
    chosen = st.session_state.get(bars_key)
    override = None if chosen in (None, common.AUTO) else chosen
    # One chart per Bars choice: choosing bars opens it afresh, zooming keeps it.
    key = f"equity_{run_id}_{account_id}_{chosen or common.AUTO}"
    request = st.session_state.get(key)
    view = charts.requested_view(request)
    if view is None:
        shown, first, last = resolution, *queries.equity_window(*span, resolution)
    else:
        shown, first, last = queries.view_window(timeframe, view, override, span)
        first, last = max(first, span[0]), min(last, span[1])
    equity = common.equity_buckets(run_id, account_id, first, last, shown)
    prior = None
    if first > span[0]:
        # The drawdown in view runs from the highest daily close before it, not its first point.
        daily = common.equity_buckets(run_id, account_id, *span, "D1")
        before = daily.loc[pd.to_datetime(daily["ts"], utc=True) < first, "equity"].astype(float)
        prior = float(before.max()) if len(before) else None
    if first <= span[0] and last >= span[1]:
        extent = ""
    else:
        extent = f"over its latest {queries.MAX_POINTS:,} bars" if view is None else "in this view"
    if len(equity) > 1:
        ui.finding(_from_highest(equity["equity"], equity["ts"], unit, extent))
    spec = charts.equity_and_drawdown(queries.with_drawdown(equity, prior), gaps)
    finer = None if override else queries.finer_below(timeframe, shown)
    spec = charts.zoomable(spec, shown, span, finer_below=finer, request=request)
    charts.show(spec, key=key)
    return resolution


_TRADE_RETURNS = ui.tip(
    "How many closed trades returned how much, financing included",
    "Each partial or full exit counts once, and so does a multi-leg order",
)


def _typical_return(returns: pd.Series) -> ui.Finding:
    if len(returns) == 1:
        return ui.Finding(f"One trade, {returns.iloc[0]:+.2%}")
    return ui.Finding(
        f"Median {returns.median():+.2%}", f"from {returns.min():+.2%} to {returns.max():+.2%}"
    )


def _trade_returns(trades: pd.DataFrame | None, why: str, key: str) -> None:
    """The net returns of ``trades``, or ``why`` they are missing."""
    if trades is not None and trades.empty:
        return
    returns = pd.Series(dtype=float) if trades is None else trades["net_return"].astype(float)
    returns = returns.dropna()
    ui.section_header(
        "Trade returns",
        _typical_return(returns) if len(returns) else "",
        explanation=_TRADE_RETURNS,
    )
    if trades is None:
        st.info(f"Not shown: {why}.")
        return
    if returns.empty:
        st.info("No closed trades with a net return.")
        return
    st.plotly_chart(
        charts.histogram(returns, "Net return on entry notional, per trade", "Trades"),
        key=key,
        theme=None,
    )
