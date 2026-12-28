"""Console charts.

Time series draw with TradingView Lightweight Charts, vendored under
``frontend/vendor`` and served by Streamlit's component server, so a page
never loads chart code from the network. The functions here build the JSON
spec ``frontend/chart.js`` draws; ``show`` mounts it. The price axis fits the
visible range, so a reader who pans to any period sees it at full height.
Distributions stay on Plotly.
"""

from __future__ import annotations

import math
from itertools import pairwise
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit.components.v1 as components

from librae.console import queries, tz

# The most of the newest points in view when a candle chart opens, or after
# Latest (a narrow chart shows fewer); dragging left reaches every point loaded.
RECENT_POINTS = 120

# How tall the Signal page's price chart is, and the pane of the signals' values in it.
PRICE_HEIGHT, _VALUE_PANE = 440, 100

_component = components.declare_component("chart", path=str(Path(__file__).with_name("frontend")))

# Colour is the console's accent and greys; green and red mean a rising or falling
# price here, as on trading screens, and a position's profit or loss.
# The text of every chart: the stylesheet's --fs-label, which Plotly cannot read.
TEXT_SIZE = 13
_ACCENT = "#087f8c"
_SIGNAL = "#6fb3bb"
_EQUITY_COLOR = _ACCENT
_DRAWDOWN_COLOR = "#6b7f8c"
_LINE_COLORS = (_ACCENT, "#33454f", "#8a9aa4", "#c2ccd2")
_UP_COLOR = "#16a34a"
_DOWN_COLOR = "#dc2626"
# A fill uses hues the candles do not, and the colour follows the side of the position, as the
# held ribbon along the bottom of the price pane does: long blue, short orange (darkened to keep
# 3:1 contrast on the white plot). An exit is a neutral grey so it reads as secondary. The
# arrow points up below its bar for a buy and down above it for a sell, so no marker covers a
# candle or is read as a rising or falling bar.
_LONG = "#0072b2"
_SHORT = "#cc7a00"
_EXIT = "#6b7280"
_FILL_MARKERS = {
    "Buy to open": ("arrowUp", _LONG),
    "Sell to open": ("arrowDown", _SHORT),
    "Buy to close": ("arrowUp", _EXIT),
    "Sell to close": ("arrowDown", _EXIT),
}
# What the legend calls each fill; the two exits share a colour and one entry.
_FILL_LEGEND = {
    "Buy to open": "Long entry",
    "Sell to open": "Short entry",
    "Buy to close": "Exit",
    "Sell to close": "Exit",
}
_OTHER_MARKERS = (("circle", _ACCENT), ("square", "#33454f"))
_POSITION_COLORS = {1: _UP_COLOR, -1: _DOWN_COLOR, 0: "#6b7f8c"}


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
    gaps: dict | None = None,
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
        "gaps": gaps,
        "pane_heights": pane_heights or [],
        "timezone": tz.NAME,
    }


def show(spec: dict, *, key: str) -> None:
    _component(spec=spec, key=key, default=None)


def requested_view(value: object) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    """The span a zoomable chart last asked for, in UTC; its value under its key, if any.

    The chart sends what is in view, as the datafeed of a TradingView chart asks for the bars of
    its visible range: ``{"from": ..., "to": ...}`` in the chart's own seconds (wall-clock in
    the display zone, see ``_seconds``).
    """
    if not isinstance(value, dict):
        return None
    try:
        first, last = (_utc(float(value[end])) for end in ("from", "to"))
    except (KeyError, TypeError, ValueError):
        return None
    return (first, last) if first < last else None


def requested_length(value: object) -> pd.Timedelta | None:
    """How long the bars in the view asked for are together, from a chart that counts in bars."""
    try:
        length = pd.Timedelta(seconds=float(value["length"]))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    return length if length > pd.Timedelta(0) else None


def picked_signal(value: object) -> pd.Timestamp | None:
    """The signal whose mark the reader clicked, if the chart's value holds one."""
    try:
        return pd.Timestamp(int(value["pick"]), unit="s", tz="UTC")
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _utc(seconds: float) -> pd.Timestamp:
    """A chart time back in UTC; a wall-clock time a zone skips or repeats takes its later one."""
    wall = pd.Timestamp(seconds, unit="s").floor("s")
    return wall.tz_localize(tz.NAME, ambiguous=False, nonexistent="shift_forward").tz_convert("UTC")


def zoomable(
    spec: dict,
    resolution: str,
    bounds: tuple[object, object],
    *,
    finer_below: int | None,
    request: object,
    opens: tuple[pd.Timestamp, pd.Timestamp] | None = None,
    longest: pd.Timedelta | None = None,
) -> dict:
    """``spec`` drawn as a zoomable chart: it asks for the span in view when the bars it has
    no longer serve it, past their ends or shorter than ``finer_below`` seconds, where
    ``queries.view_window`` would read finer bars (``queries.finer_below``; None where the
    reader chose the bars or they are the finest).

    ``bounds`` is the series' first and last time (either None where unknown), past which
    there is nothing to ask for; ``request`` is the value this spec answers.

    ``opens`` is the first and last candle a new chart shows, and makes the chart count in bars
    instead of clock time: it sends the ``length`` of the bars in view with its span, compares
    that with ``finer_below``, and keeps the view on the same bars when those of a market with
    closures are added to it. Such a chart zooms out to ``longest`` of bars at most.
    """
    ends = [
        None if b is None or pd.isna(b) else int(_seconds(pd.Series([b])).iloc[0]) for b in bounds
    ]
    spec["lazy"] = {
        "step": queries.bucket_seconds(resolution),
        "bounds": ends,
        "finer_below": finer_below,
        "request": request if isinstance(request, dict) else None,
    }
    if opens is not None and longest is not None:
        spec["lazy"]["opens"] = _seconds(pd.Series(opens)).tolist()
        spec["lazy"]["longest"] = int(longest.total_seconds())
    return spec


