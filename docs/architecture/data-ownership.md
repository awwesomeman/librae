# Data acquisition and ownership boundary

Part of the [architecture](../../architecture.md).

| Mode | Supplied by | Librae does | Librae does not |
|---|---|---|---|
| Backtest | Caller-prepared DataFrame | Validate OHLCV/features and run deterministic events | Read TimescaleDB or call a broker/vendor API |
| Sim | Injected `LiveTrader.adapter` or orchestration factory | Poll completed-bar snapshots and retain a rolling history | Subscribe to streaming ticks or ingest third-party factors |
| Live | Same as sim | Poll bars, submit orders, and require durable runtime state | Treat analytics storage as execution state |

The engine's default sim/live warm-up calls its injected adapter directly.
DB-first history plus API gap filling is a caller-owned policy injected through
`warmup_fetcher`; it is not a hidden engine fallback. The repository's
`librae.orchestration.live.build_live_trader()` factory supplies the built-in broker,
TimescaleDB, and Telegram integrations and accepts explicit third-party
adapter factories, notifier, and state store instances. Direct `LiveTrader`
construction never imports reference integrations. Sim may run in memory,
while live always requires an explicitly injected durable `state_store`. The
store must declare `restart_durable = True`; the persistence methods alone are
satisfied by a dictionary, so live fails closed on a store that declares
nothing rather than reaching order-capable startup with no recovery state.
Live also requires a local `halt_file`: a halt made while the store is down
reaches the checkpoint only once the store answers, and the file keeps a
restart in between halted.

