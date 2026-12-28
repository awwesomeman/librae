"""Every console page imports and renders without a database."""

from __future__ import annotations

import base64
import importlib
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date
from html import unescape
from pathlib import Path
from types import SimpleNamespace
from xml.etree.ElementTree import Element, fromstring

import numpy as np
import pandas as pd
import pytest
from librae.console import common, db, queries, tz
from librae.core.signal_effect import SignalEffect, contract_changes, measure_signal_effect
from streamlit.testing.v1 import AppTest

from tests.console.signal_samples import RUNS, sample, with_signal_runs

APP = Path(__file__).resolve().parents[2] / "librae" / "console" / "app.py"
PAGES = ("runs", "strategy", "signal")
SECTIONS = ("Performance", "Positions", "Runtime events")


def _marks() -> pd.DataFrame:
    """The newest bar of each symbol of the sample's sim and live runs."""
    from tests.console.sample_data import query

    return query(queries.RECENT_MARKS, (queries.RECENT_RUNS,))


# A price window ends this long before the next bucket starts.
_INSTANT = pd.Timedelta(microseconds=1)


def _strategy_app(section: str = "Performance") -> AppTest:
    return AppTest.from_string(
        "import streamlit as st\n"
        "from librae.console import common\n"
        "from librae.console.views import strategy\n"
        f"st.session_state.setdefault(common.SECTION_KEY, {section!r})\n"
        # Cards open a live strategy first; these tests start from the sim one.
        "st.session_state.setdefault(common.STRATEGY_KEY, 'Momentum Trend')\n"
        "st.session_state.setdefault(common.MODE_KEY, 'sim')\n"
        "common.sidebar()\nstrategy.render()",
    )


def test_the_stylesheet_sets_type_only_from_the_scale_and_the_font_ships_inline() -> None:
    import re
    from pathlib import Path

    from librae.console import charts, ui

    css = (Path(ui.__file__).with_name("style.css")).read_text(encoding="utf-8")
    sizes = re.findall(r"(?<!-)font-size:\s*([^;}]+)", css)
    scale = [s for s in sizes if s.strip().startswith("var(--fs-")]
    # Only the scale's own definitions (--fs-*: 24px) carry a literal size.
    assert len(scale) == len(sizes) and "font-size: var(--fs-body)" in css
    assert not re.search(r"font-size:\s*[\d.]+(px|rem|em)", css)
    # The markup, the charts and the frame around them add no size of their own.
    console = Path(ui.__file__).parent
    literal = re.compile(r"font-size:\s*[\d.]+|font_size\s*=\s*[\d.]+|font=\{[^}]*\"size\": [\d.]")
    for source in (*console.rglob("*.py"), *console.glob("frontend/*.*")):
        assert not literal.search(source.read_text(encoding="utf-8")), source.name
    label = re.search(r"--fs-label: ([\d.]+)px", css)[1]
    assert float(label) == charts.TEXT_SIZE
    frame = (console / "frontend" / "index.html").read_text(encoding="utf-8")
    assert re.findall(r"font: \d+ ([\d.]+)px", frame) == [label]
    script = (console / "frontend" / "chart.js").read_text(encoding="utf-8")
    assert set(re.findall(r"fontSize: ([\d.]+)", script)) == {label}
    face = ui._font_face()
    assert face.startswith("@font-face { font-family: Inter;") and "base64," in face
    assert ui.THEME_DEFAULTS["STREAMLIT_THEME_FONT"].startswith("Inter,")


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
        assert "this run's own equity, 113,200 USD" in _finding(app, "Exposure").tip
        app.segmented_control(key="librae_account_id").set_value("USD-secondary").run()
        assert not app.exception
        assert "this run's own equity, 25,000 USD" in _finding(app, "Exposure").tip


@pytest.mark.parametrize("signal", [False, True])
def test_each_card_describes_the_run_it_opens_on_both_pages(signal, monkeypatch) -> None:
    from tests.console.sample_data import query

    calls, shown = [], []
    # A restarted run that has not saved a signal yet: the signal page's card opens the
    # strategy's older run, which has.
    with_signals = query(queries.SIGNAL_RUNS)
    with_signals = with_signals[with_signals["run_id"] != "run-trend"].reset_index(drop=True)
    of_signals = {
        queries.ACCOUNT_OVERVIEW_SIGNALS: queries.ACCOUNT_OVERVIEW,
        queries.RECENT_MARKS_SIGNALS: queries.RECENT_MARKS,
    }

    def read(sql, params=()):
        calls.append(sql)
        if sql == queries.SIGNAL_RUNS:
            return with_signals
        if sql in of_signals:
            newest = with_signals.drop_duplicates(["strategy_name", "mode"])["run_id"]
            rows = query(of_signals[sql], params)
            return rows[rows["run_id"].isin(newest)].reset_index(drop=True)
        return query(sql, params)

    cards = queries.strategy_cards
    monkeypatch.setattr(
        queries, "strategy_cards", lambda *args: shown.append(cards(*args)) or shown[-1]
    )
    monkeypatch.setattr(db, "query", read)
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from librae.console import common\n"
        "st.session_state.setdefault(common.MODE_KEY, 'sim')\n"
        f"common.run_selectors(signal={signal})",
    ).run()
    assert not app.exception
    (frame,) = shown
    trend = frame.set_index("strategy_name").loc["Momentum Trend"]
    assert trend["run_id"] == ("run-trend-2" if signal else "run-trend")
    assert frame["status"].notna().all() and frame["equity"].notna().all()
    assert (frame["accounts"] == 1).all()
    # The run each card shows is all these reads cover; every recent run takes seconds.
    latest = {queries.ACCOUNT_OVERVIEW_LATEST, queries.RECENT_MARKS_LATEST}
    assert (set(of_signals) if signal else latest) <= set(calls)
    assert not {queries.ACCOUNT_OVERVIEW, queries.RECENT_MARKS} & set(calls)


@pytest.mark.parametrize("mode", ["sim", "live"])
def test_performance_opens_on_deployment_pnl_for_the_selected_account(mode, monkeypatch) -> None:
    from tests.console.sample_data import query

    calls = []

    def read(sql, params=()):
        if sql == queries.DEPLOYMENT_HISTORY:
            calls.append(params)
        return query(sql, params)

    monkeypatch.setattr(db, "query", read)
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = mode
    app.run()
    assert not app.exception
    # The cards read their own deployments; the Deployment group reads the selected account's.
    assert calls[-1] == ("USD-main", mode, queries.DEPLOYMENT_RUNS)
    assert {params[1:] for params in calls} == {(mode, queries.DEPLOYMENT_RUNS)}
    spec = json.loads(app.get("component_instance")[0].proto.json_args)["spec"]
    assert spec["fit_all"] and spec["series"][0]["name"] == "Cumulative P&L (USD)"
    if mode == "sim":
        (change,) = spec["boundaries"]
        points = dict(spec["series"][0]["data"])
        assert points[change["time"]] == 2600
        assert list(points.values())[-1] == 15800
        assert change["kind"] == "Settings change"
        lines = change["lines"]
        assert lines[:3] == [
            "Config bbbbbbbb → aaaaaaaa",
            "Image sha256:bbbb2222 → sha256:aaaa1111",
            "Version 9f8e7d6c → 1a2b3c4d",
        ]
        assert lines[3].startswith("Start ") and lines[4].startswith("Through ")
        assert lines[5] == "Return +13.20%"
    else:
        assert spec["boundaries"] == []
    app.segmented_control(key=common.ACCOUNT_KEY).set_value("USD-secondary").run()
    assert not app.exception
    assert calls[-1] == ("USD-secondary", mode, queries.DEPLOYMENT_RUNS)


def _gap_chip(app: AppTest) -> list[str]:
    return [e.proto.body for e in app.get("html") if "Data: " in e.proto.body]