def _gap_bands(times: pd.Series, gaps: list[tuple[str, str]]) -> list[list]:
    """``[from, to, lines]`` for each stretch of equity points a data gap falls in.

    A gap date has no point, so the band runs from the last point before the date to the
    first at or after it, where the position's P&L lands; gaps between the same two points
    share a band. A date outside the curve has none.
    """
    seconds = _seconds(times).to_numpy()
    bands: dict[tuple[int, int], list[str]] = {}
    for day, line in gaps:
        try:
            stamp = pd.Timestamp(day)
        except (ValueError, TypeError):
            continue
        if pd.isna(stamp):
            continue
        start = (stamp.tz_localize(None) - pd.Timestamp(0)) // pd.Timedelta(seconds=1)
        at = int(np.searchsorted(seconds, start, side="left"))
        if 0 < at < len(seconds):
            bands.setdefault((int(seconds[at - 1]), int(seconds[at])), []).append(line)
    return [[first, last, lines] for (first, last), lines in bands.items()]


def equity_and_drawdown(equity: pd.DataFrame, gaps: list[tuple[str, str]] | None = None) -> dict:
    """Equity above, drawdown below in its own pane; opens on the whole curve.

    ``gaps`` are a backtest's ``queries.data_gaps``, drawn as bands on the equity pane.
    """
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
        gaps={"note": queries.DATA_GAP_NOTE, "bands": _gap_bands(equity["ts"], gaps or [])},
    )


def lines(frame: pd.DataFrame, columns: dict[str, str], *, percent: bool = False) -> dict:
    """One line per ``{column: label}`` against ``frame["ts"]``; opens on the whole range.

    Several lines carry no latest-value labels, which would cover the axis and each other; the
    readout above the plot gives the values.
    """
    return _spec(
        [
            {
                "type": "line",
                "name": label,
                "pane": 0,
                "color": _LINE_COLORS[index % len(_LINE_COLORS)],
                "percent": percent,
                "latest": len(columns) == 1,
                "data": _points(frame["ts"], frame[column], scale=100.0 if percent else 1.0),
            }
            for index, (column, label) in enumerate(columns.items())
        ],
        height=260,
        fit_all=True,
    )


def exposure(equity: pd.DataFrame) -> dict | None:
    """Gross, net and largest exposure over time, in percent of equity; None if there was none.

    Lines that lie on each other, as with one position at a time, are drawn as one that names
    them all: only the last of them could be seen.
    """
    if not equity["gross_exposure"].astype(float).fillna(0.0).any():
        return None
    names: dict[str, str] = {}
    for column, name in (
        ("gross_exposure", "Gross"),
        ("net_exposure", "Net"),
        ("concentration", "Largest"),
    ):
        values = equity[column].astype(float)
        same = [
            each
            for each in names
            if np.allclose(equity[each].astype(float), values, equal_nan=True)
        ]
        if same:
            names[same[0]] += f" = {name}"
        else:
            names[column] = name
    return lines(equity, names, percent=True)


def deployment_pnl(
    curve: pd.DataFrame, runs: pd.DataFrame, currency: str | None, earlier_cash: float | None = None
) -> dict:
    """Mark changes at the new run's first equity point without breaking the curve.

    ``earlier_cash`` is the starting capital of the deployment before this one; the chart
    then marks its own start as a new deployment.
    """
    unit = f" ({currency})" if currency else ""
    spec = lines(curve, {"pnl": f"Cumulative P&L{unit}"})
    boundaries = []
    runs = runs.assign(time=_seconds(runs["ts"])).fillna(
        {"config_hash": "", "strategy_version": "", "code_revision": ""}
    )
    if earlier_cash is not None:
        first = runs.iloc[0]
        money = f" {currency}" if currency else ""
        boundaries.append(
            {
                "time": int(first.time),
                "kind": "New deployment (capital changed)",
                "color": "#33454f",
                "width": 2,
                "lines": [
                    f"Starting capital {earlier_cash:,.0f} → {first.initial_cash:,.0f}{money}",
                    f"Start {tz.label(first.started_at)}",
                    "Earlier runs: choose one under Run",
                ],
            }
        )
    for previous, run in pairwise(runs.itertuples()):
        settings = previous.config_hash != run.config_hash
        if (
            not settings
            and previous.code_revision == run.code_revision
            and previous.strategy_version == run.strategy_version
        ):
            continue
        end = (
            f"End {tz.label(run.ended_at)}"
            if pd.notna(run.ended_at)
            else f"Through {tz.label(run.last_ts)}"
        )
        result = f"{run.total_return:+.2%}" if pd.notna(run.total_return) else queries.EMPTY
        # Each as the page names it, so that two that read alike are not listed as a change.
        named = {
            "Config": lambda each: queries.version_code(each.config_hash) or queries.EMPTY,
            "Image": lambda each: queries.image_label(each.code_revision),
            "Version": lambda each: queries.version_label(each.strategy_version),
        }
        changed = [
            f"{what} {name(previous)} → {name(run)}"
            for what, name in named.items()
            if name(previous) != name(run)
        ]
        boundaries.append(
            {
                "time": int(run.time),
                "kind": "Settings change" if settings else "Version update",
                "color": "#33454f" if settings else "#8a9aa4",
                "width": 2 if settings else 1,
                "lines": [
                    *changed,
                    f"Start {tz.label(run.started_at)}",
                    end,
                    f"Return {result}",
                ],
            }
        )
    spec["boundaries"] = boundaries
    return spec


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
    """A fill's text on the chart: ``Long 1`` or ``Short 0.25`` for an entry, ``Close 1`` for an exit.

    The quantity is the transaction size, unsigned; the price is in the tooltip.
    """
    word = {"Buy to open": "Long", "Sell to open": "Short"}.get(label, "Close")
    return word if quantity is None else f"{word} {_number(abs(quantity))}"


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


