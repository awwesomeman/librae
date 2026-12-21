// Draws one console chart from the spec built in librae/console/charts.py.
//
// Streamlit's component protocol: announce readiness, receive the spec in a
// "streamlit:render" message on every rerun, report the frame height back.
// A rerun with the same series layout updates the data in place, so a reader
// who panned or zoomed keeps the view through an automatic refresh.
(() => {
  "use strict";

  const LWC = window.LightweightCharts;
  const SERIES = {
    candlestick: LWC.CandlestickSeries,
    line: LWC.LineSeries,
    area: LWC.AreaSeries,
  };
  const GLYPHS = { arrowUp: "▲", arrowDown: "▼", circle: "●", square: "■" };
  // Below this many pixels per bar, fill markers run together and only the held ribbon is drawn.
  const MIN_MARKER_SPACING = 5;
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
  let fillsHidden = false;
  let markersByTime = new Map();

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
    if (last >= 10) return 2;
    if (last >= 0.1) return 4;
    return 8;
  }

  function precision(series) {
    return series.percent ? 2 : precisionFor(series.data, series.type === "candlestick" ? 4 : 1);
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

  function rows(series) {
    if (series.type === "candlestick") {
      return series.data.map(([time, open, high, low, close]) => ({ time, open, high, low, close }));
    }
    return series.data.map(([time, value]) => ({ time, value }));
  }

  function options(series) {
    const common = { priceFormat: priceFormat(series), priceLineVisible: false, title: "" };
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
    const values = handles.map(({ data }) => data[data.length - 1]);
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
    for (const marker of markers) {
      if (!markersByTime.has(marker.time)) markersByTime.set(marker.time, []);
      markersByTime.get(marker.time).push(marker);
    }
    drawLegend(markers);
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
      if (!text || xs[index] === null || spacing < MIN_TEXT_SPACING) return false;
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

  function build(spec) {
    hideTip();
    if (chart) chart.remove();
    handles = [];
    frame.style.height = `${spec.height}px`;
    chart = LWC.createChart(plot, {
      autoSize: true,
      layout: {
        background: { type: "solid", color: "#ffffff" },
        textColor: "#47606d",
        fontFamily: 'Inter, system-ui, -apple-system, "Segoe UI", sans-serif',
        fontSize: 12,
        attributionLogo: true,
        panes: { separatorColor: "#e3e9ed" },
      },
      localization: { locale: "en-US" },
      grid: { vertLines: { color: "#f1f4f6" }, horzLines: { color: "#f1f4f6" } },
      rightPriceScale: { borderColor: "#e3e9ed" },
      timeScale: {
        borderColor: "#e3e9ed",
        timeVisible: true,
        secondsVisible: false,
        // A chart that opens on its whole curve can hold more points than the default fit of
        // two per pixel: daily points across many runs, or years of daily buckets.
        ...(spec.boundaries || spec.fit_all ? { minBarSpacing: 0.001 } : {}),
      },
      crosshair: { mode: LWC.CrosshairMode.Normal },
      // A vertical swipe scrolls the page; a horizontal one pans the chart.
      handleScroll: { vertTouchDrag: false },
    });
    // Canvas text is measured when drawn: redraw once the face has loaded.
    if (document.fonts && document.fonts.load) {
      const created = chart;
      document.fonts.load("500 12px Inter").then(() => {
        if (chart === created) chart.applyOptions({ layout: { fontSize: 12 } });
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
    chart.timeScale().subscribeVisibleLogicalRangeChange(placeMarkers);
    chart.subscribeCrosshairMove((param) => {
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

  function fill(spec) {
    spec.series.forEach((series, index) => {
      const data = rows(series);
      handles[index].api.applyOptions(options(series));
      handles[index].api.setData(data);
      handles[index].data = data;
    });
    ribbon.set(spec.held);
    gapBands.set(spec.gaps);
    setMarkers(spec.markers);
    setPosition(spec.position);
    const panes = chart.panes();
    spec.pane_heights.forEach((height, index) => {
      if (height && panes[index]) panes[index].setHeight(height);
    });
  }

  function render(spec) {
    const nextLayout = JSON.stringify([
      spec.height,
      spec.recent,
      spec.fit_all,
      spec.focus_from,
      spec.series.map(({ type, name, pane, color }) => [type, name, pane, color]),
    ]);
    current = spec;
    const fresh = nextLayout !== layout;
    if (fresh) build(spec);
    layout = nextLayout;
    fill(spec);
    if (fresh && spec.fit_all) chart.timeScale().fitContent();
    else if (fresh) showRecent();
    placeMarkers();
    lastReadout();
    post("streamlit:setFrameHeight", { height: frame.getBoundingClientRect().height });
  }

  new ResizeObserver(() => placeMarkers()).observe(plot);
  document.getElementById("latest").addEventListener("click", () => {
    if (chart) showRecent();
  });
  document.getElementById("all").addEventListener("click", () => {
    if (chart) chart.timeScale().fitContent();
  });
  window.addEventListener("message", (event) => {
    if (event.source !== window.parent || !event.data) return;
    if (event.data.type === "streamlit:render") render(event.data.args.spec);
  });
  post("streamlit:componentReady", { apiVersion: 1 });
})();
