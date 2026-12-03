"""Every console page imports and renders without a database."""

from __future__ import annotations

import importlib
import re
from pathlib import Path

import pandas as pd
import pytest
from librae.console import db, queries
from streamlit.testing.v1 import AppTest

APP = Path(__file__).resolve().parents[2] / "librae" / "console" / "app.py"
PAGES = ("runs", "strategy", "signal")
SECTIONS = ("Performance", "Positions", "Runtime Events")


def _strategy_app(section: str = "Performance") -> AppTest:
    return AppTest.from_string(
        "import streamlit as st\n"
        "from librae.console import common\n"
        "from librae.console.views import strategy\n"
        f"st.session_state.setdefault(common.SECTION_KEY, {section!r})\n"
        # Cards open a live strategy first; these tests start from the sim one.
        "st.session_state.setdefault(common.STRATEGY_KEY, 'Momentum Trend')\n"
        "common.sidebar()\nstrategy.render()",
        default_timeout=30,
    )


def test_every_page_imports() -> None:
    for page in PAGES:
        assert callable(importlib.import_module(f"librae.console.views.{page}").render)


def test_the_entry_point_refuses_to_start_without_a_dsn(monkeypatch) -> None:
    monkeypatch.delenv(db.DSN_ENV, raising=False)
    app = AppTest.from_file(str(APP))
    app.run()

    assert not app.exception
    assert db.DSN_ENV in app.error[0].value


def _output_columns(sql: str) -> list[str]:
    """Names the outermost SELECT returns, enough to build an empty result."""
    if sql == queries.SIGNAL_RUNS:
        sql = queries.RUNS  # same output columns, with an EXISTS filter
    select = sql[sql.rindex("SELECT") + len("SELECT") : sql.rindex("FROM")]
    select = re.sub(r"DISTINCT ON \([^)]*\)", "", select)
    return [part.split()[-1].split(".")[-1] for part in select.split(",")]


@pytest.mark.parametrize("page", PAGES)
def test_a_page_over_an_empty_database_says_what_is_missing(page, monkeypatch) -> None:
    monkeypatch.setattr(
        db, "query", lambda sql, params=(): pd.DataFrame(columns=_output_columns(sql))
    )
    app = AppTest.from_string(
        f"""
from librae.console import common
from librae.console.views import {page}
common.sidebar()
{page}.render()
"""
    )
    app.run()

    assert not app.exception
    assert app.info


@pytest.mark.parametrize(
    ("row", "expected"),
    [(1, "b"), (None, None), (2, None), (-1, None)],
)
def test_a_click_resolves_against_the_rows_on_screen(row, expected) -> None:
    from librae.console.views.runs import clicked_run

    assert clicked_run(row, ["a", "b"]) == expected


def test_a_name_click_requests_its_run_and_account() -> None:
    app = AppTest.from_string(
        """
import streamlit as st
from librae.console.views import runs

st.session_state["librae_runs_shown"] = ["run-a", "run-b"]
st.session_state["librae_runs_accounts_shown"] = ["account-a", "account-b"]
st.session_state["librae_strategy_click"] = {"row": 1}
runs._apply_click()
st.text(st.session_state["librae_pending_run_id"])
st.text(st.session_state["librae_pending_account_id"])
"""
    )
    app.run()

    assert not app.exception
    assert [t.value for t in app.text] == ["run-b", "account-b"]


def test_the_console_listens_on_localhost_unless_told_otherwise() -> None:
    from librae.console.__main__ import streamlit_argv

    default = streamlit_argv(["--server.port", "8501"], {})
    assert default[3:] == ["--server.address", "127.0.0.1", "--server.port", "8501"]
    chosen = streamlit_argv(["--server.address=100.64.0.1"], {})
    assert "127.0.0.1" not in chosen
    assert "127.0.0.1" not in streamlit_argv([], {"STREAMLIT_SERVER_ADDRESS": "100.64.0.1"})


