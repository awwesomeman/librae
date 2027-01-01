"""The console's chart specs and bundled chart assets, without a browser."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from librae.console import charts, queries
from librae.core.signal_effect import distribution

NOW = pd.Timestamp("2026-03-01 12:00", tz="UTC")
FRONTEND = Path(charts.__file__).with_name("frontend")


def _bars(count: int) -> pd.DataFrame:
    times = pd.date_range(end=NOW, periods=count, freq="h")
    close = np.linspace(100.0, 110.0, count)
    return pd.DataFrame(
        {"ts": times, "open": close, "high": close + 1, "low": close - 1, "close": close}
    )


def test_deployment_marks_changes_only_and_emphasizes_settings() -> None:
    times = pd.date_range(NOW, periods=5, freq="D")
    runs = pd.DataFrame(
        {
            "ts": times,
            "started_at": times,
            "ended_at": times + pd.Timedelta(hours=12),
            "total_return": [0, -0.02, 0, 0.05, 0],
            "config_hash": ["a" * 32] * 3 + ["a" * 31 + "b"] * 2,
            "code_revision": ["sha256:" + "1" * 64] + ["sha256:" + "2" * 64] * 4,
            "strategy_version": [None, pd.NA, np.nan, "v1", "v2"],
        }
    )
    curve = pd.DataFrame({"ts": times, "pnl": [0, -2, -2, 3, 3]})
    spec = charts.deployment_pnl(curve, runs, None)
    image, settings, version = spec["boundaries"]
    assert [b["time"] for b in spec["boundaries"]] == [
        spec["series"][0]["data"][i][0] for i in (1, 3, 4)
    ]
    assert image["kind"] == version["kind"] == "Version update"
    assert settings["kind"] == "Settings change"
    assert settings["width"] > image["width"] == 1
    assert settings["color"] != image["color"] == "#8a9aa4"
    # Only what differs is listed, however the two are shortened.
    assert image["lines"][0] == "Image sha256:111111111111 → sha256:222222222222"
    assert image["lines"][1].startswith("Start ")
    assert settings["lines"][0] == "Version Unversioned → v1"
    assert image["lines"][-2].startswith("End ")
    assert image["lines"][-1] == "Return -2.00%"
    assert settings["lines"][-1] == "Return +5.00%"


def test_a_deployment_after_a_capital_change_marks_its_start() -> None:
    times = pd.date_range(NOW, periods=2, freq="D")
    runs = pd.DataFrame(
        {
            "ts": times,
            "started_at": times,
            "ended_at": [times[1], pd.NaT],
            "last_ts": times,
            "total_return": [0.01, 0.0],
            "initial_cash": [1_000_000.0] * 2,
            "config_hash": ["a" * 32] * 2,
            "code_revision": ["sha256:" + "1" * 64] * 2,
            "strategy_version": ["v1"] * 2,
        }
    )
    curve = pd.DataFrame({"ts": times, "pnl": [0, 10_000]})
    assert charts.deployment_pnl(curve, runs, "TWD")["boundaries"] == []
    (start,) = charts.deployment_pnl(curve, runs, "TWD", 8_000_000.0)["boundaries"]
    assert start["time"] == spec_time(curve, 0)
    assert start["kind"] == "New deployment (capital changed)"
    assert start["lines"][0] == "Starting capital 8,000,000 → 1,000,000 TWD"
    assert start["lines"][-1] == "Earlier runs: choose one under Run"


def spec_time(curve: pd.DataFrame, index: int) -> int:
    return charts.lines(curve, {"pnl": "P&L"})["series"][0]["data"][index][0]


def test_fill_markers_stand_apart_from_the_candles() -> None:
    events = pd.DataFrame(
        {
            "ts": [NOW] * 4,
            "price": [1.0, 1.2, 1.4, 1.6],
            "event_type": ["open", "close", "open", "close"],
            "side": ["long", "long", "short", "short"],
            "fill_quantity": [1.0] * 4,
            "realized_pnl": [0.0, 5.0, 0.0, -5.0],
            "net_return": [np.nan, 1.5, np.nan, -1.5],
            "reason": [None, "Signal exit", None, "Stop loss"],
        }
    )

    spec = charts.candles_with_markers(_bars(1), queries.fill_markers(events))
    (candle,) = spec["series"]
    markers = {marker["label"]: marker for marker in spec["markers"]}

    assert not {candle["up"], candle["down"]} & {marker["color"] for marker in markers.values()}
    # The arrow points the way of the side; buys sit below the bar and sells above it.
    assert {m["shape"] for label, m in markers.items() if label.startswith("Buy")} == {"arrowUp"}
    assert {m["shape"] for label, m in markers.items() if label.startswith("Sell")} == {"arrowDown"}
    # The colour follows the side of the position, as the held ribbon's does; exits are grey.
    assert markers["Buy to open"]["color"] == charts._LONG
    assert markers["Sell to open"]["color"] == charts._SHORT
    assert markers["Buy to close"]["color"] == markers["Sell to close"]["color"] == charts._EXIT
    assert [m["legend"] for m in spec["markers"]] == [
        "Long entry",
        "Exit",
        "Short entry",
        "Exit",
    ]
    assert {m["placement"] for label, m in markers.items() if label.startswith("Buy")} == {
        "belowBar"
    }
    assert {m["placement"] for label, m in markers.items() if label.startswith("Sell")} == {
        "aboveBar"
    }
    assert [marker["price"] for marker in spec["markers"]] == [1.0, 1.2, 1.4, 1.6]


def test_a_fill_is_written_on_the_chart_as_its_side_and_size() -> None:
    events = pd.DataFrame(
        {
            "ts": [NOW, NOW + pd.Timedelta(minutes=1), NOW + pd.Timedelta(minutes=2)],
            "price": [1.0, 1.2, 1.4],
            "event_type": ["open", "close", "close"],
            "side": ["long", "long", "short"],
            "fill_quantity": [1.0, 0.25, 1234.5],
            "realized_pnl": [0.0, 5.0, 1.0],
            "net_return": [np.nan, 1.5, 0.1],
            "reason": [None, None, None],
        }
    )

    spec = charts.candles_with_markers(_bars(2), queries.fill_markers(events))

    assert [m["text"] for m in spec["markers"]] == ["Long 1", "Close 0.25", "Close 1,234.5"]
    # Signals carry no quantity, so they have no text.
    signals = pd.DataFrame({"ts": [NOW], "price": [1.0], "label": ["Entry signal"]})
    assert "text" not in charts.candles_with_markers(_bars(2), signals)["markers"][0]


def test_the_chart_draws_the_placement_it_is_given_at_a_small_size() -> None:
    script = (FRONTEND / "chart.js").read_text(encoding="utf-8")

    assert "position: marker.placement" in script
    assert "size: marker.quantity !== undefined ? 0.5 : 1" in script
    assert "text: visible[index] ? text" in script
    assert "createPriceLine" in script and "LWC.LineStyle.Dashed" in script


def test_marker_text_is_drawn_only_where_it_fits_and_the_position_title_never() -> None:
    script = (FRONTEND / "chart.js").read_text(encoding="utf-8")

    assert 'text: marker.text ?? ""' in script and "text.length * CHAR_WIDTH <= room" in script
    # No text at all on narrow bars, where it would run into the neighbouring candles.
    assert "const MIN_TEXT_SPACING = 20" in script and "spacing < MIN_TEXT_SPACING" in script
    # Only neighbours are compared, and the series is touched only when the drawn texts change.
    assert "index - 1, index + 1" in script and "if (key === shown) return;" in script
    # The text is placed again when the view moves or the plot is resized.
    assert "subscribeVisibleLogicalRangeChange(() => {\n      placeMarkers();" in script
    assert (
        "new ResizeObserver(() => {" in script and "placeMarkers();\n  }).observe(plot);" in script
    )
    # The open position's label, with its unrealized P&L, is in the legend and never a price-line
    # title, so it cannot cover a marker near the latest bars.
    assert "title:" not in script.split("function setPosition")[1].split("function build")[0]
    assert "if (position) {" in script


def test_an_open_position_is_a_labelled_line_at_its_entry_price() -> None:
    bars = _bars(300)
    entered = bars["ts"].iloc[40]
    no_fills = pd.DataFrame(columns=["ts", "price", "label"])

    gain = charts.open_position("long", 1.0, 40640.0, 25.5, entered)
    loss = charts.open_position("short", 0.25, 2646.15, -1234.0, entered)
    unknown = charts.open_position("long", 2.0, 100.0, float("nan"), entered)

    assert gain["label"] == "Long 1 @ 40,640 \u00b7 P&L +25.50"
    assert loss["label"] == "Short 0.25 @ 2,646.15 \u00b7 P&L -1,234.00"
    assert unknown["label"] == "Long 2 @ 100"
    assert len({gain["color"], loss["color"], unknown["color"]}) == 3
    spec = charts.candles_with_markers(bars, no_fills, position=gain)
    json.dumps(spec, allow_nan=False)
    assert spec["position"] == gain and spec["position"]["price"] == 40640.0
    # The view opens from the bar the position was entered on, 260 bars back.
    entry_bar = spec["series"][0]["data"][40][0]
    assert spec["focus_from"] == entry_bar
    assert charts.candles_with_markers(bars, no_fills)["focus_from"] is None
    assert charts.candles_with_markers(bars, no_fills)["position"] is None


def test_a_fill_marker_carries_what_its_tooltip_shows() -> None:
    bars = _bars(3)
    fill_at = bars["ts"][1] + pd.Timedelta(minutes=20)
    events = pd.DataFrame(
        {
            "ts": [fill_at, fill_at + pd.Timedelta(minutes=5)],
            "price": [101.0, 102.5],
            "event_type": ["open", "close"],
            "side": ["long", "long"],
            "fill_quantity": [0.25, 0.25],
            "realized_pnl": [0.0, 12.5],
            "net_return": [np.nan, 1.25],
            "reason": [None, "Take profit"],
        }
    )

    spec = charts.candles_with_markers(bars, queries.fill_markers(events))
    json.dumps(spec, allow_nan=False)
    opened, closed = spec["markers"]

    bar_time = int(bars["ts"][1].timestamp())
    assert opened["time"] == closed["time"] == bar_time
    # The tooltip names the fill's own time, not the bar's.
    assert opened["at"] == bar_time + 20 * 60
    assert (opened["quantity"], closed["quantity"]) == (0.25, 0.25)
    assert not {"pnl", "net_return", "reason"} & opened.keys()
    assert (closed["pnl"], closed["net_return"], closed["reason"]) == (12.5, 1.25, "Take profit")


def test_a_fill_marker_leaves_out_numbers_that_are_not_finite() -> None:
    bars = _bars(3)
    events = pd.DataFrame(
        {
            "ts": [bars["ts"][1]],
            "price": [102.5],
            "event_type": ["close"],
            "side": ["long"],
            "fill_quantity": [np.nan],
            "realized_pnl": [np.inf],
            "net_return": [-np.inf],
            "reason": [None],
        }
    )

    spec = charts.candles_with_markers(bars, queries.fill_markers(events))

    json.dumps(spec, allow_nan=False)
    assert not {"quantity", "pnl", "net_return"} & spec["markers"][0].keys()


def test_a_chart_can_open_on_every_bar_loaded() -> None:
    no_fills = pd.DataFrame(columns=["ts", "price", "label"])

    assert charts.candles_with_markers(_bars(500), no_fills, fit_all=True)["fit_all"]


def test_a_marker_sits_on_the_bar_that_holds_its_time() -> None:
    bars = _bars(3)
    markers = pd.DataFrame(
        {
            "ts": [NOW + pd.Timedelta(minutes=10), bars["ts"][0] - pd.Timedelta(minutes=1)],
            "price": [105.0, 99.0],
            "label": ["Entry signal", "Entry signal"],
        }
    )

    spec = charts.candles_with_markers(bars, markers)

    assert [(m["time"], m["price"]) for m in spec["markers"]] == [(int(NOW.timestamp()), 105.0)]


def test_a_candle_chart_opens_on_its_newest_bars_and_a_curve_on_the_whole_run() -> None:
    bars = _bars(500)
    no_fills = pd.DataFrame(columns=["ts", "price", "label"])

    candles = charts.candles_with_markers(bars, no_fills)

    assert not candles["fit_all"]
    assert candles["recent"] == charts.RECENT_POINTS < len(candles["series"][0]["data"])
    assert candles["series"][0]["data"][-1] == [int(NOW.timestamp()), 110.0, 111.0, 109.0, 110.0]
    curve = queries.with_drawdown(bars.assign(equity=bars["close"]))
    assert charts.equity_and_drawdown(curve)["fit_all"]


def test_specs_are_strict_json_with_missing_values_left_out() -> None:
    frame = pd.DataFrame(
        {"ts": pd.date_range(end=NOW, periods=3, freq="h"), "mean": [np.nan, 0.01, -0.02]}
    )

    spec = charts.lines(frame, {"mean": "Rolling mean"}, percent=True)
    json.dumps(spec, allow_nan=False)

    assert spec["series"][0]["data"] == [
        [int((NOW - pd.Timedelta(hours=1)).timestamp()), 1.0],
        [int(NOW.timestamp()), -2.0],
    ]
    assert spec["series"][0]["percent"]


def test_several_lines_leave_the_latest_values_to_the_readout() -> None:
    frame = pd.DataFrame({"ts": [NOW], "gross": [0.5], "net": [0.5]})
    several = charts.lines(frame, {"gross": "Gross", "net": "Net"}, percent=True)["series"]
    assert [series["latest"] for series in several] == [False, False]
    assert charts.lines(frame, {"net": "Net"})["series"][0]["latest"]
    script = (FRONTEND / "chart.js").read_text(encoding="utf-8")
    assert "lastValueVisible: series.latest !== false" in script


def test_the_chart_library_ships_pinned_with_its_license_and_no_network_load() -> None:
    page = (FRONTEND / "index.html").read_text(encoding="utf-8")
    scripts = re.findall(r'<script src="([^"]+)"', page)

    assert scripts and not [src for src in scripts if "//" in src]
    for src in scripts:
        assert (FRONTEND / src).is_file()
    library = next(src for src in scripts if src.startswith("vendor/"))
    assert "Lightweight Charts™ v5.2.1" in (FRONTEND / library).read_text(encoding="utf-8")[:300]
    assert "TradingView" in (FRONTEND / "vendor" / "NOTICE").read_text(encoding="utf-8")
    assert "Apache License" in (FRONTEND / "vendor" / "LICENSE").read_text(encoding="utf-8")


def test_candles_rise_green_and_fall_red_at_full_strength() -> None:
    (candle,) = charts.candles_with_markers(
        _bars(2), pd.DataFrame(columns=["ts", "price", "label"])
    )["series"]

    for color, channel in ((candle["up"], 1), (candle["down"], 0)):
        assert re.fullmatch(r"#[0-9a-f]{6}", color)
        rgb = [int(color[i : i + 2], 16) for i in (1, 3, 5)]
        assert rgb[channel] == max(rgb) and rgb[channel] - sorted(rgb)[1] > 60


def test_chart_times_read_as_wall_clock_in_the_configured_zone(monkeypatch) -> None:
    from librae.console import tz

    monkeypatch.setattr(tz, "NAME", "Asia/Taipei")
    frame = pd.DataFrame({"ts": [NOW], "value": [1.0]})

    spec = charts.lines(frame, {"value": "Value"})

    eight_hours = 8 * 3600
    assert spec["series"][0]["data"] == [[int(NOW.timestamp()) + eight_hours, 1.0]]
    assert spec["timezone"] == "Asia/Taipei"


def test_a_curve_at_zero_is_labelled_with_two_decimals() -> None:
    script = (FRONTEND / "chart.js").read_text(encoding="utf-8")
    assert "if (last >= 10 || last === 0) return 2;" in script


def test_a_repeated_clock_hour_is_drawn_once(monkeypatch) -> None:
    from librae.console import tz

    monkeypatch.setattr(tz, "NAME", "America/New_York")
    # Daylight saving ends 2026-11-01 at 06:00 UTC; 01:30 local happens twice.
    times = pd.to_datetime(["2026-11-01 05:30", "2026-11-01 06:30", "2026-11-01 07:30"], utc=True)
    frame = pd.DataFrame({"ts": times, "value": [1.0, 2.0, 3.0]})

    data = charts.lines(frame, {"value": "Value"})["series"][0]["data"]

    assert [value for _, value in data] == [1.0, 3.0]
    assert data[0][0] < data[1][0]


def test_a_position_stored_without_an_entry_time_is_drawn_without_moving_the_view() -> None:
    no_fills = pd.DataFrame(columns=["ts", "price", "label"])

    line = charts.open_position("long", 1.0, 100.0, 5.0, pd.NaT)
    spec = charts.candles_with_markers(_bars(300), no_fills, position=line)

    json.dumps(spec, allow_nan=False)
    assert line["at"] is None and spec["focus_from"] is None
    assert spec["position"]["label"] == "Long 1 @ 100 · P&L +5.00"


def _trades(*rows: tuple[str, str, str, float]) -> pd.DataFrame:
    """Fill markers from ``(time, event_type, side, quantity)`` rows."""
    times, kinds, sides, quantities = zip(*rows, strict=True)
    events = pd.DataFrame(
        {
            "ts": pd.to_datetime(times, utc=True),
            "price": 100.0,
            "event_type": kinds,
            "side": sides,
            "fill_quantity": quantities,
            "realized_pnl": 0.0,
            "net_return": np.nan,
            "reason": None,
        }
    )
    return queries.fill_markers(events)


def _days(count: int) -> pd.DataFrame:
    times = pd.date_range("2026-07-01", periods=count, freq="D", tz="UTC")
    close = np.linspace(100.0, 110.0, count)
    return pd.DataFrame(
        {"ts": times, "open": close, "high": close + 1, "low": close - 1, "close": close}
    )


def _runs(spec: dict) -> list[list[int]]:
    """The held runs as ``[first day, last day, side]`` counted from the first bar."""
    start = _days(1)["ts"].iloc[0].value // 10**9
    return [
        [(a - start) // 86400, (b - start) // 86400, side] for a, b, side in spec["held"]["runs"]
    ]


def test_fills_use_hues_the_candles_do_not_and_leave_the_candles_alone() -> None:
    fills = _trades(("2026-07-02", "open", "long", 1.0), ("2026-07-03", "close", "long", 1.0))
    drawn = charts.candles_with_markers(_days(5), fills)
    plain = charts.candles_with_markers(_days(5), fills.iloc[0:0])

    assert charts._LONG == "#0072b2" and charts._SHORT == "#cc7a00" and charts._EXIT == "#6b7280"
    assert plain["held"] is None
    for spec in (drawn, plain):
        assert [spec["series"][0]["up"], spec["series"][0]["down"]] == ["#16a34a", "#dc2626"]
    colors = {marker["color"] for marker in drawn["markers"]}
    assert not colors & {"#16a34a", "#dc2626"}


def test_a_held_position_is_one_run_from_its_entry_bar_through_its_exit_bar() -> None:
    fills = _trades(
        ("2026-07-02 09:00", "open", "long", 1.0),
        ("2026-07-03 09:00", "close", "long", 1.0),  # a one-day hold: two bars
        ("2026-07-05 09:00", "open", "short", 2.0),
        ("2026-07-06 09:00", "close", "short", 1.0),
        ("2026-07-07 09:00", "close", "short", 1.0),
        ("2026-07-09 09:00", "open", "long", 1.0),
        ("2026-07-09 15:00", "close", "long", 1.0),  # opened and closed within one bar
    )

    spec = charts.candles_with_markers(_days(10), fills)

    assert _runs(spec) == [[1, 2, 1], [4, 6, -1], [8, 8, 1]]
    assert spec["held"]["long"]["color"] != spec["held"]["short"]["color"]


def test_a_position_opened_before_the_chart_starts_is_held_from_its_first_bar() -> None:
    fills = _trades(
        ("2026-06-20", "open", "short", 1.0),
        ("2026-07-03", "close", "short", 1.0),
        ("2026-06-01", "open", "long", 1.0),
        ("2026-06-10", "close", "long", 1.0),
    )

    spec = charts.candles_with_markers(_days(6), fills)

    assert _runs(spec) == [[0, 2, -1]]
    # Their own markers lie before the first bar and are not placed.
    assert [m["label"] for m in spec["markers"]] == ["Buy to close"]


def test_nothing_is_held_when_a_fill_has_no_quantity() -> None:
    fills = _trades(("2026-07-02", "open", "long", np.nan), ("2026-07-03", "close", "long", 1.0))

    assert charts.candles_with_markers(_days(5), fills)["held"] is None


def test_fill_markers_are_hidden_when_bars_are_too_narrow_and_the_ribbon_stays() -> None:
    script = (FRONTEND / "chart.js").read_text(encoding="utf-8")

    assert "const MIN_MARKER_SPACING" in script
    assert "tight && placed.some(({ fill }) => fill)" in script
    assert ".filter(({ fill }) => !(fillsHidden && fill))" in script
    # The tooltip lists no hidden fill; the ribbon is set whatever the spacing, and as a series
    # primitive it takes no part in the price axis's fit.
    assert "found.filter((marker) => !isFill(marker))" in script
    assert "attachPrimitive(ribbon)" in script
    assert "{ autoScale: false }" in script


def _curve_without(*days: str) -> pd.DataFrame:
    """Hourly equity from 2026-02-25 to 2026-03-01, with the given whole days missing."""
    times = pd.date_range("2026-02-25", "2026-03-01 23:00", freq="h", tz="UTC")
    times = times[~times.strftime("%Y-%m-%d").isin(days)]
    return queries.with_drawdown(
        pd.DataFrame({"ts": times, "equity": np.linspace(1e5, 1.1e5, len(times))})
    )


def _second(stamp: str) -> int:
    return int(pd.Timestamp(stamp, tz="UTC").timestamp())


def test_a_gap_is_a_band_between_the_equity_points_around_it() -> None:
    curve = _curve_without("2026-02-27")
    gaps = [("2026-02-27", "2026-02-27 Regular hours TXR1")]

    bands = charts.equity_and_drawdown(curve, gaps)["gaps"]["bands"]

    assert bands == [
        [
            _second("2026-02-26 23:00"),
            _second("2026-02-28 00:00"),
            ["2026-02-27 Regular hours TXR1"],
        ]
    ]


def test_gaps_with_the_same_points_around_them_share_one_band() -> None:
    curve = _curve_without("2026-02-27", "2026-02-28")
    gaps = [
        ("2026-02-27", "2026-02-27 Regular hours TXR1"),
        ("2026-02-28", "2026-02-28 Regular hours TXR1"),
    ]

    (band,) = charts.equity_and_drawdown(curve, gaps)["gaps"]["bands"]

    assert band[2] == ["2026-02-27 Regular hours TXR1", "2026-02-28 Regular hours TXR1"]


def test_a_gap_outside_the_curve_has_no_band() -> None:
    curve = _curve_without()

    spec = charts.equity_and_drawdown(curve, [("2026-02-20", "x"), ("2026-03-05", "y")])

    assert spec["gaps"]["bands"] == []


def test_the_gap_note_travels_with_the_bands_and_a_curve_without_gaps_has_none() -> None:
    curve = _curve_without("2026-02-27")

    spec = charts.equity_and_drawdown(curve, [("2026-02-27", "x")])
    json.dumps(spec, allow_nan=False)

    assert spec["gaps"]["note"] == queries.DATA_GAP_NOTE
    assert charts.equity_and_drawdown(curve)["gaps"]["bands"] == []


@pytest.mark.parametrize("day", ["", "not a date", "NaT", None])
def test_a_malformed_gap_date_is_skipped_not_drawn(day: object) -> None:
    curve = _curve_without("2026-02-27")

    spec = charts.equity_and_drawdown(curve, [(day, "x"), ("2026-02-27", "kept")])

    assert [band[2] for band in spec["gaps"]["bands"]] == [["kept"]]


def test_a_zoomable_chart_asks_for_its_view_and_keeps_it_on_new_bars(monkeypatch) -> None:
    from librae.console import tz

    script = (FRONTEND / "chart.js").read_text(encoding="utf-8")
    # The view is never sent twice the same, and only after the reader stops zooming.
    assert (
        "if (key === lastSent) return;" in script
        and "setTimeout(askIfNeeded, ASK_DELAY_MS)" in script
    )
    # It asks past the bars' ends where the series goes on, or below the finer-bars length.
    assert "isCoarse(view)" in script and "start === null || first > start" in script
    # New bars keep the view on the same times, and where it opens is not a rebuild.
    assert "showTimes(view);" in script
    assert "spec.focus_from," not in script.split("const nextLayout")[1].split("]);")[0]

    spec = charts.zoomable(
        {}, "H1", (NOW - pd.Timedelta(days=3), None), finer_below=600, request=None
    )
    assert spec["lazy"] == {
        "step": 3600,
        "bounds": [int(charts._seconds(pd.Series([NOW - pd.Timedelta(days=3)])).iloc[0]), None],
        "finer_below": 600,
        "request": None,
    }
    # What the chart sends is wall-clock in the display zone; it comes back as UTC.
    monkeypatch.setattr(tz, "NAME", "Asia/Taipei")
    sent = charts._seconds(pd.Series([NOW, NOW + pd.Timedelta(hours=5)]))
    view = charts.requested_view({"from": int(sent.iloc[0]), "to": int(sent.iloc[1])})
    assert view == (NOW.floor("s"), (NOW + pd.Timedelta(hours=5)).floor("s"))
    assert charts.requested_view(None) is None
    assert charts.requested_view({"from": 5, "to": 1}) is None
    assert charts.requested_view({"from": "x"}) is None


def _drawn(*steps: tuple[str, object]) -> dict:
    """What the chart script does for these steps, as ``chart_harness.js`` prints it."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs node")
    done = subprocess.run(
        [node, str(Path(__file__).with_name("chart_harness.js")), str(FRONTEND / "chart.js")],
        input=json.dumps(steps),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout)


