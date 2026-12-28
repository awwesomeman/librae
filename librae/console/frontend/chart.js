// Draws one console chart from the spec built in librae/console/charts.py.
//
// Streamlit's component protocol: announce readiness, receive the spec in a
// "streamlit:render" message on every rerun, report the frame height back.
// A rerun with the same series layout updates the data in place, so a reader
// who panned or zoomed keeps the view through an automatic refresh.
//
// A zoomable chart (spec.lazy) works as a TradingView datafeed does: when the
// reader's view nears the end of the bars loaded, or is too narrow for their
// resolution, it sends the span in view as its component value; Python reads
// that span and more on either side at a resolution that fits and sends new bars,
// which replace the old ones with the view kept on the same times. Bars that
// arrive while the reader drags wait until the drag ends, as replacing them
// under the pointer would move the view.
//
// The chart of a run's signals (lazy.opens) counts what is in view in bars, as a
// datafeed's countBack does: a drag past the first bar loaded asks for that many
// more, which a weekend must not use up. A click on a signal's mark, or near one where
// the signals' values have a pane of their own, sends its time back as "pick", beside the
// span last asked for.
(() => {
  "use strict";

  const LWC = window.LightweightCharts;
  const SERIES = {
    candlestick: LWC.CandlestickSeries,
    line: LWC.LineSeries,
    area: LWC.AreaSeries,
    histogram: LWC.HistogramSeries,
  };
  const GLYPHS = { arrowUp: "▲", arrowDown: "▼", circle: "●", square: "■" };
  // Below this many pixels per bar, fill markers run together and only the held ribbon is drawn.
  const MIN_MARKER_SPACING = 5;
  // The widest a candle's place gets: a run of a few bars would otherwise draw them as blocks.
  const MOST_CANDLE_SPACING = 40;
  // A fill's text runs past its marker into the neighbouring bars, so it is drawn only when bars
  // are at least this wide.
  const MIN_TEXT_SPACING = 20;

  const frame = document.getElementById("frame");
  const plot = document.getElementById("plot");
  const readout = document.getElementById("readout");
  const legend = document.getElementById("legend");
  const tip = document.getElementById("tip");

  let chart = null;
  let layout = null;
  let current = null;
  let handles = [];
  let ribbon = null;
  let gapBands = null;
  let signalWindows = [];
  let fillsHidden = false;
  let markersByTime = new Map();
  // The last span asked for, so one is never asked twice in a row, and that span with the mark
  // last clicked, as sent; how often a drag was followed up; a view to show once the
  // answer to a button's request arrives; set while the chart moves its own view.
  let lastSent = null;
  let asked = null;
  // The key of the span on its way with when it was sent, as an answer can fail to come, and
  // whether the pointer is down, with the spec that waits for it.
  let flying = null;
  let pressed = false;
  let held = null;
  let picked;
  let followUps = 0;
  let pendingView = null;
  let moving = false;
  let askTimer = null;
  // Whether the reader has panned or zoomed since the chart opened; until then a chart that
  // opens on all its data fits it again whenever the plot is resized, as it is when the frame
  // first gets its width.
  let touched = false;
  // An ask for another resolution waits this long after the last zoom step, and one for more
  // bars after an answer until the view has settled.
  const ASK_DELAY_MS = 150;
  // An ask not answered for this long no longer keeps the chart from asking again.
  const ANSWER_MS = 10_000;
  // How many views of bars are left on a side when the chart asks for more there. Python gives
  // queries.SPARE_VIEWS to a chart that counts in bars and one to the others.
  const spare = () => (countsBars() ? 2 : 0.5);

  function post(type, fields) {
    window.parent.postMessage({ isStreamlitMessage: true, type, ...fields }, "*");
  }

  function pad(n) {
    return String(n).padStart(2, "0");
  }

  function formatTime(seconds) {
    const d = new Date(seconds * 1000);
    return (
      `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ` +
      `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`
    );
  }

  function precisionFor(rows, column) {
    const last = rows.length ? Math.abs(rows[rows.length - 1][column]) : 1;
    // Zero says nothing of the scale, and eight decimals would draw a flat curve's axis at 1e-8.
    if (last >= 10 || last === 0) return 2;
    if (last >= 0.1) return 4;
    return 8;
  }

  // Worked out once for a series that does not come with it, as every label asks for it.
  function precision(series) {
    series.digits ??= digitsOf(series);
    return series.digits;
  }

  function digitsOf(series) {
    if (series.percent) return 2;
    if (series.type === "candlestick") return precisionFor(series.data, 4);
    // Cents say nothing on a curve of an account's money that runs to thousands.
    const most = series.data.reduce((largest, [, value]) => Math.max(largest, Math.abs(value)), 0);
    return most >= 1_000 ? 0 : precisionFor(series.data, 1);
  }

  function format(series, value) {
    if (value === undefined || value === null) return "–";
    const digits = precision(series);
    const text = value.toLocaleString("en-US", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
    return series.percent ? `${text}%` : text;
  }

  function priceFormat(series) {
    const digits = precision(series);
    return {
      type: "custom",
      minMove: Math.pow(10, -digits),
      formatter: (value) => format(series, value),
    };
  }

  function rows(series, spec) {
    if (series.type === "candlestick") {
      return series.data.map(([time, open, high, low, close]) => ({ time, open, high, low, close }));
    }
    // What a click on a signal's value sends, and the chosen one's bar in the marks' darker colour.
    const joined = spec.joined && series.type === "histogram" ? spec.joined : {};
    return series.data.map(([time, value, pick]) => ({
      time,
      value,
      ...(pick !== undefined && { pick }),
      ...(time === joined.time && { color: joined.color }),
    }));
  }

  function options(series) {
    const common = {
      priceFormat: priceFormat(series),
      priceLineVisible: false,
      lastValueVisible: series.latest !== false,
      title: "",
    };
    if (series.type === "candlestick") {
      return {
        ...common,
        upColor: series.up,
        downColor: series.down,
        borderUpColor: series.up,
        borderDownColor: series.down,
        wickUpColor: series.up,
        wickDownColor: series.down,
      };
    }
    if (series.type === "area") {
      return {
        ...common,
        lineColor: series.color,
        lineWidth: 1,
        topColor: series.fill,
        bottomColor: series.fill,
        invertFilledArea: series.invert === true,
      };
    }
    if (series.type === "histogram") return { ...common, color: series.color };
    return { ...common, color: series.color, lineWidth: 2 };
  }

  function showReadout(time, values) {
    const parts = [];
    if (time !== undefined) parts.push(`<span>${formatTime(time)} ${escape(current.timezone)}</span>`);
    current.series.forEach((series, index) => {
      const point = values[index];
      if (series.type === "candlestick") {
        for (const key of ["open", "high", "low", "close"]) {
          const label = key[0].toUpperCase();
          parts.push(`<span>${label} <b>${format(series, point && point[key])}</b></span>`);
        }
      } else {
        const swatch = `<span class="swatch" style="background:${series.color}"></span>`;
        const value = format(series, point && point.value);
        parts.push(`<span>${swatch}${escape(series.name)} <b>${value}</b></span>`);
      }
    });
    readout.innerHTML = parts.join("");
  }

  function lastReadout() {
    // Bars loaded past the right edge of a view that counts in bars are not its latest.
    const range = countsBars() && chart.timeScale().getVisibleLogicalRange();
    const values = handles.map(({ data }) =>
      data[range ? Math.max(0, Math.min(data.length - 1, Math.floor(range.to))) : data.length - 1]);
    const times = values.filter(Boolean).map((point) => point.time);
    showReadout(times.length ? Math.max(...times) : undefined, values);
  }

  function escape(text) {
    const span = document.createElement("span");
    span.textContent = text;
    return span.innerHTML;
  }

  function drawLegend(markers) {
    // One entry per legend name; the two exits share one, shown with both arrows.
    const seen = new Map();
    for (const marker of markers) {
      const name = marker.legend ?? marker.label;
      if (!seen.has(name)) seen.set(name, { color: marker.color, glyphs: new Set() });
      seen.get(name).glyphs.add(GLYPHS[marker.shape]);
    }
    const items = [...seen].map(
      ([name, { color, glyphs }]) =>
        `<span><span class="mark" style="color:${color}">${[...glyphs].join("")}</span>${escape(name)}</span>`,
    );
    const held = current.held;
    if (held) {
      for (const side of [held.long, held.short]) {
        items.push(
          `<span><span class="band" style="background:${side.color}"></span>` +
            `${escape(side.label)}</span>`,
        );
      }
    }
    const position = current.position;
    if (position) {
      items.push(`<span><span class="mark" style="color:${position.color}">&#9548;</span>${escape(position.label)}</span>`);
    }
    // The kinds of change marked by a line, each once.
    const kinds = new Map((current.boundaries ?? []).map(({ kind, color }) => [kind, color]));
    for (const [kind, color] of kinds) {
      items.push(`<span><span class="mark" style="color:${color}">&#9474;</span>${escape(kind)}</span>`);
    }
    legend.innerHTML = items.join("");
  }

  function signed(value, digits, suffix) {
    const text = Math.abs(value).toLocaleString("en-US", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    });
    return `${value < 0 ? "-" : "+"}${text}${suffix}`;
  }

  // One fill, as the tooltip lists it: what it was, when and at what price,
  // and for a close what the trade realized.
  function fillHtml(marker) {
    const row = (label, value) => `<div><span>${label}</span><b>${value}</b></div>`;
    const rows = [
      `<div class="tip-title"><span class="mark" style="color:${marker.color}">` +
        `${GLYPHS[marker.shape]}</span>${escape(marker.label)}</div>`,
      row("Time", `${formatTime(marker.at ?? marker.time)} ${escape(current.timezone)}`),
      row("Price", format(current.series[0], marker.price)),
    ];
    if (marker.quantity !== undefined) {
      const quantity = marker.quantity.toLocaleString("en-US", { maximumFractionDigits: 8 });
      rows.push(row("Quantity", quantity));
    }
    if (marker.pnl !== undefined) rows.push(row("Realized P&L", signed(marker.pnl, 2, "")));
    if (marker.net_return !== undefined) rows.push(row("Net return", signed(marker.net_return, 2, "%")));
    if (marker.reason !== undefined) rows.push(row("Reason", escape(marker.reason)));
    return rows.join("");
  }

  function isFill(marker) {
    return marker.quantity !== undefined;
  }

  // Markers have no tooltip of their own: the crosshair snaps to the bar a
  // marker sits on, so the fills of the bar under it are listed beside it.
  function hideTip() {
    tip.style.display = "none";
  }

  function showTip(param) {
    const point = param.point;
    const inside =
      point && point.x >= 0 && point.y >= 0 && point.x <= plot.clientWidth && point.y <= plot.clientHeight;
    const found = param.time === undefined || !inside ? undefined : markersByTime.get(param.time);
    const hits = found && (fillsHidden ? found.filter((marker) => !isFill(marker)) : found);
    const band = inside && param.paneIndex === 0 ? gapAt(param.point.x) : undefined;
    // Several daily samples can share a pixel when the whole deployment fits on screen.
    const boundaries = inside && current.boundaries?.filter(({ time }) => {
      const x = chart.timeScale().timeToCoordinate(time);
      return x !== null && Math.abs(x - point.x) <= 3;
    });
    if ((!hits || !hits.length) && !band && !boundaries?.length) {
      hideTip();
      return;
    }
    if (boundaries?.length) {
      tip.innerHTML = boundaries.map(({ kind, lines }) =>
        `<div class="tip-title">${escape(kind)}</div>` +
        `<div class="tip-note" style="overflow-wrap:anywhere">${lines.map(escape).join("<br>")}</div>`
      ).join('<hr class="tip-rule">');
    } else if (hits?.length) {
      tip.innerHTML = hits.map(fillHtml).join('<hr class="tip-rule">');
    } else {
      tip.innerHTML = band.lines.map((line) => `<div class="tip-title">${escape(line)}</div>`).join("") +
        `<div class="tip-note">${escape(current.gaps.note)}</div>`;
    }
    tip.style.display = "block";
    const gap = 14;
    const room = plot.clientWidth - tip.offsetWidth;
    const left = param.point.x + gap <= room ? param.point.x + gap : param.point.x - gap - tip.offsetWidth;
    const top = param.point.y - tip.offsetHeight / 2;
    tip.style.left = `${Math.max(0, Math.min(room, left))}px`;
    tip.style.top = `${Math.max(0, Math.min(plot.clientHeight - tip.offsetHeight, top))}px`;
  }

  // A data gap's band under the pointer, as its lines; the band is drawn between the equity
  // points around the missing sessions.
  function gapAt(x) {
    if (!current.gaps) return undefined;
    for (const [from, to, lines] of current.gaps.bands) {
      const [a, b] = [chart.timeScale().timeToCoordinate(from), chart.timeScale().timeToCoordinate(to)];
      if (a !== null && b !== null && x >= a && x <= Math.max(b, a + 2)) return { lines };
    }
    return undefined;
  }

  // The markers as the series takes them, with the text each would show, formatted once.
  let placed = [];
  let shown = null;

  function setMarkers(markers) {
    hideTip();
    markersByTime = new Map();
    // One kind of signal, which the page names, needs no legend entry or tooltip.
    const unnamed = markers.filter((marker) => marker.pick === undefined);
    for (const marker of unnamed) {
      if (!markersByTime.has(marker.time)) markersByTime.set(marker.time, []);
      markersByTime.get(marker.time).push(marker);
    }
    drawLegend(unnamed);
    // A buy sits below its bar and a sell above it, so no fill covers a candle;
    // anything else sits on its price. The fill's own price stays in the tooltip.
    placed = markers.map((marker) => ({
      fill: isFill(marker),
      point: {
        time: marker.time,
        position: marker.placement,
        price: marker.price,
        shape: marker.shape,
        color: marker.color,
        size: marker.quantity !== undefined ? 0.5 : 1,
        ...(marker.pick !== undefined && { id: String(marker.pick), size: marker.text ? 1.2 : 0.7 }),
      },
      text: marker.text ?? "",
    }));
    shown = null;
    if (!placed.length && handles.length && handles[0].markers) handles[0].markers.setMarkers([]);
  }

  // A fill's text is its side and size. It is drawn only where it fits: when the
  // nearest other marker, on either side, is farther away than the text is wide and the text
  // stays inside the plot, so it never covers a neighbouring marker or its text. A phone-width
  // plot shows fewer of them, or none; the fill's details stay in the tooltip. Markers are in
  // time order, so only the neighbours are compared, and the series is touched only when the
  // set of texts drawn changes. Run whenever the view or the plot's size changes.
  const CHAR_WIDTH = 7;
  function barSpacing() {
    const scale = chart.timeScale();
    const [a, b] = [scale.logicalToCoordinate(0), scale.logicalToCoordinate(1)];
    return a === null || b === null ? Infinity : Math.abs(b - a);
  }

  function placeMarkers() {
    if (!handles.length || !placed.length) return;
    const spacing = barSpacing();
    const tight = spacing < MIN_MARKER_SPACING;
    fillsHidden = tight && placed.some(({ fill }) => fill);
    const xs = placed.map(({ point }) => chart.timeScale().timeToCoordinate(point.time));
    const edge = chart.timeScale().width();
    const visible = placed.map(({ text }, index) => {
      if (!text || xs[index] === null) return false;
      if (placed[index].fill && spacing < MIN_TEXT_SPACING) return false;
      // Centred on its marker, the text needs half its width to each edge of the plot.
      let room = 2 * Math.min(xs[index], edge - xs[index]);
      for (const at of [index - 1, index + 1]) {
        if (at >= 0 && at < xs.length && xs[at] !== null) room = Math.min(room, Math.abs(xs[at] - xs[index]));
      }
      return text.length * CHAR_WIDTH <= room;
    });
    const key = visible.map(Number).join("") + (fillsHidden ? "|" : "");
    if (key === shown) return;
    shown = key;
    const points = placed
      .map(({ point, text, fill }, index) => ({ point, fill, text: visible[index] ? text : "" }))
      .filter(({ fill }) => !(fillsHidden && fill))
      .map(({ point, text }) => ({ ...point, text }));
    const target = handles[0];
    // Markers beside a bar would otherwise pad the price axis to make room for them, squashing
    // the candles; the axis's own margins leave room for them.
    if (target.markers) target.markers.setMarkers(points);
    else target.markers = LWC.createSeriesMarkers(target.api, points, { autoScale: false });
  }

  // The view opens on the newest bars, or from the bar an open position was
  // entered on when that is older, so the entry is never off-screen.
  function showRecent() {
    const count = Math.max(0, ...handles.map(({ data }) => data.length));
    // A phone-width chart shows fewer bars, so each candle stays readable.
    const shown = Math.min(current.recent, Math.max(30, Math.floor(plot.clientWidth / 6)));
    let from = count - shown;
    if (current.focus_from !== null && current.focus_from !== undefined) {
      const entry = handles[0].data.findIndex((row) => row.time >= current.focus_from);
      // A margin before the entry keeps its marker and label inside the view.
      if (entry >= 0) from = Math.min(from, entry - Math.max(3, Math.round((count - entry) * 0.04)));
    }
    if (from > 0) {
      chart.timeScale().setVisibleLogicalRange({ from, to: count + 2 });
    } else {
      chart.timeScale().fitContent();
    }
  }

  // The open position: a dashed line at its entry price in the colour of its result's sign.
  // Its size and result are in the legend, as text on the line would cover markers.
  function setPosition(position) {
    if (!handles.length) return;
    const target = handles[0];
    if (target.line) {
      target.api.removePriceLine(target.line);
      target.line = null;
    }
    if (!position) return;
    target.line = target.api.createPriceLine({
      price: position.price,
      color: position.color,
      lineWidth: 1,
      lineStyle: LWC.LineStyle.Dashed,
      axisLabelVisible: true,
    });
  }

  // While a position is held, a thin ribbon along the bottom of the price pane shows its side:
  // one rectangle per stretch of held bars, from the left edge of the first to the right edge
  // of the last, so it has no seams. A series primitive draws it over the plot rather than as a
  // series, so it never takes part in the price axis's fit.
  const RIBBON_HEIGHT = 5;
  function ribbonPrimitive() {
    let held = null;
    let redraw = () => {};
    const view = {
      zOrder: () => "top",
      renderer: () => ({
        draw(target) {
          if (!held) return;
          target.useBitmapCoordinateSpace(({ context, bitmapSize, horizontalPixelRatio, verticalPixelRatio }) => {
            const half = barSpacing() / 2;
            const edge = isFinite(half) ? half : 0;
            const height = Math.round(RIBBON_HEIGHT * verticalPixelRatio);
            for (const [first, last, side] of held.runs) {
              const [a, b] = [chart.timeScale().timeToCoordinate(first), chart.timeScale().timeToCoordinate(last)];
              if (a === null || b === null) continue;
              const left = Math.max(0, Math.round((a - edge) * horizontalPixelRatio));
              const right = Math.min(bitmapSize.width, Math.round((b + edge) * horizontalPixelRatio));
              if (right <= left) continue;
              context.fillStyle = (side > 0 ? held.long : held.short).color;
              context.fillRect(left, bitmapSize.height - height, right - left, height);
            }
          });
        },
      }),
    };
    return {
      paneViews: () => [view],
      attached: ({ requestUpdate }) => {
        redraw = requestUpdate;
      },
      set(next) {
        held = next;
        redraw();
      },
    };
  }

  // Data gaps and run boundaries sit behind the series and never affect the price axis's fit.
  function gapPrimitive() {
    let bands = [];
    let redraw = () => {};
    const view = {
      zOrder: () => "bottom",
      renderer: () => ({
        draw(target) {
          target.useBitmapCoordinateSpace(({ context, bitmapSize, horizontalPixelRatio }) => {
            for (const { time, color, width } of current.boundaries ?? []) {
              const x = chart.timeScale().timeToCoordinate(time);
              if (x === null) continue;
              context.fillStyle = color;
              context.fillRect(Math.round(x * horizontalPixelRatio), 0,
                Math.ceil(width * horizontalPixelRatio), bitmapSize.height);
            }
            context.fillStyle = "rgba(197, 138, 27, 0.16)";
            for (const [from, to] of bands) {
              const [a, b] = [chart.timeScale().timeToCoordinate(from), chart.timeScale().timeToCoordinate(to)];
              if (a === null || b === null) continue;
              const left = Math.round(a * horizontalPixelRatio);
              const right = Math.max(left + 2, Math.round(b * horizontalPixelRatio));
              context.fillRect(left, 0, Math.min(bitmapSize.width, right) - left, bitmapSize.height);
            }
          });
        },
      }),
    };
    return {
      paneViews: () => [view],
      attached: ({ requestUpdate }) => {
        redraw = requestUpdate;
      },
      set(next) {
        bands = next ? next.bands : [];
        redraw();
      },
    };
  }

  // The stretch measured after a signal, shaded, and a dashed line where the market had been
  // closed or the contract changed, both named in the plot. A name with no room of its own is
  // left out, and so are the lines of short closures where they would crowd the plot.
  // Each pane is drawn on by its own; below the candles the window and the lines have no names, and
  // the ``pane`` has its own.
  function signalPrimitive(series, pane) {
    let shown = { window: null, breaks: [], joined: null };
    let redraw = () => {};
    const LINE = 16;
    const NAMES = '500 12px Inter, system-ui, sans-serif';
    const MIN_BREAK_SPACING = 40;
    const view = {
      zOrder: () => "bottom",
      renderer: () => ({
        draw(target) {
          target.useMediaCoordinateSpace(({ context, mediaSize }) => {
            const scale = chart.timeScale();
            const half = isFinite(barSpacing()) ? barSpacing() / 2 : 0;
            context.font = NAMES;
            context.textBaseline = "alphabetic";
            if (shown.window) {
              const [a, b] = [scale.timeToCoordinate(shown.window.from), scale.timeToCoordinate(shown.window.to)];
              if (a !== null && b !== null) {
                const [left, right] = [Math.max(0, a - half), Math.min(mediaSize.width, b + half)];
                context.fillStyle = shown.window.color;
                context.globalAlpha = 0.08;
                context.fillRect(left, 0, right - left, mediaSize.height);
                context.globalAlpha = 1;
                if (!pane && context.measureText(shown.window.label).width < right - left) {
                  context.textAlign = "center";
                  context.fillText(shown.window.label, (left + right) / 2, LINE);
                }
              }
            }
            let taken = 0;
            const inside = shown.breaks
              .map(({ time, label, major }) => ({ x: scale.timeToCoordinate(time), label, major }))
              .filter(({ x }) => x !== null && x >= 0 && x <= mediaSize.width);
            const crowded = inside.length > 1 &&
              (inside.at(-1).x - inside[0].x) / (inside.length - 1) < MIN_BREAK_SPACING;
            const lines = crowded ? inside.filter(({ major }) => major) : inside;
            for (const { x, label } of lines) {
              const edge = Math.round(x - half) + 0.5;
              context.strokeStyle = "#8a9aa4";
              context.setLineDash([3, 4]);
              context.beginPath();
              // From below the window's own name.
              context.moveTo(edge, pane ? 0 : LINE + 8);
              context.lineTo(edge, mediaSize.height);
              context.stroke();
              context.setLineDash([]);
              if (pane) continue;
              const width = context.measureText(label).width;
              // Beside its line, on the side with room.
              const start = edge + 8 + width <= mediaSize.width ? edge + 8 : edge - 8 - width;
              if (start < taken) continue;
              context.textAlign = "left";
              context.fillStyle = "#5a6d7b";
              context.fillText(label, start, mediaSize.height - 8);
              taken = start + width + 12;
            }
            if (shown.joined) joinTo(context, mediaSize);
          });
        },
      }),
    };
    // The pane's name, clear of what is drawn under it.
    const name = {
      zOrder: () => "top",
      renderer: () => ({
        draw(target) {
          target.useMediaCoordinateSpace(({ context }) => {
            context.font = NAMES;
            context.fillStyle = "#ffffff";
            context.fillRect(0, 0, context.measureText(pane).width + 6, LINE + 5);
            context.fillStyle = "#47606d";
            context.fillText(pane, 0, LINE);
          });
        },
      }),
    };
    // The line from the mark on the chosen signal's candle down to its value, where it ends in a dot
    // on a line of values. A bar is its own mark.
    function joinTo(context, mediaSize) {
      const { time, color, below } = shown.joined;
      const x = chart.timeScale().timeToCoordinate(time);
      const row = series.data.find((each) => each.time === time);
      const y = row && series.api.priceToCoordinate(pane ? row.value : row.low);
      if (x === null || y === null || y === undefined) return;
      context.strokeStyle = context.fillStyle = color;
      context.beginPath();
      context.moveTo(x, pane ? 0 : y + below);
      context.lineTo(x, pane ? y : mediaSize.height);
      context.stroke();
      if (!pane || series.api.seriesType() !== "Line") return;
      context.beginPath();
      context.arc(x, y, 5, 0, 2 * Math.PI);
      context.fill();
      context.strokeStyle = "#ffffff";
      context.lineWidth = 2;
      context.stroke();
      context.lineWidth = 1;
    }
    return {
      paneViews: () => (pane ? [view, name] : [view]),
      attached: ({ requestUpdate }) => {
        redraw = requestUpdate;
      },
      set({ window, breaks, joined }) {
        shown = { window: window ?? null, breaks: breaks ?? [], joined: joined ?? null };
        redraw();
      },
    };
  }

  // A view as times, in the chart's seconds. A logical index past either end of the data is
  // whitespace, which counts in whole bars of the data's step from the nearest point.
  function timeAt(logical) {
    const data = handles[0].data;
    const step = current.lazy.step;
    const last = data.length - 1;
    if (logical <= 0) return data[0].time + logical * step;
    if (logical >= last) return data[last].time + (logical - last) * step;
    const index = Math.floor(logical);
    return data[index].time + (logical - index) * (data[index + 1].time - data[index].time);
  }

  function logicalAt(time) {
    const data = handles[0].data;
    const step = current.lazy.step;
    const last = data.length - 1;
    if (time <= data[0].time) return (time - data[0].time) / step;
    if (time >= data[last].time) return last + (time - data[last].time) / step;
    let low = 0;
    let high = last;
    while (high - low > 1) {
      const middle = (low + high) >> 1;
      if (data[middle].time <= time) low = middle;
      else high = middle;
    }
    return low + (time - data[low].time) / (data[high].time - data[low].time);
  }

  function viewTimes() {
    const range = chart.timeScale().getVisibleLogicalRange();
    if (!range || !handles[0].data.length) return null;
    return [timeAt(range.from), timeAt(range.to)];
  }

  function showTimes([from, to]) {
    moving = true;
    chart.timeScale().setVisibleLogicalRange({ from: logicalAt(from), to: logicalAt(to) });
    requestAnimationFrame(() => requestAnimationFrame(() => { moving = false; }));
  }

  function countsBars() {
    return Boolean(current.lazy && current.lazy.opens);
  }

  // Each end of a view that counts in bars: a time within the data, and how far past the data
  // the view goes on from it, in seconds of bars.
  function viewEnds() {
    const range = chart.timeScale().getVisibleLogicalRange();
    const data = handles[0].data;
    if (!range || !data.length) return null;
    return [range.from, range.to].map((at) => {
      const held = Math.max(0, Math.min(data.length - 1, at));
      return { time: timeAt(held), past: (at - held) * current.lazy.step };
    });
  }

  function showEnds(ends) {
    const [from, to] = ends.map(({ time, past }) => logicalAt(time) + past / current.lazy.step);
    moving = true;
    chart.timeScale().setVisibleLogicalRange({ from, to });
    requestAnimationFrame(() => requestAnimationFrame(() => { moving = false; }));
  }

  function showOpening() {
    const [first, last] = current.lazy.opens;
    chart.timeScale().setVisibleLogicalRange({ from: logicalAt(first) - 0.5, to: logicalAt(last) + 0.5 });
  }

  // A longer view could not be read whole. Setting the limit moves the view, so it is put back.
  function limitZoom() {
    const scale = chart.timeScale();
    const { longest, step } = current.lazy;
    const spacing = Math.max(0.5, (scale.width() * step) / longest);
    if (spacing === scale.options().minBarSpacing) return;
    const range = scale.getVisibleLogicalRange();
    scale.applyOptions({ minBarSpacing: spacing });
    if (range) scale.setVisibleLogicalRange(range);
  }

  function barsInView() {
    const range = chart.timeScale().getVisibleLogicalRange();
    return (range.to - range.from) * current.lazy.step;
  }

  function send(span) {
    asked = span;
    const value = picked === undefined ? span : { ...span, pick: picked };
    post("streamlit:setComponentValue", { value, dataType: "json" });
  }

  function ask(range, view) {
    const span = [Math.floor(range[0]), Math.ceil(range[1])];
    const key = JSON.stringify(span);
    if (key === lastSent) return;
    lastSent = key;
    flying = { key, at: Date.now() };
    pendingView = view ? { key, view } : null;
    send({ from: span[0], to: span[1], ...(countsBars() && { length: Math.round(barsInView()) }) });
  }

  // Whether the view is short enough that Python would read it at a finer resolution
  // (lazy.finer_below seconds, which Python sets from the same rule it reads by).
  function isCoarse(view) {
    const finer = current.lazy.finer_below;
    return finer !== null && (countsBars() ? barsInView() : view[1] - view[0]) < finer;
  }

  // Whether few bars are left past an end of the view where the series goes on. Python limits
  // what it reads at a time, so a view it could not give as many is not asked for again until
  // it has moved, unless it shows no bars at an end.
  function runsShort(view) {
    const data = handles[0].data;
    const { from, to } = chart.timeScale().getVisibleLogicalRange();
    const [first, last] = [data[0].time, data[data.length - 1].time];
    const [start, end] = current.lazy.bounds;
    const length = view[1] - view[0];
    const [earlier, later] = countsBars()
      ? [from / (to - from), (data.length - 1 - to) / (to - from)]
      : [(view[0] - first) / length, (last - view[1]) / length];
    const left = Math.min(
      start === null || first > start ? earlier : Infinity,
      end === null || last < end ? later : Infinity,
    );
    if (left >= spare()) return false;
    return left < -0.02 || !asked || Math.abs(view[0] - asked.from) > length / 4;
  }

  function isWaiting() {
    return flying !== null && Date.now() - flying.at < ANSWER_MS;
  }

  // Ask for the span in view when the bars loaded no longer serve it. What is on its way may
  // bring the bars it runs short of, so the chart looks again once that is here.
  function askIfNeeded() {
    if (!current.lazy || moving || !handles[0].data.length) return;
    const view = viewTimes();
    if (view && (isCoarse(view) || (!isWaiting() && runsShort(view)))) ask(view);
  }

  // Only the reader's own pan or zoom asks: the view a chart opens on keeps the bars it opened
  // with, which follow the span shown or the spacing of its trades.
  function scheduleAsk() {
    if (!current || !current.lazy || moving || !touched) return;
    followUps = 0;
    clearTimeout(askTimer);
    const view = handles[0].data.length && viewTimes();
    if (view && countsBars() && !isCoarse(view)) askIfNeeded();
    else askTimer = setTimeout(askIfNeeded, ASK_DELAY_MS);
  }

  // The view may have moved on while an answer was on its way, and few of the bars it asked for
  // exist where the market was closed for most of that time.
  function followUp() {
    if (!touched || followUps >= 5) return;
    followUps += 1;
    clearTimeout(askTimer);
    askTimer = setTimeout(askIfNeeded, ASK_DELAY_MS);
  }

  // The signal whose value is nearest to a time, by its own.
  function nearestValue(time) {
    const data = handles[1].data;
    if (time === undefined || !data.length) return undefined;
    const apart = (row) => Math.abs(row.time - time);
    return data.reduce((best, row) => (apart(row) < apart(best) ? row : best)).pick;
  }

  function build(spec) {
    hideTip();
    if (chart) chart.remove();
    handles = [];
    frame.style.height = `${spec.height}px`;
    frame.classList.toggle("bare", spec.bare === true);
    chart = LWC.createChart(plot, {
      autoSize: true,
      layout: {
        background: { type: "solid", color: "#ffffff" },
        textColor: "#47606d",
        fontFamily: 'Inter, system-ui, -apple-system, "Segoe UI", sans-serif',
        fontSize: 13,
        attributionLogo: true,
        panes: { separatorColor: "#e3e9ed" },
      },
      localization: { locale: "en-US" },
      grid: { vertLines: { color: "#f1f4f6" }, horzLines: { color: "#f1f4f6" } },
      rightPriceScale: {
        borderColor: "#e3e9ed",
        // A label at the top or the bottom edge is drawn whole or not at all.
        entireTextOnly: true,
        // The names above and below the candles around a signal need room of their own.
        ...(spec.breaks && { scaleMargins: { top: 0.16, bottom: 0.16 } }),
      },
      timeScale: {
        borderColor: "#e3e9ed",
        timeVisible: true,
        secondsVisible: false,
        // A chart that opens on its whole curve can hold more points than the default fit of
        // two per pixel: daily points across many runs, or years of daily buckets.
        ...(spec.boundaries || spec.fit_all ? { minBarSpacing: 0.001 } : {}),
        ...(spec.series[0].type === "candlestick" && { maxBarSpacing: MOST_CANDLE_SPACING }),
      },
      crosshair: { mode: LWC.CrosshairMode.Normal },
      // A vertical swipe scrolls the page; a horizontal one pans the chart.
      handleScroll: { vertTouchDrag: false },
    });
    // Canvas text is measured when drawn: redraw once the face has loaded.
    if (document.fonts && document.fonts.load) {
      const created = chart;
      document.fonts.load("500 12px Inter").then(() => {
        if (chart === created) chart.applyOptions({ layout: { fontSize: 13 } });
      });
    }
    for (const series of spec.series) {
      const api = chart.addSeries(SERIES[series.type], options(series), series.pane);
      handles.push({ api, data: [] });
    }
    ribbon = ribbonPrimitive();
    handles[0].api.attachPrimitive(ribbon);
    gapBands = gapPrimitive();
    handles[0].api.attachPrimitive(gapBands);
    signalWindows = handles.map((handle, index) => {
      const drawn = signalPrimitive(handle, spec.series[index].pane ? spec.series[index].name : "");
      if (spec.breaks) handle.api.attachPrimitive(drawn);
      return drawn;
    });
    // The signals' chart opens around one of them, not on the newest bars, and reaches back a
    // long way: it can show the bars loaded, not all there are.
    const [latest, all] = [document.getElementById("latest"), document.getElementById("all")];
    const signals = Boolean(spec.breaks);
    latest.textContent = signals ? "Reset view" : "Latest";
    latest.title = signals ? "Back to where the chart opened" : "Scroll to the newest data";
    all.textContent = signals ? "Zoom out" : "All";
    all.title = signals ? "Show every bar loaded so far, and load more" : "Fit all loaded data";
    chart.timeScale().subscribeVisibleLogicalRangeChange(() => {
      placeMarkers();
      if (countsBars() && handles[0].data.length) lastReadout();
      scheduleAsk();
    });
    // Only signals' marks have an id. Where their values have a pane, any place is of the nearest.
    chart.subscribeClick(({ hoveredObjectId, time }) => {
      const pick = current.joined !== undefined && handles[1] ? nearestValue(time) : hoveredObjectId;
      if (pick === undefined) return;
      picked = Number(pick);
      send(asked ?? current.lazy.request ?? {});
    });
    chart.subscribeCrosshairMove((param) => {
      plot.style.cursor = param.hoveredObjectId === undefined ? "" : "pointer";
      showTip(param);
      if (param.time === undefined) {
        lastReadout();
        return;
      }
      showReadout(
        param.time,
        handles.map(({ api }) => param.seriesData.get(api)),
      );
    });
  }

  function fill(spec, fresh) {
    // New bars for a zoomable chart can start elsewhere or have another step, so the view is
    // kept by its times: the reader's own, or the one a button asked for.
    const lazy = !fresh && spec.lazy && current.lazy;
    let ends = lazy && countsBars() ? viewEnds() : null;
    const answered = spec.lazy && spec.lazy.request && JSON.stringify([spec.lazy.request.from, spec.lazy.request.to]);
    if (flying && flying.key === answered) flying = null;
    let view = lazy ? viewTimes() : null;
    if (pendingView && pendingView.key === answered) {
      view = pendingView.view;
      ends = null;
      pendingView = null;
    }
    current = spec;
    spec.series.forEach((series, index) => {
      const data = rows(series, spec);
      handles[index].api.applyOptions(options(series));
      handles[index].api.setData(data);
      handles[index].data = data;
    });
    ribbon.set(spec.held);
    gapBands.set(spec.gaps);
    for (const drawn of signalWindows) drawn.set(spec);
    setMarkers(spec.markers);
    setPosition(spec.position);
    const panes = chart.panes();
    spec.pane_heights.forEach((height, index) => {
      if (height && panes[index]) panes[index].setHeight(height);
    });
    if (ends && handles[0].data.length) {
      showEnds(ends);
      followUp();
      return;
    }
    if (view && handles[0].data.length) {
      showTimes(view);
      followUp();
    }
  }

  function render(spec) {
    // Where the view opens (focus_from) is not part of the layout: new bars for a zoomed view
    // can move the entry's bar, and the view stays wherever the reader put it.
    const nextLayout = JSON.stringify([
      spec.height,
      spec.recent,
      spec.fit_all,
      spec.series.map(({ type, name, pane, color }) => [type, name, pane, color]),
    ]);
    const fresh = nextLayout !== layout;
    if (fresh) {
      current = spec;
      build(spec);
      lastSent = null;
      asked = null;
      flying = null;
      picked = undefined;
      pendingView = null;
      touched = false;
    }
    layout = nextLayout;
    fill(spec, fresh);
    if (fresh && countsBars()) showOpening();
    else if (fresh && spec.fit_all) chart.timeScale().fitContent();
    else if (fresh) showRecent();
    placeMarkers();
    lastReadout();
    post("streamlit:setFrameHeight", { height: frame.getBoundingClientRect().height });
  }

  new ResizeObserver(() => {
    if (chart && !touched && current) {
      if (countsBars() && handles[0].data.length) showOpening();
      else if (current.fit_all) chart.timeScale().fitContent();
    }
    placeMarkers();
  }).observe(plot);
  for (const kind of ["wheel", "mousedown", "touchstart", "keydown"]) {
    plot.addEventListener(kind, () => {
      touched = true;
      if (chart && countsBars()) limitZoom();
    }, { passive: true, capture: true });
  }
  plot.addEventListener("pointerdown", () => { pressed = true; }, { passive: true, capture: true });
  for (const kind of ["pointerup", "pointercancel", "blur"]) {
    window.addEventListener(kind, () => {
      pressed = false;
      const spec = held;
      held = null;
      if (spec) render(spec);
    });
  }
  // A zoomable chart's buttons ask for bars it has not loaded: the series' end, or all of it.
  document.getElementById("latest").addEventListener("click", () => {
    if (!chart) return;
    const data = handles[0].data;
    if (countsBars()) {
      const [first, last] = current.lazy.opens;
      if (!data.length) return;
      if (data[0].time <= first && data[data.length - 1].time >= last) showOpening();
      else ask([first, last], [first, last]);
      return;
    }
    const end = current.lazy && current.lazy.bounds[1];
    const view = current.lazy && viewTimes();
    if (view && end !== null && data.length && data[data.length - 1].time < end) {
      const length = view[1] - view[0];
      ask([end - length, end], [end - length, end + 2 * current.lazy.step]);
    } else showRecent();
  });
  document.getElementById("all").addEventListener("click", () => {
    if (!chart) return;
    const data = handles[0].data;
    const [start, end] = current.lazy ? current.lazy.bounds : [null, null];
    if (!countsBars() && start !== null && end !== null && data.length && (data[0].time > start || data[data.length - 1].time < end)) {
      ask([start, end], [start, end]);
    } else chart.timeScale().fitContent();
  });
  window.addEventListener("message", (event) => {
    if (event.source !== window.parent || !event.data) return;
    if (event.data.type !== "streamlit:render") return;
    if (pressed && chart) held = event.data.args.spec;
    else render(event.data.args.spec);
  });
  post("streamlit:componentReady", { apiVersion: 1 });
})();
