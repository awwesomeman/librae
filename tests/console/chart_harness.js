// Runs chart.js against a stand-in for the page and the chart library, and prints what it did.
//
//   node chart_harness.js chart.js < steps.json
//
// Each step is [name, value]: "render" a spec, "view" a logical range as the reader's own pan or
// zoom does, "press" and "release" the pointer, "click" on the object with an id, "at" on the
// candle of a time, "button" on the chart's own of that id. Prints the component values sent, the logical range in view after
// each step, the options the chart was made with, and the legend and the readout at the end.
const fs = require("fs");
const vm = require("vm");

let range = null;
let made = null;
let ranged = () => {};
let clicked = () => {};
const listeners = {};
const waiting = [];
const sent = [];
const ranges = [];

const set = (next) => {
  range = next;
  ranged();
};
const times = { minBarSpacing: 0.5 };
const timeScale = {
  getVisibleLogicalRange: () => range,
  setVisibleLogicalRange: set,
  fitContent: () => set({ from: 0, to: data.length }),
  subscribeVisibleLogicalRangeChange: (call) => { ranged = call; },
  logicalToCoordinate: (at) => at * 10,
  timeToCoordinate: () => 0,
  width: () => 800,
  options: () => times,
  applyOptions: (next) => Object.assign(times, next),
};
let data = [];
const quiet = new Proxy({}, { get: (_, name) => (name === "setData" ? (rows) => { data = rows; } : () => quiet) });
const chart = {
  timeScale: () => timeScale,
  addSeries: () => quiet,
  panes: () => [],
  subscribeClick: (call) => { clicked = call; },
  subscribeCrosshairMove: () => {},
  applyOptions: () => {},
  remove: () => {},
};
const element = (id) => ({
  style: {},
  clientWidth: 800,
  classList: { toggle() {} },
  getBoundingClientRect: () => ({ height: 340 }),
  addEventListener: (kind, call) => { listeners[`${id}:${kind}`] = call; },
});
const elements = {};
const window = {
  LightweightCharts: { createChart: (_, options) => { made = options; return chart; }, createSeriesMarkers: () => quiet, CrosshairMode: {}, LineStyle: {} },
  addEventListener: (kind, call) => { listeners[kind] = call; },
  parent: {
    postMessage: ({ type, value }) => {
      if (type === "streamlit:setComponentValue") sent.push(value);
    },
  },
};
vm.runInNewContext(fs.readFileSync(process.argv[2], "utf8"), {
  window,
  document: {
    getElementById: (id) => (elements[id] ??= element(id)),
    createElement: () => ({ set textContent(text) { this.innerHTML = text; } }),
  },
  ResizeObserver: class { observe() {} },
  requestAnimationFrame: (call) => call(),
  setTimeout: (call) => waiting.push(call),
  clearTimeout: () => { waiting.length = 0; },
});
for (const [name, value] of JSON.parse(fs.readFileSync(0, "utf8"))) {
  if (name === "render") {
    listeners.message({ source: window.parent, data: { type: "streamlit:render", args: { spec: value } } });
  } else if (name === "view") {
    listeners["plot:mousedown"]();
    set({ from: value[0], to: value[1] });
  } else if (name === "press") {
    listeners["plot:pointerdown"]();
  } else if (name === "release") {
    listeners.pointerup();
  } else if (name === "button") {
    listeners[`${value}:click`]();
  } else if (name === "at") {
    clicked({ time: value });
  } else {
    clicked({ hoveredObjectId: value ?? undefined });
  }
  waiting.splice(0).forEach((call) => call());
  ranges.push([range.from, range.to]);
}
const [legend, readout] = [elements.legend.innerHTML, elements.readout.innerHTML];
console.log(JSON.stringify({ sent, ranges, options: made, legend, readout }));