def _played(*steps: tuple[str, object]) -> tuple[list[dict], list[list[float]]]:
    """What the chart script sends for these steps, and the bars in view after each."""
    done = _drawn(*steps)
    return done["sent"], done["ranges"]


def _hours(first: str, count: int) -> pd.DataFrame:
    ts = pd.date_range(first, periods=count, freq="h", tz="UTC")
    return pd.DataFrame({"ts": ts, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5})


BOUNDS = (pd.Timestamp("2026-01-01", tz="UTC"), pd.Timestamp("2026-12-01", tz="UTC"))


def test_the_fills_chart_sends_only_the_span_in_view() -> None:
    no_fills = pd.DataFrame(columns=["ts", "price", "label"])
    spec = charts.candles_with_markers(_hours("2026-03-02", 100), no_fills)
    spec = charts.zoomable(spec, "H1", BOUNDS, finer_below=None, request=None)

    start = _second("2026-03-02")
    for first, asks in ((-10, True), (15, True), (25, False)):
        # It asks once less than half a view is loaded on a side, before any place is empty.
        sent, _ = _played(("render", spec), ("view", [first, first + 40]), ("click", None))
        asked = {"from": start + first * 3600, "to": start + (first + 40) * 3600}
        assert sent == ([asked] if asks else [])


