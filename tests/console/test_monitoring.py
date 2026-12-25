"""Monitoring totals, refresh behaviour and account boundaries without a database."""

import json
import re
from types import SimpleNamespace
from xml.etree.ElementTree import fromstring

import pandas as pd
import pytest
from librae.console import common, db, queries
from streamlit.testing.v1 import AppTest

from tests.console.sample_data import equity_drawdowns, preview_query, query
from tests.console.test_pages import _finding, _findings, _strategy_app


@pytest.mark.parametrize("case", ["flat", "missing_mark", "missing_margin"])
def test_account_snapshot_distinguishes_flat_from_incomplete(case, monkeypatch) -> None:
    def read(sql, params=()):
        frame = query(sql, params)
        if sql == queries.OPEN_POSITIONS:
            if case == "flat":
                return frame.iloc[:0]
            if case == "missing_margin":
                frame.loc[0, "initial_margin"] = float("nan")
        if sql == queries.LATEST_MARKS and case == "missing_mark":
            return frame.iloc[:1]
        return frame

    monkeypatch.setattr(db, "query", read)
    app = AppTest.from_string(
        "from librae.console.views.performance import _account_now\n"
        "_account_now('run-trend', 'USD-main', 'USD')",
    ).run()
    assert not app.exception
    tiles = _results(app)
    if case == "flat":
        (line,) = _findings(app)
        assert line.text == "No position was open at the end" and not line.clear and not tiles
        return
    assert "Latest close vs. average entry price" in _tips(app)["Unrealized P&L (USD)"]
    assert tiles["Open positions"] == "2"
    if case == "missing_mark":
        assert tiles["Unrealized P&L (USD)"] == "–"
        assert tiles["Initial margin"] == "16.6%"
        assert _note(app, "Initial margin") == "18,800 USD"
    else:
        assert tiles["Initial margin"] == "–"
        assert tiles["Unrealized P&L (USD)"] == "-1,868"


def _results(app: AppTest) -> dict[str, str]:
    """Every results tile's value by its label: the results strip's, then MAE / MFE's."""
    strips = [item.proto.body for item in app.get("html") if 'class="kpis"' in item.proto.body]
    return {
        kpi.find(".//span[@class='detail-hint help-icon']/span").text: kpi.find(
            ".//div[@class='kpi-value']"
        ).text
        for strip in strips
        for kpi in fromstring(strip).iter("div")
        if (kpi.get("class") or "").split()[:1] == ["kpi"]
    }


@pytest.mark.parametrize("mode", ["sim", "live"])
def test_deployment_results_survive_a_fresh_run(mode, monkeypatch) -> None:
    def read(sql, params=()):
        if sql in (queries.TRADE_EVENTS, queries.TRADE_FINANCING):
            current = "run-trend" if mode == "sim" else "run-carry"
            assert params == (
                ["second", current],
                "USD-main",
                queries.TRADE_ROWS + 1,
            )
        return preview_query(sql, params)

    monkeypatch.setattr(db, "query", read)
    monkeypatch.setattr(queries, "MIN_RATIO_DAYS", 2)
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = mode
    app.run()
    assert not app.exception
    # The earlier run closed −3,000 and 6,000 and stopped holding a position worth 2,000.
    # The runs since the capital change chain: UTC daily returns are −3% and
    # +8.2%; the first day holds only the starting point, so it is no observation.
    # The trades' prices come from the sample's bars, which move with the clock, so their
    # quality and excursion figures are worked out here from the same rows.
    current = "run-trend" if mode == "sim" else "run-carry"
    events = preview_query(queries.TRADE_EVENTS, (["second", current], "USD-main", 0))
    trades = queries.pooled_trades(events, events.iloc[:0])
    params, _ = queries.excursion_params(
        trades, preview_query(queries.RUN_SUBSCRIPTIONS, (["second", current],))
    )
    trades = queries.with_excursions(trades, preview_query(queries.TRADE_EXCURSIONS, params))
    stats = queries.trade_stats(trades) | queries.excursion_stats(trades)
    assert stats["excursion_trades"] == 2 and stats["avg_mae"] > 0
    assert _results(app) == {
        "Total return": "+5.00%",
        "Net P&L (USD)": "+5,000",
        "Max drawdown": "-3.00%",
        # Daily ratios of 0.33 and 1.24, times √365 for a market open every day.
        "Sharpe (ann.)": "6.30",
        "Sortino (ann.)": "23.63",
        "Trades": "2",
        "Win rate": "50.0%",
        "Profit factor": "2.00",
        "Trade Sharpe": f"{stats['trade_sharpe']:.2f}",
        "Avg MAE": f"{stats['avg_mae']:.2%}",
        "Worst MAE": f"{stats['worst_mae']:.2%}",
        "Avg MFE": f"{stats['avg_mfe']:.2%}",
        "Edge ratio": f"{stats['edge_ratio']:.2f}",
    }
    # The fresh run starts over at its own capital, which is not the deployment's equity.
    assert not app.metric
    html = "".join(item.proto.body for item in app.get("html"))
    assert ">Deployment<" in html and ">Current run<" not in html
    own = "113,200 USD" if mode == "sim" else "105,400 USD"
    # The fresh run holds nothing and has held nothing, so its exposure needs no chart.
    exposure = _finding(app, "Exposure")
    assert exposure.text == "No position at the close of any bar" and not exposure.clear
    assert exposure.more == "this run only" and own not in html
    assert len(app.get("component_instance")) == 1
    assert "2 runs since " in html and "100,000 → 105,000 USD" in html
    parts = next(line for line in _findings(app) if line.text.startswith("Net P&L:"))
    assert parts.text == "Net P&L: closed +3,000 · left open at redeploys +2,000"
    assert "Closed:" in parts.tip and "Left open at redeploys:" in parts.tip
    tip = _tips(app)["Sharpe (ann.)"]
    assert "Times √365: a market open every day" in tip
    assert tip.endswith("Days used: 2")