def _held_runs(times: pd.Series, fills: pd.DataFrame) -> list[list[int]]:
    """``[first bar time, last bar time, side]`` for each stretch of bars a position was held.

    The side is ``1`` for long and ``-1`` for short; a stretch ends where the side changes or a
    bar is flat. The net quantity is the running sum of buys less sells, so ``fills`` must hold
    every fill of the run's symbol up to the chart's last bar, not only those in view. A bar
    counts as held when the position was non-zero at its start or after any fill in it, the
    later state winning, so a position opened and closed within one bar is still shown. Without
    a finite quantity on every fill the net is unknown and nothing is shown.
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
    net, taken, runs, previous = 0.0, 0, [], None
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
        if not side:
            continue
        if runs and previous == index - 1 and runs[-1][2] == side:
            runs[-1][1] = int(time)
        else:
            runs.append([int(time), int(time), side])
        previous = index
    return runs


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
    and the text ``Long 1``, ``Short 1`` or ``Close 1``; any other label takes the next of
    ``_OTHER_MARKERS`` at its price. Markers from ``queries.fill_markers`` also
    carry the fill's own time, quantity and, for a close, what it realized, for
    the chart's tooltip, and a ribbon along the bottom of the chart marks the bars a position
    was held in (long or short).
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
                placed[-1]["legend"] = _FILL_LEGEND[str(row.label)]
        fills = markers[markers["label"].astype(str).isin(_FILL_MARKERS)]
        held = _held_runs(candles["time"], fills)
    return _spec(
        [_candlesticks(candles)],
        height=420,
        fit_all=fit_all,
        markers=placed,
        position=position,
        focus_from=_entry_bar(candles["time"], position),
        held=(
            {
                "runs": held,
                "long": {"color": _LONG, "label": "Long held"},
                "short": {"color": _SHORT, "label": "Short held"},
            }
            if held
            else None
        ),
    )


def _candlesticks(candles: pd.DataFrame) -> dict:
    """Bars as a candlestick series; ``time`` is their chart time."""
    return {
        "type": "candlestick",
        "name": "Price",
        "pane": 0,
        "up": _UP_COLOR,
        "down": _DOWN_COLOR,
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


def price_and_signals(
    candles: pd.DataFrame,
    signals: pd.DatetimeIndex,
    chosen: pd.Timestamp,
    label: str,
    *,
    points: Literal["up", "down"] | None,
    window: tuple[pd.Timestamp, pd.Timestamp, str] | None,
    breaks: list[tuple[pd.Timestamp, str, bool]],
    values: tuple[str, bool] | None = None,
) -> dict:
    """Candles, with one mark on each that holds any of the ``signals``.

    The ``chosen`` signal's is larger and named, and stands clear of the candles around it; a
    click on another sends its time back (``picked_signal``). A mark points ``up`` from below
    its candle, ``down`` from above it, and is a dot where buys and sells are mixed.

    ``values`` puts what the candles have in ``value``, and since when in ``value_at``, in a pane of
    its own below them: what it is
    called, and whether it goes on from one candle to the next, as a line, or is a bar for each
    signal. The chosen signal is then the only one marked on its candle, without a name, and a
    line joins it to its value; a click on any candle sends the signal nearest to it.

    ``window`` is the first and last bar of the stretch measured after the chosen signal, and its
    label: a shaded band. Each of ``breaks`` is a candle that follows a closure or a contract
    change, what the dashed line there says, and whether it stays when the lines get crowded.
    """
    candles = candles.assign(time=_seconds(candles["ts"]))
    candles = candles[_rising(candles["time"])].reset_index(drop=True)
    starts = pd.DatetimeIndex(candles["ts"])

    def place(ts: object) -> np.ndarray:
        """Which candle holds each time."""
        return np.maximum(0, starts.searchsorted(ts, side="right") - 1)

    def candle(ts: pd.Timestamp) -> int:
        """The chart time of the candle that holds ``ts``."""
        return int(candles["time"].iloc[place(ts)])

    shape = {"up": "arrowUp", "down": "arrowDown", None: "circle"}[points]
    above = points == "down"
    markers = []
    places, firsts = np.unique(place(signals), return_index=True)
    held = place(chosen) if chosen in signals else -1
    if values is not None:
        # Known in its place below the candles, so only the chosen one is marked on them.
        keep = places == held
        places, firsts = places[keep], firsts[keep]
    for at, first in zip(places, firsts, strict=True):
        mark = {
            "time": int(candles["time"].iloc[at]),
            "shape": shape,
            "color": _SIGNAL,
            "placement": "aboveBar" if above else "belowBar",
            "label": label,
            "pick": int(signals[first].timestamp()),
        }
        if at == held and values is not None:
            mark |= {"color": _ACCENT, "pick": int(chosen.timestamp())}
        elif at == held:
            # The name is about a tenth of a view's width, centred on its candle.
            beside = -(-min(len(candles), queries.SIGNAL_CANDLES) // 20)
            around = candles.iloc[max(0, at - beside) : at + beside + 1]
            mark |= {
                "color": _ACCENT,
                "placement": "atPriceTop" if above else "atPriceBottom",
                "price": float(around["high"].max() if above else around["low"].min()),
                "text": label,
                "pick": int(chosen.timestamp()),
            }
        markers.append(mark)
    series, panes = [_candlesticks(candles)], []
    if values is not None:
        name, goes_on = values
        known = candles[candles["value"].notna()]
        largest = known["value"].abs().max()
        series.append(
            {
                "type": "line" if goes_on else "histogram",
                "name": name,
                "pane": 1,
                "color": _ACCENT if goes_on else _SIGNAL,
                "latest": False,
                # Three of the largest one's.
                "digits": max(0, 2 - math.floor(math.log10(largest))) if largest > 0 else 2,
                "data": [
                    [int(ts), float(value), int(at.timestamp())]
                    for ts, value, at in zip(
                        known["time"], known["value"], known["value_at"], strict=True
                    )
                ],
            }
        )
        panes = [None, _VALUE_PANE]
    spec = _spec(series, height=PRICE_HEIGHT, fit_all=False, markers=markers, pane_heights=panes)
    spec["bare"] = True
    # Where the line from the chosen signal to its value is, and how far below the candle it
    # starts, in pixels: past the mark, if that is there.
    spec["joined"] = (
        {
            "time": int(candles["time"].iloc[held]),
            "color": _ACCENT,
            "below": 4 if above else 24,
        }
        if values is not None and held >= 0
        else None
    )
    spec["window"] = window and {
        "from": candle(window[0]),
        "to": candle(window[1]),
        "label": window[2],
        "color": _ACCENT,
    }
    spec["breaks"] = [
        {"time": candle(ts), "label": text, "major": major} for ts, text, major in breaks
    ]
    return spec


def _entry_bar(times: pd.Series, position: dict | None) -> int | None:
    """The time of the bar a position was entered on, or None without a position."""
    if position is None or position["at"] is None or times.empty:
        return None
    held = times[times <= position["at"]]
    return int(held.iloc[-1] if len(held) else times.iloc[0])


def _hyphens(low: float, high: float) -> dict[str, str]:
    """An axis of percentages' negative labels, each with the hyphen the tables and the text have:
    Plotly writes a longer minus. Every step it can pick for ``low`` to ``high`` is covered."""
    if not low < 0:
        return {}
    step = 5 * 10.0 ** (math.floor(math.log10(max(high, 0.0) - low)) - 2)
    ticks = -np.arange(1, math.ceil(1.2 * -low / step) + 1) * step
    labels = [np.format_float_positional(100 * tick, 6, trim="-") + "%" for tick in ticks]
    return {label.replace("-", "−"): label for label in labels}


def excursions(trades: pd.DataFrame) -> go.Figure:
    """Each trade's MAE (x) against its net return (y), winners and losers apart.

    ``trades`` are ``queries.with_excursions`` rows with an MAE. Winners take the rising colour
    and a circle, losers the falling colour and a cross, so the two differ without colour too.
    """
    fig = go.Figure()
    for name, rows, color, symbol in (
        ("Winners", trades[trades["net_pnl"] > 0], _UP_COLOR, "circle"),
        ("Losers", trades[trades["net_pnl"] <= 0], _DOWN_COLOR, "x"),
    ):
        exits = pd.to_datetime(rows["exit_at"], utc=True).dt.tz_convert(tz.NAME)
        fig.add_trace(
            go.Scattergl(
                x=rows["mae"],
                y=rows["net_return"].astype(float),
                mode="markers",
                name=name,
                marker={"color": color, "symbol": symbol, "size": 6, "opacity": 0.7},
                customdata=np.column_stack(
                    [rows["mfe"], rows["symbol"].astype(str), exits.dt.strftime("%Y-%m-%d %H:%M")]
                ),
                hovertemplate=(
                    "MAE %{x:.2%}<br>MFE %{customdata[0]:.2%}<br>Return %{y:.2%}"
                    "<br>%{customdata[1]} · exit %{customdata[2]}<extra></extra>"
                ),
            )
        )
    _plain(fig, height=300)
    fig.update_layout(legend={"orientation": "h", "y": 1.02, "yanchor": "bottom", "x": 0})
    fig.update_xaxes(title_text="MAE: largest open loss", tickformat="~%", rangemode="tozero")
    returns = trades["net_return"].astype(float)
    fig.update_yaxes(
        title_text="Net return per trade",
        tickformat="~%",
        labelalias=_hyphens(returns.min(), returns.max()),
        zerolinecolor="#c2ccd2",
    )
    return fig


# The comparison a signal is drawn against: dashed and grey, so the signal's own line leads.
_USUAL = "#5a6d7b"
# A bar whose difference from zero is not clear, beside the accent of one that is.
_PALE = "rgba(8, 127, 140, 0.25)"
# The heights of the Signal page's first average and of the charts after it.
MAIN_HEIGHT, SIGNAL_HEIGHT = 300, 240


def _signal_figure(
    low: float, high: float, tickformat: str, height: int = SIGNAL_HEIGHT
) -> go.Figure:
    """An empty chart for a signal's figures, with room on the right for the lines' names."""
    fig = go.Figure()
    _plain(fig, height=height)
    pad = 0.08 * ((high - low) or abs(high) or 1.0)
    fig.update_layout(showlegend=False, margin={"l": 56, "r": 104, "t": 12, "b": 44})
    fig.update_xaxes(showgrid=False, zeroline=False, fixedrange=True)
    fig.update_yaxes(
        range=[low - pad, high + pad],
        tickformat=tickformat,
        labelalias=_hyphens(low, high),
        nticks=6,
        zeroline=True,
        zerolinecolor="#9aabb5",
        fixedrange=True,
    )
    return fig


def _name_at_end(fig: go.Figure, name: str, y: float, color: str, *, shift: int = 0) -> None:
    fig.add_annotation(
        text=name,
        x=1,
        xref="paper",
        xanchor="left",
        xshift=8,
        y=y,
        yshift=shift,
        showarrow=False,
        font={"color": color},
    )


def _name_favorable(fig: go.Figure, way: Literal["up", "down"] | None) -> None:
    """Say above the plot which way is good for the signals, where a reader may take it wrong."""
    if way is None:
        return
    fig.update_layout(margin_t=30)
    fig.add_annotation(
        text="↑ Higher is favorable" if way == "up" else "↓ Lower is favorable",
        x=0,
        xref="paper",
        xanchor="left",
        y=1,
        yref="paper",
        yanchor="bottom",
        yshift=6,
        showarrow=False,
        font={"color": _USUAL},
    )


def signal_path(
    signal: pd.Series,
    ends: tuple[pd.Series, pd.Series],
    average: pd.Series,
    *,
    form: str,
    times: list[str],
    more: list[str],
    clear: bool | None = None,
    favorable: Literal["up", "down"] | None = None,
    height: int = SIGNAL_HEIGHT,
) -> go.Figure:
    """An average after the signals bar by bar, with its 95% range shaded, against all bars'.

    The series are indexed by bars ahead, which last as long as ``times`` say. ``ends`` are the
    lowest and the highest of the shade, NaN where there is none. ``average``, all bars', may be
    empty. ``more`` is what hovering over the signals' own says besides the average, and ``form``
    how a figure reads, such as ``.2%``. The line ends in a dot, filled where the difference there
    is ``clear`` and hollow where it is not. ``favorable`` is the way that is good for the signals.
    """
    lasts, more = (pd.Series(each, index=signal.index) for each in (times, more))
    steps, signal, average = signal.index, signal.dropna(), average.dropna()
    low, high = (each[signal.index] for each in ends)
    edges = pd.concat([signal, low, high, average])
    # A shape for each stretch of steps that have a range, as a gap ends one.
    x, y, known = [], [], (low + high).notna()
    for _, stretch in signal[known].groupby((~known).cumsum()[known]):
        at = stretch.index
        x += [*at, *at[::-1], None]
        y += [*high[at], *low[at][::-1], None]
    fig = _signal_figure(
        edges.min(), edges.max(), f"{form[:-1]}~%" if form.endswith("%") else form, height
    )
    fig.add_trace(
        go.Scatter(
            x=x[:-1],
            y=y[:-1],
            fill="toself",
            fillcolor="rgba(8, 127, 140, 0.13)",
            line={"width": 0},
            mode="lines",
            hoverinfo="skip",
        )
    )
    form = f"+{form}" if form.endswith("%") else form
    _signal_line(fig, average, "Average bar", form, lasts, dashed=True)
    _signal_line(fig, signal, "With signal", form, lasts, more[signal.index].tolist())
    if clear is not None:
        fig.add_trace(
            go.Scatter(
                x=signal.index[-1:],
                y=signal.iloc[-1:],
                mode="markers",
                marker={
                    "color": _ACCENT if clear else "#ffffff",
                    "size": 9,
                    "line": {"color": _ACCENT, "width": 2},
                },
                cliponaxis=False,
                hoverinfo="skip",
            )
        )
    _name_lines(fig, [("With signal", signal, _ACCENT), ("Average bar", average, _USUAL)])
    _name_favorable(fig, favorable)
    _bars_after(fig, steps)
    return fig


def _signal_line(
    fig: go.Figure,
    line: pd.Series,
    name: str,
    form: str,
    lasts: pd.Series,
    more: list[str] | None = None,
    *,
    dashed: bool = False,
) -> None:
    """One average by bars ahead; hovering gives its size and what there is ``more`` to say."""
    after = [f"{n:,} bar{'s' if n > 1 else ''} ({lasts[n]})" for n in line.index]
    fig.add_trace(
        go.Scatter(
            x=line.index,
            y=line,
            mode="lines+markers" if len(line) == 1 else "lines",
            name=name,
            line={"color": _USUAL, "width": 2, "dash": "dash"}
            if dashed
            else {"color": _ACCENT, "width": 2.5},
            customdata=np.column_stack([after, more or [""] * len(line)]),
            hovertemplate=(
                f"%{{customdata[0]}} after<br>{name}: %{{y:{form}}}%{{customdata[1]}}"
                "<extra></extra>"
            ),
        )
    )


def _name_lines(fig: go.Figure, lines: list[tuple[str, pd.Series, str]]) -> None:
    """Name the signals' line and the average's, if there is one, where they end: moved apart
    where they are closer than a line of text."""
    (name, line, color), (other, usual, grey) = lines
    if usual.empty:
        _name_at_end(fig, name, line.iloc[-1], color)
        return
    low, high = fig.layout.yaxis.range
    apart = (line.iloc[-1] - usual.iloc[-1]) / (high - low) * (fig.layout.height - 56)
    shift = max(0, round((16 - abs(apart)) / 2)) * (1 if apart >= 0 else -1)
    _name_at_end(fig, name, line.iloc[-1], color, shift=shift)
    _name_at_end(fig, other, usual.iloc[-1], grey, shift=-shift)


def _bars_after(fig: go.Figure, steps: pd.Index) -> None:
    """About a quarter of the axis from one label to the next, back from its end to bar 1."""
    last = steps[-1]
    apart = max(1, round(last / 4))
    fig.update_xaxes(
        title_text="Bars after the signal",
        tickvals=[1, *[n for n in range(last, 1, -apart) if n - 1 >= apart / 2][::-1]],
        range=[min(1, last - 1), last],
    )


# From when to when a time axis goes.
Span = tuple[pd.Timestamp, pd.Timestamp]


def signal_periods(
    periods: pd.DataFrame, *, decimals: int, favorable: Literal["up", "down"] | None = None
) -> go.Figure:
    """The average difference from the average bar in each of ``periods``.

    ``periods`` has a row per period, by its label: its ``difference``, half its 95% range,
    ``error``, that range as text, ``likely``, whether the difference is ``clear``, drawn darker,
    and the ``count`` of its signals. One without a ``difference`` had too few, and says so.
    """
    difference, error = periods["difference"], periods["error"]
    low, high = (difference - error).min(), (difference + error).max()
    fig = _signal_figure(min(low, 0.0), max(high, 0.0), f".{decimals}~%")
    _bars_with_ranges(
        fig,
        difference,
        error,
        periods["clear"],
        customdata=periods[["likely", "count"]],
        hovertemplate=(
            f"%{{x}}: %{{y:+.{decimals}%}}<br>95% range: %{{customdata[0]}}"
            "<br>%{customdata[1]:,} signals<extra></extra>"
        ),
    )
    for period in periods.index[difference.isna()]:
        fig.add_annotation(
            text="Too few", x=period, y=0.0, yanchor="bottom", showarrow=False, yshift=4
        )
    fig.add_hline(y=0.0, line={"color": _USUAL, "width": 1.5})
    _name_at_end(fig, "Average bar", 0.0, _USUAL)
    fig.update_xaxes(type="category", range=[-0.5, len(periods) - 0.5])
    fig.update_layout(margin_b=36)
    _name_favorable(fig, favorable)
    return fig


def _bars_with_ranges(
    fig: go.Figure,
    values: pd.Series,
    errors: pd.Series,
    clear: pd.Series,
    *,
    customdata: object,
    hovertemplate: str,
) -> None:
    """A bar for each value, dark where it is ``clear``, with its 95% range. The range's thin line
    has a pale edge, as it would not show on a dark bar."""
    fig.add_trace(
        go.Bar(
            x=values.index,
            y=values,
            width=0.5,
            marker_color=[_ACCENT if each else _PALE for each in clear],
            customdata=customdata,
            hovertemplate=hovertemplate,
        )
    )
    known = errors.notna() & values.notna()
    for among, color, width in ((known & clear, "#ffffff", 4.5), (known, _USUAL, 1.5)):
        fig.add_trace(
            go.Scatter(
                x=values.index[among],
                y=values[among],
                mode="markers",
                marker={"size": 0.1, "color": _USUAL},
                error_y={"array": errors[among], "color": color, "thickness": width, "width": 4},
                hoverinfo="skip",
            )
        )


def _dated_figure(
    low: float,
    high: float,
    span: Span,
    *,
    decimals: int,
    zero: str,
) -> go.Figure:
    """An empty chart over ``span`` of differences from what ``zero`` names."""
    fig = _signal_figure(min(low, 0.0), max(high, 0.0), f".{decimals}~%")
    fig.update_layout(margin_b=36)
    fig.update_xaxes(range=list(_local(span)), ticks="outside", ticklen=6, tickcolor="#c2ccd2")
    fig.add_hline(y=0.0, line={"color": _USUAL, "width": 1.5})
    _name_at_end(fig, zero, 0.0, _USUAL)
    return fig


def _whiskers(errors: pd.Series) -> dict[str, object]:
    """The thin lines of the 95% ranges, none where a range is not known."""
    return {"array": errors, "color": _USUAL, "thickness": 1.5, "width": 4}


def strength_levels(
    levels: pd.DataFrame,
    usual: float,
    *,
    decimals: int,
    signed: bool = True,
    favorable: Literal["up", "down"] | None = None,
) -> go.Figure:
    """The ``average`` after each group of signals, by its name, against ``usual``, that of every
    bar. ``error`` is half the 95% range, ``likely`` that range as text and ``clear`` whether
    ``usual`` is outside it, drawn darker. What cannot be below zero is not ``signed``."""
    average, error = levels["average"], levels["error"]
    reach = error.fillna(0.0)  # a bar without a range still has its height
    low, high = (average - reach).min(), (average + reach).max()
    fig = _signal_figure(min(low, usual, 0.0), max(high, usual, 0.0), f".{decimals}~%")
    if low >= 0:
        fig.update_yaxes(range=[0.0, fig.layout.yaxis.range[1]])
    _bars_with_ranges(
        fig,
        average,
        error,
        levels["clear"],
        customdata=levels["likely"],
        hovertemplate=(
            f"%{{x}}: %{{y:{'+' if signed else ''}.{decimals}%}}<br>"
            "95% range of the difference: %{customdata}<extra></extra>"
        ),
    )
    fig.add_hline(y=usual, line={"color": _USUAL, "width": 2, "dash": "dash"})
    _name_at_end(fig, "Average bar", usual, _USUAL)
    fig.update_layout(margin_b=36)
    _name_favorable(fig, favorable)
    return fig


def strength_slopes(
    slopes: pd.DataFrame,
    *,
    decimals: int,
    favorable: Literal["up", "down"] | None = None,
) -> go.Figure:
    """The ``slope`` for each number of bars later, by the axis label: a dot, filled where all of
    its 95% range is on one side of zero, ``clear``. ``after`` and ``likely`` are for the hover."""
    slope, error = slopes["slope"], slopes["error"]
    low, high = (slope - error).min(), (slope + error).max()
    fig = _signal_figure(min(low, 0.0), max(high, 0.0), f".{decimals}~%")
    fig.add_hline(y=0.0, line={"color": _USUAL, "width": 1.5})
    fig.add_trace(
        go.Scatter(
            x=slopes.index,
            y=slope,
            mode="markers",
            marker={
                "color": [_ACCENT if clear else "#ffffff" for clear in slopes["clear"]],
                "size": 9,
                "line": {"color": _ACCENT, "width": 2},
            },
            error_y=_whiskers(error),
            customdata=slopes[["after", "likely", "shown"]],
            hovertemplate=(
                "%{customdata[0]} after: %{customdata[2]}<br>95% range: %{customdata[1]}"
                "<extra></extra>"
            ),
        )
    )
    _name_at_end(fig, "No difference", 0.0, _USUAL)
    fig.update_xaxes(
        type="category", title_text="Bars after the signal", range=[-0.5, len(slopes) - 0.5]
    )
    _name_favorable(fig, favorable)
    return fig


def strength_gained(gained: pd.Series, span: Span, *, decimals: int) -> go.Figure:
    """Out-of-sample R² as it added up over time, against forecasts without the signal, zero."""
    fig = _dated_figure(
        gained.min(),
        gained.max(),
        span,
        decimals=decimals,
        zero="",  # named below, clear of the other line's name
    )
    fig.add_trace(
        go.Scatter(
            x=_local(gained.index),
            y=gained,
            mode="lines",
            line={"color": _ACCENT, "width": 2.5},
            hovertemplate=f"Up to %{{x|%Y-%m-%d}}: %{{y:+.{decimals}%}}<extra></extra>",
        )
    )
    _name_lines(
        fig,
        [("With signal", gained, _ACCENT), ("No signal", pd.Series([0.0]), _USUAL)],
    )
    return fig


def _local(times: object) -> pd.DatetimeIndex:
    """Times as the reader's clock shows them, for Plotly, which knows no time zones."""
    return pd.DatetimeIndex([tz.local(each).tz_localize(None) for each in times])


