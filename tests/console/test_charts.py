"""The console's chart specs and bundled chart assets, without a browser."""

from __future__ import annotations

import json
import re
from pathlib import Path

import numpy as np
import pandas as pd
from librae.console import charts, queries

NOW = pd.Timestamp("2026-03-01 12:00", tz="UTC")
FRONTEND = Path(charts.__file__).with_name("frontend")


def _bars(count: int) -> pd.DataFrame:
    times = pd.date_range(end=NOW, periods=count, freq="h")
    close = np.linspace(100.0, 110.0, count)
    return pd.DataFrame(
        {"ts": times, "open": close, "high": close + 1, "low": close - 1, "close": close}
    )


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
    assert markers["Buy to open"]["shape"] == "arrowUp"
    assert markers["Sell to open"]["shape"] == "arrowDown"
    assert markers["Buy to close"]["shape"] == markers["Sell to close"]["shape"] == "circle"
    assert markers["Buy to open"]["color"] == markers["Buy to close"]["color"]
    assert markers["Buy to open"]["color"] != markers["Sell to open"]["color"]
    assert [marker["price"] for marker in spec["markers"]] == [1.0, 1.2, 1.4, 1.6]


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


def test_a_repeated_clock_hour_is_drawn_once(monkeypatch) -> None:
    from librae.console import tz

    monkeypatch.setattr(tz, "NAME", "America/New_York")
    # Daylight saving ends 2026-11-01 at 06:00 UTC; 01:30 local happens twice.
    times = pd.to_datetime(["2026-11-01 05:30", "2026-11-01 06:30", "2026-11-01 07:30"], utc=True)
    frame = pd.DataFrame({"ts": times, "value": [1.0, 2.0, 3.0]})

    data = charts.lines(frame, {"value": "Value"})["series"][0]["data"]

    assert [value for _, value in data] == [1.0, 3.0]
    assert data[0][0] < data[1][0]