def _note(app: AppTest, label: str) -> str | None:
    """The note beside a results tile's value, None where it has none."""
    for item in app.get("html"):
        if 'class="kpis"' not in item.proto.body:
            continue
        for kpi in fromstring(item.proto.body).iter("div"):
            name = kpi.find("./div/span[@class='detail-hint help-icon']/span")
            if name is not None and name.text == label:
                return getattr(kpi.find(".//span[@class='kpi-note']"), "text", None)
    raise AssertionError(f"no tile {label}")


def _tips(app: AppTest) -> dict[str, str]:
    """Each results tile's hover text, by its label."""
    strips = [item.proto.body for item in app.get("html") if 'class="kpis"' in item.proto.body]
    return {
        kpi.find(".//span[@class='detail-hint help-icon']/span").text: kpi.find(
            ".//span[@role='tooltip']"
        ).text
        for strip in strips
        for kpi in fromstring(strip).iter("div")
        if (kpi.get("class") or "").split()[:1] == ["kpi"]
    }


def _card_figure(app: AppTest, name: str, css: str) -> str:
    body = next(
        e.proto.body
        for e in app.get("html")
        if 'class="strategy-card' in e.proto.body and f'card-name">{name}<' in e.proto.body
    )
    return fromstring(body).find(f".//span[@class='{css}']").text


@pytest.mark.parametrize("mode", ["sim", "live"])
def test_cards_and_the_overview_show_the_deployment_total_return(mode, monkeypatch) -> None:
    from tests.console.test_pages import _directory, _overview_app

    monkeypatch.setattr(db, "query", preview_query)
    name = "Momentum Trend" if mode == "sim" else "Funding Carry"
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = mode
    app.run()
    assert not app.exception
    results = _results(app)
    tile = results["Total return"]
    drawdown = results["Max drawdown"]
    # The newest run is fresh; its own return would read +0.00%.
    assert tile == "+5.00%" and _card_figure(app, name, "card-return up") == tile
    # So would its own equity: the card and the page show the capital plus the net P&L.
    html = "".join(item.proto.body for item in app.get("html"))
    assert "100,000 → 105,000 USD" in html
    assert _card_figure(app, name, "card-equity") == "105,000 USD"
    assert drawdown == "-3.00%"
    hover = next(b for b in app.button if b.label == name).help
    assert "since the deployment started" in hover and "over 2 runs" in hover
    assert "Equity: starting capital + net P&L" in hover

    overview = _overview_app()
    assert not overview.exception
    rows = _directory(overview).set_index("run_id")
    run_id = "run-trend" if mode == "sim" else "run-carry"
    assert f"{rows.loc[run_id, 'return_pct']:+.2f}%" == tile
    assert f"{rows.loc[run_id, 'max_drawdown_pct']:.2f}%" == drawdown
    assert rows.loc[run_id, "equity_text"] == _card_figure(app, name, "card-equity")
    # A backtest keeps its own return and drawdown.
    backtest = query(queries.ACCOUNT_OVERVIEW).set_index("run_id").loc["run-backtest"]
    expected = (backtest["equity"] / backtest["first_equity"] - 1) * 100
    assert rows.loc["run-backtest", "return_pct"] == pytest.approx(expected)
    backtest_dd = (
        query(queries.RECENT_DRAWDOWNS).set_index("run_id").loc["run-backtest", "max_drawdown"]
    )
    assert rows.loc["run-backtest", "max_drawdown_pct"] == pytest.approx(backtest_dd * 100)


def test_a_fall_between_daily_closes_counts_in_every_sim_drawdown(monkeypatch) -> None:
    from tests.console.test_pages import _directory, _overview_app

    def read(sql, params=()):
        if sql != queries.EQUITY_DRAWDOWNS or params[0] != "USD-main":
            return preview_query(sql, params)
        key = (params[0], "sim", queries.DEPLOYMENT_RUNS)
        points = preview_query(queries.DEPLOYMENT_HISTORY, key)
        # The earlier run of the deployment fell to 80,000 and back within a day.
        noon = points.iloc[[3]].assign(ts=lambda row: row["ts"] - pd.Timedelta(hours=6))
        return equity_drawdowns(pd.concat([points, noon.assign(equity=80_000.0)]), params)

    monkeypatch.setattr(db, "query", read)
    app = _strategy_app().run()
    assert not app.exception
    assert _results(app)["Max drawdown"] == "-20.00%"
    assert "Over every equity point of the deployment" in _tips(app)["Max drawdown"]
    whole, alone = (_directory(_overview_app(*view)).set_index("run_id") for view in ((), ("All",)))
    assert whole.loc["run-trend", "max_drawdown_pct"] == pytest.approx(-20.0)
    # The newest run, which is fresh, has no part in it.
    assert alone.loc["run-trend", "max_drawdown_pct"] == pytest.approx(0.0)


