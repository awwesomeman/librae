"""The console's Plotly figures, without a browser."""

from __future__ import annotations

import pandas as pd
from librae.console import charts, queries

NOW = pd.Timestamp("2026-03-01 12:00", tz="UTC")


def test_fill_markers_stand_apart_from_the_candles() -> None:
    bars = pd.DataFrame({"ts": [NOW], "open": [1.0], "high": [2.0], "low": [0.5], "close": [1.5]})
    events = pd.DataFrame(
        {
            "ts": [NOW] * 4,
            "price": [1.0, 1.2, 1.4, 1.6],
            "event_type": ["open", "close", "open", "close"],
            "side": ["long", "long", "short", "short"],
        }
    )

    fig = charts.candles_with_markers(bars, queries.fill_markers(events))
    candle, *fills = fig.data
    candle_colors = {candle.increasing.line.color, candle.decreasing.line.color}
    markers = {trace.name: trace.marker for trace in fills}

    assert candle.opacity < 1
    assert not candle_colors & {marker.color for marker in markers.values()}
    assert markers["Buy to open"].symbol == "triangle-up"
    assert markers["Buy to close"].symbol == "triangle-up-open"
    assert markers["Sell to open"].symbol == "triangle-down"
    assert markers["Sell to close"].symbol == "triangle-down-open"
    assert markers["Buy to open"].color != markers["Sell to open"].color