def _signals_spec(bars: pd.DataFrame, request: dict | None = None) -> dict:
    fired = pd.DatetimeIndex(bars["ts"].iloc[[-30, -20]])
    spec = charts.price_and_signals(bars, fired, fired[-1], window=None, breaks=[])
    opens = (bars["ts"].iloc[-40], bars["ts"].iloc[-1])
    length = pd.Timedelta(days=1000)
    return charts.zoomable(
        spec, "H1", BOUNDS, finer_below=None, request=request, opens=opens, longest=length
    )


def test_the_signal_chart_keeps_its_bars_in_view_when_those_before_a_weekend_load() -> None:
    monday = _hours("2026-03-02", 120)
    friday = pd.concat([_hours("2026-02-24", 96), monday], ignore_index=True)
    opened = _signals_spec(monday)

    # It opens on the bars it is told to, asks for nothing until the reader moves it, and then
    # says how long the bars in view are.
    sent, ranges = _played(("render", opened), ("render", opened), ("view", [-10, 30]))
    assert ranges[:2] == [[79.5, 119.5]] * 2
    start = _second("2026-03-02")
    request = {"from": start - 10 * 3600, "to": start + 30 * 3600, "length": 40 * 3600}
    assert sent == [request]
    assert charts.requested_length(request) == pd.Timedelta(hours=40)

    # The ten empty places take the last ten bars before the weekend; what was in view stays.
    answer = _signals_spec(friday, request)
    sent, ranges = _played(("render", opened), ("view", [-10, 30]), ("render", answer))
    assert ranges[-1] == [86, 126] and sent == [request]