def test_an_earlier_capital_is_its_own_deployment_chosen_from_the_run_list(monkeypatch) -> None:
    import json

    monkeypatch.setattr(db, "query", preview_query)
    app = _strategy_app()
    app.run()
    spec = json.loads(app.get("component_instance")[0].proto.json_args)["spec"]
    start, change = spec["boundaries"]
    assert start["kind"] == "New deployment (capital changed)"
    assert start["time"] == spec["series"][0]["data"][0][0]
    assert start["lines"][0] == "Starting capital 1,000,000 → 100,000 USD"
    assert change["kind"] == "Settings change"
    assert not any("began a new one" in caption.value for caption in app.caption)

    # run-trend-2 ran with the earlier capital: its deployment is that run alone.
    app.selectbox(key=common.RUN_KEY).set_value("run-trend-2").run()
    assert not app.exception
    rows = _results(app)
    assert rows["Total return"] == "+10.00%" and rows["Net P&L (USD)"] == "+100,000"
    assert rows["Trades"] == "1"
    html = "".join(item.proto.body for item in app.get("html"))
    assert "1 run since " in html and "1,000,000 → 1,100,000 USD" in html
    assert not any(line.text.startswith("Net P&L:") for line in _findings(app))
    assert any("began a new one" in caption.value for caption in app.caption)
    spec = json.loads(app.get("component_instance")[0].proto.json_args)["spec"]
    assert spec["boundaries"] == []


def test_what_covers_one_run_says_so_and_the_deployment_does_not_change_with_it(
    monkeypatch,
) -> None:
    # Both sim runs of the sample strategy are one deployment.
    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    newest, deployment = _results(app), _finding(app, "Deployment")
    assert "The same whichever of its runs you choose under Run" in deployment.about
    for run_id in ("run-trend", "run-trend-2"):
        app.selectbox(key=common.RUN_KEY).set_value(run_id).run()
        assert not app.exception
        assert _results(app) == newest and _finding(app, "Deployment") == deployment
        assert _finding(app, "Exposure").more.endswith("this run only")
    # Everything on Positions is of one run, said once at its top.
    app.radio(key=common.SECTION_KEY).set_value("Positions").run()
    first, *others = _findings(app)
    assert first.title is None and first.text == "This run only"
    assert not any("this run only" in f"{line.text} {line.more}".lower() for line in others)
    # A backtest is one run, so there is nothing to tell apart.
    app.session_state[common.MODE_KEY] = "backtest"
    app.run()
    assert not any("run only" in f"{line.text} {line.more}" for line in _findings(app))


def test_the_run_list_says_why_a_deployment_can_count_fewer_runs(monkeypatch) -> None:
    monkeypatch.setattr(db, "query", preview_query)
    app = _strategy_app().run()
    html = "".join(item.proto.body for item in app.get("html"))
    note = html[html.index('<span class="field-note">') :]
    assert ">2 to choose from</button>" in note
    assert "runs before a change in starting capital, or without equity" in note
    # A backtest is not chained to others.
    app.session_state[common.MODE_KEY] = "backtest"
    app.run()
    assert "Not chained" not in "".join(item.proto.body for item in app.get("html"))


def test_a_run_outside_the_deployment_history_shows_no_deployment_figures(monkeypatch) -> None:
    from tests.console.test_pages import _directory, _overview_app

    def read(sql, params=()):
        frame = preview_query(sql, params)
        # The newest run has no strategy_performance row, so the history does not hold it.
        if sql == queries.DEPLOYMENT_HISTORY:
            return frame[frame["run_id"] != "run-trend"].reset_index(drop=True)
        return frame

    monkeypatch.setattr(db, "query", read)
    app = _strategy_app().run()
    assert not app.exception
    card = next(
        e.proto.body
        for e in app.get("html")
        if 'card-name">Momentum Trend<' in e.proto.body and "strategy-card" in e.proto.body
    )
    assert 'class="card-return none">\u2014<' in card and "runs</span>" not in card
    hover = next(b for b in app.button if b.label == "Momentum Trend").help
    assert 'class="card-equity none">\u2014<' in card
    assert f"Total return and Equity: blank, as {queries.NOT_IN_HISTORY}" in hover
    html = "".join(e.proto.body for e in app.get("html"))
    assert _finding(app, "Deployment").text == "No figures for this run"
    assert any(queries.NOT_IN_HISTORY in i.value for i in app.info)
    assert 'class="kpis"' not in html and ">Current run<" not in html
    assert _finding(app, "Exposure").text == "No position at the close of any bar"
    rows = _directory(_overview_app()).set_index("run_id")
    assert pd.isna(rows.loc["run-trend", "return_pct"])
    assert pd.isna(rows.loc["run-trend", "max_drawdown_pct"])
    assert pd.isna(rows.loc["run-trend", "equity_text"]) and pd.isna(rows.loc["run-trend", "since"])
    # The run's own results need no deployment, except the drawdown its history holds.
    own = _directory(_overview_app("All")).set_index("run_id").loc["run-trend"]
    assert own["return_pct"] == 0 and own["equity_text"] == "113,200 USD"
    assert pd.isna(own["max_drawdown_pct"]) and pd.notna(own["since"])


def _sim_results(monkeypatch, read) -> tuple[AppTest, dict[str, str]]:
    monkeypatch.setattr(db, "query", read)
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = "sim"
    app.run()
    assert not app.exception
    return app, _results(app)


