"""Console charts.

Time series draw with TradingView Lightweight Charts, vendored under
``frontend/vendor`` and served by Streamlit's component server, so a page
never loads chart code from the network. The functions here build the JSON
spec ``frontend/chart.js`` draws; ``show`` mounts it. The price axis fits the
visible range, so a reader who pans to any period sees it at full height.
Distributions stay on Plotly.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit.components.v1 as components

from librae.console import tz

# The most of the newest points in view when a candle chart opens, or after
# Latest (a narrow chart shows fewer); dragging left reaches every point loaded.
RECENT_POINTS = 120

_component = components.declare_component("chart", path=str(Path(__file__).with_name("frontend")))

# Colour is the console's accent and greys; green and red mean a rising or falling
# price here, as on trading screens, and a position's profit or loss.
_ACCENT = "#087f8c"
_EQUITY_COLOR = _ACCENT
_DRAWDOWN_COLOR = "#6b7f8c"
_LINE_COLORS = (_ACCENT, "#33454f", "#8a9aa4", "#c2ccd2")
_UP_COLOR = "#16a34a"
_DOWN_COLOR = "#dc2626"
# A fill uses hues the candles do not: buys blue, sells orange (the Okabe-Ito pair, the orange
# darkened to keep 3:1 contrast on the white plot), so a marker is never read as a rising or
# falling bar. The shape tells open from close: an opening fill is an arrow and the fill that
# closes is a circle in the same colour. Buys sit below the bar and sells above it.
_BUY = "#0072b2"
_SELL = "#cc7a00"
_BAND_ALPHA = 0.12
_FILL_MARKERS = {
    "Buy to open": ("arrowUp", _BUY),
    "Buy to close": ("circle", _BUY),
    "Sell to open": ("arrowDown", _SELL),
    "Sell to close": ("circle", _SELL),
}
_OTHER_MARKERS = (("circle", _ACCENT), ("square", "#33454f"))
# While fills are drawn the candles recede, so the trades read first.
_CANDLE_ALPHA_WITH_FILLS = 0.55
_POSITION_COLORS = {1: _UP_COLOR, -1: _DOWN_COLOR, 0: "#6b7f8c"}


def _rgba(color: str, alpha: float) -> str:
    red, green, blue = (int(color[i : i + 2], 16) for i in (1, 3, 5))
    return f"rgba({red}, {green}, {blue}, {alpha})"


def _seconds(ts: pd.Series) -> pd.Series:
    """Wall-clock time in the display zone as epoch seconds.

    The chart reads every time as UTC, so the zone's offset is applied here,
    the conversion the library's documentation gives for other time zones.
    """
    wall = pd.to_datetime(ts, utc=True).dt.tz_convert(tz.NAME).dt.tz_localize(None)
    return (wall - pd.Timestamp(0)) // pd.Timedelta(seconds=1)


def _rising(times: pd.Series) -> pd.Series:
    """Rows whose time is later than every earlier row's.

    The chart needs strictly increasing times; the hour a clock repeats when
    daylight saving ends is drawn once.
    """
    return times > times.cummax().shift(fill_value=np.iinfo("int64").min)


def _points(ts: pd.Series, values: pd.Series, *, scale: float = 1.0) -> list[list[float]]:
    """``[time, value]`` pairs; missing values are left out, as JSON has no NaN."""
    frame = pd.DataFrame({"time": _seconds(ts), "value": values.astype(float) * scale})
    frame = frame[np.isfinite(frame["value"])]
    frame = frame[_rising(frame["time"])]
    return [[int(t), float(v)] for t, v in zip(frame["time"], frame["value"], strict=True)]


def _spec(
    series: list[dict],
    *,
    height: int,
    fit_all: bool,
    markers: list[dict] | None = None,
    pane_heights: list[int | None] | None = None,
    position: dict | None = None,
    focus_from: int | None = None,
    held: list[list[int]] | None = None,
) -> dict:
    return {
        "height": height,
        "recent": RECENT_POINTS,
        "fit_all": fit_all,
        "focus_from": focus_from,
        "series": series,
        "markers": markers or [],
        "position": position,
        "held": held,
        "pane_heights": pane_heights or [],
        "timezone": tz.NAME,
    }


def show(spec: dict, *, key: str) -> None:
    _component(spec=spec, key=key, default=None)


def equity_and_drawdown(equity: pd.DataFrame) -> dict:
    """Equity above, drawdown below in its own pane; opens on the whole curve."""
    return _spec(
        [
            {
                "type": "line",
                "name": "Equity",
                "pane": 0,
                "color": _EQUITY_COLOR,
                "data": _points(equity["ts"], equity["equity"]),
            },
            {
                "type": "area",
                "name": "Drawdown",
                "pane": 1,
                "color": _DRAWDOWN_COLOR,
                "fill": "rgba(107, 127, 140, 0.16)",
                "invert": True,
                "percent": True,
                "data": _points(equity["ts"], equity["drawdown"], scale=100.0),
            },
        ],
        height=380,
        fit_all=True,
        pane_heights=[None, 96],
    )


def lines(frame: pd.DataFrame, columns: dict[str, str], *, percent: bool = False) -> dict:
    """One line per ``{column: label}`` against ``frame["ts"]``; opens on the whole range."""
    return _spec(
        [
            {
                "type": "line",
                "name": label,
                "pane": 0,
                "color": _LINE_COLORS[index % len(_LINE_COLORS)],
                "percent": percent,
                "data": _points(frame["ts"], frame[column], scale=100.0 if percent else 1.0),
            }
            for index, (column, label) in enumerate(columns.items())
        ],
        height=260,
        fit_all=True,
    )


def _fill_detail(row: object) -> dict:
    """What a fill's tooltip shows beyond its label and price.

    The columns are those ``queries.fill_markers`` adds; a close also reports
    what it realized. Missing numbers are left out, as JSON has no NaN.
    """
    detail: dict = {"at": int(row.at)}
    closes = str(row.label).endswith("to close")
    numbers = [("quantity", row.quantity)]
    if closes:
        numbers += [("pnl", row.realized_pnl), ("net_return", row.net_return)]
    for key, value in numbers:
        if pd.notna(value) and np.isfinite(float(value)):
            detail[key] = float(value)
    if closes and pd.notna(row.reason) and row.reason:
        detail["reason"] = str(row.reason)
    return detail


def _number(value: float) -> str:
    """A price or quantity with thousands separators and no trailing zeros."""
    return f"{value:,.8f}".rstrip("0").rstrip(".")


def _marker_text(label: str, quantity: float | None) -> str:
    """A fill's signed quantity, ``+1`` for a buy and ``\u22120.25`` for a sell.

    The chart appends `` @ price`` at its own price precision.
    """
    sign = "+" if label.startswith("Buy") else "\u2212"
    return sign if quantity is None else f"{sign}{_number(quantity)}"


def open_position(
    side: str, quantity: float, price: float, pnl: float | None, entered: pd.Timestamp
) -> dict:
    """An open position drawn as a dashed line at its entry price, as ``Long 1 @ 40,640``.

    ``pnl`` is its unrealized profit or loss, appended when known and colouring
    the line by its sign; ``entered`` is when it opened, and a position stored without
    that time is drawn without a view to move.
    """
    label = f"{side.title()} {_number(quantity)} @ {_number(price)}"
    if pnl is not None and np.isfinite(pnl):
        label += f" \u00b7 P&L {pnl:+,.2f}"
    sign = 0 if pnl is None or not np.isfinite(pnl) else int(np.sign(pnl))
    return {
        "price": float(price),
        "label": label,
        "color": _POSITION_COLORS[sign],
        "at": None if pd.isna(entered) else int(_seconds(pd.Series([entered])).iloc[0]),
    }


def _placement(label: str) -> str:
    """Where the chart puts a marker: a buy below its bar, a sell above, any other at its price."""
    if label not in _FILL_MARKERS:
        return "atPriceMiddle"
    return "belowBar" if label.startswith("Buy") else "aboveBar"


def _held_sides(times: pd.Series, fills: pd.DataFrame) -> list[list[int]]:
    """``[bar time, side]`` for each bar a position was held in, ``1`` long and ``-1`` short.

    The net quantity is the running sum of buys less sells, so ``fills`` must hold every fill
    of the run's symbol up to the chart's last bar, not only those in view. A bar counts as held
    when the position was non-zero at its start or after any fill in it, the later state winning,
    so a position opened and closed within one bar is still shaded. Without a finite quantity on
    every fill the net is unknown and nothing is shaded.
    """
    if fills.empty or "quantity" not in fills:
        return []
    quantity = fills["quantity"].astype(float)
    if not np.isfinite(quantity).all():
        return []
    sign = np.where(fills["label"].astype(str).str.startswith("Buy"), 1.0, -1.0)
    ordered = fills.assign(signed=sign * quantity, seconds=_seconds(fills["ts"]))
    ordered = ordered.sort_values("seconds", kind="stable")
    bars = times.to_numpy()
    at = np.searchsorted(bars, ordered["seconds"].to_numpy(), side="right") - 1
    signed = ordered["signed"].to_numpy()
    flat = 1e-9 * max(1.0, float(quantity.abs().max()))
    net, taken, held = 0.0, 0, []
    while taken < len(at) and at[taken] < 0:
        net += signed[taken]
        taken += 1
    for index, time in enumerate(bars):
        states = [net]
        while taken < len(at) and at[taken] <= index:
            net += signed[taken]
            states.append(net)
            taken += 1
        side = next((int(np.sign(s)) for s in reversed(states) if abs(s) > flat), 0)
        if side:
            held.append([int(time), side])
    return held


def candles_with_markers(
    bars: pd.DataFrame,
    markers: pd.DataFrame,
    *,
    fit_all: bool = False,
    position: dict | None = None,
) -> dict:
    """Candlesticks with ``markers`` (``ts``, ``price``, ``label``) at their own prices.

    A marker sits on the bar whose period holds its time; one before the first
    bar is left out. Fill labels get a fixed shape and color (see
    ``_FILL_MARKERS``), a place below the bar for a buy and above it for a sell,
    and the text ``+1`` or ``\u22121``; any other label takes the next of
    ``_OTHER_MARKERS`` at its price. Markers from ``queries.fill_markers`` also
    carry the fill's own time, quantity and, for a close, what it realized, for
    the chart's tooltip, and shade the bars a position was held in (long or short).
    While fills are drawn the candles are drawn fainter.
    The chart opens on the newest ``RECENT_POINTS`` bars, or on every bar given
    when ``fit_all``. A ``position`` (see ``open_position``) is drawn as a line and
    moves the opening view back to the bar it was entered on when that is older.
    """
    candles = bars.assign(time=_seconds(bars["ts"]))
    candles = candles[_rising(candles["time"])]
    labels = sorted(markers["label"].astype(str).unique())
    shapes = {
        label: _FILL_MARKERS.get(label, _OTHER_MARKERS[index % len(_OTHER_MARKERS)])
        for index, label in enumerate(labels)
    }
    placed = []
    held: list[list[int]] = []
    if not candles.empty and not markers.empty:
        seconds = _seconds(markers["ts"])
        located = pd.merge_asof(
            markers.assign(time=seconds, at=seconds).sort_values("time", kind="stable"),
            candles[["time"]].assign(bar_time=candles["time"]),
            on="time",
            direction="backward",
        ).dropna(subset=["bar_time", "price"])
        for row in located.itertuples():
            shape, color = shapes[str(row.label)]
            fill = hasattr(row, "quantity")
            placed.append(
                {
                    "time": int(row.bar_time),
                    "price": float(row.price),
                    "shape": shape,
                    "color": color,
                    "placement": _placement(str(row.label)),
                    "label": str(row.label),
                    **(_fill_detail(row) if fill else {}),
                }
            )
            if fill and str(row.label) in _FILL_MARKERS:
                quantity = placed[-1].get("quantity")
                placed[-1]["text"] = _marker_text(str(row.label), quantity)
        fills = markers[markers["label"].astype(str).isin(_FILL_MARKERS)]
        held = _held_sides(candles["time"], fills)
    drawn = any(marker["label"] in _FILL_MARKERS for marker in placed)
    faded = _CANDLE_ALPHA_WITH_FILLS if drawn else 1.0
    return _spec(
        [
            {
                "type": "candlestick",
                "name": "Price",
                "pane": 0,
                "up": _rgba(_UP_COLOR, faded) if drawn else _UP_COLOR,
                "down": _rgba(_DOWN_COLOR, faded) if drawn else _DOWN_COLOR,
                "data": [
                    [int(t), float(o), float(h), float(lo), float(c)]
                    for t, o, h, lo, c in zip(
                        candles["time"],
                        candles["open"],
                        candles["high"],
                        candles["low"],
                        candles["close"],
                        strict=True,
                    )
                ],
            }
        ],
        height=420,
        fit_all=fit_all,
        markers=placed,
        position=position,
        focus_from=_entry_bar(candles["time"], position),
        held=(
            {
                "data": held,
                "long": {"color": _rgba(_BUY, _BAND_ALPHA), "line": _BUY, "label": "Long held"},
                "short": {"color": _rgba(_SELL, _BAND_ALPHA), "line": _SELL, "label": "Short held"},
            }
            if held
            else None
        ),
    )


def _entry_bar(times: pd.Series, position: dict | None) -> int | None:
    """The time of the bar a position was entered on, or None without a position."""
    if position is None or position["at"] is None or times.empty:
        return None
    held = times[times <= position["at"]]
    return int(held.iloc[-1] if len(held) else times.iloc[0])


def histogram(values: pd.Series, label: str) -> go.Figure:
    fig = go.Figure(go.Histogram(x=values, name=label, nbinsx=40, marker_color=_EQUITY_COLOR))
    fig.update_layout(
        height=260,
        margin={"l": 48, "r": 24, "t": 24, "b": 40},
        bargap=0.05,
        template="plotly_white",
        paper_bgcolor="#ffffff",
        plot_bgcolor="#ffffff",
        font={"family": "Inter, system-ui, sans-serif", "size": 12, "color": "#47606d"},
        hoverlabel={"bgcolor": "#ffffff", "font_color": "#172b35", "bordercolor": "#dbe4e9"},
    )
    fig.update_xaxes(title_text=label, tickformat="~%", gridcolor="#edf1f4", automargin=True)
    fig.update_yaxes(gridcolor="#edf1f4", automargin=True)
    return fig