def test_the_signal_chart_asks_for_more_before_the_reader_reaches_the_end_of_it() -> None:
    bars = _hours("2026-03-02", 400)
    first = _second("2026-03-02")

    def span(at: int) -> dict:
        return {"from": first + at * 3600, "to": first + (at + 40) * 3600, "length": 40 * 3600}

    opened = _signals_spec(bars)
    # Two views of bars on either side are enough.
    assert _played(("render", opened), ("view", [80, 120]))[0] == []
    # One ask is on its way at a time, however far the drag goes on; the chart looks again at
    # where the reader is once it is answered.
    drag = [("view", [at, at + 40]) for at in (70, 60, 50, 20)]
    sent, _ = _played(("render", opened), *drag)
    assert sent == [span(70)]
    sent, _ = _played(("render", opened), *drag, ("render", _signals_spec(bars, span(70))))
    assert sent == [span(70), span(20)]


def test_bars_that_arrive_during_a_drag_are_drawn_once_it_ends() -> None:
    opened = _signals_spec(_hours("2026-03-02", 100))
    longer = _signals_spec(_hours("2026-02-20", 340))
    _, ranges = _played(
        ("render", opened),
        ("press", None),
        ("view", [0, 40]),
        ("render", longer),
        ("view", [-5, 35]),
        ("release", None),
    )
    assert ranges[3:] == [[0, 40], [-5, 35], [235, 275]]