def test_deployment_trade_figures_are_left_out_rather_than_cut(monkeypatch) -> None:
    # The preview deployment has two closing events; with room for one, one row past the cap
    # shows the deployment does not fit.
    monkeypatch.setattr(queries, "TRADE_ROWS", 1)

    def read(sql, params=()):
        if sql in (queries.TRADE_EVENTS, queries.TRADE_FINANCING):
            assert params[-1] == 2
        return preview_query(sql, params)

    app, rows = _sim_results(monkeypatch, read)
    html = "".join(item.proto.body for item in app.get("html"))
    assert rows["Trades"] == rows["Win rate"] == rows["Profit factor"] == "–"
    assert rows["Net P&L (USD)"] == "+5,000" and "100,000 → 105,000 USD" in html
    assert not any(line.text.startswith("Net P&L:") for line in _findings(app))
    assert any("P&L parts are not shown" in caption.value for caption in app.caption)
    # The hover names the row cap, not a lack of trades.
    assert (
        "Not shown: the deployment has more than 1 event or financing rows"
        in _tips(app)["Trade Sharpe"]
    )


def test_a_timed_out_deployment_trade_query_leaves_the_rest_of_the_page(monkeypatch) -> None:
    from psycopg2.errors import QueryCanceled

    def read(sql, params=()):
        if sql == queries.TRADE_EVENTS:
            raise QueryCanceled("canceling statement due to statement timeout")
        return preview_query(sql, params)

    app, rows = _sim_results(monkeypatch, read)
    assert rows["Trades"] == "–" and rows["Net P&L (USD)"] == "+5,000"
    assert any("took too long" in caption.value for caption in app.caption)


@pytest.mark.parametrize("mode", ["sim", "backtest"])
def test_an_annualized_ratio_over_too_few_days_says_so_instead(mode, monkeypatch) -> None:
    monkeypatch.setattr(db, "query", query)
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = mode
    app.run()
    assert not app.exception
    rows, tips = _results(app), _tips(app)
    for label in ("Sharpe (ann.)", "Sortino (ann.)"):
        days = int(re.search(r"Days used: (\d+)", tips[label]).group(1))
        assert 0 < days < 60
        assert rows[label] == "–"
        assert _note(app, label) == f"{days} days, needs 60"


@pytest.mark.parametrize("mode", ["sim", "backtest"])
def test_a_weekly_runs_ratios_say_they_are_of_weeks(mode, monkeypatch) -> None:
    def weekly(sql, params=()):
        rows = query(sql, params)
        return rows.assign(timeframe="W1") if "timeframe" in rows else rows

    monkeypatch.setattr(db, "query", weekly)
    monkeypatch.setattr(queries, "MIN_RATIO_LONGER", 1)
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = mode
    app.run()
    assert not app.exception
    tip = _tips(app)["Sharpe (ann.)"]
    assert "Annualized Sharpe ratio of weekly " in tip and "Weeks used: " in tip
    assert "Times √52: weeks in a year" in tip


def test_backtest_results_cover_the_whole_run_whatever_resolution_the_chart_draws(
    monkeypatch,
) -> None:
    calls = []

    def read(sql, params=()):
        if sql == queries.EQUITY_BUCKETS:
            calls.append(params)
        return query(sql, params)

    monkeypatch.setattr(db, "query", read)
    # The sample run is shorter than an annualized ratio needs.
    monkeypatch.setattr(queries, "MIN_RATIO_DAYS", 1)
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = "backtest"
    app.run()
    assert not app.exception
    rows = _results(app)
    first_ts = query(queries.FIRST_EQUITY, ("run-trend-backtest", "USD-main"))["ts"].iloc[0]
    last_ts = query(queries.LATEST_EQUITY, ("run-trend-backtest", "USD-main"))["ts"].iloc[0]
    whole = queries.equity_bucket_params("run-trend-backtest", "USD-main", first_ts, last_ts, "D1")
    assert whole in calls
    daily = query(queries.EQUITY_BUCKETS, whole)
    # Drawdown is the stored summary's, over every equity point; the ratios use daily returns.
    stored = query(queries.PERFORMANCE, ("run-trend-backtest", "USD-main"))
    assert rows["Max drawdown"] == f"{stored['max_drawdown'].iloc[0]:.2%}"
    risk = queries.annualized(
        queries.period_risk(daily),
        queries.return_period(query(queries.RUN_SUBSCRIPTIONS, (["run-trend-backtest"],))),
    )
    assert rows["Sharpe (ann.)"] == f"{risk['sharpe']:.2f}"
    assert rows["Sortino (ann.)"] == f"{risk['sortino']:.2f}"
    assert _tips(app)["Sharpe (ann.)"].endswith(f"Days used: {len(daily) - 1}")
    assert _note(app, "Sharpe (ann.)") is None
    assert list(rows) == [
        "Total return",
        "Net P&L (USD)",
        "Max drawdown",
        "Sharpe (ann.)",
        "Sortino (ann.)",
        "Trades",
        "Win rate",
        "Profit factor",
        "Trade Sharpe",
        "Open positions",
        "Unrealized P&L (USD)",
        "Initial margin",
        "Avg MAE",
        "Worst MAE",
        "Avg MFE",
        "Edge ratio",
    ]
    # Trade Sharpe needs each trade: every event of the run, never the newest rows.
    events = query(queries.TRADE_EVENTS, (["run-trend-backtest"], "USD-main", 0))
    stats = queries.trade_stats(queries.pooled_trades(events, events.iloc[:0]))
    assert rows["Trade Sharpe"] == f"{stats['trade_sharpe']:.2f}" != "–"
    tip = _tips(app)["Trade Sharpe"]
    assert f"√N = {stats['trade_t']:.2f}, N = {stats['trades']}: mean " in tip
    first = common.first_equity("run-trend-backtest", "USD-main")
    latest = daily["equity"].iloc[-1]
    assert rows["Total return"] == f"{latest / first - 1:+.2%}"
    assert rows["Net P&L (USD)"] == f"{latest - first:+,.0f}"
    # Another resolution redraws the chart and leaves every figure as it was.
    control = next(c for c in app.segmented_control if c.key.startswith("librae_equity_bars_"))
    for resolution in ("H1", "D1"):
        control.set_value(resolution).run()
        assert not app.exception and _results(app) == rows
    assert rows["Trades"] == str(stats["trades"])
    assert rows["Win rate"] == f"{stats['win_rate']:.1%}"
    assert rows["Profit factor"] == f"{stats['profit_factor']:.2f}"
    app.segmented_control(key="librae_account_id").set_value("USD-secondary").run()
    assert calls[-1][:2] == ("run-trend-backtest", "USD-secondary")


