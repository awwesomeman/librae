"""Monitoring totals, refresh behaviour and account boundaries without a database."""

from xml.etree.ElementTree import fromstring

import pandas as pd
import pytest
from librae.console import common, db, queries
from streamlit.testing.v1 import AppTest

from tests.console.sample_data import preview_query, query
from tests.console.test_pages import _strategy_app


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
        default_timeout=30,
    ).run()
    assert not app.exception
    metrics = {m.label: m for m in app.metric}
    assert "Latest close vs. average entry price" in metrics["Unrealized P&L"].help
    assert "USD" in metrics["Unrealized P&L"].help
    if case == "flat":
        assert metrics["Unrealized P&L"].value == "0.00"
        assert metrics["Initial Margin"].value == "0.0%"
        assert metrics["Initial Margin"].delta == "0.00 USD"
    elif case == "missing_mark":
        assert metrics["Unrealized P&L"].value == "–"
        assert metrics["Initial Margin"].value == "16.6%"
    else:
        assert metrics["Initial Margin"].value == "–"
        assert metrics["Unrealized P&L"].value != "–"


def _results(app: AppTest) -> dict[str, str]:
    strip = next(item.proto.body for item in app.get("html") if 'class="kpis"' in item.proto.body)
    return {
        kpi.find(".//span[@class='detail-hint help-icon']/span").text: kpi.find(
            "./div[@class='kpi-value']"
        ).text
        for kpi in fromstring(strip).iter("div")
        if (kpi.get("class") or "").split()[:1] == ["kpi"]
    }


@pytest.mark.parametrize("mode", ["sim", "live"])
def test_deployment_results_survive_a_fresh_run(mode, monkeypatch) -> None:
    def read(sql, params=()):
        if sql in (queries.DEPLOYMENT_EVENTS, queries.DEPLOYMENT_FINANCING):
            current = "run-trend" if mode == "sim" else "run-carry"
            assert params == (
                ["second", current],
                "USD-main",
                queries.DEPLOYMENT_TRADE_ROWS + 1,
            )
        return preview_query(sql, params)

    monkeypatch.setattr(db, "query", read)
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = mode
    app.run()
    assert not app.exception
    # The runs since the capital change chain: UTC daily changes in thousands are −3 and +8;
    # the first day holds only the starting point, so it is no observation.
    assert _results(app) == {
        "Total Return": "+5.00%",
        "Net P&L (USD)": "+5,000",
        "Max Drawdown": "-3.00%",
        "Period Sharpe": "0.32",
        "Period Sortino": "1.18",
        "Trades": "2",
        "Win Rate": "50.0%",
        "Profit Factor": "2.67",
    }
    assert app.metric[0].value == ("113,200.00" if mode == "sim" else "105,400.00")
    assert app.metric[1].value == "0"
    html = "".join(item.proto.body for item in app.get("html"))
    assert ">Deployment<" in html and ">Current run<" in html
    assert "2 runs since " in html and "starting capital 100,000 USD" in html


def _card_return(app: AppTest, name: str) -> str:
    body = next(
        e.proto.body
        for e in app.get("html")
        if 'class="strategy-card' in e.proto.body and f'card-name">{name}<' in e.proto.body
    )
    return fromstring(body).find(".//span[@class='card-return up']").text


@pytest.mark.parametrize("mode", ["sim", "live"])
def test_cards_and_the_overview_show_the_deployment_total_return(mode, monkeypatch) -> None:
    from tests.console.test_pages import _directory, _overview_app

    monkeypatch.setattr(db, "query", preview_query)
    name = "Momentum Trend" if mode == "sim" else "Funding Carry"
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = mode
    app.run()
    assert not app.exception
    tile = _results(app)["Total Return"]
    # The newest run is fresh; its own return would read +0.00%.
    assert tile == "+5.00%" and _card_return(app, name) == tile
    hover = next(b for b in app.button if b.label == name).help
    assert "since the deployment started" in hover and "over 2 runs" in hover
    assert "Equity: the newest run's" in hover

    overview = _overview_app()
    assert not overview.exception
    rows = _directory(overview).set_index("run_id")
    run_id = "run-trend" if mode == "sim" else "run-carry"
    assert f"{rows.loc[run_id, 'return_pct']:+.2f}%" == tile
    # A backtest keeps its own return.
    backtest = query(queries.ACCOUNT_OVERVIEW).set_index("run_id").loc["run-backtest"]
    expected = (backtest["equity"] / backtest["first_equity"] - 1) * 100
    assert rows.loc["run-backtest", "return_pct"] == pytest.approx(expected)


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
    assert rows["Total Return"] == "+10.00%" and rows["Net P&L (USD)"] == "+100,000"
    assert rows["Trades"] == "1"
    html = "".join(item.proto.body for item in app.get("html"))
    assert "1 run since " in html and "starting capital 1,000,000 USD" in html
    assert any("began a new one" in caption.value for caption in app.caption)
    spec = json.loads(app.get("component_instance")[0].proto.json_args)["spec"]
    assert spec["boundaries"] == []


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
    assert f"Total Return: blank, as {queries.NOT_IN_HISTORY}" in hover
    html = "".join(e.proto.body for e in app.get("html"))
    assert "No deployment figures for this run" in html
    assert any(queries.NOT_IN_HISTORY in i.value for i in app.info)
    assert 'class="kpis"' not in html.split("Current run")[0]
    rows = _directory(_overview_app()).set_index("run_id")
    assert pd.isna(rows.loc["run-trend", "return_pct"])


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
    monkeypatch.setattr(queries, "DEPLOYMENT_TRADE_ROWS", 1)

    def read(sql, params=()):
        if sql in (queries.DEPLOYMENT_EVENTS, queries.DEPLOYMENT_FINANCING):
            assert params[-1] == 2
        return preview_query(sql, params)

    app, rows = _sim_results(monkeypatch, read)
    assert rows["Trades"] == rows["Win Rate"] == rows["Profit Factor"] == "–"
    assert rows["Net P&L (USD)"] == "+5,000"
    assert any("not shown" in caption.value for caption in app.caption)