def signal_distribution(shares: pd.DataFrame, *, compared: bool) -> go.Figure:
    """``EffectAt.shares`` as bars for the signals and, where they are ``compared``, an
    outline for all bars."""
    edges = [*shares["low"], shares["high"].iloc[-1]]
    top = shares[["signals", "usual"]].max().max()
    fig = _signal_figure(0.0, top, ".2~%")
    fig.update_layout(
        bargap=0,
        barmode="overlay",
        yaxis_range=[0, 1.12 * top],
        margin={"r": 24, "t": 30},
        showlegend=True,
        legend={
            "orientation": "h",
            "x": 1,
            "xanchor": "right",
            "y": 1.02,
            "yanchor": "bottom",
            "itemclick": False,
            "itemdoubleclick": False,
        },
    )
    zero = {"color": "#9aabb5", "width": 1}
    fig.add_shape(type="line", x0=0, x1=0, y0=0, y1=1.12 * top, line=zero, layer="below")
    fig.update_yaxes(title_text="Share")
    # As many decimals as say where an edge is.
    places = next(n for n in range(12) if np.allclose(np.round(100 * edges[0], n), 100 * edges[0]))
    at_edge = [f"{edge:+.{places}%}" for edge in edges]
    names = [f"{low} to {high}" for low, high in pairwise(at_edge)]
    ends = {
        0: (f"{at_edge[1]} or lower", "left"),
        len(shares) - 1: (f"{at_edge[-2]} or higher", "right"),
    }
    for at, (name, side) in ends.items():
        if shares["beyond"].iloc[at]:
            names[at] = name
            # It is wider than its bar, so it stands clear of the next one too.
            near = slice(0, 2) if side == "left" else slice(-2, None)
            fig.add_annotation(
                text=name,
                x=edges[0] if side == "left" else edges[-1],
                y=shares[["signals", "usual"]].iloc[near].max(axis=None),
                xanchor=side,
                yanchor="bottom",
                yshift=2,
                showarrow=False,
            )
    others = [f"<br>{share:.1%} of all bars" if compared else "" for share in shares["usual"]]
    fig.add_trace(
        go.Bar(
            x=(shares["low"] + shares["high"]) / 2,
            y=shares["signals"],
            width=shares["high"] - shares["low"],
            name="With signal",
            marker={"color": "rgba(8, 127, 140, 0.45)", "line": {"color": "#ffffff", "width": 1}},
            customdata=np.column_stack([names, others]),
            hovertemplate=(
                "%{customdata[0]}<br>%{y:.1%} of signals%{customdata[1]}<extra></extra>"
            ),
        )
    )
    if compared:
        outline = shares["usual"]
        fig.add_trace(
            go.Scatter(
                x=[edges[0], *edges, edges[-1]],
                y=[0.0, *outline, outline.iloc[-1], 0.0],
                mode="lines",
                name="All bars",
                line={"color": _USUAL, "width": 2, "shape": "hv"},
                hoverinfo="skip",
                showlegend=False,
            )
        )
        # Drawn for the legend alone, whose mark for a line would not look like an outline.
        hollow = {"color": "rgba(0, 0, 0, 0)", "line": {"color": _USUAL, "width": 2}}
        fig.add_trace(go.Bar(x=[None], y=[None], name="All bars", marker=hollow))
    fig.update_xaxes(
        range=[edges[0], edges[-1]],
        tickformat="~%",
        labelalias=_hyphens(edges[0], edges[-1]),
        title_text="Price change",
    )
    return fig