def _points(values: list | dict) -> int:
    """How many values a Plotly array holds, as a list or as Plotly's typed-array encoding."""
    if isinstance(values, list):
        return len(values)
    import base64

    import numpy as np

    return len(np.frombuffer(base64.b64decode(values["bdata"]), dtype=values["dtype"]))


def test_trade_returns_cover_the_deployments_closed_trades_not_its_newest_runs(
    monkeypatch,
) -> None:
    """The same trades as Trades, Win rate and MAE / MFE, drawn with the deployment's results."""
    reads = []

    def read(sql, params=()):
        reads.append(sql)
        frame = preview_query(sql, params)
        if sql == queries.TRADE_EVENTS:
            # A close of the bar in progress waits for that bar's equity point.
            late = frame[frame["event_type"] == "close"].iloc[-1:]
            late = late.assign(
                run_id="run-trend", ts=pd.Timestamp.now(tz="UTC") + pd.Timedelta("1D")
            )
            frame = pd.concat([frame, late], ignore_index=True)
        return frame

    monkeypatch.setattr(db, "query", read)
    app = _strategy_app().run()
    assert not app.exception
    assert _results(app)["Trades"] == "2"
    figures = [json.loads(c.proto.spec)["data"] for c in app.get("plotly_chart")]
    (bars,) = [data[0] for data in figures if data[0]["type"] == "histogram"]
    (scatter,) = [data for data in figures if data[0]["type"] == "scattergl"]
    # The newest run has closed none of them.
    assert _points(bars["x"]) == sum(_points(trace["x"]) for trace in scatter) == 2
    headings = [line.title for line in _findings(app)]
    order = ["Deployment", "Deployment P&L", "Trade returns", "Exposure"]
    assert [heading for heading in headings if heading in order] == order
    assert "Current run" not in headings
    # One bounded read of the deployment's fills serves them all.
    assert queries.POSITION_EVENTS not in reads and queries.FINANCING_CASH_FLOWS not in reads


@pytest.mark.parametrize("mode", ["sim", "live", "backtest"])
def test_no_closed_trades_hides_trade_tiles_returns_and_excursions(mode, monkeypatch) -> None:
    def read(sql, params=()):
        frame = query(sql, params)
        if sql in (queries.TRADE_EVENTS, queries.TRADE_FINANCING):
            return frame.iloc[:0]
        if sql == queries.DEPLOYMENT_HISTORY:
            return frame.assign(equity=100000.0)
        return frame

    monkeypatch.setattr(db, "query", read)
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = mode
    app.run()
    assert not app.exception
    held = ["Open positions", "Unrealized P&L (USD)", "Initial margin"]
    assert list(_results(app)) == [
        "Total return",
        "Net P&L (USD)",
        "Max drawdown",
        "Sharpe (ann.)",
        "Sortino (ann.)",
        *(held if mode == "backtest" else []),
    ]
    assert [line.text for line in _findings(app)].count("No closed trades") == 1
    html = "".join(item.proto.body for item in app.get("html"))
    assert ">Trade returns<" not in html and ">MAE / MFE<" not in html
    assert ">Exposure<" in html
    assert not app.get("plotly_chart")
    if mode != "backtest":
        # Equity that never moved has no curve to draw.
        assert _finding(app, "Deployment P&L").text == "No profit or loss so far"


@pytest.mark.parametrize(
    ("returns", "axis"),
    [
        ([0.012], (0.0, 0.012)),
        ([-0.02], (-0.02, 0.0)),
        ([-0.01, 0.03], (-0.01, 0.03)),
        ([0.01] * 9, (0.0, 0.01)),
        ([0.0], (0.0, 0.0)),
    ],
)
def test_a_few_trade_returns_draw_narrow_bars_measured_from_zero(returns, axis) -> None:
    from librae.console import charts

    figure = charts.histogram(pd.Series(returns), "Return", "Trades")
    bins, (low, high) = figure.data[0].xbins, figure.layout.xaxis.range
    assert low < axis[0] and axis[1] < high
    assert 0 < bins.size <= max(axis[1] - axis[0], 0.04) / 40 * 1.001
    assert (high - low) / bins.size > 3
    assert bins.start <= min(returns) and max(returns) < bins.end
    # Trades are whole numbers.
    assert figure.layout.yaxis.dtick == (1 if len(returns) < 5 else None)
    assert figure.layout.yaxis.title.text == "Trades"


@pytest.mark.parametrize(
    ("returns", "tick"), [([n / 60 for n in range(60)], 1), ([0.01] * 9 + [0.5], None)]
)
def test_low_bars_of_trade_returns_are_counted_in_whole_trades(returns, tick) -> None:
    from librae.console import charts

    assert charts.histogram(pd.Series(returns), "Return", "Trades").layout.yaxis.dtick == tick