def test_the_signal_chart_goes_back_to_where_it_opened() -> None:
    opened = _signals_spec(_hours("2026-03-02", 120))
    sent, ranges = _played(("render", opened), ("view", [60, 100]), ("button", "latest"))
    assert ranges[0] == ranges[-1] == [79.5, 119.5] and sent == [sent[0]]

    # Dragged so far that its bars are no longer loaded, it asks for them.
    earlier = _signals_spec(_hours("2026-02-01", 100))
    lazy = opened["lazy"] | {"request": None}
    away = earlier | {"lazy": lazy}
    first, last = lazy["opens"]
    sent, _ = _played(("render", opened), ("render", away), ("button", "latest"))
    assert (sent[-1]["from"], sent[-1]["to"]) == (first, last)
    answer = opened | {"lazy": lazy | {"request": sent[-1]}}
    _, ranges = _played(
        ("render", opened), ("render", away), ("button", "latest"), ("render", answer)
    )
    assert ranges[-1] == [80, 119]


def test_a_few_candles_are_not_drawn_as_blocks() -> None:
    no_fills = pd.DataFrame(columns=["ts", "price", "label"])
    candles = charts.candles_with_markers(_hours("2026-03-02", 5), no_fills)
    assert _drawn(("render", candles))["options"]["timeScale"]["maxBarSpacing"] == 40
    # A curve is as wide as its chart, however few its points.
    curve = charts.lines(pd.DataFrame({"ts": [NOW], "pnl": [1.0]}), {"pnl": "P&L"})
    assert "maxBarSpacing" not in _drawn(("render", curve))["options"]["timeScale"]