def test_a_timed_out_deployment_trade_query_leaves_the_rest_of_the_page(monkeypatch) -> None:
    from psycopg2.errors import QueryCanceled

    def read(sql, params=()):
        if sql == queries.DEPLOYMENT_EVENTS:
            raise QueryCanceled("canceling statement due to statement timeout")
        return preview_query(sql, params)

    app, rows = _sim_results(monkeypatch, read)
    assert rows["Trades"] == "–" and rows["Net P&L (USD)"] == "+5,000"
    assert any("took too long" in caption.value for caption in app.caption)


def test_backtest_risk_figures_come_from_the_loaded_equity_and_trade_figures_from_the_summary(
    monkeypatch,
) -> None:
    calls = []

    def read(sql, params=()):
        if sql == queries.EQUITY:
            calls.append(params[:2])
        return query(sql, params)

    monkeypatch.setattr(db, "query", read)
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = "backtest"
    app.run()
    assert not app.exception
    rows = _results(app)
    equity = queries.oldest_first(
        query(queries.EQUITY, ("run-trend-backtest", "USD-main", queries.HISTORY_ROWS))
    )
    curve = queries.with_drawdown(equity)
    assert rows["Max Drawdown"] == f"{curve['drawdown'].min():.2%}"
    assert "Max Equity Drawdown" not in rows
    risk = queries.period_risk(equity)
    assert rows["Period Sharpe"] == f"{risk['period_sharpe']:.2f}"
    assert rows["Period Sortino"] == f"{risk['period_sortino']:.2f}"
    assert list(rows) == [
        "Total Return",
        "Net P&L (USD)",
        "Max Drawdown",
        "Period Sharpe",
        "Period Sortino",
        "Trades",
        "Win Rate",
        "Profit Factor",
    ]
    first = (
        query(queries.ACCOUNT_OVERVIEW)
        .set_index("run_id")
        .loc["run-trend-backtest", "first_equity"]
    )
    latest = equity["equity"].iloc[-1]
    assert rows["Total Return"] == f"{latest / first - 1:+.2%}"
    assert rows["Net P&L (USD)"] == f"{latest - first:+,.0f}"
    assert rows["Trades"] == "128"
    assert rows["Win Rate"] == "58.6%"
    assert rows["Profit Factor"] == "1.72"
    app.segmented_control(key="librae_account_id").set_value("USD-secondary").run()
    assert calls[-1] == ("run-trend-backtest", "USD-secondary")


def test_signal_snapshot_reads_new_prices_without_loading_history(monkeypatch) -> None:
    price = 100.0
    calls = []
    reference_ts = pd.Timestamp("2026-01-02", tz="UTC")

    def read(sql, params=()):
        calls.append(sql)
        if sql == queries.SIGNAL_SUMMARY:
            return pd.DataFrame(
                {
                    "signal_count": [2],
                    "last_ts": [reference_ts - pd.Timedelta(hours=1)],
                    "last_value": [1.0],
                }
            )
        if sql == queries.SIGNAL_REFERENCE:
            return pd.DataFrame({"ts": [reference_ts], "close": [100.0]})
        if sql == queries.LATEST_MARKS:
            return pd.DataFrame({"symbol": ["BTCUSDT"], "ts": [reference_ts], "close": [price]})
        raise AssertionError("Snapshot must not load history or account data")

    monkeypatch.setattr(db, "query", read)
    app = AppTest.from_string(
        "from librae.console.views.signals import _snapshot\n"
        "_snapshot('run-signals', 'entry', 'BTCUSDT', 'long', 'close')",
        default_timeout=30,
    ).run()
    assert not app.exception
    assert app.metric[-1].value == "0.00%"
    price = 110
    app.run()
    assert not app.exception
    assert app.metric[-1].value == "10.00%"
    assert len(app.metric) == 4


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
    assert queries.EQUITY in calls
    assert app.segmented_control(key="librae_account_id").value == "USD-secondary"
    assert app.metric[0].value == "25,000.00"