def test_a_run_that_earned_nothing_shows_neither_gain_nor_loss(monkeypatch) -> None:
    def flat(sql, params=()):
        frame = query(sql, params)
        columns = [c for c in ("equity", "first_equity", "last_equity") if c in frame]
        return frame.assign(**dict.fromkeys(columns, 100_000.0))

    monkeypatch.setattr(db, "query", flat)
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = "backtest"
    rows = _results(app.run())
    assert rows["Total return"] == "0.00%" and rows["Net P&L (USD)"] == "0"
    html = "".join(e.proto.body for e in app.get("html"))
    assert 'class="kpi up"' not in html and 'class="kpi down"' not in html
    assert '<span class="card-return">0.00%</span>' in html


def test_enough_trade_returns_keep_plotlys_own_bars() -> None:
    from librae.console import charts

    figure = charts.histogram(pd.Series([-0.02, -0.01, 0.0, 0.01, 0.03]), "Return", "Trades")
    assert figure.data[0].nbinsx == 40 and figure.data[0].xbins.size is None
    assert figure.layout.xaxis.range is None


def test_the_trade_count_separates_thousands(monkeypatch) -> None:
    stats = queries.trade_stats
    monkeypatch.setattr(queries, "trade_stats", lambda trades: stats(trades) | {"trades": 2807})
    monkeypatch.setattr(db, "query", query)
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = "backtest"
    assert _results(app.run())["Trades"] == "2,807"


def test_trade_excursions_chart_each_trades_mae_against_its_return_after_the_page(
    monkeypatch,
) -> None:
    monkeypatch.setattr(db, "query", query)
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = "backtest"
    app.run()
    assert not app.exception
    # The slow read of every trade's bars comes last, so the rest of the page draws first.
    headings = [e.proto.body for e in app.get("html") if "section-heading" in e.proto.body]
    assert ">MAE / MFE<" in headings[-1] and "open loss and open profit" in headings[-1]
    assert any(">Trade returns<" in h for h in headings[:-1])
    figures = [json.loads(c.proto.spec)["data"] for c in app.get("plotly_chart")]
    (scatter,) = [data for data in figures if data[0]["type"] == "scattergl"]
    assert [trace["name"] for trace in scatter] == ["Winners", "Losers"]
    assert [trace["marker"]["symbol"] for trace in scatter] == ["circle", "x"]
    events = query(queries.TRADE_EVENTS, (["run-trend-backtest"], "USD-main", 0))
    trades = queries.pooled_trades(events, events.iloc[:0])
    assert sum(_points(trace["x"]) for trace in scatter) == len(trades)
    assert "MFE %{customdata[0]:.2%}" in scatter[0]["hovertemplate"]
    rows = _results(app)
    assert rows["Avg MAE"].endswith("%") and rows["Edge ratio"] != "–"
    edge = _tips(app)["Edge ratio"]
    assert "; 21 trades with stored bars" in edge and "Faith's e-ratio uses ATR" in edge
    assert "reliably above zero (t ≥ 2)" in _tips(app)["Trade Sharpe"]

    # Trades held for more bars than an excursion read may span leave MAE out and say so.
    monkeypatch.setattr(queries, "MAX_EXCURSION_BARS", 1)
    app.run()
    rows = _results(app)
    assert "Avg MAE" not in rows and rows["Trade Sharpe"] != "–"
    assert any(i.value == "Not shown: the trades are held for more than 1 bars." for i in app.info)


def _excursion_section(monkeypatch, mode: str, read) -> tuple[bool, list[str]]:
    """Whether Performance draws MAE / MFE, and the notes it gives in place of figures."""
    monkeypatch.setattr(db, "query", read)
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = mode
    app.run()
    assert not app.exception and "Avg MAE" not in _results(app)
    html = "".join(e.proto.body for e in app.get("html"))
    return ">MAE / MFE<" in html, [i.value for i in app.info if i.value.startswith("Not shown")]


@pytest.mark.parametrize(
    ("mode", "reason"),
    [
        ("backtest", "saved with store_bars=True"),
        ("sim", "A sim or live run stores the bars behind its decisions; none are recorded here"),
    ],
)
def test_excursions_without_stored_bars_say_why(mode, reason, monkeypatch) -> None:
    def read(sql, params=()):
        frame = query(sql, params)
        return frame.iloc[:0] if sql == queries.TRADE_EXCURSIONS else frame

    drawn, (note,) = _excursion_section(monkeypatch, mode, read)
    assert drawn and "no bars are stored for these trades" in note and reason in note


def test_a_multi_leg_strategy_says_why_it_has_no_excursions(monkeypatch) -> None:
    def read(sql, params=()):
        frame = query(sql, params)
        if sql == queries.TRADE_EVENTS:
            return frame.assign(group_id=[f"g{i}" for i in range(len(frame))])
        return frame

    assert _excursion_section(monkeypatch, "backtest", read) == (True, [])
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = "backtest"
    line = _finding(app.run(), "MAE / MFE")
    assert line.text == "Not measured" and "several legs" in line.more and not line.clear


def test_manual_history_refresh_keeps_selection_and_clears_query_cache(monkeypatch) -> None:
    cleared = []
    calls = []

    def read(sql, params=()):
        calls.append(sql)
        return query(sql, params)

    monkeypatch.setattr(db, "query", read)
    monkeypatch.setattr(db, "clear_query_cache", lambda: cleared.append(True))
    app = _strategy_app().run()
    app.segmented_control(key="librae_account_id").set_value("USD-secondary").run()
    calls.clear()
    app.button(key="librae_strategy_refresh").click().run()
    assert not app.exception
    assert cleared == [True]
    assert queries.LATEST_EQUITY in calls
    assert queries.PERFORMANCE in calls
    assert queries.DEPLOYMENT_HISTORY in calls
    assert queries.EQUITY_BUCKETS in calls
    assert app.segmented_control(key="librae_account_id").value == "USD-secondary"
    assert "this run's own equity, 25,000 USD" in _finding(app, "Exposure").tip


