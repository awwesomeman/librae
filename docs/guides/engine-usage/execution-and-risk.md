# Execution policy and risk controls

Fill assumptions, liquidity caps, risk controls and portfolio diagnostics
across backtest, sim and live. Part of the [engine usage
guide](../engine-usage.md).

## Contents

- [Execution policy, risk controls, and portfolio diagnostics](#execution-policy-risk-controls-and-portfolio-diagnostics)

## Execution policy, risk controls, and portfolio diagnostics

Fill-field and liquidity assumptions have one typed source:
`RunConfig.execution`. `build_run()` defaults to next-open simulation and a
10% per-symbol bar-volume cap in every mode. Direct `Backtest(...)`
construction resolves the same `ExecutionPolicy()` defaults; unlimited
liquidity therefore requires
`execution=ExecutionPolicy(max_bar_volume_participation_rate=None)`.
When `config=` is supplied, passing a second `execution=` or `risk=` policy is
rejected instead of silently choosing one source.
Backtest/sim enforce configured liquidity caps in the fill model. Live uses
them for request sizing, then lets broker execution reports determine actual
fills. Emergency live exits bypass local caps so the broker owns partial-fill
truth.

```python
from librae import ExecutionPolicy, RiskPolicy, RunConfig

config = RunConfig(
    ...,
    reconciliation_interval_seconds=300,
    market_data_workers=1,
    execution=ExecutionPolicy(
        max_bar_volume_participation_rate=0.1,
        # Optional session-level cap; both fields must be set together.
        adv_lookback_sessions=20,
        max_adv_participation_rate=0.01,
        # Backtest-only whole-book wait for a closed-market execution event.
        max_rebalance_delay_bars=2,
        # Opt in to independent per-symbol residual slicing.
        rebalance_residual_policy="defer_symbols",
        warmup_periods=720,
        # Client-side backstop; see OrderIntent.time_in_force for the
        # broker-native day/gtc/ioc/fok instruction.
        live_order_timeout_seconds=120,
        # Backtest only. Call the strategy one minute before each
        # regular close and at each regular open instead of on every bar.
        decide_at=[
            {"anchor": "regular_close", "offset_minutes": -1},
            {"anchor": "regular_open", "offset_minutes": 0},
        ],
    ),
    risk=RiskPolicy(
        max_position_weight=0.3,  # 30% of latest known equity
        max_gross_exposure=1.2,  # reject targets above 120% gross
        max_net_exposure=1.0,  # reject targets above 100% absolute net
        max_drawdown_rate=0.2,  # liquidate and halt after a 20% drawdown
        max_order_notional=25_000,  # reject larger entry/add orders
        max_limit_price_deviation_rate=0.1,  # live limit-price collar
    ),
    params={"lookback": 20},  # strategy logic only
)
```

`execution`, `risk`, and `params` are separate SSOTs. Putting execution or
risk keys in `params` raises immediately; the engine never reparses a
free-form strategy dictionary for portfolio controls.

Hash-included mappings (`params`, cost overrides, and instrument overrides)
accept JSON-like values only: string keys; `None`, booleans, integers, finite
floats, and strings; plus nested dictionaries, lists, or tuples. Construction
copies and freezes those containers. Arrays, sets, custom objects, non-finite
floats, and non-string mapping keys are rejected instead of being converted to
an unstable string representation. List and tuple inputs with equal content
share one sequence representation; scalar types remain distinct in
`config_hash`.

`RunConfig.runtime.reconciliation_interval_seconds` and
`RunConfig.runtime.market_data_workers` are operational settings rather than
strategy semantics, so they do not change `config_hash`. Fetching is sequential
by default because many vendor SDK
clients are not thread-safe; a value above one opts into bounded per-cycle
concurrency. `LiveTrader.last_cycle_diagnostics` reports per-symbol fetch time,
strategy time, broker-order time, total cycle time, and whether the cycle
exceeded `RunConfig.runtime.poll_seconds`. Left unset, `poll_seconds` is a
tenth of the timeframe, at least 5 and at most 300 seconds (`default_poll_seconds`).

- `max_bar_volume_participation_rate`: one cumulative per-symbol volume budget per
  simulated data event across entries, additions, reductions, ordinary
  closes, stops, margin-call reductions, drawdown exits, and terminal exits.
  Next-open, limit, and protective fills use the previous completed bar's
  volume because the execution bar's final volume is not known at their fill
  timestamp. Live planning uses the latest completed
  bar, so this keeps the simulation and live information sets aligned.
  "Previous" means that symbol's own last observed bar, not the previous
  timestamp, so a sparse cross-market panel stays correct — and across a gap
  that bar can be old. Volume is the one stale value the engine does expose to
  execution: the alternative, refusing to trade after any gap, is worse, and
  it caps size rather than pricing a fill. The session-level ADV cap below is
  bounded by `adv_lookback_sessions`; this one is not.
  Missing (NaN) volume rejects the fill. A rolled series' exits on its
  switch session are exempt from this cap
  ([rolling a position](instruments-and-futures.md#rolling-a-position-on-the-schedule)),
  so missing volume rejects them only where volume impact or the ADV cap
  needs it. Constrained exits are explicit partial
  fills and retain the remaining position for a later observed bar. Once a
  bar crosses the stop level, the remainder stays an active market exit, even
  when a take-profit crossed at the open filled first; a margin-call reduction
  keeps its unfilled quantity queued the same way. A
  terminal backtest that cannot finish exits raises.
- `adv_lookback_sessions` + `max_adv_participation_rate`: optional session
  capacity budget. ADV is the mean total volume of exactly N completed trading
  sessions before the active session; it never contains active-session volume.
  D1 treats each row as one session. Intraday aggregates observed bars using
  the symbol's `calendar_id`, which is required at startup. Missing warmup
  rejects fills, as does a window containing a session with missing volume. Bar-volume and ADV usage are tracked separately, so available
  quantity is `min(bar cap - filled this bar, ADV cap - filled this session)`.
  This avoids granting the full ADV budget again on every intraday bar. No
  intraday volume-profile estimate is needed: the causal bar-volume reference
  remains the local liquidity constraint. Sim/live
  `ExecutionPolicy.warmup_periods` must retain enough
  bars to cover N full sessions. The pair is disabled by default.
- `max_rebalance_delay_bars`: non-negative backtest/live bound for a
  `PortfolioWeights` deferral. A value of N allows N unavailable completed-bar
  events beyond normal eligibility. It raises on bound exhaustion; backtests
  also raise at sample end. This does not infer holidays: omit a closed
  market's row instead of carrying its OHLCV forward. In backtests, causal
  marks freeze target notionals at first eligibility and resolved legs retry
  explicit quantities without weight drift; a missing-market leg waits for its
  first fresh execution price before quantity is resolved. A newer complete
  target may supersede an older unfilled target without resetting the delay
  budget, and the superseded target is recorded in `runtime_events`. While a
  backtest target is deferred, the strategy may return nothing or a newer
  `PortfolioWeights`; returning `OrderIntent`s raises. Allocation snapshots
  continue to report the last executed target until the deferred target fills.
  In live mode, each broker leg remains serial and non-atomic. After a resting
  leg fills, the next leg waits for one coherent current snapshot and is
  replanned from confirmed cash/positions, close, volume, lagged ADV, and
  current session usage. The delay counter and latest attempted snapshot are
  checkpointed for restart recovery, and strategy evaluation stays behind the
  active target. Independent `OrderIntent`s do not use this target-level delay
  policy.
- `rebalance_residual_policy`: typed portfolio-target behavior. `"discard"`
  is the default and preserves the existing one-bar partial/drop path. `"fail"`
  stages the complete rebalance and raises without committing any position or
  ADV mutation if a residual remains. `"defer_all"` retains volume/ADV
  residuals but waits whenever any residual symbol lacks a tradable side or
  liquidity budget. `"defer_symbols"` retains the same quantities while
  allowing other symbols to fill independently, including when another symbol
  has no bar at initial eligibility. Deferred modes require a positive
  `max_rebalance_delay_bars`. Resolved audit legs include requested, filled,
  and remaining quantity; unresolved legs explicitly report target notionals
  and `awaiting_fresh_price`. Events aggregate phase detail to the durable
  `(timestamp, event type, symbol)` identity. Margin-scaled tails are final only
  after all possible reductions complete, and a protective exit cancels the
  same symbol's remaining target.
- `warmup_periods`: positive feature-history window across backtest and
  live/sim: feature functions get each symbol's last `warmup_periods` bars.
  `history_periods`, the same or `adv_lookback_sessions + 1` when longer, is
  the all-symbol readiness count both engines wait for before deciding (a
  backtest from `start` counts the bars before it) and the history live/sim
  keeps for ADV. A request
  for N periods is not assumed to contain N completed observations: bounded
  backfill expands the requested span, and the strategy remains disabled if
  the usable de-duplicated count is still short. It is typed engine
  configuration, not a strategy `params` fallback.
- `live_order_timeout_seconds`: optional live-only local safety timeout measured
  from the persisted wall-clock placement attempt. On expiry the engine first
  refreshes the broker report, requests cancellation only if the order remains
  non-terminal, applies any additional cumulative fill, then fails the order
  as **Order Timeout** once the venue confirms it ended. `None` leaves
  lifetime to the broker, and an order still working a bar after placement
  then alerts **Order Stuck** instead: a default timeout would cancel a `day`
  or `gtc` limit left resting by design. This is a client-side wall-clock
  watchdog, not broker-native time-in-force, and composes with
  `OrderIntent.time_in_force` rather than replacing it: time-in-force governs
  what the *exchange* does when an order can't immediately match; this
  timeout is the engine's own backstop for cancelling a still-resting
  `day`/`gtc` order after N seconds regardless of its time-in-force.
- `decide_at`: optional list of `{anchor, offset_minutes}`, `anchor` being
  `regular_open` or `regular_close`; each entry gives one decision time T per
  session, the session's regular-hours open or close plus the offset. Unset,
  the strategy decides on every bar. Set, it is called only at these times;
  `timeframe` still sets which bars are read and on which grid orders fill
  ([decision](../../decisions/2026-12-10-scheduled-decisions.md)).
  - Every symbol must be on one calendar, and before the run starts every T
    in it must be a bar start of the feed with a completed bar before it:
    `regular_close` −1 on M15 bars is refused, as is `regular_close` with
    offset 0 where the session ends at its close (on the 24/7 calendar that
    time is the next day's first bar, so it is accepted). A calendar that does not describe the
    feed's bars, an extended intraday feed on a regular-hours-only calendar,
    is refused too; use `session_mode: regular` there.
  - `ctx.ts` is the start of the calendar's last bar that closes by T, and
    `ctx.decision_at` is T. At a TAIFEX day open that is the night's last
    bar. A bar without trades leaves `ctx.bar` empty.
  - The decision fills at the open of the first bar starting at or after T.
    A decision with no bar before its session closes is cancelled, recorded
    as `decision_skipped` with reason `decision_session_closed`, and never
    fills in a later session.
  - Several times can fall in one gap of the data; each is decided once, in
    order, on the data at hand. Two of one session that both order the same
    symbol before a bar fills either raise as duplicate pending intents, as
    on every-bar runs when an intent still waits for its symbol's bar.
  - Bars between decision times still move marks, stops, margin and
    drawdown checks and batch features; `period_index` counts strategy calls.
  - Entries are sorted and de-duplicated; a set value is part of
    `config_hash` and the strategy version.
  - Sim and live wake at each T, between their usual polls, and decide once
    T has passed and the decision bar has arrived, or before a later bar
    when the decision bar had no trades. A decision bar still missing past
    the staleness grace (two bars) after T, or after its availability when
    later, is decided on the bars before it with a Decision Bar Missing alert.
    Live sends a decision's orders at once, each priced on its symbol's last
    close by T, and sends nothing late: a time it reaches more than the grace
    after T, or once T's session has closed, is skipped with a Decision
    Skipped alert and a `decision_skipped` event, reason
    `decision_time_missed` or `decision_session_closed`; a failing feed
    skips it then too, rather than once the feed answers. A restarted sim
    decides each missed time in its catch-up, on the bars before it, as a
    backtest does. A decision cancelled at its session close, and a later
    time the bars cannot decide at (skipped as `decision_time_invalid`; the
    coming week's are refused before the run starts), alert Decision Skipped
    too.

`OrderIntent.time_in_force` (`"day"` / `"gtc"` / `"ioc"` / `"fok"`) sets the
order's lifetime. Leaving it unset (`None`) keeps the default one-event
opportunity and resolves per order type at the broker rather than to one fixed
default: market orders resolve to `"ioc"` (a resting market order is
nonsensical everywhere) and limit orders resolve to `"day"`.

Backtest and simulation model the four values from bar data, which answers two
questions and no more — how many events the order stays eligible on, and
whether a short fill counts:

| `time_in_force` | Eligible for | Short fill on an eligible event |
|---|---|---|
| `"ioc"` | one event | kept; the remainder is cancelled and audited |
| `"fok"` | one event | cancels the whole order, books nothing |
| `"day"` | until the instrument's session ends | kept; no working remainder |
| `"gtc"` | until filled or the run ends | kept; no working remainder |
| unset | one event | kept silently — no lifetime was requested |

"Enough to fill" means this engine's own participation, notional, and margin
limits; book depth and queue position are deliberately not modeled, so this is
not an exchange matching engine. Mainstream bar-based backtesters model order
lifetime but not `ioc`/`fok` at all — librae defines them against the
participation cap it already commits to for every fill.

Two properties are worth stating outright. A market order resolves on its
first eligible event, so its lifetime is vacuous and every value behaves
alike; only a limit order can rest. And only *price* eligibility persists: an
event that priced a resting order and then refused it for an operational
reason (margin, a participation cap, a notional limit) has resolved that
decision and reports its own `decision_skipped` reason, rather than silently
retrying every bar and hiding a standing misconfiguration.

`"day"` expires against the instrument's own trading session via its
`calendar_id`, not a wall-clock day, so a venue whose session spans midnight
keeps its orders alive across it. The lifetime is anchored to the order's
**first eligible event**, not the bar that emitted it: a decision is emitted on
one bar and first executable on the next, so anchoring to the emission would
expire a `"day"` order before it was ever eligible — on daily data, always.
This also matches a broker, which turns an order submitted after the close into
a day order for the next session. An intraday `"day"` limit requires a
`calendar_id` for its symbol, and that is checked on the bar that emits it.
Resting is a simulation concept: in live mode the broker owns the real lifetime
and the engine never rests an order itself.

A resting order is not a commitment the strategy cannot escape. A new decision
for a symbol that already has one **replaces** it — ordinary cancel/replace —
and the superseded order is audited as `resting_order_replaced`. A
`PortfolioWeights` target supersedes every resting order, since it restates the
whole book.

A `group_id` leg may not use `"day"` or `"gtc"`. A group executes atomically
on one event, so a leg that outlived it would break the all-or-none contract;
`"fok"` on an entry leg also needs an explicit quantity, because an order sized
to available margin has no requested amount to fill in full.

Preflight rejects only what this engine cannot express, which keeps a run with
no configured broker venue-neutral. Set `broker` (or
`instrument_overrides[symbol]["broker"]`, which wins) and the venue's own
rules apply from the same preflight, in backtest as well as live: each adapter
declares its supported `(order_type, time_in_force)` pairs as
`SUPPORTED_TIME_IN_FORCE` and enforces that same table when it builds the
order, so what preflight accepts is what the venue call applies. A venue
librae does not know — a caller-supplied adapter factory — is left to its own
adapter at submission.
- `max_position_weight`: ordinary new entries and adds get capped (fills are
  recomputed with commission/slippage/tax after capping). A `fail` target that
  exceeds this structural constraint is atomically rejected. Deferred targets
  execute the permitted quantity and audit/cancel the excess; it is not
  retained as a liquidity residual.
- `max_order_notional`: hard-rejects an individual exposure-increasing open or
  add above this account-currency notional after normal position/liquidity
  sizing. Reductions, closes, and emergency exits remain available.
- `max_limit_price_deviation_rate`: in live mode, rejects a broker-normalized
  limit price whose absolute distance from the latest completed close exceeds
  this ratio. Market orders are unaffected because their execution price is
  not known before submission. Independently of any `RiskPolicy` setting,
  adapter preparation may only round a quantity *down*: a prepared order
  whose quantity exceeds the requested one, drops a limit price, or changes
  the venue symbol halts the account before checkpointing or submission.
  A size the adapter refuses as below the venue minimum
  (`OrderBelowVenueMinimumError`) halts too, except on an ungrouped
  reduce/close: that exit is skipped for its symbol with a `decision_skipped`
  event (reason `close_below_venue_minimum`) and an alert sent once per held
  quantity and risk epoch, and the other orders still go out. A price outside
  the venue's band is a bad order, not a remainder, and still halts. The
  position stays in the ledger because the venue still holds it; see the
  [runbook](../operational-runbook.md#unclosable-remainders) for what to do.
  After preparation the order is replayed through the same notional, margin,
  position, and exposure checks as the original request.
- `max_gross_exposure` / `max_net_exposure`: backtest/sim validate every
  complete strategy decision batch (`list[OrderIntent]`, grouped or not, or
  `PortfolioWeights`) against staged post-decision positions before mutation.
  Live validates each request in its actual submission order as well as the
  final portfolio, so a later hedge cannot conceal a transient breach. A
  transition that worsens an already-breached limit is rejected before
  submission, while a risk-reducing transition remains allowed. Live
  additionally checks confirmed fills because broker slippage and partial
  fills can differ from the staged request.
  `calculate_signed_position_notionals()` and
  `calculate_position_weights()` are the shared accounting SSOT used by risk
  validation, backtest snapshots, live post-fill checks, and live diagnostics.
- `max_drawdown_rate`: once detected from a completed bar, backtest/sim queues
  market exits for the run's open positions and fills them at the open of each
  symbol's first bar that starts once the breach was decided (subject to the
  normal volume cap); it never observes a close and
  fills at that same close. Live submits immediate market closes and books only
  confirmed broker fills; a close below the venue minimum is skipped as above.
  Live also checks on every poll while a strategy order works, through a
  state store outage too (see persistent poll errors below), on each
  symbol's newest completed bar, unless an operator flatten is already
  waiting on that order. Like a decision, that check waits while a required
  feed of a held symbol has no usable bar, rather than value one leg of a
  hedge at an old mark; the feed's own stale or not-ready alert covers it. The closes are sized from the book any working
  strategy order leaves, so such an order is cancelled first, as for an operator flatten; while the
  venue has not confirmed it ended, the account is halted owing that
  cancellation, the breach alert names the order, and the closes go out once
  the cancellation completes. The wait is checkpointed, so a restart resumes
  it once startup reconciliation has read the venue's positions and open
  orders and found them matching. The closes are sized only when sent, so any
  halt while they wait, such as a startup read that fails, drops them.
  Sending them alerts their outcome under the breach's title but records no
  second `halted` event.
  An exit that ends rejected, cancelled, or cancelled after its timeout is
  skipped too, with a `decision_skipped` event (reason `close_rejected` or
  `close_cancelled`, carrying the venue's reason) and a **Close Rejected** or
  **Close Cancelled** alert, instead of halting and cancelling the other
  exits. That includes an `account_fault` refusal, since the flatten halts
  the account anyway. An engine halt of the account a flatten has halted, or
  is halting, leaves the other exits working, as `halt()` does: one for an
  exit whose cancel or placement cannot be resolved cancels only that exit,
  through the order poll, which does not halt again for it, while the exits
  queued behind it stay unsent until it ends; one that names no order, such
  as a failed read at a restart, cancels none. One finding the venue's
  positions or open orders differ from the ledger the exits were sized from
  cancels them all; a restart checks both even when a tracked order's status
  cannot be read. An exit a halt ends short of a fill is recorded the same
  way, its cause saying it ended after a cancel the engine requested, or
  while a halt cancelled the account's orders. A
  strategy close that merely carries a recovery reason
  on a running account keeps the normal handling. The breach alert names what
  remains open. The halt persists across restart, emergency exits remain active while halted, and broker orders must
  reach a terminal state before `reset_halt()` is allowed. After operator review, `reset_halt()` starts
  a new risk epoch.
- `LiveTrader.halt(reason)` is the operator kill switch: it persists the halt,
  clears pending strategy decisions, and cancels tracked live broker orders.
  On an already-halted account it only alerts, so recovery exits from a
  drawdown breach or flatten keep working. `reset_halt()` is required after review before new entries resume. It
  refuses while the halt is not yet persisted (below), while a tracked order is
  unresolved, or while an open position lacks a current valuation mark, naming
  the cause and the next action;
  `halt_reset_readiness()` reports the same answer without raising. Live
  mode then re-verifies the broker before the first new decision (see
  [Reconciliation](live-operations.md#reconciliation-live-only)). See the recovery procedure in
  [the operational runbook](../operational-runbook.md).
- Persistent poll errors: a poll cycle that raises is retried on the next
  poll, in sim and live. An outage, an error that is or is chained from
  `BrokerUnavailableError` or `StateStoreUnavailableError` (the venue or the
  state store gave no answer), only alerts **Poll Failing** once
  `LiveTrader.CONSECUTIVE_ERROR_THRESHOLD` cycles in a row have failed. A
  state store outage that fails the order poll's writes fails the cycle only
  after its risk checks: the poll still reads and books each order's answer
  but places no queued order, and the post-fill risk check and the drawdown
  breaker run on that book; no decision runs. An audit-queue checkpoint
  that fails so is held the same way. A simulation has no order to read: it
  processes no bar until its checkpoint is written, so its drawdown breaker
  waits too, then checks each bar it missed. What a halt does then is under
  halt durability below. Any
  other error may be a defect every cycle repeats, such as a decision that
  preflight refuses or a strategy that raises, so that many of them with no
  clean cycle between halt the account with **Persistent Poll Error**,
  carrying the last error as the reason, and cancel its tracked orders. An
  order status read the venue left unanswered is an outage when the adapter
  classifies it ([Broker Adapter Design](../../architecture/brokers.md#broker-adapter-design-libraebrokers));
  one it does not classify counts as any other error. While an order status
  read fails, the cycle stops before the drawdown check, so a tracked order whose
  status reads keep failing, outage or not, with no answer between, halts the
  account with **Order Status Unavailable** once they have failed for
  `LiveTrader.RECONCILIATION_UNAVAILABLE_HALT_ROUNDS` reconciliation
  intervals: the span an account with no working order may go unanswered
  before [reconciliation](live-operations.md#reconciliation-live-only) halts it, which a
  working order must not stretch. It also ends refusals no retry clears that
  an adapter classifies as outages, such as a revoked key ccxt reports that
  way (see `CryptoAdapter`). Like the reconciliation skips, that span is not
  checkpointed: a restart reads the head of the order queue and the venue's
  open orders, and halts if either read fails.
  On a halted account failures only alert.
- Halt durability: every halt applies in memory, writes the halt file (live
  only, below) and its checkpoint, and only then cancels, each cancel
  recording itself before it is sent. Every
  tracked order the venue has not confirmed ended gets a cancel, whether its
  last status was `cancel_pending` or could not be read at all; the alert
  names a cancellation that fails and every order still awaiting the venue's
  confirmation. A broker answer that cannot be applied to
  its order (another order id, a cumulative fill that went backwards, another
  quantity) fails the cancellation but never holds its cancel back, since the
  order may still be working, nor the cancels of the other tracked orders.
  Met while a running account finishes a cancel, such as a timeout's after a
  restart, it then halts the account, unless the cancel's own answer applied
  and ended the order, which then ends as any cancel does; an operator flatten
  instead resends that cancel each cycle and waits for the order, since a halt
  would refuse it.
  The cancellation stays owed until the venue confirms every tracked
  order ended: each later cycle retries it before any order work, and a
  failure stops the cycle there, except an answer that cannot be applied,
  which alerts and lets reconciliation run; a repeated `halt()` raises until
  it runs through. A **Halt Cancellation
  Completed** alert follows once no order is tracked. If the checkpoint write
  fails other than in a store outage, nothing is
  cancelled yet, the halt alert still goes out naming the failure, the error
  propagates (to `halt()`'s caller, or as a poll-cycle error), and the run
  stays halted. A drawdown or operator flatten whose exits cannot be queued,
  because queueing writes them first, halts and alerts the same way. Each
  later cycle retries the checkpoint before any order work and stops there
  while it fails; so does a repeated `halt()`, which raises until the write
  succeeds. On success the log records **Halt Persisted**, a plain halt's
  cancellations go out, and a flatten's exits, sent or still queued, keep
  working. `reset_halt()` refuses with `halt_not_persisted` until then. A
  process that exits first restarts halted from the halt file. No halt waits for a store outage (`StateStoreUnavailableError`):
  a cancel adds no exposure, and a drawdown breach or operator flatten would
  leave the book open for as long as the store is down. Once a write meets
  the outage, its cancels, and a flatten's exits, go out without waiting on
  the store again, their rows held in memory for the next checkpoint that
  lands; its alert says `not recorded yet`, and each later
  cycle retries the checkpoint, then goes on with the cancels and exits
  still owed. A restart before a checkpoint lands restarts halted from the
  halt file, then also alerts any position or untracked open order a flatten
  left at the venue. An
  order whose placement write fails was not sent, and is not taken as sent.
- Halt file (live): `LiveTrader(halt_file=...)`, which live mode requires,
  holds every live halt until `reset_halt()`, so a restart stays halted
  whether or not the state store recorded the halt. The halt writes it before
  its checkpoint and cancels, and `request_halt()` before it returns,
  atomically and durably (rationale in
  `librae/live/halt_file.py`). A start whose halt file holds a halt its
  checkpoint does not checkpoint it before any order work, alerts **Halt
  Restored**, and continues as a start into a halt; if that write fails, the
  start fails. A write that fails holds nothing back: the halt alert says
  `halt file not written (<error>)`, and only if the checkpoint also misses
  the halt does a restart resume unhalted from the last checkpoint, sending
  any order still queued in it, its drawdown breaker measuring from the peak
  that checkpoint holds; the alert then says so. A `request_halt()` leaves a
  halt file that already holds a halt as it is; one whose write fails is
  logged by the next cycle, not by the request, which may run in a signal
  handler, and the halt it queued writes again when applied. `reset_halt()`
  removes the file before it changes anything, then writes it back for a
  halt request still queued, which applies after the reset; a removal or
  write-back that fails refuses the reset.
  The reference deployment keeps it on a named Docker volume per deployment
  ([runbook](../operational-runbook.md#halt-not-persisted)).
- Audit trail: every halt alert records one `halted` runtime event, so one
  stop can record several: a flatten whose exit fails records the exit's halt
  and its own, and a halt repeated on an already-halted account records again.
  The alert of closes a drawdown breach sends after waiting halts nothing new
  and records none.
  An operator `halt()` of an already-halted account changes nothing and records
  none. Each `reset_halt()` that applies records `halt_reset`, with
  `persisted: false` when the reset's own checkpoint write failed, even if the
  event is written later, and each order group failure
  that leaves the account trading records `group_failed`. `halted` and
  `group_failed` carry the alert's title as `reason` and its cause as
  `message`; `group_failed` also says in `rebalance_stopped` whether it
  stopped a target rebalance. A refused reset stays a `decision_skipped` event
  (`halt_reset_blocked`). How a failing sink is handled is in the
  [callback contract](../../architecture/run-configuration.md#livetrader-callback-signatures-writing-your-own-db-sink-or-notifier).
- Threading: `halt()`, `reset_halt()` and `halt_reset_readiness()` are safe
  from any thread. Each waits for the poll cycle in progress, which lasts as
  long as that cycle's broker and market-data calls, and applies between
  cycles, so it never interleaves with an order submission. Errors stay
  synchronous: a refused `reset_halt()` raises to its caller. `halt()`
  records the halt before it waits, so a cycle that starts first or hangs
  applies it at its start instead. All three, and the pause calls below,
  raise unless `run()` holds the account: in live mode until it has taken its
  leases (a call made while it takes them waits), and once it has shut down.
  Otherwise a second process of the same deployment could write the shared
  checkpoint, cancel orders and alert while the one trading carried on
  unchanged. A `halt()` refused before the leases stays queued, and the first
  cycle of `run()` applies it, as it does `request_halt()`.
- `LiveTrader.request_halt(reason)` records a halt without waiting and wakes
  the loop from its sleep; `run()` maps `SIGUSR1` to it on POSIX. The loop
  applies pending requests first in its next cycle, after any cycle in
  progress, before order work and before a pending `request_flatten`,
  which the halted account then refuses. In live mode it writes the halt file
  before it returns, so a restart before the loop applies it comes up halted
  (**Halt Restored**); in sim a restart drops a pending request.
- `LiveTrader.request_halt_reset()` asks the loop to `reset_halt()` without
  waiting and wakes it; `run()` maps `SIGUSR2` to it on POSIX. The next cycle
  applies it after the halt retry above, even one that fails, and before any
  order work, and alerts the outcome, since no caller waits for an error.
  A reset resolves the **Halted** alert, and live mode re-verifies the
  broker before any new decision as above; if the checkpoint write failed,
  **Store Write Failing** says so, the reset holds only in memory, and the
  error propagates as a poll-cycle error. **Halt Reset Refused** names why nothing changed: the
  readiness refusal, recorded as for `reset_halt()`; another error, which
  also propagates; an account that is not halted, left alone rather than
  having its drawdown peak re-based; or a halt applied while the reset was
  pending. Any halt applied while a reset is pending drops the reset, and one
  requested as it applies lands right after it, so a reset never undoes a
  later halt. A restart drops a pending request.
- `LiveTrader.request_flatten(reason)` is the operator flatten: the same
  close-everything-and-halt as a drawdown breach, with exits carrying reason
  `operator_flatten`. It is safe from any thread because it only records the
  request; the polling loop acts on it at the start of its next cycle, before
  strategy evaluation, after cancelling any working order. A halted account
  refuses it, since a halt can mean the book is not safe to trade from; after
  `reset_halt()` it waits for the reconciliation round that verifies the book.
  A restart drops a pending request. A position with no current mark cannot be
  priced, so its exit is skipped with a `decision_skipped` event (reason
  `close_without_mark`) and an alert. Sim queues the exits for the next
  observed open, as for a drawdown breach. `reset_halt()` is the resume path.
- `LiveTrader.pause_entries(reason)` and `resume_entries()` are the live
  entries-only brake: unsubmitted orders that open or add are dropped while
  reduces and closes go out. Behavior and when to use it instead of a halt are
  in [Pausing entries](../operational-runbook.md#pausing-entries).
- Volume-aware slippage (`CostModel.volume_impact_ticks`) is independent of this switch and also defaults to off: as long as volume data is supplied and that market/symbol's `volume_impact_ticks > 0` (set via `market_config.py`/`symbols.py`/`cost_overrides`), slippage scales linearly with the fill's share of that bar's volume, regardless of whether a cap is configured.

The backtest timeframe is inferred independently for each symbol. Every symbol
with enough observations must agree, while sparse histories must remain
aligned to that interval. The union event clock is never used to infer a
faster, synthetic timeframe for staggered markets.

Every `EquityCurvePoint` contains gross exposure, net exposure, concentration,
and one-way turnover (`sum(abs(traded notional)) / ending equity`) for its
event. Gross exposure is the engine's gross-leverage measure. `StrategyMetrics`
aggregates total turnover, average/maximum gross exposure, maximum absolute net
exposure, maximum concentration, and a small full-sample period-return summary.
`AllocationSnapshotPoint` provides attribution-ready target/achieved facts;
return attribution by factor, sector, or decision remains strategy/research
code because the engine has no classification model.

Performance analysis accepts an already-aligned period-return DataFrame.
`summarize_performance()` produces selectable full-sample scalar metrics, and
`compute_performance_series()` produces selectable path metrics. Columns have
no engine-assigned role, so strategies and reference series use the same
contract. Alignment, resampling, annualization, grouping, active-period
selection, attribution, and independent-run aggregation remain caller or
optional-reporting policy. This avoids engine APIs that name a benchmark while
leaving its economically important policies implicit. Examples are in the
[performance analysis guide](../performance-analysis.md).
