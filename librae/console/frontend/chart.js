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

  const frame = document.getElementById("frame");
  const plot = document.getElementById("plot");
  const readout = document.getElementById("readout");
  const legend = document.getElementById("legend");

  let chart = null;
  let layout = null;
  let current = null;
  let handles = [];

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
    const seen = new Map();
    for (const marker of markers) {
      if (!seen.has(marker.label)) seen.set(marker.label, marker);
    }
    legend.innerHTML = [...seen.values()]
      .map(
        (marker) =>
          `<span><span class="mark" style="color:${marker.color}">${GLYPHS[marker.shape]}</span>` +
          `${escape(marker.label)}</span>`,
      )
      .join("");
  }

  function setMarkers(markers) {
    if (!handles.length) return;
    const target = handles[0];
    const points = markers.map((marker) => ({
      time: marker.time,
      position: "atPriceMiddle",
      price: marker.price,
      shape: marker.shape,
      color: marker.color,
      size: 1,
    }));
    if (target.markers) target.markers.setMarkers(points);
    else target.markers = LWC.createSeriesMarkers(target.api, points);
    drawLegend(markers);
  }

  function showRecent() {
    const count = Math.max(0, ...handles.map(({ data }) => data.length));
    // A phone-width chart shows fewer bars, so each candle stays readable.
    const shown = Math.min(current.recent, Math.max(30, Math.floor(plot.clientWidth / 6)));
    if (count > shown) {
      chart.timeScale().setVisibleLogicalRange({ from: count - shown, to: count + 2 });
    } else {
      chart.timeScale().fitContent();
    }
  }

  function build(spec) {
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
      timeScale: { borderColor: "#e3e9ed", timeVisible: true, secondsVisible: false },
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
    chart.subscribeCrosshairMove((param) => {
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
      handles[index].api.applyOptions({ priceFormat: priceFormat(series) });
      handles[index].api.setData(data);
      handles[index].data = data;
    });
    setMarkers(spec.markers);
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
      spec.series.map(({ type, name, pane, color }) => [type, name, pane, color]),
    ]);
    current = spec;
    const fresh = nextLayout !== layout;
    if (fresh) build(spec);
    layout = nextLayout;
    fill(spec);
    if (fresh && spec.fit_all) chart.timeScale().fitContent();
    else if (fresh) showRecent();
    lastReadout();
    post("streamlit:setFrameHeight", { height: frame.getBoundingClientRect().height });
  }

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