def _long_app(section: str) -> AppTest:
    return AppTest.from_string(
        "import streamlit as st\n"
        "from librae.console import common\n"
        "from librae.console.views import strategy\n"
        f"st.session_state.setdefault(common.SECTION_KEY, {section!r})\n"
        "st.session_state.setdefault(common.STRATEGY_KEY, 'Night Long')\n"
        "st.session_state.setdefault(common.MODE_KEY, 'backtest')\n"
        "common.sidebar()\nstrategy.render()",
    )


def _specs(app: AppTest) -> list[dict]:
    import json

    return [json.loads(c.proto.json_args)["spec"] for c in app.get("component_instance")]


def _equity_line(app: AppTest) -> SimpleNamespace:
    """The line above the equity chart, which stands below the heading's row of controls."""
    lines = _findings(app)
    return lines[[line.title for line in lines].index("Account equity") + 1]


def test_a_long_minute_backtest_is_drawn_whole_and_its_figures_cover_every_bar(
    monkeypatch,
) -> None:
    from librae.console import charts

    from tests.console.sample_data import LONG_START

    calls = []

    def read(sql, params=()):
        calls.append(sql)
        return preview_query(sql, params)

    monkeypatch.setattr(db, "query", read)
    app = _long_app("Performance").run()
    assert not app.exception
    equity = _specs(app)[0]["series"][0]["data"]
    # Twelve years on daily bars, from the run's first point.
    assert equity[0][0] == charts._seconds(pd.Series([LONG_START])).iloc[0]
    assert len(equity) <= queries.MAX_POINTS
    # The line under the heading's row is of the whole run.
    assert _equity_line(app).more == ""
    rows = _results(app)
    # Daily returns, not per-minute ones, which read 0.00; the stored drawdown covers every bar.
    assert rows["Sharpe (ann.)"] not in ("0.00", "–") and rows["Max drawdown"] == "-22.61%"
    # A TAIFEX run's ratios scale by its exchange's trading days, over years of them.
    tip = _tips(app)["Sharpe (ann.)"]
    assert "Times √252: exchange trading days" in tip and "small sample" not in tip
    control = next(c for c in app.segmented_control if c.key.startswith("librae_equity_bars_"))
    control.set_value("M1").run()
    assert not app.exception and _results(app) == rows
    minutes = _specs(app)[0]["series"][0]["data"]
    assert len(minutes) <= queries.MAX_POINTS + 1 and minutes[-1][0] == equity[-1][0]
    assert _equity_line(app).more == f"over its latest {queries.MAX_POINTS:,} bars"


@pytest.mark.parametrize("section", ["Performance", "Positions"])
def test_a_zoomed_chart_reads_finer_bars_for_its_view_and_the_bars_control_still_rules(
    section, monkeypatch
) -> None:
    from librae.console import charts

    from tests.console.sample_data import LONG_ACCOUNT, LONG_RUN, LONG_SYMBOL

    monkeypatch.setattr(db, "query", preview_query)
    app = _long_app(section).run()
    assert not app.exception
    opened = _specs(app)[0]
    assert opened["lazy"]["request"] is None and opened["lazy"]["finer_below"]
    # The chart sends the span in view, as a datafeed's chart asks for its visible range.
    start = pd.Timestamp("2020-06-01 00:00", tz="UTC")
    sent = charts._seconds(pd.Series([start, start + pd.Timedelta(days=2)]))
    view = {"from": int(sent.iloc[0]), "to": int(sent.iloc[1])}
    if section == "Performance":
        key = f"equity_{LONG_RUN}_{LONG_ACCOUNT}_Auto"
    else:
        key = f"fills_{LONG_RUN}_{LONG_ACCOUNT}_{LONG_SYMBOL}_latest_Auto"
    app.session_state[key] = view
    app.run()
    assert not app.exception
    zoomed = _specs(app)[0]
    times = [row[0] for row in zoomed["series"][0]["data"]]
    assert zoomed["lazy"]["request"] == view and zoomed["lazy"]["step"] == 300
    assert times[0] <= view["from"] and times[-1] >= view["to"] and len(times) <= queries.MAX_POINTS
    name = "Account equity" if section == "Performance" else "Price and fills"
    assert "a closer view loads finer bars" in _finding(app, name).about
    # Choosing bars opens another chart, on its own default view.
    control = next(c for c in app.segmented_control if "_bars_" in c.key)
    control.set_value("H1").run()
    chosen = _specs(app)[0]
    assert chosen["lazy"]["request"] is None and chosen["lazy"]["finer_below"] is None
    assert chosen["lazy"]["step"] == 3600