def _plain(fig: go.Figure, *, height: int) -> None:
    """The console's Plotly look: white plot, light grid, Inter text."""
    fig.update_layout(
        height=height,
        margin={"l": 48, "r": 24, "t": 24, "b": 40},
        template="plotly_white",
        paper_bgcolor="#ffffff",
        plot_bgcolor="#ffffff",
        font={"family": "Inter, system-ui, sans-serif", "size": TEXT_SIZE, "color": "#47606d"},
        hoverlabel={"bgcolor": "#ffffff", "font_color": "#172b35", "bordercolor": "#dbe4e9"},
    )
    # Plotly sets an axis's title larger than its labels.
    fig.update_xaxes(gridcolor="#edf1f4", automargin=True, title_font_size=TEXT_SIZE)
    fig.update_yaxes(gridcolor="#edf1f4", automargin=True, title_font_size=TEXT_SIZE)


# Fewer distinct values than this do not say how wide a histogram's bars should be: Plotly
# gives a single one a bar from 50 points below it to 50 above.
_FEW_VALUES = 5


def histogram(values: pd.Series, label: str, counted: str) -> go.Figure:
    """How often each range of ``values`` occurs, in whole numbers of what is ``counted``.

    A few values get narrow bars on an axis that runs from zero, so a bar's place says how
    far from zero its value is.
    """
    fig = go.Figure(go.Histogram(x=values, name=label, nbinsx=40, marker_color=_EQUITY_COLOR))
    _plain(fig, height=300)
    fig.update_layout(bargap=0.05)
    if values.nunique() < _FEW_VALUES:
        low, high = min(values.min(), 0.0), max(values.max(), 0.0)
        width = (high - low) / 40 or 0.001
        first = np.floor(low / width) * width
        fig.update_traces(xbins={"start": first, "end": high + width, "size": width})
        fig.update_xaxes(range=[low - 2 * width, high + 2 * width])
    # Plotly draws no more bars than these, so its highest is about this one's or above.
    if len(values) and np.histogram(values, bins=40)[0].max() <= _FEW_VALUES:
        fig.update_yaxes(dtick=1)
    fig.update_xaxes(
        title_text=label, tickformat="~%", labelalias=_hyphens(values.min(), values.max())
    )
    fig.update_yaxes(title_text=counted)
    return fig