@pytest.mark.parametrize(
    ("values", "latest"),
    [
        ([0.0, 12_500.25], "12,500"),
        ([-4_000.0, 35.5], "36"),
        ([0.0, 35.5], "35.50"),
        ([0.0], "0.00"),
    ],
)
def test_a_curve_of_thousands_is_labelled_without_cents(values, latest) -> None:
    ts = pd.date_range(NOW, periods=len(values), freq="D")
    curve = charts.lines(pd.DataFrame({"ts": ts, "pnl": values}), {"pnl": "P&L"})
    assert f"P&L <b>{latest}</b>" in _drawn(("render", curve))["readout"]


def test_the_lines_on_the_deployment_chart_are_in_its_legend_once() -> None:
    times = pd.date_range(NOW, periods=4, freq="D")
    spec = charts.lines(pd.DataFrame({"ts": times, "pnl": 1.0}), {"pnl": "P&L"})
    kinds = ("Settings change", "Version update", "Version update")
    spec["boundaries"] = [
        {"time": at, "kind": kind, "color": "#33454f", "width": 1, "lines": []}
        for (at, _), kind in zip(spec["series"][0]["data"], kinds, strict=False)
    ]
    legend = _drawn(("render", spec))["legend"]
    assert legend.count("Settings change") == legend.count("Version update") == 1


def test_a_click_on_a_signals_mark_sends_its_time_and_the_span_last_asked_for() -> None:
    opened = _signals_spec(_hours("2026-03-02", 100))
    other, chosen = (mark["pick"] for mark in opened["markers"])
    assert "chosen" in opened["markers"][1] and "chosen" not in opened["markers"][0]

    sent, ranges = _played(("render", opened), ("click", None), ("click", str(other)))
    assert sent == [{"pick": other}] and ranges[0] == ranges[-1]
    assert charts.requested_view(sent[0]) is None
    assert charts.picked_signal(sent[0]) == pd.Timestamp(other, unit="s", tz="UTC")

    sent, _ = _played(("render", opened), ("view", [-10, 30]), ("click", str(chosen)))
    assert sent == [sent[0], sent[0] | {"pick": chosen}] and "pick" not in sent[0]


@pytest.mark.parametrize("value", [None, {}, {"pick": "x", "length": "x"}, {"length": -5}])
def test_a_value_the_signal_chart_did_not_send_is_ignored(value: object) -> None:
    assert charts.picked_signal(value) is None and charts.requested_length(value) is None