def test_a_strategy_trading_once_a_day_on_minute_bars_charts_hourly_bars(monkeypatch) -> None:
    from librae.console import charts

    from tests.console.sample_data import LONG_END, long_bars

    calls = []

    def read(sql, params=()):
        calls.append((sql, params))
        return preview_query(sql, params)

    monkeypatch.setattr(db, "query", read)
    app = _long_app("Positions").run()
    assert not app.exception
    ((_, params),) = [c for c in calls if c[0] == queries.RUN_BARS_BUCKETS]
    assert params[0] == 3600
    assert not [c for c in calls if c[0] == queries.RUN_BARS_BETWEEN]
    (spec,) = _specs(app)
    candles = spec["series"][0]["data"]
    assert len(candles) <= queries.MAX_POINTS
    # The last hourly bar closes on the run's last minute bar.
    assert candles[-1][4] == pytest.approx(long_bars(LONG_END, LONG_END)["close"].iloc[-1])
    times = {row[0] for row in candles}
    # Each fill sits on the hourly bar that holds it.
    fills = [m for m in spec["markers"] if "at" in m]
    assert fills and all(m["time"] in times for m in fills)
    for marker in fills:
        at = pd.Timestamp(marker["at"], unit="s")
        assert marker["time"] == (at.floor("h") - pd.Timestamp(0)) // pd.Timedelta(seconds=1)
    assert "Bars longer than the run's own are built from them" in (
        _finding(app, "Price and fills").about
    )
    # The run's own bars stay one click away, in a bounded window.
    control = next(c for c in app.segmented_control if c.key.startswith("librae_positions_bars_"))
    control.set_value("M1").run()
    assert not app.exception
    ((_, params),) = [c for c in calls if c[0] == queries.RUN_BARS_BETWEEN]
    assert params[3] - params[2] <= queries.MAX_POINTS * pd.Timedelta(minutes=1)
    assert charts.RECENT_POINTS <= len(_specs(app)[0]["series"][0]["data"]) <= queries.MAX_POINTS


def test_a_backtest_says_what_time_and_equity_its_results_cover(monkeypatch) -> None:
    from tests.console.sample_data import LONG_ACCOUNT, LONG_RUN, LONG_START

    monkeypatch.setattr(db, "query", preview_query)
    app = _long_app("Performance").run()
    assert not app.exception
    line = _finding(app, "Backtest")
    start, end = LONG_START, common.run_span(LONG_RUN, LONG_ACCOUNT)[1]
    years = (end - start).days / 365.25
    assert line.text == f"{start:%Y-%m-%d} to {end:%Y-%m-%d} ({years:.1f} years)" and years > 12
    first = common.first_equity(LONG_RUN, LONG_ACCOUNT)
    last = preview_query(queries.LATEST_EQUITY, (LONG_RUN, LONG_ACCOUNT))["equity"].iloc[0]
    assert line.more == f"{first:,.0f} → {last:,.0f} TWD"
    # Its recorded start is the first bar of its data; the run is told by when it was run.
    run = query_run(LONG_RUN)
    assert "Ran at: " in line.about
    html = "".join(e.proto.body for e in app.get("html"))
    assert f"ran {run['run_at']:%Y-%m-%d %H:%M}" in html and "started 20" not in html


def query_run(run_id: str) -> pd.Series:
    return preview_query(queries.RUNS).set_index("run_id").loc[run_id]


@pytest.mark.parametrize(
    ("equity", "expected"),
    [
        ([100.0, 90.0, 120.0], "At its high"),
        ([100.0, 100.0], "At its high"),
        ([100.0, 130.0, 118.0], "Down 12 USD from its high on 2026-03-02"),
        ([-5.0, -20.0], "Down 15 USD from its high on 2026-03-01"),
    ],
)
def test_the_line_over_a_curve_follows_its_figures(equity, expected) -> None:
    from librae.console.views.performance import _from_highest

    ts = pd.Series(pd.date_range("2026-03-01", periods=len(equity), freq="D", tz="UTC"))
    assert _from_highest(pd.Series(equity), ts, " USD").text == expected


@pytest.mark.parametrize(
    ("stopped", "mode", "expected"),
    [
        (True, "sim", "This run stopped before it recorded any equity."),
        (False, "sim", "No equity yet."),
        (False, "backtest", "This backtest stored no equity."),
    ],
)
@pytest.mark.parametrize("section", ["Performance", "Positions"])
def test_a_run_without_equity_says_whether_any_may_come(
    section, stopped, mode, expected, monkeypatch
) -> None:
    def read(sql, params=()):
        frame = query(sql, params)
        if sql == queries.RUN_ACCOUNTS:
            return frame.iloc[:0]
        if sql == queries.RUN_STATE:
            now = pd.Timestamp.now(tz="UTC")
            return frame.assign(last_heartbeat_at=now, stopped_at=now if stopped else pd.NaT)
        return frame

    monkeypatch.setattr(db, "query", read)
    app = _strategy_app(section)
    app.session_state[common.MODE_KEY] = mode
    app.run()
    assert not app.exception
    assert expected in [info.value for info in app.info]


def test_choosing_another_run_takes_the_last_ones_figures_off_the_page_first(monkeypatch) -> None:
    """While another run's rows are read, its header must not stand over the last one's figures."""
    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()

    def waited(app: AppTest) -> bool:
        assert not app.exception
        return bool(boxes) and "Reading the run" in boxes[-1]

    from librae.console import ui

    boxes: list[str] = []
    loading = ui.loading
    monkeypatch.setattr(ui, "loading", lambda text: boxes.append(text) or loading(text))
    # A refresh of the same run leaves its figures in place.
    app.run()
    assert not boxes
    app.selectbox(key=common.RUN_KEY).set_value("run-trend-2").run()
    assert waited(app) and len(boxes) == 1
    app.segmented_control(key=common.STRATEGY_FILTER_KEY).set_value("backtest").run()
    assert waited(app) and len(boxes) == 2
    assert "Reading the run" not in "".join(e.proto.body for e in app.get("html"))
