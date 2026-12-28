# Live and sim runtime behavior

Runtime behavior of live and sim runs: reconciliation, data readiness and
staleness, OHLCV audit delivery, and monitoring. Part of the [engine usage
guide](../engine-usage.md).

## Contents

- [Reconciliation (live only)](#reconciliation-live-only)
- [Data readiness and staleness (live and sim)](#data-readiness-and-staleness-live-and-sim)
- [OHLCV audit delivery](#ohlcv-audit-delivery)
- [Sim monitoring](#sim-monitoring)

## Reconciliation (live only)

Startup reconciliation runs automatically when `LiveTrader.run()` starts.
When no order or grouped execution is active, the checks repeat every
`reconciliation_interval_seconds`. Reconciliation is a no-op in sim mode:

- **Orders**: restore the checkpoint first, recover placement-attempted orders
  by the client order id it holds, unique to each order, poll tracked orders,
  then compare the broker's open orders on configured symbols. An untracked
  order is treated as an orphan: do not guess ownership or invent a fill; halt
  for operator review.
- **Positions**: `get_position(PositionRequest)` is called only for this strategy's
  configured symbols; it is not described as a complete account snapshot. A
  restored checkpoint keeps its entry time and accumulated costs, while broker
  side/quantity is a reconciliation assertion. A mismatch or unreadable
  configured-symbol snapshot halts (a periodic round the adapter reports
  unavailable is the bounded exception below). A first run with no
  checkpoint must be flat: broker exposure alone cannot reconstruct the
  engine's cash, accumulated entry costs, or risk epoch, so a non-flat first
  run halts and requires the matching checkpoint or closing that exposure at
  the venue; `request_flatten` closes only positions in the engine's own
  ledger. Crypto spot uses base-asset balance inventory, not the
  derivatives-only positions endpoint. A sell that reduces or closes owned
  inventory is valid; opening or adding a short is refused in every mode (see
  quantity and short feasibility above). A rolled series is read per dated
  contract: the one its position holds, the one its schedule holds now or,
  between sessions, from the next, and those of its queued orders; a position
  or open order on any of them that the ledger does not hold is a mismatch or
  an orphan.
- **Cash** (`_reconcile_cash`, for adapters exposing `get_balance()`): warns
  only, never overwrites. A Telegram alert fires once discrepancy exceeds
  `LiveTrader.CASH_RECONCILE_TOLERANCE_PCT` (default 1%). Broker free/total
  semantics vary by account mode, so blindly overwriting can corrupt a valid
  ledger. A missing capability or unreadable balance is logged explicitly;
  best-effort means non-fatal, not silent. The broker's free balance acts on
  entries at submission instead, withholding one it cannot fund (see
  [the order contract](order-contracts.md#related-multi-leg-order-contract)).
  Fees estimated for an adapter whose fill reports carry none
  ([Broker Adapter Design](../../architecture/brokers.md#broker-adapter-design-libraebrokers))
  differ from the broker's charges; the difference accumulates in the ledger
  cash and alerts here once past the tolerance.

A periodic round whose broker read raises `BrokerUnavailableError` (the
adapter's statement that the venue did not answer; see
[Broker Adapter Design](../../architecture/brokers.md#broker-adapter-design-libraebrokers))
is skipped instead of halting, because a skipped round is only a longer
interval:

- The next attempt waits the normal interval; the venue is not retried harder.
- An unavailable balance read counts as a skipped round here, although cash
  reconciliation is otherwise best-effort.
- Skips are tracked over the market-data fetch-health window
  (`LiveTrader.FETCH_HEALTH_*`), so an intermittent venue surfaces as well as
  a dead one: one alert when skipped rounds in the window reach the alert
  count, one recovery notice once they fall to the recovery count.
- Only consecutive skips halt, at
  `LiveTrader.RECONCILIATION_UNAVAILABLE_HALT_ROUNDS`, with "Periodic
  Reconciliation Unavailable": every answered round runs a full reconcile, so
  intermittent skips thin coverage without removing it.
- A mismatch, an orphan order, any other read error, and every startup or
  restore read still halt immediately; a periodic read that raises
  `BrokerSessionLostError` ends the run for a new login instead
  ([lost sessions](#data-readiness-and-staleness-live-and-sim)).
- `reset_halt()` starts a fresh window and makes the next cycle run a round
  before any strategy decision, since the operator may have touched the
  account while halted. Decisions wait until a round answers and matches: a
  mismatch or orphan halts again, and an unavailable round is skipped and
  counted as above, retried at the normal interval. Heartbeat and
  market-data monitoring keep running meanwhile, but marks and the
  `max_drawdown_rate` circuit pause until the round matches, so watch the
  book manually during that window.
- Neither the skip history nor that wait is checkpointed: a restart re-runs
  startup reconciliation, which fails closed and serves as the round.

During a run, `ExecutionReport` is the only source that changes the local
position ledger. `execution_runtime_state` atomically checkpoints the cycle
timestamp, per-symbol bar watermarks, pending intent, cash, positions, last
prices, equity peak, halt and entry-pause flags, risk counters,
target-rebalance lifecycle, funding watermarks and the bars unread funding is
charged on, and active order queue. The
current runtime-state schema persists scalar account state, the caller-owned `runtime_revision`, and exact/rolling contract
identity nested in active `OrderRequest` values. Only the current
checkpoint is accepted; every older schema requires an explicit external
migration or removal.
Pending strategy decisions use an explicit `order_intents` or
`portfolio_weights` type tag so simulation checkpoints preserve the public
decision variant exactly across JSON storage and restart.

A simulation cycle that raises goes back to its last checkpoint before the
next poll retries it, so a retry in the same process does what a restart
would: a queued decision is still queued, and no fill, charge or decision
counts twice. A cycle that failed before its decision was checkpointed calls
`Strategy.on_bar` again for the same bar. A live cycle that raises keeps what
it did, since its orders went out: the next poll goes on with its queue. In
both modes a checkpoint the store did not take is written again on every poll,
and no new bar is processed until it lands.

The checkpoint that queues a live decision's orders, or registers its target
rebalance, also moves the watermark past the bar, before any order goes out. A
restart, a poll after a failed one, or a halt reset therefore never decides
again a bar whose orders may have gone out. An order recorded as sent is
looked up at the venue; the rest of the queue goes out, except the entries a
restart drops (below); and an unfinished target rebalance, which **State
Recovered** then names, goes on at the next bar. Only a process that dies
before that checkpoint, with nothing sent, decides the bar again.

The strategy instance itself is deliberately outside this checkpoint. If
`Strategy.on_bar` raises, the same data event can be retried in the same
process with any instance mutation from the failed call still present. A
process restart constructs a fresh strategy object while restoring the
engine's `period_index` and execution state. Strategies promoted to sim/live
must therefore make `on_bar` retry-safe for an equivalent `Context` and
reconstruct restart-relevant decisions from `Context` plus causal input
history; mutable instance counters, cooldowns, or online estimators are not a
durable trading-state mechanism.
`_STATE_SCHEMA_VERSION` is the single code-level version constant and must be
bumped whenever the checkpoint or any persisted nested dataclass changes
shape; it is not a business/domain version.
`broker_orders` keeps completed
and active order facts for audit/idempotency without growing the checkpoint.
Placement-attempted and its UTC wall-clock timestamp are saved before network
I/O, so an ambiguous placement outcome is looked up rather than blindly
retried, and local order age survives restart. A start drops the entries
the checkpoint holds queued but never sent, since they were decided on bars
from before the restart: each is a `decision_skipped` event (reason
`planned_before_restart`), under one **Decision Skipped** alert, and the
strategy's next decision, or a target rebalance's next replan, plans again
from fresh bars. Exits are never dropped, nor the legs of a roll
([live roll](instruments-and-futures.md#rolling-a-position-on-the-schedule)). A group whose entry already went
out keeps its other entries, which hedge it; any other group keeps only its
exits. The groups that have sent an entry are checkpointed at placement. A
drop the store does not take fails the start, recording nothing.

A running process drops the same entries (reason `held_by_store_outage`) when a
state store outage held them back until their symbol, by its calendar, had
completed a newer bar for the strategy to decide on; the unsent entries of a
group go together once one of them is outdated. The first poll whose store
answers drops them before it sends anything, and one whose drop the store does
not take sends nothing. An entry the outage did not hold back is never dropped
for its age: over a closed market, behind an order still working, for a
contract switch or between slow polls it waits its turn.

The `broker_orders` row's `error` keeps what a
failed placement raised: the venue's reason for a definite refusal, which is
`rejected`, or the error of an unknown outcome, whose status stays unresolved
because the order may still rest at the venue; an unknown outcome's error is
written before the lookup that follows it, since the checkpoint leaves it out.
Venue text is stored with NUL dropped and lone surrogates escaped, which
PostgreSQL would otherwise refuse, and so is a runtime event's detail. A row whose checkpoint write
fails is carried by the next checkpoint that lands, even when the order went
terminal meanwhile and left the snapshot. A row the store refuses while it
still accepts the snapshot is dropped rather than failing every later
checkpoint, a halt's included: it is recorded as an `order_row_rejected`
runtime event, alerts once, and sets `LiveTrader.order_ledger_degraded` for
the rest of the process. A save the store fails with
`StateStoreUnavailableError` (from `librae.integrations`), as the reference
store does for a timeout or lost connection, is an outage instead and keeps
every row carried; a store raises it only when the rows got no verdict.
Analytics callbacks remain
projections; they are not broker fill truth. `runtime_revision` deliberately
does not form part of the checkpoint key; [`data-ownership.md`](../../architecture/data-ownership.md) is the canonical
home for what that key contains.
An existing live checkpoint with a missing or different revision is rejected
without conversion, discard, or overwrite. Selecting its matching old
revision is therefore a valid rollback; adopting a new revision requires an
explicit checkpoint migration or a flat-account reset. This compatibility
check happens during state restoration, before broker reconciliation, order
lookup, or submission. Live mode first holds a PostgreSQL session advisory lock
for `live-account:<account_id>`, then one for the checkpoint key, for the
process lifetime. The account lease prevents a different strategy or
configuration from controlling the same declared account; the checkpoint
lease prevents concurrent mutation of the same restart state. A second owner
fails before broker reconciliation or order submission. Custom durable stores
provide the equivalent `acquire_lease` / `release_lease` contract for both
namespaced keys.

## Data readiness and staleness (live and sim)

Checked on every poll cycle, including while an order is active, not just at
startup.

Freshness is judged against the **next observation's expected close** for that
subscription's own timeframe and calendar, not a fixed wall-clock age. So a
Friday XNYS daily bar is not late until Monday's session closes, a holiday
does not make a feed look dead, and DST moves the boundary with the venue.
`STALE_DATA_TOLERANCE_BARS` is bounded publication slack applied *after*
that boundary — wall-clock on purpose, because it models a feed publishing a
completed bar late rather than extra market time. `librae/core/readiness.py`
holds the evaluator; it is pure, so backtest and live reach the same verdict
on the same fixture.

`session_mode` defaults to `extended`, so an observation outside the regular
session is the common case rather than an edge case. It anchors on the next
regular segment, not on a bare interval — otherwise the weekend behaviour above
would be lost for the default configuration. The boundary is a deadline, not a
prediction, so resolving a post-market bar to the next segment is deliberately
lenient: it cannot make a healthy feed look dead.

Segments are half-open on every calendar, so a period ending at a segment
close is followed by one in the next segment or session. The invariant that
holds everywhere is that the next close must be strictly later than the
current one; when the first candidate is not, the segment ended at that
boundary and the next observation completes in the next segment: the TAIFEX
day segment after the 05:00 night close, the afternoon after a lunch break.
Resuming at the next session instead would leave a stall in the rest of this
one unnoticed. A boundary resolving to the observation's own close would make
a healthy feed look permanently stale.

If the calendar cannot answer at all, freshness degrades to the bare interval
rather than raising — staleness monitoring exists to catch a dead feed and must
not itself become a way for a poll cycle to die. That is logged once per
subscription, because it means weekend and holiday awareness is lost there.

Both live and sim fail closed on a stale frame: it never reaches the strategy
or the broker. Simulation runs against a live feed too, so an observation past
its expected close means the same thing there. Backtest is unaffected — it
replays history, where staleness relative to wall clock has no meaning, and
never reaches the poll cycle.

A stalled feed is judged the same way whatever adapter serves it, and only
judged: the engine never restarts a run for staleness or failing fetches.
From the engine a frozen connection looks like a quiet market, and a
stateless source failing through a venue outage or a rate limit would gain
nothing from a restart but a startup reconciliation against a venue still
down.

- Freshness is judged every poll once a symbol is warmed up, a failed fetch
  on the cached frame it falls back to. The crossing into stale alerts
  **Stale Data** and records a `decision_skipped` runtime event with reason
  `market_data_stale`, once per episode.
- Only an answer not judged stale resets the failure count, so a feed that
  alternates errors with its last good frame still reaches **Market Data
  Fetch Failed**.

A restart is the fetcher's call, or the order adapter's. One whose stateful
session or stream is gone for good raises `BrokerSessionLostError`
(`librae.integrations`): a fetcher from a fetch, an order adapter from a
read or an order's preparation, which fails the cycle instead of counting
toward a halt. A fetcher whose market is closed may wait to raise it, but
only until the new process still has time to be ready by the open: a decision
at the open otherwise waits for the restart. The first one, from the order
adapter or a required symbol, primary or auxiliary, locks the run: no
later answer unlocks it, since a cache, a warmup or a backoff says nothing
about the session. From that cycle on no strategy decision is made and
no order is placed: queued orders, and the exits of a flatten waiting on its
halt's cancels, stay in the checkpoint for the next process to send after
startup reconciliation, which drops the queued entries (see
[Reconciliation](#reconciliation-live-only)). Periodic reconciliation stops too: a read failing on
the dead session would halt an account the next process reconciles anyway.
Between poll cycles the run then exits: **Broker Session Lost** alerts, no
clean stop is recorded, and the supervisor starts a new process, which logs
in afresh and restores state as after any crash. Before exiting:

- an operator's pending flatten, which cannot go out on a lost session,
  becomes a halt (`flatten not executed: broker session lost — <reason>`),
  and pending halts are applied, both to the halt file and the checkpoint;
- a failing checkpoint is written again. While it still fails the run keeps
  going, alerting once, until `LiveTrader.SESSION_LOST_EXIT_DEADLINE` after
  the loss, and then exits anyway, its alert listing the orders the
  checkpoint lacks.

An optional symbol's lost session is only a failed fetch.

`RunConfig.optional_symbols` names the subscriptions a strategy can run
without. Every other subscription is required and blocks strategy evaluation
until it has a usable observation; reconciliation, order monitoring and
heartbeat keep running while it is held.
An optional subscription is stepped over with a diagnostic and cannot hold the
warmup gate either. It is a run policy rather than instrument or subscription
identity — the same instrument can be load-bearing for one strategy and a
nice-to-have for another — and it affects results, so it is part of
`config_hash` (sorted, since membership has no observable order). The primary
symbol cannot be optional: it is the default symbol for bare intents and the
run's cadence anchor. Set it in the strategy config as a top-level
`optional_symbols:` list, or pass it to `RunConfig` directly.

## OHLCV audit delivery

The runtime advances its watermark and lands the checkpoint before the audit
row is written, so without a queue a failed write would be lost outright: the
writer treats an equal row version as an idempotent no-op, and nothing else
re-delivers it.

A sink that declares `durable_ohlcv_delivery = True` gets at-least-once
delivery. The row is queued in the checkpoint before it is offered and removed
only once the call returns, so a failed write retries on the next cycle and a
crash between acceptance and acknowledgement replays after restart. Duplicate
delivery is harmless because the writer stores each row version once. Each
queued row carries `observed_at`, when the engine first received that version,
so a retry or a replay after restart records when the bar arrived rather than
when the database came back. The first-party TimescaleDB path declares this
and writes `run_bars`; a retry never re-runs a strategy decision or a broker
order, because it is a persistence concern only.

Each decision also offers, for each symbol it advances, the bars of its
window that no earlier decision of that symbol recorded: the whole window at a
start, bars that arrived while warmup was short, catch-up bars a live run
stepped over, the bar of a live cycle that failed after its decision. It does
so after the decision's orders go out, so recording never delays one. After a restart, the fetch offers the window the last
decision before it read, to backfill rows a crash kept from the table; older
bars it fetched are left out, since a fetch can reach further back than any
decision read and a crash can lose only that last window. Neither is
queued, since either can run to thousands of rows; they go to `on_ohlcv_batch`
as one call per symbol when the sink provides it. A refusal is logged, the
rest is skipped, and the cycle still decides its new bar. A later version of a
bar already decided is rare and is what the audit keeps, so it rides the
queue; a burst of them is flushed whenever the queue fills, so a healthy sink
loses none to the bound. A sink with `on_ohlcv_batch` takes queued rows of one
symbol in one call, so a burst does not hold the decision for a write per row;
a durable sink's batch path must raise on a failed write, as `on_ohlcv` does,
and declare `durable_ohlcv_delivery` too, or the constructor refuses it.

Any other callback keeps the documented best-effort contract: it is invoked,
its failure is logged, and nothing is queued. The engine cannot acknowledge on
a caller's behalf, and queueing would grow the checkpoint for work it can
never retire.

A durable sink must let its failure propagate. A sink that declares durability
and then swallows its own errors returns normally, which the engine reads as
acknowledgement — the row is dropped and the queue never engages.

The queue is bounded, and reaching the bound drops loudly rather than halting.
Each dropped row is recorded as a `decision_skipped` runtime event with reason
`ohlcv_audit_delivery_failed` and its full identity, an alert fires once, and
`LiveTrader.ohlcv_audit_degraded` reports the condition until delivery catches
up. Trading continues: these are OHLCV bars, the most recoverable data in the
system — a gap's values can be re-fetched from the source, though not when the
run received them, and nothing in the book depends on it, so stopping the book
to protect it would cost more than it saves.

Both the stale alert and the not-ready alert are edge-triggered: one
diagnostic when the condition starts and one when it clears, not one per poll
cycle.

Live also does not replay an outage backlog into the market. If a fetch returns
multiple bars newer than the durable watermark, only the latest completed bar
is evaluated and the skipped count is alerted. Sim continues to replay every
uncommitted bar, up to `LiveTrader.SIM_REPLAY_MAX_BARS` of them (a week of
one-minute bars). The bound counts bars because it bounds the catch-up cycle,
so a short warmup does not shrink it; a wall-clock span would refuse a tiny
backlog that waited out a long market closure. A larger backlog stops a sim's
evaluation until restart, as `Shadow replay backlog exceeded` logs. The optional `clock` constructor dependency exists to make
time-based integrations deterministic; production defaults to UTC now.

## Sim monitoring

```python
from librae.orchestration.live import build_live_trader

trader = build_live_trader(
    strategy=MyStrategy(),
    feature_fn=prepare_signals,  # the same ETL pipeline
    config=config,  # a RunConfig (usually built via librae.orchestration.cli.build_run())
    # options is the companion RunOptions returned by build_run().
    database_enabled=options.database_enabled,
    telegram_config=options.telegram_config,
)
trader.run()
```

The factory composes built-in adapters and, when enabled, TimescaleDB and
Telegram. Advanced callers construct `LiveTrader` directly and inject
`adapter`, `order_adapter`, analytics callbacks, `alerts`, and `state_store`
independently. The engine never selects these implementations from config.