The bars a run saw are evidence of that run, not market data, and the engine
never reads them back to decide. Sim and live store in `run_bars`, keyed by
run and with when the engine received each version: for each symbol a
decision advances, its primary-subscription bar and the part of the window
behind it that no earlier decision of that symbol read; every later version
of a bar already decided; and, after a restart, the window the last decision
before it read, as re-read. Auxiliary subscriptions are not stored, and the
bars a batch feature reads for a symbol the event does not advance are stored
only once a decision of that symbol reads them. A backtest
records the exact subscriptions and range it used in `backtest_runs`; it
copies its input bars only when saved with `store_bars=True`, for charts and
for what is stored of its signals (see
[Signal effects](database.md#signal-effects)).
Collected market data belongs to the caller, which owns its store, its
revisions and how it names instruments. A run's `symbol` is the engine's alias
for the instrument within that run, which the caller maps to its own naming;
it is never a market-data key.

Database-backed backtest reuse is opt-in. `config_hash` identifies resolved
engine configuration only; it does not identify caller-owned strategy code or
input data. A caller that wants cache reuse supplies one immutable
`backtest_revision` covering both, and persistence derives a separate
`backtest_cache_key` from that revision and `config_hash`. Without a revision,
the backtest executes and persists as a new run; this is a first-class
no-cache mode, not a legacy compatibility path. Librae does not inspect Git or
hash caller data implicitly.

Live checkpoint compatibility follows the same ownership boundary but uses a
separate `runtime_revision`. It is an opaque identity supplied by the caller's
orchestration and is not part of `RunConfig` or `config_hash`. Live mode
requires it, persists it in the checkpoint, and rejects a missing or different
identity before broker reconciliation or order work. The engine does not
inspect Git, package metadata, or container images to derive it. A sim whose
checkpoint names a different revision starts a new run under the same state
key that continues the old run's account: cash, positions, pending decisions
and halt. The new run's `state_recovered` event names the run it continues, and
its first checkpoint replaces the old one.

Each run stores its strategy version: `code_revision` is the caller's
revision (`runtime_revision` for sim and live, `backtest_revision` for a
backtest), `version_settings` is the config without its environment (mode,
range, data source, broker, account, per-symbol routing,
`live_order_timeout_seconds`), and `strategy_version` hashes the two
(`librae.core.run_config.strategy_version`). A run without a revision is
unversioned. Both are fixed once written: rewriting a run under another
revision is refused. The reasoning is in
[the strategy version decision](../decisions/2026-12-10-strategy-version.md).

Live mode also requires the selected order adapter to report a sanitized
`ExecutionIdentity` before checkpoint lookup or run registration. Broker,
paper/sandbox/production class, endpoint/venue label, and an opaque hash of
the authenticated account form this identity; credentials and raw account IDs
never enter logs or persistence. The live state key is
`live:<config_hash>:<execution-identity-digest>`, so coincidentally flat paper
and production accounts cannot resolve the same checkpoint. Account ownership
leases use the observed broker identity rather than the caller's display
`account_id`.

`Backtest` does not infer column names, timestamps, symbols, or data-source
semantics: callers pass the canonical `(symbol, datetime)` UTC index.

`timeframe` defines the completed strategy bar and data-event clock.
`poll_seconds` independently defines the runtime loop cadence: each cycle may
refresh active orders, run due reconciliation/heartbeat work, and check the
completed-bar endpoint. Unset, it is a tenth of the timeframe, 5 to 300
seconds; sim/live warns when an explicit value is not shorter than one bar.
A faster poll does not create a strategy event or an intrabar
PnL/risk mark; only a newly completed bar does. Streaming market-data
subscriptions and an independent quote-driven risk clock are not implemented.
Third-party data is joined point-in-time by the caller and returned as extra
columns from the same adapter snapshot; see
[External market data and factors](../guides/external-data.md).

Events follow the bars' availability. When the primaries share one bar grid
(`bar_grids_align`, read from the calendars' session boundaries rather than
their names: intraday, every segment opens at one phase of the period's grid;
a day, week or month bar never starts while another symbol's is open), bar
starts already order the bars by completion, and every mode runs one event per
bar start, keyed by it. Off one grid a later-starting bar can complete first,
so every mode runs one event per instant at which primary bars become
available:

- The event is keyed by that instant: the `ts` of its equity and snapshot
  rows, of its `Context` and of the checkpoint's last decided event, which is
  then not a bar start. Calendar logic keyed on bar starts reads each bar's
  own start from `Context.market_data`, which such a run always carries;
  signals keep their bar's start. A bar counts as available no earlier than
  its symbol's previous bar, so a late bar holds only its own symbol, and a
  warning names the symbols it delayed.
- Each leg fills on its own bar, so `PortfolioWeights` and `group_id` orders,
  which execute on one event, are refused when their legs' bars are not in
  the deciding event. At the end of a backtest each position closes on its
  own last bar.

Within those events:

- A bar's `available_at` is when it is safe to observe. An adapter that holds a
  bar ending its trading segment for `SEGMENT_END_SETTLE` stamps the settle
  into it (`settled_available_at`), so that bar is available, and decided, a
  settle after another grid's bar of the same start.
- A decision is made when its event's bars are all available, the latest
  `available_at` seen so far. A backtest or sim fills its intents, and a
  drawdown or margin-call exit it queues, on each symbol's first bar that
  starts at or after that instant; sim checkpoints the instant with each. Live sends its orders
  when it decides, and an intent for a symbol without a bar in the event when
  that symbol's next bar is decided.
- Sim/live decide an event once with each required symbol whose next bar is
  available by the event's availability: by the `available_at` its source
  declares (`market_data_available_at`), else its completion floor. A shut
  market or a later publication does not hold the rest. The event waits
  `LiveTrader.COHORT_HOLD` for such a bar's arrival jitter; a bar arriving
  later is decided at its own start, or off one grid its own availability,
  when it arrives, ordered by its symbol's watermark alone. On one grid,
  sim decides that start again with its bars already decided, the new
  decision replacing what the earlier one left pending and seeing each held
  position's bar count as the first did, until a later bar executes and so
  acts on the earlier decision. After that the bar is
  decided without them, reading every symbol only through its start, as of
  its own availability, so its fills do not wait for the later bars.
  A start decided again rewrites its equity point, its return still taken
  over the point before it and its turnover counting every fill since then.
  A bar decided once a later event is committed, a later bar has executed
  or a later point is written writes no point: its start keeps the point written then, if any, and its
  fills are valued at the next point. A backtest has a point at every
  start, so a start where only the late symbol had a bar has none in sim.
- Known gap: where one symbol's segment-ending bar carries the settle, live
  decides the others at their own availability without it and that bar in a
  later event, while a backtest decides them together at the settled
  availability and fills the others later. With 24/7 and XTAIFEX at M5, an
  intent on the 05:40 bars fills the 24/7 symbol at 05:50 in a backtest when
  the TAIFEX bar carries the settle, and at 05:45 when it carries only its
  completion floor.

Runtime health follows that polling contract rather than the strategy bar
timeframe. The resolved `poll_seconds` is persisted with run metadata, and a
heartbeat is
stale after three missed poll cycles. The standalone watchdog and the console
consume the same multiplier.
