# Optional infrastructure

Librae's engine can run entirely in memory. This guide explains the reference
implementations that become relevant when you need persistence, broker
execution, notifications, monitoring, or deployment.

## Contents

- [Component map](#component-map)
- [TimescaleDB](#timescaledb)
- [Console](#console)
- [Brokers](#brokers)
- [Notifications and custom sinks](#notifications-and-custom-sinks)
- [Deployment examples](#deployment-examples)

## Component map

| Component | Directory | Engine boundary |
|---|---|---|
| TimescaleDB analytics and runtime state | `librae/db/` | callbacks and `state_store` |
| Broker market data and order routing | `librae/brokers/` | `adapter` and `order_adapter` |
| Telegram notifications | `librae/notifications/` | `alerts` wrapping a `Notifier` |
| Strategy CLI/config wiring | `librae/orchestration/` | strategy-owned `run.py` helpers |
| Monitoring console | `librae/console/` | reads the reference DB schema |
| Docker and VM scripts | `deploy/` | process/infrastructure examples |

These are replaceable integrations, not required dependencies of the
calculation core. The exact callback and adapter signatures are in the Config
API and callback reference in
[the run configuration page](../architecture/run-configuration.md).
Third-party packages should import engine-facing contracts from
`librae.integrations`.
`librae.orchestration.live.build_live_trader()` is the convenience factory for the
repository implementations. Construct `LiveTrader` directly when injecting
different adapters, callbacks, notifier, or durable state.

Integration registration is deliberately explicit. Librae does not scan
installed modules, namespace packages, or entry points, so installing an
unused provider cannot execute its code or break the base engine. Reference
implementations use regular `librae.*` packages, and no repository-level
compatibility aliases are provided. The ownership decision is recorded in
`docs/decisions/2026-07-30-integration-discovery-and-packaging.md`.

## TimescaleDB

Install the database extra when using the reference writer or live state store:

```bash
pip install "librae[db] @ git+https://github.com/awwesomeman/librae.git@<tag-or-commit>"
```

The reference Compose service initializes an empty database automatically;
see [Schema revisions](#schema-revisions) for an existing database.

`primary_subscriptions=[]` marks a run whose exact identities are unknown; a
new write requires a complete non-empty identity list. The reference
live factory treats `backtest_runs` registration as a startup precondition: if the
foreign-key parent cannot be written, construction fails before polling or
order execution and emits a **Startup Failed** alert naming the run row when a
notifier is configured; no run starts without one. Other analytics callbacks
remain best-effort after successful registration.

For a database outside the reference Compose setup, run the script with a
database-owner connection and set `POSTGRES_APP_PASSWORD` and
`POSTGRES_CONSOLE_PASSWORD` in that `psql` process. `TIMESCALE_DSN` belongs to
the non-admin `quant_app` role and must not be used for schema administration.
It is the host-side endpoint used by local tools. The reference `trade.sh`
instead reads `TRADE_TIMESCALE_DSN` and passes it into the trade container as
`TIMESCALE_DSN`; that value uses the `quant_timescaledb` service identity on
`quant_network`, not container loopback.

Normal integrations call the high-level functions in
`librae.db.timescale_writer` and `librae.db.timescale_reader`; upper layers should not issue
ad hoc SQL. `timescale_reader.load_backtest_output(run_id)` rebuilds a stored run as the
`BacktestOutput` it was saved from, without the execution facts, which the database does not
store yet. The repository runner skips database writes when
`RunOptions.database_enabled` is false.

`instrument_type` values are validated in Python against
`librae.config.symbols.ALLOWED_INSTRUMENT_TYPES` before any SQL runs — fails
fast instead of relying on the `CHECK` constraint at `INSERT`.
The reference database stores a run's bars in `run_bars`, never collected
market data; see
[Data acquisition and ownership boundary](../architecture/data-ownership.md#data-acquisition-and-ownership-boundary).
`write_run_bars()` takes one run and one complete `MarketDataSubscription`
instead of a collection of optional scalar filters, and stores each
`(ts, available_at)` version once.
Live `on_ohlcv` is an audit callback over the fetched-history window. After a
restart, rows at or behind the durable event watermark can be replayed without
re-running strategy or execution, so a custom sink must be idempotent on the
exact subscription identity plus `(ts, available_at)`. A plain callback is
best-effort; the built-in Timescale sink declares durable delivery (see
[OHLCV audit delivery](engine-usage/live-operations.md#ohlcv-audit-delivery)) and writes
`run_bars`.

Backtest database reuse is disabled unless the caller supplies
`backtest_revision` through CLI/YAML orchestration and passes the same value to
`save_strategy_results()` or `save_signal_results()`. The value is an opaque,
immutable fingerprint owned by the strategy project and must change when
either strategy code or input data changes. Librae combines it with
`config_hash`; it does not infer Git state or hash the caller's dataset.
`--force` requires a revision and replaces only the run with that combined
cache identity.

`broker_orders.cancel_requested` records that the engine decided to cancel an
order, which is separate from the
broker having acknowledged one: `status` carries only what the broker reported
and stays inside its `CHECK` vocabulary, so an engine-owned intent cannot be
expressed by adding a value there. The flag is checkpointed before the cancel
call, which is what lets a restart resume an unresolved cancellation rather
than lose it.

`broker_orders.slippage` holds the order's signed implementation shortfall
(a fraction, not a currency cost; 0 until something fills), and
`request.reference_price` the decision price it is measured against; see
[engine usage](engine-usage.md) for the definition.

`config_hash` encodes hash-included mappings with explicit type tags instead
of a `default=str` fallback, and hashes a timeframe in its canonical form, so a
configuration written in ccxt timeframe form hashes like its canonical
spelling. Any change to that encoding changes every hash, and the effect
reaches beyond the database: a backtest cache entry keyed on a different hash
stops matching and the run recomputes.

A live or sim deployment needs an operator decision before a configuration
identity change. Sim uses `sim:config_hash`; live additionally includes the
adapter-observed execution identity. Under a new key the
runner finds no checkpoint at the new key and starts from an empty book
rather than refusing, so a restart mid-position would lose its positions,
in-flight orders and halted flag while the venue still holds them. Stop each
deployment flat before upgrading, or copy the checkpoint row to the new
`state_key` first. This is the same class of decision as the runtime-revision
mismatch the runner does refuse — that guard lives inside checkpoint restore
and cannot see a key that no longer resolves.

With repository database wiring disabled, local research remains free of
implicit persistence; saving `BacktestOutput` elsewhere is caller-owned.

Live execution is different: it requires durable runtime state. When
constructing `LiveTrader` directly, inject your own durable `state_store`; the
in-memory implementation is intended for deterministic tests only.

Librae enforces this rather than advising it. A store declares
`restart_durable: bool` — whether its writes survive the process — and live
startup refuses anything that does not declare `True`. The persistence methods
alone cannot express this, since a dictionary satisfies them, so a store that
declares nothing is treated as not durable: silence is not a claim. The
reference `TimescaleLiveStateStore` declares it; `MemoryLiveStateStore` does
not, and takes an explicit `restart_durable_for_tests=True` for suites that
exercise the live path without a database. Reaching order-capable startup with
no recovery state fails only after a crash, with the local book gone and the
broker still holding positions, which is why this fails closed at
construction.

### Schema revisions

Librae owns the current schema, not the upgrade of an existing database:

- `librae/db/timescale_init.sql` bootstraps an empty database and stamps
  `librae_schema_revision` with this build's revision. It refuses to stamp an
  unversioned existing database.
- The reference writer and the live state store read that revision before
  registering a run or restoring a checkpoint, and fail closed when the table
  is missing or holds any other revision.
- Both look only in the connection's current schema, the first existing
  schema on `search_path`; same-named tables further down the path are
  ignored, so the bootstrap and the check cannot settle on different copies.
  The bootstrap's role grants name that same schema.
- Bringing an existing database to the required revision is the deployment's
  job, run as the role that owns the tables. The spec for a revision bump is
  the diff of `timescale_init.sql` between the two Librae versions.

Re-running the bootstrap is supported only when the database already matches
the current revision, for example when refreshing role grants:

```bash
docker exec -i quant_timescaledb psql -U quant -d quant < librae/db/timescale_init.sql
```

## Console

`librae/console/` is a read-only Streamlit app over the engine tables: every
run's latest account state, performance, positions and fills,
its signals against the bars it stored, and its runtime events. Nothing in
`deploy/` starts it: run it on any machine that can reach the database.

Each run shows its strategy version as a short code, or *Unversioned* when no
code revision was recorded. The Settings section puts a run's own return, max
drawdown, Sharpe and trade count beside those of another run of the strategy, then
lists only the settings that differ; see
[the decision record](../decisions/2026-12-10-strategy-version.md).

```bash
uv sync --extra console            # or: pip install "librae[console] @ git+..."
export LIBRAE_CONSOLE_DSN=postgresql://console_reader:<password>@localhost:5432/quant
uv run python -m librae.console --server.port 8501
```

Arguments after `python -m librae.console` go to `streamlit run`. The console
has no login, so it listens on `127.0.0.1` unless `--server.address` (or
`STREAMLIT_SERVER_ADDRESS`) names another interface. Choose one deliberately,
such as a private-network address like a Tailscale IP, never a public one; see
`SECURITY.md`.

The launcher supplies the console's light theme and dark sidebar; explicit
Streamlit theme environment variables or command-line options override those
defaults. Run identity and full timestamps are available on hover or focus.
Times display in `LIBRAE_CONSOLE_TIMEZONE` (an IANA name such as
`Asia/Taipei`; default `UTC`), and the page names the zone. Stored times stay
UTC.

Use **Overview** for the recent run directory; clicking a strategy name opens
**Strategy** with that run and account. Its Return, Max drawdown, Equity and
Since share one scope per view. Under **Latest** a sim or live row stands for its
strategy: the four cover the whole deployment, match the Strategy page and are
blank where the run has no deployment figures. Under **All** a row is one run
and the four are that run's own, named Run return, Run drawdown, Run equity and Run start as
they can differ from the same run's under Latest; a run older than the deployment history read
has no drawdown. A backtest reads the same in both, and its Status is Finished. Below the
table are the time of the newest equity point among the rows and of the last read. **Strategy**
has two surfaces: the list
of strategies, then the chosen strategy's own panel. The panel's header holds
everything that belongs to the whole run, once: the name, timeframe and one
status chip; the Mode, Run and Account controls; when the run last updated, its
newest stored bar and the bar its signals were last checked on; and View signals
and the whole-page Refresh. A run's description, when it stores one, follows as
written. The selected account applies to Performance and Positions.
Runtime events and Settings cover the whole run.

In sim and live, Performance opens with **Deployment**: the
runs of the same account and mode,
among the latest `queries.DEPLOYMENT_RUNS`, since the starting capital last
changed. A run whose configured initial cash (`strategy_performance.initial_cash`)
differs from the previous run's starts a new deployment, as a track record
starts over after a change in capital; the values come from the configuration,
not from equity, so they are compared exactly. The newest run shows the latest
deployment, and choosing an earlier run under Run shows the one it belongs to,
whose results are the same for each of its runs; what covers the chosen run alone,
Exposure and everything on Positions, says "this run only". The Run list
can count more runs than the deployment does; its hover says why.
A run without a performance row, or whose deployment goes back beyond those
runs, has no deployment figures: its card, its
Overview row and the group leave them blank and say why, rather than show
another deployment's.

A sim run that continues another, which its `state_recovered` event names, is the
same account under a new run ID: it is always in that run's deployment, a
position it took over is held on and not left open, and a trade held across the
two counts once, with its original entry and all of its costs and financing. A
run listed on its own, under Overview's **All** or in Settings, counts its own
P&L and exits only. Where the run it continues is no longer stored, what it took
over is unknown: the parts line below is left out with its reason, the other
results count from the equity it took over, and a trade it took over lacks the
earlier run's costs and financing.

The group is a five-tile results row (Total return, Net P&L, Max drawdown,
Sharpe (ann.), Sortino (ann.)) and a cumulative P&L chart sampled at each UTC day's
last point over the whole of every run. Each run's
P&L counts from its own first equity, and runs are summed, so a restart whose
equity starts over does not move earlier results. A restarted run can record its first
points on bars older than its predecessor's last bar; those points are drawn at
that last bar. When an earlier run's recorded end, or the start of its last
bar, comes after a later run's start, two runs shared the account and the group
shows an error instead; a run that stopped without recording its end is judged
by its last bar alone, which misses an overlap shorter than a bar.

Equity in sim and live, on the card and in the line under the Deployment heading beside
starting capital (`capital → equity`), is the deployment's: the
first run's starting equity plus the net P&L of every run, so Equity over
starting capital is always one plus Total return. A run's own equity starts from
the configured cash unless it continues another. Net P&L includes unrealized P&L
and is split in three
(`queries.split_net_pnl`), shown as one quiet line under the row with a single
tooltip whenever more than one part is non-zero (zero parts are omitted):

| Part | What it holds |
|---|---|
| closed | Every exit's result: price P&L, exit costs, and its quantity's share of the entry costs and of the financing accrued so far. A partial exit counts its part, and each leg of a multi-leg order counts when it closes |
| open | The positions the newest run holds: price P&L, less the entry costs of the quantity still held, plus the financing accrued on it |
| left open at redeploys | The same for each run that a later one replaced, without continuing it, while it held a position: valued at that run's last price, never closed, and held by no run now |

The engine's equity is cash plus positions at their last price, so the two open
parts are what an account's closed trades leave unexplained of its equity change,
an account being a run with those it continues.
They need no stored bar. An account that
held nothing must be explained by its closed trades to within rounding; where it
is not (a fill that was never stored, say), or the trades cannot be read, the
parts line is omitted and a caption says why. Fills and financing count up to
the end of the bar of the run's last equity point (`queries.recorded_before`),
so a fill of a bar still being processed waits for that bar's equity.
When a sim is replaced while one symbol's bar is late, the old run's last point
does not count that bar; the new run decides it again, and the old point stays
in Max drawdown.

Total return
is measured against the first run's starting equity. Max drawdown is a backtest's
measure, the worst fall from the highest equity so far as a share of that high, over
every equity point of the runs (`queries.EQUITY_DRAWDOWNS`); the chart, at daily
closes, can miss it. Sharpe and Sortino
use daily returns, as a backtest's do (zero risk-free rate and target). Each run's are on
its own equity and are linked over redeploys, so neither capital a new run starts with nor a day
with only its first equity point is a return: a
time-weighted return treats money paid in or out the same way (CFA Institute, [*GIPS Guidance
Statement on Calculation Methodology*](https://www.gipsstandards.org/wp-content/uploads/2021/03/calculation_methodology_gs_2011.pdf)).
A deployment of one run has the ratios Settings gives that run. They stop at the last
positive equity. Total return is on the starting capital instead, so where runs reset their
capital the two do not describe one path of equity. Trades, win rate, profit factor and Trade Sharpe pool every
run's closed trades, never an open or left-open position (Trades notes how many
redeploys left open), and are left out above `queries.TRADE_ROWS` event or
financing rows, because a cut could split a trade. Vertical lines on the chart, named in its
legend, mark settings changes and version updates; hover over one for what changed of the config
hash, image revision and version, plus the new run's period and return. A deployment that follows a
capital change marks its start with a line that gives the old and new
starting capital. The selected run's open position count and initial margin at its
last equity point are the line over the Exposure chart (which is left out where no
bar closed with a position), with the bar time and that the share is of that run's
own equity — not the deployment's — in its hover: the engine sizes positions and
checks margin on that equity, and the weights under Positions use it too. Per-position
unrealized P&L stays on the Positions tab. An equity point has the fills up to the end of its
bar, and the Overview counts open positions at the same moment. That end is when the stored
bar could first be read (`run_bars.available_at`), not a timeframe's length after its start: a
day bar can last over a weekend and a session's last bar an hour of four. A point without
stored bars has the fills stamped with its own time. A live fill newer than that
shows under Positions first. A backtest has no Deployment group: its results
row covers the whole run whatever its chart draws, under a line with the first and last
date of its equity, the time between them, and the equity then and now. Return and net P&L compare
the latest equity with the first equity point; max drawdown comes from the
stored summary, which covers every equity point, and is blank for a run stored without one; the trade figures come from
every closed trade of the run, read whole as for a deployment (above
`queries.TRADE_ROWS` rows the count, win rate and profit factor fall back to
the stored summary's); Sharpe and Sortino use the daily returns of each UTC day's last
equity, since per-bar returns of minute bars read 0.00 whatever the strategy
earned.

The trade figures sit on a row of their own below the account's. When no trade has
closed, the trade tiles, Trade returns and MAE / MFE sections are omitted and one
line reads "No closed trades" (for both deployments and backtests). Trade Sharpe is
the mean over the sample standard deviation of the closed trades' net returns
(financing included, a multi-leg order's legs as one trade), per trade and not
annualized. Its hover gives the t-statistic, Trade Sharpe times the square root
of the number of trades, and that number, to say whether the mean trade is
reliably above zero (t of 2 or more). The Trade returns chart covers the same
trades: a backtest's whole run, or a deployment's runs, under Deployment P&L.
With fewer than five distinct returns its bars are narrow and its axis includes
zero, so a single trade does not fill the chart.

The MAE / MFE section, at the end of Performance, rests on each single-leg closed
trade's maximum adverse and favourable excursion: its largest open loss and largest
open profit while held, as fractions of its entry value, the average entry price times the
quantity closed, as
[TradingView](https://www.tradingview.com/pine-script-docs/concepts/strategies/) defines
them. The trade's return is a fraction of the same value. For a position opened once they are
the worst and best price's distance from the entry price.

Every exit is a trade of its own, so what others of the position realized is in neither
figure. Where a position was added to, open P&L goes by the quantity and the average
entry price of the time: for a unit bought at 100 that falls to 90 and one added at 110, the
loss before the addition is 10 of an entry value of 210. An exit closes each entry's
units in proportion, as the average entry price does. `compute_trade_lifecycle_outcomes()`
follows the same rule for a position opened once. For one added to it reports the largest
move as a percent of the average entry price of the time, whatever the quantity.

Prices come from the run's stored bars at their last version and the fills
(`queries.TRADE_EXCURSIONS`, one index range read per time between two entries or up to an
exit, and a second from the table only where a bar was stored in several versions). Inside a
bar the order of prices is unknown, so a bar holding an entry counts only its open for the
time before it and only its close for the time after, and a bar holding the exit only its
open. A bar holding both ends of such a time adds nothing to the fills, and an entry at a
bar's open, as a market order on the next bar is, leaves that bar whole. Which bars those are
goes by when each stored bar ended, by the same time as an equity point's, so a fill whose own
bar is not stored falls in none. Backtest and
sim stamp a limit or stop reached inside a bar with the bar's start too, so an entry is at the
open only when its fill price is the bar's open. A trade of a rolled series ends at its
contract's last bar: an exit on the switch bar trades the expiring contract, and
that bar's prices are the next one's.

A multi-leg trade, one with no stored bars for a time between two of its fills, or one held by
several runs of which one stored none of the bars it decided on, has
none: the section gives the reason in place of figures where every trade has several legs
or no bar is stored. Its tiles are Avg MAE, Worst MAE, Avg MFE and Edge ratio, average MFE over average
MAE with both in its hover; unlike Faith's e-ratio it is not normalized by
volatility (ATR) and runs to the exit, not over a fixed number of bars. Its
chart plots each trade's MAE against its net return, winners and losers apart,
with MFE in the hover. It covers a backtest's whole run, or in sim and live the
deployment's runs, and draws in a fragment of its own after the rest of the
page, as reading every held bar of a long backtest takes seconds. A closed
trade's excursions do not change, so they are cached for an hour; trades held
for more than `queries.MAX_EXCURSION_BARS` bar lengths in all are not measured.
Max drawdown is
measured on equity marked to market at each bar's close, unrealized P&L
included.

Sharpe (ann.) and Sortino (ann.) are the ratio of daily returns times the square root of
how many of them a year holds: 252 for a run on exchange calendars (TAIFEX, US),
365 when any of its markets trades every day (24/7 crypto), from the trading
calendars of the run's primary subscriptions, or of all a deployment's runs
(`trading_calendar.trading_days_per_year`). Days are UTC days: a market whose session crosses
00:00 UTC, such as US after-hours trading in winter, gets more of them than it has trading days,
so its ratios count too many returns, which are partly of the same session. The square-root rule holds for
returns independent from one period to the next (Lo, "The Statistics of Sharpe
Ratios", *Financial Analysts Journal* 58(4), 2002); an intraday run's per-bar
returns are not, so scaling their ratio by bars per year misstates it. Daily
aggregation is what makes runs of any timeframe comparable. A run on weekly or
monthly bars has one equity point a week or a month, so its returns are that long and
annualized by 52 or 12; other bars longer than a day, or a deployment whose runs changed
between such lengths or between markets of 252 and 365 days, get no annualized ratio
(`queries.return_period`), and the tile does not count what is missing. The hover gives the
number of returns used; under `queries.MIN_RATIO_DAYS` days, or `queries.MIN_RATIO_LONGER`
weeks or months, the tile says so instead of a ratio. Both limits are the console's own
choices. The Overview's Max drawdown of a backtest is the stored one
too; a sim or live run's is its deployment's Max drawdown, the worst drop in
equity from its highest so far, or under **All** the run's own.

A backtest whose
history source reported trading sessions without bars (`HistorySource`) saved
them in `backtest_runs.data_gaps`; the row then carries a warning chip with
their dates, and the equity curve shades each one. Settings groups the run's configuration, params and
policies; Bar sessions is the sessions the bars cover, not when the strategy
trades, which Decides shows: every bar, or the `decide_at` times as clock
times of the calendar's time zone. Under them the run can be compared with another of its
strategy, which is read once **Results and settings** is opened.
The list's mode filter (Live, Sim, Backtest, each with its strategy count)
limits one sideways-scrolled row of strategy cards to that mode, newest start
first, and the heading counts the cards. A card shows the strategy's name in
full (it wraps to a second line; a name that still does not fit is the
card's hover text), its equity and return, then the run state of a polling run, or
Backtest, and the open positions;
in sim and live both are the Deployment group's for the card's
run, and the hover says when that deployment started and how many runs it
covers, which the footer also counts;
it stands for the strategy's newest run of the chosen mode, so a strategy with
live and sim runs has a card under each, and choosing it opens that run. The
chosen card is marked with the accent, and the row scrolls to it when it is chosen,
here or on another page. While another run is read, a box takes the place of the last
one's figures. The
header's Mode control (the strategy's own modes) and Run list narrow to any
other run of the strategy; a sim or live run is named by when it started, not by its last
restart, and a backtest by when it was run, as its recorded start is the first bar of its data. A control with a single choice (the mode, the account, the symbol, the
run) reads as a read-only value pill of the same size as the control. Lists cover the most recent runs, bounded by `queries.RECENT_RUNS`.

The chip is Running, Market closed (with the next open), Stalled, Stopped, Halted or
Bankrupt, and its hover text says why. Stopped means the run's `stopped_at`, which a
sim or live engine writes when it ends on a stop request, is set and no heartbeat
followed it; silence alone is never Stopped, because a hung or
crashed engine is silent too. How long a run has been silent is taken at the
database's time when it was read, not when the page drew it. A closed market comes from the trading
calendar of the symbols' stored bars, so a weekend or holiday is neither a stall nor a
delayed bar; an
engine that stopped reporting is Stalled whether the market is open or not. Positions
draws an open position as a dashed line at its entry price, titled with its size and
unrealized P&L, and opens the price chart from the bar it was entered on. Fills are
marked with small arrows, pointing up below the bar for a buy and down above it for a sell:
blue for a long entry, orange for a short entry and grey for an exit, each with its side and
size (`Long 1`, `Short 1`, `Close 1`) where it fits; the exact price is in the tooltip. A thin
ribbon along the bottom of the chart marks the bars a position was held in, in the same blue
(long) and orange (short). When bars are too narrow to tell markers apart, only the ribbon
stays; zooming in brings the markers back. Position events reads the symbol's
fills from the database one page at a time, newest first, with a choice of page
size and the total count, so every fill of a run is reachable.
In a run that continues another, Open positions and Closed trades include what it
took over, and a symbol's latest price is the earlier run's until it stores a bar
of that symbol. Its price chart draws its own bars, and Position events lists its own
fills.
Performance shows a bankrupt account, and Runtime events spell out each margin call.

Time-series charts use TradingView Lightweight Charts, bundled in the package
with its license and notice, so the browser loads no chart code from the
network. A candle chart opens on its newest bars and a performance chart on the
whole curve. Dragging pans, scrolling zooms, the price axis fits the visible
range, and **Latest** returns to the newest bars. A curve that runs to thousands is labelled
without decimals, and a run of a few bars leaves its candles at most a set width.

Account equity and Price and fills load their bars as the reader moves, as a
TradingView chart's datafeed does (`getBars` for the visible range): when the
view nears the end of the bars loaded, or is short enough to draw at finer bars, the
chart sends the span in view back as the component's value, and the page reads
it with `queries.view_window`, the view and as much again either side, at the
finest resolution whose buckets fit `queries.MAX_POINTS`. The new bars replace
the old with the view kept on the same times, once a drag has ended, and **Latest** and **All** read
the newest bars or the whole series where they are not loaded. A view in
Account equity measures its drawdown from the highest daily close before it.
Choosing bars under **Bars** fixes the resolution and opens the chart afresh;
zooming then reads that resolution for the span in view.

A chart's display resolution is apart from the resolution the run executes on.
Each chart reads at most `queries.MAX_POINTS` UTC-aligned buckets (as
TimescaleDB `time_bucket` places them, weeks from Monday), aggregated in the
database, and its **Bars** control offers Auto or any resolution from the run's
own timeframe up that holds a whole number of its bars. The console infers
Auto, as below; a strategy does not declare a display resolution. Bucket lengths go to
the database in seconds and the console's session runs in UTC, because a day
or week interval is stepped in the session's time zone and would move every
bucket by its offset. Account equity and Exposure take each bucket's last equity
point, one index seek per bucket, so a backtest of years of minute bars is drawn
whole on daily bars; the drawdown pane is then at bucket closes, while the Max
drawdown figure covers every point. A resolution finer than the span allows
shows its latest `queries.MAX_POINTS` buckets. Price and fills builds each bar
from the run's bars in it (first open, highest high, lowest low, last close),
in a window of whole buckets, at most `queries.MAX_POINTS` of them and
`queries.MAX_SOURCE_BARS` stored bars, ending at the newest bar or around the
chosen trade. Auto there leaves about `queries.BARS_BETWEEN_TRADES` bars between
the typical consecutive entries, so a strategy that trades once a day on minute
bars is drawn on hourly ones, and each fill sits on the bar that holds it.

Help text follows three tiers, one CSS class each in `style.css`. A KPI tile
marks its definition with an ⓘ (`help-icon`). An inline label with help is
underlined with dots and has no icon (`help-label`). A status chip, tag or chart
element shows its text on plain hover with no marker (`help-plain`).
Streamlit's own `help=` on a metric or a control's label is restyled to the KPI tile's ⓘ. A
table header keeps Streamlit's native help marker and tooltip, which cannot be restyled; the page's
own tables of figures mark a header as an inline label. A table wider than its place fades at its right edge.

Titles, tiles and columns are named in sentence case. A chart or table has a bold title, whose hover says how to read it and what its marks mean, and
at most one line under it (`ui.Finding`): its main figure, with what adds to it muted. The line
gives figures and leaves the verdict to the reader; where there is none to give it says why, muted.
Nothing is written below a chart. A table that only repeats the chart above it folds
behind **Table** (`ui.folded_table`); one choice opens or closes all of them, and it stays through
another signal, strategy or run. Text sizes are the five of `style.css`, in charts too.

**Signal** uses the same list and header over runs with recorded signals,
without the account control or the cards' return and equity, and shares the chosen strategy and mode with Strategy. **View signals** in Strategy opens
the same run in Signal. Analysis names come from the saved `strategy_name`;
they can label a standalone analysis without a portfolio backtest.
`save_signal_results()` needs a `run_id` to appear in the console and
`store_bars=True` for charts and forward outcomes. Ad-hoc signals saved
without a run ID are not selectable in the console.

A signal needs no strategy. `save_signal_results(..., signal_type="buy")` or `"sell"` saves one on its
own, and `"value"` one that does not say which way it goes, such as a volatility index: see
[the schema](../architecture/database.md#signal-inputs). The page is the same for all of them, but
for a `value`, where no change is favorable or adverse: MFE and MAE are left out, and its values
are compared from the lowest to the highest. A `run_id` holds one signal: saving another under it
replaces the first, so give each signal a run of its own.

**Bars after signal** is how many bars after a signal the page follows price for. It starts at
the median holding time of the run's closed trades, or `signal_effect.DEFAULT_BARS_AFTER` where
there are none, and the note after it says which on hover, with how long the bars last. A change counts from the open of the bar after the
signal, the earliest price a trade could get, to the open N bars later, so a market closure
between two bars is in it. That is price's move over a trade with market orders whose
`periods_held` is N, and windows one after another leave no time out. Forward returns are
usually taken this way, from one price to the same kind of price N bars on:
[Alphalens](https://github.com/stefan-jansen/alphalens-reloaded/blob/main/src/alphalens/utils.py)
has the next price available as the buy price and the one N periods after it as the sell price,
and [Qlib](https://github.com/microsoft/qlib/blob/main/docs/component/data.rst) labels a day by
the change from the next day's close to that of the day after. The highest and lowest price on
the way are those of the N bars and of the open it ends at. The rest of the page is
in sections, chosen as the Strategy page's are: **Signals**, **Effectiveness** and, for signals other
than exits that say how strong they are, **Strength**.

**Signals** is for checking that signals appear where the strategy means them to. One example
says nothing about whether they work.

- The run's bars with a mark on every candle that has a signal: an arrow up for a buy and down
  for a sell, or a dot where the two are mixed. One signal is chosen: its mark is larger and
  the bars after it shaded, and the line under the title says what became of it. Dashed lines mark
  where the market opened again and contract changes, and only the longer closures where they
  would crowd.
- It opens on the latest signal with that many bars after it, and says so where newer ones exist.
  A click on a mark chooses that signal where it is; Previous and Next, or a date's first
  signal, move the chart to it.
  **Reset view** goes back to where the chart opened, and **Zoom out** shows all bars loaded.
- Dragging and zooming load bars and signals as in Price and fills, but a view is measured in
  bars, as `countBack` does in TradingView's `getBars`, so a drag across a weekend is filled.
  It comes with `queries.SPARE_VIEWS` more on either side, and the chart asks for the next
  while two are left. A long run's candles are read in blocks at fixed times
  (`queries.block_length`), each once.
  A view holds up to `queries.VIEW_CANDLES` candles, of a length to match, and at most
  `queries.MAX_SOURCE_BARS` of the run's bars. The signals are those the page has already
  read, one mark per candle.
- Under the chart, the list has every signal, newest first, with what became of it. It sorts
  by any column, and a click on a row takes the chart to that signal; the one in the chart is
  marked. A signal whose window is not whole says why: the run ended before the open it ends at,
  or a futures contract changed. In a sim or live run it shows the last close so far, and the
  window is whole once the run has stored the bar after it. A page holds `signals.LIST_ROWS`.
  A long run's list starts with what became of the newest, and the rest follows.

**Effectiveness** is for whether the signals work: what price did after them, against all bars.
It covers every signal of the chosen kind, and says how many of
them have a whole window and over which dates; why the others are left out is on hover, with a count for each
reason. Long and short signals that cannot be told apart are not measured: a rise is good for one
and bad for the other, so any figure of both would hide what they do.

Every figure comes from `librae/core/signal_effect.py`, over every bar of the run. A backtest has
them [stored with it](../architecture/database.md#signal-effects), and they are read as they are.
For a run without them, a sim, a live run or an older backtest, the page reads the run's bars and
works them out with the same `measure_run_signals()`, up to `queries.MOST_MEASURED` bars; past
that it says so, and what to do instead. The limit is the console's own choice, for a wait of some
seconds. Figures are there for the numbers of bars that `signal_effect.lengths_after()` gives:
**+** and **-** go from one to the next, and for any other number entered the page shows the
nearest and names it. The **Signals** section follows each signal for the number entered.

- **Average price change after a signal**, against the average bar: every bar of the run
  since its first decision, with a signal or without. The line under the title has the average at
  the last bar followed, the average bar's, and the difference of the two with its 95% range: price can rise after a signal and
  still be lower than after the average bar. The table also has how often price rose after a signal and after all bars, for a sell too, where less
  often is what it wants; the range of the difference is on hover. The shorter lengths only show the way there, as the more of them are looked at,
  the likelier one differs by chance. The 95% range widens with the length because price moves
  more over more bars.
- **Average MFE ÷ average MAE after a signal**: how far price went at most the signals' way (maximum favorable
  excursion) over how far it went against it (maximum adverse excursion), from the
  next bar's open. For a sell signal a fall is favorable. The definitions are those of the
  Strategy page's MAE / MFE, over a fixed number of bars here and over the time a trade was held
  there. The chart compares the ratio with the average bar's and leaves the sizes to the table:
  busy hours move more both ways, which changes the sizes but not the ratio.
- **Distribution of price changes after a signal**: the share of signals in each range of change at
  the last bar followed, against the share of all bars, as Lo, Mamaysky and Wang (2000,
  *Foundations of Technical Analysis*) compare the two. An average far from the
  median says that a few large moves pull it. The outermost ranges hold all that lies beyond them, and are marked
  where any does.

The dashed lines are the average over all bars, those with a signal among them. The two charts
have a point for every number of bars there is a figure for (**Time after signal**), for whether a difference builds up or
fades, and end in a dot, filled where the difference there is clear. For sell signals each chart
that goes up and down names the favorable way. **Over time** is for whether the change was there all along, or only for a while:

- Each signal's change over the bars followed, less the average bar's until then, is added up in
  the order the signals came. Until then means the windows that had ended by the open of the
  signal's own bar, so nothing that came later moves an earlier point. A signal is left out until as much of
  the run has passed as `signal_effect.FEW_SIGNALS` windows that do not overlap.
- The line plots a forecast's gain over the average so far, as studies of
  return prediction do. It keeps going one way where the difference was there all along, and one
  steep stretch says it came from that stretch. The sign is of price: for sell signals a falling
  line is what they want.
- The line is not a profit: windows of nearby signals overlap, and nothing is traded or paid.
  The line under the title is about the average difference, and not how much it adds up to.
- The chart below it, on the same time axis, and the table have the average difference by calendar
  month, quarter or year, in the console's time zone. A bar is dark where the difference is clear
  and pale where it is not. The line under the title counts the periods above zero. A period with too few signals has no bar, is not
  counted, and only says how many it has.
- The period is the shortest of the three in which at least half of those with any signals, and two
  or more, have `signal_effect.FEW_SIGNALS` separate ones (`queries.calendar_periods`), so more
  bars after a signal can make it longer. Months and quarters are used up to
  `queries.MOST_PERIODS`. The half and that limit are the console's own choices, not conventions.
  Where not even years qualify, there is no chart and no table by period.

Every range on the page, the shade and the bars' whiskers are a 95% confidence interval of the
difference from the average bar. The lines and tables give the difference
beside it, and the shade in **Time after signal** is drawn around the signals' own average, so
the dashed line is outside it exactly where the difference is clear. Where every bar has a signal
the range is of that average alone. A difference is clear, and drawn dark or filled, where all of its range
is on one side of the average bar.
The line under a chart's title has the range at the chosen number of bars alone; the
shorter lengths in the table do not change it.

Signals closer together than a length share most of its bars, so they tell less than as many apart.
**Time after signal** allows for that with Newey and West's (1987) standard error, the usual one for
returns over windows that overlap, and Student's t. It is known to come out somewhat narrow where
the signals are few for the bars followed; `tests/engine/signal_effect_null.py` counts how often a
signal that means nothing is then called clear. **Over time** divides by the separate signals of
each period instead: as many as would tell as much if no two shared a bar and all counted alike.

**Strength** is for whether stronger signals were followed by larger price changes. How strong a
signal is, is the size of its value ([one line](../architecture/database.md#signal-inputs)); where
the chosen signals all have one size, the section is not there. It follows the button for buys or
sells as the rest of the page does: each may come from a rule of its own, on a scale of its own, so
a buy is never compared with a sell. Price is not turned around either, so a sell signal that means
something is followed by a larger fall the stronger it is. This is one market followed through time,
so its own signals are compared with one another. Rank correlations and long-short portfolios across
many assets (information coefficients, factor deciles) answer another question and are not used. The
figures come from `librae/core/signal_strength.py`, [stored with a
backtest](../architecture/database.md#signal-strength) or measured on opening, by the rules and
limits of **Effectiveness**.

- **Average price change by signal strength**: the signals sorted into fifths, or into four or three
  groups where a fifth has fewer than `signal_effect.FEW_SIGNALS` separate ones. Equal ones stay in
  one group, and those too alike for three groups are not compared. The line under the title
  compares the strongest group with the weakest, and a bar is dark where its difference from the
  average bar is clear.
- **Average price change per 1 SD of strength**: the slope of a predictive regression of the change
  on the strength, for one a standard deviation higher, at each number of bars there is a figure
  for.
- **Out-of-sample R², added up over time**: at each signal the regression on the windows that had
  ended by the open of its own bar forecasts the change, and so does their plain average. R² is the
  share of the average's squared error that the strength takes away, and the line adds it up through
  time, so it also shows whether the strength helped all along or only for a while. The first
  forecast comes after a quarter of the signals and `signal_effect.FEW_SIGNALS` separate windows,
  the console's own choice. A strength that means nothing is expected to end a little below zero, as
  estimating a slope that is not there adds noise ([Clark and
  West](https://www.kansascityfed.org/documents/5368/pdf-RWP05-05.pdf), 2005 working paper, section
  2). So only a range above zero is marked. Their adjusted statistic, a one-sided test for this, is
  not computed: whether the strength tells anything is for the range of the slope.

For a `value` the three say value instead of strength: bars that go up from left to right, and a
slope above zero, say that price rose more after higher values, and the other way about. Nothing is
shown under `signal_strength.FEWEST_SIGNALS` separate signals, enough for three groups.

The ranges are Newey and West's as above, and that of the slope comes out somewhat narrow. In
`tests/engine/signal_strength_null.py`, which counts how often a strength that means nothing is
called clear, that is mostly 4 to 9% of runs rather than 5%, and about 10% at worst, over long
windows with few separate signals. So a slope that is only just clear says little. The standard
error is too small mainly where the strength lasts from bar to bar while the windows overlap;
volatility that comes in clusters adds to it where the strength is made from past prices.

A figure is shown from `signal_effect.FEW_SIGNALS` separate signals on (`effective` in `SignalEffect`),
the common rule of thumb for an average; with fewer the page says so and gives no figure or chart,
however many signals there are. Where nearly every bar has a signal, the bars without one are the
few that count.

A signal's sign is the side of the position it opens or closes, as
[the schema](../architecture/database.md#signal-inputs) says. A run that stores both
signs has a button for each, such as **Entry (buy)** and **Entry (sell)**. One that
stores only 1.0 is named after the side it traded, and one that traded both sides that
way has signals that cannot be told apart. Charts and tables always show the
change in price: for a sell signal, a fall is what it wants.

Bars from before the run's first decision, `since` in `queries.SIGNAL_SYMBOLS`, are left out: a
sim or live run stores the history it warms up on, where no signal was looked for.
Bars a halted run went on
storing are not told apart and count.

A TAIFEX index futures series jumps where it goes over to its next contract, and
stored bars do not name theirs. A signal whose window crosses the change, or ends at the next
contract's first open, is left out, as
is a bar it is compared with. The run's newest
bar counts as ending one bar after it starts. The time comes from the exchange calendar: the
start of the roll session for a series librae rolls, which its fills show by naming their contract, and the
expiring month's last trade for a venue's alias. A rolled series that has not
filled yet is read as an alias, and other markets' futures are not checked, nor
are bars from before the calendar starts in 2000.

The console holds a run of up to `queries.MOST_BARS` bars whole. A longer one stays in the
database, and the list and the chart read the prices of each signal's window through the index
(`queries.SIGNAL_WINDOWS`).

The newest signals are read first, so a long run's chart is drawn before the rest of the
list. That, and what Effectiveness has to work out, is done on a thread of its own: Streamlit draws one part of
a page at a time for a reader, so done by the page itself it would keep a drag waiting.
The more signals and the more bars after each, the longer the list takes. Many windows are read a
part at a time (`queries.WINDOW_BARS`), so that no one statement comes near the statement
timeout; after `signals._MOST_MEASURING` seconds in all the page says that they are missing.

The page keeps what it has read of the run shown with the reader's session, so a drag or a
click on what is loaded asks the database for nothing. A sim or live run's is read again once
the run has recorded a bar, a signal or a trade, which the page tells from
`queries.SIGNAL_SYMBOLS`, or after `signals._STALE_SECONDS`, as a stored bar can be corrected.
A measurement under way goes on first. Meanwhile Effectiveness shows its last answer for the
same signals, counts and dates included, and says that it is measuring only
where it has none.

The two sections are a Streamlit fragment of their own: going from one to the other, or from one
view to the other, reads nothing of the cards and the header, and draws what is held before it
looks whether the run has gone on. The whole page is drawn again only where the controls change,
or to show what was measured on the other thread.

Reads that do not need one another's answer go out together (`db.at_once`), as every one that
waits its turn adds a round trip to the database. A console opens at most
`db.MOST_CONNECTIONS` connections for all of its readers together; a read past them waits for
one to come free.

Do not collect a run's bars into an array in the database: the planner can copy it for
every signal, and a long run then exhausts the server's memory.
`tests/console/signal_sql_check.py` holds the queries to a plain loop on a TimescaleDB, and the
figures stored with a backtest to those worked out on opening it.

- `LIBRAE_CONSOLE_DSN` must name a role that can only `SELECT`: the reference
  schema's `console_reader` (password `POSTGRES_CONSOLE_PASSWORD`). The
  console also opens its session read-only, and it never writes. A `CONNECTION LIMIT` on the
  role must leave room for `db.MOST_CONNECTIONS` per console process, and for whatever else
  signs in as it.
- Status panels (run status, strategy cards, sim and live results and exposure,
  open positions and runtime events) rerun every `LIBRAE_CONSOLE_REFRESH_SECONDS` (default 30) as
  Streamlit fragments. The cards and the sim or live Performance fragment read
  the same query on the same interval, so their figures are of one moment.
  Backtest results, the other performance charts, fills and signal analysis
  refresh every five minutes; what the signal measurements read of a backtest, whose rows
  no longer change, is read once. The header's whole-page Refresh button reloads every
  section; the data's age and check time are in the header's hover text.
  Queries are cached for a few seconds so open tabs share database reads.
- A run's state (Running, Market closed, Stalled, Stopped, Halted, Bankrupt) comes from one
  function, `queries.run_health`, so the header chip, the strategy cards and the
  Overview's Status and Data freshness columns always agree. Alerting stays
  with the notifier and health checks, not the console.
- The halt flag and last decided event come from the run's checkpoint in
  `execution_runtime_state`; a backtest has none.
- Query results are bounded: recent runs, pages of fills, and the newest
  history rows behind the closed-trade table and its chart (a caption
  identifies truncation), with a 30 s statement timeout. Where a read is
  cancelled at it, or the database does not answer, that part says what is
  missing and why, the rest of the page still draws, and the console logs
  the error. Drawdown,
  in the chart and as Max Equity Drawdown, is computed over the equity rows
  loaded with the same definition as the stored summary
  (`drawdown_from_peak`).
- Max Equity Drawdown includes open-position gains and losses. Its worst
  percentage and amount can occur at different times. Total return, net P&L,
  drawdown, Sharpe and Sortino in the stored summary are as of its last
  recompute (a reduce, close or funding event in sim or live) and include
  open positions as marked then; trades, win rate and profit factor count
  closed trades only. Initial margin and unrealized P&L show amounts and
  equity shares; initial margin is each open position's requirement at its
  last fill. A flat account shows zero; missing position values leave totals
  unavailable.
- Accounts are never combined: every account-level panel shows one
  account in its own currency. Combined PnL and reporting-currency conversion
  stay caller-owned, per [the run configuration page](../architecture/run-configuration.md).
- Price panels read the bars the run stored in `run_bars`, the latest version
  of each. A sim or live run stores the bars behind its decisions (see
  [data ownership](../architecture/data-ownership.md#data-acquisition-and-ownership-boundary));
  a backtest only when saved with `store_bars=True`, so one saved without it
  has no price chart, no mark for its open positions, and no signal
  measurements.
- Signal returns end at an open, where `librae.compute_signal_outcomes()`
  [ends at a close](signal-outcome-analysis.md#interpretation), so the two differ by the step
  from that close to the next open.

To look at the pages before running a real strategy, load the bundled fake
rows into a development database:

```bash
psql "$TIMESCALE_DSN" -f librae/db/seed_fake_data.sql
```

## Brokers

Install only the adapter needed by the execution venue:

| Extra | Adapter | Typical scope |
|---|---|---|
| `crypto-live` | `CryptoAdapter` / CCXT | Crypto |
| `tw-live` | `ShioajiAdapter` | Taiwan futures; stock account routing is not currently supported |

Market data and execution routing are separate. `data_source` chooses where
bars come from; live execution needs an explicit `broker`,
per-instrument broker override, or injected `order_adapter`. Librae does not
infer an execution venue from a symbol.

Adapters and credentials can be imported from `librae.brokers` for
caller-owned research or custom wiring. See
`docs/guides/external-data.md` for the polling callable, DB warm-up, and
third-party factor boundaries.

A third-party package can register explicit factories in the strategy-owned
runner without modifying Librae:

```python
from my_broker import MyBroker
from librae.orchestration.live import build_live_trader

trader = build_live_trader(
    strategy,
    feature_fn,
    config=config,
    adapter_factories={
        "my_broker": lambda *, trading: MyBroker(trading=trading),
    },
    notifier=my_notifier,
    state_store=my_state_store,
    runtime_revision=my_runtime_revision,
)
```

Use the same non-empty name in `instrument_overrides.<symbol>.data_adapter`
or `broker`. Registration is explicit; installing a package does not execute
or discover plugin code automatically.

Every live order adapter must expose `execution_identity() ->
ExecutionIdentity`. The value identifies the broker, environment class
(`sandbox`, `paper`, or `production`), a sanitized endpoint/venue label, and an
opaque account fingerprint derived from authenticated adapter facts. A custom
adapter that cannot determine those facts fails before checkpoint restore or
run registration. Do not return credentials, URLs containing user info, or a
raw account number.

Paper trading uses `mode=live` with a broker's paper endpoint and therefore
still permits broker-confirmed orders. `mode=sim` is the supported no-order
path and does not exercise acknowledgements, partial fills, rejections, or
broker fees. `--mode live --dry-run` is rejected because `--dry-run` only
suppresses persistence and notifications; it is not an order kill switch.

## Notifications and custom sinks

Install `librae[telegram]` to use the bundled notifier. It reads Telegram
secrets from environment variables and behavior from
`RunOptions.telegram_config`. Every sim or live run the reference factory
builds notifies once `TELEGRAM_BOT_TOKEN` and a chat are set; a strategy's
`telegram.enabled: false` turns off only its own chat, and the ops chat keeps
its alerts; without `TELEGRAM_OPS_CHAT_ID`, such a strategy sends nothing.
`--dry-run` sends nothing. Database persistence and notifications
are independent options. You can instead inject your own notifier or
persistence callbacks without installing that extra.

The reference factory also reads, from the environment:

| Variable | Effect | Unset |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Turns notifications on | No notifications |
| `TELEGRAM_CHAT_ID` | Strategy chat, unless the strategy's `telegram.chat_id` names another | Only the ops chat, if set |
| `TELEGRAM_OPS_CHAT_ID` | Chat for every operational alert | The strategy chat |
| `NOTIFY_TZ` | IANA time zone of every time shown and of the Saturday 09:00 weekly summary; an unknown name fails the start | UTC |

What each audience gets, how loud and how it reads is in the
[operational runbook](operational-runbook.md#alert-delivery).

See the LiveTrader callback signatures in
[the run configuration page](../architecture/run-configuration.md#livetrader-callback-signatures-writing-your-own-db-sink-or-notifier) for the exact
callable contracts. Callbacks such as `on_bar`, `on_position_event`, and
`on_heartbeat` can feed an existing observability stack.
`on_financing_cash_flow` receives each applied shadow-simulation financing
event; live broker balances remain authoritative.

## Deployment examples

The `deploy/` and `scripts/` directories are operational examples, not
engine APIs. They show one Docker/VM arrangement and can be used,
replaced, or ignored. Read `SECURITY.md` before
deploying them to a host with a public IP.

The `deploy/` and `scripts/` trees are checkout-only and are not installed in
the Python wheel. The packaged distribution does include the SQL schema under
`librae.db` for caller-owned infrastructure. The reference VM flow below requires a Librae checkout on the
build machine, Bash for the local scripts, and a compatible Linux target; it
is not part of the OS-independent Python package contract.

`deploy/` holds one path from source to a running container, and nothing
else:

| File | Role |
|---|---|
| `Dockerfile`, `Dockerfile.dockerignore` | Image with the engine at the locked versions plus the caller's strategy source |
| `build_push.sh` | Builds the image, pushes it, and prints the digest-qualified `TRADE_IMAGE_REF` |
| `docker-compose.yml` | The reference TimescaleDB service |
| `trade.sh` | Starts, inspects, halts, and stops one container per deployment; `check-image` runs the database-free Librae and configuration checks; `backtest` saves one verified backtest from a deployed image |

CI builds the image and runs each script against the compose service. A test
fails when a file in `deploy/` is missing from this table, or when a document
names a `deploy/` file or `trade.sh` command that does not exist.

The reference builder combines this engine checkout with caller-owned strategy
source. `TRADE_STRATEGY_PATH` selects that source directory and is required —
there is no default. Relative paths resolve from the Librae checkout, so a
co-located layout like this works, but librae and the strategy source do not
need to sit next to each other:

```text
workspace/
├── librae/
└── strategies/
```

The selected directory is mapped to the container's `strategies` import
package. Each deployable name has one explicit entry contract:

```text
<TRADE_STRATEGY_PATH>/
└── my_strategy/
    ├── __init__.py
    ├── run.py
    └── config.yaml
```

`trade.sh` runs `python -m strategies.my_strategy.run`, which calls
[`run_strategy`](../architecture/run-configuration.md#run_strategy-one-strategy-definition-for-every-mode)
with `my_strategy` as the strategy name, the name `trade.sh backtest`
rebuilds the configuration under. The packaged
`config.yaml` is the default, while `--config <path>` mounts an
operator-selected configuration read-only and passes it through the runner's
existing `--config` option. Strategy helpers may live beside the required
files. The source directory does not have to use Git; it should have its own
`.dockerignore` when it contains files that must not enter the image.

A sim or live deployment's `config.yaml` must set `strategy.description` to a
non-empty string: one to three plain lines saying what the strategy trades, its
entry, its exit and how it sizes positions; the run stores it and the console
shows it. A configuration check embedded in `deploy/trade.sh`, which `trade.sh
start` runs in the image before it touches the database or replaces a
container, enforces this. `trade.sh` streams it to the image's Python, which
needs only PyYAML, so `trade.sh` stays the one file a deployment target needs
and the check runs on an image built with any Librae version. It also fails
when the runner module is missing, the config cannot be read, or its
`strategy.account` differs from the deployment's account and currency; it lists
every problem at once.

The same check needs no database, network or credentials, so a repository that
owns strategies can fail a pull request on it. After pulling the pinned image,
run `./deploy/trade.sh check-image <account_id> <currency> <strategy> [sim|live]
--config <path> --image <repository>@sha256:<digest>`, which takes no
credentials, starts no
deployment and exits non-zero with the problems.

Before the configuration check, `check-image`, `start` and `backtest` check,
in the image and with no network, that the Librae installed there is one this
`trade.sh` can drive:

- `librae.db.schema.CURRENT_SCHEMA_REVISION` equals `REQUIRED_SCHEMA_REVISION`
  in `trade.sh`, the revision the runner demands of the database;
- `librae.orchestration.live.DEPLOY_PROTOCOL`, 0 for a Librae without it, is
  at least the protocol the subcommand requires: `REQUIRED_DEPLOY_PROTOCOL`
  for `start` and `check-image`, `REQUIRED_BACKTEST_PROTOCOL` for `backtest`,
  whose runner also takes `--start`, `--end` and `--backtest-revision`. Each
  rises only when the contract that subcommand uses changes, so a new backtest
  flag does not refuse the images sim and live deployments already run.

Any Librae commit that meets both works; the image need not carry the commit
`trade.sh` came from. A failure prints what the image has, what is required
and the schema revision to rebuild with. The check reads what is installed,
never image labels, and prints the installed version, with the commit when
Librae was installed from Git. `start` then still checks the database's
revision as the final gate.

Run `deploy/build_push.sh` from `librae/`; it fails before invoking Docker when
the selected source directory is absent. The shared image installs the
`calendars`, `cli`, `db`, `crypto-live`, `telegram`, `tw-live`, and `us-live`
extras at the exact versions selected by the checked-in `uv.lock`.
`deploy/Dockerfile` uses `uv sync --locked`, so a build fails instead of
resolving new versions when `pyproject.toml`, those extras, and the lock
disagree. It also pins the Python base and `uv` installer by multi-platform
manifest digest. A deliberate base, installer, dependency, or extras refresh
therefore appears in review.

Configure registry mirrors, HTTP proxies, and BuildKit caches on the Docker
builder in the normal way for the environment. Configure an alternative
Python package index through the standard `UV_DEFAULT_INDEX`, `UV_INDEX`, or
`UV_FIND_LINKS` environment variables; `build_push.sh` forwards only the
values that are set. These are Docker build arguments and must contain only
non-secret mirror or link settings. For an authenticated index, set
`UV_CONFIG_FILE` to a local `uv.toml`; the script passes that file to
`deploy/Dockerfile` as a temporary BuildKit secret. Keep the file outside
version control. The repository does not embed an index URL, credentials, or
TLS exceptions.

This combined-source builder is optional. A caller-owned image may instead
install a pinned Librae distribution that meets the compatibility condition
above and copy its own strategy package, as long as it provides the
`strategies.<name>.run` module invoked by `trade.sh`.
The combined-source builder copies strategy source but does not discover or
install strategy-specific requirements. A strategy with additional
dependencies must provide a caller-owned final image or an explicit extension
layer that installs its own frozen dependencies.
`deploy/Dockerfile` layers the image by how often each part changes: locked
third-party dependencies first, installed from `pyproject.toml` and the lock
file alone, then Librae, then the strategy source. A Librae or strategy change
therefore does not re-upload the large dependency layer. A caller-owned
Dockerfile uses the same order and mounts `uv` from its image instead of
copying it in.
The final image digest identifies the selected image bytes, independently of
the stable `deployment_id` that identifies one running process.

`TRADE_IMAGE` names the registry repository used only by `build_push.sh`. The
script publishes a Librae-revision candidate tag and prints
`TRADE_IMAGE_REF=<repository>@sha256:<digest>`. Copy that exact value into the
target's operator-managed environment before starting a registry deployment.
`trade.sh start --image <repository>@sha256:<digest>` selects the image for that
start instead. Precedence is `--image`, then `TRADE_IMAGE_REF` in the process
environment, then `TRADE_IMAGE_REF` in `.env`.
`trade.sh` rejects mutable tags and uses the same digest-qualified reference
for the database preflight and the running container. It pulls the image only
when it is not already in the local Docker image store, so a caller that has
pulled the digest itself needs no registry credentials for the user running
`trade.sh`. It does not edit the environment automatically. After selecting the
image, it reads that image's immutable Docker image ID, records it as a
container label, and passes it to the runner as `--runtime-revision`.

Keep the previous digest when promoting a new image. Rollback selects that
previous `TRADE_IMAGE_REF`; because the checkpoint retains the accepted image
ID, selecting the matching old image can restore it without rewriting state.
A different image remains blocked until the operator completes the migration
or flat-account reset procedure below.

### Reference VM flow

The target needs Bash and Docker, a Librae checkout for `deploy/trade.sh`,
and a TimescaleDB that `trade.sh` reaches as `quant_timescaledb` on its
network. How the database is provisioned, backed up and restored belongs to
the deployment; the reference Compose service is one way to run it. Bind
TimescaleDB to a private address (`TSDB_BIND`), never `0.0.0.0`, which has
been used as an intrusion entry point before.

1. On the build machine, set `TRADE_STRATEGY_PATH` and `TRADE_IMAGE` in the
   Librae checkout's `.env`, run `deploy/build_push.sh`, and put its printed
   `TRADE_IMAGE_REF` in the target's `.env`.
2. Create `.env.secrets` directly on the target from `.env.secrets.example`
   and fill in every value it asks for; `trade.sh` requires it. Run
   `librae doctor` in the checkout first
   ([Getting started → Environment variables](../getting-started.md#environment-variables)).
   `.env` holds no secret; `.env.secrets` is never copied between hosts.
3. Start the database, for example the reference Compose service:

   ```bash
   docker compose --env-file .env --env-file .env.secrets \
       --file deploy/docker-compose.yml up --wait
   ```

4. Create account configuration files and copy `.env.credentials.example` to one
   `.credentials/<account>.env` file per live account directly on the VM.
   Deployment scripts never sync broker credentials.

   ```bash
   mkdir -p .credentials
   cp .env.credentials.example .credentials/shioaji-main.env
   chmod 600 .credentials/shioaji-main.env
   ```

5. On the target, start each deployment with a stable id, the account id and
   currency declared by its selected configuration, and a strategy name:

   ```bash
   ./deploy/trade.sh start momentum-paper paper USD momentum sim 60 \
       --config configs/paper.yaml

   ./deploy/trade.sh start momentum-live shioaji_main TWD momentum live 60 \
       --config configs/shioaji-main.yaml \
       --credentials .credentials/shioaji-main.env
   ```

   Use `live` only after broker and checkpoint procedures are satisfied.

   `poll_seconds` is optional. Left out, `trade.sh` passes no `--poll-seconds`
   and the runner polls every `default_poll_seconds(timeframe)`, a tenth of the
   timeframe within 5 to 300 seconds; give it only to override that. Mode comes
   first, so a `poll_seconds` needs a mode before it.

   `--credentials` may be repeated, for example a broker key file and a
   market-data login file; each is passed to Docker as an `--env-file`, in the
   order given. Each file may hold only blank lines, `#` comments and
   `NAME=value` lines with no leading whitespace, and no variable may be
   defined twice, within a file or across files; otherwise the start is refused
   and names the file and line or the variable, never a value. Live mode needs
   at least one.

Each selected configuration must explicitly bind the deployment account:

```yaml
strategy:
  description: |
    Trades one index future. Enters on a breakout, exits at the close;
    fixed size.
  account:
    account_id: shioaji_main
    currency: TWD
    initial_cash: 1000000
```

The image preflight rejects a missing or different `account_id` or `currency`,
and a missing `description`, before an existing container is replaced. Container names derive from
`deployment_id`, so the same image and strategy can run for multiple accounts:

```bash
./deploy/trade.sh start momentum-main shioaji_main TWD momentum live 60 \
    --config configs/shioaji-main.yaml \
    --credentials .credentials/shioaji-main.env

./deploy/trade.sh start momentum-alt shioaji_alt TWD momentum live 60 \
    --config configs/shioaji-alt.yaml \
    --credentials .credentials/shioaji-alt.env
```

Both containers receive the same `TRADE_TIMESCALE_DSN` and use the same
TimescaleDB. Their run and account identifiers keep persisted facts distinct.
The Docker label check rejects an obvious duplicate before replacement; the
durable `live-account:<account_id>` database lease is authoritative across
different strategies, configurations, and launch paths.

Containers join the Docker network named by `TRADE_DOCKER_NETWORK`, default
`quant_network`, from the process environment or else `.env`; the network must
already exist and reach the database. Each container carries the label
`io.librae.credentials`, the `--credentials` arguments exactly as given, in
order and joined by commas (empty when none; a path containing a comma is
refused). It holds no secret content. A caller that manages the credentials
files compares the label with the list it passes and runs `trade.sh start`
again on a difference. Read it with
`docker inspect --format '{{ index .Config.Labels "io.librae.credentials" }}' quant_<deployment_id>`.

`trade.sh start` reports success only after the runner publishes readiness.
The repository's `build_live_trader()` wiring does this after state restore,
durable ownership, and startup broker reconciliation. A custom runner must write
`${LIBRAE_READY_TOKEN}:<run_id>:<32-character-lowercase-hex-generation>` to
`LIBRAE_READY_FILE` after completing the same startup checks. An absent,
malformed, or stale marker does not make the deployment ready. The file lives
on a tmpfs that Docker mounts empty at every container start, so after an
automatic restart the deployment is not ready until the new process writes its
own marker. Source: "When the container stops, the tmpfs mount is removed"
([Docker tmpfs mounts](https://docs.docker.com/engine/storage/tmpfs/)). The mount belongs to the container `trade.sh start`
creates; `trade.sh restart` reuses the existing container as it was created,
and `inspect` warns about a container without it.

A live container also mounts the named volume `quant_<deployment_id>_halt`
and sets `LIBRAE_HALT_FILE` to a file on it, which `build_live_trader()`
passes to `LiveTrader` as `halt_file`; a custom live runner does the same. The
volume outlives the container, and `trade.sh` never removes it, so a halt the
state store missed holds across restarts and replacements
([Halt not persisted](operational-runbook.md#halt-not-persisted)).

Use the lifecycle commands without relying on shell process memory:

```bash
./deploy/trade.sh inspect momentum-main
./deploy/trade.sh restart momentum-main
./deploy/trade.sh halt momentum-main
./deploy/trade.sh reset momentum-main
./deploy/trade.sh stop momentum-main
./deploy/trade.sh stop momentum-main --force
```

`halt` sends SIGUSR1 to a ready deployment, whose engine halts trading
without the process stopping, and on a live deployment waits until the halt
file holds the request; `reset` sends SIGUSR2, asking it to reset that halt.
See [Halting a deployed run](operational-runbook.md#halting-a-deployed-run).

Normal stop sends SIGTERM, waits up to `TRADE_STOP_TIMEOUT_SECONDS`, and
preserves the stopped container for inspection or restart. `--force` is the
explicit SIGKILL path. Starting the same deployment again validates the new
image and configuration first, then gracefully stops and removes the old
container. A failed new launch remains failed for diagnosis; the script does
not blindly reactivate the old revision. `trade.sh stop --all` applies the same
graceful behavior to all containers carrying the Librae managed label.
Repository CI validates the multi-platform image, digest-only handoff,
strategy lifecycle, and durable account lease on a disposable Linux runner. It does not certify
registry authentication, image signing, cloud hardening, broker APIs, or real
credentials.

`trade.sh` rejects a live container that lacks the account label, such as one
created under the `quant_live_<strategy>` naming, because it cannot prove which
account that process owns; stop such a container before an account-specific
launch.

`LiveTrader.run()` is a blocking polling loop. A deployment should run it
under a supervisor appropriate to the environment and must provide durable
state, secret management, monitoring, and recovery procedures before live
capital is enabled. An operator can call `LiveTrader.halt(reason)` to persist a
fail-closed halt and cancel tracked broker orders; resumption requires an
explicit `reset_halt()` after reconciliation. `pause_entries(reason)` instead
blocks only orders that open or add
([Pausing entries](operational-runbook.md#pausing-entries)).

The [operational runbook](operational-runbook.md) is where the named
operator, secret rotation, and rehearsed alert/kill-switch/backup/restart
procedures for a given deployment are recorded.

### Saving a backtest from a deployed image

`trade.sh backtest` runs one strategy's backtest in a deployed image and
saves it to the platform database, so its run carries the same strategy
version as a sim of that image:

```bash
./deploy/trade.sh backtest momentum --start 2024-01-01 --end 2024-12-31 \
    --image <repository>@sha256:<digest> \
    --credentials .credentials/market-db.env
```

- It runs the Librae, configuration and schema checks of `start`, with mode
  `backtest`: no account, currency or description is needed.
- The runner gets `--mode backtest --start --end` and `--backtest-revision`
  set to the image ID, in a foreground `docker run --rm` without restart
  policy, readiness, halt or notifications, limited by `--memory` (default
  `2g`, no swap). The fixed container name `librae_backtest` lets one backtest
  run per host.
- `--config` and `--credentials` work as for `start`; `--force` replaces a run
  already saved under the same configuration and image.
- Afterwards it rebuilds the run's configuration in the image with
  `build_run("<strategy>", …)` and the same arguments, and fails unless
  `backtest_runs` holds the row with that `backtest_cache_key`, the run's last
  bar lies between `--start` and the end of `--end`, and `run_bars` holds bars
  for every symbol. Without `--force` an earlier identical run passes as a
  cache hit; with it, the run must not be the one saved under that key before
  the backtest started.

The runner therefore names its strategy after its package, builds its
configuration with `build_run`, and saves through `save_strategy_results()`
with `options.backtest_revision`, `options.replace_existing` and
`store_bars=True`. A runner that builds its own configuration, ignores the
window, the revision or `--force`, or saves nothing fails the check. The data is whatever the market data store holds when the
backtest runs.

`--start` and `--end` belong to the runner CLI and replace
`strategy.params.start`, `end` and `periods` for that run; sim and live refuse
them. The database writer does not store `strategy.auxiliary_subscriptions`,
so the runner refuses a backtest that declares them before it runs, unless
`--no-db` is given.

### Development checkpoint compatibility

The relevant identities are intentionally not interchangeable:

| Identity | Purpose |
|---|---|
| `config_hash` | Resolved engine configuration |
| `execution_identity` | Adapter-observed broker, environment, endpoint/venue, and opaque account fingerprint |
| `runtime_revision` | Caller-owned code or image identity stored in a live checkpoint |
| Image digest or image ID | Selected deployment artifact; `trade.sh` uses the actual image ID as `runtime_revision` |
| `deployment_id` | Stable container/process slot |
| `run_id` | Engine run restored from the checkpoint; a sim on another `runtime_revision` continues it under a new one |

The live runtime requires a non-empty `runtime_revision` and execution
identity. It accepts only the current checkpoint schema (or a previous one
`state.py` names as additive, below) and exact revision and
execution-identity matches; it does not convert,
discard, adopt, or overwrite incompatible state. The compatibility check runs
before broker reconciliation, order lookup, or submission. A
shadow-simulation checkpoint may be discarded and recreated.

A sim started on a different runtime revision continues the checkpoint's
account as a new run: the same cash, positions, pending decisions and halt. The
new run's `state_recovered` event names the run it continues and the equity it
took over, from which its `strategy_performance.net_pnl` counts. The old run
ends at its last checkpoint: the fills, financing payments and equity points it
wrote after that, such as those of a bar its strategy failed on, are deleted
from it, since the new run writes them again. The event keeps where the old run
was cut and, in `removed`, how many rows that deleted, as the log does; the old
run's KPIs are recomputed.
The P&L, fills and costs of the linked runs therefore add up to the account's.
A trade held across them counts once, in the run that closes it, except an
order group with exits in two runs, which counts as one trade in each. The
strategy object is built anew, as on any restart. A changed setting changes
`config_hash` and starts from the configured cash instead. A checkpoint the new
revision cannot read is refused; the message names the cash and positions it
holds, and `--reset-state` drops them.

For live deployments, treat a runtime revision change as an operational
migration:

1. Stop the existing runner.
2. Reconcile broker positions, open orders, and balance against the stored
   state.
3. If exposure or active orders remain, keep the matching revision or close
   them through an explicit operator procedure; do not discard the checkpoint.
4. Start the new revision with fresh state only after the broker account is
   confirmed flat, and retain the old checkpoint for audit.

Two independently versioned things are easy to confuse here. The database
schema revision lives in `librae_schema_revision` and is upgraded by the
deployment (see [Schema revisions](#schema-revisions)). The **checkpoint
document version** (`_STATE_SCHEMA_VERSION` in `librae/live/state.py`) is
stored as `schema_version` inside the JSON in `execution_runtime_state.state`,
is compared for exact equality on load, and **nothing migrates it
automatically** — neither database initialization nor a schema upgrade
transforms stored checkpoint JSON. The one exception is a previous version
whose only difference is fields none of its writers could hold, named beside
`_STATE_SCHEMA_VERSION`: it loads with those fields empty, so those bumps
alone do not force a flat stop. A changed runtime revision still does, as above.

Any other version is rejected outright rather
than silently defaulted, and the refusal names the versions involved and the
procedure. That is deliberate, not a missing feature: the document holds
positions, cash, in-flight orders and the halted flag, so a defaulted field
would let the local book disagree with the broker. Most changes are not
safely defaultable — forgetting a cancel intent or a bar's already-filled
quantity diverges silently, which is the failure this prevents.

A checkpoint may also carry unacknowledged OHLCV audit rows and, in live,
position events, so migrating one externally means carrying those queues too or
accepting that their rows are lost from the tables; they are analytics, not the
book.

The procedure is the same whichever version is stored. Stop flat and start a
new checkpoint, or externally migrate the JSON document and key only after
reconciling its positions and active orders to the same authenticated broker
account. What each version changed is recorded in the commit that bumped it,
which is why it is not restated here.

A configuration, broker environment, endpoint, or authenticated account change
produces a different `state_key`, making the new runner appear to have no
matching checkpoint. On CCXT venues, which expose no portable account
identifier, the account fingerprint is derived from the API key, so **rotating
an exchange API key also changes the live `state_key`** even though the account
is unchanged; rotate only against a flat book, using the same procedure. Startup
position/open-order reconciliation remains a separate safety check, not a
replacement for the operator procedure above. `--reset-state` clears simulation
checkpoints only and refuses live ones outright, because a `config_hash` alone
cannot select between paper and production state.

For a direct non-container launch, the caller must provide an equivalent
immutable identity:

```bash
python -m my_strategy.run --mode live --poll-seconds 60 \
    --runtime-revision strategy-package-sha256-or-clean-source-revision
```

A clean full commit SHA is acceptable when it identifies all strategy and
Librae code used by the process. A dirty checkout needs a content or package
digest instead. Librae deliberately does not inspect the checkout or choose
this identity.
