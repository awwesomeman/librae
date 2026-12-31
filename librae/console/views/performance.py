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
    "Return since the run started", "Latest equity ÷ initial cash - 1", _UNREALIZED, _AFTER_COSTS
)
_NET_PNL = ui.tip(
    "Profit or loss since the run started",
    "Latest equity - initial cash",
    _UNREALIZED,
    _AFTER_COSTS,
)
_MAX_DRAWDOWN = ui.tip(
    "Largest fall in equity from a previous high",
    "(Equity - highest equity so far) ÷ highest so far",
    "Equity marked to market at each bar's close, unrealized P&L included",
    _WHOLE_RUN,
)
_BANKRUPT = ui.tip(
    "Equity fell to zero or below",
    "Return and drawdown: can go below -100%",
    "Sharpe and Sortino stop at the last positive equity",
)
_PER_TRADE = "Each partial or full exit counts as one trade"
_LEGS = "Legs of one multi-leg order count as one trade"
_TRADES = ui.tip("Number of closed trades", _PER_TRADE, _LEGS)
_OPEN_POSITIONS = "Symbols whose latest fill leaves a positive quantity in this run"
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
    "Last - first equity of each run, summed; after costs and financing",
    "Closed: all runs' closed trades (partial exits and legs as each closes)",
    "Open: positions the newest run holds (price P&L - entry costs + financing)",
    "Left open at redeploys: held by a replaced run, not taken over by another, at its last price",
)
_DEPLOYMENT_DRAWDOWN = ui.tip(
    "Largest fall in the deployment's equity from a previous high",
    "(Equity - highest equity so far) ÷ highest so far, as for a backtest",
    "Equity: starting capital + every run's P&L so far, unrealized included",
    "Over every equity point of the deployment",
)
_EXPOSURE_NOTE = (
    "Value of the open positions ÷ equity, at the close of each bar drawn",
    "Gross: all of them added up. Net: long less short",
    "Largest: the biggest single position",
)
_NONE = "–"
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


def _against_high(values: pd.Series, ts: pd.Series, unit: str) -> str:
    """Where a curve ends against its high."""
    values = values.astype(float).reset_index(drop=True)
    last, highest = values.iloc[-1], values.max()
    if not highest > last:
        return "at its high"
    when = tz.local(pd.Series(ts).iloc[int(values.idxmax())])
    return f"down {highest - last:,.0f}{unit} from its high on {when:%Y-%m-%d}"


def _fmt(value: object, spec: str) -> str:
    if value is None or pd.isna(value):
        return _NONE
    return format(value, spec)


def render(selected: common.Selection) -> None:
    run = selected.run
    if selected.account_id is None:
        common.no_equity(run)
        return
    if run["mode"] in ("sim", "live"):
        _deployment(selected)
    else:
        with st.container(key="librae_chart_of_results"):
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
    _backtest_head(selected)
    kpi = _stored_summary(run_id, account_id)
    kpi.update(run_results(run_id, account_id, kpi.get("max_drawdown")))
    # Every trade figure from one list of the run's trades, which the stored summary's
    # count, win rate and profit factor come from too; they stay where it cannot be read.
    _trade_figures(kpi, [run_id], account_id, "run")
    _results(kpi, selected.currency, deployment=False)


