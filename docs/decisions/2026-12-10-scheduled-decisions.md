# When a strategy decides is set apart from its bar timeframe

Date: 2026-12-10
Status: Accepted

## Contents

- [Context](#context)
- [Mainstream practice](#mainstream-practice)
- [Decision](#decision)
- [Implementation plan](#implementation-plan)
- [Alternatives considered (not adopted)](#alternatives-considered-not-adopted)
- [Consequences](#consequences)
- [Sources](#sources)

## Context

`timeframe` sets both which bars a strategy reads and when it is called: every
completed bar reaches `on_bar`, and backtest and sim fill at the next bar's
open. A strategy that acts at a few fixed points in the session cannot say so.

- An example is an index futures strategy that buys one minute before the
  day-session close and sells at the next day-session open. It runs on M1 bars
  to place the fills, is called on every minute, and only two bars matter: the
  one before 13:44 and the last bar before 08:45 (often the 04:59 night bar).
  Its exit is therefore sent after the night close, hours before the open, and
  the strategy refuses to run live for that reason.
- `runtime.poll_seconds` is the loop's check cadence. Sim and live require it
  on the command line, so each deployment picks a value by hand: 5 s for M1,
  30 s for 5m, 300 s for D1. The console marks a run Stalled after three
  missed heartbeats (`HEARTBEAT_STALE_AFTER_POLLS`), `_held_cohort` estimates
  the next poll as `now + poll_seconds`, and the engine warns when
  `poll_seconds` is not shorter than the timeframe.
- Bars are written to the audit only after the decision step
  (`_commit_cycle_bars`), and the data-delay check reads the latest audited bar.
  Holding bars back until a decision time would show the run as behind.

## Mainstream practice

- QuantConnect LEAN Scheduled Events: `Schedule.On(DateRules, TimeRules, fn)`,
  with time rules anchored to the security's open and close plus an offset in
  minutes, and fixed clock times (`TimeRules.At`). A backtest fires an event
  with the next data slice; live fires on the wall clock [1].
- backtrader `add_timer(when=SESSION_START|SESSION_END, offset, weekdays,
  monthdays)`; `notify_timer` may arrive after `when` [2].
- NautilusTrader `clock.set_time_alert` and `set_timer` in strategy code; live
  fires an overdue alert at once [3].

Common to these: when to decide and the data frequency are two settings. LEAN
and backtrader anchor the decision time to the session open or close plus an
offset, with date rules as a separate filter; NautilusTrader instead sets clock
timers and alerts at given times or intervals.

## Decision

### 1. `execution.decide_at`

An optional list of `{anchor: regular_open | regular_close, offset_minutes:
int}`. Each item gives one trigger time T per session; the example strategy
writes `[{anchor: regular_close, offset_minutes: -1}, {anchor: regular_open,
offset_minutes: 0}]`. `timeframe` keeps its meaning: which bars are read and
on which grid orders fill. Unset means decide on every bar, as now; the key is
then dropped from the hashed `execution`, so behaviour and `config_hash` are
unchanged. When set it is sorted and de-duplicated before hashing, like
`auxiliary_subscriptions`, and it is part of the strategy version.

Declarative config rather than an in-code scheduling API, because it sits with
the other execution settings, is recorded with the run (`execution_policy`,
no DDL), versions with the strategy, is shown in the console, and is checked
before the run starts. In-code timers in the NautilusTrader style serve
one-off times that depend on runtime state; they can be added later beside
`decide_at`, not in place of it.

Not now: date rules (weekly, monthly; a D1 strategy can test `ctx.ts`),
extended-session anchors, fixed clock times (LEAN's `TimeRules.At` shows the
form; add when a strategy needs it).

### 2. Startup check

One invariant, checked before the run starts in every mode: each T is a valid
bar start for the timeframe under the resolved instrument calendar and
`session_mode` (`bar_start_problem(T, …) is None`), with a completed bar before
it. The calendar is the one resolved per instrument; instruments on different
calendars are refused. This rejects `regular_close+0` (the session has ended)
and an M15 run with close−1, rather than moving T to the nearest bar.

### 3. Trigger semantics, same in every mode

- **Decision bar** comes from the calendar, not the data: the bar starting at
  `period_start(T − 1ns)`. `Context.ts` is its start and `Context.decision_at`
  is T; if it had no trades, `ctx.bar` is empty, as already happens with
  several instruments.
- **Fill**: the open of the first bar in T's session that starts at or after
  T, normally the bar at T. Live sends a market order at T, each instrument
  priced on its last close by T, so none waits for a bar closing after T.
- **No tradable bar in T's session** (a session cancelled after the calendar
  was built): the decision is cancelled and an alert raised; it never carries
  into the next session.
- **Non-decision bars**: the watermark, audit, marks, stops, margin and
  drawdown checks, `feature_fn`, `commit_primary` and `on_signal_outcome` run
  bar by bar as now; the strategy is not called. `period_index` counts
  strategy calls, so it advances only on a trigger.
- **Each T fires once.** `last_trigger_at` records the last fired T.

### 4. Sim and live loop

- **Firing**: at `max(T, expected availability of the decision bar)`: when the
  decision bar has arrived and T has passed, or a later bar arrives first (the
  decision bar had no trades). If neither by the existing staleness grace, sim
  fires on the data at hand with a data-readiness alert. Live never sends a
  late order: a T it reaches past T + grace, or once T's session has closed,
  is skipped with an alert instead. Either mode reads the decision bar, with
  its warmup window, whenever it has arrived, processed or not.
- **Waking**: the loop sleeps until the earlier of the next check and the wake
  target `max(T, expected availability)`, so halt, order, reconciliation and
  heartbeat checks keep their cadence between triggers. Past the wake target it
  retries at a short interval while a new bar can still make T fire: not past
  T + grace, and not while the run cannot decide (halted, data or broker
  failing, orders working).
- **Checkpoint**: `last_trigger_at` is added, with each pending intent's T so
  its session-close cancellation survives a restart; `_STATE_SCHEMA_VERSION`
  rises by one and the previous version joins
  `_ADDITIVE_PREVIOUS_SCHEMA_VERSIONS`. A
  run without `decide_at` never reads it; a run with it has a new
  `config_hash` and so no older checkpoint.
- **Restart**: sim replays unfired triggers with T ≤ now through its existing
  catch-up, deciding on data to T and filling at that time's fill bar. Live
  still fires a missed T within T + grace; beyond the grace it skips that T
  and alerts, and never sends a late order.
- **Market data** is fetched between triggers as usual: marks and stops need
  it, and a stream's tick queue would overflow otherwise.

### 5. Backtest

Trigger times come from one pure calendar function in `trading_calendar.py`,
shared by all modes. A trigger is ordered after its decision bar and before
the first bar starting at or after T; fills and cancellation follow section 3.

### 6. `poll_seconds` becomes optional

A developer no longer chooses it. `runtime.poll_seconds` is optional; when
absent the engine resolves the check cadence from the timeframe:

`poll_seconds = clamp(timeframe_seconds / 10, 5, 300)`, in whole seconds.

This gives 6 s for M1, 30 s for 5m, 90 s for 15m and 300 s for H1 and above,
close to the hand-picked 5, 30 and 300. Reasons:

- A tenth of a bar keeps it well under the timeframe, so the "not shorter than
  the timeframe" warning never fires on a default, and a bar is seen within a
  tenth of its length after it is available.
- `_held_cohort` holds a late cohort only while the next poll comes before the
  following bar closes; a tenth of a bar leaves that room.
- The 300 s cap bounds the Stalled window at 15 min, keeps halt and order
  checks at least every five minutes, and matches the default reconciliation
  interval. The 5 s floor bounds request rates on short timeframes.
- `decide_at` does not change the cadence: bars are still processed one by
  one, and the decision time is met by the wake target, not by a faster poll.

The resolved value is what the run writes to `backtest_runs.poll_seconds`, so
the console's Check Interval and Stalled rule read it unchanged.
`poll_seconds` stays outside `config_hash`. An explicit value still wins and
is kept as an operations override; the CLI no longer requires it.

### 7. Console

The Settings rows gain `Decides`, built from `decide_at` and the calendar time
zone, for example "13:44 and 08:45 Asia/Taipei, every session", or "every bar"
when unset. The `run_started` notification carries the same text when set.
`Timeframe` and `Check Interval` are unchanged.

### 8. Scope

This record does not lift any strategy's own refusal to run live. Running the
example strategy live is a separate decision.

## Implementation plan

1. **Config and backtest.** `decide_at` on `ExecutionPolicy` with validation,
   hashing, CLI and YAML parsing; the startup check; the calendar function;
   backtest triggers, fills and cancellation; the console `Decides` row and
   notification text; the `poll_seconds` default. Sim and live refuse
   `decide_at` until PR 2. One reviewer.
2. **Sim and live.** Triggers, `last_trigger_at` in the checkpoint, wake target
   and retry, live orders at T, cancellation, missed-trigger alerts, and the
   wake target in the `_held_cohort` next-poll estimate; lifts the PR 1
   refusal. High risk (order timing): two reviewers.

Outside librae, after PR 2: the strategy sets `decide_at` (its hash changes,
so its sim starts a new run), and the deployment repo drops the hand-picked
`poll_seconds` from its manifest, keeps the field optional as an override, and
updates its deployment doc to say the decision time comes from `decide_at`.

## Alternatives considered (not adopted)

- **A pure D1 strategy with fill-at-close and fill-at-next-open orders.** A
  close fill reads the bar and fills at its own close, which looks ahead in
  backtest and sim, and live still needs a timed order before the close because
  the venue has no closing auction. One bar would also need two orders for one
  instrument.
- **Scheduling plus MOC/MOO orders on D1 bars** (LEAN's full model). Two new
  order types, and the MOC cannot be executed live on a venue without a
  closing auction.
- **Holding the watermark until T.** Bars would reach the audit late and the
  console would show the run as behind; triggers are tracked by
  `last_trigger_at` instead.
- **Waking only at T.** Halt, order and heartbeat checks between triggers
  would stop.
- **Fill in the next session when T's session has no bar.** An entry meant for
  one close would execute at another, unrelated price.
- **Keep `poll_seconds` required.** Every deployment repeats a value derived
  from the timeframe, and a wrong value only shows as late bars or a false
  Stalled state.

## Consequences

- Strategies without `decide_at` keep their behaviour, hash and checkpoint;
  the console shows "Decides: every bar".
- A strategy that adopts it changes `config_hash` and its strategy version.
- Decision-time backtests need intraday bars aligned with T; a strategy whose
  data has only coarser bars must pick offsets the startup check accepts.
- A run that omits `poll_seconds` may poll at a slightly different rate than
  its hand-picked value.

## Sources

Read in the original by the design this record adopts.

1. QuantConnect documentation, Scheduled Events,
   https://www.quantconnect.com/docs/v2/writing-algorithms/scheduled-events
2. backtrader documentation, Timers,
   https://www.backtrader.com/docu/timers/timers/
3. NautilusTrader documentation, Strategies (timers and time alerts),
   https://nautilustrader.io/docs/latest/concepts/strategies
