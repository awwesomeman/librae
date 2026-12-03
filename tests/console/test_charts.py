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