@pytest.mark.parametrize("section", SECTIONS)
def test_strategy_sections_keep_account_data_and_charts_available(section, monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app(section).run()
    assert not app.exception
    assert _title(app)
    assert app.dataframe or app.get("component_instance")
    if section == "Performance":
        assert app.metric[0].value == "113,200.00"
        app.segmented_control(key="librae_account_id").set_value("USD-secondary").run()
        assert not app.exception
        assert app.metric[0].value == "25,000.00"


def _title(app: AppTest) -> str:
    """The strategy name of the title line, without its Run ID hover text."""
    body = _html(app, 'class="strategy-title"')
    return re.search(r'aria-label="[^"]*">([^<]*)</button>', body).group(1)


def _html(app: AppTest, marker: str) -> str:
    return next(e.proto.body for e in app.get("html") if marker in e.proto.body)


def _settings(app: AppTest) -> dict[str, dict[str, str]]:
    """Each settings card's title and its key-value rows, folded rows included."""
    from xml.etree.ElementTree import fromstring

    section = fromstring(_html(app, 'class="settings"'))
    return {
        card.find("h4").text: {
            (row[0].findtext(".//button") or row[0].text): row[1].text
            for row in card.iter("div")
            if row.get("class") == "kv"
        }
        for card in section.iter("div")
        if card.get("class") == "settings-card"
    }


def test_settings_are_the_last_section_grouped_and_without_an_account(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    assert not app.expander
    assert not any('class="settings"' in e.proto.body for e in app.get("html"))
    assert app.radio(key=common.SECTION_KEY).options[-1] == "Settings"
    app.radio(key=common.SECTION_KEY).set_value("Settings").run()
    assert not app.exception
    assert common.ACCOUNT_KEY not in [widget.key for widget in app.segmented_control]
    groups = _settings(app)
    assert list(groups) == ["Run", "Params", "Execution Policy", "Risk Policy"]
    assert groups["Run"]["Mode"] == "sim"
    assert groups["Run"]["Symbols"] == "BTCUSDT, ETHUSDT"
    assert groups["Run"]["Ended"] == "\u2014"
    assert groups["Params"]["bands.upper"] == "2"
    assert groups["Risk Policy"]["max_position_weight"] == "0.5"

    app.selectbox(key=common.RUN_KEY).select("run-trend-backtest").run()
    app.radio(key=common.SECTION_KEY).set_value("Settings").run()
    assert not app.exception
    groups = _settings(app)
    assert list(groups) == ["Run", "Params"]
    assert groups["Run"]["Check Interval"] == "\u2014"


def test_a_long_settings_group_shows_its_head_and_folds_the_rest(monkeypatch) -> None:
    import streamlit as st
    from librae.console import ui

    shown = []
    monkeypatch.setattr(st, "html", shown.append)
    ui.settings([("Params", [(f"key.{i}", "v") for i in range(20)]), ("Run", [("Mode", "sim")])])

    params, run = shown[0].split('<div class="settings-card">')[1:]
    head, rest = params.split('<input type="checkbox"', 1)
    folded, toggle = rest.split('<label class="kv-label"', 1)
    assert head.count('class="kv"') == ui.SETTINGS_SHOWN
    assert folded.count('class="kv"') == 20 - ui.SETTINGS_SHOWN
    assert "Show all 20" in toggle and "Show fewer" in toggle and 'class="kv"' not in toggle
    assert "<input" not in run


def test_a_strategy_offers_only_its_own_runs_live_first(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    assert app.session_state[common.STRATEGY_KEY] == "Momentum Trend"
    assert "Mode" not in [w.label for w in app.segmented_control]
    run = app.selectbox(key=common.RUN_KEY)
    assert len(run.options) == 2 and run.value == "run-trend"
    assert [o.split(" · ")[1] for o in run.options] == ["Sim", "Backtest"]
    run.select("run-trend-backtest").run()
    assert app.session_state[common.RUN_KEY] == "run-trend-backtest"
    next(b for b in app.button if b.label == "Funding Carry").click().run()
    assert not app.exception
    assert _title(app) == "Funding Carry"
    assert app.session_state[common.RUN_KEY] == "run-carry"
    assert len(app.selectbox(key=common.RUN_KEY).options) == 1
    assert "halted" in app.error[0].value


def test_switching_sections_preserves_run_and_account_scope(monkeypatch) -> None:
    from librae.console import common, queries

    from tests.console.sample_data import query

    calls = []

    def record(sql, params=()):
        calls.append((sql, params))
        return query(sql, params)

    monkeypatch.setattr(db, "query", record)
    app = _strategy_app().run()
    app.selectbox(key=common.RUN_KEY).select("run-trend-backtest").run()
    app.segmented_control(key=common.ACCOUNT_KEY).set_value("USD-secondary").run()
    calls.clear()
    app.radio(key=common.SECTION_KEY).set_value("Runtime Events").run()
    assert not app.exception
    assert common.ACCOUNT_KEY not in [widget.key for widget in app.segmented_control]
    assert app.session_state[common.RUN_KEY] == "run-trend-backtest"
    assert not any(
        sql in (queries.PERFORMANCE, queries.EQUITY, queries.OPEN_POSITIONS) for sql, _ in calls
    )
    assert (queries.RUNTIME_EVENTS, ("run-trend-backtest", queries.RECENT_EVENTS)) in calls
    app.radio(key=common.SECTION_KEY).set_value("Positions").run()
    assert not app.exception
    assert app.segmented_control(key=common.ACCOUNT_KEY).value == "USD-secondary"
    assert (queries.OPEN_POSITIONS, ("run-trend-backtest", "USD-secondary")) in calls


def test_signal_only_run_opens_analysis_without_an_account(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        "from librae.console import common\n"
        "from librae.console.views import signal\n"
        "common.sidebar()\nsignal.render()",
        default_timeout=30,
    ).run()
    app.selectbox(key=common.SIGNAL_NAME_KEY).select("Signal Lab").run()
    assert not app.exception
    assert app.title[0].value == "Signal"
    assert app.session_state[common.SIGNAL_RUN_KEY] == "run-signals"
    assert app.get("component_instance")
    assert common.ACCOUNT_KEY not in [widget.key for widget in app.segmented_control]


def test_signal_analysis_keeps_its_own_selection_and_never_reads_accounts(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    calls = []

    def record(sql, params=()):
        calls.append(sql)
        return query(sql, params)

    monkeypatch.setattr(db, "query", record)
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from librae.console import common\n"
        "from librae.console.views import signal, strategy, runs\n"
        "st.session_state.setdefault(common.STRATEGY_KEY, 'Momentum Trend')\n"
        "page = st.radio('Page', ['strategy', 'signal', 'overview'], key='test_page')\n"
        "common.sidebar()\n"
        "{'strategy': strategy, 'signal': signal, 'overview': runs}[page].render()",
        default_timeout=30,
    ).run()
    app.selectbox(key=common.RUN_KEY).select("run-trend-backtest").run()
    app.segmented_control(key=common.ACCOUNT_KEY).set_value("USD-secondary").run()
    calls.clear()
    app.radio(key="test_page").set_value("signal").run()
    app.selectbox(key=common.SIGNAL_NAME_KEY).select("Signal Lab").run()
    assert not app.exception
    assert queries.RUN_ACCOUNTS not in calls
    assert queries.PERFORMANCE not in calls
    assert queries.SIGNAL_SYMBOLS in calls
    assert app.session_state[common.RUN_KEY] == "run-trend-backtest"
    app.radio(key="test_page").set_value("overview").run()
    app.radio(key="test_page").set_value("strategy").run()
    assert not app.exception
    assert app.selectbox(key=common.RUN_KEY).value == "run-trend-backtest"
    assert app.segmented_control(key=common.ACCOUNT_KEY).value == "USD-secondary"
    app.radio(key="test_page").set_value("signal").run()
    assert app.selectbox(key=common.SIGNAL_NAME_KEY).value == "Signal Lab"


def test_run_directory_keeps_signal_only_runs(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string("from librae.console.views import runs\nruns.render()").run()
    assert not app.exception
    assert "run-signals" in app.dataframe[0].value["run_id"].tolist()
    assert app.metric[0].value == str(len(query(queries.RUNS)))


def test_overview_distinguishes_missing_historical_and_delayed_equity(monkeypatch) -> None:
    from librae.console import queries

    from tests.console.sample_data import query

    def mixed_freshness(sql, params=()):
        frame = query(sql, params)
        if sql == queries.ACCOUNT_OVERVIEW:
            frame.loc[frame["run_id"] == "run-carry", "last_heartbeat_at"] = pd.NaT
            frame.loc[frame["run_id"] == "run-breakout", "last_equity_at"] -= pd.Timedelta(hours=4)
        return frame

    monkeypatch.setattr(db, "query", mixed_freshness)
    app = AppTest.from_string("from librae.console.views import runs\nruns.render()").run()
    assert not app.exception
    assert app.title[0].value == "Overview"
    table = app.dataframe[0].value.set_index("run_id")
    expected = {
        "run-trend": "Current",
        "run-signals": "No Data",
        "run-carry": "Not Monitored",
        "run-breakout": "Delayed",
        "run-backtest": "Historical",
        "run-trend-backtest": "Historical",
    }
    assert {key: table["freshness"][key] for key in expected} == expected
    assert "behind" not in table.columns
    assert not app.dataframe[0].proto.selection_mode


def test_run_request_replaces_an_unrelated_strategy_mode_and_account(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from librae.console import common\n"
        "st.session_state[common.STRATEGY_KEY] = 'Momentum Trend'\n"
        "common.request_run('run-carry', 'USD-secondary')\n"
        "common.sidebar()\n"
        "common.run_selectors()\n"
        "selected = common.account_selector(common.selection())\n"
        "st.text(selected.run['strategy_name'])\n"
        "st.text(selected.run['run_id'])\n"
        "st.text(selected.account_id)\n"
    ).run()
    assert not app.exception
    assert [item.value for item in app.text] == ["Funding Carry", "run-carry", "USD-secondary"]


def test_run_options_list_live_then_sim_then_backtest_each_newest_first(monkeypatch) -> None:
    from librae.console import common, queries

    from tests.console.sample_data import query

    def reorder(sql, params=()):
        frame = query(sql, params)
        if sql == queries.RUNS:
            trend = frame["strategy_name"] == "Momentum Trend"
            extra = frame[trend & (frame["run_id"] == "run-trend")].copy()
            extra["run_id"], extra["mode"] = "run-trend-live", "live"
            extra["run_at"] -= pd.Timedelta(days=30)
            frame = pd.concat([frame, extra], ignore_index=True)
            frame = frame.sort_values("run_at", ascending=False, kind="stable")
        return frame

    monkeypatch.setattr(db, "query", reorder)
    app = _strategy_app().run()
    assert app.selectbox(key=common.RUN_KEY).value == "run-trend-live"
    assert [o.split(" · ")[1] for o in app.selectbox(key=common.RUN_KEY).options] == [
        "Live",
        "Sim",
        "Backtest",
    ]


def test_identical_run_labels_still_expose_distinct_ids(monkeypatch) -> None:
    from librae.console import common, queries

    from tests.console.sample_data import query

    def same_time(sql, params=()):
        frame = query(sql, params)
        if sql == queries.RUNS:
            mask = frame["strategy_name"] == "Momentum Trend"
            frame.loc[mask, "run_at"] = frame.loc[mask, "run_at"].iloc[0]
            frame.loc[mask, "mode"] = "sim"
        return frame

    monkeypatch.setattr(db, "query", same_time)
    app = _strategy_app().run()
    labels = app.selectbox(key=common.RUN_KEY).options
    assert len(set(labels)) == 2
    assert labels[0].endswith("run-trend")
    assert labels[1].endswith("run-trend-backtest")


def test_requesting_signal_analysis_sets_its_run_without_an_account(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        "from librae.console import common\n"
        "from librae.console.views import signal\n"
        "common.request_signal('run-signals')\n"
        "common.sidebar()\nsignal.render()",
        default_timeout=30,
    ).run()
    app.run()
    assert not app.exception
    assert app.selectbox(key=common.SIGNAL_RUN_KEY).value == "run-signals"
    assert common.ACCOUNT_KEY not in [widget.key for widget in app.segmented_control]


def test_title_line_carries_tags_status_and_the_last_report(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        "from librae.console import common\n"
        "common.title_line('run-carry', 'Funding Carry', 'live', 'H1')\n"
        "common.status_alerts('run-carry')"
    ).run()
    assert not app.exception
    assert "halted" in app.error[0].value
    text = " ".join(element.proto.body for element in app.get("html"))
    assert "90 seconds" in text and "Run ID: run-carry" in text
    assert ">H1<" in text and "Halted" in text and 'class="mode-badge mode-' not in text
    assert "Updated " in text and "Signals checked on the " in text and "Decision" not in text
    assert "This is not an order time; orders are in Positions and Runtime Events." in text
    assert not app.metric


def test_a_backtest_title_line_has_no_status_or_report_time(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        "from librae.console import common\n"
        "common.title_line('run-carry', 'Funding Carry', 'backtest', 'H1')\n"
        "common.status_alerts('run-carry')"
    ).run()
    assert not app.exception
    text = " ".join(element.proto.body for element in app.get("html"))
    assert ">H1<" in text and "run-state" not in text and "Updated" not in text
    assert "Signals checked" not in text


def test_tooltip_escapes_database_names() -> None:
    from librae.console.ui import hint

    html = hint('<script>alert("x")</script>', "Run ID: <untrusted>")
    assert "<script>" not in html and "<untrusted>" not in html
    assert "&lt;untrusted&gt;" in html


def test_launcher_applies_theme_without_overwriting_explicit_settings(monkeypatch) -> None:
    from librae.console import __main__ as launcher

    for option in launcher.THEME_DEFAULTS:
        monkeypatch.delenv(option, raising=False)
    monkeypatch.delenv("STREAMLIT_CLIENT_TOOLBAR_MODE", raising=False)
    monkeypatch.setattr(launcher.sys, "argv", ["console", "--server.port", "8512"])
    monkeypatch.setenv("STREAMLIT_THEME_PRIMARY_COLOR", "#123456")
    monkeypatch.delenv("STREAMLIT_THEME_BACKGROUND_COLOR", raising=False)
    monkeypatch.setattr(launcher.cli, "main", lambda: 0)
    with pytest.raises(SystemExit) as result:
        launcher.main()
    assert result.value.code == 0
    assert launcher.os.environ["STREAMLIT_THEME_PRIMARY_COLOR"] == "#123456"
    assert launcher.os.environ["STREAMLIT_THEME_BACKGROUND_COLOR"] == "#f7f9fb"


def test_strategy_cards_run_live_then_sim_then_backtest_and_follow_deployments() -> None:
    from tests.console.sample_data import query

    runs = query(queries.RUNS)
    newest = pd.Timestamp.now(tz="UTC")
    runs.loc[runs["run_id"] == "run-trend-backtest", ["run_at", "started_at"]] = newest
    runs = runs.sort_values("run_at", ascending=False).reset_index(drop=True)
    overview = query(queries.ACCOUNT_OVERVIEW)

    cards = queries.strategy_cards(runs, overview, newest)

    assert cards["strategy_name"].tolist()[:7] == [
        "Funding Carry",
        "Volatility Breakout",
        "Momentum Trend",
        "Opening Range",
        "Basis Spread",
        "Night Session",
        "Signal Lab",
    ]
    assert cards["mode"].tolist() == sorted(cards["mode"], key=["live", "sim", "backtest"].index)
    started = runs.set_index("run_id").loc[cards["run_id"], "started_at"].reset_index(drop=True)
    for _, group in started.groupby(cards["mode"]):
        assert group.is_monotonic_decreasing
    card = cards.set_index("strategy_name").loc["Momentum Trend"]
    assert (card["run_id"], card["mode"], card["status"]) == ("run-trend", "sim", "running")
    assert (card["equity"], card["open_positions"], card["accounts"]) == (113200.0, 2, 1)
    first = overview.set_index("run_id").loc["run-trend", "first_equity"]
    assert card["return"] == pytest.approx(113200.0 / first - 1.0)
    signal_only = cards.set_index("strategy_name").loc["Signal Lab"]
    assert pd.isna(signal_only["return"]) and signal_only["accounts"] == 0


def test_a_card_stands_for_the_live_run_even_when_a_sim_run_is_newer() -> None:
    from tests.console.sample_data import query

    runs = query(queries.RUNS)
    older = runs[runs["run_id"] == "run-trend"].copy()
    older["run_id"], older["mode"] = "run-trend-live", "live"
    older[["run_at", "started_at"]] = older[["run_at", "started_at"]] - pd.Timedelta(days=20)
    runs = pd.concat([runs, older]).sort_values("run_at", ascending=False).reset_index(drop=True)

    cards = queries.strategy_cards(
        runs, query(queries.ACCOUNT_OVERVIEW), pd.Timestamp.now(tz="UTC")
    )

    card = cards.set_index("strategy_name").loc["Momentum Trend"]
    assert (card["run_id"], card["mode"]) == ("run-trend-live", "live")
    assert cards["mode"].tolist() == sorted(cards["mode"], key=["live", "sim", "backtest"].index)


def test_strategy_cards_show_state_only_for_polling_runs_and_open_their_run(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        "from librae.console import common\n"
        "from librae.console.views import strategy\n"
        "common.sidebar()\nstrategy.render()",
        default_timeout=30,
    ).run()
    assert not app.exception
    assert _title(app) == "Funding Carry"
    cards = [e.proto.body for e in app.get("html") if 'class="strategy-card' in e.proto.body]
    by_name = {
        name: next(c for c in cards if name in c)
        for name in ["Funding Carry", "Volatility Breakout", "Momentum Trend", "Mean Reversion"]
    }
    assert "is-selected" in by_name["Funding Carry"] and "Halted" in by_name["Funding Carry"]
    assert "Stale" in by_name["Volatility Breakout"]
    first = query(queries.ACCOUNT_OVERVIEW).set_index("run_id").loc["run-trend", "first_equity"]
    assert "Running" in by_name["Momentum Trend"]
    assert f"{113200.0 / first - 1.0:+.2%}" in by_name["Momentum Trend"]
    assert by_name["Mean Reversion"].count("Backtest") == 1

    next(b for b in app.button if b.label == "Volatility Breakout").click().run()
    assert not app.exception
    assert _title(app) == "Volatility Breakout"
    assert app.session_state[common.RUN_KEY] == "run-breakout"


def test_results_strip_tops_performance_with_each_figure_once(monkeypatch) -> None:
    from xml.etree.ElementTree import fromstring

    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    assert not app.exception
    bodies = [e.proto.body for e in app.get("html")]
    strip = next(b for b in bodies if 'class="kpis"' in b)
    assert not any("results-grid" in b for b in bodies)
    assert app.radio(key=common.SECTION_KEY).value == "Performance"
    groups = {
        group.find("./div[@class='kpi-group-title']").text: [
            kpi.find(".//button").text
            for kpi in group.iter("div")
            if (kpi.get("class") or "").split()[:1] == ["kpi"]
        ]
        for group in fromstring(strip).iter("div")
        if group.get("class") == "kpi-group"
    }
    assert list(groups.values()) == [
        ["Total Return", "Net P&L (USD)", "Max Equity Drawdown"],
        ["Trades", "Win Rate", "Profit Factor", "Period Sharpe", "Period Sortino", "Max Drawdown"],
    ]
    labels = [label for labels in groups.values() for label in labels]
    assert len(labels) == len(set(labels))
    assert not [m for m in app.metric if m.label in labels]

    app.radio(key=common.SECTION_KEY).set_value("Positions").run()
    assert not any('class="kpis"' in e.proto.body for e in app.get("html"))


def test_a_description_shows_as_written_and_is_left_out_when_missing(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import DESCRIPTIONS, query

    def read(sql, params=()):
        frame = query(sql, params)
        if sql == queries.RUN_INFO and params[0] == "run-trend":
            frame["description"] = DESCRIPTIONS["run-trend"] + "\n<b>**not markup**</b>"
        return frame

    monkeypatch.setattr(db, "query", read)
    app = _strategy_app().run()
    bodies = [e.proto.body for e in app.get("html")]
    at = next(i for i, b in enumerate(bodies) if 'class="description"' in b)
    assert "Entry: long when" in bodies[at] and "\nExit: close" in bodies[at]
    assert "&lt;b&gt;**not markup**&lt;/b&gt;" in bodies[at]
    assert any('class="kpis"' in b for b in bodies[at + 1 :])

    app.selectbox(key=common.RUN_KEY).select("run-trend-backtest").run()
    assert not any('class="description"' in e.proto.body for e in app.get("html"))


def test_closed_trades_list_newest_first_with_a_running_total(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app("Positions").run()
    assert not app.exception
    trades = app.dataframe[1].value
    assert list(trades.columns[:3]) == ["exit_at", "symbol", "side"]
    assert trades["exit_at"].is_monotonic_decreasing
    assert trades["cumulative_pnl"].iloc[0] == pytest.approx(trades["net_pnl"].sum())


def test_times_show_in_the_configured_zone_and_name_it(monkeypatch) -> None:
    from librae.console import tz

    monkeypatch.setattr(tz, "NAME", "Asia/Taipei")
    row = pd.Series(
        {
            "mode": "sim",
            "symbols": ["TXF"],
            "timeframe": "H1",
            "session_mode": "regular",
            "data_source": "exchange",
            "data_source_by_symbol": {},
            "primary_subscriptions": [],
            "poll_seconds": 30,
            "started_at": pd.Timestamp("2026-03-01 01:00", tz="UTC"),
            "ended_at": pd.NaT,
            "run_id": "run-a",
        }
    )

    assert dict(queries.run_info_rows(row))["Started"] == "2026-03-01 09:00:00 Asia/Taipei"


def test_cards_note_positions_only_where_they_are_monitored(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    cards = [e.proto.body for e in app.get("html") if 'class="strategy-card' in e.proto.body]

    def card(name: str) -> str:
        return next(c for c in cards if f"<span>{name}</span>" in c)

    assert "No position" in card("Opening Range") and "2 open" in card("Momentum Trend")
    assert "Flat" not in card("Mean Reversion") and " open" not in card("Mean Reversion")


def test_every_strategy_has_one_card_in_its_mode_group(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    assert not app.exception
    picked = [b.label for b in app.button if b.key and b.key.startswith("librae_cardpick_")]
    cards = queries.strategy_cards(
        query(queries.RUNS), query(queries.ACCOUNT_OVERVIEW), pd.Timestamp.now(tz="UTC")
    )
    assert picked == cards["strategy_name"].tolist()
    labels = [e.proto.body for e in app.get("html") if 'class="card-group-label"' in e.proto.body]
    counts = cards["mode"].value_counts()
    assert [label.split("<span>")[1].split("<")[0] for label in labels] == [
        str(counts[mode]) for mode in ("live", "sim", "backtest")
    ]
    assert not [s for s in app.selectbox if s.label == "Other Backtests"]


def test_bar_sessions_name_the_data_not_the_trading_hours(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    app.radio(key=common.SECTION_KEY).set_value("Settings").run()
    assert _settings(app)["Run"]["Bar Sessions"] == "All sessions"
    settings = _html(app, 'class="settings"')
    assert "strategy description" in settings