def _values_spec(goes_on: bool) -> tuple[dict, pd.DataFrame]:
    """A chart whose signals, on every tenth of its bars, have values in a pane of their own."""
    bars = _hours("2026-03-02", 100)
    fired = pd.DatetimeIndex(bars["ts"].iloc[::10])
    worth = pd.Series(np.arange(10) + 0.5, fired)
    bars["value"] = worth.reindex(bars["ts"]).to_numpy()
    bars["value_at"] = pd.Series(fired, fired).reindex(bars["ts"]).to_numpy()
    spec = charts.price_and_signals(
        *(bars, fired, fired[4]),
        window=None,
        breaks=[],
        values=("Value", goes_on),
    )
    opens = (bars["ts"].iloc[0], bars["ts"].iloc[-1])
    return charts.zoomable(spec, "H1", BOUNDS, finer_below=None, request=None, opens=opens), bars


@pytest.mark.parametrize(("goes_on", "kind"), [(True, "line"), (False, "histogram")])
def test_values_have_a_pane_below_the_price_and_only_the_chosen_signal_a_mark(
    goes_on, kind
) -> None:
    spec, bars = _values_spec(goes_on)
    price, values = spec["series"]
    assert price["pane"] == 0 and (values["type"], values["pane"]) == (kind, 1)
    assert [row[1] for row in values["data"]] == [n + 0.5 for n in range(10)]
    (mark,) = spec["markers"]
    chosen = int(bars["ts"].iloc[40].timestamp())
    assert (mark["time"], mark["pick"]) == (chosen, chosen) and mark["chosen"]
    assert spec["joined"]["time"] == chosen
    # The price keeps most of a height that does not change with the pane.
    assert spec["height"] == charts.PRICE_HEIGHT and spec["pane_heights"][1] * 3 < spec["height"]


def test_a_click_anywhere_picks_the_signal_nearest_to_it_where_values_have_a_pane() -> None:
    spec, bars = _values_spec(goes_on=False)
    for at, nearest in ((23, 20), (27, 30), (99, 90)):
        sent, _ = _played(("render", spec), ("at", int(bars["ts"].iloc[at].timestamp())))
        assert sent == [{"pick": int(bars["ts"].iloc[nearest].timestamp())}]
    # Where they have none, only a mark is one.
    marked = _signals_spec(bars)
    assert _played(("render", marked), ("at", _second("2026-03-02")))[0] == []


def test_a_candle_with_several_signals_gets_one_mark() -> None:
    bars = queries.candles(_hours("2026-03-02", 100), "H4")
    fired = pd.date_range("2026-03-03 00:00", periods=3, freq="h", tz="UTC")
    spec = charts.price_and_signals(bars, fired, fired[1], window=None, breaks=[])
    (mark,) = spec["markers"]
    assert (mark["shape"], mark["placement"]) == ("arrowUp", "belowBar")
    assert mark["time"] == _second("2026-03-03") and mark["pick"] == fired[1].timestamp()


def test_an_average_is_drawn_in_the_form_asked_for_without_the_steps_that_have_none() -> None:
    steps = [1, 2, 3, 4, 5]
    ratio = pd.Series([np.nan, 2.0, 1.7, 1.6, 1.5], index=steps)
    error = pd.Series([np.nan, 0.6, 0.5, np.nan, 0.4], index=steps)
    usual = pd.Series([1.0, 1.1], index=[1, 5])
    times = [f"{n} h" for n in steps]
    how = {"form": ".2f", "times": times, "more": ["", "<br>two", "", "", "<br>five"]}
    ends = (ratio - error, ratio + error)
    fig = charts.signal_path(ratio, ends, usual, **how)
    shade, dashed, line = fig.data
    assert list(line.x) == [2, 3, 4, 5]
    # Nothing is shaded where there is no range, nor from one side of that to the other.
    assert list(shade.x) == [2, 3, 3, 2, None, 5, 5]
    assert [y for y in shade.y if y] == pytest.approx([2.6, 2.2, 1.2, 1.4, 1.9, 1.1])
    assert dashed.line.dash == "dash" and list(dashed.y) == [1.0, 1.1]
    assert list(line.customdata[0]) == ["2 bars (2 h)", "<br>two"]
    assert list(line.customdata[3]) == ["5 bars (5 h)", "<br>five"]
    assert list(dashed.customdata[1]) == ["5 bars (5 h)", ""]
    assert "%{y:.2f}" in line.hovertemplate and fig.layout.yaxis.tickformat == ".2f"
    # The axis holds the shade and the dashed line, not zero, and every step.
    low, high = fig.layout.yaxis.range
    assert 0.5 < low < 1.0 and high > 2.6
    assert list(fig.layout.xaxis.range) == [1, 5]
    # It ends in a dot, filled only where the difference there is clear.
    dots = [
        charts.signal_path(ratio, ends, usual, **how, clear=clear).data[-1]
        for clear in (True, False)
    ]
    assert [(*dot.x, *dot.y) for dot in dots] == [(5, 1.5)] * 2
    assert [dot.marker.color for dot in dots] == [line.line.color, "#ffffff"]


@pytest.mark.parametrize(
    ("last", "ticks"),
    [
        (1, [1]),
        (2, [1, 2]),
        (7, [1, 3, 5, 7]),
        (11, [1, 5, 8, 11]),
        (24, [1, 6, 12, 18, 24]),
        (840, [1, 210, 420, 630, 840]),
    ],
)
def test_the_bars_after_a_signal_are_marked_evenly_back_from_the_last(last, ticks) -> None:
    line = pd.Series(1.0, index=range(1, last + 1))
    fig = charts.signal_path(
        line, (line, line), line, form=".2f", times=[""] * last, more=[""] * last
    )
    assert list(fig.layout.xaxis.tickvals) == ticks


_QUARTERS = pd.DataFrame(
    {
        "difference": [0.01, np.nan, -0.02],
        "error": [0.03, np.nan, 0.01],
        "count": [40, 3, 50],
        "clear": [False, False, True],
        "likely": ["-2.000% to +4.000%", "–", "-3.000% to -1.000%"],
    },
    index=["2024 Q1", "2024 Q2", "2024 Q3"],
)