def test_a_backtest_with_data_gaps_shows_a_badge_listing_them(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app()
    app.session_state[common.STRATEGY_KEY] = "Mean Reversion"
    app.session_state[common.MODE_KEY] = "backtest"
    app.run()

    assert not app.exception
    (chip,) = _gap_chip(app)
    assert "Data: 2 sessions missing" in chip and "strategy-head-meta" in chip
    today = pd.Timestamp.now(tz="UTC")
    for days in (5, 3):
        assert f"BTCUSDT {(today - pd.Timedelta(days=days)):%Y-%m-%d} (All sessions)" in chip
    assert "No bars for these trading sessions" in chip
    specs = [json.loads(e.proto.json_args)["spec"] for e in app.get("component_instance")]
    assert [series["name"] for series in specs[0]["series"]] == ["Equity", "Drawdown"]
    assert [spec["gaps"]["note"] for spec in specs if spec["gaps"]] == [queries.DATA_GAP_NOTE]


def test_a_run_without_data_gaps_shows_no_badge(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()

    assert not app.exception
    assert _gap_chip(app) == []


def _title(app: AppTest) -> str:
    """The strategy name of the title line, without its Run ID hover text."""
    body = _html(app, 'class="strategy-title"')
    return re.search(r'aria-label="[^"]*">([^<]*)</button>', body).group(1)


def _html(app: AppTest, marker: str) -> str:
    return next(e.proto.body for e in app.get("html") if marker in e.proto.body)


def _overview_app(scope: str = "Latest") -> AppTest:
    """The Overview page, its run directory showing ``scope``."""
    app = AppTest.from_string("from librae.console.views import runs\nruns.render()").run()
    if scope != "Latest":
        app.segmented_control(key="librae_runs_scope").set_value(scope).run()
    return app


def _directory(app: AppTest) -> pd.DataFrame:
    """The run directory as drawn, with each row's run ID, which the table does not show."""
    return app.dataframe[0].value.assign(run_id=app.session_state["librae_runs_shown"])


def _settings(app: AppTest) -> dict[str, dict[str, str]]:
    """Each settings card's title and its key-value rows, folded rows included."""
    from xml.etree.ElementTree import fromstring

    section = fromstring(_html(app, 'class="settings"'))
    return {
        card.find("h4").text: {
            (
                row[0].findtext(".//span[@class='detail-hint help-label']/button") or row[0].text
            ): row[1].text
            for row in card.iter("div")
            if row.get("class") == "kv"
        }
        for card in section.iter("div")
        if card.get("class") == "settings-card"
    }


def test_settings_are_the_last_section_and_grouped(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    assert not app.expander
    assert not any('class="settings"' in e.proto.body for e in app.get("html"))
    assert app.radio(key=common.SECTION_KEY).options[-1] == "Settings"
    app.radio(key=common.SECTION_KEY).set_value("Settings").run()
    assert not app.exception
    groups = _settings(app)
    assert list(groups) == ["Run", "Params", "Execution policy", "Risk policy"]
    assert groups["Run"]["Mode"] == "sim"
    assert groups["Run"]["Symbols"] == "BTCUSDT, ETHUSDT"
    assert groups["Run"]["Ended"] == "\u2014"
    assert groups["Params"]["bands.upper"] == "2"
    assert groups["Risk policy"]["max_position_weight"] == "0.5"

    app.segmented_control(key=common.STRATEGY_HEAD_MODE_KEY).set_value("backtest").run()
    app.radio(key=common.SECTION_KEY).set_value("Settings").run()
    assert not app.exception
    groups = _settings(app)
    assert list(groups) == ["Run", "Params"]
    assert groups["Run"]["Check interval"] == "\u2014"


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


def test_the_mode_filter_scopes_cards_and_the_header_follows_it(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    assert not app.exception
    top = app.segmented_control(key=common.STRATEGY_FILTER_KEY)
    assert [o.split()[0] for o in top.options] == ["Live", "Sim", "Backtest"]
    assert top.options[:2] == ["Live 2", "Sim 6"]
    assert top.value == "sim"
    cards = [b.label for b in app.button if b.key and b.key.startswith("librae_cardpick_sim_")]
    assert cards == [
        "Momentum Trend",
        "Opening Range",
        "Basis Spread",
        "Night Session",
        "funding_rate_arb_binance_btcusdt_perp",
        "btc_atr_breakout",
    ]
    # The header offers this strategy's own modes, then its runs of the chosen one.
    head = app.segmented_control(key=common.STRATEGY_HEAD_MODE_KEY)
    assert head.options == ["Sim", "Backtest"] and head.value == "sim"
    run = app.selectbox(key=common.RUN_KEY)
    assert len(run.options) == 2 and run.value == "run-trend"  # run-trend and an earlier sim run

    app.segmented_control(key=common.STRATEGY_FILTER_KEY).set_value("live").run()
    assert not app.exception
    assert app.session_state[common.STRATEGY_KEY] == "Funding Carry"
    assert app.session_state[common.RUN_KEY] == "run-carry"
    assert _title(app) == "Funding Carry"
    assert not app.error and not app.warning
    assert "Halted" in _html(app, 'class="strategy-head"')


def test_the_default_mode_is_live_when_there_is_any(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string("from librae.console.views import strategy\nstrategy.render()").run()
    assert app.segmented_control(key=common.STRATEGY_FILTER_KEY).value == "live"
    assert _title(app) == "Funding Carry"

    def sim_only(sql, params=()):
        frame = query(sql, params)
        if sql == queries.RUNS:
            frame = frame[frame["mode"] != "live"]
        return frame

    monkeypatch.setattr(db, "query", sim_only)
    app = AppTest.from_string("from librae.console.views import strategy\nstrategy.render()").run()
    assert app.segmented_control(key=common.STRATEGY_FILTER_KEY).value == "sim"


def test_the_header_mode_switches_the_list_filter_and_the_run(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    app.segmented_control(key=common.STRATEGY_HEAD_MODE_KEY).set_value("backtest").run()
    assert not app.exception
    assert app.segmented_control(key=common.STRATEGY_FILTER_KEY).value == "backtest"
    assert app.session_state[common.STRATEGY_KEY] == "Momentum Trend"
    assert app.session_state[common.RUN_KEY] == "run-trend-backtest"
    assert app.session_state[common.MODE_KEY] == "backtest"
    cards = [b for b in app.button if b.key and b.key.startswith("librae_cardpick_backtest_")]
    assert "Momentum Trend" in [b.label for b in cards]
    # The filter keeps the strategy where it has runs in the new mode, else the first card.
    app.segmented_control(key=common.STRATEGY_FILTER_KEY).set_value("sim").run()
    assert app.session_state[common.STRATEGY_KEY] == "Momentum Trend"
    assert app.session_state[common.RUN_KEY] == "run-trend"
    app.segmented_control(key=common.STRATEGY_FILTER_KEY).set_value("live").run()
    assert app.session_state[common.STRATEGY_KEY] == "Funding Carry"
    # A strategy with one mode has no header mode control.
    assert common.STRATEGY_HEAD_MODE_KEY not in [w.key for w in app.segmented_control]


def test_switching_sections_preserves_run_and_account_scope(monkeypatch) -> None:
    from librae.console import common, queries

    from tests.console.sample_data import query

    calls = []

    def record(sql, params=()):
        calls.append((sql, params))
        return query(sql, params)

    monkeypatch.setattr(db, "query", record)
    app = _strategy_app().run()
    app.segmented_control(key=common.STRATEGY_HEAD_MODE_KEY).set_value("backtest").run()
    app.segmented_control(key=common.ACCOUNT_KEY).set_value("USD-secondary").run()
    calls.clear()
    app.radio(key=common.SECTION_KEY).set_value("Runtime events").run()
    assert not app.exception
    # The account is chosen once, in the header, whichever section shows.
    assert app.segmented_control(key=common.ACCOUNT_KEY).value == "USD-secondary"
    assert app.session_state[common.RUN_KEY] == "run-trend-backtest"
    assert not any(
        sql in (queries.PERFORMANCE, queries.EQUITY_BUCKETS, queries.OPEN_POSITIONS)
        for sql, _ in calls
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
    ).run()
    app.segmented_control(key=common.SIGNAL_FILTER_KEY).set_value("backtest").run()
    next(b for b in app.button if b.label == "Signal Lab").click().run()
    assert not app.exception
    assert _title(app) == "Signal Lab"
    assert 'class="run-context"' not in " ".join(e.proto.body for e in app.get("html"))
    assert common.SIGNAL_HEAD_MODE_KEY not in [w.key for w in app.segmented_control]
    assert app.session_state[common.SIGNAL_RUN_KEY] == "run-signals"
    assert app.get("component_instance")
    assert common.ACCOUNT_KEY not in [widget.key for widget in app.segmented_control]


def _signal_app(monkeypatch, name: str) -> AppTest:
    """The Signal page opened on one of ``signal_samples``' runs."""
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", with_signal_runs(query))
    app = AppTest.from_string(
        "from librae.console import common\n"
        "from librae.console.views import signal\n"
        "common.sidebar()\nsignal.render()",
    ).run()
    app.segmented_control(key=common.SIGNAL_FILTER_KEY).set_value("backtest").run()
    next(b for b in app.button if b.label == name).click().run()
    assert not app.exception
    return app


def _figure_rows(app: AppTest) -> list[list[list[str]]]:
    """The cells of each table of figures on the page, row by row, a note after its figure."""
    tables = [e.proto.body for e in app.get("html") if 'class="figures"' in e.proto.body]
    return [
        [
            [
                " ".join(unescape(re.sub(r"<[^>]+>", " ", cell)).split())
                for cell in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row)
            ]
            for row in re.findall(r"<tr[^>]*>(.*?)</tr>", body.split("<tbody>")[1])
        ]
        for body in tables
    ]


def _findings(app: AppTest) -> list[SimpleNamespace]:
    """Every heading's line and every line on its own, in page order: the heading's ``title``
    (None on its own) and its hover ``about``, then the line's ``text``, its hover ``tip``, the
    muted ``more``, and whether it is ``clear``."""

    def hovered(node: Element | None) -> tuple[str | None, str]:
        if node is None:
            return None, ""
        button, tip = node.find(".//button"), node.find(".//span[@role='tooltip']")
        return (node if button is None else button).text, "" if tip is None else tip.text

    lines = []
    for element in app.get("html"):
        body = element.proto.body
        if '<div class="section-heading' in body or body.startswith('<p class="section-line'):
            tree = fromstring(body)
            line = tree if tree.tag == "p" else tree.find("p")
            title, about = hovered(next((n for n in tree.iter() if n.tag in ("h2", "h3")), None))
            text, tip = hovered(line)
            lines.append(
                SimpleNamespace(
                    title=title,
                    about=about,
                    text=text or "",
                    tip=tip,
                    more="" if line is None else line.findtext("span[@class='more']", ""),
                    clear=line is not None and "unsure" not in line.get("class"),
                )
            )
    return lines


def _finding(app: AppTest, title: str) -> SimpleNamespace:
    """The line under the heading ``title``."""
    (line,) = [line for line in _findings(app) if line.title == title]
    return line


def _page_text(app: AppTest) -> str:
    html = " ".join(e.proto.body for e in app.get("html"))
    return " ".join([html, *(c.value for c in app.caption)])


def _signal_page(monkeypatch, run_id: str, section: str = "Signals", **changes) -> AppTest:
    """The Signal page of ``run_id``. ``changes`` alters the rows of the queries it names."""
    from tests.console.sample_data import query

    altered = {getattr(queries, name): change for name, change in changes.items()}

    def read(sql, params=()):
        rows = with_signal_runs(query)(sql, params)
        return altered[sql](rows) if sql in altered else rows

    monkeypatch.setattr(db, "query", read)
    db.backtest_query.clear()
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from librae.console import common\n"
        "from librae.console.views import signal\n"
        # Once, as View signals does: a card opened later stays open.
        "if not st.session_state.get('asked'):\n"
        f"    common.request_signal('{run_id}')\n"
        "st.session_state['asked'] = True\n"
        "common.sidebar()\nsignal.render()",
    )
    app.session_state["librae_signal_section"] = section
    app.run()
    assert not app.exception
    return app


def _effectiveness_page(monkeypatch, run_id: str, **changes) -> AppTest:
    return _signal_page(monkeypatch, run_id, "Effectiveness", **changes)


def _signal_chart(app: AppTest) -> dict:
    """The spec of the candles around a signal."""
    (chart,) = app.get("component_instance")
    return json.loads(chart.proto.json_args)["spec"]


def _sampled(monkeypatch, bars: pd.DataFrame, **signals) -> None:
    """Give every signal run these bars and signals."""
    from tests.console import signal_samples

    fired = {name: pd.DatetimeIndex(ts) for name, ts in signals.items()}
    monkeypatch.setattr(signal_samples, "sample", lambda _: (bars, fired))


def _measured(run_id: str, lengths: Sequence[int], *, detailed: tuple = ()) -> SignalEffect:
    """What price did after a run's entry signals and after every bar of it."""
    bars, signals = sample(run_id)
    none = pd.DatetimeIndex([], tz="UTC")
    return measure_signal_effect(bars, signals["entry"], none, lengths, "H1", detailed=detailed)


@pytest.mark.parametrize("run_id", ["run-signal-direction", "run-signal-volatility"])
def test_the_signal_page_prints_the_figures_worked_out_from_every_bar(run_id, monkeypatch) -> None:
    app = _effectiveness_page(monkeypatch, run_id)
    rows = _measured(run_id, range(1, 25)).by_bars

    change, excursions = _figure_rows(app)
    lengths = {"1 bar 1 h": 1, "6 bars 6 h": 6, "12 bars 12 h": 12, "24 bars 1 day": 24}
    assert [row[0] for row in change] == [row[0] for row in excursions] == list(lengths)

    def numbers(cells: list[str]) -> list[float]:
        return [float(n) for n in re.findall(r"[-\d.]+", " ".join(cells))]

    for moved, reached in zip(change, excursions, strict=True):
        want = rows.loc[lengths[moved[0]]]
        difference, error = want["change"] - want["all_change"], want["change_error"]
        ends = [difference - error, difference + error]
        figures = [want["change"], want["all_change"], *ends]
        assert numbers(moved[1:4]) == pytest.approx([100 * f for f in figures], abs=0.0051)
        assert moved[4:] == [f"{want['rises']:.1%}", f"{want['all_rises']:.1%}"]
        # A difference in how often price rose is marked as one in how far it went is.
        clear = abs(want["rises"] - want["all_rises"]) > want["rises_error"]
        assert (f"<td class=clear>{moved[4]}</td>" in _page_text(app)) == clear
        difference, error = want["edge"] - want["all_edge"], want["edge_error"]
        ends = [difference - error, difference + error]
        figures = [100 * want["mfe"], 100 * want["mae"], want["edge"], want["all_edge"]]
        figures += ends
        assert numbers(reached[1:]) == pytest.approx(figures, abs=0.0051)
    assert f"• Rose after {rows['rises'][24]:.0%} of the signals" in unescape(_page_text(app))
    # The charts are drawn through every number of bars there is a figure for.
    paths = [json.loads(chart.proto.spec)["data"] for chart in app.get("plotly_chart")[:2]]
    for (shade, usual, line, _), name in zip(paths, ("change", "edge"), strict=True):
        assert _values(line["y"]).tolist() == pytest.approx(rows[name].tolist())
        assert _values(usual["y"]).tolist() == pytest.approx(rows[f"all_{name}"].tolist())
        assert len(shade["y"]) == 2 * len(rows)


def _values(sent: dict) -> np.ndarray:
    """The numbers of a trace, as a chart's spec has them."""
    return np.frombuffer(base64.b64decode(sent["bdata"]), sent["dtype"])


@pytest.mark.parametrize("run_id", ["run-signal-direction", "run-signal-rare", "run-signals"])
def test_a_run_too_long_to_hold_reads_the_same(run_id, monkeypatch) -> None:
    (chart, held), (long_chart, long) = [
        [
            page(monkeypatch, run_id, RUN_BARS=None if most == 200 else lambda rows: rows)
            for page in (_signal_page, _effectiveness_page)
            if monkeypatch.setattr(queries, "MOST_BARS", most) is None
        ]
        for most in (queries.MOST_BARS, 200)
    ]
    assert _page_text(long_chart) == _page_text(chart)
    assert _signal_chart(long_chart) == _signal_chart(chart)
    pd.testing.assert_frame_equal(_listed(long_chart), _listed(chart))
    assert _page_text(long) == _page_text(held) and "signals" in _page_text(held)
    figures = [[chart.proto.spec for chart in app.get("plotly_chart")] for app in (long, held)]
    assert figures[0] == figures[1]


def _stored(monkeypatch, effect: SignalEffect | None) -> list[tuple]:
    """Have this stored with every run; what is asked for, and what bars are read."""
    from librae.console.views import signals

    asked = []
    monkeypatch.setattr(
        signals, "load_signal_effect", lambda *which: asked.append(which[:-1]) or effect
    )
    return asked


def test_figures_stored_with_a_backtest_are_shown_without_reading_its_bars(monkeypatch) -> None:
    # Of another run, so that the figures can only be the stored ones.
    asked = _stored(monkeypatch, _measured("run-signal-volatility", range(1, 25), detailed=(24,)))
    unread = {name: None for name in ("RUN_BARS", "RUN_BARS_BETWEEN", "RUN_SIGNALS")}
    app = _effectiveness_page(monkeypatch, "run-signal-direction", **unread)
    assert asked == [("run-signal-direction", "BTCUSDT", "entry", 0)]
    stored = _figure_rows(app)
    _stored(monkeypatch, None)
    assert stored == _figure_rows(_effectiveness_page(monkeypatch, "run-signal-volatility"))
    assert stored != _figure_rows(_effectiveness_page(monkeypatch, "run-signal-direction"))


def test_a_run_that_goes_on_has_nothing_stored_to_read(monkeypatch) -> None:
    asked = _stored(monkeypatch, None)
    app = _effectiveness_page(monkeypatch, "run-signal-direction", SIGNAL_RUNS=_a_sim)
    assert not asked and len(_figure_rows(app)) == 2


@pytest.mark.parametrize(
    ("mode", "instead"),
    [
        ("backtest", "Run the backtest again to have the figures saved with it."),
        ("sim", "A backtest over the same dates saves the figures with it"),
    ],
)
def test_a_run_too_long_to_measure_says_what_to_do(mode, instead, monkeypatch) -> None:
    monkeypatch.setattr(queries, "MOST_BARS", 1_000)
    monkeypatch.setattr(queries, "MOST_MEASURED", 7_999)
    changes = {"SIGNAL_RUNS": lambda rows: rows.assign(mode=mode)}
    app = _effectiveness_page(monkeypatch, "run-signal-direction", **changes)
    text = _page_text(app)
    assert "Not measured:</strong> This run has more than 7,999 bars" in text and instead in text
    assert not app.get("plotly_chart") and not app.error
    # Its signals can still be looked at one by one.
    app.radio(key="librae_signal_section").set_value("Signals").run()
    assert not app.exception and len(_listed(app)) == 200
    # What is stored once it has been measured is found, and nothing is to be reloaded for it.
    if mode == "backtest":
        _stored(monkeypatch, _measured("run-signal-direction", range(1, 25), detailed=(24,)))
        app.radio(key="librae_signal_section").set_value("Effectiveness").run()
        assert not app.exception and len(_figure_rows(app)) == 2


def test_prices_that_have_no_percentage_change_are_said_to_be_why(monkeypatch) -> None:
    bars, signals = sample("run-signal-random")
    _sampled(monkeypatch, bars.assign(low=bars["low"] - bars["low"].median()), **signals)
    text = _page_text(_effectiveness_page(monkeypatch, "run-signal-random"))
    assert "The figures cannot be worked out: prices must be positive" in text


def test_a_number_without_figures_shows_the_nearest_one_and_says_so(monkeypatch) -> None:
    app = _effectiveness_page(monkeypatch, "run-signal-direction", SIGNAL_SYMBOLS=_holding(40))
    ahead = app.number_input(key="librae_signal_after_run-signal-direction_BTCUSDT")
    assert (ahead.value, ahead.step) == (40, 10)
    at_40 = _figure_rows(app)
    assert "Measured over" not in _page_text(app)
    for asked, nearest in ((43, 40), (47, 50), (45, 40), (9_000, 80)):
        ahead.set_value(asked).run()
        assert not app.exception
        assert f"Measured over {nearest} bars, not {asked:,}<" in _page_text(app)
        assert _figure_rows(app)[0][-1][0].startswith(f"{nearest} bars")
        assert (_figure_rows(app) == at_40) == (nearest == 40)
    assert "For this run: 1, 10, 20, 30, 40, 50, 60, 70, 80" in unescape(_page_text(app))
    # The steps up and down go from one number with figures to the next.
    for asked in (30, 50, 80):
        ahead.set_value(asked).run()
        assert "Measured over" not in _page_text(app)
    # The list and its chart follow each signal for as many as were entered.
    ahead.set_value(43).run()
    app.radio(key="librae_signal_section").set_value("Signals").run()
    bars, signals = sample("run-signal-direction")
    start = bars["ts"].searchsorted(signals["entry"][0]) + 1
    row = _listed(app).iloc[-1]
    assert (row["start_price"], row["end_price"]) == tuple(bars["open"][[start, start + 43]])
    assert "Measured over" not in _page_text(app)


def test_nearly_every_bar_with_a_signal_leaves_too_few_to_compare_with(monkeypatch) -> None:
    bars, _ = sample("run-signal-random")
    _sampled(monkeypatch, bars, entry=bars["ts"].drop(index=[*range(100, 7_000, 700)]))
    app = _effectiveness_page(monkeypatch, "run-signal-random")
    said = "most bars have a signal. The 10 without one, which the signals are compared with,"
    assert f"{said} tell as much over 24 bars as 10 separate, at least 30 needed." in _page_text(
        app
    )
    assert not app.get("plotly_chart")


def test_the_signal_page_says_what_it_finds_and_how_to_read_it_in_order(monkeypatch) -> None:
    app = _effectiveness_page(monkeypatch, "run-signal-direction")
    text = unescape(_page_text(app))
    # The last row of each table has what the line above its chart says.
    (_, moved, average, apart, *_), (*_, ratio, usual, likely) = (
        table[-1] for table in _figure_rows(app)
    )
    rows = _measured("run-signal-direction", [24]).by_bars.loc[24]
    change = (moved, average, f"{rows['change'] - rows['all_change']:+.2%}", apart)
    edge = (ratio, usual, f"{rows['edge'] - rows['all_edge']:+.2f}", likely)
    parts = [
        "strategy-title",
        "= 1 day",
        "Opens on 24 bars: this run has closed no trades",
        ">All 200 signals, 2026-01-04 to 2026-11-27<",
        "price moves, not profit<",
        "Average price change after a signal",
        "• Shaded: 95% range of the difference from the average bar, drawn around the signals’ line",
        "• A clear difference only where the dashed line is outside the shade: ",
        '>24 bars later: {}<span class="more">average bar {} · difference {}, 95% range {}<'.format(
            *change
        ),
        "Average MFE ÷ average MAE after a signal",
        "• The ratio is compared, not the sizes: ",
        '>24 bars later: {}<span class="more">average bar {} · difference {}, 95% range {}<'.format(
            *edge
        ),
        "Distribution of price changes after a signal",
    ]
    assert all(part in text for part in parts), [part for part in parts if part not in text]
    assert [text.find(part) for part in parts] == sorted(text.find(part) for part in parts)
    assert "?" not in text and "±" not in text
    assert len(app.get("plotly_chart")) == 3 and "left out" not in text
    # The page is not about the account, on its cards either.
    assert "Total return" not in text and "Equity" not in text


def test_the_line_under_a_chart_gives_figures_and_no_verdict(monkeypatch) -> None:
    """Whichever way the figures go, the reader is left to judge them."""
    for run_id in ("run-signal-direction", "run-signal-volatility", "run-signal-random"):
        app = _effectiveness_page(monkeypatch, run_id)
        lines = [line for line in _findings(app) if line.title and "after a signal" in line.title]
        assert len(lines) == 3
        for line in lines:
            assert re.search(r"[-+]?\d+\.\d+", line.text) and line.clear
            said = f"{line.text} {line.more}".lower()
            assert not re.search(r"higher|lower|can’t tell|favorable|clearly|likely", said)


def test_a_range_that_leaves_out_zero_is_not_rounded_to_reach_it() -> None:
    from librae.console.views import signals

    assert signals._range(0.0022, 0.0056, 2) == "-0.34% to +0.78%"
    assert signals._range(0.00031, 0.0003, 2) == "+0.001% to +0.061%"
    assert signals._range(-0.00031, 0.0003, 2) == "-0.061% to -0.001%"
    assert signals._range(0.0003, 0.0003, 2) == "0.00% to +0.06%"
    assert signals._range(0.01, float("nan"), 2) == "–"
    assert (
        signals._range(0.5, 0.8, 2, signals._edge, least=0.0) == "0.00 to 1.30"
    )  # a ratio is never below zero
    # What one ratio is above another by can be.
    assert signals._range(0.2, 0.8, 2, signals._edge_change) == "-0.60 to +1.00"
    assert signals._range(0.203, 0.2, 2, signals._edge_change) == "+0.003 to +0.403"
    assert signals._edge_change(-0.004, 2) == "0.00"


def test_a_rise_smaller_than_the_average_bars_is_not_called_a_fall(monkeypatch) -> None:
    """Price rises after every bar, and less after a signal."""
    bars, signals = sample("run-signal-random")
    held = np.zeros(len(bars))
    for place in bars.index[bars["ts"].isin(signals["entry"])]:
        held[place + 1 : place + 13] = 1
    rising = np.exp(np.cumsum(0.002 - 0.001 * held))
    bars = bars.assign(**{name: bars[name] * rising for name in ("open", "high", "low", "close")})
    _sampled(monkeypatch, bars, **signals)
    app = _effectiveness_page(monkeypatch, "run-signal-random")
    (*_, (_, after, _, likely, _, _)), _ = _figure_rows(app)
    assert after.startswith("+") and likely.count("-") == 2
    line = _finding(app, "Average price change after a signal")
    assert line.text == f"24 bars later: {after}"


def _holding(bars: float) -> Callable[[pd.DataFrame], pd.DataFrame]:
    """Have a run hold its trades for so many bars, which the page then follows signals for."""
    return lambda rows: rows.assign(median_held=float(bars))


def test_only_the_chosen_length_decides_the_answer(monkeypatch) -> None:
    """At 12 bars the drift stands out of the noise; from close to 200 bars it no longer does."""
    app = _effectiveness_page(monkeypatch, "run-signal-direction", SIGNAL_SYMBOLS=_holding(200))
    direction, _ = _figure_rows(app)
    lengths = ["1 bar 1 h", "50 bars 2.1 days", "100 bars 4.2 days", "200 bars 8.3 days"]
    assert [row[0] for row in direction] == lengths
    assert direction[0][3].count("+") == 2  # one bar ahead, on its own, would be called a rise
    (_, change, *_) = direction[-1]
    assert f">200 bars later: {change}<" in _page_text(app)
    # Only the lengths that differ are set heavier.
    (table, *_) = [e.proto.body for e in app.get("html") if 'class="figures"' in e.proto.body]
    clear = [
        row.count("<td", 0, row.find(" class=clear")) == 3
        for row in table.split("<tbody>")[1].split("</tr>")[:-1]
    ]
    assert clear == [row[3].count("+") == 2 for row in direction] and not clear[-1]


def test_the_signals_are_measured_as_far_as_the_run_holds(monkeypatch) -> None:
    app = _effectiveness_page(monkeypatch, "run-signal-direction", SIGNAL_SYMBOLS=_holding(40))
    ahead = app.number_input(key="librae_signal_after_run-signal-direction_BTCUSDT")
    assert ahead.value == 40
    lengths = ["1 bar 1 h", "10 bars 10 h", "20 bars 20 h", "40 bars 40 h"]
    assert [row[0] for row in _figure_rows(app)[0]] == lengths
    note = "Opens on 40 bars: how long this run typically holds a trade"
    assert "= 40 h<" in _page_text(app) and note in _page_text(app)
    ahead.set_value(1).run()
    assert not app.exception and "= 1 h<" in _page_text(app) and note in _page_text(app)
    assert [row[0] for row in _figure_rows(app)[1]] == ["1 bar 1 h"]
    # Two bars leave no quarter or half to list.
    app = _effectiveness_page(monkeypatch, "run-signal-direction", SIGNAL_SYMBOLS=_holding(2))
    assert [row[0] for row in _figure_rows(app)[0]] == ["1 bar 1 h", "2 bars 2 h"]


def _over_time(monkeypatch, run_id: str, horizon: int) -> AppTest:
    app = _effectiveness_page(monkeypatch, run_id, SIGNAL_SYMBOLS=_holding(horizon))
    app.segmented_control(key="librae_signal_view").set_value("Over time").run()
    assert not app.exception
    return app


def _drawn_line(app: AppTest) -> np.ndarray:
    chart, *_ = app.get("plotly_chart")
    trace, *_ = json.loads(chart.proto.spec)["data"]
    return _values(trace["y"])


@pytest.mark.parametrize("most", [None, 1_000])
def test_over_time_the_differences_are_added_up_and_listed_by_quarter(most, monkeypatch) -> None:
    from librae.console.views import signals as signals_view

    if most:
        monkeypatch.setattr(queries, "MOST_BARS", most)
    app = _over_time(monkeypatch, "run-signal-direction", 3)
    # The bars are hourly, so each quarter of an hour with a signal has one.
    line = _measured("run-signal-direction", [3], detailed=(3,)).at[3].over_time["total"]
    assert _drawn_line(app).tolist() == pytest.approx(line.cumsum().tolist())

    text = unescape(_page_text(app))
    early = 200 - len(line)
    assert early == 1 and "1 left out\n• 1: too few bars came before to know the average" in text
    assert "Price change vs average bar, added up over time" in text
    assert "• A steady slope: the difference was there all along. " in text
    assert "• Not a return: " in text and "Shaded" not in text
    (table,) = _figure_rows(app)
    # Under three years there would be too few points by year.
    assert [row[0] for row in table] == ["2026 Q1", "2026 Q2", "2026 Q3", "2026 Q4"]
    quarter = line.groupby(line.index.quarter)
    assert [row[1] for row in table] == [*map(str, quarter.count())]
    told = [(row, mean) for row, mean in zip(table, quarter.mean(), strict=True) if row[2] != "–"]
    listed = [float(row[2].rstrip("%")) for row, _ in told]
    assert listed == pytest.approx([100 * mean for _, mean in told], abs=0.0051)
    # The heading counts the quarters that have enough signals to be drawn, and only those.
    higher = sum(value > 0 for value in listed)
    assert told and f">Above zero in {higher} of {len(told)} quarters<" in text
    assert (
        "• No bar under 30 separate signals: signals close together share bars and count as fewer"
        in text
    )
    assert "By quarter: the shortest period of which at least half have 30 separate signals" in text
    # Each chart has its own head, and the table its heading and no toggle.
    parts = [
        "Price change vs average bar, added up over time",
        f">{len(line)} of 200 signals, ",
        ">Average difference: +",
        "Average price change vs average bar, by quarter",
        ">Above zero in ",
        "Average difference by quarter",
    ]
    assert all(part in text for part in parts)
    assert [text.find(part) for part in parts[2:]] == sorted(text.find(p) for p in parts[2:])
    assert len(app.get("plotly_chart")) == 2 and not app.expander
    assert not app.caption and "±" not in text

    # The view stays while another signal is measured, when its control is not there.
    done = signals_view._done
    monkeypatch.setattr(signals_view, "_done", lambda *_: False)
    monkeypatch.setattr(signals_view, "_look_again", lambda _: None)
    app.run()
    assert "Measuring" in _page_text(app) and not app.get("plotly_chart")
    monkeypatch.setattr(signals_view, "_done", done)
    app.run()
    assert "added up over time" in _page_text(app)
    app.segmented_control(key="librae_signal_view").set_value("Time after signal").run()
    assert "Average price change after a signal" in _page_text(app)


def test_a_period_with_few_signals_only_says_how_many(monkeypatch) -> None:
    bars, _ = sample("run-signal-random")
    bars = bars.head(24 * 120)  # January to April, by month
    month = bars["ts"].dt.month - bars["ts"].dt.month.iloc[0]
    dense = [bars["ts"][month == n].iloc[::6] for n in (1, 3)]
    fired = pd.concat([dense[0], bars["ts"][month == 2].iloc[:100:20], dense[1]])
    _sampled(monkeypatch, bars, entry=fired)
    app = _over_time(monkeypatch, "run-signal-random", 1)
    (table,) = _figure_rows(app)
    (bars,) = json.loads(app.get("plotly_chart")[1].proto.spec)["data"]
    assert [each[0] for each in bars["customdata"]] == ["2026-02", "2026-04"]
    assert " of 2 months<" in _page_text(app)
    assert table[0][1:] == ["0", "–", "–"] and " to " in table[1][3]
    assert table[2][1:] == ["5", "–", "Too few signals"] and " to " in table[3][3]


def test_a_longer_window_is_compared_over_longer_periods(monkeypatch) -> None:
    """The longer the windows of the same signals, the fewer of them stand apart."""
    bars, _ = sample("run-signal-random")
    bars = bars.head(24 * 180)
    weekdays = bars["ts"][(bars["ts"].dt.hour == 0) & (bars["ts"].dt.dayofweek < 5)]
    said = []
    for fired, horizon in (
        *((bars["ts"].iloc[::8], horizon) for horizon in (3, 30, 60)),
        (weekdays, 6),  # six months of one a day
    ):
        _sampled(monkeypatch, bars, entry=fired)
        app = _over_time(monkeypatch, "run-signal-random", horizon)
        periods = [row for table in _figure_rows(app) for row in table]
        told = sum(" to " in row[3] for row in periods)
        said.append((_unit(app), len(periods), told * 2 >= len(periods)))
    assert said == [
        ("Month", 6, True),
        ("Quarter", 2, True),
        ("Period", 0, True),
        ("Quarter", 2, True),
    ]


def _unit(app: AppTest) -> str:
    """What the bars of the second chart over time are."""
    return re.findall(r"vs average bar, by (\w+)<", _page_text(app))[-1].title()


@pytest.mark.parametrize(
    ("difference", "separate", "said"),
    [
        (0.02, 29.9, "Too few to judge"),
        (0.01, 30, "Average difference: +1.00%"),
        (-0.02, 30, "Average difference: -2.00%"),
    ],
)
def test_the_added_up_line_is_read_without_its_size(difference, separate, said) -> None:
    from librae.console.views import signals

    row = pd.Series({"count": 1_200, "separate": separate, "difference": difference})
    row["error"] = 0.01
    assert signals._in_all(row, 2).text == said


def test_a_run_too_short_to_know_its_average_bar_says_so(monkeypatch) -> None:
    bars, _ = sample("run-signal-random")
    # Forty signals that do not overlap, of which 24 come once thirty windows' bars have passed.
    _sampled(monkeypatch, bars, entry=bars["ts"].iloc[:400:10])
    app = _over_time(monkeypatch, "run-signal-random", 5)
    text = _page_text(app)
    assert ">Too few signals to compare one period with another<" in text
    assert "Average price change vs average bar, by period" in text and "Thin lines" not in text
    assert ">Too few to judge<" in text and len(app.get("plotly_chart")) == 1
    assert ">24 of 40 signals, " in text and not _figure_rows(app)
    # As many that do not overlap, all of them before that.
    _sampled(monkeypatch, bars, entry=bars["ts"].iloc[:150:5])
    app = _over_time(monkeypatch, "run-signal-random", 5)
    assert not app.get("plotly_chart") and not _figure_rows(app)
    assert "No signal has enough of the run before it" in _page_text(app)


def test_a_signal_on_every_bar_has_no_average_bar_to_compare_with(monkeypatch) -> None:
    bars, _ = sample("run-signal-random")
    _sampled(monkeypatch, bars, entry=bars["ts"])
    app = _effectiveness_page(monkeypatch, "run-signal-random")
    assert "librae_signal_view" not in [each.key for each in app.segmented_control]
    assert _page_text(app).count("every bar has a signal, so there is no other") == 2
    change, excursions = _figure_rows(app)
    assert {cell for row in change for cell in (row[2], row[5])} == {"–"}
    assert {row[4] for row in excursions} == {"–"}
    # Their own averages still have a range, in the line under each title and shaded.
    fired, none = pd.DatetimeIndex(bars["ts"]), pd.DatetimeIndex([], tz="UTC")
    rows = measure_signal_effect(bars, fired, none, range(1, 25), "H1").by_bars
    assert (rows[["change_error", "edge_error"]] > 0).all(axis=None)
    line = _finding(app, "Average MFE ÷ average MAE after a signal")
    assert line.more.startswith(f"95% range {excursions[-1][-1]} · every bar has a signal")
    assert "95% range of the average itself" in _page_text(app)
    assert "difference" not in line.more
    *paths, spread = [json.loads(chart.proto.spec) for chart in app.get("plotly_chart")]
    for path, name in zip(paths, ("change", "edge"), strict=True):
        ends = [*(rows[name] + rows[f"{name}_error"]), *(rows[name] - rows[f"{name}_error"])[::-1]]
        assert path["data"][0]["y"] == pytest.approx(ends)
    drawn = [trace["name"].lower() for trace in spread["data"]]
    assert drawn == ["with signal"]
    text = _page_text(app)
    assert not any(said in text for said in ("over all bars", "Dashed", "dashed", "All bars"))


def _ranges_shown(app: AppTest) -> list[SimpleNamespace]:
    """The 95% ranges by number of bars that each chart over the time after a signal shows on
    ``hover``, those its ``table`` has, and the ends of its ``shade``."""
    shown = []
    parts = zip(app.get("plotly_chart")[:2], _figure_rows(app)[:2], (3, 5), strict=True)
    for chart, table, column in parts:
        traces = json.loads(chart.proto.spec)["data"]
        (line,) = [each for each in traces if each.get("name") == "With signal"]
        shade = [(x, y) for x, y in zip(traces[0]["x"], traces[0]["y"], strict=True) if x]
        shown.append(
            SimpleNamespace(
                hover={
                    int(after.split()[0]): more.split("95% range")[1].split(": ")[1]
                    if "95% range" in more
                    else "–"
                    for after, more in line["customdata"]
                },
                table={int(row[0].split()[0]): row[column] for row in table},
                shade={n: sorted(y for x, y in shade if x == n) for n in {x for x, _ in shade}},
            )
        )
    return shown


@pytest.mark.parametrize("quiet", [5, 20])
def test_a_range_is_only_shown_of_what_it_is_said_to_be_of(quiet, monkeypatch) -> None:
    """Only shorter windows reach the run's last bars, here without a signal: what is stored for
    them is of the difference from those few, or nothing, and not of the average itself."""
    bars, _ = sample("run-signal-random")
    fired = bars["ts"].iloc[:-quiet]
    _sampled(monkeypatch, bars, entry=fired)
    app = _effectiveness_page(monkeypatch, "run-signal-random")
    assert _page_text(app).count("every bar has a signal, so there is no other") == 2
    none = pd.DatetimeIndex([], tz="UTC")
    rows = measure_signal_effect(bars, pd.DatetimeIndex(fired), none, range(1, 25), "H1").by_bars
    own = rows.index[rows["count"] == rows["all_count"]].tolist()
    assert own == [*range(quiet - 1, 25)]
    for shown in _ranges_shown(app):
        assert [n for n, text in shown.hover.items() if text != "–"] == own
        assert sorted(shown.shade) == own and all(low < high for low, high in shown.shade.values())
        assert {n: shown.hover[n] for n in shown.table} == shown.table


def test_a_ratio_has_no_range_below_zero_wherever_it_is_shown(monkeypatch) -> None:
    bars, _ = sample("run-signal-random")
    # Price goes up twentyfold within one day, which most of the average maximum favorable excursion is of.
    rally = np.exp(np.log(20) * np.clip((np.arange(len(bars)) - 5_000) / 20, 0, 1))
    bars = bars.assign(**{name: bars[name] * rally for name in ("open", "high", "low", "close")})
    _sampled(monkeypatch, bars, entry=bars["ts"])
    app = _effectiveness_page(monkeypatch, "run-signal-random")
    _, ratio = _ranges_shown(app)
    assert ratio.table[24].startswith("0.00 to ") and ratio.shade[24][0] == 0
    assert min(low for low, _ in ratio.shade.values()) >= 0
    assert {n: ratio.hover[n] for n in ratio.table} == ratio.table
    line = _finding(app, "Average MFE ÷ average MAE after a signal")
    assert f"95% range {ratio.table[24]} · " in line.more


def _rose_hint(app: AppTest) -> str:
    text = " ".join(e.proto.body for e in app.get("html") if 'class="figures"' in e.proto.body)
    (about,) = [each for each in re.findall(r"<th .*?</th>", text, re.S) if ">Rose<" in each]
    return unescape(about)


def test_the_range_of_how_often_price_rose_stays_a_share(monkeypatch) -> None:
    """All the signals there are, of which nearly all or nearly none rose."""
    bars, _ = sample("run-signal-random")
    effect = measure_signal_effect(
        *(bars, pd.DatetimeIndex(bars["ts"]), pd.DatetimeIndex([], tz="UTC"), range(1, 25), "H1"),
        detailed=(24,),
    )
    _sampled(monkeypatch, bars, entry=bars["ts"])
    for share, said in ((0.99, "94.0% to 100.0%"), (0.01, "0.0% to 6.0%")):
        rows = effect.by_bars.assign(rises=share, all_rises=share, rises_error=0.05)
        _stored(monkeypatch, replace(effect, by_bars=rows))
        app = _effectiveness_page(monkeypatch, "run-signal-random")
        assert f"24 bars later: 95% range {said}" in _rose_hint(app)


def test_how_often_price_rose_has_no_range_where_none_was_stored(monkeypatch) -> None:
    effect = _measured("run-signal-direction", range(1, 25), detailed=(24,))
    _stored(monkeypatch, effect)
    known = _rose_hint(_effectiveness_page(monkeypatch, "run-signal-direction"))
    assert "24 bars later: 95% range +" in known and "difference from all bars" in known
    _stored(monkeypatch, replace(effect, by_bars=effect.by_bars.assign(rises_error=np.nan)))
    about = _rose_hint(_effectiveness_page(monkeypatch, "run-signal-direction"))
    assert "after which price was higher" in about
    assert "95% range" not in about and "Bold" not in about


def test_a_range_close_to_zero_reads_alike_wherever_it_is_shown(monkeypatch) -> None:
    effect = _measured("run-signal-direction", range(1, 25), detailed=(24,))
    rows = effect.by_bars
    near = {
        f"{name}_error": (rows[name] - rows[f"all_{name}"]).abs() - spare
        for name, spare in (("change", 1e-6), ("edge", 1e-3))
    }
    _stored(monkeypatch, replace(effect, by_bars=rows.assign(**near)))
    app = _effectiveness_page(monkeypatch, "run-signal-direction")
    titles = ("Average price change", "Average MFE ÷ average MAE")
    for shown, title in zip(_ranges_shown(app), titles, strict=True):
        assert {n: shown.hover[n] for n in shown.table} == shown.table
        assert not any(re.match(r"[+-]?0\.0+%? to", text) for text in shown.hover.values())
        assert _finding(app, f"{title} after a signal").more.endswith(shown.table[24])


def test_the_distribution_is_of_every_signal(monkeypatch) -> None:
    app = _effectiveness_page(monkeypatch, "run-signal-direction")
    *_, spread = [json.loads(chart.proto.spec) for chart in app.get("plotly_chart")]
    shares = spread["data"][0]["y"]
    shares = np.frombuffer(base64.b64decode(shares["bdata"]), shares["dtype"])
    assert shares.sum() == pytest.approx(1)


def _choices(positive: int, negative: int, *, long: bool, short: bool) -> list[tuple]:
    from librae.console.views import signals

    recorded = pd.DataFrame(
        {"signal_type": ["entry", "exit"], "positive": positive, "negative": negative}
    ).assign(graded=False, positive_graded=False, negative_graded=False)
    found = signals.choices(recorded, long=long, short=short)
    return [(each.label, each.side, each.sells, each.mixed) for each in found]


def test_a_signals_button_says_whether_it_buys_or_sells() -> None:
    assert _choices(5, 0, long=True, short=False) == [
        ("Entry (buy)", 0, False, False),
        ("Exit (sell)", 0, True, False),
    ]
    # A run that only sells short stores 1.0 too, and is not to be shown as buying.
    assert _choices(5, 0, long=False, short=True) == [
        ("Entry (sell)", 0, True, False),
        ("Exit (buy)", 0, False, False),
    ]
    # The sign tells the sides apart wherever a run stores it.
    assert _choices(5, 2, long=True, short=True) == [
        ("Entry (buy)", 1, False, False),
        ("Entry (sell)", -1, True, False),
        ("Exit (sell)", 1, True, False),
        ("Exit (buy)", -1, False, False),
    ]
    assert _choices(0, 2, long=False, short=True)[0] == ("Entry (sell)", -1, True, False)
    assert [mixed for *_, mixed in _choices(5, 0, long=True, short=True)] == [True, True]
    assert _choices(5, 0, long=False, short=False)[0] == ("Entry", 0, None, False)


def test_signals_that_cannot_be_told_apart_are_said_to_be_mixed(monkeypatch) -> None:
    def both(rows: pd.DataFrame) -> pd.DataFrame:
        return rows.assign(long=True, short=True)

    mixed = _effectiveness_page(monkeypatch, "run-signal-direction", SIGNAL_SYMBOLS=both)
    assert ">Long and short signals are mixed<" in _page_text(mixed)
    # A rise after one is as good as a fall after another, so nothing is said of them together.
    assert not _figure_rows(mixed) and not mixed.get("plotly_chart")
    text = _page_text(mixed)
    assert "95% range" not in text and "average bar" not in text
    assert "mixed" not in _page_text(_effectiveness_page(monkeypatch, "run-signal-direction"))


def test_a_short_run_reads_as_selling_and_its_prices_are_not_turned_over(monkeypatch) -> None:
    def short(rows: pd.DataFrame) -> pd.DataFrame:
        return rows.assign(short=True)

    sells = _effectiveness_page(monkeypatch, "run-signal-direction", SIGNAL_SYMBOLS=short)
    text = _page_text(sells)
    assert "Entry (sell)" in text and "Entry (buy)" not in text
    assert "sell signals, so a fall is favorable" in text
    known = _effectiveness_page(
        monkeypatch, "run-signal-direction", SIGNAL_SYMBOLS=lambda rows: rows.assign(long=True)
    )
    unknown = _effectiveness_page(monkeypatch, "run-signal-direction")
    assert _figure_rows(unknown) == _figure_rows(known)
    note = "read as buys, as the run does not say which way they go"
    assert note in _page_text(unknown) and note not in _page_text(known) + text
    # The change is as it was. A fall is what a sell wants, so the two excursions trade places.
    (change, excursions), (bought, reached) = _figure_rows(sells), _figure_rows(known)
    assert change == bought
    assert [row[1:3] for row in excursions] == [[row[2], row[1]] for row in reached]
    # Which way is favorable is said on every chart that goes up and down, where it can mislead.
    assert _favorable(sells) == ["↓ Lower is favorable", "↑ Higher is favorable", None]
    assert _favorable(known) == _favorable(unknown) == [None] * 3
    sells.segmented_control(key="librae_signal_view").set_value("Over time").run()
    assert _favorable(sells)[0] == "↓ Lower is favorable"
    chart = _signal_chart(_signal_page(monkeypatch, "run-signal-direction", SIGNAL_SYMBOLS=short))
    assert chart["markers"][0]["shape"] == "arrowDown"
    chart = _signal_chart(_signal_page(monkeypatch, "run-signal-direction"))
    assert chart["markers"][0]["shape"] == "arrowUp"


def _favorable(app: AppTest) -> list[str | None]:
    """The way each chart names as good for the signals, if it does."""
    figures = [json.loads(chart.proto.spec)["layout"] for chart in app.get("plotly_chart")]
    notes = [[each["text"] for each in layout.get("annotations", [])] for layout in figures]
    return [next((note for note in each if "favorable" in note), None) for each in notes]


def _toggle(app: AppTest, table: int, opened: bool, monkeypatch) -> None:
    """Open or close one of the folded parts, which ``AppTest`` has no way to."""
    from streamlit.proto.WidgetStates_pb2 import WidgetState
    from streamlit.testing.v1.element_tree import ElementTree

    sent, name = ElementTree.get_widget_states, app.expander[table].proto.id

    def with_the_table(tree):
        states = sent(tree)
        states.widgets.append(WidgetState(id=name, bool_value=opened))
        return states

    with monkeypatch.context() as patched:
        patched.setattr(ElementTree, "get_widget_states", with_the_table)
        app.run()


def test_the_tables_open_together_and_stay_open_through_another_signal(monkeypatch) -> None:
    app = _effectiveness_page(monkeypatch, "run-signal-both")

    def opened() -> list[bool]:
        assert not app.exception and [each.label for each in app.expander] == ["Table"] * 2
        return [each.proto.expanded for each in app.expander]

    assert opened() == [False, False]
    _toggle(app, 1, True, monkeypatch)
    assert opened() == [True, True]
    app.segmented_control(key="librae_signal_choice_run-signal-both_BTCUSDT").set_value(
        "Exit"
    ).run()
    assert opened() == [True, True]
    view = "librae_signal_view"
    app.segmented_control(key=view).set_value("Over time").run()
    app.segmented_control(key=view).set_value("Time after signal").run()
    next(b for b in app.button if b.label == "Direction Works").click().run()
    assert opened() == [True, True]
    _toggle(app, 0, False, monkeypatch)
    assert opened() == [False, False]


def test_a_run_with_two_signals_lets_you_choose_and_one_with_one_names_it(monkeypatch) -> None:
    one = _effectiveness_page(monkeypatch, "run-signal-direction")
    assert not [w for w in one.segmented_control if w.label == "Signal"]
    assert '<span class="field-value">Entry</span>' in _page_text(one)

    two = _effectiveness_page(monkeypatch, "run-signal-both")
    (choice,) = [w for w in two.segmented_control if w.label == "Signal"]
    assert choice.options == ["Entry", "Exit"]
    entry = _figure_rows(two)
    choice.set_value("Exit").run()
    assert not two.exception and _figure_rows(two) != entry


def test_each_symbol_of_a_run_is_measured_on_its_own_bars(monkeypatch) -> None:
    def two(rows: pd.DataFrame) -> pd.DataFrame:
        return pd.concat([rows, rows.assign(symbol="ETHUSDT", positive=3)], ignore_index=True)

    app = _signal_page(
        monkeypatch,
        "run-signal-direction",
        SIGNAL_SYMBOLS=two,
    )
    symbols = app.selectbox(key="librae_signal_symbol_run-signal-direction")
    assert symbols.options == ["BTCUSDT", "ETHUSDT"]
    reads = []
    read = db.query
    monkeypatch.setattr(
        db, "query", lambda sql, params=(): reads.append(params) or read(sql, params)
    )
    symbols.set_value("ETHUSDT").run()
    assert not app.exception
    assert any("ETHUSDT" in params for params in reads)
    assert not any("BTCUSDT" in params for params in reads)


def test_the_price_chart_opens_on_the_latest_signal_it_can_measure(monkeypatch) -> None:
    app = _signal_page(monkeypatch, "run-signals")
    # The last eight signals of this run have fewer than 24 bars after them, and the page says
    # why it does not open on the newest.
    why = ", the latest with 24 bars after it"
    assert f", signal 69 of 77{why}<" in _page_text(app)
    chart = _signal_chart(app)
    assert chart["window"]["label"] == "24 bars after the signal"
    hour = 3600
    assert chart["window"]["from"] - _named(chart)["time"] == hour
    # From the start of the first of the 24 bars to the start of the last.
    assert chart["window"]["to"] - chart["window"]["from"] == 23 * hour
    # It opens on the bars around the signal, with more either side to drag to.
    first, last = chart["lazy"]["opens"]
    assert last - first < sum(queries.bars_around(24)) * hour
    assert chart["series"][0]["data"][0][0] < first < _named(chart)["time"] < last

    app.button(key="librae_signal_previous").click().run()
    assert ", signal 68 of 77<" in _page_text(app)
    for _ in range(9):
        app.button(key="librae_signal_next").click().run()
    assert ", signal 77 of 77<" in _page_text(app)
    assert app.button(key="librae_signal_next").disabled
    assert re.fullmatch(r"\d of 24 bars after the signal", _signal_chart(app)["window"]["label"])


def _named(chart: dict) -> dict:
    """The mark of the chosen signal, the one with its name beside it."""
    (mark,) = [mark for mark in chart["markers"] if "text" in mark]
    return mark


def _send(app: AppTest, value: dict) -> dict:
    """The chart after it sent ``value``, as it does when the reader drags or clicks."""
    (chart,) = app.get("component_instance")
    app.session_state[json.loads(chart.proto.json_args)["key"]] = value
    app.run()
    assert not app.exception
    return _signal_chart(app)


def _listed(app: AppTest) -> pd.DataFrame:
    """The list of signals."""
    (table,) = app.dataframe
    return table.value


def _shown(app: AppTest) -> tuple[date, str, list[pd.Timestamp]]:
    """The date picked, the text beside it and the marked row's signal: all of one signal."""
    note = re.search(r">(\d\d:\d\d, signal [\d,]+ of [\d,]+)<", _page_text(app))[1]
    key = "librae_signal_list_" + app.dataframe[0].proto.id.split("librae_signal_list_")[1]
    marked = _listed(app)["ts"].iloc[app.session_state[key]["selection"]["rows"]].tolist()
    return app.date_input(key="librae_signal_date").value, note, marked


def test_a_date_jumps_to_its_first_signal_or_the_next_one_after_it(monkeypatch) -> None:
    app = _signal_page(monkeypatch, "run-signal-direction")
    fired = sample("run-signal-direction")[1]["entry"]
    picker = app.date_input(key="librae_signal_date")
    assert (picker.min, picker.max) == (fired[0].date(), fired[-1].date())
    newest = _shown(app)
    assert newest == (
        fired[-1].date(),
        f"{fired[-1]:%H:%M}, signal 200 of 200",
        [fired[-1]],
    )

    days = pd.DatetimeIndex(fired.normalize())
    twice = int(np.flatnonzero(days[1:] == days[:-1])[0])  # a day with two signals: its first
    gap = int(np.flatnonzero(np.diff(days) > pd.Timedelta(days=1))[0])  # none on the day after
    for day, place in ((days[twice], twice), (days[gap] + pd.Timedelta(days=1), gap + 1)):
        app.date_input(key="librae_signal_date").set_value(day.date()).run()
        assert not app.exception
        at = fired[place]
        assert _shown(app) == (at.date(), f"{at:%H:%M}, signal {place + 1} of 200", [at])
        assert _named(_signal_chart(app))["time"] == at.timestamp()
    # The buttons go on from there, and the date with them.
    app.button(key="librae_signal_previous").click().run()
    assert _shown(app)[:2] == (days[gap].date(), f"{fired[gap]:%H:%M}, signal {gap + 1} of 200")


def _asked(start: pd.Timestamp, bars: int) -> dict:
    """What the chart sends for a view of so many hourly bars."""
    first = int(start.timestamp())
    return {"from": first, "to": first + bars * 3600, "length": bars * 3600}


@pytest.mark.parametrize("most", [100_000, 1_000], ids=["held", "read in parts"])
def test_dragging_loads_that_stretch_with_its_signals(most, monkeypatch) -> None:
    monkeypatch.setattr(queries, "MOST_BARS", most)
    app = _signal_page(monkeypatch, "run-signal-direction")
    fired = sample("run-signal-direction")[1]["entry"]
    newest = _shown(app)
    start, hour = pd.Timestamp("2026-05-04", tz="UTC"), pd.Timedelta(hours=1)

    chart = _send(app, request := _asked(start, 100))
    times = [row[0] for row in chart["series"][0]["data"]]
    span = (start - 400 * hour, start + 500 * hour)
    assert (times[0], times[-1]) == tuple(int(ts.timestamp()) for ts in span)
    inside = fired[(fired >= span[0]) & (fired <= span[1])]
    assert [mark["pick"] for mark in chart["markers"]] == [ts.timestamp() for ts in inside]
    assert chart["lazy"]["request"] == request
    # The signal chosen stays the same, out of sight with the bars after it.
    assert _shown(app) == newest and chart["window"] is None

    # A longer view has longer candles, and one mark for those that share a candle.
    chart = _send(app, _asked(start, 2_000))
    assert chart["lazy"]["step"] == 24 * 3600 and chart["lazy"]["finer_below"] == 240 * 4 * 3600
    picks = [mark["pick"] for mark in chart["markers"]]
    assert len({mark["time"] for mark in chart["markers"]}) == len(picks) < len(fired)
    assert "• Pale marks: other signals, or several on one candle" in _page_text(app)


def test_dragging_back_and_forth_reads_each_stretch_of_a_long_run_once(monkeypatch) -> None:
    monkeypatch.setattr(queries, "MOST_BARS", 1_000)
    app = _signal_page(
        monkeypatch, "run-signal-direction", SIGNAL_RUNS=lambda rows: rows.assign(mode="sim")
    )
    reads, read = [], db.query

    def counted(sql, params=()):
        reads.append(sql)
        return read(sql, params)

    monkeypatch.setattr(db, "query", counted)
    start, day = pd.Timestamp("2026-05-04", tz="UTC"), pd.Timedelta(days=1)
    _send(app, _asked(start, 100))
    assert queries.RUN_BARS_BETWEEN in reads and queries.SIGNAL_WINDOWS not in reads
    reads.clear()
    # A sim's too, until the page refreshes: nothing is read for a view of what is held.
    for days in (3, -2, 0):
        first = int(_signal_chart(app)["lazy"]["bounds"][0])
        chart = _send(app, _asked(start + days * day, 100))
        asked = chart["lazy"]["request"]
        times = [row[0] for row in chart["series"][0]["data"]]
        assert times[0] <= max(first, asked["from"] - 2 * 100 * 3600)
        assert times[-1] >= asked["to"] + 2 * 100 * 3600
    assert not {queries.RUN_BARS_BETWEEN, queries.BARS_AROUND, queries.SIGNAL_BARS} & set(reads)


def test_clicking_a_mark_chooses_its_signal_without_moving_the_chart(monkeypatch) -> None:
    app = _signal_page(monkeypatch, "run-signal-direction")
    fired = sample("run-signal-direction")[1]["entry"]
    request = _asked(fired[-3] - pd.Timedelta(hours=10), 100)
    dragged = _send(app, request)
    chart = _send(app, request | {"pick": int(fired[-3].timestamp())})
    at = fired[-3]
    chosen = (at.date(), f"{at:%H:%M}, signal 198 of 200", [at])
    assert _shown(app) == chosen
    assert _named(chart)["time"] == at.timestamp()
    assert chart["window"]["from"] == at.timestamp() + 3600
    assert chart["series"] == dragged["series"] and chart["lazy"] == dragged["lazy"] | {
        "request": chart["lazy"]["request"]
    }
    # It stays chosen while the reader drags on, and the buttons go on from it, to a new chart.
    key = json.loads(app.get("component_instance")[0].proto.json_args)["key"]
    _send(app, _asked(pd.Timestamp("2026-05-04", tz="UTC"), 100))
    assert _shown(app) == chosen
    app.button(key="librae_signal_next").click().run()
    chart = _signal_chart(app)
    assert _named(chart)["time"] == fired[-2].timestamp() and chart["lazy"]["request"] is None
    assert json.loads(app.get("component_instance")[0].proto.json_args)["key"] != key


def test_another_number_of_bars_after_opens_the_chart_on_its_signal_again(monkeypatch) -> None:
    app = _signal_page(monkeypatch, "run-signal-direction")
    _send(app, _asked(pd.Timestamp("2026-05-04", tz="UTC"), 100))
    app.number_input(key="librae_signal_after_run-signal-direction_BTCUSDT").set_value(48).run()
    chart = _signal_chart(app)
    assert chart["lazy"]["request"] is None and chart["window"]["label"].startswith("48 bars")
    assert chart["lazy"]["opens"][0] < _named(chart)["time"] < chart["lazy"]["opens"][1]


def test_a_new_signal_does_not_take_the_chart_away_from_the_reader(monkeypatch) -> None:
    bars, signals = sample("run-signal-random")
    fired = signals["entry"]
    _sampled(monkeypatch, bars, entry=fired[:-1])
    app = _signal_page(
        monkeypatch, "run-signal-random", SIGNAL_RUNS=lambda rows: rows.assign(mode="sim")
    )
    before = _signal_chart(app)
    _sampled(monkeypatch, bars, entry=fired)
    monkeypatch.setattr(db, "clear_query_cache", lambda: None)
    app.button(key="librae_signal_refresh").click().run()
    assert not app.exception
    assert _shown(app)[1] == f"{fired[-2]:%H:%M}, signal 199 of 200"
    assert _signal_chart(app)["lazy"] == before["lazy"]


def test_a_contract_change_is_marked_with_the_closure_it_falls_on(monkeypatch) -> None:
    def futures(rows: pd.DataFrame) -> pd.DataFrame:
        return rows.assign(calendar_id="XTAIFEX", session_mode="extended", rolled=True)

    bars, signals = sample("run-signal-direction")
    local = bars["ts"].dt.tz_convert("Asia/Taipei")
    night = (local.dt.hour >= 15) & (local.dt.dayofweek < 5)
    morning = (local.dt.hour < 5) & local.dt.dayofweek.between(1, 5)
    day = local.dt.hour.between(9, 13) & (local.dt.dayofweek < 5)
    _sampled(monkeypatch, bars[night | morning | day].reset_index(drop=True), **signals)
    app = _signal_page(
        monkeypatch,
        "run-signal-direction",
        SIGNAL_SYMBOLS=futures,
    )
    # librae's rolled series leaves November's month as the session of 15:00 Taipei on the 16th
    # starts.
    chart = _send(app, _asked(pd.Timestamp("2026-11-16", tz="UTC"), 24))
    (change,) = [each for each in chart["breaks"] if each["label"].startswith("Contract change")]
    at = pd.Timestamp("2026-11-16 15:00", tz="Asia/Taipei").timestamp()
    assert change == {
        "time": at,
        "label": "Contract change · Opens 07:00, closed since 05:45",
        "major": True,
    }
    others = [each for each in chart["breaks"] if each != change]
    assert others and all(each["label"].startswith("Opens ") for each in others)
    # Only a weekend's is as long as a day.
    assert {each["label"] for each in others if each["major"]} == {
        "Opens Mon 00:45, closed since Fri 21:00"
    }


def test_a_date_beyond_the_signals_still_shows_one_of_them(monkeypatch) -> None:
    """The field refuses such a date; one that gets past it is read as the last signal's."""
    app = _signal_page(monkeypatch, "run-signal-direction")
    newest = _shown(app)
    for day in (date(2001, 1, 1), date(2050, 1, 1)):
        app.date_input(key="librae_signal_date").set_value(day).run()
        assert not app.exception and _shown(app) == newest


def test_a_date_is_a_day_where_the_console_is(monkeypatch) -> None:
    monkeypatch.setattr(tz, "NAME", "Asia/Taipei")
    app = _signal_page(monkeypatch, "run-signal-direction")
    fired = sample("run-signal-direction")[1]["entry"]
    local = fired.tz_convert("Asia/Taipei")
    # The first signal of a Taipei day that is still the day before in UTC.
    place = next(
        n
        for n in range(1, 200)
        if local[n].date() != fired[n].date() and local[n].date() != local[n - 1].date()
    )
    app.date_input(key="librae_signal_date").set_value(local[place].date()).run()
    assert _shown(app)[:2] == (
        local[place].date(),
        f"{local[place]:%H:%M}, signal {place + 1} of 200",
    )


def test_another_strategy_opens_on_its_own_newest_signal(monkeypatch) -> None:
    app = _signal_page(monkeypatch, "run-signal-direction")
    app.date_input(key="librae_signal_date").set_value(date(2026, 3, 1)).run()
    assert "200 of 200" not in _shown(app)[1]
    for run_id in ("run-signal-random", "run-signal-direction"):
        (card,) = [
            b
            for b in app.button
            if b.key and b.key.startswith("librae_cardpick") and b.label == RUNS[run_id]
        ]
        card.click().run()
        fired = sample(run_id)[1]["entry"]
        assert not app.exception
        assert _shown(app)[:2] == (fired[-1].date(), f"{fired[-1]:%H:%M}, signal 200 of 200")


def test_a_long_runs_newest_signals_are_drawn_before_all_are_measured(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(queries, "MOST_BARS", 1_000)
    reads: list[tuple[str, pd.DataFrame]] = []

    def read(sql, params=()):
        rows = with_signal_runs(query)(sql, params)
        reads.append((sql, rows))
        return rows

    monkeypatch.setattr(db, "query", read)
    app = AppTest.from_string(
        "from librae.console import common\n"
        "from librae.console.views import signal\n"
        "common.request_signal('run-signal-direction')\n"
        "common.sidebar()\nsignal.render()",
    ).run()
    assert not app.exception
    names = {getattr(queries, n): n for n in ("BARS_AROUND", "SIGNAL_WINDOWS")}

    def slow() -> list[tuple[str, bool]]:
        """The slow reads so far, and which measured more than the newest signals."""
        return [
            (names[sql], sql == queries.SIGNAL_WINDOWS and len(rows) > 50)
            for sql, rows in reads
            if sql in names
        ]

    # Within a line these are read at once.
    assert sorted(slow()[:2]) == [("BARS_AROUND", False), ("SIGNAL_WINDOWS", False)]
    assert slow()[2:] == [("SIGNAL_WINDOWS", True)]  # the rest of the list
    assert not any(sql == queries.RUN_BARS for sql, _ in reads)
    (around,) = [rows for sql, rows in reads if sql == queries.BARS_AROUND]
    assert len(around) == sum(queries.bars_around(24))
    # A backtest's rows stay as they are, so what was measured is not read again.
    reads.clear()
    app.button(key="librae_signal_previous").click().run()
    assert slow() == [("BARS_AROUND", False)]
    # Every bar is read once the averages are asked for, some at a time, and not again.
    reads.clear()
    app.radio(key="librae_signal_section").set_value("Effectiveness").run()
    parts = [rows for sql, rows in reads if sql == queries.RUN_BARS_BETWEEN]
    assert [len(rows) for rows in parts] == [1_000] * 8 and not slow()
    reads.clear()
    app.number_input(key="librae_signal_after_run-signal-direction_BTCUSDT").set_value(12).run()
    app.segmented_control(key="librae_signal_view").set_value("Over time").run()
    assert not app.exception
    assert not [sql for sql, _ in reads if sql in (queries.RUN_BARS_BETWEEN, *names)]


def _measured_by_hand(monkeypatch) -> list[tuple]:
    """The measurements the Signal page begins, each a future and the work that ends it."""
    from concurrent.futures import Future

    from librae.console.views import signals

    begun = []

    def later(work):
        begun.append((Future(), work))
        return begun[-1][0]

    monkeypatch.setattr(signals, "PATIENCE", 0)
    monkeypatch.setattr(db, "later", later)
    monkeypatch.setattr(queries, "MOST_BARS", 1_000)
    return begun


def _measure(begun: list[tuple]) -> None:
    for measured, work in begun:
        if not measured.done():
            measured.set_result(work())


def _a_sim(rows: pd.DataFrame) -> pd.DataFrame:
    return rows.assign(mode="sim")


def test_the_page_can_be_used_while_its_signals_are_measured(monkeypatch) -> None:
    begun = _measured_by_hand(monkeypatch)
    app = _signal_page(monkeypatch, "run-signal-direction", SIGNAL_RUNS=_a_sim)
    # The list has every signal at once, and what became of the newest.
    first = _listed(app)
    assert len(first) == 200 and (first["note"][50:] == "Measuring…").all()
    assert first["change"][:50].notna().all() and first["change"][50:].isna().all()
    # A drag or a choice meanwhile is answered, and starts nothing anew.
    asked = _asked(pd.Timestamp("2026-05-04", tz="UTC"), 100)
    assert _send(app, asked)["lazy"]["request"] == asked and len(begun) == 1
    app.button(key="librae_signal_previous").click().run()
    chosen = _shown(app)
    _measure(begun)
    app.run()
    assert _listed(app)["change"].notna().all() and _shown(app) == chosen and len(begun) == 1

    app.radio(key="librae_signal_section").set_value("Effectiveness").run()
    assert "Measuring 200 signals…" in _page_text(app) and not app.get("plotly_chart")
    _measure(begun)
    app.run()
    assert not app.exception and "Measuring" not in _page_text(app)
    assert app.get("plotly_chart") and len(begun) == 2


def test_a_live_runs_measurement_is_not_begun_again_however_long_it_takes(
    monkeypatch, clock
) -> None:
    begun = _measured_by_hand(monkeypatch)
    app = _effectiveness_page(monkeypatch, "run-signal-direction", SIGNAL_RUNS=_a_sim)
    assert len(begun) == 1
    # Slower than the page otherwise keeps what it has read, with the reader going about it.
    section = app.radio(key="librae_signal_section")
    for name in ("Signals", "Effectiveness"):
        clock.now += 2 * db.CACHE_SECONDS
        section.set_value(name).run()
        # The list has one of its own.
        assert not app.exception and len(begun) == 2
    assert "Measuring" in _page_text(app)
    _measure(begun)
    app.run()
    assert "Measuring" not in _page_text(app) and app.get("plotly_chart") and len(begun) == 2


def _goes_on(monkeypatch, run_id: str, most: int) -> Callable[[int], None]:
    """Cut every signal run off this many bars before the end of ``run_id``'s. What it gives sets
    how many are missing from then on."""
    bars, signals = sample(run_id)

    def until(missing: int) -> None:
        stored = bars.head(len(bars) - missing).reset_index(drop=True)
        known = {name: ts[ts <= stored["ts"].iloc[-1]] for name, ts in signals.items()}
        _sampled(monkeypatch, stored, **known)

    until(most)
    return until


def _told(app: AppTest) -> tuple[list[str], list]:
    """What the page says of its signals, without the header's times, and its figures."""
    notes = [e.proto.body for e in app.get("html") if 'class="section-line' in e.proto.body]
    return notes, _figure_rows(app)


def test_a_live_run_that_has_not_gone_on_is_not_measured_again(monkeypatch, clock) -> None:
    begun = _measured_by_hand(monkeypatch)
    app = _effectiveness_page(monkeypatch, "run-signal-direction", SIGNAL_RUNS=_a_sim)
    _measure(begun)
    app.run()
    before = _told(app)
    section = app.radio(key="librae_signal_section")
    for name in ("Signals", "Effectiveness"):
        clock.now += 2 * db.CACHE_SECONDS
        section.set_value(name).run()
        # The list has one of its own.
        assert not app.exception and len(begun) == 2
    assert _told(app) == before and before[1]


def test_a_live_run_that_goes_on_shows_its_last_answer_until_the_next(monkeypatch, clock) -> None:
    from tests.console.sample_data import query

    until = _goes_on(monkeypatch, "run-signal-direction", 300)
    begun = _measured_by_hand(monkeypatch)
    app = _effectiveness_page(monkeypatch, "run-signal-direction", SIGNAL_RUNS=_a_sim)

    # Rows stay cached a while, and those of before must not pass for the new ones.
    cached: dict = {}

    def read(sql, params=()):
        asked = (sql, repr(params))
        if sql == queries.SIGNAL_SYMBOLS or asked not in cached:
            rows = with_signal_runs(query)(sql, params)
            cached[asked] = _a_sim(rows) if sql == queries.SIGNAL_RUNS else rows
        return cached[asked]

    monkeypatch.setattr(db, "query", read)
    monkeypatch.setattr(db, "forget_queries", cached.clear)
    _measure(begun)
    until(150)
    clock.now += 2 * db.CACHE_SECONDS
    app.run()
    _measure(begun)
    app.run()
    before = _told(app)
    assert "200 signals" not in before[0][0] and before[1] and len(begun) == 2
    until(0)
    # The list has the new signals at once.
    clock.now += 2 * db.CACHE_SECONDS
    app.radio(key="librae_signal_section").set_value("Signals").run()
    assert len(_listed(app)) == 200
    app.radio(key="librae_signal_section").set_value("Effectiveness").run()
    assert not app.exception and len(begun) == 4
    assert _told(app) == before
    _measure(begun)
    app.run()
    after = _told(app)
    assert "200 signals" in after[0][0] and len(begun) == 4
    assert after[1] and after[1] != before[1]


def test_an_answer_to_another_question_is_not_shown_meanwhile(monkeypatch, clock) -> None:
    until = _goes_on(monkeypatch, "run-signal-both", 300)
    begun = _measured_by_hand(monkeypatch)
    app = _effectiveness_page(monkeypatch, "run-signal-both", SIGNAL_RUNS=_a_sim)
    _measure(begun)
    app.run()
    first = _told(app)
    side = app.segmented_control(key="librae_signal_choice_run-signal-both_BTCUSDT")
    buys, sells = side.options[:2]
    until(0)
    clock.now += 2 * db.CACHE_SECONDS
    side.set_value(sells).run()
    assert "Measuring" in _told(app)[0][0] and not app.get("plotly_chart")
    side.set_value(buys).run()
    assert _told(app) == first and app.get("plotly_chart")
    # The last answer is one for every number of bars.
    app.number_input(key="librae_signal_after_run-signal-both_BTCUSDT").set_value(12).run()
    assert _figure_rows(app)[0][-1][0] == "12 bars 12 h" and len(begun) == 3


def test_a_live_run_is_measured_again_in_time_as_a_bar_can_be_corrected(monkeypatch, clock) -> None:
    from librae.console.views import signals

    begun = _measured_by_hand(monkeypatch)
    app = _effectiveness_page(monkeypatch, "run-signal-direction", SIGNAL_RUNS=_a_sim)
    _measure(begun)
    app.run()
    before = _told(app)
    bars, fired = sample("run-signal-direction")
    _sampled(monkeypatch, bars.assign(open=bars["open"].mean()), **fired)
    clock.now += signals._STALE_SECONDS - 1
    app.run()
    assert _told(app) == before and len(begun) == 1
    clock.now += db.CACHE_SECONDS
    app.run()
    assert _told(app) == before and len(begun) == 2
    _measure(begun)
    app.run()
    assert not app.exception and _told(app) != before and len(begun) == 2


def _page_with_results_apart(monkeypatch, run_id: str, **changes) -> tuple[AppTest, list[str]]:
    """The Signal page with a button that draws its results alone, and the queries it asks. A
    click in the results does so too in a browser, while ``AppTest`` runs the whole page."""
    from tests.console.sample_data import query

    altered = {getattr(queries, name): change for name, change in changes.items()}
    asked: list[str] = []

    def read(sql, params=()):
        asked.append(sql)
        rows = with_signal_runs(query)(sql, params)
        return altered[sql](rows) if sql in altered else rows

    monkeypatch.setattr(db, "query", read)
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from librae.console import common\n"
        "from librae.console.views import signal\n"
        f"common.request_signal('{run_id}')\n"
        "common.sidebar()\nsignal.render()\n"
        "alone = lambda: st.rerun('librae_signal_results')\n"
        "st.button('Alone', key='alone', on_click=alone)",
    ).run()
    assert not app.exception
    return app, asked


def test_going_to_the_other_section_reads_nothing_of_the_rest_of_the_page(monkeypatch) -> None:
    app, asked = _page_with_results_apart(monkeypatch, "run-signal-direction", SIGNAL_RUNS=_a_sim)
    first = _shown(app)

    def go_to(section: str) -> None:
        app.run()  # the button is not among the results
        asked.clear()
        app.radio(key="librae_signal_section").set_value(section)
        app.button(key="alone").click().run()
        assert not app.exception and asked == []

    go_to("Effectiveness")
    assert not app.dataframe and len(app.get("plotly_chart")) == 3
    app.segmented_control(key="librae_signal_view").set_value("Over time").run()
    go_to("Signals")
    assert _shown(app) == first and not app.get("plotly_chart")
    # A control that only one section has keeps its value through the other.
    go_to("Effectiveness")
    assert app.segmented_control(key="librae_signal_view").value == "Over time"


def test_a_section_is_drawn_before_the_page_looks_whether_the_run_has_gone_on(
    monkeypatch, clock
) -> None:
    from librae.console.views import signals

    until = _goes_on(monkeypatch, "run-signal-direction", 300)
    app, asked = _page_with_results_apart(monkeypatch, "run-signal-direction", SIGNAL_RUNS=_a_sim)
    drawn: list[tuple[int, bool]] = []
    listed = signals._list

    def draw(reading, shown):
        listed(reading, shown)
        drawn.append((len(signals._fired(reading)), queries.SIGNAL_SYMBOLS in asked))

    monkeypatch.setattr(signals, "_list", draw)
    app.radio(key="librae_signal_section").set_value("Effectiveness").run()
    until(0)
    clock.now += 2 * db.CACHE_SECONDS
    asked.clear()
    app.radio(key="librae_signal_section").set_value("Signals")
    app.button(key="alone").click().run()
    # First what was held, then, once that was looked at, the new signals.
    assert not app.exception and len(_listed(app)) == 200
    assert drawn[0][0] < 200 and drawn == [(drawn[0][0], False), (200, True)]
    assert queries.SIGNAL_RUNS not in asked and queries.ACCOUNT_OVERVIEW_SIGNALS not in asked

    # Signals the controls do not know yet are for the whole page to draw.
    both = sample("run-signal-both")
    _sampled(monkeypatch, both[0], **both[1])
    clock.now += db.CACHE_SECONDS / 2
    app.run()
    clock.now += signals._STALE_SECONDS
    asked.clear()
    app.button(key="alone").click().run()
    assert not app.exception and queries.SIGNAL_RUNS in asked
    assert [each.label for each in app.segmented_control].count("Signal") == 1


def test_refresh_shows_the_last_answer_until_it_is_measured_again(monkeypatch) -> None:
    begun = _measured_by_hand(monkeypatch)
    monkeypatch.setattr(db, "clear_query_cache", lambda: None)
    app = _effectiveness_page(monkeypatch, "run-signal-direction")
    app.button(key="librae_signal_refresh").click().run()
    assert "Measuring" in _told(app)[0][0]  # nothing is measured yet
    _measure(begun)
    app.run()
    before, count = _told(app), len(begun)
    app.button(key="librae_signal_refresh").click().run()
    assert not app.exception and _told(app) == before and len(begun) == count + 1


def test_the_newest_measured_signal_is_found_behind_many_that_are_not(monkeypatch) -> None:
    bars, _ = sample("run-signal-random")
    # The last 70 signals wait for bars that have not come.
    _sampled(monkeypatch, bars, entry=bars["ts"].iloc[[*range(100, 400, 3), *range(7930, 8000)]])
    texts = []
    for most in (100_000, 1_000):
        monkeypatch.setattr(queries, "MOST_BARS", most)
        app = _signal_page(
            monkeypatch, "run-signal-random", SIGNAL_RUNS=lambda rows: rows.assign(mode="sim")
        )
        app.number_input(key="librae_signal_after_run-signal-random_BTCUSDT").set_value(100).run()
        texts.append(_page_text(app))
    assert all(", signal 100 of 170" in text for text in texts)


def test_many_bars_after_a_signal_are_drawn_in_coarser_candles(monkeypatch) -> None:
    app = _signal_page(monkeypatch, "run-signal-direction")
    assert "each candle" not in _page_text(app)
    app.number_input(key="librae_signal_after_run-signal-direction_BTCUSDT").set_value(400).run()
    assert not app.exception
    assert ">each candle 4 h<" in _page_text(app)
    chart = _signal_chart(app)
    first, last = chart["lazy"]["opens"]
    assert chart["lazy"]["step"] == 4 * 3600
    assert (last - first) / chart["lazy"]["step"] <= queries.SIGNAL_CANDLES


@pytest.mark.parametrize("mode", ["backtest", "sim"])
def test_too_few_signals_get_no_answer_interval_or_chart(mode, monkeypatch) -> None:
    app = _effectiveness_page(
        monkeypatch, "run-signal-rare", SIGNAL_RUNS=lambda rows: rows.assign(mode=mode)
    )
    text = unescape(_page_text(app))
    count = "6 signals so far" if mode == "sim" else "6 signals"
    assert f"<strong>Too few to judge:</strong> {count}, at least 30 needed." in text
    # Nothing is read from so few, and no figure of them invites it.
    assert not app.get("plotly_chart") and not _figure_rows(app) and "Median" not in text
    assert not [w for w in app.segmented_control if w.key == "librae_signal_view"]
    assert "Too few" not in _page_text(_effectiveness_page(monkeypatch, "run-signal-random"))


@pytest.mark.parametrize(
    ("fired", "why"),
    [
        (
            slice(500, 540),
            "many of the 40 signals are within 24 bars of one another. Together they tell as much "
            "as 1 separate",
        ),
        # 31 windows that do not overlap, two of which stand for 24 signals each.
        (
            [*range(0, 29 * 48, 48), *range(1_500, 1_524), *range(3_000, 3_024)],
            "many of the 77 signals are within 24 bars of one another. Together they tell as much "
            "as 5 separate",
        ),
        (slice(-40, None), "15 of 40 signals can be measured over 24 bars"),
    ],
)
def test_enough_signals_can_still_be_too_few_to_judge(fired, why, monkeypatch) -> None:
    bars, _ = sample("run-signal-random")
    _sampled(monkeypatch, bars, entry=bars["ts"].iloc[fired])
    text = _page_text(_effectiveness_page(monkeypatch, "run-signal-random"))
    assert f"{why}, at least 30 needed." in text


def test_a_sims_warmup_is_not_what_its_signals_are_compared_with(monkeypatch) -> None:
    """A sim whose signal fired on every bar it decided has nothing to compare it with."""
    bars, _ = sample("run-signal-random")
    decided = bars["ts"].iloc[-1000:]
    _sampled(monkeypatch, bars, entry=decided)
    app = _effectiveness_page(
        monkeypatch,
        "run-signal-random",
        SIGNAL_SYMBOLS=lambda rows: rows.assign(since=decided.iloc[0]),
    )
    change, excursions = _figure_rows(app)
    assert all(row[2] == row[5] == "–" and "–" not in (row[1], row[4]) for row in change)
    assert all(row[4] == "–" and row[1] != "–" for row in excursions)
    text = _page_text(app)
    assert "every bar has a signal, so there is no other to compare with" in text
    assert f"975 of 1,000 signals, {tz.local(decided.iloc[0]):%Y-%m-%d} to " in text


def _left_out(app: AppTest) -> tuple[int, int, int, list[int]]:
    """How many signals the page says it measured, of how many, how many it left out, and the
    count it gives for each reason."""
    text = unescape(_page_text(app)).replace(",", "")
    measured, total = map(int, re.search(r">(\d+) of (\d+) signals 20", text).groups())
    said = re.search(r">(\d+) left out((?:\n• \d+: [^\n<]+)+)", text)
    return measured, total, int(said[1]), [int(n) for n in re.findall(r"• (\d+):", said[2])]


@pytest.mark.parametrize("most", [100_000, 1_000])
def test_every_signal_left_out_is_counted_under_one_reason(most, monkeypatch) -> None:
    def futures(rows: pd.DataFrame) -> pd.DataFrame:
        return rows.assign(calendar_id="XTAIFEX", session_mode="extended")

    bars, _ = sample("run-signal-random")
    ts = bars["ts"]
    minutes = pd.Timedelta(minutes=10)
    # Ten on a bar that has another, and seven that the run ends too soon after.
    fired = pd.concat([ts.iloc[:7_900:20], ts.iloc[100:300:20] + minutes, ts.iloc[-7:]])
    _sampled(monkeypatch, bars, entry=fired.sort_values())
    monkeypatch.setattr(queries, "MOST_BARS", most)
    app = _effectiveness_page(monkeypatch, "run-signal-random", SIGNAL_SYMBOLS=futures)
    measured, total, missing, reasons = _left_out(app)
    assert total == len(fired) and total - measured == missing == sum(reasons)
    crossing, ended, unlisted = reasons
    assert crossing > 0 and (ended, unlisted) == (7, 10)
    text = unescape(_page_text(app))
    assert ": the futures contract changed by the end of the 24 bars after" in text
    assert ": the run ended before the open after the 24 bars" in text


def test_signals_left_out_for_a_contract_change_are_not_said_to_lack_bars(monkeypatch) -> None:
    """All of them fire within 24 bars of a change, with months of bars to come."""
    bars, _ = sample("run-signal-random")
    changes = contract_changes(bars["ts"], "XTAIFEX", rolled=False)
    before = bars["ts"].searchsorted(changes[2:10])
    fired = bars["ts"].iloc[np.add.outer(before, np.arange(-20, -2)).ravel()]
    _sampled(monkeypatch, bars, entry=fired)

    def futures(rows: pd.DataFrame) -> pd.DataFrame:
        return rows.assign(calendar_id="XTAIFEX", session_mode="extended")

    text = _page_text(_effectiveness_page(monkeypatch, "run-signal-random", SIGNAL_SYMBOLS=futures))
    assert "0 of 144 signals can be measured over 24 bars, at least 30 needed." in text
    assert "144: the futures contract changed by the end of the 24 bars after" in text


def test_the_list_says_what_became_of_every_signal(monkeypatch) -> None:
    ended = _listed(_signal_page(monkeypatch, "run-signals"))
    assert ended["number"].tolist() == list(range(77, 0, -1))
    assert ended["ts"].is_monotonic_decreasing
    # A backtest's last signals are only where its data ends.
    assert (ended["note"][:8] == "Run ended first").all() and (ended["note"][8:] == "").all()
    figures = ended[["end_price", "change", "range"]]
    assert figures[:8].isna().all(axis=None) and figures[8:].notna().all(axis=None)

    def sim(rows: pd.DataFrame) -> pd.DataFrame:
        return rows.assign(mode="sim")

    running = _listed(_signal_page(monkeypatch, "run-signals", SIGNAL_RUNS=sim))
    assert (running["note"][:8] == "So far").all() and running["change"].notna().all()

    # A list with nothing to say of any has no column for it.
    done = _listed(_signal_page(monkeypatch, "run-signal-direction"))
    assert "note" not in done
    bars, signals = sample("run-signal-direction")
    start = bars["ts"].searchsorted(signals["entry"][-1]) + 1
    first, last = bars["open"][start], bars["close"][start + 23]
    assert done["change"][0] == pytest.approx(100 * (last / first - 1))
    after = bars.iloc[start : start + 24]
    assert done["range"][0] == pytest.approx(
        100 * (after["high"].max() - after["low"].min()) / first
    )


def test_a_click_on_a_row_takes_the_chart_to_its_signal(monkeypatch) -> None:
    from librae.console.views import signals

    app = _signal_page(monkeypatch, "run-signal-direction")
    fired = sample("run-signal-direction")[1]["entry"]
    state = {"table": {"selection": {"rows": [30]}}}
    monkeypatch.setattr(signals.st, "session_state", state)
    signals._choose_row("key", "table", fired[::-1], [0])
    assert state[signals._CHOSEN_KEY] == ("key", fired[-31])
    assert state[signals._JUMPS_KEY] == 1
    # A click on the chosen row takes its mark away and leaves the chart; the page puts it back.
    state["table"] = {"selection": {"rows": []}}
    signals._choose_row("key", "table", fired[::-1], [30])
    assert state[signals._JUMPS_KEY] == 1
    monkeypatch.undo()
    assert not app.exception


def test_the_marked_row_sent_back_by_the_browser_is_not_a_click_on_it(monkeypatch) -> None:
    """It goes with the reader's next action, whatever that is. A drag of the chart then keeps the
    chart, instead of a new one that opens on the signal."""
    from streamlit.proto.WidgetStates_pb2 import WidgetState
    from streamlit.testing.v1.element_tree import ElementTree

    def chart_key(app: AppTest) -> str:
        (chart,) = app.get("component_instance")
        return json.loads(chart.proto.json_args)["key"]

    app = _signal_page(monkeypatch, "run-signal-direction")
    app.button(key="librae_signal_previous").click().run()
    opened, sent = chart_key(app), ElementTree.get_widget_states
    rows = [1]

    def with_the_row(tree):
        # ``AppTest`` leaves out what a table has selected.
        states = sent(tree)
        selected = {"selection": {"rows": rows, "columns": [], "cells": []}}
        states.widgets.append(
            WidgetState(id=app.dataframe[0].proto.id, string_value=json.dumps(selected))
        )
        return states

    monkeypatch.setattr(ElementTree, "get_widget_states", with_the_row)
    app.run()
    assert chart_key(app) == opened and _shown(app)[2] == [_listed(app)["ts"][1]]
    rows = [30]
    app.run()
    assert chart_key(app) != opened and _shown(app)[2] == [_listed(app)["ts"][30]]


def test_the_list_has_pages_only_past_its_most_rows(monkeypatch) -> None:
    from librae.console.views import signals

    assert not [
        n for n in _signal_page(monkeypatch, "run-signal-direction").number_input if "page" in n.key
    ]
    monkeypatch.setattr(signals, "LIST_ROWS", 90)
    for most in (100_000, 1_000):
        monkeypatch.setattr(queries, "MOST_BARS", most)
        app = _signal_page(monkeypatch, "run-signal-direction")
        fired = sample("run-signal-direction")[1]["entry"]
        assert len(_listed(app)) == 90 and "1–90 of 200" in _page_text(app)
        (page,) = [n for n in app.number_input if "page" in n.key]
        page.set_value(3).run()
        assert not app.exception
        assert _listed(app)["ts"].tolist() == fired[:20][::-1].tolist()
        assert _listed(app)["number"].tolist() == list(range(20, 0, -1))
        assert _listed(app)["change"].notna().all()
        # The signal in the chart stays, and the page says where it is.
        assert _shown(app)[1:] == (f"{fired[-1]:%H:%M}, signal 200 of 200", [])
        assert any(c.value == "The chosen signal, number 200, is on page 1." for c in app.caption)


def test_the_section_and_the_chosen_signal_stay_through_each_other(monkeypatch) -> None:
    app = _signal_page(monkeypatch, "run-signal-direction")
    app.button(key="librae_signal_previous").click().run()
    before = _shown(app)
    app.radio(key="librae_signal_section").set_value("Effectiveness").run()
    assert not app.exception and not app.dataframe and len(_figure_rows(app)) == 2
    app.radio(key="librae_signal_section").set_value("Signals").run()
    assert _shown(app) == before and not app.get("plotly_chart")
    # Another strategy keeps the section and starts on its own newest signal.
    app.radio(key="librae_signal_section").set_value("Effectiveness").run()
    (card,) = [
        b
        for b in app.button
        if (b.key or "").startswith("librae_cardpick") and b.label == "Random Signal"
    ]
    card.click().run()
    assert app.radio(key="librae_signal_section").value == "Effectiveness"
    app.radio(key="librae_signal_section").set_value("Signals").run()
    assert "signal 200 of 200" in _shown(app)[1]


def test_the_preview_opens_on_a_deployment(monkeypatch) -> None:
    monkeypatch.setattr(db, "query", db.query)  # the preview puts its own rows there
    app = AppTest.from_file(str(Path(__file__).with_name("preview.py")), default_timeout=60).run()
    assert not app.exception
    assert "Momentum Trend" in _page_text(app) and app.get("component_instance")


def test_a_sims_signal_on_its_newest_bar_waits_for_the_next(monkeypatch) -> None:
    bars, signals = sample("run-signal-random")
    _sampled(monkeypatch, bars, entry=[*signals["entry"], bars["ts"].iloc[-1]])
    app = _signal_page(
        monkeypatch, "run-signal-random", SIGNAL_RUNS=lambda rows: rows.assign(mode="sim")
    )
    newest = _listed(app).iloc[0]
    assert newest["note"] == "No next bar yet"
    assert newest[["start_price", "end_price", "change", "range"]].isna().all()
    app.button(key="librae_signal_next").click().run()
    assert not app.exception and _signal_chart(app)["window"] is None


@pytest.mark.parametrize(
    ("changes", "says"),
    [
        ({"SIGNAL_SYMBOLS": lambda rows: rows.head(0)}, "This run recorded no signals."),
        (
            {"SIGNAL_SYMBOLS": lambda rows: rows.assign(first_bar=pd.NaT)},
            "This run stored no bars for this symbol",
        ),
        ({"RUN_SIGNALS": lambda rows: rows.head(0)}, "None of these signals falls on a bar"),
    ],
)
def test_a_run_without_signals_or_bars_says_so(changes, says, monkeypatch) -> None:
    app = _signal_page(monkeypatch, "run-signal-direction", **changes)
    assert any(says in info.value for info in app.info)
    assert not app.get("plotly_chart") and not app.get("component_instance")


@pytest.mark.parametrize("bars_stored", [2, 30])
def test_a_run_with_hardly_any_bars_still_draws(bars_stored, monkeypatch) -> None:
    bars, _ = sample("run-signal-random")
    bars = bars.head(bars_stored)
    _sampled(monkeypatch, bars, entry=bars["ts"].iloc[[0, -1]])
    app = _effectiveness_page(monkeypatch, "run-signal-random")
    assert "2 signals, at least 30 needed." in _page_text(app)
    assert not _figure_rows(app)
    assert len(_listed(_signal_page(monkeypatch, "run-signal-random"))) == 2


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
        "st.session_state.setdefault(common.MODE_KEY, 'sim')\n"
        "page = st.radio('Page', ['strategy', 'signal', 'overview'], key='test_page')\n"
        "common.sidebar()\n"
        "{'strategy': strategy, 'signal': signal, 'overview': runs}[page].render()",
    ).run()
    app.segmented_control(key=common.STRATEGY_HEAD_MODE_KEY).set_value("backtest").run()
    app.segmented_control(key=common.ACCOUNT_KEY).set_value("USD-secondary").run()
    calls.clear()
    app.radio(key="test_page").set_value("signal").run()
    # The page keeps the mode and strategy chosen on the strategy page where it can.
    assert app.segmented_control(key=common.SIGNAL_FILTER_KEY).value == "backtest"
    next(b for b in app.button if b.label == "Signal Lab").click().run()
    assert not app.exception
    assert queries.RUN_ACCOUNTS not in calls
    assert queries.PERFORMANCE not in calls
    assert queries.SIGNAL_SYMBOLS in calls
    assert app.session_state[common.RUN_KEY] == "run-trend-backtest"
    app.radio(key="test_page").set_value("overview").run()
    app.radio(key="test_page").set_value("strategy").run()
    assert not app.exception
    # The strategy picked on the signal page carries over, with its own run.
    assert app.session_state[common.STRATEGY_KEY] == "Signal Lab"
    assert app.session_state[common.RUN_KEY] == "run-signals"
    app.radio(key="test_page").set_value("signal").run()
    assert app.session_state[common.SIGNAL_NAME_KEY] == "Signal Lab"


@pytest.mark.parametrize(
    ("timed_out", "message", "still_drawn"),
    [
        ("RECENT_MARKS_SIGNALS", "The strategy cards are not shown", "signal 200 of 200"),
        ("ACCOUNT_OVERVIEW_SIGNALS", "The strategy cards are not shown", "signal 200 of 200"),
        ("SIGNAL_BARS", "The signal measurements are not shown", "Direction Works"),
        ("SIGNAL_WINDOWS", "The signal measurements are not shown", "Direction Works"),
        ("RUN_BARS_BETWEEN", "The averages after a signal are not shown", "Direction Works"),
        ("BARS_AROUND", "The prices around the signals are not shown", "All signals"),
        ("SIGNAL_SYMBOLS", "The signal runs are not shown", "Direction Works"),
        ("SIGNAL_RUNS", "The signal runs are not shown", "Signal"),
    ],
)
def test_a_timed_out_read_names_what_is_missing_and_leaves_the_rest_of_the_page(
    timed_out, message, still_drawn, monkeypatch
) -> None:
    from psycopg2.errors import QueryCanceled

    from tests.console.sample_data import query

    monkeypatch.setattr(queries, "MOST_BARS", 1_000)  # so that it is read as a long run is

    def read(sql, params=()):
        if sql == getattr(queries, timed_out):
            raise QueryCanceled("canceling statement due to statement timeout")
        return with_signal_runs(query)(sql, params)

    monkeypatch.setattr(db, "query", read)
    app = AppTest.from_string(
        "from librae.console import common\n"
        "from librae.console.views import signal\n"
        "common.request_signal('run-signal-direction')\n"
        "common.sidebar()\nsignal.render()",
    )
    if timed_out == "RUN_BARS_BETWEEN":
        app.session_state["librae_signal_section"] = "Effectiveness"
    app.run()

    assert not app.exception
    assert any(message in error.value for error in app.error)
    assert all("took too long" in error.value for error in app.error)
    assert still_drawn in _page_text(app)


@pytest.mark.parametrize("lists_read", [False, True])
@pytest.mark.parametrize("page", ["runs", "signal", *SECTIONS])
def test_a_page_says_why_it_shows_nothing_where_the_database_refuses(
    page, lists_read, monkeypatch, caplog
) -> None:
    import psycopg2

    from tests.console.sample_data import query

    lists = (queries.RUNS, queries.SIGNAL_RUNS, queries.STRATEGY_RUNS, queries.RUN_ACCOUNTS)

    def read(sql, params=()):
        if lists_read and sql in lists:
            return with_signal_runs(query)(sql, params)
        raise psycopg2.OperationalError('too many connections for role "reader"')

    monkeypatch.setattr(db, "query", read)
    if page in SECTIONS:
        app = _strategy_app(page)
    else:
        app = AppTest.from_string(f"from librae.console.views import {page}\n{page}.render()")
    app.run()
    assert not app.exception and app.error
    for error in app.error:
        assert "the database did not answer or refused the connection" in error.value
        assert "Press Refresh, or reload the page, to try again." in error.value
    assert "too many connections" in caplog.text  # the cause is the operator's to read


def test_a_measurement_that_failed_is_told_at_once_and_begun_again(monkeypatch) -> None:
    from psycopg2.errors import QueryCanceled

    begun = _measured_by_hand(monkeypatch)
    app = _effectiveness_page(monkeypatch, "run-signal-direction")
    assert "Measuring 200 signals…" in _page_text(app) and len(begun) == 1
    begun[0][0].set_exception(QueryCanceled("canceling statement due to statement timeout"))
    app.run()
    assert not app.exception and "Measuring" not in _page_text(app)
    (error,) = app.error
    assert "The averages after a signal are not shown: reading them took too long" in error.value
    app.run()
    assert len(begun) == 2 and "Measuring" in _page_text(app)
    _measure(begun)
    app.run()
    assert not app.exception and not app.error and app.get("plotly_chart")


def test_a_part_says_that_the_console_was_busy(monkeypatch) -> None:
    def read(sql, params=()):
        raise db.ConsoleBusy("all 3 database connections of the console stayed in use for 30 s")

    monkeypatch.setattr(db, "query", read)
    app = AppTest.from_string("from librae.console.views import runs\nruns.render()").run()
    assert not app.exception
    (error,) = app.error
    assert "The runs are not shown: the console was busy with other reads." in error.value


def test_a_list_that_could_not_be_measured_is_not_read_again_by_the_page(monkeypatch) -> None:
    import psycopg2

    begun = _measured_by_hand(monkeypatch)
    app = _signal_page(monkeypatch, "run-signal-direction")
    ((listed, _),) = begun
    listed.set_exception(psycopg2.OperationalError("server closed the connection unexpectedly"))
    app.run()
    assert not app.exception
    assert any("The list of signals are not shown" in error.value for error in app.error)


def _long_reading(monkeypatch):
    """What the Signal page asks of a run read as a long one is, without the page."""
    from librae.console.views import signals

    from tests.console.sample_data import query

    monkeypatch.setattr(queries, "MOST_BARS", 1_000)
    monkeypatch.setattr(db, "query", with_signal_runs(query))
    held = signals._Held("run-signal-direction", "backtest")
    symbol = held.recorded()["symbol"].iloc[0]
    choice = signals.Choice("entry", 0, "Entry")
    return signals._Reading(held, held.run_id, held.mode, "H1", symbol, choice, horizon=24)


def test_many_windows_are_read_in_parts_that_say_the_same(monkeypatch) -> None:
    from librae.console.views import signals

    reading = _long_reading(monkeypatch)
    asked, read, fired = [], db.query, signals._fired(reading)
    monkeypatch.setattr(db, "query", lambda *each: asked.append(each[0]) or read(*each))
    whole = signals._windows(reading, fired)
    assert asked == [queries.SIGNAL_WINDOWS]
    monkeypatch.setattr(queries, "WINDOW_BARS", 60 * reading.horizon)
    parts = signals._windows(reading, fired)
    assert len(fired) == 200 and asked == [queries.SIGNAL_WINDOWS] * 5
    pd.testing.assert_frame_equal(parts, whole)


def test_a_measurement_of_many_parts_ends_as_one_statement_would(monkeypatch, clock) -> None:
    from librae.console.views import signals
    from psycopg2.errors import QueryCanceled

    reading = _long_reading(monkeypatch)
    read, fired = db.query, signals._fired(reading)

    def slow(sql, params=()):
        clock.now += 25
        return read(sql, params)

    monkeypatch.setattr(db, "query", slow)
    monkeypatch.setattr(queries, "WINDOW_BARS", 1)
    with pytest.raises(QueryCanceled):
        signals._windows(reading, fired)
    assert clock.now == 75


def test_a_deep_link_to_a_run_selects_its_mode_on_both_pages(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    script = (
        "import streamlit as st\n"
        "from librae.console import common\n"
        "from librae.console.views import {page}\n"
        "st.session_state.setdefault(common.MODE_KEY, 'sim')\n"
        "common.{request}('{run}')\n"
        "common.sidebar()\n{page}.render()"
    )
    app = AppTest.from_string(
        script.format(page="strategy", request="request_run", run="run-breakout"),
    ).run()
    assert app.segmented_control(key=common.STRATEGY_FILTER_KEY).value == "live"
    assert (
        _title(app) == "Volatility Breakout" and app.session_state[common.RUN_KEY] == "run-breakout"
    )
    assert "Stalled" in _html(app, 'class="strategy-head"')

    app = AppTest.from_string(
        script.format(page="signal", request="request_signal", run="run-carry")
    ).run()
    assert not app.exception
    assert app.segmented_control(key=common.SIGNAL_FILTER_KEY).value == "live"
    assert _title(app) == "Funding Carry"
    assert app.session_state[common.SIGNAL_RUN_KEY] == "run-carry"
    head = _html(app, 'class="strategy-head"')
    assert ">H1<" in head and "Halted" in head
    assert "Updated " in _html(app, 'class="strategy-head-meta"')


def test_run_directory_keeps_signal_only_runs(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _overview_app("All")
    assert not app.exception
    assert "run-signals" in _directory(app)["run_id"].tolist()
    assert app.metric[0].value == str(len(query(queries.RUNS)))


def test_the_run_directory_runs_by_mode_then_start_and_clicks_follow_that_order(
    monkeypatch,
) -> None:
    from librae.console.views import runs as runs_view

    from tests.console.sample_data import query

    def two_accounts(sql, params=()):
        frame = query(sql, params)
        if sql == queries.ACCOUNT_OVERVIEW:
            second = frame[frame["run_id"] == "run-trend"].assign(account_id="USD-secondary")
            frame = pd.concat([frame, second], ignore_index=True)
            # One run with no start time falls back to its run time.
            frame.loc[frame["run_id"] == "run-breakout", "started_at"] = pd.NaT
        return frame

    monkeypatch.setattr(db, "query", two_accounts)
    app = _overview_app("All")
    assert not app.exception
    assert not app.multiselect
    shown = _directory(app)
    modes = shown["mode"].str.lower().tolist()
    assert modes == sorted(modes, key=["live", "sim", "backtest"].index)
    ids = shown["run_id"].tolist()
    assert ids.index("run-carry") < ids.index("run-breakout")  # live: newest start first
    assert ids == app.session_state["librae_runs_shown"]
    trend = [i for i, run_id in enumerate(ids) if run_id == "run-trend"]
    assert trend == list(range(trend[0], trend[0] + 2))  # one run's accounts stay together
    assert runs_view.clicked_run(trend[1], app.session_state["librae_runs_shown"]) == "run-trend"
    assert app.session_state["librae_runs_accounts_shown"][trend[1]] == "USD-secondary"


def test_directory_order_puts_live_before_sim_before_backtest_newest_start_first() -> None:
    now = pd.Timestamp("2026-12-01", tz="UTC")
    table = pd.DataFrame(
        {
            "run_id": ["b1", "s1", "l1", "l2", "s2"],
            "account_id": ["a"] * 5,
            "mode": ["backtest", "sim", "live", "live", "sim"],
            "started_at": [
                now,
                now,
                now - pd.Timedelta(days=2),
                pd.NaT,
                now - pd.Timedelta(days=1),
            ],
            "run_at": [now] * 4 + [now - pd.Timedelta(days=1)],
        }
    )
    assert queries.directory_order(table)["run_id"].tolist() == ["l2", "l1", "s1", "s2", "b1"]


def test_overview_distinguishes_missing_historical_and_delayed_equity(monkeypatch) -> None:
    from librae.console import queries

    from tests.console.sample_data import CLOSED_RUN, STOPPED_RUN, query

    def mixed_freshness(sql, params=()):
        frame = query(sql, params)
        if sql == queries.ACCOUNT_OVERVIEW:
            frame.loc[frame["run_id"] == "run-carry", "halted"] = False
            frame.loc[frame["run_id"] == "run-carry", "last_heartbeat_at"] = pd.NaT
            # A weekend: the closed run's newest equity is days old, and not overdue.
            frame.loc[frame["run_id"] == CLOSED_RUN, "last_equity_at"] -= pd.Timedelta(days=2)
        if sql == queries.RECENT_MARKS:
            frame.loc[frame["run_id"] == "run-breakout", "ts"] -= pd.Timedelta(hours=4)
        return frame

    monkeypatch.setattr(db, "query", mixed_freshness)
    app = _overview_app("All")
    assert not app.exception
    assert app.title[0].value == "Overview"
    assert not app.warning
    table = _directory(app).set_index("run_id")
    expected = {
        "run-trend": "Current",
        "run-signals": "No data",
        "run-carry": "Current",
        "run-breakout": "Delayed",
        CLOSED_RUN: "Current",
        "run-backtest": "Historical",
        "run-trend-backtest": "Historical",
        # A recorded shutdown has no live freshness to judge.
        STOPPED_RUN: "Historical",
    }
    assert {key: table["freshness"][key] for key in expected} == expected
    # The directory names the same state as each run's header chip.
    assert table["status"][CLOSED_RUN] == "Market closed"
    assert table["status"]["run-carry"] == table["status"]["run-breakout"] == "Stalled"
    assert table["status"]["run-basis-spread"] == "Bankrupt"
    assert table["status"][STOPPED_RUN] == "Stopped"
    assert table["status"]["run-backtest"] == "Finished"
    assert "behind" not in table.columns
    assert not app.dataframe[0].proto.selection_mode
    # A run waiting for its market is still running; the stalled and bankrupt need attention,
    # and a run that was stopped needs neither.
    values = {m.label: m.value for m in app.metric}
    assert values["Running"] == "5" and values["Needs attention"] == "3"


def test_run_request_replaces_an_unrelated_strategy_mode_and_account(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from librae.console import common\n"
        "st.session_state[common.STRATEGY_KEY] = 'Momentum Trend'\n"
        "common.request_run('run-carry', 'USD-secondary')\n"
        "common.sidebar()\n"
        "header = common.run_selectors()\n"
        "with header.controls:\n"
        "    selected = common.account_control(common.selection())\n"
        "st.text(selected.run['strategy_name'])\n"
        "st.text(selected.run['run_id'])\n"
        "st.text(selected.account_id)\n"
    ).run()
    assert not app.exception
    assert [item.value for item in app.text] == ["Funding Carry", "run-carry", "USD-secondary"]


def test_run_options_list_one_mode_newest_first_and_each_mode_has_its_default(monkeypatch) -> None:
    from librae.console import common, queries

    from tests.console.sample_data import query

    def more_runs(sql, params=()):
        frame = query(sql, params)
        if sql == queries.RUNS:
            base = frame[frame["run_id"] == "run-trend"]
            extras = []
            for run_id, mode, days in [
                ("run-trend-live", "live", 30),
                ("run-trend-sim-older", "sim", 40),
            ]:
                extra = base.copy()
                extra["run_id"], extra["mode"] = run_id, mode
                extra[["run_at", "started_at"]] -= pd.Timedelta(days=days)
                extras.append(extra)
            frame = pd.concat([frame, *extras], ignore_index=True)
            frame = frame.sort_values("run_at", ascending=False, kind="stable")
        return frame

    monkeypatch.setattr(db, "query", more_runs)
    app = _strategy_app().run()
    assert app.selectbox(key=common.RUN_KEY).value == "run-trend"
    assert app.selectbox(key=common.RUN_KEY).options[0].startswith("started 20")
    assert [o for o in app.selectbox(key=common.RUN_KEY).options] == sorted(
        app.selectbox(key=common.RUN_KEY).options, reverse=True
    )
    assert len(app.selectbox(key=common.RUN_KEY).options) == 3
    # Several runs are a labelled control and say how many there are.
    assert ">3 to choose from</button>" in "".join(e.proto.body for e in app.get("html"))
    head = app.segmented_control(key=common.STRATEGY_HEAD_MODE_KEY)
    assert head.options == ["Live", "Sim", "Backtest"]
    head.set_value("live").run()
    assert app.session_state[common.RUN_KEY] == "run-trend-live"
    # A run alone is named, not offered.
    assert not [w for w in app.selectbox if w.key == common.RUN_KEY]
    bodies = "".join(e.proto.body for e in app.get("html"))
    assert '<span class="field-label">Run</span><span class="field-value">started 20' in bodies
    assert "to choose from" not in bodies


def test_identical_run_labels_still_expose_distinct_ids(monkeypatch) -> None:
    from librae.console import common, queries

    from tests.console.sample_data import query

    def same_time(sql, params=()):
        frame = query(sql, params)
        if sql == queries.RUNS:
            mask = frame["strategy_name"] == "Momentum Trend"
            for column in ("run_at", "started_at"):
                frame.loc[mask, column] = frame.loc[mask, column].iloc[0]
            frame.loc[mask, "mode"] = "sim"
            frame.loc[mask, ["strategy_version", "code_revision"]] = None
        return frame

    monkeypatch.setattr(db, "query", same_time)
    app = _strategy_app().run()
    labels = app.selectbox(key=common.RUN_KEY).options
    assert len(set(labels)) == 3
    assert sorted(label.split(" \u00b7 ")[-1] for label in labels) == [
        "run-trend",
        "run-trend-2",
        "run-trend-backtest",
    ]


def test_requesting_signal_analysis_sets_its_run_without_an_account(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        "from librae.console import common\n"
        "from librae.console.views import signal\n"
        "common.request_signal('run-signals')\n"
        "common.sidebar()\nsignal.render()",
    ).run()
    app.run()
    assert not app.exception
    assert app.session_state[common.SIGNAL_RUN_KEY] == "run-signals"
    assert common.ACCOUNT_KEY not in [widget.key for widget in app.segmented_control]


def test_title_line_carries_the_tag_and_one_status_chip_and_the_freshness_line_the_last_report(
    monkeypatch,
) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        "from librae.console import common\n"
        "common.title_line('run-carry', 'Funding Carry', 'live', 'H1')\n"
        "common.freshness_line('run-carry', 'live')"
    ).run()
    assert not app.exception
    # A halted run is one chip in the header, not a banner above the page.
    assert not app.error and not app.warning
    main = _html(app, 'class="strategy-head"')
    assert (
        ">H1<" in main and main.count("run-state") == 1 and 'class="run-state state-halted"' in main
    )
    assert "Halted" in main and "Trading halted until an operator resets it" in main
    # The halt's recorded reason, such as an expired contract, is in the chip's hover text.
    assert (
        "\u2022 Reason: Contract Bars Ended\n\u2022 Detail: TXFL6 (contract month 202612)" in main
    )
    assert "Run ID: run-carry" in main and 'class="mode-badge mode-' not in main
    # Chips and the title hover plainly; the header's facts carry the dotted underline.
    assert main.count("detail-hint help-plain") == 3 and "help-label" not in main
    assert "strategy-head-meta" not in main
    meta = _html(app, 'class="strategy-head-meta"')
    assert "Reported within the last 90 s" in meta and "Checked: " in meta
    assert "Updated " in meta and "Latest bar " in meta and "Signals checked on the " in meta
    assert "Resulting orders: see Positions and Runtime events" in meta
    assert meta.count("detail-hint help-label") == 3 and "help-plain" not in meta
    assert not app.metric


@pytest.mark.parametrize(
    ("run_id", "state", "label"),
    [
        ("run-trend", "running", "Running"),
        ("run-carry", "halted", "Halted"),
        ("run-breakout", "stalled", "Stalled"),
        ("run-atr-breakout", "stopped", "Stopped"),
        ("run-basis-spread", "bankrupt", "Bankrupt"),
        ("run-opening-range", "closed", "Market closed \u00b7 next open "),
    ],
)
def test_the_status_chip_names_the_state_of_the_run(run_id, state, label, monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        f"from librae.console import common\ncommon.title_line({run_id!r}, 'Strategy', 'sim', 'H1')"
    ).run()
    assert not app.exception and not app.error and not app.warning
    head = _html(app, 'class="strategy-head"')
    assert head.count("run-state") == 1
    chip = re.search(r'<span class="run-state state-(\w+)">.*?<button[^>]*>([^<]*)</button>', head)
    assert chip.group(1) == state
    assert chip.group(2).startswith(label)


def test_a_page_slow_to_draw_does_not_call_a_reporting_run_stalled(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    # The page reaches the state two minutes after the database read it.
    late = pd.Timestamp.now(tz="UTC") + pd.Timedelta(minutes=2)
    monkeypatch.setattr(common, "now", lambda: late)
    app = _strategy_app().run()
    assert not app.exception
    states = re.findall(r"state-(\w+)\"", "".join(e.proto.body for e in app.get("html")))
    assert "running" in states and "stalled" not in states
    updated = re.search(r"Updated (\d+) s ago", _html(app, "strategy-head-meta"))
    assert int(updated.group(1)) < 120
    directory = _directory(_overview_app()).set_index("run_id")
    assert directory.loc["run-trend", "status"] == "Running"
    # Every form of the state read carries the database's time.
    for sql in (
        queries.RUN_STATE,
        queries.ACCOUNT_OVERVIEW,
        queries.ACCOUNT_OVERVIEW_LATEST,
        queries.ACCOUNT_OVERVIEW_SIGNALS,
    ):
        assert "now() AS read_at" in sql


def test_a_closed_market_is_not_reported_as_stalled_until_it_reopens(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    friday_night = pd.Timestamp("2026-12-04 20:00", tz="UTC")

    def read(sql, params=()):
        frame = query(sql, params)
        if sql == queries.LATEST_MARKS:
            return frame.assign(ts=friday_night, calendar_id="XTAIFEX", session_mode="extended")
        if sql == queries.RUN_STATE:
            return frame.assign(
                last_heartbeat_at=pd.Timestamp("2026-12-05 06:00", tz="UTC"),
                read_at=pd.Timestamp("2026-12-05 06:00:30", tz="UTC"),
            )
        return frame

    monkeypatch.setattr(db, "query", read)
    script = (
        "from librae.console import common\n"
        "common.title_line('run-trend', 'Momentum Trend', 'sim', 'H1')"
    )
    # Saturday morning in Taipei: the weekend, not a stall.
    head = _html(AppTest.from_string(script).run(), 'class="strategy-head"')
    assert "state-closed" in head
    assert "Market closed \u00b7 next open Mon 12-07 00:45" in head  # the display zone is UTC

    # Monday, hours into the session with no new bar: now it is stalled.
    def reporting(sql, params=()):
        frame = read(sql, params)
        if sql == queries.RUN_STATE:
            frame["last_heartbeat_at"] = pd.Timestamp("2026-12-07 03:09:50", tz="UTC")
            frame["read_at"] = pd.Timestamp("2026-12-07 03:10", tz="UTC")
        return frame

    monkeypatch.setattr(db, "query", reporting)
    head = _html(AppTest.from_string(script).run(), 'class="strategy-head"')
    assert "state-stalled" in head and "Price data late: no new bar, market open" in head


@pytest.mark.parametrize(
    ("run_id", "state"), [("run-trend", "running"), ("run-opening-range", "closed")]
)
def test_an_unknown_halt_flag_is_part_of_the_chips_hint_not_a_second_label(
    run_id, state, monkeypatch
) -> None:
    from tests.console.sample_data import query

    def unknown_halt(sql, params=()):
        frame = query(sql, params)
        if sql == queries.RUN_STATE:
            frame["halted"] = None
        return frame

    monkeypatch.setattr(db, "query", unknown_halt)
    app = AppTest.from_string(
        f"from librae.console import common\ncommon.title_line({run_id!r}, 'Strategy', 'sim', 'H1')"
    ).run()
    head = _html(app, 'class="strategy-head"')
    assert f"state-{state}" in head and "Halt Unknown" not in head
    assert "Halt status: not recorded" in head.split("strategy-head-meta")[0]


def test_a_backtest_shows_no_status_and_never_reads_run_state(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    calls = []

    def record(sql, params=()):
        calls.append((sql, params))
        return query(sql, params)

    monkeypatch.setattr(db, "query", record)
    app = _strategy_app().run()
    app.segmented_control(key=common.STRATEGY_HEAD_MODE_KEY).set_value("backtest").run()
    assert not app.exception and not app.error
    assert app.session_state[common.RUN_KEY] == "run-trend-backtest"
    head = _html(app, 'class="strategy-head"')
    assert ">H1<" in head and "run-state" not in head and "Updated" not in head
    assert "Signals checked" not in head
    assert not [p for sql, p in calls if sql == queries.RUN_STATE and p == ("run-trend-backtest",)]

    # The title line alone, handed a backtest, does not query either.
    calls.clear()
    AppTest.from_string(
        "from librae.console import common\n"
        "common.title_line('run-backtest', 'Mean Reversion', 'backtest', 'H1')"
    ).run()
    assert queries.RUN_STATE not in [sql for sql, _ in calls]


def test_the_results_row_reads_one_accounts_first_equity_not_the_run_directory(
    monkeypatch,
) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    calls = []

    def record(sql, params=()):
        calls.append(sql)
        return query(sql, params)

    monkeypatch.setattr(db, "query", record)
    first = query(queries.FIRST_EQUITY, ("run-trend", "USD-main"))["equity"].iloc[0]
    assert common.first_equity("run-trend", "USD-main") == first
    assert calls == [queries.FIRST_EQUITY]


def test_a_deep_link_to_a_run_outside_the_recent_list_warns_and_shows_a_valid_run(
    monkeypatch,
) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from librae.console import common\n"
        "from librae.console.views import strategy\n"
        "st.session_state.setdefault(common.MODE_KEY, 'sim')\n"
        "common.request_run('run-gone')\n"
        "common.sidebar()\nstrategy.render()",
    ).run()
    assert not app.exception
    assert "no longer in the recent run list" in app.info[0].value
    runs = query(queries.RUNS).set_index("run_id")
    shown = app.session_state[common.RUN_KEY]
    assert shown in runs.index
    assert runs.loc[shown, "mode"] == app.session_state[common.MODE_KEY]
    assert runs.loc[shown, "strategy_name"] == app.session_state[common.STRATEGY_KEY]


def test_the_stylesheet_and_font_are_built_once() -> None:
    from librae.console import ui

    assert ui._stylesheet() is ui._stylesheet()
    assert ui._font_face() is ui._font_face()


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
    assert launcher.os.environ["STREAMLIT_THEME_BACKGROUND_COLOR"] == "#ffffff"


def test_cards_list_the_strategies_of_one_mode_with_each_ones_newest_run() -> None:
    from tests.console.sample_data import query

    runs = query(queries.RUNS)
    newest = pd.Timestamp.now(tz="UTC")
    runs.loc[runs["run_id"] == "run-trend-backtest", ["run_at", "started_at"]] = newest
    runs = runs.sort_values("run_at", ascending=False).reset_index(drop=True)
    overview = query(queries.ACCOUNT_OVERVIEW)

    live = queries.strategy_cards(runs, overview, _marks(), newest, "live")
    sim = queries.strategy_cards(runs, overview, _marks(), newest, "sim")
    backtest = queries.strategy_cards(runs, overview, _marks(), newest, "backtest")

    assert live["strategy_name"].tolist() == ["Funding Carry", "Volatility Breakout"]
    assert sim["strategy_name"].tolist()[:4] == [
        "Momentum Trend",
        "Opening Range",
        "Basis Spread",
        "Night Session",
    ]
    assert set(backtest["mode"]) == {"backtest"} and "Funding Carry" not in set(
        backtest["strategy_name"]
    )
    for cards in (live, sim, backtest):
        started = runs.set_index("run_id").loc[cards["run_id"], "started_at"]
        assert started.is_monotonic_decreasing
    card = sim.set_index("strategy_name").loc["Momentum Trend"]
    assert (card["run_id"], card["mode"], card["status"]) == ("run-trend", "sim", "running")
    assert (card["equity"], card["open_positions"], card["accounts"]) == (113200.0, 2, 1)
    first = overview.set_index("run_id").loc["run-trend", "first_equity"]
    assert card["return"] == pytest.approx(113200.0 / first - 1.0)
    # Momentum Trend's newer backtest is its backtest card, and the sim card is unmoved.
    assert (
        backtest.set_index("strategy_name").loc["Momentum Trend", "run_id"] == "run-trend-backtest"
    )
    signal_only = backtest.set_index("strategy_name").loc["Signal Lab"]
    assert pd.isna(signal_only["return"]) and signal_only["accounts"] == 0
    assert queries.mode_counts(runs) == {
        "live": 2,
        "sim": len(sim),
        "backtest": len(backtest),
    }
    assert queries.strategy_cards(runs.iloc[0:0], overview, _marks(), newest, "live").empty


def test_cards_survive_an_empty_overview_and_order_by_run_time_when_start_is_missing() -> None:
    from tests.console.sample_data import query

    runs = query(queries.RUNS)
    now = pd.Timestamp.now(tz="UTC")
    empty = query(queries.ACCOUNT_OVERVIEW).iloc[0:0]
    cards = queries.strategy_cards(runs, empty, _marks(), now, "sim")
    assert cards["strategy_name"].tolist()[0] == "Momentum Trend"
    assert cards["status"].isna().all() and cards["accounts"].eq(0).all()

    # A run with no start time sorts by its run time, not last.
    runs = runs.copy()
    runs.loc[runs["run_id"] == "run-basis-spread", ["started_at", "run_at"]] = [
        pd.NaT,
        now + pd.Timedelta(days=1),
    ]
    first = queries.strategy_cards(runs, query(queries.ACCOUNT_OVERVIEW), _marks(), now, "sim")
    assert first["strategy_name"].iloc[0] == "Basis Spread"


def test_a_card_with_no_equity_or_a_long_name_keeps_its_rows() -> None:
    from librae.console import ui

    name = 'A Strategy Name Of Sixty Characters, Escaped & Quoted "x" <b>ok</b>'[:60]
    card = pd.Series(
        {
            "strategy_name": name,
            "run_id": "r",
            "mode": "backtest",
            "status": float("nan"),
            "equity": float("nan"),
            "currency": float("nan"),
            "return": float("nan"),
            "open_positions": float("nan"),
            "accounts": 0,
            "runs": 1,
        }
    )
    html = ui.strategy_card(card, selected=True)
    assert "is-selected" in html and "run-state" not in html
    assert "title=" not in html and "<b>" not in html
    # The name takes the card's width and may run to two lines; a long one is also the
    # hover text of the button over the card.
    assert f'<div class="card-name">{ui.escape(name)}</div>' in html
    assert ui.card_help(card) == f"{name}  \n\u2022 Mode: Backtest"
    short = card.copy()
    short["strategy_name"] = "Short Name"
    assert ui.card_help(short) is None
    assert 'class="card-return none">\u2014<' in html and 'class="card-equity none">\u2014<' in html
    assert ">Total return<" in html and ">Equity<" in html and "No equity yet" not in html
    assert html.count("card-foot") == 1 and "Backtest" in html


@pytest.mark.parametrize(
    ("value", "text", "tone"),
    [
        (0.0123, "+1.23%", "up"),
        (-0.0123, "-1.23%", "down"),
        (0.0, "0.00%", ""),
        (-0.0, "0.00%", ""),
        (-0.00001, "0.00%", ""),
        (10.0, "+1000.00%", "up"),
    ],
)
def test_a_figure_that_reads_as_zero_has_no_sign_and_no_colour(value, text, tone) -> None:
    from librae.console import ui

    assert ui.signed(value, ".2%") == (text, tone)


def test_a_card_counts_the_strategys_runs_of_its_mode() -> None:
    from librae.console import ui

    from tests.console.sample_data import query

    runs = query(queries.RUNS)
    extra = runs[runs["run_id"] == "run-trend"].copy()
    extra["run_id"] = "run-trend-older"
    extra[["run_at", "started_at"]] -= pd.Timedelta(days=9)
    runs = pd.concat([runs, extra], ignore_index=True)
    overview, now = query(queries.ACCOUNT_OVERVIEW), pd.Timestamp.now(tz="UTC")

    sim = queries.strategy_cards(runs, overview, _marks(), now, "sim").set_index("strategy_name")
    backtest = queries.strategy_cards(runs, overview, _marks(), now, "backtest").set_index(
        "strategy_name"
    )
    # The sample has run-trend and run-trend-2; run-trend-older is the third.
    assert sim.loc["Momentum Trend", "runs"] == 3 and sim.loc["Opening Range", "runs"] == 1
    assert backtest.loc["Momentum Trend", "runs"] == 1  # a sim run is not a backtest run

    def footer(frame: pd.DataFrame, name: str, **override: int) -> str:
        """The footer's tag and note text, tags stripped: state or mode, then notes."""
        card = frame.loc[name].copy()
        card["strategy_name"] = name
        for key, value in override.items():
            card[key] = value
        html = ui.strategy_card(card, selected=False).split('<div class="card-foot">')[1]
        return re.sub(r"<[^>]+>", "|", html).strip("|").replace("||", "|").strip("|")

    # The notes wrap only between one and the next.
    assert footer(sim, "Momentum Trend") == "Running|2\u00a0positions · 3\u00a0runs"
    assert footer(sim, "Opening Range") == "Market closed|No\u00a0position"
    assert footer(sim, "Momentum Trend", accounts=2, runs=3) == (
        "Running|2\u00a0positions · 2\u00a0accounts · 3\u00a0runs"
    )
    assert footer(backtest, "Pairs Rotation") == "Backtest"
    assert footer(backtest, "Mean Reversion") == "Backtest|3\u00a0runs"


def test_a_strategy_with_live_and_sim_runs_has_a_card_under_each_mode() -> None:
    from tests.console.sample_data import query

    runs = query(queries.RUNS)
    older = runs[runs["run_id"] == "run-trend"].copy()
    older["run_id"], older["mode"] = "run-trend-live", "live"
    older[["run_at", "started_at"]] = older[["run_at", "started_at"]] - pd.Timedelta(days=20)
    runs = pd.concat([runs, older]).sort_values("run_at", ascending=False).reset_index(drop=True)
    overview, now = query(queries.ACCOUNT_OVERVIEW), pd.Timestamp.now(tz="UTC")

    live = queries.strategy_cards(runs, overview, _marks(), now, "live").set_index("strategy_name")
    sim = queries.strategy_cards(runs, overview, _marks(), now, "sim").set_index("strategy_name")

    assert live.loc["Momentum Trend", "run_id"] == "run-trend-live"
    assert sim.loc["Momentum Trend", "run_id"] == "run-trend"
    assert queries.mode_counts(runs)["live"] == 3


def test_strategy_cards_show_state_only_for_polling_runs_and_open_their_run(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        "from librae.console import common\n"
        "from librae.console.views import strategy\n"
        "common.sidebar()\nstrategy.render()",
    ).run()
    assert not app.exception
    assert _title(app) == "Funding Carry"

    def cards() -> dict[str, str]:
        bodies = [e.proto.body for e in app.get("html") if 'class="strategy-card' in e.proto.body]
        return {re.search(r'card-name">([^<]*)</div>', b).group(1): b for b in bodies}

    live = cards()
    assert list(live) == ["Funding Carry", "Volatility Breakout"]
    # The name takes the card's width; the state, a dot-and-word unit, sits in the footer,
    # below the figures.
    halted = live["Funding Carry"]
    # The button over the card owns the hover, so a name that may be cut is its help, not a title.
    assert 'card-name">Funding Carry</div>' in halted
    assert "title=" not in halted
    # A polling card's hover says what its return covers.
    assert (
        "since the deployment started"
        in next(b for b in app.button if b.label == "Funding Carry").help
    )
    # Two labelled rows, only the return coloured; the footer holds the state tag.
    figures = halted.split('<div class="card-figures">')[1].split('<div class="card-foot">')[0]
    assert figures.index("Total return") < figures.index('class="card-return up">+')
    assert figures.index("Equity") < figures.index("105,400 USD")
    assert figures.count('class="card-row"') == 2
    top = halted.split('<div class="card-figures">')[0]
    assert "card-name" in top and "run-state" not in top and "mode-badge" not in top
    # The footer reads state tag, then the notes; the list's filter names the mode.
    foot = halted.split('<div class="card-foot">')[1]
    assert foot.startswith(
        '<span class="run-state state-halted">Halted</span><span class="card-notes">'
    )
    assert "mode-badge" not in foot
    assert '"run-state state-stalled">Stalled<' in live["Volatility Breakout"]
    assert not re.search(r"run-state[^>]*></span>", halted)
    assert "is-selected" in live["Funding Carry"] and "Halted" in live["Funding Carry"]
    next(b for b in app.button if b.label == "Volatility Breakout").click().run()
    assert not app.exception
    assert _title(app) == "Volatility Breakout"
    assert app.session_state[common.RUN_KEY] == "run-breakout"

    app.segmented_control(key=common.STRATEGY_FILTER_KEY).set_value("sim").run()
    sim = cards()
    assert "Running" in sim["Momentum Trend"]
    # The deployment's return: run-trend-2 made 2,600 and run-trend 13,200 on 100,000.
    assert "+15.80%" in sim["Momentum Trend"]
    # A recorded shutdown is Stopped, not Stalled; a name that may be cut is the button's help.
    assert '"run-state state-stopped">Stopped<' in sim["btc_atr_breakout"]
    assert "Stalled" not in sim["btc_atr_breakout"]
    long_name = "funding_rate_arb_binance_btcusdt_perp"
    assert long_name in sim and f'card-name">{long_name}</div>' in sim[long_name]
    assert next(b for b in app.button if b.label == long_name).help.startswith(long_name)
    # A polling card's hover says what its return covers.
    trend = next(b for b in app.button if b.label == "Momentum Trend").help.split("  \n")
    assert trend[0] == "Momentum Trend" and trend[1].endswith("over 2 runs")
    assert trend[1].startswith("\u2022 Total return: since the deployment started ")
    assert trend[2:] == [
        "\u2022 Equity: starting capital + net P&L over the same runs, unrealized included",
    ]
    opening = next(b for b in app.button if b.label == "Opening Range").help
    assert opening.endswith(
        "over 1 run  \n"
        "\u2022 Equity: starting capital + net P&L over the same runs, unrealized included"
    )

    app.segmented_control(key=common.STRATEGY_FILTER_KEY).set_value("backtest").run()
    backtest = cards()
    assert backtest["Mean Reversion"].count("Backtest") == 1
    assert "Running" not in backtest["Mean Reversion"]
    assert "run-state" not in backtest["Mean Reversion"]
    assert "Momentum Trend" in backtest and "Funding Carry" not in backtest


@pytest.mark.parametrize("mode", ["sim", "live", "backtest"])
def test_results_strip_tops_performance_with_each_figure_once(mode, monkeypatch) -> None:
    from xml.etree.ElementTree import fromstring

    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app()
    app.session_state[common.MODE_KEY] = mode
    app.run()
    assert not app.exception
    bodies = [e.proto.body for e in app.get("html")]
    others = ("Avg MAE", "Open positions")
    strips = [b for b in bodies if 'class="kpis"' in b and not any(tile in b for tile in others)]
    assert not any("results-grid" in b for b in bodies)
    assert app.radio(key=common.SECTION_KEY).value == "Performance"
    assert all("kpi-group" not in strip and "kpi-group-title" not in strip for strip in strips)
    trees = [fromstring(strip) for strip in strips]
    labels = [
        kpi.find(".//span[@class='detail-hint help-icon']/span").text
        for tree in trees
        for kpi in tree.iter("div")
        if (kpi.get("class") or "").split()[:1] == ["kpi"]
    ]
    assert labels == [
        "Total return",
        "Net P&L (USD)",
        "Max drawdown",
        "Sharpe (ann.)",
        "Sortino (ann.)",
        "Trades",
        "Win rate",
        "Profit factor",
        "Trade Sharpe",
    ]
    # The account's five figures and the closed trades' four each fill a row of their own.
    sizes = [len(row) for tree in trees for row in tree.findall("./div[@class='kpi-row']")]
    assert sizes == [5, 4]
    icons = [icon for tree in trees for icon in tree.findall(".//button[@class='hint-icon']")]
    assert len(icons) == len(labels)
    for icon, label in zip(icons, labels, strict=True):
        assert icon.text == "ⓘ" and icon.get("aria-label").startswith(f"Help for {label}. ")
    tips = [tip for tree in trees for tip in tree.findall(".//span[@role='tooltip']")]
    assert len(tips) == len(labels) and all(tip.text for tip in tips)
    # What a backtest still held at its end is a row of its own; its equity is above the tiles.
    held = [b for b in bodies if 'class="kpis"' in b and "Open positions" in b]
    assert len(held) == (1 if mode == "backtest" else 0) and not app.metric
    if mode != "backtest":
        assert not any(">Current run<" in b for b in bodies)
        line = _finding(app, "Exposure")
        assert "initial margin" in line.more and line.tip
    assert len(labels) == len(set(labels))

    app.radio(key=common.SECTION_KEY).set_value("Positions").run()
    assert not any('class="kpis"' in e.proto.body for e in app.get("html"))


def test_run_level_things_sit_in_the_header_once_and_no_section_repeats_them(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    def one_account(sql, params=()):
        frame = query(sql, params)
        return frame.iloc[:1] if sql == queries.RUN_ACCOUNTS else frame

    for read in (query, one_account):
        monkeypatch.setattr(db, "query", read)
        app = _strategy_app().run()
        for section in (*SECTIONS, "Settings"):
            app.radio(key=common.SECTION_KEY).set_value(section).run()
            assert not app.exception
            # The refresh button and the account (a choice, or plain text for one) are the
            # run's, so each shows once whichever section is open.
            refresh = [b for b in app.button if b.key == "librae_strategy_refresh"]
            assert len(refresh) == 1 and refresh[0].label == "Refresh"
            assert f"every {common.REFRESH_SECONDS} s" in refresh[0].help
            assert "every 5 min" in refresh[0].help and "whole page now" in refresh[0].help
            bodies = " ".join(e.proto.body for e in app.get("html"))
            # One account is plain text; a choice of several is a dotted-underline label.
            label = r'field-label">(<span class="detail-hint help-label"><button [^>]*>)?Account</button>|field-label">Account</span>'
            assert len(re.findall(label, bodies)) == 1
            assert len([c for c in app.segmented_control if c.key == common.ACCOUNT_KEY]) == (
                0 if read is one_account else 1
            )
            body = " ".join(
                e.proto.body for e in app.get("html") if 'class="strategy-head' not in e.proto.body
            )
            assert "data-timestamp" not in body and "bar</button>" not in body
            assert "Newest equity point" not in body and "Checked " not in body
    # The one place a run's freshness lives is its header.
    meta = _html(app, 'class="strategy-head-meta"')
    assert "Updated " in meta and "Latest bar " in meta and "Signals checked on the " in meta
    assert "Newest price bar the run has stored\n\u2022 Time shown: the bar&#x27;s start" in meta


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
    assert "<strong>Entry:</strong> long when" in bodies[at]
    assert "\n<strong>Exit:</strong> close" in bodies[at]
    assert "&lt;b&gt;**not markup**&lt;/b&gt;" in bodies[at]
    assert any('class="kpis"' in b for b in bodies[at + 1 :])

    app.segmented_control(key=common.STRATEGY_HEAD_MODE_KEY).set_value("backtest").run()
    assert not any('class="description"' in e.proto.body for e in app.get("html"))


def test_a_description_bolds_only_a_short_label_before_a_colon() -> None:
    from librae.console import ui

    assert ui._description_line("Stop loss: 1% <b>") == "<strong>Stop loss:</strong> 1% &lt;b&gt;"
    assert (
        ui._description_line("<i>Exit</i>: now") == "<strong>&lt;i&gt;Exit&lt;/i&gt;:</strong> now"
    )
    assert ui._description_line("進場：突破") == "<strong>進場：</strong>突破"
    assert ui._description_line("Checked at 12:30 today") == "Checked at 12:30 today"
    assert ui._description_line("https://example.com/a") == "https://example.com/a"
    assert ui._description_line("A sentence that is far too long to be a label: x").startswith(
        "A sentence"
    )
    assert "<strong>" not in ui._description_line(
        "A sentence that is far too long to be a label: x"
    )


def test_closed_trades_list_newest_first_with_a_running_total(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app("Positions").run()
    assert not app.exception
    trades = app.dataframe[1].value
    assert list(trades.columns[:4]) == ["exit_at", "entry_at", "symbol", "side"]
    assert trades["exit_at"].is_monotonic_decreasing
    assert trades["cumulative_pnl"].iloc[0] == pytest.approx(trades["net_pnl"].sum())


def _labels(table) -> dict[str, dict]:
    """The label, help and format each column of a drawn table was configured with."""
    import json

    return json.loads(table.proto.columns)


def _reading(reshape):
    """The sample's rows through ``reshape``; a page of events comes from the reshaped events."""
    from tests.console.sample_data import event_page, query

    def read(sql, params=()):
        if sql in (queries.POSITION_EVENT_COUNT, queries.POSITION_EVENT_PAGE):
            events = read(queries.POSITION_EVENTS, (*params[:2], queries.HISTORY_ROWS))
            return event_page(queries.oldest_first(events), sql, params)
        return reshape(sql, query(sql, params))

    return read


def _positions_page(monkeypatch, reshape=lambda sql, frame: frame):
    monkeypatch.setattr(db, "query", _reading(reshape))
    app = _strategy_app("Positions").run()
    assert not app.exception
    return app


def test_open_positions_say_unrealized_and_leave_out_the_margin_mode(monkeypatch) -> None:
    table = _positions_page(monkeypatch).dataframe[0]

    assert "margin_mode" not in table.value.columns
    labels = _labels(table)
    assert labels["mtm_pnl"]["label"] == "Unrealized P&L"
    assert labels["mtm_return"]["label"] == "Unrealized return"
    for column in ("initial_margin", "leverage"):
        assert labels[column]["help"]
    assert not {"liquidation_price", "liquidation_buffer"} & set(table.value.columns)


def test_open_positions_hide_a_margin_column_that_no_position_fills(monkeypatch) -> None:
    margin = ["initial_margin", "leverage"]
    shown = _positions_page(monkeypatch).dataframe[0].value
    assert set(margin) <= set(shown.columns)

    def leverage_unset(sql, frame):
        return frame.assign(leverage=np.nan) if sql == queries.OPEN_POSITIONS else frame

    shown = _positions_page(monkeypatch, leverage_unset).dataframe[0].value
    assert "leverage" not in shown.columns
    assert "initial_margin" in shown.columns

    def unrecorded(sql, frame):
        if sql != queries.OPEN_POSITIONS:
            return frame
        return frame.assign(initial_margin=np.nan, leverage=np.nan)

    shown = _positions_page(monkeypatch, unrecorded).dataframe[0].value
    assert not set(margin) & set(shown.columns)
    assert {"entry_at", "mtm_pnl"} <= set(shown.columns)


def test_amounts_in_the_positions_tables_separate_thousands(monkeypatch) -> None:
    app = _positions_page(monkeypatch)
    amounts = (
        ("mtm_pnl", "initial_margin"),
        ("net_pnl", "cumulative_pnl", "costs"),
        ("realized_pnl", "cash_flow", "cost"),
    )
    for table, columns in zip(app.dataframe, amounts, strict=True):
        for column in columns:
            assert ",.2f" in _labels(table)[column]["type_config"]["format"], column


def test_prices_and_quantities_have_the_decimals_they_need(monkeypatch) -> None:
    held, _, events = _positions_page(monkeypatch).dataframe
    (price, quantity) = ("market_price", "remaining_quantity"), ("price", "fill_quantity")
    for table, columns in ((held, price), (events, quantity)):
        for column in columns:
            form = _labels(table)[column]["type_config"]["format"]
            assert re.fullmatch(r"%,\.\df", form), column

    def whole(sql, frame):
        if sql == queries.OPEN_POSITIONS:
            return frame.assign(remaining_quantity=[1.0, 0.0125], entry_price=[21_345.0, 100.0])
        return frame.assign(close=21_350.0) if sql == queries.LATEST_MARKS else frame

    table = _positions_page(monkeypatch, whole).dataframe[0]
    labels = _labels(table)
    assert labels["remaining_quantity"]["type_config"]["format"] == "%,.4f"
    assert labels["entry_price"]["type_config"]["format"] == "%,.0f"
    # What an amount gained or cost has a sign; a fill that only opens has gained nothing yet.
    assert labels["mtm_pnl"]["type_config"]["format"] == "%+,.2f"
    assert _labels(events)["cash_flow"]["type_config"]["format"] == "%+,.2f"
    opens = events.value["event_type"] == "open"
    assert events.value.loc[opens, "realized_pnl"].isna().all()
    assert events.value.loc[~opens, "realized_pnl"].notna().all()


def test_returns_in_the_positions_tables_have_two_decimals(monkeypatch) -> None:
    held, trades, events = _positions_page(monkeypatch).dataframe
    for table, column in ((held, "mtm_return"), (trades, "net_return"), (events, "net_return")):
        assert _labels(table)[column]["type_config"]["format"] == "%+.2f%%"
    assert _labels(held)["weight"]["type_config"]["format"] == "%.2f%%"
    # Both tables show an exit's return in percent points, before financing in the events.
    exits = events.value[events.value["event_type"] == "close"]
    assert trades.value["net_return"].abs().max() > 0.05
    assert trades.value["net_return"].tolist() == pytest.approx(
        exits["net_return"].tolist()[: len(trades.value)], abs=0.05
    )
    price = held.value.iloc[0]
    move = (price["market_price"] / price["entry_price"] - 1) * 100
    assert abs(price["mtm_return"]) == pytest.approx(abs(move))


def test_position_events_show_returns_as_percent(monkeypatch) -> None:
    table = _positions_page(monkeypatch).dataframe[2]
    events = table.value
    labels = _labels(table)

    assert not {"margin_mode", "margin_roi"} & set(events.columns)
    assert labels["net_return"]["label"] == "Return"
    # The engine writes it in percent, and the table shows it so.
    closes = events[events["event_type"] == "close"]
    assert (closes["net_return"].abs() < 5).all() and closes["net_return"].gt(0.05).any()
    assert labels["cash_flow"]["help"]


@pytest.mark.parametrize("section", ["Performance", "Positions"])
def test_events_closed_trades_refuse_show_the_reason_and_leave_the_page_readable(
    section, monkeypatch
) -> None:
    from tests.console.sample_data import query

    def without_entry_times(sql, params=()):
        frame = query(sql, params)
        refused = sql in (queries.POSITION_EVENTS, queries.TRADE_EVENTS)
        return frame.assign(entry_at=pd.NaT) if refused else frame

    monkeypatch.setattr(db, "query", without_entry_times)
    app = _strategy_app(section).run()

    assert not app.exception
    # Performance builds trades twice: for its results, and for MAE / MFE.
    assert len(app.error) == (2 if section == "Performance" else 1)
    for error in app.error:
        assert queries.TRADES_UNREADABLE in error.value and "entry_at" in error.value
    if section == "Performance":
        assert any("closed trades cannot be built" in info.value for info in app.info)
        # The equity and exposure charts still draw beside the refused trades.
        assert len(app.get("component_instance")) >= 2
        assert "open position" in _finding(app, "Exposure").text
    else:
        assert "event_type" in app.dataframe[-1].value.columns


def test_position_events_page_through_every_fill_newest_first(monkeypatch) -> None:
    """The table pages through the database: a run's oldest fill is reachable, however many."""
    from librae.console import common

    from tests.console.sample_data import (
        LONG_END,
        LONG_RUN,
        LONG_SYMBOL,
        _long_events,
        preview_query,
    )

    reads = []

    def read(sql, params=()):
        reads.append((sql, params))
        return preview_query(sql, params)

    monkeypatch.setattr(db, "query", read)
    app = _strategy_app("Positions")
    app.session_state[common.STRATEGY_KEY] = "Night Long"
    app.session_state[common.MODE_KEY] = "backtest"
    app.run()
    assert not app.exception
    fills = _long_events(LONG_END).iloc[::-1].reset_index(drop=True)
    assert len(fills) > queries.HISTORY_ROWS / 10
    notes = " ".join(e.proto.body for e in app.get("html") if "field-note" in e.proto.body)
    assert f"1–100 of {len(fills):,}<" in notes
    assert _finding(app, "Position events").more == "newest first"
    table = app.dataframe[-1].value
    assert list(table["ts"]) == list(fills["ts"].iloc[:100])
    pages = [(sql, p) for sql, p in reads if sql == queries.POSITION_EVENT_PAGE]
    assert pages[-1][1] == (LONG_RUN, "TWD-night", LONG_SYMBOL, 100, 0)

    key = f"librae_positions_event_page_{LONG_RUN}_TWD-night"
    last = -(-len(fills) // 100)
    app.number_input(key=key).set_value(last).run()
    assert list(app.dataframe[-1].value["ts"]) == list(fills["ts"].iloc[(last - 1) * 100 :])
    # A larger page keeps the reader on a page that exists.
    app.segmented_control(key="librae_positions_event_rows").set_value(500).run()
    assert not app.exception
    assert app.number_input(key=key).value == -(-len(fills) // 500)
    assert len(app.dataframe[-1].value) == len(fills) - (-(-len(fills) // 500) - 1) * 500


def test_bars_held_is_blank_on_fills_that_open_or_add(monkeypatch) -> None:
    def held_everywhere(sql, frame):
        return frame.assign(periods_held=3) if sql == queries.POSITION_EVENTS else frame

    table = _positions_page(monkeypatch, held_everywhere).dataframe[2]
    events = table.value

    assert _labels(table)["periods_held"]["label"] == "Bars held"
    opening = events["event_type"] == "open"
    assert opening.any() and events.loc[opening, "periods_held"].isna().all()
    assert events.loc[~opening, "periods_held"].eq(3).all()


def test_bars_held_is_blank_on_add_rows_and_a_missing_one_stays_blank() -> None:
    from librae.console.views import positions

    events = pd.DataFrame(
        {
            "ts": pd.date_range("2026-03-01", periods=5, freq="h"),
            "event_type": ["open", "add", "reduce", "close", "close"],
            "periods_held": [0, 2, 4, 6, None],
            "net_return": [None, None, 1.5, -2.0, 0.0],
            "commission": 1.0,
            "slippage": 0.0,
            "tax": 0.0,
        }
    )
    events = events.reindex(columns=[*positions._EVENT_COLUMNS, "commission", "slippage", "tax"])
    table = positions._events_table(events)

    assert table.sort_values("ts")["periods_held"].isna().tolist() == [
        True,
        True,
        False,
        False,
        True,
    ]
    assert table["net_return"].dropna().sort_values().tolist() == [-2.0, 0.0, 1.5]
    assert "group_id" not in table.columns


def test_the_event_group_column_shows_only_when_a_fill_has_a_group(monkeypatch) -> None:
    table = _positions_page(monkeypatch).dataframe[2]
    assert "group_id" not in table.value.columns

    def grouped(sql, frame):
        return frame.assign(group_id="hedge") if sql == queries.POSITION_EVENTS else frame

    table = _positions_page(monkeypatch, grouped).dataframe[2]
    assert "group_id" in table.value.columns
    assert "together" in _labels(table)["group_id"]["help"]


def test_the_run_directory_puts_status_before_the_results(monkeypatch) -> None:
    from librae.console.views import runs

    from tests.console.sample_data import FINAL_EQUITY, query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string("from librae.console.views import runs\nruns.render()").run()
    assert not app.exception
    table = _directory(app)
    assert table.columns.tolist() == [
        "strategy_name",
        "mode",
        "status",
        "return_pct",
        "max_drawdown_pct",
        "since",
        "equity_text",
        "positions",
        "freshness",
        "last_heartbeat_at",
        "version",
        "run_id",
    ]
    labels = _labels(app.dataframe[0])
    assert [labels[c]["label"] for c in runs._COLUMNS] == [
        "Strategy",
        "Mode",
        "Status",
        "Return",
        "Max drawdown",
        "Since",
        "Equity",
        "Positions",
        "Data",
        "Updated",
        "Version",
    ]
    rows = table.set_index("run_id")
    # Return and Max drawdown read as on the Strategy page: a backtest's from its curve and
    # stored summary, a sim run's over its deployment, where run-trend-2 made 2,600 and
    # run-trend 13,200 on 100,000.
    overview = query(queries.ACCOUNT_OVERVIEW).set_index("run_id")
    backtest = overview.loc["run-backtest"]
    assert rows.loc["run-backtest", "return_pct"] == pytest.approx(
        (backtest["equity"] / backtest["first_equity"] - 1) * 100
    )
    drawdown = (
        query(queries.RECENT_DRAWDOWNS).set_index("run_id").loc["run-backtest", "max_drawdown"]
    )
    assert rows.loc["run-backtest", "max_drawdown_pct"] == pytest.approx(drawdown * 100)
    assert rows.loc["run-trend", "return_pct"] == pytest.approx(15.8)
    assert rows.loc["run-trend", "max_drawdown_pct"] == pytest.approx(0.0)
    assert rows.loc["run-trend", "equity_text"] == "115,800 USD"
    assert rows.loc["run-backtest", "equity_text"] == f"{FINAL_EQUITY['run-backtest']:,.0f} USD"
    assert rows.loc["run-trend", "positions"] == 2
    assert rows.loc["run-backtest", "positions"] == 0
    assert pd.isna(rows.loc["run-signals", "positions"])
    assert pd.isna(rows.loc["run-signals", "equity_text"])
    assert labels["return_pct"]["type_config"]["format"] == "%+.2f%%"
    assert "every equity point" in labels["max_drawdown_pct"]["help"]
    assert "Run ID" in labels["strategy_name"]["help"]


def test_each_directory_view_keeps_a_rows_results_to_one_scope(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    names = ["return_pct", "max_drawdown_pct", "equity_text"]
    latest, every = _overview_app(), _overview_app("All")
    assert not latest.exception and not every.exception
    whole, own = (_directory(app).set_index("run_id") for app in (latest, every))
    started = query(queries.RUNS).set_index("run_id")["started_at"]

    # Latest: the deployment that run-trend-2 (+2,600) started and run-trend (+13,200) is in.
    assert whole.loc["run-trend", names].tolist() == pytest.approx([15.8, 0.0, "115,800 USD"])
    assert whole.loc["run-trend", "since"] == started["run-trend-2"]
    # All: each run from its own first equity, 113,200 and 102,600 last.
    overview = query(queries.ACCOUNT_OVERVIEW).set_index("run_id")
    for run_id, equity in (("run-trend", "113,200 USD"), ("run-trend-2", "102,600 USD")):
        row = overview.loc[run_id]
        assert own.loc[run_id, "equity_text"] == equity
        assert own.loc[run_id, "since"] == started[run_id]
        assert own.loc[run_id, "return_pct"] == pytest.approx(
            (row["equity"] / row["first_equity"] - 1) * 100
        )
        assert own.loc[run_id, "max_drawdown_pct"] == pytest.approx(0.0)
    # A backtest is one run, so both views show the same.
    columns = [*names, "since"]
    assert whole.loc["run-backtest", columns].tolist() == own.loc["run-backtest", columns].tolist()

    helps = [_labels(app.dataframe[0]) for app in (latest, every)]
    for name in names:
        assert "deployment" in helps[0][name]["help"].split("Backtest")[0]
        assert helps[1][name]["help"].startswith("This run's own")
    assert "deployment's first run" in helps[0]["since"]["help"]
    assert helps[1]["since"]["help"].startswith("When this run started")
    # One run's Equity can differ between the views, so their columns are not named alike.
    named = [[shown[name]["label"] for name in (*names, "since")] for shown in helps]
    assert named[0] == ["Return", "Max drawdown", "Equity", "Since"]
    assert named[1] == ["Run return", "Run drawdown", "Run equity", "Run start"]


def test_runtime_events_list_the_event_types_the_engine_writes(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app("Runtime events").run()
    assert not app.exception
    help_ = _labels(app.dataframe[0])["event_type"]["help"]
    for kind in ("state_recovered", "decision_skipped", "halted", "halt_reset", "group_failed"):
        assert kind in help_


def test_titles_tiles_and_columns_are_named_in_sentence_case(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    apps = [_overview_app(), _overview_app("All"), _positions_page(monkeypatch)]
    apps += [_strategy_app(name).run() for name in ("Performance", "Runtime events", "Settings")]
    apps += [
        _signal_page(monkeypatch, "run-signal-direction", name)
        for name in ("Signals", "Effectiveness")
    ]
    names = set()
    for app in apps:
        assert not app.exception
        names |= {line.title for line in _findings(app) if line.title}
        names |= {tile.label for tile in app.metric}
        names |= {each.get("label", "") for t in app.dataframe for each in _labels(t).values()}
        html = " ".join(e.proto.body for e in app.get("html"))
        names |= set(re.findall(r'<span class="detail-hint help-icon"><span>([^<]+)<', html))
        names |= set(re.findall(r'<span class="kv-key">(?:<[^>]+>)*([^<]+)<', html))
    assert {"Run directory", "Max drawdown", "Entry price", "Needs attention"} <= names
    assert [
        name for name in names if re.search(r" [A-Z][a-z]", name.replace("Trade Sharpe", ""))
    ] == []


def _tables(monkeypatch) -> list:
    """Every table of the Overview page and of the Strategy page's Positions and Runtime events."""
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    apps = [_overview_app(), _strategy_app("Runtime events").run()]
    assert not any(app.exception for app in apps)
    return [t for app in (*apps, _positions_page(monkeypatch)) for t in app.dataframe]


def test_tables_draw_their_times_whole(monkeypatch) -> None:
    """A table sizes a column by proportional digits and draws tabular ones, which are wider."""
    widths = {
        (column["label"], column["type_config"]["format"]): column.get("width")
        for table in _tables(monkeypatch)
        for column in _labels(table).values()
        if column.get("type_config", {}).get("type") == "datetime"
    }

    assert set(widths) >= {
        (label, tz.TABLE_FORMAT) for label in ("Updated", "Entered", "Exit", "Entry", "Time")
    }
    for (_, fmt), width in widths.items():
        assert width == (tz.TABLE_WIDTH if fmt == tz.TABLE_FORMAT else tz.DATE_WIDTH)


def test_tables_leave_a_missing_value_blank_as_their_help_says(monkeypatch) -> None:
    tables = _tables(monkeypatch)

    assert len(tables) == 5
    assert [table.proto.placeholder for table in tables] == [""] * 5
    assert all(table.proto.HasField("placeholder") for table in tables)


def _price_chart(monkeypatch, reshape=lambda sql, frame: frame):
    """Run the Positions page; the bar ranges asked for and the chart specs drawn."""
    from librae.console import charts

    ranges, specs = [], []
    through = _reading(reshape)

    def read(sql, params=()):
        if sql == queries.RUN_BARS_BETWEEN:
            ranges.append(params[2:4])
        return through(sql, params)

    monkeypatch.setattr(db, "query", read)
    monkeypatch.setattr(charts, "show", lambda spec, key: specs.append(spec))
    return _strategy_app("Positions"), ranges, specs


def test_the_price_chart_opens_on_the_latest_window_and_loads_only_that_range(monkeypatch) -> None:
    app, ranges, specs = _price_chart(monkeypatch)
    app.run()

    assert not app.exception
    (start, end) = ranges[-1]
    # The range runs to the end of the newest bar's hour, the last instant BETWEEN includes.
    assert end - start == pd.Timedelta(hours=queries.DEFAULT_WINDOW_BARS + 1) - _INSTANT
    spec = specs[-1]
    assert not spec["fit_all"]
    bar_times = {row[0] for row in spec["series"][0]["data"]}
    assert len(bar_times) == queries.DEFAULT_WINDOW_BARS + 1
    # Every fill drawn sits on a loaded bar; the older trades fall outside the window.
    assert spec["markers"] and {m["time"] for m in spec["markers"]} <= bar_times
    trades = app.dataframe[1].value
    assert len(spec["markers"]) < 2 * len(trades)


def _select_trade(app, row: int | None, symbol: str = "BTCUSDT") -> None:
    """Select a row of the closed-trades table now on the page, as a click would."""
    # The key ends with the number of trades shown.
    key = f"librae_positions_trades_run-trend_USD-main_{symbol}_{len(app.dataframe[1].value)}"
    app.session_state[key] = {"selection": {"rows": [] if row is None else [row], "columns": []}}
    app.run()


def test_selecting_a_closed_trade_shows_the_bars_around_it(monkeypatch) -> None:
    from librae.console import tz

    app, ranges, specs = _price_chart(monkeypatch)
    app.run()
    assert not [s for s in app.selectbox if s.label == "Trade"]
    assert not specs[-1]["fit_all"]

    # Newest first, so the last row is the oldest trade, before the latest window.
    _select_trade(app, len(app.dataframe[1].value) - 1)

    assert not app.exception
    start, end = ranges[-1]
    spec = specs[-1]
    assert spec["fit_all"]
    assert [m["label"] for m in spec["markers"]] == ["Buy to open", "Sell to close"]
    entry, exit_ = (
        pd.Timestamp(m["at"], unit="s").tz_localize(tz.NAME).tz_convert("UTC")
        for m in spec["markers"]
    )
    pad = pd.Timedelta(hours=queries.TRADE_PAD_BARS)
    assert (start, end) == (entry - pad, exit_ + pad + pd.Timedelta(hours=1) - _INSTANT)
    assert len(spec["series"][0]["data"]) == (end - start) // pd.Timedelta(hours=1) + 1

    _select_trade(app, None)
    assert not specs[-1]["fit_all"]


def _only_bitcoin_has_bars(sql, frame):
    """The sample run's marks and fills name ETHUSDT too; here only BTCUSDT does."""
    if sql in (queries.LATEST_MARKS, queries.POSITION_EVENTS):
        return frame[frame["symbol"] == "BTCUSDT"]
    return frame


def test_a_single_symbol_run_has_no_symbol_selector_and_no_events_filter(monkeypatch) -> None:
    app, _, _ = _price_chart(monkeypatch, _only_bitcoin_has_bars)
    app.run()

    assert not app.exception
    assert not [s for s in app.selectbox if s.label == "Symbol"]
    assert not [m for m in app.multiselect if m.label == "Symbols"]
    # The one symbol is still named, as plain text.
    assert '<span class="field-label">Symbol</span><span class="field-value">BTCUSDT</span>' in (
        "".join(e.proto.body for e in app.get("html"))
    )


def test_a_new_closed_trade_clears_the_selection_instead_of_moving_it(monkeypatch) -> None:
    arrived = []

    def reshape(sql, frame):
        if sql != queries.POSITION_EVENTS or not arrived:
            return frame
        # The newest trade again, an hour later: a trade closed since the last refresh.
        later = frame.iloc[:2].assign(ts=lambda f: f["ts"] + pd.Timedelta(hours=1))
        later["entry_at"] = later["entry_at"] + pd.Timedelta(hours=1)
        return pd.concat([later, frame], ignore_index=True)

    app, ranges, specs = _price_chart(monkeypatch, reshape)
    app.run()
    shown = len(app.dataframe[1].value)
    _select_trade(app, shown - 1)
    assert specs[-1]["fit_all"]

    arrived.append(True)
    app.run()

    assert not app.exception
    assert len(app.dataframe[1].value) == shown + 1
    assert not specs[-1]["fit_all"]
    (start, end) = ranges[-1]
    # The range runs to the end of the newest bar's hour, the last instant BETWEEN includes.
    assert end - start == pd.Timedelta(hours=queries.DEFAULT_WINDOW_BARS + 1) - _INSTANT


def _two_symbols(monkeypatch):
    """The Positions page of a run that also traded ETHUSDT, which has no stored bars."""

    def reshape(sql, frame):
        frame = _only_bitcoin_has_bars(sql, frame)
        if sql != queries.POSITION_EVENTS:
            return frame
        return pd.concat([frame, frame.iloc[:6].assign(symbol="ETHUSDT")], ignore_index=True)

    return _price_chart(monkeypatch, reshape)


def test_the_symbol_selector_filters_the_chart_and_both_tables(monkeypatch) -> None:
    app, ranges, specs = _two_symbols(monkeypatch)
    app.run()

    assert not app.exception
    (symbol,) = [s for s in app.selectbox if s.label == "Symbol"]
    assert symbol.options == ["BTCUSDT", "ETHUSDT"]
    assert not [m for m in app.multiselect if m.label == "Symbols"]
    trades, events = app.dataframe[1].value, app.dataframe[2].value
    assert set(trades["symbol"]) == set(events["symbol"]) == {"BTCUSDT"}
    assert specs and ranges

    # ETHUSDT has fills but no stored bars: the chart says so, the tables still filter.
    n_specs = len(specs)
    symbol.set_value("ETHUSDT").run()
    assert not app.exception
    assert len(specs) == n_specs
    assert any("ETHUSDT has no stored bars" in i.value for i in app.info)
    assert not [i for i in app.info if "No fills recorded" in i.value]
    trades, events = app.dataframe[1].value, app.dataframe[2].value
    assert set(trades["symbol"]) == set(events["symbol"]) == {"ETHUSDT"}
    assert len(trades) == 3 and len(events) == 6
    assert trades["cumulative_pnl"].iloc[0] == pytest.approx(trades["net_pnl"].sum())

    # A selected trade does not survive switching the symbol away and back.
    symbol.set_value("BTCUSDT").run()
    _select_trade(app, 0)
    assert specs[-1]["fit_all"]
    app.selectbox(key=symbol.key).set_value("ETHUSDT").run()
    app.selectbox(key=symbol.key).set_value("BTCUSDT").run()
    assert not specs[-1]["fit_all"]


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
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()

    def card(name: str) -> str:
        bodies = [e.proto.body for e in app.get("html") if 'class="strategy-card' in e.proto.body]
        found = next(c for c in bodies if f'card-name">{name}</div>' in c)
        return found.replace("\u00a0", " ")

    assert "No position" in card("Opening Range") and "2 positions" in card("Momentum Trend")
    assert "1 position<" in card("Basis Spread")
    assert "· 2 runs" in card("Momentum Trend") and "runs" not in card("Opening Range")
    app.segmented_control(key=common.STRATEGY_FILTER_KEY).set_value("backtest").run()
    assert "Flat" not in card("Mean Reversion") and " position" not in card("Mean Reversion")


def test_card_notes_wrap() -> None:
    from librae.console import ui

    css = (Path(ui.__file__).parent / "style.css").read_text()
    notes = re.search(r"(?m)^\.card-notes \{([^}]*)\}", css).group(1)
    assert "white-space: normal" in notes and "ellipsis" not in notes


def test_the_row_of_cards_scrolls_to_the_chosen_one_and_only_for_another_choice(
    monkeypatch,
) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)

    def scroll(app: AppTest) -> str:
        assert not app.exception
        (script,) = [e.proto for e in app.get("html") if "scrollBy" in e.proto.body]
        assert script.unsafe_allow_javascript
        return script.body

    def place(app: AppTest, mode: str, name: str) -> str:
        labels = [
            b.label for b in app.button if (b.key or "").startswith(f"librae_cardpick_{mode}")
        ]
        return f'librae_cardbox_{mode}_{labels.index(name)}"]'

    app = _strategy_app().run()
    first = scroll(app)
    assert place(app, "sim", "Momentum Trend") in first
    # The browser runs a script again only where its text differs, so a refresh moves nothing.
    assert scroll(app.run()) == first
    app.button(key="librae_cardpick_sim_1").click().run()
    chosen = app.session_state[common.STRATEGY_KEY]
    assert chosen != "Momentum Trend" and place(app, "sim", chosen) in scroll(app) != first


def test_each_mode_shows_one_card_per_strategy_that_has_a_run_of_it(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    assert not app.exception
    runs, overview = query(queries.RUNS), query(queries.ACCOUNT_OVERVIEW)
    for mode in ("sim", "live", "backtest"):
        app.segmented_control(key=common.STRATEGY_FILTER_KEY).set_value(mode).run()
        assert not app.exception
        picked = [
            b.label for b in app.button if b.key and b.key.startswith(f"librae_cardpick_{mode}_")
        ]
        expected = queries.strategy_cards(
            runs, overview, _marks(), pd.Timestamp.now(tz="UTC"), mode
        )
        assert picked == expected["strategy_name"].tolist()
        assert 'class="card-group-label"' not in " ".join(e.proto.body for e in app.get("html"))
        assert not [s for s in app.selectbox if s.label == "Other Backtests"]


def test_bar_sessions_name_the_data_not_the_trading_hours(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    app.radio(key=common.SECTION_KEY).set_value("Settings").run()
    assert _settings(app)["Run"]["Bar sessions"] == "All sessions"
    settings = _html(app, 'class="settings"')
    assert "when the strategy trades" in settings


def _record_chart_keys(monkeypatch) -> list[str]:
    from librae.console import charts

    keys: list[str] = []
    monkeypatch.setattr(charts, "show", lambda spec, key: keys.append(key))
    return keys


def test_trades_sharing_an_entry_time_each_get_their_own_chart(monkeypatch) -> None:
    def reshape(sql, frame):
        if sql != queries.POSITION_EVENTS:
            return frame
        # A reduce three bars before the newest close of the same position.
        reduce = frame.iloc[[0]].assign(
            event_type="reduce", ts=frame["ts"].iloc[0] - pd.Timedelta(hours=3)
        )
        return pd.concat([reduce, frame], ignore_index=True)

    app, _, _ = _price_chart(monkeypatch, reshape)
    keys = _record_chart_keys(monkeypatch)
    app.run()
    trades = app.dataframe[1].value
    assert trades["entry_at"].iloc[0] == trades["entry_at"].iloc[1]
    assert trades["exit_at"].iloc[0] != trades["exit_at"].iloc[1]

    _select_trade(app, 0)
    first = keys[-1]
    _select_trade(app, 1)

    assert not app.exception
    assert keys[-1] != first


def test_a_hedge_trade_is_listed_and_charted_under_each_of_its_symbols(monkeypatch) -> None:
    def reshape(sql, frame):
        frame = _only_bitcoin_has_bars(sql, frame)
        if sql != queries.POSITION_EVENTS:
            return frame
        # The newest round trip, as the two legs of one hedge.
        legs = frame.iloc[:2].assign(group_id="hedge")
        other = legs.assign(symbol="ETHUSDT")
        return pd.concat([legs, other, frame.iloc[2:]], ignore_index=True)

    app, ranges, specs = _price_chart(monkeypatch, reshape)
    app.run()
    assert not app.exception
    trades = app.dataframe[1].value
    assert trades["symbol"].iloc[0] == "BTCUSDT / ETHUSDT"
    assert (trades["symbol"].iloc[1:] == "BTCUSDT").all()

    _select_trade(app, 0)
    start, end = ranges[-1]
    pad = pd.Timedelta(hours=queries.TRADE_PAD_BARS)
    assert specs[-1]["fit_all"]
    assert (start, end) == (
        trades["entry_at"].iloc[0] - pad,
        trades["exit_at"].iloc[0] + pad + pd.Timedelta(hours=1) - _INSTANT,
    )

    (symbol,) = [s for s in app.selectbox if s.label == "Symbol"]
    symbol.set_value("ETHUSDT").run()
    assert not app.exception
    assert list(app.dataframe[1].value["symbol"]) == ["BTCUSDT / ETHUSDT"]
    assert len(app.dataframe[2].value) == 2


def test_a_fill_is_marked_on_the_last_bar_and_not_beyond_it(monkeypatch) -> None:
    from librae.console import charts

    from tests.console.sample_data import query

    # Cross an hourly boundary between preparing the fills and rendering the chart.
    now = pd.Timestamp("2026-12-20 14:59:59", tz="UTC")
    monkeypatch.setattr(pd.Timestamp, "now", lambda tz=None: now.tz_convert(tz))
    marks = query(queries.LATEST_MARKS, ("run-trend",))
    last = marks["ts"].max()
    now += pd.Timedelta(seconds=1)

    def reshape(sql, frame):
        if sql == queries.LATEST_MARKS:
            return marks  # Keep the chart window anchored to the fills' snapshot.
        if sql != queries.POSITION_EVENTS:
            return frame
        # The newest round trip again: opened on the newest bar, closed on the bar after it.
        step = pd.Timedelta(hours=1)
        extra = frame.iloc[:2].assign(entry_at=last)
        extra["ts"] = [last + step, last]
        return pd.concat([extra, frame], ignore_index=True)

    app, _, specs = _price_chart(monkeypatch, reshape)
    app.run()

    assert not app.exception
    times = [m["at"] for m in specs[-1]["markers"]]
    on_last, after = (
        int(charts._seconds(pd.Series([t])).iloc[0]) for t in (last, last + pd.Timedelta(hours=1))
    )
    assert specs[-1]["series"][0]["data"][-1][0] == on_last
    assert times.count(on_last) == 1 and after not in times


def test_the_run_selector_names_a_run_by_its_start_not_its_last_restart(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    def restarted(sql, params=()):
        frame = query(sql, params)
        if sql == queries.RUNS:
            frame.loc[frame["run_id"] == "run-trend", "run_at"] = pd.Timestamp(
                "2026-12-05 09:30", tz="UTC"
            )
            frame.loc[frame["run_id"] == "run-trend", "started_at"] = pd.Timestamp(
                "2026-12-01 08:15", tz="UTC"
            )
        return frame

    monkeypatch.setattr(db, "query", restarted)
    app = _strategy_app().run()

    run = app.selectbox(key=common.RUN_KEY)
    assert any(label.startswith("started 2026-12-01 08:15") for label in run.options)
    assert not [label for label in run.options if "12-05 09:30" in label]
    assert run.value == "run-trend"


def test_a_single_account_is_plain_text_and_several_keep_their_selector(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    def one_account(sql, params=()):
        frame = query(sql, params)
        return frame.iloc[:1] if sql == queries.RUN_ACCOUNTS else frame

    monkeypatch.setattr(db, "query", one_account)
    app = _strategy_app().run()
    assert not app.exception
    assert not [c for c in app.segmented_control if c.key == common.ACCOUNT_KEY]
    assert (
        '<span class="field-label">Account</span><span class="field-value">USD-main · USD</span>'
        in "".join(e.proto.body for e in app.get("html"))
    )
    assert "this run's own equity, 113,200 USD" in _finding(app, "Exposure").tip

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    assert len([c for c in app.segmented_control if c.key == common.ACCOUNT_KEY]) == 1


def test_the_open_position_is_a_line_and_the_view_opens_from_its_entry(monkeypatch) -> None:
    from librae.console import charts

    app, _, specs = _price_chart(monkeypatch)
    app.run()
    assert not app.exception
    # BTCUSDT's long was entered 12 bars back.
    btc = specs[-1]
    assert btc["position"]["label"].startswith("Long 0.4 @ 62,000 · P&L ")
    assert btc["focus_from"] == btc["series"][0]["data"][-12][0]

    (symbol,) = [s for s in app.selectbox if s.label == "Symbol"]
    symbol.set_value("ETHUSDT").run()
    assert not app.exception
    # ETHUSDT's short was entered 840 bars back, outside the 120 the chart opens on.
    eth = specs[-1]
    assert eth["position"]["label"].startswith("Short 4 @ 2,646.15 · P&L -")
    data = eth["series"][0]["data"]
    assert data[-1 - 840][0] == eth["focus_from"]
    assert len(data) - 840 - 1 < len(data) - charts.RECENT_POINTS
    assert any(m["text"] == "Short 4" for m in eth["markers"])

    # A chosen closed trade is charted on its own: no position line.
    symbol.set_value("BTCUSDT").run()
    _select_trade(app, 0)
    assert specs[-1]["position"] is None and specs[-1]["focus_from"] is None


def test_the_window_loads_back_to_an_older_entry(monkeypatch) -> None:
    def old_entry(sql, frame):
        if sql == queries.OPEN_POSITIONS:
            frame["entry_at"] = frame["entry_at"].min() - pd.Timedelta(hours=1200)
        return frame

    app, ranges, _ = _price_chart(monkeypatch, old_entry)
    app.run()

    assert not app.exception
    start, end = ranges[-1]
    assert end - start > pd.Timedelta(hours=queries.DEFAULT_WINDOW_BARS + 1000)


def test_a_bankrupt_account_says_so_on_the_performance_page(monkeypatch) -> None:
    from tests.console.sample_data import BANKRUPT_RUN, query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    assert not any('class="state-note"' in e.proto.body for e in app.get("html"))

    app = AppTest.from_string(
        "from librae.console import common\n"
        "from librae.console.views import performance\n"
        "import pandas as pd\n"
        f"run = pd.Series({{'run_id': {BANKRUPT_RUN!r}, 'mode': 'sim', 'timeframe': 'H1'}})\n"
        "performance.render(common.Selection(run, 'USD-main', 'USD'))",
    ).run()
    assert not app.exception
    note = _html(app, 'class="state-note"')
    assert "state-bankrupt" in note and "Equity reached zero or below." in note
    assert "can go below -100%" in note


def test_margin_calls_are_listed_as_sentences(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app("Runtime events").run()
    assert not app.exception
    table = app.dataframe[0].value
    calls = table[table["event_type"] == "margin_call"]
    assert len(calls) == 2
    assert not calls["detail"].str.contains("{", regex=False).any()
    assert calls["reason"].tolist() == ["Equity below maintenance margin", "Bankrupt"]
    assert "Reducing BTCUSDT 0.2, ETHUSDT 1." in calls["detail"].iloc[0]


def test_text_has_three_levels_and_colour_is_limited() -> None:
    from librae.console import ui

    css = Path(ui.__file__).with_name("style.css").read_text(encoding="utf-8")
    sizes = dict(re.findall(r"(--fs-[a-z]+):\s*([\d.]+px)", css))

    # Page title, section header and field label, each one size; values and key figures
    # are the body and figure sizes.
    assert sizes == {
        "--fs-title": "24px",
        "--fs-section": "15px",
        "--fs-label": "12.5px",
        "--fs-body": "14px",
        "--fs-figure": "20px",
    }

    def heading(selector: str) -> str:
        return re.search(rf"(?m)^{selector} \{{([^}}]*)\}}", css).group(1)

    assert "var(--fs-title)" in heading("h1")
    assert "var(--fs-section)" in heading("h2, h3")
    assert ".section-heading h2" in css
    # No second palette: states and the one accent are the only hues outside the greys.
    root, rest = css.split("}", 1)
    assert {"#087f8c", "#2f8a5a", "#c58a1b", "#c0392b"} <= set(re.findall(r"#[0-9a-fA-F]{6}", root))
    # Every colour is a token defined once in :root; no rule below carries its own.
    assert not re.findall(r"#[0-9a-fA-F]{6}", rest)


def test_the_stylesheet_surfaces_match_the_theme_the_app_sets() -> None:
    from librae.console import ui

    css = Path(ui.__file__).with_name("style.css").read_text(encoding="utf-8")
    token = dict(re.findall(r"(--[a-z-]+):\s*(#[0-9a-fA-F]{6})", css.split("}", 1)[0]))

    assert token["--surface-page"] == ui.THEME_DEFAULTS["STREAMLIT_THEME_BACKGROUND_COLOR"]
    assert (
        token["--surface-card"] == ui.THEME_DEFAULTS["STREAMLIT_THEME_SECONDARY_BACKGROUND_COLOR"]
    )
    assert token["--border"] == ui.THEME_DEFAULTS["STREAMLIT_THEME_BORDER_COLOR"]
    assert token["--accent"] == ui.THEME_DEFAULTS["STREAMLIT_THEME_PRIMARY_COLOR"]
    # The chosen strategy's card shares the other cards' border; no accent line on its top edge.
    assert "border-top: 3px" not in css
    # Tags and metric tiles are one component each: every tag takes its colours from a hue's
    # three tiers, and a figure tile shares the metric's padding.
    tag = re.search(r"(?m)^\.mode-badge, \.run-state \{([^}]*)\}", css).group(1)
    assert "var(--tag-bg)" in tag and "var(--tag-border)" in tag and "var(--tag-text)" in tag
    phone = css.split("@media (max-width: 640px)", 1)[1]
    assert "var(--tile-pad)" in phone and "padding: 14px" not in phone
    # A phone's strip is two tiles a line; the strip's own width decides, as the sidebar
    # takes its share of a wider window.
    narrow = css.split("@container (width < 560px)", 1)[1].split("}\n}", 1)[0]
    assert (
        ".kpi-row { grid-auto-flow: row; grid-template-columns: repeat(2, minmax(0, 1fr)); }"
        in narrow
    )
    assert "var(--surface-page)" in css and "color: var(--text-on-accent)" in css
    # A settings card's label gives way to a long value between words, never inside one.
    assert "anywhere" not in re.search(r"(?m)^\.kv-key \{([^}]*)\}", css).group(1)
    assert ".kv-key .detail-hint > button { overflow-wrap: inherit; }" in css
    assert re.search(r"(?m)^\.kpi \{[^}]*var\(--tile-pad\)", css)
    assert re.search(
        r'(?m)^\[data-testid="stMetric"\] \{[^}]*var\(--tile-pad\)',
        css,
    )


def test_no_page_raises_a_warning_banner() -> None:
    sources = Path(db.__file__).parent.rglob("*.py")

    assert not [p.name for p in sources if "st.warning(" in p.read_text(encoding="utf-8")]


def test_a_card_shows_the_state_its_header_chip_shows(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    runs = query(queries.RUNS)
    cards = queries.strategy_cards(
        runs, query(queries.ACCOUNT_OVERVIEW), _marks(), pd.Timestamp.now(tz="UTC"), "sim"
    ).set_index("run_id")

    assert cards.loc["run-opening-range", "status"] == "closed"
    assert cards.loc["run-basis-spread", "status"] == "bankrupt"
    for run_id, status in cards["status"].items():
        app = AppTest.from_string(
            "from librae.console import common\n"
            f"common.title_line({run_id!r}, 'Strategy', 'sim', 'H1')"
        ).run()
        assert f'class="run-state state-{status}"' in _html(app, 'class="strategy-head"')


def test_a_mode_alone_reads_as_a_value_where_several_are_a_filter(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    def sim_only(sql, params=()):
        frame = query(sql, params)
        if sql in (queries.RUNS, queries.SIGNAL_RUNS):
            frame = frame[frame["mode"] == "sim"].reset_index(drop=True)
        return frame

    monkeypatch.setattr(db, "query", sim_only)
    app = _strategy_app().run()
    assert not app.exception
    assert not [c for c in app.segmented_control if c.key == common.STRATEGY_FILTER_KEY]
    bodies = "".join(e.proto.body for e in app.get("html"))
    # The list is headed with its count and the one mode as a read-only value, not a filter.
    assert re.search(r"<h2>Strategies</h2><span>\d+</span>", bodies)
    assert '<span class="field-label">Mode</span><span class="field-value">Sim</span>' in bodies
    assert any(b.key and b.key.startswith("librae_cardpick_sim_") for b in app.button)

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    assert [c for c in app.segmented_control if c.key == common.STRATEGY_FILTER_KEY]


def test_the_signal_page_shares_the_header_without_an_account_and_marks_one_card(
    monkeypatch,
) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        "from librae.console import common\n"
        "from librae.console.views import signal\n"
        "common.sidebar()\nsignal.render()",
    ).run()
    assert not app.exception
    refresh = [b for b in app.button if b.key == "librae_signal_refresh"]
    assert len(refresh) == 1
    assert common.ACCOUNT_KEY not in [c.key for c in app.segmented_control]
    assert "Updated " in _html(app, 'class="strategy-head-meta"')
    cards = [e.proto.body for e in app.get("html") if 'class="strategy-card' in e.proto.body]
    assert sum("is-selected" in card for card in cards) == 1


def test_a_stopped_strategy_shows_stopped_in_its_chip_card_and_overview(monkeypatch) -> None:
    from tests.console.sample_data import STOPPED_RUN, query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from librae.console import common\n"
        "from librae.console.views import strategy\n"
        "st.session_state.setdefault(common.MODE_KEY, 'sim')\n"
        "st.session_state.setdefault(common.STRATEGY_KEY, 'btc_atr_breakout')\n"
        "common.sidebar()\nstrategy.render()",
    ).run()
    assert not app.exception and app.session_state["librae_run_id"] == STOPPED_RUN
    head = _html(app, 'class="strategy-head"')
    assert 'class="run-state state-stopped"' in head and "Stalled" not in head
    assert "Shut down cleanly, not restarted since" in head
    card = next(
        e.proto.body
        for e in app.get("html")
        if 'class="strategy-card' in e.proto.body and "btc_atr_breakout" in e.proto.body
    )
    assert "state-stopped" in card and "is-selected" in card


@pytest.mark.parametrize(
    ("traded", "told"), [(True, "Last signal check not recorded"), (False, "No signal check yet")]
)
def test_a_missing_signal_check_is_not_yet_only_before_the_first_equity(
    traded, told, monkeypatch
) -> None:
    from tests.console.sample_data import query

    def unrecorded(sql, params=()):
        frame = query(sql, params)
        if sql == queries.RUN_STATE:
            return frame.assign(last_decision_bar=pd.NaT)
        return frame.iloc[:0] if sql == queries.RUN_ACCOUNTS and not traded else frame

    monkeypatch.setattr(db, "query", unrecorded)
    app = AppTest.from_string(
        "from librae.console import common\ncommon.freshness_line('run-carry', 'live')"
    ).run()
    assert not app.exception
    assert f">{told}</button>" in _html(app, 'class="strategy-head-meta"')


def test_a_stopped_run_is_not_called_stalled_anywhere_and_keeps_a_halt_reason(monkeypatch) -> None:
    from librae.console.views import runs

    from tests.console.sample_data import STOPPED_RUN, query

    def stopped_after_halt(sql, params=()):
        frame = query(sql, params)
        if sql == queries.RUN_STATE:
            frame["halted"] = True
        return frame

    monkeypatch.setattr(db, "query", stopped_after_halt)
    app = AppTest.from_string(
        "from librae.console import common\n"
        f"common.title_line({STOPPED_RUN!r}, 'btc_atr_breakout', 'sim', 'H1')\n"
        f"common.freshness_line({STOPPED_RUN!r}, 'sim')"
    ).run()
    assert not app.exception
    head = _html(app, 'class="strategy-head"')
    assert 'class="run-state state-stopped"' in head
    assert "Halted before stopping: Contract Bars Ended" in head
    meta = _html(app, 'class="strategy-head-meta"')
    assert "Stalled" not in meta and "Shut down cleanly, not restarted since" in meta

    # A stopped run's data is history even when bankruptcy outranks its chip.
    row = query(queries.ACCOUNT_OVERVIEW).set_index("run_id").loc[STOPPED_RUN].copy()
    row["status"], row["behind"], row["mode"] = "bankrupt", False, "sim"
    assert runs.freshness_label(row) == "Historical"
    row["stopped_at"] = pd.NaT
    assert runs.freshness_label(row) == "Current"


def test_a_run_without_runtime_events_says_what_that_means_for_its_mode(monkeypatch) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    def without_events(sql, params=()):
        frame = query(sql, params)
        return frame.iloc[:0] if sql == queries.RUNTIME_EVENTS else frame

    monkeypatch.setattr(db, "query", without_events)
    app = _strategy_app("Runtime events").run()
    assert "the run has not restarted" in " ".join(i.value for i in app.info)
    app.session_state[common.MODE_KEY] = "backtest"
    told = " ".join(i.value for i in app.run().info)
    assert "a backtest stores none" in told and "has not restarted" not in told


def test_a_versioned_run_shows_its_version_code_and_an_unversioned_one_says_so(
    monkeypatch,
) -> None:
    from librae.console import common

    from tests.console.sample_data import CODE_REVISIONS, VERSIONS, query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app().run()
    assert not app.exception
    code = VERSIONS["run-trend"][: queries.VERSION_CODE_LENGTH]
    head = _html(app, 'class="strategy-head"')
    assert f">{code}</button>" in head
    # The full version and the code behind it are the tag's hover text.
    assert (
        f"code and settings\n\u2022 Version: {VERSIONS['run-trend']}"
        f"\n\u2022 Code image: {CODE_REVISIONS['run-trend']}"
    ) in head
    labels = app.selectbox(key=common.RUN_KEY).options
    assert [label.split(" \u00b7 ")[-1] for label in labels] == [
        f"version {code}",
        "version 9f8e7d6c",
    ]

    app.segmented_control(key=common.STRATEGY_FILTER_KEY).set_value("live").run()
    assert not app.exception
    head = _html(app, 'class="strategy-head"')
    assert ">Unversioned</button>" in head and "No version recorded" in head


def test_the_run_directory_has_a_version_column_with_unversioned_runs_marked(
    monkeypatch,
) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _overview_app("All")
    assert not app.exception
    table = _directory(app).set_index("run_id")["version"]
    assert table["run-trend"] == table["run-trend-backtest"] == "1a2b3c4d"
    assert table["run-trend-2"] == "9f8e7d6c"
    assert table["run-carry"] == "Unversioned"
    assert "Unversioned" in _labels(app.dataframe[0])["version"]["help"]


def test_settings_compare_with_the_same_versions_backtest_and_show_only_differences(
    monkeypatch,
) -> None:
    from librae.console import common

    from tests.console.sample_data import query

    asked = []
    monkeypatch.setattr(db, "query", lambda sql, params=(): asked.append(sql) or query(sql, params))
    app = _strategy_app("Settings").run()
    assert not app.exception
    # The other run is read only once the reader opens the comparison.
    assert not app.dataframe and queries.RUN_VERSION not in asked
    _toggle(app, 0, True, monkeypatch)
    assert not app.exception and queries.RUN_VERSION in asked
    # The sim of the version compares with that version's backtest by default.
    assert app.selectbox(key="librae_compare_run-trend").value == "run-trend-backtest"
    assert "Same version" in " ".join(c.value for c in app.caption)
    tables = [d.value for d in app.dataframe]
    environment = tables[-1].set_index("Setting")
    assert list(environment.index) == ["Mode", "Start", "End", "Initial cash"]
    assert environment.loc["Mode", "This run"] == "sim"
    assert environment.loc["Mode", "Compared run"] == "backtest"
    assert "1,000,000.00" in environment.loc["Initial cash", "Compared run"]

    # Another run of the strategy, whose image and lookback differ.
    app.selectbox(key="librae_compare_run-trend").set_value("run-trend-2").run()
    assert not app.exception
    version = app.dataframe[1].value.set_index("Setting")
    assert list(version.index) == ["Code revision", "params.lookback"]
    assert version.loc["params.lookback", "This run"] == "20"
    assert version.loc["params.lookback", "Compared run"] == "30"
    assert common.SECTION_KEY in app.session_state


def test_the_comparison_puts_both_runs_own_results_side_by_side(monkeypatch) -> None:
    from tests.console.sample_data import preview_query as query

    monkeypatch.setattr(db, "query", query)
    app = _strategy_app("Settings").run()
    _toggle(app, 0, True, monkeypatch)
    assert not app.exception
    results = app.dataframe[0].value.set_index("Result")
    assert list(results.columns) == ["This run", "Compared run"]
    assert list(results.index) == ["Total return", "Max drawdown", "Sharpe (ann.)", "Trades"]
    # The sim as All on Overview has it, and the backtest as its own Performance does.
    own = _directory(_overview_app("All")).set_index("run_id")
    stored = {
        run_id: query(queries.PERFORMANCE, (run_id, "USD-main")).iloc[0]
        for run_id in ("run-trend", "run-trend-backtest")
    }
    drawdowns = {
        "run-trend": own.loc["run-trend", "max_drawdown_pct"] / 100,
        "run-trend-backtest": stored["run-trend-backtest"]["max_drawdown"],
    }
    for column, run_id in (("This run", "run-trend"), ("Compared run", "run-trend-backtest")):
        assert results.loc["Total return", column] == f"{own.loc[run_id, 'return_pct']:+.2f}%"
        assert results.loc["Max drawdown", column] == f"{drawdowns[run_id]:.2%}"
        assert results.loc["Sharpe (ann.)", column].endswith("needs 60")
        assert results.loc["Trades", column] == str(stored[run_id]["trades"])
    # Another choice changes only the other column.
    app.selectbox(key="librae_compare_run-trend").set_value("run-trend-2").run()
    other = app.dataframe[0].value.set_index("Result")
    assert other["This run"].tolist() == results["This run"].tolist()
    assert other["Compared run"].tolist() != results["Compared run"].tolist()


def test_a_strategy_with_one_run_has_nothing_to_compare_in_settings(monkeypatch) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = AppTest.from_string(
        "import streamlit as st\n"
        "from librae.console import common\n"
        "from librae.console.views import strategy\n"
        "st.session_state.setdefault(common.SECTION_KEY, 'Settings')\n"
        "st.session_state.setdefault(common.STRATEGY_KEY, 'Funding Carry')\n"
        "st.session_state.setdefault(common.MODE_KEY, 'live')\n"
        "common.sidebar()\nstrategy.render()",
    ).run()
    assert not app.exception
    assert any("no other run to compare" in info.value for info in app.info)


def test_the_version_hover_is_a_summary_and_bullets_and_the_image_is_cut_to_twelve_digits() -> None:
    from librae.console import ui

    tag = ui.version_tag("1a2b3c4d5e6f708192a3b4c5d6e7f801", "sha256:" + "ab12" * 16)
    assert (
        "Version of the strategy&#x27;s code and settings\n"
        "\u2022 Version: 1a2b3c4d5e6f708192a3b4c5d6e7f801\n"
        "\u2022 Code image: sha256:ab12ab12ab12" in tag
    )
    assert "ab12ab12ab12ab12" not in tag
    assert (
        "No version recorded\n\u2022 Run predates versions, or ran outside a container image"
        in ui.version_tag(None, None)
    )
    assert "white-space: pre-line" in ui._stylesheet()
    # A tile's label stays on one line, its hover text does not.
    assert ".kpi-label .help-icon > span:not(.detail-tooltip) { white-space: nowrap; }" in (
        ui._stylesheet()
    )


@pytest.mark.parametrize(
    ("status", "poll", "expected"),
    [
        ("running", 30, ("Reported within the last 90 s", ["Check interval: 30 s"])),
        ("stale", 30, ("No report for over 90 s", ["Check interval: 30 s"])),
        ("not polling", 30, ("No report recorded yet", ["Check interval: 30 s"])),
        ("not polling", None, ("No check interval recorded", [])),
        ("stopped", 30, ("Shut down cleanly, not restarted since", [])),
    ],
)
def test_a_status_tip_is_a_summary_and_its_check_interval(status, poll, expected) -> None:
    from librae.console import common

    row = pd.Series({"poll_seconds": poll, "halted": False})
    assert common._status_tip(row, status) == expected


def test_the_state_explanations_are_a_summary_and_at_most_three_bullets() -> None:
    from librae.console import common

    now = pd.Timestamp("2026-12-07 10:00", tz="UTC")
    row = pd.Series(
        {"poll_seconds": 30, "halted": False, "stopped_at": pd.NaT, "last_heartbeat_at": now}
    )

    def detail(state: str, cause: str = "", **fields) -> list[str]:
        health = queries.RunHealth(state, cause, **fields)
        return common._health_detail(health, row, pd.DataFrame(), now).split("\n")

    assert detail("bankrupt") == [
        "Equity fell to zero or below",
        "\u2022 Sim: positions closed and trading halted",
        "\u2022 Checked: 10:00:00 UTC",
    ]
    assert detail("closed", next_open=now) == [
        "Market closed until 2026-12-07 10:00:00 UTC",
        "\u2022 Reported within the last 90 s",
        "\u2022 Checked: 10:00:00 UTC",
    ]
    assert detail("stalled", "unplaced") == [
        "Latest bar is older than expected",
        "\u2022 Market hours unknown: may be a closure or a data gap",
        "\u2022 Checked: 10:00:00 UTC",
    ]
    # A halt reason and its first sentence, cut, fill the bullets; the check time drops out.
    health = queries.RunHealth("halted")
    halt = pd.DataFrame({"reason": ["Contract Bars Ended"], "message": ["x" * 90 + ". More."]})
    lines = common._health_detail(health, row, pd.DataFrame(), now, halt).split("\n")
    assert lines[:2] == [
        "Trading halted until an operator resets it",
        "\u2022 Reason: Contract Bars Ended",
    ]
    assert lines[2] == "\u2022 Detail: " + "x" * 69 + "\u2026" and len(lines) == 4


def _hover_rule_violations(text: str) -> list[str]:
    """Breaches of the hover format: a summary line, then at most three bullets."""
    lines = re.split(r" {0,2}\n", text)
    summary, bullets = lines[0], lines[1:]
    problems = []
    if summary.endswith(".") or len(summary) > 70 or summary.startswith("\u2022"):
        problems.append(f"summary: {summary!r}")
    if len(bullets) > 3:
        problems.append(f"{len(bullets)} bullets")
    problems += [
        f"bullet: {b!r}" for b in bullets if not b.startswith("\u2022 ") or b.endswith(".")
    ]
    return problems


def test_every_column_and_metric_hover_follows_the_hover_format() -> None:
    from librae.console.views import events, performance, positions, runs

    from tests.console.sample_data import subscriptions

    helps = [
        config["help"]
        for module in (events, performance, positions, runs)
        for name, table in vars(module).items()
        if name.endswith("COLUMNS") and isinstance(table, dict)
        for config in table.values()
        if config.get("help")
    ]
    helps += [
        performance._TOTAL_RETURN,
        performance._NET_PNL,
        performance._MAX_DRAWDOWN,
        performance._DEPLOYMENT_RETURN,
        performance._DEPLOYMENT_PNL,
        performance._PNL_PARTS_HELP,
        performance._DEPLOYMENT_DRAWDOWN,
        performance._BANKRUPT,
        performance._TRADES,
        performance._WIN_RATE,
        performance._PROFIT_FACTOR,
        *(
            performance._ratio_tip(name, kpi, deployment=deployment)
            for name in ("Sharpe", "Sortino")
            for deployment in (False, True)
            for runs in (
                [("H1", "24/7")],
                [("H1", "XNYS")],
                [("H1", None)],
                [("H1", "XNYS"), ("H1", "24/7")],
                [("W1", None)],
                [("MN1", None), ("D1", None)],
            )
            for kpi in (
                {
                    "return_period": queries.return_period(subscriptions(*runs)),
                    "risk_returns": count,
                }
                for count in (12, 900)
            )
        ),
        *queries.RUN_INFO_HINTS.values(),
    ]
    assert len(helps) > 25
    assert {
        text: _hover_rule_violations(text) for text in helps if _hover_rule_violations(text)
    } == {}


def test_every_hover_the_pages_draw_follows_the_hover_format(monkeypatch) -> None:
    """Every tip a page builds as it renders, plus each help= on its metrics and widgets."""
    from html import unescape

    from librae.console import ui

    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    built: list[str] = []

    def recorder(build):
        def record(*parts: str) -> str:
            text = build(*parts)
            built.append(text)
            return text

        return record

    for name in ("tip", "help_tip"):
        monkeypatch.setattr(ui, name, recorder(getattr(ui, name)))

    apps = [_overview_app(), _overview_app("All")]
    apps += [_strategy_app(section) for section in (*SECTIONS, "Settings")]
    shown: list[str] = []
    for app in apps:
        app.run()
        assert not app.exception
        shown += _drawn_hovers(app)
    shown += _drawn_hovers(_signal_app(monkeypatch, "Two Signals"))

    hovers = set(built) | {unescape(text) for text in shown}
    # The event, header and control hovers are among them, not only the tables'.
    for part in (
        "state_recovered",
        "Check interval",
        "Reload the whole page",
        "Shows Performance and Positions",
    ):
        assert any(part in text for text in hovers), part
    assert {
        text: _hover_rule_violations(text) for text in hovers if _hover_rule_violations(text)
    } == {}


def _drawn_hovers(app: AppTest) -> list[str]:
    """The help= of every metric, widget and caption, and every tooltip in the page's HTML."""
    widgets = [*app.metric, *app.button, *app.selectbox, *app.segmented_control, *app.number_input]
    helps = [w.help for w in widgets if getattr(w, "help", None)]
    helps += [c.proto.help for c in app.caption if c.proto.help]
    html = " ".join(e.proto.body for e in app.get("html"))
    return helps + re.findall(r'<span class="detail-tooltip" role="tooltip">([^<]*)</span>', html)


def test_each_help_tier_has_one_class_and_one_marker() -> None:
    from librae.console import ui

    css = (Path(ui.__file__).with_name("style.css")).read_text(encoding="utf-8")
    chips = [
        ui.status_chip("running", "Running", ui.tip("Reported within the last 90 s")),
        ui.version_tag("1a2b3c4d5e6f708192a3b4c5d6e7f801", "sha256:" + "ab12" * 16),
        ui.version_tag(None, None),
        ui.plain_hint("Momentum Trend", "Run ID: run-trend"),
    ]
    assert all("help-plain" in chip and "hint-icon" not in chip for chip in chips)
    assert all("help-label" not in chip and "help-icon" not in chip for chip in chips)
    tile = ui.label_hint("Total return", ui.tip("Return since the run started"))
    assert 'class="detail-hint help-icon"' in tile
    assert '<span>Total return</span><button type="button" class="hint-icon"' in tile
    assert 'aria-label="Help for Total return. Return since the run started"' in tile
    assert ">ⓘ</button>" in tile
    label = ui.hint("Updated 1 min ago", ui.tip("Last report"))
    assert 'class="detail-hint help-label"' in label and "hint-icon" not in label
    assert ".detail-hint.help-label > button { text-decoration: underline dotted" in css
    # Streamlit's own help= on a metric or a control's label is restyled as a tile's.
    assert (
        ':is([data-testid="stMetricLabel"], [data-testid="stWidgetLabel"]) '
        '[data-testid="stTooltipHoverTarget"]::after { content: "ⓘ"' in css
    )
    assert 'stWidgetLabel"]:has' not in css


def test_the_run_directory_shows_each_strategys_newest_run_per_mode_by_default(
    monkeypatch,
) -> None:
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _overview_app()
    assert not app.exception
    assert app.segmented_control(key="librae_runs_scope").value == "Latest"
    shown = _directory(app)
    runs = query(queries.RUNS)
    newest = runs.sort_values(["run_at", "run_id"], ascending=[False, True]).drop_duplicates(
        ["strategy_name", "mode"]
    )
    assert sorted(shown["run_id"]) == sorted(newest["run_id"])
    assert "run-trend-2" not in shown["run_id"].tolist()  # an older sim run of Momentum Trend
    assert app.metric[0].value == str(len(newest))
    assert "newest run of each strategy and mode" in app.metric[0].help
    line = _finding(app, "Run directory")
    assert line.text == "Newest run of each strategy and mode"
    assert line.more == "sim and live results cover the whole deployment"

    every = _overview_app("All")
    assert every.metric[0].value == str(len(runs))
    assert f"latest {queries.RECENT_RUNS} runs recorded" in every.metric[2].help
    # Only a directory that is cut at the limit says so.
    assert _finding(every, "Run directory").text == "Every run"
    monkeypatch.setattr(queries, "RECENT_RUNS", len(runs))
    assert _finding(_overview_app("All"), "Run directory").text == f"Latest {len(runs)} runs"


def test_the_overview_dates_its_newest_equity_point(monkeypatch) -> None:
    """Its age would grow with the markets closed, and read as a fault beside Updated."""
    from tests.console.sample_data import query

    monkeypatch.setattr(db, "query", query)
    app = _overview_app()
    newest = tz.local(query(queries.ACCOUNT_OVERVIEW_LATEST)["last_equity_at"].max())
    foot = next(e.proto.body for e in app.get("html") if "data-timestamp" in e.proto.body)
    assert f">Newest equity point {newest:%Y-%m-%d %H:%M}</button>" in foot
    assert " ago" not in foot


def test_the_latest_view_picks_runs_in_sql_before_the_recent_run_limit() -> None:
    for latest, recent in (
        (queries.ACCOUNT_OVERVIEW_LATEST, queries.ACCOUNT_OVERVIEW),
        (queries.RECENT_DRAWDOWNS_LATEST, queries.RECENT_DRAWDOWNS),
        (queries.RECENT_MARKS_LATEST, queries.RECENT_MARKS),
    ):
        picked = latest.index("SELECT DISTINCT ON (strategy_name, mode) *")
        assert picked < latest.index("LIMIT %s") and latest.count("%s") == recent.count("%s")


STRENGTH_TITLES = [
    "Average price change by signal strength",
    "Average price change per 1 SD of strength",
    "Out-of-sample R², added up over time",
]


def _strength_page(monkeypatch, run_id: str, **changes) -> AppTest:
    app = _signal_page(monkeypatch, run_id, "Strength", **changes)
    assert app.radio(key="librae_signal_section").value == "Strength"
    return app


def _strength_of(run_id: str, side: int, kind: str = "entry") -> dict:
    """What a graded run's signals of one side were followed by, as a backtest stores it."""
    from librae.core.signal_strength import measure_run_strength

    from tests.console.signal_samples import signal_values

    bars, signals = sample(run_id)
    fired = signals[kind]
    recorded = pd.DataFrame({"ts": fired, "signal_value": signal_values(run_id, fired)})
    none = pd.DatetimeIndex([], tz="UTC")
    return measure_run_strength(
        bars, recorded, kind, side, since=None, contract_changes=none, median_held=None
    )


def _moved(change: float) -> str:
    text = f"{change:+.2%}"
    return "0.00%" if text[1:] == "0.00%" else text


def _titles(app: AppTest) -> list[str]:
    return [line.title for line in _findings(app) if line.title]


@pytest.mark.parametrize(
    ("run_id", "changes"),
    [
        ("run-signal-direction", {}),
        # A rise is good for some of the signals and bad for others, and it is not known which.
        (
            "run-signal-graded-buys",
            {"SIGNAL_SYMBOLS": lambda rows: rows.assign(long=True, short=True)},
        ),
    ],
)
def test_signals_that_do_not_say_how_strong_they_are_have_no_strength_section(
    run_id, changes, monkeypatch
) -> None:
    app = _signal_page(monkeypatch, run_id, **changes)
    assert app.radio(key="librae_signal_section").options == ["Signals", "Effectiveness"]
    app = _signal_page(monkeypatch, run_id, "Strength", **changes)
    assert app.radio(key="librae_signal_section").value == "Signals"
    assert not set(STRENGTH_TITLES) & set(_titles(app))


def test_exits_have_no_strength_section(monkeypatch) -> None:
    bars, signals = sample("run-signal-graded")
    _sampled(monkeypatch, bars, exit=signals["entry"])
    app = _signal_page(monkeypatch, "run-signal-graded")
    assert app.radio(key="librae_signal_section").options == ["Signals", "Effectiveness"]


@pytest.mark.parametrize(("label", "side"), [("Entry (buy)", 1), ("Entry (sell)", -1)])
def test_the_strength_shown_is_that_of_the_chosen_side_alone(label, side, monkeypatch) -> None:
    app = _strength_page(monkeypatch, "run-signal-graded")
    choice = app.segmented_control(key="librae_signal_choice_run-signal-graded_BTCUSDT")
    choice.set_value(label).run()
    assert not app.exception and app.radio(key="librae_signal_section").value == "Strength"
    assert _titles(app)[-3:] == STRENGTH_TITLES and len(app.get("plotly_chart")) == 3
    levels, slopes, forecasts = _figure_rows(app)
    strength = _strength_of("run-signal-graded", side)
    at = strength[24]
    assert ("sell signals, so a fall is favorable" in _page_text(app)) == (side < 0)
    assert f"{at.count:,} of " in _page_text(app)

    names = [row[0].split()[0] for row in levels[:-1]]
    assert names == ["Weakest", "Weak", "Middle", "Strong", "Strongest"]
    # The size the run stored, and price as it went: neither is turned around for a sell.
    assert levels[0][0] == f"Weakest up to {at.levels['up_to'].iloc[0]:.3g}"
    assert [row[1] for row in levels[:-1]] == [_moved(x) for x in at.levels["change"]]
    ends = at.levels["change"].iloc[-1] - at.levels["change"].iloc[0]
    line = _finding(app, STRENGTH_TITLES[0])
    assert line.text == f"Strongest - weakest: {ends:+.2%}" and line.more.endswith(levels[-1][-1])
    assert f"The {'sell' if side < 0 else 'buy'} signals in 5 groups" in line.about
    assert f"go {'down' if side < 0 else 'up'} from left to right" in line.about

    enough = [n for n, each in strength.items() if each.effective >= 90]
    assert [int(row[0].split()[0]) for row in slopes] == enough
    (chosen,) = [row for row in slopes if row[0].startswith("24 bars")]
    line = _finding(app, STRENGTH_TITLES[1])
    assert line.text == f"24 bars later: {chosen[1]}" and line.more.endswith(chosen[2])
    assert float(chosen[1].rstrip("%")) / 100 == pytest.approx(at.slope, abs=5e-5)
    assert f"price {'fell' if side < 0 else 'rose'} more after stronger signals" in line.about

    (chosen,) = [row for row in forecasts if row[0].startswith("24 bars")]
    line = _finding(app, STRENGTH_TITLES[2])
    assert line.text == f"24 bars later: R² {chosen[1]}" and line.more.endswith(chosen[2])
    drawn = [json.loads(chart.proto.spec) for chart in app.get("plotly_chart")]
    ours = drawn[2]["data"][0]["y"]
    ours = np.frombuffer(base64.b64decode(ours["bdata"]), ours["dtype"])
    assert ours[-1] == pytest.approx(at.r2)
    marked = [
        any(note["text"] == "↓ Lower is favorable" for note in chart["layout"]["annotations"])
        for chart in drawn
    ]
    assert marked == [side < 0, side < 0, False]


def test_sells_stored_without_a_sign_are_read_as_sells(monkeypatch) -> None:
    """The run only went short, so its values above zero say how much of a fall it expects."""
    app = _strength_page(monkeypatch, "run-signal-graded-sells")
    levels, slopes, _ = _figure_rows(app)
    at = _strength_of("run-signal-graded-sells", 0)[24]
    assert [row[1] for row in levels[:-1]] == [_moved(x) for x in at.levels["change"]]
    # What the run stored is worth something: price fell more after a stronger one.
    assert float(slopes[-1][1].rstrip("%")) < 0
    assert "sell signals, so a fall is favorable" in _page_text(app)
    about = _finding(app, STRENGTH_TITLES[0]).about
    assert "go down from left to right" in about and "minus sign" not in about


def test_a_side_whose_signals_are_all_as_large_has_no_strength_section(monkeypatch) -> None:
    app = _strength_page(
        monkeypatch,
        "run-signal-graded",
        SIGNAL_SYMBOLS=lambda rows: rows.assign(negative_graded=False),
    )
    assert len(_figure_rows(app)) == 3
    choice = app.segmented_control(key="librae_signal_choice_run-signal-graded_BTCUSDT")
    choice.set_value("Entry (sell)").run()
    section = app.radio(key="librae_signal_section")
    assert not app.exception
    assert (section.options, section.value) == (["Signals", "Effectiveness"], "Signals")


def _signal_field(app: AppTest) -> str:
    """The one signal of a run, where there is no choice of it."""
    assert not [each for each in app.segmented_control if each.label == "Signal"]
    text = re.sub(r"<[^>]+>", " ", " ".join(e.proto.body for e in app.get("html")))
    return re.search(r"\bSignal\s+(\w+)", text).group(1)


def test_a_signal_no_strategy_traded_is_shown_as_the_way_it_was_saved(monkeypatch) -> None:
    run_id = "run-signal-graded-alone"
    app = _strength_page(monkeypatch, run_id)
    assert _titles(app)[-3:] == STRENGTH_TITLES and app.number_input[0].value == 24
    assert "read as buys" not in _page_text(app) and "favorable" not in _page_text(app)
    at = _strength_of(run_id, 0, "buy")[24]
    assert [row[1] for row in _figure_rows(app)[0][:-1]] == [_moved(x) for x in at.levels["change"]]
    assert "The buy signals in 5 groups" in _finding(app, STRENGTH_TITLES[0]).about
    app.radio(key="librae_signal_section").set_value("Effectiveness").run()
    assert not app.exception and "Average MFE ÷ average MAE after a signal" in _titles(app)


def test_values_without_a_way_are_compared_from_low_to_high(monkeypatch) -> None:
    """Nothing the page says takes a rise or a fall for the better one."""
    run_id = "run-signal-graded-index"
    app = _strength_page(monkeypatch, run_id)
    titles = ["Average price change by signal value", "Average price change per 1 SD of value"]
    assert _titles(app)[-3:] == [*titles, STRENGTH_TITLES[2]]
    levels, *_ = _figure_rows(app)
    at = _strength_of(run_id, 0, "value")[24]
    assert at.count > 7_900  # every bar has one
    assert [row[0].split()[0] for row in levels[:-1]] == [
        "Lowest", "Low", "Middle", "High", "Highest",
    ]  # fmt: skip
    assert [row[1] for row in levels[:-1]] == [_moved(x) for x in at.levels["change"]]
    line = _finding(app, titles[0])
    assert line.text.startswith("Highest - lowest: ")
    assert "price rose more after higher values" in line.about
    shown = [_page_text(app)]
    for section in ("Effectiveness", "Signals"):
        app.radio(key="librae_signal_section").set_value(section).run()
        assert not app.exception
        shown.append(_page_text(app))
        if section == "Effectiveness":
            assert _titles(app) == [
                "Average price change after a signal",
                "Distribution of price changes after a signal",
            ]
    for word in ("favorable", "adverse", "MFE", "stronger", "strength", "read as buys"):
        assert not [text for text in shown if word in text], word


def test_a_dark_mark_is_one_whose_range_leaves_out_the_line_it_is_held_to(monkeypatch) -> None:
    app = _strength_page(monkeypatch, "run-signal-graded")
    charts = [json.loads(chart.proto.spec)["data"][0] for chart in app.get("plotly_chart")]
    tables = [e.proto.body for e in app.get("html") if 'class="figures"' in e.proto.body]
    for chart, rows in zip(charts[:2], _figure_rows(app)[:2], strict=True):
        clear = [
            (low > 0) == (high > 0)
            for low, high in (
                [float(end.rstrip("%")) for end in row[-1].split(" to ")]
                for row in rows
                if " to " in row[-1] and not row[0].startswith("Strongest -")
            )
        ]
        colors = chart["marker"]["color"]
        assert len(colors) == len(clear)
        assert len({shade for shade, sure in zip(colors, clear, strict=True) if sure}) <= 1
        assert not {s for s, c in zip(colors, clear, strict=True) if c} & {
            s for s, c in zip(colors, clear, strict=True) if not c
        }
    assert len(tables) == 3


def test_too_few_strengths_give_no_figure(monkeypatch) -> None:
    app = _strength_page(monkeypatch, "run-signal-graded-few")
    text = _page_text(app)
    assert "Too few to judge:" in text and re.search(r"\d signals, at least 90 needed\.", text)
    assert not app.get("plotly_chart") and not _figure_rows(app)
    assert not set(STRENGTH_TITLES) & set(_titles(app))


def test_a_stored_strength_is_shown_without_reading_the_bars(monkeypatch) -> None:
    from librae.console.views import signals

    asked, stored = [], _strength_of("run-signal-graded-null", 1)
    monkeypatch.setattr(
        signals, "load_signal_strength", lambda *which: asked.append(which[:-1]) or stored
    )
    unread = {name: None for name in ("RUN_BARS", "RUN_BARS_BETWEEN", "RUN_SIGNALS")}
    shown = _figure_rows(_strength_page(monkeypatch, "run-signal-graded", **unread))
    assert asked == [("run-signal-graded", "BTCUSDT", "entry", 1)]
    monkeypatch.setattr(signals, "load_signal_strength", lambda *_: None)
    assert shown == _figure_rows(_strength_page(monkeypatch, "run-signal-graded-null"))
    assert shown != _figure_rows(_strength_page(monkeypatch, "run-signal-graded"))
    # A run that goes on has nothing stored to read.
    asked.clear()
    app = _strength_page(monkeypatch, "run-signal-graded", SIGNAL_RUNS=_a_sim)
    assert not asked and len(_figure_rows(app)) == 3


def test_a_run_too_long_to_measure_without_a_stored_strength_says_what_to_do(monkeypatch) -> None:
    monkeypatch.setattr(queries, "MOST_BARS", 1_000)
    monkeypatch.setattr(queries, "MOST_MEASURED", 7_999)
    # Its other figures may be stored: a backtest of before strengths were has those alone.
    effect = _measured("run-signal-graded", range(1, 25), detailed=(24,))
    _stored(monkeypatch, effect)
    app = _strength_page(monkeypatch, "run-signal-graded")
    text = _page_text(app)
    assert "Not measured:</strong> This run has more than 7,999 bars" in text
    assert "Run the backtest again to have the figures saved with it." in text
    assert not app.get("plotly_chart") and not app.error
    app.radio(key="librae_signal_section").set_value("Effectiveness").run()
    assert not app.exception and _figure_rows(app)


def test_a_number_of_bars_without_a_strength_shows_the_nearest_and_says_so(monkeypatch) -> None:
    app = _strength_page(monkeypatch, "run-signal-graded")
    expected = _figure_rows(app)[0]
    app.number_input[0].set_value(26).run()
    assert not app.exception and _figure_rows(app)[0] == expected
    assert _finding(app, STRENGTH_TITLES[1]).text.startswith("24 bars later")
    assert "24" in " ".join(line.text for line in _findings(app) if line.title is None)


def _with_strength(monkeypatch, change) -> AppTest:
    """The Strength section of a run's buys with every ``StrengthAt`` changed."""
    from librae.console.views import signals

    stored = {n: change(at) for n, at in _strength_of("run-signal-graded", 1).items()}
    monkeypatch.setattr(signals, "load_signal_strength", lambda *_: stored)
    return _strength_page(monkeypatch, "run-signal-graded")


def test_forecasts_that_did_worse_are_not_marked_as_a_finding(monkeypatch) -> None:
    """A strength that means nothing is expected to: only a range above zero is told apart."""

    def bold(r2: float) -> int:
        app = _with_strength(monkeypatch, lambda at: replace(at, r2=r2, r2_error=0.001))
        *_, table = [e.proto.body for e in app.get("html") if 'class="figures"' in e.proto.body]
        return len(re.findall(r"<td class=clear>[+-]\d", table))

    assert bold(-0.02) == 0 and bold(0.02) == len(_strength_of("run-signal-graded", 1))


def test_signals_that_turn_out_as_strong_as_one_another_have_no_slope_of_zero(monkeypatch) -> None:
    none = dict.fromkeys(("slope", "slope_error", "r2", "r2_error"), np.nan)

    def alike(at):
        return replace(at, **none, spread=0.0, gained=at.gained.iloc[:0])

    app = _with_strength(monkeypatch, alike)
    for title in STRENGTH_TITLES[1:]:
        assert _finding(app, title).text == "The signals that can be measured all have one value"
    assert len(app.get("plotly_chart")) == 1


def test_strengths_of_a_run_that_does_not_say_which_way_they_go_are_read_as_buys(
    monkeypatch,
) -> None:
    app = _strength_page(
        monkeypatch,
        "run-signal-graded-buys",
        SIGNAL_SYMBOLS=lambda rows: rows.assign(long=False, short=False),
    )
    assert "read as buys, as the run does not say which way they go" in _page_text(app)