def _backtest_head(selected: common.Selection) -> None:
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
    ui.chart_head(
        "Backtest",
        ui.Headline(
            of=f"{start:%Y-%m-%d} to {end:%Y-%m-%d}, {length}",
            facts=(("Equity", f"{_fmt(first, ',.0f')} → {_fmt(latest, ',.0f')}{unit}"),),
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
    _annualize(result, [run_id])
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
    params, bars = queries.excursion_params(trades, db.query(queries.RUN_SUBSCRIPTIONS, (runs,)))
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


_NO_EXCURSIONS = pd.DataFrame(columns=["stretch", "bars", "missing", "low", "high"])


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


def _annualize(kpi: dict, run_ids: list[str]) -> None:
    """Add the annualized ratios, from the bars and trading calendars of the runs they are of."""
    kpi["return_period"] = queries.return_period(db.query(queries.RUN_SUBSCRIPTIONS, (run_ids,)))
    kpi.update(queries.annualized(kpi, kpi["return_period"]))


def _pnl_parts(kpi: dict) -> tuple[tuple[str, str], ...]:
    """What the deployment's net P&L is made of; nothing when at most one part is non-zero."""
    parts = tuple(
        (label, _fmt(value, "+,.0f"))
        for label, key in (
            ("Closed", "closed_pnl"),
            ("Open", "open_pnl"),
            ("Left open at redeploys", "left_open_pnl"),
        )
        if (value := kpi.get(key)) is not None and pd.notna(value) and round(value) != 0
    )
    return parts if len(parts) >= 2 else ()


def _stat(name: str, value: str, explanation: str, of: str = "") -> ui.Stat:
    return ui.Stat(name, ui.Headline(value, of, clear=value != _NONE), explanation)


def _results(kpi: dict, currency: str | None, *, deployment: bool) -> None:
    """The account's figures, then its closed trades' in a row of their own."""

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

    def signed(value: float, spec: str) -> str:
        return _NONE if pd.isna(value) else ui.signed(value, spec)[0]

    account_row = [
        _stat(
            "Total return",
            signed(kpi["total_return"], ".2%"),
            _DEPLOYMENT_RETURN if deployment else _TOTAL_RETURN,
        ),
        _stat(
            "Net P&L" + unit,
            signed(kpi["net_pnl"], ",.0f"),
            _DEPLOYMENT_PNL if deployment else _NET_PNL,
        ),
        _stat(
            "Max drawdown",
            _fmt(kpi["max_drawdown"], ".2%"),
            _DEPLOYMENT_DRAWDOWN if deployment else _MAX_DRAWDOWN,
        ),
        *(
            _stat(
                f"{name} (ann.)",
                _fmt(kpi[name.lower()], ".2f"),
                _ratio_tip(name, kpi, deployment=deployment),
                too_few,
            )
            for name in ("Sharpe", "Sortino")
        ),
    ]
    trade_row = [
        _stat(
            "Trades",
            _fmt(count, ",d"),
            trade_tip(_TRADES),
            f"excludes {left_open:,} left open" if left_open else "",
        ),
        _stat("Win rate", _fmt(kpi.get("win_rate"), ".1%"), trade_tip(_WIN_RATE)),
        _stat("Profit factor", _fmt(kpi.get("profit_factor"), ".2f"), trade_tip(_PROFIT_FACTOR)),
        _stat(
            "Trade Sharpe",
            _fmt(kpi.get("trade_sharpe"), ".2f"),
            trade_tip(ui.tip(_TRADE_SHARPE, _PER_TRADE_RETURNS, _trade_t(kpi))),
        ),
    ]
    if not kpi.get("trades_unread") and count == 0:
        # The other figures are of closed trades, so without any there is none to give.
        trade_row = trade_row[:1]
    st.html(ui.stats_html(account_row))
    st.html(ui.stats_html(trade_row, below=True))
    if deployment and kpi.get("pnl_parts_note"):
        st.caption(kpi["pnl_parts_note"])


@st.fragment(run_every=common.REFRESH_SECONDS)
@common.says_when_unread("The last equity and open positions")
def _account_now(run_id: str, account_id: str, currency: str | None) -> None:
    """The positions a backtest still held at its end."""
    latest = db.query(queries.LATEST_EQUITY, (run_id, account_id))
    equity = float(latest["equity"].iloc[0]) if not latest.empty else None
    positions = db.query(queries.OPEN_POSITIONS, (run_id, account_id))
    held = _stat("Open positions", f"{len(positions):,}", _OPEN_POSITIONS, "at the end")
    if positions.empty:
        st.html(ui.stats_html([held], below=True))
        return
    snapshot = queries.position_snapshot(
        positions, db.query(queries.LATEST_MARKS, (run_id,)), equity
    )
    unrealized = queries.complete_total(snapshot["mtm_pnl"])
    margin = queries.complete_total(snapshot["initial_margin"])
    denominator = equity if equity and equity > 0 else float("nan")
    unit = f" {currency}" if currency else ""
    stats = [
        held,
        _stat(
            f"Unrealized P&L ({currency})" if currency else "Unrealized P&L",
            _fmt(unrealized, "+,.0f"),
            ui.tip(
                "Profit or loss on open positions",
                "Latest close vs. average entry price, before costs",
                "Blank if any position has no price",
            ),
            f"{_fmt(unrealized / denominator, '.1%')} of equity",
        ),
        _stat(
            "Initial margin",
            _fmt(margin / denominator, ".1%"),
            ui.tip(
                "Initial margin of open positions ÷ equity",
                "Each valued at its last fill price",
                "Margin call: equity below maintenance margin",
            ),
            f"{_fmt(margin, ',.0f')}{unit}",
        ),
    ]
    st.html(ui.stats_html(stats, below=True))
    if snapshot["mtm_pnl"].isna().any() or snapshot["initial_margin"].isna().any():
        st.caption(f"Some positions lack a price or margin value; incomplete totals show {_NONE}.")


@st.fragment(run_every=common.REFRESH_SECONDS)
@common.says_when_unread("The deployment’s results")
def _deployment(selected: common.Selection) -> None:
    """The deployment's results, then the selected run's exposure and open positions.

    One fragment, and every figure at the runs' last equity points in one read of
    ``DEPLOYMENT_HISTORY``, so the numbers can be held against each other.
    """
    account, mode = selected.account_id, selected.run["mode"]
    rows = db.query(queries.DEPLOYMENT_HISTORY, (account, mode, queries.DEPLOYMENT_RUNS))
    _deployment_results(selected, rows)
    _deployment_exposure(selected, rows)


def _position_facts(
    selected: common.Selection, rows: pd.DataFrame
) -> tuple[tuple[tuple[str, str], ...], str]:
    """The selected run's open position count and initial margin at its last equity point, and
    what they are of.

    Shares are of the run's own equity, not the deployment's: the engine sizes positions and
    checks margin on it, and the weights under Positions use it too.
    """
    run_id, account_id = selected.run["run_id"], selected.account_id
    own = rows[rows["run_id"] == run_id] if not rows.empty else rows
    if own.empty:
        own = db.query(queries.LATEST_EQUITY, (run_id, account_id))
    if own.empty:
        return (), ""
    point = own.sort_values("ts").iloc[-1]
    equity = float(point["equity"])
    params = (run_id, account_id, point["bar_end"])
    positions = db.query(queries.OPEN_POSITIONS_BEFORE, params)
    count = len(positions)
    if not count:
        return (("Open positions", "0"),), ""
    unit = f" {selected.currency}" if selected.currency else ""
    facts = [("Open positions", f"{count:,}")]
    if positions["initial_margin"].isna().any():
        lack = "the position lacks" if count == 1 else "some positions lack"
        facts.append(("Initial margin", f"unavailable, {lack} a value"))
    else:
        margin = queries.complete_total(positions["initial_margin"])
        share = _fmt(margin / equity if equity > 0 else None, ".1%")
        facts.append(("Initial margin", f"{share} ({_fmt(margin, ',.0f')}{unit})"))
    return tuple(facts), (
        f"Open positions, and their margin at last fill prices: this run's at its "
        f"{tz.label(point['ts'], '%Y-%m-%d %H:%M')} bar, of its own equity, "
        f"{_fmt(equity, ',.0f')}{unit}"
    )


def _deployment_exposure(selected: common.Selection, rows: pd.DataFrame) -> None:
    """The selected run's exposure chart, with its open positions and initial margin."""
    run_id, account_id = selected.run["run_id"], selected.account_id
    span = common.run_span(run_id, account_id)
    equity = None
    if span is not None:
        resolution = queries.span_resolution(selected.run["timeframe"], *span)
        first, last = queries.equity_window(*span, resolution)
        equity = common.equity_buckets(run_id, account_id, first, last, resolution)
    facts, note = _position_facts(selected, rows)
    _exposure(equity, f"exposure_{run_id}_{account_id}", ", this run only", facts, note)


def _exposure(
    equity: pd.DataFrame | None,
    key: str,
    whose: str = "",
    facts: tuple[tuple[str, str], ...] = (),
    note: str = "",
) -> None:
    """The exposure chart (``charts.exposure``) of ``equity``, or that there is none to draw."""
    spec = None if equity is None else charts.exposure(equity)
    if spec is None:
        of = f"no position at the close of any bar{whose}"
        headline = ui.Headline(_NONE, of, facts, clear=False)
    else:
        highest = equity["gross_exposure"].astype(float).max()
        headline = ui.Headline(f"{highest:.0%}", f"highest gross exposure{whose}", facts)
    explanation = ui.tip(*_EXPOSURE_NOTE, *filter(None, [note]))
    with st.container(key="librae_chart_of_exposure"):
        ui.chart_head("Exposure", headline, explanation=explanation)
        if spec is not None:
            charts.show(spec, key=key)


def _deployment_results(selected: common.Selection, rows: pd.DataFrame) -> None:
    account, mode = selected.account_id, selected.run["mode"]
    segment = queries.deployment_segment(rows, selected.run["run_id"])
    unit = f" {selected.currency}" if selected.currency else ""
    with st.container(key="librae_chart_of_results"):
        if segment.rows.empty:
            ui.chart_head("Deployment", ui.Headline(of="no figures for this run"))
            _stored_summary(selected.run["run_id"], account)
            st.info(
                "No equity points for this deployment."
                if rows.empty
                else f"No deployment figures: {queries.NOT_IN_HISTORY}."
            )
            return
        try:
            curve, runs = queries.deployment_history(segment.rows)
        except ValueError as exc:
            _stored_summary(selected.run["run_id"], account)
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
        ui.chart_head(
            "Deployment",
            ui.Headline(
                of=f"{count} run{'s' if count != 1 else ''} since "
                f"{tz.local(runs['started_at'].iloc[0]):%Y-%m-%d}",
                facts=(
                    (
                        "Equity",
                        f"{_fmt(kpi['capital'], ',.0f')} → {_fmt(kpi['equity'], ',.0f')}{unit}",
                    ),
                ),
            ),
            explanation=ui.tip(
                "The runs since the starting capital last changed, as one track record",
                "The same whichever of its runs you choose under Run",
                "Parts marked “this run only” show the run you chose",
            ),
        )
        _stored_summary(selected.run["run_id"], account)
        if segment.later:
            st.caption(
                "Starting capital changed after this deployment, which began a new one. "
                "Choose a newer run under Run to see it."
            )
        trades = _trade_figures(
            kpi, runs.index.tolist(), account, "deployment", deployment=(runs, segment.later)
        )
        _annualize(kpi, runs.index.tolist())
        _results(kpi, selected.currency, deployment=True)
    pnl = curve["pnl"].astype(float)
    moved = bool(pnl.any())
    with st.container(key="librae_chart_of_pnl"):
        ui.chart_head(
            "Deployment P&L",
            ui.Headline(
                f"{ui.signed(pnl.iloc[-1], ',.0f')[0]}{unit}",
                _against_high(pnl, curve["ts"], unit),
                _pnl_parts(kpi),
            )
            if moved
            else ui.Headline(_NONE, "no profit or loss so far", clear=False),
            explanation=_PNL_NOTE,
        )
        if moved:
            spec = charts.deployment_pnl(curve, runs, selected.currency, segment.earlier_cash)
            charts.show(spec, key=f"pnl_{mode}_{account}")
    if moved:
        _trade_returns(trades, kpi.get("trades_unread", ""), f"trade_returns_{mode}_{account}")


def _excursion_chart(trades: pd.DataFrame, key: str) -> None:
    """Each closed trade's largest open loss while held, against its net return."""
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
    pair = st.container(key="librae_section_pair")
    if show_returns and charts.exposure(equity) is not None:
        left, right = pair.columns(2)
    else:
        left, right = pair, pair if show_returns else None
    with left:
        _exposure(equity, f"exposure_{run_id}_{account_id}")
    if right is not None:
        with right:
            if refused is not None:
                with st.container(key="librae_chart_of_returns"):
                    ui.chart_head("Trade returns", explanation=_TRADE_RETURNS)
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


def _excursion_headline(trades: pd.DataFrame, kpi: dict) -> ui.Headline:
    """The edge ratio and the sizes behind it, and the typical MAE of the trades that won and of
    those that lost."""
    sides = {
        "winners": trades.loc[trades["net_pnl"] > 0, "mae"].dropna(),
        "losers": trades.loc[trades["net_pnl"] <= 0, "mae"].dropna(),
    }
    ratio = _fmt(kpi["edge_ratio"], ".2f")
    return ui.Headline(
        ratio,
        f"average MFE {_fmt(kpi['avg_mfe'], '.2%')} ÷ average MAE {_fmt(kpi['avg_mae'], '.2%')}",
        (
            ("Worst MAE", _fmt(kpi["worst_mae"], ".2%")),
            (
                "Median MAE",
                ", ".join(f"{name} {mae.median():.2%}" for name, mae in sides.items() if len(mae)),
            ),
            ("Trades", f"{int(kpi['excursion_trades']):,}"),
        ),
        clear=ratio != _NONE,
    )


@st.fragment(run_every=common.HISTORY_REFRESH_SECONDS)
@common.says_when_unread("The trades’ excursions")
def _trade_excursions(selected: common.Selection) -> None:
    """MAE, MFE and the edge ratio of every closed trade, over a chart of MAE against return.

    Its own fragment, drawn last: the first read of a long backtest's bars takes seconds.
    """
    scope = _trade_runs(selected)
    if scope is None:
        return
    run_ids, what, runs = scope
    account_id = selected.account_id
    try:
        trades, why = _trades(run_ids, account_id, what, runs)
        refused = None
    except ValueError as exc:
        trades, why, refused = None, "", exc
    if trades is not None and trades.empty:
        return
    note = ui.tip(
        "Largest open loss (MAE) and open profit (MFE) of each closed trade",
        "While held, as % of its entry value, from the highs and lows of the stored bars",
        "Further right: a larger open loss. Higher: the trade returned more",
        "Average MFE ÷ average MAE (edge ratio): not volatility-normalized; measured to exit",
    )
    with st.container(key="librae_chart_of_excursions"):
        heading = st.empty()

        def head(headline: ui.Headline | None = None) -> None:
            with heading:
                ui.chart_head("MAE / MFE", headline, explanation=note)

        head()
        if refused is not None:
            st.error(queries.trades_refused(refused))
            return
        if trades is None:
            st.info(f"Not shown: {why}.")
            return
        # A multi-leg trade has no one price to measure a move from (``pooled_trades``).
        if trades["group_id"].notna().all():
            of = "not measured: a trade of several legs has no single entry price"
            head(ui.Headline(_NONE, of, clear=False))
            return
        with st.spinner("Reading each closed trade's bars…"):
            trades, why = _excursions(trades)
        kpi = queries.excursion_stats(trades)
        if not kpi["excursion_trades"]:
            st.info(
                f"Not shown: {why}."
                if why
                else "Not shown: no bars are stored for these trades. "
                + common.missing_bars(selected.run["mode"])
            )
            return
        head(_excursion_headline(trades, kpi))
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
    resolution = common.chosen_resolution(bars_key, auto)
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
    headline = ui.Headline()
    if len(equity) > 1:
        said = _against_high(equity["equity"], equity["ts"], unit)
        headline = ui.Headline(
            f"{float(equity['equity'].iloc[-1]):,.0f}{unit}",
            ", ".join(filter(None, (said, extent))),
        )
    spec = charts.equity_and_drawdown(queries.with_drawdown(equity, prior), gaps)
    finer = None if override else queries.finer_below(timeframe, shown)
    spec = charts.zoomable(spec, shown, span, finer_below=finer, request=request)
    with st.container(key="librae_chart_of_equity"):
        ui.chart_head(
            "Account equity",
            headline,
            explanation=_EQUITY_NOTE,
            key="equity",
            beside=lambda: common.resolution_control(
                bars_key, queries.resolution_options(timeframe), auto
            ),
        )
        charts.show(spec, key=key)
    return resolution


_TRADE_RETURNS = ui.tip(
    "How many closed trades returned how much, financing included",
    "Each partial or full exit counts once, and so does a multi-leg order",
)


def _typical_return(returns: pd.Series) -> ui.Headline:
    if returns.empty:
        return ui.Headline()
    if len(returns) == 1:
        return ui.Headline(f"{returns.iloc[0]:+.2%}", "one trade")
    extent = f"{returns.min():+.2%} to {returns.max():+.2%}"
    return ui.Headline(f"{returns.median():+.2%}", "median", (("Range", extent),))


def _trade_returns(trades: pd.DataFrame | None, why: str, key: str) -> None:
    """The net returns of ``trades``, or ``why`` they are missing."""
    if trades is not None and trades.empty:
        return
    returns = pd.Series(dtype=float) if trades is None else trades["net_return"].astype(float)
    returns = returns.dropna()
    with st.container(key="librae_chart_of_returns"):
        ui.chart_head("Trade returns", _typical_return(returns), explanation=_TRADE_RETURNS)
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