def test_the_periods_bars_show_their_interval_and_say_which_had_too_few() -> None:
    fig = charts.signal_periods(_QUARTERS, decimals=3)
    bars, edges, ranges = fig.data
    assert list(bars.y)[::2] == [0.01, -0.02] and list(bars.x) == list(_QUARTERS.index)
    assert list(ranges.x) == ["2024 Q1", "2024 Q3"]
    assert list(ranges.error_y.array) == [0.03, 0.01]
    # A dark bar has a pale edge around its thin line, which would not show on it.
    assert list(edges.x) == ["2024 Q3"] and edges.error_y.thickness > ranges.error_y.thickness
    # What cannot be told from zero is paler than what can, and hovering gives the range.
    pale, _, dark = bars.marker.color
    assert pale.endswith(", 0.25)") and dark.startswith("#")
    assert [row[0] for row in bars.customdata] == list(_QUARTERS["likely"])
    assert "±" not in bars.hovertemplate
    assert [note.x for note in fig.layout.annotations if note.text == "Too few"] == ["2024 Q2"]
    low, high = fig.layout.yaxis.range
    assert low < -0.03 and high > 0.04
    assert list(fig.layout.xaxis.tickvals) == list(_QUARTERS.index)
    # Where there are many, some are named, evenly and from the first.
    years = _QUARTERS.iloc[[0] * 29].set_axis([str(year) for year in range(1998, 2027)])
    named = charts.signal_periods(years, decimals=3).layout.xaxis.tickvals
    assert list(named) == ["1998", "2002", "2006", "2010", "2014", "2018", "2022", "2026"]


def test_groups_of_a_size_start_at_zero_and_have_no_plus() -> None:
    levels = pd.DataFrame(
        {
            "average": [0.02, 0.03],
            "error": [0.001, 0.002],
            "clear": [False, True],
            "likely": ["-0.10% to +0.10%", "+0.80% to +1.20%"],
        },
        index=["Lowest", "Highest"],
    )
    sizes = charts.strength_levels(levels, 0.02, decimals=2, signed=False)
    assert sizes.layout.yaxis.range[0] == 0 and "%{y:.2%}" in sizes.data[0].hovertemplate
    # A bar whose range is not known is still drawn to its height, up or down.
    unknown = levels.assign(average=[0.09, 0.03], error=[np.nan, 0.002])
    assert charts.strength_levels(unknown, 0.02, decimals=2).layout.yaxis.range[1] > 0.09
    unknown["average"] *= -1
    assert charts.strength_levels(unknown, 0.02, decimals=2).layout.yaxis.range[0] < -0.09
    changes = charts.strength_levels(levels.assign(average=[-0.02, 0.03]), 0.02, decimals=2)
    assert changes.layout.yaxis.range[0] < -0.021
    assert "%{y:+.2%}" in changes.data[0].hovertemplate


def test_a_distribution_names_its_bars_and_outline_and_marks_what_lies_beyond() -> None:
    draws = np.random.default_rng(1)
    signals, usual = np.r_[draws.normal(0, 0.01, 500), 0.5], draws.normal(0, 0.01, 2_000)
    shares = distribution(signals, usual)
    fig = charts.signal_distribution(shares, compared=True)
    bars, outline, hollow = fig.data
    assert list(bars.y) == list(shares["signals"])
    # The legend's marks look as the chart does: filled bars and an outline of one colour.
    named = [each for each in fig.data if each.showlegend is not False]
    assert [each.name for each in named] == ["With signal", "All bars"]
    assert hollow.marker.line.color == outline.line.color
    assert fig.layout.showlegend and fig.layout.yaxis.domain is None
    notes = [each.text for each in fig.layout.annotations]
    assert sum("or higher" in note for note in notes) == 1
    # Wider than its bar, it stands on the tallest of the last quarter.
    note = next(each for each in fig.layout.annotations if "or higher" in each.text)
    assert len(shares) == 15
    assert note.y == shares[["signals", "usual"]].iloc[-4:].max(axis=None)
    assert not any("or lower" in note for note in notes)

    alone = charts.signal_distribution(distribution(signals, usual[:0]), compared=False)
    assert [each.name for each in alone.data] == ["With signal"]


def test_exposure_lines_that_coincide_are_one_line_that_names_them_all() -> None:
    def drawn(gross: list[float], net: list[float], largest: list[float]) -> list[str]:
        ts = pd.date_range("2026-03-01", periods=len(gross), freq="h", tz="UTC")
        frame = pd.DataFrame(
            {"ts": ts, "gross_exposure": gross, "net_exposure": net, "concentration": largest}
        )
        spec = charts.exposure(frame)
        return [] if spec is None else [series["name"] for series in spec["series"]]

    assert drawn([0.0, 0.5], [0.0, 0.5], [0.0, 0.5]) == ["Gross = Net = Largest"]
    assert drawn([0.0, 0.5], [0.0, -0.5], [0.0, 0.5]) == ["Gross = Largest", "Net"]
    assert drawn([0.6, 0.5], [0.2, 0.1], [0.4, 0.3]) == ["Gross", "Net", "Largest"]
    # Nothing was held at any of these closes, so there is nothing to draw.
    assert drawn([0.0, 0.0], [0.0, 0.0], [0.0, 0.0]) == []


@pytest.mark.parametrize(
    ("low", "high", "labels"),
    [
        (-0.04, 0.05, ["-4%", "-2.5%", "-1%", "-0.5%"]),
        (-0.0012, 0.0004, ["-0.1%", "-0.05%"]),
        (-3.2, 0.4, ["-300%", "-50%"]),
    ],
)
def test_an_axis_writes_negative_numbers_as_the_tables_do(low, high, labels) -> None:
    names = charts._hyphens(low, high)
    assert {names[label.replace("-", "\u2212")] for label in labels} == set(labels)
    assert len(names) < 300
    assert charts._hyphens(0.0, high) == {}
